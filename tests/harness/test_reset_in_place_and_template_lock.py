"""Regression tests for in-place reset handle preservation and template DB reset locking:
1. A failed `in_place=True` reset must preserve kept per-world handles so the
   subsequent `keep_processes=False` retry terminates them instead of hitting
   `claim_world_port` with "a running world in this sandbox holds it".
2. Concurrent `_reset_template_database` calls on the same Postgres `(host, port)`
   must be serialized so cluster-wide catalog updates (e.g. `REVOKE SET ON PARAMETER`)
   do not fail with `tuple concurrently updated`.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_v2 import (
    BaselineStrategy,
    ManagedEngine,
    ManagedProcess,
    ProcessUser,
    SourceProcess,
)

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


def _spawn_listener(log_path: Path, port: int) -> pr.PopenProcess:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", LISTEN, str(port)],
        cwd=log_path.parent,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert proc.stdout is not None and proc.stdout.readline().strip() == b"bound"
    return pr.PopenProcess(popen=proc, log_path=log_path)


def _stop_popen(handle: pr.PopenProcess) -> None:
    if handle.popen.poll() is None:
        try:
            os.killpg(handle.popen.pid, signal.SIGKILL)
        except OSError:
            pass
        handle.popen.wait(timeout=10)


def _make_in_place_manifest() -> SimpleNamespace:
    db = ManagedProcess(
        name="db",
        engine=ManagedEngine.POSTGRES,
        version="16",
        user=ProcessUser.SVC_DATA,
    )
    agent = SourceProcess(
        name="agent",
        working_directory=".",
        run_command=["python", "-c", "pass"],
        user=ProcessUser.SVC_AGENT,
        depends_on=["db"],
    )
    return SimpleNamespace(
        processes=[db, agent],
        capabilities={
            "pg": SimpleNamespace(protocol="postgres", service="db", port_key="db")
        },
        seed=SimpleNamespace(
            stores=[
                SimpleNamespace(
                    capability="pg",
                    baseline=SimpleNamespace(
                        strategy=BaselineStrategy.TEMPLATE_DATABASE
                    ),
                    sentinel=SimpleNamespace(query="SELECT 1", expected="1"),
                )
            ]
        ),
        metadata={},
        runtime=SimpleNamespace(control_service="agent"),
    )


def test_failed_in_place_reset_preserves_kept_handles_for_full_respawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path.resolve() / "run-futureagi"
    run_dir.mkdir(mode=0o700)
    run_dir.chmod(0o700)
    monkeypatch.setattr(pr, "_PORT_LEAF_REGISTRY_PARENT", run_dir)
    monkeypatch.setattr(pr, "_STARTED_HERE", {})

    agent_port = _free_port()
    db_port = _free_port()
    manifest = _make_in_place_manifest()
    port_plan = pr.PortPlan(
        ordinals={"db": 0, "agent": 1},
        job_shared=frozenset({"db"}),
        fixed_ports={"db": db_port, "agent": agent_port},
        effective_instances=3,
        degraded_reason=None,
    )

    agent_handle = _spawn_listener(tmp_path / "w2" / "agent.log", agent_port)
    try:
        pr.record_port_leaf(agent_port, None, agent_handle)

        db_handle = SimpleNamespace(is_running=lambda: True)
        provider = pr.ProcessRuntimeProvider()
        provider._manifest = manifest
        provider._bundle_digest = "sha256:test"
        provider._build_output = SimpleNamespace(
            stores=[
                SimpleNamespace(
                    process_name="db",
                    strategy=BaselineStrategy.TEMPLATE_DATABASE,
                    path=None,
                )
            ]
        )
        provider._job_shared_handles = {
            "db": pr.SpawnedWorldProcess(
                process_name="db", handle=db_handle, port=db_port, world_index=None
            )
        }
        provider._world_handles = {
            2: {
                "db": provider._job_shared_handles["db"],
                "agent": pr.SpawnedWorldProcess(
                    process_name="agent",
                    handle=agent_handle,
                    port=agent_port,
                    world_index=2,
                ),
            }
        }
        runtime = pr.EnvironmentRuntime(
            runtime_id="rt-2",
            world_index=2,
            bundle_digest="sha256:test",
            state=pr.RuntimeState.READY,
            endpoints={},
            metadata={},
        )
        provider._runtimes = {2: runtime}
        provider._context = pr.SpawnContext(
            work_directory=tmp_path,
            port_plan=port_plan,
            credentials={
                "db": pr.EngineCredentials(username="postgres", password="pw")
            },
            secret_values={},
            secret_purposes={},
            require_declared_user=False,
        )

        seal_calls = 0

        def fake_seal_world_store(*args, **kwargs):
            nonlocal seal_calls
            seal_calls += 1
            if seal_calls == 1:
                raise pr.ProcessRuntimeError(
                    "reset",
                    "store_statement_failed",
                    "db: tuple concurrently updated",
                    process="db",
                    domain=pr.FailureDomain.INFRASTRUCTURE,
                )
            return None

        def fake_spawn_world(
            manifest_arg, *, world_index, context, shared_handles=None
        ):
            pr.claim_world_port(
                agent_port, process_name="agent", world_index=world_index
            )
            new_handle = SimpleNamespace(is_running=lambda: True)
            handles = {
                **(shared_handles or {}),
                "agent": pr.SpawnedWorldProcess(
                    process_name="agent",
                    handle=new_handle,
                    port=agent_port,
                    world_index=world_index,
                ),
            }
            return pr.WorldSpawnResult(handles=handles, endpoints={})

        monkeypatch.setattr(pr, "_seal_world_store", fake_seal_world_store)
        monkeypatch.setattr(pr, "spawn_world", fake_spawn_world)
        monkeypatch.setattr(pr, "_check_all_sentinels", lambda *a, **kw: True)
        monkeypatch.setattr(pr, "_poll_runtime_health", lambda *a, **kw: True)

        with pytest.raises(pr.ProcessRuntimeError, match="tuple concurrently updated"):
            provider._reset_sync(runtime, keep_processes=True)

        assert "agent" in provider._world_handles[2]

        # Retry with keep_processes=False must terminate the kept agent before claiming its port.
        provider._reset_sync(runtime, keep_processes=False)
        assert not agent_handle.is_running()
    finally:
        _stop_popen(agent_handle)


def test_reset_template_database_serializes_concurrent_calls_on_same_engine() -> None:
    db_port = _free_port()
    admin_creds = pr.EngineCredentials(
        username="postgres", password="pw", world_secret="secret"
    )
    active = 0
    max_active = 0
    guard = threading.Lock()
    barrier = threading.Barrier(4)

    def racing_sql_runner(
        *, host, port, user, password, dbname, statement, read_only=False
    ):
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
            concurrent = active > 1
        try:
            if "REVOKE SET ON PARAMETER" in statement:
                time.sleep(0.02)
                if concurrent:
                    raise RuntimeError("ERROR:  tuple concurrently updated")
            return []
        finally:
            with guard:
                active -= 1

    def reset_one(world_index: int) -> None:
        barrier.wait(timeout=5)
        role = pr.EngineCredentials(
            username=f"alk_w{world_index}", password=f"pw{world_index}"
        )
        reader = pr.EngineCredentials(
            username=f"alk_r{world_index}", password=f"rpw{world_index}"
        )
        pr._reset_template_database(
            host="localhost",
            port=db_port,
            credentials=admin_creds,
            world_db=f"w{world_index}",
            template_db="alk_baseline_db",
            sql_runner=racing_sql_runner,
            process_name="db",
            isolate=True,
            role=role,
            reader=reader,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(reset_one, i) for i in range(4)]
        for fut in futures:
            fut.result(timeout=10)

    assert max_active == 1
