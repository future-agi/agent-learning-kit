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
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Callable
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


logger = logging.getLogger(__name__)


def _append_mcp_trace(trace_path: Path, record: dict[str, Any]) -> None:
    try:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        with trace_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    except OSError as exc:
        logger.debug("world_mcp_trace_append_failed: %s", type(exc).__name__)


def build_app(
    world: WorldTools,
    *,
    trace_path: Path | None = None,
    on_tool_call: Callable[[dict[str, Any]], None] | None = None,
) -> Starlette:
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
        started_at = time.time()
        started_mono = time.monotonic()
        outcome = await anyio.to_thread.run_sync(lambda: world.call(name, arguments))
        ended_at = time.time()
        latency_ms = max(0, int(round((time.monotonic() - started_mono) * 1000.0)))
        ok = outcome.status == "ok"
        if trace_path is not None or on_tool_call is not None:
            record = {
                "name": name,
                "arguments": arguments,
                "output": outcome.content if ok else None,
                "error": None if ok else (outcome.error or outcome.status),
                "is_error": not ok,
                "at": started_at,
                "ended_at": ended_at,
                "latency_ms": latency_ms,
                "source": "mcp",
            }
            if trace_path is not None:
                await anyio.to_thread.run_sync(_append_mcp_trace, trace_path, record)
            if on_tool_call is not None:
                with contextlib.suppress(Exception):
                    on_tool_call(record)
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
    world = WorldTools(
        load_handlers(here / "tools.json", here / "handlers"),
        load_tools(here),
        database_url,
        binding=load_agent_binding(binding_file) if binding_file.is_file() else None,
        attached=attach_servers(
            load_servers(here), os.environ.get("WORLD_READER_DATABASE_URL"), cwd=here
        ),
    )
    raw_trace = os.environ.get("HARNESS_TOOL_TRACE", "").strip()
    trace_path = Path(raw_trace) if raw_trace else None
    uvicorn.run(
        build_app(world, trace_path=trace_path),
        host="0.0.0.0",  # the world's own port, reached from inside the sandbox
        port=int(os.environ["PORT"]),
        log_level="warning",
    )


if __name__ == "__main__":
    main()
