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
import os
import random
import re
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from pydantic import ValidationError

from ..providers.agent import _redact
from . import observability
from . import outbound as ob
from .outbound import peek_secret_values
from . import user_files
from .actors import ACTOR_RULES_FILE, ACTORS_FILE
from .artifact_masking import mask_artifact, mask_call_content
from .backends import GOOGLE_ADK_APPROVAL_ENV
from .bundle import CapabilityProtocol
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
from .secrets import mark_controller_process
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
from .agent_skills import job_skills
from .job import (
    CUA_ENDPOINT,
    ArtifactLevel,
    ExecutionMode,
    FailureCause,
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
    Inv2CanaryError,
    ProcessRuntimeError,
    ProcessRuntimeProvider,
    RuntimeEndpoint,
    build_output_path,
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
        "ALK_HARNESS_THINKING_LEVEL",
        "ALK_JUDGE_MODE",
        "AGENTCC_API_KEY",
        "AGENTCC_BASE_URL",
        "ALK_VERTEX_LOCATION",
        "CARTESIA_API_KEY",
        "DEEPGRAM_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "HARNESS_BACKGROUND_NOISE_VOLUME",
        "HARNESS_CALLER_BARGE_IN_RATE",
        # Observe configuration: the platform's own account, never the customer's.
        "HARNESS_OBSERVABILITY",
        "HARNESS_OBSERVABILITY_API_KEY",
        "HARNESS_OBSERVABILITY_PROJECT",
        "HARNESS_OBSERVABILITY_SECRET_KEY",
        "HARNESS_OBSERVABILITY_URL",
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
    from .credentials import release_overridden_model_provider_names
    from .secrets import process_secret_environment_names, target_provider_environment

    required = manifest.metadata.get("deferred_agent_settings", [])
    supplied = process_secret_environment_names(
        name
        for name, value in target_provider_environment(target_values).items()
        if value.strip()
    )
    missing = sorted(set(required) - supplied)
    deferred_model = manifest.metadata.get("deferred_agent_model")
    if missing and isinstance(deferred_model, Mapping):
        raw_setting = deferred_model.get("setting")
        raw_provider = deferred_model.get("provider")
        missing = release_overridden_model_provider_names(
            missing,
            customer_supplied=supplied,
            model_setting=raw_setting if isinstance(raw_setting, str) else "",
            model_provider=raw_provider if isinstance(raw_provider, str) else "",
        )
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
    normalized = observability.normalize_platform_observability_aliases(
        {
            str(alias): str(value)
            for alias, value in raw.items()
            if value not in (None, "")
        }
    )
    return {
        alias: value
        for alias, value in normalized.items()
        if alias in _SIMULATOR_SECRET_ALIASES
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
    """Under per-user isolation, the bundle's actor files, private ground truth, and scenarios
    become the harness's own, mode 0600/0700: actors and deterministic verifiers run in the
    harness's process, which still reads them, and no customer process can. Without it nothing
    changes."""
    if isolation_mode() is not IsolationMode.PER_USER:
        return
    uid, gid = os.geteuid(), os.getegid()
    for name in (ACTORS_FILE, ACTOR_RULES_FILE):
        path = bundle_dir / name
        if path.is_symlink() or not path.is_file():
            continue
        chown(path, uid, gid)
        path.chmod(0o600)
    locked_any_tree = False
    for tree_name in ("private", "scenarios"):
        tree_dir = bundle_dir / tree_name
        if tree_dir.is_symlink() or not tree_dir.is_dir():
            continue
        locked_any_tree = True
        chown(tree_dir, uid, gid)
        tree_dir.chmod(0o700)
        for entry in tree_dir.rglob("*"):
            if entry.is_symlink():
                continue
            chown(entry, uid, gid)
            if entry.is_dir():
                entry.chmod(0o700)
            elif entry.is_file():
                entry.chmod(0o600)
    if locked_any_tree and not bundle_dir.is_symlink() and bundle_dir.is_dir():
        chown(bundle_dir, uid, gid)
        bundle_dir.chmod(0o700)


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
    path = build_output_path(work_directory)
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
_CONTAINER_AGENT_CONNECTORS = frozenset(
    {"container_agent", "container_image", "docker_image"}
)


def _is_container_agent_configured(job: HarnessJob | None = None) -> bool:
    """Return True when Sandbox B container-agent routing is configured via env or connector."""
    if os.environ.get("ALK_CONTAINER_AGENT_URL", "").strip():
        return True
    if job is not None:
        connector = (
            str(getattr(getattr(job, "agent", None), "connector", "") or "")
            .strip()
            .lower()
        )
        if connector in _CONTAINER_AGENT_CONNECTORS:
            return True
    return False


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
    if _is_container_agent_configured(context.job):
        from .container_agent_call_runner import ContainerAgentCallRunner

        return ContainerAgentCallRunner.from_env(adapter=adapter, context=context)
    modality = _bundle_contract_modality(context.bundle_dir)
    if connector in {"retell_chat", "http", "chat_endpoint"}:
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
        flush_window_seconds: float = ob.FLUSH_WINDOW_SECONDS,
        inline_flush_grace_seconds: float = 0.05,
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
        self._receipt_dropped_digests: set[str] = set()
        # Uploads the platform did not take, kept (as the offline mirror keeps them) to be tried again before a
        # receipt drops one and before the final manifest: a backend restarted mid-run comes back within a minute.
        # Stores `None` for bytes once the offline `.bin` mirror is written so queued retries do not pin gigabytes
        # in RAM; keeps the bytes in memory only if writing the mirror failed.
        self._failed_uploads: dict[
            str, tuple[bytes | Path | None, ob.ArtifactKind, str | None]
        ] = {}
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
        self._inline_flush_grace_seconds = inline_flush_grace_seconds
        self._flush_thread_lock = threading.Lock()
        self._flush_lock: asyncio.Lock | None = None
        self._flush_lock_loop: asyncio.AbstractEventLoop | None = None
        self._flush_requested = False
        self._bg_flush_dirty = False
        self._bg_flush_task: asyncio.Task[None] | None = None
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
        # Per-attempt budget tracker (each attempt's guest starts at 0, matching the platform).
        # `protected_evidence_bytes` comes from `job.artifacts` once job.json is parsed (see
        # `configure_artifacts`), reserving a share of the attempt budget for tier-0 evidence.
        # `recording_headroom_bytes` stays 0 -- this adapter has no visibility into how many
        # scenarios are still to run (or how large their recordings will be) at construction time,
        # unlike the scheduler; sizing it here would be a guess dressed up as enforcement.
        self._budget_tracker = ob.ArtifactBudgetTracker(
            self._artifacts_policy.max_artifact_bytes,
            protected_evidence_bytes=self._artifacts_policy.protected_evidence_bytes,
        )
        # `would_admit` (check) and `record` (reserve) must run as one atomic step -- two
        # concurrent scenarios at W>1 racing the same remaining budget could otherwise both pass
        # the check against a snapshot neither has updated yet.
        self._artifact_budget_lock = asyncio.Lock()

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

    @staticmethod
    def _hash_bytes_sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _hash_file_sha256(path: Path, *, chunk_size: int = 65536) -> tuple[str, int]:
        hasher = hashlib.sha256()
        total = 0
        with path.open("rb") as stream:
            while True:
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                hasher.update(chunk)
                total += len(chunk)
        return hasher.hexdigest(), total

    def _persist_offline_artifact(
        self,
        *,
        digest: str,
        data: bytes | None,
        kind: ob.ArtifactKind,
        scenario_key: str | None,
        source_path: Path | None = None,
        size: int | None = None,
    ) -> bool:
        root = self._spool.root / "artifacts"
        body_path = root / f"{digest}.bin"
        temporary = root / f".{digest}.{uuid.uuid4().hex}.tmp"
        try:
            root.mkdir(parents=True, exist_ok=True)
            head_bytes = b""
            actual_size = size if size is not None else (len(data) if data is not None else 0)
            if source_path is not None and data is None:
                if not body_path.exists():
                    copied = 0
                    with source_path.open("rb") as reader, temporary.open("wb") as stream:
                        while True:
                            chunk = reader.read(65536)
                            if not chunk:
                                break
                            if not head_bytes:
                                head_bytes = chunk[:64]
                            stream.write(chunk)
                            copied += len(chunk)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.chmod(temporary, 0o600)
                    os.replace(temporary, body_path)
                    actual_size = copied
                else:
                    with source_path.open("rb") as reader:
                        head_bytes = reader.read(64)
                    if size is None:
                        actual_size = source_path.stat().st_size
            else:
                assert data is not None
                head_bytes = data[:64]
                actual_size = len(data)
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
                    "size": actual_size,
                    "content_type": ob._artifact_content_type(kind, head_bytes),
                    "scenario_key": scenario_key,
                },
            )
            return True
        except OSError as exc:
            logger.warning("offline artifact mirror failed for %s: %s", digest, exc)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return False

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
        self._budget_tracker = ob.ArtifactBudgetTracker(
            policy.max_artifact_bytes,
            protected_evidence_bytes=policy.protected_evidence_bytes,
        )

    def arm_flush_window(self) -> None:
        if self._flush_window_start is None:
            self._flush_window_start = time.monotonic()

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

    def acknowledged(self, artifact_id: str) -> bool:
        return artifact_id.removeprefix("sha256:") in self._uploaded_digests

    def _acked(self, digest: str) -> None:
        """The platform holds it now: drop the queued bytes and the offline copy. A digest a receipt already
        left out stays mirrored, since offline replay is what links it to that call."""
        self._uploaded_digests.add(digest)
        self._failed_uploads.pop(digest, None)
        if digest in self._receipt_dropped_digests:
            return
        root = self._spool.root / "artifacts"
        # Unlink .json first and abort before .bin on OSError: platform offline replay opens .bin
        # for every .json it finds, so an orphan .json without its .bin would crash replay.
        for path in (root / f"{digest}.json", root / f"{digest}.bin"):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    "offline artifact mirror not removed for %s: %s", digest, exc
                )
                return

    def _record_channel_error(self, exc: Exception) -> None:
        if isinstance(exc, ob.HostedFencedError):
            self._fenced_error = self._fenced_error or exc
        else:
            self._channel_failed_error = self._channel_failed_error or exc
        logger.error("outbound channel latched: %s", exc)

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
            self._channel_state.latch(exc)
            self._record_channel_error(exc)
            return None

    # -- events -------------------------------------------------------------------------------

    def _emit_event(
        self,
        *,
        stage: HarnessStage,
        type_: ob.OutboundEventType,
        payload: dict[str, Any],
    ) -> None:
        if self.is_fenced:
            return  # "stop emitting" -- no event of any type once fenced.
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
                stage.value,
            )
            return
        event_id = f"event_{uuid.uuid4().hex}"
        record = self._event_builder(
            event_id=event_id,
            emitted_at=self._clock(),
            stage=stage,
            type=type_,
            payload=payload,
        )
        spooled = self._spool.append(record)
        if type_ is ob.OutboundEventType.TERMINAL:
            self._terminal_sequence = spooled.sequence
        self._current_stage = stage

    async def _aemit_event(
        self,
        *,
        stage: HarnessStage,
        type_: ob.OutboundEventType,
        payload: dict[str, Any],
    ) -> None:
        # the spool append fsyncs the file AND its directory -- routed off the event loop so
        # it never stalls every other concurrently-running scenario at W>1.
        await asyncio.to_thread(
            self._emit_event, stage=stage, type_=type_, payload=payload
        )

    def stage_changed(self, to: HarnessStage) -> None:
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

    def _get_flush_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._flush_lock is None or self._flush_lock_loop is not loop:
            self._flush_lock = asyncio.Lock()
            self._flush_lock_loop = loop
        return self._flush_lock

    def flush_events(
        self, *, deadline: float | None = None
    ) -> ob.EventsFlushResult | None:
        with self._flush_thread_lock:
            return self._guarded(lambda: self._events.flush(deadline=deadline))

    async def aflush_events(self, *, deadline: float | None = None) -> None:
        self._flush_requested = True
        async with self._get_flush_lock():
            if not self._flush_requested and not self._spool.pending_since_watermark():
                return
            self._flush_requested = False
            result = await asyncio.to_thread(self.flush_events, deadline=deadline)
            # a rejected event's own payload never reaches the platform any other way -- surface
            # it via a `log` event (error) and keep the bytes recoverable as a `log`-kind artifact,
            # keyed off `dropped_records` (captured before the spool physically drops them).
            if result is None or not result.rejected:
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
                await self.log(
                    level="error",
                    message=(
                        f"event sequence={sequence} rejected by the platform: "
                        f"{entry.get('code', 'unknown')}: {entry.get('message', '')}"
                    ),
                )
                record = dropped_by_sequence.get(sequence)
                if record is not None:
                    await self.upload_artifact(record.body, kind=ob.ArtifactKind.LOG)

    async def _run_background_flush(self) -> None:
        while True:
            self._bg_flush_dirty = False
            await self.aflush_events()
            if self.is_fenced or not self._bg_flush_dirty:
                break

    async def _kick_event_flush(self) -> None:
        self._bg_flush_dirty = True
        task = self._bg_flush_task
        if task is None or task.done():
            task = asyncio.create_task(self._run_background_flush())
            task.add_done_callback(
                lambda done: done.exception() if not done.cancelled() else None
            )
            self._bg_flush_task = task
        try:
            await asyncio.wait_for(
                asyncio.shield(task),
                timeout=self._inline_flush_grace_seconds,
            )
        except asyncio.TimeoutError:
            pass

    # -- OutboundPort (hosted_scheduler.py) ----------------------------------------------------

    async def scenario_started(
        self, *, scenario_key: str, world_index: int, scenario_attempt: int
    ) -> None:
        await self._aemit_event(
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
        await self._kick_event_flush()

    async def call_connected(self, *, scenario_key: str, provider_call_id: str) -> None:
        await self._aemit_event(
            stage=HarnessStage.RUNNING,
            type_=ob.OutboundEventType.CALL_CONNECTED,
            payload={
                "scenario_key": scenario_key,
                "provider_call_id": provider_call_id,
            },
        )
        # Sent while the call is live: a stop checks this call with its provider by id.
        await self._kick_event_flush()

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
            stage=self._current_stage,
            type_=ob.OutboundEventType.LOG,
            payload={"level": level, "message": message},
        )

    async def receipt(self, receipt: ResultReceipt) -> None:
        if self.is_fenced:
            return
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
                    self._receipt_dropped_digests.add(bare)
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
                    if bare is not None:
                        self._receipt_dropped_digests.add(bare)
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
            skill_usage = getattr(receipt.call, "skill_usage", None)
            if skill_usage:
                call["skill_usage"] = dict(skill_usage)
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
            cli_harness = getattr(receipt.call, "cli_harness", None)
            if cli_harness is not None:
                call["cli_harness"] = dict(cli_harness)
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
            failure = self._clean_failure(
                {
                    "domain": receipt.failure.domain,
                    "stage": receipt.failure.stage,
                    "code": receipt.failure.code,
                    "message": receipt.failure.message,
                    **(
                        {"details": receipt.failure.details}
                        if receipt.failure.details is not None
                        else {}
                    ),
                }
            )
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

    def corpus_media_uploader(self) -> Any:
        """Return a ``CorpusMediaUploader`` wired to this adapter's ``upload_artifact``."""
        from .corpora.releases import hosted_media_uploader_for

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        return hosted_media_uploader_for(self, loop=loop)

    async def upload_artifact_file(
        self,
        path: Path,
        *,
        kind: ob.ArtifactKind,
        scenario_key: str | None = None,
        deadline: float | None = None,
    ) -> str | None:
        """Upload a file-backed artifact, streaming its sha256 hash and offline mirror
        off the asyncio event loop without pinning raw bytes in retry memory."""
        return await self.upload_artifact(
            path,
            kind=kind,
            scenario_key=scenario_key,
            deadline=deadline,
        )

    async def upload_artifact(
        self,
        data: bytes | Path,
        *,
        kind: ob.ArtifactKind,
        scenario_key: str | None = None,
        deadline: float | None = None,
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

        source_path: Path | None = data if isinstance(data, Path) else None
        payload: bytes | None = None if source_path is not None else data
        size: int

        if source_path is not None:
            from . import artifact_masking as _am

            if _am._HANDLERS.get(kind) is not None:
                try:
                    raw_bytes = await asyncio.to_thread(source_path.read_bytes)
                    payload = await asyncio.to_thread(
                        mask_artifact, raw_bytes, kind, self._extra_secret_values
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
                digest = await asyncio.to_thread(self._hash_bytes_sha256, payload)
                size = len(payload)
                source_path = None
            else:
                try:
                    digest, size = await asyncio.to_thread(
                        self._hash_file_sha256, source_path
                    )
                except OSError as exc:
                    if self.is_fenced:
                        return None
                    await self.log(
                        level="error",
                        message=(
                            f"artifact upload refused: kind={kind.value}, file unreadable "
                            f"({type(exc).__name__})"
                        ),
                    )
                    return None
        else:
            assert payload is not None
            # Tool content is masked before the digest, so the id, the offline copy, the manifest
            # and the upload are all of the masked bytes. Bytes that can't be masked are not sent.
            # Off the event loop: a large trace takes a measurable fraction of a second.
            try:
                payload = await asyncio.to_thread(
                    mask_artifact, payload, kind, self._extra_secret_values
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
            digest = await asyncio.to_thread(self._hash_bytes_sha256, payload)
            size = len(payload)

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
            if not self._budget_tracker.would_admit(kind, size, digest=digest):
                await self.log(
                    level="error",
                    message=(
                        f"artifact upload refused: budget exhausted (kind={kind.value}, "
                        f"size={size})"
                    ),
                )
                return None
            self._budget_tracker.record(kind, size, digest=digest)
        mirrored = await asyncio.to_thread(
            self._persist_offline_artifact,
            digest=digest,
            data=payload,
            source_path=source_path,
            size=size,
            kind=kind,
            scenario_key=scenario_key,
        )
        if digest not in self._offline_artifact_digests:
            self._offline_artifact_digests.add(digest)
            self._manifest_entries.append(
                {
                    "artifact_id": f"sha256:{digest}",
                    "kind": kind.value,
                    "size": size,
                    "scenario_key": scenario_key,
                }
            )
        if payload is None:
            assert source_path is not None
            try:
                upload_bytes = await asyncio.to_thread(source_path.read_bytes)
            except OSError as exc:
                if self.is_fenced:
                    return None
                await self.log(
                    level="error",
                    message=(
                        f"artifact upload failed ({kind.value}): file unreadable "
                        f"({type(exc).__name__})"
                    ),
                )
                return None
        else:
            upload_bytes = payload
        result = await asyncio.to_thread(
            self._guarded,
            lambda: self._artifacts.upload(
                digest,
                upload_bytes,
                kind=kind,
                scenario_key=scenario_key,
                deadline=deadline,
            ),
        )
        if result is None or result.error is not None:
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
            queued_payload: bytes | Path | None = (
                None
                if mirrored
                else (source_path if source_path is not None else payload)
            )
            self._failed_uploads[digest] = (
                queued_payload,
                kind,
                scenario_key,
            )
            return f"sha256:{digest}"
        self._acked(digest)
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
            queued = self._failed_uploads.get(digest)
            if queued is None:
                # Another receipt's retry took it meanwhile.
                continue
            data, kind, scenario_key = queued
            if data is None or isinstance(data, Path):
                body_path = (
                    data
                    if isinstance(data, Path)
                    else self._spool.root / "artifacts" / f"{digest}.bin"
                )
                try:
                    data = await asyncio.to_thread(body_path.read_bytes)
                except OSError as exc:
                    logger.warning(
                        "queued offline artifact mirror unreadable for %s: %s",
                        digest,
                        exc,
                    )
                    self._failed_uploads.pop(digest, None)
                    continue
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
                    self._acked(digest)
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
        acknowledged = [
            entry for entry in entries if self.acknowledged(entry["artifact_id"])
        ]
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
            entry["kind"] for entry in entries if self.acknowledged(entry["artifact_id"])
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

    def _clean_failure(
        self, failure: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if failure is None:
            return None
        cleaned = dict(failure)
        if isinstance(cleaned.get("code"), str):
            cleaned["code"] = ob.redact_outbound_text(
                cleaned["code"], self._extra_secret_values
            )
        if isinstance(cleaned.get("message"), str):
            # Redact before capping so exact-substring matching sees full values.
            redacted = ob.redact_outbound_text(
                cleaned["message"], self._extra_secret_values
            )
            cleaned["message"] = _cap_failure_message(redacted)
        if cleaned.get("details") is not None:
            cleaned["details"] = mask_call_content(
                cleaned["details"], self._extra_secret_values
            )
        return cleaned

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
        build_path = build_output_path(work_directory)
        build = (
            build_path.read_bytes()
            if build_path.is_file()
            else b'{"status":"build metadata unavailable"}\n'
        )
        cleaned_failure = self._clean_failure(failure)
        result = (
            json.dumps(
                {
                    "stage": stage.value,
                    "failure": cleaned_failure,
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
        failure = self._clean_failure(failure)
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
        self._terminal_emitted = True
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
        self._bg_flush_dirty = False
        while True:
            before = self._spool.watermark()
            await self.aflush_events(deadline=deadline)
            if self.is_fenced or not self._spool.pending_since_watermark():
                break
            if self._spool.watermark() == before or (
                deadline is not None and time.monotonic() >= deadline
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
        self._bg_flush_dirty = False
        while True:
            before = self._spool.watermark()
            await self.aflush_events(deadline=deadline)
            if self.is_fenced or not self._spool.pending_since_watermark():
                break
            if self._spool.watermark() == before or (
                deadline is not None and time.monotonic() >= deadline
            ):
                break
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
    cancel_path: Path = field(default_factory=lambda: Path(CANCEL_SIGNAL_PATH))
    secrets_path: Path = field(default_factory=lambda: SECRETS_PATH)
    simulator_secrets_path: Path = field(default_factory=lambda: SIMULATOR_SECRETS_PATH)
    flush_window_seconds: float = ob.FLUSH_WINDOW_SECONDS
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
    mark_controller_process()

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
        channel_state=channel_state,
    )
    results_client = ob.ResultsClient(
        capabilities, transport, retry_policy=retry_policy, channel_state=channel_state
    )
    artifacts_client = ob.ArtifactsClient(
        capabilities, transport, retry_policy=retry_policy, channel_state=channel_state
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
        flush_window_seconds=deps.flush_window_seconds,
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
        cause: FailureCause | None = None,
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
        if cause is not None:
            failure["cause"] = cause.value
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

        from .releases import HOSTED_AGENT as _HOSTED_AGENT_CONNECTOR

        private_gt_dir = bundle_dir / "private" / "ground_truth"
        has_private_ground_truth = (
            not private_gt_dir.is_symlink() and private_gt_dir.is_dir()
        ) or bool((manifest.metadata or {}).get("materialized_suite"))
        job_connector = str(getattr(job.agent, "connector", "") or "").strip().lower()
        remote_container_agent = (
            bool(os.environ.get("ALK_CONTAINER_AGENT_URL", "").strip())
            and not bool(manifest.processes)
            and not bool((job.metadata or {}).get("code_agent"))
        )
        spawns_customer_code = (
            not remote_container_agent
            and (
                bool(manifest.processes)
                or bool((job.metadata or {}).get("code_agent"))
                or bool((job.metadata or {}).get("container_agent"))
                or job_connector not in {_HOSTED_AGENT_CONNECTOR, "http", "chat_endpoint"}
            )
        )
        if (
            has_private_ground_truth
            and spawns_customer_code
            and isolation_mode() is not IsolationMode.PER_USER
        ):
            return await _fail(
                domain=FailureDomain.INFRASTRUCTURE,
                fail_stage=HarnessStage.VALIDATING_ENVIRONMENT,
                code="process_isolation_unavailable",
                message=(
                    "process_isolation_unavailable: materialized / private-ground-truth bundles "
                    "spawning customer code require PER_USER isolation"
                ),
            )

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
            from .input_needed import (
                manifest_target_secret_names,
                missing_inputs_from_exception,
                write_input_needed,
            )

            input_request = missing_inputs_from_exception(
                exc,
                failed_stage=HarnessStage.VALIDATING_ENVIRONMENT.value,
                resume_stage="checks",
                candidate_env_names=manifest_target_secret_names(manifest),
            )
            if input_request is not None:
                marker_dir = (
                    work_directory / "authoring"
                    if (work_directory / "authoring").is_dir()
                    else work_directory
                )
                try:
                    write_input_needed(input_request, marker_dir)
                except OSError:
                    logger.warning("could not write build input-needed marker", exc_info=True)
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
        except Inv2CanaryError as exc:
            if adapter.is_fenced:
                await _bounded_close()
                return EXIT_FENCED
            return await _fail(
                domain=exc.domain,
                fail_stage=HarnessStage.BUILDING_ENVIRONMENT,
                code=exc.code,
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
                retryable=(
                    False
                    if exc.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
                    else None
                ),
                details=details,
                cause=exc.cause,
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
        from .materialized_runner import is_materialized_bundle

        is_materialized = is_materialized_bundle(bundle_dir)
        has_postgres_capability = any(
            capability.protocol is CapabilityProtocol.POSTGRES
            for capability in manifest.capabilities.values()
        )
        use_observation_world = not has_postgres_capability and (
            manifest.runtime.kind == RuntimeKindV2.COMPOSE
            or manifest.runtime.kind == RuntimeKindV2.PROCESS
            or is_materialized
            or bool((manifest.metadata or {}).get("observation_only"))
        )
        world_factory = (
            ObservationWorldFactory(bundle_dir)
            if use_observation_world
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
        )
        from .benchmark_world_dispatch import (
            _compute_verifier_source_digest,
            _verify_expected_suite_digest,
            build_hosted_benchmark_agent_driver,
            build_hosted_tau2_user_simulator_driver,
            is_benchmark_world_release,
        )

        from .cli_harness import CliHarnessDriver
        from .job import CliHarnessPlan, HarnessJobMetadata
        from .materialized_runner import MaterializedSuiteRunner
        from .releases import HOSTED_AGENT

        cli_harness_plan: CliHarnessPlan | None = None
        policy_served_model: str | None = None
        if isinstance(getattr(job, "metadata", None), dict) and job.metadata.get(
            "cli_harness"
        ) is not None:
            try:
                parsed_meta = HarnessJobMetadata.model_validate(job.metadata)
            except ValidationError as exc:
                return await _fail(
                    domain=FailureDomain.AGENT,
                    fail_stage=HarnessStage.RUNNING,
                    code="cli_harness_plan_invalid",
                    message=f"invalid metadata.cli_harness: {exc}",
                )
            cli_harness_plan = parsed_meta.cli_harness
            if parsed_meta.policy_endpoint is not None:
                policy_served_model = parsed_meta.policy_endpoint.model

        materialized_runner: MaterializedSuiteRunner | None = None
        try:
            if is_materialized and cli_harness_plan is None:
                connector = str(
                    getattr(job.agent, "connector", "") or ""
                ).strip().lower()
                has_world_processes = bool(manifest.processes)
                if _is_container_agent_configured(job):
                    # Two-sandbox container agent (Sandbox B over HTTPS): route through
                    # HostedScheduler + ContainerAgentCallRunner + controller-side OracleVerdict,
                    # never MaterializedSuiteRunner.
                    call_runner = deps.build_call_runner(adapter, call_runner_context)
                elif connector == HOSTED_AGENT and not has_world_processes:
                    materialized_runner = MaterializedSuiteRunner(
                        bundle_dir=bundle_dir,
                        adapter=adapter,
                        context=call_runner_context,
                    )
                    call_runner = NotWiredCallRunner()
                elif (
                    connector != HOSTED_AGENT
                    and not has_world_processes
                    and isolation_mode() is not IsolationMode.PER_USER
                ):
                    return await _fail(
                        domain=FailureDomain.AGENT,
                        fail_stage=HarnessStage.RUNNING,
                        code="materialized_requires_hosted_agent",
                        message=(
                            f"materialized suites require connector {HOSTED_AGENT!r}, "
                            f"got {connector!r}"
                        ),
                    )
                else:
                    # Unified HostedScheduler convergence: code agents, hybrid world+materialized
                    # bundles, and PER_USER-isolated connectors route through WorldPool + CallRunner
                    # + controller-side OracleVerdict rather than bypassing the scheduler.
                    call_runner = deps.build_call_runner(adapter, call_runner_context)
            else:
                call_runner = (
                    NotWiredCallRunner()
                    if cli_harness_plan is not None
                    else deps.build_call_runner(adapter, call_runner_context)
                )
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
            if cli_harness_plan is not None:
                benchmark_agent_driver = CliHarnessDriver(
                    cli_harness_plan,
                    open_relay=pool.open_policy_relay,
                    work_directory=work_directory,
                    parallelism=resolve_parallelism(job),
                    served_model=policy_served_model,
                )
            else:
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
            skills=job_skills(work_directory),
            instrumentation=_bundle_contract_value(bundle_dir, "instrumentation"),
            worker_processes=_worker_processes(bundle_dir),
            worker_names=contract_worker_names(bundle_dir),
            benchmark_release_path=benchmark_release_path,
            benchmark_suite_path=benchmark_suite_path,
            benchmark_expected_suite_digest=benchmark_expected_suite_digest,
            benchmark_agent_driver=benchmark_agent_driver,
            benchmark_user_simulator_driver=benchmark_user_simulator_driver,
            materialized_runner=materialized_runner,
            bundle_dir=bundle_dir,
            rl_attempt=rl_attempt,
            pinned_clock=_composed_from_release(bundle_dir),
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
            is_schema_change = (
                result.aborted.cause is FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
            )
            return await _finish(
                HarnessStage.FAILED,
                failure={
                    "domain": (
                        FailureDomain.ENVIRONMENT.value
                        if is_schema_change
                        else result.aborted.domain
                    ),
                    "stage": HarnessStage.RUNNING.value,
                    "code": result.aborted.code,
                    "message": result.aborted.message,
                    **({"retryable": False} if is_schema_change else {}),
                    **(
                        {"cause": result.aborted.cause.value}
                        if result.aborted.cause is not None
                        else {}
                    ),
                },
                # The scheduler has emitted the errored receipt plus synthesized skipped
                # receipts for every scenario before reaching this branch. "complete" is an
                # evidence-delivery property, not a success flag: only cancellation may submit
                # an intentionally partial manifest.
                complete=True,
                scheduler_result=(scheduler, result),
            )
        if (all_errored := _all_errored_failure(result)) is not None:
            return await _finish(
                HarnessStage.FAILED,
                failure=all_errored,
                complete=True,
                scheduler_result=(scheduler, result),
            )
        # `complete: true` only on a genuine, nothing-cut-short COMPLETED terminal.
        return await _finish(
            HarnessStage.COMPLETED, complete=True, scheduler_result=(scheduler, result)
        )
    finally:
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


def _all_errored_failure(result: RunResult) -> dict[str, Any] | None:
    """Return a FAILED terminal payload when every receipt in ``result`` errored.

    Takes the ``domain``/``code``/``message`` of the first receipt failure in the environment or agent domain,
    else of the first failure (as the scheduler's own abort prefers them over infrastructure, so the job's domain
    does not depend on scenario order), falling back to ``infrastructure`` / ``all_trials_errored`` when no
    receipt carries a failure.
    """
    if not result.receipts or not all(
        receipt.status == "errored" for receipt in result.receipts
    ):
        return None
    failures = [
        receipt.failure for receipt in result.receipts if receipt.failure is not None
    ]
    first_failure = next(
        (
            failure
            for failure in failures
            if failure.domain
            in {FailureDomain.ENVIRONMENT.value, FailureDomain.AGENT.value}
        ),
        failures[0] if failures else None,
    )
    return {
        "domain": first_failure.domain
        if first_failure is not None
        else FailureDomain.INFRASTRUCTURE.value,
        "stage": HarnessStage.RUNNING.value,
        "code": first_failure.code
        if first_failure is not None
        else "all_trials_errored",
        "message": first_failure.message
        if first_failure is not None
        else "every scenario ended with an errored receipt",
    }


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
    from fi import agentcc

    from .grounding import publish_source_root

    # The run phase authors nothing. The platform's step chain shares one environment with
    # the authoring steps before it, so the scoped authoring key is dropped here: the
    # simulated customer and the judge run on the simulator key, billed as text usage.
    agentcc.drop_authoring_identity()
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
