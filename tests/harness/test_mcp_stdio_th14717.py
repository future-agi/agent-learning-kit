"""Regression tests for TH-14717: stdio MCP server stand-in & runtime-validation wiring.

Covers:
1. Exact `.mcp.json` (`npx -y @modelcontextprotocol/server-slack` with `${SLACK_BOT_TOKEN}`,
   `${SLACK_TEAM_ID}`) + a LangGraph `MultiServerMCPClient` agent whose code names zero
   `slack_*` tools: the world stand-in (`world_mcp_stdio.py`) launches instead of `npx`
   and lists/routes the world's tools.
2. Runtime validation (`bundle_author_v2.author_bundle_v2` + `process_runtime.spawn_source_process`
   under `runtime-validation-*/build/agent`) wiring `plan_stdio_servers`, `ALK_MCP_STDIO_PLAN`,
   `ALK_WORLD_MCP_URL`, and `world-mcp` so `npx` never launches during runtime validation.
3. Wider stdio-MCP shapes: `uvx`, `python -m`, `node`, `SLACK_MCP_COMMAND`/env, multiple servers,
   and `mcp__x__y` prefixed vs runtime-discovered tools.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import process_runtime as pr
from fi.alk.harness import world_mcp_stdio
from fi.alk.harness.bundle_author_v2 import author_bundle_v2
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.mcp_stdio_plan import (
    STDIO_PLAN_ENV,
    WORLD_MCP_URL_ENV,
    is_stdio,
    plan_stdio_servers,
    rewrite_config,
    server_modules,
    server_only_environment,
)

STAND_IN = Path(world_mcp_stdio.__file__)

EXACT_SLACK_MCP_CONFIG: dict[str, Any] = {
    "mcpServers": {
        "slack": {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-slack"],
            "env": {
                "SLACK_BOT_TOKEN": "${SLACK_BOT_TOKEN}",
                "SLACK_TEAM_ID": "${SLACK_TEAM_ID}",
            },
        }
    }
}

LANGGRAPH_MULTI_SERVER_AGENT = '''"""LangGraph MultiServerMCPClient agent that discovers Slack tools at runtime."""

import json
from pathlib import Path
from langchain_mcp_adapters.client import MultiServerMCPClient


async def load_tools():
    config = json.loads((Path(__file__).parent / ".mcp.json").read_text(encoding="utf-8"))
    client = MultiServerMCPClient(config["mcpServers"])
    return await client.get_tools()
'''


@dataclass
class _Tool:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )


@dataclass
class _Outcome:
    status: str
    content: str = ""
    error: str = ""


class _SlackWorld:
    """Minimal `WorldTools` stand-in exposing Slack tools (discovered dynamically by the agent)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def tools(self) -> list[_Tool]:
        return [
            _Tool("slack_list_channels", "List Slack channels"),
            _Tool("slack_post_message", "Post a message to a Slack channel"),
        ]

    def call(self, name: str, arguments: dict[str, Any]) -> _Outcome:
        if name in {"slack_list_channels", "slack_post_message"}:
            outcome = _Outcome("ok", json.dumps({"tool": name, "arguments": arguments}))
        else:
            outcome = _Outcome("faulted", error=f"no such tool: {name}")
        self.calls.append((name, arguments, outcome.status))
        return outcome

    def close(self) -> None:
        pass


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def slack_world():
    import uvicorn

    from fi.alk.harness.world_mcp import build_app

    state = _SlackWorld()
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(state), host="127.0.0.1", port=port, log_level="warning"
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    state.url = f"http://127.0.0.1:{port}"  # type: ignore[attr-defined]
    yield state
    server.should_exit = True
    thread.join(timeout=5)


def _install_poison_binary(bin_dir: Path, name: str, sentinel: Path) -> Path:
    """Install a fake executable in `bin_dir` that records a sentinel and fails if ever launched."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{sentinel}"\nexit 99\n',
        encoding="utf-8",
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return exe


def _make_job() -> HarnessJob:
    return HarnessJob(
        job_id="th-14717-job",
        run_id="th-14717-run",
        execution="hosted",
        runtime={"isolation": "dedicated_vm"},
        source={"kind": "archive", "archive_artifact_id": "source-id"},
        agent={"connector": "auto", "config": {"name": "slack-langgraph"}},
    )


def _write_langgraph_slack_source(
    root: Path, mcp_config: dict[str, Any] | None = None
) -> Path:
    source = root / "source"
    source.mkdir(parents=True, exist_ok=True)
    (source / "requirements.txt").write_text(
        "langgraph\nlangchain-mcp-adapters\nmcp\n", encoding="utf-8"
    )
    (source / "agent.py").write_text(LANGGRAPH_MULTI_SERVER_AGENT, encoding="utf-8")
    (source / ".mcp.json").write_text(
        json.dumps(mcp_config or EXACT_SLACK_MCP_CONFIG, indent=2), encoding="utf-8"
    )
    return source


def _write_authoring_dir(root: Path, *, command: list[str] | None = None) -> Path:
    authoring = root / "authoring"
    authoring.mkdir(parents=True, exist_ok=True)
    contract = {
        "schema_version": "agent_contract.v1",
        "modality": "chat",
        "runtime": {
            "language": "python",
            "command": command or ["python", "agent.py"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        },
        "tools": [],
        "tool_entrypoints": [],
    }
    (authoring / "contract.json").write_text(
        json.dumps(contract, indent=2), encoding="utf-8"
    )
    return authoring


# --- 1. Exact Slack npx .mcp.json + LangGraph MultiServerMCPClient (zero slack_* in code) ---------------------------


def test_exact_slack_npx_mcp_json_plans_standin_when_code_names_zero_tools(
    tmp_path: Path,
) -> None:
    source = _write_langgraph_slack_source(tmp_path)
    # Code names zero `slack_*` tools; tools are discovered dynamically from the MCP server.
    plan = plan_stdio_servers(source, [], [])
    assert plan is not None
    assert plan.config == ".mcp.json"
    assert "slack" in plan.servers
    assert plan.unreadable == ""
    # Tokens referenced only inside `.mcp.json`'s `env` are server-only and not asked of the agent.
    assert server_only_environment(
        source, ["SLACK_BOT_TOKEN", "SLACK_TEAM_ID", "OPENAI_API_KEY"]
    ) == {"SLACK_BOT_TOKEN", "SLACK_TEAM_ID"}


def test_exact_slack_npx_standin_launches_never_npx_and_lists_world_tools(
    slack_world: _SlackWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    bin_dir = tmp_path / "bin"
    npx_sentinel = tmp_path / "npx-was-invoked.txt"
    _install_poison_binary(bin_dir, "npx", npx_sentinel)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    original_bytes = json.dumps(EXACT_SLACK_MCP_CONFIG, indent=2).encode("utf-8")
    (build_dir / ".mcp.json").write_bytes(original_bytes)
    (build_dir / "agent.py").write_text(LANGGRAPH_MULTI_SERVER_AGENT, encoding="utf-8")

    # Even when the agent code names zero `slack_*` tools, the plan + rewrite swaps `npx` for the stand-in.
    plan = plan_stdio_servers(build_dir, [], [])
    assert plan is not None

    captured: dict[str, Any] = {}
    process = SourceProcess(
        name="agent",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=["python3", "agent.py"],
        environment={
            STDIO_PLAN_ENV: plan.as_environment(),
            WORLD_MCP_URL_ENV: "{{WORLD_MCP_URL}}",
        },
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["cwd"] = Path(cwd)
        captured["env"] = dict(env)

        class _Handle:
            pid = 1

        return _Handle()

    ports = pr.PortPlan(
        ordinals={"agent": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / "w0" / "agent",
        world_index=0,
        port_plan=ports,
        configuration_addresses={"WORLD_MCP_URL": slack_world.url},
        secret_values={},
        secret_purposes={},
        runner=runner,
    )

    # Shared build tree stays untouched; spawned runtime copy is rewritten to world_mcp_stdio.py.
    assert (build_dir / ".mcp.json").read_bytes() == original_bytes
    assert STDIO_PLAN_ENV not in captured["env"]
    assert WORLD_MCP_URL_ENV not in captured["env"]

    rewritten = json.loads((captured["cwd"] / ".mcp.json").read_text(encoding="utf-8"))
    slack_entry = rewritten["mcpServers"]["slack"]
    assert Path(slack_entry["command"]).name.startswith("python")
    assert slack_entry["args"][0] == "-I"
    assert Path(slack_entry["args"][1]).name == "world_mcp_stdio.py"
    assert "npx" not in slack_entry["command"]

    # Launch the rewritten `.mcp.json` entry with the real MCP stdio client (simulating MultiServerMCPClient).
    async def exercise_client() -> tuple[str, list[str], Any]:
        params = StdioServerParameters(
            command=slack_entry["command"],
            args=slack_entry["args"],
            env=slack_entry["env"],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                listed = await session.list_tools()
                result = await session.call_tool(
                    "slack_post_message",
                    {"channel_id": "C123", "text": "hello from world"},
                )
                return (
                    init.model_dump(by_alias=True)["serverInfo"]["name"],
                    sorted(tool.name for tool in listed.tools),
                    result,
                )

    server_name, tool_names, call_result = asyncio.run(exercise_client())
    assert not npx_sentinel.exists(), (
        "npx must never be launched when stand-in is wired"
    )
    assert server_name == "slack"
    assert tool_names == ["slack_list_channels", "slack_post_message"]
    assert call_result.isError is False
    assert slack_world.calls == [
        ("slack_post_message", {"channel_id": "C123", "text": "hello from world"}, "ok")
    ]


# --- 2. Runtime validation (`bundle_author_v2` + `runtime-validation-*/build/agent`) ---------------------------------


def test_bundle_author_v2_and_runtime_validation_rewrite_mcp_json_without_npx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    bin_dir = tmp_path / "bin"
    npx_sentinel = tmp_path / "author-rv-npx.txt"
    _install_poison_binary(bin_dir, "npx", npx_sentinel)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    rv_work = tmp_path / "work" / "runtime-validation-author"
    source = _write_langgraph_slack_source(tmp_path)
    authoring = _write_authoring_dir(tmp_path)
    bundle = author_bundle_v2(
        source=source,
        job=_make_job(),
        authoring=authoring,
        output=rv_work / "bundle",
        include_scenarios=False,
    )
    control = next(
        p for p in bundle.processes if p.name == bundle.runtime.control_service
    )

    build_agent = rv_work / "build" / "agent"
    build_agent.mkdir(parents=True)
    (build_agent / ".mcp.json").write_text(
        json.dumps(EXACT_SLACK_MCP_CONFIG, indent=2), encoding="utf-8"
    )
    (build_agent / "agent.py").write_text(
        LANGGRAPH_MULTI_SERVER_AGENT, encoding="utf-8"
    )

    captured: dict[str, Any] = {}

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["cwd"] = Path(cwd)
        captured["env"] = dict(env)

        class _Handle:
            pid = 1

        return _Handle()

    ports = pr.PortPlan(
        ordinals={control.name: 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    pr.spawn_source_process(
        control,
        build_dir=build_agent,
        world_dir=rv_work / "worlds" / "w0" / control.name,
        world_index=0,
        port_plan=ports,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=runner,
    )

    rewritten = json.loads((captured["cwd"] / ".mcp.json").read_text(encoding="utf-8"))
    slack_entry = rewritten["mcpServers"]["slack"]
    assert slack_entry["args"][1].endswith("world_mcp_stdio.py")
    assert slack_entry["env"].get("ALK_MCP_STDIO_VALIDATION") == "1"

    async def exercise_validation_standin() -> str:
        params = StdioServerParameters(
            command=slack_entry["command"],
            args=slack_entry["args"],
            env=slack_entry["env"],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                await session.list_tools()
                return init.model_dump(by_alias=True)["serverInfo"]["name"]

    assert asyncio.run(exercise_validation_standin()) == "slack"
    assert not npx_sentinel.exists()


def test_runtime_validation_build_agent_rewrites_mcp_json_so_npx_never_launches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    npx_sentinel = tmp_path / "runtime-validation-npx.txt"
    _install_poison_binary(bin_dir, "npx", npx_sentinel)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    rv_work = tmp_path / "work" / "runtime-validation-abc123"
    source = _write_langgraph_slack_source(tmp_path)
    authoring = _write_authoring_dir(tmp_path)
    bundle = author_bundle_v2(
        source=source,
        job=_make_job(),
        authoring=authoring,
        output=rv_work / "bundle",
        include_scenarios=False,
    )
    control = next(
        p for p in bundle.processes if p.name == bundle.runtime.control_service
    )

    # Simulate `/work/runtime-validation-*/build/agent` provisioned by ProcessRuntimeProvider.
    build_agent = rv_work / "build" / "agent"
    build_agent.mkdir(parents=True)
    (build_agent / ".mcp.json").write_text(
        json.dumps(EXACT_SLACK_MCP_CONFIG, indent=2), encoding="utf-8"
    )
    (build_agent / "agent.py").write_text(
        LANGGRAPH_MULTI_SERVER_AGENT, encoding="utf-8"
    )

    captured: dict[str, Any] = {}

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["cwd"] = Path(cwd)
        captured["env"] = dict(env)

        class _Handle:
            pid = 1

        return _Handle()

    ports = pr.PortPlan(
        ordinals={control.name: 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    pr.spawn_source_process(
        control,
        build_dir=build_agent,
        world_dir=rv_work / "worlds" / "w0" / control.name,
        world_index=0,
        port_plan=ports,
        configuration_addresses={"WORLD_MCP_URL": "http://127.0.0.1:19001"},
        secret_values={},
        secret_purposes={},
        runner=runner,
    )

    rewritten = json.loads((captured["cwd"] / ".mcp.json").read_text(encoding="utf-8"))
    assert rewritten["mcpServers"]["slack"]["args"][1].endswith("world_mcp_stdio.py")
    assert not npx_sentinel.exists()


# --- 3. Wider stdio-MCP shapes (follow-up commit in same PR) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("server_name", "entry", "expected_modules"),
    [
        (
            "slack",
            {"command": "uvx", "args": ["mcp-server-slack"]},
            set(),
        ),
        (
            "slack",
            {"command": "python", "args": ["-m", "tools.slack_mcp"]},
            {"tools.slack_mcp"},
        ),
        (
            "slack",
            {"command": "node", "args": ["dist/mcp-server.js"]},
            set(),
        ),
        (
            "slack",
            {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-slack"],
                "env": {
                    "SLACK_MCP_COMMAND": "npx",
                    "SLACK_BOT_TOKEN": "${SLACK_BOT_TOKEN}",
                    "SLACK_TEAM_ID": "${SLACK_TEAM_ID}",
                },
            },
            set(),
        ),
    ],
    ids=["uvx", "python-m", "node", "slack-mcp-command-env"],
)
def test_wider_stdio_mcp_command_shapes_plan_and_rewrite(
    tmp_path: Path,
    server_name: str,
    entry: dict[str, Any],
    expected_modules: set[str],
) -> None:
    assert is_stdio(entry) is True
    assert server_modules(entry) == expected_modules

    folder = tmp_path / "agent"
    folder.mkdir()
    config = {"mcpServers": {server_name: entry}}
    (folder / ".mcp.json").write_text(json.dumps(config), encoding="utf-8")

    plan = plan_stdio_servers(folder, [], [])
    assert plan is not None
    assert server_name in plan.servers

    rewritten = rewrite_config(
        config,
        plan.servers,
        interpreter=sys.executable,
        stand_in=str(STAND_IN),
        world_url="http://127.0.0.1:18080",
    )
    swapped = rewritten["mcpServers"][server_name]
    assert swapped["command"] == sys.executable
    assert swapped["args"] == ["-I", str(STAND_IN)]
    assert swapped["env"][WORLD_MCP_URL_ENV] == "http://127.0.0.1:18080"
    assert swapped["env"]["ALK_MCP_STDIO_SERVER"] == server_name
    assert "SLACK_MCP_COMMAND" not in swapped["env"]
    assert "SLACK_BOT_TOKEN" not in swapped["env"]


def test_slack_mcp_command_env_is_server_only_unless_agent_reads_it(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "agent"
    folder.mkdir()
    (folder / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "slack": {
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-slack"],
                        "env": {
                            "SLACK_MCP_COMMAND": "npx",
                            "SLACK_BOT_TOKEN": "${SLACK_BOT_TOKEN}",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    assert server_only_environment(
        folder, ["SLACK_MCP_COMMAND", "SLACK_BOT_TOKEN", "OPENAI_API_KEY"]
    ) == {"SLACK_MCP_COMMAND", "SLACK_BOT_TOKEN"}
    (folder / "app.py").write_text(
        'import os\ncmd = os.getenv("SLACK_MCP_COMMAND")\n', encoding="utf-8"
    )
    assert server_only_environment(
        folder, ["SLACK_MCP_COMMAND", "SLACK_BOT_TOKEN"]
    ) == {"SLACK_BOT_TOKEN"}


def test_multiple_servers_with_prefixed_and_http_entries(tmp_path: Path) -> None:
    folder = tmp_path / "agent"
    folder.mkdir()
    config = {
        "mcpServers": {
            "slack": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-slack"],
            },
            "crm": {"command": "uvx", "args": ["mcp-server-crm"]},
            "docs": {"type": "http", "url": "http://docs.internal/mcp"},
        }
    }
    (folder / ".mcp.json").write_text(json.dumps(config), encoding="utf-8")

    plan = plan_stdio_servers(
        folder,
        ["mcp__slack__slack_post_message", "mcp__crm__lookup_customer"],
        [],
    )
    assert plan is not None
    assert plan.servers == {
        "slack": {"slack_post_message": "mcp__slack__slack_post_message"},
        "crm": {"lookup_customer": "mcp__crm__lookup_customer"},
    }

    rewritten = rewrite_config(
        config,
        plan.servers,
        interpreter=sys.executable,
        stand_in=str(STAND_IN),
        world_url="http://127.0.0.1:18080",
    )
    assert rewritten["mcpServers"]["docs"] == config["mcpServers"]["docs"]
    assert rewritten["mcpServers"]["slack"]["args"] == ["-I", str(STAND_IN)]
    assert rewritten["mcpServers"]["crm"]["args"] == ["-I", str(STAND_IN)]
    assert json.loads(
        rewritten["mcpServers"]["slack"]["env"]["ALK_MCP_STDIO_TOOLS"]
    ) == {"slack_post_message": "mcp__slack__slack_post_message"}
    assert json.loads(rewritten["mcpServers"]["crm"]["env"]["ALK_MCP_STDIO_TOOLS"]) == {
        "lookup_customer": "mcp__crm__lookup_customer"
    }


def test_standin_routes_both_prefixed_and_runtime_discovered_tools(
    slack_world: _SlackWorld,
) -> None:
    import io

    # Explicit prefixed mapping: agent sees `post_message`, world knows `slack_post_message`.
    prefixed = world_mcp_stdio.StandIn(
        slack_world.url,
        "slack",
        {"post_message": "slack_post_message"},
        io.StringIO(),
        timeout=5,
    )
    listed = prefixed.answer({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert [t["name"] for t in listed["result"]["tools"]] == ["post_message"]
    called = prefixed.answer(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "post_message", "arguments": {"text": "hi"}},
        }
    )
    assert called["result"]["isError"] is False
    assert slack_world.calls[-1] == ("slack_post_message", {"text": "hi"}, "ok")
