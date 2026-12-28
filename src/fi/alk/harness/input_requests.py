"""Typed build-time input requests, warm-wait polling, and deterministic policy helpers.

ALK asks a typed question only when the job advertises ``metadata.input_requests.version == 1``.
Questions are strictly bounded (at most two per build, one per subject), secret values never
enter ``input-request.json``, ``input-answer.json``, logs, LLM prompts, or ``build-inputs.json``,
and every build override is validated against closed allowlists without invoking a shell.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import os
import re
import sys
import time
import tokenize
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import features
from .diagnostics import DiagnosticLocation
from .failure_reasons import (
    MAX_CANDIDATE_CHARS,
    MAX_EVIDENCE,
    MAX_EVIDENCE_LINE,
    FailureReason,
    ReasonCode,
    is_portable_relative_path,
)

if sys.version_info >= (3, 11):
    import tomllib
    from enum import StrEnum as _StrEnum
else:  # pragma: no cover - Python 3.10 fallback
    from enum import Enum

    import tomli as tomllib

    class _StrEnum(str, Enum):
        def __str__(self) -> str:
            return str(self.value)


REQUEST_PATH = Path("/run/futureagi/input-request.json")
ANSWER_PATH = Path("/run/futureagi/input-answer.json")
EXIT_AWAITING_INPUT = 76  # 79 is reserved for input_needed.EXIT_NEEDS_INPUT

INPUT_REQUEST_SCHEMA_VERSION = 1
INPUT_ANSWER_SCHEMA_VERSION = 1
MAX_REQUEST_BYTES = 16_384
MAX_QUESTIONS_PER_BUILD = 2
MAX_OPTIONS = 12
MAX_ENTRYPOINT_OPTIONS = 8
MAX_PYTHON_EXTRAS = 8
MAX_PYTHON_EXTRA_CHARS = 40
MAX_PATH_LENGTH = 128
MAX_OPTION_CHARS = MAX_CANDIDATE_CHARS
_MAX_PYPROJECT_BYTES = 1_048_576
MAX_ANSWER_VALUE_CHARS = 512
MAX_ANSWER_LIST_ITEMS = 8

DEFAULT_WARM_SECONDS = 600
MIN_WARM_SECONDS = 60
MAX_WARM_SECONDS = 900

NODE_LOCKFILE_OPTIONS = ("use_committed", "ignore_and_resolve")
ENTRYPOINT_EXTENSIONS = (".py", ".js", ".mjs", ".ts")
BUILD_INPUTS_RELPATH = Path(".futureagi") / "build-inputs.json"
_OBSERVED_RELPATH = Path("generic-harness") / "observed.json"

SECRET_NAME_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PRIVATE|CREDENTIAL)", re.IGNORECASE
)
ENV_DENYLIST = re.compile(
    r"^(PATH|HOME|PYTHONPATH|PYTHONSTARTUP|PYTHONHOME|PYTHONINSPECT|PYTHONUSERBASE|"
    r"NODE_OPTIONS|NODE_PATH|NODE_EXTRA_CA_CERTS|"
    r"LD_.*|DYLD_.*|BASH_ENV|ENV|SHELLOPTS|BASHOPTS|IFS|CDPATH|ZDOTDIR|"
    r"PERL5OPT|PERL5LIB|RUBYOPT|JAVA_TOOL_OPTIONS|GCONV_PATH|"
    r"SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE|"
    r"TMPDIR|TMP|TEMP|LANG|LC_.*|TZ|"
    r".*_PROXY|NO_PROXY|FUTUREAGI_.*|ALK_.*|E2B_.*|FI_.*)$"
)
_SPAWN_GUARDED_ENV_NAMES = frozenset({"LIVEKIT_AGENT_NAME", "FI_WORKER_HEALTH_PORT"})
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_QUESTION_ID_RE = re.compile(r"^q_[0-9a-f]{16}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f]")
_EXTRA_NAME_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*$")
CALLBACK_ENTRYPOINT_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$"
)
_ARCHIVE_SKIP_DIRS = ("/.git/", "/node_modules/", "/__pycache__/", "/.venv/", "/venv/")
_STATEMENT_STARTS = frozenset({tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT})
_STATEMENT_ENDS = frozenset({tokenize.NEWLINE, tokenize.ENDMARKER})
_LAYOUT_TOKENS = frozenset({tokenize.NL, tokenize.COMMENT, tokenize.ENCODING})
_MAX_SOURCE_SCAN_BYTES = 512 * 1024
_REASON_CODE_VALUES = frozenset(code.value for code in ReasonCode)


class InputType(_StrEnum):
    """Closed C6 set of typed build input request kinds."""

    SUPPLY_MISSING_ENV_VAR = "supply_missing_env_var"
    CHOOSE_ENTRYPOINT = "choose_entrypoint"
    CHOOSE_BUILD_OVERRIDE = "choose_build_override"


def question_id(type_: InputType | str, subject: str) -> str:
    """Deterministic question identifier ``q_<16 hex>`` for ``(type_, subject)``."""
    raw_type = type_.value if isinstance(type_, InputType) else str(type_)
    digest = hashlib.sha256(f"{raw_type}:{subject}".encode("utf-8")).hexdigest()[:16]
    return f"q_{digest}"


def is_secret_env_name(name: str) -> bool:
    """Return True when an environment variable name must be treated as a secret."""
    return isinstance(name, str) and bool(SECRET_NAME_RE.search(name))


def is_allowed_input_env_name(name: str) -> bool:
    """Return True when ``name`` is a safe, non-reserved env var eligible for build input."""
    if not isinstance(name, str) or not _ENV_NAME_RE.fullmatch(name):
        return False
    if ENV_DENYLIST.match(name) or name in _SPAWN_GUARDED_ENV_NAMES:
        return False
    from .secrets import controller_name_reserved

    return not controller_name_reserved(name)


def _is_valid_env_var_name(name: str) -> bool:
    return is_allowed_input_env_name(name)


def _clamp_warm_seconds(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        return DEFAULT_WARM_SECONDS
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_WARM_SECONDS
    return max(MIN_WARM_SECONDS, min(MAX_WARM_SECONDS, parsed))


def _native_pythons() -> tuple[str, ...]:
    from .generated_runtime import _NATIVE_PYTHONS

    return tuple(sorted(_NATIVE_PYTHONS))


class InputEvidence(BaseModel):
    """Portable relative file:line evidence entry in C6 ``input-request.json``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    line: int = Field(ge=1, le=MAX_EVIDENCE_LINE)

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        if not _is_admissible_relative_path(value):
            raise ValueError("input_evidence_path_invalid")
        return value


class InputRequest(BaseModel):
    """C6 ``/run/futureagi/input-request.json`` schema (max 16 384 UTF-8 bytes)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = INPUT_REQUEST_SCHEMA_VERSION
    question_id: str
    type: InputType
    subject: str = Field(min_length=1, max_length=MAX_OPTION_CHARS)
    secret: bool = False
    options: tuple[str, ...] = ()
    evidence: tuple[InputEvidence, ...] = ()
    reason_code: str
    asked_at: float = Field(default_factory=time.time)

    @field_validator("question_id")
    @classmethod
    def _validate_question_id(cls, value: str) -> str:
        if not _QUESTION_ID_RE.fullmatch(value):
            raise ValueError("input_request_question_id_invalid")
        return value

    @field_validator("subject")
    @classmethod
    def _validate_subject(cls, value: str) -> str:
        if _CONTROL_CHAR_RE.search(value):
            raise ValueError("input_request_subject_invalid")
        return value

    @field_validator("options")
    @classmethod
    def _validate_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > MAX_OPTIONS:
            raise ValueError("input_request_too_many_options")
        for item in value:
            if (
                not item
                or len(item) > MAX_OPTION_CHARS
                or _CONTROL_CHAR_RE.search(item)
            ):
                raise ValueError("input_request_option_invalid")
        return value

    @field_validator("evidence")
    @classmethod
    def _validate_evidence(
        cls, value: tuple[InputEvidence, ...]
    ) -> tuple[InputEvidence, ...]:
        if len(value) > MAX_EVIDENCE:
            raise ValueError("input_request_too_much_evidence")
        return value

    @field_validator("reason_code")
    @classmethod
    def _validate_reason_code(cls, value: str) -> str:
        if value not in _REASON_CODE_VALUES:
            raise ValueError("input_request_reason_code_invalid")
        return value

    @field_validator("asked_at")
    @classmethod
    def _validate_asked_at(cls, value: float) -> float:
        if isinstance(value, bool) or not math.isfinite(value) or value < 0:
            raise ValueError("input_request_asked_at_invalid")
        return float(value)

    @model_validator(mode="after")
    def _validate_shape_and_size(self) -> InputRequest:
        if self.type is InputType.SUPPLY_MISSING_ENV_VAR:
            if not _is_valid_env_var_name(self.subject):
                raise ValueError("input_request_env_subject_invalid")
            if self.options:
                raise ValueError("input_request_env_must_not_have_options")
            if not self.evidence:
                raise ValueError("input_request_env_evidence_required")
            if is_secret_env_name(self.subject) and not self.secret:
                raise ValueError("input_request_secret_name_must_be_secret")
        elif self.type is InputType.CHOOSE_ENTRYPOINT:
            if (
                len(self.options) < 2
                or len(self.options) > MAX_ENTRYPOINT_OPTIONS
                or len(set(self.options)) != len(self.options)
            ):
                raise ValueError("input_request_entrypoint_options_invalid")
        elif self.type is InputType.CHOOSE_BUILD_OVERRIDE:
            if self.subject not in {"python_version", "node_lockfile", "python_extras"}:
                raise ValueError("input_request_override_subject_invalid")
            if not self.options or len(set(self.options)) != len(self.options):
                raise ValueError("input_request_override_options_invalid")
            if self.subject == "python_version" and any(
                opt not in _native_pythons() for opt in self.options
            ):
                raise ValueError("input_request_python_version_option_invalid")
            if self.subject == "node_lockfile" and any(
                opt not in NODE_LOCKFILE_OPTIONS for opt in self.options
            ):
                raise ValueError("input_request_node_lockfile_option_invalid")
            if self.subject == "python_extras" and (
                len(self.options) > MAX_PYTHON_EXTRAS
                or any(
                    len(opt) > MAX_PYTHON_EXTRA_CHARS
                    or not _EXTRA_NAME_RE.fullmatch(opt)
                    for opt in self.options
                )
            ):
                raise ValueError("input_request_python_extras_option_invalid")
        encoded = json.dumps(
            self.model_dump(mode="json"), separators=(",", ":")
        ).encode("utf-8")
        if len(encoded) > MAX_REQUEST_BYTES:
            raise ValueError("input_request_too_large")
        return self


class InputAnswer(BaseModel):
    """C6 ``/run/futureagi/input-answer.json`` schema."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = INPUT_ANSWER_SCHEMA_VERSION
    question_id: str
    action: Literal["answer", "park_now"]
    value: str | tuple[str, ...] | None = None

    @field_validator("question_id")
    @classmethod
    def _validate_question_id(cls, value: str) -> str:
        if not _QUESTION_ID_RE.fullmatch(value):
            raise ValueError("input_answer_question_id_invalid")
        return value

    @model_validator(mode="after")
    def _validate_value(self) -> InputAnswer:
        if self.action == "park_now":
            if self.value is not None:
                raise ValueError("input_answer_park_now_forbids_value")
            return self
        if self.value is None:
            return self
        if isinstance(self.value, str):
            if (
                not self.value
                or len(self.value) > MAX_ANSWER_VALUE_CHARS
                or _CONTROL_CHAR_RE.search(self.value)
            ):
                raise ValueError("input_answer_value_invalid")
            return self
        if len(self.value) > MAX_ANSWER_LIST_ITEMS:
            raise ValueError("input_answer_list_too_long")
        for item in self.value:
            if (
                not isinstance(item, str)
                or not item
                or len(item) > MAX_ANSWER_VALUE_CHARS
                or _CONTROL_CHAR_RE.search(item)
            ):
                raise ValueError("input_answer_list_item_invalid")
        return self


class AwaitingInput(Exception):
    """Raised when authoring pauses so the platform can park and resume on user input."""

    def __init__(self, request: InputRequest) -> None:
        self.request = request
        super().__init__(f"awaiting input {request.question_id}")


def _is_admissible_relative_path(path: str) -> bool:
    """Match PLAT-3 ``_valid_relative_path``: portable, normalized, <= 128 chars, no ``work/`` or ``run/``."""
    if not isinstance(path, str) or path != path.strip():
        return False
    if not is_portable_relative_path(path, max_chars=MAX_PATH_LENGTH):
        return False
    if path.startswith(("work/", "run/")):
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _is_skipped_archive_path(rel_path: str) -> bool:
    """Match PLAT-3 ``_ARCHIVE_SKIP_DIRS`` so ALK never cites excluded archive folders."""
    lowered = "/" + rel_path.lower()
    return any(skip in lowered for skip in _ARCHIVE_SKIP_DIRS)


def _to_input_evidence(
    locations: Sequence[DiagnosticLocation],
) -> tuple[InputEvidence, ...]:
    items: list[InputEvidence] = []
    seen: set[tuple[str, int]] = set()
    for loc in locations:
        path = loc.source_path
        line = loc.line
        if (
            path is None
            or not _is_admissible_relative_path(path)
            or not isinstance(line, int)
            or isinstance(line, bool)
            or not (1 <= line <= MAX_EVIDENCE_LINE)
        ):
            continue
        key = (path, line)
        if key in seen:
            continue
        seen.add(key)
        items.append(InputEvidence(path=path, line=line))
        if len(items) >= MAX_EVIDENCE:
            break
    return tuple(items)


def _python_code_only(text: str) -> str:
    """Blank Python comments and standalone docstrings while preserving line numbers.

    Mirrors PLAT-3 ``hosted_harness_gateway._python_code_only``.
    """
    lines = io.StringIO(text).readlines()
    try:
        tokens = list(tokenize.generate_tokens(iter(lines).__next__))
    except (tokenize.TokenError, SyntaxError, UnicodeDecodeError):
        return text
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    chars = list(text)

    def blank(token: tokenize.TokenInfo) -> None:
        start = offsets[token.start[0] - 1] + token.start[1]
        end = offsets[token.end[0] - 1] + token.end[1]
        for index in range(start, end):
            if chars[index] != "\n":
                chars[index] = " "

    significant = [token for token in tokens if token.type not in _LAYOUT_TOKENS]
    for token in tokens:
        if token.type == tokenize.COMMENT:
            blank(token)
    index = 0
    while index < len(significant):
        previous = significant[index - 1].type if index else tokenize.NEWLINE
        if significant[index].type != tokenize.STRING or (
            previous not in _STATEMENT_STARTS
        ):
            index += 1
            continue
        end = index
        while end < len(significant) and significant[end].type == tokenize.STRING:
            end += 1
        if end == len(significant) or significant[end].type in _STATEMENT_ENDS:
            for token in significant[index:end]:
                blank(token)
        index = end
    return "".join(chars)


def _strip_js_comments_preserving_lines(text: str) -> str:
    """Strip JS/TS comments while preserving every newline (mirrors PLAT-3)."""
    out: list[str] = []
    quote = ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote or (ch == "\n" and quote != "`"):
                quote = ""
            i += 1
            continue
        if text.startswith("//", i):
            nl = text.find("\n", i)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
            continue
        if text.startswith("/*", i):
            close = text.find("*/", i + 2)
            end = n if close == -1 else close + 2
            out.append("\n" * text[i:end].count("\n"))
            i = end
            continue
        if ch in "'\"`":
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def env_read_patterns_for(name: str) -> tuple[re.Pattern[str], ...]:
    """Regex patterns matching environment variable reads shared with ``bundle_author_v2``."""
    esc = re.escape(name)
    return (
        re.compile(r"""\benviron\s*\[\s*["']""" + esc + r"""["']"""),
        re.compile(r"""\bprocess\.env\.""" + esc + r"""\b"""),
        re.compile(r"""\bprocess\.env\[\s*["'`]""" + esc + r"""["'`]\s*\]"""),
        re.compile(r"""\benviron\.get\s*\(\s*["']""" + esc + r"""["']"""),
        re.compile(r"""\bgetenv\s*\(\s*["']""" + esc + r"""["']"""),
        re.compile(r"""\bDeno\.env\.get\s*\(\s*["'`]""" + esc + r"""["'`]"""),
    )


def strip_comments_preserving_lines(path: str, text: str) -> str:
    """Strip comments from Python, JS/TS, or config text while keeping line numbers."""
    lower = path.lower()
    if lower.endswith(".py"):
        return _python_code_only(text)
    if lower.endswith((".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")):
        return _strip_js_comments_preserving_lines(text)
    return re.sub(r"(?m)(?:^|(?<=[ \t]))#.*$", "", text)


def _resolve_non_symlink_file(root: Path, rel_path: str) -> Path | None:
    """Return ``root / rel_path`` iff it is a regular file with no symlink components
    and size ``<= _MAX_SOURCE_SCAN_BYTES`` (matching PLAT-3 tar ``member.isfile()``)."""
    candidate = root / rel_path
    try:
        target = candidate.resolve(strict=True)
        if target != candidate or not target.is_relative_to(root):
            return None
        if not target.is_file() or target.is_symlink():
            return None
        if target.stat().st_size > _MAX_SOURCE_SCAN_BYTES:
            return None
    except OSError:
        return None
    return target


def _verified_env_evidence(
    source: Path, env_name: str, evidence: Sequence[InputEvidence]
) -> tuple[InputEvidence, ...]:
    """Return only evidence entries whose file exists inside ``source`` and reads ``env_name``
    within ``line ± 2`` (matching PLAT-3 ``admit_input_request``)."""
    root = source.resolve()
    patterns = env_read_patterns_for(env_name)
    verified: list[InputEvidence] = []
    for ev in evidence:
        if not _is_admissible_relative_path(ev.path) or _is_skipped_archive_path(
            ev.path
        ):
            continue
        target = _resolve_non_symlink_file(root, ev.path)
        if target is None:
            continue
        try:
            text = target.read_bytes().decode("utf-8", "ignore")
        except OSError:
            continue
        cleaned = strip_comments_preserving_lines(ev.path, text)
        lines = cleaned.splitlines()
        if ev.line < 1 or ev.line > len(lines):
            continue
        start = max(0, ev.line - 3)
        end = min(len(lines), ev.line + 2)
        window = "\n".join(lines[start:end])
        if any(pat.search(window) for pat in patterns):
            verified.append(ev)
    return tuple(verified)


def _read_root_pyproject(source: Path) -> dict[str, Any]:
    """Read root ``pyproject.toml`` only when it is a regular non-symlink file ``<= 1 MiB``."""
    root = source.resolve()
    pyproject = root / "pyproject.toml"
    try:
        target = pyproject.resolve(strict=True)
        if target != pyproject or not target.is_relative_to(root):
            return {}
        if not target.is_file() or target.is_symlink():
            return {}
        if target.stat().st_size > _MAX_PYPROJECT_BYTES:
            return {}
        document = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _declared_pyproject_scripts(source: Path) -> set[str]:
    document = _read_root_pyproject(source)
    project = document.get("project")
    scripts = project.get("scripts") if isinstance(project, dict) else None
    if not isinstance(scripts, dict):
        return set()
    return {
        str(name)
        for name in scripts
        if isinstance(name, str) and name.strip() and len(name) <= MAX_OPTION_CHARS
    }


def _callback_entrypoint_exists(root: Path, option: str) -> bool:
    """Validate ``module:fn`` against a real ``.py`` file inside ``root`` defining top-level ``fn``."""
    if not CALLBACK_ENTRYPOINT_RE.fullmatch(option):
        return False
    module_name, fn_name = option.split(":", 1)
    rel_mod = module_name.replace(".", "/")
    def_re = re.compile(rf"(?m)^(?:async\s+)?def\s+{re.escape(fn_name)}\s*\(")
    for rel_path in (f"{rel_mod}.py", f"{rel_mod}/__init__.py"):
        if not _is_admissible_relative_path(rel_path) or _is_skipped_archive_path(
            rel_path
        ):
            continue
        target = _resolve_non_symlink_file(root, rel_path)
        if target is None:
            continue
        try:
            text = target.read_bytes().decode("utf-8", "ignore")
        except OSError:
            continue
        if def_re.search(_python_code_only(text)):
            return True
    return False


def _verified_entrypoint_options(
    source: Path, candidates: Sequence[str]
) -> tuple[str, ...]:
    """Validate entrypoint options against ``source``: sorted, deduplicated, capped at 8."""
    root = source.resolve()
    declared_scripts = _declared_pyproject_scripts(root)
    valid: set[str] = set()
    for item in candidates:
        if (
            not isinstance(item, str)
            or not item
            or len(item) > MAX_OPTION_CHARS
            or _CONTROL_CHAR_RE.search(item)
        ):
            continue
        if item in declared_scripts:
            valid.add(item)
            continue
        if (
            _is_admissible_relative_path(item)
            and not _is_skipped_archive_path(item)
            and item.endswith(ENTRYPOINT_EXTENSIONS)
        ):
            if _resolve_non_symlink_file(root, item) is not None:
                valid.add(item)
                continue
        if _callback_entrypoint_exists(root, item):
            valid.add(item)
    return tuple(sorted(valid))[:MAX_ENTRYPOINT_OPTIONS]


def declared_python_extras(
    source: Path, *, evidence: Sequence[DiagnosticLocation] = ()
) -> tuple[str, ...]:
    """Read declared optional dependency extras from ``source/pyproject.toml`` (capped at 8).

    Matches PLAT-3 ``declared_python_extras_from_archive``: reads both
    ``[project.optional-dependencies]`` and ``[tool.poetry.extras]`` from root
    ``pyproject.toml``, enforcing PEP 508 extra syntax and the 40-char / 8-option caps.
    """
    del evidence
    document = _read_root_pyproject(source)
    if not document:
        return ()

    found: set[str] = set()
    project = document.get("project")
    optional = (
        project.get("optional-dependencies") if isinstance(project, dict) else None
    )
    if isinstance(optional, dict):
        for raw_name in optional:
            if (
                isinstance(raw_name, str)
                and len(raw_name) <= MAX_PYTHON_EXTRA_CHARS
                and _EXTRA_NAME_RE.fullmatch(raw_name)
            ):
                found.add(raw_name)
    tool = document.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    poetry_extras = poetry.get("extras") if isinstance(poetry, dict) else None
    if isinstance(poetry_extras, dict):
        for raw_name in poetry_extras:
            if (
                isinstance(raw_name, str)
                and len(raw_name) <= MAX_PYTHON_EXTRA_CHARS
                and _EXTRA_NAME_RE.fullmatch(raw_name)
            ):
                found.add(raw_name)
    return tuple(sorted(found))[:MAX_PYTHON_EXTRAS]


def _answer_value_allowed(req: InputRequest, answer: InputAnswer) -> bool:
    """Return True iff ``answer`` carries a valid, allowlisted non-secret value for ``req``."""
    if answer.question_id != req.question_id or answer.action != "answer":
        return False
    if req.secret:
        return False
    value = answer.value
    if req.type is InputType.SUPPLY_MISSING_ENV_VAR:
        if is_secret_env_name(req.subject) or not _is_valid_env_var_name(req.subject):
            return False
        return (
            isinstance(value, str)
            and 1 <= len(value) <= MAX_ANSWER_VALUE_CHARS
            and _CONTROL_CHAR_RE.search(value) is None
        )
    if req.type is InputType.CHOOSE_ENTRYPOINT:
        return isinstance(value, str) and value in req.options
    if req.type is InputType.CHOOSE_BUILD_OVERRIDE:
        if req.subject == "python_extras":
            if not isinstance(value, tuple):
                return False
            if len(value) > MAX_ANSWER_LIST_ITEMS:
                return False
            allowed = set(req.options)
            return all(isinstance(item, str) and item in allowed for item in value)
        if req.subject == "python_version":
            return (
                isinstance(value, str)
                and value in req.options
                and value in _native_pythons()
            )
        if req.subject == "node_lockfile":
            return (
                isinstance(value, str)
                and value in req.options
                and value in NODE_LOCKFILE_OPTIONS
            )
    return False


def _build_inputs_file(path: Path) -> Path:
    if path.name == BUILD_INPUTS_RELPATH.name or path.is_file():
        return path
    return path / BUILD_INPUTS_RELPATH


def write_build_input_env(authoring: Path, name: str, value: str) -> Path:
    """Persist one non-secret env var into ``authoring/.futureagi/build-inputs.json`` (0600)."""
    if not _is_valid_env_var_name(name):
        raise ValueError(f"build_input_env_name_invalid: {name}")
    if is_secret_env_name(name):
        raise ValueError(f"build_input_secret_forbidden: {name}")
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_ANSWER_VALUE_CHARS
        or _CONTROL_CHAR_RE.search(value)
    ):
        raise ValueError("build_input_env_value_invalid")

    target = authoring / BUILD_INPUTS_RELPATH
    target.parent.mkdir(parents=True, exist_ok=True)
    existing = load_build_input_env(target)
    existing[name] = value
    encoded = json.dumps(existing, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    target.unlink(missing_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(encoded)
    return target


def load_build_input_env(path: Path) -> dict[str, str]:
    """Load validated non-secret env vars from ``build-inputs.json`` (never returns secrets)."""
    target = _build_inputs_file(path)
    if not target.is_file():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for name, value in raw.items():
        if (
            isinstance(name, str)
            and isinstance(value, str)
            and value
            and len(value) <= MAX_ANSWER_VALUE_CHARS
            and _CONTROL_CHAR_RE.search(value) is None
            and _is_valid_env_var_name(name)
            and not is_secret_env_name(name)
        ):
            result[name] = value
    return result


def non_secret_build_input_env(job: Any) -> dict[str, str]:
    """Extract validated non-secret ``supply_missing_env_var`` values from ``job.metadata``.

    Returns ``{}`` unless the job advertises ``metadata.input_requests.version == 1``.
    """
    if not InputPolicy.from_job(job).enabled:
        return {}
    metadata = getattr(job, "metadata", None)
    raw_inputs = metadata.get("build_inputs") if isinstance(metadata, Mapping) else None
    result: dict[str, str] = {}
    if isinstance(raw_inputs, Mapping):
        for entry in raw_inputs.values():
            if not isinstance(entry, Mapping):
                continue
            if entry.get("type") != InputType.SUPPLY_MISSING_ENV_VAR.value:
                continue
            if entry.get("secret_ref_alias"):
                continue
            subject = entry.get("subject")
            value = entry.get("value")
            if (
                isinstance(subject, str)
                and isinstance(value, str)
                and value
                and _is_valid_env_var_name(subject)
                and not is_secret_env_name(subject)
                and len(value) <= MAX_ANSWER_VALUE_CHARS
                and _CONTROL_CHAR_RE.search(value) is None
            ):
                result[subject] = value
    return result


def sync_non_secret_build_inputs(job: Any, authoring: Path) -> dict[str, str]:
    """Materialize non-secret ``supply_missing_env_var`` answers from ``job.metadata`` to disk.

    No-op unless the job advertises ``metadata.input_requests.version == 1``.
    """
    if not InputPolicy.from_job(job).enabled:
        return {}
    for subject, value in non_secret_build_input_env(job).items():
        write_build_input_env(authoring, subject, value)
    return load_build_input_env(authoring)


def merge_job_input_state(source_job: Any, target_job: Any) -> None:
    """Carry in-memory ``build_inputs`` and ``build_overrides`` onto a reloaded job object."""
    src_meta = getattr(source_job, "metadata", None)
    dst_meta = getattr(target_job, "metadata", None)
    if not isinstance(src_meta, Mapping) or not isinstance(dst_meta, dict):
        return
    src_inputs = src_meta.get("build_inputs")
    if isinstance(src_inputs, Mapping) and src_inputs:
        dst_inputs = dst_meta.setdefault("build_inputs", {})
        if isinstance(dst_inputs, dict):
            for qid, entry in src_inputs.items():
                if isinstance(qid, str) and isinstance(entry, Mapping):
                    dst_inputs[qid] = dict(entry)
    src_overrides = src_meta.get("build_overrides")
    if isinstance(src_overrides, Mapping) and src_overrides:
        dst_overrides = dst_meta.setdefault("build_overrides", {})
        if isinstance(dst_overrides, dict):
            for key, value in src_overrides.items():
                if isinstance(key, str):
                    dst_overrides[key] = (
                        list(value) if isinstance(value, list) else value
                    )


def _load_observed_state(
    authoring: Path | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[str, ...]]]:
    """Read validated observed entrypoint answers and narrowed option lists from ``observed.json``."""
    if authoring is None:
        return {}, {}
    target = Path(authoring) / _OBSERVED_RELPATH
    if not target.is_file():
        return {}, {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, {}
    if not isinstance(raw, Mapping):
        return {}, {}

    answers: dict[str, dict[str, Any]] = {}
    raw_answers = raw.get("answers")
    if isinstance(raw_answers, Mapping):
        for qid, val in raw_answers.items():
            if not isinstance(qid, str) or not _QUESTION_ID_RE.fullmatch(qid):
                continue
            if isinstance(val, str) and is_portable_relative_path(
                val, max_chars=MAX_OPTION_CHARS
            ):
                answers[qid] = {
                    "type": InputType.CHOOSE_ENTRYPOINT.value,
                    "subject": "entrypoint",
                    "value": val,
                    "secret_ref_alias": None,
                }
            elif (
                isinstance(val, Mapping)
                and val.get("type") == InputType.CHOOSE_ENTRYPOINT.value
                and isinstance(val.get("value"), str)
                and is_portable_relative_path(val["value"], max_chars=MAX_OPTION_CHARS)
            ):
                answers[qid] = {
                    "type": InputType.CHOOSE_ENTRYPOINT.value,
                    "subject": str(val.get("subject") or "entrypoint"),
                    "value": val["value"],
                    "secret_ref_alias": None,
                }

    narrow: dict[str, tuple[str, ...]] = {}
    raw_narrow = raw.get("narrow")
    if isinstance(raw_narrow, Mapping):
        for qid, raw_opts in raw_narrow.items():
            if (
                not isinstance(qid, str)
                or not _QUESTION_ID_RE.fullmatch(qid)
                or not isinstance(raw_opts, list)
            ):
                continue
            opts = tuple(
                dict.fromkeys(
                    item
                    for item in raw_opts
                    if isinstance(item, str)
                    and is_portable_relative_path(item, max_chars=MAX_OPTION_CHARS)
                )
            )[:MAX_OPTIONS]
            if opts:
                narrow[qid] = opts

    return answers, narrow


def _observe_launch_enabled(job: Any) -> bool:
    if "observe_launch" not in features.FEATURES:
        return False
    return features.enabled("observe_launch", job)


@dataclass
class InputPolicy:
    """Per-build typed input request capability, state, and deterministic override lookup."""

    enabled: bool = False
    warm_seconds: int = DEFAULT_WARM_SECONDS
    answered: dict[str, dict[str, Any]] = field(default_factory=dict)
    overrides: dict[str, Any] = field(default_factory=dict)
    asked: set[str] = field(default_factory=set)
    narrow: dict[str, tuple[str, ...]] = field(default_factory=dict)
    _pending_requests: dict[str, InputRequest] = field(
        default_factory=dict, repr=False, compare=False
    )
    _asked_subjects: set[str] = field(default_factory=set, repr=False, compare=False)
    _job_metadata: dict[str, Any] | None = field(
        default=None, repr=False, compare=False
    )
    _observed_answered: set[str] = field(default_factory=set, repr=False, compare=False)
    _observe_enabled: bool = field(default=False, repr=False, compare=False)

    @classmethod
    def from_job(cls, job: Any, *, authoring: Path | None = None) -> InputPolicy:
        metadata = getattr(job, "metadata", None)
        if not isinstance(metadata, Mapping):
            metadata = {}
        raw_cap = metadata.get("input_requests")
        enabled = (
            isinstance(raw_cap, Mapping)
            and type(raw_cap.get("version")) is int
            and raw_cap.get("version") == 1
        )
        if isinstance(raw_cap, Mapping) and raw_cap.get("warm_seconds") is not None:
            warm_seconds = _clamp_warm_seconds(raw_cap.get("warm_seconds"))
        else:
            env_raw = os.environ.get("ALK_INPUT_WARM_SECONDS", "").strip()
            warm_seconds = (
                _clamp_warm_seconds(env_raw) if env_raw else DEFAULT_WARM_SECONDS
            )

        raw_answered = metadata.get("build_inputs")
        answered: dict[str, dict[str, Any]] = {}
        observed_answered: set[str] = set()
        if isinstance(raw_answered, Mapping):
            for key, entry in raw_answered.items():
                if isinstance(key, str) and isinstance(entry, Mapping):
                    answered[key] = dict(entry)

        observe_enabled = _observe_launch_enabled(job)
        obs_answers: dict[str, dict[str, Any]] = {}
        obs_narrow: dict[str, tuple[str, ...]] = {}
        if observe_enabled:
            obs_answers, obs_narrow = _load_observed_state(authoring)
            for qid, entry in obs_answers.items():
                if qid not in answered:
                    answered[qid] = entry
                    observed_answered.add(qid)
                elif answered[qid].get("value") == entry.get("value"):
                    observed_answered.add(qid)

        raw_overrides = metadata.get("build_overrides")
        overrides: dict[str, Any] = {}
        if isinstance(raw_overrides, Mapping):
            for key, value in raw_overrides.items():
                if isinstance(key, str):
                    overrides[key] = value

        return cls(
            enabled=enabled,
            warm_seconds=warm_seconds,
            answered=answered,
            overrides=overrides,
            narrow=obs_narrow,
            _job_metadata=metadata if isinstance(metadata, dict) else None,
            _observed_answered=observed_answered,
            _observe_enabled=observe_enabled,
        )

    def reload_observed(self, authoring: Path | None) -> None:
        """Reload ``observed.json`` into this policy after a kit-adaptation pass."""
        if not self._observe_enabled:
            return
        obs_answers, obs_narrow = _load_observed_state(authoring)
        for qid, entry in obs_answers.items():
            if qid not in self.answered:
                self.answered[qid] = entry
                self._observed_answered.add(qid)
            elif self.answered[qid].get("value") == entry.get("value"):
                self._observed_answered.add(qid)
        if obs_narrow:
            self.narrow.update(obs_narrow)

    def narrow_request(self, request: InputRequest) -> InputRequest:
        """Return ``request`` with options filtered by ``self.narrow`` when present."""
        allowed = self.narrow.get(request.question_id)
        if not allowed or not request.options:
            return request
        allowed_set = set(allowed)
        narrowed = tuple(opt for opt in request.options if opt in allowed_set)
        if not narrowed or narrowed == request.options:
            return request
        updated = InputRequest(
            question_id=request.question_id,
            type=request.type,
            subject=request.subject,
            secret=request.secret,
            options=narrowed,
            evidence=request.evidence,
            reason_code=request.reason_code,
            asked_at=request.asked_at,
        )
        self._pending_requests[request.question_id] = updated
        return updated

    def _subject_already_handled(self, subject: str) -> bool:
        if subject in self._asked_subjects:
            return True
        return any(
            isinstance(entry, Mapping) and entry.get("subject") == subject
            for entry in self.answered.values()
        )

    def question_for(
        self, reason: FailureReason | None, *, source: Path | None = None
    ) -> InputRequest | None:
        """Map a typed ``FailureReason`` to a bounded ``InputRequest``, or ``None``."""
        if not self.enabled or reason is None:
            return None
        user_questions = self.asked | (set(self.answered) - self._observed_answered)
        if len(user_questions) >= MAX_QUESTIONS_PER_BUILD:
            return None

        code = reason.code
        type_: InputType
        subject: str
        secret = False
        options: tuple[str, ...] = ()
        evidence = _to_input_evidence(reason.evidence)

        if code is ReasonCode.RUNTIME_ENV_VAR_MISSING:
            if source is None or not reason.candidates or not evidence:
                return None
            env_name = reason.candidates[0]
            if not _is_valid_env_var_name(env_name):
                return None
            verified_ev = _verified_env_evidence(source, env_name, evidence)
            if not verified_ev:
                return None
            type_ = InputType.SUPPLY_MISSING_ENV_VAR
            subject = env_name
            secret = is_secret_env_name(env_name)
            options = ()
            evidence = verified_ev
        elif code in {
            ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
            ReasonCode.CALLBACK_ENTRYPOINT_AMBIGUOUS,
        }:
            if source is None:
                return None
            candidates = _verified_entrypoint_options(source, reason.candidates)
            if len(candidates) < 2:
                return None
            type_ = InputType.CHOOSE_ENTRYPOINT
            subject = "entrypoint"
            options = candidates
        elif code is ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC:
            type_ = InputType.CHOOSE_BUILD_OVERRIDE
            subject = "node_lockfile"
            options = NODE_LOCKFILE_OPTIONS
        elif code is ReasonCode.PYTHON_VERSION_UNSUPPORTED:
            type_ = InputType.CHOOSE_BUILD_OVERRIDE
            subject = "python_version"
            options = _native_pythons()
        elif code is ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED:
            if source is None:
                return None
            extras = declared_python_extras(source, evidence=reason.evidence)
            if not extras:
                return None
            type_ = InputType.CHOOSE_BUILD_OVERRIDE
            subject = "python_extras"
            options = extras
        else:
            return None

        qid = question_id(type_, subject)
        if (
            qid in self.answered
            or qid in self.asked
            or self._subject_already_handled(subject)
        ):
            return None

        if options and qid in self.narrow:
            allowed_set = set(self.narrow[qid])
            narrowed = tuple(opt for opt in options if opt in allowed_set)
            if narrowed and (
                type_ is not InputType.CHOOSE_ENTRYPOINT or len(narrowed) >= 2
            ):
                options = narrowed

        request = InputRequest(
            question_id=qid,
            type=type_,
            subject=subject,
            secret=secret,
            options=options,
            evidence=evidence,
            reason_code=code.value,
        )
        self.asked.add(qid)
        self._asked_subjects.add(subject)
        self._pending_requests[qid] = request
        return request

    def release_unasked(self, request: InputRequest | None) -> None:
        """Undo reservation for a question intercepted by a kit adapter before asking the user."""
        if request is None:
            return
        if (
            request.question_id in self.answered
            and request.question_id not in self._observed_answered
        ):
            return
        self.asked.discard(request.question_id)
        self._pending_requests.pop(request.question_id, None)
        if not any(
            qid not in self._observed_answered
            and isinstance(entry, Mapping)
            and entry.get("subject") == request.subject
            for qid, entry in self.answered.items()
        ):
            self._asked_subjects.discard(request.subject)

    def apply(
        self,
        answer: InputAnswer,
        *,
        request: InputRequest | None = None,
        authoring: Path | None = None,
    ) -> None:
        """Validate and apply a non-secret answer against the exact offered request."""
        req = request or self._pending_requests.get(answer.question_id)
        if req is None:
            raise ValueError(f"input_answer_unknown_question: {answer.question_id}")
        if answer.question_id != req.question_id:
            raise ValueError("input_answer_question_mismatch")
        if answer.action != "answer":
            raise AwaitingInput(req)
        if req.secret or (
            req.type is InputType.SUPPLY_MISSING_ENV_VAR
            and is_secret_env_name(req.subject)
        ):
            raise AwaitingInput(req)
        if not _answer_value_allowed(req, answer):
            raise ValueError("input_answer_not_allowed")

        if req.type is InputType.CHOOSE_BUILD_OVERRIDE:
            stored_value: Any = (
                list(answer.value)
                if isinstance(answer.value, tuple)
                else str(answer.value)
            )
            self.overrides[req.subject] = stored_value
        else:
            stored_value = str(answer.value)

        entry = {
            "type": req.type.value,
            "subject": req.subject,
            "value": stored_value,
            "secret_ref_alias": None,
        }
        self.answered[req.question_id] = entry
        self.asked.add(req.question_id)
        self._asked_subjects.add(req.subject)

        if self._job_metadata is not None:
            build_inputs = self._job_metadata.setdefault("build_inputs", {})
            if isinstance(build_inputs, dict):
                build_inputs[req.question_id] = dict(entry)
            if req.type is InputType.CHOOSE_BUILD_OVERRIDE:
                build_overrides = self._job_metadata.setdefault("build_overrides", {})
                if isinstance(build_overrides, dict):
                    build_overrides[req.subject] = (
                        list(stored_value)
                        if isinstance(stored_value, list)
                        else stored_value
                    )

        if req.type is InputType.SUPPLY_MISSING_ENV_VAR and authoring is not None:
            write_build_input_env(authoring, req.subject, str(stored_value))

    def entrypoint_choice(self) -> str | None:
        """Return the answered entrypoint value if enabled or observed, else ``None``."""
        qid = question_id(InputType.CHOOSE_ENTRYPOINT, "entrypoint")
        if not self.enabled and not (
            self._observe_enabled and qid in self._observed_answered
        ):
            return None
        entry = self.answered.get(qid)
        if isinstance(entry, Mapping):
            value = entry.get("value")
            if isinstance(value, str) and value:
                return value
        return None

    def python_version_override(self) -> str | None:
        """Return an allowlisted ``python_version`` override if enabled and set, else ``None``."""
        if not self.enabled:
            return None
        value = self.overrides.get("python_version")
        if value is None:
            qid = question_id(InputType.CHOOSE_BUILD_OVERRIDE, "python_version")
            entry = self.answered.get(qid)
            if isinstance(entry, Mapping):
                value = entry.get("value")
        if isinstance(value, str) and value in _native_pythons():
            return value
        return None

    def node_lockfile_override(self) -> str | None:
        """Return an allowlisted ``node_lockfile`` override if enabled and set, else ``None``."""
        if not self.enabled:
            return None
        value = self.overrides.get("node_lockfile")
        if value is None:
            qid = question_id(InputType.CHOOSE_BUILD_OVERRIDE, "node_lockfile")
            entry = self.answered.get(qid)
            if isinstance(entry, Mapping):
                value = entry.get("value")
        if isinstance(value, str) and value in NODE_LOCKFILE_OPTIONS:
            return value
        return None

    def python_extras_override(self) -> tuple[str, ...] | None:
        """Return requested ``python_extras`` override names if enabled and set, else ``None``."""
        if not self.enabled:
            return None
        value = self.overrides.get("python_extras")
        if value is None:
            qid = question_id(InputType.CHOOSE_BUILD_OVERRIDE, "python_extras")
            entry = self.answered.get(qid)
            if isinstance(entry, Mapping):
                value = entry.get("value")
        if isinstance(value, (list, tuple)):
            items = tuple(
                item
                for item in value
                if isinstance(item, str)
                and len(item) <= MAX_PYTHON_EXTRA_CHARS
                and _EXTRA_NAME_RE.fullmatch(item)
            )[:MAX_PYTHON_EXTRAS]
            return items
        return None


_ACTIVE_INPUT_POLICY: ContextVar[InputPolicy | None] = ContextVar(
    "alk_active_input_policy", default=None
)


def active_input_policy(explicit: InputPolicy | None = None) -> InputPolicy | None:
    """Return ``explicit`` when supplied, else the current context's ``InputPolicy``."""
    return explicit if explicit is not None else _ACTIVE_INPUT_POLICY.get()


@contextmanager
def use_input_policy(policy: InputPolicy | None) -> Iterator[InputPolicy | None]:
    """Bind ``policy`` as the active ``InputPolicy`` for nested runtime/entrypoint checks."""
    token = _ACTIVE_INPUT_POLICY.set(policy)
    try:
        yield policy
    finally:
        _ACTIVE_INPUT_POLICY.reset(token)


def write_request(req: InputRequest, *, path: Path | None = None) -> None:
    """Write ``input-request.json`` using unlink + ``O_EXCL`` + mode ``0600`` (max 16 KiB).

    Also removes any stale/pre-existing ``ANSWER_PATH`` before writing ``REQUEST_PATH`` so a
    planted or leftover answer file cannot be consumed immediately.
    """
    encoded = json.dumps(req.model_dump(mode="json"), separators=(",", ":")).encode(
        "utf-8"
    )
    if len(encoded) > MAX_REQUEST_BYTES:
        raise ValueError("input_request_too_large")
    if path is None:
        try:
            ANSWER_PATH.unlink(missing_ok=True)
        except OSError:
            pass
    target = REQUEST_PATH if path is None else path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(encoded)


def clear_request(
    *, request_path: Path | None = None, answer_path: Path | None = None
) -> None:
    """Safely remove ``input-request.json`` and any stale ``input-answer.json``."""
    for target in (
        REQUEST_PATH if request_path is None else request_path,
        ANSWER_PATH if answer_path is None else answer_path,
    ):
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


async def await_answer(
    req: InputRequest,
    *,
    warm_seconds: float,
    sleeper: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    clock: Callable[[], float] | None = None,
    poll: float = 2.0,
) -> InputAnswer:
    """Poll ``ANSWER_PATH`` during the warm window; raise ``AwaitingInput`` on park or timeout.

    For a ``secret=True`` request, any ``"answer"`` action counts as ``park_now`` so secret
    bytes are never consumed from the answer file. Invalid or non-member option values are
    ignored while continuing to wait until a valid answer arrives or ``warm_seconds`` elapses.
    """
    now_fn = time.monotonic if clock is None else clock
    deadline = now_fn() + max(0.0, float(warm_seconds))
    poll_interval = max(0.01, float(poll))

    while True:
        target = ANSWER_PATH
        if target.is_file():
            answer: InputAnswer | None = None
            try:
                raw = target.read_bytes()
                if len(raw) <= MAX_REQUEST_BYTES:
                    answer = InputAnswer.model_validate_json(raw)
            except (OSError, ValueError):
                answer = None
            if answer is not None and answer.question_id == req.question_id:
                if answer.action == "park_now":
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise AwaitingInput(req)
                if req.secret:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise AwaitingInput(req)
                if _answer_value_allowed(req, answer):
                    return answer
        remaining = deadline - now_fn()
        if remaining <= 0:
            raise AwaitingInput(req)
        await sleeper(min(poll_interval, remaining))


__all__ = [
    "ANSWER_PATH",
    "AwaitingInput",
    "BUILD_INPUTS_RELPATH",
    "CALLBACK_ENTRYPOINT_RE",
    "DEFAULT_WARM_SECONDS",
    "ENTRYPOINT_EXTENSIONS",
    "ENV_DENYLIST",
    "EXIT_AWAITING_INPUT",
    "INPUT_ANSWER_SCHEMA_VERSION",
    "INPUT_REQUEST_SCHEMA_VERSION",
    "InputAnswer",
    "InputEvidence",
    "InputPolicy",
    "InputRequest",
    "InputType",
    "MAX_ANSWER_LIST_ITEMS",
    "MAX_ANSWER_VALUE_CHARS",
    "MAX_ENTRYPOINT_OPTIONS",
    "MAX_OPTIONS",
    "MAX_OPTION_CHARS",
    "MAX_PYTHON_EXTRAS",
    "MAX_PYTHON_EXTRA_CHARS",
    "MAX_QUESTIONS_PER_BUILD",
    "MAX_REQUEST_BYTES",
    "MAX_WARM_SECONDS",
    "MIN_WARM_SECONDS",
    "NODE_LOCKFILE_OPTIONS",
    "REQUEST_PATH",
    "SECRET_NAME_RE",
    "active_input_policy",
    "await_answer",
    "clear_request",
    "declared_python_extras",
    "is_allowed_input_env_name",
    "is_secret_env_name",
    "load_build_input_env",
    "merge_job_input_state",
    "non_secret_build_input_env",
    "question_id",
    "sync_non_secret_build_inputs",
    "use_input_policy",
    "write_build_input_env",
    "write_request",
]
