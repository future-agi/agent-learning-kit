"""Strict Pydantic v2 models and validation helpers for container image worlds."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Literal, get_args

from pydantic import Field, JsonValue, field_validator, model_validator

from ..releases import (
    ToolDefinition,
    _SLUG_PATTERN,
    _Strict,
    _TOOL_NAME_PATTERN,
)

# --- errors & runtimes ---------------------------------------------------------------------------


class ContainerImageError(RuntimeError):
    """A container image inspection, proving, or sealing contract failure."""

    def __init__(self, code: str, detail: str, *, retryable: bool = False) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.retryable = retryable


class ContainerRuntime(str, Enum):
    SQLITE_MCP = "sqlite_mcp"


ProbeSource = Literal["docker", "fixture"]

ProofCheckName = Literal[
    "starts_from_pinned_image",
    "resets_to_same_state_twice",
    "reference_solution_passes",
    "wrong_answer_fails",
]

REQUIRED_PROOF_CHECKS: frozenset[str] = frozenset(get_args(ProofCheckName))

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
    """Validate that ``runtime`` is a supported container world runtime."""
    if isinstance(runtime, ContainerRuntime):
        return runtime
    if not isinstance(runtime, str):
        raise ContainerImageError(
            "runtime_unsupported",
            f"unsupported runtime {runtime!r}; supported: {', '.join(r.value for r in ContainerRuntime)}",
        )
    try:
        return ContainerRuntime(runtime.strip())
    except ValueError:
        raise ContainerImageError(
            "runtime_unsupported",
            f"unsupported runtime {runtime!r}; supported: {', '.join(r.value for r in ContainerRuntime)}",
        ) from None


def validate_release_name(name: str) -> str:
    """Validate that a sealed environment release name matches ``_SLUG_PATTERN``."""
    if not isinstance(name, str) or not _SLUG_RE.fullmatch(name):
        raise ContainerImageError(
            "container_name_invalid",
            f"release name {name!r} must match {_SLUG_PATTERN}",
        )
    return name


def validate_pinned_image_ref(image_ref: str) -> str:
    """Enforce a pinned OCI image ref ``<registry/repo>@sha256:<64 lowercase hex>``."""
    if not isinstance(image_ref, str) or not image_ref:
        raise ContainerImageError(
            "image_ref_invalid", "image reference must be a non-empty string"
        )
    if image_ref.startswith("-") or _SHELL_META_RE.search(image_ref):
        raise ContainerImageError(
            "image_ref_invalid",
            "image reference contains disallowed whitespace, leading flag, or shell metacharacters",
        )
    if ".." in image_ref or "//" in image_ref:
        raise ContainerImageError(
            "image_ref_invalid", "image reference contains disallowed path sequence"
        )
    if "@" not in image_ref:
        if _OCI_NAME_RE.fullmatch(image_ref):
            raise ContainerImageError(
                "image_ref_unpinned",
                f"image reference {image_ref!r} must be pinned with @sha256:<64 lowercase hex chars>",
            )
        raise ContainerImageError(
            "image_ref_invalid", f"invalid image reference {image_ref!r}"
        )

    parts = image_ref.split("@")
    if len(parts) != 2:
        raise ContainerImageError(
            "image_ref_invalid",
            f"image reference must contain exactly one '@': {image_ref!r}",
        )
    name_part, digest_part = parts
    if not name_part or not _OCI_NAME_RE.fullmatch(name_part):
        raise ContainerImageError(
            "image_ref_invalid", f"invalid image repository name in {image_ref!r}"
        )
    if not _PINNED_DIGEST_RE.fullmatch(digest_part):
        raise ContainerImageError(
            "image_ref_invalid",
            f"image digest must match sha256:<64 lowercase hex chars>: {digest_part!r}",
        )
    return image_ref


def strip_example_values(value: Any) -> Any:
    """Recursively remove ``example``/``examples`` keys so sample row values never persist."""
    if isinstance(value, dict):
        return {
            key: strip_example_values(item)
            for key, item in value.items()
            if key not in _EXAMPLE_KEYS
        }
    if isinstance(value, list):
        return [strip_example_values(item) for item in value]
    return value


# --- strict models -------------------------------------------------------------------------------


class ColumnInfo(_Strict):
    name: str = Field(pattern=SQL_IDENT_PATTERN)
    type: str = "TEXT"
    nullable: bool = True
    primary_key: bool = False
    default: str | None = None


class TableInfo(_Strict):
    name: str = Field(pattern=SQL_IDENT_PATTERN)
    columns: list[ColumnInfo] = Field(default_factory=list)
    row_count: int = Field(default=0, ge=0)

    @property
    def column_count(self) -> int:
        return len(self.columns)


class RelationshipInfo(_Strict):
    from_table: str = Field(pattern=SQL_IDENT_PATTERN)
    from_column: str = Field(pattern=SQL_IDENT_PATTERN)
    to_table: str = Field(pattern=SQL_IDENT_PATTERN)
    to_column: str = Field(pattern=SQL_IDENT_PATTERN)


class DiscoveredTool(_Strict):
    name: str = Field(pattern=_TOOL_NAME_PATTERN)
    label: str = Field(min_length=1)
    description: str = Field(min_length=1)
    parameters: dict[str, JsonValue]
    mutates_state: bool
    source: Literal["openapi", "mcp", "inferred"] = "openapi"

    @field_validator("parameters")
    @classmethod
    def _validate_parameters(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        cleaned = strip_example_values(value)
        validated = ToolDefinition(
            name="probe",
            description="probe",
            parameters=cleaned,
            mutates_state=False,
        )
        return validated.parameters

    def to_tool_definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            parameters=self.parameters,
            mutates_state=self.mutates_state,
        )


class PersonalDataColumn(_Strict):
    table: str = Field(pattern=SQL_IDENT_PATTERN)
    column: str = Field(pattern=SQL_IDENT_PATTERN)
    kind: str = Field(min_length=1)
    action: Literal["replace_with_generated_data"] = "replace_with_generated_data"


class ImageProbeOutput(_Strict):
    """Metadata returned by an isolated container probe. Never carries raw row values."""

    tables: list[TableInfo] = Field(default_factory=list)
    relationships: list[RelationshipInfo] = Field(default_factory=list)
    schema_sql: str = ""
    tools: list[DiscoveredTool] = Field(default_factory=list)
    openapi_spec: dict[str, Any] | None = None
    mcp_tools: list[dict[str, Any]] | None = None
    probe_source: ProbeSource = "fixture"
    resolved_image_digest: str | None = None
    errors: list[str] = Field(default_factory=list)

    @field_validator("openapi_spec", "mcp_tools")
    @classmethod
    def _strip_spec_examples(cls, value: Any) -> Any:
        return None if value is None else strip_example_values(value)


class ContainerImageInspection(_Strict):
    image_ref: str
    runtime: ContainerRuntime
    probe_source: ProbeSource = "fixture"
    resolved_image_digest: str | None = None
    tables: list[TableInfo] = Field(default_factory=list)
    tools: list[DiscoveredTool] = Field(default_factory=list)
    personal_data: list[PersonalDataColumn] = Field(default_factory=list)
    relationships: list[RelationshipInfo] = Field(default_factory=list)
    schema_sql: str = ""

    @field_validator("image_ref")
    @classmethod
    def _check_pinned_ref(cls, value: str) -> str:
        return validate_pinned_image_ref(value)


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
