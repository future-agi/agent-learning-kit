"""The Claude Code backend: the loop this harness grew up on.

Adapts the neutral ``SessionSpec`` to ``ClaudeAgentOptions`` exactly the way the stages built
them before the seam existed: same gate hooks, same permission callback, same provider env,
same disallowed list. With ``ALK_HARNESS`` unset this backend runs, so nothing here may drift
from what the stages did on their own.

Claude Code supplies Read/Glob/Grep and AskUserQuestion itself, so builtins are granted by
name rather than implemented here.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import shutil
import sys
import tempfile
import warnings
from typing import Any, AsyncIterator

from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    SdkMcpTool,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
)

try:
    from claude_agent_sdk.types import CanUseToolShadowedWarning
except ImportError:  # pragma: no cover - older SDK without this warning class
    CanUseToolShadowedWarning = None  # type: ignore[assignment,misc]

from fi import agentcc

from .base import (
    ASK_TOOL,
    CALL_BUDGET_SPENT,
    DELEGATE_TOOL,
    KNOWN_BUILTINS,
    MOST_WORKERS_AT_ONCE,
    READ_LOOP,
    Call,
    CallBudgetSpent,
    ModelReply,
    Say,
    SessionOpened,
    SessionSpec,
    StageDone,
    TERMINAL_SAVE_TOOLS,
    ToolReturned,
    ToolServer,
    WorkerSpec,
    tool_input_schema,
)
from .claude_rereads import Rereads, guard_rereads
from .files import internal_read_rules, secret_read_rules

logger = logging.getLogger(__name__)

# The loop is Claude Code; the model it bills is not.
DEFAULT_MODEL = "gemini-3.7-flash"

# The SDK reports its worker tool under either name depending on version, so both are granted.
DELEGATION_TOOLS = ("Agent", "Task")
_DISCONNECT_TIMEOUT_SECONDS = 30.0


def _can_reach_its_workers(spec: SessionSpec, allowed: list[str]) -> None:
    """Refuse a session whose workers it has no way to call."""
    if not spec.workers:
        return
    reachable = set(allowed)
    if reachable & set(DELEGATION_TOOLS):
        return
    if any(name in DELEGATION_TOOLS for name in reachable):
        return
    raise ValueError(
        f"this stage has workers ({', '.join(sorted(spec.workers))}) and no way to call them: "
        "no delegation tool is reachable, so it can only read. Reachable: "
        f"{sorted(reachable)}"
    )


def _gateway_compatible_schema(value: Any) -> Any:
    def normalize(item: Any) -> Any:
        if isinstance(item, list):
            return [normalize(entry) for entry in item]
        if not isinstance(item, dict):
            return item
        result = {key: normalize(entry) for key, entry in item.items()}
        kind = result.get("type")
        if isinstance(kind, list):
            concrete = [entry for entry in kind if entry != "null"]
            if len(concrete) == 1:
                result["type"] = concrete[0]
        enum = result.get("enum")
        if isinstance(enum, list) and None in enum:
            result["enum"] = [entry for entry in enum if entry is not None]
        return result

    return normalize(tool_input_schema(value))


# The SDK refuses any one line of the CLI's stream-json output over its buffer (1 MiB by default)
# with CLIJSONDecodeError, which fails the whole turn. Eager session storage also mirrors the
# system prompt in one transcript_mirror frame, before any model/tool output (TH-14896).
# Adaptation uses a compact prompt; keep headroom for other prompts and large tool replies.
_CLI_MESSAGE_BUFFER_BYTES = 32 * 1024 * 1024


def _sdk_server(server: ToolServer, *, gateway_compatible: bool = False) -> Any:
    """A ToolServer as the in-process MCP server the SDK routes calls to."""
    return create_sdk_mcp_server(
        name=server.name,
        version=server.version,
        tools=[
            SdkMcpTool(
                name=spec.name,
                description=spec.description,
                input_schema=(
                    _gateway_compatible_schema(spec.input_schema)
                    if gateway_compatible
                    else spec.input_schema
                ),
                handler=spec.handler,
            )
            for spec in server.tools
        ],
    )


def _worker_effort(worker: WorkerSpec, parent: SessionSpec) -> str | None:
    if not parent.effort:
        return None
    from ..config import reading_effort_for_model

    effective_model = (
        parent.model
        if not worker.model or worker.model.strip().lower() == "inherit"
        else worker.model
    )
    return reading_effort_for_model(effective_model)


def _definition(worker: WorkerSpec, parent: SessionSpec) -> AgentDefinition:
    """A ``WorkerSpec`` as this SDK's own sub-agent definition."""
    tools = [name for name in worker.granted(parent) if name != DELEGATE_TOOL]
    # Only when the worker itself asks for it, never inherited from the stage.
    if DELEGATE_TOOL in (worker.builtins or ()):
        tools.extend(DELEGATION_TOOLS)
    return AgentDefinition(
        description=worker.description,
        prompt=worker.instructions,
        tools=tools,
        mcpServers=list(worker.servers or parent.servers),
        model=worker.model or "inherit",
        maxTurns=worker.max_turns,
        background=False,
        effort=_worker_effort(worker, parent),
    )


def _said(text: str, *, is_error: bool = False) -> dict[str, Any]:
    """A tool result in the shape every harness tool already returns."""
    reply: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        reply["is_error"] = True
    return reply


def _child_of(parent: SessionSpec, worker: WorkerSpec) -> SessionSpec:
    """The session one worker runs in, falling back to the parent's settings."""
    return SessionSpec(
        system_prompt=worker.instructions,
        servers=dict(worker.servers or parent.servers),
        builtins=tuple(
            name for name in (worker.builtins or parent.builtins) if name != DELEGATE_TOOL
        ),
        cwd=parent.cwd,
        max_turns=worker.max_turns,
        model=worker.model or parent.model,
        ask=parent.ask,
        gated=parent.gated,
        thinking=parent.thinking,
        effort=_worker_effort(worker, parent),
        permission_override=parent.permission_override,
        idle_timeout_seconds=parent.idle_timeout_seconds,
        read_root=worker.read_root or parent.read_root,
        read_hint_roots=parent.read_hint_roots,
    )


def _flattened(content: Any) -> str:
    """A tool result's content as one string, however the SDK packaged it."""
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return content if isinstance(content, str) else str(content)


class _CallCount:
    """Model calls a session has made, its sub-agents' included, held to its budget.

    The CLI makes the calls itself and offers no hook before one, so a call is counted when its
    reply reaches the stream: one per provider message id, since the CLI splits one reply into a
    message per content block under the same id. A message without an id counts on its own,
    which can only count more, never fewer. A sub-agent's closing reply may never reach the stream,
    so its delegate tool's result counts one more call unless the stream shows there was none
    (``_closing_reply``).

    The call that reaches the budget is still inside it and finishes what it asked for, as on the
    Gemini backend, where the budget-th call is made and only the one after it is refused. A call
    past the budget ends the session: Gemini refuses it unsent; here it is seen, its tools are
    refused, and the caller stops the session.
    """

    def __init__(self, budget: int) -> None:
        self.budget = budget
        self.total = 0
        self._numbers: dict[str, int] = {}
        self._tools_inside: set[str] = set()
        self._tool_calls: dict[str, int] = {}
        # The number of the call the last message seen belongs to.
        self.latest = 0

    @property
    def spent(self) -> bool:
        """The budget is reached: any call not yet counted is past it."""
        return self.budget > 0 and self.total >= self.budget

    @property
    def past(self) -> bool:
        """A call past the budget has been counted."""
        return self.budget > 0 and self.total > self.budget

    def see(self, received: AssistantMessage) -> bool:
        """Count ``received`` if it is a new call; True when it was one."""
        message_id = getattr(received, "message_id", None)
        new = not message_id or message_id not in self._numbers
        if new:
            self.total += 1
            if message_id:
                self._numbers[message_id] = self.total
        number = self._numbers[message_id] if message_id else self.total
        self.latest = number
        for block in received.content:
            if isinstance(block, ToolUseBlock):
                self._tool_calls[block.id] = number
                if self.budget <= 0 or number <= self.budget:
                    self._tools_inside.add(block.id)
        return new

    def call_of(self, tool_use_id: str | None) -> int | None:
        """The model-call number that issued ``tool_use_id``, or None if not yet seen."""
        return self._tool_calls.get(tool_use_id) if tool_use_id else None

    def add(self, calls: int) -> None:
        """Count calls made whose replies never reach the stream."""
        self.total += calls

    def may_run(self, tool_use_id: str | None) -> bool:
        """Whether a tool may run: always before the budget is reached, and after it only when
        the call that asked for it was inside the budget. A tool whose call is not counted yet
        belongs to a call past the budget, since every call up to it has been counted."""
        return not self.spent or (tool_use_id is not None and tool_use_id in self._tools_inside)


def _closing_reply(is_error: bool, calls: list[bool], limit: int | None) -> int:
    """The model calls a sub-agent made for its closing reply that the stream did not show, 1 or 0.

    ``calls`` says, for each of the sub-agent's calls seen in the stream in order, whether it asked
    for a tool; ``limit`` is the turn limit the kit set for it, None when not known.

    A sub-agent that ends by answering makes one last call for that answer, and the CLI may hand
    the answer back only as the delegate tool's result, never in the stream. Only the stream is
    evidence that no such call was missed, and the result's own text and status are not read:

    - refused or failed: 0;
    - its last call seen asked for no tool, so that call was its answer and is counted already: 0;
    - its calls seen reached its turn limit, so it had no turn left to answer with: 0;
    - anything else, an empty answer included: 1, and with a warning when the limit is not known.

    So a change in the CLI can make the count high, never quietly low.
    """
    if is_error:
        return 0
    if calls and not calls[-1]:
        return 0
    if limit is None:
        logger.warning(
            "a sub-agent's turn limit is not known; its result is counted as one model call"
        )
        return 1
    return 0 if len(calls) >= limit else 1


# Minimum budget before soft call-budget nudging / late delegation throttling kicks in, so small
# budgets (and unit tests) keep exact hard-limit semantics.
_BUDGET_NUDGE_MIN = 16
_DELEGATION_CUTOFF_MIN_BUDGET = 20
_CONTRACT_SAVE_TOOL = "mcp__contract__submit_contract"


def _filter_non_claude_stderr(line: str) -> None:
    """Forward CLI stderr while dropping expected non-Claude model notices."""
    if line.lstrip().startswith("[claude-code:unrecognized_model]"):
        return
    sys.stderr.write(line if line.endswith("\n") else f"{line}\n")
    sys.stderr.flush()


def _refuse_after_budget(
    options: ClaudeAgentOptions,
    calls: _CallCount,
    *,
    extra_save_tools: frozenset[str] = frozenset(),
) -> None:
    """Refuse every tool a call past the budget asks for: a guard against a late save, not the
    stop. The call that reaches the budget keeps its tools, so a save made on it still counts.

    For larger budgets, also stop late sub-agent launches when little budget remains and inject a
    one-line PreToolUse warning once 70% of the call budget is spent so the model submits before
    hitting the hard limit.

    A refused call is answered with another call, so the caller still has to stop the session.
    """
    from claude_agent_sdk.types import HookMatcher

    allowed = set(options.allowed_tools or ())
    save_hint = (
        _CONTRACT_SAVE_TOOL
        if _CONTRACT_SAVE_TOOL in allowed
        else "the stage's save tool"
    )
    save_tools = TERMINAL_SAVE_TOOLS | {_CONTRACT_SAVE_TOOL} | extra_save_tools

    async def refuse(payload: dict[str, Any], tool_use_id: Any, _context: Any) -> dict[str, Any]:
        if not calls.may_run(tool_use_id or payload.get("tool_use_id")):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"This session's budget of {calls.budget} model calls is spent, so no tool "
                        "runs now."
                    ),
                }
            }
        if calls.budget <= 0:
            return {}
        tool_name = str(payload.get("tool_name") or "")
        remaining = max(0, calls.budget - calls.total)
        # Once little call budget remains, prevent new sub-agents from burning the rest of the
        # session before the main thread can save.
        if (
            calls.budget >= _DELEGATION_CUTOFF_MIN_BUDGET
            and tool_name in DELEGATION_TOOLS
            and remaining <= max(12, calls.budget // 4)
        ):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"Only {remaining} of {calls.budget} model calls remain in this session. "
                        f"Do not spawn another sub-agent; finish directly and call {save_hint} now."
                    ),
                }
            }
        if (
            calls.budget >= _BUDGET_NUDGE_MIN
            and calls.total >= int(calls.budget * 0.70)
            and tool_name not in save_tools
        ):
            if payload.get("agent_id"):
                nudge = (
                    f"Call budget warning: {calls.total} of {calls.budget} shared session model "
                    f"calls used ({remaining} remaining). Wrap up and report your findings to "
                    "the parent immediately."
                )
            else:
                nudge = (
                    f"Call budget warning: {calls.total} of {calls.budget} model calls used "
                    f"({remaining} remaining). Stop exploring and call {save_hint} within the "
                    "next 1-2 turns so your work is saved before the limit stops the session."
                )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "additionalContext": nudge,
                }
            }
        return {}

    hooks = dict(options.hooks or {})
    hooks["PreToolUse"] = [*hooks.get("PreToolUse", []), HookMatcher(hooks=[refuse])]
    options.hooks = hooks


def _stop_after_terminal_save(
    options: ClaudeAgentOptions,
    terminal_save_tools: frozenset[str],
    stopped: list[bool],
) -> None:
    """Stop Claude Code synchronously after a terminal save succeeds, before it sends another
    full-context API turn."""
    from claude_agent_sdk.types import HookMatcher

    if not (set(options.allowed_tools or ()) & terminal_save_tools):
        return

    async def stop_after_save(
        payload: dict[str, Any], _tool_use_id: Any, _context: Any
    ) -> dict[str, Any]:
        if payload.get("agent_id"):
            return {}
        if str(payload.get("tool_name") or "") not in terminal_save_tools:
            return {}
        response = payload.get("tool_response")
        if isinstance(response, dict) and response.get("is_error"):
            return {}
        stopped.append(True)
        return {"continue_": False, "stopReason": "terminal save succeeded"}

    hooks = dict(options.hooks or {})
    hooks["PostToolUse"] = [*hooks.get("PostToolUse", []), HookMatcher(hooks=[stop_after_save])]
    options.hooks = hooks


class ClaudeSession:
    """One Claude Code session, translated to the neutral reply vocabulary."""

    def __init__(
        self,
        options: ClaudeAgentOptions,
        *,
        reported_model: str | None = None,
        streaming: bool = False,
        interrupt_on_terminal_save: bool = True,
        terminal_save_tools: frozenset[str] = TERMINAL_SAVE_TOOLS,
        stopped_by_hook: list[bool] | None = None,
        calls: _CallCount | None = None,
        rereads: Rereads | None = None,
        owned_config_dir: str | None = None,
    ) -> None:
        self._options = options
        self._owned_config_dir = owned_config_dir
        self._calls = calls or _CallCount(0)
        self._rereads = rereads
        self._reported_model = reported_model
        self._streaming = streaming
        self._interrupt_on_terminal_save = interrupt_on_terminal_save
        self._terminal_save_tools = terminal_save_tools
        self._stopped_by_hook = stopped_by_hook if stopped_by_hook is not None else []
        self._client: ClaudeSDKClient | None = None
        self._mirror_errors: list[str] = []
        self._tool_names: dict[str, str] = {}
        # For each delegate tool call: the worker it sent out, and that worker's calls seen in the
        # stream, by their number in the count, with whether each asked for a tool.
        self._sent_to: dict[str, str] = {}
        self._worker_calls: dict[str, dict[int, bool]] = {}
        self._terminal_save_succeeded = False
        # The CLI reports running totals within one connection, so a result's own counts are its
        # totals less the last ones seen. None until this connection's first report.
        self._so_far: dict[str, int] | None = None
        # A resumed connection's totals may carry the old process's turns on (SDK 0.2.176 on).
        self._resumed = bool(getattr(options, "resume", None))
        # Set when a result's own counts could not be read: its turn is then unpriced, not free.
        self._unread = False
        self._so_far = self._carried()

    def _carried(self) -> dict[str, int] | None:
        """The last totals the resumed provider session reported, the baseline its first result's
        totals carry on from; None for a fresh session or one whose totals were never kept."""
        resume = getattr(self._options, "resume", None)
        if not resume:
            return None
        return _kept_totals(self._options).get(str(resume))

    async def start(self) -> None:
        # A new process starts its own totals; a resumed one carries on from the kept ones.
        self._so_far = self._carried()
        self._client = ClaudeSDKClient(options=self._options)
        # `can_use_tool` stays wired alongside `allowed_tools` so `AskUserQuestion` (omitted from
        # `allowed_tools`) reaches our ask gate while PreToolUse enforces the deny-by-default gate.
        # Register the ignore filter directly (idempotent, no catch_warnings snapshot/restore race
        # across concurrent awaits).
        if CanUseToolShadowedWarning is not None:
            warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)
        await self._client.connect()

    async def stop(self) -> None:
        try:
            if self._client is not None:
                client = self._client
                self._client = None
                try:
                    await asyncio.wait_for(
                        client.disconnect(), timeout=_DISCONNECT_TIMEOUT_SECONDS
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    logger.warning(
                        "Claude SDK client disconnect timed out after %.1fs; continuing teardown",
                        _DISCONNECT_TIMEOUT_SECONDS,
                    )
        finally:
            if self._owned_config_dir is not None:
                owned_dir = self._owned_config_dir
                self._owned_config_dir = None
                shutil.rmtree(owned_dir, ignore_errors=True)

    async def send(self, message: str) -> None:
        if self._client is None:
            raise RuntimeError("session is not open")
        self._stopped_by_hook.clear()
        if self._rereads is not None:
            self._rereads.on_user_turn()
        await self._client.query(message)

    async def interrupt(self) -> bool:
        if self._client is None:
            return False
        await self._client.interrupt()
        return True

    async def resume(self, invocation_id: str) -> None:
        del invocation_id
        raise RuntimeError(
            "Claude Agent SDK resumes sessions, not interrupted invocations"
        )

    async def replies(self) -> AsyncIterator[Any]:
        if self._client is None:
            raise RuntimeError("session is not open")
        terminal = False
        calls_before = self._calls.total
        async for received in self._client.receive_response():
            if terminal and not isinstance(received, ResultMessage):
                continue
            counted = isinstance(received, AssistantMessage) and self._calls.see(received)
            if isinstance(received, AssistantMessage):
                self._follow_workers(received)
            closing = self._closing_replies(received)
            if closing:
                self._calls.add(closing)
                counted = True
            translated = self._translate(received)
            if self._terminal_save_succeeded:
                self._terminal_save_succeeded = False
                terminal = True
                # Only send an explicit interrupt if the synchronous PostToolUse hook did not
                # already stop the CLI loop.
                if not self._stopped_by_hook:
                    await self._client.interrupt()
            for reply in translated:
                if isinstance(reply, StageDone):
                    if (
                        terminal
                        and reply.is_error
                        and reply.api_error_status is None
                        and not self._mirror_errors
                    ):
                        # We interrupted the CLI ourselves after the stage's terminal save
                        # succeeded; do not treat that intentional stop as an incomplete error.
                        reply = dataclasses.replace(
                            reply, outcome="success", is_error=False, errors=[]
                        )
                    elif not terminal and self._rereads is not None and self._rereads.stopped:
                        errors = (
                            list(reply.errors)
                            if self._rereads.stopped in reply.errors
                            else [*reply.errors, self._rereads.stopped]
                        )
                        reply = dataclasses.replace(
                            reply,
                            outcome=READ_LOOP,
                            is_error=True,
                            errors=errors,
                        )
                    reply = self._with_calls(reply, self._calls.total - calls_before)
                yield reply
            if counted and self._calls.past:
                yield CallBudgetSpent(calls=self._calls.total)

    def _follow_workers(self, received: AssistantMessage) -> None:
        """Note the workers this message sends out, and, when a worker made it, whether its call
        asked for a tool. A call is judged by all the messages under its id, since the CLI sends
        one message for each block of a reply."""
        for block in received.content:
            if isinstance(block, ToolUseBlock) and block.name in DELEGATION_TOOLS:
                arguments = block.input if isinstance(block.input, dict) else {}
                self._sent_to[block.id] = str(arguments.get("subagent_type") or "")
        delegate = getattr(received, "parent_tool_use_id", None)
        if delegate:
            calls = self._worker_calls.setdefault(delegate, {})
            asked = any(isinstance(block, ToolUseBlock) for block in received.content)
            calls[self._calls.latest] = calls.get(self._calls.latest, False) or asked

    def _closing_replies(self, received: Any) -> int:
        """Model calls made by sub-agents for closing replies the stream did not show, one
        delegate tool's result at a time (see ``_closing_reply``)."""
        if not isinstance(received, UserMessage) or not isinstance(received.content, list):
            return 0
        counted = 0
        for block in received.content:
            if not (
                isinstance(block, ToolResultBlock)
                and self._tool_names.get(block.tool_use_id) in DELEGATION_TOOLS
            ):
                continue
            # Keyed on the delegate call, never the worker: several readers of one worker can run
            # at once.
            calls = self._worker_calls.pop(block.tool_use_id, {})
            worker = self._sent_to.pop(block.tool_use_id, "")
            counted += _closing_reply(
                bool(getattr(block, "is_error", False)),
                [calls[number] for number in sorted(calls)],
                self._turn_limit(worker),
            )
        return counted

    def _turn_limit(self, worker: str) -> int | None:
        """The turn limit the kit set for ``worker``, None when it set none."""
        agents = getattr(self._options, "agents", None)
        definition = agents.get(worker) if isinstance(agents, dict) else None
        limit = getattr(definition, "maxTurns", None)
        return limit if isinstance(limit, int) and limit > 0 else None

    def _with_calls(self, done: StageDone, calls: int) -> StageDone:
        if not self._calls.past:
            return dataclasses.replace(done, calls=calls)
        # However the CLI ended the turn, it ended because a call went past the budget.
        return dataclasses.replace(
            done,
            calls=calls,
            outcome=CALL_BUDGET_SPENT,
            is_error=True,
            errors=[
                *done.errors,
                f"the session went past its budget of {self._calls.budget} model calls",
            ],
        )

    def _translate(self, received: Any) -> list[Any]:
        if isinstance(received, StreamEvent):
            event = received.event
            delta = event.get("delta") if isinstance(event, dict) else None
            if (
                isinstance(event, dict)
                and event.get("type") == "content_block_delta"
                and isinstance(delta, dict)
                and delta.get("type") == "text_delta"
                and delta.get("text")
            ):
                return [
                    ModelReply(
                        parts=[
                            Say(
                                text=str(delta["text"]),
                                partial=True,
                                event_id=received.uuid,
                            )
                        ]
                    )
                ]
            return []
        if type(received).__name__ == "MirrorErrorMessage":
            self._mirror_errors.append(
                str(getattr(received, "error", "session transcript mirror failed"))
            )
            return []
        if isinstance(received, SystemMessage):
            data = received.data if isinstance(received.data, dict) else {}
            return [SessionOpened(session_id=data.get("session_id"))]
        if isinstance(received, AssistantMessage):
            parts: list[Any] = []
            for block in received.content:
                if isinstance(block, TextBlock) and not self._streaming:
                    parts.append(Say(text=block.text))
                elif isinstance(block, ToolUseBlock):
                    self._tool_names[block.id] = block.name
                    parts.append(
                        Call(id=block.id, name=block.name, arguments=block.input)
                    )
            return [
                ModelReply(
                    parts=parts,
                    model=self._reported_model
                    or getattr(received, "model", "")
                    or "",
                )
            ]
        if isinstance(received, ResultMessage):
            # subtype alone is not the outcome. A call that failed upstream still arrives with
            # subtype "success", so the error facts ride along and Stage decides what failed.
            model_usage = getattr(received, "model_usage", None)
            self._unread = False
            own = self._own(received)
            errors = [
                *list(getattr(received, "errors", None) or []),
                *self._mirror_errors,
            ]
            failed = bool(
                getattr(received, "is_error", False)
                or getattr(received, "api_error_status", None)
                or errors
                or received.subtype.startswith("error")
            )
            # The SDK may put the provider failure in result instead of errors.
            # Successful result text is an answer, never an error.
            if failed and not errors and getattr(received, "result", None):
                errors.append(received.result)
            if failed and not errors and received.subtype != "success":
                errors.append(received.subtype)
            return [
                StageDone(
                    outcome=received.subtype,
                    turns=received.num_turns,
                    # A turn that reported no usage cost nothing; None would read as unpriced.
                    cost_usd=(
                        None
                        if self._unread
                        else 0.0
                        if own is None
                        else _cost(
                            [self._reported_model]
                            if self._reported_model
                            else [str(name) for name in (model_usage or {})],
                            own,
                        )
                    ),
                    **(own or _tokens(None)),
                    session_id=received.session_id,
                    models=(
                        {self._reported_model}
                        if self._reported_model
                        else set(model_usage or {})
                    ),
                    is_error=failed,
                    api_error_status=getattr(received, "api_error_status", None),
                    errors=errors,
                )
            ]
        blocks = getattr(received, "content", None)
        if isinstance(blocks, list):
            returned = []
            for block in blocks:
                if isinstance(block, ToolResultBlock):
                    name = self._tool_names.pop(block.tool_use_id, "")
                    self._terminal_save_succeeded = self._terminal_save_succeeded or bool(
                        self._interrupt_on_terminal_save
                        and name in self._terminal_save_tools
                        and not getattr(block, "is_error", False)
                    )
                    returned.append(
                        ToolReturned(
                            id=block.tool_use_id,
                            text=_flattened(block.content),
                            is_error=bool(getattr(block, "is_error", False)),
                        )
                    )
            return returned
        return []

    def _own(self, received: Any) -> dict[str, int] | None:
        """This result's own counts, or None when it reported no usage at all."""
        totals = _tokens(getattr(received, "model_usage", None))
        if not any(totals.values()):
            # Nothing to take a difference from, so the baseline stands for the next result.
            return None
        if self._so_far is None and self._resumed:
            # No kept baseline: the first totals may hold the earlier process's turns, and
            # `usage` reports this query alone on every SDK. It leaves out workers' tokens.
            usage = getattr(received, "usage", None)
            if not usage:
                logger.warning(
                    "a resumed Claude session's first result reported no usage and no earlier "
                    "totals were kept; its turn is recorded as unpriced"
                )
                self._unread = True
            else:
                logger.warning(
                    "a resumed Claude session kept no earlier totals; its first turn is billed "
                    "from usage, which leaves out workers' tokens"
                )
            own = _tokens({"usage": usage or {}})
        elif self._so_far is None:
            own = totals
        elif any(totals[count] < self._so_far[count] for count in totals) or (
            totals["tokens_in"] - totals["tokens_cached"]
            < self._so_far["tokens_in"] - self._so_far["tokens_cached"]
        ):
            # The totals restarted under us, so this result is all new.
            own = totals
        else:
            own = {count: totals[count] - self._so_far[count] for count in totals}
            # A difference below the query's own usage means the totals weren't running on:
            # restarted and already back above the baseline, or a CLI that reports each query on
            # its own. usage is this query's main-thread tokens, so the turn is never less.
            per_query = _tokens({"usage": getattr(received, "usage", None) or {}})
            if any(own[count] < per_query[count] for count in own):
                own = totals
        self._so_far = totals
        _keep_totals(self._options, getattr(received, "session_id", None), totals)
        return own


# The last totals each provider session reported, so a resumed connection takes its first
# result's own counts from them; kept in this process and, where the CLI has a config folder,
# beside its sessions there so a fresh process can resume from them too.
_TOTALS_FILE = "alk-session-totals.json"
_kept: dict[str, dict[str, int]] = {}


def _totals_path(options: Any) -> str | None:
    env = getattr(options, "env", None)
    folder = env.get("CLAUDE_CONFIG_DIR") if isinstance(env, dict) else None
    return os.path.join(folder, _TOTALS_FILE) if folder else None


def _kept_totals(options: Any) -> dict[str, dict[str, int]]:
    kept = dict(_kept)
    path = _totals_path(options)
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                stored = json.load(handle)
        except (OSError, ValueError):
            stored = {}
        if isinstance(stored, dict):
            for session_id, totals in stored.items():
                if isinstance(totals, dict) and session_id not in kept:
                    kept[session_id] = {
                        count: int(totals.get(count) or 0)
                        for count in ("tokens_in", "tokens_out", "tokens_cached")
                    }
    return kept


def _keep_totals(options: Any, session_id: Any, totals: dict[str, int]) -> None:
    if not session_id:
        return
    _kept[str(session_id)] = dict(totals)
    path = _totals_path(options)
    if not path:
        return
    try:
        stored = _kept_totals(options)
        stored[str(session_id)] = dict(totals)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = f"{path}.tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(stored, handle, sort_keys=True)
        os.replace(temporary, path)
    except OSError:
        logger.warning("could not keep a Claude session's totals for its resume", exc_info=True)


def _cost(names: list[str], own: dict[str, int]) -> float | None:
    """What this turn cost, priced here from its own tokens, or None where nothing is priced.

    Never the CLI's own estimate: it prices a non-Claude model at a guess, about 7x Gemini's rate.
    """
    from .vertex_gemini import priced

    ours = [
        priced(name, own["tokens_in"], own["tokens_out"], own["tokens_cached"])
        for name in names
    ]
    known = [one for one in ours if one is not None]
    if not known:
        return None
    # One stage runs on one model: summing would price the same tokens once per reported id.
    return max(known)


def _tokens(model_usage: Any) -> dict[str, int]:
    """Input and output tokens across every model a stage used, for the ledger to audit against.

    Read defensively: this is the SDK's shape, not ours, and a stage must not fail over accounting.
    """
    read = 0
    written = 0
    cached = 0
    for usage in (model_usage or {}).values():
        if isinstance(usage, dict):
            read += int(usage.get("inputTokens") or usage.get("input_tokens") or 0)
            written += int(usage.get("outputTokens") or usage.get("output_tokens") or 0)
            cached += int(
                usage.get("cacheReadInputTokens")
                or usage.get("cache_read_input_tokens")
                or 0
            )
        else:
            read += int(getattr(usage, "input_tokens", 0) or 0)
            written += int(getattr(usage, "output_tokens", 0) or 0)
            cached += int(getattr(usage, "cache_read_input_tokens", 0) or 0)
    # The SDK reports cache reads beside fresh input; the ledger reads them as part of tokens_in.
    return {"tokens_in": read + cached, "tokens_out": written, "tokens_cached": cached}


class ClaudeBackend:
    name = "claude"
    default_model = DEFAULT_MODEL

    def can_drive(self, model: str) -> bool:
        # Agent CC's native Anthropic endpoint accepts the Claude Agent SDK wire format and
        # translates it for any provider configured behind the virtual key. Without a gateway,
        # this backend only advertises models supported by Claude Code directly.
        named = (model or "").lower()
        if "claude" in named:
            return True
        gateway_ready = agentcc.authoring_gateway() is not None or bool(
            os.environ.get("ALK_CLAUDE_GATEWAY_URL", "").strip()
            and os.environ.get("ALK_CLAUDE_GATEWAY_API_KEY", "").strip()
        )
        return gateway_ready and bool(named)

    def create(self, spec: SessionSpec) -> ClaudeSession:
        from ..config import gateway_wire_model

        # An alias on the wire is not what was billed, so report the model the run chose.
        reported = spec.model if gateway_wire_model(spec.model) != spec.model else None
        context = spec.conversation
        options = self._options(spec)
        owned_config_dir: str | None = None
        if not (
            options.env.get("CLAUDE_CONFIG_DIR")
            or os.environ.get("CLAUDE_CONFIG_DIR")
        ):
            owned_config_dir = tempfile.mkdtemp(prefix="alk-claude-config-")
            options.env["CLAUDE_CONFIG_DIR"] = owned_config_dir
        calls = _CallCount(spec.call_budget)
        rereads = guard_rereads(options, call_of=calls.call_of)
        if spec.call_budget > 0:
            _refuse_after_budget(
                options, calls, extra_save_tools=spec.extra_terminal_save_tools
            )
        terminal_save_tools = TERMINAL_SAVE_TOOLS | spec.extra_terminal_save_tools
        stopped_by_hook: list[bool] = []
        if context is None:
            _stop_after_terminal_save(options, terminal_save_tools, stopped_by_hook)
        return ClaudeSession(
            options,
            reported_model=reported,
            streaming=bool(context and context.streaming),
            interrupt_on_terminal_save=context is None,
            terminal_save_tools=terminal_save_tools,
            stopped_by_hook=stopped_by_hook,
            calls=calls,
            rereads=rereads,
            owned_config_dir=owned_config_dir,
        )

    def _options(self, spec: SessionSpec) -> ClaudeAgentOptions:
        """The SDK options for one session."""
        from ..config import (
            UNWANTED,
            gate_hooks,
            permission_gate,
            behind_gateway,
            gateway_wire_model,
            provider_env,
            thinking_config,
        )

        wire_model = gateway_wire_model(spec.model)
        gateway_compatible = behind_gateway(spec.model)
        # A worker's calls are made inside this session, so the gate covers its tools too.
        allowed = [name for name in spec.granted_anywhere() if name != DELEGATE_TOOL]
        # What the session itself may call, and each worker: the gate holds each to its own.
        own = [name for name in spec.granted() if name != DELEGATE_TOOL]
        per_worker = {
            name: [tool for tool in worker.granted(spec) if tool != DELEGATE_TOOL]
            for name, worker in spec.workers.items()
        }
        # The folder each worker's file calls are held to, where it has one of its own.
        roots = {name: worker.read_root for name, worker in spec.workers.items()}
        # The CLI's own tools are only the ones the session or a worker was granted; left unset,
        # the CLI offers every one it has.
        asked_for = [
            *spec.builtins,
            *(name for worker in spec.workers.values() for name in (worker.builtins or ())),
        ]
        unknown = sorted({name for name in asked_for if name not in KNOWN_BUILTINS})
        if unknown:
            raise ValueError(f"no host tool of these names to grant: {', '.join(unknown)}")
        builtins = list(dict.fromkeys(name for name in asked_for if name != DELEGATE_TOOL))
        # Union per server name; each agent is still restricted by its own `tools` allowlist.
        servers: dict[str, ToolServer] = {}
        for source in (spec.servers, *(worker.servers for worker in spec.workers.values())):
            for server_name, server in (source or {}).items():
                existing = servers.get(server_name)
                if existing is None:
                    servers[server_name] = server
                    continue
                seen = {tool.name for tool in existing.tools}
                servers[server_name] = dataclasses.replace(
                    existing,
                    tools=[*existing.tools, *(t for t in server.tools if t.name not in seen)],
                )
        environment = dict(provider_env(spec.model))
        # A whole skill with its references is one tool result; the default cap refuses it.
        environment.setdefault("MAX_MCP_OUTPUT_TOKENS", "60000")
        environment["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        environment["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
        environment.setdefault("CLAUDE_CODE_ENABLE_TELEMETRY", "0")
        environment.setdefault("DISABLE_TELEMETRY", "1")
        environment.setdefault("DISABLE_ERROR_REPORTING", "1")
        environment.setdefault("DISABLE_AUTOUPDATER", "1")
        context = spec.conversation
        if context is not None:
            environment["CLAUDE_CODE_PROJECT_DIR_NAME"] = context.session_id
            if context.config_dir:
                environment["CLAUDE_CONFIG_DIR"] = context.config_dir
        if spec.workers:
            environment["CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS"] = str(
                spec.workers_at_once or MOST_WORKERS_AT_ONCE
            )
            # A backgrounded worker lets the stage end before the worker reports.
            environment["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
            allowed.extend(DELEGATION_TOOLS)
            own.extend(DELEGATION_TOOLS)
            builtins.extend(DELEGATION_TOOLS)
        _can_reach_its_workers(spec, allowed)
        extra_args: dict[str, str | None] = {}
        if not (context is not None and context.resume_session_id):
            # Naming the session up front disables Claude Code's background
            # `generate_session_title` calls and their unrecognized-model stderr warnings.
            extra_args["name"] = (
                (context.session_id or "alk-stage") if context is not None else "alk-stage"
            )
        options = ClaudeAgentOptions(
            tools=builtins,
            system_prompt=_prompt_for(spec.system_prompt),
            # Not the question tool: an allow rule could approve it before the permission
            # callback, and so before the stage's ask, is consulted.
            allowed_tools=[name for name in allowed if name != ASK_TOOL],
            mcp_servers={
                server_name: _sdk_server(
                    server, gateway_compatible=gateway_compatible
                )
                for server_name, server in servers.items()
            },
            agents=(
                {
                    name: _definition(worker, spec)
                    for name, worker in spec.workers.items()
                }
                or None
            ),
            strict_mcp_config=True,
            setting_sources=[],
            max_turns=spec.max_turns,
            model=wire_model,
            env=environment,
            extra_args=extra_args,
            stderr=_filter_non_claude_stderr if "claude" not in wire_model.lower() else None,
            include_partial_messages=bool(context and context.streaming),
            resume=context.resume_session_id if context is not None else None,
            session_store=context.transcript_store if context is not None else None,
            session_store_flush="eager",
            max_buffer_size=_CLI_MESSAGE_BUFFER_BYTES,
        )
        if spec.cwd is not None:
            options.cwd = spec.cwd
        if not spec.granted_anywhere():
            # A session given no tools sees none: otherwise the CLI's own built-ins are offered, a model may call
            # one, and a one-turn decision ends at its turn limit with no answer.
            options.tools = []
        if spec.gated:
            # Not acceptEdits: that auto-approves Edit and Write before the permission callback
            # is consulted, so a stage could rewrite an artifact by hand and skip the tool whose
            # whole job is to validate that change.
            options.permission_mode = "default"
            options.hooks = gate_hooks(
                own,
                per_worker,
                spec.read_root,
                roots,
                read_hint_roots=spec.read_hint_roots,
            )
            options.can_use_tool = spec.permission_override or permission_gate(
                spec.ask, allowed, own
            )
        # Every session, gated or not, carries the secret list as Read deny rules: Claude Code's own
        # Grep and Glob turn them into exclusions, which the gate (it sees only a call's
        # arguments) can't do for a search that starts above a credential file.
        options.disallowed_tools = [
            # A worker's granted built-ins are the session's too, so none of them is disallowed.
            *([name for name in UNWANTED if name not in builtins] if spec.gated else []),
            *internal_read_rules(),
            *secret_read_rules(),
        ]
        if spec.thinking:
            options.thinking = thinking_config()
        # Applied outside `if spec.thinking:` so scan sessions (thinking=False) still carry effort.
        if spec.effort:
            options.effort = spec.effort
        return options


# A string system prompt goes onto the CLI's argv, so anything larger goes through a file.
_PROMPT_ON_ARGV = 16_000


def _prompt_for(prompt: str | None) -> Any:
    """The prompt as the SDK should receive it: inline while small, a file once it is not."""
    if not prompt or len(prompt) <= _PROMPT_ON_ARGV:
        return prompt
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".md", prefix="alk-system-prompt-", delete=False, encoding="utf-8"
    )
    with handle as written:
        written.write(prompt)
    return {"type": "file", "path": handle.name}
