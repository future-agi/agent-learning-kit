"""Structured missing-input contract and resume helpers for hosted environment builds.

When a build cannot proceed because customer-supplied input is missing (an API key,
environment variable, credential file, agent config field, or clarifying answer), the
sandbox writes ``.futureagi-input-needed.json`` into the authoring directory and exits
with ``EXIT_NEEDS_INPUT`` (79).  The platform checkpoints ``/work/authoring``, parks the
build, collects and validates the missing inputs from the user, and resumes from the
exact stopped stage rather than restarting from step 1.

Secret values are never written to ``.futureagi-input-needed.json`` or to
``build-user-inputs.json``.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .credentials import _HARNESS_PROVIDED, _NON_USER_CONFIGURATION, sensitive_name

INPUT_NEEDED_FILE = ".futureagi-input-needed.json"
EXIT_NEEDS_INPUT = 79
INPUT_REQUEST_SCHEMA_VERSION = "futureagi.build-input-request.v1"
USER_INPUTS_DEFAULT_PATH = Path("/run/futureagi/build-user-inputs.json")

ResumeStage = Literal["start", "world", "scenarios", "validation", "checks"]
InputFieldKind = Literal["secret", "env_var", "file", "agent_config", "choice", "text"]

VALID_RESUME_STAGES: tuple[ResumeStage, ...] = (
    "start",
    "world",
    "scenarios",
    "validation",
    "checks",
)

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")

_KNOWN_ENV_LABELS: dict[str, str] = {
    "OPENAI_API_KEY": "OpenAI API key",
    "ANTHROPIC_API_KEY": "Anthropic API key",
    "GEMINI_API_KEY": "Gemini API key",
    "GOOGLE_API_KEY": "Google API key",
    "GOOGLE_GENERATIVE_AI_API_KEY": "Google Generative AI API key",
    "GOOGLE_APPLICATION_CREDENTIALS_JSON": "Google service account JSON",
    "VAPI_API_KEY": "Vapi API key",
    "RETELL_API_KEY": "Retell API key",
    "LIVEKIT_URL": "LiveKit URL",
    "LIVEKIT_API_KEY": "LiveKit API key",
    "LIVEKIT_API_SECRET": "LiveKit API secret",
    "ELEVENLABS_API_KEY": "ElevenLabs API key",
    "DEEPGRAM_API_KEY": "Deepgram API key",
    "CARTESIA_API_KEY": "Cartesia API key",
    "GROQ_API_KEY": "Groq API key",
    "MISTRAL_API_KEY": "Mistral API key",
    "COHERE_API_KEY": "Cohere API key",
    "AZURE_OPENAI_API_KEY": "Azure OpenAI API key",
    "AZURE_OPENAI_ENDPOINT": "Azure OpenAI endpoint",
    "AWS_ACCESS_KEY_ID": "AWS access key ID",
    "AWS_SECRET_ACCESS_KEY": "AWS secret access key",
}

_NON_USER_ENV_PREFIXES = (
    "SIMULATOR_",
    "ALK_",
    "FI_",
    "FUTUREAGI_",
    "DAYTONA_",
    "E2B_",
    "OTEL_",
)

_OBLIGATION_ITEM_RE = re.compile(
    r"(?:(?P<process>[A-Za-z0-9_.\-]+):)?(?P<env>[A-Za-z_][A-Za-z0-9_]*)(?:\s*\((?P<loc>[^)]*)\))?"
)

# Conservative startup-crash heuristics for missing env vars in agent logs.
# Deliberately excludes generic dict KeyError (which is usually a bug in user code)
# unless os.environ / environ[...] is explicitly in the same traceback snippet.
_STARTUP_MISSING_ENV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:missing|unset|required)\s+(?:required\s+)?(?:environment\s+variable|env\s+var|env\s+variable)\s*[:=]?\s*['\"`]?([A-Z][A-Z0-9_]{2,})['\"`]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:environment\s+variable|env\s+var|env\s+variable)\s+['\"`]?([A-Z][A-Z0-9_]{2,})['\"`]?\s+(?:is\s+)?(?:missing|not\s+set|required|must\s+be\s+set|unset|empty)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:os\.environ|environ)\[\s*['\"]([A-Z][A-Z0-9_]{2,})['\"]\s*\][\s\S]{0,200}?KeyError:\s*['\"]\1['\"]",
    ),
    re.compile(
        r"(?:please\s+set|must\s+set|set\s+the)\s+['\"`]?([A-Z][A-Z0-9_]{2,})['\"`]?\s+(?:environment\s+variable|env\s+var)",
        re.IGNORECASE,
    ),
)


class MissingInputOption(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str
    value: str
    description: str = ""


class MissingInputField(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key: str
    kind: InputFieldKind
    label: str
    description: str = ""
    required: bool = True
    sensitive: bool = False
    process: str | None = None
    source_location: str | None = None
    options: list[MissingInputOption] = Field(default_factory=list)
    validation: dict[str, Any] = Field(default_factory=dict)


class BuildInputRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: Literal["futureagi.build-input-request.v1"] = (
        INPUT_REQUEST_SCHEMA_VERSION
    )
    reason_code: str
    failed_stage: str
    resume_stage: ResumeStage
    summary: str
    fields: list[MissingInputField] = Field(default_factory=list)
    allow_start_over: bool = True
    allow_cancel: bool = True


def normalize_resume_stage(stage: str | None) -> ResumeStage:
    """Map CLI or platform stage names onto the 5 canonical resume stages."""
    cleaned = str(stage or "").strip().lower()
    aliases: dict[str, ResumeStage] = {
        "": "start",
        "start": "start",
        "understand": "start",
        "understanding": "start",
        "reading_agent": "start",
        "world": "world",
        "environment": "world",
        "building_environment": "world",
        "scenarios": "scenarios",
        "generating_scenarios": "scenarios",
        "validation": "validation",
        "validating_environment": "validation",
        "validating_scenarios": "validation",
        "runtime_readiness": "validation",
        "checks": "checks",
        "preflight": "checks",
        "bundle": "checks",
    }
    if cleaned in aliases:
        return aliases[cleaned]
    raise ValueError(f"unsupported resume stage: {stage!r}")


def is_sensitive_env_name(name: str) -> bool:
    """Whether an environment variable name likely holds a secret or credential."""
    cleaned = str(name or "").strip()
    return bool(cleaned) and sensitive_name(cleaned)


_CREDENTIAL_QUESTION_RE = re.compile(
    r"\b(?:(?:api|access|private|secret|signing|master|encryption)[\s_-]?keys?"
    r"|(?:access|auth|bearer|refresh|api|bot|oauth)[\s_-]?tokens?"
    r"|secrets?|passwords?|passphrases?|credentials?|connection[\s_-]?strings?)\b",
    re.IGNORECASE,
)


def asks_for_credential(text: str) -> bool:
    """Whether a question asks the person for a credential rather than a plain answer."""
    cleaned = str(text or "")
    return bool(_CREDENTIAL_QUESTION_RE.search(cleaned)) or any(
        sensitive_name(token)
        for token in re.findall(r"\b[A-Z][A-Z0-9_]{2,}\b", cleaned)
    )


def is_user_supplyable_env_name(name: str) -> bool:
    """Whether ``name`` is a valid customer-configurable environment variable."""
    cleaned = str(name or "").strip()
    if not _ENV_NAME_RE.match(cleaned):
        return False
    if cleaned in _NON_USER_CONFIGURATION or cleaned in _HARNESS_PROVIDED:
        return False
    return not any(cleaned.startswith(prefix) for prefix in _NON_USER_ENV_PREFIXES)


def classify_env_input_kind(
    name: str,
) -> tuple[Literal["secret", "env_var", "file"], bool, dict[str, Any]]:
    """Classify an env variable into ``file``, ``secret``, or ``env_var``."""
    upper = str(name or "").strip().upper()
    if upper == "GOOGLE_APPLICATION_CREDENTIALS_JSON" or upper.endswith(
        ("_CREDENTIALS_JSON", "_SERVICE_ACCOUNT_JSON")
    ):
        return "file", True, {"accept": [".json"], "format": "json"}
    if is_sensitive_env_name(upper):
        return "secret", True, {}
    return "env_var", False, {}


def env_field(
    name: str,
    *,
    process: str | None = None,
    source_location: str | None = None,
    description: str = "",
    required: bool = True,
) -> MissingInputField:
    """Construct a typed ``MissingInputField`` for a missing environment variable."""
    cleaned = str(name or "").strip()
    kind, sensitive, validation = classify_env_input_kind(cleaned)
    label = _KNOWN_ENV_LABELS.get(cleaned, cleaned)
    if not description:
        if source_location and process:
            description = f"Required by process '{process}' ({source_location})."
        elif source_location:
            description = f"Required by {source_location}."
        elif process:
            description = f"Required by process '{process}'."
        else:
            description = f"Required by the agent runtime ({cleaned})."
    return MissingInputField(
        key=cleaned,
        kind=kind,
        label=label,
        description=description,
        required=required,
        sensitive=sensitive,
        process=process,
        source_location=source_location,
        validation=validation,
    )


def _redact_text(text: str) -> str:
    from .outbound import redact_outbound_text

    return redact_outbound_text(text)


def write_input_needed(request: BuildInputRequest, output: Path) -> Path:
    """Atomically write ``.futureagi-input-needed.json`` into ``output``."""
    output.mkdir(parents=True, exist_ok=True)
    sanitized = request.model_copy(
        update={
            "summary": _redact_text(request.summary)[:1000],
            "fields": [
                field.model_copy(
                    update={
                        "label": _redact_text(field.label)[:200],
                        "description": _redact_text(field.description)[:500],
                    }
                )
                for field in request.fields
            ],
        }
    )
    path = output / INPUT_NEEDED_FILE
    temporary = path.with_suffix(".tmp")
    temporary.write_text(sanitized.model_dump_json(indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def read_input_needed(output: Path) -> BuildInputRequest | None:
    """Read and validate ``.futureagi-input-needed.json`` from ``output`` if present."""
    path = output / INPUT_NEEDED_FILE
    if not path.is_file():
        return None
    try:
        return BuildInputRequest.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def clear_input_needed(output: Path) -> None:
    """Remove any stale ``.futureagi-input-needed.json`` marker before resuming."""
    try:
        (output / INPUT_NEEDED_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def load_user_inputs(path: Path | None) -> dict[str, Any]:
    """Load non-secret user input answers/metadata from ``build-user-inputs.json``."""
    target = path if path is not None else USER_INPUTS_DEFAULT_PATH
    if not target.is_file():
        return {}
    try:
        body = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def user_inputs_guidance(data: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Convert non-secret resumed user inputs into authoring guidance lines.

    Only non-secret answers and configured variable/file *names* are emitted — never
    secret values.
    """
    if not isinstance(data, Mapping):
        return ()
    lines: list[str] = []
    answers = data.get("answers")
    if isinstance(answers, Mapping):
        for key, raw_value in answers.items():
            name = str(key or "").strip()
            value = str(raw_value or "").strip()
            if not name or not value:
                continue
            if is_sensitive_env_name(name):
                continue
            lines.append(f"User-provided input for {name}: {value[:500]}")
    configured_envs = [
        str(item).strip()
        for item in (data.get("configured_env_names") or [])
        if str(item).strip()
    ]
    if configured_envs:
        lines.append(
            "The user has supplied values for these runtime environment variables: "
            + ", ".join(sorted(set(configured_envs)))
            + "."
        )
    configured_files = [
        str(item).strip()
        for item in (data.get("configured_file_names") or [])
        if str(item).strip()
    ]
    if configured_files:
        lines.append(
            "The user has uploaded these credential files: "
            + ", ".join(sorted(set(configured_files)))
            + "."
        )
    return tuple(lines)


def _strip_exception_prefixes(text: str) -> str:
    cleaned = str(text or "").strip()
    for _ in range(4):
        updated = re.sub(
            r"^(?:RuntimeValidationError|BundleAuthorError|PreflightError|MissingConfigurationError|RuntimeSelectionError|ValueError|RuntimeError|ProcessRuntimeError)\s*:\s*",
            "",
            cleaned,
        )
        if updated == cleaned:
            break
        cleaned = updated.strip()
    return cleaned


def _dedupe_fields(fields: Sequence[MissingInputField]) -> list[MissingInputField]:
    seen: set[str] = set()
    ordered: list[MissingInputField] = []
    for field in fields:
        if not field.key or field.key in seen:
            continue
        seen.add(field.key)
        ordered.append(field)
    return ordered


def _fields_from_obligations(obligations: Sequence[Any]) -> list[MissingInputField]:
    fields: list[MissingInputField] = []
    for item in obligations:
        env_name = str(getattr(item, "environment_name", "") or "").strip()
        if not is_user_supplyable_env_name(env_name):
            continue
        process = str(getattr(item, "process", "") or "").strip() or None
        source_location = (
            str(getattr(item, "source_location", "") or "").strip() or None
        )
        fields.append(
            env_field(env_name, process=process, source_location=source_location)
        )
    return _dedupe_fields(fields)


def _parse_target_runtime_missing_detail(detail: str) -> list[MissingInputField]:
    fields: list[MissingInputField] = []
    for raw_part in detail.split(","):
        part = raw_part.strip()
        if not part:
            continue
        match = _OBLIGATION_ITEM_RE.fullmatch(part)
        if not match:
            continue
        env_name = match.group("env").strip()
        if not is_user_supplyable_env_name(env_name):
            continue
        process = (match.group("process") or "").strip() or None
        loc = (match.group("loc") or "").strip() or None
        fields.append(env_field(env_name, process=process, source_location=loc))
    return _dedupe_fields(fields)


def _parse_env_name_list(detail: str) -> list[MissingInputField]:
    fields: list[MissingInputField] = []
    for raw_part in re.split(r"[,;\s]+", detail.strip()):
        token = raw_part.strip().strip("'\"`()[]")
        if not token:
            continue
        if ":" in token:
            _, token = token.rsplit(":", 1)
        if is_user_supplyable_env_name(token):
            fields.append(env_field(token))
    return _dedupe_fields(fields)


def _extract_startup_missing_env_fields(text: str) -> list[MissingInputField]:
    found: list[MissingInputField] = []
    for pattern in _STARTUP_MISSING_ENV_PATTERNS:
        for match in pattern.finditer(text):
            name = next((group for group in match.groups() if group), "")
            if is_user_supplyable_env_name(name):
                found.append(
                    env_field(
                        name,
                        description=(
                            f"The agent failed to start because environment variable "
                            f"{name} is missing."
                        ),
                    )
                )
    return _dedupe_fields(found)


def _provider_secret_name(provider: str | None) -> str | None:
    return {"vapi": "VAPI_API_KEY", "retell": "RETELL_API_KEY"}.get(
        str(provider or "").strip().lower()
    )


def checkpoint_resume_point(output: Path) -> tuple[ResumeStage, str]:
    """The stage a build parked now resumes at, and the stage it stopped in, from what is saved."""
    from .understand import load as load_contract
    from .world.snapshot import saved as world_saved

    if world_saved(output):
        return "scenarios", "generating_scenarios"
    try:
        has_contract = load_contract(output) is not None
    except (OSError, ValueError):
        has_contract = False
    if has_contract:
        return "world", "building_environment"
    return "start", "reading_agent"


def _summary_for_fields(prefix: str, fields: Sequence[MissingInputField]) -> str:
    names = ", ".join(field.key for field in fields[:5])
    if len(fields) > 5:
        names += f", and {len(fields) - 5} more"
    return f"{prefix}: {names}." if names else f"{prefix}."


def missing_inputs_from_exception(
    exc: BaseException,
    *,
    failed_stage: str = "validating_environment",
    resume_stage: ResumeStage = "validation",
    default_provider: str | None = None,
    candidate_env_names: Sequence[str] = (),
) -> BuildInputRequest | None:
    """Translate a deterministic missing-input exception into a ``BuildInputRequest``.

    Returns ``None`` if ``exc`` is not a user-recoverable missing-input failure.
    """
    existing = getattr(exc, "input_request", None)
    if isinstance(existing, BuildInputRequest):
        return existing

    # 1. Structured missing obligations directly on the exception or its cause chain.
    cursor: BaseException | None = exc
    seen_ids: set[int] = set()
    while cursor is not None and id(cursor) not in seen_ids:
        seen_ids.add(id(cursor))
        attached = getattr(cursor, "input_request", None)
        if isinstance(attached, BuildInputRequest):
            return attached
        missing_obs = getattr(cursor, "missing", None) or getattr(
            cursor, "missing_inputs", None
        )
        if missing_obs:
            fields: list[MissingInputField] = []
            for item in missing_obs:
                if isinstance(item, MissingInputField):
                    fields.append(item)
                elif isinstance(item, str) and is_user_supplyable_env_name(item):
                    fields.append(env_field(item))
                elif hasattr(item, "environment_name"):
                    fields.extend(_fields_from_obligations([item]))
            fields = _dedupe_fields(fields)
            if fields:
                reason = (
                    str(getattr(cursor, "reason_code", "") or "").strip()
                    or "target_runtime_configuration_missing"
                )
                return BuildInputRequest(
                    reason_code=reason,
                    failed_stage=failed_stage,
                    resume_stage=resume_stage,
                    summary=_summary_for_fields(
                        "The build paused because required runtime configuration is missing",
                        fields,
                    ),
                    fields=fields,
                )
        cursor = cursor.__cause__ or cursor.__context__

    # 2. PreflightError structured codes.
    preflight_code = str(getattr(exc, "code", "") or "").strip()
    preflight_msg = str(getattr(exc, "message", "") or "").strip()
    if preflight_code == "target_runtime_configuration_missing":
        fields = _parse_target_runtime_missing_detail(preflight_msg)
        if not fields:
            fields = _parse_env_name_list(preflight_msg)
        if fields:
            return BuildInputRequest(
                reason_code=preflight_code,
                failed_stage=failed_stage,
                resume_stage=resume_stage,
                summary=_summary_for_fields(
                    "Provide the missing runtime settings to continue from checks",
                    fields,
                ),
                fields=fields,
            )
    if preflight_code == "secret_missing":
        fields = _dedupe_fields(
            [
                env_field(
                    name,
                    description="Required by the agent runtime to complete verification.",
                )
                for name in candidate_env_names
                if is_user_supplyable_env_name(name)
            ]
        )
        if fields:
            return BuildInputRequest(
                reason_code=preflight_code,
                failed_stage=failed_stage,
                resume_stage=resume_stage,
                summary=_summary_for_fields(
                    "Provide the missing agent credentials to continue",
                    fields,
                ),
                fields=fields,
            )

    # 3. Deterministic error codes carried in exception message text (e.g. wrapped in
    # RuntimeValidationError or BundleAuthorError).
    cleaned = _strip_exception_prefixes(str(exc))

    if "target_runtime_configuration_missing:" in cleaned:
        detail = cleaned.split("target_runtime_configuration_missing:", 1)[1].strip()
        fields = _parse_target_runtime_missing_detail(detail)
        if "credential_choice:google_model_auth" in detail and not any(
            f.key
            in (
                "GEMINI_API_KEY",
                "GOOGLE_API_KEY",
                "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            )
            for f in fields
        ):
            fields.append(
                env_field(
                    "GEMINI_API_KEY",
                    source_location="credential_choice:google_model_auth",
                    description="Provide a Gemini API key (or upload Google ADC credentials) for Google model access.",
                )
            )
        if fields:
            return BuildInputRequest(
                reason_code="target_runtime_configuration_missing",
                failed_stage=failed_stage,
                resume_stage=resume_stage,
                summary=_summary_for_fields(
                    "The agent requires environment variables or credentials before validation can continue",
                    fields,
                ),
                fields=fields,
            )

    provider_secret = _provider_secret_name(default_provider)
    if (
        "provider_api_error:" in cleaned
        and "HTTP 401" in cleaned
        and provider_secret is not None
    ):
        fields = [
            env_field(
                provider_secret,
                description="The provider rejected the current API key (HTTP 401). Enter a valid key.",
            )
        ]
        return BuildInputRequest(
            reason_code="provider_credentials_invalid",
            failed_stage=failed_stage,
            resume_stage=resume_stage,
            summary=f"The provider rejected {provider_secret}. Enter a valid API key to resume.",
            fields=fields,
        )

    if cleaned.startswith("provider_lifecycle_secrets_missing:"):
        detail = cleaned.split(":", 1)[1].strip()
        fields = _parse_env_name_list(detail)
        if fields:
            return BuildInputRequest(
                reason_code="provider_lifecycle_secrets_missing",
                failed_stage=failed_stage,
                resume_stage=resume_stage,
                summary=_summary_for_fields(
                    "Provide the missing provider credentials required by alk.yaml",
                    fields,
                ),
                fields=fields,
            )

    if cleaned.startswith("provider_import_secret_missing:"):
        detail = cleaned.split(":", 1)[1].strip()
        fields = _parse_env_name_list(detail)
        if fields:
            return BuildInputRequest(
                reason_code="provider_import_secret_missing",
                failed_stage=failed_stage,
                resume_stage=resume_stage,
                summary=_summary_for_fields(
                    "Provide the provider API key so the build can inspect and connect to your agent",
                    fields,
                ),
                fields=fields,
            )

    if cleaned.startswith("compose_structural_configuration_missing:"):
        detail = cleaned.split(":", 1)[1].strip()
        fields = _parse_env_name_list(detail)
        if fields:
            return BuildInputRequest(
                reason_code="compose_structural_configuration_missing",
                failed_stage=failed_stage,
                resume_stage=resume_stage,
                summary=_summary_for_fields(
                    "Provide the missing Docker Compose variables required to start the agent",
                    fields,
                ),
                fields=fields,
            )

    if (
        cleaned.startswith("provider_import_authoring_secrets_missing")
        and provider_secret is not None
    ):
        fields = [
            env_field(
                provider_secret,
                description="Required to inspect the connected provider agent during the build.",
            )
        ]
        return BuildInputRequest(
            reason_code="provider_import_authoring_secrets_missing",
            failed_stage=failed_stage,
            resume_stage=resume_stage,
            summary=f"Provide {provider_secret} to inspect your connected provider agent.",
            fields=fields,
        )

    # 4. Target process startup failure explicitly naming a missing env variable.
    evidence_parts = [
        str(getattr(exc, "target_process_evidence", "") or ""),
        str(getattr(exc, "process_evidence", "") or ""),
        cleaned,
    ]
    combined_evidence = "\n".join(part for part in evidence_parts if part)
    if combined_evidence:
        startup_fields = _extract_startup_missing_env_fields(combined_evidence)
        if startup_fields:
            return BuildInputRequest(
                reason_code="agent_startup_env_missing",
                failed_stage=failed_stage,
                resume_stage=resume_stage,
                summary=_summary_for_fields(
                    "The agent failed to start because required environment variables are not set",
                    startup_fields,
                ),
                fields=startup_fields,
            )

    return None


def manifest_target_secret_names(manifest: Any) -> list[str]:
    """Extract candidate target_provider environment variable names from a bundle manifest."""
    names: list[str] = []
    deferred = (getattr(manifest, "metadata", None) or {}).get(
        "deferred_agent_settings"
    ) or []
    for item in deferred:
        cleaned = str(item or "").strip()
        if cleaned:
            names.append(cleaned)
    runtime = getattr(manifest, "runtime", None)
    for process in getattr(runtime, "processes", ()) or ():
        for env_name, secret_ref in (getattr(process, "secrets", None) or {}).items():
            purpose = getattr(secret_ref, "purpose", None) or (
                secret_ref.get("purpose") if isinstance(secret_ref, Mapping) else None
            )
            if str(purpose or "") == "target_provider":
                names.append(str(env_name))
    lifecycle = (getattr(manifest, "metadata", None) or {}).get("provider_lifecycle")
    if isinstance(lifecycle, Mapping):
        for item in lifecycle.get("required_secrets") or []:
            names.append(str(item))
    provider_import = (getattr(manifest, "metadata", None) or {}).get("provider_import")
    if isinstance(provider_import, Mapping):
        provider_type = str(provider_import.get("type") or "").strip().lower()
        if provider_type == "vapi":
            names.append("VAPI_API_KEY")
        elif provider_type == "retell":
            names.append("RETELL_API_KEY")
    seen: set[str] = set()
    ordered: list[str] = []
    for name in names:
        cleaned = name.strip()
        if cleaned and cleaned not in seen and is_user_supplyable_env_name(cleaned):
            seen.add(cleaned)
            ordered.append(cleaned)
    return ordered


__all__ = [
    "EXIT_NEEDS_INPUT",
    "INPUT_NEEDED_FILE",
    "INPUT_REQUEST_SCHEMA_VERSION",
    "USER_INPUTS_DEFAULT_PATH",
    "VALID_RESUME_STAGES",
    "BuildInputRequest",
    "InputFieldKind",
    "MissingInputField",
    "MissingInputOption",
    "ResumeStage",
    "asks_for_credential",
    "checkpoint_resume_point",
    "classify_env_input_kind",
    "clear_input_needed",
    "env_field",
    "is_sensitive_env_name",
    "is_user_supplyable_env_name",
    "load_user_inputs",
    "manifest_target_secret_names",
    "missing_inputs_from_exception",
    "normalize_resume_stage",
    "read_input_needed",
    "user_inputs_guidance",
    "write_input_needed",
]
