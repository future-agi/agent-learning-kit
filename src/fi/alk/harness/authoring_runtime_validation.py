"""Validate generated setup against the actual hosted runtime before accepting authoring.

This is setup proof, not a claim that a reference tool trajectory executed. Actual
agent tool execution remains evidence collected during the calls.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from . import (
    adopted_state,
    bundle_v2,
    call_runner,
    failure_record,
    features,
    hosted_entrypoint,
    judge,
    kit_adapt,
    live_proof,
    outbound,
    process_runtime,
    tool_routing,
)
from .egress_failure import (
    analyze_blocked_egress,
    append_egress_blocked_note,
    clear_runtime_proxy_blocked_hosts,
    effective_egress_allowed_hosts,
    egress_blocked_diagnostic,
    egress_blocked_failure,
    runtime_endpoint_hosts,
    strip_egress_blocked_note,
)
from .browser_environment import remote_cua_surface
from .chat_ingress_scan import has_alternative_ingress_for_unfillable_callable
from .contract import AgentContract
from .diagnostics import (
    DiagnosticLocation,
    RepairOwner,
    UnfillableCallable,
    unfillable_callables,
)
from .failure_reasons import (
    REASON_OWNERS,
    FailureReason,
    ReasonCode,
    classify_env_missing,
    classify_npm_lockfile,
    classify_python_version,
    has_env_missing_signal,
    reason_of,
    refusal_of,
)
from .prove import JUDGED_CODES
from .releases import kit_version
from .world.snapshot import world_state_digest
from .catalogue import load_catalogue
from .certification import CheckStatus
from .generated_runtime import (
    GeneratedRuntimeError,
    installed_frameworks,
    is_hosted_sandbox_execution,
    repo_admits_shipped_python,
)
from .privilege import isolation_mode

if TYPE_CHECKING:
    from .hosted_entrypoint import ProcessWorldFactory
    from .hosted_scheduler import Scenario
    from .job import HarnessJob
    from .process_runtime import EnvironmentRuntime, ProcessRuntimeProvider
from .repair_controller import RepairAction, RepairOutcome
from .voice_transport import detect_unsupported_voice_transport

_KIT_TERMINAL = frozenset({RepairAction.REJECT, RepairAction.ASK})
_MAX_KIT_ADAPTATIONS = 8
_GENERIC_CANDIDATE_FILES = frozenset(
    {
        "generic-harness/source-model.json",
        "generic-harness/world-ir.json",
        "generic-harness/live-source-schema.sql",
        "generic-harness/live-source-schema.json",
        "generic-harness/install-ladder.json",
        "generic-harness/install-tiers.json",
        "generic-harness/observed.json",
    }
)
# Non-candidate bookkeeping, spend, event, and session files written under authoring/
# during live turns and stages. Mutating these must never change the candidate hash.
_NON_CANDIDATE_AUTHORING_FILES = frozenset(
    {
        "runtime-validation.json",
        "cost.json",
        "harness-events.jsonl",
        "harness-events.acked.json",
        "harness-events.acked.tmp",
        "failure.json",
        "session.json",
        "chat.jsonl",
        "adjustments.jsonl",
        "adjustment-status.jsonl",
        "written.jsonl",
        "proofs.json",
        "scenario-proofs.json",
        "coverage.json",
    }
)
_NON_CANDIDATE_AUTHORING_PREFIXES = (
    ".spend-",
    ".futureagi-",
)

if TYPE_CHECKING:
    from .diagnostics import UnsupportedTargetRefusal
    from .input_needed import BuildInputRequest
    from .job import FailureCause, HarnessFailure
    from .runtime_repair import UnsupportedChatIngressRefusal
    from .source_model import SourceModel
    from .world_ir import WorldIR


def _artifact_digest(path: Path) -> str:
    """Hash one authoring artifact without depending on its absolute checkout path."""

    digest = hashlib.sha256()
    if path.is_file():
        digest.update(path.read_bytes())
    elif path.is_dir():
        for item in sorted(
            candidate for candidate in path.rglob("*") if candidate.is_file()
        ):
            relative = item.relative_to(path).as_posix().encode("utf-8")
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
            digest.update(item.read_bytes())
    return "sha256:" + digest.hexdigest()


def _runtime_snapshot(job) -> str | None:
    metadata = getattr(job, "metadata", None)
    if isinstance(metadata, dict):
        for key in ("daytona_snapshot", "sandbox_snapshot", "snapshot"):
            value = metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return os.environ.get("ALK_DAYTONA_SNAPSHOT") or None


def _scenario_mentions_external_url(document: Mapping[str, Any]) -> bool:
    """Whether a scenario prompt/instruction references an external http(s) URL (not *.test / localhost)."""
    import re

    persona = document.get("persona")
    texts = [
        str(document.get("instruction") or ""),
        str(persona.get("initial_message") or "") if isinstance(persona, Mapping) else "",
    ]
    for match in re.finditer(r"https?://([A-Za-z0-9.-]+)", "\n".join(texts)):
        host = match.group(1).lower()
        if not (
            host == "localhost"
            or host.startswith("127.")
            or host.endswith(".test")
            or host.endswith(".localhost")
            or host.endswith(".local")
        ):
            return True
    return False


def _require_scenario_request_variables(scenarios, bundle: Path, job, interface) -> None:
    """Ensure every saved scenario supplies valid values for ``interface.request_variables``.

    When ``runtime_repair`` adds ``request_variables`` to an existing contract after scenarios
    were authored, raising under ``phase="scenarios"`` routes the suite to scenario repair so
    every scenario gets its own real caller/record value instead of running as a default.
    """
    from fi.simulate.agent.wrappers.http import is_valid_request_variable_value

    from .chat_call_runner import _scenario_document, _with_scenario_edits

    req_vars = (
        getattr(interface, "request_variables", None) or {}
        if interface is not None and getattr(interface, "kind", None) == "http"
        else {}
    )
    if not req_vars:
        return
    missing_by_scenario: list[str] = []
    for item in scenarios:
        source_key = getattr(item, "source_scenario_key", None) or item.scenario_key
        document = _with_scenario_edits(
            _scenario_document(bundle, source_key),
            getattr(job, "metadata", None),
            source_key,
        )
        raw_vars = document.get("variables") if isinstance(document, dict) else None
        provided = raw_vars if isinstance(raw_vars, dict) else {}
        missing = sorted(
            name
            for name in req_vars
            if not is_valid_request_variable_value(provided.get(name))
        )
        if missing:
            missing_by_scenario.append(f"{item.scenario_key} ({', '.join(missing)})")
    if missing_by_scenario:
        examples = ", ".join(
            f"{name} (e.g. {default!r})" for name, default in sorted(req_vars.items())
        )
        raise RuntimeValidationError(
            "scenarios",
            "Scenario(s) are missing valid HTTP request variable(s) "
            f"{examples}: {'; '.join(missing_by_scenario)}. "
            "Populate each required key in each scenario's variables matching that "
            "scenario's caller/record.",
        )


def _scenario_requires_tool_evidence(
    scenario: Any, *, sends_starts_with: bool = True
) -> bool:
    """Whether ``scenario`` requires tool evidence under this job's opening-line setting."""
    if getattr(scenario, "starts_with", None) and not sends_starts_with:
        return bool(
            getattr(
                scenario,
                "needs_tool_action",
                getattr(scenario, "requires_tool_evidence", False),
            )
        )
    return bool(getattr(scenario, "requires_tool_evidence", False))


def _representative_chat_candidates(
    scenarios, bundle: Path, *, sends_starts_with: bool = True
) -> list[Any]:
    """Rank representative scenarios for seal chat verification.

    Prefers scenarios that exercise a broad real tool surface while deprioritizing
    scenarios whose prompt references an external (non-.test) URL that egress isolation
    will block during single-scenario seal verification.
    """

    from .chat_call_runner import _scenario_document

    candidates = [
        scenario
        for scenario in scenarios
        if _scenario_requires_tool_evidence(
            scenario, sends_starts_with=sends_starts_with
        )
    ]
    if not candidates:
        return list(scenarios[:3])

    def workflow_strength(scenario):
        source_key = (
            getattr(scenario, "source_scenario_key", None) or scenario.scenario_key
        )
        doc = _scenario_document(bundle, source_key)
        solution = doc.get("solution", [])
        tools = [
            step.get("tool")
            for step in solution
            if isinstance(step, dict) and isinstance(step.get("tool"), str)
        ]
        no_external = 0 if _scenario_mentions_external_url(doc) else 1
        return no_external, len(set(tools)), len(tools)

    return sorted(candidates, key=workflow_strength, reverse=True)


def _representative_chat_scenario(scenarios, bundle: Path):
    """Prefer the generated workflow that exercises the broadest real tool surface."""

    return _representative_chat_candidates(scenarios, bundle)[0]


def _world_isolation_status(build_output: dict):
    """Classify the isolation proof at the runtime's enforced parallelism."""

    from .certification import CheckStatus

    if build_output.get("conformance") is True:
        return CheckStatus.PASSED
    # One world runs at a time, whether asked for (parallel worlds 1) or enforced (a fixed port, a
    # second world that would not start): there is no concurrent boundary to certify, and the
    # conformance gate only runs above one world.
    if build_output.get("effective_parallelism") == 1:
        return CheckStatus.NOT_APPLICABLE
    return CheckStatus.NOT_RUN


def _door_user(manifest) -> str | None:
    """The OS user the bundle's door processes are declared to run as; None when the bundle has no door or its door
    processes do not agree on one user."""
    users = {
        process.user.value
        for process in getattr(manifest, "processes", ())
        if process.name in bundle_v2.DOOR_PROCESSES
    }
    return users.pop() if len(users) == 1 else None


def _write_runtime_evidence(
    *,
    job,
    authoring: Path,
    manifest,
    source: Path | None = None,
    stubbed_stdio_mcp: bool = False,
    count: int,
    external_provider: bool,
    tool_report,
    action_report,
    reset_equivalence,
    world_isolation,
    chat_ingress,
    native_observation: bool = False,
    invariants_skipped: bool = False,
    source_invariants_warnings: tuple[str, ...] = (),
    source_invariants_skipped: bool = False,
) -> None:
    """Seal facts which would otherwise disappear with the validation sandbox."""

    from .certification import (
        CertificationChecks,
        CheckStatus,
        GenericHarnessArtifactStore,
        RuntimeValidationEvidence,
    )

    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    limitations = [
        "runtime-only agent tool effects are verified during calls, not setup certification",
        "chat readiness proves one representative ingress turn, not task success or every conversation path",
    ]
    if held := getattr(manifest, "metadata", {}).get(bundle_v2.SCENARIO_INVARIANT_FAILURES):
        limitations.append(
            f"{len(held)} scenarios failed source invariants and cannot execute; "
            "setup readiness counts only runnable scenarios"
        )
    if chat_ingress is CheckStatus.NOT_APPLICABLE:
        limitations.append(
            "chat ingress is not applicable to voice or external connect-only runtimes"
        )
    if external_provider or native_observation:
        source_schema_hash = manifest.provenance.source_digest
        world_ir_hash = _artifact_digest(Path("__external_provider_world__"))
        compiler_version = "external-provider-black-box"
        schema_and_seed = CheckStatus.NOT_APPLICABLE
        source_invariants = CheckStatus.NOT_APPLICABLE
        if external_provider:
            limitations.append(
                "external provider state and tool implementations were not available for local inspection"
            )
    if native_observation:
        compiler_version = "native-compose-observation-v1"
        limitations.append(
            "Native application state is opaque: schema, seed, source invariants, value-level reset equivalence and state isolation are not certified. Compose lifecycle rebuilds private source copies and volumes; checks may observe only native responses. Source actions are not probed by the harness."
        )
    if not external_provider and not native_observation:
        source_model = store.read_source_model()
        world_ir = store.read_world_ir()
        source_schema_hash = source_model.fingerprint
        world_ir_hash = world_ir.fingerprint
        from .generic_pipeline import default_compiler_registry

        compiler_version = (
            default_compiler_registry().resolve(source_model.engine).version
        )
        schema_and_seed = CheckStatus.PASSED
        source_invariants = CheckStatus.PASSED
        from .source_data_invariants import ARTIFACT

        invariant_review = authoring / ARTIFACT
        invariant_doc = (
            json.loads(invariant_review.read_text())
            if invariant_review.is_file()
            else None
        )
        if isinstance(invariant_doc, dict) and invariant_doc.get("status") == "not_applicable":
            source_invariants = CheckStatus.NOT_APPLICABLE
            if remote_cua_surface(job) is not None and invariant_doc.get("reason"):
                limitations.append(str(invariant_doc["reason"]))
            else:
                limitations.append(
                    "No runtime SQL business tables were available for source invariants; "
                    "private application state is not certified by this check"
                )
        elif source_invariants_warnings:
            source_invariants = CheckStatus.NOT_APPLICABLE
            limitations.append(
                f"Pre-existing source-data invariant violations ({len(source_invariants_warnings)}) "
                "were recorded as warnings during candidate agent certification"
            )
        elif source_invariants_skipped:
            source_invariants = CheckStatus.NOT_APPLICABLE
            limitations.append(
                "No saved source-data invariants applied to this candidate agent version; "
                "source invariants were not re-authored during certify-only"
            )
        if invariants_skipped:
            source_invariants = CheckStatus.NOT_APPLICABLE
            limitations.append(
                "source invariants were not re-checked for an uploaded bundle; "
                "its seed is digest-verified"
            )
    one_world_at_a_time = (
        world_isolation is CheckStatus.NOT_APPLICABLE
        and not external_provider
        and not native_observation
    )
    if world_isolation is CheckStatus.NOT_RUN:
        limitations.append(
            "concurrent world isolation was not applicable or runtime parallelism was safely degraded"
        )
    elif one_world_at_a_time:
        limitations.append(
            "concurrent world isolation is not applicable because the runtime runs one world at a "
            "time; reset equivalence remains certified"
        )
    if action_report.executable != action_report.total:
        limitations.append(
            f"{action_report.total - action_report.executable} actions require runtime or an external sandbox probe"
        )
    if action_report.certified != action_report.executable:
        limitations.append(
            f"{action_report.executable - action_report.certified} safe action probes failed at the runtime boundary"
        )

    contract = authoring / "contract.json"
    from .contract import AgentContract
    from .proofs import load_proofs
    from .tool_certification import compare_declared_tables

    proofs = load_proofs(authoring)
    try:
        declared = (
            AgentContract.model_validate_json(contract.read_text(encoding="utf-8"))
            if proofs
            else None
        )
    except (OSError, ValueError):
        declared = None
    if declared is not None:
        tool_report, skipped = compare_declared_tables(tool_report, declared, proofs)
        if skipped:
            limitations.append(
                "declared tables were not compared for proof runs no one tool wrote in: "
                + "; ".join(skipped)
            )
    from .mcp_stdio_plan import (
        STDIO_PLAN_ENV,
        STDIO_VALIDATION_ENV,
        plan_process_stdio_servers,
    )

    if stubbed_stdio_mcp or any(
        getattr(process, "environment", {}).get(STDIO_VALIDATION_ENV) == "1"
        for process in (getattr(manifest, "processes", ()) or ())
    ):
        limitations.append(
            "stdio MCP servers declared in .mcp.json were stubbed during runtime validation; no real MCP tools ran"
        )
    elif source is not None:
        control_service = getattr(getattr(manifest, "runtime", None), "control_service", None)
        for process in getattr(manifest, "processes", ()) or ():
            if (
                getattr(process, "name", None) == control_service
                and STDIO_PLAN_ENV not in getattr(process, "environment", {})
                and plan_process_stdio_servers(
                    source,
                    process.run_command,
                    working_directory=process.working_directory,
                ).outside_root
            ):
                limitations.append(
                    "stdio MCP servers in .mcp.json could not be stubbed during runtime validation because the start folder resolves outside the source root"
                )
    scenarios = authoring / "scenarios"
    if not scenarios.exists():
        scenarios = authoring / "scenario"
    evidence = RuntimeValidationEvidence(
        source_digest=manifest.provenance.source_digest,
        source_schema_hash=source_schema_hash,
        world_ir_hash=world_ir_hash,
        compiler_version=compiler_version,
        bundle_digest=manifest.digest,
        contract_hash=_artifact_digest(contract),
        scenario_set_hash=_artifact_digest(scenarios),
        checks=CertificationChecks(
            static=CheckStatus.PASSED,
            schema_and_seed=schema_and_seed,
            processes=CheckStatus.PASSED,
            chat_ingress=chat_ingress,
            source_invariants=source_invariants,
            scenario_setup_ready=f"{count}/{count}",
            tool_contract=(
                f"{tool_report.certified_or_runtime_only}/{tool_report.total}"
            ),
            action_behavior=f"{action_report.certified}/{action_report.executable}",
            reset_equivalence=reset_equivalence,
            world_isolation=world_isolation,
        ),
        limitations=tuple(limitations),
        process_isolation=isolation_mode().value,
        door_user=_door_user(manifest),
        one_world_at_a_time=one_world_at_a_time,
    )
    store.write_runtime_evidence(evidence)
    store.write_tool_certification(tool_report)
    store.write_action_certification(action_report)


def _database_lanes() -> int:
    """One lane per CPU by default: each check starts a worker inside its time budget."""
    from .process_runtime import _cgroup_cpu_quota

    configured = os.environ.get("ALK_VALIDATION_DB_LANES")
    if configured:
        try:
            return max(1, int(configured))
        except ValueError:
            raise ValueError(
                f"ALK_VALIDATION_DB_LANES must be a whole number, not {configured!r}"
            ) from None
    cpus = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else os.cpu_count() or 1
    )
    quota = _cgroup_cpu_quota()
    return max(1, min(cpus, int(quota)) if quota else cpus)


def _freeze_certified_bundle(bundle: Path, authoring: Path) -> None:
    """Persist the exact bundle bytes exercised by runtime validation."""

    certified_bundle = authoring / "generic-harness" / "certified-bundle"
    shutil.rmtree(certified_bundle, ignore_errors=True)
    shutil.copytree(bundle, certified_bundle)


def _setup_check_keys(
    bundle: Path, invariants: list, baseline_digest: str
) -> list[str]:
    """One key per scenario folder, in load order, over everything its setup check depends on."""

    shared = hashlib.sha256()
    shared.update(baseline_digest.encode("utf-8"))
    shared.update(json.dumps(invariants, sort_keys=True, default=str).encode("utf-8"))
    for item in sorted(path for path in bundle.rglob("*") if path.is_file()):
        relative = item.relative_to(bundle)
        if relative.parts[0] in {"scenarios", "manifest.json"}:
            continue
        shared.update(relative.as_posix().encode("utf-8") + b"\0")
        shared.update(item.read_bytes())
    prefix = shared.hexdigest()
    return [
        "sha256:"
        + hashlib.sha256((prefix + _artifact_digest(folder)).encode()).hexdigest()
        for folder in sorted((bundle / "scenarios").iterdir())
        if folder.is_dir()
    ]


def _make_local_seed_files_readable(bundle: Path) -> None:
    """Allow an unprivileged data service to read public, generated seed inputs.

    The bundle is created in a private controller workspace.  PostgreSQL is deliberately
    launched as svc-data, so its ``psql -f`` needs search permission on the seed directory
    and read permission on the generated files.  Do not relax modes elsewhere in the bundle:
    credential handoffs and submitted source are outside this seed-only boundary.
    """

    seed = bundle / "seed"
    if not seed.is_dir():
        return
    bundle.chmod(bundle.stat().st_mode | 0o055)
    seed.chmod(seed.stat().st_mode | 0o055)
    for path in seed.rglob("*"):
        if path.is_symlink():
            continue
        path.chmod(path.stat().st_mode | (0o055 if path.is_dir() else 0o044))


def _has_judged_sub_goals(authoring: Path) -> bool:
    for root in (authoring, authoring / "environment-bundle"):
        try:
            catalogue = load_catalogue(root)
        except (OSError, ValueError):
            continue
        if any(goal.judged.strip() for goal in catalogue.sub_goals):
            return True
    return False


def _with_judge_check(checks, authoring: Path):
    """``checks`` with whether the judge answered, only when a judged sub-goal needs it."""
    if not _has_judged_sub_goals(authoring):
        return checks
    return checks.model_copy(
        update={"judge_reachable": CheckStatus(judge.judge_reachable())}
    )


def _harness_version() -> str | None:
    return kit_version()


def _write_generic_certificate(
    job, authoring: Path, repairs, source: Path | None = None
) -> None:
    from .certification import (
        CertificationAuthoring,
        CertificationCompiler,
        CertificationRuntime,
        CertificationSource,
        CertificationStatus,
        GenericHarnessArtifactStore,
        HarnessCertification,
    )

    store = GenericHarnessArtifactStore(authoring / "generic-harness")
    evidence = store.read_runtime_evidence()
    origin = getattr(job, "source", None)
    certificate = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=CertificationSource(
            repository=getattr(origin, "repository", None),
            commit=getattr(origin, "commit_sha", None),
            digest=evidence.source_digest,
            schema_hash=evidence.source_schema_hash,
        ),
        authoring=CertificationAuthoring(
            contract_hash=evidence.contract_hash,
            world_ir_hash=evidence.world_ir_hash,
            scenario_set_hash=evidence.scenario_set_hash,
        ),
        compiler=CertificationCompiler(
            version=evidence.compiler_version,
            bundle_digest=evidence.bundle_digest,
        ),
        runtime=CertificationRuntime(
            snapshot=_runtime_snapshot(job),
            validation_attempts=len(repairs.decisions),
            harness_version=_harness_version(),
            frameworks=installed_frameworks(source),
            process_isolation=evidence.process_isolation,
            door_user=evidence.door_user,
            one_world_at_a_time=evidence.one_world_at_a_time,
        ),
        checks=_with_judge_check(evidence.checks, authoring),
        repairs=repairs,
        limitations=evidence.limitations,
    )
    store.write_certification(certificate)
    (authoring / "runtime-validation.json").write_text(
        certificate.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )


def _generic_candidate_hash(source: Path, authoring: Path) -> str:
    from .provision import source_fingerprint

    digest = hashlib.sha256()
    digest.update(source_fingerprint(source).encode("ascii"))
    for path in sorted(item for item in authoring.rglob("*") if item.is_file()):
        relative = path.relative_to(authoring).as_posix()
        if relative in _NON_CANDIDATE_AUTHORING_FILES or path.name.startswith(
            _NON_CANDIDATE_AUTHORING_PREFIXES
        ):
            continue
        if relative.startswith("generic-harness/") and (
            relative not in _GENERIC_CANDIDATE_FILES
        ):
            continue
        digest.update(f"authoring/{relative}\n".encode("utf-8"))
        digest.update(path.read_bytes())
    return "sha256:" + digest.hexdigest()


def _stored_in_world(authoring: Path, world: WorldIR, source: SourceModel) -> WorldIR:
    """Keep a repaired World IR in world.sqlite, the world the environment is known by.

    Returns the world as it imports back, so the IR stays exactly what world.sqlite
    holds. A repair SQLite cannot hold as it seeds is rejected and nothing is written.
    """
    import sqlite3
    from contextlib import closing

    from .repair_patch import RepairPatchRejected
    from .world_import.sqlite import (
        import_sqlite_world,
        world_holds,
        write_sqlite_world,
    )

    path = authoring / "world.sqlite"
    if not path.is_file():
        return world
    with closing(sqlite3.connect(path)) as connection:
        try:
            connection.execute("BEGIN IMMEDIATE")
            wrote = write_sqlite_world(connection, world, source)
            stored = import_sqlite_world(connection, source, validate=False).world
            if not world_holds(stored, world, source):
                raise ValueError("world_not_held")
        except (sqlite3.Error, ValueError, OverflowError) as exc:
            connection.rollback()
            raise RepairPatchRejected("repair_patch_not_storable") from exc
        if wrote:
            connection.commit()
        else:
            connection.rollback()
    return stored


def _invariants_violated(detail: str) -> tuple:
    """Certify-only's typed rejection for seeded data that breaks a saved invariant."""
    from .diagnostics import HarnessDiagnostic
    from .job import HarnessStage

    return (
        HarnessDiagnostic.create(
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
            component="source_data_invariants",
            code="source_data_invariant_violated",
            message=detail,
        ),
    )


_REFUSAL_DIAGNOSTICS = {
    RepairOwner.UNSUPPORTED: "unsupported_source_construct",
    RepairOwner.SOURCE: "invalid_source_construct",
}


def _extract_error_origin(
    exc: BaseException | None,
) -> tuple[str | None, str | None, str | None]:
    """Extract closed ``(error_type, stage, code)`` metadata without retaining ``exc``."""
    current = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, GeneratedRuntimeError):
            return ("GeneratedRuntimeError", "plan", None)
        if isinstance(current, process_runtime.ProcessRuntimeError):
            return ("ProcessRuntimeError", current.stage, current.code)
        origin_type = getattr(current, "origin_error_type", None)
        if origin_type is not None:
            return (
                origin_type,
                getattr(current, "origin_stage", None),
                getattr(current, "origin_code", None),
            )
        current = current.__cause__
    return (None, None, None)


def _is_evaluated_python_version_error(exc: BaseException) -> bool:
    """Return True when ``exc`` originated from plan-time or build/runtime_unsupported checks."""
    origin_type, origin_stage, origin_code = _extract_error_origin(exc)
    if origin_type == "GeneratedRuntimeError":
        return True
    if origin_type == "ProcessRuntimeError":
        return origin_stage == "build" and origin_code == "runtime_unsupported"
    return False


def _is_evaluated_python_version_refusal(
    exc: BaseException,
    reason: FailureReason | None = None,
) -> bool:
    """Return True when a ``PYTHON_VERSION_UNSUPPORTED`` error came from an evaluated
    plan-time or build/runtime_unsupported check rather than an ordinary ``build_failed``
    pip/uv log."""
    origin_type, origin_stage, origin_code = _extract_error_origin(exc)
    if origin_type is not None:
        if origin_type == "GeneratedRuntimeError":
            return True
        return (
            origin_type == "ProcessRuntimeError"
            and origin_stage == "build"
            and origin_code == "runtime_unsupported"
        )
    resolved = reason if reason is not None else reason_of(exc)
    return bool(
        resolved is not None
        and resolved.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
        and resolved.evaluated_python_refusal
    )


def _fallback_diagnostic(error, *, authoring: Path | None = None):
    from .diagnostics import HarnessDiagnostic
    from .job import HarnessStage
    from .provider_import import PROVIDER_HTTP_STATUS
    from .voice_transport import UNSUPPORTED_VOICE_TRANSPORT_CODE

    detail = strip_egress_blocked_note(str(error))
    normalized = detail.casefold()
    if f"{UNSUPPORTED_VOICE_TRANSPORT_CODE}:" in normalized:
        return HarnessDiagnostic.create(
            stage=HarnessStage.CONNECTING_AGENT,
            component="voice_transport",
            code=UNSUPPORTED_VOICE_TRANSPORT_CODE,
            message=detail,
        )
    lifecycle_failure = "provider_lifecycle/" in normalized
    import_failure = "provider_import/" in normalized
    status: int | None = None
    if import_failure:
        import_match = PROVIDER_HTTP_STATUS.search(detail)
        if import_match is not None:
            status = int(import_match.group(1))
    elif lifecycle_failure:
        lifecycle_statuses = [int(s) for s in re.findall(r"http error (\d{3})\b", normalized)]
        status = next(
            (s for s in lifecycle_statuses if 400 <= s < 500 and s not in (408, 429)),
            next(
                (s for s in lifecycle_statuses if s >= 500 or s in (408, 429)),
                None,
            ),
        )
    if status is not None and 400 <= status < 500 and status not in (408, 429):
        # A provider lifecycle command or import request is driven by submitted source and
        # credentials. A definitive external 4xx means that source/config/credential was
        # rejected; changing generated world data cannot make it valid. Keep 408 and 429
        # in the transient bucket below.
        code = "external_service_request_rejected"
        stage = HarnessStage.CONNECTING_AGENT
    elif (import_failure or lifecycle_failure) and (
        (status is not None and (status >= 500 or status in (408, 429)))
        or (import_failure and "provider_api_unavailable" in normalized)
        or (
            lifecycle_failure
            and any(
                marker in normalized
                for marker in (
                    "clientconnectordnserror",
                    "name resolution",
                    "temporary failure in name resolution",
                    "connection reset",
                    "connection refused",
                    "timed out",
                    "timeout",
                )
            )
        )
    ):
        code = "external_service_unavailable"
        stage = HarnessStage.CONNECTING_AGENT
    elif error.phase == "scenarios":
        code = "ready_condition_invalid"
        stage = HarnessStage.VALIDATING_SCENARIOS
    elif error.phase == "infrastructure":
        code = "process_dependency_timeout"
        stage = HarnessStage.BUILDING_ENVIRONMENT
    elif (
        detail.removeprefix("BundleAuthorError: ")
        == "generic_pipeline_source_schema_required: no source-owned PostgreSQL schema found"
        and authoring is not None
        and (authoring / "world.sqlite").is_file()
        and json.loads((authoring / "contract.json").read_text(encoding="utf-8")).get(
            "data_store"
        )
        is None
    ):
        code = "generated_storage_declaration_missing"
        stage = HarnessStage.BUILDING_ENVIRONMENT
    elif (refusal := refusal_of(error)) is not None:
        code = _REFUSAL_DIAGNOSTICS[REASON_OWNERS[refusal.code]]
        stage = HarnessStage.BUILDING_ENVIRONMENT
    elif (
        is_hosted_sandbox_execution()
        and (resolved_reason := reason_of(error)) is not None
        and resolved_reason.code is ReasonCode.PYTHON_VERSION_UNSUPPORTED
        and _is_evaluated_python_version_refusal(error, resolved_reason)
    ):
        code = "python_version_unsupported"
        stage = HarnessStage.BUILDING_ENVIRONMENT
    elif error.phase == "runtime" or _looks_like_runtime_plan_failure(normalized):
        code = "generated_runtime_plan_invalid"
        stage = HarnessStage.BUILDING_ENVIRONMENT
    else:
        code = "generated_setup_invalid"
        stage = HarnessStage.VALIDATING_ENVIRONMENT
    return HarnessDiagnostic.create(
        stage=stage,
        component="runtime_validation",
        code=code,
        message=str(error),
    )


def _looks_like_runtime_plan_failure(detail: str) -> bool:
    """Recognize failures in the generated execution plan, not agent behavior/data.

    The concrete exception types are deliberately allowed to vary across Docker, Compose,
    process and HTTP runtimes.  These stable boundary messages are produced before a scenario
    can exercise the agent and are therefore safe to route to repository/runtime inspection.
    """

    return any(
        marker in detail
        for marker in (
            "generated_runtime_",
            "bundle_secret_material_detected",
            "no runnable shipped entrypoint",
            "dependency manifest",
            "failed to build",
            "docker build",
            "process exited",
            "process failed",
            "readiness probe",
            "health check",
            "healthcheck",
            "entrypoint",
            "module not found",
            "modulenotfounderror",
            "cannot find module",
            "command not found",
        )
    )


_SECRET_MATERIAL_MARKER = "generated_runtime_secret_material_detected:"
_MISSING_MODULE_RE = re.compile(
    r"No module named ['\"]([\w.\-]+)['\"]"
    r"|Cannot find (?:module|package) ['\"]([@\w./\-]+)['\"]"
)


def missing_module_names(detail: str) -> set[str]:
    """Full names of modules or packages the agent failed to import."""
    return {
        python_name or node_name
        for python_name, node_name in _MISSING_MODULE_RE.findall(detail)
        if not (python_name or node_name).startswith((".", "/"))
    }


def _unfillable_callable_has_alternative_ingress(
    source: Path, authoring: Path, failed_methods: frozenset[str]
) -> bool:
    try:
        saved = AgentContract.model_validate_json(
            (authoring / "contract.json").read_text(encoding="utf-8")
        )
        return has_alternative_ingress_for_unfillable_callable(
            source, saved, failed_methods=failed_methods
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(
            "runtime validation: could not check the source for another chat entry "
            f"({type(exc).__name__}); the unfillable callable goes to repair",
            flush=True,
        )
        return True


def unexcludable_secret_files(detail: str) -> list[str]:
    """Secret-flagged files the runtime requires, which a repair cannot exclude from its context."""
    marker = detail.find(_SECRET_MATERIAL_MARKER)
    if marker < 0:
        return []
    start = detail.find("{", marker + len(_SECRET_MATERIAL_MARKER))
    if start < 0:
        return []
    try:
        payload, _ = json.JSONDecoder().raw_decode(detail, start)
    except ValueError:
        return []
    required = payload.get("required") if isinstance(payload, dict) else None
    if not isinstance(required, list):
        return []
    return [str(relative) for relative in required]


def _repair_guidance(diagnostics) -> str:
    """Render the complete secret-safe evidence needed for one constrained repair."""

    rendered = []
    for item in sorted(
        diagnostics, key=lambda diagnostic: (diagnostic.code, diagnostic.component)
    ):
        location = (
            item.location.model_dump(mode="json", exclude_none=True)
            if item.location is not None
            else None
        )
        parts = [f"{item.code}@{item.component}"]
        if item.repair_strategy:
            parts.append(f"strategy={item.repair_strategy}")
        if location:
            parts.append(
                "location="
                + json.dumps(location, sort_keys=True, separators=(",", ":"))
            )
        # HarnessDiagnostic.create already redacts this value. Keep the model input
        # bounded as a second line of defence against oversized provider traces.
        parts.append(f"evidence={item.redacted_message[:4000]}")
        rendered.append(" | ".join(parts))
    return "\n".join(rendered)[:12000]


def _mask_diagnostics(diagnostics, masks):
    """The typed diagnostics as the repair step may see them: message and references masked
    against the source's listed files (before any cut). With no masks (the walk failed), the codes
    only."""
    from .process_diagnostics import mask_source_secrets

    if masks is None:
        return tuple(
            item.model_copy(
                update={"redacted_message": "withheld", "evidence_refs": ()}
            )
            for item in diagnostics
        )
    return tuple(
        item.model_copy(
            update={
                "redacted_message": mask_source_secrets(item.redacted_message, masks),
                "evidence_refs": tuple(
                    mask_source_secrets(reference, masks)
                    for reference in item.evidence_refs
                ),
            }
        )
        for item in diagnostics
    )


def _needs_runtime_plan_repair(diagnostics) -> bool:
    """Route execution construction failures away from world-data authoring."""

    from .repair_controller import is_chat_setup_investigation

    if is_chat_setup_investigation(diagnostics):
        return True
    for diagnostic in diagnostics or ():
        blob = " ".join(
            str(getattr(diagnostic, attr, "") or "")
            for attr in ("code", "summary", "detail", "message")
        )
        if "resource_capacity_unavailable" in blob:
            return False
    runtime_codes = {
        "generated_runtime_plan_invalid",
        "chat_ingress_configuration_invalid",
        "chat_ingress_timeout",
        "local_companion_service_unavailable",
        "process_dependency_timeout",
        "tool_endpoint_unreachable",
    }
    return bool(diagnostics) and all(
        diagnostic.code in runtime_codes for diagnostic in diagnostics
    )


@dataclass(frozen=True)
class RepairProblem:
    """One problem surfaced by runtime validation for bounded repair.

    ``severity="hard"`` blocks sealing when the repair budget runs out (default, preserving all
    existing behaviour). ``severity="soft"`` attempts repair within the same budget, then seals
    eval-only with ``rl_eligible=False`` if only soft problems remain.
    """

    code: str
    detail: str
    severity: Literal["hard", "soft"] = "hard"


class ValidationRepairOutcome(dict[str, str | None]):
    """Result returned by ``validate_and_repair`` when validation completes.

    Behaves as the ``drivable`` mapping when present while carrying soft-certification
    and RL-eligibility metadata.
    """

    def __init__(
        self,
        drivable: Mapping[str, str | None] | None = None,
        *,
        soft_failures: tuple[RepairProblem, ...] = (),
        rl_eligible: bool = True,
        rl_blocked_reason: str | None = None,
    ) -> None:
        super().__init__(drivable or {})
        self.drivable: dict[str, str | None] | None = (
            dict(drivable) if drivable is not None else None
        )
        self.soft_failures: tuple[RepairProblem, ...] = soft_failures
        self.rl_eligible: bool = rl_eligible
        self.rl_blocked_reason: str | None = rl_blocked_reason


class RuntimeValidationError(RuntimeError):
    def __init__(
        self,
        phase: str,
        detail: str,
        *,
        diagnostics=(),
        cause: FailureCause | None = None,
        failure: HarnessFailure | None = None,
        severity: Literal["hard", "soft"] = "hard",
        soft_problems: Sequence[RepairProblem] = (),
        input_request: BuildInputRequest | None = None,
        blocked_egress_notes: Sequence[str] = (),
        unconfirmed_proxy_blocked_hosts: Sequence[str] = (),
        retryable_probe_candidate: bool = False,
        reason: FailureReason | None = None,
        origin_error_type: str | None = None,
        origin_stage: str | None = None,
        origin_code: str | None = None,
    ):
        self.phase = phase
        self.diagnostics = tuple(diagnostics)
        # The closed reason a reader without access to guest text gets; None when unknown.
        self.cause = cause
        self.failure = failure
        self.severity: Literal["hard", "soft"] = severity
        self.soft_problems: tuple[RepairProblem, ...] = tuple(soft_problems)
        self.input_request: BuildInputRequest | None = input_request
        self.blocked_egress_notes: tuple[str, ...] = tuple(blocked_egress_notes)
        self.unconfirmed_proxy_blocked_hosts: tuple[str, ...] = tuple(
            unconfirmed_proxy_blocked_hosts
        )
        self.retryable_probe_candidate = retryable_probe_candidate
        self.reason: FailureReason | None = reason
        self.origin_error_type: str | None = origin_error_type
        self.origin_stage: str | None = origin_stage
        self.origin_code: str | None = origin_code
        self.process_evidence = ""
        self.target_process_evidence = ""
        super().__init__(detail)


def _with_egress_note(
    error: RuntimeValidationError,
    note_hosts: Sequence[str],
    *,
    stage,
) -> RuntimeValidationError:
    """Attach blocked egress hosts as an advisory note without changing failure identity."""
    normalized_hosts = tuple(note_hosts)
    if error.blocked_egress_notes == normalized_hosts:
        return error
    updated_detail = append_egress_blocked_note(
        str(error), normalized_hosts, stage=stage
    )
    updated_diagnostics = error.diagnostics
    if updated_diagnostics:
        first = updated_diagnostics[0]
        updated_first = first.model_copy(
            update={
                "redacted_message": outbound.redact_outbound_text(
                    append_egress_blocked_note(
                        first.redacted_message,
                        normalized_hosts,
                        stage=stage,
                    )
                )
            }
        )
        updated_diagnostics = (updated_first, *updated_diagnostics[1:])
    annotated = RuntimeValidationError(
        error.phase,
        updated_detail,
        diagnostics=updated_diagnostics,
        cause=error.cause,
        failure=error.failure,
        severity=error.severity,
        soft_problems=error.soft_problems,
        input_request=error.input_request,
        blocked_egress_notes=normalized_hosts,
        unconfirmed_proxy_blocked_hosts=error.unconfirmed_proxy_blocked_hosts,
        reason=error.reason,
        origin_error_type=error.origin_error_type,
        origin_stage=error.origin_stage,
        origin_code=error.origin_code,
    )
    annotated.process_evidence = error.process_evidence
    annotated.target_process_evidence = error.target_process_evidence
    return annotated


def _is_soft_only_error(exc: RuntimeValidationError) -> bool:
    """Whether ``exc`` contains only soft problems (no hard failure mixed in)."""
    if exc.severity != "soft":
        return False
    if exc.soft_problems:
        return all(problem.severity == "soft" for problem in exc.soft_problems)
    return True


def _effective_soft_problems(exc: RuntimeValidationError) -> tuple[RepairProblem, ...]:
    if exc.soft_problems:
        return exc.soft_problems
    return (
        RepairProblem(
            code=f"{exc.phase}_soft_failure", detail=str(exc), severity="soft"
        ),
    )


_SCENARIO_REPAIRABLE_CUA_CERT_CODES = frozenset(
    {
        "cua_certification_failed:zero_action_baseline",
        "cua_certification_failed:reference_rollout",
        "cua_certification_failed:cheat_spoof_probe",
    }
)


def _is_cua_certification_soft_error(exc: RuntimeValidationError) -> bool:
    """Whether ``exc`` carries only soft ``cua_certification_failed:*`` problems."""
    if not _is_soft_only_error(exc):
        return False
    problems = _effective_soft_problems(exc)
    return bool(problems) and all(
        problem.code.startswith("cua_certification_failed") for problem in problems
    )


def _cua_certification_repair_phase(
    problems: Sequence[RepairProblem | str] | RepairProblem | str,
) -> Literal["scenarios", "environment"]:
    """Route scenario-fixable CUA certification failures away from environment/WorldIR repair."""
    if isinstance(problems, (str, RepairProblem)):
        items: Sequence[RepairProblem | str] = (problems,)
    else:
        items = problems
    if not items:
        return "environment"
    for problem in items:
        code = problem if isinstance(problem, str) else problem.code
        detail = "" if isinstance(problem, str) else problem.detail
        if code == "cua_certification_failed:clone_integrity":
            return "environment"
        if code in _SCENARIO_REPAIRABLE_CUA_CERT_CODES:
            continue
        if code == "cua_certification_failed:reset_idempotency" and (
            "world state digest did not change" in detail.lower()
            or "expects_no_mutation cap exceeded" in detail.lower()
        ):
            continue
        return "environment"
    return "scenarios"


def _seal_soft_cua_outcome(
    *,
    job: Any,
    authoring: Path,
    source: Path,
    exc: RuntimeValidationError,
    attempts: int,
    generic: bool,
    repair_history: Any = None,
) -> ValidationRepairOutcome:
    """Seal an eval-only validation artifact with ``rl_eligible=False`` for soft-only failures."""
    from .certification import GenericHarnessArtifactStore

    soft_failures = _effective_soft_problems(exc)
    reason = "cua_certification_failed"
    evidence_path = (
        authoring / "generic-harness" / GenericHarnessArtifactStore.RUNTIME_EVIDENCE
    )
    if generic and repair_history is not None and evidence_path.is_file():
        _write_generic_certificate(job, authoring, repair_history, source)
    else:
        payload: dict[str, Any] = {
            "status": "passed",
            "attempts": attempts,
            "setup_ready_scenarios": 0,
            "reference_tools_proven": False,
            "rl_eligible": False,
            "rl_blocked_reason": reason,
            "soft_failures": [
                {
                    "code": p.code,
                    "detail": p.detail,
                    "severity": p.severity,
                }
                for p in soft_failures
            ],
        }
        if generic:
            payload["generic_harness"] = "v1"
        (authoring / "runtime-validation.json").write_text(
            json.dumps(payload, indent=2) + "\n",
            encoding="utf-8",
        )
    stamp_certified_bundle_rl_eligibility(
        authoring, rl_eligible=False, rl_blocked_reason=reason
    )
    return ValidationRepairOutcome(
        soft_failures=soft_failures,
        rl_eligible=False,
        rl_blocked_reason=reason,
    )


def _reseal_bundle_manifest(
    bundle: Path,
    *,
    metadata_updates: Mapping[str, Any] | None = None,
) -> Any:
    """Recompute bundle ``files`` and ``digest`` after updating scenario docs or metadata."""
    from .bundle_author_v2 import _files
    from .bundle_v2 import BUNDLE_V2_MANIFEST, load_bundle_v2, seal_bundle_v2

    manifest = load_bundle_v2(bundle)
    updated_meta = dict(manifest.metadata)
    if metadata_updates:
        updated_meta.update(metadata_updates)
    updated = manifest.model_copy(
        update={
            "files": _files(bundle),
            "metadata": updated_meta,
            "digest": "sha256:" + "0" * 64,
        }
    )
    sealed = updated.model_copy(update={"digest": seal_bundle_v2(updated)})
    (bundle / BUNDLE_V2_MANIFEST).write_text(
        json.dumps(sealed.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return sealed


# What a build records in a bundle's metadata about a provider agent; a certify-only reseal carries each over.
PROVIDER_METADATA_KEYS = ("provider_import", "provider_lifecycle", "provider_connect_only")


def seal_provider_metadata(
    bundle: Path, manifest: Any, provider_metadata: Mapping[str, Any] | None
) -> Any:
    """Seal into ``bundle`` each provider record of ``provider_metadata`` its manifest lacks.

    Done before the runtime evidence is written, so the certificate is issued for the digest that holds them.
    """
    missing = {
        key: dict(value)
        for key in PROVIDER_METADATA_KEYS
        if isinstance(value := (provider_metadata or {}).get(key), dict)
        and not isinstance(manifest.metadata.get(key), dict)
    }
    if not missing:
        return manifest
    return _reseal_bundle_manifest(bundle, metadata_updates=missing)


def stamp_certified_bundle_rl_eligibility(
    authoring: Path,
    *,
    rl_eligible: bool,
    rl_blocked_reason: str | None = None,
) -> Path | None:
    """Ensure ``certified-bundle/`` carries ``cua-certification.json`` and RL eligibility metadata.

    Re-seals ``manifest.json`` and updates ``bundle_digest`` in ``runtime-validation.json`` /
    ``runtime-evidence.json`` when present so ``_reuse_certified_bundle`` keeps verifying cleanly.
    """
    artifact_root = authoring / "generic-harness"
    certified_bundle = artifact_root / "certified-bundle"
    if not certified_bundle.is_dir():
        return None
    cert_src = artifact_root / "cua-certification.json"
    if cert_src.is_file():
        shutil.copyfile(cert_src, certified_bundle / "cua-certification.json")
    eligible = bool(rl_eligible)
    meta_updates: dict[str, Any] = {"rl_eligible": eligible}
    if not eligible:
        if rl_blocked_reason:
            meta_updates["rl_blocked_reason"] = rl_blocked_reason
    elif "rl_blocked_reason" in bundle_v2.load_bundle_v2(certified_bundle).metadata:
        meta_updates["rl_blocked_reason"] = None
    sealed = _reseal_bundle_manifest(certified_bundle, metadata_updates=meta_updates)
    for record_path in (
        authoring / "runtime-validation.json",
        artifact_root / "runtime-evidence.json",
    ):
        if not record_path.is_file():
            continue
        try:
            doc = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and "bundle_digest" in doc:
            doc["bundle_digest"] = sealed.digest
            record_path.write_text(
                json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
    return certified_bundle


def record_proven_input_files(
    scenario_doc_path: Path,
    world: Any,
    *,
    bundle_doc_path: Path | None = None,
    scenario_key: str = "",
) -> list[dict[str, Any]]:
    """Stat every declared ``surface_task.input_files`` entry after live setup_code succeeds.

    Writes real ``bytes`` and ``sha256`` back into the scenario document (and optional bundle copy)
    before sealing. Raises a hard ``RuntimeValidationError`` with code
    ``surface_input_file_missing`` if any declared file is absent from the world workspace.
    """
    if not scenario_doc_path.is_file():
        return []
    try:
        doc = json.loads(scenario_doc_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(doc, dict):
        return []
    surface_task = doc.get("surface_task")
    if not isinstance(surface_task, dict):
        return []
    input_files = surface_task.get("input_files")
    if not isinstance(input_files, list) or not input_files:
        return []

    proven: list[dict[str, Any]] = []
    label = scenario_key or str(doc.get("name") or scenario_doc_path.parent.name)
    for entry in input_files:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        target = str(entry.get("target") or "workspace").strip()
        workspace_root = "desktop" if target == "workspace" else target
        try:
            content = world.read_file(workspace_root, name)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeValidationError(
                "scenarios",
                f"surface_input_file_missing: {label}: declared input file {target}/{name} "
                f"was not found after setup_code ({exc})",
                severity="hard",
            ) from exc
        if content is None:
            raise RuntimeValidationError(
                "scenarios",
                f"surface_input_file_missing: {label}: declared input file {target}/{name} "
                "returned empty handle",
                severity="hard",
            )
        raw_bytes = (
            content.encode("utf-8") if isinstance(content, str) else bytes(content)
        )
        entry["bytes"] = len(raw_bytes)
        entry["sha256"] = hashlib.sha256(raw_bytes).hexdigest()
        proven.append(dict(entry))

    serialized = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    scenario_doc_path.write_text(serialized, encoding="utf-8")
    if bundle_doc_path is not None and bundle_doc_path.is_file():
        bundle_doc_path.write_text(serialized, encoding="utf-8")
    return proven


def _is_live_site_environment(contract: AgentContract, job: Any) -> bool:
    """Whether this environment targets any live external site (eval-only, never RL-certified)."""
    surface = getattr(contract, "surface", None)
    if surface is not None and any(
        getattr(site, "mode", "simulated") == "live" for site in surface.sites
    ):
        return True
    meta = getattr(job, "metadata", None)
    if isinstance(meta, Mapping):
        remote_browser = meta.get("remote_browser")
        if remote_browser is not None and (
            not isinstance(remote_browser, Mapping) or bool(remote_browser)
        ):
            return True
        allowed = meta.get("browser_allowed_sites")
        sim = meta.get("simulated_sites") or []
        sim_hosts = {
            (e.get("host") if isinstance(e, Mapping) else str(e)).strip().lower()
            for e in (sim if isinstance(sim, list) else [])
            if e
        }
        if isinstance(allowed, list) and any(
            str(host).strip().lower() not in sim_hosts
            for host in allowed
            if str(host).strip()
        ):
            return True
    elif getattr(meta, "remote_browser", None) is not None:
        return True
    return False


def _bind_certification_world_tools(
    *,
    world: Any,
    runtime: Any,
    contract: AgentContract,
    bundle: Path,
    authoring: Path,
) -> None:
    """Bind service/MCP endpoints and simulated-site ``/api/<tool>`` handlers for certification replay."""
    endpoints = getattr(runtime, "endpoints", None)
    if not isinstance(endpoints, Mapping) or not endpoints:
        return

    def _endpoint_address(entry: Any) -> str:
        if isinstance(entry, str):
            return entry.strip()
        return str(getattr(entry, "address", "") or "").strip()

    if hasattr(world, "bind_tools") and getattr(contract, "tools", None):
        try:
            bound = live_proof.service_endpoints(
                contract,
                endpoints,
                live_proof.served_by_toolbox(endpoints),
                live_proof.served_by_world_mcp(endpoints),
            )
            if bound:
                world.bind_tools(
                    _endpoint_address(endpoints.get("tool_proxy", "")),
                    bound,
                    contract.tool_names(),
                    mcp_toolbox=_endpoint_address(endpoints.get("mcp_toolbox", "")),
                    world_mcp=_endpoint_address(endpoints.get(live_proof.WORLD_MCP, "")),
                )
        except Exception:  # noqa: BLE001 - best-effort binding for contract tools
            pass

    if hasattr(world, "bind_site_tools"):
        from .releases import SITE_CAPABILITY
        from .scenario_tools import _load_site_handler_specs

        site_addr = _endpoint_address(endpoints.get(SITE_CAPABILITY, ""))
        site_key = str(getattr(runtime, "_site_key", "") or "").strip()
        if site_addr and site_key:
            site_tool_names: set[str] = set()
            for root in (bundle / "tool-server", authoring):
                if root.is_dir():
                    site_tool_names.update(_load_site_handler_specs(root).keys())
            if site_tool_names:
                world.bind_site_tools(site_addr, site_key, sorted(site_tool_names))


def _is_website_source(job: Any) -> bool:
    """Whether ``job.source.kind`` is ``SourceKind.WEBSITE`` (or ``"website"``)."""
    from .job import SourceKind

    kind = getattr(getattr(job, "source", None), "kind", None)
    if kind is SourceKind.WEBSITE:
        return True
    val = getattr(kind, "value", kind)
    return isinstance(val, str) and val.strip().lower() == SourceKind.WEBSITE.value


def _extract_url_gym_metadata(job: Any, manifest: Any) -> Mapping[str, Any] | None:
    """Return URL-to-Gym metadata dict from ``job`` or ``manifest`` when present."""
    for holder in (job, manifest):
        meta = getattr(holder, "metadata", None)
        raw = (
            meta.get("url_gym")
            if isinstance(meta, Mapping)
            else getattr(meta, "url_gym", None)
        )
        if isinstance(raw, Mapping) and raw:
            return raw
    return None


def _resolve_url_gym_blueprint_root(
    authoring: Path,
    bundle: Path,
    url_gym_meta: Mapping[str, Any],
) -> Path | None:
    """Resolve ``blueprint_root`` across explicit metadata and standard output/bundle locations."""
    candidates: list[Path] = []
    explicit = url_gym_meta.get("blueprint_root")
    if isinstance(explicit, (str, Path)) and str(explicit).strip():
        candidates.append(Path(explicit))
    candidates.extend(
        [
            bundle / "generated" / "tool-server" / "blueprint",
            bundle / "tool-server" / "blueprint",
            bundle / "blueprint",
            bundle.parent / "blueprint",
            authoring / "blueprint",
            authoring / "generic-harness" / "blueprint",
            authoring / "url-gym-capture",
        ]
    )
    first_dir: Path | None = None
    first_with_bp: Path | None = None
    first_with_ref: Path | None = None
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        if first_dir is None:
            first_dir = candidate
        has_bp = (candidate / "blueprint.json").is_file()
        has_ref = (candidate / "reference").is_dir()
        if has_bp and has_ref:
            return candidate
        if has_bp and first_with_bp is None:
            first_with_bp = candidate
        if has_ref and first_with_ref is None:
            first_with_ref = candidate
    return first_with_bp or first_with_ref or first_dir


def _extract_secret_strings(raw_value: Any) -> list[str]:
    """Extract raw and structured credential secret strings via the SSOT extractor."""
    from .url_gym.scrub import extract_credential_secret_values

    out: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str) and val and val not in out:
            out.append(val)

    if isinstance(raw_value, Mapping):
        for item in extract_credential_secret_values(raw_value):
            _add(item)
    elif isinstance(raw_value, str) and raw_value:
        stripped = raw_value.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                parsed = None
            if isinstance(parsed, Mapping):
                for item in extract_credential_secret_values(parsed):
                    _add(item)
                return out
        _add(raw_value)
    return out


def _secret_ref_key(ref: Any) -> str:
    if ref is None:
        return ""
    raw = ref.get("key") if isinstance(ref, Mapping) else getattr(ref, "key", None)
    return str(raw or "").strip()


def _resolve_url_gym_secret_values(
    job: Any,
    *,
    resolved_secrets: Mapping[str, Any] | None = None,
    secrets_path: Path | None = None,
    url_gym_meta: Mapping[str, Any] | None = None,
    environment: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Resolve declared ``TARGET_SITE_LOGIN`` / ``BROWSER_PROVIDER`` secret values for leak scanning.

    Aligns lookup priority with ``url_gym.pipeline._resolve_website_secrets``:
    checks ``resolved_secrets``, mounted secrets files (``DEFAULT_HOSTED_SECRETS_PATH``
    overlaid by ``secrets_path``), ``job.secret_resolver``, and ``runtime_configuration_value``
    by both ``alias`` and ``ref.key`` — while never reading raw host ``os.environ`` in hosted mode.
    """
    from .bundle_v2 import SecretPurpose
    from .secrets import (
        RUNTIME_CONFIGURATION_NAMES_ENV,
        runtime_configuration_value,
    )
    from .url_gym.pipeline import DEFAULT_HOSTED_SECRETS_PATH

    target_purposes = frozenset(
        {
            SecretPurpose.TARGET_SITE_LOGIN.value,
            SecretPurpose.BROWSER_PROVIDER.value,
        }
    )

    declared_refs: dict[str, Any] = {}
    agent = getattr(job, "agent", None)
    raw_refs = getattr(agent, "secret_refs", None)
    if isinstance(raw_refs, Mapping):
        for alias, ref in raw_refs.items():
            purpose = (
                ref.get("purpose")
                if isinstance(ref, Mapping)
                else getattr(ref, "purpose", None)
            )
            purpose_val = str(getattr(purpose, "value", purpose) or "").strip().lower()
            if purpose_val in target_purposes:
                declared_refs[str(alias)] = ref

    website = getattr(getattr(job, "source", None), "website", None)
    auth_alias = getattr(website, "auth_secret_alias", None)
    if isinstance(auth_alias, str) and auth_alias.strip():
        cleaned_auth = auth_alias.strip()
        if cleaned_auth not in declared_refs:
            declared_refs[cleaned_auth] = (
                raw_refs.get(cleaned_auth) if isinstance(raw_refs, Mapping) else None
            )

    file_secrets: dict[str, Any] = {}
    candidate_paths: list[Path] = [DEFAULT_HOSTED_SECRETS_PATH]
    if secrets_path is not None:
        candidate_paths.append(Path(secrets_path))
    for path in candidate_paths:
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    file_secrets.update(loaded)
            except (OSError, ValueError):
                continue

    env_source: Mapping[str, str] = (
        environment if environment is not None else os.environ
    )
    exec_mode = getattr(job, "execution", None)
    exec_val = str(getattr(exec_mode, "value", exec_mode) or "").strip().lower()
    is_hosted = exec_val == "hosted" or RUNTIME_CONFIGURATION_NAMES_ENV in env_source
    if is_hosted and RUNTIME_CONFIGURATION_NAMES_ENV not in env_source:
        runtime_env: Mapping[str, str] = {
            **env_source,
            RUNTIME_CONFIGURATION_NAMES_ENV: "",
        }
    else:
        runtime_env = env_source

    resolver = getattr(job, "secret_resolver", None)
    collected: list[str] = []

    for alias, ref in declared_refs.items():
        ref_key = _secret_ref_key(ref)
        val: Any = None
        if isinstance(resolved_secrets, Mapping):
            if alias in resolved_secrets and resolved_secrets.get(alias):
                val = resolved_secrets.get(alias)
            elif ref_key and ref_key in resolved_secrets and resolved_secrets.get(ref_key):
                val = resolved_secrets.get(ref_key)
        if not val:
            if alias in file_secrets and file_secrets.get(alias):
                val = file_secrets.get(alias)
            elif ref_key and ref_key in file_secrets and file_secrets.get(ref_key):
                val = file_secrets.get(ref_key)
        if not val and callable(resolver):
            try:
                val = resolver(alias)
            except TypeError:
                try:
                    val = resolver(alias, ref)
                except Exception:  # noqa: BLE001
                    val = None
            except Exception:  # noqa: BLE001
                val = None
            if not val and ref_key and ref_key != alias:
                try:
                    val = resolver(ref_key)
                except Exception:  # noqa: BLE001
                    val = None
        if not val:
            from_runtime = runtime_configuration_value(alias, environment=runtime_env)
            if from_runtime:
                val = from_runtime
            elif ref_key:
                from_ref_runtime = runtime_configuration_value(
                    ref_key, environment=runtime_env
                )
                if from_ref_runtime:
                    val = from_ref_runtime
        if val is not None:
            collected.extend(_extract_secret_strings(val))

    if isinstance(url_gym_meta, Mapping):
        raw_meta_secrets = url_gym_meta.get("secret_values") or ()
        if isinstance(raw_meta_secrets, str) and raw_meta_secrets:
            collected.extend(_extract_secret_strings(raw_meta_secrets))
        elif isinstance(raw_meta_secrets, Sequence) and not isinstance(
            raw_meta_secrets, (bytes, bytearray)
        ):
            for item in raw_meta_secrets:
                if item:
                    collected.extend(_extract_secret_strings(str(item)))

    return tuple(dict.fromkeys(s for s in collected if s))


def _extract_declared_simulated_sites(
    job: Any, manifest: Any, contract: AgentContract
) -> list[Any]:
    """Collect declared simulated sites from ``job``, ``manifest``, and ``contract``."""
    sites: list[Any] = []
    for holder in (job, manifest):
        meta = getattr(holder, "metadata", None)
        if isinstance(meta, Mapping):
            raw_sites = meta.get("simulated_sites")
            if isinstance(raw_sites, Sequence) and not isinstance(
                raw_sites, (str, bytes, bytearray)
            ):
                sites.extend(item for item in raw_sites if item)
    surface = getattr(contract, "surface", None)
    if surface is not None:
        for site in getattr(surface, "sites", ()) or ():
            if getattr(site, "mode", "simulated") == "simulated":
                host = getattr(site, "host", None)
                if host:
                    sites.append({"host": host})
    return sites


def _parse_remote_browser_for_readiness(metadata: Any) -> Any:
    """Parse ``metadata.remote_browser`` for soft readiness probing, returning None if absent/invalid."""
    from .browser_environment import SitesProblem, remote_browser_config

    if isinstance(metadata, Mapping):
        raw_meta: Mapping[str, Any] = metadata
    else:
        raw_remote = getattr(metadata, "remote_browser", None)
        if raw_remote is None:
            return None
        if hasattr(raw_remote, "model_dump"):
            raw_meta = {"remote_browser": raw_remote.model_dump()}
        elif isinstance(raw_remote, Mapping):
            raw_meta = {"remote_browser": raw_remote}
        else:
            return None
    try:
        return remote_browser_config(raw_meta)
    except SitesProblem:
        return None


def _resolve_remote_browser_secret_alias(
    alias: str,
    *,
    job: Any,
    resolved_secrets: Mapping[str, Any] | None = None,
    secrets_path: Path | None = None,
) -> str | None:
    """Resolve one remote-browser secret alias without reading raw host env in hosted mode."""
    cleaned = alias.strip()
    if not cleaned:
        return None
    if isinstance(resolved_secrets, Mapping):
        raw = resolved_secrets.get(cleaned)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()

    from .secrets import RUNTIME_CONFIGURATION_NAMES_ENV, runtime_configuration_value
    from .url_gym.pipeline import DEFAULT_HOSTED_SECRETS_PATH

    candidate_paths: list[Path] = [DEFAULT_HOSTED_SECRETS_PATH]
    if secrets_path is not None:
        candidate_paths.append(Path(secrets_path))
    for path in candidate_paths:
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(loaded, Mapping):
                val = loaded.get(cleaned)
                if isinstance(val, str) and val.strip():
                    return val.strip()

    resolver = getattr(job, "secret_resolver", None)
    if callable(resolver):
        try:
            resolved = resolver(cleaned)
        except Exception:  # noqa: BLE001
            resolved = None
        if isinstance(resolved, str) and resolved.strip():
            return resolved.strip()

    exec_mode = getattr(job, "execution", None)
    exec_val = str(getattr(exec_mode, "value", exec_mode) or "").strip().lower()
    is_hosted = exec_val == "hosted" or RUNTIME_CONFIGURATION_NAMES_ENV in os.environ
    runtime_env: Mapping[str, str] = (
        {**os.environ, RUNTIME_CONFIGURATION_NAMES_ENV: ""}
        if is_hosted and RUNTIME_CONFIGURATION_NAMES_ENV not in os.environ
        else os.environ
    )
    from_runtime = runtime_configuration_value(cleaned, environment=runtime_env)
    if isinstance(from_runtime, str) and from_runtime.strip():
        return from_runtime.strip()
    return None


def _instantiate_readiness_provider(
    remote_cfg: Any,
    *,
    api_key: str,
    proxy_url: str | None,
    work_dir: Path | None,
    provider_factory: Callable[..., Any] | None,
) -> Any:
    import inspect

    from . import cloud_browser
    from .cloud_browser.base import CloudBrowserProvider

    if provider_factory is None:
        cls = cloud_browser.resolve(remote_cfg.provider)
        return cls(
            remote_cfg,
            api_key,
            proxy_url=proxy_url,
            work_dir=work_dir,
        )
    if isinstance(provider_factory, type) and issubclass(
        provider_factory, CloudBrowserProvider
    ):
        return provider_factory(
            remote_cfg,
            api_key,
            proxy_url=proxy_url,
            work_dir=work_dir,
        )
    sig = inspect.signature(provider_factory)
    pos_params = [
        p
        for p in sig.parameters.values()
        if p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    ]
    if len(pos_params) == 0:
        return provider_factory()
    if len(pos_params) == 1:
        return provider_factory(remote_cfg)
    return provider_factory(remote_cfg, api_key)


def _run_live_web_readiness_probe(
    remote_cfg: Any,
    *,
    provider_factory: Callable[..., Any] | None = None,
    cdp_version_probe: Callable[[Any], Mapping[str, Any]] | None = None,
    api_key: str = "",
    proxy_url: str | None = None,
    work_dir: Path | None = None,
    timeout_s: float = 15.0,
) -> Any:
    """Soft readiness probe for a remote cloud browser: create -> Browser.getVersion -> release.

    Always releases the created session in ``finally`` even when probing fails, redacts URL and
    credential secrets from diagnostics, and never enables RL eligibility.
    """
    from .cua_certification import CertificationCheckResult
    from .visual_evidence import _strip_url_secrets

    t0 = time.monotonic()
    provider_obj: Any = None
    session: Any = None
    release_error: str | None = None
    result: CertificationCheckResult | None = None

    def _safe_text(text: str) -> str:
        cleaned = _strip_url_secrets(text)
        if api_key and api_key in cleaned:
            cleaned = cleaned.replace(api_key, "***")
        return cleaned

    try:
        provider_obj = _instantiate_readiness_provider(
            remote_cfg,
            api_key=api_key,
            proxy_url=proxy_url,
            work_dir=work_dir,
            provider_factory=provider_factory,
        )
        if hasattr(provider_obj, "open"):
            session = provider_obj.open()
        else:
            session = provider_obj.create_session()

        if cdp_version_probe is not None:
            version_info = cdp_version_probe(session)
        else:
            from .cdp_transport import CdpWebSocketTransport

            transport = CdpWebSocketTransport(
                session.ws_url,
                headers=getattr(session, "headers", None) or {},
                connect_timeout=timeout_s,
            )
            try:
                version_info = transport.call(
                    "Browser.getVersion", {}, timeout=timeout_s
                )
            finally:
                transport.close()

        duration_ms = int((time.monotonic() - t0) * 1000)
        if not isinstance(version_info, Mapping):
            result = CertificationCheckResult(
                name="live_web_readiness",
                status=CheckStatus.FAILED,
                duration_ms=duration_ms,
                detail="live_web_readiness_failed: Browser.getVersion returned non-mapping payload",
                evidence={
                    "provider": remote_cfg.provider,
                    "session_id": str(getattr(session, "session_id", "") or ""),
                },
            )
        else:
            product = str(version_info.get("product") or "").strip()
            protocol_version = str(version_info.get("protocolVersion") or "").strip()
            if not product and not protocol_version:
                result = CertificationCheckResult(
                    name="live_web_readiness",
                    status=CheckStatus.FAILED,
                    duration_ms=duration_ms,
                    detail="live_web_readiness_failed: Browser.getVersion returned empty payload",
                    evidence={
                        "provider": remote_cfg.provider,
                        "session_id": str(getattr(session, "session_id", "") or ""),
                    },
                )
            else:
                result = CertificationCheckResult(
                    name="live_web_readiness",
                    status=CheckStatus.PASSED,
                    duration_ms=duration_ms,
                    detail="ok",
                    evidence={
                        "provider": remote_cfg.provider,
                        "session_id": str(getattr(session, "session_id", "") or ""),
                        "product": product,
                        "protocol_version": protocol_version,
                    },
                )
    except Exception as exc:  # noqa: BLE001
        duration_ms = int((time.monotonic() - t0) * 1000)
        evidence: dict[str, Any] = {
            "provider": remote_cfg.provider,
            "error_type": type(exc).__name__,
        }
        sid = str(getattr(session, "session_id", "") or "")
        if sid:
            evidence["session_id"] = sid
        result = CertificationCheckResult(
            name="live_web_readiness",
            status=CheckStatus.FAILED,
            duration_ms=duration_ms,
            detail=f"live_web_readiness_failed: {type(exc).__name__}: {_safe_text(str(exc))}",
            evidence=evidence,
        )
    finally:
        if session is not None and provider_obj is not None:
            try:
                if hasattr(provider_obj, "close"):
                    provider_obj.close(session)
                elif hasattr(provider_obj, "close_session"):
                    provider_obj.close_session(session.session_id)
            except Exception as exc:  # noqa: BLE001
                release_error = f"{type(exc).__name__}: {_safe_text(str(exc))}"
                logging.getLogger(__name__).warning(
                    "live_web_readiness: failed releasing session %s (%s)",
                    getattr(session, "session_id", "<unknown>"),
                    release_error,
                )

    assert result is not None
    if release_error:
        result = CertificationCheckResult(
            name=result.name,
            status=result.status,
            duration_ms=result.duration_ms,
            detail=result.detail,
            evidence={**result.evidence, "release_error": release_error},
        )
    return result


async def _certify_surface(
    *,
    job: Any,
    authoring: Path,
    bundle: Path,
    manifest: Any,
    contract: AgentContract,
    provider: Any,
    runtime: Any,
    factory: Any,
    work: Path,
    seed: int,
    resolved_secrets: Mapping[str, Any] | None = None,
    secrets_path: Path | None = None,
    live_web_provider_factory: Callable[..., Any] | None = None,
    live_web_cdp_version_probe: Callable[[Any], Mapping[str, Any]] | None = None,
) -> tuple[bool, str | None, tuple[RepairProblem, ...]]:
    """Run the CUA surface certification (with ``clone_integrity`` pre-check for URL-to-Gym) inside ``validate_once``.

    Returns ``(rl_eligible, rl_blocked_reason, soft_problems)``.
    No-op for voice/chat bundles (empty ``environment_needs``).
    """
    manifest_meta = getattr(manifest, "metadata", None)
    env_needs = list(
        (
            manifest_meta.get("environment_needs")
            if isinstance(manifest_meta, Mapping)
            else None
        )
        or getattr(contract, "environment_needs", ())
        or ()
    )
    if not env_needs:
        return True, None, ()

    from .cua_certification import (
        CertificationCheckResult,
        CuaCertificationReport,
        certify_surface,
        live_site_certification_report,
    )
    from .scenario_tools import load_scenarios as load_authored_scenarios
    from .world_door import SurfaceExecutor

    surface_kind = "desktop" if "desktop" in env_needs else "browser"
    cert_output = authoring / "generic-harness" / "cua-certification.json"
    if _is_live_site_environment(contract, job):
        base_report = live_site_certification_report(
            environment=manifest.name,
            surface=surface_kind,
            output=None,
        )
        readiness_problems: tuple[RepairProblem, ...] = ()
        probe_result: CertificationCheckResult | None = None
        remote_cfg = _parse_remote_browser_for_readiness(getattr(job, "metadata", None))
        if remote_cfg is not None:
            api_key = (
                _resolve_remote_browser_secret_alias(
                    remote_cfg.credential_alias,
                    job=job,
                    resolved_secrets=resolved_secrets,
                    secrets_path=secrets_path,
                )
                if remote_cfg.credential_alias
                else None
            )
            proxy_url = (
                _resolve_remote_browser_secret_alias(
                    remote_cfg.proxy_url_alias,
                    job=job,
                    resolved_secrets=resolved_secrets,
                    secrets_path=secrets_path,
                )
                if remote_cfg.proxy_url_alias
                else None
            )
            if (
                live_web_provider_factory is not None
                or live_web_cdp_version_probe is not None
                or bool(api_key)
            ):
                probe_result = await asyncio.to_thread(
                    _run_live_web_readiness_probe,
                    remote_cfg,
                    provider_factory=live_web_provider_factory,
                    cdp_version_probe=live_web_cdp_version_probe,
                    api_key=api_key or "",
                    proxy_url=proxy_url,
                    work_dir=work,
                )
                if not probe_result.passed:
                    readiness_problems = (
                        RepairProblem(
                            code="live_web_readiness_failed",
                            detail=probe_result.detail,
                            severity="soft",
                        ),
                    )
        final_report = (
            CuaCertificationReport(
                environment=base_report.environment,
                surface=base_report.surface,
                certified=False,
                checks=(*base_report.checks, probe_result),
                timestamp=base_report.timestamp,
            )
            if probe_result is not None
            else base_report
        )
        final_report.save(cert_output)
        return False, "live_site", readiness_problems

    authored = load_authored_scenarios(authoring)
    try:
        await provider.reset(runtime, work_directory=work, keep_processes=True)
    except TypeError:
        await provider.reset(runtime, work_directory=work)
    world = await factory.create(runtime, rng=random.Random(seed))
    _bind_certification_world_tools(
        world=world,
        runtime=runtime,
        contract=contract,
        bundle=bundle,
        authoring=authoring,
    )
    browser = getattr(world, "browser_session", None)
    desktop = getattr(world, "desktop_session", None)
    surface_executor = SurfaceExecutor(browser=browser, desktop=desktop, world=world)

    async def _reset_surface() -> None:
        try:
            await provider.reset(runtime, work_directory=work, keep_processes=True)
        except TypeError:
            await provider.reset(runtime, work_directory=work)
        _bind_certification_world_tools(
            world=world,
            runtime=runtime,
            contract=contract,
            bundle=bundle,
            authoring=authoring,
        )
        lookup = getattr(provider, "world_surface", None)
        if callable(lookup):
            live_browser, live_desktop = lookup(runtime.world_index)
            if hasattr(world, "_browser"):
                world._browser = live_browser
            if hasattr(world, "_desktop"):
                world._desktop = live_desktop
            surface_executor.browser = live_browser
            surface_executor.desktop = live_desktop

    pre_checks: tuple[Callable[..., Any], ...] = ()
    is_website = _is_website_source(job)
    url_gym_meta = _extract_url_gym_metadata(job, manifest)
    if is_website and url_gym_meta is None:
        # Fail closed: a SourceKind.WEBSITE build MUST NEVER skip clone_integrity
        # or certify 4/4 when url_gym metadata was dropped or corrupt.
        def _fail_missing_url_gym_metadata() -> CertificationCheckResult:
            return CertificationCheckResult(
                name="clone_integrity",
                status=CheckStatus.FAILED,
                duration_ms=0,
                detail=(
                    "missing_url_gym_metadata: website source job is missing "
                    "url_gym metadata required for clone_integrity"
                ),
                evidence={
                    "reason": "missing_url_gym_metadata",
                    "failed_sub_checks": ["missing_url_gym_metadata"],
                },
            )

        pre_checks = (_fail_missing_url_gym_metadata,)
    elif url_gym_meta is not None:
        from .url_gym.clone_integrity import (
            CloneIntegrityContext,
            check_clone_integrity,
        )

        track = str(
            url_gym_meta.get("track")
            or url_gym_meta.get("resolved_track")
            or "replay"
        ).strip().lower()
        blueprint_root = _resolve_url_gym_blueprint_root(
            authoring, bundle, url_gym_meta
        )
        secret_values = _resolve_url_gym_secret_values(
            job,
            resolved_secrets=resolved_secrets,
            secrets_path=secrets_path,
            url_gym_meta=url_gym_meta,
        )
        clone_ctx = CloneIntegrityContext(
            bundle_root=bundle,
            track=track,
            world=world,
            executor=surface_executor,
            scenarios=authored,
            blueprint_root=blueprint_root,
            secret_values=secret_values,
            metadata=dict(url_gym_meta),
        )
        pre_checks = (lambda: check_clone_integrity(clone_ctx),)

    declared_simulated_sites = _extract_declared_simulated_sites(
        job, manifest, contract
    )
    probe_url_gym_meta = (
        url_gym_meta
        if url_gym_meta is not None
        else ({"source_kind": "website"} if is_website else None)
    )

    report = await certify_surface(
        authored,
        world=world,
        executor=surface_executor,
        reset=_reset_surface,
        output=cert_output,
        environment=manifest.name,
        surface=surface_kind,
        pre_checks=pre_checks,
        simulated_sites=declared_simulated_sites,
        url_gym_metadata=probe_url_gym_meta,
        bundle_root=bundle,
    )
    if report.certified:
        return True, None, ()
    failing_checks = [
        check
        for check in report.checks
        if not check.passed
        and not (
            check.status is CheckStatus.NOT_RUN
            and check.detail == "pre_check_failed"
        )
    ]
    if not failing_checks:
        failing_checks = [check for check in report.checks if not check.passed]
    soft_problems = _run_cua_cert_soft_problems(failing_checks)
    return False, "cua_certification_failed", soft_problems


def _format_cua_cert_detail(check: Any) -> str:
    """Format a CUA certification check failure detail for repair, preserving ``check.detail`` as prefix."""
    from .outbound import redact_outbound_text

    base = str(getattr(check, "detail", "") or "")
    evidence = getattr(check, "evidence", None)
    if not isinstance(evidence, Mapping):
        return base
    facts: list[str] = []
    scenarios_map = evidence.get("scenarios")
    if isinstance(scenarios_map, Mapping):
        for key, info in scenarios_map.items():
            if not isinstance(info, Mapping):
                continue
            parts: list[str] = []
            step_errors = [
                str(e).strip()
                for e in (info.get("step_errors") or ())
                if str(e).strip()
            ]
            if step_errors:
                parts.append("step_errors=" + "; ".join(step_errors[:3]))
            failed_det_entries = [
                v
                for v in (info.get("verifiers") or ())
                if isinstance(v, Mapping)
                and not v.get("passed")
                and str(v.get("kind") or "").strip().lower()
                not in ("visual", "web_judge")
            ]
            failed_det = [
                f"{v.get('name') or v.get('kind')}({v.get('kind')})"
                for v in failed_det_entries
            ]
            if failed_det:
                verifiers_text = "failed_verifiers=" + ", ".join(failed_det[:5])
                if info.get("has_browser") is False and any(
                    str(v.get("kind") or "").strip().lower()
                    in {"dom", "url", "download", "network"}
                    for v in failed_det_entries
                ):
                    verifiers_text += (
                        " (desktop-only world has no browser; replace with file/db verifiers)"
                    )
                parts.append(verifiers_text)
            pert_err = str(info.get("perturbation_error") or "").strip()
            if pert_err:
                parts.append(pert_err)
            if parts:
                facts.append(f"{key}: {'; '.join(parts)}")
    per_scenario = evidence.get("per_scenario")
    seen_cheat = False
    if isinstance(per_scenario, Mapping):
        for key, item in per_scenario.items():
            if not isinstance(item, Mapping):
                continue
            sub_ev = item.get("evidence")
            if isinstance(sub_ev, Mapping):
                sub_failures = [
                    str(f).strip()
                    for f in (sub_ev.get("failures") or ())
                    if str(f).strip()
                ]
                if sub_failures:
                    seen_cheat = True
                    facts.append(f"{key}: {', '.join(sub_failures[:6])}")
    if not seen_cheat:
        top_failures = [
            str(f).strip()
            for f in (evidence.get("failures") or ())
            if str(f).strip()
        ]
        if top_failures:
            facts.append("failures=" + ", ".join(top_failures[:6]))
    if not facts:
        return base
    extra = redact_outbound_text(" | ".join(facts))[:600].strip()
    return f"{base} [{extra}]" if extra else base


def _run_cua_cert_soft_problems(failing_checks: Sequence[Any]) -> tuple[RepairProblem, ...]:
    return tuple(
        RepairProblem(
            code=f"cua_certification_failed:{check.name}",
            detail=_format_cua_cert_detail(check),
            severity="soft",
        )
        for check in failing_checks
    )


def _unsupported_chat_ingress_error(
    refusal: UnsupportedChatIngressRefusal,
) -> RuntimeValidationError:
    from .diagnostics import HarnessDiagnostic
    from .job import FailureCause, HarnessStage
    from .runtime_repair import UNSUPPORTED_CHAT_INGRESS_CODE

    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code=UNSUPPORTED_CHAT_INGRESS_CODE,
        message=refusal.reason,
        evidence_refs=refusal.evidence_paths,
    )
    return RuntimeValidationError(
        "environment",
        f"{UNSUPPORTED_CHAT_INGRESS_CODE}: {diagnostic.redacted_message}",
        diagnostics=(diagnostic,),
        cause=FailureCause.CHAT_INGRESS_UNSUPPORTED,
        reason=FailureReason(
            code=ReasonCode.UNSUPPORTED_CHAT_INGRESS,
            owner=RepairOwner.UNSUPPORTED,
            evidence=tuple(
                DiagnosticLocation(source_path=path, line=1)
                for path in refusal.evidence_paths
            ),
        ),
    )


# Failures a collection missing from the hosted world can cause. A timeout, a driver fault or a state over its cap has
# its own cause, and running again can clear it.
_MISSING_DATA_CODES = frozenset(
    {"setup_crashed", "ready_broken", "ready_not_ready", "world_usage", "world_unavailable"}
)


async def _adopted_state_error(
    world, authoring: Path, scenario: Scenario, *, phase: str, code: str, detail: str
) -> RuntimeValidationError | None:
    """The error for a failed setup or ready that uses data only the agent's own state holds, else None.

    Its diagnostic is the one any failed setup or ready has, so it gets the same repair turns. The failure code is what
    the build stops with when a repaired scenario still needs that data.
    """
    from .diagnostics import HarnessDiagnostic
    from .job import FailureDomain, HarnessFailure, HarnessStage

    if code not in _MISSING_DATA_CODES:
        return None
    carried = await asyncio.to_thread(adopted_state.carried_collections, authoring)
    if not carried:
        return None
    try:
        hosted = frozenset(await asyncio.to_thread(world._visible_tables))
    except Exception:
        # Which collections are missing is then unknown, so the scenario's own failure is reported.
        logger.warning("could not list the hosted world's tables", exc_info=True)
        return None
    # Only the code that failed: what ready needs did not break setup, and a setup that ran had what it needs.
    failed = scenario.setup if phase == "setup" else scenario.ready
    used = adopted_state.collections_used(getattr(failed, "_alk_source", ""), carried - hosted, hosted)
    if not used:
        return None
    message = f"{scenario.scenario_key}: {adopted_state.not_carried_message(used)} ({detail})"
    return RuntimeValidationError(
        "scenarios",
        message,
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.VALIDATING_SCENARIOS,
                component="runtime_validation",
                code="generated_setup_invalid" if phase == "setup" else "ready_condition_invalid",
                message=message,
            ),
        ),
        failure=HarnessFailure(
            domain=FailureDomain.ENVIRONMENT,
            stage=HarnessStage.VALIDATING_SCENARIOS,
            code=adopted_state.NOT_HOSTED,
            message=message,
            retryable=False,
            details={"scenario_key": scenario.scenario_key, "phase": phase},
        ),
    )


def unsupported_voice_transport_error(
    refusal: UnsupportedTargetRefusal,
) -> RuntimeValidationError:
    from .diagnostics import HarnessDiagnostic
    from .job import FailureCause, HarnessStage
    from .voice_transport import UNSUPPORTED_VOICE_TRANSPORT_CODE

    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="voice_transport",
        code=UNSUPPORTED_VOICE_TRANSPORT_CODE,
        message=refusal.reason,
        evidence_refs=refusal.evidence_paths,
    )
    return RuntimeValidationError(
        "environment",
        f"{UNSUPPORTED_VOICE_TRANSPORT_CODE}: {diagnostic.redacted_message}",
        diagnostics=(diagnostic,),
        cause=FailureCause.VOICE_TRANSPORT_UNSUPPORTED,
        reason=FailureReason(
            code=ReasonCode.VOICE_TRANSPORT_UNSUPPORTED,
            owner=RepairOwner.UNSUPPORTED,
            evidence=tuple(
                DiagnosticLocation(source_path=path, line=1)
                for path in refusal.evidence_paths
            ),
        ),
    )


def check_unsupported_voice_transport(
    source: Path,
    contract: AgentContract,
    job: Any,
) -> RuntimeValidationError | None:
    """Return a non-retryable refusal error when an auto-voice repo uses a non-LiveKit transport."""
    agent_conn = getattr(job, "agent", None)
    job_source = getattr(job, "source", None)
    refusal = detect_unsupported_voice_transport(
        source,
        contract,
        connector=str(getattr(agent_conn, "connector", None) or "auto"),
        subfolder=getattr(job_source, "subfolder", None),
    )
    if refusal is None:
        return None
    return unsupported_voice_transport_error(refusal)
# The largest log the platform keeps from a failed attempt (`process_diagnostics.upload_process_logs`).
_KEPT_LOG_BYTES = 32768


def keep_rejected_certification(
    process_logs: Path, contract: AgentContract, rejected: Mapping[str, str]
) -> None:
    """Write each rejected tool's reason and the parts of the contract certification read (its tools, their
    entrypoints, its workers and the runtime's tool service) as a log beside the process logs, which the platform
    keeps with a failed attempt; bounded to what it keeps, credentials masked. Never raises: the failure is reported
    either way."""
    try:
        record = {
            "rejected": dict(sorted(rejected.items())),
            "tools": [tool.name for tool in contract.tools],
            "tool_entrypoints": [
                entry.model_dump(mode="json") for entry in contract.tool_entrypoints
            ],
            "workers": [worker.model_dump(mode="json") for worker in contract.workers],
            "tool_service": (
                contract.runtime.tool_service.model_dump(mode="json")
                if contract.runtime is not None
                and contract.runtime.tool_service is not None
                else None
            ),
        }
        text = outbound.redact_outbound_text(json.dumps(record, indent=1, default=str))
        # Cut to what is kept, never through a character: the log reads as text.
        body = text.encode("utf-8")[: _KEPT_LOG_BYTES - 128].decode(
            "utf-8", errors="ignore"
        )
        process_logs.mkdir(parents=True, exist_ok=True)
        (process_logs / "tool-certification-rejected.log").write_text(
            body, encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001 - the error message still names each tool and its reason
        print(
            f"runtime validation: rejected certification not kept: {type(exc).__name__}",
            flush=True,
        )


class _GeneratedWorldActionAdapter:
    """Expose the generated world through the generic action-probe boundary."""

    def __init__(self, world) -> None:
        self.world = world
        self.baseline = world.checkpoint()

    def invoke(self, action, arguments):
        from .action_certification import ActionInvocation
        from .world.handle import WorldUnavailable

        try:
            call = self.world.call(action.name, arguments)
        except WorldUnavailable as exc:
            # A source-owned callable that is reachable only through the running agent is not
            # an executable action at this validation boundary.  Reporting NOT_RUN keeps the
            # evidence honest; treating the absent direct adapter as a broken customer action
            # made every repository-hosted tool fail before scenarios could exercise it.
            return ActionInvocation(not_run=True, error=str(exc))
        return ActionInvocation(
            result=call.result,
            refused=bool(call.refused),
            error=(call.error or "action execution failed")
            if not call.ok and not call.refused
            else None,
        )

    def checkpoint(self) -> str:
        return world_state_digest(self.world)

    def reset(self) -> None:
        self.world.revert(self.baseline)


def _baseline_world_digest(world) -> str:
    """Fingerprint business-world state while ignoring harness-owned ``_alk_*`` tables."""
    try:
        return world_state_digest(world, source_only=True)
    except TypeError:
        return world_state_digest(world)


def _readiness_probe_timeout_and_headers(
    job, contract, interface
) -> tuple[float, dict[str, str] | None]:
    """Compute HTTP readiness deadline and adapter turn-timeout headroom.

    For ``interface.kind == "command"`` targets (subprocess / Streamlit bridges),
    bound readiness probes to at most 240s with a 30s adapter headroom header
    (``X-ALK-Turn-Timeout``) so interactive prompts or hanging CLIs surface
    their partial stdout/stderr quickly and enter ``runtime_repair``.
    """
    from .chat_call_runner import (
        _chat_target_timeout_seconds,
        agent_chat_timeout_seconds,
    )

    target_timeout = agent_chat_timeout_seconds(job) or _chat_target_timeout_seconds(
        has_surface=bool(contract.environment_needs)
    )
    if interface is not None and interface.kind == "command":
        probe_timeout = min(target_timeout, 240.0)
        adapter_timeout = max(10.0, probe_timeout - 30.0)
        return probe_timeout, {"X-ALK-Turn-Timeout": f"{adapter_timeout:g}"}
    return target_timeout, None


def _readiness_probe_opening_message(contract) -> str:
    """Choose a bounded readiness probe prompt for non-conversational CUA agents.

    Bare ``"Hello"`` works for conversational chat assistants, but task-execution
    browser/desktop CUA harnesses whose system prompt requires acting on a screen
    or lab will loop exploring the interface until their turn budget is exhausted
    when given no bounded instruction.
    """
    needs = {
        str(need).strip().lower()
        for need in (getattr(contract, "environment_needs", ()) or ())
    }
    if not getattr(contract, "conversational", True) and needs & {"browser", "desktop"}:
        return (
            "Readiness check: inspect the current screen or page once, do not move "
            "or modify any items, and reply briefly confirming what you see."
        )
    return "Hello"


def _find_spawn_infrastructure_diagnostic(
    diagnostics: tuple[Any, ...],
) -> Any | None:
    return next(
        (
            item
            for item in diagnostics
            if getattr(item, "code", None) == "runtime_spawn_infrastructure_failed"
        ),
        None,
    )


def _spawn_infrastructure_failure(
    exc: BaseException,
    *,
    detail: str,
    diagnostic: Any,
) -> Any:
    from .job import FailureDomain, HarnessFailure, HarnessStage
    from .process_runtime import ProcessRuntimeError

    return HarnessFailure(
        domain=FailureDomain.INFRASTRUCTURE,
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        code=(
            exc.code
            if isinstance(exc, ProcessRuntimeError) and exc.code
            else "spawn_failed"
        ),
        message=detail,
        retryable=diagnostic.retryable,
        cause=exc.cause if isinstance(exc, ProcessRuntimeError) else None,
    )


def early_readiness_refusal(
    exc: RuntimeValidationError,
    *,
    job: HarnessJob,
    source: Path,
    authoring: Path,
) -> HarnessFailure | None:
    """Return a terminal failure only when end-of-build repair cannot fix ``exc``."""
    from .diagnostics import RepairOwner
    from .input_requests import InputPolicy
    from .job import FailureDomain, HarnessFailure, HarnessStage
    from .repair_controller import (
        CandidateObservation,
        RepairAction,
        RepairController,
        RepairPhase,
    )

    if _is_soft_only_error(exc) or exc.input_request is not None:
        return None
    diagnostics = exc.diagnostics or (_fallback_diagnostic(exc, authoring=authoring),)
    phase = (
        RepairPhase.SCENARIOS
        if exc.phase == "scenarios"
        else RepairPhase.RUNTIME
        if exc.phase == "runtime"
        else RepairPhase.ENVIRONMENT
    )
    decision = RepairController(input_policy=InputPolicy.from_job(job)).decide(
        CandidateObservation(
            candidate_hash=_generic_candidate_hash(source, authoring),
            phase=phase,
            diagnostics=diagnostics,
        ),
        error=exc,
        source=source,
    )
    if decision.action is not RepairAction.REJECT:
        return None
    if refusal_of(exc) is not None and kit_adapt.applicable(
        kit_adapt.AdaptContext(
            job=job,
            source=source,
            authoring=authoring,
            exc=exc,
            diagnostics=tuple(diagnostics),
            validate=validate_once,
            headroom=lambda: None,
        )
    ):
        return None
    if exc.failure is not None:
        return exc.failure
    refusal = refusal_of(exc)
    reason = exc.reason or refusal
    code = (
        reason.code.value
        if reason is not None
        else (diagnostics[0].code if diagnostics else f"early_readiness_{exc.phase}")
    )
    owner = diagnostics[0].owner if diagnostics else RepairOwner.ENVIRONMENT
    domain = (
        diagnostics[0].domain
        if refusal is not None
        else FailureDomain.AGENT
        if owner is RepairOwner.AGENT
        else FailureDomain.ENVIRONMENT
    )
    return HarnessFailure(
        domain=domain,
        stage=HarnessStage.CONNECTING_AGENT,
        code=code,
        message=str(exc),
        retryable=False,
        cause=exc.cause,
    )


async def _probe_runtime_readiness(
    *,
    job,
    source,
    authoring,
    manifest,
    contract,
    provider,
    runtime,
    factory,
    work,
    values,
    redactions,
    compare_baseline=True,
):
    from .chat_call_runner import _tools
    from .chat_readiness import probe_chat_ingress
    from .process_runtime import ProcessRuntimeError

    interface = contract.runtime.interface if contract.runtime else None
    endpoint = runtime.endpoints.get("target_http")
    if (
        interface is None
        or interface.kind not in {"http", "callable", "command", "mcp"}
        or endpoint is None
    ):
        raise RuntimeValidationError(
            "runtime", "generated_runtime_plan_invalid: unsupported chat ingress"
        )
    if (
        interface.kind == "command"
        and contract.runtime is not None
        and contract.runtime.command
    ):
        from .bundle_author_v2 import _is_streamlit_command
        from .runtime_repair import command_entrypoint_not_cli_problem

        if not _is_streamlit_command(contract.runtime.command):
            if cli_problem := command_entrypoint_not_cli_problem(
                contract.runtime, source
            ):
                from .diagnostics import HarnessDiagnostic
                from .job import HarnessStage

                raise RuntimeValidationError(
                    "environment",
                    cli_problem,
                    diagnostics=(
                        HarnessDiagnostic.create(
                            stage=HarnessStage.CONNECTING_AGENT,
                            component="chat_ingress",
                            code="chat_ingress_failed",
                            message=cli_problem,
                        ),
                    ),
                )
    baseline = await factory.create(runtime, rng=random.Random(job.seed or 0))
    baseline_digest = _baseline_world_digest(baseline) if compare_baseline else None
    receipt = {
        "status": "failed",
        "candidate_hash": _generic_candidate_hash(source, authoring),
        "bundle_digest": manifest.digest,
        "reset": "failed",
    }
    probe_timeout, probe_headers = _readiness_probe_timeout_and_headers(
        job, contract, interface
    )
    try:
        try:
            await probe_chat_ingress(
                interface=interface,
                endpoint=endpoint.address,
                opening_message=_readiness_probe_opening_message(contract),
                authoring=authoring,
                candidate_hash=receipt["candidate_hash"],
                bundle_digest=manifest.digest,
                secret_values=values,
                redaction_values=redactions,
                local_auth_values=getattr(runtime, "_local_auth_values", None),
                tools=_tools(contract) if interface.include_tools else (),
                timeout=probe_timeout,
                job=job,
                runtime=runtime,
                **({"headers": probe_headers} if probe_headers else {}),
            )
        except BaseException:
            try:
                await provider.reset(runtime, work_directory=work)
            except Exception as exc:  # noqa: BLE001 - the probe's failure is the one reported
                print(
                    f"runtime validation: readiness cleanup reset failed: {type(exc).__name__}",
                    flush=True,
                )
            raise
        try:
            await provider.reset(runtime, work_directory=work)
            if compare_baseline:
                restored = await factory.create(
                    runtime, rng=random.Random(job.seed or 0)
                )
                restored_digest = _baseline_world_digest(restored)
                if restored_digest != baseline_digest:
                    raise RuntimeValidationError(
                        "environment",
                        f"Readiness reset did not restore the baseline "
                        f"(baseline={baseline_digest}, restored={restored_digest})",
                    )
        except RuntimeValidationError:
            raise
        except Exception as exc:
            exc_diagnostics = tuple(getattr(exc, "diagnostics", ()))
            reset_phase = "environment"
            reset_failure = getattr(exc, "failure", None)
            reset_detail = f"Readiness reset failed: {exc}"
            if (
                spawn_infra_diag := _find_spawn_infrastructure_diagnostic(
                    exc_diagnostics
                )
            ) is not None:
                reset_phase = "infrastructure"
                if reset_failure is None:
                    reset_failure = _spawn_infrastructure_failure(
                        exc,
                        detail=outbound.redact_outbound_text(
                            reset_detail, extra_secret_values=redactions
                        ),
                        diagnostic=spawn_infra_diag,
                    )
            raise RuntimeValidationError(
                reset_phase,
                reset_detail,
                diagnostics=exc_diagnostics,
                cause=exc.cause if isinstance(exc, ProcessRuntimeError) else None,
                failure=reset_failure,
            ) from exc
        receipt["reset"] = "equivalent" if compare_baseline else "restarted"
        receipt["status"] = "passed"
    finally:
        path = authoring / "generic-harness" / "runtime-readiness.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


def _prepare_runtime_work(
    job, work: Path, secrets_path: Path, *, local_runtime: bool
) -> Path:
    """Lay out a disposable runtime workspace: the job's sizes and a private copy of the secrets."""
    runtime = getattr(job, "runtime", None)
    metadata = getattr(job, "metadata", None)
    security = getattr(job, "security", None)
    payload: dict[str, Any] = {
        "job_id": getattr(job, "job_id", ""),
        "runtime": {
            "cpu_units": getattr(runtime, "cpu_units", 1),
            "memory_mb": getattr(runtime, "memory_mb", 512),
        },
    }
    if isinstance(metadata, Mapping) and metadata:
        payload["metadata"] = dict(metadata)
    if security is not None and hasattr(security, "model_dump"):
        payload["security"] = security.model_dump(mode="json")
    (work / "job.json").write_text(json.dumps(payload), encoding="utf-8")
    if local_runtime:
        # Child processes drop to svc-* identities. They need search permission on the
        # disposable workspace parent in order to reach their individually chowned trees;
        # secrets below retain mode 0600 and are injected by the controller.
        work.chmod(0o755)
    secrets = work / "secrets.json"
    secrets.write_bytes(secrets_path.read_bytes())
    secrets.chmod(0o600)
    return secrets


def _runtime_provider(
    job,
    secrets: Path,
    authoring: Path,
    *,
    local_runtime: bool,
    generic: bool,
    allow_install_ladder: bool = True,
):
    """The process runtime provider validation starts the bundle with."""
    capabilities = None if local_runtime else outbound.load_capabilities(unlink=False)
    transport = outbound.RequestsTransport()
    return process_runtime.ProcessRuntimeProvider(
        check_host_engine_binaries=local_runtime,
        secrets_path=secrets,
        secret_purpose_map=hosted_entrypoint.job_secret_purposes(job),
        # A local parity run shares the host/container process namespace and must resolve
        # the same unprivileged identities installed in its image. A hosted sandbox runs
        # each declared user only when the platform granted per-user isolation.
        **(
            {
                "user_resolver": process_runtime.default_user_resolver,
                "require_declared_user": False,
            }
            if local_runtime and os.environ.get("ALK_FIXED_SANDBOX_USER") != "1"
            else process_runtime.hosted_user_resolution()
        ),
        public_url_resolver=(
            None
            if capabilities is None
            else lambda port, ttl: hosted_entrypoint.resolve_hosted_public_url(
                capabilities, transport, port=port, expires_in_seconds=ttl
            )
        ),
        provider_attempt_id=(
            capabilities.attempt_id if capabilities is not None else None
        ),
        provider_expires_at=(
            capabilities.expires_at if capabilities is not None else None
        ),
        generic_artifact_root=(authoring / "generic-harness") if generic else None,
        kit_root=(authoring / "generic-harness") if allow_install_ladder else None,
        runtime_validation=True,
        build_inputs_path=authoring / ".futureagi" / "build-inputs.json",
    )


class ValidationOutcome(int):
    """Scenario count returned by ``validate_once`` together with the live ``drivable`` map."""

    drivable: dict[str, str | None] | None

    def __new__(
        cls, count: int, drivable: dict[str, str | None] | None = None
    ) -> ValidationOutcome:
        instance = super().__new__(cls, count)
        instance.drivable = drivable
        return instance


_REMOTE_CUA_ERROR_MAP: Mapping[str, str] = {
    "target_auth_failed": "cua_endpoint_auth_failed",
    "target_timeout": "cua_endpoint_timeout",
    "target_protocol_error": "cua_endpoint_protocol_error",
    "policy_protocol_error": "cua_endpoint_protocol_error",
    "target_agent_failed": "cua_endpoint_unreachable",
}
_REMOTE_CUA_RETRYABLE_CODES = frozenset(
    {"cua_endpoint_unreachable", "cua_endpoint_timeout"}
)


def _remote_cua_probe_error(
    code: str,
    raw_message: str,
    *,
    secrets: tuple[str, ...],
) -> RuntimeValidationError:
    from .diagnostics import HarnessDiagnostic
    from .job import FailureDomain, HarnessFailure, HarnessStage

    redacted = outbound.redact_outbound_text(
        raw_message, extra_secret_values=secrets
    )
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="cua_endpoint",
        code=code,
        message=raw_message,
        secret_values=secrets,
    )
    failure = HarnessFailure(
        domain=FailureDomain.AGENT,
        stage=HarnessStage.CONNECTING_AGENT,
        code=code,
        message=redacted,
        retryable=code in _REMOTE_CUA_RETRYABLE_CODES,
    )
    return RuntimeValidationError(
        "runtime",
        f"{code}: {redacted}",
        diagnostics=(diagnostic,),
        failure=failure,
    )


def _remote_cua_platform_error(
    raw_message: str,
    *,
    secrets: tuple[str, ...] = (),
) -> RuntimeValidationError:
    from .diagnostics import HarnessDiagnostic
    from .job import HarnessFailure, HarnessStage

    redacted = outbound.redact_outbound_text(
        raw_message, extra_secret_values=secrets
    )
    diagnostic = HarnessDiagnostic.create(
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
        component="cua_endpoint",
        code="cua_surface_unavailable",
        message=raw_message,
        secret_values=secrets,
    )
    failure = HarnessFailure(
        domain=diagnostic.domain,
        stage=diagnostic.stage,
        code=diagnostic.code,
        message=redacted,
        retryable=diagnostic.retryable,
    )
    return RuntimeValidationError(
        "runtime",
        f"{diagnostic.code}: {redacted}",
        diagnostics=(diagnostic,),
        failure=failure,
    )


async def _probe_remote_cua_endpoint(
    *,
    job: HarnessJob,
    bundle: Path,
    provider: ProcessRuntimeProvider,
    runtime: EnvironmentRuntime,
    factory: ProcessWorldFactory,
    work: Path,
    scenarios: Sequence[Scenario],
    target_secret_values: Mapping[str, str] | None,
    redaction_values: Mapping[str, str] | None = None,
    deadline_s: float = 90.0,
) -> CheckStatus:
    """Prove a remote ``cua_endpoint`` over one real ``alk.cua-turn.v1`` round trip."""
    from .hosted_scheduler import CallAborted
    from .surface_agent import (
        CUA_ENDPOINT_TOKEN_SECRET,
        probe_endpoint,
        surface_task_for,
    )

    await provider.reset(runtime, work_directory=work)
    world = await factory.create(runtime, rng=random.Random(job.seed or 0))
    browser = getattr(world, "browser_session", None)
    desktop = getattr(world, "desktop_session", None)
    if browser is None and desktop is None:
        raise _remote_cua_platform_error(
            "surface_unavailable: remote CUA validation world has no browser or desktop attached"
        )

    has_desktop = desktop is not None
    job_metadata = getattr(job, "metadata", None)
    representative = None
    for candidate in sorted(
        scenarios or (),
        key=lambda item: str(getattr(item, "scenario_key", "") or ""),
    ):
        task = surface_task_for(
            bundle,
            candidate,
            job_metadata,
            has_desktop=has_desktop,
        )
        if str(task.get("instruction") or "").strip():
            representative = candidate
            break
    if representative is None:
        raise RuntimeValidationError(
            "scenarios",
            "Remote CUA validation requires a representative scenario with a surface instruction",
        )

    token = (target_secret_values or {}).get(CUA_ENDPOINT_TOKEN_SECRET)
    secrets = tuple(
        dict.fromkeys(
            str(value)
            for value in (
                token,
                *(
                    redaction_values.values()
                    if isinstance(redaction_values, Mapping)
                    else ()
                ),
            )
            if value
        )
    )
    try:
        episode = await probe_endpoint(
            job,
            bundle,
            representative,
            world,
            token=token,
            deadline_s=deadline_s,
        )
    except CallAborted as exc:
        mapped = _REMOTE_CUA_ERROR_MAP.get(exc.code)
        if mapped is not None:
            raise _remote_cua_probe_error(
                mapped, str(exc), secrets=secrets
            ) from exc
        raise _remote_cua_platform_error(str(exc), secrets=secrets) from exc

    if episode.turns >= 1:
        return CheckStatus.PASSED
    if episode.status == "deadline_exceeded":
        raise _remote_cua_probe_error(
            "cua_endpoint_timeout",
            f"cua_endpoint completed 0 turns ({episode.status})",
            secrets=secrets,
        )
    raise _remote_cua_platform_error(
        f"surface_observe_timeout: remote CUA surface failed before first turn ({episode.status})",
        secrets=secrets,
    )


async def validate_once(
    job,
    source: Path,
    authoring: Path,
    *,
    secrets_path=Path("/run/futureagi/secrets.json"),
    local_runtime: bool = False,
    reuse_invariants_only: bool = False,
    skip_invariants: bool = False,
    warn_on_source_invariants: bool = False,
    invariant_warnings: list[str] | None = None,
    review=None,
    readiness_only: bool = False,
    preserve_authored: bool = False,
    provider_metadata: Mapping[str, Any] | None = None,
) -> ValidationOutcome:
    """Certify the live runtime; preserve_authored keeps approved pre-run conversations unchanged."""
    from .bundle_author_v2 import author_bundle_v2
    from .compose_integration import enabled as compose_enabled
    from .hosted_compose_bootstrap import initialize_hosted_compose
    from .contract import AgentContract
    from .hosted_entrypoint import ProcessWorldFactory, job_secret_purposes
    from .hosted_scheduler import _classify_ready, _run_phase
    from .job import (
        ProviderExecutionMode,
        SourceKind,
        provider_owns_tool_execution,
        provider_records_run_tools,
    )
    from .process_preflight import preflight_bundle
    from .process_runtime import ProcessRuntimeError
    from .scenario_source import does_nothing, load_scenarios
    from .source_data_invariants import SourceInvariantViolation, author_invariants, check_invariants
    from .tool_certification import ToolAvailability, certification_source, certify_tool_inventory

    broker_socket = None
    if not local_runtime:
        broker_socket = await asyncio.to_thread(initialize_hosted_compose, job, source)
        if broker_socket is not None:
            os.environ["ALK_COMPOSE_BROKER_SOCKET"] = str(broker_socket)

    if getattr(job, "require_tool_workflow", False):
        from .contract import validate_tool_workflow

        try:
            validate_tool_workflow(
                AgentContract.model_validate_json(
                    (authoring / "contract.json").read_text(encoding="utf-8")
                )
            )
        except (ValueError, OSError) as exc:
            raise RuntimeValidationError("environment", str(exc)) from exc

    external_provider = (
        getattr(getattr(job, "source", None), "kind", None) is SourceKind.PROVIDER
        and getattr(getattr(job, "agent", None), "mode", None)
        is ProviderExecutionMode.CONNECT_ONLY
    )
    # A certify-only job may not say how its agent runs; the bundle it reseals does.
    provider_owned_tools = provider_records_run_tools(
        provider_metadata
    ) or provider_owns_tool_execution(job)
    generic = bool(
        isinstance(getattr(job, "metadata", None), dict)
        and job.metadata.get("generic_harness_v1") is True
    )
    if readiness_only and not generic:
        raise RuntimeValidationError(
            "runtime", "Early readiness requires the generic runtime"
        )
    if readiness_only:
        (authoring / "generic-harness" / "runtime-readiness.json").unlink(
            missing_ok=True
        )
        if remote_cua_surface(job) is not None:
            return ValidationOutcome(0)
    if generic:
        from .certification import GenericHarnessArtifactStore

        artifact_root = authoring / "generic-harness"
        # A prior certified bundle is an output of validation, never an input to a fresh
        # validation attempt.  Remove it before compiling so repairs cannot accidentally
        # validate yesterday's environment.
        shutil.rmtree(artifact_root / "certified-bundle", ignore_errors=True)
        (artifact_root / GenericHarnessArtifactStore.RUNTIME_EVIDENCE).unlink(
            missing_ok=True
        )
        (artifact_root / GenericHarnessArtifactStore.CERTIFICATION).unlink(
            missing_ok=True
        )
        (authoring / "runtime-validation.json").unlink(missing_ok=True)
        if not external_provider and (authoring / "contract.json").is_file():
            from .runtime_repair import detect_unsupported_chat_ingress

            try:
                saved_contract = AgentContract.model_validate_json(
                    (authoring / "contract.json").read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                logger.debug(
                    "skipping early repl ingress check for unreadable contract",
                    exc_info=True,
                )
                saved_contract = None
            if saved_contract is not None:
                unsupported_refusal = detect_unsupported_chat_ingress(
                    source, saved_contract
                )
                if unsupported_refusal is not None:
                    raise _unsupported_chat_ingress_error(unsupported_refusal)
                # Primary hosted refusal site: runs before author_bundle_v2, compose compilation,
                # resolve_environment_plan, and any container provisioning (covering --await-harness,
                # --certify-only, and full validate_and_repair builds).
                voice_error = check_unsupported_voice_transport(
                    source, saved_contract, job
                )
                if voice_error is not None:
                    raise voice_error

    # The real execution consumes its credential file. Validation gets a private copy,
    # with the same purpose map, so it cannot destroy the execution handoff.
    temporary_parent = authoring.parent
    if local_runtime:
        # The local sandbox itself runs in Docker while ProcessRuntimeProvider may ask the
        # host Docker daemon to build/start submitted Compose services.  A path in the sandbox's
        # private artifact volume is not visible to that daemon.  The upload root is deliberately
        # bind-mounted at the same absolute path on both sides, so use it for disposable runtime
        # candidates when present.  A plain local CLI has no such variable and keeps the historic
        # authoring-adjacent temporary directory.
        shared_root = os.environ.get("ALK_SANDBOX_UPLOAD_ROOT", "").strip()
        if shared_root:
            temporary_parent = Path(shared_root).expanduser().resolve()
            temporary_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="runtime-validation-", dir=temporary_parent
    ) as root:
        work = Path(root)
        from . import input_requests

        from .process_diagnostics import filter_harness_diagnostic_redactions

        build_input_values = input_requests.sync_non_secret_build_inputs(job, authoring)
        redactable_build_inputs = (
            filter_harness_diagnostic_redactions(
                {
                    key: value
                    for key, value in build_input_values.items()
                    if len(value) >= outbound._SHORTEST_REDACTABLE_SECRET
                },
                target_only=True,
            )
            or {}
        )
        secrets = _prepare_runtime_work(
            job, work, secrets_path, local_runtime=local_runtime
        )
        raw_secrets = json.loads(secrets.read_text())
        purposes = job_secret_purposes(job)
        filtered_raw_secrets = (
            filter_harness_diagnostic_redactions(raw_secrets, purposes=purposes) or {}
        )
        # Redact both secrets and non-secret build inputs long enough not to be short config
        # values (e.g. "3") so user-supplied values never leak into LLM repair prompts without
        # mangling timestamps and ordinary log text. Real secrets remain unfiltered at any length;
        # verified non-secret target config shapes (e.g. DEFAULT_MODEL, DEFAULT_LLM_FAMILY, local
        # bind HOST/PORT, plain toggles) are exempt from diagnostic redaction on target_provider
        # secrets and non-secret build inputs alike.
        redaction_values = {**redactable_build_inputs, **filtered_raw_secrets}
        process_logs = authoring / "generic-harness" / "process-logs"
        logs_before = set(process_logs.glob("*.log"))
        validation_error = None
        manifest = None
        from .hosted_entrypoint import peek_target_provider_secret_values

        target_secret_values = peek_target_provider_secret_values(secrets, purposes)
        secret_values = tuple(
            dict.fromkeys(
                [
                    *(str(value) for value in filtered_raw_secrets.values()),
                    *redactable_build_inputs.values(),
                ]
            )
        )
        provider = _runtime_provider(
            job,
            secrets,
            authoring,
            local_runtime=local_runtime,
            generic=generic,
        )
        if hasattr(provider, "clear_blocked_egress_hosts"):
            provider.clear_blocked_egress_hosts()
        # Parallel runtime instances inside the one sandbox, each with its own ports and databases.
        # One setting for a build's validation and a Validate's proof (`live_proof.prove_concurrency`).
        requested_lanes = live_proof.prove_concurrency()
        # Setup checks touch only the world's database, so a single-database world checks each
        # scenario on its own clone of the sealed baseline instead of a whole agent stack.
        database_lanes = _database_lanes()
        executor = ThreadPoolExecutor(
            max_workers=max(requested_lanes, database_lanes),
            thread_name_prefix="runtime-validation",
        )
        started = time.monotonic()
        phase = "runtime"
        world_hosts: tuple[str, ...] = ()
        egress_sensitive = False
        try:
            bundle = work / "bundle"
            if not readiness_only and not preserve_authored:
                # A pre-run session written from an actor record that has since changed is written again first.
                from .pre_run import refresh_stale

                await refresh_stale(authoring)
            manifest = await asyncio.to_thread(
                author_bundle_v2,
                source=source,
                job=job,
                authoring=authoring,
                output=bundle,
                include_scenarios=not readiness_only,
            )
            if local_runtime:
                _make_local_seed_files_readable(bundle)
            validation_parallelism = (
                1
                if external_provider or review is not None or readiness_only
                else max(requested_lanes, 2 if generic else 1)
            )
            preflight_bundle(
                bundle,
                manifest,
                parallelism=validation_parallelism,
                secret_refs=job_secret_purposes(job),
                allow_compose=(local_runtime and compose_enabled())
                or broker_socket is not None,
            )
            from .bundle_v2 import RuntimeKindV2

            if manifest.runtime.kind is RuntimeKindV2.COMPOSE:
                from .compose_integration import validate_native

                egress_sensitive = True
                return ValidationOutcome(
                    await validate_native(
                        job=job,
                        source=source,
                        authoring=authoring,
                        bundle=bundle,
                        manifest=manifest,
                        work=work,
                        values=target_secret_values,
                        redactions=redaction_values,
                        executor=executor,
                        readiness_only=readiness_only,
                    )
                )

            egress_sensitive = True
            runtimes = await provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle,
                work_directory=work,
                instances=validation_parallelism,
            )
            world_hosts = tuple(
                dict.fromkeys(
                    host
                    for item in runtimes
                    for host in runtime_endpoint_hosts(item)
                )
            )
            egress_sensitive = False
            if review is not None:
                # Source data review against this world while scenarios are written,
                # preceded once by the existing readiness probe on the running stack.
                await provider.reset(runtimes[0], work_directory=work)
                surface_lookup = getattr(provider, "world_surface", None)
                factory = ProcessWorldFactory(
                    work,
                    bundle,
                    **(
                        {"surface_lookup": surface_lookup}
                        if surface_lookup is not None
                        else {}
                    ),
                )
                if (
                    getattr(review, "_probe_readiness", False)
                    and generic
                    and not external_provider
                    and remote_cua_surface(job) is None
                ):
                    contract = AgentContract.model_validate_json(
                        (bundle / "contract.json").read_text(encoding="utf-8")
                    )
                    if contract.modality != "voice":
                        clear_runtime_proxy_blocked_hosts(runtimes[0])
                        egress_sensitive = True
                        await _probe_runtime_readiness(
                            job=job,
                            source=source,
                            authoring=authoring,
                            manifest=manifest,
                            contract=contract,
                            provider=provider,
                            runtime=runtimes[0],
                            factory=factory,
                            work=work,
                            values=target_secret_values,
                            redactions=redaction_values,
                        )
                        egress_sensitive = False
                world = await factory.create(
                    runtimes[0], rng=random.Random(job.seed or 0)
                )
                await review(world.read_only(), runtimes[0].endpoints)
                return ValidationOutcome(0)
            # From here onward the generated build/start plan has succeeded. Failures belong to
            # the generated world, tool boundary, or scenarios rather than runtime discovery.
            phase = "environment"
            tool_report = None
            action_report = None
            world_isolation = None
            if generic:
                from .action_certification import certify_actions

                contract = AgentContract.model_validate_json(
                    (bundle / "contract.json").read_text(encoding="utf-8")
                )

                tool_report = certify_tool_inventory(
                    contract,
                    bundle,
                    external_provider=provider_owned_tools,
                    source=certification_source(contract, source),
                )
                rejected = {
                    item.tool: item.reason
                    for item in tool_report.tools
                    if item.availability is ToolAvailability.REJECTED
                }
                if rejected:
                    from .diagnostics import DiagnosticLocation, HarnessDiagnostic
                    from .job import HarnessStage

                    diagnostics = tuple(
                        HarnessDiagnostic.create(
                            stage=HarnessStage.VALIDATING_ENVIRONMENT,
                            component="tool_contract",
                            code="tool_schema_mismatch",
                            message=f"{name}: {rejected[name]}",
                            location=DiagnosticLocation(tool=name),
                        )
                        for name in sorted(rejected)
                    )
                    # The contract it was certified from, with each tool's reason, kept among the process logs the
                    # platform stores with a failed attempt's diagnostics.
                    keep_rejected_certification(
                        authoring / "generic-harness" / "process-logs",
                        contract,
                        rejected,
                    )
                    # Each tool with its reason, in the message the platform keeps: the diagnostics alone are not stored.
                    raise RuntimeValidationError(
                        "environment",
                        "Tool contract certification rejected: "
                        + "; ".join(
                            f"{name} ({rejected[name][:200]})"
                            for name in sorted(rejected)
                        )[:2000],
                        diagnostics=diagnostics,
                    )
                source_model = GenericHarnessArtifactStore(
                    authoring / "generic-harness"
                ).read_source_model()
                action_report = certify_actions(source_model.actions, adapter=None)
                build_output = json.loads(
                    (work / "artifacts" / "build.json").read_text(encoding="utf-8")
                )
                conformance = build_output.get("conformance")
                if conformance is False:
                    raise RuntimeValidationError(
                        "environment",
                        "Concurrent world isolation conformance failed: "
                        + str(
                            build_output.get("conformance_reason") or "unknown reason"
                        ),
                    )
                # A source process that genuinely hard-codes its listen port cannot coexist with
                # a second copy in the same network namespace. The process provider enforces that
                # physical constraint by returning exactly one world. There is no concurrent
                # boundary to certify at that supported parallelism; clean lifecycle reuse is
                # still proved independently by reset_equivalence.
                world_isolation = _world_isolation_status(build_output)
            surface_lookup = getattr(provider, "world_surface", None)
            factory = ProcessWorldFactory(
                work,
                bundle,
                **(
                    {"surface_lookup": surface_lookup}
                    if surface_lookup is not None
                    else {}
                ),
            )
            runtime = runtimes[0]
            if readiness_only:
                clear_runtime_proxy_blocked_hosts(runtime)
                egress_sensitive = True
                await _probe_runtime_readiness(
                    job=job,
                    source=source,
                    authoring=authoring,
                    manifest=manifest,
                    contract=contract,
                    provider=provider,
                    runtime=runtime,
                    factory=factory,
                    work=work,
                    values=target_secret_values,
                    redactions=redaction_values,
                )
                egress_sensitive = False
                return 0
            lanes = len(runtimes) or 1
            phase = "scenarios"
            # Loading must not run uploaded module bodies in this credential-bearing controller.
            scenarios = await asyncio.to_thread(load_scenarios, bundle, defer_execution=True)
            if len(scenarios) != job.scenario_count:
                raise RuntimeValidationError(
                    phase, "Runtime scenario count differs from the requested count"
                )
            targets: list = list(runtimes)
            if (
                generic
                and not external_provider
                and await provider.clone_world_database(runtime, "lane0") is not None
            ):
                targets = [
                    f"lane{index}"
                    for index in range(max(1, min(database_lanes, len(scenarios))))
                ]
                lanes = len(targets)

            baseline_state_digest: str | None = None
            cleared: list = []
            collected_invariant_warnings: list[str] = []
            warned_scenario_ids: set[int] = set()
            input_files_updated = False

            def record_invariant_warning(detail: str) -> str:
                redacted = outbound.redact_outbound_text(
                    detail, extra_secret_values=secret_values
                )
                if redacted not in collected_invariant_warnings:
                    collected_invariant_warnings.append(redacted)
                return redacted

            held_invariants: dict[str, list[str]] = {}
            # --certify-only serves both a run cache miss and a strict, run-less validation.
            run_seal = (
                generic
                and reuse_invariants_only
                and not warn_on_source_invariants
                and job.metadata.get("certify_only") is not True
            )

            # A failure under an in-place reset is re-checked once against a full restart.
            in_place = os.environ.get("ALK_VALIDATION_RESET_IN_PLACE", "1") != "0"

            async def check_setups(invariants, suite=None):
                suite = scenarios if suite is None else suite
                failures: list[str] = []
                diagnostics: list = []
                carried_failures: list[tuple[str, Any]] = []

                async def lane(own, against):
                    for scenario in own:
                        try:
                            await check_setup(scenario, invariants, against)
                        except SourceInvariantViolation as exc:
                            held_invariants[scenario.scenario_key] = [
                                outbound.redact_outbound_text(
                                    name, extra_secret_values=secret_values
                                )
                                for name in exc.names
                            ]
                        except RuntimeValidationError as exc:
                            text = str(exc)
                            failures.append(text)
                            diagnostics.extend(exc.diagnostics)
                            if exc.failure is not None:
                                carried_failures.append((text, exc.failure))
                        else:
                            cleared.append(scenario)

                await asyncio.gather(
                    *(
                        lane(suite[index::lanes], targets[index])
                        for index in range(lanes)
                        if suite[index::lanes]
                    )
                )
                if failures:
                    combined_message = "\n".join(sorted(failures))
                    aggregated_failure = None
                    if carried_failures:
                        from .job import FailureDomain

                        ordered = sorted(
                            carried_failures,
                            key=lambda item: (
                                item[1].code != adopted_state.NOT_HOSTED,
                                0 if item[1].domain is not FailureDomain.AGENT else 1,
                                item[0],
                            ),
                        )
                        representative = ordered[0][1]
                        if len(carried_failures) > 1:
                            scenario_keys: set[str] = set()
                            for _, item_failure in carried_failures:
                                details = getattr(item_failure, "details", None) or {}
                                key = details.get("scenario_key")
                                if isinstance(key, str) and key:
                                    scenario_keys.add(key)
                                keys = details.get("scenario_keys")
                                if isinstance(keys, (list, tuple, set)):
                                    scenario_keys.update(
                                        k for k in keys if isinstance(k, str) and k
                                    )
                            merged_details = {
                                "scenario_keys": sorted(scenario_keys),
                                "phase": (
                                    getattr(representative, "details", None) or {}
                                ).get("phase"),
                            }
                        else:
                            merged_details = dict(
                                getattr(representative, "details", None) or {}
                            )
                        aggregated_failure = representative.model_copy(
                            update={
                                "message": combined_message[:2000],
                                "details": merged_details,
                            }
                        )
                    raise RuntimeValidationError(
                        phase,
                        combined_message,
                        diagnostics=diagnostics,
                        failure=aggregated_failure,
                    )

            async def check_setup(scenario, invariants, against=None):
                try:
                    await check_setup_once(scenario, invariants, against, in_place)
                except Exception as exc:
                    if not in_place:
                        raise
                    why = outbound.redact_outbound_text(
                        f"{type(exc).__name__}: {exc}"
                    ).splitlines()[0][:300]
                    print(
                        f"runtime validation: in-place check failed, retrying with a full restart: {why}",
                        flush=True,
                    )
                    await check_setup_once(scenario, invariants, against, False)

            from .local_certified_runtime import LocalCertifiedSink

            phase_sink = LocalCertifiedSink(
                authoring / "generic-harness" / "phase-observations"
            )

            async def check_setup_once(
                scenario,
                invariants,
                against,
                keep_processes,
                *,
                require_ready: bool = False,
            ):
                nonlocal baseline_state_digest, input_files_updated
                if isinstance(against, str):
                    against = await provider.clone_world_database(runtime, against)
                else:
                    against = runtime if against is None else against
                    await provider.reset(
                        against, work_directory=work, keep_processes=keep_processes
                    )
                    if require_ready:
                        runtime_state = getattr(against, "state", None)
                        if (
                            runtime_state is not None
                            and runtime_state != process_runtime.RuntimeState.READY
                        ):
                            from .diagnostics import HarnessDiagnostic
                            from .job import HarnessStage

                            state_label = getattr(runtime_state, "value", runtime_state)
                            detail = (
                                f"{scenario.scenario_key}: agent did not become healthy "
                                f"after restart (state={state_label})"
                            )
                            raise RuntimeValidationError(
                                "runtime",
                                detail,
                                cause=getattr(against, "unhealthy_cause", None),
                                diagnostics=(
                                    HarnessDiagnostic.create(
                                        stage=HarnessStage.BUILDING_ENVIRONMENT,
                                        component="runtime_validation",
                                        code="process_dependency_timeout",
                                        message=detail,
                                    ),
                                ),
                            )
                world = await factory.create(against, rng=random.Random(job.seed or 0))
                if generic and not external_provider:
                    current_digest = _baseline_world_digest(world)
                    if baseline_state_digest is None:
                        baseline_state_digest = current_digest
                    elif current_digest != baseline_state_digest:
                        raise RuntimeValidationError(
                            phase,
                            f"{scenario.scenario_key}: reset did not restore the certified baseline",
                        )
                for name, fn, target, timeout in (
                    ("setup", scenario.setup, world, 30.0),
                    ("ready", scenario.ready, world.read_only(), 15.0),
                ):
                    result = await _run_phase(
                        fn,
                        target,
                        timeout=timeout,
                        phase=name,
                        executor=executor,
                        audit_log=phase_sink.log,
                        audit_context={
                            "scenario_key": scenario.scenario_key,
                            "world_index": against.world_index,
                            "stage": "validation",
                        },
                    )
                    if result.failure:
                        from .diagnostics import HarnessDiagnostic
                        from .job import FailureDomain, HarnessFailure, HarnessStage

                        not_hosted = await _adopted_state_error(
                            world,
                            authoring,
                            scenario,
                            phase=name,
                            code=result.failure.code,
                            detail=f"{name}: {result.failure.code}: {result.failure.message}",
                        )
                        if not_hosted is not None:
                            raise not_hosted
                        detail = f"{scenario.scenario_key}: {name}: {result.failure}"
                        try:
                            domain = FailureDomain(result.failure.domain)
                        except ValueError:
                            domain = FailureDomain.HARNESS
                        diag_code = (
                            "generated_setup_invalid"
                            if name == "setup"
                            else "ready_condition_invalid"
                        )
                        diagnostics = (
                            HarnessDiagnostic.create(
                                stage=HarnessStage.VALIDATING_SCENARIOS,
                                component="runtime_validation",
                                code=diag_code,
                                message=detail,
                            ),
                        )
                        raise RuntimeValidationError(
                            phase,
                            detail,
                            diagnostics=diagnostics,
                            failure=HarnessFailure(
                                domain=domain,
                                stage=HarnessStage.VALIDATING_SCENARIOS,
                                code=result.failure.code,
                                message=detail,
                                retryable=False,
                                details={
                                    "scenario_key": scenario.scenario_key,
                                    "phase": name,
                                },
                            ),
                        )
                    if name == "setup":
                        source_key = (
                            getattr(scenario, "source_scenario_key", None)
                            or scenario.scenario_key
                        )
                        proven_files = await asyncio.to_thread(
                            record_proven_input_files,
                            authoring / "scenarios" / source_key / "scenario.json",
                            world,
                            bundle_doc_path=bundle
                            / "scenarios"
                            / source_key
                            / "scenario.json",
                            scenario_key=scenario.scenario_key,
                        )
                        if proven_files:
                            input_files_updated = True
                        try:
                            await check_invariants(
                                world.read_only(),
                                invariants,
                                scenario_key=scenario.scenario_key,
                            )
                        except Exception as exc:
                            if run_seal and isinstance(exc, SourceInvariantViolation):
                                raise
                            detail = f"{scenario.scenario_key}: source data: {exc}"
                            if warn_on_source_invariants and isinstance(exc, ValueError):
                                warned_scenario_ids.add(id(scenario))
                                redacted = record_invariant_warning(detail)
                                print(
                                    f"runtime validation: warning: {redacted}",
                                    flush=True,
                                )
                            else:
                                raise RuntimeValidationError(
                                    phase,
                                    detail,
                                    diagnostics=_invariants_violated(detail)
                                    if reuse_invariants_only and isinstance(exc, ValueError)
                                    else (),
                                ) from exc
                    if name == "ready":
                        verdict = _classify_ready(result.value)
                        if verdict.broken or not verdict.held:
                            from .diagnostics import HarnessDiagnostic
                            from .job import FailureDomain, HarnessFailure, HarnessStage

                            not_hosted = await _adopted_state_error(
                                world,
                                authoring,
                                scenario,
                                phase=name,
                                code="ready_not_ready",
                                detail="ready precondition did not hold",
                            )
                            if not_hosted is not None:
                                raise not_hosted
                            detail = (
                                f"{scenario.scenario_key}: ready precondition did not hold"
                            )
                            raise RuntimeValidationError(
                                phase,
                                detail,
                                diagnostics=(
                                    HarnessDiagnostic.create(
                                        stage=HarnessStage.VALIDATING_SCENARIOS,
                                        component="runtime_validation",
                                        code="ready_condition_invalid",
                                        message=detail,
                                    ),
                                ),
                                failure=HarnessFailure(
                                    domain=FailureDomain.SIMULATOR,
                                    stage=HarnessStage.VALIDATING_SCENARIOS,
                                    code="ready_not_ready",
                                    message=detail,
                                    retryable=False,
                                    details={
                                        "scenario_key": scenario.scenario_key,
                                        "phase": "ready",
                                    },
                                ),
                            )

            async def restart_for_agent_call(scenario) -> None:
                # The agent is called next: use a full restart so its DB pool never holds
                # terminated backends, and fail fast if the restarted runtime stays unhealthy.
                await check_setup_once(scenario, [], None, False, require_ready=True)

            print(
                f"runtime validation: {len(scenarios)} scenarios across {lanes} lane"
                f"{'s' if lanes != 1 else ''}, environment ready in "
                f"{time.monotonic() - started:.0f}s",
                flush=True,
            )
            invariants: list = []
            if external_provider:
                # A connect-only provider owns its state and executes its tools outside
                # this sandbox. There is no harness-owned source database to probe or
                # seed, so source-data invariant review would invent a local environment.
                print(
                    "runtime validation: external provider black-box mode; "
                    "skipping local source-data invariant review",
                    flush=True,
                )
                active = [
                    scenario
                    for scenario in scenarios
                    if not (
                        does_nothing(scenario.setup) and does_nothing(scenario.ready)
                    )
                ]
                print(
                    f"runtime validation: {len(scenarios) - len(active)} of {len(scenarios)} "
                    "scenarios set up nothing and hold by construction; walking the rest",
                    flush=True,
                )
                await check_setups(invariants, active)
                if generic:
                    manifest = seal_provider_metadata(
                        bundle, manifest, provider_metadata
                    )
                    _write_runtime_evidence(
                        job=job,
                        authoring=authoring,
                        manifest=manifest,
                        source=source,
                        count=len(scenarios),
                        external_provider=True,
                        tool_report=tool_report,
                        action_report=action_report,
                        reset_equivalence=CheckStatus.NOT_APPLICABLE,
                        world_isolation=CheckStatus.NOT_APPLICABLE,
                        chat_ingress=CheckStatus.NOT_APPLICABLE,
                    )
                    _freeze_certified_bundle(bundle, authoring)
                return ValidationOutcome(len(scenarios))

            async def check_chat(suite):
                from .chat_call_runner import (
                    _scenario_document,
                    _with_scenario_edits,
                    _tools,
                )
                from .chat_readiness import probe_chat_ingress, probe_chat_workflow

                chat_ingress = CheckStatus.NOT_APPLICABLE
                interface = contract.runtime.interface if contract.runtime else None
                if remote_cua_surface(job) is not None:
                    chat_ingress = await _probe_remote_cua_endpoint(
                        job=job,
                        bundle=bundle,
                        provider=provider,
                        runtime=runtime,
                        factory=factory,
                        work=work,
                        scenarios=scenarios,
                        target_secret_values=target_secret_values,
                        redaction_values=redaction_values,
                    )
                elif contract.modality != "voice":
                    if interface is None or interface.kind not in {
                        "http",
                        "callable",
                        "command",
                        "mcp",
                    }:
                        raise RuntimeValidationError(
                            "runtime",
                            "generated_runtime_plan_invalid: unsupported chat ingress",
                        )
                    if not suite:
                        if not held_invariants:
                            raise RuntimeValidationError(
                                "environment",
                                "Chat readiness requires a representative scenario",
                            )
                        # Setup checks may have changed the world before every scenario was held.
                        # Start the readiness probe from a fresh runtime baseline.
                        await provider.reset(runtime, work_directory=work)
                        await _probe_runtime_readiness(
                            job=job,
                            source=source,
                            authoring=authoring,
                            manifest=manifest,
                            contract=contract,
                            provider=provider,
                            runtime=runtime,
                            factory=factory,
                            work=work,
                            values=target_secret_values,
                            redactions=redaction_values,
                        )
                        return CheckStatus.PASSED
                    _require_scenario_request_variables(
                        suite, bundle, job, interface
                    )
                    from .job import actors_on, job_actors_switch

                    sends_starts_with = actors_on(job_actors_switch(job))
                    candidates = _representative_chat_candidates(
                        suite, bundle, sends_starts_with=sends_starts_with
                    )
                    representative = candidates[0]
                    endpoint = runtime.endpoints.get("target_http")
                    if endpoint is None:
                        raise RuntimeValidationError(
                            "runtime",
                            "generated_runtime_plan_invalid: target_http is absent",
                        )
                    egress_sensitive = True
                    if _scenario_requires_tool_evidence(
                        representative, sends_starts_with=sends_starts_with
                    ):
                        probe_order = list(candidates[:2])
                        if len(candidates) > 2 and candidates[-1] not in probe_order:
                            probe_order.append(candidates[-1])
                        last_workflow_exc: Exception | None = None
                        for candidate in probe_order:
                            representative = candidate
                            await restart_for_agent_call(representative)
                            clear_runtime_proxy_blocked_hosts(runtime)
                            try:
                                await probe_chat_workflow(
                                    job=job,
                                    source=source,
                                    bundle=bundle,
                                    authoring=authoring,
                                    work_directory=work,
                                    runtime=runtime,
                                    scenario=representative,
                                    candidate_hash=_generic_candidate_hash(
                                        source, authoring
                                    ),
                                    bundle_digest=manifest.digest,
                                    secret_values=target_secret_values,
                                    redaction_values=redaction_values,
                                    evidence_seam=manifest.runtime.evidence_seam,
                                )
                                last_workflow_exc = None
                                break
                            except RuntimeValidationError as exc:
                                last_workflow_exc = exc
                                diag_codes = {
                                    getattr(d, "code", "")
                                    for d in (exc.diagnostics or ())
                                }
                                # One prompt answered without tools is the agent's
                                # choice; every candidate doing so is the failure.
                                # Binding and tool_events errors share the code and
                                # fail fast instead of masking their diagnostic.
                                retryable_candidate = bool(
                                    diag_codes
                                    & {
                                        "chat_ingress_timeout",
                                        "chat_ingress_failed",
                                        "chat_target_failed",
                                    }
                                ) or exc.retryable_probe_candidate
                                if (
                                    not retryable_candidate
                                    or candidate is probe_order[-1]
                                ):
                                    raise
                                logger.warning(
                                    "seal chat workflow probe failed on %s (%s); trying next representative scenario",
                                    representative.scenario_key,
                                    ", ".join(sorted(diag_codes)) or type(exc).__name__,
                                )
                        if last_workflow_exc is not None:
                            raise last_workflow_exc
                    else:
                        await restart_for_agent_call(representative)
                        clear_runtime_proxy_blocked_hosts(runtime)
                        source_key = (
                            getattr(representative, "source_scenario_key", None)
                            or representative.scenario_key
                        )
                        document = _with_scenario_edits(
                            _scenario_document(bundle, source_key),
                            job.metadata,
                            source_key,
                        )
                        since = time.time()
                        probe_timeout, probe_headers = (
                            _readiness_probe_timeout_and_headers(
                                job, contract, interface
                            )
                        )
                        await probe_chat_ingress(
                            interface=interface,
                            endpoint=endpoint.address,
                            document=document,
                            scenario_key=representative.scenario_key,
                            authoring=authoring,
                            candidate_hash=_generic_candidate_hash(source, authoring),
                            bundle_digest=manifest.digest,
                            secret_values=target_secret_values,
                            redaction_values=redaction_values,
                            local_auth_values=getattr(
                                runtime, "_local_auth_values", None
                            ),
                            tools=_tools(contract) if interface.include_tools else (),
                            scenario_id=representative.scenario_id,
                            timeout=probe_timeout,
                            job=job,
                            runtime=runtime,
                            **({"headers": probe_headers} if probe_headers else {}),
                        )
                        # A test message can call tools too; then ask for the rest.
                        try:
                            called = call_runner.collect_file_tool_calls(runtime)
                        except Exception as unread:  # noqa: BLE001 - no trace, nothing observed
                            logger.warning(
                                "agent's tool trace not read: %s", type(unread).__name__
                            )
                            logger.debug("the failure in full", exc_info=True)
                            called = ()
                        tool_routing.record_tool_routing(
                            authoring,
                            representative.scenario_key,
                            contract,
                            runtime,
                            received=tool_routing.world_call_log(runtime, since),
                            reported=called,
                            bundle=bundle,
                        )
                    egress_sensitive = False
                    # Whichever conversation qualified the agent, each tool it did not show is asked once.
                    await tool_routing.request_uncovered_tools(
                        interface=interface,
                        endpoint=endpoint.address,
                        runtime=runtime,
                        contract=contract,
                        authoring=authoring,
                        bundle=bundle,
                        source=source,
                        secret_values=target_secret_values,
                        candidate_hash=_generic_candidate_hash(source, authoring),
                        local_auth_values=getattr(runtime, "_local_auth_values", None),
                        work_directory=work,
                    )
                    chat_ingress = CheckStatus.PASSED
                return chat_ingress

            chat_ingress = CheckStatus.NOT_APPLICABLE
            if generic and not run_seal:
                chat_ingress = await check_chat(scenarios)
            phase = "environment"
            await provider.reset(runtime, work_directory=work)
            baseline = await factory.create(runtime, rng=random.Random(job.seed or 0))
            if skip_invariants:
                print(
                    "source-data invariants: skipped for an uploaded bundle "
                    "(seed is digest-verified)",
                    flush=True,
                )
                invariants[:] = []
            else:
                from .source_data_invariants import SourceInvariantReviewEmptyError

                print("runtime validation: reviewing source data invariants", flush=True)
                try:
                    invariants[:] = await author_invariants(
                        source,
                        authoring,
                        baseline.read_only(),
                        endpoints=runtime.endpoints,
                        reuse_only=reuse_invariants_only,
                        allow_empty_on_reuse=warn_on_source_invariants,
                        remote_surface=remote_cua_surface(job),
                    )
                except SourceInvariantReviewEmptyError as exc:
                    if warn_on_source_invariants:
                        redacted = record_invariant_warning(str(exc))
                        print(f"runtime validation: warning: {redacted}", flush=True)
                        invariants[:] = []
                    else:
                        from .diagnostics import HarnessDiagnostic
                        from .job import FailureDomain, HarnessFailure, HarnessStage

                        diagnostic = HarnessDiagnostic.create(
                            stage=HarnessStage.VALIDATING_ENVIRONMENT,
                            component="source_data_invariants",
                            code="source_invariant_review_empty",
                            message=str(exc),
                        )
                        failure = HarnessFailure(
                            domain=FailureDomain.INFRASTRUCTURE,
                            stage=HarnessStage.VALIDATING_ENVIRONMENT,
                            code="source_invariant_review_empty",
                            message=str(exc),
                            retryable=False,
                        )
                        raise RuntimeValidationError(
                            phase,
                            str(exc),
                            diagnostics=(diagnostic,),
                            failure=failure,
                        ) from exc
                # Review probes may have effects; none belongs in the test baseline.
                await provider.reset(runtime, work_directory=work)
                baseline = await factory.create(runtime, rng=random.Random(job.seed or 0))
            try:
                await check_invariants(baseline.read_only(), invariants)
            except ValueError as exc:
                if warn_on_source_invariants:
                    detail = f"baseline: {exc}"
                    redacted = record_invariant_warning(detail)
                    print(f"runtime validation: warning: {redacted}", flush=True)
                elif not reuse_invariants_only:
                    raise
                else:
                    raise RuntimeValidationError(
                        phase, str(exc), diagnostics=_invariants_violated(str(exc))
                    ) from exc
            if generic:
                from .action_certification import certify_actions

                source_model = GenericHarnessArtifactStore(
                    authoring / "generic-harness"
                ).read_source_model()
                action_report = certify_actions(
                    source_model.actions,
                    adapter=_GeneratedWorldActionAdapter(baseline),
                )
                GenericHarnessArtifactStore(
                    authoring / "generic-harness"
                ).write_action_certification(action_report)
                from .action_certification import ActionProbeStatus
                from .diagnostics import DiagnosticLocation, HarnessDiagnostic
                from .job import HarnessStage

                failed_actions = [
                    item
                    for item in action_report.actions
                    if item.status is ActionProbeStatus.FAILED
                ]
                if failed_actions:
                    raise RuntimeValidationError(
                        "environment",
                        "Action behavior certification failed: "
                        + ", ".join(item.action for item in failed_actions),
                        diagnostics=tuple(
                            HarnessDiagnostic.create(
                                stage=HarnessStage.VALIDATING_ENVIRONMENT,
                                component="action_behavior",
                                code="action_probe_failed",
                                message=f"{item.action}: {item.reason}",
                                location=DiagnosticLocation(tool=item.action),
                            )
                            for item in failed_actions
                        ),
                    )
                # Probes may mutate the disposable world. Restore before scenario checks.
                await provider.reset(runtime, work_directory=work)
                baseline = await factory.create(
                    runtime, rng=random.Random(job.seed or 0)
                )
            phase = "scenarios"
            walk = time.monotonic()
            pending = scenarios
            if generic:
                # A scenario that already passed against this exact baseline, bundle and
                # invariants passes again, so a repair re-checks only what failed or changed.
                baseline_state_digest = _baseline_world_digest(baseline)
                passed_path = authoring / "generic-harness" / "setup-checks-passed.json"
                passed = (
                    set(json.loads(passed_path.read_text(encoding="utf-8")))
                    if passed_path.is_file()
                    else set()
                )
                key_of = dict(
                    zip(
                        map(id, scenarios),
                        _setup_check_keys(bundle, invariants, baseline_state_digest),
                    )
                )
                pending = [item for item in scenarios if key_of[id(item)] not in passed]
            try:
                await check_setups(invariants, pending)
            finally:
                if generic:
                    passed.update(
                        key_of[id(item)]
                        for item in cleared
                        if id(item) not in warned_scenario_ids
                    )
                    passed_path.write_text(
                        json.dumps(sorted(passed)) + "\n", encoding="utf-8"
                    )
            print(
                f"runtime validation: setup pass {time.monotonic() - walk:.0f}s for "
                f"{len(pending)} of {len(scenarios)} scenarios with {len(invariants)} "
                f"invariants, complete in {time.monotonic() - started:.0f}s",
                flush=True,
            )
            runnable = [
                one for one in scenarios if one.scenario_key not in held_invariants
            ]
            if generic and held_invariants:
                # Publish held-case metadata on the manifest before chat readiness so the
                # receipt carries the digest of the bundle that will be frozen.
                manifest = manifest.model_copy(
                    update={
                        "metadata": {
                            **manifest.metadata,
                            bundle_v2.SCENARIO_INVARIANT_FAILURES: held_invariants,
                        }
                    }
                )
                manifest = manifest.model_copy(
                    update={"digest": bundle_v2.seal_bundle_v2(manifest)}
                )
            if run_seal:
                chat_ingress = await check_chat(runnable)
            if not readiness_only:
                # While the stack is up, play each case's reference and controls through the
                # service-backed and MCP Toolbox tools for real; never fails validation.
                try:
                    await play_this_attempt(
                        runtimes=runtimes,
                        authoring=authoring,
                        contract=AgentContract.model_validate_json(
                            (bundle / "contract.json").read_text(encoding="utf-8")
                        ),
                        runtime=runtime,
                        provider=provider,
                        factory=factory,
                        work=work,
                        seed=job.seed or 0,
                        **(
                            {"allowed_keys": {one.scenario_key for one in runnable}}
                            if held_invariants
                            else {}
                        ),
                    )
                except Exception as exc:  # noqa: BLE001 - live proofs only add evidence
                    why = outbound.redact_outbound_text(
                        f"{type(exc).__name__}: {exc}"
                    ).splitlines()[0][:300]
                    print(f"runtime validation: live proofs not run: {why}", flush=True)
                    # No case was played: those whose steps only the live runtime could run are not proved.
                    from .proofs import proof_key
                    from .scenario_tools import load_scenarios

                    live_proof.write_unplayed(
                        authoring,
                        {proof_key(one): why for one in load_scenarios(authoring)},
                    )
            if generic:
                await provider.reset(runtime, work_directory=work)
                reset_world = await factory.create(
                    runtime, rng=random.Random(job.seed or 0)
                )
                if (
                    baseline_state_digest is None
                    or _baseline_world_digest(reset_world) != baseline_state_digest
                ):
                    raise RuntimeValidationError(
                        "environment",
                        "Final reset did not restore the certified baseline",
                    )
                (
                    rl_eligible,
                    rl_blocked_reason,
                    surface_soft_problems,
                ) = await _certify_surface(
                    job=job,
                    authoring=authoring,
                    bundle=bundle,
                    manifest=manifest,
                    contract=contract,
                    provider=provider,
                    runtime=runtime,
                    factory=factory,
                    work=work,
                    seed=job.seed or 0,
                    resolved_secrets=redaction_values,
                    secrets_path=secrets_path,
                )
                cert_artifact = authoring / "generic-harness" / "cua-certification.json"
                meta_updates: dict[str, Any] = {}
                if cert_artifact.is_file():
                    shutil.copyfile(cert_artifact, bundle / "cua-certification.json")
                    eligible = bool(rl_eligible)
                    meta_updates["rl_eligible"] = eligible
                    if not eligible:
                        if rl_blocked_reason:
                            meta_updates["rl_blocked_reason"] = rl_blocked_reason
                    elif (
                        isinstance(getattr(manifest, "metadata", None), Mapping)
                        and "rl_blocked_reason" in manifest.metadata
                    ):
                        meta_updates["rl_blocked_reason"] = None
                elif not rl_eligible:
                    meta_updates["rl_eligible"] = False
                    if rl_blocked_reason:
                        meta_updates["rl_blocked_reason"] = rl_blocked_reason
                if held_invariants:
                    (bundle / bundle_v2.BUNDLE_V2_MANIFEST).write_text(
                        manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
                    )
                if input_files_updated or cert_artifact.is_file() or meta_updates:
                    manifest = _reseal_bundle_manifest(
                        bundle, metadata_updates=meta_updates
                    )
                manifest = seal_provider_metadata(bundle, manifest, provider_metadata)
                _write_runtime_evidence(
                    job=job,
                    authoring=authoring,
                    manifest=manifest,
                    source=source,
                    stubbed_stdio_mcp=getattr(provider, "stubbed_stdio_mcp", False),
                    count=len(scenarios) - len(held_invariants),
                    external_provider=False,
                    tool_report=tool_report,
                    action_report=action_report,
                    reset_equivalence=CheckStatus.PASSED,
                    world_isolation=world_isolation,
                    chat_ingress=chat_ingress,
                    invariants_skipped=skip_invariants,
                    source_invariants_warnings=tuple(collected_invariant_warnings),
                    source_invariants_skipped=bool(
                        warn_on_source_invariants and not invariants
                    ),
                )
                # Freeze the exact bytes that passed the real runtime checks.  Recompiling from
                # the authoring archive in the execution sandbox can otherwise drift on inputs
                # that are deliberately outside the source fingerprint (generated build/cache
                # artifacts are one example).  The consumer re-verifies the certificate and all
                # authoring fingerprints before accepting this directory.
                _freeze_certified_bundle(bundle, authoring)
                if surface_soft_problems:
                    raise RuntimeValidationError(
                        _cua_certification_repair_phase(surface_soft_problems),
                        "; ".join(
                            f"{p.code}: {p.detail}" for p in surface_soft_problems
                        ),
                        severity="soft",
                        soft_problems=surface_soft_problems,
                    )
            if invariant_warnings is not None:
                for warning in sorted(collected_invariant_warnings):
                    if warning not in invariant_warnings:
                        invariant_warnings.append(warning)
            drivable: dict[str, str | None] | None = None
            if generic:
                from .tool_certification import drivable_tools

                try:
                    drivable = drivable_tools(contract, tool_report, runtime.endpoints)
                except Exception as exc:
                    logger.warning(
                        "Could not compute drivable tools for rl-serve.json: %s: %s",
                        type(exc).__name__,
                        exc,
                    )
                    drivable = None
            return ValidationOutcome(len(scenarios), drivable)
        except RuntimeValidationError as exc:
            from .input_needed import missing_inputs_from_exception

            detected_input = exc.input_request or missing_inputs_from_exception(
                exc,
                failed_stage="validating_environment",
                resume_stage="validation",
            )
            validation_error = RuntimeValidationError(
                exc.phase,
                outbound.redact_outbound_text(
                    str(exc), extra_secret_values=secret_values
                ),
                diagnostics=exc.diagnostics,
                cause=exc.cause,
                failure=exc.failure,
                severity=exc.severity,
                soft_problems=exc.soft_problems,
                input_request=detected_input,
                blocked_egress_notes=exc.blocked_egress_notes,
                unconfirmed_proxy_blocked_hosts=exc.unconfirmed_proxy_blocked_hosts,
                reason=exc.reason,
                origin_error_type=exc.origin_error_type,
                origin_stage=exc.origin_stage,
                origin_code=exc.origin_code,
            )
        except Exception as exc:
            from .input_needed import (
                manifest_target_secret_names,
                missing_inputs_from_exception,
            )

            exc_diagnostics = tuple(getattr(exc, "diagnostics", ()))
            exc_failure = getattr(exc, "failure", None)
            redacted_detail = outbound.redact_outbound_text(
                f"{type(exc).__name__}: {exc}", extra_secret_values=secret_values
            )
            if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                # Generated data cannot repair the infrastructure trust store.
                phase = "infrastructure"
            if (
                spawn_infra_diag := _find_spawn_infrastructure_diagnostic(
                    exc_diagnostics
                )
            ) is not None:
                phase = "infrastructure"
                if exc_failure is None:
                    exc_failure = _spawn_infrastructure_failure(
                        exc,
                        detail=redacted_detail,
                        diagnostic=spawn_infra_diag,
                    )
            detected_input = missing_inputs_from_exception(
                exc,
                failed_stage="validating_environment",
                resume_stage="validation",
                candidate_env_names=(
                    manifest_target_secret_names(manifest)
                    if manifest is not None
                    else ()
                ),
            )
            origin_error_type, origin_stage, origin_code = _extract_error_origin(exc)
            validation_error = RuntimeValidationError(
                phase,
                redacted_detail,
                diagnostics=exc_diagnostics,
                cause=exc.cause if isinstance(exc, ProcessRuntimeError) else None,
                failure=exc_failure,
                input_request=detected_input,
                reason=reason_of(exc),
                origin_error_type=origin_error_type,
                origin_stage=origin_stage,
                origin_code=origin_code,
            )
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
            await provider.close(work_directory=work)
        if validation_error is not None:
            from .process_diagnostics import retained_process_evidence

            raw_process_evidence = ""
            try:
                raw_process_evidence = retained_process_evidence(
                    process_logs, logs_before, redaction_values
                )
            except OSError:
                raw_process_evidence = ""

            if validation_error.failure is None and egress_sensitive:
                provider_blocked = (
                    provider.blocked_egress_hosts()
                    if hasattr(provider, "blocked_egress_hosts")
                    else ()
                )
                proxy_blocked = tuple(
                    dict.fromkeys(
                        (
                            *provider_blocked,
                            *validation_error.unconfirmed_proxy_blocked_hosts,
                        )
                    )
                )
                detection = analyze_blocked_egress(
                    allowed_hosts=effective_egress_allowed_hosts(job),
                    proxy_blocked_hosts=proxy_blocked,
                    world_hosts=world_hosts,
                    texts=(str(validation_error), raw_process_evidence),
                )
                if detection.confirmed_hosts:
                    from .job import FailureCause, HarnessStage

                    egress_failure = egress_blocked_failure(
                        detection.confirmed_hosts,
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    )
                    diagnostic = egress_blocked_diagnostic(
                        detection.confirmed_hosts,
                        stage=HarnessStage.VALIDATING_ENVIRONMENT,
                    )
                    validation_error = RuntimeValidationError(
                        "environment",
                        egress_failure.message,
                        diagnostics=(diagnostic,),
                        cause=FailureCause.EGRESS_BLOCKED,
                        failure=egress_failure,
                    )
                else:
                    note_hosts = tuple(
                        dict.fromkeys(
                            (
                                *validation_error.blocked_egress_notes,
                                *detection.note_hosts,
                            )
                        )
                    )
                    if note_hosts:
                        from .job import HarnessStage

                        validation_error = _with_egress_note(
                            validation_error,
                            note_hosts,
                            stage=HarnessStage.VALIDATING_ENVIRONMENT,
                        )

            try:
                # The listed files in the agent's source, walked once a run (and only when
                # it fails), masked out of every log the repair model reads. If the walk
                # itself fails, no log goes to the model.
                source_masks = await _source_masks(source)
                validation_error.process_evidence = retained_process_evidence(
                    process_logs, logs_before, redaction_values, masks=source_masks
                )
                control_service = (
                    getattr(manifest.runtime, "control_service", None)
                    if manifest is not None
                    else None
                )
                if control_service:
                    validation_error.target_process_evidence = (
                        retained_process_evidence(
                            process_logs,
                            logs_before,
                            redaction_values,
                            process_name=control_service,
                            masks=source_masks,
                        )
                    )
            except _SourceMasksUnavailable:
                pass  # logged where the walk failed
            except OSError as exc:
                logger.warning(
                    "process evidence withheld from the repair (%s)",
                    type(exc).__name__,
                    exc_info=True,
                )
            if (
                validation_error.input_request is None
                and validation_error.failure is None
            ):
                from .input_needed import missing_inputs_from_exception

                validation_error.input_request = missing_inputs_from_exception(
                    validation_error,
                    failed_stage="validating_environment",
                    resume_stage="validation",
                )
            classified = _classify_validation_reason(
                validation_error,
                source=source,
                job=job,
                extra_text=raw_process_evidence,
            )
            if classified is not None:
                validation_error.reason = classified
            raise validation_error from None


def _classify_validation_reason(
    exc: RuntimeValidationError,
    *,
    source: Path,
    job: Any = None,
    extra_text: str = "",
) -> FailureReason | None:
    """Attach a typed classifier reason when an error has none or is a generic startup crash."""
    existing = reason_of(exc)
    if existing is not None and existing.code is not ReasonCode.AGENT_CRASHED_ON_START:
        return existing

    parts = [
        str(exc),
        extra_text,
        getattr(exc, "process_evidence", ""),
        getattr(exc, "target_process_evidence", ""),
    ]
    combined = "\n".join(part for part in parts if part)
    if not combined:
        return existing

    if existing is None:
        npm_reason = classify_npm_lockfile(combined)
        if npm_reason is not None:
            return npm_reason
        if is_hosted_sandbox_execution():
            # Plan-time (GeneratedRuntimeError) and build/runtime_unsupported paths already
            # evaluate repo_admits_shipped_python and leave reason=None when the repository
            # stays repairable; do not re-attach a source-owned reason from logs.
            if not _is_evaluated_python_version_error(exc):
                job_source = getattr(job, "source", None)
                subfolder = getattr(job_source, "subfolder", None)
                if repo_admits_shipped_python(source, subfolder) is not True:
                    py_reason = classify_python_version(build_log=combined)
                    if py_reason is not None:
                        return py_reason
        else:
            py_reason = classify_python_version(build_log=combined)
            if py_reason is not None:
                return py_reason

    if has_env_missing_signal(combined) and source.is_dir():
        try:
            from .credentials import discover_credentials

            job_source = getattr(job, "source", None)
            subfolder = getattr(job_source, "subfolder", None)
            manifest = discover_credentials(source, agent_subfolder=subfolder)
            env_reason = classify_env_missing(
                combined, manifest, source_root=source
            )
            if env_reason is not None:
                return env_reason
        except Exception:
            logger.debug(
                "skipping env-missing classification after credential scan error",
                exc_info=True,
            )
    return existing


logger = logging.getLogger(__name__)


class _SourceMasksUnavailable(OSError):
    """The source's listed files could not be walked for masks; logged once, where it failed."""


# One walk per validate_and_repair run, failure included: the repair never changes the source.
_SOURCE_MASKS: ContextVar[dict[str, frozenset[str] | None] | None] = ContextVar(
    "alk_source_masks", default=None
)


async def _source_masks(source: Path) -> frozenset[str]:
    """The masks of the source's listed files. Raises _SourceMasksUnavailable if the walk fails,
    and the callers then withhold the evidence."""
    from . import process_diagnostics

    cache = _SOURCE_MASKS.get()
    key = str(Path(source).resolve())
    if cache is not None and key in cache:
        found = cache[key]
        if found is None:
            raise _SourceMasksUnavailable("source secret masks unavailable")
        return found
    try:
        masks = await asyncio.to_thread(process_diagnostics.source_secret_masks, source)
    except Exception as exc:
        logger.warning(
            "the source's listed files could not be masked (%s); the repair gets no "
            "diagnostic evidence",
            type(exc).__name__,
            exc_info=True,
        )
        if cache is not None:
            cache[key] = None
        raise _SourceMasksUnavailable("source secret masks unavailable") from None
    if cache is not None:
        cache[key] = masks
    return masks


async def prove_on_sealed_runtime(
    job,
    source: Path,
    authoring: Path,
    *,
    keys: set[str] | None = None,
    until: float | None = None,
    secrets_path: Path = Path("/run/futureagi/secrets.json"),
    local_runtime: bool = False,
) -> dict[str, live_proof.LiveResult]:
    """Start the pair's sealed bundle and play its cases on it, as certification does, without
    certifying again: no compile, no setup pass, no repair. `{}` when the bundle serves no tool a
    case could be played on; the cases then keep their offline proofs."""
    bundle = authoring / "environment-bundle"
    manifest = bundle_v2.load_bundle_v2(bundle)
    if manifest.runtime.kind is bundle_v2.RuntimeKindV2.COMPOSE or not {
        live_proof.TOOL_PROXY,
        live_proof.MCP_TOOLBOX,
    } & set(manifest.capabilities):
        return {}
    contract = AgentContract.model_validate_json(
        (bundle / "contract.json").read_text(encoding="utf-8")
    )
    generic = bool(
        isinstance(getattr(job, "metadata", None), dict)
        and job.metadata.get("generic_harness_v1") is True
    )
    with tempfile.TemporaryDirectory(
        prefix="live-proof-", dir=authoring.parent
    ) as root:
        work = Path(root)
        secrets = _prepare_runtime_work(
            job, work, secrets_path, local_runtime=local_runtime
        )
        # Inside the runtime's own work directory, as certification lays it: per-user isolation lets declared users
        # pass through that directory only, so a seed file under the private authoring tree is out of their reach.
        bundle = Path(shutil.copytree(bundle, work / "bundle", symlinks=True))
        provider = _runtime_provider(
            job,
            secrets,
            authoring,
            local_runtime=local_runtime,
            generic=generic,
            allow_install_ladder=False,
        )
        if hasattr(provider, "clear_blocked_egress_hosts"):
            provider.clear_blocked_egress_hosts()
        try:
            # Up to `prove_concurrency()` instances in this one sandbox; provisioning admits only what its own CPU and
            # memory limits fit (`admit_parallelism`), and one when the agent holds a fixed port.
            from .scenario_tools import load_scenarios
            from .proofs import proof_key

            held_metadata = manifest.metadata.get(bundle_v2.SCENARIO_INVARIANT_FAILURES)
            if held_metadata:
                if not isinstance(held_metadata, dict):
                    raise ValueError("malformed scenario invariant failure metadata")
                runnable = {proof_key(one) for one in load_scenarios(authoring)} - set(
                    held_metadata
                )
                keys = runnable if keys is None else keys & runnable
                if not keys:
                    return {}
            cases = sum(
                1
                for one in load_scenarios(authoring)
                if keys is None or proof_key(one) in keys
            )
            runtimes = await provider.provision(
                manifest,
                source=source,
                bundle_dir=bundle,
                work_directory=work,
                # Never more instances than cases: each one costs its start-up.
                instances=max(1, min(live_proof.prove_concurrency(), cases)),
            )
            surface_lookup = getattr(provider, "world_surface", None)
            return await live_proof.prove_live(
                authoring=authoring,
                contract=contract,
                runtime=runtimes[0],
                runtimes=runtimes,
                provider=provider,
                factory=hosted_entrypoint.ProcessWorldFactory(
                    work,
                    bundle,
                    **(
                        {"surface_lookup": surface_lookup}
                        if surface_lookup is not None
                        else {}
                    ),
                ),
                work=work,
                seed=job.seed or 0,
                keys=keys,
                until=until,
            )
        finally:
            await provider.close(work_directory=work)


# Held after the live proof for a reason the scenario writer can fix (a check, a control, a reference), never a limit of
# the lane it was proved on. After a passing validation these cases go back to the writer this many times, each round
# replayed live, before the build keeps them held.
WRITER_FIXABLE = frozenset(
    {
        "broken_check",
        "not_solvable",
        "vacuous",
        "weak_check",
        "credits_failed_attempt",
        "too_strict",
        "unchecked",
        "no_negative_control",
        "negative_control_passed",
        "control_misses_case_goal",
        # Kept as written when it stands, but handed back first: a model's judgment the writer can answer.
        "policy_conflict",
    }
)
# The held-case rounds' own clock, so their time budget can be read apart from the event loop's, and the wall clock
# a build's deadline is read against.
_held_clock = time.monotonic
_wall_clock = time.time


# Holds that say the case cannot be passed as it is grounded (a record the world cannot serve, a tool the agent lacks):
# only these may be replaced by a new case in the same plan cell. Every other hold is repaired, never swapped.
REPLACEABLE = frozenset({"not_solvable", "not_ready", "tool_not_on_agent"})


def hands_back(entry: Mapping[str, Any]) -> bool:
    """Whether a repair round hands this case back to its writer: held for a reason the writer can fix, and not kept as
    written, except where a model's judgment alone keeps it (a possible rule conflict), which the writer answers
    first."""
    reason = entry.get("blocked_reason")
    judged = reason in {str(code) for code in JUDGED_CODES}
    return reason in WRITER_FIXABLE | REPLACEABLE and (
        entry.get("kept_as_written") is not True or judged
    )


def read_held(
    authoring: Path, *, budget: float = 300
) -> tuple[dict[str, str], dict[str, Any] | None]:
    """Prove the suite with this attempt's live plays, as a build judges it (`judge_case_goals`), and return the cases
    held for a reason its writer can fix, in the proof's own words, with the tally: how many cases are runnable
    (proved, or kept as written, `proof_counts`), how many there are, and how many are held for each reason. The tally
    is None when the suite could not be proved."""
    from .prove_suite import prove_suite
    from .proofs import proof_counts

    try:
        with tempfile.TemporaryDirectory(prefix="held-cases-") as root:
            proofs = prove_suite(
                authoring,
                Path(root) / "proofs.json",
                budget=budget,
                judge_case_goals=True,
            )
    except Exception as error:  # noqa: BLE001 - only adds a chance to repair; the build's proofs decide the rest
        print(
            f"runtime validation: held cases not read ({type(error).__name__})",
            flush=True,
        )
        return {}, None
    counts = proof_counts(proofs, list(proofs))
    reasons = Counter(
        str(entry.get("blocked_reason") or "not_proved")
        for entry in proofs.values()
        if entry.get("proved") is not True and entry.get("kept_as_written") is not True
    )
    handed = {
        key: str(entry.get("blocked_reason"))
        for key, entry in proofs.items()
        if hands_back(entry)
    }
    held = {key: str(proofs[key].get("why") or code) for key, code in handed.items()}
    tally = {
        "runnable": counts["proved"] + counts["kept_as_written"],
        "cases": len(proofs),
        "held": dict(reasons),
        # Each handed-back case's hold, which decides whether it may be replaced (`REPLACEABLE`).
        "held_cases": handed,
    }
    return held, tally


def held_for_the_writer(authoring: Path, *, budget: float = 300) -> dict[str, str]:
    """The cases `read_held` hands back to the writer."""
    return read_held(authoring, budget=budget)[0]


# What each hold means, in plain words, for the build's yield line. Read from the proof's code, never from case text.
HELD_WORDS = {
    "negative_control_passed": "no check fails the wrong behaviour its control plays",
    "control_misses_case_goal": "its wrong behaviour never breaks the goal the case is about",
    "no_negative_control": "it has no wrong behaviour to fail",
    "not_solvable": "its reference solution does not pass on the world",
    "broken_check": "a check fails to run",
    "vacuous": "its checks pass before the agent does anything",
    "weak_check": "a check only tests that a call was made",
    "too_strict": "a check fails a right answer written another way",
    "unchecked": "no check reads what it tests",
    "credits_failed_attempt": "a check counts a failed attempt as done",
    "not_ready": "the world does not hold what it needs",
    "validation_incomplete": "the validation ran out of time before reaching it",
    "tool_not_on_agent": "it calls a tool this agent does not have",
}
YIELD_FILE = "yield.json"


def yield_line(asked: int, tally: dict[str, Any]) -> str:
    """`X of N runnable; held: 3 because ..., 1 because ...`, N being what the build asked for (else the cases)."""
    wanted = asked or int(tally.get("cases") or 0)
    held = sorted(
        (tally.get("held") or {}).items(), key=lambda pair: (-pair[1], pair[0])
    )
    reasons = ", ".join(
        f"{count} because {HELD_WORDS.get(code, code.replace('_', ' '))}"
        for code, count in held
    )
    return f"{tally.get('runnable', 0)} of {wanted} runnable" + (
        f"; held: {reasons}" if reasons else ""
    )


def write_yield(
    authoring: Path,
    asked: int,
    tally: dict[str, Any] | None,
    rounds: list[dict[str, Any]],
) -> None:
    """The build's yield, kept beside its repair history: what was asked, what is runnable, what is held and why, and
    each round that handed held cases back."""
    if tally is None:
        return
    body = {"asked": asked, **tally, "line": yield_line(asked, tally), "rounds": rounds}
    path = authoring / "generic-harness" / YIELD_FILE
    from .json_file import write_json_atomic

    # What the plan supports was recorded while the suite was written, and outlives every validation round.
    if supports := _read_yield(authoring).get("supports"):
        body["supports"] = supports
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, body)


def _read_yield(authoring: Path) -> dict[str, Any]:
    try:
        found = json.loads(
            (Path(authoring) / "generic-harness" / YIELD_FILE).read_text(
                encoding="utf-8"
            )
        )
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def record_capacity(
    authoring: Path, supports: int, written: int, asked: int, why: str = ""
) -> None:
    """Record in the yield that the plan holds about `supports` distinct cases of the `asked`, with the plain line
    the build reports and `why` the plan could not be widened; `supports` 0 clears it, once a wider plan holds what
    was asked."""
    from .json_file import write_json_atomic
    from .scenario_tools import capacity_line

    body = _read_yield(authoring)
    if not supports and "supports" not in body:
        return
    if supports:
        body["supports"] = {
            "cases": supports,
            "asked": asked,
            "written": written,
            "line": capacity_line(supports, written, asked),
            "why": why,
        }
    else:
        body.pop("supports", None)
    write_json_atomic(Path(authoring) / "generic-harness" / YIELD_FILE, body)


def supported_count(authoring: Path, asked: int) -> int:
    """What the build has to finish with: what it asked for, or fewer when its plan supports only that many."""
    supports = int((_read_yield(authoring).get("supports") or {}).get("cases") or 0)
    return min(asked, supports) if asked and supports else asked


def held_case_guidance(held: dict[str, str], replaceable: Collection[str] = ()) -> str:
    """What the writer is told about the cases the proof held: each to repair, and those `replaceable` (held for how
    they are grounded) that it may instead replace."""
    replaceable = set(replaceable)
    lines = [
        f"- {key}: {why}" + (" [may be replaced]" if key in replaceable else "")
        for key, why in sorted(held.items())
    ]
    return (
        "The live proof held these cases, each for the reason given. Rewrite each so it proves: fix its checks, its "
        "negative controls or its reference solution as the reason says, and add or amend a sub-goal with "
        "add_sub_goal where it says so. Keep its name and intent, and never drop a sub-goal it names. Only a case "
        "marked [may be replaced] is held for how it is grounded (a record the world cannot serve, a tool the "
        "agent lacks); you may replace it instead: write a new case for the same plan cell, with the same "
        "coverage and every sub-goal it names, and remove the held one with drop_scenario. Never replace any other "
        "case. Every other case stays as it is, and the number of cases stays the same.\n"
        + "\n".join(lines)
    )


# Which cases the next live pass re-proves after a held-case round, decided from file digests (`mark_replay`).
REPLAY_FILE = "generic-harness/live-replay.json"
# Files that record what a run did or derive from the cases, never an input a case is proved on.
_NOT_AN_INPUT = frozenset(
    {
        "proofs.json",
        "scenario-proofs.json",
        "runtime-validation.json",
        "coverage.json",
        "written.jsonl",
        "scenarios.json",
        "sub_goals.json",
    }
)
# The harness's own run records under generic-harness/: what a validation wrote, never what a case is proved on. Any
# other file there counts as an input the cases share, so a file nobody listed here makes every case proved again.
_RUN_RECORDS = (
    "process-logs/",
    "phase-observations/",
    "compose-logs/",
    "chat-readiness/",
    "certified-bundle/",
    "runtime-readiness.json",
    "readiness-repair-history.json",
    "repair-history.json",
    "runtime-evidence.json",
    "certification.json",
    "tool-certification.json",
    "action-certification.json",
    "tool-requests.json",
    "tool-routing-observations.json",
    "setup-checks-passed.json",
    "live-proof-lanes.json",
    "live-replay.json",
    YIELD_FILE,
    "source-data-review-",
    "runtime-plan-repair-",
    "kit-adapt.json",
    ".kit-adapt.",
)


def _run_record(relative: str) -> bool:
    """Whether a file under the authoring tree is one of the harness's run records under generic-harness/."""
    inside = relative.removeprefix("generic-harness/")
    return inside != relative and inside.startswith(_RUN_RECORDS)


def _digest_files(paths: list[Path], root: Path) -> str:
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\n")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def proof_inputs(authoring: Path) -> dict[str, Any]:
    """What a live proof is made from, as digests: each case's own folder by its key, each sub-goal by name, the
    sub-goals each case names, and one digest of everything the cases share (contract, world and seed files,
    attached files, actors, the source model). The bundle is sealed from these files, and run records are left out."""
    from .proofs import proof_key
    from .scenario_tools import load_scenarios

    authoring = Path(authoring)
    cases: dict[str, str] = {}
    uses: dict[str, list[str]] = {}
    for one in load_scenarios(authoring):
        folder = authoring / "scenarios" / one.name
        files = (
            sorted(path for path in folder.rglob("*") if path.is_file())
            if folder.is_dir()
            else []
        )
        cases[proof_key(one)] = _digest_files(files, authoring)
        uses[proof_key(one)] = sorted(str(name) for name in one.sub_goals or ())
    try:
        listed = (
            json.loads((authoring / "sub_goals.json").read_text(encoding="utf-8")).get(
                "sub_goals"
            )
            or []
        )
    except (OSError, ValueError, AttributeError):
        listed = []
    goals = {
        str(goal.get("name")): hashlib.sha256(
            json.dumps(goal, sort_keys=True).encode("utf-8")
        ).hexdigest()
        for goal in listed
        if isinstance(goal, dict) and goal.get("name")
    }
    shared = [
        path
        for path in sorted(authoring.rglob("*"))
        if path.is_file()
        and (relative := path.relative_to(authoring).as_posix()) not in _NOT_AN_INPUT
        and not relative.startswith(("scenarios/", "environment-bundle/"))
        and not path.name.startswith(".futureagi-")
        and not _run_record(relative)
    ]
    return {
        "cases": cases,
        "uses": uses,
        "goals": goals,
        "shared": _digest_files(shared, authoring),
    }


def cases_to_replay(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> set[str] | None:
    """The cases a held-case round changed, added or replaced, which alone need proving again; None when an input the
    cases share changed (a shared file, or a sub-goal a case the round left alone names), so every case does."""
    if before.get("shared") != after.get("shared"):
        return None
    goals_before, goals_after = before.get("goals") or {}, after.get("goals") or {}
    moved = {
        name
        for name in {*goals_before, *goals_after}
        if goals_before.get(name) != goals_after.get(name)
    }
    cases_before, cases_after = before.get("cases") or {}, after.get("cases") or {}
    changed = {
        key for key, digest in cases_after.items() if cases_before.get(key) != digest
    }
    uses = after.get("uses") or {}
    if any(
        set(uses.get(key) or ()) & moved for key in cases_after if key not in changed
    ):
        return None
    return changed


def mark_replay(authoring: Path, before: Mapping[str, Any]) -> None:
    """After a held-case round, say which cases the next live pass proves again (`REPLAY_FILE`); with nothing to
    narrow it to, every case is proved, as before."""
    after = proof_inputs(authoring)
    keys = cases_to_replay(before, after)
    path = Path(authoring) / REPLAY_FILE
    if keys is None:
        path.unlink(missing_ok=True)
        return
    removed = sorted(set(before.get("cases") or {}) - set(after["cases"]))
    from .json_file import write_json_atomic

    write_json_atomic(
        path, {"keys": sorted(keys), "removed": removed, "shared": after["shared"]}
    )


def _replay_keys(authoring: Path) -> tuple[set[str] | None, set[str]]:
    """The cases this live pass proves again and the ones it drops, from the round before it: (None, ∅) to prove every
    case, as when no round narrowed it or an input the cases share has changed since."""
    path = Path(authoring) / REPLAY_FILE
    try:
        marked = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, set()
    finally:
        path.unlink(missing_ok=True)
    if (
        not isinstance(marked, dict)
        or marked.get("shared") != proof_inputs(authoring)["shared"]
    ):
        return None, set()
    return {str(key) for key in marked.get("keys") or ()}, {
        str(key) for key in marked.get("removed") or ()
    }


async def play_this_attempt(
    *,
    runtimes: list | None = None,
    authoring: Path,
    contract: AgentContract,
    runtime,
    provider,
    factory,
    work: Path,
    seed: int,
    allowed_keys: set[str] | None = None,
) -> dict[str, live_proof.LiveResult]:
    """Play this validation attempt's cases on its live runtime. Only this attempt's plays count: an earlier attempt's
    results are dropped first, since a repair between attempts may have changed the cases they were played on. After a
    held-case round that changed only some cases and nothing they share (`mark_replay`), only those are played again
    and the rest keep their results."""
    keys, removed = _replay_keys(authoring)
    if keys is not None and allowed_keys is not None:
        # A current hold supersedes a prior success even for an unchanged case.
        removed.update(live_proof.load_live(authoring).keys() - allowed_keys)
    live_proof.forget_live(authoring, None if keys is None else keys | removed)
    if allowed_keys is not None:
        keys = allowed_keys if keys is None else keys & allowed_keys
    if keys is not None:
        print(
            f"runtime validation: proving again only the {len(keys)} cases the round changed",
            flush=True,
        )
    live = await live_proof.prove_live(
        authoring=authoring,
        contract=contract,
        runtime=runtime,
        runtimes=runtimes,
        provider=provider,
        factory=factory,
        work=work,
        seed=seed,
        keys=keys,
    )
    if live:
        print(f"runtime validation: {live_proof.live_summary(live)}", flush=True)
    return live


def _invariants_the_ir_still_breaks(world, authoring: Path) -> list[str]:
    """Declared invariants the patched rows still violate, judged without building anything."""
    from .source_data_invariants import ARTIFACT, violations_in_ir

    document = authoring / ARTIFACT
    if not document.is_file():
        return []
    try:
        checks = json.loads(document.read_text(encoding="utf-8")).get("checks") or []
        return violations_in_ir(world, checks)
    except Exception:  # noqa: BLE001 - a check we cannot run is the real environment's to judge
        return []


def _promote_data_store(
    contract, authoring: Path, candidate_dir: Path, *, new_schema_in: Path | None = None
) -> int:
    """Copy only ``data_store`` from a candidate reading onto the saved contract, and save it.

    Returns 0 when it was promoted, 1 when the candidate has none to give. With ``new_schema_in`` (the source),
    it also has none to give unless the bundle author finds every schema file it had there and at least one more.
    """
    from .contract import AgentContract, write_contract

    candidate_path = candidate_dir / "contract.json"
    if not candidate_path.is_file():
        return 1
    candidate = AgentContract.model_validate_json(
        candidate_path.read_text(encoding="utf-8")
    )
    if candidate.data_store is None or not candidate.data_store.kind.strip():
        return 1
    saved = contract.model_dump()
    payload = {**saved, "data_store": candidate.data_store.model_dump()}
    if new_schema_in is not None:
        from .bundle_author_v2 import BundleAuthorError, _source_schema_paths

        try:
            had = set(_source_schema_paths(new_schema_in, contract=saved))
            found = set(_source_schema_paths(new_schema_in, contract=payload))
        except BundleAuthorError:
            # A listed file the source does not hold would fail the next build as ours, not the source's.
            found = had = set()
        if not had < found:
            print(
                "runtime validation: data store not promoted: no new source schema file listed",
                flush=True,
            )
            return 1
    write_contract(AgentContract.model_validate(payload), authoring)
    return 0


async def _rewrite_held_cases(
    held: dict[str, str],
    authoring: Path,
    *,
    repair,
    guidance: str,
    expected_count: int,
    seconds: float = 300,
    replaceable: Collection[str] = (),
) -> bool:
    """Hand the held cases back to the writer once. True when it changed something and kept every case, its name and
    its sub-goals; otherwise the suite is left as it was and the cases stay held, never failing the build."""
    from .scenario_repair import certify_scenario_repair
    from .scenario_tools import load_scenarios, write_scenarios

    print(
        f"runtime validation: {len(held)} cases held after the live proof, back to the writer",
        flush=True,
    )
    before = load_scenarios(authoring)
    catalogue_before = load_catalogue(authoring)
    before_tree = _authoring_digest(authoring)
    passing_files = _passing_case_files(held, before, authoring)
    suite_files = _suite_files(authoring)
    if seconds <= 0:
        return False
    try:
        status = await asyncio.wait_for(
            repair(
                "scenarios", held_case_guidance(held, replaceable) + "\n\n" + guidance
            ),
            timeout=seconds,
        )
    except Exception as error:  # noqa: BLE001 - a writer that cannot repair, or runs out of time, leaves them held
        print(
            f"runtime validation: held cases not rewritten ({type(error).__name__})",
            flush=True,
        )
        # Whatever a writer stopped part-way left is undone, file for file.
        _put_back_suite(authoring, suite_files)
        return False
    if status:
        return False
    if restored := _keep_shared_checks(held, catalogue_before, authoring):
        print(
            f"runtime validation: checks other cases rely on put back: {', '.join(restored)}",
            flush=True,
        )
    if restored := _put_back_files(passing_files):
        print(
            f"runtime validation: cases that were not held put back: {', '.join(restored)}",
            flush=True,
        )
    if _authoring_digest(authoring) == before_tree:
        return False
    try:
        certify_scenario_repair(
            before,
            load_scenarios(authoring),
            expected_count=expected_count,
            diagnostic_codes=set(),
            replaceable=set(replaceable),
        )
    except ValueError as rejected:
        # A rewrite of the catalogue alone (a check added to a shared sub-goal) changes no scenario file.
        if not str(rejected).startswith("scenario_repair_no_material_change"):
            write_scenarios(before, authoring)
            print(
                f"runtime validation: held-case rewrite undone: {rejected}", flush=True
            )
            return False
    return True


def _keep_shared_checks(
    held: dict[str, str], catalogue_before, authoring: Path
) -> list[str]:
    """Put back each sub-goal a case that was not held names whose check the rewrite changed or removed: rewriting a
    held case may add sub-goals or change those only held cases name, never loosen a check a passing case relies on."""
    from .catalogue import save_catalogue
    from .proofs import proof_key
    from .scenario_tools import load_scenarios, write_scenarios

    scenarios = load_scenarios(authoring)
    catalogue = load_catalogue(authoring)
    shared = {
        goal
        for one in scenarios
        if proof_key(one) not in held
        for goal in one.sub_goals
    }
    now = {goal.name: goal for goal in catalogue.sub_goals}
    restored = sorted(
        goal.name
        for goal in catalogue_before.sub_goals
        if goal.name in shared
        and (goal.name not in now or now[goal.name].check != goal.check)
    )
    if restored:
        previous = {
            goal.name: goal
            for goal in catalogue_before.sub_goals
            if goal.name in restored
        }
        catalogue.sub_goals = [
            previous.get(one.name, one) for one in catalogue.sub_goals
        ] + [goal for name, goal in previous.items() if name not in now]
        save_catalogue(catalogue, authoring)
        # A scenario folder carries the checks it names: rewrite them from the catalogue as put back.
        write_scenarios(scenarios, authoring, catalogue)
    return restored


def _passing_case_files(
    held: dict[str, str], scenarios, authoring: Path
) -> dict[Path, dict[Path, bytes]]:
    """Every file of each case that was not held, as it is now, by its folder."""
    from .folder import folder_for
    from .proofs import proof_key

    folders = [
        folder_for(authoring, one.name)
        for one in scenarios
        if proof_key(one) not in held
    ]
    return {
        folder: {
            path: path.read_bytes() for path in folder.rglob("*") if path.is_file()
        }
        for folder in folders
    }


def _put_back_files(files: dict[Path, dict[Path, bytes]]) -> list[str]:
    """Each folder given back exactly as it was (its reference, fixed values, expected outcome and checks): a rewrite
    of the held cases never changes a case that was not held. The folders it touched, by name."""
    touched = []
    for folder, kept in files.items():
        now = (
            {path for path in folder.rglob("*") if path.is_file()}
            if folder.is_dir()
            else set()
        )
        changed = [
            path for path in kept if path not in now or path.read_bytes() != kept[path]
        ] + sorted(now - set(kept))
        if not changed:
            continue
        for path in now - set(kept):
            path.unlink()
        for path, body in kept.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        touched.append(folder.name)
    return touched


def _suite_paths(authoring: Path) -> set[Path]:
    """The suite as written: every scenario folder's files, the index and the sub-goal catalogue."""
    from .folder import INDEX

    root = Path(authoring)
    paths = (
        {path for path in (root / "scenarios").rglob("*") if path.is_file()}
        if (root / "scenarios").is_dir()
        else set()
    )
    return paths | {
        path for path in (root / INDEX, root / "sub_goals.json") if path.is_file()
    }


def _suite_files(authoring: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in _suite_paths(authoring)}


def _put_back_suite(authoring: Path, files: dict[Path, bytes]) -> None:
    """The suite exactly as `files` holds it: a file written since is removed, every other one written back."""
    for path in _suite_paths(authoring) - set(files):
        path.unlink()
    for path, body in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


def _authoring_digest(authoring: Path) -> str:
    """The scenarios and the sub-goal catalogue as written, so a rewrite that changed neither is seen as none."""
    digest = hashlib.sha256()
    for path in sorted(
        [*Path(authoring).glob("scenarios/**/*"), Path(authoring) / "sub_goals.json"]
    ):
        if path.is_file():
            digest.update(
                str(path.relative_to(authoring)).encode() + b"\0" + path.read_bytes()
            )
    return digest.hexdigest()


async def validate_and_repair(
    job,
    source: Path,
    authoring: Path,
    *,
    validate=None,
    repair=None,
    controller=None,
    sleeper=asyncio.sleep,
    readiness_only: bool = False,
    deadline_at: float | None = None,
) -> ValidationRepairOutcome:
    """Two repairs per phase; environment repairs cannot exhaust setup's budget. `deadline_at` (epoch seconds) is when
    the build is stopped, when known: repair rounds and held-case rewrites stop before running into it."""
    from . import input_requests

    policy = (
        controller.input_policy
        if controller is not None
        and getattr(controller, "input_policy", None) is not None
        else input_requests.InputPolicy.from_job(job, authoring=authoring)
    )
    token = _SOURCE_MASKS.set({})
    try:
        with input_requests.use_input_policy(policy):
            return await _validate_and_repair(
                job,
                source,
                authoring,
                validate=validate,
                repair=repair,
                controller=controller,
                sleeper=sleeper,
                readiness_only=readiness_only,
                deadline_at=deadline_at,
                input_policy=policy,
            )
    finally:
        _SOURCE_MASKS.reset(token)


async def _validate_and_repair(
    job,
    source: Path,
    authoring: Path,
    *,
    validate,
    repair,
    controller,
    sleeper,
    readiness_only: bool,
    deadline_at: float | None = None,
    input_policy=None,
) -> ValidationRepairOutcome:
    from .job import HarnessJob

    base_guidance = (
        "\n".join(job.authoring_guidance()) if isinstance(job, HarnessJob) else ""
    )
    available_secret_aliases = (
        job.available_target_environment_names()
        if isinstance(job, HarnessJob)
        else frozenset()
    )
    if validate is None:
        validate = (
            partial(validate_once, readiness_only=True)
            if readiness_only
            else validate_once
        )
    generic = bool(
        job is not None
        and isinstance(getattr(job, "metadata", None), dict)
        and job.metadata.get("generic_harness_v1") is True
    )
    if readiness_only:
        if not generic:
            raise RuntimeValidationError(
                "runtime", "Early readiness requires the generic runtime"
            )
        (authoring / "generic-harness" / "runtime-readiness.json").unlink(
            missing_ok=True
        )
    if repair is None:

        async def repair(phase, guidance):
            from .cli import _build, _scenarios

            if phase == "environment":
                if _active_soft_cua_certification:
                    # Soft CUA certification failures (reset_idempotency, zero_action_baseline,
                    # reference_rollout, cheat_spoof_probe) must never feed into WorldIR data
                    # patching or rebuild world.sqlite; seal cleanly as eval-only instead.
                    return 1
                artifact_root = authoring / "generic-harness"
                from .chat_readiness import MISSING_POSTGRES_ROLE

                repair_codes = {item.code for item in _active_repair_diagnostics}
                role_missing = MISSING_POSTGRES_ROLE in repair_codes
                if generic and (
                    role_missing
                    or repair_codes == {"generated_storage_declaration_missing"}
                ):
                    from .cli import _understand
                    from .contract import AgentContract

                    contract_path = authoring / "contract.json"
                    contract = AgentContract.model_validate_json(
                        contract_path.read_text(encoding="utf-8")
                    )
                    # A missing declaration has nothing to recover once declared; a missing role has
                    # no schema list to add a roles file to without one.
                    if (contract.data_store is None) == role_missing:
                        return 1
                    # The contract can quote the source, so it is masked like the guidance, and
                    # left out if the masks can't be built.
                    contract_masks = await source_masks_or_none()
                    contract_text = (
                        "(withheld)"
                        if contract_masks is None
                        else mask_source_secrets(
                            contract.model_dump_json(indent=2), contract_masks
                        )
                    )
                    with tempfile.TemporaryDirectory(
                        prefix="alk-storage-repair-"
                    ) as candidate_dir:
                        status = await _understand(
                            argparse.Namespace(
                                kind="repo",
                                name=source.name,
                                path=str(source),
                                out=candidate_dir,
                                interactive=False,
                                job=job,
                                guidance=[
                                    guidance,
                                    (
                                        "Find the source SQL file that creates the missing role and add it "
                                        "to data_store.schema_from, keeping every file already listed. List only "
                                        "a file you have read in source: you cannot create one, and a path named "
                                        "in documentation is not a file. If no source file creates the role, "
                                        "submit data_store unchanged. Do not "
                                        "invent a schema, a role or a grant, or change source behavior. Only "
                                        "data_store will be promoted. Current contract:\n"
                                        if role_missing
                                        else "Inspect source to recover the missing data_store declaration. "
                                        "Record explicit filesystem, in_memory, none, or database storage "
                                        "only when source supports it. Do not invent a schema or change "
                                        "source behavior. Only data_store will be promoted. Current contract:\n"
                                    )
                                    + contract_text,
                                ],
                            )
                        )
                        if status != 0:
                            return 1
                        from .contract import ContractCredentialRefused

                        try:
                            return _promote_data_store(
                                contract,
                                authoring,
                                Path(candidate_dir),
                                new_schema_in=source if role_missing else None,
                            )
                        except ContractCredentialRefused as refused:
                            # Names the field, never the value; the contract stays as it was.
                            print(
                                f"runtime validation: data store not promoted: {refused}",
                                flush=True,
                            )
                            return 1
                if generic and _needs_runtime_plan_repair(_active_repair_diagnostics):
                    from .contract import AgentContract
                    from .runtime_repair import request_runtime_plan_patch

                    contract = AgentContract.model_validate_json(
                        (authoring / "contract.json").read_text(encoding="utf-8")
                    )
                    return await request_runtime_plan_patch(
                        source,
                        contract,
                        _active_repair_diagnostics,
                        guidance=guidance,
                        available_secret_aliases=available_secret_aliases,
                        allow_ingress_repair=readiness_only,
                    )
                if generic and all(
                    (artifact_root / name).is_file()
                    for name in ("source-model.json", "world-ir.json")
                ):
                    from .certification import GenericHarnessArtifactStore
                    from .repair_authoring import (
                        RepairPatchNotSubmittedError,
                        request_world_ir_patch,
                    )

                    store = GenericHarnessArtifactStore(artifact_root)
                    # Diagnostics are already included in guidance, but the constrained author
                    # consumes their typed form. The closure is called only by the generic loop,
                    # which replaces this placeholder through `_active_repair_diagnostics`.
                    try:
                        return await request_world_ir_patch(
                            source,
                            store.read_source_model(),
                            store.read_world_ir(),
                            _active_repair_diagnostics,
                            guidance=guidance,
                        )
                    except RepairPatchNotSubmittedError:
                        return 1
                return await _build(
                    argparse.Namespace(
                        name=source.name,
                        path=str(source),
                        out=str(authoring),
                        interactive=False,
                        guidance=[guidance],
                        skip_source_provision=True,
                        external_runtime=(
                            job.source.kind.value == "provider"
                            and getattr(job.agent.mode, "value", None) == "connect_only"
                        ),
                    )
                )
            return await _scenarios(
                argparse.Namespace(
                    name=source.name,
                    out=str(authoring),
                    count=job.scenario_count,
                    interactive=False,
                    guidance=[guidance],
                    job=job,
                )
            )

    # Every text the repair step gets can echo process output (logs and diagnostics alike), so
    # all of it is masked against the contents of the source's listed files on the way in. If the
    # masks can't be built, the repair gets the standing instructions without the evidence.
    from .process_diagnostics import mask_source_secrets

    _unmasked_repair = repair

    async def source_masks_or_none():
        try:
            return await _source_masks(source)
        except _SourceMasksUnavailable:
            return None

    async def repair(phase, guidance, *more, **options):
        masks = await source_masks_or_none()
        if masks is None:
            guidance = "The diagnostic evidence was withheld.\n\n" + base_guidance
        else:
            guidance = mask_source_secrets(guidance, masks)
        return await _unmasked_repair(phase, guidance, *more, **options)

    _active_repair_diagnostics = ()
    _active_soft_cua_certification = False
    if generic:
        from . import input_requests
        from .certification import GenericHarnessArtifactStore
        from .input_requests import InputPolicy, MAX_QUESTIONS_PER_BUILD
        from .repair_controller import (
            CandidateObservation,
            RepairBudgets,
            RepairController,
            RepairPhase,
            held_case_repair_seconds,
        )

        policy = (
            input_policy
            if input_policy is not None
            else InputPolicy.from_job(job, authoring=authoring)
        )
        if controller is not None:
            repair_controller = controller
            if repair_controller.input_policy is None:
                repair_controller.input_policy = policy
            else:
                policy = repair_controller.input_policy
        else:
            repair_controller = RepairController(
                RepairBudgets(
                    held_case_seconds=held_case_repair_seconds(
                        int(getattr(job, "scenario_count", 0) or 0)
                    )
                ),
                input_policy=policy,
            )
        artifacts = GenericHarnessArtifactStore(authoring / "generic-harness")

        def write_history():
            if readiness_only:
                path = authoring / "generic-harness" / "readiness-repair-history.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    repair_controller.history.model_dump_json(indent=2) + "\n"
                )
            else:
                artifacts.write_repair_history(repair_controller.history)

        def deadline_headroom(
            attempt_seconds: float, *, extra_seconds: float = 0.0
        ) -> float | None:
            if deadline_at is None:
                return None
            from .prove_suite import DEADLINE_MARGIN_SECONDS

            return (
                deadline_at
                - _wall_clock()
                - extra_seconds
                - attempt_seconds
                - DEADLINE_MARGIN_SECONDS
            )

        def seal_soft_outcome(
            exc: RuntimeValidationError,
        ) -> ValidationRepairOutcome | None:
            if readiness_only or not _is_soft_only_error(exc):
                return None
            return _seal_soft_cua_outcome(
                job=job,
                authoring=authoring,
                source=source,
                exc=exc,
                attempts=len(repair_controller.history.decisions),
                generic=True,
                repair_history=repair_controller.history,
            )

        budgets = repair_controller.budgets
        candidate_repairs = (
            budgets.compiler_candidates
            + budgets.runtime_patches
            + budgets.environment_patches
            + budgets.scenario_patches
        )
        # Every materially changed candidate may first consume its transient retry allowance.
        # Derive the guard from the controller's real budgets so increasing autonomous repair
        # depth cannot make this outer loop terminate before the final candidate is validated.
        decision_bound = (
            1
            + candidate_repairs
            + (candidate_repairs + 1) * budgets.infrastructure_retries_per_candidate
        )
        candidate_hash = _generic_candidate_hash(source, authoring)
        held_rounds = 0
        kit_adapt_rounds = 0
        yield_rounds: list[dict[str, Any]] = []
        asked = int(getattr(job, "scenario_count", 0) or 0)
        held_since: float | None = None
        last_validation = 0.0
        last_drivable: dict[str, str | None] | None = None
        unresolved_modules: set[str] = set()
        unresolved_unfillable_callables: set[UnfillableCallable] = set()
        last_error: RuntimeValidationError | None = None
        ask_loop_headroom = MAX_QUESTIONS_PER_BUILD if policy.enabled else 0
        attempt = 0
        while (
            attempt
            < decision_bound
            + budgets.held_case_rounds
            + ask_loop_headroom
            + kit_adapt_rounds * (1 + budgets.infrastructure_retries_per_candidate)
        ):
            attempt += 1
            # A record left by an earlier attempt must never speak for this one.
            failure_record.clear()
            tiers_path = authoring / "generic-harness" / "install-tiers.json"
            used_marker_path = authoring / "generic-harness" / ".install-ladder-used"
            used_marker_path.unlink(missing_ok=True)
            tiers_before = tiers_path.read_bytes() if tiers_path.is_file() else None
            try:
                validation_started = _held_clock()
                result = await validate(job, source, authoring)
                count = int(result)
                last_drivable = getattr(result, "drivable", None)
                # How long one more validation takes, so a held-case round leaves room for it before the deadline.
                last_validation = _held_clock() - validation_started
            except RuntimeValidationError as exc:
                classified = _classify_validation_reason(
                    exc, source=source, job=job
                )
                if classified is not None:
                    exc.reason = classified
                last_error = exc
                if exc.input_request is not None and not policy.enabled:
                    # Missing user-supplied credentials/configuration cannot be invented
                    # by automated LLM repair; surface immediately so the platform can park
                    # and ask the user.
                    raise
                if readiness_only and exc.phase == "scenarios":
                    raise
                tiers_after = tiers_path.read_bytes() if tiers_path.is_file() else None
                ladder_used_this_attempt = used_marker_path.is_file()
                if not readiness_only and _is_soft_only_error(exc):
                    if tiers_after is not None and tiers_after != tiers_before:
                        if kit_adapt_rounds >= _MAX_KIT_ADAPTATIONS:
                            raise RuntimeValidationError(
                                "environment",
                                "install tier recorded but kit adaptation bound exhausted before sealing",
                            )
                        attempt_elapsed = max(0.0, _held_clock() - validation_started)
                        remaining = deadline_headroom(
                            max(last_validation, attempt_elapsed)
                        )
                        if remaining is not None and remaining <= 0:
                            raise RuntimeValidationError(
                                "environment",
                                "install tier recorded but build deadline headroom exhausted before sealing",
                            )
                        candidate_hash = _generic_candidate_hash(source, authoring)
                        kit_adapt_rounds += 1
                        print(
                            "kit adaptation: install tier recorded before soft outcome; re-validating promoted bundle",
                            flush=True,
                        )
                        continue
                    if ladder_used_this_attempt:
                        raise RuntimeValidationError(
                            "environment",
                            "install ladder recovered but promotion did not seal the tier",
                        )
                diagnostics = exc.diagnostics or (
                    _fallback_diagnostic(exc, authoring=authoring),
                )
                # The repair history deliberately fingerprints diagnostics without persisting
                # their potentially high-cardinality text. Keep the redacted evidence visible in
                # the guest log as well, otherwise a bounded repair can appear to hang while the
                # actionable cause is available only inside the model session.
                print(
                    f"runtime validation: {exc.phase}: {exc}",
                    flush=True,
                )
                failure_record.record(exc.phase, exc)
                if blocked := unexcludable_secret_files(str(exc)):
                    print(
                        "runtime validation: secret material is in files the runtime "
                        f"requires ({', '.join(blocked)}); not repairable",
                        flush=True,
                    )
                    raise
                if repeated := missing_module_names(str(exc)) & unresolved_modules:
                    print(
                        "runtime validation: a repair did not resolve the missing import "
                        f"({', '.join(sorted(repeated))}); not repairable",
                        flush=True,
                    )
                    raise
                unresolved_modules |= missing_module_names(str(exc))
                if current_unfillable := unfillable_callables(diagnostics):
                    if repeated := current_unfillable & unresolved_unfillable_callables:
                        print(
                            "runtime validation: a repair did not resolve the unfillable "
                            f"callable parameters ({', '.join(sorted(map(str, repeated)))}); not repairable",
                            flush=True,
                        )
                        raise
                    if not _unfillable_callable_has_alternative_ingress(
                        source,
                        authoring,
                        frozenset(item.name for item in current_unfillable),
                    ):
                        print(
                            "runtime validation: callable has unfillable required parameters "
                            f"({', '.join(sorted(map(str, current_unfillable)))}) and no alternative "
                            "chat ingress exists; not repairable",
                            flush=True,
                        )
                        raise
                    unresolved_unfillable_callables |= current_unfillable
                _active_soft_cua_certification = _is_cua_certification_soft_error(exc)
                phase = (
                    RepairPhase.SCENARIOS
                    if exc.phase == "scenarios"
                    else RepairPhase.RUNTIME
                    if exc.phase == "runtime"
                    else RepairPhase.ENVIRONMENT
                )
                decision = repair_controller.decide(
                    CandidateObservation(
                        candidate_hash=candidate_hash,
                        phase=phase,
                        diagnostics=diagnostics,
                    ),
                    error=exc,
                    source=source,
                )
                write_history()
                if (
                    exc.input_request is not None
                    and decision.action is not RepairAction.ASK
                ):
                    raise
                attempt_seconds = max(0.0, _held_clock() - validation_started)
                if (
                    decision.action in _KIT_TERMINAL
                    and kit_adapt_rounds < _MAX_KIT_ADAPTATIONS
                    and (readiness_only or not _is_soft_only_error(exc))
                    and any(features.enabled(name, job) for name in features.FEATURES)
                ):
                    adapt_estimate = max(last_validation, attempt_seconds)
                    pre_adapt_hash = _generic_candidate_hash(source, authoring)
                    adapted = await kit_adapt.adapt(
                        kit_adapt.AdaptContext(
                            job=job,
                            source=source,
                            authoring=authoring,
                            exc=exc,
                            diagnostics=tuple(diagnostics),
                            validate=validate,
                            headroom=lambda: deadline_headroom(adapt_estimate),
                        )
                    )
                    policy.reload_observed(authoring)
                    if adapted is not None:
                        remaining = deadline_headroom(adapt_estimate)
                        if remaining is not None and remaining <= 0:
                            print(
                                "runtime validation: build deadline headroom exhausted after kit adaptation",
                                flush=True,
                            )
                            raise exc
                        after_hash = _generic_candidate_hash(source, authoring)
                        if after_hash == pre_adapt_hash and adapted.job is None:
                            print(
                                f"kit adaptation: {adapted.adapter} made no material change",
                                flush=True,
                            )
                        else:
                            if (
                                decision.action is RepairAction.ASK
                                and decision.request is not None
                            ):
                                policy.release_unasked(decision.request)
                            repair_controller.reopen(decision.sequence)
                            repair_controller.record_result(
                                decision.sequence,
                                after_candidate_hash=after_hash,
                                outcome=RepairOutcome.APPLIED,
                            )
                            write_history()
                            print(
                                f"kit adaptation: {adapted.adapter} applied",
                                flush=True,
                            )
                            job = adapted.job or job
                            candidate_hash = after_hash
                            kit_adapt_rounds += 1
                            continue
                if decision.action is RepairAction.ASK:
                    assert decision.request is not None
                    request = policy.narrow_request(decision.request)
                    started_wait = _wall_clock()
                    input_requests.write_request(request)
                    answer = await input_requests.await_answer(
                        request,
                        warm_seconds=policy.warm_seconds,
                        sleeper=sleeper,
                    )
                    if deadline_at is not None:
                        deadline_at += max(0.0, _wall_clock() - started_wait)
                    input_requests.clear_request()
                    policy.apply(answer, request=request, authoring=authoring)
                    repair_controller.record_result(
                        decision.sequence,
                        after_candidate_hash=candidate_hash,
                        outcome=RepairOutcome.APPLIED,
                    )
                    write_history()
                    continue
                if decision.action is RepairAction.REJECT:
                    if (sealed := seal_soft_outcome(exc)) is not None:
                        return sealed
                    from .job import FailureDomain

                    if (
                        exc.reason is None
                        and exc.cause is None
                        and not (
                            exc.failure is not None
                            and exc.failure.domain is FailureDomain.INFRASTRUCTURE
                        )
                        and any(
                            marker in decision.reason
                            for marker in (
                                "budget exhausted",
                                "repeated diagnostics",
                                "did not move the failure",
                            )
                        )
                    ):
                        exc.reason = FailureReason(
                            code=ReasonCode.REPAIR_EXHAUSTED,
                            owner=RepairOwner.AUTHORING,
                        )
                    raise
                # For PATCH_* actions, typical model repair-session time is covered by
                # DEADLINE_MARGIN_SECONDS; RETRY_INFRASTRUCTURE also reserves its explicit backoff.
                needed = (
                    decision.retry_after_seconds or 0.0
                    if decision.action is RepairAction.RETRY_INFRASTRUCTURE
                    else 0.0
                )
                headroom = deadline_headroom(attempt_seconds, extra_seconds=needed)
                if headroom is not None and headroom <= 0:
                    print(
                        "runtime validation: build deadline headroom exhausted; stopping repair loop",
                        flush=True,
                    )
                    repair_controller.record_result(
                        decision.sequence,
                        after_candidate_hash=candidate_hash,
                        outcome=RepairOutcome.FAILED,
                    )
                    write_history()
                    if (sealed := seal_soft_outcome(exc)) is not None:
                        return sealed
                    raise
                if decision.action is RepairAction.RETRY_INFRASTRUCTURE:
                    await sleeper(decision.retry_after_seconds or 0)
                    repair_controller.record_result(
                        decision.sequence,
                        after_candidate_hash=candidate_hash,
                        outcome=RepairOutcome.APPLIED,
                    )
                    write_history()
                    continue
                if decision.action is RepairAction.RECOMPILE:
                    # Compilation is deterministic. Re-evaluate once; an unchanged fingerprint
                    # is rejected by the controller rather than handed to a model as data repair.
                    repair_controller.record_result(
                        decision.sequence,
                        after_candidate_hash=candidate_hash,
                        outcome=RepairOutcome.NO_MATERIAL_CHANGE,
                    )
                    write_history()
                    continue
                if readiness_only and decision.action is RepairAction.PATCH_SCENARIOS:
                    raise
                repair_phase = (
                    "scenarios"
                    if decision.action is RepairAction.PATCH_SCENARIOS
                    else "environment"
                )
                # Masked before anything is cut or handed on: the guidance text and the typed
                # diagnostics both reach the model.
                repair_diagnostics = _mask_diagnostics(
                    diagnostics, await source_masks_or_none()
                )
                guidance = (
                    "Apply one constrained repair using submitted source evidence only. "
                    "Do not modify source, disable constraints, weaken checks, drop scenarios, "
                    "or invent services/tools. Resolve this complete, redacted diagnostic set:\n"
                    + _repair_guidance(repair_diagnostics)
                    + "\n\n"
                    + base_guidance
                )
                if exc.process_evidence:
                    guidance += (
                        "\n<untrusted_current_attempt_process_logs>\n"
                        + exc.process_evidence
                        + "\n</untrusted_current_attempt_process_logs>"
                    )
                if exc.target_process_evidence:
                    guidance += (
                        "\n<untrusted_current_target_process_logs>\n"
                        + exc.target_process_evidence
                        + "\n</untrusted_current_target_process_logs>"
                    )
                _active_repair_diagnostics = repair_diagnostics
                scenarios_before = None
                if repair_phase == "scenarios":
                    from .scenario_tools import load_scenarios

                    scenarios_before = load_scenarios(authoring)
                before_repair_hash = _generic_candidate_hash(source, authoring)
                repair_failed = False
                repair_failed_from_exception = False
                after_hash = candidate_hash
                try:
                    repair_result = await repair(repair_phase, guidance)
                except Exception as repair_error:
                    print(
                        f"runtime validation: repair failed ({type(repair_error).__name__})",
                        flush=True,
                    )
                    repair_controller.record_result(
                        decision.sequence,
                        after_candidate_hash=candidate_hash,
                        outcome=RepairOutcome.FAILED,
                    )
                    write_history()
                    repair_failed = True
                    repair_failed_from_exception = True
                if not repair_failed:
                    if repair_phase == "environment":
                        from .repair_patch import (
                            RepairPatchRejected,
                            WorldIRRepairPatch,
                            apply_world_ir_repair_patch,
                        )
                        from .runtime_repair import (
                            RuntimePlanPatch,
                            UnsupportedChatIngressRefusal,
                            apply_runtime_plan_patch,
                            diagnostics_allow_failure_rule_repair,
                            validate_unsupported_chat_ingress_refusal,
                        )

                        from .repair_controller import is_chat_setup_investigation

                        if isinstance(repair_result, UnsupportedChatIngressRefusal):
                            from .contract import AgentContract

                            current_contract = AgentContract.model_validate_json(
                                (authoring / "contract.json").read_text(encoding="utf-8")
                            )
                            validated_refusal = validate_unsupported_chat_ingress_refusal(
                                source,
                                current_contract,
                                repair_result,
                                allowed_diagnostic_codes={
                                    item.code for item in diagnostics
                                },
                                allow_ingress_repair=readiness_only,
                            )
                            refusal_error = _unsupported_chat_ingress_error(
                                validated_refusal
                            )
                            failure_record.record(refusal_error.phase, refusal_error)
                            repair_controller.record_result(
                                decision.sequence,
                                after_candidate_hash=candidate_hash,
                                outcome=RepairOutcome.FAILED,
                            )
                            write_history()
                            raise refusal_error
                        if is_chat_setup_investigation(diagnostics) and not isinstance(
                            repair_result, RuntimePlanPatch
                        ):
                            status = 1
                        elif isinstance(repair_result, WorldIRRepairPatch):
                            if _active_soft_cua_certification:
                                print(
                                    "runtime validation: refusing world_ir_patch for soft CUA certification failure",
                                    flush=True,
                                )
                                status = 1
                            else:
                                source_model = artifacts.read_source_model()
                                world_ir = artifacts.read_world_ir()
                                artifacts.write_repair_patch(
                                    repair_result, sequence=decision.sequence
                                )
                                try:
                                    repaired_world = _stored_in_world(
                                        authoring,
                                        apply_world_ir_repair_patch(
                                            world_ir,
                                            source_model,
                                            repair_result,
                                            allowed_reason_codes={
                                                item.code for item in diagnostics
                                            },
                                        ),
                                        source_model,
                                    )
                                except RepairPatchRejected as rejected:
                                    print(
                                        f"runtime validation: repair rejected: {rejected}",
                                        flush=True,
                                    )
                                    status = 1
                                else:
                                    artifacts.write_world_ir(repaired_world)
                                    still_broken = _invariants_the_ir_still_breaks(
                                        repaired_world, authoring
                                    )
                                    if still_broken:
                                        print(
                                            "runtime validation: patch did not close the "
                                            "invariants, repairing again without rebuilding: "
                                            + "; ".join(still_broken)[:400],
                                            flush=True,
                                        )
                                    status = 0
                        elif isinstance(repair_result, RuntimePlanPatch):
                            from .contract import ContractCredentialRefused

                            try:
                                apply_runtime_plan_patch(
                                    source,
                                    authoring / "contract.json",
                                    repair_result,
                                    allowed_diagnostic_codes={
                                        item.code for item in diagnostics
                                    },
                                    available_secret_aliases=available_secret_aliases,
                                    allow_ingress_repair=readiness_only,
                                    allow_failure_rule_repair=diagnostics_allow_failure_rule_repair(
                                        _active_repair_diagnostics
                                    ),
                                    diagnostics=_active_repair_diagnostics,
                                )
                            except ContractCredentialRefused as refused:
                                # A failed repair, as a rejected world patch is: the field is
                                # named, never the value, and the contract stays as it was.
                                print(
                                    f"runtime validation: repair rejected: {refused}",
                                    flush=True,
                                )
                                status = 1
                            else:
                                patch_path = (
                                    authoring
                                    / "generic-harness"
                                    / f"runtime-plan-repair-{decision.sequence}.json"
                                )
                                patch_path.write_text(
                                    repair_result.model_dump_json(indent=2) + "\n",
                                    encoding="utf-8",
                                )
                                status = 0
                        else:
                            status = repair_result
                    else:
                        from .scenario_repair import certify_scenario_repair
                        from .scenario_tools import load_scenarios, write_scenarios

                        status = repair_result
                        for correction in range(budgets.scenario_patches + 1):
                            if status:
                                break
                            assert scenarios_before is not None
                            scenarios_after = load_scenarios(authoring)
                            try:
                                receipt = certify_scenario_repair(
                                    scenarios_before,
                                    scenarios_after,
                                    expected_count=job.scenario_count,
                                    diagnostic_codes={item.code for item in diagnostics},
                                )
                            except Exception as rejected:
                                # Restore the last certified candidate; a rejected patch never becomes
                                # the input to another repair attempt.
                                write_scenarios(scenarios_before, authoring)
                                if correction == budgets.scenario_patches:
                                    if not readiness_only and _is_soft_only_error(exc):
                                        status = 1
                                        break
                                    raise
                                print(
                                    f"runtime validation: scenario repair rejected, repairing again: {rejected}",
                                    flush=True,
                                )
                                status = await repair(
                                    repair_phase,
                                    guidance
                                    + "\nThe previous repair was rejected and undone: "
                                    + f"{rejected}. Repair again within these rules.",
                                )
                                continue
                            artifacts.write_scenario_repair(
                                receipt, sequence=decision.sequence
                            )
                            break
                    after_hash = _generic_candidate_hash(source, authoring)
                    if status or after_hash == before_repair_hash:
                        after_hash = candidate_hash
                    repair_controller.record_result(
                        decision.sequence,
                        after_candidate_hash=after_hash,
                        outcome=(
                            RepairOutcome.FAILED if status else RepairOutcome.APPLIED
                        ),
                    )
                    write_history()
                    repair_failed = bool(status)
                if repair_failed:
                    if (
                        kit_adapt_rounds < _MAX_KIT_ADAPTATIONS
                        and (readiness_only or not _is_soft_only_error(exc))
                        and any(
                            features.enabled(name, job) for name in features.FEATURES
                        )
                    ):
                        adapt_estimate = max(last_validation, attempt_seconds)
                        pre_adapt_hash = _generic_candidate_hash(source, authoring)
                        if pre_adapt_hash != before_repair_hash:
                            print(
                                "kit adaptation: skipped; failed repair left the candidate modified",
                                flush=True,
                            )
                            adapted = None
                        else:
                            adapted = await kit_adapt.adapt(
                                kit_adapt.AdaptContext(
                                    job=job,
                                    source=source,
                                    authoring=authoring,
                                    exc=exc,
                                    diagnostics=tuple(diagnostics),
                                    validate=validate,
                                    headroom=lambda: deadline_headroom(adapt_estimate),
                                )
                            )
                        if adapted is not None:
                            remaining = deadline_headroom(adapt_estimate)
                            if remaining is not None and remaining <= 0:
                                print(
                                    "runtime validation: build deadline headroom exhausted after kit adaptation",
                                    flush=True,
                                )
                                if repair_failed_from_exception:
                                    raise exc from None
                                raise
                            after_adapt_hash = _generic_candidate_hash(
                                source, authoring
                            )
                            if after_adapt_hash == pre_adapt_hash and (
                                adapted.job is None
                            ):
                                print(
                                    f"kit adaptation: {adapted.adapter} made no material change",
                                    flush=True,
                                )
                            else:
                                print(
                                    f"kit adaptation: {adapted.adapter} applied",
                                    flush=True,
                                )
                                job = adapted.job or job
                                candidate_hash = after_adapt_hash
                                kit_adapt_rounds += 1
                                continue
                    if (sealed := seal_soft_outcome(exc)) is not None:
                        return sealed
                    if repair_failed_from_exception:
                        raise exc from None
                    raise
                candidate_hash = after_hash
            else:
                last_error = None
                tiers_after = tiers_path.read_bytes() if tiers_path.is_file() else None
                ladder_used_this_attempt = used_marker_path.is_file()
                if tiers_after is not None and tiers_after != tiers_before:
                    if kit_adapt_rounds >= _MAX_KIT_ADAPTATIONS:
                        raise RuntimeValidationError(
                            "environment",
                            "install tier recorded but kit adaptation bound exhausted before sealing",
                        )
                    remaining = deadline_headroom(last_validation)
                    if remaining is not None and remaining <= 0:
                        raise RuntimeValidationError(
                            "environment",
                            "install tier recorded but build deadline headroom exhausted before sealing",
                        )
                    candidate_hash = _generic_candidate_hash(source, authoring)
                    kit_adapt_rounds += 1
                    print(
                        "kit adaptation: install tier recorded; re-validating promoted bundle",
                        flush=True,
                    )
                    continue
                if ladder_used_this_attempt:
                    raise RuntimeValidationError(
                        "environment",
                        "install ladder recovered but promotion did not seal the tier",
                    )
                # A validation that may not repair scenarios (certify-only) never reads or hands back held cases, and
                # every round, with the validation it causes, fits in one time budget from the first round.
                round_started = _held_clock()
                held_since = round_started if held_since is None else held_since
                left = budgets.held_case_seconds - (round_started - held_since)
                headroom = deadline_headroom(last_validation)
                if headroom is not None:
                    # Never past the build's own deadline: one more validation and the sealing after it still fit.
                    left = min(left, headroom)
                held, tally = (
                    read_held(authoring, budget=left)
                    if not readiness_only
                    and budgets.scenario_patches
                    and held_rounds < budgets.held_case_rounds
                    and left > 0
                    else ({}, None)
                )
                if tally is not None:
                    write_yield(authoring, asked, tally, yield_rounds)
                    print(f"runtime validation: {yield_line(asked, tally)}", flush=True)
                    # The build asked for this many runnable cases and has them: nothing more to hand back but what a
                    # model's judgment alone keeps as written, which its writer answers first.
                    if asked and tally["runnable"] >= asked:
                        judged = {str(code) for code in JUDGED_CODES}
                        held = {
                            key: why
                            for key, why in held.items()
                            if (tally.get("held_cases") or {}).get(key) in judged
                        }
                from .scenario_tools import load_scenarios

                keys_before = (
                    {one.scenario_key for one in load_scenarios(authoring)}
                    if held
                    else set()
                )
                codes = (tally or {}).get("held_cases") or {}
                replaceable = {key for key in held if codes.get(key) in REPLACEABLE}
                inputs_before = proof_inputs(authoring) if held else None
                rewritten = bool(held) and await _rewrite_held_cases(
                    held,
                    authoring,
                    repair=repair,
                    guidance=base_guidance,
                    expected_count=job.scenario_count,
                    seconds=left - (_held_clock() - round_started),
                    replaceable=replaceable,
                )
                if held:
                    print(
                        f"runtime validation: held-case round {held_rounds + 1} took "
                        f"{_held_clock() - round_started:.0f}s; {_held_clock() - held_since:.0f}s of "
                        f"{budgets.held_case_seconds:.0f}s spent",
                        flush=True,
                    )
                if held:
                    kept_keys = {one.scenario_key for one in load_scenarios(authoring)}
                    yield_rounds.append(
                        {
                            "round": held_rounds + 1,
                            "held": len(held),
                            "rewritten": rewritten,
                            "replaced": [
                                {"removed": key, "reason": codes.get(key)}
                                for key in sorted(keys_before - kept_keys)
                            ]
                            if rewritten
                            else [],
                            "added": sorted(kept_keys - keys_before)
                            if rewritten
                            else [],
                            "seconds": round(_held_clock() - round_started, 1),
                        }
                    )
                    write_yield(authoring, asked, tally, yield_rounds)
                if rewritten and inputs_before is not None:
                    mark_replay(authoring, inputs_before)
                if rewritten:
                    held_rounds += 1
                    candidate_hash = _generic_candidate_hash(source, authoring)
                    # Validated again: the live proof replays every case, the rewritten ones included.
                    continue
                decision = repair_controller.decide(
                    CandidateObservation(
                        candidate_hash=candidate_hash,
                        phase=RepairPhase.ENVIRONMENT,
                    )
                )
                if decision.action is not RepairAction.CERTIFY:
                    raise RuntimeValidationError(
                        "environment", "generic pipeline refused passing candidate"
                    )
                write_history()
                if readiness_only:
                    return ValidationRepairOutcome(last_drivable)
                evidence_path = (
                    authoring
                    / "generic-harness"
                    / GenericHarnessArtifactStore.RUNTIME_EVIDENCE
                )
                if evidence_path.is_file():
                    _write_generic_certificate(
                        job, authoring, repair_controller.history, source
                    )
                else:
                    # Injected validators in unit/integration consumers may not implement the
                    # runtime-evidence seam. Keep their legacy proof shape without allowing the
                    # production validator to emit a false full certificate.
                    (authoring / "runtime-validation.json").write_text(
                        json.dumps(
                            {
                                "status": "passed",
                                "attempts": len(repair_controller.history.decisions),
                                "setup_ready_scenarios": count,
                                "reference_tools_proven": False,
                                "generic_harness": "v1",
                            },
                            indent=2,
                        )
                        + "\n"
                    )
                return ValidationRepairOutcome(last_drivable)
        exhausted_reason = (
            reason_of(last_error) if last_error is not None else None
        ) or FailureReason(
            code=ReasonCode.REPAIR_EXHAUSTED,
            owner=RepairOwner.AUTHORING,
        )
        raise RuntimeValidationError(
            "environment",
            "generic repair controller decision bound exhausted",
            reason=exhausted_reason,
        )

    repairs = {"environment": 0, "scenarios": 0}
    for attempt in range(5):
        print(f"runtime validation: attempt {attempt + 1}/5", flush=True)
        failure_record.clear()
        try:
            result = await validate(job, source, authoring)
            count = int(result)
            last_drivable = getattr(result, "drivable", None)
        except RuntimeValidationError as exc:
            if exc.input_request is not None:
                raise
            print(f"runtime validation: {exc.phase}: {exc}", flush=True)
            failure_record.record(exc.phase, exc)
            _active_soft_cua_certification = _is_cua_certification_soft_error(exc)
            if exc.phase not in repairs or repairs[exc.phase] >= 2:
                if _is_soft_only_error(exc):
                    return _seal_soft_cua_outcome(
                        job=job,
                        authoring=authoring,
                        source=source,
                        exc=exc,
                        attempts=attempt + 1,
                        generic=False,
                    )
                raise
            repairs[exc.phase] += 1
            masks = await source_masks_or_none()
            detail = (
                "withheld"
                if masks is None
                else mask_source_secrets(str(exc), masks)[:4000]
            )
            guidance = (
                "Actual hosted runtime validation failed. Repair the generated environment/data "
                "or scenario setup using the submitted source as authority. Do not modify source, "
                "disable database constraints, weaken checks or ready conditions, drop scenarios, "
                "or replace tools with invented implementations. Preserve scenario count and intent. "
                f"Diagnostic: {detail}" + "\n\n" + base_guidance
            )
            if await repair(exc.phase, guidance):
                if _is_soft_only_error(exc):
                    return _seal_soft_cua_outcome(
                        job=job,
                        authoring=authoring,
                        source=source,
                        exc=exc,
                        attempts=attempt + 1,
                        generic=False,
                    )
                raise
        else:
            (authoring / "runtime-validation.json").write_text(
                json.dumps(
                    {
                        "status": "passed",
                        "attempts": attempt + 1,
                        "setup_ready_scenarios": count,
                        "reference_tools_proven": False,
                    },
                    indent=2,
                )
                + "\n"
            )
            return ValidationRepairOutcome(last_drivable)
    return ValidationRepairOutcome(last_drivable)
