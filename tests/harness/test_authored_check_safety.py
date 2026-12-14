"""Safety tests for authored checks, setup/ready, and handlers (TH-14417)."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import privilege
from fi.alk.harness.catalogue import Catalogue, SubGoal, save_catalogue
from fi.alk.harness.checks import run_check, run_world_check
from fi.alk.harness.contract import AgentContract, ToolSpec
from fi.alk.harness.folder import apply_setup, check_file, check_ready
from fi.alk.harness.handler_child import ChildWorld, HandlerChannel, start_handler_child
from fi.alk.harness.hosted_scheduler import _run_phase
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.scenario import Scenario
from fi.alk.harness.scenario_source import ScenarioDocumentInvalid, _compile_entry
from fi.alk.harness.scenario_tools import scenario_tools
from fi.alk.harness.world import handler_child as world_handler_child
from fi.alk.harness.world import tools as world_tools_module
from fi.alk.harness.world.provision import _compiled as compile_provision_check
from fi.alk.harness.world.runtime import Db, GeneratedWorld
from fi.alk.harness.world.snapshot import save as save_world
from fi.alk.harness.world.stores import StoreError
from fi.alk.harness.world.stores.inprocess import InProcessStore
from fi.alk.harness.world.stores.prove import prove_checks_bite
from fi.alk.harness.world.stores.written import _compile as compile_written_store


def _build_world(*, isolated: bool = False) -> GeneratedWorld:
    world = GeneratedWorld(":memory:", kind="sqlite")
    world.store.apply(
        "CREATE TABLE orders (order_id TEXT PRIMARY KEY, status TEXT);"
        "INSERT INTO orders VALUES ('O1', 'open');"
    )
    world.handlers = {
        "close_order": (
            "def handle(args, db):\n"
            "    db.execute(\"UPDATE orders SET status = 'closed' WHERE order_id = ?\", "
            "(args['order_id'],))\n"
            "    return {'closed': args['order_id']}\n"
        )
    }
    world.isolated = isolated
    return world


def _build_saved_world(tmp_path: Path) -> tuple[Path, AgentContract]:
    world = _build_world(isolated=False)
    contract = AgentContract(
        agent="orders",
        tools=[
            ToolSpec(
                name="close_order",
                parameters={
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            )
        ],
    )
    save_world(world, tmp_path, notes="test world")
    save_catalogue(Catalogue(sub_goals=[]), tmp_path)
    return tmp_path, contract


class _MinimalRowsStore:
    key = "rows"

    def start(self) -> None:
        return None

    def query(self, sql: str, params=()) -> list[dict[str, object]]:
        return [{"order_id": "O1", "status": "open"}]


@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize(
    ("exit_stmt", "expected_fragment"),
    [
        ("sys.exit(2)", "SystemExit 2"),
        ("raise SystemExit(2)", "SystemExit 2"),
        ("sys.exit(0)", "SystemExit 0"),
        ("sys.exit()", "SystemExit)"),
        ("sys.exit('bad args')", "SystemExit bad args"),
    ],
)
def test_authored_check_system_exit_returns_broken_outcome(
    monkeypatch: pytest.MonkeyPatch,
    isolated: bool,
    exit_stmt: str,
    expected_fragment: str,
) -> None:
    if isolated:
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    else:
        monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)

    source = f"import sys\ndef check(world, calls):\n    {exit_stmt}\n"
    outcome = run_check(source, _build_world(isolated=isolated), [], name="trial")

    assert not outcome.held
    assert outcome.broken
    assert "exit" in outcome.said
    assert expected_fragment in outcome.said


@pytest.mark.parametrize("isolated", [False, True])
def test_authored_check_module_level_system_exit_returns_broken_outcome(
    monkeypatch: pytest.MonkeyPatch,
    isolated: bool,
) -> None:
    if isolated:
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    else:
        monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)

    source = "import sys\nsys.exit(2)\ndef check(world, calls):\n    return None\n"
    outcome = run_check(source, _build_world(isolated=isolated), [], name="trial")

    assert not outcome.held
    assert outcome.broken
    assert "SystemExit 2" in outcome.said


def test_world_check_setup_and_ready_catch_system_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    world = _build_world()

    world_outcome = run_world_check(
        "import sys\ndef check(world):\n    sys.exit(2)\n", world, name="world-trial"
    )
    assert not world_outcome.held
    assert world_outcome.broken
    assert "SystemExit 2" in world_outcome.said

    setup_outcome = apply_setup(
        Scenario(
            name="s1",
            setup_code="import sys\ndef setup(world):\n    sys.exit(2)\n",
        ),
        world,
    )
    assert not setup_outcome.ok
    assert setup_outcome.broken
    assert "SystemExit 2" in setup_outcome.said

    ready_outcome = check_ready(
        Scenario(
            name="s1",
            ready_code="import sys\ndef ready(world):\n    sys.exit(2)\n",
        ),
        world,
    )
    assert not ready_outcome.ok
    assert ready_outcome.broken
    assert "SystemExit 2" in ready_outcome.said


@pytest.mark.parametrize("isolated", [False, True])
@pytest.mark.parametrize(
    ("raise_stmt", "expected_name"),
    [
        ("raise KeyboardInterrupt('check abort')", "KeyboardInterrupt"),
        ("raise KeyboardInterrupt()", "KeyboardInterrupt"),
        ("raise GeneratorExit()", "GeneratorExit"),
    ],
)
def test_authored_check_catches_authored_keyboard_interrupt_and_generator_exit(
    monkeypatch: pytest.MonkeyPatch,
    isolated: bool,
    raise_stmt: str,
    expected_name: str,
) -> None:
    if isolated:
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    else:
        monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)

    source = f"def check(world, calls):\n    {raise_stmt}\n"
    outcome = run_check(source, _build_world(isolated=isolated), [], name="trial")

    assert not outcome.held
    assert outcome.broken
    assert expected_name in outcome.said


def test_real_sigint_is_not_swallowed_by_evaluate_authored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        source = (
            "import os, signal\n"
            "def check(world, calls):\n"
            "    os.kill(os.getpid(), signal.SIGINT)\n"
            "    return None\n"
        )
        with pytest.raises(KeyboardInterrupt):
            run_check(source, _build_world(), [], name="sigint-trial")
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, previous)


@pytest.mark.parametrize(
    ("import_line", "expected_module"),
    [
        ("import fi.alk.harness.__main__", "fi.alk.harness.__main__"),
        ("import fi.alk.harness", "fi.alk.harness"),
        ("from fi.alk.harness import __main__", "fi.alk.harness.__main__"),
        ("from fi.alk.harness import cli", "fi.alk.harness"),
        ("from fi.alk.harness.__main__ import main", "fi.alk.harness.__main__"),
        ("from fi.alk import harness", "fi.alk.harness"),
        ("__import__('fi.alk.harness.__main__')", "fi.alk.harness.__main__"),
        ("from fi.alk.harness.world.runtime import Call", "fi.alk.harness.world.runtime"),
    ],
)
@pytest.mark.parametrize("placement", ["top_level", "inside_check"])
def test_authored_check_blocks_fi_alk_harness_imports(
    monkeypatch: pytest.MonkeyPatch,
    import_line: str,
    expected_module: str,
    placement: str,
) -> None:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    if placement == "top_level":
        source = f"{import_line}\ndef check(world, calls):\n    return None\n"
    else:
        source = f"def check(world, calls):\n    {import_line}\n    return None\n"

    outcome = run_check(source, _build_world(), [], name="trial")

    assert not outcome.held
    assert outcome.broken
    assert expected_module in outcome.said
    assert "not allowed" in outcome.said
    assert "SystemExit" not in outcome.said


def test_scenario_tools_try_check_survives_system_exit_and_blocked_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    world_root, contract = _build_saved_world(tmp_path)
    server, _catalogue = scenario_tools(
        contract,
        world_root,
        tmp_path / "suite",
        wanted=1,
    )
    try_check_handler = next(
        spec for spec in server.tools if spec.name == "try_check"
    ).handler

    exiting_reply = asyncio.run(
        try_check_handler(
            {
                "check": "import sys\ndef check(world, calls):\n    sys.exit(2)\n",
                "calls": [],
            }
        )
    )
    exiting_text = exiting_reply["content"][0]["text"]
    assert "broken:" in exiting_text
    assert "SystemExit 2" in exiting_text

    import_reply = asyncio.run(
        try_check_handler(
            {
                "check": (
                    "def check(world, calls):\n"
                    "    import fi.alk.harness.__main__\n"
                    "    return None\n"
                ),
                "calls": [],
            }
        )
    )
    import_text = import_reply["content"][0]["text"]
    assert "broken:" in import_text
    assert "fi.alk.harness.__main__" in import_text
    assert "not allowed" in import_text

    normal_check = (
        "import json\n"
        "def check(world, calls):\n"
        "    orders = world.state()['orders']\n"
        "    closed = [row for row in orders if same_id(row['order_id'], 'o-1') and row['status'] == 'closed']\n"
        "    return None if closed and json.dumps(closed) else 'order not closed'\n"
    )
    held_reply = asyncio.run(
        try_check_handler(
            {
                "check": normal_check,
                "calls": [{"tool": "close_order", "arguments": {"order_id": "O1"}}],
            }
        )
    )
    failed_reply = asyncio.run(
        try_check_handler(
            {
                "check": normal_check,
                "calls": [],
            }
        )
    )
    assert held_reply["content"][0]["text"].startswith("held:")
    assert failed_reply["content"][0]["text"].startswith("failed: order not closed")


def test_world_tools_try_check_and_add_sub_goal_survive_system_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    world_root, contract = _build_saved_world(tmp_path)
    server, _world = world_tools_module.world_tools(contract, world_root)
    try_check_handler = next(
        spec for spec in server.tools if spec.name == "try_check"
    ).handler
    add_sub_goal_handler = next(
        spec for spec in server.tools if spec.name == "add_sub_goal"
    ).handler

    exiting_reply = asyncio.run(
        try_check_handler(
            {
                "check": "import sys\ndef check(world, calls):\n    sys.exit(2)\n",
                "calls": [],
            }
        )
    )
    assert "broken:" in exiting_reply["content"][0]["text"]
    assert "SystemExit 2" in exiting_reply["content"][0]["text"]

    rejected_goal = asyncio.run(
        add_sub_goal_handler(
            {
                "name": "exiting-goal",
                "what": "order closed",
                "check": (
                    "import sys\n"
                    "def check(world, calls):\n"
                    "    _ = world.state()\n"
                    "    sys.exit(2)\n"
                ),
            }
        )
    )
    assert rejected_goal.get("is_error") is True
    assert "SystemExit 2" in rejected_goal["content"][0]["text"]

    normal_reply = asyncio.run(
        try_check_handler(
            {
                "check": (
                    "def check(world, calls):\n"
                    "    return None if succeeded(calls, 'close_order', order_id='O1') else 'missing'\n"
                ),
                "calls": [
                    {"tool": "close_order", "arguments": {"order_id": "O1"}, "ok": True}
                ],
            }
        )
    )
    assert normal_reply["content"][0]["text"].startswith("held:")


def test_normal_check_with_stdlib_and_runnable_tail_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    sub_goal = SubGoal(
        name="order-open",
        what="order exists",
        check=(
            "import datetime\n"
            "import re\n"
            "from collections import Counter\n"
            "def check(world, calls):\n"
            "    rows = world.state()['orders']\n"
            "    counts = Counter(row['status'] for row in rows)\n"
            "    if counts['open'] != 1 or not re.match(r'^O\\d+$', rows[0]['order_id']):\n"
            "        return 'unexpected state'\n"
            "    if datetime.date(2026, 12, 9).year != 2026:\n"
            "        return 'bad date'\n"
            "    return None\n"
        ),
    )
    source = check_file(sub_goal)
    assert "from fi.alk.harness.world.runtime import Call as _Call" in source

    outcome = run_check(source, _build_world(), [], name=sub_goal.name)
    assert outcome.held
    assert not outcome.broken


@pytest.mark.parametrize("isolated", [False, True])
def test_handler_system_exit_and_blocked_import_become_failed_calls(
    monkeypatch: pytest.MonkeyPatch,
    isolated: bool,
) -> None:
    if isolated:
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    else:
        monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)

    world = _build_world(isolated=isolated)
    world.handlers["exiting_tool"] = (
        "import sys\ndef handle(args, db):\n    sys.exit(2)\n"
    )
    world.handlers["harness_import_tool"] = (
        "def handle(args, db):\n    import fi.alk.harness.__main__\n    return {}\n"
    )

    exiting_call = world.call("exiting_tool", {})
    assert not exiting_call.ok
    assert not exiting_call.refused
    assert "SystemExit: 2" in exiting_call.error

    blocked_call = world.call("harness_import_tool", {})
    assert not blocked_call.ok
    assert "fi.alk.harness.__main__" in blocked_call.error
    assert "not allowed" in blocked_call.error

    ok_call = world.call("close_order", {"order_id": "O1"})
    assert ok_call.ok, ok_call.error


def test_in_process_adopted_handler_can_still_import_world_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    world = _build_world(isolated=False)
    world.handlers["adopted"] = (
        "from fi.alk.harness.world.runtime import settled\n"
        "def handle(args, db):\n"
        "    return settled({'ok': True})\n"
    )

    call = world.call("adopted", {})
    assert call.ok, call.error
    assert call.result == {"ok": True}


def test_agent_socket_child_world_survives_handler_exit_and_blocked_imports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(privilege, "_mode", IsolationMode.FIXED_USER)
    handlers = {
        "exit_tool": "import sys\ndef handle(args, db):\n    sys.exit(2)\n",
        "module_exit_tool": "import sys\nsys.exit(3)\ndef handle(args, db):\n    return {}\n",
        "interrupt_tool": "def handle(args, db):\n    raise KeyboardInterrupt('abort')\n",
        "generator_exit_tool": "def handle(args, db):\n    raise GeneratorExit()\n",
        "custom_exit_error": (
            "class CustomExitError(SystemExit):\n"
            "    pass\n"
            "def handle(args, db):\n"
            "    raise CustomExitError('stop')\n"
        ),
        "blocked_import": "def handle(args, db):\n    import fi.alk.harness.__main__\n    return {}\n",
        "allowed_runtime": (
            "from fi.alk.harness.world.runtime import call_agent_tool, settled\n\n"
            "def echo(value):\n"
            "    return {'echo': value}\n\n"
            "def handle(args, db):\n"
            "    return settled(call_agent_tool(echo, args, db, state=False))\n"
        ),
        "normal_tool": (
            "def handle(args, db):\n"
            "    return {'rows': db.query('SELECT * FROM orders')}\n"
        ),
    }
    child = start_handler_child(source=None, work_directory=tmp_path, world_index=0)
    try:
        world = ChildWorld(
            store=_MinimalRowsStore(),
            channel=HandlerChannel(child.sock),
            tools=[{"name": name} for name in handlers],
            handlers=handlers,
            refusal_signature="raises RuntimeError or CustomExitError when invalid",
        )
        exiting = world.call("exit_tool", {})
        module_exiting = world.call("module_exit_tool", {})
        interrupted = world.call("interrupt_tool", {})
        gen_exit = world.call("generator_exit_tool", {})
        custom_exit = world.call("custom_exit_error", {})
        blocked = world.call("blocked_import", {})
        allowed = world.call("allowed_runtime", {"value": "ok"})
        normal = world.call("normal_tool", {})
    finally:
        child.close()

    assert not exiting.ok and not exiting.refused and "SystemExit: 2" in exiting.error
    assert (
        not module_exiting.ok
        and not module_exiting.refused
        and "SystemExit: 3" in module_exiting.error
    )
    assert (
        not interrupted.ok
        and not interrupted.refused
        and "KeyboardInterrupt: abort" in interrupted.error
    )
    assert (
        not gen_exit.ok
        and not gen_exit.refused
        and "GeneratorExit" in gen_exit.error
    )
    assert (
        not custom_exit.ok
        and not custom_exit.refused
        and "CustomExitError: stop" in custom_exit.error
    )
    assert not blocked.ok and not blocked.refused
    assert "fi.alk.harness.__main__" in blocked.error
    assert "not allowed" in blocked.error
    assert allowed.ok and allowed.result == {"echo": "ok"}
    assert normal.ok and normal.result == {"rows": [{"order_id": "O1", "status": "open"}]}


@pytest.mark.parametrize("isolated", [False, True])
def test_run_handler_and_world_handle_directly_guard_exit_and_harness_imports(
    monkeypatch: pytest.MonkeyPatch,
    isolated: bool,
) -> None:
    if isolated:
        monkeypatch.setenv("ALK_HANDLER_ISOLATION", "process")
    else:
        monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)

    exit_source = "import sys\ndef handle(args, db):\n    sys.exit(2)\n"
    import_source = "def handle(args, db):\n    import fi.alk.harness.__main__\n    return {}\n"
    runtime_source = (
        "from fi.alk.harness.world.runtime import settled\n"
        "def handle(args, db):\n"
        "    return settled({'ok': True})\n"
    )

    with pytest.raises(world_handler_child.AuthoredExit) as direct_exit:
        world_handler_child.run_handler(exit_source, "exit_tool", {}, Db(store=None))
    assert type(direct_exit.value).__name__ == "SystemExit"
    assert str(direct_exit.value) == "2"

    with pytest.raises(ImportError, match="fi.alk.harness.__main__"):
        world_handler_child.run_handler(import_source, "import_tool", {}, Db(store=None))

    assert (
        world_handler_child.run_handler(runtime_source, "runtime_tool", {}, Db(store=None))
        == {"ok": True}
    )

    world = _build_world(isolated=isolated)
    world.handlers["exit_tool"] = exit_source
    world.handlers["import_tool"] = import_source

    with pytest.raises(Exception) as handle_exit:
        world._handle("exit_tool", {}, Db(world.store, world.state_object, world.session))
    assert not isinstance(handle_exit.value, SystemExit)
    assert type(handle_exit.value).__name__ == "SystemExit"
    assert str(handle_exit.value) == "2"

    with pytest.raises(Exception, match="not allowed"):
        world._handle("import_tool", {}, Db(world.store, world.state_object, world.session))


def test_parent_eof_raises_parent_closed_and_propagates_out_of_authored_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(world_handler_child, "_send", lambda message: None)
    monkeypatch.setattr(world_handler_child, "_receive", lambda: None)

    with pytest.raises(world_handler_child._ParentClosed):
        world_handler_child._Db().query("SELECT 1")

    with pytest.raises(world_handler_child._ParentClosed):
        world_handler_child._World({}).state()

    with pytest.raises(world_handler_child._ParentClosed):
        world_handler_child.evaluate_authored(
            "def check(world, calls):\n    world.state()\n    return None\n",
            world_handler_child._World({}),
            kind="check",
            name="eof-check",
        )

    with pytest.raises(world_handler_child._ParentClosed):
        world_handler_child.run_handler(
            "def handle(args, db):\n    return db.query('SELECT 1')\n",
            "eof_handler",
            {},
            world_handler_child._Db(),
        )


def test_scenario_source_and_hosted_scheduler_handle_exit_and_blocked_imports() -> None:
    with pytest.raises(ScenarioDocumentInvalid, match="not allowed"):
        _compile_entry(
            "import fi.alk.harness.__main__\ndef check(world, calls):\n    return None\n",
            label="bad-check",
            entry="check",
        )

    compiled_exit = _compile_entry(
        "import sys\ndef check(world, calls):\n    sys.exit(2)\n",
        label="exit-check",
        entry="check",
    )
    compiled_async_exit = _compile_entry(
        "import sys\nasync def check(world, calls):\n    sys.exit(2)\n",
        label="async-exit-check",
        entry="check",
    )
    compiled_deferred_import = _compile_entry(
        "def check(world, calls):\n    import fi.alk.harness.__main__\n    return None\n",
        label="deferred-import-check",
        entry="check",
        defer_execution=True,
    )
    compiled_setup_world_error = _compile_entry(
        "from fi.alk.harness.world.errors import WorldError\n"
        "def setup(world):\n"
        "    return WorldError.__name__\n",
        label="setup-world-error",
        entry="setup",
    )
    assert compiled_setup_world_error(None) == "WorldError"

    async def run_phases():
        with ThreadPoolExecutor(max_workers=1) as executor:
            exit_result = await _run_phase(
                compiled_exit, None, (), timeout=5.0, phase="check", executor=executor
            )
            async_exit_result = await _run_phase(
                compiled_async_exit,
                None,
                (),
                timeout=5.0,
                phase="check",
                executor=executor,
            )
            import_result = await _run_phase(
                compiled_deferred_import,
                None,
                (),
                timeout=5.0,
                phase="check",
                executor=executor,
            )
            return exit_result, async_exit_result, import_result

    exit_result, async_exit_result, import_result = asyncio.run(run_phases())
    assert exit_result.failure is not None
    assert exit_result.failure.code == "check_broken"
    assert "SystemExit" in exit_result.failure.message
    assert async_exit_result.failure is not None
    assert async_exit_result.failure.code == "check_broken"
    assert "SystemExit" in async_exit_result.failure.message
    assert import_result.failure is not None
    assert import_result.failure.code == "check_broken"
    assert "fi.alk.harness.__main__" in import_result.failure.message


def test_provision_inprocess_and_written_store_guard_exit_and_harness_imports() -> None:
    store = InProcessStore()
    store.start()
    store.data["orders"] = [{"order_id": "O1"}]

    exiting_check = compile_provision_check(
        SimpleNamespace(
            name="exit-check",
            check="import sys\ndef check(world, calls):\n    sys.exit(2)\n",
        )
    )
    import_check = compile_provision_check(
        SimpleNamespace(
            name="import-check",
            check="def check(world, calls):\n    import fi.alk.harness.__main__\n    return None\n",
        )
    )
    report = prove_checks_bite(
        store,
        {"exit-check": exiting_check, "import-check": import_check},
    )
    assert len(report.results) == 2

    with pytest.raises(StoreError, match="SystemExit"):
        store.apply("import sys\nsys.exit(2)\n")
    with pytest.raises(StoreError, match="not allowed"):
        store.apply("import fi.alk.harness.__main__\n")

    with pytest.raises(StoreError, match="SystemExit"):
        compile_written_store("import sys\nsys.exit(2)\n", "custom")
    with pytest.raises(StoreError, match="not allowed"):
        compile_written_store("import fi.alk.harness.__main__\n", "custom")


def test_validate_site_handler_source_survives_system_exit() -> None:
    exit_problems = world_tools_module._validate_site_handler_source(
        "exit_site",
        "raise SystemExit(2)\ndef handle(args, db):\n    return {}\n",
    )
    assert any("SystemExit: 2" in problem for problem in exit_problems), exit_problems

    interrupt_problems = world_tools_module._validate_site_handler_source(
        "interrupt_site",
        "raise KeyboardInterrupt('stop')\ndef handle(args, db):\n    return {}\n",
    )
    assert any(
        "KeyboardInterrupt: stop" in problem for problem in interrupt_problems
    ), interrupt_problems

    valid_problems = world_tools_module._validate_site_handler_source(
        "ok_site",
        "def handle(args, db):\n    return {'ok': True}\n",
    )
    assert valid_problems == []


def test_harness_dunder_main_is_safe_to_import_and_cli_module_still_runs() -> None:
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    imported = subprocess.run(
        [sys.executable, "-c", "import fi.alk.harness.__main__", "/work/job.json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert imported.returncode == 0, imported.stderr

    cli_help = subprocess.run(
        [sys.executable, "-m", "fi.alk.harness", "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert cli_help.returncode == 0, cli_help.stderr
    assert "stage" in cli_help.stdout.lower() or "usage:" in cli_help.stdout.lower()


def test_world_tools_in_process_handler_guards_exit_and_harness_imports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("psycopg")
    from fi.alk.harness.world_tools import WorldTools

    monkeypatch.delenv("ALK_HANDLER_ISOLATION", raising=False)
    tools = object.__new__(WorldTools)
    tools.attached = None
    exit_source = "import sys\ndef handle(args, db):\n    sys.exit(2)\n"
    import_source = "def handle(args, db):\n    import fi.alk.harness.__main__\n    return {}\n"
    tools.handlers = {
        "exit_tool": (exit_source, compile(exit_source, "<handler:exit_tool>", "exec")),
        "import_tool": (
            import_source,
            compile(import_source, "<handler:import_tool>", "exec"),
        ),
    }

    with pytest.raises(RuntimeError, match="SystemExit: 2"):
        tools._run(None, "exit_tool", {})
    with pytest.raises(ImportError, match="fi.alk.harness.__main__"):
        tools._run(None, "import_tool", {})
