"""The runtime a generated world runs on.

A generated world is a database plus one handler per tool. The handler decides what a call does;
this decides what a handler is allowed to be, what happens when one fails, and what the world
looks like afterwards. Keeping that here means a generated file stays small enough to read and
correct, and the parts that must be exact are not regenerated every time.

The contract with the rest of the platform is ``EnvironmentAdapter``: ``reset`` publishes the
tools and the starting state, ``handle_tool_call`` executes one call, and the state afterwards is
what the checks grade. A world is therefore drivable by any loop that already drives an
environment, which is the whole reason we generate against this interface rather than inventing
one.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Collection, Mapping, Sequence

from ..environment import EnvironmentAdapter, EnvironmentSnapshot, ToolExecutionResult
# Defined beside the handler child, which runs them in the agent's own interpreter with nothing of ALK installed.
from .handler_child import agent_instance, call_agent_tool, settled  # noqa: F401  # the sealed handlers import them from here
from .handler_host import HandlerHostError, proving

if TYPE_CHECKING:
    from ..handler_child import HandlerSession

# The stable refusal categories an agent can act on: a blocked policy is not an outage, and a
# timeout with an unknown outcome is not a failure to retry blindly.
ERROR_CATEGORIES = frozenset(
    {
        "invalid_input",
        "not_found",
        "permission_denied",
        "conflict",
        "policy_blocked",
        "rate_limited",
        "unavailable",
        "timeout_unknown_outcome",
    }
)


class ToolError(Exception):
    """A tool refusing for a real reason the agent should see and recover from.

    Distinct from a crash. A refusal is the world working: the id does not exist, the item is
    unavailable, the argument is outside what the tool accepts. A crash is our bug, and the two
    must never look the same to a caller deciding whether the agent behaved correctly.

    `category`, one of `ERROR_CATEGORIES`, leads the message the agent reads
    (``permission_denied: ...``), so an agent and a check can tell the kinds of refusal apart.
    """

    def __init__(self, message: str, category: str | None = None) -> None:
        if category is not None and category not in ERROR_CATEGORIES:
            raise ValueError(
                f"unknown error category {category!r}; use one of {sorted(ERROR_CATEGORIES)}"
            )
        self.category = category
        super().__init__(f"{category}: {message}" if category else message)


@dataclass
class Db:
    """The handle a handler gets. Deliberately small: query, execute, one.

    Handlers get a database, not a filesystem and not a network. Anything a handler can reach is
    something a generated world could depend on, and a world that depends on the outside is not
    reproducible.
    """

    # Whatever this agent's records live in. A handler's statements are written in that store's
    # own language, so this passes them through rather than interpreting them.
    store: Any
    # The agent's own state object, where its tools keep what they act on in memory rather than
    # in a database. Their code is the thing that shapes it, so the world holds it and does not
    # interpret it: freezing it is a serialisation, and restoring it is the reverse.
    state: Any = None
    # What a framework keeps for one session (ADK's ``tool_context.state``), held by the world for its own life,
    # which is one episode. Not written to the store, so no check grades it.
    session: dict[str, Any] = field(default_factory=dict)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return self.store.query(sql, params)

    def one(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        return self.store.execute(sql, params)

    # -- reading without a query language ---------------------------------------------
    #
    # Not every agent has a database. One whose state lives in services and files gets a world
    # whose collections the harness invented, and there is no dialect to write a SELECT in. A
    # handler that could only issue SQL would be unable to read the world it was given at all.

    def collections(self) -> list[str]:
        """Every collection this world holds, by name."""
        return list(self.store.collections())

    def records(self, collection: str) -> list[dict[str, Any]]:
        """Every record in one collection. The store-agnostic way to read."""
        return list(self.store.records(collection))

    def find(self, collection: str, **fields: Any) -> list[dict[str, Any]]:
        """The records in a collection whose fields all match what was asked for."""
        return [
            record
            for record in self.records(collection)
            if all(record.get(field) == value for field, value in fields.items())
        ]

    def add(self, collection: str, record: Mapping[str, Any]) -> int | dict[str, Any]:
        return self.store.add(collection, record)


def _is_refusal(raised: BaseException, refusal_signature: str = "") -> bool:
    """Whether an exception is the world saying no, rather than the world falling over.

    Matched by name as well as by identity. A generated handler often declares its own
    ``ToolError`` rather than using the one already in scope, which is defensive and sensible
    from where it sits, and would otherwise turn every deliberate refusal into a reported crash.
    Relying on an invisible convention being followed is not a way to decide something this
    load-bearing.
    """
    if isinstance(raised, ToolError):
        return True
    if isinstance(raised, HandlerHostError):
        # The process that runs the handlers failed, not the handler: whatever the signature names, no refusal.
        return False
    classes = [base.__name__ for base in type(raised).__mro__]
    if "AuthoredExit" in classes:
        return False
    if "ToolError" in classes:
        return True
    # Submitted tools commonly use their own semantic exception type (for example
    # ``LookupError`` for a missing account) rather than importing the harness's ToolError.
    # Treat it as a refusal only when source understanding explicitly recorded that exception
    # in the contract. Broadly classifying LookupError/ValueError would hide handler defects;
    # grounding this in the refusal signature preserves the refusal-versus-crash boundary.
    described = refusal_signature or ""
    semantic_classes = [
        name
        for name in classes
        if name not in {"BaseException", "Exception"} and name.endswith("Error")
    ]
    return any(
        re.search(rf"\b{re.escape(name)}\b", described) is not None
        for name in semantic_classes
    )


def _import_roots(source_root: str) -> list[str]:
    """Where the agent's code can be imported from: where it sits, and its package root."""
    if not source_root:
        return []
    roots = [source_root]
    here = Path(source_root)
    # Bounded by the filesystem root: `parents` stops there, so a source outside any package
    # simply never enters the loop.
    while (here / "__init__.py").exists() and here.parent != here:
        here = here.parent
        if str(here) not in roots:
            roots.append(str(here))
    return roots


def import_paths(source_root: str, subfolder: str = "") -> list[str]:
    """The directories the agent's code is imported from, in the order they stand at the front of `sys.path`
    (`GeneratedWorld.reach`): the agent's folder's roots first, when it has one, then the source's. A handler child
    gets the same list, so the agent's code resolves the same in either process."""
    roots = _import_roots(source_root)
    if source_root and subfolder:
        # Each goes in at the front in turn, so the folder itself, added last, ends up first.
        roots += reversed(_import_roots(str(Path(source_root) / subfolder)))
    order: list[str] = []
    for path in roots:
        if path not in order:
            order.insert(0, path)
    return order


# A `refusal_code`: the service would not accept the request's shape (HTTP 422), so the action itself never ran.
REQUEST_NOT_ACCEPTED = "request_not_accepted"
# The tool ran and said no (a rule, a record not found), as the world door records a refusal.
WORLD_RULE = "world_rule"


def refusal_code_for(status: int) -> str:
    """Why an HTTP answer refused a call: a 422 is the request the tool would not accept, any other 4xx the tool's
    own answer (`WORLD_RULE`, a not-found among them), and anything else no refusal of the tool's."""
    if status == 422:
        return REQUEST_NOT_ACCEPTED
    return WORLD_RULE if 400 <= status < 500 else ""


@dataclass
class Call:
    """One tool call and what the world did with it."""

    name: str
    arguments: dict[str, Any]
    result: Any = None
    # None on ok, error, refused and refusal_code: a step recorded without running (`prove.not_run`), which neither
    # went through nor was turned down.
    ok: bool | None = True
    error: str | None = ""
    refused: bool | None = False
    # When it happened, seconds since the epoch. What lets a recording and a list of calls be
    # read as one thing: without it the UI can show what the agent did but not when, and "when"
    # is the whole question for a spoken run.
    at: float = 0.0
    worker_id: str = ""
    worker_label: str = ""
    task_id: str = ""
    task_label: str = ""
    # Why a refused call was refused: "world_rule" when the tool ran and said no, otherwise what stopped it first.
    refusal_code: str | None = ""
    # The worker this call handed work to, when the call is a hand-off, and when that worker returned.
    delegated_to: str = ""
    ended_at: float = 0.0
    # The runtime's own ids for the event (`event_id`, `parent_event_id`, `started_event_id`) and the call (`call_id`,
    # `tool_call_id`), as it reported them.
    runtime_ids: dict[str, str] = field(default_factory=dict)
    # A worker's run the runtime reported in place of a tool call: kept in the trace, never graded.
    handoff: bool = False
    # The hand-off this call ran in, by its event id, as the runtime's own record links them: "observed" when it
    # did, "unknown" when it gave no evidence. Never inferred from tool names or event order.
    parent_span_id: str = ""
    relationship: str = ""
    # A control pass the framework recorded as one: the agent it names takes over, and nothing returns.
    transferred: bool = False
    # Part of the arguments or the result was left out to keep the record bounded.
    input_omitted: bool = False
    output_omitted: bool = False
    # The HTTP path a call through the tool proxy went to; empty for any other source.
    endpoint: str = ""
    # The channel the world saw the call come in on, from its door row: "" for the shared address, a worker's id for
    # that worker's own channel, None when there was no door row or the row is from before channels. Never lent.
    channel: str | None = None
    # The world committed it, but the answer never reached the agent.
    answer_lost: bool = False
    # Which source's record this is ("world", "span", "tracer" or "agent"; see tool_evidence.py), and the other
    # sources that saw the same call. These name where the record came from and are not part of the call, so two
    # records that differ only here are equal.
    source: str = field(default="", compare=False)
    seen_by: list[str] = field(default_factory=list, compare=False)
    # A tool-trace file line's own mark: the framework hook or observer that wrote it, empty when the kit's tracer or
    # the agent wrote it.
    trace_mark: str = field(default="", compare=False)
    call_execution_id: str = field(default="", compare=False)
    # The tool tracer bounded this record. Its cut values are not complete evidence.
    truncated: bool = False
    # Driver PostgreSQL SQLSTATE recorded on the world log row when a DB query raised.
    sqlstate: str = ""
    db_error: bool = False

    def __post_init__(self) -> None:
        if self.db_error:
            self.ok = False
            if not (isinstance(self.error, str) and self.error.strip()):
                from ..diagnostic_adapters.postgres import db_error_reason

                self.error = db_error_reason(self.result, self.sqlstate)


def tool_call_attribution(record: Mapping[str, Any]) -> dict[str, Any]:
    def text(key: str) -> str:
        value = record.get(key)
        return value if isinstance(value, str) else ""

    return {
        "worker_id": text("agent_key") or text("agent_id"),
        "worker_label": text("agent_role"),
        "task_id": text("task_id"),
        "task_label": text("task_name"),
        "delegated_to": text("delegated_to"),
        "parent_span_id": text("parent_span_id"),
        "relationship": "observed" if text("relationship") == "observed" else "",
        **{
            key: record.get(field) is True
            for key, field in (
                ("truncated", "truncated"),
                ("transferred", "transfer"),
                ("input_omitted", "input_omitted"),
                ("output_omitted", "output_omitted"),
            )
        },
    }


_RUNTIME_ID_FIELDS = ("event_id", "parent_event_id", "started_event_id", "call_id", "tool_call_id")


def runtime_ids(record: dict[str, Any]) -> dict[str, str]:
    """The ids a runtime's own event carries on a traced call, kept as it wrote them."""
    return {key: str(record[key]) for key in _RUNTIME_ID_FIELDS if record.get(key)}


def graded_calls(calls: Sequence[Call]) -> list[Call]:
    """The calls checks grade: no worker's run, and no job's hand-off repeating the call that launched it."""
    plain = {call.name for call in calls if not call.delegated_to}
    return [
        call
        for call in calls
        if not call.handoff
        and not (
            call.delegated_to
            and call.runtime_ids.get("parent_event_id")
            and call.name in plain
        )
    ]


def _worker_event(call: Call) -> dict[str, Any]:
    """Where a call sits among the app's agents, as the runtime recorded it, for a call any runtime attributed."""
    # The id the agent gave its own call says nothing of where the call sits among its agents
    # ("agent" is tool_evidence.AGENT, the agent's own account).
    ids_only_call_id = call.source == "agent" and set(call.runtime_ids) <= {"call_id"}
    if not (
        (call.runtime_ids and not ids_only_call_id)
        or call.worker_id
        or call.worker_label
        or call.delegated_to
        or call.relationship
    ):
        return {}
    kind = "tool_call"
    if call.transferred:
        kind = "transferred"
    elif call.delegated_to:
        kind = "delegated"
    observed = call.relationship == "observed"
    return {
        "span_id": call.runtime_ids.get("event_id", ""),
        "parent_span_id": call.parent_span_id if observed else "",
        "kind": kind,
        "agent": call.worker_id or call.worker_label,
        "relationship": "observed" if observed else "unknown",
    }


def worker_events(
    call: Call, workers: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """The call as normalised worker events, the shape documented in HOW-IT-WORKS.md (worker events): its tool call,
    hand-off or control pass, then a hand-off's return once its worker came back. `workers` maps the name a framework
    gives each declared worker to its id, so `worker_id` and `by` are the contract's ids wherever a name matches."""
    placed = _worker_event(call)
    kind = placed.get("kind", "tool_call")
    agent = call.worker_id or call.worker_label or None
    named = agent if kind == "tool_call" else call.delegated_to
    status = "refused" if call.refused else "ok" if call.ok else "error"
    event: dict[str, Any] = {
        "type": kind,
        "id": placed.get("span_id", ""),
        "worker_id": (workers or {}).get(named or "", named),
        "worker_name": named,
        "parent_id": placed.get("parent_span_id", ""),
        "relationship": placed.get("relationship", "unknown"),
        "tool": call.name,
        "at": call.at,
    }
    if kind == "tool_call":
        return [{**event, "ended_at": call.ended_at or None, "status": status}]
    event.update(by=(workers or {}).get(agent or "", agent), by_name=agent)
    if kind != "delegated" or not call.ended_at:
        return [event]
    return [event, {**event, "type": "returned", "at": call.ended_at, "status": status}]


def trace_row(
    call: Call,
    workers: Mapping[str, str] | None = None,
    *,
    call_execution_id: str | None = None,
) -> dict[str, Any]:
    """One call as the sealed tool trace keeps it, with who in the agent made it when the runtime said; `workers` as
    `worker_events` takes it."""
    active_call_id = (
        call_execution_id.strip()
        if isinstance(call_execution_id, str) and call_execution_id.strip()
        else (call.call_execution_id.strip() if isinstance(call.call_execution_id, str) else "")
    )
    return {
        "name": call.name,
        "arguments": call.arguments,
        "result": call.result,
        "ok": call.ok,
        "error": call.error,
        "refused": call.refused,
        "at": call.at,
        **({"call_execution_id": active_call_id} if active_call_id else {}),
        **{
            key: getattr(call, key)
            for key in (
                "worker_id",
                "worker_label",
                "task_id",
                "task_label",
                "delegated_to",
                "ended_at",
            )
            if getattr(call, key)
        },
        **({"runtime_ids": call.runtime_ids} if call.runtime_ids else {}),
        # Why the world refused it, as its action log coded it.
        **({"refusal_code": call.refusal_code} if call.refusal_code else {}),
        **{
            key: True
            for key in ("input_omitted", "output_omitted", "answer_lost", "truncated")
            if getattr(call, key)
        },
        **_worker_event(call),
        "worker_events": worker_events(call, workers),
        **({"source": call.source} if call.source else {}),
        **({"seen_by": list(call.seen_by)} if call.seen_by else {}),
        **({"trace_mark": call.trace_mark} if call.trace_mark else {}),
    }


def _records(held: Any, column: str) -> list[Mapping[str, Any]]:
    """The records of one table or collection, whether kept as a list of rows or as a mapping by key. A record kept
    under a key and lacking `column` is matched on that key."""
    if isinstance(held, Mapping):
        return [
            value if column in value else {**value, column: key}
            for key, value in held.items()
            if isinstance(value, Mapping)
        ]
    if isinstance(held, list):
        return [row for row in held if isinstance(row, Mapping)]
    return []


def _same(one: Any, other: Any) -> bool:
    """Equal as values, or as the text they are written as: an id held as 1045 is the "1045" a call sends. A boolean
    only ever equals a boolean, so True never matches a held 1."""
    if isinstance(one, bool) or isinstance(other, bool):
        return isinstance(one, bool) and isinstance(other, bool) and one is other
    return one == other or str(one) == str(other)


def as_gone_through(calls: Sequence[Call], tools: Collection[str]) -> list[Call]:
    """`calls` with each one of `tools` made without running (neither ok nor refused) read as gone through: what a
    check would say if those steps had succeeded, for telling a check that failed only on an unknown result from one
    that fails anyway."""
    return [
        replace(call, ok=True, refused=False, refusal_code="", error="")
        if call.ok is None and call.name in tools
        else call
        for call in calls
    ]


def as_refused(calls: Sequence[Call], tools: Collection[str]) -> list[Call]:
    """`calls` with each one of `tools` made without running read as refused by the tool (`WORLD_RULE`): what a check
    would say if those steps had been turned down, the other reading of an unknown result."""
    return [
        replace(call, ok=False, refused=True, refusal_code=WORLD_RULE, error="refused")
        if call.ok is None and call.name in tools
        else call
        for call in calls
    ]


def record_refusal(world: Any, name: str, arguments: Mapping[str, Any]) -> Call | None:
    """The refusal the contract records for `name` that this call's record meets (`ToolSpec.refusals`), answered as
    the tool's service answers it: refused with that HTTP status, before the tool changes anything. None when no
    recorded refusal applies, when the world runs the agent's own code natively (that code is the truth), or when
    the world cannot be read."""
    refusals = (getattr(world, "refusals", None) or {}).get(name) or ()
    if not refusals or getattr(world, "native_runtime", False):
        return None
    try:
        state = world.state()
    except Exception:  # noqa: BLE001 - an unreadable world answers by its handlers as before
        return None
    for refusal in refusals:
        sent = arguments.get(refusal.get("argument"))
        values = refusal.get("values") or []
        if sent is None:
            continue
        column = str(refusal.get("column") or "")
        for record in _records(state.get(refusal.get("table")), column):
            if not _same(record.get(column), sent):
                continue
            held = record.get(refusal.get("field"))
            if any(_same(held, value) for value in values):
                status = int(refusal.get("status") or 400)
                message = str(refusal.get("message") or "") or f"{name} refused with HTTP {status}"
                return Call(
                    name=name,
                    arguments=dict(arguments),
                    result={"detail": message},
                    ok=False,
                    refused=True,
                    refusal_code=refusal_code_for(status),
                    error=json.dumps({"detail": message}),
                )
    return None


class GeneratedWorld(EnvironmentAdapter):
    """A database-backed world whose tools are generated per agent.

    Subclasses declare ``name``, ``tools`` and ``handlers``. Everything about execution,
    refusal, and state reporting is here so that a generated subclass carries only the parts
    that are specific to one agent.
    """

    name = "generated"
    tools: list[dict[str, Any]] = []
    handlers: dict[str, str] = {}

    # Where the agent's own code lives, so a handler that binds to one of its tools can import
    # it. Empty when the world implements the tools itself.
    source_root: str = ""
    # The folder of that repository the agent lives in, kept so every process that reaches the
    # code puts the same folder first.
    source_subfolder: str = ""
    # The agent's own in-memory state, for tools that take it as an argument instead of
    # connecting to anything. Held opaquely: their code gives it shape.
    state_object: Any = None
    # How this agent says no in a returned value. A tool that answers "Error: no such order" is
    # refusing, and recording that as a success would hide the very behaviour worth testing.
    refusal_signature: str = ""
    # The contract's record refusals by tool (`ToolSpec.refusals`, as dicts), answered before a handler runs.
    refusals: dict[str, list[dict[str, Any]]] = {}
    # The reference steps a record refusal answered in this proof, never counted as assumed (`prove.run_steps`).
    answered_by_record: list[Any] = []
    # What the runner of a world's handlers raises when it, not the handler, failed: escapes `_call`, never classified.
    harness_faults: tuple[type[BaseException], ...] = ()

    def __init__(
        self, database: str | Path = ":memory:", *, store: Any = None, kind: str = ""
    ) -> None:
        from .stores import open_store

        # Generated subclasses declare these as class-level templates. Every world must own
        # its copies: binding and probing mutate them, and sharing the template lets one
        # agent's tools leak into a later agent authored by the same worker process.
        self.tools = copy.deepcopy(type(self).tools)
        self.handlers = dict(type(self).handlers)
        self.refusals = copy.deepcopy(type(self).refusals)
        self.answered_by_record = []
        self.state_object = copy.deepcopy(type(self).state_object)
        self.session: dict[str, Any] = {}
        self.source_root = type(self).source_root
        self.source_subfolder = ""
        self._source_child: HandlerSession | None = None
        self._mounted_source_key: Path | None = None
        self._mounted_source_root: Path | None = None
        self._mounted_source_scratch: Any = None
        self.database = str(database)
        # Where this agent's records live. Given rather than assumed, because the harness
        # writes statements in whatever the agent's own store speaks and they have to reach
        # it. A world with no store of its own gets one that says so.
        self.store = store or open_store(kind or "sqlite", database=self.database)
        # A world is usable as soon as it is constructed.  SQLite happens to open its
        # connection in __init__, which used to hide this missing lifecycle step; container
        # stores (Postgres, MySQL, …) do not have an address until start() is called.
        # Starting here also makes snapshot.restore() safe, since load_from() immediately
        # writes the frozen rows into the newly-created store.
        self.store.start()
        self.calls: list[Call] = []
        # Whether the handlers are the environment's own (a designed or released world) rather
        # than bound to an agent's code: those run in the isolated child, in a user namespace
        # unless ALK_HANDLER_ISOLATION says otherwise (see `handler_host`).
        self.isolated = False
        self.requires_namespace = proving.get()

    @property
    def connection(self) -> Any:
        """The store's own connection, where it has one.

        Kept so that code written when every world was a SQLite file still works. Anything
        new should go through the store, or through put, change and drop, so it holds for a
        world whose records are somewhere else.
        """
        found = getattr(self.store, "connection", None)
        if found is None:
            raise AttributeError(
                f"this world's store ({getattr(self.store, 'key', 'unknown')}) has no "
                "connection. Use the store, or put, change and drop."
            )
        return found

    @property
    def source_isolated(self) -> bool:
        """Whether customer module imports and handlers run in the handler child."""
        return self._source_child is not None

    def enable_source_isolation(self) -> None:
        """Route customer module imports, `adopt_state`, and bound handlers into the handler child."""
        if self._source_child is None:
            # Lazy import: handler_child imports world.runtime.
            from ..handler_child import HandlerSession

            self._source_child = HandlerSession(self.source_root, self.source_subfolder)
        else:
            self._source_child.configure(self.source_root, self.source_subfolder)

    def load_state(self, module: str, called: str) -> Any:
        """Load the agent's in-memory state object, via the handler child when source-isolated."""
        if self._source_child is not None:
            return self._source_child.load_state(module, called)
        loaded = __import__(module, fromlist=[called])
        factory = getattr(loaded, called)
        return factory()

    def reach(self, source_root: str, subfolder: str = "") -> None:
        """Make the agent's own code importable, so a binding can call it rather than copy it.

        Two directories go on the path, not one. An agent pointed at flatly is imported from where
        it sits, but an agent laid out as a package is nearly always pointed at the part under
        test rather than at its root: `tau_bench/envs/retail` is where the agent is, while
        `tau_bench.envs.retail.data` only resolves from the repository above it. Adding just the
        directory named makes every import the agent's own code writes fail, which arrives as
        "No module named tau_bench" and reads as the package being absent rather than as us
        having pointed at the middle of it.

        The package root is found the way Python finds it: walk up while each directory is itself
        a package, and stop at the first that is not.

        Each directory goes in at the front, so the agent's own folder, when it has one, is
        added last to come first: a module of the agent's is found by its flat name before a
        same-named module elsewhere in the repository. A call without a folder keeps the one
        already set.
        """
        import sys

        self.source_root = str(source_root or "")
        if subfolder:
            self.source_subfolder = subfolder
        if self._source_child is not None:
            # Customer import roots belong only to the handler child, never the service process's sys.path.
            self._source_child.configure(self.source_root, self.source_subfolder)
            return
        # A proof must never put uploaded modules on the controller's import path.
        if self.requires_namespace:
            return
        for path in reversed(import_paths(self.source_root, self.source_subfolder)):
            if path not in sys.path:
                sys.path.insert(0, path)

    # -- EnvironmentAdapter ----------------------------------------------------------

    def reset(self, **_context: Any) -> EnvironmentSnapshot:
        self.calls = []
        return EnvironmentSnapshot(tools=list(self.tools), state=self.state())

    def observe(self, **_context: Any) -> EnvironmentSnapshot:
        return EnvironmentSnapshot(tools=list(self.tools), state=self.state())

    def handle_tool_call(
        self, tool_call: Mapping[str, Any], *, raise_on_crash: bool = False, **_context: Any
    ) -> ToolExecutionResult | None:
        name = str(
            tool_call.get("name") or (tool_call.get("function") or {}).get("name") or ""
        )
        call_id = tool_call.get("id") or tool_call.get("tool_call_id")
        arguments = tool_call.get("arguments") or tool_call.get("args") or {}
        if not isinstance(arguments, Mapping):
            arguments = {}

        call = self.call(name, arguments)
        if raise_on_crash and call.ok is False and call.refused is False:
            raise RuntimeError(call.error)
        content = (
            json.dumps(call.result, default=str)
            if not isinstance(call.result, str)
            else call.result
        )
        return ToolExecutionResult(
            tool_call_id=call_id,
            tool_name=name or "unknown",
            content=(call.error or "") if not call.ok else content,
            result=call.result,
            success=bool(call.ok),
            error=call.error or None,
            state_updates=self.state(),
        )

    # -- execution -------------------------------------------------------------------

    def call(self, name: str, arguments: Mapping[str, Any] | None = None) -> Call:
        """Execute one call and record it (`_call`). An environment's own world (``isolated``) runs
        it as one transaction; a world bound to an agent's code runs it as that code does, where a
        refused call may well keep what it wrote (a lockout counter, an audit row).
        """
        return self._transaction(name, arguments) if self.isolated else self._call(name, arguments)

    def _transaction(self, name: str, arguments: Mapping[str, Any] | None = None) -> Call:
        """Execute one call as one transaction, one call at a time.

        A call that fails changes nothing: its writes are rolled back by the store, which needs
        no writes of its own to do it, so it holds even while the store refuses writes. Only a
        refusal the world simulates on purpose (``keep_writes``: a rival booking, a commit whose
        reply was lost) keeps what it wrote. Calls take turns, so rolling one back can never
        undo another call's success.
        """
        import threading

        with self.__dict__.setdefault("_turns", threading.RLock()):
            held = self.state_object is None and callable(getattr(self.store, "hold", None))
            mark = None
            if held:
                self.store.hold()
            elif callable(getattr(self.store, "freeze", None)):
                mark = self.checkpoint()
            # A store that can neither hold a transaction nor freeze (a bare stand-in) runs the
            # call as it always did: there is nothing to roll back to.
            self._kept = False
            try:
                call = self._call(name, arguments)
            except BaseException:
                if held:
                    self.store.release(keep=False)
                raise
            keep = call.ok or self._kept
            if held:
                try:
                    self.store.release(keep=keep)
                except Exception as failed:
                    # The commit itself failed (a constraint checked at commit, a lost store):
                    # nothing the call wrote stands, so it is recorded as failed, not as the
                    # success the handler returned.
                    if self.calls and self.calls[-1] is call:
                        self.calls.pop()
                    call = self._record(
                        Call(
                            name=call.name,
                            arguments=call.arguments,
                            ok=False,
                            error=f"{type(failed).__name__}: {failed}",
                        )
                    )
            elif not keep and mark is not None:
                self.revert(mark)
            return call

    def _call(self, name: str, arguments: Mapping[str, Any] | None = None) -> Call:
        """Execute one call and record it. Never raises: a failure is an outcome, not an event.

        An unknown tool is a refusal rather than a silent success. An agent reaching for a tool
        that does not exist is a finding, and answering it with an acknowledgement is how a test
        passes something it should have caught.
        """
        args = dict(arguments or {})
        if name not in self.handlers:
            return self._record(
                Call(
                    name=name,
                    arguments=args,
                    ok=False,
                    refused=True,
                    refusal_code="unknown_tool",
                    error=(
                        f"no such tool {name!r}; this agent has "
                        f"{', '.join(sorted(self.handlers)) or 'none'}"
                    ),
                )
            )

        refused = record_refusal(self, name, args)
        if refused is not None:
            return self._record(refused)
        from .handler_child import (
            AUTHORED_EXCEPTIONS,
            AuthoredExit,
            should_propagate_authored_exception,
            track_interrupt,
        )

        with track_interrupt() as interrupted:
            try:
                value = self._handle(name, args, Db(self.store, self.state_object, self.session))
            except self.harness_faults:
                raise
            except AUTHORED_EXCEPTIONS as raised:
                if should_propagate_authored_exception(
                    raised, interrupted=interrupted()
                ):
                    raise
                self._kept = bool(getattr(raised, "keep_writes", False))
                if (
                    isinstance(raised, Exception)
                    and not isinstance(raised, AuthoredExit)
                    and _is_refusal(raised, self.refusal_signature)
                ):
                    return self._record(
                        Call(
                            name=name,
                            arguments=args,
                            ok=False,
                            refused=True,
                            refusal_code="world_rule",
                            error=str(raised),
                        )
                    )
                # Our bug, not the agent's. Labelled differently so a run is never scored
                # against a world that fell over.
                return self._record(
                    Call(
                        name=name,
                        arguments=args,
                        ok=False,
                        error=f"{type(raised).__name__}: {raised}",
                    )
                )
        # A tool of the agent's own may refuse by returning rather than by raising, which is
        # ordinary in code that was never written to be tested. Recording that as a success
        # would hide exactly the behaviour worth measuring, so the agent's own convention
        # decides. Only the recording differs: the value still reaches the agent unchanged.
        if self._refused_by_value(value):
            return self._record(
                Call(
                    name=name,
                    arguments=args,
                    result=value,
                    ok=False,
                    refused=True,
                    refusal_code="world_rule",
                    error=str(value)[:400],
                )
            )
        return self._record(Call(name=name, arguments=args, result=value))

    def _mountable_source(self, source: Path | None) -> Path | None:
        if source is None:
            return None
        if self._mounted_source_key == source and self._mounted_source_root is not None:
            return self._mounted_source_root
        self._release_mounted_source()
        from .handler_host import prepare_mountable_source

        root, scratch = prepare_mountable_source(source)
        self._mounted_source_key = source
        self._mounted_source_root = root
        self._mounted_source_scratch = scratch
        return root

    def _release_mounted_source(self) -> None:
        scratch = self._mounted_source_scratch
        self._mounted_source_key = None
        self._mounted_source_root = None
        self._mounted_source_scratch = None
        if scratch is not None:
            scratch.cleanup()

    def _handle(self, name: str, args: dict[str, Any], db: Db) -> Any:
        """Run one tool's handler: its value, or what it raised. Where it runs is the world's business (in process, in
        the isolated child for an environment's own handlers, in a handler child for an agent's); what the outcome
        means is `_call`'s."""
        from .handler_child import run_handler as run_in_process
        from .handler_host import execution_mode, run_handler

        mode = execution_mode(self)
        if mode is not None:
            source = None
            paths = []
            if self.requires_namespace and self.source_root:
                from ..grounding import agent_source_root

                # Only the entrypoint can authorize a mount, never a saved manifest.
                source = agent_source_root()
                if source:
                    folder = (source / self.source_subfolder).resolve()
                    if not folder.is_relative_to(source):
                        raise ValueError("source subfolder is outside the agent source")
                    paths = [
                        os.path.relpath(path, source)
                        for path in import_paths(str(source), self.source_subfolder)
                    ]
            root = self._mountable_source(source)
            try:
                return run_handler(
                    self.handlers[name], name, args, db, mode=mode, source_root=root, paths=paths
                )
            finally:
                if root:
                    self.state_object = db.state
        if self._source_child is not None:
            try:
                return self._source_child.run(self.handlers[name], name, args, db)
            finally:
                if self.state_object is not None or db.state is not None:
                    self.state_object = db.state
        return run_in_process(self.handlers[name], name, args, db, refusal=ToolError)

    def _refused_by_value(self, value: Any) -> bool:
        """Whether a returned value is this agent's way of saying no.

        The convention is recorded as a description, because that is what somebody reading the
        agent's code can actually write: "strings starting with Error:". So the marker is taken
        from inside it rather than treating the whole sentence as a prefix, which would match
        nothing and quietly record every refusal as a success.
        """
        if not isinstance(value, str) or not value:
            return False
        described = (self.refusal_signature or "").strip()
        if not described:
            return False
        for marker in self._markers(described):
            if value.lower().startswith(marker.lower()):
                return True
        return False

    def _markers(self, described: str) -> list[str]:
        """The literal markers named inside a described convention.

        Anything quoted is taken as written, since that is how a convention gets spelled out. With
        nothing quoted the whole description is treated as the marker, which is right when somebody
        recorded just the prefix itself.
        """
        import re

        # A convention written for people gets quoted the way people quote, and a model writing
        # JSON often escapes those quotes. Left in, the backslash ends up inside the marker, so
        # "Error:" is looked for as 'Error:\' and matches nothing at all. Every refusal is then
        # recorded as a success, which is the failure this whole field exists to prevent.
        plain = described.replace('\\"', '"').replace("\\'", "'")
        quoted = re.findall(r"[\"'“”‘’`]([^\"'“”‘’`]{1,40})[\"'“”‘’`]", plain)
        found = [one.strip().strip("\\").strip() for one in quoted]
        # A convention that lists examples separates them, and the separator sits between one
        # closing quote and the next opening one, so it is matched as though it were quoted too.
        # A marker of "," would make any result beginning with a comma a refusal, so anything
        # without a character a message could start with is dropped.
        found = [one for one in found if any(char.isalnum() for char in one)]
        return found or [plain.strip()]

    def _record(self, call: Call) -> Call:
        # Stamped here rather than by the caller, so every call is stamped and none of them
        # depend on whoever made it remembering to.
        call.at = call.at or time.time()
        self.calls.append(call)
        return call

    # -- state -----------------------------------------------------------------------

    def _settle(self) -> None:
        """Close any transaction left open on the connection.

        A handler that only reads still leaves an implicit read transaction behind, and SQLite
        refuses to back up into a connection that has one open: "destination database is in
        use". Left unsettled, the first read-only handler poisons every probe after it, and the
        world can never be checked or saved.
        """
        connection = getattr(self.store, "connection", None)
        if connection is None:
            # Nothing to settle. A store with no transactions has no open one to close, and
            # reaching for a connection it never had would fail every probe on such a world.
            return
        try:
            connection.commit()
        except sqlite3.Error:
            connection.rollback()

    def checkpoint(self) -> Any:
        """A copy of everything the world holds, to come back to.

        Probes and smoke calls mutate: ordering an item inserts a record, cancelling one changes
        it. Without a way back, each runs against the debris of the ones before it, and a check
        expecting three records finds seven.

        Both halves are copied, and that matters more for an adopted world than a generated one.
        A tool the agent wrote changes the structure it was given, in place. Backing up only the
        store would leave those changes permanent, so a smoke call against one record would quietly
        spend it, and whatever ran later against that same record would fail for a reason nothing
        could see.
        """
        import copy as duplicate

        self._settle()
        # Through the store's own freeze rather than a SQLite backup, so a world whose records
        # live somewhere else is revertible too. Every store knows how to go back; only some of
        # them have a connection to copy.
        store = self.store.freeze()
        held = (
            duplicate.deepcopy(self.state_object)
            if self.state_object is not None
            else None
        )
        return {"store": store, "state": held, "session": duplicate.deepcopy(self.session)}

    def revert(self, checkpoint: Any) -> None:
        """Put everything back as it was when the checkpoint was taken."""
        import copy as duplicate

        self._settle()
        # A bare connection is accepted so that anything written against the older shape of this
        # method keeps working rather than reverting nothing at all, which would be silent.
        if isinstance(checkpoint, sqlite3.Connection):
            checkpoint.backup(self.connection)
            return
        held = (checkpoint or {}).get("store")
        if held is not None:
            self.store.restore(held)
        if (checkpoint or {}).get("state") is not None:
            self.state_object = duplicate.deepcopy(checkpoint["state"])
        if (checkpoint or {}).get("session") is not None:
            self.session = duplicate.deepcopy(checkpoint["session"])

    def state(self) -> dict[str, Any]:
        """What the checks compare against after a run.

        Tables and their rows, plus whatever the agent's own tools keep in memory. A world that
        adopted the agent's code may have all of its state in the second of those, so a check has
        to be able to see both without knowing which kind of world it is grading.
        """
        found: dict[str, Any] = {
            name: self.store.records(name) for name in self.store.collections()
        }
        if isinstance(self.state_object, dict):
            # Collections the agent's own code owns. Not merged blindly: a table and a key of
            # the same name would silently shadow one another, and a check comparing the wrong
            # one would be wrong in a way nobody could see.
            for key, value in self.state_object.items():
                found.setdefault(str(key), value)
        elif self.state_object is not None:
            found.setdefault("state", self.state_object)
        return found

    # -- changing the world, without naming what it is kept in ------------------------
    #
    # A scenario changes the world before it runs, and it must not have to know whether the world
    # is a database, a mapping the agent's own code owns, or something else again. Speaking SQL
    # here would write SQLite into every scenario ever written, and the store is the one thing
    # this design expects to vary per agent.
    #
    # So the vocabulary is collections and records, which every store has under some name, and
    # each method dispatches on what the collection actually is. The preferred way to change the
    # world is still the agent's own tools, because anything they refuse would have refused the
    # agent too; these are for the states no tool can produce.

    def _table(self, collection: str) -> bool:
        return bool(self.store.holds(collection))

    def _held(self, collection: str) -> Any:
        if isinstance(self.state_object, dict):
            return self.state_object.get(collection)
        return None

    def put(self, collection: str, record: Mapping[str, Any], *, key: str = "") -> None:
        """Add one record to a collection, whatever the collection is kept in."""
        if self._table(collection):
            self.store.add(collection, record)
            return
        held = self._held(collection)
        if isinstance(held, dict):
            if not key:
                raise KeyError(
                    f"{collection} is keyed, so adding to it needs a key: "
                    "world.put(collection, record, key=...)"
                )
            held[key] = dict(record)
            return
        if isinstance(held, list):
            held.append(dict(record))
            return
        # A collection nobody has created yet is made here rather than refused. An agent whose
        # state lives in services and files has no store to declare tables in, so every collection
        # the world needs is one the harness invents: refusing the first record leaves that agent
        # with a world that cannot hold anything at all.
        made = getattr(self.store, "start_collection", None)
        if callable(made):
            made(collection, keyed=bool(key))
            self.store.add(collection, {**record, "_id": key} if key else record)
            return
        raise KeyError(
            f"no collection called {collection!r}; this world has {sorted(self.state())}"
        )

    def change(
        self, collection: str, key: str, changes: Mapping[str, Any], *, by: str = ""
    ) -> int:
        """Change records in a collection. Returns how many were changed.

        ``by`` names the column a table is keyed on. A collection the agent's own code keeps is
        keyed already, so it is not needed there.
        """
        if self._table(collection):
            return self.store.amend(collection, key, changes, by=by)
        held = self._held(collection)
        if isinstance(held, dict) and key in held:
            if isinstance(held[key], dict):
                held[key].update(dict(changes))
            else:
                held[key] = dict(changes)
            return 1
        raise KeyError(f"nothing called {key!r} in {collection!r}")

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int:
        """Remove a record, or the whole contents of a collection when no key is given."""
        if self._table(collection):
            return self.store.remove(collection, key, by=by)
        held = self._held(collection)
        if isinstance(held, dict):
            if not key:
                count = len(held)
                held.clear()
                return count
            return 1 if held.pop(key, None) is not None else 0
        if isinstance(held, list):
            count = len(held)
            del held[:]
            return count
        raise KeyError(
            f"no collection called {collection!r}; this world has {sorted(self.state())}"
        )

    def shapes(self) -> str:
        """What this world's collections actually are, in words.

        Said wherever code written against the wrong shape fails. A table gives a list of records;
        a collection the agent's own code keeps is often a mapping keyed by identifier, and
        iterating that yields strings. No amount of general advice substitutes for naming which is
        which, for the world in front of whoever got it wrong.
        """
        lines = []
        for name, held in sorted(self.state().items()):
            if isinstance(held, dict):
                first = next(iter(held), None)
                lines.append(
                    f"  {name}: a mapping of {len(held)} records keyed by identifier"
                    + (f", e.g. {first!r}" if first is not None else "")
                    + ". Iterate .values(), or .items() when the key matters."
                )
            elif isinstance(held, list):
                lines.append(
                    f"  {name}: a list of {len(held)} records. Iterate it directly."
                )
            else:
                lines.append(f"  {name}: a single {type(held).__name__}.")
        return "This world holds:\n" + ("\n".join(lines) or "  nothing yet")

    def close(self) -> None:
        try:
            try:
                if self._source_child is not None:
                    self._source_child.close()
            finally:
                self._release_mounted_source()
        finally:
            self.store.close()


@dataclass
class WorldSpec:
    """What a generated world is, before it is written out."""

    agent: str
    schema_sql: str = ""
    tools: list[dict[str, Any]] = field(default_factory=list)
    handlers: dict[str, str] = field(default_factory=dict)
    notes: str = ""
