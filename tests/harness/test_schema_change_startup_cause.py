"""Tests for classifying world-database schema-change errors at service start-up."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from fi.alk.harness import hosted_scheduler as hs
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.bundle_v2 import BUNDLE_V2_SCHEMA_VERSION, EnvironmentBundleV2
from fi.alk.harness.job import FailureCause, FailureDomain, HarnessFailure, HarnessStage


class _FakeHandle:
    def __init__(self, output: str = "", *, running: bool = True) -> None:
        self._output = output
        self._running = running

    def is_running(self) -> bool:
        return self._running

    def captured_output(self) -> str:
        return self._output


def _manifest(
    *,
    with_postgres: bool = True,
    with_started_check: bool = False,
    mutate: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> EnvironmentBundleV2:
    processes: list[dict[str, Any]] = []
    capabilities: dict[str, Any] = {}
    seed_stores: list[dict[str, Any]] = []
    tools_depends: list[str] = []
    agent_depends: list[str] = ["tools-api"]

    if with_postgres:
        processes.append(
            {
                "name": "postgres",
                "kind": "managed",
                "engine": "postgres",
                "version": "16",
                "user": "svc-data",
                "depends_on": [],
            }
        )
        capabilities["database"] = {
            "protocol": "postgres",
            "service": "postgres",
            "configuration_name": "DATABASE_URL",
        }
        seed_stores.append(
            {
                "capability": "database",
                "migrations": [],
                "seed_files": [],
                "baseline": {
                    "strategy": "template_database",
                    "inputs_digest": "sha256:" + "a" * 64,
                },
                "sentinel": {"query": "SELECT 1", "expected": "1"},
            }
        )
        tools_depends.append("postgres")
        agent_depends.insert(0, "postgres")

    tools_proc: dict[str, Any] = {
        "name": "tools-api",
        "kind": "source",
        "working_directory": "services/tools-api",
        "build_commands": [],
        "run_command": ["python3", "server.py"],
        "environment": {
            "DATABASE_URL": "{{DATABASE_URL}}" if with_postgres else "",
            "PORT": "{{PORT_tools-api}}",
        },
        "secret_purposes": [],
        "user": "svc-tools",
        "depends_on": tools_depends,
    }
    if with_started_check:
        tools_proc["started_check"] = {
            "log_marker": "READY",
            "timeout_seconds": 5,
        }
    processes.append(tools_proc)
    processes.append(
        {
            "name": "agent",
            "kind": "source",
            "working_directory": ".",
            "build_commands": [],
            "run_command": ["python3", "agent.py"],
            "environment": {
                "TOOLS_API_URL": "{{TOOLS_API_URL}}",
            },
            "secret_purposes": ["target_provider"],
            "user": "svc-agent",
            "depends_on": agent_depends,
        }
    )

    readiness: list[dict[str, Any]] = []
    if not with_started_check:
        capabilities["tools"] = {
            "protocol": "http",
            "service": "tools-api",
            "configuration_name": "TOOLS_API_URL",
        }
        readiness.append(
            {
                "capability": "tools",
                "path": "/health",
                "timeout_seconds": 5,
                "interval_seconds": 0.1,
            }
        )
    else:
        capabilities["agent_http"] = {
            "protocol": "http",
            "service": "agent",
            "configuration_name": "TOOLS_API_URL",
        }

    body: dict[str, Any] = {
        "schema_version": BUNDLE_V2_SCHEMA_VERSION,
        "name": "demo",
        "digest": "sha256:" + "0" * 64,
        "runtime": {
            "kind": "process",
            "control_service": "agent",
            "evidence_seam": "http_tool",
        },
        "processes": processes,
        "capabilities": capabilities,
        "readiness": readiness,
        "seed": {"stores": seed_stores},
        "provenance": {
            "source_kind": "repository",
            "repository": "org/repo",
            "source_digest": "c" * 64,
        },
        "metadata": {},
    }
    if mutate is not None:
        body = mutate(body)
    return EnvironmentBundleV2.model_validate(body)


@pytest.mark.parametrize(
    "log_line",
    [
        "psycopg.errors.InsufficientPrivilege: permission denied for schema public\n",
        "ERROR:  permission denied for schema public (CREATE TABLE IF NOT EXISTS)\n",
        "pg error: must be owner of table orders (SQLSTATE 42501)\n",
        "error: permission denied for table orders { code: '42501' }\n",
    ],
)
def test_tools_api_exit_with_schema_change_error_sets_environment_cause(
    log_line: str,
) -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    handle = _FakeHandle(log_line, running=False)
    spawned = pr.SpawnedWorldProcess("tools-api", handle, 15001, 0)

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=spawned,
            prober=lambda **kwargs: False,
            sleep=lambda _: None,
        )

    assert excinfo.value.code == "spawn_failed"
    assert excinfo.value.domain is FailureDomain.ENVIRONMENT
    assert excinfo.value.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


def test_tools_api_timeout_with_sqlstate_42501_sets_environment_cause() -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    handle = _FakeHandle(
        "sqlalchemy.exc.ProgrammingError: (psycopg.errors.InsufficientPrivilege) "
        "permission denied for schema public\n",
        running=True,
    )
    spawned = pr.SpawnedWorldProcess("tools-api", handle, 15001, 0)
    ticks = {"t": 0.0}

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=spawned,
            prober=lambda **kwargs: False,
            clock=lambda: ticks["t"],
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )

    assert excinfo.value.code == "depends_on_timeout"
    assert excinfo.value.domain is FailureDomain.ENVIRONMENT
    assert excinfo.value.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


def test_started_check_exit_and_timeout_classify_schema_change_error() -> None:
    manifest = _manifest(with_started_check=True)
    plan = pr.plan_ports(manifest, instances=1)
    exited_handle = _FakeHandle(
        "ERROR: SQLSTATE 42501 permission denied\n", running=False
    )
    spawned_exit = pr.SpawnedWorldProcess("tools-api", exited_handle, 15001, 0)

    with pytest.raises(pr.ProcessRuntimeError) as exit_exc:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=spawned_exit,
            sleep=lambda _: None,
        )
    assert exit_exc.value.domain is FailureDomain.ENVIRONMENT
    assert exit_exc.value.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED

    stalled_handle = _FakeHandle(
        "ERROR: permission denied for schema public\n", running=True
    )
    spawned_stall = pr.SpawnedWorldProcess("tools-api", stalled_handle, 15001, 0)
    ticks = {"t": 0.0}
    with pytest.raises(pr.ProcessRuntimeError) as stall_exc:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=spawned_stall,
            clock=lambda: ticks["t"],
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )
    assert stall_exc.value.domain is FailureDomain.ENVIRONMENT
    assert stall_exc.value.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


def test_poll_runtime_health_fails_fast_when_source_service_exits_with_schema_error() -> (
    None
):
    manifest = _manifest()
    runtime = pr.EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="abc1234",
        state=pr.RuntimeState.PREPARING,
        endpoints={
            "tools": pr.RuntimeEndpoint(
                capability="tools",
                protocol="http",
                address="http://127.0.0.1:15001",
            )
        },
    )
    dead_tools = _FakeHandle(
        "ERROR: permission denied for schema public\n", running=False
    )
    live_agent = _FakeHandle("", running=True)
    slept: list[float] = []

    healthy = pr._poll_runtime_health(
        manifest,
        runtime,
        prober=lambda **kwargs: False,
        control_handle=live_agent,
        handles={"tools-api": dead_tools, "agent": live_agent},
        clock=lambda: 0.0,
        sleep=slept.append,
    )

    assert healthy is False
    assert slept == []
    assert runtime.unhealthy_cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


def test_unrelated_42501_number_or_non_postgres_bundle_is_not_misclassified() -> None:
    manifest_pg = _manifest()
    plan_pg = pr.plan_ports(manifest_pg, instances=1)
    port_handle = _FakeHandle("Server failed binding to port 42501\n", running=False)
    spawned_port = pr.SpawnedWorldProcess("tools-api", port_handle, 15001, 0)

    with pytest.raises(pr.ProcessRuntimeError) as port_exc:
        pr.wait_for_dependency(
            manifest_pg,
            "tools-api",
            world_index=0,
            port_plan=plan_pg,
            spawned=spawned_port,
            prober=lambda **kwargs: False,
            sleep=lambda _: None,
        )
    assert port_exc.value.cause is not FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED

    manifest_no_pg = _manifest(with_postgres=False)
    plan_no_pg = pr.plan_ports(manifest_no_pg, instances=1)
    no_pg_handle = _FakeHandle(
        "ERROR: permission denied for schema public\n", running=False
    )
    spawned_no_pg = pr.SpawnedWorldProcess("tools-api", no_pg_handle, 15001, 0)

    with pytest.raises(pr.ProcessRuntimeError) as no_pg_exc:
        pr.wait_for_dependency(
            manifest_no_pg,
            "tools-api",
            world_index=0,
            port_plan=plan_no_pg,
            spawned=spawned_no_pg,
            prober=lambda **kwargs: False,
            sleep=lambda _: None,
        )
    assert no_pg_exc.value.cause is not FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


def test_scheduler_does_not_retry_schema_change_cause_and_preserves_cause() -> None:
    exc = hs.NoWorldsAvailable(
        "1/1 worlds unhealthy",
        code="spawn_failed",
        domain=FailureDomain.ENVIRONMENT,
        cause=FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED,
    )
    failure = hs._abort_from_no_worlds(exc)
    assert failure.domain == FailureDomain.ENVIRONMENT.value
    assert failure.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED

    scheduler = hs.HostedScheduler.__new__(hs.HostedScheduler)
    scenario = SimpleNamespace(scenario_key="s1", scenario_id="id-1")
    outcome = scheduler._fault(
        scenario,  # type: ignore[arg-type]
        world_index=0,
        attempt=1,
        failure=failure,
        sub_goals=(),
    )
    assert isinstance(outcome, hs.ResultReceipt)
    assert outcome.failure is failure

    hf = HarnessFailure(
        domain=FailureDomain.ENVIRONMENT,
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        code="spawn_failed",
        message="service schema change refused",
        retryable=False,
        cause=FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED,
    )
    dumped = hf.model_dump(mode="json")
    assert dumped["cause"] == "service_schema_change_refused"
    assert "42501" not in dumped["cause"]
