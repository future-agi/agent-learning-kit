"""Table-driven regression test for TH-14717: stdio MCP stand-in & runtime validation."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_author_v2 import author_bundle_v2
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.mcp_stdio_plan import (
    STDIO_PLAN_ENV,
    WORLD_MCP_URL_ENV,
    plan_stdio_servers,
)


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


class _World:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def tools(self) -> list[_Tool]:
        return [
            _Tool("slack_list_channels"),
            _Tool("slack_post_message"),
            _Tool("mcp__crm__lookup"),
        ]

    def call(self, name: str, arguments: dict[str, Any]) -> _Outcome:
        outcome = _Outcome("ok", json.dumps({"tool": name, "arguments": arguments}))
        self.calls.append((name, arguments, outcome.status))
        return outcome

    def close(self) -> None:
        pass


@pytest.fixture
def world():
    import uvicorn
    from fi.alk.harness.world_mcp import build_app

    state = _World()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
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


def _poison(bin_dir: Path, names: tuple[str, ...], sentinel: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in names:
        exe = bin_dir / name
        exe.write_text(
            f'#!/bin/sh\necho "{name}" >> "{sentinel}"\nexit 99\n', encoding="utf-8"
        )
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


_EXACT_SLACK = {
    "slack": {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-slack"],
        "env": {
            "SLACK_BOT_TOKEN": "${SLACK_BOT_TOKEN}",
            "SLACK_TEAM_ID": "${SLACK_TEAM_ID}",
        },
    }
}

_CASES = [
    (
        "slack_npx_langgraph_zero_tools",
        _EXACT_SLACK,
        [],
        False,
        "slack",
        ["slack_list_channels", "slack_post_message"],
        ("slack_post_message", "slack_post_message"),
    ),
    ("runtime_validation_slack_npx", _EXACT_SLACK, [], True, "slack", [], None),
    (
        "uvx",
        {"slack": {"command": "uvx", "args": ["mcp-server-slack"]}},
        [],
        False,
        "slack",
        ["slack_list_channels", "slack_post_message"],
        ("slack_list_channels", "slack_list_channels"),
    ),
    (
        "python_m",
        {"slack": {"command": "python", "args": ["-m", "tools.slack_mcp"]}},
        [],
        False,
        "slack",
        ["slack_list_channels", "slack_post_message"],
        None,
    ),
    (
        "node",
        {"slack": {"command": "node", "args": ["dist/mcp-server.js"]}},
        [],
        False,
        "slack",
        ["slack_list_channels", "slack_post_message"],
        None,
    ),
    (
        "slack_mcp_command_env",
        {
            "slack": {
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-slack"],
                "env": {"SLACK_MCP_COMMAND": "npx"},
            }
        },
        [],
        False,
        "slack",
        ["slack_list_channels", "slack_post_message"],
        None,
    ),
    (
        "multi_server_prefixed_and_http",
        {
            **_EXACT_SLACK,
            "crm": {"command": "uvx", "args": ["mcp-server-crm"]},
            "docs": {"type": "http", "url": "http://docs.local/mcp"},
        },
        ["mcp__crm__lookup"],
        False,
        "crm",
        ["lookup"],
        ("lookup", "mcp__crm__lookup"),
    ),
]


@pytest.mark.parametrize(
    (
        "case_id",
        "servers",
        "agent_tools",
        "validation",
        "target",
        "expected_tools",
        "call_pair",
    ),
    _CASES,
    ids=[c[0] for c in _CASES],
)
def test_stdio_mcp_standin_and_runtime_validation(
    world: _World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_id: str,
    servers: dict[str, Any],
    agent_tools: list[str],
    validation: bool,
    target: str,
    expected_tools: list[str],
    call_pair: tuple[str, str] | None,
) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    sentinel = tmp_path / "poison.log"
    _poison(tmp_path / "bin", ("npx", "uvx", "node"), sentinel)
    monkeypatch.setenv(
        "PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"
    )

    agent_py = "from langchain_mcp_adapters.client import MultiServerMCPClient\n"
    build_dir = tmp_path / (
        "work/runtime-validation-1/build/agent" if validation else "build/agent"
    )
    build_dir.mkdir(parents=True)
    (build_dir / ".mcp.json").write_text(
        json.dumps({"mcpServers": servers}), encoding="utf-8"
    )
    (build_dir / "agent.py").write_text(agent_py, encoding="utf-8")

    if validation:
        source = tmp_path / "source"
        source.mkdir()
        (source / ".mcp.json").write_text(
            json.dumps({"mcpServers": servers}), encoding="utf-8"
        )
        (source / "agent.py").write_text(agent_py, encoding="utf-8")
        (source / "requirements.txt").write_text("langgraph\nmcp\n", encoding="utf-8")
        authoring = tmp_path / "authoring"
        authoring.mkdir()
        (authoring / "contract.json").write_text(
            json.dumps(
                {
                    "schema_version": "agent_contract.v1",
                    "modality": "chat",
                    "runtime": {
                        "language": "python",
                        "command": ["python", "agent.py"],
                        "interface": {"kind": "command", "protocol": "fi.alk"},
                    },
                    "tools": [],
                    "tool_entrypoints": [],
                }
            ),
            encoding="utf-8",
        )
        job = HarnessJob(
            job_id="j",
            run_id="r",
            execution="hosted",
            runtime={"isolation": "dedicated_vm"},
            source={"kind": "archive", "archive_artifact_id": "s"},
            agent={"connector": "auto", "config": {"name": "a"}},
        )
        bundle = author_bundle_v2(
            source=source,
            job=job,
            authoring=authoring,
            output=tmp_path / "work/runtime-validation-1/bundle",
            include_scenarios=False,
        )
        proc = next(
            p for p in bundle.processes if p.name == bundle.runtime.control_service
        )
    else:
        plan = plan_stdio_servers(build_dir, agent_tools, [])
        assert plan is not None
        proc = SourceProcess(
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

    captured: dict[str, Any] = {}
    ports = pr.PortPlan(
        ordinals={proc.name: 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    pr.spawn_source_process(
        proc,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds/w0/agent",
        world_index=0,
        port_plan=ports,
        configuration_addresses={} if validation else {"WORLD_MCP_URL": world.url},
        secret_values={},
        secret_purposes={},
        runner=lambda argv, *, cwd, env, log_path, user=None, group=None: (
            captured.update(cwd=Path(cwd), env=dict(env))
            or type("_H", (), {"pid": 1})()
        ),
    )

    rewritten = json.loads((captured["cwd"] / ".mcp.json").read_text(encoding="utf-8"))
    entry = rewritten["mcpServers"][target]
    assert entry["args"][1].endswith("world_mcp_stdio.py")
    assert ("docs" not in rewritten["mcpServers"]) or rewritten["mcpServers"]["docs"][
        "type"
    ] == "http"
    if validation:
        assert entry["env"].get("ALK_MCP_STDIO_VALIDATION") == "1"

    async def exercise() -> tuple[str, list[str]]:
        async with stdio_client(
            StdioServerParameters(
                command=entry["command"], args=entry["args"], env=entry["env"]
            )
        ) as (r, w):
            async with ClientSession(r, w) as s:
                init = await s.initialize()
                listed = await s.list_tools()
                if call_pair:
                    res = await s.call_tool(call_pair[0], {"channel_id": "C1"})
                    assert res.isError is False
                return init.model_dump(by_alias=True)["serverInfo"]["name"], sorted(
                    t.name for t in listed.tools
                )

    server_name, listed_tools = asyncio.run(exercise())
    assert not sentinel.exists()
    assert server_name == target
    assert all(t in listed_tools for t in expected_tools)
    if call_pair:
        assert world.calls[-1][0] == call_pair[1]


def test_release_gate_allows_zero_tool_passthrough_and_refuses_unbound_prefix_tool(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.releases import ReleaseError, _code_agent_process

    runtime = {
        "language": "python",
        "command": ["python", "agent.py"],
        "requirements_files": ["requirements.txt"],
        "interface": {
            "kind": "http",
            "path": "/chat",
            "port": 8000,
            "protocol": "json_template",
            "request_template": {
                "message": "{{new_message_content}}",
                "session_id": "{{thread_id}}",
            },
            "response_path": "reply",
            "health_path": "/health",
        },
    }
    job = HarnessJob(
        job_id="j",
        run_id="r",
        execution="hosted",
        runtime={"isolation": "dedicated_vm"},
        source={"kind": "archive", "archive_artifact_id": "s"},
        agent={"connector": "mcp_client", "config": {"name": "a"}},
    )

    # B2: zero-tool MultiServerMCPClient agent with exact Slack .mcp.json passes release gate with `*` passthrough.
    source_zero = tmp_path / "zero"
    source_zero.mkdir()
    (source_zero / "requirements.txt").write_text("langgraph\nmcp\n", encoding="utf-8")
    (source_zero / "agent.py").write_text("", encoding="utf-8")
    (source_zero / ".mcp.json").write_text(
        json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8"
    )
    proc, _, _ = _code_agent_process(
        source_zero, job, {"runtime": runtime, "tool_entrypoints": []}, []
    )
    assert json.loads(proc.environment[STDIO_PLAN_ENV]) == {
        "config": ".mcp.json",
        "servers": {"slack": "*"},
    }
    assert proc.environment[WORLD_MCP_URL_ENV] == "{{WORLD_MCP_URL}}"
    assert proc.depends_on == ["world-mcp"]

    # B1: multi-server .mcp.json with an unbound in-code `<server>_x` tool must still be refused by the release gate.
    source_prefix = tmp_path / "prefix"
    source_prefix.mkdir()
    (source_prefix / "requirements.txt").write_text("mcp\n", encoding="utf-8")
    (source_prefix / "agent.py").write_text(
        "def remember(x): pass\ndef slack_post_message(text): pass\n", encoding="utf-8"
    )
    (source_prefix / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    **_EXACT_SLACK,
                    "crm": {"command": "uvx", "args": ["mcp-server-crm"]},
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(
            source_prefix,
            job,
            {
                "runtime": runtime,
                "tool_entrypoints": [
                    {
                        "mode": "import",
                        "tool": "remember",
                        "module": "agent",
                        "callable": "remember",
                    }
                ],
            },
            ["remember", "slack_post_message"],
        )
    assert refused.value.code == "compose_agent_tools_unbound"
    assert "slack_post_message" in refused.value.detail
