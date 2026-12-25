"""Every way an agent or a proof reaches one world's tools.

The release tool server (Vapi, Retell, canonical calls), the PostgreSQL proofs and the MCP
endpoint all call `WorldTools.call`, so a proof exercises exactly what a run executes and every
call, whoever made it, leaves the same `_alk_tool_trace` rows. A native call runs the release's
handler in one transaction, one call at a time per world, its writes kept only when the binding
reports `ok` or the refusal is a fault the world simulates on purpose (`keep_writes`). Its trace
rows commit in that same transaction, so no write the world keeps is missing from the trace. A call
to an attached MCP server (`servers.json`, tools named `<id>__<tool>`) goes to that server, started
fresh for this world on first use and stopped by `close()`.

The tool server is copied into bundles and run as a script on the ALK interpreter, so this module
only imports what that interpreter has.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from types import CodeType
from typing import Any

import psycopg
from psycopg import conninfo, sql

from fi.alk.harness.bindings import BoundResult, run_bound_call
from fi.alk.harness.world.handler_child import (
    HANDLER_ALLOWED_IMPORTS,
    guarded_builtins,
    should_propagate_authored_exception,
    track_interrupt,
)
from fi.alk.harness.world.handler_host import isolation_mode, run_handler
from fi.alk.harness.world.runtime import WORLD_RULE, ToolError
from fi.alk.harness.world.stores.pg_ops import insert_record, public_collections

# A handler is a few statements against one world; anything slower is a broken handler, and
# without a bound one stuck call would hold the world for the rest of the run.
STATEMENT_TIMEOUT_MS = 30_000
ATTACHED_CALL_SECONDS = 30.0
ATTACHED_START_SECONDS = 60.0
# A call whose trace rows could not be written is marked here, so its trial is read as unmeasured
# rather than as one whose trace is complete without it (`call_runner.collect_tool_trace_calls`).
TRACE_FAILURES_TABLE = "_alk_trace_failures"
TRACE_FAILURES_SQL = (
    f"CREATE TABLE IF NOT EXISTS {TRACE_FAILURES_TABLE} (id bigserial PRIMARY KEY, "
    "agent_tool text, provider_call_id text, tool_call_id text, call_execution_id text, "
    "error text, at double precision NOT NULL)"
)
# Passed through to attached servers besides what the MCP client already inherits, so a server
# that is an ALK module runs from the same source as this process.
_SERVER_ENV = ("PYTHONPATH", "LANG", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")
# What the action log (`_alk_tool_trace.outcome`) says of a call's status: only a handler's own
# `ToolError` is a refusal, as in the proofs; a call that could not run at all is a fault.
_OUTCOMES = {"ok": "committed", "refused": "refused"}


def _postgres(statement: str) -> str:
    """SQLite-style ``?`` placeholders to psycopg's, escaping literal ``%`` first."""
    return re.sub(r"\?", "%s", statement.replace("%", "%%"))


class Db:
    """The handler's ``db``: the world runtime's surface over one transaction."""

    def __init__(self, connection: psycopg.Connection) -> None:
        self._connection = connection
        self.state: Any = None
        self.session: dict[str, Any] = {}

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        cursor = self._connection.execute(_postgres(sql), tuple(params))
        columns = [column.name for column in cursor.description or []]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Any = ()) -> int:
        return max(
            0, int(self._connection.execute(_postgres(sql), tuple(params)).rowcount)
        )

    def collections(self) -> list[str]:
        return public_collections(self._connection, exclude_harness=True)

    def records(self, collection: str) -> list[dict[str, Any]]:
        cursor = self._connection.execute(
            sql.SQL("SELECT * FROM {}").format(sql.Identifier(collection))
        )
        columns = [
            getattr(column, "name", column[0]) for column in cursor.description or []
        ]
        return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def find(self, collection: str, **fields: Any) -> list[dict[str, Any]]:
        return [
            record
            for record in self.records(collection)
            if all(record.get(field) == value for field, value in fields.items())
        ]

    def add(self, collection: str, record: Mapping[str, Any]) -> dict[str, Any]:
        return insert_record(self._connection, collection, record)


def load_handlers(
    tools_file: Path, handlers_directory: Path
) -> dict[str, tuple[str, CodeType]]:
    """Each tool's handler in ``tools_file``, from ``<tool>.py``: its source, which the isolated
    child runs, and its compiled code, so a release that does not compile fails on loading."""
    tools = json.loads(tools_file.read_text(encoding="utf-8"))
    loaded = {}
    for tool in tools:
        source = (handlers_directory / f"{tool['name']}.py").read_text(encoding="utf-8")
        loaded[tool["name"]] = (
            source,
            compile(source, f"<handler:{tool['name']}>", "exec"),
        )
    return loaded


def ensure_reader_login(admin_url: str, login: str) -> str:
    """A login in the reader role with a fresh password, and the URL it connects with. Roles are
    shared by every database on the server; the grants that decide what it reads are per world."""
    from fi.alk.harness.mcp_servers import READER_ROLE

    password = secrets.token_urlsafe(24)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        exists = admin.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (login,)
        ).fetchone()
        verb = "ALTER" if exists else "CREATE"
        admin.execute(
            sql.SQL(verb + " ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(login), sql.Literal(password)
            )
        )
        admin.execute(
            sql.SQL("GRANT {} TO {}").format(
                sql.Identifier(READER_ROLE), sql.Identifier(login)
            )
        )
    return conninfo.make_conninfo(admin_url, user=login, password=password)


class AttachedServers:
    """The MCP servers attached to one world, each a stdio process, on one event-loop thread."""

    def __init__(
        self, servers: Sequence[Any], *, reader_url: str | None, cwd: Path | None
    ) -> None:
        self._servers = list(servers)
        self._reader_url = reader_url
        self._cwd = cwd
        self.names = {name for server in self._servers for name in server.tool_names()}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop: asyncio.Event | None = None
        self._starting = threading.Lock()
        self._sessions: dict[str, tuple[Any, str]] = {}
        self.definitions: list[Any] = []

    def _parameters(self, server: Any) -> Any:
        from mcp.client.stdio import StdioServerParameters

        from fi.alk.harness.mcp_servers import REGISTRY

        registered = REGISTRY[server.server]
        env = {name: os.environ[name] for name in _SERVER_ENV if name in os.environ}
        args, cwd = list(registered.argv[1:]), self._cwd
        if server.attach.database_reader is not None:
            if not self._reader_url:
                raise RuntimeError(f"{server.id} needs the world's reader role")
            env["WORLD_READER_URL"] = self._reader_url
        if server.attach.directory is not None:
            # Resolved, because the server compares real paths; and its working directory, so a
            # relative path the agent sends lands inside it.
            cwd = (Path(self._cwd or ".") / server.attach.directory).resolve()
            args.append(str(cwd))
        return StdioServerParameters(
            command=registered.argv[0], args=args, env=env, cwd=cwd
        )

    def start(self) -> None:
        # Two first calls at once: the second waits until the servers the first starts are ready.
        with self._starting:
            if self._loop is not None:
                return
            loop = asyncio.new_event_loop()
            ready: asyncio.Future[None] = loop.create_future()
            self._thread = threading.Thread(target=loop.run_forever, daemon=True)
            self._thread.start()
            self._loop = loop
            asyncio.run_coroutine_threadsafe(self._serve(ready), loop)
            try:
                asyncio.run_coroutine_threadsafe(_wait(ready), loop).result(
                    ATTACHED_START_SECONDS
                )
            except BaseException:
                self.close()
                raise

    async def _serve(self, ready: asyncio.Future[None]) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        from fi.alk.harness.releases import ToolDefinition

        self._stop = asyncio.Event()
        try:
            async with AsyncExitStack() as stack:
                for server in self._servers:
                    read, write = await stack.enter_async_context(
                        stdio_client(self._parameters(server))
                    )
                    session = await stack.enter_async_context(
                        ClientSession(read, write)
                    )
                    await session.initialize()
                    offered = {
                        tool.name: tool for tool in (await session.list_tools()).tools
                    }
                    if missing := sorted(set(server.tools) - set(offered)):
                        raise RuntimeError(f"{server.id} offers no {', '.join(missing)}")
                    for tool in server.tools:
                        name = f"{server.id}__{tool}"
                        self._sessions[name] = (session, tool)
                        hints = offered[tool].annotations
                        self.definitions.append(
                            ToolDefinition(
                                name=name,
                                description=offered[tool].description or tool,
                                parameters=offered[tool].inputSchema,
                                # MCP's default is a tool that may write; only a declared
                                # read-only tool is safe to treat as changing nothing.
                                mutates_state=not (
                                    hints is not None and hints.readOnlyHint
                                ),
                            )
                        )
                ready.set_result(None)
                await self._stop.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                raise

    def is_sql_query(self, name: str) -> bool:
        """Whether ``name`` is the ``query`` tool of an attached built-in ``sql`` server."""
        return any(
            server.server == "sql" and name == f"{server.id}__query"
            for server in self._servers
        )

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        self.start()
        assert self._loop is not None
        session, tool = self._sessions[name]
        result = asyncio.run_coroutine_threadsafe(
            session.call_tool(
                tool,
                arguments,
                read_timeout_seconds=timedelta(seconds=ATTACHED_CALL_SECONDS),
            ),
            self._loop,
        ).result(ATTACHED_CALL_SECONDS + 5)
        text = "\n".join(
            part.text for part in result.content if getattr(part, "type", "") == "text"
        )
        if result.isError:
            # Attached MCP servers report every failure (DB outage, malformed SQL, server
            # error) through one `isError` flag without distinguishing world rules. Raising
            # RuntimeError records a fault rather than a `WORLD_RULE` refusal so `answered()`
            # never counts a broken query or database error as an answer.
            raise RuntimeError(text or f"{name} failed")
        if result.structuredContent is not None:
            return result.structuredContent
        try:
            return json.loads(text)
        except ValueError:
            return text

    def close(self) -> None:
        loop, stop, thread = self._loop, self._stop, self._thread
        if loop is None:
            return
        if stop is not None:
            loop.call_soon_threadsafe(stop.set)
        # Give the servers' exit stacks a moment to terminate their processes, then stop.
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.5), loop).result(5)
        loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(5)
        if not loop.is_running():
            loop.close()
        self._loop, self._thread = None, None


async def _wait(future: asyncio.Future[None]) -> None:
    await future


def reads_database(servers: Sequence[Any]) -> bool:
    return any(server.attach.database_reader is not None for server in servers)


def attach_servers(
    servers: Sequence[Any], reader_url: str | None, *, cwd: Path | None = None
) -> AttachedServers | None:
    """The world's attached servers. `reader_url` is its reader login, which whoever holds the
    database's admin makes (the harness for a run, a proof for itself): no login that runs the
    world's own calls can make one. A world whose servers read no database has none."""
    if not servers:
        return None
    return AttachedServers(servers, reader_url=reader_url, cwd=cwd)


class WorldTools:
    """One world's tools: the release's handlers on its PostgreSQL database, through a binding
    (`None` is canonical)."""

    def __init__(
        self,
        handlers: dict[str, tuple[str, CodeType]],
        environment_tools: Sequence[Any],
        database_url: str,
        *,
        binding: Any = None,
        attached: AttachedServers | None = None,
        traced: bool = True,
    ) -> None:
        self.handlers = handlers
        self.environment_tools = list(environment_tools)
        self.database_url = database_url
        # False beside a world's door, which alone may write the call log there and records each call itself.
        self.traced = traced
        self.binding = binding
        self.attached = attached

    def tools(self) -> list[Any]:
        """What the agent can call: under a `tool_routed` binding its own tools, as the binding
        records them (each call is routed to the environment's); otherwise the release's tools
        and the attached servers'."""
        if self.binding is not None and (
            str(getattr(self.binding.mode, "value", self.binding.mode)) == "tool_routed"
        ):
            return list(self.binding.agent_tools)
        return self._served()

    def _served(self) -> list[Any]:
        """The environment's own tools and the attached servers', in the world's vocabulary."""
        if self.attached is None or not self.attached.names:
            return list(self.environment_tools)
        self.attached.start()
        return [*self.environment_tools, *self.attached.definitions]

    def close(self) -> None:
        if self.attached is not None:
            self.attached.close()

    def call(
        self,
        agent_tool: str,
        arguments: Any,
        *,
        provider_call_id: str | None = None,
        tool_call_id: str | None = None,
        call_execution_id: str | None = None,
        remember: bool = False,
        result_limit: int | None = None,
    ) -> BoundResult:
        """Run one agent call and record its trace rows; never raises for the world's sake.

        The call's writes and its trace rows commit in one transaction, so a write the world keeps
        always has its record. A call whose writes are undone still leaves its rows: its effect
        runs in a savepoint rolled back on its own. With ``result_limit``, a rendered success
        too long for the provider rolls back as an environment fault. With ``remember`` (a
        provider's operation id in ``tool_call_id``) the outcome is stored in that transaction
        too, and a repeat delivery gets the stored outcome without running or tracing it again."""
        try:
            with (
                psycopg.connect(
                    self.database_url,
                    options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS}",
                ) as connection,
                connection.transaction(),
            ):
                # Calls to one world take turns. Two at once would each check a slot free and
                # both book it; the lock lasts until this call commits or rolls back. Holding
                # it also makes a remembered operation's lookup and its first run one step.
                connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()))"
                )
                remembered = remember and provider_call_id and tool_call_id
                if remembered:
                    stored = connection.execute(
                        "SELECT response FROM _alk_tool_responses "
                        "WHERE provider_call_id = %s AND tool_call_id = %s",
                        (provider_call_id, tool_call_id),
                    ).fetchone()
                    if stored is not None:
                        return BoundResult(**_stored(stored[0]))
                with connection.transaction() as effect:
                    outcome = run_bound_call(
                        self.binding,
                        agent_tool,
                        arguments,
                        run_operation=lambda tool, values: self._run(
                            connection, tool, values
                        ),
                        environment_tools=self._tools_for(agent_tool),
                    )
                    if (
                        result_limit is not None
                        and outcome.status == "ok"
                        and len(outcome.content) > result_limit
                    ):
                        error = f"the result exceeded the {result_limit:,} character limit"
                        for operation in outcome.operations:
                            operation.result = None
                            operation.status, operation.error = "fault", error
                        outcome = BoundResult(
                            "fault", error, error=error, operations=outcome.operations
                        )
                        raise psycopg.Rollback(effect)
                    if outcome.status != "ok" and not any(
                        operation.keep_writes for operation in outcome.operations
                    ):
                        raise psycopg.Rollback(effect)
                if self.traced:
                    self._trace(
                        connection,
                        outcome,
                        agent_tool,
                        arguments,
                        provider_call_id,
                        tool_call_id,
                        call_execution_id,
                    )
                if remembered:
                    connection.execute(
                        "INSERT INTO _alk_tool_responses "
                        "(provider_call_id, tool_call_id, response, at) "
                        "VALUES (%s, %s, %s, %s)",
                        (
                            provider_call_id,
                            tool_call_id,
                            json.dumps(
                                {
                                    "status": outcome.status,
                                    "content": outcome.content,
                                    "result": outcome.result,
                                    "error": outcome.error,
                                },
                                default=str,
                            ),
                            time.time(),
                        ),
                    )
        except Exception as exc:  # noqa: BLE001 - the world database itself failed
            # Nothing the call wrote stands, its record included; the failure is recorded on
            # its own, and when even that cannot be written the trial is marked unmeasured.
            outcome = BoundResult(
                status="fault",
                content="",
                result=None,
                error=f"{type(exc).__name__}: {exc}",
                operations=[],
            )
            self._trace_apart(
                outcome,
                agent_tool,
                arguments,
                provider_call_id,
                tool_call_id,
                call_execution_id,
            )
        return outcome

    def _tools_for(self, agent_tool: str) -> list[Any]:
        # Attached servers start only when a call needs them, so a proof attempt or a provider
        # call that never touches them never spawns them. Under a `tool_routed` binding the call
        # needs them when its entry's steps do, whatever the agent calls its tool.
        if self.attached is not None and self.attached.names & self._targets(
            agent_tool
        ):
            return self._served()
        return self.environment_tools

    def _targets(self, agent_tool: str) -> set[str]:
        """The environment tools one agent call runs: the binding entry's steps, or the tool."""
        for entry in getattr(self.binding, "tools", None) or []:
            if entry.agent_tool == agent_tool:
                return {step.tool for step in getattr(entry, "steps", None) or []}
        return {agent_tool}

    def _run(
        self, connection: psycopg.Connection, tool: str, arguments: dict[str, Any]
    ) -> Any:
        if self.attached is not None and tool in self.attached.names:
            if (
                isinstance(connection, psycopg.Connection)
                and self.attached.is_sql_query(tool)
                and isinstance(arguments.get("sql"), str)
            ):
                from fi.alk.harness.mcp_servers import READER_ROLE
                from fi.alk.harness.mcp_servers.sql import query_on_connection

                try:
                    return query_on_connection(
                        connection, arguments["sql"], reader_role=READER_ROLE
                    )
                except Exception as exc:  # noqa: BLE001 - attached SQL failures are faults
                    raise RuntimeError(str(exc) or f"{tool} failed") from exc
            return self.attached.call(tool, arguments)
        source, code = self.handlers[tool]
        if (mode := isolation_mode()) is not None:
            return run_handler(source, tool, dict(arguments), Db(connection), mode=mode)
        namespace: dict[str, Any] = {
            "__builtins__": guarded_builtins(allowed=HANDLER_ALLOWED_IMPORTS),
            "ToolError": ToolError,
            "json": json,
        }
        with track_interrupt() as interrupted:
            try:
                exec(code, namespace)  # noqa: S102 - sealed release handlers only
                return namespace["handle"](dict(arguments), Db(connection))
            except (SystemExit, KeyboardInterrupt, GeneratorExit) as exc:
                if should_propagate_authored_exception(exc, interrupted=interrupted()):
                    raise
                raise RuntimeError(f"{type(exc).__name__}: {exc}") from exc

    def _mutates_state(self, tool_name: str) -> bool:
        """Whether `tool_name` declares `mutates_state`; unknown tools default to True (write)."""
        for tool in self.environment_tools:
            if getattr(tool, "name", None) == tool_name:
                return bool(getattr(tool, "mutates_state", True))
        if self.attached is not None:
            for tool in self.attached.definitions:
                if getattr(tool, "name", None) == tool_name:
                    return bool(getattr(tool, "mutates_state", True))
        return True

    def _trace(
        self,
        connection: psycopg.Connection,
        outcome: BoundResult,
        agent_tool: str,
        arguments: Any,
        provider_call_id: str | None,
        tool_call_id: str | None,
        call_execution_id: str | None = None,
    ) -> None:
        ok = outcome.status == "ok"
        active_call_id = (
            call_execution_id.strip()
            if isinstance(call_execution_id, str) and call_execution_id.strip()
            else None
        )
        steps = [
            (operation.tool, operation.arguments, operation.result, operation.error)
            for operation in outcome.operations
        ] or [(agent_tool, arguments, outcome.result, outcome.error)]
        cursor = connection.execute("SELECT * FROM _alk_tool_trace LIMIT 0")
        # A world seeded before outcomes were logged has no column for one.
        logged = {one.name for one in cursor.description}
        for name, step_arguments, result, error in steps:
            row = {
                "name": name,
                "arguments": json.dumps(step_arguments, default=str),
                "result": json.dumps(result if ok else None, default=str),
                "ok": ok,
                "error": "" if ok else (outcome.error or error or ""),
                "at": time.time(),
                "agent_tool": agent_tool,
                "provider_call_id": provider_call_id,
                "tool_call_id": tool_call_id,
                "status": outcome.status,
            }
            if "call_execution_id" in logged:
                row["call_execution_id"] = active_call_id
            if "outcome" in logged:
                row["outcome"] = _OUTCOMES.get(outcome.status, "faulted")
            if "effect" in logged:
                row["effect"] = "write" if self._mutates_state(name) else "read"
            if "refusal_code" in logged and outcome.status == "refused":
                # The handler's own refusal, which `checks.answered` counts as an answer.
                row["refusal_code"] = WORLD_RULE
            connection.execute(
                f"INSERT INTO _alk_tool_trace ({', '.join(row)}) "  # noqa: S608 - fixed columns
                f"VALUES ({', '.join(['%s'] * len(row))})",
                list(row.values()),
            )

    def _trace_apart(
        self,
        outcome: BoundResult,
        agent_tool: str,
        arguments: Any,
        provider_call_id: str | None,
        tool_call_id: str | None,
        call_execution_id: str | None = None,
    ) -> None:
        """Record a call whose transaction failed. Its rows failing too would leave a trace that
        reads as complete without it, so a durable mark (`TRACE_FAILURES_TABLE`) says the trace
        is not the whole record; the agent's answer never changes for it."""
        if not self.traced:
            return
        active_call_id = (
            call_execution_id.strip()
            if isinstance(call_execution_id, str) and call_execution_id.strip()
            else None
        )
        try:
            with psycopg.connect(self.database_url, autocommit=True) as connection:
                self._trace(
                    connection,
                    outcome,
                    agent_tool,
                    arguments,
                    provider_call_id,
                    tool_call_id,
                    active_call_id,
                )
            return
        except Exception as exc:  # noqa: BLE001 - marked below instead
            failure = type(exc).__name__
        try:
            with psycopg.connect(self.database_url, autocommit=True) as connection:
                if connection.execute(
                    "SELECT to_regclass(%s) IS NULL", (TRACE_FAILURES_TABLE,)
                ).fetchone()[0]:
                    connection.execute(TRACE_FAILURES_SQL)
                failure_columns = {
                    col.name
                    for col in connection.execute(
                        f"SELECT * FROM {TRACE_FAILURES_TABLE} LIMIT 0"
                    ).description
                    or ()
                }
                failure_row: dict[str, Any] = {
                    "agent_tool": agent_tool,
                    "provider_call_id": provider_call_id,
                    "tool_call_id": tool_call_id,
                    "error": failure,
                    "at": time.time(),
                }
                if "call_execution_id" in failure_columns:
                    failure_row["call_execution_id"] = active_call_id
                connection.execute(
                    f"INSERT INTO {TRACE_FAILURES_TABLE} ({', '.join(failure_row)}) "  # noqa: S608 - fixed columns
                    f"VALUES ({', '.join(['%s'] * len(failure_row))})",
                    list(failure_row.values()),
                )
        except Exception:  # noqa: BLE001, S110 - the database is out of reach: nothing durable is left
            pass


def _stored(response: Any) -> dict[str, Any]:
    """A remembered outcome as `BoundResult` fields."""
    stored = json.loads(response) if isinstance(response, str) else dict(response)
    return {
        "status": str(stored.get("status") or "fault"),
        "content": str(stored.get("content") or ""),
        "result": stored.get("result"),
        "error": str(stored.get("error") or ""),
    }
