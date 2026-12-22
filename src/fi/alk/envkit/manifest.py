from __future__ import annotations

import hashlib
import json
import re
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Final, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .refs import (
    HANDLE_PATTERN,
    NAME_PATTERN,
    SEMVER_PATTERN,
    EnvRef,
    parse_ref,
    parse_semver,
)

__all__ = [
    "MANIFEST_API_VERSION",
    "MANIFEST_FILENAME",
    "MANIFEST_SCHEMA_ID",
    "SCHEMA_PATH",
    "AnswerExposure",
    "BaseForkConfig",
    "BundleSourceConfig",
    "CorpusSourceConfig",
    "DataLicenseEntry",
    "EntrypointsConfig",
    "EnvDomain",
    "EnvModality",
    "EnvPackageManifest",
    "ForkOverride",
    "HarborSourceConfig",
    "LicenseConfig",
    "LimitsConfig",
    "ManifestError",
    "PackageKind",
    "ReleaseSourceConfig",
    "SplitsConfig",
    "export_json_schema",
    "export_json_schema_json",
    "load_manifest",
    "load_manifest_toml",
    "schema_sha256",
]

MANIFEST_SCHEMA_ID: Final[str] = "futureagi.env-package.v1"
MANIFEST_API_VERSION: Final[str] = "1"
MANIFEST_FILENAME: Final[str] = "alk-env.toml"
SCHEMA_PATH: Final[Path] = Path(__file__).with_name("alk-env.schema.json")

_JSON_SCHEMA_DRAFT: Final[str] = "https://json-schema.org/draft/2020-12/schema"
_MANIFEST_NAME_PATTERN: Final[str] = rf"^@{HANDLE_PATTERN}/{NAME_PATTERN}$"
_VERSIONED_REF_PATTERN: Final[str] = (
    rf"^@{HANDLE_PATTERN}/{NAME_PATTERN}@{SEMVER_PATTERN}$"
)
_SEMVER_ANCHORED_PATTERN: Final[str] = rf"^{SEMVER_PATTERN}$"
_SHA256_DIGEST_PATTERN: Final[str] = r"^sha256:[0-9a-f]{64}$"
_ENTRYPOINT_PATTERN: Final[str] = (
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"
    r":[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$"
)
_ENTRYPOINT_RE: Final[re.Pattern[str]] = re.compile(_ENTRYPOINT_PATTERN, re.ASCII)
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


class ManifestError(ValueError):
    """Raised when an alk-env.toml document cannot be decoded as TOML."""


class PackageKind(str, Enum):
    PYTHON_WHEEL = "python_wheel"
    RELEASE_PAIR = "release_pair"
    HARBOR = "harbor"
    CORPUS = "corpus"
    BUNDLE_V2 = "bundle_v2"


class AnswerExposure(str, Enum):
    WITHHELD = "withheld"
    PUBLIC_UPSTREAM = "public_upstream"


class ForkOverride(str, Enum):
    TASKS = "tasks"
    EVENTS = "events"
    PERSONA = "persona"
    TOOLS = "tools"
    VERIFIER = "verifier"
    WORLD = "world"


class EnvDomain(str, Enum):
    AUTOMOTIVE = "automotive"
    BANKING = "banking"
    CODING = "coding"
    COMPUTER_USE = "computer_use"
    CUSTOMER_SUPPORT = "customer_support"
    DATA_ANALYSIS = "data_analysis"
    DESIGN = "design"
    DOCUMENT_PROCESSING = "document_processing"
    EDUCATION = "education"
    FINANCE = "finance"
    GAMES = "games"
    GENERAL = "general"
    HEALTHCARE = "healthcare"
    HOSPITALITY = "hospitality"
    HUMAN_RESOURCES = "human_resources"
    INSURANCE = "insurance"
    IT_OPERATIONS = "it_operations"
    KNOWLEDGE_WORK = "knowledge_work"
    LEGAL = "legal"
    LOGISTICS = "logistics"
    MATH = "math"
    OPERATIONS_SIMULATION = "operations_simulation"
    PROCUREMENT = "procurement"
    PRODUCTIVITY = "productivity"
    PROPERTY_MANAGEMENT = "property_management"
    REASONING = "reasoning"
    RETAIL = "retail"
    SALES = "sales"
    SCIENCE = "science"
    SECURITY = "security"
    SOFTWARE_ENGINEERING = "software_engineering"
    TELECOM = "telecom"
    TERMINAL_OPS = "terminal_ops"
    TOOL_USE = "tool_use"
    TRAVEL = "travel"
    UTILITIES = "utilities"
    WEB_BROWSING = "web_browsing"


class EnvModality(str, Enum):
    AUDIO = "audio"
    BROWSER = "browser"
    CHAT = "chat"
    CODE = "code"
    COMPUTER_USE = "computer_use"
    DOCUMENT = "document"
    IMAGE = "image"
    SHELL = "shell"
    SPEECH = "speech"
    TEXT = "text"
    TOOL = "tool"
    TOOLS = "tools"
    VISION = "vision"
    VOICE = "voice"


_EntrypointStr = Annotated[str, Field(pattern=_ENTRYPOINT_PATTERN)]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True)


def _validate_non_blank(value: str, *, field_name: str) -> str:
    if not value.strip():
        raise ValueError(f"{field_name} must not be empty or whitespace")
    if _CONTROL_CHAR_RE.search(value):
        raise ValueError(f"{field_name} must not contain control characters")
    return value


def _validate_http_url(value: str, *, field_name: str) -> str:
    if not value or value != value.strip() or any(char.isspace() for char in value):
        raise ValueError(f"{field_name} must be an http(s) URL without whitespace")
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{field_name} must be an http:// or https:// URL")
    return value


def _validate_relative_posix_path(
    value: str,
    *,
    field_name: str,
    allow_dot: bool = False,
) -> str:
    if not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty relative path")
    if "\\" in value or value.startswith("/"):
        raise ValueError(f"{field_name} must be a relative POSIX path")
    segments = [segment for segment in value.split("/") if segment]
    if ".." in segments:
        raise ValueError(f"{field_name} must not traverse parent directories ('..')")
    if not allow_dot and value == ".":
        raise ValueError(f"{field_name} must name a path beneath the package root")
    return value


def _validate_entrypoint_spec(value: str, *, field_name: str) -> str:
    if _ENTRYPOINT_RE.fullmatch(value) is None:
        raise ValueError(
            f"{field_name} must be a Python 'module.path:Object' entrypoint"
        )
    module_path = value.split(":", 1)[0]
    if module_path.split(".", 1)[0] == "fi":
        raise ValueError(
            f"{field_name} cannot target the reserved 'fi' namespace package"
        )
    return value


class DataLicenseEntry(_StrictModel):
    spdx: str = Field(min_length=1, max_length=64)
    holder: str = Field(min_length=1, max_length=200)
    source_url: str = Field(min_length=1, max_length=500)
    attribution: str = Field(min_length=1, max_length=500)

    @field_validator("spdx")
    @classmethod
    def _validate_spdx(cls, value: str) -> str:
        return _validate_non_blank(value, field_name="license.data[].spdx")

    @field_validator("holder")
    @classmethod
    def _validate_holder(cls, value: str) -> str:
        return _validate_non_blank(value, field_name="license.data[].holder")

    @field_validator("source_url")
    @classmethod
    def _validate_source_url(cls, value: str) -> str:
        return _validate_http_url(value, field_name="license.data[].source_url")

    @field_validator("attribution")
    @classmethod
    def _validate_attribution(cls, value: str) -> str:
        return _validate_non_blank(value, field_name="license.data[].attribution")


class LicenseConfig(_StrictModel):
    package: str = Field(min_length=1, max_length=64)
    holder: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    source_url: Annotated[str, Field(min_length=1, max_length=500)] | None = None
    notice: Annotated[str, Field(min_length=1, max_length=500)] | None = None
    data: list[DataLicenseEntry] = Field(default_factory=list)

    @field_validator("package")
    @classmethod
    def _validate_package(cls, value: str) -> str:
        return _validate_non_blank(value, field_name="license.package")

    @field_validator("holder")
    @classmethod
    def _validate_holder(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_blank(value, field_name="license.holder")

    @field_validator("source_url")
    @classmethod
    def _validate_source_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_http_url(value, field_name="license.source_url")

    @field_validator("notice")
    @classmethod
    def _validate_notice(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_non_blank(value, field_name="license.notice")


class EntrypointsConfig(_StrictModel):
    world: _EntrypointStr | None = None
    tasks: _EntrypointStr | None = None
    verifier: _EntrypointStr | None = None
    reference: _EntrypointStr | None = None
    tools: list[_EntrypointStr] = Field(default_factory=list)
    events: _EntrypointStr | None = None
    persona: _EntrypointStr | None = None

    @field_validator("world", "tasks", "verifier", "reference", "events", "persona")
    @classmethod
    def _validate_optional_entrypoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_entrypoint_spec(value, field_name="entrypoint")

    @field_validator("tools")
    @classmethod
    def _validate_tools(cls, values: list[str]) -> list[str]:
        for entrypoint in values:
            _validate_entrypoint_spec(entrypoint, field_name="entrypoints.tools")
        return values


class ReleaseSourceConfig(_StrictModel):
    root: str = Field(min_length=1, max_length=256)

    @field_validator("root")
    @classmethod
    def _validate_root(cls, value: str) -> str:
        return _validate_relative_posix_path(
            value, field_name="release.root", allow_dot=True
        )


class HarborSourceConfig(_StrictModel):
    root: str = Field(min_length=1, max_length=256)

    @field_validator("root")
    @classmethod
    def _validate_root(cls, value: str) -> str:
        return _validate_relative_posix_path(
            value, field_name="harbor.root", allow_dot=True
        )


class CorpusSourceConfig(_StrictModel):
    release: str = Field(min_length=1, max_length=256)

    @field_validator("release")
    @classmethod
    def _validate_release(cls, value: str) -> str:
        return _validate_relative_posix_path(
            value, field_name="corpus.release", allow_dot=True
        )


class BundleSourceConfig(_StrictModel):
    root: str = Field(min_length=1, max_length=256)

    @field_validator("root")
    @classmethod
    def _validate_root(cls, value: str) -> str:
        return _validate_relative_posix_path(
            value, field_name="bundle.root", allow_dot=True
        )


class SplitsConfig(_StrictModel):
    train: int = Field(ge=0)
    test: int = Field(default=0, ge=0)
    validation: Annotated[int, Field(ge=0)] | None = None

    @model_validator(mode="after")
    def _validate_non_empty_total(self) -> SplitsConfig:
        total = self.train + self.test + (self.validation or 0)
        if total < 1:
            raise ValueError("splits must declare at least one task across splits")
        return self


class LimitsConfig(_StrictModel):
    max_turns: int = Field(default=20, ge=1, le=500)
    call_timeout_seconds: int = Field(default=30, ge=1, le=600)
    memory_mb: int = Field(default=1024, ge=64, le=16384)


class BaseForkConfig(_StrictModel):
    ref: str = Field(pattern=_VERSIONED_REF_PATTERN)
    digest: str = Field(pattern=_SHA256_DIGEST_PATTERN)
    override: list[ForkOverride] = Field(
        min_length=1,
        json_schema_extra={"uniqueItems": True},
    )

    @field_validator("ref", mode="before")
    @classmethod
    def _validate_ref(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if not value.startswith("@"):
            raise ValueError(
                f"Invalid base.ref {value!r}: expected canonical '@handle/name@version'"
            )
        parse_ref(value, require_version=True)
        return value

    @field_validator("override")
    @classmethod
    def _validate_unique_overrides(
        cls,
        values: list[ForkOverride],
    ) -> list[ForkOverride]:
        if len(set(values)) != len(values):
            raise ValueError("base.override entries must be unique")
        return values


_KIND_TABLE_FIELD: Final[dict[PackageKind, str]] = {
    PackageKind.PYTHON_WHEEL: "entrypoints",
    PackageKind.RELEASE_PAIR: "release",
    PackageKind.HARBOR: "harbor",
    PackageKind.CORPUS: "corpus",
    PackageKind.BUNDLE_V2: "bundle",
}

_KIND_SCHEMA_DEFS: Final[dict[PackageKind, str]] = {
    PackageKind.PYTHON_WHEEL: "EntrypointsConfig",
    PackageKind.RELEASE_PAIR: "ReleaseSourceConfig",
    PackageKind.HARBOR: "HarborSourceConfig",
    PackageKind.CORPUS: "CorpusSourceConfig",
    PackageKind.BUNDLE_V2: "BundleSourceConfig",
}

_FORK_OVERRIDE_ENTRYPOINT: Final[dict[ForkOverride, str]] = {
    ForkOverride.WORLD: "world",
    ForkOverride.TASKS: "tasks",
    ForkOverride.VERIFIER: "verifier",
    ForkOverride.TOOLS: "tools",
    ForkOverride.EVENTS: "events",
    ForkOverride.PERSONA: "persona",
}


class EnvPackageManifest(_StrictModel):
    schema_id: Literal["futureagi.env-package.v1"] = Field(alias="schema")
    api: Literal["1"]
    name: str = Field(pattern=_MANIFEST_NAME_PATTERN)
    version: str = Field(pattern=_SEMVER_ANCHORED_PATTERN)
    kind: PackageKind
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=280)
    domain: EnvDomain
    modalities: list[EnvModality] = Field(
        min_length=1,
        json_schema_extra={"uniqueItems": True},
    )
    withheld: list[str] = Field(default_factory=list)
    answer_exposure: AnswerExposure
    license: LicenseConfig
    entrypoints: EntrypointsConfig | None = None
    release: ReleaseSourceConfig | None = None
    harbor: HarborSourceConfig | None = None
    corpus: CorpusSourceConfig | None = None
    bundle: BundleSourceConfig | None = None
    splits: SplitsConfig
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    base: BaseForkConfig | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _validate_name(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        if not value.startswith("@"):
            raise ValueError(
                f"Invalid manifest name {value!r}: expected '@handle/name' with a leading '@'"
            )
        parsed = parse_ref(value)
        if parsed.version is not None:
            raise ValueError(
                f"Invalid manifest name {value!r}: put the version in the 'version' field"
            )
        return value

    @field_validator("version", mode="before")
    @classmethod
    def _validate_version(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        parse_semver(value)
        return value

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        validated = _validate_non_blank(value, field_name="title")
        if "<" in validated or ">" in validated:
            raise ValueError("title must be plain text and must not contain '<' or '>'")
        return validated

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        return _validate_non_blank(value, field_name="summary")

    @field_validator("modalities")
    @classmethod
    def _validate_unique_modalities(
        cls,
        values: list[EnvModality],
    ) -> list[EnvModality]:
        if len(set(values)) != len(values):
            raise ValueError("modalities must not contain duplicates")
        return values

    @field_validator("withheld")
    @classmethod
    def _validate_withheld_globs(cls, values: list[str]) -> list[str]:
        for pattern in values:
            _validate_relative_posix_path(
                pattern, field_name="withheld", allow_dot=False
            )
        return values

    @model_validator(mode="after")
    def _validate_kind_table(self) -> EnvPackageManifest:
        required_table = _KIND_TABLE_FIELD[self.kind]
        if getattr(self, required_table) is None:
            raise ValueError(
                f"kind {self.kind.value!r} requires the [{required_table}] table"
            )

        for other_kind, table_name in _KIND_TABLE_FIELD.items():
            if other_kind is not self.kind and getattr(self, table_name) is not None:
                raise ValueError(
                    f"[{table_name}] is only allowed for kind {other_kind.value!r}, "
                    f"not {self.kind.value!r}"
                )

        if self.kind is PackageKind.PYTHON_WHEEL:
            assert self.entrypoints is not None
            if self.base is None:
                missing_entrypoints = [
                    field_name
                    for field_name in ("world", "tasks", "verifier", "reference")
                    if getattr(self.entrypoints, field_name) is None
                ]
                if missing_entrypoints:
                    raise ValueError(
                        "python_wheel [entrypoints] must define: "
                        + ", ".join(missing_entrypoints)
                    )
            else:
                for override_item in self.base.override:
                    entrypoint_field = _FORK_OVERRIDE_ENTRYPOINT[override_item]
                    declared = getattr(self.entrypoints, entrypoint_field)
                    if not declared:
                        raise ValueError(
                            f"python_wheel fork overriding {override_item.value!r} "
                            f"must declare entrypoints.{entrypoint_field}"
                        )
        return self

    @property
    def ref(self) -> EnvRef:
        parsed = parse_ref(self.name)
        return EnvRef(handle=parsed.handle, name=parsed.name, version=self.version)

    @property
    def handle(self) -> str:
        return self.ref.handle

    @property
    def package_name(self) -> str:
        return self.ref.name


def _kind_table_schema_rules() -> list[dict[str, Any]]:
    rules: list[dict[str, Any]] = []
    for kind in PackageKind:
        required_table = _KIND_TABLE_FIELD[kind]
        table_properties: dict[str, Any] = {
            required_table: {"$ref": f"#/$defs/{_KIND_SCHEMA_DEFS[kind]}"}
        }
        for other_kind, other_table in _KIND_TABLE_FIELD.items():
            if other_kind is not kind:
                table_properties[other_table] = False
        rules.append(
            {
                "if": {
                    "properties": {"kind": {"const": kind.value}},
                    "required": ["kind"],
                },
                "then": {
                    "required": [required_table],
                    "properties": table_properties,
                },
            }
        )

    rules.append(
        {
            "if": {
                "properties": {"kind": {"const": PackageKind.PYTHON_WHEEL.value}},
                "required": ["kind"],
                "not": {"required": ["base"]},
            },
            "then": {
                "properties": {
                    "entrypoints": {
                        "required": ["world", "tasks", "verifier", "reference"],
                        "properties": {
                            "world": {"type": "string"},
                            "tasks": {"type": "string"},
                            "verifier": {"type": "string"},
                            "reference": {"type": "string"},
                        },
                    }
                }
            },
        }
    )
    return rules


def export_json_schema() -> dict[str, Any]:
    """Generate the closed Draft 2020-12 JSON Schema for alk-env.toml."""
    schema = EnvPackageManifest.model_json_schema(by_alias=True)
    schema["$schema"] = _JSON_SCHEMA_DRAFT
    schema["$id"] = MANIFEST_SCHEMA_ID
    schema["title"] = "Future AGI ALK Environment Package Manifest (v1)"
    schema["allOf"] = _kind_table_schema_rules()
    return schema


def export_json_schema_json() -> str:
    """Serialize the generated JSON Schema deterministically."""
    return json.dumps(export_json_schema(), indent=2, sort_keys=True) + "\n"


def schema_sha256() -> str:
    """Return the SHA-256 hex digest of the canonical serialized JSON Schema."""
    return hashlib.sha256(export_json_schema_json().encode("utf-8")).hexdigest()


def _load_toml_module() -> Any:
    try:
        import tomllib

        return tomllib
    except ImportError:
        import tomli

        return tomli


def load_manifest_toml(toml_text: str) -> EnvPackageManifest:
    """Parse and validate an alk-env.toml string."""
    toml_reader = _load_toml_module()
    decode_error = getattr(toml_reader, "TOMLDecodeError", ValueError)
    try:
        parsed = toml_reader.loads(toml_text)
    except decode_error as exc:
        raise ManifestError(f"Invalid TOML in {MANIFEST_FILENAME}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ManifestError(f"{MANIFEST_FILENAME} must decode to a TOML table")
    return EnvPackageManifest.model_validate(parsed)


def load_manifest(path: str | Path) -> EnvPackageManifest:
    """Load and validate an alk-env.toml file (or package directory containing one)."""
    target = Path(path)
    if target.is_dir():
        target = target / MANIFEST_FILENAME
    if not target.is_file():
        raise FileNotFoundError(f"Manifest file not found: {target}")
    return load_manifest_toml(target.read_text(encoding="utf-8"))
