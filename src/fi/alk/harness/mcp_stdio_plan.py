"""Which of a code agent's tools live in the stdio tool servers its `.mcp.json` starts, worked out at compose.

A code agent on a prebuilt world either runs a tool in its own process (the world's door stands in front of it,
`in_process_door_bootstrap`) or gets it from a tool server it starts itself over stdio. For the second kind the
harness never starts the agent's server: at spawn the world's private copy of `.mcp.json` names our stand-in
(`world_mcp_stdio.py`) in its place, and the stand-in sends every call to the world's MCP endpoint. This module
decides, from the agent's source, which declared tool belongs to which stdio server.

A tool is assigned, in this order, when:

1. its name is `mcp__<server>__<tool>` for a stdio server in the file (the form Claude-family agents show MCP tools
   to the model in); the stand-in lists it as `<tool>`;
2. the agent's reading recorded it as a function of the module the server's command runs (`python server.py`,
   `python -m tools.server`); that module never loads in the agent's process, so the door could not reach it;
3. it is not a function of the agent's own process and the file lists exactly one tool server, a stdio one.

When the agent declares no tools statically (`not agent_tools and not in_process`) and `.mcp.json` lists
exactly one stdio server, that server is marked `passthrough` so the stand-in forwards the world's tools.
Anything else is left to the caller, which refuses a tool nobody routes."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .credentials import tree_imports
from .python_source import parsed, running_nodes

MCP_CONFIG_FILE = ".mcp.json"
# The process environment that carries the plan from compose to spawn (`process_runtime`), and the world endpoint's
# address the stand-in calls. Neither reaches the agent: spawn takes both off before the agent starts.
STDIO_PLAN_ENV = "ALK_MCP_STDIO_PLAN"
STDIO_VALIDATION_ENV = "ALK_MCP_STDIO_VALIDATION"
WORLD_MCP_URL_ENV = "ALK_WORLD_MCP_URL"
# Given to a stand-in that serves tools from the agent's own functions: those tools, and the agent's folder.
STDIO_LOCAL_ENV = "ALK_MCP_STDIO_LOCAL"
STDIO_ROOT_ENV = "ALK_MCP_STDIO_ROOT"
_PREFIXED = re.compile(r"^mcp__(?P<rest>.+)$")


@dataclass(frozen=True)
class StdioPlan:
    """The rewrite spawn makes: the config file, relative to the agent's build tree, and for each stdio server the
    tools its stand-in lists (the name the agent sees -> the name the world's binding knows)."""

    config: str
    servers: dict[str, dict[str, str]]
    # Stdio servers in passthrough mode (only when the agent declares no static tools and has one stdio server).
    passthrough: frozenset[str] = field(default_factory=frozenset)
    # Tools the reading recorded as functions in a server's module: the door is not put in front of them.
    moved: frozenset[str] = field(default_factory=frozenset)
    # Why the file could not be read, when it could not; nothing is assigned then.
    unreadable: str = ""
    # Per server, the tools a function of the agent's own serves (the name the agent sees -> its module and
    # callable, and what the contract declares of the tool): the stand-in calls it in a process the agent starts,
    # behind the world's door.
    local: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)

    @property
    def tools(self) -> set[str]:
        return {world for tools in self.servers.values() for world in tools.values()}

    def as_environment(self) -> str:
        payload: dict[str, Any] = {"config": self.config, "servers": self.servers}
        if self.passthrough:
            payload["passthrough"] = sorted(self.passthrough)
        if self.local:
            payload["local"] = self.local
        return json.dumps(payload, sort_keys=True)


def read_config(path: Path) -> dict[str, Any]:
    """The `mcpServers` section of an agent's `.mcp.json`. Raises ValueError when it is not one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path.name} can't be read: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} is not JSON: {exc.msg} (line {exc.lineno})") from exc
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        raise ValueError(f"{path.name} has no mcpServers object")
    return servers


def is_stdio(entry: Any) -> bool:
    """A server the agent starts as a program: a command, and no web address or web transport."""
    if not isinstance(entry, Mapping):
        return False
    kind = str(entry.get("type") or entry.get("transport") or "stdio").strip().lower()
    return kind == "stdio" and isinstance(entry.get("command"), str) and bool(entry["command"].strip())


def server_modules(entry: Mapping[str, Any]) -> set[str]:
    """The Python modules a stdio server's command runs, named as the agent's folder imports them: `server` for
    `python server.py`, `tools.bank` for `python tools/bank.py` or `python -m tools.bank`. Paths outside the
    folder, absolute ones among them, name nothing."""
    tokens = [str(entry.get("command") or ""), *[str(arg) for arg in entry.get("args") or [] if isinstance(arg, str)]]
    modules: set[str] = set()
    for index, token in enumerate(tokens):
        if token == "-m" and index + 1 < len(tokens):
            modules.add(tokens[index + 1])
        elif token.endswith(".py"):
            # `/` and `..` are not identifiers, so a path outside the folder names nothing.
            parts = [part for part in PurePosixPath(token).with_suffix("").parts if part not in {"", "."}]
            if parts and all(part.isidentifier() for part in parts):
                modules.add(".".join(parts))
    return modules


_SKIPPED_FOLDERS = {"__pycache__", "node_modules", "site-packages", "venv"}


def _literal(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _absolute(name: str, level: int, package: str | None) -> str | None:
    """The absolute module a relative import names from `package`; None when it climbs above it."""
    if level == 0:
        return name
    if package is None:
        return None
    parts = package.split(".") if package else []
    if level - 1 > len(parts):
        return None
    base = parts[: len(parts) - (level - 1)]
    return ".".join([*base, name] if name else base) or None


# Calls that import a module named by their first argument, and the keyword naming the package a relative name is
# read from.
_IMPORT_CALLS = {"import_module": "package", "__import__": None}
# Calls that load a file or module compose can't name from the source.
_FILE_LOADERS = {
    "spec_from_file_location", "load_source", "run_path", "run_module",
    "find_spec", "module_from_spec", "exec_module",
}
# Built-ins that run code from a string compose can't read. Only the bare built-in counts: `model.eval()` or
# `df.eval(...)` is a method of the agent's own objects and loads nothing.
_CODE_RUNNERS = {"exec", "eval"}


def _loaded_names(tree: ast.AST, packages: Sequence[str | None]) -> tuple[set[str], bool]:
    """The modules a file's code imports, each relative import read from each of `packages` (the file's package
    as named from each folder it is found in), and whether it also imports a module compose can't name (a name
    computed at run time, a file loaded by path, code run from a string). Import statements are read by the same
    parser the credential walk uses (`credentials.tree_imports`); only the calls are read here."""
    names: set[str] = set()
    for level, name in tree_imports(tree, running_only=True):
        for package in packages:
            absolute = _absolute(name, level, package)
            if absolute is not None:
                names.add(absolute)
    computed = False
    for node in running_nodes(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if called in _FILE_LOADERS or (isinstance(func, ast.Name) and called in _CODE_RUNNERS):
                computed = True
            if called == "getattr" and len(node.args) > 1 and _literal(node.args[1]) in _IMPORT_CALLS:
                computed = True  # `getattr(importlib, "import_module")(...)`: the name it loads is not read here
            if called not in _IMPORT_CALLS:
                continue
            name = _literal(node.args[0]) if node.args else None
            keyword = _IMPORT_CALLS[called]
            anchor: ast.expr | None = node.args[1] if called == "import_module" and len(node.args) > 1 else None
            anchor = next((item.value for item in node.keywords if keyword and item.arg == keyword), anchor)
            if name is None or (anchor is not None and _literal(anchor) is None):
                computed = True
                continue
            level = len(name) - len(name.lstrip("."))
            absolute = _absolute(name[level:], level, _literal(anchor)) if level else name
            if absolute is None:
                computed = True
            else:
                names.add(absolute)
    return names, computed


def _packages_of(path: Path, bases: Sequence[Path]) -> list[str | None]:
    """The package `path` is in, as named from each of `bases` it is below ("" at a base's top)."""
    packages: list[str | None] = []
    for base in bases:
        try:
            parts = path.relative_to(base).parts
        except ValueError:
            continue
        folders = parts[:-1]
        if all(part.isidentifier() for part in folders):
            packages.append(".".join(folders))
    return packages or [None]


def server_module_loaded_by_agent(folder: Path, module: str) -> bool:
    """Whether a Python file in `folder`, other than `module`'s own, loads `module`: an absolute or relative
    import of it, of something in it, or of it from its package, or an `importlib.import_module` or `__import__`
    of it with a literal name. Imports under `if TYPE_CHECKING:` never run and don't count. Where compose can't
    tell (a module name computed at run time, a file loaded by path, code run from a string, a file it can't read
    or parse), it says yes, so the door stays in front of the module's tools and the module's settings stay asked
    for. Every `.py` under the folder counts, tests and scripts included, and hidden folders too (`.agent/`), as
    for the settings scan; version control, dependency and cache folders don't."""
    bases = [folder, folder / "src"]
    own = set().union(*(_server_module_files(base, module) for base in bases))

    def loads(name: str) -> bool:
        return name == module or name.startswith(f"{module}.")

    for path in folder.rglob("*.py"):
        if any(part in _NOT_SOURCE_FOLDERS for part in path.relative_to(folder).parts[:-1]):
            continue
        resolved = path.resolve()
        if resolved in own:
            continue
        try:
            if path.stat().st_size > _LARGEST_SOURCE_FILE:
                return True
            tree = parsed(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return True
        if tree is None:
            return True
        names, computed = _loaded_names(tree, _packages_of(path, bases))
        if computed or any(loads(name) for name in names):
            return True
    return False


# Folders no process of the agent reads its settings from: version control, installed dependencies, caches.
_NOT_SOURCE_FOLDERS = _SKIPPED_FOLDERS | {
    ".git", ".hg", ".svn", ".venv", ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".cache",
    "dist-packages",
}
# Prose: a README listing a server's settings doesn't read them.
_DOCUMENT_SUFFIXES = {".md", ".markdown", ".rst", ".adoc", ".txt"}


def _source_files(root: Path) -> Iterable[Path]:
    """Every file under `root` a process could read a setting from: all but documents and `.mcp.json` files, version
    control, dependency and cache folders aside. Other hidden folders (`.agent/`, `.config/`) count: an agent's
    settings file may live there."""
    for path in root.rglob("*"):
        if not path.is_file() or path.name == MCP_CONFIG_FILE or path.suffix.lower() in _DOCUMENT_SUFFIXES:
            continue
        if any(part in _NOT_SOURCE_FOLDERS for part in path.relative_to(root).parts[:-1]):
            continue
        yield path


_LARGEST_SOURCE_FILE = 2_000_000


def _names_in(path: Path, names: set[str]) -> set[str]:
    """Which of `names` a file mentions: a Python file's string constants, any other file's text as whole words.
    A file that can't be read mentions all of them, so nothing it might read is dropped."""
    try:
        if path.stat().st_size > _LARGEST_SOURCE_FILE:
            return set(names)
        text = path.read_bytes()
    except OSError:
        return set(names)
    if b"\0" in text[:8192]:
        return set()  # a binary file reads no setting by name
    try:
        decoded = text.decode("utf-8")
    except UnicodeDecodeError:
        return set(names)
    if path.suffix == ".py":
        return _strings_in(decoded, names)
    return {name for name in names if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", decoded)}


def _server_module_files(folder: Path, module: str) -> set[Path]:
    """The files a server's module runs from: `tools/bank.py`, or a package's `__init__.py` and `__main__.py`."""
    base = folder / Path(*module.split("."))
    return {
        path.resolve()
        for path in (base.with_suffix(".py"), base / "__init__.py", base / "__main__.py")
        if path.is_file()
    }


def _strings_in(source: str, names: set[str]) -> set[str]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        # Not parsed, so read as text: a name in it may be a setting it reads.
        return {name for name in names if name in source}
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in names
    }


def server_only_environment(folder: Path, names: Iterable[str], *, root: Path | None = None) -> set[str]:
    """Of `names`, the settings only the stdio servers in `folder`'s `.mcp.json` read: named in a server's own module
    or in its entry's `env`, and in no other file under `root` (the folder when not given), whatever its language:
    code, config, an example env file, a start script. In a world every stdio server is the stand-in, so nothing there
    reads them and the agent is not asked for them. A setting anything else mentions is kept, and so is every setting
    of a server module the agent's own code imports, since that module then runs in the agent's process too."""
    wanted = {name for name in names if name}
    path = folder / MCP_CONFIG_FILE
    if not wanted or not path.is_file():
        return set()
    try:
        entries = read_config(path)
    except ValueError:
        return set()
    stdio = [entry for entry in entries.values() if is_stdio(entry)]
    servers: set[Path] = set()
    read: set[str] = set()
    for entry in stdio:
        environment = entry.get("env")
        if isinstance(environment, Mapping):
            read |= wanted & {str(key) for key in environment}
        for module in server_modules(entry):
            if not server_module_loaded_by_agent(folder, module):
                servers |= _server_module_files(folder, module)
    for server in servers:
        read |= _names_in(server, wanted)
    if not read:
        return set()
    for other in _source_files(root or folder):
        if other.resolve() not in servers:
            read -= _names_in(other, read)
            if not read:
                break
    return read


def config_folders(root: Path) -> list[Path]:
    """Every folder under `root` with a `.mcp.json`, hidden and dependency folders aside."""
    return sorted(
        path.parent
        for path in root.rglob(MCP_CONFIG_FILE)
        if path.is_file()
        and not any(part.startswith(".") or part in _SKIPPED_FOLDERS for part in path.relative_to(root).parts[:-1])
    )


def plan_stdio_servers(
    folder: Path,
    agent_tools: Sequence[str],
    in_process: Iterable[Mapping[str, str]],
    *,
    config_path: str = MCP_CONFIG_FILE,
    mcp_tools: Iterable[str] = (),
    adopted: Mapping[str, str] | None = None,
) -> StdioPlan | None:
    """The stdio plan for an agent that starts in `folder` (`config_path` is the file's path below the build tree),
    or None when the folder has no `.mcp.json` or the file names no stdio server.

    `in_process` are every tool the agent runs in its own process (`in_process_callables`), door-bound or not.
    `mcp_tools` are the tools the contract says the agent reaches through an MCP server (`mcp_dependency_tools`).
    `adopted` maps a tool to the server it was adopted for (`adopted_stdio_tools`); it stays on that server while the
    sandbox can't start it."""
    path = folder / MCP_CONFIG_FILE
    if not path.is_file():
        return None
    try:
        entries = read_config(path)
    except ValueError as exc:
        return StdioPlan(config=config_path, servers={}, unreadable=str(exc))
    stdio = {name: entry for name, entry in entries.items() if is_stdio(entry)}
    if not stdio:
        return None
    door = {str(item["name"]): str(item.get("module") or "") for item in in_process}
    if not agent_tools and not door:
        # The agent names no tools statically (e.g., MultiServerMCPClient discovering tools at
        # runtime from `.mcp.json`): allow passthrough only for a single stdio server so multi-server
        # configs do not duplicate tools or expose third-party servers.
        only = next(iter(stdio)) if len(stdio) == 1 else None
        return StdioPlan(
            config=config_path,
            servers={name: {} for name in stdio},
            passthrough=frozenset({only}) if only is not None else frozenset(),
        )
    modules = {name: server_modules(entry) for name, entry in stdio.items()}
    servers: dict[str, dict[str, str]] = {name: {} for name in stdio}
    moved: set[str] = set()
    only = next(iter(stdio)) if len(entries) == 1 and len(stdio) == 1 else None
    # A tool the contract reaches over MCP belongs to the only server when the sandbox can't start it, even when
    # the reading also bound it to a function no server runs (a test fake of that server, say).
    reached_over_mcp = set(mcp_tools) if only is not None and sandbox_cannot_start(stdio[only]) else set()
    # Longest server name first, so `mcp__a__b__c` goes to server `a__b` when both `a` and `a__b` exist.
    by_length = sorted(stdio, key=len, reverse=True)
    for tool in agent_tools:
        kept_on = (adopted or {}).get(tool)
        if kept_on in stdio and sandbox_cannot_start(stdio[kept_on]):
            servers[kept_on][tool] = tool
            continue
        prefixed = _PREFIXED.match(tool)
        if prefixed:
            server = next((name for name in by_length if prefixed["rest"].startswith(f"{name}__")), None)
            if server is not None:
                shown = prefixed["rest"][len(server) + 2 :]
                if shown:
                    servers[server][shown] = tool
                    moved.add(tool)
                continue
        module = door.get(tool)
        if module:
            owner = next((name for name in sorted(stdio) if module in modules[name]), None)
            if owner is not None:
                servers[owner][tool] = tool
                # The agent may also import the server's module and call the tool in its own
                # process; then the door stays in front of it there too.
                if not server_module_loaded_by_agent(folder, module):
                    moved.add(tool)
            if owner is not None or tool not in reached_over_mcp:
                continue
        if only is not None:
            servers[only][tool] = tool
    return StdioPlan(config=config_path, servers=servers, moved=frozenset(moved & set(door)))


@dataclass(frozen=True)
class ProcessStdioPlanResult:
    """Result of planning stdio MCP servers for one process relative to its build/source root."""

    plan: StdioPlan | None
    outside_root: bool = False
    config_file: Path | None = None
    start: Path | None = None
    root: Path | None = None


def is_python_language(language: str) -> bool:
    """Whether `language` names a Python agent (or is unset, which defaults to Python)."""
    return str(language or "python").strip().lower() in {"", "python", "py"}


_NODE_LAUNCHERS = frozenset({"npx", "node", "bunx", "bun", "pnpx", "pnpm", "yarn", "deno"})


def sandbox_cannot_start(entry: Mapping[str, Any]) -> bool:
    """Whether a `.mcp.json` stdio server can't start in the sandbox at all: one launched through Node, which the
    sandbox image does not have. Every other server (a local python script, uvx, a binary) runs as on dev."""
    command = str(entry.get("command") or "").strip()
    return bool(command) and Path(command).name.lower() in _NODE_LAUNCHERS


def unstartable_servers(result: ProcessStdioPlanResult) -> set[str]:
    """The planned stdio servers the sandbox can't start (`sandbox_cannot_start`): the only ones the world stands in
    for in a user-built run. Empty when nothing was planned or the config can't be read."""
    if result.plan is None or result.plan.unreadable or result.config_file is None:
        return set()
    try:
        entries = read_config(result.config_file)
    except ValueError:
        return set()
    return {
        name
        for name in result.plan.servers
        if isinstance(entries.get(name), Mapping) and sandbox_cannot_start(entries[name])
    }


def adopted_stdio_tools(tool_entrypoints: Iterable[Any]) -> dict[str, str]:
    """Each tool the world builder adopted from the agent's own code for a stdio MCP server the sandbox can't start,
    with that server (`ToolEntry.stdio_server`)."""
    return {
        str(entry.get("tool")): str(entry.get("stdio_server")).strip()
        for entry in tool_entrypoints or ()
        if isinstance(entry, Mapping) and str(entry.get("stdio_server") or "").strip()
    }


def mcp_dependency_tools(dependencies: Iterable[Any]) -> set[str]:
    """The tools the contract says the agent reaches through an MCP server: `used_by` of its dependencies whose
    engine is `mcp`. The planner needs it for one case: a tool the reading also bound to a function no server runs
    is otherwise taken for one the agent runs itself, and is never given to the server the sandbox can't start."""
    return {
        str(tool)
        for dependency in dependencies or ()
        if isinstance(dependency, Mapping) and str(dependency.get("engine") or "").strip().lower() == "mcp"
        for tool in dependency.get("used_by") or ()
    }


def is_browser_only(
    environment_needs: Iterable[str] = (),
    agent_tools: Sequence[str] = (),
    in_process: Iterable[Mapping[str, str]] = (),
) -> bool:
    """Whether an agent has a browser/desktop surface and no declared or in-process tools."""
    needs = {
        str(item).strip().lower()
        for item in (environment_needs or ())
        if str(item).strip()
    }
    return bool(
        ("browser" in needs or "desktop" in needs)
        and not list(agent_tools)
        and not list(in_process)
    )


def plan_process_stdio_servers(
    base: Path,
    run_command: Sequence[str],
    *,
    working_directory: str = ".",
    agent_tools: Sequence[str] = (),
    in_process: Iterable[Mapping[str, str]] = (),
    language: str = "python",
    browser_only: bool = False,
    mcp_tools: Iterable[str] = (),
    adopted: Mapping[str, str] | None = None,
) -> ProcessStdioPlanResult:
    """Shared stdio MCP planner for prebuilt, user-built Bundle V2, authoring, and validation runs.

    Unwraps ``run_command`` to find the folder it starts in, gates non-Python and browser-only
    agents, guards against start folders resolving outside ``base / working_directory``, and plans
    stdio servers from ``.mcp.json``.
    """
    if browser_only or not is_python_language(language):
        return ProcessStdioPlanResult(plan=None)
    from .bundle_author_v2 import _unwrapped_start

    root = (base / (working_directory or ".")).resolve()
    _, folder = _unwrapped_start(list(run_command))
    config_file = root / folder / MCP_CONFIG_FILE
    if not (config_file.exists() or config_file.is_symlink()):
        return ProcessStdioPlanResult(plan=None, config_file=config_file, root=root)
    start = (root / folder).resolve()
    if not start.is_relative_to(root):
        outside = plan_stdio_servers(start, (), (), config_path=MCP_CONFIG_FILE) is not None
        return ProcessStdioPlanResult(
            plan=None,
            outside_root=outside,
            config_file=config_file,
            start=start,
            root=root,
        )
    relative = start.relative_to(root) / MCP_CONFIG_FILE
    plan = plan_stdio_servers(
        start,
        agent_tools,
        in_process,
        config_path=relative.as_posix(),
        mcp_tools=mcp_tools,
        adopted=adopted,
    )
    return ProcessStdioPlanResult(
        plan=plan,
        config_file=config_file,
        start=start,
        root=root,
    )


def rewrite_config(
    data: Mapping[str, Any],
    plan_servers: Mapping[str, Mapping[str, str]],
    *,
    interpreter: str,
    stand_in: str,
    world_url: str = "",
    validation: bool = False,
    passthrough: Iterable[str] = (),
    local: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
    local_environment: Mapping[str, str] | None = None,
    local_interpreter: str = "",
) -> dict[str, Any]:
    """`.mcp.json`'s content with the entry of each stdio server the plan names replaced by our stand-in, given the
    world's address and the tools it lists in the entry's own environment (the MCP client passes a stdio server
    almost none of the agent's). Other entries and every other key stay as they are.

    A server with `local` tools (`StdioPlan.local`) is also given those and `local_environment` (the agent's folder
    and the door's address), and its stand-in runs on `local_interpreter` (the agent's own, with its packages) and
    not isolated: it imports the agent's own modules."""
    servers = data.get("mcpServers")
    if not isinstance(servers, Mapping):
        raise ValueError("no mcpServers object")
    passthrough_set = {str(one) for one in passthrough}
    rewritten = dict(servers)
    for name, entry in servers.items():
        if not is_stdio(entry):
            continue
        if name not in plan_servers and name not in passthrough_set:
            continue
        tools_value = (
            "*"
            if name in passthrough_set
            else json.dumps(dict(plan_servers.get(name) or {}), sort_keys=True)
        )
        env = {
            "ALK_MCP_STDIO_SERVER": str(name),
            "ALK_MCP_STDIO_TOOLS": tools_value,
        }
        if validation and not world_url:
            env[STDIO_VALIDATION_ENV] = "1"
        else:
            env[WORLD_MCP_URL_ENV] = world_url
        served_here = dict((local or {}).get(name) or {})
        if served_here:
            env[STDIO_LOCAL_ENV] = json.dumps(served_here, sort_keys=True)
            env.update(local_environment or {})
        rewritten[name] = {
            "command": (local_interpreter or interpreter) if served_here else interpreter,
            "args": [stand_in] if served_here else ["-I", stand_in],
            "env": env,
        }
    return {**data, "mcpServers": rewritten}
