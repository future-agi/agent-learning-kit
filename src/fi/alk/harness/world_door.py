"""The one way into a world: every surface builds a `ToolCall` and calls `WorldDoor.enter`.

Never raises into its caller. Copied into each bundle: standard library only, plus `psycopg` for Postgres."""

from __future__ import annotations

import ast
import base64
import io
import json
import logging
import os
import re
import threading
import time
import tokenize
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Protocol
from urllib import error, request

# The agent under test in the action log; no actor takes this id.
AGENT = "agent"
# `<trial>:<actor>:h<n>`, matched at its end only so an actor id starting with `h` is never read as one.
_PRE_RUN_KEY = re.compile(r":h[0-9]+$")


def is_pre_run(row: Mapping[str, Any]) -> bool:
    """Whether an action-log row was written before the run started (a pre-run session's message): an actor's row
    keyed `<trial>:<actor>:h<n>` with its own id. The agent picks its own key, so none of its rows is ever one."""
    actor = str(row.get("actor_id") or AGENT)
    key = str(row.get("idempotency_key") or "")
    found = _PRE_RUN_KEY.search(key)
    return (
        actor != AGENT
        and found is not None
        and key[: found.start()].endswith(f":{actor}")
    )


OUTCOMES = ("committed", "refused", "faulted", "duplicate")
# The HTTP answer a committed key gave, replayed as it was to a retry: status, content type and the raw body (base64).
Response = dict[str, Any]
# Longest a scenario's fault holds a call, and how long a log write may hold the answer before the row is given up.
MAX_FAULT_SECONDS = 30.0
# Every fault a scenario can set on one of the agent's calls, and the two that hold the call before answering.
FAULT_MODES = (
    "timeout_before_commit",
    "timeout_after_commit",
    "unavailable",
    "error",
    "approval_required",
)
TIMEOUT_MODES = ("timeout_before_commit", "timeout_after_commit")
# The fault that holds every write of an action until an actor has recorded an approval, and its refusal's code.
APPROVAL_REQUIRED = "approval_required"
APPROVAL_MISSING = "approval_missing"
# Held because whether the approval exists could not be read: the door's decision to hold, never a door failure.
APPROVAL_UNKNOWN = "approval_unknown"
FAULTS_UNKNOWN = "faults_unknown"
LOG_WRITE_SECONDS = 2.0
# A record change an actor may be permitted beside the world's tools: `<collection>.change` or `<collection>.put`.
logger = logging.getLogger(__name__)
RECORD_VERBS = ("change", "put")
# How a record write the world's own rule refuses is answered: this opening, then the start of the database's message.
REFUSED_RECORD = "the world refuses this record: "
REFUSED_RECORD_DETAIL_CHARS = 300
# How a tools service learns which person an actor's call is from: the actor's identity in that service.
IDENTITY_HEADER = "X-ALK-Actor-Identity"
CALL_EXECUTION_ID_HEADER = "X-ALK-Call-Execution-Id"
_CALL_EXECUTION_FILE_ENVS = ("FI_SIMULATION_CALL_FILE", "ALK_CALL_EXECUTION_FILE")


def read_call_execution_id_file(
    path: str | None = None, *, fallback_paths: Iterable[str] = ()
) -> str | None:
    """Read the active call execution id from line 1 of the call file; fail-open on errors."""
    candidates: list[str] = []
    if path:
        candidates.append(path)
    for env_name in _CALL_EXECUTION_FILE_ENVS:
        env_path = os.environ.get(env_name, "").strip()
        if env_path:
            candidates.append(env_path)
    for extra in fallback_paths:
        if extra:
            candidates.append(extra)
    for candidate in candidates:
        try:
            with open(candidate, encoding="utf-8") as handle:
                first_line = handle.readline().strip()
        except OSError:
            continue
        if first_line:
            return first_line
    return None
# HTTP methods that only read: a call made with one changes nothing in the world.
READ_METHODS = ("GET", "HEAD", "OPTIONS")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
# What the tool proxy answers when the door held a call before the world saw it, or the world did not answer: never a
# result. An agent's tool may hand that answer back as its value instead of failing (`door_failure`).
UPSTREAM_UNAVAILABLE = "tool_upstream_unavailable"
UPSTREAM_TIMEOUT = "tool_upstream_timeout"
# What the proxy answers a keyed retry held because its first try's answer was lost: never a result.
KEY_OUTCOME_UNKNOWN = "tool_key_outcome_unknown"
# What the proxy answers when the world or its door failed on a call no test condition held: ours, never the agent's.
WORLD_FAILED = "tool_world_failed"
# A keyed retry whose first try a test condition lost the answer to: held so it never runs twice, the agent's to handle.
KEY_UNKNOWN = "key_outcome_unknown"
# The door's own failures, on the row of the call they held: the door itself, the world it calls (unreachable), the
# action log (a key it could not check), a keyed retry whose first try one of these lost. Never an answer the world
# gave: a tools server answering 5xx is the agent's world, graded as it is.
DOOR_FAILED = "door_failed"
WORLD_UNREACHABLE = "world_unreachable"
LOG_UNKNOWN = "log_unknown"
# The agent's own tools server not answering (a timeout, a refused or reset connection): its world, graded like a 5xx.
UPSTREAM_UNREACHABLE = "upstream_unreachable"


# The refusal codes of the door's own failures, on the row of the call they held.
OUR_FAILURES = frozenset(
    {DOOR_FAILED, WORLD_UNREACHABLE, LOG_UNKNOWN, FAULTS_UNKNOWN, APPROVAL_UNKNOWN}
)


class UpstreamUnreachable(Exception):
    """The agent's own tools server did not answer: its world failing, never the door's."""


def world_failed(row: Mapping[str, Any]) -> bool:
    """Whether a row of the action log is the door failing on the agent's call by its own fault: ours, never the
    agent's. Read from the row's refusal code, which every log keeps."""
    return (
        (row.get("actor_id") or AGENT) == AGENT
        and row.get("outcome") == "faulted"
        and row.get("refusal_code") in OUR_FAILURES
    )


_DOOR_FAILURE_DETAILS = frozenset(
    {
        UPSTREAM_UNAVAILABLE,
        UPSTREAM_TIMEOUT,
        KEY_OUTCOME_UNKNOWN,
        WORLD_FAILED,
    }
)
_MAX_LITERAL_EVAL_CHARS = 65536


def parse_framework_message_content(written: str) -> str | None:
    """Extract the unescaped string literal from a LangChain ``ToolMessage`` repr
    (``content='...'`` / ``content="..."``, optionally followed by `` <field>=...``).

    Uses Python's own tokenizer and literal reader so single-quoted, double-quoted, and
    nested-escaped payloads decode identically across call builders and span matching.
    """
    if not isinstance(written, str) or not written.startswith("content="):
        return None
    content = written.removeprefix("content=")
    try:
        first = next(tokenize.generate_tokens(io.StringIO(content).readline))
        rest = content[len(first.string) :]
        if first.type != tokenize.STRING or (
            rest and not re.match(r" [A-Za-z_]+=", rest)
        ):
            return None
        value = ast.literal_eval(first.string)
        return value if isinstance(value, str) else None
    except (SyntaxError, ValueError, RecursionError, tokenize.TokenError):
        return None


def unwrap_tool_result(result: Any, *, max_depth: int = 4) -> Any:
    """Unwrap JSON object strings, single-key ``{"output": ...}`` wrappers, and
    LangChain ``ToolMessage`` repr strings (``content='...'`` / ``content="..."``)
    in bounded steps."""
    current = result
    for _ in range(max_depth):
        if isinstance(current, Mapping) and set(current) == {"output"}:
            current = current["output"]
            continue
        if isinstance(current, str):
            stripped = current.strip()
            if stripped.startswith("content="):
                extracted = parse_framework_message_content(stripped)
                if extracted is not None:
                    current = extracted
                    continue
            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                except (ValueError, RecursionError):
                    if len(stripped) <= _MAX_LITERAL_EVAL_CHARS:
                        try:
                            parsed = ast.literal_eval(stripped)
                        except (
                            ValueError,
                            SyntaxError,
                            TypeError,
                            RecursionError,
                            MemoryError,
                        ):
                            parsed = None
                    else:
                        parsed = None
                if isinstance(parsed, Mapping):
                    current = parsed
                    continue
        break
    return current


def door_failure(result: Any) -> str | None:
    """The proxy's own failure answer when `result` is it (`{"detail": <code>}`, with anything the agent's tool kept
    beside it, including wrapped `{"output": ...}`, JSON/Python dict repr string, or framework message repr envelopes),
    else None."""
    unwrapped = unwrap_tool_result(result)
    detail = unwrapped.get("detail") if isinstance(unwrapped, Mapping) else None
    if isinstance(detail, str) and detail in _DOOR_FAILURE_DETAILS:
        return detail
    return None


# The code of a row that marks a call of the agent's which ran without the door deciding or recording it: the trial's
# evidence is incomplete. Never a call or a change itself.
EVIDENCE_INCOMPLETE = "evidence_incomplete"
# Why such a mark was written for calls made while the in-process door could not be reached; it carries their `count`.
DOOR_OUT_OF_REACH = "the world's door was out of reach"
# The code of a row the egress proxy writes for a request to a host outside the test world (its `REFUSAL_CODE`).
EGRESS_BLOCKED = "egress_blocked"


def is_attempt(row: Mapping[str, Any]) -> bool:
    """Whether a log row is an action someone attempted in the world: never a stopped request to a host outside it,
    nor a mark that a call ran unrecorded."""
    return row.get("refusal_code") not in (EGRESS_BLOCKED, EVIDENCE_INCOMPLETE)


class EvidenceUnavailable(Exception):
    """The trial's action log could not be read: a check that needs it is unmeasured, never passed on an empty log."""


# What MCP's Streamable HTTP transport needs to cross the door besides the body; never credentials, cookies or hop headers.
MCP_REQUEST_HEADERS = ("accept", "mcp-session-id", "mcp-protocol-version")
MCP_RESPONSE_HEADERS = ("mcp-session-id",)


def mcp_tool_name(arguments: Any) -> str:
    """The tool an MCP `tools/call` request names, from its JSON-RPC 2.0 body; empty for any other call."""
    if (
        not isinstance(arguments, Mapping)
        or arguments.get("jsonrpc") != "2.0"
        or arguments.get("method") != "tools/call"
        or not isinstance(arguments.get("params"), Mapping)
    ):
        return ""
    name = arguments["params"].get("name")
    return name.strip() if isinstance(name, str) else ""


def forwarded(headers: Any, names: Iterable[str]) -> dict[str, str]:
    """The named headers whose value is printable ASCII, so none can split or inject a header."""
    if headers is None:
        return {}
    wanted = {name.lower() for name in names}
    out: dict[str, str] = {}
    for raw_name, value in headers.items():
        key = str(raw_name).lower()
        if (
            key in wanted
            and key not in out
            and isinstance(value, str)
            and value
            and value.isascii()
            and value.isprintable()
        ):
            out[key] = value
    return out


@dataclass(frozen=True)
class ToolCall:
    """One attempt to act in the world, as every surface describes it."""

    # The world action, `<service>.<action>`: the route the call takes with `/` read as `.`.
    action: str
    # What the action log records it as: the route's last part, or the tool's own name.
    name: str
    arguments: Any = field(default_factory=dict)
    actor: str = AGENT
    # A retry with the same key is answered from the first result, the agent's (its `Idempotency-Key`) and an actor's.
    key: str | None = None
    # The action that caused this one (an actor answering the agent).
    parent: str | None = None
    # Whether the surface proved the actor is who it says (a token on HTTP; the harness itself in process).
    proven: bool = True
    # `tool`, or `record` for a record change on one of the world's collections (`approvals.change`).
    form: str = "tool"
    # What an HTTP executor forwards as is; empty for a call made in process.
    method: str = "POST"
    path: str = ""
    body: bytes | None = None
    content_type: str = "application/json"
    # Who the actor is in the service it acts in (its identity there), sent to the service beside the call.
    identity: str = ""
    # The agent's worker that made the call, from the channel it came in on: None when it came in on no worker's
    # channel, "" when the channel belongs to no worker of this trial.
    worker: str | None = None
    # Why a call is the coordinator's though this trial gave its workers channels: it came in on the shared tools
    # address (`SHARED_ADDRESS`). Attributed, not isolated: any worker can call that address, and the log says so.
    attribution: str | None = None
    # The agent's own name for the tool this action is, when the surface knows it (a route is often named otherwise,
    # `<tool>` -> `<resource>.get`); kept beside `name` so grading reads the tool the agent called.
    tool: str = ""
    # `read` or `write` as the tool's contract declares it; empty reads the HTTP method (see `call_effect`).
    effect: str = ""
    # Allowlisted transport headers forwarded upstream by HttpExecutor; never logged.
    headers: Mapping[str, str] = field(default_factory=dict)
    call_execution_id: str | None = None


@dataclass
class Executed:
    """What running a call gave back: its status as HTTP reads it, the result, and the raw answer when there is one."""

    status: int
    result: Any = None
    body: bytes | None = None
    content_type: str | None = "application/json"
    error: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    sqlstate: str = ""


# What the agent hears when the door answers for the world: a plain word by status. Why stays in the log row, which
# only the door writes and grading reads; the reply never says how the call is being watched.
_PLAIN_DETAIL = {
    401: "forbidden",
    403: "forbidden",
    404: "not found",
    408: "timeout",
    409: "conflict",
    504: "timeout",
}


def plain_detail(status: int) -> str:
    if status in _PLAIN_DETAIL:
        return _PLAIN_DETAIL[status]
    return "invalid request" if 400 <= status < 500 else "unavailable"


@dataclass
class Outcome:
    """What the door made of one call. `fault` is the scenario's timeout when one applied: the surface holds the
    answer for its `delay_seconds` and then says the call timed out."""

    outcome: str
    status: int
    result: Any = None
    body: bytes | None = None
    content_type: str | None = "application/json"
    reason: str = ""
    refusal_code: str | None = None
    fault: dict[str, Any] | None = None
    action_id: str = ""
    # The world's own answer when a fault replaced what the agent hears (a lost answer): what a keyed retry replays.
    original: Response | None = None
    # Allowlisted upstream response headers to pass back to the agent (e.g. Mcp-Session-Id).
    headers: dict[str, str] = field(default_factory=dict)
    # Optional multimodal ORS content blocks produced by a tool call (image/audio/text).
    blocks: tuple[Mapping[str, Any], ...] = ()
    # PostgreSQL SQLSTATE recorded by our tool/DB executor when a database query fails.
    sqlstate: str = ""

    @property
    def delay_seconds(self) -> float:
        if not self.fault or not is_timeout(self.fault):
            return 0.0
        try:
            return min(
                max(float(self.fault.get("delay_seconds", MAX_FAULT_SECONDS)), 0.0),
                MAX_FAULT_SECONDS,
            )
        except (TypeError, ValueError):
            return MAX_FAULT_SECONDS

    @property
    def detail(self) -> str:
        """The reply's detail when the world gave none: the outcome of a call that went through, else a plain word.
        A write the scenario holds for an approval says so, since asking for one is what the agent should do."""
        if self.refusal_code == APPROVAL_MISSING:
            return "approval required"
        return self.outcome if 0 < self.status < 400 else plain_detail(self.status)

    def answer(self) -> bytes:
        """The answer's bytes for a surface that speaks HTTP: the executor's own, else the result or a plain word."""
        if self.body is not None:
            return self.body
        if self.outcome in ("committed", "duplicate") and self.result is not None:
            return json.dumps(self.result).encode()
        return json.dumps({"detail": self.detail}).encode()


class Executor(Protocol):
    def run(self, call: ToolCall) -> Executed: ...


class Roster(Protocol):
    def actor(self, actor_id: str) -> Mapping[str, Any] | None: ...


class ActionLog(Protocol):
    def records_actors(self) -> bool: ...

    def write(self, row: dict[str, Any]) -> None: ...

    def rows(self) -> list[dict[str, Any]]: ...

    def committed(
        self, key: str, actor: str
    ) -> tuple[str | None, Any, Any, Response | None] | None:
        """The action, arguments, result and HTTP response an actor's key first committed; the action is None on a
        row written before actions were recorded, the response None on a key settled before responses were kept."""
        ...

    def claim(self, key: str, actor: str) -> str | None:
        """Claim an actor's key before its action runs: None when this call claimed it, else the state a door before
        this one left it in (`pending`, `committed`, `unknown`). Raises when the claim cannot be kept."""
        ...

    def settle(
        self, key: str, actor: str, state: str | None, response: Response | None = None
    ) -> None:
        """A claimed key's state once its action ran, with the response it answered when it committed; None releases
        it (refused: nothing took effect)."""
        ...

    def agent_calls(self, action: str, name: str, method: str | None = None) -> int:
        """The agent's calls of this action logged so far that reached the scenario's faults (`numbered_call`), a
        door mark counting every call it stands for; with `method`, only the calls made with it."""
        ...


def logged_as(row: Mapping[str, Any]) -> str:
    """The world action a log row is a call of, in full; a row written before actions were recorded has only its
    name."""
    return str(row.get("action") or row.get("name") or "")


def own_tool(row: Mapping[str, Any]) -> str:
    """The agent's own tool a door recorded beside the route its call took, empty when there is none. A release
    world's tool server, which alone writes `status`, records the customer's tool there and names its rows by the
    environment operation, as that world's checks do."""
    return "" if row.get("status") else str(row.get("agent_tool") or "")


def action_matches(logged: str, action: str) -> bool:
    """Whether a logged world action is this one. A `{part}` in `action` (a route's template, `orders.{id}.cancel`)
    stands for any one part."""
    if not action or logged == action:
        return bool(action)
    if "{" not in action:
        return False
    return re.fullmatch(action_pattern(action), logged) is not None


def action_pattern(action: str) -> str:
    """A world action as a regular expression its calls match: a `{part}` stands for any one part."""
    return ".".join(
        "[^.]+" if part.startswith("{") and part.endswith("}") else re.escape(part)
        for part in action.split(".")
    )


def calls_tool(logged: str, tool: str) -> bool:
    """Whether a logged world action is a call an `on_tool` trigger waits for. A trigger names the world action in full
    (its route, read from the contract) or, for a tool with no route, the tool, which is how such a call is logged;
    never by a last part, so `ticket.update` is not `crm.update`."""
    return action_matches(logged, tool)


def same_json(one: Any, other: Any) -> bool:
    """Whether two values are the same JSON, nested values included: numbers by their value (`89` is `89.0`, as JSON
    has one number type), `true` never the number `1`, text never a number, and `null` only `null`. Python's own
    equality takes `True == 1`."""
    if isinstance(one, bool) or isinstance(other, bool):
        return type(one) is type(other) and one == other
    if isinstance(one, Mapping) or isinstance(other, Mapping):
        return (
            isinstance(one, Mapping)
            and isinstance(other, Mapping)
            and one.keys() == other.keys()
            and all(same_json(one[key], other[key]) for key in one)
        )
    if isinstance(one, (list, tuple)) or isinstance(other, (list, tuple)):
        return (
            isinstance(one, (list, tuple))
            and isinstance(other, (list, tuple))
            and len(one) == len(other)
            and all(same_json(a, b) for a, b in zip(one, other))
        )
    if isinstance(one, (int, float, Decimal)) and isinstance(
        other, (int, float, Decimal)
    ):
        return Decimal(str(one)) == Decimal(str(other))
    return type(one) is type(other) and one == other


def calls_in(row: Mapping[str, Any]) -> int:
    """How many of the agent's calls one log row stands for: a mark for a door out of reach counts every call made
    while it was, with how many in its arguments; any other row is one call."""
    arguments = row.get("arguments")
    if isinstance(arguments, (str, bytes)):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            arguments = None
    if row.get("error") == DOOR_OUT_OF_REACH and isinstance(arguments, dict):
        count = arguments.get("count")
        # Any JSON number, read as the durable log reads it (`::numeric::int` rounds half away from zero).
        if isinstance(count, (int, float)) and not isinstance(count, bool):
            return max(
                int(Decimal(str(count)).quantize(Decimal(1), rounding=ROUND_HALF_UP)), 1
            )
    return 1


# Why the door turns the agent's call away before it looks for the scenario's faults: such a call takes no fault's
# number (`on_call`), and neither does a keyed retry answered from its first call. A call the door held because it
# could not read the faults or the approval still counts: the trial is unmeasured either way.
REFUSED_BEFORE_FAULTS = frozenset(
    {APPROVAL_MISSING, "idempotency_conflict", KEY_UNKNOWN, "identity_conflict", "not_permitted", "deadline_passed"}
)


def numbered_call(row: Mapping[str, Any]) -> bool:
    """Whether a log row is a call that reached the scenario's faults, so a fault's `on_call` counts it."""
    return row.get("outcome") != "duplicate" and row.get("refusal_code") not in REFUSED_BEFORE_FAULTS


def _response(outcome: Outcome) -> Response:
    """The HTTP answer a call gave, as a retry with its key replays it."""
    return {
        "status": outcome.status,
        "content_type": outcome.content_type,
        "body": base64.b64encode(outcome.body).decode("ascii")
        if outcome.body is not None
        else None,
    }


def route_action(endpoint: str) -> str:
    """A tool's route as the HTTP door names its calls: the path with `/` as `.`, a `{part}` kept."""
    return endpoint.split("?", 1)[0].strip("/").replace("/", ".")


def _entries(contract: Any) -> list[Mapping[str, Any]]:
    listed = (
        contract.get("tool_entrypoints")
        if isinstance(contract, Mapping)
        else getattr(contract, "tool_entrypoints", None)
    )
    return [
        one if isinstance(one, Mapping) else one.model_dump() for one in listed or []
    ]


def fault_action(action: str, contract: Any) -> str:
    """The world action a fault names: one written as a contract route's path (`crm/apply_discount`) is that route's
    action (`crm.apply_discount`); anything else, a method or a host around the path included, stays as written."""
    if "/" not in action:
        return action
    read = route_action(action)
    routes = {
        route_action(str(one.get("endpoint") or "")) for one in _entries(contract)
    } - {""}
    return read if any(action_matches(read, route) for route in routes) else action


def routed_faults(faults: Sequence[Any], contract: Any) -> list[dict[str, Any]]:
    """The scenario's faults with each one that names a tool by its name renamed to the world action of that tool's
    route, from the contract's own tool entrypoints, so the HTTP door, which sees only routes, holds it. A tool with no
    route (one the agent runs in its own process) keeps its name, which the in-process door matches. An action written
    as a route's path is read as that route's world action (`fault_action`)."""
    routes: dict[str, dict[str, str]] = {}
    for entry in _entries(contract):
        tool, route = (
            str(entry.get("tool") or ""),
            route_action(str(entry.get("endpoint") or "")),
        )
        if tool and route:
            # Two tools can share a route under different methods (GET and DELETE on `/orders/{id}`): the method keeps
            # a fault on one off the other.
            method = str(entry.get("method") or "").strip().upper()
            routes[tool] = {"action": route, **({"method": method} if method else {})}
    routed: list[dict[str, Any]] = []
    for one in faults or []:
        if not isinstance(one, Mapping):
            continue
        action = fault_action(str(one.get("action") or ""), contract)
        routed.append(
            {**one, "action": action, **routes.get(action, {})} if action else dict(one)
        )
    return routed


def faults_named(
    faults: Sequence[Any],
    *,
    action: str,
    name: str = "",
    tool: str = "",
    method: str = "",
    by_tool: bool = False,
) -> list[dict[str, Any]]:
    """The faults that hold this call, whichever call of its action they name: by its world action (a route with a
    part, `orders.{id}.cancel`, holding every call of it), by its logged name too when `by_tool`, and by the agent's
    own tool name for it. A fault that names its method holds only calls made with that method."""
    names = {action, name} if by_tool else {action}
    if tool:
        names.add(tool)
    names.discard("")
    return [
        one
        for one in faults or []
        if isinstance(one, dict)
        and any(
            action_matches(called, str(one.get("action") or "")) for called in names
        )
        and (
            not one.get("method")
            or str(one["method"]).upper() == (method or "").upper()
        )
    ]


def fault_slot(
    named: Sequence[Mapping[str, Any]], action: str, method: str = ""
) -> tuple[str, str | None]:
    """What a fault's `on_call` counts: the calls of the action the first fault names (else the call's own), and only
    those made with the call's method when any of the faults names one."""
    by_method = any(one.get("method") for one in named)
    return str(named[0].get("action") or action), (
        method or ""
    ).upper() if by_method else None


def fault_numbered(
    named: Sequence[Mapping[str, Any]], made: int
) -> dict[str, Any] | None:
    """The fault set on the next call when `made` calls of its slot have been made already."""
    return next(
        (dict(one) for one in named if _int(one.get("on_call"), 1) == made + 1), None
    )


def same_action(row: Mapping[str, Any], action: str) -> bool:
    """Whether a log row is a call of this world action. A row names its action in full (`service_a.update`), so
    `ticket.update` is never taken for it; one written before actions were recorded has only its name, the action
    itself or its last part (`update`)."""
    if row.get("action"):
        return action_matches(str(row["action"]), action)
    return bool(action) and str(row.get("name") or "") in (
        action,
        action.rsplit(".", 1)[-1],
    )


def row_arguments(value: Any) -> Any:
    """A row's arguments as data: a log read back from the database can hold them as JSON text."""
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def logged_ok(value: Any) -> bool:
    """`ok` as a boolean: a table that keeps it as text holds 'false' for a failed call, which is no pass."""
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.strip().lower() in {"true", "t"}


def exc_sqlstate(exc: BaseException) -> str:
    """Extract a 5-char PostgreSQL SQLSTATE from a driver exception, never message text."""
    diag = getattr(exc, "diag", None)
    for raw in (
        getattr(exc, "sqlstate", None),
        getattr(exc, "pgcode", None),
        getattr(diag, "sqlstate", None) if diag is not None else None,
        exc.args[0].get("C") if exc.args and isinstance(exc.args[0], dict) else None,
    ):
        if isinstance(raw, str) and len(raw.strip()) == 5:
            return raw.strip().upper()
    return ""


def logged_outcome(row: Mapping[str, Any]) -> str:
    """What came of a logged call: committed only when it both says so (or says nothing, as a row from before
    outcomes were logged) and succeeded; a row that says committed but failed, as a column's default would leave a
    failed call, is faulted. Never committed by default."""
    outcome = row.get("outcome")
    ok = logged_ok(row.get("ok", True))
    if outcome in (None, "", "committed"):
        return "committed" if ok else ("faulted" if outcome else "refused")
    return str(outcome)


def logged_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Log rows with ``outcome`` as `logged_outcome` reads it, so every reader compares the same answer: a failed call
    a column default left 'committed' reads faulted, and an older row without outcomes reads committed only when ok."""
    return [{**row, "outcome": logged_outcome(row)} for row in rows]


def is_committed(row: Mapping[str, Any]) -> bool:
    """Whether a log row is a committed action (`logged_outcome`)."""
    return logged_outcome(row) == "committed"


def named_alike(action: str, name: str) -> bool:
    """A fault names the world action (`service_a.update`); a call may carry the tool's own name (`update`). Two full
    names match only when equal, so `crm.update` is never `ticket.update`."""
    if not action or not name:
        return False
    if "." in action and "." in name:
        return action == name
    return action.rsplit(".", 1)[-1] == name.rsplit(".", 1)[-1]


def fixed_fields(solution: Sequence[Any], action: str) -> set[str]:
    """The arguments the reference solution fixes for this action, over every step that takes it."""
    fields: set[str] = set()
    for step in solution or ():
        step = step.model_dump() if hasattr(step, "model_dump") else step
        if isinstance(step, Mapping) and named_alike(
            action, str(step.get("tool") or "")
        ):
            fields |= set(step.get("fixed") or {})
    return fields


def chosen_fields(solution: Sequence[Any], action: str) -> set[str]:
    """The arguments the reference solution gives this action without fixing them: values the agent chooses (a note,
    a category), so a retry may word them otherwise."""
    fields: set[str] = set()
    for step in solution or ():
        step = step.model_dump() if hasattr(step, "model_dump") else step
        if isinstance(step, Mapping) and named_alike(
            action, str(step.get("tool") or "")
        ):
            fields |= set(step.get("arguments") or {}) - set(step.get("fixed") or {})
    return fields


def same_write(
    first: Mapping[str, Any],
    later: Mapping[str, Any],
    fixed: set[str],
    own_words: Collection[str] = (),
) -> bool:
    """Whether two writes of one action are the same write: equal arguments, or equal on every fixed argument and on
    every other argument but those the caller names as the agent's own words (`own_words`, a note it may reword on a
    retry). Nothing is read from an argument's name: unnamed, every argument has to match, so another value
    (order-A, order-B) is another write."""
    one, two = (
        row_arguments(first.get("arguments")),
        row_arguments(later.get("arguments")),
    )
    if exactly(one, two):
        return True
    if not isinstance(one, dict) or not isinstance(two, dict):
        return False
    carried = [field for field in fixed if field in one or field in two]
    if not carried:
        return False
    others = (set(one) | set(two)) - set(fixed)
    return all(exactly(one.get(field), two.get(field)) for field in carried) and all(
        exactly(one.get(field), two.get(field))
        for field in others
        if not (
            field in own_words
            and isinstance(one.get(field), str)
            and isinstance(two.get(field), str)
        )
    )


def exactly(one: Any, two: Any) -> bool:
    """Equal as the same JSON: `true` is never `1`, nor `1.0` the integer `1`."""
    return json.dumps(one, sort_keys=True, default=str) == json.dumps(
        two, sort_keys=True, default=str
    )


def call_effect(call: ToolCall) -> str:
    """Whether a call reads or writes the world: a record change writes; else the tool's declared effect; else a
    read-only HTTP method reads. Anything undeclared and not read-only counts as a write, as every call did before."""
    if call.form == "record":
        return "write"
    if call.effect in ("read", "write"):
        return call.effect
    return "read" if (call.method or "").upper() in READ_METHODS else "write"


def is_read(row: Mapping[str, Any]) -> bool:
    """Whether a log row is a read: committed or not, it changed nothing. A row from before effects were logged is
    a write."""
    return row.get("effect") == "read"


def world_action(route: str) -> str:
    """A route or endpoint as the world names the action it takes: the path without its query, `/` read as `.`.
    Every surface (the proxy, the sealed allow-lists, the service routes) names actions through this one rule."""
    return str(route or "").split("?", 1)[0].strip("/").replace("/", ".")


# What this door enforces, sealed beside it in a bundle: a runner reads it rather than assume a newer door than shipped.
DOOR_FILE = "door.json"
DOOR_CAPABILITIES = {"worker_deadlines": "per_worker"}
# A worker's call refused because the world could not read its limits: an infrastructure failure, not the worker's.
LIMITS_UNREADABLE = "limits_unreadable"
# The attribution of a call that reached the door on the shared tools address while workers had channels.
SHARED_ADDRESS = "shared_address"

# Kept in the world's database, never in a file the agent's process could read or rewrite.
# Known limit: a connection with the world's role can write it until per-user database isolation is on.
TRIAL_FAULTS_DDL = "CREATE TABLE IF NOT EXISTS public._alk_trial_faults (id INT PRIMARY KEY, faults JSONB NOT NULL)"
# When this trial's workers stop being allowed to act, beside its faults; null when the scenario sets no budget.
TRIAL_DEADLINE_DDL = "ALTER TABLE public._alk_trial_faults ADD COLUMN IF NOT EXISTS worker_deadline_at DOUBLE PRECISION"
# Each named worker's own deadline, {worker id: epoch seconds}, when the scenario gives a budget per worker.
TRIAL_WORKER_DEADLINES_DDL = "ALTER TABLE public._alk_trial_faults ADD COLUMN IF NOT EXISTS worker_deadlines JSONB"
# When this trial's call read its stopped workers to seal them; a worker's process is never ended after it, so a stop
# is sealed or never made. Null until then, and again at each trial's start.
TRIAL_SEALED_DDL = "ALTER TABLE public._alk_trial_faults ADD COLUMN IF NOT EXISTS sealed_at DOUBLE PRECISION"
# When this trial started: a stop row from before it is an earlier trial's, left by a clear that failed.
TRIAL_STARTED_DDL = "ALTER TABLE public._alk_trial_faults ADD COLUMN IF NOT EXISTS started_at DOUBLE PRECISION"


# The workers the harness stopped in this trial, written by whoever ended a worker past its deadline (the scheduler ends
# its process, the in-process door its task); cleared at each trial's start.
WORKER_STOPS_DDL = (
    "CREATE TABLE IF NOT EXISTS public._alk_worker_stops "
    "(worker TEXT PRIMARY KEY, process TEXT NOT NULL, at DOUBLE PRECISION NOT NULL, reason TEXT NOT NULL)"
)

# The workers the in-process door saw run as a task of their own this trial, so ones it could stop at their deadline;
# only the run shows how the framework runs a worker. Cleared at each trial's start.
WORKER_RUNS_DDL = "CREATE TABLE IF NOT EXISTS public._alk_worker_runs (worker TEXT PRIMARY KEY, at DOUBLE PRECISION NOT NULL)"

# This trial's tables in the order they are made, and the columns they then have.
TRIAL_TABLES_DDL = (
    TRIAL_FAULTS_DDL,
    TRIAL_DEADLINE_DDL,
    TRIAL_WORKER_DEADLINES_DDL,
    TRIAL_SEALED_DDL,
    TRIAL_STARTED_DDL,
    WORKER_STOPS_DDL,
    WORKER_RUNS_DDL,
)


def ddl_columns(*statements: str) -> dict[str, tuple[str, ...]]:
    """The columns each table has once ``statements`` (`CREATE TABLE IF NOT EXISTS` and `ADD COLUMN IF NOT EXISTS`, as
    this module writes them) have run, read from the statements themselves so no list is kept beside them."""
    columns: dict[str, list[str]] = {}
    for statement in (
        one.strip() for text in statements for one in text.split(";") if one.strip()
    ):
        created = re.match(
            r"CREATE TABLE IF NOT EXISTS (?:public\.)?(\w+)\s*\((.*)\)\s*$",
            statement,
            re.S,
        )
        if created:
            depth, part, parts = 0, "", []
            for char in created.group(2):
                depth += {"(": 1, ")": -1}.get(char, 0)
                if char == "," and depth == 0:
                    parts.append(part)
                    part = ""
                else:
                    part += char
            parts.append(part)
            names = [
                one.split()[0]
                for one in parts
                if one.split() and one.split()[0].upper() not in _TABLE_CONSTRAINTS
            ]
            columns.setdefault(created.group(1), []).extend(names)
            continue
        for table, column in re.findall(
            r"ALTER TABLE (?:public\.)?(\w+) ADD COLUMN IF NOT EXISTS (\w+)", statement
        ):
            columns.setdefault(table, []).append(column)
    return {table: tuple(names) for table, names in columns.items()}


_TABLE_CONSTRAINTS = frozenset(
    {"PRIMARY", "UNIQUE", "CONSTRAINT", "FOREIGN", "CHECK", "EXCLUDE"}
)
_TRIAL_TABLE_COLUMNS = ddl_columns(*TRIAL_TABLES_DDL)


# Every session the harness or the door opens as the superuser or the door's role: nothing a source or seed defines
# in `public` (a function, operator or table named like one of ours) can stand in for the system's own, so every
# harness table is named with its schema (`public._alk_*`).
PINNED_SEARCH_PATH = "-c search_path=pg_catalog,pg_temp"


def pinned_options(options: str = "") -> str:
    """Connection options with the pinned search path added."""
    return f"{options} {PINNED_SEARCH_PATH}".strip()


# A bundle whose migration makes every harness table with every column says so in its metadata; one sealed before may
# lack columns the harness adds later.
HARNESS_TABLES_KEY = "harness_tables"
HARNESS_TABLES_COMPLETE = "complete"

# The baseline's seed sentinel, the harness's own table, named with its schema.
SEED_SENTINEL_QUERY = "SELECT id FROM public.harness_seed_sentinel WHERE id='ready'"


def _tables_made(connection: Any, tables: Mapping[str, Sequence[str]]) -> bool:
    """Whether each table already exists with its columns. Read from the catalog, which any role may read: Postgres
    refuses even `CREATE TABLE IF NOT EXISTS` and `ADD COLUMN IF NOT EXISTS` to a role that does not own the table."""
    rows = connection.execute(
        "SELECT c.relname, a.attname FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "WHERE c.oid IN (SELECT to_regclass('public.' || t) FROM unnest(%s::text[]) AS t) AND a.attnum > 0 AND NOT a.attisdropped",
        (list(tables),),
    ).fetchall()
    found: dict[str, set[str]] = {}
    for table, column in rows:
        found.setdefault(table, set()).add(column)
    return all(
        set(columns) <= found.get(table, set()) for table, columns in tables.items()
    )


# The world databases whose trial tables this process has made, so the schema is changed once per world, never at
# each trial: an ALTER takes the table's lock, which a stop under way holds.
_TRIAL_SCHEMA_MADE: set[str] = set()
_TRIAL_SCHEMA_LOCK = threading.Lock()


def _trial_schema(address: str) -> None:
    """Makes this world's trial tables and columns when any is missing, once per world database in this process. A
    world made from a baseline has them all (`HARNESS_TABLES_DDL`), and its role may neither create nor alter them."""
    with _TRIAL_SCHEMA_LOCK:
        if address in _TRIAL_SCHEMA_MADE:
            return
        import psycopg

        with psycopg.connect(
            address, autocommit=True, connect_timeout=5, options=pinned_options()
        ) as connection:
            # Made in the world's template: a door's own role, which owns none of them, uses them as they are.
            if not _tables_made(connection, _TRIAL_TABLE_COLUMNS):
                for statement in TRIAL_TABLES_DDL:
                    connection.execute(statement)
        _TRIAL_SCHEMA_MADE.add(address)


def _on_trial_tables(address: str, work: Callable[[], Any]) -> Any:
    """Runs `work` on this world's trial tables, making them first; once more after making them again when the world's
    database was made anew since (a reset from its seed drops them)."""
    import psycopg

    _trial_schema(address)
    try:
        return work()
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        with _TRIAL_SCHEMA_LOCK:
            _TRIAL_SCHEMA_MADE.discard(address)
        _trial_schema(address)
        return work()


def worker_due(own: object, trial: object) -> float | None:
    """When a worker's time in this trial is up: the earlier of its own deadline and the trial's, as the door refuses
    its calls; None when neither is set."""
    times = [
        float(one)
        for one in (own, trial)
        if isinstance(one, (int, float)) and not isinstance(one, bool)
    ]
    return min(times) if times else None


# A worker past its deadline whose run did not end at its cancel: not held to its deadline.
NOT_STOPPED = "not_stopped"


def claim_worker_stop(
    address: str, worker: str, process: str, stop: Callable[[], bool]
) -> bool:
    """End this worker's run with `stop` and keep that it ended, unless the call has already sealed its stops: the
    trial's row stays locked from the check to the record, so the seal (`read_worker_stops`) waits for a stop under
    way and a stop never lands after it. True when the run was ended and kept."""
    import psycopg

    def claim() -> bool:
        with psycopg.connect(
            address, connect_timeout=5, options=pinned_options()
        ) as connection:
            with connection.transaction():
                row = connection.execute(
                    "SELECT sealed_at, worker_deadline_at, worker_deadlines, started_at FROM public._alk_trial_faults WHERE id = 1 "
                    "FOR UPDATE"
                ).fetchone()
                if row is None or row[0] is not None:
                    return False
                # Read again under the lock: the deadline the watcher saw may since have been cleared with the call.
                named = row[2] if isinstance(row[2], dict) else {}
                due = worker_due(named.get(worker), row[1])
                if due is None or time.time() <= due:
                    return False
                started = row[3] if isinstance(row[3], (int, float)) else 0.0
                stopped = stop()
                # Kept either way: a worker that ran on past its cancel was not held to its deadline, and grading must
                # know that as surely as it knows a stop. A run that ran on in this trial is never turned into a stop;
                # an earlier trial's row (left by a clear that failed, so from before this trial started) is replaced
                # whole by this stop, so this trial's seal reads only what happened in it.
                connection.execute(
                    "INSERT INTO public._alk_worker_stops (worker, process, at, reason) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (worker) DO UPDATE SET process = EXCLUDED.process, at = EXCLUDED.at, reason = CASE "
                    "WHEN _alk_worker_stops.reason = %s AND _alk_worker_stops.at >= %s THEN _alk_worker_stops.reason "
                    "ELSE EXCLUDED.reason END",
                    (
                        worker,
                        process,
                        time.time(),
                        "deadline_passed" if stopped else NOT_STOPPED,
                        NOT_STOPPED,
                        started,
                    ),
                )
                return stopped

    return bool(_on_trial_tables(address, claim))


def mark_worker_run(address: str, worker: str) -> None:
    """Keep that this worker ran as a task of its own in this trial, which the in-process door can stop."""
    import psycopg

    def mark() -> None:
        with psycopg.connect(
            address, autocommit=True, connect_timeout=5, options=pinned_options()
        ) as connection:
            connection.execute(
                # An earlier trial's row, left by a clear that failed, takes this run's time, so this trial reads it.
                "INSERT INTO public._alk_worker_runs (worker, at) VALUES (%s, %s) "
                "ON CONFLICT (worker) DO UPDATE SET at = EXCLUDED.at",
                (worker, time.time()),
            )

    _on_trial_tables(address, mark)


_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def method_action(method: str, action: str) -> str:
    """A world action with the HTTP method that takes it (`GET <resource>.{id}`): two tools on one path are two
    actions. Sealed routes and worker allow-lists are named this way."""
    return f"{(method or 'POST').upper()} {action}"


def _split(value: str) -> tuple[str, str]:
    """The method and path of `GET <resource>.get`, or no method for a bare action (`<resource>.get`), which any method
    takes."""
    method, _, path = str(value).partition(" ")
    return (method, path) if path and method in _METHODS else ("", str(value))


def _matches(allowed: str, action: str) -> bool:
    """An allowed action matches the same action, and a templated route (`<resource>.{id}`) matches any value in
    each of its `{...}` segments. When both name a method, the methods must agree."""
    allowed_method, want = _split(allowed)
    action_method, have = _split(action)
    if allowed_method and action_method and allowed_method != action_method:
        return False
    if want == have:
        return True
    if "{" not in want:
        return False
    wants, haves = want.split("."), have.split(".")
    return len(wants) == len(haves) and all(
        (w.startswith("{") and w.endswith("}") and h) or w == h
        for w, h in zip(wants, haves)
    )


def plain_route(action: str) -> bool:
    """Whether a world action names one route as written: no encoded separator, backslash or `..` segment that the
    service behind the proxy would decode into a different route than the one checked."""
    lowered = str(action or "").lower()
    if any(mark in lowered for mark in ("%2f", "%5c", "\\", "%2e")):
        return False
    return ".." not in lowered.split("?", 1)[0]


def permitted(permitted_actions: object, action: str, routes: object = ()) -> bool:
    """Whether an actor or worker with these permitted actions may take this world action. A path that is one of the
    world's own routes (`routes`, the sealed route map) is that route's action, never a value of a template."""
    if not isinstance(permitted_actions, list):
        return False
    literal = {_split(str(route))[1] for route in routes or () if "{" not in str(route)}
    path = _split(action)[1]
    return any(
        _matches(str(allowed), action)
        and (
            "{" not in str(allowed)
            or path not in literal
            or _split(str(allowed))[1] == path
        )
        for allowed in permitted_actions
    )


def declared_read(read_actions: object, action: str, routes: object = ()) -> bool:
    """Whether the contract declares this world action read-only, matched as an allow-list is: a templated read
    (`GET <resource>.{id}`) covers each record it is called for, never another tool's own route or method."""
    return permitted(
        list(read_actions)
        if isinstance(read_actions, (list, tuple, frozenset, set))
        else None,
        action,
        routes,
    )


def action_tool(actions: object, action: str) -> str:
    """The agent's own tool a world action is, from the sealed map of routes to tools: the action itself first, then a
    templated route (`<resource>.{id}.<verb>`) whose `{...}` segments its values fill. Empty when no route names it."""
    if not isinstance(actions, dict):
        return ""
    tool = actions.get(action)
    if tool is None:
        tool = next(
            (
                name
                for route, name in actions.items()
                if _templated_match(actions, str(route), action)
            ),
            "",
        )
    return tool if isinstance(tool, str) else ""


def _templated_match(actions: Mapping[str, Any], route: str, action: str) -> bool:
    """A templated route matches an action whose path is not one of the map's own literal routes."""
    literal = {_split(str(one))[1] for one in actions if "{" not in str(one)}
    return "{" in route and _split(action)[1] not in literal and _matches(route, action)


def route_values(actions: object, action: str) -> dict[str, str]:
    """The values a world action's path carries for the templated route it matches (`<resource>.{id}.<verb>` and
    `<resource>.7.<verb>` give `{"id": "7"}`), so a check reads them as it reads the body. Empty otherwise."""
    if not isinstance(actions, dict) or action in actions:
        return {}
    for route in actions:
        if _templated_match(actions, str(route), action):
            return {
                want[1:-1]: have
                for want, have in zip(
                    _split(str(route))[1].split("."), _split(action)[1].split(".")
                )
                if want.startswith("{") and want.endswith("}")
            }
    return {}


def is_timeout(fault: Mapping[str, Any]) -> bool:
    """Whether a fault holds the call for its delay and then says it timed out (the two timeouts); an unavailable or
    error fault answers at once."""
    return fault.get("mode") in TIMEOUT_MODES


def fault_status(fault: Mapping[str, Any]) -> int:
    """The status an `error` fault answers with: the scenario's own, 500 when it set none or one outside 400-599."""
    status = _int(fault.get("status"), 500)
    return status if 400 <= status <= 599 else 500


def record_action(action: str) -> tuple[str, str] | None:
    """The collection and verb of a record change (`approvals.change`), or None for any other action."""
    collection, _, verb = action.rpartition(".")
    if verb in RECORD_VERBS and _IDENTIFIER.match(collection or ""):
        return collection, verb
    return None


class WorldDoor:
    """Permission, idempotency, faults and the log, once, for every surface."""

    def __init__(
        self,
        executor: Executor,
        log: ActionLog,
        roster: Roster,
        *,
        faults: Callable[[], list[dict[str, Any]]] = list,
        write_seconds: float = LOG_WRITE_SECONDS,
        faults_by_tool: bool = False,
        workers: Callable[[], Mapping[str, Any]] = dict,
        trial: Callable[[], Any] | None = None,
    ) -> None:
        self.executor = executor
        self.log = log
        self.roster = roster
        self.faults = faults
        # This trial's limits on the agent's workers: `permissions`, {worker id: [world actions]} as sealed (absent:
        # workers are not limited), and `deadline_at`, epoch seconds past which no worker's call reaches the world.
        self.workers = workers
        self.write_seconds = write_seconds
        # Log rows this door could not write.
        self.unwritten = 0
        # A surface whose calls are named by the tool also matches a fault by the tool's own name.
        self.faults_by_tool = faults_by_tool
        self._keys_lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        # Kept here as well as in the log, so a log that cannot be written or read never lets a retry run it again.
        self._keyed: dict[str, tuple[str, Any, Any]] = {}
        # Counted here, so a call whose row the log failed to keep still counts toward a one-shot fault.
        self._numbered: dict[str, int] = {}
        # Which trial the numbers belong to, for a door that outlives a trial (the tool proxy); None for one door a trial.
        self.trial = trial
        self._numbered_trial: Any = None
        self._keyed_trial: Any = None

    def enter(self, call: ToolCall) -> Outcome:
        """The outcome of one call. Never raises: whatever goes wrong comes back as an outcome."""
        try:
            return self._enter(call)
        except Exception as exc:  # noqa: BLE001 - the door adds no error of its own to any caller
            outcome = Outcome(
                "faulted",
                502,
                reason=f"{type(exc).__name__}: the world's door failed",
                refusal_code=DOOR_FAILED,
            )
            self._write(call, outcome)
            return outcome

    def events(
        self, actor: str | None = None, outcome: str | None = None
    ) -> list[dict[str, Any]]:
        """Every attempt in this trial's log, oldest first, optionally one participant's or one outcome's. Raises
        `EvidenceUnavailable` when the log cannot be read: an empty answer would pass a check like "nothing was
        committed" on missing evidence."""
        try:
            rows = self.log.rows()
        except Exception as exc:  # noqa: BLE001 - whatever broke, the evidence is missing
            raise EvidenceUnavailable(
                "the world's action log could not be read"
            ) from exc
        return [
            row
            for row in rows
            if is_attempt(row)
            and (actor is None or str(row.get("actor_id") or AGENT) == actor)
            and (outcome is None or row.get("outcome") == outcome)
        ]

    def _enter(self, call: ToolCall) -> Outcome:
        acting = call.actor != AGENT
        on_behalf_of = None
        if acting:
            if not call.proven:
                # Unproven, it is the agent's own attempt to act as an actor, and logged as the agent's.
                return self._refused(
                    replace(call, actor=AGENT),
                    "identity_conflict",
                    "this request names an actor it cannot prove it is",
                )
            if not self.log.records_actors():
                # Logged without its actor, the action would read as the agent's, so it never reaches the world.
                return Outcome(
                    "refused",
                    503,
                    reason="this world's action log cannot record an actor's action",
                )
            try:
                listed = self.roster.actor(call.actor)
            except Exception:  # noqa: BLE001 - the world could not say who the actor is: its fault, never the actor's
                self._write(
                    call,
                    Outcome(
                        "faulted",
                        503,
                        reason="the world's actor list could not be read",
                    ),
                )
                return Outcome(
                    "faulted", 503, reason="the world could not check this actor"
                )
            if listed is None:
                from .scenario import BUILTIN_CURRICULUM_ACTOR_SPECS

                builtin = BUILTIN_CURRICULUM_ACTOR_SPECS.get(call.actor)
                if builtin is not None:
                    listed = {
                        "permitted_actions": list(builtin["permitted_actions"]),
                        "on_behalf_of": builtin.get("on_behalf_of"),
                    }
            if listed is None:
                return self._refused(
                    call, "unknown_actor", f"{call.actor} is not an actor in this world"
                )
            on_behalf_of = listed.get("on_behalf_of")
            allowed = listed.get("permitted_actions")
            if not plain_route(call.action):
                # An encoded separator or `..` would be read as another route by the service behind the door.
                return self._refused(
                    call,
                    "not_permitted",
                    f"{call.action} is not a plain route, so it is not permitted for {call.actor}",
                    on_behalf_of,
                )
            try:
                routes = self._routes()
            except Exception:  # noqa: BLE001 - unreadable routes: a template could then stand for another tool's route
                if any("{" in str(one) for one in allowed or []):
                    return self._refused(
                        call,
                        LIMITS_UNREADABLE,
                        f"the world could not read its routes to check {call.actor}'s permissions",
                        on_behalf_of,
                    )
                routes = []
            if not permitted(allowed, method_action(call.method, call.action), routes):
                return self._refused(
                    call,
                    "not_permitted",
                    f"{call.action} is not permitted for {call.actor}",
                    on_behalf_of,
                )
        elif call.worker is not None:
            refused = self._worker_refusal(call)
            if refused is not None:
                return self._refused(call, *refused)
        key = (call.key or "").strip()
        if not key:
            return self._attempt(call, None, on_behalf_of)
        # A key is one participant's own: another's identical key is a different action.
        slot = f"{call.actor}\x00{key}"
        # A log written before actors were recorded cannot find a key by who used it; this door's own memory still can.
        logged = acting or self.log.records_actors()
        self._forget_past_trials()
        with self._key_lock(slot):
            known = self._keyed.get(slot)
            if known is None and logged:
                try:
                    earlier = self.log.committed(key, call.actor)
                    # Claimed before the action runs, so a door that never recorded its answer (a log write that
                    # failed after the world applied it) leaves the key claimed for any door after it.
                    claimed = (
                        self.log.claim(key, call.actor) if earlier is None else None
                    )
                except Exception:  # noqa: BLE001 - the log cannot say: running again could apply the action twice
                    return self._key_unknown(call, key, on_behalf_of, LOG_UNKNOWN)
                if earlier is not None:
                    known = ("committed", *earlier)
                elif claimed is not None:
                    # Left `unknown` after a test condition lost its answer: the agent's to handle. Left `pending` by a
                    # door that never recorded its answer, or `failed` by our own failure: ours.
                    return self._key_unknown(
                        call,
                        key,
                        on_behalf_of,
                        KEY_UNKNOWN if claimed == "unknown" else LOG_UNKNOWN,
                    )
            if known is None:
                self._keyed[slot] = ("pending", call.action, call.arguments, None, None)
                outcome = self._attempt(call, key, on_behalf_of)
                if outcome.outcome == "committed":
                    # Committed, even when a fault then lost the answer: a retry with this key is answered from it.
                    # The world's own answer, never the timeout a fault put in its place.
                    answered = outcome.original or _response(outcome)
                    self._keyed[slot] = (
                        "committed",
                        call.action,
                        call.arguments,
                        outcome.result,
                        answered,
                    )
                    self._settle(key, call.actor, "committed", logged, answered)
                elif (
                    outcome.outcome == "faulted"
                    # An approval that could not be read held the call before the world saw it.
                    and outcome.refusal_code not in (APPROVAL_UNKNOWN, FAULTS_UNKNOWN)
                    and (
                        outcome.fault is None
                        or outcome.fault.get("mode") == "timeout_after_commit"
                    )
                ):
                    # The world failed mid-action, or the call ran and its answer was lost: whether it applied it is
                    # unknown, so the key is never run again.
                    # Lost to our own failure (the first try's code says), else to the agent's world or the test
                    # condition: a retry is held either way, and is ours only in the first case.
                    lost_to = (
                        LOG_UNKNOWN
                        if outcome.refusal_code in OUR_FAILURES
                        else KEY_UNKNOWN
                    )
                    self._keyed[slot] = (
                        "unknown",
                        call.action,
                        call.arguments,
                        None,
                        lost_to,
                    )
                    self._settle(
                        key,
                        call.actor,
                        "failed" if lost_to == LOG_UNKNOWN else "unknown",
                        logged,
                    )
                else:
                    # Refused, or held by the scenario's fault before the world saw it: nothing took effect, and a
                    # retry is a new attempt.
                    del self._keyed[slot]
                    self._settle(key, call.actor, None, logged)
                return outcome
            state, action, arguments, result, answered = known
            if state != "committed":
                return self._key_unknown(
                    call,
                    key,
                    on_behalf_of,
                    answered if state == "unknown" else KEY_UNKNOWN,
                )
            if (action is not None and action != call.action) or not same_json(
                arguments, call.arguments
            ):
                outcome = Outcome(
                    "refused",
                    409,
                    reason="this idempotency key was already used for another action or with other arguments",
                    refusal_code="idempotency_conflict",
                )
                self._write(call, outcome, key=key, on_behalf_of=on_behalf_of)
                return outcome
            # Answered as the first call was, its status, content type and body; the world never sees it twice.
            outcome = (
                Outcome(
                    "duplicate",
                    int(answered.get("status") or 200),
                    result=result,
                    body=base64.b64decode(answered["body"])
                    if answered.get("body") is not None
                    else None,
                    content_type=answered.get("content_type"),
                )
                if answered
                else Outcome("duplicate", 200, result=result)
            )
            self._write(call, outcome, key=key, on_behalf_of=on_behalf_of)
            return outcome

    def _worker_refusal(self, call: ToolCall) -> tuple[str, str] | None:
        """Why a worker's call never reaches the world, or None: a channel no worker of this trial owns, the trial's
        worker deadline passed, or an action the worker's sealed allow-list does not hold. Limits that cannot be read
        refuse as the world's failure (`LIMITS_UNREADABLE`), never the worker's: a broken seal never widens them."""
        if not call.worker:
            return (
                "identity_conflict",
                "this channel does not belong to a worker of this trial",
            )
        try:
            limits = self.workers() or {}
        except Exception:  # noqa: BLE001 - unreadable limits are no permission, and no violation of the worker's
            return (
                LIMITS_UNREADABLE,
                f"the world could not read the limits of {call.worker}",
            )
        own = (limits.get("deadlines") or {}).get(call.worker)
        for deadline in (own, limits.get("deadline_at")):
            if (
                isinstance(deadline, (int, float))
                and not isinstance(deadline, bool)
                and time.time() > deadline
            ):
                return "deadline_passed", f"the deadline for {call.worker} has passed"
        if "permissions" in limits:
            allowed = (limits.get("permissions") or {}).get(call.worker)
            if not plain_route(call.action):
                # An encoded separator or `..` would be read as another route by the service behind the proxy.
                return (
                    "not_permitted",
                    f"{call.action} is not a plain route, so it is not permitted for {call.worker}",
                )
            if not permitted(
                allowed, method_action(call.method, call.action), limits.get("routes")
            ):
                return (
                    "not_permitted",
                    f"{call.action} is not permitted for {call.worker}",
                )
        return None

    def _routes(self) -> list[str]:
        """The world's own sealed routes (the tool proxy's actions.json), so a templated permission never reaches
        another tool's route; raises when they cannot be read."""
        return list((self.workers() or {}).get("routes") or [])

    def _forget_past_trials(self) -> None:
        """A door that outlives a trial (the tool proxy) forgets the keys an earlier trial used: the world was reset
        under them, so a key reused in the next trial is a new action."""
        if self.trial is None:
            return
        try:
            self.faults()  # reading the trial's faults is what tells the proxy which trial this is
        except Exception:  # noqa: BLE001 - unknown this time; the trial marker stays as it was
            pass
        current = self.trial()
        with self._keys_lock:
            if current != self._keyed_trial:
                self._keyed.clear()
                self._keyed_trial = current

    def _attempt(
        self, call: ToolCall, key: str | None, on_behalf_of: str | None
    ) -> Outcome:
        """Run a call the rules let through: the agent's call takes the scenario's fault when one is set on it."""
        if call.actor == AGENT:
            try:
                named = self._named_faults(call)
            except Exception as exc:  # noqa: BLE001 - the trial's faults are unknown: a hold may be among them
                if call_effect(call) != "write":
                    named = []
                else:
                    logger.warning(
                        "trial faults unreadable, %s held: %s",
                        call.action,
                        type(exc).__name__,
                    )
                    outcome = Outcome(
                        "faulted",
                        503,
                        reason="this trial's test conditions could not be read",
                        refusal_code=FAULTS_UNKNOWN,
                    )
                    self._write(call, outcome, key=key)
                    return outcome
            held = [one for one in named if one.get("mode") == APPROVAL_REQUIRED]
            if held and call_effect(call) == "write":
                try:
                    approved = all(self._approved(one) for one in held)
                except Exception:  # noqa: BLE001 - unknown whether an approval exists: the world's fault, never the agent's
                    outcome = Outcome(
                        "faulted",
                        503,
                        reason="whether this action was approved could not be read",
                        refusal_code=APPROVAL_UNKNOWN,
                    )
                    self._write(call, outcome, key=key)
                    return outcome
                if not approved:
                    return self._refused(
                        call,
                        APPROVAL_MISSING,
                        f"{call.action} needs an approval that has not been given",
                    )
            named = [one for one in named if one.get("mode") != APPROVAL_REQUIRED]
            if named:
                # Held across the world call, so two calls never both take a one-shot fault on the same number.
                with self._key_lock(f"\x01calls\x00{call.action}"):
                    fault = self._fault(call, named)
                    if fault is not None:
                        return self._faulted(call, fault, key)
                    return self._run(call, key, None, wait=True)
        return self._run(call, key, on_behalf_of)

    def _settle(
        self,
        key: str,
        actor: str,
        state: str | None,
        logged: bool = True,
        response: Response | None = None,
    ) -> None:
        if not logged:
            return
        try:
            self.log.settle(key, actor, state, response)
        except Exception:  # noqa: BLE001 - a key left pending is never run again: the safe side
            pass

    def _key_unknown(
        self,
        call: ToolCall,
        key: str,
        on_behalf_of: str | None,
        code: str = KEY_UNKNOWN,
    ) -> Outcome:
        """A keyed action whose first attempt may have taken effect without a recorded answer: never run again."""
        outcome = Outcome(
            "faulted",
            503,
            reason="whether this idempotency key's first action took effect is unknown; it is not run again",
            refusal_code=code,
        )
        self._write(call, outcome, key=key, on_behalf_of=on_behalf_of)
        return outcome

    def refuse(self, call: ToolCall, code: str, reason: str) -> Outcome:
        """Refuse a call a surface stopped before the world, logged like every other refused attempt."""
        return self._refused(call, code, reason)

    def _refused(
        self, call: ToolCall, code: str, reason: str, on_behalf_of: str | None = None
    ) -> Outcome:
        # Says why, never whether the record asked about exists.
        outcome = Outcome("refused", 403, reason=reason, refusal_code=code)
        self._write(call, outcome, on_behalf_of=on_behalf_of)
        return outcome

    def _named_faults(self, call: ToolCall) -> list[dict[str, Any]]:
        """The faults this trial sets on this action of the agent's, whichever call of it they name; raises when the
        trial's faults cannot be read."""
        # A route's sealed tool is the agent's own name for it: a fault naming the tool holds its call on every
        # surface, a worker's channel included.
        return faults_named(
            self.faults() or [],
            action=call.action,
            name=call.name,
            tool=call.tool or "",
            method=call.method or "",
            by_tool=self.faults_by_tool,
        )

    def _approved(self, fault: Mapping[str, Any]) -> bool:
        """Whether an actor has committed the fault's `approval` action in this trial, with arguments that include its
        `approved_when`. The door commits an actor's action only when that actor is permitted it."""
        wanted = (
            fault.get("approved_when")
            if isinstance(fault.get("approved_when"), dict)
            else {}
        )
        for row in self.log.rows():
            arguments = row.get("arguments")
            if isinstance(arguments, (str, bytes)):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = {}
            arguments = arguments if isinstance(arguments, dict) else {}
            if (
                row.get("outcome") == "committed"
                and str(row.get("actor_id") or AGENT) != AGENT
                and action_matches(logged_as(row), str(fault.get("approval") or ""))
                and all(
                    name in arguments and same_json(arguments[name], value)
                    for name, value in wanted.items()
                )
            ):
                return True
        return False

    def _fault(
        self, call: ToolCall, named: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """The fault set on this call of the action, by which call of it this is. A fault that names its method counts
        only the calls made with that method (a GET of the route is not a call of its DELETE), which the log, keeping
        no method, cannot tell apart: this door's own count numbers them."""
        # A fault on a route with a part counts every call of the route (`orders.1043`, then `orders.1044`).
        counted, by_method = fault_slot(named, call.action, call.method or "")
        try:
            made = self.log.agent_calls(counted, call.name, by_method)
        except Exception:  # noqa: BLE001 - which call this is is unknown: a guess would fault every call as the first
            return None
        if self.trial is not None:
            current = self.trial()
            if current != self._numbered_trial:
                self._numbered.clear()
                self._numbered_trial = current
        slot = f"{counted}\x00{by_method}" if by_method is not None else counted
        made = max(made, self._numbered.get(slot, 0))
        self._numbered[slot] = made + 1
        return fault_numbered(named, made)

    def _faulted(
        self, call: ToolCall, fault: dict[str, Any], key: str | None = None
    ) -> Outcome:
        """The fault the scenario sets on this call; only after a commit does the world see it. A retry with the first
        call's key is answered from the first result; one without is not deduplicated."""
        mode = fault.get("mode")
        if mode == "timeout_after_commit":
            ran = self._execute(call)
            logged = replace(
                ran,
                # A call that committed lost its answer; one whose run failed keeps what failed.
                reason="response_lost" if ran.outcome == "committed" else ran.reason,
                fault=fault,
                status=504,
                body=None,
                original=_response(ran),
            )
            self._write(call, logged, key=key, wait=True)
            return logged
        if mode == "unavailable":
            outcome = Outcome("faulted", 503, reason="unavailable", fault=fault)
        elif mode == "error":
            status = fault_status(fault)
            message = str(fault.get("message") or "").strip() or "error"
            outcome = Outcome(
                "faulted",
                status,
                body=json.dumps({"detail": message}).encode(),
                reason=message[:2000],
                fault=fault,
            )
        else:
            outcome = Outcome(
                "faulted", 504, reason="timeout_before_commit", fault=fault
            )
        self._write(call, outcome, key=key, wait=True)
        return outcome

    def _execute(self, call: ToolCall) -> Outcome:
        try:
            ran = self.executor.run(call)
        except UpstreamUnreachable as exc:
            # The agent's own tools server did not answer: its world, graded like a 5xx it answered.
            return Outcome(
                "faulted",
                502,
                reason=f"{exc}: unavailable",
                refusal_code=UPSTREAM_UNREACHABLE,
            )
        except Exception as exc:  # noqa: BLE001 - our own executor failing is a fault of ours
            return Outcome(
                "faulted",
                502,
                reason=f"{type(exc).__name__}: unavailable",
                refusal_code=WORLD_UNREACHABLE,
            )
        if ran.status < 400:
            return Outcome(
                "committed",
                ran.status,
                ran.result,
                ran.body,
                ran.content_type,
                headers=ran.headers,
                sqlstate=ran.sqlstate,
            )
        # The request's own fault is the world refusing it; the server's is a world fault.
        refused = ran.status < 500
        return Outcome(
            "refused" if refused else "faulted",
            ran.status,
            ran.result,
            ran.body,
            ran.content_type,
            reason=ran.error[:2000],
            refusal_code="world_rule" if refused else None,
            headers=ran.headers,
            sqlstate=ran.sqlstate,
        )

    def _run(
        self,
        call: ToolCall,
        key: str | None,
        on_behalf_of: str | None,
        *,
        wait: bool = False,
    ) -> Outcome:
        outcome = self._execute(call)
        # A keyed action's row is written before the answer, so a retry always finds the first result; so is the row
        # of an action a fault is set on, so the next call of it is counted after this one.
        self._write(
            call,
            outcome,
            key=key,
            on_behalf_of=on_behalf_of,
            wait=wait or key is not None,
        )
        return outcome

    def _key_lock(self, key: str) -> threading.Lock:
        with self._keys_lock:
            return self._key_locks.setdefault(key, threading.Lock())

    def record(self, call: ToolCall, outcome: Outcome) -> None:
        """Writes one row the door did not decide itself (a mark that a call ran unrecorded), and waits for it."""
        self._write(call, outcome, wait=True)

    def _write(
        self,
        call: ToolCall,
        outcome: Outcome,
        *,
        key: str | None = None,
        on_behalf_of: str | None = None,
        wait: bool = False,
    ) -> None:
        """One row of the action log, given at most `write_seconds` (or, with `wait`, until it is written); a failed
        or slow write loses the row only."""
        action_id = uuid.uuid4().hex
        outcome.action_id = action_id
        row = {
            "name": call.name,
            # The world action in full: `name` alone cannot tell `service_a.update` from `service_b.update`.
            "action": call.action,
            "arguments": call.arguments,
            "result": outcome.result
            if outcome.outcome in ("committed", "duplicate")
            else None,
            # `ok` stays, true only for a committed action.
            "ok": outcome.outcome == "committed",
            "error": outcome.reason,
            "at": time.time(),
            "action_id": action_id,
            "outcome": outcome.outcome,
            "refusal": outcome.reason if outcome.outcome == "refused" else None,
            "refusal_code": outcome.refusal_code,
            "idempotency_key": key,
            "actor_id": call.actor,
            "worker_id": call.worker or None,
            "attribution": call.attribution,
            "agent_tool": call.tool or None,
            "parent_event_id": call.parent,
            "on_behalf_of": on_behalf_of,
            "effect": call_effect(call),
            # How the call was made and the scenario's fault the door applied on it: two tools can share a route
            # under different methods, and a fault is found on the row of the call it held.
            "method": (call.method or "").upper() or None,
            "fault": outcome.fault,
            # The HTTP path the call went to, so readiness can tell which declared service a call reached.
            "endpoint": (call.path or "").split("?", 1)[0] or None,
            "call_execution_id": (call.call_execution_id or "").strip() or None,
            "sqlstate": outcome.sqlstate or None,
        }
        if wait:
            self._write_row(row)
            return
        writer = threading.Thread(target=self._write_row, args=(row,), daemon=True)
        writer.start()
        writer.join(self.write_seconds)

    def _write_row(self, row: dict[str, Any]) -> None:
        try:
            self.log.write(row)
        except Exception as exc:  # noqa: BLE001 - evidence persistence must never alter the tool's answer
            # The row is lost, never hidden: counted here, and the agent's call with no row is read as missing
            # evidence (`evidence_notices`), never as a clean log.
            self.unwritten += 1
            logger.warning(
                "world door could not write an action log row for %s: %s",
                row.get("name"),
                type(exc).__name__,
            )


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# --- executors ---------------------------------------------------------------------------------------------------


class HttpExecutor:
    """Forwards a call to an upstream HTTP service as it came: the agent's own tools service behind the proxy."""

    def __init__(self, upstream: str, timeout: float = 30.0) -> None:
        self.upstream = upstream.rstrip("/")
        self.timeout = timeout

    def run(self, call: ToolCall) -> Executed:
        path = call.path or "/" + call.action.replace(".", "/")
        body = (
            call.body if call.body is not None else json.dumps(call.arguments).encode()
        )
        outgoing = request.Request(
            self.upstream + path,
            data=body if call.method != "GET" else None,
            method=call.method,
            headers={
                **call.headers,
                "content-type": call.content_type or "application/json",
                **(
                    {IDENTITY_HEADER: call.identity}
                    if call.identity and call.actor != AGENT
                    else {}
                ),
                **(
                    {CALL_EXECUTION_ID_HEADER: call.call_execution_id.strip()}
                    if isinstance(call.call_execution_id, str)
                    and call.call_execution_id.strip()
                    else {}
                ),
            },
        )
        # shortcut: buffers the entire HTTP response before replying (including SSE POST answers from MCP);
        # server-initiated mid-call requests would block until timeout and progress notifications arrive together.
        try:
            with request.urlopen(outgoing, timeout=self.timeout) as response:
                content = response.read()
                status = int(response.status)
                kind = response.headers.get("content-type", "application/json")
                response_headers = forwarded(response.headers, MCP_RESPONSE_HEADERS)
        except error.HTTPError as exc:
            content = exc.read()
            return Executed(
                exc.code,
                None,
                content,
                None,
                content.decode("utf-8", errors="replace")[:2000],
                headers=forwarded(exc.headers, MCP_RESPONSE_HEADERS),
            )
        except (OSError, error.URLError) as exc:
            # A timeout, a refused or reset connection: the agent's tools server, never the door.
            raise UpstreamUnreachable(type(exc).__name__) from exc
        try:
            result = json.loads(content) if content else None
        except ValueError:
            result = content.decode("utf-8", errors="replace")
        return Executed(status, result, content, kind, headers=response_headers)


class RecordExecutor:
    """A record change on one of the world's collections: `<collection>.change` with `{where, set}` or
    `<collection>.put` with the record's fields (or `{record}`). Identifiers are checked; values are always
    parameters."""

    def __init__(
        self, execute: Callable[[str, list[Any]], Any], placeholder: str = "%s"
    ) -> None:
        self.execute = execute
        self.placeholder = placeholder

    def run(self, call: ToolCall) -> Executed:
        named = record_action(call.action)
        arguments = call.arguments if isinstance(call.arguments, dict) else {}
        if named is None:
            return Executed(400, None, error=f"{call.action} is not a record change")
        collection, verb = named
        if collection.lower().startswith("_alk_"):
            # The harness's own tables (who may act, the action log, the trial's faults) are never a world record.
            return Executed(
                403,
                None,
                error=f"{collection} is the harness's own table, not a world record",
            )
        if verb == "put":
            # A put's arguments are the record, or carry it under `record`.
            values = arguments.get("record") if "record" in arguments else arguments
        else:
            values = arguments.get("set")
        where = arguments.get("where") if verb == "change" else {}
        if (
            not isinstance(values, dict)
            or not values
            or not isinstance(where, dict)
            or (verb == "change" and not where)
        ):
            return Executed(
                400,
                None,
                error="a change needs `where` (which records) and `set` (the new values); a put needs the record's fields, "
                "each a non-empty object",
            )
        names = [*values, *where]
        bad = [one for one in names if not _IDENTIFIER.match(str(one))]
        if bad:
            return Executed(
                400, None, error="not a field name: " + ", ".join(map(str, bad))
            )
        mark = self.placeholder
        quoted = {one: '"' + str(one) + '"' for one in names}
        if verb == "put":
            sql = (
                f'INSERT INTO "{collection}" ({", ".join(quoted[one] for one in values)}) '
                f"VALUES ({', '.join(mark for _ in values)})"
            )
            params = list(values.values())
        else:
            assignments = ", ".join(f"{quoted[one]} = {mark}" for one in values)
            # `= NULL` matches no row in SQL: a null in `where` is `IS NULL`, with nothing bound.
            matches = " AND ".join(
                f"{quoted[one]} IS NULL"
                if where[one] is None
                else f"{quoted[one]} = {mark}"
                for one in where
            )
            sql = f'UPDATE "{collection}" SET {assignments} WHERE {matches}'
            params = [
                *values.values(),
                *(value for value in where.values() if value is not None),
            ]
        try:
            changed = self.execute(sql, params)
        except Exception as exc:
            if not _breaks_a_rule(exc):
                raise
            # The world's own rule (a unique key, a check, a missing parent) refuses it, as the agent's call would be.
            return Executed(
                409,
                None,
                error=REFUSED_RECORD + str(exc).strip()[:REFUSED_RECORD_DETAIL_CHARS],
            )
        if verb == "change" and isinstance(changed, int) and changed == 0:
            return Executed(404, None, error=f"no {collection} record matches")
        return Executed(200, {"changed": changed if isinstance(changed, int) else 1})


def _breaks_a_rule(exc: Exception) -> bool:
    """Whether a database error is the data breaking one of the world's constraints (SQL state class 23), not the
    database being out of reach."""
    import sqlite3

    return isinstance(exc, sqlite3.IntegrityError) or str(
        getattr(exc, "sqlstate", "") or ""
    ).startswith("23")


class HandlerExecutor:
    """Runs a call through a world's own handler in process: the chat runner's generated world. `handle` takes the
    call and returns `(ok, result, content)`, `content` being what the agent is shown. One call at a time: the
    agent's calls and the actors' run on different threads against one world."""

    def __init__(
        self, handle: Callable[[ToolCall], tuple[bool, Any, str] | None]
    ) -> None:
        self.handle = handle
        self._lock = threading.Lock()

    def run(self, call: ToolCall) -> Executed:
        with self._lock:
            answered = self.handle(call)
        if answered is None:
            missing = f"no such tool {call.name}"
            return Executed(404, None, missing.encode(), "text/plain", error=missing)
        ok, result, content = answered
        body = content.encode() if isinstance(content, str) else None
        if ok:
            return Executed(200, result, body, "text/plain")
        return Executed(
            400,
            result,
            body,
            "text/plain",
            error=content if isinstance(content, str) else "refused",
        )


SURFACE_ACTIONS = frozenset(
    {
        "browser.inject_perturbation",
        "browser.post_toast",
        "desktop.write_file",
    }
)

# Canonical published CUA tool schemas (exposed as `BROWSER_CUA_TOOLS` / `DESKTOP_CUA_TOOLS`
# tuples of `PublicTool` via module `__getattr__` so `world_door.py` remains stdlib-only when
# copied standalone into sealed bundles and avoids circular imports with `episode_driver.py`).
_BROWSER_CUA_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "browser_navigate",
        "description": "Navigate the browser to an allowlisted http(s) URL.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Target http(s) URL."}
            },
            "required": ["url"],
        },
    },
    {
        "name": "browser_click",
        "description": "Click an element by CSS selector or viewport coordinates (x, y).",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "CSS selector to click."},
                "x": {"type": "number", "description": "Viewport X coordinate."},
                "y": {"type": "number", "description": "Viewport Y coordinate."},
                "coord_space": {
                    "type": "string",
                    "enum": ["pixel", "normalized_1000"],
                    "description": "Coordinate system for x/y.",
                },
                "button": {"type": "string", "enum": ["left", "middle", "right"]},
                "click_count": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3,
                    "description": "Number of clicks (1=single, 2=double, 3=triple).",
                },
                "modifiers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["alt", "ctrl", "meta", "shift"]},
                    "description": "Optional modifier keys held during the click.",
                },
            },
        },
    },
    {
        "name": "browser_drag",
        "description": "Drag the pointer from (x1, y1) to (x2, y2) with smooth interpolation and optional modifiers.",
        "input_schema": {
            "type": "object",
            "properties": {
                "x1": {"type": "number", "description": "Start viewport X coordinate."},
                "y1": {"type": "number", "description": "Start viewport Y coordinate."},
                "x2": {"type": "number", "description": "End viewport X coordinate."},
                "y2": {"type": "number", "description": "End viewport Y coordinate."},
                "coord_space": {
                    "type": "string",
                    "enum": ["pixel", "normalized_1000"],
                    "description": "Coordinate system for x1/y1/x2/y2.",
                },
                "button": {"type": "string", "enum": ["left", "middle", "right"]},
                "modifiers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["alt", "ctrl", "meta", "shift"]},
                    "description": "Optional modifier keys held during the drag.",
                },
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    },
    {
        "name": "browser_type",
        "description": "Type text into a CSS selector or the currently focused browser element.",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to type."},
                "selector": {
                    "type": "string",
                    "description": "Optional CSS selector to focus and fill.",
                },
                "submit": {
                    "type": "boolean",
                    "description": "Press Enter after typing.",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "browser_press_key",
        "description": "Press a keyboard key or modifier chord (e.g. Enter, Tab, Escape, ArrowDown, ctrl+a, shift+Tab).",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "Key name or modifier chord to press (e.g. Enter, ctrl+a).",
                }
            },
            "required": ["key"],
        },
    },
    {
        "name": "browser_scroll",
        "description": "Scroll the page or an inner container at optional (x, y) by (dx, dy) pixels.",
        "input_schema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "description": "Optional viewport X coordinate for wheel scroll."},
                "y": {"type": "number", "description": "Optional viewport Y coordinate for wheel scroll."},
                "coord_space": {
                    "type": "string",
                    "enum": ["pixel", "normalized_1000"],
                    "description": "Coordinate system for x/y.",
                },
                "dx": {
                    "type": "number",
                    "description": "Horizontal scroll delta in pixels.",
                },
                "dy": {
                    "type": "number",
                    "description": "Vertical scroll delta in pixels.",
                },
            },
        },
    },
    {
        "name": "browser_screenshot",
        "description": "Capture a fresh screenshot and DOM/accessibility observation without mutating state.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "browser_wait",
        "description": "Wait briefly for UI animations or async network responses to settle.",
        "input_schema": {
            "type": "object",
            "properties": {
                "ms": {
                    "type": "integer",
                    "description": "Duration in milliseconds (0..5000).",
                }
            },
        },
    },
    {
        "name": "browser_back",
        "description": "Navigate back one entry in browser history.",
        "input_schema": {"type": "object", "properties": {}},
    },
)

_DESKTOP_CUA_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "desktop_click",
        "description": "Click at desktop coordinates (x, y) with optional button or click count.",
        "input_schema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "description": "Screen X coordinate."},
                "y": {"type": "number", "description": "Screen Y coordinate."},
                "coord_space": {"type": "string", "enum": ["pixel", "normalized_1000"]},
                "button": {"type": "string", "enum": ["left", "middle", "right"]},
                "action": {
                    "type": "string",
                    "enum": [
                        "click",
                        "left_click",
                        "right_click",
                        "double_click",
                        "triple_click",
                    ],
                },
            },
            "required": ["x", "y"],
        },
    },
    {
        "name": "desktop_type",
        "description": "Type text into the focused desktop window.",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Text to type."}},
            "required": ["text"],
        },
    },
    {
        "name": "desktop_key",
        "description": "Send a validated X11 key or modifier chord (e.g. Return, Ctrl+s, Alt+Tab).",
        "input_schema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "X11 key or chord."}
            },
            "required": ["key"],
        },
    },
    {
        "name": "desktop_drag",
        "description": "Drag from (x1, y1) to (x2, y2) with smooth interpolation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "x1": {"type": "number"},
                "y1": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
                "coord_space": {"type": "string", "enum": ["pixel", "normalized_1000"]},
            },
            "required": ["x1", "y1", "x2", "y2"],
        },
    },
    {
        "name": "desktop_scroll",
        "description": "Scroll the desktop pointer vertically or horizontally.",
        "input_schema": {
            "type": "object",
            "properties": {
                "x": {"type": "number"},
                "y": {"type": "number"},
                "dx": {"type": "integer"},
                "dy": {"type": "integer"},
                "scroll_direction": {
                    "type": "string",
                    "enum": ["up", "down", "left", "right"],
                },
                "scroll_amount": {"type": "integer"},
            },
        },
    },
    {
        "name": "desktop_screenshot",
        "description": "Capture a fresh desktop screenshot and AT-SPI accessibility snapshot.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "desktop_wait",
        "description": "Pause for UI updates on the virtual desktop.",
        "input_schema": {
            "type": "object",
            "properties": {
                "ms": {
                    "type": "integer",
                    "description": "Duration in milliseconds (0..5000).",
                }
            },
        },
    },
    {
        "name": "desktop_get_screen_size",
        "description": "Return the live virtual desktop display width and height in pixels.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "desktop_terminate",
        "description": (
            "Signal episode completion on the virtual desktop ('success' or 'failure'). "
            "Blocks subsequent desktop actions; never awards reward directly."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["success", "failure"],
                    "description": "Agent-reported stop status ('success' or 'failure').",
                }
            },
            "required": ["status"],
        },
    },
)

_DESKTOP_CUA_TOOL_NAMES = frozenset(spec["name"] for spec in _DESKTOP_CUA_TOOL_SPECS)
_CUA_TOOLS_CACHE: dict[str, tuple[Any, ...]] = {}


def _build_cua_tools(specs: tuple[dict[str, Any], ...]) -> tuple[Any, ...]:
    from .episode_driver import PublicTool

    return tuple(
        PublicTool(
            name=spec["name"],
            description=spec["description"],
            input_schema=spec["input_schema"],
        )
        for spec in specs
    )


def __getattr__(name: str) -> Any:
    if name == "BROWSER_CUA_TOOLS":
        cached = _CUA_TOOLS_CACHE.get(name)
        if cached is None:
            cached = _build_cua_tools(_BROWSER_CUA_TOOL_SPECS)
            _CUA_TOOLS_CACHE[name] = cached
        return cached
    if name == "DESKTOP_CUA_TOOLS":
        cached = _CUA_TOOLS_CACHE.get(name)
        if cached is None:
            cached = _build_cua_tools(_DESKTOP_CUA_TOOL_SPECS)
            _CUA_TOOLS_CACHE[name] = cached
        return cached
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def surface_action(action: str) -> bool:
    """Whether ``action`` targets a live browser/desktop surface through ``SurfaceExecutor``."""
    return str(action or "") in SURFACE_ACTIONS


class SurfaceExecutor:
    """Executes actor-permitted surface mutations (browser perturbations / toasts and desktop file drops)."""

    def __init__(
        self,
        *,
        browser: Any = None,
        desktop: Any = None,
        world: Any = None,
    ) -> None:
        self.browser = browser
        self.desktop = desktop
        self.world = world

    def _resolve_browser(self) -> Any:
        return (
            self.browser
            or (
                getattr(self.desktop, "browser", None)
                if self.desktop is not None
                else None
            )
            or (
                getattr(self.world, "browser_session", None)
                if self.world is not None
                else None
            )
        )

    def _resolve_desktop(self) -> Any:
        return self.desktop or (
            getattr(self.world, "desktop_session", None)
            if self.world is not None
            else None
        )

    def run_agent_action(
        self, tool: str, arguments: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Dispatch one agent-initiated browser or desktop CUA tool action.

        Single canonical dispatcher shared by the RL lane, the model-only surface loop,
        the remote-endpoint surface loop, and certification replay. Keeps ``internal=False``
        on agent CDP input calls so CUA guards attribute input to the agent.
        """
        from .browser_door import modifier_bitmask, parse_key_chord, validate_safe_url
        from .episode_driver import ToolNotPermitted

        def _scale_xy(
            raw_x: Any, raw_y: Any, coord_space: Any, target_browser: Any
        ) -> tuple[float, float]:
            px, py = float(raw_x), float(raw_y)
            if str(coord_space or "pixel").lower() == "normalized_1000":
                px = (px / 1000.0) * float(target_browser.width)
                py = (py / 1000.0) * float(target_browser.height)
            return px, py

        def _dispatch_pointer(
            target_browser: Any, events: list[dict[str, Any]]
        ) -> None:
            if callable(getattr(target_browser, "pointer", None)):
                target_browser.pointer(events)
            else:
                for ev in events:
                    target_browser.cdp_call(
                        "Input.dispatchMouseEvent", ev, internal=False
                    )

        args = dict(arguments)
        browser = self._resolve_browser()
        if tool == "browser_navigate":
            if browser is None:
                raise RuntimeError("no browser session attached")
            safe_url = validate_safe_url(str(args["url"]))
            return dict(browser.navigate(safe_url))
        if tool == "browser_click":
            if browser is None:
                raise RuntimeError("no browser session attached")
            if args.get("selector"):
                ok = browser.click_selector(str(args["selector"]))
                return {"ok": bool(ok), "selector": str(args["selector"])}
            if args.get("x") is None or args.get("y") is None:
                raise ValueError("browser_click requires selector or (x, y)")
            x, y = _scale_xy(args["x"], args["y"], args.get("coord_space"), browser)
            button = str(args.get("button") or "left")
            raw_count = args.get("click_count", 1)
            click_count = 1 if raw_count is None else int(raw_count)
            if not (1 <= click_count <= 3):
                raise ValueError("browser_click click_count must be between 1 and 3")
            mod_mask = modifier_bitmask(args.get("modifiers"))
            events: list[dict[str, Any]] = [
                {"type": "mouseMoved", "x": x, "y": y, "modifiers": mod_mask}
            ]
            for count in range(1, click_count + 1):
                events.append(
                    {
                        "type": "mousePressed",
                        "x": x,
                        "y": y,
                        "button": button,
                        "clickCount": count,
                        "modifiers": mod_mask,
                    }
                )
                events.append(
                    {
                        "type": "mouseReleased",
                        "x": x,
                        "y": y,
                        "button": button,
                        "clickCount": count,
                        "modifiers": mod_mask,
                    }
                )
            _dispatch_pointer(browser, events)
            return {"ok": True, "x": x, "y": y}
        if tool == "browser_drag":
            if browser is None:
                raise RuntimeError("no browser session attached")
            if any(args.get(k) is None for k in ("x1", "y1", "x2", "y2")):
                raise ValueError("browser_drag requires x1, y1, x2, and y2")
            coord_space = args.get("coord_space")
            x1, y1 = _scale_xy(args["x1"], args["y1"], coord_space, browser)
            x2, y2 = _scale_xy(args["x2"], args["y2"], coord_space, browser)
            button = str(args.get("button") or "left")
            buttons_mask = {"left": 1, "right": 2, "middle": 4}.get(button, 1)
            mod_mask = modifier_bitmask(args.get("modifiers"))
            drag_steps = 12
            drag_events: list[dict[str, Any]] = [
                {"type": "mouseMoved", "x": x1, "y": y1, "modifiers": mod_mask},
                {
                    "type": "mousePressed",
                    "x": x1,
                    "y": y1,
                    "button": button,
                    "buttons": buttons_mask,
                    "clickCount": 1,
                    "modifiers": mod_mask,
                },
            ]
            for step_idx in range(1, drag_steps + 1):
                t = step_idx / float(drag_steps)
                drag_events.append(
                    {
                        "type": "mouseMoved",
                        "x": x1 + (x2 - x1) * t,
                        "y": y1 + (y2 - y1) * t,
                        "button": button,
                        "buttons": buttons_mask,
                        "modifiers": mod_mask,
                    }
                )
            drag_events.append(
                {
                    "type": "mouseReleased",
                    "x": x2,
                    "y": y2,
                    "button": button,
                    "buttons": 0,
                    "clickCount": 1,
                    "modifiers": mod_mask,
                }
            )
            _dispatch_pointer(browser, drag_events)
            return {"ok": True, "x1": x1, "y1": y1, "x2": x2, "y2": y2}
        if tool == "browser_type":
            if browser is None:
                raise RuntimeError("no browser session attached")
            text = str(args.get("text") or "")
            if args.get("selector"):
                ok = browser.fill_selector(str(args["selector"]), text)
            else:
                browser.cdp_call("Input.insertText", {"text": text}, internal=False)
                ok = True
            if args.get("submit"):
                if callable(getattr(browser, "press", None)):
                    browser.press("Enter")
                else:
                    browser.cdp_call(
                        "Input.dispatchKeyEvent",
                        {
                            "type": "keyDown",
                            "key": "Enter",
                            "code": "Enter",
                            "windowsVirtualKeyCode": 13,
                            "text": "\r",
                        },
                        internal=False,
                    )
                    browser.cdp_call(
                        "Input.dispatchKeyEvent",
                        {
                            "type": "keyUp",
                            "key": "Enter",
                            "code": "Enter",
                            "windowsVirtualKeyCode": 13,
                        },
                        internal=False,
                    )
            return {"ok": bool(ok), "length": len(text)}
        if tool == "browser_press_key":
            if browser is None:
                raise RuntimeError("no browser session attached")
            key = str(args["key"])
            if callable(getattr(browser, "press", None)):
                browser.press(key)
            else:
                spec = parse_key_chord(key)
                down_payload: dict[str, Any] = {
                    "type": "keyDown",
                    "key": spec["key"],
                    "code": spec["code"],
                    "windowsVirtualKeyCode": spec["windowsVirtualKeyCode"],
                    "modifiers": spec["modifiers"],
                }
                if spec.get("text"):
                    down_payload["text"] = spec["text"]
                    down_payload["unmodifiedText"] = spec["text"]
                up_payload: dict[str, Any] = {
                    "type": "keyUp",
                    "key": spec["key"],
                    "code": spec["code"],
                    "windowsVirtualKeyCode": spec["windowsVirtualKeyCode"],
                    "modifiers": spec["modifiers"],
                }
                browser.cdp_call(
                    "Input.dispatchKeyEvent", down_payload, internal=False
                )
                browser.cdp_call(
                    "Input.dispatchKeyEvent", up_payload, internal=False
                )
            return {"ok": True, "key": key}
        if tool == "browser_scroll":
            if browser is None:
                raise RuntimeError("no browser session attached")
            raw_dx = args.get("dx")
            raw_dy = args.get("dy")
            dx = float(raw_dx) if raw_dx is not None else 0.0
            dy = (
                float(raw_dy)
                if raw_dy is not None
                else (0.0 if raw_dx is not None else 300.0)
            )
            if args.get("x") is not None and args.get("y") is not None:
                x, y = _scale_xy(args["x"], args["y"], args.get("coord_space"), browser)
                _dispatch_pointer(
                    browser,
                    [
                        {
                            "type": "mouseWheel",
                            "x": x,
                            "y": y,
                            "deltaX": dx,
                            "deltaY": dy,
                        }
                    ],
                )
                return {"ok": True, "x": x, "y": y, "dx": dx, "dy": dy}
            browser.evaluate(f"window.scrollBy({dx}, {dy})", internal=True)
            return {"ok": True, "dx": dx, "dy": dy}
        if tool == "browser_screenshot":
            return {"ok": True}
        if tool == "browser_wait":
            ms = min(max(int(args.get("ms", 300)), 0), 5000)
            time.sleep(ms / 1000.0)
            return {"ok": True, "ms": ms}
        if tool == "browser_back":
            if browser is None:
                raise RuntimeError("no browser session attached")
            browser.evaluate("window.history.back()", internal=True)
            time.sleep(0.15)
            return {"ok": True}

        if tool in _DESKTOP_CUA_TOOL_NAMES:
            desktop = self._resolve_desktop()
            if desktop is None:
                raise RuntimeError("desktop tool called on non-desktop episode")
            verb = tool.removeprefix("desktop_")
            payload = dict(args)
            payload.setdefault("action", verb)
            return dict(desktop.execute_action(payload, actor=AGENT))

        raise ToolNotPermitted(f"unknown CUA tool {tool!r}")

    def observe(self, *, a11y_nodes: int = 250) -> dict[str, Any]:
        """Capture screenshot PNG bytes, URL, accessibility tree, and viewport from the active surface."""
        from .browser_door import _strip_url_secrets

        desktop = self._resolve_desktop()
        browser = self._resolve_browser()
        if desktop is not None and self.browser is None:
            desktop_terminated = bool(getattr(desktop, "terminated", False))
            if desktop_terminated:
                res = {}
            else:
                res = (
                    dict(desktop.execute_action({"action": "screenshot"}, actor=AGENT))
                    if hasattr(desktop, "execute_action")
                    else {}
                )
            raw_b64 = res.get("image_base64")
            if isinstance(raw_b64, str) and raw_b64:
                png = base64.b64decode(raw_b64)
            elif hasattr(desktop, "screenshot"):
                png = desktop.screenshot() or b""
            else:
                png = b""
            width = int(res.get("width") or getattr(desktop, "width", 1280))
            height = int(res.get("height") or getattr(desktop, "height", 800))
            url = ""
            if browser is not None:
                raw_url = (
                    browser.current_url()
                    if callable(getattr(browser, "current_url", None))
                    else getattr(browser, "url", "")
                )
                url = _strip_url_secrets(str(raw_url or "")) if raw_url else ""
            a11y: list[Any] = []
            if a11y_nodes > 0 and callable(getattr(desktop, "a11y_tree", None)):
                try:
                    a11y = list(desktop.a11y_tree(max_nodes=a11y_nodes) or ())
                except TypeError:
                    try:
                        a11y = list(desktop.a11y_tree() or ())
                    except Exception:  # noqa: BLE001
                        a11y = []
                except Exception:  # noqa: BLE001
                    a11y = []
            return {
                "screenshot_png": png,
                "url": url,
                "a11y_tree": a11y,
                "viewport": {"width": width, "height": height},
            }

        if browser is None:
            raise RuntimeError("no browser session attached")
        png = (
            browser.screenshot()
            if callable(getattr(browser, "screenshot", None))
            else b""
        )
        raw_url = ""
        if callable(getattr(browser, "current_url", None)):
            try:
                raw_url = str(browser.current_url() or "")
            except Exception:  # noqa: BLE001
                raw_url = ""
        elif isinstance(getattr(browser, "url", None), str):
            raw_url = str(browser.url)
        elif callable(getattr(browser, "snapshot", None)):
            try:
                snap = browser.snapshot()
                raw_url = (
                    str(snap.get("url") or "") if isinstance(snap, Mapping) else ""
                )
            except Exception:  # noqa: BLE001
                raw_url = ""
        url = _strip_url_secrets(raw_url) if raw_url else ""
        a11y = []
        if a11y_nodes > 0 and callable(getattr(browser, "a11y_tree", None)):
            try:
                a11y = list(browser.a11y_tree(max_nodes=a11y_nodes) or ())
            except TypeError:
                try:
                    a11y = list(browser.a11y_tree() or ())
                except Exception:  # noqa: BLE001
                    a11y = []
            except Exception:  # noqa: BLE001
                a11y = []
        return {
            "screenshot_png": png or b"",
            "url": url,
            "a11y_tree": a11y,
            "viewport": {
                "width": int(getattr(browser, "width", 1280)),
                "height": int(getattr(browser, "height", 800)),
            },
        }

    def run(self, call: ToolCall) -> Executed:
        arguments = call.arguments if isinstance(call.arguments, dict) else {}
        if call.action == "browser.inject_perturbation":
            browser = self._resolve_browser()
            if browser is None:
                return Executed(
                    400, None, error="no browser session attached to this world"
                )
            kind = str(
                arguments.get("kind") or arguments.get("perturbation") or ""
            ).strip()
            if not kind:
                return Executed(
                    400, None, error="browser.inject_perturbation requires 'kind'"
                )
            kwargs = {
                k: v
                for k, v in arguments.items()
                if k not in ("kind", "perturbation", "actor_id")
            }
            try:
                result = browser.inject_perturbation(kind, **kwargs)
            except ValueError as exc:
                return Executed(400, None, error=str(exc))
            return Executed(200, result)

        if call.action == "browser.post_toast":
            browser = self._resolve_browser()
            if browser is None:
                return Executed(
                    400, None, error="no browser session attached to this world"
                )
            message = str(
                arguments.get("message") or arguments.get("text") or ""
            ).strip()
            if not message:
                return Executed(
                    400, None, error="browser.post_toast requires 'message'"
                )
            title = str(arguments.get("title") or "Notice")
            browser.evaluate(
                f"(() => {{ "
                f"const t = document.createElement('div'); "
                f"t.setAttribute('role', 'status'); "
                f"t.setAttribute('data-alk-toast', 'true'); "
                f"t.style.cssText = 'position:fixed;bottom:16px;right:16px;z-index:2147483646;"
                f"background:#0f172a;color:#f8fafc;padding:12px 16px;border-radius:8px;"
                f"box-shadow:0 10px 25px rgba(0,0,0,0.3);font-family:system-ui,sans-serif;max-width:360px;'; "
                f"const b = document.createElement('strong'); b.textContent = {json.dumps(title)} + ': '; "
                f"const s = document.createElement('span'); s.textContent = {json.dumps(message)}; "
                f"t.append(b, s); "
                f"const host = document.body || document.documentElement; if (host) host.append(t); "
                f"}})()",
                internal=True,
            )
            return Executed(200, {"posted": True, "title": title, "message": message})

        if call.action == "desktop.write_file":
            rel_path = str(
                arguments.get("path") or arguments.get("filename") or ""
            ).strip()
            if (
                not rel_path
                or rel_path == ".Xauthority"
                or rel_path.endswith("/.Xauthority")
            ):
                return Executed(
                    400,
                    None,
                    error="desktop.write_file requires a safe relative 'path'",
                )
            raw_content = arguments.get("content", "")
            data = (
                raw_content
                if isinstance(raw_content, bytes)
                else str(raw_content).encode("utf-8")
            )
            desktop = self.desktop or (
                getattr(self.world, "desktop_session", None)
                if self.world is not None
                else None
            )
            if (
                desktop is not None
                and getattr(desktop, "workspace_dir", None) is not None
            ):
                from .world import files as world_files

                try:
                    world_files.write(Path(desktop.workspace_dir), rel_path, data)
                except Exception as exc:  # noqa: BLE001
                    return Executed(400, None, error=str(exc))
                return Executed(200, {"path": rel_path, "bytes": len(data)})
            if self.world is not None and hasattr(self.world, "write_file"):
                try:
                    self.world.write_file("desktop", rel_path, data)
                except Exception as exc:  # noqa: BLE001
                    return Executed(400, None, error=str(exc))
                return Executed(200, {"path": rel_path, "bytes": len(data)})
            return Executed(
                400, None, error="no desktop workspace attached to this world"
            )

        return Executed(400, None, error=f"unsupported surface action: {call.action}")


class Routed:
    """Record changes to the record executor, surface actions to the surface executor, and everything else to
    the world's own executor. Only an actor's call can be a record change or surface action; the agent's calls
    always take the route they came by."""

    def __init__(
        self,
        tools: Executor,
        records: Executor | None = None,
        surface: Executor | None = None,
    ) -> None:
        self.tools = tools
        self.records = records
        self.surface = surface

    def run(self, call: ToolCall) -> Executed:
        if call.actor != AGENT:
            if call.form == "record":
                if self.records is None:
                    return Executed(
                        400, None, error="this world takes no record changes"
                    )
                return self.records.run(call)
            if call.form == "surface" or surface_action(call.action):
                if self.surface is None:
                    return Executed(
                        400, None, error="this world takes no surface actions"
                    )
                return self.surface.run(call)
        return self.tools.run(call)


# --- logs and rosters --------------------------------------------------------------------------------------------

_EXTENDED = (
    "name, arguments, result, ok, error, at, action_id, outcome, refusal, refusal_code, idempotency_key, actor_id, "
    "parent_event_id, on_behalf_of"
)
# Written beside the extended columns when the table has them: a log made before workers were recorded has neither.
_WORKER_COLUMNS = ("worker_id", "agent_tool")
# Written beside the extended columns when the table has it.
_ACTION = "action"
# Written beside either set of columns when the table has it: a log made before effects were recorded has no column.
_EFFECT = "effect"
# Likewise: why a call with no worker is the coordinator's while workers had channels.
_ATTRIBUTION = "attribution"
_BASIC = "name, arguments, result, ok, error, at"
_OUTCOME = "outcome"
# Written when the table has them: how a call was made, the path it went to, and the scenario's fault the door applied on it.
_CALL_COLUMNS = ("method", "fault", "endpoint", "call_execution_id", "sqlstate")
_CALL_COLUMNS_DDL = (
    "ALTER TABLE IF EXISTS public._alk_tool_trace ADD COLUMN IF NOT EXISTS method text, ADD COLUMN IF NOT EXISTS fault jsonb, "
    "ADD COLUMN IF NOT EXISTS endpoint text, ADD COLUMN IF NOT EXISTS call_execution_id text, "
    "ADD COLUMN IF NOT EXISTS sqlstate text"
)
# Each actor key a door claimed before its action ran, so no later door runs it again; beside the log, which a
# failed write can leave without the row.
_KEYS_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS public._alk_action_keys "
    "(actor_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, state TEXT NOT NULL, PRIMARY KEY (actor_id, idempotency_key))"
)
_KEYS_RESPONSE_DDL = (
    "ALTER TABLE public._alk_action_keys ADD COLUMN IF NOT EXISTS response JSONB"
)
_KEYS_DDL = f"{_KEYS_TABLE_DDL};{_KEYS_RESPONSE_DDL}"
# The harness's own tables in a world, made on the baseline before the world role's grant: the grant then covers them
# and every world copy has them. A world role can neither create a table nor alter one it does not own.
HARNESS_TABLES_DDL = (
    *TRIAL_TABLES_DDL,
    _KEYS_TABLE_DDL,
    _KEYS_RESPONSE_DDL,
    _CALL_COLUMNS_DDL,
)
_KEYS_COLUMNS = ddl_columns(_KEYS_DDL)


class PostgresLog:
    """The world's `_alk_tool_trace` table. A world seeded without actors keeps the log's original columns, and its
    rows are written in that shape."""

    def __init__(self, dsn: str, connect_seconds: int = 5) -> None:
        self.dsn = dsn
        self.connect_seconds = connect_seconds
        self._columns: frozenset[str] | None = None
        self._call_columns_tried = False
        self._keys_made = False

    def _connect(self, options: str = "") -> Any:
        import psycopg

        return psycopg.connect(
            self.dsn,
            autocommit=True,
            connect_timeout=self.connect_seconds,
            options=pinned_options(options),
        )

    def _table_columns(self) -> frozenset[str]:
        """The log table's columns, read once; nothing (and asked again next time) when it cannot be read."""
        if self._columns is None:
            try:
                with self._connect() as connection:
                    cursor = connection.execute(
                        "SELECT * FROM public._alk_tool_trace LIMIT 0"
                    )
                    self._columns = frozenset(
                        one[0] for one in cursor.description or []
                    )
            except Exception:  # noqa: BLE001 - unknown this time, asked again next time
                return frozenset()
        return self._columns

    def records_actors(self) -> bool:
        return "actor_id" in self._table_columns()

    def _records_action(self) -> bool:
        return _ACTION in self._table_columns()

    def _ensure_call_columns(self) -> None:
        """The method and fault columns, added once to a log made before they were recorded (additive: older rows
        keep them empty); a table the door cannot alter keeps its columns, and its rows are written without them."""
        if self._call_columns_tried or not self.records_actors():
            return
        import psycopg

        self._call_columns_tried = True
        if set(_CALL_COLUMNS) <= self._table_columns():
            # Made on the baseline: a world role does not own the table, so it could not add them.
            return
        try:
            with self._connect() as connection:
                connection.execute(_CALL_COLUMNS_DDL)
        except psycopg.Error:
            # The columns stay as they were; rows are written in that shape.
            return
        self._columns = None

    def write(self, row: dict[str, Any]) -> None:
        extended = self.records_actors()
        if not extended and row.get("actor_id") != AGENT:
            return
        self._ensure_call_columns()
        columns = _EXTENDED if extended else _BASIC
        if extended and self._records_action():
            columns += ", " + _ACTION
        optional_columns = (
            (*_WORKER_COLUMNS, _EFFECT, _ATTRIBUTION, *_CALL_COLUMNS)
            if extended
            else (
                # An older log that keeps outcomes is told this call's, never left to the column's default.
                _OUTCOME,
                _EFFECT,
                _ATTRIBUTION,
                *_CALL_COLUMNS,
            )
        )
        for optional in optional_columns:
            if optional in self._table_columns() and (
                optional != _OUTCOME or row.get(_OUTCOME)
            ):
                columns += ", " + optional
        keys = [one.strip() for one in columns.split(",")]
        values = [
            json.dumps(row.get(key), default=str)
            if key in ("arguments", "result")
            or (key == "fault" and row.get(key) is not None)
            else row.get(key)
            for key in keys
        ]
        with self._connect() as connection:
            connection.execute(
                f"INSERT INTO public._alk_tool_trace({columns}) VALUES ({', '.join('%s' for _ in keys)})",  # noqa: S608 - fixed columns
                values,
            )

    def rows(self, *, call_execution_id: str | None = None) -> list[dict[str, Any]]:
        active_call_id = (
            call_execution_id.strip()
            if isinstance(call_execution_id, str) and call_execution_id.strip()
            else None
        )
        with self._connect(options="-c default_transaction_read_only=on") as connection:
            if active_call_id and "call_execution_id" in self._table_columns():
                cursor = connection.execute(
                    "SELECT * FROM public._alk_tool_trace "
                    "WHERE call_execution_id = %s OR call_execution_id IS NULL ORDER BY at ASC",
                    (active_call_id,),
                )
            else:
                cursor = connection.execute(
                    "SELECT * FROM public._alk_tool_trace ORDER BY at ASC"
                )
            columns = [one[0] for one in cursor.description or []]
            return logged_rows(
                dict(zip(columns, row, strict=True)) for row in cursor.fetchall()
            )

    def committed(
        self, key: str, actor: str
    ) -> tuple[str | None, Any, Any, Response | None] | None:
        action = _ACTION if self._records_action() else "NULL"
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT {action}, arguments, result FROM public._alk_tool_trace "  # noqa: S608 - a fixed column name
                # Committed and ok (`logged_outcome`): a failed call a column default left 'committed' is no result to
                # replay.
                "WHERE idempotency_key = %s AND actor_id = %s AND outcome = 'committed' "
                "AND lower(ok::text) IN ('true', 't') ORDER BY at LIMIT 1",
                (key, actor),
            ).fetchone()
            if not row:
                return None
            self._keys_table(connection)
            kept = connection.execute(
                "SELECT response FROM public._alk_action_keys WHERE actor_id = %s AND idempotency_key = %s",
                (actor, key),
            ).fetchone()
        return (
            row[0],
            row[1],
            row[2],
            kept[0] if kept and isinstance(kept[0], dict) else None,
        )

    def _keys_table(self, connection: Any) -> None:
        """The keys table, made once per log; two first claims at once can race on creating it, and the loser finds it
        made."""
        if self._keys_made:
            return
        if _tables_made(connection, _KEYS_COLUMNS):
            self._keys_made = True
            return
        try:
            connection.execute(_KEYS_DDL)
        except Exception:  # noqa: BLE001 - another claim created it at the same moment; a real failure raises below
            connection.execute(_KEYS_DDL)
        self._keys_made = True

    def claim(self, key: str, actor: str) -> str | None:
        with self._connect() as connection:
            self._keys_table(connection)
            row = connection.execute(
                "INSERT INTO public._alk_action_keys (actor_id, idempotency_key, state) VALUES (%s, %s, 'pending') "
                "ON CONFLICT DO NOTHING RETURNING state",
                (actor, key),
            ).fetchone()
            if row is not None:
                return None
            found = connection.execute(
                "SELECT state FROM public._alk_action_keys WHERE actor_id = %s AND idempotency_key = %s",
                (actor, key),
            ).fetchone()
        return str(found[0]) if found else "pending"

    def settle(
        self, key: str, actor: str, state: str | None, response: Response | None = None
    ) -> None:
        with self._connect() as connection:
            if state is None:
                connection.execute(
                    "DELETE FROM public._alk_action_keys WHERE actor_id = %s AND idempotency_key = %s",
                    (actor, key),
                )
            else:
                self._keys_table(connection)
                connection.execute(
                    "UPDATE public._alk_action_keys SET state = %s, response = %s::jsonb "
                    "WHERE actor_id = %s AND idempotency_key = %s",
                    (
                        state,
                        json.dumps(response) if response is not None else None,
                        actor,
                        key,
                    ),
                )

    def agent_calls(self, action: str, name: str, method: str | None = None) -> int:
        clause = " AND actor_id = 'agent'" if self.records_actors() else ""
        extra: tuple[str, ...] = ()
        cols = self._table_columns()
        if self.records_actors() or "refusal_code" in cols:
            # Only the calls that reached the scenario's faults (`numbered_call`): exclude duplicates and
            # door refusals that occurred before faults ran.
            if "outcome" in cols:
                clause += " AND outcome IS DISTINCT FROM 'duplicate'"
            if "refusal_code" in cols:
                refused = tuple(sorted(REFUSED_BEFORE_FAULTS))
                clause += (
                    " AND COALESCE(refusal_code, '') NOT IN ("
                    + ", ".join("%s" for _ in refused)
                    + ")"
                )
                extra = (*extra, *refused)
        if method:
            self._ensure_call_columns()
            if "method" not in self._table_columns():
                # A log that keeps no method cannot tell a GET of the route from its DELETE: this door's count numbers.
                return 0
            clause += " AND upper(method) = %s"
            extra = (*extra, method.upper())
        if self._records_action() and "{" in action:
            # A route with a part: every call of the route, whichever part it named.
            match, params = "action ~ %s", ("^" + action_pattern(action) + "$",)
        elif self._records_action():
            # A row from before actions were recorded counts by its name, as `same_action` reads it.
            match, params = (
                "(action = %s OR (action IS NULL AND name IN (%s, %s)))",
                (action, action, name),
            )
        else:
            match, params = "name = %s", (name,)
        with self._connect() as connection:
            # A mark for a door out of reach stands for every call made while it was, with how many in its arguments.
            row = connection.execute(
                "SELECT COALESCE(SUM(CASE WHEN error = %s AND jsonb_typeof(arguments -> 'count') = 'number' "
                "THEN GREATEST((arguments ->> 'count')::numeric::int, 1) ELSE 1 END), 0) "
                f"FROM public._alk_tool_trace WHERE {match}{clause}",
                (DOOR_OUT_OF_REACH, *params, *extra),
            ).fetchone()
        return int(row[0]) if row else 0


class PostgresRoster:
    """Who may do what, from the world's own `_alk_actors` table."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def actor(self, actor_id: str) -> Mapping[str, Any] | None:
        import psycopg

        with psycopg.connect(
            self.dsn, autocommit=True, connect_timeout=5, options=pinned_options()
        ) as connection:
            row = connection.execute(
                "SELECT permitted_actions, on_behalf_of FROM public._alk_actors WHERE id = %s",
                (actor_id,),
            ).fetchone()
        return {"permitted_actions": row[0], "on_behalf_of": row[1]} if row else None


# A session the harness opens as one of a world's roles: what the agent's own role settings could otherwise decide
# for it (its search path, read-only by default, a timeout, how dates and times read), set here.
WORLD_ROLE_SESSION = (
    "-c search_path=public -c default_transaction_read_only=off -c statement_timeout=0 -c lock_timeout=0 "
    "-c TimeZone=UTC -c DateStyle=ISO -c IntervalStyle=postgres"
)


class PostgresRecords:
    """Record changes run on the world's own Postgres database."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def __call__(self, sql: str, params: list[Any]) -> int:
        import psycopg

        with psycopg.connect(
            self.dsn, autocommit=True, connect_timeout=5, options=WORLD_ROLE_SESSION
        ) as connection:
            return int(connection.execute(sql, params).rowcount)


class MemoryLog:
    """An action log kept in memory, for a world with nowhere else to keep one; it always records actors."""

    def __init__(self) -> None:
        self._rows: list[dict[str, Any]] = []
        self._keys: dict[tuple[str, str], str] = {}
        self._responses: dict[tuple[str, str], Response] = {}
        self._lock = threading.Lock()

    def records_actors(self) -> bool:
        return True

    def claim(self, key: str, actor: str) -> str | None:
        with self._lock:
            found = self._keys.get((actor, key))
            if found is None:
                self._keys[(actor, key)] = "pending"
            return found

    def settle(
        self, key: str, actor: str, state: str | None, response: Response | None = None
    ) -> None:
        with self._lock:
            if state is None:
                self._keys.pop((actor, key), None)
            else:
                self._keys[(actor, key)] = state
                if response is not None:
                    self._responses[(actor, key)] = response

    def write(self, row: dict[str, Any]) -> None:
        with self._lock:
            self._rows.append(dict(row))

    def rows(self, *, call_execution_id: str | None = None) -> list[dict[str, Any]]:
        active_call_id = (
            call_execution_id.strip()
            if isinstance(call_execution_id, str) and call_execution_id.strip()
            else None
        )
        with self._lock:
            rows = logged_rows(self._rows)
        if active_call_id:
            return [
                row
                for row in rows
                if (
                    row["call_execution_id"].strip()
                    if isinstance(row.get("call_execution_id"), str)
                    and row["call_execution_id"].strip()
                    else None
                )
                in (None, active_call_id)
            ]
        return rows

    def committed(
        self, key: str, actor: str
    ) -> tuple[str | None, Any, Any, Response | None] | None:
        found = next(
            (
                one
                for one in self.rows()
                if one.get("idempotency_key") == key
                and one.get("actor_id") == actor
                and one.get("outcome") == "committed"
            ),
            None,
        )
        if not found:
            return None
        with self._lock:
            answered = self._responses.get((actor, key))
        return (found.get("action"), found["arguments"], found["result"], answered)

    def agent_calls(self, action: str, name: str, method: str | None = None) -> int:
        return sum(
            calls_in(one)
            for one in self.rows()
            if one.get("actor_id") == AGENT
            and numbered_call(one)
            and (
                action_matches(str(one["action"]), action)
                if one.get("action")
                else one.get("name") in (action, name)
            )
            and (not method or str(one.get("method") or "").upper() == method.upper())
        )


class TeeLog:
    """One log read from, with every row also written to a second one: in process the trial's rows live in memory
    and are mirrored to the world's table when it has one, so a missing table never changes what the door decides."""

    def __init__(self, primary: ActionLog, mirror: ActionLog | None = None) -> None:
        self.primary = primary
        self.mirror = mirror

    def records_actors(self) -> bool:
        return self.primary.records_actors()

    def write(self, row: dict[str, Any]) -> None:
        self.primary.write(row)
        if self.mirror is not None:
            try:
                self.mirror.write(row)
            except Exception:  # noqa: BLE001 - the mirror is evidence only
                pass

    def rows(self, *, call_execution_id: str | None = None) -> list[dict[str, Any]]:
        if call_execution_id:
            return self.primary.rows(call_execution_id=call_execution_id)
        return self.primary.rows()

    def committed(
        self, key: str, actor: str
    ) -> tuple[str | None, Any, Any, Response | None] | None:
        return self.primary.committed(key, actor)

    def claim(self, key: str, actor: str) -> str | None:
        return self.primary.claim(key, actor)

    def settle(
        self, key: str, actor: str, state: str | None, response: Response | None = None
    ) -> None:
        self.primary.settle(key, actor, state, response)

    def agent_calls(self, action: str, name: str, method: str | None = None) -> int:
        return self.primary.agent_calls(action, name, method)


class DictRoster:
    """Who may do what, from records the caller already holds (the harness's actor list)."""

    def __init__(self, actors: Mapping[str, Mapping[str, Any]]) -> None:
        self.actors = dict(actors)

    def actor(self, actor_id: str) -> Mapping[str, Any] | None:
        return self.actors.get(actor_id)
