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

Beside a world's door it takes the door's two addresses: `DATABASE_URL` is the door's role, which alone may write
the call log, and `WORLD_RECORDS_DATABASE_URL` the world's own, which each call's rows are written with.
"""

from __future__ import annotations

import contextlib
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
from fi.alk.harness.world_tools import WorldTools, attach_servers, load_handlers

MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"


class _Endpoint:
    def __init__(self, manager: StreamableHTTPSessionManager) -> None:
        self._manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._manager.handle_request(scope, receive, send)


def _public_tool_error(error: str) -> str:
    """Strip sibling tool inventories from binding errors so MCP callers never learn other tool names."""
    for marker in ("; this environment has ", "; this agent has "):
        if marker in error:
            return error.split(marker, 1)[0]
    return error


def build_app(world: WorldTools) -> Starlette:
    server: Server[Any, Any] = Server("world")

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
        outcome = await anyio.to_thread.run_sync(lambda: world.call(name, arguments))
        ok = outcome.status == "ok"
        error_text = "" if ok else _public_tool_error(outcome.error or outcome.status)
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text",
                    text=outcome.content if ok else error_text,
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
            Route(f"{MCP_PATH}/", endpoint=_Endpoint(manager)),
            Route(HEALTH_PATH, endpoint=health),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    import uvicorn

    from fi.alk.harness.releases import load_agent_binding, load_servers, load_tools

    here = Path.cwd()
    binding_file = here / BINDING_FILE
    database_url = os.environ.get("DATABASE_URL", "")
    world = WorldTools(
        load_handlers(here / "tools.json", here / "handlers"),
        load_tools(here),
        database_url,
        binding=load_agent_binding(binding_file) if binding_file.is_file() else None,
        attached=attach_servers(
            load_servers(here), os.environ.get("WORLD_READER_DATABASE_URL"), cwd=here
        ),
        records_url=os.environ.get("WORLD_RECORDS_DATABASE_URL") or None,
    )
    uvicorn.run(
        build_app(world),
        host="0.0.0.0",  # the world's own port, reached from inside the sandbox
        port=int(os.environ["PORT"]),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
