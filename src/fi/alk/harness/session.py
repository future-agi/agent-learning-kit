"""A stage as a live conversation, emitting what happened as it happens.

The operator experiences one continuous session: point at an agent, watch a contract appear,
correct something, move on. Underneath, each stage is its own session so context stays small and
any stage can be re-entered without redoing the ones before it.

A stage stays open across turns, so a correction is the next thing said rather than a re-run,
and it yields typed events rather than a wall of text. A terminal renders those events as lines;
a browser renders the same events as a transcript on one side and the artifact on the other.
Neither is privileged, which is the point.

Which loop actually runs the conversation is a backend, selected by ``ALK_HARNESS`` through
``backends.resolve``. A stage describes what it needs in a ``SessionSpec``; the backend supplies
the session and translates its provider's stream into the small reply vocabulary this module
renders. Nothing above this line knows a vendor's name.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import os
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from ..providers.agent import _redact_text
from . import spend
from .live import Channel, carrying, folded_in
from .backends import (
    Call,
    HarnessBackend,
    HarnessSession,
    ModelReply,
    Say,
    SessionOpened,
    SessionSpec,
    StageDone,
    ToolReturned,
    ToolServer,
    resolve,
)

TEXT = "text"
TOOL = "tool"
RESULT = "result"
ARTIFACT = "artifact"
DONE = "done"

# Provider streams normally emit a message or tool event every few seconds.  A subprocess can
# remain alive forever after a dropped upstream stream, though, which previously left a hosted
# job looking healthy while making no progress.  Bound *inactivity*, not total stage duration:
# long scenario suites remain valid as long as they keep producing observable work.
DEFAULT_STAGE_IDLE_TIMEOUT_SECONDS = 600.0
STAGE_IDLE_TIMEOUT_SECONDS = float(
    os.getenv("ALK_STAGE_IDLE_TIMEOUT_SECONDS", str(DEFAULT_STAGE_IDLE_TIMEOUT_SECONDS))
)
STAGE_IDLE_RETRIES = int(os.getenv("ALK_STAGE_IDLE_RETRIES", "1"))
# Questions open to a person in this process. A turn waiting on a person's answer says nothing until they answer, and
# however long they take is not a hang. Process-wide, as a hosted chat process runs one authoring session; the chat
# sandbox's own lifetime, not renewed while it waits on the person, still ends a question nobody answers.
_ASKING = 0


@contextlib.contextmanager
def asking_a_person() -> Iterator[None]:
    """Hold the stage idle bound while a question waits on a person's answer."""
    global _ASKING
    _ASKING += 1
    try:
        yield
    finally:
        _ASKING -= 1

logger = logging.getLogger(__name__)


class StageIdleTimeout(TimeoutError):
    """The provider stream stayed open without producing any observable event."""


class StageStalled(RuntimeError):
    """The model repeats the same rejected operation without making progress."""


async def _idle_replies_310(replies, idle_bound, stage_name, tool_progress_at=lambda: 0.0):
    """Keep one task/context for the model stream, but never cancel its caller on a timer.

    As on the 3.11+ wait, local tool progress (``tool_progress_at``, monotonic) restarts the bound
    as a reply does, and a question open to a person holds it.
    """
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    advance = asyncio.Event()
    stopping = False

    async def read():
        try:
            async for item in replies:
                if stopping:  # The model yielded a last reply while handling cancellation.
                    return
                ready.set_result(item)
                # No read-ahead while the consumer is handling this reply.
                await advance.wait()
                advance.clear()
        finally:
            close = getattr(replies, "aclose", None)
            if close is not None:
                await close()

    reader = asyncio.create_task(read())
    waiting_since = time.monotonic()
    next_wait = idle_bound
    try:
        while True:
            done, _ = await asyncio.wait(
                {ready, reader}, timeout=next_wait, return_when=asyncio.FIRST_COMPLETED
            )
            if reader in done:
                reader.result()
                return
            if ready in done:
                yield ready.result()
                ready = loop.create_future()
                advance.set()
                waiting_since = time.monotonic()
                next_wait = idle_bound
            elif _ASKING:
                next_wait = idle_bound
            else:
                remaining = idle_bound - (time.monotonic() - max(waiting_since, tool_progress_at()))
                if remaining <= 0:
                    raise StageIdleTimeout(f"{stage_name or 'model'} produced no event for {idle_bound:g}s")
                next_wait = remaining
    finally:
        stopping = True
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


@dataclass
class Event:
    """One observable thing the stage did.

    ``detail`` carries the data behind what is being shown, not just a label for it: which stage
    emitted this, and for a tool call the arguments it was made with. A terminal renders a line
    and ignores the rest; anything richer needs the data, and re-parsing a rendered line to get
    it back is how a second front end becomes a rewrite.
    """

    kind: str
    text: str = ""
    tool: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def line(self) -> str:
        """A terminal-friendly rendering."""
        if self.kind == TEXT:
            return self.text
        if self.kind == TOOL:
            target = self.detail.get("target") or ""
            return f"  [{self.tool}{' ' + target if target else ''}]"
        if self.kind == RESULT:
            marker = "!" if self.detail.get("is_error") else ">"
            body = "\n".join(
                f"  {marker} {row}" for row in self.text.splitlines() if row
            )
            return body or f"  {marker} (no output)"
        if self.kind == ARTIFACT:
            return f"  [saved {self.detail.get('path', '')}]"
        if self.kind == DONE:
            cost = self.detail.get("cost_usd")
            spent = f" ${cost:.4f}" if isinstance(cost, float) else ""
            failure = self.detail.get("error")
            wrong = self.detail.get("unexpected_model") or []
            return (
                f"  [{self.detail.get('outcome', '')} "
                f"turns={self.detail.get('turns', 0)}{spent}]"
                + (f"\n  !! {failure}" if failure else "")
                + (
                    f"\n  !! billed to {', '.join(wrong)}, which is not what was asked for"
                    if wrong
                    else ""
                )
            )
        return self.text


@dataclass
class Turn:
    """What one exchange produced."""

    text: str = ""
    events: list[Event] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    outcome: str = ""
    stop_reason: str = ""
    turns: int = 0
    cost_usd: float | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_cached: int = 0
    error: str = ""


_TARGET_KEYS = (
    "file_path",
    "path",
    "pattern",
    "agent",
    "tool",
    "tool_name",
    "table",
    "name",
)


def _why_it_failed(done: StageDone) -> str:
    """What actually went wrong, said in terms somebody can act on."""
    said = _redact_text("; ".join(str(error) for error in done.errors), [], [])[:400]
    if "invalid_rapt" in said or "invalid_grant" in said:
        return (
            "the provider rejected the credentials. GOOGLE_APPLICATION_CREDENTIALS is probably "
            "not set in this shell, so it fell back to your gcloud login. Load the env file "
            "first: set -a; . ./.env.acceptance; set +a"
        )
    status = done.api_error_status
    if not said and done.outcome == "tool_use":
        said = "stop_reason=tool_use"
    return f"the model call failed{f' ({status})' if status else ''}: {said or 'no detail given'}"


def readable(tool_name: str) -> str:
    """A tool's name as somebody reading along would say it.

    ``mcp__scenarios__try_calls`` is how the model addresses it and is noise to anybody else.
    """
    bare = tool_name.rsplit("__", 1)[-1]
    return bare.replace("_", " ")


def _target(payload: Any) -> str:
    """A short label for what a tool call was aimed at, for display only."""
    if not isinstance(payload, dict):
        return ""
    for key in _TARGET_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value if len(value) <= 80 else value[:77] + "..."
    return ""


def _shown(text: str, limit: int = 600) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _saved_path(text: str) -> str:
    """The path a tool reports having written, if it wrote one.

    Only when the tool actually says it saved something. Matching any path-shaped token in any
    result meant that reading a file announced it as an artifact — the stage looks like it is
    producing output while it is still only looking around, and a front end reloads its panes on
    every read.
    """
    said = text.lower()
    if not any(verb in said for verb in ("saved", "wrote", "written")):
        return ""
    for token in text.split():
        # Trimmed before the check, not after. A tool that ends its sentence — "saved to
        # out/contract.json." — produces a token ending in the full stop, so testing the
        # suffix first missed every real save and matched only bare paths, which is what a
        # file *read* returns. The event fired on exactly the wrong occasions.
        cleaned = token.strip(".,;:!?)\"'")
        if cleaned.endswith((".json", ".py", ".sqlite")):
            return cleaned
    return ""


def record_turn(stage: str, model: str, tokens_in: int, tokens_out: int) -> None:
    """One model turn taken outside a stage, into the same ledger, priced as a stage's is."""
    from .backends.vertex_gemini import priced

    spend.record(stage, priced(model, tokens_in, tokens_out), 1, {model}, tokens_in, tokens_out)


class Stage:
    """One stage of the harness, held open so it can be talked to."""

    def __init__(
        self,
        spec: SessionSpec,
        *,
        name: str = "",
        backend: HarnessBackend | None = None,
        overheard: bool = True,
        idle_retries: int | None = None,
    ) -> None:
        self._spec = spec
        self._backend = backend
        # None follows the process-wide setting, read when each message is sent.
        self._idle_retries = idle_retries
        # Local validation can advance without a provider message. Monotonic, actual work only.
        self.tool_progress_at: Callable[[], float] | None = None
        # Optional artifact fingerprint: successful inspection is not build progress.
        self.validation_progress: Callable[[], object] | None = None
        # Replaying a turn is unsafe while its local work is still running or unwinding.
        self.idle_retry_allowed: Callable[[], bool] | None = None
        # Whether this stage's turns are echoed to the run's conversation channel.
        self._overheard = overheard
        self._session: HarnessSession | None = None
        self.name = name
        self.session_id: str | None = None
        self.history: list[Turn] = []
        self.tool_calls: Counter[str] = Counter()
        self.tool_refusals: Counter[str] = Counter()
        self._awaiting: dict[str, str] = {}
        # What actually got billed, read back rather than assumed. Asking for a model is not the
        # same as getting one: a request that quietly does not take shows up only on the
        # invoice, weeks later, as a number nobody can explain.
        self.models_used: set[str] = set()
        self.channel = Channel()

    @property
    def spec(self) -> SessionSpec:
        return self._spec

    def configure(self, spec: SessionSpec) -> None:
        """Replace the unopened session contract after hosted policy/context is applied."""
        if self._session is not None:
            raise RuntimeError("configure before the stage opens")
        self._spec = spec

    def grant(
        self,
        server_name: str,
        server: ToolServer,
        tool_names: list[str],
        ask: Any = None,
    ) -> None:
        """Give this stage one more tool server, before it opens.

        The backend builds its permission surface from the spec when the session opens, so a
        grant is a spec change and must land before then. ``tool_names`` is accepted for
        compatibility with existing callers; the server's own tool list is authoritative.
        ``ask`` replaces the operator callback when given, as it always has.
        """
        if self._session is not None:
            raise RuntimeError(
                "grant before the stage opens; the session is already running"
            )
        del tool_names
        self._spec.grant(server_name, server)
        if ask is not None:
            self._spec.ask = ask

    async def __aenter__(self) -> "Stage":
        if self._backend is None:
            self._backend = resolve()
        self._spec.servers = carrying(self.channel, self._spec.servers)
        self._session = self._backend.create(self._spec)
        await self._session.start()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        if self._session is not None:
            self._record_interrupted_usage()
            await self._session.stop()
            self._session = None

    async def reset_stateless_session(self, *, call_budget: int | None = None) -> None:
        """Replace the provider session for a stateless stage, preserving usage and remaining budget."""
        if self._spec.conversation is not None:
            raise RuntimeError(
                "cannot reset a stage with an active ConversationSession"
            )
        if self._session is not None:
            self._record_interrupted_usage()
            await self._session.stop()
            self._session = None
        assert self._backend is not None
        spec = (
            dataclasses.replace(self._spec, call_budget=call_budget)
            if call_budget is not None
            else self._spec
        )
        self._session = self._backend.create(spec)
        await self._session.start()

    async def stream(self, message: str) -> AsyncIterator[Event]:
        """Send a new message and yield events as they arrive."""
        if self._session is None:
            raise RuntimeError("stage is not open; use it as an async context manager")
        said = self.channel.waiting() if self._overheard else []
        for one in said:
            self.channel.record("said", one, stage=self.name)
        await self._session.send(folded_in(message, said))
        try:
            async for event in self._pending_events():
                yield event
        except GeneratorExit:
            self._record_interrupted_usage()
            raise

    async def resume(self, invocation_id: str) -> AsyncIterator[Event]:
        """Resume one interrupted provider invocation."""
        if self._session is None:
            raise RuntimeError("stage is not open; use it as an async context manager")
        resume = getattr(self._session, "resume", None)
        if resume is None:
            raise RuntimeError("the selected backend cannot resume interrupted turns")
        await resume(invocation_id)
        try:
            async for event in self._pending_events():
                yield event
        except GeneratorExit:
            self._record_interrupted_usage()
            raise

    async def _pending_events(self) -> AsyncIterator[Event]:
        from .stalls import ValidationStall

        stall = ValidationStall(self.validation_progress)
        turn = Turn()
        replies = self._session.replies().__aiter__()  # type: ignore[union-attr]
        # A stage may ask for a longer silence than the default, because for some stages silence
        # is the work: a session whose turn is one tool call that fans out to other sessions
        # emits nothing until that call returns, and killing it then throws away everything the
        # delegates proved.
        idle_bound = self._spec.idle_timeout_seconds or STAGE_IDLE_TIMEOUT_SECONDS
        loop = asyncio.get_running_loop()
        if sys.version_info < (3, 11):
            # Python 3.10 reads the stream through _idle_replies_310, which bounds idle time without
            # cancelling this task. The in-task watcher loop below is the 3.11+ path.
            replies = _idle_replies_310(
                replies,
                idle_bound,
                self.name,
                # Read at each timeout, from the same source as the watcher below.
                lambda: self.tool_progress_at() if self.tool_progress_at else 0.0,
            )
            try:
                while True:
                    try:
                        received = await replies.__anext__()
                    except StopAsyncIteration:
                        break
                    except (asyncio.CancelledError, StageIdleTimeout):
                        self._record_interrupted_usage()
                        raise
                    for event in self._events(received, turn):
                        # Stamped with its stage, as in the loop below.
                        event.detail.setdefault("stage", self.name)
                        turn.events.append(event)
                        if self._overheard:
                            self.channel.record(
                                event.kind, event.text, tool=event.tool, **event.detail
                            )
                        yield event
            finally:
                await replies.aclose()
            self.history.append(turn)
            return
        while True:
            # The next reply is awaited in this task, so the model's own context stays one context. A watcher stops it
            # once the bound passes with nobody asked; while a person is asked, it waits on. The task is read before
            # each wait: a generator may be stepped by another task than the one that began it.
            task = asyncio.current_task()
            expired = False
            waiting_since = time.monotonic()

            def expire(
                task: asyncio.Task[Any] | None = task, waiting_since: float = waiting_since
            ) -> None:
                nonlocal watcher, expired
                if _ASKING:
                    watcher = loop.call_later(idle_bound, expire)
                    return
                progress = self.tool_progress_at() if self.tool_progress_at else 0.0
                remaining = idle_bound - (time.monotonic() - max(waiting_since, progress))
                if remaining > 0:
                    watcher = loop.call_later(remaining, expire)
                    return
                expired = True
                if task is not None:
                    task.cancel()

            watcher = loop.call_later(idle_bound, expire)
            try:
                received = await replies.__anext__()
            except StopAsyncIteration:
                break
            except asyncio.CancelledError as exc:
                self._record_interrupted_usage()
                if not expired:
                    raise
                # A reply that lands just as the watcher fires is lost to a timeout: an exact-edge race, accepted.
                if task is not None and hasattr(task, "uncancel") and hasattr(task, "cancelling"):
                    task.uncancel()
                    # Cancelled from outside as well: that cancel stands, never read as an idle stage.
                    if task.cancelling() > 0:
                        raise
                raise StageIdleTimeout(
                    f"{self.name or 'model'} produced no event for {idle_bound:g}s"
                ) from exc
            finally:
                watcher.cancel()
            for event in self._events(received, turn):
                # Which stage this came from, stamped once here rather than by every caller,
                # so a front end showing several stages can tell them apart.
                event.detail.setdefault("stage", self.name)
                turn.events.append(event)
                if self._overheard:
                    self.channel.record(
                        event.kind, event.text, tool=event.tool, **event.detail
                    )
                yield event
                if blocker := stall.observe(event):
                    await self.interrupt_response()
                    self._record_interrupted_usage()
                    turn.outcome, turn.error = "failed", blocker
                    self.history.append(turn)
                    raise StageStalled(blocker)
        self.history.append(turn)

    def _record_interrupted_usage(self) -> None:
        take = getattr(self._session, "take_interrupted_usage", None)
        if take is not None:
            usage = take()
            if usage is not None:
                self._record_usage(usage)

    def _record_usage(self, received: StageDone) -> None:
        spend.record(
            self.name,
            received.cost_usd,
            received.turns,
            received.models,
            received.tokens_in,
            received.tokens_out,
            received.tokens_cached,
            dict(self.tool_calls),
            dict(self.tool_refusals),
            calls=received.calls,
            call_limit=self._spec.call_budget,
        )

    def _events(self, received: Any, turn: Turn) -> list[Event]:
        if isinstance(received, SessionOpened):
            self.session_id = received.session_id or self.session_id
            return []
        if isinstance(received, ModelReply):
            events: list[Event] = []
            for part in received.parts:
                if isinstance(part, Say):
                    turn.text += part.text
                    events.append(
                        Event(
                            TEXT,
                            text=part.text,
                            detail={
                                "partial": part.partial,
                                "event_id": part.event_id,
                                "invocation_id": part.invocation_id,
                                "author": part.author,
                            },
                        )
                    )
                elif isinstance(part, Call):
                    turn.tools_used.append(part.name)
                    self.tool_calls[f"{part.by or 'loop'}:{part.name}"] += 1
                    self._awaiting[part.id] = f"{part.by or 'loop'}:{part.name}"
                    events.append(
                        Event(
                            TOOL,
                            tool=part.name,
                            detail={
                                "target": _target(part.arguments),
                                "arguments": part.arguments,
                                "label": readable(part.name),
                                "call_id": part.id,
                                "invocation_id": part.invocation_id,
                            },
                        )
                    )
            return events
        if isinstance(received, ToolReturned):
            refused_tool = self._awaiting.pop(received.id, "")
            if received.is_error and refused_tool:
                self.tool_refusals[refused_tool] += 1
            # What a tool said back is the only view a caller has of whether the work is
            # going well. Dropping it leaves a run that can only be diagnosed by guessing.
            events = [
                Event(
                    RESULT,
                    text=_shown(_redact_text(received.text, [], [])),
                    detail={
                        "is_error": received.is_error,
                        "call_id": received.id,
                        "invocation_id": received.invocation_id,
                    },
                )
            ]
            path = _saved_path(received.text)
            if path:
                turn.artifacts.append(path)
                events.append(Event(ARTIFACT, detail={"path": path}))
            return events
        if isinstance(received, StageDone):
            # The reported outcome alone is not the outcome. A call that failed upstream can
            # still arrive saying "success", so reporting it verbatim tells somebody their
            # stage worked when nothing happened at all.
            failed = bool(
                received.is_error
                or received.api_error_status
                or received.errors
                or received.outcome in {"failed", "tool_use"}
                or received.outcome.startswith("error")
            )
            turn.outcome = "failed" if failed else received.outcome
            turn.stop_reason = received.outcome
            turn.turns = received.turns
            turn.cost_usd = received.cost_usd
            turn.tokens_in = received.tokens_in
            turn.tokens_out = received.tokens_out
            turn.tokens_cached = received.tokens_cached
            self._record_usage(received)
            turn.error = _why_it_failed(received) if failed else ""
            self.session_id = received.session_id or self.session_id
            self.models_used |= received.models
            billed_what_we_cannot_afford = self.forbidden_models()
            if billed_what_we_cannot_afford:
                logger.error(
                    "STOPPING: the provider billed %s, which this harness may not spend on. "
                    "Asked for %r.",
                    ", ".join(sorted(billed_what_we_cannot_afford)),
                    self._spec.model,
                )
                raise RuntimeError(
                    "the provider billed a model this harness may not spend on: "
                    + ", ".join(sorted(billed_what_we_cannot_afford))
                )
            unexpected = self.unexpected_models()
            return [
                Event(
                    DONE,
                    detail={
                        "outcome": turn.outcome,
                        "stop_reason": received.outcome,
                        "turns": received.turns,
                        "cost_usd": received.cost_usd,
                        "error": turn.error,
                        "api_error_status": received.api_error_status,
                        "models": sorted(received.models),
                        "unexpected_model": sorted(unexpected),
                    },
                )
            ]
        return []

    async def say(
        self, message: str, *, on_event: Callable[[Event], None] | None = None
    ) -> Turn:
        """Send a message and wait for the whole reply."""
        retries = STAGE_IDLE_RETRIES if self._idle_retries is None else self._idle_retries
        for attempt in range(retries + 1):
            try:
                async for event in self.stream(message):
                    if on_event:
                        on_event(event)
                return self.history[-1]
            except StageIdleTimeout:
                if attempt >= retries or (
                    self.idle_retry_allowed is not None and not self.idle_retry_allowed()
                ):
                    raise
                # A timed-out receive has been cancelled and the provider session may still be
                # waiting on a dead stream.  Reusing it can only reproduce the dead stream.
                # Start a clean session and replay the same stage instruction.  Harness writes
                # are named/idempotent and remain protected by their validation gates.
                if self._session is not None:
                    await self._session.stop()
                assert self._backend is not None
                self._session = self._backend.create(self._spec)
                await self._session.start()
        raise AssertionError("unreachable")

    async def resume_turn(
        self,
        invocation_id: str,
        *,
        on_event: Callable[[Event], None] | None = None,
    ) -> Turn:
        """Resume an interrupted invocation and wait for the whole reply."""
        async for event in self.resume(invocation_id):
            if on_event:
                on_event(event)
        return self.history[-1]

    async def interrupt_response(self) -> bool:
        """Interrupt the active model response when the backend supports it."""
        if self._session is None:
            return False
        interrupt = getattr(self._session, "interrupt", None)
        return bool(await interrupt()) if interrupt is not None else False

    def unexpected_models(self) -> set[str]:
        """Models that were billed but not the one asked for."""
        asked = self._spec.model
        if not asked:
            return set()
        return {used for used in self.models_used if asked.split("-2")[0] not in used}

    def forbidden_models(self) -> set[str]:
        """Models the provider actually billed that this harness may not spend on."""
        from .config import FORBIDDEN

        return {
            used
            for used in self.models_used
            if any(word in (used or "").lower() for word in FORBIDDEN)
        }

    @property
    def spent_usd(self) -> float:
        return sum(turn.cost_usd or 0.0 for turn in self.history)

    @property
    def simulator_tokens(self) -> tuple[int, int]:
        """Provider-reported input/output tokens; never inferred from transcript text."""
        return (
            sum(turn.tokens_in for turn in self.history),
            sum(turn.tokens_out for turn in self.history),
        )
