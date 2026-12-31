"""The execution half of the provisioner (`process_runtime.py`), per `hosted-execution-seams.md`
v1.12 §2b/§3/§4/§5. Manifests here are built directly through `EnvironmentBundleV2.model_validate` —
no digest sealing, no on-disk bundle — since every rule under test needs nothing but the parsed
model's own field values plus the job-supplied inputs (instances, secrets, credentials). Digest
and file-content verification are `test_process_preflight.py`'s job, not this module's.

No Docker, no real postgres/redis/rabbitmq anywhere: managed-engine spawn is exercised only
through fakes (`ProcessRunner`, `sync_run`), since §0 assumes those binaries are on the snapshot's
PATH and this test lane must not require that. Real subprocess spawn IS exercised, through tiny
`python3 -c ...` stand-in scripts — proving `default_process_runner` genuinely spawns, captures
output, and reports liveness, without any engine-specific plumbing.

P5's fix pass (F1/F2/F3/F7) made real filesystem operations security-relevant, so those are
exercised directly against real symlinks/tmp dirs where a fake would hide the exact class of bug
being fixed. `os.chown`/`Popen(user=...)` to a FOREIGN uid needs root, which this lane does not
have and must not require — those paths are verified STRUCTURALLY: a fake `chown`/`user_resolver`
is injected and the call it WOULD make is asserted, rather than performing the real privileged
syscall.

Phase 6 (seed/baseline/worlds/reset/conformance/provision/close) adds `SqlSpy` below: a fake
`SqlRunner` that records every `(dbname, statement)` call in order and simulates just enough
postgres semantics (CREATE/DROP/ALTER DATABASE, `to_regclass`, row counts) for the baseline-freeze
and reset state machines to run against — no real postgres anywhere, same rule as everything
above. `asyncio.run` drives every `async def` seam (`ProcessRuntimeProvider.provision`/`reset`/
`close`) directly; there is no event loop fixture here, matching this repo's existing async test
style elsewhere in the harness suite.
"""

from __future__ import annotations

import asyncio
import json
import os
import select
import signal
import stat
import subprocess
import sys
import time
import types
import venv
from dataclasses import replace as dc_replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest
from pydantic import ValidationError

from fi.alk.harness.bundle import CapabilityProtocol
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_SCHEMA_VERSION,
    CapabilityV2,
    EnvironmentBundleV2,
    ProcessUser,
    SecretPurpose,
    SourceProcess,
)
from fi.alk.harness import privilege, user_files
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    FailureCause,
    FailureDomain,
    HarnessJob,
    HarnessJobMetadata,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)
from fi.alk.harness.provider_lifecycle import (
    ProviderCleanupReceipt,
    ProviderProvisionReceipt,
    ProviderResource,
    ProviderTarget,
)
from fi.simulate.runtime.spec import RuntimeIsolation, RuntimeRequirements, SecretRef

# --- shared manifest builder -----------------------------------------------------------------
#
# One postgres store (job-shared, `template_database`), one `tools-api` http-capability source
# process, one `agent` control-service source process claiming the job's only `target_provider`
# secret — the same shape `test_process_preflight.py` uses, so port/ordinal numbers a reader
# already knows from that file carry over here.


def _body(
    mutate: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_version": BUNDLE_V2_SCHEMA_VERSION,
        "name": "demo",
        "digest": "sha256:" + "0" * 64,
        "runtime": {
            "kind": "process",
            "control_service": "agent",
            "evidence_seam": "http_tool",
        },
        "processes": [
            {
                "name": "postgres",
                "kind": "managed",
                "engine": "postgres",
                "version": "16",
                "user": "svc-data",
                "depends_on": [],
            },
            {
                "name": "tools-api",
                "kind": "source",
                "working_directory": "services/tools-api",
                "build_commands": [["npm", "ci"]],
                "run_command": ["node", "server.js"],
                "environment": {
                    "DATABASE_URL": "{{DATABASE_URL}}",
                    "PORT": "{{PORT_tools-api}}",
                    "TMPDIR": "{{WORLD_DIR}}",
                },
                "secret_purposes": [],
                "user": "svc-tools",
                "depends_on": ["postgres"],
            },
            {
                "name": "agent",
                "kind": "source",
                "working_directory": ".",
                "build_commands": [["pip", "install", "-r", "requirements.txt"]],
                "run_command": ["python3", "agent.py"],
                "environment": {
                    "DATABASE_URL": "{{DATABASE_URL}}",
                    "TOOLS_API_URL": "{{TOOLS_API_URL}}",
                    "NAME": "agent-w{{WORLD_INDEX}}",
                },
                "secret_purposes": ["target_provider"],
                "user": "svc-agent",
                "depends_on": ["postgres", "tools-api"],
            },
        ],
        "capabilities": {
            "database": {
                "protocol": "postgres",
                "service": "postgres",
                "configuration_name": "DATABASE_URL",
            },
            "tools": {
                "protocol": "http",
                "service": "tools-api",
                "configuration_name": "TOOLS_API_URL",
            },
        },
        "readiness": [
            {
                "capability": "tools",
                "path": "/health",
                "timeout_seconds": 5,
                "interval_seconds": 0.1,
            },
        ],
        "seed": {
            "stores": [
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
            ]
        },
        "provenance": {
            "source_kind": "repository",
            "repository": "org/repo",
            "source_digest": "c" * 64,
        },
        "metadata": {},
    }
    return mutate(body) if mutate is not None else body


def _manifest(
    mutate: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> EnvironmentBundleV2:
    return EnvironmentBundleV2.model_validate(_body(mutate))


def _source_process(**overrides: Any) -> SourceProcess:
    fields: dict[str, Any] = {
        "name": "svc",
        "kind": "source",
        "working_directory": ".",
        "build_commands": [],
        "run_command": ["python3", "-c", "pass"],
        "environment": {},
        "secret_purposes": [],
        "user": ProcessUser.SVC_TOOLS,
        "depends_on": [],
    }
    fields.update(overrides)
    return SourceProcess(**fields)


def _solo_port_plan(process_name: str, *, ordinal: int = 0) -> pr.PortPlan:
    """A single-process `PortPlan` for tests that spawn a `_source_process()` standalone, off the
    shared `_manifest()` topology — `spawn_source_process` always looks its own process up in the
    plan it is given, so the plan must actually know that process's name."""
    return pr.PortPlan(
        ordinals={process_name: ordinal},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=1,
        degraded_reason=None,
    )


class FakeHandle:
    """A `SpawnedProcess` fake: no real subprocess, just a captured-output buffer. `wait()`
    reports the fake as exited the instant `terminate()`/`interrupt()`/`kill()` has been called —
    no real process to actually wait on — which is enough for `_terminate_and_wait` (M7) to take
    its happy path without ever escalating to `kill()` in a test. `StubbornHandle` (below,
    N13-specific) is the deliberately-does-not-cooperate counterpart used to reach the kill branch."""

    def __init__(self, output: str = "") -> None:
        self._output = output
        self.terminated = False
        self.interrupted = False
        self.killed = False

    def is_running(self) -> bool:
        return not self.terminated

    def captured_output(self) -> str:
        return self._output

    def terminate(self) -> None:
        self.terminated = True

    def interrupt(self) -> None:
        # N12, p6-review-r2: same instant-exit fake shape as `terminate()` — this fake exists to
        # prove WHICH signal a caller preferred (`self.interrupted`), not to model postgres's own
        # shutdown semantics.
        self.interrupted = True
        self.terminated = True

    def wait(self, timeout: float) -> bool:
        return self.terminated

    def kill(self) -> None:
        self.killed = True
        self.terminated = True


class _FakePasswd:
    """Stands in for `pwd.struct_passwd` — only `pw_uid`/`pw_gid` are ever read by this module."""

    def __init__(self, uid: int, gid: int) -> None:
        self.pw_uid = uid
        self.pw_gid = gid


def _fake_user_resolver(
    known: dict[str, tuple[int, int]],
) -> Callable[[str], _FakePasswd | None]:
    def resolver(username: str) -> _FakePasswd | None:
        if username in known:
            uid, gid = known[username]
            return _FakePasswd(uid, gid)
        return None

    return resolver


# Only for a child that never exits: `_reap` returns the moment it does.
_HUNG_CHILD_SECONDS = 60.0


def _reap(handle: Any) -> None:
    """Waits for a real spawned subprocess to exit and for its log thread to drain what it wrote,
    so `captured_output()` reads all of it. Blocks on the exit itself (`handle.wait`), not on a
    fixed number of polls: a child that starts slowly on a loaded runner is waited for, however
    long it takes. `pytest.fail`s loudly only for a child that hangs, rather than falling through
    to an assertion that would blame its output."""
    if not handle.wait(_HUNG_CHILD_SECONDS):
        pytest.fail(f"subprocess did not exit, or its output did not drain, in {_HUNG_CHILD_SECONDS}s")


# --- §2b port allocation ------------------------------------------------------------------------


def test_ordinals_follow_the_authored_processes_array_order() -> None:
    plan = pr.plan_ports(_manifest(), instances=3)
    assert plan.ordinals == {"postgres": 0, "tools-api": 1, "agent": 2}


def test_a_template_database_managed_engine_is_job_shared() -> None:
    """§2b: `template_database` -> once per job; `14000 + ordinal`, the same in every world."""
    plan = pr.plan_ports(_manifest(), instances=3)
    assert plan.is_job_shared("postgres")
    assert plan.port_for("postgres", 0) == 14000
    assert plan.port_for("postgres", 2) == 14000


def test_source_processes_use_the_per_world_stride_formula() -> None:
    """§2b: `15000 + 100*world_index + ordinal`."""
    plan = pr.plan_ports(_manifest(), instances=3)
    assert plan.port_for("tools-api", 0) == 15001
    assert plan.port_for("tools-api", 1) == 15101
    assert plan.port_for("agent", 2) == 15202


def test_a_datadir_copy_managed_engine_is_per_world_not_job_shared() -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "seed": {
                "stores": [
                    {
                        **body["seed"]["stores"][0],
                        "baseline": {
                            "strategy": "datadir_copy",
                            "inputs_digest": "sha256:" + "a" * 64,
                        },
                    },
                ]
            },
        }
    )
    plan = pr.plan_ports(manifest, instances=2)
    assert not plan.is_job_shared("postgres")
    assert plan.port_for("postgres", 0) == 15000
    assert plan.port_for("postgres", 1) == 15100


def _manifest_with_storeless_redis() -> EnvironmentBundleV2:
    return _manifest(
        lambda body: {
            **body,
            "processes": [
                *body["processes"],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": None,
                },
            },
        }
    )


def test_a_managed_engine_with_no_seed_entry_at_all_defaults_to_per_world() -> None:
    plan = pr.plan_ports(_manifest_with_storeless_redis(), instances=2)
    assert not plan.is_job_shared("cache")
    assert plan.port_for("cache", 0) != plan.port_for("cache", 1)


def test_the_empty_baseline_strategy_managed_engine_is_per_world() -> None:
    """T5, p5-round1-review: `empty` is one of §2b's four instancing branches
    (`template_database` job-shared; `datadir_copy`, `empty`, and no-seed-entry-at-all all
    per-world) and had no direct test — only `datadir_copy` and the no-entry case were covered.
    Redis is the only catalog engine whose strategies include `empty`
    (`bundle_v2._ENGINE_STRATEGIES`)."""
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                *body["processes"],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": "CACHE_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "cache",
                        "migrations": [],
                        "seed_files": [],
                        "baseline": {
                            "strategy": "empty",
                            "inputs_digest": "sha256:" + "b" * 64,
                        },
                        "sentinel": {"key": "_seeded", "expected": "1"},
                    },
                ]
            },
        }
    )
    plan = pr.plan_ports(manifest, instances=2)
    assert not plan.is_job_shared("cache")
    assert (
        plan.port_for("cache", 0) == 15003
    )  # ordinal 3 (postgres,tools-api,agent,cache), world 0
    assert plan.port_for("cache", 1) == 15103  # ordinal 3, world 1


def test_fixed_port_is_honored_exactly_and_forces_effective_instances_to_one() -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {**body["processes"][1], "fixed_port": 8081},
                body["processes"][2],
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=5)
    assert plan.effective_instances == 1
    assert plan.degraded_reason == "fixed_port"
    # Honored exactly, in every world index — there is only ever world 0 once degraded, but the
    # allocator itself must not silently fall back to the formula for any index it is asked for.
    assert plan.port_for("tools-api", 0) == 8081
    assert plan.port_for("tools-api", 3) == 8081


def test_no_fixed_port_leaves_parallelism_undegraded() -> None:
    plan = pr.plan_ports(_manifest(), instances=5)
    assert plan.effective_instances == 5
    assert plan.degraded_reason is None


def test_port_band_boundary_ordinal_99_world_7_equals_15799() -> None:
    """T6, p5-round1-review: the tiling is exact with zero slack (ordinal in [0,99], world in
    [0,7], per §2e item 7's caps) — nothing exercised the actual boundary before."""
    plan = pr.PortPlan(
        ordinals={"last": 99},
        job_shared=frozenset(),
        fixed_ports={},
        effective_instances=8,
        degraded_reason=None,
    )
    assert plan.port_for("last", 7) == 15799


def test_job_shared_and_per_world_port_bands_are_disjoint() -> None:
    """T6: 900 ports of slack between [14000,14099] (job-shared) and [15000,15799] (per-world) —
    no ordinal/world combination within the contract's own caps can alias across bands."""
    plan = pr.PortPlan(
        ordinals={"shared": 99, "world": 99},
        job_shared=frozenset({"shared"}),
        fixed_ports={},
        effective_instances=8,
        degraded_reason=None,
    )
    job_shared_ports = {plan.port_for("shared", w) for w in range(8)}
    per_world_ports = {plan.port_for("world", w) for w in range(8)}
    assert job_shared_ports == {14099}  # ordinal 99, the same port in every world
    assert per_world_ports == {15099, 15199, 15299, 15399, 15499, 15599, 15699, 15799}
    assert job_shared_ports.isdisjoint(per_world_ports)


# --- §2b placeholder renderer --------------------------------------------------------------------


def test_configuration_name_placeholder_renders_the_capabilitys_address(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=2)
    credentials = pr.generate_engine_credentials(manifest, token=lambda: "PW")
    endpoints = pr.build_endpoints(
        manifest, world_index=1, port_plan=plan, credentials=credentials
    )
    addresses = pr.configuration_addresses_from_endpoints(endpoints)
    agent = manifest.processes[2]
    rendered = pr.render_environment(
        agent,
        world_index=1,
        world_dir=tmp_path / "worlds" / "w1" / "agent",
        port_plan=plan,
        configuration_addresses=addresses,
    )
    assert rendered["DATABASE_URL"] == "postgresql://harness:PW@localhost:14000/w1"
    assert rendered["TOOLS_API_URL"] == "http://localhost:15101"
    assert rendered["NAME"] == "agent-w1"


def test_world_dir_db_name_host_and_port_placeholders(tmp_path: Path) -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    **body["processes"][1],
                    "environment": {
                        **body["processes"][1]["environment"],
                        "SCRATCH": "{{WORLD_DIR}}",
                        "DB": "{{DB_NAME}}",
                        "PEER": "{{HOST_postgres}}:{{PORT_postgres}}",
                    },
                },
                body["processes"][2],
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=1)
    credentials = pr.generate_engine_credentials(manifest, token=lambda: "PW")
    endpoints = pr.build_endpoints(
        manifest, world_index=0, port_plan=plan, credentials=credentials
    )
    addresses = pr.configuration_addresses_from_endpoints(endpoints)
    world_dir = tmp_path / "worlds" / "w0" / "tools-api"
    tools_api = manifest.processes[1]
    rendered = pr.render_environment(
        tools_api,
        world_index=0,
        world_dir=world_dir,
        port_plan=plan,
        configuration_addresses=addresses,
    )
    assert rendered["SCRATCH"] == str(world_dir)
    assert rendered["DB"] == "w0"
    assert rendered["PEER"] == "localhost:14000"


def test_world_index_placeholder_renders_the_bare_integer() -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    rendered = pr.render_template(
        "world-{{WORLD_INDEX}}",
        process_name="agent",
        world_index=3,
        world_dir=Path("/x"),
        port_plan=plan,
        configuration_addresses={},
    )
    assert rendered == "world-3"


def test_job_id_placeholder_scopes_external_dispatch_identity() -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    rendered = pr.render_template(
        "agent-{{JOB_ID}}-w{{WORLD_INDEX}}",
        process_name="agent",
        job_id="job-123",
        world_index=2,
        world_dir=Path("/x"),
        port_plan=plan,
        configuration_addresses={},
    )
    assert rendered == "agent-job-123-w2"


def test_job_id_comes_from_the_platform_job_file(tmp_path: Path) -> None:
    (tmp_path / "job.json").write_text('{"job_id": " job-123 "}', encoding="utf-8")
    assert pr._read_job_id(tmp_path) == "job-123"


@pytest.mark.parametrize(
    "job_file", [None, '{"runtime": {"cpu_units": 1}}', "not json"]
)
def test_a_missing_job_id_never_falls_back_to_a_shared_dispatch_name(
    tmp_path: Path, job_file: str | None
) -> None:
    if job_file is not None:
        (tmp_path / "job.json").write_text(job_file, encoding="utf-8")
    first, second = pr._read_job_id(tmp_path), pr._read_job_id(tmp_path)
    assert first.startswith("local-") and second.startswith("local-")
    assert first != second


def test_each_attempt_of_a_job_gets_its_own_dispatch_identity() -> None:
    """A retry or rerun is a new attempt of the same job; the superseded attempt's sandbox can
    still be registered with LiveKit, so the two must never share a dispatch name."""
    first = pr._dispatch_identity("job-123", "attempt-a")
    second = pr._dispatch_identity("job-123", "attempt-b")
    assert first != second
    assert "job-123" in first and "job-123" in second
    # Without an attempt (local runs), the job identity is used as before.
    assert pr._dispatch_identity("job-123", None) == "job-123"


def test_an_unresolvable_token_is_an_internal_error_not_a_preflight_code() -> None:
    """`preflight_bundle` already validated every token against the closed vocabulary before this
    ever runs — a token this function cannot resolve is a bug, not a bundle defect, so it is NOT
    one of `PreflightError`'s §2e codes."""
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.render_template(
            "{{NOT_A_REAL_TOKEN}}",
            process_name="agent",
            world_index=0,
            world_dir=Path("/x"),
            port_plan=plan,
            configuration_addresses={},
        )
    assert excinfo.value.code == "internal_unknown_placeholder"
    assert excinfo.value.stage == "render"


def test_a_port_placeholder_naming_an_unknown_process_is_also_an_internal_error() -> (
    None
):
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.render_template(
            "{{PORT_ghost}}",
            process_name="agent",
            world_index=0,
            world_dir=Path("/x"),
            port_plan=plan,
            configuration_addresses={},
        )
    assert excinfo.value.code == "internal_unknown_placeholder"


def test_build_environment_is_merged_raw_and_never_templated(tmp_path: Path) -> None:
    """§2b: `build_environment` "takes NO placeholders at all" — proven end to end through
    `spawn_source_process`'s env, since `render_environment`/`render_template` are never even
    called on it."""
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    process = _source_process(build_environment={"TMPDIR": "{{WORLD_DIR}}"})
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["env"] = env
        return FakeHandle()

    plan = _solo_port_plan("svc")
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert captured["env"]["TMPDIR"] == "{{WORLD_DIR}}"


def test_render_capability_address_raises_for_an_unsupported_protocol() -> None:
    """F10, p5-round1-review: a `mongodb`/`s3`/`kafka`/... capability has no defined address
    shape at this seam (§3 names exactly two worked examples) — this used to silently render a
    bare `<scheme>://host:port`, which is not a working address for any of them."""
    capability = CapabilityV2(
        protocol="mongodb", service="svc", configuration_name="MONGO_URL"
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.render_capability_address(
            capability, port=15005, world_index=0, credentials=None
        )
    assert excinfo.value.code == "unsupported_capability_protocol"


def test_render_capability_address_raises_for_missing_postgres_credentials() -> None:
    """S11, p5-round1-review: a typed raise for this precondition, not a bare `assert` (stripped
    under `python -O`) — the same defect class as P4's N8(2)."""
    capability = CapabilityV2(
        protocol="postgres", service="postgres", configuration_name="DATABASE_URL"
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.render_capability_address(
            capability, port=14000, world_index=0, credentials=None
        )
    assert excinfo.value.code == "internal_missing_credentials"


# --- secrets: purpose filtering (F13) -----------------------------------------------------------


def test_select_process_secrets_matches_only_the_claimed_purpose() -> None:
    process = _source_process(secret_purposes=["target_provider"])
    selected = pr.select_process_secrets(
        process,
        secret_values={"A": "1", "B": "2"},
        secret_purposes={"A": "target_provider", "B": "source_checkout"},
    )
    assert selected == {"A": "1"}


def test_spawn_source_process_keeps_capability_endpoint_over_pasted_env_secret(
    tmp_path: Path,
) -> None:
    """A customer .env value must not replace Dockerless process-runtime wiring."""
    process = _source_process(secret_purposes=["target_provider"])
    process = process.model_copy(
        update={"environment": {"TOOLS_API_URL": "{{TOOLS_API_URL}}"}}
    )
    captured: dict[str, str] = {}

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        del argv, cwd, log_path, user, group
        captured.update(env)
        return FakeHandle()

    pr.spawn_source_process(
        process,
        build_dir=tmp_path / "build",
        world_dir=tmp_path / "world",
        world_index=0,
        port_plan=_solo_port_plan(process.name),
        configuration_addresses={"TOOLS_API_URL": "http://localhost:15101"},
        secret_values={"TOOLS_API_URL": "http://harness:8787"},
        secret_purposes={"TOOLS_API_URL": "target_provider"},
        runner=runner,
    )

    assert captured["TOOLS_API_URL"] == "http://localhost:15101"


@pytest.mark.parametrize("saved", [True, False])
@pytest.mark.parametrize(
    "template, expected",
    [
        ("{{WORLD_DATABASE_URL}}", "postgresql://localhost:15432/w0"),
        ("{{CACHE_URL}}/2", "redis://localhost:16379/2"),
    ],
)
def test_spawn_source_process_keeps_a_variable_set_from_an_endpoint_over_a_saved_value(
    tmp_path: Path, template: str, expected: str, saved: bool
) -> None:
    process = _source_process(
        secret_purposes=["target_provider"], environment={"STORE_URL": template}
    )
    captured = _spawned_environment(
        process, tmp_path, {"STORE_URL": "store://saved", "KEY": "saved"} if saved else {}
    )

    assert captured["STORE_URL"] == expected
    # Any other saved value still reaches the process.
    assert captured.get("KEY") == ("saved" if saved else None)


def test_spawn_source_process_keeps_what_an_endpoint_s_own_variable_adds(
    tmp_path: Path,
) -> None:
    # A Redis database number is the source's own, so the address does not drop it.
    process = _source_process(
        secret_purposes=["target_provider"], environment={"CACHE_URL": "{{CACHE_URL}}/2"}
    )

    captured = _spawned_environment(process, tmp_path, {"CACHE_URL": "redis://saved"})

    assert captured["CACHE_URL"] == "redis://localhost:16379/2"


@pytest.mark.parametrize("name, template", [("PORT", "{{PORT_svc}}"), ("HOST", "{{HOST_svc}}")])
def test_spawn_source_process_keeps_its_allocated_port_over_a_saved_value(
    tmp_path: Path, name: str, template: str
) -> None:
    # A saved agent environment (PORT=8080 from a pasted .env) used to replace the allocated port, so
    # the process bound 8080 while its readiness probe dialed the allocated one.
    process = _source_process(secret_purposes=["target_provider"], environment={name: template})

    captured = _spawned_environment(process, tmp_path, {name: "8080"})

    expected = str(_solo_port_plan("svc").port_for("svc", 0)) if name == "PORT" else "localhost"
    assert captured[name] == expected


@pytest.mark.parametrize("value", ["", "plain", "{{WORLD_INDEX}}", "{{WORLD_DIR}}"])
def test_spawn_source_process_lets_a_saved_value_replace_one_no_endpoint_makes(
    tmp_path: Path, value: str
) -> None:
    process = _source_process(
        secret_purposes=["target_provider"], environment={"NAME": value}
    )

    captured = _spawned_environment(process, tmp_path, {"NAME": "saved"})

    assert captured["NAME"] == "saved"


def _spawned_environment(
    process: SourceProcess, tmp_path: Path, saved: dict[str, str]
) -> dict[str, str]:
    captured: dict[str, str] = {}

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        del argv, cwd, log_path, user, group
        captured.update(env)
        return FakeHandle()

    # A real spawn always follows the build, and the agent starts from a private copy of the
    # build tree, so the tree must exist.
    (tmp_path / "build").mkdir(parents=True, exist_ok=True)
    pr.spawn_source_process(
        process,
        build_dir=tmp_path / "build",
        world_dir=tmp_path / "world",
        world_index=0,
        port_plan=_solo_port_plan(process.name),
        configuration_addresses={
            "WORLD_DATABASE_URL": "postgresql://localhost:15432/w0",
            "CACHE_URL": "redis://localhost:16379",
            "TOOLS_API_URL": "http://localhost:15101",
        },
        secret_values=saved,
        secret_purposes=dict.fromkeys(saved, "target_provider"),
        runner=runner,
    )
    return captured


def test_select_process_secrets_hard_excludes_source_checkout_even_if_claimed() -> None:
    """F13, p5-round1-review: §1 states `source_checkout` is gateway-only and never uploaded to
    the guest — preflight's `secret_unclaimed`/`secret_missing` pair is scoped to
    `target_provider` only, so a process CAN legally claim `source_checkout` too. This function
    must not depend on the gateway alone to keep that promise."""
    process = _source_process(secret_purposes=["target_provider", "source_checkout"])
    selected = pr.select_process_secrets(
        process,
        secret_values={
            "A": "target-provider-value",
            "B": "checkout-value-must-not-move",
        },
        secret_purposes={"A": "target_provider", "B": "source_checkout"},
    )
    assert selected == {"A": "target-provider-value"}


def test_select_process_secrets_hard_excludes_simulator_provider_even_if_claimed() -> (
    None
):
    """Untrusted bundle processes must never receive Future AGI simulator credentials."""
    process = _source_process(secret_purposes=["target_provider", "simulator_provider"])
    selected = pr.select_process_secrets(
        process,
        secret_values={"AGENT_KEY": "customer", "SIM_KEY": "futureagi"},
        secret_purposes={
            "AGENT_KEY": "target_provider",
            "SIM_KEY": "simulator_provider",
        },
    )
    assert selected == {"AGENT_KEY": "customer"}


# --- env construction (F12/F14) -----------------------------------------------------------------


def test_allowlisted_ambient_env_keeps_only_the_fixed_set() -> None:
    source = {
        "PATH": "/bin",
        "HOME": "/root",
        "LANG": "C",
        "TZ": "UTC",
        "TMPDIR": "/tmp",
        "LC_ALL": "C",
        "SECRET_TOKEN": "leak-me",
        "AWS_SECRET_ACCESS_KEY": "leak-me-too",
    }
    env = pr._allowlisted_ambient_env(source)
    assert env == {
        "PATH": "/bin",
        "HOME": "/root",
        "LANG": "C",
        "TZ": "UTC",
        "TMPDIR": "/tmp",
        "LC_ALL": "C",
    }


def test_ambient_env_preserves_egress_trust_without_provider_secrets():
    trust = {
        name: "/etc/daytona/netleash/ca.crt"
        for name in (
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE",
            "CURL_CA_BUNDLE",
            "PIP_CERT",
            "NODE_EXTRA_CA_CERTS",
        )
    }
    assert (
        pr._allowlisted_ambient_env(
            {
                **trust,
                "GOOGLE_APPLICATION_CREDENTIALS": "/private/adc.json",
                "SIMULATOR_API_KEY": "private",
                "HTTPS_PROXY": "https://user:password@proxy",
            }
        )
        == trust
    )


def test_spawn_source_process_env_does_not_inherit_an_arbitrary_ambient_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F12, p5-round1-review: §2b enumerates exactly what a process receives — the ambient
    `svc-control` environment (a future bearer token, a `FUTUREAGI_*` marker) is not on that
    list."""
    monkeypatch.setenv("FUTUREAGI_PROVISIONER_MARKER", "leak-me")
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    process = _source_process()
    plan = _solo_port_plan("svc")
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["env"] = env
        return FakeHandle()

    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert "FUTUREAGI_PROVISIONER_MARKER" not in captured["env"]


def test_base_process_env_path_prepend_has_no_empty_trailing_element(
    tmp_path: Path,
) -> None:
    """F14, p5-round1-review: an unset/empty inherited `PATH` used to leave a trailing `:`, and
    POSIX `execvp` reads an empty PATH element as "current directory" — cwd for build/run is the
    customer's own tree, so a repo shipping an executable literally named `ls`/`git`/`sh` could
    shadow the real one for any bare-name argv[0]."""
    env = pr._base_process_env(tmp_path / "build" / "svc", base={})
    assert "" not in env["PATH"].split(":")


# --- §2b copy-based build trees -------------------------------------------------------------------


def test_build_process_tree_copies_the_working_directory(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    (tmp_path / "source" / "svc" / "main.py").write_text("print(1)\n")
    (tmp_path / "source" / "svc" / "sub").mkdir()
    (tmp_path / "source" / "svc" / "sub" / "helper.py").write_text("print(2)\n")
    process = _source_process(working_directory="svc", build_commands=[])
    build_dir = pr.build_process_tree(
        process, source_root=tmp_path / "source", build_root=tmp_path / "build"
    )
    assert build_dir == tmp_path / "build" / "svc"
    assert (build_dir / "main.py").read_text() == "print(1)\n"
    assert (build_dir / "sub" / "helper.py").read_text() == "print(2)\n"


def test_build_commands_get_the_venv_and_node_modules_path_prepend(
    tmp_path: Path,
) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    calls: list[list[str]] = []

    def fake_run(step, *, cwd, env, **kwargs):
        calls.append(env["PATH"].split(":")[:2])
        return subprocess.CompletedProcess(step, 0)

    process = _source_process(
        working_directory="svc", build_commands=[["npm", "ci"], ["npm", "build"]]
    )
    build_dir = pr.build_process_tree(
        process,
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        run=fake_run,
    )
    expected = [
        str(build_dir / ".venv" / "bin"),
        str(build_dir / "node_modules" / ".bin"),
    ]
    assert len(calls) == 2  # every step, not just the first
    assert calls[0] == expected
    assert calls[1] == expected


def test_build_environment_is_merged_into_the_build_step_env(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_run(step, *, cwd, env, **kwargs):
        captured["FOO"] = env.get("FOO")
        return subprocess.CompletedProcess(step, 0)

    process = _source_process(
        working_directory="svc",
        build_commands=[["true"]],
        build_environment={"FOO": "bar"},
    )
    pr.build_process_tree(
        process,
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        run=fake_run,
    )
    assert captured["FOO"] == "bar"


def test_built_model_assets_survive_parallel_spawn_and_reset_without_sharing(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    process = _source_process(build_commands=[["download-model"]])

    def build_run(step, *, env, **kwargs):
        Path(env["HF_HUB_CACHE"], "model.bin").write_bytes(b"downloaded")
        Path(env["HOME"], "home-asset").write_bytes(b"home asset")
        return subprocess.CompletedProcess(step, 0)

    build = pr.build_process_tree(
        process, source_root=source, build_root=tmp_path / "build", run=build_run
    )
    environments = []

    def runner(argv, *, env, **kwargs):
        environments.append(env)
        assert Path(env["HF_HUB_CACHE"], "model.bin").read_bytes() == b"downloaded"
        assert Path(env["HOME"], "home-asset").read_bytes() == b"home asset"
        return FakeHandle()

    plan = dc_replace(_solo_port_plan("svc"), effective_instances=2)

    def spawn(index):
        pr.spawn_source_process(
            process,
            build_dir=build,
            world_dir=tmp_path / f"world-{index}",
            world_index=index,
            port_plan=plan,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=runner,
        )

    spawn(0)
    Path(environments[0]["HF_HUB_CACHE"], "model.bin").write_bytes(b"mutated")
    spawn(1)
    assert environments[0]["HF_HUB_CACHE"] != environments[1]["HF_HUB_CACHE"]
    assert (
        Path(build, ".alk-runtime/cache/huggingface/hub/model.bin").read_bytes()
        == b"downloaded"
    )
    spawn(0)
    assert (
        Path(environments[0]["HF_HUB_CACHE"], "model.bin").read_bytes() == b"downloaded"
    )


def test_build_runs_every_step_once_per_call_in_order(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    order: list[list[str]] = []

    def fake_run(step, *, cwd, env, **kwargs):
        order.append(step)
        return subprocess.CompletedProcess(step, 0)

    process = _source_process(
        working_directory="svc", build_commands=[["step-a"], ["step-b"], ["step-c"]]
    )
    pr.build_process_tree(
        process,
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        run=fake_run,
    )
    assert order == [["step-a"], ["step-b"], ["step-c"]]


def test_build_process_trees_builds_each_source_process_exactly_once(
    tmp_path: Path,
) -> None:
    """No world loop exists inside `build_process_trees` at all — structural proof of "once per
    job," not "once per world.\""""
    (tmp_path / "source" / "services" / "tools-api").mkdir(parents=True)
    (tmp_path / "source" / ".").mkdir(exist_ok=True)
    manifest = _manifest()
    calls: list[str] = []

    def fake_run(step, *, cwd, env, **kwargs):
        calls.append(str(cwd))
        return subprocess.CompletedProcess(step, 0)

    context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=pr.plan_ports(manifest, instances=4),
        credentials={},
        secret_values={},
        secret_purposes={},
        sync_run=fake_run,
    )
    build_dirs = pr.build_process_trees(
        manifest, source_root=tmp_path / "source", context=context
    )
    assert set(build_dirs) == {
        "tools-api",
        "agent",
    }  # every `source` process, no managed ones
    # tools-api has 1 build step, agent has 1 build step — exactly 2 calls total, never per-world.
    assert len(calls) == 2


def test_a_nonzero_build_step_is_build_failed(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        return subprocess.CompletedProcess(step, 1, stdout="", stderr="npm ERR! boom")

    process = _source_process(working_directory="svc", build_commands=[["npm", "ci"]])
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            secret_values={},
        )
    assert excinfo.value.stage == "build"
    assert excinfo.value.code == "build_failed"
    assert "boom" in str(excinfo.value)


def test_transient_package_network_failure_is_retried_in_place(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    calls: list[list[str]] = []
    delays: list[float] = []

    def fake_run(step, *, cwd, env, **kwargs):
        calls.append(step)
        if len(calls) < 3:
            detail = (
                "operation timed out"
                if len(calls) == 1
                else "Failed to download distribution due to network timeout"
            )
            return subprocess.CompletedProcess(
                step,
                2,
                stdout="",
                stderr=f"Failed to fetch package: client error (Connect): {detail}",
            )
        return subprocess.CompletedProcess(step, 0, stdout="", stderr="")

    process = _source_process(
        working_directory="svc", build_commands=[["uv", "sync", "--no-cache"]]
    )
    pr.build_process_tree(
        process,
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        run=fake_run,
        sleep=delays.append,
    )

    assert calls == [
        ["uv", "sync", "--no-cache"],
        ["uv", "sync", "--no-cache"],
        ["uv", "sync", "--no-cache"],
    ]
    assert delays == [1.0, 2.0]


def test_deterministic_build_failure_is_not_retried(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    calls = 0

    def fake_run(step, *, cwd, env, **kwargs):
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(step, 1, stdout="", stderr="syntax error")

    process = _source_process(working_directory="svc", build_commands=[["npm", "ci"]])
    with pytest.raises(pr.ProcessRuntimeError):
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            sleep=lambda _: None,
        )

    assert calls == 1


def test_a_missing_interpreter_is_runtime_unsupported(tmp_path: Path) -> None:
    """§0 (v1.8): "a repo needing an interpreter the snapshot lacks fails at BUILD time... the
    build step's failure is reported `runtime_unsupported`.\""""
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        raise FileNotFoundError(f"no such file: {step[0]!r}")

    process = _source_process(
        working_directory="svc", build_commands=[["python3.13", "-m", "venv", ".venv"]]
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )
    assert excinfo.value.stage == "build"
    assert excinfo.value.code == "runtime_unsupported"


def test_a_missing_non_interpreter_build_tool_is_build_failed_not_runtime_unsupported(
    tmp_path: Path,
) -> None:
    """The missing-interpreter detection is scoped to python*/node* argv[0] patterns (§0 only
    promises those two families) — a missing custom build tool is a `build_failed`, not a
    `runtime_unsupported`, since the snapshot never promised it in the first place."""
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        raise FileNotFoundError(f"no such file: {step[0]!r}")

    process = _source_process(
        working_directory="svc", build_commands=[["some-custom-tool", "x"]]
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
        )
    assert excinfo.value.code == "build_failed"


def test_a_toolchain_probe_that_finds_no_node_is_runtime_unsupported(tmp_path: Path) -> None:
    """The harness's own Node probe failing is the image's fault, not the agent's build."""
    from fi.alk.harness.bundle_author_v2 import _NODE_TOOLCHAIN_PROBE

    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        # The real probe, on a PATH with neither node nor corepack.
        return subprocess.run(
            [sys.executable, *step[1:]],
            cwd=cwd,
            env={"PATH": str(tmp_path / "no-bin")},
            capture_output=True,
            text=True,
        )

    process = _source_process(
        working_directory="svc",
        build_commands=[["python3", "-I", "-c", _NODE_TOOLCHAIN_PROBE], ["npm", "ci"]],
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            sleep=lambda _: None,
        )
    assert excinfo.value.code == "runtime_unsupported"
    assert excinfo.value.domain is pr.FailureDomain.ENVIRONMENT
    assert "runtime_node_toolchain_missing" in str(excinfo.value)


def test_an_agent_build_step_that_prints_the_probe_marker_is_still_build_failed(
    tmp_path: Path,
) -> None:
    """Only a harness probe (``python3 -I -c``) can report the image short of a toolchain."""
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        return subprocess.CompletedProcess(
            step, 1, stdout="", stderr="runtime_unsupported: not my fault\n"
        )

    process = _source_process(working_directory="svc", build_commands=[["npm", "ci"]])
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            sleep=lambda _: None,
        )
    assert excinfo.value.code == "build_failed"


@pytest.mark.parametrize(
    "program",
    [
        "import sys; sys.exit('runtime_unsupported: not my fault')",
        "import shutil,subprocess,sys; sys.exit('runtime_unsupported: runtime_node_toolchain_missing')",
    ],
)
def test_only_the_harness_probe_itself_can_report_runtime_unsupported(
    tmp_path: Path, program: str
) -> None:
    """An agent step shaped like the probe (``python3 -I -c`` and the marker) is still the agent's build failure."""
    (tmp_path / "source" / "svc").mkdir(parents=True)
    marker = program.split("'")[1]

    def fake_run(step, *, cwd, env, **kwargs):
        return subprocess.CompletedProcess(step, 1, stdout="", stderr=marker + "\n")

    process = _source_process(
        working_directory="svc", build_commands=[["python3", "-I", "-c", program]]
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            sleep=lambda _: None,
        )
    assert excinfo.value.code == "build_failed"


def test_a_build_step_that_times_out_is_build_failed(tmp_path: Path) -> None:
    """F15, p5-round1-review: an install step wedged on a private registry with no DNS answer
    used to block the provisioner forever."""
    (tmp_path / "source" / "svc").mkdir(parents=True)

    def fake_run(step, *, cwd, env, **kwargs):
        raise subprocess.TimeoutExpired(cmd=step, timeout=kwargs.get("timeout", 0))

    process = _source_process(working_directory="svc", build_commands=[["npm", "ci"]])
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            build_step_timeout_seconds=5,
        )
    assert excinfo.value.code == "build_failed"


def test_build_timeout_stops_descendant_processes(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    marker = tmp_path / "orphan-ran"
    child = (
        "import time; from pathlib import Path; time.sleep(0.4); "
        f"Path({str(marker)!r}).write_text('orphan')"
    )
    parent = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(10)"
    )

    with pytest.raises(pr.ProcessRuntimeError, match="timeout"):
        pr.build_process_tree(
            _source_process(
                working_directory="svc",
                build_commands=[[sys.executable, "-c", parent]],
            ),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            build_step_timeout_seconds=0.1,
        )

    time.sleep(0.5)
    assert not marker.exists()


# --- F5: typed copy-phase failures ----------------------------------------------------------------


def test_build_process_tree_missing_working_directory_is_source_tree_unavailable(
    tmp_path: Path,
) -> None:
    (tmp_path / "source").mkdir()
    process = _source_process(working_directory="does-not-exist", build_commands=[])
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process, source_root=tmp_path / "source", build_root=tmp_path / "build"
        )
    assert excinfo.value.code == "source_tree_unavailable"
    assert excinfo.value.stage == "build"


def test_build_process_tree_working_directory_naming_a_file_is_source_tree_unavailable(
    tmp_path: Path,
) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "svc").write_text("not a directory")
    process = _source_process(working_directory="svc", build_commands=[])
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process, source_root=tmp_path / "source", build_root=tmp_path / "build"
        )
    assert excinfo.value.code == "source_tree_unavailable"


def test_build_process_tree_wraps_a_copy_failure_as_source_tree_unavailable(
    tmp_path: Path,
) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    process = _source_process(working_directory="svc", build_commands=[])

    def failing_copy(src: Path, dst: Path) -> None:
        raise PermissionError("no")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            copy=failing_copy,
        )
    assert excinfo.value.code == "source_tree_unavailable"


# --- F2 (BLOCKER): symlink safety, exercised against a real filesystem ---------------------------


def test_build_process_tree_rejects_a_symlink_escaping_the_source_root(
    tmp_path: Path,
) -> None:
    """F2, p5-round1-review — BLOCKER. A repo can ship a symlink pointing outside `/work/source`
    (e.g. at `/run/futureagi/capabilities.json`); `copytree`'s default (`symlinks=False`) used to
    dereference it and copy the TARGET's bytes into the customer's own build tree, read as
    svc-control. Verified against a REAL symlink and a REAL filesystem, not a fake copier — this
    is exactly the class of bug a fake would hide."""
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP SECRET")
    svc_dir = tmp_path / "source" / "svc"
    svc_dir.mkdir(parents=True)
    (svc_dir / "evil_link").symlink_to(outside_secret)

    process = _source_process(working_directory="svc", build_commands=[])
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process, source_root=tmp_path / "source", build_root=tmp_path / "build"
        )
    assert excinfo.value.code == "source_tree_unavailable"
    # Rejected BEFORE the copy, not after — nothing was ever materialized.
    assert not (tmp_path / "build" / "svc").exists()


def test_build_process_tree_preserves_a_within_tree_symlink_as_a_symlink(
    tmp_path: Path,
) -> None:
    """A link that stays inside the tree is legitimate and must keep working — `symlinks=True`
    copies it AS a link, it does not forbid it."""
    svc_dir = tmp_path / "source" / "svc"
    svc_dir.mkdir(parents=True)
    (svc_dir / "real.txt").write_text("hello")
    (svc_dir / "link.txt").symlink_to(svc_dir / "real.txt")

    process = _source_process(working_directory="svc", build_commands=[])
    build_dir = pr.build_process_tree(
        process, source_root=tmp_path / "source", build_root=tmp_path / "build"
    )
    assert (build_dir / "link.txt").is_symlink()
    assert (build_dir / "link.txt").read_text() == "hello"


def test_build_process_tree_ignores_a_local_virtual_environment(
    tmp_path: Path,
) -> None:
    """A developer's generated venv is not submitted source and may contain host-only links."""
    svc_dir = tmp_path / "source" / "svc"
    (svc_dir / ".venv" / "bin").mkdir(parents=True)
    (svc_dir / "agent.py").write_text("print('ready')\n", encoding="utf-8")
    (svc_dir / ".venv" / "bin" / "python").symlink_to("/host/python")

    process = _source_process(working_directory="svc", build_commands=[])
    build_dir = pr.build_process_tree(
        process, source_root=tmp_path / "source", build_root=tmp_path / "build"
    )

    assert (build_dir / "agent.py").is_file()
    assert not (build_dir / ".venv").exists()


def test_build_process_tree_rejects_a_symlinked_working_directory_path_component(
    tmp_path: Path,
) -> None:
    """F2: the resolve-then-`is_relative_to` check catches a symlinked PATH COMPONENT too, not
    just a symlinked leaf file — `working_directory: "services/tools-api"` passes the model
    layer's `_safe_relative` (no `..`, not absolute) even when `/work/source/services` is ITSELF
    a symlink pointing outside the checkout."""
    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / "services").symlink_to(tmp_path)  # escapes source_root entirely

    process = _source_process(working_directory="services/tools-api", build_commands=[])
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process, source_root=source_root, build_root=tmp_path / "build"
        )
    assert excinfo.value.code == "source_tree_unavailable"


# --- F3 (BLOCKER): path-containment defense in depth ----------------------------------------------


def test_build_tree_dir_rejects_a_name_that_escapes_the_work_directory(
    tmp_path: Path,
) -> None:
    """F3, p5-round1-review — BLOCKER. Defense in depth, independent of the model-layer regex
    (`bundle_v2.SourceProcess`/`ManagedProcess.name`'s pattern) — these helpers take a plain
    `str`, so a caller bypassing model validation still cannot walk a name-derived directory
    outside `work_directory`. `pathlib` makes an absolute name a one-field catastrophe otherwise:
    `Path("/work/build") / "/etc"` IS `Path("/etc")`, which the old code then `rmtree`'d."""
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_tree_dir(tmp_path, "/etc")
    assert excinfo.value.code == "process_name_invalid"


def test_world_scratch_dir_rejects_a_traversal_name_that_truly_escapes(
    tmp_path: Path,
) -> None:
    # `world_scratch_dir` prepends TWO fixed levels ("worlds", "w<N>") before the name — 3 levels
    # of ".." is needed to escape `work_directory` itself (2 would only cancel the two prepended
    # levels and land back inside it, which is not an escape).
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.world_scratch_dir(tmp_path, 0, "../../../etc")
    assert excinfo.value.code == "process_name_invalid"


def test_managed_engine_data_dir_rejects_a_traversal_name_in_both_branches(
    tmp_path: Path,
) -> None:
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.managed_engine_data_dir(tmp_path, "/etc", world_index=None)
    assert excinfo.value.code == "process_name_invalid"
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.managed_engine_data_dir(tmp_path, "../../../etc", world_index=0)
    assert excinfo.value.code == "process_name_invalid"


def test_legitimate_process_names_are_unaffected_by_the_containment_check(
    tmp_path: Path,
) -> None:
    assert pr.build_tree_dir(tmp_path, "tools-api") == tmp_path / "build" / "tools-api"
    assert (
        pr.world_scratch_dir(tmp_path, 2, "agent")
        == tmp_path / "worlds" / "w2" / "agent"
    )
    assert pr.managed_engine_data_dir(tmp_path, "postgres", world_index=None) == (
        tmp_path / "managed" / "postgres"
    )


# --- F1 (BLOCKER): `user` honored — chown + privilege drop, verified structurally -----------------


def test_build_process_tree_chowns_the_copied_tree_to_the_resolved_user(
    tmp_path: Path,
    chown_path,
) -> None:
    """F1, p5-round1-review — BLOCKER. The build tree (root AND every copied file, not just the
    directory) is chowned to the process's declared `user` after copy. `os.chown` to a foreign uid
    needs root, which this lane does not have and must not require — `chown` is faked here and the
    calls it WOULD make are asserted; see the module docstring."""
    (tmp_path / "source" / "svc").mkdir(parents=True)
    (tmp_path / "source" / "svc" / "main.py").write_text("print(1)\n")
    process = _source_process(working_directory="svc", build_commands=[])
    chowned: list[tuple[str, int, int]] = []

    pr.build_process_tree(
        process,
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        user_resolver=_fake_user_resolver({"svc-tools": (1234, 5678)}),
        chown=lambda path, uid, gid, dir_fd=None: chowned.append(
            (str(chown_path(path, dir_fd)), uid, gid)
        ),
    )
    build_dir = tmp_path / "build" / "svc"
    assert (str(build_dir), 1234, 5678) in chowned
    assert (str(build_dir / "main.py"), 1234, 5678) in chowned


def test_build_process_tree_never_reaches_through_a_folder_swapped_mid_walk(
    tmp_path: Path,
    chown_path,
) -> None:
    """A process of the declared user may already write in the tree while it is given away: it
    swaps a folder for a symlink to the harness's files between two of the folder's entries. A
    walk that re-owns each entry by its full path then re-owns the harness's files."""
    package = tmp_path / "source" / "svc" / "pkg"
    package.mkdir(parents=True)
    held_back = tmp_path / "bundle" / "scenarios"
    held_back.mkdir(parents=True)
    for name in ("a.py", "b.py"):
        (package / name).write_text("")
        (held_back / name).write_text("held-back case\n")
    built_package = tmp_path / "build" / "svc" / "pkg"
    reached: list[Path] = []

    def chown(path, uid, gid, dir_fd=None):
        target = Path(os.path.realpath(chown_path(path, dir_fd)))
        reached.append(target)
        if target.parent == built_package.resolve() and not built_package.is_symlink():
            built_package.rename(built_package.with_name("pkg.old"))
            built_package.symlink_to(held_back, target_is_directory=True)

    pr.build_process_tree(
        _source_process(working_directory="svc", build_commands=[]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        user_resolver=_fake_user_resolver({"svc-tools": (1234, 5678)}),
        chown=chown,
    )

    assert built_package.is_symlink()  # the swap happened mid-walk
    assert [path for path in reached if path.parent == held_back.resolve()] == []


def test_build_commands_run_under_the_resolved_user(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_run(step, *, cwd, env, **kwargs):
        captured["user"] = kwargs.get("user")
        captured["group"] = kwargs.get("group")
        return subprocess.CompletedProcess(step, 0)

    process = _source_process(working_directory="svc", build_commands=[["true"]])
    pr.build_process_tree(
        process,
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        run=fake_run,
        user_resolver=_fake_user_resolver({"svc-tools": (1234, 5678)}),
        # `chown` faked too — real `os.chown` to a fake uid needs root, which this lane does not
        # have; the chown call itself is asserted separately (`test_build_process_tree_chowns_...`).
        chown=lambda *_, **__: None,
    )
    assert captured["user"] == 1234
    assert captured["group"] == 5678


def test_build_process_tree_falls_back_unprivileged_when_user_is_not_resolvable(
    tmp_path: Path,
) -> None:
    """The local test lane's own shape: no `svc-*` accounts on a dev box.
    `require_declared_user=False` (the default) must NOT raise — it runs unprivileged instead."""
    (tmp_path / "source" / "svc").mkdir(parents=True)
    process = _source_process(working_directory="svc", build_commands=[])
    build_dir = pr.build_process_tree(
        process,
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        user_resolver=lambda name: None,
    )
    assert build_dir.is_dir()  # did not raise


def test_build_process_tree_raises_when_user_is_required_but_not_resolvable(
    tmp_path: Path,
) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    process = _source_process(working_directory="svc", build_commands=[])
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            process,
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            user_resolver=lambda name: None,
            require_declared_user=True,
        )
    assert excinfo.value.code == "spawn_failed"


def test_spawn_source_process_applies_the_resolved_user_to_the_runner(
    tmp_path: Path,
    chown_path,
) -> None:
    """Tests: assert the resolved user IS applied — the fake runner records `user=`."""
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    process = _source_process()
    plan = _solo_port_plan("svc")
    captured: dict[str, Any] = {}
    chowned: list[tuple[str, int, int]] = []

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["user"] = user
        captured["group"] = group
        return FakeHandle()

    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
        user_resolver=_fake_user_resolver({"svc-tools": (1234, 5678)}),
        chown=lambda path, uid, gid, dir_fd=None: chowned.append(
            (str(chown_path(path, dir_fd)), uid, gid)
        ),
    )
    assert captured["user"] == 1234
    assert captured["group"] == 5678
    # `{{WORLD_DIR}}` is chowned too — otherwise a process running as anyone but svc-control could
    # not write into its own per-world scratch directory at all.
    assert (str(world_dir), 1234, 5678) in chowned


def test_spawn_source_process_falls_back_unprivileged_when_user_is_not_resolvable(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    process = _source_process()
    plan = _solo_port_plan("svc")
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["user"] = user
        return FakeHandle()

    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
        user_resolver=lambda name: None,
    )
    assert captured["user"] is None


def test_spawn_source_process_raises_when_user_is_required_but_not_resolvable(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    process = _source_process()
    plan = _solo_port_plan("svc")

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        return FakeHandle()

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=world_dir,
            world_index=0,
            port_plan=plan,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=fake_runner,
            user_resolver=lambda name: None,
            require_declared_user=True,
        )
    assert excinfo.value.code == "spawn_failed"


def test_spawn_managed_process_chowns_data_dir_to_the_resolved_user(
    tmp_path: Path,
    chown_path,
) -> None:
    manifest = _manifest()
    postgres = manifest.processes[0]
    creds = pr.EngineCredentials(username="harness", password="pw")
    data_dir = tmp_path / "pg"
    chowned: list[tuple[str, int, int]] = []

    def fake_sync_run(argv, **kwargs):
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "PG_VERSION").write_text("16\n")
        return subprocess.CompletedProcess(argv, 0)

    pr.spawn_managed_process(
        postgres,
        port=14000,
        data_dir=data_dir,
        credentials=creds,
        runner=lambda *a, **k: FakeHandle(),
        sync_run=fake_sync_run,
        user_resolver=_fake_user_resolver({"svc-data": (2222, 3333)}),
        chown=lambda path, uid, gid, dir_fd=None: chowned.append(
            (str(chown_path(path, dir_fd)), uid, gid)
        ),
    )
    assert (str(data_dir), 2222, 3333) in chowned
    # The pwfile is chowned to the same user too — `initdb` runs as that user (below) and must be
    # able to read its own 0600 file.
    assert any(
        uid == 2222 and gid == 3333 and path.endswith(".pwfile")
        for path, uid, gid in chowned
    )


def test_spawn_managed_process_chowns_a_pre_populated_data_dir_recursively(
    tmp_path: Path,
    chown_path,
) -> None:
    """B6, p6-review-r1: `data_dir` is empty on the very FIRST spawn (`initdb` itself creates
    everything under it as the already-correct user), but `freeze_baseline`'s `datadir_copy`
    snapshot and `_seal_world_store`'s restore both populate it via a COPY that runs as the
    provisioner — every file underneath is provisioner-owned, and postgres refuses to start
    unless the data directory AND ITS CONTENTS are owned by the effective user. Simulates that by
    pre-populating nested content before the spawn call, same as a restored `datadir_copy` world
    would look like at this point, and asserts every path underneath was chowned, not only the
    top-level directory a single non-recursive `chown` call would have caught."""
    manifest = _manifest()
    postgres = manifest.processes[0]
    creds = pr.EngineCredentials(username="harness", password="pw")
    data_dir = tmp_path / "pg"
    (data_dir / "base" / "1").mkdir(parents=True)
    (data_dir / "PG_VERSION").write_text(
        "16\n"
    )  # already looks bootstrapped; initdb is skipped.
    (data_dir / "base" / "1" / "1234").write_text("data")
    chowned: list[tuple[str, int, int]] = []

    pr.spawn_managed_process(
        postgres,
        port=14000,
        data_dir=data_dir,
        credentials=creds,
        runner=lambda *a, **k: FakeHandle(),
        sync_run=_fake_sync_run,
        user_resolver=_fake_user_resolver({"svc-data": (2222, 3333)}),
        chown=lambda path, uid, gid, dir_fd=None: chowned.append(
            (str(chown_path(path, dir_fd)), uid, gid)
        ),
    )
    chowned_paths = {path for path, _, _ in chowned}
    assert str(data_dir) in chowned_paths
    assert str(data_dir / "base") in chowned_paths
    assert str(data_dir / "base" / "1") in chowned_paths
    assert str(data_dir / "base" / "1" / "1234") in chowned_paths
    assert all(uid == 2222 and gid == 3333 for _, uid, gid in chowned)
    assert (data_dir.stat().st_mode & 0o777) == 0o700


def test_default_process_runner_forwards_user_and_group_to_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1: `subprocess.Popen(user=, group=)` requires root/CAP_SETUID to actually switch identity
    — this lane does not have it and must not require it. Verified structurally: `Popen` itself is
    faked, and the kwargs it would have been called with are asserted."""
    captured: dict[str, Any] = {}

    class FakePopen:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        def poll(self) -> None:
            return None

    monkeypatch.setattr(pr.subprocess, "Popen", FakePopen)
    chowned: list[tuple[str, int, int]] = []
    pr.default_process_runner(
        ["true"],
        cwd=tmp_path,
        env={},
        log_path=tmp_path / "x.log",
        user=1234,
        group=5678,
        chown=lambda path, uid, gid: chowned.append((str(path), uid, gid)),
    )
    assert captured["user"] == 1234
    assert captured["group"] == 5678
    assert captured["start_new_session"] is True
    # The log file the harness creates (before the child's privilege drop) is chowned to match —
    # otherwise nothing running as the child's own user could ever open it fresh afterward.
    assert chowned == [(str(tmp_path / "x.log"), 1234, 5678)]


def test_popen_process_signals_the_owned_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakePopen:
        pid = 4321

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            raise AssertionError("must signal the complete process group")

        def send_signal(self, _signum: int) -> None:
            raise AssertionError("must signal the complete process group")

        def kill(self) -> None:
            raise AssertionError("must signal the complete process group")

    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(pr.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    handle = pr.PopenProcess(popen=FakePopen(), log_path=tmp_path / "process.log")

    handle.interrupt()
    handle.terminate()
    handle.kill()

    assert signals == [
        (4321, signal.SIGINT),
        (4321, signal.SIGTERM),
        (4321, signal.SIGKILL),
    ]


def test_default_process_runner_does_not_chown_the_log_when_no_user_is_given(
    tmp_path: Path,
) -> None:
    chowned: list[Any] = []
    handle = pr.default_process_runner(
        ["python3", "-c", "pass"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        log_path=tmp_path / "logs" / "proc.log",
        chown=lambda *args, **kwargs: chowned.append(args),
    )
    _reap(handle)
    assert chowned == []


# --- process spawn: real subprocesses via `python3 -c`, secret injection ------------------------


def test_default_process_runner_spawns_a_real_subprocess_and_captures_output(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "logs" / "proc.log"
    handle = pr.default_process_runner(
        ["python3", "-c", "print('hello-from-child')"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        log_path=log_path,
    )
    _reap(handle)
    assert "hello-from-child" in handle.captured_output()


def test_a_process_claiming_the_purpose_receives_its_secret(tmp_path: Path) -> None:
    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "agent"
    script = "import os,sys; sys.stdout.write('SECRET=' + os.environ.get('LIVEKIT_API_KEY', '<none>'))"
    process = _source_process(
        run_command=["python3", "-c", script], secret_purposes=["target_provider"]
    )
    plan = _solo_port_plan("svc")
    handle = pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={"LIVEKIT_API_KEY": "abc123", "OTHER": "zzz"},
        secret_purposes={
            "LIVEKIT_API_KEY": "target_provider",
            "OTHER": "source_checkout",
        },
    )
    _reap(handle.handle)
    assert handle.handle.captured_output() == "SECRET=abc123"


def test_a_process_not_claiming_the_purpose_does_not_receive_the_secret(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    script = "import os,sys; sys.stdout.write('SECRET=' + os.environ.get('LIVEKIT_API_KEY', '<none>'))"
    process = _source_process(run_command=["python3", "-c", script], secret_purposes=[])
    plan = _solo_port_plan("svc")
    handle = pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={"LIVEKIT_API_KEY": "abc123"},
        secret_purposes={"LIVEKIT_API_KEY": "target_provider"},
    )
    _reap(handle.handle)
    assert handle.handle.captured_output() == "SECRET=<none>"


@pytest.mark.parametrize("purpose", ["target_provider", "simulator_provider"])
def test_spawn_source_process_projects_only_target_vertex_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, purpose: str
) -> None:
    for name in (
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_CLOUD_PROJECT",
        "VERTEXAI_LOCATION",
        "VERTEXAI_PROJECT",
    ):
        monkeypatch.setenv(name, "controller-value")
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    process = _source_process(
        run_command=[
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({k: os.environ.get(k) for k in ['VERTEXAI_LOCATION', 'VERTEXAI_PROJECT']}))",
        ],
        secret_purposes=["target_provider"],
    )
    handle = pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=tmp_path / "world",
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={
            "GOOGLE_CLOUD_LOCATION": "global",
            "GOOGLE_CLOUD_PROJECT": "target-project",
        },
        secret_purposes={
            "GOOGLE_CLOUD_LOCATION": purpose,
            "GOOGLE_CLOUD_PROJECT": purpose,
        },
    )
    _reap(handle.handle)
    expected = (
        {"VERTEXAI_LOCATION": "global", "VERTEXAI_PROJECT": "target-project"}
        if purpose == "target_provider"
        else {"VERTEXAI_LOCATION": None, "VERTEXAI_PROJECT": None}
    )
    assert json.loads(handle.handle.captured_output()) == expected


def test_spawn_source_process_materializes_uploaded_google_credentials(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "agent"
    process = _source_process(
        environment={"GOOGLE_APPLICATION_CREDENTIALS": "/etc/vertex/creds.json"},
        secret_purposes=["target_provider"],
    )
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["env"] = env
        return FakeHandle()

    raw = '{"type":"service_account","project_id":"example"}'
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={"GOOGLE_APPLICATION_CREDENTIALS_JSON": raw},
        secret_purposes={"GOOGLE_APPLICATION_CREDENTIALS_JSON": "target_provider"},
        runner=fake_runner,
    )

    credential_path = Path(captured["env"]["GOOGLE_APPLICATION_CREDENTIALS"])
    assert credential_path.read_text(encoding="utf-8") == raw
    assert credential_path.stat().st_mode & 0o777 == 0o600
    assert credential_path.is_relative_to(world_dir)
    assert "GOOGLE_APPLICATION_CREDENTIALS_JSON" not in captured["env"]


def test_spawn_source_process_rematerializes_google_credentials_after_world_reset(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "agent"
    process = _source_process(secret_purposes=["target_provider"])
    captured: list[dict[str, str]] = []

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured.append(env)
        return FakeHandle()

    for project_id in ("first", "second"):
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=world_dir,
            world_index=0,
            port_plan=_solo_port_plan("svc"),
            configuration_addresses={},
            secret_values={
                "GOOGLE_APPLICATION_CREDENTIALS_JSON": json.dumps(
                    {"type": "service_account", "project_id": project_id}
                )
            },
            secret_purposes={"GOOGLE_APPLICATION_CREDENTIALS_JSON": "target_provider"},
            runner=fake_runner,
        )

    credential_path = Path(captured[-1]["GOOGLE_APPLICATION_CREDENTIALS"])
    assert (
        json.loads(credential_path.read_text(encoding="utf-8"))["project_id"]
        == "second"
    )
    assert credential_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "raw, message", [("not-json", "not valid JSON"), ("[]", "must contain an object")]
)
def test_spawn_source_process_rejects_invalid_uploaded_google_credentials(
    tmp_path: Path, raw: str, message: str
) -> None:
    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)
    process = _source_process(secret_purposes=["target_provider"])

    invoked = []

    def runner(*args, **kwargs):
        invoked.append(True)
        return FakeHandle()

    with pytest.raises(pr.ProcessRuntimeError, match=message) as excinfo:
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=tmp_path / "worlds" / "w0" / "agent",
            world_index=0,
            port_plan=_solo_port_plan("svc"),
            configuration_addresses={},
            secret_values={"GOOGLE_APPLICATION_CREDENTIALS_JSON": raw},
            secret_purposes={"GOOGLE_APPLICATION_CREDENTIALS_JSON": "target_provider"},
            runner=runner,
        )
    assert invoked == []
    assert excinfo.value.code == "spawn_failed"
    assert excinfo.value.domain is FailureDomain.AGENT


def test_spawn_source_process_creates_the_per_world_scratch_directory(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w2" / "svc"
    process = _source_process()
    plan = _solo_port_plan("svc")

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        return FakeHandle()

    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=2,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert world_dir.is_dir()


@pytest.mark.parametrize(("mode", "expected"), [("per_user", 0o711), ("fixed_user", 0o700)])
def test_the_harness_s_workers_can_pass_through_a_world_dir_only_under_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, expected: int
) -> None:
    """The harness's workers hold no capabilities, yet open what the process writes into its own
    world directory (its tool-call trace) by name. Under per-user isolation that directory is the
    process's, so it lets them pass through; with one fixed user it stays as it was."""
    monkeypatch.setattr(privilege, "_mode", privilege.IsolationMode(mode))
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "svc"

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        return FakeHandle()

    previous = os.umask(0o077)
    try:
        pr.spawn_source_process(
            _source_process(),
            build_dir=build_dir,
            world_dir=world_dir,
            world_index=0,
            port_plan=_solo_port_plan("svc"),
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=fake_runner,
            user_resolver=_fake_user_resolver({"svc-tools": (4444, 5555)}),
            chown=lambda *_, **__: None,
        )
    finally:
        os.umask(previous)

    assert world_dir.stat().st_mode & 0o777 == expected


def test_spawn_source_process_cwd_is_the_build_tree_not_the_world_scratch_dir(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    process = _source_process()
    plan = _solo_port_plan("svc")
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["cwd"] = cwd
        return FakeHandle()

    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert captured["cwd"] == build_dir


def test_spawn_managed_process_requires_credentials_for_postgres(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    postgres = manifest.processes[0]
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.spawn_managed_process(
            postgres,
            port=14000,
            data_dir=tmp_path / "pg",
            credentials=None,
            runner=lambda *a, **k: FakeHandle(),
        )
    assert excinfo.value.code == "spawn_failed"


def test_spawn_managed_process_bootstraps_postgres_once_via_sync_run(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    postgres = manifest.processes[0]
    creds = pr.EngineCredentials(username="harness", password="pw")
    data_dir = tmp_path / "pg"
    bootstrap_calls: list[list[str]] = []
    run_calls: list[list[str]] = []

    def fake_sync_run(argv, **kwargs):
        bootstrap_calls.append(argv)
        (data_dir).mkdir(parents=True, exist_ok=True)
        (data_dir / "PG_VERSION").write_text("16\n")
        return subprocess.CompletedProcess(argv, 0)

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        run_calls.append(argv)
        return FakeHandle()

    pr.spawn_managed_process(
        postgres,
        port=14000,
        data_dir=data_dir,
        credentials=creds,
        runner=fake_runner,
        sync_run=fake_sync_run,
    )
    assert len(bootstrap_calls) == 1
    assert Path(bootstrap_calls[0][0]).name == "initdb"
    assert "--encoding=UTF8" in bootstrap_calls[0]
    assert "--locale=C" in bootstrap_calls[0]
    assert Path(run_calls[0][0]).name == "postgres"
    # No pwfile left behind after bootstrap.
    assert not any(p.name.endswith(".pwfile") for p in data_dir.parent.glob(".*"))

    # A second spawn against the same already-initialized data_dir must not bootstrap again.
    pr.spawn_managed_process(
        postgres,
        port=14000,
        data_dir=data_dir,
        credentials=creds,
        runner=fake_runner,
        sync_run=fake_sync_run,
    )
    assert len(bootstrap_calls) == 1


# --- F7 (MAJOR): the pwfile is created 0600 atomically, not write-then-chmod ---------------------


def test_spawn_managed_process_creates_the_pwfile_with_o_excl_and_0600_atomically(
    tmp_path: Path,
) -> None:
    """F7, p5-round1-review. `write_text` then `os.chmod` creates the file at `0666 & ~umask`
    (typically 0644) and only narrows it afterward — a classic create-then-chmod TOCTOU that
    leaves the generated superuser password world-readable for the window in between.
    `os.open`'s own arguments are captured directly (the mode at CREATION, not observed after the
    fact, which cannot distinguish "created narrow" from "created wide, narrowed a moment later")."""
    import os as os_module

    manifest = _manifest()
    postgres = manifest.processes[0]
    creds = pr.EngineCredentials(username="harness", password="s3cr3t")
    data_dir = tmp_path / "pg"
    captured: dict[str, Any] = {}
    real_open = os_module.open

    def spy_open(path, flags, mode=0o777, *args, **kwargs):
        if str(path).endswith(".pwfile"):
            captured["flags"] = flags
            captured["mode"] = mode
        return real_open(path, flags, mode, *args, **kwargs)

    def fake_sync_run(argv, **kwargs):
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "PG_VERSION").write_text("16\n")
        return subprocess.CompletedProcess(argv, 0)

    pr.os.open = spy_open
    try:
        pr.spawn_managed_process(
            postgres,
            port=14000,
            data_dir=data_dir,
            credentials=creds,
            runner=lambda *a, **k: FakeHandle(),
            sync_run=fake_sync_run,
        )
    finally:
        pr.os.open = real_open

    assert captured["mode"] == 0o600
    assert captured["flags"] & os_module.O_EXCL
    assert captured["flags"] & os_module.O_CREAT


# --- §2b depends_on wait -----------------------------------------------------------------------


def test_depends_on_with_neither_readiness_nor_started_check_returns_immediately() -> (
    None
):
    manifest = _manifest(lambda body: {**body, "readiness": []})
    plan = pr.plan_ports(manifest, instances=1)
    spawned = pr.SpawnedWorldProcess("postgres", FakeHandle(), 14000, None)
    calls = {"n": 0}

    def fake_prober(**kwargs):
        calls["n"] += 1
        return True

    pr.wait_for_dependency(
        manifest,
        "postgres",
        world_index=0,
        port_plan=plan,
        spawned=spawned,
        prober=fake_prober,
    )
    assert (
        calls["n"] == 0
    )  # no readiness declared for `database` in this manifest -> immediate.


def test_depends_on_waits_for_the_capabilitys_readiness_probe() -> None:
    manifest = _manifest()  # `tools` capability has a declared readiness probe.
    plan = pr.plan_ports(manifest, instances=1)
    spawned = pr.SpawnedWorldProcess("tools-api", FakeHandle(), 15001, 0)
    seen: list[tuple[str, int]] = []
    calls = {"n": 0}

    def fake_prober(
        *, protocol, host, port, path, user=None, password=None, dbname=None
    ):
        calls["n"] += 1
        seen.append((host, port))
        return calls["n"] >= 3

    ticks = {"t": 0.0}
    pr.wait_for_dependency(
        manifest,
        "tools-api",
        world_index=0,
        port_plan=plan,
        spawned=spawned,
        prober=fake_prober,
        clock=lambda: ticks["t"],
        sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
    )
    assert calls["n"] == 3
    assert seen[0] == ("localhost", 15001)


def test_wait_for_dependency_requires_every_readiness_probe_backing_the_process() -> (
    None
):
    """F8, p5-round1-review: a process backing two capabilities is only "ready" once ALL of its
    declared readiness probes pass — matching `healthy()`'s own all-probes semantics (§4 point 3).
    A process used to be treated as ready by `depends_on` the moment the FIRST-listed probe
    passed, then immediately reported unhealthy by `healthy()` the instant the second had not."""
    manifest = _manifest(
        lambda body: {
            **body,
            "capabilities": {
                **body["capabilities"],
                "tools_admin": {
                    "protocol": "http",
                    "service": "tools-api",
                    "configuration_name": None,
                },
            },
            "readiness": [
                *body["readiness"],
                {
                    "capability": "tools_admin",
                    "path": "/admin/health",
                    "timeout_seconds": 5,
                    "interval_seconds": 0.1,
                },
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=1)
    spawned = pr.SpawnedWorldProcess("tools-api", FakeHandle(), 15001, 0)
    ready = {"/health": False, "/admin/health": False}
    seen_paths: list[str | None] = []

    def fake_prober(
        *, protocol, host, port, path, user=None, password=None, dbname=None
    ):
        seen_paths.append(path)
        return ready[path]

    ticks = {"t": 0.0}

    def sleep(seconds: float) -> None:
        ticks["t"] += seconds
        if ticks["t"] >= 0.2:
            ready["/health"] = True
        if ticks["t"] >= 0.4:
            ready["/admin/health"] = True

    pr.wait_for_dependency(
        manifest,
        "tools-api",
        world_index=0,
        port_plan=plan,
        spawned=spawned,
        prober=fake_prober,
        clock=lambda: ticks["t"],
        sleep=sleep,
    )
    assert "/admin/health" in seen_paths
    assert ready["/health"] and ready["/admin/health"]


def _control(name: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """A `_body` mutation making `name` the control service, with the users each role carries."""

    def mutate(body: dict[str, Any]) -> dict[str, Any]:
        body["runtime"] = {**body["runtime"], "control_service": name}
        body["processes"] = [
            {**process, "user": "svc-agent" if process["name"] == name else "svc-tools"}
            if process["kind"] == "source"
            else process
            for process in body["processes"]
        ]
        return body

    return mutate


# Only the control service is the agent. The crashing process here is `tools-api`: as the control
# service its failure is the agent's named cause. Beside the agent, a helper that crashes names
# none, and one that stalls names the dependency's cause, never its own name.
_EXITED = [
    pytest.param("tools-api", FailureCause.AGENT_EXITED_BEFORE_READY, id="the agent"),
    pytest.param("agent", None, id="a helper service"),
]
_STALLED = [
    pytest.param("tools-api", FailureCause.AGENT_NOT_READY_IN_TIME, id="the agent"),
    pytest.param("agent", FailureCause.DEPENDENCY_NOT_READY_IN_TIME, id="a helper service"),
]


@pytest.mark.parametrize(("control", "cause"), _STALLED)
def test_depends_on_readiness_probe_timeout_is_a_typed_error(control, cause) -> None:
    manifest = _manifest(_control(control))
    plan = pr.plan_ports(manifest, instances=1)
    spawned = pr.SpawnedWorldProcess("tools-api", FakeHandle(), 15001, 0)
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
    assert excinfo.value.stage == "depends_on"
    assert excinfo.value.code == "depends_on_timeout"
    assert excinfo.value.cause is cause


@pytest.mark.parametrize(("control", "cause"), _EXITED)
def test_depends_on_readiness_fails_immediately_when_source_process_exits(
    control, cause
) -> None:
    manifest = _manifest(_control(control))
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle("RuntimeError: prompt service rejected credentials\n")
    handle.terminated = True
    spawned = pr.SpawnedWorldProcess("tools-api", handle, 15001, 0)
    sleeps: list[float] = []

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=spawned,
            prober=lambda **kwargs: False,
            sleep=sleeps.append,
        )

    assert excinfo.value.code == "spawn_failed"
    assert excinfo.value.domain is pr.FailureDomain.AGENT
    assert excinfo.value.cause is cause
    assert "prompt service rejected credentials" in str(excinfo.value)
    assert sleeps == []


@pytest.mark.parametrize(("control", "cause"), _EXITED)
def test_an_agent_that_crashes_at_import_reads_exited_before_ready(
    tmp_path: Path, control, cause
) -> None:
    """A real process that raises while importing: the cause is closed, the text stays local."""
    manifest = _manifest(
        lambda body: _control(control)(
            {
                **body,
                "readiness": [],
                "processes": [
                    body["processes"][0],
                    {
                        **body["processes"][1],
                        "started_check": {"port": True, "timeout_seconds": 10},
                    },
                    body["processes"][2],
                ],
            }
        )
    )
    plan = pr.plan_ports(manifest, instances=1)
    handle = pr.default_process_runner(
        [sys.executable, "-c", "raise RuntimeError('crashed at import')"],
        cwd=tmp_path,
        env={},
        log_path=tmp_path / "tools-api.log",
    )
    spawned = pr.SpawnedWorldProcess(
        "tools-api", handle, plan.port_for("tools-api", 0), 0
    )

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            manifest, "tools-api", world_index=0, port_plan=plan, spawned=spawned
        )

    assert excinfo.value.code == "spawn_failed"
    assert excinfo.value.cause is cause
    assert "crashed at import" in str(excinfo.value)


def test_a_managed_engine_that_exits_before_ready_has_no_agent_cause() -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [
                {
                    "capability": "database",
                    "timeout_seconds": 5,
                    "interval_seconds": 0.1,
                }
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle()
    handle.terminated = True
    spawned = pr.SpawnedWorldProcess("postgres", handle, 15000, 0)

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            manifest,
            "postgres",
            world_index=0,
            port_plan=plan,
            spawned=spawned,
            prober=lambda **kwargs: False,
            sleep=lambda s: None,
        )

    assert excinfo.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert excinfo.value.cause is None


def test_started_check_log_marker_variant_waits_for_the_marker() -> None:
    """T2, p5-round1-review: the marker now APPEARS after N polls (a mutating fake, same idiom as
    `test_depends_on_waits_for_the_capabilitys_readiness_probe`'s `calls['n'] >= 3`) rather than
    being seeded into `captured_output()` up front — the old fixture could not distinguish "polls
    until the marker appears" from "checks once and returns.\""""
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [],
            "processes": [
                body["processes"][0],
                {
                    **body["processes"][1],
                    "started_check": {"log_marker": "listening", "timeout_seconds": 5},
                },
                body["processes"][2],
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle("booting...\n")
    spawned = pr.SpawnedWorldProcess("tools-api", handle, 15001, 0)
    calls = {"n": 0}

    def mutating_captured_output() -> str:
        calls["n"] += 1
        if calls["n"] >= 3:
            handle._output = "booting...\nlistening on :9\n"
        return handle._output

    handle.captured_output = mutating_captured_output
    ticks = {"t": 0.0}
    pr.wait_for_dependency(
        manifest,
        "tools-api",
        world_index=0,
        port_plan=plan,
        spawned=spawned,
        clock=lambda: ticks["t"],
        sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
    )
    assert calls["n"] >= 3


def test_started_check_log_marker_timeout_is_a_typed_error() -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [],
            "processes": [
                body["processes"][0],
                {
                    **body["processes"][1],
                    "started_check": {"log_marker": "listening", "timeout_seconds": 1},
                },
                body["processes"][2],
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle("booting...\n")  # marker never appears
    spawned = pr.SpawnedWorldProcess("tools-api", handle, 15001, 0)
    ticks = {"t": 0.0}
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=spawned,
            clock=lambda: ticks["t"],
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )
    assert excinfo.value.code == "depends_on_timeout"


def test_started_check_port_variant_probes_the_dependencys_own_allocated_port() -> None:
    """F4, p5-round1-review — MAJOR. §2b (v1.8): `started_check.port` only SELECTS the port-probe
    variant — the dialed port is always the dependency's OWN allocated port (honoring
    `fixed_port`), never a literal. Exercised against a REAL bound socket on the port
    `port_plan.port_for` computes (via `fixed_port`, so the exact port is deterministic rather
    than depending on the formula's value not colliding with something else already listening)."""
    import socket as socket_module

    server = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM)
    server.bind(("localhost", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        manifest = _manifest(
            lambda body: {
                **body,
                "readiness": [],
                "processes": [
                    body["processes"][0],
                    {
                        **body["processes"][1],
                        "fixed_port": port,
                        "started_check": {"port": True, "timeout_seconds": 5},
                    },
                    body["processes"][2],
                ],
            }
        )
        plan = pr.plan_ports(manifest, instances=1)
        assert plan.port_for("tools-api", 0) == port
        spawned = pr.SpawnedWorldProcess("tools-api", FakeHandle(), port, 0)
        pr.wait_for_dependency(
            manifest, "tools-api", world_index=0, port_plan=plan, spawned=spawned
        )
    finally:
        server.close()


def test_started_check_port_variant_dials_the_world_specific_formula_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F4: without `fixed_port`, the dialed port must be world-`world_index`'s OWN formula port —
    proven by monkeypatching the underlying TCP probe and asserting the exact port dialed, which a
    real-server-bind test cannot show as directly (it can only prove "some port worked")."""
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [],
            "processes": [
                body["processes"][0],
                {
                    **body["processes"][1],
                    "started_check": {"port": True, "timeout_seconds": 5},
                },
                body["processes"][2],
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=3)
    expected_port = plan.port_for("tools-api", 2)
    assert (
        expected_port == 15201
    )  # ordinal 1, world 2 — NOT the same as world 0's 15001.
    dialed: list[tuple[str, int]] = []

    def fake_tcp_probe(host: str, port: int, *, timeout: float = 0.75) -> bool:
        dialed.append((host, port))
        return True

    monkeypatch.setattr(pr, "_tcp_probe", fake_tcp_probe)
    spawned = pr.SpawnedWorldProcess("tools-api", FakeHandle(), expected_port, 2)
    pr.wait_for_dependency(
        manifest, "tools-api", world_index=2, port_plan=plan, spawned=spawned
    )
    assert dialed == [("localhost", expected_port)]


@pytest.mark.parametrize(("control", "cause"), _STALLED)
def test_started_check_port_variant_timeout_when_nothing_listens(control, cause) -> None:
    manifest = _manifest(
        lambda body: _control(control)(
            {
                **body,
                "readiness": [],
                "processes": [
                    body["processes"][0],
                    {
                        **body["processes"][1],
                        "fixed_port": 1,
                        "started_check": {"port": True, "timeout_seconds": 1},
                    },
                    body["processes"][2],
                ],
            }
        )
    )
    plan = pr.plan_ports(manifest, instances=1)
    spawned = pr.SpawnedWorldProcess("tools-api", FakeHandle(), 1, 0)
    ticks = {"t": 0.0}
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=spawned,
            clock=lambda: ticks["t"],
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )
    assert excinfo.value.code == "depends_on_timeout"
    assert excinfo.value.cause is cause


def test_spawn_world_spawns_in_dependency_order_and_waits_between(
    tmp_path: Path,
) -> None:
    manifest = _manifest(
        lambda body: {**body, "readiness": []}
    )  # skip real readiness waits
    plan = pr.plan_ports(manifest, instances=2)
    for name in ("tools-api", "agent"):
        pr.build_tree_dir(tmp_path, name).mkdir(parents=True)
    credentials = pr.generate_engine_credentials(manifest, token=lambda: "PW")
    spawn_order: list[str] = []

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        spawn_order.append(argv[0])
        return FakeHandle()

    def fake_sync_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0)

    context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=credentials,
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
        sync_run=fake_sync_run,
    )
    result = pr.spawn_world(manifest, world_index=0, context=context)
    assert set(result.handles) == {"postgres", "tools-api", "agent"}
    # postgres has no dependency; tools-api depends on postgres; agent depends on both.
    spawn_names = [Path(cmd).name for cmd in spawn_order]
    assert spawn_names.index("postgres") < spawn_names.index(
        "node"
    )  # tools-api's run_command[0]
    assert spawn_names.index("node") < spawn_names.index(
        "python3"
    )  # agent's run_command[0]


@pytest.mark.parametrize(("control", "cause"), _EXITED)
def test_spawn_world_keeps_the_cause_of_a_source_process_that_crashes_at_import(
    tmp_path: Path, control, cause
) -> None:
    manifest = _manifest(
        lambda body: _control(control)(
            {
                **body,
                "readiness": [],
                "processes": [
                    body["processes"][0],
                    {
                        **body["processes"][1],
                        "started_check": {"port": True, "timeout_seconds": 10},
                    },
                    body["processes"][2],
                ],
            }
        )
    )
    plan = pr.plan_ports(manifest, instances=1)
    # The agent starts from a private copy of its build tree, so the tree must exist.
    for name in ("tools-api", "agent"):
        pr.build_tree_dir(tmp_path, name).mkdir(parents=True)
    credentials = pr.generate_engine_credentials(manifest, token=lambda: "PW")

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        if argv[0] != "node":
            return FakeHandle()
        return pr.default_process_runner(
            [sys.executable, "-c", "raise RuntimeError('crashed at import')"],
            cwd=tmp_path,
            env={},
            log_path=log_path,
        )

    context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=credentials,
        secret_values={},
        secret_purposes={},
        runner=runner,
        sync_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
    )

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.spawn_world(manifest, world_index=0, context=context)

    assert excinfo.value.process == "tools-api"
    assert excinfo.value.cause is cause


def test_spawn_world_waits_for_terminal_source_started_check(tmp_path: Path) -> None:
    """A terminal control process has no dependent edge to wait on its started_check."""
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [],
            "processes": [
                body["processes"][0],
                body["processes"][1],
                {
                    **body["processes"][2],
                    "started_check": {
                        "log_marker": "registered worker",
                        "timeout_seconds": 5,
                    },
                },
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=1)
    # The agent starts from a private copy of its build tree, so the tree must exist.
    for name in ("tools-api", "agent"):
        pr.build_tree_dir(tmp_path, name).mkdir(parents=True)
    credentials = pr.generate_engine_credentials(manifest, token=lambda: "PW")
    marker_reads = {"count": 0}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        handle = FakeHandle("registered worker\n" if argv[0] == "python3" else "")
        if argv[0] == "python3":
            original = handle.captured_output

            def captured_output() -> str:
                marker_reads["count"] += 1
                return original()

            handle.captured_output = captured_output
        return handle

    context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=credentials,
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
        sync_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
    )

    pr.spawn_world(manifest, world_index=0, context=context)

    assert marker_reads["count"] == 1


def test_spawn_world_waits_for_terminal_source_process_started_check(
    tmp_path: Path,
) -> None:
    def terminal_check(body: dict[str, Any]) -> dict[str, Any]:
        body["readiness"] = []
        body["processes"][2]["started_check"] = {
            "log_marker": "registered worker",
            "timeout_seconds": 5,
        }
        return body

    manifest = _manifest(terminal_check)
    plan = pr.plan_ports(manifest, instances=1)
    # The agent starts from a private copy of its build tree, so the tree must exist.
    for name in ("tools-api", "agent"):
        pr.build_tree_dir(tmp_path, name).mkdir(parents=True)
    credentials = pr.generate_engine_credentials(manifest, token=lambda: "PW")
    marker_reads = 0

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        handle = FakeHandle("registered worker\n" if argv[0] == "python3" else "")
        if argv[0] == "python3":
            original = handle.captured_output

            def captured_output() -> str:
                nonlocal marker_reads
                marker_reads += 1
                return original()

            handle.captured_output = captured_output
        return handle

    context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=credentials,
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
        sync_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
    )
    pr.spawn_world(manifest, world_index=0, context=context)
    assert marker_reads >= 1


def test_spawn_world_reuses_job_shared_handles_across_worlds(tmp_path: Path) -> None:
    manifest = _manifest(lambda body: {**body, "readiness": []})
    plan = pr.plan_ports(manifest, instances=2)
    for name in ("tools-api", "agent"):
        pr.build_tree_dir(tmp_path, name).mkdir(parents=True)
    credentials = pr.generate_engine_credentials(manifest, token=lambda: "PW")
    spawned_argv0s: list[str] = []

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        spawned_argv0s.append(argv[0])
        return FakeHandle()

    def fake_sync_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0)

    context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=credentials,
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
        sync_run=fake_sync_run,
    )
    world0 = pr.spawn_world(manifest, world_index=0, context=context)
    shared = {
        name: handle
        for name, handle in world0.handles.items()
        if plan.is_job_shared(name)
    }
    assert set(shared) == {"postgres"}
    spawned_argv0s.clear()
    world1 = pr.spawn_world(
        manifest, world_index=1, context=context, shared_handles=shared
    )
    assert "postgres" not in spawned_argv0s  # not respawned for world 1
    assert (
        world1.handles["postgres"] is shared["postgres"]
    )  # the very same handle, reused


# --- §4.3 healthy() ------------------------------------------------------------------------------


def test_healthy_dispatches_to_the_probe_for_each_declared_readiness_entry() -> None:
    manifest = _manifest()  # one readiness entry, for `tools`
    runtime = pr.EnvironmentRuntime(
        runtime_id="r1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=pr.RuntimeState.PREPARING,
        endpoints={
            "tools": pr.RuntimeEndpoint(
                capability="tools",
                protocol="http",
                address="http://localhost:15001",
                configuration_name="TOOLS_API_URL",
            ),
        },
    )
    seen: list[tuple[str, int, str | None]] = []

    def fake_prober(
        *, protocol, host, port, path, user=None, password=None, dbname=None
    ):
        seen.append((host, port, path))
        return True

    assert pr.probe_runtime_health(manifest, runtime, prober=fake_prober) is True
    assert seen == [("localhost", 15001, "/health")]


def test_healthy_is_false_when_a_declared_probe_fails() -> None:
    manifest = _manifest()
    runtime = pr.EnvironmentRuntime(
        runtime_id="r1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=pr.RuntimeState.PREPARING,
        endpoints={
            "tools": pr.RuntimeEndpoint(
                capability="tools",
                protocol="http",
                address="http://localhost:15001",
                configuration_name="TOOLS_API_URL",
            ),
        },
    )
    assert (
        pr.probe_runtime_health(manifest, runtime, prober=lambda **kwargs: False)
        is False
    )


def test_healthy_is_false_when_a_declared_probes_capability_has_no_endpoint() -> None:
    manifest = _manifest()
    runtime = pr.EnvironmentRuntime(
        runtime_id="r1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=pr.RuntimeState.PREPARING,
        endpoints={},
    )
    assert (
        pr.probe_runtime_health(manifest, runtime, prober=lambda **kwargs: True)
        is False
    )


def test_probe_runtime_health_parses_postgres_credentials_out_of_the_endpoint_address() -> (
    None
):
    """F9, p5-round1-review: `probe_runtime_health` only ever sees `EnvironmentRuntime`, not the
    job's credential map — the rendered
    `postgresql://harness:<pw>@localhost:<port>/w<N>` address already carries everything a real
    probe needs, so it is parsed back out rather than threaded separately."""
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [
                {
                    "capability": "database",
                    "timeout_seconds": 5,
                    "interval_seconds": 0.1,
                },
            ],
        }
    )
    runtime = pr.EnvironmentRuntime(
        runtime_id="r1",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=pr.RuntimeState.PREPARING,
        endpoints={
            "database": pr.RuntimeEndpoint(
                capability="database",
                protocol="postgres",
                address="postgresql://harness:s3cr3t@localhost:14000/w0",
                configuration_name="DATABASE_URL",
            ),
        },
    )
    seen: dict[str, Any] = {}

    def fake_prober(
        *, protocol, host, port, path, user=None, password=None, dbname=None
    ):
        seen.update(user=user, password=password, dbname=dbname)
        return True

    assert pr.probe_runtime_health(manifest, runtime, prober=fake_prober) is True
    assert seen == {"user": "harness", "password": "s3cr3t", "dbname": "w0"}


async def _run_healthy(*args: Any, **kwargs: Any) -> bool:
    return await pr.healthy(*args, **kwargs)


def test_healthy_transitions_follow_section_3_and_never_promote() -> None:
    """F6, p5-round1-review — MAJOR (T3). §3's `state` row fixes the legal transitions:
    `preparing->ready`, `ready->unhealthy`, and `unhealthy->ready` ONLY via re-provision reconcile
    (§4 point 1). `healthy()` is not a reconcile, so it may only ever DEMOTE — this replaces the
    old test, which asserted only `preparing->ready` then `ready->unhealthy` in sequence and never
    exercised `unhealthy->?` or `stopped->?` at all, so it could not have caught the promotion bug
    the old implementation actually had (`RuntimeState.READY if is_healthy else UNHEALTHY`, which
    unconditionally promotes ANY prior state to READY on a passing probe)."""
    import asyncio

    manifest = _manifest()
    endpoints = {
        "tools": pr.RuntimeEndpoint(
            capability="tools",
            protocol="http",
            address="http://localhost:15001",
            configuration_name="TOOLS_API_URL",
        ),
    }

    def make(state: pr.RuntimeState) -> pr.EnvironmentRuntime:
        return pr.EnvironmentRuntime(
            runtime_id="r1",
            world_index=0,
            bundle_digest="sha256:" + "0" * 64,
            state=state,
            endpoints=endpoints,
        )

    preparing = make(pr.RuntimeState.PREPARING)
    assert (
        asyncio.run(_run_healthy(manifest, preparing, prober=lambda **kwargs: True))
        is True
    )
    assert preparing.state is pr.RuntimeState.READY  # preparing + healthy -> ready

    still_ready = make(pr.RuntimeState.READY)
    assert (
        asyncio.run(_run_healthy(manifest, still_ready, prober=lambda **kwargs: True))
        is True
    )
    assert still_ready.state is pr.RuntimeState.READY  # ready stays ready

    demoted = make(pr.RuntimeState.READY)
    assert (
        asyncio.run(_run_healthy(manifest, demoted, prober=lambda **kwargs: False))
        is False
    )
    assert (
        demoted.state is pr.RuntimeState.UNHEALTHY
    )  # ready + unhealthy probe -> demote

    stays_unhealthy = make(pr.RuntimeState.UNHEALTHY)
    ok = asyncio.run(
        _run_healthy(manifest, stays_unhealthy, prober=lambda **kwargs: True)
    )
    assert ok is True  # the PROBE passed...
    assert (
        stays_unhealthy.state is pr.RuntimeState.UNHEALTHY
    )  # ...but state is NOT promoted

    stays_stopped = make(pr.RuntimeState.STOPPED)
    asyncio.run(_run_healthy(manifest, stays_stopped, prober=lambda **kwargs: True))
    assert (
        stays_stopped.state is pr.RuntimeState.STOPPED
    )  # only provision()/close() clear this


# --- default probers: real postgres/http exercise, no fakes --------------------------------------


def test_default_capability_prober_falls_back_to_tcp_when_psycopg_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The postgres branch must fall back to a bare TCP probe rather than raising
    `ImportError` on hosts without `psycopg`. Absence is simulated by blocking the
    module in `sys.modules` — the prober imports at call time, so the import genuinely
    fails and the real fallback branch runs regardless of what this venv has installed
    (an environment premise check would flip whenever another lane needs `psycopg`
    present)."""
    monkeypatch.setitem(sys.modules, "psycopg", None)
    import socket as socket_module

    server = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM)
    server.bind(("localhost", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        assert (
            pr.default_capability_prober(
                protocol=CapabilityProtocol.POSTGRES,
                host="localhost",
                port=port,
                path=None,
            )
            is True
        )
    finally:
        server.close()


def test_default_capability_prober_tcp_probe_is_false_when_nothing_listens() -> None:
    assert (
        pr.default_capability_prober(
            protocol=CapabilityProtocol.TCP, host="localhost", port=1, path=None
        )
        is False
    )


def test_probe_postgres_runs_a_real_select_1_when_credentials_are_supplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F9, p5-round1-review — MAJOR. Previously connected as `user="postgres", dbname="postgres"`
    (neither exists — the catalog's `initdb -U harness` creates only `harness`) and treated almost
    any resulting `OperationalError` as "answered, therefore ready." With real credentials, this
    must run an actual query — proven with a fake `psycopg` module, since no real server is
    available in this lane."""
    executed: list[str] = []

    class FakeConnection:
        def execute(self, query: str) -> None:
            executed.append(query)

        def close(self) -> None:
            pass

    def fake_connect(**kwargs: Any) -> FakeConnection:
        assert kwargs["user"] == "harness"
        assert kwargs["dbname"] == "w0"
        return FakeConnection()

    fake_module = types.ModuleType("psycopg")
    fake_module.connect = fake_connect
    fake_module.OperationalError = type("OperationalError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "psycopg", fake_module)

    assert (
        pr._probe_postgres(
            "localhost", 14000, user="harness", password="pw", dbname="w0"
        )
        is True
    )
    assert executed == ["SELECT 1"]


def test_probe_postgres_treats_a_starting_up_server_as_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old substring-match heuristic treated `FATAL: the database system is starting up`
    (postgres's OWN response while still in recovery — it binds its listen socket early) as
    "answered, therefore ready." A real `SELECT 1` cannot be fooled by it."""
    fake_module = types.ModuleType("psycopg")
    operational_error = type("OperationalError", (Exception,), {})
    fake_module.OperationalError = operational_error

    class FakeConnection:
        def execute(self, query: str) -> None:
            raise operational_error("the database system is starting up")

        def close(self) -> None:
            pass

    fake_module.connect = lambda **kwargs: FakeConnection()
    monkeypatch.setitem(sys.modules, "psycopg", fake_module)

    assert (
        pr._probe_postgres(
            "localhost", 14000, user="harness", password="pw", dbname="w0"
        )
        is False
    )


def test_probe_postgres_falls_back_to_tcp_when_credentials_are_not_supplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even when `psycopg` IS available, no generated credentials means no real query is
    possible — falls back to the same TCP-only check as the psycopg-absent case, never fabricates
    a connection attempt without something to authenticate with."""
    import socket as socket_module

    def fake_connect(**kwargs: Any) -> None:
        raise AssertionError("must not attempt to connect without credentials")

    fake_module = types.ModuleType("psycopg")
    fake_module.connect = fake_connect
    fake_module.OperationalError = Exception
    monkeypatch.setitem(sys.modules, "psycopg", fake_module)

    server = socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM)
    server.bind(("localhost", 0))
    server.listen(1)
    try:
        port = server.getsockname()[1]
        assert pr._probe_postgres("localhost", port) is True  # no user/dbname given
    finally:
        server.close()


def test_probe_http_against_a_real_server_reports_2xx_as_ready() -> None:
    """T7, p5-round1-review: `_probe_http` — the default prober for the one capability the shared
    manifest actually declares a readiness probe for — had zero direct coverage; every readiness
    test in this file injects a fake `prober` instead."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib method name
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: Any) -> None:  # silence stderr noise
            pass

    server = http.server.HTTPServer(("localhost", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        assert (
            pr.default_capability_prober(
                protocol=CapabilityProtocol.HTTP,
                host="localhost",
                port=port,
                path="/health",
            )
            is True
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_probe_http_reports_not_ready_when_nothing_listens() -> None:
    assert (
        pr.default_capability_prober(
            protocol=CapabilityProtocol.HTTP, host="localhost", port=1, path="/health"
        )
        is False
    )


def test_probe_http_without_path_falls_back_to_tcp_for_post_only_server() -> None:
    """An HTTP server with no GET readiness path (e.g. a POST-only chat server returning 501
    on GET) cannot pass GET /health, so path=None/'' falls back to TCP listen readiness while
    an explicit path (including '/') continues to require an HTTP 2xx/3xx response."""
    import http.server
    import threading

    class PostOnlyHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - stdlib method name
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"reply":"ok"}')

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.HTTPServer(("localhost", 0), PostOnlyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        assert (
            pr.default_capability_prober(
                protocol=CapabilityProtocol.HTTP,
                host="localhost",
                port=port,
                path="/health",
            )
            is False
        )
        assert (
            pr.default_capability_prober(
                protocol=CapabilityProtocol.HTTP,
                host="localhost",
                port=port,
                path="/",
            )
            is False
        )
        assert (
            pr.default_capability_prober(
                protocol=CapabilityProtocol.HTTP,
                host="localhost",
                port=port,
                path=None,
            )
            is True
        )
        assert (
            pr.default_capability_prober(
                protocol=CapabilityProtocol.HTTP,
                host="localhost",
                port=port,
                path="",
            )
            is True
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_probe_http_without_path_reports_not_ready_when_nothing_listens() -> None:
    assert (
        pr.default_capability_prober(
            protocol=CapabilityProtocol.HTTP, host="localhost", port=1, path=None
        )
        is False
    )


def _read_line_within(process: subprocess.Popen[str], seconds: float) -> str:
    assert process.stdout is not None
    ready, _, _ = select.select([process.stdout], [], [], seconds)
    assert ready, "child process did not answer in time"
    return process.stdout.readline().strip()


def test_probe_http_without_path_is_ready_once_bound_before_the_app_serves() -> None:
    script = (
        "import http.server, sys\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.end_headers()\n"
        "    def log_message(self, *args):\n"
        "        pass\n"
        "server = http.server.HTTPServer(('127.0.0.1', 0), Handler)\n"
        "print(server.server_address[1], flush=True)\n"
        "sys.stdin.readline()\n"
        "print('serving', flush=True)\n"
        "server.serve_forever()\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdin is not None
        port = int(_read_line_within(process, 10))
        assert (
            pr.default_capability_prober(
                protocol=CapabilityProtocol.HTTP,
                host="127.0.0.1",
                port=port,
                path=None,
            )
            is True
        )
        assert process.poll() is None
        process.stdin.write("go\n")
        process.stdin.flush()
        assert _read_line_within(process, 10) == "serving"
        assert (
            pr.default_capability_prober(
                protocol=CapabilityProtocol.HTTP,
                host="127.0.0.1",
                port=port,
                path="/health",
            )
            is True
        )
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                stream.close()


def test_process_runtime_provision_and_healthy_succeed_for_post_only_http_agent(
    tmp_path: Path,
) -> None:
    """End-to-end regression for TH-14692: a real POST-only HTTP server that answers 501 to
    GET /health must pass readiness and healthy() when its readiness probe has path=None."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "server.py").write_text(
        "import http.server, os\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        "    def do_POST(self):\n"
        "        self.send_response(200)\n"
        "        self.end_headers()\n"
        "        self.wfile.write(b'{\"reply\":\"ok\"}')\n"
        "    def log_message(self, *args):\n"
        "        pass\n"
        "http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), Handler).serve_forever()\n",
        encoding="utf-8",
    )
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    work_dir = tmp_path / "work"
    manifest = EnvironmentBundleV2.model_validate(
        {
            "schema_version": "futureagi.environment-bundle.v2",
            "digest": "sha256:" + "a" * 64,
            "name": "post-only-agent",
            "runtime": {
                "kind": "process",
                "control_service": "agent",
                "evidence_seam": "tool_trace",
            },
            "processes": [
                {
                    "name": "agent",
                    "kind": "source",
                    "working_directory": ".",
                    "run_command": [sys.executable, "server.py"],
                    "environment": {"PORT": "{{PORT_agent}}"},
                    "user": "svc-agent",
                }
            ],
            "capabilities": {
                "target_http": {
                    "protocol": "http",
                    "service": "agent",
                    "container_port": 8080,
                    "configuration_name": "TARGET_HTTP_URL",
                }
            },
            "readiness": [
                {
                    "capability": "target_http",
                    "path": None,
                    "timeout_seconds": 10.0,
                    "interval_seconds": 0.05,
                }
            ],
            "provenance": {
                "source_kind": "repository",
                "repository": "example/post-only-agent",
                "source_digest": "b" * 64,
            },
        }
    )
    provider = pr.ProcessRuntimeProvider(
        secrets_path=tmp_path / "secrets.json",
        user_resolver=lambda _: None,
        cpu_observer=lambda: 64,
        mem_observer=lambda: 64,
    )

    async def exercise() -> None:
        try:
            runtimes = await provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=work_dir,
                instances=1,
                require_declared_user=False,
            )
            assert len(runtimes) == 1
            assert await provider.healthy(runtimes[0], work_directory=work_dir) is True
        finally:
            await provider.close(work_directory=work_dir)

    asyncio.run(exercise())


# =================================================================================================
# Phase 6: seed application, baseline freeze, world clone, reset, conformance gate, provision/close
# =================================================================================================
#
# `_manifest()` above already carries one postgres store (`template_database`, job-shared,
# sentinel `SELECT 1` = `"1"`) — reused everywhere below unless a test needs a different strategy,
# in which case a `mutate` callback swaps `seed.stores[0].baseline` (and, where the row content
# under test matters, `migrations`/`seed_files`). `fake_sync_run`/`SqlSpy` below are this section's
# own `ProcessRunner`/`CapabilityProber`-equivalent fakes — no real postgres/redis/rabbitmq/docker
# anywhere, per the module docstring.


def _fake_sync_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def _recording_sync_run(calls: list[Any]) -> Callable[..., subprocess.CompletedProcess]:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return run


def _pg_spy_row(value: Any) -> list[tuple[Any, ...]]:
    return [(value,)]


def _recording_prober(*, fail_times: int = 0) -> Callable[..., bool]:
    """t1/N2, p6-review-r2: the promote-path fixtures used to inject `prober=lambda **kwargs:
    True` — a fast pass that made `provision()`'s PREPARING->READY promotion and `reset()`'s
    post-sentinel probe structurally unable to observe whether either one actually POLLED (N2) or
    merely sampled once, the exact class of gap t1 was raised about for `_wait_for_store_ready`.
    `fail_times=0` (the default) keeps every EXISTING test's prior instant-pass behavior
    unchanged; a test proving the poll passes `fail_times=N` and asserts `len(prober.calls) > 1`
    or that state ends up correct only after N+1 calls."""
    calls: list[dict[str, Any]] = []
    remaining = [fail_times]

    def prober(**kwargs: Any) -> bool:
        calls.append(kwargs)
        if remaining[0] > 0:
            remaining[0] -= 1
            return False
        return True

    prober.calls = calls  # type: ignore[attr-defined]
    return prober


class SqlSpy:
    """A fake `SqlRunner`: records every `(dbname, statement)` call, in order — the "SQL spy" the
    task calls for — and simulates just enough real postgres semantics for the baseline-freeze /
    world-clone / reset / conformance-gate state machines to run against without a real server:
    `CREATE`/`DROP`/`ALTER ... TEMPLATE` database bookkeeping, `to_regclass` existence checks,
    `pg_tables`/`COUNT(*)` row counts, and a fixed answer for any `sentinel.query` a test seeds via
    `answers`. `canary_leaks` deliberately makes the conformance canary visible across databases,
    for the gate's FAIL-path test.
    """

    def __init__(
        self,
        *,
        answers: dict[str, list[tuple[Any, ...]]] | None = None,
        canary_leaks: bool = False,
        seeded_tables: dict[str, set[str]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, str]] = []
        self.databases: dict[str, set[str]] = {}
        self.row_data: dict[tuple[str, str], int] = {}
        self.answers = answers or {}
        self.canary_leaks = canary_leaks
        # What a freshly `CREATE DATABASE`'d name starts with — simulates "the seed already
        # landed" (a real `psql -f ...` would have populated it; the fake `sync_run` this spy
        # runs alongside is a structural no-op, per the module docstring).
        self.seeded_tables = seeded_tables or {}

    def __call__(
        self,
        *,
        host: str,
        port: int,
        user: str,
        password: str,
        dbname: str,
        statement: str,
        read_only: bool = False,
    ) -> list[tuple[Any, ...]]:
        self.calls.append((dbname, statement))
        body = statement.strip()
        if read_only:
            # N8, p6-review-r2: simulates postgres's own `SET default_transaction_read_only = on`
            # rejecting a non-SELECT statement on a read-only session — the exact class of driver
            # error `_call_sql` converts to `store_statement_failed`. Checked PER STATEMENT, not
            # just the string's own prefix — psycopg3's simple-query protocol runs every `;`-
            # separated statement in one unparameterized `execute()` call, which is exactly how a
            # sentinel like `"SELECT 1; DROP TABLE riders"` smuggles a write past a naive
            # starts-with-SELECT check while still LOOKING like a read at a glance.
            for sub_statement in body.split(";"):
                sub = sub_statement.strip()
                if sub and not sub.upper().startswith(("SELECT", "WITH")):
                    raise RuntimeError(
                        f"cannot execute {sub!r} in a read-only transaction"
                    )
        if body in self.answers:
            return self.answers[body]
        if body == "SELECT 1":
            return [(1,)]  # `_manifest()`'s own default sentinel query.
        if body.startswith("CREATE DATABASE") and "TEMPLATE" not in body:
            name = body.split('"')[1]
            self.databases[name] = set(self.seeded_tables.get(name, set()))
            return []
        if "TEMPLATE" in body and body.startswith("CREATE DATABASE"):
            source, target = body.split('"')[1], body.split('"')[3]
            self.databases[source] = set(self.databases.get(target, set()))
            return []
        if body.startswith("ALTER DATABASE") and "RENAME TO" in body:
            old, new = body.split('"')[1], body.split('"')[3]
            self.databases[new] = self.databases.pop(old, set())
            return []
        if body.startswith("DROP DATABASE"):
            name = body.split('"')[-2]
            self.databases.pop(name, None)
            return []
        if body.startswith("CREATE TABLE") and "_alk_conformance" in body:
            self.databases.setdefault(dbname, set()).add("_alk_conformance")
            if self.canary_leaks:
                leaked = "w1" if dbname == "w0" else "w0"
                self.databases.setdefault(leaked, set()).add("_alk_conformance")
            return []
        if body.startswith("SELECT to_regclass"):
            present = "_alk_conformance" in self.databases.get(dbname, set())
            return [(present,)]
        if body.startswith("SELECT tablename FROM pg_tables"):
            return [(table,) for table in sorted(self.databases.get(dbname, set()))]
        if body.startswith("SELECT COUNT(*)"):
            table = body.split('"')[1]
            return [(self.row_data.get((dbname, table), 0),)]
        return []


def _postgres_creds(m: EnvironmentBundleV2) -> dict[str, pr.EngineCredentials]:
    return pr.generate_engine_credentials(m, token=lambda: "PW")


def _spawn_context(
    manifest: EnvironmentBundleV2,
    *,
    instances: int = 2,
    bundle_dir: Path,
    sql_runner: Any = None,
    redis_runner: Any = None,
    rabbitmq_inspector: Any = None,
    rabbitmq_declare: Any = None,
    rabbitmq_delete: Any = None,
    rabbitmq_import: Any = None,
    runner: Any = None,
    sync_run: Any = None,
    prober: Any = None,
    work_directory: Path,
) -> pr.SpawnContext:
    port_plan = pr.plan_ports(manifest, instances=instances)
    for process in manifest.processes:
        if isinstance(process, SourceProcess):
            pr.build_tree_dir(work_directory, process.name).mkdir(
                parents=True, exist_ok=True
            )
    credentials = _postgres_creds(manifest)
    return pr.SpawnContext(
        work_directory=work_directory,
        port_plan=port_plan,
        credentials=credentials,
        secret_values={},
        secret_purposes={},
        runner=runner or (lambda *a, **k: FakeHandle()),
        sync_run=sync_run or _fake_sync_run,
        sql_runner=sql_runner or SqlSpy(),
        redis_runner=redis_runner or (lambda **kwargs: None),
        rabbitmq_inspector=rabbitmq_inspector or (lambda **kwargs: 0),
        # m8, p6-review-r1: `SpawnContext`'s real defaults for these two now make an actual HTTP
        # call — every test lane here must fake them explicitly, same rule as every other engine
        # seam in this fixture, so a test that never overrides them never risks a real network
        # call regardless of which store the conformance canary ends up preferring.
        rabbitmq_declare=rabbitmq_declare or (lambda **kwargs: None),
        rabbitmq_delete=rabbitmq_delete or (lambda **kwargs: None),
        # N17, p6-review-r2: same rule — seeding now goes over HTTP too.
        rabbitmq_import=rabbitmq_import or (lambda **kwargs: None),
        bundle_dir=bundle_dir,
        # Declared `readiness` probes are P5's own concern (`wait_for_dependency`/`healthy`
        # already cover them elsewhere in this file) — a fast-pass fake here so Phase 6's own
        # tests, which reuse `_manifest()`'s `tools` readiness entry incidentally, never block on
        # a real HTTP probe against a `FakeHandle` that never actually opened a port. Also what
        # B4's own `_wait_for_store_ready` polls — fast-pass here means every EXISTING freeze/
        # world-clone test keeps its prior (instant, no-wait) behavior unless it opts into a
        # slower fake explicitly (t1's own observability test does exactly that; N2's new
        # observability tests do the same one layer up, at the promote sites).
        prober=prober or _recording_prober(),
    )


# --- §2c seed application ------------------------------------------------------------------------


def test_postgres_seed_argv_shape() -> None:
    argv = pr.postgres_seed_argv(
        port=14000,
        dbname="alk_baseline_postgres",
        user="harness",
        file=Path("db/schema.sql"),
    )
    assert argv == [
        "psql",
        "-h",
        "localhost",
        "-p",
        "14000",
        "-U",
        "harness",
        "-d",
        "alk_baseline_postgres",
        "-v",
        "ON_ERROR_STOP=1",
        "-X",
        "-f",
        "db/schema.sql",
    ]


def test_redis_seed_argv_has_no_file_flag_stdin_carries_the_commands() -> None:
    assert pr.redis_seed_argv(port=15003) == [
        "redis-cli",
        "-h",
        "localhost",
        "-p",
        "15003",
    ]


def test_default_rabbitmq_definitions_importer_posts_the_file_to_the_definitions_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """N17, p6-review-r2: `rabbitmqadmin import` is dropped entirely — seeding now POSTs the raw
    definitions file straight to the management API's own `/api/definitions` endpoint, the same
    HTTP-only seam every other rabbitmq call in this module already uses. No `rabbitmqadmin`
    argv/binary anywhere in this path."""
    definitions_file = tmp_path / "mq" / "defs.json"
    definitions_file.parent.mkdir(parents=True)
    definitions_file.write_bytes(b'{"queues": []}')
    creds = pr.EngineCredentials(username="harness", password="pw")
    requests: list[Any] = []

    def fake_urlopen(request: Any, timeout: float | None = None) -> Any:
        requests.append(request)

        class _Response:
            def __enter__(self) -> "_Response":
                return self

            def __exit__(self, *exc: Any) -> None:
                return None

        return _Response()

    monkeypatch.setattr(pr.urllib.request, "urlopen", fake_urlopen)
    pr.default_rabbitmq_definitions_importer(
        host="localhost",
        port=14002,
        credentials=creds,
        file=definitions_file,
    )
    assert len(requests) == 1
    assert requests[0].full_url == "http://localhost:24002/api/definitions"
    assert requests[0].data == b'{"queues": []}'
    assert requests[0].get_header("Authorization") is not None


def test_apply_store_seed_runs_migrations_then_seed_files_in_listed_order(
    tmp_path: Path,
) -> None:
    calls: list[Any] = []
    store = pr.StoreEntry.model_validate(
        {
            "capability": "database",
            "migrations": ["db/001.sql", "db/002.sql"],
            "seed_files": ["db/seed_a.sql", "db/seed_b.sql"],
            "baseline": {
                "strategy": "template_database",
                "inputs_digest": "sha256:" + "a" * 64,
            },
            "sentinel": {"query": "SELECT 1", "expected": "1"},
        }
    )
    creds = pr.EngineCredentials(username="harness", password="pw")
    pr.apply_store_seed(
        store,
        engine=pr.ManagedEngine.POSTGRES,
        bundle_dir=tmp_path,
        port=14000,
        dbname="x",
        credentials=creds,
        process_name="postgres",
        sync_run=_recording_sync_run(calls),
    )
    files_in_order = [argv[argv.index("-f") + 1] for argv, _ in calls]
    assert files_in_order == [
        str(tmp_path / "db/001.sql"),
        str(tmp_path / "db/002.sql"),
        str(tmp_path / "db/seed_a.sql"),
        str(tmp_path / "db/seed_b.sql"),
    ]


def test_apply_seed_file_postgres_env_keeps_path_and_adds_pgpassword(
    tmp_path: Path,
) -> None:
    """A real bug caught by manual exercise before this test existed: `env=` REPLACES a child's
    environment, not extends it — passing bare `{"PGPASSWORD": ...}` would drop `PATH` and make
    `psql` unfindable outside `subprocess`'s narrow POSIX fallback."""
    calls: list[Any] = []
    creds = pr.EngineCredentials(username="harness", password="s3cr3t")
    pr.apply_seed_file(
        pr.ManagedEngine.POSTGRES,
        tmp_path / "db/schema.sql",
        port=14000,
        dbname="x",
        credentials=creds,
        process_name="postgres",
        sync_run=_recording_sync_run(calls),
    )
    _, kwargs = calls[0]
    assert kwargs["env"]["PGPASSWORD"] == "s3cr3t"
    assert "PATH" in kwargs["env"]


def test_apply_seed_file_imports_sqlite_world_without_psql(
    tmp_path: Path, monkeypatch
) -> None:
    world = tmp_path / "seed" / "world.sqlite"
    world.parent.mkdir()
    world.write_bytes(b"sqlite fixture")
    credentials = pr.EngineCredentials(username="harness", password="pw")
    calls: list[dict[str, Any]] = []

    def import_world(file: Path, **kwargs: Any) -> None:
        calls.append({"file": file, **kwargs})

    monkeypatch.setattr(pr, "apply_postgres_sqlite_world", import_world)

    def unexpected_psql(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("typed SQLite worlds must not be passed to psql")

    pr.apply_seed_file(
        pr.ManagedEngine.POSTGRES,
        world,
        port=14000,
        dbname="baseline",
        credentials=credentials,
        process_name="postgres",
        sync_run=unexpected_psql,
        source_digest="sha256:" + "a" * 64,
    )

    assert calls == [
        {
            "file": world,
            "port": 14000,
            "dbname": "baseline",
            "credentials": credentials,
            "source_digest": "sha256:" + "a" * 64,
        }
    ]


def test_apply_seed_file_compiles_canonical_world_ir_without_psql(
    tmp_path: Path, monkeypatch
) -> None:
    world = tmp_path / "seed" / "world-ir.json"
    world.parent.mkdir()
    world.write_text("{}", encoding="utf-8")
    credentials = pr.EngineCredentials(username="harness", password="pw")
    calls: list[dict[str, Any]] = []

    def apply_world(file: Path, **kwargs: Any) -> None:
        calls.append({"file": file, **kwargs})

    monkeypatch.setattr(pr, "apply_postgres_world_ir", apply_world)

    pr.apply_seed_file(
        pr.ManagedEngine.POSTGRES,
        world,
        port=14000,
        dbname="baseline",
        credentials=credentials,
        process_name="postgres",
        sync_run=lambda *_args, **_kwargs: pytest.fail(
            "canonical World IR must not be passed to psql"
        ),
        source_digest="sha256:" + "a" * 64,
    )

    assert calls == [
        {
            "file": world,
            "port": 14000,
            "dbname": "baseline",
            "credentials": credentials,
            "source_digest": "sha256:" + "a" * 64,
        }
    ]


@pytest.mark.parametrize("schema_changed", [False, True])
def test_canonical_seed_replays_bundled_discovery_without_authoring_directory(
    tmp_path: Path, monkeypatch, schema_changed: bool
) -> None:
    from contextlib import nullcontext

    from fi.alk.harness.compile import postgres as compiler
    from fi.alk.harness.source_model import SourceModel
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR

    discovered = SourceModel.create(
        source_digest="sha256:" + "a" * 64,
        engine="postgres",
        engine_version="16",
        configuration_names=("APPLICATION_MODE",),
    )
    inspected = SourceModel.create(
        source_digest=discovered.source_digest,
        engine="postgres",
        engine_version="17" if schema_changed else "16",
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(discovered.model_dump_json())
    world = WorldIR.create(source_model_fingerprint=discovered.fingerprint, tables=())
    (seed / "world-ir.json").write_text(world.model_dump_json())
    applied = []
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )
    monkeypatch.setattr(schema, "inspect_postgres", lambda *_args, **_kwargs: inspected)
    monkeypatch.setattr(
        compiler,
        "apply_postgres",
        lambda _connection, compiled: applied.append(compiled),
    )

    def replay():
        pr.apply_postgres_world_ir(
            seed / "world-ir.json",
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            source_digest=discovered.source_digest,
        )

    if schema_changed:
        with pytest.raises(
            pr.GenericWorldSeedError, match="source_model_fingerprint_mismatch"
        ):
            replay()
        assert not applied
    else:
        replay()
        assert applied[0].source_schema_hash == discovered.fingerprint


@pytest.mark.parametrize(
    ("built_with", "live_adds", "applies", "wider_log"),
    [
        ((), ("_alk_actors",), True, False),
        ((), ("_alk_actors",), True, True),
        (("_alk_actors",), ("_alk_actors",), True, False),
        ((), ("orders",), False, False),
    ],
    ids=[
        "actors-added-after-build",
        "actor-columns-on-the-log",
        "built-with-actors",
        "agent-schema-changed",
    ],
)
def test_canonical_seed_checks_the_world_as_built_whatever_alk_adds_later(
    tmp_path: Path,
    monkeypatch,
    built_with: tuple[str, ...],
    live_adds: tuple[str, ...],
    applies: bool,
    wider_log: bool,
) -> None:
    from contextlib import nullcontext

    from fi.alk.harness.compile import postgres as compiler
    from fi.alk.harness.source_model import (
        LogicalType,
        SourceColumn,
        SourceModel,
        SourceTable,
    )
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR

    def table(name: str, *more: str) -> SourceTable:
        columns = tuple(
            SourceColumn(
                name=one,
                logical_type=LogicalType.STRING,
                native_type="text",
                nullable=one != "id",
                has_default=False,
            )
            for one in ("id", *more)
        )
        return SourceTable(name=name, columns=columns, primary_key=("id",))

    digest = "sha256:" + "a" * 64
    built = ("_alk_tool_trace", "items", *built_with)
    recorded = SourceModel.create(
        source_digest=digest, engine="postgres", tables=tuple(map(table, built))
    )
    live_tables = tuple(map(table, (*built, *live_adds)))
    if wider_log:
        # Seeded with an actor, the action log has the actor columns the build's log lacked.
        live_tables = (
            table("_alk_tool_trace", "actor_id", "outcome"),
            *live_tables[1:],
        )
    live = SourceModel.create(
        source_digest=digest, engine="postgres", tables=live_tables
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(recorded.model_dump_json())
    (seed / "world-ir.json").write_text(
        WorldIR.create(
            source_model_fingerprint=recorded.fingerprint, tables=()
        ).model_dump_json()
    )
    applied = []
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )
    monkeypatch.setattr(schema, "inspect_postgres", lambda *_args, **_kwargs: live)
    monkeypatch.setattr(
        compiler,
        "apply_postgres",
        lambda _connection, compiled: applied.append(compiled),
    )

    def seed_world():
        pr.apply_postgres_world_ir(
            seed / "world-ir.json",
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            source_digest=digest,
        )

    if applies:
        seed_world()
        assert applied[0].source_schema_hash == recorded.fingerprint
    else:
        with pytest.raises(
            pr.GenericWorldSeedError, match="source_model_fingerprint_mismatch"
        ):
            seed_world()
        assert not applied


@pytest.mark.parametrize(
    ("built", "live", "applies"),
    [
        (("items",), ("_alk_tool_trace", "items"), True),
        (("_alk_tool_trace", "items"), ("_alk_tool_trace+", "items"), True),
        (("_alk_tool_trace", "items"), ("_alk_tool_trace", "items"), True),
        (("_alk_tool_trace", "items"), ("_alk_tool_trace", "items", "orders"), False),
        (("_alk_tool_trace", "items"), ("_alk_tool_trace", "items+"), False),
    ],
    ids=[
        "log-the-build-did-not-record",
        "log-widened-since-the-build",
        "same-harness",
        "agent-table-added",
        "agent-column-added",
    ],
)
def test_canonical_seed_reads_the_harness_tables_as_the_build_recorded_them(
    tmp_path: Path, monkeypatch, built: tuple[str, ...], live: tuple[str, ...], applies: bool
) -> None:
    """Certify-only seeds a saved World IR under whatever harness runs it: the harness's own
    `_alk_` tables never change the fingerprint, any change to the agent's schema does."""
    from contextlib import nullcontext

    from fi.alk.harness.compile import postgres as compiler
    from fi.alk.harness.source_model import LogicalType, SourceColumn, SourceModel, SourceTable
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR

    def table(spec: str) -> SourceTable:
        name = spec.rstrip("+")
        names = ("id", "extra") if spec.endswith("+") else ("id",)
        columns = tuple(
            SourceColumn(
                name=one,
                logical_type=LogicalType.STRING,
                native_type="text",
                nullable=one != "id",
                has_default=False,
            )
            for one in names
        )
        return SourceTable(name=name, columns=columns, primary_key=("id",))

    digest = "sha256:" + "b" * 64
    recorded = SourceModel.create(source_digest=digest, engine="postgres", tables=tuple(map(table, built)))
    inspected = SourceModel.create(source_digest=digest, engine="postgres", tables=tuple(map(table, live)))
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(recorded.model_dump_json())
    (seed / "world-ir.json").write_text(
        WorldIR.create(source_model_fingerprint=recorded.fingerprint, tables=()).model_dump_json()
    )
    applied = []
    monkeypatch.setitem(
        sys.modules, "psycopg", types.SimpleNamespace(connect=lambda **_: nullcontext(object()))
    )
    monkeypatch.setattr(schema, "inspect_postgres", lambda *_args, **_kwargs: inspected)
    monkeypatch.setattr(compiler, "apply_postgres", lambda _connection, compiled: applied.append(compiled))

    def seed_world():
        pr.apply_postgres_world_ir(
            seed / "world-ir.json",
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            source_digest=digest,
        )

    if applies:
        seed_world()
        assert applied[0].source_schema_hash == recorded.fingerprint
    else:
        with pytest.raises(pr.GenericWorldSeedError):
            seed_world()
        assert not applied


@pytest.mark.parametrize(
    ("extra_table", "seeds"),
    [("_alk_tool_trace", True), ("harness_seed_sentinel", True), ("audit_log", False)],
)
def test_canonical_seed_reads_past_the_harness_tables_in_the_live_schema(
    tmp_path: Path, monkeypatch, extra_table: str, seeds: bool
) -> None:
    from contextlib import nullcontext

    from fi.alk.harness.compile import postgres as compiler
    from fi.alk.harness.source_model import (
        LogicalType,
        SourceColumn,
        SourceModel,
        SourceTable,
    )
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR

    def table(name: str) -> SourceTable:
        column = SourceColumn(
            name="id",
            logical_type=LogicalType.STRING,
            native_type="text",
            nullable=False,
            has_default=False,
        )
        return SourceTable(name=name, columns=(column,), primary_key=("id",))

    discovered = SourceModel.create(
        source_digest="sha256:" + "a" * 64,
        engine="postgres",
        engine_version="16",
        tables=(table("orders"),),
    )
    inspected = SourceModel.create(
        source_digest=discovered.source_digest,
        engine="postgres",
        engine_version="16",
        tables=(table(extra_table), table("orders")),
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(discovered.model_dump_json())
    world = WorldIR.create(source_model_fingerprint=discovered.fingerprint, tables=())
    (seed / "world-ir.json").write_text(world.model_dump_json())
    applied = []
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )
    monkeypatch.setattr(schema, "inspect_postgres", lambda *_args, **_kwargs: inspected)
    monkeypatch.setattr(
        compiler,
        "apply_postgres",
        lambda _connection, compiled: applied.append(compiled),
    )

    def replay():
        pr.apply_postgres_world_ir(
            seed / "world-ir.json",
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            source_digest=discovered.source_digest,
        )

    if seeds:
        replay()
        assert applied[0].source_schema_hash == discovered.fingerprint
    else:
        with pytest.raises(
            pr.GenericWorldSeedError, match="source_model_fingerprint_mismatch"
        ):
            replay()
        assert not applied


def test_canonical_seed_names_a_source_model_recorded_for_other_source(
    tmp_path: Path, monkeypatch
) -> None:
    from contextlib import nullcontext

    from fi.alk.harness.source_model import SourceModel
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR

    recorded = SourceModel.create(source_digest="sha256:" + "a" * 64, engine="none")
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(recorded.model_dump_json())
    world = WorldIR.create(source_model_fingerprint=recorded.fingerprint, tables=())
    (seed / "world-ir.json").write_text(world.model_dump_json())
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )
    monkeypatch.setattr(
        schema,
        "inspect_postgres",
        lambda *_args, source_digest, **_kwargs: SourceModel.create(
            source_digest=source_digest, engine="postgres"
        ),
    )

    with pytest.raises(pr.ProcessRuntimeError) as raised:
        pr.apply_seed_file(
            pr.ManagedEngine.POSTGRES,
            seed / "world-ir.json",
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            process_name="world-db",
            sync_run=lambda *args, **kwargs: pytest.fail("must not execute"),
            source_digest="b" * 64,
        )

    assert [item.code for item in raised.value.diagnostics] == [
        "source_model_digest_conflict"
    ]
    assert str(raised.value).endswith(
        "canonical World IR could not be compiled or applied: "
        "source_model_digest_conflict"
    )


def test_typed_postgres_seed_persists_the_accepted_source_and_world(
    tmp_path: Path, monkeypatch
) -> None:
    """Certification inputs are emitted only after the compiled seed is accepted."""
    import sqlite3

    from fi.alk.harness import certification
    from fi.alk.harness.compile import postgres as postgres_compiler
    from fi.alk.harness.source_model import SourceModel
    from fi.alk.harness.source_schema import postgres as postgres_schema
    from fi.alk.harness.world_import import sqlite as sqlite_import
    from fi.alk.harness.world_ir import WorldIR

    world_path = tmp_path / "world.sqlite"
    with sqlite3.connect(world_path):
        pass
    source = SourceModel.create(source_digest="sha256:" + "a" * 64, engine="postgres")
    world = WorldIR.create(source_model_fingerprint=source.fingerprint, tables=())
    compiled = object()
    applied = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = lambda **_kwargs: Connection()
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setattr(postgres_schema, "inspect_postgres", lambda *_a, **_k: source)
    monkeypatch.setattr(
        sqlite_import,
        "import_sqlite_world",
        lambda *_a, **_k: types.SimpleNamespace(world=world),
    )
    monkeypatch.setattr(
        postgres_compiler, "compile_postgres", lambda *_a, **_k: compiled
    )
    monkeypatch.setattr(
        postgres_compiler,
        "apply_postgres",
        lambda connection, program: applied.append((connection, program)),
    )

    artifact_root = tmp_path / "artifacts"
    pr.apply_postgres_sqlite_world(
        world_path,
        port=5432,
        dbname="baseline",
        credentials=pr.EngineCredentials(username="harness", password="pw"),
        source_digest=source.source_digest,
        artifact_root=artifact_root,
    )

    store = certification.GenericHarnessArtifactStore(artifact_root)
    assert store.read_source_model() == source
    assert store.read_world_ir() == world
    assert applied and applied[0][1] is compiled


def test_canonical_seed_retries_with_legacy_schema_visibility_on_pinned_prefix_conflict(
    tmp_path: Path, monkeypatch
) -> None:
    from contextlib import nullcontext

    from fi.alk.harness import certification
    from fi.alk.harness.compile import postgres as compiler
    from fi.alk.harness.source_model import (
        LogicalType,
        SourceColumn,
        SourceModel,
        SourceTable,
    )
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR

    def cart_model(default_expr: str) -> SourceModel:
        return SourceModel.create(
            source_digest="sha256:" + "d" * 64,
            engine="postgres",
            tables=(
                SourceTable(
                    name="cart_items",
                    columns=(
                        SourceColumn(
                            name="id",
                            logical_type=LogicalType.INTEGER,
                            native_type="bigint",
                            nullable=False,
                            has_default=True,
                            default_expression=default_expr,
                        ),
                    ),
                    primary_key=("id",),
                ),
            ),
        )

    pre_pin = cart_model("nextval('cart_items_id_seq'::regclass)")
    post_pin = cart_model("nextval('public.cart_items_id_seq'::regclass)")
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(pre_pin.model_dump_json())
    world = WorldIR.create(source_model_fingerprint=pre_pin.fingerprint, tables=())
    (seed / "world-ir.json").write_text(world.model_dump_json())

    connect_kwargs: list[dict[str, Any]] = []
    inspect_flags: list[bool] = []
    applied = []

    def fake_connect(**kwargs: Any):
        connect_kwargs.append(kwargs)
        return nullcontext(object())

    def fake_inspect(_conn, *, include_schema_in_search_path: bool = False, **_kwargs):
        inspect_flags.append(include_schema_in_search_path)
        return pre_pin if include_schema_in_search_path else post_pin

    monkeypatch.setitem(
        sys.modules, "psycopg", types.SimpleNamespace(connect=fake_connect)
    )
    monkeypatch.setattr(schema, "inspect_postgres", fake_inspect)
    monkeypatch.setattr(
        compiler,
        "apply_postgres",
        lambda _connection, compiled: applied.append(compiled),
    )

    artifact_root = tmp_path / "artifacts"
    pr.apply_postgres_world_ir(
        seed / "world-ir.json",
        port=14000,
        dbname="baseline",
        credentials=pr.EngineCredentials(username="harness", password="pw"),
        source_digest=pre_pin.source_digest,
        artifact_root=artifact_root,
    )

    assert connect_kwargs[0]["autocommit"] is True
    assert inspect_flags == [False, True]
    assert applied[0].source_schema_hash == pre_pin.fingerprint
    store = certification.GenericHarnessArtifactStore(artifact_root)
    assert store.read_source_model() == pre_pin


def test_canonical_seed_retries_on_fingerprint_mismatch_when_source_model_has_no_tables(
    tmp_path: Path, monkeypatch
) -> None:
    from contextlib import nullcontext

    from fi.alk.harness import certification
    from fi.alk.harness.compile import postgres as compiler
    from fi.alk.harness.source_model import (
        LogicalType,
        SourceColumn,
        SourceModel,
        SourceTable,
    )
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR

    digest = "sha256:" + "e" * 64
    code_only = SourceModel.create(source_digest=digest, engine="none")

    def state_model(default_expr: str) -> SourceModel:
        return SourceModel.create(
            source_digest=digest,
            engine="postgres",
            tables=(
                SourceTable(
                    name="cart_items",
                    columns=(
                        SourceColumn(
                            name="id",
                            logical_type=LogicalType.INTEGER,
                            native_type="bigint",
                            nullable=False,
                            has_default=True,
                            default_expression=default_expr,
                        ),
                    ),
                    primary_key=("id",),
                ),
            ),
        )

    pre_pin = state_model("nextval('cart_items_id_seq'::regclass)")
    post_pin = state_model("nextval('public.cart_items_id_seq'::regclass)")
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(code_only.model_dump_json())
    world = WorldIR.create(source_model_fingerprint=pre_pin.fingerprint, tables=())
    (seed / "world-ir.json").write_text(world.model_dump_json())

    inspect_flags: list[bool] = []
    applied = []
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )

    def fake_inspect(_conn, *, include_schema_in_search_path: bool = False, **_kwargs):
        inspect_flags.append(include_schema_in_search_path)
        return pre_pin if include_schema_in_search_path else post_pin

    monkeypatch.setattr(schema, "inspect_postgres", fake_inspect)
    monkeypatch.setattr(
        compiler,
        "apply_postgres",
        lambda _connection, compiled: applied.append(compiled),
    )

    artifact_root = tmp_path / "artifacts"
    pr.apply_postgres_world_ir(
        seed / "world-ir.json",
        port=14000,
        dbname="baseline",
        credentials=pr.EngineCredentials(username="harness", password="pw"),
        source_digest=digest,
        artifact_root=artifact_root,
    )

    assert inspect_flags == [False, True]
    assert applied[0].source_schema_hash == pre_pin.fingerprint
    store = certification.GenericHarnessArtifactStore(artifact_root)
    assert store.read_source_model() == pre_pin


def test_sqlite_seed_retries_with_legacy_schema_visibility_on_pinned_prefix_conflict(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3
    from contextlib import nullcontext

    from fi.alk.harness.compile import postgres as compiler
    from fi.alk.harness.source_model import (
        LogicalType,
        SourceColumn,
        SourceModel,
        SourceTable,
    )
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_import import sqlite as sqlite_import
    from fi.alk.harness.world_ir import WorldIR

    def cart_model(default_expr: str) -> SourceModel:
        return SourceModel.create(
            source_digest="sha256:" + "f" * 64,
            engine="postgres",
            tables=(
                SourceTable(
                    name="cart_items",
                    columns=(
                        SourceColumn(
                            name="id",
                            logical_type=LogicalType.INTEGER,
                            native_type="bigint",
                            nullable=False,
                            has_default=True,
                            default_expression=default_expr,
                        ),
                    ),
                    primary_key=("id",),
                ),
            ),
        )

    pre_pin = cart_model("nextval('cart_items_id_seq'::regclass)")
    post_pin = cart_model("nextval('public.cart_items_id_seq'::regclass)")
    world_path = tmp_path / "world.sqlite"
    with sqlite3.connect(world_path):
        pass
    (tmp_path / "source-model.json").write_text(pre_pin.model_dump_json())

    inspect_flags: list[bool] = []
    applied = []
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )

    def fake_inspect(_conn, *, include_schema_in_search_path: bool = False, **_kwargs):
        inspect_flags.append(include_schema_in_search_path)
        return pre_pin if include_schema_in_search_path else post_pin

    monkeypatch.setattr(schema, "inspect_postgres", fake_inspect)
    monkeypatch.setattr(
        sqlite_import,
        "import_sqlite_world",
        lambda _conn, src, **_k: types.SimpleNamespace(
            world=WorldIR.create(source_model_fingerprint=src.fingerprint, tables=())
        ),
    )
    monkeypatch.setattr(
        compiler,
        "apply_postgres",
        lambda _connection, compiled: applied.append(compiled),
    )

    pr.apply_postgres_sqlite_world(
        world_path,
        port=14000,
        dbname="baseline",
        credentials=pr.EngineCredentials(username="harness", password="pw"),
        source_digest=pre_pin.source_digest,
    )

    assert inspect_flags == [False, True]
    assert applied[0].source_schema_hash == pre_pin.fingerprint


def test_canonical_seed_does_not_retry_digest_conflict_and_preserves_drift_error(
    tmp_path: Path, monkeypatch
) -> None:
    from contextlib import nullcontext

    from fi.alk.harness.source_model import (
        LogicalType,
        SourceColumn,
        SourceModel,
        SourceTable,
    )
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR

    digest = "sha256:" + "a" * 64
    recorded = SourceModel.create(
        source_digest=digest,
        engine="postgres",
        tables=(
            SourceTable(
                name="cart_items",
                columns=(
                    SourceColumn(
                        name="id",
                        logical_type=LogicalType.INTEGER,
                        native_type="bigint",
                        nullable=False,
                        has_default=False,
                    ),
                ),
                primary_key=("id",),
            ),
        ),
    )
    drifted = SourceModel.create(
        source_digest=digest,
        engine="postgres",
        tables=(
            SourceTable(
                name="cart_items",
                columns=(
                    SourceColumn(
                        name="id",
                        logical_type=LogicalType.STRING,
                        native_type="text",
                        nullable=False,
                        has_default=False,
                    ),
                ),
                primary_key=("id",),
            ),
        ),
    )
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(recorded.model_dump_json())
    world = WorldIR.create(source_model_fingerprint=recorded.fingerprint, tables=())
    (seed / "world-ir.json").write_text(world.model_dump_json())

    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )

    # 1. Digest conflict never retries with schema visibility.
    digest_flags: list[bool] = []
    monkeypatch.setattr(
        schema,
        "inspect_postgres",
        lambda _conn, *, source_digest, include_schema_in_search_path=False, **_k: (
            digest_flags.append(include_schema_in_search_path)
            or SourceModel.create(source_digest=source_digest, engine="postgres")
        ),
    )
    with pytest.raises(pr.GenericWorldSeedError, match="source_model_digest_conflict"):
        pr.apply_postgres_world_ir(
            seed / "world-ir.json",
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            source_digest="b" * 64,
        )
    assert digest_flags == [False]

    # 2. Genuine column type drift retries once, still fails closed with Pass 1's conflict.
    drift_flags: list[bool] = []
    monkeypatch.setattr(
        schema,
        "inspect_postgres",
        lambda _conn, *, include_schema_in_search_path=False, **_k: (
            drift_flags.append(include_schema_in_search_path) or drifted
        ),
    )
    with pytest.raises(pr.GenericWorldSeedError, match="source_model_conflict") as exc:
        pr.apply_postgres_world_ir(
            seed / "world-ir.json",
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            source_digest=digest,
        )
    assert drift_flags == [False, True]
    assert exc.value.diagnostics[0].location.table == "cart_items"


def test_canonical_seed_surfaces_legacy_validation_error_after_fingerprint_retry(
    tmp_path: Path, monkeypatch
) -> None:
    from contextlib import nullcontext

    from fi.alk.harness import certification
    from fi.alk.harness.source_model import (
        LogicalType,
        SourceColumn,
        SourceModel,
        SourceTable,
    )
    from fi.alk.harness.source_schema import postgres as schema
    from fi.alk.harness.world_ir import WorldIR, WorldRow, WorldTable, WorldValue

    digest = "sha256:" + "1" * 64
    code_only = SourceModel.create(source_digest=digest, engine="none")

    def state_model(default_expr: str) -> SourceModel:
        return SourceModel.create(
            source_digest=digest,
            engine="postgres",
            tables=(
                SourceTable(
                    name="cart_items",
                    columns=(
                        SourceColumn(
                            name="id",
                            logical_type=LogicalType.INTEGER,
                            native_type="bigint",
                            nullable=False,
                            has_default=True,
                            default_expression=default_expr,
                        ),
                    ),
                    primary_key=("id",),
                ),
            ),
        )

    pre_pin = state_model("nextval('cart_items_id_seq'::regclass)")
    post_pin = state_model("nextval('public.cart_items_id_seq'::regclass)")
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "source-model.json").write_text(code_only.model_dump_json())
    # Fingerprint matches pre_pin, but a row references a nonexistent column.
    world = WorldIR.create(
        source_model_fingerprint=pre_pin.fingerprint,
        tables=(
            WorldTable(
                source_name="cart_items",
                rows=(
                    WorldRow(
                        identity="r1",
                        values={
                            "id": WorldValue.present(LogicalType.INTEGER, 1),
                            "ghost": WorldValue.present(LogicalType.STRING, "x"),
                        },
                    ),
                ),
            ),
        ),
    )
    (seed / "world-ir.json").write_text(world.model_dump_json())

    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        types.SimpleNamespace(connect=lambda **_: nullcontext(object())),
    )
    monkeypatch.setattr(
        schema,
        "inspect_postgres",
        lambda _conn, *, include_schema_in_search_path=False, **_k: (
            pre_pin if include_schema_in_search_path else post_pin
        ),
    )

    artifact_root = tmp_path / "artifacts"
    with pytest.raises(pr.GenericWorldSeedError) as raised:
        pr.apply_postgres_world_ir(
            seed / "world-ir.json",
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            source_digest=digest,
            artifact_root=artifact_root,
        )

    codes = [item.code for item in raised.value.diagnostics]
    assert "unknown_column" in codes
    assert "source_model_fingerprint_mismatch" not in codes
    store = certification.GenericHarnessArtifactStore(artifact_root)
    assert store.read_source_model() == pre_pin


def test_apply_seed_file_requires_provenance_for_typed_world(tmp_path: Path) -> None:
    world = tmp_path / "world.sqlite"
    world.write_bytes(b"sqlite fixture")

    with pytest.raises(pr.ProcessRuntimeError, match="internal_source_digest_missing"):
        pr.apply_seed_file(
            pr.ManagedEngine.POSTGRES,
            world,
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            process_name="postgres",
            sync_run=lambda *args, **kwargs: pytest.fail("must not execute"),
        )


def test_apply_seed_file_preserves_structured_world_diagnostics(
    tmp_path: Path, monkeypatch
) -> None:
    from fi.alk.harness.diagnostics import DiagnosticLocation, HarnessDiagnostic
    from fi.alk.harness.job import HarnessStage

    world = tmp_path / "world.sqlite"
    world.write_bytes(b"sqlite fixture")
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="world_import",
        code="array_shape_mismatch",
        message="array is malformed",
        location=DiagnosticLocation(table="users", column="tags"),
    )

    def reject(*args: Any, **kwargs: Any) -> None:
        raise pr.GenericWorldSeedError((diagnostic,))

    monkeypatch.setattr(pr, "apply_postgres_sqlite_world", reject)

    with pytest.raises(pr.ProcessRuntimeError) as raised:
        pr.apply_seed_file(
            pr.ManagedEngine.POSTGRES,
            world,
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            process_name="postgres",
            sync_run=lambda *args, **kwargs: pytest.fail("must not execute"),
            source_digest="sha256:" + "a" * 64,
        )

    assert raised.value.diagnostics == (diagnostic,)
    assert "array is malformed" not in str(raised.value)
    assert "array_shape_mismatch at users.tags" in str(raised.value)


def test_apply_seed_file_reports_safe_canonical_world_error_code(
    tmp_path: Path, monkeypatch
) -> None:
    from fi.alk.harness.diagnostics import HarnessDiagnostic
    from fi.alk.harness.job import HarnessStage

    world = tmp_path / "world-ir.json"
    world.write_text("{}")
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="postgres_compiler",
        code="foreign_key_missing",
        message="private row contents must not be shown",
    )

    def reject(*args: Any, **kwargs: Any) -> None:
        raise pr.GenericWorldSeedError((diagnostic,))

    monkeypatch.setattr(pr, "apply_postgres_world_ir", reject)

    with pytest.raises(pr.ProcessRuntimeError) as raised:
        pr.apply_seed_file(
            pr.ManagedEngine.POSTGRES,
            world,
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            process_name="postgres",
            sync_run=lambda *args, **kwargs: pytest.fail("must not execute"),
            source_digest="sha256:" + "a" * 64,
        )

    assert raised.value.diagnostics == (diagnostic,)
    assert "foreign_key_missing" in str(raised.value)
    assert "private row contents" not in str(raised.value)


def test_apply_seed_file_types_unadapted_world_import_failure(
    tmp_path: Path, monkeypatch
) -> None:
    world = tmp_path / "world.sqlite"
    world.write_bytes(b"sqlite fixture")

    class CatalogueInspectionFailure(RuntimeError):
        pass

    def reject(*args: Any, **kwargs: Any) -> None:
        raise CatalogueInspectionFailure("private database details")

    monkeypatch.setattr(pr, "apply_postgres_sqlite_world", reject)

    with pytest.raises(pr.ProcessRuntimeError) as raised:
        pr.apply_seed_file(
            pr.ManagedEngine.POSTGRES,
            world,
            port=14000,
            dbname="baseline",
            credentials=pr.EngineCredentials(username="harness", password="pw"),
            process_name="postgres",
            sync_run=lambda *args, **kwargs: pytest.fail("must not execute"),
            source_digest="sha256:" + "a" * 64,
        )

    assert raised.value.diagnostics[0].code == "world_import_runtime_error"
    assert raised.value.diagnostics[0].location is not None
    assert raised.value.diagnostics[0].location.process == "CatalogueInspectionFailure"
    assert "private database details" not in str(raised.value)
    assert "world_import_runtime_error at CatalogueInspectionFailure" in str(
        raised.value
    )


def test_apply_seed_file_redis_pipes_file_content_over_stdin(tmp_path: Path) -> None:
    seed_file = tmp_path / "cache" / "seed.txt"
    seed_file.parent.mkdir(parents=True)
    seed_file.write_text("SET greeting hi\n")
    calls: list[Any] = []
    pr.apply_seed_file(
        pr.ManagedEngine.REDIS,
        seed_file,
        port=15003,
        dbname="",
        credentials=None,
        process_name="cache",
        sync_run=_recording_sync_run(calls),
    )
    argv, kwargs = calls[0]
    assert argv == ["redis-cli", "-h", "localhost", "-p", "15003"]
    assert kwargs["input"] == "SET greeting hi\n"


def test_apply_seed_file_raises_seed_failed_on_nonzero_exit(tmp_path: Path) -> None:
    def failing_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="syntax error")

    creds = pr.EngineCredentials(username="harness", password="pw")
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.apply_seed_file(
            pr.ManagedEngine.POSTGRES,
            tmp_path / "db/broken.sql",
            port=14000,
            dbname="x",
            credentials=creds,
            process_name="postgres",
            sync_run=failing_run,
        )
    assert excinfo.value.code == "seed_failed"
    assert excinfo.value.stage == "seed"
    assert "syntax error" in str(excinfo.value)


def test_trigger_toggles_after_copy_rows_with_an_apostrophe_all_become_replica_switches(tmp_path: Path) -> None:
    """A lone apostrophe in a COPY ... FROM stdin row (O'Brien) is data, not the start of a string: every toggle line
    after its `\\.` is still rewritten, and a row that reads like a toggle line is kept as data."""
    file = tmp_path / "seed.sql"
    file.write_text(
        "ALTER TABLE public.riders DISABLE TRIGGER ALL;\n"
        "COPY public.riders (id, name) FROM stdin;\n"
        "1\tO'Brien\n"
        "\\.\n"
        "ALTER TABLE public.riders ENABLE TRIGGER ALL;\n"
        "ALTER TABLE public.trips DISABLE TRIGGER ALL;\n"
        "COPY public.trips (note) FROM stdin;\n"
        "ALTER TABLE public.trips ENABLE TRIGGER ALL;\n"
        "\\.\n"
        "ALTER TABLE public.trips ENABLE TRIGGER ALL;\n",
        encoding="utf-8",
    )

    rewritten, changed = pr._without_trigger_toggles(file)

    assert changed == 4
    assert rewritten.read_text(encoding="utf-8").splitlines() == [
        "SET session_replication_role = replica;  -- was: ALTER TABLE public.riders DISABLE TRIGGER ALL;",
        "COPY public.riders (id, name) FROM stdin;",
        "1\tO'Brien",
        "\\.",
        "SET session_replication_role = DEFAULT;  -- was: ALTER TABLE public.riders ENABLE TRIGGER ALL;",
        "SET session_replication_role = replica;  -- was: ALTER TABLE public.trips DISABLE TRIGGER ALL;",
        "COPY public.trips (note) FROM stdin;",
        "ALTER TABLE public.trips ENABLE TRIGGER ALL;",
        "\\.",
        "SET session_replication_role = DEFAULT;  -- was: ALTER TABLE public.trips ENABLE TRIGGER ALL;",
    ]


def test_ownership_lines_after_copy_rows_with_an_apostrophe_are_still_left_out(tmp_path: Path) -> None:
    file = tmp_path / "schema.sql"
    file.write_text(
        "COPY public.notes (body) FROM stdin;\n"
        "don't\n"
        "ALTER TABLE public.notes OWNER TO postgres;\n"
        "\\.\n"
        "ALTER TABLE public.notes OWNER TO postgres;\n",
        encoding="utf-8",
    )

    filtered, skipped = pr._without_ownership(file)

    assert skipped == 1
    assert filtered.read_text(encoding="utf-8").splitlines() == [
        "COPY public.notes (body) FROM stdin;",
        "don't",
        "ALTER TABLE public.notes OWNER TO postgres;",
        "\\.",
        "-- left out by the harness (ownership): ALTER TABLE public.notes OWNER TO postgres;",
    ]


def test_apply_seed_file_rabbitmq_import_failure_is_seed_failed(tmp_path: Path) -> None:
    """rabbitmq's own definitions-import failure is customer-authored seed CONTENT
    (§2f `seed_failed`, deterministic, NOT retried), never `store_statement_failed` (the
    harness's own statement seam, `infrastructure`, retryable) — the two domains carry opposite
    retry semantics, so a code swap here either retries a broken definitions file forever or
    gives up on what might have been a transient import blip."""
    creds = pr.EngineCredentials(username="harness", password="pw")

    def failing_import(*, host: str, port: int, credentials: Any, file: Path) -> None:
        raise RuntimeError("malformed definitions")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.apply_seed_file(
            pr.ManagedEngine.RABBITMQ,
            tmp_path / "mq" / "defs.json",
            port=14002,
            dbname="",
            credentials=creds,
            process_name="mq",
            sync_run=_fake_sync_run,
            rabbitmq_import=failing_import,
        )
    assert excinfo.value.code == "seed_failed"


# --- §2c sentinel checking ------------------------------------------------------------------------


def test_check_sentinel_postgres_pass_and_fail() -> None:
    store = _manifest().seed.stores[0]  # {query: "SELECT 1", expected: "1"}
    creds = pr.EngineCredentials(username="harness", password="pw")
    passing = pr.check_sentinel(
        store,
        engine=pr.ManagedEngine.POSTGRES,
        host="localhost",
        port=14000,
        dbname="w0",
        credentials=creds,
        sql_runner=lambda **kwargs: _pg_spy_row(1),
        redis_runner=lambda **kwargs: None,
        rabbitmq_inspector=lambda **kwargs: 0,
    )
    assert passing is True
    failing = pr.check_sentinel(
        store,
        engine=pr.ManagedEngine.POSTGRES,
        host="localhost",
        port=14000,
        dbname="w0",
        credentials=creds,
        sql_runner=lambda **kwargs: _pg_spy_row(0),
        redis_runner=lambda **kwargs: None,
        rabbitmq_inspector=lambda **kwargs: 0,
    )
    assert failing is False


def test_check_sentinel_passes_read_only_true_to_the_sql_runner() -> None:
    """N8, p6-review-r2 (MAJOR): the sentinel is customer-authored content from an untrusted repo,
    executed as `harness` — the role `initdb -U harness` makes the postgres SUPERUSER — over a
    plain autocommit session. `check_sentinel` must mark this call `read_only=True` so `default_
    sql_runner` puts the session into a read-only transaction before running it."""
    store = _manifest().seed.stores[0]
    creds = pr.EngineCredentials(username="harness", password="pw")
    seen: dict[str, Any] = {}

    def recording_sql_runner(**kwargs: Any) -> list[tuple[Any, ...]]:
        seen.update(kwargs)
        return _pg_spy_row(1)

    pr.check_sentinel(
        store,
        engine=pr.ManagedEngine.POSTGRES,
        host="localhost",
        port=14000,
        dbname="w0",
        credentials=creds,
        sql_runner=recording_sql_runner,
        redis_runner=lambda **kwargs: None,
        rabbitmq_inspector=lambda **kwargs: 0,
    )
    assert seen["read_only"] is True


def test_a_sentinel_query_attempting_a_write_fails(tmp_path: Path) -> None:
    """N8, p6-review-r2 (MAJOR, task-required verification): the door B2 closed for `psql -f`
    (dropping privilege for customer-authored SQL) was still open for `sentinel.query` — arbitrary
    multi-statement SQL executed as the postgres superuser on a read-write session. `SqlSpy`
    (`read_only=True`) rejects a non-`SELECT` statement exactly as a real `SET default_
    transaction_read_only = on` session would; a sentinel that tries to write must surface as a
    typed `store_statement_failed`, not silently succeed.
    """
    manifest = _manifest(
        lambda body: {
            **body,
            "seed": {
                "stores": [
                    {
                        **body["seed"]["stores"][0],
                        "sentinel": {
                            "query": "SELECT 1; DROP TABLE riders",
                            "expected": "1",
                        },
                    }
                ]
            },
        }
    )
    store = manifest.seed.stores[0]
    creds = pr.EngineCredentials(username="harness", password="pw")
    sql_spy = SqlSpy()
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.check_sentinel(
            store,
            engine=pr.ManagedEngine.POSTGRES,
            host="localhost",
            port=14000,
            dbname="w0",
            credentials=creds,
            sql_runner=sql_spy,
            redis_runner=lambda **kwargs: None,
            rabbitmq_inspector=lambda **kwargs: 0,
        )
    assert excinfo.value.code == "store_statement_failed"


def test_call_redis_driver_exception_is_store_statement_failed() -> None:
    """`_call_redis` wraps a provisioner-ISSUED command (sentinel/canary probes —
    never customer seed content, which goes through `apply_seed_file` instead) — a driver
    exception there is the harness's own statement seam, §2f `store_statement_failed`
    (`infrastructure`, retryable), never `seed_failed` (`environment`, NOT retried). Swapped, a
    transient redis blip during a sentinel check would never retry."""

    def failing_redis_runner(*, host: str, port: int, command: Any) -> Any:
        raise RuntimeError("connection reset")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr._call_redis(
            failing_redis_runner,
            stage="conformance",
            process_name="cache",
            host="localhost",
            port=15003,
            command=["GET", "x"],
        )
    assert excinfo.value.code == "store_statement_failed"


def test_call_rabbitmq_driver_exception_is_store_statement_failed() -> None:
    """`_call_rabbitmq` wraps a provisioner-ISSUED queue inspection (sentinel/canary probes —
    never customer seed content) — a driver exception there is the harness's own statement seam,
    §2f `store_statement_failed` (`infrastructure`, retryable), never `seed_failed`
    (`environment`, NOT retried). Swapped, a transient rabbitmq blip during a sentinel check would
    never retry."""

    def failing_inspector(*, host: str, port: int, credentials: Any, queue: str) -> int:
        raise RuntimeError("connection reset")

    creds = pr.EngineCredentials(username="harness", password="pw")
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr._call_rabbitmq(
            failing_inspector,
            stage="conformance",
            process_name="mq",
            host="localhost",
            port=14002,
            credentials=creds,
            queue="canary",
        )
    assert excinfo.value.code == "store_statement_failed"


def test_call_rabbitmq_action_driver_exception_is_store_statement_failed() -> None:
    """`_call_rabbitmq_action` wraps the write-side canary declare/publish call — same B5 typing
    as `_call_rabbitmq`, against a store that has already passed readiness. A driver exception
    there is also §2f `store_statement_failed`, never `seed_failed`."""

    def failing_action(**kwargs: Any) -> None:
        raise RuntimeError("connection reset")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr._call_rabbitmq_action(
            failing_action,
            stage="conformance",
            process_name="mq",
            action="declare",
        )
    assert excinfo.value.code == "store_statement_failed"


def test_measure_postgres_row_counts_passes_read_only_true(tmp_path: Path) -> None:
    """N8, p6-review-r2: the baseline row-count reads (`pg_tables`, `COUNT(*)`) are the other
    read call site named in the fix — pinned directly rather than only indirectly through a
    freeze-baseline integration test."""
    seen: list[bool] = []

    def recording_sql_runner(**kwargs: Any) -> list[tuple[Any, ...]]:
        seen.append(kwargs["read_only"])
        if kwargs["statement"].startswith("SELECT tablename"):
            return [("riders",)]
        return [(3,)]

    creds = pr.EngineCredentials(username="harness", password="pw")
    counts = pr._measure_postgres_row_counts(
        host="localhost",
        port=14000,
        credentials=creds,
        dbname="w0",
        sql_runner=recording_sql_runner,
        process_name="postgres",
    )
    assert counts == {"riders": 3}
    assert seen == [True, True]  # both the table listing AND the COUNT(*) itself.


def test_check_sentinel_redis_pass_and_fail() -> None:
    store = pr.StoreEntry.model_validate(
        {
            "capability": "cache",
            "migrations": [],
            "seed_files": [],
            "baseline": {"strategy": "empty", "inputs_digest": "sha256:" + "b" * 64},
            "sentinel": {"key": "greeting", "expected": "hi"},
        }
    )
    passing = pr.check_sentinel(
        store,
        engine=pr.ManagedEngine.REDIS,
        host="localhost",
        port=15003,
        dbname=None,
        credentials=None,
        sql_runner=lambda **kwargs: [],
        redis_runner=lambda **kwargs: b"hi",
        rabbitmq_inspector=lambda **kwargs: 0,
    )
    assert passing is True
    failing = pr.check_sentinel(
        store,
        engine=pr.ManagedEngine.REDIS,
        host="localhost",
        port=15003,
        dbname=None,
        credentials=None,
        sql_runner=lambda **kwargs: [],
        redis_runner=lambda **kwargs: None,
        rabbitmq_inspector=lambda **kwargs: 0,
    )
    assert failing is False


def test_check_sentinel_rabbitmq_pass_and_fail() -> None:
    store = pr.StoreEntry.model_validate(
        {
            "capability": "queue",
            "migrations": [],
            "seed_files": [],
            "baseline": {
                "strategy": "datadir_copy",
                "inputs_digest": "sha256:" + "c" * 64,
            },
            "sentinel": {"queue": "jobs", "expected_depth": 5},
        }
    )
    creds = pr.EngineCredentials(username="harness", password="pw")
    passing = pr.check_sentinel(
        store,
        engine=pr.ManagedEngine.RABBITMQ,
        host="localhost",
        port=15003,
        dbname=None,
        credentials=creds,
        sql_runner=lambda **kwargs: [],
        redis_runner=lambda **kwargs: None,
        rabbitmq_inspector=lambda **kwargs: 5,
    )
    assert passing is True
    failing = pr.check_sentinel(
        store,
        engine=pr.ManagedEngine.RABBITMQ,
        host="localhost",
        port=15003,
        dbname=None,
        credentials=creds,
        sql_runner=lambda **kwargs: [],
        redis_runner=lambda **kwargs: None,
        rabbitmq_inspector=lambda **kwargs: 0,
    )
    assert failing is False


# --- §5.3 baseline freeze -------------------------------------------------------------------------


def test_freeze_baseline_requires_bundle_dir() -> None:
    manifest = _manifest()
    ctx = pr.SpawnContext(
        work_directory=Path("/x"),
        port_plan=pr.plan_ports(manifest, instances=1),
        credentials={},
        secret_values={},
        secret_purposes={},
        bundle_dir=None,
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)
    assert excinfo.value.code == "internal_invariant_violated"


def test_freeze_baseline_waits_for_readiness_before_the_first_statement(
    tmp_path: Path,
) -> None:
    """t1, p6-review-r1: B4's fix is structurally UNOBSERVABLE with a prober that always answers
    `True` on the first call (`_spawn_context`'s own fast-pass default) — this pins that the wait
    is REAL. A prober that fails twice before succeeding must be polled through all of them; the
    manifest declares a `database` readiness entry with a tiny interval so the real `time.sleep`
    between polls stays in the low milliseconds rather than the 30s/0.25s fallback default.
    """
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [
                *body["readiness"],
                {
                    "capability": "database",
                    "timeout_seconds": 5,
                    "interval_seconds": 0.01,
                },
            ],
        }
    )
    probe_calls: list[dict[str, Any]] = []
    remaining_failures = [2]

    def flaky_prober(**kwargs: Any) -> bool:
        probe_calls.append(kwargs)
        if remaining_failures[0] > 0:
            remaining_failures[0] -= 1
            return False
        return True

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        prober=flaky_prober,
        work_directory=tmp_path,
    )
    pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)
    # 2 failures + the passing call — proves `_wait_for_store_ready` actually looped rather than
    # accepting the first `False` as good enough, or skipping the probe entirely.
    assert len(probe_calls) >= 3
    assert remaining_failures[0] == 0
    assert all(
        call["protocol"] is pr.CapabilityProtocol.POSTGRES for call in probe_calls
    )


def test_freeze_baseline_readiness_timeout_is_a_typed_depends_on_timeout(
    tmp_path: Path,
) -> None:
    """B4, p6-review-r1: a store that never becomes ready must fail typed (`depends_on_timeout`,
    §2f — `infrastructure`, retryable), not hang forever or let the next statement run anyway."""
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [
                *body["readiness"],
                {
                    "capability": "database",
                    "timeout_seconds": 0.05,
                    "interval_seconds": 0.01,
                },
            ],
        }
    )
    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        prober=lambda **kwargs: False,
        work_directory=tmp_path,
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)
    assert excinfo.value.code == "depends_on_timeout"
    # The store is not the agent: the failure names the dependency's cause, not the agent's.
    assert excinfo.value.cause is FailureCause.DEPENDENCY_NOT_READY_IN_TIME


def test_freeze_baseline_template_database_seeds_seals_and_measures_row_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The store's SQL files run through the driver against a real server; this spy records statements only.
    monkeypatch.setattr(pr, "_run_sql_as_login", lambda path, **kwargs: None)
    manifest = _manifest(
        lambda body: {
            **body,
            "seed": {
                "stores": [
                    {
                        **body["seed"]["stores"][0],
                        "migrations": ["db/schema.sql"],
                        "seed_files": ["db/seed.sql"],
                    }
                ]
            },
        }
    )
    # `seeded_tables` tells the spy what `CREATE DATABASE "alk_baseline_postgres"` should start
    # with — simulating "the seed already landed," since the fake `sync_run` for `psql -f ...`
    # below is a structural no-op (same rule as every other engine-binary call in this file).
    sql_spy = SqlSpy(seeded_tables={"alk_baseline_postgres": {"riders"}})
    sql_spy.row_data[("alk_baseline_postgres", "riders")] = 3

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        sql_runner=sql_spy,
        sync_run=_fake_sync_run,
        work_directory=tmp_path,
    )
    result = pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)

    assert (
        "postgres" in result.job_shared_handles
    )  # stays running — job-shared for the job.
    record = result.build_output.stores[0]
    assert record.strategy is pr.BaselineStrategy.TEMPLATE_DATABASE
    assert record.baseline_reference == "alk_baseline_postgres"
    assert record.row_counts == {"riders": 3}

    statements = [statement for _, statement in sql_spy.calls]
    assert any(
        s.startswith("CREATE DATABASE") and "TEMPLATE" not in s for s in statements
    )
    # migrations/seed_files apply via `sync_run`, not `sql_runner` — nothing to find in `statements`
    # for them; asserting the CREATE precedes the ALTER is what is left to check here.
    create_index = next(
        i for i, s in enumerate(statements) if s.startswith("CREATE DATABASE")
    )
    alter_index = next(i for i, s in enumerate(statements) if "IS_TEMPLATE" in s)
    assert create_index < alter_index
    assert statements[alter_index] == (
        'ALTER DATABASE "alk_baseline_postgres" WITH IS_TEMPLATE true ALLOW_CONNECTIONS false'
    )


def test_freeze_baseline_seed_commands_run_under_the_stores_declared_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """t4 / B2, p6-review-r1: migration/seed files are customer-authored content applied through
    `psql -f`, which honors backslash meta-commands (`\\!`, `\\copy ... program`) — must run under
    the store's declared `svc-data` identity, never the provisioner's own uid, the same privilege
    drop every other untrusted-content execution path in this module already gets
    (`build_commands`, the managed-engine daemon itself)."""
    manifest = _manifest(
        lambda body: {
            **body,
            "seed": {
                "stores": [
                    {
                        **body["seed"]["stores"][0],
                        "migrations": ["db/schema.sql"],
                        "seed_files": [],
                    }
                ]
            },
        }
    )
    (tmp_path / "db").mkdir()
    (tmp_path / "db" / "schema.sql").write_text("-- schema\n")
    seed_calls: list[Any] = []

    def recording_sync_run(
        argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess:
        seed_calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        sync_run=recording_sync_run,
        work_directory=tmp_path,
    )
    from dataclasses import replace as dc_replace

    ctx = dc_replace(
        ctx,
        user_resolver=_fake_user_resolver({"svc-data": (4444, 5555)}),
        chown=lambda *_, **__: (
            None
        ),  # a fake uid needs no real os.chown to prove the point.
    )

    ran: list[tuple[str, str]] = []
    monkeypatch.setattr(
        pr, "_run_sql_as_login", lambda path, **kwargs: ran.append((kwargs["relative_path"], kwargs["login"].username))
    )

    pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)

    # The bundle's SQL is run by the driver in this process as the restricted login: no psql and no child process
    # under any OS user, so nothing in it is a client command (`\!`, `\copy ... program`).
    assert not [argv for argv, _ in seed_calls if argv and argv[0] == "psql"]
    assert ran == [("db/schema.sql", pr.MIGRATOR_ROLE)]


def test_freeze_baseline_datadir_copy_terminates_the_bootstrap_and_snapshots_the_datadir(
    tmp_path: Path,
) -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "seed": {
                "stores": [
                    {
                        **body["seed"]["stores"][0],
                        "baseline": {
                            "strategy": "datadir_copy",
                            "inputs_digest": "sha256:" + "a" * 64,
                        },
                    }
                ]
            },
        }
    )
    handles: list[FakeHandle] = []

    def runner(
        argv: list[str], *, cwd: Path, env: dict, log_path: Path, user=None, group=None
    ):
        handle = FakeHandle()
        handles.append(handle)
        return handle

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        runner=runner,
        work_directory=tmp_path,
    )
    result = pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)

    assert result.job_shared_handles == {}  # datadir_copy is never job-shared.
    assert len(handles) == 1
    assert (
        handles[0].terminated is True
    )  # the bootstrap instance is stopped after the copy.
    record = result.build_output.stores[0]
    assert record.strategy is pr.BaselineStrategy.DATADIR_COPY
    assert Path(record.baseline_reference) == tmp_path / "managed" / "postgres.baseline"


def test_freeze_baseline_datadir_copy_redis_issues_save_before_terminating(
    tmp_path: Path,
) -> None:
    """Q1, p6-review-r3 (MAJOR): `redis_daemon_argv` disables save points (`--save ""`) — a bare
    SIGTERM shutdown persists nothing, so `_freeze_one_store`'s `DATADIR_COPY` branch must issue
    an explicit synchronous `SAVE` immediately before terminating, or the copied data dir every
    world clones/resets from is an empty baseline."""
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": "CACHE_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "cache",
                        "migrations": [],
                        "seed_files": [],
                        "baseline": {
                            "strategy": "datadir_copy",
                            "inputs_digest": "sha256:" + "b" * 64,
                        },
                        "sentinel": {"key": "greeting", "expected": "hi"},
                    },
                ]
            },
        }
    )
    events: list[str] = []

    class RecordingHandle(FakeHandle):
        def terminate(self) -> None:
            events.append("TERMINATE")
            super().terminate()

    def runner(
        argv: list[str], *, cwd: Path, env: dict, log_path: Path, user=None, group=None
    ):
        return RecordingHandle()

    def redis_runner(*, host: str, port: int, command: Any) -> Any:
        events.append(command[0])
        return "hi" if command[0] == "GET" else None

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        runner=runner,
        redis_runner=redis_runner,
        work_directory=tmp_path,
    )
    pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)

    # only "cache" (redis, datadir_copy) is ever terminated at freeze time — postgres stays
    # running (template_database, job-shared), so this is unambiguously the redis command order.
    assert events[-2:] == ["SAVE", "TERMINATE"]


def test_freeze_baseline_empty_strategy_is_a_no_op_capture(tmp_path: Path) -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": "CACHE_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "cache",
                        "migrations": [],
                        "seed_files": ["cache/seed.txt"],
                        "baseline": {
                            "strategy": "empty",
                            "inputs_digest": "sha256:" + "b" * 64,
                        },
                        "sentinel": {"key": "greeting", "expected": "hi"},
                    },
                ]
            },
        }
    )
    spawned_names: list[str] = []

    def runner(
        argv: list[str], *, cwd: Path, env: dict, log_path: Path, user=None, group=None
    ):
        return FakeHandle()

    def sync_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        spawned_names.append(argv[0])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        runner=runner,
        sync_run=sync_run,
        work_directory=tmp_path,
    )
    result = pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)
    cache_record = next(
        r for r in result.build_output.stores if r.process_name == "cache"
    )
    assert cache_record.strategy is pr.BaselineStrategy.EMPTY
    assert cache_record.baseline_reference == ""
    assert cache_record.row_counts == {}
    assert (
        "redis-cli" not in spawned_names
    )  # nothing seeded at freeze time for `empty`.
    assert "cache" not in result.job_shared_handles


def test_write_build_output_shape(tmp_path: Path) -> None:
    build_output = pr.BuildOutput(
        bundle_digest="sha256:" + "0" * 64,
        stores=[
            pr.StoreBaselineRecord(
                capability="database",
                process_name="postgres",
                engine=pr.ManagedEngine.POSTGRES,
                strategy=pr.BaselineStrategy.TEMPLATE_DATABASE,
                inputs_digest="sha256:" + "a" * 64,
                baseline_reference="alk_baseline_postgres",
                row_counts={"riders": 3},
            )
        ],
        conformance=True,
        conformance_reason=None,
    )
    target = pr.write_build_output(tmp_path, build_output)
    assert target == tmp_path / "artifacts" / "build.json"
    payload = json.loads(target.read_text())
    assert payload["bundle_digest"] == build_output.bundle_digest
    assert payload["conformance"] is True
    assert payload["stores"] == [
        {
            "capability": "database",
            "process_name": "postgres",
            "engine": "postgres",
            "strategy": "template_database",
            "inputs_digest": "sha256:" + "a" * 64,
            "baseline_reference": "alk_baseline_postgres",
            "row_counts": {"riders": 3},
            "seed_digest": {},
        }
    ]


# --- §4.2 world clone + reset ----------------------------------------------------------------------


def _frozen_template_database(
    manifest: EnvironmentBundleV2,
    tmp_path: Path,
) -> tuple[pr.FreezeResult, pr.SpawnContext, SqlSpy]:
    sql_spy = SqlSpy()
    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, sql_runner=sql_spy, work_directory=tmp_path
    )
    result = pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)
    sql_spy.calls.clear()
    return result, ctx, sql_spy


def test_world_clone_template_database_issues_terminate_drop_create_template(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    freeze_result, ctx, sql_spy = _frozen_template_database(manifest, tmp_path)

    result = pr._clone_or_reset_world(
        manifest,
        0,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles={},
    )
    assert set(result.handles) == {"postgres", "tools-api", "agent"}
    assert (
        result.handles["postgres"] is freeze_result.job_shared_handles["postgres"]
    )  # reused.

    statements = [statement for _, statement in sql_spy.calls]
    assert statements == [
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = 'w0' AND pid <> pg_backend_pid()",
        'DROP DATABASE IF EXISTS "w0"',
        pr._NORMALISE_MEMBERSHIPS,
        'CREATE DATABASE "w0" TEMPLATE "alk_baseline_postgres"',
    ]


def test_world_clone_datadir_copy_copies_the_baseline_then_renames_to_wn(
    tmp_path: Path,
) -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "seed": {
                "stores": [
                    {
                        **body["seed"]["stores"][0],
                        "baseline": {
                            "strategy": "datadir_copy",
                            "inputs_digest": "sha256:" + "a" * 64,
                        },
                    }
                ]
            },
        }
    )
    sql_spy = SqlSpy()
    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, sql_runner=sql_spy, work_directory=tmp_path
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    baseline_dir = Path(freeze_result.build_output.stores[0].baseline_reference)
    assert baseline_dir.is_dir()
    sql_spy.calls.clear()

    copy_calls: list[tuple[Path, Path]] = []
    real_copy = pr._copytree_preserving_symlinks

    def recording_copy(src: Path, dst: Path) -> None:
        copy_calls.append((src, dst))
        real_copy(src, dst)

    ctx2 = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        sql_runner=sql_spy,
        work_directory=tmp_path,
    )
    from dataclasses import replace as dc_replace

    ctx2 = dc_replace(ctx2, copy=recording_copy)

    result = pr._clone_or_reset_world(
        manifest,
        0,
        context=ctx2,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles={},
    )
    assert copy_calls == [(baseline_dir, tmp_path / "worlds" / "w0" / "postgres")]
    statements = [statement for _, statement in sql_spy.calls]
    assert statements == ['ALTER DATABASE "alk_baseline_postgres" RENAME TO "w0"']
    assert "postgres" in result.handles


def test_world_clone_empty_strategy_reseeds_on_every_clone(tmp_path: Path) -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": "CACHE_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "cache",
                        "migrations": [],
                        "seed_files": ["cache/seed.txt"],
                        "baseline": {
                            "strategy": "empty",
                            "inputs_digest": "sha256:" + "b" * 64,
                        },
                        "sentinel": {"key": "greeting", "expected": "hi"},
                    },
                ]
            },
        }
    )
    (tmp_path / "cache").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cache" / "seed.txt").write_text("SET greeting hi\n")
    seed_calls: list[Any] = []

    def sync_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        seed_calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        sync_run=sync_run,
        work_directory=tmp_path,
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    assert not any(
        "redis-cli" in argv for argv in seed_calls
    )  # nothing at freeze time.

    pr._clone_or_reset_world(
        manifest,
        0,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles={},
    )
    assert any(
        "redis-cli" in argv for argv in seed_calls
    )  # (re)established at clone time.


def test_world_clone_empty_strategy_reseed_runs_under_the_stores_declared_user(
    tmp_path: Path,
) -> None:
    """t4 / B2, p6-review-r1: the `empty`-strategy reseed path (`_seal_world_store`'s fallback
    branch) is a SEPARATE call site from `freeze_baseline`'s own seed application — both must
    drop privilege, not just the one exercised by the freeze-time test above."""
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": "CACHE_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "cache",
                        "migrations": [],
                        "seed_files": ["cache/seed.txt"],
                        "baseline": {
                            "strategy": "empty",
                            "inputs_digest": "sha256:" + "b" * 64,
                        },
                        "sentinel": {"key": "greeting", "expected": "hi"},
                    },
                ]
            },
        }
    )
    (tmp_path / "cache").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cache" / "seed.txt").write_text("SET greeting hi\n")
    seed_calls: list[Any] = []

    def sync_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        seed_calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        sync_run=sync_run,
        work_directory=tmp_path,
    )
    from dataclasses import replace as dc_replace

    ctx = dc_replace(
        ctx,
        user_resolver=_fake_user_resolver({"svc-data": (6666, 7777)}),
        chown=lambda *_, **__: (
            None
        ),  # a fake uid needs no real os.chown to prove the point.
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )

    pr._clone_or_reset_world(
        manifest,
        0,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles={},
    )
    redis_calls = [(argv, kwargs) for argv, kwargs in seed_calls if "redis-cli" in argv]
    assert redis_calls
    _, kwargs = redis_calls[-1]
    assert kwargs.get("user") == 6666
    assert kwargs.get("group") == 7777


def test_world_clone_empty_strategy_requires_bundle_dir_to_reseed(
    tmp_path: Path,
) -> None:
    """Mirrors `freeze_baseline`'s own `bundle_dir` guard: an empty-strategy store re-seeded on
    every clone must fail typed if the context somehow carries no bundle directory, never silently
    resolve `seed_files` against the wrong (cwd) directory."""
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": "CACHE_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "cache",
                        "migrations": [],
                        "seed_files": ["cache/seed.txt"],
                        "baseline": {
                            "strategy": "empty",
                            "inputs_digest": "sha256:" + "b" * 64,
                        },
                        "sentinel": {"key": "greeting", "expected": "hi"},
                    },
                ]
            },
        }
    )
    (tmp_path / "cache").mkdir(parents=True, exist_ok=True)
    (tmp_path / "cache" / "seed.txt").write_text("SET greeting hi\n")
    ctx = _spawn_context(manifest, bundle_dir=tmp_path, work_directory=tmp_path)
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )

    from dataclasses import replace as dc_replace

    ctx_no_bundle_dir = dc_replace(ctx, bundle_dir=None)
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr._clone_or_reset_world(
            manifest,
            0,
            context=ctx_no_bundle_dir,
            baseline=freeze_result.build_output,
            job_shared_handles=freeze_result.job_shared_handles,
            existing_handles={},
        )
    assert excinfo.value.code == "internal_invariant_violated"


def test_reset_world_terminates_only_per_world_handles(tmp_path: Path) -> None:
    manifest = _manifest()
    freeze_result, ctx, sql_spy = _frozen_template_database(manifest, tmp_path)
    world0 = pr._clone_or_reset_world(
        manifest,
        0,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles={},
    )
    old_tools_api = world0.handles["tools-api"]
    old_agent = world0.handles["agent"]
    shared_postgres = world0.handles["postgres"]

    handles, healthy = pr.reset_world(
        manifest,
        0,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles=world0.handles,
    )
    assert old_tools_api.handle.terminated is True
    assert old_agent.handle.terminated is True
    assert (
        shared_postgres.handle.terminated is False
    )  # job-shared — stays up across a reset.
    assert (
        healthy is True
    )  # SqlSpy answers `SELECT 1` -> 1 by default (no `answers` override).


def test_reset_stops_storeless_redis_before_replacing_it(tmp_path: Path) -> None:
    manifest = _manifest_with_storeless_redis()
    redis_handles: list[FakeHandle] = []

    def runner(argv, **kwargs):
        handle = FakeHandle()
        if argv[0] == "redis-server":
            assert not any(previous.is_running() for previous in redis_handles)
            redis_handles.append(handle)
        return handle

    ctx = _spawn_context(manifest, bundle_dir=tmp_path, work_directory=tmp_path, runner=runner)
    frozen = pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)
    world = pr._clone_or_reset_world(
        manifest, 0, context=ctx, baseline=frozen.build_output,
        job_shared_handles=frozen.job_shared_handles, existing_handles={},
    )
    handles, healthy = pr.reset_world(
        manifest, 0, context=ctx, baseline=frozen.build_output,
        job_shared_handles=frozen.job_shared_handles, existing_handles=world.handles,
        keep_processes=True,
    )
    assert healthy
    assert redis_handles == [world.handles["cache"].handle, handles["cache"].handle]
    assert handles["postgres"] is world.handles["postgres"]


def test_reset_world_sentinel_failure_reports_unhealthy_without_raising(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    sql_spy = (
        SqlSpy()
    )  # passes at freeze time (default "SELECT 1" -> 1) — m3's own freeze-time
    # sentinel check must NOT be what fails this test; only `reset_world`'s is under test here.
    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, sql_runner=sql_spy, work_directory=tmp_path
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    world0 = pr._clone_or_reset_world(
        manifest,
        0,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles={},
    )
    # Corrupted AFTER the (passing) freeze-time check, simulating something breaking the world's
    # own state before its reset — never matches the sentinel's "1" from here on.
    sql_spy.answers["SELECT 1"] = [(0,)]
    handles, healthy = pr.reset_world(
        manifest,
        0,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles=world0.handles,
    )
    assert healthy is False  # §4.2: a sentinel failure is reported, never raised.


# --- §4 conformance gate -------------------------------------------------------------------------


def test_first_canary_store_prefers_postgres_over_redis_and_rabbitmq() -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": "CACHE_URL",
                },
            },
            "seed": {
                "stores": [
                    {
                        "capability": "cache",
                        "migrations": [],
                        "seed_files": [],
                        "baseline": {
                            "strategy": "empty",
                            "inputs_digest": "sha256:" + "b" * 64,
                        },
                        "sentinel": {"key": "k", "expected": "v"},
                    },
                    body["seed"]["stores"][0],
                ]
            },
        }
    )
    store = pr._first_canary_store(manifest)
    assert store is not None
    assert (
        store.capability == "database"
    )  # postgres, even though redis is listed first.


def test_first_canary_store_is_none_with_no_seed_block() -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "runtime": {**body["runtime"], "kind": "external"},
            "processes": [],
            "seed": None,
        }
    )
    assert pr._first_canary_store(manifest) is None


def _manifest_with_rabbitmq_store() -> EnvironmentBundleV2:
    return _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "queue",
                    "kind": "managed",
                    "engine": "rabbitmq",
                    "version": "3.13",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "queue": {
                    "protocol": "amqp",
                    "service": "queue",
                    "configuration_name": "QUEUE_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "queue",
                        "migrations": [],
                        "seed_files": [],
                        "baseline": {
                            "strategy": "datadir_copy",
                            "inputs_digest": "sha256:" + "d" * 64,
                        },
                        "sentinel": {"queue": "jobs", "expected_depth": 0},
                    },
                ]
            },
        }
    )


def test_run_canary_probe_rabbitmq_declares_publishes_and_inspects_without_deleting(
    tmp_path: Path,
) -> None:
    """m8, p6-review-r1: previously only ever INSPECTED a queue nobody had declared — a vacuous
    pass regardless of real isolation. Pins the real sequence: declare+publish in world 0, inspect
    world 1 — real HTTP calls faked, never skipped.

    N15, p6-review-r2 (MINOR): no delete anymore. The delete used to run HERE, before `run_
    conformance_gate`'s own `reset_world` calls for both worlds — by the time `_verify_canary_
    absent` later re-checked world 0, the queue was already gone from THIS unrelated step,
    proving nothing about whether the reset itself actually worked. Cleanup is now the reset's
    job (world 0's rabbitmq is always `datadir_copy`, wiped and restarted from the pristine
    baseline snapshot on every reset), the same mechanism postgres/redis's own canary already
    relied on."""
    manifest = _manifest_with_rabbitmq_store()
    store = manifest.seed.stores[1]  # the rabbitmq store.
    declare_calls: list[dict[str, Any]] = []
    delete_calls: list[dict[str, Any]] = []
    inspected_ports: list[int] = []

    def rabbitmq_declare(**kwargs: Any) -> None:
        declare_calls.append(kwargs)

    def rabbitmq_delete(**kwargs: Any) -> None:
        delete_calls.append(kwargs)

    def rabbitmq_inspector(**kwargs: Any) -> int:
        inspected_ports.append(kwargs["port"])
        return 0  # world 1 never saw the canary — real isolation.

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        work_directory=tmp_path,
        rabbitmq_declare=rabbitmq_declare,
        rabbitmq_delete=rabbitmq_delete,
        rabbitmq_inspector=rabbitmq_inspector,
    )
    result = pr._run_canary_probe(
        manifest, store, pr.ManagedEngine.RABBITMQ, context=ctx
    )
    assert result is True
    assert len(declare_calls) == 1
    assert declare_calls[0]["queue"] == "_alk_conformance"
    assert (
        delete_calls == []
    )  # N15: cleanup deferred to the subsequent reset, not done here.
    port0 = ctx.port_plan.port_for("queue", 0)
    port1 = ctx.port_plan.port_for("queue", 1)
    assert declare_calls[0]["port"] == port0  # declared in world 0.
    assert inspected_ports == [port1]  # inspected in world 1.


def test_run_canary_probe_rabbitmq_fails_when_the_queue_leaks_to_world_1(
    tmp_path: Path,
) -> None:
    """m8: a leaked canary (world 1's inspector reports a message that should not be there) must
    fail the probe, proving the check is not vacuous in the other direction either."""
    manifest = _manifest_with_rabbitmq_store()
    store = manifest.seed.stores[1]
    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        work_directory=tmp_path,
        rabbitmq_declare=lambda **kwargs: None,
        rabbitmq_delete=lambda **kwargs: None,
        rabbitmq_inspector=lambda **kwargs: 1,  # world 1 sees a message: a real leak.
    )
    result = pr._run_canary_probe(
        manifest, store, pr.ManagedEngine.RABBITMQ, context=ctx
    )
    assert result is False


def test_default_rabbitmq_queue_inspector_treats_404_as_zero_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m8, p6-review-r1: a 404 for a nonexistent queue IS "empty" for the canary/sentinel's own
    purposes — the management API's way of saying so, not an error the gate's 'never raises'
    promise should have had to survive only by luck (unreachable via postgres-first preference)."""
    import urllib.error

    def fake_urlopen(request: Any, timeout: float | None = None) -> Any:
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", None, None)

    monkeypatch.setattr(pr.urllib.request, "urlopen", fake_urlopen)
    creds = pr.EngineCredentials(username="harness", password="pw")
    depth = pr.default_rabbitmq_queue_inspector(
        host="localhost",
        port=15003,
        credentials=creds,
        queue="_alk_conformance",
    )
    assert depth == 0


def test_conformance_gate_passes_when_worlds_are_really_isolated(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    sql_spy = (
        SqlSpy()
    )  # `canary_leaks=False` — the default; a real isolation bug would leak.
    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, sql_runner=sql_spy, work_directory=tmp_path
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    world_handles = {
        index: pr._clone_or_reset_world(
            manifest,
            index,
            context=ctx,
            baseline=freeze_result.build_output,
            job_shared_handles=freeze_result.job_shared_handles,
            existing_handles={},
        ).handles
        for index in (0, 1)
    }
    passed, reason = pr.run_conformance_gate(
        manifest,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        world_handles=world_handles,
    )
    assert (passed, reason) == (True, None)


def test_conformance_gate_fails_and_never_raises_when_isolation_is_broken(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    sql_spy = SqlSpy(canary_leaks=True)  # simulates a real cross-world isolation bug.
    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, sql_runner=sql_spy, work_directory=tmp_path
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    world_handles = {
        index: pr._clone_or_reset_world(
            manifest,
            index,
            context=ctx,
            baseline=freeze_result.build_output,
            job_shared_handles=freeze_result.job_shared_handles,
            existing_handles={},
        ).handles
        for index in (0, 1)
    }
    passed, reason = pr.run_conformance_gate(
        manifest,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        world_handles=world_handles,
    )
    assert (passed, reason) == (False, "conformance_gate_failed")


def test_conformance_gate_is_vacuously_true_with_no_canary_store(
    tmp_path: Path,
) -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "runtime": {**body["runtime"], "kind": "external"},
            "processes": [],
            "seed": None,
        }
    )
    ctx = _spawn_context(manifest, bundle_dir=tmp_path, work_directory=tmp_path)
    build_output = pr.BuildOutput(bundle_digest=manifest.digest, stores=[])
    passed, reason = pr.run_conformance_gate(
        manifest,
        context=ctx,
        baseline=build_output,
        job_shared_handles={},
        world_handles={},
    )
    assert (passed, reason) == (True, None)


class _StickyCanarySqlSpy(SqlSpy):
    """Simulates a RESET that runs (DROP/CREATE TEMPLATE are still recorded
    normally, so the isolation probe's own w0-vs-w1 read is unaffected) but fails to actually
    clear the conformance canary from the world it was planted in — `_alk_conformance` stays
    `to_regclass`-visible in that one database no matter how many times it gets dropped and
    recreated. Proves `_verify_canary_absent` is load-bearing, not redundant with the per-world
    declared-sentinel check (`SELECT 1`), which never queries the canary table at all."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._sticky_dbname: str | None = None

    def __call__(self, **kwargs: Any) -> list[tuple[Any, ...]]:
        statement = kwargs["statement"].strip()
        if statement.startswith("CREATE TABLE") and "_alk_conformance" in statement:
            self._sticky_dbname = kwargs["dbname"]
        rows = super().__call__(**kwargs)
        if (
            statement.startswith("SELECT to_regclass")
            and kwargs["dbname"] == self._sticky_dbname
        ):
            return [(True,)]
        return rows


def test_conformance_gate_fails_when_reset_leaves_the_canary_behind(
    tmp_path: Path,
) -> None:
    """A reset that (for whatever reason) fails to actually clear the reserved
    `_alk_conformance` object must fail the gate via `_verify_canary_absent` — this is the
    project's own named CRITICAL calibration example, "vacuous canary pass" (severity-grading.md).
    Isolation and both worlds' own declared sentinels pass; only the post-reset canary-absence
    check catches it."""
    manifest = _manifest()
    sql_spy = _StickyCanarySqlSpy()
    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, sql_runner=sql_spy, work_directory=tmp_path
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    world_handles = {
        index: pr._clone_or_reset_world(
            manifest,
            index,
            context=ctx,
            baseline=freeze_result.build_output,
            job_shared_handles=freeze_result.job_shared_handles,
            existing_handles={},
        ).handles
        for index in (0, 1)
    }
    passed, reason = pr.run_conformance_gate(
        manifest,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        world_handles=world_handles,
    )
    assert (passed, reason) == (False, "conformance_gate_failed")


class _BadResetSentinelSqlSpy(SqlSpy):
    """The store's OWN declared sentinel (`SELECT 1`) answers correctly at freeze
    time (queried against the baseline database) but wrong against either world database
    (`w0`/`w1`) — simulating a reset whose reseal left the declared state broken, which
    `reset_world`'s `_check_all_sentinels` is supposed to catch and the gate is supposed to
    escalate via `sentinel_ok`, distinct from (and reached before) the canary-absence check."""

    def __call__(self, **kwargs: Any) -> list[tuple[Any, ...]]:
        if kwargs["statement"].strip() == "SELECT 1" and kwargs["dbname"] in (
            "w0",
            "w1",
        ):
            return [(0,)]
        return super().__call__(**kwargs)


def test_conformance_gate_fails_when_a_worlds_own_sentinel_fails_after_reset(
    tmp_path: Path,
) -> None:
    """`sentinel_ok` from the gate's own per-world `reset_world` calls must actually
    gate the result — a broken reset that fails the store's declared sentinel must degrade
    parallelism, not be silently overridden by an otherwise-clean canary-absence check."""
    manifest = _manifest()
    sql_spy = _BadResetSentinelSqlSpy()
    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, sql_runner=sql_spy, work_directory=tmp_path
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    world_handles = {
        index: pr._clone_or_reset_world(
            manifest,
            index,
            context=ctx,
            baseline=freeze_result.build_output,
            job_shared_handles=freeze_result.job_shared_handles,
            existing_handles={},
        ).handles
        for index in (0, 1)
    }
    passed, reason = pr.run_conformance_gate(
        manifest,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        world_handles=world_handles,
    )
    assert (passed, reason) == (False, "conformance_gate_failed")


# --- §4 provision / reset / close: ProcessRuntimeProvider -------------------------------------------


def _sql_spy_provider(**overrides: Any) -> pr.ProcessRuntimeProvider:
    kwargs: dict[str, Any] = dict(
        runner=lambda *a, **k: FakeHandle(),
        sync_run=_fake_sync_run,
        sql_runner=SqlSpy(),
        prober=_recording_prober(),  # N2, p6-review-r2: see `_spawn_context`'s own comment.
        rabbitmq_declare=lambda **kwargs: None,
        rabbitmq_delete=lambda **kwargs: None,
        rabbitmq_import=lambda **kwargs: None,
        cpu_observer=lambda: 64.0,
        mem_observer=lambda: 64.0,
    )
    kwargs.update(overrides)
    return pr.ProcessRuntimeProvider(**kwargs)


def _provision_dirs(tmp_path: Path) -> tuple[Path, Path]:
    """B1, p6-review-r1: `source` (the untrusted checkout) and `bundle_dir` (the verified bundle
    root) are now GENUINELY DISTINCT directories, never the same path passed twice — a regression
    back to conflating them would be invisible if every test fixture kept them identical (t2)."""
    source = tmp_path / "source"
    (source / "services" / "tools-api").mkdir(parents=True)
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True)
    return source, bundle_dir


def test_provision_reconciles_to_exactly_w_ready_worlds(tmp_path: Path) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=3,
            require_declared_user=False,
        )
    )
    assert [runtime.world_index for runtime in runtimes] == [0, 1, 2]
    assert len({runtime.runtime_id for runtime in runtimes}) == 3  # never duplicated.
    # t3, p6-review-r1: §4.1 says `provision` "reconciles to exactly `instances` READY worlds" —
    # previously true only of the COUNT, never checked that a returned world is actually `ready`
    # (it was `preparing`, forever, until some OTHER caller happened to call `healthy()`).
    assert all(runtime.state is pr.RuntimeState.READY for runtime in runtimes)
    ports = {runtime.endpoints["tools"].address for runtime in runtimes}
    assert len(ports) == 3  # each world's own tools-api port, all distinct.
    build_output = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build_output["conformance"] is True
    # m1, p6-review-r1: both degrade causes now land on build.json, not just the gate's own.
    assert build_output["requested_parallelism"] == 3
    assert build_output["effective_parallelism"] == 3
    assert build_output["degrade_reason"] is None


def test_environment_backed_provider_is_created_exposed_and_destroyed(
    tmp_path: Path,
) -> None:
    lifecycle_calls: list[str] = []

    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if "provider.py" in argv:
            assert kwargs["cwd"] == tmp_path / "build" / "agent"
            assert (kwargs["cwd"] / "provider.py").is_file()
        if argv[-1] == "provision":
            lifecycle_calls.append("provision")
            context = json.loads(
                Path(kwargs["env"]["ALK_PROVIDER_CONTEXT"]).read_text()
            )
            Path(kwargs["env"]["ALK_PROVIDER_OUTPUT"]).write_text(
                json.dumps(
                    {
                        "schema_version": "1",
                        "provider": "vapi",
                        "attempt_id": context["attempt_id"],
                        "world_id": context["world_id"],
                        "target": {"kind": "assistant", "id": "asst-test"},
                        "resources": [
                            {"kind": "assistant", "id": "asst-test", "owned": True}
                        ],
                        "cleanup": {
                            "receipt_version": "1",
                            "idempotency_key": context["idempotency_key"],
                        },
                    }
                ),
                encoding="utf-8",
            )
        elif argv[-1] == "destroy":
            lifecycle_calls.append("destroy")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    manifest = _manifest(
        lambda body: {
            **body,
            "metadata": {
                "provider_lifecycle": {
                    "type": "vapi",
                    "scope": "world",
                    "process": "agent",
                    "public_capability": "tools",
                    "provision": {"command": ["python", "provider.py", "provision"]},
                    "destroy": {"command": ["python", "provider.py", "destroy"]},
                    "required_secrets": ["VAPI_API_KEY"],
                }
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (source / "provider.py").write_text("# lifecycle", encoding="utf-8")
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"VAPI_API_KEY": "test-secret"}), encoding="utf-8"
    )
    provider = _sql_spy_provider(
        secrets_path=secrets_path,
        secret_purpose_map={"VAPI_API_KEY": "target_provider"},
        sync_run=lifecycle_run,
        public_url_resolver=lambda port, _ttl: f"https://signed.example/{port}",
    )

    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert runtimes[0].metadata["provider_target_id"] == "asst-test"
    assert lifecycle_calls == ["provision"]

    asyncio.run(provider.close(work_directory=tmp_path))
    assert lifecycle_calls == ["provision", "destroy"]


def test_without_provider_targets_a_provider_backed_world_starts_with_no_provider_lifecycle(
    tmp_path: Path,
) -> None:
    """Path A: the trainer is the agent, so no provider target is created, nor a public URL asked for, nor one destroyed."""
    lifecycle: list[list[str]] = []

    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if "provider.py" in argv:
            lifecycle.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    manifest = _manifest(
        lambda body: {
            **body,
            "metadata": {
                "provider_lifecycle": {
                    "type": "vapi",
                    "scope": "world",
                    "process": "agent",
                    "public_capability": "tools",
                    "provision": {"command": ["python", "provider.py", "provision"]},
                    "destroy": {"command": ["python", "provider.py", "destroy"]},
                    "required_secrets": ["VAPI_API_KEY"],
                }
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (source / "provider.py").write_text("# lifecycle", encoding="utf-8")
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json", sync_run=lifecycle_run, provider_targets=False)

    runtimes = asyncio.run(
        provider.provision(
            manifest, source=source, bundle_dir=bundle_dir, work_directory=tmp_path, instances=1, require_declared_user=False
        )
    )
    assert runtimes[0].state is pr.RuntimeState.READY and "provider_target_id" not in runtimes[0].metadata
    asyncio.run(provider.close(work_directory=tmp_path))
    assert lifecycle == []


def _vapi_receipt(context: dict[str, Any]) -> str:
    return json.dumps(
        {
            "schema_version": "1",
            "provider": "vapi",
            "attempt_id": context["attempt_id"],
            "world_id": context["world_id"],
            "target": {"kind": "assistant", "id": "asst-test"},
            "resources": [{"kind": "assistant", "id": "asst-test", "owned": True}],
            "cleanup": {
                "receipt_version": "1",
                "idempotency_key": context["idempotency_key"],
            },
        }
    )


def _lifecycle_provider(
    tmp_path: Path,
    lifecycle_run: Callable[..., subprocess.CompletedProcess],
    output: str,
    **overrides: Any,
) -> tuple[Any, Any, Path, Path]:
    manifest = _manifest(
        lambda body: {
            **body,
            "metadata": {
                "provider_lifecycle": {
                    "type": "vapi",
                    "scope": "world",
                    "process": "agent",
                    "public_capability": "tools",
                    "provision": {"command": ["python", "provider.py", "provision"]},
                    "destroy": {"command": ["python", "provider.py", "destroy"]},
                    "required_secrets": ["VAPI_API_KEY"],
                    "output": output,
                }
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (source / "provider.py").write_text("# lifecycle", encoding="utf-8")
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"VAPI_API_KEY": "test-secret"}), encoding="utf-8")
    provider = _sql_spy_provider(
        **{
            "secrets_path": secrets_path,
            "secret_purpose_map": {"VAPI_API_KEY": "target_provider"},
            "sync_run": lifecycle_run,
            "public_url_resolver": lambda port, _ttl: f"https://signed.example/{port}",
            **overrides,
        }
    )
    return provider, manifest, source, bundle_dir


def _provision_one(provider: Any, manifest: Any, source: Path, bundle_dir: Path, work: Path):
    return asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=work,
            instances=1,
            require_declared_user=False,
        )
    )


def test_a_nested_receipt_is_read_below_its_lifecycle_folder(tmp_path: Path) -> None:
    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[-1] == "provision":
            context = json.loads(Path(kwargs["env"]["ALK_PROVIDER_CONTEXT"]).read_text())
            Path(kwargs["env"]["ALK_PROVIDER_OUTPUT"]).write_text(_vapi_receipt(context))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, lifecycle_run, "receipts/deep/provider-target.json"
    )

    runtimes = _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    assert runtimes[0].metadata["provider_target_id"] == "asst-test"
    asyncio.run(provider.close(work_directory=tmp_path))


def test_a_receipt_reached_through_a_linked_folder_is_refused(tmp_path: Path) -> None:
    # The lifecycle command owns the folders below its lifecycle folder: it swaps one for a link
    # to a valid receipt of its choosing elsewhere.
    elsewhere = tmp_path / "elsewhere"

    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[-1] == "provision":
            context = json.loads(Path(kwargs["env"]["ALK_PROVIDER_CONTEXT"]).read_text())
            output = Path(kwargs["env"]["ALK_PROVIDER_OUTPUT"])
            (elsewhere / "deep").mkdir(parents=True)
            (elsewhere / "deep" / output.name).write_text(_vapi_receipt(context))
            receipts = output.parent.parent
            receipts.rename(tmp_path / "receipts-moved")
            receipts.symlink_to(elsewhere, target_is_directory=True)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, lifecycle_run, "receipts/deep/provider-target.json"
    )

    with pytest.raises(pr.ProcessRuntimeError, match="provider_provision_receipt_invalid"):
        _provision_one(provider, manifest, source, bundle_dir, tmp_path)


def test_a_re_provision_never_writes_its_context_through_a_link(tmp_path: Path) -> None:
    # After the first provision the lifecycle folder is the lifecycle user's. A process of that
    # user can leave a link where the next provision writes its context.
    held_back = tmp_path / "held-back.yaml"
    held_back.write_text("held-back case\n", encoding="utf-8")

    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[-1] == "provision":
            context = json.loads(Path(kwargs["env"]["ALK_PROVIDER_CONTEXT"]).read_text())
            Path(kwargs["env"]["ALK_PROVIDER_OUTPUT"]).write_text(_vapi_receipt(context))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, lifecycle_run, "provider-target.json"
    )
    runtimes = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    context_path = tmp_path / "provider" / "w0" / "context.json"
    provider._destroy_provider_target(0)
    context_path.unlink()
    context_path.symlink_to(held_back)

    provider._ensure_provider_target(0, runtimes[0])

    assert held_back.read_text(encoding="utf-8") == "held-back case\n"
    assert not context_path.is_symlink()
    assert stat.S_IMODE(context_path.stat().st_mode) == 0o600
    assert json.loads(context_path.read_text())["world_id"] == "0"
    asyncio.run(provider.close(work_directory=tmp_path))


def _nested_receipt_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    if argv[-1] == "provision":
        context = json.loads(Path(kwargs["env"]["ALK_PROVIDER_CONTEXT"]).read_text())
        Path(kwargs["env"]["ALK_PROVIDER_OUTPUT"]).write_text(_vapi_receipt(context))
    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def _link_the_receipt_folder(tmp_path: Path) -> None:
    """What a process of the lifecycle user can do to the folders it owns."""
    receipts = tmp_path / "provider" / "w0" / "receipts"
    receipts.rename(tmp_path / "receipts-moved")
    (tmp_path / "elsewhere").mkdir()
    receipts.symlink_to(tmp_path / "elsewhere", target_is_directory=True)


def test_teardown_stops_a_world_whatever_its_lifecycle_user_left_in_its_folder(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, _nested_receipt_run, "receipts/deep/provider-target.json"
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    handles = [
        spawned.handle
        for name, spawned in provider._world_handles[0].items()
        if name not in provider._job_shared_handles  # a job's shared engine outlives a world
    ]
    _link_the_receipt_folder(tmp_path)

    provider._teardown_world(0)

    assert handles and all(handle.terminated for handle in handles)
    assert "provider_lifecycle_output_unsafe" in caplog.text
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_teardown_stops_a_world_with_a_folder_where_its_destroy_log_goes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, _nested_receipt_run, "provider-target.json"
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    handles = [
        spawned.handle
        for name, spawned in provider._world_handles[0].items()
        if name not in provider._job_shared_handles
    ]
    (tmp_path / "provider" / "w0" / "destroy.log").mkdir()

    provider._teardown_world(0)

    assert handles and all(handle.terminated for handle in handles)
    assert "provider cleanup failed for world 0" in caplog.text


def test_a_re_provision_through_a_linked_output_folder_fails_as_the_environment(
    tmp_path: Path,
) -> None:
    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, _nested_receipt_run, "receipts/deep/provider-target.json"
    )
    runtimes = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    provider._destroy_provider_target(0)
    _link_the_receipt_folder(tmp_path)

    with pytest.raises(pr.ProcessRuntimeError, match="provider_lifecycle_output_unsafe") as info:
        provider._ensure_provider_target(0, runtimes[0])

    assert info.value.domain is FailureDomain.ENVIRONMENT
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_a_re_provision_with_a_folder_where_its_context_goes_fails_as_the_environment(
    tmp_path: Path,
) -> None:
    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, _nested_receipt_run, "provider-target.json"
    )
    runtimes = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    provider._destroy_provider_target(0)
    context_path = tmp_path / "provider" / "w0" / "context.json"
    context_path.unlink()
    context_path.mkdir()

    with pytest.raises(pr.ProcessRuntimeError) as info:
        provider._ensure_provider_target(0, runtimes[0])

    assert info.value.domain is FailureDomain.ENVIRONMENT


def test_provider_provision_failure_surfaces_redacted_provider_output(
    tmp_path: Path,
) -> None:
    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[-1] != "provision":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        secret = kwargs["env"]["VAPI_API_KEY"]
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout="",
            stderr=f"provider rejected assistant definition using {secret}",
        )

    manifest = _manifest(
        lambda body: {
            **body,
            "metadata": {
                "provider_lifecycle": {
                    "type": "vapi",
                    "scope": "world",
                    "process": "agent",
                    "public_capability": "tools",
                    "provision": {"command": ["python", "provider.py", "provision"]},
                    "destroy": {"command": ["python", "provider.py", "destroy"]},
                    "required_secrets": ["VAPI_API_KEY"],
                }
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (source / "provider.py").write_text("# lifecycle", encoding="utf-8")
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"VAPI_API_KEY": "test-secret-value"}), encoding="utf-8"
    )
    provider = _sql_spy_provider(
        secrets_path=secrets_path,
        secret_purpose_map={"VAPI_API_KEY": "target_provider"},
        sync_run=lifecycle_run,
        public_url_resolver=lambda port, _ttl: f"https://signed.example/{port}",
    )

    with pytest.raises(pr.ProcessRuntimeError) as exc_info:
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=1,
                require_declared_user=False,
            )
        )

    message = str(exc_info.value)
    assert "provider rejected assistant definition" in message
    assert "[REDACTED]" in message
    assert "test-secret-value" not in message


def _policy_lifecycle_setup(
    tmp_path: Path,
    *,
    required_secrets: list[str],
    secrets: dict[str, str],
    secret_purpose_map: dict[str, str],
    policy_endpoint_meta: dict[str, Any] | None,
    lifecycle_run: Callable[..., subprocess.CompletedProcess],
) -> tuple[Any, Any, Path, Path]:
    manifest = _manifest(
        lambda body: {
            **body,
            "metadata": {
                "provider_lifecycle": {
                    "type": "vapi",
                    "scope": "world",
                    "process": "agent",
                    "public_capability": "tools",
                    "provision": {"command": ["python", "provider.py", "provision"]},
                    "destroy": {"command": ["python", "provider.py", "destroy"]},
                    "required_secrets": required_secrets,
                    "output": "provider-target.json",
                }
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (source / "provider.py").write_text("# lifecycle", encoding="utf-8")
    if policy_endpoint_meta is not None:
        (tmp_path / "job.json").write_text(
            json.dumps({"metadata": {"policy_endpoint": policy_endpoint_meta}}),
            encoding="utf-8",
        )
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps(secrets), encoding="utf-8")
    provider = _sql_spy_provider(
        secrets_path=secrets_path,
        secret_purpose_map=secret_purpose_map,
        sync_run=lifecycle_run,
        public_url_resolver=lambda port, _ttl: f"https://signed.example/{port}",
    )
    return provider, manifest, source, bundle_dir


def test_provider_lifecycle_uses_policy_relay_for_model_secrets_on_path_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr, "isolation_mode", lambda: pr.IsolationMode.PER_USER)
    captured_envs: list[tuple[str, dict[str, str]]] = []

    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[-1] in {"provision", "destroy"}:
            captured_envs.append((argv[-1], dict(kwargs["env"])))
        if argv[-1] == "provision":
            context = json.loads(Path(kwargs["env"]["ALK_PROVIDER_CONTEXT"]).read_text())
            Path(kwargs["env"]["ALK_PROVIDER_OUTPUT"]).write_text(_vapi_receipt(context))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    provider, manifest, source, bundle_dir = _policy_lifecycle_setup(
        tmp_path,
        required_secrets=["OPENAI_API_KEY"],
        secrets={
            "FI_POLICY_API_KEY": "sk-trainer-real-key",
            "OPENAI_API_KEY": "sk-real-openai-key",
        },
        secret_purpose_map={
            "FI_POLICY_API_KEY": "policy_endpoint",
            "OPENAI_API_KEY": "target_provider",
        },
        policy_endpoint_meta={"base_url": "https://trainer.example/v1"},
        lifecycle_run=lifecycle_run,
    )

    runtimes = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    assert runtimes[0].metadata["provider_target_id"] == "asst-test"
    asyncio.run(provider.close(work_directory=tmp_path))

    assert [cmd for cmd, _ in captured_envs] == ["provision", "destroy"]
    for _, env in captured_envs:
        assert env["OPENAI_API_KEY"]
        assert env["OPENAI_API_KEY"] != "sk-real-openai-key"
        assert env["OPENAI_API_KEY"] != "sk-trainer-real-key"
        assert env["OPENAI_BASE_URL"].startswith("http://127.0.0.1:")


def test_provider_lifecycle_still_requires_non_model_secrets_on_path_b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pr, "isolation_mode", lambda: pr.IsolationMode.PER_USER)

    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    provider, manifest, source, bundle_dir = _policy_lifecycle_setup(
        tmp_path,
        required_secrets=["OPENAI_API_KEY", "VAPI_API_KEY"],
        secrets={"FI_POLICY_API_KEY": "sk-trainer-real-key"},
        secret_purpose_map={"FI_POLICY_API_KEY": "policy_endpoint"},
        policy_endpoint_meta={"base_url": "https://trainer.example/v1"},
        lifecycle_run=lifecycle_run,
    )

    with pytest.raises(
        pr.ProcessRuntimeError, match="provider_required_secrets_missing: VAPI_API_KEY"
    ):
        _provision_one(provider, manifest, source, bundle_dir, tmp_path)


def test_provider_lifecycle_without_policy_endpoint_uses_declared_model_secret(
    tmp_path: Path,
) -> None:
    captured_envs: list[dict[str, str]] = []

    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[-1] in {"provision", "destroy"}:
            captured_envs.append(dict(kwargs["env"]))
        if argv[-1] == "provision":
            context = json.loads(Path(kwargs["env"]["ALK_PROVIDER_CONTEXT"]).read_text())
            Path(kwargs["env"]["ALK_PROVIDER_OUTPUT"]).write_text(_vapi_receipt(context))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    provider_missing, manifest_missing, source_missing, bundle_missing = (
        _policy_lifecycle_setup(
            missing_dir,
            required_secrets=["OPENAI_API_KEY"],
            secrets={},
            secret_purpose_map={},
            policy_endpoint_meta=None,
            lifecycle_run=lifecycle_run,
        )
    )
    with pytest.raises(
        pr.ProcessRuntimeError,
        match="provider_required_secrets_missing: OPENAI_API_KEY",
    ):
        _provision_one(
            provider_missing, manifest_missing, source_missing, bundle_missing, missing_dir
        )

    present_dir = tmp_path / "present"
    present_dir.mkdir()
    provider_present, manifest_present, source_present, bundle_present = (
        _policy_lifecycle_setup(
            present_dir,
            required_secrets=["OPENAI_API_KEY"],
            secrets={"OPENAI_API_KEY": "sk-real-openai-key"},
            secret_purpose_map={"OPENAI_API_KEY": "target_provider"},
            policy_endpoint_meta=None,
            lifecycle_run=lifecycle_run,
        )
    )
    _provision_one(
        provider_present, manifest_present, source_present, bundle_present, present_dir
    )
    asyncio.run(provider_present.close(work_directory=present_dir))

    assert captured_envs[0]["OPENAI_API_KEY"] == "sk-real-openai-key"
    assert "OPENAI_BASE_URL" not in captured_envs[0]


def test_lifecycle_target_secret_values_excludes_harness_secrets_and_preserves_missing_keys(
    tmp_path: Path,
) -> None:
    provider, _, _, _ = _policy_lifecycle_setup(
        tmp_path,
        required_secrets=["OPENAI_API_KEY", "VAPI_API_KEY", "BROWSERBASE_API_KEY"],
        secrets={
            "FI_POLICY_API_KEY": "sk-trainer-key",
            "BROWSERBASE_API_KEY": "bb-harness-only-secret",
        },
        secret_purpose_map={
            "FI_POLICY_API_KEY": "policy_endpoint",
            "BROWSERBASE_API_KEY": "browser_provider",
        },
        policy_endpoint_meta={"base_url": "https://trainer.example/v1"},
        lifecycle_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
    )
    provider._context = types.SimpleNamespace(
        policy_endpoint=("https://trainer.example/v1", "sk-trainer-key")
    )
    filtered = provider._lifecycle_target_secret_values(
        {
            "OPENAI_API_KEY": "proxy-policy-key",
            "VAPI_API_KEY": "",
            "BROWSERBASE_API_KEY": "bb-harness-only-secret",
        },
        ("OPENAI_API_KEY", "VAPI_API_KEY", "BROWSERBASE_API_KEY"),
    )
    assert filtered == {
        "OPENAI_API_KEY": "proxy-policy-key",
        "VAPI_API_KEY": "",
        "BROWSERBASE_API_KEY": "",
    }


def test_provider_import_is_cloned_after_readiness_and_destroyed_from_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    def clone(spec, *, context, api_key):
        assert api_key == "test-secret"
        assert context.tool_base_url.startswith("https://signed.example/")
        calls.append(("clone", spec.source_target_id))
        return ProviderProvisionReceipt(
            schema_version="1",
            provider="vapi",
            attempt_id=context.attempt_id,
            world_id=context.world_id,
            target=ProviderTarget(kind="assistant", id="cloned-assistant"),
            resources=[
                ProviderResource(kind="assistant", id="cloned-assistant", owned=True)
            ],
            cleanup=ProviderCleanupReceipt(idempotency_key=context.idempotency_key),
        )

    def destroy(spec, *, receipt, api_key, **_kwargs):
        assert api_key == "test-secret"
        calls.append(("destroy", receipt.target.id))

    monkeypatch.setattr(pr, "clone_provider_target", clone)
    monkeypatch.setattr(pr, "destroy_imported_target", destroy)
    manifest = _manifest(
        lambda body: {
            **body,
            "metadata": {
                "provider_import": {
                    "type": "vapi",
                    "source_target_id": "source-assistant",
                    "public_capability": "tools",
                }
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"VAPI_API_KEY": "test-secret"}), encoding="utf-8"
    )
    provider = _sql_spy_provider(
        secrets_path=secrets_path,
        secret_purpose_map={"VAPI_API_KEY": "target_provider"},
        public_url_resolver=lambda port, _ttl: f"https://signed.example/{port}",
    )

    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )

    assert runtimes[0].metadata["provider_target_id"] == "cloned-assistant"
    assert (
        runtimes[0].metadata["provider_import_source_target_id"] == "source-assistant"
    )
    assert calls == [("clone", "source-assistant")]
    asyncio.run(provider.close(work_directory=tmp_path))
    assert calls == [
        ("clone", "source-assistant"),
        ("destroy", "cloned-assistant"),
    ]


def _import_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    calls: list[tuple[str, Any]],
    *,
    target_id: str = "cloned-assistant",
    also_owned: tuple[str, ...] = (),
    **overrides: Any,
) -> tuple[Any, Any, Path, Path]:
    """A request-bound world importing `source-assistant`. The fake clone records
    `target_id` and `also_owned` as owned; the fake cleanup records the ids it is
    given to delete."""

    def clone(spec, *, context, api_key):
        calls.append(("clone", spec.source_target_id))
        return ProviderProvisionReceipt(
            schema_version="1",
            provider="vapi",
            attempt_id=context.attempt_id,
            world_id=context.world_id,
            target=ProviderTarget(kind="assistant", id=target_id),
            resources=[
                ProviderResource(kind="assistant", id=one, owned=True)
                for one in (target_id, *also_owned)
            ],
            cleanup=ProviderCleanupReceipt(idempotency_key=context.idempotency_key),
        )

    def destroy(spec, *, receipt, api_key, **_kwargs):
        calls.append(("destroy", [resource.id for resource in receipt.resources]))

    monkeypatch.setattr(pr, "clone_provider_target", clone)
    monkeypatch.setattr(pr, "destroy_imported_target", destroy)
    manifest = _manifest(
        lambda body: {
            **body,
            "metadata": {
                "provider_import": {
                    "type": "vapi",
                    "source_target_id": "source-assistant",
                    "public_capability": "tools",
                    "request_binding": True,
                    "admission": "per_tool",
                }
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"VAPI_API_KEY": "test-secret"}), encoding="utf-8"
    )
    provider = _sql_spy_provider(
        **{
            "secrets_path": secrets_path,
            "secret_purpose_map": {"VAPI_API_KEY": "target_provider"},
            "public_url_resolver": lambda port, _ttl: f"https://signed.example/{port}",
            **overrides,
        }
    )
    return provider, manifest, source, bundle_dir


def test_a_world_rebuilt_mid_run_keeps_calling_its_recorded_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls
    )
    (runtime,) = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    secret_key = pr.request_binding.SECRET_METADATA_KEY
    secret = runtime.metadata[secret_key]
    first_runtime_id = runtime.runtime_id
    runtime.state = pr.RuntimeState.UNHEALTHY

    (rebuilt,) = _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    # The rebuild replaced the world's metadata; the clone is read back from the
    # receipt, never made again and never swapped for the source agent.
    assert rebuilt is runtime
    assert rebuilt.runtime_id != first_runtime_id
    assert rebuilt.metadata["provider_target_id"] == "cloned-assistant"
    assert rebuilt.metadata["provider_target_kind"] == "assistant"
    assert rebuilt.metadata["provider_import_source_target_id"] == "source-assistant"
    assert rebuilt.metadata[secret_key] == secret
    assert calls == [("clone", "source-assistant")]
    asyncio.run(provider.close(work_directory=tmp_path))
    assert calls[-1] == ("destroy", ["cloned-assistant"])


_PROVIDER_KEYS = (
    "provider_target_id",
    "provider_target_kind",
    "provider_import_source_target_id",
    pr.request_binding.SECRET_METADATA_KEY,
)


def test_a_world_brought_back_by_reset_keeps_calling_its_recorded_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls
    )
    (runtime,) = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    secret_key = pr.request_binding.SECRET_METADATA_KEY
    secret = runtime.metadata[secret_key]
    first_runtime_id = runtime.runtime_id
    runtime.state = pr.RuntimeState.UNHEALTHY
    # The rebuild's readiness poll times out, so provision() leaves the world
    # unhealthy with fresh metadata and does not put the clone back on it.
    with monkeypatch.context() as patch:
        patch.setattr(pr, "_poll_runtime_health", lambda *a, **k: False)
        _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    assert runtime.state is pr.RuntimeState.UNHEALTHY
    assert runtime.runtime_id != first_runtime_id
    assert not any(key in runtime.metadata for key in _PROVIDER_KEYS)

    asyncio.run(provider.reset(runtime, work_directory=tmp_path))

    assert runtime.state is pr.RuntimeState.READY
    assert runtime.metadata["provider_target_id"] == "cloned-assistant"
    assert runtime.metadata["provider_target_kind"] == "assistant"
    assert runtime.metadata["provider_import_source_target_id"] == "source-assistant"
    assert runtime.metadata[secret_key] == secret
    assert calls == [("clone", "source-assistant")]
    asyncio.run(provider.close(work_directory=tmp_path))
    assert calls[-1] == ("destroy", ["cloned-assistant"])


def test_reset_keeps_a_world_without_a_clone_out_of_the_pool_until_provision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls
    )
    # The first readiness poll times out: the world is unhealthy and no clone is made.
    with monkeypatch.context() as patch:
        patch.setattr(pr, "_poll_runtime_health", lambda *a, **k: False)
        (runtime,) = _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    assert runtime.state is pr.RuntimeState.UNHEALTHY
    assert calls == []

    asyncio.run(provider.reset(runtime, work_directory=tmp_path))

    # Healthy again, but with no clone it never comes back READY.
    assert runtime.state is pr.RuntimeState.UNHEALTHY
    assert not any(key in runtime.metadata for key in _PROVIDER_KEYS)
    assert calls == []
    assert "world 0 left unhealthy after reset" in caplog.text

    (rebuilt,) = _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    assert rebuilt is runtime
    assert runtime.state is pr.RuntimeState.READY
    assert runtime.metadata["provider_target_id"] == "cloned-assistant"
    assert calls == [("clone", "source-assistant")]
    asyncio.run(provider.close(work_directory=tmp_path))


def test_the_clone_receipt_is_stored_before_the_world_first_uses_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls
    )
    publish = provider._publish_provider_target
    seen: list[tuple[str, Any, Any]] = []

    def publish_after_reading_the_store(world_index, runtime):
        receipt = provider._provider_receipts[world_index]
        seen.append(
            (
                receipt.target.id,
                receipt.metadata["source_target_id"],
                runtime.metadata.get("provider_target_id"),
            )
        )
        publish(world_index, runtime)

    monkeypatch.setattr(
        provider, "_publish_provider_target", publish_after_reading_the_store
    )

    (runtime,) = _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    # Stored with its source while the world did not yet name any provider target.
    assert seen == [("cloned-assistant", "source-assistant", None)]
    assert runtime.metadata["provider_target_id"] == "cloned-assistant"
    asyncio.run(provider.close(work_directory=tmp_path))


def test_cleanup_deletes_only_the_clones_the_receipt_records_never_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls, also_owned=("source-assistant", "cloned-tool")
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    asyncio.run(provider.close(work_directory=tmp_path))

    assert calls == [
        ("clone", "source-assistant"),
        ("destroy", ["cloned-assistant", "cloned-tool"]),
    ]


def test_a_clone_that_is_the_source_agent_fails_and_is_never_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls, target_id="source-assistant"
    )

    with pytest.raises(pr.ProcessRuntimeError, match="provider_clone_unavailable"):
        _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    assert "provider_target_id" not in provider._runtimes[0].metadata
    asyncio.run(provider.close(work_directory=tmp_path))
    assert calls == [("clone", "source-assistant")]


def test_cleanup_without_a_recorded_clone_deletes_nothing_and_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    provider._provider_receipts.clear()

    provider._teardown_world(0)

    assert calls == [("clone", "source-assistant")]
    assert "provider cleanup skipped for world 0: no recorded clone" in caplog.text
    asyncio.run(provider.close(work_directory=tmp_path))


def test_cleanup_of_a_receipt_from_another_world_deletes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    receipt = provider._provider_receipts[0]
    provider._provider_receipts[0] = receipt.model_copy(update={"world_id": "7"})

    provider._teardown_world(0)

    assert calls == [("clone", "source-assistant")]
    assert "records no clone made by this run" in caplog.text
    asyncio.run(provider.close(work_directory=tmp_path))


def test_what_a_clone_cleanup_leaves_is_tried_again_and_never_reused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls, also_owned=("cloned-tool",)
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    attempts: list[list[str]] = []

    def destroy(spec, *, receipt, api_key, **_kwargs):
        assert api_key == "test-secret"
        attempts.append([resource.id for resource in receipt.resources])
        if len(attempts) == 1:
            # The error also names the source agent: cleanup must never keep that one.
            left = [
                *(r for r in receipt.resources if r.id == "cloned-assistant"),
                ProviderResource(kind="assistant", id="source-assistant", owned=True),
            ]
            raise pr.ProviderCleanupIncomplete(
                "provider_cleanup_incomplete: assistant cloned-assistant (HTTP 500)", left
            )

    monkeypatch.setattr(pr, "destroy_imported_target", destroy)

    provider._teardown_world(0)

    assert attempts == [["cloned-assistant", "cloned-tool"]]
    # Not put back as the world's clone: a rebuilt world never calls a half-deleted one.
    assert provider._provider_receipts == {}
    assert "provider import cleanup failed for world 0" in caplog.text

    asyncio.run(provider.close(work_directory=tmp_path))

    assert attempts == [["cloned-assistant", "cloned-tool"], ["cloned-assistant"]]


def test_close_names_the_clone_resources_it_could_not_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls, also_owned=("cloned-tool",)
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    def destroy(spec, *, receipt, api_key, **_kwargs):
        left = [r for r in receipt.resources if r.id == "cloned-tool"]
        raise pr.ProviderCleanupIncomplete("provider_cleanup_incomplete: HTTP 503", left)

    monkeypatch.setattr(pr, "destroy_imported_target", destroy)

    left = asyncio.run(provider.destroy_provider_targets())

    assert left == ["w0 assistant cloned-tool"]
    asyncio.run(provider.close(work_directory=tmp_path))
    assert "w0 assistant cloned-tool" in caplog.text
    assert "provider_cleanup_incomplete" in caplog.text


def _another_clone(receipt: ProviderProvisionReceipt, clone_id: str) -> ProviderProvisionReceipt:
    return receipt.model_copy(
        update={
            "target": ProviderTarget(kind="assistant", id=clone_id),
            "resources": [ProviderResource(kind="assistant", id=clone_id, owned=True)],
        }
    )


def test_a_dropped_connection_during_cleanup_never_loses_a_clone_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls, also_owned=("cloned-tool",)
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    receipt, context = provider._provider_receipts[0], provider._provider_contexts[0]
    attempts: list[list[str]] = []

    def destroy(spec, *, receipt, api_key, **_kwargs):
        attempts.append([resource.id for resource in receipt.resources])
        if len(attempts) == 1:
            left = [r for r in receipt.resources if r.id == "cloned-tool"]
            raise pr.ProviderCleanupIncomplete("provider_cleanup_incomplete: HTTP 503", left)
        raise ConnectionResetError(54, "Connection reset by peer")

    monkeypatch.setattr(pr, "destroy_imported_target", destroy)
    assert asyncio.run(provider.destroy_provider_targets()) == ["w0 assistant cloned-tool"]
    # The world is rebuilt with a clone of its own, then the connection drops on every delete.
    provider._provider_receipts[0] = _another_clone(receipt, "second-clone")
    provider._provider_contexts[0] = context

    left = asyncio.run(provider.destroy_provider_targets())

    # The new clone and what the earlier pass left are both still owed a delete.
    assert attempts[1:] == [["second-clone"], ["cloned-tool"]]
    assert left == ["w0 assistant second-clone", "w0 assistant cloned-tool"]

    asyncio.run(provider.close(work_directory=tmp_path))

    assert attempts[3:] == [["second-clone"], ["cloned-tool"]]
    assert provider._runtimes == {}


def test_leftovers_are_deleted_with_the_import_spec_that_made_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls, also_owned=("cloned-tool",)
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    seen: list[tuple[str, list[str]]] = []

    def destroy(spec, *, receipt, api_key, **_kwargs):
        seen.append((spec.type.value, [resource.id for resource in receipt.resources]))
        left = [r for r in receipt.resources if r.id == "cloned-tool"]
        raise pr.ProviderCleanupIncomplete("provider_cleanup_incomplete: HTTP 503", left)

    monkeypatch.setattr(pr, "destroy_imported_target", destroy)
    asyncio.run(provider.destroy_provider_targets())
    # A later bundle names another provider: the Vapi leftovers still go to Vapi.
    provider._manifest.metadata["provider_import"] = {
        "type": "retell",
        "source_target_id": "source-agent",
        "public_capability": "tools",
    }

    asyncio.run(provider.destroy_provider_targets())

    assert seen == [
        ("vapi", ["cloned-assistant", "cloned-tool"]),
        ("vapi", ["cloned-tool"]),
    ]
    asyncio.run(provider.close(work_directory=tmp_path))


def test_close_forgets_what_it_could_not_delete_once_it_has_named_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls, also_owned=("cloned-tool",)
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    attempts: list[list[str]] = []

    def destroy(spec, *, receipt, api_key, **_kwargs):
        attempts.append([resource.id for resource in receipt.resources])
        left = [r for r in receipt.resources if r.id == "cloned-tool"]
        raise pr.ProviderCleanupIncomplete("provider_cleanup_incomplete: HTTP 503", left)

    monkeypatch.setattr(pr, "destroy_imported_target", destroy)
    asyncio.run(provider.close(work_directory=tmp_path))
    assert "w0 assistant cloned-tool" in caplog.text
    caplog.clear()

    # A second close, or the same provider reused for a new job, never retries or names them.
    asyncio.run(provider.close(work_directory=tmp_path))

    assert attempts == [["cloned-assistant", "cloned-tool"]]
    assert "cloned-tool" not in caplog.text


def test_a_cleanup_pass_hands_one_deadline_to_every_delete_and_retries_leftovers_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls, also_owned=("cloned-tool",)
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    handed: list[tuple[float, bool]] = []

    def destroy(spec, *, receipt, api_key, deadline, retry=True, **_kwargs):
        handed.append((deadline - time.monotonic(), retry))
        left = [r for r in receipt.resources if r.id == "cloned-tool"]
        raise pr.ProviderCleanupIncomplete("provider_cleanup_incomplete: HTTP 503", left)

    monkeypatch.setattr(pr, "destroy_imported_target", destroy)
    asyncio.run(provider.destroy_provider_targets())
    asyncio.run(provider.close(work_directory=tmp_path))

    ((first_left, first_retry), (second_left, second_retry)) = handed
    assert 0 < first_left <= pr._PROVIDER_CLEANUP_PASS_SECONDS
    assert 0 < second_left <= pr._PROVIDER_CLEANUP_RETRY_SECONDS
    # The world's clone gets the retries; what is left was already retried, so is tried once.
    assert (first_retry, second_retry) == (True, False)


def test_close_still_stops_the_worlds_when_provider_cleanup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path, monkeypatch, calls
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    def fail() -> list[str]:
        raise RuntimeError("cleanup broke")

    monkeypatch.setattr(provider, "_destroy_provider_targets_sync", fail)

    asyncio.run(provider.close(work_directory=tmp_path))

    assert provider._runtimes == {}
    assert provider._world_handles == {}
    assert provider._manifest is None
    assert "provider target cleanup failed; continuing" in caplog.text


def test_a_lifecycle_target_its_destroy_command_failed_to_delete_is_named(
    tmp_path: Path,
) -> None:
    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[-1] == "destroy":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
        return _nested_receipt_run(argv, **kwargs)

    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, lifecycle_run, "provider-target.json"
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    left = asyncio.run(provider.destroy_provider_targets())

    assert left == ["w0 assistant asst-test"]
    asyncio.run(provider.close(work_directory=tmp_path))


def test_imported_clone_urls_are_asked_to_last_the_rest_of_the_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expires_at = datetime.now(timezone.utc) + timedelta(hours=5)
    requested: list[tuple[int, float]] = []

    def resolver(port: int, ttl: int) -> str:
        requested.append((ttl, time.time()))
        return f"https://signed.example/{port}"

    calls: list[tuple[str, Any]] = []
    provider, manifest, source, bundle_dir = _import_provider(
        tmp_path,
        monkeypatch,
        calls,
        public_url_resolver=resolver,
        provider_expires_at=expires_at,
    )

    _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    ((ttl, asked_at),) = requested
    # The clone keeps this URL for the whole run: a fixed 2 h would end mid-attempt.
    assert ttl != 7200
    assert ttl >= expires_at.timestamp() - asked_at
    assert ttl <= 5 * 3600 + 1
    asyncio.run(provider.close(work_directory=tmp_path))


def test_lifecycle_urls_last_the_attempt_up_to_a_day(tmp_path: Path) -> None:
    requested: list[int] = []

    def resolver(port: int, ttl: int) -> str:
        requested.append(ttl)
        return f"https://signed.example/{port}"

    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path,
        _nested_receipt_run,
        "provider-target.json",
        public_url_resolver=resolver,
        provider_expires_at=datetime.now(timezone.utc) + timedelta(hours=30),
    )

    _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    assert requested == [86400]
    asyncio.run(provider.close(work_directory=tmp_path))


def test_urls_keep_the_two_hour_lifetime_when_the_attempt_end_is_unknown(
    tmp_path: Path,
) -> None:
    requested: list[int] = []

    def resolver(port: int, ttl: int) -> str:
        requested.append(ttl)
        return f"https://signed.example/{port}"

    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, _nested_receipt_run, "provider-target.json", public_url_resolver=resolver
    )

    _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    assert requested == [7200]
    asyncio.run(provider.close(work_directory=tmp_path))


@pytest.mark.parametrize(
    "from_now",
    [timedelta(hours=-1), timedelta(minutes=30), timedelta(hours=2) - timedelta(seconds=1)],
    ids=["already-past", "half-an-hour-left", "just-under-two-hours-left"],
)
def test_urls_are_never_asked_for_less_than_two_hours(from_now: timedelta) -> None:
    provider = _sql_spy_provider(provider_expires_at=datetime.now(timezone.utc) + from_now)

    assert provider._public_url_ttl_seconds() == 7200


def _counting_lifecycle_run(
    destroys: list[list[str]], *, exit_code: int = 0
) -> Callable[..., subprocess.CompletedProcess]:
    def lifecycle_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if argv[-1] == "destroy":
            destroys.append(list(argv))
            return subprocess.CompletedProcess(argv, exit_code, stdout="", stderr="")
        return _nested_receipt_run(argv, **kwargs)

    return lifecycle_run


def test_a_lifecycle_destroy_is_not_started_past_the_pass_deadline_and_kept_for_the_next(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    destroys: list[list[str]] = []
    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, _counting_lifecycle_run(destroys), "provider-target.json"
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)
    pass_seconds = pr._PROVIDER_CLEANUP_PASS_SECONDS
    # A pass whose deadline has already passed when it reaches the world.
    monkeypatch.setattr(pr, "_PROVIDER_CLEANUP_PASS_SECONDS", -1.0)

    left = asyncio.run(provider.destroy_provider_targets())

    # The repository's destroy command runs to its own timeout once started, so it is not.
    assert destroys == []
    assert left == ["w0 assistant asst-test"]
    assert 0 in provider._provider_receipts

    monkeypatch.setattr(pr, "_PROVIDER_CLEANUP_PASS_SECONDS", pass_seconds)
    caplog.clear()
    asyncio.run(provider.close(work_directory=tmp_path))

    # The next pass destroys it, once, and it is no longer named as left over.
    assert len(destroys) == 1
    assert "provider_cleanup_incomplete" not in caplog.text


def test_a_lifecycle_target_a_world_rebuild_failed_to_destroy_is_named_by_the_next_pass(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    destroys: list[list[str]] = []
    provider, manifest, source, bundle_dir = _lifecycle_provider(
        tmp_path, _counting_lifecycle_run(destroys, exit_code=1), "provider-target.json"
    )
    _provision_one(provider, manifest, source, bundle_dir, tmp_path)

    provider._teardown_world(0)  # as a mid-run rebuild of the world does

    assert len(destroys) == 1
    assert provider._provider_receipts == {}
    # Named, not destroyed again: a rebuilt world's provision reuses the folder its destroy reads.
    assert asyncio.run(provider.destroy_provider_targets()) == ["w0 assistant asst-test"]
    assert len(destroys) == 1

    asyncio.run(provider.close(work_directory=tmp_path))

    assert len(destroys) == 1
    assert "w0 assistant asst-test" in caplog.text
    assert "provider_cleanup_incomplete" in caplog.text


def test_provision_fixed_port_at_w1_records_no_degrade(tmp_path: Path) -> None:
    """`fixed_port` forces `effective_instances=1` regardless of `instances` —
    at `instances=1` that's not a degrade, since requested==effective already. A prior bug copied
    `PortPlan.degraded_reason` verbatim onto `build.json` here, so a job that asked for W=1 and
    got W=1 reported a parallelism degrade that never happened (crashes `hosted_entrypoint`'s
    `parallelism_degraded` emission downstream, whose payload requires `effective < requested`)."""
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {**body["processes"][1], "fixed_port": 8081},
                body["processes"][2],
            ],
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert [runtime.world_index for runtime in runtimes] == [0]
    build_output = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build_output["requested_parallelism"] == 1
    assert build_output["effective_parallelism"] == 1
    assert build_output["degrade_reason"] is None


def test_provision_fixed_port_above_w1_records_degrade(tmp_path: Path) -> None:
    """Companion to the test above: at `instances>1` the same `fixed_port` constraint IS a real
    degrade (`effective=1 < requested=3`), so `build.json` must still report it."""
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {**body["processes"][1], "fixed_port": 8081},
                body["processes"][2],
            ],
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=3,
            require_declared_user=False,
        )
    )
    assert [runtime.world_index for runtime in runtimes] == [0]
    build_output = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build_output["requested_parallelism"] == 3
    assert build_output["effective_parallelism"] == 1
    assert build_output["degrade_reason"] == "fixed_port"


def test_provision_reads_seed_files_from_bundle_dir_not_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B1, p6-review-r1: §2c seed/migration paths are bundle-relative and must resolve against
    the VERIFIED bundle directory, never the untrusted checkout — a bundle declares `migrations:
    ["db/schema.sql"]`; preflight hashes/scans `<bundle_dir>/db/schema.sql`, so reading the same
    relative path from `source` instead would execute bytes nothing ever verified. `source` and
    `bundle_dir` are genuinely different directories and the seed file exists ONLY under
    `bundle_dir` (t2) — a regression back to `bundle_dir=source` is caught by asserting the
    RECORDED `-f` argument, not merely that the fake `sync_run` returned success (which it always
    does regardless of the path)."""
    manifest = _manifest(
        lambda body: {
            **body,
            "seed": {
                "stores": [
                    {
                        **body["seed"]["stores"][0],
                        "migrations": ["db/schema.sql"],
                        "seed_files": [],
                    }
                ]
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (bundle_dir / "db").mkdir(parents=True)
    (bundle_dir / "db" / "schema.sql").write_text("-- schema\n")

    calls: list[Any] = []
    applied: list[Path] = []
    monkeypatch.setattr(pr, "_run_sql_as_login", lambda path, **kwargs: applied.append(Path(path)))
    provider = _sql_spy_provider(
        sync_run=_recording_sync_run(calls),
        secrets_path=tmp_path / "secrets.json",
    )
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert applied and applied[0] == bundle_dir / "db" / "schema.sql"


def test_provision_empty_strategy_first_clone_reads_seed_files_from_bundle_dir_not_work_directory(
    tmp_path: Path,
) -> None:
    """Mirrors the test above for the OTHER `apply_store_seed` call site — `_seal_world_store`'s
    `empty`-strategy branch, reached on every world clone/reset, not just `freeze_baseline`'s
    once-per-job seed. `strategy: empty` never seeds at freeze (§5.3's own no-op capture; postgres
    itself does not support it, so a redis `cache` store — the same shape the pre-existing
    empty-strategy fixtures use — isolates this second call site cleanly). Every existing
    `empty`-strategy fixture used `bundle_dir == work_directory`, so a regression swapping the two
    there was invisible — genuinely distinct directories here, same proof technique as the
    freeze-path test above. A decoy file of the SAME NAME is planted under `work_directory` too,
    with different content — asserting content, not just presence, is what actually proves the
    code read from `bundle_dir` rather than merely finding a same-named file wherever it looked."""
    manifest = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "cache",
                    "kind": "managed",
                    "engine": "redis",
                    "version": "7",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "cache": {
                    "protocol": "redis",
                    "service": "cache",
                    "configuration_name": "CACHE_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "cache",
                        "migrations": [],
                        "seed_files": ["cache/seed.txt"],
                        "baseline": {
                            "strategy": "empty",
                            "inputs_digest": "sha256:" + "b" * 64,
                        },
                        "sentinel": {"key": "greeting", "expected": "hi"},
                    },
                ]
            },
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    (bundle_dir / "cache").mkdir(parents=True)
    (bundle_dir / "cache" / "seed.txt").write_text("SET greeting hi\n")
    (tmp_path / "cache").mkdir(parents=True)
    (tmp_path / "cache" / "seed.txt").write_text("SET greeting DECOY\n")

    calls: list[Any] = []
    provider = _sql_spy_provider(
        sync_run=_recording_sync_run(calls),
        secrets_path=tmp_path / "secrets.json",
    )
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    redis_calls = [
        (argv, kwargs) for argv, kwargs in calls if argv and "redis-cli" in argv
    ]
    assert redis_calls, (
        "expected a redis-cli seed invocation from the empty-strategy RESET path"
    )
    assert redis_calls[0][1]["input"] == "SET greeting hi\n"


def test_provision_is_idempotent_for_the_same_job_identity(tmp_path: Path) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    spawn_count: list[int] = [0]

    def counting_runner(argv, *, cwd, env, log_path, user=None, group=None):
        spawn_count[0] += 1
        return FakeHandle()

    provider = _sql_spy_provider(
        runner=counting_runner, secrets_path=tmp_path / "secrets.json"
    )
    first = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=3,
            require_declared_user=False,
        )
    )
    count_after_first = spawn_count[0]
    second = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=3,
            require_declared_user=False,
        )
    )
    assert [r.runtime_id for r in first] == [r.runtime_id for r in second]
    assert (
        spawn_count[0] == count_after_first
    )  # nothing re-spawned; every world already `ready`.


def test_provision_hosted_mode_require_declared_user_true_fails_typed_when_unresolvable(
    tmp_path: Path,
) -> None:
    """P5 ledger carry-forward, exercised end to end through `provision()` rather than only at
    `build_process_tree`/`spawn_source_process` directly: the hosted path passes
    `require_declared_user=True`, and a snapshot that somehow lacks a declared `svc-*` user must
    fail typed, never silently fall back to running unprivileged. M2, p6-review-r1: `True` is now
    `provision()`'s own DEFAULT (fail-closed) — passed explicitly here anyway so the test still
    reads as pinning the behavior on its own, not merely relying on the default not having moved."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        user_resolver=lambda name: None,
        secrets_path=tmp_path / "secrets.json",
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=1,
                require_declared_user=True,
            )
        )
    assert excinfo.value.code == "spawn_failed"


def test_provision_require_declared_user_defaults_to_true(tmp_path: Path) -> None:
    """M2, p6-review-r1: `ProcessRuntimeProvider` is hosted-only — a caller that omits the keyword
    entirely must still fail closed, not silently fall back to running everything unprivileged as
    the harness's own `svc-control`. Mirrors the test above but never passes the argument."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        user_resolver=lambda name: None,
        secrets_path=tmp_path / "secrets.json",
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=1,
            )
        )
    assert excinfo.value.code == "spawn_failed"


def test_provision_conformance_degrade_persists_across_a_later_reconcile_call(
    tmp_path: Path,
) -> None:
    """A real bug caught by manual exercise before this test existed: `effective` is recomputed
    fresh from `port_plan` on every call, so a gate failure decided on call 1 was silently
    forgotten on call 2 — worlds beyond index 0 came back even though the gate never re-ran."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        sql_runner=SqlSpy(canary_leaks=True),
        secrets_path=tmp_path / "secrets.json",
    )
    first = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=3,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in first] == [0]
    second = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=3,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in second] == [0]
    assert first[0].runtime_id == second[0].runtime_id
    build_output = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build_output["degrade_reason"] == "conformance_gate_failed"  # m1


def test_provision_reconcile_at_w1_after_gate_failure_records_no_degrade(
    tmp_path: Path,
) -> None:
    """A sick-world recovery re-call can legitimately pass a smaller `instances` than the job's
    original request (the module's own comment above the reconcile branch). The sticky
    conformance-degrade branch does not know the current call's `requested` — at `instances=1`,
    `effective == requested == 1` already, so re-surfacing the earlier gate failure there would
    write `build.json` a `parallelism_degraded`-shaped record with no valid payload
    (`effective < requested` is required, and 1 < 1 is false)."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        sql_runner=SqlSpy(canary_leaks=True),
        secrets_path=tmp_path / "secrets.json",
    )
    first = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=3,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in first] == [0]
    build_output = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build_output["degrade_reason"] == "conformance_gate_failed"

    second = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in second] == [0]
    build_output = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build_output["requested_parallelism"] == 1
    assert build_output["effective_parallelism"] == 1
    assert build_output["degrade_reason"] is None


def test_provision_tears_down_before_rebuilding_on_a_bundle_digest_change(
    tmp_path: Path,
) -> None:
    """M6, p6-review-r1: a bundle-digest change (a re-sealed bundle mid-attempt) used to reassign
    this instance's own identity straight over the PREVIOUS job's still-running processes and
    still-allocated ports — §4.1's "never duplicates" broken in the one case this branch exists
    for. Every previously-live handle (job-shared and per-world) must be terminated BEFORE the new
    manifest's own build/freeze ever runs."""
    manifest_a = _manifest()
    manifest_b = _manifest(lambda body: {**body, "digest": "sha256:" + "9" * 64})
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")

    first = asyncio.run(
        provider.provision(
            manifest_a,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    old_world_handles = [
        h for world in provider._world_handles.values() for h in world.values()
    ]
    old_shared_handles = list(provider._job_shared_handles.values())
    assert (
        old_world_handles or old_shared_handles
    )  # something is actually running to tear down.

    second = asyncio.run(
        provider.provision(
            manifest_b,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert all(h.handle.terminated for h in old_world_handles)
    assert all(h.handle.terminated for h in old_shared_handles)
    assert second[0].bundle_digest == manifest_b.digest
    assert second[0].bundle_digest != first[0].bundle_digest


def test_provision_recovers_a_sick_world_via_re_call(tmp_path: Path) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    first = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    runtime = first[0]
    old_agent_handle = provider._world_handles[0]["agent"]
    old_runtime_id = (
        runtime.runtime_id
    )  # N1, p6-review-r2: snapshotted BEFORE mutation — after
    # N1, `second[0]` and `runtime` are the SAME object, so comparing `second[0].runtime_id !=
    # runtime.runtime_id` post-rebuild would compare an attribute against itself.
    runtime.state = pr.RuntimeState.UNHEALTHY

    second = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert second[0] is runtime  # N1: mutated in place, never replaced.
    assert second[0].runtime_id != old_runtime_id  # rebuilt, not left unhealthy.
    # t3, p6-review-r1: `provision()` now promotes a freshly-(re)built world out of `PREPARING`
    # before returning (the same declared-readiness probe `healthy()` uses) — was `PREPARING`
    # before this fix pass, unconditionally.
    assert second[0].state is pr.RuntimeState.READY
    assert old_agent_handle.handle.terminated is True


def test_reset_transitions_ready_or_unhealthy_per_sentinel(tmp_path: Path) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    runtime = runtimes[0]
    asyncio.run(provider.reset(runtime, work_directory=tmp_path))
    assert runtime.state is pr.RuntimeState.READY


def test_single_world_reset_restores_plain_agent_cwd(tmp_path: Path) -> None:
    """with one world and an agent that declares no workspaces, config files,
    directories or stdio tool servers, a reset (before the next trial, or before a same-world
    retry) starts the agent from the sealed build output again. Edits, deletions and new files
    from the previous attempt are gone, and the shared build tree is never touched."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    (source / "original.txt").write_text("original\n", encoding="utf-8")
    (source / "delete-me.txt").write_text("delete me\n", encoding="utf-8")
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    runtime = runtimes[0]
    build_copy = tmp_path / "build" / "agent" / "original.txt"
    for _ in range(2):
        agent = provider.agent_process(runtime)
        assert agent is not None
        cwd = agent.cwd
        (cwd / "original.txt").write_text("edited by the previous trial\n", encoding="utf-8")
        (cwd / "delete-me.txt").unlink()
        (cwd / "previous-trial.txt").write_text("left behind\n", encoding="utf-8")

        asyncio.run(provider.reset(runtime, work_directory=tmp_path))

        assert runtime.state is pr.RuntimeState.READY
        restarted = provider.agent_process(runtime)
        assert restarted is not None
        assert (restarted.cwd / "original.txt").read_text(encoding="utf-8") == "original\n"
        assert (restarted.cwd / "delete-me.txt").read_text(encoding="utf-8") == "delete me\n"
        assert not (restarted.cwd / "previous-trial.txt").exists()
        assert build_copy.read_text(encoding="utf-8") == "original\n"
        assert (tmp_path / "build" / "agent" / "delete-me.txt").exists()
        assert not (tmp_path / "build" / "agent" / "previous-trial.txt").exists()


def test_ensure_world_mutates_the_same_environment_runtime_object_across_rebuilds(
    tmp_path: Path,
) -> None:
    """N1, p6-review-r2 (BLOCKER), superseding m5's own test: v1.12 §4.5b's live-object model
    ("providers hand out live `EnvironmentRuntime` objects") reads as ONE object per world for
    the provider's whole life. `_ensure_world` used to mint a brand-new `EnvironmentRuntime` on
    every rebuild (m5's own fixture exercised exactly that, holding a deliberately STALE,
    replaced object) — under that shape, a caller holding an EARLIER reference (e.g. `hosted_
    scheduler.py`'s own pool entry, captured right after the first `provision()` call) could never
    see a later rebuild's state land anywhere it could observe. Pins that a sick-world recovery
    rebuild MUTATES the object a caller is already holding, in place — fresh `runtime_id`/
    `endpoints`/`state`, same Python object, visible through the ORIGINAL reference with no
    re-fetch required. `reset()`'s own state write (m5) is a trivial consequence once there is
    only one object to write to.
    """
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    first = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    held = first[0]
    old_runtime_id = held.runtime_id
    held.state = (
        pr.RuntimeState.UNHEALTHY
    )  # simulate the scheduler demoting it (§4.5b).

    second = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert second[0] is held  # the SAME object — never replaced.
    assert held.runtime_id != old_runtime_id  # rebuilt: a fresh identity...
    assert (
        held.state is pr.RuntimeState.READY
    )  # ...and promoted — both visible through `held`.

    asyncio.run(provider.reset(held, work_directory=tmp_path))
    assert provider._runtimes[0] is held  # reset() writes through the SAME object too.
    assert held.state is pr.RuntimeState.READY


def test_close_is_idempotent_and_removes_secrets_and_data_directories(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "run-secrets.json"
    secrets_path.write_text("{}")
    provider = _sql_spy_provider(secrets_path=secrets_path)
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )
    handles = [
        handle
        for world in provider._world_handles.values()
        for handle in world.values()
    ]
    assert handles  # something is actually running before close().
    # B3, p6-review-r1: the secrets file is gone the moment `provision()` loaded it — long before
    # `close()` ever runs (t5). `close()`'s own unlink is the "if still present" backstop only.
    assert not secrets_path.exists()

    asyncio.run(provider.close(work_directory=tmp_path))
    assert all(handle.handle.terminated for handle in handles)
    assert not secrets_path.exists()
    assert not (tmp_path / "build").exists()
    assert not (tmp_path / "worlds").exists()
    assert not (tmp_path / "managed").exists()
    for runtime in runtimes:
        assert runtime.state is pr.RuntimeState.STOPPED

    asyncio.run(
        provider.close(work_directory=tmp_path)
    )  # must not raise the second time.


def test_close_removes_a_secrets_file_left_behind_by_a_failed_load(
    tmp_path: Path,
) -> None:
    """`_load_and_delete_secrets` only unlinks `secrets.json` AFTER `json.loads` succeeds — a
    malformed file raises `secrets/spawn_failed` with the file still on disk. Every OTHER test
    that reaches `close()` does so via a successful load, where the file is already gone by the
    time `close()` runs, so its own unlink line is otherwise a no-op across the whole suite;
    plaintext secrets surviving on the sandbox filesystem after a failed provision is exactly what
    that unlink exists to prevent."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text("{not valid json")
    provider = _sql_spy_provider(secrets_path=secrets_path)

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=1,
                require_declared_user=False,
            )
        )
    assert excinfo.value.code == "spawn_failed"
    assert secrets_path.exists()  # the failed load raised before its own unlink ran.

    asyncio.run(provider.close(work_directory=tmp_path))
    assert not secrets_path.exists()


# --- B3/§0.3, p6-review-r1: secrets lifetime and injection through provision() -----------------


def test_secrets_are_loaded_and_the_file_is_gone_before_the_first_process_spawns(
    tmp_path: Path,
) -> None:
    """t5: pins §0.3's lifetime rule end to end — "the provisioner loads this file into memory at
    startup and deletes it immediately after loading, BEFORE ANY CUSTOMER PROCESS STARTS." Records
    whether the secrets file still existed at the moment of the FIRST spawn call (build step,
    managed engine, or source process — whichever the provisioner reaches first)."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"LIVEKIT_API_KEY": "abc123"}))
    existed_at_first_spawn: list[bool] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        existed_at_first_spawn.append(secrets_path.exists())
        return FakeHandle()

    def sync_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        existed_at_first_spawn.append(secrets_path.exists())
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    provider = _sql_spy_provider(
        runner=runner, sync_run=sync_run, secrets_path=secrets_path
    )
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert existed_at_first_spawn, "expected at least one spawn/sync_run call"
    assert not any(existed_at_first_spawn), (
        "secrets.json must be gone before the FIRST spawn"
    )
    assert not secrets_path.exists()


def test_secrets_are_re_injected_from_memory_on_reset(tmp_path: Path) -> None:
    """t5: §0.3 — "the in-memory map lives for the whole job — `reset` restarts... re-inject from
    memory." The file is deleted after the first `provision()`, so a `reset()` that still lands
    the secret in the agent's env can only be reading it from the in-memory map, not the disk."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"LIVEKIT_API_KEY": "abc123"}))
    envs_by_argv0: dict[str, dict[str, str]] = {}

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        envs_by_argv0[tuple(argv)] = env
        return FakeHandle()

    provider = _sql_spy_provider(
        runner=runner,
        secrets_path=secrets_path,
        # N10, p6-review-r2: no `/work/job.json` exists in this fixture's `tmp_path` — the
        # constructor override stands in for it, the same way a local/test lane would.
        secret_purpose_map={"LIVEKIT_API_KEY": "target_provider"},
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert (
        not secrets_path.exists()
    )  # gone after the first provision() — nothing left to re-read.

    envs_by_argv0.clear()
    asyncio.run(provider.reset(runtimes[0], work_directory=tmp_path))
    agent_envs = [
        env for argv, env in envs_by_argv0.items() if argv == ("python3", "agent.py")
    ]
    assert agent_envs, "expected the agent process to be respawned by reset()"
    assert agent_envs[0].get("LIVEKIT_API_KEY") == "abc123"


def test_secret_injection_end_to_end_through_provision(tmp_path: Path) -> None:
    """t6: no prior test covered secret injection through `provision()` at all — `select_process_
    secrets` was only ever tested in isolation. A real (on-disk) secrets.json, loaded by a real
    `provision()` call, must land the claimed alias in the claiming process's env and must NOT
    land in a process that never claimed `target_provider`."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"LIVEKIT_API_KEY": "abc123"}))
    envs_by_argv0: dict[tuple[str, ...], dict[str, str]] = {}

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        envs_by_argv0[tuple(argv)] = env
        return FakeHandle()

    provider = _sql_spy_provider(
        runner=runner,
        secrets_path=secrets_path,
        secret_purpose_map={"LIVEKIT_API_KEY": "target_provider"},  # N10, p6-review-r2.
    )
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    agent_env = envs_by_argv0[
        ("python3", "agent.py")
    ]  # claims `target_provider` in `_manifest()`.
    assert agent_env.get("LIVEKIT_API_KEY") == "abc123"
    tools_env = envs_by_argv0[
        ("node", "server.js")
    ]  # claims no purpose in `_manifest()`.
    assert "LIVEKIT_API_KEY" not in tools_env


# --- N10, p6-review-r2 (MAJOR): secret purposes come from the job, not invented ------------------


def test_secrets_with_no_matching_job_purpose_are_dropped_and_logged(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """N10, p6-review-r2: every alias used to be relabelled `target_provider` unconditionally,
    which silently defeats `select_process_secrets`'s own `SOURCE_CHECKOUT` exclusion (F13) the
    moment such an alias ever reaches `secrets.json`. An alias with no matching `job.json`/
    `secret_purpose_map` entry must be DROPPED (never injected under a guessed purpose), not
    silently relabelled — and the drop must be logged so a real injection gap is diagnosable."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"LIVEKIT_API_KEY": "abc123", "UNCLAIMED_ALIAS": "xyz"})
    )
    envs_by_argv0: dict[tuple[str, ...], dict[str, str]] = {}

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        envs_by_argv0[tuple(argv)] = env
        return FakeHandle()

    provider = _sql_spy_provider(
        runner=runner,
        secrets_path=secrets_path,
        secret_purpose_map={
            "LIVEKIT_API_KEY": "target_provider"
        },  # UNCLAIMED_ALIAS has no entry.
    )
    with caplog.at_level("WARNING", logger="fi.alk.harness.process_runtime"):
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=1,
                require_declared_user=False,
            )
        )
    agent_env = envs_by_argv0[("python3", "agent.py")]
    assert (
        agent_env.get("LIVEKIT_API_KEY") == "abc123"
    )  # the matched alias still lands.
    assert (
        "UNCLAIMED_ALIAS" not in agent_env
    )  # the unmatched one is never injected anywhere.
    assert any("UNCLAIMED_ALIAS" in record.message for record in caplog.records)


def test_read_job_secret_purposes_reads_agent_secret_refs_from_job_json(
    tmp_path: Path,
) -> None:
    """N10, p6-review-r2: the REAL hosted-path source — `/work/job.json`'s own `agent.secret_refs`
    (§1: `{alias: {manager, key, version, purpose}}`) — not just the constructor override."""
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "agent": {
                    "secret_refs": {
                        "LIVEKIT_API_KEY": {
                            "manager": "platform-vault",
                            "key": "k",
                            "version": None,
                            "purpose": "target_provider",
                        },
                    }
                },
            }
        )
    )
    purposes = pr._read_job_secret_purposes(tmp_path)
    assert purposes == {"LIVEKIT_API_KEY": "target_provider"}


def test_read_job_secret_purposes_absent_file_returns_empty_and_logs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING", logger="fi.alk.harness.process_runtime"):
        purposes = pr._read_job_secret_purposes(tmp_path)
    assert purposes == {}
    assert any("job.json" in record.message for record in caplog.records)


def test_load_and_delete_secrets_malformed_job_json_is_typed_not_attribute_error(
    tmp_path: Path,
) -> None:
    """N10, p6-review-r2: `read_text`/`json.loads` failures and a non-dict payload used to escape
    `provision()` untyped (N9's own class of gap) — a non-dict `job.json` used to raise
    `AttributeError` from `raw.items()` deep inside, not the typed failure this pins."""
    (tmp_path / "job.json").write_text(json.dumps(["not", "a", "dict"]))
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr._read_job_secret_purposes(tmp_path)
    assert excinfo.value.code == "spawn_failed"


def test_load_and_delete_secrets_malformed_secrets_json_is_typed(
    tmp_path: Path,
) -> None:
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text("not valid json{{{")
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr._load_and_delete_secrets(secrets_path, work_directory=tmp_path)
    assert excinfo.value.code == "spawn_failed"


# --- N2, p6-review-r2 (BLOCKER): promote-path polling ---------------------------------------------


def _manifest_with_fast_readiness_poll(
    *, timeout_seconds: float = 0.3
) -> EnvironmentBundleV2:
    """A tiny declared readiness timeout/interval so the poll tests below run in milliseconds, not
    up to `_DEFAULT_STORE_READY_TIMEOUT_SECONDS`'s 30s floor."""
    return _manifest(
        lambda body: {
            **body,
            "readiness": [
                {
                    **body["readiness"][0],
                    "timeout_seconds": timeout_seconds,
                    "interval_seconds": 0.01,
                },
            ],
        }
    )


def _recording_selective_prober(
    *, protocol: CapabilityProtocol, fail_times: int
) -> Any:
    """Like `_recording_prober`, but only ever fails for calls matching `protocol` — every other
    protocol passes immediately. Isolates which call site actually needed to retry, since a bare
    `_recording_prober` shared across the whole `SpawnContext` would also be consumed by `_wait_
    for_store_ready`'s own postgres readiness check at freeze time."""
    calls: list[dict[str, Any]] = []
    remaining = [fail_times]

    def prober(**kwargs: Any) -> bool:
        calls.append(kwargs)
        if kwargs.get("protocol") is protocol and remaining[0] > 0:
            remaining[0] -= 1
            return False
        return True

    prober.calls = calls  # type: ignore[attr-defined]
    return prober


def test_provision_promotion_polls_the_declared_probe_rather_than_sampling_once(
    tmp_path: Path,
) -> None:
    """N2, p6-review-r2 (BLOCKER): `provision()`'s PREPARING->READY promotion used to call
    `probe_runtime_health` exactly once, immediately, with no wait — nothing waits for the DAG's
    TERMINAL process (`spawn_world` only waits on `depends_on` edges), so a bundle whose
    readiness-bearing process is terminal was marked `UNHEALTHY` on every provision regardless of
    how quickly it actually came up. A prober that fails twice before passing proves the
    promotion actually POLLS.

    Q3, p6-review-r3: `_manifest_with_terminal_readiness`, not `_manifest_with_fast_readiness_
    poll` — the latter kept the `tools` readiness entry, backed by `tools-api`, which `agent`'s
    own `depends_on` wait also polls during `spawn_world` and silently ate the scripted failures
    BEFORE the promote-time poll ever ran, so `len(http_calls) >= 3` passed even with a reverted,
    single-sample `_poll_runtime_health` (verified empirically). The terminal-readiness manifest's
    only probe is backed by `agent` itself, which nothing `depends_on` — every HTTP call recorded
    is unambiguously the promote-site poll."""
    manifest = _manifest_with_terminal_readiness(timeout_seconds=0.3)
    source, bundle_dir = _provision_dirs(tmp_path)
    prober = _recording_selective_prober(protocol=CapabilityProtocol.HTTP, fail_times=2)
    provider = _sql_spy_provider(prober=prober, secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert runtimes[0].state is pr.RuntimeState.READY
    http_calls = [
        c for c in prober.calls if c.get("protocol") is CapabilityProtocol.HTTP
    ]
    assert len(http_calls) >= 3  # 2 failures + the passing call.


def test_reset_promotion_polls_the_declared_probe_rather_than_sampling_once(
    tmp_path: Path,
) -> None:
    """N2, p6-review-r2 (BLOCKER): same fix, the OTHER promote site — `reset()`'s post-sentinel
    probe. `template_database` postgres skips `_wait_for_store_ready` entirely on reset (the
    job-shared engine is already running).

    Q3, p6-review-r3: `_manifest_with_terminal_readiness`, same reasoning as the provision-side
    test above — its only readiness probe is backed by `agent`, the DAG's terminal process, which
    nothing `depends_on`, so nothing else on the reset path can consume the flaky prober's failure
    budget before the promotion poll itself runs."""
    manifest = _manifest_with_terminal_readiness(timeout_seconds=0.3)
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    runtime = runtimes[0]
    flaky = _recording_selective_prober(protocol=CapabilityProtocol.HTTP, fail_times=2)
    provider._context = dc_replace(provider._context, prober=flaky)

    asyncio.run(provider.reset(runtime, work_directory=tmp_path))
    assert runtime.state is pr.RuntimeState.READY
    http_calls = [
        c for c in flaky.calls if c.get("protocol") is CapabilityProtocol.HTTP
    ]
    assert len(http_calls) >= 3


def _manifest_with_terminal_readiness(
    *, timeout_seconds: float = 0.05
) -> EnvironmentBundleV2:
    """§2a's own documented shape: a readiness-bearing capability backed by the DAG's TERMINAL
    process (`agent` — nothing in `_manifest()`'s topology ever names it in a `depends_on`).
    `wait_for_dependency` never checks it during build; only `probe_runtime_health`'s promote-time
    sweep of `manifest.readiness` does. The pre-existing `tools` entry is dropped so `tools-api`'s
    own depends_on wait (from `agent`) has nothing to poll and returns immediately — build must
    succeed regardless of what the promote-time prober does."""
    return _manifest(
        lambda body: {
            **body,
            "readiness": [
                {
                    "capability": "control",
                    "path": "/health",
                    "timeout_seconds": timeout_seconds,
                    "interval_seconds": 0.01,
                },
            ],
            "capabilities": {
                **body["capabilities"],
                "control": {
                    "protocol": "http",
                    "service": "agent",
                    "configuration_name": None,
                },
            },
        }
    )


@pytest.mark.parametrize("probe_result", [False, True])
def test_standalone_control_exit_ends_readiness_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_result: bool
) -> None:
    manifest = _manifest_with_terminal_readiness(timeout_seconds=0.3)
    source, bundle_dir = _provision_dirs(tmp_path)
    probes: list[int] = []
    poll = pr._poll_runtime_health
    monkeypatch.setattr(
        pr,
        "_poll_runtime_health",
        lambda *args, **kwargs: poll(
            *args, **kwargs, clock=lambda: float(len(probes))
        ),
    )

    def exit_during_readiness(**kwargs: Any) -> bool:
        if kwargs["protocol"] is CapabilityProtocol.HTTP:
            probes.append(1)
            provider._world_handles[0]["agent"].handle.terminated = True
            return probe_result
        return True

    provider = _sql_spy_provider(
        prober=exit_during_readiness, secrets_path=tmp_path / "secrets.json"
    )
    [runtime] = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert runtime.state is pr.RuntimeState.UNHEALTHY
    assert probes == [1]
    assert runtime.unhealthy_cause is FailureCause.AGENT_EXITED_BEFORE_READY


@pytest.mark.parametrize(
    "service, expected",
    [
        ("agent", FailureCause.AGENT_NOT_READY_IN_TIME),
        ("tools-api", FailureCause.DEPENDENCY_NOT_READY_IN_TIME),
    ],
)
def test_provision_promotion_exhausts_the_poll_and_returns_unhealthy_never_raises(
    tmp_path: Path, service: str, expected: FailureCause
) -> None:
    """N2, p6-review-r2 (BLOCKER): exhaustion is a state DECISION, not a provisioning failure —
    `provision()` must return the world `UNHEALTHY`, never raise, when the declared probe never
    passes within its own timeout — pinned against the exact §2a "terminal process" shape N2
    itself names."""
    manifest = _manifest_with_terminal_readiness(timeout_seconds=0.05)
    manifest.capabilities["control"] = manifest.capabilities["control"].model_copy(
        update={"service": service}
    )
    source, bundle_dir = _provision_dirs(tmp_path)

    def always_fails_http(**kwargs: Any) -> bool:
        return (
            not provider._world_handles
            or kwargs.get("protocol") is not CapabilityProtocol.HTTP
        )

    provider = _sql_spy_provider(
        prober=always_fails_http,
        secrets_path=tmp_path / "secrets.json",
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert runtimes[0].state is pr.RuntimeState.UNHEALTHY
    assert runtimes[0].unhealthy_cause is expected


# --- N3, p6-review-r2 (MAJOR): a failed first provision() must not poison the provider -----------


def test_provision_failed_first_freeze_resets_identity_so_a_retry_retries_the_build(
    tmp_path: Path,
) -> None:
    """N3, p6-review-r2: the job identity (`_manifest`/`_bundle_digest`) used to be committed
    BEFORE `freeze_baseline` ran — a failure there left the instance claiming an identity with no
    build output, so an in-process retry with the SAME bundle took the RECONCILE branch and
    raised `internal_invariant_violated` instead of retrying the build and surfacing the real,
    often-retryable cause. A `sql_runner` that raises only on its FIRST call (freeze's own `CREATE
    DATABASE` for the template) then behaves normally proves the retry re-attempts the build."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    call_count = [0]
    real_spy = SqlSpy()

    def flaky_sql_runner(**kwargs: Any) -> list[tuple[Any, ...]]:
        call_count[0] += 1
        if call_count[0] == 1:
            raise RuntimeError("connection reset by peer")
        return real_spy(**kwargs)

    provider = _sql_spy_provider(
        sql_runner=flaky_sql_runner,
        secrets_path=tmp_path / "secrets.json",
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=1,
                require_declared_user=False,
            )
        )
    assert (
        excinfo.value.code == "store_statement_failed"
    )  # the REAL cause, not a bogus invariant.
    assert (
        provider._manifest is None
    )  # identity reset, not left claiming a half-built job.

    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert runtimes[0].state is pr.RuntimeState.READY


# --- N4, p6-review-r2 (MAJOR): no spawn path may orphan a live engine on a partial failure --------


def _manifest_with_two_postgres_stores() -> EnvironmentBundleV2:
    return _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    "name": "postgres2",
                    "kind": "managed",
                    "engine": "postgres",
                    "version": "16",
                    "user": "svc-data",
                    "depends_on": [],
                },
                *body["processes"][1:],
            ],
            "capabilities": {
                **body["capabilities"],
                "database2": {
                    "protocol": "postgres",
                    "service": "postgres2",
                    "configuration_name": "DATABASE2_URL",
                },
            },
            "seed": {
                "stores": [
                    body["seed"]["stores"][0],
                    {
                        "capability": "database2",
                        "migrations": [],
                        "seed_files": [],
                        "baseline": {
                            "strategy": "template_database",
                            "inputs_digest": "sha256:" + "e" * 64,
                        },
                        "sentinel": {"query": "SELECT 1", "expected": "1"},
                    },
                ]
            },
        }
    )


def test_freeze_baseline_terminates_an_earlier_stores_handle_on_a_later_stores_failure(
    tmp_path: Path,
) -> None:
    """N4, p6-review-r2 (MAJOR): a raise partway through `freeze_baseline`'s per-store loop used
    to leave every EARLIER store's own job-shared engine live and referenced NOWHERE — `self.
    _job_shared_handles` is only ever assigned once this function RETURNS. Store 1 (`postgres`)
    succeeds and is sealed `template_database`; store 2 (`postgres2`) fails its own seed — store
    1's handle must be terminated, not orphaned holding its formula port.
    """
    manifest = _manifest_with_two_postgres_stores()
    real_spy = SqlSpy()

    def flaky_sql_runner(**kwargs: Any) -> list[tuple[Any, ...]]:
        statement = kwargs["statement"]
        if (
            statement.startswith("CREATE DATABASE")
            and "alk_baseline_postgres2" in statement
        ):
            raise RuntimeError("simulated store-2 seed failure")
        return real_spy(**kwargs)

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        sql_runner=flaky_sql_runner,
        work_directory=tmp_path,
    )
    handles: list[Any] = []
    original_runner = ctx.runner

    def recording_runner(*args: Any, **kwargs: Any) -> Any:
        handle = original_runner(*args, **kwargs)
        handles.append(handle)
        return handle

    ctx = dc_replace(ctx, runner=recording_runner)

    with pytest.raises(pr.ProcessRuntimeError):
        pr.freeze_baseline(manifest, bundle_digest=manifest.digest, context=ctx)

    assert len(handles) == 2  # both postgres/postgres2 were actually spawned.
    assert all(handle.terminated for handle in handles)  # neither orphaned.


def test_ensure_world_publishes_partial_handles_so_close_can_terminate_them(
    tmp_path: Path,
) -> None:
    """N4, p6-review-r2 (MAJOR): a mid-clone failure (here: `agent`'s own `depends_on` wait on
    `tools-api` timing out) used to drop `tools-api`'s already-spawned handle on the floor — `self.
    _world_handles[world_index]` was only ever assigned on `_ensure_world`'s SUCCESS path.
    `close()` (or the next reconcile) must be able to terminate it instead of orphaning it.
    """
    manifest = _manifest_with_fast_readiness_poll(timeout_seconds=0.05)
    source, bundle_dir = _provision_dirs(tmp_path)

    def failing_http_prober(**kwargs: Any) -> bool:
        return kwargs.get("protocol") is not CapabilityProtocol.HTTP

    provider = _sql_spy_provider(
        prober=failing_http_prober,
        secrets_path=tmp_path / "secrets.json",
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=1,
                require_declared_user=False,
            )
        )
    assert excinfo.value.code == "depends_on_timeout"
    tools_handle = provider._world_handles[0]["tools-api"]
    assert tools_handle.handle.terminated is False  # not yet — close() has not run.

    asyncio.run(provider.close(work_directory=tmp_path))
    assert tools_handle.handle.terminated is True  # N4: reachable, and now cleaned up.


# --- N9, p6-review-r2 (MAJOR): filesystem failures must not escape untyped -----------------------


def test_spawn_managed_process_data_dir_setup_failure_is_typed_spawn_failed(
    tmp_path: Path,
) -> None:
    """N9, p6-review-r2: §4.6 — filesystem failures during provisioning are `infrastructure`.
    mkdir/chmod/chown for a (re)spawned engine's own data directory used to raise bare, giving
    `provision()`'s caller nothing to map."""
    manifest = _manifest()
    postgres = manifest.processes[0]
    creds = pr.EngineCredentials(username="harness", password="pw")

    def failing_chown(path: Path, uid: int, gid: int, *, dir_fd: int | None = None) -> None:
        raise PermissionError("simulated: svc-control cannot chown this path")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.spawn_managed_process(
            postgres,
            port=14000,
            data_dir=tmp_path / "pg",
            credentials=creds,
            runner=lambda *a, **k: FakeHandle(),
            sync_run=_fake_sync_run,
            user_resolver=_fake_user_resolver({"svc-data": (2222, 3333)}),
            chown=failing_chown,
        )
    assert excinfo.value.code == "spawn_failed"
    assert excinfo.value.stage == "spawn"


def test_run_conformance_gate_never_raises_on_a_filesystem_fault_during_reset(
    tmp_path: Path,
) -> None:
    """N9, p6-review-r2: M3's own "TRULY never raises" promise used to hold only for
    `ProcessRuntimeError` — `reset_world` beneath the gate runs `rmtree`/`copytree` (`_seal_world_
    store`'s own `datadir_copy` work), and a filesystem fault there must still degrade the gate,
    never crash the job."""
    manifest = _manifest(
        lambda body: {
            **body,
            "seed": {
                "stores": [
                    {
                        **body["seed"]["stores"][0],
                        "baseline": {
                            "strategy": "datadir_copy",
                            "inputs_digest": "sha256:" + "a" * 64,
                        },
                    }
                ]
            },
        }
    )
    sql_spy = SqlSpy()
    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, sql_runner=sql_spy, work_directory=tmp_path
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    world_handles = {
        index: pr._clone_or_reset_world(
            manifest,
            index,
            context=ctx,
            baseline=freeze_result.build_output,
            job_shared_handles=freeze_result.job_shared_handles,
            existing_handles={},
        ).handles
        for index in (0, 1)
    }

    def failing_copy(src: Path, dst: Path) -> None:
        raise OSError("simulated: disk full mid-copy")

    broken_ctx = dc_replace(ctx, copy=failing_copy)
    passed, reason = pr.run_conformance_gate(
        manifest,
        context=broken_ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        world_handles=world_handles,
    )
    assert (passed, reason) == (False, "conformance_gate_failed")


# --- N5/N6, p6-review-r2 (MAJOR): rabbitmq.conf carries credentials; env var matches on disk ------


def _rabbitmq_process() -> Any:
    return pr.ManagedProcess.model_validate(
        {
            "name": "queue",
            "kind": "managed",
            "engine": "rabbitmq",
            "version": "3.13",
            "user": "svc-data",
            "depends_on": [],
        }
    )


def test_a_managed_engine_runs_with_its_declared_user_s_home(tmp_path: Path, monkeypatch) -> None:
    """Under per-user isolation the harness's HOME is not the engine's to write. RabbitMQ's Erlang
    keeps its cookie there, and a broker given the harness's HOME crashes at boot."""
    monkeypatch.setenv("HOME", "/home/svc-control")
    captured_env: dict[str, str] = {}

    def recording_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured_env.update(env)
        return FakeHandle()

    pr.spawn_managed_process(
        _rabbitmq_process(),
        port=15003,
        data_dir=tmp_path / "queue",
        credentials=pr.EngineCredentials(username="harness", password="pw"),
        runner=recording_runner,
        sync_run=_fake_sync_run,
        user_resolver=lambda name: types.SimpleNamespace(
            pw_uid=2003, pw_gid=2003, pw_dir=f"/home/{name}"
        ),
        chown=lambda *_, **__: None,
    )

    assert captured_env["HOME"] == "/home/svc-data"


def test_spawn_managed_process_rabbitmq_conf_carries_credentials(
    tmp_path: Path,
) -> None:
    """N5, p6-review-r2 (MAJOR): a BARE `rabbitmq-server` (no Docker, §0) reads `default_user`/
    `default_pass` from the generated `rabbitmq.conf`, not from `RABBITMQ_DEFAULT_USER`/
    `RABBITMQ_DEFAULT_PASS` (a Docker-entrypoint-only convention) — without this the node
    initializes with the built-in `guest` account and every rabbitmq call this module makes
    (harness-authenticated) 401s. Q4, p6-review-r3: no `loopback_users` assertion — that line
    widened `guest`'s reach instead of narrowing it and was dropped from the generated conf."""
    creds = pr.EngineCredentials(username="harness", password="s3cr3t")
    data_dir = tmp_path / "queue"
    pr.spawn_managed_process(
        _rabbitmq_process(),
        port=15003,
        data_dir=data_dir,
        credentials=creds,
        runner=lambda *a, **k: FakeHandle(),
        sync_run=_fake_sync_run,
    )
    conf_path = data_dir / "rabbitmq.conf"
    conf_text = conf_path.read_text(encoding="utf-8")
    assert "default_user = harness" in conf_text
    assert "default_pass = s3cr3t" in conf_text
    assert "loopback_users" not in conf_text
    assert (
        conf_path.stat().st_mode & 0o777
    ) == 0o600  # carries the password in cleartext.


def test_spawn_managed_process_rabbitmq_config_file_env_matches_the_on_disk_filename_exactly(
    tmp_path: Path,
) -> None:
    """N6, p6-review-r2 (MAJOR): `RABBITMQ_CONFIG_FILE` must carry the FULL path, extension
    included — the pre-3.7 "the server appends .conf itself" behavior this used to depend on is
    not how the catalog's 3.13 works, and the failure is silent (falls back to the default
    management port, 15672 — inside §2b's own per-world port band)."""
    creds = pr.EngineCredentials(username="harness", password="pw")
    data_dir = tmp_path / "queue"
    captured_env: dict[str, str] = {}

    def recording_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured_env.update(env)
        return FakeHandle()

    pr.spawn_managed_process(
        _rabbitmq_process(),
        port=15003,
        data_dir=data_dir,
        credentials=creds,
        runner=recording_runner,
        sync_run=_fake_sync_run,
    )
    conf_path = data_dir / "rabbitmq.conf"
    assert captured_env["RABBITMQ_CONFIG_FILE"] == str(conf_path)
    assert Path(captured_env["RABBITMQ_CONFIG_FILE"]).name == "rabbitmq.conf"
    assert conf_path.exists()


def test_spawn_managed_process_rabbitmq_conf_overwrites_a_datadir_copy_style_pre_populated_file(
    tmp_path: Path,
) -> None:
    """N5, p6-review-r2: a `datadir_copy` restore legitimately copies a PRIOR `rabbitmq.conf` in
    before this function ever runs (M8's own note) — the write must overwrite it (fresh
    credentials/port every spawn), never fail `FileExistsError` the way an `O_EXCL` create would."""
    data_dir = tmp_path / "queue"
    data_dir.mkdir(parents=True)
    (data_dir / "rabbitmq.conf").write_text("stale content from a copied baseline\n")
    creds = pr.EngineCredentials(username="harness", password="fresh-pw")
    pr.spawn_managed_process(
        _rabbitmq_process(),
        port=15003,
        data_dir=data_dir,
        credentials=creds,
        runner=lambda *a, **k: FakeHandle(),
        sync_run=_fake_sync_run,
    )
    conf_text = (data_dir / "rabbitmq.conf").read_text(encoding="utf-8")
    assert "fresh-pw" in conf_text
    assert "stale content" not in conf_text


def test_spawn_managed_process_rabbitmq_refuses_symlinked_enabled_plugins(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "queue"
    data_dir.mkdir(parents=True)
    target = tmp_path / "outside.txt"
    target.write_text("untouched", encoding="utf-8")
    (data_dir / "enabled_plugins").symlink_to(target)
    creds = pr.EngineCredentials(username="harness", password="pw")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.spawn_managed_process(
            _rabbitmq_process(),
            port=15003,
            data_dir=data_dir,
            credentials=creds,
            runner=lambda *a, **k: FakeHandle(),
            sync_run=_fake_sync_run,
        )

    assert excinfo.value.stage == "spawn"
    assert excinfo.value.code == "spawn_failed"
    assert target.read_text(encoding="utf-8") == "untouched"
    assert (data_dir / "enabled_plugins").is_symlink()


def test_spawn_managed_process_rabbitmq_refuses_symlinked_rabbitmq_conf(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "queue"
    data_dir.mkdir(parents=True)
    target = tmp_path / "outside.txt"
    target.write_text("untouched", encoding="utf-8")
    (data_dir / "rabbitmq.conf").symlink_to(target)
    creds = pr.EngineCredentials(username="harness", password="pw")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.spawn_managed_process(
            _rabbitmq_process(),
            port=15003,
            data_dir=data_dir,
            credentials=creds,
            runner=lambda *a, **k: FakeHandle(),
            sync_run=_fake_sync_run,
        )

    assert excinfo.value.stage == "spawn"
    assert excinfo.value.code == "spawn_failed"
    assert target.read_text(encoding="utf-8") == "untouched"
    assert (data_dir / "rabbitmq.conf").is_symlink()


@pytest.mark.parametrize("filename", ["enabled_plugins", "rabbitmq.conf"])
def test_spawn_managed_process_rabbitmq_refuses_hardlinked_config_files(
    tmp_path: Path, filename: str
) -> None:
    data_dir = tmp_path / "queue"
    data_dir.mkdir(parents=True)
    target = tmp_path / "outside.txt"
    target.write_text("untouched", encoding="utf-8")
    os.link(target, data_dir / filename)
    creds = pr.EngineCredentials(username="harness", password="pw")

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.spawn_managed_process(
            _rabbitmq_process(),
            port=15003,
            data_dir=data_dir,
            credentials=creds,
            runner=lambda *a, **k: FakeHandle(),
            sync_run=_fake_sync_run,
        )

    assert excinfo.value.stage == "spawn"
    assert excinfo.value.code == "spawn_failed"
    assert target.read_text(encoding="utf-8") == "untouched"


# --- Q2, p6-review-r3 (MAJOR): rabbitmq's mnesia data path must not depend on the node name -------


def test_rabbitmq_daemon_env_mnesia_dir_is_node_name_free(tmp_path: Path) -> None:
    """Q2, p6-review-r3 (MAJOR): the port-derived `RABBITMQ_NODENAME` must not leak into the mnesia
    DATA path — `RABBITMQ_MNESIA_DIR` is a fixed path under `data_dir`, independent of port/node
    name. R2, p6-review-r4: `RABBITMQ_MNESIA_BASE` stays set alongside it (rabbitmq derives OTHER
    paths — e.g. `RABBITMQ_PLUGINS_EXPAND_DIR` — from the base, not the dir), so every path-valued
    key the env names, `MNESIA_BASE` included, must still resolve under `data_dir`."""
    creds = pr.EngineCredentials(username="harness", password="pw")
    env = pr.rabbitmq_daemon_env(data_dir=tmp_path, port=15003, credentials=creds)
    assert env["RABBITMQ_MNESIA_DIR"] == str(tmp_path / "mnesia")
    assert (
        "15003" not in env["RABBITMQ_MNESIA_DIR"]
    )  # not derived from the port/node name.
    for key in ("RABBITMQ_MNESIA_DIR", "RABBITMQ_MNESIA_BASE", "RABBITMQ_LOG_BASE"):
        assert Path(env[key]).is_relative_to(tmp_path), (
            f"{key} escapes data_dir: {env[key]}"
        )


def test_rabbitmq_daemon_env_names_the_same_relative_mnesia_path_in_every_world(
    tmp_path: Path,
) -> None:
    """Q2, p6-review-r3 (MAJOR): world 0's bootstrap and world 1's restored instance boot on
    DIFFERENT ports (rabbitmq is never job-shared, §2b), yet both name `<their own data_dir>/
    mnesia` for `RABBITMQ_MNESIA_DIR` — the port/node name no longer changes which relative path
    the daemon looks under. This is necessary, not sufficient, for the copied baseline to actually
    load past world 0 — see p6-review-r4 R1 (mnesia's on-disk schema is still node-name-bound)."""
    manifest = _manifest_with_rabbitmq_store()
    envs: list[dict[str, str]] = []

    def runner(
        argv: list[str], *, cwd: Path, env: dict, log_path: Path, user=None, group=None
    ):
        envs.append(env)
        return FakeHandle()

    ctx = _spawn_context(
        manifest, bundle_dir=tmp_path, runner=runner, work_directory=tmp_path
    )
    freeze_result = pr.freeze_baseline(
        manifest, bundle_digest=manifest.digest, context=ctx
    )
    bootstrap_env = next(e for e in envs if "RABBITMQ_MNESIA_DIR" in e)

    envs.clear()
    pr._clone_or_reset_world(
        manifest,
        1,
        context=ctx,
        baseline=freeze_result.build_output,
        job_shared_handles=freeze_result.job_shared_handles,
        existing_handles={},
    )
    world1_env = next(e for e in envs if "RABBITMQ_MNESIA_DIR" in e)

    bootstrap_data_dir = tmp_path / "managed" / "queue"
    world1_data_dir = tmp_path / "worlds" / "w1" / "queue"
    assert bootstrap_env["RABBITMQ_MNESIA_DIR"] == str(bootstrap_data_dir / "mnesia")
    assert world1_env["RABBITMQ_MNESIA_DIR"] == str(world1_data_dir / "mnesia")
    # different ports still mean different node names (epmd registration) — only the DATA path,
    # not the identity, had to stop depending on it.
    assert world1_env["RABBITMQ_NODENAME"] != bootstrap_env["RABBITMQ_NODENAME"]


# --- N7, p6-review-r2 (MAJOR): rabbitmq readiness must probe BOTH listeners -----------------------


def test_wait_for_store_ready_probes_both_amqp_and_management_listeners_for_rabbitmq(
    tmp_path: Path,
) -> None:
    """N7, p6-review-r2: the AMQP listener comes up during CORE boot; the management plugin's HTTP
    listener comes up in the PLUGIN boot step that follows — the same B4 race, unfixed until now
    for the one engine whose seed/sentinel/canary statements all travel over the listener that was
    never probed."""
    manifest = _manifest_with_rabbitmq_store()
    process = next(p for p in manifest.processes if p.name == "queue")
    probed: list[tuple[Any, int, str | None]] = []

    def recording_prober(**kwargs: Any) -> bool:
        probed.append((kwargs["protocol"], kwargs["port"], kwargs.get("path")))
        return True

    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        prober=recording_prober,
        work_directory=tmp_path,
    )
    port = ctx.port_plan.port_for("queue", 0)
    pr._wait_for_store_ready(manifest, process, port=port, context=ctx)

    seen = {(protocol, p) for protocol, p, _ in probed}
    assert (pr.CapabilityProtocol.AMQP, port) in seen
    management_port = pr._rabbitmq_management_port(port)
    assert (CapabilityProtocol.HTTP, management_port) in seen
    http_paths = [
        path for protocol, _, path in probed if protocol is CapabilityProtocol.HTTP
    ]
    assert "/api/overview" in http_paths


# --- N11, p6-review-r2 (MAJOR): a dead job-shared engine must be respawned + every world resealed -


def test_reset_respawns_a_dead_job_shared_engine_and_reseals_every_tracked_world(
    tmp_path: Path,
) -> None:
    """N11, p6-review-r2 (MAJOR): a job-shared `template_database` engine (postgres, in
    `_manifest()`) that dies mid-job used to be carried forward as if healthy — every subsequent
    `reset()`/reconcile then raised `store_statement_failed` against a data directory sitting
    right there on disk. Respawned from that surviving data directory, then EVERY world this
    provider currently tracks (not just the one being reset) has its logical DB re-sealed from the
    template — `reset()` is only called for world 0 here; world 1's own reseal can only have come
    from the respawn's own multi-world loop.
    """
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    sql_spy = SqlSpy()
    provider = _sql_spy_provider(
        sql_runner=sql_spy, secrets_path=tmp_path / "secrets.json"
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )
    old_shared = provider._job_shared_handles["postgres"]
    old_shared.handle.terminated = (
        True  # simulate the shared postgres dying (e.g. OOM-killed).
    )
    sql_spy.calls.clear()

    asyncio.run(provider.reset(runtimes[0], work_directory=tmp_path))

    new_shared = provider._job_shared_handles["postgres"]
    assert new_shared is not old_shared  # respawned, not silently reused dead.
    statements = [statement for _, statement in sql_spy.calls]
    assert 'CREATE DATABASE "w0" TEMPLATE "alk_baseline_postgres"' in statements
    assert (
        'CREATE DATABASE "w1" TEMPLATE "alk_baseline_postgres"' in statements
    )  # never the
    # `reset()` TARGET — only reachable via the respawn's own reseal-every-tracked-world loop.
    assert runtimes[0].state is pr.RuntimeState.READY


def test_dead_job_shared_engine_respawn_failure_is_typed_naming_the_engine(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    old_shared = provider._job_shared_handles["postgres"]
    old_shared.handle.terminated = True

    def failing_runner(argv, *, cwd, env, log_path, user=None, group=None):
        raise OSError("no such device")

    provider._context = dc_replace(provider._context, runner=failing_runner)

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        asyncio.run(provider.reset(runtimes[0], work_directory=tmp_path))
    assert excinfo.value.code == "store_statement_failed"
    assert excinfo.value.process == "postgres"


# --- N12/N13, p6-review-r2 (MINOR): termination order, SIGINT for postgres, kill escalation -------


def test_close_terminates_in_reverse_topological_order(tmp_path: Path) -> None:
    """N12, p6-review-r2: dependency-first termination (`spawn_world`'s own insertion order) sends
    SIGTERM to a per-world engine while its own dependents may still hold open connections,
    guaranteeing the full escalation wait every time. Reversed so dependents (`agent`, `tools-api`)
    are torn down BEFORE the engine they depend on (`postgres`)."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    terminate_order: list[str] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        handle = FakeHandle()
        # The agent runs from its private copy, `worlds/w0/agent/runtime`.
        name = Path(cwd).parent.name if Path(cwd).name == "runtime" else Path(cwd).name

        def recording_terminate(
            _name: str = name, _handle: FakeHandle = handle
        ) -> None:
            terminate_order.append(_name)
            _handle.terminated = True

        handle.terminate = recording_terminate  # type: ignore[method-assign]
        return handle

    provider = _sql_spy_provider(runner=runner, secrets_path=tmp_path / "secrets.json")
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    terminate_order.clear()
    asyncio.run(provider.close(work_directory=tmp_path))
    per_world_order = [
        name for name in terminate_order if name in ("tools-api", "agent")
    ]
    assert per_world_order == ["agent", "tools-api"]


def test_close_prefers_sigint_over_sigterm_for_postgres(tmp_path: Path) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    interrupted: list[str] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        handle = FakeHandle()
        name = Path(cwd).name

        def recording_interrupt(
            _name: str = name, _handle: FakeHandle = handle
        ) -> None:
            interrupted.append(_name)
            _handle.interrupted = True
            _handle.terminated = True

        handle.interrupt = recording_interrupt  # type: ignore[method-assign]
        return handle

    provider = _sql_spy_provider(runner=runner, secrets_path=tmp_path / "secrets.json")
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    asyncio.run(provider.close(work_directory=tmp_path))
    assert (
        "postgres" in interrupted
    )  # SIGINT (fast shutdown), never SIGTERM, for postgres.


def test_terminate_and_wait_escalates_to_kill_when_the_process_ignores_terminate() -> (
    None
):
    """N13, p6-review-r2: `FakeHandle.wait` used to report the fake as exited the instant
    `terminate()` was called, so no test ever reached the `kill()` branch — M7's escalation half
    had zero coverage. A handle that ignores `terminate()`/`interrupt()` entirely (`wait()` only
    reports exited once `kill()` has actually run) forces the real escalation path."""

    class StubbornHandle:
        def __init__(self) -> None:
            self.terminated = False
            self.killed = False

        def is_running(self) -> bool:
            return not self.killed

        def captured_output(self) -> str:
            return ""

        def terminate(self) -> None:
            self.terminated = (
                True  # acknowledges the signal but does NOT actually exit.
            )

        def interrupt(self) -> None:
            self.terminated = True

        def wait(self, timeout: float) -> bool:
            return self.killed

        def kill(self) -> None:
            self.killed = True

    handle = StubbornHandle()
    pr._terminate_and_wait(handle, timeout=0.01)
    assert handle.terminated is True
    assert handle.killed is True  # escalation actually happened.
    assert handle.is_running() is False  # reaped.


def test_terminate_and_wait_logs_when_the_process_survives_even_kill(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """N13, p6-review-r2: the post-`kill()` `wait()` return used to be discarded — a child that
    STILL had not exited after SIGKILL (a wedged kernel wait, nothing left to escalate to) left no
    trace anywhere. Now logged."""

    class UnkillableHandle:
        def is_running(self) -> bool:
            return True

        def captured_output(self) -> str:
            return ""

        def terminate(self) -> None:
            pass

        def interrupt(self) -> None:
            pass

        def wait(self, timeout: float) -> bool:
            return False  # never reports exited, even after kill() below.

        def kill(self) -> None:
            pass

    with caplog.at_level("WARNING", logger="fi.alk.harness.process_runtime"):
        pr._terminate_and_wait(UnkillableHandle(), timeout=0.01)
    assert any(
        "did not exit even after kill" in record.message for record in caplog.records
    )


# --- N14, p6-review-r2 (MINOR): chmod before chown -------------------------------------------------


def test_spawn_managed_process_chmods_before_chowning_the_data_dir(
    tmp_path: Path,
    chown_path,
) -> None:
    """N14, p6-review-r2: `chmod` after `chown` cannot succeed once ownership has moved — `svc-
    control` still owns `data_dir` at chmod time and it is free; after chown, a non-root `svc-
    control` that can chown but not re-chmod a path it no longer owns would raise
    `PermissionError`. Pinned by recording the directory's OWN mode at the moment `chown` fires."""
    manifest = _manifest()
    postgres = manifest.processes[0]
    creds = pr.EngineCredentials(username="harness", password="pw")
    data_dir = tmp_path / "pg"
    mode_at_chown_time: list[int] = []

    def recording_chown(path: Path, uid: int, gid: int, *, dir_fd: int | None = None) -> None:
        if chown_path(path, dir_fd) == data_dir:
            mode_at_chown_time.append(data_dir.stat().st_mode & 0o777)

    pr.spawn_managed_process(
        postgres,
        port=14000,
        data_dir=data_dir,
        credentials=creds,
        runner=lambda *a, **k: FakeHandle(),
        sync_run=_fake_sync_run,
        user_resolver=_fake_user_resolver({"svc-data": (2222, 3333)}),
        chown=recording_chown,
    )
    assert mode_at_chown_time == [0o700]


# --- N16, p6-review-r2 (MINOR): terminate backends before dropping a world's shared logical DB ----


def test_drop_world_shared_databases_terminates_backends_before_dropping(
    tmp_path: Path,
) -> None:
    """N16, p6-review-r2: mirrors `_reset_template_database`'s own sibling call — a lingering
    backend connection on the world's logical DB otherwise blocks this DROP exactly the way it
    would block a reuse-time one, silently re-opening the space leak m4 closed."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    sql_spy = SqlSpy()
    provider = _sql_spy_provider(
        sql_runner=sql_spy, secrets_path=tmp_path / "secrets.json"
    )
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )
    sql_spy.calls.clear()
    provider._drop_world_shared_databases(1)
    statements = [statement for _, statement in sql_spy.calls]
    assert len(statements) == 2
    assert statements[0].startswith("SELECT pg_terminate_backend")
    assert statements[1] == 'DROP DATABASE IF EXISTS "w1"'


# --- healthy() port method (task 2c) ---------------------------------------------------------------


def test_provider_healthy_port_never_promotes_from_preparing_or_unhealthy(
    tmp_path: Path,
) -> None:
    """Task 2c / p6-review-r2: unlike the module-level `healthy()`, the PORT method must never
    promote from ANY state — not even `preparing`, which only `provision()`'s own poll (N2)
    promotes out of."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    runtime = runtimes[0]

    runtime.state = pr.RuntimeState.PREPARING
    ok = asyncio.run(provider.healthy(runtime, work_directory=tmp_path))
    assert ok is True
    assert runtime.state is pr.RuntimeState.PREPARING  # never promoted, even on a pass.

    runtime.state = pr.RuntimeState.UNHEALTHY
    ok = asyncio.run(provider.healthy(runtime, work_directory=tmp_path))
    assert ok is True
    assert runtime.state is pr.RuntimeState.UNHEALTHY  # still never promoted.


def test_provider_healthy_port_demotes_ready_to_unhealthy_on_a_failing_probe(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    runtime = runtimes[0]
    assert runtime.state is pr.RuntimeState.READY

    provider._prober = lambda **kwargs: False
    ok = asyncio.run(provider.healthy(runtime, work_directory=tmp_path))
    assert ok is False
    assert runtime.state is pr.RuntimeState.UNHEALTHY


def test_provider_healthy_port_demotes_both_the_providers_record_and_the_callers_object(
    tmp_path: Path,
) -> None:
    """After N1 these are the SAME object, but the port method must not silently rely on that —
    pinned by checking both references independently."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    runtime = runtimes[0]
    provider._prober = lambda **kwargs: False
    asyncio.run(provider.healthy(runtime, work_directory=tmp_path))
    assert runtime.state is pr.RuntimeState.UNHEALTHY
    assert provider._runtimes[0].state is pr.RuntimeState.UNHEALTHY
    assert (
        provider._runtimes[0] is runtime
    )  # N1: one object per world for the provider's life.


def test_provider_healthy_port_raises_typed_before_provision(tmp_path: Path) -> None:
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    fake_runtime = pr.EnvironmentRuntime(
        runtime_id="x",
        world_index=0,
        bundle_digest="sha256:" + "0" * 64,
        state=pr.RuntimeState.PREPARING,
    )
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        asyncio.run(provider.healthy(fake_runtime, work_directory=tmp_path))
    assert excinfo.value.code == "internal_invariant_violated"


# --- voice dispatch identity on runtime metadata ---------------------------------------------


def test_spawn_source_process_carries_rendered_dispatch_agent_name(
    tmp_path: Path,
) -> None:
    """The dial identity exists only in the rendered per-world env; the handle must carry the
    RESOLVED value (world index substituted), and carry None when the process declares none."""
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    plan = _solo_port_plan("svc")

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        return FakeHandle()

    with_name = pr.spawn_source_process(
        _source_process(environment={"LIVEKIT_AGENT_NAME": "agent-w{{WORLD_INDEX}}"}),
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / "w2" / "svc",
        world_index=2,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert with_name.dispatch_agent_name == "agent-w2"

    without = pr.spawn_source_process(
        _source_process(environment={}),
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / "w0" / "svc",
        world_index=0,
        port_plan=plan,
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert without.dispatch_agent_name is None


def test_spawn_source_process_dispatches_to_effective_injected_agent_name(
    tmp_path: Path,
) -> None:
    """A target override must update both the worker env and the simulator dispatch identity."""
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured.update(env)
        return FakeHandle()

    process = _source_process(
        environment={"LIVEKIT_AGENT_NAME": "generated-w{{WORLD_INDEX}}"},
        secret_purposes=[SecretPurpose.TARGET_PROVIDER],
    )
    spawned = pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=tmp_path / "worlds" / "w0" / "svc",
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={"LIVEKIT_AGENT_NAME": "customer-agent"},
        secret_purposes={"LIVEKIT_AGENT_NAME": "target_provider"},
        runner=fake_runner,
    )

    assert captured["LIVEKIT_AGENT_NAME"] == "customer-agent"
    assert spawned.dispatch_agent_name == "customer-agent"


def test_spawn_source_process_injects_child_safe_livekit_tool_trace(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured.update(argv=argv, env=env)
        return FakeHandle()

    process = _source_process(
        environment={"HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl"}
    ).model_copy(update={"run_command": [".venv/bin/python", "agent.py", "start"]})
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert captured["argv"] == [".venv/bin/python", "agent.py", "start"]
    assert captured["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(world_dir)
    assert "ALK_HARNESS_ORIGINAL_ARGV" not in captured["env"]
    assert (world_dir / "sitecustomize.py").is_file()

    # A world reset spawns the process again in the same agent-owned scratch directory. The
    # immutable hook must be reused rather than rewritten.
    (world_dir / "sitecustomize.py").chmod(0o444)
    world_dir.chmod(0o555)
    try:
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=world_dir,
            world_index=0,
            port_plan=_solo_port_plan("svc"),
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=fake_runner,
        )
    finally:
        world_dir.chmod(0o755)


def test_spawn_source_process_injects_sitecustomize_for_worker_isolation_alone(
    tmp_path: Path,
) -> None:
    # The sitecustomize hook carries two independent responsibilities (tool tracing,
    # LiveKit worker isolation) behind one file. A job that wants isolation but not tracing
    # must still get the hook written and first on PYTHONPATH -- it must not be a side
    # effect of HARNESS_TOOL_TRACE alone.
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured.update(argv=argv, env=env)
        return FakeHandle()

    process = _source_process(
        environment={"FI_WORKER_HEALTH_PORT": "{{PORT_svc}}"}
    ).model_copy(update={"run_command": [".venv/bin/python", "agent.py", "start"]})
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert captured["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(world_dir)
    assert (world_dir / "sitecustomize.py").is_file()

    # Mirrors the tool-trace reuse test above: a world reset spawns the process again in the
    # same agent-owned scratch directory, and the isolation-only branch must reuse the
    # immutable hook rather than trying (and failing) to rewrite a 0444 file after ownership
    # has already moved from svc-control to svc-agent.
    (world_dir / "sitecustomize.py").chmod(0o444)
    world_dir.chmod(0o555)
    try:
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=world_dir,
            world_index=0,
            port_plan=_solo_port_plan("svc"),
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=fake_runner,
        )
    finally:
        world_dir.chmod(0o755)
    assert (world_dir / "sitecustomize.py").is_file()


def test_spawn_source_process_injects_sitecustomize_for_the_openai_agents_mark_alone(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured.update(argv=argv, env=env)
        return FakeHandle()

    process = _source_process(
        environment={"ALK_OPENAI_AGENTS_CHAT_COMPLETIONS": "1"}
    ).model_copy(update={"run_command": [".venv/bin/python", "agent.py"]})
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert captured["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(world_dir)
    assert (world_dir / "sitecustomize.py").read_bytes() == _LIVEKIT_HOOK.read_bytes()


def test_spawn_source_process_injects_sitecustomize_for_livekit_agent_name_alone(
    tmp_path: Path,
) -> None:
    build_dir = tmp_path / "build" / "svc"
    build_dir.mkdir(parents=True)
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured.update(argv=argv, env=env)
        return FakeHandle()

    process = _source_process(
        environment={"LIVEKIT_AGENT_NAME": "agent-w{{WORLD_INDEX}}"}
    ).model_copy(update={"run_command": [".venv/bin/python", "agent.py", "start"]})
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=fake_runner,
    )
    assert captured["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(world_dir)
    assert (world_dir / "sitecustomize.py").read_bytes() == _LIVEKIT_HOOK.read_bytes()


def test_dispatch_metadata_sets_the_key_only_for_exactly_one_distinct_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Zero agents -> absent (the call runner's typed pre-dial failure owns that outcome);
    one distinct name (even from several handles) -> set; conflicting names -> absent, and
    loudly, because the pre-dial message cannot say WHY the key is missing."""

    def handle(name: str | None) -> pr.SpawnedWorldProcess:
        return pr.SpawnedWorldProcess(
            process_name="p",
            handle=FakeHandle(),
            port=1,
            world_index=0,
            dispatch_agent_name=name,
        )

    assert pr._dispatch_metadata({}) == {}
    assert pr._dispatch_metadata({"a": handle(None)}) == {}
    assert pr._dispatch_metadata({"a": handle("agent-w0")}) == {
        "livekit_agent_name": "agent-w0"
    }
    assert pr._dispatch_metadata(
        {"a": handle("agent-w0"), "b": handle("agent-w0")}
    ) == {"livekit_agent_name": "agent-w0"}
    with caplog.at_level("WARNING"):
        assert (
            pr._dispatch_metadata({"a": handle("agent-w0"), "b": handle("other")}) == {}
        )
    assert any(
        "distinct LIVEKIT_AGENT_NAME" in record.message for record in caplog.records
    )


def test_provision_surfaces_dispatch_identity_on_runtime_metadata(
    tmp_path: Path,
) -> None:
    """End to end through provision(): a bundle whose agent process declares LIVEKIT_AGENT_NAME
    lands the per-world RESOLVED value on runtime.metadata, which is exactly where the call
    runner reads its dial identity."""

    def add_dispatch_env(body: dict[str, Any]) -> dict[str, Any]:
        for process in body["processes"]:
            if process["name"] == "agent":
                process["environment"]["LIVEKIT_AGENT_NAME"] = "agent-w{{WORLD_INDEX}}"
        return body

    manifest = _manifest(add_dispatch_env)
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )
    assert [runtime.metadata for runtime in runtimes] == [
        {"livekit_agent_name": "agent-w0"},
        {"livekit_agent_name": "agent-w1"},
    ]


def test_provision_gives_each_attempt_its_own_dispatch_name(tmp_path: Path) -> None:
    """A retry of the same job must register a different LiveKit agent name than the attempt it
    supersedes, whose sandbox may still be running."""

    def add_dispatch_env(body: dict[str, Any]) -> dict[str, Any]:
        for process in body["processes"]:
            if process["name"] == "agent":
                process["environment"]["LIVEKIT_AGENT_NAME"] = (
                    "agent-{{JOB_ID}}-w{{WORLD_INDEX}}"
                )
        return body

    names = []
    for attempt in ("attempt-aaaa", "attempt-bbbb"):
        work = tmp_path / attempt
        work.mkdir()
        (work / "job.json").write_text('{"job_id": "job-123"}', encoding="utf-8")
        source, bundle_dir = _provision_dirs(work)
        provider = _sql_spy_provider(
            secrets_path=work / "secrets.json", provider_attempt_id=attempt
        )
        runtimes = asyncio.run(
            provider.provision(
                _manifest(add_dispatch_env),
                source=source,
                bundle_dir=bundle_dir,
                work_directory=work,
                instances=1,
                require_declared_user=False,
            )
        )
        names.append(runtimes[0].metadata["livekit_agent_name"])
    assert names[0] != names[1]
    assert all(name.startswith("agent-job-123-") for name in names)


# ============================================================================================
# Track B-prov: C1 consumability + C2 admission / scan / partial-failure / freeze
# ============================================================================================


def _consumable_manifest(
    *, fixed_port: int = 8080, consumable: bool = True
) -> EnvironmentBundleV2:
    """The shared `_manifest()` with `tools-api` given a (by default consumable) fixed_port."""

    def mutate(body: dict[str, Any]) -> dict[str, Any]:
        body["processes"][1] = {
            **body["processes"][1],
            "fixed_port": fixed_port,
            "fixed_port_consumable": consumable,
        }
        return body

    return _manifest(mutate)


# --- item 1: plan_ports consumability (pure) -------------------------------------------------


def test_plan_ports_consumable_at_w_gt_1_allocates_formula_ports_excluding_declared() -> (
    None
):
    manifest = _consumable_manifest(fixed_port=8080)
    plan = pr.plan_ports(manifest, instances=4)
    assert plan.effective_instances == 4
    assert plan.degraded_reason is None
    for world_index in range(4):
        port = plan.port_for("tools-api", world_index)
        assert port != 8080  # declared value EXCLUDED at W>1.
        assert port in range(15000, 15800)  # a per-world formula band port.
    # every world, world 0 included, gets its OWN allocated port.
    assert len({plan.port_for("tools-api", w) for w in range(4)}) == 4


def test_plan_ports_consumable_at_w1_honors_the_declared_port() -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    plan = pr.plan_ports(manifest, instances=1)
    assert plan.effective_instances == 1
    assert (
        plan.port_for("tools-api", 0) == 8080
    )  # honored exactly, plan-time W=1 carve-out.


def test_plan_ports_non_consumable_fixed_port_still_forces_effective_one() -> None:
    manifest = _consumable_manifest(fixed_port=8080, consumable=False)
    plan = pr.plan_ports(manifest, instances=4)
    assert plan.effective_instances == 1
    assert plan.degraded_reason == "fixed_port"
    assert plan.port_for("tools-api", 0) == 8080


def test_plan_ports_mixed_bundle_lands_at_effective_one_and_honors_consumable() -> None:
    """A code-fixed sibling forces effective 1; the consumability iff-rule then keys on the
    EFFECTIVE count (=1) and the consumable declaration IS honored (D15)."""

    def mutate(body: dict[str, Any]) -> dict[str, Any]:
        # tools-api consumable @8080; agent code-fixed @9000 (forces effective 1).
        body["processes"][1] = {
            **body["processes"][1],
            "fixed_port": 8080,
            "fixed_port_consumable": True,
        }
        body["processes"][2] = {
            **body["processes"][2],
            "fixed_port": 9000,
            "fixed_port_consumable": False,
        }
        return body

    manifest = _manifest(mutate)
    plan = pr.plan_ports(manifest, instances=4)
    assert plan.effective_instances == 1
    assert plan.degraded_reason == "fixed_port"
    assert plan.port_for("tools-api", 0) == 8080  # consumable honored at effective 1.
    assert plan.port_for("agent", 0) == 9000


# --- item 3: admission math (pure) -----------------------------------------------------------


def test_admit_parallelism_clamps_on_observed_cpu() -> None:
    # cpu_fit = floor((2.1 - 0.5) / (0.6 + 0.2)) = floor(2.0) = 2
    assert (
        pr.admit_parallelism(
            4,
            cpu_observed=2.1,
            mem_observed_gib=64.0,
            cpu_declared=None,
            mem_declared_gib=None,
        )
        == 2
    )


def test_admit_parallelism_falls_back_to_declared_per_dimension() -> None:
    # The declared bound is used when observation fails.
    assert (
        pr.admit_parallelism(
            4,
            cpu_observed=None,
            mem_observed_gib=8.0,
            cpu_declared=1.4,
            mem_declared_gib=None,
        )
        == 1
    )


def test_admit_parallelism_unknown_capacity_fails_closed() -> None:
    with pytest.raises(pr.ProcessRuntimeError, match="resource_capacity_unknown"):
        pr.admit_parallelism(
            4,
            cpu_observed=None,
            mem_observed_gib=None,
            cpu_declared=None,
            mem_declared_gib=None,
        )


def test_admit_parallelism_refuses_zero_capacity_and_never_exceeds_requested() -> None:
    with pytest.raises(pr.ProcessRuntimeError, match="resource_capacity_unavailable"):
        pr.admit_parallelism(
            4,
            cpu_observed=0.1,
            mem_observed_gib=0.1,
            cpu_declared=None,
            mem_declared_gib=None,
        )
    assert (
        pr.admit_parallelism(
            2,
            cpu_observed=64.0,
            mem_observed_gib=256.0,
            cpu_declared=None,
            mem_declared_gib=None,
        )
        == 2
    )


# --- cgroup-v2 delegated-subtree observation (pure) ------------------------------------------


def _fake_cgroup_v2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rel: str | None,
    root_files: dict[str, str],
    subtree_files: dict[str, str],
) -> None:
    """Wire `pr`'s cgroup-v2 roots at a faked unified hierarchy: `/proc/self/cgroup` carries the
    `0::<rel>` line (or is absent when `rel is None`), `root_files` land at the hierarchy root and
    `subtree_files` in the delegated `<rel>` subtree."""
    root = tmp_path / "cgroup"
    root.mkdir(parents=True, exist_ok=True)
    for name, text in root_files.items():
        (root / name).write_text(text, encoding="utf-8")
    if rel is not None:
        subtree = root / rel.lstrip("/")
        subtree.mkdir(parents=True, exist_ok=True)
        for name, text in subtree_files.items():
            (subtree / name).write_text(text, encoding="utf-8")
        proc = tmp_path / "proc_self_cgroup"
        proc.write_text(f"0::/{rel.lstrip('/')}\n", encoding="utf-8")
    else:
        proc = tmp_path / "absent_proc_self_cgroup"  # never created.
    monkeypatch.setattr(pr, "_CGROUP_V2_ROOT", root)
    monkeypatch.setattr(pr, "_PROC_SELF_CGROUP", proc)


def test_cgroup_cpu_quota_reads_the_delegated_subtree_not_the_looser_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Root advertises 8 vCPU (host/parent); the sandbox's delegated subtree binds it to 2.
    _fake_cgroup_v2(
        tmp_path,
        monkeypatch,
        rel="sandbox/job",
        root_files={"cpu.max": "800000 100000"},
        subtree_files={"cpu.max": "200000 100000"},
    )
    assert pr._cgroup_cpu_quota() == 2.0  # delegated wins; never the looser 8.0.


def test_cgroup_memory_limit_reads_the_delegated_subtree_not_the_looser_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_cgroup_v2(
        tmp_path,
        monkeypatch,
        rel="sandbox/job",
        root_files={"memory.max": str(8 * 1024**3)},  # 8 GiB at the root.
        subtree_files={"memory.max": str(2 * 1024**3)},  # 2 GiB delegated.
    )
    assert pr._cgroup_memory_limit_gib() == 2.0


def test_cgroup_cpu_quota_falls_back_to_root_when_proc_self_cgroup_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No readable /proc/self/cgroup -> the resolver falls back to the hierarchy-root file.
    _fake_cgroup_v2(
        tmp_path,
        monkeypatch,
        rel=None,
        root_files={"cpu.max": "400000 100000"},
        subtree_files={},
    )
    assert pr._cgroup_cpu_quota() == 4.0


def test_cgroup_cpu_quota_unbounded_delegated_max_is_unbounded_not_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A readable delegated `max` (unbounded) is authoritative — it must NOT re-read the root's
    # looser bound.
    _fake_cgroup_v2(
        tmp_path,
        monkeypatch,
        rel="sandbox/job",
        root_files={"cpu.max": "200000 100000"},
        subtree_files={"cpu.max": "max"},
    )
    assert pr._cgroup_cpu_quota() is None


# --- item 2: pre-plan scan (pure) ------------------------------------------------------------


def test_scan_loopback_ports_finds_all_three_forms() -> None:
    found = pr.scan_loopback_ports(
        {
            "A": "http://localhost:8080/x",
            "B": "127.0.0.1:9000",
            "C": "http://[::1]:7000",
            "D": "https://example.com:443",  # not loopback.
        }
    )
    assert found == {"A": {8080}, "B": {9000}, "C": {7000}}


# --- C1 §4 bind-error attribution (pure) -----------------------------------------------------


def test_parse_bind_error_port_reads_the_errored_port() -> None:
    assert (
        pr.parse_bind_error_port(
            "OSError: [Errno 48] Address already in use: 0.0.0.0:8081"
        )
        == 8081
    )
    assert pr.parse_bind_error_port("started_check timed out") is None


def test_attribute_declared_port_by_consumable_process_is_terminal() -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    plan = pr.plan_ports(manifest, instances=2)
    reason = pr.attribute_world_start_failure(
        process_name="tools-api",
        log_tail="[Errno 48] Address already in use: 127.0.0.1:8080",
        manifest=manifest,
        port_plan=plan,
        knob_bearing=False,
    )
    assert reason == "port_not_consumable"


def test_attribute_formula_port_collision_is_stale_squat_graceful() -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    plan = pr.plan_ports(manifest, instances=2)
    squatted = plan.port_for("tools-api", 1)  # a live formula port.
    reason = pr.attribute_world_start_failure(
        process_name="tools-api",
        log_tail=f"[Errno 48] Address already in use: 127.0.0.1:{squatted}",
        manifest=manifest,
        port_plan=plan,
        knob_bearing=False,
    )
    assert reason == "world_start_failed"


def test_attribute_default_port_by_knob_bearing_worker_is_terminal() -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=2)
    reason = pr.attribute_world_start_failure(
        process_name="agent",
        log_tail="[Errno 48] Address already in use: 0.0.0.0:8081",
        manifest=manifest,
        port_plan=plan,
        knob_bearing=True,
    )
    assert reason == "port_not_consumable"


def test_attribute_no_bind_evidence_knob_bearing_is_conformance_gate_failed() -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=2)
    reason = pr.attribute_world_start_failure(
        process_name="agent",
        log_tail="worker crashed for an unrelated reason",
        manifest=manifest,
        port_plan=plan,
        knob_bearing=True,
    )
    assert reason == "conformance_gate_failed"


# --- C1 §4 arm 4 ownership guard (the consumable-declared OWNER of the port) ------------------


def test_attribute_consumable_owner_colliding_on_its_own_port_is_terminal() -> None:
    """(a) the consumable owner binding its OWN declared port at world 1 is the arm-4 defect."""
    manifest = _consumable_manifest(fixed_port=8080)  # tools-api owns consumable 8080.
    plan = pr.plan_ports(manifest, instances=2)
    reason = pr.attribute_world_start_failure(
        process_name="tools-api",  # the owner.
        log_tail="[Errno 48] Address already in use: 127.0.0.1:8080",
        manifest=manifest,
        port_plan=plan,
        knob_bearing=False,
    )
    assert reason == "port_not_consumable"


def test_attribute_non_owner_on_a_consumable_port_is_not_terminal() -> None:
    """(b) a NON-owner (agent) colliding on tools-api's declared consumable port is NOT the
    arm-4 defect — it falls through to the declared-port graceful arm (world_start_failed)."""
    manifest = _consumable_manifest(
        fixed_port=8080
    )  # tools-api owns 8080, agent does not.
    plan = pr.plan_ports(manifest, instances=2)
    reason = pr.attribute_world_start_failure(
        process_name="agent",  # NOT the owner of 8080.
        log_tail="[Errno 48] Address already in use: 127.0.0.1:8080",
        manifest=manifest,
        port_plan=plan,
        knob_bearing=False,
    )
    assert reason == "world_start_failed"


def test_attribute_unrecoverable_none_process_on_consumable_port_is_not_terminal() -> (
    None
):
    """(c) an unrecoverable failure (process_name is None) on a declared consumable port never
    fires the terminal arm — `.get() == None` is False — and falls through gracefully."""
    manifest = _consumable_manifest(fixed_port=8080)
    plan = pr.plan_ports(manifest, instances=2)
    reason = pr.attribute_world_start_failure(
        process_name=None,  # unrecoverable — no owning process to blame.
        log_tail="[Errno 48] Address already in use: 127.0.0.1:8080",
        manifest=manifest,
        port_plan=plan,
        knob_bearing=False,
    )
    assert reason != "port_not_consumable"
    assert reason == "world_start_failed"


# --- integration: admission clamp (item 3) ---------------------------------------------------


def test_provision_admission_clamps_to_one_and_records_resource_limited(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        cpu_observer=lambda: 1.4,
        mem_observer=lambda: 64.0,
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in runtimes] == [0]
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["requested_parallelism"] == 4
    assert build["effective_parallelism"] == 1
    assert build["degrade_reason"] == "resource_limited"
    assert build["degrade_events"] == [
        {"reason": "resource_limited", "from_w": 4, "to_w": 1}
    ]


def test_provision_admission_falls_back_to_declared_when_observed_read_raises(
    tmp_path: Path,
) -> None:
    (tmp_path / "job.json").write_text(
        json.dumps({"job_id": "j", "runtime": {"cpu_units": 1.4, "memory_mb": 64000}})
    )
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)

    def boom() -> float | None:
        raise OSError("cgroup read blew up")

    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        cpu_observer=boom,  # falls back to the declared CPU bound.
        mem_observer=lambda: None,  # memory declared 64GiB is generous; cpu binds.
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in runtimes] == [0]
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["degrade_reason"] == "resource_limited"


def test_provision_no_observed_no_declared_refuses_execution(tmp_path: Path) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        cpu_observer=lambda: None,
        mem_observer=lambda: None,
    )
    with pytest.raises(pr.ProcessRuntimeError, match="resource_capacity_unknown"):
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=3,
                require_declared_user=False,
            )
        )


# --- integration: pre-plan scan (item 2) -----------------------------------------------------


def _no_clamp(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        cpu_observer=lambda: 64.0,
        mem_observer=lambda: 64.0,
        listener_probe=lambda port: False,
    )
    base.update(overrides)
    return base


def test_provision_scan_degrade_tier_declared_port_degrades_to_one(
    tmp_path: Path,
) -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"LIVEKIT_API_KEY": "http://localhost:8080/tools"})
    )
    provider = _sql_spy_provider(
        secrets_path=secrets_path,
        secret_purpose_map={"LIVEKIT_API_KEY": "target_provider"},
        **_no_clamp(),
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in runtimes] == [0]
    # plan-time W=1 carve-out: the declared port is honored again.
    assert runtimes[0].endpoints["tools"].address == "http://localhost:8080"
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["degrade_events"] == [
        {"reason": "literal_local_endpoint", "from_w": 4, "to_w": 1}
    ]


def test_provision_scan_warn_tier_non_declared_port_runs_at_requested_w(
    tmp_path: Path,
) -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"LIVEKIT_API_KEY": "http://localhost:18090"}))
    provider = _sql_spy_provider(
        secrets_path=secrets_path,
        secret_purpose_map={"LIVEKIT_API_KEY": "target_provider"},
        **_no_clamp(),
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in runtimes] == [0, 1, 2, 3]
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["degrade_events"] == []  # warn tier never degrades.


def test_provision_scan_skipped_at_w1(tmp_path: Path) -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"LIVEKIT_API_KEY": "http://localhost:8080"}))
    provider = _sql_spy_provider(
        secrets_path=secrets_path,
        secret_purpose_map={"LIVEKIT_API_KEY": "target_provider"},
        **_no_clamp(),
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in runtimes] == [0]
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["degrade_events"] == []  # no scan at ceiling 1.


def test_provision_per_ref_resolution_gap_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "job_id": "j",
                "agent": {
                    "secret_refs": {
                        "LIVEKIT_API_KEY": {
                            "manager": "platform-vault",
                            "key": "k",
                            "version": "1",
                            "purpose": "target_provider",
                        }
                    }
                },
            }
        )
    )
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    # secrets.json absent -> the declared ref has no value -> typed job failure, fail closed.
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json", **_no_clamp())
    with pytest.raises(pr.ProcessRuntimeError):
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=2,
                require_declared_user=False,
            )
        )


# --- integration: partial world-start failure (item 4) ---------------------------------------


def _inject_world_failure(
    provider: pr.ProcessRuntimeProvider,
    fail_index: int,
    *,
    process: str,
    log: str,
) -> None:
    """Wrap `_ensure_world` so a chosen world index raises a typed failure carrying a partial
    handle whose captured log is `log` (the bind-error evidence attribution reads)."""
    original = provider._ensure_world

    def wrapped(world_index: int) -> None:
        if world_index == fail_index:
            exc = pr.ProcessRuntimeError(
                "spawn", "spawn_failed", "world build failed", process=process
            )
            handle = FakeHandle(output=log)
            exc.partial_handles = {  # type: ignore[attr-defined]
                process: pr.SpawnedWorldProcess(
                    process_name=process,
                    handle=handle,
                    port=0,
                    world_index=world_index,
                )
            }
            raise exc
        return original(world_index)

    provider._ensure_world = wrapped  # type: ignore[method-assign]


def test_provision_main_loop_partial_failure_continues_on_prefix(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json", **_no_clamp())
    _inject_world_failure(provider, 2, process="agent", log="boom (no bind error)")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in runtimes] == [
        0,
        1,
    ]  # contiguous prefix, no renumbering.
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["effective_parallelism"] == 2
    assert build["degrade_events"] == [
        {"reason": "world_start_failed", "from_w": 4, "to_w": 2}
    ]


def test_provision_world_zero_failure_on_first_build_is_a_job_failure(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json", **_no_clamp())
    _inject_world_failure(provider, 0, process="agent", log="boom")
    with pytest.raises(pr.ProcessRuntimeError):
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=2,
                require_declared_user=False,
            )
        )
    # E=0 is unrepresentable — no degrade event was written.
    build_path = tmp_path / "artifacts" / "build.json"
    if build_path.exists():
        build = json.loads(build_path.read_text())
        assert build.get("degrade_events", []) == []


# --- integration: port_not_consumable terminal vs world_start_failed (item 5) ----------------


def test_provision_gate_branch_declared_port_bind_by_consumable_heals_onto_one_world(
    tmp_path: Path,
) -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json", **_no_clamp())
    _inject_world_failure(
        provider,
        1,
        process="tools-api",
        log="[Errno 48] Address already in use: 127.0.0.1:8080",
    )
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["effective_parallelism"] == 1
    assert [event["reason"] for event in build["degrade_events"]] == ["world_start_failed"]


def test_provision_gate_branch_formula_squat_is_graceful_world_start_failed(
    tmp_path: Path,
) -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json", **_no_clamp())
    squatted = pr.plan_ports(manifest, instances=2).port_for("tools-api", 1)
    _inject_world_failure(
        provider,
        1,
        process="tools-api",
        log=f"[Errno 48] Address already in use: 127.0.0.1:{squatted}",
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in runtimes] == [0]  # graceful degrade to 1.
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["degrade_events"] == [
        {"reason": "world_start_failed", "from_w": 2, "to_w": 1}
    ]


def test_provision_gate_listener_check_finds_declared_listener_heals_onto_one_world(
    tmp_path: Path,
) -> None:
    manifest = _consumable_manifest(fixed_port=8080)
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        cpu_observer=lambda: 64.0,
        mem_observer=lambda: 64.0,
        listener_probe=lambda port: port == 8080,  # a lying consumable left 8080 bound.
    )
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["effective_parallelism"] == 1
    assert [event["reason"] for event in build["degrade_events"]] == ["world_start_failed"]


def test_port_not_consumable_is_in_the_section_2f_table_with_agent_domain() -> None:
    # D28: `port_not_consumable` must live inside §2f's closed code table so the outbound
    # `_section_2f_code` passthrough (hosted_entrypoint) ships the actionable terminal code intact
    # instead of clamping it to `spawn_failed`. Its fallback domain matches the AGENT that
    # `_raise_port_not_consumable` carries directly.
    assert pr.SECTION_2F_DOMAIN["port_not_consumable"] is FailureDomain.AGENT


def test_raise_port_not_consumable_knob_bearing_wording() -> None:
    # A knob-bearing (LiveKit worker) failure must point at the isolation hook and worker
    # log, and must NOT use the generic "rewritten port env" wording -- the two causes are
    # unrelated (a stuck sitecustomize hook vs. a consumable process not honoring its own
    # rewritten $PORT env), and swapping the wordings would send an operator chasing the
    # wrong process.
    provider = _sql_spy_provider()
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        provider._raise_port_not_consumable("agent", knob_bearing=True)
    message = str(excinfo.value)
    assert "worker-isolation hook" in message
    assert "check the worker log" in message
    assert "rewritten port" not in message


def test_raise_port_not_consumable_generic_wording() -> None:
    # The non-knob-bearing case (a `fixed_port_consumable` process, e.g. tools-api, or the
    # declared-port listener check that never has a process name) must use the generic
    # rewritten-port wording, and must NOT claim anything about a LiveKit worker or its
    # isolation hook -- that would be false for this cause.
    provider = _sql_spy_provider()
    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        provider._raise_port_not_consumable("tools-api")
    message = str(excinfo.value)
    assert "rewritten port" in message
    assert "worker-isolation hook" not in message
    assert "check the worker log" not in message


# --- integration: per-build-identity freeze (item 6) -----------------------------------------


def test_provision_reconcile_carries_the_first_port_plan_forward(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json", **_no_clamp())
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=3,
            require_declared_user=False,
        )
    )
    frozen = provider._frozen_port_plan
    # A reconcile call passing a DIFFERENT instances must NOT re-plan.
    asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=1,
            require_declared_user=False,
        )
    )
    assert provider._context.port_plan is frozen
    assert provider._context.port_plan.effective_instances == 3


def test_provision_digest_rebuild_carries_ledger_forward_and_reclassifies_ports(
    tmp_path: Path,
) -> None:
    # First build (W=4): a warn-tier secret whose port is NOT declared -> retained, no degrade.
    manifest_a = _manifest()
    manifest_b = _consumable_manifest(
        fixed_port=18090
    )  # NEWLY declares the retained port.
    manifest_b = _manifest(
        lambda body: {
            **body,
            "processes": [
                body["processes"][0],
                {
                    **body["processes"][1],
                    "fixed_port": 18090,
                    "fixed_port_consumable": True,
                },
                body["processes"][2],
            ],
            "digest": "sha256:" + "9" * 64,
        }
    )
    source, bundle_dir = _provision_dirs(tmp_path)
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(json.dumps({"LIVEKIT_API_KEY": "http://localhost:18090"}))
    provider = _sql_spy_provider(
        secrets_path=secrets_path,
        secret_purpose_map={"LIVEKIT_API_KEY": "target_provider"},
        **_no_clamp(),
    )
    first = asyncio.run(
        provider.provision(
            manifest_a,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in first] == [0, 1, 2, 3]  # warn tier: runs at 4.
    assert 18090 in provider._retained_scan_ports

    # Digest rebuild: the new manifest NEWLY declares 18090 -> reclassify -> degrade to 1.
    second = asyncio.run(
        provider.provision(
            manifest_b,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in second] == [0]
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert {"reason": "literal_local_endpoint", "from_w": 4, "to_w": 1} in build[
        "degrade_events"
    ]


def test_provision_digest_rebuild_fresh_admission_above_ceiling_appends_no_resource_limited(
    tmp_path: Path,
) -> None:
    """C2 §6 strictly-decreasing `to_w` invariant across a rebuild: a fresh admission that only
    equals/exceeds the CARRIED ceiling must not append a `resource_limited` entry AFTER an
    existing lower `world_start_failed` entry (which would land a higher `to_w` later in the
    ledger). Stage 1 clamps to the carried ceiling BEFORE attributing resource_limited."""
    manifest_a = _manifest()
    manifest_b = _manifest(lambda body: {**body, "digest": "sha256:" + "9" * 64})
    source, bundle_dir = _provision_dirs(tmp_path)
    cpu_box: dict[str, float | None] = {"value": 64.0}
    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        cpu_observer=lambda: cpu_box["value"],
        mem_observer=lambda: 64.0,
        listener_probe=lambda port: False,
    )
    # First build (W=4): admission does not clamp; world 2 dies -> world_start_failed 4->2.
    _inject_world_failure(provider, 2, process="agent", log="boom (no bind error)")
    first = asyncio.run(
        provider.provision(
            manifest_a,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in first] == [0, 1]
    assert provider._effective_ceiling == 2

    # Digest rebuild: fresh admission = 3 (cpu_fit floor((3.1-0.5)/0.8)=3) EXCEEDS the carried
    # ceiling of 2, so the min-clamp yields 2 (no further reduction) and NO resource_limited is
    # recorded. The carried world_start_failed entry stays the sole, ordered entry.
    cpu_box["value"] = 3.1
    second = asyncio.run(
        provider.provision(
            manifest_b,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in second] == [0, 1]
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["degrade_events"] == [
        {"reason": "world_start_failed", "from_w": 4, "to_w": 2}
    ]  # no resource_limited appended; order + strictly-decreasing to_w preserved.


# --- integration: spawn-time override warning (item 8) ---------------------------------------


@pytest.mark.parametrize("guarded_key", pr._SPAWN_GUARDED_KEYS)
def test_spawn_time_override_warning_fires_when_secret_overrides_a_guarded_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, guarded_key: str
) -> None:
    process = _source_process(
        name="agent",
        environment={guarded_key: "rendered-value"},
        secret_purposes=["target_provider"],
    )
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    with caplog.at_level("WARNING"):
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=tmp_path / "w0",
            world_index=0,
            port_plan=_solo_port_plan("agent"),
            configuration_addresses={},
            secret_values={guarded_key: "injected-secret-value"},
            secret_purposes={guarded_key: "target_provider"},
            runner=lambda *a, **k: FakeHandle(),
            require_declared_user=False,
        )
    assert any(guarded_key in r.message for r in caplog.records)
    # the values themselves must never be logged.
    assert all("injected-secret-value" not in r.message for r in caplog.records)


@pytest.mark.parametrize("guarded_key", pr._SPAWN_GUARDED_KEYS)
def test_spawn_time_override_warning_silent_when_no_rendered_value(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, guarded_key: str
) -> None:
    process = _source_process(
        name="agent", environment={}, secret_purposes=["target_provider"]
    )  # no rendered guarded key.
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    with caplog.at_level("WARNING"):
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=tmp_path / "w0",
            world_index=0,
            port_plan=_solo_port_plan("agent"),
            configuration_addresses={},
            secret_values={guarded_key: "injected-secret-value"},
            secret_purposes={guarded_key: "target_provider"},
            runner=lambda *a, **k: FakeHandle(),
            require_declared_user=False,
        )
    assert not any(guarded_key in r.message for r in caplog.records)


def test_spawn_time_override_warning_silent_for_a_key_outside_the_guarded_tuple(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # FI_LOAD_THRESHOLD is no longer authored or guarded -- the worker-isolation shim
    # hardcodes it internally at worker start rather than reading it from env -- so an
    # injected secret of this name overriding a same-named rendered value must NOT warn.
    process = _source_process(
        name="agent",
        environment={"FI_LOAD_THRESHOLD": "inf"},
        secret_purposes=["target_provider"],
    )
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    with caplog.at_level("WARNING"):
        pr.spawn_source_process(
            process,
            build_dir=build_dir,
            world_dir=tmp_path / "w0",
            world_index=0,
            port_plan=_solo_port_plan("agent"),
            configuration_addresses={},
            secret_values={"FI_LOAD_THRESHOLD": "0.7"},
            secret_purposes={"FI_LOAD_THRESHOLD": "target_provider"},
            runner=lambda *a, **k: FakeHandle(),
            require_declared_user=False,
        )
    assert not any("FI_LOAD_THRESHOLD" in r.message for r in caplog.records)


def test_spawn_guarded_keys_is_exactly_the_two_remaining_members() -> None:
    assert pr._SPAWN_GUARDED_KEYS == ("LIVEKIT_AGENT_NAME", "FI_WORKER_HEALTH_PORT")


def test_provision_two_stage_degrade_yields_two_ordered_ledger_entries(
    tmp_path: Path,
) -> None:
    """C2 checklist 15: resource_limited (4->3) then world_start_failed (3->2) → two entries,
    in causal order, requested constant."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        cpu_observer=lambda: (
            3.1
        ),  # cpu_fit = floor((3.1-0.5)/0.8) = floor(3.25) = 3 -> W'=3
        mem_observer=lambda: 64.0,
        listener_probe=lambda port: False,
    )
    _inject_world_failure(provider, 2, process="agent", log="boom (no bind error)")
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in runtimes] == [0, 1]
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["degrade_events"] == [
        {"reason": "resource_limited", "from_w": 4, "to_w": 3},
        {"reason": "world_start_failed", "from_w": 3, "to_w": 2},
    ]
    assert build["requested_parallelism"] == 4
    assert build["degrade_reason"] == "world_start_failed"  # final state mirror.


def test_provision_reconcile_failure_re_raises_and_leaves_ledger_unchanged(
    tmp_path: Path,
) -> None:
    """C2 §5 rule 2R: the stage-5 catches are NOT armed on reconcile — a rebuild failure
    re-raises to WorldPool with NO ledger entry and NO ceiling change."""
    manifest = _manifest()
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(secrets_path=tmp_path / "secrets.json", **_no_clamp())
    first = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in first] == [0, 1]
    ledger_before = json.loads((tmp_path / "artifacts" / "build.json").read_text())[
        "degrade_events"
    ]
    # Mark world 1 sick so the reconcile call actually rebuilds it, and make that rebuild fail.
    provider._runtimes[1].state = pr.RuntimeState.UNHEALTHY
    _inject_world_failure(provider, 1, process="agent", log="rebuild failed")
    with pytest.raises(pr.ProcessRuntimeError):
        asyncio.run(
            provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=2,
                require_declared_user=False,
            )
        )
    assert ledger_before == []  # nothing was recorded on the first (clean) build.
    assert provider._effective_ceiling == 2  # unchanged by the reconcile failure.


# --- D40 (per-track review r2): ledger monotonicity + per-attempt state across a rebuild --------


def test_provision_digest_rebuild_normalizes_ledger_to_strictly_decreasing_chain(
    tmp_path: Path,
) -> None:
    """C2 §6 / C4 §2: an in-place `to_w` update on a digest rebuild can lower the always-first
    `resource_limited` entry BELOW a carried `world_start_failed`, leaving the ledger's `to_w`
    non-decreasing. After any mutation the ledger is normalized to a strictly-decreasing chain
    (ordered by `to_w` descending, `from_w` re-derived), regardless of firing order."""
    manifest_a = _manifest()
    manifest_b = _manifest(lambda body: {**body, "digest": "sha256:" + "9" * 64})
    source, bundle_dir = _provision_dirs(tmp_path)
    cpu_box: dict[str, float | None] = {
        "value": 3.1
    }  # cpu_fit floor((3.1-0.5)/0.8)=3 -> W'=3.
    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        cpu_observer=lambda: cpu_box["value"],
        mem_observer=lambda: 64.0,
        listener_probe=lambda port: False,
    )
    # First build (W=4): admission clamps to 3 (resource_limited 4->3); world 2 dies afterward
    # (world_start_failed 3->2) -> [resource_limited 4->3, world_start_failed 3->2].
    _inject_world_failure(provider, 2, process="agent", log="boom (no bind error)")
    first = asyncio.run(
        provider.provision(
            manifest_a,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in first] == [0, 1]
    build_a = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build_a["degrade_events"] == [
        {"reason": "resource_limited", "from_w": 4, "to_w": 3},
        {"reason": "world_start_failed", "from_w": 3, "to_w": 2},
    ]

    # Digest rebuild: fresh admission clamps to 1 (below the carried ceiling of 2). Updating the
    # existing resource_limited entry's to_w to 1 IN PLACE would leave [resource_limited 4->1,
    # world_start_failed 3->2] (to_w 1,2 -- NOT strictly decreasing); normalization reorders by
    # to_w descending and re-derives from_w into a monotone chain.
    cpu_box["value"] = 1.4  # One world fits with control-process headroom.
    second = asyncio.run(
        provider.provision(
            manifest_b,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in second] == [0]
    events = json.loads((tmp_path / "artifacts" / "build.json").read_text())[
        "degrade_events"
    ]
    assert events == [
        {"reason": "world_start_failed", "from_w": 4, "to_w": 2},
        {"reason": "resource_limited", "from_w": 2, "to_w": 1},
    ]
    # Strictly-decreasing to_w, and each from_w == its predecessor's to_w (requested W leads).
    to_ws = [e["to_w"] for e in events]
    assert to_ws == sorted(to_ws, reverse=True) and len(set(to_ws)) == len(to_ws)
    assert events[0]["from_w"] == 4
    for previous, following in zip(events, events[1:]):
        assert following["from_w"] == previous["to_w"]


def test_provision_failed_rebuild_preserves_carried_ceiling_and_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2 §1 rule 3 / N3: a FAILED digest rebuild must NOT drop the previous successful job
    identity. If it did, the next retry would take the fresh-first-build path -- wiping the ledger
    and letting the ceiling grow back on a fresh admission. Preserving `_manifest`/`_bundle_digest`
    (and the carried ceiling + ledger, never reset here) keeps the retry on the rebuild path."""
    manifest_a = _manifest()
    manifest_b = _manifest(lambda body: {**body, "digest": "sha256:" + "9" * 64})
    source, bundle_dir = _provision_dirs(tmp_path)
    cpu_box: dict[str, float | None] = {
        "value": 2.1
    }  # cpu_fit floor((2.1-0.5)/0.8)=2 -> W'=2.
    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        cpu_observer=lambda: cpu_box["value"],
        mem_observer=lambda: 64.0,
        listener_probe=lambda port: False,
    )
    # First build (W=4): admission clamps to 2 -> resource_limited 4->2, effective ceiling 2.
    first = asyncio.run(
        provider.provision(
            manifest_a,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in first] == [0, 1]
    assert provider._effective_ceiling == 2

    # A digest rebuild whose build fails. cpu is now generous, so a fresh-first-build retry WOULD
    # re-admit to 4 (ceiling grows back) on a wiped ledger -- the exact regression this guards.
    cpu_box["value"] = 100.0
    real_build = pr.build_process_trees
    fail = {"on": True}

    def flaky(*args: Any, **kwargs: Any) -> Any:
        if fail["on"]:
            raise OSError("disk full during rebuild")
        return real_build(*args, **kwargs)

    monkeypatch.setattr(pr, "build_process_trees", flaky)
    with pytest.raises(pr.ProcessRuntimeError):
        asyncio.run(
            provider.provision(
                manifest_b,
                source=source,
                bundle_dir=bundle_dir,
                work_directory=tmp_path,
                instances=4,
                require_declared_user=False,
            )
        )

    # Retry the SAME rebuild, now succeeding: it must re-enter the rebuild path and carry the
    # ceiling (2) + ledger forward, NOT re-admit up to 4 on a wiped ledger.
    fail["on"] = False
    second = asyncio.run(
        provider.provision(
            manifest_b,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=4,
            require_declared_user=False,
        )
    )
    assert [r.world_index for r in second] == [0, 1]
    assert provider._effective_ceiling == 2
    build = json.loads((tmp_path / "artifacts" / "build.json").read_text())
    assert build["effective_parallelism"] == 2
    assert build["degrade_events"] == [
        {"reason": "resource_limited", "from_w": 4, "to_w": 2}
    ]


def test_every_world_can_run_the_environment_its_build_created(tmp_path: Path) -> None:
    source = tmp_path / "source" / "svc"
    source.mkdir(parents=True)
    (source / "main.py").write_text("print('ok')\n")
    process = _source_process(working_directory="svc", build_commands=[["make-venv"]])

    def build_run(step, *, cwd, env, **kwargs):
        launcher = Path(cwd, ".venv", "bin", "serve")
        launcher.parent.mkdir(parents=True)
        launcher.write_text("#!/bin/sh\n")
        return subprocess.CompletedProcess(step, 0)

    build = pr.build_process_tree(
        process, source_root=tmp_path / "source", build_root=tmp_path / "build", run=build_run
    )
    cwds: list[Path] = []

    def runner(argv, *, cwd, **kwargs):
        cwds.append(Path(cwd))
        return FakeHandle()

    plan = dc_replace(_solo_port_plan("svc"), effective_instances=2)
    for index in (0, 1):
        pr.spawn_source_process(
            process,
            build_dir=build,
            world_dir=tmp_path / f"world-{index}",
            world_index=index,
            port_plan=plan,
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=runner,
        )
    assert cwds[0] != cwds[1]
    for cwd in cwds:
        assert (cwd / ".venv" / "bin" / "serve").is_file()
        assert (cwd / "main.py").is_file()


# ==========================================================================================# The platform's per-run environment for customer code (`job.json` `metadata`).
#
# The platform decides at launch whether a run exports its traces and writes the answer into
# job.json; the guest only applies it. No database anywhere below: every spawn is a fake runner,
# and the few real interpreters only run a handful of lines of Python.
# =================================================================================================

_MARK = (
    "project_name=Our%20Agent,fi.simulation.origin=simulation,"
    "fi.simulation.job_id=job-1,fi.simulation.run_id=run-1"
)
_EXPORT = {"OTEL_RESOURCE_ATTRIBUTES": _MARK, "FI_SIMULATION_EXPORT": "our_keys"}
_LIVEKIT_HOOK = Path(pr.__file__).with_name("livekit_tool_trace_bootstrap.py")
_MARK_HOOK = Path(pr.__file__).with_name("simulation_mark_bootstrap.py")


def _spawn(
    root: Path,
    process: SourceProcess,
    customer_code_environment: dict[str, str] | None = None,
    *,
    secret_values: dict[str, str] | None = None,
    secret_purposes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Spawn `process` once under `root` with a fake runner; returns what the runner was handed
    (`argv`, `cwd`, `env`) and the process's `world_dir`."""
    build_dir = root / "build" / process.name
    build_dir.mkdir(parents=True, exist_ok=True)
    captured: dict[str, Any] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured.update(argv=argv, cwd=Path(cwd), env=env)
        return FakeHandle()

    world_dir = root / "worlds" / "w0" / process.name
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=_solo_port_plan(process.name),
        configuration_addresses={},
        secret_values=secret_values or {},
        secret_purposes=secret_purposes or {},
        runner=fake_runner,
        customer_code_environment=customer_code_environment,
    )
    captured["world_dir"] = world_dir
    return captured


def _sdk_reads(variable: str) -> dict[str, Any]:
    """The attributes OpenTelemetry's own environment detector makes of `variable`."""
    from opentelemetry.sdk.resources import OTELResourceDetector

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OTEL_RESOURCE_ATTRIBUTES", variable)
        patch.delenv("OTEL_SERVICE_NAME", raising=False)
        return dict(OTELResourceDetector().detect().attributes)


def test_crewai_observer_is_copied_per_world_and_preserved_on_reset(tmp_path: Path) -> None:
    process = _source_process(environment={
        "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl", "ALK_CREWAI_TOOL_TRACE": "1",
    })
    expected = Path(pr.__file__).with_name("crewai_runtime_observer_bootstrap.py").read_bytes()
    for name in ("first", "second", "first"):
        captured = _spawn(tmp_path / name, process)
        observer = captured["world_dir"] / "crewai_runtime_observer_bootstrap.py"
        assert observer.read_bytes() == expected
        assert observer.stat().st_mode & 0o777 == 0o444
        assert captured["env"]["HARNESS_TOOL_TRACE"] == str(captured["world_dir"] / "calls.jsonl")
        assert (captured["world_dir"] / "sitecustomize.py").read_bytes() == _LIVEKIT_HOOK.read_bytes()


@pytest.mark.parametrize(
    "hook",
    [
        "sitecustomize.py",
        "simulation_mark_bootstrap.py",
        "simulation_worker_events.py",
        "simulation_measure.py",
        "simulation_mark_node.cjs",
        "node_hook_programs.cjs",
    ],
)
def test_reset_does_not_write_hooks_through_symlinks(tmp_path: Path, hook: str) -> None:
    # the agent's user owns world_dir and may leave a link where a hook was.
    process = _source_process(environment={"HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl"})
    root = tmp_path / "root"
    captured = _spawn(root, process, _EXPORT)
    placed = captured["world_dir"] / hook
    assert placed.is_file() and not placed.is_symlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "planted"
    placed.unlink()
    placed.symlink_to(target)

    with pytest.raises(pr.ProcessRuntimeError) as raised:
        _spawn(root, process, _EXPORT)

    assert raised.value.code == "spawn_failed"
    assert not target.exists()
    assert list(outside.iterdir()) == []


def test_reset_reuses_existing_hook_files_unchanged(tmp_path: Path) -> None:
    process = _source_process(environment={"HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl"})
    first = _spawn(tmp_path, process, _EXPORT)
    hook = first["world_dir"] / "sitecustomize.py"
    before = hook.stat()
    _spawn(tmp_path, process, _EXPORT)
    after = hook.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert after.st_mode & 0o777 == 0o444


@pytest.mark.parametrize("swapped", ["data", "data/notes.txt"])
def test_world_copy_refuses_build_entries_swapped_for_links(
    tmp_path: Path, monkeypatch, swapped: str
) -> None:
    # the declared user owns the build tree and can swap an entry for a link while the
    # harness copies it into a world; the copy must never follow that link.
    build = tmp_path / "build"
    (build / "workspace" / "data").mkdir(parents=True)
    (build / "workspace" / "data" / "notes.txt").write_text("notes")
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "held.json").write_text("CANARY")
    entry = build / "workspace" / swapped
    parent = entry.parent
    link_target = secret if swapped == "data" else secret / "held.json"
    swaps: list[Path] = []

    def swap_after_listing(listed) -> None:
        if swaps:
            return
        if isinstance(listed, int):
            info = os.fstat(listed)
            matches = (info.st_dev, info.st_ino) == (
                parent.stat().st_dev,
                parent.stat().st_ino,
            )
        else:
            matches = Path(listed) == parent
        if matches:
            entry.rename(tmp_path / "moved-away")
            entry.symlink_to(link_target)
            swaps.append(entry)

    real_scandir, real_listdir = os.scandir, os.listdir

    def scandir(path="."):
        entries = list(real_scandir(path))
        swap_after_listing(path)

        class _Listing:
            def __init__(self) -> None:
                self._entries = iter(entries)

            def __iter__(self):
                return self

            def __next__(self):
                return next(self._entries)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def close(self) -> None:
                pass

        return _Listing()

    def listdir(path="."):
        names = real_listdir(path)
        swap_after_listing(path)
        return names

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "listdir", listdir)
    process = _source_process().model_copy(
        update={"workspaces": {"project": "workspace"}}
    )
    calls: list[object] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        calls.append(cwd)
        return FakeHandle()

    world_dir = tmp_path / "w0"
    with pytest.raises(pr.ProcessRuntimeError) as raised:
        pr.spawn_source_process(
            process,
            build_dir=build,
            world_dir=world_dir,
            world_index=0,
            port_plan=_solo_port_plan("svc"),
            configuration_addresses={},
            secret_values={},
            secret_purposes={},
            runner=runner,
        )

    assert swaps == [entry]
    assert raised.value.code == "spawn_failed"
    assert calls == []
    assert not (world_dir / "runtime").exists()
    for path in world_dir.rglob("*"):
        if path.is_file() and not path.is_symlink():
            assert b"CANARY" not in path.read_bytes()


def test_world_copy_keeps_existing_links_and_skips_generated_folders(tmp_path: Path) -> None:
    build = tmp_path / "build"
    (build / "pkg" / "__pycache__").mkdir(parents=True)
    (build / "pkg" / "__pycache__" / "x.pyc").write_bytes(b"x")
    (build / "pkg" / "mod.py").write_text("print(1)")
    (build / "pkg" / "mod.py").chmod(0o555)
    (build / "node_modules").mkdir()
    (build / "link").symlink_to("pkg/mod.py")
    runtime = tmp_path / "runtime"

    user_files.copy_tree(build, runtime, ignore=pr._IGNORED_GENERATED_SOURCE_DIRECTORIES)

    assert (runtime / "pkg" / "mod.py").read_text() == "print(1)"
    assert (runtime / "pkg" / "mod.py").stat().st_mode & 0o777 == 0o755
    assert os.readlink(runtime / "link") == "pkg/mod.py"
    assert not (runtime / "pkg" / "__pycache__").exists()
    assert not (runtime / "node_modules").exists()


def _hosted_job(secret_refs: dict[str, SecretRef]) -> HarnessJob:
    return HarnessJob(
        job_id="job-1",
        run_id="run-1",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(
            kind=SourceKind.GITHUB,
            repository="org/repo",
            visibility=SourceVisibility.PUBLIC,
            commit_sha="a" * 40,
        ),
        agent=AgentConnection(connector="vapi", secret_refs=secret_refs),
        scenario_count=2,
        seed=1234,
        runtime=RuntimeRequirements(
            isolation=RuntimeIsolation.DEDICATED_VM, cpu_units=1
        ),
    )


def test_mark_appends_to_the_customers_resource_attributes(
    tmp_path: Path,
) -> None:
    theirs = "service.name=cust,deployment.environment=prod"
    process = _source_process(
        name="agent", environment={"OTEL_RESOURCE_ATTRIBUTES": theirs}
    )

    # Their value first, then ours whole: OpenTelemetry reads left to right, so ours wins a
    # shared key and the variable is never parsed or re-ordered here.
    captured = _spawn(tmp_path / "with-theirs", process, _EXPORT)
    assert captured["env"]["OTEL_RESOURCE_ATTRIBUTES"] == f"{theirs},{_MARK}"

    # No value of their own (or only blanks): ours alone, with no stray comma.
    for index, environment in enumerate(({}, {"OTEL_RESOURCE_ATTRIBUTES": "   "})):
        bare = _source_process(name="agent", environment=environment)
        captured = _spawn(tmp_path / f"bare-{index}", bare, _EXPORT)
        assert captured["env"]["OTEL_RESOURCE_ATTRIBUTES"] == _MARK

    # A dict without the name leaves their value exactly as rendered.
    captured = _spawn(
        tmp_path / "no-name", process, {"FI_SIMULATION_EXPORT": "our_keys"}
    )
    assert captured["env"]["OTEL_RESOURCE_ATTRIBUTES"] == theirs


def test_export_environment_order_our_project_name_wins_and_mark_wins(
    tmp_path: Path,
) -> None:
    theirs = (
        "project_name=Their%20Project,service.name=cust,fi.simulation.origin=forged"
    )
    process = _source_process(
        name="agent",
        environment={
            "OTEL_RESOURCE_ATTRIBUTES": theirs,
            # A sample the authoring model copied from an `.env.example`.
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://localhost:4318/v1/traces",
            "FI_BASE_URL": "https://their.example",
        },
    )
    export = {
        **_EXPORT,
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://collector.example/v1/traces",
        "FI_BASE_URL": "https://collector.example",
    }

    env = _spawn(tmp_path / "our-keys", process, export)["env"]

    # Their pairs, then our project name, then the mark: read the way OpenTelemetry reads it.
    assert env["OTEL_RESOURCE_ATTRIBUTES"] == f"{theirs},{_MARK}"
    seen = _sdk_reads(env["OTEL_RESOURCE_ATTRIBUTES"])
    assert seen["project_name"] == "Our Agent"
    assert seen["fi.simulation.origin"] == "simulation"
    assert seen["fi.simulation.job_id"] == "job-1"
    assert seen["fi.simulation.run_id"] == "run-1"
    assert seen["service.name"] == "cust"

    # Every other name replaces the rendered value; the generic endpoint was not named, so it
    # stays and loses to the traces-only name by OpenTelemetry's own precedence.
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://localhost:4318"
    assert (
        env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
        == "https://collector.example/v1/traces"
    )
    assert env["FI_BASE_URL"] == "https://collector.example"
    assert env["FI_SIMULATION_EXPORT"] == "our_keys"

    # Their own OpenTelemetry setup: the dict names our traces endpoint but no base URL, so
    # the endpoint is ours and their FI_BASE_URL survives.
    opentelemetry = {
        **_EXPORT,
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://collector.example/v1/traces",
    }
    env = _spawn(tmp_path / "no-base-url", process, opentelemetry)["env"]
    assert env["FI_BASE_URL"] == "https://their.example"
    assert (
        env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
        == "https://collector.example/v1/traces"
    )
    assert env["FI_SIMULATION_EXPORT"] == "our_keys"

    # Their own configuration (the platform set the mark alone): both of theirs survive.
    mark_only = {"OTEL_RESOURCE_ATTRIBUTES": _MARK}
    env = _spawn(tmp_path / "mark-only", process, mark_only)["env"]
    assert env["FI_BASE_URL"] == "https://their.example"
    assert (
        env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "http://localhost:4318/v1/traces"
    )
    assert "FI_SIMULATION_EXPORT" not in env

    # A name they never rendered is simply added.
    env = _spawn(tmp_path / "unrendered", _source_process(name="agent"), export)["env"]
    assert (
        env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
        == "https://collector.example/v1/traces"
    )


def test_observability_export_secrets_reach_every_exporting_customer_process(
    tmp_path: Path,
) -> None:
    headers = "OTEL_EXPORTER_OTLP_TRACES_HEADERS"
    secret_values = {
        headers: "X-Api-Key=export-key,X-Secret-Key=export-secret",
        "FI_API_KEY": "export-key",
        "LIVEKIT_API_KEY": "customer-livekit",
        "SIMULATOR_DEEPGRAM_API_KEY": "simulator-only",
        "CHECKOUT_TOKEN": "gateway-only",
    }
    secret_purposes = {
        headers: "observability_export",
        "FI_API_KEY": "observability_export",
        "LIVEKIT_API_KEY": "target_provider",
        "SIMULATOR_DEEPGRAM_API_KEY": "simulator_provider",
        "CHECKOUT_TOKEN": "source_checkout",
    }
    claiming = _source_process(
        name="agent", secret_purposes=[SecretPurpose.TARGET_PROVIDER]
    )
    claiming_nothing = _source_process(name="tools-api")

    for process in (claiming, claiming_nothing):
        injected = pr.select_process_secrets(
            process,
            secret_values=secret_values,
            secret_purposes=secret_purposes,
            include_observability_export=True,
        )
        # Claimed or not, the export pair is in; the other gateway-only purposes stay out.
        assert injected[headers] == secret_values[headers]
        assert injected["FI_API_KEY"] == "export-key"
        assert "SIMULATOR_DEEPGRAM_API_KEY" not in injected
        assert "CHECKOUT_TOKEN" not in injected
    assert "LIVEKIT_API_KEY" in pr.select_process_secrets(
        claiming,
        secret_values=secret_values,
        secret_purposes=secret_purposes,
        include_observability_export=True,
    )
    assert "LIVEKIT_API_KEY" not in pr.select_process_secrets(
        claiming_nothing,
        secret_values=secret_values,
        secret_purposes=secret_purposes,
        include_observability_export=True,
    )

    for process in (claiming, claiming_nothing):
        env = _spawn(
            tmp_path / process.name,
            process,
            _EXPORT,
            secret_values=secret_values,
            secret_purposes=secret_purposes,
        )["env"]
        assert env[headers] == secret_values[headers]
        assert env["FI_API_KEY"] == "export-key"
        assert "SIMULATOR_DEEPGRAM_API_KEY" not in env
        assert "CHECKOUT_TOKEN" not in env
        assert ("LIVEKIT_API_KEY" in env) is (process is claiming)

    # The job model accepts the purpose, with the platform's own manager only (as for the
    # simulator's keys), and refuses the customer's vault.
    alias = headers
    job = _hosted_job(
        {
            alias: SecretRef(
                manager="platform-config", key=alias, purpose="observability_export"
            )
        }
    )
    assert job.agent.secret_refs[alias].purpose == "observability_export"
    with pytest.raises(ValueError, match="hosted_secret_manager_unsupported"):
        _hosted_job(
            {
                alias: SecretRef(
                    manager="platform-vault", key=alias, purpose="observability_export"
                )
            }
        )


def test_observability_export_secrets_wait_for_a_mode(tmp_path: Path) -> None:
    headers = "OTEL_EXPORTER_OTLP_TRACES_HEADERS"
    secret_values = {headers: "X-Api-Key=export-key", "FI_API_KEY": "export-key"}
    secret_purposes = {
        headers: "observability_export",
        "FI_API_KEY": "observability_export",
    }
    process = _source_process(name="agent")

    # Our key goes only where the platform decided a mode; the default is none, and a bundle
    # that claims the purpose itself (preflight refuses that) gets none either.
    claiming = _source_process(
        name="agent", secret_purposes=[SecretPurpose.OBSERVABILITY_EXPORT]
    )
    for candidate in (process, claiming):
        assert (
            pr.select_process_secrets(
                candidate, secret_values=secret_values, secret_purposes=secret_purposes
            )
            == {}
        )

    # A dict that holds other names but not the mode is no decision to export.
    for environment in (
        None,
        {},
        {"OTEL_RESOURCE_ATTRIBUTES": _MARK, "FI_BASE_URL": "https://collector.example"},
    ):
        env = _spawn(
            tmp_path / "no-mode",
            process,
            environment,
            secret_values=secret_values,
            secret_purposes=secret_purposes,
        )["env"]
        assert headers not in env
        assert "FI_API_KEY" not in env


def test_mark_hook_written_with_its_module_first_on_pythonpath_for_every_exporting_process(
    tmp_path: Path,
) -> None:
    # The platform's decision places the hook, for every customer process.
    for name in ("agent", "tools-api"):
        process = _source_process(
            name=name, environment={"PYTHONPATH": "/customer/lib"}
        )
        captured = _spawn(
            tmp_path / name,
            process,
            _EXPORT,
        )
        world = captured["world_dir"]
        assert captured["env"]["PYTHONPATH"].split(os.pathsep) == [
            str(world),
            "/customer/lib",
        ]
        assert sorted(path.name for path in world.iterdir()) == [
            "node_hook_programs.cjs",
            "simulation_mark_bootstrap.py",
            "simulation_mark_node.cjs",
            "simulation_measure.py",
            "simulation_worker_events.py",
            "sitecustomize.py",
        ]
        assert (
            world / "simulation_mark_bootstrap.py"
        ).read_bytes() == _MARK_HOOK.read_bytes()
        assert (world / "simulation_measure.py").read_bytes() == (
            _MARK_HOOK.with_name("simulation_measure.py").read_bytes()
        )
        for written in world.iterdir():
            assert stat.S_IMODE(written.stat().st_mode) == 0o444

    # No mode, no hook and no path change: not for an empty dict, not for the customer's own
    # configuration (the platform set the mark alone), not for any name but the mode's.
    process = _source_process(name="agent")
    baseline = _spawn(tmp_path / "no-mode", process)["env"]
    for environment in (
        {},
        None,
        {"OTEL_RESOURCE_ATTRIBUTES": "fi.simulation.origin=simulation"},
        {"FI_BASE_URL": "https://collector.example"},
    ):
        captured = _spawn(tmp_path / "no-mode", process, environment)
        assert list(captured["world_dir"].iterdir()) == []
        assert "PYTHONPATH" not in captured["env"]
    # An empty dict leaves the environment exactly as it is without one, and "no decision"
    # adds no name of the feature however it is spelled.
    assert _spawn(tmp_path / "no-mode", process, {})["env"] == baseline
    for environment in ({}, None):
        captured = _spawn(tmp_path / "no-mode", process, environment)
        assert not [
            name
            for name in captured["env"]
            if name.startswith(("OTEL_", "FI_SIMULATION_"))
        ]
        assert "FI_BASE_URL" not in captured["env"]
        assert list(captured["world_dir"].iterdir()) == []

    # Both hooks due: one file, the LiveKit one unchanged (it carries the import itself), and
    # the world directory is prepended once.
    both = _source_process(
        name="agent",
        environment={
            "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl",
            "PYTHONPATH": "/customer/lib",
        },
    )
    captured = _spawn(tmp_path / "both", both, _EXPORT)
    world = captured["world_dir"]
    assert (world / "sitecustomize.py").read_bytes() == _LIVEKIT_HOOK.read_bytes()
    assert (world / "simulation_mark_bootstrap.py").read_bytes() == (
        _MARK_HOOK.read_bytes()
    )
    assert captured["env"]["PYTHONPATH"].split(os.pathsep) == [
        str(world),
        "/customer/lib",
    ]

    # LiveKit alone: its file, and the mark module beside it for the hand-on to the next
    # `sitecustomize`; the path is the same.
    captured = _spawn(tmp_path / "livekit-only", both)
    world = captured["world_dir"]
    assert (world / "sitecustomize.py").read_bytes() == _LIVEKIT_HOOK.read_bytes()
    assert (world / "simulation_mark_bootstrap.py").read_bytes() == _MARK_HOOK.read_bytes()

    # Framework observation reads spans through the mark module, exported or not.
    observed = both.model_copy(
        update={"environment": {**both.environment, "ALK_OBSERVE_FRAMEWORKS": "1"}}
    )
    captured = _spawn(tmp_path / "observed", observed)
    assert (
        captured["world_dir"] / "simulation_mark_bootstrap.py"
    ).read_bytes() == _MARK_HOOK.read_bytes()

    # A reset spawns again in the same directory, whose files the process's own user now owns
    # read-only: they are reused, never rewritten.
    exporting = _source_process(name="agent")
    captured = _spawn(tmp_path / "reset", exporting, _EXPORT)
    world = captured["world_dir"]
    world.chmod(0o555)
    try:
        again = _spawn(tmp_path / "reset", exporting, _EXPORT)
    finally:
        world.chmod(0o755)
    assert again["env"]["PYTHONPATH"] == str(world)


def test_node_mark_hook_is_preloaded_first_for_every_exporting_process(tmp_path: Path) -> None:
    node_hook = Path(pr.__file__).with_name("simulation_mark_node.cjs")
    process = _source_process(
        name="agent", environment={"NODE_OPTIONS": "--max-old-space-size=512"}
    )
    captured = _spawn(tmp_path / "exporting", process, _EXPORT)
    world = captured["world_dir"]
    assert (world / "simulation_mark_node.cjs").read_bytes() == node_hook.read_bytes()
    assert stat.S_IMODE((world / "simulation_mark_node.cjs").stat().st_mode) == 0o444
    # The process's own options stay, after ours.
    assert captured["env"]["NODE_OPTIONS"] == (
        f'--require="{world / "simulation_mark_node.cjs"}" --max-old-space-size=512'
    )

    # No export decision, no hook and no option: the process's own value is left as it is.
    for environment in ({}, None, {"OTEL_RESOURCE_ATTRIBUTES": "fi.simulation.origin=simulation"}):
        captured = _spawn(tmp_path / "no-mode", process, environment)
        assert not (captured["world_dir"] / "simulation_mark_node.cjs").exists()
        assert captured["env"]["NODE_OPTIONS"] == "--max-old-space-size=512"
    captured = _spawn(tmp_path / "none-set", _source_process(name="agent"))
    assert "NODE_OPTIONS" not in captured["env"]


def test_node_mark_hook_leaves_the_future_agi_keys_to_the_customer(tmp_path: Path) -> None:
    # The ingest pair reaches the process only under its own names, as for the Python hook.
    exporting = {
        **_EXPORT,
        "FI_SIMULATION_INGEST_API_KEY": "ingest-key",
        "FI_SIMULATION_INGEST_SECRET_KEY": "ingest-secret",
    }
    captured = _spawn(tmp_path / "keyless", _source_process(name="agent"), exporting)
    assert "NODE_OPTIONS" in captured["env"]
    assert "FI_API_KEY" not in captured["env"]
    assert "FI_SECRET_KEY" not in captured["env"]

    own = _source_process(name="agent", environment={"FI_API_KEY": "customer-key"})
    captured = _spawn(tmp_path / "own-key", own, exporting)
    assert captured["env"]["FI_API_KEY"] == "customer-key"
    assert "FI_SECRET_KEY" not in captured["env"]


def test_node_mark_hook_drops_node_debug_which_prints_request_headers(tmp_path: Path) -> None:
    # NODE_DEBUG=http or net writes each request's headers, the ingest pair's included, to stderr.
    process = _source_process(name="agent", environment={"NODE_DEBUG": "http,net"})
    captured = _spawn(tmp_path / "exporting", process, _EXPORT)
    assert "NODE_OPTIONS" in captured["env"]
    assert "NODE_DEBUG" not in captured["env"]
    # Without the hook the process keeps its own value.
    captured = _spawn(tmp_path / "not-exporting", process)
    assert captured["env"]["NODE_DEBUG"] == "http,net"


def test_node_option_quotes_a_path_as_node_reads_it() -> None:
    assert pr._node_require_option(Path("/work/worlds/w0/agent/hook.cjs")) == (
        '--require="/work/worlds/w0/agent/hook.cjs"'
    )
    assert pr._node_require_option(Path('/work/a b/say "hi"/hook.cjs')) == (
        '--require="/work/a b/say \\"hi\\"/hook.cjs"'
    )


def test_mark_hook_that_cannot_be_written_fails_the_spawn(tmp_path: Path) -> None:
    exporting = {
        "FI_SIMULATION_EXPORT": "our_keys",
        "OTEL_RESOURCE_ATTRIBUTES": "fi.simulation.origin=simulation",
    }
    process = _source_process(name="agent")
    started: list[Any] = []

    def recording_runner(argv, *, cwd, env, log_path, user=None, group=None):
        started.append(argv)
        return FakeHandle()

    def spawn_once(
        root: Path,
        customer_code_environment: dict[str, str],
        *,
        read_only_world: bool = False,
    ) -> Path:
        (root / "build" / process.name).mkdir(parents=True)
        world_dir = root / "worlds" / "w0" / process.name
        world_dir.mkdir(parents=True)
        if read_only_world:
            world_dir.chmod(0o555)
        try:
            pr.spawn_source_process(
                process,
                build_dir=root / "build" / process.name,
                world_dir=world_dir,
                world_index=0,
                port_plan=_solo_port_plan(process.name),
                configuration_addresses={},
                secret_values={},
                secret_purposes={},
                runner=recording_runner,
                customer_code_environment=customer_code_environment,
            )
        finally:
            # Left at 0555, the test's own temporary-directory cleanup could not remove it.
            world_dir.chmod(0o755)
        return world_dir

    # An exporting process whose mark cannot be placed would send traces under our keys with
    # nothing to tell them apart, so the run must stop before the process exists.
    # The SDK's own copy of the module being gone is one way the placement fails.
    real_read_bytes = Path.read_bytes

    def read_bytes_without_the_mark_module(self: Path) -> bytes:
        if self.name == "simulation_mark_bootstrap.py":
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_read_bytes(self)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "read_bytes", read_bytes_without_the_mark_module)
        with pytest.raises(pr.ProcessRuntimeError) as missing:
            spawn_once(tmp_path / "sdk-copy-missing", exporting)
    assert missing.value.code == "spawn_failed"
    assert "simulation_mark_bootstrap.py" in str(missing.value)
    assert started == []

    # Mode bits do not refuse a write to root, so the unwritable directory proves nothing
    # there; the missing-module case above still ran.
    if os.geteuid() != 0:
        with pytest.raises(pr.ProcessRuntimeError) as unwritable:
            spawn_once(tmp_path / "unwritable", exporting, read_only_world=True)
        assert unwritable.value.code == "spawn_failed"
        assert started == []

        # The same directory costs nothing when no hook is due, so the failure above comes from
        # placing the hook and not from the directory itself.
        world_dir = spawn_once(tmp_path / "control", {}, read_only_world=True)
        assert len(started) == 1
        assert list(world_dir.iterdir()) == []


_OTEL_CLOSURE = """
import importlib.metadata, json, re, sys
from pathlib import Path
before = set(sys.modules)
import opentelemetry.sdk.resources
distributions = importlib.metadata.packages_distributions()
modules, metadata = {}, set()
for name in sorted(set(sys.modules) - before):
    top = name.partition(".")[0]
    if top in modules or top == "fi" or top in sys.stdlib_module_names:
        continue
    module = sys.modules[top]
    where = getattr(module, "__file__", None)
    if where:
        modules[top] = ["link", where.removesuffix("/__init__.py")]
    elif getattr(module, "__path__", None):
        modules[top] = ["merge", list(module.__path__)]
    else:
        continue
    # The SDK asks for its own version at import, so each distribution's metadata comes too.
    for distribution in distributions.get(top, []):
        wanted = re.sub(r"[-_.]+", "_", distribution).lower()
        site = Path(importlib.metadata.distribution(distribution).locate_file(""))
        for info in site.glob("*.dist-info"):
            if re.sub(r"[-_.]+", "_", info.name.removesuffix(".dist-info").rsplit("-", 1)[0]).lower() == wanted:
                metadata.add(str(info))
print(json.dumps({"modules": modules, "metadata": sorted(metadata)}))
"""


def _library_path_env() -> dict[str, str]:
    """A CPython built as a shared library (CI's setup-python on Linux) cannot start without the
    loader path its runner exports, and the environments below are deliberately bare."""
    value = os.environ.get("LD_LIBRARY_PATH")
    return {"LD_LIBRARY_PATH": value} if value is not None else {}


def _interpreter_without_fi(directory: Path) -> Path:
    venv.EnvBuilder(with_pip=False, symlinks=True).create(directory)
    python = directory / "bin" / "python"
    probe = subprocess.run(
        [str(python), "-c", "import fi"],
        cwd=directory.parent,
        env={"PATH": os.environ.get("PATH", ""), **_library_path_env()},
        capture_output=True,
        text=True,
    )
    assert probe.returncode != 0 and "No module named 'fi'" in probe.stderr
    return python


def _opentelemetry_only_site(target: Path) -> Path:
    """A directory with OpenTelemetry's SDK and what it imports, and nothing of ours, so the
    interpreter above can import the SDK without being able to import `fi`."""
    target.mkdir(parents=True)
    probe = subprocess.run(
        [sys.executable, "-c", _OTEL_CLOSURE],
        capture_output=True,
        text=True,
        check=True,
    )
    closure = json.loads(probe.stdout)
    for info in closure["metadata"]:
        (target / Path(info).name).symlink_to(info)
    for name, (kind, where) in closure["modules"].items():
        if kind == "link":
            (target / Path(where).name).symlink_to(where)
            continue
        merged = target / name
        merged.mkdir()
        for directory in where:
            for child in Path(directory).iterdir():
                if child.name != "__pycache__" and not (merged / child.name).exists():
                    (merged / child.name).symlink_to(child)
    return target


_CUSTOMER_SCRIPT = """
import json
try:
    import fi
    fi_importable = True
except ImportError:
    fi_importable = False
from opentelemetry.sdk.resources import Resource
import agent_tools
attributes = dict(
    Resource(attributes={"project_name": "theirs", "service.name": "svc"}).attributes
)
print(json.dumps({
    "fi_importable": fi_importable,
    "attributes": attributes,
    "tool": agent_tools.get_weather("Paris"),
}))
"""


def test_livekit_hook_and_mark_hook_share_one_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc_tmp = tmp_path / "proc-tmp"
    proc_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(proc_tmp))
    python = _interpreter_without_fi(tmp_path / "venv")
    site = _opentelemetry_only_site(tmp_path / "otel-site")
    # The repository's own `sitecustomize.py`, which our file shadows and so must hand on to.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "sitecustomize.py").write_text(
        "import os\n"
        "with open(os.environ['REPO_HOOK_LOG'], 'a') as log:\n"
        "    log.write(__name__ + '\\n')\n"
    )
    repo_log = tmp_path / "repo-hook.log"
    environment = {
        "PYTHONPATH": os.pathsep.join([str(site), str(repo)]),
        "REPO_HOOK_LOG": str(repo_log),
        "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl",
        "ALK_TOOL_TRACE_BINDINGS": json.dumps(
            [
                {
                    "name": "get_weather",
                    "module": "agent_tools",
                    "callable": "get_weather",
                }
            ]
        ),
    }

    def run(captured: dict[str, Any]) -> subprocess.CompletedProcess:
        (captured["cwd"] / "agent_tools.py").write_text(
            "def get_weather(location):\n    return f'sunny in {location}'\n"
        )
        return subprocess.run(
            captured["argv"],
            cwd=captured["cwd"],
            env={**captured["env"], **_library_path_env()},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def trace_of(captured: dict[str, Any]) -> list[dict[str, Any]]:
        path = captured["world_dir"] / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    process = _source_process(
        name="agent",
        run_command=[str(python), "-c", _CUSTOMER_SCRIPT],
        environment=environment,
    )

    # Both hooks due: one `sitecustomize.py`, the LiveKit file, and both apply in an
    # interpreter that cannot import `fi`.
    captured = _spawn(tmp_path / "both", process, _EXPORT)
    assert (
        captured["world_dir"] / "sitecustomize.py"
    ).read_bytes() == _LIVEKIT_HOOK.read_bytes()
    result = run(captured)
    assert result.returncode == 0, result.stderr
    assert repo_log.read_text().splitlines() == ["_alk_chained_sitecustomize"]
    reported = json.loads(result.stdout)
    assert reported["fi_importable"] is False
    assert reported["attributes"] == {
        "project_name": "Our Agent",
        "service.name": "svc",
        "fi.simulation.origin": "simulation",
        "fi.simulation.job_id": "job-1",
        "fi.simulation.run_id": "run-1",
    }
    assert result.stderr.splitlines() == ["simulation mark hook: applied"]
    assert any(
        record["name"] == "get_weather" and record["output"] == "sunny in Paris"
        for record in trace_of(captured)
    )

    # The mark module missing: the LiveKit hook still applies and the mark is simply not made.
    (captured["world_dir"] / "simulation_mark_bootstrap.py").unlink()
    (captured["world_dir"] / "calls.jsonl").unlink()
    result = run(captured)
    assert result.returncode == 0, result.stderr
    reported = json.loads(result.stdout)
    assert reported["attributes"] == {"project_name": "theirs", "service.name": "svc"}
    assert result.stderr == ""
    assert any(
        record["name"] == "get_weather" and record["output"] == "sunny in Paris"
        for record in trace_of(captured)
    )

    # Without LiveKit's markers the small file does the same job in the same interpreter.
    small = _source_process(
        name="agent",
        run_command=[str(python), "-c", _CUSTOMER_SCRIPT],
        environment={
            "PYTHONPATH": environment["PYTHONPATH"],
            "REPO_HOOK_LOG": str(repo_log),
        },
    )
    captured = _spawn(tmp_path / "small", small, _EXPORT)
    repo_log.unlink()
    result = run(captured)
    assert result.returncode == 0, result.stderr
    assert repo_log.read_text().splitlines() == ["_alk_chained_sitecustomize"]
    assert json.loads(result.stdout)["attributes"]["project_name"] == "Our Agent"
    assert result.stderr.splitlines() == ["simulation mark hook: applied"]


_BROKEN_MARK_MODULES = {
    "syntax_error": "def broken(:\n",
    "install_raises": "def install():\n    raise RuntimeError('do-not-log-this')\n",
    "import_error": "import module_that_does_not_exist\n",
}
_TRACED_SCRIPT = "import agent_tools; print(agent_tools.get_weather('Paris'))"


def _run_spawned(captured: dict[str, Any]) -> subprocess.CompletedProcess:
    (captured["cwd"] / "agent_tools.py").write_text(
        "def get_weather(location):\n    return f'sunny in {location}'\n"
    )
    return subprocess.run(
        captured["argv"],
        cwd=captured["cwd"],
        env={**captured["env"], **_library_path_env()},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _replace_mark_module(world: Path, source: str) -> None:
    module = world / "simulation_mark_bootstrap.py"
    module.unlink()
    module.write_text(source)


@pytest.mark.parametrize("source", sorted(_BROKEN_MARK_MODULES))
def test_livekit_hook_keeps_tracing_and_says_so_when_the_mark_module_is_broken(
    tmp_path: Path, source: str
) -> None:
    process = _source_process(
        name="agent",
        run_command=[sys.executable, "-c", _TRACED_SCRIPT],
        environment={
            "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl",
            "ALK_TOOL_TRACE_BINDINGS": json.dumps(
                [
                    {
                        "name": "get_weather",
                        "module": "agent_tools",
                        "callable": "get_weather",
                    }
                ]
            ),
        },
    )
    captured = _spawn(tmp_path, process, _EXPORT)
    world = captured["world_dir"]
    assert (world / "sitecustomize.py").read_bytes() == _LIVEKIT_HOOK.read_bytes()
    _replace_mark_module(world, _BROKEN_MARK_MODULES[source])

    result = _run_spawned(captured)

    # The process runs and its tool call is still traced; the one fixed line says the mark
    # is not made, and nothing of the module or its error.
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "sunny in Paris"
    assert result.stderr == "simulation mark hook: failed\n"
    records = [
        json.loads(line) for line in (world / "calls.jsonl").read_text().splitlines()
    ]
    assert any(
        record["name"] == "get_weather" and record["output"] == "sunny in Paris"
        for record in records
    )


@pytest.mark.parametrize("source", sorted(_BROKEN_MARK_MODULES))
def test_small_mark_hook_says_so_when_the_mark_module_is_broken(
    tmp_path: Path, source: str
) -> None:
    process = _source_process(
        name="agent",
        run_command=[sys.executable, "-c", _TRACED_SCRIPT],
    )
    captured = _spawn(tmp_path, process, _EXPORT)
    world = captured["world_dir"]
    assert sorted(path.name for path in world.iterdir()) == [
        "node_hook_programs.cjs",
        "simulation_mark_bootstrap.py",
        "simulation_mark_node.cjs",
        "simulation_measure.py",
        "simulation_worker_events.py",
        "sitecustomize.py",
    ]
    _replace_mark_module(world, _BROKEN_MARK_MODULES[source])

    result = _run_spawned(captured)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "sunny in Paris"
    assert result.stderr == "simulation mark hook: failed\n"


_EXPORT_HEADERS = "OTEL_EXPORTER_OTLP_TRACES_HEADERS"


def _provision_from_job_json(
    tmp_path: Path,
    customer_code_environment: object,
    egress_allowed_hosts: list[str] | None = None,
) -> tuple[
    list[tuple[list[str], dict[str, str]]], list[tuple[list[str], dict[str, str]]]
]:
    """Provision two worlds of a bundle whose secrets hold an export alias and a target
    provider's, with `job.json` carrying `customer_code_environment` as given; returns what
    the runner started and what the build steps ran with (`argv`, `env`)."""
    headers = _EXPORT_HEADERS
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "job_id": "job-1",
                "agent": {
                    "secret_refs": {
                        "LIVEKIT_API_KEY": {
                            "manager": "platform-vault",
                            "key": "LIVEKIT_API_KEY",
                            "purpose": "target_provider",
                        },
                        headers: {
                            "manager": "platform-config",
                            "key": headers,
                            "purpose": "observability_export",
                        },
                    }
                },
                "metadata": {
                    "customer_code_environment": customer_code_environment,
                    **(
                        {"egress_allowed_hosts": egress_allowed_hosts}
                        if egress_allowed_hosts is not None
                        else {}
                    ),
                },
            }
        )
    )
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps(
            {
                "LIVEKIT_API_KEY": "customer-livekit",
                headers: "X-Api-Key=a,X-Secret-Key=b",
            }
        )
    )
    spawned: list[tuple[list[str], dict[str, str]]] = []
    built: list[tuple[list[str], dict[str, str]]] = []

    def runner(argv, *, cwd, env, log_path, user=None, group=None):
        spawned.append((list(argv), dict(env)))
        return FakeHandle()

    def sync_run(argv, **kwargs):
        built.append((list(argv), dict(kwargs.get("env") or {})))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider(
        secrets_path=secrets_path, runner=runner, sync_run=sync_run
    )
    asyncio.run(
        provider.provision(
            _manifest(),
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )

    return spawned, built


def test_mark_read_from_job_json_reaches_every_source_process(tmp_path: Path) -> None:
    """The whole chain a hosted run takes: `job.json` -> `provision` -> `SpawnContext` ->
    `spawn_world` -> `spawn_source_process`, for every world and every customer process."""
    headers = _EXPORT_HEADERS
    customer_code_environment = {
        **_EXPORT,
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://collector.example/v1/traces",
    }
    spawned, built = _provision_from_job_json(tmp_path, customer_code_environment)

    customer = {
        "tools-api": ["node", "server.js"],
        "agent": ["python3", "agent.py"],
    }
    seen = [(argv, env) for argv, env in spawned if argv in customer.values()]
    # Two worlds, two customer processes each (a world may be spawned more than once).
    assert {argv[0] for argv, _ in seen} == {"node", "python3"}
    assert len({env["PYTHONPATH"] for _, env in seen}) == 4
    for argv, env in seen:
        assert env["OTEL_RESOURCE_ATTRIBUTES"] == _MARK
        assert env["FI_SIMULATION_EXPORT"] == "our_keys"
        assert (
            env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
            == "https://collector.example/v1/traces"
        )
        # The export key reaches the process that claims nothing as well as the one that
        # claims the target provider's.
        assert env[headers] == "X-Api-Key=a,X-Secret-Key=b"
        assert ("LIVEKIT_API_KEY" in env) is (argv == customer["agent"])
        world = Path(env["PYTHONPATH"].split(os.pathsep)[0])
        assert (world / "sitecustomize.py").is_file()
        assert (world / "simulation_mark_bootstrap.py").is_file()

    # Build steps ran, and none of them saw any of it: not a name of the platform's dict, not
    # an export alias, not the hook's path change.
    build_steps = (["npm", "ci"], ["pip", "install", "-r", "requirements.txt"])
    steps = [env for argv, env in built if argv in build_steps]
    assert len(steps) == 2
    for env in steps:
        # A captured environment that is a real one, so the absences below mean something.
        assert "PATH" in env
        for name in (
            *customer_code_environment,
            headers,
            "LIVEKIT_API_KEY",
            "PYTHONPATH",
        ):
            assert name not in env


def test_a_controlled_run_points_only_the_agent_at_the_refusing_proxy(tmp_path: Path) -> None:
    """`job.json` naming the allowed hosts gives the agent process HTTP(S)_PROXY at a refusing proxy and NO_PROXY
    covering loopback, the world's own hosts and every allowed domain; without it nothing changes."""
    allowed = ["api.openai.com", "*.hf.co", "platform.example"]
    controlled = tmp_path / "controlled"
    controlled.mkdir()
    spawned, _ = _provision_from_job_json(controlled, {}, allowed)
    agents = [env for argv, env in spawned if argv == ["python3", "agent.py"]]
    tools = [env for argv, env in spawned if argv == ["node", "server.js"]]
    assert agents and tools
    for env in agents:
        assert env["HTTP_PROXY"] == env["HTTPS_PROXY"] == env["https_proxy"]
        assert env["NODE_USE_ENV_PROXY"] == "1"
        assert env["HTTP_PROXY"].startswith("http://127.0.0.1:")
        excluded = env["NO_PROXY"].split(",")
        assert env["no_proxy"] == env["NO_PROXY"]
        for host in ("localhost", "127.0.0.1", "::1", "api.openai.com", ".hf.co", "platform.example"):
            assert host in excluded
    # Each world has its own proxy, so a refusal lands in that world's action log.
    assert len({env["HTTP_PROXY"] for env in agents}) == 2
    for env in tools:
        assert "HTTP_PROXY" not in env and "NO_PROXY" not in env

    unrestricted = tmp_path / "unrestricted"
    unrestricted.mkdir()
    spawned, _ = _provision_from_job_json(unrestricted, {})
    for argv, env in spawned:
        assert "HTTP_PROXY" not in env and "HTTPS_PROXY" not in env and "NO_PROXY" not in env


@pytest.mark.parametrize(
    "malformed",
    [[], None, {"FI_SIMULATION_EXPORT": 1}],
    ids=["list", "null", "non_string_value"],
)
def test_a_malformed_customer_code_environment_in_job_json_injects_no_export_key(
    tmp_path: Path, malformed: object
) -> None:
    spawned, _ = _provision_from_job_json(tmp_path, malformed)

    customer = (["node", "server.js"], ["python3", "agent.py"])
    seen = [env for argv, env in spawned if argv in customer]
    assert len(seen) >= 4
    for env in seen:
        assert _EXPORT_HEADERS not in env
        assert "FI_SIMULATION_EXPORT" not in env
        assert "OTEL_RESOURCE_ATTRIBUTES" not in env
        # No hook either: nothing on the path holds the files that would mark the process.
        for entry in filter(None, env.get("PYTHONPATH", "").split(os.pathsep)):
            assert not (Path(entry) / "sitecustomize.py").exists()
            assert not (Path(entry) / "simulation_mark_bootstrap.py").exists()


@pytest.mark.parametrize(
    "document, expected",
    [
        (None, {}),
        (b"not json", {}),
        (b"\xff\xfe\x00", {}),
        (b"[]", {}),
        (b"{}", {}),
        (b'{"metadata": []}', {}),
        (b'{"metadata": {}}', {}),
        (b'{"metadata": {"customer_code_environment": []}}', {}),
        (b'{"metadata": {"customer_code_environment": null}}', {}),
        (b'{"metadata": {"customer_code_environment": {}}}', {}),
        (
            b'{"metadata": {"customer_code_environment": {"FI_SIMULATION_EXPORT": 1}}}',
            {},
        ),
        (
            b'{"metadata": {"customer_code_environment": {"A": "x", "B": null}}}',
            {},
        ),
        (
            b'{"metadata": {"customer_code_environment": {"A_B": "x", "FI_SIMULATION_EXPORT": "our_keys"}}}',
            {"A_B": "x", "FI_SIMULATION_EXPORT": "our_keys"},
        ),
    ],
)
def test_customer_code_environment_is_empty_unless_job_json_holds_a_dict_of_strings(
    tmp_path: Path, document: bytes | None, expected: dict[str, str]
) -> None:
    if document is not None:
        (tmp_path / "job.json").write_bytes(document)
    assert pr._read_customer_code_environment(tmp_path) == expected


@pytest.mark.parametrize(
    "value",
    [
        [],
        None,
        "text",
        {"TEST_KEY_NAME": 7, "TEST_OTHER": "test-value-text"},
        {"TEST_KEY_NAME": "test-value-text", "TEST_OTHER": None},
    ],
)
def test_a_malformed_customer_code_environment_is_ignored_with_one_warning_that_names_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, value: object
) -> None:
    (tmp_path / "job.json").write_text(
        json.dumps({"metadata": {"customer_code_environment": value}})
    )
    with caplog.at_level("WARNING", logger=pr.logger.name):
        assert pr._read_customer_code_environment(tmp_path) == {}
    warnings = [record for record in caplog.records if record.name == pr.logger.name]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert (
        message
        == "the job's customer code environment is not a map of text to text; ignored"
    )
    # Neither the key of the setting nor anything the customer's environment held is logged.
    for forbidden in (
        "customer_code_environment",
        "TEST_KEY_NAME",
        "TEST_OTHER",
        "test-value-text",
    ):
        assert forbidden not in message


@pytest.mark.parametrize(
    "document",
    [
        None,
        b"not json",
        b"[]",
        b"{}",
        b'{"metadata": []}',
        b'{"metadata": {}}',
        b'{"metadata": {"other": 1}}',
        b'{"metadata": {"customer_code_environment": {}}}',
    ],
)
def test_a_missing_file_metadata_or_key_is_not_worth_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, document: bytes | None
) -> None:
    if document is not None:
        (tmp_path / "job.json").write_bytes(document)
    with caplog.at_level("WARNING", logger=pr.logger.name):
        assert pr._read_customer_code_environment(tmp_path) == {}
    assert [record for record in caplog.records if record.name == pr.logger.name] == []


def test_the_job_metadata_model_types_the_customer_code_environment() -> None:
    typed = HarnessJobMetadata.model_validate({"customer_code_environment": {"A": "x"}})
    assert typed.customer_code_environment == {"A": "x"}
    assert HarnessJobMetadata.model_validate({}).customer_code_environment == {}
    # An entry the model does not name is not its business.
    assert (
        HarnessJobMetadata.model_validate(
            {"execution_manifest": [1]}
        ).customer_code_environment
        == {}
    )


@pytest.mark.parametrize(
    "value",
    [[], None, "text", {"A": 1}, {"A": None}],
    ids=["list", "null", "text", "non_string_value", "null_value"],
)
def test_the_job_metadata_model_rejects_a_customer_code_environment_of_the_wrong_shape(
    value: object,
) -> None:
    with pytest.raises(ValidationError):
        HarnessJobMetadata.model_validate({"customer_code_environment": value})


def _platform_write(payload: dict[str, Any], mark: dict[str, str]) -> dict[str, Any]:
    """The platform's write of the mark into a job document.

    A line-for-line copy of `_with_simulation_mark` in future-agi
    `futureagi/simulate/services/hosted_harness_gateway.py`. This repository cannot see that
    file, so a change there must be mirrored here by hand; a change on this side (the key, the
    model, the reader) fails `test_the_platforms_job_json_write_is_read_as_written`.
    """
    document = dict(payload)
    metadata = dict(document.get("metadata") or {})
    metadata["customer_code_environment"] = dict(mark)
    document["metadata"] = metadata
    return document


@pytest.mark.parametrize(
    "payload",
    [
        {"job_id": "job-1", "metadata": {"execution_manifest": "x"}},
        {"job_id": "job-1"},
    ],
    ids=["with_metadata", "no_metadata"],
)
def test_the_platforms_job_json_write_is_read_as_written(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, payload: dict[str, Any]
) -> None:
    mark = {
        "OTEL_RESOURCE_ATTRIBUTES": _MARK,
        "FI_SIMULATION_EXPORT": "our_keys",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://collector.example/v1/traces",
    }
    (tmp_path / "job.json").write_text(json.dumps(_platform_write(payload, mark)))

    with caplog.at_level("WARNING", logger=pr.logger.name):
        assert pr._read_customer_code_environment(tmp_path) == mark
    assert [record for record in caplog.records if record.name == pr.logger.name] == []
    # The write left the rest of the document's metadata as it was.
    written = json.loads((tmp_path / "job.json").read_text())
    assert written["job_id"] == "job-1"
    assert {
        key: value
        for key, value in written["metadata"].items()
        if key != "customer_code_environment"
    } == (payload.get("metadata") or {})


def test_the_platforms_unmarked_job_json_write_is_read_as_no_environment(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "job.json").write_text(
        json.dumps(_platform_write({"job_id": "job-1"}, {}))
    )
    with caplog.at_level("WARNING", logger=pr.logger.name):
        assert pr._read_customer_code_environment(tmp_path) == {}
    assert [record for record in caplog.records if record.name == pr.logger.name] == []


def test_spawn_context_carries_no_customer_code_environment_by_default(
    tmp_path: Path,
) -> None:
    def context() -> pr.SpawnContext:
        return pr.SpawnContext(
            work_directory=tmp_path,
            port_plan=_solo_port_plan("svc"),
            credentials={},
            secret_values={},
            secret_purposes={},
        )

    assert context().customer_code_environment == {}
    assert (
        context().customer_code_environment is not context().customer_code_environment
    )


def test_call_file_variable_set_for_exporting_processes_only(tmp_path: Path) -> None:
    process = _source_process(name="agent")
    captured = _spawn(tmp_path / "export", process, _EXPORT)
    assert captured["env"]["FI_SIMULATION_CALL_FILE"] == str(
        pr.simulation_call_file(tmp_path / "export", 0)
    )

    for index, environment in enumerate(
        (None, {}, {"OTEL_RESOURCE_ATTRIBUTES": _MARK})
    ):
        env = _spawn(tmp_path / f"no-mode-{index}", process, environment)["env"]
        assert "FI_SIMULATION_CALL_FILE" not in env

    provisioned = tmp_path / "provisioned"
    provisioned.mkdir()
    spawned, built = _provision_from_job_json(provisioned, {**_EXPORT})
    customer = (["node", "server.js"], ["python3", "agent.py"])
    named = {
        env["FI_SIMULATION_CALL_FILE"] for argv, env in spawned if argv in customer
    }
    assert named == {
        str(pr.simulation_call_file(provisioned, index)) for index in (0, 1)
    }
    steps = [env for argv, env in built if argv[0] in ("npm", "pip")]
    assert steps and all("FI_SIMULATION_CALL_FILE" not in env for env in steps)


def _clone_provider(strategies, *, shared=True):
    store = types.SimpleNamespace
    provider = pr.ProcessRuntimeProvider()
    provider._manifest = store(
        seed=store(
            stores=[
                store(capability=f"db{index}", baseline=store(strategy=strategy))
                for index, strategy in enumerate(strategies)
            ]
        ),
        capabilities={
            f"db{index}": store(service=f"postgres{index}")
            for index in range(len(strategies))
        },
    )
    statements = []
    provider._context = store(
        credentials={"postgres0": store(username="harness", password="pw")},
        port_plan=store(port_for=lambda name, world_index: 14000),
        sql_runner=lambda **kwargs: statements.append(kwargs["statement"]) or [],
        require_declared_user=False,
    )
    provider._build_output = store(
        stores=[store(process_name="postgres0", baseline_reference="baseline_t")]
    )
    provider._job_shared_handles = {"postgres0": object()} if shared else {}
    runtime = pr.EnvironmentRuntime(
        runtime_id="r",
        world_index=0,
        bundle_digest="d",
        state=pr.RuntimeState.READY,
        endpoints={
            "db": pr.RuntimeEndpoint(
                capability="db0",
                protocol="postgres",
                address="postgresql://harness:p%40w@localhost:14000/w0",
            ),
            "api": pr.RuntimeEndpoint(
                capability="api", protocol="http", address="http://localhost:15001"
            ),
        },
    )
    return provider, runtime, statements


def test_clone_world_database_points_a_copy_at_a_fresh_baseline_clone():
    provider, runtime, statements = _clone_provider([pr.BaselineStrategy.TEMPLATE_DATABASE])

    lane = asyncio.run(provider.clone_world_database(runtime, "lane3"))

    assert lane.endpoints["db"].address == "postgresql://harness:p%40w@localhost:14000/lane3"
    assert lane.endpoints["api"] == runtime.endpoints["api"]
    assert runtime.endpoints["db"].address.endswith("/w0")
    assert statements[1:] == [
        'DROP DATABASE IF EXISTS "lane3"',
        pr._NORMALISE_MEMBERSHIPS,
        'CREATE DATABASE "lane3" TEMPLATE "baseline_t"',
    ]


@pytest.mark.parametrize(
    "strategies,shared",
    [
        ([pr.BaselineStrategy.DATADIR_COPY], True),
        ([pr.BaselineStrategy.TEMPLATE_DATABASE] * 2, True),
        ([pr.BaselineStrategy.TEMPLATE_DATABASE], False),
    ],
)
def test_clone_world_database_declines_every_other_world_shape(strategies, shared):
    provider, runtime, statements = _clone_provider(strategies, shared=shared)

    assert asyncio.run(provider.clone_world_database(runtime, "lane0")) is None
    assert statements == []


def test_can_snapshot_world_database_matches_single_job_shared_template_postgres():
    provider, runtime, _ = _clone_provider([pr.BaselineStrategy.TEMPLATE_DATABASE], shared=True)
    assert provider.can_snapshot_world_database(runtime) is True
    # Also enabled under per-user isolation (unlike authoring lanes, judge clones preserve store_role).
    provider._context.require_declared_user = True
    assert provider.can_snapshot_world_database(runtime) is True

    for strategies, shared in (
        ([pr.BaselineStrategy.DATADIR_COPY], True),
        ([pr.BaselineStrategy.TEMPLATE_DATABASE] * 2, True),
        ([pr.BaselineStrategy.TEMPLATE_DATABASE], False),
    ):
        other_provider, other_runtime, _ = _clone_provider(strategies, shared=shared)
        assert other_provider.can_snapshot_world_database(other_runtime) is False


def test_build_failure_retains_redacted_output_and_late_error(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    retained = []
    secret = "private-provider-value-123456"

    def fake_run(step, **kwargs):
        return subprocess.CompletedProcess(
            step,
            1,
            stdout="build stdout",
            stderr="prefix\n" * 1000 + secret + "\nnode-gyp: make is missing",
        )

    with pytest.raises(pr.ProcessRuntimeError) as caught:
        pr.build_process_tree(
            _source_process(
                working_directory="svc", build_commands=[["bun", "install"]]
            ),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            secret_values={"API_KEY": secret},
            retain_process_log=lambda path: retained.append(path.read_text()),
        )
    assert "make is missing" in str(caught.value)
    assert secret not in str(caught.value)
    assert len(retained) == 1 and "make is missing" in retained[0]
    assert secret not in retained[0] and "<redacted>" in retained[0]
    assert len(retained[0]) <= 8192


def test_build_timeout_retains_partial_output(tmp_path: Path) -> None:
    (tmp_path / "source" / "svc").mkdir(parents=True)
    retained = []

    def fake_run(step, **kwargs):
        raise subprocess.TimeoutExpired(
            step, 5, output=b"partial install output", stderr=b"last compiler line"
        )

    with pytest.raises(pr.ProcessRuntimeError, match="last compiler line"):
        pr.build_process_tree(
            _source_process(
                working_directory="svc", build_commands=[["bun", "install"]]
            ),
            source_root=tmp_path / "source",
            build_root=tmp_path / "build",
            run=fake_run,
            retain_process_log=lambda path: retained.append(path.read_text()),
            build_step_timeout_seconds=5,
            secret_values={},
        )
    assert len(retained) == 1
    assert "partial install output" in retained[0]


def test_build_pipeline_preserves_logs_after_workspace_cleanup(tmp_path: Path) -> None:
    import shutil
    from fi.alk.harness.process_diagnostics import retain_process_log

    source = tmp_path / "source"
    source.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    destination = tmp_path / "retained"
    secret = "native-build-secret-234567"
    process = _source_process(
        build_commands=[
            [
                sys.executable,
                "-c",
                "import sys; print('build started'); print('compiler failure: "
                + secret
                + "',file=sys.stderr); sys.exit(1)",
            ]
        ]
    )
    manifest = _manifest().model_copy(update={"processes": [process]})
    context = pr.SpawnContext(
        work_directory=work,
        port_plan=pr.plan_ports(_manifest(), instances=1),
        credentials={},
        secret_values={"API_KEY": secret},
        secret_purposes={},
        retain_process_log=lambda path: retain_process_log(
            path, work=work, destination=destination, secrets={"API_KEY": secret}
        ),
    )
    with pytest.raises(pr.ProcessRuntimeError, match="compiler failure"):
        pr.build_process_trees(manifest, source_root=source, context=context)
    shutil.rmtree(work)
    logs = list((destination / "process-logs").glob("*.log"))
    assert len(logs) == 1
    text = logs[0].read_text()
    assert "build started" in text and "compiler failure" in text
    assert secret not in text and "<redacted>" in text


def test_build_retries_retain_only_failed_attempts(tmp_path: Path) -> None:
    (tmp_path / "source").mkdir()
    retained = []
    results = iter(
        [
            subprocess.CompletedProcess(
                ["bun"], 1, stderr="Temporary failure in name resolution"
            ),
            subprocess.CompletedProcess(
                ["bun"], 0, stdout="native dependency built successfully"
            ),
        ]
    )
    pr.build_process_tree(
        _source_process(build_commands=[["bun", "install"]]),
        source_root=tmp_path / "source",
        build_root=tmp_path / "build",
        run=lambda *args, **kwargs: next(results),
        sleep=lambda _: None,
        secret_values={},
        retain_process_log=lambda path: retained.append(path.read_text()),
    )
    assert len(retained) == 1
    assert "Temporary failure" in retained[0] and "attempt 1" in retained[0]


def test_build_evidence_omits_unknown_credential_context(tmp_path: Path) -> None:
    retained = []
    evidence = pr._build_step_evidence(
        "unknown-sensitive-stdout",
        "unknown-sensitive-stderr",
        step=["installer", "unknown-sensitive-command"],
        process="agent",
        attempt=0,
        directory=tmp_path,
        secret_values=None,
        retain_log=lambda path: retained.append(path.read_text()),
    )
    assert "credential context unavailable" in evidence
    assert "unknown-sensitive" not in evidence
    assert retained == [evidence]


def test_native_config_is_private_runtime_file_and_environment_on_every_spawn(tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    (build / "owned.txt").write_text("source")
    script = """import json, os, pathlib, stat
p = pathlib.Path('settings/runtime.env')
values = {k: json.loads(v) for k, v in (line.split('=', 1) for line in p.read_text().splitlines())}
assert values == {'MODE': 'testing', 'API_KEY': os.environ['SUPPLIED_KEY']}
assert os.environ['API_KEY'] == values['API_KEY']
assert os.environ['MODE'] == 'testing'
assert stat.S_IMODE(p.stat().st_mode) == 0o600
assert pathlib.Path('state').is_dir()
print('configured')
"""
    process = _source_process(
        run_command=["python3", "-c", script],
        secret_purposes=["target_provider"],
        config_files={
            "settings/runtime.env": {
                "values": {"MODE": "testing"},
                "secret_aliases": {"API_KEY": "SUPPLIED_KEY"},
            }
        },
        directories=["state"],
    )
    assert "private-value" not in process.model_dump_json()
    for index in (0, 1, 0):
        spawned = pr.spawn_source_process(
            process,
            build_dir=build,
            world_dir=tmp_path / f"world-{index}",
            world_index=index,
            port_plan=_solo_port_plan("svc"),
            configuration_addresses={},
            secret_values={"SUPPLIED_KEY": "private-value"},
            secret_purposes={"SUPPLIED_KEY": "target_provider"},
        )
        _reap(spawned.handle)
        assert spawned.handle.captured_output() == "configured\n"
    assert not (build / "settings").exists()
    assert (build / "owned.txt").read_text() == "source"


def test_native_config_literal_yields_to_user_supplied_secret(tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    script = """
import json, os, pathlib
values = {
    k: json.loads(v)
    for k, v in (line.split('=', 1) for line in pathlib.Path('.env').read_text().splitlines())
}
assert values == {
    'MODE': 'testing',
    'MODEL': 'openai/gemini-3.7-flash',
    'OPENAI_API_KEY': 'agentcc-secret',
}
assert os.environ['MODEL'] == 'openai/gemini-3.7-flash'
assert os.environ['MODE'] == 'testing'
assert os.environ['OPENAI_API_KEY'] == 'agentcc-secret'
print('user-model-won')
"""
    process = _source_process(
        run_command=["python3", "-c", script],
        secret_purposes=["target_provider"],
        config_files={
            ".env": {
                "values": {"MODEL": "openai/gpt-4o-mini", "MODE": "testing"},
                "secret_aliases": {"OPENAI_API_KEY": "OPENAI_API_KEY"},
            }
        },
    )
    spawned = pr.spawn_source_process(
        process,
        build_dir=build,
        world_dir=tmp_path / "world-0",
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={
            "MODEL": "openai/gemini-3.7-flash",
            "OPENAI_API_KEY": "agentcc-secret",
        },
        secret_purposes={
            "MODEL": "target_provider",
            "OPENAI_API_KEY": "target_provider",
        },
    )
    _reap(spawned.handle)
    assert spawned.handle.captured_output() == "user-model-won\n"


def test_native_config_explicit_alias_reads_its_source_not_same_name_secret(tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    script = """
import json, os, pathlib
values = {
    k: json.loads(v)
    for k, v in (line.split('=', 1) for line in pathlib.Path('.env').read_text().splitlines())
}
assert values == {'API_KEY': 'private'}
assert os.environ['API_KEY'] == 'private'
print('alias-won')
"""
    process = _source_process(
        run_command=["python3", "-c", script],
        secret_purposes=["target_provider"],
        config_files={
            ".env": {
                "secret_aliases": {"API_KEY": "SUPPLIED_KEY"},
            }
        },
    )
    spawned = pr.spawn_source_process(
        process,
        build_dir=build,
        world_dir=tmp_path / "world-0",
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={"API_KEY": "other", "SUPPLIED_KEY": "private"},
        secret_purposes={"API_KEY": "target_provider", "SUPPLIED_KEY": "target_provider"},
    )
    _reap(spawned.handle)
    assert spawned.handle.captured_output() == "alias-won\n"


def test_materialize_config_resources_empty_secret_keeps_literal_and_address_wins(tmp_path):
    from fi.alk.harness.contract import RuntimeConfigFile
    from fi.alk.harness.runtime_files import materialize_config_resources

    env = materialize_config_resources(
        tmp_path,
        {
            ".env": RuntimeConfigFile(
                values={
                    "MODEL": "openai/gpt-4o-mini",
                    "DATABASE_URL": "{{WORLD_DATABASE_URL}}",
                }
            )
        },
        [],
        {"MODEL": "", "DATABASE_URL": "postgresql://customer-host/db"},
        {"DATABASE_URL": "postgresql://world-host/db"},
    )
    assert env == {
        "MODEL": "openai/gpt-4o-mini",
        "DATABASE_URL": "postgresql://world-host/db",
    }
    parsed = {
        k: json.loads(v)
        for k, v in (
            line.split("=", 1) for line in (tmp_path / ".env").read_text().splitlines()
        )
    }
    assert parsed == env


@pytest.mark.parametrize(
    "bad_value",
    ["line1\nline2", "null\x00byte", "${OTHER_SECRET}", "x" * 70000],
)
def test_materialize_config_resources_rejects_invalid_supplied_override(tmp_path, bad_value):
    from fi.alk.harness.contract import RuntimeConfigFile
    from fi.alk.harness.runtime_files import materialize_config_resources

    with pytest.raises(OSError):
        materialize_config_resources(
            tmp_path,
            {".env": RuntimeConfigFile(values={"MODEL": "openai/gpt-4o-mini"})},
            [],
            {"MODEL": bad_value},
            {},
        )
    assert not (tmp_path / ".env").exists()


def test_native_config_provisioner_endpoint_not_overwritten_by_user_secret(tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    script = """
import json, os, pathlib
values = {
    k: json.loads(v)
    for k, v in (line.split('=', 1) for line in pathlib.Path('.env').read_text().splitlines())
}
assert values['TOOLS_API_URL'] == 'http://fallback:9000'
assert 'harness:8787' not in pathlib.Path('.env').read_text()
assert os.environ['TOOLS_API_URL'] == 'http://127.0.0.1:18787'
print('endpoint-safe')
"""
    process = _source_process(
        run_command=["python3", "-c", script],
        environment={"TOOLS_API_URL": "{{TOOLS_API_URL}}"},
        secret_purposes=["target_provider"],
        config_files={
            ".env": {
                "values": {"TOOLS_API_URL": "http://fallback:9000"},
            }
        },
    )
    spawned = pr.spawn_source_process(
        process,
        build_dir=build,
        world_dir=tmp_path / "world-0",
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={"TOOLS_API_URL": "http://127.0.0.1:18787"},
        secret_values={"TOOLS_API_URL": "http://harness:8787"},
        secret_purposes={"TOOLS_API_URL": "target_provider"},
    )
    _reap(spawned.handle)
    assert spawned.handle.captured_output() == "endpoint-safe\n"


def test_native_config_configuration_address_not_overwritten_when_undeclared_in_env(
    tmp_path,
):
    build = tmp_path / "build"
    build.mkdir()
    script = """
import json, os, pathlib
values = {
    k: json.loads(v)
    for k, v in (line.split('=', 1) for line in pathlib.Path('.env').read_text().splitlines())
}
assert values['TOOLS_API_URL'] == 'http://fallback:9000'
assert 'harness:8787' not in pathlib.Path('.env').read_text()
assert os.environ['TOOLS_API_URL'] == 'http://fallback:9000'
print('undeclared-endpoint-safe')
"""
    process = _source_process(
        run_command=["python3", "-c", script],
        secret_purposes=["target_provider"],
        config_files={
            ".env": {
                "values": {"TOOLS_API_URL": "http://fallback:9000"},
            }
        },
    )
    spawned = pr.spawn_source_process(
        process,
        build_dir=build,
        world_dir=tmp_path / "world-0",
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={"TOOLS_API_URL": "http://127.0.0.1:18787"},
        secret_values={"TOOLS_API_URL": "http://harness:8787"},
        secret_purposes={"TOOLS_API_URL": "target_provider"},
    )
    _reap(spawned.handle)
    assert spawned.handle.captured_output() == "undeclared-endpoint-safe\n"


def test_native_config_literal_ignores_observability_export_secret(tmp_path):
    build = tmp_path / "build"
    build.mkdir()
    script = """
import json, pathlib
values = {
    k: json.loads(v)
    for k, v in (line.split('=', 1) for line in pathlib.Path('.env').read_text().splitlines())
}
assert values == {
    'FI_API_KEY': 'placeholder',
    'MODEL': 'openai/gemini-3.7-flash',
}
assert 'platform-export-secret' not in pathlib.Path('.env').read_text()
print('obs-secret-excluded')
"""
    process = _source_process(
        run_command=["python3", "-c", script],
        secret_purposes=["target_provider"],
        config_files={
            ".env": {
                "values": {
                    "FI_API_KEY": "placeholder",
                    "MODEL": "openai/gpt-4o-mini",
                }
            }
        },
    )
    spawned = pr.spawn_source_process(
        process,
        build_dir=build,
        world_dir=tmp_path / "world-0",
        world_index=0,
        port_plan=_solo_port_plan("svc"),
        configuration_addresses={},
        secret_values={
            "FI_API_KEY": "platform-export-secret",
            "MODEL": "openai/gemini-3.7-flash",
        },
        secret_purposes={
            "FI_API_KEY": "observability_export",
            "MODEL": "target_provider",
        },
        customer_code_environment={"FI_SIMULATION_EXPORT": "1"},
    )
    _reap(spawned.handle)
    assert spawned.handle.captured_output() == "obs-secret-excluded\n"


@pytest.mark.parametrize(
    "problem", ["unknown_alias", "wrong_purpose", "source_file", "symlink"]
)
def test_native_config_rejects_unavailable_secret_and_source_overwrite(
    tmp_path, problem
):
    build = tmp_path / "build"
    build.mkdir()
    if problem == "source_file":
        (build / ".env").write_text("source-content")
    if problem == "symlink":
        (build / ".env").symlink_to(tmp_path / "outside.env")
    process = _source_process(
        secret_purposes=["target_provider"],
        config_files={".env": {"secret_aliases": {"API_KEY": "KEY"}}},
    )
    with pytest.raises(
        pr.ProcessRuntimeError, match="could not materialize runtime config"
    ):
        pr.spawn_source_process(
            process,
            build_dir=build,
            world_dir=tmp_path / "world",
            world_index=0,
            port_plan=_solo_port_plan("svc"),
            configuration_addresses={},
            secret_values={}
            if problem == "unknown_alias"
            else {"KEY": "private-value"},
            secret_purposes={
                "KEY": "source_checkout"
                if problem == "wrong_purpose"
                else "target_provider"
            },
        )
    assert not (tmp_path / "outside.env").exists()
    if problem == "source_file":
        assert (build / ".env").read_text() == "source-content"


@pytest.mark.parametrize("path", ["../outside.env", "/tmp/outside.env", ".git/config.env"])
def test_native_config_resource_path_rejects_escape_at_model_boundary(path):
    with pytest.raises(ValueError, match="runtime_resource_path_invalid"):
        _source_process(config_files={path: {"values": {"MODE": "test"}}})


def test_each_worker_gets_its_own_channel_token_per_world_written_where_the_tool_proxy_reads_it(tmp_path: Path) -> None:
    import json

    plan = pr.plan_ports(_manifest(), instances=2)

    def render(world: int, value: str) -> str:
        return pr.render_template(
            value,
            process_name="agent",
            world_index=world,
            world_dir=tmp_path / "worlds" / f"w{world}" / "agent",
            port_plan=plan,
            configuration_addresses={"TOOLS_API_URL": "http://proxy"},
        )

    lookup = render(0, "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_order_lookup}}")
    refund = render(0, "{{WORKER_CHANNEL_refund}}")
    # A second render of the same world (a restart) keeps the channel; another world gets its own.
    assert render(0, "{{TOOLS_API_URL}}/w/{{WORKER_CHANNEL_order_lookup}}") == lookup
    other = render(1, "{{WORKER_CHANNEL_refund}}")
    token = lookup.rsplit("/", 1)[-1]
    assert lookup.startswith("http://proxy/w/") and len(token) == 32 and len({token, refund, other}) == 3
    channels = json.loads((tmp_path / "worlds" / "w0" / "tool-proxy" / "worker-channels.json").read_text())
    assert channels == {token: "order_lookup", refund: "refund"}


def test_worker_channel_tokens_are_readable_by_their_owner_alone(tmp_path: Path) -> None:
    import stat

    pr.render_template(
        "{{WORKER_CHANNEL_refund}}",
        process_name="agent",
        world_index=0,
        world_dir=tmp_path / "worlds" / "w0" / "agent",
        port_plan=pr.plan_ports(_manifest(), instances=1),
        configuration_addresses={},
    )
    channels = tmp_path / "worlds" / "w0" / "tool-proxy" / "worker-channels.json"
    assert stat.S_IMODE(channels.stat().st_mode) == 0o600


# --- A repository's own `sitecustomize` runs once, whichever hook file the kit placed first ----

_GATEWAY_MARK = {"ALK_OPENAI_AGENTS_CHAT_COMPLETIONS": "1"}


def _repository_marker_hook(root: Path, body: str | None = None) -> tuple[Path, Path]:
    repo = root / "repo"
    repo.mkdir()
    marker = root / "repo-hook.log"
    (repo / "sitecustomize.py").write_text(
        body
        or (
            "import os\n"
            "with open(os.environ['REPO_HOOK_LOG'], 'a') as log:\n"
            "    log.write('ran\\n')\n"
        )
    )
    return repo, marker


def _start(captured: dict[str, Any], repo: Path, marker: Path, code: str = "pass"):
    env = {
        key: value
        for key, value in captured["env"].items()
        if not key.startswith(("OTEL_EXPORTER", "PYTHONVERBOSE"))
    }
    env["PYTHONPATH"] = os.pathsep.join([str(captured["world_dir"]), str(repo)])
    env["REPO_HOOK_LOG"] = str(marker)
    return subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


_CHAIN_AGAIN = (
    "import simulation_mark_bootstrap as m\n"
    "m._chain()\n"
)

# What the repository hook logged at start-up, before the test's own _chain() call.
_LOG_AT_START = (
    "import json, os\n"
    "with open(os.environ['REPO_HOOK_LOG']) as log:\n"
    "    print(json.dumps(log.read().splitlines()))\n"
)

_INSTALLED_STATE = (
    "import json, sys\n"
    "print(json.dumps([type(f).__name__ for f in sys.meta_path]))\n"
    "print(json.dumps(m._PATCHES, default=repr))\n"
)


@pytest.mark.parametrize(
    ("environment", "customer"),
    [
        pytest.param(dict(_GATEWAY_MARK), None, id="gateway_without_export"),
        pytest.param(
            {"HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl"}, None, id="traced_without_export"
        ),
        pytest.param(dict(_GATEWAY_MARK), _EXPORT, id="gateway_with_export"),
    ],
)
def test_a_repository_sitecustomize_runs_exactly_once(
    tmp_path: Path, environment: dict[str, str], customer: dict[str, str] | None
) -> None:
    captured = _spawn(
        tmp_path / "w", _source_process(environment=environment), customer
    )
    assert (captured["world_dir"] / "simulation_mark_bootstrap.py").is_file()
    repo, marker = _repository_marker_hook(tmp_path)
    result = _start(
        captured, repo, marker, _LOG_AT_START + _CHAIN_AGAIN + _INSTALLED_STATE
    )
    assert result.returncode == 0, result.stderr
    at_start, finders, patches = result.stdout.splitlines()
    # It ran at start-up, through the kit's chain, not through the test's own call.
    assert json.loads(at_start) == ["ran"]
    assert marker.read_text().splitlines() == ["ran"]
    # Where OpenTelemetry is installed (CI), a run with patches logs that they applied; nothing
    # else may reach stderr.
    assert set(result.stderr.splitlines()) <= {"simulation mark hook: applied"}
    if customer is None and "HARNESS_TOOL_TRACE" not in environment:
        assert result.stderr == ""
        # A gateway run without an export: install() does nothing but chain.
        assert "_MarkFinder" not in json.loads(finders)
        assert json.loads(patches) == {}
    elif customer is None:
        # A traced run without an export patches only the tracer.
        assert list(json.loads(patches)) == ["opentelemetry.sdk.trace"]


def test_a_failing_repository_hook_is_reported_and_the_kit_hook_still_traces(
    tmp_path: Path,
) -> None:
    captured = _spawn(
        tmp_path / "w",
        _source_process(
            environment={
                "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/calls.jsonl",
                "ALK_TOOL_TRACE_BINDINGS": json.dumps(
                    [{"name": "lookup", "module": "agent", "callable": "lookup"}]
                ),
            }
        ),
    )
    repo, marker = _repository_marker_hook(
        tmp_path, "raise RuntimeError('repository hook')\n"
    )
    (tmp_path / "agent.py").write_text("def lookup():\n    return 'found'\n")
    trace = captured["world_dir"] / "calls.jsonl"
    env = {**captured["env"], "PYTHONPATH": os.pathsep.join(
        [str(captured["world_dir"]), str(repo), str(tmp_path)]
    )}
    result = subprocess.run(
        [sys.executable, "-c", "import agent; print(agent.lookup())"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "found"
    assert "Error in sitecustomize" in result.stderr
    assert "RuntimeError: repository hook" in result.stderr
    assert "simulation mark hook: failed" not in result.stderr
    assert [json.loads(line)["name"] for line in trace.read_text().splitlines()] == [
        "lookup"
    ]


def test_without_a_repository_hook_nothing_is_said_or_run(tmp_path: Path) -> None:
    captured = _spawn(
        tmp_path / "w", _source_process(environment=dict(_GATEWAY_MARK))
    )
    repo = tmp_path / "empty"
    repo.mkdir()
    result = _start(captured, repo, tmp_path / "never.log")
    assert result.returncode == 0
    assert result.stderr == ""
    assert not (tmp_path / "never.log").exists()


def test_a_pythons_own_sitecustomize_runs_once_after_the_kit_hook(tmp_path: Path) -> None:
    captured = _spawn(
        tmp_path / "w", _source_process(environment=dict(_GATEWAY_MARK))
    )
    directory = tmp_path / "own-venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(directory)
    python = directory / "bin" / "python"
    site_dir = Path(
        subprocess.run(
            [str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": os.environ.get("PATH", ""), **_library_path_env()},
        ).stdout.strip()
    )
    (site_dir / "sitecustomize.py").write_text(
        "import os, sys\n"
        "with open(os.environ['REPO_HOOK_LOG'], 'a') as log:\n"
        "    log.write('own after-kit=%s\\n' % getattr(sys, '_alk_sitecustomize_chained', False))\n"
    )
    marker = tmp_path / "own-hook.log"
    env = {
        key: value
        for key, value in captured["env"].items()
        if not key.startswith(("OTEL_EXPORTER", "PYTHONVERBOSE"))
    }
    env["PYTHONPATH"] = str(captured["world_dir"])
    env["REPO_HOOK_LOG"] = str(marker)
    env.update(_library_path_env())
    result = subprocess.run(
        [str(python), "-c", "pass"], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    # The kit's hook came first (it had already set its flag), and the venv's own ran once.
    assert marker.read_text().splitlines() == ["own after-kit=True"]


def test_the_mark_module_is_written_only_beside_a_hook(tmp_path: Path) -> None:
    hooked = _spawn(tmp_path / "a", _source_process(environment=dict(_GATEWAY_MARK)))
    assert (hooked["world_dir"] / "simulation_mark_bootstrap.py").read_bytes() == (
        _MARK_HOOK.read_bytes()
    )
    bare = _spawn(tmp_path / "b", _source_process())
    assert not (bare["world_dir"] / "simulation_mark_bootstrap.py").exists()
    assert not (bare["world_dir"] / "sitecustomize.py").exists()


def test_the_agents_sdk_tracing_switch_alone_places_no_hook(tmp_path: Path) -> None:
    captured = _spawn(
        tmp_path / "w",
        _source_process(environment={"OPENAI_AGENTS_DISABLE_TRACING": "1"}),
    )
    assert captured["env"]["OPENAI_AGENTS_DISABLE_TRACING"] == "1"
    assert not (captured["world_dir"] / "sitecustomize.py").exists()


@pytest.mark.parametrize(
    ("agent_env", "traced_by"),
    [({}, "mcp-toolbox"), ({"HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl"}, "agent")],
    ids=["an older seal traces in its tools service", "the control service traces itself"],
)
def test_the_tool_trace_is_read_from_the_process_that_writes_it(tmp_path: Path, agent_env, traced_by) -> None:
    from types import SimpleNamespace

    toolbox = SimpleNamespace(
        name="mcp-toolbox",
        environment={"DATABASE_URL": "{{WORLD_DATABASE_URL}}", "HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl"},
    )
    agent = SimpleNamespace(name="agent", environment={"HARNESS_MODE": "1", **agent_env})
    provider = object.__new__(pr.ProcessRuntimeProvider)
    provider._manifest = SimpleNamespace(
        processes=[SimpleNamespace(name="world-db", environment=None), agent, toolbox],
        runtime=SimpleNamespace(control_service="agent"),
    )
    provider._context = SimpleNamespace(work_directory=tmp_path, dispatch_id="", job_id="job-1")

    metadata = provider._control_metadata(0)

    assert metadata["tool_trace_path"] == str(tmp_path / "worlds" / "w0" / traced_by / "agent-tool-calls.jsonl")
    # Spans not switched on with the callback rule: the reader joins them as kit dev does.
    assert "tool_spans_join" not in metadata


def _traced_agent(body: dict[str, Any]) -> dict[str, Any]:
    for process in body["processes"]:
        if process["name"] == "agent":
            process["environment"]["HARNESS_TOOL_TRACE"] = "{{WORLD_DIR}}/agent-tool-calls.jsonl"
    return body


@pytest.mark.parametrize("instances", [1, 2], ids=["one world", "after the conformance gate"])
def test_the_reader_holds_the_token_of_the_agent_now_running(tmp_path: Path, instances: int) -> None:
    source, bundle_dir = _provision_dirs(tmp_path)
    provider = _sql_spy_provider()
    runtimes = asyncio.run(
        provider.provision(
            _manifest(_traced_agent),
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=instances,
            require_declared_user=False,
        )
    )

    def running_token(runtime: Any) -> str:
        return provider.agent_process(runtime).environment["ALK_HOOK_AUTH_TOKEN"]

    assert len(runtimes) == instances
    for runtime in runtimes:
        started_with = running_token(runtime)
        assert runtime.metadata["hook_auth_token"] == started_with
        asyncio.run(provider.reset(runtime, work_directory=tmp_path))
        assert running_token(runtime) != started_with
        assert runtime.metadata["hook_auth_token"] == running_token(runtime)


def test_a_span_source_note_from_an_earlier_start_is_removed_before_the_process_starts(tmp_path: Path) -> None:
    world_dir = tmp_path / "worlds" / "w0" / "svc"
    world_dir.mkdir(parents=True)
    stale = world_dir / "agent-tool-calls.jsonl.observing"
    stale.write_text('{"framework": "agents", "state": "on"}\n', encoding="utf-8")

    captured = _spawn(
        tmp_path,
        _source_process(environment={"HARNESS_TOOL_TRACE": "{{WORLD_DIR}}/agent-tool-calls.jsonl"}),
    )

    assert captured["env"]["HARNESS_TOOL_TRACE"] + ".observing" == str(stale)
    assert not stale.exists()


@pytest.mark.parametrize("engine,binary,package", [
    ("postgres", "postgres", "postgresql"),
    ("postgres", "initdb", "postgresql"),
    ("redis", "redis-server", "redis"),
    ("rabbitmq", "rabbitmq-server", "rabbitmq"),
])
def test_missing_managed_engine_binary_fails_before_provision(tmp_path, monkeypatch, engine, binary, package):
    from types import SimpleNamespace

    monkeypatch.setattr(pr.shutil, "which", lambda name: None if name == binary else "/usr/bin/" + name)
    # A host PostgreSQL install outside PATH would otherwise satisfy the check.
    monkeypatch.setattr(pr, "_resolve_postgres_binary", lambda name: name)
    process = pr.ManagedProcess(name="store", kind="managed", user="svc-data", engine=engine, version="16" if engine == "postgres" else "7" if engine == "redis" else "3.13")
    provider = pr.ProcessRuntimeProvider(check_host_engine_binaries=True)
    with pytest.raises(pr.ProcessRuntimeError) as caught:
        _provision_one(provider, SimpleNamespace(processes=[process]), tmp_path, tmp_path, tmp_path)
    error = caught.value
    assert error.code == "host_engine_binary_missing"
    assert binary in str(error)
    assert "brew install " + package in str(error)
    assert "PATH" in str(error)
    diagnostic, = error.diagnostics
    assert diagnostic.code == error.code
    assert diagnostic.domain is FailureDomain.INFRASTRUCTURE
    assert not diagnostic.retryable


def test_the_sealed_harness_interpreter_falls_back_to_this_process_only_where_missing(
    tmp_path, monkeypatch
) -> None:
    import sys

    from fi.alk.harness import process_runtime as runtime

    command = [runtime.HARNESS_PYTHON, "server.py"]
    monkeypatch.setattr(runtime, "HARNESS_PYTHON", str(tmp_path / "missing" / "python"))
    assert runtime.harness_interpreter([runtime.HARNESS_PYTHON, "server.py"]) == [
        sys.executable,
        "server.py",
    ]
    present = tmp_path / "python"
    present.write_text("", encoding="utf-8")
    monkeypatch.setattr(runtime, "HARNESS_PYTHON", str(present))
    assert runtime.harness_interpreter([str(present), "server.py"]) == [str(present), "server.py"]
    # Any other command is left exactly as sealed.
    assert runtime.harness_interpreter(command[1:]) == ["server.py"]
    assert runtime.harness_interpreter(["node", "x.js"]) == ["node", "x.js"]


def test_a_process_whose_tool_calls_are_recorded_is_told_the_contracts_argument_names(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "tools": [
                    {"name": "add_to_cart", "args": ["product_id", "quantity"]},
                    {"name": "get_cart", "args": []},
                    {"name": "", "args": ["empty_name"]},
                    {"args": ["no_name"]},
                ]
            }
        )
    )
    bindings = json.dumps([{"name": "add_to_cart", "module": "shop", "callable": "add"}])

    def spawned(work: Path, setting: str | None, folder: Path | None) -> dict[str, dict[str, str]]:
        def bound(body: dict[str, Any]) -> dict[str, Any]:
            body["readiness"] = []
            if setting:
                body["processes"][2]["environment"] = {setting: bindings}
            return body

        manifest = _manifest(bound)
        for name in ("tools-api", "agent"):
            pr.build_tree_dir(work, name).mkdir(parents=True)
        envs: dict[str, dict[str, str]] = {}

        def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
            envs[argv[0]] = dict(env)
            return FakeHandle()

        context = pr.SpawnContext(
            work_directory=work,
            port_plan=pr.plan_ports(manifest, instances=1),
            credentials=pr.generate_engine_credentials(manifest, token=lambda: "PW"),
            secret_values={},
            secret_purposes={},
            runner=fake_runner,
            sync_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
            bundle_dir=folder,
        )
        pr.spawn_world(manifest, world_index=0, context=context)
        return envs

    for setting in ("ALK_WORLD_DOOR_BINDINGS", "ALK_TOOL_TRACE_BINDINGS"):
        envs = spawned(tmp_path / setting, setting, bundle_dir)
        told = {argv0: env["ALK_TOOL_DECLARED_ARGS"] for argv0, env in envs.items() if "ALK_TOOL_DECLARED_ARGS" in env}
        assert {argv0: json.loads(names) for argv0, names in told.items()} == {
            "python3": {"add_to_cart": ["product_id", "quantity"], "get_cart": []}
        }

    for work, setting, folder in (
        ("unbound", None, bundle_dir),
        ("no-contract", "ALK_WORLD_DOOR_BINDINGS", tmp_path / "missing"),
        ("no-bundle", "ALK_WORLD_DOOR_BINDINGS", None),
    ):
        envs = spawned(tmp_path / work, setting, folder)
        assert not [argv0 for argv0, env in envs.items() if "ALK_TOOL_DECLARED_ARGS" in env]


def test_a_path_b_world_points_only_its_agent_at_the_relay_and_no_process_gets_the_trainers_key(
    tmp_path: Path,
) -> None:
    """RL path B: the agent's model settings name its world's relay and a local token, over the agent's own; the
    world's other processes are untouched, and the trainer's key reaches none of them."""
    manifest = _manifest(lambda body: {**body, "readiness": []})
    plan = pr.plan_ports(manifest, instances=1)
    for name in ("tools-api", "agent"):
        pr.build_tree_dir(tmp_path, name).mkdir(parents=True)
    envs: dict[str, dict[str, str]] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        envs[argv[0]] = dict(env)
        return FakeHandle()

    context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=pr.generate_engine_credentials(manifest, token=lambda: "PW"),
        secret_values={"OPENAI_API_KEY": "customer-key", "FI_POLICY_API_KEY": "sk-trainer-7d1"},
        secret_purposes={"OPENAI_API_KEY": "target_provider", "FI_POLICY_API_KEY": "policy_endpoint"},
        policy_endpoint=("https://trainer.example/v1", "sk-trainer-7d1"),
        runner=fake_runner,
        sync_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
    )
    try:
        pr.spawn_world(manifest, world_index=0, context=context)
        relay = context.policy_relays[0]
    finally:
        for one in context.policy_relays.values():
            one.close()

    agent = envs["python3"]
    assert agent["OPENAI_BASE_URL"] == agent["OPENAI_API_BASE"] == relay.url
    assert agent["OPENAI_API_KEY"] == relay.environment()["OPENAI_API_KEY"] != "customer-key"
    assert "OPENAI_BASE_URL" not in envs["node"]
    assert all("sk-trainer-7d1" not in json.dumps(env) for env in envs.values())


def test_policy_environment_forwards_url_mode_path_from_endpoint(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    context = SimpleNamespace(
        policy_endpoint=("https://trainer.example/v1", "sk-trainer-7d1", "path"),
        policy_relays={},
        work_directory=tmp_path,
    )
    try:
        env = pr._policy_environment(context, 0)
        relay = context.policy_relays[0]
        assert relay._url_mode == "path"
        assert env["OPENAI_BASE_URL"] == relay.url
    finally:
        for one in context.policy_relays.values():
            one.close()


def test_a_path_b_world_overrides_agent_owned_model_service_and_fails_fast_on_non_openai_sdk(
    tmp_path: Path,
) -> None:
    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [],
            "processes": [
                body["processes"][0],
                {
                    **body["processes"][1],
                    "secret_purposes": ["target_provider"],
                    "environment": {
                        "GATEWAY_BASE_URL": "https://tool-model.example",
                    },
                },
                {
                    **body["processes"][2],
                    "secret_purposes": ["target_provider"],
                    "environment": {
                        **body["processes"][2]["environment"],
                        "GATEWAY_BASE_URL": "https://old-agent.example",
                    },
                },
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=1)
    for name in ("tools-api", "agent"):
        pr.build_tree_dir(tmp_path, name).mkdir(parents=True)
    envs: dict[str, dict[str, str]] = {}

    def fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        envs[argv[1]] = dict(env)
        return FakeHandle()

    context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=pr.generate_engine_credentials(manifest, token=lambda: "PW"),
        secret_values={"OPENAI_API_KEY": "customer-key", "FI_POLICY_API_KEY": "sk-trainer-7d1"},
        secret_purposes={"OPENAI_API_KEY": "target_provider", "FI_POLICY_API_KEY": "policy_endpoint"},
        policy_endpoint=("https://trainer.example/v1", "sk-trainer-7d1"),
        runner=fake_runner,
        sync_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
    )
    try:
        pr.spawn_world(manifest, world_index=0, context=context)
        relay = context.policy_relays[0]
    finally:
        for one in context.policy_relays.values():
            one.close()

    # SVC_TOOLS must NEVER be routed to PolicyRelay or have its model creds stripped.
    assert envs["server.js"]["GATEWAY_BASE_URL"] == "https://tool-model.example"
    assert envs["server.js"]["OPENAI_API_KEY"] == "customer-key"
    assert "OPENAI_BASE_URL" not in envs["server.js"]
    # SVC_AGENT IS routed to PolicyRelay and its gateway/model vars are overridden.
    assert envs["agent.py"]["OPENAI_BASE_URL"] == relay.url
    assert envs["agent.py"]["GATEWAY_BASE_URL"] == relay.url
    assert envs["agent.py"]["OPENAI_API_KEY"] != "customer-key"

    # Non-OpenAI SDK secret owned by SVC_TOOLS only (SVC_AGENT does not claim target_provider)
    # must NOT fail the Path B run.
    tools_only_manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [],
            "processes": [
                body["processes"][0],
                {**body["processes"][1], "secret_purposes": ["target_provider"]},
                {**body["processes"][2], "secret_purposes": []},
            ],
        }
    )
    tools_only_context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=pr.generate_engine_credentials(tools_only_manifest, token=lambda: "PW"),
        secret_values={"ANTHROPIC_API_KEY": "sk-ant-123", "FI_POLICY_API_KEY": "sk-trainer-7d1"},
        secret_purposes={"ANTHROPIC_API_KEY": "target_provider", "FI_POLICY_API_KEY": "policy_endpoint"},
        policy_endpoint=("https://trainer.example/v1", "sk-trainer-7d1"),
        runner=fake_runner,
        sync_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
    )
    try:
        pr.spawn_world(tools_only_manifest, world_index=0, context=tools_only_context)
    finally:
        for one in tools_only_context.policy_relays.values():
            one.close()

    # Unsupported SDK secret (Cohere) claimed by SVC_AGENT fails fast with policy_unsupported_sdk.
    bad_context = pr.SpawnContext(
        work_directory=tmp_path,
        port_plan=plan,
        credentials=pr.generate_engine_credentials(manifest, token=lambda: "PW"),
        secret_values={"COHERE_API_KEY": "sk-coh-123", "FI_POLICY_API_KEY": "sk-trainer-7d1"},
        secret_purposes={"COHERE_API_KEY": "target_provider", "FI_POLICY_API_KEY": "policy_endpoint"},
        policy_endpoint=("https://trainer.example/v1", "sk-trainer-7d1"),
        runner=fake_runner,
        sync_run=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0),
    )
    try:
        with pytest.raises(pr.ProcessRuntimeError) as exc_info:
            pr.spawn_world(manifest, world_index=0, context=bad_context)
        assert exc_info.value.code == "policy_unsupported_sdk"
    finally:
        for one in bad_context.policy_relays.values():
            one.close()


def test_policy_endpoint_wires_model_from_job_metadata(
    tmp_path: Path,
) -> None:
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "metadata": {
                    "policy_endpoint": {
                        "base_url": "https://trainer.example/v1",
                        "url_mode": "path",
                        "model": "Qwen/Qwen2.5-3B-Instruct",
                        "rl_attempt": 2,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    assert pr._read_policy_model(tmp_path) == "Qwen/Qwen2.5-3B-Instruct"

    for dropped_field, value in (
        ("episode_path_routing", True),
        ("attempt_id", "infra-42"),
        ("platform_attempt", 1),
    ):
        (tmp_path / "job.json").write_text(
            json.dumps(
                {
                    "metadata": {
                        "policy_endpoint": {
                            "base_url": "https://trainer.example/v1",
                            dropped_field: value,
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(pr.ProcessRuntimeError):
            pr._read_policy_endpoint_config(tmp_path)


def test_the_runner_reads_the_door_mark_where_the_routed_agent_writes_it(
    tmp_path: Path,
) -> None:
    """Under route mode the runner waits for the door's mark at the path the agent's
    process is given, rendered the same way; a mark left by an earlier start is
    removed before the process starts."""
    from types import SimpleNamespace

    mark = "{{WORLD_DIR}}/world-door.installed"
    agent = SimpleNamespace(
        name="svc",
        environment={"ALK_WORLD_DOOR_ROUTE": "mcp", "ALK_WORLD_DOOR_MARK": mark},
    )
    provider = object.__new__(pr.ProcessRuntimeProvider)
    provider._manifest = SimpleNamespace(
        processes=[agent], runtime=SimpleNamespace(control_service="svc")
    )
    provider._context = SimpleNamespace(
        work_directory=tmp_path, dispatch_id="", job_id="job-1"
    )
    metadata = provider._control_metadata(0)
    assert metadata["world_door_route"] == "mcp"

    world_dir = tmp_path / "worlds" / "w0" / "svc"
    world_dir.mkdir(parents=True)
    stale = world_dir / "world-door.installed"
    stale.write_text("1\n", encoding="utf-8")
    captured = _spawn(
        tmp_path, _source_process(environment={"ALK_WORLD_DOOR_MARK": mark})
    )

    assert captured["env"]["ALK_WORLD_DOOR_MARK"] == metadata["world_door_mark"]
    assert metadata["world_door_mark"] == str(stale)
    assert not stale.exists()


@pytest.mark.parametrize("content", [b"fixture-file-token\n", b"", b"\x00\xffbinary"])
def test_spawn_source_process_rematerializes_generic_credential_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    from types import SimpleNamespace

    mounted = tmp_path / "controller-only-token"
    mounted.write_bytes(content)
    mounted.chmod(0o600)
    original_open = os.open

    def open_mounted(path, *args, **kwargs):
        if str(path) == "/run/futureagi/credential-TOKEN_FILE":
            path = mounted
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_mounted)
    user = SimpleNamespace(pw_uid=12345, pw_gid=12346)
    owners = []
    world = tmp_path / "world"
    world.mkdir()
    process = _source_process(secret_purposes=["target_provider"])
    for _ in range(2):  # Reset rematerializes, including empty and binary files.
        result = pr._materialize_process_secret_files(
            process, injected={"TOKEN_FILE": "/run/futureagi/credential-TOKEN_FILE"},
            world_dir=world, resolved_user=user,
            chown=lambda path, uid, gid: owners.append((Path(path), uid, gid)),
        )
        copied = Path(result["TOKEN_FILE"])
        assert copied.is_relative_to(world)
        assert copied.read_bytes() == content
        assert copied.stat().st_mode & 0o777 == 0o600
        assert copied.parent.stat().st_mode & 0o777 == 0o700
        assert (copied, 12345, 12346) in owners
        assert (copied.parent, 12345, 12346) in owners


def test_generic_credential_materializer_does_not_read_arbitrary_paths(tmp_path: Path) -> None:
    process = _source_process(secret_purposes=["target_provider"])
    values = {"TOKEN_FILE": "/run/futureagi/simulator-secrets.json"}
    assert pr._materialize_process_secret_files(
        process, injected=values, world_dir=tmp_path, resolved_user=None,
        chown=lambda *args: None,
    ) == values


def test_provision_reset_and_close_expose_and_clear_private_agent_log_path(
    tmp_path: Path,
) -> None:
    def add_dispatch_env(body: dict[str, Any]) -> dict[str, Any]:
        for process in body["processes"]:
            if process["name"] == "agent":
                process["environment"]["LIVEKIT_AGENT_NAME"] = "agent-w{{WORLD_INDEX}}"
        return body

    manifest = _manifest(add_dispatch_env)
    source, bundle_dir = _provision_dirs(tmp_path)
    seen_log_paths: list[Path] = []

    class _RecordingHandle(FakeHandle):
        def __init__(self, log_path: Path) -> None:
            super().__init__()
            self.log_path = log_path

    def recording_runner(argv, *, cwd, env, log_path, **kwargs):
        seen_log_paths.append(log_path)
        return _RecordingHandle(log_path)

    provider = _sql_spy_provider(
        secrets_path=tmp_path / "secrets.json",
        runner=recording_runner,
    )
    runtimes = asyncio.run(
        provider.provision(
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=tmp_path,
            instances=2,
            require_declared_user=False,
        )
    )

    # Public metadata stays clean while private _agent_log_path carries the exact spawner log_path.
    assert [runtime.metadata for runtime in runtimes] == [
        {"livekit_agent_name": "agent-w0"},
        {"livekit_agent_name": "agent-w1"},
    ]
    assert runtimes[0]._agent_log_path in seen_log_paths
    assert runtimes[1]._agent_log_path in seen_log_paths
    assert runtimes[0]._agent_log_path == (
        pr.world_scratch_dir(tmp_path, 0, "agent") / "process.log"
    )
    assert runtimes[1]._agent_log_path == (
        pr.world_scratch_dir(tmp_path, 1, "agent") / "process.log"
    )

    asyncio.run(provider.reset(runtimes[0], work_directory=tmp_path))
    assert runtimes[0]._agent_log_path == (
        pr.world_scratch_dir(tmp_path, 0, "agent") / "process.log"
    )

    asyncio.run(provider.close(work_directory=tmp_path))
    assert runtimes[0]._agent_log_path is None
    assert runtimes[1]._agent_log_path is None


def test_agent_log_path_for_prefers_unique_dispatch_handle_then_control_service(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    provider = pr.ProcessRuntimeProvider()
    provider._manifest = manifest

    class _WithLog(FakeHandle):
        def __init__(self, log_path: Path) -> None:
            super().__init__()
            self.log_path = log_path

    voice_log = tmp_path / "voice.log"
    control_log = tmp_path / "agent.log"
    handles = {
        "agent": pr.SpawnedWorldProcess(
            process_name="agent",
            handle=_WithLog(control_log),
            port=8001,
            world_index=0,
            dispatch_agent_name=None,
        ),
        "voice-worker": pr.SpawnedWorldProcess(
            process_name="voice-worker",
            handle=_WithLog(voice_log),
            port=8002,
            world_index=0,
            dispatch_agent_name="voice-w0",
        ),
    }

    assert provider._agent_log_path_for(0, handles) == voice_log

    # Without a dispatched worker, falls back to control_service.
    handles["voice-worker"].dispatch_agent_name = None
    assert provider._agent_log_path_for(0, handles) == control_log


def test_customer_subprocess_gets_customer_fi_secrets_and_never_controller_harness_env(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HARNESS_OBSERVABILITY_API_KEY", "platform-obs-key")
    monkeypatch.setenv("HARNESS_OBSERVABILITY_SECRET_KEY", "platform-obs-secret")
    monkeypatch.setenv("HARNESS_OBSERVABILITY_URL", "https://platform-obs.example")
    monkeypatch.setenv("HARNESS_PLATFORM_API_KEY", "platform-run-key")
    monkeypatch.setenv("HARNESS_PLATFORM_SECRET_KEY", "platform-run-secret")
    monkeypatch.setenv("HARNESS_PLATFORM_URL", "https://platform-run.example")
    monkeypatch.setenv("FI_API_KEY", "ambient-controller-fi-key")
    monkeypatch.setenv("FI_SECRET_KEY", "ambient-controller-fi-secret")
    monkeypatch.setenv("FI_BASE_URL", "https://ambient-controller.invalid")

    without_customer = _spawn(tmp_path / "no-customer-fi", _source_process(name="agent"))
    for name in (
        "HARNESS_OBSERVABILITY_API_KEY",
        "HARNESS_OBSERVABILITY_SECRET_KEY",
        "HARNESS_OBSERVABILITY_URL",
        "HARNESS_PLATFORM_API_KEY",
        "HARNESS_PLATFORM_SECRET_KEY",
        "HARNESS_PLATFORM_URL",
        "FI_API_KEY",
        "FI_SECRET_KEY",
        "FI_BASE_URL",
    ):
        assert name not in without_customer["env"]

    selected = pr.select_process_secrets(
        _source_process(name="agent", secret_purposes=[SecretPurpose.TARGET_PROVIDER]),
        secret_values={
            "FI_API_KEY": "customer-fi-key",
            "FI_SECRET_KEY": "customer-fi-secret",
            "FI_BASE_URL": "https://customer-fi.example",
            "HARNESS_OBSERVABILITY_API_KEY": "platform-obs-key",
        },
        secret_purposes={
            "FI_API_KEY": "target_provider",
            "FI_SECRET_KEY": "target_provider",
            "FI_BASE_URL": "target_provider",
            "HARNESS_OBSERVABILITY_API_KEY": "simulator_provider",
        },
    )
    assert selected == {
        "FI_API_KEY": "customer-fi-key",
        "FI_SECRET_KEY": "customer-fi-secret",
        "FI_BASE_URL": "https://customer-fi.example",
    }

    with_customer = _spawn(
        tmp_path / "with-customer-fi",
        _source_process(name="agent", environment=selected),
    )
    assert with_customer["env"]["FI_API_KEY"] == "customer-fi-key"
    assert with_customer["env"]["FI_SECRET_KEY"] == "customer-fi-secret"
    assert with_customer["env"]["FI_BASE_URL"] == "https://customer-fi.example"
    assert "HARNESS_OBSERVABILITY_API_KEY" not in with_customer["env"]
    assert "HARNESS_PLATFORM_API_KEY" not in with_customer["env"]


def test_build_cache_oserror_maps_to_infrastructure_build_cache_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import runtime_files
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

    source = tmp_path / "src"
    source.mkdir()
    (source / "app.py").write_text("print('ok')\n", encoding="utf-8")
    build_root = tmp_path / "build"
    build_root.mkdir()

    def boom(_build_dir: Path) -> dict[str, str]:
        raise PermissionError("cache dir read-only")

    monkeypatch.setattr(runtime_files, "prepare_runtime_environment", boom)

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.build_process_tree(
            _source_process(working_directory="."),
            source_root=source,
            build_root=build_root,
            require_declared_user=False,
        )

    assert excinfo.value.stage == "build"
    assert excinfo.value.code == "build_failed"
    assert excinfo.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert excinfo.value.reason == FailureReason(
        code=ReasonCode.BUILD_CACHE_UNAVAILABLE,
        owner=RepairOwner.INFRASTRUCTURE,
    )


def test_depends_on_timeout_splits_exited_dependency_source_vs_slow_running_infrastructure() -> None:
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

    manifest = _manifest(_control("agent"))
    plan = pr.plan_ports(manifest, instances=1)

    # 1. Slow-but-running dependency -> INFRASTRUCTURE / depends_on_timeout.
    running_handle = FakeHandle("still starting...\n")
    ticks = {"t": 0.0}
    with pytest.raises(pr.ProcessRuntimeError) as slow_exc:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=pr.SpawnedWorldProcess("tools-api", running_handle, 15001, 0),
            prober=lambda **kwargs: False,
            clock=lambda: ticks["t"],
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )
    assert slow_exc.value.code == "depends_on_timeout"
    assert slow_exc.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert slow_exc.value.reason == FailureReason(
        code=ReasonCode.DEPENDS_ON_TIMEOUT,
        owner=RepairOwner.INFRASTRUCTURE,
    )

    # 2. Exited dependency during readiness wait -> SOURCE / compose_dependency_exited.
    exited_handle = FakeHandle("fatal: bad config\n")
    exited_handle.terminated = True
    with pytest.raises(pr.ProcessRuntimeError) as early_exc:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=pr.SpawnedWorldProcess("tools-api", exited_handle, 15001, 0),
            prober=lambda **kwargs: False,
            sleep=lambda _s: None,
        )
    assert early_exc.value.domain is pr.FailureDomain.AGENT
    assert early_exc.value.reason == FailureReason(
        code=ReasonCode.COMPOSE_DEPENDENCY_EXITED,
        owner=RepairOwner.SOURCE,
    )

    # 3. Dependency exits with an observed exit code right at the probe timeout boundary.
    class _ExitOnTimeoutHandle(FakeHandle):
        def __init__(self) -> None:
            super().__init__("exited at deadline\n")
            self.returncode: int | None = None

        def exit_code(self) -> int | None:
            return self.returncode

    at_timeout = _ExitOnTimeoutHandle()
    ticks2 = {"t": 0.0}

    def _clock() -> float:
        if ticks2["t"] >= 5.0:
            at_timeout.returncode = 1
        return ticks2["t"]

    with pytest.raises(pr.ProcessRuntimeError) as timeout_exit_exc:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=pr.SpawnedWorldProcess("tools-api", at_timeout, 15001, 0),
            prober=lambda **kwargs: False,
            clock=_clock,
            sleep=lambda s: ticks2.__setitem__("t", ticks2["t"] + s),
        )
    assert timeout_exit_exc.value.code == "depends_on_timeout"
    assert timeout_exit_exc.value.domain is pr.FailureDomain.AGENT
    assert timeout_exit_exc.value.reason == FailureReason(
        code=ReasonCode.COMPOSE_DEPENDENCY_EXITED,
        owner=RepairOwner.SOURCE,
    )


def test_wait_for_store_ready_stays_infrastructure_for_running_and_exited_handle(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [
                *body["readiness"],
                {
                    "capability": "database",
                    "timeout_seconds": 0.05,
                    "interval_seconds": 0.01,
                },
            ],
        }
    )
    postgres = next(
        proc for proc in manifest.processes if isinstance(proc, pr.ManagedProcess)
    )
    ctx = _spawn_context(
        manifest,
        bundle_dir=tmp_path,
        prober=lambda **kwargs: False,
        work_directory=tmp_path,
    )

    # Running but slow -> INFRASTRUCTURE / depends_on_timeout.
    running = FakeHandle()
    ticks = {"t": 0.0}
    with pytest.raises(pr.ProcessRuntimeError) as slow_exc:
        pr._wait_for_store_ready(
            manifest,
            postgres,
            port=15000,
            context=ctx,
            handle=running,
            clock=lambda: ticks["t"],
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )
    assert slow_exc.value.code == "depends_on_timeout"
    assert slow_exc.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert slow_exc.value.reason == FailureReason(
        code=ReasonCode.DEPENDS_ON_TIMEOUT,
        owner=RepairOwner.INFRASTRUCTURE,
    )

    # Exited kit-managed store -> still INFRASTRUCTURE / depends_on_timeout (never blames user).
    class _ExitedStoreHandle(FakeHandle):
        def __init__(self) -> None:
            super().__init__("FATAL: invalid config\n")
            self.terminated = True

        def exit_code(self) -> int | None:
            return 1

    ticks2 = {"t": 0.0}
    with pytest.raises(pr.ProcessRuntimeError) as exited_exc:
        pr._wait_for_store_ready(
            manifest,
            postgres,
            port=15000,
            context=ctx,
            handle=_ExitedStoreHandle(),
            clock=lambda: ticks2["t"],
            sleep=lambda s: ticks2.__setitem__("t", ticks2["t"] + s),
        )
    assert exited_exc.value.code == "depends_on_timeout"
    assert exited_exc.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert exited_exc.value.reason == FailureReason(
        code=ReasonCode.DEPENDS_ON_TIMEOUT,
        owner=RepairOwner.INFRASTRUCTURE,
    )


def test_started_check_timeout_splits_exited_dependency_vs_slow_running() -> None:
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

    manifest = _manifest(
        lambda body: _control("agent")(
            {
                **body,
                "readiness": [],
                "processes": [
                    body["processes"][0],
                    {
                        **body["processes"][1],
                        "started_check": {"log_marker": "READY", "timeout_seconds": 1},
                    },
                    body["processes"][2],
                ],
            }
        )
    )
    plan = pr.plan_ports(manifest, instances=1)

    # Slow-but-running -> INFRASTRUCTURE / depends_on_timeout.
    ticks = {"t": 0.0}
    with pytest.raises(pr.ProcessRuntimeError) as slow_exc:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=pr.SpawnedWorldProcess("tools-api", FakeHandle("booting\n"), 15001, 0),
            clock=lambda: ticks["t"],
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )
    assert slow_exc.value.code == "depends_on_timeout"
    assert slow_exc.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert slow_exc.value.reason == FailureReason(
        code=ReasonCode.DEPENDS_ON_TIMEOUT,
        owner=RepairOwner.INFRASTRUCTURE,
    )

    # Exited with observed exit code at timeout -> SOURCE / compose_dependency_exited.
    class _ExitAtDeadlineHandle(FakeHandle):
        def __init__(self) -> None:
            super().__init__("booting\n")
            self.returncode: int | None = None

        def exit_code(self) -> int | None:
            return self.returncode

    at_deadline = _ExitAtDeadlineHandle()
    ticks2 = {"t": 0.0}

    def _clock() -> float:
        if ticks2["t"] >= 1.0:
            at_deadline.returncode = 2
        return ticks2["t"]

    with pytest.raises(pr.ProcessRuntimeError) as exited_exc:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=pr.SpawnedWorldProcess("tools-api", at_deadline, 15001, 0),
            clock=_clock,
            sleep=lambda s: ticks2.__setitem__("t", ticks2["t"] + s),
        )
    assert exited_exc.value.code == "depends_on_timeout"
    assert exited_exc.value.domain is pr.FailureDomain.AGENT
    assert exited_exc.value.reason == FailureReason(
        code=ReasonCode.COMPOSE_DEPENDENCY_EXITED,
        owner=RepairOwner.SOURCE,
    )


def test_build_process_tree_classifies_npm_lockfile_and_python_version_failures(
    tmp_path: Path,
) -> None:
    import subprocess

    from fi.alk.harness.diagnostics import DiagnosticLocation, RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

    # 1. npm ci EUSAGE out-of-sync lockfile -> NPM_LOCKFILE_OUT_OF_SYNC.
    node_src = tmp_path / "node_src"
    node_src.mkdir()
    (node_src / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    build_root = tmp_path / "build"
    build_root.mkdir()

    def fake_npm_fail(step, **kwargs):
        return subprocess.CompletedProcess(
            step,
            1,
            stdout="",
            stderr=(
                "npm error code EUSAGE\n"
                "npm error `npm ci` can only install packages when your package.json and "
                "package-lock.json are in sync.\n"
            ),
        )

    with pytest.raises(pr.ProcessRuntimeError) as npm_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=".",
                build_commands=[["npm", "ci"]],
            ),
            source_root=node_src,
            build_root=build_root,
            run=fake_npm_fail,
            require_declared_user=False,
        )
    assert npm_exc.value.code == "build_failed"
    assert npm_exc.value.reason == FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
        owner=RepairOwner.SOURCE,
    )

    # 2. Incompatible requires-python in pyproject.toml -> PYTHON_VERSION_UNSUPPORTED with line.
    py_src = tmp_path / "py_src"
    py_src.mkdir()
    (py_src / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nrequires-python = ">=3.9,<3.11"\n',
        encoding="utf-8",
    )

    def fake_uv_fail(step, **kwargs):
        return subprocess.CompletedProcess(
            step,
            1,
            stdout="",
            stderr="error: No interpreter found for Python >=3.9,<3.11\n",
        )

    with pytest.raises(pr.ProcessRuntimeError) as py_exc:
        pr.build_process_tree(
            _source_process(
                working_directory=".",
                build_commands=[["uv", "sync"]],
            ),
            source_root=py_src,
            build_root=tmp_path / "build2",
            run=fake_uv_fail,
            require_declared_user=False,
        )
    assert py_exc.value.code == "runtime_unsupported"
    assert py_exc.value.domain is pr.FailureDomain.ENVIRONMENT
    assert py_exc.value.reason == FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
        owner=RepairOwner.SOURCE,
        evidence=(DiagnosticLocation(source_path="pyproject.toml", line=3),),
    )


def test_managed_dependency_exit_at_probe_timeout_stays_infrastructure() -> None:
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

    manifest = _manifest(
        lambda body: {
            **body,
            "readiness": [
                {
                    "capability": "database",
                    "timeout_seconds": 1,
                    "interval_seconds": 0.5,
                }
            ],
        }
    )
    plan = pr.plan_ports(manifest, instances=1)

    class _ManagedExitAtDeadline(FakeHandle):
        def __init__(self) -> None:
            super().__init__()
            self.returncode: int | None = None

        def exit_code(self) -> int | None:
            return self.returncode

    handle = _ManagedExitAtDeadline()
    ticks = {"t": 0.0}

    def _clock() -> float:
        if ticks["t"] >= 1.0:
            handle.returncode = 1
        return ticks["t"]

    with pytest.raises(pr.ProcessRuntimeError) as excinfo:
        pr.wait_for_dependency(
            manifest,
            "postgres",
            world_index=0,
            port_plan=plan,
            spawned=pr.SpawnedWorldProcess("postgres", handle, 15000, 0),
            prober=lambda **kwargs: False,
            clock=_clock,
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )
    assert excinfo.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert excinfo.value.reason == FailureReason(
        code=ReasonCode.DEPENDS_ON_TIMEOUT,
        owner=RepairOwner.INFRASTRUCTURE,
    )


def test_build_process_tree_shares_build_outputs_read_only_with_base_group(
    tmp_path: Path, monkeypatch
) -> None:
    import stat

    from fi.alk.harness import privilege

    source = tmp_path / "source"
    source.mkdir(mode=0o700)
    (source / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "app.py").chmod(0o600)
    source.chmod(0o700)

    def fake_build_step(step, *, cwd, **kwargs):
        venv_bin = Path(cwd) / ".venv" / "bin"
        venv_bin.mkdir(parents=True, mode=0o700)
        (Path(cwd) / ".venv").chmod(0o700)
        venv_bin.chmod(0o700)
        script = venv_bin / "tool"
        script.write_text("#!/bin/sh\n", encoding="utf-8")
        script.chmod(0o700)
        pkg_file = Path(cwd) / ".venv" / "pkg.py"
        pkg_file.write_text("X = 1\n", encoding="utf-8")
        pkg_file.chmod(0o600)
        return subprocess.CompletedProcess(step, 0, stdout="", stderr="")

    monkeypatch.setattr(privilege, "_mode", privilege.IsolationMode.PER_USER)
    build_dir = pr.build_process_tree(
        _source_process(
            working_directory=".",
            build_commands=[["fake-install"]],
        ),
        source_root=source,
        build_root=tmp_path / "build",
        run=fake_build_step,
        user_resolver=lambda name: types.SimpleNamespace(
            pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(tmp_path / "home")
        ),
        require_declared_user=True,
        chown=lambda *a, **k: None,
    )

    assert stat.S_IMODE(build_dir.stat().st_mode) == 0o750
    assert stat.S_IMODE((build_dir / ".venv").stat().st_mode) == 0o750
    assert stat.S_IMODE((build_dir / ".venv" / "bin").stat().st_mode) == 0o750
    assert stat.S_IMODE((build_dir / ".venv" / "bin" / "tool").stat().st_mode) == 0o750
    assert stat.S_IMODE((build_dir / ".venv" / "pkg.py").stat().st_mode) == 0o640
    assert stat.S_IMODE((build_dir / "app.py").stat().st_mode) == 0o640

    # Under FIXED_USER isolation, share_tree_with_group is not invoked.
    monkeypatch.setattr(privilege, "_mode", privilege.IsolationMode.FIXED_USER)
    fixed_build = pr.build_process_tree(
        _source_process(
            working_directory=".",
            build_commands=[["fake-install"]],
        ),
        source_root=source,
        build_root=tmp_path / "build-fixed",
        run=fake_build_step,
        user_resolver=lambda name: types.SimpleNamespace(
            pw_uid=os.getuid(), pw_gid=os.getgid(), pw_dir=str(tmp_path / "home")
        ),
        require_declared_user=True,
        chown=lambda *a, **k: None,
    )
    assert stat.S_IMODE((fixed_build / ".venv").stat().st_mode) == 0o700


def test_bundle_origin_world_door_exit_and_timeout_report_infrastructure_not_compose() -> None:
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_reasons import FailureReason, ReasonCode

    manifest = _manifest(
        lambda body: _control("agent")(
            {
                **body,
                "processes": [
                    body["processes"][0],
                    {
                        **body["processes"][1],
                        "name": "world-door",
                        "user": "svc-door",
                        "source_origin": "bundle",
                        "environment": {
                            **body["processes"][1]["environment"],
                            "PORT": "{{PORT_world-door}}",
                        },
                    },
                    {
                        **body["processes"][2],
                        "depends_on": ["postgres", "world-door"],
                    },
                ],
                "capabilities": {
                    **body["capabilities"],
                    "tools": {
                        **body["capabilities"]["tools"],
                        "service": "world-door",
                    },
                },
                "readiness": [
                    {
                        "capability": "tools",
                        "path": "/health",
                        "timeout_seconds": 5,
                        "interval_seconds": 1,
                    }
                ],
            }
        )
    )
    plan = pr.plan_ports(manifest, instances=1)

    # 1. Bundle-origin world-door exits before readiness probe passes -> INFRASTRUCTURE, reason=None.
    exited_handle = FakeHandle("PermissionError: server.py\n")
    exited_handle.terminated = True
    with pytest.raises(pr.ProcessRuntimeError) as exit_exc:
        pr.wait_for_dependency(
            manifest,
            "world-door",
            world_index=0,
            port_plan=plan,
            spawned=pr.SpawnedWorldProcess("world-door", exited_handle, 15001, 0),
            prober=lambda **kwargs: False,
            sleep=lambda _s: None,
        )
    assert exit_exc.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert exit_exc.value.reason is None

    # 2. Bundle-origin world-door exits at probe timeout boundary -> INFRASTRUCTURE / DEPENDS_ON_TIMEOUT.
    class _ExitAtDeadline(FakeHandle):
        def __init__(self) -> None:
            super().__init__("door died at deadline\n")
            self.returncode: int | None = None

        def exit_code(self) -> int | None:
            return self.returncode

    at_timeout = _ExitAtDeadline()
    ticks = {"t": 0.0}

    def _clock() -> float:
        if ticks["t"] >= 5.0:
            at_timeout.returncode = 1
        return ticks["t"]

    with pytest.raises(pr.ProcessRuntimeError) as timeout_exc:
        pr.wait_for_dependency(
            manifest,
            "world-door",
            world_index=0,
            port_plan=plan,
            spawned=pr.SpawnedWorldProcess("world-door", at_timeout, 15001, 0),
            prober=lambda **kwargs: False,
            clock=_clock,
            sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
        )
    assert timeout_exc.value.code == "depends_on_timeout"
    assert timeout_exc.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert timeout_exc.value.reason == FailureReason(
        code=ReasonCode.DEPENDS_ON_TIMEOUT,
        owner=RepairOwner.INFRASTRUCTURE,
    )

    # 3. Same guarantee for started_check exit and timeout on a bundle-origin process.
    started_manifest = _manifest(
        lambda body: _control("agent")(
            {
                **body,
                "readiness": [],
                "processes": [
                    body["processes"][0],
                    {
                        **body["processes"][1],
                        "name": "world-door",
                        "user": "svc-door",
                        "source_origin": "bundle",
                        "environment": {
                            **body["processes"][1]["environment"],
                            "PORT": "{{PORT_world-door}}",
                        },
                        "started_check": {"log_marker": "READY", "timeout_seconds": 1},
                    },
                    {
                        **body["processes"][2],
                        "depends_on": ["postgres", "world-door"],
                    },
                ],
                "capabilities": {
                    **body["capabilities"],
                    "tools": {
                        **body["capabilities"]["tools"],
                        "service": "world-door",
                    },
                },
            }
        )
    )
    started_plan = pr.plan_ports(started_manifest, instances=1)

    exited_started = FakeHandle("door crash\n")
    exited_started.terminated = True
    with pytest.raises(pr.ProcessRuntimeError) as started_exit_exc:
        pr.wait_for_dependency(
            started_manifest,
            "world-door",
            world_index=0,
            port_plan=started_plan,
            spawned=pr.SpawnedWorldProcess("world-door", exited_started, 15001, 0),
            sleep=lambda _s: None,
        )
    assert started_exit_exc.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert started_exit_exc.value.reason is None

    at_started_timeout = _ExitAtDeadline()
    ticks2 = {"t": 0.0}

    def _clock2() -> float:
        if ticks2["t"] >= 1.0:
            at_started_timeout.returncode = 1
        return ticks2["t"]

    with pytest.raises(pr.ProcessRuntimeError) as started_timeout_exc:
        pr.wait_for_dependency(
            started_manifest,
            "world-door",
            world_index=0,
            port_plan=started_plan,
            spawned=pr.SpawnedWorldProcess("world-door", at_started_timeout, 15001, 0),
            clock=_clock2,
            sleep=lambda s: ticks2.__setitem__("t", ticks2["t"] + s),
        )
    assert started_timeout_exc.value.code == "depends_on_timeout"
    assert started_timeout_exc.value.domain is pr.FailureDomain.INFRASTRUCTURE
    assert started_timeout_exc.value.reason == FailureReason(
        code=ReasonCode.DEPENDS_ON_TIMEOUT,
        owner=RepairOwner.INFRASTRUCTURE,
    )


@pytest.mark.parametrize("packaging", ["remote_cua_endpoint", "website"])
def test_spawn_world_without_svc_agent_starts_and_reuses_browser(
    tmp_path: Path, packaging: str
) -> None:
    from fi.alk.harness.browser_environment import SurfaceConfig

    def _no_agent(body: dict[str, Any]) -> dict[str, Any]:
        body["runtime"]["control_service"] = None
        body["processes"] = [p for p in body["processes"] if p["kind"] == "managed"]
        body["capabilities"] = {
            k: v
            for k, v in body["capabilities"].items()
            if v["service"] in {p["name"] for p in body["processes"]}
        }
        body["readiness"] = []
        body["metadata"] = {"packaging": packaging}
        return body

    manifest = _manifest(_no_agent)
    created: list[Any] = []

    class _FakeBrowserSession:
        def __init__(self) -> None:
            self.alive = True

        def is_alive(self) -> bool:
            return self.alive

    class _FakeKitBrowser:
        def __init__(self) -> None:
            self.started = 0
            self.routes: dict[str, Any] = {}
            self.browser_session = _FakeBrowserSession()

        def set_routes(self, routes: dict[str, Any]) -> None:
            self.routes = dict(routes)

        def start(self) -> None:
            self.started += 1

        def environment(self) -> dict[str, str]:
            return {"ALK_BROWSER_CDP_URL": "http://127.0.0.1:9222"}

    def _make_browser(_world_index: int, _log: Any) -> _FakeKitBrowser:
        inst = _FakeKitBrowser()
        created.append(inst)
        return inst

    from dataclasses import replace as _replace

    ctx = _replace(
        _spawn_context(
            manifest,
            instances=1,
            bundle_dir=tmp_path,
            work_directory=tmp_path / "work",
        ),
        surface_config=SurfaceConfig(local_world=True),
        needs_browser=True,
        browser_factory=_make_browser,
    )

    pr.spawn_world(manifest, world_index=0, context=ctx)
    assert 0 in ctx.browsers
    assert len(created) == 1
    assert created[0].started == 1

    # keep_surface_alive=True reuses the live session without calling start() again.
    pr.spawn_world(manifest, world_index=0, context=ctx, keep_surface_alive=True)
    assert len(created) == 1
    assert created[0].started == 1


def test_spawn_world_remote_cua_starts_desktop_and_provider_connect_only_starts_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness.browser_environment import DesktopConfig, SurfaceConfig
    from fi.alk.harness.bundle_v2 import REMOTE_CUA_PACKAGING

    def _empty_manifest(packaging: str) -> EnvironmentBundleV2:
        def _mutate(body: dict[str, Any]) -> dict[str, Any]:
            body["runtime"]["control_service"] = None
            body["processes"] = [p for p in body["processes"] if p["kind"] == "managed"]
            body["capabilities"] = {
                k: v
                for k, v in body["capabilities"].items()
                if v["service"] in {p["name"] for p in body["processes"]}
            }
            body["readiness"] = []
            body["metadata"] = {"packaging": packaging}
            return body

        return _manifest(_mutate)

    class _FakeProxy:
        url = "http://127.0.0.1:18080"

        def __init__(self, *_a: Any, **_k: Any) -> None:
            self.routes: dict[str, Any] = {}

        def set_routes(self, routes: dict[str, Any]) -> None:
            self.routes = dict(routes)

        def close(self) -> None:
            return None

    class _FakeDesktop:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            self.started = 0
            self.browser = None

        def start(self) -> None:
            self.started += 1

        def environment(self) -> dict[str, str]:
            return {"DISPLAY": ":99"}

        def close(self) -> None:
            return None

    monkeypatch.setattr("fi.alk.harness.kit_browser.BrowserProxy", _FakeProxy)
    monkeypatch.setattr("fi.alk.harness.desktop_door.DesktopSession", _FakeDesktop)
    monkeypatch.setattr(
        "fi.alk.harness.adopted_browser_shim.shim_enabled_by_env", lambda: False
    )

    from dataclasses import replace as _replace

    desktop_manifest = _empty_manifest(REMOTE_CUA_PACKAGING)
    desktop_ctx = _replace(
        _spawn_context(
            desktop_manifest,
            instances=1,
            bundle_dir=tmp_path,
            work_directory=tmp_path / "work-desk",
        ),
        surface_config=SurfaceConfig(
            local_world=True,
            desktop=DesktopConfig(enabled=True, width=1280, height=800),
        ),
    )
    pr.spawn_world(desktop_manifest, world_index=0, context=desktop_ctx)
    assert 0 in desktop_ctx.desktops
    assert desktop_ctx.desktops[0].started == 1

    # provider_connect_only still starts neither browser nor desktop.
    provider_manifest = _empty_manifest("provider_connect_only")
    provider_ctx = _replace(
        _spawn_context(
            provider_manifest,
            instances=1,
            bundle_dir=tmp_path,
            work_directory=tmp_path / "work-prov",
        ),
        surface_config=SurfaceConfig(
            local_world=True,
            desktop=DesktopConfig(enabled=True, width=1280, height=800),
        ),
    )
    pr.spawn_world(provider_manifest, world_index=0, context=provider_ctx)
    assert provider_ctx.browsers == {}
    assert provider_ctx.desktops == {}


def test_clone_or_reset_world_in_place_restores_remote_cua_surface(
    tmp_path: Path,
) -> None:
    from dataclasses import replace as _replace

    from fi.alk.harness.browser_environment import SurfaceConfig
    from fi.alk.harness.bundle_v2 import REMOTE_CUA_PACKAGING

    def _no_agent(body: dict[str, Any]) -> dict[str, Any]:
        body["runtime"]["control_service"] = None
        body["processes"] = [p for p in body["processes"] if p["kind"] == "managed"]
        body["capabilities"] = {
            k: v
            for k, v in body["capabilities"].items()
            if v["service"] in {p["name"] for p in body["processes"]}
        }
        body["readiness"] = []
        body["metadata"] = {"packaging": REMOTE_CUA_PACKAGING}
        return body

    manifest = _manifest(_no_agent)

    class _FakeBrowserNoLiveReset:
        def __init__(self) -> None:
            self.starts = 0
            self.stops = 0
            self.browser_session = None

        def set_routes(self, _routes: dict[str, Any]) -> None:
            return None

        def start(self) -> None:
            self.starts += 1

        def stop(self) -> None:
            self.stops += 1

        def environment(self) -> dict[str, str]:
            return {"ALK_BROWSER_CDP_URL": "http://127.0.0.1:9222"}

    browser = _FakeBrowserNoLiveReset()
    base_ctx = _spawn_context(
        manifest,
        instances=1,
        bundle_dir=tmp_path,
        work_directory=tmp_path / "work",
    )
    job_shared_plan = _replace(
        base_ctx.port_plan,
        job_shared=frozenset(p.name for p in manifest.processes),
    )
    ctx = _replace(
        base_ctx,
        port_plan=job_shared_plan,
        surface_config=SurfaceConfig(local_world=True),
        needs_browser=True,
        browser_factory=lambda _wi, _log: browser,
    )
    # Initial spawn starts the browser once.
    initial = pr.spawn_world(manifest, world_index=0, context=ctx)
    assert browser.starts == 1
    assert browser.stops == 0

    baseline = pr.BuildOutput(
        bundle_digest=manifest.digest,
        stores=[
            pr.StoreBaselineRecord(
                capability=manifest.seed.stores[0].capability,
                process_name=manifest.processes[0].name,
                engine=manifest.processes[0].engine,
                strategy=manifest.seed.stores[0].baseline.strategy,
                inputs_digest=manifest.seed.stores[0].baseline.inputs_digest,
                baseline_reference="tpl_base",
                row_counts={},
            ),
        ],
        conformance=True,
    )
    # In-place reset stops a non-live-reset browser, then respawn via spawn_world restarts it.
    pr._clone_or_reset_world(
        manifest,
        world_index=0,
        context=ctx,
        baseline=baseline,
        job_shared_handles=initial.handles,
        existing_handles=initial.handles,
        keep_processes=True,
    )
    assert browser.stops == 1
    assert browser.starts == 2
    assert ctx.browsers[0] is browser


def test_read_job_document_unifies_missing_valid_and_malformed_job_json(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from fi.alk.harness.process_runtime import (
        ProcessRuntimeError,
        _read_customer_code_environment,
        _read_job_document,
        _read_job_id,
        _read_job_metadata,
        _read_job_secret_purposes,
    )

    # 1. Missing job.json: local/test lane returns None and keeps defaults working.
    assert _read_job_document(tmp_path) is None
    assert _read_job_document(tmp_path, strict=True) is None
    assert _read_job_metadata(tmp_path) == {}
    assert _read_customer_code_environment(tmp_path) == {}
    assert _read_job_id(tmp_path).startswith("local-")

    # 2. Malformed JSON: non-strict logs debug (no warning) & returns None; strict raises typed error.
    (tmp_path / "job.json").write_text("{not valid json", encoding="utf-8")
    with caplog.at_level("DEBUG"):
        assert _read_job_document(tmp_path) is None
    assert any("job.json" in rec.message and rec.levelname == "DEBUG" for rec in caplog.records)
    assert not any(rec.levelname == "WARNING" for rec in caplog.records)
    with pytest.raises(ProcessRuntimeError, match="unreadable or not valid JSON"):
        _read_job_document(tmp_path, strict=True)
    with pytest.raises(ProcessRuntimeError, match="unreadable or not valid JSON"):
        _read_job_secret_purposes(tmp_path)

    # 3. Non-object JSON: non-strict returns None; strict raises typed error.
    (tmp_path / "job.json").write_text("[]", encoding="utf-8")
    assert _read_job_document(tmp_path) is None
    with pytest.raises(ProcessRuntimeError, match="expected a JSON object"):
        _read_job_document(tmp_path, strict=True)

    # 4. Valid job.json: all readers read consistently from the same document.
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "job_id": "job-42",
                "metadata": {"customer_code_environment": {"FI_MARK": "1"}},
                "agent": {"secret_refs": {"OPENAI_API_KEY": {"purpose": "agent_runtime"}}},
            }
        ),
        encoding="utf-8",
    )
    doc = _read_job_document(tmp_path, strict=True)
    assert isinstance(doc, dict)
    assert _read_job_id(tmp_path) == "job-42"
    assert _read_job_metadata(tmp_path) == {"customer_code_environment": {"FI_MARK": "1"}}
    assert _read_customer_code_environment(tmp_path) == {"FI_MARK": "1"}
    assert _read_job_secret_purposes(tmp_path) == {"OPENAI_API_KEY": "agent_runtime"}


def test_relocate_runtime_files_rewrites_links_and_launchers_by_descriptor(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.runtime_files import relocate_runtime_files
    from fi.alk.harness.user_files import copy_tree

    build = tmp_path / "build"
    scripts = build / ".venv" / "bin"
    site = build / ".venv" / "lib" / "site-packages"
    scripts.mkdir(parents=True)
    site.mkdir(parents=True)
    resolved_build = str(build.resolve())
    (scripts / "serve").write_text(f"#!{resolved_build}/.venv/bin/python\n")
    (scripts / "python").symlink_to("/usr/bin/python3")
    (site / "app.pth").write_text(f"{resolved_build}/src\n")
    (site / "__editable___app_1_finder.py").write_text(
        f"ROOT = {resolved_build!r}\n"
    )
    (build / "launch").symlink_to(f"{resolved_build}/.venv/bin/serve")
    (build / "external").symlink_to("/usr/bin/env")

    runtime = tmp_path / "world-0"
    copy_tree(build, runtime, ignore=frozenset())
    relocate_runtime_files(build, runtime)

    resolved_runtime = str(runtime.resolve())
    assert (runtime / ".venv" / "bin" / "serve").read_text() == (
        f"#!{resolved_runtime}/.venv/bin/python\n"
    )
    assert (runtime / ".venv" / "lib" / "site-packages" / "app.pth").read_text() == (
        f"{resolved_runtime}/src\n"
    )
    finder_text = (
        runtime / ".venv" / "lib" / "site-packages" / "__editable___app_1_finder.py"
    ).read_text()
    assert finder_text == f"ROOT = {resolved_runtime!r}\n"
    assert os.readlink(runtime / "launch") == f"{resolved_runtime}/.venv/bin/serve"
    assert os.readlink(runtime / "external") == "/usr/bin/env"
    assert (scripts / "serve").read_text() == f"#!{resolved_build}/.venv/bin/python\n"


def test_relocate_runtime_files_refuses_symlinked_root_and_skips_dir_symlinks(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.runtime_files import relocate_runtime_files

    build = tmp_path / "build"
    build.mkdir()
    outside = tmp_path / "outside"
    outside_bin = outside / "bin"
    outside_bin.mkdir(parents=True)
    outside_script = outside_bin / "tool"
    original = f"#!{build.resolve()}/python\n"
    outside_script.write_text(original)

    runtime_link = tmp_path / "runtime-link"
    runtime_link.symlink_to(outside)
    with pytest.raises(OSError):
        relocate_runtime_files(build, runtime_link)
    assert outside_script.read_text() == original

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "linked_dir").symlink_to(outside)
    relocate_runtime_files(build, runtime)
    assert outside_script.read_text() == original
    assert os.readlink(runtime / "linked_dir") == str(outside)


def test_relocate_runtime_files_refuses_hard_linked_candidate_files(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.runtime_files import relocate_runtime_files

    build = tmp_path / "build"
    build.mkdir()
    outside_target = tmp_path / "outside_launcher"
    original = f"#!{build.resolve()}/python\n"
    outside_target.write_text(original)

    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    os.link(outside_target, runtime / "bin" / "serve")

    with pytest.raises(OSError):
        relocate_runtime_files(build, runtime)
    assert outside_target.read_text() == original


@pytest.mark.parametrize(
    "log_line",
    [
        "psycopg.errors.InsufficientPrivilege: permission denied for schema public\n",
        "ERROR:  permission denied for schema public (CREATE TABLE IF NOT EXISTS)\n",
        "pg error: CREATE TABLE IF NOT EXISTS items (SQLSTATE 42501)\n",
        "psycopg error: pgcode='42501' on ALTER TABLE orders ADD COLUMN x INT\n",
    ],
)
def test_tools_api_exit_with_schema_change_error_sets_environment_cause(
    log_line: str,
) -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle(log_line)
    handle.terminated = True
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
    assert excinfo.value.reason is None


def test_tools_api_timeout_with_sqlstate_42501_sets_environment_cause() -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle("ERROR: permission denied for schema public\n")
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
    assert excinfo.value.reason is None


def test_started_check_exit_and_timeout_classify_schema_change_error() -> None:
    def _with_started_check(body: dict[str, Any]) -> dict[str, Any]:
        body["capabilities"].pop("tools", None)
        body["readiness"] = []
        for proc in body["processes"]:
            if proc["name"] == "tools-api":
                proc["started_check"] = {"log_marker": "READY", "timeout_seconds": 5}
        return body

    manifest = _manifest(_with_started_check)
    plan = pr.plan_ports(manifest, instances=1)

    exited_handle = FakeHandle(
        "ERROR: SQLSTATE 42501 on CREATE TABLE IF NOT EXISTS items\n"
    )
    exited_handle.terminated = True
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
    assert exit_exc.value.reason is None

    stalled_handle = FakeHandle("ERROR: permission denied for schema public\n")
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
    assert stall_exc.value.reason is None


def test_poll_runtime_health_schema_error_scoping_and_reset_offsets() -> None:
    manifest = _manifest()
    runtime = pr.EnvironmentRuntime(
        runtime_id="rt-schema",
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
    dead_tools = FakeHandle("ERROR: permission denied for schema public\n")
    dead_tools.terminated = True
    live_agent = FakeHandle("")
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

    # A still-running sibling with a 42501 line must not override control exit.
    sibling_tools = FakeHandle("SQLSTATE 42501 from earlier query\n")
    dead_agent = FakeHandle("Agent crashed with unrelated error\n")
    dead_agent.terminated = True
    healthy_exit = pr._poll_runtime_health(
        manifest,
        runtime,
        prober=lambda **kwargs: False,
        control_handle=dead_agent,
        handles={"tools-api": sibling_tools, "agent": dead_agent},
        clock=lambda: 0.0,
        sleep=lambda _: None,
    )
    assert healthy_exit is False
    assert runtime.unhealthy_cause is FailureCause.AGENT_EXITED_BEFORE_READY

    # Output written before an in-place reset offset must not classify as 42501.
    stale_line = "ERROR: permission denied for schema public\n"
    kept_tools = FakeHandle(stale_line + "still starting\n")
    ticks = {"t": 0.0}
    healthy_reset = pr._poll_runtime_health(
        manifest,
        runtime,
        prober=lambda **kwargs: False,
        control_handle=live_agent,
        handles={"tools-api": kept_tools, "agent": live_agent},
        output_offsets={"tools-api": (kept_tools, len(stale_line))},
        clock=lambda: ticks["t"],
        sleep=lambda s: ticks.__setitem__("t", ticks["t"] + s),
    )
    assert healthy_reset is False
    assert runtime.unhealthy_cause is FailureCause.DEPENDENCY_NOT_READY_IN_TIME

    # A respawned handle with a new (truncated) log ignores the old handle's offset.
    respawned_tools = FakeHandle("ERROR: permission denied for schema public\n")
    respawned_tools.terminated = True
    healthy_respawn = pr._poll_runtime_health(
        manifest,
        runtime,
        prober=lambda **kwargs: False,
        control_handle=live_agent,
        handles={"tools-api": respawned_tools, "agent": live_agent},
        output_offsets={"tools-api": (kept_tools, len(stale_line) + 100)},
        clock=lambda: 0.0,
        sleep=lambda _: None,
    )
    assert healthy_respawn is False
    assert runtime.unhealthy_cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED

    # wait_for_dependency also honors the since-reset offset on kept handles.
    plan = pr.plan_ports(manifest, instances=1)
    spawned_kept = pr.SpawnedWorldProcess("tools-api", kept_tools, 15001, 0)
    dep_ticks = {"t": 0.0}
    with pytest.raises(pr.ProcessRuntimeError) as dep_exc:
        pr.wait_for_dependency(
            manifest,
            "tools-api",
            world_index=0,
            port_plan=plan,
            spawned=spawned_kept,
            prober=lambda **kwargs: False,
            output_offset=(kept_tools, len(stale_line)),
            clock=lambda: dep_ticks["t"],
            sleep=lambda s: dep_ticks.__setitem__("t", dep_ticks["t"] + s),
        )
    assert dep_exc.value.cause is FailureCause.DEPENDENCY_NOT_READY_IN_TIME


@pytest.mark.parametrize(
    "benign_log",
    [
        "Error: order 42501 not found\n",
        "FATAL: [worker pid 42501] crashed\n",
        "Server failed binding to port 42501\n",
        "ERROR: permission denied for table orders (SQLSTATE 42501)\n",
        "ERROR: permission denied for database world_db (SQLSTATE 42501)\n",
        "INFO: schema check saw CREATE TABLE orders\n"
        "ERROR: permission denied for table orders (SQLSTATE 42501)\n",
        "error: { code: '42501' }\n",
    ],
)
def test_non_schema_42501_or_table_denials_are_not_misclassified(
    benign_log: str,
) -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle(benign_log)
    handle.terminated = True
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
    assert excinfo.value.cause is not FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


def test_non_postgres_bundle_does_not_classify_schema_change_cause() -> None:
    def _drop_postgres(body: dict[str, Any]) -> dict[str, Any]:
        body["processes"] = [p for p in body["processes"] if p["name"] != "postgres"]
        for proc in body["processes"]:
            proc["depends_on"] = [d for d in proc["depends_on"] if d != "postgres"]
            proc["environment"].pop("DATABASE_URL", None)
        body["capabilities"].pop("database", None)
        body["seed"]["stores"] = []
        return body

    manifest = _manifest(_drop_postgres)
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle("ERROR: permission denied for schema public\n")
    handle.terminated = True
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
    assert excinfo.value.cause is not FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


def test_scheduler_health_poll_abort_and_fault_do_not_retry_schema_change() -> None:
    from types import SimpleNamespace

    from fi.alk.harness import hosted_scheduler as hs
    from fi.alk.harness.job import HarnessFailure, HarnessStage

    exc = hs.NoWorldsAvailable(
        "1/1 worlds unhealthy",
        cause=FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED,
    )
    failure = hs._abort_from_no_worlds(exc)
    assert failure.domain == FailureDomain.ENVIRONMENT.value
    assert failure.code == "spawn_failed"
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


@pytest.mark.parametrize(
    "ddl_error_log",
    [
        "ERROR: must be owner of table orders (SQLSTATE 42501)\n",
        "ERROR: must be owner of index idx_orders_created\n",
        "ERROR: must be owner of materialized view mv_orders\n",
        'ERROR: permission denied to create extension "pgcrypto"\n',
    ],
)
def test_owner_and_extension_ddl_denials_classify_as_schema_change(
    ddl_error_log: str,
) -> None:
    manifest = _manifest()
    plan = pr.plan_ports(manifest, instances=1)
    handle = FakeHandle(ddl_error_log)
    handle.terminated = True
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
    assert excinfo.value.domain is FailureDomain.ENVIRONMENT
    assert excinfo.value.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED


def test_reset_sync_plumbs_kept_handle_offsets_to_poll_runtime_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    manifest = _manifest()
    stale_line = "ERROR: permission denied for schema public\n"
    kept_tools = FakeHandle(stale_line)
    live_agent = FakeHandle("")
    spawned_tools = pr.SpawnedWorldProcess("tools-api", kept_tools, 15001, 0)
    spawned_agent = pr.SpawnedWorldProcess("agent", live_agent, 15002, 0)

    runtime = pr.EnvironmentRuntime(
        runtime_id="rt-reset-offset",
        world_index=0,
        bundle_digest="abc1234",
        state=pr.RuntimeState.READY,
        endpoints={},
    )

    mgr = pr.ProcessRuntimeProvider.__new__(pr.ProcessRuntimeProvider)
    mgr._manifest = manifest
    mgr._context = SimpleNamespace(
        egress_proxies={},
        site_keys={},
        prober=None,
        browsers={},
        desktops={},
    )
    mgr._build_output = SimpleNamespace(bundle_digest="abc1234")
    mgr._job_shared_handles = {}
    mgr._world_handles = {
        0: {"tools-api": spawned_tools, "agent": spawned_agent},
    }
    mgr._runtimes = {0: runtime}
    mgr._provider_receipts = {}

    captured: dict[str, Any] = {}

    def _fake_reset_world(
        _manifest,
        _world_index: int,
        *,
        existing_handles: Any,
        keep_processes: bool = False,
        **_kwargs: Any,
    ):
        captured["keep_processes"] = keep_processes
        return dict(existing_handles), True

    def _fake_poll_health(
        _manifest,
        _runtime,
        *,
        output_offsets: Any = None,
        **_kwargs: Any,
    ) -> bool:
        captured["output_offsets"] = output_offsets
        return True

    monkeypatch.setattr(pr, "reset_world", _fake_reset_world)
    monkeypatch.setattr(pr, "reset_world_surface", lambda *_a, **_k: None)
    monkeypatch.setattr(pr, "_poll_runtime_health", _fake_poll_health)
    monkeypatch.setattr(
        mgr, "_ensure_job_shared_handles_alive", lambda **_k: None
    )
    monkeypatch.setattr(mgr, "_agent_log_path_for", lambda _w, _h: None)
    monkeypatch.setattr(mgr, "_control_handle_for", lambda _w: live_agent)
    monkeypatch.setattr(mgr, "_provider_spec", lambda: None)
    monkeypatch.setattr(mgr, "_provider_import_spec", lambda: None)

    mgr._reset_sync(runtime, keep_processes=True)
    assert captured["keep_processes"] is True
    assert captured["output_offsets"]["tools-api"] == (kept_tools, len(stale_line))
    assert captured["output_offsets"]["agent"] == (live_agent, 0)
    assert runtime.state is pr.RuntimeState.READY
