"""Generated tool handlers, and the agent code they import, run in a child of their own.

Under per-user isolation that child is a declared user, and neither the chat worker nor the
authoring probe ever imports the agent's code as the harness.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import io
import json
import os
import pwd
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import chat_call_runner as chat
from fi.alk.harness import chat_worker, handler_child, privilege
from fi.alk.harness.call_runner import CallRunnerContext
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.handler_child import (
    ChildWorld,
    HandlerChannel,
    HandlerChild,
    start_handler_child,
)
from fi.alk.harness.hosted_scheduler import CallAborted
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.process_runtime import (
    AgentProcess,
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness.world.runtime import Db, ToolError
from fi.simulate.runtime.spec import RuntimeIsolation

_DSN = "postgresql://harness:secret@localhost:15432/w0"
_WORLD_DSN = "postgresql://alk_w0:derived@localhost:15432/w0"
_AGENT_MODULE = "agent_tools_th_handler_child"


@pytest.fixture(autouse=True)
def _fixed_user_after_each_test(monkeypatch):
    monkeypatch.setattr(privilege, "_mode", IsolationMode.FIXED_USER)


@pytest.fixture
def per_user(monkeypatch):
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)


def _bundle(tmp_path: Path) -> tuple[CallRunnerContext, Path]:
    bundle = tmp_path / "bundle"
    (bundle / "handlers").mkdir(parents=True)
    (bundle / "contract.json").write_text(
        json.dumps(
            {
                "agent": "chat-agent",
                "one_liner": "Looks up accounts",
                "modality": "chat",
                "tools": [{"name": "lookup_account", "args": ["account_id"]}],
            }
        )
    )
    (bundle / "handlers" / "lookup_account.py").write_text(
        f"from {_AGENT_MODULE} import lookup_account\n\n"
        "def handle(args, db):\n"
        "    return lookup_account(**args)\n"
    )
    source = tmp_path / "source"
    source.mkdir()
    (source / f"{_AGENT_MODULE}.py").write_text(
        "def lookup_account(account_id):\n    return {'account_id': account_id}\n"
    )
    job = HarnessJob.model_validate(
        {
            "job_id": "job-1",
            "run_id": "run-1",
            "execution": "hosted",
            "source": {"kind": "archive", "archive_artifact_id": "source-1"},
            "agent": {"connector": "http"},
            "scenario_count": 1,
            "runtime": {"isolation": RuntimeIsolation.DEDICATED_VM.value},
        }
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path / "work",
        evidence_seam=None,
        target_provider_secret_values={"TARGET_API_KEY": "target-secret"},
        attempt_number=1,
        source_directory=source,
    )
    return context, source


def _runtime(tool_address: str | None = _WORLD_DSN) -> EnvironmentRuntime:
    return EnvironmentRuntime(
        runtime_id="runtime-1",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={
            "world_db": RuntimeEndpoint(
                capability="world_db",
                protocol="postgres",
                address=_DSN,
                tool_address=tool_address,
                store_address="postgresql://store-role@db/world" if tool_address else None,
                log_address="postgresql://log-reader@db/world" if tool_address else None,
            )
        },
    )


class _FakeProcess:
    pid = 424242

    def __init__(self, directory: Path) -> None:
        self.init_file = directory / "init.json"
        self.stdin = self.init_file.open("wb")


@pytest.fixture
def spawned(monkeypatch, tmp_path) -> list[dict[str, Any]]:
    """Every handler child the code starts, as Popen saw it, with nothing real spawned."""
    calls: list[dict[str, Any]] = []

    def popen(argv, **kwargs):
        process = _FakeProcess(tmp_path)
        calls.append({"argv": argv, "kwargs": kwargs, "process": process})
        return process

    monkeypatch.setattr(handler_child.subprocess, "Popen", popen)
    monkeypatch.setattr(handler_child.os, "chown", lambda *args, **kwargs: None)
    monkeypatch.setattr(handler_child, "_stop", lambda process: None)
    monkeypatch.setattr(
        handler_child,
        "default_user_resolver",
        lambda name: (
            SimpleNamespace(pw_uid=4444, pw_gid=5555) if name == "svc-agent" else None
        ),
    )
    return calls


def _run_chat(context, monkeypatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    async def worker(module, payload, **kwargs):
        seen.update(module=module, payload=payload, kwargs=kwargs)
        return {"error": "stopped here"}

    monkeypatch.setattr(chat_worker, "run_json_worker", worker)
    monkeypatch.setattr(chat_worker, "_check_text_usage", _no_check)
    with pytest.raises(CallAborted):
        asyncio.run(
            chat_worker.IsolatedChatCallRunner(None, context).run(
                SimpleNamespace(scenario_key="one", scenario_id="s-1"), _runtime()
            )
        )
    return seen


async def _no_check(*_args, **_kwargs) -> None:
    return None


def test_under_isolation_the_handlers_run_as_their_user_and_the_worker_never_gets_the_source(
    per_user, tmp_path, monkeypatch, spawned
):
    monkeypatch.setenv("AGENTCC_API_KEY", "model-key")
    context, source = _bundle(tmp_path)

    seen = _run_chat(context, monkeypatch)

    assert len(spawned) == 1
    child = spawned[0]
    kwargs = child["kwargs"]
    # The declared user, with no groups and no capabilities to inherit.
    assert (kwargs["user"], kwargs["group"]) == (4444, 5555)
    assert kwargs["extra_groups"] == [] and kwargs["umask"] == 0o022
    assert kwargs["start_new_session"] is True
    # No model credentials and no target secrets reach the child, and no database address at all: the world's store is
    # this side's, which the child reaches only by asking.
    assert set(kwargs["env"]) <= {"PATH", "HOME", "TMPDIR", "LANG"}
    init = json.loads(child["process"].init_file.read_bytes())
    assert init == {"import_paths": [str(source)], "most_bytes": handler_child.MAX_MESSAGE_BYTES}
    assert _WORLD_DSN not in json.dumps(kwargs["env"]) + str(child["argv"]) + json.dumps(init)
    # The harness's interpreter, isolated: nothing of `PYTHONPATH`, nothing of the harness imported.
    assert child["argv"][:3] == [sys.executable, "-I", "-c"]
    # The worker gets the child's socket and the mode, and never the source.
    payload = seen["payload"]
    assert payload["process_isolation"] == "per_user"
    assert payload["source_directory"] is None
    assert seen["kwargs"]["pass_fds"] == (payload["handler_fd"],)
    # What the child prints goes to a log beside its scratch, where only the harness writes;
    # never into the harness's own stream.
    scratch = Path(kwargs["cwd"])
    assert scratch.name == "_handlers"
    assert isinstance(kwargs["stderr"], int) and kwargs["stdout"] == kwargs["stderr"]
    assert (scratch.parent / "_handlers.log").is_file()


def test_with_one_fixed_user_the_worker_runs_the_handlers_as_before(
    tmp_path, monkeypatch, spawned
):
    context, source = _bundle(tmp_path)

    seen = _run_chat(context, monkeypatch)

    assert spawned == []
    assert seen["payload"]["source_directory"] == str(source)
    assert seen["payload"]["handler_fd"] is None
    assert seen["kwargs"]["pass_fds"] == ()


@pytest.mark.parametrize(
    ("given", "refused"),
    [
        ({"source_directory": "/work/source", "handler_fd": 7}, True),
        ({"source_directory": None, "handler_fd": None}, True),
        (
            {
                "source_directory": None,
                "handler_fd": None,
                "runtime": {"metadata": {"observation_mode": "native"}},
            },
            False,
        ),
    ],
    ids=["a source", "no handler child", "a native world runs no handlers"],
)
def test_a_worker_under_isolation_never_runs_the_handlers_itself(
    tmp_path, monkeypatch, given, refused
):
    result_path = tmp_path / "result.json"
    payload = {"process_isolation": "per_user", "runtime": {"metadata": {}}, **given}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "argv", ["chat_worker", str(result_path)])

    asyncio.run(chat_worker.main())

    result = json.loads(result_path.read_text())
    assert result["error"].startswith("chat_worker_refused:") is refused


def test_arguments_too_large_to_send_are_refused_and_not_the_world_s_failure():
    parent_end, child_end = socket.socketpair()
    try:
        with pytest.raises(ToolError, match="invalid_input: tool arguments exceed the handler message limit"):
            HandlerChannel(parent_end).run(
                "def handle(args, db):\n    return 1\n",
                "lookup_account",
                {"blob": "x" * handler_child.MAX_MESSAGE_BYTES},
                Db(store=None),
            )

        child_end.setblocking(False)
        with pytest.raises(BlockingIOError):
            child_end.recv(1)  # nothing was sent
    finally:
        parent_end.close()
        child_end.close()


@pytest.mark.parametrize(
    "reply",
    [b"[" * 200000 + b"\n", b"not json\n", b"[1]\n", b'{"neither": 1}\n', b'{"raised": 1}\n', b"", b"x" * (5 * 1024 * 1024)],
    ids=["deep-nesting", "not-json", "not-an-object", "no-outcome", "bad-raised", "closed", "oversized"],
)
def test_a_reply_the_child_breaks_aborts_the_call_as_the_world_s_failure(reply):
    # The child runs the agent's code, which can write anything on its end of the socket.
    import threading

    parent_end, child_end = socket.socketpair()
    child_end.settimeout(10)

    def answer():
        child_end.recv(65536)
        with contextlib.suppress(OSError):  # an oversized reply is cut off by the parent's refusal
            child_end.sendall(reply)
            if not reply:
                child_end.shutdown(socket.SHUT_WR)

    writer = threading.Thread(target=answer, daemon=True)
    writer.start()
    channel = HandlerChannel(parent_end)
    try:
        with pytest.raises(CallAborted, match="handler_child_failed") as aborted:
            channel.run("def handle(args, db):\n    return 1\n", "lookup_account", {}, Db(store=None))

        assert aborted.value.code == "call_failed"
        # The two ends no longer agree on what comes next: the channel stays failed.
        with pytest.raises(CallAborted, match="handler_child_failed"):
            channel.run("def handle(args, db):\n    return 1\n", "lookup_account", {}, Db(store=None))
    finally:
        parent_end.close()
        writer.join(timeout=10)
        child_end.close()


def test_a_sandbox_without_the_handlers_user_fails_closed(
    per_user, tmp_path, monkeypatch, spawned
):
    monkeypatch.setattr(handler_child, "default_user_resolver", lambda name: None)
    context, source = _bundle(tmp_path)

    with pytest.raises(CallAborted, match="handler_user_unavailable") as raised:
        start_handler_child(
            source=source,
            work_directory=context.work_directory,
            world_index=0,
        )

    assert raised.value.code == "call_failed"
    assert spawned == []


def test_the_handler_child_starts_in_a_leaf_of_its_own_and_the_leaf_goes_with_it(
    per_user, tmp_path, monkeypatch, spawned
):
    # The child imports the agent's code: what that code starts must stop with the child.
    leaf = SimpleNamespace(closed=0)
    leaf.close = lambda: setattr(leaf, "closed", leaf.closed + 1)
    contained = []

    def contained_popen(argv, **kwargs):
        contained.append(kwargs)
        return _FakeProcess(tmp_path), leaf

    monkeypatch.setattr(handler_child.containment, "popen", contained_popen)
    context, source = _bundle(tmp_path)

    child = start_handler_child(
        source=source,
        work_directory=context.work_directory,
        world_index=0,
    )
    child.close()

    assert len(contained) == 1 and spawned == []  # no spawn around the containment
    assert child.leaf is leaf and leaf.closed == 1


def test_initialization_preserves_partial_writes(tmp_path, monkeypatch, spawned):
    write = os.write
    monkeypatch.setattr(handler_child.os, "write", lambda fd, data: write(fd, data[:7]))
    source = tmp_path / ("a" * 64)
    source.mkdir()
    child = start_handler_child(source=source, work_directory=tmp_path, world_index=0)
    try:
        assert json.loads(spawned[0]["process"].init_file.read_bytes()) == {"import_paths": [str(source)], "most_bytes": handler_child.MAX_MESSAGE_BYTES}
    finally:
        child.close()


@pytest.mark.parametrize("reads_nothing", [True, False], ids=["deadline", "pipe-close"])
def test_initialization_failure_releases_resources(tmp_path, monkeypatch, reads_nothing):
    monkeypatch.setattr(handler_child, "default_user_resolver", lambda _: pwd.getpwuid(os.getuid()))
    monkeypatch.setattr(handler_child, "INIT_WRITE_TIMEOUT_SECONDS", 0.25, raising=False)
    ends = socket.socketpair()
    monkeypatch.setattr(handler_child.socket, "socketpair", lambda: ends)
    leaf_closed = []
    leaf = SimpleNamespace(close=lambda: leaf_closed.append(True))
    # Even on the old code, the reader exits on its own rather than hanging the suite.
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(2)" if reads_nothing else "pass"],
        stdin=subprocess.PIPE, start_new_session=True,
    )
    if not reads_nothing:
        child.wait(timeout=5)
    monkeypatch.setattr(handler_child.containment, "popen", lambda *a, **kw: (child, leaf))
    # An init larger than the pipe holds, so a child that reads nothing blocks the write.
    monkeypatch.setattr(handler_child, "import_paths", lambda root, subfolder="": ["a" * (2 * 1024 * 1024)])
    try:
        with pytest.raises(TimeoutError if reads_nothing else BrokenPipeError):
            start_handler_child(source=tmp_path, work_directory=tmp_path, world_index=0)
        assert child.returncode is not None
        assert child.stdin.closed
        assert all(end.fileno() == -1 for end in ends)
        assert leaf_closed == [True]
    finally:
        child.kill()
        child.wait()
        child.stdin.close()
        for end in ends:
            end.close()


def test_a_world_without_its_own_role_starts_no_handler_child(
    per_user, tmp_path, monkeypatch, spawned
):
    context, _source = _bundle(tmp_path)

    with pytest.raises(CallAborted, match="handler_world_unscoped"):
        chat.handler_child_for(context, _runtime(tool_address=None))

    assert spawned == []


class _Store:
    key = "fake"
    dsns: list[str] = []

    def __init__(self, dsn: str) -> None:
        _Store.dsns.append(dsn)

    def start(self) -> None:
        return None

    def state(self, only=None):
        return {}


def test_a_world_with_a_handler_channel_never_imports_the_agent_code(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(chat, "_HostedToolStore", _Store)
    from fi.alk.harness import privilege

    monkeypatch.setattr(privilege, "isolation_mode", lambda: privilege.IsolationMode.PER_USER)
    context, source = _bundle(tmp_path)
    contract = AgentContract.model_validate_json(
        (context.bundle_dir / "contract.json").read_text()
    )

    class Channel:
        def run(self, source, name, arguments, db):
            assert source.startswith(f"from {_AGENT_MODULE} import lookup_account")
            return {"from": "child"}

    world = chat.tool_world(
        context.bundle_dir, contract, _runtime(), source, Channel()
    )
    call = world.call("lookup_account", {"account_id": "A-1"})

    assert isinstance(world, ChildWorld)
    assert call.ok and call.result == {"from": "child"} and world.calls == [call]
    # Checks read the rows as the world's own role: nothing of the world's runs with the harness's rights.
    assert _Store.dsns[-1].dsn() == _WORLD_DSN
    assert _AGENT_MODULE not in sys.modules
    assert str(source) not in sys.path
    with pytest.raises(RuntimeError):
        world.reach(str(source))


def test_the_authoring_probe_runs_the_handlers_in_the_child_under_isolation(
    per_user, tmp_path, monkeypatch
):
    from fi.alk.harness.chat_readiness import probe_chat_workflow

    context, source = _bundle(tmp_path)
    parent_end, child_end = socket.socketpair()
    closed: list[bool] = []
    child = HandlerChild(process=SimpleNamespace(pid=1), sock=parent_end)
    child.close = lambda: closed.append(True)  # type: ignore[method-assign]
    seen: dict[str, Any] = {}

    def handler_child_for(ctx, runtime):
        seen["child_work"] = ctx.work_directory
        return child

    monkeypatch.setattr(chat, "handler_child_for", handler_child_for)

    class Runner:
        def __init__(self, artifacts, ctx):
            seen["context"] = ctx
            self._contract = AgentContract.model_validate_json(
                (context.bundle_dir / "contract.json").read_text()
            )

        async def run(self, scenario, runtime):
            raise CallAborted("stopped here")

    monkeypatch.setattr(chat, "HostedChatCallRunner", Runner)
    try:
        with pytest.raises(Exception):
            asyncio.run(
                probe_chat_workflow(
                    job=SimpleNamespace(metadata={}, require_tool_workflow=False),
                    source=source,
                    bundle=context.bundle_dir,
                    authoring=tmp_path,
                    work_directory=tmp_path / "work",
                    runtime=_runtime(),
                    scenario=SimpleNamespace(scenario_key="one", scenario_id="s-1"),
                    candidate_hash="candidate",
                    bundle_digest="bundle",
                    secret_values={},
                    redaction_values={},
                    timeout=5,
                )
            )
    finally:
        child_end.close()
        parent_end.close()

    assert isinstance(seen["context"].handler_channel, HandlerChannel)
    # The child's scratch goes with the provisioned worlds, which its user can reach; the
    # probe's own folder is the harness's alone.
    assert seen["child_work"] == tmp_path / "work"
    assert closed == [True]
    assert _AGENT_MODULE not in sys.modules


# --- the real boundary ---------------------------------------------------------------------------------------------


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="needs Linux and the capabilities to change users",
)
def test_the_handler_child_runs_as_its_user_with_nothing_of_the_harness(per_user):
    try:
        user = pwd.getpwnam(handler_child.HANDLER_USER.value)
    except KeyError:
        pytest.skip("the image's handler user is not present")
    # Not pytest's tmp_path: its parents are root's own, so the child could not reach its scratch.
    tmp_path = Path(tempfile.mkdtemp(dir="/tmp"))
    held = tmp_path / "held"
    held.mkdir(mode=0o700)
    (held / "case.json").write_text("CANARY")
    (held / "case.json").chmod(0o600)
    tmp_path.chmod(0o711)
    source = tmp_path / "source"
    source.mkdir()
    source.chmod(0o700)
    (source / f"{_AGENT_MODULE}.py").write_text("IMPORTED = True\n")
    handler = (
        f"import {_AGENT_MODULE}, os\n\n"
        "def handle(args, db):\n"
        "    status = open('/proc/self/status').read()\n"
        "    caps = [line for line in status.splitlines() if line.startswith(('CapEff', 'Groups'))]\n"
        "    try:\n"
        f"        held = open({str(held / 'case.json')!r}).read()\n"
        "    except OSError as exc:\n"
        "        held = type(exc).__name__\n"
        f"    return {{'uid': os.getuid(), 'caps': caps, 'held': held, 'imported': {_AGENT_MODULE}.IMPORTED}}\n"
    )
    child = start_handler_child(source=source, work_directory=tmp_path / "work", world_index=0)
    try:
        result = HandlerChannel(child.sock).run(handler, "probe", {}, Db(store=None))
    finally:
        child.close()

    assert result["uid"] == user.pw_uid
    assert "CapEff:\t0000000000000000" in result["caps"]
    assert ["Groups:"] in [line.split() for line in result["caps"]]
    assert result["held"] == "PermissionError"
    assert result["imported"] is True
    assert _AGENT_MODULE not in sys.modules


def _folder_source(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "source"
    folder = source / "agents" / "a"
    folder.mkdir(parents=True)
    (folder / "flat_tools_th_handler_child.py").write_text(
        "import flat_sibling_th_handler_child\n\n"
        "def lookup_account(account_id):\n"
        "    return {'account_id': account_id, 'from': flat_sibling_th_handler_child.MARK}\n"
    )
    (folder / "flat_sibling_th_handler_child.py").write_text("MARK = 'sibling'\n")
    return source, folder


_FLAT_HANDLER = (
    "from flat_tools_th_handler_child import lookup_account\n\n"
    "def handle(args, db):\n"
    "    return lookup_account(**args)\n"
)


def test_the_child_imports_the_agents_folder_by_flat_name_as_the_worker_does(tmp_path):
    # A folder build imports its own modules by flat name; the child reaches the folder too.
    source, _folder = _folder_source(tmp_path)
    child = start_handler_child(source=source, work_directory=tmp_path / "work", world_index=0, subfolder="agents/a")
    try:
        value = HandlerChannel(child.sock).run(_FLAT_HANDLER, "lookup_account", {"account_id": "7"}, Db(store=None))
    finally:
        child.close()

    assert value == {"account_id": "7", "from": "sibling"}
    assert "flat_sibling_th_handler_child" not in sys.modules


def test_under_isolation_a_folder_build_s_child_is_sent_the_folder_first(per_user, tmp_path, monkeypatch, spawned):
    monkeypatch.setattr(sys, "path", list(sys.path))
    context, _ = _bundle(tmp_path)
    source, folder = _folder_source(tmp_path / "folder-build")
    context = dataclasses.replace(context, source_directory=source)
    (context.bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "agent": "chat-agent",
                "one_liner": "Looks up accounts",
                "modality": "chat",
                "tools": [{"name": "lookup_account", "args": ["account_id"]}],
                "runtime": {"language": "python", "workdir": "agents/a", "source_subfolder": "agents/a"},
            }
        )
    )
    (context.bundle_dir / "handlers" / "lookup_account.py").write_text(_FLAT_HANDLER)
    monkeypatch.setenv("AGENTCC_API_KEY", "model-key")

    _run_chat(context, monkeypatch)

    init = json.loads(spawned[0]["process"].init_file.read_bytes())
    assert init["import_paths"] == [str(folder), str(source)]


class _Rows:
    """A world's store with one table: what the handlers' `db` reads through this side."""

    key = "rows"

    def __init__(self) -> None:
        self.asked: list[tuple[str, list]] = []

    def start(self) -> None:
        return None

    def query(self, sql, params=()):
        self.asked.append((sql, list(params)))
        return [{"account_id": "A-1", "status": "active"}] if list(params) == ["A-1"] else []


_WORLD_HANDLERS = {
    "lookup_account": (
        "def handle(args, db):\n"
        "    rows = db.query('SELECT * FROM accounts WHERE account_id = ?', (args['account_id'],))\n"
        "    if not rows:\n"
        "        raise ToolError('no such account', category='not_found')\n"
        "    return rows[0]\n"
    ),
    "remember": (
        "from fi.alk.harness.world.runtime import call_agent_tool, settled\n\n"
        "def remember(key, value, tool_context):\n"
        "    tool_context.state[key] = value\n"
        "    return {'kept': sorted(tool_context.state)}\n\n"
        "def handle(args, db):\n"
        "    return settled(call_agent_tool(remember, args, db, state=False))\n"
    ),
    "crash": "def handle(args, db):\n    raise TypeError(\"'StructuredTool' object is not callable\")\n",
}


def test_a_child_world_reads_this_side_s_store_keeps_its_session_and_classifies_each_outcome_here(tmp_path):
    store = _Rows()
    child = start_handler_child(source=None, work_directory=tmp_path, world_index=0)
    try:
        world = ChildWorld(
            store=store,
            channel=HandlerChannel(child.sock),
            tools=[{"name": name} for name in _WORLD_HANDLERS],
            handlers=_WORLD_HANDLERS,
            refusal_signature="",
        )
        found = world.call("lookup_account", {"account_id": "A-1"})
        missing = world.call("lookup_account", {"account_id": "A-9"})
        world.call("remember", {"key": "city", "value": "Lisbon"})
        kept = world.call("remember", {"key": "date", "value": "May"})
        crashed = world.call("crash", {})
    finally:
        child.close()

    assert found.ok and found.result == {"account_id": "A-1", "status": "active"}
    assert store.asked[0] == ("SELECT * FROM accounts WHERE account_id = ?", ["A-1"])
    # A refusal is the world saying no, with its category, as in process.
    assert (missing.ok, missing.refused, missing.refusal_code) == (False, True, "world_rule")
    assert missing.error == "not_found: no such account"
    # ADK's `tool_context.state` is the world's session, carried across calls.
    assert kept.result == {"kept": ["city", "date"]}
    assert world.session == {"city": "Lisbon", "date": "May"}
    # Anything else the handler raised is the world falling over, never a refusal.
    assert (crashed.ok, crashed.refused) == (False, False) and crashed.error.startswith("TypeError")
    assert world.calls == [found, missing, world.calls[2], kept, crashed]


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to make the agent's own venv")
def test_with_the_agent_s_process_named_the_child_runs_its_interpreter_environment_and_directory(tmp_path):
    """The agent's packages are in its own venv, on an interpreter the harness does not run, and what its code reads from
    the environment is in its process's alone: a sealed handler gets all of it, and the harness none."""
    import importlib.util

    venv = tmp_path / "agent-venv"
    # An interpreter the harness does not run, whichever Python runs the tests.
    other = (3, 12) if sys.version_info[:2] == (3, 11) else (3, 11)
    version = f"{other[0]}.{other[1]}"
    made = subprocess.run(["uv", "venv", "--python", version, str(venv)], capture_output=True, text=True)
    if made.returncode != 0:
        pytest.skip(f"no Python {version} for uv: {made.stderr[-200:]}")
    site = next(venv.glob("lib/python*/site-packages"))
    (site / "agent_only_th_handler_child.py").write_text("MARK = 'from the agent venv'\n")
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent_tools_venv_th.py").write_text(
        "import os, sys\n"
        "import agent_only_th_handler_child\n\n"
        "def read_mark(account_id):\n"
        "    return {'package': agent_only_th_handler_child.MARK, 'env': os.environ['AGENT_ONLY_TH'],\n"
        "            'python': list(sys.version_info[:2]), 'cwd': os.getcwd(), 'account_id': account_id}\n"
    )
    handler = (
        "from agent_tools_venv_th import read_mark\n"
        "from fi.alk.harness.world.runtime import call_agent_tool, settled\n\n"
        "def handle(args, db):\n"
        "    return settled(call_agent_tool(read_mark, args, db, state=False))\n"
    )
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    agent = AgentProcess({"PATH": f"{venv / 'bin'}{os.pathsep}{os.environ['PATH']}", "AGENT_ONLY_TH": "agent-env"}, directory)
    child = start_handler_child(source=source, work_directory=tmp_path / "work", world_index=0, agent=agent)
    try:
        value = HandlerChannel(child.sock).run(handler, "read_mark", {"account_id": "A-1"}, Db(store=None))
    finally:
        child.close()

    assert value == {
        "package": "from the agent venv",
        "env": "agent-env",
        "python": list(other),
        "cwd": os.path.realpath(directory),
        "account_id": "A-1",
    }
    assert "AGENT_ONLY_TH" not in os.environ and sys.version_info[:2] != other
    assert importlib.util.find_spec("agent_only_th_handler_child") is None


def _venv_with_mark(where: Path) -> Path:
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(where)], check=True)
    site = next(where.glob("lib/python*/site-packages"))
    (site / "agent_only_th_pinned.py").write_text("MARK = 'from the agent venv'\n")
    return where


_PINNED_HANDLER = (
    "import sys\n"
    "def handle(args, db):\n"
    "    import agent_only_th_pinned\n"
    "    return {'mark': agent_only_th_pinned.MARK, 'prefix': sys.prefix}\n"
)


def test_the_child_runs_the_venv_the_agent_s_build_made_in_its_directory_whatever_its_path_finds_first(tmp_path):
    """The agent's build made `.venv` in its directory; a `PATH` whose first python is another (here the harness's) does
    not move the child off it. The child reports the interpreter it runs."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    venv = _venv_with_mark(directory / ".venv")
    agent = AgentProcess({"PATH": f"{Path(sys.executable).parent}{os.pathsep}/usr/bin:/bin"}, directory)
    child = start_handler_child(source=None, work_directory=tmp_path / "work", world_index=0, agent=agent)
    try:
        value = HandlerChannel(child.sock).run(_PINNED_HANDLER, "pinned", {}, Db(store=None))
    finally:
        child.close()
    assert value == {"mark": "from the agent venv", "prefix": str(venv)}
    assert child.started is not None and child.started["prefix"] == str(venv)


def _stale_venv(where: Path) -> Path:
    # A venv without the agent's packages: what a `.venv` left in the directory holds when the agent runs elsewhere.
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(where)], check=True)
    return where


def _run_pinned(tmp_path: Path, agent: AgentProcess) -> tuple[Any, HandlerChild]:
    child = start_handler_child(source=None, work_directory=tmp_path / "work", world_index=0, agent=agent)
    try:
        return HandlerChannel(child.sock).run(_PINNED_HANDLER, "pinned", {}, Db(store=None)), child
    finally:
        child.close()


def _hooked(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """The tool tracer as the provider places it in every Python the agent starts (its `sitecustomize`), the agent's
    declared tool in `agent_th_tools`, and the environment that turns it on, with the start's signing token."""
    hook = tmp_path / "hook"
    hook.mkdir()
    harness = Path(handler_child.__file__).parent
    shutil.copy2(harness / "livekit_tool_trace_bootstrap.py", hook / "sitecustomize.py")
    for module in ("simulation_mark_bootstrap.py", "simulation_measure.py", "simulation_worker_events.py"):
        shutil.copy2(harness / module, hook / module)
    (hook / "agent_th_tools.py").write_text("def refund(order_id):\n    return 'refunded'\n")
    trace = tmp_path / "calls.jsonl"
    bindings = [{"name": "refund", "module": "agent_th_tools", "callable": "refund"}]
    environment = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(hook),
        "HARNESS_TOOL_TRACE": str(trace),
        "ALK_TOOL_TRACE_BINDINGS": json.dumps(bindings),
        "ALK_HOOK_AUTH_TOKEN": "th-start-token",
    }
    return trace, environment


def _start(argv: list[str], environment: dict[str, str], directory: Path) -> None:
    """Run what the provider would start for the agent, to the end: its tracer has written its note by then."""
    subprocess.run(argv, env=environment, cwd=directory, check=True, timeout=60)


_ARMS = "import agent_th_tools"


def test_an_exec_d_agent_s_own_record_names_its_interpreter_over_the_run_command_and_a_stale_venv(tmp_path):
    """`env FOO=1 venvA/python ...` (Poetry and entry-point scripts exec the same way): the run command names `env`,
    the directory holds a stale `.venv`, and the agent's own tracer recorded venvA. The child runs on venvA."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    _stale_venv(directory / ".venv")
    real = _venv_with_mark(tmp_path / "app" / ".venv")
    _, environment = _hooked(tmp_path)
    command = ("env", "FOO=1", str(real / "bin" / "python"), "-c", _ARMS)
    _start(list(command), environment, directory)
    value, child = _run_pinned(tmp_path, AgentProcess(environment, directory, command))
    assert value == {"mark": "from the agent venv", "prefix": str(real)}
    assert child.started is not None and child.started["prefix"] == str(real)


def test_a_python_the_agent_starts_on_another_venv_does_not_move_the_child_off_the_agent_s(tmp_path):
    """The agent on venvA starts a tool or stdio MCP server on venvB that imports the same tool module. Both record; the
    agent's process armed first, so venvA wins (the order `uv run --no-sync python` leaves the run command no say in)."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    _stale_venv(directory / ".venv")
    real = _venv_with_mark(tmp_path / "app" / ".venv")
    other = _venv_with_mark(tmp_path / "tool" / ".venv")
    _, environment = _hooked(tmp_path)
    starts_a_tool = f"{_ARMS}; import subprocess; subprocess.run([{str(other / 'bin' / 'python')!r}, '-c', {_ARMS!r}])"
    _start([str(real / "bin" / "python"), "-c", starts_a_tool], environment, directory)
    command = ("uv", "run", "--no-sync", "python", "-m", "agent")
    value, _ = _run_pinned(tmp_path, AgentProcess(environment, directory, command))
    assert value == {"mark": "from the agent venv", "prefix": str(real)}


def test_a_launcher_s_child_agent_is_the_one_its_record_names(tmp_path):
    """A launcher that is itself a Python (hatch / pdm run style), on another interpreter, imports none of the agent's
    tools; the child it starts on venvA does, and records venvA. The run command names the launcher's Python."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    real = _venv_with_mark(tmp_path / "app" / ".venv")
    _, environment = _hooked(tmp_path)
    launches = f"import subprocess; subprocess.run([{str(real / 'bin' / 'python')!r}, '-c', {_ARMS!r}])"
    command = (sys.executable, "-c", launches)
    _start(list(command), environment, directory)
    value, _ = _run_pinned(tmp_path, AgentProcess(environment, directory, command))
    assert value == {"mark": "from the agent venv", "prefix": str(real)}


def test_a_non_python_agent_s_python_helper_records_nothing_and_the_child_falls_back(tmp_path):
    """A shell (or node) agent starts a Python helper on venvB that imports none of the agent's tools: no record, so
    the child takes the fallback, here the first Python on the agent's `PATH`, never the helper's venv."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    helper = _venv_with_mark(tmp_path / "helper" / ".venv")
    on_path = _venv_with_mark(tmp_path / "on-path")
    _, environment = _hooked(tmp_path)
    _start(["sh", "-c", f"{helper / 'bin' / 'python'} -c pass"], environment, directory)
    assert not Path(environment["HARNESS_TOOL_TRACE"] + ".armed").exists()
    environment["PATH"] = f"{on_path / 'bin'}{os.pathsep}/usr/bin:/bin"
    value, _ = _run_pinned(tmp_path, AgentProcess(environment, directory, ("sh", "-c", "node agent.js")))
    assert value["prefix"] == str(on_path)


def test_a_record_without_the_start_s_signature_is_not_read(tmp_path):
    """A record not signed with this start's token (one an earlier start left, or one written by hand) is passed over,
    and the child takes the fallback. The signature is no privilege boundary: the agent's code can read the token and
    sign a record naming another interpreter, but that only changes which of the agent's own interpreters runs its own
    handlers."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    forged = _venv_with_mark(tmp_path / "forged" / ".venv")
    on_path = _venv_with_mark(tmp_path / "on-path")
    _, environment = _hooked(tmp_path)
    record = {"tracer": "declared_tools", "tools": ["refund"], "start": "1"}
    record |= {"executable": str(forged / "bin" / "python"), "prefix": str(forged)}
    Path(environment["HARNESS_TOOL_TRACE"] + ".armed").write_text(json.dumps(record) + "\n")
    environment["PATH"] = f"{on_path / 'bin'}{os.pathsep}/usr/bin:/bin"
    value, _ = _run_pinned(tmp_path, AgentProcess(environment, directory, ("sh", "-c", "node agent.js")))
    assert value["prefix"] == str(on_path)


@pytest.mark.parametrize("call", ["os.execv(python, argv)", "os.execvpe(python, argv, dict(os.environ))"])
def test_a_python_launcher_that_execs_the_agent_gets_the_agent_s_signed_record(tmp_path, call):
    """`poetry run` style: a launcher on another interpreter, itself a Python with the hook, execs the agent on venvA.
    The exec'd agent still gets the start's token, so its signed record names venvA over the run command's Python."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    real = _venv_with_mark(tmp_path / "app" / ".venv")
    _, environment = _hooked(tmp_path)
    python = str(real / "bin" / "python")
    execs = f"import os; python = {python!r}; argv = [python, '-c', {_ARMS!r}]; {call}"
    command = (sys.executable, "-c", execs)
    _start(list(command), environment, directory)
    value, _ = _run_pinned(tmp_path, AgentProcess(environment, directory, command))
    assert value == {"mark": "from the agent venv", "prefix": str(real)}


def _signed_note(environment: dict[str, str], *prefixes: Path) -> None:
    """The note as the hook signs it, one record per prefix, in order, each naming that prefix's `bin/python`."""
    lines = []
    for prefix in prefixes:
        record = {"tracer": "declared_tools", "tools": ["refund"], "start": "1"}
        record |= {"executable": str(prefix / "bin" / "python"), "prefix": str(prefix)}
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        signature = hmac.new(environment["ALK_HOOK_AUTH_TOKEN"].encode(), canonical, hashlib.sha256).hexdigest()
        lines.append(json.dumps({**record, "_alk_sig": signature}) + "\n")
    Path(environment["HARNESS_TOOL_TRACE"] + ".armed").write_text("".join(lines))


def test_a_recorded_interpreter_that_is_no_longer_there_is_not_trusted(tmp_path):
    """A signed record names an interpreter that is gone (its venv removed since): the child takes the fallback, here
    the directory's `.venv`, instead of failing to start."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    venv = _venv_with_mark(directory / ".venv")
    _, environment = _hooked(tmp_path)
    _signed_note(environment, tmp_path / "gone")
    value, _ = _run_pinned(tmp_path, AgentProcess(environment, directory, ("uv", "run", "python", "-m", "agent")))
    assert value == {"mark": "from the agent venv", "prefix": str(venv)}


def test_a_gone_recorded_interpreter_is_passed_over_for_the_next_record(tmp_path):
    """The first signed record names an interpreter that is gone, the next names venvA: venvA wins over the fallback
    (here a stale `.venv` in the directory)."""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    _stale_venv(directory / ".venv")
    real = _venv_with_mark(tmp_path / "app" / ".venv")
    _, environment = _hooked(tmp_path)
    _signed_note(environment, tmp_path / "gone", real)
    value, _ = _run_pinned(tmp_path, AgentProcess(environment, directory, ("uv", "run", "python", "-m", "agent")))
    assert value == {"mark": "from the agent venv", "prefix": str(real)}


def test_without_a_running_process_the_run_command_names_the_interpreter_over_a_stale_venv(tmp_path):
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    _stale_venv(directory / ".venv")
    real = _venv_with_mark(tmp_path / "app" / ".venv")
    agent = AgentProcess({"PATH": "/usr/bin:/bin"}, directory, (str(real / "bin" / "python"), "-m", "agent"))
    value, _ = _run_pinned(tmp_path, agent)
    assert value == {"mark": "from the agent venv", "prefix": str(real)}


def test_without_process_information_the_child_takes_the_directory_venv_then_path(tmp_path):
    """No running process and no Python in the run command (`uv run ...`): the `.venv` in the directory, and without one
    the first Python on the agent's `PATH`. (The directory case is also the test above this group.)"""
    with_venv = tmp_path / "with-venv"
    with_venv.mkdir()
    venv = _venv_with_mark(with_venv / ".venv")
    on_path = _venv_with_mark(tmp_path / "on-path")
    environment = {"PATH": f"{on_path / 'bin'}{os.pathsep}/usr/bin:/bin"}
    uv = ("uv", "run", "--no-sync", "python", "-m", "agent")
    assert _run_pinned(tmp_path, AgentProcess(environment, with_venv, uv))[0]["prefix"] == str(venv)
    bare = tmp_path / "bare"
    bare.mkdir()
    assert _run_pinned(tmp_path, AgentProcess(environment, bare, uv))[0]["prefix"] == str(on_path)


def test_a_child_on_another_interpreter_than_the_agent_s_aborts_and_is_no_refusal_of_the_world(tmp_path, monkeypatch):
    """Whatever puts the child on another interpreter than the one chosen for it, it fails every call with the agent's
    own imports, which would read as the world refusing them. It stops at the start as ours, naming both.
    (Replaces the a9d7fa609 test, which compared against a `.venv` named on `PATH`: the check now compares against the
    interpreter chosen for the child, here the one the agent's tracer recorded.)"""
    directory = tmp_path / "agent-cwd"
    directory.mkdir()
    real = _venv_with_mark(tmp_path / "app" / ".venv")
    _, environment = _hooked(tmp_path)
    _start([str(real / "bin" / "python"), "-c", _ARMS], environment, directory)
    started = handler_child.containment.popen

    def on_the_harness_python(argv, **kwargs):
        return started([sys.executable, *argv[1:]], **kwargs)

    monkeypatch.setattr(handler_child.containment, "popen", on_the_harness_python)
    agent = AgentProcess(environment, directory, ("sh", "-c", "node agent.js"))
    with pytest.raises(CallAborted, match="handler_child_wrong_interpreter") as raised:
        start_handler_child(source=None, work_directory=tmp_path / "work", world_index=0, agent=agent)
    assert sys.prefix in str(raised.value) and str(real) in str(raised.value)


# -- review fixes: what the child's own failures, and the agent's own errors, are -----------------------------------


def test_a_child_that_died_is_never_the_agent_s_refusal_whatever_the_signature_names():
    """The handler child is ours: its death is no answer of the agent's tool, even when the contract says the agent
    refuses by raising RuntimeError (which `CallAborted` is). It escapes the call, for every call after it too, and the
    door answers it as its own failure."""
    from fi.alk.harness.world_door import WORLD_UNREACHABLE, ToolCall

    parent_end, child_end = socket.socketpair()
    child_end.close()  # the child died
    world = ChildWorld(
        store=_Rows(),
        channel=HandlerChannel(parent_end),
        tools=[{"name": "lookup_account"}],
        handlers={"lookup_account": "def handle(args, db):\n    return 1\n"},
        refusal_signature="raises RuntimeError when the account is not found",
    )
    try:
        for _ in range(2):
            with pytest.raises(CallAborted, match="handler_child_failed"):
                world.call("lookup_account", {"account_id": "A-1"})
        assert world.calls == []
        outcome = chat.chat_door(world, None, {}, []).enter(
            ToolCall(action="lookup_account", name="lookup_account", arguments={"account_id": "A-1"})
        )
        assert (outcome.outcome, outcome.refusal_code) == ("faulted", WORLD_UNREACHABLE)
    finally:
        parent_end.close()


_OWN_ERRORS = (
    "import enum\n\n"
    "class Kind(enum.Enum):\n"
    "    MISSING = 'missing'\n\n"
    "class ToolError(Exception):\n"
    "    def __init__(self, message, category):\n"
    "        super().__init__(message)\n"
    "        self.category = category\n\n"
)
_OWN_HANDLERS = {
    "own_category": _OWN_ERRORS + "def handle(args, db):\n    raise ToolError('no such account', category='account_missing')\n",
    "enum_category": _OWN_ERRORS + "def handle(args, db):\n    raise ToolError('no such account', category=Kind.MISSING)\n",
}


def test_an_agent_s_own_tool_error_with_its_own_category_is_a_refusal_in_the_child_as_in_process(tmp_path):
    """An agent's ToolError is matched by name, whatever category it carries: refused in process, and refused the same
    way when the handler runs in the child, never a crash of the world's."""
    from fi.alk.harness.world.runtime import GeneratedWorld

    in_process = GeneratedWorld()
    in_process.handlers = dict(_OWN_HANDLERS)
    child = start_handler_child(source=None, work_directory=tmp_path, world_index=0)
    try:
        world = ChildWorld(
            store=_Rows(), channel=HandlerChannel(child.sock), tools=[], handlers=_OWN_HANDLERS, refusal_signature=""
        )
        for name in _OWN_HANDLERS:
            there, here = world.call(name, {}), in_process.call(name, {})
            assert (there.ok, there.refused, there.refusal_code, there.error) == (False, True, "world_rule", "no such account")
            assert (here.ok, here.refused, here.refusal_code, here.error) == (there.ok, there.refused, there.refusal_code, there.error)
    finally:
        child.close()


_AGENT_FUNCTION = (
    "from fi.alk.harness.world.runtime import call_agent_tool, settled\n\n"
    "def get_order(order_id: str) -> dict:\n"
    "    if order_id == 'boom':\n"
    "        return len(5)\n"
    "    return {'id': order_id}\n\n"
    "def handle(args, db):\n"
    "    return settled(call_agent_tool(get_order, args, db))\n"
)


def test_arguments_the_agent_s_function_cannot_take_are_its_refusal_and_a_crash_in_its_body_is_not(tmp_path):
    """A call the agent's own function cannot be bound to is the caller's mistake, refused as `invalid_input` before the
    body runs; a TypeError the body raises is the tool falling over. The child and the process agree."""
    from fi.alk.harness.world.runtime import GeneratedWorld

    in_process = GeneratedWorld()
    in_process.handlers = {"get_order": _AGENT_FUNCTION}
    in_process.refusal_signature = "returns strings starting with 'Error:'"
    child = start_handler_child(source=None, work_directory=tmp_path, world_index=0)
    try:
        world = ChildWorld(
            store=_Rows(),
            channel=HandlerChannel(child.sock),
            tools=[],
            handlers={"get_order": _AGENT_FUNCTION},
            refusal_signature="returns strings starting with 'Error:'",
        )
        for each in (in_process, world):
            missing = each.call("get_order", {})
            unknown = each.call("get_order", {"order": "O-1"})
            fine = each.call("get_order", {"order_id": "O-1"})
            body = each.call("get_order", {"order_id": "boom"})
            for refused in (missing, unknown):
                assert (refused.ok, refused.refused, refused.refusal_code) == (False, True, "world_rule"), refused
                assert refused.error.startswith("invalid_input: "), refused.error
            assert "order_id" in missing.error and "order" in unknown.error
            assert fine.ok and fine.result == {"id": "O-1"}
            assert (body.ok, body.refused) == (False, False) and body.error.startswith("TypeError"), body
    finally:
        child.close()


def test_a_result_too_large_to_send_fails_only_its_own_call(tmp_path):
    big = "def handle(args, db):\n    return 'x' * (5 * 1024 * 1024)\n"
    small = "def handle(args, db):\n    return 'fine'\n"
    child = start_handler_child(source=None, work_directory=tmp_path, world_index=0)
    try:
        world = ChildWorld(
            store=_Rows(), channel=HandlerChannel(child.sock), tools=[], handlers={"big": big, "small": small},
            refusal_signature="raises ValueError when it cannot answer",
        )
        large = world.call("big", {})
        after = world.call("small", {})
    finally:
        child.close()

    # The tool's answer could not cross: no refusal of the agent's, and the channel still in step for the next call.
    assert (large.ok, large.refused) == (False, False) and "message limit" in large.error, large
    assert after.ok and after.result == "fine"


def test_closing_a_handler_child_closes_this_side_s_socket(tmp_path):
    child = start_handler_child(source=None, work_directory=tmp_path, world_index=0)
    descriptor = child.sock.fileno()
    channel = HandlerChannel(child.sock)
    assert channel.run("def handle(args, db):\n    return 1\n", "one", {}, Db(store=None)) == 1
    child.close()
    with pytest.raises(OSError):
        os.fstat(descriptor)

    parent_end, child_end = socket.socketpair()
    descriptor = parent_end.fileno()
    HandlerChannel(parent_end).close()
    child_end.close()
    with pytest.raises(OSError):
        os.fstat(descriptor)


def _python(version: str) -> str | None:
    found = subprocess.run(
        ["uv", "python", "find", "--no-python-downloads", version], capture_output=True, text=True
    ) if shutil.which("uv") else None
    return found.stdout.strip() if found is not None and found.returncode == 0 else None


@pytest.mark.parametrize("version", ["3.8", "3.9"])
def test_the_child_runs_on_the_oldest_pythons_an_agent_may_use(tmp_path, version):
    python = _python(version)
    if python is None:
        pytest.skip(f"no Python {version} on this machine")
    agent = AgentProcess({"PATH": f"{Path(python).parent}{os.pathsep}/usr/bin:/bin"}, tmp_path)
    handler = (
        "import sys\n"
        "from fi.alk.harness.world.runtime import call_agent_tool, settled\n\n"
        "def where(account_id):\n"
        "    return {'python': list(sys.version_info[:2]), 'account_id': account_id}\n\n"
        "def handle(args, db):\n"
        "    return settled(call_agent_tool(where, args, db))\n"
    )
    child = start_handler_child(source=None, work_directory=tmp_path / "work", world_index=0, agent=agent)
    try:
        value = HandlerChannel(child.sock).run(handler, "where", {"account_id": "A-1"}, Db(store=None))
    finally:
        child.close()

    assert value == {"python": [int(part) for part in version.split(".")], "account_id": "A-1"}
