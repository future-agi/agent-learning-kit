"""Read one agent the way a build reads it, and leave its description, with no build after it.

The platform shows an agent's description before any environment exists, and bills the reading
from ``cost.json``. So the reading runs the build's own stage and gate, and every way it can end
leaves the files the platform judges it by: a saved contract is never thrown away and paid for
again, a timeout is never retried as a crash, and the cost on disk is never marked complete
while some of the spend may be missing from it.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import time
from pathlib import Path
from typing import Any

from . import session
from .agent_type_check import EXIT_REFUSED
from .backends import READ_LOOP, CallBudgetSpent, StageDone
from .cli import guidance_text
from .config import reading_effort_for_model
from .failure_file import FAILURE_FILE
from .job import (
    FailureDomain,
    HarnessFailure,
    HarnessJob,
    ProviderExecutionMode,
    SourceKind,
    provider_profile_source,
)
from .reading_entry import (
    EXIT_RETRYABLE,
    READING_JOB_INVALID,
    MaskSecrets,
    ReadingMode,
    _masked,
    limit_seconds,
    reading_failure,
    write_reading_cost,
    write_reading_failure,
)
from .reading_result import (
    CONTRACT_FILE,
    call_limit,
    classify,
    document,
    model_error,
    out_of_turns,
    saved_file,
)
from .session import DONE, RESULT, TOOL, Event, Stage, StageIdleTimeout
from .source_folder import refuse_unusable_folder
from .sources import resolve as resolve_source
from .understand import READER, SUBMIT_REMINDER, open_stage, opening, reading_settings

logger = logging.getLogger(__name__)
logger.addFilter(MaskSecrets())

READING_SOURCE_EMPTY = "reading_source_empty"
AGENT_READING_TIMED_OUT = "agent_reading_timed_out"
AGENT_READING_CRASHED = "agent_reading_crashed"

_LIMIT_ENV = "ALK_READING_MAX_DURATION_SECONDS"
_DEFAULT_SOFT_LIMIT_SECONDS = 1800.0
# Model calls one reading may make, its readers' included, set by the platform. The default is a
# first number: readings so far took 13 to 24 calls, and a real repository will need more.
CALL_LIMIT_ENV = "ALK_READING_MAX_MODEL_CALLS"
HOSTED_CALL_LIMIT_ENV = "ALK_HOSTED_READING_MAX_MODEL_CALLS"
DEFAULT_CALL_LIMIT = 60
# A reader's own turns in a reading. Readers measured so far used 4 to 8 calls; one that wanders
# is stopped and reports what it has, and the reading keeps calls to save. A build's keeps its own.
READER_CALL_LIMIT = 12
# Readers running at once in a reading. Where the budget can only be counted as calls arrive, one
# call per loop running may land past it when the reading is stopped, so this bounds the overshoot.
READERS_AT_ONCE = 4
# The hard limit outlasts the soft one by the longest stop (the interrupt, the wait after it and
# the close: 90 s) and room for the saved contract's document after it, whose framework scan can
# take well over a minute on a crafted repository, so a reading that stops itself is never cut
# off by the helper first.
_HARD_LIMIT_MARGIN_SECONDS = 300.0
_INTERRUPT_SECONDS = 10.0
_INTERRUPT_WAIT_SECONDS = 60.0
# Ours, not the SDK's: its close is shielded and has no bound of its own. With it the decision
# comes by soft + 90 s, which leaves the rest of the margin to the document.
_CLOSE_SECONDS = 20.0



def _soft_limit() -> float:
    # The helper reads the same variable the same way for its own limit.
    return limit_seconds(_LIMIT_ENV, _DEFAULT_SOFT_LIMIT_SECONDS)


def _explicit_call_limit() -> int | None:
    for env_name in (CALL_LIMIT_ENV, HOSTED_CALL_LIMIT_ENV):
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            continue
        try:
            calls = int(raw)
        except ValueError:
            calls = 0
        if calls > 0:
            return calls
        logger.warning(
            "%s is not a positive whole number; using %d", env_name, DEFAULT_CALL_LIMIT
        )
        return None
    return None


def call_limit_setting() -> int:
    """The calls ``ALK_READING_MAX_MODEL_CALLS`` names when a positive whole number, else 60.

    Anything else falls back to the default rather than to no limit, so a mistyped setting never
    lets a reading run unbounded.
    """
    explicit = _explicit_call_limit()
    return explicit if explicit is not None else DEFAULT_CALL_LIMIT


def _hosted(job: HarnessJob) -> bool:
    return (
        job.agent.mode is ProviderExecutionMode.CONNECT_ONLY
        and job.source.kind is SourceKind.PROVIDER
        and provider_profile_source(job.agent) is not None
    )


def _profile(job: HarnessJob, profile_cache: Path | None) -> dict[str, object] | None:
    if not _hosted(job):
        return None
    from .authoring_entrypoint import _load_provider_import_profile

    try:
        return _load_provider_import_profile(job, None, profile_cache)
    except (RuntimeError, OSError, ValueError) as exc:
        logger.warning(
            "hosted agent profile could not be loaded: class=%s",
            type(exc).__name__,
            exc_info=True,
        )
        return None


def _check_job(job: HarnessJob) -> HarnessFailure | None:
    if _hosted(job):
        return None
    if provider_profile_source(job.agent) is not None:
        # The build adds a profile to what it reads in a repository, which a reading never loads.
        return reading_failure(
            FailureDomain.PLATFORM_SYNC,
            READING_JOB_INVALID,
            "A reading without a build reads an agent from its repository only. This job's agent "
            "is also described outside its repository (by its provider, or by a prompt in the "
            "job), so it needs a build.",
            retryable=False,
        )
    if job.source.kind in (SourceKind.GITHUB, SourceKind.ARCHIVE):
        return None
    return reading_failure(
        FailureDomain.PLATFORM_SYNC,
        READING_JOB_INVALID,
        f"An agent is read from a GitHub repository or an upload, not from a "
        f"{job.source.kind.value} source.",
        retryable=False,
    )


class _ReadingStage(Stage):
    """The build's reading stage, with each turn's own spend kept, and no turn ever replayed."""

    def __init__(
        self,
        spec: Any,
        *,
        name: str,
        backend: Any,
    ) -> None:
        # Never replayed after a quiet stream: a replayed turn is paid for again.
        super().__init__(spec, name=name, backend=backend, idle_retries=0)
        self.done: list[StageDone] = []
        self.in_flight = False
        self.opened = False
        # Set when a backend that counts calls as they arrive says a call went past the budget.
        self.budget_reached = asyncio.Event()
        self._calls_reported = 0

    async def __aenter__(self) -> "_ReadingStage":
        await super().__aenter__()
        self.opened = True
        return self

    def calls_made(self) -> int:
        """Model calls the reading made, as far as the backend has reported them."""
        return max(self._calls_reported, sum(int(done.calls or 0) for done in self.done))

    def _events(self, received: Any, turn: Any) -> list[Any]:
        if isinstance(received, CallBudgetSpent):
            self._calls_reported = max(self._calls_reported, received.calls)
            self.budget_reached.set()
            return []
        if not isinstance(received, StageDone):
            return super()._events(received, turn)
        # Each backend reports a turn's own figures (the Claude backend takes the difference of
        # the CLI's running totals itself), so a turn is kept as reported.
        done = received
        events = super()._events(done, turn)
        self.done.append(done)
        self.in_flight = False
        return events

    async def say(self, message: str, **kwargs: Any) -> Any:
        self.in_flight = True
        return await super().say(message, **kwargs)


def _source_has_files(source: Path) -> bool:
    try:
        return source.is_dir() and next(source.iterdir(), None) is not None
    except OSError:
        # Read as empty, so retryable: a source the sandbox can't list yet may be listable next time.
        return False


def _reminder_due(stage: _ReadingStage, output: Path, stopping: asyncio.Event) -> bool:
    if saved_file(output) or stopping.is_set():
        return False
    opened = stage.done[-1] if stage.done else None
    # An error flag with no status may have passed; one nudge costs less than a whole retry.
    # A read-loop stop still has turn/call budget left, so give the model one chance to save
    # (ClaudeSession.send keeps the streak so another redundant Read stops immediately on call 1).
    return opened is None or (
        opened.api_error_status is None
        and (opened.outcome == READ_LOOP or not out_of_turns(opened))
    )


class _ReadingProgress:
    """Concise, secret-masked progress lines emitted while an unattended reading runs."""

    def __init__(self, source_root: Path, output: Path) -> None:
        self._source_root = source_root
        self._output = output
        self._steps = 0
        self._pending: dict[str, str] = {}

    @staticmethod
    def _clean_snippet(text: str, limit: int) -> str:
        # Mask before normalizing and truncating so a secret straddling the cut boundary cannot
        # survive half-matched.
        return " ".join(_masked(text).split())[:limit]

    def _relative(self, raw_path: str) -> str:
        try:
            return Path(raw_path).resolve().relative_to(self._source_root).as_posix()
        except (OSError, ValueError):
            return raw_path

    def _format_target(self, tool: str, detail: dict[str, Any]) -> str:
        if tool == "mcp__contract__submit_contract":
            return ""
        args = detail.get("arguments")
        if isinstance(args, dict):
            if tool in ("Agent", "Task"):
                subagent = self._clean_snippet(str(args.get("subagent_type") or ""), 40)
                desc = self._clean_snippet(str(args.get("description") or ""), 80)
                if subagent and desc:
                    return f"{subagent}: {desc}"
                return subagent or desc
            raw_path = args.get("file_path") or args.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                shown = self._clean_snippet(self._relative(raw_path.strip()), 120)
                pattern = args.get("pattern")
                if isinstance(pattern, str) and pattern.strip() and tool in ("Glob", "Grep"):
                    clean_pattern = self._clean_snippet(pattern, 60)
                    return self._clean_snippet(f"{clean_pattern} in {shown}", 120)
                return shown
            pattern = args.get("pattern")
            if isinstance(pattern, str) and pattern.strip():
                return self._clean_snippet(pattern, 120)
        target = str(detail.get("target") or "").strip()
        if not target:
            return ""
        return self._clean_snippet(self._relative(target), 120)

    def __call__(self, event: Event) -> None:
        if event.kind == TOOL:
            self._steps += 1
            call_id = str(event.detail.get("call_id") or "")
            if call_id:
                self._pending[call_id] = event.tool
            label = str(event.detail.get("label") or event.tool or "tool")
            target = self._format_target(event.tool, event.detail)
            if target:
                logger.info("reading step %d: %s (%s)", self._steps, label, target)
            else:
                logger.info("reading step %d: %s", self._steps, label)
            return
        if event.kind == RESULT:
            call_id = str(event.detail.get("call_id") or "")
            tool_name = self._pending.pop(call_id, "")
            if tool_name == "mcp__contract__submit_contract":
                if event.detail.get("is_error"):
                    logger.info("reading: submit_contract validation failed, retrying")
                else:
                    saved = saved_file(self._output)
                    if saved == FAILURE_FILE:
                        logger.info("reading: agent refused")
                    elif saved == CONTRACT_FILE:
                        logger.info("reading: contract saved")
            return
        if event.kind == DONE:
            logger.info(
                "reading turn finished: outcome=%s turns=%s",
                event.detail.get("outcome") or "unknown",
                event.detail.get("turns") or 0,
            )


async def _converse(
    stage: _ReadingStage,
    message: str,
    output: Path,
    stopping: asyncio.Event,
    *,
    on_event: Any = None,
) -> None:
    from .backends import is_trailing_model_turn_error

    # The session lives inside this task, so cancelling the task closes it.
    async with stage:
        await stage.say(message, on_event=on_event)
        if (
            not saved_file(output)
            and not stopping.is_set()
            and not stage.budget_reached.is_set()
            and stage.done
            and is_trailing_model_turn_error(
                stage.done[-1].errors, stage.done[-1].api_error_status
            )
        ):
            total_budget = int(stage.spec.call_budget or 0)
            if total_budget > 0:
                remaining_calls = total_budget - stage.calls_made()
                can_retry = remaining_calls > 0
                next_budget = remaining_calls
            else:
                can_retry = True
                next_budget = 0
            if can_retry:
                logger.warning(
                    "reading hit Vertex trailing-model-turn HTTP 400; retrying once in a fresh "
                    "stateless session (remaining_call_budget=%d)",
                    next_budget,
                )
                await stage.reset_stateless_session(call_budget=next_budget)
                await stage.say(message, on_event=on_event)
        if _reminder_due(stage, output, stopping):
            logger.info("reading: prompting model to submit contract")
            await stage.say(SUBMIT_REMINDER, on_event=on_event)


async def _stop(
    stage: _ReadingStage, task: asyncio.Task[None], stopping: asyncio.Event, wait: float
) -> None:
    # Set first, so a turn ending now doesn't earn the reminder.
    stopping.set()
    # Its own task, waited on with a bound: wait_for would wait again for a cancel the interrupt
    # swallows. A Ctrl-C here reaches `_read`, which lets it through.
    interrupting = asyncio.ensure_future(stage.interrupt_response())
    bound = min(wait, _INTERRUPT_SECONDS)
    await asyncio.wait({interrupting}, timeout=bound)
    if not interrupting.done():
        interrupting.cancel()
        logger.warning("the reading's stop was not delivered within %g s", bound)
    elif interrupting.cancelled() or interrupting.exception() is not None:
        # A stop that can't be delivered still ends the reading as stopped, not as a crash.
        logger.warning(
            "the reading's stop was not delivered",
            exc_info=None if interrupting.cancelled() else interrupting.exception(),
        )
    await asyncio.wait({task}, timeout=wait)
    # Closed before the files are read, so a late tool call is unlikely to save after the
    # decision. The close is bounded, though: a session that hangs closing must not keep the
    # reading from deciding; a session that outlives the bound is cancelled, with every other
    # task, before the reading returns (`_stop_the_rest`).
    task.cancel()
    closing = min(wait, _CLOSE_SECONDS)
    await asyncio.wait({task}, timeout=closing)
    if not task.done():
        logger.warning("the stopped reading's session did not close within %g s", closing)
    elif not task.cancelled() and task.exception() is not None:
        logger.warning("the stopped reading ended with an error", exc_info=task.exception())


def _stop_the_rest() -> None:
    # Every task on this loop but this one is cancelled, ahead of the next loop turn, so no
    # late tool call can change the files the reading decided on. asyncio.run's shutdown
    # reaches the same tasks a moment later and cancels any still pending a second time, so a
    # cleanup that catches the first cancel and then awaits may be cut short. It relies on `_read` running as asyncio.run's main task.
    # The precondition: every tool call runs as a task on this loop and honours a cancel.
    # The reading's Gemini tools are pinned to run on its loop (ADK's tool_thread_pool_config
    # applies only to live mode in 2.7.1, which the reading doesn't use); its Claude tools run
    # in the SDK's MCP server task on the same loop. The contract save is pinned to write
    # nothing when cancelled at any of its waits. A tool that runs on another thread's loop,
    # or swallows its cancel, is not covered by the guard. Shown against the locked versions.
    this = asyncio.current_task()
    for other in asyncio.all_tasks():
        if other is not this:
            other.cancel()


def _timed_out(output: Path, soft_limit: float) -> int:
    write_reading_failure(
        reading_failure(
            FailureDomain.INFRASTRUCTURE,
            AGENT_READING_TIMED_OUT,
            f"The agent reading ran past its {soft_limit:g} s limit without saving the agent's "
            "description, and was stopped.",
            retryable=False,
        ),
        output,
    )
    return EXIT_REFUSED


async def _reading(
    job: HarnessJob,
    source: Path,
    output: Path,
    started: float,
    soft_limit: float,
    wait: float,
    profile: dict[str, object] | None = None,
) -> tuple[int, bool]:
    """The exit code, and whether every turn's spend is known to be in the cost file."""
    name = str(job.metadata.get("agent_name") or source.name)
    if _hosted(job):
        if profile is None:
            write_reading_failure(
                reading_failure(
                    FailureDomain.PLATFORM_SYNC,
                    READING_JOB_INVALID,
                    "The platform sends the provider's definition with the reading, and this "
                    "one came without it, or with one that could not be read.",
                    retryable=False,
                ),
                output,
            )
            return EXIT_REFUSED, True
        agent_source = resolve_source(
            "provider", name=name, profile=profile, scratch=source
        )
    # Before the folder check, so an upload that hasn't arrived isn't blamed on the folder.
    elif not _source_has_files(source):
        write_reading_failure(
            reading_failure(
                FailureDomain.PLATFORM_SYNC,
                READING_SOURCE_EMPTY,
                "The agent's source was missing or empty, so there was nothing to read. "
                "It may not have arrived yet.",
                retryable=True,
            ),
            output,
        )
        return EXIT_RETRYABLE, True
    elif refuse_unusable_folder(source, job.source.subfolder, output):
        return EXIT_REFUSED, True
    else:
        agent_source = resolve_source(
            "repo", name=name, root=source, subfolder=job.source.subfolder
        )

    backend = session.resolve()
    # Opened as the build opens its own reading, turns, thinking and setup rule included, so a
    # contract saved here is one the build's gate would have kept.
    opened, _ = open_stage(agent_source, out=output, **reading_settings(job))
    # One budget for the whole reading, its readers' calls and the reminder's included.
    explicit_limit = _explicit_call_limit()
    opened.spec.call_budget = (
        explicit_limit if explicit_limit is not None else DEFAULT_CALL_LIMIT
    )
    if explicit_limit is not None and explicit_limit > opened.spec.max_turns:
        opened.spec.max_turns = explicit_limit
    opened.spec.workers_at_once = READERS_AT_ONCE
    # Unattended reading ends as soon as submit_contract saves cleanly, skipping an extra full-
    # context closing turn.
    opened.spec.extra_terminal_save_tools = frozenset({"mcp__contract__submit_contract"})
    opened.spec.effort = reading_effort_for_model(opened.spec.model)
    reader = opened.spec.workers.get(READER)
    if reader is not None:
        reader.max_turns = READER_CALL_LIMIT
    stage = _ReadingStage(
        opened.spec,
        name=opened.name,
        backend=backend,
    )
    stopping = asyncio.Event()
    progress = _ReadingProgress(source.resolve(), output)
    logger.info(
        "reading agent %s (source=%s, call_budget=%d)",
        name,
        agent_source.kind,
        opened.spec.call_budget,
    )
    # The build's opening, the job's guidance included: a generic job's runtime advice changes
    # what the contract records.
    message = opening(agent_source) + guidance_text(job.authoring_guidance())
    task = asyncio.create_task(
        _converse(stage, message, output, stopping, on_event=progress)
    )
    reached = asyncio.ensure_future(stage.budget_reached.wait())
    try:
        await asyncio.wait(
            {task, reached},
            timeout=max(0.0, started + soft_limit - time.monotonic()),
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        reached.cancel()

    if not task.done():
        # The time limit, or the call budget on a backend that can only count calls as they
        # arrive: stopped the same way, and what was saved is kept the same way.
        out_of_calls = stage.budget_reached.is_set()
        await _stop(stage, task, stopping, wait)
        # A request cut off by the stop may be billed without being in the last total.
        saved = saved_file(output)
        if saved == FAILURE_FILE:
            return EXIT_REFUSED, False
        if saved == CONTRACT_FILE:
            return document(job, source, output, profile=profile), False
        if out_of_calls:
            return call_limit(output, stage), False
        return _timed_out(output, soft_limit), False

    error = task.exception()
    if error is not None and not stage.opened:
        # Nothing reached the provider, so the fault is the reading's own: a crash, retried once.
        raise error
    if isinstance(error, StageIdleTimeout):
        # The quiet turn's spend never arrived; what was saved before it still stands.
        saved = saved_file(output)
        if saved == FAILURE_FILE:
            return EXIT_REFUSED, False
        if saved == CONTRACT_FILE:
            return document(job, source, output, profile=profile), False
        return (
            model_error(
                output,
                "The model stopped responding before the agent's description was saved "
                f"({error}).",
                retryable=True,
            ),
            False,
        )
    # A request cut with no status may still be billed, and its total never reached us.
    complete = (
        error is None
        and not stage.in_flight
        and not any(
            done.is_error and done.api_error_status is None and not out_of_turns(done)
            for done in stage.done
        )
    )
    return classify(job, source, output, stage, error, profile=profile), complete


async def _read(
    job: HarnessJob,
    source: Path,
    output: Path,
    *,
    interrupt_wait: float,
    profile_cache: Path | None = None,
) -> int:
    # The same instant the helper's hard limit counts from, give or take a few lines.
    started = time.monotonic()
    output = Path(output)
    code, complete = EXIT_RETRYABLE, False
    profile = None
    try:
        try:
            profile = _profile(job, profile_cache)
            code, complete = await _reading(
                job,
                Path(source),
                output,
                started,
                _soft_limit(),
                interrupt_wait,
                profile,
            )
        except (Exception, asyncio.CancelledError) as exc:
            # A contract the gate saved is paid for; a crash would have the platform pay again.
            # A cancel leaking out of the session is the same: the saved contract still stands.
            # A cancel of this task itself (a Ctrl-C) is let through, the saved files as they are.
            # (3.10 has no `cancelling`, and there a Ctrl-C is raised as itself, not as a cancel.)
            current = asyncio.current_task()
            if saved_file(output) != CONTRACT_FILE or (
                isinstance(exc, asyncio.CancelledError)
                and getattr(current, "cancelling", lambda: 0)()
            ):
                raise
            logger.warning(
                "reading fault after a saved contract: class=%s", type(exc).__name__, exc_info=True
            )
            code, complete = document(job, Path(source), output, profile=profile), False
    finally:
        _stop_the_rest()
        # The work owns the final cost file, on every way out.
        write_reading_cost(output, complete=complete)
    return code


def _read_agent(*, interrupt_wait: float = _INTERRUPT_WAIT_SECONDS) -> ReadingMode:
    return ReadingMode(
        name="read_agent",
        check_job=_check_job,
        work=functools.partial(_read, interrupt_wait=interrupt_wait),
        # The helper reads the variable when the reading starts, as the work does, so its
        # limit is always the reading's own plus the margin.
        time_limit_seconds=_DEFAULT_SOFT_LIMIT_SECONDS,
        timed_out_code=AGENT_READING_TIMED_OUT,
        timed_out_retryable=False,
        crashed_code=AGENT_READING_CRASHED,
        limit_env=_LIMIT_ENV,
        limit_margin_seconds=_HARD_LIMIT_MARGIN_SECONDS,
    )


READ_AGENT = _read_agent()
