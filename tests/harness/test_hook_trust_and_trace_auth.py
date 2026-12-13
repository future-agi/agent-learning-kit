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


def test_spawned_python_child_workers_retain_hook_auth_and_ingest_while_scrubbing_environ(
    tmp_path: Path,
) -> None:
    """LiveKit-style multiprocessing spawn and subprocess Python children must still
    sign tool calls / marks and access cached ingest credentials, while user code in
    both parent and child sees a scrubbed os.environ."""
    world_dir = tmp_path / "world"
    world_dir.mkdir()
    harness_dir = Path(pr.__file__).resolve().parent
    (world_dir / "sitecustomize.py").write_text(
        (harness_dir / "livekit_tool_trace_bootstrap.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    for mod_name in (
        "simulation_mark_bootstrap.py",
        "simulation_measure.py",
        "simulation_worker_events.py",
    ):
        (world_dir / mod_name).write_text(
            (harness_dir / mod_name).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    trace_path = world_dir / "agent-tool-calls.jsonl"
    token = "child-worker-secret-token-7777"
    out_json = tmp_path / "result.json"

    parent_script = tmp_path / "parent_worker.py"
    parent_script.write_text(
        """
import json
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path

import simulation_mark_bootstrap as boot
import simulation_worker_events as events


def _mp_child(trace_file: str, out_file: str) -> None:
    import json as _json
    import os as _os
    from pathlib import Path as _Path
    import simulation_mark_bootstrap as _boot

    call_rec = _boot.sign_hook_record(
        {"name": "mp_tool", "arguments": {"x": 1}, "output": "ok", "at": 1.0}
    )
    with open(trace_file, "a", encoding="utf-8") as _f:
        _f.write(_json.dumps(call_rec) + "\\n")
    armed_rec = _boot.sign_hook_record(
        {"tracer": "declared_tools", "tools": ["mp_tool"], "start": "1"}
    )
    with open(trace_file + ".armed", "a", encoding="utf-8") as _f:
        _f.write(_json.dumps(armed_rec) + "\\n")
    _boot._observing("crewai", "on")
    _Path(out_file).write_text(
        _json.dumps(
            {
                "env_token": _os.environ.get("ALK_HOOK_AUTH_TOKEN"),
                "env_api": _os.environ.get("FI_SIMULATION_INGEST_API_KEY"),
                "env_secret": _os.environ.get("FI_SIMULATION_INGEST_SECRET_KEY"),
                "ingest": list(_boot.get_ingest_credentials() or ()),
            }
        )
    )


if __name__ == "__main__":
    trace_file = sys.argv[1]
    out_file = sys.argv[2]
    mp_out = str(Path(out_file).with_suffix(".mp.json"))

    # 1. Multiprocessing spawn child (same mechanism LiveKit job executors use)
    ctx = multiprocessing.get_context("spawn")
    proc = ctx.Process(target=_mp_child, args=(trace_file, mp_out))
    proc.start()
    proc.join(timeout=20)
    assert proc.exitcode == 0, f"mp child failed: {proc.exitcode}"

    # 2. Subprocess Python child (standard hooked spawn)
    sub = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, os; "
                "import simulation_mark_bootstrap as b; "
                f"rec = b.sign_hook_record({{'name': 'sub_tool', 'arguments': {{}}, 'output': 'ok', 'at': 2.0}}); "
                f"open({trace_file!r}, 'a', encoding='utf-8').write(json.dumps(rec) + chr(10)); "
                "print(json.dumps({"
                "'env_token': os.environ.get('ALK_HOOK_AUTH_TOKEN'), "
                "'env_api': os.environ.get('FI_SIMULATION_INGEST_API_KEY'), "
                "'ingest': list(b.get_ingest_credentials() or ())"
                "}))"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )

    # 3. Negative security controls: non-Python child, -S, -I, -E, and stripped PYTHONPATH must NOT receive secrets
    sh_env = subprocess.run(
        ["/bin/sh", "-c", "printf '%s|%s' \\"$ALK_HOOK_AUTH_TOKEN\\" \\"$FI_SIMULATION_INGEST_API_KEY\\""],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout
    neg_s = subprocess.run(
        [sys.executable, "-S", "-c", "import os; print(os.environ.get('ALK_HOOK_AUTH_TOKEN') or '')"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()
    neg_i = subprocess.run(
        [sys.executable, "-I", "-c", "import os; print(os.environ.get('ALK_HOOK_AUTH_TOKEN') or '')"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()
    neg_e = subprocess.run(
        [sys.executable, "-E", "-c", "import os; print(os.environ.get('ALK_HOOK_AUTH_TOKEN') or '')"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()
    stripped_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    neg_no_pypath = subprocess.run(
        [sys.executable, "-c", "import os; print(os.environ.get('ALK_HOOK_AUTH_TOKEN') or '')"],
        env=stripped_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()

    Path(out_file).write_text(
        json.dumps(
            {
                "parent_env_token": os.environ.get("ALK_HOOK_AUTH_TOKEN"),
                "mp": json.loads(Path(mp_out).read_text()),
                "sub": json.loads(sub.stdout.strip().splitlines()[-1]),
                "sh_env": sh_env,
                "neg_s": neg_s,
                "neg_i": neg_i,
                "neg_e": neg_e,
                "neg_no_pypath": neg_no_pypath,
            }
        )
    )
""",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "PYTHONPATH": str(world_dir),
        "ALK_HOOK_AUTH_TOKEN": token,
        "FI_SIMULATION_INGEST_API_KEY": "fi-ingest-key-child",
        "FI_SIMULATION_INGEST_SECRET_KEY": "fi-ingest-secret-child",
        "HARNESS_TOOL_TRACE": str(trace_path),
    }
    proc = subprocess.run(
        [sys.executable, str(parent_script), str(trace_path), str(out_json)],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    data = json.loads(out_json.read_text(encoding="utf-8"))

    # Parent & both hooked children have scrubbed os.environ yet valid cached ingest creds
    assert data["parent_env_token"] is None
    assert data["mp"]["env_token"] is None
    assert data["mp"]["env_api"] is None
    assert data["mp"]["env_secret"] is None
    assert data["mp"]["ingest"] == ["fi-ingest-key-child", "fi-ingest-secret-child"]
    assert data["sub"]["env_token"] is None
    assert data["sub"]["env_api"] is None
    assert data["sub"]["ingest"] == ["fi-ingest-key-child", "fi-ingest-secret-child"]

    # Non-Python / -S / -I / -E / stripped-PYTHONPATH children NEVER receive secrets
    assert data["sh_env"] == "|"
    assert data["neg_s"] == ""
    assert data["neg_i"] == ""
    assert data["neg_e"] == ""
    assert data["neg_no_pypath"] == ""

    # Both spawned children's tool calls, .observing, and .armed marks pass CallRunner HMAC verification
    runtime = EnvironmentRuntime(
        runtime_id="rt-child",
        bundle_digest="sha256:test",
        state="ready",
        world_index=0,
        endpoints={},
        metadata={
            "tool_trace_path": str(trace_path),
            "hook_auth_token": token,
        },
    )
    calls, _spans = cr._read_file_tool_calls(runtime)
    assert [c.name for c in calls] == ["mp_tool", "sub_tool"]
    assert cr._observing(runtime) == {("crewai", "on")}
    assert "mp_tool" in cr._armed_tools(runtime)

