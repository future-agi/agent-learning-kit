"""The execution half of the in-sandbox provisioner — `hosted-execution-seams.md` v1.12, §2b/§3/§4/§5.

Builds one world's running processes from an already-`preflight_bundle`-cleared
`EnvironmentBundleV2`: port allocation, `{{...}}` placeholder rendering, copy-based build trees,
process spawn (managed engines and `source` processes), `depends_on` wait, and `healthy()`
readiness probing. This is `provision()` UP TO process spawn only — seed/baseline application,
the world-reset mechanism, and the conformance gate (§4) are a later phase, deliberately left out
so they compose on top of `spawn_world`/`build_process_tree` rather than reworking them. The
`RuntimeProvider` Protocol itself (`runtime.py`) is untouched here; a later phase wires a
Protocol-conforming, stateful adapter around the pure functions below.

Nothing here assumes Docker, a container runtime, or a network provider — §0: "No Docker inside
the sandbox." Every engine/process concept is a plain `subprocess`, matched against the module's
own `ProcessRunner`/`CapabilityProber` seams so tests substitute fakes; the one exception
(`default_capability_prober`'s postgres branch) import-guards `psycopg` and falls back to a bare
TCP probe when it is absent, the same fallback a bundle's own store would get before a role or
database exists to authenticate against.

§0/§2b `user`: every build tree and every spawned process is chowned/spawned under its declared
`user`, resolved through `pwd.getpwnam` (`default_user_resolver`). A dev box has none of the
snapshot's `svc-*` accounts, so resolution failing is the expected local-lane shape, not an error
by itself — `require_declared_user=False` (the default) falls back to running unprivileged and
logs it; a hosted caller that wants a missing user to be a typed failure instead sets it `True`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import errno
import importlib.util
import json
import logging
import math
import os
import pwd
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Protocol, Sequence
from urllib.parse import quote as urlquote, unquote as urlunquote, urlsplit

from pydantic import BaseModel, Field, JsonValue, PrivateAttr, ValidationError

from .bundle import CapabilityProtocol
from .generated_runtime import (
    is_hosted_sandbox_execution,
    repo_admits_shipped_python,
)
from .bundle_v2 import (
    REMOTE_CUA_PACKAGING,
    BaselineStrategy,
    CapabilityV2,
    EnvironmentBundleV2,
    ManagedEngine,
    ManagedProcess,
    ProcessUser,
    ReadinessProbeV2,
    RuntimeKindV2,
    SecretPurpose,
    SourceProcess,
    StoreEntry,
)
from .diagnostic_adapters.postgres import extract_sqlstates
from .diagnostics import DiagnosticLocation, HarnessDiagnostic, RepairOwner
from .failure_reasons import (
    FailureReason,
    ReasonCode,
    classify_npm_lockfile,
    classify_python_version,
    find_pyproject_line,
    is_portable_relative_path,
)
from .world_roles import (
    DECLARED_ROLES_MARKER,
    DOOR_ROLE_GROUP,
    DOOR_ROLE_PREFIX,
    DOOR_TABLE_RIGHTS,
    HARNESS_ONLY_TABLES,
    HARNESS_RELNAME,
    LOG_ROLE_GROUP,
    LOG_ROLE_PREFIX,
    HARNESS_TABLES_WITH_CODE,
    MIGRATOR_ROLE,
    PG_CATALOG_PLANTS,
    READER_ROLE_PREFIX,
    STORE_ROLE_PREFIX,
    WORLD_ROLE_PREFIX,
    WORLD_DATABASE_PARTS,
    WORLD_DOOR_DATABASE_URL,
    WORLD_READER_DATABASE_URL,
    door_role_name,
    harness_role_sql,
    has_world_door,
    has_world_reader,
    seed_escalation_queries,
    seed_escalation_reason,
    log_role_name,
    reader_role_name,
    store_role_name,
    world_role_name,
)
from .browser_door import BrowserSession
from .browser_environment import SurfaceConfig
from .desktop_door import DesktopSession
from .egress_proxy import EgressProxy
from .policy_relay import (
    PolicyRelay,
    UnsupportedPolicySDKError,
    is_known_model_env_var,
    is_unsupported_policy_sdk_env,
    strip_non_policy_llm_env,
)
from .world.stores.postgres import template_db_lock as _template_db_lock
from .world_door import (
    HARNESS_TABLES_COMPLETE,
    HARNESS_TABLES_DDL,
    HARNESS_TABLES_KEY,
    PINNED_SEARCH_PATH,
    SEED_SENTINEL_QUERY,
    PostgresLog,
)
from .adopted_browser_shim import (
    ADOPTED_NODE_ESM_HOOK_ENV,
    ADOPTED_NODE_HOOK_ENV,
    ADOPTED_PYTHONPATH_ENV,
    ADOPTED_SHIM_DIR_ENV,
)
from .browser_runtime import (
    browser_metadata,
    browser_started,
    close_browsers,
    contract_needs_browser,
    read_browser_allowed_sites,
    read_simulated_sites,
    read_site_host_aliases,
    read_surface_config,
    reset_world_surface,
    simulated_site_routes,
    stop_browser,
    sync_world_surface_routes,
    world_browser_environment,
    world_site_tls,
)
from .bundle_sql import BundleSqlRefused, run_bundle_sql
from .job import FailureCause, FailureDomain
from .job import HarnessJobMetadata
from .job import HarnessStage
from .mcp_servers import READER_ROLE
from .mcp_stdio_plan import (
    STDIO_PLAN_ENV,
    STDIO_ROOT_ENV,
    STDIO_VALIDATION_ENV,
    WORLD_MCP_URL_ENV,
    rewrite_config,
)
from .livekit_source import infer_livekit_agent_name_from_source
from . import request_binding
from . import containment, user_files
from .privilege import IsolationMode, isolation_mode
from .secrets import (
    PROCESS_SECRET_FILE_ENVIRONMENT,
    process_secret_environment_names,
    target_provider_environment,
)
from .provider_import import (
    ProviderCleanupIncomplete,
    ProviderImportError,
    ProviderImportSpec,
    clone_provider_target,
    destroy_imported_target,
)
from .provider_lifecycle import (
    ProviderContext,
    ProviderLifecycleError,
    ProviderLifecycleSpec,
    ProviderProvisionReceipt,
    ProviderResource,
    build_lifecycle_invocation,
    run_lifecycle_invocation,
    validate_provision_receipt,
)

logger = logging.getLogger(__name__)

# --- errors --------------------------------------------------------------------------------


class ProcessRuntimeError(RuntimeError):
    """A runtime-execution failure below the §2e preflight gate.

    The bundle has already passed `preflight_bundle` by the time any of this module runs, so
    these are process/filesystem/timing failures. v1.8 added §2f: a CLOSED table for the subset
    of these that cross the outbound seam (`source_tree_unavailable`, `build_failed`,
    `runtime_unsupported`, `spawn_failed`, `depends_on_timeout`, `unsupported_capability_protocol`),
    each mapped to a `FailureDomain` per §4.6 — every code this module raises THAT crosses the
    seam is in that table. A handful of `code` values prefixed `internal_`
    (`internal_unknown_placeholder`, `internal_missing_credentials`) are deliberately NOT in it:
    each marks a precondition `preflight_bundle` should already have made impossible, so it is a
    bug to fix here, not a failure the outbound seam ever needs a name for. `stage` names which
    phase failed (`build`, `spawn`, `depends_on`, `render`); `process` names the process involved,
    when there is one.

    v1.15 §2f: the PRODUCER resolves `domain` — a row like `spawn_failed` splits managed-vs-source
    on a fact (the failing process's declared `kind`) only known at the raise site, so every raise
    site for a §2f code sets `domain` here rather than leaving the consumer to re-derive it from
    `code` alone (which cannot recover the managed/source split). `domain` is `None` only where
    the raise site genuinely cannot tell which process kind failed (a mixed-kind catch-all); such
    sites are rare and `SECTION_2F_DOMAIN` below exists as their fallback.

    `cause`, when the raise site knows it, is the closed `FailureCause` a reader without access
    to guest text gets instead of the message.
    """

    def __init__(
        self,
        stage: str,
        code: str,
        message: str,
        *,
        process: str | None = None,
        domain: FailureDomain | None = None,
        diagnostics: tuple[HarnessDiagnostic, ...] = (),
        cause: FailureCause | None = None,
        reason: FailureReason | None = None,
    ) -> None:
        self.stage = stage
        self.code = code
        self.process = process
        self.domain = domain
        self.diagnostics = diagnostics
        self.cause = cause
        self.reason = reason
        located = f" ({process})" if process else ""
        super().__init__(f"{stage}/{code}{located}: {message}")


_BENCHMARK_POINTER_FILES: tuple[tuple[str, str, str], ...] = (
    (
        "ALK_BENCHMARK_PROXY_TARGET_FILE",
        "benchmark_proxy_target_file",
        "benchmark_world_url.txt",
    ),
    (
        "ALK_BENCHMARK_ACTIVE_CALL_FILE",
        "benchmark_active_call_file",
        "benchmark_active_call.json",
    ),
)

# §2f's closed build/run failure-code table (hosted-execution-seams.md §4.6) -> FailureDomain.
# THE single home for this map (v1.15's §2f-map cleanup) — `hosted_scheduler.py`/
# `hosted_entrypoint.py` import it rather than keeping their own copies. It is a FALLBACK ONLY:
# every raise site above sets `ProcessRuntimeError.domain` directly, so a consumer reads that
# first and falls back to this map only for an error that reaches it with no carried domain.
# `spawn_failed`'s entry is the pre-v1.15 conservative guess (matches its source-process half);
# a `spawn_failed` raised with a resolved `domain` never consults this entry at all.
SECTION_2F_DOMAIN: dict[str, FailureDomain] = {
    "source_tree_unavailable": FailureDomain.ENVIRONMENT,
    "build_failed": FailureDomain.AGENT,
    "runtime_unsupported": FailureDomain.ENVIRONMENT,
    "spawn_failed": FailureDomain.INFRASTRUCTURE,
    "depends_on_timeout": FailureDomain.INFRASTRUCTURE,
    "unsupported_capability_protocol": FailureDomain.ENVIRONMENT,
    "seed_failed": FailureDomain.ENVIRONMENT,
    "store_statement_failed": FailureDomain.INFRASTRUCTURE,
    # D28: the parallel-capability TERMINAL. `_raise_port_not_consumable` carries AGENT directly;
    # this entry keeps the code inside §2f's closed table so `_section_2f_code` passes it through
    # intact instead of clamping the actionable terminal to `spawn_failed`.
    "port_not_consumable": FailureDomain.AGENT,
    "resource_capacity_unknown": FailureDomain.INFRASTRUCTURE,
    "resource_capacity_unavailable": FailureDomain.INFRASTRUCTURE,
    "policy_unsupported_sdk": FailureDomain.AGENT,
    "policy_endpoint_missing": FailureDomain.ENVIRONMENT,
    "runtime_isolation_failed": FailureDomain.INFRASTRUCTURE,
}


# --- §3 EnvironmentRuntime -------------------------------------------------------------------


class RuntimeState(str, Enum):
    PREPARING = "preparing"
    READY = "ready"
    UNHEALTHY = "unhealthy"
    STOPPED = "stopped"


class RuntimeEndpoint(BaseModel):
    capability: str
    protocol: str
    address: str
    configuration_name: str | None = None
    # Under per-user isolation, a postgres capability's address as the world's own role: what
    # customer processes and the handler child get. `address` stays the harness's superuser.
    tool_address: str | None = None
    # Under per-user isolation, the address as the world's door's own role, for the door's processes only.
    door_address: str | None = None
    # The world's store role (`store_role`): the harness's reads and resets of the world's rows.
    store_address: str | None = None
    # The world's log reader (`log_role`): the harness's reads of its own log and marker.
    log_address: str | None = None
    # The world's reader (`reader_role`): what the attached MCP servers of a release read the listed tables with.
    reader_address: str | None = None


class EnvironmentRuntime(BaseModel):
    """§3's per-world provisioner output. No `provider` field (§4 delta: "no remote provider
    exists at this seam") — the class attribute `RuntimeProvider.name` (`runtime.py`) is retained
    there for logging only, not carried onto each world's own record."""

    _local_auth_values: dict[str, str] = PrivateAttr(default_factory=dict)
    _egress_proxy: EgressProxy | None = PrivateAttr(default=None)
    _site_key: str | None = PrivateAttr(default=None)
    _agent_log_path: Path | None = PrivateAttr(default=None)

    runtime_id: str
    world_index: int = Field(ge=0)
    bundle_digest: str
    state: RuntimeState
    endpoints: dict[str, RuntimeEndpoint] = Field(default_factory=dict)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    unhealthy_cause: FailureCause | None = Field(default=None, exclude=True)


# The interpreter a bundle's harness-owned servers run on, sealed as the hosted image's path so
# a bundle sealed on any host re-seals to the same digest.
HARNESS_PYTHON = "/opt/alk-venv/bin/python"


def harness_interpreter(command: list[str]) -> list[str]:
    """Run the sealed harness interpreter, or this process's own where a host has no such path."""
    if command and command[0] == HARNESS_PYTHON and not Path(HARNESS_PYTHON).exists():
        return [sys.executable, *command[1:]]
    return command


def new_runtime_id(bundle_digest: str, world_index: int) -> str:
    """Opaque per §3 ("nothing parses it") — still traceable in logs without decoding."""
    return f"{bundle_digest}:w{world_index}:{secrets.token_hex(4)}"


# --- §2b port allocation ---------------------------------------------------------------------

_PER_WORLD_BASE = 15000
_PER_WORLD_STRIDE = 100
_JOB_SHARED_BASE = 14000


def _ordinal_map(manifest: EnvironmentBundleV2) -> dict[str, int]:
    """§2b: "ordinal = the process's 0-based index in the `processes` array as authored" — one
    map, shared by both port ranges."""
    return {process.name: index for index, process in enumerate(manifest.processes)}


def _job_shared_process_names(manifest: EnvironmentBundleV2) -> frozenset[str]:
    """§2b instancing rule: a managed engine runs once per job iff some store backed by one of
    its capabilities uses `template_database`; `datadir_copy`, `empty`, or no `seed.stores` entry
    at all is per-world — per-world is the only safe default for an engine one world's reset
    could otherwise corrupt for the others. Only postgres's catalog entry permits
    `template_database` at all (`bundle_v2._ENGINE_STRATEGIES`), so this can never mark a redis
    or rabbitmq process job-shared.
    """
    service_by_capability = {
        slug: cap.service for slug, cap in manifest.capabilities.items()
    }
    strategies_by_service: dict[str, set[BaselineStrategy]] = {}
    if manifest.seed is not None:
        for store in manifest.seed.stores:
            service = service_by_capability.get(store.capability)
            if service is not None:
                strategies_by_service.setdefault(service, set()).add(
                    store.baseline.strategy
                )
    return frozenset(
        process.name
        for process in manifest.processes
        if isinstance(process, ManagedProcess)
        and BaselineStrategy.TEMPLATE_DATABASE
        in strategies_by_service.get(process.name, set())
    )


@dataclass(frozen=True)
class PortPlan:
    """A job's whole port assignment, computed once from the manifest and the requested instance
    count. `fixed_port` (§2b) forces `effective_instances` to 1 — `port_for` honors the fixed
    value exactly for that process, in every world index, which is consistent because there can
    only ever be world 0 once `effective_instances` is 1. Emitting the `parallelism_degraded`
    event for `degraded_reason` is the scheduler's job (§2b), not this module's — this only
    records the fact.
    """

    ordinals: dict[str, int]
    job_shared: frozenset[str]
    fixed_ports: dict[str, int]
    effective_instances: int
    degraded_reason: str | None
    port_offset: int = 0

    def is_job_shared(self, process_name: str) -> bool:
        return process_name in self.job_shared

    def port_for(self, process_name: str, world_index: int) -> int:
        if process_name in self.fixed_ports:
            return self.fixed_ports[process_name]
        ordinal = self.ordinals[process_name]
        if process_name in self.job_shared:
            return _JOB_SHARED_BASE + self.port_offset + ordinal
        return _PER_WORLD_BASE + self.port_offset + _PER_WORLD_STRIDE * world_index + ordinal


def _is_loopback_port_free(port: int) -> bool:
    """Return True if ``127.0.0.1:port`` can be bound right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _select_available_port_offset(
    *,
    ordinals: Mapping[str, int],
    job_shared: frozenset[str],
    fixed_ports: Mapping[str, int],
    effective_instances: int,
) -> int:
    """Choose a non-colliding port offset when multiple local jobs share one host.

    Returns ``0`` whenever the canonical ``14000/15000`` range is free so single-job runs and
    unit tests keep the exact §2b port assignments."""
    candidate_offsets = (
        0,
        2000,
        4000,
        6000,
        8000,
        12000,
        16000,
        20000,
        24000,
        28000,
        32000,
        36000,
    )
    for offset in candidate_offsets:
        ports_to_check: list[int] = []
        for proc_name, ordinal in ordinals.items():
            if proc_name in fixed_ports:
                continue
            if proc_name in job_shared:
                ports_to_check.append(_JOB_SHARED_BASE + offset + ordinal)
            else:
                for world_idx in range(effective_instances):
                    ports_to_check.append(
                        _PER_WORLD_BASE + offset + _PER_WORLD_STRIDE * world_idx + ordinal
                    )
        if all(_is_loopback_port_free(port) for port in ports_to_check):
            return offset
    return 0


def plan_ports(
    manifest: EnvironmentBundleV2,
    *,
    instances: int,
    avoid_in_use: bool = False,
) -> PortPlan:
    """C1 §2 consumability-aware allocation. `fixed_port` splits by `fixed_port_consumable`:

    - **code-fixed** (`fixed_port_consumable=False`): today's semantics — forces
      `effective_instances` to 1 (reason `fixed_port` at requested W>1) and is honored exactly.
    - **env-consumable** (`fixed_port_consumable=True`): parallelizes — at the plan's EFFECTIVE
      W>1 EVERY world (world 0 included) gets an allocated formula port and the declared value is
      EXCLUDED; at plan-time effective W=1 the declared value is honored exactly as today.

    The consumability iff-rule keys on the plan's EFFECTIVE instance count computed HERE, AFTER
    code-fixed forcing (D15): a mixed bundle (code-fixed + consumable) lands at effective 1 and
    the consumable declaration IS honored — matching today's behavior."""
    ordinals = _ordinal_map(manifest)
    job_shared = _job_shared_process_names(manifest)
    code_fixed_ports = {
        process.name: process.fixed_port
        for process in manifest.processes
        if isinstance(process, SourceProcess)
        and process.fixed_port is not None
        and not process.fixed_port_consumable
    }
    consumable_ports = {
        process.name: process.fixed_port
        for process in manifest.processes
        if isinstance(process, SourceProcess)
        and process.fixed_port is not None
        and process.fixed_port_consumable
    }
    # Only a CODE-FIXED port forces effective 1 (today's clean degrade). Consumability then keys
    # on this EFFECTIVE count.
    effective_instances = 1 if code_fixed_ports else instances
    fixed_ports = dict(code_fixed_ports)
    if effective_instances == 1:
        # Plan-time effective W=1 (requested 1, an admission/scan clamp landing here, or a
        # code-fixed sibling forcing it): the consumable declared port is honored exactly.
        fixed_ports.update(consumable_ports)
    else:
        # Plan-time effective W>1: consumable processes get allocated formula ports in EVERY
        # world; the declared value is structurally excluded (reserved bands are disjoint from a
        # legal fixed_port). Assert the exclusion per plan — a belt against a future band edit.
        for name, declared in consumable_ports.items():
            ordinal = ordinals[name]
            for world_index in range(effective_instances):
                formula = _PER_WORLD_BASE + _PER_WORLD_STRIDE * world_index + ordinal
                if formula == declared:
                    raise ProcessRuntimeError(
                        "provision",
                        _INTERNAL_INVARIANT_VIOLATED,
                        f"consumable {name}: formula port {formula} collides with its declared "
                        f"value {declared} (a band edit broke the fixed_port_reserved guard)",
                    )
    port_offset = (
        _select_available_port_offset(
            ordinals=ordinals,
            job_shared=job_shared,
            fixed_ports=fixed_ports,
            effective_instances=effective_instances,
        )
        if avoid_in_use
        else 0
    )
    return PortPlan(
        ordinals=ordinals,
        job_shared=job_shared,
        fixed_ports=fixed_ports,
        effective_instances=effective_instances,
        degraded_reason="fixed_port" if code_fixed_ports and instances > 1 else None,
        port_offset=port_offset,
    )


def declared_fixed_ports(manifest: EnvironmentBundleV2) -> frozenset[int]:
    """The set of every `SourceProcess.fixed_port` value in the manifest — the same set
    `plan_ports` collects (`:236-240`), computed directly here for the pre-plan secret scan
    (C2 §4 item 2a) and the gate declared-port listener check (C1 §4), both of which run
    BEFORE / independent of a `PortPlan`. Consumability is irrelevant to membership: a declared
    port is declared whether or not it is flagged consumable (C1 §5.4a)."""
    return frozenset(
        process.fixed_port
        for process in manifest.processes
        if isinstance(process, SourceProcess) and process.fixed_port is not None
    )


def consumable_declared_ports(manifest: EnvironmentBundleV2) -> dict[int, str]:
    """Map each CONSUMABLE-declared `fixed_port` value to its process name (C1 §4's fourth
    attribution arm: a consumable-declared process binding its OWN declared port is the defect,
    knob-bearing or not)."""
    return {
        process.fixed_port: process.name
        for process in manifest.processes
        if isinstance(process, SourceProcess)
        and process.fixed_port is not None
        and process.fixed_port_consumable
    }


# --- C2 §2 admission math (the `resource_limited` anchor) --------------------------------------
#
# Constants are plan §6 estimates (±40%, OD-1) — the single voice-tier default until Track D
# measures. The formula shape is normative (C2 §2); only the numbers are provisional.

_ADMISSION_R_CPU = 0.5  # vCPU harness reserve
_ADMISSION_R_MEM = 1.0  # GiB harness reserve
_ADMISSION_C_WORLD = 0.6  # vCPU per-world in-call cost (voice tier)
_ADMISSION_M_WORLD = 0.7  # GiB per-world in-call cost
_ADMISSION_C_CALL = 0.2  # vCPU per active call
_ADMISSION_M_CALL = 0.25  # GiB per active call
_ADMISSION_M_BROWSER_PER_WORLD = 2.5  # GiB per browser world (Chromium + agent + world)
_ADMISSION_M_DESKTOP_PER_WORLD = (
    3.5  # GiB per desktop world (Xvfb + WM + Chromium + agent)
)


def admission_memory_per_world_gib(
    environment_needs: Iterable[str] | None = None,
) -> float:
    """Per-world memory estimate (GiB) for C2 §2 admission.

    Voice/Chat stays at ``0.95 GiB`` (``_ADMISSION_M_WORLD + _ADMISSION_M_CALL``);
    browser worlds reserve ``2.5 GiB`` and desktop worlds reserve ``3.5 GiB``.
    """
    needs = {
        str(n).strip().lower() for n in (environment_needs or ()) if str(n).strip()
    }
    if "desktop" in needs:
        return _ADMISSION_M_DESKTOP_PER_WORLD
    if "browser" in needs:
        return _ADMISSION_M_BROWSER_PER_WORLD
    return _ADMISSION_M_WORLD + _ADMISSION_M_CALL


_CGROUP_V2_ROOT = Path("/sys/fs/cgroup")  # the unified-hierarchy mount point.
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")


def _cgroup_v2_self_dir() -> Path:
    """The sandbox's OWN delegated cgroup-v2 directory, resolved from the `0::<path>` line of
    `/proc/self/cgroup` (the single unified-hierarchy entry; `<path>` is relative to the mount
    root). Controllers are delegated to this subtree, so its `cpu.max`/`memory.max` bind THIS
    sandbox — the hierarchy ROOT's files describe the whole host/parent and can over-read →
    over-admit (D29). Falls back to the root when `/proc/self/cgroup` is unreadable or carries no
    v2 line."""
    try:
        for line in _PROC_SELF_CGROUP.read_text(encoding="utf-8").splitlines():
            if line.startswith("0::"):
                rel = line[3:].strip().lstrip("/")
                return _CGROUP_V2_ROOT / rel if rel else _CGROUP_V2_ROOT
    except OSError:
        pass
    return _CGROUP_V2_ROOT


def _read_cgroup_v2(filename: str) -> str | None:
    """Read a cgroup-v2 interface file from the sandbox's delegated subtree, falling back to the
    unified-hierarchy root when the delegated file is absent/unreadable. Returns the file text, or
    `None` when neither is readable (the caller then tries cgroup v1, then the declared value)."""
    candidates = [_cgroup_v2_self_dir() / filename]
    root_file = _CGROUP_V2_ROOT / filename
    if root_file != candidates[0]:
        candidates.append(root_file)
    for path in candidates:
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            continue
    return None


def _cgroup_cpu_quota() -> float | None:
    """Runtime-observed CPU quota binding the sandbox (C2 §2/D29), in vCPU — the cgroup QUOTA,
    NEVER `os.cpu_count()`/host cores. cgroup v2 `cpu.max` read from the sandbox's DELEGATED
    subtree (`quota period`, `max` == unbounded), then cgroup v1 `cpu.cfs_quota_us`/
    `cpu.cfs_period_us` (`-1` quota == unbounded). Returns `None` when no bound is readable or the
    bound is unbounded — the caller then falls back to the declared value (C2 §2 read-failure
    rule), so admission never raises."""
    text = _read_cgroup_v2("cpu.max")
    if text is not None:
        raw = text.split()
        try:
            if raw:
                if raw[0] == "max":
                    return None
                quota = int(raw[0])
                period = int(raw[1]) if len(raw) > 1 else 100000
                if quota > 0 and period > 0:
                    return quota / period
        except ValueError:
            pass
    try:
        quota = int(
            Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
            .read_text(encoding="utf-8")
            .strip()
        )
        period = int(
            Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
            .read_text(encoding="utf-8")
            .strip()
        )
        if quota > 0 and period > 0:
            return quota / period
    except (OSError, ValueError):
        pass
    return None


def _cgroup_memory_limit_gib() -> float | None:
    """Runtime-observed memory limit binding the sandbox (C2 §2), in GiB — cgroup v2
    `memory.max` read from the sandbox's DELEGATED subtree (`max` == unbounded), then cgroup v1
    `memory.limit_in_bytes` (a sentinel near 2**63 == unbounded). Returns `None` when unreadable
    or unbounded (caller falls back to the declared value)."""
    text = _read_cgroup_v2("memory.max")
    if text is not None:
        raw = text.strip()
        if raw == "max":
            return None
        try:
            value = int(raw)
            if value > 0:
                return value / (1024**3)
        except ValueError:
            pass
    try:
        value = int(
            Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
            .read_text(encoding="utf-8")
            .strip()
        )
        # cgroup v1 encodes "no limit" as a huge page-aligned sentinel (~2**63); treat anything
        # implausibly large (> 1 PiB) as unbounded.
        if 0 < value < (1 << 50):
            return value / (1024**3)
    except (OSError, ValueError):
        pass
    return None


def _cgroup_memory_use_gib() -> float | None:
    """The memory the sandbox's own cgroup is using now, in GiB: cgroup v2 `memory.current` from the delegated subtree,
    then cgroup v1 `memory.usage_in_bytes`. None when unreadable, read with `_cgroup_memory_limit_gib`."""
    text = _read_cgroup_v2("memory.current")
    candidates = [text] if text is not None else []
    try:
        candidates.append(
            Path("/sys/fs/cgroup/memory/memory.usage_in_bytes").read_text(
                encoding="utf-8"
            )
        )
    except OSError:
        pass
    for raw in candidates:
        try:
            value = int(raw.strip())
        except ValueError:
            continue
        if value >= 0:
            return value / (1024**3)
    return None


def memory_headroom() -> tuple[float, float] | None:
    """`(used, limit)` GiB of the sandbox's own cgroup, or None when either cannot be read or there is no limit."""
    limit, used = _cgroup_memory_limit_gib(), _cgroup_memory_use_gib()
    return (used, limit) if limit is not None and used is not None else None


def admit_parallelism(
    requested: int,
    *,
    cpu_observed: float | None,
    mem_observed_gib: float | None,
    cpu_declared: float | None,
    mem_declared_gib: float | None,
    environment_needs: Iterable[str] | None = None,
) -> int:
    """Bound slots by CPU and memory; refuse execution when no world fits."""
    import math

    mem_per_world = admission_memory_per_world_gib(environment_needs)
    fits: list[int] = [requested]
    for observed, declared, reserve, cost in (
        (
            cpu_observed,
            cpu_declared,
            _ADMISSION_R_CPU,
            _ADMISSION_C_WORLD + _ADMISSION_C_CALL,
        ),
        (
            mem_observed_gib,
            mem_declared_gib,
            _ADMISSION_R_MEM,
            mem_per_world,
        ),
    ):
        bounds = [
            value
            for value in (observed, declared)
            if value is not None and math.isfinite(value)
        ]
        if not bounds:
            raise ProcessRuntimeError(
                "admission",
                "resource_capacity_unknown",
                "both observed and declared resource bounds are unavailable",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        fits.append(math.floor((min(bounds) - reserve) / cost))
    admitted = min(fits)
    if admitted < 1:
        raise ProcessRuntimeError(
            "admission",
            "resource_capacity_unavailable",
            "sandbox resources cannot fit one world and the control process",
            domain=FailureDomain.INFRASTRUCTURE,
        )
    return admitted


# --- C2 §4 pre-plan literal-endpoint secret scan ----------------------------------------------

# All three loopback spellings (C1 §5.4 / C2 §4 item 2: `localhost`, `127.0.0.1`, `[::1]`),
# each followed by `:<port>`. `[::1]` is bracketed in a URL authority; the bare forms are not.
_LOOPBACK_LITERAL = re.compile(
    r"(?:localhost|127\.0\.0\.1|\[::1\]):(\d{1,5})",
    re.IGNORECASE,
)


def scan_loopback_ports(secret_values: dict[str, str]) -> dict[str, set[int]]:
    """C2 §4: scan resolved secret VALUES for loopback endpoint literals, returning
    `{alias: {ports}}` for every alias whose value carries at least one. Ports only — values are
    never retained or logged past this (§4 item 5 hygiene). A port outside `1..65535` is ignored
    (a false lexical match, e.g. a long digit run)."""
    found: dict[str, set[int]] = {}
    for alias, value in secret_values.items():
        ports = {
            port
            for match in _LOOPBACK_LITERAL.finditer(value)
            if 1 <= (port := int(match.group(1))) <= 65535
        }
        if ports:
            found[alias] = ports
    return found


# C2 §4a: the two guarded keys whose injected-secret override is surfaced as a spawn-time
# warning (C1 §4 legislates both as MUST members of the same channel). The worker-isolation
# shim hardcodes its other tunables internally rather than reading them from authored env, so
# there is nothing else here for a secret to collide with.
_SPAWN_GUARDED_KEYS = (
    "LIVEKIT_AGENT_NAME",
    "FI_WORKER_HEALTH_PORT",
)

# The mark hook alone, for a process that needs no LiveKit hook. A failure to import or run it
# writes the failed line and the process starts without the mark; the next `sitecustomize` on the
# path, which `install()` runs, does not run either.
_SIMULATION_MARK_SITECUSTOMIZE = (
    "# Installs the simulation mark hook beside this file; a failure is reported on stderr.\n"
    "try:\n"
    "    import simulation_mark_bootstrap\n"
    "    simulation_mark_bootstrap.install()\n"
    "except Exception:\n"
    "    import sys\n"
    "\n"
    "    sys.stderr.write('simulation mark hook: failed\\n')\n"
)


# The Node counterpart of `simulation_mark_bootstrap.py`, loaded with `--require` so that it runs
# before CommonJS and ES module code alike, on every Node version the image carries.
_NODE_MARK_HOOK = "simulation_mark_node.cjs"
_NODE_HOOK_PROGRAMS = "node_hook_programs.cjs"
_NODE_MARK_FILES = (
    _NODE_MARK_HOOK,
    _NODE_HOOK_PROGRAMS,
)
_NODE_TOOL_HOOK = "tool_trace_node.cjs"
_NODE_TOOL_TRACE_HOOK = _NODE_TOOL_HOOK
_NODE_TOOL_TRACE_FILES = (
    _NODE_TOOL_TRACE_HOOK,
    "tool_trace_node_family.cjs",
    "tool_trace_node_esm.mjs",
    _NODE_HOOK_PROGRAMS,
)


def _hook_auth_token_path(world_dir: Path) -> Path:
    """Harness-owned per-world secret file storing the start's hook auth token outside world_dir."""
    return world_dir.parent / f".{world_dir.name}.hook-auth"


def _write_hook_auth_token(world_dir: Path, token: str) -> None:
    path = _hook_auth_token_path(world_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, token.encode("utf-8"))
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _read_hook_auth_token(world_dir: Path) -> str | None:
    path = _hook_auth_token_path(world_dir)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def _refresh_hook_auth_token(metadata: dict[str, Any]) -> None:
    trace = metadata.get("tool_trace_path")
    if not isinstance(trace, str) or not trace:
        return
    token = _read_hook_auth_token(Path(trace).parent)
    if token:
        # Mutate metadata dict in place so shallow copies (e.g. clone_world_database)
        # stay synchronized.
        metadata["hook_auth_token"] = token
    elif metadata.get("hook_auth_token"):
        # Fail closed: NEVER pop hook_auth_token (call_runner accepts unsigned records
        # when token is None/empty). Keep the prior token and log loudly.
        logger.warning(
            "hook auth token missing after reset for %s; keeping prior token (fail-closed)",
            trace,
        )


def _process_writable_roots(
    *,
    world_dir: Path,
    runtime_dir: Path,
    build_dir: Path | None = None,
    env: Mapping[str, str],
) -> tuple[Path, ...]:
    candidates: list[Path] = [world_dir, runtime_dir]
    if build_dir is not None:
        candidates.append(build_dir)
    for key in ("TMPDIR", "HOME", "XDG_CACHE_HOME", "PYTHONPYCACHEPREFIX"):
        value = env.get(key, "").strip()
        if value:
            candidates.append(Path(value))
    resolved: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        try:
            real = path.resolve()
        except OSError:
            continue
        if real not in seen:
            seen.add(real)
            resolved.append(real)
    return tuple(resolved)


def _validate_hook_pythonpath(
    raw_pythonpath: str,
    *,
    writable_roots: Sequence[Path],
    process_name: str,
) -> str:
    """Refuse repository PYTHONPATH entries that could shadow stdlib from a writable tree."""
    if not raw_pythonpath.strip():
        return ""
    kept: list[str] = []
    for entry in raw_pythonpath.split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned or not os.path.isabs(cleaned):
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                f"{process_name}: refusing relative or empty PYTHONPATH entry {entry!r} when startup hooks are enabled",
                process=process_name,
                domain=FailureDomain.AGENT,
            )
        try:
            resolved = Path(cleaned).resolve()
        except OSError as exc:
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                f"{process_name}: refusing unreadable PYTHONPATH entry {entry!r}: {exc}",
                process=process_name,
                domain=FailureDomain.AGENT,
            ) from exc
        for root in writable_roots:
            if resolved == root or root in resolved.parents:
                raise ProcessRuntimeError(
                    "spawn",
                    "spawn_failed",
                    f"{process_name}: refusing writable PYTHONPATH entry {entry!r} under {root}",
                    process=process_name,
                    domain=FailureDomain.AGENT,
                )
        kept.append(cleaned)
    return os.pathsep.join(kept)


def _node_require_option(path: Path) -> str:
    """The NODE_OPTIONS entry that preloads ``path``. Node splits the variable on spaces outside
    double quotes and reads a backslash inside them as an escape."""
    quoted = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'--require="{quoted}"'


def _node_import_option(path: Path) -> str:
    """The NODE_OPTIONS ``--import`` entry (file URL) for Node >=20.6 ESM loader registration."""
    uri = path.resolve().as_uri()
    quoted = uri.replace("\\", "\\\\").replace('"', '\\"')
    return f'--import="{quoted}"'


# --- C1 §4 bind-error attribution -------------------------------------------------------------

# `[Errno 48]` (macOS/BSD) / `[Errno 98]` (Linux) address-in-use, and the textual form both
# libc and Python surface. The port is read off the same line, when one is present.
_BIND_ERROR = re.compile(
    r"errno\s*(?:48|98)|address already in use|address in use", re.IGNORECASE
)
_BIND_ERROR_PORT = re.compile(r":(\d{1,5})\b")


def parse_bind_error_port(log_tail: str) -> int | None:
    """C1 §4 bind-death evidence: return the errored port named on an address-in-use line in a
    failing process's log tail, or `None` when there is no bind-error line (a non-bind failure —
    a bare started_check timeout — carries no port, which the attribution treats as
    `conformance_gate_failed`, never `port_not_consumable`)."""
    for line in log_tail.splitlines():
        if _BIND_ERROR.search(line):
            port_match = None
            for port_match in _BIND_ERROR_PORT.finditer(line):
                pass  # keep the LAST `:<port>` on the line — the address is usually rightmost.
            if port_match is not None:
                port = int(port_match.group(1))
                if 1 <= port <= 65535:
                    return port
    return None


def _formula_port_values(port_plan: PortPlan) -> frozenset[int]:
    """Every port the plan formula would hand out (the reserved bands, offset by each process's
    ordinal) — used to identify the stale-squat class (bind evidence naming a FORMULA port is a
    graceful `world_start_failed`, never `port_not_consumable`; C1 §4 anti-false-positive). A
    fixed port is never a formula port by construction (band-disjoint), so `fixed_ports` is
    excluded."""
    values: set[int] = set()
    for name, ordinal in port_plan.ordinals.items():
        if name in port_plan.fixed_ports:
            continue
        if name in port_plan.job_shared:
            values.add(_JOB_SHARED_BASE + ordinal)
        else:
            # Per-world ports across a modest world span; the exact world is not known at the
            # attribution site, so cover a generous prefix of the stride.
            for world_index in range(64):
                values.add(_PER_WORLD_BASE + _PER_WORLD_STRIDE * world_index + ordinal)
    return frozenset(values)


def attribute_world_start_failure(
    *,
    process_name: str | None,
    log_tail: str,
    manifest: EnvironmentBundleV2,
    port_plan: PortPlan,
    knob_bearing: bool,
) -> str:
    """C1 §4's world-≥1 start-failure attribution mapping. Returns one of
    `port_not_consumable` (TERMINAL job failure — decision 2), `world_start_failed`
    (graceful degrade), or `conformance_gate_failed` (graceful degrade). Inputs are the failing
    process name, its log tail (for bind evidence), and whether it is knob-bearing (its rendered
    env carries `FI_WORKER_HEALTH_PORT`)."""
    errored_port = parse_bind_error_port(log_tail)
    if errored_port is None:
        # No bind evidence: a knob-bearing worker can die at world 1 for port-unrelated reasons
        # (conformance_gate_failed); any other process is world_start_failed.
        return "conformance_gate_failed" if knob_bearing else "world_start_failed"

    consumable = consumable_declared_ports(manifest)
    declared = declared_fixed_ports(manifest)
    formula = _formula_port_values(port_plan)

    # Arm 4 (declared port bound by a consumable-declared process — the lying consumable),
    # regardless of knob-bearing status. The ownership guard is load-bearing: ONLY the
    # consumable-declared OWNER of the errored port binding its OWN port is the defect. A
    # non-owner colliding on that port (or an unrecoverable `process_name is None`) is NOT this
    # arm's subject and falls through to the declared-port graceful arm below (anti-false-positive
    # mandate). `.get()` keeps `None` from ever matching an owner.
    if errored_port in consumable and consumable.get(errored_port) == process_name:
        return "port_not_consumable"
    # A formula-assigned port collision is the stale-squat class — graceful, never terminal.
    if errored_port in formula:
        return "world_start_failed"
    # A declared (but non-consumable) port bound by another process is not this arm's subject —
    # a non-consumable fixed_port never reaches W>1 (it forces effective 1 in plan_ports), so a
    # bind death on it at W>1 is a stale squat / unrelated failure: graceful.
    if errored_port in declared:
        return "world_start_failed"
    # Non-formula, non-declared port (e.g. framework default 8081) squatted by a knob-bearing
    # worker → the worker ignored its FI_WORKER_HEALTH_PORT allocation.
    if knob_bearing:
        return "port_not_consumable"
    return "world_start_failed"


def _default_listener_probe(port: int) -> bool:
    """C1 §4 gate declared-port listener check: return True iff something is listening on
    `localhost:<port>` in the sandbox's single shared network namespace. A connect that
    succeeds (or is refused with EISCONN-class) means a listener exists; connection-refused
    means none. Point-in-time by design (the known residual is recorded in C1 §4)."""
    for family, addr in (
        (socket.AF_INET, ("127.0.0.1", port)),
        (socket.AF_INET6, ("::1", port)),
    ):
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(0.2)
        try:
            sock.connect(addr)
            return True
        except OSError:
            continue
        finally:
            sock.close()
    return False


# --- engine credentials, generated once per job -----------------------------------------------


@dataclass(frozen=True)
class EngineCredentials:
    username: str
    password: str
    # Postgres only: the per-job secret each world's own role password is derived from
    # (`world_role`). Kept out of equality and repr, so it never reaches a log.
    world_secret: str = field(default="", compare=False, repr=False)


# Under per-user isolation the processes of a world reach its database through a role of their
# own, never as the `harness` superuser: one group carries the table grants, sealed into the
# baseline, and each world's login role is a member that may connect to its world's database only.
WORLD_ROLE_GROUP = "alk_world_tools"
# The capability whose door address `WORLD_DOOR_DATABASE_URL` is.
_WORLD_DATABASE_URL = "WORLD_DATABASE_URL"


def _derived_role(credentials: EngineCredentials, name: str) -> EngineCredentials:
    if not credentials.world_secret:
        raise ProcessRuntimeError(
            "render",
            "internal_missing_credentials",
            "a world role needs the job's world secret, and the credentials carry none",
        )
    password = hmac.new(
        credentials.world_secret.encode(), name.encode(), hashlib.sha256
    ).hexdigest()
    return EngineCredentials(username=name, password=password)


def world_role(credentials: EngineCredentials, world_index: int) -> EngineCredentials:
    """World N's own database role. Its password is derived from the job's secret, so each
    world's differs and nothing stores it."""
    return _derived_role(credentials, world_role_name(world_index))


def store_role(credentials: EngineCredentials, world_index: int) -> EngineCredentials:
    """World N's store role, derived the same way as the world's: it reads and resets the world's rows for the
    harness past their row security, with the world group's rights and no more."""
    return _derived_role(credentials, store_role_name(world_index))


def log_role(credentials: EngineCredentials, world_index: int) -> EngineCredentials:
    """World N's log reader, derived the same way as the world's: reads the harness's log and marker, nothing else."""
    return _derived_role(credentials, log_role_name(world_index))


def reader_role(credentials: EngineCredentials, world_index: int) -> EngineCredentials:
    """World N's reader, derived the same way as the world's: the attached MCP servers' read of the listed tables."""
    return _derived_role(credentials, reader_role_name(world_index))


def _log_role_of(
    credentials: EngineCredentials, role: EngineCredentials
) -> EngineCredentials:
    return _derived_role(
        credentials, LOG_ROLE_PREFIX + role.username[len(WORLD_ROLE_PREFIX) :]
    )


def _store_role_of(
    credentials: EngineCredentials, role: EngineCredentials
) -> EngineCredentials:
    return _derived_role(
        credentials, STORE_ROLE_PREFIX + role.username[len(WORLD_ROLE_PREFIX) :]
    )


def door_role(credentials: EngineCredentials, world_index: int) -> EngineCredentials:
    """World N's door's own database role, derived the same way as the world's."""
    return _derived_role(credentials, door_role_name(world_index))


def _engine_diagnostic_secrets(
    credentials: dict[str, EngineCredentials], instances: int
) -> dict[str, str]:
    """Every engine password a retained log must not carry: each superuser password and, for a
    postgres process, the password of each world role the job can provision."""
    secrets_by_name = {name: value.password for name, value in credentials.items()}
    for name, value in credentials.items():
        if value.world_secret:
            for world_index in range(instances):
                for role in (
                    world_role(value, world_index),
                    door_role(value, world_index),
                    store_role(value, world_index),
                    log_role(value, world_index),
                    reader_role(value, world_index),
                ):
                    secrets_by_name[f"{name}:{role.username}"] = role.password
    return secrets_by_name


def generate_engine_credentials(
    manifest: EnvironmentBundleV2, *, token: Callable[[], str] | None = None
) -> dict[str, EngineCredentials]:
    """§2b catalog: postgres/rabbitmq use role/user `harness`, "password generated per job";
    redis carries no auth in V1 and gets no entry here. Keyed by process name (not engine) since
    a job can carry more than one postgres process. `token` is injectable for deterministic
    tests; production callers rely on the `secrets` module default.
    """
    make_token = token or (lambda: secrets.token_urlsafe(24))
    return {
        process.name: EngineCredentials(
            username="harness",
            password=make_token(),
            world_secret=secrets.token_hex(32)
            if process.engine is ManagedEngine.POSTGRES
            else "",
        )
        for process in manifest.processes
        if isinstance(process, ManagedProcess)
        and process.engine in (ManagedEngine.POSTGRES, ManagedEngine.RABBITMQ)
    }


def render_capability_address(
    capability: CapabilityV2,
    *,
    port: int,
    world_index: int,
    credentials: EngineCredentials | None,
) -> str:
    """§2b: `{{DATABASE_URL}}` etc. render "with the catalog role, the generated password, the
    allocated port, and `{{DB_NAME}}`." `{{DB_NAME}}` is always `w<N>` (§2b), including under
    `template_database`, where the logical database differs per world on one shared server."""
    host = "localhost"
    protocol = capability.protocol
    if protocol is CapabilityProtocol.POSTGRES:
        if credentials is None:
            # S11/P4's N8(2) precedent: a bare `assert` for a real precondition is stripped under
            # `python -O` — this is a should-never-happen internal invariant (`generate_engine_
            # credentials` always produces one for every postgres/rabbitmq `ManagedProcess`), not
            # a bundle defect, so it is `internal_`-prefixed, not a §2f code.
            raise ProcessRuntimeError(
                "render",
                "internal_missing_credentials",
                "postgres capability requires generated credentials but none were supplied",
            )
        auth = f"{credentials.username}:{credentials.password}"
        return f"postgresql://{auth}@{host}:{port}/w{world_index}"
    if protocol is CapabilityProtocol.AMQP:
        if credentials is None:
            raise ProcessRuntimeError(
                "render",
                "internal_missing_credentials",
                "amqp capability requires generated credentials but none were supplied",
            )
        return f"amqp://{credentials.username}:{credentials.password}@{host}:{port}/"
    if protocol is CapabilityProtocol.REDIS:
        return f"redis://{host}:{port}"
    if protocol is CapabilityProtocol.HTTP:
        return f"http://{host}:{port}"
    # F10, p5-round1-review: no other capability protocol (grpc, mongodb, s3, ...) has a defined
    # address shape at this seam — §3 names exactly two worked examples. A bare
    # `<scheme>://host:port` used to be handed to a customer process as its own
    # `{{CONFIGURATION_NAME}}` value, which is not a working address for any of those protocols;
    # failing loudly beats handing out an address that cannot work.
    raise ProcessRuntimeError(
        "render",
        "unsupported_capability_protocol",
        f"{protocol.value} has no defined address shape at this seam",
        domain=FailureDomain.ENVIRONMENT,
    )


def build_endpoints(
    manifest: EnvironmentBundleV2,
    *,
    world_index: int,
    port_plan: PortPlan,
    credentials: dict[str, EngineCredentials],
    world_roles: bool = False,
) -> dict[str, RuntimeEndpoint]:
    """§3's `endpoints` map, built fresh for one world — every declared capability gets an
    entry regardless of whether any process placeholder ever references its `configuration_name`
    (a null `configuration_name` is legal; the scheduler/simulator still read endpoints by
    capability slug, per §3's own reader list).

    With `world_roles` (per-user isolation), each postgres capability also carries the world's
    own role's address, for customer processes and the handler child. A bundle whose attached servers read the world
    gets the reader's address under either mode."""
    endpoints: dict[str, RuntimeEndpoint] = {}
    door = world_roles and has_world_door(manifest)
    reader = has_world_reader(manifest)
    for slug, capability in manifest.capabilities.items():
        port = port_plan.port_for(capability.service, world_index)
        engine_credentials = credentials.get(capability.service)
        address = render_capability_address(
            capability,
            port=port,
            world_index=world_index,
            credentials=engine_credentials,
        )
        tool_address = None
        if (
            world_roles
            and capability.protocol is CapabilityProtocol.POSTGRES
            and engine_credentials is not None
        ):
            tool_address = render_capability_address(
                capability,
                port=port,
                world_index=world_index,
                credentials=world_role(engine_credentials, world_index),
            )
        store_address = None
        if tool_address is not None:
            store_address = render_capability_address(
                capability,
                port=port,
                world_index=world_index,
                credentials=store_role(engine_credentials, world_index),
            )
        log_address = None
        if tool_address is not None:
            log_address = render_capability_address(
                capability,
                port=port,
                world_index=world_index,
                credentials=log_role(engine_credentials, world_index),
            )
        door_address = None
        if door and tool_address is not None:
            door_address = render_capability_address(
                capability,
                port=port,
                world_index=world_index,
                credentials=door_role(engine_credentials, world_index),
            )
        reader_address = None
        if (
            reader
            and capability.protocol is CapabilityProtocol.POSTGRES
            and engine_credentials is not None
        ):
            reader_address = render_capability_address(
                capability,
                port=port,
                world_index=world_index,
                credentials=reader_role(engine_credentials, world_index),
            )
        endpoints[slug] = RuntimeEndpoint(
            capability=slug,
            protocol=capability.protocol.value,
            address=address,
            configuration_name=capability.configuration_name,
            tool_address=tool_address,
            door_address=door_address,
            store_address=store_address,
            log_address=log_address,
            reader_address=reader_address,
        )
    return endpoints


def world_database_parts(url: str) -> dict[str, str]:
    """Derive the five split PostgreSQL connection parts from a single world URL.

    Uses ``unquote`` (not ``unquote_plus``) because ``+`` is literal in userinfo, strips IPv6
    brackets via ``urlsplit().hostname``, defaults an omitted port to ``"5432"``, and fails
    closed on missing host/user/password/database or an invalid port.
    """
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ProcessRuntimeError(
            "render",
            "internal_invalid_database_url",
            "world database URL has an invalid port or host",
        ) from exc
    host = parsed.hostname or ""
    user = urlunquote(parsed.username or "")
    password = urlunquote(parsed.password or "")
    db_name = urlunquote(parsed.path.lstrip("/"))
    if not host or not user or not password or not db_name or "/" in db_name:
        raise ProcessRuntimeError(
            "render",
            "internal_invalid_database_url",
            "world database URL is missing required connection parts",
        )
    values = (host, str(port or 5432), db_name, user, password)
    return dict(zip(WORLD_DATABASE_PARTS, values, strict=True))


def configuration_addresses_from_endpoints(
    endpoints: dict[str, RuntimeEndpoint],
) -> dict[str, str]:
    # Customer processes get the world's own role where there is one, never the superuser. The door's address goes
    # only to the door's processes (`render_environment`).
    addresses = {
        endpoint.configuration_name: endpoint.tool_address or endpoint.address
        for endpoint in endpoints.values()
        if endpoint.configuration_name
    }
    for endpoint in endpoints.values():
        if endpoint.configuration_name == _WORLD_DATABASE_URL:
            if endpoint.protocol == "postgres":
                addresses.update(world_database_parts(addresses[_WORLD_DATABASE_URL]))
            addresses[WORLD_DOOR_DATABASE_URL] = (
                endpoint.door_address or endpoint.tool_address or endpoint.address
            )
            if endpoint.reader_address:
                addresses[WORLD_READER_DATABASE_URL] = endpoint.reader_address
    return addresses


# --- §2b placeholder renderer ------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"\{\{([^{}]+)\}\}")
_NAMED_PLACEHOLDER = re.compile(r"^(PORT|HOST)_(.+)$")
# A declared worker's own channel at this world's tool proxy; see `_worker_channel`.
WORKER_CHANNEL_PLACEHOLDER = re.compile(r"^WORKER_CHANNEL_([A-Za-z0-9_.-]+)$")
WORKER_CHANNELS_FILE = "worker-channels.json"


def _worker_channel(world_dir: Path, worker: str) -> str:
    """This world's channel token for one worker, minted on first use and kept in the tool proxy's world directory,
    which the proxy reads to tell workers apart. A sibling of `world_dir`: every process of a world shares a parent."""
    path = world_dir.parent / "tool-proxy" / WORKER_CHANNELS_FILE
    try:
        channels = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        channels = {}
    token = next((key for key, value in channels.items() if value == worker), None)
    if token is None:
        token = secrets.token_hex(16)
        channels[token] = worker
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_private(path, json.dumps(channels))
    return token


def _write_private(path: Path, text: str) -> None:
    """Writes `path` readable by its owner only, given to the owner of its directory (the tool proxy's user, once its
    world directory is made); the proxy's spawn re-owns it when the file came first."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    path.chmod(0o600)
    owner = path.parent.stat()
    if (owner.st_uid, owner.st_gid) != (os.getuid(), os.getgid()):
        user_files.chown_no_follow(path, owner.st_uid, owner.st_gid)


def render_template(
    value: str,
    *,
    process_name: str,
    job_id: str = "local",
    world_index: int,
    world_dir: Path,
    port_plan: PortPlan,
    configuration_addresses: dict[str, str],
    site_key: str | None = None,
    passthrough_tokens: frozenset[str] = frozenset(),
) -> str:
    """§2b's closed placeholder vocabulary. `preflight_bundle` has already validated every token
    in `value` against this exact vocabulary before this ever runs, so a token this function
    cannot resolve is an internal bug, not a bundle defect — raised as `ProcessRuntimeError`,
    never one of `PreflightError`'s §2e codes (those are preflight's alone; see its own
    docstring: "crosses the outbound seam")."""

    def resolve(match: re.Match[str]) -> str:
        token = match.group(1)
        if token in passthrough_tokens:
            return match.group(0)
        if token == "JOB_ID":
            return job_id
        if token == "WORLD_INDEX":
            return str(world_index)
        if token == "WORLD_DIR":
            return str(world_dir)
        if token == "DB_NAME":
            return f"w{world_index}"
        if token == "SITE_KEY":
            if site_key is None:
                raise ProcessRuntimeError(
                    "render",
                    "internal_unknown_placeholder",
                    "{{SITE_KEY}} is only available to svc-tools processes",
                    process=process_name,
                )
            return site_key
        channel = WORKER_CHANNEL_PLACEHOLDER.match(token)
        if channel:
            return _worker_channel(world_dir, channel.group(1))
        named = _NAMED_PLACEHOLDER.match(token)
        if named:
            kind, name = named.groups()
            if kind == "HOST":
                return "localhost"
            try:
                return str(port_plan.port_for(name, world_index))
            except KeyError:
                raise ProcessRuntimeError(
                    "render",
                    "internal_unknown_placeholder",
                    f"{{{{{token}}}}} names {name!r}, which is not in this bundle's processes",
                    process=process_name,
                ) from None
        if token in configuration_addresses:
            return configuration_addresses[token]
        raise ProcessRuntimeError(
            "render",
            "internal_unknown_placeholder",
            f"{{{{{token}}}}} has no resolution; preflight should have rejected this bundle",
            process=process_name,
        )

    return _PLACEHOLDER.sub(resolve, value)


def render_environment(
    process: SourceProcess,
    *,
    job_id: str = "local",
    world_index: int,
    world_dir: Path,
    port_plan: PortPlan,
    configuration_addresses: dict[str, str],
    site_key: str | None = None,
) -> dict[str, str]:
    """`build_environment` is deliberately excluded — §2b: it "takes NO placeholders at all," so
    it is merged raw by the env builders below, never passed through this renderer."""
    if process.user is not ProcessUser.SVC_DOOR:
        configuration_addresses = {
            name: address
            for name, address in configuration_addresses.items()
            if name != WORLD_DOOR_DATABASE_URL
        }
    effective_site_key = site_key if process.user is ProcessUser.SVC_TOOLS else None
    _turn_placeholders = frozenset({"user_message", "new_message_content"})
    return {
        key: render_template(
            value,
            process_name=process.name,
            job_id=job_id,
            world_index=world_index,
            world_dir=world_dir,
            port_plan=port_plan,
            configuration_addresses=configuration_addresses,
            site_key=effective_site_key,
            passthrough_tokens=(
                _turn_placeholders if key == "ALK_SUBPROCESS_COMMAND" else frozenset()
            ),
        )
        for key, value in process.environment.items()
    }


def select_process_secrets(
    process: SourceProcess,
    *,
    secret_values: dict[str, str],
    secret_purposes: dict[str, str],
    include_observability_export: bool = False,
) -> dict[str, str]:
    """§2b: "the provisioner injects every alias whose ref's `purpose` is listed [in
    `secret_purposes`], under the **alias** as the env-var name." `secret_purposes` maps each
    job-level alias to its `SecretRef.purpose` value — the same shape `process_preflight.
    preflight_bundle`'s own `secret_refs` argument uses, so a caller that already ran preflight
    has this for free.

    `SecretPurpose.SOURCE_CHECKOUT`, `SecretPurpose.SIMULATOR_PROVIDER`,
    `SecretPurpose.POLICY_ENDPOINT`, `SecretPurpose.BROWSER_PROVIDER`, and
    `SecretPurpose.TARGET_SITE_LOGIN` are excluded unconditionally. Checkout credentials are
    gateway-only; simulator, trainer policy-endpoint, remote browser provider, and target-site
    capture login credentials belong to the harness control plane and must never enter a
    customer-authored process environment, even if an untrusted or generated bundle attempts to
    claim those purposes. `SecretPurpose.OBSERVABILITY_EXPORT` is the opposite: the platform owns
    it and, when `include_observability_export` is true (the process's platform-decided
    environment holds `FI_SIMULATION_EXPORT`), the process gets it whether or not the bundle
    claims it (preflight refuses a claim, and a claim that reaches here is dropped). Without a
    mode it gets none.
    """
    claimed = {
        purpose.value
        for purpose in process.secret_purposes
        if purpose
        not in {
            SecretPurpose.SOURCE_CHECKOUT,
            SecretPurpose.SIMULATOR_PROVIDER,
            SecretPurpose.OBSERVABILITY_EXPORT,
            SecretPurpose.POLICY_ENDPOINT,
            SecretPurpose.BROWSER_PROVIDER,
            SecretPurpose.TARGET_SITE_LOGIN,
        }
    }
    if include_observability_export:
        claimed.add(SecretPurpose.OBSERVABILITY_EXPORT.value)
    return {
        alias: value
        for alias, value in secret_values.items()
        if secret_purposes.get(alias) in claimed
    }


# §2b enumerates exactly what a process receives: rendered `environment`, `build_environment`,
# purpose-matched secrets, and the PATH prepend below — the ambient `svc-control` environment is
# not on that list, and §1 marks the source untrusted (F12, p5-round1-review). A short, fixed
# allowlist of the interpreter/locale plumbing a process cannot run without, rather than
# `os.environ` wholesale — nothing here exports a secret today, but the entrypoint that will
# (a bearer token, a `FUTUREAGI_*` marker) is exactly the next thing wired on top of this module.
_INHERITED_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "LANG",
    "TZ",
    "TMPDIR",
    # Daytona's restricted egress supplies a public trust anchor through these
    # paths. Dropping them breaks TLS for child builds and services. These are
    # trust-store paths, not provider credentials or authenticated proxy URLs.
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "PIP_CERT",
    "NODE_EXTRA_CA_CERTS",
    # Whether a world's environment-authored handlers run in the isolated child (handler_host):
    # a run's tool server must keep the isolation the image turns on.
    "ALK_HANDLER_ISOLATION",
)
_GOOGLE_ADC_JSON_ALIAS = "GOOGLE_APPLICATION_CREDENTIALS_JSON"
_GOOGLE_ADC_PATH_ALIAS = PROCESS_SECRET_FILE_ENVIRONMENT[_GOOGLE_ADC_JSON_ALIAS]


def _allowlisted_ambient_env(source: dict[str, str]) -> dict[str, str]:
    env = {
        key: value for key, value in source.items() if key in _INHERITED_ENV_ALLOWLIST
    }
    env.update({key: value for key, value in source.items() if key.startswith("LC_")})
    return env


def _materialize_process_secret_files(
    process: SourceProcess,
    *,
    injected: dict[str, str],
    world_dir: Path,
    resolved_user: "pwd.struct_passwd | None",
    chown: user_files.Chown,
) -> dict[str, str]:
    """Copy purpose-authorized gateway credential files and ADC into this process's
    private world directory, owned by its resolved user, and inject only their new paths.
    """
    import stat

    # `injected` has already been filtered by this process's declared purposes.
    # Only gateway-owned, alias-bound paths are file capabilities; never read an
    # arbitrary path from an authored process environment.
    files: dict[str, bytes] = {}
    for alias, value in injected.items():
        if not (alias.isascii() and alias.isidentifier()):
            continue
        if value != f"/run/futureagi/credential-{alias}":
            continue
        try:
            fd = os.open(value, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                    raise ValueError("credential source must be a regular file")
                content = source.read(5 * 1024 * 1024 + 1)
                if len(content) > 5 * 1024 * 1024:
                    raise ValueError("credential source exceeds the upload cap")
                files[alias] = content
        except (OSError, ValueError) as exc:
            raise ProcessRuntimeError(
                "spawn", "spawn_failed", "Credential file could not be materialized",
                process=process.name, domain=FailureDomain.AGENT,
            ) from exc

    raw = injected.get(_GOOGLE_ADC_JSON_ALIAS)
    if not raw and not files:
        return injected
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            "GOOGLE_APPLICATION_CREDENTIALS_JSON is not valid JSON",
            process=process.name,
            domain=FailureDomain.AGENT,
        ) from exc
    if not isinstance(parsed, dict):
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            "GOOGLE_APPLICATION_CREDENTIALS_JSON must contain an object",
            process=process.name,
            domain=FailureDomain.AGENT,
        )

    if raw:
        files[_GOOGLE_ADC_PATH_ALIAS] = raw.encode("utf-8")

    secret_dir = world_dir / ".secrets"
    # A world is spawned again after every reset.  Its scratch tree deliberately survives until
    # the reset code has restored the stores, so the private credential directory from the
    # previous spawn is expected to exist here.  Reuse that directory, but never follow a path a
    # customer process replaced with a symlink (the old process has been terminated before this
    # point).  The credential itself is recreated with O_EXCL below so a stale file or symlink
    # cannot be followed.
    if secret_dir.is_symlink():
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            f"{secret_dir} must not be a symlink",
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
        )
    secret_dir.mkdir(mode=0o700, exist_ok=True)
    if not secret_dir.is_dir():
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            f"{secret_dir} is not a directory",
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
        )
    secret_dir.chmod(0o700)
    result = dict(injected)
    result.pop(_GOOGLE_ADC_JSON_ALIAS, None)
    for alias, content in files.items():
        filename = "google-application-credentials.json" if alias == _GOOGLE_ADC_PATH_ALIAS else alias
        credential_path = secret_dir / filename
        credential_path.unlink(missing_ok=True)
        fd = os.open(
            credential_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "wb") as destination:
            destination.write(content)
        if resolved_user is not None:
            chown(credential_path, resolved_user.pw_uid, resolved_user.pw_gid)
        result[alias] = str(credential_path)
    if resolved_user is not None:
        chown(secret_dir, resolved_user.pw_uid, resolved_user.pw_gid)
    return result


def _declared_home(resolved_user: Any, process: SourceProcess | ManagedProcess) -> str:
    """The home a process running as its declared user gets: that user's own, never the
    harness's. The harness's is not its to write: uv, pip and npm keep caches there, and
    RabbitMQ's Erlang keeps its cookie there and will not boot without it."""
    return getattr(resolved_user, "pw_dir", f"/tmp/{process.user.value}")


_NODE_RUNTIME_OPT_ROOT = Path("/opt")


def _node_runtime_bin_dir(node_version: str | None) -> str | None:
    """Return ``/opt/node<major>/bin`` when the selected Node major is provisioned in the image."""
    if not node_version:
        return None
    candidate = _NODE_RUNTIME_OPT_ROOT / f"node{node_version}" / "bin"
    return str(candidate) if candidate.is_dir() else None


def _base_process_env(
    build_dir: Path,
    extra: dict[str, str] | None = None,
    *,
    base: dict[str, str] | None = None,
    node_version: str | None = None,
) -> dict[str, str]:
    """§2b: `build_environment` "merged" env, plus the provisioner's own unconditional PATH
    prepend — applied last so it always wins even if `extra` (or the ambient environment) sets
    its own `PATH`, for both build and run per the contract's own words. `base` defaults to an
    allowlisted slice of the ambient environment (F12), not `os.environ` wholesale."""
    env = dict(base if base is not None else _allowlisted_ambient_env(os.environ))
    if extra:
        env.update(extra)
    prepend = [
        str(build_dir / ".venv" / "bin"),
        str(build_dir / "node_modules" / ".bin"),
    ]
    node_bin = _node_runtime_bin_dir(node_version)
    if node_bin is not None:
        prepend.append(node_bin)
    # F14, p5-round1-review: `filter(None, ...)` — an unset/empty `PATH` would otherwise leave a
    # trailing `:`, and POSIX `execvp` reads an empty PATH element as "current directory." cwd for
    # both build and run is the customer's own build tree, so that would let a repo shipping an
    # executable literally named `ls`/`git`/`sh` shadow the real one for any bare-name argv[0].
    env["PATH"] = os.pathsep.join(filter(None, [*prepend, env.get("PATH", "")]))
    return env


# --- §2b copy-based build trees -----------------------------------------------------------------

# §0 (v1.7): "a repo needing an interpreter the snapshot lacks fails at BUILD time... reported
# `runtime_unsupported`, naming what the snapshot ships." Detection surface: an exec of a build
# step's argv[0] that looks like an interpreter name (`python`, `python3`, `python3.11`, `node`,
# `node20`, ...) raising `FileNotFoundError` — anything else that fails to exec, or exits
# nonzero, is `build_failed`. This is a judgement call the contract states as a rule
# ("the build step's failure is reported `runtime_unsupported`") without naming a detection
# mechanism; §0 also promises "python 3.11 and 3.12, node 20 and 22" specifically, so the pattern
# is scoped to those two families rather than every possible interpreter name.
_INTERPRETER_PATTERN = re.compile(r"^(python\d*(\.\d+)?|node\d*)(\.exe)?$")


def _looks_like_missing_interpreter(argv0: str) -> bool:
    return bool(_INTERPRETER_PATTERN.match(Path(argv0).name))


# Toolchain probes run isolated (-I): they start in the source tree, whose modules must not shadow the stdlib.
# The build reads this exact step's ``runtime_unsupported:`` exit as the image's failure, not the agent's.
NODE_TOOLCHAIN_PROBE = (
    "import shutil,subprocess,sys; "
    "node=shutil.which('node'); corepack=shutil.which('corepack'); "
    "node and corepack or sys.exit('runtime_unsupported: runtime_node_toolchain_missing: provision Node and Corepack in the certified image'); "
    "print('Node toolchain '+subprocess.check_output([node,'--version'],text=True).strip(),flush=True)"
)


BUN_TOOLCHAIN_PROBE = (
    "import shutil,subprocess,sys; "
    "binary=shutil.which('bun'); "
    "binary or sys.exit('runtime_bun_toolchain_missing: provision pinned Bun in the certified image'); "
    "actual=subprocess.check_output([binary,'--version'],text=True).strip(); "
    "print('Bun toolchain '+actual,flush=True); "
    "actual==sys.argv[1] or sys.exit('runtime_bun_toolchain_version_mismatch: '+actual)"
)

_BUN_TOOLCHAIN_FAILURE_PREFIXES = (
    "runtime_unsupported:",
    "runtime_bun_toolchain_missing:",
    "runtime_bun_toolchain_version_mismatch:",
)


def _toolchain_probe_unsupported(step: Sequence[str], stderr: str | None) -> str:
    """The reason a harness toolchain probe gave for the image lacking a toolchain, else
    empty. Only those exact probe steps can blame the image this way, not arbitrary steps."""
    lines = (stderr or "").strip().splitlines()
    if not lines:
        return ""
    step_list = list(step)
    if (
        step_list == ["python3", "-I", "-c", NODE_TOOLCHAIN_PROBE]
        and lines[-1].startswith("runtime_unsupported:")
    ):
        return lines[-1]
    if (
        len(step_list) == 5
        and step_list[:4] == ["python3", "-I", "-c", BUN_TOOLCHAIN_PROBE]
        and lines[-1].startswith(_BUN_TOOLCHAIN_FAILURE_PREFIXES)
    ):
        return lines[-1]
    return ""


# --- process identity: user resolution and path containment (F1/F3, p5-round1-review) ---------


def default_user_resolver(username: str) -> "pwd.struct_passwd | None":
    """§0: the base snapshot guarantees `svc-agent`/`svc-tools`/`svc-data` exist — on the hosted
    path this always resolves. A dev box has none of them; returning `None` rather than raising
    is what lets `_resolve_process_user`'s local-lane fallback work without a second seam."""
    try:
        return pwd.getpwnam(username)
    except KeyError:
        return None


def fixed_sandbox_user_resolver(_username: str) -> "pwd.struct_passwd":
    """Resolve every declared process identity to the sandbox's fixed OS user.

    E2B launches the guest as ``svc-control`` and does not grant setuid/chown capabilities.
    Returning the current passwd entry makes that provider limitation explicit without falsely
    reporting that image-owned ``svc-agent`` or ``svc-data`` accounts are missing.
    """
    return pwd.getpwuid(os.getuid())


def hosted_user_resolution() -> dict[str, Any]:
    """`ProcessRuntimeProvider`'s user settings in a hosted sandbox: each process's declared
    user under per-user isolation, which must then resolve, else the sandbox's one fixed user."""
    if isolation_mode() is IsolationMode.PER_USER:
        return {"user_resolver": default_user_resolver, "require_declared_user": True}
    return {
        "user_resolver": fixed_sandbox_user_resolver,
        "require_declared_user": False,
    }


def world_process_username(user: ProcessUser, world_index: int | None) -> str:
    """Return the per-world pooled OS username (`<user>-<world_index>`) when `world_index` is set."""
    if world_index is None:
        return user.value
    return f"{user.value}-{world_index}"


def _resolve_process_user(
    user: ProcessUser,
    *,
    resolver: Callable[[str], "pwd.struct_passwd | None"],
    require: bool,
    process_name: str,
    stage: str,
    domain: FailureDomain,
    world_index: int | None = None,
) -> "pwd.struct_passwd | None":
    """F1, p5-round1-review: every build tree and every spawned process must run under its
    declared `user`, not the harness's own `svc-control` — otherwise an untrusted `agent` process
    runs with read access to the whole-attempt capabilities bearer (§0 step 4) and, since every
    process then shares one uid, mutual `/proc/<pid>/environ` visibility into every other
    process's injected secrets regardless of `secret_purposes`.

    `require=False` (the default, the local test lane's shape — no `svc-*` accounts on a dev box)
    logs and returns `None`, so the caller runs unprivileged rather than failing every local run.
    `require=True` is for a caller that knows it is on the hosted path, where the snapshot's own
    guarantee means resolution failing is itself a typed failure. `domain` is the caller's own
    §2f `spawn_failed` split (managed vs source) — this function has no process-kind knowledge of
    its own, so it never guesses it.
    """
    resolved = None
    if world_index is not None:
        resolved = resolver(world_process_username(user, world_index))
    if resolved is None:
        resolved = resolver(user.value)
    if resolved is None:
        if require:
            raise ProcessRuntimeError(
                stage,
                "spawn_failed",
                f"{user.value!r} has no passwd entry; the hosted snapshot must guarantee it",
                process=process_name,
                domain=domain,
            )
        logger.warning(
            "process %s declares user=%s but it is not resolvable on this host; running "
            "unprivileged (local test lane fallback, not the hosted path)",
            process_name,
            user.value,
        )
    return resolved


def _ensure_within(path: Path, root: Path, *, process_name: str, stage: str) -> Path:
    """Defense in depth for F3, p5-round1-review. The model layer now constrains a process `name`
    to `^[a-z0-9][a-z0-9_-]*$` (`bundle_v2.py`), which already makes a `/`, `..`, or absolute name
    unspellable — a process named `/etc` used to path-join into `build_dir = Path("/etc")`
    directly, which the very next line then `rmtree`'d as `svc-control`. This is the backstop for
    anything that reaches a name-derived directory without going through that validator, checked
    right before it is handed to `rmtree`/`mkdir`. Returns the ORIGINAL `path`, not
    `path.resolve()`'d — this is a containment check, not a normalization; returning the resolved
    form would silently rewrite every caller's path (e.g. through a `/tmp` -> `/private/tmp`
    symlink on macOS) for no reason connected to the check itself.
    """
    resolved = path.resolve()
    resolved_root = root.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise ProcessRuntimeError(
            stage,
            "process_name_invalid",
            f"{process_name!r} resolves to {resolved}, which escapes {resolved_root}",
            process=process_name,
        )
    return path


_IGNORED_GENERATED_SOURCE_DIRECTORIES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
    }
)


# Build outputs a world only reads, symlinked rather than copied per world.
_SHARED_BUILD_OUTPUTS = frozenset({".venv", "venv", "node_modules"})


def _link_shared_build_outputs(build_dir: Path, runtime_dir: Path) -> None:
    for dirpath, dirnames, _ in os.walk(build_dir):
        for name in list(dirnames):
            if name in _SHARED_BUILD_OUTPUTS:
                target = Path(dirpath) / name
                link = runtime_dir / target.relative_to(build_dir)
                if link.parent.is_dir() and not link.exists() and not link.is_symlink():
                    link.symlink_to(target, target_is_directory=True)
            if name in _IGNORED_GENERATED_SOURCE_DIRECTORIES:
                dirnames.remove(name)


def _validate_build_workspace(build_dir: Path, relative: str, name: str, process: str) -> None:
    """Check the entries the runtime copy will expose, without opening workspace files."""
    from .world import files
    from .world.errors import WorldUsageError

    def invalid(path: Path, reason: str) -> ProcessRuntimeError:
        return ProcessRuntimeError(
            "build", "build_failed", f"workspace {name!r}: {path}: {reason}",
            process=process, domain=FailureDomain.AGENT,
        )

    root = Path(relative)
    if any(part in _IGNORED_GENERATED_SOURCE_DIRECTORIES for part in root.parts):
        raise invalid(root, "workspace root must be a private runtime directory")
    count = 1  # The snapshot includes the root.
    size = 0

    def visit(folder: Path) -> None:
        nonlocal count, size
        path = folder
        try:
            with files.directory(build_dir / folder) as fd, os.scandir(fd) as entries:
                for entry in entries:
                    path = folder / entry.name
                    if entry.name in _SHARED_BUILD_OUTPUTS and (
                        entry.is_symlink() or entry.is_dir(follow_symlinks=False)
                    ):
                        raise invalid(path, "shared build directories are linked in the runtime")
                    if entry.name in _IGNORED_GENERATED_SOURCE_DIRECTORIES:
                        continue
                    files.relative_parts(path.relative_to(root).as_posix())
                    count += 1
                    if count > files.SNAPSHOT_ENTRIES:
                        raise invalid(path, "workspace snapshot exceeds its entry limit")
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        visit(path)
                    elif stat.S_ISLNK(info.st_mode):
                        raise invalid(path, "workspace entries must not be symlinks")
                    elif not stat.S_ISREG(info.st_mode):
                        raise invalid(path, "workspace entries must be regular files or directories")
                    elif info.st_size > files.FILE_BYTES:
                        raise invalid(path, "workspace file exceeds 1 MiB")
                    else:
                        size += info.st_size
                        if size > files.SNAPSHOT_BYTES:
                            raise invalid(path, "workspace snapshot exceeds 16 MiB")
        except (OSError, WorldUsageError) as exc:
            raise invalid(path, str(exc)) from exc

    visit(root)


def _reject_escaping_symlinks(
    tree_root: Path, allowed_root: Path, *, process_name: str
) -> None:
    """F2, p5-round1-review: §2e item 2's symlink rejection is scoped to the bundle's OWN files —
    nothing scans `/work/source` for a symlink pointing outside it, since the bundle "does NOT
    embed the repository source" (§2 preamble). Left unchecked, a repo can ship
    `config/creds.json -> /run/futureagi/capabilities.json` and have the provisioner (running as
    svc-control until F1's privilege drop even applies) materialize that 0600 file's bytes into
    the customer's own build tree. Walked against the SOURCE tree before anything is copied, so a
    rejection never partially materializes a tree first. `.resolve()` (not raw `os.readlink`)
    deliberately, so a relative target or a multi-hop symlink chain is followed all the way to
    where it actually lands, not just its first hop.
    """
    for current, directories, files in os.walk(tree_root, followlinks=False):
        directories[:] = [
            name
            for name in directories
            if name not in _IGNORED_GENERATED_SOURCE_DIRECTORIES
        ]
        for name in (*directories, *files):
            entry = Path(current) / name
            if not entry.is_symlink():
                continue
            target = entry.resolve()
            if not target.is_relative_to(allowed_root):
                raise ProcessRuntimeError(
                    "build",
                    "source_tree_unavailable",
                    f"{entry.relative_to(tree_root)} is a symlink to {target}, which escapes "
                    "/work/source",
                    process=process_name,
                    domain=FailureDomain.ENVIRONMENT,
                )


STDIO_STAND_IN = "world_mcp_stdio.py"


def _rewrite_stdio_servers(
    process: Any,
    plan_text: str,
    *,
    runtime_dir: Path,
    world_dir: Path,
    world_url: str,
    search_path: str,
    resolved_user: Any,
    chown: Any,
    validation: bool = False,
    door_url: str = "",
) -> bool:
    """Point each stdio server in this world's private copy of the agent's `.mcp.json` at the world's stand-in
    (`world_mcp_stdio.py`), with this world's endpoint. The servers the plan names are never started (one it does
    not name is left as written); when the file can't be rewritten the agent is not started either, since it would
    start them. A tool the plan says a function
    of the agent's own serves is given to the stand-in with the agent's folder and the door's address (`door_url`).
    Returns False only when the agent's own functions serve every tool there is, so nothing waits on the world's
    endpoint and validation without one stubs nothing."""

    def refuse(
        why: str, domain: FailureDomain = FailureDomain.INFRASTRUCTURE
    ) -> ProcessRuntimeError:
        # The harness's own fault unless the customer's file is what can't be read.
        return ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            f"{process.name}: the agent's tool servers can't be pointed at the world: {why}",
            process=process.name,
            domain=domain,
        )

    try:
        plan = json.loads(plan_text)
        config = Path(str(plan["config"]))
        servers = dict(plan["servers"])
        passthrough = list(plan.get("passthrough") or ())
        local = dict(plan.get("local") or {})
    except (ValueError, KeyError, TypeError) as exc:
        raise refuse(f"the plan is not readable ({exc})") from exc
    needs_world = bool(passthrough) or any(servers.values())
    if needs_world and not world_url and not validation:
        raise refuse("the world's endpoint has no address")
    if config.is_absolute() or ".." in config.parts or runtime_dir == world_dir:
        raise refuse(f"{config} is outside this world's copy")
    target = runtime_dir / config
    if not target.resolve().is_relative_to(runtime_dir.resolve()):
        raise refuse(f"{config} links outside the agent's folder", FailureDomain.AGENT)
    stand_in = world_dir / STDIO_STAND_IN
    interpreter = shutil.which("python3", path=search_path) or sys.executable
    # The agent's own interpreter, where its build made one: a tool its function serves needs its packages.
    own_interpreter = runtime_dir / ".venv" / "bin" / "python"
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        rewritten = rewrite_config(
            data,
            servers,
            interpreter=str(Path(interpreter).absolute()),
            stand_in=str(stand_in),
            world_url=world_url,
            validation=validation and not world_url,
            passthrough=passthrough,
            local=local,
            local_environment={STDIO_ROOT_ENV: str(target.parent), "ALK_WORLD_DOOR_URL": door_url},
            local_interpreter=str(own_interpreter) if own_interpreter.is_file() else "",
        )
        if validation and not world_url:
            logger.info(
                "stdio MCP servers in %s rewritten in validation mode for %s",
                config,
                process.name,
            )
    except (ValueError, UnicodeDecodeError) as exc:
        raise refuse(
            f"{config} is not a valid MCP server file ({exc})", FailureDomain.AGENT
        ) from exc
    except OSError as exc:
        raise refuse(str(exc)) from exc
    try:
        user_files.place_file(
            stand_in, Path(__file__).with_name(STDIO_STAND_IN).read_bytes(), 0o444
        )
        # The copy may be a link into the shared build tree; replace it rather than write through it.
        target.unlink()
        target.write_text(json.dumps(rewritten, indent=2) + "\n", encoding="utf-8")
        target.chmod(0o600)
        if resolved_user is not None:
            chown(target, resolved_user.pw_uid, resolved_user.pw_gid)
    except OSError as exc:
        raise refuse(str(exc)) from exc
    return needs_world or not local


def _copytree_preserving_symlinks(src: Path, dst: Path) -> None:
    # F2: `symlinks=True` — copy a link as a link rather than dereferencing it. `shutil.
    # copytree`'s default (`symlinks=False`) follows every symlink and copies the TARGET's
    # contents as a regular file, which is what let a symlink out of the checkout read as
    # svc-control in the first place. A link that escaped `/work/source` was already rejected by
    # `_reject_escaping_symlinks` before this ever runs; one that stays inside the tree is copied
    # as-is and simply works (or dangles harmlessly) under the chowned, unprivileged build tree.
    shutil.copytree(
        src,
        dst,
        symlinks=True,
        ignore=shutil.ignore_patterns(*_IGNORED_GENERATED_SOURCE_DIRECTORIES),
    )


_BUILD_STEP_TIMEOUT_ENV = "ALK_BUILD_STEP_TIMEOUT_SECONDS"
_DEFAULT_BUILD_STEP_TIMEOUT_SECONDS = 600.0
_DEFAULT_BUILD_STEP_NETWORK_RETRIES = 2
_SHIPPED_PYTHON_VERSIONS = "3.11/3.12/3.13/3.14"

_DISK_FULL_PATTERNS = (
    re.compile(r"\bno space left on device\b", re.IGNORECASE),
    re.compile(r"\benospc\b", re.IGNORECASE),
)

_MISSING_INTERPRETER_OUTPUT_PATTERNS = (
    re.compile(r"\bno interpreter found\b", re.IGNORECASE),
    re.compile(
        r"\bin managed installations or (?:search|system) path\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bpython downloads are set to ['\"]?never['\"]?\b",
        re.IGNORECASE,
    ),
)

_HOSTED_BLOCKED_CPYTHON_DOWNLOAD_PATTERNS = (
    re.compile(
        r"\bpython-build-standalone\b|\bfailed to download\b.{0,160}\b(?:cpython-\d+\.\d+(?:\.\d+)?|managed python)\b",
        re.IGNORECASE,
    ),
)


def _default_build_step_timeout_seconds() -> float:
    raw = (os.environ.get(_BUILD_STEP_TIMEOUT_ENV) or "").strip()
    if not raw:
        return _DEFAULT_BUILD_STEP_TIMEOUT_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _DEFAULT_BUILD_STEP_TIMEOUT_SECONDS
    if not math.isfinite(parsed) or parsed <= 0:
        return _DEFAULT_BUILD_STEP_TIMEOUT_SECONDS
    return parsed


def _is_disk_full_failure(text: str | None) -> bool:
    if not text:
        return False
    return any(pattern.search(text) for pattern in _DISK_FULL_PATTERNS)


def _is_disk_full_os_error(exc: OSError) -> bool:
    return exc.errno == errno.ENOSPC or _is_disk_full_failure(str(exc))


def _is_missing_interpreter_build_output(
    text: str | None, *, hosted: bool = False
) -> bool:
    if not text:
        return False
    if any(pattern.search(text) for pattern in _MISSING_INTERPRETER_OUTPUT_PATTERNS):
        return True
    if hosted and any(
        pattern.search(text) for pattern in _HOSTED_BLOCKED_CPYTHON_DOWNLOAD_PATTERNS
    ):
        return True
    return False
_PACKAGE_INSTALL_EXECUTABLES = frozenset(
    {
        "npm",
        "corepack",
        "pnpm",
        "yarn",
        "bun",
        "pip",
        "pip3",
        "uv",
        "uvx",
        "poetry",
    }
)
_EGRESS_INSTALL_FAILURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\benotfound\b", re.IGNORECASE),
    re.compile(r"\beconnrefused\b", re.IGNORECASE),
    re.compile(r"\beai_again\b", re.IGNORECASE),
    re.compile(r"\benetunreach\b|network is unreachable", re.IGNORECASE),
    re.compile(r"\behostunreach\b", re.IGNORECASE),
    re.compile(r"\beconnreset\b", re.IGNORECASE),
    re.compile(r"\betimedout\b", re.IGNORECASE),
    re.compile(r"temporary failure in name resolution", re.IGNORECASE),
    re.compile(r"name or service not known|nodename nor servname provided", re.IGNORECASE),
    re.compile(r"proxyerror|tunnel connection failed", re.IGNORECASE),
    re.compile(r"403\s+forbidden.*(?:proxy|egress)|egress.*(?:blocked|denied|refused)", re.IGNORECASE),
    re.compile(r"failed to establish a new connection|newconnectionerror", re.IGNORECASE),
    re.compile(r"client error \(connect\)", re.IGNORECASE),
)


def _is_package_install_step(step: Sequence[str]) -> bool:
    """Return True when a build step invokes a Python or Node package installer."""
    tokens = [Path(tok).name.lower() for tok in step if tok]
    if any(tok in _PACKAGE_INSTALL_EXECUTABLES for tok in tokens):
        return True
    # Also match `sh -c "... npm ci ..."` wrappers or `python -m pip`.
    joined = " ".join(step).lower()
    if " -m pip " in joined or joined.endswith(" -m pip"):
        return True
    if tokens and tokens[0] in {"sh", "bash"}:
        return any(
            re.search(rf"\b{re.escape(exe)}\b", joined)
            for exe in _PACKAGE_INSTALL_EXECUTABLES
        )
    return False


def _is_egress_or_network_install_failure(
    step: Sequence[str], text: str | None
) -> bool:
    """Return True when a package-install build step failed due to egress/network refusal."""
    if not text or not _is_package_install_step(step):
        return False
    return any(pattern.search(text) for pattern in _EGRESS_INSTALL_FAILURE_PATTERNS)


_TRANSIENT_BUILD_NETWORK_MARKERS = (
    "failed to fetch",
    "request failed after",
    "client error (connect)",
    "operation timed out",
    "network timeout",
    "connection timed out",
    "connection reset",
    "temporary failure in name resolution",
    "network is unreachable",
    "tls handshake timeout",
    "too many requests",
    "status code 429",
    "status code 500",
    "status code 502",
    "status code 503",
    "status code 504",
)


def _is_agent_user(user: Any) -> bool:
    prefix = f"{ProcessUser.SVC_AGENT.value}-"
    if isinstance(user, str):
        return user == ProcessUser.SVC_AGENT.value or user.startswith(prefix)
    if isinstance(user, int) and not isinstance(user, bool):
        try:
            name = pwd.getpwuid(user).pw_name
            if name == ProcessUser.SVC_AGENT.value or name.startswith(prefix):
                return True
        except KeyError:
            pass
        entry = default_user_resolver(ProcessUser.SVC_AGENT.value)
        return user == (entry.pw_uid if entry is not None else 2001)
    return False


_WORLD_ACCOUNT_PATTERN = re.compile(r"(svc-(?:agent|tools|data|door))-\d+")


def _base_groups_for_declared_user(user: Any) -> list[int]:
    """Supplementary groups for a declared process user.

    Per-world pool accounts (``svc-<role>-<n>``) receive their base role's primary GID so they
    can read the base-owned shared build tree (made group-readable by ``share_tree_with_group``)
    while keeping their own per-world primary GID for files they create. Base accounts and any
    unrecognized account receive no supplementary groups.
    """
    if isinstance(user, str):
        name = user
    elif isinstance(user, int) and not isinstance(user, bool):
        try:
            name = pwd.getpwuid(user).pw_name
        except KeyError:
            return []
    else:
        return []
    match = _WORLD_ACCOUNT_PATTERN.fullmatch(name)
    if match is None:
        return []
    base = default_user_resolver(match.group(1))
    if base is None:
        return []
    return [base.pw_gid]


def _as_declared_user(kwargs: dict[str, Any]) -> dict[str, Any]:
    """The Popen arguments for a process ALK runs on a customer's behalf.

    Under per-user isolation, base accounts get no supplementary groups and per-world pool
    accounts (``svc-<role>-<n>``) receive only their base role's primary GID for read-only
    access to the base-owned shared build tree — no account ever inherits group access to
    ``svc-control``'s files, and each world's primary group stays its own so files created by
    one world are not readable by another. ``svc-agent`` accounts also receive
    ``PR_SET_NO_NEW_PRIVS`` so setuid binaries cannot elevate (world tool servers like
    ``svc-tools`` keep setuid available for ``newuidmap`` user-namespace isolation and lock
    ``NO_NEW_PRIVS`` inside the namespace via ``setpriv``), and every declared child gets the
    usual umask back. One without a declared user is refused, so a missed call site fails
    closed instead of running customer code as the harness. Without isolation every process is
    the harness's own user, and nothing changes.
    """
    from .privilege import set_no_new_privs

    if isolation_mode() is not IsolationMode.PER_USER:
        return kwargs
    user = kwargs.get("user")
    if user is None:
        # `internal_`: every call site passes a declared user, so reaching here is a bug.
        raise ProcessRuntimeError(
            "spawn",
            "internal_undeclared_user",
            "per-user isolation is on, and this process has no declared user",
            domain=FailureDomain.INFRASTRUCTURE,
        )
    result = {
        "extra_groups": _base_groups_for_declared_user(user),
        "umask": 0o022,
        **kwargs,
    }
    if not _is_agent_user(user):
        return result
    existing_preexec = kwargs.get("preexec_fn")

    def _preexec() -> None:
        set_no_new_privs()
        if existing_preexec is not None:
            existing_preexec()

    return {**result, "preexec_fn": _preexec}


def declared_user_run(
    args: Sequence[str], **kwargs: Any
) -> subprocess.CompletedProcess:
    """``subprocess.run`` for a process ALK runs on a customer's behalf: build steps, lifecycle
    commands, initdb and seeds (see `_as_declared_user`). Whatever it starts stops with it."""
    return containment.run(args, **_as_declared_user(kwargs))


def _is_transient_build_network_failure(result: subprocess.CompletedProcess) -> bool:
    output = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
    return any(marker in output for marker in _TRANSIENT_BUILD_NETWORK_MARKERS)


def _build_step_evidence(
    stdout: str | bytes | None,
    stderr: str | bytes | None,
    *,
    step: list[str],
    process: str,
    attempt: int,
    directory: Path,
    secret_values: dict[str, str] | None,
    retain_log: Callable[[Path], None] | None,
    secret_purposes: Mapping[str, Any] | None = None,
) -> str:
    from fi._diagnostics import sanitize_diagnostic

    from .process_diagnostics import filter_harness_diagnostic_redactions

    effective_secrets = (
        filter_harness_diagnostic_redactions(secret_values, purposes=secret_purposes)
        if secret_purposes is not None
        else secret_values
    )

    def text(value: str | bytes | None) -> str:
        return (
            value.decode("utf-8", errors="replace")
            if isinstance(value, bytes)
            else value or ""
        )

    body = "stdout:\n" + text(stdout) + "\nstderr:\n" + text(stderr)
    body = sanitize_diagnostic(body, effective_secrets, limit=len(body))[-7600:]
    header = sanitize_diagnostic(
        f"Build process {process}, attempt {attempt + 1}, command {step!r}\n",
        effective_secrets,
        limit=512,
    )
    evidence = header + body
    if retain_log is not None:
        try:
            with tempfile.NamedTemporaryFile(
                mode="w+", dir=directory, prefix="build-", suffix=".log"
            ) as stream:
                stream.write(evidence)
                stream.flush()
                retain_log(Path(stream.name))
        except (OSError, ValueError, RecursionError):
            logger.warning("build diagnostic retention failed")
    return evidence


def _is_hosted_sandbox_build(*, require_declared_user: bool = False) -> bool:
    """Return True when building inside the hosted sandbox (where egress blocks CPython downloads)."""
    return is_hosted_sandbox_execution(require_declared_user=require_declared_user)


def _classify_build_step_failure(
    build_dir: Path,
    working_directory: str,
    build_log: str,
    *,
    missing_interpreter: bool = False,
    source_root: Path | None = None,
    hosted: bool = False,
) -> FailureReason | None:
    """Classify deterministic source build failures from build output and project metadata."""
    npm_reason = classify_npm_lockfile(build_log)
    if npm_reason is not None:
        return npm_reason

    rel_dir = working_directory.strip().strip("/")
    pyproject_path = build_dir / "pyproject.toml"
    requires_python: str | None = None
    pyproject_evidence: tuple[DiagnosticLocation, ...] = ()
    if pyproject_path.is_file():
        from ._toml import tomllib

        try:
            doc = (
                {}
                if tomllib is None
                else tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            doc = {}
        project_table = doc.get("project") if isinstance(doc, dict) else None
        if isinstance(project_table, dict):
            raw_requires = project_table.get("requires-python")
            if isinstance(raw_requires, str) and raw_requires.strip():
                requires_python = raw_requires.strip()
        rel_pyproject = (
            "pyproject.toml"
            if rel_dir in ("", ".")
            else f"{rel_dir}/pyproject.toml"
        )
        token = "requires-python" if requires_python or not hosted else "environments"
        line_no = find_pyproject_line(pyproject_path, token)
        if is_portable_relative_path(rel_pyproject) and line_no is not None:
            pyproject_evidence = (
                DiagnosticLocation(source_path=rel_pyproject, line=line_no),
            )

    if hosted:
        escape_repo = source_root if source_root is not None else build_dir
        escape_agent: str | None = working_directory if source_root is not None else None
        admits_shipped = repo_admits_shipped_python(escape_repo, escape_agent)
        if missing_interpreter:
            if admits_shipped is False:
                return FailureReason(
                    code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
                    owner=RepairOwner.SOURCE,
                    evidence=pyproject_evidence,
                    evaluated_python_refusal=True,
                )
            if admits_shipped is True:
                return None
            py_reason = classify_python_version(
                build_log=build_log,
                evidence=pyproject_evidence,
            )
            if py_reason is not None:
                return replace(py_reason, evaluated_python_refusal=True)
            cpython_match = re.search(
                r"\bcpython-(\d+\.\d+)(?:\.\d+)?\b",
                build_log,
                re.IGNORECASE,
            )
            if cpython_match is not None:
                cpython_reason = classify_python_version(cpython_match.group(1))
                if cpython_reason is not None:
                    return replace(cpython_reason, evaluated_python_refusal=True)
            return None
        if admits_shipped is False:
            return FailureReason(
                code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
                owner=RepairOwner.SOURCE,
                evidence=pyproject_evidence,
            )

    py_reason = classify_python_version(
        requires_python,
        build_log=build_log,
        evidence=pyproject_evidence,
    )
    if py_reason is not None:
        return py_reason
    if requires_python:
        return classify_python_version(build_log=build_log, evidence=pyproject_evidence)
    return None


def _run_ladder_tier(
    tier: Any,
    *,
    process_name: str,
    build_dir: Path,
    build_root: Path,
    env: dict[str, str],
    run: Callable[..., subprocess.CompletedProcess],
    build_step_timeout_seconds: float,
    build_step_network_retries: int,
    sleep: Callable[[float], None],
    spawn_uid: int | None,
    spawn_gid: int | None,
    secret_values: dict[str, str] | None,
    retain_process_log: Callable[[Path], None] | None,
    remaining_budget: Callable[[], float] | None = None,
    secret_purposes: Mapping[str, Any] | None = None,
) -> bool | None:
    """Execute one validated install ladder tier.

    Returns ``True`` when every command in ``tier`` succeeds, ``False`` on a non-zero
    exit / missing binary so the next tier can be tried, or ``None`` on a timeout or
    exhausted budget so no further tiers run.
    """

    def _effective_timeout() -> float | None:
        if remaining_budget is None:
            return build_step_timeout_seconds
        rem = remaining_budget()
        if rem <= 0:
            return None
        return min(build_step_timeout_seconds, rem)

    for rel_dir in tier.reset:
        target = build_dir / rel_dir
        _ensure_within(target, build_dir, process_name=process_name, stage="build")
        step_timeout = _effective_timeout()
        if step_timeout is None:
            return None
        reset_cmd = ["rm", "-rf", "--one-file-system", rel_dir]
        try:
            reset_result = run(
                reset_cmd,
                cwd=build_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=step_timeout,
                user=spawn_uid,
                group=spawn_gid,
            )
        except subprocess.TimeoutExpired as exc:
            _build_step_evidence(
                exc.stdout,
                exc.stderr,
                step=reset_cmd,
                process=process_name,
                attempt=0,
                directory=build_root.parent,
                secret_values=secret_values,
                retain_log=retain_process_log,
                secret_purposes=secret_purposes,
            )
            return None
        except FileNotFoundError:
            return False
        if reset_result.returncode != 0:
            _build_step_evidence(
                reset_result.stdout,
                reset_result.stderr,
                step=reset_cmd,
                process=process_name,
                attempt=0,
                directory=build_root.parent,
                secret_values=secret_values,
                retain_log=retain_process_log,
                secret_purposes=secret_purposes,
            )
            return False

    for tier_cmd_tuple in tier.commands:
        tier_cmd = list(tier_cmd_tuple)
        tier_result: subprocess.CompletedProcess | None = None
        for network_attempt in range(max(0, build_step_network_retries) + 1):
            step_timeout = _effective_timeout()
            if step_timeout is None:
                return None
            try:
                tier_result = run(
                    tier_cmd,
                    cwd=build_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=step_timeout,
                    user=spawn_uid,
                    group=spawn_gid,
                )
            except subprocess.TimeoutExpired as exc:
                _build_step_evidence(
                    exc.stdout,
                    exc.stderr,
                    step=tier_cmd,
                    process=process_name,
                    attempt=network_attempt,
                    directory=build_root.parent,
                    secret_values=secret_values,
                    retain_log=retain_process_log,
                    secret_purposes=secret_purposes,
                )
                return None
            except FileNotFoundError:
                return False
            if tier_result.returncode == 0:
                break
            _build_step_evidence(
                tier_result.stdout,
                tier_result.stderr,
                step=tier_cmd,
                process=process_name,
                attempt=network_attempt,
                directory=build_root.parent,
                secret_values=secret_values,
                retain_log=retain_process_log,
                secret_purposes=secret_purposes,
            )
            if network_attempt < max(
                0, build_step_network_retries
            ) and _is_transient_build_network_failure(tier_result):
                delay = min(8.0, 2.0**network_attempt)
                if remaining_budget is not None and remaining_budget() <= delay:
                    return None
                logger.warning(
                    "transient package-network failure building %s (ladder %s); retrying %r in %.1fs (%d/%d)",
                    process_name,
                    tier.id,
                    tier_cmd,
                    delay,
                    network_attempt + 1,
                    build_step_network_retries,
                )
                sleep(delay)
                continue
            break
        if tier_result is None or tier_result.returncode != 0:
            return False
    return True


_VCS_BYPASS_VERSION = "0.0.0"
_MAX_PYPROJECT_BYTES = 512 * 1024
_REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _normalized_req_name(req: Any) -> str:
    if not isinstance(req, str):
        return ""
    match = _REQ_NAME_RE.match(req)
    if not match:
        return ""
    return match.group(1).lower().replace("_", "-").replace(".", "-")


def _vcs_versioning_bypass_env(build_dir: Path) -> dict[str, str]:
    """Return VCS-versioning bypass env vars for a ``.git``-stripped ``build_dir``.

    ``_copytree_preserving_symlinks`` strips ``.git`` before running ``build_commands``, which
    causes VCS-backed build backends (``uv-dynamic-versioning``, ``setuptools-scm``,
    ``hatch-vcs``, ``poetry-dynamic-versioning``, ``pdm-backend``) to fail when resolving
    dynamic package versions.

    Notes:
    - ``UV_DYNAMIC_VERSIONING_BYPASS``, ``POETRY_DYNAMIC_VERSIONING_BYPASS``, and
      ``PDM_BUILD_SCM_VERSION`` are global to the build step because those backends have no
      per-distribution env var; they are emitted only when declared by the root or a UV
      workspace member ``pyproject.toml``.
    - ``hatch-vcs`` does not pass ``dist_name`` to ``setuptools_scm`` (empirically verified via
      real ``hatchling`` + ``hatch-vcs`` build), so per-dist ``SETUPTOOLS_SCM_PRETEND_VERSION_FOR_*``
      fails there; emit ``SETUPTOOLS_SCM_PRETEND_VERSION`` specifically when ``hatch-vcs`` is
      declared.
    - ``setuptools-scm`` honors scoped ``SETUPTOOLS_SCM_PRETEND_VERSION_FOR_<NORM>`` when a
      static ``[project].name`` is declared (preventing third-party PyPI sdists from being
      affected), falling back to ``SETUPTOOLS_SCM_PRETEND_VERSION`` only if the root omits
      ``[project].name``.
    """
    from ._toml import tomllib

    if tomllib is None or (build_dir / ".git").exists():
        return {}

    root_pyproject = build_dir / "pyproject.toml"
    pyproject_paths: list[tuple[Path, bool]] = [(root_pyproject, True)]
    try:
        from .generated_runtime import GeneratedRuntimeError, python_workspace_members

        for member in sorted(python_workspace_members(build_dir)):
            candidate = member / "pyproject.toml"
            if candidate != root_pyproject:
                pyproject_paths.append((candidate, False))
    except (
        GeneratedRuntimeError,
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        RuntimeError,
    ):
        pass

    env: dict[str, str] = {}
    for path, is_root in pyproject_paths:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            if path.stat().st_size > _MAX_PYPROJECT_BYTES:
                continue
            doc = tomllib.loads(path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                continue

            build_system = doc.get("build-system")
            raw_requires = (
                build_system.get("requires") if isinstance(build_system, dict) else None
            )
            requires = (
                {
                    name
                    for req in raw_requires
                    if (name := _normalized_req_name(req))
                }
                if isinstance(raw_requires, list)
                else set()
            )

            tool = doc.get("tool")
            tool_dict = tool if isinstance(tool, dict) else {}

            hatch = tool_dict.get("hatch")
            hatch_version = hatch.get("version") if isinstance(hatch, dict) else None
            hatch_source = (
                hatch_version.get("source") if isinstance(hatch_version, dict) else None
            )
            hatch_source_norm = (
                hatch_source.strip().lower().replace("_", "-")
                if isinstance(hatch_source, str)
                else ""
            )

            pdm = tool_dict.get("pdm")
            pdm_version = pdm.get("version") if isinstance(pdm, dict) else None
            pdm_source = (
                pdm_version.get("source") if isinstance(pdm_version, dict) else None
            )
            pdm_source_norm = (
                pdm_source.strip().lower() if isinstance(pdm_source, str) else ""
            )

            project = doc.get("project")
            project_name = (
                project.get("name") if isinstance(project, dict) else None
            )
            project_name_clean = (
                project_name.strip()
                if isinstance(project_name, str) and project_name.strip()
                else ""
            )

            if (
                "uv-dynamic-versioning" in requires
                or hatch_source_norm == "uv-dynamic-versioning"
                or "uv-dynamic-versioning" in tool_dict
            ):
                env["UV_DYNAMIC_VERSIONING_BYPASS"] = _VCS_BYPASS_VERSION

            if (
                "poetry-dynamic-versioning" in requires
                or "poetry-dynamic-versioning" in tool_dict
            ):
                env["POETRY_DYNAMIC_VERSIONING_BYPASS"] = _VCS_BYPASS_VERSION

            if pdm_source_norm == "scm":
                env["PDM_BUILD_SCM_VERSION"] = _VCS_BYPASS_VERSION

            if "hatch-vcs" in requires or hatch_source_norm == "vcs":
                env["SETUPTOOLS_SCM_PRETEND_VERSION"] = _VCS_BYPASS_VERSION

            if (
                "setuptools-scm" in requires
                or "setuptools_scm" in tool_dict
                or "setuptools-scm" in tool_dict
            ):
                if project_name_clean:
                    norm = re.sub(
                        r"[^A-Za-z0-9]+", "_", project_name_clean
                    ).strip("_").upper()
                    if norm:
                        env[f"SETUPTOOLS_SCM_PRETEND_VERSION_FOR_{norm}"] = (
                            _VCS_BYPASS_VERSION
                        )
                elif is_root:
                    env["SETUPTOOLS_SCM_PRETEND_VERSION"] = _VCS_BYPASS_VERSION
        except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
            continue
    return env


def build_process_tree(
    process: SourceProcess,
    *,
    source_root: Path,
    build_root: Path,
    run: Callable[..., subprocess.CompletedProcess] = declared_user_run,
    copy: Callable[[Path, Path], None] | None = None,
    user_resolver: Callable[[str], "pwd.struct_passwd | None"] = default_user_resolver,
    require_declared_user: bool = False,
    chown: user_files.Chown = user_files.chown_no_follow,
    build_step_timeout_seconds: float | None = None,
    build_step_network_retries: int = _DEFAULT_BUILD_STEP_NETWORK_RETRIES,
    sleep: Callable[[float], None] = time.sleep,
    secret_values: dict[str, str] | None = None,
    retain_process_log: Callable[[Path], None] | None = None,
    ladder: Any = None,
    secret_purposes: Mapping[str, Any] | None = None,
) -> Path:
    """§2b: copy `source_root/<working_directory>` to `build_root/<name>/`, chowned to the
    process's `user` (F1), then argv-exec each `build_commands` step there under that same user —
    no shell, so `&&`/`$VAR`/globs/pipes do not work, which is why the model layer
    (`bundle_v2.SourceProcess._shape`) already rejects an empty step. The build phase runs once per
    job and process. A command may be retried in place only when its output proves a transient
    package-network failure; deterministic command failures still fail immediately. This keeps
    infrastructure flakiness out of model-authored environment repair without hiding source
    defects. Never partially succeeds silently past a failure.
    """
    effective_build_step_timeout = (
        _default_build_step_timeout_seconds()
        if build_step_timeout_seconds is None
        else build_step_timeout_seconds
    )
    build_dir = build_root / process.name
    _ensure_within(build_dir, build_root, process_name=process.name, stage="build")

    source_dir = source_root / process.working_directory
    resolved_source_root = source_root.resolve()
    resolved_source_dir = source_dir.resolve()
    if not resolved_source_dir.is_relative_to(resolved_source_root):
        # F2: a symlinked PATH COMPONENT (e.g. `/work/source/services` itself a symlink to `/`)
        # used to be silently followed by the old bare `.resolve()` — `working_directory` passes
        # the model layer's `_safe_relative` (no `..`, not absolute) without ever naming the
        # escape.
        raise ProcessRuntimeError(
            "build",
            "source_tree_unavailable",
            f"{process.working_directory} resolves outside /work/source",
            process=process.name,
            domain=FailureDomain.ENVIRONMENT,
        )
    if not resolved_source_dir.is_dir():
        # F5, p5-round1-review: named explicitly, before any copy attempt, rather than letting
        # `copytree`'s own `FileNotFoundError`/`NotADirectoryError` climb out untyped.
        raise ProcessRuntimeError(
            "build",
            "source_tree_unavailable",
            f"{process.working_directory} is absent or not a directory in the checkout",
            process=process.name,
            domain=FailureDomain.ENVIRONMENT,
        )
    _reject_escaping_symlinks(
        resolved_source_dir, resolved_source_root, process_name=process.name
    )

    if build_dir.exists():
        shutil.rmtree(build_dir)
    try:
        (copy or _copytree_preserving_symlinks)(resolved_source_dir, build_dir)
    except (OSError, shutil.Error) as exc:
        # F5: `PermissionError` on an unreadable subtree, `shutil.Error`'s aggregated failure on a
        # dangling symlink — every copy-phase failure is the same deterministic, non-retryable
        # fault as a missing directory, so it gets the same code.
        raise ProcessRuntimeError(
            "build",
            "source_tree_unavailable",
            f"copying {process.working_directory}: {exc}",
            process=process.name,
            domain=FailureDomain.ENVIRONMENT,
        ) from exc

    # The source checkout is delivered read-only (the gateway chmods /work/source `a-w` for
    # integrity) and copytree preserves that mode, but the build tree is a private, writable
    # workspace — a build step such as `python -m venv .venv` must create files here. Restore
    # owner-write on the whole copy before any build_commands run.
    for _path in (build_dir, *build_dir.rglob("*")):
        try:
            _path.chmod(_path.stat().st_mode | 0o200)
        except OSError:
            pass

    resolved_user = _resolve_process_user(
        process.user,
        resolver=user_resolver,
        require=require_declared_user,
        process_name=process.name,
        stage="build",
        domain=FailureDomain.AGENT,
    )
    from .world.errors import WorldUsageError
    from .world.files import prepare_root

    for name, relative in process.workspaces.items():
        try:
            prepare_root(build_dir / relative)
        except WorldUsageError as exc:
            raise ProcessRuntimeError(
                "build", "build_failed", f"workspace {name!r}: {relative}: {exc}",
                process=process.name, domain=FailureDomain.AGENT,
            ) from exc

    from .runtime_files import prepare_runtime_environment

    try:
        runtime_environment = prepare_runtime_environment(build_dir)
    except OSError as exc:
        if _is_disk_full_os_error(exc):
            raise ProcessRuntimeError(
                "build",
                "build_failed",
                f"could not prepare build caches: platform disk space limit (ENOSPC): {exc}",
                process=process.name,
                domain=FailureDomain.ENVIRONMENT,
            ) from exc
        raise ProcessRuntimeError(
            "build",
            "build_failed",
            "could not prepare build caches",
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
            reason=FailureReason(
                code=ReasonCode.BUILD_CACHE_UNAVAILABLE,
                owner=RepairOwner.INFRASTRUCTURE,
            ),
        ) from exc
    if resolved_user is not None:
        user_files.own_tree(
            build_dir, uid=resolved_user.pw_uid, gid=resolved_user.pw_gid, chown=chown
        )
    spawn_uid = resolved_user.pw_uid if resolved_user is not None else None
    spawn_gid = resolved_user.pw_gid if resolved_user is not None else None

    env = _base_process_env(
        build_dir, process.build_environment, node_version=process.node_version
    )
    env.update(runtime_environment)
    for vcs_key, vcs_value in _vcs_versioning_bypass_env(build_dir).items():
        env.setdefault(vcs_key, vcs_value)
    hosted_build = _is_hosted_sandbox_build(
        require_declared_user=require_declared_user
    )
    ambient_uv_downloads = (os.environ.get("UV_PYTHON_DOWNLOADS") or "").strip()
    if hosted_build and ambient_uv_downloads:
        env.setdefault("UV_PYTHON_DOWNLOADS", ambient_uv_downloads)
    elif hosted_build:
        # Hosted sandbox egress blocks CPython downloads; fail immediately on unshipped minors instead of retrying.
        env.setdefault("UV_PYTHON_DOWNLOADS", "never")
    if resolved_user is not None:
        env["HOME"] = _declared_home(resolved_user, process)
    for step in process.build_commands:
        result = None
        for network_attempt in range(max(0, build_step_network_retries) + 1):
            try:
                result = run(
                    step,
                    cwd=build_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=effective_build_step_timeout,
                    user=spawn_uid,
                    group=spawn_gid,
                )
            except subprocess.TimeoutExpired as exc:
                evidence = _build_step_evidence(
                    exc.stdout,
                    exc.stderr,
                    step=step,
                    process=process.name,
                    attempt=network_attempt,
                    directory=build_root.parent,
                    secret_values=secret_values,
                    retain_log=retain_process_log,
                    secret_purposes=secret_purposes,
                )
                # F15, p5-round1-review: an install step wedged on a private registry with no DNS
                # answer used to block the provisioner forever — the only backstop was the gateway's
                # whole-job TTL, which arrives as SIGTERM to the entrypoint while this call is still
                # inside an uninterruptible `subprocess.run`.
                raise ProcessRuntimeError(
                    "build",
                    "build_failed",
                    f"build step exceeded the {effective_build_step_timeout}s timeout limit: {evidence[-2000:]}",
                    process=process.name,
                    domain=FailureDomain.ENVIRONMENT,
                ) from exc
            except FileNotFoundError as exc:
                if not build_dir.is_dir():
                    # JC1 ruling (p5-round1-review): a vanished build tree plus a `python*`/`node*`
                    # step raises the exact same `FileNotFoundError` as a missing interpreter — this
                    # disambiguates a filesystem fault from an interpreter-availability one before the
                    # argv[0] heuristic below ever gets a say.
                    raise ProcessRuntimeError(
                        "build",
                        "source_tree_unavailable",
                        f"{build_dir} vanished before {step!r} could run",
                        process=process.name,
                        domain=FailureDomain.ENVIRONMENT,
                    ) from exc
                if _looks_like_missing_interpreter(step[0]):
                    from fi.alk.harness.hosted_snapshot_catalog import (
                        format_supported_runtimes_message,
                    )

                    raise ProcessRuntimeError(
                        "build",
                        "runtime_unsupported",
                        f"{step[0]!r} is not on the snapshot's PATH; the snapshot ships "
                        f"{format_supported_runtimes_message()} only",
                        process=process.name,
                        domain=FailureDomain.ENVIRONMENT,
                    ) from exc
                raise ProcessRuntimeError(
                    "build",
                    "build_failed",
                    f"{step!r}: {exc}",
                    process=process.name,
                    domain=FailureDomain.AGENT,
                ) from exc
            except OSError as exc:
                if _is_disk_full_os_error(exc):
                    raise ProcessRuntimeError(
                        "build",
                        "build_failed",
                        f"build step hit the platform disk space limit (ENOSPC): {exc}",
                        process=process.name,
                        domain=FailureDomain.ENVIRONMENT,
                    ) from exc
                raise
            if result.returncode == 0:
                break
            evidence = _build_step_evidence(
                result.stdout,
                result.stderr,
                step=step,
                process=process.name,
                attempt=network_attempt,
                directory=build_root.parent,
                secret_values=secret_values,
                retain_log=retain_process_log,
                secret_purposes=secret_purposes,
            )
            if (
                network_attempt < max(0, build_step_network_retries)
                and not (
                    hosted_build
                    and _is_missing_interpreter_build_output(
                        f"{result.stderr or ''}\n{result.stdout or ''}",
                        hosted=True,
                    )
                )
                and _is_transient_build_network_failure(result)
            ):
                delay = min(8.0, 2.0**network_attempt)
                logger.warning(
                    "transient package-network failure building %s; retrying %r in %.1fs "
                    "(%d/%d)",
                    process.name,
                    step,
                    delay,
                    network_attempt + 1,
                    build_step_network_retries,
                )
                sleep(delay)
                continue
            break
        assert result is not None
        unsupported = (
            _toolchain_probe_unsupported(step, result.stderr)
            if result.returncode != 0
            else ""
        )
        if unsupported:
            raise ProcessRuntimeError(
                "build",
                "runtime_unsupported",
                unsupported,
                process=process.name,
                domain=FailureDomain.ENVIRONMENT,
            )
        if result.returncode == 0:
            if ladder is not None and hasattr(ladder, "silent_empty_venv_evidence"):
                silent_evidence = ladder.silent_empty_venv_evidence(step, build_dir)
                if silent_evidence is not None:
                    tier_succeeded = False
                    remaining_budget = (
                        (lambda: ladder.remaining_seconds(process.name))
                        if hasattr(ladder, "remaining_seconds")
                        else None
                    )
                    for tier in ladder.next(process, step, silent_evidence, build_dir):
                        outcome = _run_ladder_tier(
                            tier,
                            process_name=process.name,
                            build_dir=build_dir,
                            build_root=build_root,
                            env=env,
                            run=run,
                            build_step_timeout_seconds=effective_build_step_timeout,
                            build_step_network_retries=build_step_network_retries,
                            sleep=sleep,
                            spawn_uid=spawn_uid,
                            spawn_gid=spawn_gid,
                            secret_values=secret_values,
                            retain_process_log=retain_process_log,
                            remaining_budget=remaining_budget,
                            secret_purposes=secret_purposes,
                        )
                        if outcome is True:
                            ladder.record(process.name, tier, step)
                            tier_succeeded = True
                            break
                        if outcome is None:
                            break
                    if not tier_succeeded:
                        raise ProcessRuntimeError(
                            "build",
                            "build_failed",
                            f"install ladder exhausted after empty uv sync on non-PEP-621 pyproject.toml: {step!r}",
                            process=process.name,
                            domain=FailureDomain.AGENT,
                        )
            continue
        if result.returncode != 0:
            raw_build_log = f"{result.stderr or ''}\n{result.stdout or ''}"
            if _is_disk_full_failure(raw_build_log):
                raise ProcessRuntimeError(
                    "build",
                    "build_failed",
                    f"build step hit the platform disk space limit (ENOSPC): {evidence[-2000:]}",
                    process=process.name,
                    domain=FailureDomain.ENVIRONMENT,
                )
            if _is_missing_interpreter_build_output(raw_build_log, hosted=hosted_build):
                build_reason = _classify_build_step_failure(
                    build_dir,
                    process.working_directory,
                    raw_build_log,
                    missing_interpreter=True,
                    source_root=resolved_source_root,
                    hosted=hosted_build,
                )
                raise ProcessRuntimeError(
                    "build",
                    "runtime_unsupported",
                    f"requested Python interpreter is unavailable in the snapshot "
                    f"(shipped python {_SHIPPED_PYTHON_VERSIONS}): {evidence[-2000:]}",
                    process=process.name,
                    domain=FailureDomain.ENVIRONMENT,
                    reason=build_reason,
                )
            if _is_egress_or_network_install_failure(step, raw_build_log):
                raise ProcessRuntimeError(
                    "build",
                    "build_failed",
                    f"package install blocked by sandbox network/egress policy: {evidence[-2000:]}",
                    process=process.name,
                    domain=FailureDomain.ENVIRONMENT,
                )
            if ladder is not None and not _is_transient_build_network_failure(result):
                tier_succeeded = False
                remaining_budget = (
                    (lambda: ladder.remaining_seconds(process.name))
                    if hasattr(ladder, "remaining_seconds")
                    else None
                )
                for tier in ladder.next(process, step, raw_build_log, build_dir):
                    outcome = _run_ladder_tier(
                        tier,
                        process_name=process.name,
                        build_dir=build_dir,
                        build_root=build_root,
                        env=env,
                        run=run,
                        build_step_timeout_seconds=effective_build_step_timeout,
                        build_step_network_retries=build_step_network_retries,
                        sleep=sleep,
                        spawn_uid=spawn_uid,
                        spawn_gid=spawn_gid,
                        secret_values=secret_values,
                        retain_process_log=retain_process_log,
                        remaining_budget=remaining_budget,
                        secret_purposes=secret_purposes,
                    )
                    if outcome is True:
                        ladder.record(process.name, tier, step)
                        tier_succeeded = True
                        break
                    if outcome is None:
                        break
                if tier_succeeded:
                    continue
            build_reason = _classify_build_step_failure(
                build_dir,
                process.working_directory,
                raw_build_log,
                source_root=resolved_source_root,
                hosted=hosted_build,
            )
            raise ProcessRuntimeError(
                "build",
                "build_failed",
                f"build step exited {result.returncode}: {evidence[-2000:]}",
                process=process.name,
                domain=FailureDomain.AGENT,
                reason=build_reason,
            )
    for name, relative in process.workspaces.items():
        _validate_build_workspace(build_dir, relative, name, process.name)
    if resolved_user is not None and isolation_mode() is IsolationMode.PER_USER:
        try:
            user_files.share_tree_with_group(build_dir, owner_uid=resolved_user.pw_uid)
        except OSError as exc:
            raise ProcessRuntimeError(
                "build",
                "build_failed",
                f"could not share build tree with base group: {exc}",
                process=process.name,
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc
    return build_dir


# --- process spawn -------------------------------------------------------------------------------


class SpawnedProcess(Protocol):
    """What both a real `subprocess.Popen` wrapper and a test fake must provide — enough for
    `depends_on`'s `log_marker` variant and for cleanup, nothing engine-specific.

    M7, p6-review-r1: `terminate()` alone only SENDS a signal — it does not wait for the process
    to actually exit, which several callers used to assume by running a `copytree`/`rmtree`/port-
    reuse on the very next line. `wait()`/`kill()` let `_terminate_and_wait` (below) make that
    wait real, with a hard escalation for a process that ignores the polite signal.
    """

    def is_running(self) -> bool: ...

    def captured_output(self) -> str: ...

    def terminate(self) -> None: ...

    def interrupt(self) -> None:
        """N12, p6-review-r2: SIGINT — postgres's own FAST shutdown (`pg_ctl -m fast`): rolls
        back in-flight transactions and disconnects clients immediately, unlike `terminate()`'s
        SIGTERM, which postgres treats as a SMART shutdown that waits for every client to
        disconnect on its own. `_terminate_and_wait` prefers this for a postgres handle so tearing
        one down while its own dependents still hold connections does not have to eat the full
        kill escalation every time.
        """
        ...

    def wait(self, timeout: float) -> bool:
        """Blocks up to `timeout` seconds for the process to exit. Returns whether it did."""
        ...

    def kill(self) -> None: ...


class ProcessRunner(Protocol):
    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: dict[str, str],
        log_path: Path,
        user: int | None = None,
        group: int | None = None,
        output_redactions: dict[str, str] | None = None,
    ) -> SpawnedProcess: ...


class CapabilityProber(Protocol):
    def __call__(
        self,
        *,
        protocol: CapabilityProtocol,
        host: str,
        port: int,
        path: str | None,
        user: str | None = None,
        password: str | None = None,
        dbname: str | None = None,
    ) -> bool: ...


@dataclass
class PopenProcess:
    """A subprocess with optional filtering before stdout reaches its diagnostic log."""

    popen: subprocess.Popen
    log_path: Path
    log_thread: threading.Thread | None = field(default=None, repr=False)
    # Under per-user isolation, the cgroup holding this process and all it started: a process
    # that left the group through setsid() is still in it.
    leaf: containment.Leaf | None = field(default=None, repr=False)

    def is_running(self) -> bool:
        return self.popen.poll() is None

    def exit_code(self) -> int | None:
        return self.popen.poll()

    def captured_output(self) -> str:
        if self.log_thread and self.popen.poll() is not None:
            self.log_thread.join(timeout=1)
        try:
            return user_files.read_text(self.log_path)
        except OSError:
            return ""

    def terminate(self) -> None:
        self._signal_process_group(signal.SIGTERM, self.popen.terminate)

    def interrupt(self) -> None:
        self._signal_process_group(
            signal.SIGINT, lambda: self.popen.send_signal(signal.SIGINT)
        )

    def wait(self, timeout: float) -> bool:
        try:
            started = time.monotonic()
            self.popen.wait(timeout=timeout)
            # The process is gone; nothing it started may outlive it, however it left.
            if self.leaf is not None:
                self.leaf.close()
                self.leaf = None
            if self.log_thread:
                self.log_thread.join(
                    timeout=max(0, timeout - (time.monotonic() - started))
                )
                return not self.log_thread.is_alive()
            return True
        except subprocess.TimeoutExpired:
            return False

    def kill(self) -> None:
        self._signal_process_group(signal.SIGKILL, self.popen.kill)
        if self.leaf is not None:
            self.leaf.kill()

    def _signal_process_group(self, signum: int, fallback: Callable[[], None]) -> None:
        """Stop the complete runtime process, including launcher descendants.

        Source commands commonly use launchers such as ``uv run``, ``npm``, or shell
        scripts. Signalling only the launcher leaves its actual server orphaned and a
        subsequent world reset cannot bind the same port. ``default_process_runner``
        gives every process its own session, so its pid is also the process-group id.
        Keep the direct-Popen fallback for synthetic handles and platforms without
        ``killpg``.
        """
        try:
            os.killpg(self.popen.pid, signum)
        except (AttributeError, OSError):
            fallback()


_TERMINATE_WAIT_SECONDS = 5.0
# Q12, p6-review-r2/-r3: rabbitmq's own broker shutdown routinely exceeds the 5s default — used
# only for the pre-`datadir_copy`-snapshot terminate, where a SIGKILL mid-mnesia-write would seal
# a corrupt baseline every world then restores from. R5, p6-review-r4: not a 30s ceiling — a
# wedged broker costs this value TWICE (`_terminate_and_wait` re-applies it to the post-kill()
# reap wait too), so the worst case at that call site is 60s.
_RABBITMQ_TERMINATE_WAIT_SECONDS = 30.0


def _terminate_and_wait(
    handle: SpawnedProcess,
    *,
    timeout: float = _TERMINATE_WAIT_SECONDS,
    prefer_interrupt: bool = False,
) -> None:
    """M7, p6-review-r1: `terminate()` alone only sends SIGTERM — postgres treats it as a SMART
    shutdown that may not have even started, let alone finished, so the very next line at several
    call sites (a `copytree` baseline snapshot, an `rmtree` before a port is reused) used to run
    against a data directory a still-live server could still be writing to, or tried to rebind a
    port the dying process had not yet released. Escalates to `kill()` only once `timeout` has
    passed with no exit — a real SIGKILL, not a repeated SIGTERM, since a process that ignored the
    first one is not going to notice a second. Never raises: a handle that is already gone, or
    whose OS-level terminate/kill/wait itself errors, must not block whatever cleanup is calling
    this (`close()`'s own idempotency, m10, is what actually made this matter).

    N12, p6-review-r2: `prefer_interrupt` swaps the FIRST signal from SIGTERM to SIGINT (postgres's
    fast shutdown) — the caller decides this per-engine, since this function has no engine
    knowledge of its own.
    """
    try:
        if prefer_interrupt:
            handle.interrupt()
        else:
            handle.terminate()
    except OSError:
        pass
    if handle.wait(timeout):
        return
    try:
        handle.kill()
    except OSError:
        pass
    # N13, p6-review-r2: the return here used to be discarded — a child still not reaped after
    # SIGKILL (a wedged kernel wait, not something any further signal can fix) left no trace
    # anywhere. Nothing past SIGKILL to escalate TO, but silently swallowing that fact is strictly
    # worse than a log line a caller could act on (flag the sandbox instead of assuming cleanup
    # succeeded).
    if not handle.wait(timeout):
        logger.warning("_terminate_and_wait: process did not exit even after kill()")


def _prefers_interrupt(manifest: EnvironmentBundleV2, process_name: str) -> bool:
    """N12, p6-review-r2: postgres is the one engine whose fast-shutdown signal genuinely differs
    from a plain SIGTERM (see `SpawnedProcess.interrupt`) — every other process (`source` or
    redis/rabbitmq) just gets the ordinary `terminate()` path."""
    processes_by_name = {process.name: process for process in manifest.processes}
    process = processes_by_name.get(process_name)
    return (
        isinstance(process, ManagedProcess) and process.engine is ManagedEngine.POSTGRES
    )


def _copy_redacted_output(source, destination, values: dict[str, str]) -> None:
    patterns = tuple(value.encode() for value in values.values() if value)
    pending = b""
    try:
        with source, destination:
            while chunk := source.read1(8192):
                pending += chunk
                for pattern in patterns:
                    pending = pending.replace(pattern, b"<redacted>")
                # Retain only a possible token prefix, including across separate writes.
                held = max(
                    (
                        size
                        for pattern in patterns
                        for size in range(1, len(pattern))
                        if pending.endswith(pattern[:size])
                    ),
                    default=0,
                )
                emitted = pending[:-held] if held else pending
                destination.write(emitted)
                destination.flush()
                pending = pending[-held:] if held else b""
            if pending:
                destination.write(b"<redacted>")
    except OSError:
        logger.warning("process log filtering failed")


_PORT_RELEASE_WAIT_SECONDS = 10.0


def _port_listening(port: int) -> bool:
    """True when something accepts connections on `port` on loopback or on every address, the
    addresses a world process binds. A listener on one other address (a bridge on a link-local
    address) does not stop a loopback bind and is left alone. A server that sets SO_REUSEADDR
    (Python's http.server, uvicorn, node) binds past a TIME_WAIT socket, so the probe sets it too:
    only a live listener counts as taken."""
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return False
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
    except OSError:
        return True
    finally:
        probe.close()
    return False


# /proc/net/tcp{,6} local addresses that stop a loopback bind: every address, or loopback itself.
_BLOCKING_ADDRESSES = frozenset(
    {
        "00000000",  # 0.0.0.0
        "0100007F",  # 127.0.0.1
        "00000000000000000000000000000000",  # ::
        "00000000000000000000000001000000",  # ::1
        "0000000000000000FFFF00000100007F",  # ::ffff:127.0.0.1
    }
)


def _port_holders(port: int) -> list[int]:
    """Pids listening on `port` on loopback or every address: from /proc on Linux, from `lsof`
    elsewhere; empty when neither can tell (the caller then names the port without a holder)."""
    inodes: set[str] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = Path(table).read_text(encoding="utf-8").splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) > 9 and fields[3] == "0A":
                address, _, hex_port = fields[1].rpartition(":")
                try:
                    if (
                        int(hex_port, 16) == port
                        and address.upper() in _BLOCKING_ADDRESSES
                    ):
                        inodes.add(fields[9])
                except ValueError:
                    continue
    if inodes:
        holders = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                for fd in (proc / "fd").iterdir():
                    link = os.readlink(fd)
                    if link.startswith("socket:[") and link[8:-1] in inodes:
                        holders.append(int(proc.name))
                        break
            except OSError:
                continue
        return sorted(holders)
    if Path("/proc/net/tcp").exists():
        return []
    try:
        out = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({int(line) for line in out.split() if line.isdigit()})


def _process_cwd(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        pass
    try:
        out = subprocess.run(
            ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return next((line[1:] for line in out.splitlines() if line.startswith("n")), "")


def _process_command(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return " ".join(raw.replace(b"\0", b" ").decode(errors="replace").split())[:200]
    except OSError:
        pass
    try:
        return " ".join(
            subprocess.run(
                ["ps", "-o", "command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout.split()
        )[:200]
    except (OSError, subprocess.SubprocessError):
        return ""


def _left_by_a_world(pid: int) -> bool:
    """A world process that outlived its own teardown: it runs from a harness world directory
    (`.../worlds/w<N>/...`, often already deleted). At the moment a world process is about to be
    started on its planned port, no live world process can legitimately hold that port (each
    process of each world has its own), so such a holder is a leftover and may be stopped.
    Anything else holding the port is reported, never killed."""
    cwd = _process_cwd(pid).removesuffix(" (deleted)")
    return bool(re.search(r"/worlds/w\d+(/|$)", cwd))


# Which contained execution (cgroup leaf) each world port was last started in, one file per port, shared by
# every harness process in this sandbox. Under per-user isolation a world process runs as its declared user,
# whose `/proc/<pid>/fd` and cwd the harness cannot read, so a leftover is invisible to `_port_holders`; the
# leaf it was started in is the harness's own and says it is ours.
#
# The registry decides what gets killed, so nothing a world runs may write it: it lives in the harness's own
# 0700 runtime directory (made by the sandbox bootstrap, owned by the harness user), never in a shared place
# such as /tmp. Without that directory (a local run outside the hosted image) nothing is recorded, and a held
# port is only ever freed from a holder this sandbox can see.
_PORT_LEAF_REGISTRY_PARENT = Path("/run/futureagi")
_PORT_LEAF_REGISTRY_NAME = "world-port-leaves"

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


@dataclass
class _StartedHere:
    """A world process this harness process started on a port, kept in memory: whether it still runs is
    asked of its handle, never of the shared registry."""

    leaf: str | None
    handle: Any


# Port -> the last world process this harness process started on it. A record in the shared registry owned by
# this process is a leftover only once that process has stopped; one still running belongs to a world of this
# pass (any provider in this process) and is never killed.
_STARTED_HERE: dict[int, _StartedHere] = {}
_STARTED_HERE_LOCK = threading.Lock()


def _owned_private_dir(path: Path) -> bool:
    """`path` is a real directory (not a symlink) owned by this user and closed to everyone else."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_mode & 0o077 == 0
    )


def _port_leaf_registry() -> Path | None:
    """The registry directory, made 0700 inside the harness's private runtime directory; None when that directory
    is missing or not private to this user."""
    parent = _PORT_LEAF_REGISTRY_PARENT
    if not _owned_private_dir(parent):
        return None
    registry = parent / _PORT_LEAF_REGISTRY_NAME
    try:
        registry.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        logger.warning("port registry: could not make %s: %s", registry, exc)
        return None
    if not _owned_private_dir(registry):
        logger.warning(
            "port registry: %s is not a private directory of the harness user; not used",
            registry,
        )
        return None
    return registry


def _registry_entry(port: int) -> dict[str, Any] | None:
    registry = _port_leaf_registry()
    if registry is None:
        return None
    path = registry / str(port)
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning(
            "port registry: could not read the entry for port %s: %s", port, exc
        )
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            entry = json.loads(handle.read())
    except (OSError, ValueError) as exc:
        logger.warning(
            "port registry: the entry for port %s is unreadable: %s", port, exc
        )
        return None
    if (
        not isinstance(entry, dict)
        or not (entry.get("leaf") is None or isinstance(entry.get("leaf"), str))
        or not isinstance(entry.get("owner"), int)
    ):
        logger.warning(
            "port registry: the entry for port %s has an unexpected shape; ignored",
            port,
        )
        return None
    return entry


def _write_registry_entry(port: int, entry: dict[str, Any]) -> None:
    """Replace the entry for `port` atomically. The new content goes to a fresh file opened O_EXCL|O_NOFOLLOW and
    is renamed over the old name, so a link planted at either name is replaced, never followed."""
    registry = _port_leaf_registry()
    if registry is None:
        return
    staging = registry / f".{port}.{os.getpid()}.{threading.get_ident()}"
    try:
        staging.unlink(missing_ok=True)
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
        try:
            os.write(fd, json.dumps(entry).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(staging, registry / str(port))
    except OSError as exc:
        logger.warning(
            "port registry: could not write the entry for port %s: %s", port, exc
        )


def record_port_leaf(port: int, leaf_path: Path | None, handle: Any = None) -> None:
    """Remember which harness process started a world process on `port`, the leaf it runs in (None without
    containment) and, in memory, its handle. Never fails a start."""
    leaf = str(leaf_path) if leaf_path is not None else None
    with _STARTED_HERE_LOCK:
        _STARTED_HERE[port] = _StartedHere(leaf=leaf, handle=handle)
    owner = os.getpid()
    _write_registry_entry(
        port,
        {
            "leaf": leaf,
            "owner": owner,
            "owner_start": _process_start(owner),
            "released": False,
        },
    )


def release_port_leaf(port: int, leaf_path: Path | None, handle: Any = None) -> None:
    """Mark the world process on `port` (started in `leaf_path`, or as `handle`) as torn down: whatever still
    holds the port afterwards outlived its teardown. An entry since rewritten by another start is left alone.

    A stopped process's handle has dropped its leaf (`wait` closes it), so a start is matched by its handle when
    one is given, and the leaf it was recorded with is used."""
    leaf = str(leaf_path) if leaf_path is not None else None
    with _STARTED_HERE_LOCK:
        started = _STARTED_HERE.get(port)
        # A handle names its start exactly; the leaf is compared only when there is no handle. Without
        # containment every leaf is None, so a stale handle compared by leaf would release a newer start.
        matched = started is not None and (
            started.handle is handle if handle is not None else started.leaf == leaf
        )
        if started is not None and matched:
            leaf = started.leaf
            del _STARTED_HERE[port]
    if handle is not None and not matched:
        return
    entry = _registry_entry(port)
    if entry is None or entry.get("leaf") != leaf or entry.get("owner") != os.getpid():
        return
    _write_registry_entry(port, {**entry, "released": True})


def _process_start(pid: int) -> str | None:
    """When `pid` started, in clock ticks since boot (field 22 of /proc/<pid>/stat), or None when it cannot be
    read. A pid and its start time name one process: a later process given the same pid starts later."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    fields = stat.rpartition(")")[2].split()
    return fields[19] if len(fields) > 19 else None


def _owner_pid_reused(entry: dict[str, Any]) -> bool:
    """Whether the record's pid now names a different process than the one that wrote it: both start times are
    known and differ. When either cannot be read, nothing is concluded and the record is judged as before."""
    recorded = entry.get("owner_start")
    if not isinstance(recorded, str):
        return False
    current = _process_start(entry["owner"])
    return current is not None and current != recorded


def _process_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _handle_running(handle: Any, *, unknown: bool = False) -> bool:
    """Whether `handle`'s process still runs; `unknown` when the handle cannot answer."""
    is_running = getattr(handle, "is_running", None)
    if not callable(is_running):
        return unknown
    try:
        return bool(is_running())
    except Exception:  # noqa: BLE001 - a handle that cannot answer is taken as `unknown`
        return unknown


def _harness_leaf(recorded: str, owner: int) -> containment.Leaf | None:
    """The recorded path as a leaf, only if it is exactly one the harness made for `owner`:
    ``<harness cgroup>/alk-<owner>/<n>``, with no symlink anywhere on the way. Anything else is never killed."""
    harness_cgroup = containment.harness_cgroup()
    if harness_cgroup is None:
        return None
    leaf = Path(recorded)
    if (
        not leaf.is_absolute()
        or not leaf.name.isdigit()
        or leaf.parent.name != f"alk-{owner}"
        or leaf.parent.parent != harness_cgroup
        or os.path.realpath(leaf) != str(leaf)
    ):
        logger.warning(
            "port registry: recorded leaf %s is not one this harness made for pid %s; not used",
            leaf,
            owner,
        )
        return None
    return containment.Leaf(leaf)


def _recorded_holder(port: int) -> tuple[str, containment.Leaf | None]:
    """What the registry says about `port`'s holder.

    ``("leftover", leaf)``: a world process the harness started outlived its world: its pass let the world go
    (released), or has exited, or is this very process and the world process it started there has stopped (a
    re-spawn of the same world after a reset replaces it).
    A record whose pid now names a different process (both start times known, and they differ) is a leftover whose
    leaf is never used: that path may hold the leaves of the process that reuses the pid.
    ``("live", None)``: a running world, of another still running pass or of this one: it is never stopped.
    ``("unknown", None)``: no usable record.
    The leaf is None when the record names none, or names a path that is not a populated leaf the harness made.

    A world this process started and has not stopped is ``live`` before the registry is read: with no private
    runtime directory (a local run) nothing is recorded, and that world must still never be stopped. A handle
    that cannot say whether its process runs counts as running.
    """
    with _STARTED_HERE_LOCK:
        started_here = _STARTED_HERE.get(port)
    if started_here is not None and _handle_running(started_here.handle, unknown=True):
        return "live", None
    entry = _registry_entry(port)
    if entry is None:
        return "unknown", None
    owner = entry["owner"]
    if _process_alive(owner) and _owner_pid_reused(entry):
        # The pass that wrote the record has exited and its pid now belongs to another process, whose own leaves
        # would sit at the same `alk-<pid>` path. Its world is a leftover, but the path is no longer its own.
        return "leftover", None
    if owner == os.getpid():
        with _STARTED_HERE_LOCK:
            started = _STARTED_HERE.get(port)
        leftover = (
            entry.get("released") is True
            or started is None
            or not _handle_running(started.handle)
        )
    else:
        leftover = entry.get("released") is True or not _process_alive(owner)
    if not leftover:
        return "live", None
    recorded = entry.get("leaf")
    if recorded is None:
        return "leftover", None
    leaf = _harness_leaf(recorded, owner)
    if leaf is None or not leaf.populated():
        return "leftover", None
    return "leftover", leaf


def _kill_leaf(leaf: containment.Leaf) -> bool:
    try:
        leaf.kill()
    except OSError as exc:
        logger.warning("port registry: could not stop leaf %s: %s", leaf.path, exc)
        return False
    return True


def claim_world_port(
    port: int,
    *,
    process_name: str,
    world_index: int | None,
    wait_seconds: float = _PORT_RELEASE_WAIT_SECONDS,
) -> None:
    """Make sure `port` is free before a world process is started on it.

    Ports are fixed by the plan (`PortPlan.port_for`), so a world process that outlived its
    teardown (an earlier validation attempt, a live-proof pass, a server that escaped its process
    group) keeps the next start from binding: it exits at once with "Address already in use" and
    the world never answers. A holder left by a world the port's record says was let go is stopped (its
    whole process group) and the port waited for; any other holder, including one with no record, is named in
    a clear error instead of an opaque bind failure.
    """
    if not _port_listening(port):
        # One line per start, so a run's log shows every world process got its port.
        logger.info(
            "port claim: %s in world %s on port %s: free",
            process_name,
            world_index,
            port,
        )
        return

    def _freed() -> bool:
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if not _port_listening(port):
                return True
            time.sleep(0.1)
        return not _port_listening(port)

    verdict, leaf = _recorded_holder(port)
    holders = _port_holders(port)
    foreign = [pid for pid in holders if not _left_by_a_world(pid)]
    described = ""
    if verdict == "live":
        # A running world in this sandbox (of another pass, or one this pass has not stopped) holds it: never
        # stopped, whatever it looks like.
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            f"{process_name} in world {world_index} needs port {port}, but a running world in this sandbox "
            "holds it",
            process=process_name,
            domain=FailureDomain.INFRASTRUCTURE,
        )
    if holders and not foreign and verdict == "leftover":
        # The record says the world on this port was let go, and every holder this sandbox can see runs from a
        # world directory: a leftover. Its group is stopped. With no record ("unknown": a local run, or another
        # harness process of the same user) a world-directory holder may be a running world; it is named below.
        for pid in holders:
            logger.warning(
                "port %s for %s in world %s is held by pid %s left by a world (%s); stopping it",
                port,
                process_name,
                world_index,
                pid,
                _process_command(pid),
            )
            try:
                group = os.getpgid(pid)
                if group == os.getpgrp():
                    # Never the harness's own process group.
                    os.kill(pid, signal.SIGKILL)
                else:
                    os.killpg(group, signal.SIGKILL)
            except OSError:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        if leaf is not None:
            _kill_leaf(leaf)
        if _freed():
            return
    elif not foreign and leaf is not None and _kill_leaf(leaf):
        # No holder is visible (it runs as its declared user, whose /proc this harness cannot read), and
        # the leaf an earlier start of this port used still holds processes the harness started and let go.
        logger.warning(
            "port %s for %s in world %s is held by a leftover in the leaf an earlier start used (%s); stopped it",
            port,
            process_name,
            world_index,
            leaf.path,
        )
        if _freed():
            return
        described = (
            f"a leftover that stayed on it after its leaf ({leaf.path}) was stopped"
        )
    described = described or ", ".join(
        f"pid {pid} ({_process_command(pid) or 'unknown command'})" for pid in holders
    )
    # `spawn_failed` is §2f's closed code for a process that could not be started; the message
    # carries which port and which holder.
    raise ProcessRuntimeError(
        "spawn",
        "spawn_failed",
        f"{process_name} in world {world_index} needs port {port}, but it is held by "
        f"{described or 'a process this sandbox cannot identify (not started by this harness)'}",
        process=process_name,
        domain=FailureDomain.INFRASTRUCTURE,
    )


def _release_world_ports(handles: dict[str, "SpawnedWorldProcess"]) -> None:
    """After a world's processes are stopped, wait for their ports to be free, stopping what a
    world left listening on them (a server that escaped its process group). Teardown never fails
    on this: a port still held by something else is logged, and the next start names it."""
    for name, spawned in handles.items():
        port = getattr(spawned, "port", None)
        world_index = getattr(spawned, "world_index", None)
        if not isinstance(port, int) or world_index is None:
            continue
        # This pass let the world go: whatever still holds its port from here on is a leftover.
        leaf = getattr(getattr(spawned, "handle", None), "leaf", None)
        release_port_leaf(
            port,
            leaf.path if leaf is not None else None,
            getattr(spawned, "handle", None),
        )
        try:
            claim_world_port(port, process_name=name, world_index=world_index)
        except ProcessRuntimeError as exc:
            logger.warning("teardown: %s", exc)


def default_process_runner(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    user: int | None = None,
    group: int | None = None,
    chown: user_files.Chown = user_files.chown_no_follow,
    output_redactions: dict[str, str] | None = None,
) -> PopenProcess:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = user_files.open_log(log_path)
    if user is not None:
        # F1, p5-round1-review: the log file is created by the harness (svc-control) before the
        # child's privilege drop — the child can still WRITE through the inherited fd regardless
        # of on-disk mode (permission checks happen at open(), not at write()), but leaving it
        # svc-control-owned means nothing running as the child's own user could ever open it
        # fresh afterward. Chowned to match, not just handed over unchecked. `chown` is injectable
        # like every other chown call in this module (`os.chown` to a foreign uid needs root/
        # CAP_CHOWN — the same privilege `user=`/`group=` below already requires, so a real
        # hosted deployment has both or neither; a dev-box test fakes it structurally).
        chown(log_path, user, group if group is not None else -1)
    try:
        popen, leaf = containment.popen(
            list(argv),
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE if output_redactions else log_file,
            stderr=subprocess.STDOUT,
            # Each declared runtime process owns a process group. This is necessary for
            # deterministic reset/cleanup when the command is a launcher which forks the
            # real long-lived server (for example ``uv run`` or ``npm start``).
            start_new_session=True,
            **_as_declared_user({"user": user, "group": group}),
        )
    except BaseException:
        log_file.close()
        raise
    log_thread = None
    if output_redactions:
        log_thread = threading.Thread(
            target=_copy_redacted_output,
            args=(popen.stdout, log_file, output_redactions),
            daemon=True,
        )
        log_thread.start()
    else:
        log_file.close()
    return PopenProcess(
        popen=popen, log_path=log_path, log_thread=log_thread, leaf=leaf
    )


@dataclass
class SpawnedWorldProcess:
    process_name: str
    handle: SpawnedProcess
    port: int
    world_index: int | None  # None for a job-shared managed engine
    # B2, p6-review-r1: the resolved spawn identity, carried on the handle so a caller that needs
    # to run something ELSE (a seed file) as this same process's user does not have to re-resolve
    # it a second time. `None` in the local-lane fallback, same as `spawn_uid`/`spawn_gid` above.
    uid: int | None = None
    gid: int | None = None
    # The voice dispatch identity (LIVEKIT_AGENT_NAME) exists only in the process's rendered
    # per-world environment, which is discarded after spawn — carried here so the provider can
    # surface it on the world's runtime metadata without re-rendering templates.
    dispatch_agent_name: str | None = None
    local_auth_values: dict[str, str] = field(default_factory=dict, repr=False)
    # How a source process was started (its environment, secrets included, and directory), for code that must run as it
    # does: the agent's sealed handlers (`ProcessRuntimeProvider.agent_process`). Empty for a managed engine.
    environment: dict[str, str] = field(default_factory=dict, repr=False)
    cwd: Path | None = None
    stubbed_stdio_mcp: bool = False


@dataclass(frozen=True)
class AgentProcess:
    """How a world's agent process was started: the environment it got (its venv first on `PATH`, its injected secrets)
    and the directory it runs in."""

    environment: Mapping[str, str] = field(repr=False)
    cwd: Path


def _agent_name_source_default(source_root: Path) -> str:
    """Recover the agent's source-declared LIVEKIT_AGENT_NAME default when the bundle process
    env does not render one (agent reads os.environ.get("LIVEKIT_AGENT_NAME", "<default>")).
    Mirrors provision._AGENT_NAME_SETTING so a freshly authored bundle carries the dispatch
    identity the same way a cached bundle does."""
    return infer_livekit_agent_name_from_source(source_root)


def _dispatch_metadata(
    handles: "dict[str, SpawnedWorldProcess]",
) -> dict[str, "JsonValue"]:
    """A world with exactly one voice agent gets its dispatch identity on the runtime metadata;
    anything else leaves the key absent so the call runner's own typed pre-dial failure fires
    instead of a call being dialed at an arbitrarily chosen agent. Ambiguity is loud here
    because the pre-dial message cannot say WHY the key is missing."""
    names = sorted(
        {
            name
            for handle in handles.values()
            if (name := (handle.dispatch_agent_name or "").strip())
        }
    )
    if len(names) == 1:
        return {"livekit_agent_name": names[0]}
    if len(names) > 1:
        logger.warning(
            "world declares %d distinct LIVEKIT_AGENT_NAME values (%s); "
            "leaving dispatch identity unset",
            len(names),
            ", ".join(names),
        )
    return {}


# --- managed-engine launch commands ---------------------------------------------------------
#
# §2b fixes the catalog (engine/version/role/db-name/strategies) and the port formula; it does
# not fix an exact launch invocation for any of the three engines — that is provisioner-internal,
# same status as the certified Compose provider's lifecycle mechanics. The commands below are a
# defensible V1 default, kept swappable through `ProcessRunner`/`sync_run` injection; they are
# never executed in this module's own test lane (§0: assumed on PATH, never required in tests).


def _resolve_postgres_binary(name: str) -> str:
    """Resolve ``initdb``/``postgres`` even on Ubuntu/Debian/Homebrew hosts where PostgreSQL
    installs server binaries outside ``PATH`` (e.g. ``/usr/lib/postgresql/16/bin``)."""
    if shutil.which(name):
        return name
    search_roots = (
        Path("/usr/lib/postgresql"),
        Path("/opt/homebrew/opt"),
        Path("/usr/local/opt"),
    )
    candidates: list[Path] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        for entry in root.iterdir():
            if root.name != "postgresql" and not entry.name.startswith("postgresql"):
                continue
            binary = entry / "bin" / name
            if binary.is_file() and os.access(binary, os.X_OK):
                candidates.append(binary)
    if candidates:
        candidates.sort(key=lambda p: p.as_posix())
        return str(candidates[-1])
    return name


def _python_module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def preflight_host_engine_binaries(bundle: EnvironmentBundleV2) -> None:
    """Reject missing local managed engines before building or starting any process."""
    requirements = {
        ManagedEngine.POSTGRES: (("postgres", "initdb"), "postgresql"),
        ManagedEngine.REDIS: (("redis-server",), "redis"),
        ManagedEngine.RABBITMQ: (("rabbitmq-server",), "rabbitmq"),
    }
    python_drivers = {
        ManagedEngine.POSTGRES: ("psycopg", "harness-stores"),
    }
    for process in bundle.processes:
        if not isinstance(process, ManagedProcess):
            continue
        binaries, package = requirements[process.engine]
        for binary in binaries:
            resolved = (
                _resolve_postgres_binary(binary)
                if process.engine is ManagedEngine.POSTGRES
                else binary
            )
            if shutil.which(resolved) is not None:
                continue
            message = (
                f"{binary} not on PATH; install it (e.g. brew install {package}) "
                "and add its bin directory to PATH"
            )
            diagnostic = HarnessDiagnostic.create(
                stage=HarnessStage.BUILDING_ENVIRONMENT,
                component="managed_engine",
                code="host_engine_binary_missing",
                message=message,
                location=DiagnosticLocation(process=process.name),
            )
            raise ProcessRuntimeError(
                "environment", "host_engine_binary_missing", message,
                process=process.name, domain=FailureDomain.INFRASTRUCTURE,
                diagnostics=(diagnostic,),
            )
        driver_requirement = python_drivers.get(process.engine)
        if driver_requirement is None:
            continue
        driver_module, extra = driver_requirement
        if _python_module_available(driver_module):
            continue
        message = (
            f"{driver_module} is not installed; install it with "
            f"pip install 'agent-learning-kit[{extra}]'"
        )
        diagnostic = HarnessDiagnostic.create(
            stage=HarnessStage.BUILDING_ENVIRONMENT,
            component="managed_engine",
            code="host_python_driver_missing",
            message=message,
            location=DiagnosticLocation(process=process.name),
        )
        raise ProcessRuntimeError(
            "environment", "host_python_driver_missing", message,
            process=process.name, domain=FailureDomain.INFRASTRUCTURE,
            diagnostics=(diagnostic,),
        )


def postgres_bootstrap_argv(
    *, data_dir: Path, credentials: EngineCredentials, pwfile: Path
) -> list[str]:
    return [
        _resolve_postgres_binary("initdb"),
        "-D",
        str(data_dir),
        "-U",
        credentials.username,
        "--pwfile",
        str(pwfile),
        "-A",
        "scram-sha-256",
        # The sandbox intentionally carries a minimal ambient environment. Without an explicit
        # locale/encoding, initdb can select SQL_ASCII; psycopg then returns catalogue names and
        # ordinary text as bytes. Besides making runs host-dependent, that bypasses the store's
        # schema-driven value adaptation because b"boolean" is not "boolean". Fix the cluster
        # representation at its source so every fresh world has the same text semantics.
        "--encoding=UTF8",
        # POSIX ``C`` is guaranteed to exist on both minimal Linux images and macOS. Encoding is
        # pinned independently above, so using C here still creates an UTF-8 cluster without
        # relying on the host-specific spelling (``C.UTF-8`` on Debian, often absent on macOS).
        "--locale=C",
    ]


def postgres_daemon_argv(
    *, data_dir: Path, port: int, socket_dir: Path | None = None
) -> list[str]:
    # n1, p6-review-r1: every connection this module makes is TCP `-h localhost` (seed, sentinel,
    # canary, probes) — nothing ever dials the unix socket, so `-k ""` closes that listening
    # surface entirely instead of leaving it open at `data_dir` unused. When a caller explicitly
    # requests a unix socket directory (e.g. live schema capture across a network namespace),
    # listen on that directory with world-connectable socket permissions.
    argv = [
        _resolve_postgres_binary("postgres"),
        "-D",
        str(data_dir),
        "-p",
        str(port),
        "-k",
        str(socket_dir) if socket_dir is not None else "",
        "-h",
        "localhost",
    ]
    if socket_dir is not None:
        argv.extend(["-c", "unix_socket_permissions=0777"])
    return argv


def redis_daemon_argv(*, data_dir: Path, port: int) -> list[str]:
    return [
        "redis-server",
        "--port",
        str(port),
        "--dir",
        str(data_dir),
        "--daemonize",
        "no",
        "--save",
        "",
    ]


def rabbitmq_daemon_argv() -> list[str]:
    return ["rabbitmq-server"]


def rabbitmq_enabled_plugins_text() -> str:
    """M8, p6-review-r1: the Erlang term-list format `rabbitmq-server` reads at boot to decide
    which plugins are on. `rabbitmq_daemon_env` sets node/auth/data-dir env vars only — nothing
    turns the management app (the HTTP API `rabbitmqadmin` seeding and the sentinel/canary queue-
    depth reads both depend on) on; without this file it is off and every one of those calls
    connection-refuses."""
    return "[rabbitmq_management].\n"


def rabbitmq_conf_text(*, management_port: int, credentials: EngineCredentials) -> str:
    """N5, p6-review-r2 (MAJOR): a BARE `rabbitmq-server` (§0: no Docker in the sandbox) reads
    `default_user`/`default_pass` from THIS file — `RABBITMQ_DEFAULT_USER`/`RABBITMQ_DEFAULT_PASS`
    (`rabbitmq_daemon_env`, below) are a convention the official Docker image's ENTRYPOINT
    translates onto these same keys; nothing performs that translation for a directly-`exec`'d
    `rabbitmq-server`, so without this the node initializes with the built-in `guest` account
    instead of the catalog's declared `harness` role (§2b) — every rabbitmq call this module makes
    (seed, sentinel, canary) authenticates as `harness` and would 401 against a node that never
    heard of it. Q4, p6-review-r3: no `loopback_users` line here — `loopback_users = none` does
    the OPPOSITE of what a prior version of this docstring claimed (it widens `guest`'s reach to
    the whole network, RabbitMQ's own default `[guest]` restricts it to loopback already); with
    `default_user = harness` a fresh node never creates a `guest` account at all, so the setting
    buys nothing either way and is left out rather than left wrong.

    Also pins the management HTTP listener to this module's own `+10000`-offset port
    (`_rabbitmq_management_port`) — the plugin's own built-in default is 15672, which sits inside
    §2b's per-world process port band `[15000,15799]` and would alias an allocated process port;
    binding `127.0.0.1` matches every other engine, which is localhost-only in V1.
    """
    return (
        f"default_user = {credentials.username}\n"
        f"default_pass = {credentials.password}\n"
        f"management.tcp.port = {management_port}\n"
        "management.tcp.ip = 127.0.0.1\n"
    )


def rabbitmq_daemon_env(
    *, data_dir: Path, port: int, credentials: EngineCredentials
) -> dict[str, str]:
    """`RABBITMQ_DEFAULT_USER`/`RABBITMQ_DEFAULT_PASS` are kept here as harmless redundancy (they
    are exactly what the Docker image's entrypoint would consume, if the snapshot ever turned out
    to wrap one after all — N5's own open question for the snapshot owner) — `rabbitmq_conf_text`
    above is the credential source a BARE server actually reads.

    Q2, p6-review-r3 (MAJOR); R2, p6-review-r4: both `RABBITMQ_MNESIA_DIR` (a fixed, node-name-free
    path) and `RABBITMQ_MNESIA_BASE` (`data_dir` itself) are set. `MNESIA_DIR` wins for the data
    path, so a `datadir_copy` baseline snapshotted at world 0's port no longer sits under a path
    only world 0's port-derived node name would look in. `MNESIA_BASE` still has to stay set:
    rabbitmq derives OTHER paths from the base, not the dir — `RABBITMQ_PLUGINS_EXPAND_DIR` among
    them — so dropping it moves those outside `data_dir`, to the installation default the spawn
    user cannot write, and every rabbitmq spawn fails to boot (bootstrap included).

    KNOWN DEFECT (R1, p6-review-r4 — disclosed, not redesigned this phase): the mnesia DATA PATH
    above is node-name-free, but the mnesia SCHEMA on disk is not — `schema.DAT` and rabbitmq's own
    cluster-status file both record the node name (`RABBITMQ_NODENAME` below) the tables were
    created under, and per-world node names must stay distinct (every world's broker registers with
    the same epmd in the same sandbox). A `datadir_copy` baseline therefore boots cleanly in world 0
    only; every other world points its node at a directory holding world 0's node-bound schema,
    which the broker will not adopt — expect a boot/readiness failure surfacing as
    `depends_on_timeout` from `_wait_for_store_ready`, not a silent empty node. Recorded
    follow-up: replace the datadir copy with a definitions-export/import restore through the
    existing `default_rabbitmq_definitions_importer` seam, which is per-world safe by
    construction."""
    return {
        "RABBITMQ_NODE_PORT": str(port),
        "RABBITMQ_MNESIA_DIR": str(data_dir / "mnesia"),
        "RABBITMQ_MNESIA_BASE": str(data_dir),
        "RABBITMQ_LOG_BASE": str(data_dir),
        "RABBITMQ_DEFAULT_USER": credentials.username,
        "RABBITMQ_DEFAULT_PASS": credentials.password,
        "RABBITMQ_NODENAME": f"harness-{port}@localhost",
    }


def spawn_managed_process(
    process: ManagedProcess,
    *,
    port: int,
    data_dir: Path,
    credentials: EngineCredentials | None,
    runner: ProcessRunner = default_process_runner,
    sync_run: Callable[..., subprocess.CompletedProcess] = declared_user_run,
    user_resolver: Callable[[str], "pwd.struct_passwd | None"] = default_user_resolver,
    require_declared_user: bool = False,
    chown: user_files.Chown = user_files.chown_no_follow,
    world_index: int | None = None,
) -> SpawnedWorldProcess:
    """Spawns one managed-engine daemon. Postgres alone needs a one-time synchronous bootstrap
    (`initdb`) before the daemon can start at all — run through `sync_run`, not `runner`, since
    it must complete before the daemon exec happens, not run alongside it. Redis/RabbitMQ
    initialize their own data directory on first boot and need no separate step.

    `data_dir` is chowned to the engine's declared `user` (`svc-data`, per §2b) before anything
    runs in it (F1, p5-round1-review) — otherwise a daemon spawned under that user could not even
    write its own data directory, which the harness (running as `svc-control`) created.
    """
    resolved_user = _resolve_process_user(
        process.user,
        resolver=user_resolver,
        require=require_declared_user,
        process_name=process.name,
        stage="spawn",
        domain=FailureDomain.INFRASTRUCTURE,
        world_index=world_index,
    )
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        # postgres demands mode 0700 on the directory itself regardless of engine; harmless for
        # redis/rabbitmq, so applied uniformly rather than special-cased per engine. N14,
        # p6-review-r2: BEFORE the chown below, not after — `svc-control` still owns `data_dir` at
        # this point and the chmod is free; once ownership has moved to the engine's own uid, the
        # SAME call would raise `PermissionError` for a `svc-control` that can chown but is not
        # itself root.
        data_dir.chmod(0o700)
        if resolved_user is not None:
            # B6, p6-review-r1: a single top-level `chown` was fine for a FRESH, empty data_dir
            # (the daemon's own first-boot `initdb` then creates everything else as `spawn_uid`
            # itself) but wrong the moment this same call runs against a data_dir a COPY just
            # populated (`freeze_baseline`'s snapshot restore, `_seal_world_store`'s `datadir_copy`
            # reseal) — the copy runs as the provisioner, so every file underneath stayed
            # provisioner-owned and postgres refuses to start against a data directory it does not
            # fully own.
            user_files.own_tree(
                data_dir,
                uid=resolved_user.pw_uid,
                gid=resolved_user.pw_gid,
                chown=chown,
            )
    except (OSError, shutil.Error) as exc:
        # N9, p6-review-r2: §4.6 — "engine/process/filesystem failures during provisioning ->
        # infrastructure." mkdir/chmod/chown on this engine's own data directory used to raise
        # bare, giving `provision()`'s caller nothing to map; every failure this module's own
        # data-dir setup can hit is the same infrastructure class B5 already typed for the store
        # seams themselves.
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            f"{process.name}: preparing {data_dir}: {exc}",
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc
    spawn_uid = resolved_user.pw_uid if resolved_user is not None else None
    spawn_gid = resolved_user.pw_gid if resolved_user is not None else None

    env = _allowlisted_ambient_env(os.environ)
    if resolved_user is not None:
        env["HOME"] = _declared_home(resolved_user, process)
    if process.engine is ManagedEngine.POSTGRES:
        if credentials is None:
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                "postgres requires generated credentials",
                process=process.name,
                domain=FailureDomain.INFRASTRUCTURE,
            )
        if not (data_dir / "PG_VERSION").exists():
            pwfile = data_dir.parent / f".{process.name}.pwfile"
            # F7, p5-round1-review: created at 0600 ATOMICALLY. `write_text` then `chmod` creates
            # the file at `0666 & ~umask` (typically 0644) and only narrows it afterward — a
            # classic create-then-chmod TOCTOU that leaves the generated superuser password
            # world-readable for the window in between. `O_EXCL` additionally refuses to follow a
            # pre-planted symlink/file already sitting at this path.
            fd = os.open(pwfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(credentials.password + "\n")
                if resolved_user is not None:
                    # `initdb` itself runs as `resolved_user` below (via `sync_run`'s `user=`) —
                    # it must be able to READ its own 0600 file, so ownership follows the same
                    # user, never the mode widening to let anyone else read it too.
                    chown(pwfile, resolved_user.pw_uid, resolved_user.pw_gid)
                bootstrap_argv = postgres_bootstrap_argv(
                    data_dir=data_dir, credentials=credentials, pwfile=pwfile
                )
                result = sync_run(
                    bootstrap_argv,
                    capture_output=True,
                    text=True,
                    user=spawn_uid,
                    group=spawn_gid,
                )
                if result.returncode != 0:
                    stderr = (result.stderr or "").strip()[:2000]
                    raise ProcessRuntimeError(
                        "spawn",
                        "spawn_failed",
                        f"initdb exited {result.returncode}: {stderr}",
                        process=process.name,
                        domain=FailureDomain.INFRASTRUCTURE,
                    )
            finally:
                pwfile.unlink(missing_ok=True)
        argv = postgres_daemon_argv(data_dir=data_dir, port=port)
    elif process.engine is ManagedEngine.REDIS:
        argv = redis_daemon_argv(data_dir=data_dir, port=port)
    elif process.engine is ManagedEngine.RABBITMQ:
        if credentials is None:
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                "rabbitmq requires generated credentials",
                process=process.name,
                domain=FailureDomain.INFRASTRUCTURE,
            )
        # M8, p6-review-r1: written fresh on every spawn (job bootstrap AND every world's own
        # instance) — cheap, and means a `datadir_copy` restore can never carry a stale plugin/
        # port config forward from whatever was on disk when the baseline was snapshotted.
        plugins_path = data_dir / "enabled_plugins"
        conf_path = data_dir / "rabbitmq.conf"
        try:
            # Write both files without following symlinks or hardlinks while still replacing
            # stale regular files carried over by a `datadir_copy` restore.
            user_files.place_file(
                plugins_path,
                rabbitmq_enabled_plugins_text().encode("utf-8"),
                0o644,
                verify_content=True,
            )
            # 0600 on CREATE — this file carries the generated password in cleartext.
            user_files.place_file(
                conf_path,
                rabbitmq_conf_text(
                    management_port=_rabbitmq_management_port(port),
                    credentials=credentials,
                ).encode("utf-8"),
                0o600,
                verify_content=True,
            )
            if resolved_user is not None:
                chown(plugins_path, resolved_user.pw_uid, resolved_user.pw_gid)
                chown(conf_path, resolved_user.pw_uid, resolved_user.pw_gid)
        except OSError as exc:
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                f"{process.name}: writing rabbitmq config: {exc}",
                process=process.name,
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc
        env.update(
            rabbitmq_daemon_env(data_dir=data_dir, port=port, credentials=credentials)
        )
        env["RABBITMQ_ENABLED_PLUGINS_FILE"] = str(plugins_path)
        # N6, p6-review-r2: the FULL path, extension included. Modern RabbitMQ (the catalog's
        # 3.13) documents `RABBITMQ_CONFIG_FILE` carrying `.conf` itself and unambiguously accepts
        # it that way — the pre-3.7 classic-config "the server appends .conf for you" behavior
        # this used to depend on is not how the catalog's version works, and the failure was
        # silent: the file on disk is `rabbitmq.conf`, the env var said `rabbitmq`, and if the
        # append never happens the server falls back to defaults — including the bare management
        # port 15672, which sits inside §2b's own per-world port band.
        env["RABBITMQ_CONFIG_FILE"] = str(conf_path)
        argv = rabbitmq_daemon_argv()
    else:  # pragma: no cover - ManagedEngine is closed; unreachable past the model layer.
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            f"unknown engine {process.engine!r}",
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
        )
    try:
        handle = runner(
            argv,
            cwd=data_dir,
            env=env,
            log_path=data_dir / "process.log",
            user=spawn_uid,
            group=spawn_gid,
        )
    except FileNotFoundError as exc:
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            str(exc),
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc
    return SpawnedWorldProcess(
        process_name=process.name,
        handle=handle,
        port=port,
        world_index=None,
        uid=spawn_uid,
        gid=spawn_gid,
    )


SURFACE_PLACEHOLDER_VARS: frozenset[str] = frozenset(
    {
        "ALK_BROWSER_CDP_URL",
        "BROWSER_USE_CDP_URL",
        "CDP_URL",
        "BROWSER_FIRST_PAGE",
        "DISPLAY",
        "ALK_DESKTOP_URL",
        "ALK_DESKTOP_TOKEN",
        "ALK_DESKTOP_DISPLAY",
        "WIDTH",
        "HEIGHT",
        "DISPLAY_NUM",
    }
)
_SURFACE_PLACEHOLDER_RE = re.compile(r"\$\{([A-Z0-9_]+)\}")


def expand_surface_placeholders(
    env: dict[str, str], command: list[str]
) -> tuple[dict[str, str], list[str]]:
    """Expand ``${VAR}`` placeholders referencing live browser/desktop surface variables in ``env`` and ``command``.

    Only variables in ``SURFACE_PLACEHOLDER_VARS`` with a resolved live value are expanded;
    unrelated placeholders and Voice/Chat runs without surface variables are untouched.
    """
    surface_values: dict[str, str] = {}
    for var in SURFACE_PLACEHOLDER_VARS:
        raw = env.get(var)
        if isinstance(raw, str) and raw and not _SURFACE_PLACEHOLDER_RE.search(raw):
            surface_values[var] = raw
    cdp = surface_values.get("ALK_BROWSER_CDP_URL")
    if cdp:
        surface_values.setdefault("BROWSER_USE_CDP_URL", cdp)
        surface_values.setdefault("CDP_URL", cdp)
    display = surface_values.get("DISPLAY") or surface_values.get("ALK_DESKTOP_DISPLAY")
    if display:
        surface_values.setdefault("DISPLAY", display)
        surface_values.setdefault("ALK_DESKTOP_DISPLAY", display)
        if "DISPLAY_NUM" not in surface_values and display.startswith(":"):
            num = display.lstrip(":").split(".", 1)[0]
            if num:
                surface_values["DISPLAY_NUM"] = num
    if not surface_values:
        return env, command

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in surface_values:
            return surface_values[name]
        return match.group(0)

    expanded_env = {
        key: (
            _SURFACE_PLACEHOLDER_RE.sub(_replace, value)
            if isinstance(value, str) and "${" in value
            else value
        )
        for key, value in env.items()
    }
    expanded_command = [
        _SURFACE_PLACEHOLDER_RE.sub(_replace, arg) if "${" in arg else arg
        for arg in command
    ]
    return expanded_env, expanded_command


def _format_os_error(exc: OSError, *, step: str) -> str:
    """Format an ``OSError`` with step, error class, symbolic errno, and redacted strerror without host paths."""
    from .outbound import redact_outbound_text

    err_name = type(exc).__name__
    err_code = errno.errorcode.get(exc.errno, str(exc.errno)) if exc.errno is not None else ""
    reason = (exc.strerror or "").strip() if isinstance(exc.strerror, str) else ""
    if not reason and isinstance(exc.errno, int):
        try:
            reason = os.strerror(exc.errno).strip()
        except (ValueError, OverflowError):
            reason = ""
    if not reason and exc.filename is None and exc.filename2 is None:
        reason = str(exc).strip()
    reason = redact_outbound_text(reason)[:200] or err_name
    code_part = f"[{err_code}]" if err_code else ""
    return f"step={step}, {err_name}{code_part}: {reason}"


def _spawn_infrastructure_diagnostic(
    process_name: str,
    message: str,
    *,
    secret_values: Mapping[str, str],
) -> HarnessDiagnostic:
    return HarnessDiagnostic.create(
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        component="process_runtime",
        code="runtime_spawn_infrastructure_failed",
        message=message,
        location=DiagnosticLocation(process=process_name),
        secret_values=secret_values.values(),
    )


def spawn_source_process(
    process: SourceProcess,
    *,
    build_dir: Path,
    world_dir: Path,
    world_index: int,
    job_id: str = "local",
    local_auth_values: dict[str, str] | None = None,
    port_plan: PortPlan,
    configuration_addresses: dict[str, str],
    secret_values: dict[str, str],
    secret_purposes: dict[str, str],
    runner: ProcessRunner = default_process_runner,
    user_resolver: Callable[[str], "pwd.struct_passwd | None"] = default_user_resolver,
    require_declared_user: bool = False,
    chown: user_files.Chown = user_files.chown_no_follow,
    customer_code_environment: dict[str, str] | None = None,
    egress_environment: dict[str, str] | None = None,
    site_key: str | None = None,
    runtime_validation: bool = False,
    validation_lane: bool = False,
    build_inputs: Mapping[str, str] | None = None,
    declared_tool_args: Mapping[str, Sequence[str]] | None = None,
) -> SpawnedWorldProcess:
    """§2b: `run_command` is exec'd once per world. A tool process (`svc-tools`) starts in
    `/work/build/<name>/`, read-only by convention at run time, unless it needs a private copy
    (more than one world, or declared workspaces, config files or directories). The agent
    (`svc-agent`) always starts in a private copy at `world_dir/runtime`, rebuilt from the build
    tree on every spawn, so each reset hands the next trial or retry the sealed build output
    again. `world_dir` (`{{WORLD_DIR}}`) is this process's own
    per-world writable scratch, created here since nothing upstream of spawn needs it to exist.
    Chowned to the process's declared `user` before spawn (F1, p5-round1-review) — otherwise a
    process running as anyone but the harness's own uid could not write into its own `{{WORLD_
    DIR}}` at all, since the harness (as `svc-control`) is the one that just created it.

    `customer_code_environment` is the platform's decision for this run, taken from `job.json`:
    its names replace or extend the process environment (`OTEL_RESOURCE_ATTRIBUTES` is appended
    to the customer's own value), and `FI_SIMULATION_EXPORT` in it places the mark hook beside
    the world directory's `sitecustomize.py`. This function repeats none of that decision.

    `declared_tool_args` is the contract's argument names per tool; the world's door and the tool trace read a
    handler that takes all its arguments as one dict by them.

    `runtime_validation` enables validation-only stdio stubbing and empty world-MCP addresses
    (set only for the control service). `validation_lane` records that this spawn belongs to the
    authoring runtime-validation lane for any process (including non-control processes) so
    validation-lane `ENOSPC` stays repairable while real runs keep `ENOSPC` as retryable
    infrastructure.
    """
    customer_code_environment = dict(customer_code_environment or {})
    resolved_user = _resolve_process_user(
        process.user,
        resolver=user_resolver,
        require=require_declared_user,
        process_name=process.name,
        stage="spawn",
        domain=FailureDomain.AGENT,
        world_index=world_index,
    )
    sitecustomize_hook: Path | None = None
    try:
        world_dir.mkdir(parents=True, exist_ok=True)
        # The hook file carries independent responsibilities (tool tracing, LiveKit
        # worker isolation, LiveKit agent_name override) behind one `sitecustomize.py`, so
        # any env marker alone is enough to justify writing it -- a voice worker or
        # worker-isolation-only job must not silently miss the hook just because it happens
        # not to also want tool tracing.
        node_tool_trace_due = (
            process.environment.get("ALK_NODE_TOOL_TRACE") == "1"
            and "HARNESS_TOOL_TRACE" in process.environment
        )
        livekit_hook_due = (
            ("HARNESS_TOOL_TRACE" in process.environment and not node_tool_trace_due)
            or "FI_WORKER_HEALTH_PORT" in process.environment
            or "LIVEKIT_AGENT_NAME" in process.environment
            or "ALK_OPENAI_AGENTS_CHAT_COMPLETIONS" in process.environment
            or "ALK_LANGGRAPH_POSTGRES_SETUP" in process.environment
            or "ALK_LANGCHAIN_GATEWAY_MODEL" in process.environment
            or "ALK_WORLD_DOOR_URL" in process.environment
        )
        from fi.alk import _mode

        mark_hook_due = (
            "FI_SIMULATION_EXPORT" in customer_code_environment
            # Only an explicit off drops it: hosted sandboxes carry no FI_* keys and may queue sync locally.
            and _mode.current().telemetry is not _mode.Telemetry.OFF
        )
        if livekit_hook_due or mark_hook_due:
            sitecustomize_hook = world_dir / "sitecustomize.py"
            # Reset reuses this agent-owned directory. The hook is immutable for the job,
            # so place_file keeps an existing copy instead of overwriting a 0444 file after
            # ownership has already moved from svc-control to svc-agent. One job's hooks never
            # change between attempts, so a copy of the other kind is not expected here. The
            # agent's user can leave a link at any of these names, so none is written through
            # one: place_file refuses it, failing the spawn below.
            # Under PER_USER isolation the agent user owns world_dir, while under
            # FIXED_USER isolation the child shares the harness UID; verifying content
            # on every spawn/reset prevents a modified hook from loading into later
            # children, while OS-enforced non-replacement during a live run holds
            # strictly under IsolationMode.PER_USER.
            user_files.place_file(
                sitecustomize_hook,
                # The LiveKit file carries the mark hook's guarded import itself, so
                # both hooks share this one file.
                Path(__file__).with_name("livekit_tool_trace_bootstrap.py").read_bytes()
                if livekit_hook_due
                else _SIMULATION_MARK_SITECUSTOMIZE.encode("utf-8"),
                0o444,
                verify_content=True,
            )
        if (
            sitecustomize_hook is not None
            or process.environment.get("ALK_OBSERVE_FRAMEWORKS") == "1"
        ):
            # The customer's interpreter has no `fi.alk`, so the modules sit beside the hook.
            # The mark module carries the one copy of the hand-on to the next `sitecustomize`,
            # so every process that gets the hook gets it.
            for module_name in (
                "simulation_mark_bootstrap.py",
                "simulation_worker_events.py",
                "simulation_measure.py",
            ):
                user_files.place_file(
                    world_dir / module_name,
                    Path(__file__).with_name(module_name).read_bytes(),
                    0o444,
                    verify_content=True,
                )
        node_hook_files: list[str] = []
        if mark_hook_due:
            # The Node counterpart of the mark hook, which NODE_OPTIONS names below,
            # and the modules it loads from its own folder.
            node_hook_files.extend(_NODE_MARK_FILES)
        if node_tool_trace_due:
            # The Node in-process tool-call capture preload, named in NODE_OPTIONS below,
            # and the modules it loads from its own folder.
            node_hook_files.extend(_NODE_TOOL_TRACE_FILES)
        for hook_name in dict.fromkeys(node_hook_files):
            user_files.place_file(
                world_dir / hook_name,
                Path(__file__).with_name(hook_name).read_bytes(),
                0o444,
                verify_content=True,
            )
        if "ALK_WORLD_DOOR_URL" in process.environment:
            # The world's door for tools the agent runs in its own process, imported by the hook above.
            user_files.place_file(
                world_dir / "in_process_door_bootstrap.py",
                Path(__file__).with_name("in_process_door_bootstrap.py").read_bytes(),
                0o444,
                verify_content=True,
            )
        if process.environment.get("ALK_CREWAI_TOOL_TRACE") == "1":
            user_files.place_file(
                world_dir / "crewai_runtime_observer_bootstrap.py",
                Path(__file__).with_name("crewai_runtime_observer_bootstrap.py").read_bytes(),
                0o444,
                verify_content=True,
            )
        if process.environment.get("ALK_LANGGRAPH_POSTGRES_SETUP") == "1":
            user_files.place_file(
                world_dir / "langgraph_postgres_bootstrap.py",
                Path(__file__).with_name("langgraph_postgres_bootstrap.py").read_bytes(),
                0o444,
                verify_content=True,
            )
        if process.environment.get("ALK_LANGCHAIN_GATEWAY_MODEL") == "1":
            user_files.place_file(
                world_dir / "langchain_gateway_bootstrap.py",
                Path(__file__).with_name("langchain_gateway_bootstrap.py").read_bytes(),
                0o444,
                verify_content=True,
            )
        for env_key, _meta_key, file_name in _BENCHMARK_POINTER_FILES:
            if env_key in process.environment:
                # Pre-create the per-trial benchmark pointer owned by the harness UID (0o644)
                # before world_dir is chowned to svc-tools, so the harness can update it in-place
                # under PER_USER isolation while svc-tools reads it.
                user_files.place_file(world_dir / file_name, b"", 0o644)
        if resolved_user is not None:
            chown(world_dir, resolved_user.pw_uid, resolved_user.pw_gid)
            # Worker channel tokens written before this world directory was given away stay readable by its process.
            if (world_dir / WORKER_CHANNELS_FILE).is_file():
                chown(
                    world_dir / WORKER_CHANNELS_FILE,
                    resolved_user.pw_uid,
                    resolved_user.pw_gid,
                )
            if isolation_mode() is IsolationMode.PER_USER:
                # The harness's workers hold no capabilities, yet read what the process writes
                # here (its tool-call trace) by name: they pass through, though not list it.
                world_dir.chmod(0o711)
    except OSError as exc:
        # A hook that cannot be placed fails the spawn on purpose: a process that exports with
        # our key but without its mark is worse than a failed run.
        # N9, p6-review-r2: same class as `spawn_managed_process`'s own data-dir setup boundary —
        # a permission error creating/chowning this process's `{{WORLD_DIR}}` used to raise bare.
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            f"{process.name}: preparing {world_dir}: {exc}",
            process=process.name,
            domain=FailureDomain.AGENT,
        ) from exc
    # Validation may start a bundle without its world-mcp; the stand-in is stubbed then, so the address it would
    # have been given renders empty instead of failing the render.
    from .releases import WORLD_MCP_CAPABILITY

    effective_addresses = (
        {f"{WORLD_MCP_CAPABILITY.upper()}_URL": "", **configuration_addresses}
        if runtime_validation
        else configuration_addresses
    )
    rendered = render_environment(
        process,
        job_id=job_id,
        world_index=world_index,
        world_dir=world_dir,
        port_plan=port_plan,
        configuration_addresses=effective_addresses,
        site_key=site_key,
    )
    injected = select_process_secrets(
        process,
        secret_values=secret_values,
        secret_purposes=secret_purposes,
        include_observability_export=mark_hook_due,
    )
    injected = _materialize_process_secret_files(
        process,
        injected=injected,
        world_dir=world_dir,
        resolved_user=resolved_user,
        chown=chown,
    )
    # Capability addresses are provisioner-owned runtime wiring, not customer secrets. A pasted
    # development .env commonly contains values such as ``TOOLS_API_URL=http://harness:8787``;
    # target-provider secret injection used to overwrite the rendered process-runtime endpoint
    # with that stale Compose hostname. In the Dockerless hosted lane this made a healthy local
    # tools process unreachable and crashed the voice worker on its first tool lookup. Preserve
    # the ordinary secret precedence, then make only the capability variables actually declared
    # by this process authoritative again (the same invariant as the Compose provisioner).
    # A variable of another name set from such an address (``DATABASE_URL: {{WORLD_DATABASE_URL}}``)
    # is the same wiring, so it keeps its rendered value. So is an allocated port or host
    # (``PORT: {{PORT_agent}}``): a saved ``PORT=8080`` would bind the process away from the port
    # its readiness probe dials, and the world would never become ready.
    authoritative_endpoints = {
        name: address
        for name, address in configuration_addresses.items()
        if name in process.environment
    } | {
        name: rendered[name]
        for name, value in process.environment.items()
        if any(
            token in configuration_addresses or _NAMED_PLACEHOLDER.match(token)
            for token in _PLACEHOLDER.findall(value)
        )
        or (
            process.user is ProcessUser.SVC_TOOLS
            and "SITE_KEY" in _PLACEHOLDER.findall(value)
        )
    }
    # C2 §4a spawn-time override warning: if an injected secret OVERRIDES a guarded knob/name
    # (injected value present AND a rendered value present AND the two differ), surface a warning
    # naming the KEY — never either value (the injected one is a secret). Authoritative
    # capability endpoints are exempt (re-asserted world-correct AFTER injection below).
    for key in _SPAWN_GUARDED_KEYS:
        if (
            key in injected
            and key in rendered
            and key not in authoritative_endpoints
            and injected[key] != rendered[key]
        ):
            logger.warning(
                "spawn: injected secret overrides %s for process %s "
                "(values withheld); the harness-set value will not take effect",
                key,
                process.name,
            )
    runtime_dir = build_dir
    # A code agent whose `.mcp.json` starts stdio tool servers gets that file rewritten for this
    # world (`_rewrite_stdio_servers`), so it always runs from a private copy: the shared build
    # tree, and the customer's file in it, are never changed.
    stdio_plan = process.environment.get(STDIO_PLAN_ENV)
    validation = runtime_validation or process.environment.get(STDIO_VALIDATION_ENV) == "1"
    if not stdio_plan and runtime_validation:
        from .mcp_stdio_plan import plan_process_stdio_servers

        result = plan_process_stdio_servers(build_dir, process.run_command)
        if result.outside_root:
            logger.warning(
                "stdio MCP servers in %s for %s could not be stubbed during validation because %s is outside %s",
                result.config_file,
                process.name,
                result.start,
                result.root,
            )
        elif result.plan is not None and not result.plan.unreadable:
            stdio_plan = result.plan.as_environment()
            validation = True
    # The agent (`svc-agent`) always runs from a fresh private copy, even with one world: reset
    # respawns it, so the copy is rebuilt from the sealed build output before every trial and
    # every same-world retry, and nothing one attempt wrote reaches the next. Per-world pool
    # accounts (`svc-<role>-<n>`) also get a private copy so runtime caches (`.alk-runtime/cache`,
    # `XDG_CACHE_HOME`, `HF_HOME`) are writable by the per-world account instead of pointing into
    # the read-only base-owned build tree.
    is_pooled_world_user = resolved_user is not None and bool(
        _WORLD_ACCOUNT_PATTERN.fullmatch(getattr(resolved_user, "pw_name", ""))
    )
    private_tree = bool(
        process.user is ProcessUser.SVC_AGENT
        or port_plan.effective_instances > 1
        or process.workspaces
        or process.config_files
        or process.directories
        or stdio_plan
        or is_pooled_world_user
    )
    if private_tree:
        runtime_dir = world_dir / "runtime"
        step = "check_runtime_dir"
        try:
            # Stop/reap precedes every spawn/reset. Never reuse another world's
            # writable tree or hard-link files back to the shared build.
            if runtime_dir.is_symlink():
                raise OSError("runtime directory must not be a symlink")
            step = "rmtree_runtime_dir"
            if runtime_dir.exists():
                shutil.rmtree(runtime_dir)
            # The declared user owns build_dir and may swap an entry for a link mid-copy, so the
            # copy goes by descriptor and never follows one. Copies come out writable.
            step = "copy_tree"
            user_files.copy_tree(
                build_dir, runtime_dir, ignore=_IGNORED_GENERATED_SOURCE_DIRECTORIES
            )
            from .runtime_files import relocate_runtime_files

            step = "relocate_runtime_files"
            relocate_runtime_files(build_dir, runtime_dir)
            if resolved_user is not None:
                step = "own_tree"
                user_files.own_tree(
                    runtime_dir,
                    uid=resolved_user.pw_uid,
                    gid=resolved_user.pw_gid,
                    chown=chown,
                )
            step = "link_shared_build_outputs"
            _link_shared_build_outputs(build_dir, runtime_dir)
        except OSError as exc:
            if not runtime_dir.is_symlink():
                shutil.rmtree(runtime_dir, ignore_errors=True)
            detail = _format_os_error(exc, step=step)
            logger.warning(
                "spawn_source_process failed to isolate runtime files (%s): %s",
                process.name,
                detail,
                exc_info=True,
            )
            if validation_lane and _is_disk_full_os_error(exc):
                raise ProcessRuntimeError(
                    "spawn",
                    "spawn_failed",
                    f"could not isolate runtime files: platform disk space limit (ENOSPC): {detail}",
                    process=process.name,
                    domain=FailureDomain.ENVIRONMENT,
                ) from exc
            message = f"could not isolate runtime files ({detail})"
            if step == "copy_tree" and user_files.is_non_regular_file_error(exc):
                raise ProcessRuntimeError(
                    "spawn",
                    "spawn_failed",
                    message,
                    process=process.name,
                ) from exc
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                message,
                process=process.name,
                domain=FailureDomain.INFRASTRUCTURE,
                diagnostics=(
                    _spawn_infrastructure_diagnostic(
                        process.name,
                        message,
                        secret_values=secret_values,
                    ),
                ),
            ) from exc
    stubbed_stdio_mcp = False
    if stdio_plan:
        world_url = rendered.get(WORLD_MCP_URL_ENV, "")
        stubbed_without_world = _rewrite_stdio_servers(
            process,
            stdio_plan,
            runtime_dir=runtime_dir,
            world_dir=world_dir,
            world_url=world_url,
            search_path=rendered.get("PATH") or os.environ.get("PATH", ""),
            resolved_user=resolved_user,
            chown=chown,
            validation=validation,
            door_url=rendered.get("ALK_WORLD_DOOR_URL", ""),
        )
        # A tool the agent's own function serves runs for real in validation too.
        stubbed_stdio_mcp = validation and not world_url and stubbed_without_world
    from .runtime_files import prepare_runtime_environment

    cache_step = "prepare_runtime_environment"
    try:
        runtime_environment = prepare_runtime_environment(runtime_dir)
        if resolved_user is not None and private_tree:
            cache_step = "own_runtime_caches"
            user_files.own_tree(
                runtime_dir / ".alk-runtime",
                uid=resolved_user.pw_uid,
                gid=resolved_user.pw_gid,
                chown=chown,
            )
    except OSError as exc:
        detail = _format_os_error(exc, step=cache_step)
        logger.warning(
            "spawn_source_process failed to prepare runtime caches (%s): %s",
            process.name,
            detail,
            exc_info=True,
        )
        if validation_lane and _is_disk_full_os_error(exc):
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                f"could not prepare runtime caches: platform disk space limit (ENOSPC): {detail}",
                process=process.name,
                domain=FailureDomain.ENVIRONMENT,
            ) from exc
        message = f"could not prepare runtime caches ({detail})"
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            message,
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
            diagnostics=(
                _spawn_infrastructure_diagnostic(
                    process.name,
                    message,
                    secret_values=secret_values,
                ),
            ),
        ) from exc
    from .runtime_files import materialize_config_resources

    world_parts = {
        name: configuration_addresses[name]
        for name in WORLD_DATABASE_PARTS
        if name in configuration_addresses
    }
    # Match process_preflight: only declared target-provider secrets may enter
    # runtime config files, never platform observability-export secrets injected
    # for the mark hook.
    target_config_secret_names = (
        process_secret_environment_names(
            alias
            for alias, purpose in secret_purposes.items()
            if purpose == SecretPurpose.TARGET_PROVIDER.value
        )
        if SecretPurpose.TARGET_PROVIDER in process.secret_purposes
        else set()
    )
    config_secrets = {
        key: value
        for key, value in injected.items()
        if key in target_config_secret_names
    }
    try:
        config_environment = materialize_config_resources(
            runtime_dir,
            process.config_files,
            process.directories,
            config_secrets,
            authoritative_endpoints,
            world_parts=world_parts,
            protected_names=configuration_addresses,
        )
        if resolved_user is not None and (process.config_files or process.directories):
            user_files.own_tree(
                runtime_dir,
                uid=resolved_user.pw_uid,
                gid=resolved_user.pw_gid,
                chown=chown,
            )
    except OSError as exc:
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            "could not materialize runtime config resources",
            process=process.name,
            domain=FailureDomain.AGENT,
        ) from exc
    safe_build_inputs: dict[str, str] = {}
    if build_inputs and process.user is ProcessUser.SVC_AGENT:
        from .input_requests import is_allowed_input_env_name, is_secret_env_name

        safe_build_inputs = {
            str(key): str(value)
            for key, value in build_inputs.items()
            if isinstance(key, str)
            and isinstance(value, str)
            and value
            and is_allowed_input_env_name(key)
            and not is_secret_env_name(key)
        }
    env = _base_process_env(
        runtime_dir,
        {
            **(process.build_environment or {}),
            **rendered,
            **safe_build_inputs,
            **injected,
            **config_environment,
            **authoritative_endpoints,
        },
        node_version=process.node_version,
    )
    env.update(runtime_environment)
    for name, value in customer_code_environment.items():
        if name == "OTEL_RESOURCE_ATTRIBUTES":
            # OpenTelemetry reads the variable left to right into a map, so the platform's
            # pairs come last and win a shared key while the customer's other pairs stay.
            existing = env.get(name, "").strip()
            env[name] = f"{existing},{value}" if existing else value
        else:
            env[name] = value
    if mark_hook_due:
        env["FI_SIMULATION_CALL_FILE"] = str(world_dir.parent / SIMULATION_CALL_FILE)
    if (
        process.user is ProcessUser.SVC_DOOR
        or process.source_origin == "bundle"
        or livekit_hook_due
        or node_tool_trace_due
    ):
        env["ALK_CALL_EXECUTION_FILE"] = str(world_dir.parent / SIMULATION_CALL_FILE)
    if declared_tool_args:
        env["ALK_TOOL_DECLARED_ARGS"] = json.dumps(declared_tool_args, sort_keys=True)
    if process.local_auth:
        process.local_auth.reject_collisions(set(env) | set(secret_values))
        token = (local_auth_values or {}).get(process.local_auth.server_environment)
        if not token:
            raise ProcessRuntimeError(
                "spawn",
                "spawn_failed",
                "local HTTP auth token unavailable",
                process=process.name,
            )
        env[process.local_auth.server_environment] = token
    env = target_provider_environment(env)
    env.update(egress_environment or {})
    shim_dir = env.get(ADOPTED_SHIM_DIR_ENV, "").strip()
    if shim_dir:
        existing_path = env.get("PATH", "").strip()
        path_parts = [p for p in existing_path.split(os.pathsep) if p and p != shim_dir]
        env["PATH"] = os.pathsep.join([shim_dir, *path_parts])
    shim_pypath = env.get(ADOPTED_PYTHONPATH_ENV, "").strip()
    if shim_pypath:
        existing_py = env.get("PYTHONPATH", "").strip()
        py_parts = [p for p in existing_py.split(os.pathsep) if p and p != shim_pypath]
        env["PYTHONPATH"] = os.pathsep.join([shim_pypath, *py_parts])
    shim_node_hook = env.get(ADOPTED_NODE_HOOK_ENV, "").strip()
    if shim_node_hook:
        hook_opt = _node_require_option(Path(shim_node_hook))
        existing_node_opts = env.get("NODE_OPTIONS", "").strip()
        if (
            hook_opt not in existing_node_opts
            and f"--require {shim_node_hook}" not in existing_node_opts
            and f"--require={shim_node_hook}" not in existing_node_opts
            and f'--require "{shim_node_hook}"' not in existing_node_opts
        ):
            env["NODE_OPTIONS"] = (
                f"{existing_node_opts} {hook_opt}" if existing_node_opts else hook_opt
            )
    shim_node_esm_hook = env.get(ADOPTED_NODE_ESM_HOOK_ENV, "").strip()
    if shim_node_esm_hook:
        esm_path = Path(shim_node_esm_hook)
        esm_opt = _node_import_option(esm_path)
        esm_uri = esm_path.resolve().as_uri()
        existing_node_opts = env.get("NODE_OPTIONS", "").strip()
        if (
            esm_opt not in existing_node_opts
            and f"--import={esm_uri}" not in existing_node_opts
            and f"--import {esm_uri}" not in existing_node_opts
            and f"--import={shim_node_esm_hook}" not in existing_node_opts
        ):
            env["NODE_OPTIONS"] = (
                f"{existing_node_opts} {esm_opt}" if existing_node_opts else esm_opt
            )
    if node_tool_trace_due:
        env["NODE_OPTIONS"] = " ".join(
            part
            for part in (
                _node_require_option(world_dir.resolve() / _NODE_TOOL_TRACE_HOOK),
                env.get("NODE_OPTIONS", "").strip(),
            )
            if part
        )
    if mark_hook_due:
        # Node loads the hook before the process's own code, in this process and in every Node
        # process it starts; another runtime ignores the name. The process's own options follow.
        # The process lane admits a Node agent only through the native Node runtime; until that
        # lands, the hook reaches only Node processes that an admitted agent starts.
        # NODE_DEBUG=http or net writes each request's headers, the ingest pair's included, to
        # the process's stderr; the Python hook exposes no such output.
        env.pop("NODE_DEBUG", None)
        existing_node_options = env.get("NODE_OPTIONS", "").strip()
        env["NODE_OPTIONS"] = " ".join(
            part
            for part in (
                _node_require_option(world_dir / _NODE_MARK_HOOK),
                existing_node_options,
            )
            if part
        )
    if resolved_user is not None:
        home = _declared_home(resolved_user, process)
        if not home or not Path(home).is_dir():
            fallback_home = world_dir / "home"
            try:
                if fallback_home.is_symlink() or (
                    fallback_home.exists() and not fallback_home.is_dir()
                ):
                    fallback_home.unlink()
                elif private_tree and fallback_home.exists():
                    shutil.rmtree(fallback_home)
                fallback_home.mkdir(exist_ok=True)
                home_fd = os.open(
                    fallback_home,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                )
                try:
                    os.fchmod(home_fd, 0o700)
                finally:
                    os.close(home_fd)
                user_files.own_tree(
                    fallback_home,
                    uid=resolved_user.pw_uid,
                    gid=resolved_user.pw_gid,
                    chown=chown,
                )
            except OSError as exc:
                raise ProcessRuntimeError(
                    "spawn",
                    "spawn_failed",
                    f"{process.name}: preparing {fallback_home}: {exc}",
                    process=process.name,
                    domain=FailureDomain.INFRASTRUCTURE,
                ) from exc
            home = str(fallback_home)
        env["HOME"] = home
    command = harness_interpreter(list(process.run_command))
    env, command = expand_surface_placeholders(env, command)
    # The plan, validation flag, and the world's address went into the rewritten file; the agent itself needs none of them.
    env.pop(STDIO_PLAN_ENV, None)
    env.pop(STDIO_VALIDATION_ENV, None)
    env.pop(WORLD_MCP_URL_ENV, None)
    if private_tree:
        for name, directory in (
            ("TMPDIR", "tmp"),
            ("PYTHONPYCACHEPREFIX", "pycache"),
        ):
            path = world_dir / directory
            if path.is_symlink():
                path.unlink()
            elif path.exists():
                shutil.rmtree(path)
            path.mkdir(exist_ok=True)
            if resolved_user is not None:
                chown(path, resolved_user.pw_uid, resolved_user.pw_gid)
            env[name] = str(path)
        env["TMP"] = env["TEMP"] = env["TMPDIR"]
    if sitecustomize_hook is not None:
        # Python imports ``sitecustomize`` at interpreter startup. Put the ALK-owned hook first
        # on PYTHONPATH so it is installed in the parent worker and every LiveKit job child.
        # Refuse any repository-supplied PYTHONPATH entry that is relative/empty or resolves
        # inside a process-writable tree before preserving it after the harness hook folder.
        raw_pythonpath = env.get("PYTHONPATH", "")
        writable_roots = _process_writable_roots(
            world_dir=world_dir,
            runtime_dir=runtime_dir,
            build_dir=build_dir,
            env=env,
        )
        safe_pythonpath = _validate_hook_pythonpath(
            raw_pythonpath,
            writable_roots=writable_roots,
            process_name=process.name,
        )
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(world_dir), safe_pythonpath) if part
        )
    if sitecustomize_hook is not None or env.get("HARNESS_TOOL_TRACE"):
        hook_auth_token = secrets.token_hex(32)
        env["ALK_HOOK_AUTH_TOKEN"] = hook_auth_token
        _write_hook_auth_token(world_dir, hook_auth_token)
    if env.get("HARNESS_TOOL_TRACE"):
        # The mark hook notes beside the trace which framework span sources this start turned on, and the tool
        # tracer which declared tools it is in place for; a note left by an earlier start never speaks for this one.
        for note in (".observing", ".armed"):
            try:
                Path(env["HARNESS_TOOL_TRACE"] + note).unlink(missing_ok=True)
            except OSError:
                pass
    if env.get("ALK_WORLD_DOOR_MARK"):
        # The door's mark speaks for the start that wrote it, never for this one.
        try:
            Path(env["ALK_WORLD_DOOR_MARK"]).unlink(missing_ok=True)
        except OSError:
            pass
    output_redactions: dict[str, str] = {}
    if process.local_auth and local_auth_values:
        output_redactions.update(local_auth_values)
    if site_key and process.user is ProcessUser.SVC_TOOLS:
        output_redactions["SITE_KEY"] = site_key
    world_password = world_parts.get("WORLD_DATABASE_PASSWORD")
    if world_password and (
        any("{{WORLD_DATABASE_PASSWORD}}" in value for value in process.environment.values())
        or any(
            value == "{{WORLD_DATABASE_PASSWORD}}"
            for resource in process.config_files.values()
            for value in resource.values.values()
        )
    ):
        output_redactions["WORLD_DATABASE_PASSWORD"] = world_password
    port = port_plan.port_for(process.name, world_index)
    if runner is default_process_runner:
        # A real process binds this port: a holder another pass left behind would make it exit
        # with "Address already in use" before it ever answers.
        claim_world_port(port, process_name=process.name, world_index=world_index)
    try:
        handle = runner(
            command,
            cwd=runtime_dir,
            env=env,
            log_path=world_dir / "process.log",
            user=resolved_user.pw_uid if resolved_user is not None else None,
            group=resolved_user.pw_gid if resolved_user is not None else None,
            **({"output_redactions": output_redactions} if output_redactions else {}),
        )
    except FileNotFoundError as exc:
        raise ProcessRuntimeError(
            "spawn",
            "spawn_failed",
            str(exc),
            process=process.name,
            domain=FailureDomain.AGENT,
        ) from exc
    if runner is default_process_runner:
        leaf = getattr(handle, "leaf", None)
        record_port_leaf(port, leaf.path if leaf is not None else None, handle)
    return SpawnedWorldProcess(
        process_name=process.name,
        handle=handle,
        port=port,
        world_index=world_index,
        uid=resolved_user.pw_uid if resolved_user is not None else None,
        gid=resolved_user.pw_gid if resolved_user is not None else None,
        # Dispatch must target the identity the worker actually received.  A caller-supplied
        # target-provider value can intentionally override the bundle's rendered default; using
        # ``rendered`` here sent the simulator to one name while the worker registered another.
        dispatch_agent_name=env.get("LIVEKIT_AGENT_NAME") or None,
        local_auth_values=dict(local_auth_values or {}) if process.local_auth else {},
        environment=env,
        cwd=runtime_dir,
        stubbed_stdio_mcp=stubbed_stdio_mcp,
    )


# --- filesystem layout (§0's guaranteed paths, plus one this module must invent) --------------


def _open_for_declared_users(work_directory: Path, worlds: int) -> None:
    """Under per-user isolation the harness's umask keeps what it creates to itself. A declared
    user still has to reach its own build tree and world directory, so the directories above
    them let it pass through, though not list them."""
    for path in (
        work_directory,
        work_directory / "build",
        work_directory / "worlds",
        work_directory / "managed",
        work_directory / "provider",  # above each world's lifecycle directory
        *(work_directory / "worlds" / f"w{index}" for index in range(worlds)),
    ):
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o711)


def _open_seed_files_for_declared_users(
    manifest: EnvironmentBundleV2, bundle_dir: Path
) -> None:
    """Under per-user isolation a store's own user applies its migrations and seed files
    (`psql -f` runs as it), so each declared file reads for it and the directories above the file
    let it pass through, though not list them. The rest of the bundle, held-back cases among it,
    stays the harness's own. A missing file is left for the seed step to report."""
    if manifest.seed is None:
        return
    for store in manifest.seed.stores:
        for relative_path in (*store.migrations, *store.seed_files):
            path = bundle_dir / relative_path
            if path.is_symlink() or not path.is_file():
                continue
            for directory in (
                bundle_dir / parent for parent in Path(relative_path).parents
            ):
                directory.chmod(directory.stat().st_mode | 0o011)
            path.chmod(path.stat().st_mode | 0o044)


def _require_template_world_databases(manifest: EnvironmentBundleV2) -> None:
    """Under per-user isolation a world's processes reach its database only through the world's
    own role, which is granted on a sealed `template_database` baseline. A postgres engine
    provisioned any other way would leave them the superuser, so it is refused."""
    stores = _store_by_process_name(manifest)
    for process in manifest.processes:
        if (
            not isinstance(process, ManagedProcess)
            or process.engine is not ManagedEngine.POSTGRES
        ):
            continue
        store = stores.get(process.name)
        if (
            store is None
            or store.baseline.strategy is not BaselineStrategy.TEMPLATE_DATABASE
        ):
            # `internal_`: the hosted bundle generator only writes `template_database` stores.
            raise ProcessRuntimeError(
                "provision",
                "internal_world_database_unscoped",
                f"{process.name}: per-user isolation needs a template_database store",
                process=process.name,
                domain=FailureDomain.INFRASTRUCTURE,
            )


def build_tree_dir(work_directory: Path, process_name: str) -> Path:
    return _ensure_within(
        work_directory / "build" / process_name,
        work_directory,
        process_name=process_name,
        stage="build",
    )


SIMULATION_CALL_FILE = "simulation_call_execution_id"


def simulation_call_file(work_directory: Path, world_index: int) -> Path:
    return work_directory / "worlds" / f"w{world_index}" / SIMULATION_CALL_FILE


def world_scratch_dir(
    work_directory: Path, world_index: int, process_name: str
) -> Path:
    return _ensure_within(
        work_directory / "worlds" / f"w{world_index}" / process_name,
        work_directory,
        process_name=process_name,
        stage="spawn",
    )


def managed_engine_data_dir(
    work_directory: Path, process_name: str, *, world_index: int | None
) -> Path:
    """§0 fixes `/work/build/<proc>/` and `/work/worlds/w<N>/<proc>/` but names no path for a
    managed engine's own data directory. Per-world engines reuse the per-world scratch shape
    (`world_index` given) so `reset`'s `datadir_copy` case (§4.2: "restore its data directory")
    has an unambiguous per-world location. Job-shared engines (`world_index=None`) get a
    job-level directory outside any single world's tree, since nothing about them is per-world —
    `/work/managed/<proc>/`, which §0 v1.8 added to the layout block (JC4, p5-round1-review).
    """
    if world_index is None:
        path = work_directory / "managed" / process_name
    else:
        return world_scratch_dir(work_directory, world_index, process_name)
    return _ensure_within(
        path, work_directory, process_name=process_name, stage="spawn"
    )


# --- §2b depends_on wait -------------------------------------------------------------------------


def _readiness_probes_for_process(
    manifest: EnvironmentBundleV2, process_name: str
) -> list[ReadinessProbeV2]:
    """F8, p5-round1-review: returns EVERY declared probe backing this process, not just the
    first-listed one — matching `healthy()`'s own definition of ready (§4 point 3: "declared
    `readiness` probes," plural, unqualified). A process backing two capabilities used to be
    treated as ready by `depends_on` the moment the first-listed probe passed, then immediately
    reported unhealthy the instant `healthy()` ran, because the two functions disagreed about
    what "ready" meant."""
    capability_slugs = {
        slug
        for slug, capability in manifest.capabilities.items()
        if capability.service == process_name
    }
    return [
        probe for probe in manifest.readiness if probe.capability in capability_slugs
    ]


def _tcp_probe(host: str, port: int, *, timeout: float = 0.75) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_http(
    host: str,
    port: int,
    path: str | None,
    *,
    user: str | None = None,
    password: str | None = None,
    timeout: float = 1.0,
) -> bool:
    """N7, p6-review-r2: `user`/`password`, when both given, ride along as a Basic-auth header —
    added for the rabbitmq management listener probe (`_wait_for_store_ready`), which otherwise
    401s on every attempt regardless of whether the listener is actually up."""
    url = f"http://{host}:{port}/{(path or '').lstrip('/')}"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(url)
        if user is not None and password is not None:
            credential_bytes = f"{user}:{password}".encode("utf-8")
            request.add_header(
                "Authorization", "Basic " + base64.b64encode(credential_bytes).decode()
            )
        with opener.open(request, timeout=timeout) as response:
            response.read(256)
            return 200 <= response.status < 400
    except Exception:
        # Q6, p6-review-r3: `http.client.HTTPException` (a malformed status line, a truncated
        # body) is not an `OSError` — a probe's contract is bool-not-raise, same broad form
        # `_probe_postgres` already uses below.
        return False


def _probe_postgres(
    host: str,
    port: int,
    *,
    user: str | None = None,
    password: str | None = None,
    dbname: str | None = None,
    timeout: float = 1.0,
) -> bool:
    """F9, p5-round1-review: previously connected as `user="postgres", dbname="postgres"` —
    neither exists, since the catalog's `initdb -U harness` creates only the `harness` role — and
    treated almost any resulting `OperationalError` as "answered, therefore ready," including
    `FATAL: the database system is starting up`, postgres's OWN response while still in recovery
    (it binds its listen socket early). With real generated credentials threaded through, this
    runs an actual `SELECT 1`, which a starting-up server cannot pass. Without credentials (no
    generated role for this call site, or `psycopg` absent) it falls back to a bare TCP probe —
    strictly weaker, but no longer claims false readiness from a substring match either.
    """
    try:
        import psycopg  # type: ignore[import-not-found]
    except ImportError:
        return _tcp_probe(host, port, timeout=timeout)
    if user is None or dbname is None:
        return _tcp_probe(host, port, timeout=timeout)
    try:
        connection = psycopg.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            dbname=dbname,
            connect_timeout=timeout,
            options=PINNED_SEARCH_PATH,
        )
        try:
            connection.execute("SELECT 1")
        finally:
            connection.close()
        return True
    except psycopg.OperationalError:
        return False
    except Exception:
        return False


def default_capability_prober(
    *,
    protocol: CapabilityProtocol,
    host: str,
    port: int,
    path: str | None,
    user: str | None = None,
    password: str | None = None,
    dbname: str | None = None,
) -> bool:
    if protocol is CapabilityProtocol.POSTGRES:
        return _probe_postgres(host, port, user=user, password=password, dbname=dbname)
    if protocol is CapabilityProtocol.HTTP:
        # An HTTP capability with no declared GET readiness path (e.g. a POST-only
        # chat server) checks TCP listen readiness; chat readiness verifies the POST route.
        if not (path and path.strip()):
            return _tcp_probe(host, port)
        return _probe_http(host, port, path, user=user, password=password)
    return _tcp_probe(host, port)


def _unwrap_process_handle(
    handle: SpawnedProcess | SpawnedWorldProcess | None,
) -> SpawnedProcess | None:
    if handle is None:
        return None
    inner = getattr(handle, "handle", None)
    return inner if inner is not None else handle


def _observed_exit_code(
    handle: SpawnedProcess | SpawnedWorldProcess | None,
) -> int | None:
    """Return an observed integer exit code if ``handle`` exposes one, else ``None``."""
    raw = _unwrap_process_handle(handle)
    if raw is None:
        return None
    exit_code_fn = getattr(raw, "exit_code", None)
    if callable(exit_code_fn):
        code = exit_code_fn()
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    returncode = getattr(raw, "returncode", None)
    if isinstance(returncode, int) and not isinstance(returncode, bool):
        return returncode
    popen = getattr(raw, "popen", None)
    poll = getattr(popen, "poll", None) if popen is not None else None
    if callable(poll):
        code = poll()
        if isinstance(code, int) and not isinstance(code, bool):
            return code
    return None


def _handle_exited(handle: SpawnedProcess | SpawnedWorldProcess | None) -> bool:
    """Return True when ``handle`` has an observed exit code or is no longer running."""
    raw = _unwrap_process_handle(handle)
    if raw is None:
        return False
    if _observed_exit_code(raw) is not None:
        return True
    return not raw.is_running()


def _poll_until(
    condition: Callable[[], bool],
    *,
    timeout: float,
    interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    timeout_error: Callable[[], Exception],
) -> None:
    deadline = clock() + timeout
    while True:
        if condition():
            return
        if clock() >= deadline:
            raise timeout_error()
        sleep(interval)


def _postgres_probe_credentials(
    capability: CapabilityV2,
    *,
    world_index: int,
    credentials: dict[str, EngineCredentials] | None,
) -> tuple[str | None, str | None, str | None]:
    if capability.protocol is not CapabilityProtocol.POSTGRES:
        return None, None, None
    creds = (credentials or {}).get(capability.service)
    if creds is None:
        return None, None, None
    return creds.username, creds.password, f"w{world_index}"


_SCHEMA_PERMISSION_DENIED_RE = re.compile(
    r"permission denied for schema\b"
    r"|permission denied to create temporary tables\b"
    r"|permission denied to create extension\b"
    r"|must be owner of (?:table|index|sequence|view|materialized view|type)\b",
    re.IGNORECASE,
)
_SCHEMA_DDL_CONTEXT_RE = re.compile(
    r"\b(?:create\s+(?:temp(?:orary)?\s+)?table|alter\s+table|drop\s+table"
    r"|truncate\b|create\s+(?:unique\s+)?index|create\s+schema|create_all\b)",
    re.IGNORECASE,
)


def _bundle_has_world_postgres(manifest: EnvironmentBundleV2) -> bool:
    capabilities = getattr(manifest, "capabilities", None) or {}
    if any(
        getattr(cap, "protocol", None) is CapabilityProtocol.POSTGRES
        for cap in capabilities.values()
    ):
        return True
    processes = getattr(manifest, "processes", None) or ()
    return any(
        isinstance(proc, ManagedProcess) and proc.engine is ManagedEngine.POSTGRES
        for proc in processes
    )


def _handle_captured_output(handle: Any) -> str:
    if handle is None:
        return ""
    target = handle.handle if isinstance(handle, SpawnedWorldProcess) else handle
    fn = getattr(target, "captured_output", None)
    if not callable(fn):
        return ""
    output = fn()
    return output if isinstance(output, str) else ""


def _output_since_offset(
    handle: Any, entry: int | tuple[Any, int] | None = None
) -> str:
    output = _handle_captured_output(handle)
    if entry is None:
        return output
    target = handle.handle if isinstance(handle, SpawnedWorldProcess) else handle
    if isinstance(entry, tuple):
        expected_handle, offset = entry
        if expected_handle is not target:
            return output
    else:
        offset = entry
    return output[offset:] if offset > 0 else output


def _is_world_db_schema_change_error(output: str) -> bool:
    if not output:
        return False
    tail = output[-4096:]
    if _SCHEMA_PERMISSION_DENIED_RE.search(tail):
        return True
    return any(
        "42501" in extract_sqlstates(line) and _SCHEMA_DDL_CONTEXT_RE.search(line)
        for line in tail.splitlines()
    )


def _is_world_db_schema_change_failure(
    manifest: EnvironmentBundleV2,
    process: Any,
    handle: Any,
    *,
    output_offset: int | tuple[Any, int] | None = None,
) -> bool:
    if not (
        isinstance(process, SourceProcess) and process.source_origin != "bundle"
    ):
        return False
    if not _bundle_has_world_postgres(manifest):
        return False
    return _is_world_db_schema_change_error(
        _output_since_offset(handle, output_offset)
    )


def _schema_change_cause_from_handles(
    manifest: EnvironmentBundleV2,
    handles: Mapping[str, Any] | None,
    *,
    preferred_service: str | None = None,
    control_handle: Any = None,
    exited_only: bool = False,
    include_other_exited: bool = True,
    output_offsets: Mapping[str, int | tuple[Any, int]] | None = None,
) -> FailureCause | None:
    if not _bundle_has_world_postgres(manifest):
        return None
    processes_by_name = {
        proc.name: proc
        for proc in (getattr(manifest, "processes", None) or ())
        if isinstance(proc, SourceProcess) and proc.source_origin != "bundle"
    }
    if not processes_by_name:
        return None
    candidates: list[str] = []
    if preferred_service and preferred_service in processes_by_name:
        candidates.append(preferred_service)
    if include_other_exited:
        for name in processes_by_name:
            if name not in candidates:
                candidates.append(name)
    for name in candidates:
        handle = (handles or {}).get(name)
        if handle is None and name == preferred_service:
            handle = control_handle
        if handle is None:
            continue
        is_preferred = name == preferred_service
        if (exited_only or not is_preferred) and not _control_handle_exited(handle):
            continue
        output = _output_since_offset(handle, (output_offsets or {}).get(name))
        if _is_world_db_schema_change_error(output):
            return FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
    return None


def wait_for_dependency(
    manifest: EnvironmentBundleV2,
    dependency_name: str,
    *,
    world_index: int,
    port_plan: PortPlan,
    spawned: SpawnedWorldProcess,
    credentials: dict[str, EngineCredentials] | None = None,
    prober: CapabilityProber = default_capability_prober,
    output_offset: int | tuple[Any, int] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """§2b: "the dependent starts only after the dependency's capability `readiness` probe passes
    (or its `started_check`, or immediately after spawn if it has neither)." Priority order per
    the contract's own parenthetical: a declared capability readiness probe first; `started_check`
    only when the dependency backs no such capability (and only `SourceProcess` ever carries one —
    `ManagedProcess` has no `started_check` field); otherwise return immediately, since spawn
    already happened before this is ever called.

    A dependency backing more than one capability must pass EVERY declared probe (F8), matching
    `healthy()`'s own definition — the combined timeout is the longest of them (no probe is cut
    off early), the combined poll interval is the tightest of them (no probe is polled less often
    than it declared). `credentials` (F9) lets a postgres probe run a real `SELECT 1` instead of
    a bare TCP connect; omitted, it degrades to the same TCP-only check as before.
    """
    processes_by_name = {process.name: process for process in manifest.processes}
    dependency = processes_by_name[dependency_name]
    # Only the control service is the agent: a helper service (tools-api, a generated proxy)
    # that crashes or stalls is no `agent_*` cause, so it reads unknown. A bundle-origin
    # SourceProcess (world-door, world-mcp, generated proxies) is ALK's own code and must
    # never be charged to the user as a source/compose failure.
    is_agent = dependency_name == manifest.runtime.control_service
    is_repository_source = (
        isinstance(dependency, SourceProcess) and dependency.source_origin != "bundle"
    )
    environment = (
        dependency.environment if isinstance(dependency, SourceProcess) else {}
    )
    databases = {
        f"{{{{{capability.configuration_name}}}}}"
        for capability in manifest.capabilities.values()
        if capability.protocol is CapabilityProtocol.POSTGRES
    }
    own = ", ".join(
        sorted(name for name, value in environment.items() if value in databases)
    )
    given = f" (set by the environment to its own database: {own})" if own else ""
    probes = _readiness_probes_for_process(manifest, dependency_name)
    if probes:
        port = port_plan.port_for(dependency_name, world_index)

        def probe_ready() -> bool:
            for probe in probes:
                capability = manifest.capabilities[probe.capability]
                user, password, dbname = _postgres_probe_credentials(
                    capability, world_index=world_index, credentials=credentials
                )
                if not prober(
                    # The real chat gate proves authentication after TCP startup readiness.
                    protocol=(
                        CapabilityProtocol.TCP
                        if isinstance(dependency, SourceProcess)
                        and dependency.local_auth
                        else capability.protocol
                    ),
                    host="localhost",
                    port=port,
                    path=probe.path,
                    user=user,
                    password=password,
                    dbname=dbname,
                ):
                    return False
            return True

        def probe_ready_or_exited() -> bool:
            if probe_ready():
                return True
            if not spawned.handle.is_running():
                # A dead process cannot become ready. Returning ``False`` here used to make
                # validation wait the full (typically 180-second) probe deadline on every repair
                # attempt, hiding an immediately actionable target-process crash.
                schema_change = _is_world_db_schema_change_failure(
                    manifest,
                    dependency,
                    spawned.handle,
                    output_offset=output_offset,
                )
                raise ProcessRuntimeError(
                    "depends_on",
                    "spawn_failed",
                    f"{dependency_name}: exited before readiness probe passed{given}"
                    f"{_output_tail(spawned.handle, spawned.local_auth_values)}",
                    process=dependency_name,
                    domain=(
                        FailureDomain.ENVIRONMENT
                        if schema_change
                        else (
                            FailureDomain.AGENT
                            if is_repository_source
                            else FailureDomain.INFRASTRUCTURE
                        )
                    ),
                    cause=(
                        FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
                        if schema_change
                        else (
                            FailureCause.AGENT_EXITED_BEFORE_READY
                            if is_agent and is_repository_source
                            else None
                        )
                    ),
                    reason=(
                        None
                        if schema_change
                        else (
                            (
                                FailureReason(
                                    code=ReasonCode.AGENT_CRASHED_ON_START,
                                    owner=RepairOwner.AGENT,
                                )
                                if is_agent
                                else FailureReason(
                                    code=ReasonCode.COMPOSE_DEPENDENCY_EXITED,
                                    owner=RepairOwner.SOURCE,
                                )
                            )
                            if is_repository_source
                            else None
                        )
                    ),
                )
            return False

        combined_timeout = max(probe.timeout_seconds for probe in probes)

        def _probe_timeout_error() -> ProcessRuntimeError:
            exited_source = is_repository_source and _handle_exited(spawned.handle)
            schema_change = _is_world_db_schema_change_failure(
                manifest,
                dependency,
                spawned.handle,
                output_offset=output_offset,
            )
            return ProcessRuntimeError(
                "depends_on",
                "depends_on_timeout",
                f"{dependency_name}: readiness probe did not pass within {combined_timeout}s{given}",
                process=dependency_name,
                domain=(
                    FailureDomain.ENVIRONMENT
                    if schema_change
                    else (
                        FailureDomain.AGENT
                        if exited_source
                        else FailureDomain.INFRASTRUCTURE
                    )
                ),
                cause=(
                    FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
                    if schema_change
                    else (
                        FailureCause.AGENT_NOT_READY_IN_TIME
                        if is_agent and is_repository_source
                        else FailureCause.DEPENDENCY_NOT_READY_IN_TIME
                    )
                ),
                reason=(
                    None
                    if schema_change
                    else (
                        (
                            FailureReason(
                                code=ReasonCode.AGENT_CRASHED_ON_START,
                                owner=RepairOwner.AGENT,
                            )
                            if is_agent
                            else FailureReason(
                                code=ReasonCode.COMPOSE_DEPENDENCY_EXITED,
                                owner=RepairOwner.SOURCE,
                            )
                        )
                        if exited_source
                        else FailureReason(
                            code=ReasonCode.DEPENDS_ON_TIMEOUT,
                            owner=RepairOwner.INFRASTRUCTURE,
                        )
                    )
                ),
            )

        _poll_until(
            probe_ready_or_exited,
            timeout=combined_timeout,
            interval=min(probe.interval_seconds for probe in probes),
            clock=clock,
            sleep=sleep,
            timeout_error=_probe_timeout_error,
        )
        return

    started_check = (
        dependency.started_check if isinstance(dependency, SourceProcess) else None
    )
    if started_check is None:
        return  # neither a readiness probe nor a started_check — ready immediately after spawn.

    if started_check.port:
        # §2b (v1.8): the field only SELECTS the port-probe variant — the dialed port is always
        # the dependency's own allocated one (`port_plan.port_for`, honoring `fixed_port`), never
        # a literal read from the manifest (F4, p5-round1-review). A literal cannot be correct for
        # more than one world, since the formula port differs by `world_index`.
        port = port_plan.port_for(dependency_name, world_index)

        def condition() -> bool:
            return _tcp_probe("localhost", port)
    else:
        marker = started_check.log_marker

        def condition() -> bool:
            return marker in spawned.handle.captured_output()

    def condition_or_exited() -> bool:
        if condition():
            return True
        if not spawned.handle.is_running():
            # A dependency that has already died can never pass its check; waiting out the
            # full timeout only hides the crash. Surface its own output instead: this is the
            # customer's process (`SourceProcess`), so the fault is theirs to read, not infra.
            schema_change = _is_world_db_schema_change_failure(
                manifest,
                dependency,
                spawned.handle,
                output_offset=output_offset,
            )
            raise ProcessRuntimeError(
                "depends_on",
                "spawn_failed",
                f"{dependency_name}: exited before started_check passed{given}"
                f"{_output_tail(spawned.handle, spawned.local_auth_values)}",
                process=dependency_name,
                domain=(
                    FailureDomain.ENVIRONMENT
                    if schema_change
                    else (
                        FailureDomain.AGENT
                        if is_repository_source
                        else FailureDomain.INFRASTRUCTURE
                    )
                ),
                cause=(
                    FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
                    if schema_change
                    else (
                        FailureCause.AGENT_EXITED_BEFORE_READY
                        if is_agent and is_repository_source
                        else None
                    )
                ),
                reason=(
                    None
                    if schema_change
                    else (
                        (
                            FailureReason(
                                code=ReasonCode.AGENT_CRASHED_ON_START,
                                owner=RepairOwner.AGENT,
                            )
                            if is_agent
                            else FailureReason(
                                code=ReasonCode.COMPOSE_DEPENDENCY_EXITED,
                                owner=RepairOwner.SOURCE,
                            )
                        )
                        if is_repository_source
                        else None
                    )
                ),
            )
        return False

    def _started_check_timeout_error() -> ProcessRuntimeError:
        exited = is_repository_source and _handle_exited(spawned.handle)
        schema_change = _is_world_db_schema_change_failure(
            manifest,
            dependency,
            spawned.handle,
            output_offset=output_offset,
        )
        return ProcessRuntimeError(
            "depends_on",
            "depends_on_timeout",
            f"{dependency_name}: started_check did not pass within "
            f"{started_check.timeout_seconds}s{given}"
            f"{_output_tail(spawned.handle, spawned.local_auth_values)}",
            process=dependency_name,
            domain=(
                FailureDomain.ENVIRONMENT
                if schema_change
                else (FailureDomain.AGENT if exited else FailureDomain.INFRASTRUCTURE)
            ),
            cause=(
                FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
                if schema_change
                else (
                    FailureCause.AGENT_NOT_READY_IN_TIME
                    if is_agent and is_repository_source
                    else FailureCause.DEPENDENCY_NOT_READY_IN_TIME
                )
            ),
            reason=(
                None
                if schema_change
                else (
                    (
                        FailureReason(
                            code=ReasonCode.AGENT_CRASHED_ON_START,
                            owner=RepairOwner.AGENT,
                        )
                        if is_agent
                        else FailureReason(
                            code=ReasonCode.COMPOSE_DEPENDENCY_EXITED,
                            owner=RepairOwner.SOURCE,
                        )
                    )
                    if exited
                    else FailureReason(
                        code=ReasonCode.DEPENDS_ON_TIMEOUT,
                        owner=RepairOwner.INFRASTRUCTURE,
                    )
                )
            ),
        )

    _poll_until(
        condition_or_exited,
        timeout=started_check.timeout_seconds,
        interval=0.25,
        clock=clock,
        sleep=sleep,
        timeout_error=_started_check_timeout_error,
    )


_OUTPUT_TAIL_LINES = 40
_OUTPUT_TAIL_CHARS = 1500
_INLINE_BASE64_DATA_URL_RE = re.compile(
    r"(data:[A-Za-z0-9.+/-]+(?:;[A-Za-z0-9.=+-]+)*;base64,)([A-Za-z0-9+/=_-]{120,})"
)


def _compact_inline_data_urls(text: str) -> str:
    """Replace large base64 data: URLs in stack frames so real error messages survive tail slicing."""
    return _INLINE_BASE64_DATA_URL_RE.sub(
        lambda match: f"{match.group(1)}<omitted {len(match.group(2))} base64 chars>",
        text,
    )


def _output_tail(handle: SpawnedProcess, secret_values=None) -> str:
    """The dependency's last output lines, formatted as a message suffix (empty when silent)."""
    from fi._diagnostics import sanitize_diagnostic

    output = handle.captured_output()
    lines = (
        sanitize_diagnostic(output, secret_values, limit=len(output))
        if secret_values
        else output
    ).splitlines()[-_OUTPUT_TAIL_LINES:]
    tail = "\n".join(
        _compact_inline_data_urls(line.rstrip()) for line in lines if line.strip()
    )
    if not tail:
        return "; process wrote no output"
    if len(tail) > _OUTPUT_TAIL_CHARS:
        tail = "…" + tail[-_OUTPUT_TAIL_CHARS:]
    return "; last output:\n" + tail


def _topological_order(manifest: EnvironmentBundleV2) -> list[str]:
    """Dependencies before dependents. `preflight_bundle` (`_verify_depends_on`) already rejects
    cycles and unknown names before this ever runs, so a DAG is assumed here, not re-verified."""
    graph = {process.name: list(process.depends_on) for process in manifest.processes}
    order: list[str] = []
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        for dependency_name in graph[name]:
            visit(dependency_name)
        order.append(name)

    ordered_names = [
        process.name
        for process in manifest.processes
        if not (
            isinstance(process, SourceProcess) and process.user is ProcessUser.SVC_AGENT
        )
    ] + [
        process.name
        for process in manifest.processes
        if isinstance(process, SourceProcess) and process.user is ProcessUser.SVC_AGENT
    ]
    for name in ordered_names:
        visit(name)
    return order


# --- §2c/§5 store command seams -----------------------------------------------------------------
#
# One injectable seam per engine, mirroring `ProcessRunner`/`CapabilityProber`: real production
# code talks to the actual store, a test hands in a spy. `SqlRunner` alone carries the "SQL spy"
# tests assert TEMPLATE/DROP/CREATE/sentinel statements against — postgres is the only engine
# `no_sql_store` (§2e item 6) guarantees, so it is the only one whose statement-level shape this
# module commits to; redis/rabbitmq get the same command-injection treatment but a plainer one
# (`argv`, not a statement AST), matching how much less this contract pins about them (§2c: seeded
# "only if the repo ships seed state for them").


class SqlRunner(Protocol):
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
    ) -> list[tuple[Any, ...]]: ...


def default_sql_runner(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    dbname: str,
    statement: str,
    read_only: bool = False,
) -> list[tuple[Any, ...]]:
    """psycopg-backed, import-guarded like `_probe_postgres` — never exercised in this module's
    own test lane (no real postgres here), always injected by a test's SQL spy instead.

    N8, p6-review-r2 (MAJOR): `read_only`, when set, puts the session into a read-only default
    transaction mode before running `statement` — the ONLY thing that made `sentinel.query` (and
    the baseline row-count reads it shares this code path with) different from an arbitrary write
    was convention: it runs as `harness`, the role `initdb -U harness` makes the postgres
    SUPERUSER, over a plain autocommit session, executing customer-authored content from an
    untrusted repo verbatim. `world-handle-interface.md` v3.4's own `query()` runs on a `SET
    TRANSACTION READ ONLY` connection and calls that "the guard" — this is the provisioner's side
    of the same guard, for every call site that is supposed to be a read (`_call_sql`'s own
    `read_only=True` callers).
    """
    import psycopg  # type: ignore[import-not-found]

    with psycopg.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname=dbname,
        autocommit=True,
        # The harness's own statements: nothing in `public` stands in for the system's code (`PINNED_SEARCH_PATH`).
        options=PINNED_SEARCH_PATH,
    ) as connection:
        if read_only:
            connection.execute("SET default_transaction_read_only = on")
        cursor = connection.execute(statement)
        try:
            return cursor.fetchall()
        except psycopg.ProgrammingError:
            return []  # a DDL/utility statement (CREATE DATABASE, ALTER DATABASE, ...) has no rows.


class RedisCommandRunner(Protocol):
    def __call__(self, *, host: str, port: int, command: Sequence[str]) -> Any: ...


def default_redis_command_runner(
    *, host: str, port: int, command: Sequence[str]
) -> Any:
    import redis  # type: ignore[import-not-found]

    client = redis.Redis(host=host, port=port)
    try:
        return client.execute_command(*command)
    finally:
        client.close()


class RabbitmqQueueInspector(Protocol):
    def __call__(
        self, *, host: str, port: int, credentials: EngineCredentials, queue: str
    ) -> int: ...


class RabbitmqQueueDeclarer(Protocol):
    def __call__(
        self,
        *,
        host: str,
        port: int,
        credentials: EngineCredentials,
        queue: str,
        message: str,
    ) -> None: ...


class RabbitmqQueueDeleter(Protocol):
    """Q10, p6-review-r3: no remaining caller — N15 (p6-review-r2) moved canary cleanup to the
    reset-from-baseline path this seam predates. Retained deliberately (constructor param,
    `SpawnContext` field) as the explicit-delete seam a future canary strategy may still want,
    rather than ripped out and re-added from scratch."""

    def __call__(
        self,
        *,
        host: str,
        port: int,
        credentials: EngineCredentials,
        queue: str,
    ) -> None: ...


# --- B5, p6-review-r1: typed failures at the store-command seams -----------------------------
#
# Every call below runs AFTER the store's own readiness has already been established (B4's wait,
# or an already-running job-shared engine) — a driver exception here is the store rejecting or
# erroring on the provisioner's OWN statement, never a connection race, so it is §2f's
# `store_statement_failed` (infrastructure, retryable — v1.10), never `depends_on_timeout` (that
# code belongs to the readiness WAIT itself, which `default_capability_prober` already degrades
# to a bool instead of raising) and never `seed_failed` (reserved for the customer's own
# migration/seed CONTENT, applied through `sync_run`'s exit code, not through these seams at
# all). One wrapper per seam, matching the existing one-Protocol-per-engine-concern split.


def _call_sql(
    sql_runner: SqlRunner,
    *,
    stage: str,
    process_name: str,
    host: str,
    port: int,
    user: str,
    password: str,
    dbname: str,
    statement: str,
    read_only: bool = False,
) -> list[tuple[Any, ...]]:
    try:
        return sql_runner(
            host=host,
            port=port,
            user=user,
            password=password,
            dbname=dbname,
            statement=statement,
            read_only=read_only,
        )
    except Exception as exc:
        raise ProcessRuntimeError(
            stage,
            "store_statement_failed",
            f"{process_name}: store rejected a provisioner-issued statement: {exc}",
            process=process_name,
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc


def _call_redis(
    redis_runner: RedisCommandRunner,
    *,
    stage: str,
    process_name: str,
    host: str,
    port: int,
    command: Sequence[str],
) -> Any:
    try:
        return redis_runner(host=host, port=port, command=command)
    except Exception as exc:
        raise ProcessRuntimeError(
            stage,
            "store_statement_failed",
            f"{process_name}: store rejected a provisioner-issued command: {exc}",
            process=process_name,
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc


def _call_rabbitmq(
    rabbitmq_inspector: RabbitmqQueueInspector,
    *,
    stage: str,
    process_name: str,
    host: str,
    port: int,
    credentials: EngineCredentials,
    queue: str,
) -> int:
    try:
        return rabbitmq_inspector(
            host=host, port=port, credentials=credentials, queue=queue
        )
    except Exception as exc:
        raise ProcessRuntimeError(
            stage,
            "store_statement_failed",
            f"{process_name}: store rejected a provisioner-issued queue inspection: {exc}",
            process=process_name,
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc


_RABBITMQ_DEPTH_READ_ATTEMPTS = 3
_RABBITMQ_DEPTH_READ_INTERVAL_SECONDS = 0.05


def _call_rabbitmq_with_retry(
    rabbitmq_inspector: RabbitmqQueueInspector,
    *,
    stage: str,
    process_name: str,
    host: str,
    port: int,
    credentials: EngineCredentials,
    queue: str,
    accept: Callable[[int], bool],
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """N15, p6-review-r2 (MINOR): the management API's `messages` field is fed by the node's own
    stats collector (`collect_statistics_interval`, default 5000ms) — a depth read immediately
    after a publish/reset can report a stale value in EITHER direction: 0 when a message really
    is there (the direction that falsely PASSES an isolation check), or a leftover count when it
    really is gone (the direction that falsely FAILS an `expected_depth` sentinel). `accept` is
    the caller's own success predicate; retried a bounded few times before settling for whatever
    the last read reported, so a genuinely wrong result is never masked by retrying forever — only
    the collector's known lag window is absorbed.
    """
    depth = 0
    for attempt in range(_RABBITMQ_DEPTH_READ_ATTEMPTS):
        depth = _call_rabbitmq(
            rabbitmq_inspector,
            stage=stage,
            process_name=process_name,
            host=host,
            port=port,
            credentials=credentials,
            queue=queue,
        )
        if accept(depth):
            return depth
        if attempt < _RABBITMQ_DEPTH_READ_ATTEMPTS - 1:
            sleep(_RABBITMQ_DEPTH_READ_INTERVAL_SECONDS)
    return depth


def _call_rabbitmq_action(
    fn: Callable[..., None],
    *,
    stage: str,
    process_name: str,
    action: str,
    **kwargs: Any,
) -> None:
    """Same B5 typing as `_call_rabbitmq`, for the write-side canary declare/publish call
    `_run_canary_probe` makes through `context.rabbitmq_declare` — the m8 canary's OWN statement
    against a store that has already passed readiness, exactly the class of call B5 covers. (Q10,
    p6-review-r3: `context.rabbitmq_delete` is no longer one of these — N15 moved canary cleanup
    to the reset-from-baseline path; the seam itself is kept, see `RabbitmqQueueDeleter`.)"""
    try:
        fn(**kwargs)
    except Exception as exc:
        raise ProcessRuntimeError(
            stage,
            "store_statement_failed",
            f"{process_name}: store rejected the provisioner's canary {action}: {exc}",
            process=process_name,
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc


def _rabbitmq_management_port(amqp_port: int) -> int:
    """§2b's catalog/port formula fixes only the AMQP listener port; the management HTTP API
    (needed to seed via `rabbitmqadmin` and to read queue depth for a sentinel) has no formula of
    its own. A fixed `+10000` offset is a defensible, deterministic V1 default — `14000..14099` /
    `15000..15799` (§2b) shifted by it lands at `24000..24099` / `25000..25799`, outside every
    band this contract reserves, so it can never alias a different process's allocated port. Same
    provisioner-internal status as `postgres_daemon_argv` et al.: swappable, never fixed by the
    contract, never exercised against a real broker in this module's own test lane.
    """
    return amqp_port + 10000


def _rabbitmq_auth_header(credentials: EngineCredentials) -> str:
    credential_bytes = f"{credentials.username}:{credentials.password}".encode("utf-8")
    return "Basic " + base64.b64encode(credential_bytes).decode()


def default_rabbitmq_queue_inspector(
    *, host: str, port: int, credentials: EngineCredentials, queue: str
) -> int:
    management_port = _rabbitmq_management_port(port)
    url = f"http://{host}:{management_port}/api/queues/%2F/{urlquote(queue, safe='')}"
    request = urllib.request.Request(url)
    request.add_header("Authorization", _rabbitmq_auth_header(credentials))
    try:
        with urllib.request.urlopen(request, timeout=5.0) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            # m8, p6-review-r1: a nonexistent queue is what "empty"/"absent" LOOKS like at this
            # endpoint — the management API's own way of saying so is a 404, not an error the
            # conformance gate's "never raises" promise should have to survive by accident.
            return 0
        raise
    return int(payload.get("messages", 0))


def default_rabbitmq_queue_declare_and_publish(
    *,
    host: str,
    port: int,
    credentials: EngineCredentials,
    queue: str,
    message: str,
) -> None:
    """m8, p6-review-r1: the conformance canary previously only ever INSPECTED a rabbitmq queue —
    since nothing ever created one, world 1's "is it visible" check compared against a queue that
    never existed anywhere, a vacuous pass. Declares the reserved canary queue in world 0 for
    real via the management API (never AMQP directly — same HTTP-only seam as every other
    rabbitmq call this module makes) and publishes one message into it, so world 1's read is
    checking something that could actually leak.
    """
    management_port = _rabbitmq_management_port(port)
    auth = _rabbitmq_auth_header(credentials)

    declare_url = (
        f"http://{host}:{management_port}/api/queues/%2F/{urlquote(queue, safe='')}"
    )
    declare_request = urllib.request.Request(
        declare_url,
        data=json.dumps({"durable": False, "auto_delete": True}).encode("utf-8"),
        method="PUT",
    )
    declare_request.add_header("Content-Type", "application/json")
    declare_request.add_header("Authorization", auth)
    with urllib.request.urlopen(declare_request, timeout=5.0):
        pass

    # The default exchange's routing key IS the queue name — the standard way the management
    # API's own `publish` endpoint targets a specific queue without declaring a binding first.
    publish_url = (
        f"http://{host}:{management_port}/api/exchanges/%2F/amq.default/publish"
    )
    publish_request = urllib.request.Request(
        publish_url,
        data=json.dumps(
            {
                "properties": {},
                "routing_key": queue,
                "payload": message,
                "payload_encoding": "string",
            }
        ).encode("utf-8"),
        method="POST",
    )
    publish_request.add_header("Content-Type", "application/json")
    publish_request.add_header("Authorization", auth)
    with urllib.request.urlopen(publish_request, timeout=5.0):
        pass


def default_rabbitmq_queue_delete(
    *,
    host: str,
    port: int,
    credentials: EngineCredentials,
    queue: str,
) -> None:
    """Cleanup half of the canary (m8) — best-effort: a 404 means it is already gone (e.g. the
    world-0 reset that runs right after already wiped it, since `datadir_copy` is rabbitmq's only
    legal strategy), which is the desired end state, not a failure."""
    management_port = _rabbitmq_management_port(port)
    url = f"http://{host}:{management_port}/api/queues/%2F/{urlquote(queue, safe='')}"
    request = urllib.request.Request(url, method="DELETE")
    request.add_header("Authorization", _rabbitmq_auth_header(credentials))
    try:
        with urllib.request.urlopen(request, timeout=5.0):
            pass
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise


class RabbitmqDefinitionsImporter(Protocol):
    def __call__(
        self,
        *,
        host: str,
        port: int,
        credentials: EngineCredentials,
        file: Path,
    ) -> None: ...


def default_rabbitmq_definitions_importer(
    *,
    host: str,
    port: int,
    credentials: EngineCredentials,
    file: Path,
) -> None:
    """N17, p6-review-r2 (MINOR): `rabbitmqadmin import <file>` used to require the
    `rabbitmqadmin` binary specifically — served BY the management plugin at runtime (fetched
    from the running node's own web UI), never installed by the `rabbitmq-server` package itself,
    and not in §0's guaranteed-binary list (`python`, `node`, `git`, `ffmpeg`, plus the §2b engine
    catalog). `rabbitmqadmin import` is documented as a thin wrapper over exactly this endpoint
    (`POST /api/definitions`) — the same management HTTP API this module already talks to for
    every other rabbitmq call (`default_rabbitmq_queue_inspector` et al.), so seeding no longer
    depends on a binary the snapshot might not ship at all.
    """
    management_port = _rabbitmq_management_port(port)
    url = f"http://{host}:{management_port}/api/definitions"
    request = urllib.request.Request(url, data=file.read_bytes(), method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", _rabbitmq_auth_header(credentials))
    with urllib.request.urlopen(request, timeout=10.0):
        pass


# --- §2c seed application -------------------------------------------------------------------


def postgres_seed_argv(*, port: int, dbname: str, user: str, file: Path) -> list[str]:
    return [
        "psql",
        "-h",
        "localhost",
        "-p",
        str(port),
        "-U",
        user,
        "-d",
        dbname,
        "-v",
        "ON_ERROR_STOP=1",
        # No psqlrc of whoever runs it.
        "-X",
        "-f",
        str(file),
    ]


def postgres_seed_env(credentials: EngineCredentials) -> dict[str, str]:
    return {"PGPASSWORD": credentials.password}


def redis_seed_argv(*, port: int) -> list[str]:
    """No `-f`/script flag exists on `redis-cli`; a seed file is plain commands, one per line,
    fed over stdin — the documented way `redis-cli` accepts a batch of ordinary commands (as
    opposed to `--pipe`, which expects pre-encoded RESP, not this module's business to generate).
    """
    return ["redis-cli", "-h", "localhost", "-p", str(port)]


def apply_postgres_sqlite_world(
    file: Path,
    *,
    port: int,
    dbname: str,
    credentials: EngineCredentials,
    source_digest: str,
    artifact_root: Path | None = None,
) -> None:
    """Inspect the migrated database, import legacy rows semantically, and bind inserts."""

    try:
        import psycopg
    except (
        ImportError
    ) as exc:  # pragma: no cover - snapshot dependency is tested at build time.
        raise RuntimeError("generic_pipeline_dependency_missing: psycopg") from exc

    from .compile.postgres import PostgresCompileError, apply_postgres, compile_postgres
    from .diagnostic_adapters.postgres import diagnose_postgres_error
    from .diagnostic_adapters.world_ir import diagnose_world_ir_error
    from .source_schema.postgres import inspect_postgres
    from .world_import.sqlite import SQLiteWorldImportError, import_sqlite_world
    from .world_ir import WorldIRValidationError

    # Bundle provenance intentionally stores the hexadecimal source fingerprint without an
    # algorithm prefix, while the canonical SourceModel requires an algorithm-qualified digest.
    # Normalize at this adapter boundary; otherwise every hosted generic world fails SourceModel
    # validation before its rows are even inspected.
    canonical_source_digest = (
        source_digest
        if source_digest.startswith("sha256:")
        else f"sha256:{source_digest}"
    )
    uri = f"file:{file.resolve()}?mode=ro"
    with psycopg.connect(
        host="localhost",
        port=port,
        user=credentials.username,
        password=credentials.password,
        dbname=dbname,
        autocommit=True,
        options=PINNED_SEARCH_PATH,
    ) as postgres:
        source = _inspect_and_compose_seed_source_model(
            postgres,
            inspect_postgres=inspect_postgres,
            source_digest=canonical_source_digest,
            seed_file=file,
            artifact_root=artifact_root,
        )
        if artifact_root is not None:
            from .certification import GenericHarnessArtifactStore

            artifacts = GenericHarnessArtifactStore(artifact_root)
        unsupported = _unsupported_source_diagnostics(source)
        if unsupported:
            raise GenericWorldSeedError(unsupported)
        try:
            with sqlite3.connect(uri, uri=True) as sqlite:
                imported = import_sqlite_world(sqlite, source, validate=False)
            if artifact_root is not None:
                artifacts.write_source_model(source)
                artifacts.write_world_ir(imported.world)
            compiled = compile_postgres(source, imported.world, reconcile_existing=True)
        except SQLiteWorldImportError as error:
            normalized_code = {
                "array_value_invalid": "array_shape_mismatch",
                "unknown_table": "unknown_table",
                "unknown_column": "unknown_column",
            }.get(error.code, "value_shape_mismatch")
            # Only structural types/reasons cross this boundary. Authored SQLite values must
            # never enter diagnostics, but hiding the conversion reason also prevents the
            # authoring loop from repairing an otherwise understandable schema mismatch.
            safe_reason = (
                error.code
                if re.fullmatch(r"[a-z][a-z0-9_]*", error.code)
                else "value_conversion_failed"
            )
            expected_type = (
                error.logical_type.value
                if error.logical_type is not None
                else "unknown"
            )
            sqlite_type = (
                error.sqlite_type
                if error.sqlite_type in {"str", "int", "float", "bytes", "NoneType"}
                else "unknown"
            )
            raise GenericWorldSeedError(
                (
                    HarnessDiagnostic.create(
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                        component="world_import",
                        code=normalized_code,
                        message=(
                            "legacy world value could not be normalized: "
                            f"reason={safe_reason},expected={expected_type},"
                            f"sqlite_type={sqlite_type}"
                        ),
                        location=DiagnosticLocation(
                            table=error.table, column=error.column
                        ),
                        evidence_refs=(
                            "artifact://world-ir",
                            "artifact://source-model",
                        ),
                    ),
                )
            ) from error
        except WorldIRValidationError as error:
            raise GenericWorldSeedError(diagnose_world_ir_error(error)) from error
        except PostgresCompileError as error:
            raise GenericWorldSeedError(
                (
                    HarnessDiagnostic.create(
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                        component="postgres_compiler",
                        code=error.code,
                        message=error.message,
                        evidence_refs=(
                            "artifact://world-ir",
                            "artifact://source-model",
                        ),
                    ),
                )
            ) from error
        try:
            apply_postgres(postgres, compiled)
        except Exception as error:
            raise GenericWorldSeedError(
                (
                    diagnose_postgres_error(
                        error,
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                        component="postgres_seed",
                        evidence_refs=(
                            "artifact://world-ir",
                            "artifact://source-model",
                        ),
                    ),
                )
            ) from error
        if artifact_root is not None:
            # Persist the canonical models, in the private artifact store, only after PostgreSQL
            # accepted the compiled program. The final secret-free certificate is assembled by
            # runtime validation after every scenario setup/ready check has also passed.
            from .certification import GenericHarnessArtifactStore

            artifacts = GenericHarnessArtifactStore(artifact_root)
            artifacts.write_source_model(source)
            artifacts.write_world_ir(imported.world)


def _compose_seed_source_model(source, seed_file: Path, artifact_root: Path | None):
    """Reconcile bundled code facts with the independently inspected live schema."""
    from .certification import GenericHarnessArtifactStore
    from .source_discovery import compose_source_models

    # Bundled metadata is part of the preflight-verified manifest. Prefer it in both
    # validation and execution so an external authoring directory cannot change
    # the meaning of otherwise identical bundle bytes.
    roots = [seed_file.parent]
    if artifact_root is not None and artifact_root != seed_file.parent:
        roots.append(artifact_root)
    for root in roots:
        path = root / GenericHarnessArtifactStore.SOURCE_MODEL
        if path.is_symlink():
            raise ValueError("seed_source_model_symlink")
        if path.is_file():
            try:
                # The harness's own tables come from the build's record, whatever this harness adds.
                return compose_source_models(
                    GenericHarnessArtifactStore(root).read_source_model(),
                    source.without_harness_tables(),
                )
            except ValueError as error:
                # Code facts recorded for other source than the schema running here.
                code, _, name = str(error).partition(": ")
                raise GenericWorldSeedError(
                    (
                        HarnessDiagnostic.create(
                            stage=HarnessStage.VALIDATING_ENVIRONMENT,
                            component="source_model",
                            code=(
                                code
                                if code == "source_model_digest_conflict"
                                else "source_model_conflict"
                            ),
                            message=f"bundled source model conflicts with the live schema: {code}",
                            location=(
                                DiagnosticLocation(table=name)
                                if code == "source_model_tables_conflict"
                                else None
                            ),
                            evidence_refs=("artifact://source-model",),
                        ),
                    )
                ) from error
    return source


def _has_source_model_conflict(error: GenericWorldSeedError) -> bool:
    return any(item.code == "source_model_conflict" for item in error.diagnostics)


def _has_fingerprint_mismatch(error: Exception) -> bool:
    issues = getattr(error, "issues", ())
    return any(
        getattr(issue, "code", None) == "source_model_fingerprint_mismatch"
        for issue in issues
    )


def _inspect_and_compose_seed_source_model(
    postgres: Any,
    *,
    inspect_postgres: Callable[..., Any],
    source_digest: str,
    seed_file: Path,
    artifact_root: Path | None,
):
    """Inspect and compose the live schema, retrying once with legacy schema visibility.

    Environments recorded before ``PINNED_SEARCH_PATH`` stored PostgreSQL defaults,
    enums, and check constraints without a ``public.`` prefix. Retry once with
    ``include_schema_in_search_path=True`` when composition hits ``source_model_conflict``,
    keeping the pinned error when the schema genuinely drifted.
    """
    source = inspect_postgres(postgres, source_digest=source_digest)
    try:
        return _compose_seed_source_model(source, seed_file, artifact_root)
    except GenericWorldSeedError as first_error:
        if not _has_source_model_conflict(first_error):
            raise
        try:
            legacy = inspect_postgres(
                postgres,
                source_digest=source_digest,
                include_schema_in_search_path=True,
            )
            return _compose_seed_source_model(legacy, seed_file, artifact_root)
        except GenericWorldSeedError:
            raise first_error from None


def _unsupported_source_diagnostics(source) -> tuple[HarnessDiagnostic, ...]:
    return tuple(
        HarnessDiagnostic.create(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            component=item.component,
            code="unsupported_source_construct",
            message=f"unsupported source construct: {item.code}",
            location=DiagnosticLocation(source_path=item.location)
            if item.location
            else None,
            evidence_refs=("artifact://source-model",),
        )
        for item in source.unsupported
    )


def apply_postgres_world_ir(
    file: Path,
    *,
    port: int,
    dbname: str,
    credentials: EngineCredentials,
    source_digest: str,
    artifact_root: Path | None = None,
) -> None:
    """Validate and apply canonical World IR against the live source-owned PostgreSQL schema."""

    try:
        import psycopg
    except (
        ImportError
    ) as exc:  # pragma: no cover - snapshot dependency is tested at build time.
        raise RuntimeError("generic_pipeline_dependency_missing: psycopg") from exc

    from .certification import GenericHarnessArtifactStore
    from .compile.postgres import PostgresCompileError, apply_postgres, compile_postgres
    from .diagnostic_adapters.postgres import diagnose_postgres_error
    from .diagnostic_adapters.world_ir import diagnose_world_ir_error
    from .source_schema.postgres import inspect_postgres
    from .world_ir import WorldIR, WorldIRValidationError

    canonical_source_digest = (
        source_digest
        if source_digest.startswith("sha256:")
        else f"sha256:{source_digest}"
    )
    try:
        world = WorldIR.model_validate_json(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise GenericWorldSeedError(
            (
                HarnessDiagnostic.create(
                    stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    component="world_ir",
                    code="world_ir_artifact_invalid",
                    message="canonical World IR artifact is invalid",
                    evidence_refs=("artifact://world-ir",),
                ),
            )
        ) from error

    with psycopg.connect(
        host="localhost",
        port=port,
        user=credentials.username,
        password=credentials.password,
        dbname=dbname,
        autocommit=True,
        options=PINNED_SEARCH_PATH,
    ) as postgres:
        artifacts = (
            GenericHarnessArtifactStore(artifact_root)
            if artifact_root is not None
            else None
        )

        def _prepare(include_schema_in_search_path: bool):
            inspected = (
                inspect_postgres(
                    postgres,
                    source_digest=canonical_source_digest,
                    include_schema_in_search_path=True,
                )
                if include_schema_in_search_path
                else inspect_postgres(postgres, source_digest=canonical_source_digest)
            )
            composed = _compose_seed_source_model(inspected, file, artifact_root)
            unsupported = _unsupported_source_diagnostics(composed)
            if unsupported:
                raise GenericWorldSeedError(unsupported)
            return composed

        def _wrap_compile_error(error: PostgresCompileError) -> GenericWorldSeedError:
            return GenericWorldSeedError(
                (
                    HarnessDiagnostic.create(
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                        component="postgres_compiler",
                        code=error.code,
                        message=error.message,
                        evidence_refs=(
                            "artifact://world-ir",
                            "artifact://source-model",
                        ),
                    ),
                )
            )

        def _write_artifacts(candidate) -> None:
            if artifacts is not None and candidate is not None:
                artifacts.write_source_model(candidate)
                artifacts.write_world_ir(world)

        def _retry_legacy(
            *,
            on_unresolved: Callable[[], None],
        ):
            try:
                legacy_source = _prepare(True)
            except GenericWorldSeedError:
                on_unresolved()
                raise
            try:
                return legacy_source, compile_postgres(
                    legacy_source, world, reconcile_existing=True
                )
            except WorldIRValidationError as legacy_error:
                if _has_fingerprint_mismatch(legacy_error):
                    on_unresolved()
                    raise
                _write_artifacts(legacy_source)
                raise GenericWorldSeedError(
                    diagnose_world_ir_error(legacy_error)
                ) from legacy_error
            except PostgresCompileError as legacy_error:
                _write_artifacts(legacy_source)
                raise _wrap_compile_error(legacy_error) from legacy_error

        source = None
        compiled = None
        try:
            source = _prepare(False)
            compiled = compile_postgres(source, world, reconcile_existing=True)
        except GenericWorldSeedError as first_error:
            if not _has_source_model_conflict(first_error):
                raise

            def _raise_first_conflict() -> None:
                raise first_error from None

            source, compiled = _retry_legacy(on_unresolved=_raise_first_conflict)
        except WorldIRValidationError as first_error:
            if _has_fingerprint_mismatch(first_error):

                def _raise_first_validation() -> None:
                    _write_artifacts(source)
                    raise GenericWorldSeedError(
                        diagnose_world_ir_error(first_error)
                    ) from first_error

                source, compiled = _retry_legacy(on_unresolved=_raise_first_validation)
            else:
                _write_artifacts(source)
                raise GenericWorldSeedError(
                    diagnose_world_ir_error(first_error)
                ) from first_error
        except PostgresCompileError as error:
            _write_artifacts(source)
            raise _wrap_compile_error(error) from error
        _write_artifacts(source)
        try:
            apply_postgres(postgres, compiled)
        except Exception as error:
            raise GenericWorldSeedError(
                (
                    diagnose_postgres_error(
                        error,
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                        component="postgres_seed",
                        evidence_refs=(
                            "artifact://world-ir",
                            "artifact://source-model",
                        ),
                    ),
                )
            ) from error
        _write_artifacts(source)


class GenericWorldSeedError(ValueError):
    """Structured semantic seed rejection; never contains authored values."""

    def __init__(self, diagnostics: tuple[HarnessDiagnostic, ...]) -> None:
        self.diagnostics = diagnostics
        summary = ", ".join(sorted({item.code for item in diagnostics}))
        super().__init__(f"generic_world_invalid: {summary}")


def apply_seed_file(
    engine: ManagedEngine,
    file: Path,
    *,
    port: int,
    dbname: str,
    credentials: EngineCredentials | None,
    process_name: str,
    sync_run: Callable[..., subprocess.CompletedProcess],
    user: int | None = None,
    group: int | None = None,
    rabbitmq_import: RabbitmqDefinitionsImporter = default_rabbitmq_definitions_importer,
    source_digest: str | None = None,
    generic_artifact_root: Path | None = None,
) -> None:
    """Applies one migration/seed file, per §2c: "applied in listed order." `postgres` shells out
    to a psql-style command (`-f`, so a large schema file streams rather than loading into this
    process); `redis`/`rabbitmq` use their own bulk-load mechanisms — three small per-engine
    branches, mirroring `postgres_daemon_argv` et al.'s split, so a fourth catalog engine needs
    only one new branch here, never a rewrite of the caller. `sync_run` is `SpawnContext.sync_run`
    (or a test's fake) — the same "run one synchronous step, check its exit code" seam
    `build_process_tree`'s build steps and `spawn_managed_process`'s postgres bootstrap already
    use. Raises on the first failing file (`ProcessRuntimeError`, stage="seed"), never partially
    proceeds silently past one — same rule `build_process_tree` holds for `build_commands`.

    B2, p6-review-r1: `user`/`group` are the store's OWN declared spawn identity (`svc-data`),
    never left to default to the provisioner's own uid — `psql -f` honors backslash meta-commands
    (`\\!`, `\\copy ... program`), so a migration/seed file is a customer-authored-content
    execution path exactly like `build_commands`, which already drops privilege the same way.
    """
    if engine is ManagedEngine.POSTGRES:
        if credentials is None:
            raise ProcessRuntimeError(
                "seed",
                "internal_missing_credentials",
                "postgres requires generated credentials to seed",
                process=process_name,
            )
        if file.name == "world-ir.json":
            if source_digest is None:
                raise ProcessRuntimeError(
                    "seed",
                    "internal_source_digest_missing",
                    "generic PostgreSQL World IR requires source provenance",
                    process=process_name,
                )
            try:
                world_kwargs = {
                    "port": port,
                    "dbname": dbname,
                    "credentials": credentials,
                    "source_digest": source_digest,
                }
                if generic_artifact_root is not None:
                    world_kwargs["artifact_root"] = generic_artifact_root
                apply_postgres_world_ir(file, **world_kwargs)
            except Exception as exc:
                diagnostics = tuple(getattr(exc, "diagnostics", ()))
                # The terminal receipt must remain secret-safe, but hiding every compiler
                # diagnostic made a failed canonical seed impossible to diagnose after the
                # sandbox was deleted. Diagnostic codes are closed, value-free identifiers.
                summary = ", ".join(sorted({item.code for item in diagnostics}))
                raise ProcessRuntimeError(
                    "seed",
                    "seed_failed",
                    "canonical World IR could not be compiled or applied"
                    + (f": {summary}" if summary else ""),
                    process=process_name,
                    domain=FailureDomain.ENVIRONMENT,
                    diagnostics=diagnostics,
                ) from exc
            return
        if file.suffix.lower() == ".sqlite":
            if source_digest is None:
                raise ProcessRuntimeError(
                    "seed",
                    "internal_source_digest_missing",
                    "generic PostgreSQL world import requires source provenance",
                    process=process_name,
                )
            try:
                world_kwargs = {
                    "port": port,
                    "dbname": dbname,
                    "credentials": credentials,
                    "source_digest": source_digest,
                }
                if generic_artifact_root is not None:
                    world_kwargs["artifact_root"] = generic_artifact_root
                apply_postgres_sqlite_world(file, **world_kwargs)
            except Exception as exc:
                code = str(getattr(exc, "code", "generic_world_import_failed"))
                diagnostics = tuple(getattr(exc, "diagnostics", ()))
                if not diagnostics:
                    # A failure outside the source-model/import/compiler adapters (for
                    # example catalogue connection/inspection) used to collapse to an
                    # unactionable generic message.  Preserve only its structural class;
                    # never persist the exception text, which can contain DSNs or values.
                    diagnostics = (
                        HarnessDiagnostic.create(
                            stage=HarnessStage.VALIDATING_ENVIRONMENT,
                            component="world_import_runtime",
                            code="world_import_runtime_error",
                            message=(
                                "semantic world import failed outside a typed adapter: "
                                f"{type(exc).__name__}"
                            ),
                            location=DiagnosticLocation(process=type(exc).__name__),
                            evidence_refs=(
                                "artifact://world-ir",
                                "artifact://source-model",
                            ),
                        ),
                    )
                structural = []
                for diagnostic in diagnostics:
                    location = diagnostic.location
                    parts = [
                        value
                        for value in (
                            getattr(location, "table", None),
                            getattr(location, "column", None),
                            getattr(location, "constraint", None),
                            getattr(location, "process", None),
                            getattr(location, "tool", None),
                        )
                        if value
                    ]
                    item = diagnostic.code + (f" at {'.'.join(parts)}" if parts else "")
                    if diagnostic.component == "world_import":
                        detail = diagnostic.redacted_message.removeprefix(
                            "legacy world value could not be normalized: "
                        )
                        if re.fullmatch(
                            r"reason=[a-z][a-z0-9_]*,expected=[a-z][a-z0-9_]*,"
                            r"sqlite_type=[A-Za-z][A-Za-z0-9_]*",
                            detail,
                        ):
                            item += f" ({detail})"
                    structural.append(item)
                summary = (
                    ": " + ", ".join(sorted(set(structural))) if structural else ""
                )
                raise ProcessRuntimeError(
                    "seed",
                    "seed_failed",
                    f"{code}: semantic world import failed{summary}",
                    process=process_name,
                    domain=FailureDomain.ENVIRONMENT,
                    diagnostics=diagnostics,
                ) from exc
            return
        argv = postgres_seed_argv(
            port=port, dbname=dbname, user=credentials.username, file=file
        )
        # F12's own rule (§2b's closed env list), reapplied here: `env=` fully REPLACES a child's
        # environment rather than extending the caller's — passing just `{"PGPASSWORD": ...}`
        # would drop `PATH` entirely, and `psql` living anywhere outside `subprocess`'s POSIX
        # fallback path (`/bin:/usr/bin`) — a homebrew or venv install, commonly — would silently
        # fail to exec.
        env = {**_allowlisted_ambient_env(os.environ), **postgres_seed_env(credentials)}
        result = sync_run(
            argv, capture_output=True, text=True, env=env, user=user, group=group
        )
    elif engine is ManagedEngine.REDIS:
        argv = redis_seed_argv(port=port)
        result = sync_run(
            argv,
            capture_output=True,
            text=True,
            input=file.read_text(encoding="utf-8"),
            user=user,
            group=group,
        )
    elif engine is ManagedEngine.RABBITMQ:
        if credentials is None:
            raise ProcessRuntimeError(
                "seed",
                "internal_missing_credentials",
                "rabbitmq requires generated credentials to seed",
                process=process_name,
            )
        # N17, p6-review-r2: seeded over the management HTTP API directly, never through a
        # subprocess/`sync_run` — no `rabbitmqadmin` binary dependency (`user`/`group` are moot
        # here for the same reason: an HTTP call has no OS-level identity to drop).
        try:
            rabbitmq_import(
                host="localhost", port=port, credentials=credentials, file=file
            )
        except Exception as exc:
            raise ProcessRuntimeError(
                "seed",
                "seed_failed",
                f"{file}: {exc}",
                process=process_name,
                domain=FailureDomain.ENVIRONMENT,
            ) from exc
        return
    else:  # pragma: no cover - ManagedEngine is closed; unreachable past the model layer.
        raise ProcessRuntimeError(
            "seed",
            "seed_failed",
            f"unknown engine {engine!r}",
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        )
    if result.returncode != 0:
        # Tails of both streams: psql's ERROR can land on either.
        said = "\n".join(
            part
            for part in (
                (result.stderr or "").strip()[-1500:],
                (result.stdout or "").strip()[-1500:],
            )
            if part
        )
        raise ProcessRuntimeError(
            "seed",
            "seed_failed",
            f"{file}: exited {result.returncode}" + (f": {said}" if said else ""),
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        )


# The statements `pg_dump` writes that only say who owns what or describe an extension, in its exact one-line shapes:
# the migrations' login may not run them, and skipping them leaves its own objects its own (pg_restore --no-owner).
# Anything else, a rename of a column called `owner` or a second statement on the line, does not match.
_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
_QUALIFIED = rf"{_IDENT}(?:\.{_IDENT})*"
_ARGUMENTS = r'\((?:[^;()"\']|"(?:[^"]|"")*"|\([^;()]*\))*\)'
_OWNED_KINDS = (
    "TABLE|SEQUENCE|VIEW|MATERIALIZED VIEW|FOREIGN TABLE|SCHEMA|TYPE|DOMAIN|COLLATION|CONVERSION|STATISTICS"
    "|TEXT SEARCH CONFIGURATION|TEXT SEARCH DICTIONARY|SERVER|FOREIGN DATA WRAPPER|PUBLICATION|SUBSCRIPTION"
    "|EVENT TRIGGER|LANGUAGE|PROCEDURAL LANGUAGE|DATABASE"
)
_OWNERSHIP_ONLY = re.compile(
    r"^(?:(?:"
    rf"ALTER (?:{_OWNED_KINDS}) {_QUALIFIED}"
    rf"|ALTER (?:FUNCTION|PROCEDURE|AGGREGATE|ROUTINE) {_QUALIFIED}{_ARGUMENTS}"
    rf"|ALTER OPERATOR (?:{_IDENT}\.)?[-+*/<>=~!@#%^&|`?]+ {_ARGUMENTS}"
    rf"|ALTER OPERATOR (?:CLASS|FAMILY) {_QUALIFIED} USING {_IDENT}"
    r"|ALTER LARGE OBJECT [0-9]+"
    rf") OWNER TO {_IDENT};"
    rf"|COMMENT ON EXTENSION {_IDENT} IS '(?:[^']|'')*';"
    r")\s*$"
)
_TOKEN = re.compile(r"--|/\*|\*/|'|\"|\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$")


def _sql_state_after(line: str, state: str | None) -> str | None:
    """Where a line leaves the SQL lexer: None between statements' text, or inside a "'" string, a '"' name, a
    block comment ("/*" with its depth) or a dollar-quoted body (its tag). Dollar tags count only outside comments,
    strings and names, and a "--" comment ends with its line."""
    position = 0
    while True:
        if state is not None and state.startswith("$"):
            closing = line.find(state, position)
            if closing < 0:
                return state
            position, state = closing + len(state), None
            continue
        match = _TOKEN.search(line, position)
        if match is None:
            return state
        token, position = match.group(), match.end()
        if state is None:
            if token == "--":
                return None
            if token == "/*":
                state = "/*1"
            elif token in ("'", '"'):
                state = token
            elif token.startswith("$"):
                before = line[match.start() - 1] if match.start() else " "
                if not (before.isalnum() or before in "_$"):
                    state = token
        elif state in ("'", '"'):
            if token == state:
                if line.startswith(state, position):
                    position += 1
                else:
                    state = None
        elif state.startswith("/*"):
            depth = int(state[2:]) + (
                1 if token == "/*" else -1 if token == "*/" else 0
            )
            state = f"/*{depth}" if depth else None


# pg_dump's one-line `COPY ... FROM stdin;`: its rows follow, up to a `\.` line, and are data, never SQL.
_COPY_FROM_STDIN = re.compile(r"^\s*COPY\b[^;]*\bFROM\s+STDIN\b[^;]*;", re.IGNORECASE)


def _lines_outside_sql(lines: list[str]) -> Iterator[tuple[str, bool]]:
    """Each line, and whether it starts outside any string, comment, dollar-quoted body or COPY ... FROM stdin data.
    The data runs to its `\\.` line and leaves the lexer where the COPY left it, as `bundle_sql.bundle_statements`
    reads it, so a lone apostrophe in a row (O'Brien) hides nothing after it."""
    state: str | None = None
    copying = False
    for line in lines:
        if copying:
            yield line, False
            copying = line not in ("\\.\n", "\\.")
            continue
        yield line, state is None
        if state is None and _COPY_FROM_STDIN.match(line):
            copying = True
        else:
            state = _sql_state_after(line, state)


def _rewrite_sql_lines(
    file: Path,
    *,
    prefix: str,
    transform: Callable[[str, bool], str | None],
) -> tuple[Path, int]:
    """Rewrite matching top-level SQL lines outside strings, comments, dollar-quoted blocks and COPY data."""
    if file.suffix.lower() != ".sql":
        return file, 0
    try:
        with file.open(encoding="utf-8-sig") as source:
            lines = source.readlines()
    except (OSError, UnicodeDecodeError):
        return file, 0
    kept: list[str] = []
    changed = 0
    for line, outside in _lines_outside_sql(lines):
        replacement = transform(line, outside)
        if replacement is not None:
            changed += 1
            kept.append(replacement)
            continue
        kept.append(line)
    if not changed:
        return file, 0
    descriptor, name = tempfile.mkstemp(prefix=prefix, suffix=".sql")
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.writelines(kept)
    os.chmod(name, 0o644)
    return Path(name), changed


def _without_ownership(file: Path) -> tuple[Path, int]:
    """A migration file without the dump's ownership and extension-comment statements, and how many it left out; the
    file itself when it has none. Only a line that starts outside any string, comment, dollar-quoted body or COPY
    data is considered."""
    return _rewrite_sql_lines(
        file,
        prefix="migration-",
        transform=lambda line, outside: (
            "-- left out by the harness (ownership): " + line.strip() + "\n"
            if outside and _OWNERSHIP_ONLY.match(line)
            else None
        ),
    )


# A data dump's `--disable-triggers` lines, as pg_dump writes them: only a superuser may suspend the system's own
# foreign-key triggers this way, so a file run as the restricted login suspends them with replica mode instead, for
# exactly the lines the dump suspended them for.
_TRIGGER_TOGGLE = re.compile(
    rf"^ALTER TABLE (?:ONLY )?{_QUALIFIED} (DISABLE|ENABLE) TRIGGER ALL;\s*$"
)


def _without_trigger_toggles(file: Path) -> tuple[Path, int]:
    """A file whose dump DISABLE / ENABLE TRIGGER ALL lines each become a replica-mode switch in place (replica mode
    suspends the same triggers and foreign-key checks), and how many it changed. The file itself when it has none."""

    def _transform(line: str, outside: bool) -> str | None:
        toggle = _TRIGGER_TOGGLE.match(line) if outside else None
        if not toggle:
            return None
        mode = "replica" if toggle.group(1) == "DISABLE" else "DEFAULT"
        return f"SET session_replication_role = {mode};  -- was: {line.strip()}\n"

    return _rewrite_sql_lines(file, prefix="seed-", transform=_transform)


def _run_sql_as_login(
    file: Path,
    *,
    relative_path: str,
    port: int,
    dbname: str,
    login: EngineCredentials,
    process_name: str,
) -> None:
    """Run one of a bundle's SQL files as the restricted login (`bundle_sql.run_bundle_sql`); a refusal fails the
    build naming the file and what to change."""

    def _warn_pg_warning(message: str, line_no: int) -> None:
        logger.warning(
            "seed_sql_warning process=%s file=%s line=%d message=%s",
            process_name,
            relative_path,
            line_no,
            message,
        )

    try:
        run_bundle_sql(
            file,
            port=port,
            dbname=dbname,
            user=login.username,
            password=login.password,
            on_warning=_warn_pg_warning,
        )
    except BundleSqlRefused as refused:
        raise ProcessRuntimeError(
            "seed",
            "seed_failed",
            _refused_as_login(relative_path, f"ERROR:  {refused}"),
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        ) from refused


# What a file run as the restricted login asked for that only a superuser may do, and what to change instead.
_LOGIN_REFUSALS = (
    (
        "permission denied to create role",
        "only CREATE ROLE <name> [WITH] NOLOGIN [NO*...] is allowed; "
        "drop SUPERUSER, CREATEDB, REPLICATION, and other role attributes",
    ),
    (
        "permission denied to set role",
        "the seed runs as its own login; the agent switches to the role at run time",
    ),
    (
        "must be owner of schema public",
        "drop COMMENT ON SCHEMA public and any other change to the public schema",
    ),
    (
        "superuser to create this extension",
        "this extension needs a superuser: use a trusted one instead",
    ),
    (
        "permission denied to create extension",
        "this extension needs a superuser: use a trusted one instead",
    ),
    (
        "COPY from a file",
        "load the rows with COPY ... FROM STDIN or INSERT, not from a file on the server",
    ),
    (
        "COPY to or from an external program",
        "load the rows with COPY ... FROM STDIN or INSERT",
    ),
    (
        "must be able to SET ROLE",
        "drop OWNER TO, AUTHORIZATION, and ALTER DEFAULT PRIVILEGES FOR ROLE: objects stay the login's own",
    ),
    (
        "permission denied to change default privileges",
        "drop ALTER DEFAULT PRIVILEGES FOR ROLE: objects stay the login's own",
    ),
    ("event trigger", "drop the event trigger"),
    ("untrusted", "use a trusted language (plpgsql or sql) instead"),
)


def _refused_as_login(relative_path: str, failure: str) -> str:
    """A refusal that names the bundle's file, what Postgres refused and what to change: never psql's own output or the
    harness's scratch paths."""
    errors = list(dict.fromkeys(re.findall(r"ERROR:\s+([^\n]+)", failure)))
    if not errors:
        # No line of Postgres's own: what was said, without psql's chatter or any path of the harness's.
        said = failure.split(": ", 1)[-1]
        said = re.sub(r"(?:psql:)?/[^\s:]+(?::\d+)?:?\s*", "", said)
        said = " ".join(
            line
            for line in said.splitlines()
            if line.strip() and line.strip() not in {"SET", "BEGIN"}
        )
        errors = [said.strip() or "the file could not be applied"]
    hints = [
        hint
        for marker, hint in _LOGIN_REFUSALS
        if any(marker.lower() in error.lower() for error in errors)
    ]
    if any(
        "role " in error.lower() and "already exists" in error.lower()
        for error in errors
    ):
        hints.append(
            "roles outlive a build on the same server: wrap CREATE ROLE in IF NOT EXISTS"
        )
    permission = any(
        marker in error.lower()
        for error in errors
        for marker in ("permission denied", "must be superuser", "must be owner")
    )
    hint = "; ".join(dict.fromkeys(hints)) or (
        "migrations and the seed run as a login that is no superuser and owns only this database: drop the "
        "statement that needs more, or use a trusted extension instead"
        if permission
        else ""
    )
    return f"{relative_path}: {'; '.join(errors)}." + (
        f" {hint[:1].upper()}{hint[1:]}." if hint else ""
    )


def apply_store_seed(
    store: StoreEntry,
    *,
    engine: ManagedEngine,
    bundle_dir: Path,
    port: int,
    dbname: str,
    credentials: EngineCredentials | None,
    process_name: str,
    sync_run: Callable[..., subprocess.CompletedProcess],
    user: int | None = None,
    group: int | None = None,
    rabbitmq_import: RabbitmqDefinitionsImporter = default_rabbitmq_definitions_importer,
    source_digest: str | None = None,
    generic_artifact_root: Path | None = None,
    after_migrations: Callable[[], None] | None = None,
    migration_credentials: EngineCredentials | None = None,
) -> None:
    """§2c: "migrations then seed_files... applied in listed order" — migrations always precede
    seed_files, regardless of how many files either list holds, and each list keeps its own
    authored order (never sorted). ``after_migrations`` runs between the two lists. Migrations run as
    ``migration_credentials`` when given (the non-superuser migrations login), and the seed as that login too: what a
    seed runs can then neither create in `pg_catalog` nor join a system extension, and runs as the rows' owner."""
    for files in (store.migrations, store.seed_files):
        as_login = migration_credentials is not None
        for relative_path in files:
            path = bundle_dir / relative_path
            if as_login:
                path, skipped = _without_ownership(path)
                if skipped:
                    logger.info(
                        "migration_ownership_statements_left_out process=%s file=%s count=%d",
                        process_name,
                        relative_path,
                        skipped,
                    )
            if as_login:
                path, toggled = _without_trigger_toggles(path)
                if toggled:
                    logger.info(
                        "trigger_toggles_run_in_replica_mode process=%s file=%s count=%d",
                        process_name,
                        relative_path,
                        toggled,
                    )
            if (
                as_login
                and engine is ManagedEngine.POSTGRES
                and path.suffix.lower() == ".sql"
            ):
                _run_sql_as_login(
                    path,
                    relative_path=relative_path,
                    port=port,
                    dbname=dbname,
                    login=migration_credentials,
                    process_name=process_name,
                )
                continue
            try:
                apply_seed_file(
                    engine,
                    path,
                    port=port,
                    dbname=dbname,
                    credentials=migration_credentials if as_login else credentials,
                    process_name=process_name,
                    sync_run=sync_run,
                    user=user,
                    group=group,
                    rabbitmq_import=rabbitmq_import,
                    source_digest=source_digest,
                    generic_artifact_root=generic_artifact_root,
                )
            except ProcessRuntimeError as failed:
                if not as_login:
                    raise
                raise ProcessRuntimeError(
                    failed.stage,
                    failed.code,
                    _refused_as_login(relative_path, str(failed)),
                    process=failed.process or process_name,
                    domain=failed.domain or FailureDomain.ENVIRONMENT,
                    diagnostics=failed.diagnostics,
                    cause=failed.cause,
                    reason=failed.reason,
                ) from failed
        if files is store.migrations and after_migrations is not None:
            after_migrations()


# --- §2c sentinel checking ---------------------------------------------------------------------


# The seed's sentinel as a bundle sealed before the harness named its tables with their schema asks it; the harness
# runs it on the system's own search path, where only the schema-named table is found.
_LEGACY_SENTINEL_QUERIES = {
    "SELECT id FROM harness_seed_sentinel WHERE id='ready'": SEED_SENTINEL_QUERY
}


def sentinel_credentials(
    engine: ManagedEngine,
    credentials: EngineCredentials | None,
    *,
    login: EngineCredentials | None = None,
    world_index: int | None = None,
    world_roles: bool = False,
    query: str | None = None,
) -> EngineCredentials | None:
    """Who reads a Postgres store's sentinel, at the baseline and at every reset: never the harness. At the baseline
    the restricted login the bundle's files ran as; at a reset with world roles, that world's log reader for the
    harness's own query and its store role for a bundle's own. Only with
    one fixed user (no roles at all) is it the harness, as every other process is."""
    if engine is not ManagedEngine.POSTGRES or credentials is None:
        return credentials
    if login is not None:
        return login
    if world_roles and world_index is not None and credentials.world_secret:
        # The log reader runs only the harness's own fixed query; a bundle's own sentinel is the world's SQL, run as
        # the world's store role like any other read of its rows.
        harness_query = (
            _LEGACY_SENTINEL_QUERIES.get(str(query), query) == SEED_SENTINEL_QUERY
        )
        return (
            log_role(credentials, world_index)
            if harness_query
            else store_role(credentials, world_index)
        )
    return credentials


def check_sentinel(
    store: StoreEntry,
    *,
    engine: ManagedEngine,
    host: str,
    port: int,
    dbname: str | None,
    credentials: EngineCredentials | None,
    sql_runner: SqlRunner,
    redis_runner: RedisCommandRunner,
    rabbitmq_inspector: RabbitmqQueueInspector,
    process_name: str = "",
    stage: str = "sentinel",
) -> bool:
    """§2c/§4.2: "a read-only check plus its exact expected value (string compare)." Dispatches on
    the sentinel's own implied shape (`Sentinel.implied_engine`), which the model layer already
    guarantees matches the store's engine (`sentinel_shape_mismatch`) — this only has to act on
    it, not re-verify it. `process_name`/`stage` are for B5's typed-failure wrapper only (default
    to the empty string / "sentinel" so every pre-existing direct caller keeps working unchanged).
    """
    sentinel = store.sentinel
    if engine is ManagedEngine.POSTGRES:
        if credentials is None or dbname is None:
            return False
        rows = _call_sql(
            sql_runner,
            stage=stage,
            process_name=process_name,
            host=host,
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=dbname,
            statement=_LEGACY_SENTINEL_QUERIES.get(str(sentinel.query), sentinel.query),  # type: ignore[arg-type]
            read_only=True,  # N8, p6-review-r2: customer-authored content, §2c calls this a read.
        )
        actual = str(rows[0][0]) if rows and rows[0] else None
        return actual == sentinel.expected
    if engine is ManagedEngine.REDIS:
        value = _call_redis(
            redis_runner,
            stage=stage,
            process_name=process_name,
            host=host,
            port=port,
            command=["GET", sentinel.key],  # type: ignore[list-item]
        )
        actual = (
            value.decode()
            if isinstance(value, bytes)
            else (None if value is None else str(value))
        )
        return actual == sentinel.expected
    if engine is ManagedEngine.RABBITMQ:
        if credentials is None:
            return False
        depth = _call_rabbitmq_with_retry(
            rabbitmq_inspector,
            stage=stage,
            process_name=process_name,
            host=host,
            port=port,
            credentials=credentials,
            queue=sentinel.queue,  # type: ignore[arg-type]
            accept=lambda value: value == sentinel.expected_depth,  # N15, p6-review-r2.
        )
        return depth == sentinel.expected_depth
    return False  # pragma: no cover - ManagedEngine is closed; unreachable past the model layer.


# --- per-world spawn orchestration --------------------------------------------------------------


@dataclass(frozen=True)
class SpawnContext:
    """The caller-supplied dependencies `spawn_world` needs, grouped so the per-call signature
    stays to (manifest, world_index, shared_handles) — Phase 6's `provision()` builds one of
    these per job and calls `spawn_world` once per world index inside its own reconciliation
    loop; that loop, idempotency across retries, and `EnvironmentRuntime` state assembly across
    all `instances` worlds are its job, not this function's.
    """

    work_directory: Path
    port_plan: PortPlan
    credentials: dict[str, EngineCredentials]
    secret_values: dict[str, str]
    secret_purposes: dict[str, str]
    # A dedicated Daytona sandbox can still share one LiveKit project with other jobs. Carry the
    # stable job identity into placeholder rendering so each worker gets a unique dispatch name.
    job_id: str = "local"
    # What ``{{JOB_ID}}`` renders to: the job plus its attempt (see `_dispatch_identity`). Empty
    # means the job id alone.
    dispatch_id: str = ""
    # The platform's per-run decision for customer code (job.json `metadata`), applied to every
    # customer process's environment as is.
    customer_code_environment: dict[str, str] = field(default_factory=dict)
    # The hosts a controlled run allows (job.json `metadata`); None when egress is not controlled.
    egress_allowed_hosts: tuple[str, ...] | None = None
    egress_proxies: dict[int, EgressProxy] = field(default_factory=dict, repr=False)
    # RL path B: the outside trainer's (base URL, key[, url_mode]) the agent's model calls go to; None on every other run.
    policy_endpoint: tuple[str, str] | tuple[str, str, str] | None = field(
        default=None, repr=False
    )
    policy_model: str | None = None
    policy_relays: dict[int, PolicyRelay] = field(default_factory=dict, repr=False)
    # The sites the environment's browser may open (job.json `metadata.browser_allowed_sites` and/or
    # bundle `metadata.simulated_sites`); None when the environment has no browser. A browser is started
    # only where the agent also needs one (`needs_browser`), unless local_world/desktop is configured.
    browser_allowed_sites: tuple[str, ...] | None = None
    # Validated `(host, capability)` simulated sites from bundle `metadata.simulated_sites`, routed through
    # the world's browser proxy with the per-lease `SITE_KEY`.
    simulated_sites: tuple[tuple[str, str], ...] = ()
    site_host_aliases: dict[str, str] = field(default_factory=dict)
    surface_config: SurfaceConfig | None = None
    needs_browser: bool = False
    # Single lifecycle owner for each world's browser (`kit_browser.KitBrowser`) and optional desktop (`DesktopSession`).
    browsers: dict[int, Any] = field(default_factory=dict, repr=False)
    desktops: dict[int, Any] = field(default_factory=dict, repr=False)
    browser_factory: Callable[[int, Any], Any] | None = field(default=None, repr=False)
    runner: ProcessRunner = default_process_runner
    # Shared by `build_process_trees`' `build_commands` steps and `spawn_managed_process`'s
    # postgres `initdb` bootstrap — both are "run one synchronous step, check its exit code."
    sync_run: Callable[..., subprocess.CompletedProcess] = declared_user_run
    prober: CapabilityProber = default_capability_prober
    copy: Callable[[Path, Path], None] | None = None
    # F1, p5-round1-review: threaded to every build/spawn call this context drives.
    # `require_declared_user=False` is the local-lane default (no `svc-*` accounts on a dev box);
    # a hosted caller sets it `True` so a snapshot that somehow lacks a declared user fails typed
    # instead of silently running unprivileged.
    user_resolver: Callable[[str], "pwd.struct_passwd | None"] = default_user_resolver
    require_declared_user: bool = False
    chown: user_files.Chown = user_files.chown_no_follow
    build_step_timeout_seconds: float = field(
        default_factory=_default_build_step_timeout_seconds
    )
    runtime_validation: bool = False
    # §2c/§5 store command seams (below) — defaulted so every existing `SpawnContext(...)` call
    # in P5's own tests keeps working unchanged; Phase 6 callers override them with spies.
    sql_runner: SqlRunner = default_sql_runner
    redis_runner: RedisCommandRunner = default_redis_command_runner
    rabbitmq_inspector: RabbitmqQueueInspector = default_rabbitmq_queue_inspector
    # m8, p6-review-r1: the conformance canary's rabbitmq branch (below `_run_canary_probe`)
    # needs to actually create the reserved queue, not just read one that was never declared.
    rabbitmq_declare: RabbitmqQueueDeclarer = default_rabbitmq_queue_declare_and_publish
    rabbitmq_delete: RabbitmqQueueDeleter = default_rabbitmq_queue_delete
    # N17, p6-review-r2: seeding no longer shells out to `rabbitmqadmin` — the same management
    # HTTP API seam every other rabbitmq call in this context already uses.
    rabbitmq_import: RabbitmqDefinitionsImporter = default_rabbitmq_definitions_importer
    bundle_dir: Path | None = None
    generic_artifact_root: Path | None = None
    kit_root: Path | None = None
    ladder: Any = None
    job_metadata: Mapping[str, Any] = field(default_factory=dict, repr=False)
    retain_process_log: Callable[[Path], None] | None = None
    local_auth_values: dict[int, dict[str, str]] = field(
        default_factory=dict, repr=False
    )
    local_auth_redactions: dict[str, str] = field(default_factory=dict, repr=False)
    site_keys: dict[int, str] = field(default_factory=dict, repr=False)
    site_tls: dict[int, Any] = field(default_factory=dict, repr=False)
    build_inputs: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass
class WorldSpawnResult:
    handles: dict[str, SpawnedWorldProcess]
    endpoints: dict[str, RuntimeEndpoint]


def _world_surface_environment(
    context: SpawnContext,
    world_index: int,
    endpoints: dict[str, RuntimeEndpoint],
    *,
    keep_surface_alive: bool = False,
) -> dict[str, str]:
    """Start or reuse a world's browser/desktop surface and return its environment variables."""
    if keep_surface_alive:
        existing_browser = context.browsers.get(world_index)
        live_session = (
            getattr(existing_browser, "browser_session", None)
            if existing_browser is not None
            else None
        )
        is_alive_fn = (
            getattr(live_session, "is_alive", None)
            if live_session is not None
            else None
        )
        if callable(is_alive_fn) and is_alive_fn():
            sync_world_surface_routes(context, world_index, endpoints)
            return dict(existing_browser.environment())
    return world_browser_environment(context, world_index, endpoints)


def spawn_world(
    manifest: EnvironmentBundleV2,
    *,
    world_index: int,
    context: SpawnContext,
    shared_handles: dict[str, SpawnedWorldProcess] | None = None,
    preserve_site_key: bool = False,
    keep_surface_alive: bool = False,
    output_offsets: Mapping[str, int | tuple[Any, int]] | None = None,
) -> WorldSpawnResult:
    """Spawns every process for ONE world in dependency order, waiting for each dependency and
    every spawned source process's own readiness/started check (§2b). The latter matters for a
    terminal control process: no dependent exists to wait on it, but the world must not become
    READY before that process actually registers. `shared_handles` carries already-running
    job-shared managed engines (from an earlier world's call) so they are reused, never respawned,
    for `world_index > 0` — the caller is expected to thread the same dict through every
    `spawn_world` call for one job. Source process build trees must already exist (via
    `build_process_tree`, called once per process before any world is spawned) — this function only
    creates per-world scratch directories, never a build tree.
    """
    local_auth_values = context.local_auth_values.setdefault(world_index, {})
    for process in manifest.processes:
        if isinstance(process, SourceProcess) and process.local_auth:
            process.local_auth.reject_collisions(context.secret_values)
            name = process.local_auth.server_environment
            if name not in local_auth_values:
                local_auth_values[name] = secrets.token_hex(32)
                context.local_auth_redactions[
                    str(len(context.local_auth_redactions))
                ] = local_auth_values[name]
    needs_site_key = bool(manifest.metadata.get("simulated_sites")) or any(
        isinstance(process, SourceProcess)
        and process.user is ProcessUser.SVC_TOOLS
        and any(
            "SITE_KEY" in _PLACEHOLDER.findall(v) for v in process.environment.values()
        )
        for process in manifest.processes
    )
    world_site_key: str | None = None
    if needs_site_key:
        if preserve_site_key and world_index in context.site_keys:
            # In-place reset keeps `site_server` alive, so `SITE_KEY` stays per world lifetime.
            world_site_key = context.site_keys[world_index]
        else:
            # Fresh per-world, per-lease site key: rotated on every full spawn and never given to svc-agent.
            world_site_key = secrets.token_hex(32)
            context.site_keys[world_index] = world_site_key
            context.local_auth_redactions[
                f"site_key_{world_index}_{len(context.local_auth_redactions)}"
            ] = world_site_key
    endpoints = build_endpoints(
        manifest,
        world_index=world_index,
        port_plan=context.port_plan,
        credentials=context.credentials,
        world_roles=context.require_declared_user,
    )
    configuration_addresses = configuration_addresses_from_endpoints(endpoints)
    processes_by_name = {process.name: process for process in manifest.processes}
    handles: dict[str, SpawnedWorldProcess] = dict(shared_handles or {})
    browser_environment: dict[str, str] | None = None

    try:
        for name in _topological_order(manifest):
            if name in handles:
                continue  # a job-shared managed engine already running from an earlier world.
            process = processes_by_name[name]
            for dependency_name in process.depends_on:
                wait_for_dependency(
                    manifest,
                    dependency_name,
                    world_index=world_index,
                    port_plan=context.port_plan,
                    spawned=handles[dependency_name],
                    credentials=context.credentials,
                    prober=context.prober,
                    output_offset=(output_offsets or {}).get(dependency_name),
                )
            if isinstance(process, ManagedProcess):
                data_dir = managed_engine_data_dir(
                    context.work_directory,
                    name,
                    world_index=None
                    if context.port_plan.is_job_shared(name)
                    else world_index,
                )
                handle = spawn_managed_process(
                    process,
                    port=context.port_plan.port_for(name, world_index),
                    data_dir=data_dir,
                    credentials=context.credentials.get(name),
                    runner=context.runner,
                    sync_run=context.sync_run,
                    user_resolver=context.user_resolver,
                    require_declared_user=context.require_declared_user,
                    chown=context.chown,
                    world_index=None
                    if context.port_plan.is_job_shared(name)
                    else world_index,
                )
            else:
                agent_environment = None
                effective_process = process
                effective_secret_values = context.secret_values
                effective_customer_env = context.customer_code_environment
                if process.user == ProcessUser.SVC_AGENT:
                    policy_env: dict[str, str] = {}
                    if context.policy_endpoint is not None:
                        agent_env_names = _agent_env_names(context, process)
                        policy_env = _policy_environment(
                            context, world_index, agent_env_names, process=process
                        )
                        effective_secret_values = strip_non_policy_llm_env(
                            context.secret_values
                        )
                        effective_customer_env = strip_non_policy_llm_env(
                            context.customer_code_environment
                        )
                        effective_process = process.model_copy(
                            update={
                                "build_environment": strip_non_policy_llm_env(
                                    process.build_environment
                                ),
                                "environment": strip_non_policy_llm_env(
                                    process.environment
                                ),
                            }
                        )
                    if browser_environment is None:
                        browser_environment = _world_surface_environment(
                            context,
                            world_index,
                            endpoints,
                            keep_surface_alive=keep_surface_alive,
                        )
                    agent_environment = {
                        **(
                            _egress_environment(
                                context, world_index, endpoints, configuration_addresses
                            )
                            or {}
                        ),
                        **browser_environment,
                        # Applied last, over the agent's own settings: on a path-B run, its model
                        # endpoint is its world's relay to the trainer.
                        **policy_env,
                    }
                handle = spawn_source_process(
                    effective_process,
                    build_dir=build_tree_dir(context.work_directory, name),
                    world_dir=world_scratch_dir(
                        context.work_directory, world_index, name
                    ),
                    world_index=world_index,
                    job_id=context.dispatch_id or context.job_id,
                    port_plan=context.port_plan,
                    configuration_addresses=configuration_addresses,
                    secret_values=effective_secret_values,
                    secret_purposes=context.secret_purposes,
                    local_auth_values=local_auth_values if process.local_auth else None,
                    runner=context.runner,
                    user_resolver=context.user_resolver,
                    require_declared_user=context.require_declared_user,
                    chown=context.chown,
                    customer_code_environment=effective_customer_env,
                    egress_environment=agent_environment or None,
                    site_key=world_site_key
                    if process.user is ProcessUser.SVC_TOOLS
                    else None,
                    runtime_validation=(
                        context.runtime_validation
                        and name == manifest.runtime.control_service
                    ),
                    validation_lane=context.runtime_validation,
                    build_inputs=context.build_inputs or None,
                    declared_tool_args=_declared_tool_args(context.bundle_dir)
                    if _TOOL_BINDINGS & effective_process.environment.keys()
                    else None,
                )
            handles[name] = handle
            if isinstance(process, SourceProcess) and process.started_check is not None:
                wait_for_dependency(
                    manifest,
                    name,
                    world_index=world_index,
                    port_plan=context.port_plan,
                    spawned=handle,
                    credentials=context.credentials,
                    prober=context.prober,
                )
        if (
            browser_environment is None
            and manifest.metadata.get("packaging") == REMOTE_CUA_PACKAGING
        ):
            browser_environment = _world_surface_environment(
                context,
                world_index,
                endpoints,
                keep_surface_alive=keep_surface_alive,
            )
        sync_world_surface_routes(context, world_index, endpoints)
    except BaseException as exc:
        # N4, p6-review-r2 (MAJOR): a `depends_on_timeout`/`spawn_failed` partway through this
        # world's own process list used to drop every ALREADY-spawned process of the SAME world on
        # the floor — nothing held it, so a caller's later `close()`/retry could `rmtree` a data
        # directory, or attempt a fresh spawn, out from under a still-live sibling process.
        # `handles` (this world's own accumulated dict, seeded from `shared_handles`) is attached
        # to the exception so the caller can publish/terminate it instead.
        exc.partial_handles = handles  # type: ignore[attr-defined]
        raise
    return WorldSpawnResult(handles=handles, endpoints=endpoints)


def build_process_trees(
    manifest: EnvironmentBundleV2, *, source_root: Path, context: SpawnContext
) -> dict[str, Path]:
    """Builds every `source` process's tree once — the caller invokes this exactly once per job,
    before the first `spawn_world` call for any world (§2b: `build_commands` run "once per
    job")."""
    from . import install_ladder

    ladder = (
        context.ladder
        if context.ladder is not None
        else install_ladder.for_context(context)
    )
    return {
        process.name: build_process_tree(
            process,
            source_root=(
                context.bundle_dir if process.source_origin == "bundle" else source_root
            ),
            build_root=context.work_directory / "build",
            run=context.sync_run,
            copy=context.copy,
            user_resolver=context.user_resolver,
            require_declared_user=context.require_declared_user,
            chown=context.chown,
            build_step_timeout_seconds=context.build_step_timeout_seconds,
            secret_values=context.secret_values,
            retain_process_log=context.retain_process_log,
            ladder=ladder,
            secret_purposes=context.secret_purposes,
        )
        for process in manifest.processes
        if isinstance(process, SourceProcess)
    }


# --- §4.3 healthy() --------------------------------------------------------------------------


def _split_host_port(address: str) -> tuple[str, int]:
    parsed = urlsplit(address)
    return parsed.hostname or "localhost", parsed.port or 0


def _postgres_credentials_from_address(
    address: str,
) -> tuple[str | None, str | None, str | None]:
    """F9: the rendered `endpoint.address` for a postgres capability already carries the
    generated role/password/database (`postgresql://harness:<pw>@localhost:<port>/w<N>`) — parsed
    back out rather than threading `EngineCredentials` separately into `probe_runtime_health`,
    which only ever sees `EnvironmentRuntime`, not the job's credential map."""
    parsed = urlsplit(address)
    return parsed.username, parsed.password, (parsed.path.lstrip("/") or None)


def probe_runtime_health(
    manifest: EnvironmentBundleV2,
    runtime: EnvironmentRuntime,
    *,
    prober: CapabilityProber = default_capability_prober,
) -> bool:
    """§4 point 3: "`healthy` = declared `readiness` probes, not 'process is running.'" Every
    declared `readiness` entry for a capability this runtime actually exposes must pass; a
    capability with no readiness entry declared carries no health obligation (§2b: "Health/
    readiness is otherwise declared ONLY in the capability-level `readiness` section")."""
    return _first_failed_readiness_probe(manifest, runtime, prober=prober) is None


def _first_failed_readiness_probe(
    manifest: EnvironmentBundleV2,
    runtime: EnvironmentRuntime,
    *,
    prober: CapabilityProber = default_capability_prober,
) -> ReadinessProbeV2 | None:
    for probe in manifest.readiness:
        endpoint = runtime.endpoints.get(probe.capability)
        capability = manifest.capabilities.get(probe.capability)
        if endpoint is None or capability is None:
            return probe
        host, port = _split_host_port(endpoint.address)
        user = password = dbname = None
        if capability.protocol is CapabilityProtocol.POSTGRES:
            user, password, dbname = _postgres_credentials_from_address(
                endpoint.address
            )
        process = next(
            (p for p in manifest.processes if p.name == capability.service), None
        )
        if not prober(
            protocol=(
                CapabilityProtocol.TCP
                if isinstance(process, SourceProcess) and process.local_auth
                else capability.protocol
            ),
            host=host,
            port=port,
            path=probe.path,
            user=user,
            password=password,
            dbname=dbname,
        ):
            return probe
    return None


async def healthy(
    manifest: EnvironmentBundleV2,
    runtime: EnvironmentRuntime,
    *,
    prober: CapabilityProber = default_capability_prober,
) -> bool:
    """Async wrapper matching §4's `RuntimeProvider.healthy` shape.

    §3's `state` transitions are fixed: `preparing->ready`, `ready->unhealthy`, and
    `unhealthy->ready` ONLY via re-provision reconcile (§4 point 1: "a sick world mid-job is
    recovered by calling `provision` again"). `healthy()` is not a reconcile (F6, p5-round1-
    review) — it may only ever DEMOTE `runtime.state`, never promote it. `ready` stays `ready`
    while still healthy; `unhealthy`/`stopped` are cleared only by `provision()`/`close()`, never
    by a passing probe alone (a world whose sentinel was never re-proved after coming back up must
    not silently re-enter the pool).
    """
    import asyncio

    is_healthy = await asyncio.to_thread(
        probe_runtime_health, manifest, runtime, prober=prober
    )
    if not is_healthy:
        runtime.state = RuntimeState.UNHEALTHY
    elif runtime.state is RuntimeState.PREPARING:
        runtime.state = RuntimeState.READY
    return is_healthy


# --- internal invariant codes -------------------------------------------------------------------
#
# Neither is in §2f's closed table — both mark a precondition upstream layers already guarantee
# (a postgres/rabbitmq `ManagedProcess` always gets generated credentials; a store's backing
# service is always a `ManagedProcess`, per `bundle_v2`'s own `store_service_not_managed`), same
# status as `render_capability_address`'s `internal_missing_credentials` above — a bug to fix
# here, never a bundle defect the outbound seam needs a name for.
_INTERNAL_MISSING_CREDENTIALS = "internal_missing_credentials"
_INTERNAL_INVARIANT_VIOLATED = "internal_invariant_violated"


def _require_credentials(
    credentials: EngineCredentials | None, *, stage: str, process_name: str
) -> EngineCredentials:
    if credentials is None:
        raise ProcessRuntimeError(
            stage,
            _INTERNAL_MISSING_CREDENTIALS,
            f"{process_name}: postgres/rabbitmq requires generated credentials but none were "
            "supplied",
            process=process_name,
        )
    return credentials


# --- §2c baseline: store lookup + naming -----------------------------------------------------


def _store_by_process_name(manifest: EnvironmentBundleV2) -> dict[str, StoreEntry]:
    """Every declared store, keyed by the `ManagedProcess.name` backing its capability — the
    shape every baseline/clone/reset function below actually wants, one hop past what §2c's own
    `seed.stores[].capability` names."""
    result: dict[str, StoreEntry] = {}
    if manifest.seed is not None:
        for store in manifest.seed.stores:
            capability = manifest.capabilities[store.capability]
            result[capability.service] = store
    return result


def _template_database_name(process_name: str) -> str:
    """§2c's own baseline databases are never `w<N>` (§2b reserves that shape for per-world logical
    DBs) — `-` is replaced since a process `name` may carry it (`^[a-z0-9][a-z0-9_-]*$`, §2b) but a
    bare postgres identifier cannot without quoting."""
    return f"alk_baseline_{process_name.replace('-', '_')}"


def _datadir_copy_baseline_path(work_directory: Path, process_name: str) -> Path:
    """A sibling of the live `/work/managed/<proc>/` dir (§0), never nested inside it — `freeze_
    baseline` copies FROM the live dir INTO this one; nesting would make that copy recurse into
    its own destination."""
    return _ensure_within(
        work_directory / "managed" / f"{process_name}.baseline",
        work_directory,
        process_name=process_name,
        stage="baseline",
    )


def sealed_seed_digest(
    *, host: str, port: int, credentials: EngineCredentials, dbname: str
) -> dict[str, str]:
    """The seed's records as one hash per table, read before its template is sealed; empty when they cannot be read,
    in which case non-site trials compare against the first trial's start while simulated-site trials read `unknown`
    (never `first_trial`). An install without the database driver cannot read them either."""
    try:
        from psycopg.conninfo import make_conninfo

        from .world_snapshot import digest, snapshot

        return digest(
            snapshot(
                make_conninfo(
                    host=host,
                    port=port,
                    user=credentials.username,
                    password=credentials.password,
                    dbname=dbname,
                )
            )
        )
    except Exception as exc:  # noqa: BLE001 - only the type: a database error can carry the password
        logger.warning("seed digest not taken: %s", type(exc).__name__)
        return {}


def _measure_postgres_row_counts(
    *,
    host: str,
    port: int,
    credentials: EngineCredentials,
    dbname: str,
    sql_runner: SqlRunner,
    process_name: str,
) -> dict[str, int]:
    """Per-table row counts as the baseline stands right after seeding — `HostedWorld`'s own
    `baseline_row_counts` input (`world/handle.py`'s `STATE_ROW_CAP` gate), measured once here
    rather than re-measured at scenario time, so the cap it enforces cannot depend on what a
    scenario already wrote to the table."""
    tables = _call_sql(
        sql_runner,
        stage="baseline",
        process_name=process_name,
        host=host,
        port=port,
        user=credentials.username,
        password=credentials.password,
        dbname=dbname,
        statement="SELECT tablename FROM pg_tables WHERE schemaname = 'public'",
        read_only=True,  # N8, p6-review-r2.
    )
    counts: dict[str, int] = {}
    for row in tables:
        table = row[0]
        # M1, p6-review-r1: `table` is the raw `pg_tables.tablename` — from the untrusted repo's
        # own migrations. An unescaped double quote inside it used to close the identifier early
        # and let anything after it execute as a second statement (psycopg3's simple-query
        # protocol runs every statement in an unparameterized `execute()` call).
        safe_table = table.replace('"', '""')
        result = _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host=host,
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=dbname,
            statement=f'SELECT COUNT(*) FROM public."{safe_table}"',
            read_only=True,  # N8, p6-review-r2.
        )
        counts[table] = int(result[0][0]) if result and result[0] else 0
    return counts


# --- B4, p6-review-r1: readiness wait between a managed-engine spawn and the first statement --

_DEFAULT_STORE_READY_TIMEOUT_SECONDS = 30.0
_DEFAULT_STORE_READY_INTERVAL_SECONDS = 0.25

_PROTOCOL_BY_ENGINE = {
    ManagedEngine.POSTGRES: CapabilityProtocol.POSTGRES,
    ManagedEngine.REDIS: CapabilityProtocol.REDIS,
    ManagedEngine.RABBITMQ: CapabilityProtocol.AMQP,
}


def _wait_for_store_ready(
    manifest: EnvironmentBundleV2,
    process: ManagedProcess,
    *,
    port: int,
    context: SpawnContext,
    handle: SpawnedProcess | SpawnedWorldProcess | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """B4, p6-review-r1: `wait_for_dependency` already makes every `depends_on` EDGE wait for its
    dependency's readiness before touching it; a freeze/seal call site is not itself anyone's
    declared dependent, so the very same class of race (the engine has just been `exec`'d and has
    not finished booting) went unguarded at every place THIS module spawns a store immediately
    before issuing its own first statement against it. Reuses the manifest's declared `readiness`
    timeout for this process's capability when the bundle names one, else a bounded default —
    `default_capability_prober` already degrades to a bare TCP probe without credentials, so this
    never requires a real login to work. Raises `depends_on_timeout` (§2f) on exhaustion, the same
    code `wait_for_dependency` uses for the identical class of failure.
    """
    probes = _readiness_probes_for_process(manifest, process.name)
    timeout = max(
        (probe.timeout_seconds for probe in probes),
        default=_DEFAULT_STORE_READY_TIMEOUT_SECONDS,
    )
    interval = min(
        (probe.interval_seconds for probe in probes),
        default=_DEFAULT_STORE_READY_INTERVAL_SECONDS,
    )
    credentials = context.credentials.get(process.name)
    user = credentials.username if credentials else None
    password = credentials.password if credentials else None
    # Always the default `postgres` database — guaranteed to exist the instant `initdb` finishes,
    # regardless of which baseline/world database this particular spawn is ultimately building
    # toward. This call only has to prove "the engine accepts connections."
    dbname = "postgres" if process.engine is ManagedEngine.POSTGRES else None
    protocol = _PROTOCOL_BY_ENGINE[process.engine]

    def ready() -> bool:
        if not context.prober(
            protocol=protocol,
            host="localhost",
            port=port,
            path=None,
            user=user,
            password=password,
            dbname=dbname,
        ):
            return False
        if process.engine is ManagedEngine.RABBITMQ:
            # N7, p6-review-r2: the AMQP listener probed above comes up during CORE boot; the
            # management plugin's HTTP listener comes up in the PLUGIN boot step that follows —
            # the same B4 race, unfixed for the one engine whose seed/sentinel/canary statements
            # all travel over the listener that was never probed. Both must answer.
            if not context.prober(
                protocol=CapabilityProtocol.HTTP,
                host="localhost",
                port=_rabbitmq_management_port(port),
                path="/api/overview",
                user=user,
                password=password,
            ):
                return False
        return True

    def _store_timeout_error() -> ProcessRuntimeError:
        # Kit-managed stores (Postgres, Redis, RabbitMQ) are infrastructure — even if the
        # store process exited before becoming ready, match wait_for_dependency's treatment
        # of ManagedProcess and never blame user source.
        _ = handle
        return ProcessRuntimeError(
            "baseline",
            "depends_on_timeout",
            f"{process.name}: did not become ready within {timeout}s",
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
            cause=FailureCause.DEPENDENCY_NOT_READY_IN_TIME,
            reason=FailureReason(
                code=ReasonCode.DEPENDS_ON_TIMEOUT,
                owner=RepairOwner.INFRASTRUCTURE,
            ),
        )

    _poll_until(
        ready,
        timeout=timeout,
        interval=interval,
        clock=clock,
        sleep=sleep,
        timeout_error=_store_timeout_error,
    )


# --- N2, p6-review-r2 (BLOCKER): poll the promote-path health check, don't sample it once -------


def _control_handle_exited(control_handle: Any) -> bool:
    if control_handle is None:
        return False
    target = (
        control_handle.handle
        if isinstance(control_handle, SpawnedWorldProcess)
        else control_handle
    )
    is_running = getattr(target, "is_running", None)
    return callable(is_running) and not is_running()


def _poll_runtime_health(
    manifest: EnvironmentBundleV2,
    runtime: EnvironmentRuntime,
    *,
    prober: CapabilityProber,
    control_handle: Any = None,
    handles: Mapping[str, Any] | None = None,
    output_offsets: Mapping[str, int | tuple[Any, int]] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Shared by BOTH promote sites — `provision()`'s PREPARING->READY promotion and `reset()`'s
    post-sentinel probe — which used to call `probe_runtime_health` exactly once, immediately,
    with no wait. `spawn_world` only waits on `depends_on` EDGES (round-1's own M4 note): nobody
    depends on the DAG's TERMINAL process, so nothing ever waited for it. A bundle whose
    readiness-bearing process is terminal (§2a's own documented `vapi`/`retell`-with-a-backend
    shape) was marked `UNHEALTHY` on every provision and every reset regardless of how quickly it
    actually came up, driving §5.4's `world_pool_exhausted` against a healthy environment.

    Same `max(declared timeout, default)` / `min(declared interval, default)` shape `_wait_for_
    store_ready` already established for the identical class of race, applied across every probe
    the runtime's OWN endpoints declare (`manifest.readiness`, the same set `probe_runtime_health`
    itself iterates). Exhaustion returns `False` — never raises: this feeds a state DECISION
    (`READY` vs `UNHEALTHY`), not a provisioning failure the caller must escalate.
    """
    timeout = max(
        (probe.timeout_seconds for probe in manifest.readiness),
        default=_DEFAULT_STORE_READY_TIMEOUT_SECONDS,
    )
    interval = min(
        (probe.interval_seconds for probe in manifest.readiness),
        default=_DEFAULT_STORE_READY_INTERVAL_SECONDS,
    )
    runtime.unhealthy_cause = None
    deadline = clock() + timeout
    while not _control_handle_exited(control_handle):
        failed = _first_failed_readiness_probe(manifest, runtime, prober=prober)
        # The probe may block until the deadline or return a stale success during shutdown.
        if _control_handle_exited(control_handle):
            break
        if failed is None:
            runtime.unhealthy_cause = None
            return True
        capability = manifest.capabilities.get(failed.capability)
        preferred = capability.service if capability is not None else None
        exited_schema_cause = _schema_change_cause_from_handles(
            manifest,
            handles,
            preferred_service=preferred,
            control_handle=control_handle,
            exited_only=True,
            output_offsets=output_offsets,
        )
        if exited_schema_cause is not None:
            runtime.unhealthy_cause = exited_schema_cause
            return False
        if clock() >= deadline:
            schema_cause = _schema_change_cause_from_handles(
                manifest,
                handles,
                preferred_service=preferred,
                control_handle=control_handle,
                output_offsets=output_offsets,
            )
            if schema_cause is not None:
                runtime.unhealthy_cause = schema_cause
            elif capability is not None and failed.capability in runtime.endpoints:
                runtime.unhealthy_cause = (
                    FailureCause.AGENT_NOT_READY_IN_TIME
                    if capability.service == manifest.runtime.control_service
                    else FailureCause.DEPENDENCY_NOT_READY_IN_TIME
                )
            return False
        sleep(interval)
    schema_cause = _schema_change_cause_from_handles(
        manifest,
        handles,
        preferred_service=manifest.runtime.control_service,
        control_handle=control_handle,
        include_other_exited=False,
        output_offsets=output_offsets,
    )
    runtime.unhealthy_cause = (
        schema_cause
        if schema_cause is not None
        else FailureCause.AGENT_EXITED_BEFORE_READY
    )
    return False


# --- §5.3 build output (`build.json`) ---------------------------------------------------------


@dataclass(frozen=True)
class StoreBaselineRecord:
    """One store's sealed identity, as §5.3 wants it recorded on the build output.
    `baseline_reference`: `template_database` -> the sealed template database's own name;
    `datadir_copy` -> the baseline snapshot directory world-clone/reset copy from;
    `empty` -> `""` (§5.3: "no-op capture" — there is nothing to seal). `row_counts` is populated
    for postgres stores only — `HostedWorld` (the only consumer) is postgres-only."""

    capability: str
    process_name: str
    engine: ManagedEngine
    strategy: BaselineStrategy
    inputs_digest: str
    baseline_reference: str
    row_counts: dict[str, int]
    # The sealed seed's records as one hash per table (`world_snapshot.digest`), taken before a template closes to
    # connections: what each trial's start is compared against. Empty when it could not be read.
    seed_digest: dict[str, str] = field(default_factory=dict)
    # Non-harness NOLOGIN roles created by the seed and referenced in the baseline, granted to alk_wN at world reset.
    declared_roles: tuple[str, ...] = ()

    def to_json(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "capability": self.capability,
            "process_name": self.process_name,
            "engine": self.engine.value,
            "strategy": self.strategy.value,
            "inputs_digest": self.inputs_digest,
            "baseline_reference": self.baseline_reference,
            "row_counts": dict(self.row_counts),
            "seed_digest": dict(self.seed_digest),
        }
        if self.declared_roles:
            payload["declared_roles"] = list(self.declared_roles)
        return payload


@dataclass
class BuildOutput:
    """§5.3's `build.json` artifact: "record `inputs_digest` + achieved-baseline reference on the
    build output." `conformance`/`conformance_reason` start unset; the conformance gate fills them
    in and the caller re-writes the file — §4's own "record pass/fail on the build output."
    `requested_parallelism`/`effective_parallelism`/`degrade_reason` (m1, p6-review-r1) are what
    P7's own `parallelism_degraded` event payload needs (`{requested, effective, reason}`) for
    EITHER degrade cause — `PortPlan.degraded_reason` (`fixed_port`) used to be computed and never
    read by this provider; only the conformance gate's own reason ever reached `build.json`.
    """

    bundle_digest: str
    stores: list[StoreBaselineRecord]
    conformance: bool | None = None
    conformance_reason: str | None = None
    requested_parallelism: int | None = None
    effective_parallelism: int | None = None
    degrade_reason: str | None = None
    # C2 §6 / C4 §2: the ordered degrade ledger — `{reason, from_w, to_w}` in causal order, one
    # entry per reason (dedup UPDATES `to_w`, never a second entry). The Track C′ emitter
    # (`hosted_entrypoint`) turns each entry into one `parallelism_degraded` event; C2 (this
    # module) owns only the WRITER side. `port_not_consumable` is NEVER a member — it is a
    # terminal job failure, not a degrade (C1 v1.3 §4 decision 2).
    degrade_events: list[dict[str, JsonValue]] = field(default_factory=list)

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "bundle_digest": self.bundle_digest,
            "stores": [record.to_json() for record in self.stores],
            "conformance": self.conformance,
            "conformance_reason": self.conformance_reason,
            "requested_parallelism": self.requested_parallelism,
            "effective_parallelism": self.effective_parallelism,
            "degrade_reason": self.degrade_reason,
            "degrade_events": [dict(event) for event in self.degrade_events],
            # Whether customer processes ran as their own OS users (`privilege.py`).
            "process_isolation": isolation_mode().value,
        }


def build_output_path(work_directory: Path) -> Path:
    return work_directory / "artifacts" / "build.json"


def write_build_output(work_directory: Path, build_output: BuildOutput) -> Path:
    target = build_output_path(work_directory)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(build_output.to_json(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


# --- §5 step 3: baseline freeze -----------------------------------------------------------------


@dataclass
class FreezeResult:
    """`freeze_baseline`'s full output: the `BuildOutput` §5.3 wants written to `build.json`, plus
    the live handles of every `template_database` engine it just sealed — that engine stays
    running for the rest of the job (§2b: job-shared), so the caller (`ProcessRuntimeProvider`)
    must carry its handle forward into every world rather than re-spawning it."""

    build_output: BuildOutput
    job_shared_handles: dict[str, SpawnedWorldProcess]


def freeze_baseline(
    manifest: EnvironmentBundleV2,
    *,
    bundle_digest: str,
    context: SpawnContext,
) -> FreezeResult:
    """§5 step 3 / §2c: seed each managed store once, then seal it per baseline strategy — the
    FIRST seal; every later world clone/reset reuses what this produces (`_seal_world_store`).
    Runs once per job, before any world exists — the caller is responsible for calling this
    exactly once, same convention as `build_process_trees`. `context.bundle_dir` must be set (the
    bundle's own directory, for locating `migrations`/`seed_files` on disk) — the one place in
    this module a caller must supply it, since seeding is the one place they matter.
    """
    if context.bundle_dir is None:
        raise ProcessRuntimeError(
            "baseline",
            _INTERNAL_INVARIANT_VIOLATED,
            "SpawnContext.bundle_dir is required to seed",
        )
    store_by_process = _store_by_process_name(manifest)
    records: list[StoreBaselineRecord] = []
    job_shared_handles: dict[str, SpawnedWorldProcess] = {}
    try:
        for process in manifest.processes:
            if not isinstance(process, ManagedProcess):
                continue
            store = store_by_process.get(process.name)
            if store is None:
                continue  # §2b default: no store entry -> per-world, nothing to freeze here.
            record, handle = _freeze_one_store(
                manifest, process, store, context=context
            )
            records.append(record)
            if handle is not None:
                job_shared_handles[process.name] = handle
    except BaseException:
        # N4, p6-review-r2 (MAJOR): a raise partway through leaves every EARLIER store's own
        # job-shared engine live and unreferenced anywhere — `self._job_shared_handles` is never
        # assigned on a raise (only after this function RETURNS), so nothing can terminate it and
        # nothing frees the port it holds for a same-bundle retry. Terminated here rather than
        # left running: the whole attempt has already failed (`ProcessRuntimeProvider` resets the
        # job identity on this same raise — N3), so nothing downstream can resume these handles.
        for handle in job_shared_handles.values():
            _terminate_and_wait(handle.handle)
        raise
    return FreezeResult(
        build_output=BuildOutput(bundle_digest=bundle_digest, stores=records),
        job_shared_handles=job_shared_handles,
    )


def _freeze_one_store(
    manifest: EnvironmentBundleV2,
    process: ManagedProcess,
    store: StoreEntry,
    *,
    context: SpawnContext,
) -> tuple[StoreBaselineRecord, SpawnedWorldProcess | None]:
    strategy = store.baseline.strategy
    if strategy is BaselineStrategy.EMPTY:
        # §5.3: "no-op capture" — nothing seeded, nothing sealed here; `_seal_world_store`'s
        # fallback branch (re)establishes this store's declared state on every clone/reset instead.
        return (
            StoreBaselineRecord(
                capability=store.capability,
                process_name=process.name,
                engine=process.engine,
                strategy=strategy,
                inputs_digest=store.baseline.inputs_digest,
                baseline_reference="",
                row_counts={},
            ),
            None,
        )

    port = context.port_plan.port_for(
        process.name, 0
    )  # job-shared or not, world 0's slot is
    # this bootstrap instance's own — a job-shared engine's port never varies by world_index
    # (`PortPlan.port_for`); a `datadir_copy` engine has no real world yet to collide with.
    credentials = context.credentials.get(process.name)
    data_dir = managed_engine_data_dir(
        context.work_directory, process.name, world_index=None
    )
    handle = spawn_managed_process(
        process,
        port=port,
        data_dir=data_dir,
        credentials=credentials,
        runner=context.runner,
        sync_run=context.sync_run,
        user_resolver=context.user_resolver,
        require_declared_user=context.require_declared_user,
        chown=context.chown,
    )
    try:
        # B4, p6-review-r1: the engine has just been `exec`'d — the very next thing this function
        # does is talk to it.
        _wait_for_store_ready(
            manifest, process, port=port, context=context, handle=handle
        )

        baseline_dbname = (
            _template_database_name(process.name)
            if process.engine is ManagedEngine.POSTGRES
            else ""
        )
        if process.engine is ManagedEngine.POSTGRES:
            credentials = _require_credentials(
                credentials, stage="baseline", process_name=process.name
            )
            _call_sql(
                context.sql_runner,
                stage="baseline",
                process_name=process.name,
                host="localhost",
                port=port,
                user=credentials.username,
                password=credentials.password,
                dbname="postgres",
                statement=f'CREATE DATABASE "{baseline_dbname}"',
            )
        # Migrations and seed as the restricted login, the harness's tables compared and taken over, and every check
        # before the sentinel is read: a session on the system's own search path must find nothing the seed planted.
        declared_roles: list[str] = []
        login = seed_store_safely(
            store,
            engine=process.engine,
            bundle_dir=context.bundle_dir,
            port=port,
            dbname=baseline_dbname,
            credentials=credentials,
            process_name=process.name,
            sync_run=context.sync_run,
            sql_runner=context.sql_runner,
            user=handle.uid,
            group=handle.gid,
            rabbitmq_import=context.rabbitmq_import,
            source_digest=manifest.provenance.source_digest,
            generic_artifact_root=context.generic_artifact_root,
            complete=(manifest.metadata or {}).get(HARNESS_TABLES_KEY)
            == HARNESS_TABLES_COMPLETE,
            declared_roles_out=declared_roles,
        )
        # m3, p6-review-r1: §2c defines the sentinel as a check "against the freshly seeded
        # baseline" — checked here, before sealing, so a seed that silently produced the wrong
        # state is caught at freeze (surfaced as `seed_failed` — the seed's own content did not
        # produce what its own sentinel expects, a deterministic authoring fault) rather than
        # first noticed at the scheduler's first `reset`, long after `build.json` already
        # recorded success.
        sentinel_dbname = (
            baseline_dbname if process.engine is ManagedEngine.POSTGRES else None
        )
        try:
            if not check_sentinel(
                store,
                engine=process.engine,
                host="localhost",
                port=port,
                dbname=sentinel_dbname,
                credentials=sentinel_credentials(
                    process.engine, credentials, login=login
                ),
                sql_runner=context.sql_runner,
                redis_runner=context.redis_runner,
                rabbitmq_inspector=context.rabbitmq_inspector,
                process_name=process.name,
                stage="baseline",
            ):
                raise ProcessRuntimeError(
                    "baseline",
                    "seed_failed",
                    f"{process.name}: sentinel check failed against the freshly seeded baseline",
                    process=process.name,
                    domain=FailureDomain.ENVIRONMENT,
                )
        finally:
            # Whether the sentinel passed or not, the login can no longer log in.
            retire_login(
                login,
                port=port,
                credentials=credentials,
                sql_runner=context.sql_runner,
                process_name=process.name,
            )

        row_counts: dict[str, int] = {}
        seed_digest: dict[str, str] = {}
        baseline_reference = ""
        result_handle: SpawnedWorldProcess | None = None
        if strategy is BaselineStrategy.TEMPLATE_DATABASE:
            if (
                process.engine is ManagedEngine.POSTGRES
                and context.require_declared_user
            ):
                _make_harness_tables(
                    port=port,
                    credentials=credentials,
                    baseline_db=baseline_dbname,
                    sql_runner=context.sql_runner,
                    process_name=process.name,
                )
            if process.engine is ManagedEngine.POSTGRES:
                row_counts = _measure_postgres_row_counts(
                    host="localhost",
                    port=port,
                    credentials=credentials,
                    dbname=baseline_dbname,
                    sql_runner=context.sql_runner,
                    process_name=process.name,
                )
                # Read now: once sealed, the template takes no connections.
                seed_digest = sealed_seed_digest(
                    host="localhost",
                    port=port,
                    credentials=credentials,
                    dbname=baseline_dbname,
                )
            if (
                process.engine is ManagedEngine.POSTGRES
                and context.require_declared_user
            ):
                _grant_world_role_group(
                    port=port,
                    credentials=credentials,
                    baseline_db=baseline_dbname,
                    sql_runner=context.sql_runner,
                    process_name=process.name,
                    door=has_world_door(manifest),
                )
            if process.engine is ManagedEngine.POSTGRES:
                _refuse_other_sessions(
                    port=port,
                    credentials=credentials,
                    baseline_db=baseline_dbname,
                    sql_runner=context.sql_runner,
                    process_name=process.name,
                )
            # Sealed: marked a TEMPLATE and closed to new connections, so nothing can write into
            # it after this — "the sealed post-migrate+seed datastore state" (glossary, "Baseline").
            _call_sql(
                context.sql_runner,
                stage="baseline",
                process_name=process.name,
                host="localhost",
                port=port,
                user=credentials.username,
                password=credentials.password,
                dbname="postgres",
                statement=(
                    f'ALTER DATABASE "{baseline_dbname}" WITH IS_TEMPLATE true '
                    "ALLOW_CONNECTIONS false"
                ),
            )
            baseline_reference = baseline_dbname
            result_handle = (
                handle  # stays running — job-shared for the rest of the job.
            )
        elif strategy is BaselineStrategy.DATADIR_COPY:
            if process.engine is ManagedEngine.POSTGRES:
                row_counts = _measure_postgres_row_counts(
                    host="localhost",
                    port=port,
                    credentials=credentials,
                    dbname=baseline_dbname,
                    sql_runner=context.sql_runner,
                    process_name=process.name,
                )
            if process.engine is ManagedEngine.REDIS:
                # Q1, p6-review-r3 (MAJOR): `redis_daemon_argv` disables save points (`--save
                # ""`), so a plain SIGTERM shutdown persists nothing — without an explicit
                # synchronous `SAVE` first, the copied data dir below is an empty baseline.
                _call_redis(
                    context.redis_runner,
                    stage="baseline",
                    process_name=process.name,
                    host="localhost",
                    port=port,
                    command=["SAVE"],
                )
            # M7, p6-review-r1: waits for the engine to actually exit before the snapshot copy
            # below — a bare `terminate()` only sends SIGTERM, and postgres's smart shutdown may
            # not have even started, let alone finished, by the next line. Q12, p6-review-r3: a
            # longer wait for rabbitmq — its broker shutdown routinely exceeds the 5s default and
            # a SIGKILL mid-mnesia-write would seal a corrupt snapshot.
            _terminate_and_wait(
                handle.handle,
                timeout=(
                    _RABBITMQ_TERMINATE_WAIT_SECONDS
                    if process.engine is ManagedEngine.RABBITMQ
                    else _TERMINATE_WAIT_SECONDS
                ),
            )
            baseline_dir = _datadir_copy_baseline_path(
                context.work_directory, process.name
            )
            try:
                if baseline_dir.exists():
                    shutil.rmtree(baseline_dir)
                (context.copy or _copytree_preserving_symlinks)(data_dir, baseline_dir)
            except (OSError, shutil.Error) as exc:
                # N9, p6-review-r2 (MAJOR): §4.6 — this IS the "baseline/seal copies" half of the
                # mapping; sealing the very first snapshot every world clones/resets from is a
                # filesystem operation, not a store-command seam B5 already typed.
                raise ProcessRuntimeError(
                    "baseline",
                    "store_statement_failed",
                    f"{process.name}: sealing the datadir_copy baseline: {exc}",
                    process=process.name,
                    domain=FailureDomain.INFRASTRUCTURE,
                ) from exc
            baseline_reference = str(baseline_dir)
            # `result_handle` stays `None` — every world starts its OWN engine instance from this
            # snapshot (`_seal_world_store`'s `DATADIR_COPY` branch), never this bootstrap one.

        record = StoreBaselineRecord(
            capability=store.capability,
            process_name=process.name,
            engine=process.engine,
            strategy=strategy,
            inputs_digest=store.baseline.inputs_digest,
            baseline_reference=baseline_reference,
            row_counts=row_counts,
            seed_digest=seed_digest,
            declared_roles=tuple(declared_roles),
        )
        return record, result_handle
    except BaseException:
        # N4, p6-review-r2 (MAJOR): any raise between spawn and the successful return (a readiness
        # timeout, a bad seed file, a failing freeze-time sentinel) used to leave THIS store's own
        # just-spawned engine live and referenced NOWHERE — `freeze_baseline`'s own loop never
        # even sees `handle` when this function raises instead of returning. Best-effort:
        # `DATADIR_COPY`'s own success path has usually already terminated it by this point, and
        # `_terminate_and_wait` tolerates an already-dead handle.
        _terminate_and_wait(handle.handle)
        raise


# --- §4.2/§4 world clone + reset -----------------------------------------------------------------


def _seal_world_store(
    manifest: EnvironmentBundleV2,
    process: ManagedProcess,
    store: StoreEntry | None,
    record: StoreBaselineRecord | None,
    *,
    world_index: int,
    context: SpawnContext,
) -> SpawnedWorldProcess | None:
    """Drives ONE world's managed store to the sealed baseline, per §4.2 — shared by the FIRST
    clone (`ProcessRuntimeProvider._ensure_world`) and every later `reset_world`; the caller is
    expected to have already terminated any existing per-world handle for `process.name` before
    calling this again. Returns the new per-world `SpawnedWorldProcess` for a per-world engine
    (`datadir_copy`/`empty`/no-entry), or `None` for a job-shared `template_database` engine —
    nothing new to spawn there, only its logical `wN` database changes.
    """
    port = context.port_plan.port_for(process.name, world_index)
    data_dir = managed_engine_data_dir(
        context.work_directory, process.name, world_index=world_index
    )
    credentials = context.credentials.get(process.name)
    strategy = store.baseline.strategy if store is not None else None

    if strategy is BaselineStrategy.TEMPLATE_DATABASE:
        if record is None:
            raise ProcessRuntimeError(
                "reset",
                _INTERNAL_INVARIANT_VIOLATED,
                f"{process.name}: template_database has no frozen baseline record",
                process=process.name,
            )
        credentials = _require_credentials(
            credentials, stage="reset", process_name=process.name
        )
        # No spawn on this branch (the job-shared engine is already running, and already went
        # through B4's wait once at freeze/first-clone time) — nothing new to wait on here.
        _reset_template_database(
            host="localhost",
            port=port,
            credentials=credentials,
            world_db=f"w{world_index}",
            template_db=record.baseline_reference,
            sql_runner=context.sql_runner,
            process_name=process.name,
            isolate=context.require_declared_user,
            role=world_role(credentials, world_index)
            if context.require_declared_user
            else None,
            door=door_role(credentials, world_index)
            if context.require_declared_user and has_world_door(manifest)
            else None,
            reader=reader_role(credentials, world_index)
            if has_world_reader(manifest)
            else None,
            declared_roles=record.declared_roles,
        )
        return None

    if strategy is BaselineStrategy.DATADIR_COPY:
        # R1, p6-review-r4 (known defect, disclosed rather than redesigned this phase): for
        # rabbitmq specifically, this branch restores the mnesia DIRECTORY but not a schema
        # rabbitmq will actually adopt — mnesia data is node-name-bound and per-world node names
        # must stay distinct for epmd (see `rabbitmq_daemon_env`'s docstring), so a rabbitmq
        # `datadir_copy` baseline boots correctly in world 0 only. Recorded follow-up: a
        # definitions-export restore via `default_rabbitmq_definitions_importer`.
        if record is None:
            raise ProcessRuntimeError(
                "reset",
                _INTERNAL_INVARIANT_VIOLATED,
                f"{process.name}: datadir_copy has no frozen baseline record",
                process=process.name,
            )
        try:
            if data_dir.exists():
                shutil.rmtree(data_dir)
            # No pre-`mkdir` here (unlike the fallback branch below) — `copytree`-shaped `copy`
            # creates its own destination and raises `FileExistsError` if it is already there.
            (context.copy or _copytree_preserving_symlinks)(
                Path(record.baseline_reference), data_dir
            )
        except (OSError, shutil.Error) as exc:
            # N9, p6-review-r2 (MAJOR): restoring a world's engine from its sealed baseline
            # snapshot is itself an infrastructure operation (§4.6) — the "baseline/seal copies"
            # half of the mapping, same class `_freeze_one_store`'s own snapshot copy got.
            raise ProcessRuntimeError(
                "reset",
                "store_statement_failed",
                f"{process.name}: restoring the datadir_copy baseline: {exc}",
                process=process.name,
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc
        new_handle = spawn_managed_process(
            process,
            port=port,
            data_dir=data_dir,
            credentials=credentials,
            runner=context.runner,
            sync_run=context.sync_run,
            user_resolver=context.user_resolver,
            require_declared_user=context.require_declared_user,
            chown=context.chown,
            world_index=world_index,
        )
        # B4, p6-review-r1: fresh spawn from a just-restored data directory — the next line talks
        # to it immediately.
        _wait_for_store_ready(
            manifest, process, port=port, context=context, handle=new_handle
        )
        if process.engine is ManagedEngine.POSTGRES:
            credentials = _require_credentials(
                credentials, stage="reset", process_name=process.name
            )
            world_db = f"w{world_index}"
            baseline_dbname = _template_database_name(process.name)
            # §2b: "under `datadir_copy` the provisioner configures each per-world engine's
            # database to `w<N>` as well — one rule, both strategies." The copied dir's own
            # database still carries `_freeze_one_store`'s bootstrap name; renamed here, once per
            # world, never touching the pristine snapshot every OTHER world/reset still copies from.
            _call_sql(
                context.sql_runner,
                stage="reset",
                process_name=process.name,
                host="localhost",
                port=port,
                user=credentials.username,
                password=credentials.password,
                dbname="postgres",
                statement=f'ALTER DATABASE "{baseline_dbname}" RENAME TO "{world_db}"',
            )
        return new_handle

    # `empty` strategy, or no `seed.stores` entry at all: no baseline snapshot exists to copy back
    # in (`freeze_baseline` never ran for it — §5.3's "no-op capture" / §2b's per-world default),
    # so this always starts the engine over a WIPED, empty data directory — unconditionally, since
    # a bare restart alone cannot be trusted to flush every engine (rabbitmq persists to disk
    # regardless of redis's own `--save ""`). An explicit `empty` store then re-applies its own
    # seed_files on top — every clone/reset is where its declared initial state actually gets
    # (re)established, since freeze deliberately skipped it.
    try:
        if data_dir.exists():
            shutil.rmtree(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # N9, p6-review-r2 (MAJOR): a bare wipe-and-recreate of this process/data-dir setup, same
        # class as `spawn_managed_process`'s own boundary.
        raise ProcessRuntimeError(
            "reset",
            "spawn_failed",
            f"{process.name}: preparing {data_dir}: {exc}",
            process=process.name,
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc
    handle = spawn_managed_process(
        process,
        port=port,
        data_dir=data_dir,
        credentials=credentials,
        runner=context.runner,
        sync_run=context.sync_run,
        user_resolver=context.user_resolver,
        require_declared_user=context.require_declared_user,
        chown=context.chown,
    )
    # B4, p6-review-r1: fresh spawn over a wiped data directory — the CREATE DATABASE/apply_
    # store_seed below talk to it immediately.
    _wait_for_store_ready(manifest, process, port=port, context=context, handle=handle)
    if store is not None and strategy is BaselineStrategy.EMPTY:
        dbname = f"w{world_index}" if process.engine is ManagedEngine.POSTGRES else ""
        if process.engine is ManagedEngine.POSTGRES:
            credentials = _require_credentials(
                credentials, stage="reset", process_name=process.name
            )
            _call_sql(
                context.sql_runner,
                stage="reset",
                process_name=process.name,
                host="localhost",
                port=port,
                user=credentials.username,
                password=credentials.password,
                dbname="postgres",
                statement=f'CREATE DATABASE "{dbname}"',
            )
        if context.bundle_dir is None:
            # Same invariant `freeze_baseline` guards explicitly — a silent `Path()` (cwd) fallback
            # here would resolve `seed_files` against the wrong directory instead of failing typed.
            raise ProcessRuntimeError(
                "reset",
                _INTERNAL_INVARIANT_VIOLATED,
                "SpawnContext.bundle_dir is required to re-seed an empty-strategy store",
                process=process.name,
            )
        # Every world database made from the store's own files: the same restricted login and checks as a baseline.
        login = seed_store_safely(
            store,
            engine=process.engine,
            bundle_dir=context.bundle_dir,
            port=port,
            dbname=dbname,
            credentials=credentials,
            process_name=process.name,
            sync_run=context.sync_run,
            sql_runner=context.sql_runner,
            user=handle.uid,
            group=handle.gid,
            rabbitmq_import=context.rabbitmq_import,
            source_digest=manifest.provenance.source_digest,
            generic_artifact_root=context.generic_artifact_root,
            complete=(manifest.metadata or {}).get(HARNESS_TABLES_KEY)
            == HARNESS_TABLES_COMPLETE,
        )
        retire_login(
            login,
            port=port,
            credentials=credentials,
            sql_runner=context.sql_runner,
            process_name=process.name,
        )
    return handle


# A found way to more rights: (database, what was found, its fingerprint).
SeedEscalation = tuple[str, str, str]


def _seed_escalations(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
) -> tuple[set[SeedEscalation], set[SeedEscalation]]:
    """What the databases hold now that could give more rights than a world's role has: (on the harness's own roles,
    everything else)."""
    queries = seed_escalation_queries(WORLD_ROLE_GROUP)

    def found(dbname: str, statement: str) -> set[SeedEscalation]:
        rows = _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=dbname,
            statement=statement,
            read_only=True,
        )
        return {
            (dbname, str(row[0]), str(row[1]) if len(row) > 1 else "")
            for row in rows or []
            if row
        }

    # Code that runs with rights its caller lacks is refused whoever made it: the migrations' login cannot make it,
    # so only the seed or a superuser can have.
    ours = (
        found("postgres", queries.our_roles)
        | found("postgres", queries.code)
        | found(baseline_db, queries.code)
        | found(baseline_db, queries.harness_tables)
    )
    others = found("postgres", queries.other_roles)
    return ours, others


# The seed's marker table as the bundle's prefix makes it; a harness table like the others.
_SENTINEL_DDL = (
    "CREATE TABLE IF NOT EXISTS public.harness_seed_sentinel (id text PRIMARY KEY);\n"
)
# Each harness table's whole shape, by engine port, as the harness's own statements make it on that engine.
_HARNESS_SHAPES: dict[int, dict[str, dict[tuple[str, str], str]]] = {}
_HARNESS_TABLE = (
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    f"WHERE n.nspname = 'public' AND c.relkind = 'r' AND {HARNESS_RELNAME}"
)
_HARNESS_RELATION = (
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    f"WHERE n.nspname = 'public' AND c.relkind <> 'i' AND {HARNESS_RELNAME}"
)
# One row per part of a harness relation that decides what reading or writing it does: (relation, kind, key, value).
# The relation itself (its kind, whether logged, replica identity, row security, grants, partitioning), and for a
# table: each column (type, NOT NULL, default, generated, identity, collation), every constraint (its full definition:
# NOT VALID, deferrable, exclusion, what it references), every foreign key that references it from anywhere, every
# index, trigger, rule, row policy and statistics object, and what it inherits or is inherited by. Names the database
# makes up are left out. The harness's own statements, run in a scratch database, are the shape every one must have.
_HARNESS_SHAPE = (
    "SELECT c.relname::text, 'relation', '', 'kind ' || c.relkind::text || ' persistence ' || c.relpersistence::text"
    " || ' replica identity ' || c.relreplident::text || ' row security ' || c.relrowsecurity::text || '/'"
    " || c.relforcerowsecurity::text || ' partition ' || c.relispartition::text || ' grants '"
    f" || coalesce(c.relacl::text, '') FROM pg_class c {_HARNESS_RELATION} "
    # A sequence's parameters and the column that owns it: one of another's, or of no column, stays writable.
    "UNION ALL SELECT c.relname::text, 'sequence', '', format_type(q.seqtypid, NULL) || ' start ' || q.seqstart::text"
    " || ' increment ' || q.seqincrement::text || ' min ' || q.seqmin::text || ' max ' || q.seqmax::text"
    " || ' cache ' || q.seqcache::text || ' cycle ' || q.seqcycle::text || ' owned by ' || coalesce((SELECT"
    " t.relname::text || '.' || ta.attname::text FROM pg_depend d JOIN pg_class t ON t.oid = d.refobjid"
    " JOIN pg_attribute ta ON ta.attrelid = d.refobjid AND ta.attnum = d.refobjsubid"
    " WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype IN ('a', 'i')), 'no column') "
    f"FROM pg_sequence q JOIN pg_class c ON c.oid = q.seqrelid {_HARNESS_RELATION} "
    "UNION ALL SELECT c.relname::text, 'column', a.attname::text, format_type(a.atttypid, a.atttypmod) "
    "|| CASE WHEN a.attnotnull THEN ' not null' ELSE '' END "
    "|| coalesce(' default ' || pg_get_expr(d.adbin, d.adrelid), '') "
    "|| CASE WHEN a.attgenerated <> '' THEN ' generated ' || a.attgenerated::text ELSE '' END "
    "|| CASE WHEN a.attidentity <> '' THEN ' identity ' || a.attidentity::text ELSE '' END "
    "|| CASE WHEN a.attcollation <> ty.typcollation THEN ' collate ' || coalesce(co.collname::text, '') ELSE '' END "
    "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_type ty ON ty.oid = a.atttypid "
    "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
    f"LEFT JOIN pg_collation co ON co.oid = a.attcollation {_HARNESS_TABLE} "
    "AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION ALL SELECT c.relname::text, 'constraint', k.contype::text || ' ' || pg_get_constraintdef(k.oid), '' "
    f"FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid {_HARNESS_TABLE} "
    "UNION ALL SELECT c.relname::text, 'foreign key from', k.conrelid::regclass::text || ' '"
    " || pg_get_constraintdef(k.oid), '' "
    f"FROM pg_constraint k JOIN pg_class c ON c.oid = k.confrelid {_HARNESS_TABLE} AND k.contype = 'f' "
    "UNION ALL SELECT c.relname::text, 'index', "
    "regexp_replace(pg_get_indexdef(i.indexrelid), '^CREATE (UNIQUE )?INDEX \\S+ ON ', 'CREATE \\1INDEX ON '), '' "
    f"FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid {_HARNESS_TABLE} "
    "UNION ALL SELECT c.relname::text, 'trigger', "
    "regexp_replace(pg_get_triggerdef(t.oid), '^CREATE (CONSTRAINT )?TRIGGER \\S+ ', 'CREATE \\1TRIGGER ')"
    " || ' enabled ' || t.tgenabled::text, '' "
    f"FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid {_HARNESS_TABLE} AND NOT t.tgisinternal "
    "UNION ALL SELECT c.relname::text, 'rule', r.rulename::text || ' ' || pg_get_ruledef(r.oid), '' "
    f"FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class {_HARNESS_TABLE} "
    "UNION ALL SELECT c.relname::text, 'policy', p.polname::text || ' ' || p.polcmd::text || ' '"
    " || coalesce(pg_get_expr(p.polqual, p.polrelid), '') || ' ' || coalesce(pg_get_expr(p.polwithcheck, p.polrelid),"
    " ''), '' "
    f"FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid {_HARNESS_TABLE} "
    "UNION ALL SELECT c.relname::text, 'statistics', coalesce(pg_get_statisticsobjdef_columns(x.oid), ''), '' "
    f"FROM pg_statistic_ext x JOIN pg_class c ON c.oid = x.stxrelid {_HARNESS_TABLE} "
    "UNION ALL SELECT c.relname::text, 'inherits', i.inhparent::regclass::text, '' "
    f"FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid {_HARNESS_TABLE} "
    "UNION ALL SELECT c.relname::text, 'inherited by', i.inhrelid::regclass::text, '' "
    f"FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhparent {_HARNESS_TABLE}"
)


# A schema named like one of the harness's roles (first on that role's own search path, "$user"), or a harness-named
# relation anywhere but `public`: either could stand in for the harness's own tables in a session not pinned.
def _harness_names_elsewhere() -> str:
    return (
        "SELECT 'schema ' || n.nspname::text || ' is named like one of the harness''s roles' FROM pg_namespace n "
        f"WHERE n.nspname ~ '^({WORLD_ROLE_PREFIX}|{STORE_ROLE_PREFIX}|{DOOR_ROLE_PREFIX}|{LOG_ROLE_PREFIX})[0-9]+$' "
        f"OR n.nspname IN ('{MIGRATOR_ROLE}', '{WORLD_ROLE_GROUP}', '{DOOR_ROLE_GROUP}', '{LOG_ROLE_GROUP}') "
        "UNION ALL SELECT 'relation ' || n.nspname::text || '.' || c.relname::text || ' is named like a harness "
        "table outside public' FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE {HARNESS_RELNAME} AND n.nspname <> 'public' AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
        "AND n.nspname NOT LIKE 'pg\\_%'"
    )


def _shape_items(rows: Any) -> dict[str, dict[tuple[str, str], str]]:
    shape: dict[str, dict[tuple[str, str], str]] = {}
    for row in rows or []:
        if len(row) == 4:
            shape.setdefault(str(row[0]), {})[(str(row[1]), str(row[2]))] = str(row[3])
    return shape


def _harness_table_shapes(
    *,
    port: int,
    credentials: EngineCredentials,
    sql_runner: SqlRunner,
    process_name: str,
) -> dict[str, dict[tuple[str, str], str]]:
    """Each harness table's whole shape, read from a scratch database the harness's own statements made on this
    engine (so every part is the engine's own spelling); made once per engine."""
    if port in _HARNESS_SHAPES:
        return _HARNESS_SHAPES[port]
    from .actors import ACTORS_DDL
    from .bundle_author_v2 import _TOOL_TRACE_DDL

    scratch = f"alk_shape_{secrets.token_hex(6)}"

    def run(dbname: str, statement: str, read_only: bool = False) -> Any:
        return _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=dbname,
            statement=statement,
            read_only=read_only,
        )

    run("postgres", f'CREATE DATABASE "{scratch}" TEMPLATE "template0"')
    try:
        run(scratch, _TOOL_TRACE_DDL + ACTORS_DDL + _SENTINEL_DDL)
        shapes = _shape_items(run(scratch, _HARNESS_SHAPE, read_only=True))
    finally:
        run("postgres", f'DROP DATABASE IF EXISTS "{scratch}"')
    _HARNESS_SHAPES[port] = shapes
    return shapes


# Additive harness table parts introduced after `HARNESS_TABLES_COMPLETE` was first sealed into bundles: a bundle
# sealed earlier may omit them, while any bundle that defines them must still match their exact shape.
_OPTIONAL_HARNESS_PARTS: frozenset[tuple[str, str, str]] = frozenset(
    {
        ("_alk_tool_trace", "column", "sqlstate"),
    }
)


def _harness_shape_problems(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
    complete: bool = False,
) -> list[str]:
    """Each way a harness table differs from what the harness's own statements make: the door and the checks write
    and read it as they made it, so a column of another type (a text `ok` stores a failed call as 'false'), a foreign
    key that lets a world row's delete cascade into the log, or any other constraint, index or default the harness
    does not make refuses the build. A part the harness added later may be missing only in a bundle sealed before it
    was kept; a bundle that says its migration makes them all (``complete``) must match exactly."""
    shapes = _harness_table_shapes(
        port=port,
        credentials=credentials,
        sql_runner=sql_runner,
        process_name=process_name,
    )
    found = _shape_items(
        _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=baseline_db,
            statement=_HARNESS_SHAPE,
            read_only=True,
        )
    )
    problems = [
        str(row[0])
        for row in _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=baseline_db,
            statement=_harness_names_elsewhere(),
            read_only=True,
        )
        or []
        if row
    ]
    if complete:
        for table in sorted(set(found) - set(shapes)):
            problems.append(
                f"relation public.{table} is named like a harness table, which the harness never makes"
            )
    for table, made in shapes.items():
        have = found.get(table)
        if have is None:
            if complete:
                problems.append(
                    f"harness table public.{table} is missing, which the harness makes"
                )
            continue
        for (kind, key), value in have.items():
            if (kind, key) not in made:
                problems.append(
                    f"harness table public.{table} has {kind} {key} {value}".rstrip()
                    + ", which the harness never makes"
                )
            elif made[(kind, key)] != value:
                problems.append(
                    f"harness table public.{table} has {kind} {key} {value}".replace(
                        "  ", " "
                    )
                    + f", which the harness makes as {made[(kind, key)]}"
                )
        if complete:
            for kind, key in sorted(set(made) - set(have)):
                if (table, kind, key) in _OPTIONAL_HARNESS_PARTS:
                    continue
                problems.append(
                    f"harness table public.{table} lacks {kind} {key}, which the harness makes"
                )
    return sorted(problems)


# The action log's `outcome` as an older harness made it (committed unless said otherwise), made today's: no default.
_OLDER_OUTCOME_COLUMN = (
    "DO $$ BEGIN IF EXISTS (SELECT FROM pg_attribute a JOIN pg_attrdef d ON d.adrelid = a.attrelid "
    "AND d.adnum = a.attnum WHERE a.attrelid = to_regclass('public._alk_tool_trace') AND a.attname = 'outcome' "
    "AND a.attnotnull AND a.atttypid = 'text'::regtype "
    "AND pg_get_expr(d.adbin, d.adrelid) = $q$'committed'::text$q$) THEN "
    "ALTER TABLE public._alk_tool_trace ALTER COLUMN outcome DROP DEFAULT, ALTER COLUMN outcome DROP NOT NULL; "
    "END IF; END $$"
)


def _adopt_harness_tables(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
    complete: bool = False,
) -> None:
    """After the migrations, which make the harness's own tables (the bundle's prefix) as the migrations' login: each
    `_alk_*` table must run no code of anyone's, and is then the superuser's, so nothing the migrations made can
    change it or act through it. A table that runs code refuses the build, whoever made it."""

    def run(statement: str, read_only: bool = False) -> Any:
        return _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=baseline_db,
            statement=statement,
            read_only=read_only,
        )

    found = [
        str(row[0])
        for row in run(HARNESS_TABLES_WITH_CODE, read_only=True) or []
        if row
    ]
    if not found:
        # A bundle made before outcomes lost their default: its log, exactly as the older harness made it, takes
        # today's column.
        run(_OLDER_OUTCOME_COLUMN)
    found += _harness_shape_problems(
        port=port,
        credentials=credentials,
        baseline_db=baseline_db,
        sql_runner=sql_runner,
        process_name=process_name,
        complete=complete,
    )
    if found:
        raise ProcessRuntimeError(
            "baseline",
            "seed_failed",
            seed_escalation_reason(process_name, found, made_by="migrations"),
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        )
    # Tables first: a sequence a table owns moves with it, and one that is linked to a table cannot be moved alone.
    run(
        "DO $$ DECLARE r record; BEGIN FOR r IN SELECT c.oid, c.relkind FROM pg_class c "
        f"JOIN pg_namespace n ON n.oid = c.relnamespace WHERE {HARNESS_RELNAME} "
        "AND c.relkind IN ('r', 'S') AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
        "AND n.nspname NOT LIKE 'pg\\_%' ORDER BY c.relkind DESC LOOP "
        "IF (SELECT relowner FROM pg_class WHERE oid = r.oid) <> "
        "(SELECT oid FROM pg_roles WHERE rolname = current_user) THEN "
        "EXECUTE format('ALTER %s %s OWNER TO CURRENT_USER', "
        "CASE r.relkind WHEN 'r' THEN 'TABLE' ELSE 'SEQUENCE' END, r.oid::regclass); END IF; END LOOP; END $$"
    )


# A seed may create roles only where a CREATEROLE login needs ADMIN OPTION to grant a role (Postgres 16 and later).
_SEED_ROLES_SERVER = "current_setting('server_version_num')::int >= 160000"


def migrator_credentials(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
) -> EngineCredentials:
    """Make (or refresh) the migrations' login with a new password and let it create in the superuser's baseline and
    its `public`, and (Postgres 16 and later) create NOLOGIN roles checked after the seed. It is no superuser and can
    make no database or superuser/createdb/replication role: a migration that needs more is refused by Postgres
    itself."""
    password = secrets.token_hex(24)

    def run(dbname: str, statement: str) -> None:
        _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=dbname,
            statement=statement,
        )

    run(
        "postgres",
        f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{MIGRATOR_ROLE}') "
        f'THEN CREATE ROLE "{MIGRATOR_ROLE}"; END IF; '
        # The group a release's seed grants its attached servers' tables to, which the seed's login cannot make.
        f"IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{READER_ROLE}') "
        f'THEN CREATE ROLE "{READER_ROLE}" NOLOGIN; END IF; '
        f"IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{DECLARED_ROLES_MARKER}') "
        f'THEN CREATE ROLE "{DECLARED_ROLES_MARKER}" NOLOGIN; END IF; END $$',
    )
    # Whatever an earlier build's files set on the login (`ALTER ROLE ... SET`), gone before these run.
    run("postgres", _without_settings(MIGRATOR_ROLE))
    run(
        "postgres",
        # BYPASSRLS while the store's files run, as the superuser's load did: a table that forces row security still
        # takes the seed's rows. Taken away again before anything is checked (`seed_store_safely`).
        f'ALTER ROLE "{MIGRATOR_ROLE}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION BYPASSRLS '
        f"PASSWORD {_literal(password)}",
    )
    # The database and its `public` stay the superuser's (since Postgres 15 `public` belongs to whoever owns the
    # database): the migrations may create schemas, trusted extensions and objects in `public`, never drop or alter
    # what they do not own there, a harness table included.
    run(
        "postgres",
        f'GRANT CONNECT, CREATE, TEMPORARY ON DATABASE "{baseline_db}" TO "{MIGRATOR_ROLE}"',
    )
    # A data load (`pg_dump --data-only`, `--disable-triggers`) suspends triggers and foreign-key checks with replica
    # mode: in the login's own session only, and every check runs after the seed (Postgres 15 and later).
    run(
        "postgres",
        "DO $$ BEGIN IF current_setting('server_version_num')::int >= 150000 THEN "
        f"EXECUTE 'GRANT SET ON PARAMETER session_replication_role TO \"{MIGRATOR_ROLE}\"'; END IF; END $$",
    )
    run(baseline_db, f'GRANT USAGE, CREATE ON SCHEMA public TO "{MIGRATOR_ROLE}"')
    # Postgres 16 and later only: CREATEROLE while the migrations and the seed run, so they can create NOLOGIN roles
    # (taken away again in `seed_store_safely`). Before 16 CREATEROLE can grant itself any non-superuser role, so
    # the login stays NOCREATEROLE there. On a rebuild in the same cluster, roles created by an earlier build's
    # migrator are recorded on DECLARED_ROLES_MARKER; the migrator gets ADMIN OPTION on them for the same window.
    run(
        "postgres",
        f"DO $$ DECLARE r record; BEGIN IF {_SEED_ROLES_SERVER} THEN "
        f'ALTER ROLE "{MIGRATOR_ROLE}" CREATEROLE; FOR r IN '
        "SELECT role.rolname AS grp FROM pg_auth_members a "
        "JOIN pg_authid role ON role.oid = a.roleid "
        "JOIN pg_roles m ON m.oid = a.member "
        "JOIN pg_roles gr ON gr.oid = a.grantor "
        f"WHERE m.rolname = '{DECLARED_ROLES_MARKER}' AND gr.rolname = current_user "
        f"AND NOT {harness_role_sql('role')} AND role.rolname NOT LIKE 'pg\\_%' LOOP "
        f"EXECUTE format('GRANT %I TO %I WITH ADMIN OPTION', r.grp, '{MIGRATOR_ROLE}'); "
        "END LOOP; END IF; END $$",
    )
    return EngineCredentials(MIGRATOR_ROLE, password)


# The harness's tables a trial writes: the bundle's own statements leave them empty, so whatever is in them before the
# first trial was planted there (a committed call no agent made, a key that makes a retry read as a repeat).
_RUNTIME_HARNESS_TABLES = (
    "_alk_tool_trace",
    "_alk_action_keys",
    "_alk_trial_faults",
    "_alk_worker_stops",
    "_alk_worker_runs",
)


def _settle_harness_rows(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
    bundle_dir: Path,
    made_by: str,
) -> None:
    """The harness's tables hold only what the harness itself writes: each table a trial writes is emptied, the actors
    are written again from the bundle's own definitions, and the seed's marker must hold exactly its one row. Run as
    the harness, after the tables are its own."""
    from .actors import ACTORS_DDL, actors_seed, load_actors

    def run(statement: str, read_only: bool = False) -> Any:
        return _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=baseline_db,
            statement=statement,
            read_only=read_only,
        )

    names = ", ".join(f"'public.{table}'" for table in _RUNTIME_HARNESS_TABLES)
    run(
        "DO $$ DECLARE r regclass; BEGIN FOR r IN SELECT to_regclass(t) FROM unnest(ARRAY["
        f"{names}]) AS t WHERE to_regclass(t) IS NOT NULL LOOP "
        "EXECUTE format('TRUNCATE TABLE %s RESTART IDENTITY', r); END LOOP; END $$"
    )
    if (
        run("SELECT to_regclass('public._alk_actors') IS NOT NULL", read_only=True)
        or [(False,)]
    )[0][0] is True:
        rows = actors_seed(load_actors(bundle_dir))[len(ACTORS_DDL) :]
        run("TRUNCATE TABLE public._alk_actors" + (";\n" + rows if rows else ""))
    held = None
    if (
        run(
            "SELECT to_regclass('public.harness_seed_sentinel') IS NOT NULL",
            read_only=True,
        )
        or [(False,)]
    )[0][0]:
        marker = run(
            "SELECT coalesce(array_agg(id ORDER BY id), '{}')::text FROM public.harness_seed_sentinel",
            read_only=True,
        )
        held = marker[0][0] if marker and marker[0] else None
    if held is not None and held != "{ready}":
        raise ProcessRuntimeError(
            "baseline",
            "seed_failed",
            seed_escalation_reason(
                process_name,
                [
                    f"harness table public.harness_seed_sentinel holds {held}, not just ready"
                ],
                made_by,
            ),
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        )


# Every membership of a harness role not granted by the harness superuser, and any superuser-granted membership
# outside its own group (other than alk_wN in a role still admin'd by the migrator), revoked.
_NORMALISE_MEMBERSHIPS = (
    "DO $$ DECLARE r record; BEGIN FOR r IN "
    "SELECT m.rolname AS member, g.rolname AS grp, gr.rolname AS grantor "
    "FROM pg_auth_members a "
    "JOIN pg_roles m ON m.oid = a.member "
    "JOIN pg_roles g ON g.oid = a.roleid "
    "JOIN pg_roles gr ON gr.oid = a.grantor "
    f"WHERE ({harness_role_sql('m')} AND gr.rolname <> current_user) "
    f"OR (m.rolname = '{MIGRATOR_ROLE}' AND g.rolname NOT LIKE 'pg\\_%') "
    "OR (gr.rolname = current_user AND ("
    f"(m.rolname ~ '^{WORLD_ROLE_PREFIX}[0-9]+$' AND g.rolname <> '{WORLD_ROLE_GROUP}' "
    "AND NOT EXISTS (SELECT 1 FROM pg_auth_members am "
    "JOIN pg_roles mg ON mg.oid = am.member JOIN pg_roles mgr ON mgr.oid = am.grantor "
    f"WHERE am.roleid = g.oid AND mgr.rolname = current_user "
    f"AND (mg.rolname = '{DECLARED_ROLES_MARKER}' OR (mg.rolname = '{MIGRATOR_ROLE}' AND am.admin_option)))) "
    f"OR (m.rolname ~ '^{STORE_ROLE_PREFIX}[0-9]+$' AND g.rolname <> '{WORLD_ROLE_GROUP}') "
    f"OR (m.rolname ~ '^{LOG_ROLE_PREFIX}[0-9]+$' AND g.rolname <> '{LOG_ROLE_GROUP}') "
    f"OR (m.rolname ~ '^{DOOR_ROLE_PREFIX}[0-9]+$' AND g.rolname <> '{DOOR_ROLE_GROUP}') "
    f"OR (m.rolname ~ '^{READER_ROLE_PREFIX}[0-9]+$' AND g.rolname <> '{READER_ROLE}') "
    f"OR (m.rolname IN ('{WORLD_ROLE_GROUP}', '{DOOR_ROLE_GROUP}', '{LOG_ROLE_GROUP}', '{READER_ROLE}') "
    "AND g.rolname NOT LIKE 'pg\\_%' "
    f"AND NOT (m.rolname = '{DOOR_ROLE_GROUP}' AND g.rolname = '{WORLD_ROLE_GROUP}') "
    f"AND NOT (m.rolname = '{WORLD_ROLE_GROUP}' AND g.rolname = '{READER_ROLE}')))) "
    "LOOP EXECUTE format('REVOKE %I FROM %I GRANTED BY %I CASCADE', r.grp, r.member, r.grantor); END LOOP; END $$"
)


def seed_store_safely(
    store: StoreEntry,
    *,
    engine: ManagedEngine,
    bundle_dir: Path,
    port: int,
    dbname: str,
    credentials: EngineCredentials | None,
    process_name: str,
    sync_run: Callable[..., subprocess.CompletedProcess],
    sql_runner: SqlRunner,
    user: int | None = None,
    group: int | None = None,
    rabbitmq_import: RabbitmqDefinitionsImporter = default_rabbitmq_definitions_importer,
    source_digest: str | None = None,
    generic_artifact_root: Path | None = None,
    complete: bool = False,
    declared_roles_out: list[str] | None = None,
) -> EngineCredentials | None:
    """The one way a store's own files reach a database: on Postgres, migrations and seed run as the restricted
    login (`store_login`), the harness's tables are compared with what its own statements make and taken over once
    the migrations ran, and the seed is checked (`_refuse_seed_escalation`) before anything else reads the database.
    Other engines apply their files as before. Returns the restricted login, for any other SQL of the bundle's."""
    postgres = engine is ManagedEngine.POSTGRES and credentials is not None
    if postgres:
        # Roles outlive a build: before anything is checked, every per-world role is in its own group and no other,
        # whatever an older harness granted it.
        _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname="postgres",
            statement=_NORMALISE_MEMBERSHIPS,
        )
    login = store_login(
        store,
        engine=engine,
        port=port,
        credentials=credentials,
        baseline_db=dbname,
        sql_runner=sql_runner,
        process_name=process_name,
    )
    before_seed: set[SeedEscalation] = set()
    try:

        def after_migrations() -> None:
            # What the source's own migrations made: the seed check refuses only what the seed adds or changes.
            _end_sessions_of(
                login,
                port=port,
                credentials=credentials,
                sql_runner=sql_runner,
                process_name=process_name,
            )
            if postgres:
                _adopt_harness_tables(
                    port=port,
                    credentials=credentials,
                    baseline_db=dbname,
                    sql_runner=sql_runner,
                    process_name=process_name,
                    complete=complete,
                )
                _settle_harness_rows(
                    port=port,
                    credentials=credentials,
                    baseline_db=dbname,
                    sql_runner=sql_runner,
                    process_name=process_name,
                    bundle_dir=bundle_dir,
                    made_by="migrations",
                )
                before_seed.update(
                    seed_escalation_snapshot(
                        port=port,
                        credentials=credentials,
                        baseline_db=dbname,
                        sql_runner=sql_runner,
                        process_name=process_name,
                    )
                )

        try:
            apply_store_seed(
                store,
                engine=engine,
                bundle_dir=bundle_dir,
                port=port,
                dbname=dbname,
                credentials=credentials,
                process_name=process_name,
                sync_run=sync_run,
                user=user,
                group=group,
                rabbitmq_import=rabbitmq_import,
                source_digest=source_digest,
                generic_artifact_root=generic_artifact_root,
                after_migrations=after_migrations,
                migration_credentials=login,
            )
        finally:
            if login is not None and credentials is not None:
                _call_sql(
                    sql_runner,
                    stage="baseline",
                    process_name=process_name,
                    host="localhost",
                    port=port,
                    user=credentials.username,
                    password=credentials.password,
                    dbname="postgres",
                    statement=f'ALTER ROLE "{login.username}" NOCREATEROLE NOBYPASSRLS',
                )
                _call_sql(
                    sql_runner,
                    stage="baseline",
                    process_name=process_name,
                    host="localhost",
                    port=port,
                    user=credentials.username,
                    password=credentials.password,
                    dbname="postgres",
                    statement=_without_settings(login.username),
                )
            # No session of the login's outlives its files: none can act after the checks below.
            _end_sessions_of(
                login,
                port=port,
                credentials=credentials,
                sql_runner=sql_runner,
                process_name=process_name,
            )
        if postgres:
            declared_roles = _refuse_seed_escalation(
                port=port,
                credentials=credentials,
                baseline_db=dbname,
                sql_runner=sql_runner,
                process_name=process_name,
                before_seed=before_seed,
                complete=complete,
            )
            if declared_roles_out is not None and declared_roles:
                declared_roles_out.extend(declared_roles)
            if login is not None:
                # Record newly created roles on the harness marker role, then revoke all memberships and ADMIN
                # OPTION from the migrator so no migrator-owned SECURITY DEFINER function can GRANT roles later.
                _call_sql(
                    sql_runner,
                    stage="baseline",
                    process_name=process_name,
                    host="localhost",
                    port=port,
                    user=credentials.username,
                    password=credentials.password,
                    dbname="postgres",
                    statement=(
                        # Below Postgres 16 the migrator created no role, and the columns read here do not exist.
                        f"DO $$ DECLARE r record; kept jsonb; BEGIN IF NOT {_SEED_ROLES_SERVER} THEN RETURN; END IF; "
                        f"{_record_declared_roles_plpgsql(login.username)}"
                        "SELECT coalesce(jsonb_agg(jsonb_build_object("
                        "'grp', role.rolname, 'mbr', m.rolname, "
                        "'inh', a.inherit_option, 'can_set', a.set_option)), '[]'::jsonb) "
                        "INTO kept FROM pg_auth_members a "
                        "JOIN pg_authid role ON role.oid = a.roleid "
                        "JOIN pg_roles m ON m.oid = a.member "
                        "JOIN pg_roles gr ON gr.oid = a.grantor "
                        f"WHERE gr.rolname = {_literal(login.username)} AND NOT a.admin_option "
                        f"AND NOT {harness_role_sql('role')} AND NOT {harness_role_sql('m')} "
                        f"AND m.rolname <> {_literal(login.username)} "
                        "AND role.rolname NOT LIKE 'pg\\_%' AND m.rolname NOT LIKE 'pg\\_%'; "
                        "FOR r IN SELECT role.rolname AS grp, gr.rolname AS grantor FROM pg_auth_members a "
                        "JOIN pg_authid role ON role.oid = a.roleid "
                        "JOIN pg_roles m ON m.oid = a.member "
                        "JOIN pg_roles gr ON gr.oid = a.grantor "
                        f"WHERE m.rolname = {_literal(login.username)} AND role.rolname NOT LIKE 'pg\\_%' LOOP "
                        f"EXECUTE format('REVOKE %I FROM %I GRANTED BY %I CASCADE', r.grp, {_literal(login.username)}, r.grantor); "
                        "END LOOP; "
                        "FOR r IN SELECT x.grp, x.mbr, x.inh, x.can_set "
                        "FROM jsonb_to_recordset(kept) AS x(grp name, mbr name, inh bool, can_set bool) LOOP "
                        "EXECUTE format('GRANT %I TO %I WITH INHERIT %s, SET %s', "
                        "r.grp, r.mbr, CASE WHEN r.inh THEN 'TRUE' ELSE 'FALSE' END, "
                        "CASE WHEN r.can_set THEN 'TRUE' ELSE 'FALSE' END); "
                        "END LOOP; END $$"
                    ),
                )
            _settle_harness_rows(
                port=port,
                credentials=credentials,
                baseline_db=dbname,
                sql_runner=sql_runner,
                process_name=process_name,
                bundle_dir=bundle_dir,
                made_by="seed",
            )
            _call_sql(
                sql_runner,
                stage="baseline",
                process_name=process_name,
                host="localhost",
                port=port,
                user=credentials.username,
                password=credentials.password,
                dbname=dbname,
                statement=_NO_CREATE_IN_WORLD,
            )
            if login is not None:
                # Every check done: the bundle's sentinel is read as the restricted login, never as the harness.
                _call_sql(
                    sql_runner,
                    stage="baseline",
                    process_name=process_name,
                    host="localhost",
                    port=port,
                    user=credentials.username,
                    password=credentials.password,
                    dbname=dbname,
                    statement="DO $$ BEGIN IF to_regclass('public.harness_seed_sentinel') IS NOT NULL THEN "
                    f'GRANT SELECT ON public.harness_seed_sentinel TO "{login.username}"; END IF; END $$',
                )
    except BaseException:
        # A build that fails anywhere after the login was made leaves it unable to log in, holding nothing, and
        # leaves none of the roles that attempt created.
        retire_login(
            login,
            port=port,
            credentials=credentials,
            sql_runner=sql_runner,
            process_name=process_name,
            failed=True,
        )
        raise
    return login


def _record_declared_roles_plpgsql(login_username: str) -> str:
    """PL/pgSQL statements (inside a DO block declaring `r record`) that record on the harness marker every
    non-harness role the migrator `login_username` holds ADMIN on, granted by the current (harness) user: the
    roles this store's seed created. Run before any revoke of the migrator's memberships."""
    return (
        f"IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{DECLARED_ROLES_MARKER}') THEN "
        f'CREATE ROLE "{DECLARED_ROLES_MARKER}" NOLOGIN; END IF; '
        "FOR r IN SELECT role.rolname AS grp FROM pg_auth_members a "
        "JOIN pg_authid role ON role.oid = a.roleid "
        "JOIN pg_roles m ON m.oid = a.member "
        "JOIN pg_roles gr ON gr.oid = a.grantor "
        f"WHERE m.rolname = {_literal(login_username)} AND a.admin_option "
        f"AND gr.rolname = current_user AND NOT {harness_role_sql('role')} "
        "AND role.rolname NOT LIKE 'pg\\_%' "
        # Only a role the seed may keep is recorded: NOLOGIN and no privileged attribute.
        "AND NOT role.rolcanlogin AND NOT role.rolsuper AND NOT role.rolcreaterole AND NOT role.rolcreatedb "
        "AND NOT role.rolreplication AND NOT role.rolbypassrls "
        "AND NOT EXISTS (SELECT FROM pg_auth_members d JOIN pg_roles dm ON dm.oid = d.member "
        f"WHERE d.roleid = role.oid AND dm.rolname = '{DECLARED_ROLES_MARKER}') LOOP "
        f"EXECUTE format('GRANT %I TO %I WITH INHERIT FALSE, SET FALSE', r.grp, '{DECLARED_ROLES_MARKER}'); "
        "END LOOP; "
    )


def retire_login(
    login: EngineCredentials | None,
    *,
    port: int,
    credentials: EngineCredentials | None,
    sql_runner: SqlRunner,
    process_name: str,
    failed: bool = False,
) -> None:
    """Once the store's files ran and its sentinel was read: the restricted login can no longer log in, so nothing
    reaches the tables it owns in the baseline, and every world copied from it, through it. After a `failed` seed,
    the roles that attempt created are dropped (the next attempt creates them again), so a refused seed leaves no
    role behind; one that can't be dropped loses LOGIN, its password and every privileged attribute."""
    if login is None or credentials is None:
        return
    drop_created = (
        (
            "FOR r IN SELECT role.rolname AS grp FROM pg_auth_members a "
            "JOIN pg_authid role ON role.oid = a.roleid "
            "JOIN pg_roles m ON m.oid = a.member "
            "JOIN pg_roles gr ON gr.oid = a.grantor "
            f"WHERE m.rolname = {_literal(login.username)} AND a.admin_option "
            f"AND gr.rolname = current_user AND NOT {harness_role_sql('role')} "
            "AND role.rolname NOT LIKE 'pg\\_%' "
            # Not a role an earlier build or another bundle recorded: this attempt's are not recorded yet.
            "AND NOT EXISTS (SELECT FROM pg_auth_members d JOIN pg_roles dm ON dm.oid = d.member "
            f"WHERE d.roleid = role.oid AND dm.rolname = '{DECLARED_ROLES_MARKER}') LOOP "
            "BEGIN "
            "EXECUTE format('DROP OWNED BY %I', r.grp); "
            "EXECUTE format('DROP ROLE %I', r.grp); "
            "EXCEPTION WHEN OTHERS THEN "
            "EXECUTE format('ALTER ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
            "NOBYPASSRLS PASSWORD NULL', r.grp); "
            "END; "
            "END LOOP; "
        )
        if failed
        else ""
    )
    _call_sql(
        sql_runner,
        stage="baseline",
        process_name=process_name,
        host="localhost",
        port=port,
        user=credentials.username,
        password=credentials.password,
        dbname="postgres",
        statement=(
            f'ALTER ROLE "{login.username}" NOLOGIN NOCREATEROLE NOBYPASSRLS PASSWORD NULL; '
            f"{_without_settings(login.username)}; "
            "DO $$ DECLARE r record; BEGIN "
            f"{drop_created}"
            # Record the roles this store's seed created before the revoke below drops the migrator's
            # ADMIN on them, so a corrected seed can build again in the same cluster after a failed one.
            f"{_record_declared_roles_plpgsql(login.username)}"
            "FOR r IN SELECT role.rolname AS grp, gr.rolname AS grantor FROM pg_auth_members a "
            "JOIN pg_authid role ON role.oid = a.roleid "
            "JOIN pg_roles m ON m.oid = a.member "
            "JOIN pg_roles gr ON gr.oid = a.grantor "
            f"WHERE m.rolname = {_literal(login.username)} AND role.rolname NOT LIKE 'pg\\_%' LOOP "
            f"EXECUTE format('REVOKE %I FROM %I GRANTED BY %I CASCADE', r.grp, {_literal(login.username)}, r.grantor); "
            "END LOOP; END $$"
        ),
    )
    _end_sessions_of(
        login,
        port=port,
        credentials=credentials,
        sql_runner=sql_runner,
        process_name=process_name,
    )


def _refuse_other_sessions(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
) -> None:
    """The baseline is sealed only with no session but the harness's own connected to it: one held open by another
    role could change it after the checks."""
    rows = _call_sql(
        sql_runner,
        stage="baseline",
        process_name=process_name,
        host="localhost",
        port=port,
        user=credentials.username,
        password=credentials.password,
        dbname="postgres",
        statement="SELECT usename::text FROM pg_stat_activity "
        f"WHERE datname = {_literal(baseline_db)} AND usename <> current_user AND pid <> pg_backend_pid()",
        read_only=True,
    )
    held = sorted({str(row[0]) for row in rows or [] if row and row[0]})
    if held:
        raise ProcessRuntimeError(
            "baseline",
            "seed_failed",
            f"{process_name}: the baseline still has sessions of {', '.join(held)} open; it is sealed only when the "
            "harness's own are the only ones",
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        )


def _end_sessions_of(
    login: EngineCredentials | None,
    *,
    port: int,
    credentials: EngineCredentials | None,
    sql_runner: SqlRunner,
    process_name: str,
) -> None:
    """Every session of the restricted login, in any database, ended: one held open past its files could otherwise
    act after the checks passed."""
    if login is None or credentials is None:
        return
    _call_sql(
        sql_runner,
        stage="baseline",
        process_name=process_name,
        host="localhost",
        port=port,
        user=credentials.username,
        password=credentials.password,
        dbname="postgres",
        statement="SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE usename = {_literal(login.username)} AND pid <> pg_backend_pid()",
    )
    # Ending a session is asynchronous: wait (briefly) until none is left, so a check that follows sees them gone.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        left = _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname="postgres",
            statement=f"SELECT count(*) FROM pg_stat_activity WHERE usename = {_literal(login.username)}",
            read_only=True,
        )
        if not left or not left[0] or not left[0][0]:
            return
        time.sleep(0.05)


def store_login(
    store: StoreEntry,
    *,
    engine: ManagedEngine,
    port: int,
    credentials: EngineCredentials | None,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
) -> EngineCredentials | None:
    """The restricted login a Postgres store's files run as, made whenever any will run: migrations, seed files or
    both. A store with neither runs nothing, and needs none."""
    if (
        engine is not ManagedEngine.POSTGRES
        or credentials is None
        or not (store.migrations or store.seed_files)
    ):
        return None
    return migrator_credentials(
        port=port,
        credentials=credentials,
        baseline_db=baseline_db,
        sql_runner=sql_runner,
        process_name=process_name,
    )


def seed_escalation_snapshot(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
) -> set[SeedEscalation]:
    """What the source's own migrations left, taken before the seed runs: the seed check refuses only what the seed
    adds or changes on top of it."""
    return _seed_escalations(
        port=port,
        credentials=credentials,
        baseline_db=baseline_db,
        sql_runner=sql_runner,
        process_name=process_name,
    )[1]


def _validate_and_collect_declared_roles(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
) -> list[str]:
    """Validate migrator-created and baseline-referenced roles, ownership, and default privileges (R2, R3c-e, R7),
    returning the sorted list of declared NOLOGIN roles to grant to ``alk_wN`` at world reset."""
    from psycopg import sql

    def query(dbname: str, statement: str) -> list[tuple[object, ...]]:
        rows = _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=dbname,
            statement=statement,
            read_only=True,
        )
        if not rows or isinstance(rows, str):
            return []
        return [tuple(row) for row in rows if isinstance(row, (tuple, list)) and row]

    role_errors: list[str] = []
    migrator_rows = query(
        "postgres",
        "SELECT r.rolname, "
        "(r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb "
        "OR r.rolreplication OR r.rolbypassrls OR r.rolpassword IS NOT NULL) "
        "FROM pg_auth_members a "
        "JOIN pg_authid r ON r.oid = a.roleid "
        "JOIN pg_roles m ON m.oid = a.member "
        "JOIN pg_roles gr ON gr.oid = a.grantor "
        f"WHERE ((m.rolname = '{MIGRATOR_ROLE}' AND a.admin_option) OR m.rolname = '{DECLARED_ROLES_MARKER}') "
        "AND gr.rolname = current_user "
        f"AND NOT {harness_role_sql('r')} AND r.rolname NOT LIKE 'pg\\_%' "
        "ORDER BY r.rolname",
    )
    migrator_role_names: set[str] = set()
    for row in migrator_rows:
        rolname = str(row[0])
        migrator_role_names.add(rolname)
        if len(row) > 1 and bool(row[1]):
            role_errors.append(
                f"create role {rolname} NOLOGIN with no other attributes; the agent switches to it with SET ROLE"
            )

    admin_rows = query(
        "postgres",
        "SELECT r.rolname, m.rolname "
        "FROM pg_auth_members a "
        "JOIN pg_authid r ON r.oid = a.roleid "
        "JOIN pg_roles m ON m.oid = a.member "
        "WHERE a.admin_option "
        f"AND m.rolname <> '{MIGRATOR_ROLE}' "
        "AND m.rolname <> current_user "
        f"AND NOT {harness_role_sql('m')} "
        "AND r.rolname NOT LIKE 'pg\\_%' "
        "AND m.rolname NOT LIKE 'pg\\_%' "
        "ORDER BY r.rolname, m.rolname",
    )
    for row in admin_rows:
        rolname = str(row[0])
        member = str(row[1]) if len(row) > 1 else ""
        role_errors.append(
            f"role {member} has ADMIN OPTION on {rolname}: drop WITH ADMIN OPTION"
        )

    referenced_rows = query(
        baseline_db,
        "SELECT DISTINCT r.rolname, "
        "(r.rolcanlogin OR r.rolsuper OR r.rolcreaterole OR r.rolcreatedb "
        "OR r.rolreplication OR r.rolbypassrls OR r.rolpassword IS NOT NULL) "
        "FROM pg_shdepend d "
        "JOIN pg_authid r ON r.oid = d.refobjid "
        "WHERE d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
        "AND d.refclassid = 'pg_authid'::regclass "
        "AND d.deptype IN ('a', 'r') "
        f"AND NOT {harness_role_sql('r', include_migrator=True)} "
        "AND r.rolname NOT LIKE 'pg\\_%' "
        "ORDER BY r.rolname",
    )
    declared_roles: list[str] = []
    for row in referenced_rows:
        rolname = str(row[0])
        if rolname not in migrator_role_names:
            role_errors.append(
                f"role {rolname} already exists in this database server and was not created by this store's seed: "
                "create it with IF NOT EXISTS in a fresh environment, or rename it"
            )
            continue
        if len(row) > 1 and bool(row[1]):
            role_errors.append(
                f"create role {rolname} NOLOGIN with no other attributes; the agent switches to it with SET ROLE"
            )
        declared_roles.append(rolname)

    if migrator_role_names:
        role_literals = sql.SQL(", ").join(
            sql.Literal(name) for name in sorted(migrator_role_names)
        )
        owned_rows = query(
            baseline_db,
            sql.SQL(
                "SELECT pg_describe_object(d.classid, d.objid, d.objsubid), r.rolname "
                "FROM pg_shdepend d "
                "JOIN pg_authid r ON r.oid = d.refobjid "
                "WHERE d.dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
                "AND d.refclassid = 'pg_authid'::regclass "
                "AND d.deptype = 'o' "
                "AND r.rolname IN ({roles}) "
                "ORDER BY 1"
            )
            .format(roles=role_literals)
            .as_string(None),
        )
        for row in owned_rows:
            obj_desc = str(row[0])
            owner = str(row[1]) if len(row) > 1 else ""
            role_errors.append(
                f"{obj_desc} is owned by role {owner}: an owner can ALTER or DROP it at run time past "
                "_NO_CREATE_IN_WORLD; have the migrations login own it instead"
            )
        default_acl_query = sql.SQL(
            "SELECT 'default privileges for role ' || owner_r.rolname "
            "FROM pg_default_acl da "
            "JOIN pg_roles owner_r ON owner_r.oid = da.defaclrole "
            "WHERE owner_r.rolname IN ({roles}) "
            "UNION ALL "
            "SELECT 'default privileges grant to harness role ' || grantee_r.rolname "
            "FROM pg_default_acl da, aclexplode(da.defaclacl) acl "
            "JOIN pg_roles grantee_r ON grantee_r.oid = acl.grantee "
            "WHERE "
        ).format(roles=role_literals).as_string(None) + harness_role_sql("grantee_r")
    else:
        default_acl_query = (
            "SELECT 'default privileges grant to harness role ' || grantee_r.rolname "
            "FROM pg_default_acl da, aclexplode(da.defaclacl) acl "
            "JOIN pg_roles grantee_r ON grantee_r.oid = acl.grantee "
            f"WHERE {harness_role_sql('grantee_r')}"
        )

    for row in query(baseline_db, default_acl_query):
        role_errors.append(f"{row[0]} is not allowed; drop ALTER DEFAULT PRIVILEGES")

    if role_errors:
        raise ProcessRuntimeError(
            "baseline",
            "seed_failed",
            f"{process_name}: " + "; ".join(dict.fromkeys(role_errors)),
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        )

    if declared_roles:
        declared_literals = sql.SQL(", ").join(
            sql.Literal(name) for name in declared_roles
        )
        for row in query(
            "postgres",
            sql.SQL(
                "SELECT r.rolname FROM pg_roles r "
                "WHERE r.rolname IN ({roles}) "
                "AND (r.rolconfig IS NOT NULL "
                "OR EXISTS (SELECT 1 FROM pg_db_role_setting s WHERE s.setrole = r.oid)) "
                "ORDER BY r.rolname"
            )
            .format(roles=declared_literals)
            .as_string(None),
        ):
            logger.warning(
                "seed_declared_role_settings_ignored process=%s role=%s reason=%s",
                process_name,
                str(row[0]),
                "role settings never apply to a role used with SET ROLE; set it in the session",
            )

    return declared_roles


def _refuse_seed_escalation(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
    before_seed: set[SeedEscalation] | None = None,
    complete: bool = False,
) -> list[str]:
    """After the seed, which runs as the superuser: the build fails when the seed left a way to act with more rights
    than a world's role has, before any world is made from it. What the source's migrations already made
    (``before_seed``) is the source's own and passes unless the seed changed it; anything on the harness's roles is
    planted, whoever made it, since the harness makes them only after the seed."""
    # First and alone: anything the seed put in `pg_catalog` would be found first by every later session.
    planted = [
        str(row[0])
        for dbname in ("postgres", baseline_db)
        for row in _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=dbname,
            statement=PG_CATALOG_PLANTS,
            read_only=True,
        )
        or []
        if row and len(row) == 2
    ]
    if planted:
        raise ProcessRuntimeError(
            "baseline",
            "seed_failed",
            seed_escalation_reason(process_name, planted),
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        )
    ours, others = _seed_escalations(
        port=port,
        credentials=credentials,
        baseline_db=baseline_db,
        sql_runner=sql_runner,
        process_name=process_name,
    )
    found = [what for _db, what, _print in ours | (others - (before_seed or set()))]
    found += _harness_shape_problems(
        port=port,
        credentials=credentials,
        baseline_db=baseline_db,
        sql_runner=sql_runner,
        process_name=process_name,
        complete=complete,
    )
    if found:
        raise ProcessRuntimeError(
            "baseline",
            "seed_failed",
            seed_escalation_reason(process_name, found),
            process=process_name,
            domain=FailureDomain.ENVIRONMENT,
        )
    return _validate_and_collect_declared_roles(
        port=port,
        credentials=credentials,
        baseline_db=baseline_db,
        sql_runner=sql_runner,
        process_name=process_name,
    )


def _make_harness_tables(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
) -> None:
    """Each trial's tables, made in the baseline as the harness when its seed did not make them (a bundle sealed
    before the seed did), before the baseline's tables are measured and its roles granted: no world's role can make
    a table, and one the runner makes after the grants is unreadable to the world's door, which then refuses every
    write and every worker's call."""
    for statement in HARNESS_TABLES_DDL:
        _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=baseline_db,
            statement=statement,
        )


def _grant_world_role_group(
    *,
    port: int,
    credentials: EngineCredentials,
    baseline_db: str,
    sql_runner: SqlRunner,
    process_name: str,
    door: bool = False,
) -> None:
    """Before the baseline is sealed: the group every world's role belongs to may read and
    change the rows of every customer schema and create nothing, and nobody but the harness
    connects to the cluster's own databases. Template copies carry these grants into every world.
    The harness's own tables are made first, so the grant covers them: a world role could not
    create them, nor alter one it does not own.

    With a `door` (a bundle that runs its world's door as `svc-door`), the harness's tables are
    taken from the world group and given to the door's group, with only the rights the door uses.
    """

    def run(dbname: str, statement: str) -> None:
        _call_sql(
            sql_runner,
            stage="baseline",
            process_name=process_name,
            host="localhost",
            port=port,
            user=credentials.username,
            password=credentials.password,
            dbname=dbname,
            statement=statement,
        )

    for statement in HARNESS_TABLES_DDL:
        run(baseline_db, statement)
    group = f'"{WORLD_ROLE_GROUP}"'
    run(
        "postgres",
        "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = "
        f"'{WORLD_ROLE_GROUP}') THEN CREATE ROLE {group} NOLOGIN; "
        "END IF; END $$",
    )
    run("postgres", "REVOKE CONNECT ON DATABASE postgres FROM PUBLIC")
    run("postgres", "REVOKE CONNECT ON DATABASE template1 FROM PUBLIC")
    # Not every server version defaults to it, and a role that can create in a schema the
    # harness's own session searches could plant something that session then runs.
    run(baseline_db, "REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    run(
        baseline_db,
        "DO $$ DECLARE s text; BEGIN FOR s IN SELECT nspname FROM pg_namespace "
        "WHERE nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema' LOOP "
        f"EXECUTE format('GRANT USAGE ON SCHEMA %I TO {group}', s); "
        "EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA %I "
        f"TO {group}', s); "
        "EXECUTE format('GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA %I "
        f"TO {group}', s); "
        "END LOOP; END $$",
    )
    if not door:
        _grant_log_role_group(run, baseline_db)
        return
    door_group = f'"{DOOR_ROLE_GROUP}"'
    run(
        "postgres",
        "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = "
        f"'{DOOR_ROLE_GROUP}') THEN CREATE ROLE {door_group} NOLOGIN IN ROLE {group}; "
        "END IF; END $$",
    )
    tables = [*DOOR_TABLE_RIGHTS, *HARNESS_ONLY_TABLES]
    names = ", ".join(f"'public.{table}'" for table in tables)
    # The tables and the sequences behind their columns (the log's id): nobody but the harness and the door.
    run(
        baseline_db,
        "DO $$ DECLARE r regclass; BEGIN FOR r IN SELECT c.oid::regclass FROM pg_class c "
        f"WHERE c.oid IN (SELECT to_regclass(t) FROM unnest(ARRAY[{names}]) AS t) "
        "OR c.oid IN (SELECT d.objid FROM pg_depend d WHERE d.classid = 'pg_class'::regclass "
        f"AND d.refobjid IN (SELECT to_regclass(t) FROM unnest(ARRAY[{names}]) AS t) "
        "AND d.deptype IN ('a', 'i')) LOOP "
        f"EXECUTE format('REVOKE ALL ON %s FROM PUBLIC, {group}', r); "
        "END LOOP; END $$",
    )
    for table, rights in DOOR_TABLE_RIGHTS.items():
        run(
            baseline_db,
            f"DO $$ BEGIN IF to_regclass('public.{table}') IS NOT NULL THEN "
            f"GRANT {rights} ON public.{table} TO {door_group}; END IF; END $$",
        )
    run(
        baseline_db,
        # A world seeded without the log has no sequence to grant (the name of a missing table is an error).
        "DO $$ DECLARE q text; BEGIN IF to_regclass('public._alk_tool_trace') IS NOT NULL THEN "
        "q := pg_get_serial_sequence('public._alk_tool_trace', 'id'); "
        f"IF q IS NOT NULL THEN EXECUTE format('GRANT USAGE ON SEQUENCE %s TO {door_group}', q); END IF; "
        "END IF; END $$",
    )
    _grant_log_role_group(run, baseline_db)


def _grant_log_role_group(run: Callable[[str, str], None], baseline_db: str) -> None:
    _no_notify(run, baseline_db)
    _no_large_objects(run, baseline_db)
    _grant_log_readers(run, baseline_db)


def _no_notify(run: Callable[[str, str], None], baseline_db: str) -> None:
    """No world role may call the `pg_notify` function from its world's code. (The NOTIFY statement needs no grant
    and cannot be revoked; no world role can read the harness's log, so it carries only what that role may read.)"""
    run(
        baseline_db,
        "REVOKE EXECUTE ON FUNCTION pg_catalog.pg_notify(text, text) FROM PUBLIC",
    )


def _no_large_objects(run: Callable[[str, str], None], baseline_db: str) -> None:
    """No world role may make a new large object with `lo_create`, `lo_creat` or `lo_from_bytea` (`lo_import` is a
    superuser's already): one outlives a reset of the world's rows. Large objects the seed made keep the rights the
    seed gave them; a reset checks their contents where its role may read them."""
    for function in (
        "lo_create(oid)",
        "lo_creat(integer)",
        "lo_from_bytea(oid, bytea)",
    ):
        run(
            baseline_db, f"REVOKE EXECUTE ON FUNCTION pg_catalog.{function} FROM PUBLIC"
        )


def _grant_log_readers(run: Callable[[str, str], None], baseline_db: str) -> None:
    """The group every world's log reader belongs to may read the log (checks read the world's events) and the seed's
    marker (each reset reads it), and nothing else. No world's role, store role or door is in it."""
    run(
        "postgres",
        f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{LOG_ROLE_GROUP}') "
        f'THEN CREATE ROLE "{LOG_ROLE_GROUP}" NOLOGIN; END IF; END $$',
    )
    for table in ("_alk_tool_trace", "harness_seed_sentinel"):
        run(
            baseline_db,
            f"DO $$ BEGIN IF to_regclass('public.{table}') IS NOT NULL THEN "
            f'GRANT SELECT ON public.{table} TO "{LOG_ROLE_GROUP}"; END IF; END $$',
        )


# The one setting a store role keeps: every session of its starts with the world's triggers suspended.
STORE_ROLE_DEFAULT = 'ALTER ROLE "{role}" SET session_replication_role = replica'


def _literal(value: str) -> str:
    """A name as a SQL string literal, never pasted between quotes by hand: each quote doubled, and with a backslash
    the escape form, backslashes doubled, so it reads the same whatever the server's standard_conforming_strings.
    The kit installs without a Postgres driver, so this is built here, the way the driver builds it. Some of these
    literals sit inside a DO $$ body, where a $$ in the value would end the body: the names quoted here are the
    harness's own (role names it derives), never a customer's."""
    if "\x00" in value:
        raise ValueError("a SQL string literal cannot hold a NUL character")
    quoted = value.replace("'", "''")
    if "\\" in value:
        return " E'" + quoted.replace("\\", "\\\\") + "'"
    return "'" + quoted + "'"


def _only_member_of(role: str, group: str) -> list[str]:
    """A per-world role in its one group and no other, and with no setting of its own: roles outlive a build, and a
    group or a setting an older harness, or the world's code, gave one would otherwise stay."""
    return [
        "DO $$ DECLARE r record; BEGIN FOR r IN "
        "SELECT gr.rolname AS grp, grantor.rolname AS grantor FROM pg_auth_members a "
        "JOIN pg_roles gr ON gr.oid = a.roleid JOIN pg_roles m ON m.oid = a.member "
        "JOIN pg_roles grantor ON grantor.oid = a.grantor "
        f"WHERE m.rolname = {_literal(role)} "
        f"AND (gr.rolname <> {_literal(group)} OR grantor.rolname <> current_user) LOOP "
        f"EXECUTE format('REVOKE %I FROM %I GRANTED BY %I CASCADE', r.grp, {_literal(role)}, r.grantor); END LOOP; END $$",
        f'GRANT "{group}" TO "{role}"',
        _without_settings(role),
    ]


def _without_settings(role: str) -> str:
    """Every `ALTER ROLE ... SET` a role carries, in any database, taken back."""
    return (
        f"DO $$ DECLARE d text; BEGIN EXECUTE format('ALTER ROLE %I RESET ALL', {_literal(role)}); "
        "FOR d IN SELECT db.datname FROM pg_db_role_setting s JOIN pg_database db ON db.oid = s.setdatabase "
        f"JOIN pg_roles r ON r.oid = s.setrole WHERE r.rolname = {_literal(role)} LOOP "
        f"EXECUTE format('ALTER ROLE %I IN DATABASE %I RESET ALL', {_literal(role)}, d); END LOOP; END $$"
    )


# After the build no one but a superuser creates anything in the world's schemas: a world role's own table would
# outlive every reset (and could stop one), and nothing the harness runs later needs to.
_NO_CREATE_IN_WORLD = (
    "DO $$ DECLARE r record; BEGIN FOR r IN SELECT n.nspname, a.grantee FROM pg_namespace n, "
    "aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a WHERE n.nspname NOT IN ('pg_catalog', "
    "'information_schema') AND n.nspname NOT LIKE 'pg\\_%' AND a.privilege_type = 'CREATE' AND (a.grantee = 0 "
    "OR NOT (SELECT rolsuper FROM pg_roles WHERE oid = a.grantee)) LOOP IF r.grantee = 0 THEN "
    "EXECUTE format('REVOKE CREATE ON SCHEMA %I FROM PUBLIC', r.nspname); ELSE "
    "EXECUTE format('REVOKE CREATE ON SCHEMA %I FROM %I', r.nspname, pg_get_userbyid(r.grantee)); END IF; "
    "END LOOP; END $$"
)


def _reader_login_statements(
    reader: EngineCredentials | None, world_db: str
) -> list[str]:
    """The world's reader login, in the group the seed granted the listed tables to and nothing else, with no setting
    of its own, as every other world role is."""
    if reader is None:
        return []
    return [
        f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {_literal(READER_ROLE)}) "
        f'THEN CREATE ROLE "{READER_ROLE}" NOLOGIN; END IF; '
        f"IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = {_literal(reader.username)}) "
        f'THEN CREATE ROLE "{reader.username}" LOGIN IN ROLE "{READER_ROLE}"; END IF; END $$',
        f'ALTER ROLE "{reader.username}" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION '
        f"INHERIT CONNECTION LIMIT -1 VALID UNTIL 'infinity' PASSWORD {_literal(reader.password)}",
        f'GRANT CONNECT ON DATABASE "{world_db}" TO "{reader.username}"',
        *_only_member_of(reader.username, READER_ROLE),
    ]


# Shared per-(host, port) lock lives in `world.stores.postgres.template_db_lock`.


def _reset_template_database(
    *,
    host: str,
    port: int,
    credentials: EngineCredentials,
    world_db: str,
    template_db: str,
    sql_runner: SqlRunner,
    process_name: str,
    isolate: bool = False,
    role: EngineCredentials | None = None,
    door: EngineCredentials | None = None,
    reader: EngineCredentials | None = None,
    declared_roles: Iterable[str] = (),
) -> None:
    """§4.2 `template_database`: "drop + recreate the world's logical DB from the template." The
    admin connection targets `postgres` (never `world_db` itself or the template — postgres
    forbids `DROP`/`CREATE DATABASE` from inside the database being touched). Terminates other
    backends on `world_db` first — a connection lingering from that world's own just-terminated
    `source` processes is exactly what would otherwise block the `DROP`.

    Under per-user isolation (`isolate`) the copy is created closed to connections, and opens only
    after PUBLIC has lost CONNECT on it and `role` (the world's own; an authoring lane has none)
    has gained it, so no other world's role is ever able to connect to it. The world's `door` role
    (a bundle that runs its door as `svc-door`) is let in the same way, and so is its `reader` (a
    release whose attached servers read the world), which is made under either mode: the tool
    server's own role can make no login.
    """
    admin = dict(
        host=host,
        port=port,
        user=credentials.username,
        password=credentials.password,
        dbname="postgres",
    )
    with _template_db_lock(host, port):
        _call_sql(
            sql_runner,
            stage="reset",
            process_name=process_name,
            **admin,
            statement=(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{world_db}' AND pid <> pg_backend_pid()"
            ),
        )
        _call_sql(
            sql_runner,
            stage="reset",
            process_name=process_name,
            **admin,
            statement=f'DROP DATABASE IF EXISTS "{world_db}"',
        )
        _call_sql(
            sql_runner,
            stage="reset",
            process_name=process_name,
            **admin,
            statement=_NORMALISE_MEMBERSHIPS,
        )
        if not isolate:
            for statement in [
                f'CREATE DATABASE "{world_db}" TEMPLATE "{template_db}"',
                *_reader_login_statements(reader, world_db),
            ]:
                _call_sql(
                    sql_runner,
                    stage="reset",
                    process_name=process_name,
                    **admin,
                    statement=statement,
                )
            return
        statements = [
            f'CREATE DATABASE "{world_db}" TEMPLATE "{template_db}" ALLOW_CONNECTIONS false',
            f'REVOKE ALL ON DATABASE "{world_db}" FROM PUBLIC',
        ]
        if role is not None:
            statements += [
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = "
                f'{_literal(role.username)}) THEN CREATE ROLE "{role.username}" LOGIN IN ROLE '
                f'"{WORLD_ROLE_GROUP}"; END IF; END $$',
                f'ALTER ROLE "{role.username}" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
                f"PASSWORD {_literal(role.password)}",
                f'GRANT CONNECT ON DATABASE "{world_db}" TO "{role.username}"',
                *_only_member_of(role.username, WORLD_ROLE_GROUP),
            ]
            # Postgres 16 and later only: below that no seed can create a role, so none is ever declared.
            declared_list = [name for name in declared_roles if name]
            if declared_list:
                from psycopg import sql

                role_ident = sql.Identifier(role.username)
                for declared_role in declared_list:
                    statements.append(
                        sql.SQL(
                            "GRANT {declared} TO {target} WITH INHERIT FALSE, SET TRUE"
                        )
                        .format(
                            declared=sql.Identifier(declared_role), target=role_ident
                        )
                        .as_string(None)
                    )
            # The world's store role: the world group's rights, past row security, and replica mode for a reset.
            store = _store_role_of(credentials, role)
            statements += [
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = "
                f'{_literal(store.username)}) THEN CREATE ROLE "{store.username}" LOGIN IN ROLE '
                f'"{WORLD_ROLE_GROUP}"; END IF; END $$',
                f'ALTER ROLE "{store.username}" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE BYPASSRLS '
                f"PASSWORD {_literal(store.password)}",
                # The store role resets with the world's triggers suspended from its first statement, and can never
                # turn them back on: no right to set the mode, which its every session starts in.
                "DO $$ BEGIN IF current_setting('server_version_num')::int >= 150000 THEN "
                f"EXECUTE 'REVOKE SET ON PARAMETER session_replication_role FROM \"{store.username}\"'; END IF; END $$",
                f'GRANT CONNECT ON DATABASE "{world_db}" TO "{store.username}"',
                *_only_member_of(store.username, WORLD_ROLE_GROUP),
                STORE_ROLE_DEFAULT.format(role=store.username),
            ]
            # The world's log reader: in no world group, only the log group's read of the log and the marker.
            log = _log_role_of(credentials, role)
            statements += [
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = "
                f'{_literal(log.username)}) THEN CREATE ROLE "{log.username}" LOGIN IN ROLE '
                f'"{LOG_ROLE_GROUP}"; END IF; END $$',
                f'ALTER ROLE "{log.username}" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS '
                f"PASSWORD {_literal(log.password)}",
                f'GRANT CONNECT ON DATABASE "{world_db}" TO "{log.username}"',
                *_only_member_of(log.username, LOG_ROLE_GROUP),
            ]
        if role is not None and door is not None:
            statements += [
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = "
                f'{_literal(door.username)}) THEN CREATE ROLE "{door.username}" LOGIN IN ROLE '
                f'"{DOOR_ROLE_GROUP}"; END IF; END $$',
                f'ALTER ROLE "{door.username}" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
                f"PASSWORD {_literal(door.password)}",
                f'GRANT CONNECT ON DATABASE "{world_db}" TO "{door.username}"',
                *_only_member_of(door.username, DOOR_ROLE_GROUP),
            ]
        statements += _reader_login_statements(reader, world_db)
        statements.append(f'ALTER DATABASE "{world_db}" ALLOW_CONNECTIONS true')
        if role is not None and reader is not None:
            statements.append(f'GRANT "{READER_ROLE}" TO "{WORLD_ROLE_GROUP}"')
            statements.append(f'GRANT TEMP ON DATABASE "{world_db}" TO "{READER_ROLE}"')
        for statement in statements:
            _call_sql(
                sql_runner,
                stage="reset",
                process_name=process_name,
                **admin,
                statement=statement,
            )


def _stores_reset_in_place(manifest: EnvironmentBundleV2) -> bool:
    """Whether every managed store resets without respawning (only `template_database`)."""
    if manifest.seed is None:
        return False
    strategies = {store.baseline.strategy for store in manifest.seed.stores}
    return bool(strategies) and strategies == {BaselineStrategy.TEMPLATE_DATABASE}


_SURFACE_WORKSPACE_ROOTS = frozenset({"desktop", "downloads"})


def _site_process_names(manifest: EnvironmentBundleV2) -> frozenset[str]:
    """Process names serving declared ``simulated_sites`` capabilities."""
    sites = manifest.metadata.get("simulated_sites")
    if not sites:
        return frozenset()
    capabilities: set[str] = set()
    if isinstance(sites, Mapping):
        for val in sites.values():
            if isinstance(val, str) and val.strip():
                capabilities.add(val.strip())
            elif isinstance(val, Mapping) and str(val.get("capability") or "").strip():
                capabilities.add(str(val["capability"]).strip())
    elif isinstance(sites, list):
        for item in sites:
            if isinstance(item, Mapping) and str(item.get("capability") or "").strip():
                capabilities.add(str(item["capability"]).strip())
    names: set[str] = set()
    for cap_name in capabilities:
        cap = manifest.capabilities.get(cap_name)
        if cap is not None and cap.service:
            names.add(cap.service)
    return frozenset(names)


def _is_surface_world(manifest: EnvironmentBundleV2, context: SpawnContext) -> bool:
    """Return True when this world uses a browser/desktop surface or simulated sites."""
    metadata = getattr(manifest, "metadata", None) or {}
    return bool(
        browser_started(context)
        or metadata.get("simulated_sites")
        or metadata.get("environment_needs")
    )


def _surface_agent_process_names(manifest: Any) -> set[str]:
    """Return names of ``SVC_AGENT`` source processes declared in ``manifest``."""
    return {
        process.name
        for process in (getattr(manifest, "processes", None) or ())
        if isinstance(process, SourceProcess) and process.user is ProcessUser.SVC_AGENT
    }


def _surface_reset_in_place(
    manifest: EnvironmentBundleV2,
    context: SpawnContext,
    world_index: int,
) -> bool:
    """Return True when the only surface-holding process is ``SVC_AGENT``.

    Allows ``site_server``, ``tools-api``, and ``world-db`` to stay up across trials while
    ``reset_world_surface`` wipes browser/desktop state (cookies, localStorage, ``desktop``/
    ``downloads`` roots) and ``SVC_AGENT`` processes are still stopped and respawned.
    Non-site processes with custom workspaces keep the full-respawn path.
    """
    del world_index
    site_processes = _site_process_names(manifest)
    is_surface_world = _is_surface_world(manifest, context)
    for process in manifest.processes:
        if not isinstance(process, SourceProcess):
            continue
        if process.workspaces and process.name not in site_processes:
            non_surface_roots = set(process.workspaces) - _SURFACE_WORKSPACE_ROOTS
            if non_surface_roots or not is_surface_world:
                return False
        if process.user is not ProcessUser.SVC_AGENT:
            env_keys = set(process.environment)
            if env_keys & {"ALK_BROWSER_CDP_URL", "ALK_DESKTOP_URL", "DISPLAY"}:
                return False
    return True


def _clone_or_reset_world(
    manifest: EnvironmentBundleV2,
    world_index: int,
    *,
    context: SpawnContext,
    baseline: BuildOutput,
    job_shared_handles: dict[str, SpawnedWorldProcess],
    existing_handles: dict[str, SpawnedWorldProcess],
    keep_processes: bool = False,
) -> WorldSpawnResult:
    """Shared by `ProcessRuntimeProvider._ensure_world` (first creation / sick-world replace) and
    `reset_world` (mid-job restore) — both are "terminate this world's own per-world handles,
    reseal each managed store from the baseline, respawn `source` processes"; they differ only in
    what the caller does afterward (a fresh/replaced world is left `preparing`, judged later by
    `healthy()`'s declared readiness probes; a reset world is sentinel-checked immediately, per
    §4.2, and marked `unhealthy` on failure).
    """
    # N12, p6-review-r2 (MINOR): reversed — `existing_handles`' insertion order is `spawn_world`'s
    # own `_topological_order` (dependencies first); terminating it forward sends SIGTERM to this
    # world's own postgres while its `tools-api`/`agent` may still hold connections, guaranteeing
    # the full escalation wait every reset. A dict preserves insertion order, so `reversed()` here
    # IS reverse-topological order without recomputing it.
    is_surface_world = _is_surface_world(manifest, context)
    # Only surface worlds stop and respawn SVC_AGENT during an in-place reset; voice/chat worlds
    # take the original branch that keeps all processes (including SVC_AGENT) running across trials.
    agent_process_names = (
        _surface_agent_process_names(manifest) if is_surface_world else set()
    )
    in_place = (
        keep_processes
        and bool(existing_handles)
        # A process the harness stopped mid-trial (a worker past its deadline) comes back with a full respawn.
        # On surface worlds, SVC_AGENT may already have been stopped before `reset_world_surface` so the
        # dying agent cannot race cookie/storage cleanup; it is respawned unconditionally below.
        and all(
            handle.handle.is_running()
            for name, handle in existing_handles.items()
            if name not in job_shared_handles and name not in agent_process_names
        )
        and _stores_reset_in_place(manifest)
        and _surface_reset_in_place(manifest, context, world_index)
        and all(
            process.name in job_shared_handles
            for process in manifest.processes
            if isinstance(process, ManagedProcess)
        )
        and not any(
            isinstance(p, SourceProcess) and p.workspaces for p in manifest.processes
        )
    )
    existing_browser = context.browsers.get(world_index)
    browser_has_live_reset = (
        existing_browser is not None
        and callable(getattr(existing_browser, "reset", None))
        and getattr(existing_browser, "browser_session", None) is not None
    )
    if not in_place or not browser_has_live_reset:
        # The last trial's browser goes before the world's records are sealed again, so a page still open in it never
        # reaches the next trial's world. When a live BrowserSession is attached, `reset_world_surface` already rotated
        # its isolated BrowserContext and cleared cookies/storage/downloads without cold-restarting Chromium.
        stop_browser(context, world_index)
    for name, handle in reversed(list(existing_handles.items())):
        if name in job_shared_handles:
            continue
        if not in_place or name in agent_process_names:
            # Skip already-stopped SVC_AGENT handles terminated in `_reset_sync` before surface reset.
            if name in agent_process_names and not handle.handle.is_running():
                continue
            # M7, p6-review-r1: waits for real exit before `_seal_world_store` below `rmtree`s
            # this same process's data directory and rebinds its port — a bare `terminate()`
            # racing that `rmtree` is exactly `EADDRINUSE` / "remove a live server's data dir".
            _terminate_and_wait(
                handle.handle,
                prefer_interrupt=_prefers_interrupt(manifest, name),
            )
            log_path = getattr(handle.handle, "log_path", None)
            if log_path is not None and context.retain_process_log is not None:
                context.retain_process_log(log_path)

    store_by_process = _store_by_process_name(manifest)
    baseline_by_process = {record.process_name: record for record in baseline.stores}
    # When `in_place` is True, kept per-world processes (excluding any `agent_process_names`
    # already terminated above) stay alive, so any failure during `_seal_world_store` must still
    # report them in `partial_handles` rather than dropping them from `_world_handles` and
    # orphaning their listening ports — while never re-injecting terminated agent handles.
    kept_existing = {
        name: handle
        for name, handle in existing_handles.items()
        if name not in agent_process_names
    }
    new_handles: dict[str, SpawnedWorldProcess] = (
        {**kept_existing, **job_shared_handles}
        if in_place
        else dict(job_shared_handles)
    )
    try:
        for process in manifest.processes:
            if not isinstance(process, ManagedProcess):
                continue
            # `_seal_world_store` runs even for an already-running job-shared engine
            # (`process.name` already in `new_handles`, seeded from `job_shared_handles` above)
            # — its own logical `wN` database still needs resetting every time, even though the
            # shared ENGINE PROCESS itself does not; `template_database`'s branch returns `None`,
            # so `new_handles` is left holding the pre-seeded shared handle untouched, exactly as
            # intended.
            store = store_by_process.get(process.name)
            record = baseline_by_process.get(process.name)
            sealed = _seal_world_store(
                manifest,
                process,
                store,
                record,
                world_index=world_index,
                context=context,
            )
            if sealed is not None:
                new_handles[process.name] = sealed
    except BaseException as exc:
        # N4, p6-review-r2 (MAJOR): a raise partway through this loop (a bad seed_files entry on
        # a LATER process, `_wait_for_store_ready` timing out) used to drop every EARLIER
        # process's freshly-(re)sealed handle on the floor — nothing holds it, so `close()`'s own
        # `rmtree` of this world's data directory next runs against a still-live engine. Attached
        # to the exception (never terminated here) so the caller — which alone knows whether this
        # is a first clone with nothing to lose, or a reset it may still want to retry — can merge
        # it into its own live-handle bookkeeping before deciding what to do next.
        exc.partial_handles = new_handles  # type: ignore[attr-defined]
        raise

    # `spawn_world` sets its own (more complete — it starts from `new_handles` and accumulates
    # further) `partial_handles` on a raise, so no extra wrapping is needed here for that case.
    if in_place:
        kept_handles = {
            name: handle
            for name, handle in existing_handles.items()
            if name not in agent_process_names
        }
        kept_handles.update(new_handles)
        if (
            agent_process_names
            or manifest.metadata.get("packaging") == REMOTE_CUA_PACKAGING
        ):
            kept_offsets = {
                name: (h.handle, len(_handle_captured_output(h)))
                for name, h in kept_handles.items()
            }
            return spawn_world(
                manifest,
                world_index=world_index,
                context=context,
                shared_handles=kept_handles,
                preserve_site_key=True,
                keep_surface_alive=True,
                output_offsets=kept_offsets,
            )
        return WorldSpawnResult(
            handles=kept_handles,
            endpoints=build_endpoints(
                manifest,
                world_index=world_index,
                port_plan=context.port_plan,
                credentials=context.credentials,
                world_roles=context.require_declared_user,
            ),
        )
    return spawn_world(
        manifest, world_index=world_index, context=context, shared_handles=new_handles
    )


def _check_all_sentinels(
    manifest: EnvironmentBundleV2,
    world_index: int,
    *,
    context: SpawnContext,
) -> bool:
    """§4.2: "after every reset the store's sentinel must pass" — every declared store, not just
    the first; a single failing sentinel fails the whole check (short-circuits nothing, so every
    store is always attempted — useful diagnostics beat an early return here)."""
    store_by_process = _store_by_process_name(manifest)
    ok = True
    for process in manifest.processes:
        if not isinstance(process, ManagedProcess):
            continue
        store = store_by_process.get(process.name)
        if store is None:
            continue
        port = context.port_plan.port_for(process.name, world_index)
        dbname = f"w{world_index}" if process.engine is ManagedEngine.POSTGRES else None
        passed = check_sentinel(
            store,
            engine=process.engine,
            host="localhost",
            port=port,
            dbname=dbname,
            credentials=sentinel_credentials(
                process.engine,
                context.credentials.get(process.name),
                world_index=world_index,
                world_roles=context.require_declared_user,
                query=store.sentinel.query,
            ),
            sql_runner=context.sql_runner,
            redis_runner=context.redis_runner,
            rabbitmq_inspector=context.rabbitmq_inspector,
            process_name=process.name,
            stage="reset",
        )
        ok = ok and passed
    return ok


def reset_world(
    manifest: EnvironmentBundleV2,
    world_index: int,
    *,
    context: SpawnContext,
    baseline: BuildOutput,
    job_shared_handles: dict[str, SpawnedWorldProcess],
    existing_handles: dict[str, SpawnedWorldProcess],
    keep_processes: bool = False,
) -> tuple[dict[str, SpawnedWorldProcess], bool]:
    """§4.2's per-world reset, exactly — returns the world's refreshed handle map and whether
    every declared store's sentinel passed afterward. NEVER raises for a sentinel failure: §4.2's
    own words, "a sentinel failure marks the world unhealthy," is the caller's job to act on, not
    this function's to escalate. A genuine provisioning failure below this (a `ProcessRuntimeError`
    from spawn/build) still raises — that is not what "sentinel failure" covers.
    """
    result = _clone_or_reset_world(
        manifest,
        world_index,
        context=context,
        baseline=baseline,
        job_shared_handles=job_shared_handles,
        existing_handles=existing_handles,
        keep_processes=keep_processes,
    )
    ok = _check_all_sentinels(manifest, world_index, context=context)
    return result.handles, ok


# --- §4 conformance gate -------------------------------------------------------------------------

_CONFORMANCE_CANARY_NAME = (
    "_alk_conformance"  # §2c reserved name; mirrors process_preflight.py's
)
# own `_RESERVED_NAME` and `world/handle.py`'s `CONFORMANCE_TABLE` — redeclared locally rather
# than imported, matching the existing split of that same constant across those two modules.
_CONFORMANCE_MARKER = "alk-conformance-canary"

_CANARY_PROTOCOL_PREFERENCE = (
    CapabilityProtocol.POSTGRES,
    CapabilityProtocol.REDIS,
    CapabilityProtocol.AMQP,
)


def _first_canary_store(manifest: EnvironmentBundleV2) -> StoreEntry | None:
    """§4: "the first store by protocol preference postgres > redis > rabbitmq." `no_sql_store`
    (§2e item 6) guarantees a `kind: process` bundle always has a postgres store, so `None` is
    reachable only for the vacuous zero-store case §4 itself names (never actually a `kind:
    process` bundle in practice)."""
    if manifest.seed is None:
        return None
    by_protocol: dict[CapabilityProtocol, StoreEntry] = {}
    for store in manifest.seed.stores:
        capability = manifest.capabilities[store.capability]
        by_protocol.setdefault(capability.protocol, store)
    for protocol in _CANARY_PROTOCOL_PREFERENCE:
        if protocol in by_protocol:
            return by_protocol[protocol]
    return None


def _engine_for_store(
    manifest: EnvironmentBundleV2, store: StoreEntry
) -> ManagedEngine:
    capability = manifest.capabilities[store.capability]
    processes_by_name = {process.name: process for process in manifest.processes}
    process = processes_by_name[capability.service]
    if not isinstance(process, ManagedProcess):
        raise ProcessRuntimeError(
            "conformance",
            _INTERNAL_INVARIANT_VIOLATED,
            f"{store.capability}: backing service is not a managed engine; bundle_v2's "
            "store_service_not_managed should have rejected this bundle",
        )
    return process.engine


def _run_canary_probe(
    manifest: EnvironmentBundleV2,
    store: StoreEntry,
    engine: ManagedEngine,
    *,
    context: SpawnContext,
) -> bool:
    """Creates the reserved object in world 0, then asserts it is NOT visible in world 1 — proving
    the two worlds are really isolated from each other, not just reachable on different ports."""
    capability = manifest.capabilities[store.capability]
    process_name = capability.service
    credentials = context.credentials.get(process_name)
    port0 = context.port_plan.port_for(process_name, 0)
    port1 = context.port_plan.port_for(process_name, 1)

    if engine is ManagedEngine.POSTGRES:
        credentials = _require_credentials(
            credentials, stage="conformance", process_name=process_name
        )
        _call_sql(
            context.sql_runner,
            stage="conformance",
            process_name=process_name,
            host="localhost",
            port=port0,
            user=credentials.username,
            password=credentials.password,
            dbname="w0",
            statement=(
                f'CREATE TABLE public."{_CONFORMANCE_CANARY_NAME}" (marker text); '
                f"INSERT INTO public.\"{_CONFORMANCE_CANARY_NAME}\" VALUES ('{_CONFORMANCE_MARKER}')"
            ),
        )
        rows = _call_sql(
            context.sql_runner,
            stage="conformance",
            process_name=process_name,
            host="localhost",
            port=port1,
            user=credentials.username,
            password=credentials.password,
            dbname="w1",
            statement=f"SELECT to_regclass('public.{_CONFORMANCE_CANARY_NAME}') IS NOT NULL",
            read_only=True,  # N8, p6-review-r2.
        )
        return not (rows and rows[0] and rows[0][0])
    if engine is ManagedEngine.REDIS:
        _call_redis(
            context.redis_runner,
            stage="conformance",
            process_name=process_name,
            host="localhost",
            port=port0,
            command=["SET", _CONFORMANCE_CANARY_NAME, _CONFORMANCE_MARKER],
        )
        value = _call_redis(
            context.redis_runner,
            stage="conformance",
            process_name=process_name,
            host="localhost",
            port=port1,
            command=["GET", _CONFORMANCE_CANARY_NAME],
        )
        return value is None
    if engine is ManagedEngine.RABBITMQ:
        # rabbitmq is never job-shared (§2b: not in `_ENGINE_STRATEGIES`'s `template_database`
        # set) — world 0 and world 1 are already separate broker processes on separate ports, so
        # there is no shared state left to leak between them. Declaring the queue in world 0 and
        # confirming world 1's own broker never saw it is what is left to prove — m8, p6-review-
        # r1: previously only ever INSPECTED (a read), so world 1's check compared against a
        # queue that had never been created anywhere, a vacuous pass regardless of isolation.
        credentials = _require_credentials(
            credentials, stage="conformance", process_name=process_name
        )
        _call_rabbitmq_action(
            context.rabbitmq_declare,
            stage="conformance",
            process_name=process_name,
            action="declare",
            host="localhost",
            port=port0,
            credentials=credentials,
            queue=_CONFORMANCE_CANARY_NAME,
            message=_CONFORMANCE_MARKER,
        )
        depth = _call_rabbitmq_with_retry(
            context.rabbitmq_inspector,
            stage="conformance",
            process_name=process_name,
            host="localhost",
            port=port1,
            credentials=credentials,
            queue=_CONFORMANCE_CANARY_NAME,
            accept=lambda value: value in (0, None),
        )
        # N15, p6-review-r2 (MINOR): no explicit delete here anymore. `run_conformance_gate`'s own
        # `reset_world` calls for BOTH worlds run right after this returns, and world 0's rabbitmq
        # reset (`datadir_copy`, its only legal strategy — §2b) wipes and restarts it from the
        # pristine baseline snapshot regardless — the same mechanism postgres/redis already rely
        # on for their own canary cleanup. Deleting HERE used to make `_verify_canary_absent`'s
        # LATER read of this same queue vacuous: it was already gone from an earlier, unrelated
        # step, proving nothing about whether the reset itself actually worked. A failed probe
        # (isolation broken) still returns here without a reset ever running — the reserved name
        # keeps that residual harmless (never collides with customer content).
        return depth in (0, None)
    return False  # pragma: no cover - ManagedEngine is closed; unreachable past the model layer.


def _verify_canary_absent(
    manifest: EnvironmentBundleV2,
    store: StoreEntry,
    engine: ManagedEngine,
    *,
    context: SpawnContext,
) -> bool:
    """§4: "assert it is gone" — checked against world 0's OWN namespace after both worlds reset,
    defense in depth against a reset that silently failed to actually seal a fresh baseline."""
    capability = manifest.capabilities[store.capability]
    process_name = capability.service
    credentials = context.credentials.get(process_name)
    port0 = context.port_plan.port_for(process_name, 0)

    if engine is ManagedEngine.POSTGRES:
        credentials = _require_credentials(
            credentials, stage="conformance", process_name=process_name
        )
        rows = _call_sql(
            context.sql_runner,
            stage="conformance",
            process_name=process_name,
            host="localhost",
            port=port0,
            user=credentials.username,
            password=credentials.password,
            dbname="w0",
            statement=f"SELECT to_regclass('public.{_CONFORMANCE_CANARY_NAME}') IS NOT NULL",
            read_only=True,  # N8, p6-review-r2.
        )
        return not (rows and rows[0] and rows[0][0])
    if engine is ManagedEngine.REDIS:
        value = _call_redis(
            context.redis_runner,
            stage="conformance",
            process_name=process_name,
            host="localhost",
            port=port0,
            command=["GET", _CONFORMANCE_CANARY_NAME],
        )
        return value is None
    if engine is ManagedEngine.RABBITMQ:
        credentials = _require_credentials(
            credentials, stage="conformance", process_name=process_name
        )
        depth = _call_rabbitmq_with_retry(
            context.rabbitmq_inspector,
            stage="conformance",
            process_name=process_name,
            host="localhost",
            port=port0,
            credentials=credentials,
            queue=_CONFORMANCE_CANARY_NAME,
            accept=lambda value: value in (0, None),  # N15, p6-review-r2.
        )
        return depth in (0, None)
    return False  # pragma: no cover - ManagedEngine is closed; unreachable past the model layer.


def run_conformance_gate(
    manifest: EnvironmentBundleV2,
    *,
    context: SpawnContext,
    baseline: BuildOutput,
    job_shared_handles: dict[str, SpawnedWorldProcess],
    world_handles: dict[int, dict[str, SpawnedWorldProcess]],
) -> tuple[bool, str | None]:
    """§4's 2-world canary, run once per attempt after baseline freeze: create the reserved
    `_alk_conformance` object in world 0, assert it is invisible in world 1, `reset` both, assert
    it is gone + every sentinel passes both worlds. TRULY never raises (M3, p6-review-r1) — every
    gate-procedure check returns `(False, "conformance_gate_failed")`, and a `ProcessRuntimeError`
    RAISED below this (B5's typed store-seam failures, `reset_world`'s own spawn/reseal path, a
    missing-credentials invariant) is now caught and degrades the SAME way rather than failing the
    whole job: §4's own words are "Fail -> effective parallelism 1 ... Loud, never silent," which
    governs the GATE'S RESULT, not just a False return from its own checks — a world that has not
    finished booting when the canary dials it (B4 narrows but does not eliminate this race) is an
    isolation-boundary problem exactly like a failed canary, not a reason to fail the job. Requires
    worlds 0 and 1 to already exist in `world_handles` — the caller (`ProcessRuntimeProvider`)
    provisions a throwaway 2-world pair before calling this, then reconciles down to 1 on a
    `False` return, or up to the job's real `W` on `True`.
    """
    store = _first_canary_store(manifest)
    if store is None:
        return (
            True,
            None,
        )  # §2e's own no_sql_store guarantee means this never actually happens.
    engine = _engine_for_store(manifest, store)

    world_index: int | None = None
    try:
        if not _run_canary_probe(manifest, store, engine, context=context):
            return False, "conformance_gate_failed"

        for world_index in (0, 1):
            handles, sentinel_ok = reset_world(
                manifest,
                world_index,
                context=context,
                baseline=baseline,
                job_shared_handles=job_shared_handles,
                existing_handles=world_handles.get(world_index, {}),
            )
            world_handles[world_index] = handles
            if not sentinel_ok:
                return False, "conformance_gate_failed"

        if not _verify_canary_absent(manifest, store, engine, context=context):
            return False, "conformance_gate_failed"
        return True, None
    except (ProcessRuntimeError, OSError, shutil.Error) as exc:
        # N9, p6-review-r2: widened past `ProcessRuntimeError` alone — `reset_world` below this
        # runs `rmtree`/`copytree`/`chown`/`chmod` (`_seal_world_store`'s own work), and a bare
        # filesystem fault there used to escape this "TRULY never raises" (M3) gate untyped.
        # N4, p6-review-r2: a raise from `reset_world` (via `_clone_or_reset_world`) mid-loop
        # carries whatever THIS world's own partial reseal produced (`exc.partial_handles`) —
        # merged here so a live engine the gate's own reset just spawned is not left unreferenced
        # in `world_handles` the moment the gate degrades instead of propagating the failure.
        partial = getattr(exc, "partial_handles", None)
        if partial is not None and world_index is not None:
            world_handles[world_index] = partial
        # The cause cannot travel in the returned `reason` string — that value is §5's own closed
        # `parallelism_degraded.reason` vocabulary (`conformance_gate_failed` | `fixed_port`) — so
        # "loud" means logged here, not encoded in the return.
        if isinstance(exc, ProcessRuntimeError):
            logger.error(
                "conformance gate raised %s/%s: %s degrading to effective parallelism 1 instead "
                "of failing the job",
                exc.stage,
                exc.code,
                exc,
            )
        else:
            logger.error(
                "conformance gate raised %s: %s degrading to effective parallelism 1 instead of "
                "failing the job",
                type(exc).__name__,
                exc,
            )
        return False, "conformance_gate_failed"


# --- §0.3/§4 rule 1 secrets lifetime (B3, p6-review-r1) ---------------------------------------


def _read_job_document(
    work_directory: Path,
    *,
    strict: bool = False,
    stage: str = "secrets",
) -> dict[str, Any] | None:
    """Read ``work_directory/job.json`` in one place.

    Returns ``None`` when ``job.json`` is absent so local and unit-test lanes keep working
    without a platform job file. When ``job.json`` is unreadable, invalid JSON, or not a JSON
    object, raises a typed ``ProcessRuntimeError`` if ``strict=True`` and otherwise logs at
    debug level and returns ``None``.
    """
    job_json_path = work_directory / "job.json"
    if not job_json_path.exists():
        return None
    try:
        raw = json.loads(job_json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if strict:
            raise ProcessRuntimeError(
                stage,
                "spawn_failed",
                f"{job_json_path}: unreadable or not valid JSON: {exc}",
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc
        logger.debug("%s: unreadable or not valid JSON; ignoring", job_json_path)
        return None
    if not isinstance(raw, dict):
        if strict:
            raise ProcessRuntimeError(
                stage,
                "spawn_failed",
                f"{job_json_path}: expected a JSON object, got {type(raw).__name__}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        logger.debug(
            "%s: expected a JSON object, got %s; ignoring",
            job_json_path,
            type(raw).__name__,
        )
        return None
    return raw


def _read_job_id(work_directory: Path) -> str:
    """Return the job identifier used by explicitly declared ``{{JOB_ID}}`` templates.

    Hosted execution guarantees ``/work/job.json`` with the platform job id. Local tests and
    direct SDK process-runtime use may omit it. They get a value unique to this call, never a
    shared constant, because ``{{JOB_ID}}`` isolates external dispatch namespaces (a LiveKit
    agent name) that other sandboxes on the same project also register in.
    """
    raw = _read_job_document(work_directory)
    value = str(raw.get("job_id") or "").strip() if raw is not None else ""
    return value or f"local-{secrets.token_hex(4)}"


def _dispatch_identity(job_id: str, attempt_id: str | None) -> str:
    """The identity that ``{{JOB_ID}}`` renders to: the job plus its attempt.

    A retry or rerun is a new attempt of the same job, and the superseded attempt's sandbox may
    still be registered with LiveKit, so two attempts must not share a dispatch name. Local runs
    have no attempt and use the job identity alone.
    """
    attempt = str(attempt_id or "").strip()
    return f"{job_id}-{attempt[:12]}" if attempt else job_id


def _read_job_metadata(work_directory: Path) -> dict[str, Any]:
    """Read raw ``metadata`` dict from ``work_directory/job.json``, or ``{}`` when absent."""
    raw = _read_job_document(work_directory)
    if raw is None:
        return {}
    metadata = raw.get("metadata")
    return dict(metadata) if isinstance(metadata, dict) else {}


def _read_customer_code_environment(work_directory: Path) -> dict[str, str]:
    """Return the platform's per-run environment for customer processes, or ``{}``.

    The platform decides at launch whether the run exports and writes the answer into
    ``/work/job.json`` as ``metadata.customer_code_environment``. A missing file, metadata or
    key leaves the run exactly as it would be without the feature, silently. A value of the wrong
    shape does too, but with one warning that names neither the key nor the value, so that
    someone can find out why the run is neither marked nor exporting. Nothing here raises. The
    shape is checked through `HarnessJobMetadata` (job.py); the names and the values are not
    re-checked, the platform already did.
    """
    metadata = _read_job_metadata(work_directory)
    if not metadata:
        return {}
    if "customer_code_environment" not in metadata:
        return {}
    try:
        typed = HarnessJobMetadata.model_validate(
            {"customer_code_environment": metadata["customer_code_environment"]}
        )
    except ValidationError:
        logger.warning(
            "the job's customer code environment is not a map of text to text; ignored"
        )
        return {}
    return dict(typed.customer_code_environment)


def read_job_json(
    work_directory: Path, unknown: Callable[[str], ProcessRuntimeError]
) -> Any | None:
    """`/work/job.json` as JSON, or None when there is none (a local run). One that cannot be read fails the spawn,
    with ``unknown`` saying which setting could not be told."""
    try:
        return json.loads((work_directory / "job.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise unknown(f"job.json cannot be read as JSON ({exc})") from exc


def _read_egress_allowed_hosts(work_directory: Path) -> tuple[str, ...] | None:
    """The hosts a controlled run allows the agent, from `/work/job.json` `metadata.egress_allowed_hosts`; None when
    the platform sent none (egress not controlled, or a local run). A `job.json` that cannot say, or a value that is
    not a list of host names, fails the spawn: a controlled run never starts with its egress uncontrolled."""
    raw = read_job_json(work_directory, _egress_unknown)
    if raw is None:
        return None
    metadata = raw.get("metadata", {}) if isinstance(raw, dict) else None
    if not isinstance(metadata, dict):
        raise _egress_unknown(
            f"job.json {'metadata' if isinstance(raw, dict) else 'top level'} is not an object"
        )
    if "egress_allowed_hosts" not in metadata:
        security = raw.get("security") if isinstance(raw, dict) else None
        raw_domains = (
            security.get("allowed_egress_domains")
            if isinstance(security, dict)
            else None
        )
        if not raw_domains:
            return None
        try:
            typed = HarnessJobMetadata.model_validate(
                {"egress_allowed_hosts": raw_domains}
            )
        except ValidationError as exc:
            reasons = "; ".join(
                f"{'.'.join(map(str, one['loc']))}: {one['msg']}"
                for one in exc.errors()
            )
            reason = f"job.json security.allowed_egress_domains is not a list of host names ({reasons})"
            raise _egress_unknown(reason) from exc
        return (
            None
            if not typed.egress_allowed_hosts
            else tuple(typed.egress_allowed_hosts)
        )
    try:
        typed = HarnessJobMetadata.model_validate(
            {"egress_allowed_hosts": metadata["egress_allowed_hosts"]}
        )
    except ValidationError as exc:
        reasons = "; ".join(
            f"{'.'.join(map(str, one['loc']))}: {one['msg']}" for one in exc.errors()
        )
        reason = f"job.json metadata.egress_allowed_hosts is not a list of host names ({reasons})"
        raise _egress_unknown(reason) from exc
    return (
        None
        if typed.egress_allowed_hosts is None
        else tuple(typed.egress_allowed_hosts)
    )


def _egress_unknown(reason: str) -> ProcessRuntimeError:
    """The spawn failure for a run whose allowed hosts cannot be told."""
    return ProcessRuntimeError(
        "egress", "spawn_failed", reason, domain=FailureDomain.INFRASTRUCTURE
    )


def _sealed_contract(bundle_dir: Path | None) -> dict[str, Any]:
    """The bundle's `contract.json`; empty when there is none to read."""
    try:
        contract = json.loads(
            (Path(bundle_dir) / "contract.json").read_text(encoding="utf-8")
        )
    except (OSError, TypeError, ValueError):
        return {}
    return contract if isinstance(contract, dict) else {}


# The processes whose tool calls are recorded by name: behind the world's door, or by the tool trace.
_TOOL_BINDINGS = frozenset({"ALK_WORLD_DOOR_BINDINGS", "ALK_TOOL_TRACE_BINDINGS"})


def _declared_tool_args(bundle_dir: Path | None) -> dict[str, list[str]]:
    """The argument names the sealed contract declares for each tool."""
    from .contract import ToolSpec

    tools = _sealed_contract(bundle_dir).get("tools")
    if not isinstance(tools, list):
        return {}
    declared: dict[str, list[str]] = {}
    for raw in tools:
        try:
            tool = ToolSpec.model_validate(raw)
        except ValidationError:
            continue
        if tool.name:
            declared[tool.name] = tool.args
    return declared


def _egress_tools_by_host(bundle_dir: Path | None) -> dict[str, str]:
    """The contract's tools by the host of the dependency they reach, so a blocked call can name its tool."""
    found: dict[str, str] = {}
    for dependency in _sealed_contract(bundle_dir).get("dependencies") or []:
        if not isinstance(dependency, dict):
            continue
        host = str((dependency.get("reached") or {}).get("host") or "").strip().lower()
        tools = [str(one) for one in dependency.get("used_by") or []]
        if host and tools:
            found[host] = ", ".join(tools)
    return found


def _egress_environment(
    context: SpawnContext,
    world_index: int,
    endpoints: dict[str, RuntimeEndpoint],
    configuration_addresses: dict[str, str],
) -> dict[str, str] | None:
    """The agent's proxy variables in a controlled run: this world's refusing proxy, started once per world and
    logging to the world's action log, with every host of the environment's own processes left off it and let through
    by it, for a client that ignores `NO_PROXY`."""
    cfg = getattr(context, "surface_config", None)
    host_aliases = dict(getattr(context, "site_host_aliases", None) or {})
    work_dir = getattr(context, "work_directory", None)
    if not host_aliases and work_dir is not None:
        host_aliases = read_site_host_aliases(
            work_dir,
            bundle_dir=getattr(context, "bundle_dir", None),
        )
    needs_surface_proxy = bool(
        (cfg and (cfg.host_overrides or cfg.read_only_writes)) or host_aliases
    )
    if context.egress_allowed_hosts is None and not needs_surface_proxy:
        return None
    hosts = {
        urlsplit(address).hostname or ""
        for address in configuration_addresses.values()
        if "://" in address
    }
    allowed_base = (
        context.egress_allowed_hosts
        if context.egress_allowed_hosts is not None
        else (cfg.allowed_sites if cfg else ())
    )
    sim_routes = (
        simulated_site_routes(context, world_index, endpoints)
        if getattr(context, "simulated_sites", None)
        and getattr(context, "site_keys", {}).get(world_index)
        else {}
    )
    proxy = context.egress_proxies.get(world_index)
    if proxy is None:
        database = next(
            (one for one in endpoints.values() if one.protocol == "postgres"), None
        )
        if database is None and not context.egress_proxies:
            logger.warning(
                "egress: the world has no postgres endpoint to hold its action log; calls outside the test world "
                "are refused but not recorded"
            )
        proxy_site_tls = world_site_tls(context, world_index)
        proxy = EgressProxy(
            (*allowed_base, *sorted(one for one in hosts if one)),
            PostgresLog(database.address) if database is not None else None,
            _egress_tools_by_host(context.bundle_dir),
            host_overrides=dict(cfg.host_overrides) if cfg else None,
            host_aliases=host_aliases or None,
            routes=sim_routes or None,
            read_only_writes=bool(cfg.read_only_writes) if cfg else False,
            site_tls=proxy_site_tls,
        )
        context.egress_proxies[world_index] = proxy
    proxy.set_routes(sim_routes, host_aliases=host_aliases if host_aliases else None)
    return proxy.environment(sorted(hosts))


def _agent_env_names(context: SpawnContext, process: SourceProcess) -> tuple[str, ...]:
    return (
        *(context.secret_values or {}).keys(),
        *(process.build_environment or {}).keys(),
        *(process.environment or {}).keys(),
        *(context.customer_code_environment or {}).keys(),
    )


def _read_policy_endpoint_config(work_directory: Path) -> Any:
    try:
        raw = json.loads((work_directory / "job.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _policy_unusable(f"job.json cannot be read as JSON ({exc})") from exc
    metadata = raw.get("metadata") if isinstance(raw, dict) else None
    if not isinstance(metadata, dict) or metadata.get("policy_endpoint") is None:
        return None
    try:
        return HarnessJobMetadata.model_validate(
            {"policy_endpoint": metadata["policy_endpoint"]}
        ).policy_endpoint
    except ValidationError as exc:
        raise _policy_unusable(
            "job.json metadata.policy_endpoint is not {base_url, url_mode?, model?, rl_attempt?}"
        ) from exc


def _read_policy_endpoint(
    work_directory: Path, secret_values: dict[str, str], secret_purposes: dict[str, str]
) -> tuple[str, str, str] | None:
    """RL path B: the trainer's base URL (`job.json` `metadata.policy_endpoint`) and its key, the one secret with the
    `policy_endpoint` purpose; None on every other run. A run that names an endpoint the spawn cannot use fails it:
    the agent never falls back to its own model while a trainer waits on its calls."""
    endpoint = _read_policy_endpoint_config(work_directory)
    if endpoint is None:
        return None
    keys = [
        value
        for alias, value in secret_values.items()
        if secret_purposes.get(alias) == SecretPurpose.POLICY_ENDPOINT.value
    ]
    if len(keys) != 1:
        raise _policy_unusable("a policy endpoint needs exactly one policy_endpoint secret")
    if isolation_mode() is not IsolationMode.PER_USER:
        # The trainer's agent runs here, beside the suite's hidden checks and reference answers; only its own OS
        # user keeps them out of reach, so a sandbox that runs every process as one user does not run path B.
        raise _policy_unusable(
            "a policy endpoint needs per-user process isolation, which this sandbox does not grant"
        )
    return endpoint.base_url, keys[0], endpoint.url_mode


def _read_policy_model(work_directory: Path) -> str | None:
    try:
        endpoint = _read_policy_endpoint_config(work_directory)
    except ProcessRuntimeError:
        return None
    return endpoint.model if endpoint is not None else None


def _policy_unusable(reason: str) -> ProcessRuntimeError:
    return ProcessRuntimeError(
        "spawn", "spawn_failed", reason, domain=FailureDomain.INFRASTRUCTURE
    )


def _policy_environment(
    context: SpawnContext,
    world_index: int,
    agent_env_names: Iterable[str] = (),
    *,
    process: SourceProcess | None = None,
) -> dict[str, str]:
    """The agent's model settings on a path-B run: this world's relay to the trainer, started once per world; none on
    every other run."""
    if context.policy_endpoint is None:
        return {}
    secret_purposes = getattr(context, "secret_purposes", None) or {}
    claims_target_provider = process is None or any(
        purpose == SecretPurpose.TARGET_PROVIDER
        or purpose == SecretPurpose.TARGET_PROVIDER.value
        for purpose in (process.secret_purposes or ())
    )
    try:
        if claims_target_provider:
            for name, purpose in secret_purposes.items():
                if (
                    purpose == SecretPurpose.TARGET_PROVIDER.value
                    and is_unsupported_policy_sdk_env(str(name))
                ):
                    raise UnsupportedPolicySDKError(
                        f"unsupported non-OpenAI SDK secret {name!r} on Path B run"
                    )
        relay = context.policy_relays.get(world_index)
        if relay is None:
            if len(context.policy_endpoint) == 2:
                base_url, key = context.policy_endpoint
                url_mode = "header"
            else:
                base_url, key, url_mode = context.policy_endpoint[:3]
            relay = PolicyRelay(
                base_url,
                key,
                simulation_call_file(context.work_directory, world_index),
                url_mode=url_mode,
                served_model=getattr(context, "policy_model", None),
            )
            context.policy_relays[world_index] = relay
        return relay.environment(agent_env_names)
    except UnsupportedPolicySDKError as exc:
        raise ProcessRuntimeError(
            "spawn", "policy_unsupported_sdk", str(exc), domain=FailureDomain.AGENT
        ) from exc


def _read_job_secret_purposes(work_directory: Path) -> dict[str, str]:
    """§0.2/§4.1: `/work/job.json` is the provisioner's own configuration source — `agent.
    secret_refs` (§1: `{alias: {manager, key, version, purpose}}`) is where each alias's REAL
    purpose comes from — never relabelled `target_provider` unconditionally, which would silently
    defeat `select_process_secrets`'s own `SOURCE_CHECKOUT` exclusion the moment a
    `source_checkout` alias ever reaches `secrets.json`. The two raises below use `spawn_failed`
    for a malformed `job.json`, which is a vocabulary stretch — §2f's domain rule for it is
    "infrastructure if a managed engine, `agent` if source," neither of which is what a
    config-read fault actually is; picked as the closest §4.6 code available, domain
    `infrastructure` (a corrupted upload, not a bundle-authoring fault the customer caused).
    """
    job_json_path = work_directory / "job.json"
    raw = _read_job_document(work_directory, strict=True, stage="secrets")
    if raw is None:
        # A real gap on the hosted path (§0.2 guarantees the file), not a local-lane default to
        # paper over silently — the caller still proceeds (a constructor-supplied `secret_purpose_
        # map`, or the local/test lane, never needs this file at all), but every alias in
        # `secrets.json` then has no purpose to match and is correctly dropped below, which would
        # otherwise look like a silent injection failure three layers down with nothing in the
        # log explaining why.
        logger.warning(
            "secrets: %s is absent; every alias in secrets.json will be dropped (no purpose to "
            "match) unless a secret_purpose_map was supplied",
            job_json_path,
        )
        return {}
    agent = raw.get("agent")
    refs = agent.get("secret_refs") if isinstance(agent, dict) else None
    if not isinstance(refs, dict):
        return {}
    return {
        str(alias): ref["purpose"]
        for alias, ref in refs.items()
        if isinstance(ref, dict) and isinstance(ref.get("purpose"), str)
    }


def _load_and_delete_secrets(
    secrets_path: Path,
    *,
    work_directory: Path,
    secret_purpose_map: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """§0 step 3 / §4 rule 1's lifetime rule: "the provisioner loads this file into memory at
    startup and deletes it immediately after loading, BEFORE ANY CUSTOMER PROCESS STARTS. The
    in-memory map lives for the whole job — `reset` restarts and `provision` reconciliations
    re-inject from memory."

    Each alias's purpose comes from `job.json`'s own `agent.secret_refs`
    (`_read_job_secret_purposes`) — NOT invented as `target_provider` for every alias, which would
    retire `select_process_secrets`'s own `SOURCE_CHECKOUT` exclusion the moment a
    `source_checkout` alias ever reached this file. `secret_purpose_map`, when given, overrides
    the job.json read entirely (the local/test lane's own shape — no `/work/job.json` on a dev
    box). An alias in `secrets.json` with no matching ref anywhere is dropped, not injected under
    a guessed purpose, and logged — `select_process_secrets` naturally never matches an alias
    absent from the purposes map, so nothing further is needed to enforce the drop.
    """
    if not secrets_path.exists():
        values: dict[str, str] = {}
    else:
        try:
            raw = json.loads(secrets_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProcessRuntimeError(
                "secrets",
                "spawn_failed",
                f"{secrets_path}: unreadable or not valid JSON: {exc}",
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc
        secrets_path.unlink(missing_ok=True)
        if not isinstance(raw, dict):
            raise ProcessRuntimeError(
                "secrets",
                "spawn_failed",
                f"{secrets_path}: expected a JSON object of alias -> value, got "
                f"{type(raw).__name__}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        values = {str(alias): str(value) for alias, value in raw.items()}

    all_purposes = (
        dict(secret_purpose_map)
        if secret_purpose_map is not None
        else _read_job_secret_purposes(work_directory)
    )
    dropped = sorted(alias for alias in values if alias not in all_purposes)
    if dropped:
        logger.warning(
            "secrets: %d alias(es) with no matching agent.secret_refs entry will never be "
            "injected into any process: %s",
            len(dropped),
            dropped,
        )
    purposes = {alias: all_purposes[alias] for alias in values if alias in all_purposes}
    return values, purposes


def _recorded_clones(
    receipt: ProviderProvisionReceipt,
    context: ProviderContext,
    spec: ProviderImportSpec,
) -> ProviderProvisionReceipt | None:
    """The receipt narrowed to the clones this run created, or None if it has none.

    Only owned resources recorded for this attempt and world are kept. The source
    agent, and the source response engine a Retell clone was copied from, are
    never kept, whatever the receipt says about them.
    """
    if (
        receipt.provider is not spec.type
        or receipt.attempt_id != context.attempt_id
        or receipt.world_id != context.world_id
    ):
        return None
    sources = {spec.source_target_id}
    for key in ("source_target_id", "source_response_engine_id"):
        value = receipt.metadata.get(key)
        if isinstance(value, str) and value.strip():
            sources.add(value.strip())
    owned = [
        resource
        for resource in receipt.resources
        if resource.owned and resource.id.strip() not in sources
    ]
    if not owned:
        return None
    # A copy, not a new receipt: validating one would refuse a dropped source target.
    return receipt.model_copy(update={"resources": owned})


# The lifetime asked for a provider's tool and webhook URL when the attempt's end is unknown,
# and the least ever asked for; the most is a day.
_PUBLIC_URL_DEFAULT_TTL_SECONDS = 7200
_PUBLIC_URL_MAX_TTL_SECONDS = 86400

# The most one provider cleanup pass spends sending deletes: the worlds' clones within the
# first, and what earlier passes left (already retried, so tried once) within the second. A
# delete already sent may run up to its 10 s request timeout past either. A stopped run makes
# two passes, ahead of its terminal and then in close(); for imported clones close()'s is the
# short, leftovers-only one: at most about 30 + 20 s of the 90 s best-effort share of the 120 s
# flush window, so close() still has time to stop the processes and upload their logs during a
# provider outage. A repository lifecycle target's destroy command is only kept from starting
# once the first has passed (the target is named as left over and stays recorded for the next
# pass); one already started runs to its own timeout from alk.yaml (120 s unless set, at most
# 1800 s), which neither bounds.
_PROVIDER_CLEANUP_PASS_SECONDS = 20.0
_PROVIDER_CLEANUP_RETRY_SECONDS = 10.0


def _provider_api_key_name(spec: ProviderImportSpec) -> str:
    return "VAPI_API_KEY" if spec.type.value == "vapi" else "RETELL_API_KEY"


# --- §4 provision / close: the stateful RuntimeProvider adapter -----------------------------------


class ProcessRuntimeProvider:
    """The §4 `RuntimeProvider`, structurally: a stateful adapter around this module's pure
    functions (`spawn_world`, `freeze_baseline`, `reset_world`, `run_conformance_gate`, ...),
    holding what a §3-shaped `EnvironmentRuntime` cannot carry itself — live process handles, the
    job's generated credentials, and the sealed baseline. `runtime.py`'s own `RuntimeProvider`
    Protocol is untouched (P5's docstring: "a later phase wires a Protocol-conforming, stateful
    adapter around the pure functions below") — wiring the existing local-SDK callers onto this
    shape is the refactor-sized "Implementation delta" §4 itself calls out, a separate change from
    this one; `provision`/`reset`/`close` below match §4's method shapes (not `runtime.py`'s older
    v1 ones — no `provider` field, `provision` takes `instances` and returns a list, `close` takes
    no `runtime` argument), since those are what this phase actually implements.

    Idempotency (§4 rule 1, "idempotent for the job identity") holds for repeated calls against the
    SAME instance — the normal in-job shape: the entrypoint constructs one provider per job and
    calls `provision` once, then `reset`/`provision` again for sick-world recovery, all against
    that one long-lived object for the guest process's whole life. Resuming after the GUEST
    PROCESS ITSELF restarts (a fresh `hosted_entrypoint` invocation after a crash) would need
    filesystem-observable state beyond what this class attempts — `write_build_output`'s own
    `inputs_digest` reuse (§2c: "the provisioner records it... as the baseline identity for
    attempt-retry reuse") is the one piece of that this module produces; resurrecting LIVE process
    handles across a process boundary is the entrypoint's own concern, out of this phase's file
    scope.

    n2, p6-review-r2: this class takes no lock over its own mutable state (`_world_handles`,
    `_runtimes`, `_context`, `_secrets_loaded`, ...) behind the `asyncio.to_thread` calls below —
    that is deliberate, not an oversight. v1.12 §4.5b makes the port NON-REENTRANT and puts
    serialization on the SCHEDULER, never the provider: every `provision`/`reset`/`healthy`/
    `close` call for one job must be serialized by the caller — `healthy` demotes state, so it
    writes and is in the set too (Q9, p6-review-r3). Do not add a lock here on the assumption one
    is missing; add it at the call site instead.
    """

    name = "hosted-process"

    def __init__(
        self,
        *,
        runner: ProcessRunner = default_process_runner,
        sync_run: Callable[..., subprocess.CompletedProcess] = declared_user_run,
        prober: CapabilityProber = default_capability_prober,
        sql_runner: SqlRunner = default_sql_runner,
        redis_runner: RedisCommandRunner = default_redis_command_runner,
        rabbitmq_inspector: RabbitmqQueueInspector = default_rabbitmq_queue_inspector,
        rabbitmq_declare: RabbitmqQueueDeclarer = default_rabbitmq_queue_declare_and_publish,
        rabbitmq_delete: RabbitmqQueueDeleter = default_rabbitmq_queue_delete,
        rabbitmq_import: RabbitmqDefinitionsImporter = default_rabbitmq_definitions_importer,
        copy: Callable[[Path, Path], None] | None = None,
        user_resolver: Callable[
            [str], "pwd.struct_passwd | None"
        ] = default_user_resolver,
        chown: user_files.Chown = user_files.chown_no_follow,
        build_step_timeout_seconds: float | None = None,
        token: Callable[[], str] | None = None,
        secrets_path: Path = Path("/run/futureagi/secrets.json"),
        close_wait_timeout_seconds: float = _TERMINATE_WAIT_SECONDS,
        secret_purpose_map: dict[str, str] | None = None,
        require_declared_user: bool = True,
        public_url_resolver: Callable[[int, int], str] | None = None,
        provider_targets: bool = True,
        provider_attempt_id: str | None = None,
        provider_expires_at: datetime | None = None,
        cpu_observer: Callable[[], float | None] = _cgroup_cpu_quota,
        mem_observer: Callable[[], float | None] = _cgroup_memory_limit_gib,
        listener_probe: Callable[[int], bool] | None = None,
        generic_artifact_root: Path | None = None,
        kit_root: Path | None = None,
        check_host_engine_binaries: bool = False,
        runtime_validation: bool = False,
        build_inputs_path: Path | None = None,
    ) -> None:
        self._check_host_engine_binaries = check_host_engine_binaries
        self._runner = runner
        self._sync_run = sync_run
        self._prober = prober
        self._sql_runner = sql_runner
        self._redis_runner = redis_runner
        self._rabbitmq_inspector = rabbitmq_inspector
        self._rabbitmq_declare = rabbitmq_declare
        self._rabbitmq_delete = rabbitmq_delete
        self._rabbitmq_import = rabbitmq_import
        self._copy = copy
        self._user_resolver = user_resolver
        self._chown = chown
        self._build_step_timeout_seconds = (
            _default_build_step_timeout_seconds()
            if build_step_timeout_seconds is None
            else build_step_timeout_seconds
        )
        self._token = token
        self._secrets_path = secrets_path
        # N12, p6-review-r2: `close()`'s own bound on the per-handle wait/kill escalation — §0.7's
        # 120s flush window is shared by every handle `_teardown_processes_and_directories` tears
        # down, so a caller close to that deadline can pass something tighter than the module
        # default without touching every OTHER termination call site's own timeout.
        self._close_wait_timeout_seconds = close_wait_timeout_seconds
        # N10, p6-review-r2: overrides the `/work/job.json` read entirely when supplied — the
        # local/test lane's own shape (no job.json on a dev box); a hosted caller leaves this
        # `None` and `_load_and_delete_secrets` reads `agent.secret_refs` itself.
        self._secret_purpose_map = secret_purpose_map
        # Construction-time default for `provision(require_declared_user=...)` when the caller
        # passes nothing (WorldPool does). Daytona forces the sandbox to a fixed non-root user
        # (svc-control) and rejects os_user overrides, so the hosted guest constructs this False +
        # a null user_resolver to run every process uniformly, since setuid/chown to svc-* is
        # impossible there.
        self._require_declared_user = require_declared_user
        self._public_url_resolver = public_url_resolver
        # False where nothing calls the provider's agent (RL path A, whose trainer is the agent): its world starts with no
        # provider target, so no provider lifecycle runs and no public URL is asked for.
        self._provider_targets = provider_targets
        self._provider_attempt_id = provider_attempt_id
        self._provider_expires_at = provider_expires_at
        self._generic_artifact_root = generic_artifact_root
        self._kit_root = kit_root
        self._runtime_validation = runtime_validation
        self._build_inputs_path = build_inputs_path
        self._build_input_env: dict[str, str] = {}
        self._diagnostic_work_directory: Path | None = None
        self._diagnostic_logs_retained = 0
        self._diagnostic_engine_secrets: dict[str, str] = {}

        self._manifest: EnvironmentBundleV2 | None = None
        self._bundle_digest: str | None = None
        self._context: SpawnContext | None = None
        self._build_output: BuildOutput | None = None
        self._job_shared_handles: dict[str, SpawnedWorldProcess] = {}
        self._world_handles: dict[int, dict[str, SpawnedWorldProcess]] = {}
        self._runtimes: dict[int, EnvironmentRuntime] = {}
        self._conformance_checked = False
        # B3, p6-review-r1: loaded once (`_load_and_delete_secrets`), on the FIRST provision call
        # for a job identity — `_secrets_loaded` latches so neither a later reconcile call nor a
        # bundle-digest rebuild (M6) ever tries to re-read a file `close()`/the load itself has
        # already deleted; §0.3's "re-inject from memory" is exactly these two dicts surviving on
        # `self` across every `provision`/`reset` call for the object's whole life.
        self._secret_values: dict[str, str] = {}
        self._secret_purposes: dict[str, str] = {}
        self._secrets_loaded = False
        self._provider_receipts: dict[int, ProviderProvisionReceipt] = {}
        self._provider_contexts: dict[int, ProviderContext] = {}
        # Clones whose cleanup left resources behind: (world index, the import spec that made
        # them, receipt narrowed to those resources). Kept apart from `_provider_receipts`,
        # which names the clone a world calls, so a rebuilt world never takes a half-deleted
        # clone for its own; each later cleanup pass tries them again with the spec that made
        # them, never a later bundle's. Cleared by `close()`.
        self._provider_cleanup_pending: list[
            tuple[int, ProviderImportSpec, ProviderProvisionReceipt]
        ] = []
        # Repository lifecycle targets not known to be deleted, as ``w<world> <kind> <id>``:
        # a destroy command that failed, including on a world rebuilt mid-run, or one a pass
        # deadline kept from starting. Each later pass names them. Only report entries: a failed
        # destroy is not run again, since a rebuilt world's provision writes its own context and
        # receipt into the same folder. Cleared by `close()`.
        self._provider_lifecycle_left: list[str] = []

        # C2 §1 rule 3 / §2 / §4 provider-instance state (per attempt): the effective ceiling
        # latch (monotone non-increasing), the degrade ledger, the in-memory retained scan
        # port-set (ports only, never values, never written to build.json), and the FIRST
        # build's frozen port plan (carried forward UNCHANGED on the reconcile path — C1 §2 /
        # C2 §1 rule 4 (b)). All reset only by a new attempt (`close()`); carried FORWARD across
        # a same-job-identity digest rebuild.
        self._cpu_observer = cpu_observer
        self._mem_observer = mem_observer
        self._listener_probe = listener_probe or _default_listener_probe
        self._effective_ceiling: int | None = None
        self._degrade_ledger: list[dict[str, JsonValue]] = []
        self._retained_scan_ports: set[int] = set()
        self._frozen_port_plan: PortPlan | None = None
        self._last_blocked_egress_hosts: tuple[str, ...] = ()

    def blocked_egress_hosts(self, world_index: int | None = None) -> tuple[str, ...]:
        """Hosts refused by the local EgressProxy during this attempt (survives close())."""
        if self._context is not None and self._context.egress_proxies:
            proxies = (
                [self._context.egress_proxies[world_index]]
                if world_index is not None and world_index in self._context.egress_proxies
                else list(self._context.egress_proxies.values())
                if world_index is None
                else []
            )
            hosts = [host for proxy in proxies for host in proxy.blocked_hosts()]
            if hosts:
                return tuple(dict.fromkeys(hosts))
        return self._last_blocked_egress_hosts if world_index is None else ()

    def clear_blocked_egress_hosts(self, world_index: int | None = None) -> None:
        """Clear refused-host history for one world or all worlds on this provider."""
        if world_index is None:
            self._last_blocked_egress_hosts = ()
        if self._context is not None and self._context.egress_proxies:
            proxies = (
                [self._context.egress_proxies[world_index]]
                if world_index is not None and world_index in self._context.egress_proxies
                else list(self._context.egress_proxies.values())
                if world_index is None
                else []
            )
            for proxy in proxies:
                proxy.clear_blocked()

    @property
    def stubbed_stdio_mcp(self) -> bool:
        """Whether any spawned world process stubbed stdio MCP servers during validation."""
        return any(
            h.stubbed_stdio_mcp
            for handles in self._world_handles.values()
            for h in handles.values()
        )

    async def provision(
        self,
        bundle: EnvironmentBundleV2,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any
        | None = None,  # accepted for §4 shape-compatibility; not consumed here —
        # evidence-seam wiring is out of this phase's scope, same as `runtime.py`'s own providers.
        instances: int = 1,
        require_declared_user: bool | None = None,
    ) -> list[EnvironmentRuntime]:
        import asyncio

        if self._check_host_engine_binaries:
            preflight_host_engine_binaries(bundle)

        # None => use the construction-time default (WorldPool passes nothing; the hosted guest
        # constructs the provider with require_declared_user=False for Daytona's fixed-user sandbox).
        if require_declared_user is None:
            require_declared_user = self._require_declared_user
        return await asyncio.to_thread(
            self._provision_sync,
            bundle,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=work_directory,
            instances=instances,
            require_declared_user=require_declared_user,
        )

    # --- C2 §1/§2/§4/§6 pipeline helpers -----------------------------------------------------

    @property
    def degrade_events(self) -> list[dict[str, JsonValue]]:
        """Why this provider made fewer instances than asked, in order (`resource_limited`, `fixed_port`, ...)."""
        return [dict(event) for event in self._degrade_ledger]

    def _append_degrade(self, reason: str, from_w: int, to_w: int) -> None:
        """C2 §6 dedup rule: a repeat failure with an already-present reason UPDATES that entry's
        `to_w` downward — never a second entry. After any mutation the ledger is normalized to a
        strictly-decreasing `to_w` chain (see `_normalize_degrade_ledger`), so the recorded
        `from_w`/order is independent of the firing order."""
        for event in self._degrade_ledger:
            if event["reason"] == reason:
                event["to_w"] = to_w
                self._normalize_degrade_ledger()
                return
        self._degrade_ledger.append({"reason": reason, "from_w": from_w, "to_w": to_w})
        self._normalize_degrade_ledger()

    def _normalize_degrade_ledger(self) -> None:
        """C2 §6 / C4 §2: force the ledger into a strictly-decreasing `to_w` chain regardless of
        the order the reasons fired in. Updating an existing reason's `to_w` in place (dedup) can
        lower an earlier entry below a later one — e.g. lowering the always-first `resource_limited`
        below a carried `world_start_failed` on a digest rebuild — leaving `to_w` non-decreasing.
        Keep ≤1 entry per reason (dedup already guarantees this), ORDER entries by `to_w`
        descending, and RE-DERIVE each entry's `from_w` from its predecessor's `to_w` — the
        attempt's requested W (the largest recorded `from_w`, i.e. the ceiling the FIRST degrade
        entered) for the leading entry."""
        if not self._degrade_ledger:
            return
        requested = max(int(event["from_w"]) for event in self._degrade_ledger)
        ordered = sorted(
            self._degrade_ledger, key=lambda event: int(event["to_w"]), reverse=True
        )
        previous = requested
        for event in ordered:
            event["from_w"] = previous
            previous = int(event["to_w"])
        self._degrade_ledger = ordered

    def _read_declared_resources(
        self, work_directory: Path
    ) -> tuple[float | None, float | None]:
        """The DECLARED job.json fit inputs (C2 §2 fail-closed fallback): `runtime.cpu_units`
        (vCPU) and `runtime.memory_mb`→GiB. An absent or unreadable file returns
        `(None, None)`; admission then requires observed bounds for both dimensions."""
        path = work_directory / "job.json"
        if not path.is_file():
            return (None, None)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return (None, None)
        runtime = raw.get("runtime") if isinstance(raw, dict) else None
        if not isinstance(runtime, dict):
            return (None, None)
        cpu = runtime.get("cpu_units")
        mem = runtime.get("memory_mb")
        cpu_val = float(cpu) if isinstance(cpu, (int, float)) else None
        mem_val = float(mem) / 1024.0 if isinstance(mem, (int, float)) else None
        return (cpu_val, mem_val)

    def _verify_secret_refs_resolved(self, work_directory: Path) -> None:
        """C2 §4 item 1b / D10: every DECLARED `agent.secret_refs` alias (job.json) MUST have a
        value in the loaded secrets — an individual unresolvable ref is a typed JOB FAILURE, fail
        closed (a partially-scanned run silently bypasses the mandatory scan). Skipped when a
        `secret_purpose_map` override is supplied (the local/test lane has no job.json)."""
        if self._secret_purpose_map is not None:
            return
        declared = _read_job_secret_purposes(work_directory)
        missing = sorted(
            alias for alias in declared if alias not in self._secret_values
        )
        if missing:
            raise ProcessRuntimeError(
                "secrets",
                "spawn_failed",
                "declared agent.secret_refs alias(es) with no value in the loaded secrets "
                f"(fail closed, C2 §4): {missing}",
                domain=FailureDomain.INFRASTRUCTURE,
            )

    @staticmethod
    def _resolve_admission_environment_needs(
        bundle: EnvironmentBundleV2,
        bundle_dir: Path | None,
        work_directory: Path,
    ) -> tuple[str, ...]:
        """Collect surface ``environment_needs`` from bundle metadata, contract, and job.json for admission."""
        needs: list[str] = []
        raw_meta_needs = (bundle.metadata or {}).get("environment_needs")
        if isinstance(raw_meta_needs, (list, tuple, set)):
            for item in raw_meta_needs:
                if isinstance(item, str) and item.strip():
                    norm = item.strip().lower()
                    if norm not in needs:
                        needs.append(norm)
        if bundle_dir is not None:
            contract_path = Path(bundle_dir) / "contract.json"
            if contract_path.is_file():
                try:
                    raw_contract = json.loads(contract_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raw_contract = None
                if isinstance(raw_contract, dict):
                    c_needs = raw_contract.get("environment_needs")
                    if isinstance(c_needs, list):
                        for item in c_needs:
                            if isinstance(item, str) and item.strip():
                                norm = item.strip().lower()
                                if norm not in needs:
                                    needs.append(norm)
        job_path = work_directory / "job.json"
        if job_path.is_file():
            try:
                raw_job = json.loads(job_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw_job = None
            meta = raw_job.get("metadata") if isinstance(raw_job, dict) else None
            if isinstance(meta, dict) and meta.get("desktop_environment"):
                if "desktop" not in needs:
                    needs.append("desktop")
        return tuple(needs)

    def _run_admission(
        self,
        requested: int,
        work_directory: Path,
        *,
        environment_needs: Iterable[str] | None = None,
    ) -> int:
        """Stage 1 — C2 §2 admission clamp using RUNTIME-OBSERVED sandbox resources with a
        per-dimension DECLARED fallback. Refuses execution if no safe slot fits."""
        try:
            cpu_observed = self._cpu_observer()
        except Exception:  # observation must never raise admission (C2 §2)
            cpu_observed = None
        try:
            mem_observed = self._mem_observer()
        except Exception:
            mem_observed = None
        cpu_declared, mem_declared = self._read_declared_resources(work_directory)
        return admit_parallelism(
            requested,
            cpu_observed=cpu_observed,
            mem_observed_gib=mem_observed,
            cpu_declared=cpu_declared,
            mem_declared_gib=mem_declared,
            environment_needs=environment_needs,
        )

    def _run_pre_plan_scan(
        self, bundle: EnvironmentBundleV2, ceiling: int, *, is_digest_rebuild: bool
    ) -> int:
        """Stage 2 — C2 §4 pre-plan literal-endpoint secret scan (two tiers). Runs only while
        the incoming `ceiling > 1` (C2 §1 rule 2). On a digest rebuild the value scan does NOT
        re-run (secrets file deleted); the RETAINED port-set is re-classified against the NEW
        manifest's declared-port set instead. Returns the (possibly lowered-to-1) ceiling."""
        declared = declared_fixed_ports(bundle)

        if is_digest_rebuild:
            # Reclassify the retained port-set against the NEW declared set (C2 §4 item 4 /
            # §1 rule 3 scan-staleness) — BEFORE plan_ports. Ports only; no value is read.
            if ceiling > 1:
                newly_declared = self._retained_scan_ports & set(declared)
                if newly_declared:
                    self._append_degrade("literal_local_endpoint", ceiling, 1)
                    logger.warning(
                        "pre-plan scan (digest rebuild): retained loopback port(s) %s are now "
                        "declared fixed ports; degrading to effective parallelism 1",
                        sorted(newly_declared),
                    )
                    return 1
            return ceiling

        if ceiling <= 1:
            # C2 §1 rule 2 / C1 §5.4 W-scoping: no scan, no warning at ceiling 1 (today's
            # behavior exactly). Nothing is retained — a ceiling-1 first build that later digest-
            # rebuilds stays at 1 (the carried ceiling floors it), so there is nothing to
            # reclassify.
            return ceiling

        # Fresh scan of the resolved secret VALUES (ceiling > 1).
        found = scan_loopback_ports(self._secret_values)
        all_ports: set[int] = set()
        for ports in found.values():
            all_ports |= ports
        self._retained_scan_ports = all_ports

        declared_hit_alias: str | None = None
        declared_hit_port: int | None = None
        warn: list[tuple[str, int]] = []
        for alias, ports in found.items():
            for port in sorted(ports):
                if port in declared:
                    if declared_hit_alias is None:
                        declared_hit_alias, declared_hit_port = alias, port
                else:
                    warn.append((alias, port))
        if declared_hit_alias is not None:
            # Degrade tier — FIRST set the ceiling to 1 + ledger, THEN plan at W=1 (§4 item 3).
            self._append_degrade("literal_local_endpoint", ceiling, 1)
            logger.warning(
                "pre-plan scan: secret %r carries a loopback literal on declared port %d; "
                "degrading to effective parallelism 1 (the declared port is then honored)",
                declared_hit_alias,
                declared_hit_port,
            )
            return 1
        for alias, port in warn:
            # Warn tier — W unchanged (§4 item 2b). Alias + port only, never the value.
            logger.warning(
                "pre-plan scan: secret %r carries a loopback literal on non-declared port %d; "
                "nothing binds it at any parallelism — running at the requested count (a "
                "declared capability variable is additionally re-asserted world-correct)",
                alias,
                port,
            )
        return ceiling

    def _knob_bearing_process_names(self) -> frozenset[str]:
        """C1 §4 operational definition: a process is knob-bearing iff its `environment` carries
        the key `FI_WORKER_HEALTH_PORT` (authored unconditionally by Track A′, so the key's
        presence is the mark — never a guess about "is this a worker")."""
        if self._manifest is None:
            return frozenset()
        return frozenset(
            process.name
            for process in self._manifest.processes
            if isinstance(process, SourceProcess)
            and "FI_WORKER_HEALTH_PORT" in process.environment
        )

    def _world_process_log_tail(
        self, exc: BaseException, world_index: int
    ) -> tuple[str | None, str]:
        """Recover the failing process name and its log tail from a world-build failure. The
        name comes from the typed `ProcessRuntimeError.process`; the log tail from that
        process's own published partial handle (`exc.partial_handles`) if present, else its
        on-disk `process.log`."""
        process_name = getattr(exc, "process", None)
        partial = getattr(exc, "partial_handles", None)
        if isinstance(partial, dict) and process_name in partial:
            try:
                return process_name, partial[process_name].handle.captured_output()
            except Exception:
                pass
        if process_name is not None and self._context is not None:
            log_path = (
                world_scratch_dir(
                    self._context.work_directory, world_index, process_name
                )
                / "process.log"
            )
            try:
                return process_name, user_files.read_text(log_path)
            except OSError:
                pass
        return process_name, ""

    def _attribute_and_apply(
        self, exc: BaseException, world_index: int, from_ceiling: int
    ) -> None:
        """C1 §4 / C2 §5 rule 3 attribution for a world-≥1 gate-branch build failure. Either
        RAISES a terminal `port_not_consumable` job failure (world 0 internally inconsistent, no
        salvage), or records the graceful `world_start_failed` / `conformance_gate_failed`
        degrade (ceiling→1 + ledger) and returns."""
        assert self._manifest is not None and self._frozen_port_plan is not None
        process_name, log_tail = self._world_process_log_tail(exc, world_index)
        knob = process_name in self._knob_bearing_process_names()
        reason = attribute_world_start_failure(
            process_name=process_name,
            log_tail=log_tail,
            manifest=self._manifest,
            port_plan=self._frozen_port_plan,
            knob_bearing=knob,
        )
        if reason == "port_not_consumable":
            logger.warning(
                "world %d could not bind its own port (%s); continuing on one world",
                world_index,
                process_name,
            )
            reason = "world_start_failed"
        self._append_degrade(reason, from_ceiling, 1)

    def _raise_port_not_consumable(
        self, process_name: str | None, *, knob_bearing: bool = False
    ) -> None:
        """C1 §4 decision 2 / C2 §5 rule 3: a TERMINAL job failure, raised out-of-band — never a
        ledger append, never a ceiling drop, never a synthetic `conformance=False`.

        Two distinct causes reach this one terminal: a `fixed_port_consumable` process (e.g.
        tools-api, rewritten by the harness itself to read `$FI_TOOLS_PORT`) still binding its
        old fixed port, or a `knob_bearing` LiveKit worker whose `sitecustomize` isolation hook
        did not take effect. Neither is something the operator can fix by editing the agent under
        test -- that is precisely what this whole mechanism exists to avoid -- so the message
        never tells them to. `knob_bearing` is only ever True from the attribution arm that
        already identified a specific worker process; the declared-port listener check below
        cannot name one, so it always gets the generic wording.
        """
        located = f" ({process_name})" if process_name else ""
        if knob_bearing:
            detail = (
                "the harness could not isolate this world's LiveKit worker: its "
                "worker-isolation hook did not take effect (unsupported livekit-agents version, "
                "a Python interpreter started with -S/-I/-E so sitecustomize was skipped, or a "
                f"worker that is not a Python livekit-agents process){located}; check the worker "
                "log for 'livekit worker isolation applied: mode=', or request parallelism=1 to "
                "run serially"
            )
        else:
            detail = (
                "a declared, harness-rewritten port was not actually bound at its assigned "
                f"value{located}; check the process log for why the rewritten port env was not "
                "honored, or request parallelism=1 to run serially (the declared port is then "
                "honored)"
            )
        raise ProcessRuntimeError(
            "provision",
            "port_not_consumable",
            detail,
            process=process_name,
            domain=FailureDomain.AGENT,
        )

    def _check_no_declared_port_listener(self, bundle: EnvironmentBundleV2) -> None:
        """C1 §4 gate declared-port LISTENER check — a DISTINCT provision step at effective
        W>1, AFTER the gate worlds build: no listener may exist on ANY declared `fixed_port`
        value. A listener found → TERMINAL `port_not_consumable`, raised out-of-band. It does
        NOT set `build_output.conformance`, does NOT append a ledger entry, and does NOT change
        `run_conformance_gate`'s return vocabulary (C1 §4 locus decoupling)."""
        for port in sorted(declared_fixed_ports(bundle)):
            if self._listener_probe(port):
                self._raise_port_not_consumable(None)

    def _mirror_ledger(
        self, build_output: BuildOutput, requested: int, effective: int
    ) -> None:
        """C4 §2 / C2 §6: mirror the provider-instance degrade ledger + the latched ceiling onto
        `build.json`'s durable read surface on every write. The legacy scalar `degrade_reason`
        mirrors the FINAL state (the last ledger entry's reason) whenever `effective < requested`,
        else `None`."""
        build_output.requested_parallelism = requested
        build_output.effective_parallelism = effective
        build_output.degrade_events = [dict(event) for event in self._degrade_ledger]
        if effective < requested and self._degrade_ledger:
            build_output.degrade_reason = str(self._degrade_ledger[-1]["reason"])
        else:
            build_output.degrade_reason = None

    def _reset_identity_on_build_failure(self, is_digest_rebuild: bool) -> None:
        """N3 / C2 §1 rule 3: on a build/freeze failure clear the not-yet-committed job identity so
        an in-process retry re-attempts the build. On a FIRST build clear it fully (nothing to
        carry). On a DIGEST REBUILD keep the PREVIOUS successful `_manifest`/`_bundle_digest` (and
        the carried `_effective_ceiling`/`_degrade_ledger`, which are never reset here) so the retry
        re-enters the rebuild path — carrying the ceiling + ledger FORWARD (per-attempt monotone)
        instead of the fresh-first-build path, which would wipe the ledger and let the ceiling grow
        back."""
        if is_digest_rebuild:
            return
        self._manifest = None
        self._bundle_digest = None

    def _provision_sync(
        self,
        bundle: EnvironmentBundleV2,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        instances: int,
        require_declared_user: bool,
    ) -> list[EnvironmentRuntime]:
        if bundle.runtime.kind is RuntimeKindV2.SCENARIOS_ONLY:
            raise ProcessRuntimeError(
                "build",
                "runtime_unsupported",
                "This scenario bundle has no executable agent.",
            )
        bundle_digest = bundle.digest
        requested = instances
        open_for_users = (
            isolation_mode() is IsolationMode.PER_USER or os.geteuid() == 0
        )
        if isolation_mode() is IsolationMode.PER_USER:
            _require_template_world_databases(bundle)
            _open_for_declared_users(work_directory, instances)
            _open_seed_files_for_declared_users(bundle, bundle_dir)
        elif open_for_users:
            _open_for_declared_users(work_directory, instances)
        # C2 §1 rule 4's crisp trichotomy, keyed on WHICH branch runs. FIRST BUILD and DIGEST
        # REBUILD both take the first-call branch (plan + scan run, stage-5 catches ARMED);
        # RECONCILE takes the else branch (carry the first plan forward, catches NOT armed).
        first_or_rebuild = (
            self._manifest is None or self._bundle_digest != bundle_digest
        )
        is_digest_rebuild = (
            self._manifest is not None and self._bundle_digest != bundle_digest
        )

        if first_or_rebuild:
            if self._manifest is not None:
                # M6, p6-review-r1: a bundle-digest change used to reassign this instance's own
                # identity fields straight over the PREVIOUS job's still-running processes and
                # still-allocated ports — §4.1's "never duplicates" broken in the one case this
                # branch exists for. Full teardown first (same mechanism `close()` uses, minus
                # the secrets unlink — this is a re-sealed bundle, not a new job identity, so the
                # in-memory secret map must survive it).
                self._teardown_processes_and_directories(work_directory)
                if open_for_users:
                    # The teardown removed the directories opened above.
                    _open_for_declared_users(work_directory, instances)
            if not self._secrets_loaded:
                # C2 §4 item 1: HOISTED to BEFORE plan_ports (stage 2 needs the resolved values).
                # B3 / §0.3: loaded and the file deleted BEFORE any customer process starts.
                self._secret_values, self._secret_purposes = _load_and_delete_secrets(
                    self._secrets_path,
                    work_directory=work_directory,
                    secret_purpose_map=self._secret_purpose_map,
                )
                self._secrets_loaded = True
            from .input_requests import BUILD_INPUTS_RELPATH, load_build_input_env

            # Build inputs always live OUTSIDE the sealed bundle directory so preflight's
            # strict manifest file-list check (`_verify_path_safety`) stays untouched.
            merged_build_inputs: dict[str, str] = {}
            for candidate_inputs in (
                bundle_dir.parent.parent / BUILD_INPUTS_RELPATH,
                bundle_dir.parent / BUILD_INPUTS_RELPATH,
                work_directory / "authoring" / BUILD_INPUTS_RELPATH,
                self._build_inputs_path,
            ):
                if candidate_inputs is not None:
                    merged_build_inputs.update(load_build_input_env(candidate_inputs))
            self._build_input_env = merged_build_inputs
            # C2 §4 item 1b / D10: a per-ref resolution gap is a typed JOB FAILURE (fail closed);
            # a corrupt/missing file already raised inside the load above.
            self._verify_secret_refs_resolved(work_directory)

            self.clear_blocked_egress_hosts()
            # A fresh attempt (FIRST BUILD, not a digest rebuild) starts the per-attempt state
            # cleared; a DIGEST REBUILD carries ceiling + ledger + retained port-set FORWARD.
            if not is_digest_rebuild:
                self._degrade_ledger = []
                self._retained_scan_ports = set()

            # STAGE 1 — admission clamp (C2 §2). W′ from runtime-observed resources, declared
            # fallback; never raises. Ledger `resource_limited` iff admission ITSELF clamps below
            # requested — attributed to admission alone, so a rebuild whose ceiling is floored by
            # a CARRIED-FORWARD lower ceiling (from a prior world_start_failed etc.) does not
            # spuriously attribute that reduction to `resource_limited`.
            admission_env_needs = self._resolve_admission_environment_needs(
                bundle, bundle_dir, work_directory
            )
            admitted = self._run_admission(
                requested, work_directory, environment_needs=admission_env_needs
            )
            if is_digest_rebuild and self._effective_ceiling is not None:
                # C2 §1 rule 3: the ceiling is monotone non-increasing across a rebuild. Clamp the
                # fresh admission to the CARRIED ceiling BEFORE attributing `resource_limited`, and
                # record it only when it strictly decreases that ceiling — otherwise a fresh
                # admission that merely equals/exceeds the carried ceiling would append a
                # `resource_limited` entry with a `to_w` higher than an already-carried later
                # (e.g. `world_start_failed`) entry, breaking the ledger's strictly-decreasing
                # `to_w` invariant (C2 §6).
                ceiling = min(admitted, self._effective_ceiling)
                if ceiling < self._effective_ceiling:
                    self._append_degrade("resource_limited", requested, ceiling)
            else:
                ceiling = admitted
                if admitted < requested:
                    self._append_degrade("resource_limited", requested, admitted)

            # STAGE 2 — pre-plan literal-endpoint secret scan (C2 §4). May lower the ceiling to 1
            # (degrade tier) or reclassify the retained port-set on a digest rebuild.
            ceiling = self._run_pre_plan_scan(
                bundle, ceiling, is_digest_rebuild=is_digest_rebuild
            )

            # STAGE 3 — port plan (C1 §2), with the post-clamp/post-scan ceiling, NEVER raw W.
            # Avoid already-bound loopback ports so multiple concurrent local runs on one host
            # never collide on 127.0.0.1:14000 (world-db) or 15000.
            port_plan = plan_ports(bundle, instances=ceiling, avoid_in_use=True)
            if port_plan.effective_instances < ceiling:
                # A code-fixed `fixed_port` forced effective 1 inside plan_ports (§1/§2). The
                # PIPELINE appends the ledger entry; the PortPlan carries only the legacy string.
                self._append_degrade(
                    "fixed_port", ceiling, port_plan.effective_instances
                )
            ceiling = port_plan.effective_instances
            self._effective_ceiling = ceiling
            # C1 §2 freeze locus: this FIRST build's plan is carried forward UNCHANGED by every
            # later reconcile call (the else branch below no longer re-derives it).
            self._frozen_port_plan = port_plan

            # First call for this job identity, or the bundle changed underneath it (§2c: a
            # digest mismatch forces a rebuild) — build once, seed+freeze once, gate once.
            credentials = generate_engine_credentials(bundle, token=self._token)
            self._diagnostic_engine_secrets = _engine_diagnostic_secrets(
                credentials, ceiling
            )
            self._diagnostic_work_directory = work_directory
            job_id = _read_job_id(work_directory)
            simulated_sites = read_simulated_sites(bundle.metadata)
            site_host_aliases = read_site_host_aliases(
                work_directory,
                bundle_metadata=bundle.metadata,
                bundle_dir=bundle_dir,
            )
            browser_sites = read_browser_allowed_sites(
                work_directory, bundle_metadata=bundle.metadata
            )
            surface_cfg = read_surface_config(
                work_directory, bundle_metadata=bundle.metadata
            )
            context = SpawnContext(
                work_directory=work_directory,
                port_plan=port_plan,
                credentials=credentials,
                secret_values=self._secret_values,
                secret_purposes=self._secret_purposes,
                job_id=job_id,
                dispatch_id=_dispatch_identity(job_id, self._provider_attempt_id),
                customer_code_environment=_read_customer_code_environment(
                    work_directory
                ),
                egress_allowed_hosts=_read_egress_allowed_hosts(work_directory),
                policy_endpoint=_read_policy_endpoint(
                    work_directory, self._secret_values, self._secret_purposes
                ),
                policy_model=_read_policy_model(work_directory),
                browser_allowed_sites=browser_sites,
                simulated_sites=simulated_sites,
                site_host_aliases=site_host_aliases,
                surface_config=surface_cfg,
                # Read only where the job or bundle has sites/surface: a job with no browser never parses the contract for one.
                needs_browser=contract_needs_browser(bundle_dir)
                if (
                    browser_sites is not None
                    or simulated_sites
                    or (surface_cfg is not None and surface_cfg.has_browser)
                )
                else False,
                runner=self._runner,
                sync_run=self._sync_run,
                prober=self._prober,
                copy=self._copy,
                user_resolver=self._user_resolver,
                require_declared_user=require_declared_user,
                chown=self._chown,
                build_step_timeout_seconds=self._build_step_timeout_seconds,
                sql_runner=self._sql_runner,
                redis_runner=self._redis_runner,
                rabbitmq_inspector=self._rabbitmq_inspector,
                rabbitmq_declare=self._rabbitmq_declare,
                rabbitmq_delete=self._rabbitmq_delete,
                rabbitmq_import=self._rabbitmq_import,
                bundle_dir=bundle_dir,
                generic_artifact_root=self._generic_artifact_root,
                kit_root=self._kit_root,
                job_metadata=_read_job_metadata(work_directory),
                retain_process_log=self._retain_process_log,
                runtime_validation=self._runtime_validation,
                build_inputs=dict(self._build_input_env),
            )
            # N3, p6-review-r2 (MAJOR): the job identity (`_manifest`/`_bundle_digest`) is
            # committed only AFTER `build_process_trees`/`freeze_baseline` both succeed —
            # committing it first used to leave a failed first `provision()` claiming an identity
            # with no build output, so an in-process retry (the same bundle, e.g. `hosted_
            # scheduler.py`'s background `_reconcile`) took the RECONCILE branch below instead of
            # retrying the build, and hit the "context/build_output unset" invariant instead of
            # the real, often-retryable cause.
            try:
                build_process_trees(bundle, source_root=source, context=context)
                freeze_result = freeze_baseline(
                    bundle, bundle_digest=bundle_digest, context=context
                )
            except (OSError, shutil.Error) as exc:
                # §4.6 — filesystem failures during provisioning are `infrastructure`. This
                # phase's own copy-heavy work (build trees, baseline snapshot/seal) can raise a raw
                # filesystem error covering EITHER a source build tree or a managed baseline seal —
                # `store_statement_failed` is a vocabulary stretch for a build-tree copy fault (the
                # closest §2f code in a closed table with no generic `provisioner_io_failed`), but
                # the domain is `infrastructure` either way, so it is set directly here rather than
                # left to the fallback map.
                self._reset_identity_on_build_failure(is_digest_rebuild)
                raise ProcessRuntimeError(
                    "baseline",
                    "store_statement_failed",
                    str(exc),
                    domain=FailureDomain.INFRASTRUCTURE,
                ) from exc
            except BaseException:
                self._reset_identity_on_build_failure(is_digest_rebuild)
                raise
            self._manifest = bundle
            self._bundle_digest = bundle_digest
            self._context = context
            self._build_output = freeze_result.build_output
            self._job_shared_handles = freeze_result.job_shared_handles
            self._mirror_ledger(freeze_result.build_output, requested, ceiling)
            write_build_output(work_directory, self._build_output)
            self._world_handles = {}
            self._runtimes = {}
            self._conformance_checked = False
        else:
            # Same job identity, a later reconcile call — `instances`/`require_declared_user` may
            # legitimately differ (a sick-world recovery re-call), and so may `work_directory`/
            # `bundle_dir` (m7, p6-review-r1: the two used to silently diverge from whatever this
            # call actually passed, since only `port_plan`/`require_declared_user` were carried
            # forward here). The sealed baseline never re-runs regardless (§4 rule 1).
            # C1 §2 / C2 §1 rule 4 (b) freeze locus: carry the FIRST build's port plan FORWARD
            # UNCHANGED — reconcile no longer re-derives it from this call's `instances`.
            self._context = replace(
                self._context,
                port_plan=self._frozen_port_plan,
                require_declared_user=require_declared_user,
                work_directory=work_directory,
                bundle_dir=bundle_dir,
            )

        context = self._context
        build_output = self._build_output
        if context is None or build_output is None:
            # m6, p6-review-r1: both branches above set these unconditionally — a bare `assert`
            # here is stripped under `python -O`, which would turn a real "this is a bug in THIS
            # function" precondition into an opaque `AttributeError` a few lines down instead of
            # a typed failure.
            raise ProcessRuntimeError(
                "provision",
                _INTERNAL_INVARIANT_VIOLATED,
                "context/build_output unset after the first-call/reconcile branch",
            )

        # The latched ceiling is the running effective for this call. Stage-5 catches are ARMED
        # only on the first-build/digest-rebuild branch (C2 §5); reconcile failures re-raise to
        # WorldPool (rule 2R), so the gate/main-loop catches below are guarded by `armed`.
        armed = first_or_rebuild
        effective = self._effective_ceiling or 1

        # STAGE 4 — conformance gate + gate-branch stage-5 catch (C2 §5 rule 3).
        if effective > 1 and not self._conformance_checked:
            # World 0 failing on this branch is a terminal JOB FAILURE (C2 §5 rule 1, E=0
            # unrepresentable) — propagates uncaught.
            self._ensure_world(0)
            try:
                self._ensure_world(1)
            except (ProcessRuntimeError, OSError, shutil.Error) as exc:
                # Gate-branch catch: either RAISES terminal `port_not_consumable`, or records a
                # graceful `world_start_failed` / `conformance_gate_failed` degrade to 1.
                self._attribute_and_apply(exc, 1, from_ceiling=effective)
                self._teardown_world(1)
                effective = 1
                self._conformance_checked = True
            else:
                passed, reason = run_conformance_gate(
                    bundle,
                    context=context,
                    baseline=build_output,
                    job_shared_handles=self._job_shared_handles,
                    world_handles=self._world_handles,
                )
                for gate_world_index in (0, 1):
                    if (gate_rt := self._runtimes.get(gate_world_index)) is not None:
                        self._refresh_hook_auth_token(gate_rt)
                build_output.conformance = passed
                build_output.conformance_reason = reason
                self._conformance_checked = True
                if not passed:
                    self._append_degrade("conformance_gate_failed", effective, 1)
                    effective = 1
                else:
                    # Gate declared-port LISTENER check (C1 §4). A listener on a declared port
                    # means the worlds would collide, so the job continues on world 0 alone.
                    try:
                        self._check_no_declared_port_listener(bundle)
                    except ProcessRuntimeError as exc:
                        logger.warning("%s; continuing on one world", exc)
                        self._teardown_world(1)
                        self._append_degrade("world_start_failed", effective, 1)
                        effective = 1
        elif self._conformance_checked and build_output.conformance is False:
            # A degrade decided by an EARLIER call must keep holding on every later reconcile call
            # too — the latched ceiling already reflects it, but `conformance is False` predates
            # the ceiling latch for the genuine-gate path, so it is re-asserted here.
            effective = 1

        self._effective_ceiling = effective
        self._mirror_ledger(build_output, requested, effective)
        write_build_output(work_directory, build_output)

        # Reconcile down first — a prior call may have over-provisioned (the canary's own 2-world
        # pair, before a gate failure dropped `effective` to 1).
        for stale_index in [index for index in self._runtimes if index >= effective]:
            self._teardown_world(stale_index)
        # STAGE 5 — main-loop world builds. The catch is ARMED only on the first-build/digest-
        # rebuild branch, and only for world index ≥ 1 (world 0 failing = terminal job failure);
        # a reconcile failure re-raises to WorldPool (rule 2R).
        world_index = 0
        while world_index < effective:
            if armed and world_index >= 1:
                try:
                    self._ensure_world(world_index)
                except (ProcessRuntimeError, OSError, shutil.Error):
                    # Rule 2: continue on the contiguous 0..k−1 prefix — NO renumbering. Tear
                    # down whatever this world published, drop the ceiling to k, ledger
                    # `world_start_failed`, re-write build.json.
                    self._teardown_world(world_index)
                    self._append_degrade("world_start_failed", effective, world_index)
                    effective = world_index
                    self._effective_ceiling = effective
                    self._mirror_ledger(build_output, requested, effective)
                    write_build_output(work_directory, build_output)
                    break
            else:
                # World 0 (terminal on failure, rule 1) or a reconcile call (re-raise, rule 2R).
                self._ensure_world(world_index)
            world_index += 1
        # t3 / §4.1, p6-review-r1: "reconciles to exactly `instances` READY worlds" —
        # `_ensure_world` only ever leaves a (re)built world `PREPARING` (§3's transition table
        # promotes it later); promoted here via the same declared-readiness probe `healthy()`
        # uses, so `provision()` itself returns worlds already at their reachable terminal state
        # instead of leaving every caller to independently discover it must call `healthy()`
        # first. A world left `READY`/`UNHEALTHY` by an earlier call is never re-probed here
        # (mirrors `healthy()`'s own F6 "never promote except from PREPARING" rule).
        for world_index in range(effective):
            runtime = self._runtimes[world_index]
            if runtime.state is RuntimeState.PREPARING:
                _refresh_hook_auth_token(runtime.metadata)
                # N2, p6-review-r2 (BLOCKER): polls (`_poll_runtime_health`), never samples once —
                # nothing waits for the DAG's terminal process (`spawn_world` only waits on
                # `depends_on` edges), so a single-shot probe here marked a bundle whose readiness-
                # bearing process is terminal `UNHEALTHY` on every provision, regardless of how
                # quickly it actually came up.
                healthy_now = _poll_runtime_health(
                    self._manifest,
                    runtime,
                    prober=context.prober,
                    control_handle=self._control_handle_for(world_index),
                    handles=self._world_handles.get(world_index),
                )
                runtime.state = (
                    RuntimeState.READY if healthy_now else RuntimeState.UNHEALTHY
                )

        for world_index in range(effective):
            runtime = self._runtimes[world_index]
            if runtime.state is RuntimeState.READY:
                self._ensure_provider_target(world_index, runtime)

        return [self._runtimes[index] for index in range(effective)]

    def _control_handle_for(self, world_index: int) -> Any:
        if self._manifest is None or self._manifest.runtime.control_service is None:
            return None
        handles = self._world_handles.get(world_index)
        if not handles:
            return None
        spawned = handles.get(self._manifest.runtime.control_service)
        if spawned is None:
            return None
        return spawned.handle if isinstance(spawned, SpawnedWorldProcess) else spawned

    def _provider_spec(self) -> ProviderLifecycleSpec | None:
        if self._manifest is None:
            return None
        raw = self._manifest.metadata.get("provider_lifecycle")
        if not isinstance(raw, dict):
            return None
        try:
            return ProviderLifecycleSpec.model_validate(raw)
        except ValueError as exc:
            raise ProcessRuntimeError(
                "provider_lifecycle",
                "build_failed",
                f"provider lifecycle metadata is invalid: {exc}",
                domain=FailureDomain.ENVIRONMENT,
            ) from exc

    def _provider_import_spec(self) -> ProviderImportSpec | None:
        if self._manifest is None:
            return None
        raw = self._manifest.metadata.get("provider_import")
        if not isinstance(raw, dict):
            return None
        try:
            return ProviderImportSpec.model_validate(raw)
        except ValueError as exc:
            raise ProcessRuntimeError(
                "provider_import",
                "build_failed",
                f"provider import metadata is invalid: {exc}",
                domain=FailureDomain.ENVIRONMENT,
            ) from exc

    def _public_url_ttl_seconds(self) -> int:
        """The lifetime to ask for a provider's tool and webhook URL: the rest of the attempt.

        A clone keeps the URL it was made with for the whole run, so a URL that ends before
        the attempt does cuts off the clone's tool calls and webhooks mid-run. Never less than
        the default, and at most a day.
        """
        if self._provider_expires_at is None:
            return _PUBLIC_URL_DEFAULT_TTL_SECONDS
        remaining = math.ceil(self._provider_expires_at.timestamp() - time.time())
        return max(
            _PUBLIC_URL_DEFAULT_TTL_SECONDS,
            min(remaining, _PUBLIC_URL_MAX_TTL_SECONDS),
        )

    def _lifecycle_environment(
        self,
        world_index: int,
        required_secrets: Iterable[str],
        process: SourceProcess | None,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Return ``(required_secret_values, policy_env)`` for a provider lifecycle command."""
        if self._context is None or self._context.policy_endpoint is None:
            return (
                {name: self._secret_values.get(name, "") for name in required_secrets},
                {},
            )
        policy_env = _policy_environment(
            self._context,
            world_index,
            required_secrets,
            process=process,
        )
        secret_values = {
            name: (
                policy_env.get(name, "")
                if is_known_model_env_var(name)
                else self._secret_values.get(name, "")
            )
            for name in required_secrets
        }
        return secret_values, policy_env

    def _lifecycle_target_secret_values(
        self,
        raw_secret_values: Mapping[str, str],
        required_secrets: Iterable[str],
    ) -> dict[str, str]:
        """Exclude harness-only secrets while preserving keys for missing-secret checks."""
        return {
            name: (
                raw_secret_values.get(name, "")
                if (
                    self._secret_purposes.get(name) == SecretPurpose.TARGET_PROVIDER.value
                    or (
                        self._context is not None
                        and self._context.policy_endpoint is not None
                        and is_known_model_env_var(name)
                    )
                )
                else ""
            )
            for name in required_secrets
        }

    def _ensure_provider_target(
        self, world_index: int, runtime: EnvironmentRuntime
    ) -> None:
        if not self._provider_targets:
            return
        spec = self._provider_spec()
        import_spec = self._provider_import_spec()
        if spec is None and import_spec is None:
            return
        if world_index in self._provider_receipts:
            # A rebuilt world gets fresh metadata but keeps its clone, which still
            # sends the secret it was created with: both are read back from the
            # stored receipt, so the world never falls back to the source agent.
            self._publish_provider_target(world_index, runtime)
            return
        if self._context is None or self._manifest is None:
            raise ProcessRuntimeError(
                "provider_lifecycle",
                _INTERNAL_INVARIANT_VIOLATED,
                "provider lifecycle ran before process runtime context existed",
            )
        if import_spec is not None:
            self._ensure_imported_provider_target(world_index, runtime, import_spec)
            return
        assert spec is not None  # narrowed by the early return above
        endpoint = runtime.endpoints.get(spec.public_capability)
        if endpoint is None or endpoint.protocol != CapabilityProtocol.HTTP.value:
            raise ProcessRuntimeError(
                "provider_lifecycle",
                "build_failed",
                f"public capability {spec.public_capability!r} must resolve to HTTP",
                domain=FailureDomain.ENVIRONMENT,
            )
        port = urlsplit(endpoint.address).port
        if not port or self._public_url_resolver is None:
            raise ProcessRuntimeError(
                "provider_lifecycle",
                "spawn_failed",
                "a hosted public URL resolver is required for provider webhooks and tools",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        public_base_url = self._public_url_resolver(
            port, self._public_url_ttl_seconds()
        ).rstrip("/")
        process_name = spec.process or self._manifest.runtime.control_service
        process = next(
            (entry for entry in self._manifest.processes if entry.name == process_name),
            None,
        )
        if not isinstance(process, SourceProcess):
            raise ProcessRuntimeError(
                "provider_lifecycle",
                "build_failed",
                f"provider lifecycle process {process_name!r} is not a source process",
                domain=FailureDomain.ENVIRONMENT,
            )
        lifecycle_directory = (
            self._context.work_directory / "provider" / f"w{world_index}"
        )
        lifecycle_directory.mkdir(parents=True, exist_ok=True)
        context = ProviderContext(
            attempt_id=self._provider_attempt_id or self._context.job_id,
            world_id=str(world_index),
            provider=spec.type,
            public_base_url=public_base_url,
            event_url=public_base_url + spec.event_path,
            tool_base_url=public_base_url + spec.tool_path,
            provider_resource_prefix=f"alk-{self._context.job_id[:12]}-w{world_index}",
            idempotency_key=f"{self._context.job_id}:{self._bundle_digest}:w{world_index}",
            expires_at=self._provider_expires_at
            or datetime.fromtimestamp(time.time() + 7200, tz=timezone.utc),
        )
        context_path = lifecycle_directory / "context.json"
        raw_secret_values, policy_env = self._lifecycle_environment(
            world_index, spec.required_secrets, process
        )
        # P0-2: provider_lifecycle commands run customer bundle code and must NEVER receive
        # harness-only secrets (browser_provider, target_site_login, simulator_provider, etc.).
        secret_values = self._lifecycle_target_secret_values(
            raw_secret_values, spec.required_secrets
        )
        try:
            # Inside the try: the lifecycle user owns its folder and what it holds from the
            # first provision on, and an entry it swapped for a link or a folder is the
            # environment's failure.
            with user_files.open_log(context_path) as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(context.model_dump_json(indent=2).encode("utf-8"))
            invocation = build_lifecycle_invocation(
                command=spec.provision,
                # Lifecycle code and its per-process dependency installation live in the
                # immutable build tree. The world scratch directory contains only writable
                # runtime state, so using it as cwd makes a repository command such as
                # `python provider_target.py` fail before it can contact the provider.
                source_directory=build_tree_dir(
                    self._context.work_directory, process_name
                ),
                lifecycle_directory=lifecycle_directory,
                context_path=context_path,
                context=context,
                required_secret_values=secret_values,
                output_relative_path=spec.output,
                extra_environment=policy_env or None,
            )
            uid, gid = self._lifecycle_user(process, lifecycle_directory)
            provision_log_path = lifecycle_directory / "provision.log"
            returncode = run_lifecycle_invocation(
                invocation,
                log_path=provision_log_path,
                run=self._sync_run,
                user=uid,
                group=gid,
            )
            if returncode != 0:
                diagnostic = ""
                try:
                    diagnostic = user_files.read_text(provision_log_path)[
                        -4000:
                    ].strip()
                except OSError:
                    pass
                raise ProviderLifecycleError(
                    f"provider_provision_failed: command exited {returncode}"
                    + (f"; provider output: {diagnostic}" if diagnostic else "")
                )
            receipt = validate_provision_receipt(
                invocation.output_path,
                context=context,
                secret_values=secret_values,
                beneath=lifecycle_directory,
            )
        except (ProviderLifecycleError, OSError) as exc:
            raise ProcessRuntimeError(
                "provider_lifecycle",
                "spawn_failed",
                str(exc),
                process=process_name,
                domain=FailureDomain.ENVIRONMENT,
            ) from exc
        self._provider_receipts[world_index] = receipt
        self._provider_contexts[world_index] = context
        self._publish_provider_target(world_index, runtime)

    def _ensure_imported_provider_target(
        self,
        world_index: int,
        runtime: EnvironmentRuntime,
        spec: ProviderImportSpec,
    ) -> None:
        """Clone an existing provider target only after its isolated backend is ready."""
        assert self._context is not None
        endpoint = runtime.endpoints.get(spec.public_capability)
        if endpoint is None or endpoint.protocol != CapabilityProtocol.HTTP.value:
            raise ProcessRuntimeError(
                "provider_import",
                "build_failed",
                f"public capability {spec.public_capability!r} must resolve to HTTP",
                domain=FailureDomain.ENVIRONMENT,
            )
        port = urlsplit(endpoint.address).port
        if not port or self._public_url_resolver is None:
            raise ProcessRuntimeError(
                "provider_import",
                "spawn_failed",
                "a hosted public URL resolver is required for imported provider tools",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        public_base_url = self._public_url_resolver(
            port, self._public_url_ttl_seconds()
        ).rstrip("/")
        tool_secret = request_binding.new_secret() if spec.request_binding else None
        context = ProviderContext(
            attempt_id=self._provider_attempt_id or self._context.job_id,
            world_id=str(world_index),
            provider=spec.type,
            public_base_url=public_base_url,
            event_url=public_base_url + spec.event_path,
            tool_base_url=public_base_url + spec.tool_path,
            provider_resource_prefix=f"alk-{self._context.job_id[:12]}-w{world_index}",
            idempotency_key=f"{self._context.job_id}:{self._bundle_digest}:w{world_index}",
            expires_at=self._provider_expires_at
            or datetime.fromtimestamp(time.time() + 7200, tz=timezone.utc),
            tool_secret=tool_secret,
        )
        secret_name = "VAPI_API_KEY" if spec.type.value == "vapi" else "RETELL_API_KEY"
        try:
            receipt = clone_provider_target(
                spec,
                context=context,
                api_key=self._secret_values.get(secret_name, ""),
            )
        except ProviderImportError as exc:
            raise ProcessRuntimeError(
                "provider_import",
                "spawn_failed",
                str(exc),
                domain=FailureDomain.ENVIRONMENT,
            ) from exc
        # Stored the moment the clone exists, before anything calls it, with the
        # agent it was copied from: a rebuild reads the clone back from here, and
        # cleanup never deletes that source agent.
        metadata = {**receipt.metadata, "source_target_id": spec.source_target_id}
        receipt = receipt.model_copy(update={"metadata": metadata})
        self._provider_receipts[world_index] = receipt
        self._provider_contexts[world_index] = context
        self._publish_provider_target(world_index, runtime)

    def _publish_provider_target(
        self, world_index: int, runtime: EnvironmentRuntime
    ) -> None:
        """Put the world's recorded provider target on its runtime metadata.

        Read from the stored receipt, never from the job's config: a world rebuilt
        mid-run starts with fresh metadata, and must keep calling the clone made for
        it rather than the source agent that clone was copied from.
        """
        receipt = self._provider_receipts.get(world_index)
        context = self._provider_contexts.get(world_index)
        import_spec = self._provider_import_spec()
        source_id = import_spec.source_target_id if import_spec is not None else None
        target_id = receipt.target.id.strip() if receipt is not None else ""
        if receipt is None or context is None or not target_id:
            raise ProcessRuntimeError(
                "provider_import" if import_spec is not None else "provider_lifecycle",
                "spawn_failed",
                f"provider_clone_unavailable: world {world_index} has no recorded "
                "provider target",
                domain=FailureDomain.ENVIRONMENT,
            )
        if source_id is not None and target_id == source_id:
            raise ProcessRuntimeError(
                "provider_import",
                "spawn_failed",
                f"provider_clone_unavailable: world {world_index} recorded the "
                "source agent as its clone",
                domain=FailureDomain.ENVIRONMENT,
            )
        runtime.metadata["provider_target_id"] = target_id
        runtime.metadata["provider_target_kind"] = receipt.target.kind
        if source_id is not None:
            runtime.metadata["provider_import_source_target_id"] = source_id
        if context.tool_secret:
            key = request_binding.SECRET_METADATA_KEY
            runtime.metadata[key] = context.tool_secret

    def _lifecycle_user(
        self, process: SourceProcess, lifecycle_directory: Path
    ) -> tuple[int | None, int | None]:
        """A lifecycle command is the repository's code: it runs as the process's declared user,
        as its build and its run do. It writes its receipt into ``lifecycle_directory``, so that
        user owns the directory and everything in it, at any depth: an output may sit under
        nested folders the harness made with its own private umask."""
        assert self._context is not None
        resolved = _resolve_process_user(
            process.user,
            resolver=self._context.user_resolver,
            require=self._context.require_declared_user,
            process_name=process.name,
            stage="provider_lifecycle",
            domain=FailureDomain.ENVIRONMENT,
        )
        if resolved is None:
            return None, None
        user_files.own_tree(
            lifecycle_directory,
            uid=resolved.pw_uid,
            gid=resolved.pw_gid,
            chown=self._context.chown,
        )
        return resolved.pw_uid, resolved.pw_gid

    def _destroy_provider_target(
        self, world_index: int, *, deadline: float | None = None
    ) -> None:
        """Delete one world's provider target.

        What an imported clone's cleanup left is kept in `_provider_cleanup_pending`, for the
        next pass to delete. A repository lifecycle target its destroy command did not delete
        is kept in `_provider_lifecycle_left`, for the next pass to name. One whose destroy
        command ``deadline`` kept from starting is named there too, and stays recorded as the
        world's for the next pass to destroy (a stopped run's close(), say); a bundle-digest
        rebuild drops that record and the folder its destroy reads, so then it is only named.
        """
        if deadline is None:
            deadline = time.monotonic() + _PROVIDER_CLEANUP_PASS_SECONDS
        # Read before the receipt is taken, so a spec that cannot be read leaves it recorded.
        spec = self._provider_spec()
        import_spec = self._provider_import_spec()
        receipt = self._provider_receipts.pop(world_index, None)
        context = self._provider_contexts.pop(world_index, None)
        if receipt is None or context is None or self._context is None:
            if spec is not None or import_spec is not None:
                logger.warning(
                    "provider cleanup skipped for world %s: no recorded clone",
                    world_index,
                )
            return
        if import_spec is not None:
            clones = _recorded_clones(receipt, context, import_spec)
            if clones is None:
                logger.warning(
                    "provider cleanup skipped for world %s: the receipt records no "
                    "clone made by this run",
                    world_index,
                )
                return
            try:
                destroy_imported_target(
                    import_spec,
                    receipt=clones,
                    api_key=self._secret_values.get(
                        _provider_api_key_name(import_spec), ""
                    ),
                    deadline=deadline,
                )
            except ProviderCleanupIncomplete as exc:
                self._keep_for_cleanup(world_index, import_spec, clones, exc.remaining)
                logger.error(
                    "provider import cleanup failed for world %s: %s", world_index, exc
                )
            except Exception as exc:  # noqa: BLE001 - the clone ids must outlive any failure
                # Not known to be deleted: the whole narrowed receipt is tried again.
                self._provider_cleanup_pending.append(
                    (world_index, import_spec, clones)
                )
                logger.error(
                    "provider import cleanup failed for world %s: %s: %s",
                    world_index,
                    type(exc).__name__,
                    exc,
                )
            return
        if spec is None:
            return
        target = f"w{world_index} {receipt.target.kind} {receipt.target.id}"
        # An earlier pass may have named it: below it is either deleted or named again, once.
        self._provider_lifecycle_left = [
            entry for entry in self._provider_lifecycle_left if entry != target
        ]
        if time.monotonic() >= deadline:
            # The destroy command runs to its own timeout from alk.yaml, which the pass deadline
            # cannot cut short once it has started: past the deadline it is not started. The
            # target stays recorded as the world's, for the next pass to destroy.
            self._provider_receipts[world_index] = receipt
            self._provider_contexts[world_index] = context
            self._provider_lifecycle_left.append(target)
            logger.warning(
                "provider cleanup for world %s left for the next pass: the cleanup pass "
                "deadline has passed",
                world_index,
            )
            return
        deleted = False
        try:
            # Inside the try: teardown goes on to stop the world's processes whatever the
            # lifecycle user left in its folder.
            process_name = spec.process or self._manifest.runtime.control_service
            lifecycle_directory = (
                self._context.work_directory / "provider" / f"w{world_index}"
            )
            process = next(
                entry
                for entry in self._manifest.processes
                if entry.name == process_name
            )
            secret_values, policy_env = self._lifecycle_environment(
                world_index,
                spec.required_secrets,
                process if isinstance(process, SourceProcess) else None,
            )
            invocation = build_lifecycle_invocation(
                command=spec.destroy,
                source_directory=build_tree_dir(
                    self._context.work_directory, process_name
                ),
                lifecycle_directory=lifecycle_directory,
                context_path=lifecycle_directory / "context.json",
                context=context,
                required_secret_values=self._lifecycle_target_secret_values(
                    secret_values, spec.required_secrets
                ),
                output_relative_path=spec.output,
                receipt_path=lifecycle_directory / spec.output,
                extra_environment=policy_env or None,
            )
            uid, gid = self._lifecycle_user(process, lifecycle_directory)
            returncode = run_lifecycle_invocation(
                invocation,
                log_path=lifecycle_directory / "destroy.log",
                run=self._sync_run,
                user=uid,
                group=gid,
            )
            if returncode != 0:
                logger.error(
                    "provider cleanup failed for world %s: exit %s",
                    world_index,
                    returncode,
                )
            else:
                deleted = True
        except (ProviderLifecycleError, OSError) as exc:
            # OSError: what the lifecycle user left where the harness writes its log or hands
            # the folder over (a folder named destroy.log, say).
            logger.error("provider cleanup failed for world %s: %s", world_index, exc)
        finally:
            if not deleted:
                # Also when an error goes on past here: a world rebuilt mid-run drops its
                # receipt now, and only this list still names the target.
                self._provider_lifecycle_left.append(target)

    def _keep_for_cleanup(
        self,
        world_index: int,
        import_spec: ProviderImportSpec,
        clones: ProviderProvisionReceipt,
        remaining: list[ProviderResource],
    ) -> None:
        """Keep what a cleanup left behind, for the next pass to try again.

        Only resources of ``clones``, the receipt already narrowed to this run's clones,
        are kept, never the source agent, whatever the error names.
        """
        left = {resource.id for resource in remaining}
        kept = [resource for resource in clones.resources if resource.id in left]
        if kept:
            self._provider_cleanup_pending.append(
                (
                    world_index,
                    import_spec,
                    clones.model_copy(update={"resources": kept}),
                )
            )

    def _retry_provider_cleanup(
        self,
        pending: list[tuple[int, ProviderImportSpec, ProviderProvisionReceipt]],
        *,
        deadline: float,
    ) -> None:
        """Try once more what earlier passes left, each with the spec that made it.

        Consumes ``pending`` as it goes, so whatever an error stops it short of is still in
        it. Each resource is tried once: an earlier pass already waited out its retries.
        """
        while pending:
            world_index, import_spec, receipt = pending.pop(0)
            try:
                destroy_imported_target(
                    import_spec,
                    receipt=receipt,
                    api_key=self._secret_values.get(
                        _provider_api_key_name(import_spec), ""
                    ),
                    deadline=deadline,
                    retry=False,
                )
            except ProviderCleanupIncomplete as exc:
                self._keep_for_cleanup(world_index, import_spec, receipt, exc.remaining)
                logger.error(
                    "provider import cleanup failed again for world %s: %s",
                    world_index,
                    exc,
                )
            except Exception as exc:  # noqa: BLE001 - the clone ids must outlive any failure
                self._provider_cleanup_pending.append(
                    (world_index, import_spec, receipt)
                )
                logger.error(
                    "provider import cleanup failed again for world %s: %s: %s",
                    world_index,
                    type(exc).__name__,
                    exc,
                )

    def _destroy_provider_targets_sync(self) -> list[str]:
        """Delete every world's provider target, then try again what an earlier pass left,
        sending no delete and starting no repository lifecycle destroy command past
        `_PROVIDER_CLEANUP_PASS_SECONDS` from the start, nor a retry past
        `_PROVIDER_CLEANUP_RETRY_SECONDS` from when the retries start.

        Returns the provider resources still not deleted, as ``w<world> <kind> <id>``,
        repository lifecycle targets an earlier pass or a world rebuild left included.
        """
        deadline = time.monotonic() + _PROVIDER_CLEANUP_PASS_SECONDS
        earlier, self._provider_cleanup_pending = self._provider_cleanup_pending, []
        left: list[str] = []
        try:
            for world_index in list(self._provider_receipts):
                recorded = self._provider_receipts.get(world_index)
                try:
                    self._destroy_provider_target(world_index, deadline=deadline)
                except Exception as exc:  # noqa: BLE001 - one world never stops the others
                    logger.error(
                        "provider cleanup failed for world %s: %s: %s",
                        world_index,
                        type(exc).__name__,
                        exc,
                    )
                    if recorded is not None:
                        left.append(
                            f"w{world_index} {recorded.target.kind} {recorded.target.id}"
                        )
            self._retry_provider_cleanup(
                earlier,
                deadline=min(
                    deadline, time.monotonic() + _PROVIDER_CLEANUP_RETRY_SECONDS
                ),
            )
        finally:
            # Whatever an error stopped the retry short of is still owed a delete.
            self._provider_cleanup_pending.extend(earlier)
        # Once each: a lifecycle target whose destroy raised is in `left` and in the list too.
        return list(
            dict.fromkeys(
                [
                    *left,
                    *self._provider_lifecycle_left,
                    *(
                        f"w{world_index} {resource.kind} {resource.id}"
                        for world_index, _spec, receipt in self._provider_cleanup_pending
                        for resource in receipt.resources
                    ),
                ]
            )
        )

    async def destroy_provider_targets(self) -> list[str]:
        """Delete the provider targets made for this attempt's worlds now, ahead of `close()`.

        A stopped run's sandbox can be deleted as soon as its terminal event arrives, so the
        hosted entrypoint calls this before it sends a canceled terminal. `close()` does the
        same again for whatever is still recorded. Returns what could not be deleted.
        """
        import asyncio

        return await asyncio.to_thread(self._destroy_provider_targets_sync)

    def _ensure_world(self, world_index: int) -> None:
        """§4 rule 1: "completes or replaces partial/unhealthy worlds and never duplicates." A
        world already `ready`/`preparing` is left alone (never duplicated); anything else (absent,
        `unhealthy`, `stopped`) is (re)built from the sealed baseline via `_clone_or_reset_world`
        — the same primitive `reset_world` uses, so a sick-world replace and a first-time clone are
        one code path, not two.
        """
        if (
            self._manifest is None
            or self._context is None
            or self._build_output is None
        ):
            # m6, p6-review-r1: real precondition (only ever called from within `_provision_sync`,
            # after all three are set) — typed, not a bare `assert` an `-O` run would strip.
            raise ProcessRuntimeError(
                "provision",
                _INTERNAL_INVARIANT_VIOLATED,
                "_ensure_world called before manifest/context/build_output were established",
            )
        existing = self._runtimes.get(world_index)
        if existing is not None and existing.state in (
            RuntimeState.READY,
            RuntimeState.PREPARING,
        ):
            return

        # N11, p6-review-r2. `current_world_index`: Q7, p6-review-r3 — a respawn reseals every
        # tracked world's database, so every world OTHER than this one must be demoted for the
        # scheduler to notice and repair it.
        self._ensure_job_shared_handles_alive(current_world_index=world_index)
        if existing is not None:
            self._context.local_auth_values.pop(world_index, None)
        try:
            result = _clone_or_reset_world(
                self._manifest,
                world_index,
                context=self._context,
                baseline=self._build_output,
                job_shared_handles=self._job_shared_handles,
                existing_handles=self._world_handles.get(world_index, {}),
            )
        except (OSError, shutil.Error) as exc:
            # A raw filesystem fault this deep in `_clone_or_reset_world` (mkdir/chown/chmod for a
            # (re)spawned process) does not by itself say which process's kind failed — `domain`
            # is left unset so the §4 seam's fallback map applies (SECTION_2F_DOMAIN), since every
            # raise site that DOES know its process kind already carries its own domain directly.
            partial = getattr(exc, "partial_handles", None)
            if partial is not None:
                self._world_handles[world_index] = (
                    partial  # never orphan a live engine.
                )
            raise ProcessRuntimeError("spawn", "spawn_failed", str(exc)) from exc
        except BaseException as exc:
            # A raise partway through `_clone_or_reset_world`/`spawn_
            # world` used to drop every ALREADY-(re)sealed/spawned handle of THIS world on the
            # floor — nothing held it, so `close()`'s own `rmtree` of this world's data directory
            # next ran against a still-live server. `exc.partial_handles` (set by `freeze_
            # baseline`/`_clone_or_reset_world`/`spawn_world`'s own try/finally) is whatever this
            # (re)build managed before failing; published here so the next reconcile/close can
            # terminate it instead.
            partial = getattr(exc, "partial_handles", None)
            if partial is not None:
                self._world_handles[world_index] = partial
            raise

        self._world_handles[world_index] = result.handles
        # N1, p6-review-r2 (BLOCKER): MUTATES the existing `EnvironmentRuntime` in place rather
        # than constructing a replacement — v1.12 §4.5b's live-object model ("providers hand out
        # live `EnvironmentRuntime` objects") reads as ONE object per world for the provider's
        # whole life. Minting a new object every rebuild meant `reset()`'s own state write (m5)
        # landed on an object no caller who captured an EARLIER reference would ever see again.
        # Static control metadata exposes manifest-declared paths while dispatch metadata reads
        # the effective values from the launched process.  Keep both; effective runtime values
        # win when a declaration was rendered or overridden during provisioning.
        metadata = {
            **self._control_metadata(world_index),
            **_dispatch_metadata(result.handles),
            **browser_metadata(self._context, world_index),
        }
        if existing is not None:
            existing.runtime_id = new_runtime_id(self._bundle_digest, world_index)
            existing.endpoints = result.endpoints
            existing.state = RuntimeState.PREPARING
            existing.metadata = metadata
            self._runtimes[world_index] = existing
        else:
            self._runtimes[world_index] = EnvironmentRuntime(
                runtime_id=new_runtime_id(self._bundle_digest, world_index),
                world_index=world_index,
                bundle_digest=self._bundle_digest,
                state=RuntimeState.PREPARING,
                endpoints=result.endpoints,
                metadata=metadata,
            )

        self._runtimes[world_index]._local_auth_values = dict(
            self._context.local_auth_values.get(world_index, {})
        )
        self._runtimes[world_index]._egress_proxy = self._context.egress_proxies.get(
            world_index
        )
        self._runtimes[world_index]._site_key = self._context.site_keys.get(world_index)
        self._runtimes[world_index]._agent_log_path = self._agent_log_path_for(
            world_index, result.handles
        )

    def _agent_log_path_for(
        self,
        world_index: int,
        handles: Mapping[str, SpawnedWorldProcess],
    ) -> Path | None:
        """Path to this world's target agent process log, or None when no single agent handle is known."""
        target: SpawnedWorldProcess | None = None
        dispatch_name = _dispatch_metadata(handles).get("livekit_agent_name")
        if isinstance(dispatch_name, str) and dispatch_name:
            matched = [
                handle
                for handle in handles.values()
                if (handle.dispatch_agent_name or "").strip() == dispatch_name
            ]
            if len(matched) == 1:
                target = matched[0]
        if (
            target is None
            and self._manifest is not None
            and self._manifest.runtime.control_service is not None
        ):
            target = handles.get(self._manifest.runtime.control_service)
        if target is None or target.world_index is None:
            return None
        raw_log_path = getattr(target.handle, "log_path", None)
        if isinstance(raw_log_path, Path):
            return raw_log_path
        if isinstance(raw_log_path, str) and raw_log_path.strip():
            return Path(raw_log_path)
        if self._context is not None:
            return (
                world_scratch_dir(
                    self._context.work_directory,
                    world_index,
                    target.process_name,
                )
                / "process.log"
            )
        return None

    def _control_metadata(self, world_index: int) -> dict[str, Any]:
        """Per-world facts the CallRunner needs, surfaced on `EnvironmentRuntime.metadata`:
        `livekit_agent_name` (the agent's LiveKit dispatch name) and `tool_trace_path` (where the
        agent writes its function-call trace). Both are rendered from the control service's declared
        environment (`LIVEKIT_AGENT_NAME` / `HARNESS_TOOL_TRACE`); a bundle that does not set them
        simply omits the key, and the CallRunner then fails typed-and-loud rather than guessing."""
        workspace_roots = {}
        for item in self._manifest.processes:
            if isinstance(item, SourceProcess):
                for name, relative in item.workspaces.items():
                    workspace_roots[name] = str(
                        world_scratch_dir(
                            self._context.work_directory, world_index, item.name
                        )
                        / "runtime"
                        / relative
                    )
        metadata: dict[str, Any] = (
            {"workspace_roots": workspace_roots} if workspace_roots else {}
        )
        for env_key, meta_key, file_name in _BENCHMARK_POINTER_FILES:
            proxy_proc = next(
                (
                    one
                    for one in self._manifest.processes
                    if env_key in (getattr(one, "environment", None) or {})
                ),
                None,
            )
            if proxy_proc is not None:
                # Always publish the fixed pre-created scratch file rather than trusting the
                # manifest env string, so a crafted bundle cannot steer harness writes elsewhere.
                metadata[meta_key] = str(
                    world_scratch_dir(
                        self._context.work_directory, world_index, proxy_proc.name
                    )
                    / file_name
                )
        control = self._manifest.runtime.control_service
        if control is None:
            return metadata
        process = next((p for p in self._manifest.processes if p.name == control), None)
        env = dict(getattr(process, "environment", {}) or {})
        world_dir = world_scratch_dir(
            self._context.work_directory, world_index, control
        )

        def _fill(value: str, directory: Path = world_dir) -> str:
            return (
                value.replace(
                    "{{JOB_ID}}", self._context.dispatch_id or self._context.job_id
                )
                .replace("{{WORLD_INDEX}}", str(world_index))
                .replace("{{WORLD_DIR}}", str(directory))
            )

        agent_name = env.get("LIVEKIT_AGENT_NAME")
        if not agent_name:
            # A freshly authored bundle may not render LIVEKIT_AGENT_NAME onto the control
            # process when the agent reads its own default via
            # os.environ.get("LIVEKIT_AGENT_NAME", "<default>"). Recover that source default so a
            # fresh bundle carries the dispatch identity like a cached one and the CallRunner can
            # dispatch instead of failing voice_dispatch_identity_unavailable.
            agent_name = _agent_name_source_default(Path("/work/source"))
        if agent_name:
            metadata["livekit_agent_name"] = _fill(agent_name)
        if env.get("ALK_TOOL_SPANS_JOIN"):
            # The build switched this agent's spans on with a rule for how the reader joins them.
            metadata["tool_spans_join"] = env["ALK_TOOL_SPANS_JOIN"]
        if env.get("ALK_WORLD_DOOR_ROUTE"):
            # Under route mode the runner sends no turn until the door's mark is written.
            metadata["world_door_route"] = env["ALK_WORLD_DOOR_ROUTE"]
            if env.get("ALK_WORLD_DOOR_MARK"):
                metadata["world_door_mark"] = _fill(env["ALK_WORLD_DOOR_MARK"])
        trace = env.get("HARNESS_TOOL_TRACE")
        if trace:
            metadata["tool_trace_path"] = _fill(trace)
        else:
            # An older bundle traces the calls in its tools service, not its control service: read them there.
            tracer = next(
                (
                    one
                    for one in self._manifest.processes
                    if (getattr(one, "environment", None) or {}).get(
                        "HARNESS_TOOL_TRACE"
                    )
                ),
                None,
            )
            if tracer is not None:
                metadata["tool_trace_path"] = _fill(
                    tracer.environment["HARNESS_TOOL_TRACE"],
                    world_scratch_dir(
                        self._context.work_directory, world_index, tracer.name
                    ),
                )
        _refresh_hook_auth_token(metadata)
        return metadata

    def _refresh_hook_auth_token(self, target: EnvironmentRuntime) -> None:
        _refresh_hook_auth_token(target.metadata)

    def _drop_world_shared_databases(self, world_index: int) -> None:
        """m4, p6-review-r1: reconciling W down (e.g. after a conformance-gate degrade from 3 to
        1) used to leave `w1`/`w2` behind forever on a job-shared `template_database` engine —
        nothing ever DROPs a world's logical DB on teardown, only on REUSE (`_seal_world_store`'s
        own `IF EXISTS`). A space leak, not a correctness one; best-effort (logged, not raised) so
        a teardown-time drop failure never blocks the reconcile it is cleaning up after.
        """
        if self._manifest is None or self._context is None:
            return
        store_by_process = _store_by_process_name(self._manifest)
        for process in self._manifest.processes:
            if (
                not isinstance(process, ManagedProcess)
                or process.engine is not ManagedEngine.POSTGRES
            ):
                continue
            store = store_by_process.get(process.name)
            if (
                store is None
                or store.baseline.strategy is not BaselineStrategy.TEMPLATE_DATABASE
            ):
                continue
            if process.name not in self._job_shared_handles:
                continue
            credentials = self._context.credentials.get(process.name)
            if credentials is None:
                continue
            port = self._context.port_plan.port_for(process.name, world_index)
            world_db = f"w{world_index}"
            try:
                # N16, p6-review-r2 (MINOR): mirrors `_reset_template_database`'s own sibling
                # call — a lingering backend on `world_db` (e.g. a scenario connection that never
                # closed) otherwise blocks this DROP exactly the way it would block a reuse-time
                # one, silently re-opening the space leak m4 closed.
                _call_sql(
                    self._context.sql_runner,
                    stage="teardown",
                    process_name=process.name,
                    host="localhost",
                    port=port,
                    user=credentials.username,
                    password=credentials.password,
                    dbname="postgres",
                    statement=(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        f"WHERE datname = '{world_db}' AND pid <> pg_backend_pid()"
                    ),
                )
                _call_sql(
                    self._context.sql_runner,
                    stage="teardown",
                    process_name=process.name,
                    host="localhost",
                    port=port,
                    user=credentials.username,
                    password=credentials.password,
                    dbname="postgres",
                    statement=f'DROP DATABASE IF EXISTS "{world_db}"',
                )
            except ProcessRuntimeError as exc:
                logger.warning(
                    "teardown: failed to drop %s on %s: %s", world_db, process.name, exc
                )

    def _retain_process_log(self, path: Path) -> None:
        from .process_diagnostics import (
            filter_harness_diagnostic_redactions,
            retain_process_log,
        )

        work = self._diagnostic_work_directory
        if work is None or self._diagnostic_logs_retained >= 512:
            return
        secrets = (
            filter_harness_diagnostic_redactions(
                self._secret_values, purposes=self._secret_purposes
            )
            if self._secrets_loaded
            else None
        )
        if secrets is not None:
            secrets.update(self._diagnostic_engine_secrets)
        if self._context and self._context.local_auth_redactions:
            secrets = {**(secrets or {}), **self._context.local_auth_redactions}
        try:
            retain_process_log(
                path,
                work=work,
                destination=self._generic_artifact_root or work / "diagnostics",
                secrets=secrets,
            )
            self._diagnostic_logs_retained += 1
        except (OSError, ValueError, RecursionError):
            logger.warning("process diagnostic retention failed; continuing teardown")

    def _retain_directory_logs(self, directory: Path) -> None:
        if directory.is_symlink():
            return
        pattern = "*/*/process.log" if directory.name == "worlds" else "*/process.log"
        try:
            for index, path in enumerate(directory.glob(pattern)):
                if index >= 512:
                    break
                self._retain_process_log(path)
        except OSError:
            logger.warning("process diagnostic enumeration failed; continuing teardown")

    def _teardown_world(self, world_index: int) -> None:
        # What it does not delete is kept for the next cleanup pass to retry or name.
        self._destroy_provider_target(world_index)
        if self._context is not None:
            close_browsers(self._context, world_index)
            self._context.site_keys.pop(world_index, None)
        handles = self._world_handles.pop(world_index, {})
        # N12, p6-review-r2 (MINOR): reversed — `handles`' insertion order is `spawn_world`'s own
        # `_topological_order` (dependencies first), so terminating it forward sends SIGTERM to a
        # per-world engine while its own dependents (`tools-api`/`agent`) may still hold open
        # connections, guaranteeing the full escalation wait every time. A dict's insertion order
        # is preserved, so `reversed()` here IS reverse-topological order, no recomputation needed.
        for name, handle in reversed(list(handles.items())):
            if name not in self._job_shared_handles:
                prefer_interrupt = self._manifest is not None and _prefers_interrupt(
                    self._manifest, name
                )
                _terminate_and_wait(handle.handle, prefer_interrupt=prefer_interrupt)
        _release_world_ports(
            {
                name: handle
                for name, handle in handles.items()
                if name not in self._job_shared_handles
            }
        )
        self._drop_world_shared_databases(world_index)  # m4
        runtime = self._runtimes.pop(world_index, None)
        if runtime is not None:
            runtime.state = RuntimeState.STOPPED
        if self._context is not None:
            proxy = self._context.egress_proxies.pop(world_index, None)
            if proxy is not None:
                try:
                    proxy.close()
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "teardown: egress proxy for world %s failed to close",
                        world_index,
                        exc_info=True,
                    )
            relay = self._context.policy_relays.pop(world_index, None)
            if relay is not None:
                try:
                    relay.close()
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "teardown: policy relay for world %s failed to close",
                        world_index,
                        exc_info=True,
                    )
            # m4, p6-review-r1: the per-world scratch tree (`/work/worlds/w<N>/`) covers every
            # process under this world, managed and source alike — left behind otherwise, the
            # other space-leak half of the same finding.
            world_dir = self._context.work_directory / "worlds" / f"w{world_index}"
            if world_dir.exists():
                self._retain_directory_logs(world_dir)
                shutil.rmtree(world_dir, ignore_errors=True)

    async def reset(
        self,
        runtime: EnvironmentRuntime,
        *,
        work_directory: Path,
        keep_processes: bool = False,
    ) -> None:
        import asyncio

        await asyncio.to_thread(self._reset_sync, runtime, keep_processes)

    async def stop_process(
        self, runtime: EnvironmentRuntime, process_name: str
    ) -> bool:
        """End one of this world's own processes mid-trial (a worker the app serves alone, past its deadline). The
        world's next reset starts it again. False when the world has no such process of its own: a job-shared engine
        is never stopped for one world."""
        import asyncio

        return await asyncio.to_thread(self._stop_process_sync, runtime, process_name)

    def agent_process(self, runtime: EnvironmentRuntime) -> AgentProcess | None:
        """How this world's agent process (the bundle's `control_service`) was last started, or None when the world has
        no such process of its own."""
        control = (
            self._manifest.runtime.control_service
            if self._manifest is not None
            else None
        )
        handle = (self._world_handles.get(runtime.world_index) or {}).get(control or "")
        if handle is None or handle.cwd is None:
            return None
        return AgentProcess(dict(handle.environment), handle.cwd)

    def _stop_process_sync(
        self, runtime: EnvironmentRuntime, process_name: str
    ) -> bool:
        handle = (self._world_handles.get(runtime.world_index) or {}).get(process_name)
        if handle is None or process_name in self._job_shared_handles:
            return False
        _terminate_and_wait(handle.handle)
        return True

    @property
    def work_directory(self) -> Path:
        return self._work_directory

    def world_surface(
        self, world_index: int
    ) -> tuple[BrowserSession | None, DesktopSession | None]:
        """Single source of truth for this world slot's live BrowserSession / DesktopSession."""
        if self._context is None:
            return None, None
        desktop = self._context.desktops.get(world_index)
        raw_browser = self._context.browsers.get(world_index)
        browser = (
            getattr(raw_browser, "browser_session", raw_browser)
            if raw_browser is not None
            else None
        )
        if browser is None and desktop is not None:
            browser = getattr(desktop, "browser", None)
        return browser, desktop

    def _reset_sync(
        self, runtime: EnvironmentRuntime, keep_processes: bool = False
    ) -> None:
        if (
            self._manifest is None
            or self._context is None
            or self._build_output is None
        ):
            raise ProcessRuntimeError(
                "reset",
                _INTERNAL_INVARIANT_VIOLATED,
                "reset() called before provision()",
            )
        world_index = runtime.world_index
        kept_offsets: dict[str, tuple[Any, int]] | None = (
            {
                name: (
                    h.handle if isinstance(h, SpawnedWorldProcess) else h,
                    len(_handle_captured_output(h)),
                )
                for name, h in (self._world_handles.get(world_index) or {}).items()
            }
            if keep_processes
            else None
        )
        existing_proxy = self._context.egress_proxies.get(world_index)
        if existing_proxy is not None:
            existing_proxy.clear_blocked()
        self._ensure_job_shared_handles_alive(
            current_world_index=world_index
        )  # N11/Q7.
        # Stop the previous trial's SVC_AGENT processes BEFORE wiping cookies/localStorage/surface
        # state so a dying agent cannot write cookies or storage into the next trial. Voice/chat
        # worlds without a surface skip this so in-place resets keep SVC_AGENT running.
        manifest_meta = getattr(self._manifest, "metadata", None) or {}
        has_surface = bool(
            (getattr(self._context, "browsers", None) or {}).get(world_index)
            is not None
            or (getattr(self._context, "desktops", None) or {}).get(world_index)
            is not None
            or manifest_meta.get("simulated_sites")
            or manifest_meta.get("environment_needs")
        )
        if has_surface:
            existing_world_handles = self._world_handles.get(world_index, {})
            agent_names = _surface_agent_process_names(self._manifest)
            for name, handle in reversed(list(existing_world_handles.items())):
                if name in self._job_shared_handles or name not in agent_names:
                    continue
                if handle.handle.is_running():
                    _terminate_and_wait(
                        handle.handle,
                        prefer_interrupt=_prefers_interrupt(self._manifest, name),
                    )
                    log_path = getattr(handle.handle, "log_path", None)
                    retain = getattr(self._context, "retain_process_log", None)
                    if log_path is not None and retain is not None:
                        retain(log_path)
        # Reset live browser/desktop surface (fresh BrowserContext, cleared default-context
        # storage/cookies, cleared downloads/workspace/action buffers) after previous agent exit
        # and before respawning world.
        reset_world_surface(self._context, world_index)
        try:
            handles, sentinel_ok = reset_world(
                self._manifest,
                world_index,
                context=self._context,
                baseline=self._build_output,
                job_shared_handles=self._job_shared_handles,
                existing_handles=self._world_handles.get(world_index, {}),
                keep_processes=keep_processes,
            )
        except (OSError, shutil.Error) as exc:
            # reset's own filesystem work is fundamentally "reseal this world's stores from
            # baseline" — the infrastructure-domain half of the store-statement mapping.
            partial = getattr(exc, "partial_handles", None)
            if partial is not None:
                self._world_handles[world_index] = partial
            raise ProcessRuntimeError(
                "reset",
                "store_statement_failed",
                str(exc),
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc
        except BaseException as exc:
            partial = getattr(exc, "partial_handles", None)  # N4, p6-review-r2.
            if partial is not None:
                self._world_handles[world_index] = partial
            raise
        self._world_handles[world_index] = handles
        # m5, p6-review-r1: mutates THIS PROVIDER's own current record for `world_index`, never
        # blindly overwrites it with whatever `EnvironmentRuntime` the caller happened to pass in
        # — a caller holding a STALE object (e.g. one `_ensure_world` already replaced with a
        # fresh `runtime_id`, before this `reset()` call was even made) used to be able to stomp
        # the live record with stale endpoints/id. N1, p6-review-r2: after `_ensure_world` mutates
        # in place instead of replacing, the provider's record and every caller's own reference
        # for this world index are the SAME object for the provider's whole life — the fallback
        # below (constructing from the caller's own `runtime`) is kept only for the unreachable
        # case where this provider somehow has no record for the index at all.
        current = self._runtimes.get(world_index)
        if current is None:
            current = runtime
            self._runtimes[world_index] = current
        current._egress_proxy = self._context.egress_proxies.get(world_index)
        current._site_key = self._context.site_keys.get(world_index)
        current._agent_log_path = self._agent_log_path_for(world_index, handles)
        self._refresh_hook_auth_token(current)
        if runtime is not current:
            self._refresh_hook_auth_token(runtime)
        if not sentinel_ok:
            current.state = RuntimeState.UNHEALTHY
            return
        # M4, p6-review-r1: §4 point 3 — "`healthy` = declared `readiness` probes, not 'process is
        # running.'" A passing sentinel alone used to be enough to mark `READY`; nothing waited for
        # the LAST process in the world's `depends_on` DAG (nobody depends on the control service,
        # so `spawn_world` never probes it) — the scheduler could dispatch a scenario against an
        # agent still mid-boot. N2, p6-review-r2: polls (`_poll_runtime_health`), the same helper
        # `provision()`'s own promotion uses, instead of sampling `probe_runtime_health` once.
        healthy_now = _poll_runtime_health(
            self._manifest,
            current,
            prober=self._context.prober,
            control_handle=self._control_handle_for(world_index),
            handles=self._world_handles.get(world_index),
            output_offsets=kept_offsets,
        )
        # READY is set last, once the world names its provider clone (when the bundle
        # declares one): a raise on the way leaves it UNHEALTHY, never READY.
        current.state = RuntimeState.UNHEALTHY
        if not healthy_now:
            return
        if world_index in self._provider_receipts:
            # A world that comes back READY here keeps calling its recorded clone.
            self._publish_provider_target(world_index, current)
        elif (
            self._provider_spec() is not None
            or self._provider_import_spec() is not None
        ):
            # No clone was ever made for this world: its provision ended unhealthy,
            # and only provision() makes one. The world stays out of the pool, so
            # the scheduler's next provision() rebuilds it and makes the clone.
            logger.warning(
                "world %s left unhealthy after reset: it has no provider clone yet; "
                "the next provision makes one",
                world_index,
            )
            return
        current.state = RuntimeState.READY

    async def clone_world_database(
        self, runtime: EnvironmentRuntime, name: str
    ) -> EnvironmentRuntime | None:
        """`runtime` with its postgres endpoint on logical database `name`, freshly cloned from
        the sealed baseline on the same job-shared engine. None unless the world is exactly one
        `template_database` store, so callers keep whole-runtime worlds for every other shape."""
        import asyncio

        return await asyncio.to_thread(self._clone_world_database_sync, runtime, name)

    def _clone_world_database_sync(
        self, runtime: EnvironmentRuntime, name: str
    ) -> EnvironmentRuntime | None:
        manifest, context, build_output = (
            self._manifest,
            self._context,
            self._build_output,
        )
        if (
            manifest is None
            or context is None
            or build_output is None
            or not _stores_reset_in_place(manifest)
            # Per-user worlds run only as their own roles, which a lane lacks.
            or context.require_declared_user
        ):
            return None
        stores = _store_by_process_name(manifest)
        endpoints = [
            (key, endpoint)
            for key, endpoint in runtime.endpoints.items()
            if endpoint.protocol == "postgres"
        ]
        if len(stores) != 1 or len(endpoints) != 1:
            return None
        key, endpoint = endpoints[0]
        process_name = next(iter(stores))
        capability = manifest.capabilities.get(endpoint.capability)
        record = next(
            (r for r in build_output.stores if r.process_name == process_name), None
        )
        credentials = context.credentials.get(process_name)
        if (
            capability is None
            or capability.service != process_name
            or process_name not in self._job_shared_handles
            or record is None
            or credentials is None
        ):
            return None
        # A lane is the harness's alone: no world role may connect to it.
        _reset_template_database(
            host="localhost",
            port=context.port_plan.port_for(process_name, runtime.world_index),
            credentials=credentials,
            world_db=name,
            template_db=record.baseline_reference,
            sql_runner=context.sql_runner,
            process_name=process_name,
            isolate=context.require_declared_user,
        )
        address = urlsplit(endpoint.address)._replace(path=f"/{name}").geturl()
        return runtime.model_copy(
            update={
                "endpoints": {
                    **runtime.endpoints,
                    # The world role's address would still name the world's database: a handler
                    # child on a lane has none, and fails closed.
                    key: endpoint.model_copy(
                        update={
                            "address": address,
                            "tool_address": None,
                            "door_address": None,
                            "reader_address": None,
                        }
                    ),
                }
            }
        )

    def can_snapshot_world_database(self, runtime: EnvironmentRuntime) -> bool:
        """Whether ``runtime``'s Postgres runs on a job-shared ``template_database`` engine that
        survives per-world resets (so a cloned scratch database stays readable after world release)."""
        manifest = self._manifest
        if (
            manifest is None
            or self._context is None
            or not _stores_reset_in_place(manifest)
        ):
            return False
        stores = _store_by_process_name(manifest)
        endpoints = [
            endpoint
            for endpoint in runtime.endpoints.values()
            if endpoint.protocol == "postgres"
        ]
        if len(stores) != 1 or len(endpoints) != 1:
            return False
        process_name = next(iter(stores))
        capability = manifest.capabilities.get(endpoints[0].capability)
        return (
            capability is not None
            and capability.service == process_name
            and process_name in self._job_shared_handles
        )

    def policy_calls(self, episode: str, attempt: int | str | None = None) -> int | None:
        """RL path B: the model calls this run's relays forwarded for `episode`; None on a run without a policy
        endpoint, so every other run's receipts stay as they were."""
        if self._context is None or self._context.policy_endpoint is None:
            return None
        return sum(
            relay.calls(episode, attempt)
            for relay in self._context.policy_relays.values()
        )

    def policy_attempted_calls(
        self, episode: str, attempt: int | str | None = None
    ) -> int | None:
        """RL path B: upstream call attempts forwarded by this run's relays for `episode`."""
        if self._context is None or self._context.policy_endpoint is None:
            return None
        return sum(
            relay.attempted_calls(episode, attempt)
            for relay in self._context.policy_relays.values()
        )

    def policy_attempt_id(self) -> str | None:
        if self._context is None or self._context.policy_endpoint is None:
            return None
        return getattr(self, "_provider_attempt_id", None) or None

    def open_policy_relay(
        self,
        call_file: Path,
        limits: Any = None,
        *,
        translate_responses: bool = True,
    ) -> PolicyRelay:
        """Open a per-trial PolicyRelay using the provider's held trainer endpoint & key.

        The trainer's API key never leaves the provider and the returned relay.
        """
        if self._context is None or self._context.policy_endpoint is None:
            raise ProcessRuntimeError(
                "spawn",
                "policy_endpoint_missing",
                "no policy_endpoint configured on this run",
                domain=FailureDomain.ENVIRONMENT,
            )
        pe = self._context.policy_endpoint
        if len(pe) == 2:
            base_url, key = pe
            url_mode = "header"
        else:
            base_url, key, url_mode = pe[:3]
        return PolicyRelay(
            base_url,
            key,
            call_file,
            url_mode=url_mode,
            served_model=getattr(self._context, "policy_model", None),
            limits=limits,
            translate_responses=translate_responses,
        )

    async def close(self, *, work_directory: Path) -> None:
        import asyncio

        await asyncio.to_thread(self._close_sync, work_directory)

    def _teardown_processes_and_directories(self, work_directory: Path) -> None:
        """Shared by `close()` and M6's bundle-digest-change rebuild — terminates every live
        handle and removes every job/world-scoped directory WITHOUT touching secrets or this
        instance's own identity fields; `close()` clears those itself right after calling this,
        while a digest-change rebuild is about to overwrite them with the new bundle's own values
        a few lines later in `_provision_sync`.

        m10, p6-review-r1: every step is individually guarded — a failure removing ONE directory
        (a permission error, a file still open) used to abort the whole method before the LATER
        steps (clearing this instance's own dicts) ever ran, so the second `close()` §4.4 requires
        to be a no-op was no longer one. Logged, never raised, so cleanup always reaches the end.
        """
        try:
            left = self._destroy_provider_targets_sync()
        except Exception:  # noqa: BLE001 - m10: teardown always reaches the end
            logger.exception("teardown: provider target cleanup failed; continuing")
            left = []
        if left:
            logger.error(
                "provider_cleanup_incomplete: these provider resources made for this run "
                "are still in the provider account: %s",
                ", ".join(left),
            )
        if self._context is not None:
            # Before the worlds' folders go: each browser's profile is in its world's scratch.
            close_browsers(self._context)

        # N12, p6-review-r2 (MINOR): reversed per world (dependents before the engine they depend
        # on — see `_teardown_world`'s own note) and bounded by `self._close_wait_timeout_seconds`
        # so `close()` can keep itself inside §0.7's 120s flush window regardless of how many
        # per-world engines it has to wait out.
        for handles in self._world_handles.values():
            for name, handle in reversed(list(handles.items())):
                if name not in self._job_shared_handles:
                    prefer_interrupt = (
                        self._manifest is not None
                        and _prefers_interrupt(self._manifest, name)
                    )
                    _terminate_and_wait(  # M7: real wait, not just a sent signal.
                        handle.handle,
                        timeout=self._close_wait_timeout_seconds,
                        prefer_interrupt=prefer_interrupt,
                    )
            _release_world_ports(
                {
                    name: handle
                    for name, handle in handles.items()
                    if name not in self._job_shared_handles
                }
            )
        for name, handle in reversed(list(self._job_shared_handles.items())):
            prefer_interrupt = self._manifest is not None and _prefers_interrupt(
                self._manifest, name
            )
            _terminate_and_wait(
                handle.handle,
                timeout=self._close_wait_timeout_seconds,
                prefer_interrupt=prefer_interrupt,
            )
        for runtime in self._runtimes.values():
            runtime.state = RuntimeState.STOPPED

        self._diagnostic_work_directory = work_directory
        for directory_name in ("worlds", "managed"):
            self._retain_directory_logs(work_directory / directory_name)
        for directory_name in ("build", "worlds", "managed", "provider"):
            directory = work_directory / directory_name
            try:
                if directory.exists():
                    shutil.rmtree(directory)
            except OSError:
                logger.warning("teardown: failed to remove %s; continuing", directory)

        if self._context:
            self._context.local_auth_values.clear()
            self._context.local_auth_redactions.clear()
            self._context.site_keys.clear()
            blocked_snapshot = tuple(
                dict.fromkeys(
                    host
                    for proxy in self._context.egress_proxies.values()
                    for host in proxy.blocked_hosts()
                )
            )
            if blocked_snapshot:
                self._last_blocked_egress_hosts = blocked_snapshot
            for proxy in list(self._context.egress_proxies.values()):
                try:
                    proxy.close()
                except Exception:  # noqa: BLE001 - teardown reaches the end whatever one proxy does
                    logger.warning(
                        "teardown: egress proxy failed to close; continuing",
                        exc_info=True,
                    )
            self._context.egress_proxies.clear()
            for relay in list(self._context.policy_relays.values()):
                try:
                    relay.close()
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "teardown: policy relay failed to close; continuing",
                        exc_info=True,
                    )
            self._context.policy_relays.clear()
        for runtime in self._runtimes.values():
            runtime._local_auth_values.clear()
            runtime._egress_proxy = None
            runtime._site_key = None
            runtime._agent_log_path = None
        self._job_shared_handles = {}
        self._world_handles = {}
        self._runtimes = {}
        self._conformance_checked = False
        self._provider_receipts = {}
        self._provider_contexts = {}

    def _close_sync(self, work_directory: Path) -> None:
        """§4 rule 4: idempotent hard-clean of everything — processes, data directories, build
        trees, `secrets.json` if still present (the load in `_provision_sync` already deleted it
        on the normal path; this is the "if still present" backstop §4.4 itself names, e.g. a
        `close()` called before `provision()` ever ran). Idempotent by construction: every dict is
        cleared at the end regardless of what failed along the way (m10).
        """
        self._teardown_processes_and_directories(work_directory)
        # Its final pass has logged whatever is still left; a provider reused for a new job
        # never retries, or reports, the previous job's clones. Cleared here, not in the
        # shared teardown: a bundle-digest rebuild keeps them for the next pass.
        self._provider_cleanup_pending = []
        self._provider_lifecycle_left = []
        try:
            self._secrets_path.unlink(
                missing_ok=True
            )  # m9: no separate check-then-act .exists().
        except OSError:
            logger.warning(
                "close(): failed to unlink %s; continuing", self._secrets_path
            )

        self._manifest = None
        self._bundle_digest = None
        self._context = None
        self._build_output = None
        self._diagnostic_engine_secrets = {}
        self._diagnostic_logs_retained = 0
        # Full reset, not just the spawn-state dicts `_teardown_processes_and_directories`
        # already cleared — a provider reused for a genuinely NEW job after `close()` must load
        # ITS OWN secrets file fresh, not silently run with the previous job's in-memory map (or
        # none at all, since `_secrets_loaded` would otherwise still read `True`).
        self._secret_values = {}
        self._secret_purposes = {}
        self._secrets_loaded = False
        # C2 §1 rule 3: a NEW attempt (a fresh `close()`) legitimately resets the per-attempt
        # ceiling/ledger/retained-port-set/frozen-plan — the invariants are per-attempt.
        self._effective_ceiling = None
        self._degrade_ledger = []
        self._retained_scan_ports = set()
        self._frozen_port_plan = None

    def _ensure_job_shared_handles_alive(
        self, *, current_world_index: int | None = None
    ) -> None:
        """N11, p6-review-r2 (MAJOR): a job-shared `template_database` engine (§2b) backs EVERY
        world at once, and nothing anywhere ever checked whether it was still running before
        reusing it (`spawn_world`'s own `if name in handles: continue`) — an OOM-killed shared
        postgres used to be carried forward as if healthy for the rest of the job, so every
        subsequent `reset()`/reconcile raised `store_statement_failed` out of `_reset_template_
        database`'s own connection attempt against a dead process, `hosted_scheduler.py` swallowed
        it, and no world ever recovered even though the engine's data directory was sitting intact
        on disk the whole time. Called before `_clone_or_reset_world`/`reset_world` ever touch
        `self._job_shared_handles`. `current_world_index` (Q7, p6-review-r3) is the world the
        caller is already about to reconcile — passed through so a respawn can demote every OTHER
        tracked world instead of leaving it `READY` against a database it just reset underneath.
        """
        for name, handle in list(self._job_shared_handles.items()):
            if not handle.handle.is_running():
                self._job_shared_handles[name] = self._respawn_dead_job_shared_engine(
                    name,
                    current_world_index=current_world_index,
                )

    def _respawn_dead_job_shared_engine(
        self,
        process_name: str,
        *,
        current_world_index: int | None = None,
    ) -> SpawnedWorldProcess:
        """Respawns from the SAME surviving data directory (never wiped — this is not a baseline
        restore; the engine's own on-disk state is exactly what every world's logical database
        still depends on), waits for readiness, then re-seals every world THIS PROVIDER currently
        tracks from the template — the shared engine restarting is otherwise indistinguishable
        from a fresh boot to postgres, but each world's own `w<N>` database is a SEPARATE logical
        database on that one instance and must be re-verified against the template again, same as
        `_reset_template_database` already does for one world at a time.
        """
        if (
            self._manifest is None
            or self._context is None
            or self._build_output is None
        ):
            raise ProcessRuntimeError(
                "reset",
                _INTERNAL_INVARIANT_VIOLATED,
                "_respawn_dead_job_shared_engine called before manifest/context/build_output "
                "were established",
            )
        processes_by_name = {
            process.name: process for process in self._manifest.processes
        }
        process = processes_by_name.get(process_name)
        if not isinstance(process, ManagedProcess):
            raise ProcessRuntimeError(
                "reset",
                _INTERNAL_INVARIANT_VIOLATED,
                f"{process_name}: job-shared handle names a process that is not a managed engine",
                process=process_name,
            )
        context = self._context
        build_output = self._build_output
        port = context.port_plan.port_for(process_name, 0)
        data_dir = managed_engine_data_dir(
            context.work_directory, process_name, world_index=None
        )
        credentials = context.credentials.get(process_name)
        dead = self._job_shared_handles.get(process_name)
        if dead is not None:
            # The engine's leader is gone, its own backends may not be: stop all it started
            # before a new one takes the same data directory and port.
            _terminate_and_wait(dead.handle)
        try:
            new_handle = spawn_managed_process(
                process,
                port=port,
                data_dir=data_dir,
                credentials=credentials,
                runner=context.runner,
                sync_run=context.sync_run,
                user_resolver=context.user_resolver,
                require_declared_user=context.require_declared_user,
                chown=context.chown,
            )
            _wait_for_store_ready(
                self._manifest,
                process,
                port=port,
                context=context,
                handle=new_handle,
            )
            if process.engine is ManagedEngine.POSTGRES:
                record = next(
                    (r for r in build_output.stores if r.process_name == process_name),
                    None,
                )
                if record is not None:
                    live_credentials = _require_credentials(
                        credentials, stage="reset", process_name=process_name
                    )
                    for world_index in self._runtimes:
                        _reset_template_database(
                            host="localhost",
                            port=port,
                            credentials=live_credentials,
                            world_db=f"w{world_index}",
                            template_db=record.baseline_reference,
                            sql_runner=context.sql_runner,
                            process_name=process_name,
                            isolate=context.require_declared_user,
                            role=world_role(live_credentials, world_index)
                            if context.require_declared_user
                            else None,
                            reader=reader_role(live_credentials, world_index)
                            if has_world_reader(self._manifest)
                            else None,
                            declared_roles=record.declared_roles,
                        )
                    # Q7, p6-review-r3: the loop above just reset EVERY tracked world's database —
                    # demote every world other than the one the caller is already reconciling so
                    # the scheduler's next `reset()` repairs it, instead of handing out a `READY`
                    # world whose pooled connections point at a database dropped underneath it.
                    for idx, rt in self._runtimes.items():
                        if idx != current_world_index:
                            rt.state = RuntimeState.UNHEALTHY
        except (ProcessRuntimeError, OSError, shutil.Error) as exc:
            raise ProcessRuntimeError(
                "reset",
                "store_statement_failed",
                f"{process_name}: job-shared engine died and could not be respawned: {exc}",
                process=process_name,
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc
        return new_handle

    async def healthy(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> bool:
        """v1.12 §4.3's `RuntimeProvider.healthy` port, closing the gap p6-review-r2's task 2c
        flagged: this class had `provision`/`reset`/`close` but no `healthy`, so it could not
        structurally satisfy `runtime.py`'s `RuntimeProvider` Protocol. Demote-only, unlike the
        module-level `healthy()` above — §3's transition table makes `unhealthy->ready` reachable
        ONLY through a re-provision reconcile, and `provision()` already owns the `preparing->
        ready` promotion (`_poll_runtime_health`, before ever returning a world), so this port
        method must never promote from ANY state, including `preparing`. `work_directory` is
        accepted for §4 shape-compatibility and unused — the provider already holds its own
        paths, same as `provision`'s own `contract` parameter.

        After N1 (p6-review-r2), `self._runtimes[world_index]` IS the same object every caller
        holds for that world, so a single assignment on it is enough; `.get(..., runtime)` still
        falls back to the caller's own object if this provider somehow has no record for the
        index (unreachable in the normal `provision` -> `healthy` flow).
        """
        import asyncio

        if self._manifest is None:
            raise ProcessRuntimeError(
                "healthy",
                _INTERNAL_INVARIANT_VIOLATED,
                "healthy() called before provision()",
            )
        target = self._runtimes.get(runtime.world_index, runtime)
        is_healthy = await asyncio.to_thread(
            probe_runtime_health,
            self._manifest,
            target,
            prober=self._prober,
        )
        if not is_healthy:
            target.state = RuntimeState.UNHEALTHY
        return is_healthy


__all__ = [
    "BuildOutput",
    "CapabilityProber",
    "EngineCredentials",
    "EnvironmentRuntime",
    "FreezeResult",
    "PopenProcess",
    "PortPlan",
    "ProcessRunner",
    "ProcessRuntimeError",
    "ProcessRuntimeProvider",
    "RabbitmqDefinitionsImporter",
    "RabbitmqQueueDeclarer",
    "RabbitmqQueueDeleter",
    "RabbitmqQueueInspector",
    "RedisCommandRunner",
    "RuntimeEndpoint",
    "RuntimeState",
    "SpawnContext",
    "SpawnedProcess",
    "SpawnedWorldProcess",
    "SqlRunner",
    "StoreBaselineRecord",
    "WorldSpawnResult",
    "apply_seed_file",
    "apply_store_seed",
    "build_endpoints",
    "build_process_tree",
    "build_process_trees",
    "build_tree_dir",
    "check_sentinel",
    "configuration_addresses_from_endpoints",
    "default_capability_prober",
    "default_process_runner",
    "default_rabbitmq_definitions_importer",
    "default_rabbitmq_queue_declare_and_publish",
    "default_rabbitmq_queue_delete",
    "default_rabbitmq_queue_inspector",
    "default_redis_command_runner",
    "default_sql_runner",
    "default_user_resolver",
    "world_process_username",
    "freeze_baseline",
    "generate_engine_credentials",
    "healthy",
    "managed_engine_data_dir",
    "new_runtime_id",
    "plan_ports",
    "postgres_bootstrap_argv",
    "postgres_daemon_argv",
    "postgres_seed_argv",
    "postgres_seed_env",
    "probe_runtime_health",
    "rabbitmq_conf_text",
    "rabbitmq_daemon_argv",
    "rabbitmq_daemon_env",
    "rabbitmq_enabled_plugins_text",
    "redis_daemon_argv",
    "redis_seed_argv",
    "render_capability_address",
    "render_environment",
    "render_template",
    "reset_world",
    "run_conformance_gate",
    "select_process_secrets",
    "spawn_managed_process",
    "spawn_source_process",
    "spawn_world",
    "wait_for_dependency",
    "world_scratch_dir",
    "write_build_output",
]
