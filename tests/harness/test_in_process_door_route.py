"""Routed tools: an agent's in-process tools answered by a prebuilt world's MCP endpoint, through its binding, when
the agent runs on an environment it was not built for and its own backend is not there."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any

import pytest

from fi.alk.harness import in_process_door_bootstrap as bootstrap


@dataclass
class _Outcome:
    status: str
    content: str = ""
    error: str = ""


class _World:
    """What world_mcp needs of WorldTools: the calls it was given, and an answer per tool."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def tools(self) -> list[Any]:
        return []

    def call(self, name: str, arguments: dict[str, Any]) -> _Outcome:
        self.calls.append((name, arguments))
        if name == "lookup_order":
            return _Outcome("ok", json.dumps({"order_id": arguments.get("order_id"), "status": "shipped"}))
        return _Outcome("refused", error=f"{name}: the order was not found")

    def close(self) -> None:
        pass


@pytest.fixture()
def world_mcp(monkeypatch):
    import uvicorn

    from fi.alk.harness.world_mcp import build_app

    world = _World()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(build_app(world), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    monkeypatch.setattr(bootstrap, "URL", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
    yield world
    server.should_exit = True
    thread.join(timeout=10)


def test_a_claude_agent_sdk_tool_is_answered_by_the_world_and_its_own_body_never_runs(world_mcp, monkeypatch):
    monkeypatch.setattr(bootstrap, "FRAMEWORK", "claude_agent_sdk")
    ran = []

    async def lookup_order(args: dict[str, Any]) -> dict[str, Any]:
        ran.append(args)  # the customer's own backend call, which is not in this world
        return {"content": [{"type": "text", "text": "from the real backend"}]}

    routed = bootstrap.door("lookup_order")(lookup_order)
    answer = asyncio.run(routed({"order_id": "W1001", "postal_code": "94107"}))

    assert ran == []
    assert world_mcp.calls == [("lookup_order", {"order_id": "W1001", "postal_code": "94107"})]
    assert "is_error" not in answer
    assert json.loads(answer["content"][0]["text"]) == {"order_id": "W1001", "status": "shipped"}


def test_a_claude_agent_sdk_tool_the_world_refuses_is_an_error_result_the_model_reads(world_mcp, monkeypatch):
    monkeypatch.setattr(bootstrap, "FRAMEWORK", "claude_agent_sdk")

    async def start_return(args: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("the customer's backend is never called")

    answer = asyncio.run(bootstrap.door("start_return")(start_return)({"order_id": "W404"}))
    assert answer["is_error"] is True
    assert "the order was not found" in answer["content"][0]["text"]


def test_a_plain_function_tool_gets_the_worlds_answer_as_a_value_and_a_refusal_raises(world_mcp, monkeypatch):
    monkeypatch.setattr(bootstrap, "FRAMEWORK", "")

    def lookup_order(order_id: str, postal_code: str) -> dict[str, Any]:
        raise AssertionError("the customer's backend is never called")

    routed = bootstrap.door("lookup_order")(lookup_order)
    assert routed("W1001", postal_code="94107") == {"order_id": "W1001", "status": "shipped"}
    assert world_mcp.calls[-1] == ("lookup_order", {"order_id": "W1001", "postal_code": "94107"})

    def start_return(order_id: str) -> dict[str, Any]:
        raise AssertionError("the customer's backend is never called")

    with pytest.raises(bootstrap.ToolRefused, match="the order was not found"):
        bootstrap.door("start_return")(start_return)("W404")


def test_a_world_out_of_reach_is_the_tools_error_never_the_customers_backend(monkeypatch):
    monkeypatch.setattr(bootstrap, "URL", "http://127.0.0.1:1")
    monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
    monkeypatch.setattr(bootstrap, "FRAMEWORK", "claude_agent_sdk")

    async def lookup_order(args: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("the customer's backend is never called")

    answer = asyncio.run(bootstrap.door("lookup_order")(lookup_order)({"order_id": "W1"}))
    assert answer["is_error"] is True and "unavailable" in answer["content"][0]["text"]


def test_without_route_the_door_still_lets_the_tool_run(monkeypatch):
    monkeypatch.setattr(bootstrap, "URL", "http://127.0.0.1:1")
    monkeypatch.setattr(bootstrap, "ROUTE", "")

    def lookup_order(order_id: str) -> str:
        return "ran"

    assert bootstrap.door("lookup_order")(lookup_order)("W1") == "ran"


def test_a_streaming_tool_is_refused_in_route_mode_and_its_body_never_runs(monkeypatch):
    monkeypatch.setattr(bootstrap, "URL", "http://127.0.0.1:1")
    monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
    ran = []

    def stream_orders(customer_id: str):
        ran.append(customer_id)
        yield "from the real backend"

    async def stream_async(customer_id: str):
        ran.append(customer_id)
        yield "from the real backend"

    with pytest.raises(bootstrap.ToolRefused, match="streams its answer"):
        list(bootstrap.door("stream_orders")(stream_orders)("C1"))

    async def drain():
        return [item async for item in bootstrap.door("stream_async")(stream_async)("C1")]

    with pytest.raises(bootstrap.ToolRefused, match="streams its answer"):
        asyncio.run(drain())
    assert ran == []
