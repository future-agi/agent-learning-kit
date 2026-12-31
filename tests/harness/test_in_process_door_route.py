"""Routed tools: an agent's in-process tools answered by a prebuilt world's MCP endpoint, through its binding, when
the agent runs on an environment it was not built for and its own backend is not there."""

from __future__ import annotations

import asyncio
import importlib.machinery
import json
import socket
import subprocess
import sys
import threading
import time
import types
from dataclasses import dataclass
from pathlib import Path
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


def test_a_claude_agent_sdk_tool_called_by_keyword_still_sends_the_dict_inside(world_mcp, monkeypatch):
    monkeypatch.setattr(bootstrap, "FRAMEWORK", "claude_agent_sdk")

    async def lookup_order(**kwargs: Any) -> dict[str, Any]:
        raise AssertionError("the customer's backend is never called")

    async def lookup_by_param(tool_input: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("the customer's backend is never called")

    asyncio.run(bootstrap.door("lookup_order")(lookup_order)(args={"order_id": "W1001"}))
    asyncio.run(bootstrap.door("lookup_order")(lookup_by_param)(tool_input={"order_id": "W1002"}))
    assert world_mcp.calls == [
        ("lookup_order", {"order_id": "W1001"}),
        ("lookup_order", {"order_id": "W1002"}),
    ]


@pytest.mark.parametrize(
    ("declared", "sent"),
    [
        ({"lookup_order": ["order_id"]}, {"order_id": "W1001"}),
        ({"lookup_order": ["tool_input"]}, {"tool_input": {"order_id": "W1001"}}),
        ({}, {"tool_input": {"order_id": "W1001"}}),
    ],
    ids=["contract_names_the_keys", "contract_names_the_parameter", "no_contract"],
)
def test_the_world_gets_a_one_dict_handlers_arguments_as_the_contract_names_them(
    world_mcp, monkeypatch, declared, sent
):
    monkeypatch.setattr(bootstrap, "FRAMEWORK", "")
    monkeypatch.setattr(bootstrap, "DECLARED_ARGUMENTS", declared, raising=False)

    def lookup_order(tool_input: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("the customer's backend is never called")

    bootstrap.door("lookup_order")(lookup_order)({"order_id": "W1001"})
    assert world_mcp.calls == [("lookup_order", sent)]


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


@pytest.mark.parametrize(("route", "ran"), [("mcp", False), ("", True)])
def test_a_door_that_cannot_install_stops_a_routed_agent_before_its_tool_runs(
    tmp_path, route, ran
):
    """Under route mode a hook that cannot put the door in place stops the process, so
    the tool's own body never runs; without route mode the agent runs as before."""
    hook = tmp_path / "hook"
    hook.mkdir()
    harness = Path(bootstrap.__file__).parent
    (hook / "sitecustomize.py").write_bytes(
        (harness / "livekit_tool_trace_bootstrap.py").read_bytes()
    )
    (hook / "in_process_door_bootstrap.py").write_text(
        "def install():\n    raise RuntimeError('no door')\n"
    )
    app = tmp_path / "app"
    app.mkdir()
    (app / "agent.py").write_text(
        "def lookup_order(order_id):\n    print('body ran')\n    return order_id\n\n"
        "if __name__ == '__main__':\n    lookup_order('W1')\n"
    )
    bound = [{"name": "lookup_order", "module": "agent", "callable": "lookup_order"}]
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "ALK_WORLD_DOOR_URL": "http://127.0.0.1:1",
        "ALK_WORLD_DOOR_ROUTE": route,
        "ALK_WORLD_DOOR_BINDINGS": json.dumps(bound),
    }
    done = subprocess.run(
        [sys.executable, "-m", "agent"],
        cwd=app,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ("body ran" in done.stdout) is ran, done.stderr
    assert (done.returncode == 0) is ran, done.stderr


class _Sourceless:
    """A loader that has the module's code but not its source."""

    def get_source(self, name: str) -> str | None:
        return None

    def get_code(self, name: str) -> str:
        return "the module's own code"

    def get_filename(self, name: str) -> str:
        return f"{name}.py"


class _OneToolMadeByAFactory(_Sourceless):
    def get_source(self, name: str) -> str | None:
        return (
            "def lookup_order(order_id):\n    return order_id\n\n"
            "start_return = (lambda: lambda order_id: order_id)()\n"
        )


def test_a_module_run_as_main_with_a_tool_the_door_misses_is_not_run_in_route_mode(
    monkeypatch,
):
    """Run as `__main__`, a tool the door's decorator cannot reach is never wrapped:
    under route mode the module is not run; without it, the module runs as before."""
    targets = {"lookup_order": "lookup_order"}
    monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
    with pytest.raises(ImportError, match="lookup_order"):
        bootstrap._DoorLoader(_Sourceless(), targets).get_code("agent")
    both = {**targets, "start_return": "start_return"}
    with pytest.raises(ImportError, match="start_return"):
        bootstrap._DoorLoader(_OneToolMadeByAFactory(), both).get_code("agent")

    monkeypatch.setattr(bootstrap, "ROUTE", "")
    loader = bootstrap._DoorLoader(_Sourceless(), targets)
    assert loader.get_code("agent") == "the module's own code"


def test_a_bound_module_the_door_cannot_read_is_not_loaded_in_route_mode(monkeypatch):
    """A module whose loader cannot give its source would load without the door:
    under route mode it is not loaded, and without it it loads as before."""
    spec = importlib.machinery.ModuleSpec("agent", object())
    path_finder = types.SimpleNamespace(find_spec=lambda name, path=None: spec)
    monkeypatch.setattr(
        bootstrap,
        "importlib",
        types.SimpleNamespace(machinery=types.SimpleNamespace(PathFinder=path_finder)),
    )
    finder = bootstrap._DoorFinder({"agent": {"lookup_order": "lookup_order"}})

    monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
    with pytest.raises(ImportError, match="agent"):
        finder.find_spec("agent")

    monkeypatch.setattr(bootstrap, "ROUTE", "")
    assert finder.find_spec("agent") is spec


def test_a_bound_module_the_path_finder_misses_is_not_left_to_another_finder(
    monkeypatch,
):
    """Another finder would load the module without the door: under route mode it is
    not loaded, and without it the next finder is asked as before."""
    path_finder = types.SimpleNamespace(find_spec=lambda name, path=None: None)
    monkeypatch.setattr(
        bootstrap,
        "importlib",
        types.SimpleNamespace(machinery=types.SimpleNamespace(PathFinder=path_finder)),
    )
    finder = bootstrap._DoorFinder({"agent": {"lookup_order": "lookup_order"}})

    monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
    with pytest.raises(ImportError, match="agent"):
        finder.find_spec("agent")
    # A module that is not bound is never the door's to refuse.
    assert finder.find_spec("other") is None

    monkeypatch.setattr(bootstrap, "ROUTE", "")
    assert finder.find_spec("agent") is None


def test_a_module_with_a_tool_the_decorator_misses_is_not_imported_in_route_mode(
    tmp_path, monkeypatch
):
    """A tool defined under an `if` is wrapped by attribute only after the module ran,
    so a list built during the import keeps its own body: under route mode the module
    is not loaded; without it, it loads as before."""
    (tmp_path / "gated_tools_mod.py").write_text(
        "ENABLED = True\n\ndef lookup_order(order_id):\n    return order_id\n\n"
        "if ENABLED:\n    def issue_refund(order_id):\n        return order_id\n\n"
        "TOOLS = [lookup_order, issue_refund]\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    targets = {"lookup_order": "lookup_order", "issue_refund": "issue_refund"}
    before = list(sys.meta_path)
    try:
        sys.meta_path.insert(0, bootstrap._DoorFinder({"gated_tools_mod": targets}))
        monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
        with pytest.raises(ImportError, match="issue_refund"):
            importlib.import_module("gated_tools_mod")
        assert "gated_tools_mod" not in sys.modules

        monkeypatch.setattr(bootstrap, "ROUTE", "")
        loaded = importlib.import_module("gated_tools_mod")
        assert getattr(loaded.issue_refund, "__alk_world_door__", False)
        assert not getattr(loaded.TOOLS[1], "__alk_world_door__", False)
    finally:
        sys.meta_path[:] = before
        sys.modules.pop("gated_tools_mod", None)


def test_a_bound_module_s_file_imported_under_a_package_name_gets_the_door(
    tmp_path, monkeypatch
):
    """fastapi-cli imports `app.py` in a folder with an `__init__.py` as
    `<folder>.app`. Under route mode the door finds the bound module `app` by its
    file and wraps its tools; a module of the same last name in another file, and
    any module without route mode, is loaded as it is."""
    tool = "def lookup_order(order_id):\n    return order_id\n"
    for package in ("door_pkg_start", "door_pkg_other"):
        (tmp_path / package).mkdir()
        (tmp_path / package / "__init__.py").write_text("")
        (tmp_path / package / "app.py").write_text(tool)
    monkeypatch.chdir(tmp_path / "door_pkg_start")
    monkeypatch.syspath_prepend(str(tmp_path))
    names = ("door_pkg_start", "door_pkg_start.app", "door_pkg_other")
    before = list(sys.meta_path)
    try:
        sys.meta_path.insert(
            0, bootstrap._DoorFinder({"app": {"lookup_order": "lookup_order"}})
        )
        monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
        routed = importlib.import_module("door_pkg_start.app")
        assert getattr(routed.lookup_order, "__alk_world_door__", False)
        other = importlib.import_module("door_pkg_other.app")
        assert not getattr(other.lookup_order, "__alk_world_door__", False)

        for name in names:
            sys.modules.pop(name, None)
        monkeypatch.setattr(bootstrap, "ROUTE", "")
        plain = importlib.import_module("door_pkg_start.app")
        assert not getattr(plain.lookup_order, "__alk_world_door__", False)
    finally:
        sys.meta_path[:] = before
        for name in (*names, "door_pkg_other.app"):
            sys.modules.pop(name, None)


@pytest.mark.parametrize(
    ("command", "routed"), [(["-m", "app"], True), (["app.py"], False)]
)
def test_a_bound_module_named_from_above_its_folder_is_routed_or_stopped(
    tmp_path, command, routed
):
    """The tools' module bound by its name from a folder above the one the agent
    starts in: imported there under a shorter name, the door finds it by its file
    and routes its tools; started from its file, the process stops. Its own body
    never runs."""
    hook = _door_hook(tmp_path)
    folder = tmp_path / "agents" / "a"
    folder.mkdir(parents=True)
    (folder / "app.py").write_text(
        "def lookup_order(order_id):\n    print('body ran')\n    return order_id\n\n"
        "if __name__ == '__main__':\n"
        "    print('door', getattr(lookup_order, '__alk_world_door__', False))\n"
        # Routed, the call fails against the closed port without running the body.
        "    try:\n        lookup_order('W1')\n    except Exception:\n        pass\n"
    )
    bound = [
        {"name": "lookup_order", "module": "agents.a.app", "callable": "lookup_order"}
    ]
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "ALK_WORLD_DOOR_URL": "http://127.0.0.1:1",
        "ALK_WORLD_DOOR_ROUTE": "mcp",
        "ALK_WORLD_DOOR_BINDINGS": json.dumps(bound),
    }
    done = subprocess.run(
        [sys.executable, *command],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "body ran" not in done.stdout, done.stderr
    if routed:
        assert done.returncode == 0 and "door True" in done.stdout, done.stderr
    else:
        assert done.returncode != 0, done.stderr
        assert "started from its file" in done.stderr, done.stderr


@pytest.mark.parametrize(
    ("command", "routed"), [(["server.py"], True), (["src/tools.py"], False)]
)
def test_a_bound_module_named_from_the_src_folder_is_routed_or_stopped(
    tmp_path, command, routed
):
    """The tools' module bound by its name from the `src` folder, as the source check
    names it: imported from the root as `src.tools`, the door finds it by its file
    and routes its tools; started from its file, the process stops. Its own body
    never runs."""
    hook = _door_hook(tmp_path)
    root = tmp_path / "agent"
    (root / "src").mkdir(parents=True)
    (root / "src" / "tools.py").write_text(
        "def lookup_order(order_id):\n    print('body ran')\n    return order_id\n\n"
        "if __name__ == '__main__':\n    lookup_order('W1')\n"
    )
    (root / "server.py").write_text(
        "import src.tools\n\n"
        "door = getattr(src.tools.lookup_order, '__alk_world_door__', False)\n"
        "print('door', door)\n"
        # Routed, the call fails against the closed port without running the body.
        "try:\n    src.tools.lookup_order('W1')\nexcept Exception:\n    pass\n"
    )
    bound = [{"name": "lookup_order", "module": "tools", "callable": "lookup_order"}]
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "ALK_WORLD_DOOR_URL": "http://127.0.0.1:1",
        "ALK_WORLD_DOOR_ROUTE": "mcp",
        "ALK_WORLD_DOOR_BINDINGS": json.dumps(bound),
    }
    done = subprocess.run(
        [sys.executable, *command],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "body ran" not in done.stdout, done.stderr
    if routed:
        assert done.returncode == 0 and "door True" in done.stdout, done.stderr
    else:
        assert done.returncode != 0, done.stderr
        assert "started from its file" in done.stderr, done.stderr


def _run_routed(hook: Path, bound: list[dict[str, str]], command, cwd: Path):
    """The agent's start under route mode, with the door's hook in place and a world
    out of reach."""
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "ALK_WORLD_DOOR_URL": "http://127.0.0.1:1",
        "ALK_WORLD_DOOR_ROUTE": "mcp",
        "ALK_WORLD_DOOR_BINDINGS": json.dumps(bound),
    }
    return subprocess.run(
        [sys.executable, *command],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


_TOOL_SOURCE = (
    "def lookup_order(order_id):\n    print('body ran')\n    return order_id\n"
)
# Prints whether the tool `{name}` has the door, then calls it: routed, the call
# fails against the closed port without running the body.
_DOOR_AND_CALL = (
    "print('door', getattr({name}, '__alk_world_door__', False))\n"
    "try:\n    {name}('W1')\nexcept Exception:\n    pass\n"
)


def test_a_bound_module_imported_after_the_server_changes_directory_is_routed(
    tmp_path,
):
    """A server started as a console script that changes into a folder of the agent's
    and imports the app from there (gunicorn --chdir app main:app) loads the bound
    module `app.main` as `main`. The door's folders were made absolute when it was
    installed, so it still finds the file and routes its tools. Its own body never
    runs."""
    hook = _door_hook(tmp_path)
    root = tmp_path / "agent"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text(_TOOL_SOURCE)
    # Outside the agent's folder, as a console script is, so `sys.path` does not
    # hold the folder the agent starts in.
    launcher = tmp_path / "bin"
    launcher.mkdir()
    (launcher / "serve.py").write_text(
        "import os\nimport sys\n\n"
        "os.chdir('app')\n"
        "sys.path.insert(0, os.getcwd())\n"
        "import main\n\n" + _DOOR_AND_CALL.format(name="main.lookup_order")
    )
    bound = [{"name": "lookup_order", "module": "app.main", "callable": "lookup_order"}]
    done = _run_routed(hook, bound, [str(launcher / "serve.py")], root)
    assert done.returncode == 0, done.stderr
    assert "door True" in done.stdout, done.stderr
    assert "body ran" not in done.stdout, done.stderr


def test_a_root_script_beside_a_bound_package_of_its_name_is_not_stopped(tmp_path):
    """The agent's folder is named `agent` in the build, as the control process is.
    A root `main.py` that imports the bound `agent.main` is not that module's file,
    though the folder above spells the same name: the process starts and the tool
    is routed. Its own body never runs."""
    hook = _door_hook(tmp_path)
    root = tmp_path / "build" / "agent"
    (root / "agent").mkdir(parents=True)
    (root / "agent" / "__init__.py").write_text("")
    (root / "agent" / "main.py").write_text(_TOOL_SOURCE)
    (root / "main.py").write_text(
        "from agent.main import lookup_order\n\n"
        + _DOOR_AND_CALL.format(name="lookup_order")
    )
    bound = [
        {"name": "lookup_order", "module": "agent.main", "callable": "lookup_order"}
    ]
    done = _run_routed(hook, bound, ["main.py"], root)
    assert done.returncode == 0, done.stderr
    assert "started from its file" not in done.stderr, done.stderr
    assert "door True" in done.stdout, done.stderr
    assert "body ran" not in done.stdout, done.stderr


def test_a_root_module_of_a_bound_module_s_last_name_loads_as_it_is(tmp_path):
    """In the build folder `agent`, `import tools` loads a root `tools.py` that is not
    bound, though the folder above spells the bound `agent.tools` to it: it loads as
    it is, and the bound module is routed when imported by its name."""
    hook = _door_hook(tmp_path)
    root = tmp_path / "build" / "agent"
    (root / "agent").mkdir(parents=True)
    (root / "agent" / "__init__.py").write_text("")
    (root / "agent" / "tools.py").write_text(_TOOL_SOURCE)
    (root / "tools.py").write_text("HELPER = 'plain'\n")
    (root / "server.py").write_text(
        "import tools\nimport agent.tools\n\n"
        "print('helper', tools.HELPER)\n"
        + _DOOR_AND_CALL.format(name="agent.tools.lookup_order")
    )
    bound = [
        {"name": "lookup_order", "module": "agent.tools", "callable": "lookup_order"}
    ]
    done = _run_routed(hook, bound, ["server.py"], root)
    assert done.returncode == 0, done.stderr
    assert "helper plain" in done.stdout, done.stderr
    assert "door True" in done.stdout, done.stderr
    assert "body ran" not in done.stdout, done.stderr


def test_a_src_module_of_a_root_bound_module_s_name_loads_as_it_is(tmp_path):
    """The bound module `tools` is the root `tools.py`. A different `src/tools.py`,
    imported as `src.tools`, also spells `tools` from the `src` folder, but the name
    is found at the root first: it loads as it is, and the root module is routed
    when imported by its name."""
    hook = _door_hook(tmp_path)
    root = tmp_path / "agent"
    (root / "src").mkdir(parents=True)
    (root / "tools.py").write_text(_TOOL_SOURCE)
    (root / "src" / "tools.py").write_text("HELPER = 'plain'\n")
    (root / "server.py").write_text(
        "import src.tools\nimport tools\n\n"
        "print('helper', src.tools.HELPER)\n"
        + _DOOR_AND_CALL.format(name="tools.lookup_order")
    )
    bound = [{"name": "lookup_order", "module": "tools", "callable": "lookup_order"}]
    done = _run_routed(hook, bound, ["server.py"], root)
    assert done.returncode == 0, done.stderr
    assert "helper plain" in done.stdout, done.stderr
    assert "door True" in done.stdout, done.stderr
    assert "body ran" not in done.stdout, done.stderr


def test_an_imported_module_whose_source_cannot_be_read_is_not_loaded_in_route_mode(
    monkeypatch,
):
    """With no source the door could only wrap the tools by attribute, after the
    module ran: under route mode the module is not run."""
    monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
    loader = bootstrap._DoorLoader(_Sourceless(), {"lookup_order": "lookup_order"})
    with pytest.raises(ImportError, match="lookup_order"):
        loader.exec_module(types.ModuleType("agent"))


def test_a_bound_module_s_own_file_is_found_as_the_main_script(tmp_path, monkeypatch):
    """What the route-mode stop decides on: whether the main script is the file of a
    bound module, resolved where Python finds that module."""
    monkeypatch.chdir(tmp_path)
    found = bootstrap.module_started_from_file
    assert found(["app"], "app.py", [""]) == "app"
    assert found(["app"], "./app.py", [""]) == "app"
    assert found(["app"], str(tmp_path / "app.py"), [""]) == "app"
    assert found(["src.app"], "src/app.py", [""]) == "src.app"
    # Started from its own folder, the module is found in that folder.
    assert found(["app"], "src/app.py", ["", "src"]) == "app"
    assert found(["app"], "src/app.py", [""]) is None
    # A package's `__init__.py` is its file; a name from a folder above is found there.
    assert found(["tools"], "tools/__init__.py", [""]) == "tools"
    above = f"{tmp_path.name}.app"
    assert found([above], "app.py", [str(tmp_path.parent)]) == above
    # Another script, a module start, code or no script: no bound module's file.
    assert found(["app"], "server.py", [""]) is None
    assert found(["app"], "-m", [""]) is None
    assert found(["app"], "-c", [""]) is None
    assert found(["app"], "", [""]) is None


def _door_hook(tmp_path: Path) -> Path:
    """The hook as the harness places it: the tool-trace file as `sitecustomize`, the
    door beside it."""
    hook = tmp_path / "hook"
    hook.mkdir()
    harness = Path(bootstrap.__file__).parent
    (hook / "sitecustomize.py").write_bytes(
        (harness / "livekit_tool_trace_bootstrap.py").read_bytes()
    )
    (hook / "in_process_door_bootstrap.py").write_bytes(
        Path(bootstrap.__file__).read_bytes()
    )
    return hook


@pytest.mark.parametrize(("route", "ran"), [("mcp", False), ("", True)])
def test_a_bound_module_started_by_its_path_is_stopped_in_route_mode(
    tmp_path, route, ran
):
    """Run from its file, a bound module never goes through the door's import hook:
    under route mode the process stops before the tool's own body runs; without route
    mode the agent runs as before."""
    hook = _door_hook(tmp_path)
    app = tmp_path / "app"
    app.mkdir()
    (app / "agent.py").write_text(
        "def lookup_order(order_id):\n    print('body ran')\n    return order_id\n\n"
        "if __name__ == '__main__':\n    lookup_order('W1')\n"
    )
    bound = [{"name": "lookup_order", "module": "agent", "callable": "lookup_order"}]
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "ALK_WORLD_DOOR_URL": "http://127.0.0.1:1",
        "ALK_WORLD_DOOR_ROUTE": route,
        "ALK_WORLD_DOOR_BINDINGS": json.dumps(bound),
    }
    done = subprocess.run(
        [sys.executable, "agent.py"],
        cwd=app,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ("body ran" in done.stdout) is ran, done.stderr
    assert (done.returncode == 0) is ran, done.stderr
    assert ("started from its file" in done.stderr) is not ran, done.stderr


@pytest.mark.parametrize("route", ["mcp", ""])
def test_a_routed_door_writes_the_mark_the_runner_waits_for(tmp_path, route):
    """Once the door is in place under route mode it writes its mark, which the
    runner reads from outside the agent's process; without route mode it writes
    none."""
    hook = _door_hook(tmp_path)
    app = tmp_path / "app"
    app.mkdir()
    (app / "agent.py").write_text(
        "def lookup_order(order_id):\n    return order_id\n\nprint('started')\n"
    )
    world = tmp_path / "world"
    world.mkdir()
    mark = world / "world-door.installed"
    bound = [{"name": "lookup_order", "module": "agent", "callable": "lookup_order"}]
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "ALK_WORLD_DOOR_URL": "http://127.0.0.1:1",
        "ALK_WORLD_DOOR_ROUTE": route,
        "ALK_WORLD_DOOR_BINDINGS": json.dumps(bound),
        "ALK_WORLD_DOOR_MARK": str(mark),
    }
    done = subprocess.run(
        [sys.executable, "-m", "agent"],
        cwd=app,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0 and "started" in done.stdout, done.stderr
    assert mark.is_file() is (route == "mcp"), done.stderr
    if route == "mcp":
        assert mark.read_text(encoding="utf-8").strip().isdigit()


def test_a_bound_class_is_never_left_unrouted_in_route_mode(tmp_path, monkeypatch) -> None:
    import importlib

    # Case 1: imported through _DoorFinder under route mode -> ImportError, not left in sys.modules.
    module_name = "routed_class_tool_fresh"
    (tmp_path / f"{module_name}.py").write_text(
        "class FinishTool:\n    @classmethod\n    def create(cls):\n        return cls()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(bootstrap, "URL", "http://127.0.0.1:1")
    monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
    monkeypatch.setenv(
        "ALK_WORLD_DOOR_BINDINGS",
        json.dumps([{"name": "finish", "module": module_name, "callable": "FinishTool"}]),
    )
    before_meta = list(sys.meta_path)
    try:
        assert bootstrap.install() is True
        with pytest.raises(ImportError, match="FinishTool"):
            importlib.import_module(module_name)
        assert module_name not in sys.modules
    finally:
        sys.meta_path[:] = before_meta
        sys.modules.pop(module_name, None)

    # Case 2: already in sys.modules when install() runs -> ImportError under mcp; untouched under "".
    loaded_name = "routed_class_tool_loaded"
    loaded_mod = types.ModuleType(loaded_name)

    class FinishTool:
        @classmethod
        def create(cls):
            return cls()

    loaded_mod.FinishTool = FinishTool
    sys.modules[loaded_name] = loaded_mod
    monkeypatch.setenv(
        "ALK_WORLD_DOOR_BINDINGS",
        json.dumps([{"name": "finish", "module": loaded_name, "callable": "FinishTool"}]),
    )
    before_meta = list(sys.meta_path)
    try:
        monkeypatch.setattr(bootstrap, "ROUTE", "mcp")
        with pytest.raises(ImportError, match="FinishTool"):
            bootstrap.install()
        sys.meta_path[:] = before_meta
        monkeypatch.setattr(bootstrap, "ROUTE", "")
        assert bootstrap.install() is True
        assert loaded_mod.FinishTool is FinishTool
        assert isinstance(loaded_mod.FinishTool.create(), FinishTool)
    finally:
        sys.meta_path[:] = before_meta
        sys.modules.pop(loaded_name, None)
