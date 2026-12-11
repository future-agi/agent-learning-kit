"""The hosted guest's `main()` — `hosted-execution-seams.md` v1.14 §0/§4/§5, `outbound-channels.md`
v1.3, `world-handle-interface.md` v3.4. Everything between "sandbox starts" and "exit code": read
`/work/job.json`, load the platform capability file, run §2e preflight, pre-allocate scenarios
against `endpoints.scenarios`, provision the world pool, drive the scenario loop, adapt its events/
receipts/artifacts onto the real outbound clients, and honor the exit-code contract (§0.6).

Ownership boundary (read this before touching orchestration order): the stages BEFORE bundle
authoring — `understanding_agent`, `generating_environment`, `building_environment`'s bundle-write
half — belong to Rishav's stages (contract §6) and are not implemented anywhere in this repo yet.
This module does not attempt them. `BundleSource`/`ScenarioSource` below are the seams a later
change wires the real stages through; until then their defaults raise a typed, clearly-named error
rather than silently producing a fake bundle or a fake scenario set.

`process_runtime.py`, `hosted_scheduler.py`, and `outbound.py` were being fixed by parallel workers
while this module was written. It codes against the four frozen contracts and the cross-review
obligation lists, not against those files' exact HEAD.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import functools
import json
import logging
import math
import os
import random
import re
import signal
import sys
import time
import uuid
from collections.abc import Awaitable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Event as ThreadEvent, Lock, RLock
from typing import Any, Callable, Protocol, Sequence

from pydantic import ValidationError

from ..providers.agent import _redact
from . import observability
from . import outbound as ob
from . import user_files
from .actors import ACTOR_RULES_FILE, ACTORS_FILE
from .artifact_masking import mask_artifact
from .backends import GOOGLE_ADK_APPROVAL_ENV
from .bundle_v2 import (
    BUNDLE_V2_MANIFEST,
    BundleV2Error,
    EnvironmentBundleV2,
    RuntimeKindV2,
    load_bundle_v2,
)
from .compose_broker import BrokerError, ComposeBrokerClient
from .egress_failure import (
    analyze_blocked_egress,
    append_egress_blocked_note,
    effective_egress_allowed_hosts,
    egress_blocked_failure,
)
from .framework_detection import FrameworkFolders, framework_folders_for
from .hosted_compose_bootstrap import initialize_hosted_compose
from .source_folder import folder_failure, non_github_folder_failure
from .world.observation import ObservationWorldFactory
from .call_runner import (
    CallRunnerContext,
    CallRunnerImpl,
    _bundle_contract,
    contract_worker_names,
)
from .hosted_scheduler import (
    CallAborted,
    CallOutcome,
    CallRunner,
    HostedScheduler,
    ResultReceipt,
    RunResult,
    Scenario,
    World,
    WorldFactory,
    WorldPool,
    WorldProvisioner,
    _domain_for,
)
from .job import (
    CUA_ENDPOINT,
    ArtifactLevel,
    ExecutionMode,
    FailureDomain,
    HarnessArtifactPolicy,
    HarnessFailure,
    HarnessJob,
    HarnessStage,
    publish_actors_switch,
)
from .privilege import (
    IsolationMode,
    IsolationUnavailable,
    establish_isolation,
    isolation_mode,
)
from .process_preflight import PreflightError, preflight_bundle
from .process_runtime import (
    SECTION_2F_DOMAIN,
    EnvironmentRuntime,
    ProcessRuntimeError,
    ProcessRuntimeProvider,
    RuntimeEndpoint,
    hosted_user_resolution,
)
from .judge import judge_sub_goal as _judge_sub_goal
from .joint_judge import judge_sub_goals_jointly as _judge_sub_goals_jointly
from .terminal_verdict import REWARD_DEFINITION
from .scenario_source import (
    AgentDocumentFailed,
    BundleScenarioSource,
    ScenarioDocumentInvalid,
    bundle_has_scenarios,
)
from .usage import UsageJournal, UsageReporter
from .world.handle import HostedWorld
from .world.stores.postgres import attached_world_store

logger = logging.getLogger(__name__)


# A filesystem control request is serviced by the platform's polling activity.  One poll may
# legitimately spend up to five minutes creating the platform RunTest/TestExecution records and
# can then be retried by Temporal after committing those idempotent records.  Keep the guest alive
# across that retry boundary.  This is deliberately longer than one poll, but still bounded so a
# genuinely abandoned mailbox produces a typed failure instead of hanging the sandbox forever.
DEFAULT_OFFLINE_CONTROL_TIMEOUT_SECONDS = 15 * 60.0


# How long to wait before each further try of an artifact upload the platform did not take.
UPLOAD_RETRY_BACKOFF_SECONDS = (5.0, 15.0, 40.0)


class _JobIdFilter(logging.Filter):
    """Stamp every log record with the job this runner is serving.

    One runner process serves exactly one job, so the id is process-wide rather than per-task
    state. Concurrent runs are separate processes, but their stdout is collected into one place,
    and a line with no job id cannot be attributed to a run at all -- which is the difference
    between reading a log and guessing at it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.job_id = "-"

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "job_id"):
            record.job_id = self.job_id
        return True


_JOB_ID_FILTER = _JobIdFilter()


def configure_runner_logging(job_id: str | None) -> None:
    """Put the job id on every line this process emits, including libraries' lines.

    Installed on the root logger rather than ours, because the lines that are hardest to attribute
    are the ones from livekit, httpx and the model clients.
    """
    _JOB_ID_FILTER.job_id = str(job_id or "-")
    root = logging.getLogger()
    for handler in root.handlers:
        handler.addFilter(_JOB_ID_FILTER)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.addFilter(_JOB_ID_FILTER)
        root.addHandler(handler)
        root.setLevel(logging.INFO)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s job=%(job_id)s %(name)s: %(message)s"
            )
        )


# --- §0.6 exit-code contract --------------------------------------------------------------------
#
# 0 = any terminal stage reached (completed/failed/canceled), outbox flushed. 3 = fenced/superseded
# (HostedFencedError anywhere -> stop emitting, no terminal event, exit 3). 4 = the terminal was
# decided but the final drain could not deliver it (the events channel failed, or the platform
# permanently rejected the terminal item itself) -- the gateway treats it exactly like a crash
# (infrastructure retry, fresh channels), but the distinct code tells operators the job DID reach a
# terminal state, unlike a genuine crash. Any other non-zero = the guest crashed before a terminal
# state -- the gateway records `infrastructure`. Capabilities-file failures are explicitly carved
# out of the "any other non-zero" bucket only by CODE (they must never be 3, per
# outbound-channels.md v1.3's rejection table); they still use a non-zero exit here since there is
# no channel to report a terminal FAILED event through.
EXIT_OK = 0
EXIT_FENCED = 3
EXIT_TERMINAL_UNDELIVERED = (
    4  # terminal reached but not provably flushed on the final drain.
)
EXIT_BOOT_FAILURE = (
    1  # capabilities.json could not be loaded -- no channel, no event (v1.3 table).
)
EXIT_CRASHED = 2  # an uncaught failure before any terminal stage was reached.

# Cancellation signal (spine §0 step 7 / outbound-channels.md "Cancellation signal"). The task
# brief that spawned this module named `/work/cancel.json`; the two frozen contracts that actually
# define this file (seams §0 step 7, outbound-channels "Cancellation signal") both name
# `/run/futureagi/cancel.json`. Contracts are authoritative over a task brief.
CANCEL_SIGNAL_PATH = "/run/futureagi/cancel.json"

# STUCK DECISION (fail-safe/reversible; contract gap): the invocation contract
# (spine §0 step 5) pins the entrypoint's argv to exactly `job --source ... --output ...`; `--output`
# is `/work/artifacts` (spine layout block), so `work_directory` (what `preflight_bundle`/
# `provision`/`write_build_output` all want -- the `/work` root) is derived as `output.parent`
# rather than taken as a separate flag, since the frozen invocation line has no room for one.
# `bundle_dir` has no convention anywhere in the frozen documents at all (bundle authoring is not
# built yet); `DEFAULT_BUNDLE_DIR_NAME` is this module's own placeholder location, overridable via
# `BundleSource` injection so a later change can point it at wherever the real authoring stage ends
# up writing without touching this file's orchestration.
DEFAULT_BUNDLE_DIR_NAME = "bundle"
EVENTS_SPOOL_DIR_NAME = (
    "outbound-spool"  # must not live under work_directory/"artifacts".
)

SECRETS_PATH = Path("/run/futureagi/secrets.json")
SIMULATOR_SECRETS_PATH = Path("/run/futureagi/simulator-secrets.json")

# Platform-owned simulator configuration is delivered on a separate control-plane channel.  It
# must never be confused with the customer's ``target_provider`` refs, which are selectively
# injected into the untrusted agent processes by ProcessRuntimeProvider.  These names are the
# complete set the in-process text/voice simulators may consume.
_SIMULATOR_SECRET_ALIASES = frozenset(
    {
        "ALK_BACKGROUND_NOISE",
        "ALK_BACKGROUND_NOISE_CATALOG",
        "ALK_HARNESS",
        GOOGLE_ADK_APPROVAL_ENV,
        "ALK_VOICEMAIL_SCENARIOS",
        "ALK_HARNESS_MODEL",
        "ALK_HARNESS_THINKING",
        "ALK_JUDGE_MODE",
        "AGENTCC_API_KEY",
        "AGENTCC_BASE_URL",
        "ALK_VERTEX_LOCATION",
        "CARTESIA_API_KEY",
        "DEEPGRAM_API_KEY",
        # Observe configuration: the platform's own account, never the customer's.
        "FI_API_KEY",
        "FI_BASE_URL",
        "FI_HARNESS_PROJECT",
        "FI_SECRET_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "HARNESS_BACKGROUND_NOISE_VOLUME",
        "HARNESS_CALLER_BARGE_IN_RATE",
        "HARNESS_OBSERVABILITY",
        "LIVEKIT_URL",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "SIP_OUTBOUND_TRUNK_ID",
        "SIP_OUTBOUND_FROM_NUMBER",
        "OPENAI_API_KEY",
        "SIMULATOR_LLM_MODEL",
        "SIMULATOR_LLM_PROVIDER",
        "SIMULATOR_LLM_FALLBACK_MODELS",
        "SIMULATOR_LLM_THINKING",
        "SIMULATOR_STT_MODEL",
        "SIMULATOR_STT_PROVIDER",
        "SIMULATOR_TTS_MODEL",
        "SIMULATOR_TTS_PROVIDER",
    }
)


# =================================================================================================
# Boot -- job.json + capabilities.json (§0.2/§0.4; outbound-channels.md Authentication).
# =================================================================================================


def load_job(job_path: Path) -> HarnessJob:
    """§0.2: `/work/job.json` is the provisioner's job-identity and configuration source."""
    job = HarnessJob.model_validate_json(job_path.read_text(encoding="utf-8"))
    if job.execution is not ExecutionMode.HOSTED:
        raise ValueError("hosted_entrypoint_requires_hosted_job")
    publish_actors_switch(job.metadata, hosted=True)
    return job


def _read_raw_job_failure(
    job_path: Path, error: ValidationError
) -> HarnessFailure | None:
    try:
        raw = json.loads(job_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # load_job's own check, outside the model: a job that isn't hosted is malformed otherwise too.
    if not isinstance(raw, dict) or raw.get("execution") != ExecutionMode.HOSTED.value:
        return None
    return non_github_folder_failure(error, raw)


def resolve_parallelism(job: HarnessJob) -> int:
    """`job.runtime.parallelism` = W (glossary). Returns the RAW requested value, never
    clamped -- §2e.7 reserves `parallelism_out_of_range` for a W outside 1..8, and
    `preflight_bundle` (called BEFORE any provisioning) is the enforcement point for the UPPER
    bound. The lower bound never reaches preflight at all: `RuntimeRequirements.parallelism`'s own
    `ge=1` rejects a non-positive W earlier, at `load_job`, as a deliberate defense-in-depth floor
    (harmless today since the gateway caps W at admission before a job is ever built). Clamping
    here would silently launder an in-range-but-wrong W and make `parallelism_out_of_range`
    permanently unreachable for the upper bound."""
    return job.runtime.parallelism


def job_secret_purposes(job: HarnessJob) -> dict[str, str]:
    """§1: `agent.secret_refs` alias -> `SecretRef.purpose`, the shape `preflight_bundle` wants."""
    return {alias: ref.purpose for alias, ref in job.agent.secret_refs.items()}


def peek_secret_values(secrets_path: Path) -> tuple[str, ...]:
    """A non-destructive read of `/run/futureagi/secrets.json`'s VALUES ONLY, for outbound
    redaction (`extra_secret_values` — outbound.py's `redact_outbound_text`). §0.3's lifetime rule
    ("the provisioner loads this file into memory at startup and deletes it") is honored by
    `ProcessRuntimeProvider` itself; this is an additional, side-effect-free read (no unlink) done
    once at boot so free-text event/log/failure fields can be scrubbed of every resolved secret
    value, not just URL userinfo. Never fatal: a missing/malformed file just means no extra values
    to scrub, matching `redact_outbound_text`'s own `extra_secret_values=()` default."""
    try:
        raw = json.loads(secrets_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(raw, dict):
        return ()
    return tuple(str(value) for value in raw.values() if value)


def peek_secret_values_for_purpose(
    secrets_path: Path,
    secret_purposes: dict[str, str],
    purpose: str,
) -> dict[str, str]:
    """The same non-destructive, no-unlink read as `peek_secret_values` (same file, same timing
    constraint -- called BEFORE `pool.start()`, which is what actually deletes the file), but
    ALIAS-preserving and filtered to one explicit purpose -- `peek_secret_values` throws the
    alias away, which is fine for outbound redaction (it only needs the raw values) but useless for
    the real `CallRunner`, which needs to pick e.g. `LIVEKIT_API_KEY` out of the map by name. Never
    fatal: a missing/malformed file just means no target-provider secrets are available yet,
    matching `CallRunnerImpl`'s own pre-dial validation (it reports the gap as a typed
    `CallAborted`, never crashes on an empty map)."""
    try:
        raw = json.loads(secrets_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(alias): str(value)
        for alias, value in raw.items()
        if secret_purposes.get(str(alias)) == purpose
    }


def require_deferred_agent_settings(
    manifest: EnvironmentBundleV2, target_values: dict[str, str]
) -> None:
    from .secrets import process_secret_environment_names, target_provider_environment

    required = manifest.metadata.get("deferred_agent_settings", [])
    supplied = process_secret_environment_names(
        name
        for name, value in target_provider_environment(target_values).items()
        if value.strip()
    )
    missing = sorted(set(required) - supplied)
    if missing:
        raise PreflightError("target_runtime_configuration_missing", ", ".join(missing))


def peek_target_provider_secret_values(
    secrets_path: Path, secret_purposes: dict[str, str]
) -> dict[str, str]:
    return peek_secret_values_for_purpose(
        secrets_path, secret_purposes, "target_provider"
    )


def peek_simulator_provider_secret_values(
    secrets_path: Path, secret_purposes: dict[str, str]
) -> dict[str, str]:
    return peek_secret_values_for_purpose(
        secrets_path, secret_purposes, "simulator_provider"
    )


def load_simulator_secret_values(path: Path) -> dict[str, str]:
    """Load and immediately remove the platform-owned simulator secret channel.

    The fixed allowlist is deliberate: a platform deployment cannot accidentally use this file
    to inject arbitrary ambient variables into the control process.  Agent subprocesses still do
    not inherit these values because ``process_runtime`` starts them from its closed environment
    allowlist plus purpose-matched target secrets.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("simulator-secrets.json unlink failed: %s", exc)
    if not isinstance(raw, dict):
        return {}
    return {
        str(alias): str(value)
        for alias, value in raw.items()
        if str(alias) in _SIMULATOR_SECRET_ALIASES and value not in (None, "")
    }


# =================================================================================================
# Bundle source -- §2 bundle authoring is not this module's (or built anywhere yet); injectable.
# =================================================================================================


class BundleUnavailableError(RuntimeError):
    """Raised by a `BundleSource` when no bundle could be produced/located. Mapped the same way as
    a `PreflightError` (FAILED, `FailureDomain.ENVIRONMENT`, stage `validating_environment`) —
    from the entrypoint's point of view "no bundle" and "bad bundle" are the same class of
    environment-authoring fault, and §2e's own failure table has no separate code for it."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class BundleSource(Protocol):
    def load(
        self, job: HarnessJob, *, source: Path, work_directory: Path
    ) -> tuple[EnvironmentBundleV2, Path]: ...


# §2e's closed failure-code table (hosted-execution-seams.md) -- `BundleV2Error` has no typed
# `.code` (a bare `RuntimeError`), so `DefaultBundleSource.load` below string-splits
# its message on ":". `bundle_manifest_missing` (one of the four messages `load_bundle_v2` can
# raise) is not in this table -- a real contract gap -- so both that code AND anything else the
# split produces outside this frozen set fall back to `bundle_manifest_invalid` rather than
# shipping an unlisted code across the outbound seam.
_SECTION_2E_CODES = frozenset(
    {
        "compose_not_hosted",
        "engine_unsupported",
        "no_sql_store",
        "seed_missing",
        "seed_strategy_unsupported",
        "sentinel_shape_mismatch",
        "store_protocol_unsupported",
        "capability_engine_mismatch",
        "store_service_not_managed",
        "reserved_name",
        "unknown_placeholder",
        "unknown_field",
        "secret_in_bundle",
        "secret_unclaimed",
        "secret_missing",
        "secret_purpose_forbidden",
        "build_requires_root",
        "user_assignment_invalid",
        "configuration_name_duplicate",
        "configuration_name_required",
        "configuration_name_reserved",
        "sentinel_shape_invalid",
        "capability_unresolved",
        "service_unresolved",
        "control_service_unresolved",
        "process_name_duplicate",
        "inputs_digest_mismatch",
        "bundle_schema_unsupported",
        "bundle_manifest_invalid",
        "bundle_manifest_drifted",
        "bundle_digest_mismatch",
        "bundle_digest_invalid",
        "inputs_digest_invalid",
        "file_sha256_invalid",
        "source_digest_invalid",
        "bundle_file_missing",
        "bundle_file_changed",
        "bundle_file_unlisted",
        "bundle_symlink_forbidden",
        "bundle_path_unsafe",
        "depends_on_unresolved",
        "depends_on_cycle",
        "seed_file_missing",
        "seed_file_unlisted",
        "process_count_exceeded",
        "parallelism_out_of_range",
        "evidence_seam_required",
        "processes_required",
        "processes_and_seed_forbidden",
        "document_only_for_compose",
        "compose_runtime_requires_document",
        "build_command_step_empty",
        "started_check_requires_exactly_one_of_port_or_log_marker",
        "resolved_secret_forbidden",
        "capability_slug_invalid",
        "process_name_invalid",
        "fixed_port_reserved",
        "certification_missing",
        "certification_invalid",
        "certification_mismatch",
        "certification_incomplete",
    }
)


def _bundle_unavailable_code(raw_message: str) -> str:
    code = raw_message.split(":", 1)[0].strip()
    return code if code in _SECTION_2E_CODES else "bundle_manifest_invalid"


class DefaultBundleSource:
    """Looks for an already-authored bundle at `work_directory / bundle_dir_name`. This is a
    placeholder location this module invented (see the module-level STUCK DECISION note) — a real
    bundle-authoring stage should either write there or be wired in via its own `BundleSource`."""

    def __init__(self, bundle_dir_name: str = DEFAULT_BUNDLE_DIR_NAME) -> None:
        self._bundle_dir_name = bundle_dir_name

    def load(
        self, job: HarnessJob, *, source: Path, work_directory: Path
    ) -> tuple[EnvironmentBundleV2, Path]:
        del job, source  # unused by the default (a real stage would author from these)
        bundle_dir = work_directory / self._bundle_dir_name
        try:
            manifest = load_bundle_v2(bundle_dir)
        except BundleV2Error as exc:
            raise BundleUnavailableError(
                _bundle_unavailable_code(exc.args[0]), str(exc)
            ) from exc
        return manifest, bundle_dir


def close_actor_files(
    bundle_dir: Path, *, chown: user_files.Chown = user_files.chown_no_follow
) -> None:
    """Under per-user isolation, the bundle's actor files become the harness's own, mode 0600: actors act in the
    harness's process, which still reads them, and no customer process can. Without it nothing changes."""
    if isolation_mode() is not IsolationMode.PER_USER:
        return
    for name in (ACTORS_FILE, ACTOR_RULES_FILE):
        path = bundle_dir / name
        if path.is_symlink() or not path.is_file():
            continue
        chown(path, os.geteuid(), os.getegid())
        path.chmod(0o600)


# =================================================================================================
# Scenario source -- generation is a separate contract (in review, not available here); the
# pre-allocation CALL is this module's (ScenariosClient below). Injectable for the same reason as
# BundleSource: the glue between "generated scenarios" and "pre-allocated against the platform" can
# only be finished once that contract's payload shape lands.
# =================================================================================================


class ScenarioSourceNotWired(RuntimeError):
    """The default `ScenarioSource` — no Scenario Generation Contract implementation exists in this
    repo yet. Raised rather than fabricating scenarios, and mapped to FAILED / `platform_sync` /
    `validating_scenarios`, matching spine §5 step 3.5's own failure mapping for a pre-allocation
    that never completes."""


class ScenarioSource(Protocol):
    async def build(
        self,
        job: HarnessJob,
        bundle: EnvironmentBundleV2,
        scenarios_client: "ScenariosClient",
        *,
        pool: WorldPool,
        world_factory: WorldFactory,
        bundle_dir: Path,
    ) -> Sequence[Scenario]: ...


class NotWiredScenarioSource:
    async def build(
        self,
        job: HarnessJob,
        bundle: EnvironmentBundleV2,
        scenarios_client: "ScenariosClient",
        *,
        pool: WorldPool,
        world_factory: WorldFactory,
        bundle_dir: Path,
    ) -> Sequence[Scenario]:
        del job, bundle, scenarios_client, pool, world_factory, bundle_dir
        raise ScenarioSourceNotWired(
            "no ScenarioSource wired -- scenario generation is not implemented in this repo yet "
            "(Scenario Generation Contract, in review)"
        )


# =================================================================================================
# WorldFactory -- real HostedWorld instances, fed by build.json's row counts (never
# a partial map).
# =================================================================================================


class WorldFactoryError(RuntimeError):
    """The provisioner handed back a runtime this factory cannot build a `World` for — a bug
    upstream (no postgres endpoint despite §2e's `no_sql_store` guarantee, or `build.json` missing
    the row counts for that store), never a scenario-code fault."""


def _process_runtime_error_domain(exc: ProcessRuntimeError) -> FailureDomain:
    """v1.15 §2f: the producer (`process_runtime.py`) resolves and carries `domain` at the raise
    site -- read it directly rather than re-deriving `spawn_failed`'s managed/source split from
    the manifest (the old approach could not tell which process kind failed without one). The
    imported `SECTION_2F_DOMAIN` map is a fallback ONLY, for an error that reaches here with no
    carried domain -- logged when it fires, matching the scheduler's own rule.
    """
    if exc.domain is not None:
        return exc.domain
    if exc.code in SECTION_2F_DOMAIN:
        logger.warning(
            "process_runtime error %r crossed the §4 seam with no carried domain; using the §2f "
            "fallback map (%s)",
            exc.code,
            SECTION_2F_DOMAIN[exc.code].value,
        )
        return SECTION_2F_DOMAIN[exc.code]
    return FailureDomain.INFRASTRUCTURE  # internal_* etc. -- the honest default


_SECTION_2F_CODES: frozenset[str] = frozenset(SECTION_2F_DOMAIN)


def _section_2f_code(code: str) -> str:
    # §2f is closed (contract §4.6) -- `process_runtime.py`'s own `internal_*` codes, and this
    # module's untyped-exception fallback, must never cross the outbound seam unlabeled, matching
    # the discipline `_bundle_unavailable_code` already applies to §2e. The real code is
    # still visible on the wire -- it stays in `message` (`ProcessRuntimeError.__str__` embeds it,
    # and the untyped-exception call site prefixes it explicitly).
    return code if code in _SECTION_2F_CODES else "spawn_failed"


def _find_postgres_endpoint(runtime: EnvironmentRuntime) -> RuntimeEndpoint:
    for endpoint in runtime.endpoints.values():
        if endpoint.protocol == "postgres":
            return endpoint
    raise WorldFactoryError(
        f"world {runtime.world_index}: no postgres-protocol endpoint in {sorted(runtime.endpoints)} "
        "-- §2e's no_sql_store rule should make this unreachable"
    )


def _framework_folders(
    job: HarnessJob,
    manifest: EnvironmentBundleV2,
    *,
    source: Path,
    bundle_dir: Path,
    work_directory: Path,
) -> FrameworkFolders:
    # Called outside the `try` around `build`: an exception here would end the run with no
    # terminal event, and all that is at stake is a label.
    try:
        return framework_folders_for(
            job,
            manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=work_directory,
        )
    except Exception as exc:
        logger.warning("framework folders failed: class=%s", type(exc).__name__)
        return FrameworkFolders(source, source, None)


def load_build_output(work_directory: Path) -> dict[str, Any]:
    """`write_build_output` (process_runtime.py) writes `<work_directory>/artifacts/build.json`.
    Read fresh each call — cheap, and the row counts are immutable after baseline freeze, so
    re-reading is simpler than a cache invalidation story for the same modest cost."""
    path = work_directory / "artifacts" / "build.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorldFactoryError(f"build.json unreadable at {path}: {exc}") from exc


# The closed set of degrade reason STRINGS the guest may emit -- C4 v1.3 §2's five members
# (`outbound.DegradeReason`). `port_not_consumable` is deliberately absent (D28: a TERMINAL job
# failure, never a degrade); membership here is what keeps it (and any non-member) out of the
# `parallelism_degraded` channel at the mapper below, before any event is built.
_DEGRADE_REASON_VALUES: frozenset[str] = frozenset(
    member.value for member in ob.DegradeReason
)


def degrade_events_to_emit(
    degrade_events: Sequence[Any], *, requested: int
) -> list[tuple[int, str]]:
    """C4 v1.3 §2 forward transport: map build.json's `degrade_events` ledger
    (`[{reason, from_w, to_w}]`, appended in causal order by Track B's provisioner) to the
    ordered `(effective, reason)` pairs the emitter turns into ONE `parallelism_degraded`
    event each. `effective` is the entry's `to_w`; `requested` is the ATTEMPT CONSTANT the
    caller supplies (never an entry's `from_w`).

    Enforces the guest-side MUSTs (§2/§8) over the WHOLE list BEFORE any emit, so a violation
    never leaves a partial event stream:

    - every `reason` is a `DegradeReason` member -- `port_not_consumable` (D28) and any other
      non-member are REJECTED here, never mis-routed into the degrade channel;
    - AT MOST ONE entry per reason (B-prov's dedup guarantees this; we assert it holds);
    - `effective` (`to_w`) STRICTLY DECREASING across entries in list order;
    - `1 <= effective < requested` for every entry (no `effective: 0` -- W'=0 is a job
      failure, not a degrade; no non-degrade `effective == requested`).

    Raises `ValueError` on any violation or malformed entry; the emitter's guarded block routes
    that to a `log` (never a crash, never a partial/mis-routed emit). An empty list yields an
    empty result (the caller then applies the §2 missing-list legacy-scalar fallback)."""
    seen_reasons: set[str] = set()
    previous_effective: int | None = None
    to_emit: list[tuple[int, str]] = []
    for entry in degrade_events:
        if not isinstance(entry, dict):
            raise ValueError(f"degrade_events entry is not an object: {entry!r}")
        reason = entry.get("reason")
        if reason not in _DEGRADE_REASON_VALUES:
            # covers `port_not_consumable` (D28) AND any unknown string -- the guest enum is in
            # lockstep with Track B's writer (§8), so a non-member is a malformed ledger.
            raise ValueError(
                f"degrade_events entry carries a non-degrade reason {reason!r}; "
                "the closed DegradeReason vocabulary does not list it "
                "(port_not_consumable is a terminal job failure, not a degrade)"
            )
        reason = str(reason)
        if reason in seen_reasons:
            raise ValueError(
                f"degrade_events lists reason {reason!r} more than once "
                "(>1 event per reason per attempt violates the C4 §2 invariant)"
            )
        seen_reasons.add(reason)
        to_w = entry.get("to_w")
        if not isinstance(to_w, int) or isinstance(to_w, bool):
            raise ValueError(
                f"degrade_events entry {reason!r} has a non-int to_w: {to_w!r}"
            )
        if not (1 <= to_w < requested):
            raise ValueError(
                f"degrade_events entry {reason!r} has to_w={to_w} outside "
                f"1 <= effective < requested={requested}"
            )
        if previous_effective is not None and not (to_w < previous_effective):
            raise ValueError(
                f"degrade_events effective not strictly decreasing: "
                f"{previous_effective} -> {to_w} at reason {reason!r}"
            )
        previous_effective = to_w
        to_emit.append((to_w, reason))
    return to_emit


def row_counts_for_capability(
    build_output: dict[str, Any], capability: str
) -> dict[str, int]:
    for store in build_output.get("stores", []):
        if store.get("capability") == capability:
            counts = store.get("row_counts") or {}
            return {str(name): int(count) for name, count in counts.items()}
    raise WorldFactoryError(
        f"build.json has no store entry for capability {capability!r} — the provisioner "
        "guarantees a complete row-count map per store, so this bundle's build output is malformed"
    )


def _composed_from_release(bundle_dir: Path) -> bool:
    """Whether this sealed bundle was composed from environment and suite releases (`releases.compose_bundle`)."""
    try:
        body = json.loads((bundle_dir / BUNDLE_V2_MANIFEST).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    return (body.get("provenance") or {}).get("source_kind") == "release"


class ProcessWorldFactory:
    """Builds a real `HostedWorld` over the runtime's postgres endpoint. `AttachedPostgresStore`
    (not the bare `PostgresStore`) is the correct base here — it takes a raw DSN and never manages
    a container's own lifecycle, matching a hosted world where `ProcessRuntimeProvider` already
    owns the postgres process."""

    def __init__(
        self,
        work_directory: Path,
        bundle_dir: Path | None = None,
        *,
        surface_lookup: Any = None,
    ) -> None:
        from .world.observation import load_observations

        self._work_directory = work_directory
        self._surface_lookup = surface_lookup
        self._observations = load_observations(bundle_dir)
        # A release's scenario code is authored with its environment, so it runs isolated; a
        # submitted agent's runs as it always did.
        self._from_release = bundle_dir is not None and _composed_from_release(
            bundle_dir
        )

    async def create(self, runtime: EnvironmentRuntime, *, rng: random.Random) -> World:
        from .world.observation import http_endpoints

        endpoint = _find_postgres_endpoint(runtime)
        build_output = await asyncio.to_thread(load_build_output, self._work_directory)
        row_counts = row_counts_for_capability(build_output, endpoint.capability)
        # The world's own SQL runs as its role; the harness keeps its own address for a snapshot and a restore.
        store = attached_world_store(endpoint)
        browser, desktop = (
            self._surface_lookup(runtime.world_index)
            if self._surface_lookup is not None
            else (None, None)
        )
        workspace_roots = dict(runtime.metadata.get("workspace_roots", {}))
        if desktop is not None:
            workspace_roots.setdefault("desktop", str(desktop.workspace_dir))
        if browser is not None:
            workspace_roots.setdefault("downloads", str(browser.downloads_dir))
        return await asyncio.to_thread(
            HostedWorld,
            store,
            runtime.world_index,
            rng,
            row_counts,
            workspace_roots=workspace_roots,
            endpoints=http_endpoints(runtime),
            observations=self._observations,
            isolated=self._from_release,
            browser=browser,
            desktop=desktop,
        )


# =================================================================================================
# CallRunner -- the real voice track. Explicit LiveKit jobs and auto-discovered voice contracts
# use it.  Explicit Vapi/Retell jobs remain outside the repository-hosted runner.
# =================================================================================================


class CallRunnerNotWired(RuntimeError):
    """Raised by `NotWiredCallRunner`. `hosted_scheduler._execute` treats any exception out of
    `CallRunner.run` (other than `WorldUnavailable`/`CallAborted`) as `call_failed`
    (`FailureDomain.INFRASTRUCTURE`, retried once) — so a job run with nothing wired here degrades
    every scenario to one retry-then-errored receipt rather than crashing the process."""


class NotWiredCallRunner:
    async def run(
        self,
        scenario: Scenario,
        runtime: EnvironmentRuntime,
        *,
        world: World | None = None,
    ) -> CallOutcome:
        del scenario, runtime, world
        raise CallRunnerNotWired(
            "no CallRunner wired -- the live voice-simulation call runner is a separate track"
        )


_VOICE_CONNECTORS = {"livekit", "vapi", "retell", "phone"}


def _agent_instructions(job: Any, bundle_dir: Path) -> str:
    """What the agent is meant to do, for the judge: its own prompt where the job carries one, and the
    rules read from it."""
    parts: list[str] = []
    config = getattr(getattr(job, "agent", None), "config", None) or {}
    prompt = str(config.get("target_system_prompt") or "").strip()
    if prompt:
        parts.append(prompt)
    try:
        body = json.loads((bundle_dir / "contract.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        body = {}
    if isinstance(body, dict):
        excerpt = str(body.get("system_prompt_excerpt") or "").strip()
        if excerpt and not prompt:
            parts.append(excerpt)
        summary = str(body.get("one_liner") or "").strip()
        rules = [
            str(rule).strip()
            for rule in body.get("hard_constraints") or []
            if str(rule).strip()
        ]
        if summary:
            parts.append(f"Summary: {summary}")
        if rules:
            parts.append("Rules:\n- " + "\n- ".join(rules))
    # The whole text, once: the job's own prompt, the summary and the rules may each hold a URL.
    return _redact("\n\n".join(parts))


def _worker_processes(bundle_dir: Path) -> dict[str, str]:
    """Each declared worker the app serves as its own process, {worker id: process name}, from the sealed contract."""
    workers = _bundle_contract(bundle_dir).get("workers")
    return {
        str(one["id"]): str(one["process"]).strip()
        for one in workers or []
        if isinstance(one, dict)
        and one.get("id")
        and str(one.get("process") or "").strip()
    }


def _bundle_contract_value(bundle_dir: Path, key: str) -> str | None:
    path = bundle_dir / "contract.json"
    if not path.is_file():
        return None
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    value = str(body.get(key) or "").strip().lower()
    return value or None


def _bundle_contract_list(bundle_dir: Path, key: str) -> list[str]:
    path = bundle_dir / "contract.json"
    if not path.is_file():
        return []
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    values = body.get(key) if isinstance(body, dict) else None
    if not isinstance(values, list):
        return []
    return [str(one).strip() for one in values if str(one).strip()]


def _bundle_contract_modality(bundle_dir: Path) -> str | None:
    return _bundle_contract_value(bundle_dir, "modality")


def _default_build_call_runner(
    adapter: "OutboundAdapter", context: CallRunnerContext
) -> CallRunner:
    """The real factory: `NotWiredCallRunner` stays exactly as documented for every connector
    outside the LiveKit-dispatched voice path; a `"livekit"` job gets a real `CallRunnerImpl`,
    whose OWN pre-dial validation (`call_runner._check_config`) is what surfaces an
    incomplete-but-present config as a typed `call_failed`/infrastructure retry --
    `capability_unavailable` stays unreachable from this seam (would require a scheduler edit;
    the contract itself calls it "a follow-up, not shipped with this text")."""
    connector = context.job.agent.connector.lower()
    modality = _bundle_contract_modality(context.bundle_dir)
    if connector == "retell_chat":
        from .chat_worker import IsolatedChatCallRunner

        return IsolatedChatCallRunner(adapter, context)
    if connector in _VOICE_CONNECTORS or (connector == "auto" and modality == "voice"):
        # The understand stage read this off the agent's own instructions, so the contract is the
        # only source. Carried through the process environment because `CallRunnerImpl` is handed a
        # context and a scenario document, neither of which reaches the contract; this is an
        # internal hop, not a knob, and nothing outside sets it.
        declared = _bundle_contract_value(context.bundle_dir, "call_direction")
        call_environ = dict(os.environ)
        if declared:
            call_environ["ALK_CALL_DIRECTION"] = declared
        spoken = _bundle_contract_list(context.bundle_dir, "agent_languages")
        if spoken:
            call_environ["ALK_AGENT_LANGUAGES"] = ",".join(spoken)
        return CallRunnerImpl(adapter, context, environ=call_environ)
    # Surface-driven agents (`hosted_agent` or `cua_endpoint`) run in-process against the
    # leased world's BrowserSession / DesktopSession via `SurfaceAgentCallRunner`.
    surface_needs = _bundle_contract_list(context.bundle_dir, "environment_needs")
    if surface_needs and connector in {"hosted_agent", CUA_ENDPOINT}:
        from .surface_agent import SurfaceAgentCallRunner, build_surface_policy_factory

        return SurfaceAgentCallRunner(
            adapter,
            context,
            policy_factory=build_surface_policy_factory(context),
        )
    # Repository-hosted text targets advertise their concrete HTTP interface in the frozen
    # contract adopted into Bundle V2. Connector-only Vapi/Retell remains on the existing
    # NotWired path and is deliberately not inferred as repository chat.
    if (context.bundle_dir / "contract.json").is_file():
        from .chat_worker import IsolatedChatCallRunner

        return IsolatedChatCallRunner(adapter, context)
    return NotWiredCallRunner()


# =================================================================================================
# Scenario pre-allocation -- a thin client against endpoints.scenarios (outbound-channels.md v1.3
# Authentication: bearer + X-Harness-Fence, `{"result": {...}}` envelope, job-scoped idempotent).
# Previously unowned; owned by this module now.
# =================================================================================================


class ScenarioPreallocationError(RuntimeError):
    def __init__(self, error: ob.ChannelError | None) -> None:
        self.error = error
        super().__init__(
            "scenario pre-allocation failed" if error is None else error.message
        )


_AGENT_FIELD = re.compile(r"(?<!\w)agent(?!\w)")


def _names_agent_field(error: ob.ChannelError | None) -> bool:
    return (
        error is not None
        and error.status_code == 400
        and isinstance(error.message, str)
        and _AGENT_FIELD.search(error.message) is not None
    )


class ScenariosClient:
    """RESOLVED (p13-worker-r2, reports/p13-worker-r2.md CONTRACT NOTES): the Scenario
    Generation Contract (PR #63) documented two paths (`run-tests/provision/` +
    `run-tests/{id}/test-executions/`) and a position-ordered `scenario_ids` response, but the
    platform's actual, live route (futureagi/simulate/views/hosted_harness.py:78-90,
    urls.py:128-132) mints exactly ONE url per attempt -- a DRF detail `@action` with no
    `url_path`, so the router only ever produces `.../scenarios/`, never a `provision/`/`begin/`
    sub-resource. The real dispatch key is a body-level `operation: "provision"|"begin"` field
    (serializers/hosted_harness.py:201-226's `HarnessScenarioOperationSerializer`). This class's
    transport (`_post`) is unchanged -- `provision_path`/`begin_path` are the SAME
    constructor-injectable placeholders as before, now correctly defaulted to an EMPTY suffix (the
    real route needs none) rather than a guessed path segment; `register_with_platform`
    (scenario_source.py) is what adds the `operation` field into each payload before calling
    `.provision()`/`.begin()`, matching this class's existing "operation field in payload" seam
    rather than requiring a change to either method's body. Shares `channel_state` with the other
    three channels (a fence on any one must stop all of them, per outbound.py's own `ChannelState`
    docstring)."""

    def __init__(
        self,
        capabilities: ob.HostedCapabilities,
        transport: ob.Transport | None = None,
        *,
        retry_policy: ob.RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
        channel_state: ob.ChannelState | None = None,
        provision_path: str = "",
        begin_path: str = "",
        offline_control_root: Path | None = None,
        offline_control_timeout_seconds: float = DEFAULT_OFFLINE_CONTROL_TIMEOUT_SECONDS,
    ) -> None:
        self._capabilities = capabilities
        self._transport = transport or ob.RequestsTransport()
        self._retry_policy = retry_policy or ob.RetryPolicy()
        self._sleep = sleep
        self._rng = rng
        self._channel_state = channel_state or ob.ChannelState()
        self._provision_path = provision_path
        self._begin_path = begin_path
        self._offline_control_root = offline_control_root
        if offline_control_timeout_seconds <= 0:
            raise ValueError("offline_control_timeout_seconds must be positive")
        self._offline_control_timeout_seconds = offline_control_timeout_seconds

    def configure_offline_control(self, root: Path) -> None:
        """Enable the sandbox mailbox used when the platform callback is unreachable."""

        self._offline_control_root = root

    def _post_offline(
        self, payload: dict[str, Any], *, deadline: float | None
    ) -> dict[str, Any]:
        root = self._offline_control_root
        if root is None:
            raise ScenarioPreallocationError(
                ob.ChannelError(
                    ob.ChannelOutcome.RETRYABLE,
                    FailureDomain.CONNECTIVITY,
                    "network_error",
                    "transport failure: no response received",
                )
            )
        request_id = uuid.uuid4().hex
        request_path = root / f"{request_id}.request.json"
        response_path = root / f"{request_id}.response.json"
        temporary = root / f".{request_id}.tmp"
        root.mkdir(parents=True, exist_ok=True)
        body = {
            "job_id": self._capabilities.job_id,
            "attempt_id": self._capabilities.attempt_id,
            "attempt_number": self._capabilities.attempt_number,
            "payload": payload,
        }
        temporary.write_text(
            json.dumps(body, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )
        os.chmod(temporary, 0o600)
        os.replace(temporary, request_path)
        expires = (
            deadline
            if deadline is not None
            else time.monotonic() + self._offline_control_timeout_seconds
        )
        while time.monotonic() < expires:
            if response_path.is_file():
                try:
                    response = json.loads(response_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise ScenarioPreallocationError(
                        ob.ChannelError(
                            ob.ChannelOutcome.PERMANENT_ITEM,
                            FailureDomain.PLATFORM_SYNC,
                            "offline_control_response_invalid",
                            str(exc),
                        )
                    ) from exc
                error = response.get("error") if isinstance(response, dict) else None
                if isinstance(error, dict):
                    raise ScenarioPreallocationError(
                        ob.ChannelError(
                            ob.ChannelOutcome.PERMANENT_ITEM,
                            FailureDomain.PLATFORM_SYNC,
                            str(error.get("code") or "offline_control_failed"),
                            str(
                                error.get("message") or "platform rejected the request"
                            ),
                        )
                    )
                result = response.get("result") if isinstance(response, dict) else None
                if isinstance(result, dict):
                    return result
                raise ScenarioPreallocationError(
                    ob.ChannelError(
                        ob.ChannelOutcome.PERMANENT_ITEM,
                        FailureDomain.PLATFORM_SYNC,
                        "offline_control_response_invalid",
                        "mailbox response has no result object",
                    )
                )
            time.sleep(1.0)
        raise ScenarioPreallocationError(
            ob.ChannelError(
                ob.ChannelOutcome.RETRYABLE,
                FailureDomain.CONNECTIVITY,
                "offline_control_timeout",
                "platform did not process the sandbox control request before its deadline",
            )
        )

    def provision(
        self, payload: dict[str, Any], *, deadline: float | None = None
    ) -> dict[str, Any]:
        try:
            return self._post(self._provision_path, payload, deadline=deadline)
        except ScenarioPreallocationError as exc:
            if "agent" not in payload or not _names_agent_field(exc.error):
                raise
            logger.warning(
                "provision refused the agent field: class=%s", type(exc).__name__
            )
        without_agent = {key: value for key, value in payload.items() if key != "agent"}
        return self._post(self._provision_path, without_agent, deadline=deadline)

    def begin(
        self, payload: dict[str, Any], *, deadline: float | None = None
    ) -> dict[str, Any]:
        return self._post(self._begin_path, payload, deadline=deadline)

    def _post(
        self, path_suffix: str, payload: dict[str, Any], *, deadline: float | None
    ) -> dict[str, Any]:
        self._channel_state.check()
        url = f"{self._capabilities.endpoints.scenarios}{path_suffix}"

        def perform(_attempt: int) -> ob.TransportResponse:
            return self._transport.request(
                "POST",
                url,
                headers=self._capabilities.auth_headers(),
                json_body=payload,
            )

        try:
            response, error = ob._perform_with_retry(
                perform,
                retry_policy=self._retry_policy,
                sleep=self._sleep,
                rng=self._rng,
                deadline=deadline,
            )
        except (ob.HostedFencedError, ob.HostedChannelFailedError) as exc:
            self._channel_state.latch(exc)
            raise
        if error is not None or response is None:
            if error is None or error.status_code is None:
                return self._post_offline(payload, deadline=deadline)
            raise ScenarioPreallocationError(error)
        body = response.body if isinstance(response.body, dict) else {}
        result = body.get("result")
        if not isinstance(result, dict):
            raise ScenarioPreallocationError(
                ob.ChannelError(
                    ob.ChannelOutcome.PERMANENT_ITEM,
                    FailureDomain.PLATFORM_SYNC,
                    "scenarios_envelope_invalid",
                    "response body has no {'result': {...}} envelope",
                )
            )
        return result


# =================================================================================================
# OutboundPort adapter -- the real emit pipeline: redact -> capabilities.event_builder() ->
# spool.append -> EventsClient.flush(). Also: baseline_frozen/parallelism_degraded from build.json,
# terminal events (exactly one, last), artifact-before-receipt ordering,
# and RunResult.aborted -> TerminalFailure(infrastructure, running, "world_pool_exhausted").
# =================================================================================================


_TERMINAL_FAILURE_MESSAGE_MAX_CHARS = 4096  # an unbounded `failure.message` can blow
# EVENT_PAYLOAD_MAX_BYTES and hard-reject the WHOLE terminal event; log is the only event type
# that self-truncates. 4KB is ample for a diagnostic message.


# The platform keeps a receipt's `reason` to 500 characters.
_RECEIPT_REASON_MAX_CHARS = 500


def _cap_failure_message(
    message: str, limit: int = _TERMINAL_FAILURE_MESSAGE_MAX_CHARS
) -> str:
    if len(message) <= limit:
        return message
    marker = "…[truncated]"
    return message[: limit - len(marker)] + marker


# guest-side mirror of outbound-channels.md's artifact level table (Channel 3) -- no module
# owns this table yet (the sealer's own version lives at `artifacts.py::seal_artifacts`, scoped to
# the local-SDK path); this hosted upload path needs its own "guest enforces it first" half.
_ARTIFACT_LEVEL_FORBIDDEN_KINDS: dict[ArtifactLevel, frozenset[ob.ArtifactKind]] = {
    ArtifactLevel.METADATA_ONLY: frozenset(
        {
            ob.ArtifactKind.RECORDING_COMBINED,
            ob.ArtifactKind.RECORDING_STEREO,
            ob.ArtifactKind.RECORDING_CUSTOMER,
            ob.ArtifactKind.RECORDING_ASSISTANT,
            ob.ArtifactKind.RECORDING_VIDEO,
            ob.ArtifactKind.VISUAL_TIMELINE,
            ob.ArtifactKind.SCREENSHOT,
            ob.ArtifactKind.CUA_GUARDS,
            ob.ArtifactKind.RLDS_TRAJECTORY,
            ob.ArtifactKind.TRACE,
            ob.ArtifactKind.TOOL_TRACE,
            ob.ArtifactKind.TRANSCRIPT,
            ob.ArtifactKind.WORLD_STATE,
            ob.ArtifactKind.OTHER,
        }
    ),
    ArtifactLevel.TRACES: frozenset(
        {
            ob.ArtifactKind.RECORDING_COMBINED,
            ob.ArtifactKind.RECORDING_STEREO,
            ob.ArtifactKind.RECORDING_CUSTOMER,
            ob.ArtifactKind.RECORDING_ASSISTANT,
            ob.ArtifactKind.RECORDING_VIDEO,
            ob.ArtifactKind.VISUAL_TIMELINE,
            ob.ArtifactKind.SCREENSHOT,
            ob.ArtifactKind.CUA_GUARDS,
            ob.ArtifactKind.RLDS_TRAJECTORY,
            ob.ArtifactKind.OTHER,
        }
    ),
    ArtifactLevel.TRACES_AND_RECORDINGS: frozenset({ob.ArtifactKind.OTHER}),
    ArtifactLevel.FULL: frozenset(),
    # `local-only` is rejected at hosted admission (`local_only_not_hosted`) per the contract --
    # this adapter should never see it for a hosted job; forbid everything as a defensive default.
    ArtifactLevel.LOCAL_ONLY: frozenset(ob.ArtifactKind),
}

# The platform refuses a complete manifest that does not name an acknowledged artifact of each kind.
_MANIFEST_REQUIRED_KINDS = frozenset(
    {ob.ArtifactKind.BUILD, ob.ArtifactKind.RESULT, ob.ArtifactKind.LOG}
)
# Post-terminal best-effort work (pool teardown, process-log uploads) stops this share of the
# flush window before its end, so the final drain and the artifact manifest always get a turn.
_MANIFEST_RESERVE_FRACTION = 0.25


def _coerce_non_negative_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and math.isfinite(value):
        return max(0, int(value))
    return default


def _stringify_preview(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


_SCENARIO_TURN_REQUIRED_KEYS = frozenset(
    {"scenario_key", "turn", "role", "start_ms", "text"}
)


class OutboundAdapter:
    """Implements `hosted_scheduler.OutboundPort` plus the extra surface the entrypoint itself
    needs (`stage_changed`, `baseline_frozen`, `parallelism_degraded`, `upload_artifact`,
    `push_manifest`, `emit_terminal`) — hosted_scheduler.py only names the five methods scenario
    code needs; everything else here is this module's own.

    Fencing (HostedFencedError) is caught INTERNALLY by every method, never re-raised: letting it
    escape into `HostedScheduler._emit()` (which catches bare `Exception` and tries to log through
    the very port that just raised) would silently swallow the fence and let the scheduler keep
    working an attempt that can no longer report anything. `is_fenced` is the flag the entrypoint's
    orchestration (and `cancel_requested`) polls instead.
    """

    def __init__(
        self,
        capabilities: ob.HostedCapabilities,
        *,
        events_spool: ob.OutboundSpool,
        events_client: ob.EventsClient,
        results_client: ob.ResultsClient,
        artifacts_client: ob.ArtifactsClient,
        channel_state: ob.ChannelState,
        extra_secret_values: tuple[str, ...] = (),
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        monotonic_clock: Callable[[], float] = time.monotonic,
        flush_window_seconds: float = ob.FLUSH_WINDOW_SECONDS,
        heartbeat_interval_seconds: float | None = ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
        flush_interval_seconds: float | None = ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS,
        wait_for_tick: Callable[[asyncio.Event, float, asyncio.Event | None], Awaitable[bool]] | None = None,
    ) -> None:
        self._capabilities = capabilities
        self._spool = events_spool
        self._events = events_client
        self._results = results_client
        self._artifacts = artifacts_client
        self._channel_state = channel_state
        self._extra_secret_values = extra_secret_values
        self._clock = clock
        # `event_builder`'s own `extra_secret_values` binding is what lets
        # `build_event_record` redact `log.message`/`world_unhealthy.cause`/
        # `baseline_frozen.baseline_ref`/`terminal.failure.{code,message}` for every event this
        # adapter emits -- binding it here, alongside identity, gives Channel 1 full redaction coverage.
        self._event_builder = capabilities.event_builder(
            extra_secret_values=extra_secret_values
        )
        self._stage_started = False
        self._current_stage = HarnessStage.QUEUED
        self._uploaded_digests: set[str] = set()
        # Uploads the platform did not take, kept (as the offline mirror keeps them) to be tried again before a
        # receipt drops one and before the final manifest: a backend restarted mid-run comes back within a minute.
        self._failed_uploads: dict[str, tuple[bytes, ob.ArtifactKind, str | None]] = {}
        self._upload_retry_backoff: tuple[float, ...] = UPLOAD_RETRY_BACKOFF_SECONDS
        self._offline_artifact_digests: set[str] = set()
        self._manifest_entries: list[dict[str, Any]] = []
        self._terminal_emitted = False
        # §0.6 v1.14 (exit code 4): the terminal record's own spool sequence, and whether the
        # platform ever permanently rejected it by name -- `terminal_undelivered` (below) needs to
        # tell "this specific record landed" apart from "some flush somewhere failed."
        self._terminal_sequence: int | None = None
        self._terminal_rejected = False
        self._scenario_counts: dict[str, int] = {
            "passed": 0,
            "failed": 0,
            "errored": 0,
            "skipped": 0,
        }
        self._fenced_error: Exception | None = None
        self._channel_failed_error: Exception | None = None
        # the 120s flush window (§5.5) -- armed once, at whichever comes first: a cancel
        # signal (`arm_flush_window` called explicitly by `run_job`'s `cancel_requested`) or the
        # terminal event (`emit_terminal` below arms it itself, so no caller can forget).
        self._flush_window_seconds = flush_window_seconds
        self._flush_window_start: float | None = None
        # job.artifacts is only known once job.json is parsed, which happens after this
        # adapter is built (capabilities load, and the "no channel on a capabilities failure"
        # contract, must come first) -- `configure_artifacts` below is called once it's available;
        # this default is never actually exercised in practice, just a safe placeholder shape.
        self._artifacts_policy = HarnessArtifactPolicy()
        # job.metadata's `certification` block, echoed verbatim inside the
        # terminal event (see `set_certification_metadata`): job.json is parsed
        # after this adapter is built, so the provenance echo is wired through
        # the same post-parse hook pattern as `configure_artifacts`.
        self._certification_metadata: dict[str, Any] | None = None
        # `recording_headroom_bytes` stays 0 -- this adapter has no visibility into how many
        # scenarios are still to run (or how large their recordings will be) at construction time,
        # unlike the scheduler; sizing it here would be a guess dressed up as enforcement.
        self._budget_tracker = ob.ArtifactBudgetTracker(
            self._artifacts_policy.max_artifact_bytes
        )
        # `would_admit` (check) and `record` (reserve) must run as one atomic step -- two
        # concurrent scenarios at W>1 racing the same remaining budget could otherwise both pass
        # the check against a snapshot neither has updated yet.
        self._artifact_budget_lock = asyncio.Lock()
        self._monotonic_clock = monotonic_clock
        self._heartbeat_interval_seconds = heartbeat_interval_seconds
        self._flush_interval_seconds = flush_interval_seconds
        self._wait_for_tick_fn = wait_for_tick
        self._emit_lock = RLock()
        self._sync_flush_lock = Lock()
        self._flush_lock = asyncio.Lock()
        self._stop_event: asyncio.Event | None = None
        self._flush_requested: asyncio.Event | None = None
        self._has_periodic_flush_loop = False
        self._background_tasks: list[asyncio.Task[None]] = []
        self._pending_rejected_artifacts: list[bytes] = []
        self._diagnostic_upload_task: asyncio.Task[None] | None = None
        self._diagnostic_cancel_event = ThreadEvent()
        self._in_flight_flush_task: asyncio.Task[None] | None = None
        self._flush_again_after_in_flight = False
        self._suppressed_v14_event_types: set[str] = set()
        self._logged_unknown_v14_types: set[str] = set()
        self._ephemeral_placeholder_sequences: set[int] = set()
        self._active_scenarios: set[str] = set()
        self._completed_scenarios: set[str] = set()
        self._seen_started_scenarios: set[str] = set()
        self._queued_scenarios: set[str] | None = None
        self._planned_scenario_count = 0
        self._redacted_capability_urls: set[str] = set()

    def _persist_offline_json(self, relative_path: Path, value: object) -> None:
        """Mirror outbound records for control-plane recovery when HTTPS is unavailable.

        Daytona may permit the model/provider destinations while denying arbitrary callback
        domains at the organization boundary.  The platform still owns the sandbox, so keeping a
        durable, secret-redacted copy beside the event spool lets its poller replay the exact same
        signed wire records without weakening the outbound contract.
        """

        path = self._spool.root / relative_path
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            body = json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            with temporary.open("wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        except OSError as exc:
            logger.warning(
                "offline outbound mirror failed for %s: %s", relative_path, exc
            )
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def _persist_offline_artifact(
        self,
        *,
        digest: str,
        data: bytes,
        kind: ob.ArtifactKind,
        scenario_key: str | None,
    ) -> None:
        root = self._spool.root / "artifacts"
        body_path = root / f"{digest}.bin"
        temporary = root / f".{digest}.{uuid.uuid4().hex}.tmp"
        try:
            root.mkdir(parents=True, exist_ok=True)
            if not body_path.exists():
                with temporary.open("wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, 0o600)
                os.replace(temporary, body_path)
            self._persist_offline_json(
                Path("artifacts") / f"{digest}.json",
                {
                    "digest": digest,
                    "kind": kind.value,
                    "size": len(data),
                    "content_type": ob._artifact_content_type(kind, data),
                    "scenario_key": scenario_key,
                },
            )
        except OSError as exc:
            logger.warning("offline artifact mirror failed for %s: %s", digest, exc)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    @property
    def is_fenced(self) -> bool:
        return self._fenced_error is not None

    @property
    def terminal_undelivered(self) -> bool:
        """The terminal was spooled (`emit_terminal` succeeded) but never confirmed delivered: the
        platform permanently rejected the terminal item by name, or the spool's watermark never
        reached the terminal's own sequence at all (channel exhaustion, a dead channel, or the
        flush window running out before delivery). Exit 0 would claim a flush that provably never
        happened. Fencing is checked by the caller first and always wins -- once fenced, whether
        the terminal was ALSO undelivered is moot."""
        if self._terminal_sequence is None or self.is_fenced:
            return False
        return (
            self._terminal_rejected or self._spool.watermark() < self._terminal_sequence
        )

    @property
    def scenario_counts(self) -> dict[str, int]:
        return dict(self._scenario_counts)

    def set_certification_metadata(self, certification: dict[str, Any] | None) -> None:
        """Wire the terminal event's `certification` provenance echo. Called once
        after job.json parses with `job.metadata.get("certification")` — None on
        ordinary runs, leaving the terminal payload byte-identical to before."""
        self._certification_metadata = certification

    def configure_artifacts(self, policy: HarnessArtifactPolicy) -> None:
        self._artifacts_policy = policy
        self._budget_tracker = ob.ArtifactBudgetTracker(policy.max_artifact_bytes)

    def arm_flush_window(self) -> None:
        if self._flush_window_start is None:
            self._flush_window_start = self._monotonic_clock()

    def deadline(self) -> float | None:
        if self._flush_window_start is None:
            return None
        return self._flush_window_start + self._flush_window_seconds

    def best_effort_deadline(self) -> float | None:
        """The end of the flush-window share that best-effort work may spend. The remainder is
        reserved for the final drain and the artifact manifest."""
        deadline = self.deadline()
        if deadline is None:
            return None
        return deadline - self._flush_window_seconds * _MANIFEST_RESERVE_FRACTION

    def _acknowledged(self, entry: dict[str, Any]) -> bool:
        return entry["artifact_id"].removeprefix("sha256:") in self._uploaded_digests

    def _sanitize_channel_exception(self, exc: Exception) -> Exception:
        capability_urls = tuple(self._redacted_capability_urls)
        all_secrets = self._extra_secret_values + capability_urls
        if isinstance(
            exc,
            (
                ob.HostedFencedError,
                ob.HostedChannelFailedError,
                ob.HostedAttemptSupersededError,
            ),
        ):
            code = exc.error.code
            message = exc.error.message
            for secret in capability_urls:
                code = code.replace(secret, "[REDACTED]")
                message = message.replace(secret, "[REDACTED]")
            sanitized_code = ob.redact_outbound_text(code, all_secrets)
            sanitized_message = ob.redact_outbound_text(message, all_secrets)
            if sanitized_code != exc.error.code or sanitized_message != exc.error.message:
                return type(exc)(
                    ob.ChannelError(
                        outcome=exc.error.outcome,
                        domain=exc.error.domain,
                        code=sanitized_code,
                        message=sanitized_message,
                        retry_after_seconds=exc.error.retry_after_seconds,
                        status_code=exc.error.status_code,
                    )
                )
        return exc

    def _record_channel_error(self, exc: Exception) -> None:
        sanitized_exc = self._sanitize_channel_exception(exc)
        if isinstance(sanitized_exc, ob.HostedFencedError):
            self._fenced_error = self._fenced_error or sanitized_exc
        else:
            self._channel_failed_error = self._channel_failed_error or sanitized_exc
        capability_urls = tuple(self._redacted_capability_urls)
        rendered = str(sanitized_exc)
        for secret in capability_urls:
            rendered = rendered.replace(secret, "[REDACTED]")
        rendered = ob.redact_outbound_text(
            rendered, self._extra_secret_values + capability_urls
        )
        logger.error("outbound channel latched: %s", rendered)

    def _guarded(self, fn: Callable[[], Any]) -> Any:
        """Runs one outbound client call. Catches `HostedFencedError`/`HostedChannelFailedError`
        so neither escapes as an ordinary exception (see class docstring)."""
        try:
            self._channel_state.check()
        except (
            ob.HostedFencedError,
            ob.HostedChannelFailedError,
            ob.HostedAttemptSupersededError,
        ) as exc:
            self._record_channel_error(exc)
            return None
        try:
            return fn()
        except (ob.HostedFencedError, ob.HostedChannelFailedError) as exc:
            if isinstance(exc, ob.HostedFencedError):
                self._spool.clear_ephemeral()
            sanitized_exc = self._sanitize_channel_exception(exc)
            assert isinstance(
                sanitized_exc, (ob.HostedFencedError, ob.HostedChannelFailedError)
            )
            self._channel_state.latch(sanitized_exc)
            self._record_channel_error(sanitized_exc)
            return None

    # -- events -------------------------------------------------------------------------------

    def set_planned_scenario_count(self, count: int) -> None:
        self._planned_scenario_count = max(0, int(count))

    def set_queued_scenarios(self, scenario_keys: Iterable[str]) -> None:
        self._queued_scenarios = {
            key
            for key in scenario_keys
            if key
            and key not in self._active_scenarios
            and key not in self._completed_scenarios
        }
        self._planned_scenario_count = len(self._queued_scenarios)

    def heartbeat_snapshot(self) -> tuple[list[str], int]:
        if self._queued_scenarios is not None:
            queued = len(self._queued_scenarios)
        else:
            queued = max(
                0, self._planned_scenario_count - len(self._seen_started_scenarios)
            )
        return sorted(self._active_scenarios), queued

    def _should_stop_loops(self) -> bool:
        return (
            self._terminal_emitted
            or self.is_fenced
            or self._channel_failed_error is not None
            or (self._stop_event is not None and self._stop_event.is_set())
        )

    async def _wait_for_delay(
        self,
        stop_event: asyncio.Event,
        delay: float,
        wake_event: asyncio.Event | None = None,
    ) -> bool:
        if self._wait_for_tick_fn is not None:
            return await self._wait_for_tick_fn(stop_event, delay, wake_event)
        if stop_event.is_set():
            return True
        if wake_event is not None and wake_event.is_set():
            return False
        if delay <= 0:
            return False
        if wake_event is None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
                return True
            except asyncio.TimeoutError:
                return False
        stop_task = asyncio.create_task(stop_event.wait())
        wake_task = asyncio.create_task(wake_event.wait())
        try:
            await asyncio.wait(
                (stop_task, wake_task),
                timeout=delay,
                return_when=asyncio.FIRST_COMPLETED,
            )
            return stop_event.is_set()
        finally:
            for task in (stop_task, wake_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, wake_task, return_exceptions=True)

    async def _acquire_flush_lock(self, deadline: float | None) -> bool:
        if deadline is None:
            await self._flush_lock.acquire()
            return True
        remaining = deadline - self._monotonic_clock()
        if remaining <= 0:
            return False
        if not self._flush_lock.locked():
            await self._flush_lock.acquire()
            return True
        acquire_task = asyncio.create_task(self._flush_lock.acquire())
        wait_stop = asyncio.Event()
        timer_task = asyncio.create_task(self._wait_for_delay(wait_stop, remaining))
        acquired = False
        try:
            done, _pending = await asyncio.wait(
                (acquire_task, timer_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if acquire_task in done and not acquire_task.cancelled():
                acquire_task.result()
                acquired = True
                return True
            return False
        finally:
            wait_stop.set()
            for task in (acquire_task, timer_task):
                if not task.done():
                    task.cancel()
            results = await asyncio.gather(
                acquire_task, timer_task, return_exceptions=True
            )
            if not acquired and results[0] is True:
                self._flush_lock.release()

    def start_background_loops(self) -> None:
        if self._background_tasks:
            return
        self._stop_event = asyncio.Event()
        self._flush_requested = asyncio.Event()
        self._diagnostic_cancel_event.clear()
        self._has_periodic_flush_loop = (
            self._flush_interval_seconds is not None
            and self._flush_interval_seconds > 0
        )
        if (
            self._heartbeat_interval_seconds is not None
            and self._heartbeat_interval_seconds > 0
        ):
            self._background_tasks.append(
                asyncio.create_task(
                    self._heartbeat_loop(),
                    name="alk-outbound-heartbeat",
                )
            )
        if self._has_periodic_flush_loop:
            self._background_tasks.append(
                asyncio.create_task(
                    self._periodic_flush_loop(),
                    name="alk-outbound-periodic-flush",
                )
            )

    def _ensure_diagnostic_upload_task(self) -> None:
        if self._should_stop_loops() or self._diagnostic_cancel_event.is_set():
            return
        if (
            self._diagnostic_upload_task is not None
            and not self._diagnostic_upload_task.done()
        ):
            return
        self._diagnostic_upload_task = asyncio.create_task(
            self._drain_pending_rejected_artifacts_background(),
            name="alk-outbound-diagnostics",
        )

    def _diagnostic_upload_deadline(self) -> float:
        live_deadline = self._live_flush_deadline()
        best_effort = self.best_effort_deadline()
        if best_effort is not None:
            return min(live_deadline, best_effort)
        return live_deadline

    async def _drain_pending_rejected_artifacts_background(self) -> None:
        while (
            self._pending_rejected_artifacts
            and not self._should_stop_loops()
            and not self._diagnostic_cancel_event.is_set()
        ):
            body = self._pending_rejected_artifacts.pop(0)
            digest = hashlib.sha256(body).hexdigest()
            try:
                await self.upload_artifact(
                    body,
                    kind=ob.ArtifactKind.LOG,
                    deadline=self._diagnostic_upload_deadline(),
                    cancel_event=self._diagnostic_cancel_event,
                )
            except asyncio.CancelledError:
                if digest not in self._uploaded_digests:
                    self._pending_rejected_artifacts.insert(0, body)
                raise
            except Exception:
                logger.warning(
                    "outbound rejected-event diagnostic upload failed",
                    exc_info=True,
                )
            else:
                if (
                    self._diagnostic_cancel_event.is_set()
                    and digest not in self._uploaded_digests
                ):
                    self._pending_rejected_artifacts.insert(0, body)
                    break

    async def flush_pending_rejected_artifacts(
        self, *, deadline: float | None = None
    ) -> None:
        while self._pending_rejected_artifacts and not self.is_fenced:
            if deadline is not None and self._monotonic_clock() >= deadline:
                break
            body = self._pending_rejected_artifacts.pop(0)
            digest = hashlib.sha256(body).hexdigest()
            if digest in self._uploaded_digests:
                self._failed_uploads.pop(digest, None)
                continue
            await self.upload_artifact(
                body,
                kind=ob.ArtifactKind.LOG,
                deadline=deadline,
            )

    async def stop_background_loops(self, *, grace_seconds: float = 2.0) -> None:
        tasks = list(self._background_tasks)
        self._background_tasks.clear()
        in_flight_flush = self._in_flight_flush_task
        self._in_flight_flush_task = None
        if in_flight_flush is not None:
            tasks.append(in_flight_flush)
        diagnostic_task = self._diagnostic_upload_task
        self._diagnostic_upload_task = None
        if diagnostic_task is not None:
            tasks.append(diagnostic_task)
        self._has_periodic_flush_loop = False
        self._diagnostic_cancel_event.set()
        if self._stop_event is not None:
            self._stop_event.set()
        if not tasks:
            return
        done, pending = await asyncio.wait(tasks, timeout=grace_seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            if not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    logger.warning(
                        "outbound background task %s ended with error: %r",
                        task.get_name(),
                        exc,
                    )

    def _tick_deadline(self, budget_seconds: float) -> float:
        tick_deadline = self._monotonic_clock() + max(budget_seconds, 0.05)
        flush_window_deadline = self.deadline()
        if flush_window_deadline is not None:
            return min(tick_deadline, flush_window_deadline)
        return tick_deadline

    def _live_flush_deadline(self) -> float:
        budget = (
            self._flush_interval_seconds
            if self._flush_interval_seconds is not None
            and self._flush_interval_seconds > 0
            else ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS
        )
        return self._tick_deadline(
            max(budget, ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS)
        )

    def _live_request_timeout_floor(self) -> float | None:
        if self._terminal_emitted:
            return None
        flush_window_deadline = self.deadline()
        if flush_window_deadline is not None:
            remaining = flush_window_deadline - self._monotonic_clock()
            return max(0.001, min(ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS, remaining))
        return ob.LIVE_FLUSH_HTTP_TIMEOUT_FLOOR_SECONDS

    def _resolve_flush_deadline(self, deadline: float | None) -> float | None:
        if deadline is not None:
            return deadline
        if self._terminal_emitted:
            return self.deadline()
        return self._live_flush_deadline()

    async def _heartbeat_loop(self) -> None:
        assert self._heartbeat_interval_seconds is not None
        assert self._stop_event is not None
        interval = self._heartbeat_interval_seconds
        next_tick = self._monotonic_clock() + interval
        while not self._should_stop_loops():
            delay = max(0.0, next_tick - self._monotonic_clock())
            if delay > 0:
                stopped = await self._wait_for_delay(self._stop_event, delay)
                if stopped or self._should_stop_loops():
                    break
            now = self._monotonic_clock()
            if now < next_tick:
                continue
            while next_tick <= now:
                next_tick += interval
            try:
                if self._has_periodic_flush_loop and self._flush_requested is not None:
                    # Decouple heartbeat emission from slow HTTP delivery: spool on exact
                    # monotonic cadence and wake the periodic flusher immediately.
                    active, queued = self.heartbeat_snapshot()
                    sequence = await self._aemit_event(
                        stage=None,
                        type_=ob.OutboundEventType.HEARTBEAT,
                        payload={"active": active, "queued": queued},
                    )
                    if sequence is not None:
                        self._flush_requested.set()
                else:
                    flush_deadline = next_tick
                    window_deadline = self.deadline()
                    if window_deadline is not None:
                        flush_deadline = min(flush_deadline, window_deadline)
                    await self.heartbeat(deadline=flush_deadline)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("outbound heartbeat tick failed", exc_info=True)

    async def _periodic_flush_loop(self) -> None:
        assert self._flush_interval_seconds is not None
        assert self._stop_event is not None
        assert self._flush_requested is not None
        interval = self._flush_interval_seconds
        next_tick = self._monotonic_clock() + interval
        while not self._should_stop_loops():
            woke_by_request = self._flush_requested.is_set()
            if woke_by_request:
                self._flush_requested.clear()
            else:
                delay = max(0.0, next_tick - self._monotonic_clock())
                if delay > 0:
                    stopped = await self._wait_for_delay(
                        self._stop_event, delay, wake_event=self._flush_requested
                    )
                    if stopped or self._should_stop_loops():
                        break
                woke_by_request = self._flush_requested.is_set()
                if woke_by_request:
                    self._flush_requested.clear()
            now = self._monotonic_clock()
            due_by_timer = now >= next_tick
            if due_by_timer:
                while next_tick <= now:
                    next_tick += interval
            if not woke_by_request and not due_by_timer:
                continue
            if (
                self._in_flight_flush_task is not None
                and not self._in_flight_flush_task.done()
            ) or self._flush_lock.locked():
                self._flush_again_after_in_flight = True
                continue
            if self._spool.next_sequence - 1 <= self._spool.watermark():
                continue
            self._flush_again_after_in_flight = False
            self._in_flight_flush_task = asyncio.create_task(
                self._run_periodic_flush_once(),
                name="alk-outbound-periodic-flush-inflight",
            )

    async def _run_periodic_flush_once(self) -> None:
        try:
            await self._flush_pending_once(
                deadline=self._live_flush_deadline(),
                request_timeout_floor=self._live_request_timeout_floor(),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("outbound periodic flush tick failed", exc_info=True)
        finally:
            if (
                not self._should_stop_loops()
                and self._flush_requested is not None
                and self._flush_again_after_in_flight
                and self._spool.next_sequence - 1 > self._spool.watermark()
            ):
                self._flush_again_after_in_flight = False
                self._flush_requested.set()

    async def _flush_through_sequence(
        self,
        target_sequence: int,
        *,
        deadline: float | None = None,
        request_timeout_floor: float | None = None,
    ) -> None:
        effective_deadline = self._resolve_flush_deadline(deadline)
        effective_floor = (
            request_timeout_floor
            if request_timeout_floor is not None
            else (self._live_request_timeout_floor() if deadline is None else None)
        )
        while not self.is_fenced and self._channel_failed_error is None:
            before = self._spool.watermark()
            if before >= target_sequence or not self._spool.pending_since_watermark():
                break
            if (
                effective_deadline is not None
                and self._monotonic_clock() >= effective_deadline
            ):
                break
            await self.aflush_events(
                deadline=effective_deadline,
                request_timeout_floor=effective_floor,
            )
            if self.is_fenced or self._channel_failed_error is not None:
                break
            if self._spool.watermark() == before:
                break

    async def _flush_pending_once(
        self,
        *,
        deadline: float | None = None,
        request_timeout_floor: float | None = None,
    ) -> None:
        target_sequence = self._spool.next_sequence - 1
        effective_deadline = self.deadline() if deadline is None else deadline
        if target_sequence <= self._spool.watermark():
            return
        await self._flush_through_sequence(
            target_sequence,
            deadline=effective_deadline,
            request_timeout_floor=request_timeout_floor,
        )

    def _emit_event(
        self,
        *,
        stage: HarnessStage | None,
        type_: ob.OutboundEventType,
        payload: dict[str, Any],
    ) -> int | None:
        with self._emit_lock:
            if self.is_fenced:
                return None  # "stop emitting" -- no event of any type once fenced.
            if type_.value in self._suppressed_v14_event_types:
                return None
            resolved_stage = self._current_stage if stage is None else stage
            if self._terminal_emitted:
                # `_bounded_close()` runs after the terminal is spooled -- an in-flight reconcile
                # inside it can still call back into world_unhealthy/log. v1.3's "terminal ... exactly
                # one, last emitted" is a hard invariant: anything after it is dropped locally, not
                # spooled, rather than silently landing after the event the platform already finalized on.
                # This also drops the rejected-event error log for anything the platform rejects on the
                # SAME flush that carries the terminal -- diagnostic-quality only, since the rejected
                # bytes are still recoverable as a `log`-kind artifact.
                logger.warning(
                    "outbound event dropped after terminal: type=%s stage=%s",
                    type_.value,
                    resolved_stage.value,
                )
                return None
            event_id = f"event_{uuid.uuid4().hex}"
            record = self._event_builder(
                event_id=event_id,
                emitted_at=self._clock(),
                stage=resolved_stage,
                type=type_,
                payload=payload,
            )
            if type_ is ob.OutboundEventType.CALL_MONITOR:
                raw_listen_url = payload.get("listen_url")
                if isinstance(raw_listen_url, str) and raw_listen_url:
                    self._redacted_capability_urls.add(raw_listen_url)
                spooled = self._spool.append_ephemeral(record)
                if spooled.sequence is not None:
                    self._ephemeral_placeholder_sequences.add(spooled.sequence)
            else:
                spooled = self._spool.append(record)
            if type_ is ob.OutboundEventType.TERMINAL:
                self._terminal_sequence = spooled.sequence
                self._terminal_emitted = True
            if stage is not None:
                self._current_stage = stage
            return spooled.sequence

    async def _aemit_event(
        self,
        *,
        stage: HarnessStage | None,
        type_: ob.OutboundEventType,
        payload: dict[str, Any],
    ) -> int | None:
        # the spool append fsyncs the file AND its directory -- routed off the event loop so
        # it never stalls every other concurrently-running scenario at W>1.
        return await asyncio.to_thread(
            self._emit_event, stage=stage, type_=type_, payload=payload
        )

    async def emit_event(
        self,
        *,
        type_: ob.OutboundEventType,
        payload: dict[str, Any],
        stage: HarnessStage | None = None,
        flush: bool | None = None,
        deadline: float | None = None,
    ) -> None:
        sequence = await self._aemit_event(stage=stage, type_=type_, payload=payload)
        should_flush = (
            flush if flush is not None else type_ in ob.IMMEDIATE_FLUSH_EVENT_TYPES
        )
        if sequence is not None and should_flush:
            await self._flush_through_sequence(sequence, deadline=deadline)

    async def heartbeat(self, *, deadline: float | None = None) -> None:
        if self._should_stop_loops():
            return
        active, queued = self.heartbeat_snapshot()
        await self.emit_event(
            type_=ob.OutboundEventType.HEARTBEAT,
            payload={"active": active, "queued": queued},
            deadline=deadline,
        )

    def stage_changed(self, to: HarnessStage) -> None:
        with self._emit_lock:
            frm = self._current_stage.value if self._stage_started else None
            self._stage_started = True
            observability.stage(to.value)
            self._emit_event(
                stage=to,
                type_=ob.OutboundEventType.STAGE_CHANGED,
                payload={"from": frm, "to": to.value},
            )

    def baseline_frozen(self, *, inputs_digest: str, baseline_ref: str) -> None:
        self._emit_event(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            type_=ob.OutboundEventType.BASELINE_FROZEN,
            payload={"inputs_digest": inputs_digest, "baseline_ref": baseline_ref},
        )

    def parallelism_degraded(
        self, *, requested: int, effective: int, reason: str
    ) -> None:
        self._emit_event(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            type_=ob.OutboundEventType.PARALLELISM_DEGRADED,
            payload={"requested": requested, "effective": effective, "reason": reason},
        )

    def flush_events(
        self,
        *,
        deadline: float | None = None,
        request_timeout_floor: float | None = None,
    ) -> ob.EventsFlushResult | None:
        effective_deadline = self._resolve_flush_deadline(deadline)
        effective_floor = (
            request_timeout_floor
            if request_timeout_floor is not None
            else (self._live_request_timeout_floor() if deadline is None else None)
        )
        if effective_deadline is None:
            acquired = self._sync_flush_lock.acquire()
        else:
            remaining = effective_deadline - self._monotonic_clock()
            if remaining <= 0:
                return None
            acquired = self._sync_flush_lock.acquire(timeout=remaining)
        if not acquired:
            return None
        try:
            if (
                effective_deadline is not None
                and self._monotonic_clock() >= effective_deadline
            ):
                return None
            return self._guarded(
                lambda: self._events.flush(
                    deadline=effective_deadline,
                    request_timeout_floor=effective_floor,
                )
            )
        finally:
            self._sync_flush_lock.release()

    async def aflush_events(
        self,
        *,
        deadline: float | None = None,
        request_timeout_floor: float | None = None,
    ) -> None:
        effective_deadline = self._resolve_flush_deadline(deadline)
        effective_floor = (
            request_timeout_floor
            if request_timeout_floor is not None
            else (self._live_request_timeout_floor() if deadline is None else None)
        )
        if not await self._acquire_flush_lock(effective_deadline):
            return
        try:
            result = await asyncio.to_thread(
                self.flush_events,
                deadline=effective_deadline,
                request_timeout_floor=effective_floor,
            )
        finally:
            self._flush_lock.release()
        if (
            self._flush_again_after_in_flight
            and not self._should_stop_loops()
            and self._flush_requested is not None
            and self._spool.next_sequence - 1 > self._spool.watermark()
        ):
            self._flush_again_after_in_flight = False
            self._flush_requested.set()
        if self._should_stop_loops() and self._stop_event is not None:
            self._stop_event.set()
        # a rejected event's own payload never reaches the platform any other way -- surface
        # it via a `log` event (error) and keep the bytes recoverable as a `log`-kind artifact,
        # keyed off `dropped_records` (captured before the spool physically drops them).
        if result is None:
            return
        if result.error is not None:
            capability_urls = tuple(self._redacted_capability_urls)
            error_code = result.error.code
            error_message = result.error.message
            for secret in capability_urls:
                error_code = error_code.replace(secret, "[REDACTED]")
                error_message = error_message.replace(secret, "[REDACTED]")
            all_secrets = self._extra_secret_values + capability_urls
            logger.warning(
                "outbound events flush failed: code=%s status=%s message=%s",
                ob.redact_outbound_text(error_code, all_secrets),
                result.error.status_code,
                ob.redact_outbound_text(error_message, all_secrets),
            )
            return
        if not result.rejected:
            if (
                self._ephemeral_placeholder_sequences
                and result.acked_through_sequence is not None
            ):
                acked = result.acked_through_sequence
                self._ephemeral_placeholder_sequences = {
                    seq for seq in self._ephemeral_placeholder_sequences if seq > acked
                }
            return
        if self._terminal_sequence is not None and any(
            entry.get("sequence") == self._terminal_sequence
            for entry in result.rejected
        ):
            # A permanent-item rejection is never retried -- the spool physically drops the record,
            # so no later flush can ever redeliver it.
            self._terminal_rejected = True
        dropped_by_sequence = {
            record.sequence: record for record in result.dropped_records
        }
        for entry in result.rejected:
            sequence = entry.get("sequence")
            record = dropped_by_sequence.get(sequence)
            sanitized_body: bytes | None = None
            redacted_secrets: tuple[str, ...] = ()
            record_type: str | None = None
            if record is not None:
                try:
                    decoded_record = record.decode()
                    if isinstance(decoded_record, dict) and isinstance(
                        decoded_record.get("type"), str
                    ):
                        record_type = decoded_record["type"]
                except ValueError:
                    pass
                sanitized_body, redacted_secrets = ob.sanitize_rejected_event_record(
                    record.body
                )
            rejection_code = str(entry.get("code") or "unknown")
            rejection_message_raw = str(entry.get("message") or "")
            if (
                isinstance(sequence, int)
                and sequence in self._ephemeral_placeholder_sequences
                and record_type == ob.OutboundEventType.HEARTBEAT.value
                and rejection_code.strip().lower()
                in {"event_id_conflict", "event_sequence_conflict"}
            ):
                self._ephemeral_placeholder_sequences.discard(sequence)
                logger.debug(
                    "benign conflict on cleared call_monitor placeholder sequence=%s code=%s",
                    sequence,
                    rejection_code,
                )
                continue
            is_unknown_v14 = (
                record_type in ob._BEST_EFFORT_V14_TYPE_VALUES
                and (
                    rejection_code.strip().lower() == "event_type_unknown"
                    or rejection_code.strip().lower().startswith(
                        ("event_type_unknown:", "event_type_unknown ", "event_type_unknown(")
                    )
                    or "event_type_unknown" in rejection_message_raw.lower()
                )
            )
            if is_unknown_v14 and record_type is not None:
                self._suppressed_v14_event_types.add(record_type)
                if record_type in self._logged_unknown_v14_types:
                    continue
                self._logged_unknown_v14_types.add(record_type)
            rejection_message = (
                f"event sequence={sequence} rejected by the platform: "
                f"{rejection_code}: {rejection_message_raw}"
            )
            all_redacted = redacted_secrets + tuple(self._redacted_capability_urls)
            for secret in all_redacted:
                rejection_message = rejection_message.replace(secret, "[REDACTED]")
            rejection_message = ob.redact_outbound_text(
                rejection_message, self._extra_secret_values + all_redacted
            )
            await self.log(
                level="error",
                message=rejection_message,
            )
            if is_unknown_v14:
                continue
            if sanitized_body is not None:
                if self._background_tasks:
                    # Keep diagnostic artifact uploads off the periodic event-delivery
                    # critical path so a slow artifact endpoint cannot delay turns/heartbeats.
                    self._pending_rejected_artifacts.append(sanitized_body)
                    self._ensure_diagnostic_upload_task()
                else:
                    await self.upload_artifact(
                        sanitized_body,
                        kind=ob.ArtifactKind.LOG,
                        deadline=effective_deadline,
                    )
        if (
            self._ephemeral_placeholder_sequences
            and result.acked_through_sequence is not None
        ):
            acked = result.acked_through_sequence
            self._ephemeral_placeholder_sequences = {
                seq for seq in self._ephemeral_placeholder_sequences if seq > acked
            }

    # -- OutboundPort (hosted_scheduler.py) ----------------------------------------------------

    async def scenario_started(
        self, *, scenario_key: str, world_index: int, scenario_attempt: int
    ) -> None:
        self._active_scenarios.add(scenario_key)
        self._seen_started_scenarios.add(scenario_key)
        if self._queued_scenarios is not None:
            self._queued_scenarios.discard(scenario_key)
        sequence = await self._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.SCENARIO_STARTED,
            payload={
                "scenario_key": scenario_key,
                "world_index": world_index,
                "scenario_attempt": scenario_attempt,
            },
        )
        # Sent as the call starts, not with its receipt: the platform shows the call under way, and a stop's seal
        # wait knows it is in flight.
        if sequence is not None:
            await self._flush_through_sequence(sequence)

    async def scenario_grading(self, *, scenario_key: str) -> None:
        self._spool.clear_ephemeral_for_scenario(scenario_key)
        sequence = await self._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.SCENARIO_GRADING,
            payload={"scenario_key": scenario_key},
        )
        if sequence is not None:
            await self._flush_through_sequence(sequence)

    async def call_connected(self, *, scenario_key: str, provider_call_id: str) -> None:
        sequence = await self._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.CALL_CONNECTED,
            payload={
                "scenario_key": scenario_key,
                "provider_call_id": provider_call_id,
            },
        )
        # Sent while the call is live: a stop checks this call with its provider by id.
        if sequence is not None:
            await self._flush_through_sequence(sequence)

    async def call_monitor(
        self,
        *,
        scenario_key: str,
        provider: str | ob.CallMonitorProvider,
        listen_url: str | None = None,
        room_name: str | None = None,
        livekit_url: str | None = None,
        expires_at: str | None = None,
    ) -> None:
        provider_value = (
            provider.value if isinstance(provider, ob.CallMonitorProvider) else provider
        )
        if provider_value == ob.CallMonitorProvider.LIVEKIT.value:
            payload: dict[str, Any] = {
                "scenario_key": scenario_key,
                "provider": provider_value,
                "room_name": room_name,
                "livekit_url": livekit_url,
                "expires_at": expires_at,
            }
        else:
            payload = {
                "scenario_key": scenario_key,
                "provider": provider_value,
                "listen_url": listen_url,
                "expires_at": expires_at,
            }
        sequence = await self._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.CALL_MONITOR,
            payload=payload,
        )
        if sequence is not None:
            await self._flush_through_sequence(sequence)

    def _prepare_scenario_turn_payload(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Normalize, mask declared secrets on uncut fields, and bound sizes before regex redaction.

        Exact-match redaction runs first on the full uncut strings so declared secrets of arbitrary
        length straddling contract cut boundaries can never leak a prefix; bounding afterwards
        keeps built-in regex redaction fast while preserving headroom past the final contract caps.
        """
        if not isinstance(payload, Mapping):
            raise TypeError("scenario_turn payload must be a mapping")
        missing = _SCENARIO_TURN_REQUIRED_KEYS.difference(payload.keys())
        if missing:
            raise ValueError(
                f"scenario_turn missing required keys: {', '.join(sorted(missing))}"
            )
        clean_scenario_key = str(payload.get("scenario_key") or "").strip()
        if not clean_scenario_key:
            raise ValueError("scenario_turn requires a non-empty scenario_key")

        secrets = tuple(
            secret
            for secret in self._extra_secret_values
            if len(secret) >= ob._SHORTEST_REDACTABLE_SECRET
        )
        was_truncated = bool(payload.get("truncated", False))

        def scrub_and_bound(value: str, bound: int, *, track_truncation: bool) -> str:
            nonlocal was_truncated
            cleaned = value
            for secret in secrets:
                cleaned = cleaned.replace(secret, "***")
            if len(cleaned) > bound:
                cleaned = cleaned[:bound]
                if track_truncation:
                    was_truncated = True
            return cleaned

        raw_role = payload.get("role")
        role_text = (
            raw_role.value
            if isinstance(raw_role, ob.ScenarioTurnRole)
            else str(raw_role or "").strip().lower()
        )
        try:
            resolved_role = ob.ScenarioTurnRole(role_text).value
        except ValueError:
            resolved_role = ob.ScenarioTurnRole.AGENT.value

        resolved_turn = _coerce_non_negative_int(payload.get("turn", 0))
        resolved_start_ms = _coerce_non_negative_int(payload.get("start_ms", 0))
        raw_end_ms = payload.get("end_ms")
        resolved_end_ms = (
            None
            if raw_end_ms is None
            else max(
                resolved_start_ms,
                _coerce_non_negative_int(raw_end_ms, default=resolved_start_ms),
            )
        )

        text_bound = ob.SCENARIO_TURN_TEXT_MAX_CHARS + 512
        participant_bound = ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS + 256
        preview_bound = ob.SCENARIO_TURN_TOOL_PREVIEW_MAX_CHARS + 256

        raw_text = payload.get("text")
        text = scrub_and_bound(
            "" if raw_text is None else str(raw_text),
            text_bound,
            track_truncation=True,
        )
        raw_participant = payload.get("participant")
        participant = scrub_and_bound(
            "" if raw_participant is None else str(raw_participant),
            participant_bound,
            track_truncation=False,
        )

        raw_tool_calls = payload.get("tool_calls")
        tool_calls_seq = (
            raw_tool_calls
            if isinstance(raw_tool_calls, Sequence)
            and not isinstance(raw_tool_calls, (str, bytes))
            else ()
        )
        if len(tool_calls_seq) > ob.SCENARIO_TURN_MAX_TOOL_CALLS:
            was_truncated = True
        normalized_tool_calls: list[dict[str, Any]] = []
        for index, raw_call in enumerate(
            tool_calls_seq[: ob.SCENARIO_TURN_MAX_TOOL_CALLS], start=1
        ):
            if not isinstance(raw_call, Mapping):
                continue
            cleaned_id = scrub_and_bound(
                str(raw_call.get("id") or ""),
                ob.SCENARIO_TURN_TOOL_ID_MAX_CHARS + 256,
                track_truncation=True,
            )
            redacted_id = ob.redact_outbound_text(
                cleaned_id, self._extra_secret_values
            ).strip()
            if len(redacted_id) > ob.SCENARIO_TURN_TOOL_ID_MAX_CHARS:
                was_truncated = True
            tool_id = (
                redacted_id[: ob.SCENARIO_TURN_TOOL_ID_MAX_CHARS] or f"tool-{index}"
            )
            cleaned_name = scrub_and_bound(
                str(raw_call.get("name") or ""),
                ob.SCENARIO_TURN_TOOL_NAME_MAX_CHARS + 256,
                track_truncation=True,
            )
            redacted_name = ob.redact_outbound_text(
                cleaned_name, self._extra_secret_values
            ).strip()
            if len(redacted_name) > ob.SCENARIO_TURN_TOOL_NAME_MAX_CHARS:
                was_truncated = True
            tool_name = (
                redacted_name[: ob.SCENARIO_TURN_TOOL_NAME_MAX_CHARS] or "unknown_tool"
            )
            raw_status = raw_call.get("status")
            status_text = (
                raw_status.value
                if isinstance(raw_status, ob.ScenarioTurnToolCallStatus)
                else str(raw_status or "").strip().lower()
            )
            try:
                resolved_status = ob.ScenarioTurnToolCallStatus(status_text).value
            except ValueError:
                resolved_status = ob.ScenarioTurnToolCallStatus.OK.value
            raw_latency = raw_call.get("latency_ms")
            latency_ms = (
                None if raw_latency is None else _coerce_non_negative_int(raw_latency)
            )
            normalized_tool_calls.append(
                {
                    "id": tool_id,
                    "name": tool_name,
                    "status": resolved_status,
                    "latency_ms": latency_ms,
                    "args_preview": scrub_and_bound(
                        _stringify_preview(raw_call.get("args_preview")),
                        preview_bound,
                        track_truncation=True,
                    ),
                    "result_preview": scrub_and_bound(
                        _stringify_preview(raw_call.get("result_preview")),
                        preview_bound,
                        track_truncation=True,
                    ),
                }
            )

        normalized_handoff: dict[str, str] | None = None
        raw_handoff = payload.get("handoff")
        if isinstance(raw_handoff, Mapping):
            cleaned_from = scrub_and_bound(
                str(raw_handoff.get("from") or ""),
                participant_bound,
                track_truncation=True,
            )
            redacted_from = ob.redact_outbound_text(
                cleaned_from, self._extra_secret_values
            ).strip()
            if len(redacted_from) > ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS:
                was_truncated = True
            from_participant = redacted_from[: ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS]
            cleaned_to = scrub_and_bound(
                str(raw_handoff.get("to") or ""),
                participant_bound,
                track_truncation=True,
            )
            redacted_to = ob.redact_outbound_text(
                cleaned_to, self._extra_secret_values
            ).strip()
            if len(redacted_to) > ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS:
                was_truncated = True
            to_participant = redacted_to[: ob.SCENARIO_TURN_PARTICIPANT_MAX_CHARS]
            if from_participant and to_participant:
                normalized_handoff = {
                    "from": from_participant,
                    "to": to_participant,
                }

        return {
            "scenario_key": clean_scenario_key[:255],
            "turn": resolved_turn,
            "role": resolved_role,
            "participant": participant,
            "start_ms": resolved_start_ms,
            "end_ms": resolved_end_ms,
            "text": text,
            "truncated": was_truncated,
            "interrupted": bool(payload.get("interrupted", False)),
            "tool_calls": normalized_tool_calls,
            "handoff": normalized_handoff,
        }

    async def scenario_turn(self, payload: Mapping[str, Any]) -> None:
        """Spool a per-turn `scenario_turn` event for periodic (<= 2 s) batched flush.

        Strictly best-effort: telemetry failures are logged and never abort a running trial.
        """
        try:
            prepared = self._prepare_scenario_turn_payload(payload)
            await self.emit_event(
                type_=ob.OutboundEventType.SCENARIO_TURN,
                stage=HarnessStage.RUNNING,
                payload=prepared,
                flush=False,
            )
        except Exception as exc:  # noqa: BLE001 - best-effort telemetry, never fails a trial
            logger.warning(
                "scenario_turn_not_spooled scenario=%s: %s",
                payload.get("scenario_key") if isinstance(payload, Mapping) else "",
                type(exc).__name__,
            )

    async def scenario_retried(
        self, *, scenario_key: str, from_world: int, to_world: int, cause: str = ""
    ) -> None:
        # Redact before truncating, as world_unhealthy does.
        redacted = ob.redact_outbound_text(cause, self._extra_secret_values)
        if len(redacted) > 200:
            redacted = redacted[:200]
        await self._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.SCENARIO_RETRIED,
            payload={
                "scenario_key": scenario_key,
                "from_world": from_world,
                "to_world": to_world,
                "cause": redacted,
            },
        )

    async def provider_paused(
        self,
        *,
        provider: str,
        status_code: int,
        retry_after_s: int,
        queued: int,
    ) -> None:
        await self.emit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.PROVIDER_PAUSED,
            payload={
                "provider": provider,
                "status_code": status_code,
                "retry_after_s": retry_after_s,
                "queued": queued,
            },
        )

    async def provider_resumed(self, *, provider: str) -> None:
        await self.emit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.PROVIDER_RESUMED,
            payload={"provider": provider},
        )

    async def world_unhealthy(self, *, world_index: int, cause: str) -> None:
        # world_unhealthy.cause <=200 (WorldUnhealthyPayload hard-rejects over that, so this must
        # truncate BEFORE `_aemit_event`, not rely on the builder's own redaction, which runs
        # after this call and could not shrink an already-too-long string back into budget).
        redacted = ob.redact_outbound_text(cause, self._extra_secret_values)
        if len(redacted) > 200:
            redacted = redacted[:200]
        await self._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.WORLD_UNHEALTHY,
            payload={"world_index": world_index, "cause": redacted},
        )

    async def log(self, *, level: str, message: str) -> None:
        await self._aemit_event(
            stage=None,
            type_=ob.OutboundEventType.LOG,
            payload={"level": level, "message": message},
        )

    async def receipt(self, receipt: ResultReceipt) -> None:
        if self.is_fenced:
            return
        self._spool.clear_ephemeral_for_scenario(receipt.scenario_key)
        self._active_scenarios.discard(receipt.scenario_key)
        self._completed_scenarios.add(receipt.scenario_key)
        if self._queued_scenarios is not None:
            self._queued_scenarios.discard(receipt.scenario_key)
        # counted only once a push is actually attempted -- counting before this point would
        # include receipts that were never pushed (and the counts feed the terminal payload).
        self._scenario_counts[receipt.status] = (
            self._scenario_counts.get(receipt.status, 0) + 1
        )
        call: dict[str, Any] | None = None
        if receipt.call is not None and receipt.call.started_at is not None:
            transcript_artifact = receipt.call.transcript_artifact
            # A transcript or recording the platform did not take is tried again before the receipt drops it.
            queued = {
                one.split(":", 1)[-1]
                for one in (transcript_artifact, *receipt.call.recording_artifacts)
                if one and one.split(":", 1)[-1] in self._failed_uploads
            }
            if queued:
                # Within the best-effort share of the flush window, or mid-run one backoff step; what is still refused
                # is left to the final flush.
                window = self.best_effort_deadline()
                if window is None:
                    window = (
                        time.monotonic()
                        + (self._upload_retry_backoff[:1] or (0.0,))[0]
                        + 1.0
                    )
                await self.retry_failed_uploads(queued, deadline=window)
            if transcript_artifact is not None:
                bare = transcript_artifact.split(":", 1)[-1]
                if bare not in self._uploaded_digests:
                    # null it rather than shipping a receipt the platform will 422
                    # (`artifact_unknown`) wholesale -- the contract explicitly blesses a null
                    # `transcript_artifact` "named in a log event."
                    await self.log(
                        level="error",
                        message=(
                            f"receipt for {receipt.scenario_key} references un-acked transcript "
                            f"artifact {transcript_artifact}; nulling it"
                        ),
                    )
                    transcript_artifact = None
            recording_artifacts: list[str] = []
            for artifact_id in receipt.call.recording_artifacts:
                bare = artifact_id.split(":", 1)[-1] if artifact_id else None
                if artifact_id and bare not in self._uploaded_digests:
                    await self.log(
                        level="error",
                        message=(
                            f"receipt for {receipt.scenario_key} references un-acked recording "
                            f"artifact {artifact_id}; dropping it"
                        ),
                    )
                    continue
                recording_artifacts.append(artifact_id)
            ended_at = receipt.call.ended_at
            if ended_at is None:
                # outbound.CallSummary.ended_at is a required str -- a call that started but
                # never finished (CallAborted's partial) would otherwise fail build_result_receipt's
                # validation and silently drop the whole receipt (HostedScheduler._emit's blanket
                # except swallows it).
                ended_at = receipt.call.started_at
                await self.log(
                    level="warning",
                    message=(
                        f"receipt for {receipt.scenario_key} has no call.ended_at; substituting "
                        "started_at"
                    ),
                )
            call = {
                "started_at": receipt.call.started_at,
                "ended_at": ended_at,
                "duration_ms": receipt.call.duration_ms,
                "turns": receipt.call.turns,
                "transcript_artifact": transcript_artifact,
                "recording_artifacts": recording_artifacts,
            }
            stop_reason = getattr(receipt.call, "stop_reason", None)
            if stop_reason:
                call["stop_reason"] = stop_reason
            target_metrics = getattr(receipt.call, "target_metrics", None)
            if target_metrics:
                call["target_metrics"] = target_metrics
            duplicate_commits = getattr(receipt.call, "duplicate_commits", 0)
            if duplicate_commits:
                call["duplicate_commits"] = duplicate_commits
            policy_calls = getattr(receipt.call, "policy_calls", None)
            if policy_calls is not None:
                # Zero is the answer that matters: the agent never called the trainer's model.
                call["policy_calls"] = policy_calls
                call["reward_definition"] = REWARD_DEFINITION
            policy_attempted_calls = getattr(receipt.call, "policy_attempted_calls", None)
            if policy_attempted_calls is not None:
                call["policy_attempted_calls"] = policy_attempted_calls
            call_attempt_id = getattr(receipt.call, "attempt_id", None)
            if call_attempt_id is not None:
                call["attempt_id"] = call_attempt_id
            mode = getattr(receipt.call, "mode", None)
            if mode:
                call["mode"] = mode
        elif receipt.call is not None:
            # `hosted_scheduler.CallSummary.started_at` is `str | None`, but
            # `outbound.CallSummary.started_at` requires a real timestamp -- per the contract a
            # call summary is only present once the call has genuinely started, so a call that
            # never started is omitted here rather than shipped with a value that would fail
            # `build_result_receipt`'s own validation.
            await self.log(
                level="warning",
                message=f"receipt for {receipt.scenario_key} has no call.started_at; omitting call",
            )
        failure: dict[str, Any] | None = None
        if receipt.failure is not None:
            # Redact before capping -- truncating first can cut a secret in half at
            # the boundary and leave exact-substring redaction unable to find the surviving piece.
            redacted_failure_message = ob.redact_outbound_text(
                receipt.failure.message, self._extra_secret_values
            )
            failure = {
                "domain": receipt.failure.domain,
                "stage": receipt.failure.stage,
                "code": receipt.failure.code,
                "message": _cap_failure_message(redacted_failure_message),
                **(
                    {"details": receipt.failure.details}
                    if receipt.failure.details is not None
                    else {}
                ),
            }
        wire = ob.build_result_receipt(
            job_id=self._capabilities.job_id,
            attempt_id=self._capabilities.attempt_id,
            attempt_number=self._capabilities.attempt_number,
            scenario_key=receipt.scenario_key,
            scenario_id=receipt.scenario_id,
            scenario_attempt=receipt.scenario_attempt,
            world_index=receipt.world_index,
            status=receipt.status,
            sub_goals=[sub_goal_wire(g) for g in receipt.sub_goals],
            evaluations=[_evaluation_wire(e) for e in receipt.evaluations],
            call=call,
            failure=failure,
            extra_secret_values=self._extra_secret_values,
            # Redacted whole, then capped, as `failure.message` is.
            reason=_cap_failure_message(
                ob.redact_outbound_text(receipt.reason, self._extra_secret_values),
                _RECEIPT_REASON_MAX_CHARS,
            )
            if receipt.reason is not None
            else None,
            benchmark_artifacts=receipt.benchmark_artifacts,
            benchmark_verdict=receipt.benchmark_verdict,
        )
        self._persist_offline_json(Path("receipts") / f"{wire['digest']}.json", wire)
        push_result = await asyncio.to_thread(
            self._guarded, lambda: self._results.push(wire)
        )
        if push_result is not None and push_result.error is not None:
            # The contract's own obligation for a permanent rejection (e.g. 409 receipt_conflict,
            # 422 artifact_unknown): "the platform keeps the first; guest logs, no retry." `push()`
            # returns this rather than raising, so nothing inspected it before now.
            await self.log(
                level="error",
                message=(
                    f"receipt for {receipt.scenario_key} rejected by the platform: "
                    f"{push_result.error.code}: {push_result.error.message}"
                ),
            )
        await self.aflush_events()

    # -- artifacts (uploaded+acked BEFORE the referencing receipt) --------------------------

    async def upload_artifact(
        self,
        data: bytes,
        *,
        kind: ob.ArtifactKind,
        scenario_key: str | None = None,
        deadline: float | None = None,
        cancel_event: ThreadEvent | None = None,
    ) -> str | None:
        """Returns the `sha256:<64-hex>` id form the wire uses (`CallSummary.transcript_artifact`,
        `ArtifactManifestEntry.artifact_id`) — never the bare hex `ArtifactsClient.upload` itself
        takes, which is a different, easy-to-mix-up shape (this module's own report notes it). An upload the platform
        did not take still returns its id and is queued (`retry_failed_uploads`); it is acked only once taken."""
        # guest-side level admission + budget, both BEFORE the transport is ever touched
        # ("the guest enforces it first"). A withheld kind is refused before it is masked.
        forbidden = _ARTIFACT_LEVEL_FORBIDDEN_KINDS.get(
            self._artifacts_policy.level, frozenset()
        )
        if kind in forbidden:
            if self.is_fenced:
                return None
            await self.log(
                level="error",
                message=(
                    f"artifact upload refused: kind={kind.value} forbidden at "
                    f"level={self._artifacts_policy.level.value}"
                ),
            )
            return None
        # Tool content is masked before the digest, so the id, the offline copy, the manifest
        # and the upload are all of the masked bytes. Bytes that can't be masked are not sent.
        # Off the event loop: a large trace takes a measurable fraction of a second.
        try:
            data = await asyncio.to_thread(
                mask_artifact, data, kind, self._extra_secret_values
            )
        except Exception as exc:  # noqa: BLE001 -- any failure refuses the upload
            if self.is_fenced:
                return None
            await self.log(
                level="error",
                message=(
                    f"artifact upload refused: kind={kind.value}, masking failed "
                    f"({type(exc).__name__})"
                ),
            )
            return None
        digest = hashlib.sha256(data).hexdigest()
        if digest in self._uploaded_digests:
            return f"sha256:{digest}"
        if self.is_fenced:
            return None
        # check-and-reserve atomically, before the actual (slow, concurrency-safe) upload --
        # see the lock's own comment in __init__. A failed upload below leaves the reservation in
        # place rather than releasing it (`ArtifactBudgetTracker` has no release primitive): a
        # stuck-conservative budget is safe, an under-counted one that lets two racing uploads both
        # pass admission is not.
        async with self._artifact_budget_lock:
            if not self._budget_tracker.would_admit(kind, len(data), digest=digest):
                await self.log(
                    level="error",
                    message=(
                        f"artifact upload refused: budget exhausted (kind={kind.value}, "
                        f"size={len(data)})"
                    ),
                )
                return None
            self._budget_tracker.record(kind, len(data), digest=digest)
        self._persist_offline_artifact(
            digest=digest,
            data=data,
            kind=kind,
            scenario_key=scenario_key,
        )
        if digest not in self._offline_artifact_digests:
            self._offline_artifact_digests.add(digest)
            self._manifest_entries.append(
                {
                    "artifact_id": f"sha256:{digest}",
                    "kind": kind.value,
                    "size": len(data),
                    "scenario_key": scenario_key,
                }
            )
        upload_kwargs: dict[str, Any] = {
            "kind": kind,
            "scenario_key": scenario_key,
            "deadline": deadline,
        }
        if cancel_event is not None:
            upload_kwargs["cancel_event"] = cancel_event
        result = await asyncio.to_thread(
            self._guarded,
            lambda: self._artifacts.upload(digest, data, **upload_kwargs),
        )
        if result is None or result.error is not None or not getattr(result, "delivered", True):
            code = (
                result.error.code
                if result is not None and result.error is not None
                else "fenced"
            )
            transient = (
                result is not None
                and result.error is not None
                and result.error.outcome
                in (ob.ChannelOutcome.RETRYABLE, ob.ChannelOutcome.CHANNEL_FAILED)
            )
            await self.log(
                level="error",
                message=f"artifact upload failed ({kind.value}): {code}"
                + ("; queued to try again" if transient else ""),
            )
            if not transient:
                return None
            self._failed_uploads[digest] = (data, kind, scenario_key)
            return f"sha256:{digest}"
        self._uploaded_digests.add(digest)
        self._failed_uploads.pop(digest, None)
        return f"sha256:{digest}"

    async def retry_failed_uploads(
        self, digests: set[str] | None = None, *, deadline: float | None = None
    ) -> None:
        """Try each queued upload again (`digests` only, when given), waiting `_upload_retry_backoff` between tries
        and never past `deadline` (`time.monotonic()`); one the platform takes is acked, one it still refuses stays
        queued."""
        for digest in [
            one
            for one in list(self._failed_uploads)
            if digests is None or one in digests
        ]:
            if digest in self._uploaded_digests:
                self._failed_uploads.pop(digest, None)
                continue
            queued = self._failed_uploads.get(digest)
            if queued is None:
                # Another receipt's retry took it meanwhile.
                continue
            data, kind, scenario_key = queued
            for wait in (0.0, *self._upload_retry_backoff):
                if self.is_fenced or (
                    deadline is not None and time.monotonic() + wait >= deadline
                ):
                    return
                if wait:
                    await asyncio.sleep(wait)
                result = await asyncio.to_thread(
                    self._guarded,
                    lambda: self._artifacts.upload(
                        digest,
                        data,
                        kind=kind,
                        scenario_key=scenario_key,
                        deadline=deadline,
                    ),
                )
                if result is not None and result.error is None:
                    self._uploaded_digests.add(digest)
                    self._failed_uploads.pop(digest, None)
                    break
            else:
                await self.log(
                    level="error",
                    message=f"artifact upload failed again ({kind.value}) after retries",
                )

    async def push_manifest(
        self, *, complete: bool, deadline: float | None = None
    ) -> bool:
        if self.is_fenced:
            return False
        if complete and self._failed_uploads:
            # Within the best-effort share of the flush window, so the manifest keeps the time reserved for it.
            await self.retry_failed_uploads(deadline=self.best_effort_deadline())
        build = functools.partial(
            ob.build_artifact_manifest,
            job_id=self._capabilities.job_id,
            attempt_id=self._capabilities.attempt_id,
            attempt_number=self._capabilities.attempt_number,
            complete=complete,
        )
        entries = list(self._manifest_entries)
        # The offline mirror names every artifact: the platform's replay ingests each mirrored
        # artifact before it ingests this manifest. The wire copy names only artifacts the
        # platform acknowledged -- one unacknowledged entry makes it refuse the whole manifest
        # (422 `artifact_unknown`), and the attempt with it.
        self._persist_offline_json(Path("manifest.json"), build(entries=entries))
        if complete:
            await self._reupload_required_artifacts(entries, deadline=deadline)
        acknowledged = [entry for entry in entries if self._acknowledged(entry)]
        if len(acknowledged) < len(entries):
            logger.warning(
                "artifact manifest omits %d unacknowledged artifact(s)",
                len(entries) - len(acknowledged),
            )
        wire = build(entries=acknowledged)
        result = await asyncio.to_thread(
            self._guarded,
            lambda: self._artifacts.push_manifest(wire, deadline=deadline),
        )
        if result is None:
            return False
        if not result.delivered:
            error = result.error
            logger.error(
                "artifact manifest delivery failed: code=%s message=%s",
                error.code if error is not None else "unknown",
                error.message if error is not None else "no response",
            )
            return False
        return True

    async def _reupload_required_artifacts(
        self, entries: list[dict[str, Any]], *, deadline: float | None
    ) -> None:
        """Give each required kind that has no acknowledged artifact one more upload, from the
        offline mirror. A complete manifest without that kind is refused."""
        acknowledged_kinds = {
            entry["kind"] for entry in entries if self._acknowledged(entry)
        }
        for entry in entries:
            kind = ob.ArtifactKind(entry["kind"])
            if kind not in _MANIFEST_REQUIRED_KINDS or kind.value in acknowledged_kinds:
                continue
            digest = entry["artifact_id"].removeprefix("sha256:")
            try:
                data = (self._spool.root / "artifacts" / f"{digest}.bin").read_bytes()
            except OSError:
                continue
            if hashlib.sha256(data).hexdigest() != digest:
                continue
            # Acked, not merely queued: an upload the platform refused returns its id to try again later.
            if (
                await self.upload_artifact(
                    data,
                    kind=kind,
                    scenario_key=entry["scenario_key"],
                    deadline=deadline,
                )
                and digest in self._uploaded_digests
            ):
                acknowledged_kinds.add(kind.value)

    async def ensure_terminal_artifacts(
        self,
        *,
        work_directory: Path,
        stage: HarnessStage,
        failure: dict[str, Any] | None,
    ) -> None:
        """Upload the three artifacts a complete platform manifest requires.

        The platform contract requires ``build``, ``result`` and ``log`` even when a run has no
        transcript/recording.  Previously the adapter only uploaded a log when an event was
        rejected, so every otherwise-successful complete manifest was deterministically rejected.
        """
        build_path = work_directory / "build.json"
        build = (
            build_path.read_bytes()
            if build_path.is_file()
            else b'{"status":"build metadata unavailable"}\n'
        )
        result = (
            json.dumps(
                {
                    "stage": stage.value,
                    "failure": failure,
                    "scenario_counts": self.scenario_counts,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
            + b"\n"
        )
        log = (
            f"hosted harness terminal stage={stage.value}; "
            f"scenario_counts={json.dumps(self.scenario_counts, sort_keys=True)}\n"
        ).encode()
        for body, kind in (
            (build, ob.ArtifactKind.BUILD),
            (result, ob.ArtifactKind.RESULT),
            (log, ob.ArtifactKind.LOG),
        ):
            await self.upload_artifact(body, kind=kind, deadline=self.deadline())

    # -- terminal (exactly one terminal event, last emitted) --------------------------------

    async def emit_terminal(
        self,
        *,
        stage: HarnessStage,
        reason: ob.TerminalReason | None = None,
        failure: dict[str, Any] | None = None,
    ) -> bool:
        """Returns whether a terminal event was actually emitted (False when already emitted, or
        fenced). No caller reads this return value any more -- `drain()`'s own manifest push is
        gated on `is_fenced` instead; kept `bool` since a future caller may still want it."""
        if self._terminal_emitted or self.is_fenced:
            return False
        if failure is not None and isinstance(failure.get("message"), str):
            # redact BEFORE truncating -- the inverse order can cut a secret in half at the 4KB
            # boundary, and exact-substring redaction can no longer find the surviving fragment.
            redacted = ob.redact_outbound_text(
                failure["message"], self._extra_secret_values
            )
            failure = {**failure, "message": _cap_failure_message(redacted)}
        # the latch is set AFTER a successful append (below), not before -- a raise inside
        # `_emit_event` (an oversized payload, an invalid `failure.domain`) must not permanently
        # disable the terminal event.
        payload: dict[str, Any] = {
            "stage": stage.value,
            "reason": reason.value if reason is not None else None,
            "failure": failure,
            "scenario_counts": dict(self._scenario_counts),
        }
        if self._certification_metadata:
            payload["certification"] = self._certification_metadata
        self._emit_event(
            stage=stage,
            type_=ob.OutboundEventType.TERMINAL,
            payload=payload,
        )
        if not self._terminal_emitted:
            return False
        # arm the flush window HERE, unconditionally -- "120s from the cancel signal / TTL /
        # terminal event," not only when a cancel was separately observed.
        self.arm_flush_window()
        return True

    async def flush_terminal(self, *, deadline: float | None = None) -> bool:
        """`emit_terminal` only appends the terminal record to the LOCAL spool -- a
        caller that pushes something else on the wire right after (skipped receipts) would
        otherwise risk `receipt()`'s own trailing `aflush_events()` delivering the terminal as a
        side effect of pushing THAT receipt, landing the terminal after it on the wire. Same
        bounded loop as `drain()` (a backlog bigger than one `EVENTS_MAX_BATCH` must not
        strand the terminal), stopping short of the manifest push -- that still belongs after
        skipped receipts, not here. Returns whether a fence was observed."""
        while True:
            before = self._spool.watermark()
            await self.aflush_events(deadline=deadline)
            if self.is_fenced or not self._spool.pending_since_watermark():
                break
            if self._spool.watermark() == before or (
                deadline is not None and self._monotonic_clock() >= deadline
            ):
                break
        return self.is_fenced

    async def drain(self, *, complete: bool, deadline: float | None = None) -> bool:
        """Best-effort final delivery: events, then the artifact manifest (Sequencing: "terminal
        event -> receipts (incl. synthesized skipped) -> manifest" -- receipts are already pushed
        individually by `receipt()` as each scenario finishes). Returns whether a fence was
        observed during (or before) this call -- the fence most often lands on the very flush
        that carries the terminal event, so the caller's exit code must come from THIS return
        value, never a fence check taken before drain() ran.

        `aflush_events` delivers at most ONE `EVENTS_MAX_BATCH`-sized batch per call -- a
        backlog bigger than that (the rejected-event logging in `aflush_events` can grow one) would otherwise
        strand the terminal event, the highest sequence, undelivered while still exiting 0. Loops
        until the spool is actually empty, a fence is observed, a flush makes no further progress,
        or the deadline is gone -- whichever comes first.
        """
        while True:
            before = self._spool.watermark()
            await self.aflush_events(deadline=deadline)
            if self.is_fenced or not self._spool.pending_since_watermark():
                break
            if self._spool.watermark() == before or (
                deadline is not None and self._monotonic_clock() >= deadline
            ):
                break
        await self.flush_pending_rejected_artifacts(
            deadline=self.best_effort_deadline() or deadline
        )
        await self.push_manifest(complete=complete, deadline=deadline)
        return self.is_fenced


def sub_goal_wire(goal: Any) -> dict[str, Any]:
    """One sub-goal as the receipt carries it. `verdict` is always given when there is one (`unmeasured`,
    `inconclusive`, `not_applicable`, `pass`, `fail`), so the platform never reads it from the reason's wording."""
    return {
        "name": goal.name,
        "held": goal.held,
        "reason": goal.reason,
        "judged": goal.judged,
        **({"verdict": goal.verdict} if goal.verdict else {}),
        **({"evidence": list(goal.evidence)} if getattr(goal, "evidence", ()) else {}),
        **(
            {"subject": goal.subject}
            if getattr(goal, "subject", "task") != "task"
            else {}
        ),
    }


def _evaluation_wire(evaluation: Any) -> dict[str, Any]:
    if evaluation.kind == "metric":
        return {
            # `MetricEvaluation.score: float` coerces `1` -> `1.0`; `build_result_receipt`
            # digests the RAW dict before that coercion, so an int here would digest-mismatch
            # against the model's own re-derivation and silently drop the receipt.
            "name": evaluation.name,
            "kind": "metric",
            "score": float(evaluation.score) if evaluation.score is not None else None,
            "reason": evaluation.reason,
        }
    return {
        "name": evaluation.name,
        "kind": "checkpoint",
        "passed": evaluation.passed,
        "reason": evaluation.reason,
    }


# =================================================================================================
# Cancellation -- spine §0 step 7 / outbound-channels.md "Cancellation signal": the gateway writes
# `cancel_path` then sends SIGTERM; the guest stops LAUNCHING new scenarios (not killing what's
# already running) and starts the 120s flush window.
# =================================================================================================


class CancelState:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._sigterm_seen = False

    def note_sigterm(self) -> None:
        self._sigterm_seen = True

    def requested(self) -> bool:
        return self._sigterm_seen or self._path.exists()

    def reason(self) -> ob.TerminalReason | None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        value = raw.get("reason") if isinstance(raw, dict) else None
        try:
            return ob.TerminalReason(value)
        except ValueError:
            return None


def install_sigterm_handler(cancel_state: CancelState) -> Callable[[], None]:
    """Best-effort: `signal.signal` only works on the process's main thread and raises
    `ValueError` anywhere else (e.g. inside a test running on a worker thread) — caught and
    turned into a no-op restore, since `cancel_requested` still works off the file alone."""

    def _handler(signum: int, frame: Any) -> None:
        del signum, frame
        cancel_state.note_sigterm()

    try:
        previous = signal.signal(signal.SIGTERM, _handler)
    except (ValueError, OSError):
        return lambda: None

    def _restore() -> None:
        try:
            signal.signal(signal.SIGTERM, previous)
        except (ValueError, OSError):
            pass

    return _restore


def default_install_sigterm_handler(cancel_state: CancelState) -> Callable[[], None]:
    return install_sigterm_handler(cancel_state)


def resolve_hosted_public_url(
    capabilities: ob.HostedCapabilities,
    transport: ob.Transport,
    *,
    port: int,
    expires_in_seconds: int,
) -> str:
    endpoint = capabilities.endpoints.ingress
    if not endpoint:
        raise ProcessRuntimeError(
            "provider_lifecycle",
            "spawn_failed",
            "the platform did not grant an ingress capability for provider webhooks",
            domain=FailureDomain.INFRASTRUCTURE,
        )
    try:
        response = transport.request(
            "POST",
            endpoint,
            headers=capabilities.auth_headers(),
            json_body={
                "port": port,
                "expires_in_seconds": expires_in_seconds,
            },
            timeout=30.0,
        )
    except ob.TransportError as exc:
        raise ProcessRuntimeError(
            "provider_lifecycle",
            "spawn_failed",
            f"platform ingress request failed: {exc}",
            domain=FailureDomain.INFRASTRUCTURE,
        ) from exc
    body = response.body or {}
    url = body.get("url")
    if (
        response.status_code != 200
        or not isinstance(url, str)
        or not url.startswith("https://")
    ):
        raise ProcessRuntimeError(
            "provider_lifecycle",
            "spawn_failed",
            f"platform ingress request was rejected with HTTP {response.status_code}",
            domain=FailureDomain.INFRASTRUCTURE,
        )
    return url


# =================================================================================================
# Dependency injection -- every seam a test needs to replace with a fake, gathered in one place so
# `run_job` itself stays pure orchestration.
# =================================================================================================


@dataclass
class HostedEntrypointDeps:
    load_capabilities: Callable[[], ob.HostedCapabilities] = field(
        default=lambda: ob.load_capabilities()
    )
    bundle_source: BundleSource = field(default_factory=DefaultBundleSource)
    scenario_source: ScenarioSource = field(default_factory=NotWiredScenarioSource)
    build_transport: Callable[[], ob.Transport] = field(
        default=lambda: ob.RequestsTransport()
    )
    # Daytona forces the sandbox to a fixed non-root user (svc-control) and ignores os_user
    # overrides, so the guest cannot setuid/chown to the bundle's svc-agent/svc-tools/svc-data
    # users -- every process runs uniformly as svc-control. The bundle may still DECLARE those
    # users (the model validates them); they are enforced only where the platform granted
    # per-user isolation (`privilege.py`).
    build_provider: Callable[
        [ob.HostedCapabilities, ob.Transport], WorldProvisioner
    ] = field(
        default=lambda capabilities, transport: ProcessRuntimeProvider(
            **hosted_user_resolution(),
            public_url_resolver=lambda port, ttl: resolve_hosted_public_url(
                capabilities, transport, port=port, expires_in_seconds=ttl
            ),
            provider_attempt_id=capabilities.attempt_id,
            provider_expires_at=capabilities.expires_at,
        )
    )
    # The real call runner needs `OutboundAdapter.upload_artifact` to satisfy the invariant that
    # referenced artifacts are uploaded+acked BEFORE the receipt that names them -- the adapter is
    # threaded in once `run_job` has built it, rather than the CallRunner reaching for a global.
    # `CallRunnerContext` carries everything else `CallRunnerImpl` needs (job, bundle_dir,
    # evidence_seam, the target_provider secret map, attempt_number) that the bare
    # `CallRunner.run(scenario, runtime)` protocol has no room for.
    build_call_runner: Callable[["OutboundAdapter", CallRunnerContext], CallRunner] = (
        field(
            default=lambda adapter, context: _default_build_call_runner(
                adapter, context
            )
        )
    )
    build_world_factory: Callable[..., WorldFactory] = field(
        default=ProcessWorldFactory
    )
    retry_policy: Callable[[], ob.RetryPolicy] = field(default=lambda: ob.RetryPolicy())
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    monotonic_clock: Callable[[], float] = field(default=lambda: time.monotonic())
    cancel_path: Path = field(default_factory=lambda: Path(CANCEL_SIGNAL_PATH))
    secrets_path: Path = field(default_factory=lambda: SECRETS_PATH)
    simulator_secrets_path: Path = field(default_factory=lambda: SIMULATOR_SECRETS_PATH)
    flush_window_seconds: float = ob.FLUSH_WINDOW_SECONDS
    heartbeat_interval_seconds: float | None = ob.DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    flush_interval_seconds: float | None = ob.DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS
    wait_for_tick: Callable[[asyncio.Event, float, asyncio.Event | None], Awaitable[bool]] | None = None
    install_sigterm_handler: Callable[[CancelState], Callable[[], None]] = field(
        default=default_install_sigterm_handler
    )
    events_spool_dir_name: str = EVENTS_SPOOL_DIR_NAME
    scenarios_client_kwargs: dict[str, Any] = field(default_factory=dict)

    def build_events_spool(self, work_directory: Path) -> ob.OutboundSpool:
        return ob.OutboundSpool(
            work_directory / self.events_spool_dir_name, "events", sequenced=True
        )

    def build_scenarios_client(
        self,
        capabilities: ob.HostedCapabilities,
        transport: ob.Transport,
        channel_state: ob.ChannelState,
    ) -> ScenariosClient:
        return ScenariosClient(
            capabilities,
            transport,
            channel_state=channel_state,
            **self.scenarios_client_kwargs,
        )

    def peek_secret_values(self) -> tuple[str, ...]:
        return peek_secret_values(self.secrets_path)

    def peek_target_provider_secret_values(
        self, secret_purposes: dict[str, str]
    ) -> dict[str, str]:
        return peek_target_provider_secret_values(self.secrets_path, secret_purposes)

    def peek_simulator_provider_secret_values(
        self, secret_purposes: dict[str, str]
    ) -> dict[str, str]:
        return peek_simulator_provider_secret_values(self.secrets_path, secret_purposes)

    def load_simulator_secret_values(self) -> dict[str, str]:
        return load_simulator_secret_values(self.simulator_secrets_path)


# =================================================================================================
# Scenario-entry validation at fetch (defense against karthik-integration-changes.md K1): the
# Scenario Generation Contract's own model may not carry `scenario_key` (or may hand back some
# other malformed shape) by the time `scenario_source.build()` returns it here, and
# `hosted_scheduler.py` reads `scenario.scenario_key`/`.sub_goals`/`.setup`/`.ready` at its own
# call sites with plain attribute access -- an attribute a pydantic/dataclass model never defined
# raises AttributeError, not a typed failure, deep inside the scheduler with no terminal event and
# a nonzero exit that reads as an infrastructure crash. Checked here with `getattr` (never direct
# attribute access) so a malformed entry is caught at the seam, before the scheduler ever touches
# it -- one bad entry fails the whole job as a typed FAILED terminal instead of crashing the guest.
# =================================================================================================

# No closed-vocabulary code names this defect specifically (the §2e/§2f tables are bundle/process
# concerns, not scenario-content ones) -- `scenario_preallocation_failed` is this module's own
# existing code for "the scenario set is not viable for this attempt," already scoped to stage
# `validating_scenarios`, and is reused here rather than inventing a new one. Domain `environment`
# (not `platform_sync`, its other use here): a malformed entry is a deterministic generation-stage
# content defect, not a transport failure, and fails identically on retry.
_SCENARIO_ENTRY_INVALID_CODE = "scenario_preallocation_failed"


def _validate_scenario_entry(entry: Any, *, index: int) -> str | None:
    """Returns a human-readable defect description, or `None` if `entry` looks usable by
    `hosted_scheduler.py`'s `Scenario` Protocol. Every check is a `getattr` with a default, never
    a direct attribute/index access -- the whole point is to survive a shape that lacks a field
    entirely, not just one that carries a wrong value.
    """
    scenario_key = getattr(entry, "scenario_key", None)
    if not isinstance(scenario_key, str) or not scenario_key:
        return f"scenario[{index}] has no non-empty scenario_key"
    label = f"scenario[{index}] ({scenario_key!r})"
    if not isinstance(getattr(entry, "scenario_id", None), str):
        return f"{label} has no scenario_id"
    if not callable(getattr(entry, "setup", None)):
        return f"{label} has no callable setup()"
    if not callable(getattr(entry, "ready", None)):
        return f"{label} has no callable ready()"
    sub_goals = getattr(entry, "sub_goals", None)
    if not isinstance(sub_goals, Sequence) or isinstance(sub_goals, (str, bytes)):
        return f"{label} has no sub_goals sequence"
    for goal_index, goal in enumerate(sub_goals):
        goal_name = getattr(goal, "name", None)
        if not isinstance(goal_name, str) or not goal_name:
            return f"{label} sub_goal[{goal_index}] has no non-empty name"
        if not callable(getattr(goal, "check", None)):
            return f"{label} sub_goal[{goal_index}] ({goal_name!r}) has no callable check()"
    return None


def _validate_scenarios(scenarios: Sequence[Any]) -> str | None:
    for index, entry in enumerate(scenarios):
        defect = _validate_scenario_entry(entry, index=index)
        if defect is not None:
            return defect
    return None


# =================================================================================================
# Orchestration -- steps 1-8, in order.
# =================================================================================================


async def run_job(
    job_path: Path,
    source: Path,
    output: Path,
    *,
    deps: HostedEntrypointDeps | None = None,
) -> int:
    """The guest's whole `main()` body. Returns the process exit code (§0.6) — `main()` below is
    the only caller that turns this into `SystemExit`, so tests can call this directly and assert
    on the return value."""
    deps = deps or HostedEntrypointDeps()
    work_directory = output.parent

    # This control-process-only channel is loaded before any Stage or CallRunner is constructed.
    # It is separate from secrets.json so platform simulator credentials never acquire the
    # ``target_provider`` purpose and therefore can never enter an agent process.
    simulator_secret_values = deps.load_simulator_secret_values()
    os.environ.update(simulator_secret_values)

    # Arm the C3 dispatch-ack ladder (engines/livekit.py `_dispatch_ack_enabled`) on THIS guest
    # main process, whose in-process `os.environ` the engine reads -- inherently hosted-only, since
    # `hosted_entrypoint` IS the hosted guest main (the local lane never runs it, so its gate stays
    # off). Must precede any scenario/engine run below.
    os.environ.setdefault("FI_HOSTED_DISPATCH_ACK", "1")

    # 1. Boot -- capabilities. CapabilitiesError -> exit non-zero-and-NOT-3, no event (v1.3 table):
    # there is no channel yet to report a terminal event through.
    try:
        capabilities = deps.load_capabilities()
    except ob.CapabilitiesError as exc:
        logger.error("capabilities load failed: %s: %s", exc.code, exc.message)
        return EXIT_BOOT_FAILURE

    # Every line from here on is attributable. Done as early as the id is known, which is
    # immediately after capabilities load.
    configure_runner_logging(getattr(capabilities, "job_id", None))

    channel_state = ob.ChannelState()
    transport = deps.build_transport()
    retry_policy = deps.retry_policy()
    events_spool = deps.build_events_spool(work_directory)
    events_client = ob.EventsClient(
        capabilities,
        events_spool,
        transport,
        retry_policy=retry_policy,
        now=deps.monotonic_clock,
        channel_state=channel_state,
    )
    results_client = ob.ResultsClient(
        capabilities, transport, retry_policy=retry_policy, channel_state=channel_state
    )
    artifacts_client = ob.ArtifactsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        now=deps.monotonic_clock,
        channel_state=channel_state,
    )
    scenarios_client = deps.build_scenarios_client(
        capabilities, transport, channel_state
    )
    usage_reporter = UsageReporter(
        capabilities,
        transport,
        UsageJournal(work_directory / "usage.json", attempt_id=capabilities.attempt_id),
    )
    scenarios_client.configure_offline_control(events_spool.root / "control")

    # Read once, at boot: the runtime deletes secrets.json on its first provision().
    customer_secret_values = deps.peek_secret_values()
    declared_secret_values = (
        *customer_secret_values,
        *tuple(simulator_secret_values.values()),
    )
    # Spans: the customer's values go whole (no names come with them here). The simulator channel
    # goes whole too, apart from the platform settings named in NON_SECRET_SETTINGS, which a span
    # keeps.
    span_secret_values = (
        *customer_secret_values,
        *observability.declared_values(simulator_secret_values),
    )
    adapter = OutboundAdapter(
        capabilities,
        events_spool=events_spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=artifacts_client,
        channel_state=channel_state,
        extra_secret_values=declared_secret_values,
        clock=deps.clock,
        monotonic_clock=deps.monotonic_clock,
        flush_window_seconds=deps.flush_window_seconds,
        heartbeat_interval_seconds=deps.heartbeat_interval_seconds,
        flush_interval_seconds=deps.flush_interval_seconds,
        wait_for_tick=deps.wait_for_tick,
    )

    cancel_state = CancelState(deps.cancel_path)
    restore_sigterm = deps.install_sigterm_handler(cancel_state)
    # held outside the try so an exception on any path after this line still lets the
    # `finally` below close whatever was actually provisioned.
    pool: WorldPool | None = None
    call_runner: CallRunner | None = None

    def cancel_requested() -> bool:
        requested = cancel_state.requested() or adapter.is_fenced
        if requested:
            # "120s from the cancel signal / TTL / terminal event" -- whichever comes first;
            # a cancel/fence observed here starts the clock even though the terminal event (which
            # also arms it, unconditionally) may not land until much later.
            adapter.arm_flush_window()
        return requested

    async def _bounded_close() -> None:
        if pool is None:
            return
        # Teardown is best-effort: it never spends the share of the window reserved for the
        # manifest. The finally backstop below waits for whatever teardown is still running.
        remaining = adapter.best_effort_deadline()
        if remaining is None:
            await pool.close()
            return
        timeout = max(0.0, remaining - time.monotonic())
        try:
            await asyncio.wait_for(pool.close(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "pool.close() did not finish within its share of the flush window (%.1fs); "
                "teardown continues in the background and the run_job finally waits for it",
                timeout,
            )

    async def _finish(
        stage: HarnessStage,
        *,
        reason: ob.TerminalReason | None = None,
        failure: dict[str, Any] | None = None,
        complete: bool,
        scheduler_result: tuple[HostedScheduler, RunResult] | None = None,
    ) -> int:
        """Terminal event -> drain -> bounded close, in that order, for every path that
        reaches a genuine terminal stage -- FAILED (via `_fail`; this now covers the pre-run
        failure branches too, not just post-run ones), CANCELED, an aborted RunResult, COMPLETED.
        Spending close()'s W-engine teardown time BEFORE a single terminal event is queued is
        exactly the inversion this ordering guards against. One exception, on CANCELED only:
        `_canceled` deletes the provider targets (not the worlds) first, bounded, since the
        platform may delete a stopped run's sandbox as soon as the terminal arrives.

        `scheduler_result` is only ever passed by the three call sites reached AFTER
        `scheduler.run()` -- pre-run terminals (`_fail`, the boundary `_canceled()` checks) have
        no `RunResult` and pass nothing, so this stays a no-op there."""
        await adapter.stop_background_loops()
        if not await asyncio.to_thread(usage_reporter.report):
            logger.error(
                "Hosted usage report could not be delivered before terminalization "
                "for attempt %s",
                capabilities.attempt_id,
            )
        # Artifact bytes must be uploaded before the terminal-referenced complete manifest.  The
        # terminal event itself remains before receipts and the manifest on the outbound channel.
        await adapter.ensure_terminal_artifacts(
            work_directory=work_directory,
            stage=stage,
            failure=failure,
        )
        await adapter.emit_terminal(stage=stage, reason=reason, failure=failure)
        # (outbound-channels.md v1.3 Sequencing): skipped receipts go out AFTER the terminal
        # event, never before -- placed here so no return path below can skip this call while
        # still delivering the terminal. A fenced result emits nothing further (the scheduler's
        # own no-op covers it too; checked here as well so a fenced run never even attempts it).
        # Best-effort like every other post-terminal emission in this module: a failure here must
        # not undo the terminal already spooled above or change the exit code below.
        if scheduler_result is not None:
            finished_scheduler, run_result = scheduler_result
            if run_result.fenced is None:
                try:
                    # `emit_terminal` above only spools the terminal locally -- flushed to the
                    # wire here, BEFORE the skipped-receipt pushes below, so a receipt's own
                    # trailing flush can never deliver the terminal as a side effect and land it
                    # after that receipt on the wire. Not itself wrapped in the wait_for below --
                    # it already threads the same deadline through every retry it makes, and it
                    # runs first, so its own delivery attempt is never the thing a timeout cuts off.
                    await adapter.flush_terminal(deadline=adapter.deadline())
                    if not adapter.is_fenced:
                        # `emit_skipped_receipts`/`receipt()` have no deadline plumbing of their
                        # own (`push()`/`aflush_events()` run with `deadline=None`) -- a
                        # degraded-but-alive events channel can retry every skipped scenario's
                        # receipt for the full `RetryPolicy` budget, scaling with how many
                        # scenarios were cut short and blowing past the flush window the gateway
                        # tears the sandbox down at. Bounded the same way `_bounded_close` bounds
                        # `pool.close()`: past the deadline, stop trying and fall through to close.
                        remaining = adapter.deadline()
                        timeout = (
                            None
                            if remaining is None
                            else max(0.0, remaining - time.monotonic())
                        )
                        try:
                            await asyncio.wait_for(
                                finished_scheduler.emit_skipped_receipts(run_result),
                                timeout=timeout,
                            )
                        except asyncio.TimeoutError:
                            logger.warning(
                                "flush window exhausted before emit_skipped_receipts finished; "
                                "remaining scenarios' receipts were not sent"
                            )
                except Exception as exc:  # noqa: BLE001 - post-terminal telemetry, never fatal
                    logger.error("emit_skipped_receipts failed: %s", exc)
        # unlinked AFTER the terminal event, not before -- every terminal path shares the
        # "secrets are no longer needed past this point" rule, but an unlink failure (a read-only
        # or non-owned /run/futureagi) must never cost the one event that proves the job reached a
        # terminal state at all. missing_ok=True still no-ops on paths where the provider's own
        # §4.4 close() already removed the file; a genuine OSError is logged, not raised --
        # deleting an already-unneeded file is best-effort, not load-bearing.
        try:
            deps.secrets_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("secrets.json unlink failed: %s", exc)
        if adapter.is_fenced:
            await _bounded_close()
            return EXIT_FENCED
        # the exit code comes from drain()'s own post-hoc fence check (deadline computed AFTER
        # emit_terminal, which is what arms the flush window), never a stale pre-drain read.
        await adapter.flush_terminal(deadline=adapter.deadline())
        await _bounded_close()
        from .process_diagnostics import upload_process_logs

        try:
            await upload_process_logs(
                work_directory / "diagnostics",
                adapter,
                deadline=adapter.best_effort_deadline(),
            )
        except Exception:
            logger.exception("process diagnostic upload failed")
        fenced = await adapter.drain(deadline=adapter.deadline(), complete=complete)
        if fenced:
            return EXIT_FENCED
        # §0.6 v1.14: the terminal was decided but the final drain could not flush it (the events
        # channel failed) or the platform permanently rejected the terminal item itself -- exit 0
        # would claim a flush that provably never happened and silently lose the run's evidence.
        if adapter.terminal_undelivered:
            return EXIT_TERMINAL_UNDELIVERED
        return EXIT_OK

    async def _destroy_provider_targets_before_terminal() -> None:
        """A stopped run's sandbox can be deleted as soon as its canceled terminal arrives, with
        no wait for this guest to close its pool, so the provider targets this run made in the
        customer's provider account are deleted first. Bounded to half of what is left of the
        best-effort share of the flush window; the terminal goes out whatever happens here.
        When the cleanup ends in time, what it could not delete is logged and sent as a log
        event ahead of the terminal; when it times out or fails, only that is logged here, and
        the pool's close names what is still left in its own log."""
        if pool is None:
            return
        adapter.arm_flush_window()
        best_effort = adapter.best_effort_deadline()
        timeout = (
            None
            if best_effort is None
            else max(0.0, (best_effort - time.monotonic()) / 2)
        )
        try:
            left = await asyncio.wait_for(
                pool.destroy_provider_targets(), timeout=timeout
            )
        except asyncio.TimeoutError:
            logger.warning(
                "provider target cleanup did not finish within %.1fs before the canceled "
                "terminal; it goes on until the pool closes",
                timeout or 0.0,
            )
            return
        except Exception:  # noqa: BLE001 - cleanup must never cost the terminal event
            logger.exception(
                "provider target cleanup before the canceled terminal failed"
            )
            return
        if not left:
            return
        shown = ", ".join(left[:20]) + (
            f" and {len(left) - 20} more" if len(left) > 20 else ""
        )
        message = (
            "provider_cleanup_incomplete: these provider resources made for this run could "
            f"not be deleted and are still in the provider account: {shown}"
        )
        logger.error("%s", message)
        try:
            await adapter.log(level="error", message=message)
        except Exception:  # noqa: BLE001 - a log event must never cost the terminal event
            logger.exception("provider cleanup log event failed")

    async def _canceled(
        *,
        scheduler_result: tuple[HostedScheduler, RunResult] | None = None,
    ) -> int:
        await _destroy_provider_targets_before_terminal()
        return await _finish(
            HarnessStage.CANCELED,
            reason=cancel_state.reason(),
            complete=False,
            scheduler_result=scheduler_result,
        )

    async def _fail(
        *,
        domain: FailureDomain,
        fail_stage: HarnessStage,
        code: str,
        message: str,
        retryable: bool | None = None,
        details: dict | None = None,
    ) -> int:
        # routed through `_finish` -- terminal event first, pool close (bounded) after, for
        # every pre-run failure branch too, not just the post-run ones `_finish` already covered.
        failure: dict[str, Any] = {
            "domain": domain.value,
            "stage": fail_stage.value,
            "code": code,
            "message": message,
        }
        if retryable is not None:
            failure["retryable"] = retryable
        if details is not None:
            failure["details"] = details
        return await _finish(HarnessStage.FAILED, failure=failure, complete=True)

    try:
        # 1 (cont'd). job.json (§0.2).
        try:
            job = load_job(job_path)
        except ValidationError as exc:
            # One malformed job is reported: a folder named on a source that isn't GitHub. The
            # rest of the job isn't trusted -- only that reason and the folder are read from it.
            unusable = _read_raw_job_failure(job_path, exc)
            if unusable is None:
                logger.error("job.json invalid: %s", exc)
                return EXIT_CRASHED
            return await _fail(
                domain=unusable.domain,
                fail_stage=unusable.stage,
                code=unusable.code,
                message=unusable.message,
                retryable=unusable.retryable,
                details=unusable.details,
            )
        except Exception as exc:  # noqa: BLE001 - a malformed job.json has no typed error to catch
            # EXIT_CRASHED (not a FAILED terminal) even though a channel now exists -- a
            # malformed job.json means `job.seed`/`job.agent`/etc are not trustworthy enough to
            # build a reportable failure from, and every downstream stage assumes a valid `job`.
            logger.error("job.json invalid: %s", exc)
            return EXIT_CRASHED

        if (unusable := folder_failure(source, job.source.subfolder)) is not None:
            return await _fail(
                domain=unusable.domain,
                fail_stage=unusable.stage,
                code=unusable.code,
                message=unusable.message,
                retryable=unusable.retryable,
                details=unusable.details,
            )

        execution_manifest = (job.metadata or {}).get("execution_manifest")
        if isinstance(execution_manifest, list) and execution_manifest:
            adapter.set_queued_scenarios(
                entry["execution_key"]
                for entry in execution_manifest
                if isinstance(entry, dict) and isinstance(entry.get("execution_key"), str)
            )
        else:
            adapter.set_planned_scenario_count(job.scenario_count)
        adapter.start_background_loops()

        try:
            broker_socket = await asyncio.to_thread(
                initialize_hosted_compose, job, source
            )
        except BrokerError as exc:
            return await _fail(
                domain=FailureDomain.ENVIRONMENT,
                fail_stage=HarnessStage.VALIDATING_ENVIRONMENT,
                code="compose_bootstrap_failed",
                message=str(exc),
            )
        if broker_socket is not None:
            os.environ["ALK_COMPOSE_BROKER_SOCKET"] = str(broker_socket)

        # Spans are a channel out too (span_secret_values says which values they replace).
        observability.begin(
            job.job_id,
            job.run_id,
            (job.metadata or {}).get("telemetry"),
            secret_values=span_secret_values,
        )

        if job.seed is None:
            logger.warning(
                "job.seed is null; spine §1 guarantees a concrete integer -- using 0"
            )
        job_seed = job.seed if job.seed is not None else 0
        parallelism = resolve_parallelism(job)
        secret_purposes = job_secret_purposes(job)
        # `ProcessRuntimeProvider` deletes `secrets.json` on its FIRST `provision()` call, inside
        # `pool.start()` below -- this capture must happen (and does: `job` is only just now
        # available, but `pool.start()` is still ~50 lines further down) strictly BEFORE that
        # point, same constraint `deps.peek_secret_values()` already satisfies for redaction,
        # above at adapter construction. Alias-preserving so `CallRunnerImpl` can pick e.g.
        # `LIVEKIT_API_KEY` out of the map by name.
        target_provider_secret_values = deps.peek_target_provider_secret_values(
            secret_purposes
        )
        # Platform simulator credentials arrive through simulator-secrets.json, not the
        # customer-controlled secrets.json. Preserve that separately loaded channel all the way
        # into CallRunnerContext. Any legacy simulator-purpose refs are merged first so the
        # platform channel wins on alias collisions and cannot be overridden by a submitted job.
        simulator_provider_secret_values = {
            **deps.peek_simulator_provider_secret_values(secret_purposes),
            **simulator_secret_values,
        }
        adapter.configure_artifacts(
            job.artifacts
        )  # level table + budget, now that job.json is known.
        adapter.set_certification_metadata(
            (job.metadata or {}).get("certification")
        )  # campaign provenance echo for the terminal event.

        adapter.stage_changed(HarnessStage.VALIDATING_ENVIRONMENT)
        await adapter.aflush_events()

        # Bundle authoring is not this module's (see the class docstrings above) -- injected.
        try:
            manifest, bundle_dir = await asyncio.to_thread(
                deps.bundle_source.load,
                job,
                source=source,
                work_directory=work_directory,
            )
        except BundleUnavailableError as exc:
            return await _fail(
                domain=FailureDomain.ENVIRONMENT,
                fail_stage=HarnessStage.VALIDATING_ENVIRONMENT,
                code=exc.code,
                message=exc.message,
            )
        close_actor_files(bundle_dir)

        if (manifest.metadata or {}).get("generic_harness") == "v1":
            from .certification import (
                CertificationGateError,
                verify_runtime_certification,
                requires_chat_ingress,
            )

            try:
                certificate = await asyncio.to_thread(
                    verify_runtime_certification,
                    work_directory / "runtime-validation.json",
                    bundle_digest=manifest.digest,
                    source_digest=manifest.provenance.source_digest,
                    chat_ingress_required=requires_chat_ingress(job, bundle_dir),
                )
            except CertificationGateError as exc:
                return await _fail(
                    domain=FailureDomain.ENVIRONMENT,
                    fail_stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    code=exc.code,
                    message=exc.message,
                )
            await adapter.log(
                level="info",
                message=(
                    "generic harness certification accepted: "
                    f"fingerprint={certificate.fingerprint}; "
                    f"source={certificate.source.digest}; "
                    f"bundle={certificate.compiler.bundle_digest}; "
                    f"scenarios={certificate.checks.scenario_setup_ready}; "
                    f"tools={certificate.checks.tool_contract}; "
                    f"limitations={len(certificate.limitations)}"
                ),
            )

        # 2. Preflight -- BEFORE any provision (§2e). `parallelism` is the RAW requested value
        # (never clamped), so an out-of-1..8 W fails HERE with `parallelism_out_of_range`, per
        # §2e.7, rather than being silently laundered into a valid one.
        try:
            require_deferred_agent_settings(manifest, target_provider_secret_values)
            await asyncio.to_thread(
                preflight_bundle,
                bundle_dir,
                manifest,
                parallelism=parallelism,
                secret_refs=secret_purposes,
                allow_compose=broker_socket is not None,
                policy_endpoint=bool((job.metadata or {}).get("policy_endpoint")),
            )
        except PreflightError as exc:
            return await _fail(
                domain=FailureDomain.ENVIRONMENT,
                fail_stage=HarnessStage.VALIDATING_ENVIRONMENT,
                code=exc.code,
                message=exc.message,
            )

        # cancel/fence check at the post-preflight stage boundary.
        if cancel_requested():
            return await _canceled()

        provider = (
            ComposeBrokerClient(broker_socket)
            if manifest.runtime.kind is RuntimeKindV2.COMPOSE
            and broker_socket is not None
            else deps.build_provider(capabilities, transport)
        )
        pool = WorldPool(
            provider,
            bundle=manifest,
            source=source,
            bundle_dir=bundle_dir,
            work_directory=work_directory,
            instances=parallelism,
            outbound=adapter,
        )
        try:
            await pool.start()
        except (ob.HostedFencedError, ob.HostedAttemptSupersededError):
            # defensive -- nothing today routes a channel error through `pool.start()`, but a
            # fenced attempt must never fall into the bare `Exception` handler below and get a
            # terminal FAILED event synthesized for it.
            await _bounded_close()
            return EXIT_FENCED
        except ob.HostedChannelFailedError as exc:
            # `_fail` closes the pool itself now, AFTER the terminal event (via `_finish`) --
            # closing here first was the same close-before-terminal inversion that the terminal -> drain -> close ordering fixes elsewhere.
            return await _fail(
                domain=FailureDomain.PLATFORM_SYNC,
                fail_stage=HarnessStage.VALIDATING_SCENARIOS,
                code="scenario_preallocation_failed",
                message=str(exc),
            )
        except ProcessRuntimeError as exc:
            # §2f's own CARRIED domain (never the flattened `infrastructure`/"provision_failed"
            # every provisioning failure used to get), stage `building_environment` per §2f.
            if adapter.is_fenced:
                await _bounded_close()
                return EXIT_FENCED
            detection = analyze_blocked_egress(
                allowed_hosts=effective_egress_allowed_hosts(job),
                proxy_blocked_hosts=(
                    provider.blocked_egress_hosts()
                    if hasattr(provider, "blocked_egress_hosts")
                    else ()
                ),
                texts=(str(exc),),
            )
            if detection.confirmed_hosts:
                egress_failure = egress_blocked_failure(
                    detection.confirmed_hosts, stage=HarnessStage.BUILDING_ENVIRONMENT
                )
                return await _fail(
                    domain=egress_failure.domain,
                    fail_stage=egress_failure.stage,
                    code=egress_failure.code,
                    message=egress_failure.message,
                    retryable=egress_failure.retryable,
                    details=egress_failure.details,
                )
            message = str(exc)
            details: dict[str, Any] | None = None
            if detection.note_hosts:
                message = append_egress_blocked_note(
                    message,
                    detection.note_hosts,
                    stage=HarnessStage.BUILDING_ENVIRONMENT,
                    max_length=2000,
                )
                details = {"blocked_egress_notes": list(detection.note_hosts)}
            return await _fail(
                domain=_process_runtime_error_domain(exc),
                fail_stage=HarnessStage.BUILDING_ENVIRONMENT,
                code=_section_2f_code(exc.code),
                message=message,
                details=details,
            )
        except Exception as exc:  # noqa: BLE001 - genuinely untyped -> infrastructure is the honest default
            if adapter.is_fenced:
                await _bounded_close()
                return EXIT_FENCED
            return await _fail(
                domain=FailureDomain.INFRASTRUCTURE,
                fail_stage=HarnessStage.BUILDING_ENVIRONMENT,
                code=_section_2f_code("provision_failed"),
                message=f"provision_failed: {exc}",
            )

        # baseline_frozen + parallelism_degraded from build.json. The whole
        # block is guarded -- a malformed build.json value must degrade to a `log`, never kill a
        # run that has already provisioned real worlds.
        degrade_emitted = False
        try:
            build_output = await asyncio.to_thread(load_build_output, work_directory)
        except WorldFactoryError:
            build_output = {}
        try:
            for store in build_output.get("stores", []):
                if store.get("baseline_reference"):
                    adapter.baseline_frozen(
                        inputs_digest=str(store.get("inputs_digest", "")),
                        baseline_ref=str(store.get("baseline_reference", "")),
                    )
            requested = int(build_output.get("requested_parallelism") or parallelism)
            degrade_events = build_output.get("degrade_events")
            if isinstance(degrade_events, list) and degrade_events:
                # C4 v1.3 §2 forward transport: emit ONE `parallelism_degraded` event per
                # ledger entry, in causal (list) order -- `requested` the attempt constant,
                # `effective` the entry's `to_w`, `reason` the entry's reason. Emission is
                # ONE-SHOT (§2 / C2 §6 emission split): the ledger is read ONCE here at
                # entrypoint emission; post-emission ledger updates are NOT re-emitted (they
                # surface via the scheduler's sick-world path). The mapper enforces the two
                # invariants (effective strictly decreasing, <=1 event per reason) and the
                # `1 <= effective < requested` bound over the WHOLE list before any emit, and
                # rejects `port_not_consumable`/any non-`DegradeReason` string (D28) -- a
                # violation raises and is routed to a `log` below, never a partial/mis-routed
                # emit.
                for effective, reason in degrade_events_to_emit(
                    degrade_events, requested=requested
                ):
                    adapter.parallelism_degraded(
                        requested=requested, effective=effective, reason=reason
                    )
                    degrade_emitted = True
            elif build_output.get("degrade_reason"):
                # C4 §2 missing-list fallback: no `degrade_events` list (a snapshot where the
                # v2 emitter is ahead of Track B's list writer, so only the legacy scalar
                # fields are present) -- fall back to them and still emit today's
                # `fixed_port`/`conformance_gate_failed` event, NEVER nothing.
                degrade_reason = build_output["degrade_reason"]
                effective = int(build_output.get("effective_parallelism") or 1)
                # `ParallelismDegradedPayload` requires `1 <= effective < requested` --
                # `fixed_port` is recorded at `instances == 1` too (provider-side gap), where
                # `effective == requested == 1` is not representable as a degrade at all.
                if effective < requested:
                    adapter.parallelism_degraded(
                        requested=requested,
                        effective=effective,
                        reason=str(degrade_reason),
                    )
                    degrade_emitted = True
                else:
                    await adapter.log(
                        level="warning",
                        message=(
                            f"degrade recorded ({degrade_reason}) with requested==effective=="
                            f"{requested}; no parallelism_degraded event is representable"
                        ),
                    )
        except Exception as exc:  # noqa: BLE001 - malformed build.json must never crash a live run
            await adapter.log(
                level="warning",
                message=f"build.json degrade/baseline block malformed: {exc}",
            )
        # `pool.effective_size` is the ground truth for how many worlds actually exist --
        # if it's short of what was requested and build.json's own `degrade_reason` didn't already
        # announce it (a runtime degrade build.json doesn't record), say so loudly rather
        # than silently.
        if not degrade_emitted and pool.effective_size < parallelism:
            await adapter.log(
                level="warning",
                message=(
                    f"world pool effective_size={pool.effective_size} < requested "
                    f"parallelism={parallelism}, but build.json recorded no representable "
                    "degrade_reason"
                ),
            )
        await adapter.aflush_events()

        # cancel/fence check at the post-provision stage boundary.
        if cancel_requested():
            return await _canceled()

        # 3. Scenario pre-allocation (spine §5 step 3.5). Generation is not this module's; the
        # pre-allocation CLIENT (ScenariosClient) is.
        adapter.stage_changed(HarnessStage.VALIDATING_SCENARIOS)
        await adapter.aflush_events()
        world_factory = (
            ObservationWorldFactory(bundle_dir)
            if manifest.runtime.kind is RuntimeKindV2.COMPOSE
            else deps.build_world_factory(
                work_directory,
                bundle_dir,
                surface_lookup=getattr(provider, "world_surface", None),
            )
        )
        # An injected `ScenarioSource` (every test, every future caller) always wins -- the real
        # bundle-reading adapter (scenario_source.py) only steps in when the default
        # `NotWiredScenarioSource` is still in place AND the bundle actually carries a `scenarios/`
        # directory (the LAYOUT DECISION's presence test). A bundle without one keeps the existing
        # typed `ScenarioSourceNotWired` failure below -- no regression for a job whose scenarios
        # are not generated yet.
        scenario_source = deps.scenario_source
        if isinstance(scenario_source, NotWiredScenarioSource) and bundle_has_scenarios(
            bundle_dir
        ):
            scenario_source = BundleScenarioSource(
                framework_folders=_framework_folders(
                    job,
                    manifest,
                    source=source,
                    bundle_dir=bundle_dir,
                    work_directory=work_directory,
                )
            )
        try:
            scenarios = await scenario_source.build(
                job,
                manifest,
                scenarios_client,
                pool=pool,
                world_factory=world_factory,
                bundle_dir=bundle_dir,
            )
        except (ob.HostedFencedError, ob.HostedAttemptSupersededError):
            # `ScenariosClient._post` re-raises these after latching `channel_state` -- a fence
            # here must exit 3 with no terminal event, never fall through to the generic handler.
            await _bounded_close()
            return EXIT_FENCED
        except ob.HostedChannelFailedError as exc:
            # `ScenariosClient._post` has already latched `channel_state` by the time this branch
            # runs -- `emit_terminal` still spools the terminal locally (it never touches the
            # network), but the drain that would flush it inherits the same latched channel and can
            # never deliver. `_finish` detects exactly this (the terminal's own spool sequence never
            # gets acked) and reports it honestly rather than claiming a flush that cannot happen.
            return await _fail(
                domain=FailureDomain.PLATFORM_SYNC,
                fail_stage=HarnessStage.VALIDATING_SCENARIOS,
                code="scenario_preallocation_failed",
                message=str(exc),
            )
        except (ScenarioSourceNotWired, ScenarioPreallocationError) as exc:
            if adapter.is_fenced:
                await _bounded_close()
                return EXIT_FENCED
            return await _fail(
                domain=FailureDomain.PLATFORM_SYNC,
                fail_stage=HarnessStage.VALIDATING_SCENARIOS,
                code="scenario_preallocation_failed",
                message=str(exc),
            )
        except AgentDocumentFailed as exc:
            # A folder build whose agent document could not be made fails with the real error: the
            # platform gets a terminal failure and no document, not a registration without one.
            if adapter.is_fenced:
                await _bounded_close()
                return EXIT_FENCED
            return await _fail(
                domain=FailureDomain.AGENT,
                fail_stage=HarnessStage.VALIDATING_SCENARIOS,
                code=exc.code,
                message=exc.message,
            )
        except ScenarioDocumentInvalid as exc:
            # A scenario document that will not even compile is a generation-stage content defect
            # (deterministic on retry), never a transport failure -- same rationale as
            # `_SCENARIO_ENTRY_INVALID_CODE`'s other use below, reused rather than inventing a new
            # code for the same pair of (domain, stage).
            if adapter.is_fenced:
                await _bounded_close()
                return EXIT_FENCED
            return await _fail(
                domain=FailureDomain.ENVIRONMENT,
                fail_stage=HarnessStage.VALIDATING_SCENARIOS,
                code=_SCENARIO_ENTRY_INVALID_CODE,
                message=str(exc),
            )

        # Defense against a malformed scenario entry (K1) reaching the scheduler, which reads
        # `scenario_key`/`sub_goals`/`setup`/`ready` with plain attribute access and would raise
        # AttributeError instead of failing the job cleanly.
        scenario_defect = _validate_scenarios(scenarios)
        if scenario_defect is not None:
            if adapter.is_fenced:
                await _bounded_close()
                return EXIT_FENCED
            return await _fail(
                domain=FailureDomain.ENVIRONMENT,
                fail_stage=HarnessStage.VALIDATING_SCENARIOS,
                code=_SCENARIO_ENTRY_INVALID_CODE,
                message=scenario_defect,
            )

        adapter.set_queued_scenarios(scenario.scenario_key for scenario in scenarios)

        # Authoring is a terminal preparation step. A later user-submitted Run
        # carries the immutable execution manifest that selects scenarios and
        # expands trials; only those jobs may enter the scheduler.
        if isinstance(scenario_source, BundleScenarioSource) and not (
            job.metadata or {}
        ).get("execution_manifest"):
            return await _finish(HarnessStage.COMPLETED, complete=True)

        # cancel/fence check at the post-pre-allocation stage boundary.
        if cancel_requested():
            return await _canceled()

        # 5/6. Scheduler wiring.
        adapter.stage_changed(HarnessStage.RUNNING)
        await adapter.aflush_events()
        call_runner_context = CallRunnerContext(
            job=job,
            bundle_dir=bundle_dir,
            work_directory=work_directory,
            evidence_seam=manifest.runtime.evidence_seam,
            target_provider_secret_values=target_provider_secret_values,
            simulator_provider_secret_values=simulator_provider_secret_values,
            attempt_number=capabilities.attempt_number,
            source_directory=source,
            usage_reporter=usage_reporter,
            stop_requested=cancel_requested,
            call_connected=lambda scenario_key, provider_call_id: (
                adapter.call_connected(
                    scenario_key=scenario_key, provider_call_id=provider_call_id
                )
            ),
            call_monitor=lambda scenario_key, provider, listen_url, expires_at: adapter.call_monitor(
                scenario_key=scenario_key,
                provider=provider,
                listen_url=listen_url,
                expires_at=expires_at,
            ),
            call_monitor_livekit=lambda scenario_key, room_name, livekit_url, expires_at: adapter.call_monitor(
                scenario_key=scenario_key,
                provider=ob.CallMonitorProvider.LIVEKIT,
                room_name=room_name,
                livekit_url=livekit_url,
                expires_at=expires_at,
            ),
            scenario_turn=adapter.scenario_turn,
            monotonic_clock=deps.monotonic_clock,
        )
        from .benchmark_world_dispatch import (
            _compute_verifier_source_digest,
            _verify_expected_suite_digest,
            build_hosted_benchmark_agent_driver,
            build_hosted_tau2_user_simulator_driver,
            is_benchmark_world_release,
        )

        try:
            call_runner = deps.build_call_runner(adapter, call_runner_context)
        except CallAborted as exc:
            return await _fail(
                domain=_domain_for(exc.code),
                fail_stage=HarnessStage.RUNNING,
                code=exc.code,
                message=str(exc),
            )
        except (ValueError, ValidationError) as exc:
            return await _fail(
                domain=FailureDomain.AGENT,
                fail_stage=HarnessStage.RUNNING,
                code="target_protocol_error",
                message=f"call_runner_config_invalid: {type(exc).__name__}",
            )
        benchmark_release_path = (
            bundle_dir if is_benchmark_world_release(bundle_dir) else None
        )
        benchmark_suite_path: Path | None = None
        benchmark_expected_suite_digest: str | None = None
        benchmark_agent_driver = None
        benchmark_user_simulator_driver = None
        if benchmark_release_path is not None:
            candidate_suite = bundle_dir / "suite_release.tar.gz"
            if candidate_suite.is_file():
                benchmark_suite_path = candidate_suite
            elif (bundle_dir / "scenarios").is_dir() or (
                bundle_dir / "user_simulator"
            ).is_dir():
                benchmark_suite_path = bundle_dir
            pinned_suite_digest = (
                getattr(job, "benchmark_suite_digest", None)
                or getattr(job, "suite_digest", None)
                or None
            )
            if benchmark_suite_path is not None and (
                benchmark_suite_path.is_file()
                or (benchmark_suite_path / "suite_release.tar.gz").is_file()
                or (benchmark_suite_path / "verifier").exists()
            ):
                computed_suite_digest = _compute_verifier_source_digest(
                    benchmark_suite_path
                )
                if pinned_suite_digest is not None:
                    _verify_expected_suite_digest(
                        benchmark_suite_path,
                        str(pinned_suite_digest),
                        actual_source_digest=computed_suite_digest,
                    )
                    benchmark_expected_suite_digest = str(pinned_suite_digest)
                else:
                    benchmark_expected_suite_digest = computed_suite_digest
            elif pinned_suite_digest is not None:
                benchmark_expected_suite_digest = str(pinned_suite_digest)
            benchmark_agent_driver = build_hosted_benchmark_agent_driver(
                call_runner,
                scenarios=scenarios,
                agent_instructions=_agent_instructions(job, bundle_dir),
            )
            benchmark_user_simulator_driver = build_hosted_tau2_user_simulator_driver(
                call_runner
            )
        rl_attempt: int | None = None
        if isinstance(getattr(job, "metadata", None), dict):
            raw_pe = job.metadata.get("policy_endpoint")
            raw_rl_attempt = (
                raw_pe.get("rl_attempt")
                if isinstance(raw_pe, dict) and raw_pe.get("rl_attempt") is not None
                else job.metadata.get("rl_attempt")
            )
            if isinstance(raw_rl_attempt, int) and not isinstance(raw_rl_attempt, bool) and raw_rl_attempt >= 1:
                rl_attempt = raw_rl_attempt
        scheduler = HostedScheduler(
            pool=pool,
            world_factory=world_factory,
            call_runner=call_runner,
            outbound=adapter,
            job_seed=job_seed,
            require_tool_workflow=job.require_tool_workflow,
            cancel_requested=cancel_requested,
            judge=functools.partial(
                _judge_sub_goal, agent_instructions=_agent_instructions(job, bundle_dir)
            ),
            joint_judge=functools.partial(
                _judge_sub_goals_jointly,
                agent_instructions=_agent_instructions(job, bundle_dir),
            ),
            worker_processes=_worker_processes(bundle_dir),
            worker_names=contract_worker_names(bundle_dir),
            benchmark_release_path=benchmark_release_path,
            benchmark_suite_path=benchmark_suite_path,
            benchmark_expected_suite_digest=benchmark_expected_suite_digest,
            benchmark_agent_driver=benchmark_agent_driver,
            benchmark_user_simulator_driver=benchmark_user_simulator_driver,
            rl_attempt=rl_attempt,
        )
        result: RunResult = await scheduler.run(scenarios)

        # 7. Terminal + exit codes. Terminal -> drain -> close (bounded), never close() first
        # (a canceled run deletes only its provider targets before the terminal; see `_canceled`).
        if cancel_state.requested():
            return await _canceled(scheduler_result=(scheduler, result))
        if result.aborted is not None:
            # v1.14 §5.4 pass-through: `result.aborted.domain`/`.code` carry straight through, not
            # flattened to a fixed infrastructure/world_pool_exhausted pair -- the scheduler already
            # resolves whether every world failed on the SAME never-retried §2f code (environment
            # or agent domain) or a mixed set (`world_pool_exhausted`/`infrastructure`), and this
            # just reports that verdict unchanged.
            return await _finish(
                HarnessStage.FAILED,
                failure={
                    "domain": result.aborted.domain,
                    "stage": HarnessStage.RUNNING.value,
                    "code": result.aborted.code,
                    "message": result.aborted.message,
                },
                # The scheduler has emitted the errored receipt plus synthesized skipped
                # receipts for every scenario before reaching this branch. "complete" is an
                # evidence-delivery property, not a success flag: only cancellation may submit
                # an intentionally partial manifest.
                complete=True,
                scheduler_result=(scheduler, result),
            )
        # `complete: true` only on a genuine, nothing-cut-short COMPLETED terminal.
        return await _finish(
            HarnessStage.COMPLETED, complete=True, scheduler_result=(scheduler, result)
        )
    finally:
        await adapter.stop_background_loops()
        if pool is not None:
            try:
                await (
                    pool.close()
                )  # idempotent backstop for any path above that missed one.
            except Exception:  # noqa: BLE001 - a finally must never mask the real exit path
                logger.exception("pool.close() failed in the run_job finally backstop")
        if call_runner is not None:
            close_call_runner = getattr(call_runner, "close", None)
            if callable(close_call_runner):
                try:
                    result = close_call_runner()
                    if hasattr(result, "__await__"):
                        await result
                except Exception:  # noqa: BLE001 - cleanup must never mask the real exit path
                    logger.exception(
                        "call runner close failed in the run_job finally backstop"
                    )
        restore_sigterm()


# =================================================================================================
# CLI -- spine §0 step 5's frozen invocation line:
# `python -m fi.alk.harness.hosted_entrypoint /work/job.json --source /work/source --output
# /work/artifacts`
# =================================================================================================


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="alk-harness-worker")
    parser.add_argument("job", type=Path, help="typed HarnessJob JSON (/work/job.json)")
    parser.add_argument(
        "--source", required=True, type=Path, help="/work/source checkout root"
    )
    parser.add_argument("--output", required=True, type=Path, help="/work/artifacts")
    args = parser.parse_args(argv)
    from .grounding import publish_source_root

    # A `file:` source may cite the agent's own source: every proof this process runs reads it from here.
    publish_source_root(args.source)
    try:
        establish_isolation()
    except IsolationUnavailable as exc:
        # Infrastructure, not the agent: the platform retries within its attempt budget.
        print(f"IsolationUnavailable: {exc}", file=sys.stderr, flush=True)
        return EXIT_CRASHED
    try:
        return asyncio.run(run_job(args.job, args.source, args.output))
    finally:
        observability.end()


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "CANCEL_SIGNAL_PATH",
    "EXIT_BOOT_FAILURE",
    "EXIT_CRASHED",
    "EXIT_FENCED",
    "EXIT_OK",
    "EXIT_TERMINAL_UNDELIVERED",
    "BundleSource",
    "BundleUnavailableError",
    "CallRunnerNotWired",
    "CancelState",
    "DefaultBundleSource",
    "HostedEntrypointDeps",
    "NotWiredCallRunner",
    "NotWiredScenarioSource",
    "OutboundAdapter",
    "ProcessWorldFactory",
    "ScenarioPreallocationError",
    "ScenarioSource",
    "ScenarioSourceNotWired",
    "ScenariosClient",
    "WorldFactoryError",
    "degrade_events_to_emit",
    "install_sigterm_handler",
    "job_secret_purposes",
    "load_build_output",
    "load_job",
    "main",
    "peek_secret_values",
    "resolve_parallelism",
    "row_counts_for_capability",
    "run_job",
]
