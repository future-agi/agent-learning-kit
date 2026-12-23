"""One turn at a time, for a driver outside the submitted agent's process.

The hosted scheduler drives a submitted agent to completion. An external RL trainer cannot
work that way: it needs to take one action, see what happened, and decide the next (T28). This
module is that seam, and deliberately nothing more -- it holds no transport, no session store
and no reward. ``WorldDoor`` already owns permission, idempotency, faults and the action log,
so every action goes through it unchanged rather than through a second execution path that
could drift from the one simulations use.

What this layer is actually for is the boundary. A trainer is an untrusted caller inside our
world, so three rules are enforced here and tested as security properties, not conveniences:

* **Identity is server-derived.** The caller never says who it is. Every action is attributed
  to the agent, with ``proven=True`` because this layer vouched for it. A trainer cannot act
  as a simulated customer, a worker, or another episode's agent.
* **Only declared tools, with validated arguments.** A name absent from the published schema
  is refused before dispatch, as is an unknown argument. Reaching the world's SQL, workspace,
  reset or actor roster is not a tool, so it is unreachable by construction.
* **Public and private are separate types.** ``PublicResult`` is what a trainer may read;
  world events, reference answers and private reasons live on ``PrivateEvidence`` and are
  never fields of the public one. Keeping them apart is what stops an error path leaking what
  the response body does not.

With a simulated customer injected, the customer speaks first and answers each line the agent
says, so a trainer plays the agent in the same conversation a hosted run has. Their words come
back inside the speech action's result; they hear only what the agent said.

Actions are serialized per episode: a world is a mutable thing and two concurrent writes from
the same prior state are never valid. A repeated ``action_id`` replays the first result
through the door's own idempotency rather than acting twice.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Callable, Mapping, Protocol, Sequence

from fi._diagnostics import sanitize_diagnostic

from .actor_model import ActorModelFailed
from .json_schemas import value_problems
from .run.conversation import (
    DONE,
    FINISHED,
    GAVE_UP,
    RAN_OUT,
    SIMULATOR_FAILED,
    STUCK,
    Exchange,
    Transcript,
)
from .world.runtime import WORLD_RULE
from .world_door import AGENT, Outcome, ToolCall, WorldDoor

# How much of a refusal's reason a trainer reads: enough for the tool's own answer, never a dump.
_REASON_LIMIT = 1000

_log = logging.getLogger(__name__)

# Outcomes the door reports for an action that reached the world and settled.
_SETTLED = frozenset({"committed", "duplicate"})


class EndReason(str, Enum):
    """Why an episode stopped. Kept apart from the verdict: a finished episode may still be grading."""

    COMPLETED = "completed"
    STEP_LIMIT = "step_limit"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "infrastructure_failure"
    # The simulated customer ended the conversation. Two reasons because the hosted path keeps
    # two (`finished`, `gave-up`), and a person who left satisfied is not one who gave up.
    CUSTOMER_DONE = "customer_done"
    CUSTOMER_GAVE_UP = "customer_gave_up"
    SIMULATOR_FAILED = "simulator_failed"


def _public_end(reason: "EndReason | None") -> str:
    """The end reason a participant may read. Whether the customer left satisfied or gave up is
    grader-side evidence the hosted agent never sees, so both read as the customer leaving."""
    if reason in (EndReason.CUSTOMER_DONE, EndReason.CUSTOMER_GAVE_UP):
        return "customer_left"
    return reason.value if reason is not None else "closed"


# How the hosted path names the same endings, so a transcript reads the same from either.
_TRANSCRIPT_ENDED = {
    EndReason.CUSTOMER_DONE: FINISHED,
    EndReason.CUSTOMER_GAVE_UP: GAVE_UP,
    EndReason.STEP_LIMIT: RAN_OUT,
    EndReason.SIMULATOR_FAILED: SIMULATOR_FAILED,
}


class EpisodeClosed(RuntimeError):
    """An action arrived after the episode stopped accepting them."""


class ToolNotPermitted(RuntimeError):
    """The action named a tool this release does not publish, or arguments it does not declare."""


@dataclass(frozen=True)
class PublicTool:
    """A tool as the participant sees it: its name, description and typed JSON-schema arguments. Routes, services and
    effects stay out."""

    name: str
    description: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    # The arguments ALK itself typed as a number or flag that also takes the string a tool's schema coerces
    # (`chat_call_runner.coerced_arguments`): only these are read for that string. An imported schema's
    # `["integer", "string"]` is a real union ("an integer or any string") and keeps that meaning. Only the door reads
    # it; `ors_adapter.ors_tools_response` sends the trainer name, description and schema alone.
    coerced: frozenset[str] = frozenset()

    @property
    def arguments(self) -> tuple[str, ...]:
        """The argument names the schema declares: the only ones an action may carry."""
        return tuple(self.input_schema.get("properties") or ())


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list, tuple),
    "object": (dict,),
}


def _omit_optional_nulls(
    schema: Mapping[str, Any], arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """Drop ``None`` on non-required arguments so JSON ``null`` acts as omitted, while
    preserving ``None`` on required arguments so schema validation still refuses them."""
    required = set(schema.get("required") or ())
    return {
        name: value
        for name, value in arguments.items()
        if value is not None or name in required
    }


# The words a tool's schema reads a flag from.
_FLAG_WORDS = frozenset({"true", "false", "1", "0", "yes", "no", "on", "off", "t", "f", "y", "n"})


def _unread_as(value: str, declared: Any) -> str | None:
    """The type a string was sent for and cannot be read as, or None. A number or a flag is published as that type or
    the string a tool's schema coerces ("5", "2.5", "true"), with "null" beside them when the argument is optional;
    a string that is no such number or flag ("$75.00") is not one the tool would take, and sent on it fails inside the
    tool as the world's fault."""
    types = (declared or {}).get("type") if isinstance(declared, Mapping) else None
    if not isinstance(types, list) or "string" not in types:
        return None
    rest = [one for one in types if one not in ("string", "null")]
    if len(rest) != 1:
        return None
    (wanted,) = rest
    text = value.strip()
    try:
        if wanted == "integer":
            int(text)
        elif wanted == "number":
            if not math.isfinite(float(text)):
                return wanted
        elif wanted == "boolean" and text.lower() not in _FLAG_WORDS:
            return wanted
    except ValueError:
        return wanted
    return None


def argument_problem(tool: PublicTool, arguments: Mapping[str, Any]) -> str | None:
    """What is wrong with the arguments against the tool's published schema, in words a model can
    act on, or None. Only the shape the release itself publishes is checked, never world state."""
    schema = tool.input_schema or {}
    cleaned = _omit_optional_nulls(schema, arguments)
    missing = [name for name in schema.get("required") or () if name not in cleaned]
    if missing:
        return f"{tool.name!r} needs the argument {', '.join(missing)}"
    for name, value in cleaned.items():
        wanted = str(
            ((schema.get("properties") or {}).get(name) or {}).get("type") or ""
        )
        kinds = _JSON_TYPES.get(wanted)
        # A bool is an int in Python; it is not one in JSON.
        if kinds and (
            not isinstance(value, kinds)
            or (isinstance(value, bool) and wanted != "boolean")
        ):
            return f"{tool.name!r} argument {name} must be {'an' if wanted[0] in 'aeiou' else 'a'} {wanted}"
        if (
            isinstance(value, str)
            and name in tool.coerced
            and (unread := _unread_as(value, (schema.get("properties") or {}).get(name)))
        ):
            return f"{tool.name!r} argument {name} must be {'an' if unread[0] in 'aeiou' else 'a'} {unread}"
    # Anything deeper the schema states (an object's own fields, an enum, a list's items).
    if problems := value_problems(dict(schema), cleaned):
        return f"{tool.name!r} arguments do not fit its schema: {'; '.join(problems)}"
    return None


@dataclass(frozen=True)
class PublicResult:
    """What a trainer may read back from one action.

    Every field here is disclosed, so nothing private may be added to this type. A refusal or
    fault is reported as ``ok=False`` with ``error``, which is a code and never a reason built
    from world state.
    """

    action_id: str
    sequence: int
    tool: str
    ok: bool
    output: Any = None
    error: str | None = None
    # The tool's own answer when it said no (a `world_rule` refusal only), which the agent's model reads in a hosted run
    # too, cleaned of anything shaped like a credential. None for every other outcome: their reasons are an operator's.
    refusal: str | None = None
    # Optional multimodal ORS content blocks (e.g. base64 PNG image + DOM/AXTree text) for CUA episodes.
    blocks: tuple[Mapping[str, Any], ...] = ()
    # Optional per-step dense milestone/process reward surfaced alongside intermediate actions.
    step_reward: float | None = None


@dataclass(frozen=True)
class PrivateEvidence:
    """References to what really happened, for grading. Never serialized to a trainer."""

    action_id: str
    sequence: int
    world_action: str
    outcome: str
    status: int
    reason: str = ""
    fault: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class StepReceipt:
    """One action's two halves, kept as separate types so neither can carry the other."""

    public: PublicResult
    private: PrivateEvidence


@dataclass(frozen=True)
class TerminalSpec:
    """How a release ends an episode on the ORS wire.

    ``arg`` names the string argument that receives the model's final answer (e.g. ``"answer"``
    for OCR/ASR/VQA corpora). ``None`` means grading reads world state rather than a final message.
    """

    name: str
    arg: str | None = None
    description: str = ""


@dataclass(frozen=True)
class PublicObservation:
    """The participant's view of the episode: the task, its tools, and the dialogue so far.

    ``messages`` is what the agent has said to the participant. With a customer it is instead
    what the customer has said to the agent, opening line first: the agent knows its own words.
    """

    episode_id: str
    prompt: str
    tools: tuple[PublicTool, ...]
    messages: tuple[str, ...] = ()
    sequence: int = 0
    closed: bool = False
    end_reason: EndReason | None = None
    # Optional multimodal ORS observation blocks (e.g. initial screenshot + DOM/AXTree, or corpus audio/image).
    blocks: tuple[Mapping[str, Any], ...] = ()
    # The published tool the agent speaks to the participant through; None when there is no conversation.
    speech_tool: str | None = None
    # Optional release-declared terminal tool specification (e.g. answer-carrying submit_answer).
    terminal: TerminalSpec | None = None


class ToolCatalogue(Protocol):
    """The release's published tools. Resolved server-side; a caller never supplies it."""

    def published(self) -> Sequence[PublicTool]: ...

    def world_action(self, tool: str) -> str:
        """The world action a tool dispatches to (``<service>.<action>``)."""
        ...

    def effect(self, tool: str) -> str:
        """``read`` or ``write`` as the contract declares it; empty lets the door decide."""
        ...


class Customer(Protocol):
    """The simulated person on the other end of the conversation, as an episode needs it.

    Synchronous and unaware of how the person is produced, like ``door`` and ``catalogue``:
    whoever builds the episode injects one, so this seam stays testable without a model. It
    sees only what the agent said. It is given no tool results, no world state and nothing a
    grader holds, so nothing it writes can carry them.
    """

    def opening(self) -> str:
        """The person's first words, spoken before the agent has said anything."""
        ...

    def reply(self, agent_text: str) -> str:
        """The person's next words, raw: an end marker (``[DONE]`` / ``[STUCK]``) is the episode's to read.

        ``agent_text`` is ``"(no response)"`` when the agent said nothing, as the hosted path tells it.
        """
        ...

    def close(self) -> None:
        """Release whatever the person holds. Safe to call more than once."""
        ...


_MIN_DEFAULT_STEP_LIMIT = 25
_STEPS_PER_TURN = 6


def default_step_limit(max_turns: int) -> int:
    """Default per-episode step cap derived from a scenario's ``max_turns``.

    Scales ``max_turns`` by ``_STEPS_PER_TURN`` with a floor of ``_MIN_DEFAULT_STEP_LIMIT`` so
    multi-tool turns have headroom while runaway tool loops still terminate.
    """
    return max(_MIN_DEFAULT_STEP_LIMIT, max_turns * _STEPS_PER_TURN)


@dataclass
class Episode:
    """One trainer's episode against one leased world.

    The world and door are passed in, not provisioned here: leasing, capacity and expiry
    belong to whoever owns the slot, and keeping them out makes this seam testable on its own.
    """

    episode_id: str
    prompt: str
    door: WorldDoor
    catalogue: ToolCatalogue
    step_limit: int | None = None
    # With a customer, the agent's words to them are the published tool named here, and what
    # they answer comes back in that action's result. Without one, nothing below changes.
    customer: Customer | None = None
    speech_tool: str = "say"
    # With a customer, the conversation stops after this many agent turns, as the hosted path's `max_turns` does.
    turn_limit: int | None = None
    # Frees what the world holds once the episode is done with it; whoever opened the world supplies it.
    release: Callable[[], None] | None = None
    # Optional initial multimodal ORS blocks (image, audio, DOM) surfaced on observe().
    blocks: tuple[Mapping[str, Any], ...] = ()
    # Optional answer-carrying terminal tool spec; None preserves default end_conversation(arg=None).
    terminal: TerminalSpec | None = None

    _sequence: int = field(default=0, init=False)
    _turns: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)
    _end_reason: EndReason | None = field(default=None, init=False)
    _answer: str | None = field(default=None, init=False)
    _messages: list[str] = field(default_factory=list, init=False)
    # One action at a time: a world is mutable, so two writes from the same prior state are
    # never both valid. A retried action_id still replays through the door's idempotency.
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _transcript: Transcript | None = field(default=None, init=False)
    # What each speech action's customer said, by action_id: a retried action gets the same
    # reply back instead of a second turn from a person who has already answered.
    _heard: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        if self.customer is None:
            return
        self._transcript = Transcript()
        try:
            opening = self.customer.opening()
        except ActorModelFailed as exc:
            self._record_simulator_failed(exc)
            return
        except BaseException:
            self._close_customer()
            raise
        # The person speaks first, so their line is the first thing the trainer reads.
        self._record("customer", opening)
        self._messages.append(opening)

    def observe(self) -> PublicObservation:
        """The participant's view. Safe to call on a closed episode."""
        return PublicObservation(
            episode_id=self.episode_id,
            prompt=self.prompt,
            tools=tuple(self.catalogue.published()),
            messages=tuple(self._messages),
            sequence=self._sequence,
            closed=self._closed,
            end_reason=self._end_reason,
            blocks=tuple(self.blocks),
            speech_tool=self.speech_tool if self.customer is not None else None,
            terminal=self.terminal,
        )

    def step(
        self, *, action_id: str, tool: str, arguments: Mapping[str, Any] | None = None
    ) -> StepReceipt:
        """Execute one action and return what the trainer sees and what grading needs.

        ``action_id`` is the trainer's own key. The same key replays the first result instead
        of acting again, which is what makes a lost response safe to retry.
        """
        if not action_id:
            raise ToolNotPermitted("an action_id is required so a retry cannot act twice")
        with self._lock:
            if self._closed:
                raise EpisodeClosed(
                    f"episode {self.episode_id} stopped accepting actions"
                    f" ({_public_end(self._end_reason)})"
                )
            cleaned = self._reject_unpublished(tool, arguments or {})
            if self.step_limit is not None and self._sequence >= self.step_limit:
                # Truncation is the episode's end, not a tool error: the trainer must be able to
                # tell "I ran out of steps" from "the world refused me".
                self._stop(EndReason.STEP_LIMIT)
                raise EpisodeClosed(f"episode {self.episode_id} reached its step limit")
            self._sequence += 1
            sequence = self._sequence
            call = self._call_for(tool, cleaned, action_id)
            outcome = self.door.enter(call)
            receipt = self._receipt(action_id, sequence, tool, call.action, outcome)
            if self.customer is not None and tool == self.speech_tool and receipt.public.ok:
                receipt = self._customer_replies(receipt, str(cleaned.get("message", "")))
            if not self._closed and self.step_limit is not None and self._sequence >= self.step_limit:
                # Close on the final allowed step so the caller receives this receipt and
                # subsequent calls see EpisodeClosed instead of running past the limit.
                self._stop(EndReason.STEP_LIMIT)
        return receipt

    def say(self, *, action_id: str, tool: str, message: str) -> StepReceipt:
        """Speak to the simulated participant through a declared speech tool.

        Dialogue is an action like any other so that who spoke, and in what order, survives in
        the same log grading reads. The message is recorded as participant-visible.
        """
        if self.customer is not None and tool != self.speech_tool:
            raise ToolNotPermitted(f"{tool!r} is not this episode's speech tool")
        receipt = self.step(action_id=action_id, tool=tool, arguments={"message": message})
        # With a customer the dialogue is theirs to carry: the trainer knows what it said.
        if receipt.public.ok and self.customer is None:
            self._messages.append(message)
        return receipt

    @property
    def transcript(self) -> Transcript | None:
        """The conversation as the hosted path records it, for grading. None without a customer.

        Grader-side only: it is not a field of any public type. It holds nothing the trainer
        was not told, but ``ended`` is for the grader to read, not to hand back.
        """
        return self._transcript

    @property
    def answer(self) -> str | None:
        """Final answer submitted through an answer-carrying terminal tool, or None."""
        return self._answer

    def set_answer(self, answer: str | None) -> None:
        """Record the terminal answer before freezing and grading."""
        with self._lock:
            if not self._closed:
                self._answer = answer

    def freeze(self, reason: EndReason = EndReason.COMPLETED) -> PublicObservation:
        """Stop accepting actions and record why. Idempotent, and never changes a recorded reason.

        Freezing is not grading and not cleanup. Keeping the three apart is what lets a failed
        world teardown leave a successful grade standing.
        """
        with self._lock:
            self._stop(reason)
        return self.observe()

    def close(self) -> None:
        """Freeze, then free the world. Idempotent; after this the episode can only be observed."""
        self.freeze()
        release, self.release = self.release, None
        if release is None:
            return
        try:
            release()
        except Exception:  # noqa: BLE001 - a failed teardown must not undo a recorded grade
            _log.warning("episode %s: releasing the world failed", self.episode_id, exc_info=True)

    # --- internals ---------------------------------------------------------------------

    def _stop(self, reason: EndReason) -> None:
        """Close the episode, preserving the first reason. Caller holds the lock."""
        if not self._closed:
            self._closed = True
            self._end_reason = reason
            if self._transcript is not None:
                self._transcript.ended = _TRANSCRIPT_ENDED.get(reason, "")
            self._close_customer()

    def _close_customer(self) -> None:
        """Let the person go. A failed teardown is logged, never raised: it must not undo a stop."""
        if self.customer is None:
            return
        try:
            self.customer.close()
        except Exception:  # noqa: BLE001 - freezing is not cleanup
            _log.warning("episode %s: closing the customer failed", self.episode_id, exc_info=True)

    def _record(self, speaker: str, text: str) -> None:
        assert self._transcript is not None
        self._transcript.exchanges.append(Exchange(speaker, text, time.time()))

    def _record_simulator_failed(self, exc: ActorModelFailed) -> None:
        """Map a simulator-provider failure to an unmeasured SIMULATOR_FAILED ending. Caller holds the lock (or is in __post_init__)."""
        self._stop(EndReason.SIMULATOR_FAILED)
        if self._transcript is not None:
            self._transcript.ended = SIMULATOR_FAILED
            self._transcript.notices.append(
                {
                    "code": "simulator_failed",
                    "message": (
                        f"The simulated customer's model failed ({exc}), "
                        "so this trial cannot be graded."
                    ),
                }
            )

    def _customer_replies(self, receipt: StepReceipt, said: str) -> StepReceipt:
        """The customer answers one delivered line, and their words join the action's result.

        Tool calls never reach here: as in ``converse``, the person speaks only after the
        agent's text. Caller holds the lock.
        """
        public = receipt.public
        if public.action_id in self._heard:
            return replace(receipt, public=replace(public, output=self._heard[public.action_id]))
        self._record("agent", said or "(said nothing)")
        try:
            raw = self.customer.reply(said or "(no response)")  # type: ignore[union-attr]
        except ActorModelFailed as exc:
            self._record_simulator_failed(exc)
            output = {
                "result": public.output,
                "customer": "",
                "conversation_ended": True,
            }
            self._heard[public.action_id] = output
            return replace(receipt, public=replace(public, output=output))
        except BaseException:
            # A person who cannot answer is an infrastructure failure, not a trainer mistake:
            # stop, so the trial is refused grading rather than scored on half a conversation.
            self._stop(EndReason.FAILED)
            raise
        said_back = raw.strip()
        left = DONE in said_back or STUCK in said_back
        # The marker is the episode's signal, not the trainer's: only the words come back.
        words = said_back.replace(DONE, "").replace(STUCK, "").strip() if left else said_back
        if words or not left:
            self._record("customer", words)
        if words:
            self._messages.append(words)
        self._turns += 1
        ran_out = not left and self.turn_limit is not None and self._turns >= self.turn_limit
        output = {"result": public.output, "customer": words, "conversation_ended": left or ran_out}
        self._heard[public.action_id] = output
        if left:
            self._stop(EndReason.CUSTOMER_GAVE_UP if STUCK in said_back else EndReason.CUSTOMER_DONE)
        elif ran_out:
            self._stop(EndReason.STEP_LIMIT)
        return replace(receipt, public=replace(public, output=output))

    def _reject_unpublished(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Refuse anything the release does not publish, before the world is touched.

        Validating here rather than in the world is what keeps SQL, workspace access, reset and
        the actor roster unreachable: none of them is a published tool, so none can be named.
        Returns the arguments with ``None`` on optional fields omitted.
        """
        published = {one.name: one for one in self.catalogue.published()}
        declared = published.get(tool)
        if declared is None:
            raise ToolNotPermitted(f"{tool!r} is not a tool this release publishes")
        if declared.arguments:
            unknown = sorted(set(arguments) - set(declared.arguments))
            if unknown:
                raise ToolNotPermitted(
                    f"{tool!r} does not declare the argument(s) {', '.join(unknown)}"
                )
        cleaned = _omit_optional_nulls(declared.input_schema or {}, arguments)
        problem = argument_problem(declared, cleaned)
        if problem:
            raise ToolNotPermitted(problem)
        return cleaned

    def _call_for(self, tool: str, arguments: Mapping[str, Any], action_id: str) -> ToolCall:
        """The world call for one action, with identity this layer vouches for.

        ``actor`` and ``proven`` are set here and never read from the caller: that is the whole
        reason a trainer cannot impersonate a simulated customer or another episode's agent.
        """
        action = self.catalogue.world_action(tool)
        return ToolCall(
            action=action,
            name=action.rsplit(".", 1)[-1] or tool,
            arguments=dict(arguments),
            actor=AGENT,
            key=action_id,
            proven=True,
            tool=tool,
            effect=self.catalogue.effect(tool),
        )

    def _receipt(
        self, action_id: str, sequence: int, tool: str, action: str, outcome: Outcome
    ) -> StepReceipt:
        """Split one outcome into what the trainer reads and what grading keeps.

        A refusal or fault returns its code. Only a ``world_rule`` refusal also returns its reason: that one is the
        tool's own answer, which the agent sees anyway; any other reason is written for an operator and can quote world
        state a participant must not see.
        """
        settled = outcome.outcome in _SETTLED
        told = outcome.outcome == "refused" and outcome.refusal_code == WORLD_RULE and outcome.reason
        return StepReceipt(
            public=PublicResult(
                action_id=action_id,
                sequence=sequence,
                tool=tool,
                ok=settled,
                output=outcome.result if settled else None,
                error=None if settled else (outcome.refusal_code or outcome.outcome),
                refusal=sanitize_diagnostic(outcome.reason, {}, limit=_REASON_LIMIT) if told else None,
                blocks=tuple(outcome.blocks) if settled else (),
            ),
            private=PrivateEvidence(
                action_id=action_id,
                sequence=sequence,
                world_action=action,
                outcome=outcome.outcome,
                status=outcome.status,
                reason=outcome.reason,
                fault=outcome.fault,
            ),
        )
