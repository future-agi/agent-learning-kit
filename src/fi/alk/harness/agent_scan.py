"""Finds the agents in a repository at one commit, or in an upload, and lists them for the platform.

The platform shows this list before it creates an agent, and bills the scan from ``cost.json``.
A plain code check runs first and costs nothing. The model is asked only when that check finds
nothing outside test and example folders, or only files that call a model directly beside
TypeScript or JavaScript it can't read, because the customer pays for every turn of it. So
once the model has answered, nothing it was paid for is thrown away: a crash after it still
writes what was kept, and never ends in a retryable failure that would pay for the same answer
again. Every return leaves the final ``cost.json``, marked incomplete whenever the model's turn
may be missing from it.
"""

from __future__ import annotations

import ast
import re

import inspect
import logging
import math
import os
import stat
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .agent_type_check import EXIT_REFUSED
from .job import FailureDomain, HarnessFailure, HarnessJob, SourceKind
from .reading_entry import (
    EXIT_DONE,
    EXIT_RETRYABLE,
    MaskSecrets,
    ReadingMode,
    limit_seconds,
    reading_failure,
    write_reading_cost,
    write_reading_failure,
)
from .scan_ai import AiOutcome, run_ai_step
from .scan_document import (
    Row,
    ScanResultInvalid,
    choose_rows,
    finish,
    root_name,
    write_agents_json,
)
from .scan_entry import Budget, entry_options, start_file
from .scan_env_ai import (
    ENV_AI_ENV,
    ENV_AI_MIN_LEFT,
    ENV_AI_SECONDS,
    classify_required_envs,
)
from .scan_folders import ClockRanOut, FolderChecker, FolderCheckerBroken
from .scan_walk import (
    _SCRIPT_SUFFIXES,
    _WEAKEST,
    Candidate,
    Hazard,
    WalkResult,
    _is_reserved_env,
    describe_entry,
    sanitize_required_env_names,
    walk_repo,
)

logger = logging.getLogger(__name__)
logger.addFilter(MaskSecrets())

# Failures, written to failure.json.
SCAN_JOB_INVALID = "scan_job_invalid"
SCAN_SOURCE_MISSING = "scan_source_missing"
SCAN_CRASHED = "scan_crashed"
SCAN_HARD_LIMIT_REACHED = "scan_hard_limit_reached"
SCAN_MODEL_ERROR = "scan_model_error"
SCAN_MODEL_FORBIDDEN = "scan_model_forbidden"
SCAN_RESULT_INVALID = "scan_result_invalid"

# Results, written to agents.json as its error.
SCAN_LIMIT_REACHED = "scan_limit_reached"
SCAN_TIMED_OUT = "scan_timed_out"
SCAN_OUT_OF_MEMORY = "scan_out_of_memory"
SCAN_AI_NO_ANSWER = "scan_ai_no_answer"
SCAN_FAILED_AFTER_AI = "scan_failed_after_ai"
AGENT_PATH_UNSUPPORTED = "agent_path_unsupported"

CLOCK_ENV = "ALK_SCAN_MAX_SECONDS"
# The scan's clock when CLOCK_ENV doesn't name one. The helper reads the same variable for its
# hard stop, both when the reading starts.
CLOCK = 1200.0
AI_ENV = "ALK_SCAN_AI_MAX_SECONDS"
# The model step's limit when AI_ENV doesn't name one; read when the model step is asked.
AI_SECONDS = 600.0
# The helper's hard stop comes this long after the scan's own clock, so a scan that stops itself
# always writes its own file first.
HARD_LIMIT_MARGIN = 600.0
# The model is asked only with this much left: its own time, then what follows it.
AI_LEAST_LEFT = 360.0
# Kept back from the model for the stop sequence, the AI rows' descriptions and their checks.
AI_RESERVE = 180.0

_ERROR_MESSAGES = {
    SCAN_LIMIT_REACHED: "The repository is larger than the scan reads, and no agent was found "
    "before the limit.",
    SCAN_TIMED_OUT: "The scan ran out of time before it found an agent.",
    SCAN_OUT_OF_MEMORY: "The scan ran out of memory before it found an agent.",
    SCAN_AI_NO_ANSWER: "The model looked for agents and gave no answer.",
    SCAN_FAILED_AFTER_AI: "The scan failed after the model looked for agents, and nothing it "
    "found could be kept.",
    AGENT_PATH_UNSUPPORTED: "Every agent found sits at a path the platform cannot use.",
}
_STOPPED = {
    "limit": SCAN_LIMIT_REACHED,
    "clock": SCAN_TIMED_OUT,
    "memory": SCAN_OUT_OF_MEMORY,
}

# A walk that ran out of memory is dropped whole, so nothing it decided is half kept.
_NO_WALK = WalkResult(
    agents=(),
    more_than_fifty=False,
    stopped="memory",
    unread_files=0,
    source_outside_side=False,
    candidate_outside_side=False,
    script_outside_side=False,
    only_weak_outside_side=False,
    paths_left_out=0,
    upload_others=0,
    upload_others_side=0,
)


@dataclass
class _Scan:
    """What one scan has so far, kept where the after-model catch can still reach it."""

    upload: bool
    source: Path | None = None
    deadline: float = math.inf
    walk_rows: list[Row] = field(default_factory=list)
    ai_found: list[Candidate] = field(default_factory=list)
    ai_rows: list[Row] = field(default_factory=list)
    truncated: bool = False
    cut_by_clock: bool = False
    complete: bool = True
    # One look per folder: many agents can share one, and the look walks skipped folders.
    hazards: dict[str, Hazard] = field(default_factory=dict)
    # The model was asked past walk rows that only call a model, so the cap must not drop
    # what it found in their favour.
    models_first: bool = False
    static_env_done: set[str] = field(default_factory=set)


def _model_error_message(outcome: AiOutcome) -> str:
    """User-facing message for a scan model failure, worded by classified error kind."""
    if outcome.retryable:
        if outcome.error_kind == "quota":
            return (
                "The model provider rate-limited or exhausted quota while looking for agents; "
                "a retry may get through."
            )
        return "The model failed while looking for agents; a retry may get through."
    if outcome.error_kind == "auth":
        return (
            "We couldn't reach or sign in to the model provider. "
            "A retry won't help until an admin fixes this installation's model access."
        )
    if outcome.error_kind == "quota":
        return (
            "The model provider rejected the request because of a quota or billing limit. "
            "A retry won't help until an admin resolves the provider quota."
        )
    if outcome.error_kind == "bad_request":
        return (
            "The model provider rejected the scan request as invalid; "
            "a retry won't help until the request or model configuration is fixed."
        )
    if outcome.error_kind == "policy_refusal":
        return (
            "The model refused the request to look for agents; "
            "a retry would be refused the same way."
        )
    return (
        "The model provider rejected the request to look for agents; "
        "a retry won't help until the model configuration is checked."
    )


def _fail(
    output: Path, domain: FailureDomain, code: str, message: str, *, retryable: bool
) -> int:
    write_reading_failure(
        reading_failure(domain, code, message, retryable=retryable), output
    )
    logger.warning("agent scan: failed, code=%s retryable=%s", code, retryable)
    return EXIT_RETRYABLE if retryable else EXIT_REFUSED


def _forbidden(output: Path) -> int:
    return _fail(
        output,
        FailureDomain.INFRASTRUCTURE,
        SCAN_MODEL_FORBIDDEN,
        "The provider billed a model this kit may not spend on, so the scan stopped.",
        retryable=False,
    )


def _check_job(job: HarnessJob) -> HarnessFailure | None:
    source = job.source
    if source.kind in (SourceKind.REMOTE, SourceKind.PROVIDER) or source.subfolder:
        return reading_failure(
            FailureDomain.PLATFORM_SYNC,
            SCAN_JOB_INVALID,
            "The agent scan reads a whole GitHub repository or an upload; this job names a "
            "remote or provider agent, or a folder.",
            retryable=False,
        )
    return None


# The most the source look's list of folders still to visit may hold, by its count (TH-9525).
_LOOK_HELD = 67_108_864
# Inside one folder, the clock is read again after this many entries, so a huge folder can't keep
# the look past its deadline.
_LOOK_CLOCK_EVERY = 4_096


def _path_cost(path: str) -> int:
    """At least what one folder costs on the look's list: its full path as a str, at four bytes a
    character unless it is all ASCII, plus 120 for the str's fixed part (at most 60 bytes on 3.12),
    the allocator's rounding and the list's slot."""
    return (1 if path.isascii() else 4) * len(path) + 120


def _look(
    source: Path, *, deadline: float, clock: Callable[[], float]
) -> tuple[str, int, int]:
    """Whether ``source`` holds a regular file, stopping at the folder where one is found:
    ``"file"``, ``"none"`` (none in the whole tree), ``"limit"`` (the folders still to visit passed
    `_LOOK_HELD` first) or ``"clock"`` (the deadline passed first), with the folders read and what
    the list held. Each folder is read once, entry by entry: its subfolders are taken on until the
    bound, and the read goes on past the bound for a regular file, which wins wherever it is in the
    folder. A folder or entry that can't be read is passed over, as os.walk does. The clock is read
    before each folder after the source's own, and every `_LOOK_CLOCK_EVERY` entries inside any
    folder; an empty source never reaches either, so it is "none" whatever the time."""
    try:
        if not source.is_dir():
            return "none", 0, 0
    except OSError:
        return "none", 0, 0
    top = os.fspath(source)
    stack = [top]
    held = _path_cost(top)
    folders = 0
    while stack:
        # Never before the source's own folder: an empty source is "missing" whatever the time.
        if folders and clock() > deadline:
            return "clock", folders, held
        folder = stack.pop()
        held -= _path_cost(folder)
        folders += 1
        start = len(stack)
        over = False
        try:
            with os.scandir(folder) as entries:
                for index, entry in enumerate(entries, 1):
                    if not index % _LOOK_CLOCK_EVERY and clock() > deadline:
                        return "clock", folders, held
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if not over:
                                stack.append(entry.path)
                                held += _path_cost(entry.path)
                                over = held > _LOOK_HELD
                        elif stat.S_ISREG(os.lstat(entry.path).st_mode):
                            return "file", folders, held
                    except OSError:
                        continue
        except OSError:
            # A folder that can't be listed, or stops partway: what it gave is kept.
            pass
        if over:
            return "limit", folders, held
        # The first in name order is popped next, so the look goes depth first in name order.
        stack[start:] = sorted(stack[start:], reverse=True)
    return "none", folders, held


def _hints(walk: WalkResult) -> str:
    """What the walk counted, for the model's opening. Counts only, never a path: a path invited
    the model to submit again what the walk already listed."""
    side = sum(candidate.side for candidate in walk.agents) + walk.upload_others_side
    # The model is asked past candidates outside side folders only when every one of them
    # only calls a model, so each unlisted one outside them is one of those.
    weak = sum(
        not candidate.side and candidate.sign in _WEAKEST for candidate in walk.agents
    ) + (walk.upload_others - walk.upload_others_side)
    return (
        "source files outside those folders: yes; "
        f"agent-like files inside them: {side}; "
        f"files outside them that only call a model: {weak}; "
        f"files the check could not read: {walk.unread_files + walk.js_unread_files}."
    )


def _unchecked(candidate: Candidate, *, found_by_ai: bool = True) -> Row:
    return Row(
        candidate=candidate,
        framework={"name": "unknown", "version": None, "label": None},
        finished=False,
        found_by_ai=found_by_ai,
    )


def _check_into(
    rows: list[Row],
    checker: FolderChecker,
    source: Path,
    candidates: Sequence[Candidate],
    scan: _Scan,
    *,
    found_by_ai: bool,
    deadline: float,
    clock: Callable[[], float],
) -> None:
    """Checks each candidate's folder in order, appending each row as soon as it is known."""
    for index, candidate in enumerate(candidates):
        try:
            word = checker.check(
                source, candidate.subfolder, deadline=deadline, clock=clock
            )
        except ClockRanOut:
            scan.truncated = scan.cut_by_clock = True
            # Found, so listed without its folder's word rather than lost: the person can still
            # pick it, and a build of it names the framework.
            rows.extend(
                _unchecked(left, found_by_ai=found_by_ai) for left in candidates[index:]
            )
            return
        is_js = candidate.entry.endswith(_SCRIPT_SUFFIXES)
        framework = (
            word.js_framework
            if is_js and word.js_framework is not None
            else word.framework
        )
        instrumentation = (
            word.node_instrumentation if is_js else word.instrumentation
        )
        rows.append(
            Row(
                candidate,
                framework,
                word.finished,
                found_by_ai,
                instrumentation=instrumentation,
            )
        )


def _one_row(
    walk_rows: Sequence[Row], ai_rows: Sequence[Row]
) -> tuple[list[Row], bool]:
    """An upload's one row, at the root, and whether any other was left out."""
    every = [*walk_rows, *ai_rows]
    if not every:
        return [], False
    outside = next((row for row in walk_rows if not row.candidate.side), None)
    if outside is not None and outside.candidate.sign in _WEAKEST:
        # The model was asked past it, so what the model found outside side folders is
        # likelier the agent than a file that only calls a model.
        outside = next((row for row in ai_rows if not row.candidate.side), outside)
    chosen = (
        outside
        or next((row for row in ai_rows if not row.candidate.side), None)
        or every[0]
    )
    if chosen.candidate.subfolder:
        chosen = replace(chosen, candidate=replace(chosen.candidate, subfolder=""))
    return [chosen], len(every) > 1


def _start_entry(
    source: Path,
    row: Row,
    *,
    alone: bool,
    taken: set[str],
    budget: Budget,
    deadline: float,
) -> Row:
    candidate = row.candidate
    picked = candidate.entry
    started = start_file(source, candidate.subfolder)
    entry = picked
    if started and alone and started not in taken:
        entry = started
    options = entry_options(
        source,
        candidate.subfolder,
        entry,
        picked=picked,
        started=started,
        budget=budget,
        deadline=deadline,
    )
    if entry != picked:
        candidate = replace(candidate, entry=entry)
    return replace(row, candidate=candidate, entry_options=options)


def _start_entries(scan: _Scan, rows: Sequence[Row]) -> list[Row]:
    if scan.source is None:
        return list(rows)
    folders = Counter(row.candidate.subfolder for row in rows)
    taken = {row.candidate.entry for row in rows}
    budget = Budget()
    kept: list[Row] = []
    for row in rows:
        try:
            kept.append(
                _start_entry(
                    scan.source,
                    row,
                    alone=folders[row.candidate.subfolder] == 1,
                    taken=taken - {row.candidate.entry},
                    budget=budget,
                    deadline=scan.deadline,
                )
            )
        except MemoryError:
            raise
        except Exception:
            logger.warning("agent scan: a row's start file was not read", exc_info=True)
            kept.append(row)
    return kept


def _write(
    job: HarnessJob,
    output: Path,
    rows: Sequence[Row],
    *,
    upload: bool,
    truncated: bool,
    error: str | None,
    models_first: bool,
) -> int:
    try:
        body, _ = finish(
            rows=rows,
            root_name=root_name(job),
            commit_sha=None if upload else job.source.commit_sha,
            truncated=truncated,
            error=None if error is None else (error, _ERROR_MESSAGES[error]),
            models_first=models_first,
        )
    except ScanResultInvalid as invalid:
        logger.error("agent scan: result invalid, problem=%s", invalid.problem)
        return _fail(
            output,
            FailureDomain.INFRASTRUCTURE,
            SCAN_RESULT_INVALID,
            "The agent list broke the platform's rules and was not written; this is a fault "
            "in the scan, not in the repository.",
            retryable=False,
        )
    write_agents_json(output, body)
    logger.info(
        "agent scan: written, rows=%d truncated=%s error=%s",
        len(rows),
        truncated,
        error or "none",
    )
    return EXIT_DONE


_STATIC_ENRICH_MAX_SECONDS = 20.0
_STATIC_ENRICH_PER_ROW_SECONDS = 1.5


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _norm_fw_key(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def _clean_wire_text(
    value: Any, *, longest: int, allow_blank: bool = False
) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(
        ch for ch in value if ch != "\x00" and not (0xD800 <= ord(ch) <= 0xDFFF)
    ).strip()
    if not cleaned:
        return "" if allow_blank else None
    return cleaned[:longest]


def _clean_wire_texts(values: Any, *, most: int, longest: int) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = _clean_wire_text(item, longest=longest)
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= most:
            break
    return tuple(out)


def _compact_tools(raw_tools: Any, *, most: int = 100) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw_tools, (list, tuple)):
        return ()
    out: list[dict[str, Any]] = []
    for item in raw_tools:
        if not isinstance(item, Mapping):
            continue
        name = _clean_wire_text(item.get("name"), longest=128)
        if not name:
            continue
        entry: dict[str, Any] = {"name": name}
        file_val = _clean_wire_text(item.get("file"), longest=256)
        if file_val:
            entry["file"] = file_val
        line_val = item.get("line")
        if (
            isinstance(line_val, int)
            and not isinstance(line_val, bool)
            and line_val >= 0
        ):
            entry["line"] = line_val
        kind_val = _clean_wire_text(item.get("kind"), longest=64)
        if kind_val:
            entry["kind"] = kind_val
        desc_val = _clean_wire_text(item.get("description"), longest=200)
        if desc_val:
            entry["description"] = desc_val
        out.append(entry)
        if len(out) >= most:
            break
    return tuple(out)


def _compact_prompt(raw_prompt: Any) -> tuple[dict[str, Any] | None, int]:
    if not isinstance(raw_prompt, Mapping):
        return None, 0
    prompt_files = _clean_wire_texts(
        raw_prompt.get("prompt_files") or (), most=20, longest=256
    )
    prompt_text = (
        _clean_wire_text(raw_prompt.get("prompt_text"), longest=2000, allow_blank=True)
        or ""
    )
    prompt_source = (
        _clean_wire_text(raw_prompt.get("prompt_source"), longest=128) or "none"
    )
    confidence = _clean_wire_text(raw_prompt.get("confidence"), longest=32) or "low"
    return (
        {
            "has_prompt": bool(raw_prompt.get("has_prompt")),
            "prompt_text": prompt_text,
            "prompt_files": list(prompt_files),
            "prompt_source": prompt_source,
            "confidence": confidence,
        },
        len(prompt_files),
    )


def _compact_run_mode(raw_mode: Any) -> dict[str, Any] | None:
    if not isinstance(raw_mode, Mapping):
        return None
    mode = _clean_wire_text(raw_mode.get("mode"), longest=32) or "none"
    language = (
        _clean_wire_text(raw_mode.get("language"), longest=32, allow_blank=True) or ""
    )
    runtime_version = _clean_wire_text(raw_mode.get("runtime_version"), longest=32)
    port = raw_mode.get("port")
    clean_port = (
        port
        if isinstance(port, int) and not isinstance(port, bool) and port > 0
        else None
    )
    install_family = (
        _clean_wire_text(raw_mode.get("install_family"), longest=32) or "none"
    )
    confidence = _clean_wire_text(raw_mode.get("confidence"), longest=32) or "low"
    return {
        "mode": mode,
        "language": language,
        "runtime_version": runtime_version,
        "port": clean_port,
        "install_family": install_family,
        "runtime_supported": bool(raw_mode.get("runtime_supported", True)),
        "confidence": confidence,
    }


def _rel_to_sub(path: str, subfolder: str) -> str | None:
    if not subfolder:
        return path
    prefix = subfolder + "/"
    if path.startswith(prefix):
        return path[len(prefix) :]
    return None


def _deeper_subfolders(
    subfolder: str, entry: str, all_subfolders: frozenset[str]
) -> tuple[str, ...]:
    excluded: list[str] = []
    if not subfolder:
        for other in all_subfolders:
            if other and not entry.startswith(other + "/"):
                excluded.append(other)
    else:
        prefix = subfolder + "/"
        for other in all_subfolders:
            if other.startswith(prefix) and not entry.startswith(other + "/"):
                excluded.append(other[len(prefix) :])
    return tuple(sorted(set(excluded)))


def _resolve_row_target(
    source_resolved: Path,
    row: Row,
    orig_subfolders: Mapping[str, str],
) -> tuple[Path, str]:
    candidate = row.candidate
    orig_sub = candidate.subfolder
    if not orig_sub:
        mapped = orig_subfolders.get(candidate.entry, "")
        if mapped and candidate.entry.startswith(mapped + "/"):
            orig_sub = mapped
    if not orig_sub and row.entry_options:
        for opt_path, _ in row.entry_options:
            mapped = orig_subfolders.get(opt_path, "")
            if mapped and candidate.entry.startswith(mapped + "/"):
                orig_sub = mapped
                break
    if not orig_sub:
        return source_resolved, ""
    target_dir = source_resolved / orig_sub
    try:
        if target_dir.is_symlink():
            return source_resolved, ""
        target_resolved = target_dir.resolve()
        if target_resolved.is_relative_to(source_resolved) and target_resolved.is_dir():
            return target_resolved, orig_sub
    except OSError:
        pass
    return source_resolved, ""


def _row_framework_name(row: Row) -> tuple[str | None, str | None, str]:
    fw_raw = row.framework.get("name") if isinstance(row.framework, Mapping) else None
    fw_label = (
        row.framework.get("label") if isinstance(row.framework, Mapping) else None
    )
    fw_name = (
        fw_label
        if fw_raw == "other" and isinstance(fw_label, str) and fw_label
        else (fw_raw if isinstance(fw_raw, str) and fw_raw else "unknown")
    )
    return fw_raw, fw_label, fw_name


_NON_CODE_ENV_EVIDENCE_TAG_PREFIXES = (
    "env_template_",
    "compose_",
    "dockerfile_",
    "readme_",
    "yaml_",
)


def _is_code_env_evidence(src: Any) -> bool:
    if not isinstance(src, str) or not src:
        return False
    if src.startswith("framework_default:"):
        return False
    tag = src.rsplit(":", 1)[-1]
    return tag != "dockerfile" and not tag.startswith(
        _NON_CODE_ENV_EVIDENCE_TAG_PREFIXES
    )


def _filter_live_scan_env_vars(
    env_vars: Mapping[str, Any],
    existing_env_names: Sequence[str],
) -> dict[str, Any]:
    existing = set(existing_env_names)
    raw_evidence = env_vars.get("evidence")
    evidence = raw_evidence if isinstance(raw_evidence, Mapping) else {}

    def _keep(name: Any) -> bool:
        if not isinstance(name, str):
            return False
        key = name.strip()
        if not key or _is_reserved_env(key):
            return False
        if key in existing:
            return True
        sources = evidence.get(key)
        if isinstance(sources, (list, tuple)) and sources:
            return any(_is_code_env_evidence(src) for src in sources)
        return True

    filtered = dict(env_vars)
    filtered["required"] = [k for k in (env_vars.get("required") or ()) if _keep(k)]
    filtered["optional"] = [k for k in (env_vars.get("optional") or ()) if _keep(k)]
    groups = []
    for grp in env_vars.get("either_or_groups") or ():
        if isinstance(grp, (list, tuple)):
            kept = [k for k in grp if _keep(k)]
            if len(kept) >= 2:
                groups.append(kept)
    filtered["either_or_groups"] = groups
    return filtered


def _merge_env_runtime_into_row(row: Row, er: Mapping[str, Any]) -> Row:
    candidate = row.candidate
    new_env_names = candidate.env_names
    new_env_reads = candidate.env_reads
    row_choices = row.required_env_choices
    row_run_mode = row.run_mode
    row_install_cmd = row.install_command
    row_start_cmd = row.start_command

    env_vars = er.get("env_vars")
    if isinstance(env_vars, Mapping):
        from .static_env_runtime import reconcile_env_tiers

        filtered_env_vars = _filter_live_scan_env_vars(env_vars, new_env_names)
        reconciled = reconcile_env_tiers(
            new_env_reads,
            filtered_env_vars,
            fallback_entry=candidate.entry,
            existing_env_names=new_env_names,
            existing_choices=row_choices,
        )
        new_env_reads = reconciled["env_reads"]
        new_env_names = tuple(
            dict.fromkeys(
                [
                    *candidate.env_names,
                    *sanitize_required_env_names(reconciled["env_names"]),
                ]
            )
        )
        row_choices = tuple(
            cg
            for grp in reconciled["choices"]
            if len(cg := sanitize_required_env_names(grp)[:20]) >= 2
        )

    rm = er.get("run_mode")
    if isinstance(rm, Mapping):
        compact_rm = _compact_run_mode(rm)
        if compact_rm is not None:
            row_run_mode = compact_rm
        install_cmd = _clean_wire_text(
            rm.get("install_command"), longest=512, allow_blank=True
        )
        if install_cmd is not None:
            row_install_cmd = install_cmd
        start_cmd = _clean_wire_text(
            rm.get("start_command"), longest=512, allow_blank=True
        )
        if start_cmd is not None:
            row_start_cmd = start_cmd

    updated_candidate = replace(
        candidate,
        env_names=new_env_names,
        env_reads=new_env_reads,
    )
    return replace(
        row,
        candidate=updated_candidate,
        required_env_choices=row_choices,
        run_mode=row_run_mode,
        install_command=row_install_cmd,
        start_command=row_start_cmd,
    )


def _apply_static_env_enrichment(
    scan: _Scan,
    *,
    deadline: float,
    clock: Callable[[], float],
) -> None:
    if scan.source is None or scan.cut_by_clock:
        return
    all_rows = [*scan.walk_rows, *scan.ai_rows]
    if not all_rows:
        return
    remaining = deadline - clock()
    if remaining <= 2.0:
        return
    try:
        source_resolved = scan.source.resolve()
    except OSError:
        return
    try:
        from .static_env_runtime import analyze_env_and_runtime
    except ImportError:
        return

    if scan.upload:
        chosen, _ = _one_row(scan.walk_rows, scan.ai_rows)
    else:
        chosen, _ = choose_rows(all_rows, models_first=scan.models_first)
    chosen_entries = {row.candidate.entry for row in chosen}
    all_subfolders = frozenset(
        row.candidate.subfolder for row in all_rows if row.candidate.subfolder
    )
    orig_subfolders = {row.candidate.entry: row.candidate.subfolder for row in all_rows}
    total_budget = min(_STATIC_ENRICH_MAX_SECONDS * 0.5, max(0.0, remaining - 2.0))
    if total_budget <= 0.0:
        return
    enrich_deadline = clock() + total_budget
    left_count = len(chosen_entries)
    er_has_excl = _supports_kwarg(analyze_env_and_runtime, "exclude_subfolders")
    er_has_budget = _supports_kwarg(analyze_env_and_runtime, "budget_seconds")
    updated_by_entry: dict[str, Row] = {}

    for row in all_rows:
        entry = row.candidate.entry
        if (
            entry not in chosen_entries
            or entry in updated_by_entry
            or entry in scan.static_env_done
            or clock() >= enrich_deadline
        ):
            continue
        row_budget = min(
            _STATIC_ENRICH_PER_ROW_SECONDS,
            max(0.2, (enrich_deadline - clock()) / max(1, left_count)),
        )
        left_count = max(1, left_count - 1)
        target_resolved, orig_sub = _resolve_row_target(
            source_resolved, row, orig_subfolders
        )
        rel_entry = _rel_to_sub(entry, orig_sub) or entry
        deeper_subs = _deeper_subfolders(orig_sub, entry, all_subfolders)
        _, _, fw_name = _row_framework_name(row)
        try:
            er_kwargs: dict[str, Any] = {
                "repo_root": source_resolved,
                "existing_env": None,
                "candidate_entrypoints": None,
            }
            if er_has_excl and deeper_subs:
                er_kwargs["exclude_subfolders"] = deeper_subs
            if er_has_budget:
                er_kwargs["budget_seconds"] = row_budget
            er = analyze_env_and_runtime(
                target_resolved, [rel_entry], fw_name, **er_kwargs
            )
            if isinstance(er, Mapping):
                updated_by_entry[entry] = _merge_env_runtime_into_row(row, er)
                scan.static_env_done.add(entry)
        except MemoryError:
            raise
        except Exception:
            logger.warning(
                "agent scan: static env/runtime pre-enrichment skipped for a row",
                exc_info=True,
            )

    if updated_by_entry:
        scan.walk_rows = [
            updated_by_entry.get(row.candidate.entry, row) for row in scan.walk_rows
        ]
        scan.ai_rows = [
            updated_by_entry.get(row.candidate.entry, row) for row in scan.ai_rows
        ]


def _mark_uncounted_rows(rows: Sequence[Row], chosen_entries: set[str]) -> list[Row]:
    out: list[Row] = []
    for row in rows:
        if (
            row.candidate.entry in chosen_entries
            and row.tools_counted is None
            and row.candidate.tools == 0
        ):
            out.append(replace(row, tools_counted=False, tools=None, tool_names=None))
        else:
            out.append(row)
    return out


_CODE_PROJECT_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        ".next",
        "tests",
        "test",
    }
)
_CODE_PROJECT_ENV_FILES = (
    ".env",
    ".env.local",
    ".env.example",
    ".env.sample",
    ".env.template",
)
_CODE_PROJECT_MAX_FILES = 200
_CODE_PROJECT_MAX_ENTRIES = 2000
_CODE_PROJECT_MAX_BYTES = 256 * 1024
_CODE_PROJECT_DEADLINE_SECONDS = 5.0
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?FI_PROJECT_NAME\s*=(.*)$")
_JS_REGISTER_PROJECT_RE = re.compile(
    r"\bregister\s*\([^)]{0,400}?\bprojectName\s*:\s*"
    r"(['\"`])([^'\"`\r\n]+)\1(?=\s*(?:[,}\);]|$))",
    re.DOTALL,
)
_JS_ENV_DEFAULT_RE = re.compile(
    r"process\.env\.FI_PROJECT_NAME\s*(?:\?\?|\|\|)\s*"
    r"(['\"`])([^'\"`\r\n]+)\1(?=\s*(?:[,}\);]|$))"
)
_PLACEHOLDER_PREFIXES = (
    "your-",
    "your_",
    "example-",
    "example_",
    "replace-",
    "replace_",
)
_PLACEHOLDER_VALUES = frozenset(
    {
        "",
        "changeme",
        "todo",
        "tbd",
        "none",
        "null",
        "project_name",
        "my_project",
        "your_project_name",
    }
)


def _sanitize_code_project(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"', "`"):
        val = val[1:-1].strip()
    if not val or len(val) > 200 or any(ch in val for ch in ("\n", "\r", "\x00")):
        return None
    if "${" in val or val.startswith(("<", "$")) or val.endswith((">", "}")):
        return None
    lowered = val.lower()
    if lowered in _PLACEHOLDER_VALUES or lowered.startswith(_PLACEHOLDER_PREFIXES):
        return None
    return _clean_wire_text(val, longest=200)


def _extract_env_default_from_call(node: ast.AST) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    is_env_get = (
        isinstance(func, ast.Attribute)
        and func.attr in ("getenv", "get")
        and (
            (isinstance(func.value, ast.Name) and func.value.id == "os")
            or (
                isinstance(func.value, ast.Attribute)
                and func.value.attr == "environ"
            )
        )
    )
    if not is_env_get or len(node.args) < 2:
        return None
    key_arg, default_arg = node.args[0], node.args[1]
    if (
        isinstance(key_arg, ast.Constant)
        and key_arg.value == "FI_PROJECT_NAME"
        and isinstance(default_arg, ast.Constant)
        and isinstance(default_arg.value, str)
    ):
        return _sanitize_code_project(default_arg.value)
    return None


def _scan_python_code_project(text: str) -> tuple[str | None, str | None]:
    """Return ``(register_project, env_default_project)`` from Python source."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None, None
    reg_project: str | None = None
    env_default: str | None = None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        func_name = (
            func.id
            if isinstance(func, ast.Name)
            else func.attr
            if isinstance(func, ast.Attribute)
            else None
        )
        if func_name == "register":
            for kw in node.keywords:
                if kw.arg != "project_name":
                    continue
                if isinstance(kw.value, ast.Constant) and isinstance(
                    kw.value.value, str
                ):
                    candidate = _sanitize_code_project(kw.value.value)
                    if candidate and reg_project is None:
                        reg_project = candidate
                else:
                    fallback = _extract_env_default_from_call(kw.value)
                    if fallback and env_default is None:
                        env_default = fallback
        elif env_default is None:
            fallback = _extract_env_default_from_call(node)
            if fallback:
                env_default = fallback
    return reg_project, env_default


def _read_bounded_regular_file(path: Path, root_resolved: Path) -> str | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > _CODE_PROJECT_MAX_BYTES:
        return None
    try:
        resolved = path.resolve()
        if resolved != root_resolved and root_resolved not in resolved.parents:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(_CODE_PROJECT_MAX_BYTES)
    except OSError:
        return None
    return raw.decode("utf-8", errors="ignore")


def _strip_js_comments(text: str) -> str:
    """Strip ``//`` line comments and ``/* ... */`` block comments outside string literals."""
    out: list[str] = []
    n = len(text)
    i = 0
    in_quote: str | None = None
    while i < n:
        ch = text[i]
        if in_quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == in_quote or (ch == "\n" and in_quote in ("'", '"')):
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
                i = i + 2 if i + 1 < n else n
                out.append(" ")
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _scan_env_file_code_project(
    directory: Path, root_resolved: Path
) -> str | None:
    for fname in _CODE_PROJECT_ENV_FILES:
        env_path = directory / fname
        text = _read_bounded_regular_file(env_path, root_resolved)
        if text is None:
            continue
        for line in text.splitlines():
            m = _ENV_LINE_RE.match(line)
            if not m:
                continue
            raw_val = m.group(1).strip()
            if " #" in raw_val and not (
                raw_val.startswith(('"', "'")) and raw_val.endswith(('"', "'"))
            ):
                raw_val = raw_val.split(" #", 1)[0].strip()
            cleaned = _sanitize_code_project(raw_val)
            if cleaned:
                return cleaned
    return None


def _detect_code_project(
    source: Path,
    subfolder: str,
    deeper: Sequence[str] = (),
    *,
    clock: Callable[[], float] = time.monotonic,
    budget_seconds: float | None = None,
) -> str | None:
    """Detect an existing ``FI_PROJECT_NAME`` or ``register(project_name=...)`` value."""
    try:
        source_resolved = source.resolve()
    except OSError:
        return None
    root = (source / subfolder) if subfolder else source
    try:
        root_st = os.lstat(root)
        if not stat.S_ISDIR(root_st.st_mode):
            return None
        root_resolved = root.resolve()
    except OSError:
        return None
    if root_resolved != source_resolved and source_resolved not in root_resolved.parents:
        return None

    deeper_prefixes = tuple(f"{d.strip('/')}/" for d in deeper if d and d.strip("/"))
    budget = _CODE_PROJECT_DEADLINE_SECONDS
    if budget_seconds is not None:
        budget = min(budget, max(0.0, budget_seconds))
    deadline = clock() + budget
    register_hit: str | None = None
    env_default_hit: str | None = None
    scanned = 0
    entries_seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if clock() > deadline or entries_seen >= _CODE_PROJECT_MAX_ENTRIES:
            break
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(root).as_posix()
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            entries_seen += 1
            if entries_seen > _CODE_PROJECT_MAX_ENTRIES:
                break
            if d in _CODE_PROJECT_SKIP_DIRS or d.startswith("."):
                continue
            cand_rel = f"{d}/" if rel_dir == "." else f"{rel_dir}/{d}/"
            if deeper_prefixes and any(cand_rel.startswith(p) for p in deeper_prefixes):
                continue
            try:
                if not stat.S_ISDIR(os.lstat(cur_dir / d).st_mode):
                    continue
            except OSError:
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            entries_seen += 1
            if (
                scanned >= _CODE_PROJECT_MAX_FILES
                or entries_seen > _CODE_PROJECT_MAX_ENTRIES
                or clock() > deadline
            ):
                break
            fpath = cur_dir / fname
            rel = fpath.relative_to(root).as_posix()
            if deeper_prefixes and any(rel.startswith(p) for p in deeper_prefixes):
                continue
            suffix = fpath.suffix.lower()
            if suffix not in (".py", ".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs"):
                continue
            text = _read_bounded_regular_file(fpath, root_resolved)
            if text is None:
                continue
            scanned += 1
            if suffix == ".py":
                reg_p, env_p = _scan_python_code_project(text)
                if reg_p and register_hit is None:
                    register_hit = reg_p
                if env_p and env_default_hit is None:
                    env_default_hit = env_p
            elif "projectName" in text or "FI_PROJECT_NAME" in text:
                js_text = _strip_js_comments(text)
                if register_hit is None:
                    m = _JS_REGISTER_PROJECT_RE.search(js_text)
                    if m:
                        register_hit = _sanitize_code_project(m.group(2))
                if env_default_hit is None:
                    m = _JS_ENV_DEFAULT_RE.search(js_text)
                    if m:
                        env_default_hit = _sanitize_code_project(m.group(2))
            if register_hit is not None:
                return register_hit
        if (
            scanned >= _CODE_PROJECT_MAX_FILES
            or entries_seen >= _CODE_PROJECT_MAX_ENTRIES
            or clock() > deadline
        ):
            break

    env_hit = _scan_env_file_code_project(root, root_resolved)
    if env_hit:
        return env_hit
    if subfolder:
        root_env_hit = _scan_env_file_code_project(source, source_resolved)
        if root_env_hit:
            return root_env_hit
    return env_default_hit


def _enrich_rows_static(
    scan: _Scan,
    rows: Sequence[Row],
    *,
    orig_subfolders: Mapping[str, str],
    all_subfolders: frozenset[str],
    clock: Callable[[], float],
) -> list[Row]:
    if scan.source is None or not rows:
        return list(rows)
    chosen, _ = choose_rows(rows, models_first=scan.models_first)
    chosen_entries = {row.candidate.entry for row in chosen}
    if scan.cut_by_clock:
        return _mark_uncounted_rows(rows, chosen_entries)
    remaining = scan.deadline - clock()
    if remaining <= 1.0:
        return _mark_uncounted_rows(rows, chosen_entries)
    try:
        source_resolved = scan.source.resolve()
    except OSError:
        return _mark_uncounted_rows(rows, chosen_entries)

    try:
        from .static_tools_prompts import extract_tools_and_prompts
    except ImportError:
        extract_tools_and_prompts = None
    try:
        from .static_env_runtime import analyze_env_and_runtime
    except ImportError:
        analyze_env_and_runtime = None
    try:
        from .framework_detection import (
            canonicalize_framework,
            extract_framework_version,
        )
    except ImportError:
        canonicalize_framework = None
        extract_framework_version = None

    if extract_tools_and_prompts is None and analyze_env_and_runtime is None:
        return _mark_uncounted_rows(rows, chosen_entries)

    total_budget = min(_STATIC_ENRICH_MAX_SECONDS, max(0.0, remaining - 2.0))
    if total_budget <= 0.0:
        return _mark_uncounted_rows(rows, chosen_entries)
    enrich_deadline = clock() + total_budget
    left_count = len(chosen_entries)

    tp_has_excl = extract_tools_and_prompts is not None and _supports_kwarg(
        extract_tools_and_prompts, "exclude_subfolders"
    )
    tp_has_budget = extract_tools_and_prompts is not None and _supports_kwarg(
        extract_tools_and_prompts, "budget_seconds"
    )
    er_has_excl = analyze_env_and_runtime is not None and _supports_kwarg(
        analyze_env_and_runtime, "exclude_subfolders"
    )
    er_has_budget = analyze_env_and_runtime is not None and _supports_kwarg(
        analyze_env_and_runtime, "budget_seconds"
    )

    enriched: list[Row] = []
    for row in rows:
        candidate = row.candidate
        if candidate.entry not in chosen_entries:
            enriched.append(row)
            continue
        if clock() >= enrich_deadline:
            if row.tools_counted is None and candidate.tools == 0:
                enriched.append(
                    replace(row, tools_counted=False, tools=None, tool_names=None)
                )
            else:
                enriched.append(row)
            continue

        row_budget = min(
            _STATIC_ENRICH_PER_ROW_SECONDS,
            max(0.2, (enrich_deadline - clock()) / max(1, left_count)),
        )
        left_count = max(1, left_count - 1)

        target_resolved, orig_sub = _resolve_row_target(
            source_resolved, row, orig_subfolders
        )
        rel_entry = _rel_to_sub(candidate.entry, orig_sub) or candidate.entry
        cand_eps = [
            rel
            for opt_path, _ in row.entry_options
            if (rel := _rel_to_sub(opt_path, orig_sub)) and rel != rel_entry
        ]
        deeper_subs = _deeper_subfolders(orig_sub, candidate.entry, all_subfolders)

        fw_raw, fw_label, fw_name = _row_framework_name(row)

        if (
            analyze_env_and_runtime is not None
            and candidate.entry not in scan.static_env_done
            and clock() < enrich_deadline
        ):
            try:
                er_kwargs: dict[str, Any] = {
                    "repo_root": source_resolved,
                    "existing_env": None,
                    "candidate_entrypoints": cand_eps or None,
                }
                if er_has_excl and deeper_subs:
                    er_kwargs["exclude_subfolders"] = deeper_subs
                if er_has_budget:
                    er_kwargs["budget_seconds"] = row_budget
                er = analyze_env_and_runtime(
                    target_resolved, [rel_entry], fw_name, **er_kwargs
                )
                if isinstance(er, Mapping):
                    row = _merge_env_runtime_into_row(row, er)
                    candidate = row.candidate
                    scan.static_env_done.add(candidate.entry)
            except MemoryError:
                raise
            except Exception:
                logger.warning(
                    "agent scan: static env/runtime extraction skipped for a row",
                    exc_info=True,
                )

        new_tools_count = candidate.tools
        new_prompt_files = candidate.prompt_files
        row_tools = row.tools
        row_tool_names = row.tool_names
        row_prompt = row.prompt
        row_fw_ver = row.framework_version
        row_sec_fws = row.secondary_frameworks
        row_tools_counted = row.tools_counted

        if extract_tools_and_prompts is not None and clock() < enrich_deadline:
            try:
                tp_kwargs: dict[str, Any] = {
                    "repo_root": source_resolved,
                    "candidate_entrypoints": cand_eps or None,
                }
                if tp_has_excl and deeper_subs:
                    tp_kwargs["exclude_subfolders"] = deeper_subs
                if tp_has_budget:
                    tp_kwargs["budget_seconds"] = row_budget
                tp = extract_tools_and_prompts(
                    target_resolved, [rel_entry], fw_name, **tp_kwargs
                )
                if isinstance(tp, Mapping):
                    clean_names = _clean_wire_texts(
                        tp.get("tool_names") or (), most=200, longest=128
                    )
                    clean_tools = _compact_tools(tp.get("tools") or (), most=100)
                    tools_conf = tp.get("tools_confidence")
                    budget_expired = bool(tp.get("budget_expired"))
                    if clean_names:
                        new_tools_count = max(new_tools_count, len(clean_names))
                        row_tools = clean_tools
                        row_tool_names = clean_names
                        row_tools_counted = True
                    elif new_tools_count > 0:
                        row_tools_counted = True
                    elif (
                        budget_expired
                        or tools_conf == "low"
                        or fw_name in ("", "none", "unknown")
                    ):
                        row_tools = None
                        row_tool_names = None
                        row_tools_counted = False
                    else:
                        row_tools = clean_tools
                        row_tool_names = clean_names
                        row_tools_counted = True
                    compact_p, pf_count = _compact_prompt(tp.get("prompt"))
                    if compact_p is not None:
                        row_prompt = compact_p
                        new_prompt_files = max(new_prompt_files, pf_count)
                elif new_tools_count == 0:
                    row_tools = None
                    row_tool_names = None
                    row_tools_counted = False
            except MemoryError:
                raise
            except Exception:
                logger.warning(
                    "agent scan: static tool extraction skipped for a row",
                    exc_info=True,
                )
                if new_tools_count == 0:
                    row_tools = None
                    row_tool_names = None
                    row_tools_counted = False
        elif row_tools_counted is None and new_tools_count == 0:
            row_tools = None
            row_tool_names = None
            row_tools_counted = False

        if row_fw_ver is None:
            raw_ver = (
                row.framework.get("version")
                if isinstance(row.framework, Mapping)
                else None
            )
            row_fw_ver = _clean_wire_text(raw_ver, longest=64)
            if (
                row_fw_ver is None
                and extract_framework_version is not None
                and fw_name not in ("", "none", "unknown")
            ):
                try:
                    row_fw_ver = _clean_wire_text(
                        extract_framework_version(
                            fw_name, target_resolved, source_resolved
                        ),
                        longest=64,
                    )
                except MemoryError:
                    raise
                except Exception:
                    logger.warning(
                        "agent scan: framework version extraction skipped for a row",
                        exc_info=True,
                    )

        if row_sec_fws is None:
            primary_norms = {"none", "unknown", "other"}
            for raw_k in (fw_raw, fw_label, fw_name):
                if isinstance(raw_k, str) and raw_k:
                    primary_norms.add(_norm_fw_key(raw_k))
                    if canonicalize_framework is not None:
                        try:
                            c_name, c_lbl = canonicalize_framework(raw_k)
                            if isinstance(c_name, str) and c_name:
                                primary_norms.add(_norm_fw_key(c_name))
                            if isinstance(c_lbl, str) and c_lbl:
                                primary_norms.add(_norm_fw_key(c_lbl))
                        except MemoryError:
                            raise
                        except Exception:
                            logger.warning(
                                "agent scan: primary framework canonicalization failed",
                                exc_info=True,
                            )
            sec: list[str] = []
            seen_norms: set[str] = set()
            for b in candidate.builds:
                tag = b
                if canonicalize_framework is not None:
                    try:
                        canon, lbl = canonicalize_framework(b)
                        tag = lbl if canon == "other" and lbl else canon
                    except MemoryError:
                        raise
                    except Exception:
                        logger.warning(
                            "agent scan: build framework canonicalization failed",
                            exc_info=True,
                        )
                        tag = b
                norm_tag = _norm_fw_key(tag)
                if not norm_tag or norm_tag in primary_norms or norm_tag in seen_norms:
                    continue
                seen_norms.add(norm_tag)
                sec.append(tag)
            row_sec_fws = _clean_wire_texts(sec, most=20, longest=64)

        updated_candidate = replace(
            candidate,
            tools=new_tools_count,
            prompt_files=new_prompt_files,
        )
        row_code_project = row.code_project
        if not row_code_project:
            remaining_code_project_budget = min(
                row_budget, max(0.0, enrich_deadline - clock())
            )
            if remaining_code_project_budget > 0.0:
                try:
                    row_code_project = _detect_code_project(
                        scan.source,
                        candidate.subfolder,
                        _deeper_subfolders(
                            candidate.subfolder, candidate.entry, all_subfolders
                        ),
                        clock=clock,
                        budget_seconds=remaining_code_project_budget,
                    )
                except MemoryError:
                    raise
                except Exception:
                    logger.warning(
                        "agent scan: code_project detection failed", exc_info=True
                    )
                    row_code_project = None
        enriched.append(
            replace(
                row,
                candidate=updated_candidate,
                tools=row_tools,
                tool_names=row_tool_names,
                prompt=row_prompt,
                framework_version=row_fw_ver,
                secondary_frameworks=row_sec_fws,
                tools_counted=row_tools_counted,
                code_project=row_code_project,
            )
        )
    return enriched


def _result(
    job: HarnessJob,
    output: Path,
    scan: _Scan,
    walk: WalkResult,
    outcome: AiOutcome | None,
) -> int:
    """Turn the rows and the model's outcome into the file: an upload keeps one row, the
    outcome decides the status and ``truncated``, and the walk's flags add to ``truncated``."""
    all_raw = [*scan.walk_rows, *scan.ai_rows]
    orig_subfolders = {row.candidate.entry: row.candidate.subfolder for row in all_raw}
    all_subfolders = frozenset(
        row.candidate.subfolder for row in all_raw if row.candidate.subfolder
    )
    if scan.upload:
        rows, others = _one_row(scan.walk_rows, scan.ai_rows)
    else:
        rows, others = all_raw, False
    rows = _start_entries(scan, rows)
    if outcome is None or outcome.kind != "forbidden":
        try:
            rows = _enrich_rows_static(
                scan,
                rows,
                orig_subfolders=orig_subfolders,
                all_subfolders=all_subfolders,
                clock=time.monotonic,
            )
        except MemoryError:
            raise
        except Exception:
            logger.warning(
                "agent scan: static row enrichment skipped due to error",
                exc_info=True,
            )
    truncated = scan.truncated or others
    error: str | None = None
    if outcome is not None:
        if outcome.kind == "model_error":
            logger.warning("agent scan: model step failed, %s", outcome.message)
            if not rows:
                return _fail(
                    output,
                    FailureDomain.INFRASTRUCTURE,
                    SCAN_MODEL_ERROR,
                    _model_error_message(outcome),
                    retryable=outcome.retryable,
                )
            # The walk's rows are already checked and cost nothing. A retry would pay for the
            # model again to add at most what it missed, so the rows are kept, marked partial.
            truncated = True
        elif outcome.kind == "forbidden":
            return _forbidden(output)
        elif outcome.kind in ("no_answer", "timed_out"):
            if rows:
                truncated = True
            else:
                error = (
                    SCAN_AI_NO_ANSWER if outcome.kind == "no_answer" else SCAN_TIMED_OUT
                )
        truncated = truncated or outcome.refused > 0 or outcome.uncarried > 0
    has_js_row = any(row.candidate.entry.endswith(_SCRIPT_SUFFIXES) for row in rows)
    js_incomplete = (walk.js_unread_files > 0 or walk.js_imports_capped) and (
        has_js_row or not rows
    )
    truncated = (
        truncated
        or walk.more_than_fifty
        or bool(walk.stopped and rows)
        or walk.paths_left_out > 0
        or walk.unread_files > 0
        or js_incomplete
        or scan.cut_by_clock
        or walk.upload_others > 0
        or any(row.candidate.partial or not row.finished for row in rows)
    )
    if not rows and error is None:
        if walk.stopped:
            error = _STOPPED[walk.stopped]
        elif walk.paths_left_out or (outcome is not None and outcome.uncarried):
            error = AGENT_PATH_UNSUPPORTED
    return _write(
        job,
        output,
        rows,
        upload=scan.upload,
        truncated=truncated,
        error=error,
        models_first=scan.models_first,
    )


async def _enrich_required_envs(
    source: Path,
    output: Path,
    scan: _Scan,
    *,
    ai_required_envs: dict[str, tuple[str, ...]] | None = None,
    deadline: float,
    clock: Callable[[], float],
) -> bool:
    """Attach LLM-classified `required_env_names` to discovered rows, and say whether the
    provider billed a model this kit may not spend on.

    The walk's code rules already decide most names; the answer file always keeps the names they
    require (`_wire_row`), so the model can only add to them. Rows already classified during
    `find_agents` reuse those names directly without a second call. Remaining rows with names the
    rules left unclear are classified in bounded batches; any timeout or failure leaves only the
    rule-required names, so discovered agents are never lost.
    """
    provided = ai_required_envs or {}

    def _apply(rows: list[Row], mapping: dict[str, tuple[str, ...]]) -> list[Row]:
        return [
            replace(row, required_env_names=mapping[row.candidate.entry])
            if row.candidate.entry in mapping
            else row
            for row in rows
        ]

    if provided:
        scan.walk_rows = _apply(scan.walk_rows, provided)
        scan.ai_rows = _apply(scan.ai_rows, provided)

    try:
        _apply_static_env_enrichment(scan, deadline=deadline, clock=clock)
    except MemoryError:
        raise
    except Exception:
        logger.warning(
            "agent scan: static env pre-enrichment failed before LLM classification",
            exc_info=True,
        )

    if scan.upload:
        chosen, _ = _one_row(scan.walk_rows, scan.ai_rows)
        pending = [
            row
            for row in chosen
            if row.candidate.entry not in provided and row.candidate.unclear_env
        ]
    else:
        chosen, _ = choose_rows(
            [*scan.walk_rows, *scan.ai_rows], models_first=scan.models_first
        )
        pending = [
            row
            for row in chosen
            if row.candidate.entry not in provided and row.candidate.unclear_env
        ]

    if not pending:
        return False
    remaining = deadline - clock()
    if remaining < ENV_AI_MIN_LEFT:
        return False
    budget = min(limit_seconds(ENV_AI_ENV, ENV_AI_SECONDS), remaining - 5.0)
    if budget <= 0:
        return False
    try:
        env_outcome = await classify_required_envs(
            source,
            pending,
            seconds=budget,
            on_turn_end=lambda: write_reading_cost(output, complete=False),
        )
    except Exception:
        scan.complete = False
        logger.warning("agent scan: required env classification failed", exc_info=True)
        return False
    if not env_outcome.complete:
        scan.complete = False
    if env_outcome.forbidden:
        return True
    if env_outcome.required_by_entry:
        scan.walk_rows = _apply(scan.walk_rows, env_outcome.required_by_entry)
        scan.ai_rows = _apply(scan.ai_rows, env_outcome.required_by_entry)
    return False


async def _after_ai(
    job: HarnessJob,
    source: Path,
    output: Path,
    scan: _Scan,
    walk: WalkResult,
    outcome: AiOutcome,
    checker: FolderChecker,
    *,
    deadline: float,
    clock: Callable[[], float],
) -> int:
    if outcome.kind == "forbidden":
        return _result(job, output, scan, walk, outcome)
    for folder, entry in outcome.pairs:
        candidate = describe_entry(
            source,
            entry,
            folder,
            deadline=deadline,
            upload=scan.upload,
            clock=clock,
            hazards=scan.hazards,
        )
        if candidate is None:
            scan.truncated = True
            continue
        scan.ai_found.append(candidate)
    # Walk rows first, so a walk row always beats a model row for the same entry, and a
    # duplicate is never checked twice.
    taken = {row.candidate.entry for row in scan.walk_rows}
    fresh: list[Candidate] = []
    for candidate in scan.ai_found:
        if candidate.entry not in taken:
            taken.add(candidate.entry)
            fresh.append(candidate)
    scan.ai_found = fresh
    _check_into(
        scan.ai_rows,
        checker,
        source,
        fresh,
        scan,
        found_by_ai=True,
        deadline=deadline,
        clock=clock,
    )
    if await _enrich_required_envs(
        source,
        output,
        scan,
        ai_required_envs=outcome.required_envs,
        deadline=deadline,
        clock=clock,
    ):
        return _forbidden(output)
    return _result(job, output, scan, walk, outcome)


def _keep_what_was_paid_for(
    job: HarnessJob, output: Path, scan: _Scan, crash: Exception
) -> int:
    """After the model was paid for, a crash still ends in a file, never in a paid retry."""
    # Logged with its trace, as the reading helper logs a crash. Only the platform's secret
    # values are masked; a repo path in the message is not.
    logger.error("agent scan: failed after the model step", exc_info=crash)
    checked = {row.candidate.entry for row in scan.ai_rows}
    ai_rows = [
        *scan.ai_rows,
        *(
            _unchecked(candidate)
            for candidate in scan.ai_found
            if candidate.entry not in checked
        ),
    ]
    if scan.upload:
        rows, _ = _one_row(scan.walk_rows, ai_rows)
    else:
        rows = [*scan.walk_rows, *ai_rows]
    try:
        rows = _start_entries(scan, rows)
        body, _ = finish(
            rows=rows,
            root_name=root_name(job),
            commit_sha=None if scan.upload else job.source.commit_sha,
            truncated=True,
            error=None
            if rows
            else (SCAN_FAILED_AFTER_AI, _ERROR_MESSAGES[SCAN_FAILED_AFTER_AI]),
            models_first=scan.models_first,
        )
        write_agents_json(output, body)
        return EXIT_DONE
    except Exception:
        logger.error("agent scan: the kept rows could not be written", exc_info=True)
    try:
        body, _ = finish(
            rows=[],
            root_name=root_name(job),
            commit_sha=None if scan.upload else job.source.commit_sha,
            truncated=True,
            error=(SCAN_FAILED_AFTER_AI, _ERROR_MESSAGES[SCAN_FAILED_AFTER_AI]),
        )
        write_agents_json(output, body)
        return EXIT_DONE
    except Exception:
        logger.error("agent scan: the fixed error could not be written", exc_info=True)
    raise crash


async def _scan(job: HarnessJob, source: Path, output: Path, scan: _Scan) -> int:
    clock = time.monotonic
    # Taken first, so the source check counts against the clock too.
    deadline = clock() + limit_seconds(CLOCK_ENV, CLOCK)
    scan.deadline = deadline
    looked, folders, held = _look(source, deadline=deadline, clock=clock)
    if looked in ("limit", "clock"):
        # No regular file was found before the look's own bound or the clock: the same end as a
        # walk stopped with nothing found, and no model is asked.
        logger.info(
            "agent scan: the source look stopped, stopped=%s folders=%d held=%d",
            looked,
            folders,
            held,
        )
        return _result(job, output, scan, replace(_NO_WALK, stopped=looked), None)
    if looked == "none":
        return _fail(
            output,
            FailureDomain.PLATFORM_SYNC,
            SCAN_SOURCE_MISSING,
            "The source to scan is missing, is not a folder, or holds no file.",
            retryable=True,
        )
    try:
        walk = walk_repo(
            source,
            deadline=deadline,
            upload=scan.upload,
            clock=clock,
            hazards=scan.hazards,
        )
    except MemoryError:
        walk = _NO_WALK
        logger.warning("agent scan: the walk ran out of memory and was dropped")
    with FolderChecker() as checker:
        try:
            _check_into(
                scan.walk_rows,
                checker,
                source,
                walk.agents,
                scan,
                found_by_ai=False,
                deadline=deadline,
                clock=clock,
            )
        except FolderCheckerBroken:
            # No model has run yet, so a retry costs nothing that was paid for.
            return _fail(
                output,
                FailureDomain.INFRASTRUCTURE,
                SCAN_CRASHED,
                "The folder check could not run, before any model was asked.",
                retryable=True,
            )
        # A Python file that only calls a model says nothing of an agent written in TypeScript
        # or JavaScript beside it, which the walk can't list.
        asks_the_model = (
            (
                not walk.candidate_outside_side
                or (walk.only_weak_outside_side and walk.script_outside_side)
                or walk.unrepresented_js_agent_project
            )
            and walk.source_outside_side
            and walk.stopped == ""
            and deadline - clock() >= AI_LEAST_LEFT
        )
        if not asks_the_model:
            if await _enrich_required_envs(
                source,
                output,
                scan,
                deadline=deadline,
                clock=clock,
            ):
                return _forbidden(output)
            return _result(job, output, scan, walk, None)
        scan.models_first = walk.candidate_outside_side and walk.only_weak_outside_side
        outcome = await run_ai_step(
            source,
            hints=_hints(walk),
            seconds=min(
                limit_seconds(AI_ENV, AI_SECONDS), deadline - clock() - AI_RESERVE
            ),
            on_turn_end=lambda: write_reading_cost(output, complete=False),
        )
        if not outcome.complete:
            scan.complete = False
        # `_write` has already turned a ScanResultInvalid into its 78, so it never reaches here.
        try:
            return await _after_ai(
                job,
                source,
                output,
                scan,
                walk,
                outcome,
                checker,
                deadline=deadline,
                clock=clock,
            )
        except Exception as crash:
            return _keep_what_was_paid_for(job, output, scan, crash)


async def _work(job: HarnessJob, source: Path, output: Path) -> int:
    scan = _Scan(upload=job.source.kind is SourceKind.ARCHIVE, source=Path(source))
    try:
        return await _scan(job, Path(source), Path(output), scan)
    finally:
        # The one place the final cost is written, so no return can leave the helper's zero.
        write_reading_cost(output, complete=scan.complete)


FIND_AGENTS = ReadingMode(
    name="find_agents",
    check_job=_check_job,
    work=_work,
    time_limit_seconds=CLOCK,
    limit_env=CLOCK_ENV,
    limit_margin_seconds=HARD_LIMIT_MARGIN,
    timed_out_code=SCAN_HARD_LIMIT_REACHED,
    timed_out_retryable=False,
    crashed_code=SCAN_CRASHED,
)
