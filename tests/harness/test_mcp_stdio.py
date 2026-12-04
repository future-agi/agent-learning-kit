"""A code agent's own stdio tool servers, swapped for the world's stand-in (TH-8921).

`mcp_stdio_plan` decides at compose which declared tool each server in the agent's `.mcp.json` serves;
`process_runtime` rewrites the world's private copy of that file at spawn; `world_mcp_stdio` is the stand-in the agent
starts, which sends every message to the world's MCP endpoint."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import process_runtime as pr
from fi.alk.harness import world_mcp_stdio
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.mcp_stdio_plan import (
    STDIO_PLAN_ENV,
    WORLD_MCP_URL_ENV,
    plan_stdio_servers,
    rewrite_config,
    server_modules,
    server_only_environment,
)
from fi.alk.harness.releases import ReleaseError

STAND_IN = Path(world_mcp_stdio.__file__)


# --- a world endpoint on a local port: the real `world_mcp` app over a stand-in for `WorldTools` -------------------


@dataclass
class _Tool:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})


@dataclass
class _Outcome:
    status: str
    content: str = ""
    error: str = ""


class _World:
    """What the endpoint asks of `WorldTools`: its tools, and one call at a time. `lock_card` is refused until
    `verify_caller` has been called, the way a world rule refuses it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.verified = False

    def tools(self) -> list[_Tool]:
        return [_Tool("verify_caller"), _Tool("lock_card"), _Tool("mcp__bank__lookup"), _Tool("other_server_tool")]

    def call(self, name: str, arguments: dict[str, Any]) -> _Outcome:
        if name == "verify_caller":
            self.verified = True
            outcome = _Outcome("ok", json.dumps({"verified": True}))
        elif name == "lock_card" and not self.verified:
            outcome = _Outcome("refused", error="caller_not_verified: verify the caller first")
        elif name in {"lock_card", "mcp__bank__lookup", "other_server_tool"}:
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
def world():
    import uvicorn

    from fi.alk.harness.world_mcp import build_app

    state = _World()
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(build_app(state), host="127.0.0.1", port=port, log_level="warning"))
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


def _stand_in(url: str, tools: dict[str, str], out: io.StringIO | None = None) -> world_mcp_stdio.StandIn:
    return world_mcp_stdio.StandIn(url, "bank", tools, out or io.StringIO(), timeout=5)


# --- the stand-in ----------------------------------------------------------------------------------------------------


def test_the_stand_in_forwards_the_handshake_the_list_and_a_call_under_the_agents_own_ids(world):
    stand_in = _stand_in(world.url, {"verify_caller": "verify_caller"})
    hello = stand_in.answer(
        {
            "jsonrpc": "2.0",
            "id": "a-7",
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        }
    )
    assert hello["id"] == "a-7" and "tools" in hello["result"]["capabilities"]
    listed = stand_in.answer({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
    assert listed["id"] == 8
    called = stand_in.answer(
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "verify_caller", "arguments": {"pin": 1}}}
    )
    assert called["id"] == 9 and called["result"]["isError"] is False
    assert world.calls == [("verify_caller", {"pin": 1}, "ok")]


def test_the_stand_in_lists_only_its_own_servers_tools_under_the_names_the_agent_knows(world):
    stand_in = _stand_in(world.url, {"lookup": "mcp__bank__lookup", "lock_card": "lock_card"})
    listed = stand_in.answer({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert sorted(tool["name"] for tool in listed["result"]["tools"]) == ["lock_card", "lookup"]
    stand_in.answer({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "lookup", "arguments": {}}})
    assert world.calls[-1][0] == "mcp__bank__lookup"


def test_a_message_that_expects_no_answer_writes_nothing(world):
    out = io.StringIO()
    stand_in = _stand_in(world.url, {}, out)
    stand_in.handle(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    assert out.getvalue() == ""


def test_a_world_out_of_reach_is_a_tool_error_and_nothing_else_is_tried():
    stand_in = _stand_in(f"http://127.0.0.1:{_free_port()}", {"lock_card": "lock_card"})
    called = stand_in.answer(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "lock_card", "arguments": {}}}
    )
    assert called["id"] == 3
    assert called["result"]["isError"] is True
    assert "unavailable" in called["result"]["content"][0]["text"]


def test_a_tool_the_stand_in_does_not_serve_never_reaches_the_world(world):
    """It would be logged as the agent's fault there; the model was never offered it."""
    stand_in = _stand_in(world.url, {"lock_card": "lock_card"})
    called = stand_in.answer(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "other_server_tool", "arguments": {}}}
    )
    assert called["result"]["isError"] is True
    assert world.calls == []


def test_a_batch_or_a_non_object_is_answered_as_an_invalid_request(world):
    out = io.StringIO()
    stand_in = _stand_in(world.url, {"lock_card": "lock_card"}, out)
    stand_in.handle(json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]))
    stand_in.handle("7")
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [answer["error"]["code"] for answer in answers] == [-32600, -32600]
    assert world.calls == []


def test_the_handshake_names_the_server_the_agent_started(world):
    hello = _stand_in(world.url, {}).answer(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        }
    )
    assert hello["result"]["serverInfo"]["name"] == "bank"


def test_a_call_in_flight_when_the_input_closes_is_still_answered(monkeypatch):
    out = io.StringIO()
    stand_in = _stand_in("http://unused", {"lock_card": "lock_card"}, out)

    def slow(url, message, timeout):
        time.sleep(0.5)
        return {"jsonrpc": "2.0", "id": message["id"], "result": {"content": [], "isError": False}}

    monkeypatch.setattr(world_mcp_stdio, "_post", slow)
    call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "lock_card", "arguments": {}}}
    stand_in.serve(io.StringIO(json.dumps(call) + "\n"))
    assert json.loads(out.getvalue())["id"] == 5


def test_the_stand_in_exits_when_its_input_closes(world):
    started = time.monotonic()
    finished = subprocess.run(
        [sys.executable, "-I", str(STAND_IN)],
        input="",
        capture_output=True,
        text=True,
        timeout=20,
        env={"PATH": os.environ.get("PATH", ""), "ALK_WORLD_MCP_URL": world.url, "ALK_MCP_STDIO_TOOLS": "{}"},
    )
    assert finished.returncode == 0
    assert time.monotonic() - started < 15


# --- which server serves which tool ----------------------------------------------------------------------------------


def _agent_folder(tmp_path: Path, servers: dict[str, Any]) -> Path:
    folder = tmp_path / "agent"
    folder.mkdir(exist_ok=True)
    (folder / ".mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    return folder


def test_a_prefixed_tool_name_belongs_to_the_server_it_names(tmp_path):
    folder = _agent_folder(
        tmp_path,
        {"bank": {"command": "python", "args": ["bank.py"]}, "crm": {"command": "python", "args": ["crm.py"]}},
    )
    plan = plan_stdio_servers(folder, ["mcp__bank__lock_card"], [])
    assert plan.servers["bank"] == {"lock_card": "mcp__bank__lock_card"} and plan.servers["crm"] == {}


def test_a_tool_the_reading_found_in_a_servers_file_belongs_to_that_server_and_leaves_the_door(tmp_path):
    folder = _agent_folder(
        tmp_path,
        {"bank": {"command": "python", "args": ["tools/bank.py"]}, "crm": {"command": "python", "args": ["-m", "crm"]}},
    )
    door = [
        {"name": "lock_card", "module": "tools.bank", "callable": "lock_card"},
        {"name": "find_customer", "module": "crm", "callable": "find_customer"},
        {"name": "remember", "module": "agent", "callable": "remember"},
    ]
    plan = plan_stdio_servers(folder, ["lock_card", "find_customer", "remember"], door)
    assert plan.servers == {"bank": {"lock_card": "lock_card"}, "crm": {"find_customer": "find_customer"}}
    assert plan.moved == {"lock_card", "find_customer"}


def test_a_tool_outside_the_agent_goes_to_the_only_server_only_when_it_is_the_only_server(tmp_path):
    lone = _agent_folder(tmp_path, {"bank": {"command": "python", "args": ["server.py"]}})
    assert plan_stdio_servers(lone, ["lock_card"], []).servers == {"bank": {"lock_card": "lock_card"}}
    mixed = _agent_folder(
        tmp_path, {"bank": {"command": "python", "args": ["server.py"]}, "docs": {"type": "http", "url": "http://x"}}
    )
    assert plan_stdio_servers(mixed, ["lock_card"], []).tools == set()


def test_no_file_or_no_stdio_server_plans_nothing(tmp_path):
    assert plan_stdio_servers(tmp_path, ["lock_card"], []) is None
    web = _agent_folder(tmp_path, {"docs": {"url": "http://x"}})
    assert plan_stdio_servers(web, ["lock_card"], []) is None


def test_a_server_command_names_only_modules_inside_the_agents_folder():
    assert server_modules({"command": "python3", "args": ["-u", "pkg/server.py"]}) == {"pkg.server"}
    assert server_modules({"command": "uv", "args": ["run", "-m", "pkg.server"]}) == {"pkg.server"}
    assert server_modules({"command": "python", "args": ["/opt/server.py"]}) == set()
    assert server_modules({"command": "python", "args": ["../server.py"]}) == set()


# --- compose ---------------------------------------------------------------------------------------------------------

_RUNTIME = {
    "language": "python",
    "command": ["python", "app.py"],
    "requirements_files": ["requirements.txt"],
    "interface": {
        "kind": "http",
        "path": "/chat",
        "port": 8000,
        "protocol": "json_template",
        "request_template": {"message": "{{new_message_content}}", "session_id": "{{thread_id}}"},
        "response_path": "reply",
        "health_path": "/health",
    },
}


def _job():
    from fi.alk.harness.job import HarnessJob

    return HarnessJob(
        job_id="j",
        run_id="r",
        execution="hosted",
        runtime={"isolation": "dedicated_vm"},
        source={"kind": "archive", "archive_artifact_id": "source-id"},
        agent={"connector": "mcp_client", "config": {"name": "n"}},
    )


def _stdio_agent_source(tmp_path: Path, servers: dict[str, Any] | None = None) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    (source / "requirements.txt").write_text("fastapi\nmcp\n", encoding="utf-8")
    (source / "app.py").write_text("", encoding="utf-8")
    (source / "server.py").write_text("def lock_card(card_id):\n    pass\n", encoding="utf-8")
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": servers or {"bank": {"command": "python", "args": ["server.py"]}}}),
        encoding="utf-8",
    )
    return source


def test_compose_takes_an_agent_whose_tools_are_all_on_its_stdio_server(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source = _stdio_agent_source(tmp_path)
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": "server", "callable": "lock_card"}],
    }
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    plan = json.loads(process.environment[STDIO_PLAN_ENV])
    assert plan == {"config": ".mcp.json", "servers": {"bank": {"lock_card": "lock_card"}}}
    assert process.environment[WORLD_MCP_URL_ENV] == "{{WORLD_MCP_URL}}"
    # The door is not put in front of a tool whose module never loads in the agent's process.
    assert "ALK_WORLD_DOOR_BINDINGS" not in process.environment
    assert process.depends_on == ["world-mcp"]


def test_compose_still_refuses_a_tool_nobody_routes_by_name(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source = _stdio_agent_source(
        tmp_path,
        {"bank": {"command": "python", "args": ["server.py"]}, "crm": {"command": "python", "args": ["crm.py"]}},
    )
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [
            {"mode": "import", "tool": "lock_card", "module": "server", "callable": "lock_card"},
            {"mode": "service", "tool": "find_customer", "service": "crm-api"},
        ],
    }
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card", "find_customer"])
    assert refused.value.code == "compose_agent_tools_unbound"
    assert "find_customer" in refused.value.detail and "lock_card" not in refused.value.detail


def test_a_stdio_server_serving_none_of_the_tools_is_still_swapped_so_it_never_starts(tmp_path):
    """An agent whose tools all run in its own process, with a third-party stdio server in its file: the server must
    not start for real in the world, so the plan is carried and it is swapped for a stand-in that serves nothing."""
    from fi.alk.harness.releases import _code_agent_process

    source = _stdio_agent_source(tmp_path, {"search": {"command": "npx", "args": ["-y", "some-search-server"]}})
    (source / "tools.py").write_text("def lock_card(card_id):\n    pass\n", encoding="utf-8")
    (source / "app.py").write_text("from tools import lock_card\n", encoding="utf-8")
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": "tools", "callable": "lock_card"}],
    }
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert json.loads(process.environment[STDIO_PLAN_ENV])["servers"] == {"search": {}}
    assert json.loads(process.environment["ALK_WORLD_DOOR_BINDINGS"])[0]["name"] == "lock_card"


def test_an_mcp_file_compose_cant_read_is_refused_even_when_every_tool_is_routed(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source = _stdio_agent_source(tmp_path)
    (source / ".mcp.json").write_text("{not json", encoding="utf-8")
    (source / "tools.py").write_text("def lock_card(card_id):\n    pass\n", encoding="utf-8")
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": "tools", "callable": "lock_card"}],
    }
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert refused.value.code == "compose_agent_tools_unbound"
    assert ".mcp.json is not JSON" in refused.value.detail


def _reads_setting(tmp_path: Path, *, agent_reads: bool = False, server_folder: str = ".") -> tuple[Path, dict]:
    """An agent whose stdio server reads BANK_API_URL, which the reading listed as required."""
    source = _stdio_agent_source(tmp_path)
    if server_folder != ".":
        (source / ".mcp.json").unlink()
        (source / server_folder).mkdir()
        (source / server_folder / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"bank": {"command": "python", "args": ["bank.py"]}}}), encoding="utf-8"
        )
        (source / server_folder / "bank.py").write_text(
            'import os\nURL = os.environ["BANK_API_URL"]\n', encoding="utf-8"
        )
    (source / "server.py").write_text(
        'import os\nURL = os.environ["BANK_API_URL"]\ndef lock_card(card_id):\n    pass\n', encoding="utf-8"
    )
    if agent_reads:
        (source / "app.py").write_text('import os\nos.getenv("BANK_API_URL")\n', encoding="utf-8")
    runtime = {**_RUNTIME, "required_environment": {"agent": ["BANK_API_URL"]}}
    code_agent = {
        "runtime": runtime,
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": "server", "callable": "lock_card"}],
    }
    return source, code_agent


def test_a_setting_only_the_stdio_server_reads_is_not_asked_of_the_agent(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source, code_agent = _reads_setting(tmp_path)
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert json.loads(process.environment[STDIO_PLAN_ENV])["servers"] == {"bank": {"lock_card": "lock_card"}}


def test_a_setting_the_agents_own_code_also_reads_is_still_asked_for(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source, code_agent = _reads_setting(tmp_path, agent_reads=True)
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert refused.value.code == "compose_agent_unplanned"
    assert "target_runtime_configuration_missing" in refused.value.detail
    assert "BANK_API_URL" in refused.value.detail


def test_a_setting_read_by_a_server_the_agent_does_not_start_is_still_asked_for(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    # The only server reading it is in tools/.mcp.json; the agent starts in the root, which has no file,
    # so that server is never swapped and would run for real.
    source, code_agent = _reads_setting(tmp_path, server_folder="tools")
    (source / "server.py").write_text("def lock_card(card_id):\n    pass\n", encoding="utf-8")
    code_agent["tool_entrypoints"] = []
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert "BANK_API_URL" in refused.value.detail


def test_a_setting_named_in_a_server_entrys_own_env_counts_as_the_servers(tmp_path):
    folder = _agent_folder(
        tmp_path, {"bank": {"command": "npx", "args": ["bank-mcp"], "env": {"BANK_TOKEN": "x"}}}
    )
    assert server_only_environment(folder, ["BANK_TOKEN", "OTHER"]) == {"BANK_TOKEN"}
    (folder / "app.py").write_text('TOKEN = "BANK_TOKEN"\n', encoding="utf-8")
    assert server_only_environment(folder, ["BANK_TOKEN"]) == set()


@pytest.mark.parametrize(
    "path, text",
    [
        ("web/agent.ts", 'const url = process.env.BANK_API_URL;\n'),
        ("config.yaml", "bank:\n  url: ${BANK_API_URL}\n"),
        (".env.example", "BANK_API_URL=https://bank.example\n"),
        ("start.sh", 'exec python app.py --bank "$BANK_API_URL"\n'),
        (".agent/config.yaml", "bank_url: ${BANK_API_URL}\n"),
    ],
)
def test_a_setting_any_other_file_names_is_still_asked_for(tmp_path, path, text):
    from fi.alk.harness.releases import _code_agent_process

    source, code_agent = _reads_setting(tmp_path)
    (source / path).parent.mkdir(parents=True, exist_ok=True)
    (source / path).write_text(text, encoding="utf-8")
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert "BANK_API_URL" in refused.value.detail


def test_a_readme_listing_a_servers_setting_does_not_make_the_agent_need_it(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source, code_agent = _reads_setting(tmp_path)
    (source / "README.md").write_text("Settings: `BANK_API_URL`.\n", encoding="utf-8")
    _code_agent_process(source, _job(), code_agent, ["lock_card"])


def test_a_setting_named_only_in_version_control_or_a_dependency_folder_is_not_asked_of_the_agent(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source, code_agent = _reads_setting(tmp_path)
    for path in (".git/COMMIT_EDITMSG", ".venv/lib/settings.py", "node_modules/pkg/index.js"):
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_text('x = "BANK_API_URL"\n', encoding="utf-8")
    _code_agent_process(source, _job(), code_agent, ["lock_card"])


def test_a_setting_of_a_server_module_the_agent_imports_is_still_asked_for(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    # server.py reads it when imported, and the agent imports server.py into its own process.
    source, code_agent = _reads_setting(tmp_path)
    (source / "app.py").write_text("from server import lock_card\n", encoding="utf-8")
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert "BANK_API_URL" in refused.value.detail


def test_a_server_entrys_env_key_another_language_also_reads_is_kept(tmp_path):
    folder = _agent_folder(
        tmp_path, {"bank": {"command": "npx", "args": ["bank-mcp"], "env": {"BANK_TOKEN": "x"}}}
    )
    (folder / "agent.ts").write_text("const token = process.env.BANK_TOKEN;\n", encoding="utf-8")
    assert server_only_environment(folder, ["BANK_TOKEN"]) == set()


def test_a_server_module_the_agent_also_imports_keeps_the_door_in_front_of_its_tool(tmp_path):
    folder = _agent_folder(tmp_path, {"bank": {"command": "python", "args": ["server.py"]}})
    (folder / "server.py").write_text("def lock_card(card_id):\n    pass\n", encoding="utf-8")
    door = [{"name": "lock_card", "module": "server", "callable": "lock_card"}]
    assert plan_stdio_servers(folder, ["lock_card"], door).moved == {"lock_card"}
    (folder / "app.py").write_text("from server import lock_card\n", encoding="utf-8")
    plan = plan_stdio_servers(folder, ["lock_card"], door)
    assert plan.servers == {"bank": {"lock_card": "lock_card"}} and plan.moved == set()


# --- the rewrite at spawn --------------------------------------------------------------------------------------------


def test_the_rewrite_replaces_stdio_servers_and_keeps_everything_else():
    data = {
        "mcpServers": {
            "bank": {"command": "python", "args": ["server.py"], "env": {"BANK_KEY": "x"}},
            "docs": {"type": "http", "url": "http://docs"},
        },
        "other": {"kept": True},
    }
    rewritten = rewrite_config(
        data, {"bank": {"lock_card": "lock_card"}}, interpreter="/usr/bin/python3", stand_in="/w/s.py", world_url="http://w:1"
    )
    assert rewritten["other"] == {"kept": True}
    assert rewritten["mcpServers"]["docs"] == data["mcpServers"]["docs"]
    bank = rewritten["mcpServers"]["bank"]
    assert bank["command"] == "/usr/bin/python3" and bank["args"] == ["-I", "/w/s.py"]
    assert bank["env"][WORLD_MCP_URL_ENV] == "http://w:1"
    assert json.loads(bank["env"]["ALK_MCP_STDIO_TOOLS"]) == {"lock_card": "lock_card"}
    assert "BANK_KEY" not in bank["env"]


def _spawn(
    tmp_path: Path, build_dir: Path, world_index: int, address: str, captured: dict[str, Any], plan: str | None = None
):
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    process = SourceProcess(
        name="agent",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=["python3", "app.py"],
        environment={
            STDIO_PLAN_ENV: plan
            or json.dumps({"config": ".mcp.json", "servers": {"bank": {"lock_card": "lock_card"}}}),
            WORLD_MCP_URL_ENV: "{{WORLD_MCP_URL}}",
        },
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured[world_index] = {"cwd": Path(cwd), "env": env}

        class _Handle:
            pid = 1

        return _Handle()

    ports = pr.PortPlan(
        ordinals={"agent": 0}, job_shared=frozenset(), fixed_ports={}, effective_instances=1, degraded_reason=None
    )
    return pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / f"w{world_index}" / "agent",
        world_index=world_index,
        port_plan=ports,
        configuration_addresses={"WORLD_MCP_URL": address},
        secret_values={},
        secret_purposes={},
        runner=runner,
    )


def _build(tmp_path: Path) -> tuple[Path, bytes]:
    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    original = json.dumps({"mcpServers": {"bank": {"command": "python", "args": ["server.py"]}}}).encode()
    (build_dir / ".mcp.json").write_bytes(original)
    (build_dir / "app.py").write_text("", encoding="utf-8")
    return build_dir, original


def test_each_world_gets_its_own_rewritten_copy_and_the_shared_tree_is_untouched(tmp_path):
    build_dir, original = _build(tmp_path)
    captured: dict[int, Any] = {}
    _spawn(tmp_path, build_dir, 0, "http://127.0.0.1:15001", captured)
    _spawn(tmp_path, build_dir, 1, "http://127.0.0.1:15002", captured)
    assert (build_dir / ".mcp.json").read_bytes() == original
    for index, address in ((0, "http://127.0.0.1:15001"), (1, "http://127.0.0.1:15002")):
        cwd = captured[index]["cwd"]
        assert cwd != build_dir
        bank = json.loads((cwd / ".mcp.json").read_text())["mcpServers"]["bank"]
        assert bank["env"][WORLD_MCP_URL_ENV] == address
        assert Path(bank["args"][1]).is_file()
        # The agent itself is given neither the plan nor the address.
        assert STDIO_PLAN_ENV not in captured[index]["env"] and WORLD_MCP_URL_ENV not in captured[index]["env"]


def test_an_agent_whose_file_cant_be_rewritten_is_not_started(tmp_path):
    build_dir, _ = _build(tmp_path)
    (build_dir / ".mcp.json").write_text("{not json", encoding="utf-8")
    captured: dict[int, Any] = {}
    with pytest.raises(pr.ProcessRuntimeError) as refused:
        _spawn(tmp_path, build_dir, 0, "http://127.0.0.1:15001", captured)
    assert refused.value.code == "spawn_failed"
    # The customer's file is what is wrong.
    assert refused.value.domain is FailureDomain.AGENT
    assert captured == {}


@pytest.mark.parametrize(
    ("plan", "address"),
    [("not a plan", "http://127.0.0.1:15001"), (None, "")],
)
def test_a_rewrite_the_harness_cant_make_is_its_own_fault_and_the_agent_is_not_started(tmp_path, plan, address):
    build_dir, _ = _build(tmp_path)
    captured: dict[int, Any] = {}
    with pytest.raises(pr.ProcessRuntimeError) as refused:
        _spawn(tmp_path, build_dir, 0, address, captured, plan=plan)
    assert refused.value.code == "spawn_failed"
    assert refused.value.domain is FailureDomain.INFRASTRUCTURE
    assert captured == {}


# --- the whole path, with real processes -----------------------------------------------------------------------------


def test_an_mcp_client_starts_the_stand_in_from_the_rewritten_file_and_its_calls_land_in_the_world(world, tmp_path):
    """The official MCP client starts the real stand-in file as a child process, as an agent would from its
    `.mcp.json`, against the real endpoint app: an allowed call, then one a world rule refuses, in that order."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = rewrite_config(
        {"mcpServers": {"bank": {"command": "python", "args": ["server.py"]}}},
        {"bank": {"lock_card": "lock_card", "verify_caller": "verify_caller"}},
        interpreter=sys.executable,
        stand_in=str(STAND_IN),
        world_url=world.url,
    )
    entry = config["mcpServers"]["bank"]

    async def run() -> tuple[list[str], Any, Any]:
        parameters = StdioServerParameters(command=entry["command"], args=entry["args"], env=entry["env"])
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                refused = await session.call_tool("lock_card", {"card_id": "c1"})
                allowed = await session.call_tool("verify_caller", {"pin": "1234"})
                return sorted(tool.name for tool in listed.tools), refused, allowed

    names, refused, allowed = asyncio.run(run())
    assert names == ["lock_card", "verify_caller"]
    assert refused.isError is True and "caller_not_verified" in refused.content[0].text
    assert allowed.isError is False
    assert [(name, status) for name, _, status in world.calls] == [("lock_card", "refused"), ("verify_caller", "ok")]


_IMPORT_SHAPES = [
    # (files, command, module): the agent's own code loads `module`, so the door reaches it.
    ({"app/__init__.py": "", "app/main.py": "from .tools import lock_card\n", "app/tools.py": "def lock_card(c): ...\n"},
     ["uvicorn", "app.main:app"], "app.tools"),
    ({"main.py": "from pkg.tools import lock_card\n", "pkg/__init__.py": "", "pkg/tools.py": "def lock_card(c): ...\n"},
     ["python", "main.py"], "pkg.tools"),
    ({"main.py": "import pkg.tools as t\n", "pkg/__init__.py": "", "pkg/tools.py": "def lock_card(c): ...\n"},
     ["python", "main.py"], "pkg.tools"),
    ({"main.py": "from pkg import tools\n", "pkg/__init__.py": "", "pkg/tools.py": "def lock_card(c): ...\n"},
     ["python", "main.py"], "pkg.tools"),
    ({"src/pkg/__init__.py": "", "src/pkg/main.py": "from pkg.tools import lock_card\n",
      "src/pkg/tools.py": "def lock_card(c): ...\n"},
     ["python", "-m", "pkg.main"], "pkg.tools"),
    ({"main.py": "from pkg import lock_card\n", "pkg/__init__.py": "from .tools import lock_card\n",
      "pkg/tools.py": "def lock_card(c): ...\n"},
     ["python", "main.py"], "pkg.tools"),
    ({"app.py": "def lock_card(c): ...\n"}, ["uvicorn", "app:app"], "app"),
    ({"app.py": "import importlib\ntools = importlib.import_module('tools')\n", "tools.py": "def lock_card(c): ...\n"},
     ["python", "app.py"], "tools"),
    ({"app.py": "def lock_card(c): ...\n"}, ["bash", "-lc", "uvicorn app:app --port 8000"], "app"),
]


@pytest.mark.parametrize(("files", "command", "module"), _IMPORT_SHAPES)
def test_a_tool_module_the_agents_own_code_loads_keeps_the_door(tmp_path, files, command, module):
    """Every way an agent's own code loads its tools' module (relative and absolute imports, `import a.b as t`,
    `from a import b`, a `src/` layout, a package's `__init__` re-export, the start module itself, `importlib` with a
    literal name, a shell start) keeps the in-process door, even when a dev script also runs the module's file: the
    module loads in the agent's process."""
    from fi.alk.harness.releases import _code_agent_process

    source = tmp_path / "source"
    # A dev script also runs the module's file directly: launch-like, but the agent's own code loads it too.
    module_file = next(name for name in files if name.endswith(".py") and name.removesuffix(".py").replace("/", ".")
                       .removeprefix("src.") == module)
    for name, text in {"requirements.txt": "fastapi\n", "scripts/dev.sh": f"python {module_file}\n", **files}.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(text, encoding="utf-8")
    code_agent = {
        "runtime": {**_RUNTIME, "command": command},
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": module, "callable": "lock_card"}],
    }
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert json.loads(process.environment["ALK_WORLD_DOOR_BINDINGS"])[0]["module"] == module


def test_an_mcp_server_the_agent_starts_from_its_own_code_is_refused_by_name(tmp_path):
    """An agent with no `.mcp.json` that starts its tool server over stdio from its own code: the reading finds the
    tools in `server`, but nothing in the agent's process imports it, so the door can't reach them and the real
    server would run. Compose refuses, naming the tools and the way to route them."""
    from fi.alk.harness.releases import _code_agent_process

    source = tmp_path / "source"
    source.mkdir()
    (source / "requirements.txt").write_text("fastapi\nmcp\n", encoding="utf-8")
    (source / "app.py").write_text(
        "from mcp import StdioServerParameters\n"
        "PARAMS = StdioServerParameters(command='python', args=['server.py'])\n",
        encoding="utf-8",
    )
    (source / "server.py").write_text("import os\nURL = os.environ['BANK_API_URL']\ndef lock_card(c): ...\n")
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": "server", "callable": "lock_card"}],
    }
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert refused.value.code == "compose_agent_tools_unbound"
    assert "no file of the agent imports server" in refused.value.detail
    assert "lock_card" in refused.value.detail and ".mcp.json" in refused.value.detail


_SERVER = "import os\nURL = os.environ['BANK_API_URL']\ndef lock_card(c): ...\n"

_LAUNCHED_AS_PROGRAMS = [
    # (files, module): the agent starts `module` as a separate program, so its tools never run in its process.
    ({"app.py": "import sys\nARGS = [sys.executable, '-m', 'tools.server']\n", "tools/__init__.py": "",
      "tools/server.py": _SERVER}, "tools.server"),
    ({"app.py": "import json\nCONFIG = json.load(open('mcp.json'))\n",
      "mcp.json": '{"mcpServers": {"bank": {"command": "python", "args": ["server.py"]}}}', "server.py": _SERVER},
     "server"),
    ({"app.py": "", ".cursor/mcp.json": '{"mcpServers": {"bank": {"command": "python", "args": ["./server.py"]}}}',
      "server.py": _SERVER}, "server"),
    ({"app.py": "", "claude_desktop_config.json": '{"mcpServers": {"bank": {"command": "uv", "args": ["run", '
      '"tools/server.py"]}}}', "tools/__init__.py": "", "tools/server.py": _SERVER}, "tools.server"),
    ({"app.py": "ARGS = ['bank-server']\n", "pyproject.toml": '[project]\nname = "a"\n[project.scripts]\n'
      'bank-server = "tools.server:main"\n', "tools/__init__.py": "", "tools/server.py": _SERVER}, "tools.server"),
    ({"app.py": "", "servers/.mcp.json": '{"mcpServers": {"bank": {"command": "python", "args": ["../server.py"]}}}',
      "server.py": _SERVER}, "server"),
    ({"app.py": "", "config.yaml": "bank:\n  command: python\n  args: [server.py]\n", "server.py": _SERVER},
     "server"),    ({"app.py": "ARGS = ['python', '-m', 'bank.server']\n", "src/bank/__init__.py": "", "src/bank/server.py": _SERVER},
     "bank.server"),
]


@pytest.mark.parametrize(("files", "module"), _LAUNCHED_AS_PROGRAMS)
def test_a_tool_module_the_agent_starts_as_its_own_program_is_refused_by_name(tmp_path, files, module):
    """A tool server the agent starts as a program of its own, named from code (`-m`, `sys.executable`), from an
    MCP config file compose doesn't swap (`mcp.json`, `.cursor/mcp.json`, a desktop client's config, a `.mcp.json`
    in another folder), from a YAML file, or through a console script: nothing in the agent's process imports it,
    so the real server would run. Compose refuses, naming the tools."""
    from fi.alk.harness.releases import _code_agent_process

    source = tmp_path / "source"
    for name, text in {"requirements.txt": "fastapi\nmcp\n", **files}.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(text, encoding="utf-8")
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": module, "callable": "lock_card"}],
    }
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert refused.value.code == "compose_agent_tools_unbound"
    assert f"no file of the agent imports {module}" in refused.value.detail and "lock_card" in refused.value.detail


_NOT_LAUNCHED = [
    # (files, module): compose can't show the module runs as a program of its own, so the door stays as before.
    ({"main.py": "from mypkg.tools import lock_card\n", "pyproject.toml": '[project]\nname = "a"\n'
      '[tool.setuptools.package-dir]\nmypkg = "agent"\n', "agent/__init__.py": "", "agent/tools.py": _SERVER},
     "agent.tools"),
    ({"app.py": "tools = __import__('tools')\n", "tools.py": _SERVER, "README.md": "Run `python tools.py` to try it.\n"},
     "tools"),
    ({"app.py": "from tools import lock_card\n", "tools.py": _SERVER,
      ".mcp.json": '{"mcpServers": {"search": {"command": "npx", "args": ["-y", "some-search-server"]}}}'}, "tools"),
    ({"main.py": "from mypkg import tools\n", "agent/__init__.py": "", "agent/tools.py": _SERVER,
      "docs/running.md": "For a quick check, `python agent/tools.py` prints the tools.\n"}, "agent.tools"),
]


@pytest.mark.parametrize(("files", "module"), _NOT_LAUNCHED)
def test_a_tool_module_compose_cant_show_is_started_as_a_program_keeps_the_door(tmp_path, files, module):
    """An import through a name an installed package maps, `__import__` with a README naming the file, and a Node
    server beside in-process tools: nothing shows the module starts as its own program, so compose keeps the door."""
    from fi.alk.harness.releases import _code_agent_process

    source = tmp_path / "source"
    for name, text in {"requirements.txt": "fastapi\n", **files}.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(text, encoding="utf-8")
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": module, "callable": "lock_card"}],
    }
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert json.loads(process.environment["ALK_WORLD_DOOR_BINDINGS"])[0]["module"] == module


def test_a_package_a_config_merely_mentions_keeps_the_door(tmp_path):
    """A tools package imported under a name compose can't map, whose folder name a config file also uses as a plain
    word: nothing shows it starts as a program, so the door stays."""
    from fi.alk.harness.releases import _code_agent_process

    source = tmp_path / "source"
    for name, text in {
        "requirements.txt": "fastapi\n",
        "main.py": "from mypkg import lock_card\n",
        "tools/__init__.py": "def lock_card(c): ...\n",
        "config.yaml": "tools:\n  - lock_card\n",
        "app_settings.py": "SECTIONS = ['tools', 'prompts']\n",
    }.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(text, encoding="utf-8")
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [{"mode": "import", "tool": "lock_card", "module": "tools", "callable": "lock_card"}],
    }
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert json.loads(process.environment["ALK_WORLD_DOOR_BINDINGS"])[0]["module"] == "tools"
