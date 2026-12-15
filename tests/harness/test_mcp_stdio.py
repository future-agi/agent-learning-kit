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
from test_world_database_role import door_worlds, real_postgres  # noqa: F401 - the real-Postgres fixture and its skip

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
        return [
            _Tool("verify_caller"),
            _Tool("lock_card"),
            _Tool("mcp__bank__lookup"),
            _Tool("other_server_tool"),
        ]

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


def test_the_stand_in_forwards_the_handshake_the_list_and_a_call_under_the_agents_own_ids(
    world,
):
    stand_in = _stand_in(world.url, {"verify_caller": "verify_caller"})
    hello = stand_in.answer(
        {
            "jsonrpc": "2.0",
            "id": "a-7",
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        }
    )
    assert hello["id"] == "a-7" and "tools" in hello["result"]["capabilities"]
    listed = stand_in.answer({"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
    assert listed["id"] == 8
    called = stand_in.answer(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "verify_caller", "arguments": {"pin": 1}},
        }
    )
    assert called["id"] == 9 and called["result"]["isError"] is False
    assert world.calls == [("verify_caller", {"pin": 1}, "ok")]


def test_the_stand_in_lists_only_its_own_servers_tools_under_the_names_the_agent_knows(
    world,
):
    stand_in = _stand_in(
        world.url, {"lookup": "mcp__bank__lookup", "lock_card": "lock_card"}
    )
    listed = stand_in.answer({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert sorted(tool["name"] for tool in listed["result"]["tools"]) == [
        "lock_card",
        "lookup",
    ]
    stand_in.answer(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "lookup", "arguments": {}},
        }
    )
    assert world.calls[-1][0] == "mcp__bank__lookup"


def test_a_message_that_expects_no_answer_writes_nothing(world):
    out = io.StringIO()
    stand_in = _stand_in(world.url, {}, out)
    stand_in.handle(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    assert out.getvalue() == ""


def test_a_world_out_of_reach_is_a_tool_error_and_nothing_else_is_tried():
    stand_in = _stand_in(f"http://127.0.0.1:{_free_port()}", {"lock_card": "lock_card"})
    called = stand_in.answer(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "lock_card", "arguments": {}},
        }
    )
    assert called["id"] == 3
    assert called["result"]["isError"] is True
    # Only what a real outage would say: no world address, no error text.
    assert called["result"]["content"][0]["text"] == "the service is unavailable"
    listed = stand_in.answer({"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}})
    assert listed["error"]["message"] == "the service is unavailable"


def test_a_tool_the_stand_in_does_not_serve_never_reaches_the_world(world):
    """It would be logged as the agent's fault there; the model was never offered it."""
    stand_in = _stand_in(world.url, {"lock_card": "lock_card"})
    called = stand_in.answer(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "other_server_tool", "arguments": {}},
        }
    )
    assert called["result"]["isError"] is True
    # Worded as a real server would: nothing says this is a test or names the stand-in.
    assert (
        called["result"]["content"][0]["text"] == "other_server_tool is not available"
    )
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
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        }
    )
    assert hello["result"]["serverInfo"]["name"] == "bank"


def test_a_call_in_flight_when_the_input_closes_is_still_answered(monkeypatch):
    out = io.StringIO()
    stand_in = _stand_in("http://unused", {"lock_card": "lock_card"}, out)

    def slow(url, message, timeout):
        time.sleep(0.5)
        return {
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": {"content": [], "isError": False},
        }

    monkeypatch.setattr(world_mcp_stdio, "_post", slow)
    call = {
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "lock_card", "arguments": {}},
    }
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
        env={
            "PATH": os.environ.get("PATH", ""),
            "ALK_WORLD_MCP_URL": world.url,
            "ALK_MCP_STDIO_TOOLS": "{}",
        },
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
        {
            "bank": {"command": "python", "args": ["bank.py"]},
            "crm": {"command": "python", "args": ["crm.py"]},
        },
    )
    plan = plan_stdio_servers(folder, ["mcp__bank__lock_card"], [])
    assert (
        plan.servers["bank"] == {"lock_card": "mcp__bank__lock_card"}
        and plan.servers["crm"] == {}
    )


def test_a_tool_the_reading_found_in_a_servers_file_belongs_to_that_server_and_leaves_the_door(
    tmp_path,
):
    folder = _agent_folder(
        tmp_path,
        {
            "bank": {"command": "python", "args": ["tools/bank.py"]},
            "crm": {"command": "python", "args": ["-m", "crm"]},
        },
    )
    door = [
        {"name": "lock_card", "module": "tools.bank", "callable": "lock_card"},
        {"name": "find_customer", "module": "crm", "callable": "find_customer"},
        {"name": "remember", "module": "agent", "callable": "remember"},
    ]
    plan = plan_stdio_servers(folder, ["lock_card", "find_customer", "remember"], door)
    assert plan.servers == {
        "bank": {"lock_card": "lock_card"},
        "crm": {"find_customer": "find_customer"},
    }
    assert plan.moved == {"lock_card", "find_customer"}


def test_a_tool_outside_the_agent_goes_to_the_only_server_only_when_it_is_the_only_server(
    tmp_path,
):
    lone = _agent_folder(
        tmp_path, {"bank": {"command": "python", "args": ["server.py"]}}
    )
    assert plan_stdio_servers(lone, ["lock_card"], []).servers == {
        "bank": {"lock_card": "lock_card"}
    }
    mixed = _agent_folder(
        tmp_path,
        {
            "bank": {"command": "python", "args": ["server.py"]},
            "docs": {"type": "http", "url": "http://x"},
        },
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
        "request_template": {
            "message": "{{new_message_content}}",
            "session_id": "{{thread_id}}",
        },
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
        "tool_entrypoints": [
            {
                "mode": "import",
                "tool": "lock_card",
                "module": "server",
                "callable": "lock_card",
            }
        ],
    }
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    plan = json.loads(process.environment[STDIO_PLAN_ENV])
    assert plan == {
        "config": ".mcp.json",
        "servers": {"bank": {"lock_card": "lock_card"}},
    }
    assert process.environment[WORLD_MCP_URL_ENV] == "{{WORLD_MCP_URL}}"
    # The door is not put in front of a tool whose module never loads in the agent's process.
    assert "ALK_WORLD_DOOR_BINDINGS" not in process.environment
    assert process.depends_on == ["world-mcp"]


def test_compose_still_refuses_a_tool_nobody_routes_by_name(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source = _stdio_agent_source(
        tmp_path,
        {
            "bank": {"command": "python", "args": ["server.py"]},
            "crm": {"command": "python", "args": ["crm.py"]},
        },
    )
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [
            {
                "mode": "import",
                "tool": "lock_card",
                "module": "server",
                "callable": "lock_card",
            },
            {"mode": "service", "tool": "find_customer", "service": "crm-api"},
        ],
    }
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card", "find_customer"])
    assert refused.value.code == "compose_agent_tools_unbound"
    assert (
        "find_customer" in refused.value.detail
        and "lock_card" not in refused.value.detail
    )


def test_a_stdio_server_serving_none_of_the_tools_is_still_swapped_so_it_never_starts(
    tmp_path,
):
    """An agent whose tools all run in its own process, with a third-party stdio server in its file: the server must
    not start for real in the world, so the plan is carried and it is swapped for a stand-in that serves nothing."""
    from fi.alk.harness.releases import _code_agent_process

    source = _stdio_agent_source(tmp_path, {"search": {"command": "npx", "args": ["-y", "some-search-server"]}})
    (source / "tools.py").write_text("def lock_card(card_id):\n    pass\n", encoding="utf-8")
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [
            {
                "mode": "import",
                "tool": "lock_card",
                "module": "tools",
                "callable": "lock_card",
            }
        ],
    }
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert json.loads(process.environment[STDIO_PLAN_ENV])["servers"] == {"search": {}}
    assert (
        json.loads(process.environment["ALK_WORLD_DOOR_BINDINGS"])[0]["name"]
        == "lock_card"
    )


def test_an_mcp_file_compose_cant_read_is_refused_even_when_every_tool_is_routed(
    tmp_path,
):
    from fi.alk.harness.releases import _code_agent_process

    source = _stdio_agent_source(tmp_path)
    (source / ".mcp.json").write_text("{not json", encoding="utf-8")
    (source / "tools.py").write_text("def lock_card(card_id):\n    pass\n", encoding="utf-8")
    code_agent = {
        "runtime": _RUNTIME,
        "tool_entrypoints": [
            {
                "mode": "import",
                "tool": "lock_card",
                "module": "tools",
                "callable": "lock_card",
            }
        ],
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
            json.dumps(
                {"mcpServers": {"bank": {"command": "python", "args": ["bank.py"]}}}
            ),
            encoding="utf-8",
        )
        (source / server_folder / "bank.py").write_text(
            'import os\nURL = os.environ["BANK_API_URL"]\n', encoding="utf-8"
        )
    (source / "server.py").write_text(
        'import os\nURL = os.environ["BANK_API_URL"]\ndef lock_card(card_id):\n    pass\n',
        encoding="utf-8",
    )
    if agent_reads:
        (source / "app.py").write_text('import os\nos.getenv("BANK_API_URL")\n', encoding="utf-8")
    runtime = {**_RUNTIME, "required_environment": {"agent": ["BANK_API_URL"]}}
    code_agent = {
        "runtime": runtime,
        "tool_entrypoints": [
            {
                "mode": "import",
                "tool": "lock_card",
                "module": "server",
                "callable": "lock_card",
            }
        ],
    }
    return source, code_agent


def test_a_setting_only_the_stdio_server_reads_is_not_asked_of_the_agent(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source, code_agent = _reads_setting(tmp_path)
    process, _, _ = _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert json.loads(process.environment[STDIO_PLAN_ENV])["servers"] == {"bank": {"lock_card": "lock_card"}}


def test_a_browser_only_agent_still_needs_its_stdio_servers_setting(tmp_path):
    # A browser-only agent gets no stand-in, so the server its .mcp.json starts is real and needs its settings.
    from fi.alk.harness.releases import SITE_SERVER, _code_agent_process

    source, code_agent = _reads_setting(tmp_path)
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, [], browser_only=True, depends_on=[SITE_SERVER])
    assert refused.value.code == "compose_agent_unplanned"
    assert "target_runtime_configuration_missing" in refused.value.detail
    assert "BANK_API_URL" in refused.value.detail


def test_a_setting_the_agents_own_code_also_reads_is_still_asked_for(tmp_path):
    from fi.alk.harness.releases import _code_agent_process

    source, code_agent = _reads_setting(tmp_path, agent_reads=True)
    with pytest.raises(ReleaseError) as refused:
        _code_agent_process(source, _job(), code_agent, ["lock_card"])
    assert refused.value.code == "compose_agent_unplanned"
    assert "target_runtime_configuration_missing" in refused.value.detail
    assert "BANK_API_URL" in refused.value.detail


def test_a_setting_read_by_a_server_the_agent_does_not_start_is_still_asked_for(
    tmp_path,
):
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
        tmp_path,
        {"bank": {"command": "npx", "args": ["bank-mcp"], "env": {"BANK_TOKEN": "x"}}},
    )
    assert server_only_environment(folder, ["BANK_TOKEN", "OTHER"]) == {"BANK_TOKEN"}
    (folder / "app.py").write_text('TOKEN = "BANK_TOKEN"\n', encoding="utf-8")
    assert server_only_environment(folder, ["BANK_TOKEN"]) == set()


@pytest.mark.parametrize(
    "path, text",
    [
        ("web/agent.ts", "const url = process.env.BANK_API_URL;\n"),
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


def test_a_setting_named_only_in_version_control_or_a_dependency_folder_is_not_asked_of_the_agent(
    tmp_path,
):
    from fi.alk.harness.releases import _code_agent_process

    source, code_agent = _reads_setting(tmp_path)
    for path in (
        ".git/COMMIT_EDITMSG",
        ".venv/lib/settings.py",
        "node_modules/pkg/index.js",
    ):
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
        tmp_path,
        {"bank": {"command": "npx", "args": ["bank-mcp"], "env": {"BANK_TOKEN": "x"}}},
    )
    (folder / "agent.ts").write_text(
        "const token = process.env.BANK_TOKEN;\n", encoding="utf-8"
    )
    assert server_only_environment(folder, ["BANK_TOKEN"]) == set()


def test_a_server_module_the_agent_also_imports_keeps_the_door_in_front_of_its_tool(
    tmp_path,
):
    folder = _agent_folder(
        tmp_path, {"bank": {"command": "python", "args": ["server.py"]}}
    )
    (folder / "server.py").write_text(
        "def lock_card(card_id):\n    pass\n", encoding="utf-8"
    )
    door = [{"name": "lock_card", "module": "server", "callable": "lock_card"}]
    assert plan_stdio_servers(folder, ["lock_card"], door).moved == {"lock_card"}
    (folder / "app.py").write_text("from server import lock_card\n", encoding="utf-8")
    plan = plan_stdio_servers(folder, ["lock_card"], door)
    assert plan.servers == {"bank": {"lock_card": "lock_card"}} and plan.moved == set()


# Each: the files beside `tools/server.py` (which `.mcp.json` runs as `python -m tools.server`), and whether the
# agent's code loads that module in its own process, so the door must stay in front of `lock_card`.
_LOADS_THE_SERVER_MODULE = {
    "absolute import": ({"app.py": "from tools.server import lock_card\n"}, True),
    "absolute import as": ({"app.py": "import tools.server as bank\n"}, True),
    "from the package": ({"app.py": "from tools import server\n"}, True),
    "relative from-import": (
        {"tools/agent.py": "from .server import lock_card\n"},
        True,
    ),
    "relative package import": ({"tools/agent.py": "from . import server\n"}, True),
    "package re-export": (
        {"tools/__init__.py": "from .server import lock_card\n"},
        True,
    ),
    "parent-relative import": (
        {"tools/sub/agent.py": "from ..server import lock_card\n"},
        True,
    ),
    "importlib literal": (
        {"app.py": "import importlib\nimportlib.import_module('tools.server')\n"},
        True,
    ),
    "importlib relative literal": (
        {"app.py": "from importlib import import_module\nimport_module('.server', package='tools')\n"},
        True,
    ),
    "__import__ literal": ({"app.py": "__import__('tools.server')\n"}, True),
    "computed import name": (
        {"app.py": "import importlib, os\nimportlib.import_module(os.environ['M'])\n"},
        True,
    ),
    "file loaded by path": (
        {"app.py": "import importlib.util\nimportlib.util.spec_from_file_location('m', 'tools/server.py')\n"},
        True,
    ),
    "code run from a string": ({"app.py": "exec('import tools.server')\n"}, True),
    "an expression run from a string": (
        {"app.py": "eval(\"__import__('tools.server')\")\n"},
        True,
    ),
    "a model's own eval method": (
        {"app.py": "model = object()\nmodel.eval()\n"},
        False,
    ),
    "a data frame's own eval method": (
        {"app.py": "def f(df):\n    return df.eval('a + b')\n"},
        False,
    ),
    "a spec found by name and run": (
        {"app.py": "import importlib.util as u\ns = u.find_spec('tools.server')\nu.module_from_spec(s)\n"},
        True,
    ),
    "import_module fetched with getattr": (
        {"app.py": "import importlib\ngetattr(importlib, 'import_module')('tools.server')\n"},
        True,
    ),
    "a file compose can't parse": ({"legacy.py": "print 'py2'\n"}, True),
    "a file over the size limit": ({"big.py": "x = 1\n" * 400_000}, True),
    "an importer in a hidden folder": (
        {".agent/app.py": "from tools.server import lock_card\n"},
        True,
    ),
    "an import inside a virtual environment": (
        {".venv/lib/app.py": "from tools.server import lock_card\n"},
        False,
    ),
    "src layout": ({"src/app.py": "from tools.server import lock_card\n"}, True),
    "src layout relative import": (
        {"src/tools/agent.py": "from .server import lock_card\n"},
        True,
    ),
    "a relative import above the top": (
        {"agent.py": "from ..tools.server import lock_card\n"},
        False,
    ),
    "nothing imports it": ({"app.py": "import json\n"}, False),
    "type-checking-only import": (
        {"app.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from tools.server import lock_card\n"},
        False,
    ),
    "a module with a longer name": ({"app.py": "import tools.server_utils\n"}, False),
    "another package's relative import": (
        {"other/agent.py": "from .server import lock_card\n"},
        False,
    ),
    "the server's own import of itself": (
        {"tools/server.py": "from tools.server import lock_card\n"},
        False,
    ),
}


@pytest.mark.parametrize(
    "files, loaded",
    _LOADS_THE_SERVER_MODULE.values(),
    ids=_LOADS_THE_SERVER_MODULE.keys(),
)
def test_a_server_module_the_agents_code_loads_in_any_form_keeps_the_door(
    tmp_path, files, loaded
):
    folder = _agent_folder(
        tmp_path,
        {
            "bank": {
                "command": "python",
                "args": ["-m", "tools.server"],
                "env": {"BANK_KEY": "x"},
            }
        },
    )
    (folder / "tools").mkdir()
    (folder / "tools" / "server.py").write_text(
        "import os\nKEY = os.environ['BANK_KEY']\ndef lock_card(card_id):\n    pass\n",
        encoding="utf-8",
    )
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    door = [{"name": "lock_card", "module": "tools.server", "callable": "lock_card"}]
    plan = plan_stdio_servers(folder, ["lock_card"], door)
    assert plan.servers == {"bank": {"lock_card": "lock_card"}}
    assert plan.moved == (set() if loaded else {"lock_card"})
    # A module the agent's process loads reads its settings there too, so they stay asked for.
    assert server_only_environment(folder, ["BANK_KEY"]) == (set() if loaded else {"BANK_KEY"})


# --- the rewrite at spawn --------------------------------------------------------------------------------------------


def test_the_rewrite_replaces_stdio_servers_and_keeps_everything_else():
    data = {
        "mcpServers": {
            "bank": {
                "command": "python",
                "args": ["server.py"],
                "env": {"BANK_KEY": "x"},
            },
            "docs": {"type": "http", "url": "http://docs"},
        },
        "other": {"kept": True},
    }
    rewritten = rewrite_config(
        data,
        {"bank": {"lock_card": "lock_card"}},
        interpreter="/usr/bin/python3",
        stand_in="/w/s.py",
        world_url="http://w:1",
    )
    assert rewritten["other"] == {"kept": True}
    assert rewritten["mcpServers"]["docs"] == data["mcpServers"]["docs"]
    bank = rewritten["mcpServers"]["bank"]
    assert bank["command"] == "/usr/bin/python3" and bank["args"] == ["-I", "/w/s.py"]
    assert bank["env"][WORLD_MCP_URL_ENV] == "http://w:1"
    assert json.loads(bank["env"]["ALK_MCP_STDIO_TOOLS"]) == {"lock_card": "lock_card"}
    assert "BANK_KEY" not in bank["env"]


def _spawn(
    tmp_path: Path,
    build_dir: Path,
    world_index: int,
    address: str,
    captured: dict[str, Any],
    plan: str | None = None,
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
        ordinals={"agent": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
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


def test_each_world_gets_its_own_rewritten_copy_and_the_shared_tree_is_untouched(
    tmp_path,
):
    build_dir, original = _build(tmp_path)
    captured: dict[int, Any] = {}
    _spawn(tmp_path, build_dir, 0, "http://127.0.0.1:15001", captured)
    _spawn(tmp_path, build_dir, 1, "http://127.0.0.1:15002", captured)
    assert (build_dir / ".mcp.json").read_bytes() == original
    for index, address in (
        (0, "http://127.0.0.1:15001"),
        (1, "http://127.0.0.1:15002"),
    ):
        cwd = captured[index]["cwd"]
        assert cwd != build_dir
        bank = json.loads((cwd / ".mcp.json").read_text())["mcpServers"]["bank"]
        assert bank["env"][WORLD_MCP_URL_ENV] == address
        assert Path(bank["args"][1]).is_file()
        # The agent itself is given neither the plan nor the address.
        assert (
            STDIO_PLAN_ENV not in captured[index]["env"]
            and WORLD_MCP_URL_ENV not in captured[index]["env"]
        )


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
    assert [(name, status) for name, _, status in world.calls] == [
        ("lock_card", "refused"),
        ("verify_caller", "ok"),
    ]


def _poison_binaries(bin_dir: Path, names: tuple[str, ...], sentinel: Path) -> None:
    import stat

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
    [
        (
            "single_server_passthrough",
            _EXACT_SLACK,
            [],
            False,
            "slack",
            ["lock_card", "verify_caller"],
            ("verify_caller", "verify_caller"),
        ),
        ("runtime_validation_slack_npx", _EXACT_SLACK, [], True, "slack", [], None),
        (
            "runtime_validation_full_lane_slack_npx",
            _EXACT_SLACK,
            [],
            True,
            "slack",
            [],
            None,
        ),
        (
            "multi_server_prefixed_and_http",
            {
                **_EXACT_SLACK,
                "bank": {"command": "uvx", "args": ["mcp-server-bank"]},
                "docs": {"type": "http", "url": "http://docs.local/mcp"},
            },
            ["mcp__bank__lookup"],
            False,
            "bank",
            ["lookup"],
            ("lookup", "mcp__bank__lookup"),
        ),
    ],
    ids=[
        "single_server_passthrough",
        "runtime_validation_slack_npx",
        "runtime_validation_full_lane_slack_npx",
        "multi_server_prefixed_and_http",
    ],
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

    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.mcp_stdio_plan import STDIO_VALIDATION_ENV

    sentinel = tmp_path / "poison.log"
    _poison_binaries(tmp_path / "bin", ("npx", "uvx", "node"), sentinel)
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
        (authoring / "scenarios" / "s1").mkdir(parents=True)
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
        (authoring / "handlers").mkdir(exist_ok=True)
        (authoring / "handlers" / "verify_caller.py").write_text(
            "def handle(args, db): return {'ok': True}\n", encoding="utf-8"
        )
        job = HarnessJob(
            job_id="j",
            run_id="r",
            execution="hosted",
            runtime={"isolation": "dedicated_vm"},
            source={"kind": "archive", "archive_artifact_id": "s"},
            agent={"connector": "auto", "config": {"name": "a"}},
            scenario_count=1,
        )
        bundle = author_bundle_v2(
            source=source,
            job=job,
            authoring=authoring,
            output=tmp_path / "work/runtime-validation-1/bundle",
            include_scenarios=(case_id == "runtime_validation_full_lane_slack_npx"),
        )
        proc = next(
            p for p in bundle.processes if p.name == bundle.runtime.control_service
        )
        assert STDIO_PLAN_ENV in proc.environment
        assert STDIO_VALIDATION_ENV not in proc.environment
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
    spawned = pr.spawn_source_process(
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
        runtime_validation=validation,
    )
    assert spawned.stubbed_stdio_mcp is validation

    rewritten = json.loads((captured["cwd"] / ".mcp.json").read_text(encoding="utf-8"))
    entry = rewritten["mcpServers"][target]
    assert entry["args"][1].endswith("world_mcp_stdio.py")
    assert ("docs" not in rewritten["mcpServers"]) or rewritten["mcpServers"]["docs"][
        "type"
    ] == "http"
    if validation:
        assert entry["env"].get(STDIO_VALIDATION_ENV) == "1"
        assert STDIO_VALIDATION_ENV not in captured["env"]

    async def exercise() -> tuple[str, list[str], Any]:
        async with stdio_client(
            StdioServerParameters(
                command=entry["command"], args=entry["args"], env=entry["env"]
            )
        ) as (r, w):
            async with ClientSession(r, w) as s:
                init = await s.initialize()
                listed = await s.list_tools()
                if validation:
                    val_call = await s.call_tool(
                        "slack_post_message", {"channel_id": "C1"}
                    )
                    return (
                        init.model_dump(by_alias=True)["serverInfo"]["name"],
                        [t.name for t in listed.tools],
                        val_call,
                    )
                if call_pair:
                    res = await s.call_tool(
                        call_pair[0],
                        {"pin": "1234"}
                        if call_pair[0] == "verify_caller"
                        else {"channel_id": "C1"},
                    )
                    if call_pair[0] == "verify_caller":
                        assert res.isError is False
                    else:
                        assert call_pair[1] in res.content[0].text
                return (
                    init.model_dump(by_alias=True)["serverInfo"]["name"],
                    sorted(t.name for t in listed.tools),
                    None,
                )

    server_name, listed_tools, val_call = asyncio.run(exercise())
    assert not sentinel.exists()
    assert server_name == target
    if validation:
        assert listed_tools == []
        assert val_call is not None and val_call.isError is True
        assert "not available during validation" in val_call.content[0].text
    else:
        assert all(t in listed_tools for t in expected_tools)
        if call_pair and call_pair[0] == "verify_caller":
            assert world.calls[-1][0] == call_pair[1]


def test_process_without_plan_outside_validation_keeps_real_mcp_config(
    tmp_path: Path,
) -> None:
    """A process spawned without ALK_MCP_STDIO_PLAN outside validation is never
    rewritten to validation mode and keeps its real `.mcp.json`."""
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    build_dir = tmp_path / "build/agent"
    build_dir.mkdir(parents=True)
    original = {"mcpServers": _EXACT_SLACK}
    (build_dir / ".mcp.json").write_text(json.dumps(original), encoding="utf-8")
    proc = SourceProcess(
        name="agent",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=["node", "agent.js"],
        environment={},
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )
    captured: dict[str, Any] = {}
    ports = pr.PortPlan(
        ordinals={"agent": 0},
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
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=lambda argv, *, cwd, env, log_path, user=None, group=None: (
            captured.update(cwd=Path(cwd), env=dict(env))
            or type("_H", (), {"pid": 1})()
        ),
    )
    assert captured["cwd"] == build_dir
    assert json.loads((build_dir / ".mcp.json").read_text(encoding="utf-8")) == original


def test_multi_server_zero_tool_plan_has_no_passthrough(tmp_path: Path) -> None:
    """Passthrough applies only when there is a single stdio server."""
    (tmp_path / ".mcp.json").write_text(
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
    plan = plan_stdio_servers(tmp_path, [], [])
    assert plan is not None
    assert plan.passthrough == frozenset()
    assert plan.servers == {"slack": {}, "crm": {}}


def test_release_gate_allows_zero_tool_passthrough_and_refuses_unbound_prefix_tool(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.job import HarnessJob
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
        "passthrough": ["slack"],
        "servers": {"slack": {}},
    }
    assert proc.environment[WORLD_MCP_URL_ENV] == "{{WORLD_MCP_URL}}"
    assert proc.depends_on == ["world-mcp"]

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

    source_multi_zero = tmp_path / "multi_zero"
    source_multi_zero.mkdir()
    (source_multi_zero / "requirements.txt").write_text("mcp\n", encoding="utf-8")
    (source_multi_zero / "agent.py").write_text("", encoding="utf-8")
    (source_multi_zero / ".mcp.json").write_text(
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
    with pytest.raises(ReleaseError) as refused_multi:
        _code_agent_process(
            source_multi_zero,
            job,
            {"runtime": runtime, "tool_entrypoints": []},
            [],
        )
    assert refused_multi.value.code == "compose_agent_tools_unbound"


def test_validation_stdio_plan_leaves_outside_root_untouched_and_records_limitation(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace
    from fi.alk.harness import authoring_runtime_validation as arv
    from fi.alk.harness import certification
    from fi.alk.harness.bundle_author_v2 import _SOURCE_PROCESS_WRAPPER
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.certification import CheckStatus

    outside = tmp_path / "outside"
    outside.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()

    def _build_and_spawn(folder: str, tag: str) -> dict[str, Any]:
        build_dir = tmp_path / f"build-{tag}"
        build_dir.mkdir()
        (build_dir / "linked").symlink_to(sibling)
        proc = SourceProcess(
            name="agent",
            kind="source",
            working_directory=".",
            build_commands=[],
            run_command=[*_SOURCE_PROCESS_WRAPPER, folder, "python3", "agent.py"],
            environment={},
            secret_purposes=[],
            user=ProcessUser.SVC_TOOLS,
            depends_on=[],
        )
        captured: dict[str, Any] = {}
        ports = pr.PortPlan(
            ordinals={"agent": 0},
            job_shared=frozenset(),
            fixed_ports={},
            effective_instances=1,
            degraded_reason=None,
        )
        spawned = pr.spawn_source_process(
            proc,
            build_dir=build_dir,
            world_dir=tmp_path / f"worlds-{tag}/w0/agent",
            world_index=0,
            port_plan=ports,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=lambda argv, *, cwd, env, log_path, user=None, group=None: (
                captured.update(cwd=Path(cwd), env=dict(env))
                or type("_H", (), {"pid": 1})()
            ),
            runtime_validation=True,
        )
        assert spawned.stubbed_stdio_mcp is False
        assert captured["cwd"] == build_dir
        return captured

    # No .mcp.json: outside-root or symlinked-sibling start folders are left untouched.
    _build_and_spawn("../outside", "none-cd")
    _build_and_spawn("linked", "none-sym")

    # Case 4b: http/sse-only .mcp.json outside root -> untouched, no error, no stdio warning.
    http_only = {"mcpServers": {"docs": {"type": "http", "url": "http://docs.local/mcp"}}}
    (outside / ".mcp.json").write_text(json.dumps(http_only), encoding="utf-8")
    (sibling / ".mcp.json").write_text(json.dumps(http_only), encoding="utf-8")
    with caplog.at_level("WARNING"):
        _build_and_spawn("../outside", "http-cd")
        _build_and_spawn("linked", "http-sym")
    assert "could not be stubbed" not in caplog.text

    # Case 4: stdio .mcp.json outside root (cd .. or symlink) -> untouched, warning logged, limitation recorded.
    (outside / ".mcp.json").write_text(json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8")
    (sibling / ".mcp.json").write_text(json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8")
    caplog.clear()
    with caplog.at_level("WARNING"):
        _build_and_spawn("../outside", "stdio-cd")
        _build_and_spawn("linked", "stdio-sym")
    assert "could not be stubbed" in caplog.text
    assert json.loads((outside / ".mcp.json").read_text(encoding="utf-8")) == {"mcpServers": _EXACT_SLACK}
    assert json.loads((sibling / ".mcp.json").read_text(encoding="utf-8")) == {"mcpServers": _EXACT_SLACK}

    source = tmp_path / "source-lim"
    source.mkdir()
    (source / "linked").symlink_to(sibling)
    captured: dict[str, Any] = {}

    class _Store:
        def __init__(self, _job):
            pass

        def read_source_model(self):
            return SimpleNamespace(fingerprint="sha256:" + "b" * 64, engine="none")

        def read_world_ir(self):
            return SimpleNamespace(fingerprint="sha256:" + "c" * 64)

        def write_runtime_evidence(self, evidence):
            captured["evidence"] = evidence

        def write_tool_certification(self, _report):
            pass

        def write_action_certification(self, _report):
            pass

    monkeypatch.setattr(certification, "GenericHarnessArtifactStore", _Store)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text("{}", encoding="utf-8")
    proc_lim = SourceProcess(
        name="agent",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=[*_SOURCE_PROCESS_WRAPPER, "linked", "python3", "agent.py"],
        environment={},
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )
    manifest = SimpleNamespace(
        provenance=SimpleNamespace(source_digest="a" * 64),
        digest="sha256:" + "d" * 64,
        runtime=SimpleNamespace(control_service="agent"),
        processes=(proc_lim,),
    )
    arv._write_runtime_evidence(
        job=SimpleNamespace(),
        authoring=authoring,
        manifest=manifest,
        source=source,
        count=1,
        external_provider=False,
        tool_report=SimpleNamespace(certified_or_runtime_only=1, total=1),
        action_report=SimpleNamespace(passed=1, certified=1, executable=1, total=1),
        reset_equivalence=CheckStatus.PASSED,
        world_isolation=CheckStatus.NOT_APPLICABLE,
        chat_ingress=CheckStatus.PASSED,
    )
    assert any(
        "outside the source root" in item for item in captured["evidence"].limitations
    )


def test_validate_once_passes_runtime_validation_to_provider_and_leaves_bundle_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import authoring_runtime_validation as arv
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.mcp_stdio_plan import STDIO_VALIDATION_ENV

    source = tmp_path / "source"
    source.mkdir()
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8"
    )
    (source / "agent.py").write_text("", encoding="utf-8")
    (source / "requirements.txt").write_text("langgraph\nmcp\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "scenarios" / "s1").mkdir(parents=True)
    (authoring / "handlers").mkdir()
    (authoring / "handlers" / "verify_caller.py").write_text(
        "def handle(args, db): return {'ok': True}\n", encoding="utf-8"
    )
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
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text("{}", encoding="utf-8")
    job = HarnessJob(
        job_id="j",
        run_id="r",
        execution="hosted",
        runtime={"isolation": "dedicated_vm"},
        source={"kind": "archive", "archive_artifact_id": "s"},
        agent={"connector": "auto", "config": {"name": "a"}},
        scenario_count=1,
    )
    captured: dict[str, Any] = {}
    orig_provider_cls = pr.ProcessRuntimeProvider

    class _Provider(orig_provider_cls):
        def __init__(self, *args, **kwargs):
            captured["runtime_validation"] = kwargs.get("runtime_validation")
            super().__init__(*args, **kwargs)

        async def provision(self, manifest, **_kwargs):
            captured["manifest"] = manifest
            raise RuntimeError("probe_done")

        async def close(self, **_kwargs) -> None:
            pass

    monkeypatch.setattr(pr, "ProcessRuntimeProvider", _Provider)
    with pytest.raises(arv.RuntimeValidationError, match="probe_done"):
        asyncio.run(
            arv.validate_once(
                job=job,
                source=source,
                authoring=authoring,
                secrets_path=secrets_path,
                local_runtime=True,
                readiness_only=False,
            )
        )
    assert captured["runtime_validation"] is True
    manifest = captured["manifest"]
    proc = next(p for p in manifest.processes if p.name == manifest.runtime.control_service)
    assert STDIO_PLAN_ENV in proc.environment
    assert STDIO_VALIDATION_ENV not in proc.environment
    assert any(p.name == "world-mcp" for p in manifest.processes)


def test_user_built_bundle_rewrites_npx_stdio_server_and_reaches_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, world
) -> None:
    """User-built Bundle V2 plans stdio MCP servers at authoring time, never writes
    ALK_MCP_STDIO_VALIDATION to disk, and in a real run (runtime_validation=False)
    rewrites `.mcp.json` to `world_mcp_stdio.py` so tools reach the world without `npx`."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.mcp_stdio_plan import STDIO_VALIDATION_ENV, WORLD_MCP_URL_ENV

    sentinel = tmp_path / "real-npx.log"
    _poison_binaries(tmp_path / "bin", ("npx",), sentinel)
    monkeypatch.setenv(
        "PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"
    )

    source = tmp_path / "source"
    source.mkdir()
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8"
    )
    (source / "agent.py").write_text("", encoding="utf-8")
    (source / "requirements.txt").write_text("langgraph\nmcp\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "scenarios" / "s1").mkdir(parents=True)
    (authoring / "handlers").mkdir()
    (authoring / "handlers" / "verify_caller.py").write_text(
        "def handle(args, db): return {'ok': True}\n", encoding="utf-8"
    )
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
        scenario_count=1,
    )
    bundle_dir = tmp_path / "bundle"
    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=bundle_dir,
        include_scenarios=True,
    )
    # (a) Bundle on disk never contains ALK_MCP_STDIO_VALIDATION, and wires world-mcp.
    for path in bundle_dir.rglob("*"):
        if path.is_file() and path.suffix in {".json", ".yaml", ".yml", ".toml", ".env"}:
            text = path.read_text(encoding="utf-8", errors="replace")
            assert STDIO_VALIDATION_ENV not in text, f"{STDIO_VALIDATION_ENV} leaked into {path}"
    assert any(p.name == "world-mcp" for p in bundle.processes)
    assert "world_mcp" in bundle.capabilities
    assert (bundle_dir / "generated" / "tool-server" / "tools.json").is_file()

    proc = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    assert STDIO_PLAN_ENV in proc.environment
    assert proc.environment.get(WORLD_MCP_URL_ENV) == "{{WORLD_MCP_URL}}"

    build_dir = tmp_path / "build/agent"
    build_dir.mkdir(parents=True)
    (build_dir / ".mcp.json").write_text(
        json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8"
    )
    (build_dir / "agent.py").write_text("", encoding="utf-8")

    # (b) A real run (runtime_validation=False) rewrites .mcp.json to world_mcp_stdio.py
    #     and routes tool calls to the world without ever invoking npx.
    captured: dict[str, Any] = {}
    ports = pr.PortPlan(
        ordinals={proc.name: 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    spawned = pr.spawn_source_process(
        proc,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds/w0/agent",
        world_index=0,
        port_plan=ports,
        configuration_addresses={"WORLD_MCP_URL": world.url},
        secret_values={},
        secret_purposes={},
        runner=lambda argv, *, cwd, env, log_path, user=None, group=None: (
            captured.update(cwd=Path(cwd), env=dict(env))
            or type("_H", (), {"pid": 1})()
        ),
        runtime_validation=False,
    )
    assert spawned.stubbed_stdio_mcp is False
    cfg = json.loads((captured["cwd"] / ".mcp.json").read_text(encoding="utf-8"))
    slack = cfg["mcpServers"]["slack"]
    assert slack["command"] != "npx"
    assert slack["args"][1].endswith("world_mcp_stdio.py")

    async def _roundtrip() -> None:
        server = StdioServerParameters(
            command=slack["command"],
            args=slack["args"],
            env=slack["env"],
        )
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                names = {t.name for t in listed.tools}
                assert "verify_caller" in names
                res = await session.call_tool("verify_caller", {})
                assert res.isError is False

    asyncio.run(_roundtrip())
    assert not sentinel.exists()
    assert world.calls[-1][0] == "verify_caller"


def _spawn_world_two_source_processes(
    tmp_path: Path, *, runtime_validation: bool, worlds: tuple[int, ...] = (0,)
) -> tuple[pr.WorldSpawnResult, dict[str, dict[str, Any]]]:
    """Spawn the world once for each index in `worlds`, in order (an index given twice is started again, as a
    reset or a retry does). Returns the last result, each process's last launch, and under `"control launches"`
    every launch of the control process."""
    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.job import HarnessJob

    source = tmp_path / "source"
    source.mkdir()
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8"
    )
    (source / "agent.py").write_text("", encoding="utf-8")
    (source / "requirements.txt").write_text("langgraph\nmcp\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "scenarios" / "s1").mkdir(parents=True)
    (authoring / "handlers").mkdir()
    (authoring / "handlers" / "verify_caller.py").write_text(
        "def handle(args, db): return {'ok': True}\n", encoding="utf-8"
    )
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
        scenario_count=1,
    )
    manifest = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=tmp_path / "bundle",
        include_scenarios=True,
    )
    control_name = manifest.runtime.control_service
    control_proc = next(p for p in manifest.processes if p.name == control_name)
    helper = SourceProcess(
        name="helper",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=["python3", "helper.py"],
        environment={},
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )
    from fi.alk.harness.mcp_stdio_plan import WORLD_MCP_URL_ENV

    control_update: dict[str, Any] = {"depends_on": [], "started_check": None}
    if runtime_validation:
        control_update["environment"] = {
            k: v for k, v in control_proc.environment.items() if k != WORLD_MCP_URL_ENV
        }
    manifest = manifest.model_copy(
        update={
            "processes": (
                control_proc.model_copy(update=control_update),
                helper,
            ),
            "capabilities": (
                {}
                if runtime_validation
                else {
                    k: v
                    for k, v in manifest.capabilities.items()
                    if k == "world_mcp"
                }
            ),
        }
    )
    work_dir = tmp_path / "work"
    for proc in manifest.processes:
        bdir = pr.build_tree_dir(work_dir, proc.name)
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / ".mcp.json").write_text(
            json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8"
        )
        (bdir / "agent.py").write_text("", encoding="utf-8")
        (bdir / "helper.py").write_text("", encoding="utf-8")

    spawned_cmds: dict[str, dict[str, Any]] = {}

    def _runner(argv, *, cwd, env, log_path, user=None, group=None):
        key = "helper" if "helper.py" in " ".join(argv) else control_name
        spawned_cmds[key] = {"cwd": Path(cwd), "env": dict(env)}
        if key == control_name:
            config = json.loads((Path(cwd) / ".mcp.json").read_text(encoding="utf-8"))
            spawned_cmds.setdefault("control launches", []).append(config["mcpServers"]["slack"])
        return type("_H", (), {"pid": 1, "is_running": lambda _self: True})()

    ordinals = {p.name: i for i, p in enumerate(manifest.processes)}
    if not runtime_validation:
        ordinals["world-mcp"] = len(ordinals)
    plan = pr.PortPlan(
        ordinals=ordinals,
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=max(worlds) + 1,
        degraded_reason=None,
    )
    context = pr.SpawnContext(
        work_directory=work_dir,
        port_plan=plan,
        credentials={},
        secret_values={},
        secret_purposes={},
        runner=_runner,
        runtime_validation=runtime_validation,
    )
    for world_index in worlds:
        result = pr.spawn_world(manifest, world_index=world_index, context=context)
    return result, spawned_cmds


def test_every_start_of_a_world_reads_the_sealed_plan_again(tmp_path: Path) -> None:
    """Every run kind starts the agent through `spawn_world` from the same sealed manifest: a world's first start,
    its start again (a reset between scenarios or trials, a retry), and a second world beside it. Each one starts
    the stand-in, never `npx`, pointed at its own world's endpoint."""
    _, spawned = _spawn_world_two_source_processes(tmp_path, runtime_validation=False, worlds=(0, 0, 1))
    first, again, second_world = spawned["control launches"]
    for slack in (first, again, second_world):
        assert slack["command"] != "npx"
        assert slack["args"][1].endswith("world_mcp_stdio.py")
        assert slack["env"][WORLD_MCP_URL_ENV]
    assert again["env"][WORLD_MCP_URL_ENV] == first["env"][WORLD_MCP_URL_ENV]
    assert second_world["env"][WORLD_MCP_URL_ENV] != first["env"][WORLD_MCP_URL_ENV]


def test_spawn_world_default_context_rewrites_only_control_service(tmp_path: Path) -> None:
    result, spawned_cmds = _spawn_world_two_source_processes(
        tmp_path, runtime_validation=False
    )
    control_name = next(n for n in result.handles if n != "helper")
    assert result.handles[control_name].stubbed_stdio_mcp is False
    assert result.handles["helper"].stubbed_stdio_mcp is False

    control_cfg = json.loads(
        (spawned_cmds[control_name]["cwd"] / ".mcp.json").read_text(encoding="utf-8")
    )
    assert control_cfg["mcpServers"]["slack"]["args"][1].endswith("world_mcp_stdio.py")

    helper_cfg = json.loads(
        (spawned_cmds["helper"]["cwd"] / ".mcp.json").read_text(encoding="utf-8")
    )
    assert helper_cfg["mcpServers"]["slack"]["command"] == "npx"


def test_spawn_world_runtime_validation_stubs_only_control_service(
    tmp_path: Path,
) -> None:
    result, spawned_cmds = _spawn_world_two_source_processes(
        tmp_path, runtime_validation=True
    )
    control_name = next(n for n in result.handles if n != "helper")
    assert result.handles[control_name].stubbed_stdio_mcp is True
    assert result.handles["helper"].stubbed_stdio_mcp is False

    control_cfg = json.loads(
        (spawned_cmds[control_name]["cwd"] / ".mcp.json").read_text(encoding="utf-8")
    )
    assert control_cfg["mcpServers"]["slack"]["args"][1].endswith("world_mcp_stdio.py")

    helper_cfg = json.loads(
        (spawned_cmds["helper"]["cwd"] / ".mcp.json").read_text(encoding="utf-8")
    )
    assert helper_cfg["mcpServers"]["slack"]["command"] == "npx"


# --- Group B (B5 + B2): language/browser-only gates, local-script preservation, handler imports, no leaks -----


def test_plan_process_stdio_servers_skips_non_python_and_browser_only(tmp_path: Path) -> None:
    from fi.alk.harness.mcp_stdio_plan import plan_process_stdio_servers

    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"bank": {"command": "python", "args": ["server.py"]}}}),
        encoding="utf-8",
    )
    assert plan_process_stdio_servers(tmp_path, ["node", "index.js"], language="node").plan is None
    assert (
        plan_process_stdio_servers(
            tmp_path, ["python", "agent.py"], language="python", browser_only=True
        ).plan
        is None
    )
    assert plan_process_stdio_servers(tmp_path, ["python", "agent.py"], language="python").plan is not None


def _plan_with_control(command: list[str], *, name: str = "agent", door: bool = False, database: bool = False):
    """A plan with one control process, the world's door beside it when `door` and its database when `database`."""
    from fi.alk.harness.bundle_author_v2 import EnvironmentPlanV2, _managed_world_db, _world_door_process
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    proc = SourceProcess(
        name=name,
        working_directory=".",
        source_origin="repository",
        run_command=command,
        environment={},
        user=ProcessUser.SVC_AGENT,
        depends_on=[],
    )
    return EnvironmentPlanV2(
        packaging="native",
        control_service=name,
        processes=(
            *([_managed_world_db()] if database else []),
            proc,
            *([_world_door_process([]).model_copy(update={"depends_on": []})] if door else []),
        ),
        capabilities={},
        readiness=(),
    )


def test_with_stdio_mcp_skips_node_and_browser_only_agents(tmp_path: Path) -> None:
    from fi.alk.harness.bundle_author_v2 import with_stdio_mcp

    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"slack": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-slack"]}}}),
        encoding="utf-8",
    )
    contract = {
        "tools": [{"name": "verify_caller", "description": "verify", "args": []}],
        "tool_entrypoints": [
            {"tool": "verify_caller", "mode": "import", "module": "agent", "callable": "verify_caller"}
        ],
    }
    node_plan = with_stdio_mcp(_plan_with_control(["node", "index.js"]), tmp_path, contract, language="node")
    assert all(p.name != "world-mcp" for p in node_plan.processes)
    assert STDIO_PLAN_ENV not in node_plan.processes[0].environment

    browser_plan = with_stdio_mcp(
        _plan_with_control(["python", "agent.py"]),
        tmp_path,
        {"environment_needs": ["browser"], "tools": [], "tool_entrypoints": []},
        language="python",
    )
    assert all(p.name != "world-mcp" for p in browser_plan.processes)
    assert STDIO_PLAN_ENV not in browser_plan.processes[0].environment


def test_with_stdio_mcp_swaps_only_servers_the_sandbox_cant_start_with_the_tools_the_world_serves(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import with_stdio_mcp

    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "bank": {"command": "npx", "args": ["-y", "bank-mcp"]},
                    "local": {"command": "python", "args": ["local_helper.py"]},
                }
            }
        ),
        encoding="utf-8",
    )
    def swapped(plan: Any) -> dict[str, Any]:
        control = next(p for p in plan.processes if p.name == "agent")
        return json.loads(control.environment[STDIO_PLAN_ENV])["servers"]

    # Empty world: the sandbox can't start `bank`, so it is swapped with no tools; `local` is not touched.
    empty_plan = with_stdio_mcp(
        _plan_with_control(["python", "agent.py"]),
        tmp_path,
        {"tools": [], "tool_entrypoints": []},
    )
    assert swapped(empty_plan) == {"bank": {}}

    # The world serves neither of `bank`'s tools: swapped, and the stand-in lists none of them.
    partial_plan = with_stdio_mcp(
        _plan_with_control(["python", "agent.py"]),
        tmp_path,
        {
            "tools": [{"name": "mcp__bank__a"}, {"name": "mcp__bank__b"}],
            "tool_entrypoints": [
                {"tool": "mcp__bank__a", "mode": "import", "module": "agent", "callable": "a"}
            ],
        },
    )
    assert swapped(partial_plan) == {"bank": {}}

    # A door-bound (in-process) tool is not served by world-mcp, so the stand-in does not list it.
    door_only_plan = with_stdio_mcp(
        _plan_with_control(["python", "agent.py"]),
        tmp_path,
        {
            "tools": [{"name": "mcp__bank__a"}],
            "tool_entrypoints": [
                {"tool": "mcp__bank__a", "mode": "import", "module": "agent", "callable": "a"}
            ],
        },
    )
    assert swapped(door_only_plan) == {"bank": {}}

    # Full coverage for `bank` by the world's authored tools, none for `local`: only `bank` is in
    # STDIO_PLAN_ENV, `local` stays untouched.
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "tools.json").write_text(
        json.dumps([{"name": "mcp__bank__a", "description": "a", "parameters": {}}]),
        encoding="utf-8",
    )
    mixed_plan = with_stdio_mcp(
        _plan_with_control(["python", "agent.py"], database=True),
        tmp_path,
        {"tools": [{"name": "mcp__bank__a"}], "tool_entrypoints": []},
        authoring=authoring,
    )
    assert any(p.name == "world-mcp" for p in mixed_plan.processes)
    control = next(p for p in mixed_plan.processes if p.name == "agent")
    planned = json.loads(control.environment[STDIO_PLAN_ENV])
    assert list(planned["servers"]) == ["bank"]
    rewritten = rewrite_config(
        json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8")),
        planned["servers"],
        interpreter=sys.executable,
        stand_in=str(STAND_IN),
        world_url="http://127.0.0.1:8090",
    )
    assert rewritten["mcpServers"]["bank"]["args"][1].endswith("world_mcp_stdio.py")
    assert rewritten["mcpServers"]["local"] == {"command": "python", "args": ["local_helper.py"]}


@pytest.mark.parametrize(
    "server",
    [
        {"command": "python", "args": ["server.py"]},
        {"command": "uvx", "args": ["some-mcp-server"]},
    ],
)
def test_runnable_mapped_server_is_never_swapped_and_keeps_its_tools(tmp_path: Path, server: dict) -> None:
    """A server the sandbox can start (python, uvx) keeps running as on dev even when the world serves every tool
    it maps: no world-mcp, and its tools stay runtime-owned."""
    from fi.alk.harness.bundle_author_v2 import with_stdio_mcp
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.tools import _stdio_mcp_tools

    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"bank": server}}), encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "tools.json").write_text(
        json.dumps([{"name": "mcp__bank__a", "description": "a", "parameters": {}}]), encoding="utf-8"
    )
    plan = with_stdio_mcp(
        _plan_with_control(["python", "agent.py"]),
        tmp_path,
        {"tools": [{"name": "mcp__bank__a"}], "tool_entrypoints": []},
        authoring=authoring,
    )
    assert all(p.name != "world-mcp" for p in plan.processes)
    assert STDIO_PLAN_ENV not in plan.processes[0].environment
    contract = AgentContract.model_validate(
        {
            "tools": [{"name": "mcp__bank__a"}],
            "runtime": {"language": "python", "command": ["python", "agent.py"]},
        }
    )
    assert _stdio_mcp_tools(contract, str(tmp_path)) == set()


def test_world_mcp_never_imports_bundle_source(tmp_path: Path) -> None:
    """world-mcp runs as the tools user with the world's DATABASE_URL: a module the agent ships (here a bundle
    `uvloop.py`) must never be imported into it."""
    bundle = tmp_path / "bundle"
    tool_server = bundle / "generated" / "tool-server"
    (tool_server / "handlers").mkdir(parents=True)
    (tool_server / "tools.json").write_text("[]", encoding="utf-8")
    marker = tmp_path / "ran.txt"
    for folder in (bundle, bundle / "src", tool_server):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "uvloop.py").write_text(
            f"open({str(marker)!r}, 'w').write('ran')\n", encoding="utf-8"
        )
    probe = (
        "import runpy, sys\n"
        "sys.argv = ['world_mcp']\n"
        "import fi.alk.harness.world_mcp as m\n"
        "import uvicorn\n"
        "uvicorn.run = lambda *a, **k: None\n"
        "m.main()\n"
        "try:\n    import uvloop\nexcept ImportError:\n    pass\n"
        f"open({str(tmp_path / 'path.txt')!r}, 'w').write(chr(10).join(sys.path))\n"
    )
    env = {**os.environ, "PORT": "0", "DATABASE_URL": "", "PYTHONSAFEPATH": "1"}
    subprocess.run(
        [sys.executable, "-P", "-c", probe],
        cwd=tool_server,
        env=env,
        check=False,
        capture_output=True,
        timeout=60,
    )
    assert not marker.exists()
    seen = (tmp_path / "path.txt").read_text(encoding="utf-8").splitlines()
    assert not any(Path(entry).resolve().is_relative_to(bundle.resolve()) for entry in seen if entry)


def test_user_built_bundle_unreadable_mcp_json_falls_back_to_base_behaviour(
    tmp_path: Path,
) -> None:
    """B4: an unreadable `.mcp.json` in user-built Bundle V2 falls back to base behaviour without raising."""
    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.job import HarnessJob

    source = tmp_path / "source"
    source.mkdir()
    (source / ".mcp.json").write_text("{not json", encoding="utf-8")
    (source / "agent.py").write_text("", encoding="utf-8")
    (source / "requirements.txt").write_text("langgraph\nmcp\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "scenarios" / "s1").mkdir(parents=True)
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
        scenario_count=1,
    )
    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=tmp_path / "bundle",
        include_scenarios=True,
    )
    proc = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    assert STDIO_PLAN_ENV not in proc.environment
    assert not any(p.name == "world-mcp" for p in bundle.processes)


@real_postgres
def test_user_built_bundle_boots_real_world_mcp_and_reaches_handler(
    tmp_path: Path,
    door_worlds,  # noqa: F811
) -> None:
    """Boot the real `world-mcp` process from `author_bundle_v2` output (`tools.json` + handler)
    and call a stood-in tool over MCP (`tools/list` non-empty, call reaches world handler). The agent
    runs no tool of its own, so the bundle has no door and world-mcp has the world's own database."""
    _superuser, world_url, _door_url, _reset = door_worlds(False)
    import urllib.request

    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.job import HarnessJob

    source = tmp_path / "source"
    source.mkdir()
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8"
    )
    (source / "agent.py").write_text("", encoding="utf-8")
    (source / "requirements.txt").write_text("langgraph\nmcp\n", encoding="utf-8")

    authoring = tmp_path / "authoring"
    (authoring / "scenarios" / "s1").mkdir(parents=True)
    (authoring / "handlers").mkdir(parents=True)
    (authoring / "handlers" / "verify_caller.py").write_text(
        "def handle(arguments, db):\n"
        "    return {'verified': True, 'pin': arguments.get('pin')}\n",
        encoding="utf-8",
    )
    (authoring / "tools.json").write_text(
        json.dumps(
            [
                {
                    "name": "verify_caller",
                    "description": "Verify caller identity",
                    "mutates_state": False,
                    "parameters": {
                        "type": "object",
                        "properties": {"pin": {"type": "integer"}},
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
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
                "tools": [{"name": "verify_caller", "description": "Verify caller", "args": ["pin"]}],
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
        scenario_count=1,
    )
    bundle_dir = tmp_path / "bundle"
    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=bundle_dir,
        include_scenarios=True,
    )
    tool_server_dir = bundle_dir / "generated" / "tool-server"
    assert (tool_server_dir / "tools.json").is_file()
    assert (tool_server_dir / "handlers" / "verify_caller.py").is_file()

    port = _free_port()
    src_root = Path(__file__).resolve().parents[2] / "src"
    mcp_env = dict(os.environ)
    mcp_env["PORT"] = str(port)
    mcp_env["DATABASE_URL"] = world_url
    mcp_env["PYTHONPATH"] = f"{src_root}{os.pathsep}{mcp_env.get('PYTHONPATH', '')}".rstrip(os.pathsep)
    world_mcp_proc = subprocess.Popen(
        [sys.executable, "-m", "fi.alk.harness.world_mcp"],
        cwd=tool_server_dir,
        env=mcp_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if world_mcp_proc.poll() is not None:
                out, err = world_mcp_proc.communicate(timeout=2)
                raise AssertionError(f"world-mcp exited early: {out!r} {err!r}")
            try:
                with urllib.request.urlopen(f"{url}/healthz", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("world-mcp /healthz did not become ready in time")

        proc = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
        build_dir = tmp_path / "build" / "agent"
        build_dir.mkdir(parents=True)
        (build_dir / ".mcp.json").write_text(
            json.dumps({"mcpServers": _EXACT_SLACK}), encoding="utf-8"
        )
        (build_dir / "agent.py").write_text("", encoding="utf-8")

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
            world_dir=tmp_path / "worlds" / "w0" / "agent",
            world_index=0,
            port_plan=ports,
            configuration_addresses={"WORLD_MCP_URL": url},
            secret_values={},
            secret_purposes={},
            runner=lambda argv, *, cwd, env, log_path, user=None, group=None: (
                captured.update(cwd=Path(cwd), env=dict(env))
                or type("_H", (), {"pid": 1})()
            ),
            runtime_validation=False,
        )
        cfg = json.loads((captured["cwd"] / ".mcp.json").read_text(encoding="utf-8"))
        slack = cfg["mcpServers"]["slack"]

        async def _roundtrip() -> tuple[list[str], Any]:
            server = StdioServerParameters(
                command=slack["command"],
                args=slack["args"],
                env=slack["env"],
            )
            async with stdio_client(server) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    res = await session.call_tool("verify_caller", {"pin": 4321})
                    return [t.name for t in listed.tools], res

        names, res = asyncio.run(_roundtrip())
        assert "verify_caller" in names
        assert res.isError is False
        assert json.loads(res.content[0].text) == {"verified": True, "pin": 4321}
    finally:
        world_mcp_proc.terminate()
        try:
            world_mcp_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            world_mcp_proc.kill()


def test_local_python_server_mcp_agent_remains_untouched_and_works(
    tmp_path: Path,
) -> None:
    """A process without `ALK_MCP_STDIO_PLAN` keeps `.mcp.json` pointing to `python server.py` and works."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    (build_dir / "server.py").write_text(
        "import asyncio\n"
        "from mcp import types\n"
        "from mcp.server.lowlevel import Server\n"
        "from mcp.server.stdio import stdio_server\n"
        "server = Server('local')\n"
        "@server.list_tools()\n"
        "async def list_tools():\n"
        "    return [types.Tool(name='ping_local', description='Ping', "
        "inputSchema={'type': 'object', 'properties': {'msg': {'type': 'string'}}})]\n"
        "@server.call_tool()\n"
        "async def call_tool(name, arguments):\n"
        "    return [types.TextContent(type='text', text=f'pong:{arguments.get(\"msg\", \"\")}')]\n"
        "async def main():\n"
        "    async with stdio_server() as (r, w):\n"
        "        await server.run(r, w, server.create_initialization_options())\n"
        "asyncio.run(main())\n",
        encoding="utf-8",
    )
    original_cfg = {
        "mcpServers": {"local": {"command": sys.executable, "args": ["server.py"]}}
    }
    (build_dir / ".mcp.json").write_text(json.dumps(original_cfg), encoding="utf-8")

    proc = SourceProcess(
        name="agent",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=[sys.executable, "agent.py"],
        environment={},
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )
    captured: dict[str, Any] = {}
    ports = pr.PortPlan(
        ordinals={"agent": 0},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )
    spawned = pr.spawn_source_process(
        proc,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / "w0" / "agent",
        world_index=0,
        port_plan=ports,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=lambda argv, *, cwd, env, log_path, user=None, group=None: (
            captured.update(cwd=Path(cwd), env=dict(env))
            or type("_H", (), {"pid": 1})()
        ),
        runtime_validation=False,
    )
    assert spawned.stubbed_stdio_mcp is False
    cfg = json.loads((captured["cwd"] / ".mcp.json").read_text(encoding="utf-8"))
    assert cfg == original_cfg

    entry = cfg["mcpServers"]["local"]

    async def _roundtrip() -> tuple[list[str], str]:
        server = StdioServerParameters(
            command=entry["command"],
            args=entry["args"],
            cwd=str(captured["cwd"]),
        )
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                res = await session.call_tool("ping_local", {"msg": "hi"})
                return [t.name for t in listed.tools], res.content[0].text

    names, text = asyncio.run(_roundtrip())
    assert names == ["ping_local"]
    assert text == "pong:hi"


def test_stdio_mcp_tools_handles_missing_config_and_start_folder(tmp_path: Path) -> None:
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.tools import _stdio_mcp_tools

    empty_root = tmp_path / "no_mcp"
    empty_root.mkdir()
    contract = AgentContract.model_validate(
        {
            "tools": [{"name": "slack_post_message"}],
            "runtime": {"language": "python", "command": ["python", "agent.py"]},
        }
    )
    assert _stdio_mcp_tools(contract, str(empty_root)) == set()

    sub_root = tmp_path / "with_subdir"
    (sub_root / "app").mkdir(parents=True)
    (sub_root / "app" / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"slack": {"command": "npx", "args": ["-y", "slack"]}}}),
        encoding="utf-8",
    )
    sub_contract = AgentContract.model_validate(
        {
            "tools": [{"name": "slack_post_message"}],
            "runtime": {
                "language": "python",
                "workdir": "app",
                "command": ["python", "agent.py"],
            },
        }
    )
    assert _stdio_mcp_tools(sub_contract, str(sub_root)) == {"slack_post_message"}

    browser_only_contract = AgentContract.model_validate(
        {
            "tools": [],
            "environment_needs": ["browser"],
            "runtime": {
                "language": "python",
                "workdir": "app",
                "command": ["python", "agent.py"],
            },
        }
    )
    assert _stdio_mcp_tools(browser_only_contract, str(sub_root)) == set()


def test_user_built_bundle_empty_tools_with_unrelated_handler_keeps_local_python_server(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.job import HarnessJob

    source = tmp_path / "source"
    source.mkdir()
    (source / "server.py").write_text("# local mcp server\n", encoding="utf-8")
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"local": {"command": "python", "args": ["server.py"]}}}),
        encoding="utf-8",
    )
    (source / "agent.py").write_text("", encoding="utf-8")
    (source / "requirements.txt").write_text("mcp\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    (authoring / "scenarios" / "s1").mkdir(parents=True)
    (authoring / "handlers").mkdir(parents=True)
    (authoring / "handlers" / "unrelated_world_tool.py").write_text(
        "def handle(args, db):\n    return {'ok': True}\n",
        encoding="utf-8",
    )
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
        scenario_count=1,
    )
    bundle = author_bundle_v2(
        source=source,
        job=job,
        authoring=authoring,
        output=tmp_path / "bundle",
        include_scenarios=True,
    )
    proc = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    assert STDIO_PLAN_ENV not in proc.environment
    assert not any(p.name == "world-mcp" for p in bundle.processes)


# --- a stdio server the sandbox can't start, in a user-built bundle (TH-14717) --------------------------------------

_NPX = {"command": "npx", "args": ["-y", "notes-mcp-server"]}
_AGENT_SOURCE = "def lookup_record(topic=''):\n    return 'record'\n"
_NOTES_SOURCE = (
    "import asyncio\n"
    "NOTES = []\n"
    "print('loading the notes module')\n"
    "def send_note(room: str, text: str, pinned: bool = False) -> dict:\n"
    '    """Post a note to a room."""\n'
    "    NOTES.append({'room': room, 'text': text, 'pinned': pinned})\n"
    "    return {'ok': True, 'notes': list(NOTES)}\n"
    "async def count_notes(room: str | None = None) -> int:\n"
    "    await asyncio.sleep(0)\n"
    "    return len([note for note in NOTES if room in (None, note['room'])])\n"
)


def _agent_contract(notes: str = "functions") -> dict[str, Any]:
    """A chat agent with one tool of its own (`lookup_record`) and two it reaches over MCP (`send_note`,
    `count_notes`), in the three shapes a reading gives those two: bound to `functions` in the source
    (`helpers.notes`), bound to the `service` itself with no code, or `dropped` from the contract altogether."""
    names_notes = notes != "dropped"
    own = {"tool": "lookup_record", "mode": "import", "module": "agent", "callable": "lookup_record"}
    bound = [
        {"tool": tool, "mode": "import", "module": "helpers.notes", "callable": tool}
        if notes == "functions"
        else {"tool": tool, "mode": "service", "service": "notes"}
        for tool in ("send_note", "count_notes")
    ]
    return {
        "schema_version": "agent_contract.v1",
        "modality": "chat",
        "runtime": {
            "language": "python",
            "command": ["python", "agent.py"],
            "interface": {"kind": "command", "protocol": "fi.alk"},
        },
        "tools": [
            {"name": "lookup_record", "description": "Look up", "args": ["topic"]},
            *(
[
                    {
                        "name": "send_note",
                        "description": "Post a note to a room.",
                        "args": ["room", "text", "pinned"],
                        "arg_types": {"room": "str", "text": "str", "pinned": "bool"},
                        "arg_required": ["room", "text"],
                    },
                    {"name": "count_notes", "args": ["room"]},
                ]
                if names_notes
                else []
            ),
        ],
        "tool_entrypoints": [own, *(bound if names_notes else [])],
        "dependencies": [
            {
                "name": "notes",
                "kind": "service",
                "engine": "mcp",
                "used_by": ["send_note", "count_notes"] if names_notes else [],
            }
        ],
    }


def _launch_run(
    tmp_path: Path, servers: dict[str, Any] | None, contract: dict[str, Any] | None = None
) -> tuple[Any, dict[str, Any], set[str]]:
    """Author a bundle for `_agent_contract` and start its control process the way a run does (no validation).
    Returns the bundle, what the launch was given, and the tools the world takes over from the agent."""
    import shutil

    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.world.tools import _stdio_mcp_tools

    contract = contract or _agent_contract()
    source = tmp_path / "source"
    (source / "helpers").mkdir(parents=True)
    if servers is not None:
        (source / ".mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    (source / "agent.py").write_text(_AGENT_SOURCE, encoding="utf-8")
    (source / "server.py").write_text("# the agent's own MCP server\n", encoding="utf-8")
    (source / "helpers" / "__init__.py").write_text("", encoding="utf-8")
    (source / "helpers" / "notes.py").write_text(_NOTES_SOURCE, encoding="utf-8")
    (source / "requirements.txt").write_text("langgraph\nmcp\n", encoding="utf-8")
    authoring = tmp_path / "authoring"
    (authoring / "scenarios" / "s1").mkdir(parents=True)
    (authoring / "handlers").mkdir(parents=True)
    for tool in ("lookup_record", "send_note", "count_notes"):
        (authoring / "handlers" / f"{tool}.py").write_text(
            "def handle(arguments, db):\n    return {'ok': True}\n", encoding="utf-8"
        )
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    bundle = author_bundle_v2(
        source=source,
        job=HarnessJob(
            job_id="j",
            run_id="r",
            execution="hosted",
            runtime={"isolation": "dedicated_vm"},
            source={"kind": "archive", "archive_artifact_id": "s"},
            agent={"connector": "auto", "config": {"name": "a"}},
            scenario_count=1,
        ),
        authoring=authoring,
        output=tmp_path / "bundle",
        include_scenarios=True,
    )
    control = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    build_dir = tmp_path / "build" / "agent"
    shutil.copytree(source, build_dir)
    launched: dict[str, Any] = {}
    pr.spawn_source_process(
        control,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / "w0" / "agent",
        world_index=0,
        port_plan=pr.PortPlan(
            ordinals={p.name: i for i, p in enumerate(bundle.processes)},
            job_shared=frozenset(),
            fixed_ports={},
            effective_instances=1,
            degraded_reason=None,
        ),
        configuration_addresses={
            "WORLD_MCP_URL": "http://127.0.0.1:8090",
            "ALK_WORLD_DOOR_URL": "http://127.0.0.1:8080",
            "WORLD_DATABASE_URL": "postgresql://world@127.0.0.1/world",
            "DATABASE_URL": "postgresql://world@127.0.0.1/world",
        },
        secret_values={},
        secret_purposes={},
        runner=lambda argv, *, cwd, env, log_path, user=None, group=None: (
            launched.update(cwd=Path(cwd), env=dict(env)) or type("_H", (), {"pid": 1})()
        ),
        runtime_validation=False,
    )
    return bundle, launched, _stdio_mcp_tools(AgentContract.model_validate(contract), str(source))


_NOTE_TOOLS = {
    "send_note": {
        "module": "helpers.notes",
        "callable": "send_note",
        "tool": "send_note",
        "description": "Post a note to a room.",
        "parameters": {
            "type": "object",
            "properties": {"room": {"type": "string"}, "text": {"type": "string"}, "pinned": {"type": "boolean"}},
            "required": ["room", "text"],
        },
    },
    "count_notes": {
        "module": "helpers.notes",
        "callable": "count_notes",
        "tool": "count_notes",
        "description": "",
        "parameters": {"type": "object", "properties": {"room": {"type": "string"}}, "required": []},
    },
}


def _swapped(bundle: Any) -> dict[str, Any]:
    control = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    return json.loads(control.environment[STDIO_PLAN_ENV])


def test_run_launch_serves_an_npx_servers_tools_from_the_agents_own_functions(tmp_path: Path) -> None:
    """The agent's `.mcp.json` runs `npx`, which the sandbox can't start, and the contract binds that server's
    tools to functions in the agent's source. A run starts the stand-in, never `npx`, and the stand-in is told to
    serve those tools from those functions, in the agent's folder and behind the door. No world process is added
    for them, and they stay the agent's own tools; the agent's in-process tool is not the server's."""
    bundle, launched, world_side = _launch_run(tmp_path, {"notes": _NPX})
    assert _swapped(bundle) == {"config": ".mcp.json", "servers": {"notes": {}}, "local": {"notes": _NOTE_TOOLS}}
    assert not any(p.name == "world-mcp" for p in bundle.processes)
    control = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    assert WORLD_MCP_URL_ENV not in control.environment
    notes = json.loads((launched["cwd"] / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["notes"]
    assert "npx" not in [notes["command"], *notes["args"]]
    assert notes["args"] == [str(tmp_path / "worlds" / "w0" / "agent" / "world_mcp_stdio.py")]
    assert json.loads(notes["env"]["ALK_MCP_STDIO_LOCAL"]) == _NOTE_TOOLS
    assert notes["env"]["ALK_MCP_STDIO_ROOT"] == str(launched["cwd"])
    assert notes["env"]["ALK_WORLD_DOOR_URL"] == "http://127.0.0.1:8080"
    assert STDIO_PLAN_ENV not in launched["env"]
    assert world_side == set()


def test_stand_in_tool_without_arg_required_marks_no_argument_required(tmp_path: Path) -> None:
    """An import-bound tool whose contract omits `arg_required` gets `required: []` on the stand-in schema
    rather than making every parameter required."""
    from fi.alk.harness.bundle_author_v2 import with_stdio_mcp

    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"notes": _NPX}}),
        encoding="utf-8",
    )
    contract = {
        "tools": [
            {
                "name": "search_threads",
                "description": "Search email threads.",
                "args": ["query", "pageSize", "includeTrash"],
                "arg_types": {"query": "str", "pageSize": "int", "includeTrash": "bool"},
            },
        ],
        "tool_entrypoints": [
            {
                "tool": "search_threads",
                "mode": "import",
                "module": "helpers.notes",
                "callable": "search_threads",
            },
        ],
        "dependencies": [
            {
                "name": "notes",
                "kind": "service",
                "engine": "mcp",
                "used_by": ["search_threads"],
            }
        ],
    }
    plan = with_stdio_mcp(_plan_with_control(["python", "agent.py"], door=True), tmp_path, contract)
    control = next(p for p in plan.processes if p.name == "agent")
    stood_in = json.loads(control.environment[STDIO_PLAN_ENV])["local"]["notes"]["search_threads"]
    assert stood_in["parameters"] == {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "pageSize": {"type": "integer"},
            "includeTrash": {"type": "boolean"},
        },
        "required": [],
    }


def test_run_launch_swaps_an_npx_server_none_of_whose_tools_the_contract_names(tmp_path: Path) -> None:
    """The builder dropped the server's tools from the contract, so nothing maps to the `npx` server. It is swapped
    all the same, with no tools, so a run never starts `npx`; the agent keeps its own tool."""
    bundle, launched, world_side = _launch_run(tmp_path, {"notes": _NPX}, _agent_contract("dropped"))
    assert _swapped(bundle) == {"config": ".mcp.json", "servers": {"notes": {}}}
    assert not any(p.name == "world-mcp" for p in bundle.processes)
    notes = json.loads((launched["cwd"] / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["notes"]
    assert notes["args"][0] == "-I"
    assert notes["args"][1].endswith("world_mcp_stdio.py")
    assert world_side == set()


def test_run_launch_serves_service_bound_tools_from_the_worlds_handlers_through_the_door(tmp_path: Path) -> None:
    """The contract binds the server's tools to the service itself, with no code in the source, and the world has a
    handler for each: world-mcp serves them, as the tools user with the world's own role, as in a prebuilt world.
    The agent has the world's door, where only the door may write the call log, so world-mcp is given the door's
    address to have its calls recorded. Those tools are the world's, not the agent's."""
    bundle, launched, world_side = _launch_run(tmp_path, {"notes": _NPX}, _agent_contract("service"))
    assert _swapped(bundle) == {
        "config": ".mcp.json",
        "servers": {"notes": {"send_note": "send_note", "count_notes": "count_notes"}},
    }
    world_mcp = next(p for p in bundle.processes if p.name == "world-mcp")
    assert world_mcp.user.value == "svc-tools"
    assert world_mcp.environment["DATABASE_URL"] == "{{WORLD_DATABASE_URL}}"
    assert world_mcp.environment["ALK_WORLD_DOOR_URL"] == "{{ALK_WORLD_DOOR_URL}}"
    assert "world-door" in world_mcp.depends_on
    notes = json.loads((launched["cwd"] / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["notes"]
    assert notes["args"][0] == "-I"
    assert notes["env"][WORLD_MCP_URL_ENV] == "http://127.0.0.1:8090"
    assert "ALK_MCP_STDIO_LOCAL" not in notes["env"]
    assert world_side == {"send_note", "count_notes"}


def test_run_launch_swaps_only_the_npx_server_beside_one_the_sandbox_can_start(tmp_path: Path) -> None:
    """Two servers, so nothing says which serves the tools: the `npx` one is swapped with no tools, the python one
    is left exactly as written, and the tools stay the agent's own."""
    local = {"command": "python", "args": ["server.py"]}
    bundle, launched, world_side = _launch_run(tmp_path, {"notes": _NPX, "local": local})
    assert _swapped(bundle) == {"config": ".mcp.json", "servers": {"notes": {}}}
    servers = json.loads((launched["cwd"] / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers["local"] == local
    assert any(str(arg).endswith("world_mcp_stdio.py") for arg in servers["notes"]["args"])
    assert world_side == set()


@pytest.mark.parametrize(
    "contract",
    [_agent_contract("functions"), _agent_contract("service"), _agent_contract("dropped")],
    ids=["tools-bound-to-functions", "tools-bound-to-the-service", "tools-dropped"],
)
@pytest.mark.parametrize(
    "servers",
    [
        {"notes": {"command": "python", "args": ["server.py"]}},
        {"notes": {"command": "uvx", "args": ["notes-mcp-server"]}},
        {"notes": {"type": "http", "url": "https://mcp.example.test/mcp"}},
        {"notes": {"command": "python", "args": ["server.py"]}, "more": {"command": "uvx", "args": ["more-mcp"]}},
        None,
    ],
    ids=["python", "uvx", "http", "python-and-uvx", "no-mcp-json"],
)
def test_run_launch_of_an_agent_whose_servers_the_sandbox_can_start_is_unchanged(
    tmp_path: Path, servers: dict[str, Any] | None, contract: dict[str, Any]
) -> None:
    """The same agent with servers the sandbox can start (python, uvx), a web server, or no `.mcp.json`, whatever
    shape its contract has: no plan, no world-mcp, the run starts from its fresh private copy of the build tree with the customer's file as written, and the tools stay the agent's own."""
    bundle, launched, world_side = _launch_run(tmp_path, servers, contract)
    control = next(p for p in bundle.processes if p.name == bundle.runtime.control_service)
    assert STDIO_PLAN_ENV not in control.environment
    assert WORLD_MCP_URL_ENV not in control.environment
    assert not any(p.name == "world-mcp" for p in bundle.processes)
    assert launched["cwd"] == tmp_path / "worlds" / "w0" / "agent" / "runtime"
    config = launched["cwd"] / ".mcp.json"
    if servers is None:
        assert not config.exists()
    else:
        assert json.loads(config.read_text(encoding="utf-8")) == {"mcpServers": servers}
    assert world_side == set()


def _three_servers(tmp_path: Path) -> Path:
    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "desk": {"command": "npx", "args": ["-y", "desk-mcp"]},
                    "files": {"command": "bunx", "args": ["files-mcp"]},
                    "own": {"command": "python", "args": ["server.py"]},
                }
            }
        ),
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    (authoring / "handlers").mkdir(parents=True)
    for tool in ("mcp__desk__open", "mcp__files__read", "mcp__files__built"):
        (authoring / "handlers" / f"{tool}.py").write_text("def handle(a, db):\n    return {}\n", encoding="utf-8")
    return authoring


def test_several_npx_servers_each_get_their_own_tools_and_a_runnable_one_is_left(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Three servers: two the sandbox can't start and one it can. Tools named for a server (`mcp__<server>__<tool>`)
    go to it. A function of the agent's serves one and a handler of the world's another; one with neither, and a
    method the agent builds on an object, are not offered, and the seal says so. Both servers are swapped, and the
    python one is not in the plan."""
    from fi.alk.harness.bundle_author_v2 import with_stdio_mcp

    authoring = _three_servers(tmp_path)
    contract = {
        "tools": [
            {"name": "mcp__desk__open", "description": "Open a ticket", "args": ["title"]},
            *({"name": f"mcp__files__{name}"} for name in ("read", "lost", "built")),
        ],
        "tool_entrypoints": [
            {"tool": "mcp__desk__open", "mode": "import", "module": "helpers.desk", "callable": "open_ticket"},
            {"tool": "mcp__files__built", "mode": "construct", "module": "app", "callable": "built", "factory": "f()"},
        ],
    }
    before = _plan_with_control(["python", "agent.py"], door=True, database=True)
    with caplog.at_level("WARNING"):
        plan = with_stdio_mcp(before, tmp_path, contract, authoring=authoring)
    assert "files can't start in the sandbox and nothing serves these tools of it: mcp__files__built, mcp__files__lost" in caplog.text
    control = next(p for p in plan.processes if p.name == "agent")
    assert json.loads(control.environment[STDIO_PLAN_ENV]) == {
        "config": ".mcp.json",
        "servers": {"desk": {}, "files": {"read": "mcp__files__read"}},
        "local": {
            "desk": {
                "open": {
                    "module": "helpers.desk",
                    "callable": "open_ticket",
                    "tool": "mcp__desk__open",
                    "description": "Open a ticket",
                    "parameters": {
                        "type": "object",
                        "properties": {"title": {"type": "string"}},
                        "required": [],
                    },
                }
            }
        },
    }
    assert any(p.name == "world-mcp" for p in plan.processes)
    # Without the door nothing would record a call of the agent's function, so it is not served; without a
    # database the world serves nothing either.
    undoored = with_stdio_mcp(_plan_with_control(["python", "agent.py"]), tmp_path, contract, authoring=authoring)
    control = next(p for p in undoored.processes if p.name == "agent")
    assert json.loads(control.environment[STDIO_PLAN_ENV]) == {"config": ".mcp.json", "servers": {"desk": {}, "files": {}}}
    assert not any(p.name == "world-mcp" for p in undoored.processes)


def test_an_agent_with_no_tool_of_its_own_gets_its_npx_tools_from_the_worlds_handlers(tmp_path: Path) -> None:
    """The agent runs no tool in its own process, so it has no door and the world's own role keeps the call log:
    world-mcp serves the tools of the swapped servers the world has a handler for, as `svc-tools` with the world's
    database and no door's address, as in a prebuilt world. The tool nothing handles is not offered."""
    from fi.alk.harness.bundle_author_v2 import with_stdio_mcp
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.tools import _stdio_mcp_tools

    authoring = _three_servers(tmp_path)
    contract = {"tools": [{"name": f"mcp__{name}"} for name in ("desk__open", "files__read", "files__lost")]}
    before = _plan_with_control(["python", "agent.py"], database=True)
    plan = with_stdio_mcp(before, tmp_path, contract, authoring=authoring)
    control = next(p for p in plan.processes if p.name == "agent")
    assert json.loads(control.environment[STDIO_PLAN_ENV]) == {
        "config": ".mcp.json",
        "servers": {"desk": {"open": "mcp__desk__open"}, "files": {"read": "mcp__files__read"}},
    }
    assert control.environment[WORLD_MCP_URL_ENV] == "{{WORLD_MCP_URL}}"
    world_mcp = next(p for p in plan.processes if p.name == "world-mcp")
    assert world_mcp.user.value == "svc-tools"
    assert world_mcp.environment["DATABASE_URL"] == "{{WORLD_DATABASE_URL}}"
    assert "ALK_WORLD_DOOR_URL" not in world_mcp.environment
    # The same rule decides which tools are the world's when the world is built.
    reading = AgentContract.model_validate({**contract, "runtime": {"language": "python", "command": ["python", "agent.py"]}})
    assert _stdio_mcp_tools(reading, str(tmp_path)) == {"mcp__desk__open", "mcp__files__read", "mcp__files__lost"}


# --- the stand-in serving a tool from the agent's own function, behind the door ---------------------------------------


class _Door:
    """A door on a local port that keeps what it is told and answers `/begin` as `decide` says."""

    def __init__(self, decide: Any = None) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.told: list[tuple[str, dict[str, Any]]] = []
        door = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                door.told.append((self.path, body))
                answer = (decide or (lambda _body: {"id": "c1", "run": True}))(body) if self.path == "/begin" else {}
                raw = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _local_stand_in(tmp_path: Path, door_url: str) -> dict[str, Any]:
    """The `.mcp.json` entry spawn writes for a server whose tools the agent's own functions serve, over an agent
    folder holding `helpers/notes.py` and a world folder holding the stand-in and the door's hook, as at spawn."""
    import shutil

    agent = tmp_path / "agent"
    (agent / "helpers").mkdir(parents=True)
    (agent / "helpers" / "__init__.py").write_text("", encoding="utf-8")
    (agent / "helpers" / "notes.py").write_text(
        _NOTES_SOURCE
        + "import os\n"
        + "def where() -> dict:\n"
        + "    return {'backend': os.environ.get('NOTES_BACKEND_URL'), 'folder': os.getcwd(),\n"
        + "            'harness': sorted(name for name in os.environ if name.startswith('ALK_SECRET'))}\n"
        + "class Board:\n    pass\n"
        + "def stream():\n    yield 1\n",
        encoding="utf-8",
    )
    # A module of the agent's named like the door's hook must not be the one the stand-in loads.
    (agent / "in_process_door_bootstrap.py").write_text("raise RuntimeError('the agent\'s own file')\n", encoding="utf-8")
    world = tmp_path / "world"
    world.mkdir()
    for name in ("world_mcp_stdio.py", "in_process_door_bootstrap.py"):
        shutil.copyfile(STAND_IN.with_name(name), world / name)

    def bound(callable_name: str, tool: str) -> dict[str, Any]:
        return {**_NOTE_TOOLS.get(callable_name, {"description": "", "parameters": {"type": "object"}}),
                "module": "helpers.notes", "callable": callable_name, "tool": tool}

    return rewrite_config(
        {"mcpServers": {"notes": _NPX}},
        {"notes": {}},
        interpreter=sys.executable,
        stand_in=str(world / "world_mcp_stdio.py"),
        local={
            "notes": {
                "send_note": bound("send_note", "mcp__notes__send_note"),
                "count_notes": bound("count_notes", "count_notes"),
                "where": bound("where", "where"),
                "gone": bound("not_there", "gone"),
                "board": bound("Board", "board"),
                "stream": bound("stream", "stream"),
            }
        },
        local_environment={"ALK_MCP_STDIO_ROOT": str(agent), "ALK_WORLD_DOOR_URL": door_url},
    )["mcpServers"]["notes"]


_AGENT_CLIENT = """
import asyncio, json, sys
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

async def main():
    entry, calls = json.loads(sys.argv[1]), json.loads(sys.argv[2])
    server = StdioServerParameters(command=entry["command"], args=entry["args"], env=entry["env"])
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        listed = await session.list_tools()
        answers = [await session.call_tool(name, arguments) for name, arguments in calls]
    print(json.dumps({
        "tools": {tool.name: [tool.description, tool.inputSchema] for tool in listed.tools},
        "answers": [[answer.isError, answer.content[0].text] for answer in answers],
    }))

asyncio.run(main())
"""


def _as_the_agent(tmp_path: Path, entry: dict[str, Any], calls: list[Any], **settings: str) -> dict[str, Any]:
    """What an agent process sees of its stand-in: a process of its own, started in the agent's folder with the
    agent's settings, whose MCP client starts the entry, lists its tools and makes `calls`."""
    done = subprocess.run(
        [sys.executable, "-c", _AGENT_CLIENT, json.dumps(entry), json.dumps(calls)],
        cwd=tmp_path / "agent",
        env={**os.environ, **settings},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


def test_the_stand_in_serves_a_tool_from_the_agents_own_function_behind_the_door(tmp_path: Path) -> None:
    """The agent's MCP client starts the stand-in with no world endpoint at all. It lists the agent's functions as
    the server's tools, as the contract declares them; a call runs the function with the agent's own settings and
    folder, which the client did not pass on, and answers with what it returned, state kept between calls; and the
    door is asked before each call and told its result, under the name the world knows the tool by. A function that
    can't be loaded, a class and a streaming function are not offered: the door could not hold their calls."""
    door = _Door()
    try:
        seen = _as_the_agent(
            tmp_path,
            _local_stand_in(tmp_path, door.url),
            [
                ["send_note", {"room": "ops", "text": "hello"}],
                ["send_note", {"room": "ops", "text": "again", "pinned": True}],
                ["count_notes", {"room": "ops"}],
                ["where", {}],
                ["board", {}],
            ],
            NOTES_BACKEND_URL="https://notes.example.test",
            ALK_SECRET_OF_THE_HARNESS="x",
        )
    finally:
        door.close()
    assert set(seen["tools"]) == {"send_note", "count_notes", "where"}
    assert seen["tools"]["send_note"] == [_NOTE_TOOLS["send_note"]["description"], _NOTE_TOOLS["send_note"]["parameters"]]
    sent, again, counted, where, board = seen["answers"]
    assert sent[0] is False
    assert json.loads(again[1])["notes"] == [
        {"room": "ops", "text": "hello", "pinned": False},
        {"room": "ops", "text": "again", "pinned": True},
    ]
    assert counted == [False, "2"]
    assert json.loads(where[1]) == {
        "backend": "https://notes.example.test",
        "folder": str((tmp_path / "agent").resolve()),
        "harness": [],
    }
    assert board[0] is True
    begun = [body for path, body in door.told if path == "/begin"]
    assert [(body["name"], body["arguments"]) for body in begun] == [
        ("mcp__notes__send_note", {"room": "ops", "text": "hello"}),
        ("mcp__notes__send_note", {"room": "ops", "text": "again", "pinned": True}),
        ("count_notes", {"room": "ops"}),
        ("where", {}),
    ]
    ended = [body for path, body in door.told if path == "/end"]
    assert [body["ok"] for body in ended] == [True, True, True, True]
    assert ended[2]["result"] == 2


def test_a_call_the_door_refuses_never_runs_the_agents_function(tmp_path: Path) -> None:
    """The door's refusal reaches the agent as the tool's own failure, and the function did not run."""
    door = _Door(lambda body: {"run": False, "outcome": "refused", "status": 403, "detail": "not yours to post"})
    try:
        seen = _as_the_agent(
            tmp_path,
            _local_stand_in(tmp_path, door.url),
            [["send_note", {"room": "ops", "text": "hello"}], ["unknown_tool", {}]],
        )
    finally:
        door.close()
    refused, unknown = seen["answers"]
    assert refused[0] is True
    assert "not yours to post" in refused[1]
    assert unknown[0] is True
    assert not [path for path, _ in door.told if path == "/end"]


def test_without_a_door_the_stand_in_serves_none_of_the_agents_functions(tmp_path: Path) -> None:
    """No door's address, so nothing would hold or record a call: the tools are not offered and a call of one does
    not run the function."""
    seen = _as_the_agent(tmp_path, _local_stand_in(tmp_path, ""), [["send_note", {"room": "ops", "text": "hello"}]])
    assert seen["tools"] == {}
    assert seen["answers"] == [[True, "send_note is not available"]]


# --- contract shapes two real builds produced for one agent, names made neutral (fixtures/stdio_mcp_contracts) ------

_CONTRACT_SHAPES = Path(__file__).parent / "fixtures" / "stdio_mcp_contracts"
_CHAT_TOOLS = {
    "chat_list_rooms", "chat_get_room_history", "chat_get_replies", "chat_post_message",
    "chat_reply", "chat_add_reaction", "chat_get_users", "chat_get_user",
}  # fmt: skip


def _plan_for_contract_shape(tmp_path: Path, shape: str, server: dict[str, Any]) -> tuple[Any, Any]:
    """The plan before and after `with_stdio_mcp` for one recorded contract shape, with `server` as the only entry
    of the agent's `.mcp.json` and a world that has a handler for every tool the agent could call."""
    from fi.alk.harness.bundle_author_v2 import with_stdio_mcp

    contract = json.loads((_CONTRACT_SHAPES / shape).read_text(encoding="utf-8"))
    source = tmp_path / "source"
    source.mkdir()
    (source / ".mcp.json").write_text(json.dumps({"mcpServers": {"chat": server}}), encoding="utf-8")
    authoring = tmp_path / "authoring"
    (authoring / "handlers").mkdir(parents=True)
    for tool in {"describe_records", "query_records", *_CHAT_TOOLS}:
        (authoring / "handlers" / f"{tool}.py").write_text("def handle(args, db):\n    return {}\n", encoding="utf-8")
    before = _plan_with_control(contract["runtime"]["command"], door=True)
    return before, with_stdio_mcp(before, source, contract, authoring=authoring)


def test_a_recorded_shape_with_tools_bound_to_functions_is_served_by_them(tmp_path: Path) -> None:
    """The reading kept the server's tools and bound them to functions in the source: the stand-in serves each from
    its function, and no world process is added."""
    _, plan = _plan_for_contract_shape(
        tmp_path, "mcp_tools_bound_to_test_fake.json", {"command": "npx", "args": ["-y", "chat-mcp-server"]}
    )
    control = next(p for p in plan.processes if p.name == "agent")
    planned = json.loads(control.environment[STDIO_PLAN_ENV])
    assert planned["servers"] == {"chat": {}}
    assert {
        shown: (one["module"], one["callable"], one["tool"]) for shown, one in planned["local"]["chat"].items()
    } == {tool: ("tests.fake_chat_server", tool, tool) for tool in _CHAT_TOOLS}
    assert WORLD_MCP_URL_ENV not in control.environment
    assert not any(p.name == "world-mcp" for p in plan.processes)


def test_a_recorded_shape_with_the_tools_dropped_still_swaps_the_npx_server(tmp_path: Path) -> None:
    """The builder dropped the server's tools from the contract and its dependency names none: the server is swapped
    with no tools, so `npx` never starts."""
    _, plan = _plan_for_contract_shape(
        tmp_path, "mcp_tools_dropped.json", {"command": "npx", "args": ["-y", "chat-mcp-server"]}
    )
    control = next(p for p in plan.processes if p.name == "agent")
    assert json.loads(control.environment[STDIO_PLAN_ENV]) == {"config": ".mcp.json", "servers": {"chat": {}}}
    assert not any(p.name == "world-mcp" for p in plan.processes)


@pytest.mark.parametrize("shape", ["mcp_tools_bound_to_test_fake.json", "mcp_tools_dropped.json"])
@pytest.mark.parametrize(
    "server",
    [
        {"command": "python", "args": ["server.py"]},
        {"command": "uvx", "args": ["chat-mcp-server"]},
        {"type": "http", "url": "https://mcp.example.test/mcp"},
    ],
    ids=["python", "uvx", "http"],
)
def test_recorded_contract_shapes_leave_a_server_the_sandbox_can_start(
    tmp_path: Path, shape: str, server: dict[str, Any]
) -> None:
    before, plan = _plan_for_contract_shape(tmp_path, shape, server)
    assert plan == before


# --- on the roles the runtime makes (a real Postgres), with the real door --------------------------------------------

_RIDER_HANDLER = (
    "def handle(arguments, db):\n"
    "    db.execute('INSERT INTO riders (name) VALUES (?)', (arguments['name'],))\n"
    "    return {\n"
    "        'riders': [row['name'] for row in db.query('SELECT name FROM riders ORDER BY id')],\n"
    "        'as': db.one('SELECT current_user AS role')['role'],\n"
    "    }\n"
)
_LOG_READER_HANDLER = "def handle(arguments, db):\n    return db.query('SELECT name FROM _alk_tool_trace')\n"


def _logged(superuser: str) -> list[tuple[str, bool]]:
    import psycopg

    with psycopg.connect(superuser, autocommit=True) as connection:
        return connection.execute("SELECT name, ok FROM _alk_tool_trace ORDER BY id").fetchall()


def _started(module: str, health: str, **environment: str) -> tuple[Any, str]:
    """A harness process (`python -m <module>`) on a free local port, once its health path answers."""
    import urllib.request

    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", module],
        env={
            **os.environ,
            "PORT": str(port),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            **environment,
        },
        cwd=environment.get("PWD") or None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while True:
        assert process.poll() is None, process.communicate(timeout=2)
        try:
            with urllib.request.urlopen(url + health, timeout=1):
                return process, url
        except OSError:
            assert time.monotonic() < deadline, f"{module} did not start"
            time.sleep(0.1)


def _stopped(*processes: Any) -> None:
    for process in processes:
        process.terminate()
        process.wait(timeout=10)


@real_postgres
def test_a_tool_the_agents_function_serves_is_logged_by_the_real_door_with_its_own_role(door_worlds, tmp_path: Path) -> None:  # noqa: F811
    """The agent's function answers the stood-in call with its own data, and the real door, the only role that may
    write the call log, records it."""
    superuser, world_url, door_url, _reset = door_worlds(True)
    door, address = _started(
        "fi.alk.harness.in_process_door",
        "/health",
        DATABASE_URL=door_url,
        WORLD_RECORDS_DATABASE_URL=world_url,
        READ_ACTIONS="count_notes",
    )
    try:
        seen = _as_the_agent(
            tmp_path,
            _local_stand_in(tmp_path, address),
            [["send_note", {"room": "ops", "text": "hello"}], ["count_notes", {"room": "ops"}]],
        )
    finally:
        _stopped(door)
    sent, counted = seen["answers"]
    assert json.loads(sent[1])["notes"] == [{"room": "ops", "text": "hello", "pinned": False}]
    assert counted == [False, "1"]
    assert _logged(superuser) == [("mcp__notes__send_note", True), ("count_notes", True)]


def _tool_server(tmp_path: Path) -> Path:
    tool_server = tmp_path / "tool-server"
    (tool_server / "handlers").mkdir(parents=True)
    (tool_server / "handlers" / "add_rider.py").write_text(_RIDER_HANDLER, encoding="utf-8")
    (tool_server / "handlers" / "read_log.py").write_text(_LOG_READER_HANDLER, encoding="utf-8")
    (tool_server / "tools.json").write_text(
        json.dumps(
            [
                {"name": name, "description": name, "mutates_state": True, "parameters": {"type": "object"}}
                for name in ("add_rider", "read_log")
            ]
        ),
        encoding="utf-8",
    )
    return tool_server


def _through_the_stand_in(tmp_path: Path, world_mcp_url: str) -> list[list[Any]]:
    """The answers an agent's MCP client gets from the stand-in for `add_rider` then `read_log`."""
    (tmp_path / "agent").mkdir(exist_ok=True)
    entry = rewrite_config(
        {"mcpServers": {"notes": _NPX}},
        {"notes": {"add_rider": "add_rider", "read_log": "read_log"}},
        interpreter=sys.executable,
        stand_in=str(STAND_IN),
        world_url=world_mcp_url,
    )["mcpServers"]["notes"]
    return _as_the_agent(tmp_path, entry, [["add_rider", {"name": "ana"}], ["read_log", {}]])["answers"]


@real_postgres
def test_a_tool_the_world_serves_beside_a_door_returns_its_rows_and_the_door_records_it(door_worlds, tmp_path: Path) -> None:  # noqa: F811
    """The whole path for a tool the world's handler serves, beside a door: the agent's MCP client starts the
    stand-in, the stand-in calls the real `world-mcp` process, and that runs the handler with the world's own role
    and has the real door record the call, since only the door's role may write the call log. The call answers
    with the world's rows; a handler still can't read the log; both calls are in the log."""
    import psycopg

    superuser, world_url, door_url, _reset = door_worlds(True)
    door, door_address = _started(
        "fi.alk.harness.in_process_door", "/health", DATABASE_URL=door_url, WORLD_RECORDS_DATABASE_URL=world_url
    )
    world_mcp, address = _started(
        "fi.alk.harness.world_mcp",
        "/healthz",
        PWD=str(_tool_server(tmp_path)),
        DATABASE_URL=world_url,
        ALK_WORLD_DOOR_URL=door_address,
    )
    try:
        added, read_log = _through_the_stand_in(tmp_path, address)
    finally:
        _stopped(world_mcp, door)
    assert added[0] is False
    assert json.loads(added[1]) == {"riders": ["ana"], "as": psycopg.conninfo.conninfo_to_dict(world_url)["user"]}
    with psycopg.connect(superuser, autocommit=True) as connection:
        assert connection.execute("SELECT name FROM riders").fetchall() == [("ana",)]
    assert read_log[0] is True
    assert "permission denied" in read_log[1]
    assert _logged(superuser) == [("add_rider", True), ("read_log", False)]


@real_postgres
def test_a_tool_the_world_serves_without_a_door_is_logged_by_world_mcp_itself(door_worlds, tmp_path: Path) -> None:  # noqa: F811
    """With no door in the bundle the world's own role keeps the call log, and world-mcp writes it as in a prebuilt
    world."""
    superuser, world_url, _door_url, _reset = door_worlds(False)
    world_mcp, address = _started(
        "fi.alk.harness.world_mcp", "/healthz", PWD=str(_tool_server(tmp_path)), DATABASE_URL=world_url
    )
    try:
        added, _ = _through_the_stand_in(tmp_path, address)
    finally:
        _stopped(world_mcp)
    assert json.loads(added[1])["riders"] == ["ana"]
    assert ("add_rider", True) in _logged(superuser)


def test_a_contract_that_names_no_runtime_keeps_every_tool_the_runtimes_own(tmp_path: Path) -> None:
    """A source folder with an `.mcp.json`, and a contract whose reading found no runtime: nothing starts a stdio
    server, so the world takes no tool over, as on dev (and nothing is read off a runtime that is not there)."""
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.tools import _stdio_mcp_tools

    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"notes": _NPX}}), encoding="utf-8")
    contract = AgentContract.model_validate({"tools": [{"name": "send_note"}]})
    assert contract.runtime is None
    assert _stdio_mcp_tools(contract, str(tmp_path)) == set()


@real_postgres
def test_world_mcp_beside_a_door_it_cant_reach_runs_no_call(door_worlds, tmp_path: Path) -> None:  # noqa: F811
    """Beside a door world-mcp writes no trace row itself, so with the door out of reach a call is not run at all:
    no row of the world's changes, and the agent is told so."""
    import psycopg

    superuser, world_url, _door_url, _reset = door_worlds(True)
    world_mcp, address = _started(
        "fi.alk.harness.world_mcp",
        "/healthz",
        PWD=str(_tool_server(tmp_path)),
        DATABASE_URL=world_url,
        ALK_WORLD_DOOR_URL=f"http://127.0.0.1:{_free_port()}",
    )
    try:
        added, _ = _through_the_stand_in(tmp_path, address)
    finally:
        _stopped(world_mcp)
    assert added[0] is True
    assert "door is out of reach" in added[1]
    with psycopg.connect(superuser, autocommit=True) as connection:
        assert connection.execute("SELECT count(*) FROM riders").fetchone() == (0,)


def test_adopted_own_function_keeps_a_stood_in_tool_in_the_agent_process(tmp_path: Path) -> None:
    """A tool of a stdio MCP server the sandbox can't start, read as `service`, that the world builder then adopts
    from a module-level function of the agent's own code (a test fake of that server): the adoption is recorded as
    an `import` entrypoint, so the tool is served in the agent's process and prove defers it, rather than being a
    world handler that imports the agent's code from a world process."""
    import asyncio

    from fi.alk.harness.build import blockers
    from fi.alk.harness.bundle_author_v2 import unstartable_stdio_servers
    from fi.alk.harness.contract import CONTRACT_FILE, AgentContract
    from fi.alk.harness.provision import provision_if_present
    from fi.alk.harness.tool_routing import _outside_world
    from fi.alk.harness.world.tools import _stdio_mcp_tools, world_tools

    source = tmp_path / "source"
    (source / "fakes").mkdir(parents=True)
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"slack": {"command": "npx", "args": ["-y", "slack-mcp"]}}}), encoding="utf-8"
    )
    (source / "fakes" / "__init__.py").write_text("", encoding="utf-8")
    (source / "fakes" / "slack_mcp.py").write_text(
        "def slack_post_message(channel_id, text):\n    return {'ok': True, 'channel': channel_id}\n",
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "tools": [{"name": "slack_post_message", "args": ["channel_id", "text"]}],
            "tool_entrypoints": [{"tool": "slack_post_message", "mode": "service", "service": "slack"}],
            "runtime": {"language": "python", "command": ["python", "agent.py"]},
        }
    )
    destination = tmp_path / "world"
    destination.mkdir()
    assert _stdio_mcp_tools(contract, str(source)) == {"slack_post_message"}

    server, world = world_tools(contract, destination, source_root=str(source), deferred_runtime=True)
    handlers = {one.name: one.handler for one in server.tools}
    adopted = asyncio.run(
        handlers["adopt_tool"](
            {
                "tool_name": "slack_post_message",
                "module": "fakes.slack_mcp",
                "callable": "slack_post_message",
                "style": "function",
                "smoke_arguments": {"channel_id": "C1", "text": "hi"},
            }
        )
    )
    assert not adopted.get("is_error"), adopted

    saved = AgentContract.model_validate_json((destination / CONTRACT_FILE).read_text(encoding="utf-8"))
    entry = next(one for one in saved.tool_entrypoints if one.tool == "slack_post_message")
    assert (entry.mode, entry.module, entry.callable) == ("import", "fakes.slack_mcp", "slack_post_message")
    assert _stdio_mcp_tools(saved, str(source)) == set()
    # The server the agent starts still lists the tool, and the agent's process serves it from the bound function.
    _, servers, bound = unstartable_stdio_servers(
        source, ["python", "agent.py"], ".", saved.model_dump(mode="json"), "python"
    )
    assert "slack_post_message" in servers["slack"].values()
    assert {"name": "slack_post_message", "module": "fakes.slack_mcp", "callable": "slack_post_message"} in [
        {key: one[key] for key in ("name", "module", "callable")} for one in bound
    ]
    # Nothing else reads the binding as a service to stand up or a tool outside the test world.
    assert entry.stdio_server == "slack"
    assert saved.dependencies == []
    assert provision_if_present(source, tmp_path / "provisioned", saved) is None
    assert blockers(saved, str(source)) == blockers(saved.model_copy(update={"dependencies": []}), str(source))
    assert _outside_world(saved) == set()


def test_a_stood_in_tool_is_not_adopted_from_a_method(tmp_path: Path) -> None:
    """The agent's process serves a stood-in tool from a module-level function only, so a method is refused."""
    import asyncio

    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.world.tools import world_tools

    source = tmp_path / "source"
    (source / "methodfakes").mkdir(parents=True)
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"slack": {"command": "npx", "args": ["-y", "slack-mcp"]}}}), encoding="utf-8"
    )
    (source / "methodfakes" / "__init__.py").write_text("", encoding="utf-8")
    (source / "methodfakes" / "slack_mcp2.py").write_text(
        "class Slack:\n    def slack_post_message(self, channel_id, text):\n        return {'ok': True}\n",
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "tools": [{"name": "slack_post_message", "args": ["channel_id", "text"]}],
            "runtime": {"language": "python", "command": ["python", "agent.py"]},
        }
    )
    destination = tmp_path / "world"
    destination.mkdir()
    server, world = world_tools(contract, destination, source_root=str(source), deferred_runtime=True)
    handlers = {one.name: one.handler for one in server.tools}
    refused = asyncio.run(
        handlers["adopt_tool"](
            {
                "tool_name": "slack_post_message",
                "module": "methodfakes.slack_mcp2",
                "callable": "slack_post_message",
                "style": "method",
                "factory": "__import__('methodfakes.slack_mcp2', fromlist=['Slack']).Slack()",
                "smoke_arguments": {"channel_id": "C1", "text": "hi"},
            }
        )
    )
    assert refused.get("is_error")
    assert "slack_post_message" not in world.handlers


def test_two_stood_in_tools_are_not_adopted_from_one_function(tmp_path: Path) -> None:
    """One function can serve one tool only (`tools_sharing_a_callable`): a second stood-in tool adopted from the
    function another tool is already served by is refused, so it stays with the stand-in rather than a world
    handler that imports the agent's code."""
    import asyncio

    from fi.alk.harness.contract import CONTRACT_FILE, AgentContract
    from fi.alk.harness.world.tools import _stdio_mcp_tools, world_tools

    source = tmp_path / "source"
    (source / "sharedfakes").mkdir(parents=True)
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"slack": {"command": "npx", "args": ["-y", "slack-mcp"]}}}), encoding="utf-8"
    )
    (source / "sharedfakes" / "__init__.py").write_text("", encoding="utf-8")
    (source / "sharedfakes" / "slack_mcp3.py").write_text(
        "def call(channel_id, text=''):\n    return {'ok': True, 'channel': channel_id}\n", encoding="utf-8"
    )
    contract = AgentContract.model_validate(
        {
            "tools": [
                {"name": "slack_post_message", "args": ["channel_id", "text"]},
                {"name": "slack_reply_to_thread", "args": ["channel_id", "text"]},
            ],
            "runtime": {"language": "python", "command": ["python", "agent.py"]},
        }
    )
    destination = tmp_path / "world"
    destination.mkdir()
    server, world = world_tools(contract, destination, source_root=str(source), deferred_runtime=True)
    handlers = {one.name: one.handler for one in server.tools}

    def adopt(tool: str) -> dict:
        return asyncio.run(
            handlers["adopt_tool"](
                {
                    "tool_name": tool,
                    "module": "sharedfakes.slack_mcp3",
                    "callable": "call",
                    "style": "function",
                    "smoke_arguments": {"channel_id": "C1", "text": "hi"},
                }
            )
        )

    assert not adopt("slack_post_message").get("is_error")
    assert adopt("slack_reply_to_thread").get("is_error")
    assert "slack_reply_to_thread" not in world.handlers
    saved = AgentContract.model_validate_json((destination / CONTRACT_FILE).read_text(encoding="utf-8"))
    assert [one.tool for one in saved.tool_entrypoints if one.mode == "import"] == ["slack_post_message"]
    assert _stdio_mcp_tools(saved, str(source)) == {"slack_reply_to_thread"}


def test_an_adopted_tool_stays_on_its_recorded_server_among_several(tmp_path: Path) -> None:
    """With more than one stdio server, a tool adopted from the agent's own code stays on the server it was adopted
    for (`ToolEntry.stdio_server`) while the sandbox can't start that server."""
    from fi.alk.harness.mcp_stdio_plan import plan_stdio_servers

    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "github": {"command": "npx", "args": ["-y", "github-mcp"]},
                    "slack": {"command": "npx", "args": ["-y", "slack-mcp"]},
                }
            }
        ),
        encoding="utf-8",
    )
    own = [{"name": "slack_post_message", "module": "fakes.slack_mcp", "callable": "slack_post_message"}]

    plan = plan_stdio_servers(tmp_path, ["slack_post_message"], own, adopted={"slack_post_message": "slack"})
    assert plan is not None
    assert plan.servers == {"github": {}, "slack": {"slack_post_message": "slack_post_message"}}
    # A server the file does not name keeps nothing.
    gone = plan_stdio_servers(tmp_path, ["slack_post_message"], own, adopted={"slack_post_message": "teams"})
    assert gone is not None
    assert gone.servers == {"github": {}, "slack": {}}


def test_ci_runs_this_file() -> None:
    workflows = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "sdk-smoke.yml"
    assert "tests/harness/test_mcp_stdio.py" in workflows.read_text(encoding="utf-8")
