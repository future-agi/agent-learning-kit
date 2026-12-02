"""Versioned, integrity-checked certification artifacts for generic harness runs."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from .diagnostics import HarnessDiagnostic
from .repair_controller import RepairHistory
from .source_model import SourceModel
from .world_ir import WorldIR
from .tool_certification import ToolCertificationReport
from .action_certification import ActionCertificationReport
from .repair_patch import WorldIRRepairPatch
from .scenario_repair import ScenarioRepairReceipt

HARNESS_CERTIFICATION_SCHEMA_VERSION = "futureagi.harness-certification.v2"


class CertificationStatus(str, Enum):
    CERTIFIED = "certified"
    REJECTED = "rejected"


class CheckStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_RUN = "not_run"
    NOT_APPLICABLE = "not_applicable"


class CertificationSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    repository: str | None = None
    commit: str | None = None
    digest: str
    schema_hash: str


class CertificationAuthoring(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    contract_hash: str
    world_ir_hash: str
    scenario_set_hash: str


class CertificationCompiler(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(min_length=1)
    bundle_digest: str


class CertificationRuntime(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot: str | None = None
    validation_attempts: int = Field(ge=1)
    # The harness that made the certificate, and the agent framework distributions installed in the
    # agent's environment, by version. Recorded only when known.
    harness_version: str | None = None
    frameworks: dict[str, str] = Field(default_factory=dict)
    # Whether the check ran each process as its own OS user (`per_user`) or every process as the harness's
    # (`fixed_user`), and the OS user the world's door processes are declared to run as (they run as it only under
    # `per_user`). Recorded only when known.
    process_isolation: str | None = None
    door_user: str | None = None

    @model_serializer(mode="wrap")
    def _without_unrecorded_versions(self, handler: Any) -> Any:
        # A certificate made before these were recorded keeps its fingerprint and format.
        data = handler(self)
        if isinstance(data, dict):
            for name in ("harness_version", "frameworks", "process_isolation", "door_user"):
                if not getattr(self, name):
                    data.pop(name, None)
        return data


class CertificationNotice(BaseModel):
    """A scenario left out of the validated set, and why. Not a failure: a certified environment may carry them."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=1)
    scenario: str = Field(min_length=1)
    checks: tuple[str, ...] = ()
    # The carried collections the scenario's setup writes, when that is why it was left out.
    writes: tuple[str, ...] = ()
    message: str = Field(min_length=1)

    @model_serializer(mode="wrap")
    def _without_unrecorded_writes(self, handler: Any) -> Any:
        # A notice for code checks alone keeps the form and fingerprint it had before writes were noticed.
        data = handler(self)
        if not self.writes and isinstance(data, dict):
            data.pop("writes", None)
        return data


class CertificationChecks(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    static: CheckStatus = CheckStatus.NOT_RUN
    schema_and_seed: CheckStatus = CheckStatus.NOT_RUN
    processes: CheckStatus = CheckStatus.NOT_RUN
    chat_ingress: CheckStatus = CheckStatus.NOT_RUN
    source_invariants: CheckStatus = CheckStatus.NOT_RUN
    scenario_setup_ready: str = "0/0"
    tool_contract: str = "0/0"
    action_behavior: str = "0/0"
    reset_equivalence: CheckStatus = CheckStatus.NOT_RUN
    world_isolation: CheckStatus = CheckStatus.NOT_RUN
    # Whether the judge answered one short request during the check; recorded only when the
    # environment has a judged sub-goal.
    judge_reachable: CheckStatus | None = None
    # Recorded only for a world whose data the agent keeps in its own state, where code-checked scenarios are left
    # out (`adopted_state`): how many the suite held, how many were left out and how many were validated, with a
    # notice for each one left out.
    scenarios_total: int | None = Field(default=None, ge=0)
    scenarios_excluded: int | None = Field(default=None, ge=0)
    scenarios_validated: int | None = Field(default=None, ge=0)
    notices: tuple[CertificationNotice, ...] = ()

    @property
    def records_chat_ingress(self) -> bool:
        """False for a certificate made before chat readiness was certified."""
        return "chat_ingress" in self.model_fields_set

    @model_serializer(mode="wrap")
    def _without_unrecorded_chat_ingress(self, handler: Any) -> Any:
        # Keeps such a certificate's fingerprint and format when it is read and reissued.
        data = handler(self)
        if not self.records_chat_ingress and isinstance(data, dict):
            data.pop("chat_ingress", None)
        if self.judge_reachable is None and isinstance(data, dict):
            data.pop("judge_reachable", None)
        if isinstance(data, dict):
            # Every other world keeps its certificate's fingerprint and format.
            for name in ("scenarios_total", "scenarios_excluded", "scenarios_validated"):
                if getattr(self, name) is None:
                    data.pop(name, None)
            if not self.notices:
                data.pop("notices", None)
        return data


class RuntimeValidationEvidence(BaseModel):
    """Facts captured by the disposable runtime before it is torn down.

    This is deliberately separate from the final certificate: the runtime can prove what it
    exercised, while the repair controller owns the terminal decision and complete history.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_digest: str
    source_schema_hash: str
    world_ir_hash: str
    compiler_version: str = Field(min_length=1)
    bundle_digest: str
    contract_hash: str
    scenario_set_hash: str
    checks: CertificationChecks
    limitations: tuple[str, ...] = ()
    # How the runtime ran its processes (`privilege.isolation_mode`) and the door processes' declared OS user; absent
    # in evidence written before they were recorded.
    process_isolation: str | None = None
    door_user: str | None = None


class HarnessCertification(BaseModel):
    """Secret-free proof describing exactly what was and was not validated."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = HARNESS_CERTIFICATION_SCHEMA_VERSION
    status: CertificationStatus
    source: CertificationSource
    authoring: CertificationAuthoring
    compiler: CertificationCompiler
    runtime: CertificationRuntime
    checks: CertificationChecks
    diagnostics: tuple[HarnessDiagnostic, ...] = ()
    repairs: RepairHistory
    limitations: tuple[str, ...] = ()
    fingerprint: str

    @classmethod
    def create(
        cls,
        *,
        status: CertificationStatus,
        source: CertificationSource,
        authoring: CertificationAuthoring,
        compiler: CertificationCompiler,
        runtime: CertificationRuntime,
        checks: CertificationChecks,
        repairs: RepairHistory,
        diagnostics: tuple[HarnessDiagnostic, ...] = (),
        limitations: tuple[str, ...] = (),
    ) -> "HarnessCertification":
        raw: dict[str, Any] = {
            "schema_version": HARNESS_CERTIFICATION_SCHEMA_VERSION,
            "status": status,
            "source": source,
            "authoring": authoring,
            "compiler": compiler,
            "runtime": runtime,
            "checks": checks,
            "diagnostics": tuple(
                sorted(diagnostics, key=lambda item: item.fingerprint)
            ),
            "repairs": repairs,
            "limitations": tuple(sorted(set(limitations))),
        }
        raw["fingerprint"] = _fingerprint(raw)
        return cls.model_validate(raw)

    @model_validator(mode="after")
    def _canonical_and_consistent(self) -> "HarnessCertification":
        if self.schema_version != HARNESS_CERTIFICATION_SCHEMA_VERSION:
            raise ValueError("harness_certification_schema_version_unsupported")
        if self.diagnostics != tuple(
            sorted(self.diagnostics, key=lambda item: item.fingerprint)
        ):
            raise ValueError("harness_certification_diagnostics_not_canonical")
        if self.limitations != tuple(sorted(set(self.limitations))):
            raise ValueError("harness_certification_limitations_not_canonical")
        if self.status is CertificationStatus.CERTIFIED and self.diagnostics:
            raise ValueError("certified_harness_has_blocking_diagnostics")
        expected = _fingerprint(self.model_dump(mode="python", exclude={"fingerprint"}))
        if self.fingerprint != expected:
            raise ValueError("harness_certification_fingerprint_mismatch")
        return self


class CertificationGateError(RuntimeError):
    """A generic execution candidate is missing or does not match its proof."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def requires_chat_ingress(job, bundle_dir: Path) -> bool:
    from .contract import AgentContract
    from .job import ProviderExecutionMode, SourceKind

    if (
        job.source.kind is SourceKind.PROVIDER
        and job.agent.mode is ProviderExecutionMode.CONNECT_ONLY
    ):
        return False
    try:
        contract = AgentContract.model_validate_json(
            (bundle_dir / "contract.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise CertificationGateError(
            "certification_invalid", "certified contract is unavailable"
        ) from exc
    return contract.modality != "voice"


def verify_runtime_certification(
    path: Path,
    *,
    bundle_digest: str,
    source_digest: str,
    chat_ingress_required: bool = True,
) -> HarnessCertification:
    """Fail closed unless a tamper-evident certificate matches the execution bundle."""

    if not path.is_file() or path.is_symlink():
        raise CertificationGateError(
            "certification_missing",
            "generic runtime certification was not supplied to the execution sandbox",
        )
    try:
        certificate = HarnessCertification.model_validate_json(
            path.read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise CertificationGateError(
            "certification_invalid", "generic runtime certification is invalid"
        ) from exc
    if certificate.status is not CertificationStatus.CERTIFIED:
        raise CertificationGateError(
            "certification_incomplete", "generic runtime candidate was not certified"
        )
    if certificate.compiler.bundle_digest != bundle_digest:
        raise CertificationGateError(
            "certification_mismatch",
            "certification bundle digest does not match the execution bundle",
        )
    if certificate.source.digest != source_digest:
        raise CertificationGateError(
            "certification_mismatch",
            "certification source digest does not match the execution source",
        )
    # Every Level 1-3 prerequisite is fail-closed.  A validator may record PASSED for a
    # capability that is vacuously satisfied (for example schema_and_seed on a data-free
    # agent), but it may not dispatch while the check is merely NOT_RUN.
    # A certificate made before chat readiness was certified carries no chat_ingress check;
    # the environments it certified keep running.
    chat_ingress = (
        {"chat_ingress": certificate.checks.chat_ingress}
        if certificate.checks.records_chat_ingress
        else {}
    )
    required = {
        "static": certificate.checks.static,
        "processes": certificate.checks.processes,
        **(chat_ingress if chat_ingress_required else {}),
    }
    required_or_not_applicable = {
        **chat_ingress,
        "schema_and_seed": certificate.checks.schema_and_seed,
        "source_invariants": certificate.checks.source_invariants,
        "reset_equivalence": certificate.checks.reset_equivalence,
        "world_isolation": certificate.checks.world_isolation,
    }
    failed = sorted(
        name for name, value in required.items() if value is not CheckStatus.PASSED
    )
    failed.extend(
        name
        for name, value in required_or_not_applicable.items()
        if value not in {CheckStatus.PASSED, CheckStatus.NOT_APPLICABLE}
    )
    if (
        CheckStatus.NOT_APPLICABLE in required_or_not_applicable.values()
        and not certificate.limitations
    ):
        failed.append("not_applicable_without_limitation")
    for name, ratio in (
        ("scenario_setup_ready", certificate.checks.scenario_setup_ready),
        ("tool_contract", certificate.checks.tool_contract),
        ("action_behavior", certificate.checks.action_behavior),
    ):
        try:
            accepted, total = (int(value) for value in ratio.split("/", 1))
        except (AttributeError, TypeError, ValueError) as exc:
            raise CertificationGateError(
                "certification_invalid", f"{name} is not a valid certification ratio"
            ) from exc
        if accepted != total:
            failed.append(name)
    if failed:
        raise CertificationGateError(
            "certification_incomplete",
            "required certification checks did not pass: " + ", ".join(failed),
        )
    return certificate


def _fingerprint(raw: dict[str, Any]) -> str:
    def jsonable(value: Any) -> Any:
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, tuple):
            return [jsonable(item) for item in value]
        if isinstance(value, dict):
            return {str(key): jsonable(value[key]) for key in sorted(value)}
        return value

    encoded = json.dumps(
        jsonable(raw),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


Artifact = TypeVar("Artifact", bound=BaseModel)


class GenericHarnessArtifactStore:
    """Atomic readers/writers for resumable generic-harness state."""

    SOURCE_MODEL = "source-model.json"
    SOURCE_MODEL_SCHEMA = "source-model.schema.json"
    WORLD_IR = "world-ir.json"
    WORLD_IR_SCHEMA = "world-ir.schema.json"
    REPAIR_HISTORY = "repair-history.json"
    RUNTIME_EVIDENCE = "runtime-evidence.json"
    CERTIFICATION = "certification.json"
    TOOL_CERTIFICATION = "tool-certification.json"
    ACTION_CERTIFICATION = "action-certification.json"

    def __init__(self, root: Path) -> None:
        self.root = root

    def _write(self, name: str, value: BaseModel) -> Path:
        return self._write_json(name, value.model_dump(mode="json"))

    def _write_json(self, name: str, value: object) -> Path:
        """Atomically persist a non-secret canonical JSON artifact."""

        self.root.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{name}.", dir=self.root)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(
                    value,
                    handle,
                    sort_keys=True,
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.root / name)
        finally:
            temporary.unlink(missing_ok=True)
        return self.root / name

    def _read(self, name: str, model: type[Artifact]) -> Artifact:
        path = self.root / name
        if path.is_symlink():
            raise ValueError("generic_harness_artifact_symlink_forbidden")
        return model.model_validate_json(path.read_text(encoding="utf-8"))

    def write_source_model(self, value: SourceModel) -> Path:
        return self._write(self.SOURCE_MODEL, value)

    def write_contract_schemas(self) -> tuple[Path, Path]:
        """Publish the versioned semantic contracts beside authored artifacts."""

        return (
            self._write_json(self.SOURCE_MODEL_SCHEMA, SourceModel.model_json_schema()),
            self._write_json(self.WORLD_IR_SCHEMA, WorldIR.model_json_schema()),
        )

    def read_source_model(self) -> SourceModel:
        return self._read(self.SOURCE_MODEL, SourceModel)

    def write_action_certification(self, value: ActionCertificationReport) -> Path:
        return self._write(self.ACTION_CERTIFICATION, value)

    def read_action_certification(self) -> ActionCertificationReport:
        return self._read(self.ACTION_CERTIFICATION, ActionCertificationReport)

    def write_repair_patch(self, value: WorldIRRepairPatch, *, sequence: int) -> Path:
        if sequence < 1:
            raise ValueError("repair_patch_sequence_invalid")
        return self._write(f"repair-patch-{sequence:04d}.json", value)

    def write_scenario_repair(
        self, value: ScenarioRepairReceipt, *, sequence: int
    ) -> Path:
        if sequence < 1:
            raise ValueError("scenario_repair_sequence_invalid")
        return self._write(f"scenario-repair-{sequence:04d}.json", value)

    def write_world_ir(self, value: WorldIR) -> Path:
        return self._write(self.WORLD_IR, value)

    def read_world_ir(self) -> WorldIR:
        return self._read(self.WORLD_IR, WorldIR)

    def write_repair_history(self, value: RepairHistory) -> Path:
        return self._write(self.REPAIR_HISTORY, value)

    def read_repair_history(self) -> RepairHistory:
        return self._read(self.REPAIR_HISTORY, RepairHistory)

    def write_runtime_evidence(self, value: RuntimeValidationEvidence) -> Path:
        return self._write(self.RUNTIME_EVIDENCE, value)

    def read_runtime_evidence(self) -> RuntimeValidationEvidence:
        return self._read(self.RUNTIME_EVIDENCE, RuntimeValidationEvidence)

    def write_certification(self, value: HarnessCertification) -> Path:
        return self._write(self.CERTIFICATION, value)

    def read_certification(self) -> HarnessCertification:
        return self._read(self.CERTIFICATION, HarnessCertification)

    def write_tool_certification(self, value: ToolCertificationReport) -> Path:
        return self._write(self.TOOL_CERTIFICATION, value)

    def read_tool_certification(self) -> ToolCertificationReport:
        return self._read(self.TOOL_CERTIFICATION, ToolCertificationReport)


__all__ = [
    "HARNESS_CERTIFICATION_SCHEMA_VERSION",
    "CertificationAuthoring",
    "CertificationChecks",
    "CertificationGateError",
    "CertificationCompiler",
    "CertificationRuntime",
    "CertificationSource",
    "CertificationStatus",
    "CheckStatus",
    "GenericHarnessArtifactStore",
    "HarnessCertification",
    "RuntimeValidationEvidence",
    "verify_runtime_certification",
]
