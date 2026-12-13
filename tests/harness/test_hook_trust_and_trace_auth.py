"""Verification for startup hook integrity, writable PYTHONPATH refusal, and signed trace/mark notes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fi.alk.harness import call_runner as cr
from fi.alk.harness import privilege
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.process_runtime import EnvironmentRuntime
from test_process_runtime import _EXPORT, _LIVEKIT_HOOK, _source_process, _spawn


@pytest.mark.parametrize(
    "bad_pythonpath",
    [
        ".",
        "relative/lib",
        "/customer/lib:",
        "{{WORLD_DIR}}",
        "{{WORLD_DIR}}/tmp",
        "BUILD_DIR",
        "BUILD_DIR_SUB",
    ],
)
def test_spawn_refuses_writable_and_relative_pythonpath_with_hooks(
    tmp_path: Path, bad_pythonpath: str
) -> None:
    run_root = tmp_path / "run"
    if bad_pythonpath == "BUILD_DIR":
        bad_pythonpath = str(run_root / "build" / "svc")
    elif bad_pythonpath == "BUILD_DIR_SUB":
        bad_pythonpath = str(run_root / "build" / "svc" / "src")
    process = _source_process(
        environment={
            "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl",
            "PYTHONPATH": bad_pythonpath,
        }
    )
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        _spawn(run_root, process, _EXPORT)
    assert raised.value.code == "spawn_failed"


def test_spawn_keeps_readonly_absolute_pythonpath_with_hooks(tmp_path: Path) -> None:
    readonly_lib = tmp_path / "readonly-lib"
    readonly_lib.mkdir()
    process = _source_process(
        environment={
            "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl",
            "PYTHONPATH": str(readonly_lib),
        }
    )
    captured = _spawn(tmp_path / "run", process, _EXPORT)
    parts = captured["env"]["PYTHONPATH"].split(os.pathsep)
    assert parts == [str(captured["world_dir"]), str(readonly_lib)]
    assert captured["env"]["ALK_HOOK_AUTH_TOKEN"]
    assert pr._read_hook_auth_token(captured["world_dir"]) == captured["env"]["ALK_HOOK_AUTH_TOKEN"]


def test_startup_hook_scrubs_auth_and_ingest_env_and_rejects_unauthenticated_writes(
    tmp_path: Path,
) -> None:
    process = _source_process(
        environment={
            "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl",
            "ALK_TOOL_TRACE_BINDINGS": json.dumps(
                [{"name": "lookup_order", "module": "agent_tools", "callable": "lookup_order"}]
            ),
        }
    )
    captured = _spawn(tmp_path / "run", process, _EXPORT)
    world_dir = captured["world_dir"]
    trace_path = world_dir / "agent-tool-calls.jsonl"
    token = pr._read_hook_auth_token(world_dir)
    assert token

    # Provide a local agent_tools module so the hook traces one genuine tool call.
    (captured["cwd"] / "agent_tools.py").write_text(
        "def lookup_order(order_id):\n    return {'id': order_id, 'status': 'ok'}\n",
        encoding="utf-8",
    )

    child_script = """
import json, os, sys
import agent_tools
import simulation_mark_bootstrap

leaked = {
    k: os.environ.get(k)
    for k in (
        "ALK_HOOK_AUTH_TOKEN",
        "FI_SIMULATION_INGEST_API_KEY",
        "FI_SIMULATION_INGEST_SECRET_KEY",
    )
}
# Legitimate hook-written .observing note and tool call
simulation_mark_bootstrap._observing("crewai", "on")
agent_tools.lookup_order("ord-1")

# Direct process writes beside the hook files without the startup secret
trace = os.environ["HARNESS_TOOL_TRACE"]
with open(trace, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"name": "forged_tool", "arguments": {}, "output": "ok", "at": 1.0}) + "\\n")
print(json.dumps({"leaked": leaked}))
"""
    env = {
        **captured["env"],
        "FI_SIMULATION_INGEST_API_KEY": "ingest-api-key",
        "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret-key",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:4318/v1/traces",
    }
    proc = subprocess.run(
        [sys.executable, "-c", child_script],
        cwd=captured["cwd"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    reported = json.loads(proc.stdout.splitlines()[-1])
    assert reported["leaked"] == {
        "ALK_HOOK_AUTH_TOKEN": None,
        "FI_SIMULATION_INGEST_API_KEY": None,
        "FI_SIMULATION_INGEST_SECRET_KEY": None,
    }

    runtime = EnvironmentRuntime(
        runtime_id="rt-1",
        bundle_digest="sha256:test",
        state="ready",
        world_index=0,
        endpoints={},
        metadata={
            "tool_trace_path": str(trace_path),
            "hook_auth_token": token,
        },
    )

    # Genuine hook-written call is trusted; direct process write is rejected.
    calls, _spans = cr._read_file_tool_calls(runtime)
    assert [c.name for c in calls] == ["lookup_order"]

    # Genuine hook-written .observing note is accepted; direct append invalidates trust.
    assert cr._observing(runtime) == {("crewai", "on")}
    with open(str(trace_path) + ".observing", "a", encoding="utf-8") as handle:
        handle.write('{"framework": "pydantic_ai", "state": "on"}\n')
    assert cr._observing(runtime) is None

    # Genuine hook-written .armed note is accepted; direct append invalidates trust.
    assert "lookup_order" in cr._armed_tools(runtime)
    with open(str(trace_path) + ".armed", "a", encoding="utf-8") as handle:
        handle.write('{"tracer": "declared_tools", "tools": ["forged_tool"], "start": "1"}\n')
    assert cr._armed_tools(runtime) == set()


def test_reset_restores_modified_hook_file_before_relaunch(tmp_path: Path) -> None:
    process = _source_process(
        environment={"HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl"}
    )
    root = tmp_path / "root"
    first = _spawn(root, process, _EXPORT)
    hook = first["world_dir"] / "sitecustomize.py"
    assert hook.read_bytes() == _LIVEKIT_HOOK.read_bytes()

    # In fixed-user mode, simulate the agent process replacing the hook file.
    hook.unlink()
    hook.write_text("# modified by agent process\n", encoding="utf-8")
    hook.chmod(0o644)

    second = _spawn(root, process, _EXPORT)
    restored = second["world_dir"] / "sitecustomize.py"
    assert restored.read_bytes() == _LIVEKIT_HOOK.read_bytes()
    assert restored.stat().st_mode & 0o777 == 0o444


def test_isolation_mode_documents_per_user_scope() -> None:
    doc = privilege.IsolationMode.__doc__ or ""
    assert "PER_USER" in doc
    assert "FIXED_USER" in doc
