"""Strict Pydantic v2 models and validation helpers for container image worlds."""

from __future__ import annotations

import base64
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, get_args

from pydantic import (
    Field,
    PrivateAttr,
    field_serializer,
    field_validator,
    model_validator,
)

from ..releases import (
    ToolDefinition,
    _SLUG_PATTERN,
    _Strict,
)
from ..source_model import (
    CheckConstraint,
    ForeignKey,
    LogicalType,
    SourceAction,
    SourceColumn,
    SourceModel,
    SourceTable,
)

# --- stages, not-read guarantees & errors --------------------------------------------------------

InspectionStageId = Literal[
    "resolve_digest",
    "verify_access",
    "detect_runtime",
    "inspect_schema",
]
InspectionStageStatus = Literal["pending", "running", "done", "failed"]

INSPECTION_STAGE_DEFS: tuple[tuple[InspectionStageId, str], ...] = (
    ("resolve_digest", "Resolve pinned digest"),
    ("verify_access", "Verify registry access"),
    ("detect_runtime", "Detect supported runtime"),
    ("inspect_schema", "Read schema, tools & personal data"),
)


class InspectionStage(_Strict):
    id: InspectionStageId
    label: str = Field(min_length=1)
    status: InspectionStageStatus = "pending"
    detail: str = ""


class NotReadItem(_Strict):
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    detail: str = Field(min_length=1)


class ProbeErrorItem(_Strict):
    """Structured error returned from the in-container introspection script."""

    code: str = Field(min_length=1)
    stage: InspectionStageId = "inspect_schema"
    detail: str = Field(min_length=1)


class ContainerResourceLimits(_Strict):
    """Resource and timeout limits for an isolated container inspection run."""

    memory_mb: int = Field(ge=64)
    cpus: float = Field(gt=0)
    pids_limit: int = Field(ge=32)
    timeout_seconds: float = Field(gt=0)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def build_completed_stages(
    details: Mapping[str, str] | None = None,
) -> list[InspectionStage]:
    notes = details or {}
    return [
        InspectionStage(
            id=stage_id,
            label=label,
            status="done",
            detail=notes.get(stage_id, ""),
        )
        for stage_id, label in INSPECTION_STAGE_DEFS
    ]


def build_failed_stages(
    failed_stage: InspectionStageId,
    detail: str = "",
    done_details: Mapping[str, str] | None = None,
) -> list[InspectionStage]:
    notes = done_details or {}
    stages: list[InspectionStage] = []
    reached_failed = False
    for stage_id, label in INSPECTION_STAGE_DEFS:
        if stage_id == failed_stage:
            stages.append(
                InspectionStage(
                    id=stage_id,
                    label=label,
                    status="failed",
                    detail=detail,
                )
            )
            reached_failed = True
        elif not reached_failed:
            stages.append(
                InspectionStage(
                    id=stage_id,
                    label=label,
                    status="done",
                    detail=notes.get(stage_id, ""),
                )
            )
        else:
            stages.append(
                InspectionStage(
                    id=stage_id,
                    label=label,
                    status="pending",
                    detail="",
                )
            )
    return stages


def default_not_read_items() -> list[NotReadItem]:
    return [
        NotReadItem(
            id="raw_rows",
            label="Table row values",
            detail="Rows are counted for scale, never read, sampled, or stored.",
        ),
        NotReadItem(
            id="secrets",
            label="Runtime secrets & environment variables",
            detail=(
                "Inspection runs in a sealed cloud sandbox with no secrets injected "
                "and no host environment forwarded."
            ),
        ),
        NotReadItem(
            id="network",
            label="Live external services & network traffic",
            detail=(
                "The image is never started; its files are copied out and read "
                "in a sealed sandbox."
            ),
        ),
        NotReadItem(
            id="db_internals",
            label="Database triggers, stored procedures & unindexed constraints",
            detail=(
                "Only declared tables, columns, primary/foreign keys, and basic CHECK/ENUM "
                "constraints are inspected; triggers, stored procedures, and implicit constraints "
                "are not covered."
            ),
        ),
        NotReadItem(
            id="runtime_routes",
            label="Dynamic runtime routes, auth middleware & hidden business logic",
            detail=(
                "Only declared OpenAPI/MCP tool schemas are read; dynamic routes, auth middleware "
                "outside the spec, and unexposed application side effects are not covered by this review."
            ),
        ),
    ]


class ContainerImageError(RuntimeError):
    """A container image inspection, proving, or sealing contract failure."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        retryable: bool = False,
        failed_stage: str | None = None,
        stages: Sequence[InspectionStage] = (),
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.retryable = retryable
        self.failed_stage = failed_stage
        self.stages = list(stages)


AUTO_RUNTIME = "auto"


class ContainerRuntime(str, Enum):
    POSTGRES_REST = "postgres_rest"
    POSTGRES_MCP = "postgres_mcp"
    MYSQL_REST = "mysql_rest"
    MYSQL_MCP = "mysql_mcp"
    SQLITE_REST = "sqlite_rest"
    SQLITE_MCP = "sqlite_mcp"

    @property
    def source_engine(self) -> str:
        if self in (ContainerRuntime.POSTGRES_REST, ContainerRuntime.POSTGRES_MCP):
            return "postgres"
        if self in (ContainerRuntime.MYSQL_REST, ContainerRuntime.MYSQL_MCP):
            return "mysql"
        return "sqlite"

    @property
    def surface(self) -> Literal["rest", "mcp"]:
        if self in (
            ContainerRuntime.POSTGRES_REST,
            ContainerRuntime.MYSQL_REST,
            ContainerRuntime.SQLITE_REST,
        ):
            return "rest"
        return "mcp"


SUPPORTED_RUNTIMES_TEXT = ", ".join(r.value for r in ContainerRuntime)

ProbeSource = Literal["docker", "oci_registry", "fixture"]
TRUSTED_PROBE_SOURCES: frozenset[str] = frozenset({"docker", "oci_registry"})
ContainerImagePurpose = Literal["world", "agent"]
AgentContractProtocol = Literal[
    "http_multipart",
    "http_json",
    "http_alk_invoke",
    "cli_subprocess",
]
AgentInputModality = Literal[
    "ocr_document",
    "speech_asr",
    "multimodal_vqa",
    "procedural_sim",
    "text",
]
ArtifactOrigin = Literal["image", "supplied"]
ArtifactSourceKey = Literal["tables", "tools"]
PersonalDataAction = Literal["replace_with_generated_data", "drop_column"]


def default_artifact_sources() -> dict[ArtifactSourceKey, ArtifactOrigin]:
    return {"tables": "image", "tools": "image"}

ProofCheckName = Literal[
    "starts_from_pinned_image",
    "resets_to_same_state_twice",
    "reference_solution_passes",
    "wrong_answer_fails",
]

REQUIRED_PROOF_CHECKS: frozenset[str] = frozenset(get_args(ProofCheckName))

# --- ephemeral private registry credentials ------------------------------------------------------


class RegistryAuth(_Strict):
    """Ephemeral read-only private registry credentials; never logged or persisted."""

    username: str = ""
    token: str = Field(min_length=1, repr=False)

    @field_validator("username", "token")
    @classmethod
    def _reject_control_chars(cls, value: str) -> str:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError(
                "registry credential contains disallowed control characters"
            )
        return value

    @field_serializer("token")
    def _redact_token(self, _value: str) -> str:
        return "***"

    def __repr__(self) -> str:
        return f"RegistryAuth(username={self.username!r}, token='***')"

    def __str__(self) -> str:
        return self.__repr__()

    def docker_auth_b64(self) -> str:
        raw = f"{self.username}:{self.token}".encode("utf-8")
        return base64.b64encode(raw).decode("ascii")


# --- validation patterns -------------------------------------------------------------------------

SQL_IDENT_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"
_SHELL_META_RE = re.compile(r"[;&|`$()<>\"'\\!*?\[\]{}~#\s\x00-\x1f\x7f]")
_PINNED_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_OCI_NAME_RE = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?$"
)
_SLUG_RE = re.compile(_SLUG_PATTERN)
_EXAMPLE_KEYS = frozenset({"example", "examples"})


def validate_runtime(runtime: str | ContainerRuntime) -> ContainerRuntime:
    """Validate that ``runtime`` is a concrete supported container world runtime."""
    if isinstance(runtime, ContainerRuntime):
        return runtime
    if not isinstance(runtime, str):
        detail = (
            f"unsupported runtime {runtime!r}; supported: {SUPPORTED_RUNTIMES_TEXT}"
        )
        raise ContainerImageError(
            "runtime_unsupported",
            detail,
            failed_stage="detect_runtime",
            stages=build_failed_stages("detect_runtime", detail),
        )
    try:
        return ContainerRuntime(runtime.strip())
    except ValueError:
        detail = (
            f"unsupported runtime {runtime!r}; supported: {SUPPORTED_RUNTIMES_TEXT}"
        )
        raise ContainerImageError(
            "runtime_unsupported",
            detail,
            failed_stage="detect_runtime",
            stages=build_failed_stages("detect_runtime", detail),
        ) from None


def validate_inspect_runtime(
    runtime: str | ContainerRuntime,
) -> ContainerRuntime | None:
    """Validate an inspection runtime request, returning ``None`` for ``'auto'``."""
    if isinstance(runtime, str) and runtime.strip() == AUTO_RUNTIME:
        return None
    return validate_runtime(runtime)


def validate_release_name(name: str) -> str:
    """Validate that a sealed environment release name matches ``_SLUG_PATTERN``."""
    if not isinstance(name, str) or not _SLUG_RE.fullmatch(name):
        raise ContainerImageError(
            "container_name_invalid",
            f"release name {name!r} must match {_SLUG_PATTERN}",
        )
    return name


def validate_inspect_image_ref(image_ref: str) -> str:
    """Validate an OCI image reference for inspect, accepting either a pinned digest or a tag."""
    if not isinstance(image_ref, str) or not image_ref:
        detail = "image reference must be a non-empty string"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    if image_ref.startswith("-") or _SHELL_META_RE.search(image_ref):
        detail = "image reference contains disallowed whitespace, leading flag, or shell metacharacters"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    if ".." in image_ref or "//" in image_ref:
        detail = "image reference contains disallowed path sequence"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    if "@" in image_ref:
        return validate_pinned_image_ref(image_ref)
    if not _OCI_NAME_RE.fullmatch(image_ref):
        detail = f"invalid image reference {image_ref!r}"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    return image_ref


def validate_pinned_image_ref(image_ref: str) -> str:
    """Enforce a pinned OCI image ref ``<registry/repo>@sha256:<64 lowercase hex>``."""
    if not isinstance(image_ref, str) or not image_ref:
        detail = "image reference must be a non-empty string"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    if image_ref.startswith("-") or _SHELL_META_RE.search(image_ref):
        detail = "image reference contains disallowed whitespace, leading flag, or shell metacharacters"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    if ".." in image_ref or "//" in image_ref:
        detail = "image reference contains disallowed path sequence"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    if "@" not in image_ref:
        if _OCI_NAME_RE.fullmatch(image_ref):
            detail = (
                f"image reference {image_ref!r} must be pinned with "
                "@sha256:<64 lowercase hex chars>"
            )
            raise ContainerImageError(
                "image_ref_unpinned",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            )
        detail = f"invalid image reference {image_ref!r}"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )

    parts = image_ref.split("@")
    if len(parts) != 2:
        detail = f"image reference must contain exactly one '@': {image_ref!r}"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    name_part, digest_part = parts
    if not name_part or not _OCI_NAME_RE.fullmatch(name_part):
        detail = f"invalid image repository name in {image_ref!r}"
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    if not _PINNED_DIGEST_RE.fullmatch(digest_part):
        detail = (
            f"image digest must match sha256:<64 lowercase hex chars>: {digest_part!r}"
        )
        raise ContainerImageError(
            "image_ref_invalid",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    return image_ref


_MAX_STRIP_DEPTH = 64


def strip_example_values(value: Any, *, _depth: int = 0) -> Any:
    """Recursively remove ``example``/``examples`` keys so sample row values never persist."""
    if _depth > _MAX_STRIP_DEPTH:
        raise ValueError(
            f"nested specification exceeds maximum depth of {_MAX_STRIP_DEPTH}"
        )
    if isinstance(value, dict):
        return {
            key: strip_example_values(item, _depth=_depth + 1)
            for key, item in value.items()
            if key not in _EXAMPLE_KEYS
        }
    if isinstance(value, list):
        return [strip_example_values(item, _depth=_depth + 1) for item in value]
    return value


# --- strict inspection & proof models ------------------------------------------------------------


class PersonalDataColumn(_Strict):
    table: str = Field(pattern=SQL_IDENT_PATTERN)
    column: str = Field(pattern=SQL_IDENT_PATTERN)
    kind: str = Field(min_length=1)
    action: PersonalDataAction = "replace_with_generated_data"


class AgentContractCandidate(_Strict):
    """Detected invocation contract candidate for an agent container image."""

    protocol: AgentContractProtocol
    method: str = "POST"
    path: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    field_name: str | None = None
    content_type: str | None = None
    detected_input_modality: str | None = None
    command: list[str] = Field(default_factory=list)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)


class AgentStartupProbeResult(_Strict):
    """Live boot and readiness proof emitted when starting an agent container image."""

    booted: bool = False
    readiness_passed: bool = False
    verified_digest: str | None = None
    bound_port: int | None = Field(default=None, ge=1, le=65535)
    probe_url: str | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    detail: str = ""


class ImageProbeOutput(_Strict):
    """Metadata returned by an isolated container probe. Never carries raw row values."""

    tables: list[SourceTable] = Field(default_factory=list)
    table_row_counts: dict[str, int] = Field(default_factory=dict)
    schema_sql: str = ""
    tools: list[ToolDefinition] = Field(default_factory=list)
    actions: list[SourceAction] = Field(default_factory=list)
    openapi_spec: dict[str, Any] | None = None
    mcp_tools: list[dict[str, Any]] | None = None
    declared_runtime: str | None = None
    detected_engine: Literal["sqlite", "postgres", "mysql", "sql"] | None = None
    detected_schema_source: str | None = None
    detected_openapi_source: str | None = None
    detected_mcp_source: str | None = None
    probe_source: ProbeSource = "fixture"
    resolved_image_digest: str | None = None
    image_config: dict[str, Any] | None = None
    runtime_info: dict[str, Any] | None = None
    exported_files: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    error_items: list[ProbeErrorItem] = Field(default_factory=list)

    @field_validator("openapi_spec", "mcp_tools")
    @classmethod
    def _strip_spec_examples(cls, value: Any) -> Any:
        return None if value is None else strip_example_values(value)

    @field_validator("table_row_counts")
    @classmethod
    def _non_negative_counts(cls, value: dict[str, int]) -> dict[str, int]:
        for tbl, count in value.items():
            if count < 0:
                raise ValueError(f"negative row count for table {tbl!r}")
        return value


class ContainerImageInspection(_Strict):
    """Canonical container image inspection backed by ``SourceModel`` and ``ToolDefinition``."""

    image_ref: str
    runtime: ContainerRuntime
    probe_source: ProbeSource = "fixture"
    resolved_image_digest: str | None = None
    source_model: SourceModel
    table_row_counts: dict[str, int] = Field(default_factory=dict)
    tool_definitions: list[ToolDefinition] = Field(default_factory=list)
    personal_data: list[PersonalDataColumn] = Field(default_factory=list)
    schema_sql: str = ""
    stages: list[InspectionStage] = Field(default_factory=build_completed_stages)
    not_read: list[NotReadItem] = Field(default_factory=default_not_read_items)
    artifact_sources: dict[ArtifactSourceKey, ArtifactOrigin] = Field(
        default_factory=default_artifact_sources
    )
    purpose: ContainerImagePurpose = "world"
    agent_contract_candidates: list[AgentContractCandidate] = Field(
        default_factory=list
    )
    inspected_at: str = Field(default_factory=_utc_now_iso)

    # Non-serializable in-process attestation set only by ``inspect_container_image``
    # after a real Docker or OCI registry probe succeeds. Deserialized JSON payloads leave
    # this None so callers cannot spoof a trusted ``probe_source`` without live digest
    # re-verification.
    _verified_docker_digest: str | None = PrivateAttr(default=None)

    @field_validator("artifact_sources")
    @classmethod
    def _normalize_artifact_sources(
        cls, value: Mapping[str, str]
    ) -> dict[ArtifactSourceKey, ArtifactOrigin]:
        normalized: dict[ArtifactSourceKey, ArtifactOrigin] = {
            "tables": "image",
            "tools": "image",
        }
        for key in ("tables", "tools"):
            raw = value.get(key)
            if raw in ("image", "supplied"):
                normalized[key] = raw
        return normalized

    @field_validator("image_ref")
    @classmethod
    def _check_pinned_ref(cls, value: str) -> str:
        return validate_pinned_image_ref(value)

    @field_validator("table_row_counts")
    @classmethod
    def _non_negative_counts(cls, value: dict[str, int]) -> dict[str, int]:
        for tbl, count in value.items():
            if count < 0:
                raise ValueError(f"negative row count for table {tbl!r}")
        return value

    def mark_docker_verified(self, resolved_digest: str) -> None:
        self._verified_docker_digest = resolved_digest

    @property
    def is_docker_verified_in_process(self) -> bool:
        return (
            self.probe_source in TRUSTED_PROBE_SOURCES
            and bool(self.resolved_image_digest)
            and self._verified_docker_digest == self.resolved_image_digest
        )


class ProofCheck(_Strict):
    name: ProofCheckName
    passed: bool
    detail: str = ""


class ContainerProofReport(_Strict):
    image_ref: str
    runtime: ContainerRuntime
    probe_source: ProbeSource = "fixture"
    checks: list[ProofCheck]
    all_passed: bool = False
    baseline_state_digest: str = ""
    reset_state_digests: list[str] = Field(default_factory=list)

    @field_validator("image_ref")
    @classmethod
    def _check_pinned_ref(cls, value: str) -> str:
        return validate_pinned_image_ref(value)

    @model_validator(mode="after")
    def _compute_all_passed(self) -> ContainerProofReport:
        names = [check.name for check in self.checks]
        if len(names) != len(set(names)):
            raise ValueError("duplicate proof check names")
        computed = set(names) == REQUIRED_PROOF_CHECKS and all(
            check.passed for check in self.checks
        )
        if "all_passed" in self.model_fields_set and self.all_passed != computed:
            raise ValueError("all_passed does not match proof checks")
        object.__setattr__(self, "all_passed", computed)
        return self


__all__ = [
    "AUTO_RUNTIME",
    "AgentContractCandidate",
    "AgentContractProtocol",
    "AgentInputModality",
    "AgentStartupProbeResult",
    "ArtifactOrigin",
    "ArtifactSourceKey",
    "CheckConstraint",
    "ContainerImageError",
    "ContainerImageInspection",
    "ContainerImagePurpose",
    "ContainerProofReport",
    "ContainerResourceLimits",
    "ContainerRuntime",
    "ForeignKey",
    "ImageProbeOutput",
    "INSPECTION_STAGE_DEFS",
    "InspectionStage",
    "InspectionStageId",
    "InspectionStageStatus",
    "LogicalType",
    "NotReadItem",
    "PersonalDataAction",
    "PersonalDataColumn",
    "ProbeErrorItem",
    "ProbeSource",
    "ProofCheck",
    "ProofCheckName",
    "REQUIRED_PROOF_CHECKS",
    "RegistryAuth",
    "SQL_IDENT_PATTERN",
    "SUPPORTED_RUNTIMES_TEXT",
    "SourceAction",
    "SourceColumn",
    "SourceModel",
    "SourceTable",
    "TRUSTED_PROBE_SOURCES",
    "ToolDefinition",
    "build_completed_stages",
    "build_failed_stages",
    "default_artifact_sources",
    "default_not_read_items",
    "strip_example_values",
    "validate_inspect_image_ref",
    "validate_inspect_runtime",
    "validate_pinned_image_ref",
    "validate_release_name",
    "validate_runtime",
]
