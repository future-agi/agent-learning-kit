"""The Claude Code backend: the loop this harness grew up on.

Adapts the neutral ``SessionSpec`` to ``ClaudeAgentOptions`` exactly the way the stages built
them before the seam existed: same gate hooks, same permission callback, same provider env,
same disallowed list. With ``ALK_HARNESS`` unset this backend runs, so nothing here may drift
from what the stages did on their own.

Claude Code supplies Read/Glob/Grep and AskUserQuestion itself, so builtins are granted by
name rather than implemented here.
"""

from __future__ import annotations

import dataclasses
import logging
import os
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
from .files import internal_read_rules, secret_read_rules

logger = logging.getLogger(__name__)

# The loop is Claude Code; the model it bills is not.
DEFAULT_MODEL = "gemini-3.7-flash"

# The SDK reports its worker tool under either name depending on version, so both are granted.
DELEGATION_TOOLS = ("Agent", "Task")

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
        permission_override=parent.permission_override,
        idle_timeout_seconds=parent.idle_timeout_seconds,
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
        if self.budget <= 0 or number <= self.budget:
            self._tools_inside.update(
                block.id for block in received.content if isinstance(block, ToolUseBlock)
            )
        return new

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


_REREAD_COVERED = 0.8
_REREADS_BEFORE_STOP = 10
_DEFAULT_READ_LIMIT = 2000  # Claude Code's built-in default Read line limit
_READ_ONLY_TOOLS = frozenset({"Read", "Grep", "Glob"})


@dataclasses.dataclass
class _SeenRead:
    stat: tuple[int, int, int, int, int]
    total: int
    spans: list[tuple[int, int]]


@dataclasses.dataclass
class _Rereads:
    seen: dict[tuple[str, str], _SeenRead] = dataclasses.field(default_factory=dict)
    streak: dict[str, int] = dataclasses.field(default_factory=dict)
    pending: dict[str, tuple[str, tuple[int, int, int, int, int]]] = dataclasses.field(
        default_factory=dict
    )
    stopped: str = ""


def _read_stat(path: str) -> tuple[int, int, int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read_path(payload: dict[str, Any]) -> str | None:
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    raw = tool_input.get("file_path")
    if not isinstance(raw, str) or not raw.strip():
        return None
    cwd = payload.get("cwd")
    candidate = raw if os.path.isabs(raw) or not isinstance(cwd, str) or not cwd else os.path.join(cwd, raw)
    try:
        return os.path.realpath(candidate)
    except OSError:
        return None


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _covered_lines(spans: list[tuple[int, int]], start: int, end: int) -> int:
    total = 0
    for lo, hi in spans:
        if hi < start:
            continue
        if lo > end:
            break
        total += min(hi, end) - max(lo, start) + 1
    return total


def _merged_spans(spans: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    ordered = sorted([*spans, (start, end)])
    merged: list[tuple[int, int]] = []
    for lo, hi in ordered:
        if not merged or lo > merged[-1][1] + 1:
            merged.append((lo, hi))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
    return merged


def _uncovered_gaps(spans: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    gaps: list[tuple[int, int]] = []
    cursor = start
    for lo, hi in spans:
        if hi < cursor:
            continue
        if lo > end:
            break
        if lo > cursor:
            gaps.append((cursor, lo - 1))
        cursor = max(cursor, hi + 1)
        if cursor > end:
            break
    if cursor <= end:
        gaps.append((cursor, end))
    return gaps


def _format_spans(spans: list[tuple[int, int]]) -> str:
    return ", ".join(f"{lo}" if lo == hi else f"{lo}-{hi}" for lo, hi in spans)


def _guard_rereads(options: ClaudeAgentOptions) -> _Rereads | None:
    """Stop models from looping on overlapping/repeated Read calls of unchanged files.

    Tracks delivered line ranges per (agent, canonical file path) and stat fingerprint.
    Fresh reads, sequential pagination, distinct files, and reads after a file change or a
    non-read-only tool call are never refused.
    """
    from claude_agent_sdk.types import HookMatcher

    tools = getattr(options, "tools", None)
    if not tools or "Read" not in tools:
        return None
    rereads = _Rereads()

    async def before(
        payload: dict[str, Any], tool_use_id: Any, _context: Any
    ) -> dict[str, Any]:
        if str(payload.get("tool_name") or "") != "Read":
            return {}
        agent = str(payload.get("agent_id") or "")
        path = _read_path(payload)
        stat = _read_stat(path) if path else None
        if not path or stat is None:
            return {}
        key_id = str(tool_use_id or payload.get("tool_use_id") or "")
        if key_id:
            rereads.pending[key_id] = (path, stat)

        entry = rereads.seen.get((agent, path))
        if entry is None or entry.stat != stat:
            rereads.seen.pop((agent, path), None)
            rereads.streak[agent] = 0
            return {}

        tool_input = payload.get("tool_input") or {}
        raw_offset = tool_input.get("offset")
        raw_limit = tool_input.get("limit")
        if raw_offset is None:
            start = 1
        elif _is_plain_int(raw_offset):
            start = max(1, raw_offset)
        else:
            # Fail open without resetting streak on unparseable arguments.
            return {}

        past_eof = start > entry.total
        if past_eof:
            end = start
        elif raw_limit is None:
            end = min(entry.total, start + _DEFAULT_READ_LIMIT - 1)
        elif _is_plain_int(raw_limit) and raw_limit > 0:
            end = min(start + raw_limit - 1, entry.total)
        else:
            return {}

        if not past_eof:
            if end < start:
                return {}
            asked = end - start + 1
            covered = _covered_lines(entry.spans, start, end)
            if covered < _REREAD_COVERED * asked:
                rereads.streak[agent] = 0
                return {}

        if key_id:
            rereads.pending.pop(key_id, None)
        count = rereads.streak.get(agent, 0) + 1
        rereads.streak[agent] = count
        if past_eof:
            reason = (
                f"File {path} only has {entry.total} lines (requested offset {start}), "
                "and the file has not changed since your earlier Read. Do not Read past end of file. "
                "Go on to your next step."
            )
            last_range = f"offset {start} past EOF ({entry.total} lines)"
        else:
            gaps = _uncovered_gaps(entry.spans, start, end)
            gap_hint = (
                f" Only lines {_format_spans(gaps)} are new — Read just those if you need them."
                if gaps
                else ""
            )
            reason = (
                f"Lines {start}-{end} of {path} are already in your context from an earlier Read, "
                f"and the file has not changed since. Use that result; do not Read these lines again."
                f"{gap_hint} Go on to your next step."
            )
            last_range = f"lines {start}-{end}"

        if agent:
            # Sub-agent re-reads are denied without stopping or poisoning the parent session.
            reason += (
                f" Re-read {count}: stop re-reading and report your findings to the parent."
            )
        else:
            reason += (
                f" Re-read {count}/{_REREADS_BEFORE_STOP}: "
                f"at {_REREADS_BEFORE_STOP} this session is stopped."
            )

        result: dict[str, Any] = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
        if not agent and count >= _REREADS_BEFORE_STOP:
            stop_reason = (
                f"stopped after {count} consecutive re-reads of lines already in context "
                f"(last: {path} {last_range}) with no other tool call between"
            )
            rereads.stopped = stop_reason
            result["continue_"] = False
            result["stopReason"] = stop_reason
        return result

    async def after(
        payload: dict[str, Any], tool_use_id: Any, _context: Any
    ) -> dict[str, Any]:
        agent = str(payload.get("agent_id") or "")
        name = str(payload.get("tool_name") or "")
        if name not in _READ_ONLY_TOOLS:
            rereads.streak[agent] = 0
            for seen_key in [k for k in rereads.seen if k[0] == agent]:
                del rereads.seen[seen_key]
            return {}
        if name != "Read":
            return {}

        key_id = str(tool_use_id or payload.get("tool_use_id") or "")
        pending = rereads.pending.pop(key_id, None) if key_id else None
        if pending is None:
            return {}
        path, pre_stat = pending
        post_stat = _read_stat(path)
        if post_stat is None or post_stat != pre_stat:
            rereads.seen.pop((agent, path), None)
            return {}

        response = payload.get("tool_response")
        if not isinstance(response, dict) or response.get("is_error"):
            return {}
        if response.get("type") != "text" or not isinstance(response.get("file"), dict):
            return {}

        file_info = response["file"]
        sl = file_info.get("startLine")
        nl = file_info.get("numLines")
        tl = file_info.get("totalLines")
        if not (
            _is_plain_int(sl)
            and _is_plain_int(nl)
            and _is_plain_int(tl)
            and sl >= 1
            and nl > 0
            and tl >= 0
        ):
            return {}
        span_start = sl
        span_end = sl + nl - 1
        total = tl

        existing = rereads.seen.get((agent, path))
        if existing is None or existing.stat != pre_stat:
            rereads.seen[(agent, path)] = _SeenRead(
                stat=pre_stat,
                total=total,
                spans=[(span_start, span_end)],
            )
        else:
            existing.spans = _merged_spans(existing.spans, span_start, span_end)
            existing.total = total
        return {}

    async def on_compact(
        _payload: dict[str, Any], _tool_use_id: Any, _context: Any
    ) -> dict[str, Any]:
        # Compaction summarizes earlier file contents out of context, so cached ranges are stale.
        rereads.seen.clear()
        rereads.streak.clear()
        rereads.pending.clear()
        return {}

    hooks = dict(options.hooks or {})
    hooks["PreToolUse"] = [*hooks.get("PreToolUse", []), HookMatcher(hooks=[before])]
    hooks["PostToolUse"] = [*hooks.get("PostToolUse", []), HookMatcher(hooks=[after])]
    hooks["PreCompact"] = [*hooks.get("PreCompact", []), HookMatcher(hooks=[on_compact])]
    options.hooks = hooks
    return rereads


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
        rereads: _Rereads | None = None,
    ) -> None:
        self._options = options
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

    async def start(self) -> None:
        # A new process starts its own totals, which the old baseline must not be taken from.
        self._so_far = None
        self._client = ClaudeSDKClient(options=self._options)
        # `can_use_tool` stays wired alongside `allowed_tools` so `AskUserQuestion` (omitted from
        # `allowed_tools`) reaches our ask gate while PreToolUse enforces the deny-by-default gate.
        # Register the ignore filter directly (idempotent, no catch_warnings snapshot/restore race
        # across concurrent awaits).
        if CanUseToolShadowedWarning is not None:
            warnings.filterwarnings("ignore", category=CanUseToolShadowedWarning)
        await self._client.connect()

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.disconnect()
            self._client = None

    async def send(self, message: str) -> None:
        if self._client is None:
            raise RuntimeError("session is not open")
        self._stopped_by_hook.clear()
        if self._rereads is not None:
            if self._rereads.stopped:
                # Nudging after a read-loop stop keeps the streak so a repeat stops on call 1.
                self._rereads.stopped = ""
            else:
                # Normal new user turn starts with a fresh streak.
                self._rereads.streak.clear()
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
                        reply = dataclasses.replace(
                            reply,
                            outcome=READ_LOOP,
                            is_error=True,
                            errors=[*reply.errors, self._rereads.stopped],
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
            own = self._own(received)
            errors = [
                *list(getattr(received, "errors", None) or []),
                *self._mirror_errors,
            ]
            return [
                StageDone(
                    outcome=received.subtype,
                    turns=received.num_turns,
                    # A turn that reported no usage cost nothing; None would read as unpriced.
                    cost_usd=(
                        0.0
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
                    is_error=bool(
                        getattr(received, "is_error", False) or self._mirror_errors
                    ),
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
            # A resumed connection's first totals may hold the earlier process's turns, and
            # `usage` reports this query alone on every SDK. It leaves out workers' tokens.
            usage = getattr(received, "usage", None)
            if not usage:
                logger.warning(
                    "a resumed Claude session's first result reported no usage; "
                    "its own tokens are recorded as 0"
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
        return own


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
        gateway_ready = agentcc.gateway() is not None or bool(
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
        rereads = _guard_rereads(options)
        calls = _CallCount(spec.call_budget)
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
        environment.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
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
            options.hooks = gate_hooks(own, per_worker)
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
