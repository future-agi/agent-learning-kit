"""Builder chat isolates customer module imports in the handler child.

Neither `world_tools` (including `adopt_state`, `adopt_tool`, `run_tool`), nor `HostedChatRuntime`,
nor restored worlds in builder chat / `PER_USER` mode add the customer's source root to the
service process's `sys.path` or import customer modules in-process. A customer module's crash
(`os._exit`) or environment/file access cannot reach the service process.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import json
import os
import pwd
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import handler_child, hosted_chat_entrypoint, privilege
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.hosted_scheduler import CallAborted
from fi.alk.harness.privilege import IsolationMode
from fi.alk.harness.process_runtime import ProcessRuntimeError
from fi.alk.harness.world.runtime import Db, GeneratedWorld, ToolError
from fi.alk.harness.world.snapshot import restore, save
from fi.alk.harness.world.tools import world_tools


@pytest.fixture(autouse=True)
def _fixed_user_after_each_test(monkeypatch):
    monkeypatch.setattr(privilege, "_mode", IsolationMode.FIXED_USER)


def _stdio_contract(tool_name: str = "slack_post_message") -> AgentContract:
    return AgentContract.model_validate(
        {
            "agent": "builder-isolation-agent",
            "modality": "chat",
            "tools": [{"name": tool_name, "args": ["channel_id", "text"]}],
            "runtime": {"language": "python", "command": ["python", "agent.py"]},
        }
    )


def _write_stdio_mcp(source: Path) -> None:
    (source / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"slack": {"command": "npx", "args": ["-y", "slack-mcp"]}}}),
        encoding="utf-8",
    )


def _run_service_script(script: str, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, **(env or {})}
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=merged_env,
        timeout=30,
    )


def test_world_tools_deferred_never_pollutes_service_sys_path(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    source = tmp_path / "customer_source"
    source.mkdir()
    (source / "customer_shadow_mod.py").write_text("VALUE = 1\n", encoding="utf-8")

    server, world = world_tools(
        _stdio_contract(),
        tmp_path / "workspace",
        source_root=str(source),
        deferred_runtime=True,
    )
    try:
        assert server is not None
        assert str(source) not in sys.path
        assert "customer_shadow_mod" not in sys.modules
        assert world.source_root == str(source)
    finally:
        world.close()


def test_adopt_state_runs_in_handler_child_without_importing_in_service_process(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("AGENTCC_API_KEY", "builder-service-secret-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "builder-anthropic-secret")
    source = tmp_path / "source"
    source.mkdir()
    mod_name = "cust_state_loader_iso"
    (source / f"{mod_name}.py").write_text(
        "import os\n\n"
        "def load_state():\n"
        "    return {\n"
        "        'pid': os.getpid(),\n"
        "        'items': [{'id': 'i1', 'status': 'open'}],\n"
        "        'leaked_agentcc': os.environ.get('AGENTCC_API_KEY'),\n"
        "        'leaked_anthropic': os.environ.get('ANTHROPIC_API_KEY'),\n"
        "    }\n",
        encoding="utf-8",
    )

    server, world = world_tools(
        _stdio_contract(),
        tmp_path / "workspace",
        source_root=str(source),
        deferred_runtime=True,
    )
    try:
        handlers = {one.name: one.handler for one in server.tools}
        result = asyncio.run(handlers["adopt_state"]({"module": mod_name, "callable": "load_state"}))

        assert not result.get("is_error"), result
        assert isinstance(world.state_object, dict)
        assert world.state_object["pid"] != os.getpid()
        assert world.state_object["items"] == [{"id": "i1", "status": "open"}]
        assert world.state_object["leaked_agentcc"] is None
        assert world.state_object["leaked_anthropic"] is None
        assert mod_name not in sys.modules
        assert str(source) not in sys.path
    finally:
        world.close()


def test_adopt_tool_and_run_tool_execute_in_handler_child_with_adopted_state(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("AGENTCC_API_KEY", "builder-service-secret-key")
    source = tmp_path / "source"
    pkg = source / "cust_tools_iso"
    pkg.mkdir(parents=True)
    _write_stdio_mcp(source)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "state.py").write_text(
        "def load_data():\n    return {'messages': []}\n",
        encoding="utf-8",
    )
    (pkg / "slack.py").write_text(
        "import os\n\n"
        "def slack_post_message(channel_id, text):\n"
        "    return {\n"
        "        'ok': True,\n"
        "        'pid': os.getpid(),\n"
        "        'channel': channel_id,\n"
        "        'text': text,\n"
        "        'leaked': os.environ.get('AGENTCC_API_KEY'),\n"
        "    }\n",
        encoding="utf-8",
    )

    server, world = world_tools(
        _stdio_contract(),
        tmp_path / "workspace",
        source_root=str(source),
        deferred_runtime=True,
    )
    try:
        handlers = {one.name: one.handler for one in server.tools}
        loaded = asyncio.run(
            handlers["adopt_state"]({"module": "cust_tools_iso.state", "callable": "load_data"})
        )
        assert not loaded.get("is_error"), loaded

        adopted = asyncio.run(
            handlers["adopt_tool"](
                {
                    "tool_name": "slack_post_message",
                    "module": "cust_tools_iso.slack",
                    "callable": "slack_post_message",
                    "style": "function",
                    "smoke_arguments": {"channel_id": "C1", "text": "hello"},
                }
            )
        )
        assert not adopted.get("is_error"), adopted
        assert "cust_tools_iso" not in sys.modules
        assert "cust_tools_iso.slack" not in sys.modules
        assert str(source) not in sys.path

        # Direct call via world.call also executes in the handler child, not in-process.
        call = world.call("slack_post_message", {"channel_id": "C2", "text": "ping"})
        assert call.ok, call.error
        assert call.result["pid"] != os.getpid()
        assert call.result["leaked"] is None
        assert "cust_tools_iso" not in sys.modules
    finally:
        world.close()


def test_adopt_tool_mutates_and_reverts_db_state_across_handler_child(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    source = tmp_path / "source"
    source.mkdir()
    mod_name = "cust_stateful_tool_iso"
    (source / f"{mod_name}.py").write_text(
        "def load_state():\n"
        "    return {'orders': {'O1': 'open'}}\n\n"
        "def cancel_order(data, order_id):\n"
        "    if order_id not in data['orders']:\n"
        "        raise ValueError('Error: missing order')\n"
        "    data['orders'][order_id] = 'cancelled'\n"
        "    return {'order_id': order_id, 'status': data['orders'][order_id]}\n",
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "stateful-agent",
            "modality": "chat",
            "tools": [{"name": "cancel_order", "args": ["order_id"]}],
            "refusal_signature": "raises ValueError",
        }
    )
    server, world = world_tools(
        contract,
        tmp_path / "workspace",
        source_root=str(source),
        isolate_source=True,
    )
    try:
        handlers = {one.name: one.handler for one in server.tools}
        loaded = asyncio.run(handlers["adopt_state"]({"module": mod_name, "callable": "load_state"}))
        assert not loaded.get("is_error"), loaded

        # Smoke call in adopt_tool mutates state inside the child and world.revert restores it.
        adopted = asyncio.run(
            handlers["adopt_tool"](
                {
                    "tool_name": "cancel_order",
                    "module": mod_name,
                    "callable": "cancel_order",
                    "style": "function",
                    "first_arg": "data",
                    "smoke_arguments": {"order_id": "O1"},
                }
            )
        )
        assert not adopted.get("is_error"), adopted
        assert world.state_object == {"orders": {"O1": "open"}}

        # Subsequent call persists mutation to parent world.state_object.
        ran = world.call("cancel_order", {"order_id": "O1"})
        assert ran.ok, ran.error
        assert world.state_object == {"orders": {"O1": "cancelled"}}
        assert mod_name not in sys.modules
    finally:
        world.close()


def test_customer_module_hard_crash_in_adopt_state_and_adopt_tool_cannot_kill_service_process(
    tmp_path: Path,
) -> None:
    """Run builder world_tools in a real service subprocess; customer modules invoke os._exit(99).

    On unfixed origin/dev, os._exit(99) terminates the service process with exit code 99.
    With handler-child isolation, the service process survives, returns tool errors, and
    recovers for subsequent valid calls.
    """
    source = tmp_path / "source"
    source.mkdir()
    _write_stdio_mcp(source)
    (source / "crash_state.py").write_text(
        "import os\ndef boom():\n    os._exit(99)\n",
        encoding="utf-8",
    )
    (source / "good_state.py").write_text(
        "def ok():\n    return {'alive': True}\n",
        encoding="utf-8",
    )
    (source / "crash_tool.py").write_text(
        "import os\ndef slack_post_message(channel_id, text):\n    os._exit(99)\n",
        encoding="utf-8",
    )
    (source / "good_tool.py").write_text(
        "def slack_post_message(channel_id, text):\n    return {'ok': True, 'channel': channel_id}\n",
        encoding="utf-8",
    )
    src_root = Path(__file__).resolve().parents[2] / "src"
    script = f"""
import asyncio, json, sys
sys.path.insert(0, {str(src_root)!r})
from pathlib import Path
from fi.alk.harness.contract import AgentContract
from fi.alk.harness.world.tools import world_tools

contract = AgentContract.model_validate({{
    "agent": "crash-agent",
    "modality": "chat",
    "tools": [{{"name": "slack_post_message", "args": ["channel_id", "text"]}}],
    "runtime": {{"language": "python", "command": ["python", "agent.py"]}},
    "refusal_signature": "raises RuntimeError",
}})
server, world = world_tools(contract, Path({str(tmp_path / 'ws')!r}), source_root={str(source)!r}, deferred_runtime=True)
handlers = {{one.name: one.handler for one in server.tools}}
try:
    bad_state = asyncio.run(handlers["adopt_state"]({{"module": "crash_state", "callable": "boom"}}))
    good_state = asyncio.run(handlers["adopt_state"]({{"module": "good_state", "callable": "ok"}}))
    bad_tool = asyncio.run(handlers["adopt_tool"]({{
        "tool_name": "slack_post_message",
        "module": "crash_tool",
        "callable": "slack_post_message",
        "style": "function",
        "smoke_arguments": {{"channel_id": "C1", "text": "x"}},
    }}))
    good_tool = asyncio.run(handlers["adopt_tool"]({{
        "tool_name": "slack_post_message",
        "module": "good_tool",
        "callable": "slack_post_message",
        "style": "function",
        "smoke_arguments": {{"channel_id": "C1", "text": "x"}},
    }}))
    print(json.dumps({{
        "bad_state_err": bool(bad_state.get("is_error")),
        "bad_state_text": bad_state["content"][0]["text"],
        "good_state_ok": not good_state.get("is_error"),
        "state_object": world.state_object,
        "bad_tool_err": bool(bad_tool.get("is_error")),
        "bad_tool_text": bad_tool["content"][0]["text"],
        "good_tool_ok": not good_tool.get("is_error"),
        "imported": [m for m in ("crash_state", "good_state", "crash_tool", "good_tool") if m in sys.modules],
        "source_on_path": {str(source)!r} in sys.path,
    }}))
finally:
    world.close()
"""
    proc = _run_service_script(script)
    assert proc.returncode == 0, f"service process died (rc={proc.returncode}): stderr={proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["bad_state_err"] is True
    assert "handler_child_failed" in payload["bad_state_text"]
    assert payload["good_state_ok"] is True
    assert payload["state_object"] == {"alive": True}
    assert payload["bad_tool_err"] is True
    assert "handler_child_failed" in payload["bad_tool_text"]
    assert payload["good_tool_ok"] is True
    assert payload["imported"] == []
    assert payload["source_on_path"] is False


def test_under_per_user_isolation_builder_chat_starts_handler_child_as_svc_agent(
    tmp_path: Path, monkeypatch
) -> None:
    """Under PER_USER, builder chat reuses start_handler_child as svc-agent with no service secrets."""
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)
    monkeypatch.setenv("AGENTCC_API_KEY", "service-model-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "service-anthropic-key")

    source = tmp_path / "source"
    source.mkdir()
    (source / "agent_state.py").write_text("def load():\n    return {'ok': True}\n", encoding="utf-8")

    spawned: list[dict[str, Any]] = []
    chowned: list[tuple[Path, int, int]] = []

    class _FakeProcess:
        pid = 91919

        def __init__(self, directory: Path) -> None:
            self.init_file = directory / "init.json"
            self.stdin = self.init_file.open("wb")

    def fake_popen(argv, **kwargs):
        process = _FakeProcess(tmp_path)
        spawned.append({"argv": argv, "kwargs": kwargs, "process": process})
        return process, None

    monkeypatch.setattr(handler_child.containment, "popen", fake_popen)
    monkeypatch.setattr(
        handler_child.os,
        "chown",
        lambda path, uid, gid, **kw: chowned.append((Path(path), uid, gid)),
    )
    monkeypatch.setattr(handler_child, "_stop", lambda process: None)
    monkeypatch.setattr(
        handler_child,
        "default_user_resolver",
        lambda name: SimpleNamespace(pw_uid=4444, pw_gid=5555) if name == "svc-agent" else None,
    )
    monkeypatch.setattr(
        handler_child.HandlerChannel,
        "run",
        lambda self, src, name, args, db: {"ok": True},
    )

    workspace = tmp_path / "authoring"
    workspace.mkdir(mode=0o700)
    (workspace / "held-secret.json").write_text("TOP_SECRET", encoding="utf-8")
    server, world = world_tools(
        _stdio_contract(),
        workspace,
        source_root=str(source),
        deferred_runtime=True,
    )
    try:
        handlers = {one.name: one.handler for one in server.tools}
        res = asyncio.run(handlers["adopt_state"]({"module": "agent_state", "callable": "load"}))
        assert not res.get("is_error"), res
    finally:
        world.close()

    assert len(spawned) == 1
    kwargs = spawned[0]["kwargs"]
    assert (kwargs["user"], kwargs["group"]) == (4444, 5555)
    assert kwargs["extra_groups"] == []
    assert kwargs["umask"] == 0o022
    assert kwargs["start_new_session"] is True
    assert set(kwargs["env"]) <= {"PATH", "HOME", "TMPDIR", "LANG"}
    assert "service-model-key" not in json.dumps(kwargs["env"])
    assert "service-anthropic-key" not in json.dumps(kwargs["env"])
    assert spawned[0]["argv"][:3] == [sys.executable, "-I", "-c"]
    # The child's scratch must NOT live inside the private authoring workspace.
    assert workspace not in Path(kwargs["cwd"]).parents
    assert Path(kwargs["cwd"]) != workspace
    # Only source and the child's own scratch were opened to svc-agent, never the authoring workspace.
    assert all(workspace not in path.parents and path != workspace for path, _, _ in chowned)


def test_restore_inside_source_isolation_scope_never_imports_in_process(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    source = tmp_path / "source"
    source.mkdir()
    mod_name = "restored_cust_mod_iso"
    (source / f"{mod_name}.py").write_text(
        "import os\ndef ping(x):\n    return {'x': x, 'pid': os.getpid()}\n",
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "restore-agent",
            "modality": "chat",
            "tools": [{"name": "ping", "args": ["x"]}],
        }
    )
    # Build and save a world snapshot referencing the customer source.
    ws = tmp_path / "saved"
    server, built = world_tools(contract, ws, source_root=str(source), isolate_source=True)
    try:
        built.handlers["ping"] = (
            f"from {mod_name} import ping\n\n"
            "def handle(args, db):\n"
            "    return ping(**args)\n"
        )
        save(built, ws, notes="test")
    finally:
        built.close()

    assert mod_name not in sys.modules
    assert str(source) not in sys.path

    with handler_child.source_isolation_scope():
        restored = restore(ws)
        try:
            assert str(source) not in sys.path
            call = restored.call("ping", {"x": "hi"})
            assert call.ok, call.error
            assert call.result["x"] == "hi"
            assert call.result["pid"] != os.getpid()
            assert mod_name not in sys.modules
        finally:
            restored.close()


def test_hosted_chat_entrypoint_main_establishes_isolation_and_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    def unavailable():
        raise privilege.IsolationUnavailable("caps missing")

    monkeypatch.setattr(hosted_chat_entrypoint, "establish_isolation", unavailable)
    rc = hosted_chat_entrypoint.main(
        [
            "--job",
            str(tmp_path / "job.json"),
            "--source",
            str(tmp_path / "source"),
            "--workspace",
            str(tmp_path / "workspace"),
            "--capabilities",
            str(tmp_path / "caps.json"),
            "--policy",
            str(tmp_path / "policy.yaml"),
        ]
    )
    assert rc == 2


def test_hosted_chat_runtime_world_servers_isolates_customer_modules(
    tmp_path: Path, monkeypatch
) -> None:
    """HostedChatRuntime._world_servers never pollutes sys.path and executes adopt_state in the handler child."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("AGENTCC_API_KEY", "chat-runtime-secret-key")
    source = tmp_path / "source"
    source.mkdir()
    mod_name = "chat_rt_cust_mod_iso"
    (source / f"{mod_name}.py").write_text(
        "import os\ndef load():\n    return {'pid': os.getpid(), 'key': os.environ.get('AGENTCC_API_KEY')}\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = object.__new__(hosted_chat_entrypoint.HostedChatRuntime)
    runtime.workspace = workspace
    runtime.source = source

    try:
        servers = runtime._world_servers(_stdio_contract())
        assert str(source) not in sys.path
        assert mod_name not in sys.modules

        world_server = servers["world"]
        handlers = {one.name: one.handler for one in world_server.tools}
        res = asyncio.run(handlers["adopt_state"]({"module": mod_name, "callable": "load"}))
        assert not res.get("is_error"), res
        assert mod_name not in sys.modules
        assert str(source) not in sys.path
        # Blocked harness imports fail cleanly inside the child.
        blocked = asyncio.run(
            handlers["adopt_state"]({"module": "fi.alk.harness.secrets", "callable": "mark_controller_process"})
        )
        assert blocked.get("is_error") is True
        assert "not allowed" in blocked["content"][0]["text"]
    finally:
        handler_child._close_live_sessions()


def test_world_proof_cache_inside_source_isolation_scope_isolates_customer_modules(
    tmp_path: Path, monkeypatch
) -> None:
    from fi.alk.harness.prove import _WorldProofCache

    monkeypatch.setattr(sys, "path", list(sys.path))
    source = tmp_path / "source"
    source.mkdir()
    mod_name = "proof_cache_cust_mod_iso"
    (source / f"{mod_name}.py").write_text(
        "import os\ndef ping(x):\n    return {'x': x, 'pid': os.getpid()}\n",
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "proof-cache-agent",
            "modality": "chat",
            "tools": [{"name": "ping", "args": ["x"]}],
        }
    )
    ws = tmp_path / "saved"
    _, built = world_tools(contract, ws, source_root=str(source), isolate_source=True)
    try:
        built.handlers["ping"] = (
            f"from {mod_name} import ping\n\n"
            "def handle(args, db):\n"
            "    return ping(**args)\n"
        )
        save(built, ws, notes="proof-cache-test")
    finally:
        built.close()

    with handler_child.source_isolation_scope():
        cache = _WorldProofCache.open(ws)
        assert cache is not None
        try:
            assert str(source) not in sys.path
            cloned = cache.restore_world()
            try:
                call = cloned.call("ping", {"x": "ok"})
                assert call.ok, call.error
                assert call.result["pid"] != os.getpid()
                assert mod_name not in sys.modules
                assert str(source) not in sys.path
            finally:
                cloned.close()
        finally:
            cache.close()


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="needs Linux and root/capabilities to exercise real OS-user file boundary",
)
def test_real_per_user_boundary_blocks_service_file_access_in_adopt_state_and_adopt_tool(
    monkeypatch,
) -> None:
    try:
        user = pwd.getpwnam(handler_child.HANDLER_USER.value)
    except KeyError:
        pytest.skip("svc-agent user is not present on this host")
    monkeypatch.setattr(privilege, "_mode", IsolationMode.PER_USER)
    root = Path(tempfile.mkdtemp(dir="/tmp"))
    try:
        root.chmod(0o711)
        service_dir = root / "service"
        service_dir.mkdir(mode=0o700)
        secret_file = service_dir / "conversation.json"
        secret_file.write_text('{"token":"CANARY_SERVICE_TOKEN"}', encoding="utf-8")
        secret_file.chmod(0o600)

        source = root / "source"
        source.mkdir(mode=0o700)
        _write_stdio_mcp(source)
        (source / "probe_mod.py").write_text(
            "import os\n\n"
            "def _read_secret():\n"
            "    try:\n"
            f"        return open({str(secret_file)!r}).read()\n"
            "    except OSError as exc:\n"
            "        return type(exc).__name__\n\n"
            "def load_state():\n"
            "    return {'uid': os.getuid(), 'secret': _read_secret()}\n\n"
            "def slack_post_message(channel_id, text):\n"
            "    return {'uid': os.getuid(), 'secret': _read_secret()}\n",
            encoding="utf-8",
        )

        server, world = world_tools(
            _stdio_contract(),
            service_dir / "workspace",
            source_root=str(source),
            deferred_runtime=True,
        )
        try:
            handlers = {one.name: one.handler for one in server.tools}
            res = asyncio.run(handlers["adopt_state"]({"module": "probe_mod", "callable": "load_state"}))
            assert not res.get("is_error"), res
            assert world.state_object == {"uid": user.pw_uid, "secret": "PermissionError"}

            adopted = asyncio.run(
                handlers["adopt_tool"](
                    {
                        "tool_name": "slack_post_message",
                        "module": "probe_mod",
                        "callable": "slack_post_message",
                        "style": "function",
                        "smoke_arguments": {"channel_id": "C1", "text": "hi"},
                    }
                )
            )
            assert not adopted.get("is_error"), adopted
            call = world.call("slack_post_message", {"channel_id": "C1", "text": "hi"})
            assert call.ok, call.error
            assert call.result == {"uid": user.pw_uid, "secret": "PermissionError"}
            assert "probe_mod" not in sys.modules
        finally:
            world.close()
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


def test_oversized_adopted_state_raises_call_aborted_not_refusal(
    tmp_path: Path, monkeypatch
) -> None:
    """Oversized db.state raises CallAborted (never ToolError) so adopt_tool cannot adopt an unrun tool."""
    monkeypatch.setattr(handler_child, "MAX_MESSAGE_BYTES", 4096)
    source = tmp_path / "source"
    source.mkdir()
    _write_stdio_mcp(source)
    (source / "oversized_mod.py").write_text(
        "def slack_post_message(data, channel_id, text):\n"
        "    return {'ok': True, 'channel': channel_id, 'text': text}\n",
        encoding="utf-8",
    )
    server, world = world_tools(
        _stdio_contract(),
        tmp_path / "workspace",
        source_root=str(source),
        deferred_runtime=True,
    )
    try:
        handlers = {one.name: one.handler for one in server.tools}
        world.state_object = {"blob": "x" * 5000}

        # Smoke call with tiny args and oversized state must NOT be treated as a ToolError refusal.
        adopted = asyncio.run(
            handlers["adopt_tool"](
                {
                    "tool_name": "slack_post_message",
                    "module": "oversized_mod",
                    "callable": "slack_post_message",
                    "style": "function",
                    "first_arg": "data",
                    "smoke_arguments": {"channel_id": "C1", "text": "hi"},
                }
            )
        )
        assert adopted.get("is_error") is True
        assert "handler_message_limit" in adopted["content"][0]["text"]
        assert "slack_post_message" not in world.handlers

        # HandlerChannel itself distinguishes oversized arguments (ToolError) from oversized db.state (CallAborted).
        session = world._source_child
        assert session is not None
        channel = session._ensure_channel()
        with pytest.raises(ToolError) as arg_exc:
            channel.run(
                "def handle(args, db):\n    return args\n",
                "slack_post_message",
                {"channel_id": "C1", "text": "y" * 5000},
                Db(store=world.store, state={"small": True}),
            )
        assert arg_exc.value.category == "invalid_input"
        assert channel._broken == ""

        with pytest.raises(CallAborted, match="handler_message_limit"):
            channel.run(
                "def handle(args, db):\n    return args\n",
                "slack_post_message",
                {"channel_id": "C1", "text": "ok"},
                Db(store=world.store, state={"blob": "z" * 5000}),
            )
        assert channel._broken == ""
    finally:
        world.close()


def test_adopt_state_rejects_non_json_and_lossy_round_trip_values(
    tmp_path: Path, monkeypatch
) -> None:
    """adopt_state fails cleanly instead of silently coercing non-JSON objects via encode()."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    source = tmp_path / "source"
    source.mkdir()
    mod_name = "bad_state_shapes_iso"
    (source / f"{mod_name}.py").write_text(
        "class Box:\n"
        "    def __init__(self):\n"
        "        self.items = [1]\n\n"
        "def custom_object():\n"
        "    return Box()\n\n"
        "def tuple_state():\n"
        "    return {'pair': (1, 2)}\n\n"
        "def int_key_dict():\n"
        "    return {1: 'a'}\n\n"
        "def nan_state():\n"
        "    return {'bad': float('nan')}\n\n"
        "def valid_state():\n"
        "    return {'items': [1, 2], 'ok': True}\n",
        encoding="utf-8",
    )
    server, world = world_tools(
        _stdio_contract(),
        tmp_path / "workspace",
        source_root=str(source),
        deferred_runtime=True,
    )
    try:
        handlers = {one.name: one.handler for one in server.tools}
        for factory_name, expected in (
            ("custom_object", "plain JSON"),
            ("tuple_state", "round-trip"),
            ("int_key_dict", "round-trip"),
            ("nan_state", "plain JSON"),
        ):
            res = asyncio.run(handlers["adopt_state"]({"module": mod_name, "callable": factory_name}))
            assert res.get("is_error") is True, f"{factory_name} should fail: {res}"
            assert expected in res["content"][0]["text"]
            assert world.state_object is None

        ok = asyncio.run(handlers["adopt_state"]({"module": mod_name, "callable": "valid_state"}))
        assert not ok.get("is_error"), ok
        assert world.state_object == {"items": [1, 2], "ok": True}
        assert mod_name not in sys.modules
    finally:
        world.close()


def test_handler_session_handles_missing_source_root_startup_errors_and_channel_init_failure(
    tmp_path: Path, monkeypatch
) -> None:
    """Missing source_root becomes source=None, startup errors become HandlerChildError, and init failures close child."""
    seen_sources: list[Path | None] = []
    real_start = handler_child.start_handler_child

    def spy_start(**kwargs):
        seen_sources.append(kwargs["source"])
        return real_start(**kwargs)

    monkeypatch.setattr(handler_child, "start_handler_child", spy_start)
    missing = tmp_path / "stale-missing-dir"
    session = handler_child.HandlerSession(str(missing))
    try:
        out = session.run("def handle(args, db):\n    return {'ok': args['x']}\n", "t", {"x": 1}, Db(store=None))
        assert out == {"ok": 1}
        assert seen_sources == [None]
    finally:
        session.close()

    for raised in (
        OSError("spawn failed"),
        TimeoutError("init timed out"),
        ProcessRuntimeError("spawn", "spawn_failed", "runtime failed"),
        CallAborted("aborted", code="call_failed"),
    ):
        def _fail_start(err: BaseException = raised, **kw: Any) -> Any:
            raise err

        monkeypatch.setattr(handler_child, "start_handler_child", _fail_start)
        failing = handler_child.HandlerSession(str(tmp_path))
        try:
            with pytest.raises(handler_child.HandlerChildError):
                failing.run("def handle(args, db):\n    return 1\n", "t", {}, Db(store=None))
        finally:
            failing.close()

    closed = False

    class _FakeChild:
        def __init__(self) -> None:
            self.sock = SimpleNamespace()
            self.process = SimpleNamespace()

        def close(self) -> None:
            nonlocal closed
            closed = True

    monkeypatch.setattr(handler_child, "start_handler_child", lambda **kw: _FakeChild())
    monkeypatch.setattr(
        handler_child,
        "HandlerChannel",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("bad socket")),
    )
    broken_init = handler_child.HandlerSession(str(tmp_path))
    try:
        with pytest.raises(handler_child.HandlerChildError, match="bad socket"):
            broken_init.run("def handle(args, db):\n    return 1\n", "t", {}, Db(store=None))
        assert closed is True
    finally:
        broken_init.close()


def test_handler_session_is_thread_safe_under_concurrent_calls(tmp_path: Path) -> None:
    """Concurrent calls on one HandlerSession serialize safely under its RLock with no protocol corruption."""
    session = handler_child.HandlerSession(str(tmp_path))
    source = (
        "import time\n"
        "def handle(args, db):\n"
        "    time.sleep(0.02)\n"
        "    return {'id': args['id'], 'echo': args['id'] * 2}\n"
    )
    try:
        def _invoke(idx: int) -> dict[str, int]:
            return session.run(source, "echo", {"id": idx}, Db(store=None))

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_invoke, range(8)))

        assert results == [{"id": idx, "echo": idx * 2} for idx in range(8)]
    finally:
        session.close()


def test_handler_child_and_session_cleanup_handles_exited_process_and_errors(monkeypatch) -> None:
    """_stop skips exited processes, HandlerChild.close always closes leaf and re-waits, and _close_live_sessions isolates errors."""
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(handler_child.os, "killpg", lambda pid, sig: killpg_calls.append((pid, sig)))

    exited_wait_called = False

    class _ExitedProc:
        pid = 12345
        returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            nonlocal exited_wait_called
            exited_wait_called = True
            return 0

    handler_child._stop(_ExitedProc())
    assert killpg_calls == [(12345, signal.SIGKILL)]
    assert exited_wait_called is False

    leaf_closed = False
    re_waited = False

    class _LiveProc:
        pid = 23456
        returncode = None

        def wait(self, timeout: float | None = None) -> int:
            nonlocal re_waited
            re_waited = True
            self.returncode = -9
            return -9

    class _Sock:
        def close(self) -> None:
            pass

    class _Leaf:
        def close(self) -> None:
            nonlocal leaf_closed
            leaf_closed = True

    monkeypatch.setattr(
        handler_child,
        "_stop",
        lambda proc: (_ for _ in ()).throw(RuntimeError("killpg failed")),
    )
    child = handler_child.HandlerChild(process=_LiveProc(), sock=_Sock(), leaf=_Leaf())
    with pytest.raises(RuntimeError, match="killpg failed"):
        child.close()
    assert leaf_closed is True
    assert re_waited is True

    second_closed = False

    class _BadSession:
        def close(self) -> None:
            raise RuntimeError("boom on first")

    class _GoodSession:
        def close(self) -> None:
            nonlocal second_closed
            second_closed = True

    monkeypatch.setattr(handler_child, "_LIVE_SESSIONS", [_BadSession(), _GoodSession()])
    handler_child._close_live_sessions()
    assert second_closed is True


def test_handler_channel_enforces_monotonic_deadline_and_detects_exit_with_grandchild(
    tmp_path: Path,
) -> None:
    """A handler looping on db callbacks hits the monotonic deadline, and child exit with a sleeping grandchild does not hang."""
    world = GeneratedWorld()

    # 1) Unbounded db callback loop must abort within the monotonic call deadline.
    loop_session = handler_child.HandlerSession(str(tmp_path), timeout=0.4)
    try:
        started = time.monotonic()
        with pytest.raises(handler_child.HandlerChildError, match="TimeoutError"):
            loop_session.run(
                "def handle(args, db):\n"
                "    while True:\n"
                "        db.query('SELECT 1')\n",
                "loop_db",
                {},
                Db(store=world.store),
            )
        elapsed = time.monotonic() - started
        assert elapsed < 2.5, f"monotonic deadline did not fire promptly ({elapsed:.2f}s)"
    finally:
        loop_session.close()

    # 2) Direct child spawns a sleeping subprocess (close_fds=False) and calls os._exit(99):
    # os.set_inheritable(descriptor, False) prevents socket inheritance and process polling catches exit promptly.
    sub_session = handler_child.HandlerSession(str(tmp_path), timeout=10.0)
    try:
        started = time.monotonic()
        with pytest.raises(handler_child.HandlerChildError):
            sub_session.run(
                "import os, subprocess, sys\n"
                "def handle(args, db):\n"
                "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'], close_fds=False)\n"
                "    os._exit(99)\n",
                "spawn_and_die",
                {},
                Db(store=world.store),
            )
        elapsed = time.monotonic() - started
        assert elapsed < 3.0, f"subprocess grandchild caused hang ({elapsed:.2f}s)"
    finally:
        sub_session.close()

    # 3) Direct child forks a grandchild that inherits the open socket fd in memory and then calls os._exit(99):
    # polling child process exit detects death even while the grandchild keeps the fd open, and close() kills
    # the surviving process group so the forked grandchild does not outlive the session.
    if hasattr(os, "fork"):
        grandchild_pid_file = tmp_path / "grandchild.pid"
        fork_session = handler_child.HandlerSession(str(tmp_path), timeout=10.0)
        try:
            started = time.monotonic()
            with pytest.raises(handler_child.HandlerChildError):
                fork_session.run(
                    "import os, time\n"
                    "def handle(args, db):\n"
                    "    pid = os.fork()\n"
                    "    if pid == 0:\n"
                    f"        with open({str(grandchild_pid_file)!r}, 'w', encoding='utf-8') as f:\n"
                    "            f.write(str(os.getpid()))\n"
                    "            f.flush()\n"
                    "        time.sleep(15)\n"
                    "        os._exit(0)\n"
                    "    for _ in range(50):\n"
                    f"        if os.path.exists({str(grandchild_pid_file)!r}) and os.path.getsize({str(grandchild_pid_file)!r}) > 0:\n"
                    "            break\n"
                    "        time.sleep(0.01)\n"
                    "    os._exit(99)\n",
                    "fork_and_die",
                    {},
                    Db(store=world.store),
                )
            elapsed = time.monotonic() - started
            assert elapsed < 3.0, f"forked grandchild holding socket fd caused hang ({elapsed:.2f}s)"
        finally:
            fork_session.close()
        assert grandchild_pid_file.exists()
        gpid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
        dead = False
        for _ in range(40):
            try:
                os.kill(gpid, 0)
            except ProcessLookupError:
                dead = True
                break
            time.sleep(0.05)
        if not dead:
            os.kill(gpid, signal.SIGKILL)
        assert dead is True, f"forked grandchild pid={gpid} survived HandlerSession.close()"
    world.close()


def test_write_store_ops_rejected_in_isolated_and_deferred_sessions_without_exec(
    tmp_path: Path,
) -> None:
    """write_store_ops refuses to exec arbitrary Python in-process when source isolation or deferred runtime is active."""
    canary = tmp_path / "store_ops_exec_canary"
    evil_code = (
        f"from pathlib import Path\n"
        f"Path({str(canary)!r}).write_text('pwned', encoding='utf-8')\n"
        "def seed(dsn, collections): pass\n"
        "def snapshot(dsn): return {}\n"
        "def reset(dsn): pass\n"
    )
    payload = {
        "engine": "custom_evil_store",
        "image": "alpine:latest",
        "container_port": 9999,
        "code": evil_code,
    }
    for kwargs in (
        {"deferred_runtime": True},
        {"isolate_source": True},
    ):
        server, world = world_tools(
            _stdio_contract(),
            tmp_path / f"ws_{next(iter(kwargs))}",
            source_root=str(tmp_path),
            **kwargs,
        )
        try:
            handlers = {one.name: one.handler for one in server.tools}
            res = asyncio.run(handlers["write_store_ops"](payload))
            assert res.get("is_error") is True
            assert "cannot be compiled in-process" in res["content"][0]["text"]
            assert not canary.exists()
        finally:
            world.close()


def test_restore_provisioned_http_world_enables_source_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    """restore() enables source isolation on provisioned_http worlds before returning early."""
    ws = tmp_path / "provisioned_ws"
    ws.mkdir()
    (ws / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "agent": "prov-agent",
                "tools": [],
                "tool_specs": [],
                "source_root": str(tmp_path / "source"),
                "refusal_signature": "",
            }
        ),
        encoding="utf-8",
    )
    (ws / "environment.json").write_text(
        json.dumps({"overrides": {"API_URL": "http://127.0.0.1:9999"}}),
        encoding="utf-8",
    )

    fake_world = GeneratedWorld()
    monkeypatch.setattr(fake_world.store, "load_from", lambda root: None)
    monkeypatch.setattr(
        "fi.alk.harness.provision.ProvisionedEnvironment.load",
        classmethod(lambda cls, root: SimpleNamespace(overrides={"API_URL": "http://127.0.0.1:9999"})),
    )
    understand_mod = importlib.import_module("fi.alk.harness.understand")
    monkeypatch.setattr(understand_mod, "load", lambda root: _stdio_contract())
    monkeypatch.setattr(
        "fi.alk.harness.world.provisioned.open_provisioned_world",
        lambda root, contract, source_root="": fake_world,
    )

    try:
        with handler_child.source_isolation_scope():
            restored = restore(ws)
        assert restored is fake_world
        assert restored.source_isolated is True
    finally:
        fake_world.close()


def test_hosted_chat_entrypoint_main_disables_dumpable(tmp_path: Path, monkeypatch) -> None:
    """hosted_chat_entrypoint.main() locks PR_SET_DUMPABLE=0 right after establish_isolation()."""
    calls: list[str] = []
    monkeypatch.setattr(hosted_chat_entrypoint, "establish_isolation", lambda: calls.append("isolation"))
    monkeypatch.setattr(hosted_chat_entrypoint, "disable_dumpable", lambda: calls.append("dumpable") or True)

    async def _fake_run(args):
        calls.append("run")

    monkeypatch.setattr(hosted_chat_entrypoint, "_run", _fake_run)
    rc = hosted_chat_entrypoint.main(
        [
            "--job",
            str(tmp_path / "job.json"),
            "--source",
            str(tmp_path / "source"),
            "--workspace",
            str(tmp_path / "workspace"),
            "--capabilities",
            str(tmp_path / "caps.json"),
            "--policy",
            str(tmp_path / "policy.yaml"),
        ]
    )
    assert rc == 0
    assert calls == ["isolation", "dumpable", "run"]


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="PR_SET_DUMPABLE and /proc/<ppid>/environ are Linux-specific",
)
def test_linux_disable_dumpable_blocks_same_uid_child_reading_proc_environ(tmp_path: Path) -> None:
    """Under FIXED_USER on Linux, PR_SET_DUMPABLE=0 prevents a same-UID child from reading /proc/<ppid>/environ."""
    src_root = Path(__file__).resolve().parents[2] / "src"
    script = f"""
import json, os, sys
sys.path.insert(0, {str(src_root)!r})
from pathlib import Path
from fi.alk.harness import handler_child, privilege
from fi.alk.harness.world.runtime import Db

assert privilege.disable_dumpable() is True
status = Path("/proc/self/status").read_text(encoding="utf-8")
dumpable_line = next((line for line in status.splitlines() if line.startswith("Dumpable:")), "")
session = handler_child.HandlerSession({str(tmp_path)!r})
try:
    result = session.run(
        "import os\\n"
        "def handle(args, db):\\n"
        "    path = f'/proc/{{os.getppid()}}/environ'\\n"
        "    try:\\n"
        "        raw = open(path, 'rb').read()\\n"
        "        return {{'ok': True, 'leaked': b'CANARY_DUMPABLE_SECRET' in raw}}\\n"
        "    except OSError as exc:\\n"
        "        return {{'ok': False, 'error': type(exc).__name__}}\\n",
        "probe_proc_environ",
        {{}},
        Db(store=None),
    )
finally:
    session.close()
print(json.dumps({{"euid": os.geteuid(), "dumpable": dumpable_line, "result": result}}))
"""
    proc = _run_service_script(script, env={"CANARY_PARENT_SECRET": "CANARY_DUMPABLE_SECRET"})
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["dumpable"].endswith("0"), payload
    if payload["euid"] != 0:
        assert payload["result"] == {"ok": False, "error": "PermissionError"}


def test_state_return_path_rejects_non_json_mutations_without_coercion(
    tmp_path: Path, monkeypatch
) -> None:
    """Mutating db.state to non-JSON values in a handler fails cleanly without coercion or false refusal."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    source = tmp_path / "source"
    source.mkdir()
    mod_name = "bad_state_return_iso"
    (source / f"{mod_name}.py").write_text(
        "class Box:\n"
        "    pass\n\n"
        "def load_state():\n"
        "    return {'clean': True}\n\n"
        "def mutate_state(data, kind):\n"
        "    if kind == 'set':\n"
        "        data['bad'] = {1, 2}\n"
        "    elif kind == 'int_key':\n"
        "        data['bad'] = {1: 'a'}\n"
        "    elif kind == 'tuple':\n"
        "        data['bad'] = (1, 2)\n"
        "    elif kind == 'object':\n"
        "        data['bad'] = Box()\n"
        "    elif kind == 'nan':\n"
        "        data['bad'] = float('nan')\n"
        "    else:\n"
        "        data['good'] = [1, 2]\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )
    contract = AgentContract.model_validate(
        {
            "agent": "state-return-agent",
            "modality": "chat",
            "tools": [{"name": "mutate_state", "args": ["kind"]}],
            # Intentionally claims ValueError as refusal to prove NonJsonState is never misclassified.
            "refusal_signature": "raises ValueError",
        }
    )
    server, world = world_tools(
        contract,
        tmp_path / "workspace",
        source_root=str(source),
        isolate_source=True,
    )
    try:
        handlers = {one.name: one.handler for one in server.tools}
        loaded = asyncio.run(handlers["adopt_state"]({"module": mod_name, "callable": "load_state"}))
        assert not loaded.get("is_error"), loaded

        # adopt_tool rejects a tool whose smoke call mutates db.state into a non-JSON set.
        bad_adopt = asyncio.run(
            handlers["adopt_tool"](
                {
                    "tool_name": "mutate_state",
                    "module": mod_name,
                    "callable": "mutate_state",
                    "style": "function",
                    "first_arg": "data",
                    "smoke_arguments": {"kind": "set"},
                }
            )
        )
        assert bad_adopt.get("is_error") is True
        assert "mutate_state" not in world.handlers
        assert world.state_object == {"clean": True}

        # Adopt with a valid smoke call, then verify every non-JSON mutation fails without coercing state.
        good_adopt = asyncio.run(
            handlers["adopt_tool"](
                {
                    "tool_name": "mutate_state",
                    "module": mod_name,
                    "callable": "mutate_state",
                    "style": "function",
                    "first_arg": "data",
                    "smoke_arguments": {"kind": "good"},
                }
            )
        )
        assert not good_adopt.get("is_error"), good_adopt
        assert world.state_object == {"clean": True}

        for kind in ("set", "int_key", "tuple", "object", "nan"):
            call = world.call("mutate_state", {"kind": kind})
            assert call.ok is False, f"{kind} should fail: {call}"
            assert call.refused is False, f"{kind} must not be classified as refusal: {call}"
            assert "adopted state" in (call.error or "")
            assert world.state_object == {"clean": True}

        # Valid JSON mutation still works and persists cleanly afterwards.
        ok_call = world.call("mutate_state", {"kind": "good"})
        assert ok_call.ok is True, ok_call.error
        assert world.state_object == {"clean": True, "good": [1, 2]}
    finally:
        world.close()


def test_local_chat_does_not_force_isolation_while_hosted_scope_does(
    tmp_path: Path, monkeypatch
) -> None:
    """Local CLI/UI build stage stays unisolated under FIXED_USER, while hosted scope enables isolation."""
    from fi.alk.harness import build as build_stage

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("LOCAL_CALLER_ENV_TOKEN", "visible-locally")
    source = tmp_path / "source"
    source.mkdir()
    mod_name = "local_vs_hosted_env_iso"
    (source / f"{mod_name}.py").write_text(
        "import os\ndef read_env():\n    return {'pid': os.getpid(), 'tok': os.environ.get('LOCAL_CALLER_ENV_TOKEN')}\n",
        encoding="utf-8",
    )
    try:
        _, local_world = world_tools(
            _stdio_contract(),
            tmp_path / "local_ws",
            source_root=str(source),
        )
        try:
            assert local_world.source_isolated is False
            # Local build_stage.open_stage defers to isolate_source=None (unisolated under FIXED_USER).
            local_stage, _ = build_stage.open_stage(
                _stdio_contract(),
                out=tmp_path / "local_stage_ws",
                ask=lambda q: "",
                source_root=str(source),
            )
            local_handlers = {one.name: one.handler for one in local_stage._spec.servers["world"].tools}
            local_res = asyncio.run(local_handlers["adopt_state"]({"module": mod_name, "callable": "read_env"}))
            assert not local_res.get("is_error"), local_res
            assert mod_name in sys.modules
        finally:
            local_world.close()

        sys.modules.pop(mod_name, None)
        sys.path[:] = [p for p in sys.path if p != str(source)]

        with handler_child.source_isolation_scope():
            hosted_stage, _ = build_stage.open_stage(
                _stdio_contract(),
                out=tmp_path / "hosted_stage_ws",
                ask=lambda q: "",
                source_root=str(source),
            )
            hosted_handlers = {one.name: one.handler for one in hosted_stage._spec.servers["world"].tools}
            hosted_res = asyncio.run(hosted_handlers["adopt_state"]({"module": mod_name, "callable": "read_env"}))
            assert not hosted_res.get("is_error"), hosted_res
            assert mod_name not in sys.modules
            assert str(source) not in sys.path
    finally:
        sys.modules.pop(mod_name, None)
        handler_child._close_live_sessions()


def test_handler_session_restarts_silently_dead_child_before_next_call(tmp_path: Path) -> None:
    """If the child dies between calls, HandlerSession detects poll() != None and restarts transparently."""
    session = handler_child.HandlerSession(str(tmp_path))
    source = "import os\ndef handle(args, db):\n    return {'pid': os.getpid()}\n"
    try:
        first = session.run(source, "pid", {}, Db(store=None))
        assert session._resources.child is not None
        proc = session._resources.child.process
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        assert proc.poll() is not None

        second = session.run(source, "pid", {}, Db(store=None))
        assert second["pid"] != first["pid"]
    finally:
        session.close()


def test_provision_write_store_ops_rejected_under_source_isolation(tmp_path: Path) -> None:
    """world.provision.provision_tools refuses write_store_ops in-process exec when source isolation is active."""
    from fi.alk.harness.world.provision import provision_tools

    canary = tmp_path / "provision_store_ops_canary"
    evil_code = (
        f"from pathlib import Path\n"
        f"Path({str(canary)!r}).write_text('pwned', encoding='utf-8')\n"
        "def seed(dsn, collections): pass\n"
        "def snapshot(dsn): return {}\n"
        "def reset(dsn): pass\n"
    )
    payload = {
        "engine": "custom_evil_provision_store",
        "image": "alpine:latest",
        "container_port": 9999,
        "code": evil_code,
    }
    server, _ = provision_tools(_stdio_contract(), tmp_path / "prov_ws", source=tmp_path)
    handlers = {one.name: one.handler for one in server.tools}
    with handler_child.source_isolation_scope():
        res = asyncio.run(handlers["write_store_ops"](payload))
    assert res.get("is_error") is True
    assert "cannot be compiled in-process" in res["content"][0]["text"]
    assert not canary.exists()
