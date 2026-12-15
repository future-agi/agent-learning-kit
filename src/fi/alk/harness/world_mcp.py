"""The MCP endpoint a composed release bundle serves once per world (`environment-releases.md` §6.4).

`/mcp` is stateless Streamable HTTP with JSON responses: `tools/list` is what the bundle's binding
lets the agent call (the release's tools plus its attached servers' for a canonical agent; the
agent's own tools under a `tool_routed` binding, `world_tools.WorldTools.tools`), and `tools/call`
runs one call through `WorldTools.call` and the binding, so an MCP agent, ours or a customer's,
reaches exactly the tools, transactions and trace rows a webhook agent does. `GET /healthz`
answers once the process serves.

It runs from the bundle's tool-server directory (`tools.json`, `servers.json`, `handlers/`,
`binding.json`) on the ALK interpreter, and restarts on every lease, so attached servers never
carry state into the next scenario.

    PORT=8090 DATABASE_URL=postgresql://... python -m fi.alk.harness.world_mcp

Beside a world's door (`ALK_WORLD_DOOR_URL`) only the door's role may write the call log, so each call goes through
the door, which records it, and this process writes no trace row of its own.
"""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from fi.alk.harness.release_tool_server import BINDING_FILE
from fi.alk.harness.world_door import (
    CALL_EXECUTION_ID_HEADER,
    read_call_execution_id_file,
)
from fi.alk.harness.world_tools import WorldTools, attach_servers, load_handlers

MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
_CALL_EXECUTION_HEADER_BYTES = CALL_EXECUTION_ID_HEADER.lower().encode("ascii")
_CALL_EXECUTION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "world_mcp_call_execution_id", default=None
)


def _header_call_execution_id(scope: Scope) -> str | None:
    for raw_name, raw_value in scope.get("headers") or ():
        if raw_name.lower() == _CALL_EXECUTION_HEADER_BYTES:
            decoded = raw_value.decode("latin-1").strip()
            if decoded:
                return decoded
    return None


class _Endpoint:
    def __init__(self, manager: StreamableHTTPSessionManager) -> None:
        self._manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        token = _CALL_EXECUTION_ID.set(_header_call_execution_id(scope))
        try:
            await self._manager.handle_request(scope, receive, send)
        finally:
            _CALL_EXECUTION_ID.reset(token)


def _accepts_call_execution_id(func: Any) -> bool:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return "call_execution_id" in params or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _request_context_call_execution_id(server: Server[Any, Any]) -> str | None:
    try:
        request = server.request_context.request
    except LookupError:
        return None
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    value = headers.get(CALL_EXECUTION_ID_HEADER)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _through_door(world: WorldTools) -> Any:
    """`world.call` with the world's door in front of it, for a world whose call log only the door may write
    (`world_roles.DOOR_TABLE_RIGHTS`): the door is asked before each call and told what came of it, so its rules
    and this trial's faults apply and it records the call, as for a tool the agent runs in its own process
    (`in_process_door_bootstrap`, whose two requests these are). Unlike there, a door out of reach stops the call:
    nothing else here would record it. The address is `ALK_WORLD_DOOR_URL`."""
    from fi.alk.harness import in_process_door_bootstrap as door
    from fi.alk.harness.bindings import BoundResult

    def held(why: str) -> BoundResult:
        return BoundResult(
            status="fault", content="", result=None, error=why, operations=[]
        )

    pass_world_call_id = _accepts_call_execution_id(world.call)

    def call(
        name: str,
        arguments: dict[str, Any],
        *,
        call_execution_id: str | None = None,
    ) -> Any:
        decision = door._post("/begin", {"name": name, "arguments": arguments})
        if decision is None:
            # This process writes no trace row of its own here, so a call the door can't record is not run.
            return held("the world's door is out of reach, so the call was not run")
        if decision.get("run") is False:
            return held(str(door._held(decision)))
        if pass_world_call_id:
            outcome = world.call(name, arguments, call_execution_id=call_execution_id)
        else:
            outcome = world.call(name, arguments)
        ok = outcome.status == "ok"
        if call_id := str(decision.get("id") or ""):
            told = (
                {"result": outcome.result}
                if ok
                else {"error": outcome.error or outcome.status}
            )
            answer = door._post("/end", {"id": call_id, "ok": ok, **told})
            if answer is not None and answer.get("lost"):
                return held("the request timed out")
        return outcome

    return call


def build_app(world: WorldTools, *, through_door: bool = False) -> Starlette:
    server: Server[Any, Any] = Server("world")
    call = _through_door(world) if through_door else world.call
    pass_call_execution_id = _accepts_call_execution_id(call)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=tool.name,
                description=tool.description,
                inputSchema=tool.parameters,
            )
            for tool in await anyio.to_thread.run_sync(world.tools)
        ]

    # Arguments are not validated here: every call, malformed or not, has to reach WorldTools so
    # the refusal is answered by the environment and recorded like any other call.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        call_execution_id = (
            _request_context_call_execution_id(server)
            or _CALL_EXECUTION_ID.get()
            or read_call_execution_id_file()
        )
        if pass_call_execution_id:
            outcome = await anyio.to_thread.run_sync(
                lambda: call(name, arguments, call_execution_id=call_execution_id)
            )
        else:
            outcome = await anyio.to_thread.run_sync(lambda: call(name, arguments))
        ok = outcome.status == "ok"
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=outcome.content if ok else (outcome.error or outcome.status),
                )
            ],
            isError=not ok,
        )

    manager = StreamableHTTPSessionManager(
        app=server, stateless=True, json_response=True
    )

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with manager.run():
            try:
                yield
            finally:
                await anyio.to_thread.run_sync(world.close)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route(MCP_PATH, endpoint=_Endpoint(manager)),
            Route(HEALTH_PATH, endpoint=health),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    import uvicorn

    from fi.alk.harness.releases import load_agent_binding, load_servers, load_tools

    here = Path.cwd()
    binding_file = here / BINDING_FILE
    database_url = os.environ["DATABASE_URL"]
    through_door = bool(os.environ.get("ALK_WORLD_DOOR_URL"))
    world = WorldTools(
        load_handlers(here / "tools.json", here / "handlers"),
        load_tools(here),
        database_url,
        binding=load_agent_binding(binding_file) if binding_file.is_file() else None,
        attached=attach_servers(
            load_servers(here), os.environ.get("WORLD_READER_DATABASE_URL"), cwd=here
        ),
        traced=not through_door,
    )
    uvicorn.run(
        build_app(world, through_door=through_door),
        host="0.0.0.0",  # the world's own port, reached from inside the sandbox
        port=int(os.environ["PORT"]),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
