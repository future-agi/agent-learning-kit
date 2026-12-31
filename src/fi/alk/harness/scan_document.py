"""The agent scan's document, `agents.json`, in the shape the platform's reader accepts.

The platform treats a file its reader rejects as a failed reading and retries it, and the retry
would fail the same way. So every row is checked against the reader's rules before it is written,
a row that fails is left out rather than failing the scan, and the whole file is checked once more
before it leaves. The rules mirror the reader's serializer at the commit the fixture names; the
fixture test holds the two together.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .scan_entry import ENTRY_OPTIONS_KEPT, ENTRY_REASONS
from .scan_walk import (
    _GOOGLE_KEYS,
    _VERTEX_FLAGS,
    _kept_by_rank,
    _read_rank,
    fits_path_rule,
    sanitize_required_env_names,
)
from .scan_walk import ENV_NAMES_KEPT as ENV_NAMES_KEPT

if TYPE_CHECKING:
    from .job import HarnessJob
    from .scan_walk import Candidate

logger = logging.getLogger(__name__)

AGENTS_FILE = "agents.json"
SCHEMA_VERSION = "futureagi.agent-scan.v1"
MAX_AGENTS = 50
MAX_BYTES = 1_048_576
NAME_MAX = 255
EVIDENCE_MAX = 200
EVIDENCE_KEPT = 5

# The reader's words, in its order. The first ten are the frameworks it names.
FRAMEWORK_NAMES = (
    "langchain",
    "langgraph",
    "livekit",
    "claude_agent_sdk",
    "openai_agents",
    "pydantic_ai",
    "google_adk",
    "crewai",
    "pipecat",
    "deepagents",
    "other",
    "none",
    "unknown",
)
_NAMED = frozenset(FRAMEWORK_NAMES[:10])
_STATUSES = ("found", "none", "error")
_CONFIDENCES = ("high", "medium", "low")
_CONFIDENCE_RANK = {word: rank for rank, word in enumerate(_CONFIDENCES)}

# The reader's patterns, as written there. It trims a value before matching, and a trimmed value
# has no trailing line break, so `fullmatch` here gives the same verdicts as its `search`.
_SUBFOLDER_PATTERN = re.compile(
    r"^(?!/)(?!.*(^|/)\.{1,2}(/|$))[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$"
)
_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_CODE_PATTERN = re.compile(r"^[a-z0-9_]+$")

_TOP_KEYS = ("schema_version", "status", "commit_sha", "agents", "truncated", "error")
_AGENT_KEYS = (
    "name",
    "subfolder",
    "entry",
    "framework",
    "confidence",
    "evidence",
    "env_names",
    "estimates",
)
_OPTIONAL_AGENT_KEYS = (
    "required_env_names",
    "required_env_choices",
    "entry_options",
    "instrumentation",
    "code_project",
    "tools",
    "tool_names",
    "prompt",
    "run_mode",
    "install_command",
    "start_command",
    "framework_version",
    "secondary_frameworks",
    "env_names_truncated",
)
_INSTRUMENTATIONS = ("traceai", "opentelemetry", "none")
_ENTRY_OPTION_KEYS = ("path", "reason")
MODEL_PROVIDER_KEYS = frozenset(
    {
        "AGENTCC_API_KEY",
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "CO_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENERATIVE_AI_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "OPENAI_API_KEY",
    }
)
_KEYLESS_GOOGLE = _VERTEX_FLAGS | {"GOOGLE_APPLICATION_CREDENTIALS"}
MAX_ENV_CHOICES = 8
MAX_TOOLS_KEPT = 200
_FRAMEWORK_KEYS = ("name", "version", "label")
_ESTIMATE_KEYS = ("tools", "prompt_files")
_OPTIONAL_ESTIMATE_KEYS = ("tools_counted",)
_ERROR_KEYS = ("code", "message")

# Removed from names: control, format, surrogate and private-use characters. None of them shows
# as text, and a surrogate can't be written as UTF-8 at all.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co"})

# A sentence's one free part is a path, shortened to the room its template leaves. Every
# template leaves at least this much, so a path always shows something more than its file name.
_PATH_ROOM = 120
_TEMPLATES = {
    "builds": "Builds with {detail} in {where}.",
    "graph": "Its langgraph.json lists a graph: {where}.",
    "custom_agent": "Runs a tool-calling agent loop with {detail} in {where}.",
    "agent_py": "An agent.py using a framework or a model provider: {where}.",
    # The provider's name follows "for", so no article has to agree with it.
    "client": "Creates a client for {detail} in {where}.",
    "model": "Calls a chat model through {detail} in {where}.",
    "project": "Its project file is {where}.",
    "openai_agents_set_aside": (
        "Uses the OpenAI Agents SDK, set aside because a folder named agents/ shadows it."
    ),
    "shares_folder": (
        "Another agent here shares this folder; for now only the folder can be picked."
    ),
    "graphs_may_stop": (
        "This folder's langgraph.json lists more than one graph, so a build may stop."
    ),
    "agent_py_may_stop": "More than one agent.py sits under this folder, so a build may stop.",
    "not_finished": "The framework check for this folder did not finish.",
    "partial": "Not every file under this folder could be read, so counts may be short.",
    "found_by_ai": "Found by the AI step, not by the code check.",
}
_LONGEST_TEMPLATE = max(len(template) for template in _TEMPLATES.values())
_UNNAMED_PATH = "a file in this folder"
_DETAIL = re.compile(r"[A-Za-z0-9_.-]{1,40}")
_DETAIL_FALLBACK = {
    "builds": "an agent framework",
    "custom_agent": "a model provider",
    "client": "a model provider",
    "model": "an agent framework",
}
_FRAMEWORK_TITLES = {
    "langchain": "LangChain",
    "langgraph": "LangGraph",
    "livekit": "LiveKit Agents",
    "claude_agent_sdk": "the Claude Agent SDK",
    "openai_agents": "the OpenAI Agents SDK",
    "pydantic_ai": "Pydantic AI",
    "google_adk": "Google ADK",
    "crewai": "CrewAI",
    "pipecat": "Pipecat",
    "deepagents": "Deep Agents",
    "omega": "Omega",
}
# Line numbers past this are a broken fact, and would eat the room the path needs.
_LINE_SHOWN_BELOW = 10_000_000


@dataclass(frozen=True)
class Row:
    candidate: Candidate
    framework: dict[str, Any]
    finished: bool
    found_by_ai: bool
    required_env_names: tuple[str, ...] = ()
    required_env_choices: tuple[tuple[str, ...], ...] = ()
    entry_options: tuple[tuple[str, str], ...] = ()
    instrumentation: str = "none"
    code_project: str | None = None
    tools: tuple[dict[str, Any], ...] | None = None
    tool_names: tuple[str, ...] | None = None
    prompt: dict[str, Any] | None = None
    run_mode: dict[str, Any] | str | None = None
    install_command: str | None = None
    start_command: str | None = None
    framework_version: str | None = None
    secondary_frameworks: tuple[str, ...] | None = None
    tools_counted: bool | None = None


class ScanResultInvalid(Exception):
    """The document as a whole breaks the platform's rules, so writing it would only be retried."""

    def __init__(self, problem: str) -> None:
        super().__init__(
            f"The agent list breaks the platform's rules at {problem}; "
            "this is a fault in the scan, not in the repository."
        )
        self.problem = problem


def _clean_name(text: str) -> str:
    """``text`` without hidden characters, its runs of any kind of space made one space."""
    # Spaces first: a tab or line break is itself a control character, and dropping it before
    # splitting would join the words on either side of it.
    words = (
        "".join(ch for ch in word if unicodedata.category(ch) not in _HIDDEN_CATEGORIES)
        for word in text.split()
    )
    return " ".join(word for word in words if word)


def root_name(job: HarnessJob) -> str:
    """The name for an agent at the repository's root."""
    choices: list[str] = []
    named = job.metadata.get("agent_name")
    if isinstance(named, str):
        choices.append(named)
    repository = job.source.repository
    if isinstance(repository, str):
        choices.append(repository.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"))
    for choice in choices:
        cleaned = _clean_name(choice)
        if cleaned:
            return cleaned
    return "agent"


def _base_name(subfolder: str, root: str) -> str:
    last = subfolder.rsplit("/", 1)[-1] if subfolder else ""
    for choice in (last, root):
        cleaned = _clean_name(choice)
        if cleaned:
            return cleaned
    return "agent"


def _names(rows: Sequence[Row], root: str) -> list[str]:
    bases = [_base_name(row.candidate.subfolder, root)[:NAME_MAX] for row in rows]
    names = list(bases)
    for suffix_of in (lambda entry: entry.rsplit("/", 1)[-1], lambda entry: entry):
        counts = Counter(names)
        names = [
            _with_suffix(base, f" ({suffix_of(row.candidate.entry)})")
            if counts[name] > 1
            else name
            for base, name, row in zip(bases, names, rows)
        ]
    return names


def _with_suffix(base: str, suffix: str) -> str:
    # The suffix is what tells two agents apart, so the base gives way to it, and a suffix too
    # long on its own keeps its end, where the entry's file name is.
    if len(suffix) >= NAME_MAX:
        return suffix[-NAME_MAX:]
    return base[: NAME_MAX - len(suffix)] + suffix


def _shown_path(path: Any, room: int) -> str:
    if not isinstance(path, str) or not fits_path_rule(path):
        return _UNNAMED_PATH
    if len(path) <= room:
        return path
    parts = path.split("/")
    for start in range(1, len(parts)):
        tail = "…/" + "/".join(parts[start:])
        if len(tail) <= room:
            return tail
    return parts[-1][: max(room - 1, 0)] + "…"


def _detail(kind: str, detail: str) -> str:
    if kind in ("builds", "model") and detail in _FRAMEWORK_TITLES:
        return _FRAMEWORK_TITLES[detail]
    if _DETAIL.fullmatch(detail):
        return detail
    return _DETAIL_FALLBACK.get(kind, "")


def _sentence(kind: str, path: Any = "", line: Any = 0) -> str | None:
    """The fixed sentence for one fact, or ``None`` for a kind with no sentence.

    A path appears only when the platform's path rule accepts it, so no file name that rule
    refuses, and no character that can't be written, ever reaches the document.
    """
    head, _, detail = kind.partition(" ")
    template = _TEMPLATES.get(head)
    if template is None:
        return None
    words = {"detail": _detail(head, detail), "where": ""}
    if "{where}" in template:
        at_line = (
            f", line {line}"
            if isinstance(line, int)
            and not isinstance(line, bool)
            and 0 < line < _LINE_SHOWN_BELOW
            else ""
        )
        fixed = len(template.format(**words)) + len(at_line)
        words["where"] = _shown_path(path, EVIDENCE_MAX - fixed) + at_line
    sentence = template.format(**words)
    return (
        sentence
        if len(sentence) <= EVIDENCE_MAX
        else sentence[: EVIDENCE_MAX - 1] + "…"
    )


def _framework_name(row: Row) -> str:
    name = row.framework.get("name") if isinstance(row.framework, Mapping) else None
    return name if isinstance(name, str) else ""


def _confidence(row: Row, shares: bool) -> str:
    candidate = row.candidate
    name = _framework_name(row)
    if (
        candidate.side
        or row.found_by_ai
        or shares
        or candidate.build_may_stop
        or candidate.partial
        or not row.finished
        # A chat model alone may be one step of something larger, not an agent.
        or candidate.sign == "model"
    ):
        return "low"
    if candidate.sign == "custom_agent":
        return "medium"
    if name in ("unknown", "none"):
        return "low"
    if name in _NAMED and name in candidate.builds:
        return "high"
    return "medium"


def _order_key(row: Row, shares: bool) -> tuple[bool, int, str, str]:
    candidate = row.candidate
    return (
        candidate.side,
        _CONFIDENCE_RANK[_confidence(row, shares)],
        candidate.subfolder,
        candidate.entry,
    )


def _choice_key(row: Row, models_first: bool) -> tuple[bool, bool, int, str, str]:
    side, rank, subfolder, entry = _order_key(row, False)
    behind = (
        models_first
        and not side
        and not row.found_by_ai
        and row.candidate.sign in ("client", "model")
    )
    return (side, behind, rank, subfolder, entry)


def _evidence(row: Row, shares: bool) -> list[str]:
    candidate = row.candidate
    set_aside_shown = _framework_name(row) != "openai_agents"
    facts = [
        _sentence(kind, path, line)
        for kind, path, line in candidate.evidence
        if kind != "openai_agents_set_aside" or set_aside_shown
    ]
    caveats = [
        _sentence(kind)
        for kind, applies in (
            ("found_by_ai", row.found_by_ai),
            ("shares_folder", shares),
            ("graphs_may_stop", candidate.build_may_stop == "graphs"),
            ("agent_py_may_stop", candidate.build_may_stop == "agent_py"),
            ("not_finished", not row.finished),
            ("partial", candidate.partial),
        )
        if applies
    ]
    # The strongest fact leads; the caveats that explain a low confidence come before the rest.
    known = [sentence for sentence in facts if sentence]
    ordered = known[:1] + [sentence for sentence in caveats if sentence] + known[1:]
    return list(dict.fromkeys(ordered))[:EVIDENCE_KEPT]


def _env_rank(
    candidate: Candidate,
    required: frozenset[str],
    choice_members: frozenset[str] = frozenset(),
) -> Callable[[str], int]:
    unclear = frozenset(candidate.unclear_env)
    read = frozenset(
        name
        for name, kind, _, line in candidate.env_reads
        if kind == "optional" and line
    )

    def rank(name: str) -> int:
        if name in required:
            return _read_rank("required")
        if name in choice_members or name in unclear:
            return _read_rank("unclear")
        if name in read:
            return _read_rank("optional")
        return _read_rank("optional") + 1

    return rank


def _wire_row(row: Row, *, name: str, shares: bool) -> dict[str, Any]:
    candidate = row.candidate
    framework = row.framework
    read = {*candidate.required_env, *candidate.unclear_env}
    required = sanitize_required_env_names(
        [
            *candidate.required_env,
            *(env for env in row.required_env_names if env in read),
        ]
    )
    static_groups: list[tuple[str, ...]] = []
    for raw_group in row.required_env_choices:
        cleaned_group = tuple(dict.fromkeys(sanitize_required_env_names(raw_group)))[
            :20
        ]
        if len(cleaned_group) >= 2:
            static_groups.append(cleaned_group)
    choice_members = [env for grp in static_groups for env in grp]
    raw_merged_env = list(
        dict.fromkeys([*candidate.env_names, *required, *choice_members])
    )
    merged_env = _kept_by_rank(
        raw_merged_env,
        _env_rank(candidate, frozenset(required), frozenset(choice_members)),
    )
    env_names_truncated = bool(
        getattr(candidate, "env_names_truncated", False)
    ) or len(raw_merged_env) > len(merged_env)
    kept_env = set(merged_env)
    required = tuple(name for name in required if name in kept_env)
    required_set = set(required)
    choices: list[list[str]] = []
    seen_groups: set[tuple[str, ...]] = set()
    for grp in static_groups:
        if set(grp) & required_set:
            continue
        kept_grp = [env for env in grp if env in kept_env]
        if len(kept_grp) < 2:
            continue
        key = tuple(sorted(kept_grp))
        if key in seen_groups:
            continue
        seen_groups.add(key)
        choices.append(kept_grp)
        if len(choices) >= MAX_ENV_CHOICES:
            break
    chosen_choice_names = {env for grp in choices for env in grp}
    model_keys = _model_keys_read(candidate, kept_env)
    if (
        model_keys
        and not (set(model_keys) & required_set)
        and not (set(model_keys) & chosen_choice_names)
    ):
        if len(model_keys) == 1:
            required = (*required, *model_keys)
        elif len(choices) < MAX_ENV_CHOICES:
            choices.append(list(model_keys))
    estimates: dict[str, Any] = {
        "tools": candidate.tools,
        "prompt_files": candidate.prompt_files,
    }
    if row.tools_counted is not None:
        estimates["tools_counted"] = bool(row.tools_counted)
    payload: dict[str, Any] = {
        "name": name,
        "subfolder": candidate.subfolder,
        "entry": candidate.entry,
        "framework": dict(framework) if isinstance(framework, Mapping) else framework,
        "confidence": _confidence(row, shares),
        "evidence": _evidence(row, shares),
        "env_names": merged_env,
        **({"env_names_truncated": True} if env_names_truncated else {}),
        "required_env_names": list(required),
        **({"required_env_choices": choices} if choices else {}),
        **(
            {"instrumentation": row.instrumentation}
            if row.instrumentation in ("traceai", "opentelemetry")
            else {}
        ),
        "estimates": estimates,
        "entry_options": _entry_options(row),
    }
    if row.tools is not None:
        payload["tools"] = [dict(t) if isinstance(t, Mapping) else t for t in row.tools]
    if row.tool_names is not None:
        payload["tool_names"] = list(row.tool_names)
    if row.prompt is not None:
        payload["prompt"] = (
            dict(row.prompt) if isinstance(row.prompt, Mapping) else row.prompt
        )
    if row.run_mode is not None:
        payload["run_mode"] = (
            dict(row.run_mode) if isinstance(row.run_mode, Mapping) else row.run_mode
        )
    if row.install_command is not None:
        payload["install_command"] = row.install_command
    if row.start_command is not None:
        payload["start_command"] = row.start_command
    if row.framework_version is not None:
        payload["framework_version"] = row.framework_version
    if row.secondary_frameworks is not None:
        payload["secondary_frameworks"] = list(row.secondary_frameworks)
    if row.code_project is not None:
        payload["code_project"] = row.code_project
    return payload


def _entry_options(row: Row) -> list[dict[str, str]]:
    entry = row.candidate.entry
    first = next(
        (
            reason
            for path, reason in row.entry_options
            if path == entry and reason in ENTRY_REASONS
        ),
        "picked",
    )
    others = [
        {"path": path, "reason": reason}
        for path, reason in dict(row.entry_options).items()
        if path != entry and fits_path_rule(path) and reason in ENTRY_REASONS
    ]
    return [{"path": entry, "reason": first}, *others][:ENTRY_OPTIONS_KEPT]


def _model_keys_read(candidate: Candidate, kept_env: set[str]) -> tuple[str, ...]:
    code_reads = {
        name
        for name, kind, _, line in candidate.env_reads
        if line > 0 or kind == "required"
    }
    read = {
        name
        for name in (*candidate.required_env, *candidate.unclear_env, *code_reads)
        if name in MODEL_PROVIDER_KEYS and name in kept_env
    }
    if _KEYLESS_GOOGLE & set(candidate.env_names):
        read -= _GOOGLE_KEYS
    return tuple(sorted(read))


def _document(
    *,
    status: str,
    commit_sha: str | None,
    agents: list[dict[str, Any]],
    truncated: bool,
    error: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "commit_sha": commit_sha,
        "agents": agents,
        "truncated": truncated,
        "error": error,
    }


def _commit(commit_sha: str | None) -> str | None:
    if not isinstance(commit_sha, str):
        return None
    lowered = commit_sha.lower()
    return lowered if _COMMIT_PATTERN.fullmatch(lowered) else None


def choose_rows(
    rows: Sequence[Row], *, limit: int = MAX_AGENTS, models_first: bool = False
) -> tuple[list[Row], bool]:
    """The rows to write, one per entry and at most ``limit``, and whether any were left out.

    Who shares a folder isn't known until the rows are chosen, so the order here treats every
    row as alone in its folder. With ``models_first``, the model's rows outside side folders
    are chosen before the walk's rows that only call a model: the model was paid to look past
    those, so what it found is the likelier agent, and it must not be the row the cap drops.
    """
    seen: set[str] = set()
    unique: list[Row] = []
    for row in rows:
        if row.candidate.entry in seen:
            continue
        seen.add(row.candidate.entry)
        unique.append(row)
    unique.sort(key=lambda row: _choice_key(row, models_first))
    chosen = unique[: max(limit, 0)]
    return chosen, len(chosen) != len(rows)


def finish(
    *,
    rows: Sequence[Row],
    root_name: str,
    commit_sha: str | None,
    truncated: bool,
    error: tuple[str, str] | None,
    models_first: bool = False,
) -> tuple[bytes, bool]:
    """The bytes of ``agents.json``, and whether a row was left out by the cap or the self-check.

    Rows given with an error win: what was found is worth more than why the scan stopped early,
    and ``truncated`` says it stopped. ``models_first`` changes which rows are chosen, never
    the order they are written in.
    """
    root = _clean_name(root_name) or "agent"
    commit = _commit(commit_sha)
    chosen, dropped = choose_rows(rows, limit=MAX_AGENTS, models_first=models_first)

    kept: list[Row] = []
    for row in chosen:
        name = _base_name(row.candidate.subfolder, root)[:NAME_MAX]
        alone = _wire_row(row, name=name, shares=False)
        problems = wire_problems(
            _document(
                status="found",
                commit_sha=None,
                agents=[alone],
                truncated=False,
                error=None,
            )
        )
        if problems:
            logger.warning("agent scan: row left out, problem=%s", problems[0])
            dropped = True
            continue
        kept.append(row)

    folders = Counter(row.candidate.subfolder for row in kept)
    shares = [folders[row.candidate.subfolder] > 1 for row in kept]
    order = sorted(
        range(len(kept)), key=lambda index: _order_key(kept[index], shares[index])
    )
    kept = [kept[index] for index in order]
    shares = [shares[index] for index in order]
    names = _names(kept, root)
    agents = [
        _wire_row(row, name=name, shares=shared)
        for row, name, shared in zip(kept, names, shares)
    ]

    if rows and error is not None:
        logger.info("agent scan: error dropped for rows, code=%s", error[0])
    if agents:
        status, wire_error = "found", None
    elif error is not None and not rows:
        status, wire_error = "error", {"code": error[0], "message": error[1]}
    else:
        status, wire_error = "none", None
    document = _document(
        status=status,
        commit_sha=commit,
        agents=agents,
        truncated=bool(truncated or dropped or (rows and error is not None)),
        error=wire_error,
    )
    problems = wire_problems(document)
    if problems:
        raise ScanResultInvalid(problems[0])
    body = _encode_document(document)
    if len(body) > MAX_BYTES:
        body = _shed_optional_enrichment(document)
        problems = wire_problems(document)
        if problems:
            raise ScanResultInvalid(problems[0])
    if len(body) > MAX_BYTES:
        raise ScanResultInvalid("document.too_large")
    logger.info(
        "agent scan: rows written=%d left out=%d", len(agents), len(rows) - len(agents)
    )
    return body, dropped


def _encode_document(document: dict[str, Any]) -> bytes:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def _shed_optional_enrichment(document: dict[str, Any]) -> bytes:
    agents = document.get("agents")
    if not isinstance(agents, list) or not agents:
        return _encode_document(document)
    stages: tuple[Callable[[dict[str, Any]], Any], ...] = (
        lambda a: a.pop("tools", None),
        lambda a: (
            a["prompt"].__setitem__("prompt_text", "")
            if isinstance(a.get("prompt"), dict) and a["prompt"].get("prompt_text")
            else None
        ),
        lambda a: a.pop("tool_names", None),
        lambda a: a.pop("prompt", None),
        lambda a: a.pop("run_mode", None),
        lambda a: (
            a.pop("install_command", None),
            a.pop("start_command", None),
            a.pop("framework_version", None),
            a.pop("secondary_frameworks", None),
        ),
    )
    body = _encode_document(document)
    for shed in stages:
        if len(body) <= MAX_BYTES:
            return body
        for agent in agents:
            if isinstance(agent, dict):
                shed(agent)
        body = _encode_document(document)
    return body


def _at(where: str, key: str) -> str:
    return f"{where}.{key}" if where else key


def _keys_problems(
    value: Any,
    where: str,
    keys: tuple[str, ...],
    *,
    optional: tuple[str, ...] = (),
) -> list[str]:
    if not isinstance(value, dict):
        return [_at(where, "not_an_object")]
    problems = [_at(_at(where, key), "missing") for key in keys if key not in value]
    if set(value) - set(keys) - set(optional):
        problems.append(_at(where, "unknown_keys"))
    return problems


def _text_problems(
    value: Any,
    where: str,
    *,
    longest: int,
    nullable: bool = False,
    blank: bool = False,
    pattern: re.Pattern[str] | None = None,
) -> list[str]:
    if value is None:
        return [] if nullable else [f"{where}.null"]
    if not isinstance(value, str):
        return [f"{where}.type"]
    # The reader trims before every check, so lengths and patterns are judged on the trimmed text.
    text = value.strip()
    if not text:
        return [] if blank else [f"{where}.blank"]
    problems = []
    if len(text) > longest:
        problems.append(f"{where}.too_long")
    if "\x00" in text:
        problems.append(f"{where}.null_byte")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        problems.append(f"{where}.surrogate")
    if pattern is not None and not pattern.fullmatch(text):
        problems.append(f"{where}.pattern")
    return problems


def _choice_problems(value: Any, where: str, choices: tuple[str, ...]) -> list[str]:
    if value is None:
        return [f"{where}.null"]
    if not isinstance(value, str) or value not in choices:
        return [f"{where}.choice"]
    return []


def _count_problems(value: Any, where: str) -> list[str]:
    if not isinstance(value, int) or isinstance(value, bool):
        return [f"{where}.type"]
    return [f"{where}.negative"] if value < 0 else []


def _texts_problems(
    value: Any,
    where: str,
    *,
    most: int,
    longest: int,
    pattern: re.Pattern[str] | None = None,
) -> list[str]:
    if not isinstance(value, list):
        return [f"{where}.not_a_list"]
    problems = [f"{where}.too_many"] if len(value) > most else []
    for index, item in enumerate(value):
        problems += _text_problems(
            item, f"{where}[{index}]", longest=longest, pattern=pattern
        )
    return problems


def _framework_problems(value: Any, where: str) -> list[str]:
    problems = _keys_problems(value, where, _FRAMEWORK_KEYS)
    if not isinstance(value, dict):
        return problems
    if "name" in value:
        problems += _choice_problems(value["name"], f"{where}.name", FRAMEWORK_NAMES)
    if "version" in value:
        problems += _text_problems(
            value["version"], f"{where}.version", longest=64, nullable=True
        )
    if "label" in value:
        problems += _text_problems(
            value["label"], f"{where}.label", longest=128, nullable=True
        )
    if not problems and (value["name"] == "other") != (value["label"] is not None):
        problems.append(f"{where}.label.other_only")
    return problems


def _agent_problems(agent: Any, where: str) -> list[str]:
    problems = _keys_problems(agent, where, _AGENT_KEYS, optional=_OPTIONAL_AGENT_KEYS)
    if not isinstance(agent, dict):
        return problems
    if "name" in agent:
        problems += _text_problems(agent["name"], f"{where}.name", longest=NAME_MAX)
    for key in ("subfolder", "entry"):
        if key in agent:
            problems += _text_problems(
                agent[key],
                f"{where}.{key}",
                longest=512,
                blank=key == "subfolder",
                pattern=_SUBFOLDER_PATTERN,
            )
    if "framework" in agent:
        problems += _framework_problems(agent["framework"], f"{where}.framework")
    if "confidence" in agent:
        problems += _choice_problems(
            agent["confidence"], f"{where}.confidence", _CONFIDENCES
        )
    if "evidence" in agent:
        problems += _texts_problems(
            agent["evidence"],
            f"{where}.evidence",
            most=EVIDENCE_KEPT,
            longest=EVIDENCE_MAX,
        )
    if "env_names" in agent:
        problems += _texts_problems(
            agent["env_names"],
            f"{where}.env_names",
            most=200,
            longest=128,
            pattern=_ENV_NAME_PATTERN,
        )
    if "env_names_truncated" in agent and not isinstance(
        agent["env_names_truncated"], bool
    ):
        problems.append(f"{where}.env_names_truncated.type")
    if "required_env_names" in agent:
        problems += _texts_problems(
            agent["required_env_names"],
            f"{where}.required_env_names",
            most=200,
            longest=128,
            pattern=_ENV_NAME_PATTERN,
        )
        env_names = agent.get("env_names")
        required = agent["required_env_names"]
        if (
            isinstance(env_names, list)
            and isinstance(required, list)
            and any(name not in env_names for name in required)
        ):
            problems.append(f"{where}.required_env_names.not_in_env_names")
    if "required_env_choices" in agent:
        problems += _choices_problems(agent, where)
    if "instrumentation" in agent:
        problems += _choice_problems(
            agent["instrumentation"], f"{where}.instrumentation", _INSTRUMENTATIONS
        )
    if "code_project" in agent and agent["code_project"] is not None:
        problems += _text_problems(
            agent["code_project"], f"{where}.code_project", longest=200
        )
    if "entry_options" in agent:
        problems += _entry_options_problems(agent, where)
    if "estimates" in agent:
        estimates = agent["estimates"]
        problems += _keys_problems(
            estimates,
            f"{where}.estimates",
            _ESTIMATE_KEYS,
            optional=_OPTIONAL_ESTIMATE_KEYS,
        )
        if isinstance(estimates, dict):
            for key in _ESTIMATE_KEYS:
                if key in estimates:
                    problems += _count_problems(
                        estimates[key], f"{where}.estimates.{key}"
                    )
            if "tools_counted" in estimates:
                counted = estimates["tools_counted"]
                if counted is not None and not isinstance(counted, bool):
                    problems.append(f"{where}.estimates.tools_counted.type")
    if "tools" in agent:
        problems += _tools_problems(agent["tools"], f"{where}.tools")
    if "tool_names" in agent:
        problems += _texts_problems(
            agent["tool_names"], f"{where}.tool_names", most=200, longest=128
        )
    if "prompt" in agent:
        if not isinstance(agent["prompt"], (dict, str)):
            problems.append(f"{where}.prompt.type")
        else:
            problems += _unsafe_text_problems(agent["prompt"], f"{where}.prompt")
    if "run_mode" in agent:
        if not isinstance(agent["run_mode"], (dict, str)):
            problems.append(f"{where}.run_mode.type")
        else:
            problems += _unsafe_text_problems(agent["run_mode"], f"{where}.run_mode")
    if "install_command" in agent:
        problems += _text_problems(
            agent["install_command"],
            f"{where}.install_command",
            longest=512,
            nullable=True,
            blank=True,
        )
    if "start_command" in agent:
        problems += _text_problems(
            agent["start_command"],
            f"{where}.start_command",
            longest=512,
            nullable=True,
            blank=True,
        )
    if "framework_version" in agent:
        problems += _text_problems(
            agent["framework_version"],
            f"{where}.framework_version",
            longest=64,
            nullable=True,
        )
    if "secondary_frameworks" in agent:
        problems += _texts_problems(
            agent["secondary_frameworks"],
            f"{where}.secondary_frameworks",
            most=20,
            longest=64,
        )
    return problems


def _unsafe_text_problems(value: Any, where: str, *, depth: int = 0) -> list[str]:
    if depth > 6:
        return []
    if isinstance(value, str):
        problems: list[str] = []
        if "\x00" in value:
            problems.append(f"{where}.null_byte")
        if any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            problems.append(f"{where}.surrogate")
        return problems
    if isinstance(value, dict):
        problems = []
        for k, v in value.items():
            if isinstance(k, str):
                problems += _unsafe_text_problems(k, where, depth=depth + 1)
                problems += _unsafe_text_problems(v, f"{where}.{k}", depth=depth + 1)
        return problems
    if isinstance(value, list):
        problems = []
        for index, item in enumerate(value):
            problems += _unsafe_text_problems(
                item, f"{where}[{index}]", depth=depth + 1
            )
        return problems
    return []


def _tools_problems(tools: Any, where: str) -> list[str]:
    if not isinstance(tools, list):
        return [f"{where}.not_a_list"]
    problems = [f"{where}.too_many"] if len(tools) > MAX_TOOLS_KEPT else []
    for index, item in enumerate(tools):
        at = f"{where}[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{at}.not_an_object")
            continue
        if "name" in item:
            problems += _text_problems(item["name"], f"{at}.name", longest=128)
        else:
            problems.append(f"{at}.name.missing")
        if "file" in item:
            problems += _text_problems(
                item["file"], f"{at}.file", longest=512, nullable=True, blank=True
            )
        if "kind" in item:
            problems += _text_problems(
                item["kind"], f"{at}.kind", longest=64, nullable=True, blank=True
            )
        if "description" in item:
            problems += _text_problems(
                item["description"],
                f"{at}.description",
                longest=512,
                nullable=True,
                blank=True,
            )
        if "line" in item and item["line"] is not None:
            problems += _count_problems(item["line"], f"{at}.line")
        for key, val in item.items():
            if key not in ("name", "file", "kind", "description", "line"):
                problems += _unsafe_text_problems(val, f"{at}.{key}")
    return problems


def _choices_problems(agent: dict[str, Any], where: str) -> list[str]:
    choices = agent["required_env_choices"]
    where = f"{where}.required_env_choices"
    if not isinstance(choices, list):
        return [f"{where}.not_a_list"]
    problems = [f"{where}.too_many"] if len(choices) > MAX_ENV_CHOICES else []
    env_names = agent.get("env_names")
    required = agent.get("required_env_names") or []
    for index, choice in enumerate(choices):
        at = f"{where}[{index}]"
        found = _texts_problems(
            choice, at, most=20, longest=128, pattern=_ENV_NAME_PATTERN
        )
        if not found and len(choice) < 2:
            found.append(f"{at}.too_few")
        if (
            not found
            and isinstance(env_names, list)
            and any(name not in env_names for name in choice)
        ):
            found.append(f"{at}.not_in_env_names")
        if not found and isinstance(required, list) and set(choice) & set(required):
            found.append(f"{at}.also_required")
        problems += found
    return problems


def _entry_options_problems(agent: dict[str, Any], where: str) -> list[str]:
    options = agent["entry_options"]
    where = f"{where}.entry_options"
    if not isinstance(options, list):
        return [f"{where}.not_a_list"]
    if not options:
        return [f"{where}.empty"]
    problems = [f"{where}.too_many"] if len(options) > ENTRY_OPTIONS_KEPT else []
    for index, option in enumerate(options):
        at = f"{where}[{index}]"
        found = _keys_problems(option, at, _ENTRY_OPTION_KEYS)
        if isinstance(option, dict):
            if "path" in option:
                found += _text_problems(
                    option["path"],
                    f"{at}.path",
                    longest=512,
                    pattern=_SUBFOLDER_PATTERN,
                )
            if "reason" in option:
                found += _choice_problems(
                    option["reason"], f"{at}.reason", ENTRY_REASONS
                )
        problems += found
    first = options[0]
    if isinstance(first, dict) and first.get("path") != agent.get("entry"):
        problems.append(f"{where}[0].not_the_entry")
    return problems


def _error_problems(error: Any) -> list[str]:
    if error is None:
        return []
    problems = _keys_problems(error, "error", _ERROR_KEYS)
    if not isinstance(error, dict):
        return problems
    if "code" in error:
        problems += _text_problems(
            error["code"], "error.code", longest=64, pattern=_CODE_PATTERN
        )
    if "message" in error:
        problems += _text_problems(error["message"], "error.message", longest=2000)
    return problems


def wire_problems(document: dict[str, Any]) -> list[str]:
    """Where ``document`` breaks the platform reader's rules, as problem names, never values.

    An empty list means the reader accepts it. Where the reader is looser than the written
    contract (it ignores unknown keys, and turns numbers into text and ``"true"`` into a boolean),
    this is stricter: the kit never needs that leniency, and relying on it would tie the file to
    the reader's version.
    """
    problems = _keys_problems(document, "", _TOP_KEYS)
    if not isinstance(document, dict):
        return problems
    if "schema_version" in document:
        problems += _choice_problems(
            document["schema_version"], "schema_version", (SCHEMA_VERSION,)
        )
    if "status" in document:
        problems += _choice_problems(document["status"], "status", _STATUSES)
    if "commit_sha" in document:
        problems += _text_problems(
            document["commit_sha"],
            "commit_sha",
            longest=40,
            nullable=True,
            pattern=_COMMIT_PATTERN,
        )
    agents = document.get("agents")
    if "agents" in document:
        if not isinstance(agents, list):
            problems.append("agents.not_a_list")
        elif len(agents) > MAX_AGENTS:
            problems.append("agents.too_many")
        else:
            for index, agent in enumerate(agents):
                problems += _agent_problems(agent, f"agents[{index}]")
    if "truncated" in document and not isinstance(document["truncated"], bool):
        problems.append("truncated.type")
    if "error" in document:
        problems += _error_problems(document["error"])
    if not problems:
        status, error = document["status"], document["error"]
        if status == "found" and (not agents or error is not None):
            problems.append("status.found_needs_agents_and_no_error")
        elif status == "none" and (agents or error is not None):
            problems.append("status.none_needs_no_agents_and_no_error")
        elif status == "error" and (agents or error is None):
            problems.append("status.error_needs_an_error_and_no_agents")
    return problems


def write_agents_json(output: Path, body: bytes) -> Path:
    """Write ``body`` as ``output/agents.json`` whole, so a reader never sees half a file."""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    path = output / AGENTS_FILE
    with tempfile.NamedTemporaryFile(
        "wb", dir=output, prefix=".agents-", suffix=".tmp", delete=False
    ) as temporary:
        temp_name = temporary.name
    try:
        with open(temp_name, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return path
