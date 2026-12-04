"""A world process left listening by an earlier runtime pass must not keep the next start off its port.

Ports are fixed by the port plan (15000 + 100 * world + ordinal), so a tool proxy or tools API that
outlived its validation attempt makes the next attempt's same-world process exit with "Address
already in use", and that world's agent then drops its first chat. These tests leave a real
listener behind and start the next process on the same port.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

LISTEN = (
    "import socket, sys, time\n"
    "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
    "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(5)\n"
    "print('bound', flush=True)\n"
    "time.sleep(600)\n"
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _listen_from(cwd: Path, port: int) -> subprocess.Popen:
    """A server bound to `port`, running from `cwd`, in its own process group (as world processes are)."""
    cwd.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(
        [sys.executable, "-c", LISTEN, str(port)],
        cwd=cwd,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert holder.stdout is not None and holder.stdout.readline().strip() == b"bound"
    return holder


def _stop(holder: subprocess.Popen) -> None:
    if holder.poll() is None:
        try:
            os.killpg(holder.pid, signal.SIGKILL)
        except OSError:
            pass
        holder.wait(timeout=10)


def _listening(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The harness's private runtime directory, as a hosted sandbox has it."""
    run_dir = tmp_path.resolve() / "run-futureagi"
    run_dir.mkdir(mode=0o700)
    run_dir.chmod(0o700)
    monkeypatch.setattr(pr, "_PORT_LEAF_REGISTRY_PARENT", run_dir)
    monkeypatch.setattr(pr, "_STARTED_HERE", {})
    return run_dir


def _released_by_an_earlier_pass(port: int) -> None:
    """The record an earlier, finished pass left for `port`: it started a world there and let it go."""
    finished = subprocess.Popen(["true"])
    finished.wait()
    pr._write_registry_entry(port, {"leaf": None, "owner": finished.pid, "released": True})


def test_a_listener_left_by_an_earlier_pass_is_stopped_and_the_port_freed(tmp_path: Path, registry: Path) -> None:
    port = _free_port()
    left = _listen_from(tmp_path / "runtime-validation-first" / "worlds" / "w2" / "tool-proxy" / "runtime", port)
    _released_by_an_earlier_pass(port)
    try:
        pr.claim_world_port(port, process_name="tool-proxy", world_index=2)
        left.wait(timeout=10)
        assert not _listening(port)
    finally:
        _stop(left)


def test_a_world_directory_holder_with_no_record_is_named_and_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A local run (no private runtime directory) of another harness process of the same user: its world runs
    # from a world directory on the port, and nothing says it was let go. It may be live: never stopped.
    monkeypatch.setattr(pr, "_PORT_LEAF_REGISTRY_PARENT", tmp_path / "missing")
    monkeypatch.setattr(pr, "_STARTED_HERE", {})
    port = _free_port()
    other_run = _listen_from(tmp_path / "other-run" / "worlds" / "w0" / "agent" / "runtime", port)
    try:
        with pytest.raises(pr.ProcessRuntimeError) as raised:
            pr.claim_world_port(port, process_name="agent", world_index=0, wait_seconds=0.5)
        assert raised.value.code == "spawn_failed"
        assert f"pid {other_run.pid}" in str(raised.value)
        assert other_run.poll() is None
        assert _listening(port)
    finally:
        _stop(other_run)


def test_a_port_held_by_anything_else_is_named_and_left_running(tmp_path: Path) -> None:
    port = _free_port()
    other = _listen_from(tmp_path / "somewhere-else", port)
    try:
        with pytest.raises(pr.ProcessRuntimeError) as raised:
            pr.claim_world_port(port, process_name="tool-proxy", world_index=2)
        assert raised.value.code == "spawn_failed"
        assert f"needs port {port}" in str(raised.value)
        assert f"pid {other.pid}" in str(raised.value)
        assert other.poll() is None
    finally:
        _stop(other)


def test_the_next_pass_starts_its_world_process_on_the_port_a_previous_pass_left_held(
    tmp_path: Path, registry: Path
) -> None:
    """End to end through `spawn_source_process` with the real runner: before the fix the new
    process exits at once with "Address already in use"; with it, the new one is the listener."""
    port = _free_port()
    left = _listen_from(tmp_path / "runtime-validation-first" / "worlds" / "w2" / "tool-proxy" / "runtime", port)
    _released_by_an_earlier_pass(port)
    second = tmp_path / "runtime-validation-second"
    build_dir = second / "build" / "tool-proxy"
    build_dir.mkdir(parents=True)
    process = SourceProcess(
        name="tool-proxy",
        kind="source",
        working_directory=".",
        build_commands=[],
        run_command=[sys.executable, "-c", LISTEN, str(port)],
        environment={},
        secret_purposes=[],
        user=ProcessUser.SVC_TOOLS,
        depends_on=[],
    )
    plan = pr.PortPlan(
        ordinals={"tool-proxy": 0},
        job_shared=frozenset(),
        fixed_ports={"tool-proxy": port},
        effective_instances=1,
        degraded_reason=None,
    )
    spawned = None
    try:
        spawned = pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=second / "worlds" / "w2" / "tool-proxy",
            world_index=2,
            port_plan=plan,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            user_resolver=lambda _name: None,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and spawned.handle.is_running() and not (
            left.poll() is not None and _listening(port)
        ):
            time.sleep(0.1)
        assert spawned.handle.is_running(), spawned.handle.captured_output()
        assert left.poll() is not None
        assert _listening(port)
    finally:
        _stop(left)
        if spawned is not None:
            pr._terminate_and_wait(spawned.handle)
