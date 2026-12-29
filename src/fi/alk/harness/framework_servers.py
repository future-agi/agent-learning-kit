"""The framework servers a source may start, recognised so the bundle reaches them the way each serves its agents:
Google ADK's `adk web` / `adk api_server` / `uvicorn` serving `get_fast_api_app(...)`, and LangGraph's `langgraph dev`.

This module is the harness's one framework launch adapter. Each framework's own server command, options and app layout
are known here and nowhere else in the bundle author, which only asks this module whether a command is one of them.
"""

from __future__ import annotations

import ast
import functools
import json
import os
import re
from pathlib import Path
from collections.abc import Callable, Sequence
from typing import Any

from .contract import Runtime



def _ignored_parts() -> set[str]:
    from .bundle_author_v2 import _IGNORED_ARTIFACT_PARTS

    return _IGNORED_ARTIFACT_PARTS


_ADK_SERVER_SUBCOMMANDS = frozenset({"web", "api_server"})
_ADK_NON_CHAT_SUBCOMMANDS = frozenset({"run", "eval"})
_ADK_CLI_SUBCOMMANDS = _ADK_SERVER_SUBCOMMANDS | _ADK_NON_CHAT_SUBCOMMANDS
_PYTHON_VALUE_OPTIONS = frozenset({"-W", "-X", "-Q", "--check-hash-based-pycs"})
_ADK_EVIDENCE_RE = re.compile(r"(?<![\w-])google[-.]adk(?![\w-])")


def _adk_subcommand(command: list[str]) -> tuple[str, list[str]] | None:
    """Return ``(subcommand, arguments)`` for a Google ADK CLI invocation (``web``, ``api_server``,
    ``run``, or ``eval``), or None for any other argv."""
    # shortcut: unparsed `sh -c "..."` strings are not shell-tokenized here; runtime repair
    # forbids shell launchers, while save/author paths inspect argv tokens directly.
    normalized = [str(item).strip() for item in command if str(item).strip()]
    for index in range(len(normalized) - 1):
        token = normalized[index]
        # `adk` on PATH or by path (`.venv/bin/adk`), or the module (`python -m google.adk.cli`
        # / `python -mgoogle.adk.cli`).
        is_adk_cli = (
            Path(token).name == "adk"
            or token == "-mgoogle.adk.cli"
            or (token == "google.adk.cli" and index > 0 and normalized[index - 1] == "-m")
        )
        if is_adk_cli and normalized[index + 1] in _ADK_CLI_SUBCOMMANDS:
            return normalized[index + 1], normalized[index + 2 :]
    return None


def _adk_server_arguments(command: list[str]) -> list[str] | None:
    """The arguments after ``adk web`` or ``adk api_server`` (one HTTP API; ``web`` adds the dev UI), or None for any
    other argv."""
    match = _adk_subcommand(command)
    if match is None or match[0] not in _ADK_SERVER_SUBCOMMANDS:
        return None
    return match[1]


def _direct_adk_server_arguments(command: list[str]) -> list[str] | None:
    """Arguments after ``web`` / ``api_server`` only when ``command`` itself launches the Google ADK
    CLI directly (``adk <server>`` or ``python [opts] -m google.adk.cli <server>``), never matching
    trailing arguments passed to another program."""
    normalized = [str(item).strip() for item in command if str(item).strip()]
    if len(normalized) < 2:
        return None
    head_name = Path(normalized[0]).name.casefold()
    if head_name == "adk":
        if normalized[1] in _ADK_SERVER_SUBCOMMANDS:
            return normalized[2:]
        return None
    if head_name.startswith("python"):
        index = 1
        while index < len(normalized):
            token = normalized[index]
            if token == "-m":
                if (
                    index + 2 < len(normalized)
                    and normalized[index + 1] == "google.adk.cli"
                    and normalized[index + 2] in _ADK_SERVER_SUBCOMMANDS
                ):
                    return normalized[index + 3 :]
                return None
            if token == "-mgoogle.adk.cli":
                if index + 1 < len(normalized) and normalized[index + 1] in _ADK_SERVER_SUBCOMMANDS:
                    return normalized[index + 2 :]
                return None
            if token in _PYTHON_VALUE_OPTIONS:
                index += 2
            elif token.startswith(("-W", "-X", "-Q")):
                index += 1
            elif not token.startswith("-") or token in {"-", "--"} or token.startswith("-c"):
                return None
            elif not token.startswith("--") and "c" in token[1:]:
                return None
            else:
                index += 1
    return None


def adk_cli_chat_problem(command: list[str]) -> str | None:
    """Return a clear error when ``command`` uses an interactive/eval Google ADK CLI subcommand
    (``adk run`` / ``adk eval``) as a chat runtime, steering to ``adk api_server`` or ``adk web``."""
    match = _adk_subcommand(command)
    if match is None or match[0] not in _ADK_NON_CHAT_SUBCOMMANDS:
        return None
    subcommand = match[0]
    reason = (
        "it is an interactive CLI that aborts on stdin EOF"
        if subcommand == "run"
        else "it is a batch evaluation CLI that exits instead of serving chat requests"
    )
    return (
        f"adk-interactive-cli-unsupported: 'adk {subcommand}' is not a chat server ({reason}). "
        "Use 'adk api_server' or 'adk web' "
        "(with runtime.interface omitted or kind='http') so ALK can serve the Google ADK HTTP API."
    )


def adk_server_evidenced(
    root: Path,
    command: list[str],
    workdir: str,
    evidence_text: str,
) -> bool:
    """Return whether ``command`` directly launches a Google ADK server (``adk web`` /
    ``adk api_server`` or ``python -m google.adk.cli web|api_server``) backed by an ADK app in
    ``root`` and explicit ``google-adk`` / ``google.adk`` source evidence."""
    if _direct_adk_server_arguments(command) is None:
        return False
    if _adk_app_name(root, workdir, command) is None:
        return False
    return bool(_ADK_EVIDENCE_RE.search(evidence_text))


# A copy of ADK's server options that take no value, for when ``google.adk.cli`` cannot be imported.
_ADK_SERVER_FLAGS = frozenset(
    {
        "-v",
        "--verbose",
        "--trace_to_cloud",
        "--otel_to_cloud",
        "--reload",
        "--no-reload",
        "--a2a",
        "--reload_agents",
        "--use_local_storage",
        "--no_use_local_storage",
        "--auto_create_session",
        "--express_mode",
        "--with_ui",
    }
)


def _both_separators(options) -> frozenset[str]:
    """Each option also under the other spelling of its separator."""
    return frozenset(
        spelling
        for option in options
        for spelling in (option, "--" + option[2:].replace("-", "_"), "--" + option[2:].replace("_", "-"))
    )


# A copy of ADK's server options that take a value.
_ADK_SERVER_VALUE_OPTIONS = _both_separators(
    (
        "--allow_origins",
        "--artifact_service_uri",
        "--artifact_storage_uri",
        "--default_llm_model",
        "--disable_features",
        "--enable_features",
        "--eval_storage_uri",
        "--extra_plugins",
        "--gemini_enterprise_app_name",
        "--host",
        "--log_level",
        "--logo-image-url",
        "--logo-text",
        "--memory_service_uri",
        "--port",
        "--session_db_url",
        "--session_service_uri",
        "--trigger_sources",
        "--url_prefix",
    )
)

# An option neither table knows, so which token is the agents directory cannot be told.
_UNKNOWN_ADK_OPTION = object()


@functools.cache
def _adk_server_options() -> tuple[frozenset[str], frozenset[str]]:
    """ADK's ``web`` and ``api_server`` options as (flags, options taking a value): the copies above, with what the
    installed ADK's own CLI declares when it can be imported."""
    try:
        from google.adk.cli.cli_tools_click import main

        params = [param for name in ("web", "api_server") for param in main.commands[name].params]
    except Exception:
        return _ADK_SERVER_FLAGS, _ADK_SERVER_VALUE_OPTIONS
    flags: set[str] = set()
    values: set[str] = set()
    for param in params:
        names = [name for name in (*param.opts, *param.secondary_opts) if name.startswith("-")]
        (flags if getattr(param, "is_flag", False) or getattr(param, "count", False) else values).update(names)
    return _ADK_SERVER_FLAGS | flags, _ADK_SERVER_VALUE_OPTIONS | _both_separators(values)


def _adk_agents_dir_argument(arguments: list[str]) -> str | object | None:
    """The positional ``AGENTS_DIR`` among ``adk web`` / ``adk api_server`` arguments, if any;
    ``_UNKNOWN_ADK_OPTION`` when an option before it is not one ADK is known to take."""

    flags, value_options = _adk_server_options()
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--":
            return arguments[index + 1] if index + 1 < len(arguments) else None
        if token.startswith("-"):
            name = token.split("=", 1)[0]
            if name in flags or (name in value_options and "=" in token):
                index += 1
            elif name in value_options:
                index += 2
            else:
                return _UNKNOWN_ADK_OPTION
            continue
        return token
    return None


def _is_adk_web_command(command: list[str]) -> bool:
    """Return whether argv starts Google ADK's source-owned HTTP server."""

    return _adk_server_arguments(command) is not None


def _command_port(command: list[str], *, default: int) -> int:
    """Read a conventional ``--port`` option without interpreting arbitrary shell text."""

    for index, token in enumerate(command):
        if token == "--port" and index + 1 < len(command):
            try:
                port = int(command[index + 1])
            except (TypeError, ValueError):
                return default
            return port if 1 <= port <= 65535 else default
        if token.startswith("--port="):
            try:
                port = int(token.partition("=")[2])
            except ValueError:
                return default
            return port if 1 <= port <= 65535 else default
    return default


def _adk_app_in(root: Path, agents_dir: Path) -> str | None:
    """The one ADK app ``agents_dir`` holds inside ``root``, by ADK's own loading rules;
    None when ``agents_dir`` is outside ``root``, missing, or does not hold exactly one app."""
    resolved_root = root.resolve()
    resolved = agents_dir.resolve()
    if not resolved.is_relative_to(resolved_root) or not resolved.is_dir():
        return None
    # ADK treats a directory as one app when it holds agent.py or root_agent.yaml.
    if _is_adk_app_directory(resolved, package=False):
        # The checkout root is renamed at run time, so its name here is not the app's.
        if resolved == resolved_root or not _ADK_APP_NAME.fullmatch(resolved.name):
            return None
        return resolved.name
    candidates = sorted(
        path.name
        for path in resolved.iterdir()
        if path.is_dir()
        and path.name not in _ignored_parts()
        and _ADK_APP_NAME.fullmatch(path.name)
        and _is_adk_app_directory(path, package=True)
    )
    return candidates[0] if len(candidates) == 1 else None


def _adk_app_name(
    root: Path, configured_workdir: str, command: list[str] | None = None
) -> str | None:
    """The one ADK app ``adk web`` or ``adk api_server`` serves from the agents directory its argv names
    (default: its working directory), by ADK's own loading rules; None when there is not exactly one.
    """

    configured = configured_workdir.strip()
    workdir = (
        (root / configured).resolve()
        if configured not in {"", ".", "/"}
        else root.resolve()
    )
    if not workdir.is_relative_to(root.resolve()) or not workdir.is_dir():
        return None
    agents_arg = _adk_agents_dir_argument(_adk_server_arguments(command or []) or [])
    if agents_arg is _UNKNOWN_ADK_OPTION:
        return None
    if isinstance(agents_arg, str):
        agents_dir = (workdir / agents_arg).resolve()
        # A named directory ADK cannot serve from this checkout is no app to guess from.
        if not agents_dir.is_relative_to(root.resolve()) or not agents_dir.is_dir():
            return None
        workdir = agents_dir
    return _adk_app_in(root, workdir)


_UVICORN_TARGET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")
_UVICORN_VALUE_OPTIONS = frozenset(
    {
        "--app-dir",
        "--backlog",
        "--env-file",
        "--fd",
        "--forwarded-allow-ips",
        "--h11-max-incomplete-event-size",
        "--header",
        "--host",
        "--http",
        "--interface",
        "--lifespan",
        "--limit-concurrency",
        "--limit-max-requests",
        "--log-config",
        "--log-level",
        "--loop",
        "--port",
        "--reload-delay",
        "--reload-dir",
        "--reload-exclude",
        "--reload-include",
        "--root-path",
        "--ssl-ca-certs",
        "--ssl-cert-reqs",
        "--ssl-certfile",
        "--ssl-ciphers",
        "--ssl-keyfile",
        "--ssl-keyfile-password",
        "--ssl-version",
        "--timeout-graceful-shutdown",
        "--timeout-keep-alive",
        "--uds",
        "--workers",
        "--ws",
        "--ws-max-queue",
        "--ws-max-size",
        "--ws-per-message-deflate",
        "--ws-ping-interval",
        "--ws-ping-timeout",
    }
)
_NOT_ADK = object()


def _uvicorn_target(command: list[str]) -> tuple[str, str, str] | None:
    """``(module, attr, app_dir)`` for a ``uvicorn`` launch, or None for any other command or ``--factory``."""
    normalized = [str(item).strip() for item in command]
    start: int | None = None
    for index, token in enumerate(normalized):
        if Path(token).name == "uvicorn" or (
            token == "uvicorn" and index > 0 and normalized[index - 1] == "-m"
        ):
            start = index + 1
            break
    if start is None:
        return None
    rest = normalized[start:]
    if "--factory" in rest:
        return None
    app_dir = "."
    target: tuple[str, str] | None = None
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            index += 1
            if index < len(rest) and target is None and _UVICORN_TARGET_RE.fullmatch(rest[index]):
                module, attr = rest[index].split(":", 1)
                target = (module, attr)
            break
        if token.startswith("--app-dir="):
            app_dir = token.partition("=")[2] or "."
            index += 1
            continue
        if token == "--app-dir":
            if index + 1 < len(rest):
                app_dir = rest[index + 1] or "."
                index += 2
                continue
            break
        if token in _UVICORN_VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        if target is None and _UVICORN_TARGET_RE.fullmatch(token):
            module, attr = token.split(":", 1)
            target = (module, attr)
        index += 1
    if target is None:
        return None
    return target[0], target[1], app_dir


def _dotted_name(node: ast.expr) -> str | None:
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def _as_path(value: Path | str, workdir: Path) -> Path:
    if isinstance(value, Path):
        return value
    candidate = Path(value)
    return candidate if candidate.is_absolute() else workdir / candidate


def _eval_path_expr(
    expr: ast.expr,
    bindings: dict[str, ast.expr | None],
    module_file: Path,
    workdir: Path,
    *,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
) -> Path | str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.Name):
        if expr.id == "__file__":
            return module_file
        if depth >= 5 or expr.id in seen:
            return None
        bound = bindings.get(expr.id)
        if not isinstance(bound, ast.expr):
            return None
        return _eval_path_expr(
            bound,
            bindings,
            module_file,
            workdir,
            depth=depth + 1,
            seen=seen | {expr.id},
        )
    if isinstance(expr, ast.Attribute) and expr.attr == "parent":
        inner = _eval_path_expr(expr.value, bindings, module_file, workdir, depth=depth, seen=seen)
        if inner is None:
            return None
        return _as_path(inner, workdir).parent
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
        left = _eval_path_expr(expr.left, bindings, module_file, workdir, depth=depth, seen=seen)
        right = _eval_path_expr(expr.right, bindings, module_file, workdir, depth=depth, seen=seen)
        if left is None or right is None:
            return None
        return _as_path(left, workdir) / str(right)
    if isinstance(expr, ast.Call):
        dotted = _dotted_name(expr.func)
        if dotted == "os.path.dirname" and len(expr.args) == 1 and not expr.keywords:
            inner = _eval_path_expr(expr.args[0], bindings, module_file, workdir, depth=depth, seen=seen)
            if inner is None:
                return None
            return _as_path(inner, workdir).parent
        if dotted in {
            "os.path.abspath",
            "os.path.realpath",
            "os.path.normpath",
            "str",
        } and len(expr.args) == 1 and not expr.keywords:
            return _eval_path_expr(expr.args[0], bindings, module_file, workdir, depth=depth, seen=seen)
        if isinstance(expr.func, ast.Attribute) and expr.func.attr in {"resolve", "absolute"} and not expr.args and not expr.keywords:
            return _eval_path_expr(expr.func.value, bindings, module_file, workdir, depth=depth, seen=seen)
        if dotted in {"os.path.join", "Path", "pathlib.Path"} and expr.args and not expr.keywords:
            evaluated = [
                _eval_path_expr(arg, bindings, module_file, workdir, depth=depth, seen=seen)
                for arg in expr.args
            ]
            if any(part is None for part in evaluated):
                return None
            first = evaluated[0]
            assert first is not None
            current = _as_path(first, workdir)
            for part in evaluated[1:]:
                assert part is not None
                current = current / str(part)
            return current
        if dotted in {"os.getenv", "os.environ.get"}:
            # shortcut: assumes the contract does not set the named environment variable
            default_expr: ast.expr | None = None
            if len(expr.args) >= 2:
                default_expr = expr.args[1]
            else:
                for kw in expr.keywords:
                    if kw.arg == "default":
                        default_expr = kw.value
                        break
            if default_expr is None:
                return None
            return _eval_path_expr(default_expr, bindings, module_file, workdir, depth=depth, seen=seen)
    return None


def _fast_api_agents_dir(module_file: Path, workdir: Path, attr: str) -> Path | None | object:
    """Resolve ``agents_dir`` when ``module_file`` binds ``attr`` directly to
    ``google.adk.cli.fast_api.get_fast_api_app(...)``; ``_NOT_ADK`` when it is not an ADK app,
    ``None`` when it is ADK but ``agents_dir`` cannot be resolved statically (or ``url_prefix`` moves routes)."""
    try:
        tree = ast.parse(module_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return _NOT_ADK

    func_names: set[str] = set()
    mod_names: set[str] = set()
    bindings: dict[str, ast.expr | None] = {}

    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                local = alias.asname or alias.name
                bindings[local] = None
                if node.module == "google.adk.cli.fast_api" and alias.name == "get_fast_api_app":
                    func_names.add(local)
                elif node.module == "google.adk.cli" and alias.name == "fast_api":
                    mod_names.add(local)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                bindings[local] = None
                if alias.name == "google.adk.cli.fast_api":
                    mod_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                bindings[node.target.id] = node.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings[node.name] = None

    bound = bindings.get(attr)
    if not isinstance(bound, ast.Call):
        return _NOT_ADK
    callee = _dotted_name(bound.func)
    is_adk_call = callee in func_names or any(
        callee == f"{mod}.get_fast_api_app" for mod in mod_names
    )
    if not is_adk_call:
        return _NOT_ADK

    agents_expr: ast.expr | None = bound.args[0] if bound.args else None
    for kw in bound.keywords:
        if kw.arg is None:
            # **kwargs could carry url_prefix or override agents_dir dynamically.
            return None
        if kw.arg == "url_prefix":
            if not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                return None
        elif kw.arg == "agents_dir":
            agents_expr = kw.value
    if agents_expr is None:
        return None
    evaluated = _eval_path_expr(agents_expr, bindings, module_file, workdir)
    if evaluated is None:
        return None
    return _as_path(evaluated, workdir)


def _adk_server_app(root: Path, runtime: dict[str, Any]) -> str | None:
    """``None`` when ``runtime`` is not an ADK server; ``""`` when it is ADK with no resolvable
    single app; otherwise the resolved ADK app name."""
    command = [str(item) for item in (runtime.get("command") or [])]
    configured_workdir = str(runtime.get("workdir") or "")
    if _is_adk_web_command(command):
        return _adk_app_name(root, configured_workdir, command) or ""
    target = _uvicorn_target(command)
    if target is None:
        return None
    module, attr, app_dir = target
    resolved_root = root.resolve()
    configured = configured_workdir.strip()
    workdir = (
        (root / configured).resolve()
        if configured not in {"", ".", "/"}
        else resolved_root
    )
    if not workdir.is_relative_to(resolved_root) or not workdir.is_dir():
        return None
    base = (workdir / app_dir).resolve()
    if not base.is_relative_to(resolved_root) or not base.is_dir():
        return None
    rel = Path(*module.split("."))
    candidates = [
        (base / rel).with_suffix(".py"),
        base / rel / "__init__.py",
    ]
    module_file: Path | None = None
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_relative_to(resolved_root) and resolved.is_file():
            module_file = resolved
            break
    if module_file is None:
        return None
    agents_dir = _fast_api_agents_dir(module_file, workdir, attr)
    if agents_dir is _NOT_ADK:
        return None
    if not isinstance(agents_dir, Path):
        return ""
    return _adk_app_in(root, agents_dir) or ""


def framework_server_command(command: list[str]) -> bool:
    """Cheap command-only check for commands that may be a framework server handled by this module."""
    return (
        _is_adk_web_command(command)
        or _is_langgraph_server_command(command)
        or _uvicorn_target(command) is not None
    )


# ADK loads only apps whose name is a Python identifier made of these characters.
_ADK_APP_NAME = re.compile(r"[A-Za-z0-9_]+")


def _is_adk_app_directory(path: Path, *, package: bool) -> bool:
    """Whether ADK loads an app from ``path``: ``agent.py``, ``root_agent.yaml`` or, for a
    sub-app, a package whose ``__init__.py`` binds ``root_agent``."""

    if (path / "agent.py").is_file() or (path / "root_agent.yaml").is_file():
        return True
    init = path / "__init__.py"
    if not package or not init.is_file():
        return False
    try:
        tree = ast.parse(init.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return False
    return _ADK_ROOT_AGENT in _module_bindings(tree)


# The name ADK's loader looks up on an app package.
_ADK_ROOT_AGENT = "root_agent"


def _module_bindings(tree: ast.Module) -> set[str]:
    """The names a module's top-level statements assign or import."""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


def _adk_web_interface(root: Path, runtime: dict[str, Any]) -> dict[str, Any] | None:
    """Compile ADK's documented web API into the generic JSON HTTP interface."""

    command = [str(item) for item in (runtime.get("command") or [])]
    app_name = _adk_server_app(root, runtime)
    if not app_name:
        return None
    return _adk_interface_for(command, app_name)


def _adk_interface_for(command: list[str], app_name: str) -> dict[str, Any]:
    port = _command_port(command, default=8000)
    return {
        "kind": "http",
        "protocol": "json_template",
        "port": port,
        "path": "/run_sse",
        "health_path": "/docs",
        "include_tools": False,
        "setup_requests": [
            {
                "method": "POST",
                "path": f"/apps/{app_name}/users/{{{{thread_id}}}}/sessions",
                "body_template": {},
                "accepted_statuses": [200],
                "capture": {"session_id": "id"},
            }
        ],
        "request_template": {
            "user_id": "{{thread_id}}",
            "app_name": app_name,
            "streaming": True,
            "session_id": "{{session_id}}",
            "new_message": {
                "role": "user",
                "parts": [{"text": "{{new_message_content}}"}],
            },
        },
        "response_path": "content.parts.text",
    }


_LANGGRAPHJS_PACKAGE = "@langchain/langgraph-cli"
_LANGGRAPHJS_CLI_NAMES = frozenset({"langgraphjs"})
_LANGGRAPH_CLI_NAMES = frozenset({"langgraph", "langgraphjs"})
_PNPM_REGISTRY_HOST_RE = re.compile(
    r"^(?:localhost|[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+)(?:[:+]\d+)?$"
)

NODE_CALLABLE_UNSUPPORTED_GUIDANCE = (
    "Node.js/JavaScript/TypeScript agents do not support interface.kind='callable' "
    "(callable adapters are Python-only). Declare runtime.interface.kind='http' "
    "(for an HTTP server or installed local langgraphjs dev), 'command' "
    "(for a noninteractive CLI), or 'mcp' (for a stdio MCP server)."
)
NODE_CALLABLE_REFUSAL = (
    f"runtime_node_http_interface_required: {NODE_CALLABLE_UNSUPPORTED_GUIDANCE}"
)


def _is_langgraphjs_package_spec(token: str) -> bool:
    """Return whether ``token`` names ``@langchain/langgraph-cli`` (with optional ``@version``)."""
    return token.split("@")[:2] == ["", "langchain/langgraph-cli"]


def _matches_langgraph_dev_command(
    command: list[str], cli_names: frozenset[str]
) -> bool:
    """Return whether ``command`` invokes a LangGraph ``dev`` server matching ``cli_names`` or
    the ``@langchain/langgraph-cli[@version]`` npm package spec."""
    normalized = [str(item).strip() for item in command]
    for token, following in zip(normalized, normalized[1:]):
        if following != "dev":
            continue
        if Path(token).name in cli_names or _is_langgraphjs_package_spec(token):
            return True
    return False


def _is_langgraphjs_server_command(command: list[str]) -> bool:
    """Return whether argv starts the LangGraph.js ``dev`` server."""
    return _matches_langgraph_dev_command(command, _LANGGRAPHJS_CLI_NAMES)


def _uses_langgraphjs_package_runner(command: list[str]) -> bool:
    """Whether a native Node LangGraph.js ``dev`` argv relies on runtime package downloads
    (``npx @...`` / ``npx -...`` / ``pnpm|yarn dlx`` / ``pnpx``)."""
    normalized = [str(item).strip() for item in command if str(item).strip()]
    if not normalized:
        return False
    head = Path(normalized[0]).name.casefold()
    if head == "pnpx":
        return True
    if head == "npx" and len(normalized) >= 2 and normalized[1].startswith("-"):
        return True
    if head in {"pnpm", "yarn"} and len(normalized) >= 2 and normalized[1].casefold() == "dlx":
        return True
    return any(_is_langgraphjs_package_spec(token) for token in normalized)


def _explicit_langgraphjs_bin_folders(
    resolved_root: Path, workdir: Path, command: list[str]
) -> tuple[bool, list[Path]]:
    """Inspect explicit path-qualified ``langgraphjs`` tokens in ``command``.

    Returns ``(exists_on_disk, extra_package_folders)``.
    """
    extra_folders: list[Path] = []
    for raw in command:
        token = str(raw).strip()
        if not token or Path(token).name != "langgraphjs":
            continue
        if "/" not in token and "\\" not in token:
            continue
        try:
            candidate = (workdir / token).resolve()
        except (OSError, RuntimeError):
            continue
        if not candidate.is_relative_to(resolved_root):
            continue
        try:
            if candidate.exists():
                return True, extra_folders
        except OSError:
            pass
        # For ``.../node_modules/.bin/langgraphjs``, include the owning package folder.
        parts = candidate.parts
        if len(parts) >= 3 and parts[-2] == ".bin" and parts[-3] == "node_modules":
            pkg_folder = candidate.parent.parent.parent
            if pkg_folder.is_relative_to(resolved_root) and pkg_folder.is_dir():
                extra_folders.append(pkg_folder)
    return False, extra_folders


def _pnpm_package_name_from_key(key: str) -> str:
    """Extract the package name from a pnpm lockfile v5, v6, or v9 package/snapshot key."""
    from .node_native_addons import _package_name_and_version_from_pnpm_key

    cleaned = key.strip()
    if "(" in cleaned:
        cleaned = cleaned.split("(", 1)[0]
    if not cleaned.startswith(("/", "@")) and "/" in cleaned and "://" not in cleaned:
        head, tail = cleaned.split("/", 1)
        if _PNPM_REGISTRY_HOST_RE.match(head) and (
            (tail.startswith("@") and "/" in tail)
            or (
                not tail.startswith("/")
                and ("/" in tail or ("@" in tail and not tail[0].isdigit()))
            )
        ):
            cleaned = tail
    pkg, _ = _package_name_and_version_from_pnpm_key(cleaned)
    if pkg.startswith("@"):
        parts = pkg.split("/")
        if len(parts) > 2:
            return f"{parts[0]}/{parts[1]}"
        return pkg
    if "/" in pkg:
        return pkg.split("/", 1)[0]
    return pkg


def _lockfile_contains_package(
    lock_name: str, text: str, package: str
) -> bool | None:
    """Return whether ``package`` appears as an actual package key/entry in ``lock_name``.

    Returns ``None`` when the lockfile cannot be parsed cleanly.
    """
    from .node_native_addons import (
        _YAML_LOADER,
        _YARN_RESOLUTION_RE,
        _package_name_from_npm_path,
        _parse_npm_alias_spec,
        _split_pkg_and_spec,
    )

    if lock_name in {"package-lock.json", "npm-shrinkwrap.json"}:
        try:
            doc = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if not isinstance(doc, dict):
            return None
        packages = doc.get("packages")
        if isinstance(packages, dict):
            for pkg_key, entry in packages.items():
                if not pkg_key:
                    continue
                name = _package_name_from_npm_path(
                    str(pkg_key), entry if isinstance(entry, dict) else {}
                )
                if name == package:
                    return True
        deps_root = doc.get("dependencies")
        if isinstance(deps_root, dict):
            stack: list[dict[str, Any]] = [deps_root]
            seen_ids: set[int] = set()
            while stack:
                deps = stack.pop()
                if id(deps) in seen_ids:
                    continue
                seen_ids.add(id(deps))
                for dep_name, entry in deps.items():
                    if str(dep_name).strip() == package:
                        return True
                    if isinstance(entry, dict):
                        raw_ver = entry.get("version")
                        if isinstance(raw_ver, str):
                            alias = _parse_npm_alias_spec(raw_ver.strip())
                            if alias is not None and alias[0] == package:
                                return True
                        nested = entry.get("dependencies")
                        if isinstance(nested, dict):
                            stack.append(nested)
        return False

    if lock_name == "pnpm-lock.yaml":
        import yaml

        try:
            docs = list(yaml.load_all(text, Loader=_YAML_LOADER))
        except (yaml.YAMLError, RecursionError, ValueError):
            return None
        parsed_any = False
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            parsed_any = True
            for section in ("packages", "snapshots"):
                mapping = doc.get(section)
                if not isinstance(mapping, dict):
                    continue
                for raw_key, entry in mapping.items():
                    key_str = str(raw_key).strip()
                    if _pnpm_package_name_from_key(key_str) == package:
                        return True
                    if isinstance(entry, dict):
                        entry_name = entry.get("name")
                        if isinstance(entry_name, str) and entry_name.strip() == package:
                            return True
            dep_owners: list[dict[str, Any]] = [doc]
            importers = doc.get("importers")
            if isinstance(importers, dict):
                dep_owners.extend(
                    value for value in importers.values() if isinstance(value, dict)
                )
            for owner in dep_owners:
                for dep_section in (
                    "dependencies",
                    "devDependencies",
                    "optionalDependencies",
                ):
                    deps = owner.get(dep_section)
                    if not isinstance(deps, dict):
                        continue
                    for dep_name, raw_val in deps.items():
                        if str(dep_name).strip() == package:
                            return True
                        ver = (
                            raw_val.get("version")
                            if isinstance(raw_val, dict)
                            else raw_val
                        )
                        if isinstance(ver, str):
                            ver_str = ver.strip()
                            alias = _parse_npm_alias_spec(ver_str)
                            if alias is not None and alias[0] == package:
                                return True
                            if _pnpm_package_name_from_key(ver_str) == package:
                                return True
        return False if parsed_any else None

    if lock_name == "yarn.lock":
        for raw_line in text.splitlines():
            if not raw_line or raw_line.lstrip().startswith("#"):
                continue
            if raw_line[0] not in (" ", "\t"):
                stripped_header = raw_line.rstrip()
                if not stripped_header.endswith(":"):
                    continue
                header_body = stripped_header[:-1].strip()
                if header_body == "__metadata":
                    continue
                if (
                    len(header_body) >= 2
                    and header_body[0] == header_body[-1]
                    and header_body[0] in {'"', "'"}
                ):
                    header_body = header_body[1:-1]
                for segment in header_body.split(","):
                    parsed = _split_pkg_and_spec(segment)
                    if parsed is None:
                        continue
                    pkg, raw_spec = parsed
                    if pkg == package:
                        return True
                    alias = _parse_npm_alias_spec(raw_spec)
                    if alias is not None and alias[0] == package:
                        return True
            else:
                res_match = _YARN_RESOLUTION_RE.match(raw_line.strip())
                if res_match:
                    res_parsed = _split_pkg_and_spec(res_match.group(1))
                    if res_parsed is not None:
                        if res_parsed[0] == package:
                            return True
                        res_alias = _parse_npm_alias_spec(res_parsed[1])
                        if res_alias is not None and res_alias[0] == package:
                            return True
        return False

    return None


def _manifest_declares_langgraphjs(manifest: dict[str, Any]) -> tuple[bool, bool]:
    """Return ``(has_cli, has_any_deps_or_workspaces)`` for one parsed ``package.json``."""
    from .node_native_addons import _parse_npm_alias_spec

    has_any_deps = False
    for section in (
        "dependencies",
        "devDependencies",
        "optionalDependencies",
        "peerDependencies",
    ):
        deps = manifest.get(section)
        if isinstance(deps, dict) and deps:
            has_any_deps = True
            if _LANGGRAPHJS_PACKAGE in deps:
                return True, True
            for raw_spec in deps.values():
                if isinstance(raw_spec, str):
                    alias = _parse_npm_alias_spec(raw_spec.strip())
                    if alias is not None and alias[0] == _LANGGRAPHJS_PACKAGE:
                        return True, True
    if manifest.get("workspaces"):
        has_any_deps = True
    bins = manifest.get("bin")
    if (isinstance(bins, dict) and "langgraphjs" in bins) or (
        isinstance(bins, str) and manifest.get("name") == "langgraphjs"
    ):
        return True, has_any_deps
    return False, has_any_deps


def _has_oversized_or_unsafe_manifest(
    resolved_root: Path, folder: Path, max_bytes: int
) -> bool:
    for cur in (folder, *folder.parents):
        if not cur.is_relative_to(resolved_root):
            break
        pkg_path = cur / "package.json"
        try:
            if not (pkg_path.exists() or pkg_path.is_symlink()):
                continue
            if pkg_path.is_symlink():
                return True
            pkg_real = pkg_path.resolve()
            if not pkg_real.is_relative_to(resolved_root) or not pkg_real.is_file():
                return True
            if pkg_real.stat().st_size > max_bytes:
                return True
        except (OSError, RuntimeError):
            return True
    return False


def _has_langgraphjs_cli_installed(
    resolved_root: Path, search_roots: list[Path]
) -> bool | None:
    """Whether ``@langchain/langgraph-cli`` (or ``node_modules/.bin/langgraphjs``) is declared
    or present in the owning package/workspace resolved via ``_node_workspace_root``.

    Returns ``None`` whenever absence cannot be proven (no ``package.json``, unreadable/unsafe
    manifest or unsupported layout, Bun lockfiles, oversized/unreadable Node lockfiles, or an
    unlocked ``npm`` package with dependencies/workspaces that may install
    ``@langchain/langgraph-cli`` transitively).
    """
    from .bundle_author_v2 import (
        _LARGEST_RUNTIME_MANIFEST,
        _NODE_ALL_LOCKS,
        BundleAuthorError,
        _node_manifest,
        _node_workspace_root,
    )
    from .node_native_addons import _read_bounded_text

    saw_manifest = False
    indeterminate = False
    seen_roots: set[Path] = set()
    unique_roots: list[Path] = []
    for start in search_roots:
        if start.is_relative_to(resolved_root) and start not in seen_roots:
            seen_roots.add(start)
            unique_roots.append(start)

    for folder in unique_roots:
        try:
            if (folder / "node_modules" / ".bin" / "langgraphjs").exists():
                return True
        except OSError:
            pass

        pkg_path = folder / "package.json"
        try:
            if not (pkg_path.exists() or pkg_path.is_symlink()):
                continue
        except OSError:
            indeterminate = True
            continue

        if _has_oversized_or_unsafe_manifest(
            resolved_root, folder, _LARGEST_RUNTIME_MANIFEST
        ):
            indeterminate = True
            continue

        try:
            member_manifest = _node_manifest(pkg_path)
            ws_root, ws_manifest, _, is_workspace = _node_workspace_root(
                resolved_root, folder, member_manifest
            )
        except (BundleAuthorError, OSError, RuntimeError):
            indeterminate = True
            continue

        saw_manifest = True
        if ws_root != folder:
            try:
                if (ws_root / "node_modules" / ".bin" / "langgraphjs").exists():
                    return True
            except OSError:
                pass

        manifests = [member_manifest]
        if ws_root != folder:
            manifests.append(ws_manifest)

        has_any_deps = is_workspace
        for manifest in manifests:
            has_cli, manifest_has_deps = _manifest_declares_langgraphjs(manifest)
            if has_cli:
                return True
            if manifest_has_deps:
                has_any_deps = True

        saw_readable_lock = False
        saw_bun_lock = False
        unreadable_lock = False
        for lock_name in _NODE_ALL_LOCKS:
            lock_path = ws_root / lock_name
            try:
                if not (lock_path.exists() or lock_path.is_symlink()):
                    continue
            except OSError:
                unreadable_lock = True
                continue
            if lock_name.startswith("bun."):
                try:
                    if lock_path.is_file():
                        saw_bun_lock = True
                except OSError:
                    unreadable_lock = True
                continue
            text = _read_bounded_text(lock_path, resolved_root)
            if text is None:
                unreadable_lock = True
                continue
            matched = _lockfile_contains_package(lock_name, text, _LANGGRAPHJS_PACKAGE)
            if matched is True:
                return True
            if matched is None:
                unreadable_lock = True
            else:
                saw_readable_lock = True

        if saw_bun_lock or unreadable_lock or (has_any_deps and not saw_readable_lock):
            indeterminate = True

    if not saw_manifest or indeterminate:
        return None
    return False


def langgraphjs_cli_command_problem(
    root: Path, runtime: dict[str, Any]
) -> str | None:
    """Return a refusal when a native Node LangGraph.js ``dev`` command relies on online
    package downloads (``npx @langchain/langgraph-cli`` / ``dlx``) or invokes ``langgraphjs dev``
    in a locked Node project that does not declare or install ``@langchain/langgraph-cli``.

    Leaves Bun, Compose/Dockerfile execution, unlocked npm packages with transitive dependencies,
    and existing/nested local binaries untouched so existing ``dev`` behavior is preserved.
    """
    command = [str(item) for item in (runtime.get("command") or [])]
    if not command or not _is_langgraphjs_server_command(command):
        return None
    language = str(runtime.get("language") or "").strip().lower()
    head = Path(command[0].strip()).name.casefold() if command[0].strip() else ""
    if language == "bun" or head in {"bun", "bunx"}:
        return None
    execution = str(runtime.get("execution") or "auto").strip().lower()
    if (
        execution == "compose"
        or str(runtime.get("compose_file") or "").strip()
        or str(runtime.get("service") or "").strip()
        or str(runtime.get("dockerfile") or "").strip()
    ):
        return None
    resolved_root = root.resolve()
    workdir = _workdir(root, runtime).resolve()
    if not workdir.is_relative_to(resolved_root) or not workdir.is_dir():
        return None
    if execution != "native":
        from .runtime_selection import COMPOSE_FILE_NAMES

        subfolder = str(runtime.get("source_subfolder") or "").strip()
        lookup = (root / subfolder).resolve() if subfolder else resolved_root
        if (
            (
                lookup.is_relative_to(resolved_root)
                and any((lookup / name).is_file() for name in COMPOSE_FILE_NAMES)
            )
            or (workdir / "Dockerfile").is_file()
            or (lookup.is_relative_to(resolved_root) and (lookup / "Dockerfile").is_file())
        ):
            return None
    bin_exists, extra_folders = _explicit_langgraphjs_bin_folders(
        resolved_root, workdir, command
    )
    if bin_exists:
        installed: bool | None = True
    else:
        start_folder = server_start_folder(resolved_root, runtime, workdir).resolve()
        search_roots = [
            start_folder if start_folder.is_relative_to(resolved_root) else workdir,
            *extra_folders,
        ]
        config = _langgraph_config(root, runtime)
        if config is not None and config.parent.is_relative_to(resolved_root):
            search_roots.append(config.parent)
        installed = _has_langgraphjs_cli_installed(resolved_root, search_roots)
    if _uses_langgraphjs_package_runner(command):
        if installed is True:
            return (
                "runtime_node_command_required: native Node.js cannot run package-spec "
                "or dlx commands (no online package downloads at runtime). "
                "'@langchain/langgraph-cli' is declared in this repository, so run its "
                "installed local binary instead: ['./node_modules/.bin/langgraphjs', 'dev'] "
                "or ['node', 'node_modules/.bin/langgraphjs', 'dev']."
            )
        if installed is False:
            return (
                "runtime_node_command_required: native Node.js cannot run "
                "'npx @langchain/langgraph-cli dev' or 'dlx' (no online package downloads at "
                "runtime), and '@langchain/langgraph-cli' is not declared in package.json or "
                "its lockfile. Inspect the repository for a supported runtime instead; "
                f"{NODE_CALLABLE_UNSUPPORTED_GUIDANCE}"
            )
        return (
            "runtime_node_command_required: native Node.js cannot run "
            "'npx @langchain/langgraph-cli dev' or 'dlx' (no online package downloads at "
            "runtime). If '@langchain/langgraph-cli' is installed by this package, run its "
            "local binary (['./node_modules/.bin/langgraphjs', 'dev'] or "
            "['node', 'node_modules/.bin/langgraphjs', 'dev']); otherwise inspect the "
            "repository for an actual HTTP server, noninteractive CLI (kind='command'), "
            "or MCP server (kind='mcp')."
        )
    if installed is False:
        return (
            "runtime_node_command_required: '@langchain/langgraph-cli' is not declared "
            "in package.json or its lockfile, so 'langgraphjs dev' is not installed in "
            "the native Node.js sandbox. Inspect the repository for a supported runtime "
            f"instead; {NODE_CALLABLE_UNSUPPORTED_GUIDANCE}"
        )
    return None


_LANGGRAPHJS_LOCKFILES = frozenset(
    {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "npm-shrinkwrap.json"}
)


def langgraphjs_server_evidenced(
    root: Path, runtime: dict[str, Any], evidence_files: Sequence[Path]
) -> bool:
    """Whether a LangGraph.js ``dev`` server command is grounded in cited ``langgraph.json`` and
    a cited manifest/lockfile declaring ``@langchain/langgraph-cli``."""
    command = [str(item) for item in (runtime.get("command") or [])]
    if not command or not _is_langgraphjs_server_command(command):
        return False
    if langgraphjs_cli_command_problem(root, runtime) is not None:
        return False
    if langgraph_config_problem(root, runtime) is not None:
        return False
    resolved_root = root.resolve()
    config = _langgraph_config(resolved_root, runtime)
    if config is None:
        return False
    evidence = {path.resolve() for path in evidence_files}
    if config.resolve() not in evidence:
        return False
    workdir = _workdir(resolved_root, runtime).resolve()
    allowed_dirs: set[Path] = set()
    for base in (workdir, config.resolve().parent):
        for cur in (base, *base.parents):
            if not cur.is_relative_to(resolved_root):
                break
            allowed_dirs.add(cur)
    for path in evidence:
        if path.parent not in allowed_dirs:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if path.name == "package.json" and size <= 1_000_000:
            try:
                manifest = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(manifest, dict) and _manifest_declares_langgraphjs(manifest)[0]:
                return True
        elif path.name in _LANGGRAPHJS_LOCKFILES and size <= 10_000_000:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _LANGGRAPHJS_PACKAGE in text:
                return True
    return False


def _is_langgraph_server_command(command: list[str]) -> bool:
    """Return whether argv starts the Python or JS LangGraph ``dev`` server, by any path to the CLI:
    ``langgraph`` (Python) or ``langgraphjs`` (LangGraph.js, also run as its npm package
    ``@langchain/langgraph-cli[@version]``). Both serve the same threads and runs API and support ``--port``
    (recent versions also support ``--no-reload``). ``langgraph up`` builds and runs a Docker image of the app,
    which a sandbox does not run."""
    return _matches_langgraph_dev_command(command, _LANGGRAPH_CLI_NAMES)


def _langgraph_config_argument(command: list[str]) -> str | None:
    """The ``--config`` a ``langgraph dev`` command names, or None."""
    for index, token in enumerate(command):
        if token == "--config" and index + 1 < len(command):
            return command[index + 1]
        if token.startswith("--config="):
            return token.partition("=")[2]
    return None


def _uv_option(command: list[str], option: str) -> str | None:
    """The value a ``uv run`` gives ``option`` (``--project``, ``--directory``) before the program it runs, or None."""
    if not command or Path(command[0]).name != "uv":
        return None
    for index, token in enumerate(command):
        if Path(token).name == "langgraph":
            break
        if token == option and index + 1 < len(command):
            return command[index + 1]
        if token.startswith(option + "="):
            return token.partition("=")[2]
    return None


def _workdir(root: Path, runtime: dict[str, Any]) -> Path:
    configured = str(runtime.get("workdir") or "").strip()
    return (root / configured) if configured not in {"", ".", "/"} else root


def _langgraph_config(root: Path, runtime: dict[str, Any]) -> Path | None:
    """The ``langgraph.json`` a ``langgraph dev`` app is served from: the one its command names, relative to where it
    starts (the workdir, or the ``uv run --directory`` it changes to) or to the ``uv run --project`` it runs in, else
    the nearest one from that workdir up to the source root; None when there is none."""
    command = [str(item) for item in (runtime.get("command") or [])]
    workdir = _workdir(root, runtime)
    named = _langgraph_config_argument(command)
    directory = _uv_option(command, "--directory")
    started = workdir / directory if directory else workdir
    project = _uv_option(command, "--project")
    resolved_root = root.resolve()
    candidates = (
        [started / named, workdir / named, *([started / project / named] if project else [])]
        if named
        else [directory / "langgraph.json" for directory in (started, *started.parents)]
    )
    for candidate in candidates:
        config = candidate.resolve()
        if not config.is_relative_to(resolved_root):
            continue
        if config.is_file() and config.suffix == ".json":
            return config
    return None


def langgraph_config_problem(root: Path, runtime: dict[str, Any]) -> str | None:
    """Why a ``langgraph dev`` command's ``--config`` cannot be the app's LangGraph config, or None: it must be a JSON
    file that declares graphs. Any other command has none."""
    command = [str(item) for item in (runtime.get("command") or [])]
    named = _langgraph_config_argument(command)
    if not named or not _is_langgraph_server_command(command):
        return None
    if not named.endswith(".json"):
        return f"--config {named} is not a langgraph.json; name the app's LangGraph config file"
    config = _langgraph_config(root, runtime)
    if config is None:
        return f"--config {named} names no file the app's source holds"
    try:
        graphs = json.loads(config.read_text(encoding="utf-8")).get("graphs")
    except (OSError, ValueError, AttributeError):
        graphs = None
    if not isinstance(graphs, dict) or not graphs:
        return f"--config {named} declares no graphs"
    return None


def _langgraph_server_interface(
    root: Path, runtime: dict[str, Any]
) -> dict[str, Any] | None:
    """``langgraph dev``'s threads and runs API as the generic JSON HTTP interface, for the graph the written interface
    names as its model, else the only graph declared; None when several are declared and none is named."""

    command = [str(item) for item in (runtime.get("command") or [])]
    if not _is_langgraph_server_command(command):
        return None
    config = _langgraph_config(root, runtime)
    if config is None:
        return None
    try:
        graphs = json.loads(config.read_text(encoding="utf-8")).get("graphs")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(graphs, dict) or not graphs:
        return None
    interface = runtime.get("interface")
    named = interface.get("model") if isinstance(interface, dict) else None
    assistant = named if named in graphs else next(iter(graphs)) if len(graphs) == 1 else None
    if assistant is None:
        return None
    return {
        "kind": "http",
        "protocol": "json_template",
        "port": _command_port(command, default=2024),
        "path": "/threads/{{langgraph_thread_id}}/runs/wait",
        "health_path": "/ok",
        "include_tools": False,
        "setup_requests": [
            {
                "method": "POST",
                "path": "/threads",
                "body_template": {},
                "accepted_statuses": [200],
                "capture": {"langgraph_thread_id": "thread_id"},
            }
        ],
        "request_template": {
            "assistant_id": assistant,
            "input": {
                "messages": [{"role": "user", "content": "{{new_message_content}}"}]
            },
        },
        "response_path": "messages.-1.content",
    }


def server_command(command: list[str]) -> list[str]:
    """A framework server's argv as the sandbox runs it: `langgraph dev` without its file watcher, which restarts the
    server on the files it writes beside the app (`.langgraph_api/*.pckl`) mid-call. Any other argv is kept as it is."""
    if _is_langgraph_server_command(command) and "--no-reload" not in command:
        return [*command, "--no-reload"]
    return command


def server_runtime(root: Path, runtime: dict[str, Any]) -> dict[str, Any] | None:
    """The runtime with its framework server's documented API (``adk web``, ``langgraph dev``) sealed as its interface,
    a LangGraph port written out so each world's can replace it; None for any other command."""
    interface = _adk_web_interface(root, runtime) or _langgraph_server_interface(root, runtime)
    if interface is None:
        return None
    command = [str(item) for item in (runtime.get("command") or [])]
    if _is_langgraph_server_command(command) and not any(
        token == "--port" or token.startswith("--port=") for token in command
    ):
        command = [*command, "--port", str(interface["port"])]
    return {**runtime, "command": _launch_from_config(root, runtime, command), "interface": interface}


def _launch_from_config(root: Path, runtime: dict[str, Any], command: list[str]) -> list[str]:
    """`langgraph dev` resolves its config, the graphs it names and their dependencies from where it starts, so it
    starts in the folder that holds its config and names it there. A ``uv run`` keeps the project it ran in
    (``--project``, rebased) and changes to that folder (``--directory``); any other command changes to it first."""
    config = _langgraph_config(root, runtime) if _is_langgraph_server_command(command) else None
    if config is None or not _langgraph_config_argument(command):
        return command
    workdir = _workdir(root, runtime).resolve()
    # The process starts in the workdir, or in the config's folder when the workdir is inside it (`server_start_folder`).
    start = config.parent if workdir.is_relative_to(config.parent) else workdir
    uv = Path(command[0]).name == "uv" and "run" in command[:2]
    directory = _uv_option(command, "--directory")
    project = _uv_option(command, "--project")
    base = (start / directory).resolve() if directory else start
    project_dir = (base / project).resolve() if project else (base if directory else None)
    if project_dir is None or not (project_dir / "pyproject.toml").is_file():
        # The project the app's own dependencies are installed in: one the config lists among its dependencies.
        project_dir = _dependency_project(config, root) or project_dir
    kept: list[str] = []
    skip = False
    for index, token in enumerate(command):
        if skip:
            skip = False
            continue
        option = token.partition("=")[0]
        if option == "--config":
            # Named where it starts, in its own place.
            kept += ["--config", config.name]
            skip = "=" not in token and index + 1 < len(command)
            continue
        if uv and option in {"--directory", "--project"} and index < _program_index(command):
            skip = "=" not in token and index + 1 < len(command)
            continue
        kept.append(token)
    folder = os.path.relpath(config.parent, start)
    if uv:
        options = [*(["--directory", folder] if folder != "." else [])]
        if project_dir is not None:
            options += ["--project", os.path.relpath(project_dir, config.parent)]
        at = kept.index("run") + 1
        return [*kept[:at], *options, *kept[at:]]
    if folder == ".":
        return kept
    return ["sh", "-c", 'cd "$1" && shift && exec "$@"', "alk-langgraph", folder, *kept]


def _dependency_project(config: Path, root: Path) -> Path | None:
    """The first folder a LangGraph config lists among its `dependencies` that is a Python project inside the source."""
    try:
        dependencies = json.loads(config.read_text(encoding="utf-8")).get("dependencies") or []
    except (OSError, ValueError, AttributeError):
        return None
    inside = root.resolve()
    for dependency in dependencies if isinstance(dependencies, list) else []:
        folder = (config.parent / str(dependency)).resolve()
        if folder.is_relative_to(inside) and (folder / "pyproject.toml").is_file():
            return folder
    return None


def _program_index(command: list[str]) -> int:
    return next((index for index, token in enumerate(command) if Path(token).name == "langgraph"), len(command))


def server_start_folder(root: Path, runtime: dict[str, Any], component: Path) -> Path:
    """Where the server starts: `langgraph dev` reads its config, and the graphs it names, from the config's folder.
    Any other runtime starts in `component`."""
    command = [str(item) for item in (runtime.get("command") or [])]
    config = _langgraph_config(root, runtime) if _is_langgraph_server_command(command) else None
    if config is not None and component.is_relative_to(config.parent) and component != config.parent:
        return config.parent
    return component


def serves_port_option(root: Path, runtime: dict[str, Any]) -> bool:
    """Whether ``runtime`` is a framework server that takes its port as ``--port``."""
    command = [str(item) for item in (runtime.get("command") or [])]
    return _is_langgraph_server_command(command) or _adk_server_app(root, runtime) is not None


def server_app(source: Path, contract: dict[str, Any]) -> dict[str, str]:
    """The ADK app a build resolves for an ADK server runtime, as manifest metadata."""
    runtime = contract.get("runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    app_name = _adk_server_app(source, runtime)
    if app_name is None:
        return {}
    return {"adk_web_app": app_name}


_ADK_SELECTOR_FIELDS = frozenset({"response_path", "refusal_path", "failure_rule"})


def _comparable_adk_interface(interface_dict: Any, *, expected_path: str) -> Any:
    """Exclude ADK selector fields on matching json_template path so existing bundles are not rebuilt."""
    if not isinstance(interface_dict, dict):
        return interface_dict
    comparable = dict(interface_dict)
    if (
        comparable.get("protocol") == "json_template"
        and comparable.get("path") == expected_path
    ):
        for field in _ADK_SELECTOR_FIELDS:
            comparable.pop(field, None)
    return comparable


def server_interface_rewritten(sealed: dict[str, Any], metadata: dict[str, Any]) -> bool:
    """Whether a chat ADK server bundle seals an HTTP interface other than the one its
    build derived from the app it resolved. An ``adk web`` bundle that recorded no app predates that."""
    runtime = sealed.get("runtime") or {}
    command = [str(item) for item in (runtime.get("command") or [])]
    interface = runtime.get("interface")
    is_adk_cli = _is_adk_web_command(command)
    if (
        str(sealed.get("modality") or "").strip().lower() != "chat"
        or not (is_adk_cli or _uvicorn_target(command) is not None)
        or not isinstance(interface, dict)
        or str(interface.get("kind") or "").strip().lower() not in {"", "http"}
    ):
        return False
    app_name = metadata.get("adk_web_app")
    if not isinstance(app_name, str):
        # Missing metadata flags pre-metadata `adk web` bundles; plain uvicorn apps carry no key.
        return is_adk_cli
    if not app_name:
        # With no resolvable app a build keeps the written interface too.
        return False
    own = {"interface": _adk_interface_for(command, app_name)}
    expected_path = str(own["interface"]["path"])
    return _comparable_adk_interface(
        _sealed_interface(runtime), expected_path=expected_path
    ) != _comparable_adk_interface(
        _sealed_interface(own), expected_path=expected_path
    )


def _sealed_interface(runtime: dict[str, Any]) -> Any:
    return Runtime.model_validate(runtime).model_dump(mode="json")["interface"]


# `langgraph dev` installs its CLI (`uv run --with langgraph-cli[inmem]`) and imports every graph before it answers;
# deep agents graphs can take minutes. Other servers keep the default wait.
_LANGGRAPH_START_SECONDS = 600.0


def server_start_seconds(command: list[str], default: float) -> float:
    """How long a server may take to answer its first readiness check: longer for `langgraph dev`, else `default`."""
    return max(default, _LANGGRAPH_START_SECONDS) if _is_langgraph_server_command(command) else default


# Tools a framework's own middleware adds to an agent while it runs: no module-level callable exists for them, so a
# contract records them with no seam. Known by the package that injects them and the names it gives them.
FRAMEWORK_INJECTED_TOOLS: dict[str, frozenset[str]] = {
    "deepagents": frozenset(
        {
            "launch_async_subagent",
            "check_async_subagent",
            "update_async_subagent",
            "cancel_async_subagent",
            "list_async_subagent_jobs",
        }
    ),
}


def framework_injected(tool: str, notes: str, imports: Callable[[str], bool]) -> str | None:
    """The framework that injects ``tool`` as the agent runs, when the source shows it (it imports the package, or the
    contract's note names it); None for any tool no known framework injects."""
    for package, names in FRAMEWORK_INJECTED_TOOLS.items():
        if tool in names and (package in notes or imports(package)):
            return package
    return None
