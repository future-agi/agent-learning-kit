"""Versioned job and runtime contracts for the complete ALK harness workflow.

These contracts are control-plane neutral.  A local CLI creates the same ``HarnessJob`` as the
platform hosted-job API.  The platform may enqueue it, but only an ALK executor interprets its
stages.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
import ipaddress
import json
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterable, Literal, Protocol
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)

from fi.simulate.runtime.spec import RuntimeIsolation, RuntimeRequirements, SecretRef

from ._cli_harness_plan import resolve_cli_harness_assignment
from .public_material import PublicMaterialAdmission, PublicTestFixtureAdmission
from .github import parse_github_location
from .secrets import process_secret_environment_names

HARNESS_JOB_SCHEMA_VERSION = "futureagi.harness-job.v1"
MAX_HOSTED_SCENARIO_COUNT = 5000
MAX_WEBSITE_EXTRA_ORIGINS = 10
MIN_WEBSITE_MAX_STATES = 5
MAX_WEBSITE_MAX_STATES = 50
MAX_WEBSITE_OPENAPI_BYTES = 1_048_576
_E164_PHONE = re.compile(r"^\+[1-9]\d{6,14}$")
_WEBSITE_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
_BROWSER_CREDENTIAL_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$", re.ASCII)
_PLATFORM_BROWSER_PROVIDER_KEYS: dict[str, frozenset[str]] = {
    "browserbase": frozenset({"ALK_BROWSERBASE_API_KEY", "BROWSERBASE_API_KEY"}),
    "steel": frozenset({"ALK_STEEL_API_KEY", "STEEL_API_KEY"}),
    "anchor": frozenset(
        {"ALK_ANCHOR_API_KEY", "ANCHOR_API_KEY", "ANCHOR_BROWSER_API_KEY"}
    ),
}
_ALL_PLATFORM_BROWSER_PROVIDER_KEYS: frozenset[str] = frozenset().union(
    *_PLATFORM_BROWSER_PROVIDER_KEYS.values()
)


def _has_whitespace_or_control(value: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _check_public_website_host(raw_host: str) -> Literal["ok", "host_invalid", "host_not_public"]:
    if (
        not isinstance(raw_host, str)
        or not raw_host
        or _has_whitespace_or_control(raw_host)
        or any(ch in raw_host for ch in ("/", "@", "*", "?"))
    ):
        return "host_invalid"
    host = raw_host.strip("[]").lower().rstrip(".")
    if not host or len(host) > 253:
        return "host_invalid"
    from .egress_proxy import (
        is_forbidden_host_name,
        is_forbidden_ip,
        is_numeric_ipv4_host,
    )

    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if is_forbidden_ip(host):
            return "host_not_public"
        return "ok"
    if ":" in host:
        return "host_invalid"
    if is_forbidden_host_name(host, include_non_public_suffixes=True):
        return "host_not_public"
    labels = host.split(".")
    if len(labels) < 2:
        return "host_not_public"
    if is_numeric_ipv4_host(host):
        return "host_invalid"
    if not all(_WEBSITE_DNS_LABEL.fullmatch(label) is not None for label in labels):
        return "host_invalid"
    return "ok"


class ExecutionMode(str, Enum):
    LOCAL = "local"
    HOSTED = "hosted"


class SourceKind(str, Enum):
    LOCAL_REPOSITORY = "local_repository"
    GITHUB = "github"
    ARCHIVE = "archive"
    IMAGE = "image"
    REMOTE = "remote"
    PROVIDER = "provider"
    WEBSITE = "website"


class WebsiteSource(BaseModel):
    """Typed website-capture source for URL-to-Gym builds (``source.kind == 'website'``)."""

    model_config = ConfigDict(extra="forbid")

    url: str
    mode: Literal["auto", "replay", "hybrid", "clone"] = "auto"
    auth_secret_alias: str | None = None
    openapi_spec: str | None = None
    extra_origins: list[str] = Field(default_factory=list)
    max_states: int = Field(
        default=MAX_WEBSITE_MAX_STATES,
        ge=MIN_WEBSITE_MAX_STATES,
        le=MAX_WEBSITE_MAX_STATES,
    )
    capture_write_policy: Literal["block", "sandbox_tenant"] = "block"
    authorization_attested: bool = False
    target_is_test_tenant: bool = False

    @field_validator("max_states", mode="before")
    @classmethod
    def _reject_bool_max_states(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("website_max_states_invalid")
        return value

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        if not value or _has_whitespace_or_control(value):
            raise ValueError("website_url_invalid")
        parsed = urlsplit(value)
        if parsed.scheme.lower() != "https":
            raise ValueError("website_url_must_be_https")
        if (
            parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
        ):
            raise ValueError("website_url_userinfo_forbidden")
        try:
            port = parsed.port
        except ValueError:
            raise ValueError("website_url_port_invalid") from None
        if port is not None and not (1 <= port <= 65535):
            raise ValueError("website_url_port_invalid")
        if not parsed.hostname:
            raise ValueError("website_url_host_missing")
        host_status = _check_public_website_host(parsed.hostname)
        if host_status == "host_invalid":
            raise ValueError("website_url_host_invalid")
        if host_status == "host_not_public":
            raise ValueError("website_url_host_not_public")
        return value

    @field_validator("extra_origins")
    @classmethod
    def _validate_extra_origins(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_WEBSITE_EXTRA_ORIGINS:
            raise ValueError("website_extra_origins_too_many")
        for item in value:
            if not item or _has_whitespace_or_control(item):
                raise ValueError("website_extra_origin_invalid")
            if "@" in item:
                raise ValueError("website_extra_origin_userinfo_forbidden")
            if "://" in item:
                parsed = urlsplit(item)
                if parsed.scheme.lower() != "https":
                    raise ValueError("website_extra_origin_must_be_https")
                if (
                    parsed.username is not None
                    or parsed.password is not None
                    or "@" in parsed.netloc
                ):
                    raise ValueError("website_extra_origin_userinfo_forbidden")
                if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
                    raise ValueError("website_extra_origin_invalid")
            else:
                if any(ch in item for ch in ("/", "?", "#")):
                    raise ValueError("website_extra_origin_invalid")
                parsed = urlsplit(f"https://{item}")
            try:
                port = parsed.port
            except ValueError:
                raise ValueError("website_extra_origin_port_invalid") from None
            if port is not None and not (1 <= port <= 65535):
                raise ValueError("website_extra_origin_port_invalid")
            if not parsed.hostname:
                raise ValueError("website_extra_origin_host_missing")
            host_status = _check_public_website_host(parsed.hostname)
            if host_status == "host_invalid":
                raise ValueError("website_extra_origin_host_invalid")
            if host_status == "host_not_public":
                raise ValueError("website_extra_origin_host_not_public")
        return value

    @field_validator("openapi_spec")
    @classmethod
    def _validate_openapi_spec(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value.encode("utf-8")) > MAX_WEBSITE_OPENAPI_BYTES:
            raise ValueError("website_openapi_spec_too_large")
        return value

    @field_validator("auth_secret_alias")
    @classmethod
    def _validate_auth_secret_alias(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        if _has_whitespace_or_control(value):
            raise ValueError("website_auth_secret_alias_invalid")
        return value

    @model_validator(mode="after")
    def _validate_website_policy(self) -> "WebsiteSource":
        if self.authorization_attested is not True:
            raise ValueError("website_authorization_not_attested")
        if self.capture_write_policy == "sandbox_tenant" and (
            not self.auth_secret_alias or self.target_is_test_tenant is not True
        ):
            raise ValueError("website_sandbox_tenant_requires_auth_and_attestation")
        return self


class SourceVisibility(str, Enum):
    PRIVATE = "private"
    PUBLIC = "public"


def is_commit_sha(value: str) -> bool:
    """A full commit SHA: 40 hex characters, either case. The one rule for a GitHub source's
    commit, at intake and on the job, so the two can't drift."""
    return len(value) == 40 and all(
        char in "0123456789abcdef" for char in value.lower()
    )


class RepositorySource(BaseModel):
    kind: SourceKind
    local_path: str | None = None
    installation_id: str | None = None
    repository: str | None = None
    ref: str | None = None
    commit_sha: str | None = None
    visibility: SourceVisibility = SourceVisibility.PRIVATE
    archive_artifact_id: str | None = None
    image: str | None = None
    endpoint: str | None = None
    subfolder: str | None = None
    entry: str | None = None
    website: WebsiteSource | None = None

    @field_validator("entry", mode="before")
    @classmethod
    def _usable_entry_or_none(cls, value):
        from .source_folder import _FOLDER_FORM, _FOLDER_MAX

        if not isinstance(value, str):
            return None
        entry = value.strip()
        if len(entry) > _FOLDER_MAX or not _FOLDER_FORM.fullmatch(entry):
            return None
        return entry

    @model_validator(mode="before")
    @classmethod
    def _empty_subfolder_is_none(cls, data):
        # The platform sends "" for "no folder"; the echo compares the value exactly,
        # so anything else is kept as sent.
        if isinstance(data, dict) and data.get("subfolder") == "":
            return {**data, "subfolder": None}
        return data

    @model_validator(mode="after")
    def _required_locator(self) -> "RepositorySource":
        if self.subfolder and self.kind is not SourceKind.GITHUB:
            raise ValueError("subfolder_requires_github_source")
        if self.website is not None and self.kind is not SourceKind.WEBSITE:
            raise ValueError("website_requires_website_source")
        # A connected provider agent is itself the source of truth. Its ID lives
        # in AgentConnection.config and its definition is fetched with the
        # run-scoped provider credential during authoring, so no repository
        # locator is required.
        if self.kind is SourceKind.PROVIDER:
            return self
        if self.kind is SourceKind.GITHUB and self.repository:
            location = parse_github_location(self.repository)
            if self.ref and location.ref and self.ref != location.ref:
                raise ValueError("github_ref_conflicts_with_repository_url")
            object.__setattr__(self, "repository", location.repository)
            object.__setattr__(self, "ref", location.ref or self.ref)
        required = {
            SourceKind.LOCAL_REPOSITORY: self.local_path,
            SourceKind.GITHUB: self.repository
            and (self.visibility is SourceVisibility.PUBLIC or self.installation_id),
            SourceKind.ARCHIVE: self.archive_artifact_id,
            SourceKind.IMAGE: self.image,
            SourceKind.REMOTE: self.endpoint,
            SourceKind.WEBSITE: self.website,
        }[self.kind]
        if not required:
            raise ValueError(f"source_locator_missing: {self.kind.value}")
        if self.kind is SourceKind.GITHUB and self.commit_sha:
            if not is_commit_sha(self.commit_sha):
                raise ValueError("github_commit_sha_invalid")
        return self

    @model_validator(mode="after")
    def _entry_inside_the_source(self) -> RepositorySource:
        if self.entry and (
            self.kind
            not in (SourceKind.GITHUB, SourceKind.ARCHIVE, SourceKind.LOCAL_REPOSITORY)
            or (self.subfolder and not self.entry.startswith(self.subfolder + "/"))
        ):
            object.__setattr__(self, "entry", None)
        return self


class AgentConnection(BaseModel):
    connector: str
    mode: "ProviderExecutionMode | None" = None
    config: dict[str, JsonValue] = Field(default_factory=dict)
    secret_refs: dict[str, SecretRef] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _provider_mode_is_explicit_and_safe(self) -> "AgentConnection":
        connector = self.connector.strip().lower()
        provider_connector = "retell" if connector == "retell_chat" else connector
        if "phone_number" in self.config and connector != "phone":
            if (
                connector not in {"vapi", "retell"}
                or self.mode is not ProviderExecutionMode.CONNECT_ONLY
            ):
                raise ValueError("provider_phone_requires_connect_only_voice")
            if not _E164_PHONE.fullmatch(
                str(self.config.get("phone_number") or "").strip()
            ):
                raise ValueError("provider_phone_requires_e164_phone_number")
            if any(
                str(name).lower().startswith(("sip_", "livekit_"))
                for name in self.config
            ):
                raise ValueError("phone_dialer_config_is_platform_owned")
        if self.mode is ProviderExecutionMode.ENVIRONMENT_BACKED:
            if connector == "retell_chat":
                raise ValueError("retell_chat_environment_backed_not_supported")
            if provider_connector not in {"vapi", "retell"}:
                raise ValueError("environment_backed_requires_vapi_or_retell")
            manifest = str(self.config.get("lifecycle_manifest") or "alk.yaml")
            if manifest.startswith("/") or ".." in manifest.split("/"):
                raise ValueError("provider_lifecycle_manifest_must_be_source_relative")
            forbidden = {"assistant_id", "agent_id"} & set(self.config)
            if forbidden:
                raise ValueError(
                    "environment_backed_target_is_provision_output: "
                    + ", ".join(sorted(forbidden))
                )
        elif self.mode is ProviderExecutionMode.PROVIDER_IMPORT:
            if provider_connector not in {"vapi", "retell"}:
                raise ValueError("provider_import_requires_vapi_or_retell")
            target_key = {"vapi": "assistant_id", "retell": "agent_id"}[
                provider_connector
            ]
            if not str(self.config.get(target_key) or "").strip():
                raise ValueError(f"provider_import_requires_{target_key}")
            for path_key in ("event_path", "tool_path"):
                value = str(self.config.get(path_key) or "")
                if value and (
                    not value.startswith("/")
                    or value.startswith("//")
                    or ".." in value.split("/")
                ):
                    raise ValueError(f"provider_import_{path_key}_invalid")
        elif self.mode is ProviderExecutionMode.CONNECT_ONLY:
            if connector == "phone":
                if any(
                    str(name).lower().startswith(("sip_", "livekit_"))
                    for name in self.config
                ):
                    raise ValueError("phone_dialer_config_is_platform_owned")
                number = str(self.config.get("phone_number") or "").strip()
                prompt = str(self.config.get("target_system_prompt") or "").strip()
                if not _E164_PHONE.fullmatch(number):
                    raise ValueError("phone_connect_only_requires_e164_phone_number")
                if not prompt or len(prompt) > 65536:
                    raise ValueError("phone_connect_only_requires_target_system_prompt")
                return self
            if connector == "livekit":
                prompt = str(self.config.get("target_system_prompt") or "").strip()
                if not str(self.config.get("agent_name") or "").strip():
                    raise ValueError("livekit_connect_only_requires_agent_name")
                if not prompt or len(prompt) > 65536:
                    raise ValueError(
                        "livekit_connect_only_requires_target_system_prompt"
                    )
                return self
            target_key = {"vapi": "assistant_id", "retell": "agent_id"}.get(
                provider_connector
            )
            if target_key and not str(self.config.get(target_key) or "").strip():
                raise ValueError(f"connect_only_requires_{target_key}")
        elif self.mode is not None and provider_connector not in {"vapi", "retell"}:
            raise ValueError(
                "provider_mode_only_supported_for_vapi_retell_or_phone_connect_only"
            )
        return self


class ProviderExecutionMode(str, Enum):
    """How a provider-hosted target enters a harness run.

    ``None`` on :class:`AgentConnection` preserves existing LiveKit/HTTP jobs and legacy
    connector-only payloads. New Vapi/Retell submissions must choose one of these modes.
    """

    CONNECT_ONLY = "connect_only"
    ENVIRONMENT_BACKED = "environment_backed"
    PROVIDER_IMPORT = "provider_import"


PROVIDER_MANAGED_CONNECTORS = frozenset({"vapi", "retell", "retell_chat"})
CUA_ENDPOINT = "cua_endpoint"


def provider_profile_source(agent: AgentConnection) -> str | None:
    """Where the build loads this agent's profile from, if it loads one.

    A profile from the provider's API or from the job's own config: ``"phone"`` or
    ``"livekit"`` for a connect-only job on those connectors, ``"provider"`` for an import or a
    connect-only job on a provider-managed connector, and ``None`` when there is none.
    """
    connector = agent.connector.strip().lower()
    if agent.mode is ProviderExecutionMode.CONNECT_ONLY and connector in {
        "phone",
        "livekit",
    }:
        return connector
    if agent.mode is ProviderExecutionMode.PROVIDER_IMPORT or (
        agent.mode is ProviderExecutionMode.CONNECT_ONLY
        and connector in PROVIDER_MANAGED_CONNECTORS
    ):
        return "provider"
    return None


def provider_owns_tool_execution(job: Any) -> bool:
    """Return True when a managed provider connector owns tool execution for ``job``."""
    agent = getattr(job, "agent", None)
    return str(
        getattr(agent, "connector", "") or ""
    ).strip().lower() in PROVIDER_MANAGED_CONNECTORS and getattr(agent, "mode", None) in {
        ProviderExecutionMode.CONNECT_ONLY,
        ProviderExecutionMode.ENVIRONMENT_BACKED,
        ProviderExecutionMode.PROVIDER_IMPORT,
    }


def provider_records_run_tools(provider_metadata: Mapping[str, Any] | None) -> bool:
    """`provider_owns_tool_execution`, read from the provider records a bundle was built with instead of from the
    job: an import, a lifecycle, or a connect-only agent on a managed connector. The two must agree, so a
    certify-only that has only the records reads the tools as the build's job did; change them together."""
    records = provider_metadata or {}
    connect_only = records.get("provider_connect_only")
    return (
        isinstance(records.get("provider_import"), dict)
        or isinstance(records.get("provider_lifecycle"), dict)
        or (
            isinstance(connect_only, dict)
            and str(connect_only.get("connector") or "").strip().lower()
            in PROVIDER_MANAGED_CONNECTORS
        )
    )


class ArtifactLevel(str, Enum):
    METADATA_ONLY = "metadata-only"
    TRACES = "traces"
    TRACES_AND_RECORDINGS = "traces-and-recordings"
    FULL = "full"
    LOCAL_ONLY = "local-only"


class HarnessArtifactPolicy(BaseModel):
    level: ArtifactLevel = ArtifactLevel.TRACES
    retention_days: int | None = Field(default=30, ge=1, le=3650)
    allow_bundle_download: bool = False
    max_artifact_bytes: int = Field(default=5_368_709_120, ge=0)
    # Bytes of max_artifact_bytes only evidence kinds may use; absent from older platforms, so 0.
    protected_evidence_bytes: int = Field(default=0, ge=0)


class SandboxSecurityPolicy(BaseModel):
    """Security invariants a provider must satisfy before executing customer code."""

    untrusted_source: bool = True
    read_only_source: bool = True
    allow_privileged: bool = False
    allow_host_runtime_control: bool = False
    allowed_egress_domains: list[str] = Field(default_factory=list)


class HarnessRetryPolicy(BaseModel):
    """Conservative job retry policy; agent behavior is intentionally absent."""

    max_infrastructure_attempts: int = Field(default=2, ge=1, le=5)
    initial_backoff_seconds: float = Field(default=1.0, ge=0, le=60)
    max_backoff_seconds: float = Field(default=15.0, ge=0, le=300)
    retryable_domains: list[str] = Field(
        default_factory=lambda: ["infrastructure", "connectivity"]
    )

    @model_validator(mode="after")
    def _valid_retry_policy(self) -> HarnessRetryPolicy:
        allowed = {"infrastructure", "connectivity", "platform_sync"}
        unsupported = set(self.retryable_domains) - allowed
        if unsupported:
            raise ValueError("retry_domain_unsafe: " + ", ".join(sorted(unsupported)))
        if self.max_backoff_seconds < self.initial_backoff_seconds:
            raise ValueError("retry_backoff_invalid")
        return self


class HarnessExecutionManifestEntry(BaseModel):
    """One platform-preallocated scenario/trial execution."""

    execution_key: str = Field(min_length=1, max_length=255)
    scenario_key: str = Field(min_length=1, max_length=255)
    scenario_id: str = Field(min_length=1)
    dataset_row_id: str | None = None
    trial_index: int = Field(ge=1, le=20)
    call_execution_id: str = Field(min_length=1)


class _ExecutionPlan(BaseModel):
    """A scenario plan judged whole. Each fault is its own field, so one pass reports a bad
    entry, a repeated key and a wrong count together; ``parse_execution_manifest`` fills it."""

    scenario_count: int
    entries: list[HarnessExecutionManifestEntry]
    # Taken from the raw entries, so a key repeated beside an entry that fails is still seen.
    execution_keys: list[Any]
    entry_count: int

    @field_validator("entries", mode="before")
    @classmethod
    def _a_nonempty_list(cls, value: object) -> object:
        if not isinstance(value, list) or not value:
            raise ValueError("execution_manifest_invalid")
        return value

    @field_validator("execution_keys")
    @classmethod
    def _unique(cls, keys: list[Any]) -> list[Any]:
        named = [key for key in keys if isinstance(key, str)]
        if len(named) != len(set(named)):
            raise ValueError("execution_manifest_duplicate_key")
        return keys

    @field_validator("entry_count")
    @classmethod
    def _one_per_scenario(cls, count: int, info: ValidationInfo) -> int:
        expected = info.data.get("scenario_count")
        if expected is not None and count != expected:
            raise ValueError("execution_manifest_count_mismatch")
        return count


def parse_execution_manifest(
    manifest: object, scenario_count: int
) -> list[HarnessExecutionManifestEntry]:
    """The platform's scenario plan, checked whole: every entry, every key, and one entry per
    scenario. A ``ValidationError`` lists every fault at once; an entry's own error is placed
    at ``("entries", index, field)``. The one rule for the plan, at intake and on the job."""
    entries = manifest if isinstance(manifest, list) else []
    return _ExecutionPlan.model_validate(
        {
            "scenario_count": scenario_count,
            "entries": manifest,
            "execution_keys": [
                entry.get("execution_key") if isinstance(entry, dict) else None
                for entry in entries
            ],
            # Not a list is already its own fault; a count on top of it says nothing more.
            "entry_count": len(entries) if entries else scenario_count,
        }
    ).entries


class ActorsSwitch(BaseModel):
    """`metadata.actors`: whether scenarios include actors and faults, and the default share of scenarios with one."""

    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    enabled: bool
    share: list[float]

    @model_validator(mode="after")
    def _share_is_a_range(self) -> "ActorsSwitch":
        if len(self.share) != 2 or not 0.0 <= self.share[0] <= self.share[1] <= 1.0:
            # The share is [min, max] with 0 <= min <= max <= 1.
            raise ValueError("actors_share_invalid")
        return self


ACTORS_OFF = ActorsSwitch(enabled=False, share=[0.0, 0.0])
# Where a hosted entrypoint publishes its job's switch for the rest of its process.
ACTORS_SWITCH_ENV = "ALK_ACTORS_SWITCH"
# Present only in a hosted sandbox: there, a process with no published switch reads actors off.
HOSTED_JOB_PATH = Path("/work/job.json")


class PolicyEndpoint(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    base_url: str = Field(min_length=1)
    url_mode: Literal["header", "path"] = "header"
    model: str | None = None
    rl_attempt: int | None = Field(default=None, ge=1)

    @field_validator("base_url")
    @classmethod
    def _public_https(cls, value: str) -> str:
        """The trainer's key travels to this URL, so only https, and never a literal non-public address.

        The real control is Platform's: it refuses an endpoint whose host resolves to a loopback, private or
        link-local address (the cloud metadata service among them) before the job exists (future-agi
        `simulate/services/rl_runs.py`, `_policy`). This checks the shape only, so a host name passes here.
        """
        target = urlsplit(value)
        if target.scheme != "https" or not target.hostname:
            raise ValueError(
                "policy_endpoint_not_https: the policy endpoint must be an absolute https URL"
            )
        try:
            address = ipaddress.ip_address(target.hostname)
        except ValueError:
            return value  # a host name: Platform checked where it resolves
        if not address.is_global:
            raise ValueError(
                "policy_endpoint_not_public: the policy endpoint must not be a loopback, private or link-local address"
            )
        return value


class RemoteBrowserProxyMetadata(BaseModel):
    """Wire shape for ``metadata.remote_browser.proxy``."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    mode: Literal["none", "provider_residential", "byo"] = "none"
    country: str | None = None
    url_alias: str | None = None


class RemoteBrowserMetadata(BaseModel):
    """Wire shape for ``metadata.remote_browser`` (PNG capture only).

    Shape-checks at the job boundary with ``extra="forbid"``; runtime parsing and
    validation live in ``browser_environment.remote_browser_config()``.
    """

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    provider: str
    credential_alias: str | None = None
    project_id: str | None = None
    endpoint: str | None = None
    session_timeout_s: int = 600
    stealth: Literal["off", "basic", "advanced"] = "basic"
    verified: bool = False
    proxy: RemoteBrowserProxyMetadata | None = None
    solve_captcha: bool = False
    record_session: bool = True
    block_heavy_media: bool = True


KNOWN_CLI_HARNESSES = frozenset({"opencode", "claude-code", "codex", "mini-swe-agent"})


class CliHarnessPlan(BaseModel):
    """Typed ``metadata.cli_harness`` plan for Path B multi-harness runs."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    assignments: dict[str, list[str]]
    max_calls: int = Field(default=17, ge=1, le=100)
    timeout_seconds: int = Field(default=600, ge=60, le=1800)
    context_tokens: int = Field(default=131072, ge=8192, le=1048576)

    @field_validator("assignments")
    @classmethod
    def _validate_assignments(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        if not value:
            raise ValueError("cli_harness_assignments_empty")
        for task_key, names in value.items():
            if not str(task_key).strip():
                raise ValueError("cli_harness_task_key_empty")
            if not names:
                raise ValueError(f"cli_harness_assignments_empty_for_task: {task_key}")
            for name in names:
                if name not in KNOWN_CLI_HARNESSES:
                    raise ValueError(
                        f"cli_harness_unknown: {name!r} (expected one of {sorted(KNOWN_CLI_HARNESSES)})"
                    )
        return value

    def harness_for(self, task_key: str, trial_index: int = 1) -> str:
        """Return the assigned CLI harness for ``(task_key, trial_index)`` (1-based)."""
        return resolve_cli_harness_assignment(self.assignments, task_key, trial_index)


class HarnessJobMetadata(BaseModel):
    """The entries of `HarnessJob.metadata` the SDK reads by name, typed.

    The platform writes `customer_code_environment` (future-agi
    `simulate/services/hosted_harness_gateway.py`, `_with_simulation_mark`) as a map of text to
    text. `HarnessJob.metadata` itself stays a loose JSON map on purpose, so a bad value here can
    never fail the whole job at `load_job`; readers validate this entry through this model and
    fall back to `{}`.
    """

    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    customer_code_environment: dict[str, str] = Field(default_factory=dict)
    # The hosts a controlled run lets the agent reach; absent when the platform does not control its egress.
    egress_allowed_hosts: list[str] | None = None
    actors: ActorsSwitch | None = None
    # Browser and desktop (computer-use) environment configuration for jobs whose agent needs them.
    browser_allowed_sites: list[str] | None = None
    browser_local_world: bool = False
    desktop_environment: bool | dict[str, Any] | None = None
    browser_read_only_writes: bool = False
    browser_host_overrides: dict[str, str] | None = None
    browser_storage_state: str | None = None
    browser_viewport: dict[str, int] | None = None
    browser_first_page: str | None = None
    surface_works_by: str | None = None
    browser_egress_policy: (
        Literal["strict", "top_level_and_subresources", "open_read_only"] | None
    ) = None
    browser_allowed_write_patterns: list[str] | None = None
    remote_browser: RemoteBrowserMetadata | None = None
    # RL path B: the outside trainer's model endpoint the agent's model calls go to; its key rides `secrets.json`
    # under the `policy_endpoint` purpose. Absent on every other run.
    policy_endpoint: PolicyEndpoint | None = None
    rl_attempt: int | None = Field(default=None, ge=1)
    # RL path B multi-harness: per-(task, trial) CLI harness plan; requires policy_endpoint.
    cli_harness: CliHarnessPlan | None = None

    @model_validator(mode="after")
    def _cli_harness_requires_policy_endpoint(self) -> HarnessJobMetadata:
        if self.cli_harness is not None and self.policy_endpoint is None:
            raise ValueError(
                "cli_harness_requires_policy_endpoint: cli_harness cannot be used without policy_endpoint"
            )
        return self


def actors_switch(
    metadata: Mapping[str, Any] | None, *, hosted: bool
) -> ActorsSwitch | None:
    """The job's switch. Absent: off for a hosted job, None (the kit's default, on) for a local one. Malformed: off."""
    if not isinstance(metadata, Mapping) or "actors" not in metadata:
        return ACTORS_OFF if hosted else None
    try:
        switch = HarnessJobMetadata.model_validate(
            {"actors": metadata["actors"]}
        ).actors
    except ValueError:
        switch = None
    if switch is None:
        logging.getLogger(__name__).warning(
            "actors switch in the job is malformed, so actors are off"
        )
        return ACTORS_OFF
    return switch


def publish_actors_switch(metadata: Mapping[str, Any] | None, *, hosted: bool) -> None:
    """Publish the job's switch to this process and the ones it starts (`current_actors_switch`)."""
    switch = actors_switch(metadata, hosted=hosted)
    if switch is None:
        os.environ.pop(ACTORS_SWITCH_ENV, None)
    else:
        os.environ[ACTORS_SWITCH_ENV] = switch.model_dump_json()


def current_actors_switch() -> ActorsSwitch | None:
    """The published switch; with none, off in a hosted sandbox and None (the kit's default) elsewhere."""
    raw = os.environ.get(ACTORS_SWITCH_ENV)
    if raw is None:
        return ACTORS_OFF if HOSTED_JOB_PATH.is_file() else None
    try:
        return ActorsSwitch.model_validate_json(raw)
    except ValueError:
        return ACTORS_OFF


def job_actors_switch(job: Any) -> ActorsSwitch | None:
    return actors_switch(
        getattr(job, "metadata", None),
        hosted=getattr(job, "execution", None) is ExecutionMode.HOSTED,
    )


def actors_on(switch: ActorsSwitch | None) -> bool:
    return switch is None or switch.enabled


# OpenAI's own model families, the only bare names the model gateway serves in the Agents SDK's
# default request style. Every other bare name is another provider's model, which it routes.
_OPENAI_MODEL_FAMILY = re.compile(
    r"ft:|(?:gpt|chatgpt|o[1-9]|text-embedding|codex|davinci|babbage|whisper|tts|dall-e|"
    r"omni-moderation|computer-use)(?:[-_.:\d]|$)",
    re.IGNORECASE,
)


def routed_through_gateway(
    target_model: object, direct_names: Iterable[str] = ()
) -> bool:
    """True for a model name the model gateway must route: a prefixed name such as
    `vertex_ai/gemini-3.7-flash`, or a bare name outside OpenAI's own model families, such as
    `gemini-2.0-flash`, unless the job lists it in ``direct_names`` (an Azure OpenAI deployment
    name such as `prod-gpt4o` that the agent sends to Azure itself).

    The first segment is compared case-sensitively because the Agents SDK does the same: only
    the exact prefix `openai` is stripped, and the rest is sent on, so the rest decides.
    """
    if not isinstance(target_model, str):
        return False
    name = target_model.strip()
    if name.startswith("openai/"):
        name = name.removeprefix("openai/")
    elif "/" in name:
        return True
    if not name:
        return False
    if "/" in name:
        return True
    if name in {str(direct).strip() for direct in direct_names}:
        return False
    return not _OPENAI_MODEL_FAMILY.match(name)


def _with_openai_prefix(target_model: str) -> str:
    """The model name with the SDK's openai/ prefix, written once."""
    name = target_model.strip()
    return name if name.startswith("openai/") else f"openai/{name}"


class JobSkill(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", frozen=True)

    name: str = Field(min_length=1, max_length=64)
    version_number: int = Field(ge=1)
    path: str = Field(min_length=1, max_length=512)
    kind: str = Field(pattern=r"^(skill|context)$")


class HarnessJob(BaseModel):
    schema_version: str = HARNESS_JOB_SCHEMA_VERSION
    job_id: str
    run_id: str
    execution: ExecutionMode
    source: RepositorySource
    agent: AgentConnection
    scenario_count: int = Field(default=10, ge=1, le=MAX_HOSTED_SCENARIO_COUNT)
    seed: int | None = None
    guidance: list[str] = Field(default_factory=list)
    public_material_admissions: list[PublicMaterialAdmission] = Field(
        default_factory=list, max_length=512
    )
    public_test_fixture_admissions: list[PublicTestFixtureAdmission] = Field(
        default_factory=list, max_length=128
    )
    require_tool_workflow: bool = Field(
        default=False,
        description="Require a declared executable tool seam and observed tool calls in every scenario.",
    )
    runtime: RuntimeRequirements = Field(default_factory=RuntimeRequirements)
    security: SandboxSecurityPolicy = Field(default_factory=SandboxSecurityPolicy)
    retry: HarnessRetryPolicy = Field(default_factory=HarnessRetryPolicy)
    artifacts: HarnessArtifactPolicy = Field(default_factory=HarnessArtifactPolicy)
    platform_run_id: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    def available_target_environment_names(self) -> frozenset[str]:
        names = {
            alias
            for alias, reference in self.agent.secret_refs.items()
            if reference.purpose == "target_provider"
        }
        local_names = self.metadata.get("environment_value_names")
        if isinstance(local_names, list):
            names.update(name for name in local_names if isinstance(name, str))
        names.difference_update(
            alias
            for alias, reference in self.agent.secret_refs.items()
            if reference.purpose != "target_provider"
        )
        names = {
            name for name in names if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
        }
        return frozenset(process_secret_environment_names(names))

    def routes_target_model_through_gateway(self) -> bool:
        """Whether the model gateway routes this job's target model (``routed_through_gateway``,
        with the deployment names the job lists in ``direct_model_names`` left direct)."""
        return routed_through_gateway(
            self.agent.config.get("target_model"),
            self.agent.config.get("direct_model_names") or (),
        )

    def authoring_guidance(self) -> list[str]:
        instructions = list(self.guidance)
        if self.metadata.get("generic_harness_v1") is True:
            instructions.append(
                "A standalone Dockerfile cannot be built or run in this job's runtime. Inspect it "
                "as source evidence for dependencies and startup. Choose a source-backed deployment "
                "using the available execution capabilities; this standalone Dockerfile limitation "
                "does not prohibit source-owned Compose deployment when enabled. Do not invent a replacement agent "
                "when its required runtime is unsupported."
            )
        if self.source.entry:
            instructions.append(
                f"The person picked {self.source.entry} (a path from the source's root) as the "
                "file that starts this agent. Read it first. The runtime you record must start "
                "this file cleanly (using `python -m <package.module>` from the folder above "
                "the package when its package-relative imports only work as a module), with the "
                "launcher its project uses (node, tsx, bun, python, uv or the like), even where "
                "a Dockerfile, a package.json script or another file name suggests a different one."
            )
        names = self.available_target_environment_names()
        target_model = self.agent.config.get("target_model")
        if target_model is not None and (
            not isinstance(target_model, str) or not target_model.strip()
        ):
            raise ValueError("target_model_must_be_nonempty_string")
        if target_model or names:
            instructions.append(
                "Submitted target configuration and available target environment names:\n"
                + json.dumps(
                    {
                        "target_model": target_model,
                        "available_environment_names": sorted(names),
                    },
                    sort_keys=True,
                )
                + "\nUse these settings when discovering and repairing the repository's "
                "runtime. Derive its configuration and initialization requests from source. "
                "Environment names identify supplied values, not their contents. Reference "
                "them through runtime secret bindings; never read, copy, or invent secret "
                "values. Simulator credentials are not target credentials. A requested "
                "provider/model must be configured through the agent's supported settings, "
                "then verified with a real chat. Do not substitute a different provider."
            )
        if self.routes_target_model_through_gateway():
            instructions.append(
                "If the agent uses the OpenAI Agents SDK and passes its model as a name to "
                "Agent(model=...) or RunConfig(model=...), give it "
                f"the requested model written as {_with_openai_prefix(target_model)}: the "
                "SDK refuses or "
                "reroutes a name whose first segment is not openai, and it removes openai/ and "
                "sends the rest unchanged to its configured endpoint. A name handed to a model "
                "object such as OpenAIChatCompletionsModel(model=...) is sent unchanged, so "
                "leave it as the requested model. Never change the model itself. If the agent "
                "is a Docker Compose project and its code neither calls "
                'set_default_openai_api("chat_completions") nor hands the model to a '
                "chat-completions model object, write in the contract's notes that when the kit "
                "runs this Compose project as is (it does where a Compose broker is set up), "
                "every turn on this model gets the gateway's HTTP 501 until the agent's startup "
                'adds set_default_openai_api("chat_completions"); where the kit builds the '
                "services from source instead, it sets this itself. "
                "When a Docker Compose service uses LangChain init_chat_model() with a non-secret "
                "config value against OPENAI_BASE_URL, LangChain rejects vertex_ai as a provider: "
                f"use {_with_openai_prefix(target_model)} if the source splits on '/' and passes "
                "model_provider= (e.g. provider, model = value.split('/', 1); "
                "init_chat_model(model, model_provider=provider)), or "
                f"openai:{target_model} if the source passes the string directly to "
                "init_chat_model(value) without splitting. Do not attempt to edit target-provider "
                "secret values."
            )
        if self.require_tool_workflow:
            instructions.append(
                "require_tool_workflow is enabled. Preserve an executable tool seam from "
                "the submitted agent and test actual tool execution in every scenario. "
                "A tool declaration alone is not execution evidence. Do not invent tools, "
                "agent identifiers, or edit submitted source to satisfy this requirement."
            )
        return instructions

    @model_validator(mode="after")
    def _validate_job(self) -> HarnessJob:
        if (
            self.public_material_admissions or self.public_test_fixture_admissions
        ) and self.execution is not ExecutionMode.LOCAL:
            raise ValueError("public_material_admission_local_operator_required")
        if self.schema_version != HARNESS_JOB_SCHEMA_VERSION:
            raise ValueError(f"harness_job_version_unsupported: {self.schema_version}")
        execution_manifest = self.metadata.get("execution_manifest")
        if execution_manifest is not None:
            self.metadata["execution_manifest"] = [
                entry.model_dump(mode="json")
                for entry in parse_execution_manifest(
                    execution_manifest, self.scenario_count
                )
            ]
        direct_model_names = self.agent.config.get("direct_model_names")
        if direct_model_names is not None and (
            not isinstance(direct_model_names, list)
            or not all(isinstance(n, str) and n.strip() for n in direct_model_names)
        ):
            raise ValueError("direct_model_names_must_be_a_list_of_names")
        if (
            self.execution is ExecutionMode.LOCAL
            and "runtime" not in self.model_fields_set
        ):
            from .local_certified_runtime import local_runtime_requirements

            self.runtime = local_runtime_requirements()
        if (
            self.execution is ExecutionMode.LOCAL
            and self.source.kind is SourceKind.GITHUB
            and (
                self.source.visibility is not SourceVisibility.PUBLIC
                or self.source.installation_id
            )
        ):
            # A local runner may clone public source, but it must never receive a platform
            # GitHub installation credential. Private source is acquired by a hosted provider.
            raise ValueError("local_job_cannot_use_private_platform_github_source")
        if (
            self.execution is ExecutionMode.HOSTED
            and self.source.kind is SourceKind.LOCAL_REPOSITORY
        ):
            raise ValueError("hosted_job_cannot_use_local_path")
        if self.execution is ExecutionMode.HOSTED:
            if self.source.kind is SourceKind.IMAGE:
                raise ValueError("image_source_not_hosted")
            if self.source.kind is SourceKind.GITHUB and not self.source.commit_sha:
                raise ValueError("github_commit_sha_required")
            if self.scenario_count > MAX_HOSTED_SCENARIO_COUNT:
                raise ValueError("hosted_scenario_count_out_of_range")
            if self.runtime.isolation is not RuntimeIsolation.DEDICATED_VM:
                raise ValueError("hosted_isolation_must_be_dedicated_vm")
            # C2 §2 (KEPT, universal, unchanged): the guest gate rejects W > DECLARED cpu_units
            # for every hosted job, before any admission stage runs. Runtime-observed admission
            # (process_runtime._provision_sync) then clamps on observed resources, so effective W
            # binds on MIN(observed, declared) — neither side can admit past the other.
            if self.runtime.parallelism > self.runtime.cpu_units:
                raise ValueError("hosted_parallelism_exceeds_cpu")
            if self.artifacts.level is ArtifactLevel.LOCAL_ONLY:
                raise ValueError("local_only_not_hosted")
            raw_rb = (
                self.metadata.get("remote_browser")
                if isinstance(self.metadata, dict)
                else getattr(self.metadata, "remote_browser", None)
            )
            rb = (
                raw_rb
                if isinstance(raw_rb, RemoteBrowserMetadata)
                else RemoteBrowserMetadata.model_validate(raw_rb)
                if isinstance(raw_rb, dict)
                else None
            )
            rb_provider = rb.provider.strip().lower() if rb is not None else ""
            rb_alias = (rb.credential_alias or "").strip() if rb is not None else ""
            rb_allowed_platform_keys = _PLATFORM_BROWSER_PROVIDER_KEYS.get(rb_provider)
            for alias, reference in self.agent.secret_refs.items():
                if reference.purpose not in {
                    "target_provider",
                    "simulator_provider",
                    "observability_export",
                    "policy_endpoint",
                    "browser_provider",
                    "target_site_login",
                }:
                    raise ValueError(f"hosted_secret_purpose_invalid: {alias}")
                allowed_managers = (
                    {"platform-config", "platform-vault"}
                    if reference.purpose == "browser_provider"
                    else {"platform-config"}
                    if reference.purpose
                    in {"simulator_provider", "observability_export", "policy_endpoint"}
                    else {"platform-vault"}
                )
                if reference.manager not in allowed_managers:
                    raise ValueError(f"hosted_secret_manager_unsupported: {alias}")
                if (
                    reference.purpose == "browser_provider"
                    and reference.manager == "platform-config"
                    and reference.key not in _ALL_PLATFORM_BROWSER_PROVIDER_KEYS
                    and not (rb is not None and alias == rb_alias)
                ):
                    raise ValueError(
                        f"hosted_browser_provider_platform_key_mismatch: {alias}"
                    )
            if rb is not None:
                if rb_alias:
                    cred_ref = self.agent.secret_refs.get(rb_alias)
                    if (
                        cred_ref is not None
                        and cred_ref.manager == "platform-config"
                    ):
                        if rb_allowed_platform_keys is None:
                            raise ValueError(
                                f"hosted_browser_provider_platform_key_forbidden: {rb_provider}"
                            )
                        if rb.endpoint is not None:
                            raise ValueError(
                                f"hosted_browser_provider_custom_endpoint_forbidden: {rb_provider}"
                            )
                        is_canonical_match = (
                            cred_ref.key in rb_allowed_platform_keys
                        )
                        is_declared_alias_match = (
                            cred_ref.key == rb_alias
                            and cred_ref.key
                            not in _ALL_PLATFORM_BROWSER_PROVIDER_KEYS
                            and bool(
                                _BROWSER_CREDENTIAL_ENV_NAME.fullmatch(cred_ref.key)
                            )
                        )
                        if not (is_canonical_match or is_declared_alias_match):
                            raise ValueError(
                                f"hosted_browser_provider_platform_key_mismatch: {rb.credential_alias}"
                            )
                if rb.proxy is not None and rb.proxy.url_alias:
                    proxy_ref = self.agent.secret_refs.get(rb.proxy.url_alias)
                    if (
                        proxy_ref is not None
                        and proxy_ref.manager == "platform-config"
                    ):
                        raise ValueError(
                            f"hosted_browser_proxy_platform_key_forbidden: {rb.proxy.url_alias}"
                        )
            if (
                self.source.kind is SourceKind.WEBSITE
                and self.source.website is not None
                and self.source.website.auth_secret_alias
            ):
                alias = self.source.website.auth_secret_alias
                ref = self.agent.secret_refs.get(alias)
                if ref is None:
                    raise ValueError(f"website_auth_secret_ref_missing: {alias}")
                if ref.purpose != "target_site_login":
                    raise ValueError(
                        f"website_auth_secret_ref_purpose_invalid: {alias}"
                    )
            if self.security.allow_privileged:
                raise ValueError("hosted_privileged_execution_forbidden")
            if self.security.allow_host_runtime_control:
                raise ValueError("hosted_runtime_control_forbidden")
            if not self.security.read_only_source:
                raise ValueError("hosted_source_must_be_read_only")
        _reject_secret_fields(self.model_dump(exclude={"agent": {"secret_refs"}}))
        return self


class HarnessStage(str, Enum):
    QUEUED = "queued"
    ACQUIRING_SOURCE = "acquiring_source"
    CAPTURING_SITE = "capturing_site"
    CLASSIFYING_SITE = "classifying_site"
    COMPILING_REPLAY = "compiling_replay"
    UNDERSTANDING_AGENT = "understanding_agent"
    GENERATING_ENVIRONMENT = "generating_environment"
    BUILDING_ENVIRONMENT = "building_environment"
    VALIDATING_ENVIRONMENT = "validating_environment"
    GENERATING_DATA = "generating_data"
    GENERATING_SCENARIOS = "generating_scenarios"
    VALIDATING_SCENARIOS = "validating_scenarios"
    CONNECTING_AGENT = "connecting_agent"
    RUNNING = "running"
    GRADING = "grading"
    UPLOADING_ARTIFACTS = "uploading_artifacts"
    CLEANING_UP = "cleaning_up"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"

    @property
    def terminal(self) -> bool:
        return self in {self.COMPLETED, self.FAILED, self.CANCELED}


class FailureDomain(str, Enum):
    AGENT = "agent"
    SIMULATOR = "simulator"
    ENVIRONMENT = "environment"
    CONNECTIVITY = "connectivity"
    INFRASTRUCTURE = "infrastructure"
    GRADING = "grading"
    ARTIFACT = "artifact"
    PLATFORM_SYNC = "platform_sync"
    TRAINER = "trainer"


FAILURE_CODE_DOMAIN: dict[str, FailureDomain] = {
    "setup_crashed": FailureDomain.SIMULATOR,
    "setup_timeout": FailureDomain.SIMULATOR,
    "ready_timeout": FailureDomain.SIMULATOR,
    "check_timeout": FailureDomain.SIMULATOR,
    "ready_not_ready": FailureDomain.SIMULATOR,
    "ready_broken": FailureDomain.SIMULATOR,
    "check_broken": FailureDomain.SIMULATOR,
    "judge_undecided": FailureDomain.SIMULATOR,
    "caller_off_script": FailureDomain.SIMULATOR,
    "duplicate_commit": FailureDomain.AGENT,
    "evidence_unmeasured": FailureDomain.SIMULATOR,
    "evidence_missing": FailureDomain.SIMULATOR,
    "actor_missing": FailureDomain.SIMULATOR,
    # The scenario relies on worker limits the environment's sealed world door cannot hold; rebuilding it fixes that.
    "worker_limits_not_enforced": FailureDomain.ENVIRONMENT,
    # The scenario fixes a date the run's date has passed: no agent can pass it, so it is held, never graded.
    "scenario_dates_passed": FailureDomain.SIMULATOR,
    "world_usage": FailureDomain.SIMULATOR,
    "world_unavailable": FailureDomain.ENVIRONMENT,
    "site_reset_failed": FailureDomain.ENVIRONMENT,
    # Text rehearsal's own endings: the agent's setup or the scenario cannot be driven with text,
    # so another attempt would end the same way (never retried: _NOT_RUN_AGAIN).
    "text_rehearsal_no_reply": FailureDomain.ENVIRONMENT,
    "text_rehearsal_unsupported_transport": FailureDomain.ENVIRONMENT,
    "text_rehearsal_call_actors_unsupported": FailureDomain.ENVIRONMENT,
    "vapi_target_id_unavailable": FailureDomain.ENVIRONMENT,
    "state_too_large": FailureDomain.SIMULATOR,
    "call_failed": FailureDomain.INFRASTRUCTURE,
    # C3 §4.5 step 4: the engine's dispatch-ack ladder exhausting at +60s. Domain infrastructure,
    # like `call_failed`, so it retries once on a fresh world (run-178's post-recovery deliveries
    # give a retry genuine success probability); classified scenario-errored, never world
    # retirement (C3 §7 decision 2).
    "voice_dispatch_unacknowledged": FailureDomain.INFRASTRUCTURE,
    "target_agent_failed": FailureDomain.AGENT,
    "policy_bypassed": FailureDomain.AGENT,
    "trainer_policy_unreachable": FailureDomain.TRAINER,
    "target_agent_stalled": FailureDomain.AGENT,
    "target_agent_tool_failed": FailureDomain.AGENT,
    "egress_blocked": FailureDomain.AGENT,
    "target_auth_failed": FailureDomain.AGENT,
    "target_billing_refused": FailureDomain.AGENT,
    "target_timeout": FailureDomain.AGENT,
    "target_protocol_error": FailureDomain.AGENT,
    "policy_protocol_error": FailureDomain.AGENT,
    "simulator_stalled": FailureDomain.SIMULATOR,
    "driver_crashed": FailureDomain.SIMULATOR,
    # The person stopped the run: never retried, never scored, never infrastructure.
    "user_canceled": FailureDomain.PLATFORM_SYNC,
    "usage_exhausted": FailureDomain.PLATFORM_SYNC,
    "usage_check_failed": FailureDomain.PLATFORM_SYNC,
    "world_pool_exhausted": FailureDomain.INFRASTRUCTURE,
}


class FailureCause(str, Enum):
    """Why a candidate failed real-runtime validation, from a closed set.

    The platform passes only this value to a reader that must not see guest text, such as a
    coding agent's key: free text from the guest can quote any case of the suite.
    """

    AGENT_EXITED_BEFORE_READY = "agent_exited_before_ready"
    AGENT_NOT_READY_IN_TIME = "agent_not_ready_in_time"
    CHAT_TARGET_TIMEOUT = "chat_target_timeout"
    CHAT_TARGET_REFUSED = "chat_target_refused"
    CHAT_INGRESS_UNSUPPORTED = "chat_ingress_unsupported"
    VOICE_TRANSPORT_UNSUPPORTED = "voice_transport_unsupported"
    VOICE_AGENT_NEVER_ANSWERED = "voice_agent_never_answered"
    VOICE_AGENT_NEVER_SPOKE = "voice_agent_never_spoke"
    # A process the agent depends on, not the agent, was not ready in time. Its name stays out:
    # the manifest the user wrote names it.
    DEPENDENCY_NOT_READY_IN_TIME = "dependency_not_ready_in_time"
    EGRESS_BLOCKED = "egress_blocked"
    # A source process tried to change the world database schema at start-up.
    SERVICE_SCHEMA_CHANGE_REFUSED = "service_schema_change_refused"
    TOOL_NOT_BOUND = "tool_not_bound"


class FailureOwner(str, Enum):
    CUSTOMER_AGENT = "customer_agent"
    FUTUREAGI = "futureagi"


class CustomerFailure(BaseModel):
    """Small, ownership-correct failure surface safe for customer-facing APIs."""

    category: str
    owner: FailureOwner
    code: str
    message: str
    retryable: bool = False


class HarnessFailure(BaseModel):
    domain: FailureDomain
    stage: HarnessStage
    code: str
    message: str
    retryable: bool = False
    details: dict[str, JsonValue] = Field(default_factory=dict)
    cause: FailureCause | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if self.cause is None:
            data.pop("cause", None)
        return data

    @property
    def owner(self) -> FailureOwner:
        return (
            FailureOwner.CUSTOMER_AGENT
            if self.domain is FailureDomain.AGENT
            else FailureOwner.FUTUREAGI
        )

    def for_customer(self) -> CustomerFailure:
        """Do not present a harness subsystem failure as a customer-agent failure."""
        if self.owner is FailureOwner.CUSTOMER_AGENT:
            return CustomerFailure(
                category="agent_failure",
                owner=self.owner,
                code=self.code,
                message=self.message,
                retryable=False,
            )
        return CustomerFailure(
            category="system_failure",
            owner=self.owner,
            code=self.code,
            message=(
                "FutureAGI could not complete this run. The failure has been recorded "
                "for diagnosis; the submitted agent has not been marked as failed."
            ),
            retryable=self.retryable,
        )


class HarnessJobStatus(BaseModel):
    job_id: str
    run_id: str
    stage: HarnessStage
    updated_at: datetime
    detail: str | None = None
    failure: HarnessFailure | None = None
    environment_digest: str | None = None
    scenario_set_digest: str | None = None
    completed_scenarios: int = Field(default=0, ge=0)
    total_scenarios: int = Field(default=0, ge=0)
    attempt: int = Field(default=1, ge=1)


class HostedHarnessPort(Protocol):
    """Scheduler-neutral interface implemented by the hosted ALK sandbox fleet."""

    async def submit(self, job: HarnessJob) -> HarnessJobStatus: ...

    async def status(self, job_id: str) -> HarnessJobStatus: ...

    async def cancel(self, job_id: str) -> None: ...


_SECRET_NAMES = {
    "api_key",
    "api_secret",
    "authorization",
    "credential",
    "credentials",
    "password",
    "private_key",
    "secret",
    "token",
}


def _reject_secret_fields(value: object, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            current = (*path, str(key))
            if normalized in _SECRET_NAMES and item not in (None, "", {}, []):
                raise ValueError("resolved_secret_forbidden: " + ".".join(current))
            _reject_secret_fields(item, current)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_secret_fields(item, (*path, str(index)))


__all__ = [
    "HARNESS_JOB_SCHEMA_VERSION",
    "AgentConnection",
    "ArtifactLevel",
    "ExecutionMode",
    "CustomerFailure",
    "FailureDomain",
    "FailureOwner",
    "HarnessArtifactPolicy",
    "HarnessFailure",
    "HarnessExecutionManifestEntry",
    "HarnessJob",
    "HarnessJobMetadata",
    "HarnessJobStatus",
    "HarnessRetryPolicy",
    "HarnessStage",
    "HostedHarnessPort",
    "RemoteBrowserMetadata",
    "RemoteBrowserProxyMetadata",
    "RepositorySource",
    "SandboxSecurityPolicy",
    "SourceKind",
    "SourceVisibility",
    "WebsiteSource",
    "provider_owns_tool_execution",
    "provider_records_run_tools",
]
