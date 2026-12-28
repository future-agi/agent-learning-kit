"""The file an agent's own start command runs, and the code files a person may pick instead."""

from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import shlex
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .bundle_author_v2 import (
    _NODE_EXTENSIONS,
    _NODE_LAUNCHER_HEADS,
    _PYTHON_RUNNER,
    _python_flag_cursor,
    _started_operand,
    _unwrap_runner_prefix,
)
from .framework_detection import _ALWAYS_SKIPPED, _read_file
from .reading_entry import MaskSecrets
from .scan_walk import (
    _BUILT_FOLDERS,
    _MAX_AST_BYTES,
    _SOURCE_SUFFIXES,
    _has_link,
    _inspect_python_ast,
    _is_never_agent_path,
    _is_test_path,
    _is_written_script,
    _join,
    _source_files,
    _under,
    fits_path_rule,
)

logger = logging.getLogger(__name__)
logger.addFilter(MaskSecrets())

EntryReason = Literal["start_command", "serves", "picked", "runnable"]
ENTRY_REASONS: tuple[EntryReason, ...] = (
    "start_command",
    "serves",
    "picked",
    "runnable",
)
ENTRY_OPTIONS_KEPT = 10

CODE_SUFFIXES = tuple(suffix for suffix in _SOURCE_SUFFIXES if suffix != ".ipynb")
_NODE_SUFFIXES = tuple(
    suffix for suffix in _NODE_EXTENSIONS if suffix in CODE_SUFFIXES and "js" in suffix
)
_START_FILE_BYTES = 65_536
_PACKAGE_BYTES = 1_048_576
_SCRIPT_DEPTH = 3
_PACKAGE_MANAGERS = _NODE_LAUNCHER_HEADS - {"node", "npx"}
_SHELLS = frozenset({"sh", "bash", "/bin/sh", "/bin/bash"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
_SHELL_SIGNS = re.compile(r"[;|&<>`()]")
_SCRIPT_TEXT = re.compile(
    r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|`(?:\\.|[^`\\])*`",
    re.DOTALL,
)
_SCRIPT_SERVES = re.compile(
    r"\.listen\s*\(|\bcreateServer\s*\(|\b(?:Bun|Deno)\.serve\s*\("
    r"|\bnew\s+(?:Hono|Koa|WebSocketServer)\s*\(|\b(?:express|fastify)\s*\(\s*[)\{]"
)

_SEEN_FILES = 50_000
_LISTED_FILES = 2_000
_READ_BYTES = 16_777_216


@dataclass
class Budget:
    seen: int = _SEEN_FILES
    files: int = _LISTED_FILES
    read_bytes: int = _READ_BYTES
    folders: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = field(
        default_factory=dict
    )


def _bounded(top: str, folder: str, name: str, limit: int) -> bytes | None:
    try:
        data = _read_file(os.path.join(top, folder, name), limit + 1)
    except (OSError, ValueError):
        return None
    return None if len(data) > limit else data


def _command(text: str) -> list[str] | None:
    *before, last = (part.strip() for part in text.split("&&"))
    if (
        not last
        or _SHELL_SIGNS.search(last)
        or any(part.startswith("cd ") for part in before)
    ):
        return None
    try:
        return shlex.split(last)
    except ValueError:
        return None


def _plain(argv: Sequence[str]) -> list[str]:
    plain = list(argv)
    for _ in range(4):
        if plain[:1] in (["exec"], ["env"]) or (
            plain and _ASSIGNMENT.fullmatch(plain[0])
        ):
            plain = plain[1:]
        elif len(plain) == 3 and plain[0] in _SHELLS and plain[1] == "-c":
            plain = _command(plain[2]) or []
        else:
            break
    return plain


def _instructions(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    held = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not held and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            held += stripped[:-1] + " "
            continue
        keyword, _, rest = (held + stripped).partition(" ")
        held = ""
        found.append((keyword.upper(), rest.strip()))
    return found


def _instruction_argv(rest: str) -> tuple[list[str] | None, bool]:
    if rest.startswith("["):
        try:
            argv = json.loads(rest)
        except ValueError:
            return None, True
        if isinstance(argv, list) and all(isinstance(item, str) for item in argv):
            return argv, True
        return None, True
    return _command(rest), False


def _dockerfile_start(top: str, folder: str) -> tuple[list[str], str] | None:
    data = _bounded(top, folder, "Dockerfile", _START_FILE_BYTES)
    if data is None:
        return None
    entrypoint: tuple[list[str] | None, bool] | None = None
    command: list[str] | None = None
    workdir = ""
    for keyword, rest in _instructions(data.decode("utf-8", errors="replace")):
        if keyword == "FROM":
            entrypoint, command, workdir = None, None, ""
        elif keyword == "WORKDIR":
            workdir = posixpath.normpath(
                posixpath.join(workdir or "/", rest.strip('"'))
            )
        elif keyword == "ENTRYPOINT":
            entrypoint = _instruction_argv(rest)
        elif keyword == "CMD":
            command = _instruction_argv(rest)[0]
    if entrypoint is not None:
        argv, exec_form = entrypoint
        if argv is None:
            return None
        argv = [*argv, *(command or [])] if exec_form else argv
    else:
        argv = command
    argv = _plain(argv or [])
    return (argv, workdir) if argv else None


def _in_skipped_folder(path: str) -> bool:
    return _is_test_path(path) or any(
        part in _ALWAYS_SKIPPED or part in _BUILT_FOLDERS
        for part in path.split("/")[:-1]
    )


def _regular(top: str, path: str) -> bool:
    try:
        return not _has_link(top, posixpath.dirname(path)) and stat.S_ISREG(
            os.lstat(os.path.join(top, path)).st_mode
        )
    except (OSError, ValueError):
        return False


def _code_file(top: str, folder: str, value: str, workdir: str) -> str | None:
    if value.startswith("/"):
        inside = workdir.rstrip("/") + "/"
        if not workdir or not value.startswith(inside):
            return None
        value = value[len(inside) :]
    path = posixpath.normpath(_join(folder, value))
    if path.startswith(("../", "/")) or path in ("..", ".") or not _under(path, folder):
        return None
    tries = (
        [path]
        if path.endswith(CODE_SUFFIXES)
        else [path + end for end in _NODE_SUFFIXES]
    )
    for found in tries:
        if (
            fits_path_rule(found)
            and not _in_skipped_folder(found)
            and _regular(top, found)
        ):
            return found
    return None


def _package_script(top: str, folder: str, script: str, depth: int) -> str | None:
    data = _bounded(top, folder, "package.json", _PACKAGE_BYTES)
    if data is None:
        return None
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError):
        return None
    scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
    text = scripts.get(script) if isinstance(scripts, dict) else None
    if not isinstance(text, str):
        return _code_file(top, folder, "server.js", "") if script == "start" else None
    argv = _command(text)
    return _started(top, folder, argv, "", depth + 1) if argv else None


def _started_module(argv: Sequence[str]) -> str | None:
    """The Python module named by ``-m <module>`` in a direct or runner-wrapped command."""
    tokens = _unwrap_runner_prefix(argv)
    if not tokens or not _PYTHON_RUNNER.fullmatch(posixpath.basename(tokens[0])):
        return None
    cursor = _python_flag_cursor(tokens, 1)
    if cursor is None:
        return None
    token = tokens[cursor]
    if token == "-m":
        module = tokens[cursor + 1] if cursor + 1 < len(tokens) else None
    elif token.startswith("-m") and len(token) > 2:
        module = token[2:]
    else:
        return None
    if not module or not all(part.isidentifier() for part in module.split(".")):
        return None
    return module


def _started(
    top: str, folder: str, argv: Sequence[str], workdir: str, depth: int
) -> str | None:
    argv = _plain(argv)
    if not argv or depth > _SCRIPT_DEPTH:
        return None
    head = posixpath.basename(argv[0])
    if head in _PACKAGE_MANAGERS or head == "bun":
        words = [word for word in argv[1:] if not word.startswith("-")]
        if words[:1] in (["run"], ["run-script"]):
            words = words[1:]
        if words and not words[0].endswith(CODE_SUFFIXES):
            return _package_script(top, folder, words[0], depth)
        if head != "bun":
            return None
    index = _started_operand(argv)
    if index is not None:
        return _code_file(top, folder, argv[index], workdir)
    module = _started_module(argv)
    if module is None:
        return None
    relative = "/".join(module.split("."))
    return _code_file(top, folder, f"{relative}.py", workdir) or _code_file(
        top, folder, f"{relative}/__main__.py", workdir
    )


def _procfile_start(top: str, folder: str) -> str | None:
    data = _bounded(top, folder, "Procfile", _START_FILE_BYTES)
    if data is None:
        return None
    for line in data.decode("utf-8", errors="replace").splitlines():
        kind, _, text = line.partition(":")
        if kind.strip() == "web":
            argv = _command(text)
            return _started(top, folder, argv, "", 0) if argv else None
    return None


def start_file(source: Path, folder: str) -> str | None:
    top = os.fspath(source)
    if (folder and not fits_path_rule(folder)) or _has_link(top, folder):
        return None
    try:
        docker = _dockerfile_start(top, folder)
        if docker is not None:
            found = _started(top, folder, docker[0], docker[1], 0)
            if found:
                return found
        return _package_script(top, folder, "start", 0) or _procfile_start(top, folder)
    except MemoryError:
        raise
    except Exception:
        logger.warning("agent scan: the start command could not be read", exc_info=True)
        return None


def _script_code(text: str) -> str:
    return _SCRIPT_TEXT.sub(
        lambda match: " " if match.group(0).startswith("/") else '""', text
    )


def _serves(full: str, name: str, budget: Budget) -> bool:
    limit = min(_MAX_AST_BYTES, budget.read_bytes)
    if limit <= 0:
        return False
    try:
        data = _read_file(full, limit + 1)
    except (OSError, ValueError):
        return False
    budget.read_bytes -= len(data)
    if len(data) > limit:
        return False
    if name.endswith(".py"):
        return _inspect_python_ast(
            data, has_provider=False, has_models=False, has_tools=False
        ).has_server_or_chat_ui
    text = _script_code(data.decode("utf-8", errors="replace"))
    return _SCRIPT_SERVES.search(text) is not None


def _runnable(path: str) -> bool:
    return (
        path.endswith(CODE_SUFFIXES)
        and fits_path_rule(path)
        and not _is_never_agent_path(path)
        and (path.endswith(".py") or _is_written_script(path))
    )


def _shallow_first(path: str) -> tuple[int, str]:
    return path.count("/"), path


def _folder_files(
    top: str, folder: str, budget: Budget, deadline: float, clock: Callable[[], float]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    held = budget.folders.get(folder)
    if held is not None:
        return held
    serving: list[str] = []
    runnable: list[str] = []
    if not _has_link(top, folder):
        start = os.path.join(top, folder) if folder else top
        try:
            for directory, at, name in _source_files(top, start, side=False):
                budget.seen -= 1
                if budget.seen < 0 or budget.files <= 0 or clock() > deadline:
                    break
                path = _join(at, name)
                if not _runnable(path):
                    continue
                budget.files -= 1
                full = os.path.join(directory, name)
                (serving if _serves(full, name, budget) else runnable).append(path)
        except MemoryError:
            raise
        except Exception:
            logger.warning(
                "agent scan: the folder's code files could not be listed", exc_info=True
            )
    held = (
        tuple(sorted(serving, key=_shallow_first)),
        tuple(sorted(runnable, key=_shallow_first)),
    )
    budget.folders[folder] = held
    return held


def entry_options(
    source: Path,
    folder: str,
    entry: str,
    *,
    picked: str,
    started: str | None,
    budget: Budget,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[tuple[str, EntryReason], ...]:
    options: dict[str, EntryReason] = {
        entry: "start_command" if entry == started else "picked"
    }
    options.setdefault(picked, "picked")
    if started:
        options.setdefault(started, "start_command")
    serving, runnable = _folder_files(
        os.fspath(source), folder, budget, deadline, clock
    )
    for path in serving:
        options.setdefault(path, "serves")
    for path in runnable:
        options.setdefault(path, "runnable")
    return tuple(options.items())[:ENTRY_OPTIONS_KEPT]
