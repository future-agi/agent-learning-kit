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


def test_reset_refreshes_hook_auth_token_in_place_and_verifies_trial_2(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    import hashlib
    import hmac
    from types import SimpleNamespace

    def _sign(record: dict, token: str) -> dict:
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        sig = hmac.new(token.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
        return {**record, "_alk_sig": sig}

    world_dir = tmp_path / "w0"
    world_dir.mkdir()
    trace_path = world_dir / "agent-tool-calls.jsonl"
    token_path = pr._hook_auth_token_path(world_dir)
    token_v1 = "token-trial-1-" + "a" * 32
    token_v2 = "token-trial-2-" + "b" * 32
    token_path.write_text(token_v1 + "\n", encoding="utf-8")

    runtime = EnvironmentRuntime(
        runtime_id="rt-reset",
        bundle_digest="sha256:test",
        state=pr.RuntimeState.READY,
        world_index=0,
        endpoints={},
        metadata={
            "tool_trace_path": str(trace_path),
            "hook_auth_token": token_v1,
        },
    )
    # Shallow copy shares the metadata dict (same pattern as clone_world_database).
    shallow = runtime.model_copy()

    # Trial 1: signed with token_v1
    trace_path.write_text(
        json.dumps(_sign({"name": "trial1_tool", "arguments": {}, "output": "ok", "at": 1.0}, token_v1))
        + "\n",
        encoding="utf-8",
    )
    t1_calls, _ = cr._read_file_tool_calls(runtime, strict=True)
    assert [c.name for c in t1_calls] == ["trial1_tool"]

    # Simulate provider.reset() rotating .hook-auth on disk during reset_world().
    provider = pr.ProcessRuntimeProvider()
    provider._manifest = SimpleNamespace(processes=(), capabilities=(), metadata={})
    provider._context = SimpleNamespace(
        work_directory=tmp_path,
        prober=lambda *_a, **_k: True,
        egress_proxies={},
        site_keys={},
    )
    provider._build_output = SimpleNamespace()
    provider._runtimes = {0: runtime}
    provider._world_handles = {0: {}}
    provider._agent_log_path_for = lambda *_a, **_k: None  # type: ignore[method-assign]
    provider._control_handle_for = lambda *_a, **_k: None  # type: ignore[method-assign]

    def _fake_reset_world(*_a, **_k):
        token_path.write_text(token_v2 + "\n", encoding="utf-8")
        return {}, True

    monkeypatch.setattr(pr, "reset_world_surface", lambda *_a, **_k: None)
    monkeypatch.setattr(pr, "reset_world", _fake_reset_world)
    monkeypatch.setattr(pr, "_poll_runtime_health", lambda *_a, **_k: True)

    asyncio.run(provider.reset(runtime, work_directory=tmp_path))

    assert runtime.metadata["hook_auth_token"] == token_v2
    assert shallow.metadata["hook_auth_token"] == token_v2

    # Simulate PermissionError on unlink during _clear_file_tool_calls -> falls back to _TRACE_FROM.
    orig_unlink = Path.unlink

    def _deny_trace_unlink(self: Path, *args, **kwargs):
        if self == trace_path:
            raise PermissionError("owned by agent uid")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _deny_trace_unlink)
    cr._clear_file_tool_calls(runtime)

    # Trial 2 appends a call signed with rotated token_v2 after the prior trial's line.
    with trace_path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                _sign(
                    {"name": "trial2_tool", "arguments": {"n": 2}, "output": "ok", "at": 2.0},
                    token_v2,
                )
            )
            + "\n"
        )

    t2_calls, _ = cr._read_file_tool_calls(runtime, strict=True)
    assert [c.name for c in t2_calls] == ["trial2_tool"]


def test_refresh_hook_auth_token_fails_closed_when_token_file_missing(
    tmp_path: Path, caplog
) -> None:
    import logging

    world_dir = tmp_path / "w0"
    world_dir.mkdir()
    trace_path = world_dir / "agent-tool-calls.jsonl"
    prior_token = "prior-token-" + "c" * 32
    runtime = EnvironmentRuntime(
        runtime_id="rt-missing",
        bundle_digest="sha256:test",
        state=pr.RuntimeState.READY,
        world_index=0,
        endpoints={},
        metadata={
            "tool_trace_path": str(trace_path),
            "hook_auth_token": prior_token,
        },
    )
    provider = pr.ProcessRuntimeProvider()
    with caplog.at_level(logging.WARNING):
        provider._refresh_hook_auth_token(runtime)

    # Prior token is preserved (never popped!) so unsigned lines remain rejected.
    assert runtime.metadata["hook_auth_token"] == prior_token
    assert any("hook auth token missing after reset" in r.message for r in caplog.records)

    trace_path.write_text(
        json.dumps({"name": "unsigned_tool", "arguments": {}, "output": "ok", "at": 1.0})
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(cr._TraceFileReadFailed, match="unreadable record"):
        cr._read_file_tool_calls(runtime, strict=True)


def test_conformance_gate_refreshes_hook_auth_token_for_worlds_0_and_1(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    from types import SimpleNamespace

    w0_dir = tmp_path / "w0"
    w1_dir = tmp_path / "w1"
    w0_dir.mkdir()
    w1_dir.mkdir()
    pr._hook_auth_token_path(w0_dir).write_text("w0-old\n", encoding="utf-8")
    pr._hook_auth_token_path(w1_dir).write_text("w1-old\n", encoding="utf-8")

    rt0 = EnvironmentRuntime(
        runtime_id="rt-0",
        bundle_digest="sha256:test",
        state=pr.RuntimeState.READY,
        world_index=0,
        endpoints={},
        metadata={
            "tool_trace_path": str(w0_dir / "trace.jsonl"),
            "hook_auth_token": "w0-old",
        },
    )
    rt1 = EnvironmentRuntime(
        runtime_id="rt-1",
        bundle_digest="sha256:test",
        state=pr.RuntimeState.READY,
        world_index=1,
        endpoints={},
        metadata={
            "tool_trace_path": str(w1_dir / "trace.jsonl"),
            "hook_auth_token": "w1-old",
        },
    )

    provider = pr.ProcessRuntimeProvider()
    bundle = SimpleNamespace(
        digest="sha256:test",
        runtime=SimpleNamespace(kind=pr.RuntimeKindV2.PROCESS),
        processes=(),
        capabilities={},
        seed=SimpleNamespace(stores={}),
        stores=(),
        declared_ports=(),
        metadata={},
    )
    provider._manifest = bundle
    provider._bundle_digest = "sha256:test"
    provider._effective_ceiling = 2
    provider._conformance_checked = False
    provider._runtimes = {0: rt0, 1: rt1}
    provider._world_handles = {0: {}, 1: {}}
    provider._job_shared_handles = {}
    provider._build_output = SimpleNamespace(
        conformance=None,
        conformance_reason=None,
        effective_ceiling=2,
        degrades=[],
        inputs_digest="sha256:in",
    )

    def _fake_gate(*_a, **_k):
        pr._hook_auth_token_path(w0_dir).write_text("w0-rotated\n", encoding="utf-8")
        pr._hook_auth_token_path(w1_dir).write_text("w1-rotated\n", encoding="utf-8")
        return True, None

    # Exercise Stage 4 in provision() via _provision_sync with minimal stubs.
    monkeypatch.setattr(pr, "run_conformance_gate", _fake_gate)
    monkeypatch.setattr(pr, "write_build_output", lambda *_a, **_k: None)
    monkeypatch.setattr(provider, "_ensure_world", lambda idx: provider._runtimes[idx])
    monkeypatch.setattr(provider, "_check_no_declared_port_listener", lambda *_a: None)
    monkeypatch.setattr(provider, "_mirror_ledger", lambda *_a, **_k: None)
    monkeypatch.setattr(pr, "_poll_runtime_health", lambda *_a, **_k: True)
    monkeypatch.setattr(provider, "_control_handle_for", lambda _idx: None)
    provider._context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=pr.plan_ports(bundle, instances=2),
        credentials={},
        secret_values={},
        secret_purposes={},
        bundle_dir=tmp_path,
        prober=lambda *_a, **_k: True,
    )

    runtimes = asyncio.run(
        provider.provision(
            bundle,
            source=tmp_path,
            bundle_dir=tmp_path,
            work_directory=tmp_path,
            instances=2,
        )
    )
    assert len(runtimes) == 2
    assert provider._runtimes[0].metadata["hook_auth_token"] == "w0-rotated"
    assert provider._runtimes[1].metadata["hook_auth_token"] == "w1-rotated"


def test_mcp_toolbox_adapter_signs_tool_trace_via_simulation_mark_bootstrap(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    import hmac
    import types

    from fi.alk.harness import mcp_toolbox_adapter

    token = "mcp-toolbox-sign-token-" + "d" * 24

    def _sign_hook_record(record: dict) -> dict:
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        sig = hmac.new(token.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
        return {**record, "_alk_sig": sig}

    stub_mod = types.ModuleType("simulation_mark_bootstrap")
    stub_mod.sign_hook_record = _sign_hook_record  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "simulation_mark_bootstrap", stub_mod)

    signed = mcp_toolbox_adapter._sign_hook_record(
        {
            "name": "lookup_order",
            "arguments": {"id": "ORD-1"},
            "output": {"status": "ok"},
            "is_error": False,
            "error": None,
            "at": 123.45,
        }
    )
    assert "_alk_sig" in signed
    assert cr._verify_hook_record(dict(signed), token) is True

    # Tampered line must be rejected by _verify_hook_record.
    tampered = {**signed, "name": "forged_order"}
    assert cr._verify_hook_record(tampered, token) is False

