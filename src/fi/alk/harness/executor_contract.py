"""Public conformance contract for alternative ALK harness executors.

Alternative executors (custom runners, remote sandbox workers, or language-specific
drivers) can implement :class:`HarnessExecutorProtocol` using only the public types
re-exported from this module, without importing private ALK authoring pipeline
internals.

The conformance validators in this module check six contract dimensions:
``lifecycle``, ``artifacts``, ``events``, ``evidence``, ``failure_semantics``,
and ``isolation``. Passing conformance proves compatibility with the ALK executor
contract; deployment-specific guarantees (such as container isolation, egress
enforcement, billing, and secret injection) remain the responsibility of each
deployment target.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from fi.simulate.runtime.events import CanonicalEvent, EventReliability

from .events import BufferedEventSink, EventOutbox, EventTransport
from .executor import SourceAcquirer, SourceAcquisitionError
from .failure_file import FAILURE_FILE
from .job import (
    HARNESS_JOB_SCHEMA_VERSION,
    AgentConnection,
    CustomerFailure,
    ExecutionMode,
    FailureDomain,
    FailureOwner,
    HarnessFailure,
    HarnessJob,
    HarnessJobStatus,
    HarnessStage,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)

EXECUTOR_CONTRACT_SCHEMA_VERSION = "futureagi.harness-executor-contract.v1"

JOB_ARTIFACT_NAME = "job.json"
SCENARIOS_ARTIFACT_NAME = "scenarios.json"
EVENTS_ARTIFACT_NAME = "harness-events.jsonl"
RESULTS_ARTIFACT_NAME = "results.json"
FAILURE_ARTIFACT_NAME = FAILURE_FILE

REQUIRED_RUN_ARTIFACTS: tuple[str, ...] = (
    JOB_ARTIFACT_NAME,
    SCENARIOS_ARTIFACT_NAME,
    EVENTS_ARTIFACT_NAME,
)
REQUIRED_SUCCESS_ARTIFACTS: tuple[str, ...] = (
    *REQUIRED_RUN_ARTIFACTS,
    RESULTS_ARTIFACT_NAME,
)
TERMINAL_STAGES: frozenset[HarnessStage] = frozenset(
    {HarnessStage.COMPLETED, HarnessStage.FAILED}
)

STAGE_STARTED_EVENT = "harness.stage.started"
STAGE_COMPLETED_EVENT = "harness.stage.completed"
STAGE_FAILED_EVENT = "harness.stage.failed"

ConformanceCategory = Literal[
    "lifecycle",
    "artifacts",
    "events",
    "evidence",
    "failure_semantics",
    "isolation",
]

RUNTIME_CONFORMANCE_CATEGORIES: tuple[ConformanceCategory, ...] = (
    "lifecycle",
    "artifacts",
    "events",
    "evidence",
    "failure_semantics",
)


@runtime_checkable
class HarnessExecutorProtocol(Protocol):
    """Lifecycle contract implemented by ALK's default and alternative executors."""

    async def run(
        self,
        job: HarnessJob,
        *,
        source: Path,
        output: Path,
        model: str | None = None,
        run_model: str | None = None,
        adjustments_path: Path | None = None,
    ) -> HarnessJobStatus: ...

    async def acquire_and_run(
        self,
        job: HarnessJob,
        *,
        acquirer: SourceAcquirer,
        workspace: Path,
        output: Path,
        model: str | None = None,
        run_model: str | None = None,
    ) -> HarnessJobStatus: ...


class ScenarioEvidenceRecord(BaseModel):
    """Public per-scenario verdict and evidence entry stored in ``results.json``."""

    model_config = ConfigDict(extra="allow")

    scenario_id: str = Field(min_length=1)
    passed: bool
    summary: str | None = None
    metrics: dict[str, JsonValue] = Field(default_factory=dict)
    artifacts: list[str] = Field(default_factory=list)


class ExecutorConformanceViolation(BaseModel):
    """Single contract violation reported by a conformance check."""

    code: str
    category: ConformanceCategory
    message: str


class ExecutorConformanceReport(BaseModel):
    """Structured result of running conformance checks against an executor."""

    schema_version: str = EXECUTOR_CONTRACT_SCHEMA_VERSION
    passed: bool
    violations: list[ExecutorConformanceViolation] = Field(default_factory=list)
    checked_categories: tuple[ConformanceCategory, ...] = RUNTIME_CONFORMANCE_CATEGORIES


def _is_private_segment(name: str) -> bool:
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def check_executor_public_imports(
    source: str | Path,
) -> list[ExecutorConformanceViolation]:
    """Verify an alternative executor imports no private ALK harness internals.

    Accepts either a Python file path or raw Python source text. Any import from
    ``fi.alk.harness`` that targets a private module segment or private symbol
    (leading single underscore) produces an ``isolation`` violation.
    """
    if isinstance(source, Path):
        text = source.read_text(encoding="utf-8")
        filename = str(source)
    else:
        text = source
        filename = "<executor>"

    tree = ast.parse(text, filename=filename)
    violations: list[ExecutorConformanceViolation] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[:3] == ["fi", "alk", "harness"] and any(
                    _is_private_segment(part) for part in parts[3:]
                ):
                    violations.append(
                        ExecutorConformanceViolation(
                            code="private_alk_import_forbidden",
                            category="isolation",
                            message=(
                                f"Line {node.lineno}: private ALK module import "
                                f"'{alias.name}' is outside the public executor contract"
                            ),
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            parts = module.split(".") if module else []
            if parts[:3] != ["fi", "alk", "harness"]:
                continue
            if any(_is_private_segment(part) for part in parts[3:]):
                violations.append(
                    ExecutorConformanceViolation(
                        code="private_alk_import_forbidden",
                        category="isolation",
                        message=(
                            f"Line {node.lineno}: private ALK module '{module}' "
                            "is outside the public executor contract"
                        ),
                    )
                )
            for alias in node.names:
                if _is_private_segment(alias.name):
                    violations.append(
                        ExecutorConformanceViolation(
                            code="private_alk_import_forbidden",
                            category="isolation",
                            message=(
                                f"Line {node.lineno}: private ALK symbol "
                                f"'{module}.{alias.name}' is outside the public executor contract"
                            ),
                        )
                    )

    return violations


def _is_utc_aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None


def _is_contained_relative_path(root: Path, relative: str) -> bool:
    if not relative or relative.startswith(("/", "\\")):
        return False
    candidate = (root / relative).resolve()
    resolved_root = root.resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return False
    return candidate.exists()


def validate_executor_run(
    job: HarnessJob,
    status: HarnessJobStatus,
    output: Path,
    *,
    expected_outcome: Literal["completed", "failed"],
) -> ExecutorConformanceReport:
    """Validate one completed or failed executor run against the public contract."""
    violations: list[ExecutorConformanceViolation] = []
    output = output.expanduser().resolve()

    def add(code: str, category: ConformanceCategory, message: str) -> None:
        violations.append(
            ExecutorConformanceViolation(code=code, category=category, message=message)
        )

    # 1. Lifecycle invariants
    if status.job_id != job.job_id:
        add(
            "status_job_id_mismatch",
            "lifecycle",
            f"Expected status.job_id={job.job_id!r}, got {status.job_id!r}",
        )
    if status.run_id != job.run_id:
        add(
            "status_run_id_mismatch",
            "lifecycle",
            f"Expected status.run_id={job.run_id!r}, got {status.run_id!r}",
        )
    if status.stage not in TERMINAL_STAGES:
        add(
            "status_stage_non_terminal",
            "lifecycle",
            f"Executor returned non-terminal stage {status.stage.value!r}",
        )
    expected_stage = (
        HarnessStage.COMPLETED
        if expected_outcome == "completed"
        else HarnessStage.FAILED
    )
    if status.stage is not expected_stage:
        add(
            "status_stage_unexpected",
            "lifecycle",
            f"Expected stage {expected_stage.value!r}, got {status.stage.value!r}",
        )
    if not _is_utc_aware(status.updated_at):
        add(
            "status_updated_at_naive",
            "lifecycle",
            "status.updated_at must be timezone-aware",
        )
    if status.completed_scenarios > status.total_scenarios:
        add(
            "status_completed_exceeds_total",
            "lifecycle",
            f"completed_scenarios ({status.completed_scenarios}) exceeds "
            f"total_scenarios ({status.total_scenarios})",
        )
    if expected_outcome == "completed":
        if status.total_scenarios < 1:
            add(
                "status_total_scenarios_empty",
                "lifecycle",
                "Completed runs must report at least 1 total scenario",
            )
        if status.completed_scenarios != status.total_scenarios:
            add(
                "status_completed_mismatch_total",
                "lifecycle",
                f"Completed run reported {status.completed_scenarios}/{status.total_scenarios} scenarios",
            )

    # 2. Required artifacts
    if not output.is_dir():
        add(
            "output_directory_missing",
            "artifacts",
            f"Output directory does not exist: {output}",
        )
        return ExecutorConformanceReport(
            passed=False,
            violations=violations,
            checked_categories=RUNTIME_CONFORMANCE_CATEGORIES,
        )

    job_path = output / JOB_ARTIFACT_NAME
    if not job_path.is_file():
        add("job_artifact_missing", "artifacts", f"Missing {JOB_ARTIFACT_NAME}")
    else:
        try:
            persisted_job = HarnessJob.model_validate_json(
                job_path.read_text(encoding="utf-8")
            )
        except (OSError, ValidationError, ValueError) as exc:
            add(
                "job_artifact_invalid",
                "artifacts",
                f"Invalid {JOB_ARTIFACT_NAME}: {exc}",
            )
        else:
            if persisted_job.job_id != job.job_id or persisted_job.run_id != job.run_id:
                add(
                    "job_artifact_identity_mismatch",
                    "artifacts",
                    f"{JOB_ARTIFACT_NAME} job_id/run_id do not match input job",
                )

    scenario_ids: list[str] = []
    scenarios_path = output / SCENARIOS_ARTIFACT_NAME
    if not scenarios_path.is_file():
        add(
            "scenarios_artifact_missing",
            "artifacts",
            f"Missing {SCENARIOS_ARTIFACT_NAME}",
        )
    else:
        try:
            raw_scenarios = json.loads(scenarios_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            add(
                "scenarios_artifact_invalid",
                "artifacts",
                f"Invalid {SCENARIOS_ARTIFACT_NAME}: {exc}",
            )
        else:
            if not isinstance(raw_scenarios, list):
                add(
                    "scenarios_artifact_not_list",
                    "artifacts",
                    f"{SCENARIOS_ARTIFACT_NAME} must contain a JSON array",
                )
            else:
                for idx, entry in enumerate(raw_scenarios):
                    if not isinstance(entry, dict):
                        add(
                            "scenario_entry_invalid",
                            "artifacts",
                            f"{SCENARIOS_ARTIFACT_NAME}[{idx}] must be an object",
                        )
                        continue
                    sid = (
                        entry.get("id") or entry.get("scenario_id") or entry.get("name")
                    )
                    if not isinstance(sid, str) or not sid.strip():
                        add(
                            "scenario_id_missing",
                            "artifacts",
                            f"{SCENARIOS_ARTIFACT_NAME}[{idx}] must declare a non-empty id or name",
                        )
                    else:
                        scenario_ids.append(sid)

    # 3. Canonical event stream
    events_path = output / EVENTS_ARTIFACT_NAME
    events: list[CanonicalEvent] = []
    if not events_path.is_file():
        add("events_artifact_missing", "events", f"Missing {EVENTS_ARTIFACT_NAME}")
    else:
        seen_ids: set[str] = set()
        last_monotonic: int | None = None
        for line_no, raw_line in enumerate(
            events_path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if not raw_line.strip():
                continue
            try:
                event = CanonicalEvent.model_validate_json(raw_line)
            except (ValidationError, ValueError) as exc:
                add(
                    "event_record_invalid",
                    "events",
                    f"{EVENTS_ARTIFACT_NAME}:{line_no} invalid CanonicalEvent: {exc}",
                )
                continue
            events.append(event)
            if event.run_id != job.run_id:
                add(
                    "event_run_id_mismatch",
                    "events",
                    f"{EVENTS_ARTIFACT_NAME}:{line_no} run_id={event.run_id!r} != {job.run_id!r}",
                )
            if event.event_id in seen_ids:
                add(
                    "event_id_duplicate",
                    "events",
                    f"Duplicate event_id {event.event_id!r} at line {line_no}",
                )
            seen_ids.add(event.event_id)
            if last_monotonic is not None and event.monotonic_ns < last_monotonic:
                add(
                    "event_monotonic_regressed",
                    "events",
                    f"monotonic_ns regressed at line {line_no}: {event.monotonic_ns} < {last_monotonic}",
                )
            last_monotonic = event.monotonic_ns

        event_types = [event.type for event in events]
        if expected_outcome == "completed":
            if STAGE_STARTED_EVENT not in event_types:
                add(
                    "stage_started_event_missing",
                    "events",
                    f"Completed run must emit at least one {STAGE_STARTED_EVENT!r} event",
                )
            if STAGE_COMPLETED_EVENT not in event_types:
                add(
                    "stage_completed_event_missing",
                    "events",
                    f"Completed run must emit at least one {STAGE_COMPLETED_EVENT!r} event",
                )
            if STAGE_FAILED_EVENT in event_types:
                add(
                    "stage_failed_event_unexpected",
                    "events",
                    f"Completed run must not emit {STAGE_FAILED_EVENT!r}",
                )
        else:
            failed_events = [e for e in events if e.type == STAGE_FAILED_EVENT]
            if not failed_events:
                add(
                    "stage_failed_event_missing",
                    "events",
                    f"Failed run must emit at least one {STAGE_FAILED_EVENT!r} event",
                )
            else:
                payload = failed_events[-1].payload
                if not str(payload.get("stage") or "").strip():
                    add(
                        "stage_failed_payload_stage_missing",
                        "events",
                        f"{STAGE_FAILED_EVENT!r} payload must include non-empty 'stage'",
                    )
                if not str(payload.get("code") or "").strip():
                    add(
                        "stage_failed_payload_code_missing",
                        "events",
                        f"{STAGE_FAILED_EVENT!r} payload must include non-empty 'code'",
                    )

    # 4. Evidence contract
    if expected_outcome == "completed":
        results_path = output / RESULTS_ARTIFACT_NAME
        if not results_path.is_file():
            add(
                "results_artifact_missing",
                "evidence",
                f"Missing {RESULTS_ARTIFACT_NAME}",
            )
        else:
            try:
                raw_results = json.loads(results_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                add(
                    "results_artifact_invalid",
                    "evidence",
                    f"Invalid {RESULTS_ARTIFACT_NAME}: {exc}",
                )
            else:
                if not isinstance(raw_results, list):
                    add(
                        "results_artifact_not_list",
                        "evidence",
                        f"{RESULTS_ARTIFACT_NAME} must contain a JSON array",
                    )
                else:
                    records: list[ScenarioEvidenceRecord] = []
                    for idx, item in enumerate(raw_results):
                        try:
                            record = ScenarioEvidenceRecord.model_validate(item)
                        except ValidationError as exc:
                            add(
                                "evidence_record_invalid",
                                "evidence",
                                f"{RESULTS_ARTIFACT_NAME}[{idx}] invalid: {exc}",
                            )
                            continue
                        records.append(record)
                        for rel_path in record.artifacts:
                            if not _is_contained_relative_path(output, rel_path):
                                add(
                                    "evidence_artifact_path_invalid",
                                    "evidence",
                                    f"Evidence artifact {rel_path!r} is missing or escapes output dir",
                                )
                    if len(records) != status.completed_scenarios:
                        add(
                            "evidence_count_mismatch",
                            "evidence",
                            f"Found {len(records)} evidence records for "
                            f"{status.completed_scenarios} completed scenarios",
                        )
                    record_ids = {rec.scenario_id for rec in records}
                    missing_ids = [sid for sid in scenario_ids if sid not in record_ids]
                    if missing_ids:
                        add(
                            "evidence_missing_scenarios",
                            "evidence",
                            f"Missing evidence records for scenarios: {missing_ids}",
                        )

    # 5. Failure semantics
    failure_path = output / FAILURE_ARTIFACT_NAME
    if expected_outcome == "completed":
        if status.failure is not None:
            add(
                "completed_status_has_failure",
                "failure_semantics",
                "Completed status must have failure=None",
            )
        if failure_path.exists():
            add(
                "completed_run_has_failure_file",
                "failure_semantics",
                f"Completed run must not leave {FAILURE_ARTIFACT_NAME}",
            )
    else:
        if status.failure is None:
            add(
                "failed_status_missing_failure",
                "failure_semantics",
                "Failed status must populate status.failure",
            )
        else:
            if not status.failure.code.strip():
                add(
                    "failure_code_empty",
                    "failure_semantics",
                    "status.failure.code must be non-empty",
                )
            if not status.failure.message.strip():
                add(
                    "failure_message_empty",
                    "failure_semantics",
                    "status.failure.message must be non-empty",
                )
            customer = status.failure.for_customer()
            expected_category = (
                "agent_failure"
                if status.failure.domain is FailureDomain.AGENT
                else "system_failure"
            )
            if customer.category != expected_category:
                add(
                    "failure_owner_category_mismatch",
                    "failure_semantics",
                    f"Expected customer category {expected_category!r}, got {customer.category!r}",
                )
        if not failure_path.is_file():
            add(
                "failure_artifact_missing",
                "failure_semantics",
                f"Failed run must write {FAILURE_ARTIFACT_NAME}",
            )
        else:
            try:
                persisted_failure = HarnessFailure.model_validate_json(
                    failure_path.read_text(encoding="utf-8")
                )
            except (OSError, ValidationError, ValueError) as exc:
                add(
                    "failure_artifact_invalid",
                    "failure_semantics",
                    f"Invalid {FAILURE_ARTIFACT_NAME}: {exc}",
                )
            else:
                if status.failure is not None and (
                    persisted_failure.code != status.failure.code
                    or persisted_failure.domain is not status.failure.domain
                ):
                    add(
                        "failure_artifact_mismatch",
                        "failure_semantics",
                        f"{FAILURE_ARTIFACT_NAME} ({persisted_failure.domain.value}:{persisted_failure.code}) "
                        f"does not match status.failure ({status.failure.domain.value}:{status.failure.code})",
                    )

    return ExecutorConformanceReport(
        passed=not violations,
        violations=violations,
        checked_categories=RUNTIME_CONFORMANCE_CATEGORIES,
    )


class _StaticSourceAcquirer:
    """In-memory SourceAcquirer fixture used by verify_executor_conformance."""

    def __init__(self, source: Path) -> None:
        self._source = source.expanduser().resolve()
        self.calls: int = 0

    async def acquire(self, job: HarnessJob, workspace: Path) -> Path:
        self.calls += 1
        workspace.mkdir(parents=True, exist_ok=True)
        return self._source


def build_conformance_job(
    *,
    job_id: str,
    run_id: str,
    source: Path,
    scenario_count: int = 2,
    metadata: dict[str, JsonValue] | None = None,
) -> HarnessJob:
    """Construct a valid control-plane-neutral HarnessJob for conformance runs."""
    return HarnessJob(
        job_id=job_id,
        run_id=run_id,
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(
            kind=SourceKind.LOCAL_REPOSITORY,
            local_path=str(source.expanduser().resolve()),
        ),
        agent=AgentConnection(connector="http"),
        scenario_count=scenario_count,
        metadata=metadata or {},
    )


async def verify_executor_conformance(
    executor: HarnessExecutorProtocol,
    *,
    source: Path,
    work_dir: Path,
    success_job: HarnessJob | None = None,
    failing_job: HarnessJob | None = None,
    executor_source: str | Path | None = None,
) -> ExecutorConformanceReport:
    """Run the full conformance suite (run, acquire_and_run, failure, isolation)."""
    violations: list[ExecutorConformanceViolation] = []
    checked: list[ConformanceCategory] = list(RUNTIME_CONFORMANCE_CATEGORIES)

    if not isinstance(executor, HarnessExecutorProtocol):
        violations.append(
            ExecutorConformanceViolation(
                code="protocol_not_implemented",
                category="lifecycle",
                message="Executor does not satisfy HarnessExecutorProtocol",
            )
        )
        return ExecutorConformanceReport(
            passed=False,
            violations=violations,
            checked_categories=tuple(checked),
        )

    if executor_source is not None:
        checked.append("isolation")
        violations.extend(check_executor_public_imports(executor_source))

    work_dir = work_dir.expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Direct run() success path
    ok_job = success_job or build_conformance_job(
        job_id="conformance-job-ok",
        run_id="conformance-run-ok",
        source=source,
        scenario_count=2,
    )
    ok_out = work_dir / "run_ok"
    ok_status = await executor.run(ok_job, source=source, output=ok_out)
    ok_report = validate_executor_run(
        ok_job, ok_status, ok_out, expected_outcome="completed"
    )
    violations.extend(ok_report.violations)

    # 2. acquire_and_run() success path
    acq_job = build_conformance_job(
        job_id="conformance-job-acquire",
        run_id="conformance-run-acquire",
        source=source,
        scenario_count=1,
    )
    acquirer = _StaticSourceAcquirer(source)
    acq_out = work_dir / "acquire_ok"
    acq_status = await executor.acquire_and_run(
        acq_job,
        acquirer=acquirer,
        workspace=work_dir / "workspace",
        output=acq_out,
    )
    if acquirer.calls != 1:
        violations.append(
            ExecutorConformanceViolation(
                code="acquirer_not_invoked",
                category="lifecycle",
                message=f"Expected acquirer.acquire() to be called once, got {acquirer.calls}",
            )
        )
    acq_report = validate_executor_run(
        acq_job, acq_status, acq_out, expected_outcome="completed"
    )
    violations.extend(acq_report.violations)

    # 3. Failure path (when supplied)
    if failing_job is not None:
        fail_out = work_dir / "run_fail"
        fail_status = await executor.run(failing_job, source=source, output=fail_out)
        fail_report = validate_executor_run(
            failing_job, fail_status, fail_out, expected_outcome="failed"
        )
        violations.extend(fail_report.violations)

    return ExecutorConformanceReport(
        passed=not violations,
        violations=violations,
        checked_categories=tuple(checked),
    )


def summarize_violations(violations: Sequence[ExecutorConformanceViolation]) -> str:
    """Format violations into a concise diagnostic string for test assertions."""
    if not violations:
        return "ok"
    return "; ".join(f"[{v.category}:{v.code}] {v.message}" for v in violations)


__all__ = [
    "EVENTS_ARTIFACT_NAME",
    "EXECUTOR_CONTRACT_SCHEMA_VERSION",
    "FAILURE_ARTIFACT_NAME",
    "HARNESS_JOB_SCHEMA_VERSION",
    "JOB_ARTIFACT_NAME",
    "REQUIRED_RUN_ARTIFACTS",
    "REQUIRED_SUCCESS_ARTIFACTS",
    "RESULTS_ARTIFACT_NAME",
    "RUNTIME_CONFORMANCE_CATEGORIES",
    "SCENARIOS_ARTIFACT_NAME",
    "STAGE_COMPLETED_EVENT",
    "STAGE_FAILED_EVENT",
    "STAGE_STARTED_EVENT",
    "TERMINAL_STAGES",
    "AgentConnection",
    "BufferedEventSink",
    "CanonicalEvent",
    "ConformanceCategory",
    "CustomerFailure",
    "EventOutbox",
    "EventReliability",
    "EventTransport",
    "ExecutionMode",
    "ExecutorConformanceReport",
    "ExecutorConformanceViolation",
    "FailureDomain",
    "FailureOwner",
    "HarnessExecutorProtocol",
    "HarnessFailure",
    "HarnessJob",
    "HarnessJobStatus",
    "HarnessStage",
    "RepositorySource",
    "ScenarioEvidenceRecord",
    "SourceAcquirer",
    "SourceAcquisitionError",
    "SourceKind",
    "SourceVisibility",
    "build_conformance_job",
    "check_executor_public_imports",
    "summarize_violations",
    "validate_executor_run",
    "verify_executor_conformance",
]
