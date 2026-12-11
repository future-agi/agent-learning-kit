"""Asks a lightweight model about the environment variable names the walk's code rules leave
unclear for each discovered agent.

Runs only when the agent scan found at least one agent (`status == "found"`), skipping any agent
whose required env names were already returned by `find_agents` and any agent with no unclear
name. Each agent's unclear names go out with the lines that read them (file, line number and a few
lines either side), gathered from anywhere in the agent's folder, so one turn with no file tools
decides them. The model can only add names to what the code rules already require.

Any timeout, model error, or missing answer degrades gracefully to `{}`, which leaves the
rule-required names, so found agents are never lost or retried at extra cost.
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import math
import os
import posixpath
import re
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..providers import secret_shapes
from .backends import SessionSpec, StageDone, ToolServer, ToolSpec
from .backends.files import secret_path
from .config import chosen_model, load_skill
from .outbound import redact_outbound_text
from .reading_entry import MaskSecrets
from .scan_ai import (
    _SECRET_NAMES,
    CANCEL_SECONDS,
    EXIT_SECONDS,
    INTERRUPT_SECONDS,
    OPEN_SECONDS,
    SPEND_WAIT_SECONDS,
    _in_skipped_folder,
)
from .scan_document import Row
from .scan_walk import (
    _TEMPLATES,
    ENV_NAMES_KEPT,
    _is_side_path,
    sanitize_required_env_names,
)
from .session import Stage, Turn

logger = logging.getLogger(__name__)
logger.addFilter(MaskSecrets())

STAGE_NAME = "classify_env"
ENV_AI_ENV = "ALK_SCAN_ENV_AI_MAX_SECONDS"
ENV_MODEL_ENV = "ALK_SCAN_ENV_MODEL"
ENV_AI_SECONDS = 90.0
ENV_AI_MIN_LEFT = 15.0
MAX_TURNS = 2
IDLE_SECONDS = 30.0
BATCH_SIZE = 10

_CONTEXT_LINES = 3
_PLACES_PER_NAME = 3
_HITS_PER_FILE = 200
_MAX_LINE_CHARS = 300
_MAX_PROMPT_CHARS = 32_000
_MAX_SNIPPET_FILE_BYTES = 131_072
_MAX_LISTED_FILES = 500
_CODE_SUFFIXES = (
    ".py",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".yaml",
    ".yml",
    ".toml",
)
_BAD_SUBMIT = (
    'Give {"agents": [{"entry": ..., "required_env_names": [...]}]} matching the listed entries.'
)
_SUBMIT_AFTER_SUBMIT = "Already submitted: end your turn."


@dataclass(frozen=True)
class EnvAiOutcome:
    required_by_entry: dict[str, tuple[str, ...]]
    complete: bool
    forbidden: bool = False


@dataclass
class _EnvAnswer:
    called: bool = False
    required_by_entry: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def finished(self) -> bool:
        return self.called


class _EnvStage(Stage):
    def __init__(
        self, spec: SessionSpec, *, name: str, on_turn_end: Callable[[], None]
    ) -> None:
        super().__init__(spec, name=name, idle_retries=0)
        self.done: list[StageDone] = []
        self._on_turn_end = on_turn_end

    def _events(self, received: Any, turn: Turn) -> list[Any]:
        try:
            return super()._events(received, turn)
        finally:
            if isinstance(received, StageDone):
                self.done.append(received)
                try:
                    self._on_turn_end()
                except Exception:
                    logger.warning(
                        "classify_env: the cost note after the turn failed", exc_info=True
                    )


def _is_hidden_secret(path: str, root: Path | None = None) -> bool:
    parts = path.split("/")
    if secret_path(path, root):
        return True
    for part in parts:
        lowered = part.lower()
        if any(fnmatch.fnmatch(lowered, pat) for pat in _SECRET_NAMES):
            return True
    return False


def _refused_path(rel: str, root: Path) -> bool:
    return (
        posixpath.basename(rel) in _TEMPLATES
        or _is_hidden_secret(rel, root)
        or _in_skipped_folder(rel.split("/")[:-1])
    )


def _read_safe_text(root: Path, rel: str, *, max_bytes: int = _MAX_SNIPPET_FILE_BYTES) -> str | None:
    try:
        real_root = os.path.realpath(str(root))
        if _refused_path(rel, Path(real_root)):
            return None
        joined = os.path.join(real_root, rel)
        real = os.path.realpath(joined)
        if not real.startswith(real_root.rstrip(os.sep) + os.sep):
            return None
        resolved = os.path.relpath(real, real_root).replace(os.sep, "/")
        if resolved != posixpath.normpath(rel) or _refused_path(
            resolved, Path(real_root)
        ):
            return None
        descriptor = os.open(joined, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            status = os.fstat(descriptor)
            if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                return None
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
        finally:
            os.close(descriptor)
    except OSError:
        logger.info("classify_env: a file could not be read", exc_info=True)
        return None
    data = b"".join(chunks)
    if b"\x00" in data[:4096]:
        return None
    return data[:max_bytes].decode("utf-8", errors="replace")


def _redacted_lines(text: str) -> list[str]:
    end = len(text)
    spans = sorted(
        (start, min(stop, end))
        for start, stop, _ in secret_shapes.find(text + "...", True)
        if start < end
    )
    pieces: list[str] = []
    at = 0
    for start, stop in spans:
        if stop <= at:
            continue
        start = max(start, at)
        breaks = len((text[start:stop] + "x").splitlines()) - 1
        pieces.append(text[at:start])
        pieces.append(secret_shapes.REDACTED + "\n" * breaks)
        at = stop
    pieces.append(text[at:])
    hits: list[str] = []
    lines = [
        redact_outbound_text(line, hits=hits) for line in "".join(pieces).splitlines()
    ]
    if spans or hits:
        logger.info("classify_env: masked secrets in a file before excerpting it")
    return lines


@dataclass
class _PromptFiles:
    source: Path
    names: frozenset[str] = frozenset()
    deadline: float = math.inf
    listings: dict[str, tuple[str, ...]] = field(default_factory=dict)
    hits: dict[str, tuple[tuple[str, int], ...]] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    shown: dict[str, list[str]] = field(default_factory=dict)

    def out_of_time(self) -> bool:
        return time.monotonic() > self.deadline

    def listing(self, subfolder: str) -> tuple[str, ...]:
        cached = self.listings.get(subfolder)
        if cached is None:
            cached = self._list(subfolder)
            self.listings[subfolder] = cached
        return cached

    def _list(self, subfolder: str) -> tuple[str, ...]:
        search_root = self.source / subfolder if subfolder else self.source
        files: list[str] = []
        seen = 0
        if not search_root.is_dir():
            return ()
        real_root = os.path.realpath(str(self.source))
        expected = (
            os.path.join(real_root, *subfolder.split("/")) if subfolder else real_root
        )
        if os.path.realpath(str(search_root)) != expected:
            return ()
        for dirpath, dirnames, filenames in os.walk(search_root, followlinks=False):
            dirnames.sort()
            filenames.sort()
            rel_dir = os.path.relpath(dirpath, self.source)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            dirnames[:] = [
                d
                for d in dirnames
                if not _in_skipped_folder([d])
                and not d.startswith(".")
                and not _is_side_path(f"{rel_dir}/{d}" if rel_dir else d)
            ]
            seen += len(filenames)
            for name in filenames:
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if not _is_side_path(rel) and name.endswith(_CODE_SUFFIXES):
                    files.append(rel)
            if seen >= _MAX_LISTED_FILES or self.out_of_time():
                break
        return tuple(files)

    def text(self, rel: str) -> str:
        cached = self.texts.get(rel)
        if cached is None:
            cached = _read_safe_text(self.source, rel) or ""
            self.texts[rel] = cached
        return cached

    def text_lines(self, rel: str) -> list[str]:
        cached = self.shown.get(rel)
        if cached is None:
            text = self.text(rel)
            cached = _redacted_lines(text) if text else []
            self.shown[rel] = cached
        return cached

    def file_hits(self, rel: str) -> tuple[tuple[str, int], ...]:
        cached = self.hits.get(rel)
        if cached is not None:
            return cached
        found: list[tuple[str, int]] = []
        if self.names:
            pattern = re.compile(
                r"(?<![A-Za-z0-9_])("
                + "|".join(map(re.escape, sorted(self.names)))
                + r")(?![A-Za-z0-9_])"
            )
            for number, line in enumerate(self.text(rel).splitlines(), start=1):
                for match in pattern.finditer(line):
                    if len(found) < _HITS_PER_FILE:
                        found.append((match.group(1), number))
        cached = tuple(found)
        self.hits[rel] = cached
        if not cached:
            self.texts.pop(rel, None)
        return cached


def _places(files: _PromptFiles, row: Row) -> dict[str, list[tuple[str, int]]]:
    candidate = row.candidate
    places: dict[str, list[tuple[str, int]]] = {name: [] for name in candidate.unclear_env}
    for name, kind, path, line in candidate.env_reads:
        if kind == "unclear" and path and line > 0:
            places[name].append((path, line))
    for rel in files.listing(candidate.subfolder):
        if files.out_of_time() or all(
            len(spots) >= _PLACES_PER_NAME for spots in places.values()
        ):
            break
        for name, number in files.file_hits(rel):
            spots = places.get(name)
            if spots is not None and len(spots) < _PLACES_PER_NAME and (rel, number) not in spots:
                spots.append((rel, number))
    return places


def _excerpt(files: _PromptFiles, rel: str, line: int) -> str:
    lines = files.text_lines(rel)
    if not lines or line > len(lines):
        return ""
    first = max(1, line - _CONTEXT_LINES)
    last = min(len(lines), line + _CONTEXT_LINES)
    shown = [
        f"{'>' if number == line else ' '}{number}: {lines[number - 1][:_MAX_LINE_CHARS]}"
        for number in range(first, last + 1)
    ]
    return "\n".join(shown)


def _agent_context(source: Path, row: Row, files: _PromptFiles | None = None) -> str:
    candidate = row.candidate
    unclear = candidate.unclear_env
    files = files if files is not None else _PromptFiles(source, frozenset(unclear))
    fw = row.framework.get("label") or row.framework.get("name") or "unknown"
    blocks = [
        f"### Agent: `{candidate.entry}`",
        f"- subfolder: `{candidate.subfolder}`",
        f"- framework: `{fw}`",
        f"- already required by the code rules: {', '.join(candidate.required_env) or '(none)'}",
        f"- names to classify: {', '.join(unclear)}",
    ]
    for name, spots in _places(files, row).items():
        blocks.append(f"#### `{name}`")
        for rel, line in spots:
            excerpt = _excerpt(files, rel, line)
            if excerpt:
                blocks.append(f"`{rel}:{line}`\n```\n{excerpt}\n```")
    return "\n".join(blocks)


def _build_prompt(
    source: Path, rows: Sequence[Row], *, deadline: float = math.inf
) -> str:
    header = (
        "Decide which of the listed names each agent strictly requires, "
        "then call mcp__scan_env__submit_required_envs once.\n\n"
    )
    names = frozenset(name for row in rows for name in row.candidate.unclear_env)
    files = _PromptFiles(source, names, deadline)
    parts = [header]
    total = len(header)
    for row in rows:
        chunk = _agent_context(source, row, files) + "\n\n"
        if total + len(chunk) > _MAX_PROMPT_CHARS and len(parts) > 1:
            minimal = (
                f"### Agent: `{row.candidate.entry}`\n"
                f"- subfolder: `{row.candidate.subfolder}`\n"
                f"- names to classify: {', '.join(row.candidate.unclear_env)}\n\n"
            )
            parts.append(minimal)
            total += len(minimal)
            continue
        parts.append(chunk)
        total += len(chunk)
    return "".join(parts)


def _submit_server(allowed: dict[str, frozenset[str]], answer: _EnvAnswer) -> ToolServer:
    async def submit_required_envs(arguments: dict[str, Any]) -> dict[str, Any]:
        if answer.called:
            return {"content": [{"type": "text", "text": _SUBMIT_AFTER_SUBMIT}]}
        agents = arguments.get("agents")
        if not isinstance(agents, list) or len(agents) > BATCH_SIZE:
            return {"content": [{"type": "text", "text": _BAD_SUBMIT}], "is_error": True}
        collected: dict[str, tuple[str, ...]] = {}
        for item in agents:
            if not isinstance(item, dict):
                continue
            entry = item.get("entry")
            if not isinstance(entry, str) or entry not in allowed:
                continue
            collected[entry] = tuple(
                name
                for name in sanitize_required_env_names(item.get("required_env_names"))
                if name in allowed[entry]
            )
        answer.called = True
        answer.required_by_entry = collected
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Recorded required env classification for {len(collected)} agent(s). End your turn now.",
                }
            ]
        }

    return ToolServer(
        name="scan_env",
        tools=[
            ToolSpec(
                name="submit_required_envs",
                description=(
                    "Submit, for each listed agent, the listed names it strictly requires."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "agents": {
                            "type": "array",
                            "maxItems": BATCH_SIZE,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "entry": {"type": "string"},
                                    "required_env_names": {
                                        "type": "array",
                                        "maxItems": ENV_NAMES_KEPT,
                                        "items": {"type": "string"},
                                    },
                                },
                                "required": ["entry", "required_env_names"],
                            },
                        }
                    },
                    "required": ["agents"],
                },
                handler=submit_required_envs,
            )
        ],
    )


async def _stop(stage: _EnvStage, task: asyncio.Task[Any]) -> None:
    try:
        await asyncio.wait_for(stage.interrupt_response(), INTERRUPT_SECONDS)
    except Exception:
        logger.warning("classify_env: interrupt did not complete cleanly", exc_info=True)
    await asyncio.wait({task}, timeout=SPEND_WAIT_SECONDS)
    if not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=CANCEL_SECONDS)


async def _leave(stage: _EnvStage) -> None:
    try:
        await asyncio.wait_for(stage.__aexit__(None, None, None), EXIT_SECONDS)
    except Exception:
        logger.warning("classify_env: session failed to close", exc_info=True)


def _env_model() -> str:
    return chosen_model(os.environ.get(ENV_MODEL_ENV, "").strip() or None)


async def _classify_batch(
    source: Path,
    rows: Sequence[Row],
    *,
    seconds: float,
    on_turn_end: Callable[[], None],
    deadline: float = math.inf,
) -> EnvAiOutcome:
    allowed = {row.candidate.entry: frozenset(row.candidate.unclear_env) for row in rows}
    answer = _EnvAnswer()
    prompt = _build_prompt(source, rows, deadline=deadline)
    spec = SessionSpec(
        system_prompt=load_skill("classify-env"),
        servers={"scan_env": _submit_server(allowed, answer)},
        builtins=(),
        cwd=str(source),
        max_turns=MAX_TURNS,
        model=_env_model(),
        ask=None,
        gated=True,
        thinking=False,
        idle_timeout_seconds=IDLE_SECONDS,
    )
    stage = _EnvStage(spec, name=STAGE_NAME, on_turn_end=on_turn_end)
    stopped = False
    try:
        try:
            await asyncio.wait_for(stage.__aenter__(), OPEN_SECONDS)
        except Exception:
            logger.warning(
                "classify_env: session did not open; falling back to the rule-required names",
                exc_info=True,
            )
            return EnvAiOutcome({}, complete=False)
        task = asyncio.create_task(stage.say(prompt))
        try:
            finished, _ = await asyncio.wait({task}, timeout=seconds)
            stopped = not finished
            if stopped:
                await _stop(stage, task)
            if task.done() and not task.cancelled():
                exc = task.exception()
                if exc is not None:
                    logger.warning(
                        "classify_env: model step failed; falling back", exc_info=exc
                    )
        finally:
            if not task.done():
                task.cancel()
    finally:
        await _leave(stage)

    complete = bool(stage.done) and not stopped
    forbidden = bool(stage.forbidden_models())
    logger.info(
        "classify_env: classified=%d/%d complete=%s forbidden=%s",
        len(answer.required_by_entry),
        len(rows),
        complete,
        forbidden,
    )
    if forbidden:
        return EnvAiOutcome({}, complete=complete, forbidden=True)
    return EnvAiOutcome(dict(answer.required_by_entry), complete=complete)


async def classify_required_envs(
    source: Path,
    rows: Sequence[Row],
    *,
    seconds: float,
    on_turn_end: Callable[[], None],
) -> EnvAiOutcome:
    """Classify the unclear env var names of ``rows`` in bounded batches."""
    rows = [row for row in rows if row.candidate.unclear_env]
    if not rows or seconds <= 0:
        return EnvAiOutcome({}, complete=True)
    deadline = time.monotonic() + seconds
    combined: dict[str, tuple[str, ...]] = {}
    complete = True
    batches = [rows[i : i + BATCH_SIZE] for i in range(0, len(rows), BATCH_SIZE)]
    per_batch = seconds / len(batches)
    for batch in batches:
        left = deadline - time.monotonic()
        if left <= 0:
            complete = False
            break
        outcome = await _classify_batch(
            source,
            batch,
            seconds=min(per_batch, left),
            on_turn_end=on_turn_end,
            deadline=deadline,
        )
        if not outcome.complete:
            complete = False
        if outcome.forbidden:
            return EnvAiOutcome({}, complete=complete, forbidden=True)
        combined.update(outcome.required_by_entry)
    return EnvAiOutcome(combined, complete=complete)
