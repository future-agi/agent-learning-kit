"""Closed registry of typed harness failure reasons and pure failure classifiers.

Each reason code maps to a deterministic attribution bucket (C2) and canonical
``RepairOwner``.  The failure-cause writer serializes only codes, portable
relative paths, and integer line numbers — never raw messages, stderr, secret
values, or absolute paths.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Iterable, Literal, Mapping, Sequence

from .diagnostics import DiagnosticLocation, RepairOwner
from .public_material import SECRET_CONTENT_PATTERNS

if TYPE_CHECKING:
    from packaging.specifiers import SpecifierSet

    from .credentials import CredentialManifest

if sys.version_info >= (3, 11):
    from enum import StrEnum as _StrEnum
else:  # pragma: no cover - Python 3.10 fallback
    from enum import Enum

    class _StrEnum(str, Enum):
        def __str__(self) -> str:
            return str(self.value)


Bucket = Literal["outside_scope", "user_actionable", "platform_internal"]

# Stays v2 with additive optional top-level ``tools`` entries (D1); older parsers ignore unknown keys.
FAILURE_CAUSE_SCHEMA_VERSION = 2
MAX_FAILURE_CAUSE_BYTES = 8192
MAX_CANDIDATES = 12
MAX_CANDIDATE_CHARS = 200
MAX_EVIDENCE = 8
MAX_EVIDENCE_LINE = 1_000_000
MAX_TOOLS = 12
MAX_TOOL_NAME_CHARS = 128
MAX_TOOL_PATH_CHARS = 128
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_SAFE_TOOL_PATH_RE = re.compile(r"^[A-Za-z0-9_./:-]{1,128}$")
NO_ERROR_GIVEN = "no error given"


class Binding(_StrEnum):
    """Closed vocabulary describing whether and why the world can bind a declared tool."""

    BOUND = "bound"
    FACTORY_CREATED = "factory_created"
    NOT_MODULE_LEVEL = "not_module_level"
    NO_ENTRYPOINT = "no_entrypoint"
    STARTED_AS_SCRIPT = "started_as_script"
    # Shared Platform/docs vocabulary; ALK does not emit import_failed statically yet.
    IMPORT_FAILED = "import_failed"
    CALL_FAILED = "call_failed"


@dataclass(frozen=True)
class ToolBinding:
    """Binding verdict for one tool, with optional portable source location of its declaration."""

    tool: str
    code: Binding
    path: str | None = None
    line: int | None = None


class ReasonCode(_StrEnum):
    """Closed C2 registry of typed harness failure reason codes."""

    RUNTIME_LANGUAGE_UNSUPPORTED = "runtime_language_unsupported"
    VOICE_TRANSPORT_UNSUPPORTED = "voice_transport_unsupported"
    UNSUPPORTED_CHAT_INGRESS = "unsupported_chat_ingress"
    SOURCE_SCHEMA_UNSUPPORTED = "source_schema_unsupported"
    GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS = "generated_runtime_entrypoint_ambiguous"
    CALLBACK_ENTRYPOINT_AMBIGUOUS = "callback_entrypoint_ambiguous"
    GENERATED_RUNTIME_EXTRA_OMITTED = "generated_runtime_extra_omitted"
    RUNTIME_ENV_VAR_MISSING = "runtime_env_var_missing"
    NPM_LOCKFILE_OUT_OF_SYNC = "npm_lockfile_out_of_sync"
    PYTHON_VERSION_UNSUPPORTED = "python_version_unsupported"
    COMPOSE_DEPENDENCY_EXITED = "compose_dependency_exited"
    AGENT_CRASHED_ON_START = "agent_crashed_on_start"
    DEPENDS_ON_TIMEOUT = "depends_on_timeout"
    BUILD_CACHE_UNAVAILABLE = "build_cache_unavailable"
    REPAIR_EXHAUSTED = "repair_exhausted"
    TOOL_NOT_BOUND = "tool_not_bound"
    JS_MANIFEST_INVALID = "js_manifest_invalid"
    AGENT_POSTGRES_ROLE_MISSING = "agent_postgres_role_missing"


REASON_BUCKETS: Mapping[ReasonCode, Bucket] = MappingProxyType(
    {
        ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED: "outside_scope",
        ReasonCode.VOICE_TRANSPORT_UNSUPPORTED: "outside_scope",
        ReasonCode.UNSUPPORTED_CHAT_INGRESS: "outside_scope",
        ReasonCode.SOURCE_SCHEMA_UNSUPPORTED: "outside_scope",
        ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS: "user_actionable",
        ReasonCode.CALLBACK_ENTRYPOINT_AMBIGUOUS: "user_actionable",
        ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED: "user_actionable",
        ReasonCode.RUNTIME_ENV_VAR_MISSING: "user_actionable",
        ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC: "user_actionable",
        ReasonCode.PYTHON_VERSION_UNSUPPORTED: "user_actionable",
        ReasonCode.COMPOSE_DEPENDENCY_EXITED: "user_actionable",
        ReasonCode.AGENT_CRASHED_ON_START: "user_actionable",
        ReasonCode.DEPENDS_ON_TIMEOUT: "platform_internal",
        ReasonCode.BUILD_CACHE_UNAVAILABLE: "platform_internal",
        ReasonCode.REPAIR_EXHAUSTED: "platform_internal",
        ReasonCode.TOOL_NOT_BOUND: "user_actionable",
        ReasonCode.JS_MANIFEST_INVALID: "user_actionable",
        ReasonCode.AGENT_POSTGRES_ROLE_MISSING: "user_actionable",
    }
)

REASON_OWNERS: Mapping[ReasonCode, RepairOwner] = MappingProxyType(
    {
        ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED: RepairOwner.UNSUPPORTED,
        ReasonCode.VOICE_TRANSPORT_UNSUPPORTED: RepairOwner.UNSUPPORTED,
        ReasonCode.UNSUPPORTED_CHAT_INGRESS: RepairOwner.UNSUPPORTED,
        ReasonCode.SOURCE_SCHEMA_UNSUPPORTED: RepairOwner.UNSUPPORTED,
        ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS: RepairOwner.SOURCE,
        ReasonCode.CALLBACK_ENTRYPOINT_AMBIGUOUS: RepairOwner.SOURCE,
        ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED: RepairOwner.SOURCE,
        ReasonCode.RUNTIME_ENV_VAR_MISSING: RepairOwner.SOURCE,
        ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC: RepairOwner.SOURCE,
        ReasonCode.PYTHON_VERSION_UNSUPPORTED: RepairOwner.SOURCE,
        ReasonCode.COMPOSE_DEPENDENCY_EXITED: RepairOwner.SOURCE,
        ReasonCode.AGENT_CRASHED_ON_START: RepairOwner.AGENT,
        ReasonCode.DEPENDS_ON_TIMEOUT: RepairOwner.INFRASTRUCTURE,
        ReasonCode.BUILD_CACHE_UNAVAILABLE: RepairOwner.INFRASTRUCTURE,
        ReasonCode.REPAIR_EXHAUSTED: RepairOwner.AUTHORING,
        ReasonCode.TOOL_NOT_BOUND: RepairOwner.SOURCE,
        ReasonCode.JS_MANIFEST_INVALID: RepairOwner.SOURCE,
        ReasonCode.AGENT_POSTGRES_ROLE_MISSING: RepairOwner.SOURCE,
    }
)

_REASON_CODE_VALUES = frozenset(code.value for code in ReasonCode)

# Closed prefix aliases that map to an existing frozen C2 ReasonCode without expanding
# alk_failure_buckets.v1.json (C1/C2 contract stays pinned to the frozen bucketed codes).
_PREFIX_REASON_ALIASES: Mapping[str, ReasonCode] = MappingProxyType(
    {
        "source_schema_alembic_unsupported": ReasonCode.SOURCE_SCHEMA_UNSUPPORTED,
        "generic_pipeline_source_schema_required": ReasonCode.SOURCE_SCHEMA_UNSUPPORTED,
    }
)

_EXACT_UNSUPPORTED_LANGUAGES: Mapping[str, str] = MappingProxyType(
    {
        "go": "Go",
        "golang": "Go",
        "rust": "Rust",
        "java": "Java",
        "ruby": "Ruby",
        "php": "PHP",
        "c#": "C#",
        "csharp": "C#",
        "dotnet": "C#",
        ".net": "C#",
        "c++": "C++",
        "cpp": "C++",
        "c": "C",
        "swift": "Swift",
        "kotlin": "Kotlin",
        "elixir": "Elixir",
        "scala": "Scala",
        "dart": "Dart",
        "zig": "Zig",
    }
)

_UNSUPPORTED_LANGUAGE_CUES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(?:\bgo\.mod\b|\bgolang\b|\bgo\b)"), "Go"),
    (re.compile(r"(?i)(?:\bcargo\.toml\b|\brust\b)"), "Rust"),
    (
        re.compile(r"(?i)(?:\bpom\.xml\b|\bbuild\.gradle(?:\.kts)?\b|\bjava\b)"),
        "Java",
    ),
    (re.compile(r"(?i)(?:\bgemfile\b|\bruby\b)"), "Ruby"),
    (re.compile(r"(?i)(?:\bcomposer\.json\b|\bphp\b)"), "PHP"),
    (re.compile(r"(?i)(?:(?<![a-z0-9_])c#(?![a-z0-9_])|\bcsharp\b|\.csproj\b)"), "C#"),
    (
        re.compile(
            r"(?i)(?:(?<![a-z0-9_])c\+\+(?![a-z0-9_])|\bcpp\b|\bcmakelists\.txt\b)"
        ),
        "C++",
    ),
    (re.compile(r"(?i)(?:\bpackage\.swift\b|\bswift\b)"), "Swift"),
    (re.compile(r"(?i)\bkotlin\b"), "Kotlin"),
    (re.compile(r"(?i)(?:\bmix\.exs\b|\belixir\b)"), "Elixir"),
    (re.compile(r"(?i)(?:\bbuild\.sbt\b|\bscala\b)"), "Scala"),
    (re.compile(r"(?i)(?:\bpubspec\.yaml\b|\bdart\b)"), "Dart"),
    (re.compile(r"(?i)(?:\bbuild\.zig\b|\bzig\b)"), "Zig"),
)

# Multi-word PascalCase Python exception class name prefix (e.g. "BundleAuthorError",
# "AlembicSchemaUnsupported", "OSError") emitted by `f"{type(exc).__name__}: {exc}"`.
# Rejects lowercase prose ("wrapper: ..."), single title-cased words ("Note: ..."),
# and ALL_CAPS identifiers ("FOO_BAR: ...").
_EXCEPTION_CLASS_PREFIX_RE = re.compile(
    r"^(?:Exception|(?:[A-Z][a-z0-9]+|[A-Z]{2,}(?=[A-Z][a-z]))[A-Z][A-Za-z0-9_]*)$"
)
_MAX_EXCEPTION_PREFIX_STRIP = 3

_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SECRET_NOISE_RE = re.compile(r"(?i)\bsk-[a-z0-9_-]{8,}\b")

_ENV_MISSING_PATTERNS = (
    re.compile(r"""\bKeyError:\s*['"]([A-Z][A-Z0-9_]{1,63})['"]"""),
    re.compile(
        r"""(?i:missing\s+environment\s+variable)\s*:\s*['"]?([A-Z][A-Z0-9_]{1,63})['"]?"""
    ),
    re.compile(r"""['"]?([A-Z][A-Z0-9_]{1,63})['"]?\s+(?i:is\s+not\s+set)\b"""),
)

_NPM_LOCKFILE_SYNC_RE = re.compile(
    r"package\.json\s+and\s+package-lock\.json.{0,80}\bin\s+sync\b",
    re.IGNORECASE | re.DOTALL,
)
_NPM_EUSAGE_RE = re.compile(r"\bEUSAGE\b")
_NPM_LOCKFILE_CUE_RE = re.compile(
    r"(?:package-lock\.json|npm-shrinkwrap\.json|lock\s*file|\bnpm\s+ci\b|\bin\s+sync\b)",
    re.IGNORECASE,
)

_REQUIRES_PYTHON_PATTERNS = (
    re.compile(
        r"""(?i:requires[-_\s]python)\s*(?:is|[:=]|requires)?\s*['"`]?([<>=!~,\s0-9.*]+)['"`]?"""
    ),
    re.compile(
        r"""(?i:does\s+not\s+satisfy\s+Python)\s*['"`]?([<>=!~,\s0-9.*]+)['"`]?"""
    ),
    re.compile(
        r"""(?i:requires\s+a\s+different\s+Python:[^\n]*?not\s+in)\s*['"`]([^'"`\n]+)['"`]"""
    ),
    re.compile(
        r"""(?i:no\s+interpreter\s+found\s+for\s+Python)\s+['"`]?([<>=!~,\s0-9.*]+)['"`]?"""
    ),
)
_BARE_PYTHON_VERSION_RE = re.compile(r"^(\d+\.\d+)(?:\.\d+)?$")


def _contains_secret_noise(value: str) -> bool:
    raw = value.encode("utf-8", errors="ignore")
    if any(pattern.search(raw) for pattern in SECRET_CONTENT_PATTERNS):
        return True
    return bool(_SECRET_NOISE_RE.search(value))


def is_portable_relative_path(
    value: str, *, max_chars: int = MAX_CANDIDATE_CHARS
) -> bool:
    """Return True when ``value`` is a safe relative path/identifier with no ``/`` prefix or ``..``."""
    if not isinstance(value, str) or not value or len(value) > max_chars:
        return False
    if value.startswith(("/", "\\", "~")) or _WINDOWS_DRIVE_RE.match(value):
        return False
    if any(ch in value for ch in ("\x00", "\r", "\n", "\\")):
        return False
    parts = PurePosixPath(value).parts
    if not parts or ".." in parts:
        return False
    if _contains_secret_noise(value):
        return False
    return True


def portable_candidates(items: Iterable[str]) -> tuple[str, ...]:
    """Filter candidate strings to safe, deduplicated portable relative entries without raising."""
    return tuple(
        dict.fromkeys(item for item in items if is_portable_relative_path(item))
    )


def has_env_missing_signal(stderr: str) -> bool:
    """Fast check for whether ``stderr`` contains any missing-env-var pattern."""
    if not stderr:
        return False
    return any(pattern.search(stderr) is not None for pattern in _ENV_MISSING_PATTERNS)


def find_pyproject_line(pyproject_path: Path, token: str) -> int | None:
    """Return the first 1-based line number containing ``token`` in ``pyproject_path``."""
    try:
        text = pyproject_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for idx, line in enumerate(text.splitlines(), start=1):
        if token in line:
            return min(idx, MAX_EVIDENCE_LINE)
    return None


_TOML_TABLE_HEADER_RE = re.compile(
    r"""^\s*\[{1,2}\s*(?:[A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|'[^']*')"""
    r"""(?:\s*\.\s*(?:[A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|'[^']*'))*\s*\]{1,2}\s*(?:#.*)?$"""
)
_OPTIONAL_DEPS_HEADER_RE = re.compile(
    r"""^\s*\[\s*["']?project["']?\s*\.\s*["']?optional-dependencies["']?\s*\]\s*(?:#.*)?$"""
)
_TOML_KEY_ASSIGN_RE = re.compile(
    r"""^\s*(?P<quote>["']?)(?P<key>[A-Za-z0-9_.-]+)(?P=quote)\s*="""
)
_PEP503_SEP_RE = re.compile(r"[-_.]+")


def _canonical_extra_name(name: str) -> str:
    return _PEP503_SEP_RE.sub("-", name).lower()


def find_pyproject_optional_dependency_line(
    pyproject_path: Path, name: str
) -> int | None:
    """Return the 1-based line of ``name`` inside ``[project.optional-dependencies]``.

    Falls back to the ``[project.optional-dependencies]`` header line when the section
    exists but no matching key assignment is found inside it.
    """
    if not name:
        return None
    try:
        text = pyproject_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    target = _canonical_extra_name(name)
    in_section = False
    header_line: int | None = None
    for idx, line in enumerate(text.splitlines(), start=1):
        if _OPTIONAL_DEPS_HEADER_RE.match(line):
            in_section = True
            if header_line is None:
                header_line = idx
            continue
        if in_section:
            if _TOML_TABLE_HEADER_RE.match(line):
                in_section = False
                continue
            match = _TOML_KEY_ASSIGN_RE.match(line)
            if match and _canonical_extra_name(match.group("key")) == target:
                return min(idx, MAX_EVIDENCE_LINE)
    if header_line is not None:
        return min(header_line, MAX_EVIDENCE_LINE)
    return None


def find_env_read_locations(
    source_root: Path,
    names: Iterable[str],
    *,
    candidate_paths: Mapping[str, Iterable[str]] | None = None,
) -> dict[str, tuple[DiagnosticLocation, ...]]:
    """Locate 1-based line numbers for discovered env var reads inside ``source_root``."""
    root = source_root.resolve()
    resolved: dict[str, tuple[DiagnosticLocation, ...]] = {}
    max_file_bytes = 512 * 1024
    for name in names:
        if not isinstance(name, str) or not _ENV_NAME_RE.fullmatch(name):
            continue
        rel_paths = (candidate_paths or {}).get(name, ())
        pattern = re.compile(rf"\b{re.escape(name)}\b")
        found: list[DiagnosticLocation] = []
        for raw_rel in rel_paths:
            if not isinstance(raw_rel, str) or raw_rel.startswith(
                ("sdk:", "connector:")
            ):
                continue
            rel = raw_rel.partition(":")[0] if ":" in raw_rel else raw_rel
            if not is_portable_relative_path(rel):
                continue
            target = (root / rel).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                continue
            try:
                if target.stat().st_size > max_file_bytes:
                    continue
                content = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line_text in enumerate(content.splitlines(), start=1):
                if lineno > MAX_EVIDENCE_LINE:
                    break
                if pattern.search(line_text):
                    loc = DiagnosticLocation(source_path=rel, line=lineno)
                    if loc not in found:
                        found.append(loc)
                    if len(found) >= MAX_EVIDENCE:
                        break
            if len(found) >= MAX_EVIDENCE:
                break
        if found:
            resolved[name] = tuple(found)
    return resolved


def _valid_tool_name(name: Any) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and len(name) <= MAX_TOOL_NAME_CHARS
        and _TOOL_NAME_RE.fullmatch(name) is not None
        and not _contains_secret_noise(name)
    )


def _valid_tool_line(line: Any) -> bool:
    return (
        isinstance(line, int)
        and not isinstance(line, bool)
        and 1 <= line <= MAX_EVIDENCE_LINE
    )


def is_safe_tool_path(value: Any) -> bool:
    """Return True when ``value`` is a portable relative path accepted by Platform's ``_SAFE_PATH_RE``."""
    return (
        isinstance(value, str)
        and is_portable_relative_path(value, max_chars=MAX_TOOL_PATH_CHARS)
        and _SAFE_TOOL_PATH_RE.fullmatch(value) is not None
    )


def sanitize_tool_binding(item: Any) -> ToolBinding | None:
    """Normalize a ``ToolBinding`` to safe C1 bounds, dropping bad path/line without losing the tool."""
    if (
        not isinstance(item, ToolBinding)
        or not isinstance(item.code, Binding)
        or not _valid_tool_name(item.tool)
    ):
        return None
    safe_path = item.path if is_safe_tool_path(item.path) else None
    safe_line = (
        item.line
        if safe_path is not None and _valid_tool_line(item.line)
        else None
    )
    return ToolBinding(
        tool=item.tool,
        code=item.code,
        path=safe_path,
        line=safe_line,
    )


def sanitize_tool_bindings(
    items: Iterable[Any], *, limit: int = MAX_TOOLS
) -> tuple[ToolBinding, ...]:
    """Return deduplicated, sanitized ``ToolBinding`` entries bounded to ``limit``."""
    cleaned: list[ToolBinding] = []
    seen: set[str] = set()
    for raw in items:
        item = sanitize_tool_binding(raw)
        if item is None or item.tool in seen:
            continue
        seen.add(item.tool)
        cleaned.append(item)
        if len(cleaned) >= limit:
            break
    return tuple(cleaned)


@dataclass(frozen=True)
class FailureReason:
    """Typed, secret-safe reason carried by harness exceptions into failure-cause.json."""

    code: ReasonCode
    owner: RepairOwner
    candidates: tuple[str, ...] = ()
    evidence: tuple[DiagnosticLocation, ...] = ()
    tools: tuple[ToolBinding, ...] = ()
    # Non-serialized internal marker (excluded from equality, repr, and failure-cause.json):
    # True only when produced by an evaluated plan-time or build/runtime_unsupported Python
    # version check, distinguishing it from raw build_failed pip-log matches without matching
    # substrings of exception text.
    evaluated_python_refusal: bool = field(default=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.code, ReasonCode):
            raise ValueError(f"failure_reason_code_invalid: {self.code!r}")
        if not isinstance(self.owner, RepairOwner):
            raise ValueError(f"failure_reason_owner_invalid: {self.owner!r}")
        for candidate in self.candidates:
            if not isinstance(candidate, str) or not candidate:
                raise ValueError("failure_reason_candidate_must_be_non_empty")
            if (
                candidate.startswith(("/", "\\", "~"))
                or _WINDOWS_DRIVE_RE.match(candidate)
                or "\\" in candidate
                or ".." in PurePosixPath(candidate).parts
                or any(ch in candidate for ch in ("\x00", "\r", "\n"))
            ):
                raise ValueError("failure_reason_candidate_must_be_relative")
        for location in self.evidence:
            if not isinstance(location, DiagnosticLocation):
                raise ValueError("failure_reason_evidence_must_be_diagnostic_location")
        for item in self.tools:
            if not isinstance(item, ToolBinding):
                raise ValueError("failure_reason_tool_must_be_tool_binding")
            if not isinstance(item.code, Binding):
                raise ValueError(f"failure_reason_tool_code_invalid: {item.code!r}")
            if not _valid_tool_name(item.tool):
                raise ValueError("failure_reason_tool_name_invalid")
            if item.path is not None and not is_portable_relative_path(
                item.path, max_chars=MAX_CANDIDATE_CHARS
            ):
                raise ValueError("failure_reason_tool_path_must_be_relative")
            if item.line is not None and not _valid_tool_line(item.line):
                raise ValueError("failure_reason_tool_line_invalid")


def export_buckets() -> dict[str, str]:
    """Export sorted ``{reason_code: bucket}`` pinned to ``alk_failure_buckets.v1.json``."""
    return {
        code.value: REASON_BUCKETS[code]
        for code in sorted(REASON_BUCKETS, key=lambda item: item.value)
    }


def normalize_unsupported_language(text: str | None) -> str | None:
    """Map a raw language name or manifest cue to a closed display name, else ``None``."""
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    direct = _EXACT_UNSUPPORTED_LANGUAGES.get(cleaned.lower())
    if direct is not None:
        return direct
    for pattern, canonical in _UNSUPPORTED_LANGUAGE_CUES:
        if pattern.search(cleaned):
            return canonical
    return None


def _extract_env_candidate(detail: str) -> str | None:
    head = (
        detail.strip().split(maxsplit=1)[0].strip("`'\".,:;()")
        if detail.strip()
        else ""
    )
    if head and _ENV_NAME_RE.fullmatch(head):
        return head
    for pattern in _ENV_MISSING_PATTERNS:
        match = pattern.search(detail)
        if match is not None:
            return match.group(1)
    return None


def _strip_exception_class_prefixes(text: str) -> str:
    """Strip leading ``<ExceptionClass>: `` wrappers while preserving arbitrary prose."""
    current = text
    for _ in range(_MAX_EXCEPTION_PREFIX_STRIP):
        head, sep, rest = current.partition(": ")
        if not sep or not _EXCEPTION_CLASS_PREFIX_RE.fullmatch(head):
            break
        current = rest
    return current


def _reason_from_message(message: str) -> FailureReason | None:
    normalized = _strip_exception_class_prefixes(message)
    prefix, sep, rest = normalized.partition(": ")
    if not sep:
        return None
    if prefix in _REASON_CODE_VALUES:
        code = ReasonCode(prefix)
    else:
        alias_code = _PREFIX_REASON_ALIASES.get(prefix)
        if alias_code is None:
            return None
        code = alias_code

    candidates: tuple[str, ...] = ()
    evidence: tuple[DiagnosticLocation, ...] = ()
    if code is ReasonCode.RUNTIME_ENV_VAR_MISSING:
        env_name = _extract_env_candidate(rest)
        if env_name is not None:
            candidates = (env_name,)
    elif code is ReasonCode.RUNTIME_LANGUAGE_UNSUPPORTED:
        lang = normalize_unsupported_language(rest)
        if lang is not None:
            candidates = (lang,)
    elif code is ReasonCode.SOURCE_SCHEMA_UNSUPPORTED:
        loc_token, loc_sep, _tail = rest.partition(": ")
        if loc_sep:
            loc = _coerce_evidence_location(loc_token)
            if loc is not None and loc.line is not None:
                evidence = (loc,)
    return FailureReason(
        code=code,
        owner=REASON_OWNERS[code],
        candidates=candidates,
        evidence=evidence,
    )


def reason_of(exc: BaseException) -> FailureReason | None:
    """Return the typed ``FailureReason`` attached to ``exc`` or parsed from a closed prefix.

    Checks ``exc.reason`` (walking explicit ``__cause__`` links if an outer wrapper omitted it),
    then falls back to parsing a leading ``"<code>: "`` (after stripping leading
    ``<ExceptionClass>: `` wrapper prefixes) when ``<code>`` is in ``ReasonCode`` or
    ``_PREFIX_REASON_ALIASES``.  Free text whose leading prefix is unrecognized always
    returns ``None``.
    """
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        carried = getattr(current, "reason", None)
        if isinstance(carried, FailureReason):
            return carried
        current = current.__cause__

    for item in chain:
        parsed = _reason_from_message(str(item))
        if parsed is not None:
            return parsed
    return None


# Reasons that are a verdict on the submitted source, which no repair of a generated plan changes.
SOURCE_REFUSALS: frozenset[ReasonCode] = frozenset(
    {
        ReasonCode.SOURCE_SCHEMA_UNSUPPORTED,
        ReasonCode.JS_MANIFEST_INVALID,
    }
)


def refusal_of(exc: BaseException) -> FailureReason | None:
    """Return ``reason_of(exc)`` when its code is one of ``SOURCE_REFUSALS``, else ``None``."""
    reason = reason_of(exc)
    return reason if reason is not None and reason.code in SOURCE_REFUSALS else None


def _coerce_evidence_location(
    item: DiagnosticLocation | tuple[str, int] | str,
) -> DiagnosticLocation | None:
    if isinstance(item, DiagnosticLocation):
        if item.source_path is None or not is_portable_relative_path(item.source_path):
            return None
        return item
    if isinstance(item, tuple) and len(item) == 2:
        raw_path, raw_line = item
        if (
            isinstance(raw_path, str)
            and is_portable_relative_path(raw_path)
            and isinstance(raw_line, int)
            and not isinstance(raw_line, bool)
            and 1 <= raw_line <= MAX_EVIDENCE_LINE
        ):
            return DiagnosticLocation(source_path=raw_path, line=raw_line)
        return None
    if isinstance(item, str):
        # Skip synthetic origins like "sdk:..." or "connector:..." from CredentialRequirement.detected_from.
        if item.startswith(("sdk:", "connector:")):
            return None
        if ":" in item:
            raw_path, _sep, raw_line = item.rpartition(":")
            if (
                raw_line.isdigit()
                and is_portable_relative_path(raw_path)
                and 1 <= int(raw_line) <= MAX_EVIDENCE_LINE
            ):
                return DiagnosticLocation(source_path=raw_path, line=int(raw_line))
            return None
        if is_portable_relative_path(item):
            return DiagnosticLocation(source_path=item)
    return None


def _extract_discovered_env(
    discovered: (
        Iterable[str]
        | Mapping[str, Iterable[DiagnosticLocation | tuple[str, int] | str]]
        | CredentialManifest
    ),
    locations: Mapping[str, Sequence[DiagnosticLocation | tuple[str, int] | str]]
    | None,
) -> tuple[set[str], dict[str, list[DiagnosticLocation]]]:
    names: set[str] = set()
    by_name: dict[str, list[DiagnosticLocation]] = {}

    def _add_location(
        name: str, raw: DiagnosticLocation | tuple[str, int] | str
    ) -> None:
        loc = _coerce_evidence_location(raw)
        if loc is None:
            return
        bucket = by_name.setdefault(name, [])
        if loc not in bucket:
            bucket.append(loc)

    requirements = getattr(discovered, "requirements", None)
    if requirements is not None and not isinstance(discovered, (str, bytes, Mapping)):
        for req in requirements:
            env_name = getattr(req, "environment_name", None)
            if isinstance(env_name, str) and _ENV_NAME_RE.fullmatch(env_name):
                names.add(env_name)
                for origin in getattr(req, "detected_from", ()) or ():
                    _add_location(env_name, origin)
    elif isinstance(discovered, Mapping):
        for raw_name, raw_locs in discovered.items():
            if isinstance(raw_name, str) and _ENV_NAME_RE.fullmatch(raw_name):
                names.add(raw_name)
                if raw_locs is not None and not isinstance(raw_locs, (str, bytes)):
                    for item in raw_locs:
                        _add_location(raw_name, item)
    elif not isinstance(discovered, (str, bytes)):
        for raw_name in discovered:
            if isinstance(raw_name, str) and _ENV_NAME_RE.fullmatch(raw_name):
                names.add(raw_name)

    if locations:
        for raw_name, raw_locs in locations.items():
            if isinstance(raw_name, str) and _ENV_NAME_RE.fullmatch(raw_name):
                for item in raw_locs:
                    _add_location(raw_name, item)

    return names, by_name


def classify_env_missing(
    stderr: str,
    discovered: (
        Iterable[str]
        | Mapping[str, Iterable[DiagnosticLocation | tuple[str, int] | str]]
        | CredentialManifest
    ),
    *,
    locations: (
        Mapping[str, Sequence[DiagnosticLocation | tuple[str, int] | str]] | None
    ) = None,
    source_root: Path | None = None,
) -> FailureReason | None:
    """Classify a missing required environment variable when it matches a discovered read.

    Matches ``KeyError: '<NAME>'``, ``missing environment variable: <NAME>``, and
    ``<NAME> is not set`` only when ``<NAME>`` was discovered by
    ``credentials.discover_credentials`` (or passed in ``discovered``), and attaches
    the discovered portable read locations as evidence. When ``source_root`` is
    provided, line-less discovered paths are resolved to exact 1-based read lines.
    """
    if not stderr:
        return None
    discovered_names, discovered_locations = _extract_discovered_env(
        discovered, locations
    )
    if not discovered_names:
        return None

    matched: str | None = None
    earliest_pos: int | None = None
    for pattern in _ENV_MISSING_PATTERNS:
        for match in pattern.finditer(stderr):
            candidate = match.group(1)
            if candidate not in discovered_names:
                continue
            if earliest_pos is None or match.start() < earliest_pos:
                earliest_pos = match.start()
                matched = candidate

    if matched is None:
        return None

    raw_evidence = list(discovered_locations.get(matched, ()))
    if source_root is not None:
        lineless_paths = [
            loc.source_path
            for loc in raw_evidence
            if loc.source_path is not None and loc.line is None
        ]
        if lineless_paths:
            located = find_env_read_locations(
                source_root, (matched,), candidate_paths={matched: lineless_paths}
            ).get(matched, ())
            if located:
                lined_existing = [loc for loc in raw_evidence if loc.line is not None]
                merged: list[DiagnosticLocation] = []
                for loc in (*lined_existing, *located):
                    if loc not in merged:
                        merged.append(loc)
                raw_evidence = merged

    evidence = tuple(raw_evidence)[:MAX_EVIDENCE]
    return FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=(matched,),
        evidence=evidence,
    )


def classify_npm_lockfile(build_log: str) -> FailureReason | None:
    """Classify npm ``EUSAGE`` / out-of-sync ``package-lock.json`` build failures."""
    if not build_log:
        return None
    if _NPM_LOCKFILE_SYNC_RE.search(build_log):
        return FailureReason(
            code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
            owner=RepairOwner.SOURCE,
        )
    if _NPM_EUSAGE_RE.search(build_log) and _NPM_LOCKFILE_CUE_RE.search(build_log):
        return FailureReason(
            code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
            owner=RepairOwner.SOURCE,
        )
    return None


def specifier_admits_minor(minor: str, specifier: SpecifierSet) -> bool:
    """Return True if any patch release of ``minor`` satisfies ``specifier``.

    Used for hosted admissibility checks (e.g. recognizing exact patch pins such as
    ``==3.12.3`` or bounded patch intervals within a shipped minor in
    ``_pyproject_admits_native_python``), never for choosing which interpreter minor
    to execute or for generic ``classify_python_version`` matching.
    """
    from packaging.version import InvalidVersion, Version

    if Version(f"{minor}.0") in specifier or Version(f"{minor}.9999") in specifier:
        return True
    parts = minor.split(".")
    if len(parts) < 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return False
    target = (int(parts[0]), int(parts[1]))
    for clause in specifier:
        raw = clause.version.strip()
        if clause.operator == "===":
            if (
                re.fullmatch(r"\d+\.\d+(?:\.\d+)?", raw)
                and (raw == minor or raw.startswith(f"{minor}."))
                and raw in specifier
            ):
                return True
            continue
        cleaned = raw.rstrip("*")
        if cleaned.endswith("."):
            cleaned = cleaned[:-1]
        try:
            ver = Version(cleaned)
        except InvalidVersion:
            continue
        if (ver.major, ver.minor) != target:
            continue
        candidates = [
            ver,
            Version(f"{minor}.{ver.micro}"),
            Version(f"{minor}.{ver.micro + 1}"),
        ]
        if ver.micro > 0:
            candidates.append(Version(f"{minor}.{ver.micro - 1}"))
        if any(candidate in specifier for candidate in candidates):
            return True
    return False


def _specifier_supports_any_native(
    specifier_text: str, native_pythons: Sequence[str]
) -> bool | None:
    """Return True if any minor in ``native_pythons`` satisfies ``specifier_text``, False if none,
    or None if ``specifier_text`` is not a parseable version/specifier."""
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.version import Version

    cleaned = specifier_text.strip()
    if not cleaned:
        return None
    bare = _BARE_PYTHON_VERSION_RE.fullmatch(cleaned)
    if bare:
        return bare.group(1) in set(native_pythons)
    try:
        spec = SpecifierSet(cleaned)
    except InvalidSpecifier:
        return None
    if not str(spec):
        return None
    for minor in native_pythons:
        if Version(f"{minor}.0") in spec or Version(f"{minor}.9999") in spec:
            return True
    return False


def classify_python_version(
    requires_python: str | None = None,
    *,
    build_log: str = "",
    native_pythons: Sequence[str] = (),
    evidence: Sequence[DiagnosticLocation] = (),
) -> FailureReason | None:
    """Classify a ``requires-python`` mismatch against ``generated_runtime._NATIVE_PYTHONS``."""
    if not native_pythons:
        from .generated_runtime import _NATIVE_PYTHONS

        native_pythons = _NATIVE_PYTHONS

    safe_evidence = tuple(
        loc for item in evidence if (loc := _coerce_evidence_location(item)) is not None
    )[:MAX_EVIDENCE]

    if requires_python is not None and requires_python.strip():
        supported = _specifier_supports_any_native(requires_python, native_pythons)
        if supported is False:
            return FailureReason(
                code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
                owner=RepairOwner.SOURCE,
                evidence=safe_evidence,
            )
        return None

    if build_log:
        for pattern in _REQUIRES_PYTHON_PATTERNS:
            for match in pattern.finditer(build_log):
                spec_text = match.group(1).strip().rstrip(".,;)")
                supported = _specifier_supports_any_native(spec_text, native_pythons)
                if supported is False:
                    return FailureReason(
                        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
                        owner=RepairOwner.SOURCE,
                        evidence=safe_evidence,
                    )
    return None


def build_failure_cause_payload(
    cause: str | None,
    reason: FailureReason | None = None,
    *,
    kit_version: str,
    kit_sha: str | None = None,
) -> dict[str, Any]:
    """Build a C1 v2 ``failure-cause.json`` payload enforcing every size and path cap.

    The returned JSON document is guaranteed to serialize to at most 8 192 UTF-8 bytes
    and never contains messages, stderr, secret values, or absolute paths.
    """
    payload: dict[str, Any] = {
        "schema_version": FAILURE_CAUSE_SCHEMA_VERSION,
        "cause": cause,
        "kit_version": kit_version,
    }
    if kit_sha:
        payload["kit_sha"] = kit_sha

    if reason is not None:
        strict_tool_paths = reason.code is ReasonCode.TOOL_NOT_BOUND
        candidates: list[str] = []
        seen_candidates: set[str] = set()
        for item in reason.candidates:
            if not is_portable_relative_path(item, max_chars=MAX_CANDIDATE_CHARS):
                continue
            if strict_tool_paths and not is_safe_tool_path(item):
                continue
            if item in seen_candidates:
                continue
            seen_candidates.add(item)
            candidates.append(item)
            if len(candidates) >= MAX_CANDIDATES:
                break

        evidence: list[dict[str, Any]] = []
        seen_evidence: set[tuple[str, int]] = set()
        for loc in reason.evidence:
            path = loc.source_path
            line = loc.line
            if (
                path is None
                or not is_portable_relative_path(path, max_chars=MAX_CANDIDATE_CHARS)
                or (strict_tool_paths and not is_safe_tool_path(path))
                or not isinstance(line, int)
                or isinstance(line, bool)
                or not (1 <= line <= MAX_EVIDENCE_LINE)
            ):
                continue
            key = (path, line)
            if key in seen_evidence:
                continue
            seen_evidence.add(key)
            evidence.append({"path": path, "line": line})
            if len(evidence) >= MAX_EVIDENCE:
                break

        tools_payload: list[dict[str, Any]] = []
        for item in sanitize_tool_bindings(getattr(reason, "tools", ()), limit=MAX_TOOLS):
            entry: dict[str, Any] = {
                "name": item.tool,
                "binding": item.code.value,
            }
            if item.path is not None:
                entry["path"] = item.path
            if item.line is not None:
                entry["line"] = item.line
            tools_payload.append(entry)

        payload["reason"] = {
            "code": reason.code.value,
            "owner": reason.owner.value,
            "candidates": candidates,
        }
        payload["evidence"] = evidence
        if tools_payload:
            payload["tools"] = tools_payload

    def _encoded_size(body: Mapping[str, Any]) -> int:
        return len(json.dumps(body, separators=(",", ":")).encode("utf-8"))

    while _encoded_size(payload) > MAX_FAILURE_CAUSE_BYTES:
        if payload.get("tools"):
            payload["tools"] = payload["tools"][:-1]
            if not payload["tools"]:
                payload.pop("tools", None)
        elif payload.get("evidence"):
            payload["evidence"] = payload["evidence"][:-1]
        elif isinstance(payload.get("reason"), dict) and payload["reason"].get(
            "candidates"
        ):
            payload["reason"]["candidates"] = payload["reason"]["candidates"][:-1]
        elif "reason" in payload:
            payload.pop("reason", None)
            payload.pop("evidence", None)
            payload.pop("tools", None)
        else:
            payload["cause"] = None
            break

    return payload


__all__ = [
    "Binding",
    "Bucket",
    "FAILURE_CAUSE_SCHEMA_VERSION",
    "FailureReason",
    "MAX_CANDIDATES",
    "MAX_CANDIDATE_CHARS",
    "MAX_EVIDENCE",
    "MAX_EVIDENCE_LINE",
    "MAX_FAILURE_CAUSE_BYTES",
    "MAX_TOOLS",
    "MAX_TOOL_NAME_CHARS",
    "MAX_TOOL_PATH_CHARS",
    "NO_ERROR_GIVEN",
    "REASON_BUCKETS",
    "REASON_OWNERS",
    "ReasonCode",
    "SOURCE_REFUSALS",
    "ToolBinding",
    "build_failure_cause_payload",
    "classify_env_missing",
    "classify_npm_lockfile",
    "classify_python_version",
    "export_buckets",
    "find_env_read_locations",
    "find_pyproject_line",
    "find_pyproject_optional_dependency_line",
    "has_env_missing_signal",
    "is_portable_relative_path",
    "is_safe_tool_path",
    "normalize_unsupported_language",
    "portable_candidates",
    "reason_of",
    "refusal_of",
    "sanitize_tool_binding",
    "sanitize_tool_bindings",
]
