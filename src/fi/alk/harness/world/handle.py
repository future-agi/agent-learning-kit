"""The hosted world handle: the shipped world vocabulary, backed by one world's own postgres.

`GeneratedWorld` is a database an agent's own generated handlers reach through `Db`. A hosted
world has no handlers to generate — the tables are whatever the agent's own migrations made, and
what a scenario needs is the same six-verb surface (`state`, `put`, `change`, `drop`, `call`,
`query`) built directly on the store, with nothing to adopt or reimplement per agent. Everything
this module refuses, it refuses before the database sees it, so a scenario's mistake reads as a
message naming what it did wrong rather than a `KeyError` or a driver traceback three layers down.
"""

from __future__ import annotations

import base64
import copy
import json
import random
import time
from pathlib import Path
from . import files
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import requests

from .. import adopted_state
from .errors import (
    WorldQueryRejected,
    WorldReadOnly,
    WorldReservedName,
    WorldStateInvalid,
    WorldStateTooLarge,
    WorldStateWriteUnsupported,
    WorldUnavailable,
    WorldUsageError,
)
from .observation import HttpObservationHandle, ObservationWorld
from .runtime import Call, refusal_code_for
from .stores.postgres import PostgresStore
from .workspace_channel import WorkspaceClient, WorkspaceService

# The harness's own isolation canary. It exists to prove worlds are really separate from each
# other, never to hold scenario data, so scenario code is never allowed to see or touch it.
CONFORMANCE_TABLE = "_alk_conformance"

# Measured once, at baseline freeze, by the provisioner — never recomputed here. A table over
# this stays over it for the whole run; nothing a scenario does can move which tables raise.
STATE_ROW_CAP = 5000

# The only statement shapes `query()` accepts. Anything else is refused before it reaches the
# database's own read-only transaction, so a statement that was never going to be allowed fails
# on a message naming why rather than a lock error from three layers down.
_READ_KEYWORDS = {"select", "with", "values"}

# The read-only view's fallback answer is restricted to exactly this vocabulary, so a genuinely
# unknown attribute — a capability probe, a dunder, a typo — still reads as a plain
# `AttributeError` instead of masquerading as a write refusal.
_WRITE_VERBS = frozenset(
    {
        "put",
        "change",
        "drop",
        "call",
        "browser_navigate",
        "browser_click",
        "browser_click_selector",
        "browser_fill",
        "browser_evaluate",
        "browser_inject_perturbation",
        "desktop_action",
    }
)

# A route in `endpoint_for` naming a tool the bundle's MCP Toolbox serves, rather than a path behind the tool proxy.
MCP_ROUTE = "mcp:"
WORLD_MCP_ROUTE = "world_mcp:"


def _catalogue_text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _refuse_change(*_args: Any, **_kwargs: Any) -> Any:
    raise WorldReadOnly(
        "state() on a read-only handle cannot be changed; ready() and check() only ever observe a run. "
        "Copy it first to work on it."
    )


class _FrozenDict(dict):
    """A mapping read through the read-only view: every change raises `WorldReadOnly`."""

    __slots__ = ()
    __init__ = __setitem__ = __delitem__ = __ior__ = _refuse_change
    clear = pop = popitem = setdefault = update = _refuse_change

    def __copy__(self) -> dict[Any, Any]:
        return dict(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[Any, Any]:
        return {
            copy.deepcopy(key, memo): copy.deepcopy(value, memo)
            for key, value in self.items()
        }

    def __reduce__(self) -> tuple[Any, ...]:
        return (dict, (dict(self),))


class _FrozenList(list):
    """A list read through the read-only view: every change raises `WorldReadOnly`."""

    __slots__ = ()
    __init__ = __setitem__ = __delitem__ = __iadd__ = __imul__ = _refuse_change
    append = extend = insert = pop = remove = clear = sort = reverse = _refuse_change

    def __copy__(self) -> list[Any]:
        return list(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> list[Any]:
        return [copy.deepcopy(item, memo) for item in self]

    def __reduce__(self) -> tuple[Any, ...]:
        return (list, (list(self),))


def _frozen(value: Any) -> Any:
    """``value`` with every mapping and list in it read-only."""
    if isinstance(value, dict):
        frozen_dict = dict.__new__(_FrozenDict)
        dict.update(frozen_dict, ((key, _frozen(item)) for key, item in value.items()))
        return frozen_dict
    if isinstance(value, list):
        frozen_list = list.__new__(_FrozenList)
        list.extend(frozen_list, (_frozen(item) for item in value))
        return frozen_list
    return value


@dataclass(frozen=True)
class WorldCheckpoint:
    """Immutable mid-episode snapshot bundling DB state, workspaces, and live browser/desktop surface state."""

    database: Any
    workspaces: Any = None
    workspace_mode: str = "none"  # "none" | "local" | "channel"
    browser: dict[str, Any] | None = None
    desktop: dict[str, Any] | None = None


class HostedWorld(HttpObservationHandle):
    """The `World` surface, backed by this scenario's own logical postgres database.

    One handle per scenario, over one short-lived autocommit connection per operation — nothing
    held open, which is what lets `reset` drop the database out from under a discarded world.
    `world_index` and `rng` are plain data: the index is for diagnostics only, and the generator
    is the only sanctioned source of randomness scenario code may use.
    """

    def __init__(
        self,
        store: PostgresStore,
        world_index: int,
        rng: random.Random,
        baseline_row_counts: Mapping[str, int],
        *,
        _validate_baseline: bool = True,
        workspace_roots: Mapping[str, Path | str] | None = None,
        workspace_channel: WorkspaceClient | None = None,
        endpoints: Mapping[str, str] | None = None,
        observations=None,
        isolated: bool = True,
        browser: Any = None,
        desktop: Any = None,
        adopted_shapes: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        """Wrap `store` as the `World` surface for one scenario.

        Hosted scenarios always require a namespace, even if a caller passes `isolated=False`.

        `baseline_row_counts` is keyed by the bare `pg_tables.tablename` value — no schema
        prefix, no quoting — for every table `public` held when the baseline was frozen. A
        visible table missing from this map has no measured cap to enforce, so the coverage
        check below fails construction outright rather than waiting for a scenario's first
        access to discover a provisioning gap through its own retry.
        """
        self._http_client = ObservationWorld(
            world_index, rng, endpoints, observations=observations
        )
        self._store = store
        self._workspace_roots = {
            name: Path(root) for name, root in (workspace_roots or {}).items()
        }
        self._workspace_channel = workspace_channel
        self.world_index = world_index
        self.rng = rng
        self.isolated = isolated
        # Row counts as they stood when the baseline was frozen, keyed by table. Never
        # re-measured: a live count would make the cap depend on what a scenario already wrote,
        # and the whole point is that it is decided before any scenario runs.
        self._baseline_row_counts = dict(baseline_row_counts)
        # Tools a live proof may play: bound by `bind_tools` to a route behind the bundle's tool
        # proxy. Unbound, `call` refuses as before; `runtime_tools` marks every contract tool so a
        # step for an unbound one reads assumed, never executed.
        self.runtime_tools: set[str] = set()
        self.endpoint_for: dict[str, str] = {}
        self.calls: list[Call] = []
        self._tool_proxy = ""
        self._mcp_toolbox = ""
        self._world_mcp = ""
        self._site_url = ""
        self._site_key = ""
        self._site_tools: set[str] = set()
        self._browser = (
            browser
            if browser is not None
            else (getattr(desktop, "browser", None) if desktop is not None else None)
        )
        self._desktop = desktop
        self._adopted_shapes = (
            {str(name): dict(shape) for name, shape in adopted_shapes.items()}
            if adopted_shapes is not None
            else None
        )
        if _validate_baseline:
            self._require_baseline_coverage(self._visible_tables())

    def attach_surface(self, *, browser: Any = None, desktop: Any = None) -> None:
        """Attach the world slot's live BrowserSession and/or DesktopSession."""
        if browser is not None:
            self._browser = browser
        if desktop is not None:
            self._desktop = desktop
            if getattr(desktop, "browser", None) is not None and self._browser is None:
                self._browser = desktop.browser

    @property
    def browser_session(self) -> Any:
        return self._browser

    @property
    def desktop_session(self) -> Any:
        return self._desktop

    def browser_state(self) -> dict[str, Any]:
        """Live browser snapshot (fails closed with WorldUnavailable when no browser is attached)."""
        if self._workspace_channel is not None and self._browser is None:
            return dict(
                self._workspace_channel.request("browser_state").get("state") or {}
            )
        if self._browser is None:
            raise WorldUnavailable("no browser session attached to this world")
        return self._browser.snapshot()

    def desktop_state(self) -> dict[str, Any]:
        """Live desktop snapshot (fails closed with WorldUnavailable when no desktop is attached)."""
        if self._workspace_channel is not None and self._desktop is None:
            return dict(
                self._workspace_channel.request("desktop_state").get("state") or {}
            )
        if self._desktop is None:
            raise WorldUnavailable("no desktop session attached to this world")
        return self._desktop.snapshot()

    def browser_screenshot(self) -> bytes:
        if self._workspace_channel is not None and self._browser is None:
            b64 = str(
                self._workspace_channel.request("browser_screenshot").get("png_b64")
                or ""
            )
            return base64.b64decode(b64) if b64 else b""
        return self._browser.screenshot() if self._browser is not None else b""

    def desktop_screenshot(self) -> bytes:
        if self._workspace_channel is not None and self._desktop is None:
            b64 = str(
                self._workspace_channel.request("desktop_screenshot").get("png_b64")
                or ""
            )
            return base64.b64decode(b64) if b64 else b""
        return self._desktop.screenshot() if self._desktop is not None else b""

    def surface_actions(self) -> list[dict[str, Any]]:
        if (
            self._workspace_channel is not None
            and self._browser is None
            and self._desktop is None
        ):
            return list(
                self._workspace_channel.request("surface_actions").get("actions") or []
            )
        merged: list[dict[str, Any]] = []
        if self._browser is not None:
            for item in self._browser.proxy.actions():
                merged.append({"surface": "browser", **item})
        if self._desktop is not None:
            for item in self._desktop.actions():
                merged.append({"surface": "desktop", **item})
        merged.sort(key=lambda row: float(row.get("at") or 0.0))
        return merged

    def browser_navigate(
        self, url: str, *, wait_seconds: float = 0.4
    ) -> dict[str, Any]:
        if self._workspace_channel is not None and self._browser is None:
            return dict(
                self._workspace_channel.request(
                    "browser_navigate", url=url, wait_seconds=wait_seconds
                ).get("result")
                or {}
            )
        if self._browser is None:
            raise WorldUnavailable("no browser session attached to this world")
        return self._browser.navigate(url, wait_seconds=wait_seconds)

    def browser_click(self, x: float, y: float, *, button: str = "left") -> None:
        if self._workspace_channel is not None and self._browser is None:
            self._workspace_channel.request("browser_click", x=x, y=y, button=button)
            return
        if self._browser is None:
            raise WorldUnavailable("no browser session attached to this world")
        self._browser.click(x, y, button=button)

    def browser_click_selector(self, selector: str) -> bool:
        if self._workspace_channel is not None and self._browser is None:
            return bool(
                self._workspace_channel.request(
                    "browser_click_selector", selector=selector
                ).get("ok")
            )
        if self._browser is None:
            raise WorldUnavailable("no browser session attached to this world")
        return self._browser.click_selector(selector)

    def browser_fill(self, selector: str, value: str) -> bool:
        if self._workspace_channel is not None and self._browser is None:
            return bool(
                self._workspace_channel.request(
                    "browser_fill", selector=selector, value=value
                ).get("ok")
            )
        if self._browser is None:
            raise WorldUnavailable("no browser session attached to this world")
        return self._browser.fill_selector(selector, value)

    def browser_evaluate(self, expression: str) -> Any:
        if self._workspace_channel is not None and self._browser is None:
            return self._workspace_channel.request(
                "browser_evaluate", expression=expression
            ).get("value")
        if self._browser is None:
            raise WorldUnavailable("no browser session attached to this world")
        return self._browser.evaluate(expression)

    def browser_inject_perturbation(self, kind: str, **kwargs: Any) -> dict[str, Any]:
        if self._workspace_channel is not None and self._browser is None:
            return dict(
                self._workspace_channel.request(
                    "browser_inject_perturbation", kind=kind, kwargs=kwargs
                ).get("result")
                or {}
            )
        if self._browser is None:
            raise WorldUnavailable("no browser session attached to this world")
        return self._browser.inject_perturbation(kind, **kwargs)

    def desktop_action(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self._workspace_channel is not None and self._desktop is None:
            return dict(
                self._workspace_channel.request(
                    "desktop_action", payload=dict(payload)
                ).get("result")
                or {}
            )
        if self._desktop is None:
            raise WorldUnavailable("no desktop session attached to this world")
        return self._desktop.execute_action(payload)

    def bind_tools(
        self,
        tool_proxy: str,
        endpoint_for: Mapping[str, str],
        runtime_tools: Sequence[str],
        *,
        mcp_toolbox: str = "",
        world_mcp: str = "",
    ) -> None:
        """Let `call` play the tools in `endpoint_for`: a path goes through the tool proxy, an `MCP_ROUTE` to the
        bundle's MCP Toolbox at `mcp_toolbox`, and a `WORLD_MCP_ROUTE` to `world_mcp`."""
        self._tool_proxy = str(tool_proxy or "").rstrip("/")
        self._mcp_toolbox = str(mcp_toolbox or "").rstrip("/")
        self._world_mcp = str(world_mcp or "").rstrip("/")
        self.endpoint_for = {
            name: str(path).strip("/") for name, path in endpoint_for.items() if path
        }
        self.runtime_tools = set(runtime_tools) | set(self.endpoint_for)

    def bind_site_tools(
        self,
        site_url: str,
        site_key: str,
        tool_names: Sequence[str],
    ) -> None:
        """Let harness-internal certification replay simulated-site ``POST /api/<tool>`` handlers."""
        self._site_url = str(site_url or "").rstrip("/")
        self._site_key = str(site_key or "")
        self._site_tools = {
            str(name).strip() for name in tool_names if str(name).strip()
        }

    # -- reading ------------------------------------------------------------------------------

    def _execution_state(self) -> dict[str, Any]:
        return {
            **self._http_client._execution_state(),
            "kind": "hosted",
            "world_index": self.world_index,
            "rng": self.rng.getstate(),
            "capabilities": self.capabilities,
            "read_only": False,
            **(
                {"adopted_shapes": self._adopted_shapes}
                if self._adopted_shapes is not None
                else {}
            ),
        }

    def _workspace_service(self, *, read_only: bool = False) -> WorkspaceService | None:
        """What answers a phase worker's workspace and browser/desktop surface requests."""
        if (
            not self._workspace_roots
            and self._browser is None
            and self._desktop is None
        ):
            return None
        return WorkspaceService(self, read_only=read_only)

    def _workspace(self, name: str) -> Path:
        try:
            return self._workspace_roots[name]
        except KeyError:
            raise WorldUsageError(f"unknown declared workspace: {name!r}") from None

    def write_file(self, workspace: str, path: str, content: str) -> None:
        if not isinstance(content, str):
            raise WorldUsageError("write_file content must be text")
        if self._workspace_channel is not None:
            self._workspace_channel.request(
                "write_file", workspace=workspace, path=path, content=content
            )
            return
        files.write(self._workspace(workspace), path, content.encode("utf-8"))

    def read_file(self, workspace: str, path: str) -> str:
        if self._workspace_channel is not None:
            reply = self._workspace_channel.request(
                "read_file", workspace=workspace, path=path
            )
            return reply["content"]
        try:
            return files.read(self._workspace(workspace), path).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WorldUsageError("read_file requires UTF-8 text") from exc

    def _workspace_snapshot(self):
        snapshots = {}
        count = size = 0
        for name, root in self._workspace_roots.items():
            entries = files.snapshot(root)
            count += len(entries)
            size += sum(
                len(entry.data) for entry in entries.values() if entry.data is not None
            )
            if count > files.SNAPSHOT_ENTRIES or size > files.SNAPSHOT_BYTES:
                raise WorldStateTooLarge(
                    "combined workspace snapshot exceeds its entry or byte cap"
                )
            snapshots[name] = entries
        return snapshots

    def state(self, table: str | None = None) -> dict[str, Any]:
        """A snapshot of the public schema, or of one table in it, as scenario code reads it.

        Every table is its rows (`_table_state`), except a collection the world carries from the
        agent's own frozen state, which comes back in the shape the authoring world gives it.
        """
        return self._read_back(self._table_state(table), frozen=False)

    def _read_back(
        self, state: dict[str, list[dict[str, Any]]], *, frozen: bool
    ) -> dict[str, Any]:
        """``state`` with each carried collection in its authored shape, read-only when ``frozen``."""
        if self._adopted_shapes is None:
            return state
        shaped: dict[str, Any] = {}
        for name, rows in state.items():
            shape = self._adopted_shapes.get(name)
            if shape is None:
                shaped[name] = rows
                continue
            try:
                held = adopted_state.read_back(name, rows, shape)
            except adopted_state.AdoptedStateError as exc:
                raise WorldStateInvalid(f"{WorldStateInvalid.code}: {exc}") from None
            shaped[name] = _frozen(held) if frozen else held
        return shaped

    def _table_state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        """A snapshot of the public schema, or of one table in it.

        Bare `state()` leaves an over-cap table out of the snapshot rather than raising through
        it — one seeded audit table must not make the primary read verb inert for the whole
        run. A table nothing measured at baseline freeze gets the same treatment: the only way
        one exists is a table the agent under test created since construction, and nothing it
        does during a call may decide whether bare `state()` raises. Naming either kind of table
        explicitly (`state("big_table")`) still raises: the exclusion is a property of the
        snapshot, not a way to read the table around its own cap. If every visible table is
        over-cap or unmeasured, the exclusion would leave the snapshot `{}` — the one thing
        state() must never return, since an empty snapshot reads as an observation and makes a
        negative check pass on a world nobody actually looked at — so that case raises too,
        naming the tables it would have excluded. The exclusion itself happens at the read: the
        store is asked for only the included tables, not for every table with the excluded ones
        thrown away afterward, so one huge seeded table can no longer make every bare `state()`
        pay to materialise and discard rows nobody asked to see.
        """
        self._reject_reserved(table)
        if table is not None:
            visible = self._visible_tables()
            self._require_nonempty_schema(visible)
            if table not in visible:
                raise WorldUsageError(
                    f"{table!r} is not a table in this world; it holds {sorted(visible)}."
                )
            count = self._row_count(table)
            if count > STATE_ROW_CAP:
                raise WorldStateTooLarge(
                    f"{table!r} held {count} rows when the baseline "
                    f"was frozen, over the {STATE_ROW_CAP}-row cap; state() will not read it "
                    "back."
                )
            return {table: self._store.table(table)}

        names = self._visible_tables()
        self._require_nonempty_schema(names)
        # A table nothing measured at freeze is treated the same as an over-cap one here, not
        # routed through `_row_count`'s typed refusal — that refusal is for a scenario naming a
        # table explicitly; the bare snapshot must not go unavailable over a table the agent
        # itself created since construction (the only actor besides the provisioner that can).
        included = [
            name
            for name in names
            if name in self._baseline_row_counts
            and self._baseline_row_counts[name] <= STATE_ROW_CAP
        ]
        if not included:
            raise WorldStateTooLarge(
                f"every table this world holds — {sorted(names)} — is over the "
                f"{STATE_ROW_CAP}-row cap or was never measured at baseline freeze; state() "
                "will not return {} in their place."
            )
        # One connection, asked for only the included tables — a bare state() used to open a
        # fresh connection per table (and a second one just to look up its primary key) to read
        # every table including the over-cap ones, then throw the over-cap rows away here.
        return self._store.state(only=included)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        """The read escape hatch: one statement, on a transaction that cannot write.

        The database's own read-only transaction is the actual guard; this token check only
        makes the common mistake — a stray write, a second statement — fail with a reason
        attached instead of a lock error from underneath.
        """
        _reject_unless_read(sql)
        return self._store.query(sql, tuple(params))

    @property
    def record_store(self) -> PostgresStore:
        """The store a proof writes an actor's record change to, as the run's door writes it to the world's records.
        Writable, and not on `ReadOnlyWorld`."""
        return self._store

    def _read_log(self, statement: str) -> list[dict[str, Any]]:
        """The harness's own log, read as the world's log reader where the store has one."""
        reader = getattr(self._store, "read_log", None)
        return reader(statement) if reader is not None else self.query(statement)

    def events(
        self,
        actor_id: str | None = None,
        outcome: str | None = None,
        *,
        call_execution_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """This trial's action log: every action attempted in the world, whose it was and what came of it. No log is
        no events; a log that cannot be read raises `EvidenceUnavailable`."""
        from ..world_door import EvidenceUnavailable, is_attempt, logged_rows

        active_call_id = (
            call_execution_id.strip()
            if isinstance(call_execution_id, str) and call_execution_id.strip()
            else None
        )
        try:
            rows = self._read_log(
                "SELECT * FROM public._alk_tool_trace ORDER BY at, id"
            )
        except Exception as exc:  # noqa: BLE001 - told apart below: no log, or a log out of reach
            try:
                present = self._read_log(
                    "SELECT to_regclass('public._alk_tool_trace') IS NOT NULL AS present"
                )
            except Exception:  # noqa: BLE001 - the database itself is out of reach
                raise EvidenceUnavailable(
                    "the world's action log could not be read"
                ) from exc
            if present and not present[0].get("present"):
                return []
            raise EvidenceUnavailable(
                "the world's action log could not be read"
            ) from exc
        return [
            row
            for row in logged_rows(rows)
            if is_attempt(row)
            and (actor_id is None or (row.get("actor_id") or "agent") == actor_id)
            and (outcome is None or row["outcome"] == outcome)
            and (
                active_call_id is None
                or (
                    row["call_execution_id"].strip()
                    if isinstance(row.get("call_execution_id"), str)
                    and row["call_execution_id"].strip()
                    else None
                )
                in (None, active_call_id)
            )
        ]

    # -- writing ------------------------------------------------------------------------------

    def put(
        self, collection: str, record: Mapping[str, Any], *, key: str = ""
    ) -> dict[str, Any]:
        """Insert one record; return exactly what the table stored, generated key included.

        `key` exists only to keep this signature a superset of `GeneratedWorld.put`; a hosted
        table already knows its own key — the column its own migrations gave it. Scenario
        authoring has emitted both ``key=<primary-key column>`` and
        ``key=<primary-key value>`` for table-backed worlds, while ``GeneratedWorld`` harmlessly
        ignores either hint. Accept both redundant spellings only when the table has one primary
        key and the record contains it; the value spelling must exactly equal the record's key.
        Continue rejecting arbitrary values and non-primary columns so a mapping-style setup
        cannot silently acquire different semantics after moving to hosted Postgres.
        """
        self._reject_reserved(collection)
        self._reject_carried("put", collection)
        if collection not in self._visible_tables():
            raise WorldUsageError(
                f"{collection!r} is not a table in this world; hosted worlds cannot invent "
                "one, so put() only reaches what the agent's own migrations made."
            )
        if key:
            primary_key = self._primary_key_order(collection)
            primary_key_column = primary_key[0] if len(primary_key) == 1 else ""
            names_primary_key = key == primary_key_column and key in record
            matches_primary_key_value = (
                bool(primary_key_column)
                and primary_key_column in record
                and key == str(record[primary_key_column])
            )
            if not (names_primary_key or matches_primary_key_value):
                raise WorldUsageError(
                    "a hosted table's key is the table's own; key= is accepted only when it "
                    "names the table's single-column primary key or exactly matches that key's "
                    "value in the record."
                )
        return self._store.add(collection, dict(record))

    def change(
        self, collection: str, key: str, changes: Mapping[str, Any], *, by: str = ""
    ) -> int:
        """Update matching records; return how many changed."""
        self._reject_reserved(collection)
        self._reject_carried("change", collection)
        if collection not in self._visible_tables():
            raise WorldUsageError(
                f"{collection!r} is not a table in this world; hosted worlds cannot invent "
                "one, so change() only reaches what the agent's own migrations made."
            )
        by = by or self._resolve_by(collection)
        if by not in self._table_columns(collection):
            raise WorldUsageError(
                f"change({collection!r}, {key!r}, ...) was given by={by!r}, which is not a "
                f"column of {collection!r}."
            )
        return self._store.amend(collection, key, dict(changes), by=by)

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int:
        """Delete matching records, or every record when `key` is empty; return the count."""
        self._reject_reserved(collection)
        self._reject_carried("drop", collection)
        if collection not in self._visible_tables():
            raise WorldUsageError(
                f"{collection!r} is not a table in this world; hosted worlds cannot invent "
                "one, so drop() only reaches what the agent's own migrations made."
            )
        if key:
            by = by or self._resolve_by(collection)
            if by not in self._table_columns(collection):
                raise WorldUsageError(
                    f"drop({collection!r}, {key!r}) was given by={by!r}, which is not a "
                    f"column of {collection!r}."
                )
        return self._store.remove(collection, key, by=by)

    def forward(
        self,
        endpoint: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        record_as: str = "",
        record: bool = True,
        timeout: float = 30.0,
    ) -> Call:
        """POST `arguments` as JSON to `endpoint` behind the bundle's tool proxy, which forwards it to
        the agent's own tools service and records the call. The same wire format a provisioned
        world uses for a submitted service. An `MCP_ROUTE` endpoint is a `tools/call` to the MCP Toolbox."""

        if endpoint.startswith(MCP_ROUTE):
            return self._forward_mcp(
                endpoint[len(MCP_ROUTE) :],
                arguments,
                address=self._mcp_toolbox,
                record_as=record_as,
                record=record,
            )
        if endpoint.startswith(WORLD_MCP_ROUTE):
            return self._forward_mcp(
                endpoint[len(WORLD_MCP_ROUTE) :],
                arguments,
                address=self._world_mcp,
                record_as=record_as,
                record=record,
            )
        if not self._tool_proxy:
            raise WorldUnavailable(
                "no tool proxy is bound to this world, so no tool can be played"
            )
        args = dict(arguments or {})
        name = record_as or endpoint.strip("/")
        at = time.time()
        try:
            response = requests.post(
                f"{self._tool_proxy}/{endpoint.strip('/')}", json=args, timeout=timeout
            )
            try:
                body: Any = response.json()
            except ValueError:
                body = response.text
            refused = response.status_code >= 400
            error = (
                (json.dumps(body, default=str) if not isinstance(body, str) else body)
                if refused
                else ""
            )
            call = Call(
                name=name,
                arguments=args,
                result=body,
                ok=not refused,
                refused=refused,
                error=error,
                at=at,
                refusal_code=refusal_code_for(response.status_code),
            )
        except requests.RequestException as exc:
            call = Call(
                name=name,
                arguments=args,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                at=at,
            )
        if record:
            self.calls.append(call)
        return call

    def _forward_mcp(
        self,
        tool: str,
        arguments: Mapping[str, Any] | None,
        *,
        address: str,
        record_as: str,
        record: bool,
    ) -> Call:
        """Call `tool` on the MCP server at `address` (the bundle's MCP Toolbox, or the world's MCP endpoint)."""
        target = address
        if not target:
            raise WorldUnavailable(
                f"no MCP server is bound to this world for it, so {tool} cannot be played"
            )
        args = dict(arguments or {})
        at = time.time()
        ok, result, error, refused = mcp_tool_call(target, tool, args)
        call = Call(
            name=record_as or tool,
            arguments=args,
            result=result,
            ok=ok,
            refused=refused,
            error=error,
            at=at,
        )
        if record:
            self.calls.append(call)
        return call

    def _forward_site(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        record: bool = True,
        timeout: float = 30.0,
    ) -> Call:
        """POST `arguments` to a simulated site server's `/api/<name>` handler with `SITE_KEY`."""
        from ..releases import SITE_KEY_HEADER

        args = dict(arguments or {})
        at = time.time()
        try:
            response = requests.post(
                f"{self._site_url}/api/{name}",
                json=args,
                headers={SITE_KEY_HEADER: self._site_key},
                timeout=timeout,
            )
            try:
                body: Any = response.json()
            except ValueError:
                body = response.text
            failed_payload = isinstance(body, Mapping) and body.get("ok") is False
            refused = response.status_code >= 400 or failed_payload
            result = (
                body.get("result")
                if isinstance(body, Mapping) and "result" in body and not refused
                else body
            )
            error = (
                str(body.get("error") or "")
                if isinstance(body, Mapping) and refused
                else (body if isinstance(body, str) else json.dumps(body, default=str))
                if refused
                else ""
            )
            call = Call(
                name=name,
                arguments=args,
                result=result,
                ok=not refused,
                refused=refused,
                error=error,
                at=at,
                refusal_code=refusal_code_for(response.status_code) if refused else "",
            )
        except requests.RequestException as exc:
            call = Call(
                name=name,
                arguments=args,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                at=at,
            )
        if record:
            self.calls.append(call)
        return call

    def call(self, name: str, arguments: Mapping[str, Any] | None = None) -> Call:
        """Play one of the agent's own tools against this world.

        Only a service-backed tool bound by `bind_tools` (or a simulated site handler bound by
        `bind_site_tools` during certification) can be played: its route behind the tool proxy or
        site server is the one wire format pinned here. A tool the agent runs in its own process
        has no endpoint, and any other is not guessed at, so both refuse.
        """
        endpoint = self.endpoint_for.get(name)
        if endpoint:
            return self.forward(endpoint, arguments, record_as=name)
        if name in self._site_tools and self._site_url and self._site_key:
            return self._forward_site(name, arguments)
        raise WorldUnavailable(
            f"{name} has no bound service endpoint; only service-backed tools behind the tool "
            "proxy can be played, so say so rather than guess."
        )

    def read_only(self) -> "ReadOnlyWorld":
        """The view `ready` and `check` run against: every write verb refuses outright.

        A check able to write could not be told apart from one that quietly repaired what it was
        supposed to be grading, so this is what stands between those two functions and the real
        handle.
        """
        return ReadOnlyWorld(self)

    def checkpoint(self, *, include_surface: bool = False) -> Any:
        """Capture the complete mutable database state (and optionally live browser/desktop surface state).

        When ``include_surface=False`` (default), returns the legacy database/workspace snapshot format so
        existing action-certification callers stay byte-identical. When ``include_surface=True``, returns
        a ``WorldCheckpoint`` including DB, workspace, and browser/desktop surface state for mid-episode
        rewind and ``fork()``.
        """

        if self._workspace_channel is not None:
            workspaces = self._workspace_channel.request("checkpoint")["digest"]
            ws_mode = "channel"
        elif self._workspace_roots:
            workspaces = self._workspace_snapshot()
            ws_mode = "local"
        else:
            workspaces = None
            ws_mode = "none"

        db_snap = self._store.freeze()
        if not include_surface:
            if ws_mode == "none":
                return db_snap
            return (db_snap, workspaces)

        desktop_state = (
            self._desktop.capture_surface_state()
            if self._desktop is not None
            and hasattr(self._desktop, "capture_surface_state")
            else None
        )
        # If desktop already captured the same browser session, avoid redundant CDP calls.
        desktop_browser = (
            getattr(self._desktop, "browser", None)
            if self._desktop is not None
            else None
        )
        browser_state = (
            self._browser.capture_surface_state()
            if self._browser is not None
            and self._browser is not desktop_browser
            and hasattr(self._browser, "capture_surface_state")
            else None
        )
        return WorldCheckpoint(
            database=db_snap,
            workspaces=workspaces,
            workspace_mode=ws_mode,
            browser=browser_state,
            desktop=desktop_state,
        )

    def _workspace_checkpoint(self):
        if self._workspace_channel is not None:
            return self._workspace_channel.request("checkpoint")["digest"]
        return self._workspace_snapshot() if self._workspace_roots else None

    def _paired_checkpoint(self, workspaces):
        database = self._store.freeze()
        return database if workspaces is None else (database, workspaces)

    def revert(self, checkpoint: Any, *, expected_workspace=None) -> None:
        """Restore a checkpoint captured by ``checkpoint()`` (including surface state when present)."""

        if isinstance(checkpoint, WorldCheckpoint):
            if (
                checkpoint.workspace_mode == "channel"
                and self._workspace_channel is not None
            ):
                fields = (
                    {}
                    if expected_workspace is None
                    else {"expected": expected_workspace}
                )
                self._workspace_channel.request(
                    "revert", digest=checkpoint.workspaces, **fields
                )
            elif (
                checkpoint.workspace_mode == "local"
                and self._workspace_roots
                and checkpoint.workspaces
            ):
                self._workspace_restore(
                    checkpoint.workspaces, expected=expected_workspace
                )
            self._store.restore(checkpoint.database)
            desktop_browser = (
                getattr(self._desktop, "browser", None)
                if self._desktop is not None
                else None
            )
            if (
                checkpoint.desktop is not None
                and self._desktop is not None
                and hasattr(self._desktop, "restore_surface_state")
            ):
                self._desktop.restore_surface_state(checkpoint.desktop)
            if (
                checkpoint.browser is not None
                and self._browser is not None
                and self._browser is not desktop_browser
                and hasattr(self._browser, "restore_surface_state")
            ):
                self._browser.restore_surface_state(checkpoint.browser)
            elif (
                checkpoint.browser is None
                and checkpoint.desktop is not None
                and self._desktop is None
                and self._browser is not None
                and isinstance(checkpoint.desktop.get("browser"), Mapping)
                and hasattr(self._browser, "restore_surface_state")
            ):
                self._browser.restore_surface_state(checkpoint.desktop["browser"])
            return

        if self._workspace_channel is not None:
            database, digest = checkpoint
            fields = (
                {} if expected_workspace is None else {"expected": expected_workspace}
            )
            self._workspace_channel.request("revert", digest=digest, **fields)
            self._store.restore(database)
            return
        if not self._workspace_roots:
            self._store.restore(checkpoint)
            return
        database, workspaces = checkpoint
        self._workspace_restore(workspaces, expected=expected_workspace)
        self._store.restore(database)

    def fork(
        self,
        target: "HostedWorld",
        *,
        checkpoint: WorldCheckpoint | None = None,
    ) -> "HostedWorld":
        """Clone this world's exact mid-episode DB, workspace, and browser/desktop state onto ``target``."""
        snap = (
            checkpoint
            if checkpoint is not None
            else self.checkpoint(include_surface=True)
        )
        target.revert(snap)
        return target

    def _workspace_restore(self, workspaces, *, expected=None) -> None:
        # Resolve and check every root before touching the first one. A later
        # root can refuse its snapshot (e.g. on size) just as the first can.
        current = self._workspace_snapshot()
        if current.keys() != workspaces.keys():
            raise WorldUsageError("checkpoint does not cover this world's workspaces")
        if expected is not None and current != expected:
            raise WorldReadOnly("workspace changed after the observation")
        for name, saved in workspaces.items():
            if saved != current[name]:
                files.restore(self._workspace(name), saved, current=current[name])

    # -- internal -----------------------------------------------------------------------------

    def _reject_reserved(self, collection: str | None) -> None:
        if collection == CONFORMANCE_TABLE:
            raise WorldReservedName(
                f"{collection!r} is the harness's own conformance canary, not scenario data; "
                "it never appears to scenario code."
            )

    def _reject_carried(self, verb: str, collection: str) -> None:
        """Refuse every write to a collection carried from the agent's own frozen state."""
        if self._adopted_shapes is not None and collection in self._adopted_shapes:
            raise WorldStateWriteUnsupported(
                f"{WorldStateWriteUnsupported.code}: {verb}({str(collection)[:40]!r}) "
                f"names a collection carried from the agent's own state; "
                f"{adopted_state.WRITE_TEXT}"
            )

    def _require_nonempty_schema(self, visible: list[str]) -> None:
        if not visible:
            raise WorldUnavailable(
                "this world's public schema holds no tables to observe; a postgres world with "
                "nothing in it is not a world state() can honestly report on."
            )

    def _require_baseline_coverage(self, names: list[str]) -> None:
        """Refuse rather than assume a table the baseline never measured is under the cap.

        A missing entry used to default to a row count of 0, which would let a table nobody
        measured at freeze read back as though it were known to be small; failing loud here is
        the whole point of deciding the cap before any scenario runs instead of guessing at it.
        Called once, from `__init__`: the table set and the baseline are both fixed for the
        life of the handle, so checking again on every later access would only repeat a answer
        construction already gave.
        """
        missing = [name for name in names if name not in self._baseline_row_counts]
        if missing:
            raise WorldUnavailable(
                f"the baseline row counts this world was built with never measured "
                f"{sorted(missing)}; state()'s cap cannot be decided for a table nobody "
                "measured at freeze."
            )

    def _row_count(self, table: str) -> int:
        """This table's baseline row count, or the same typed refusal `_require_baseline_coverage`
        gives a construction-time gap — for a table that only shows up afterward, so it never
        reaches the caller as a bare `KeyError`.
        """
        try:
            return self._baseline_row_counts[table]
        except KeyError:
            raise WorldUnavailable(
                f"the baseline row counts this world was built with never measured "
                f"{table!r}; state()'s cap cannot be decided for a table nobody measured at "
                "freeze."
            ) from None

    def _visible_tables(self) -> list[str]:
        rows = self._store.query(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
        )
        names = [_catalogue_text(row["tablename"]) for row in rows]
        return [name for name in names if name != CONFORMANCE_TABLE]

    def _table_columns(self, table: str) -> set[str]:
        rows = self._store.query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s",
            (table,),
        )
        return {_catalogue_text(row["column_name"]) for row in rows}

    def _primary_key_order(self, table: str) -> list[str]:
        """This table's primary key columns, in index order.

        Joined through `pg_class`/`pg_namespace` rather than a `%s::regclass` cast over an
        f-string, so a table name is only ever a bound value — an embedded `"` (a table created
        as `CREATE TABLE "we""ird" (...)`) is just a character in that value instead of
        something a regclass cast has to parse.
        """
        rows = self._store.query(
            """
            SELECT a.attname
              FROM pg_index i
              JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
              JOIN pg_class c ON c.oid = i.indrelid
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public' AND c.relname = %s AND i.indisprimary
             ORDER BY array_position(i.indkey, a.attnum)
            """,
            (table,),
        )
        return [_catalogue_text(row["attname"]) for row in rows]

    def _resolve_by(self, table: str) -> str:
        """The column to key `change`/`drop` on when scenario code did not name one.

        A single-column primary key is the only case unambiguous enough to guess; no primary
        key at all, or a composite one, means the store genuinely cannot tell which column
        `key` names, so the scenario has to say.
        """
        columns = self._primary_key_order(table)
        if len(columns) == 1:
            return columns[0]
        raise WorldUsageError(
            f"change/drop on {table!r} needs by=<column>; it has no single-column primary "
            "key to default to."
        )


class ReadOnlyWorld(HttpObservationHandle):
    """A `World` whose write verbs are refused before they reach `HostedWorld` at all."""

    def __init__(self, world: HostedWorld) -> None:
        # Name-mangled so code outside this class reaching for `._world` cannot casually
        # recover the writable handle a "read-only" view exists to stand in front of.
        self.__world = world
        self._http_client = world._http_client.read_only()
        self.world_index = world.world_index
        self.rng = world.rng
        self.isolated = bool(getattr(world, "isolated", False))
        self.requires_namespace = getattr(world, "requires_namespace", True)

    def read_file(self, workspace: str, path: str) -> str:
        return self.__world.read_file(workspace, path)

    def request(self, capability, method, path, **kwargs):
        return self._guard_http(
            self._http_client.request, capability, method, path, **kwargs
        )

    def observe(self, name, parameters=None):
        return self._guard_http(self._http_client.observe, name, parameters)

    def _guard_http(self, operation, *args, **kwargs):
        checkpoint = self.__world.checkpoint()
        try:
            result = operation(*args, **kwargs)
        finally:
            # Keep the observed workspace even if the database is too large to freeze.
            # If the workspace itself cannot be captured, neither side may be restored.
            observed = self.__world._workspace_checkpoint()
            try:
                changed = self.__world._paired_checkpoint(observed) != checkpoint
            except WorldStateTooLarge:
                self.__world.revert(checkpoint, expected_workspace=observed)
                raise
            if changed:
                self.__world.revert(checkpoint, expected_workspace=observed)
        if changed:
            raise WorldReadOnly("observation changed the world")
        return result

    def write_file(self, workspace: str, path: str, content: str) -> None:
        raise WorldReadOnly("write_file reached a read-only handle")

    def state(self, table: str | None = None) -> dict[str, Any]:
        return self.__world._read_back(self.__world._table_state(table), frozen=True)

    def _table_state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        return self.__world._table_state(table)

    def _execution_state(self) -> dict[str, Any]:
        return {**self.__world._execution_state(), "read_only": True}

    def _workspace_service(self) -> WorkspaceService | None:
        return self.__world._workspace_service(read_only=True)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return self.__world.query(sql, params)

    def events(
        self, actor_id: str | None = None, outcome: str | None = None
    ) -> list[dict[str, Any]]:
        return self.__world.events(actor_id, outcome)

    def browser_state(self) -> dict[str, Any]:
        return self.__world.browser_state()

    def desktop_state(self) -> dict[str, Any]:
        return self.__world.desktop_state()

    def browser_screenshot(self) -> bytes:
        return self.__world.browser_screenshot()

    def desktop_screenshot(self) -> bytes:
        return self.__world.desktop_screenshot()

    def surface_actions(self) -> list[dict[str, Any]]:
        return self.__world.surface_actions()

    def put(
        self, collection: str, record: Mapping[str, Any], *, key: str = ""
    ) -> dict[str, Any]:
        raise WorldReadOnly(
            f"put({collection!r}, ...) reached a read-only handle; ready() and check() only "
            "ever observe a run."
        )

    def change(
        self, collection: str, key: str, changes: Mapping[str, Any], *, by: str = ""
    ) -> int:
        raise WorldReadOnly(
            f"change({collection!r}, {key!r}, ...) reached a read-only handle; ready() and "
            "check() only ever observe a run."
        )

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int:
        raise WorldReadOnly(
            f"drop({collection!r}, {key!r}) reached a read-only handle; ready() and check() "
            "only ever observe a run."
        )

    def call(self, name: str, arguments: Mapping[str, Any] | None = None) -> Call:
        raise WorldReadOnly(
            f"call({name!r}, ...) reached a read-only handle; ready() and check() only ever "
            "observe a run."
        )

    def __getattr__(self, name: str) -> Any:
        """A write verb `HostedWorld` grows later, with no override here yet, still reads as
        `WorldReadOnly` rather than a plain `AttributeError` indistinguishable from a typo.

        Restricted to that known vocabulary and never to dunders: this repo's own runner code
        reaches for `hasattr(world, "forward")` and `getattr(world, "runtime_tools", set())` on
        world objects, and both only work through the ordinary `AttributeError` those tools
        expect from a name that is simply not there, not from a refusal that happens to look
        like one.
        """
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        if name in _WRITE_VERBS:
            raise WorldReadOnly(
                f"{name!r} reached a read-only handle; ready() and check() only ever observe "
                "a run."
            )
        raise AttributeError(name)


def mcp_request(
    address: str, method: str, params: Mapping[str, Any], *, timeout: float = 30.0
) -> dict[str, Any]:
    """One JSON-RPC request to the stateless, JSON-answering MCP server at `address` (the bundle's MCP Toolbox), as
    its parsed response. A transport failure or a non-JSON answer raises `requests.RequestException` or `ValueError`."""
    response = requests.post(
        f"{address.rstrip('/')}/mcp/",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": dict(params)},
        headers={"accept": "application/json, text/event-stream"},
        timeout=timeout,
    )
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError(
            f"MCP {method} answered {type(body).__name__}, not a JSON-RPC response"
        )
    return body


def mcp_tool_call(
    address: str, tool: str, arguments: Mapping[str, Any]
) -> tuple[bool, Any, str, bool]:
    """`(ok, result, error, refused)` of one `tools/call`. A tool error or a JSON-RPC error is a refusal, as an
    HTTP 4xx is behind the tool proxy; a server that cannot be reached is a failure, not a refusal. The result is the
    tool's text content, parsed as JSON where it is JSON."""

    try:
        body = mcp_request(
            address, "tools/call", {"name": tool, "arguments": dict(arguments)}
        )
    except (requests.RequestException, ValueError) as exc:
        return False, None, f"{type(exc).__name__}: {exc}", False
    if "error" in body:
        return False, None, json.dumps(body["error"], default=str), True
    result = body.get("result") if isinstance(body.get("result"), dict) else {}
    texts = [
        str(item.get("text") or "")
        for item in result.get("content") or []
        if isinstance(item, dict)
    ]
    text = "\n".join(texts)
    try:
        value: Any = json.loads(text) if text else None
    except ValueError:
        value = text
    if result.get("isError"):
        return False, value, text, True
    return True, value, "", False


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


_DOLLAR_TAG = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def _dollar_quote_end(sql: str, start: int) -> int | None:
    """The index just past the matching closing `$tag$`, if `sql[start:]` opens one.

    `None` if `start` is not a dollar-quote opener at all — a `$1` parameter placeholder, or a
    bare `$`, never matches the tag grammar and is left for the caller to treat as an ordinary
    character. An opener with no matching close consumes to the end of the string, the same
    fate an unterminated `'`/`"` span already gets below.
    """
    opener = _DOLLAR_TAG.match(sql, start)
    if opener is None:
        return None
    delimiter = opener.group(0)
    end = sql.find(delimiter, opener.end())
    return len(sql) if end == -1 else end + len(delimiter)


def _blank(sql: str, quote_chars: str) -> str:
    """`sql` with every comment blanked, plus any quoted span opened by a character in
    `quote_chars`, plus every dollar-quoted `$tag$...$tag$` span.

    Two callers need two different blindnesses: the shape check does not care what a string
    literal's characters are, so it blanks both quote styles; the reserved-name check must not
    let a quoted identifier hide inside a span it no longer looks at, so it blanks only string
    literals and leaves double-quoted identifiers as text. Dollar-quoting is blanked for both
    callers regardless of `quote_chars` — it is never an identifier, only ever a literal, and a
    `'` or `;` sitting inside one is exactly what both callers must not see as SQL.

    A `'` immediately after a bare `E`/`e` opens an escape string, where a `\\` escapes whatever
    follows it the same way doubling the quote does. Missing that let a `\\'` inside one close
    the literal early: the real closing quote right after it then read as opening a fresh span,
    and everything up to the next quote — semicolon, second statement and all — vanished into
    it as though it were still part of the string.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end == -1 else end + 1
            continue
        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        char = sql[i]
        if char == "$":
            dollar_end = _dollar_quote_end(sql, i)
            if dollar_end is not None:
                i = dollar_end
                out.append(" ")
                continue
        if char in quote_chars:
            escapes = (
                char == "'"
                and i > 0
                and sql[i - 1] in "Ee"
                and (i == 1 or not _is_word_char(sql[i - 2]))
            )
            i += 1
            while i < n:
                if escapes and sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == char:
                    if (
                        sql[i : i + 2] == char * 2
                    ):  # an escaped quote inside the literal
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" ")
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _sql_skeleton(sql: str) -> str:
    """`sql` with every comment and string literal blanked out to a single space.

    The token check only needs to know what kind of statement this is and how many of them
    there are; without this a semicolon or the word FOR inside a quoted value would count as
    SQL, and the check would end up rejecting a value instead of a statement.
    """
    return _blank(sql, "'\"")


def _names_the_reserved_table(sql: str) -> bool:
    """Whether `_alk_conformance` appears anywhere as an identifier, quoted or not.

    Blanked for string literals only, deliberately not double-quoted identifiers — an
    identifier is exactly where this name could hide from a check that blanked those away too.
    The boundary either side of the name is `\\w`, not a quote: a `"` sitting right against it
    is exactly the character that must not shield it, or `"_alk_conformance"` would read as
    hidden the same way a comment or a literal already is.
    """
    identifiers = _blank(sql, "'")
    pattern = rf"(?<!\w){re.escape(CONFORMANCE_TABLE)}(?!\w)"
    return re.search(pattern, identifiers, re.IGNORECASE) is not None


def _reject_unless_read(sql: str) -> None:
    body = _sql_skeleton(sql).strip()
    if not body:
        raise WorldQueryRejected("query() was given nothing to run.")
    unterminated = body[:-1].strip() if body.endswith(";") else body
    if ";" in unterminated:
        raise WorldQueryRejected(
            "query() runs one statement; this text holds more than one."
        )
    leading = re.match(r"[A-Za-z_]+", unterminated)
    word = leading.group(0).lower() if leading else ""
    if word not in _READ_KEYWORDS:
        raise WorldQueryRejected(
            f"query() only reads: it takes SELECT, WITH or VALUES, not {word or sql[:20]!r}."
        )
    if re.search(r"\bfor\s+(update|share)\b", unterminated, re.IGNORECASE):
        raise WorldQueryRejected(
            "query() runs on a read-only transaction; FOR UPDATE/FOR SHARE lock rows for a "
            "write that can never follow."
        )
    if _names_the_reserved_table(sql):
        raise WorldQueryRejected(
            f"query() refuses to name {CONFORMANCE_TABLE!r}; it is the harness's own "
            "conformance canary, not scenario data."
        )
