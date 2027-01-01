"""Typed, secret-safe diagnostics for harness validation and repair.

Diagnostics are deliberately separate from exception text.  A stable code and fingerprint let
the repair controller recognize repeated failures, while the redacted message and evidence
references are safe to persist or send to the platform.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Iterable
from urllib.parse import parse_qs, urlencode

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .job import FailureDomain, HarnessStage
from .outbound import redact_outbound_text

HARNESS_DIAGNOSTIC_SCHEMA_VERSION = "futureagi.harness-diagnostic.v1"
FAILURE_RULE_STATUS_PATH_EVIDENCE_REF = "contract://runtime.interface.failure_rule.status_path"
_UNFILLABLE_CALLABLE_REF_PREFIX = "unfillable-callable:"

# Closed patterns indicating local provider selection / missing local credentials (not an upstream outage).
PROVIDER_UNCONFIGURED = re.compile(
    r"no_provider_configured|provider.{0,40}\b(?:not|isn't)\b.{0,20}configured|not connected to any AI provider",
    re.IGNORECASE,
)
PROVIDER_CREDENTIALS_MISSING = re.compile(
    r"Unable to locate credentials|NoCredentialsError",
    re.IGNORECASE,
)

# Proxy error wording that indicates an external upstream failed through ALK's loopback egress proxy.
_PROXY_ERROR_RE = re.compile(
    r"(?:"
    r"proxyerror"
    r"|proxyconnect"
    r"|clienthttpproxyerror"
    r"|clientproxyconnectionerror"
    r"|tunnel\s+connection\s+failed"
    r"|cannot\s+connect\s+to\s+proxy"
    r"|from\s+proxy"
    r"|proxy\s+error"
    r"|http_proxy"
    r"|https_proxy"
    r")",
    re.IGNORECASE,
)

_LOOPBACK_HOST_CORE = (
    r"(?:localhost"
    r"|127\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)"
    r"|0\.0\.0\.0"
    r"|host\.docker\.internal"
    r"|\[::1\]"
    r"|(?<![0-9a-f:])::1(?!:[0-9a-f]*[a-f])"
    r")"
)
_LOOPBACK_TARGET_PATTERN = (
    r"(?P<scheme>https?://)?"
    r"(?<![a-z0-9_.-])"
    + _LOOPBACK_HOST_CORE
    + r"(?:"
    r":(?P<colon_port>\d{1,5})(?=$|[/\s'\"\],)>?&#])"
    r"|['\"]?\s*,\s*port\s+(?P<pg_port>\d{1,5})\b"
    r"|['\"]?\s*,\s*(?P<tuple_port>\d{1,5})\s*\)"
    r"|(?=$|[/\s'\"\],)>?&#])"
    r")"
)
_LOCAL_CONN_ERROR_CORE = (
    r"(?:"
    r"failed\s+to\s+connect"
    r"|unable\s+to\s+connect"
    r"|cannot\s+connect"
    r"|could\s+not\s+connect"
    r"|error\s+connecting"
    r"|connection\s+refused"
    r"|connection\s+reset"
    r"|connecterror"
    r"|connectionerror"
    r"|econnrefused"
    r"|econnreset"
    r"|all\s+connection\s+attempts\s+failed"
    r"|connect\s+call\s+failed"
    r")"
)
_LOCAL_COMPANION_CONN_RE = (
    re.compile(
        _LOCAL_CONN_ERROR_CORE + r"[^\n]{0,120}?" + _LOOPBACK_TARGET_PATTERN,
        re.IGNORECASE,
    ),
    re.compile(
        _LOOPBACK_TARGET_PATTERN + r"[^\n]{0,80}?" + _LOCAL_CONN_ERROR_CORE,
        re.IGNORECASE,
    ),
)


def _extracted_loopback_port(match: re.Match[str]) -> int | None:
    raw = (
        match.group("colon_port")
        or match.group("pg_port")
        or match.group("tuple_port")
    )
    if raw is not None:
        port = int(raw)
        return port if 0 < port <= 65535 else None
    scheme = (match.group("scheme") or "").casefold()
    if scheme == "http://":
        return 80
    if scheme == "https://":
        return 443
    return None


def is_local_companion_connection_error(
    text: str, *, excluded_ports: Iterable[int] = ()
) -> bool:
    """Return True when ``text`` reports a connection failure to an unmanaged loopback companion.

    Excludes proxy failure wording and any loopback port owned by the harness (egress proxy,
    provisioned database/broker, world door, mock API, or the agent itself) so real external
    outages and harness service races remain retryable ``external_service_unavailable``.
    """
    if not text or _PROXY_ERROR_RE.search(text):
        return False
    excluded = frozenset(port for port in excluded_ports if isinstance(port, int) and port > 0)
    for pattern in _LOCAL_COMPANION_CONN_RE:
        for match in pattern.finditer(text):
            port = _extracted_loopback_port(match)
            if port is not None:
                if port in excluded:
                    continue
                return True
            if not excluded:
                return True
    return False


class RepairOwner(str, Enum):
    """Subsystem allowed to act on a diagnostic."""

    COMPILER = "compiler"
    AUTHORING = "authoring"
    INFRASTRUCTURE = "infrastructure"
    SOURCE = "source"
    AGENT = "agent"
    UNSUPPORTED = "unsupported"


class DiagnosticLocation(BaseModel):
    """Non-sensitive structural location extracted from a failing subsystem."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_path: str | None = None
    line: int | None = Field(default=None, ge=1)
    table: str | None = None
    column: str | None = None
    constraint: str | None = None
    datatype: str | None = None
    process: str | None = None
    tool: str | None = None

    @model_validator(mode="after")
    def _source_path_is_portable(self) -> "DiagnosticLocation":
        if self.source_path and (
            self.source_path.startswith("/") or ".." in self.source_path.split("/")
        ):
            raise ValueError("diagnostic_source_path_must_be_relative")
        return self


@dataclass(frozen=True)
class UnfillableCallable:
    """A callable the callback adapter reported it cannot call, and the entrypoint that owns it."""

    entrypoint: str
    name: str
    missing: tuple[str, ...] = ()

    def __str__(self) -> str:
        needs = f" needs {', '.join(self.missing)}" if self.missing else ""
        return f"{self.name} of {self.entrypoint or 'the callable'}{needs}"

    def evidence_ref(self) -> str:
        return _UNFILLABLE_CALLABLE_REF_PREFIX + urlencode(
            {
                "entrypoint": self.entrypoint,
                "callable": self.name,
                "missing": self.missing,
            },
            doseq=True,
        )

    @classmethod
    def from_evidence_ref(cls, reference: str) -> "UnfillableCallable | None":
        if not reference.startswith(_UNFILLABLE_CALLABLE_REF_PREFIX):
            return None
        fields = parse_qs(reference.removeprefix(_UNFILLABLE_CALLABLE_REF_PREFIX))
        if "callable" not in fields:
            return None
        return cls(
            entrypoint=fields.get("entrypoint", [""])[0],
            name=fields["callable"][0],
            missing=tuple(fields.get("missing", ())),
        )


class DiagnosticPolicy(BaseModel):
    """Deterministic default disposition for one diagnostic code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    domain: FailureDomain
    owner: RepairOwner
    retryable: bool = False
    repair_strategy: str | None = None


def normalize_portable_evidence(values: tuple[str, ...]) -> tuple[str, ...]:
    """Validate and deduplicate portable repo-relative evidence paths."""
    normalized = []
    for value in values:
        path = Path(str(value).strip())
        if not str(path) or path.is_absolute() or ".." in path.parts:
            raise ValueError("runtime_repair_evidence_path_must_be_relative")
        normalized.append(path.as_posix())
    return tuple(dict.fromkeys(normalized))


class UnsupportedTargetRefusal(BaseModel):
    """Evidence-backed refusal proving a repository target uses an unsupported ingress or transport."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_paths: tuple[str, ...] = Field(min_length=1, max_length=32)
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("evidence_paths")
    @classmethod
    def _portable_evidence(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return normalize_portable_evidence(values)


_POLICIES = MappingProxyType(
    {
        "host_engine_binary_missing": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
        ),
        "host_python_driver_missing": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
        ),
        "source_invariant_review_empty": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=False,
        ),
        "runtime_spawn_infrastructure_failed": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=True,
        ),
        "schema_type_mismatch": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.COMPILER,
            repair_strategy="recompile_with_discovered_type",
        ),
        "source_model_digest_conflict": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.COMPILER,
            repair_strategy="regenerate_source_model_for_current_source",
        ),
        "source_model_conflict": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.COMPILER,
            repair_strategy="regenerate_source_model_for_current_source",
        ),
        "source_model_fingerprint_mismatch": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.COMPILER,
            repair_strategy="regenerate_world_from_current_source_model",
        ),
        "generated_column_authored": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="leave_generated_column_unset",
        ),
        "value_shape_mismatch": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="author_value_in_declared_shape",
        ),
        # A corrupt generated world-ir.json ends the candidate: nothing regenerates it yet,
        # and authoring would have to parse it to patch it.
        "world_ir_artifact_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.UNSUPPORTED,
        ),
        "unknown_table": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="remove_unverified_table",
        ),
        "unknown_column": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="remove_unverified_column",
        ),
        "required_value_missing": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="request_targeted_data_patch",
        ),
        "explicit_null_not_allowed": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="mark_value_absent_or_author_non_null_value",
        ),
        "source_default_suppressed": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.COMPILER,
            repair_strategy="mark_value_absent",
        ),
        "array_shape_mismatch": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="author_value_in_declared_shape",
        ),
        "enum_value_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="select_source_valid_value",
        ),
        "foreign_key_missing": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="add_source_consistent_related_record",
        ),
        "unique_key_duplicate": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="author_unique_key_value",
        ),
        "constraint_value_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="author_constraint_valid_value",
        ),
        "seed_order_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.COMPILER,
            repair_strategy="reorder_inserts",
        ),
        "generated_setup_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="regenerate_setup_artifact",
        ),
        "generated_storage_declaration_missing": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="inspect_repository_and_declare_storage",
        ),
        # The agent's own call failed on a role the world database never created.
        "agent_postgres_role_missing": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="declare_role_seed_file",
        ),
        "chat_ingress_configuration_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="inspect_repository_and_revise_runtime_plan",
        ),
        "chat_ingress_timeout": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=True,
            repair_strategy="retry_chat_ingress_request",
        ),
        "local_companion_service_unavailable": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=True,
            repair_strategy="retry_or_repair_local_companion_service",
        ),
        "chat_ingress_failed": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.SOURCE,
        ),
        "chat_tool_evidence_unverified": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.SOURCE,
        ),
        "python_version_unsupported": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.SOURCE,
        ),
        "generated_runtime_plan_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="inspect_repository_and_revise_runtime_plan",
        ),
        "world_import_runtime_error": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.COMPILER,
            repair_strategy="inspect_world_import_runtime",
        ),
        "ready_condition_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
            repair_strategy="repair_ready_condition",
        ),
        "process_dependency_timeout": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=True,
            repair_strategy="retry_dependency_startup",
        ),
        "credential_missing": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.SOURCE,
        ),
        "external_service_request_rejected": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.SOURCE,
        ),
        "external_service_unavailable": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=True,
            repair_strategy="retry_external_service_request",
        ),
        "simulator_failed": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=True,
            repair_strategy="retry_simulator_model_request",
        ),
        "egress_blocked": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.SOURCE,
        ),
        "tool_endpoint_unreachable": DiagnosticPolicy(
            domain=FailureDomain.CONNECTIVITY,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=True,
            repair_strategy="repair_tool_wiring",
        ),
        "tool_schema_mismatch": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.SOURCE,
            repair_strategy="reconcile_discovered_contract",
        ),
        "action_probe_failed": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.SOURCE,
        ),
        "agent_tool_argument_invalid": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.AGENT,
        ),
        "unsupported_source_construct": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.UNSUPPORTED,
        ),
        "invalid_source_construct": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.SOURCE,
        ),
        "unsupported_chat_ingress": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.UNSUPPORTED,
            retryable=False,
        ),
        "unsupported_voice_transport": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.UNSUPPORTED,
            retryable=False,
        ),
        # A world whose data the agent holds in its own state has code-checked scenarios no hosted
        # run can grade yet. Nothing about the scenarios or the world data is wrong, so no repair applies.
        "adopted_state_not_hosted": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.UNSUPPORTED,
        ),
        "adopted_state_check_unsupported": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.UNSUPPORTED,
        ),
        "adopted_state_invalid": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.UNSUPPORTED,
        ),
        # Scenario code wrote a collection carried from the agent's own state, which a hosted world holds read-only.
        "adopted_state_write_unsupported": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.UNSUPPORTED,
        ),
        "source_data_invariant_violated": DiagnosticPolicy(
            domain=FailureDomain.ENVIRONMENT,
            owner=RepairOwner.AUTHORING,
        ),
        "cua_endpoint_auth_failed": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.AGENT,
            retryable=False,
        ),
        "cua_endpoint_timeout": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.AGENT,
            retryable=False,
        ),
        "cua_endpoint_protocol_error": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.AGENT,
            retryable=False,
        ),
        "cua_endpoint_unreachable": DiagnosticPolicy(
            domain=FailureDomain.AGENT,
            owner=RepairOwner.AGENT,
            retryable=False,
        ),
        "cua_surface_unavailable": DiagnosticPolicy(
            domain=FailureDomain.INFRASTRUCTURE,
            owner=RepairOwner.INFRASTRUCTURE,
            retryable=False,
        ),
    }
)


def diagnostic_policy(code: str) -> DiagnosticPolicy:
    """Return the closed policy for ``code``; unknown codes must be classified explicitly."""

    try:
        return _POLICIES[code]
    except KeyError as exc:
        raise ValueError(f"unknown_harness_diagnostic_code: {code}") from exc


def _fingerprint_payload(
    *,
    stage: HarnessStage,
    component: str,
    code: str,
    policy: DiagnosticPolicy,
    location: DiagnosticLocation | None,
) -> dict[str, object]:
    return {
        "schema_version": HARNESS_DIAGNOSTIC_SCHEMA_VERSION,
        "stage": stage.value,
        "domain": policy.domain.value,
        "component": component,
        "code": code,
        "owner": policy.owner.value,
        "retryable": policy.retryable,
        "repair_strategy": policy.repair_strategy,
        "location": location.model_dump(mode="json", exclude_none=True)
        if location
        else None,
    }


def _fingerprint(payload: dict[str, object]) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class HarnessDiagnostic(BaseModel):
    """Persistable diagnosis with deterministic ownership and repair semantics."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: str = HARNESS_DIAGNOSTIC_SCHEMA_VERSION
    stage: HarnessStage
    domain: FailureDomain
    component: str = Field(min_length=1)
    code: str = Field(min_length=1)
    owner: RepairOwner
    retryable: bool
    repair_strategy: str | None = None
    location: DiagnosticLocation | None = None
    redacted_message: str = Field(min_length=1)
    evidence_refs: tuple[str, ...] = ()
    fingerprint: str

    @classmethod
    def create(
        cls,
        *,
        stage: HarnessStage,
        component: str,
        code: str,
        message: str,
        location: DiagnosticLocation | None = None,
        evidence_refs: Iterable[str] = (),
        secret_values: Iterable[str] = (),
    ) -> "HarnessDiagnostic":
        """Classify, redact, and fingerprint a raw subsystem failure."""

        policy = diagnostic_policy(code)
        secrets = tuple(secret_values)
        redacted_refs = tuple(
            sorted(
                {
                    redact_outbound_text(reference, secrets)
                    for reference in evidence_refs
                }
            )
        )
        payload = _fingerprint_payload(
            stage=stage,
            component=component,
            code=code,
            policy=policy,
            location=location,
        )
        return cls(
            stage=stage,
            domain=policy.domain,
            component=component,
            code=code,
            owner=policy.owner,
            retryable=policy.retryable,
            repair_strategy=policy.repair_strategy,
            location=location,
            redacted_message=redact_outbound_text(message, secrets),
            evidence_refs=redacted_refs,
            fingerprint=_fingerprint(payload),
        )

    @model_validator(mode="after")
    def _policy_and_fingerprint_are_canonical(self) -> "HarnessDiagnostic":
        if self.schema_version != HARNESS_DIAGNOSTIC_SCHEMA_VERSION:
            raise ValueError("harness_diagnostic_schema_version_unsupported")
        policy = diagnostic_policy(self.code)
        if (
            self.domain,
            self.owner,
            self.retryable,
            self.repair_strategy,
        ) != (
            policy.domain,
            policy.owner,
            policy.retryable,
            policy.repair_strategy,
        ):
            raise ValueError("harness_diagnostic_policy_mismatch")
        expected = _fingerprint(
            _fingerprint_payload(
                stage=self.stage,
                component=self.component,
                code=self.code,
                policy=policy,
                location=self.location,
            )
        )
        if self.fingerprint != expected:
            raise ValueError("harness_diagnostic_fingerprint_mismatch")
        return self


def unfillable_callables(
    diagnostics: Iterable[HarnessDiagnostic],
) -> set[UnfillableCallable]:
    """The unfillable callables the chat probe recorded on these diagnostics."""
    return {
        found
        for item in diagnostics
        if item.component == "chat_ingress"
        for reference in item.evidence_refs
        if (found := UnfillableCallable.from_evidence_ref(reference)) is not None
    }
