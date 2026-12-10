"""Asks a lightweight model which environment variable names are strictly required for each
discovered agent.

Runs only when the agent scan found at least one agent (`status == "found"`), skipping any agent
whose required env names were already returned by `find_agents`. Pre-packs the entry file and
secret-safe env/config snippets from each agent's folder so most classifications finish in 1-2
turns, while still offering the scan's bounded read-only file tools if an agent delegates its
config to another module.

Any timeout, model error, or missing answer degrades gracefully to `{}` so found agents are never
lost or retried at extra cost.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backends import SessionSpec, StageDone, ToolServer, ToolSpec
from .backends.files import secret_path
from .config import chosen_model, load_skill
from .credentials import _OS_ENVIRONMENT
from .reading_entry import MaskSecrets
from .scan_ai import (
    _SECRET_NAMES,
    CANCEL_SECONDS,
    EXIT_SECONDS,
    INTERRUPT_SECONDS,
    OPEN_SECONDS,
    SPEND_WAIT_SECONDS,
    _in_skipped_folder,
    rooted_file_tools,
)
from .scan_document import Row
from .scan_walk import (
    _ENV_NAME,
    _ENV_NAME_MAX,
    _TEMPLATES,
    ENV_NAMES_KEPT,
    _is_reserved_env,
    _is_side_path,
    _template_names,
)
from .session import Stage, Turn

logger = logging.getLogger(__name__)
logger.addFilter(MaskSecrets())

STAGE_NAME = "classify_env"
ENV_AI_ENV = "ALK_SCAN_ENV_AI_MAX_SECONDS"
ENV_MODEL_ENV = "ALK_SCAN_ENV_MODEL"
ENV_AI_SECONDS = 45.0
ENV_AI_MIN_LEFT = 15.0
MAX_TURNS = 8
IDLE_SECONDS = 30.0
BATCH_SIZE = 10

_MAX_ENTRY_LINES = 160
_MAX_ENTRY_CHARS = 8_000
_MAX_EXTRA_FILES = 6
_MAX_EXTRA_FILE_CHARS = 3_000
_MAX_PROMPT_CHARS = 32_000
_MAX_SNIPPET_FILE_BYTES = 131_072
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
    ".json",
)
_CONFIG_FILENAMES = frozenset(
    {
        "pyproject.toml",
        "requirements.txt",
        "package.json",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
        "langgraph.json",
        "root_agent.yaml",
    }
)
# File-based credential aliases are collected through a separate file upload control, never as
# text env vars.
_CREDENTIAL_FILE_ENVS = frozenset(
    {
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_APPLICATION_CREDENTIALS_JSON",
    }
)
_SNIPPET_SIGNAL = re.compile(
    r"(?:environ|getenv|process\.env|BaseSettings|pydantic_settings|SettingsConfigDict|"
    r"Field\(|alias=|env_prefix|api_key|ChatOpenAI|ChatAnthropic|ChatGoogle|init_chat_model|"
    r"OpenAI\(|AsyncOpenAI\(|Anthropic\(|AsyncAnthropic\(|genai\.Client|litellm|"
    r"livekit|pipecat|deepgram|elevenlabs|cartesia|vapi|retell|tavily|"
    r"LlmAgent|AgentSession|Agent\(|Crew\(|StateGraph|create_agent|create_deep_agent|"
    r"AssistantAgent|ChatCompletionAgent|CodeAgent|RequirementAgent|dspy\.|\$\{[A-Z_])"
)
_BAD_SUBMIT = (
    'Give {"agents": [{"entry": ..., "required_env_names": [...]}]} matching the listed entries.'
)
_SUBMIT_AFTER_SUBMIT = "Already submitted: end your turn."


@dataclass(frozen=True)
class EnvAiOutcome:
    required_by_entry: dict[str, tuple[str, ...]]
    complete: bool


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


def sanitize_required_env_names(raw: Any) -> tuple[str, ...]:
    """Keep only valid, non-reserved, non-OS, non-credential-file environment variable names."""
    if not isinstance(raw, (list, tuple)):
        return ()
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if (
            not name
            or len(name) > _ENV_NAME_MAX
            or _ENV_NAME.fullmatch(name) is None
            or _is_reserved_env(name)
            or name in _OS_ENVIRONMENT
            or name in _CREDENTIAL_FILE_ENVS
            or name in seen
        ):
            continue
        seen.add(name)
        cleaned.append(name)
        if len(cleaned) >= ENV_NAMES_KEPT:
            break
    return tuple(cleaned)


def _is_hidden_secret(path: str) -> bool:
    import fnmatch

    parts = path.split("/")
    if secret_path(path):
        return True
    for part in parts:
        lowered = part.lower()
        if any(fnmatch.fnmatch(lowered, pat) for pat in _SECRET_NAMES):
            return True
    return False


def _read_safe_text(root: Path, rel: str, *, max_bytes: int = _MAX_SNIPPET_FILE_BYTES) -> str | None:
    if _is_hidden_secret(rel):
        return None
    parts = rel.split("/")
    if _in_skipped_folder(parts[:-1]):
        return None
    full = root / rel
    try:
        resolved_root = os.path.realpath(str(root))
        resolved_file = os.path.realpath(str(full))
        if resolved_file != resolved_root and not resolved_file.startswith(resolved_root + os.sep):
            return None
        if not full.is_file() or full.is_symlink():
            return None
        with open(full, "rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    return data[:max_bytes].decode("utf-8", errors="replace")


def _extract_signal_lines(text: str, *, max_chars: int) -> str:
    lines = text.splitlines()
    picked: list[int] = []
    seen: set[int] = set()
    for idx, line in enumerate(lines):
        if _SNIPPET_SIGNAL.search(line):
            for near in range(max(0, idx - 1), min(len(lines), idx + 3)):
                if near not in seen:
                    seen.add(near)
                    picked.append(near)
    if not picked:
        return ""
    picked.sort()
    out: list[str] = []
    size = 0
    for idx in picked:
        rendered = f"{idx + 1}: {lines[idx][:300]}"
        if size + len(rendered) + 1 > max_chars:
            break
        out.append(rendered)
        size += len(rendered) + 1
    return "\n".join(out)


def _agent_context(source: Path, row: Row) -> str:
    candidate = row.candidate
    fw = row.framework.get("label") or row.framework.get("name") or "unknown"
    blocks = [
        f"### Agent: `{candidate.entry}`",
        f"- subfolder: `{candidate.subfolder}`",
        f"- framework: `{fw}`",
        f"- scanned env_names: {', '.join(candidate.env_names) or '(none)'}",
    ]
    entry_text = _read_safe_text(source, candidate.entry)
    if entry_text:
        head = "\n".join(entry_text.splitlines()[:_MAX_ENTRY_LINES])[:_MAX_ENTRY_CHARS]
        blocks.append(f"#### Entry excerpt (`{candidate.entry}`)\n```\n{head}\n```")

    search_root = source / candidate.subfolder if candidate.subfolder else source
    extra_added = 0
    template_keys: set[str] = set()
    if search_root.is_dir():
        for dirpath, dirnames, filenames in os.walk(search_root, followlinks=False):
            dirnames.sort()
            filenames.sort()
            rel_dir = os.path.relpath(dirpath, source)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
            dirnames[:] = [
                d
                for d in dirnames
                if not _in_skipped_folder([d])
                and not d.startswith(".")
                and not _is_side_path(f"{rel_dir}/{d}" if rel_dir else d)
            ]
            for name in filenames:
                rel = f"{rel_dir}/{name}" if rel_dir else name
                if rel == candidate.entry:
                    continue
                if name in _TEMPLATES:
                    try:
                        with open(Path(dirpath, name), "rb") as handle:
                            template_keys |= _template_names(handle.read(_MAX_SNIPPET_FILE_BYTES))
                    except OSError:
                        pass
                    continue
                if extra_added >= _MAX_EXTRA_FILES:
                    continue
                if _is_side_path(rel):
                    continue
                if not (name in _CONFIG_FILENAMES or name.endswith(_CODE_SUFFIXES)):
                    continue
                text = _read_safe_text(source, rel)
                if not text:
                    continue
                if name in ("pyproject.toml", "requirements.txt", "package.json", "langgraph.json", "root_agent.yaml"):
                    snippet = "\n".join(text.splitlines()[:60])[:_MAX_EXTRA_FILE_CHARS]
                else:
                    snippet = _extract_signal_lines(text, max_chars=_MAX_EXTRA_FILE_CHARS)
                if snippet:
                    blocks.append(f"#### File snippet (`{rel}`)\n```\n{snippet}\n```")
                    extra_added += 1
    if template_keys:
        clean_tpl = sorted(
            k for k in template_keys if not _is_reserved_env(k) and k not in _OS_ENVIRONMENT
        )
        if clean_tpl:
            blocks.append(f"- template key names (names only, no values): {', '.join(clean_tpl[:50])}")
    return "\n".join(blocks)


def _build_prompt(source: Path, rows: Sequence[Row]) -> str:
    header = (
        "Classify the strictly required environment variable names for each agent below, "
        "then call mcp__scan_env__submit_required_envs once.\n\n"
    )
    parts = [header]
    total = len(header)
    for row in rows:
        chunk = _agent_context(source, row) + "\n\n"
        if total + len(chunk) > _MAX_PROMPT_CHARS and len(parts) > 1:
            # Keep at least the metadata line for remaining agents in the batch so none is omitted.
            minimal = (
                f"### Agent: `{row.candidate.entry}`\n"
                f"- subfolder: `{row.candidate.subfolder}`\n"
                f"- scanned env_names: {', '.join(row.candidate.env_names) or '(none)'}\n\n"
            )
            parts.append(minimal)
            total += len(minimal)
            continue
        parts.append(chunk)
        total += len(chunk)
    return "".join(parts)


def _submit_server(allowed_entries: frozenset[str], answer: _EnvAnswer) -> ToolServer:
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
            if not isinstance(entry, str) or entry not in allowed_entries:
                continue
            collected[entry] = sanitize_required_env_names(item.get("required_env_names"))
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
                    "Submit the strictly required environment variable names for each listed agent."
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
) -> EnvAiOutcome:
    allowed = frozenset(row.candidate.entry for row in rows)
    answer = _EnvAnswer()
    prompt = _build_prompt(source, rows)
    spec = SessionSpec(
        system_prompt=load_skill("classify-env"),
        servers={
            "scan_files": rooted_file_tools(source, finished=answer.finished),
            "scan_env": _submit_server(allowed, answer),
        },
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
        except Exception as exc:
            logger.warning(
                "classify_env: session did not open (%s); falling back to empty required_env_names",
                type(exc).__name__,
            )
            return EnvAiOutcome({}, complete=True)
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
                        "classify_env: model step failed (%s); falling back",
                        type(exc).__name__,
                    )
        finally:
            if not task.done():
                task.cancel()
    finally:
        await _leave(stage)

    complete = (bool(stage.done) or not stopped) and not stopped
    logger.info(
        "classify_env: classified=%d/%d complete=%s",
        len(answer.required_by_entry),
        len(rows),
        complete,
    )
    return EnvAiOutcome(dict(answer.required_by_entry), complete=complete)


async def classify_required_envs(
    source: Path,
    rows: Sequence[Row],
    *,
    seconds: float,
    on_turn_end: Callable[[], None],
) -> EnvAiOutcome:
    """Classify strictly required env var names for ``rows`` in bounded batches."""
    if not rows or seconds <= 0:
        return EnvAiOutcome({}, complete=True)
    combined: dict[str, tuple[str, ...]] = {}
    complete = True
    batches = [rows[i : i + BATCH_SIZE] for i in range(0, len(rows), BATCH_SIZE)]
    per_batch = seconds / len(batches)
    for batch in batches:
        outcome = await _classify_batch(
            source, batch, seconds=per_batch, on_turn_end=on_turn_end
        )
        combined.update(outcome.required_by_entry)
        if not outcome.complete:
            complete = False
    return EnvAiOutcome(combined, complete=complete)
