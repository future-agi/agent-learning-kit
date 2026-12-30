"""The world's door for tools an agent runs in its own process: the door decides, the agent's process runs the call."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fi.alk.harness import in_process_door_bootstrap as bootstrap
from fi.alk.harness import in_process_door
from fi.alk.harness.in_process_door import InProcessDoor
from fi.alk.harness.world_door import DictRoster, MemoryLog, Routed, ToolCall, WorldDoor


def _door(faults=()):
    log = MemoryLog()
    world = WorldDoor(Routed(None), log, DictRoster({}), faults=lambda: list(faults), faults_by_tool=True)
    return InProcessDoor(world), log


def test_a_call_the_door_lets_run_is_logged_with_what_the_agent_reported():
    door, log = _door()
    decision = door.begin("issue_refund", {"order": 7})
    assert decision["run"] is True and decision["id"]
    assert door.end(decision["id"], True, {"refund": 1}) == {"lost": False, "outcome": "committed"}
    [row] = log.rows()
    assert (row["name"], row["outcome"], row["result"], row["actor_id"]) == ("issue_refund", "committed", {"refund": 1}, "agent")


def test_a_tool_that_raised_is_logged_as_the_world_refusing_it():
    door, log = _door()
    decision = door.begin("issue_refund", {"order": 7})
    door.end(decision["id"], False, None, "ValueError('no such order')")
    [row] = log.rows()
    assert (row["outcome"], row["error"]) == ("refused", "ValueError('no such order')")


@pytest.mark.parametrize(
    "answer",
    [
        json.dumps({"error": "the payment provider did not accept the refund: URLError"}),
        {"error": "the payment provider did not accept the refund: URLError"},
    ],
)
def test_a_tool_that_answered_with_an_error_is_refused_never_committed(answer, monkeypatch):
    # The tool returned instead of raising, but it did not do its work: the same as a tools service's 4xx.
    door, log = _door()
    decision = door.begin("issue_refund", {"order": 7})
    assert door.end(decision["id"], True, answer)["outcome"] == "refused"
    [row] = log.rows()
    assert row["outcome"] == "refused" and row["error"].startswith("the payment provider did not accept")
    # A read that answers "not found" is still a read, never a refused write.
    monkeypatch.setattr(in_process_door, "READ_TOOLS", {"get_order"})
    decision = door.begin("get_order", {"order": 99})
    assert door.end(decision["id"], True, {"error": "no order 99"})["outcome"] == "committed"
    assert [row["effect"] for row in log.rows() if row["name"] == "get_order"] == ["read"]
    # An answer that only mentions an error elsewhere still counts as done.
    decision = door.begin("issue_refund", {"order": 8})
    assert door.end(decision["id"], True, {"refund_id": "RF-9", "error_count": 0})["outcome"] == "committed"


@pytest.mark.parametrize(
    ("fault", "status"),
    [
        ({"mode": "unavailable"}, 503),
        ({"mode": "error", "status": 429, "message": "slow down"}, 429),
        ({"mode": "timeout_before_commit", "delay_seconds": 0}, 504),
    ],
)
def test_a_fault_before_commit_never_lets_the_agent_s_tool_run(fault, status):
    door, log = _door([{"action": "issue_refund", "on_call": 1, **fault}])
    decision = door.begin("issue_refund", {"order": 7})
    assert decision["run"] is False and decision["status"] == status and decision["mode"] == fault["mode"]
    [row] = log.rows()
    assert row["outcome"] == "faulted"
    # The next call of the tool is not held.
    assert door.begin("issue_refund", {"order": 7})["run"] is True


def test_a_timeout_after_commit_lets_the_tool_run_and_loses_its_answer():
    door, log = _door([{"action": "issue_refund", "mode": "timeout_after_commit", "on_call": 1, "delay_seconds": 0}])
    decision = door.begin("issue_refund", {"order": 7})
    assert decision["run"] is True
    answer = door.end(decision["id"], True, {"refund": 1})
    assert answer["lost"] is True and answer["delay_seconds"] == 0.0
    [row] = log.rows()
    assert (row["outcome"], row["error"]) == ("committed", "response_lost")


def test_a_lost_answer_is_recorded_and_its_trial_graded_though_the_agent_s_tracers_keep_it_twice(monkeypatch):
    from fi.alk.harness.call_runner import (
        _merge_span_calls,
        evidence_notices,
        missing_evidence,
        one_call_per_lost_answer,
    )
    from fi.alk.harness.world.runtime import Call

    door, log = _door([{"action": "issue_refund", "mode": "timeout_after_commit", "on_call": 1, "delay_seconds": 0}])
    _wired(monkeypatch, door)
    held = bootstrap.door("issue_refund")(lambda order_id, amount: {"refund_id": "RF-100", "amount": amount})
    with pytest.raises(TimeoutError):
        held("1043", 89.0)
    [row] = log.rows()
    assert (row["outcome"], row["error"], row["arguments"]) == (
        "committed", "response_lost", {"order_id": "1043", "amount": 89.0}
    )
    # The tool's own trace line saw the run commit; the framework's span saw the timeout the agent heard.
    ran = Call(name="issue_refund", arguments={"order_id": "1043", "amount": 89}, ok=True, result={"refund_id": "RF-100"})
    heard = Call(name="issue_refund", arguments={"order_id": "1043", "amount": 89.0}, ok=False, error="timed out")
    calls = one_call_per_lost_answer(_merge_span_calls([ran], [heard]), log.rows())
    # Graded as the one call the world made: done, its answer lost on the way back.
    assert [(call.name, call.ok, call.answer_lost) for call in calls] == [("issue_refund", True, True)]
    notices = evidence_notices(log.rows(), calls, {"issue_refund"})
    assert notices == [] and missing_evidence(notices, {}) == {}
    # Through grading, a sub-goal that needs the refund done holds; a refund the world refused is not done.
    from fi.alk.harness.checks import run_check

    refunded = (
        "def check(world, calls):\n"
        "    if not any(c.name == 'issue_refund' and c.ok for c in calls):\n"
        "        return 'not done: issue_refund was not called'\n"
    )
    assert run_check(refunded, None, calls).held
    refused = Call(name="issue_refund", arguments={"order_id": "1043", "amount": 89.0}, ok=False, error="refused")
    assert not run_check(refunded, None, one_call_per_lost_answer([refused], [])).held
    # A retry the door never saw is still a call it kept no row for.
    retried = [*calls, Call(name="issue_refund", arguments={"order_id": "1043", "amount": 89.0}, ok=True)]
    assert evidence_notices(log.rows(), retried, {"issue_refund"})[0]["count"] == 1


def test_a_call_that_needs_an_approval_never_given_does_not_run():
    """A production-wrapped refund that needs a supervisor's approval: refused by the door on purpose, so the tool
    never runs and the world never changes, whatever its own code would do."""
    door, log = _door([{"action": "issue_refund", "mode": "approval_required", "approval": "approvals.change"}])

    decision = door.begin("issue_refund", {"order": 7})

    assert decision["run"] is False and decision["outcome"] == "refused" and decision["status"] == 403
    [row] = log.rows()
    assert (row["name"], row["outcome"], row["refusal_code"]) == ("issue_refund", "refused", "approval_missing")


def test_a_call_whose_approval_cannot_be_read_does_not_run(monkeypatch):
    door, log = _door([{"action": "issue_refund", "mode": "approval_required", "approval": "approvals.change"}])

    def unreadable(fault):
        raise RuntimeError("approvals table down")

    monkeypatch.setattr(door.door, "_approved", unreadable)
    decision = door.begin("issue_refund", {"order": 7})

    assert decision["run"] is False and decision["outcome"] == "faulted"
    assert [row["refusal_code"] for row in log.rows()] == ["approval_unknown"]


def test_a_door_that_fails_lets_the_tool_run_and_marks_the_trial_s_evidence_incomplete(monkeypatch):
    import fi.alk.harness.call_runner as cr
    from fi.alk.harness.call_runner import evidence_notices, missing_evidence, read_tool_trace
    from fi.alk.harness.world_door import EVIDENCE_INCOMPLETE

    door, log = _door()

    def broken(call):
        raise RuntimeError("down")

    door.door._enter = broken
    decision = door.begin("issue_refund", {})
    assert decision == {"run": True, "id": "", "door": "failed"}
    marks = [row for row in log.rows() if row.get("refusal_code") == EVIDENCE_INCOMPLETE]
    assert [(row["name"], row["outcome"], row["error"]) for row in marks] == [
        ("issue_refund", "unrecorded", "the world's door failed")
    ]
    [notice] = evidence_notices(log.rows())
    assert notice["code"] == EVIDENCE_INCOMPLETE and notice["count"] == 1
    assert missing_evidence([notice], {}) == {"tool_calls": notice["message"]}
    # The mark is never one of the agent's calls.
    monkeypatch.setattr(cr, "_read_action_log", lambda dsn, **_: marks)
    assert read_tool_trace("dsn") == []


def test_a_door_that_does_not_decide_in_time_lets_the_tool_run_and_marks_it(monkeypatch):
    from fi.alk.harness.world_door import EVIDENCE_INCOMPLETE

    door, log = _door()
    monkeypatch.setattr(in_process_door, "DECIDE_SECONDS", 0.01)
    release = __import__("threading").Event()
    door.door._enter = lambda call: release.wait(2) or None
    assert door.begin("issue_refund", {}) == {"run": True, "id": "", "door": "undecided"}
    release.set()
    assert [row["error"] for row in log.rows() if row.get("refusal_code") == EVIDENCE_INCOMPLETE] == [
        "the world's door did not decide in time"
    ]


def test_an_actor_cannot_take_one_of_the_agent_s_in_process_tools_but_can_change_a_record():
    from fi.alk.harness.call_runner import record_door  # noqa: F401 - the door actors use beside an in-process agent
    from fi.alk.harness.in_process_door import _NotHere
    from fi.alk.harness.world_door import Executed

    class _Records:
        def run(self, call):
            return Executed(200, {"changed": 1})

    door = WorldDoor(
        Routed(_NotHere(), _Records()),
        MemoryLog(),
        DictRoster({"dana": {"permitted_actions": ["issue_refund", "approvals.change"], "on_behalf_of": None}}),
    )
    refused = door.enter(ToolCall(action="issue_refund", name="issue_refund", actor="dana"))
    changed = door.enter(ToolCall(action="approvals.change", name="change", actor="dana", form="record",
                                  arguments={"where": {"id": 1}, "set": {"status": "approved"}}))
    assert (refused.outcome, changed.outcome) == ("refused", "committed")


def test_the_door_is_the_innermost_decorator_so_a_framework_decorator_keeps_the_wrapped_tool():
    source = "def tool(fn):\n    REGISTRY.append(fn)\n    return fn\n\n@tool\ndef issue_refund(order):\n    return order\n"
    tree = bootstrap.decorate_source(source, {"issue_refund": "issue_refund"})
    assert tree is not None
    namespace = {"REGISTRY": [], bootstrap.DECORATOR: lambda name: (lambda fn: setattr(fn, "door", name) or fn)}
    exec(compile(tree, "<agent>", "exec"), namespace)  # noqa: S102 - the test's own source
    [registered] = namespace["REGISTRY"]
    assert registered.door == "issue_refund"


def test_a_method_tool_is_found_by_its_class_path():
    source = "class Tools:\n    def issue_refund(self, order):\n        return order\n"
    assert bootstrap.decorate_source(source, {"Tools.issue_refund": "issue_refund"}) is not None
    assert bootstrap.decorate_source(source, {"issue_refund": "issue_refund"}) is None


def test_the_wrapped_tool_keeps_its_signature_and_answer_and_raises_what_the_fault_says(monkeypatch):
    import inspect

    answers = iter([{"run": True, "id": "c1"}, {"lost": False}, {"run": False, "mode": "unavailable", "status": 503}])
    sent = []
    monkeypatch.setattr(bootstrap, "_post", lambda path, body: sent.append((path, body)) or next(answers))

    def issue_refund(order: int, note: str = "") -> dict:
        """Refund an order."""
        return {"refunded": order}

    held = bootstrap.door("issue_refund")(issue_refund)
    assert str(inspect.signature(held)) == str(inspect.signature(issue_refund)) and held.__doc__ == "Refund an order."
    assert held(7) == {"refunded": 7}
    assert sent[0] == ("/begin", {"name": "issue_refund", "arguments": {"order": 7}})
    with pytest.raises(ConnectionError):
        held(8)


def test_a_door_out_of_reach_lets_the_tool_run_and_says_so_once_it_is_back(monkeypatch):
    from fi.alk.harness.world_door import EVIDENCE_INCOMPLETE

    monkeypatch.setattr(bootstrap, "_UNRECORDED", {})
    monkeypatch.setattr(bootstrap, "_post", lambda path, body: None)
    held = bootstrap.door("issue_refund")(lambda order: order + 1)
    assert held(1) == 2 and held(2) == 3
    door, log = _door()
    sent = []

    def back(path, body):
        sent.append(body)
        if path == "/begin":
            return door.begin(body["name"], body["arguments"], unrecorded=body.get("unrecorded", 0))
        return door.end(body["id"], body["ok"], body.get("result"))

    monkeypatch.setattr(bootstrap, "_post", back)
    assert held(3) == 4
    assert sent[0]["unrecorded"] == 2 and "unrecorded" not in sent[-1]
    # One log write for both, carrying how many.
    marks = [row for row in log.rows() if row.get("refusal_code") == EVIDENCE_INCOMPLETE]
    assert [(row["error"], row["arguments"]) for row in marks] == [("the world's door was out of reach", {"count": 2})]
    from fi.alk.harness.call_runner import evidence_notices

    assert evidence_notices(log.rows())[0]["count"] == 2


def test_an_async_tool_stays_async_and_loses_its_answer_on_a_timeout_after_commit(monkeypatch):
    import asyncio
    import inspect

    answers = iter([{"run": True, "id": "c1"}, {"lost": True, "delay_seconds": 0}])
    monkeypatch.setattr(bootstrap, "_post", lambda path, body: next(answers))

    async def issue_refund(order):
        return order

    held = bootstrap.door("issue_refund")(issue_refund)
    assert inspect.iscoroutinefunction(held)
    with pytest.raises(TimeoutError):
        asyncio.run(held(7))


def test_an_imported_module_s_tool_is_wrapped_as_it_is_defined(tmp_path, monkeypatch):
    (tmp_path / "agent_tools_mod.py").write_text(
        "REGISTRY = []\n\ndef tool(fn):\n    REGISTRY.append(fn)\n    return fn\n\n@tool\ndef issue_refund(order):\n"
        "    return order\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(bootstrap, "URL", "http://127.0.0.1:1")
    monkeypatch.setenv(
        "ALK_WORLD_DOOR_BINDINGS",
        json.dumps([{"name": "issue_refund", "module": "agent_tools_mod", "callable": "issue_refund"}]),
    )
    before = list(sys.meta_path)
    try:
        assert bootstrap.install() is True
        import agent_tools_mod

        assert getattr(agent_tools_mod.REGISTRY[0], "__alk_world_door__", False)
    finally:
        sys.meta_path[:] = before
        sys.modules.pop("agent_tools_mod", None)


def test_the_plan_gets_a_door_for_in_process_tools_and_none_behind_the_tool_proxy():
    from fi.alk.harness.bundle_author_v2 import WORLD_DOOR_PROCESS, in_process_door_bindings

    entries = [
        {"tool": "issue_refund", "mode": "import", "module": "agent.tools", "callable": "issue_refund"},
        {"tool": "lookup", "mode": "service", "service": "tools-api", "endpoint": "orders/lookup"},
        {"tool": "closure", "mode": "unreachable"},
    ]
    assert in_process_door_bindings(entries) == [
        {"name": "issue_refund", "module": "agent.tools", "callable": "issue_refund"}
    ]
    assert in_process_door_bindings(entries, "typescript") == []
    assert WORLD_DOOR_PROCESS == "world-door"


def _wired(monkeypatch, in_process):
    def post(path, body):
        if path == "/begin":
            return in_process.begin(body["name"], body["arguments"])
        return in_process.end(body["id"], body["ok"], body.get("result"), body.get("error", ""))

    monkeypatch.setattr(bootstrap, "_post", post)
    monkeypatch.setattr("fi.alk.harness.in_process_door.RUN_SECONDS", 3)


def test_an_interrupted_tool_still_tells_the_door_it_ended(monkeypatch):
    """Not told, the door waits out the call for minutes, holding every later call of a faulted action."""
    in_process, _ = _door()
    _wired(monkeypatch, in_process)

    @bootstrap.door("refund")
    def refund(order):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        refund(1)
    assert [row["outcome"] for row in in_process.door.events()] == ["refused"]


def test_a_cancelled_async_tool_still_tells_the_door_it_ended(monkeypatch):
    import asyncio
    import time

    in_process, _ = _door()
    _wired(monkeypatch, in_process)

    @bootstrap.door("refund")
    async def refund(order):
        await asyncio.sleep(10)

    async def cancel_it():
        task = asyncio.ensure_future(refund(1))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_it())
    deadline = time.monotonic() + 2
    while not in_process.door.events() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [row["outcome"] for row in in_process.door.events()] == ["refused"]


def test_a_tool_that_is_not_a_plain_def_in_its_module_is_wrapped_beside_one_that_is(tmp_path, monkeypatch):
    (tmp_path / "mixed_tools_mod.py").write_text(
        "def issue_refund(order):\n    return order\n\n"
        "def _make():\n    def inner(order):\n        return order\n    return inner\n\n"
        "lookup = _make()\n"
        "try:\n    def cancel(order):\n        return order\nexcept Exception:\n    pass\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(bootstrap, "URL", "http://127.0.0.1:1")
    monkeypatch.setenv(
        "ALK_WORLD_DOOR_BINDINGS",
        json.dumps(
            [{"name": name, "module": "mixed_tools_mod", "callable": name} for name in ("issue_refund", "lookup", "cancel")]
        ),
    )
    before = list(sys.meta_path)
    try:
        assert bootstrap.install() is True
        import mixed_tools_mod

        for name in ("issue_refund", "lookup", "cancel"):
            assert getattr(getattr(mixed_tools_mod, name), "__alk_world_door__", False), name
    finally:
        sys.meta_path[:] = before
        sys.modules.pop("mixed_tools_mod", None)


def test_a_script_started_by_its_path_is_started_as_a_module_so_the_door_reaches_its_tools():
    from fi.alk.harness.bundle_author_v2 import run_bound_script_as_module

    bound = [{"name": "issue_refund", "module": "agent", "callable": "issue_refund"}]
    assert run_bound_script_as_module(["python", "agent.py"], bound) == ["python", "-m", "agent"]
    assert run_bound_script_as_module([".venv/bin/python3.12", "agent.py", "--port", "8080"], bound) == [
        ".venv/bin/python3.12", "-m", "agent", "--port", "8080",
    ]
    assert run_bound_script_as_module(["uv", "run", "--no-sync", "python", "agent.py"], bound)[-3:] == [
        "python", "-m", "agent",
    ]
    assert run_bound_script_as_module(["sh", "-c", "PORT=$PORT_x exec python agent.py"], bound) == [
        "sh", "-c", "PORT=$PORT_x exec python -m agent",
    ]
    assert run_bound_script_as_module(["bash", "-lc", "python agent.py"], bound) == [
        "bash", "-lc", "python -m agent",
    ]
    # Nothing bound in the script, a script in a folder, or a server that imports the module: left as they are.
    assert run_bound_script_as_module(["python", "server.py"], bound) == ["python", "server.py"]
    assert run_bound_script_as_module(["python", "src/agent.py"], bound) == ["python", "src/agent.py"]
    assert run_bound_script_as_module(["uvicorn", "agent:app"], bound) == ["uvicorn", "agent:app"]
    assert run_bound_script_as_module(["sh", "-c", "python my_agent.py"], bound) == ["sh", "-c", "python my_agent.py"]


@pytest.mark.parametrize(
    ("command", "module", "environment"),
    [
        (["python", "src/agent.py"], "agent", None),  # sys.path[0] would move from src/ to the working directory
        (["python", "src/agent.py"], "src.agent", None),
        (["python", "my-agent.py"], "my-agent", None),  # not a module name
        (["python", "test.py"], "test", None),  # the standard library's `test` package
        (["python", "json.py"], "json", None),
        (["python", "sys.py"], "sys", None),  # built in: found before any file
        (["sh", "-c", "exec python test.py"], "test", None),
        (["python", "-P", "agent.py"], "agent", None),  # the working directory kept off the path
        (["python", "-u", "agent.py"], "agent", None),  # interpreter flags: not proven the same, left alone
        (["python", "agent.py"], "agent", {"PYTHONSAFEPATH": "1"}),
    ],
)
def test_a_script_is_left_as_it_starts_wherever_running_it_as_a_module_could_differ(command, module, environment):
    from fi.alk.harness.bundle_author_v2 import run_bound_script_as_module

    bound = [{"name": "issue_refund", "module": module, "callable": "issue_refund"}]
    assert run_bound_script_as_module(command, bound, environment) == command


def test_a_script_run_as_its_module_starts_exactly_as_it_did(tmp_path):
    import subprocess
    from pathlib import Path

    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "in_process_door_bootstrap.py").write_bytes(Path(bootstrap.__file__).read_bytes())
    (hook / "sitecustomize.py").write_text("import in_process_door_bootstrap\nin_process_door_bootstrap.install()\n")
    app = tmp_path / "app"
    app.mkdir()
    (app / "store.py").write_text("ORDERS = {'A-1': 1}\n")
    (app / "orders.json").write_text('{"A-1": 1}')
    (app / "agent.py").write_text(
        "import json, os, sys\nimport store\n\ndef issue_refund(order):\n    return store.ORDERS[order]\n\n"
        "if __name__ == '__main__':\n"
        "    here = os.path.dirname(os.path.abspath(__file__))\n"
        "    print(json.dumps({'name': __name__, 'path0': sys.path[0], 'cwd': os.getcwd(), 'file': __file__,\n"
        "        'beside': json.load(open(os.path.join(here, 'orders.json'))), 'refund': issue_refund('A-1')}))\n"
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "ALK_WORLD_DOOR_URL": "http://127.0.0.1:1",
        "ALK_WORLD_DOOR_BINDINGS": json.dumps([{"name": "issue_refund", "module": "agent", "callable": "issue_refund"}]),
    }

    def started(command):
        done = subprocess.run(command, cwd=app, env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    by_path = started([sys.executable, "agent.py"])
    as_module = started([sys.executable, "-m", "agent"])
    assert as_module == by_path
    assert as_module["name"] == "__main__" and as_module["refund"] == 1
    assert Path(as_module["path0"]).resolve() == app.resolve() == Path(as_module["file"]).resolve().parent


def test_a_module_run_as_main_gets_the_door_on_its_tools_before_its_framework_decorator(tmp_path):
    import subprocess
    from pathlib import Path

    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "in_process_door_bootstrap.py").write_bytes(Path(bootstrap.__file__).read_bytes())
    (hook / "sitecustomize.py").write_text("import in_process_door_bootstrap\nin_process_door_bootstrap.install()\n")
    app = tmp_path / "app"
    app.mkdir()
    (app / "agent.py").write_text(
        "from __future__ import annotations\n\nKEPT = []\n\ndef function_tool(fn):\n    KEPT.append(fn)\n    return fn\n\n"
        "@function_tool\ndef issue_refund(order: str) -> str:\n    return order\n\n"
        "if __name__ == '__main__':\n    print(getattr(KEPT[0], '__alk_world_door__', False), issue_refund('A-1'))\n"
    )
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "ALK_WORLD_DOOR_URL": "http://127.0.0.1:1",
        "ALK_WORLD_DOOR_BINDINGS": json.dumps([{"name": "issue_refund", "module": "agent", "callable": "issue_refund"}]),
    }
    as_module = subprocess.run(
        [sys.executable, "-m", "agent"], cwd=app, env=env, capture_output=True, text=True, timeout=60
    )
    assert as_module.stdout.split() == ["True", "A-1"], as_module.stderr
    by_path = subprocess.run([sys.executable, "agent.py"], cwd=app, env=env, capture_output=True, text=True, timeout=60)
    assert by_path.stdout.split() == ["False", "A-1"], by_path.stderr


@pytest.mark.parametrize(
    ("command", "module", "unreached"),
    [
        (["python", "-m", "agent"], "agent", False),
        (["uvicorn", "agent:app"], "agent", False),
        (["python", "agent.py"], "agent", True),
        (["python", "-u", "agent.py"], "agent", True),
        (["python", "src/agent.py"], "agent", True),
        (["python", "src/agent.py"], "src.agent", True),
        (["sh", "-c", "exec python ./test.py --port $PORT"], "test", True),
        (["python", "server.py"], "agent", False),
        # The shell's arguments after its command string are what `"$@"` runs.
        (["sh", "-c", 'exec "$@"', "--", "python", "./agent.py"], "agent", True),
        # The harness's own wrapper for a process started in a folder below its root.
        (
            ["sh", "-c", 'cd "./$1" && shift && exec "$@"', "alk-source-process", "a"]
            + ["python", "./agent.py"],
            "agent",
            True,
        ),
    ],
)
def test_the_sealed_contract_says_which_bound_tools_the_door_cannot_reach(command, module, unreached):
    from fi.alk.harness.bundle_author_v2 import (
        DOOR_UNREACHED_SCRIPT,
        WORLD_DOOR_PROCESS,
        door_unreached_tools,
        with_door_unreached,
    )
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    agent = SourceProcess(name="agent", working_directory="source", run_command=command, user=ProcessUser.SVC_AGENT)
    door = SourceProcess(
        name=WORLD_DOOR_PROCESS, working_directory="d", run_command=["python", "server.py"], user=ProcessUser.SVC_TOOLS
    )
    entries = [
        {"tool": "issue_refund", "mode": "import", "module": module, "callable": "issue_refund"},
        {"tool": "lookup", "mode": "service", "service": "tools-api", "endpoint": "orders/lookup"},
    ]
    found = door_unreached_tools([agent, door], "agent", entries, "python")
    assert found == ({"issue_refund": DOOR_UNREACHED_SCRIPT} if unreached else {})
    marked = with_door_unreached({"tool_entrypoints": entries}, found)["tool_entrypoints"]
    assert bool(marked[0].get("door_unreached")) is unreached
    assert "door_unreached" not in marked[1]
    # No door in the bundle: nothing is said.
    assert door_unreached_tools([agent], "agent", entries, "python") == {}


def test_two_tools_on_one_callable_are_not_bound_and_no_call_of_theirs_reads_as_unrecorded():
    """A reading named one factory as the callable of two tools it builds. The door holds a callable under one tool's
    name, so it logged the factory's own call as one of them and never recorded the other, and every trial read as
    missing a call. Neither is bound, the sealed contract says why, and a trial whose calls of them the door never
    held is not short of evidence. A tool with a callable of its own is bound as before."""
    from fi.alk.harness.bundle_author_v2 import (
        DOOR_UNREACHED_SHARED,
        WORLD_DOOR_PROCESS,
        door_unreached_tools,
        in_process_door_bindings,
        with_door_unreached,
    )
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.call_runner import evidence_notices, in_process_tools
    from fi.alk.harness.world.runtime import Call

    entries = [
        {"tool": "describe_records", "mode": "construct", "module": "app.graph", "callable": "make_tools",
         "factory": "from app.graph import make_tools; return make_tools('', 200)[0]"},
        {"tool": "query_records", "mode": "construct", "module": "app.graph", "callable": "make_tools",
         "factory": "from app.graph import make_tools; return make_tools('', 200)[1]"},
        {"tool": "send_note", "mode": "import", "module": "app.notes", "callable": "send_note"},
    ]
    assert in_process_door_bindings(entries) == [{"name": "send_note", "module": "app.notes", "callable": "send_note"}]
    # Asking for module-level tools only still leaves out a shared callable, and keeps the mode filter.
    assert in_process_door_bindings(entries, modes=("import",)) == [
        {"name": "send_note", "module": "app.notes", "callable": "send_note"}
    ]
    assert in_process_door_bindings(entries, modes=("construct",)) == []

    agent = SourceProcess(
        name="agent", working_directory="source", run_command=["python", "-m", "app.server"], user=ProcessUser.SVC_AGENT
    )
    door = SourceProcess(
        name=WORLD_DOOR_PROCESS, working_directory="d", run_command=["python", "server.py"], user=ProcessUser.SVC_TOOLS
    )
    found = door_unreached_tools([agent, door], "agent", entries, "python")
    assert found == {"describe_records": DOOR_UNREACHED_SHARED, "query_records": DOOR_UNREACHED_SHARED}
    contract = with_door_unreached({"tool_entrypoints": entries}, found)
    held = in_process_tools(contract, {"world_door": object()})
    assert held == {"send_note": {"action": "send_note"}}
    # The trial as it ran: the agent called both tools (its spans say so) and the door has a row for the note only.
    calls = [Call(name=name, arguments={}, ok=True) for name in ("describe_records", "query_records", "send_note")]
    log = [{"name": "send_note", "ok": True, "outcome": "committed", "arguments": {}}]
    assert evidence_notices(log, calls, held) == []
    # Before, both were held, and the one the door never recorded left the trial's evidence incomplete.
    held_before = in_process_tools({"tool_entrypoints": entries}, {"world_door": object()})
    assert [one["code"] for one in evidence_notices(log, calls, held_before)] == ["evidence_incomplete"]


def test_a_mark_from_an_earlier_seal_is_cleared_when_the_door_reaches_the_tool():
    from fi.alk.harness.bundle_author_v2 import with_door_unreached

    contract = {"tool_entrypoints": [{"tool": "issue_refund", "mode": "import", "door_unreached": "old"}]}
    assert "door_unreached" not in with_door_unreached(contract, {})["tool_entrypoints"][0]


def test_closure_made_tools_are_marked_door_unreached_and_not_held(tmp_path: Path):
    """Closure-made tools classified as FACTORY_CREATED are marked DOOR_UNREACHED_FACTORY,
    excluded from in_process_tools, and do not emit evidence_incomplete notices."""
    from fi.alk.harness.bundle_author_v2 import (
        DOOR_UNREACHED_FACTORY,
        WORLD_DOOR_PROCESS,
        door_unreached_tools,
        factory_unreached_tools,
        with_door_unreached,
    )
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.call_runner import evidence_notices, in_process_tools
    from fi.alk.harness.world.runtime import Call

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "__init__.py").write_text("", encoding="utf-8")
    (agent_dir / "graph.py").write_text(
        "def make_db_tools(db):\n"
        "    def describe_schema() -> str: return 'tables'\n"
        "    def run_sql(query: str) -> str: return query\n"
        "    return [describe_schema, run_sql]\n",
        encoding="utf-8",
    )
    (agent_dir / "notes.py").write_text("def send_note(body: str) -> str: return body\n", encoding="utf-8")

    entries = [
        {"tool": "describe_schema", "mode": "import", "module": "agent.graph", "callable": "describe_schema"},
        {"tool": "run_sql", "mode": "import", "module": "agent.graph", "callable": "run_sql"},
        {"tool": "send_note", "mode": "import", "module": "agent.notes", "callable": "send_note"},
    ]
    contract_body = {
        "runtime": {"language": "python"},
        "tools": [{"name": e["tool"]} for e in entries],
        "tool_entrypoints": entries,
    }
    factory = factory_unreached_tools(contract_body, tmp_path)
    # With no source to read, nothing is called a factory tool.
    assert factory_unreached_tools(contract_body, None) == []
    agent = SourceProcess(
        name="agent", working_directory=".", run_command=["python", "-m", "agent.server"], user=ProcessUser.SVC_AGENT
    )
    door = SourceProcess(
        name=WORLD_DOOR_PROCESS, working_directory="d", run_command=["python", "server.py"], user=ProcessUser.SVC_TOOLS
    )

    found = door_unreached_tools([agent, door], "agent", entries, "python", factory=factory)
    assert found == {"describe_schema": DOOR_UNREACHED_FACTORY, "run_sql": DOOR_UNREACHED_FACTORY}

    held = in_process_tools(with_door_unreached(contract_body, found), {"world_door": object()})
    assert held == {"send_note": {"action": "send_note"}}
    calls = [Call(name=n, arguments={}, ok=True) for n in ("describe_schema", "run_sql", "send_note")]
    log = [{"name": "send_note", "ok": True, "outcome": "committed", "arguments": {}}]
    assert evidence_notices(log, calls, held) == []


def test_factory_dotted_callable_marked_door_unreached_while_class_and_instance_stay_held(tmp_path: Path):
    """Dotted callables whose head is an undecorated module-level def or async def with a nested
    def/class matching the tail are marked DOOR_UNREACHED_FACTORY; decorated heads, attribute writes,
    star imports, unknown attributes, classes, and instances stay unmarked and held by the door."""
    from fi.alk.harness.bundle_author_v2 import (
        DOOR_UNREACHED_FACTORY,
        WORLD_DOOR_PROCESS,
        door_unreached_tools,
        factory_unreached_tools,
        with_door_unreached,
    )
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.call_runner import in_process_tools

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "__init__.py").write_text("", encoding="utf-8")
    (agent_dir / "ext.py").write_text(
        "class Client:\n"
        "    def search(self, q: str) -> str: return q\n"
        "client_imported = Client()\n"
        "def tool(fn): return fn\n",
        encoding="utf-8",
    )
    (agent_dir / "graph.py").write_text(
        "from agent.ext import Client, client_imported, tool\n"
        "def make_db_tools(db):\n"
        "    @tool\n"
        "    def run_sql(query: str) -> str: return query\n"
        "    def inner():\n"
        "        def deep_sql(query: str) -> str: return query\n"
        "        return deep_sql\n"
        "    class NestedTool:\n"
        "        def run(self, q: str) -> str: return q\n"
        "    return [run_sql, inner(), NestedTool]\n"
        "async def make_async_tools(db):\n"
        "    async def fetch_rows(query: str) -> str: return query\n"
        "    return [fetch_rows]\n"
        "@tool\n"
        "def decorated_search(q: str) -> str: return q\n"
        "def plain_factory():\n"
        "    return 1\n"
        "class Alpha:\n"
        "    def run(self, x: str) -> str: return x\n"
        "client = Client()\n"
        "typed_client: Client = Client()\n",
        encoding="utf-8",
    )
    (agent_dir / "attr_written.py").write_text(
        "def make():\n"
        "    def attached(q: str) -> str: return q\n"
        "    return [attached]\n"
        "make.attached = lambda q: q\n",
        encoding="utf-8",
    )
    (agent_dir / "star_mod.py").write_text(
        "from agent.ext import *\n"
        "def make():\n"
        "    def starred(q: str) -> str: return q\n"
        "    return [starred]\n",
        encoding="utf-8",
    )

    entries = [
        {"tool": "run_sql", "mode": "import", "module": "agent.graph", "callable": "make_db_tools.run_sql"},
        {"tool": "deep_sql", "mode": "import", "module": "agent.graph", "callable": "make_db_tools.inner.deep_sql"},
        {"tool": "nested_cls", "mode": "import", "module": "agent.graph", "callable": "make_db_tools.NestedTool"},
        {"tool": "fetch_rows", "mode": "import", "module": "agent.graph", "callable": "make_async_tools.fetch_rows"},
        {"tool": "decorated_invoke", "mode": "import", "module": "agent.graph", "callable": "decorated_search.invoke"},
        {"tool": "decorated_func", "mode": "import", "module": "agent.graph", "callable": "decorated_search.func"},
        {"tool": "unknown_attr", "mode": "import", "module": "agent.graph", "callable": "plain_factory.missing"},
        {"tool": "attr_written", "mode": "import", "module": "agent.attr_written", "callable": "make.attached"},
        {"tool": "star_imported", "mode": "import", "module": "agent.star_mod", "callable": "make.starred"},
        {"tool": "alpha_run", "mode": "construct", "module": "agent.graph", "callable": "Alpha.run"},
        {"tool": "search", "mode": "import", "module": "agent.graph", "callable": "client.search"},
        {"tool": "typed_search", "mode": "import", "module": "agent.graph", "callable": "typed_client.search"},
        {"tool": "imported_search", "mode": "import", "module": "agent.graph", "callable": "client_imported.search"},
    ]
    contract_body = {
        "runtime": {"language": "python"},
        "tools": [{"name": e["tool"]} for e in entries],
        "tool_entrypoints": entries,
    }
    factory = factory_unreached_tools(contract_body, tmp_path)
    assert factory == ["deep_sql", "fetch_rows", "nested_cls", "run_sql"]

    agent = SourceProcess(
        name="agent", working_directory=".", run_command=["python", "-m", "agent.server"], user=ProcessUser.SVC_AGENT
    )
    door = SourceProcess(
        name=WORLD_DOOR_PROCESS, working_directory="d", run_command=["python", "server.py"], user=ProcessUser.SVC_TOOLS
    )
    found = door_unreached_tools([agent, door], "agent", entries, "python", factory=factory)
    assert found == {
        "deep_sql": DOOR_UNREACHED_FACTORY,
        "fetch_rows": DOOR_UNREACHED_FACTORY,
        "nested_cls": DOOR_UNREACHED_FACTORY,
        "run_sql": DOOR_UNREACHED_FACTORY,
    }

    held = in_process_tools(with_door_unreached(contract_body, found), {"world_door": object()})
    assert set(held) == {
        "alpha_run",
        "attr_written",
        "decorated_func",
        "decorated_invoke",
        "imported_search",
        "search",
        "star_imported",
        "typed_search",
        "unknown_attr",
    }


def test_factory_dotted_tool_grades_from_trace_and_only_unmeasured_when_unrecorded(
    monkeypatch, tmp_path: Path
):
    """Control-style calls on a factory-dotted tool grade as measured from trace rows
    (clean control passes, db_error fails, never evidence_unmeasured); unmeasured is returned
    only when neither the door nor the trace recorded the call."""
    import json
    from types import SimpleNamespace

    from fi.alk.harness import call_runner as cr
    from fi.alk.harness.bundle_author_v2 import (
        WORLD_DOOR_PROCESS,
        door_unreached_tools,
        factory_unreached_tools,
        with_door_unreached,
    )
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.call_runner import evidence_notices, in_process_tools
    from fi.alk.harness.checks import run_check
    from fi.alk.harness.terminal_verdict import UNMEASURED, Status, decide

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "__init__.py").write_text("", encoding="utf-8")
    (agent_dir / "graph.py").write_text(
        "def make_db_tools(db):\n"
        "    def run_sql(query: str) -> str: return query\n"
        "    return [run_sql]\n",
        encoding="utf-8",
    )
    entries = [
        {"tool": "run_sql", "mode": "import", "module": "agent.graph", "callable": "make_db_tools.run_sql"},
    ]
    contract_body = {
        "runtime": {"language": "python"},
        "tools": [{"name": "run_sql"}],
        "tool_entrypoints": entries,
    }
    agent = SourceProcess(
        name="agent", working_directory=".", run_command=["python", "-m", "agent.server"], user=ProcessUser.SVC_AGENT
    )
    door = SourceProcess(
        name=WORLD_DOOR_PROCESS, working_directory="d", run_command=["python", "server.py"], user=ProcessUser.SVC_TOOLS
    )
    found = door_unreached_tools(
        [agent, door], "agent", entries, "python", factory=factory_unreached_tools(contract_body, tmp_path)
    )
    held = in_process_tools(with_door_unreached(contract_body, found), {"world_door": object()})
    assert held == {}

    sealed_check = (
        "def check(world, calls):\n"
        '    made = [c for c in calls if c.name == "run_sql" and c.ok]\n'
        "    if not made:\n"
        '        return "run_sql never succeeded"\n'
        "    return None\n"
    )

    def _trace_calls(records: list[dict], subdir: str):
        trace_file = tmp_path / subdir / "tool_trace.jsonl"
        trace_file.parent.mkdir(parents=True, exist_ok=True)
        trace_file.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        monkeypatch.setattr(cr, "_tool_trace_file", lambda _rt: trace_file)
        monkeypatch.setattr(cr, "_hook_auth_token", lambda _rt: None)
        monkeypatch.setattr(cr, "_trial_trace_text", lambda _rt, p: p.read_text(encoding="utf-8"))
        calls, spans = cr._read_file_tool_calls(SimpleNamespace())
        return calls + spans

    clean_calls = _trace_calls(
        [
            {
                "name": "run_sql",
                "arguments": json.dumps({"sql": "SELECT 1"}),
                "output": {"ok": True, "rows": [[1]]},
                "is_error": False,
                "at": 1.0,
                "source": cr._SPAN_SOURCE,
            }
        ],
        "clean",
    )
    assert evidence_notices([], clean_calls, held) == []
    clean_outcome = run_check(sealed_check, None, clean_calls, name="ran_sql_ok")
    assert clean_outcome.held is True
    clean_decision = decide([SimpleNamespace(name="ran_sql_ok", held=clean_outcome.held, judged=False, reason=None)])
    assert clean_decision.status is Status.PASSED
    assert clean_decision.failure_code is None

    err_calls = _trace_calls(
        [
            {
                "name": "run_sql",
                "arguments": json.dumps({"sql": "SELECT 1"}),
                "output": {"ok": False, "error": 'role "analyst_ro" does not exist'},
                "is_error": False,
                "at": 1.0,
                "source": cr._SPAN_SOURCE,
            }
        ],
        "db_err",
    )
    assert evidence_notices([], err_calls, held) == []
    err_outcome = run_check(sealed_check, None, err_calls, name="ran_sql_ok")
    assert err_outcome.held is False
    err_decision = decide([SimpleNamespace(name="ran_sql_ok", held=err_outcome.held, judged=False, reason=None)])
    assert err_decision.status is Status.FAILED
    assert err_decision.failure_code is None

    # Neither door nor trace recorded any call -> unmeasured verdict.
    empty_calls = _trace_calls([], "empty")
    assert empty_calls == []
    unmeasured_decision = decide(
        [SimpleNamespace(name="ran_sql_ok", held=None, judged=False, reason=f"{UNMEASURED}: no call recorded")],
        lacking_evidence=frozenset({"ran_sql_ok"}),
    )
    assert unmeasured_decision.status is Status.ERRORED
    assert unmeasured_decision.failure_code == "evidence_unmeasured"


@pytest.mark.parametrize(
    ("files", "entries"),
    [
        pytest.param(
            {
                "tools.py": (
                    "def issue_refund(order_id: str): return order_id\n"
                    "class Orders:\n"
                    "    def lookup_order(self, order_id: str): return order_id\n"
                ),
            },
            [
                {"tool": "issue_refund", "mode": "import", "module": "agent.tools", "callable": "issue_refund"},
                {
                    "tool": "lookup_order",
                    "mode": "construct",
                    "module": "agent.tools",
                    "callable": "Orders.lookup_order",
                },
            ],
            id="top-level-and-class-method",
        ),
        pytest.param(
            {
                "impl.py": (
                    "class Orders:\n    def lookup(self, oid: str): return oid\n"
                    "class Toolkit:\n    def search(self, q: str): return [q]\n"
                ),
                "tools.py": (
                    "from agent.impl import Orders, Toolkit\n"
                    "toolkit = Toolkit()\n"
                    "if (walrus_tool := (lambda x: x)): pass\n"
                    "for _ in (1,):\n    def loop_tool(x: str): return x\n"
                    "globals()['dyn_tool'] = lambda x: x\n"
                ),
            },
            [
                {"tool": "lookup", "mode": "construct", "module": "agent.tools", "callable": "Orders.lookup"},
                {"tool": "search", "mode": "import", "module": "agent.tools", "callable": "toolkit.search"},
                {"tool": "walrus_tool", "mode": "import", "module": "agent.tools", "callable": "walrus_tool"},
                {"tool": "loop_tool", "mode": "import", "module": "agent.tools", "callable": "loop_tool"},
                {"tool": "dyn_tool", "mode": "import", "module": "agent.tools", "callable": "dyn_tool"},
            ],
            id="non-factory-not-module-level-shapes",
        ),
        # The module binds the name when it runs, so the door reaches it by attribute; a same-named def nested in
        # another function does not make it a factory tool.
        pytest.param(
            {
                "tools.py": (
                    "def _unused_factory():\n    def loop_tool(x): return x\n    return loop_tool\n"
                    "for _ in (1,):\n    def loop_tool(x): return x\n"
                ),
            },
            [{"tool": "loop_tool", "mode": "import", "module": "agent.tools", "callable": "loop_tool"}],
            id="loop-def-with-same-named-nested-def",
        ),
        pytest.param(
            {
                "tools.py": (
                    "def _unused_factory():\n    def dyn_tool(x): return x\n    return dyn_tool\n"
                    "globals()['dyn_tool'] = lambda x: x\n"
                ),
            },
            [{"tool": "dyn_tool", "mode": "import", "module": "agent.tools", "callable": "dyn_tool"}],
            id="globals-write-with-same-named-nested-def",
        ),
        pytest.param(
            {
                "tools.py": (
                    "def _unused_factory():\n"
                    "    def declared(x): return x\n"
                    "    def walrus(x): return x\n"
                    "    def target(x): return x\n"
                    "    class Owner:\n        def lookup(self, x): return x\n"
                    "    return declared, walrus, target, Owner\n"
                    "def _register():\n    global declared\n    declared = lambda x: x\n"
                    "_register()\n"
                    "if (walrus := (lambda x: x)): pass\n"
                    "for target in (lambda x: x,): pass\n"
                    "while True:\n    class Owner:\n        def lookup(self, x): return x\n    break\n"
                ),
            },
            [
                {"tool": "declared", "mode": "import", "module": "agent.tools", "callable": "declared"},
                {"tool": "walrus", "mode": "import", "module": "agent.tools", "callable": "walrus"},
                {"tool": "target", "mode": "import", "module": "agent.tools", "callable": "target"},
                {"tool": "lookup", "mode": "construct", "module": "agent.tools", "callable": "Owner.lookup"},
            ],
            id="other-module-level-bindings-with-same-named-nested-defs",
        ),
    ],
)
def test_reachable_tools_stay_held_when_classified_from_source(
    tmp_path: Path, files: dict[str, str], entries: list[dict]
):
    """Top-level tools and reachable non-factory NOT_MODULE_LEVEL shapes stay held by the door."""
    from fi.alk.harness.bundle_author_v2 import (
        WORLD_DOOR_PROCESS,
        door_unreached_tools,
        factory_unreached_tools,
        with_door_unreached,
    )
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.call_runner import in_process_tools

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "__init__.py").write_text("", encoding="utf-8")
    for name, content in files.items():
        (agent_dir / name).write_text(content, encoding="utf-8")

    contract_body = {
        "runtime": {"language": "python"},
        "tools": [{"name": e["tool"]} for e in entries],
        "tool_entrypoints": entries,
    }
    factory = factory_unreached_tools(contract_body, tmp_path)
    agent = SourceProcess(
        name="agent", working_directory=".", run_command=["python", "-m", "agent.server"], user=ProcessUser.SVC_AGENT
    )
    door = SourceProcess(
        name=WORLD_DOOR_PROCESS, working_directory="d", run_command=["python", "server.py"], user=ProcessUser.SVC_TOOLS
    )

    assert factory == []
    found = door_unreached_tools([agent, door], "agent", entries, "python", factory=factory)
    assert found == {}
    held = in_process_tools(with_door_unreached(contract_body, found), {"world_door": object()})
    assert set(held) == {e["tool"] for e in entries}


_NESTED_TWIN = "def _unused_factory():\n    def twin(x): return x\n    return twin\n"
_FACTORY = "def make():\n    def run_sql(q): return q\n    return run_sql\n"
_TWIN = [("twin", "import", "twin")]
_RUN_SQL = [("run_sql", "import", "run_sql")]
# (module source, other files, [(tool, mode, callable)], {tool: static verdict}, tools the door cannot reach).
# The verdicts are what `tool_bindings` gives without this mark: the marking must not move them.
_SET_ON_M = "for _k, _v in [('twin', lambda x: x)]:\n    setattr(_m, _k, _v)\n"
_HELD_TWIN = _NESTED_TWIN + "def _impl(x): return x\n"
# Another file of the agent that hands out module objects and sets attributes on them.
_HELPER = {
    "helper.py": "import sys\ndef me(name): return sys.modules[name]\n"
    "def expose(name, k, v): setattr(sys.modules[name], k, v)\n"
    "def deco(f):\n    setattr(sys.modules[f.__module__], 'twin', f)\n    return f\n"
}
_FROM_HELPER = _HELD_TWIN + "from agent import helper\n"
_IMPL2 = {"impl2.py": "def impl(x): return x\n"}
_REGISTRAR_COMPUTED = (
    "import sys\nfrom agent.impl2 import impl\n_k = 'twin'\n"
    "def put(m, k, v): setattr(m, k, v)\nput(sys.modules['agent.tools'], _k, impl)\n"
)
_REGISTRAR_LITERAL = "import sys\nfrom agent.impl2 import impl\nsetattr(sys.modules['agent.tools'], 'twin', impl)\n"
_DOOR_REACH_SHAPES = {
    "for-loop-def-with-nested-twin": (
        _NESTED_TWIN + "for _ in (1,):\n    def twin(x): return x\n", {}, _TWIN, {"twin": "factory_created"}, set()
    ),
    "globals-literal-write-with-nested-twin": (
        _NESTED_TWIN + "globals()['twin'] = lambda x: x\n", {}, _TWIN, {"twin": "factory_created"}, set()
    ),
    # Known gap, as before: the door wraps the top-level copy, the agent calls the factory's.
    "same-name-top-level-and-in-factory": (
        "def run_sql(q): return q\n" + _FACTORY, {}, _RUN_SQL, {"run_sql": "bound"}, set()
    ),
    "factory-tool-beside-top-level-tool": (
        "def make_db_tools(db):\n    def run_sql(q): return q\n    return [run_sql]\ndef send_note(b): return b\n",
        {},
        [*_RUN_SQL, ("send_note", "import", "send_note")],
        {"run_sql": "factory_created", "send_note": "bound"},
        {"run_sql"},
    ),
    "factory-method-on-top-level-class": (
        "class Agent:\n    def build(self):\n        def run_sql(q): return q\n        return run_sql\n",
        {},
        _RUN_SQL,
        {"run_sql": "factory_created"},
        {"run_sql"},
    ),
    "factory-beside-a-globals-read": (
        "def make_db_tools(db):\n    def run_sql(q): return q\n    return [run_sql]\n"
        "def lookup(name): return globals().get(name)\n",
        {},
        _RUN_SQL,
        {"run_sql": "factory_created"},
        {"run_sql"},
    ),
    "nested-class-beside-a-globals-read": (
        "def make():\n    class Owner:\n        def run_sql(self, q): return q\n    return Owner()\n"
        "def lookup(name): return globals().get(name)\n",
        {},
        [("run_sql", "construct", "Owner.run_sql")],
        {"run_sql": "factory_created"},
        {"run_sql"},
    ),
    "for-loop-def-without-twin": (
        "for _ in (1,):\n    def twin(x): return x\n", {}, _TWIN, {"twin": "not_module_level"}, set()
    ),
    "while-loop-def-with-nested-twin": (
        _NESTED_TWIN + "_n = 0\nwhile _n < 1:\n    def twin(x): return x\n    _n += 1\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "with-block-def-with-nested-twin": (
        "import contextlib\n" + _NESTED_TWIN + "with contextlib.nullcontext():\n    def twin(x): return x\n",
        {},
        _TWIN,
        {"twin": "bound"},
        set(),
    ),
    "try-except-def-with-nested-twin": (
        _NESTED_TWIN + "try:\n    import not_a_real_module_xyz\nexcept ImportError:\n    def twin(x): return x\n",
        {},
        _TWIN,
        {"twin": "bound"},
        set(),
    ),
    "if-block-def-with-nested-twin": (
        _NESTED_TWIN + "if True:\n    def twin(x): return x\n", {}, _TWIN, {"twin": "bound"}, set()
    ),
    "setattr-on-this-module-with-nested-twin": (
        "import sys\n" + _NESTED_TWIN + "setattr(sys.modules[__name__], 'twin', lambda x: x)\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "module-level-exec-with-nested-twin": (
        _NESTED_TWIN + "exec('def twin(x): return x')\n", {}, _TWIN, {"twin": "factory_created"}, set()
    ),
    "star-import-with-nested-twin": (
        "from agent.impl import *\n" + _NESTED_TWIN,
        {"impl.py": "def twin(x): return x\n"},
        _TWIN,
        {"twin": "bound"},
        set(),
    ),
    "decorator-writes-globals-with-nested-twin": (
        "def register(f):\n    globals()[f.__name__ + '_tool'] = f\n    return f\n"
        "def _unused_factory():\n    def r_tool(x): return x\n    return r_tool\n"
        "@register\ndef r(x): return x\n",
        {},
        [("r_tool", "import", "r_tool")],
        {"r_tool": "factory_created"},
        set(),
    ),
    "vars-write-with-nested-twin": (
        _NESTED_TWIN + "vars()['twin'] = lambda x: x\n", {}, _TWIN, {"twin": "factory_created"}, set()
    ),
    "global-declared-in-a-function-run-at-import": (
        "def init():\n    global twin\n    def twin(x): return x\ninit()\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "factory-beside-a-comprehension-variable": (
        _FACTORY + "_names = [run_sql for run_sql in ('a',)]\n",
        {},
        _RUN_SQL,
        {"run_sql": "factory_created"},
        {"run_sql"},
    ),
    "factory-beside-an-except-as-name": (
        _FACTORY + "try:\n    pass\nexcept Exception as run_sql:\n    pass\n",
        {},
        _RUN_SQL,
        {"run_sql": "factory_created"},
        {"run_sql"},
    ),
    "factory-beside-a-walrus-set-to-a-literal": (
        _FACTORY + "if (run_sql := None):\n    pass\n", {}, _RUN_SQL, {"run_sql": "factory_created"}, {"run_sql"}
    ),
    # Forms the rule does not follow in detail: each may bind the name, so the tool is left unmarked.
    "match-capture-with-nested-twin": (
        _NESTED_TWIN + "def _impl(x): return x\nmatch _impl:\n    case twin:\n        pass\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "match-sequence-capture-with-nested-twin": (
        _NESTED_TWIN + "def _impl(x): return x\nmatch [_impl]:\n    case [twin]:\n        pass\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "attribute-store-on-this-module-with-nested-twin": (
        "import sys\n" + _NESTED_TWIN + "sys.modules[__name__].twin = lambda x: x\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "setattr-on-a-variable-holding-this-module-with-nested-twin": (
        "import sys\n" + _NESTED_TWIN + "_m = sys.modules[__name__]\nsetattr(_m, 'twin', lambda x: x)\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    # A computed name set on anything that may be this module: still may bind, so the tool is left unmarked.
    "computed-setattr-on-a-variable-holding-this-module-with-nested-twin": (
        "import sys\n" + _NESTED_TWIN + "_m = sys.modules[__name__]\n" + _SET_ON_M,
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "computed-setattr-on-a-self-import-alias-with-nested-twin": (
        _NESTED_TWIN + "import agent.tools as _m\n" + _SET_ON_M,
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "computed-setattr-on-an-import-call-result-with-nested-twin": (
        "import importlib\n" + _NESTED_TWIN + "_m = importlib.import_module(__name__)\n" + _SET_ON_M,
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "computed-setattr-on-a-modules-lookup-with-nested-twin": (
        "import sys\n" + _NESTED_TWIN + "_m = sys.modules.get(__name__)\n" + _SET_ON_M,
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "computed-setattr-on-a-module-passed-into-a-function-with-nested-twin": (
        "import sys\n" + _NESTED_TWIN + "def _reg(m, k, v):\n    setattr(m, k, v)\n"
        "_reg(sys.modules[__name__], 'twin', lambda x: x)\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    # The module object reached from another file, or the write handed on as a value: left unmarked.
    "another-file-sets-the-attribute-by-module-name": (
        _FROM_HELPER + "helper.expose(__name__, 'twin', _impl)\n",
        _HELPER,
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "decorator-from-another-file-sets-the-attribute": (
        _HELD_TWIN + "from agent.helper import deco\n@deco\ndef _x(x): return x\n",
        _HELPER,
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "local-setattr-on-a-module-from-another-file": (
        _FROM_HELPER + "def put(m, k, v): setattr(m, k, v)\nput(helper.me(__name__), 'twin', _impl)\n",
        _HELPER,
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "setattr-handed-to-partial": (
        _HELD_TWIN + "import sys, functools\nfunctools.partial(setattr, sys.modules[__name__])('twin', _impl)\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "dict-attribute-through-getattr": (
        _HELD_TWIN + "import sys\ngetattr(sys.modules[__name__], '__dict__')['twin'] = _impl\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "vars-of-a-module-from-another-file": (
        _FROM_HELPER + "vars(helper.me(__name__))['twin'] = _impl\n",
        _HELPER,
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "dict-attribute-of-a-module-from-another-file": (
        _FROM_HELPER + "helper.me(__name__).__dict__['twin'] = _impl\n",
        _HELPER,
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "dunder-setattr-on-a-module-from-another-file": (
        _FROM_HELPER + "helper.me(__name__).__setattr__('twin', _impl)\n",
        _HELPER,
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "computed-setattr-on-a-module-from-another-file": (
        _FROM_HELPER + "_k = 'twin'\nsetattr(helper.me(__name__), _k, _impl)\n",
        _HELPER,
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "dict-update-on-a-module-from-another-file": (
        _FROM_HELPER + "helper.me(__name__).__dict__.update({'twin': _impl})\n",
        _HELPER,
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "another-file-sets-a-computed-name-during-this-import": (
        _NESTED_TWIN + "import agent.registrar  # noqa\n",
        {"registrar.py": _REGISTRAR_COMPUTED, **_IMPL2},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "another-file-sets-the-literal-name-during-this-import": (
        _NESTED_TWIN + "import agent.registrar  # noqa\n",
        {"registrar.py": _REGISTRAR_LITERAL, **_IMPL2},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    "test-directory-file-sets-a-computed-name-during-this-import": (
        _NESTED_TWIN + "import agent.tests.registrar  # noqa\n",
        {"tests/__init__.py": "", "tests/registrar.py": _REGISTRAR_COMPUTED, **_IMPL2},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
    # Common forms that touch no module: a factory tool beside them keeps its mark.
    "factory-beside-vars-of-an-object": (
        _FACTORY + "import argparse\ndef opts():\n    return vars(argparse.Namespace(a=1))\n",
        {},
        _RUN_SQL,
        {"run_sql": "factory_created"},
        {"run_sql"},
    ),
    "factory-beside-a-dict-attribute-read": (
        _FACTORY + "def dump(o):\n    return dict(o.__dict__)\n",
        {},
        _RUN_SQL,
        {"run_sql": "factory_created"},
        {"run_sql"},
    ),
    "factory-beside-setattr-with-a-computed-name-on-an-object": (
        _FACTORY + "def load(cfg, d):\n    for k, v in d.items():\n        setattr(cfg, k, v)\n",
        {},
        _RUN_SQL,
        {"run_sql": "factory_created"},
        {"run_sql"},
    ),
    "self-import-sets-the-attribute-with-nested-twin": (
        _NESTED_TWIN + "import agent.tools as _self\n_self.twin = lambda x: x\n",
        {},
        _TWIN,
        {"twin": "factory_created"},
        set(),
    ),
}


@pytest.mark.parametrize("shape", sorted(_DOOR_REACH_SHAPES))
def test_the_factory_mark_lands_only_on_tools_the_door_cannot_reach(tmp_path: Path, shape: str):
    """A tool the module binds when it runs is held by the door and gets no mark, even with a same-named def nested
    elsewhere; a tool only ever made inside a function is marked, whatever else the module mentions its name in."""
    from fi.alk.harness.bundle_author_v2 import (
        DOOR_UNREACHED_FACTORY,
        WORLD_DOOR_PROCESS,
        door_unreached_tools,
        factory_unreached_tools,
    )
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.tool_binding import tool_bindings

    source, others, tools, verdicts, unreached = _DOOR_REACH_SHAPES[shape]
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True)
    for name, content in {"__init__.py": "", "tools.py": source, **others}.items():
        (agent_dir / name).parent.mkdir(exist_ok=True)
        (agent_dir / name).write_text(content, encoding="utf-8")
    entries = [{"tool": tool, "mode": mode, "module": "agent.tools", "callable": name} for tool, mode, name in tools]
    contract_body = {
        "runtime": {"language": "python"},
        "tools": [{"name": entry["tool"]} for entry in entries],
        "tool_entrypoints": entries,
    }
    agent = SourceProcess(
        name="agent", working_directory=".", run_command=["python", "-m", "agent.server"], user=ProcessUser.SVC_AGENT
    )
    door = SourceProcess(
        name=WORLD_DOOR_PROCESS, working_directory="d", run_command=["python", "server.py"], user=ProcessUser.SVC_TOOLS
    )

    found = tool_bindings(AgentContract.model_validate(contract_body), tmp_path)
    assert {tool: verdict.code.value for tool, verdict in found.items()} == verdicts
    marks = door_unreached_tools(
        [agent, door], "agent", entries, "python", factory=factory_unreached_tools(contract_body, tmp_path)
    )
    assert marks == dict.fromkeys(unreached, DOOR_UNREACHED_FACTORY)


def test_shared_callable_and_script_reasons_unchanged_with_factory():
    """DOOR_UNREACHED_SHARED and DOOR_UNREACHED_SCRIPT take precedence over factory marks."""
    from fi.alk.harness.bundle_author_v2 import (
        DOOR_UNREACHED_SCRIPT,
        DOOR_UNREACHED_SHARED,
        WORLD_DOOR_PROCESS,
        door_unreached_tools,
    )
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    entries = [
        {"tool": "describe_records", "mode": "construct", "module": "app", "callable": "make_tools"},
        {"tool": "query_records", "mode": "construct", "module": "app", "callable": "make_tools"},
        {"tool": "issue_refund", "mode": "import", "module": "app", "callable": "issue_refund"},
    ]
    agent = SourceProcess(
        name="agent", working_directory=".", run_command=["python", "app.py"], user=ProcessUser.SVC_AGENT
    )
    door = SourceProcess(
        name=WORLD_DOOR_PROCESS, working_directory="d", run_command=["python", "server.py"], user=ProcessUser.SVC_TOOLS
    )
    assert door_unreached_tools(
        [agent, door], "agent", entries, "python", factory=["describe_records", "issue_refund"]
    ) == {
        "describe_records": DOOR_UNREACHED_SHARED,
        "query_records": DOOR_UNREACHED_SHARED,
        "issue_refund": DOOR_UNREACHED_SCRIPT,
    }


def test_reseal_preserves_factory_mark_and_clears_when_callable_changes(tmp_path: Path):
    """Reseal carries DOOR_UNREACHED_FACTORY for unchanged (tool, module, callable) without agent source
    and clears it when the entry moves to a different module/callable."""
    from types import SimpleNamespace

    from fi.alk.harness.bundle_author_v2 import DOOR_UNREACHED_FACTORY, WORLD_DOOR_PROCESS, _carry_contract
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    authoring, staging = tmp_path / "authoring", tmp_path / "staging"
    authoring.mkdir()
    staging.mkdir()
    manifest = SimpleNamespace(
        processes=[
            SourceProcess(
                name="agent",
                working_directory="source",
                run_command=["python", "-m", "agent.server"],
                user=ProcessUser.SVC_AGENT,
            ),
            SourceProcess(
                name=WORLD_DOOR_PROCESS,
                working_directory="d",
                run_command=["python", "server.py"],
                user=ProcessUser.SVC_TOOLS,
            ),
        ],
        metadata={},
        runtime=SimpleNamespace(control_service="agent"),
    )
    describe = {"tool": "describe_schema", "mode": "import", "module": "agent.graph", "callable": "describe_schema"}
    note = {"tool": "send_note", "mode": "import", "module": "agent.notes", "callable": "send_note"}
    base = {"agent": "analyst", "runtime": {"language": "python"}}

    def sealed_by_tool() -> dict[str, dict]:
        sealed = json.loads((staging / "contract.json").read_text(encoding="utf-8"))
        return {e["tool"]: e for e in sealed["tool_entrypoints"]}

    (staging / "contract.json").write_text(
        json.dumps({**base, "tool_entrypoints": [{**describe, "door_unreached": DOOR_UNREACHED_FACTORY}, note]}),
        encoding="utf-8",
    )
    # Unrelated edit: factory mark is carried across reseal without source in staging.
    (authoring / "contract.json").write_text(
        json.dumps({**base, "notes": "edited", "tool_entrypoints": [describe, note]}),
        encoding="utf-8",
    )
    assert _carry_contract(authoring, staging, manifest)[0] is True
    by_tool = sealed_by_tool()
    assert by_tool["describe_schema"].get("door_unreached") == DOOR_UNREACHED_FACTORY
    assert "door_unreached" not in by_tool["send_note"]

    # Moved to a new top-level module: old factory mark is cleared.
    (authoring / "contract.json").write_text(
        json.dumps({**base, "notes": "edited", "tool_entrypoints": [{**describe, "module": "agent.tools"}, note]}),
        encoding="utf-8",
    )
    assert _carry_contract(authoring, staging, manifest)[0] is True
    assert "door_unreached" not in sealed_by_tool()["describe_schema"]


def _build_closure_tools_agent(tmp_path: Path, *, in_process: bool = True):
    """A real build of an agent with two tools made inside a function and one at module level: the manifest and
    the sealed contract. With `in_process` off the contract names no tool entry, so no door is planned."""
    import sqlite3

    from fi.alk.harness.bundle_author_v2 import author_bundle_v2
    from fi.alk.harness.job import HarnessJob

    agent_dir = tmp_path / "source" / "agent"
    agent_dir.mkdir(parents=True)
    (tmp_path / "source" / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (agent_dir / "__init__.py").write_text("", encoding="utf-8")
    (agent_dir / "graph.py").write_text(
        "def make_db_tools(db):\n"
        "    def describe_schema() -> str: return 'tables'\n"
        "    def run_sql(query: str) -> str: return query\n"
        "    return [describe_schema, run_sql]\n",
        encoding="utf-8",
    )
    (agent_dir / "notes.py").write_text("def send_note(body: str) -> str: return body\n", encoding="utf-8")
    (agent_dir / "server.py").write_text(
        "from agent.graph import make_db_tools\nfrom agent.notes import send_note\n", encoding="utf-8"
    )

    authoring = tmp_path / "authoring"
    scenario = authoring / "scenarios" / "one"
    (scenario / "checks").mkdir(parents=True)
    (scenario / "scenario.json").write_text(
        json.dumps({"name": "one", "instruction": "Test one", "sub_goals": ["works"]}), encoding="utf-8"
    )
    (scenario / "setup.py").write_text("def setup(world):\n    return None\n", encoding="utf-8")
    (scenario / "ready.py").write_text("def ready(world):\n    return None\n", encoding="utf-8")
    (scenario / "checks" / "works.py").write_text("def check(world, calls):\n    return None\n", encoding="utf-8")
    modules = {"describe_schema": "agent.graph", "run_sql": "agent.graph", "send_note": "agent.notes"}
    contract = {
        "modality": "chat",
        "data_store": {"kind": "none"},
        "runtime": {
            "language": "python",
            "command": ["python", "-m", "agent.server"],
            "workdir": ".",
            "interface": {
                "kind": "http",
                "protocol": "openai_chat",
                "port": 8080,
                "path": "/v1/chat/completions",
                "health_path": "/health",
            },
        },
        "tools": [{"name": name, "args": [], "description": name} for name in modules],
        "tool_entrypoints": [
            {"tool": name, "mode": "import", "module": module, "callable": name}
            for name, module in modules.items()
            if in_process
        ],
    }
    (authoring / "contract.json").write_text(json.dumps(contract), encoding="utf-8")
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE fixture (id TEXT PRIMARY KEY)")
    job = HarnessJob.model_validate(
        {
            "job_id": "job-v2",
            "run_id": "run-v2",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "auto", "secret_refs": {}},
            "scenario_count": 1,
            "metadata": {"generic_harness_v1": True},
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 2, "memory_mb": 4096, "parallelism": 1},
        }
    )

    output = tmp_path / "bundle"
    manifest = author_bundle_v2(source=tmp_path / "source", job=job, authoring=authoring, output=output)
    return manifest, json.loads((output / "contract.json").read_text(encoding="utf-8"))


def test_a_build_seals_the_factory_mark_on_closure_made_tools(tmp_path: Path):
    """Through the real build: an agent whose tools are made inside a function is sealed with those tools marked
    door_unreached, and its module-level tool unmarked. Fails if the build stops passing its factory tools."""
    from fi.alk.harness.bundle_author_v2 import DOOR_UNREACHED_FACTORY, WORLD_DOOR_PROCESS

    manifest, sealed = _build_closure_tools_agent(tmp_path)

    assert WORLD_DOOR_PROCESS in {process.name for process in manifest.processes}
    assert {entry["tool"]: entry.get("door_unreached") for entry in sealed["tool_entrypoints"]} == {
        "describe_schema": DOOR_UNREACHED_FACTORY,
        "run_sql": DOOR_UNREACHED_FACTORY,
        "send_note": None,
    }


def test_a_build_with_no_door_does_not_read_the_source_for_factory_tools(tmp_path: Path, monkeypatch):
    """The factory list only feeds the door's marks, so a build that plans no door never computes it."""
    from fi.alk.harness import bundle_author_v2
    from fi.alk.harness.bundle_author_v2 import WORLD_DOOR_PROCESS

    def unexpected(*args, **kwargs):
        raise AssertionError("a build with no door read the source for factory tools")

    monkeypatch.setattr(bundle_author_v2, "factory_unreached_tools", unexpected)

    manifest, _sealed = _build_closure_tools_agent(tmp_path, in_process=False)

    assert WORLD_DOOR_PROCESS not in {process.name for process in manifest.processes}


_ROUTE_BOUND = [{"name": "lookup_order", "module": "app", "callable": "lookup_order"}]
_FOLDER_WRAPPER = ["sh", "-c", 'cd "./$1" && shift && exec "$@"', "alk-source-process"]


@pytest.mark.parametrize(
    "command",
    [
        ["python", "-m", "app"],
        [".venv/bin/python3.12", "-u", "-m", "app", "--port", "8000"],
        ["uv", "run", "--no-sync", "python", "-m", "app"],
        ["python", "server.py"],
        ["python", "-X", "dev", "./server.py"],
        ["sh", "-c", "exec python -m app --port $PORT"],
        ["bash", "-lc", "PORT=8000 python -m app"],
        ["env", "PORT=8000", "python", "-m", "app"],
        ["uvicorn", "app:app", "--port", "8000"],
        ["uv", "run", "--no-sync", "gunicorn", "app:app"],
        ["fastapi", "run", "app.py"],
        ["fastapi", "dev", "app.py"],
        ["python", "-m", "fastapi", "run", "app.py"],
        ["python", "-m", "uvicorn", "app:app"],
        [*_FOLDER_WRAPPER, "a", "python", "-m", "app"],
    ],
)
def test_a_start_compose_reads_to_the_end_is_accepted_under_route_mode(command):
    from fi.alk.harness.bundle_author_v2 import route_start_refusal

    assert route_start_refusal(command, _ROUTE_BOUND) == ""


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        (["bash", "-l", "-c", "python app.py"], "shell"),
        (["bash", "--login", "-c", "python app.py"], "shell"),
        (["bash", "-o", "pipefail", "-c", "python app.py"], "shell"),
        (["bash", "-euoc", "pipefail", "python ./app.py"], "shell"),
        (["sh", "-c", 'exec "$@"', "--", "python", "./app.py"], "shell"),
        (["bash", "start.sh"], "shell"),
        (["zsh", "-c", "python -m app"], "zsh"),
        (["./start.sh"], "start.sh"),
        (["sh", "-c", "python -m app; echo done"], "more than one"),
        (["sh", "-c", "python -m app & wait"], "more than one"),
        (["sh", "-c", "python -m app | tee log"], "more than one"),
        (["sh", "-c", "python -m $(echo app)"], "more than one"),
        (["sh", "-c", "python -m `echo app`"], "more than one"),
        (["sh", "-c", "python -m app\npython app.py"], "more than one"),
        (["sh", "-c", "cd src && python app.py"], "more than one"),
        (["python", "-c", "import runpy; runpy.run_path('app.py')"], "-c"),
        (["python", "-m", "runpy", "app.py"], "runpy"),
        (["python", "-m", "cProfile", "app.py"], "cProfile"),
        (["python", "app.py"], "from its file"),
        (["python", "./src/app.py"], "from its file"),
        (["python", "/srv/app.py"], "map to a module"),
        (["python", "../app.py"], "map to a module"),
        (["python", "-E", "-m", "app"], "-E"),
        (["python", "-I", "server.py"], "-I"),
        (["python", "-S", "-m", "app"], "-S"),
        (["python"], "without a module"),
        (["sh", "-c", "PYTHONPATH=src python -m app"], "PYTHONPATH"),
        (["env", "PYTHONPATH=src", "python", "-m", "app"], "PYTHONPATH"),
        (["env", "ALK_WORLD_DOOR_URL=", "python", "-m", "app"], "ALK_WORLD_DOOR_URL"),
        (["env", "-i", "python", "-m", "app"], "-i"),
        (["uv", "run", "--env-file", ".env", "python", "-m", "app"], "--env-file"),
        (["uvicorn", "app.py"], "module name"),
        (["fastapi", "run", "src/app.py"], "start folder"),
        (["fastapi", "run", "__init__.py"], "package"),
        (["flask", "--app", "app.py", "run"], "flask"),
        ([*_FOLDER_WRAPPER, "a", "python", "./app.py"], "from its file"),
        # A module form is refused as the command it stands for is.
        (["python", "-m", "uv", "run", "python", "-E", "-m", "app"], "python -m uv"),
        (["python", "-m", "poetry", "run", "python", "-m", "app"], "python -m poetry"),
        (["python", "-m", "dotenv", "run", "--", "python", "-m", "app"], "dotenv"),
        (["python", "-m", "flask", "--app", "app", "run"], "python -m flask"),
        (["python", "-m", "google.adk.cli", "web"], "python -m google.adk.cli"),
        (["python", "-m", "fastapi", "run"], "no file"),
        (["python", "-m", "fastapi", "run", "src/main.py"], "start folder"),
    ],
)
def test_a_start_compose_cannot_read_to_the_end_is_refused_under_route_mode(
    command, reason
):
    from fi.alk.harness.bundle_author_v2 import route_start_refusal

    assert reason in route_start_refusal(command, _ROUTE_BOUND)


def test_the_folder_wrapper_the_harness_adds_is_read_through_under_route_mode(tmp_path):
    """A process started in a folder below its build root runs behind the harness's
    own `sh -c` wrapper: the command it starts is what compose reads."""
    from fi.alk.harness.bundle_author_v2 import (
        _python_component_command,
        _python_process,
        route_start_refusal,
    )

    (tmp_path / "agents" / "a").mkdir(parents=True)

    def started(entry):
        process = _python_process(
            name="agent",
            working_directory=".",
            entry=entry,
            control=True,
            needs_secrets=False,
        )
        return _python_component_command(
            source=tmp_path, component=tmp_path / "agents" / "a", process=process
        ).run_command

    by_path = started("./app.py")
    assert by_path[:5] == [*_FOLDER_WRAPPER, "agents/a"]
    assert "from its file" in route_start_refusal(by_path, _ROUTE_BOUND)
    # A module named from the build root is the same file.
    from_root = [{**_ROUTE_BOUND[0], "module": "agents.a.app"}]
    assert "from its file" in route_start_refusal(by_path, from_root)
    assert route_start_refusal(started("server.py"), _ROUTE_BOUND) == ""


def test_a_shell_start_behind_the_folder_wrapper_is_started_as_a_module_too():
    """`bash -lc "python app.py"` below the build root is rewritten as it is at the
    root, so the same start is composed in either layout."""
    from fi.alk.harness.bundle_author_v2 import (
        route_start_refusal,
        run_bound_script_as_module,
    )

    wrapped = [*_FOLDER_WRAPPER, "agents/a", "bash", "-lc", "python app.py"]
    rewritten = run_bound_script_as_module(wrapped, _ROUTE_BOUND)
    assert rewritten == [*_FOLDER_WRAPPER, "agents/a", "bash", "-lc", "python -m app"]
    assert route_start_refusal(rewritten, _ROUTE_BOUND) == ""


def test_a_bound_module_s_file_under_another_name_is_refused_under_route_mode(
    tmp_path,
):
    """Given the agent's source, compose compares files as well as dotted names: a
    bound module named from a folder above the start folder, or imported from that
    folder under another name, is refused, started directly, behind the harness's
    folder wrapper or by the kit's command adapter."""
    from fi.alk.harness.bundle_author_v2 import (
        _subprocess_adapter_source,
        route_start_refusal,
    )

    tool = "def lookup_order(order_id):\n    return order_id\n"
    folder = tmp_path / "agents" / "a"
    folder.mkdir(parents=True)
    (folder / "app.py").write_text(tool)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "tools.py").write_text(tool)
    from_root = [{**_ROUTE_BOUND[0], "module": "agents.a.app"}]
    in_src = [{**_ROUTE_BOUND[0], "module": "tools"}]

    def refusal(command, bound, environment=None, working_directory="."):
        return route_start_refusal(
            command,
            bound,
            environment,
            source=tmp_path,
            working_directory=working_directory,
        )

    # Started in its own folder, by its file or as a module under its name there.
    assert "above" in refusal(["python", "app.py"], from_root, None, "agents/a")
    assert "above" in refusal(["python", "-m", "app"], from_root, None, "agents/a")
    wrapped = [*_FOLDER_WRAPPER, "agents/a"]
    assert "above" in refusal([*wrapped, "python", "-m", "app"], from_root)
    assert "above" in refusal([*wrapped, "uvicorn", "app:app"], from_root)
    # Bound by its name from the start folder, the same starts are composed.
    assert refusal([*wrapped, "python", "-m", "app"], _ROUTE_BOUND) == ""
    assert refusal(["python", "-m", "app"], _ROUTE_BOUND, None, "agents/a") == ""
    # The kit's command adapter starts its command in the wrapper's folder.
    adapter = [*wrapped, ".venv/bin/python", "-c", _subprocess_adapter_source()]
    child = {"ALK_SUBPROCESS_COMMAND": json.dumps([".venv/bin/python", "./app.py"])}
    assert "from its file" in route_start_refusal(adapter, from_root, child)
    assert "above" in refusal(adapter, from_root, child)
    # The adapter at the source root: the command it starts is read in the source.
    at_root = [".venv/bin/python", "-c", _subprocess_adapter_source()]
    as_src = {"ALK_SUBPROCESS_COMMAND": json.dumps(["python", "-m", "src.tools"])}
    assert "as src.tools" in refusal(at_root, in_src, as_src)
    # A module found under `src` but imported as `src.tools`.
    assert "as src.tools" in refusal(["python", "-m", "src.tools"], in_src)
    assert "as src.tools" in refusal(["uvicorn", "src.tools:app"], in_src)
    assert "as src.tools" in refusal(
        ["python", "-m", "hypercorn", "src.tools:app"], in_src
    )
    assert refusal(["python", "-m", "app"], in_src) == ""
    # A module that is not a server: its `module:app` arguments are read from the
    # start folder.
    assert "as src.tools" in refusal(
        ["python", "-m", "daphne", "src.tools:app"], in_src
    )
    (tmp_path / "serve.py").symlink_to(tmp_path / "src" / "tools.py")
    assert "as serve" in refusal(["python", "-m", "daphne", "serve:app"], in_src)


def test_a_src_module_beside_a_root_bound_module_of_its_name_is_composed(tmp_path):
    """A bound module's file is the first one found from the start folder and then
    the folders the source check reads, as the door's hook looks it up: with the
    bound `tools.py` at the source root, a different `src/tools.py` is imported as
    `src.tools` under its own name, and the start is composed."""
    from fi.alk.harness.bundle_author_v2 import route_start_refusal

    (tmp_path / "tools.py").write_text(
        "def lookup_order(order_id):\n    return order_id\n"
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "tools.py").write_text("import tools\n\napp = object()\n")
    at_root = [{**_ROUTE_BOUND[0], "module": "tools"}]

    def refusal(command):
        return route_start_refusal(command, at_root, source=tmp_path)

    for command in (
        ["uvicorn", "src.tools:app"],
        ["python", "-m", "src.tools"],
        ["python", "-m", "hypercorn", "src.tools:app"],
        ["python", "-m", "daphne", "src.tools:app"],
    ):
        assert refusal(command) == "", command
    # The root file is still the bound module's own.
    assert "from its file" in refusal(["python", "tools.py"])


def test_a_bound_module_s_file_started_by_another_path_is_refused_under_route_mode(
    tmp_path,
):
    """Given the agent's source, a script that is a bound module's file is refused
    though its path does not spell the module's name: a package's `__init__.py`, or
    a link to the module's file. Without the source only names are compared."""
    from fi.alk.harness.bundle_author_v2 import route_start_refusal

    tool = "def lookup_order(order_id):\n    return order_id\n"
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "__init__.py").write_text(tool)
    (tmp_path / "app.py").write_text(tool)
    (tmp_path / "run.py").symlink_to(tmp_path / "app.py")
    (tmp_path / "server.py").write_text("import tools\n")
    in_package = [{**_ROUTE_BOUND[0], "module": "tools"}]

    def refusal(command, bound):
        return route_start_refusal(command, bound, source=tmp_path)

    assert "from its file" in refusal(["python", "tools/__init__.py"], in_package)
    assert "from its file" in refusal(["python", "run.py"], _ROUTE_BOUND)
    assert route_start_refusal(["python", "tools/__init__.py"], in_package) == ""
    assert route_start_refusal(["python", "run.py"], _ROUTE_BOUND) == ""
    # A script that only imports the bound module is composed.
    assert refusal(["python", "server.py"], in_package) == ""


def test_a_server_that_imports_the_app_from_another_folder_is_read_there(tmp_path):
    """gunicorn --chdir and --pythonpath, and uvicorn --app-dir, move the folder the
    server imports `module:app` from. Given the agent's source, compose reads the
    module from each such folder: a bound module's file imported there under a
    shorter name is refused, and so is a folder compose can't place."""
    from fi.alk.harness.bundle_author_v2 import route_start_refusal

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text(
        "def lookup_order(order_id):\n    return order_id\n"
    )
    # An unrelated file that spells the bound name from the moved folder: the door's
    # hook names the bound module from the folder the server starts in, before it
    # moves, so the bound file is still the root one.
    (tmp_path / "app" / "app").mkdir()
    (tmp_path / "app" / "app" / "main.py").write_text("app = None\n")
    from_root = [{**_ROUTE_BOUND[0], "module": "app.main"}]
    in_folder = [{**_ROUTE_BOUND[0], "module": "main"}]

    def refusal(command, bound):
        return route_start_refusal(command, bound, source=tmp_path)

    for command in (
        ["gunicorn", "--chdir", "app", "main:app"],
        ["gunicorn", "--chdir=app", "main:app"],
        ["gunicorn", "--pythonpath", "lib,app", "main:app"],
        ["uvicorn", "--app-dir", "app", "main:app"],
        ["python", "-m", "uvicorn", "main:app", "--app-dir=app"],
        ["python", "-m", "gunicorn", "--chdir", "app", "main:app"],
    ):
        refused = refusal(command, from_root)
        assert "of bound module app.main as main" in refused, command
        # Bound by its name from that folder, the same start is composed.
        assert refusal(command, in_folder) == "", command
    for command in (
        ["gunicorn", "--chdir", "/srv/app", "main:app"],
        ["gunicorn", "--chdir", "../app", "main:app"],
        ["uvicorn", "main:app", "--app-dir"],
        ["python", "-m", "gunicorn", "--chdir", "/srv/app", "main:app"],
        ["python", "-m", "uvicorn", "main:app", "--app-dir", ".."],
        ["python", "-m", "hypercorn", "--chdir", "/srv/app", "main:app"],
    ):
        assert "can't place" in refusal(command, from_root), command
    # Imported from the start folder by its own name, the module is composed.
    assert refusal(["gunicorn", "app.main:app"], from_root) == ""
    assert refusal(["uvicorn", "--app-dir", ".", "app.main:app"], from_root) == ""
    # Bound by its name from the moved folder, which the hook reads on `sys.path`,
    # the module's file imported there under another name is refused.
    (tmp_path / "app" / "alias.py").symlink_to(tmp_path / "app" / "main.py")
    for command in (
        ["gunicorn", "--chdir", "app", "alias:app"],
        ["uvicorn", "--app-dir", "app", "alias:app"],
    ):
        refused = refusal(command, in_folder)
        assert "of bound module main as alias" in refused, command
    # With a file of the bound name in the start folder too, the moved folder's own
    # file is still read there, and the same imports are refused.
    (tmp_path / "main.py").write_text("app = None\n")
    for command in (
        ["gunicorn", "--chdir", "app", "alias:app"],
        ["uvicorn", "--app-dir", "app", "alias:app"],
    ):
        refused = refusal(command, in_folder)
        assert "of bound module main as alias" in refused, command
    # Both names bound: the moved folder's file is app.main's too, so importing it
    # as main still leaves app.main's tools without the door.
    both = from_root + in_folder
    for command in (
        ["gunicorn", "--chdir", "app", "main:app"],
        ["uvicorn", "--app-dir", "app", "main:app"],
    ):
        refused = refusal(command, both)
        assert "of bound module app.main as main" in refused, command
    # A module that is not a server: the same option names are its own arguments.
    (tmp_path / "myagent.py").write_text(
        "def lookup_order(order_id):\n    return order_id\n"
    )
    own = [{**_ROUTE_BOUND[0], "module": "myagent"}]
    for command in (
        ["python", "-m", "myagent", "--chdir", "/srv/data"],
        ["python", "-m", "myagent", "--app-dir", ".."],
        ["python", "-m", "myagent", "--pythonpath=/opt/lib"],
        ["python", "-m", "myagent", "--chdir"],
    ):
        assert refusal(command, own) == "", command


def test_a_module_named_from_the_job_s_agent_folder_is_read_from_that_folder(
    tmp_path,
):
    """With a job's agent subfolder the source check names a tool's module from that
    folder first. A start in a folder below it, where Python imports the module's
    file under a shorter name, is refused as one below the source root is."""
    from fi.alk.harness.bundle_author_v2 import route_start_refusal

    tool = "def lookup_order(order_id):\n    return order_id\n"
    (tmp_path / "agents" / "a" / "server").mkdir(parents=True)
    (tmp_path / "agents" / "a" / "app.py").write_text(tool)
    (tmp_path / "agents" / "a" / "server" / "app.py").write_text(tool)
    from_agents = [{**_ROUTE_BOUND[0], "module": "a.app"}]
    from_agent = [{**_ROUTE_BOUND[0], "module": "server.app"}]

    def refusal(command, bound, working_directory, subfolder=None):
        return route_start_refusal(
            command,
            bound,
            source=tmp_path,
            working_directory=working_directory,
            subfolder=subfolder,
        )

    for command in (
        ["python", "app.py"],
        ["python", "-m", "app"],
        ["uvicorn", "app:app"],
    ):
        refused = refusal(command, from_agents, "agents/a", "agents")
        assert "above" in refused, command
        refused = refusal(command, from_agent, "agents/a/server", "agents/a")
        assert "above" in refused, command
        # Without the subfolder no folder compose reads names either module.
        assert refusal(command, from_agents, "agents/a") == "", command
    # Named from the start folder itself, the start is composed.
    assert refusal(["python", "-m", "app"], _ROUTE_BOUND, "agents/a", "agents") == ""


def _stopping_run(monkeypatch, remaining, claim=None, swallows=False):
    """A framework's run of one agent, behind the worker stop, with the door answering `remaining` for the worker and
    `claim` for its stop; each request is asked with how many runs had ended by then."""
    import asyncio

    asked, ended = [], []

    def post(path, body):
        asked.append((path, body, len(ended)))
        if path == "/worker_deadline":
            return {"remaining": remaining} if remaining is not None else {}
        if path == "/worker_stop":
            return claim if claim is not None else {"stop": True, "id": "s1"}
        return {"kept": body.get("stopped") is True}

    monkeypatch.setattr(bootstrap, "_post", post)

    async def run(starting_agent, seconds):
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            ended.append(starting_agent.name)
            if swallows:
                return f"{starting_agent.name} kept going"
            raise
        return f"{starting_agent.name} answered"

    return bootstrap.stop_at_deadline(run, "starting_agent", {"Writer": "writer"}), asked, ended


def test_a_worker_past_its_deadline_is_stopped_and_its_stop_kept(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    run, asked, ended = _stopping_run(monkeypatch, 0.05)

    async def call():
        run_task = asyncio.ensure_future(run(SimpleNamespace(name="Writer"), 30))
        with pytest.raises(bootstrap.WorkerStopped):
            await run_task
        # The cancelled run sees its cancellation on the loop's next turn.
        await asyncio.sleep(0.01)

    asyncio.run(call())
    assert ended == ["Writer"]
    # Claimed while the run was still going, then reported ended at its cancel.
    assert ("/worker_stop", {"worker": "writer"}, 0) in asked
    assert ("/worker_stop_end", {"id": "s1", "stopped": True}, 1) in asked


def test_a_worker_already_past_its_deadline_never_runs_even_with_no_await(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    asked, ran = [], []

    def post(path, body):
        asked.append(path)
        if path == "/worker_deadline":
            return {"remaining": 0}
        if path == "/worker_stop":
            return {"stop": True, "id": "s1"}
        return {"kept": body.get("stopped") is True}

    monkeypatch.setattr(bootstrap, "_post", post)

    async def run(starting_agent):
        # No suspension point: scheduled first, it would finish before any stop.
        ran.append(starting_agent.name)
        return "completed"

    stopping = bootstrap.stop_at_deadline(run, "starting_agent", {"Writer": "writer"})
    with pytest.raises(bootstrap.WorkerStopped):
        asyncio.run(stopping(SimpleNamespace(name="Writer")))
    assert ran == []
    assert asked == ["/worker_deadline", "/worker_stop", "/worker_stop_end"]


def test_a_worker_whose_stop_the_seal_refused_runs_on_and_is_never_cancelled(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    run, asked, ended = _stopping_run(monkeypatch, 0.01, claim={"stop": False})
    assert asyncio.run(run(SimpleNamespace(name="Writer"), 0.05)) == "Writer answered"
    assert ended == [] and all(path != "/worker_stop_end" for path, *_ in asked)


def test_a_worker_that_swallows_its_cancel_is_not_reported_stopped(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    run, asked, ended = _stopping_run(monkeypatch, 0.01, swallows=True)
    assert asyncio.run(run(SimpleNamespace(name="Writer"), 30)) == "Writer kept going"
    assert ended == ["Writer"]
    assert ("/worker_stop_end", {"id": "s1", "stopped": False}, 1) in asked


def test_the_door_keeps_a_stop_only_when_the_agent_says_the_run_ended(monkeypatch):
    monkeypatch.setattr(in_process_door, "DATABASE_URL", "db")
    kept: list[bool] = []

    def claim(_address, _worker, _process, stop):
        kept.append(stop())
        return kept[-1]

    monkeypatch.setattr(in_process_door, "claim_worker_stop", claim)
    for stopped in (True, False):
        claimed = in_process_door.worker_stop("writer")
        assert claimed["stop"] is True
        assert in_process_door.worker_stop_end(claimed["id"], stopped) == {"kept": stopped}
    assert kept == [True, False]
    # Sealed first: the claim is refused before any stop, and the agent is told to let the worker run on.
    monkeypatch.setattr(in_process_door, "claim_worker_stop", lambda *_args: False)
    assert in_process_door.worker_stop("writer") == {"stop": False}
    assert in_process_door.worker_stop_end("unknown", True) == {"kept": False}


def test_a_worker_inside_its_deadline_and_any_other_agent_run_as_before(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    run, asked, ended = _stopping_run(monkeypatch, 5)
    assert asyncio.run(run(SimpleNamespace(name="Writer"), 0)) == "Writer answered"
    # The coordinator is no worker: its run is never timed, and the door is never asked about it.
    assert asyncio.run(run(SimpleNamespace(name="Coordinator"), 0)) == "Coordinator answered"
    assert ended == [] and all(path != "/worker_stop" for path, *_ in asked)
    assert [body for path, body, _ in asked if path == "/worker_deadline"] == [{"worker": "writer"}]
    # No deadline for the worker this trial: it runs on.
    run, asked, ended = _stopping_run(monkeypatch, None)
    assert asyncio.run(run(SimpleNamespace(name="Writer"), 0)) == "Writer answered"


def test_only_a_framework_in_the_table_has_its_worker_runs_stopped(monkeypatch):
    import types

    class Runner:
        @classmethod
        async def run(cls, starting_agent, text):
            return text

    stoppable = types.ModuleType(bootstrap.WORKER_RUNS[0][0])
    setattr(stoppable, bootstrap.WORKER_RUNS[0][1], Runner)
    other = types.ModuleType("another_framework.run")
    other.Runner = type("Runner", (), {"run": Runner.__dict__["run"]})
    before = other.Runner.__dict__["run"]
    bootstrap._stop_workers_in(stoppable, {"Writer": "writer"})
    bootstrap._stop_workers_in(other, {"Writer": "writer"})
    # Stopped: still a classmethod, now cancelled at the deadline. Any other framework: not stopped.
    assert isinstance(Runner.__dict__["run"], classmethod)
    assert getattr(Runner.__dict__["run"].__func__, bootstrap._STOPS, False)
    assert other.Runner.__dict__["run"] is before


def test_the_door_tells_a_worker_how_long_it_has_left_from_this_trial_s_deadlines(monkeypatch):
    import time

    rows = {"row": (time.time() + 60, {"writer": time.time() + 5})}
    monkeypatch.setattr(in_process_door._proxy, "_trial_row", lambda _columns: rows["row"])
    assert 0 < in_process_door.worker_remaining("writer")["remaining"] <= 5
    assert 5 < in_process_door.worker_remaining("reader")["remaining"] <= 60
    rows["row"] = (None, {})
    assert in_process_door.worker_remaining("writer") == {}
    rows["row"] = None
    assert in_process_door.worker_remaining("writer") == {}


def test_the_plan_names_only_the_workers_inside_the_agent_s_process_to_its_door():
    from dataclasses import replace

    from fi.alk.harness.bundle_author_v2 import (
        WORLD_DOOR_PROCESS,
        EnvironmentPlanV2,
        _world_door_process,
        door_outcome,
        with_in_process_workers,
    )

    door = _world_door_process([]).model_copy(update={"depends_on": []})
    agent = door.model_copy(update={"name": "agent", "environment": {}})
    plan = EnvironmentPlanV2(
        packaging="process", control_service="agent", processes=(agent, door), capabilities={}, readiness=()
    )
    contract = {
        "workers": [
            {"id": "writer", "name": "Writer"},
            {"id": "served", "name": "Served", "process": "served-worker"},
            {"id": "unnamed"},
        ]
    }
    wired = {one.name: one.environment for one in with_in_process_workers(plan, contract).processes}
    assert json.loads(wired["agent"]["ALK_WORLD_DOOR_WORKERS"]) == {"Writer": "writer"}
    assert "ALK_WORLD_DOOR_WORKERS" not in wired[WORLD_DOOR_PROCESS]
    # The bundle's door record names the same workers, which the runner counts as held to their deadline.
    assert door_outcome(with_in_process_workers(plan, contract), contract)["workers"] == ["writer"]
    # No in-process door: nothing can stop a worker there, and the plan stays as it was.
    alone = replace(plan, processes=(agent,))
    assert with_in_process_workers(alone, contract) is alone


def test_a_graph_under_its_framework_s_default_name_is_never_taken_for_a_worker(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    asked = []
    answers = {"/worker_deadline": {"remaining": 0.01}, "/worker_stop": {"stop": True, "id": "s1"}}
    monkeypatch.setattr(bootstrap, "_post", lambda path, body: asked.append((path, body)) or answers.get(path, {}))

    async def ainvoke(self, seconds):
        await asyncio.sleep(seconds)
        return self.name

    # A worker recorded under the default name: every unnamed graph, the coordinator's included, carries it too.
    run = bootstrap.stop_at_deadline(ainvoke, "self", {"LangGraph": "researcher", "Coder": "coder"}, "LangGraph")
    assert asyncio.run(run(SimpleNamespace(name="LangGraph"), 0.05)) == "LangGraph"
    assert asked == []
    # A graph compiled under its own name is that worker, and is stopped at its deadline.
    with pytest.raises(bootstrap.WorkerStopped):
        asyncio.run(run(SimpleNamespace(name="Coder"), 5))
    assert ("/worker_stop", {"worker": "coder"}) in asked


def test_only_an_awaited_run_is_stopped_and_a_streamed_or_blocking_run_is_left_as_it_is():
    import types

    class Runner:
        @classmethod
        async def run(cls, starting_agent):
            return starting_agent

        @classmethod
        def run_streamed(cls, starting_agent):
            return starting_agent

    class Pregel:
        async def ainvoke(self, payload):
            return payload

        def invoke(self, payload):
            return payload

    agents_run = types.ModuleType(bootstrap.WORKER_RUNS[0][0])
    agents_run.Runner = Runner
    pregel = types.ModuleType(bootstrap.WORKER_RUNS[1][0])
    pregel.Pregel = Pregel
    streamed, blocking = Runner.__dict__["run_streamed"], Pregel.__dict__["invoke"]
    for module in (agents_run, pregel):
        bootstrap._stop_workers_in(module, {"Writer": "writer"})
    assert getattr(Runner.__dict__["run"].__func__, bootstrap._STOPS, False)
    assert getattr(Pregel.__dict__["ainvoke"], bootstrap._STOPS, False)
    # Not stopped at a deadline: the worker runs on, and is not listed as stopped.
    assert Runner.__dict__["run_streamed"] is streamed and Pregel.__dict__["invoke"] is blocking


def test_a_stopped_graph_worker_its_coordinator_does_not_catch_fails_the_agent_s_turn_as_the_agent_s(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from fi.alk.harness.hosted_scheduler import _CODE_DOMAIN
    from fi.alk.harness.job import FailureDomain

    answers = {"/worker_deadline": {"remaining": 0.01}, "/worker_stop": {"stop": True, "id": "s1"}}
    monkeypatch.setattr(bootstrap, "_post", lambda path, body: answers.get(path, {"kept": True}))

    async def ainvoke(self, seconds):
        await asyncio.sleep(seconds)
        return self.name

    worker = bootstrap.stop_at_deadline(ainvoke, "self", {"Coder": "coder"}, "LangGraph")

    async def coordinator(handles):
        try:
            return await worker(SimpleNamespace(name="Coder"), 5)
        except TimeoutError:
            if handles:
                return "answered without the coder"
            raise

    # A coordinator may handle the stop as any timeout; one that does not fails its turn, which the runner reports as
    # `target_agent_failed`: the agent's failure, since the deadline is a condition the scenario set.
    assert asyncio.run(coordinator(True)) == "answered without the coder"
    with pytest.raises(bootstrap.WorkerStopped):
        asyncio.run(coordinator(False))
    assert _CODE_DOMAIN["target_agent_failed"] is FailureDomain.AGENT


def test_a_tool_whose_approval_was_never_given_raises_the_world_s_refusal_not_a_timeout(monkeypatch):
    """The decorated tool, held by the door for an approval never given, tells the agent it was refused and why, so
    it does not read a timeout and retry."""
    door, _ = _door([{"action": "issue_refund", "mode": "approval_required", "approval": "approvals.change"}])
    monkeypatch.setattr(bootstrap, "_post", lambda path, body: door.begin(body["name"], body["arguments"]))
    ran = []

    held = bootstrap.door("issue_refund")(lambda order: ran.append(order))

    with pytest.raises(bootstrap.ToolRefused) as refused:
        held(7)
    assert not isinstance(refused.value, TimeoutError)
    assert "403" in str(refused.value) and "approv" in str(refused.value).lower()
    assert ran == []


def test_a_tool_whose_approval_cannot_be_read_fails_with_the_door_s_reason_not_a_timeout(monkeypatch):
    door, _ = _door([{"action": "issue_refund", "mode": "approval_required", "approval": "approvals.change"}])

    def unreadable(fault):
        raise RuntimeError("approvals table down")

    monkeypatch.setattr(door.door, "_approved", unreadable)
    monkeypatch.setattr(bootstrap, "_post", lambda path, body: door.begin(body["name"], body["arguments"]))

    with pytest.raises(bootstrap.ToolFailed):
        bootstrap.door("issue_refund")(lambda order: order)(7)


def test_a_timeout_fault_on_a_call_the_world_refused_still_reaches_the_agent_as_a_timeout(monkeypatch):
    """A timeout_after_commit whose run the world refused keeps the refused outcome in the log, but the agent's tool
    still raises the scenario's timeout, never a refusal."""
    decision = {"run": False, "mode": "timeout_after_commit", "outcome": "refused", "status": 504, "detail": "no",
                "delay_seconds": 0}
    monkeypatch.setattr(bootstrap, "_post", lambda path, body: decision)

    with pytest.raises(bootstrap.ToolTimedOut):
        bootstrap.door("issue_refund")(lambda order: order)(7)


def test_a_timeout_fault_on_a_write_the_world_refused_is_never_said_to_have_run_outside_the_door():
    """The door logged the refused call with the fault on it, so the notice says the world refused it, never that
    the agent made it in its own process."""
    from fi.alk.harness.call_runner import fault_notices
    from fi.alk.harness.world.runtime import Call
    from fi.alk.harness.world_door import Executed

    class _Refuses:
        def run(self, call):
            return Executed(422, None, error="unknown order")

    fault = {"action": "refunds.create", "mode": "timeout_after_commit", "on_call": 1, "delay_seconds": 0}
    log = MemoryLog()
    door = WorldDoor(_Refuses(), log, DictRoster({}), faults=lambda: [fault])
    door.enter(ToolCall(action="refunds.create", name="create", arguments={"order_id": "nope"}))
    [row] = log.rows()
    assert row["outcome"] == "refused" and row["fault"]

    [notice] = fault_notices([fault], log.rows(), [Call(name="create", arguments={}, ok=False)])

    assert "outside the world's door" not in notice["message"]
    assert "world refused that call" in notice["message"]


@pytest.mark.parametrize(
    ("raised", "faults"),
    [("UndefinedTable", []), ("OperationalError", None)],
    ids=["no faults table: no faults", "database down: unknown"],
)
def test_the_trial_s_faults_read_as_none_only_when_none_were_ever_set(monkeypatch, raised, faults):
    """No faults table means no faults were ever set; a database that cannot be read says nothing, so the door is told
    it cannot read them rather than that there are none."""
    import types

    from fi.alk.harness import tool_trace_proxy as proxy

    error = type(raised, (Exception,), {})

    def connect(*_args, **_kwargs):
        raise error("no")

    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=connect))
    monkeypatch.setattr(proxy, "DATABASE_URL", "postgresql://world")
    monkeypatch.setattr(proxy, "_FAULTS_CONNECTION", None)

    if faults is not None:
        assert proxy._trial_faults() == faults
    else:
        with pytest.raises(error):
            proxy._trial_faults()


def test_a_mark_for_several_calls_counts_each_of_them_once():
    """Three refunds, one recorded and two run while the door was out of reach, told in one mark of count 2: two
    calls are unrecorded, never four."""
    from fi.alk.harness.call_runner import evidence_notices
    from fi.alk.harness.world.runtime import Call
    from fi.alk.harness.world_door import DOOR_OUT_OF_REACH, EVIDENCE_INCOMPLETE

    log = [
        {"name": "issue_refund", "actor_id": "agent", "outcome": "committed"},
        {"name": "issue_refund", "actor_id": "agent", "outcome": "unrecorded", "error": DOOR_OUT_OF_REACH,
         "refusal_code": EVIDENCE_INCOMPLETE, "arguments": {"count": 2}},
    ]
    calls = [Call(name="issue_refund", arguments={}, ok=True) for _ in range(3)]

    [notice] = evidence_notices(log, calls, {"issue_refund"})

    assert notice["count"] == 2


def test_a_call_whose_flag_is_true_is_never_taken_for_the_lost_answer_of_a_call_sent_with_1():
    """`89` and `89.0` are one amount across two traces; `true` is never the number 1."""
    from fi.alk.harness.call_runner import one_call_per_lost_answer
    from fi.alk.harness.world.runtime import Call

    log = [{"name": "issue_refund", "actor_id": "agent", "outcome": "committed", "error": "response_lost",
            "arguments": {"order_id": "1043", "notify": 1, "amount": 89.0}}]
    other = Call(name="issue_refund", arguments={"order_id": "1043", "notify": True, "amount": 89}, ok=True)

    [kept] = one_call_per_lost_answer([other], log)

    assert not kept.answer_lost


@pytest.mark.parametrize("asynchronous", [False, True])
def test_a_tool_behind_the_door_keeps_hints_a_framework_can_read_from_a_copy_of_it(
    tmp_path, monkeypatch, asynchronous
) -> None:
    """An ADK tool (travel concierge's `memorize`) annotates `tool_context: ToolContext` under postponed annotations.
    ADK describes a tool by copying it with the wrapper's globals and reading its hints: before, a sub-agent holding
    such a tool failed every turn (`NameError: name 'ToolContext' is not defined`) once control passed to it, so its
    hand-off never ran."""
    import types
    import typing

    module = tmp_path / "concierge_tools.py"
    module.write_text(
        "from __future__ import annotations\n"
        "class ToolContext:\n    pass\n"
        + ("async " if asynchronous else "")
        + "def memorize(key: str, value: str, tool_context: ToolContext) -> dict:\n    return {'status': 'stored'}\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import concierge_tools

    held = bootstrap.door("memorize")(concierge_tools.memorize)
    copy = types.FunctionType(held.__code__, held.__globals__, held.__name__, held.__defaults__, held.__closure__)
    copy.__annotations__ = held.__annotations__
    assert typing.get_type_hints(copy)["tool_context"] is concierge_tools.ToolContext
    assert typing.get_type_hints(held)["key"] is str


def test_adk_describes_a_tool_behind_the_door_whose_context_is_a_postponed_annotation(tmp_path, monkeypatch) -> None:
    """The same, through ADK's own FunctionTool: the declaration it builds for the model."""
    adk_tools = pytest.importorskip("google.adk.tools")
    # The sandbox's ADK built declarations from the tool's type hints, not a JSON schema: take that path here too.
    monkeypatch.setenv("ADK_DISABLE_JSON_SCHEMA_FOR_FUNC_DECL", "1")
    module = tmp_path / "concierge_memory.py"
    module.write_text(
        "from __future__ import annotations\n"
        "from google.adk.tools import ToolContext\n"
        "def memorize(key: str, value: str, tool_context: ToolContext) -> dict:\n    return {'status': 'stored'}\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import concierge_memory

    held = bootstrap.door("memorize")(concierge_memory.memorize)
    declaration = adk_tools.FunctionTool(held)._get_declaration()
    assert declaration.name == "memorize"
    # The path the sandbox's ADK took: the tool copied without `tool_context`, its hints read from the copy.
    from google.adk.tools._automatic_function_calling_util import build_function_declaration

    built = build_function_declaration(func=held, ignore_params=["tool_context"])
    assert built.name == "memorize" and "tool_context" not in str(built)


def _minimal_in_process_plan():
    from fi.alk.harness.bundle_author_v2 import (
        EnvironmentPlanV2,
        ManagedProcess,
        SourceProcess,
        StartedCheck,
    )
    from fi.alk.harness.bundle_v2 import ManagedEngine, ProcessUser

    return EnvironmentPlanV2(
        packaging="source",
        processes=(
            ManagedProcess(
                name="world-db",
                engine=ManagedEngine.POSTGRES,
                version="16",
                user=ProcessUser.SVC_DATA,
            ),
            SourceProcess(
                name="agent",
                working_directory=".",
                run_command=["python3", "agent.py"],
                environment={
                    "ALK_TOOL_TRACE_BINDINGS": json.dumps(
                        [{"module": "aci", "symbol": "click", "tool": "click"}]
                    )
                },
                started_check=StartedCheck(port=True, timeout_seconds=60),
                user=ProcessUser.SVC_AGENT,
                depends_on=["world-db"],
            ),
        ),
        control_service="agent",
        capabilities={},
        readiness=(),
    )


def test_desktop_plan_skips_world_door_and_keeps_trace_bindings() -> None:
    from fi.alk.harness.bundle_author_v2 import WORLD_DOOR_PROCESS, with_in_process_door

    plan = _minimal_in_process_plan()
    entrypoints = [
        {"tool": "click", "mode": "import", "module": "aci", "callable": "click"}
    ]
    out = with_in_process_door(
        plan,
        entrypoints,
        "python",
        environment_needs=["desktop"],
    )
    names = {p.name for p in out.processes}
    assert WORLD_DOOR_PROCESS not in names
    agent = next(p for p in out.processes if p.name == "agent")
    assert "ALK_WORLD_DOOR_BINDINGS" not in agent.environment
    assert "ALK_WORLD_DOOR_URL" not in agent.environment
    assert "ALK_TOOL_TRACE_BINDINGS" in agent.environment


def test_plan_without_desktop_need_still_gets_world_door() -> None:
    from fi.alk.harness.bundle_author_v2 import WORLD_DOOR_PROCESS, with_in_process_door

    plan = _minimal_in_process_plan()
    entrypoints = [
        {"tool": "click", "mode": "import", "module": "aci", "callable": "click"}
    ]
    out = with_in_process_door(plan, entrypoints, "python")
    names = {p.name for p in out.processes}
    assert WORLD_DOOR_PROCESS in names
    agent = next(p for p in out.processes if p.name == "agent")
    assert "ALK_WORLD_DOOR_BINDINGS" in agent.environment
    assert "ALK_TOOL_TRACE_BINDINGS" in agent.environment


def test_a_class_bound_as_a_tool_is_left_as_it_is_so_its_classmethods_still_bind(
    tmp_path, monkeypatch
) -> None:
    """Live OpenHands regression: binding a class (FinishTool) must never wrap the class in a function,
    which copies raw classmethod descriptors onto the function and breaks FinishTool.create(state)."""
    import importlib
    import inspect

    module_name = "openhands_like_finish_tool"
    (tmp_path / f"{module_name}.py").write_text(
        "class FinishTool:\n"
        "    @classmethod\n"
        "    def create(cls, state):\n"
        "        return cls(state)\n"
        "    def __init__(self, state):\n"
        "        self.state = state\n"
        "\n"
        "def helper(value):\n"
        "    return value\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(bootstrap, "URL", "http://127.0.0.1:1")
    monkeypatch.setattr(bootstrap, "ROUTE", "")
    monkeypatch.setenv(
        "ALK_WORLD_DOOR_BINDINGS",
        json.dumps(
            [
                {"name": "finish", "module": module_name, "callable": "FinishTool"},
                {"name": "helper", "module": module_name, "callable": "helper"},
            ]
        ),
    )
    before_meta = list(sys.meta_path)
    try:
        assert bootstrap.install() is True
        mod = importlib.import_module(module_name)
        assert inspect.isclass(mod.FinishTool)
        instance = mod.FinishTool.create("ready")
        assert isinstance(instance, mod.FinishTool)
        assert instance.state == "ready"

        class SubFinish(mod.FinishTool):
            pass

        assert isinstance(SubFinish.create("sub"), SubFinish)
        assert bootstrap.door("finish")(mod.FinishTool) is mod.FinishTool
        assert getattr(mod.helper, "__alk_world_door__", False) is True
    finally:
        sys.meta_path[:] = before_meta
        sys.modules.pop(module_name, None)


def test_a_classmethod_or_staticmethod_wrapped_by_attribute_keeps_its_kind(monkeypatch) -> None:
    import types

    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        bootstrap,
        "_post",
        lambda path, body: seen.append((path, body)) or {"run": True, "id": "c1"},
    )
    monkeypatch.setattr(bootstrap, "ROUTE", "")

    class Tools:
        @staticmethod
        def s(x):
            return x + 1

        @classmethod
        def c(cls, x):
            return (cls, x)

        def i(self, x):
            return (type(self), x)

    class Sub(Tools):
        pass

    mod = types.ModuleType("attr_descriptor_tools")
    mod.Tools = Tools
    reached = bootstrap._patch_attributes(
        mod,
        {"Tools.s": "static_tool", "Tools.c": "class_tool", "Tools.i": "inst_tool"},
    )
    assert reached == {"Tools.s", "Tools.c", "Tools.i"}
    assert isinstance(Tools.__dict__["s"], staticmethod)
    assert isinstance(Tools.__dict__["c"], classmethod)
    assert Tools.s(1) == 2
    assert Tools().s(2) == 3
    assert Tools().c(3) == (Tools, 3)
    assert Sub.c(4) == (Sub, 4)
    assert Tools().i(5) == (Tools, 5)
    begins = [body for path, body in seen if path == "/begin"]
    assert [b["name"] for b in begins] == [
        "static_tool",
        "static_tool",
        "class_tool",
        "class_tool",
        "inst_tool",
    ]
    assert all("self" not in b["arguments"] and "cls" not in b["arguments"] for b in begins)


def test_a_module_attribute_given_by_its_getattr_is_still_wrapped(monkeypatch) -> None:
    import types

    monkeypatch.setattr(bootstrap, "ROUTE", "")
    mod = types.ModuleType("lazy_attr_tools")

    def real_tool(x):
        return x * 2

    mod.__getattr__ = lambda name: real_tool if name == "lazy_tool" else (_ for _ in ()).throw(AttributeError(name))
    reached = bootstrap._patch_attributes(mod, {"lazy_tool": "lazy_tool"})
    assert reached == {"lazy_tool"}
    assert getattr(mod.lazy_tool, "__alk_world_door__", False) is True


def _fake_door_post(monkeypatch):
    sent = []

    def post(path, body):
        sent.append((path, body))
        if path == "/begin":
            return {"run": True, "id": "c1"}
        return {"lost": False}

    monkeypatch.setattr(bootstrap, "_post", post)
    return sent


def test_pydantic_model_method_tool_wraps_through_real_import(tmp_path, monkeypatch):
    (tmp_path / "pydantic_agent_tools.py").write_text(
        "from pydantic import BaseModel\n\n"
        "class Search(BaseModel):\n"
        "    name: str = 'web_search'\n"
        "    def invoke(self, query: str) -> str:\n"
        "        return f'results:{query}'\n\n"
        "web_search = Search()\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(bootstrap, "URL", "http://127.0.0.1:1")
    monkeypatch.setenv(
        "ALK_WORLD_DOOR_BINDINGS",
        json.dumps([{"name": "web_search", "module": "pydantic_agent_tools", "callable": "web_search.invoke"}]),
    )
    before = list(sys.meta_path)
    try:
        assert bootstrap.install() is True
        import pydantic_agent_tools

        assert getattr(pydantic_agent_tools.web_search.invoke, "__alk_world_door__", False)
    finally:
        sys.meta_path[:] = before
        sys.modules.pop("pydantic_agent_tools", None)


def test_patch_attributes_wraps_pydantic_model_method_without_mutating_schema(monkeypatch):
    import types
    from pydantic import BaseModel

    class Search(BaseModel):
        name: str = "web_search"

        def invoke(self, query: str) -> str:
            return f"results:{query}"

    sent = _fake_door_post(monkeypatch)
    mod = types.ModuleType("agent")
    mod.web_search = Search()
    bootstrap._patch_attributes(mod, {"web_search.invoke": "web_search"})

    assert mod.web_search.invoke("q") == "results:q"
    assert sent[0] == ("/begin", {"name": "web_search", "arguments": {"query": "q"}})
    assert mod.web_search.model_dump() == {"name": "web_search"}
    assert json.loads(mod.web_search.model_dump_json()) == {"name": "web_search"}
    assert "invoke" not in repr(mod.web_search)
    assert mod.web_search == Search()
    assert not getattr(Search().invoke, "__alk_world_door__", False)

    # Re-patching is idempotent: one /begin per call, never double-wrapped.
    bootstrap._patch_attributes(mod, {"web_search.invoke": "web_search"})
    sent.clear()
    assert mod.web_search.invoke("q2") == "results:q2"
    assert [path for path, _ in sent] == ["/begin", "/end"]


def test_patch_attributes_wraps_frozen_pydantic_model_and_preserves_hash(monkeypatch):
    import types
    from pydantic import BaseModel, ConfigDict

    class FrozenSearch(BaseModel):
        model_config = ConfigDict(frozen=True)
        name: str = "web_search"

        def invoke(self, query: str) -> str:
            return f"frozen:{query}"

    sent = _fake_door_post(monkeypatch)
    mod = types.ModuleType("agent")
    mod.web_search = FrozenSearch()
    bootstrap._patch_attributes(mod, {"web_search.invoke": "web_search"})

    assert mod.web_search.invoke("q") == "frozen:q"
    assert sent[0] == ("/begin", {"name": "web_search", "arguments": {"query": "q"}})
    assert hash(mod.web_search) == hash(FrozenSearch())


def test_patch_attributes_wraps_async_method_on_pydantic_model(monkeypatch):
    import asyncio
    import inspect
    import types
    from pydantic import BaseModel

    class AsyncSearch(BaseModel):
        name: str = "web_search"

        async def ainvoke(self, query: str) -> str:
            return f"async:{query}"

    sent = _fake_door_post(monkeypatch)
    mod = types.ModuleType("agent")
    mod.web_search = AsyncSearch()
    bootstrap._patch_attributes(mod, {"web_search.ainvoke": "web_search"})

    assert inspect.iscoroutinefunction(mod.web_search.ainvoke)
    assert asyncio.run(mod.web_search.ainvoke("q")) == "async:q"
    assert sent[0] == ("/begin", {"name": "web_search", "arguments": {"query": "q"}})


def test_patch_attributes_wraps_frozen_dataclass_method(monkeypatch):
    import types
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class FrozenTool:
        name: str = "calc"

        def invoke(self, expr: str) -> str:
            return f"val:{expr}"

    sent = _fake_door_post(monkeypatch)
    mod = types.ModuleType("agent")
    mod.calc = FrozenTool()
    bootstrap._patch_attributes(mod, {"calc.invoke": "calc"})

    assert mod.calc.invoke("1+1") == "val:1+1"
    assert sent[0] == ("/begin", {"name": "calc", "arguments": {"expr": "1+1"}})


def test_patch_attributes_handles_refusing_and_custom_setattr_objects(monkeypatch):
    import types

    class SlottedRefuser:
        __slots__ = ()

        def __setattr__(self, name, value):
            raise ValueError(f"cannot set {name}")

        def run(self, x: str) -> str:
            return f"slot:{x}"

    class DictCustomSetattr:
        def __setattr__(self, name, value):
            raise ValueError(f"cannot set {name}")

        def run(self, x: str) -> str:
            return f"dict:{x}"

    class Plain:
        def run(self, x: str) -> str:
            return f"plain:{x}"

    sent = _fake_door_post(monkeypatch)
    mod = types.ModuleType("agent")
    mod.slotted = SlottedRefuser()
    mod.custom = DictCustomSetattr()
    mod.plain = Plain()
    bootstrap._patch_attributes(
        mod,
        {
            "slotted.run": "slotted_tool",
            "custom.run": "custom_tool",
            "plain.run": "plain_tool",
        },
    )

    assert not getattr(mod.slotted.run, "__alk_world_door__", False)
    assert mod.slotted.run("a") == "slot:a"
    assert getattr(mod.custom.run, "__alk_world_door__", False)
    assert mod.custom.run("b") == "dict:b"
    assert getattr(mod.plain.run, "__alk_world_door__", False)
    assert mod.plain.run("c") == "plain:c"
    begin_names = [body["name"] for path, body in sent if path == "/begin"]
    assert begin_names == ["custom_tool", "plain_tool"]


def test_patch_attributes_skips_wrapping_typeerror_without_breaking_later_targets(monkeypatch):
    import types

    class BadQualnameCallable:
        def __init__(self) -> None:
            self.__name__ = "bad"
            self.__qualname__ = 123  # type: ignore[assignment]

        def __call__(self, x: str) -> str:
            return f"bad:{x}"

    def good(x: str) -> str:
        return f"good:{x}"

    sent = _fake_door_post(monkeypatch)
    mod = types.ModuleType("agent")
    mod.bad = BadQualnameCallable()
    mod.good = good
    bootstrap._patch_attributes(mod, {"bad": "bad_tool", "good": "good_tool"})

    assert not getattr(mod.bad, "__alk_world_door__", False)
    assert getattr(mod.good, "__alk_world_door__", False)
    assert mod.good("ok") == "good:ok"
    assert [body["name"] for path, body in sent if path == "/begin"] == ["good_tool"]


def test_patch_attributes_wraps_langchain_basetool_invoke_and_run(monkeypatch):
    import asyncio
    import types

    lc_tools = pytest.importorskip("langchain_core.tools")

    class DemoSearch(lc_tools.BaseTool):
        name: str = "web_search"
        description: str = "Demo search"

        def _run(self, query: str) -> str:
            return f"found:{query}"

    sent = _fake_door_post(monkeypatch)
    mod = types.ModuleType("agent")
    mod.search_invoke = DemoSearch()
    mod.search_run = DemoSearch()
    bootstrap._patch_attributes(
        mod,
        {
            "search_invoke.invoke": "web_search_invoke",
            "search_run._run": "web_search_run",
        },
    )

    assert mod.search_invoke.invoke({"query": "q"}) == "found:q"
    assert any(
        path == "/begin" and body["name"] == "web_search_invoke" for path, body in sent
    )

    sent.clear()
    assert mod.search_run.invoke({"query": "sync"}) == "found:sync"
    assert asyncio.run(mod.search_run.ainvoke({"query": "async"})) == "found:async"
    run_begins = [
        body["name"] for path, body in sent if path == "/begin"
    ]
    assert run_begins == ["web_search_run", "web_search_run"]


def test_patch_attributes_skips_pydantic_v1_model_without_leaking_into_fields(monkeypatch):
    import types

    pydantic_v1 = pytest.importorskip("pydantic.v1")

    class LegacySearch(pydantic_v1.BaseModel):
        name: str = "web_search"

        def run(self, query: str) -> str:
            return f"v1:{query}"

    class Plain:
        def run(self, query: str) -> str:
            return f"plain:{query}"

    sent = _fake_door_post(monkeypatch)
    mod = types.ModuleType("agent")
    mod.legacy = LegacySearch()
    mod.plain = Plain()
    bootstrap._patch_attributes(
        mod,
        {
            "legacy.run": "legacy_tool",
            "plain.run": "plain_tool",
        },
    )

    assert not getattr(mod.legacy.run, "__alk_world_door__", False)
    assert mod.legacy.run("q") == "v1:q"
    assert mod.legacy.dict() == {"name": "web_search"}
    assert json.loads(mod.legacy.json()) == {"name": "web_search"}
    assert "run" not in repr(mod.legacy)
    assert mod.legacy == LegacySearch()

    assert getattr(mod.plain.run, "__alk_world_door__", False)
    assert mod.plain.run("q") == "plain:q"
    assert [body["name"] for path, body in sent if path == "/begin"] == ["plain_tool"]


def test_tools_left_off_the_door_for_sharing_a_callable_are_not_planned_onto_a_stdio_server(tmp_path):
    """Two tools one factory builds are left off the door, but they are still the agent's own. The stdio planner
    must not also hand them to the agent's only `.mcp.json` server, or the agent sees each name twice and the
    model API refuses its tool list ("Tool names must be unique")."""
    from fi.alk.harness.bundle_author_v2 import in_process_door_bindings, unstartable_stdio_servers

    folder = tmp_path / "agent"
    folder.mkdir()
    (folder / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"slack": {"command": "npx", "args": ["-y", "some-slack-server"]}}}),
        encoding="utf-8",
    )
    contract = {
        "tools": [{"name": "describe_schema"}, {"name": "run_sql"}, {"name": "slack_post_message"}],
        "tool_entrypoints": [
            {"tool": "describe_schema", "mode": "construct", "module": "agent.graph", "callable": "invoke",
             "factory": "from agent.graph import make_db_tools; return make_db_tools()[0]"},
            {"tool": "run_sql", "mode": "construct", "module": "agent.graph", "callable": "invoke",
             "factory": "from agent.graph import make_db_tools; return make_db_tools()[1]"},
        ],
        "dependencies": [{"engine": "mcp", "used_by": ["slack_post_message"]}],
    }
    assert in_process_door_bindings(contract["tool_entrypoints"]) == []

    plan, servers, _bound = unstartable_stdio_servers(folder, ["python", "-m", "agent.server"], ".", contract, "python")

    assert plan is not None
    offered = {tool for mapped in servers.values() for tool in mapped.values()}
    assert "slack_post_message" in offered
    assert not offered & {"describe_schema", "run_sql"}


def _serve_in_process_door(monkeypatch, faults=()):
    import threading
    from http.server import ThreadingHTTPServer

    door, log = _door(faults)
    monkeypatch.setattr(in_process_door, "_DOOR", door)
    server = ThreadingHTTPServer(("127.0.0.1", 0), in_process_door.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}", log


def test_js_in_process_door_records_async_and_sync_tool_calls_live(
    tmp_path, monkeypatch
):
    import os
    import shutil
    import subprocess

    from fi.alk.harness.in_process_door_js import write_js_door_preload

    node = shutil.which("node")
    assert node is not None, "node is required for JS in-process door tests"

    server, door_url, log = _serve_in_process_door(monkeypatch)
    try:
        tools_js = tmp_path / "tools.cjs"
        tools_js.write_text(
            "async function issueRefund(args) {\n"
            "  return { refund_id: 'RF-' + args.order_id, amount: args.amount };\n"
            "}\n"
            "function lookupOrder(args) {\n"
            "  return { order_id: args.order_id, status: 'paid' };\n"
            "}\n"
            "function* streamSteps() { yield 'a'; yield 'b'; }\n"
            "module.exports = { issueRefund, lookupOrder, streamSteps };\n",
            encoding="utf-8",
        )
        agent_js = tmp_path / "agent.cjs"
        agent_js.write_text(
            "const tools = require('./tools.cjs');\n"
            "(async () => {\n"
            "  const r1 = await tools.issueRefund({ order_id: '1043', amount: 42 });\n"
            "  const r2 = tools.lookupOrder({ order_id: '1043' });\n"
            "  const streamed = Array.from(tools.streamSteps());\n"
            "  const wrapped = Boolean(tools.issueRefund.__alk_world_door__);\n"
            "  process.stdout.write(JSON.stringify({ r1, r2, streamed, wrapped }));\n"
            "})().catch((err) => { console.error(err); process.exit(1); });\n",
            encoding="utf-8",
        )
        mark = tmp_path / "door.mark"
        door_env = write_js_door_preload(
            tmp_path / "preload",
            [
                {"module": str(tools_js), "export": "issueRefund", "tool": "issue_refund"},
                {"module": str(tools_js), "export": "lookupOrder", "tool": "lookup_order"},
                {"module": str(tools_js), "export": "streamSteps", "tool": "stream_steps"},
            ],
            door_url=door_url,
            mark_path=mark,
        )
        proc = subprocess.run(
            [node, str(agent_js)],
            cwd=str(tmp_path),
            env={**os.environ, **door_env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["r1"] == {"refund_id": "RF-1043", "amount": 42}
        assert out["r2"] == {"order_id": "1043", "status": "paid"}
        assert out["streamed"] == ["a", "b"]
        assert out["wrapped"] is True
        assert mark.is_file()

        rows = log.rows()
        assert [(r["name"], r["outcome"], r["result"], r["actor_id"]) for r in rows] == [
            ("issue_refund", "committed", {"refund_id": "RF-1043", "amount": 42}, "agent"),
            ("lookup_order", "committed", {"order_id": "1043", "status": "paid"}, "agent"),
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_js_in_process_door_enforces_faults_lost_answers_and_errors_live(
    tmp_path, monkeypatch
):
    import os
    import shutil
    import subprocess

    from fi.alk.harness.in_process_door_js import write_js_door_preload

    node = shutil.which("node")
    assert node is not None, "node is required for JS in-process door tests"

    faults = [
        {"action": "issue_refund", "mode": "unavailable", "on_call": 1},
        {
            "action": "issue_refund",
            "mode": "timeout_after_commit",
            "on_call": 2,
            "delay_seconds": 0,
        },
    ]
    server, door_url, log = _serve_in_process_door(monkeypatch, faults=faults)
    try:
        tools_js = tmp_path / "tools.cjs"
        tools_js.write_text(
            "let calls = 0;\n"
            "async function issueRefund(args) {\n"
            "  calls += 1;\n"
            "  if (args.fail) throw new Error('card declined');\n"
            "  return { refund_id: 'RF-' + calls };\n"
            "}\n"
            "module.exports = { issueRefund, getCalls: () => calls };\n",
            encoding="utf-8",
        )
        agent_js = tmp_path / "agent.cjs"
        agent_js.write_text(
            "const tools = require('./tools.cjs');\n"
            "(async () => {\n"
            "  const errs = [];\n"
            "  for (const args of [{ order: 1 }, { order: 2 }, { order: 3, fail: true }]) {\n"
            "    try {\n"
            "      await tools.issueRefund(args);\n"
            "      errs.push('ok');\n"
            "    } catch (e) {\n"
            "      errs.push(e.name + ':' + e.message);\n"
            "    }\n"
            "  }\n"
            "  process.stdout.write(JSON.stringify({ errs, calls: tools.getCalls() }));\n"
            "})().catch((err) => { console.error(err); process.exit(1); });\n",
            encoding="utf-8",
        )
        door_env = write_js_door_preload(
            tmp_path / "preload",
            [{"module": str(tools_js), "export": "issueRefund", "tool": "issue_refund"}],
            door_url=door_url,
        )
        proc = subprocess.run(
            [node, str(agent_js)],
            cwd=str(tmp_path),
            env={**os.environ, **door_env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        # Call 1 held (unavailable) never ran; call 2 ran then timed out; call 3 threw.
        assert out["calls"] == 2
        assert out["errs"][0].startswith("ToolUnavailable:")
        assert out["errs"][1].startswith("ToolTimedOut:")
        assert "card declined" in out["errs"][2]

        rows = log.rows()
        assert len(rows) == 3
        assert rows[0]["outcome"] == "faulted"
        assert (rows[1]["outcome"], rows[1]["error"]) == ("committed", "response_lost")
        assert (rows[2]["outcome"], rows[2]["error"]) == (
            "refused",
            "Error: card declined",
        )
    finally:
        server.shutdown()
        server.server_close()


def test_js_in_process_door_handles_getter_only_frozen_exports_route_refusal_and_fail_closed(
    tmp_path, monkeypatch
):
    import os
    import shutil
    import subprocess

    from fi.alk.harness.in_process_door_js import (
        JS_DOOR_FAIL_CLOSED_ENV,
        write_js_door_preload,
    )

    node = shutil.which("node")
    assert node is not None, "node is required for JS in-process door tests"

    server, door_url, log = _serve_in_process_door(monkeypatch)
    try:
        # 1. Non-configurable getter-only exports (exact esbuild/tsup __export & tsc shape)
        #    -> wrapped via replacement object + Module._cache update, both bindings recorded.
        getter_mod = tmp_path / "esbuild_tools.cjs"
        getter_mod.write_text(
            "function doRefund(a) { return { ok: true, id: a.id }; }\n"
            "function lookupOrder(a) { return { found: a.id }; }\n"
            "Object.defineProperty(module.exports, '__esModule', { value: true });\n"
            "Object.defineProperty(module.exports, 'doRefund', {\n"
            "  enumerable: true,\n"
            "  get: () => doRefund,\n"
            "});\n"
            "Object.defineProperty(module.exports, 'lookupOrder', {\n"
            "  enumerable: true,\n"
            "  get: () => lookupOrder,\n"
            "});\n",
            encoding="utf-8",
        )
        # 2. Frozen module.exports -> also wrapped via replacement object + cache update.
        frozen_mod = tmp_path / "frozen_tools.cjs"
        frozen_mod.write_text(
            "module.exports = Object.freeze({ lockedOp: (a) => ({ kept: a.x }) });\n",
            encoding="utf-8",
        )
        # 2b. Frozen callable export (function with bound property) -> clone preserves
        #     callability, name/length, sibling properties, and wraps bound property.
        frozen_fn_mod = tmp_path / "frozen_fn_tools.cjs"
        frozen_fn_mod.write_text(
            "function api(x) { return { base: x }; }\n"
            "module.exports = Object.freeze(\n"
            "  Object.assign(api, { op: (a) => ({ keptFn: a.n }), label: 'v1' })\n"
            ");\n",
            encoding="utf-8",
        )
        agent_normal = tmp_path / "agent_normal.cjs"
        agent_normal.write_text(
            "const g1 = require('./esbuild_tools.cjs');\n"
            "const g2 = require('./esbuild_tools.cjs');\n"
            "const f1 = require('./frozen_tools.cjs');\n"
            "const f2 = require('./frozen_tools.cjs');\n"
            "const c1 = require('./frozen_fn_tools.cjs');\n"
            "const c2 = require('./frozen_fn_tools.cjs');\n"
            "const r1 = g1.doRefund({ id: 'G1' });\n"
            "const r2 = g2.lookupOrder({ id: 'G2' });\n"
            "const r3 = f1.lockedOp({ x: 9 });\n"
            "const r4 = c1(5);\n"
            "const r5 = c1.op({ n: 7 });\n"
            "process.stdout.write(JSON.stringify({\n"
            "  r1, r2, r3, r4, r5,\n"
            "  sameGetter: g1 === g2,\n"
            "  sameFrozen: f1 === f2,\n"
            "  sameFrozenFn: c1 === c2,\n"
            "  frozenFnName: c1.name,\n"
            "  frozenFnLength: c1.length,\n"
            "  frozenFnLabel: c1.label,\n"
            "  esModule: g1.__esModule,\n"
            "  unreached: Array.from(globalThis.__alk_world_door_unreached__),\n"
            "}));\n",
            encoding="utf-8",
        )
        mark_normal = tmp_path / "normal.mark"
        env_normal = write_js_door_preload(
            tmp_path / "preload with spaces",
            [
                {"module": str(getter_mod), "export": "doRefund", "tool": "do_refund"},
                {"module": str(getter_mod), "export": "lookupOrder", "tool": "lookup_order"},
                {"module": str(frozen_mod), "export": "lockedOp", "tool": "locked_op"},
                {"module": str(frozen_mod), "export": "missingExport", "tool": "missing_op"},
                {"module": str(frozen_fn_mod), "export": "op", "tool": "frozen_fn_op"},
            ],
            door_url=door_url,
            mark_path=mark_normal,
        )
        assert "ALK_WORLD_DOOR_ROUTE" not in env_normal
        assert JS_DOOR_FAIL_CLOSED_ENV not in env_normal
        proc = subprocess.run(
            [node, str(agent_normal)],
            cwd=str(tmp_path),
            env={**os.environ, **env_normal},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["r1"] == {"ok": True, "id": "G1"}
        assert out["r2"] == {"found": "G2"}
        assert out["r3"] == {"kept": 9}
        assert out["r4"] == {"base": 5}
        assert out["r5"] == {"keptFn": 7}
        assert out["sameGetter"] is True
        assert out["sameFrozen"] is True
        assert out["sameFrozenFn"] is True
        assert out["frozenFnName"] == "api"
        assert out["frozenFnLength"] == 1
        assert out["frozenFnLabel"] == "v1"
        assert out["esModule"] is True
        assert out["unreached"] == ["missing_op"]
        assert mark_normal.is_file()
        assert [r["name"] for r in log.rows()] == [
            "do_refund",
            "lookup_order",
            "locked_op",
            "frozen_fn_op",
        ]

        # 3. Fail-closed mode (dedicated ALK_WORLD_DOOR_JS_FAIL_CLOSED env var) refuses
        #    a mistyped/missing export and does NOT write the mark file even when an
        #    earlier binding on the same module succeeded.
        agent_missing = tmp_path / "agent_missing.cjs"
        agent_missing.write_text("require('./frozen_tools.cjs');\n", encoding="utf-8")
        mark_fc = tmp_path / "fail_closed.mark"
        env_fc = write_js_door_preload(
            tmp_path / "preload fail closed",
            [
                {"module": str(frozen_mod), "export": "lockedOp", "tool": "locked_op"},
                {"module": str(frozen_mod), "export": "mistypedName", "tool": "mistyped_op"},
            ],
            door_url=door_url,
            mark_path=mark_fc,
            fail_closed=True,
        )
        assert env_fc.get(JS_DOOR_FAIL_CLOSED_ENV) == "1"
        assert "ALK_WORLD_DOOR_ROUTE" not in env_fc
        proc_fc = subprocess.run(
            [node, str(agent_missing)],
            cwd=str(tmp_path),
            env={**os.environ, **env_fc},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc_fc.returncode != 0
        assert "ToolUnavailable" in proc_fc.stderr
        assert not mark_fc.exists()

        # 4. ALK_WORLD_DOOR_ROUTE=mcp is refused immediately (even with empty bindings)
        #    and never writes the mark file.
        mark_route = tmp_path / "route.mark"
        env_empty = write_js_door_preload(
            tmp_path / "preload route",
            [],
            door_url=door_url,
            mark_path=mark_route,
        )
        proc_route = subprocess.run(
            [node, "-e", "process.stdout.write('should-not-run')"],
            cwd=str(tmp_path),
            env={**os.environ, **env_empty, "ALK_WORLD_DOOR_ROUTE": "mcp"},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc_route.returncode != 0
        assert "ALK_WORLD_DOOR_ROUTE" in proc_route.stderr
        assert proc_route.stdout == ""
        assert not mark_route.exists()

        # 5. Empty bindings or empty door_url never write the mark file.
        mark_empty = tmp_path / "empty.mark"
        env_no_bindings = write_js_door_preload(
            tmp_path / "preload empty",
            [],
            door_url=door_url,
            mark_path=mark_empty,
        )
        proc_empty = subprocess.run(
            [node, "-e", "process.stdout.write('ok')"],
            cwd=str(tmp_path),
            env={**os.environ, **env_no_bindings},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc_empty.returncode == 0, proc_empty.stderr
        assert not mark_empty.exists()

        mark_no_url = tmp_path / "no_url.mark"
        env_no_url = write_js_door_preload(
            tmp_path / "preload no url",
            [{"module": str(frozen_mod), "export": "lockedOp", "tool": "locked_op"}],
            door_url="",
            mark_path=mark_no_url,
        )
        proc_no_url = subprocess.run(
            [node, str(agent_missing)],
            cwd=str(tmp_path),
            env={**os.environ, **env_no_url},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc_no_url.returncode == 0, proc_no_url.stderr
        assert not mark_no_url.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_js_in_process_door_preserves_node_options_thenable_dotted_direct_and_metadata(
    tmp_path, monkeypatch
):
    import os
    import shutil
    import subprocess

    from fi.alk.harness.in_process_door_js import write_js_door_preload

    node = shutil.which("node")
    assert node is not None, "node is required for JS in-process door tests"

    monkeypatch.setenv("NODE_OPTIONS", "--no-warnings")
    server, door_url, log = _serve_in_process_door(monkeypatch)
    try:
        # Dotted export + dual sync/thenable fn + transpiled async fn + class export + metadata
        mod_a = tmp_path / "mod_a.cjs"
        mod_a.write_text(
            "const __awaiter = (thisArg, _args, _P, gen) => new Promise((resolve, reject) => {\n"
            "  const g = gen.call(thisArg);\n"
            "  const step = (v) => {\n"
            "    try { const r = g.next(v); r.done ? resolve(r.value) : Promise.resolve(r.value).then(step, reject); }\n"
            "    catch (e) { reject(e); }\n"
            "  };\n"
            "  step();\n"
            "});\n"
            "class Client { constructor(id) { this.id = id; } }\n"
            "function thenableTool(client, tag) {\n"
            "  if (tag === 'sync') return 77;\n"
            "  return Promise.resolve({ tag, seen: client.id });\n"
            "}\n"
            "thenableTool.description = 'Handles refunds';\n"
            "thenableTool.schema = { type: 'object' };\n"
            "function transpiledAsyncTool(orderId) {\n"
            "  return __awaiter(this, void 0, void 0, function* () {\n"
            "    return { orderId, mode: 'transpiled' };\n"
            "  });\n"
            "}\n"
            "function _asyncToGenerator(fn) {\n"
            "  return function () {\n"
            "    const g = fn.apply(this, arguments);\n"
            "    return new Promise((resolve, reject) => {\n"
            "      const step = (v) => {\n"
            "        try { const r = g.next(v); r.done ? resolve(r.value) : Promise.resolve(r.value).then(step, reject); }\n"
            "        catch (e) { reject(e); }\n"
            "      };\n"
            "      step();\n"
            "    });\n"
            "  };\n"
            "}\n"
            "function babelAsyncTool({ code }) {\n"
            "  return _asyncToGenerator(function* () {\n"
            "    return { code, mode: 'babel' };\n"
            "  }).apply(this, arguments);\n"
            "}\n"
            "function countTools(ids) {\n"
            "  ids.forEach((id) => __awaiter(this, void 0, void 0, function* () { return id; }));\n"
            "  return ids.length;\n"
            "}\n"
            "function syncWithAsyncDefault(\n"
            "  cb = () => { return __awaiter(this, void 0, void 0, function* () { return 0; }); }\n"
            ") {\n"
            "  return typeof cb === 'function' ? 41 : 0;\n"
            "}\n"
            "module.exports = {\n"
            "  Client,\n"
            "  api: {\n"
            "    nested: {\n"
            "      thenableTool,\n"
            "      transpiledAsyncTool,\n"
            "      babelAsyncTool,\n"
            "      countTools,\n"
            "      syncWithAsyncDefault,\n"
            "    },\n"
            "  },\n"
            "};\n",
            encoding="utf-8",
        )
        # Direct function export (module.exports = fn)
        mod_direct = tmp_path / "direct_tool.cjs"
        mod_direct.write_text(
            "module.exports = function directAction(x) { return { doubled: x * 2 }; };\n",
            encoding="utf-8",
        )
        agent_js = tmp_path / "agent.cjs"
        agent_js.write_text(
            "const cp = require('node:child_process');\n"
            "const a = require('./mod_a.cjs');\n"
            "const d1 = require('./direct_tool.cjs');\n"
            "const d2 = require('./direct_tool.cjs');\n"
            "(async () => {\n"
            "  const c = new a.Client('c-1');\n"
            "  const r1 = await a.api.nested.thenableTool(c, 'first');\n"
            "  const r2Sync = a.api.nested.thenableTool(c, 'sync');\n"
            "  const r3 = d2(21);\n"
            "  let spawnCount = 0;\n"
            "  const origSpawnSync = cp.spawnSync;\n"
            "  cp.spawnSync = (...args) => { spawnCount += 1; return origSpawnSync.apply(cp, args); };\n"
            "  const r4 = await a.api.nested.transpiledAsyncTool('ORD-9');\n"
            "  const r5 = await a.api.nested.babelAsyncTool({ code: 'B-1' });\n"
            "  cp.spawnSync = origSpawnSync;\n"
            "  const countPlusOne = a.api.nested.countTools(['a', 'b']) + 1;\n"
            "  const syncDefaultVal = a.api.nested.syncWithAsyncDefault();\n"
            "  process.stdout.write(JSON.stringify({\n"
            "    r1, r2Sync, r2SyncType: typeof r2Sync, r3, r4, r5,\n"
            "    countPlusOne, countType: typeof countPlusOne,\n"
            "    syncDefaultVal, syncDefaultType: typeof syncDefaultVal,\n"
            "    transpiledSpawnCount: spawnCount,\n"
            "    sameDirect: d1 === d2,\n"
            "    classWrapped: Boolean(a.Client.__alk_world_door__),\n"
            "    fnName: a.api.nested.thenableTool.name,\n"
            "    fnLength: a.api.nested.thenableTool.length,\n"
            "    fnDesc: a.api.nested.thenableTool.description,\n"
            "    fnSchema: a.api.nested.thenableTool.schema,\n"
            "  }));\n"
            "})().catch((err) => { console.error(err); process.exit(1); });\n",
            encoding="utf-8",
        )
        mark_unused = tmp_path / "unused.mark"
        env_unused = write_js_door_preload(
            tmp_path / "preload dir",
            [{"module": str(mod_a), "export": "api.nested.thenableTool", "tool": "thenable_tool"}],
            door_url=door_url,
            mark_path=mark_unused,
        )
        assert "--no-warnings" in env_unused["NODE_OPTIONS"]
        assert '--require="' in env_unused["NODE_OPTIONS"]
        # Mark must NOT be written when bound module is never loaded.
        noop = subprocess.run(
            [node, "-e", "process.stdout.write('ok')"],
            cwd=str(tmp_path),
            env={**os.environ, **env_unused},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert noop.returncode == 0, noop.stderr
        assert not mark_unused.exists()

        env_full = write_js_door_preload(
            tmp_path / "preload dir",
            [
                {"module": str(mod_a), "export": "api.nested.thenableTool", "tool": "thenable_tool"},
                {
                    "module": str(mod_a),
                    "export": "api.nested.transpiledAsyncTool",
                    "tool": "transpiled_async_tool",
                },
                {
                    "module": str(mod_a),
                    "export": "api.nested.babelAsyncTool",
                    "tool": "babel_async_tool",
                },
                {
                    "module": str(mod_a),
                    "export": "api.nested.countTools",
                    "tool": "count_tools",
                },
                {
                    "module": str(mod_a),
                    "export": "api.nested.syncWithAsyncDefault",
                    "tool": "sync_with_async_default",
                },
                {"module": str(mod_a), "export": "Client", "tool": "client_ctor"},
                {"module": str(mod_direct), "export": "", "tool": "direct_action"},
            ],
            door_url=door_url,
        )
        proc = subprocess.run(
            [node, str(agent_js)],
            cwd=str(tmp_path),
            env={**os.environ, **env_full},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["r1"] == {"tag": "first", "seen": "c-1"}
        # Second call returns a plain sync number (not latched to Promise).
        assert out["r2Sync"] == 77
        assert out["r2SyncType"] == "number"
        assert out["r3"] == {"doubled": 42}
        assert out["r4"] == {"orderId": "ORD-9", "mode": "transpiled"}
        assert out["r5"] == {"code": "B-1", "mode": "babel"}
        # Sync functions with nested transpiled async callbacks/defaults stay sync.
        assert out["countPlusOne"] == 3
        assert out["countType"] == "number"
        assert out["syncDefaultVal"] == 41
        assert out["syncDefaultType"] == "number"
        # Top-level transpiled async (__awaiter / _asyncToGenerator) runs async.
        assert out["transpiledSpawnCount"] == 0
        assert out["sameDirect"] is True
        assert out["classWrapped"] is False
        assert out["fnName"] == "thenableTool"
        assert out["fnLength"] == 2
        assert out["fnDesc"] == "Handles refunds"
        assert out["fnSchema"] == {"type": "object"}

        rows = log.rows()
        assert [r["name"] for r in rows] == [
            "thenable_tool",
            "thenable_tool",
            "direct_action",
            "transpiled_async_tool",
            "babel_async_tool",
            "count_tools",
            "sync_with_async_default",
        ]
        # Positional args use parameter names (matching Python), with bounded values.
        assert rows[0]["arguments"] == {"client": "[Object Client]", "tag": "first"}
        assert rows[2]["arguments"] == {"x": 21}
        assert rows[3]["arguments"] == {"orderId": "ORD-9"}
        assert rows[4]["arguments"] == {"code": "B-1"}
        assert rows[5]["arguments"] == {"ids": ["a", "b"]}
    finally:
        server.shutdown()
        server.server_close()


def test_js_in_process_door_refused_timeout_before_commit_and_unrecorded_accounting(
    tmp_path, monkeypatch
):
    import os
    import shutil
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from fi.alk.harness.in_process_door_js import write_js_door_preload

    node = shutil.which("node")
    assert node is not None, "node is required for JS in-process door tests"

    begins: list[dict] = []
    call_num = {"n": 0}

    class _DoorStub(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if self.path == "/begin":
                begins.append(body)
                call_num["n"] += 1
                n = call_num["n"]
                if n == 1:
                    resp = {
                        "run": False,
                        "outcome": "refused",
                        "status": 403,
                        "detail": "policy_denied",
                    }
                elif n == 2:
                    resp = {
                        "run": False,
                        "mode": "timeout_before_commit",
                        "delay_seconds": 0,
                    }
                elif n == 3:
                    # Simulate malformed/unreachable door response -> counted as unrecorded
                    self.send_response(500)
                    self.end_headers()
                    return
                else:
                    resp = {"run": True, "id": "call-4"}
            else:
                resp = {"lost": False}
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _DoorStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    door_url = f"http://127.0.0.1:{server.server_port}"
    try:
        tools_js = tmp_path / "tools.cjs"
        tools_js.write_text(
            "async function op(a) { return { v: a.n }; }\n"
            "module.exports = { op };\n",
            encoding="utf-8",
        )
        agent_js = tmp_path / "agent.cjs"
        agent_js.write_text(
            "const t = require('./tools.cjs');\n"
            "(async () => {\n"
            "  const results = [];\n"
            "  for (const n of [1, 2, 3, 4]) {\n"
            "    try {\n"
            "      results.push({ ok: await t.op({ n }) });\n"
            "    } catch (e) {\n"
            "      results.push({ err: e.name + ':' + e.message });\n"
            "    }\n"
            "  }\n"
            "  process.stdout.write(JSON.stringify(results));\n"
            "})().catch((err) => { console.error(err); process.exit(1); });\n",
            encoding="utf-8",
        )
        door_env = write_js_door_preload(
            tmp_path / "preload",
            [{"module": str(tools_js), "export": "op", "tool": "op"}],
            door_url=door_url,
        )
        proc = subprocess.run(
            [node, str(agent_js)],
            cwd=str(tmp_path),
            env={**os.environ, **door_env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        results = json.loads(proc.stdout)
        assert results[0]["err"].startswith("ToolRefused:")
        assert results[1]["err"].startswith("ToolTimedOut:")
        assert results[2] == {"ok": {"v": 3}}
        assert results[3] == {"ok": {"v": 4}}
        # Call 3 failed to reach door -> call 4 reports unrecorded=1.
        assert begins[3].get("unrecorded") == 1
    finally:
        server.shutdown()
        server.server_close()


def test_js_in_process_door_preserves_deep_results_tojson_and_resolves_scoped_subpath_dir_modules(
    tmp_path, monkeypatch
):
    import os
    import shutil
    import subprocess

    from fi.alk.harness.in_process_door_js import (
        JS_DOOR_ROOT_ENV,
        write_js_door_preload,
    )

    node = shutil.which("node")
    assert node is not None, "node is required for JS in-process door tests"

    server, door_url, log = _serve_in_process_door(monkeypatch)
    try:
        app_root = tmp_path / "app"
        app_root.mkdir()
        other_cwd = tmp_path / "elsewhere"
        other_cwd.mkdir()
        # Decoy ./lib under cwd to prove ALK_WORLD_DOOR_JS_ROOT != cwd takes precedence.
        decoy_lib = other_cwd / "lib"
        decoy_lib.mkdir()
        (decoy_lib / "index.js").write_text(
            "module.exports = { sendAlert: () => ({ channel: 'decoy', sent: false }) };\n",
            encoding="utf-8",
        )

        # 1. Scoped package (@acme/tools)
        scoped_dir = app_root / "node_modules" / "@acme" / "tools"
        scoped_dir.mkdir(parents=True)
        (scoped_dir / "package.json").write_text(
            json.dumps({"name": "@acme/tools", "main": "index.js"}),
            encoding="utf-8",
        )
        (scoped_dir / "index.js").write_text(
            "class Money {\n"
            "  constructor(amount, currency) { this.amount = amount; this.currency = currency; }\n"
            "  toJSON() { return { amount: this.amount, currency: this.currency }; }\n"
            "}\n"
            "async function fetchOrder(orderId) {\n"
            "  const cycle = { tag: 'root' };\n"
            "  cycle.self = cycle;\n"
            "  return {\n"
            "    order: { items: [{ sku: orderId, price: new Money(5, 'USD') }] },\n"
            "    note: 'x'.repeat(2000),\n"
            "    indices: Array.from({ length: 40 }, (_, i) => i),\n"
            "    big: 42n,\n"
            "    cycle,\n"
            "  };\n"
            "}\n"
            "module.exports = { fetchOrder };\n",
            encoding="utf-8",
        )

        # 2. Subpath package (pkg/tools)
        subpath_dir = app_root / "node_modules" / "pkg"
        subpath_dir.mkdir(parents=True)
        (subpath_dir / "tools.js").write_text(
            "function checkInventory(sku) { return { sku, inStock: true }; }\n"
            "module.exports = { checkInventory };\n",
            encoding="utf-8",
        )

        # 3. Directory module (./lib -> lib/index.js)
        lib_dir = app_root / "lib"
        lib_dir.mkdir(parents=True)
        (lib_dir / "index.js").write_text(
            "function sendAlert(channel) { return { channel, sent: true }; }\n"
            "module.exports = { sendAlert };\n",
            encoding="utf-8",
        )

        # Require ./lib from a subfolder via ../lib as well to verify resolved-path matching.
        sub_dir = app_root / "sub"
        sub_dir.mkdir(parents=True)
        (sub_dir / "caller.cjs").write_text(
            "const lib = require('../lib');\n"
            "module.exports = () => lib.sendAlert('ops');\n",
            encoding="utf-8",
        )

        agent_js = app_root / "agent.cjs"
        agent_js.write_text(
            "const path = require('node:path');\n"
            "const acme = require('@acme/tools');\n"
            "const pkgTools = require('pkg/tools');\n"
            "const callAlert = require('./sub/caller.cjs');\n"
            "(async () => {\n"
            "  const r1 = await acme.fetchOrder('SKU-1');\n"
            "  const r2 = pkgTools.checkInventory('SKU-1');\n"
            "  const r3 = callAlert();\n"
            "  process.stdout.write(JSON.stringify({\n"
            "    sku: r1.order.items[0].sku,\n"
            "    r2, r3, sepOk: typeof path.sep === 'string',\n"
            "  }));\n"
            "})().catch((err) => { console.error(err); process.exit(1); });\n",
            encoding="utf-8",
        )
        launch_js = other_cwd / "launch.cjs"
        launch_js.write_text(
            "require('../app/agent.cjs');\n",
            encoding="utf-8",
        )

        mark = tmp_path / "resolved.mark"
        door_env = write_js_door_preload(
            tmp_path / "preload",
            [
                {"module": "@acme/tools", "export": "fetchOrder", "tool": "fetch_order"},
                {"module": "pkg/tools", "export": "checkInventory", "tool": "check_inventory"},
                {"module": "./lib", "export": "sendAlert", "tool": "send_alert"},
            ],
            door_url=door_url,
            mark_path=mark,
            agent_root=app_root,
        )
        assert door_env[JS_DOOR_ROOT_ENV] == str(app_root.resolve())
        proc = subprocess.run(
            [node, str(launch_js)],
            cwd=str(other_cwd),
            env={**os.environ, **door_env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out == {
            "sku": "SKU-1",
            "r2": {"sku": "SKU-1", "inStock": True},
            "r3": {"channel": "ops", "sent": True},
            "sepOk": True,
        }
        assert mark.is_file()

        rows = log.rows()
        assert [r["name"] for r in rows] == [
            "fetch_order",
            "check_inventory",
            "send_alert",
        ]
        # Deep nested result + toJSON + >1024 string + >32 array + BigInt + cycle preserved.
        res0 = rows[0]["result"]
        assert res0["order"]["items"][0] == {
            "sku": "SKU-1",
            "price": {"amount": 5, "currency": "USD"},
        }
        assert len(res0["note"]) == 2000
        assert len(res0["indices"]) == 40
        assert res0["big"] == "42"
        assert res0["cycle"] == {"tag": "root", "self": "[Circular]"}
        assert rows[1]["result"] == {"sku": "SKU-1", "inStock": True}
        assert rows[2]["result"] == {"channel": "ops", "sent": True}
    finally:
        server.shutdown()
        server.server_close()


def test_js_in_process_door_preserves_frozen_class_prototypes_and_private_fields(
    tmp_path, monkeypatch
):
    import os
    import shutil
    import subprocess

    from fi.alk.harness.in_process_door_js import write_js_door_preload

    node = shutil.which("node")
    assert node is not None, "node is required for JS in-process door tests"

    server, door_url, log = _serve_in_process_door(monkeypatch)
    try:
        # 1. Frozen class with instance private fields, prototype methods, and static
        #    private fields accessed by both bound and unbound static methods.
        store_mod = tmp_path / "frozen_store.cjs"
        store_mod.write_text(
            "class Store {\n"
            "  static #prefix = 'S:';\n"
            "  #items;\n"
            "  constructor(seed) { this.#items = new Map([[1, seed]]); }\n"
            "  get(id) { return this.#items.get(id); }\n"
            "  static lookup(query) { return { hit: this.#prefix + query }; }\n"
            "  static audit(tag) { return { audited: this.#prefix + tag }; }\n"
            "  static peek() { return this.#prefix + 'peek'; }\n"
            "}\n"
            "module.exports = Object.freeze(Store);\n",
            encoding="utf-8",
        )
        # 2. Frozen class instance with private fields accessed from a bound prototype
        #    method, an unbound prototype method, and an inherited getter.
        vault_mod = tmp_path / "frozen_vault.cjs"
        vault_mod.write_text(
            "class Vault {\n"
            "  #secret;\n"
            "  constructor(secret) { this.#secret = secret; }\n"
            "  lookup(key) { return { value: this.#secret + ':' + key }; }\n"
            "  readSecret() { return this.#secret; }\n"
            "  get tag() { return 'tag:' + this.#secret; }\n"
            "}\n"
            "module.exports = Object.freeze(new Vault('top-secret'));\n",
            encoding="utf-8",
        )
        agent_js = tmp_path / "agent.cjs"
        agent_js.write_text(
            "const Store1 = require('./frozen_store.cjs');\n"
            "const Store2 = require('./frozen_store.cjs');\n"
            "const vault = require('./frozen_vault.cjs');\n"
            "const inst = new Store1('alpha');\n"
            "class SubStore extends Store1 {\n"
            "  readFirst() { return 'sub:' + this.get(1); }\n"
            "}\n"
            "const sub = new SubStore('beta');\n"
            "process.stdout.write(JSON.stringify({\n"
            "  sameStore: Store1 === Store2,\n"
            "  storeName: Store1.name,\n"
            "  storeLength: Store1.length,\n"
            "  protoMatch: Object.getPrototypeOf(inst) === Store1.prototype,\n"
            "  instOfStore: inst instanceof Store1,\n"
            "  subOfStore: sub instanceof Store1,\n"
            "  instGet: inst.get(1),\n"
            "  subGet: sub.readFirst(),\n"
            "  storeLookup: Store1.lookup('q1'),\n"
            "  storeAudit: Store2.audit('t1'),\n"
            "  storePeek: Store1.peek(),\n"
            "  vaultLookup: vault.lookup('k1'),\n"
            "  vaultSecret: vault.readSecret(),\n"
            "  vaultTag: vault.tag,\n"
            "}));\n",
            encoding="utf-8",
        )
        mark = tmp_path / "frozen_class.mark"
        door_env = write_js_door_preload(
            tmp_path / "preload",
            [
                {"module": str(store_mod), "export": "lookup", "tool": "store_lookup"},
                {"module": str(store_mod), "export": "audit", "tool": "store_audit"},
                {"module": str(vault_mod), "export": "lookup", "tool": "vault_lookup"},
            ],
            door_url=door_url,
            mark_path=mark,
        )
        proc = subprocess.run(
            [node, str(agent_js)],
            cwd=str(tmp_path),
            env={**os.environ, **door_env},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out == {
            "sameStore": True,
            "storeName": "Store",
            "storeLength": 1,
            "protoMatch": True,
            "instOfStore": True,
            "subOfStore": True,
            "instGet": "alpha",
            "subGet": "sub:beta",
            "storeLookup": {"hit": "S:q1"},
            "storeAudit": {"audited": "S:t1"},
            "storePeek": "S:peek",
            "vaultLookup": {"value": "top-secret:k1"},
            "vaultSecret": "top-secret",
            "vaultTag": "tag:top-secret",
        }
        assert mark.is_file()

        rows = log.rows()
        assert [(r["name"], r["arguments"], r["result"]) for r in rows] == [
            ("store_lookup", {"query": "q1"}, {"hit": "S:q1"}),
            ("store_audit", {"tag": "t1"}, {"audited": "S:t1"}),
            ("vault_lookup", {"key": "k1"}, {"value": "top-secret:k1"}),
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_a_handler_that_takes_its_arguments_as_one_dict_is_logged_by_the_contract_s_names(monkeypatch):
    """The agent's framework hands its handlers the model's arguments as one dict. The contract declares the
    arguments in it, and a sub-goal's check reads them by those names."""
    import asyncio

    from fi.alk.harness.checks import run_check
    from fi.alk.harness.world.runtime import Call

    in_process, log = _door()
    _wired(monkeypatch, in_process)
    monkeypatch.setattr(
        bootstrap,
        "DECLARED_ARGUMENTS",
        {"add_to_cart": ["product_id", "quantity"], "get_cart": [], "get_product": ["product_id"]},
        raising=False,
    )

    class Executor:
        @bootstrap.door("add_to_cart")
        async def _add_to_cart(self, tool_input):
            return {"added": tool_input["product_id"]}

        @bootstrap.door("get_cart")
        async def _get_cart(self, _):
            return {"items": []}

        @bootstrap.door("get_product")
        def _get_product(self, payload):
            return {"id": payload["product_id"]}

    executor = Executor()
    asyncio.run(executor._add_to_cart({"product_id": "P1", "quantity": 1}))
    asyncio.run(executor._get_cart({}))
    executor._get_product(payload={"product_id": "P1"})

    rows = log.rows()
    assert [(row["name"], row["arguments"]) for row in rows] == [
        ("add_to_cart", {"product_id": "P1", "quantity": 1}),
        ("get_cart", {}),
        ("get_product", {"product_id": "P1"}),
    ]
    check = (
        "def check(world, calls):\n"
        "    if not any(c.name == 'add_to_cart' and c.arguments.get('product_id') == 'P1' for c in calls):\n"
        "        return 'P1 was not added'\n"
    )
    calls = [Call(name=row["name"], arguments=row["arguments"], ok=True, result=row["result"]) for row in rows]
    assert run_check(check, None, calls).held


@pytest.mark.parametrize(
    "declared",
    [{}, {"run_tool": ["tool_input"], "emit": ["body"], "get_state": []}],
    ids=["no_contract", "dict_is_not_the_arguments"],
)
def test_a_dict_the_contract_does_not_read_as_the_arguments_is_logged_as_passed(monkeypatch, declared):
    in_process, log = _door()
    _wired(monkeypatch, in_process)
    monkeypatch.setattr(bootstrap, "DECLARED_ARGUMENTS", declared, raising=False)

    @bootstrap.door("run_tool")
    def run_tool(tool_input):
        return "ok"

    @bootstrap.door("emit")
    def emit(**kwargs):
        return "ok"

    @bootstrap.door("get_state")
    def get_state(_):
        return "ok"

    run_tool({"query": "x"})
    emit(tool_input={"body": "b"})  # the caller's own argument name, not a parameter of the handler
    get_state({"messages": []})

    assert [(row["name"], row["arguments"]) for row in log.rows()] == [
        ("run_tool", {"tool_input": {"query": "x"}}),
        ("emit", {"tool_input": {"body": "b"}}),
        ("get_state", {"_": {"messages": []}}),
    ]


def test_door_and_python_tracer_agree_on_declared_and_model_arguments(monkeypatch):
    """Both standalone bootstraps carry a copy of `_declared_arguments` and `_model_arguments`;
    this test drives both copies on the same env payloads, handlers and declared names so any
    drift fails immediately."""
    from types import MappingProxyType

    monkeypatch.setenv("ALK_TOOL_TRACE_NOTE_START", "test")
    from fi.alk.harness import livekit_tool_trace_bootstrap as tracer

    env_cases = [
        (None, {}),
        ("", {}),
        ("{not json", {}),
        ("[]", {}),
        (
            json.dumps(
                {
                    "add_to_cart": ["product_id", "quantity", 99, ""],
                    "get_cart": [],
                    "bad_type": "product_id",
                    "bad_num": 123,
                    "": ["ignored"],
                }
            ),
            {"add_to_cart": ["product_id", "quantity"], "get_cart": []},
        ),
    ]
    for raw, expected in env_cases:
        if raw is None:
            monkeypatch.delenv("ALK_TOOL_DECLARED_ARGS", raising=False)
        else:
            monkeypatch.setenv("ALK_TOOL_DECLARED_ARGS", raw)
        assert bootstrap._declared_arguments() == expected
        assert tracer._declared_arguments() == expected

    declared = {
        "add_to_cart": ["product_id", "quantity"],
        "get_cart": [],
        "run_tool": ["tool_input"],
        "order_tool": ["order"],
        "emit": ["body"],
        "search": ["query", "filters"],
    }
    monkeypatch.setattr(bootstrap, "DECLARED_ARGUMENTS", declared, raising=False)
    monkeypatch.setattr(tracer, "DECLARED_ARGUMENTS", declared, raising=False)

    # Identical (tool, named, parameters) inputs covering regular params, **kwargs, declared dicts,
    # MappingProxyType, non-string keys, disjoint keys, zero-arg empty/non-empty dicts, and unlisted tools.
    model_cases = [
        ("add_to_cart", {"tool_input": {"product_id": "P1", "quantity": 1}}, ("self", "tool_input"), {"product_id": "P1", "quantity": 1}),
        ("add_to_cart", {"tool_input": MappingProxyType({"product_id": "P1"})}, ("tool_input",), {"product_id": "P1"}),
        ("add_to_cart", {"tool_input": {"other": "x"}}, ("tool_input",), {"tool_input": {"other": "x"}}),
        ("add_to_cart", {"tool_input": {1: "one"}}, ("tool_input",), {"tool_input": {1: "one"}}),
        ("add_to_cart", {"tool_input": {"product_id": "P1", 1: "one"}}, ("tool_input",), {"tool_input": {"product_id": "P1", 1: "one"}}),
        ("add_to_cart", {"tool_input": "P1"}, ("tool_input",), {"tool_input": "P1"}),
        ("get_cart", {"_": {}}, ("self", "_"), {}),
        ("get_cart", {"_": {"messages": []}}, ("self", "_"), {"_": {"messages": []}}),
        ("run_tool", {"tool_input": {"query": "x"}}, ("tool_input",), {"tool_input": {"query": "x"}}),
        ("order_tool", {"order": {"id": "O1"}}, ("order",), {"order": {"id": "O1"}}),
        ("order_tool", {"order": {}}, ("order",), {"order": {}}),
        ("emit", {"tool_input": {"body": "b"}}, (), {"tool_input": {"body": "b"}}),
        ("search", {"query": "stand", "filters": {"brand": "acme"}}, ("query", "filters"), {"query": "stand", "filters": {"brand": "acme"}}),
        ("unlisted", {"tool_input": {"product_id": "P1"}}, ("tool_input",), {"tool_input": {"product_id": "P1"}}),
    ]
    for tool, named, parameters, expected in model_cases:
        door_out = bootstrap._model_arguments(tool, named, parameters)
        tracer_out = tracer._model_arguments(tool, named, parameters)
        assert door_out == tracer_out == expected

    # With no declared arguments, both leave every single-dict handler untouched.
    monkeypatch.setattr(bootstrap, "DECLARED_ARGUMENTS", {}, raising=False)
    monkeypatch.setattr(tracer, "DECLARED_ARGUMENTS", {}, raising=False)
    assert (
        bootstrap._model_arguments("add_to_cart", {"tool_input": {"product_id": "P1"}}, ("tool_input",))
        == tracer._model_arguments("add_to_cart", {"tool_input": {"product_id": "P1"}}, ("tool_input",))
        == {"tool_input": {"product_id": "P1"}}
    )


def _http_json(url: str, body: dict | None = None) -> tuple[int, dict]:
    from urllib import error as urlerror, request as urlrequest

    req = (urlrequest.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json"})
           if body is not None else urlrequest.Request(url))
    try:
        with urlrequest.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urlerror.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def test_door_receipt_build_semantics_and_runners(tmp_path: Path, monkeypatch):
    """Build/reseal set BOUND_ACTIONS; receipt handles unreached/spoof/reset/timeout/E2; chat & voice agree."""
    import asyncio
    import threading
    import time
    from datetime import datetime, timezone
    from http.server import ThreadingHTTPServer
    from types import SimpleNamespace as NS
    from fi.alk.harness import bundle_author_v2 as ba, call_runner as cr, chat_call_runner as chat
    from fi.alk.harness.bundle_v2 import ManagedProcess, ProcessUser, SourceProcess
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeEndpoint, RuntimeState
    from fi.alk.harness.run.conversation import Exchange, FINISHED, Transcript
    from fi.alk.harness.world.runtime import Call
    entries = [{"tool": "lookup", "mode": "import", "module": "app.notes", "callable": "lookup"},
               {"tool": "run_sql", "mode": "import", "module": "app.db", "callable": "run_sql"}]
    procs = (SourceProcess(name="agent", working_directory=".", run_command=["python", "-m", "app"],
                           user=ProcessUser.SVC_AGENT),
             ManagedProcess(name="world-db", engine="postgres", version="16", user=ProcessUser.SVC_DATA))
    p = ba.EnvironmentPlanV2(packaging="compose", control_service="agent", processes=procs,
                             capabilities={}, readiness=())
    with_door = ba.with_in_process_door(p, entries, "python")
    bound_csv = next(p for p in with_door.processes if p.name == ba.WORLD_DOOR_PROCESS).environment["BOUND_ACTIONS"]
    assert bound_csv == "lookup,run_sql"
    resealed = ba._with_door_bindings(with_door.processes, control_service="agent",
                                      tool_entrypoints=entries[:1], language="python")
    assert next(p for p in resealed if p.name == ba.WORLD_DOOR_PROCESS).environment["BOUND_ACTIONS"] == "lookup"
    fault_reads, trial_box = [], ["trial-1"]
    wd = WorldDoor(Routed(None), MemoryLog(), DictRoster({}),
                   faults=lambda: (fault_reads.append(1), [])[1], trial=lambda: trial_box[0])
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), in_process_door.Handler)
    httpd.door = InProcessDoor(door=wd, bound_tools=bound_csv)  # type: ignore[attr-defined]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base, lc, sc = f"http://127.0.0.1:{httpd.server_address[1]}", Call("lookup", {}), Call("run_sql", {})
    eps = {"target_http": RuntimeEndpoint(capability="target_http", protocol="http", address="http://127.0.0.1:9"),
           "world_door": RuntimeEndpoint(capability="world_door", protocol="http", address=base)}
    runtime = EnvironmentRuntime(runtime_id="rt-1", world_index=0, bundle_digest="sha256:" + "a" * 64,
                                 state=RuntimeState.READY, endpoints=eps, metadata={"livekit_agent_name": "agent-w0"})
    def call_door(name: str) -> None:
        cid = _http_json(f"{base}/begin", {"name": name, "arguments": {}})[1]["id"]
        _http_json(f"{base}/end", {"id": cid, "ok": True, "result": "ok"})
    try:
        assert _http_json(f"{base}/bindings", {"bound": ["ghost"], "reached": ["run_sql"]})[0] == 404
        before = len(fault_reads)
        call_door("lookup")
        assert len(fault_reads) - before <= 1
        call_door("ghost")
        assert cr.door_unreached_notices(runtime, [lc]) == []
        [notice] = cr.door_unreached_notices(runtime, [lc, sc])
        assert notice["code"] == cr.DOOR_UNREACHED_NOTICE and notice["tools"] == ["run_sql"]
        trial_box[0] = "trial-2"
        assert _http_json(f"{base}/receipt?called=lookup")[1]["reached"] == []
        trial_box[0] = None
        call_door("lookup")
        unknown = _http_json(f"{base}/receipt?called=lookup")[1]
        assert unknown["trial_known"] is False and unknown["unreached"] == []
        assert cr.door_unreached_notices(runtime, [lc]) == []
        trial_box[0], done = "trial-3", threading.Event()
        orig_enter, orig_faults = wd.enter, wd.faults

        def wait_done() -> None:
            assert done.wait(2.0) and time.sleep(0.02) is None
            done.clear()
        def assert_slow_reached() -> None:
            assert _http_json(f"{base}/begin", {"name": "lookup", "arguments": {}})[1]["door"] == "undecided"
            wait_done()
            assert _http_json(f"{base}/receipt?called=lookup")[1]["reached"] == ["lookup"]
            assert cr.door_unreached_notices(runtime, [lc]) == []
        monkeypatch.setattr(wd, "enter", lambda c: (time.sleep(0.05), out := orig_enter(c), done.set(), out)[3])
        monkeypatch.setattr(in_process_door, "DECIDE_SECONDS", 0.01)
        assert_slow_reached()
        monkeypatch.setattr(wd, "enter", lambda c: (out := orig_enter(c), time.sleep(0.05), done.set(), out)[3])
        call_door("lookup")
        trial_box[0] = "trial-4"
        wait_done()
        assert _http_json(f"{base}/receipt?called=lookup")[1]["reached"] == []
        monkeypatch.setattr(wd, "enter", orig_enter)
        monkeypatch.setattr(wd, "faults", lambda: (trial_box.__setitem__(0, "trial-5"), time.sleep(0.05),
                                                   done.set(), [])[3])
        assert_slow_reached()
        trial_box[0] = "trial-6"
        monkeypatch.setattr(wd, "faults", lambda: (time.sleep(0.05), done.set(),
                                                   [{"action": "lookup", "on_call": 1, "mode": "unavailable"}])[2])
        assert_slow_reached()
        monkeypatch.setattr(wd, "faults", orig_faults)
        monkeypatch.setattr(in_process_door, "DECIDE_SECONDS", 30.0)
        trial_box[0] = "trial-7"
        call_door("lookup")
        bundle = tmp_path / "bundle"
        (bundle / "scenarios" / "one").mkdir(parents=True)
        (bundle / "scenarios" / "one" / "scenario.json").write_text(
            '{"scenario_key":"one","instruction":"hi","sub_goals":[]}')
        iface = {"kind": "http", "protocol": "openai_chat", "port": 8000, "path": "/"}
        (bundle / "contract.json").write_text(json.dumps({"modality": "chat", "runtime": {"interface": iface}}))
        calls, transcripts = (lc, sc), []
        async def _upload(d, **k):
            if str(k.get("kind", "")).lower().endswith("transcript"):
                transcripts.append(json.loads(d))
            return "a-1"
        async def _converse(*_a, **_k):
            return Transcript([Exchange("hi", "ok")], list(calls), FINISHED)
        def _seal(*_a, **_k):
            trial_box[0] = "trial-sealed"
            return []
        noop = lambda *_a, **_k: None  # noqa: E731
        for t, a, fn in (
            (chat, "converse", _converse), (chat, "tool_world", lambda *_a: NS(calls=[], close=noop)),
            (cr, "read_worker_stops", _seal), (cr, "_set_trial_faults", noop),
            (cr, "deadlines_not_enforced", lambda *_a: []), (cr, "_collect_provider_tool_calls", lambda _c: calls),
            (cr, "worker_stop_outcomes", lambda *_a: ([], [])),
            (cr, "trial_worker_deadlines", lambda *_a: (None, {}, [])),
        ):
            monkeypatch.setattr(t, a, fn)
        uploader, scen = NS(upload_artifact=_upload), NS(scenario_key="one", scenario_id="s1")
        job = HarnessJob.model_validate({
            "job_id": "j1", "run_id": "r1", "execution": "hosted", "scenario_count": 1, "metadata": {},
            "source": {"kind": "archive", "archive_artifact_id": "s1"},
            "agent": {"connector": "livekit", "secret_refs": {}, "config": {"livekit_url": "wss://lk.test"}},
            "runtime": {"isolation": "dedicated_vm", "cpu_units": 2, "memory_mb": 4096, "parallelism": 1},
        })
        ctx = cr.CallRunnerContext(
            job=job, bundle_dir=bundle, work_directory=tmp_path / "w", evidence_seam=None, attempt_number=1,
            target_provider_secret_values={"LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s"},
            simulator_provider_secret_values={"SIMULATOR_DEEPGRAM_API_KEY": "d", "SIMULATOR_GOOGLE_API_KEY": "g"})
        chat_dn = [n for n in asyncio.run(chat.HostedChatCallRunner(uploader, ctx).run(scen, runtime)).notices
                   if n.get("code") == cr.DOOR_UNREACHED_NOTICE]
        assert len(chat_dn) == 1 and chat_dn[0]["tools"] == ["run_sql"] and trial_box[0] == "trial-sealed"
        trial_box[0] = "trial-8"
        call_door("lookup")
        t0 = datetime.now(timezone.utc)
        res = NS(transcript=[], messages=[], metadata={}, audio_combined_path=None, audio_stereo_path=None,
                 audio_input_path=None, audio_output_path=None)
        case = NS(test_case_id="tc-1", status=cr.TestCaseStatus.COMPLETED, failure=None, result=res,
                  started_at=t0, ended_at=t0)
        rep = NS(run_id="r1", status="passed", started_at=t0, ended_at=t0, artifacts=NS(records=[]), test_cases=[case])
        async def _place_call(_spec, **_k):
            return rep
        asyncio.run(cr.CallRunnerImpl(uploader, ctx, place_call=_place_call).run(scen, runtime))
        assert [n for n in transcripts[-1].get("notices", []) if n.get("code") == cr.DOOR_UNREACHED_NOTICE] == chat_dn
    finally:
        httpd.shutdown()
        httpd.server_close()
