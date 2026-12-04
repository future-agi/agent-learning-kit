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

Anything else is left to the caller, which refuses a tool nobody routes."""

from __future__ import annotations

import ast
import json
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

MCP_CONFIG_FILE = ".mcp.json"
# The process environment that carries the plan from compose to spawn (`process_runtime`), and the world endpoint's
# address the stand-in calls. Neither reaches the agent: spawn takes both off before the agent starts.
STDIO_PLAN_ENV = "ALK_MCP_STDIO_PLAN"
WORLD_MCP_URL_ENV = "ALK_WORLD_MCP_URL"
_PREFIXED = re.compile(r"^mcp__(?P<rest>.+)$")


@dataclass(frozen=True)
class StdioPlan:
    """The rewrite spawn makes: the config file, relative to the agent's build tree, and for each stdio server the
    tools its stand-in lists (the name the agent sees -> the name the world's binding knows)."""

    config: str
    servers: dict[str, dict[str, str]]
    # Tools the reading recorded as functions in a server's module: the door is not put in front of them.
    moved: frozenset[str] = field(default_factory=frozenset)
    # Why the file could not be read, when it could not; nothing is assigned then.
    unreadable: str = ""

    @property
    def tools(self) -> set[str]:
        return {world for tools in self.servers.values() for world in tools.values()}

    def as_environment(self) -> str:
        return json.dumps({"config": self.config, "servers": self.servers}, sort_keys=True)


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


def imported_by_agent(folder: Path, module: str) -> bool:
    """Whether a Python file in `folder`, other than `module`'s own, imports `module`."""
    own = (folder / Path(*module.split("."))).with_suffix(".py").resolve()
    parent, _, leaf = module.rpartition(".")
    for path in folder.rglob("*.py"):
        if any(part.startswith(".") or part in _SKIPPED_FOLDERS for part in path.relative_to(folder).parts[:-1]):
            continue
        if path.resolve() == own:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name == module or alias.name.startswith(f"{module}.") for alias in node.names):
                    return True
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == module or node.module.startswith(f"{module}."):
                    return True
                if parent and node.module == parent and any(alias.name == leaf for alias in node.names):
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


def _module_files(folder: Path, module: str) -> set[Path]:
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
            if not imported_by_agent(folder, module):
                servers |= _module_files(folder, module)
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
) -> StdioPlan | None:
    """The stdio plan for an agent that starts in `folder` (`config_path` is the file's path below the build tree),
    or None when the folder has no `.mcp.json` or the file names no stdio server.

    `in_process` are the tools the door can stand in front of (`in_process_door_bindings`)."""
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
    modules = {name: server_modules(entry) for name, entry in stdio.items()}
    door = {str(item["name"]): str(item.get("module") or "") for item in in_process}
    servers: dict[str, dict[str, str]] = {name: {} for name in stdio}
    moved: set[str] = set()
    # Longest server name first, so `mcp__a__b__c` goes to server `a__b` when both `a` and `a__b` exist.
    by_length = sorted(stdio, key=len, reverse=True)
    for tool in agent_tools:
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
                if not imported_by_agent(folder, module):
                    moved.add(tool)
            continue
        if len(entries) == 1 and len(stdio) == 1:
            [only] = stdio
            servers[only][tool] = tool
    return StdioPlan(config=config_path, servers=servers, moved=frozenset(moved & set(door)))


def rewrite_config(
    data: Mapping[str, Any],
    plan_servers: Mapping[str, Mapping[str, str]],
    *,
    interpreter: str,
    stand_in: str,
    world_url: str,
) -> dict[str, Any]:
    """`.mcp.json`'s content with each stdio server's entry replaced by our stand-in, given the world's address and
    the tools it lists in the entry's own environment (the MCP client passes a stdio server almost none of the
    agent's). Other entries and every other key stay as they are."""
    servers = data.get("mcpServers")
    if not isinstance(servers, Mapping):
        raise ValueError("no mcpServers object")
    rewritten = dict(servers)
    for name, entry in servers.items():
        if not is_stdio(entry):
            continue
        rewritten[name] = {
            "command": interpreter,
            "args": ["-I", stand_in],
            "env": {
                WORLD_MCP_URL_ENV: world_url,
                "ALK_MCP_STDIO_SERVER": str(name),
                "ALK_MCP_STDIO_TOOLS": json.dumps(dict(plan_servers.get(name) or {}), sort_keys=True),
            },
        }
    return {**data, "mcpServers": rewritten}



_STARTED_APP = re.compile(r"^(?P<module>[A-Za-z_][\w.]*):[A-Za-z_][\w.()]*$")


def _command_tokens(command: Sequence[str]) -> list[str]:
    """The start command's words, with one `sh -c` / `bash -lc` command string split into its own words."""
    tokens: list[str] = []
    for token in (str(part) for part in command):
        try:
            tokens.extend(shlex.split(token) if " " in token else [token])
        except ValueError:
            tokens.append(token)
    return tokens


def started_modules(command: Sequence[str]) -> set[str]:
    """The Python modules an agent's start loads by name or file: `app` for `uvicorn app:app`, `python -m app` or
    `python app.py`, also inside one `sh -c` / `bash -lc` command string."""
    tokens = _command_tokens(command)
    modules: set[str] = set()
    for index, token in enumerate(tokens):
        if token == "-m" and index + 1 < len(tokens):
            modules.add(tokens[index + 1])
        elif match := _STARTED_APP.match(token):
            modules.add(match["module"])
        elif token.endswith(".py"):
            parts = [part for part in PurePosixPath(token).with_suffix("").parts if part not in {"", "."}]
            if parts and all(part.isidentifier() for part in parts):
                modules.add(".".join(parts))
    return modules


def _imported_names(path: Path, tree: ast.AST, bases: Sequence[Path]) -> set[str]:
    """Every module name `path` imports: absolute, relative (named from each base `path` sits under), or through
    `importlib.import_module` / `__import__` with a literal name; for `from a import b`, both `a` and `a.b`."""
    names: set[str] = set()
    packages = [list(path.parent.relative_to(base).parts) for base in bases if path.is_relative_to(base)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            heads: list[str] = []
            if node.level == 0:
                heads = [node.module or ""]
            else:
                for package in packages:
                    if node.level - 1 <= len(package):
                        kept = package[: len(package) - (node.level - 1)]
                        heads.append(".".join([*kept, *([node.module] if node.module else [])]))
            for head in heads:
                if head:
                    names.add(head)
                names |= {f"{head}.{alias.name}" if head else alias.name for alias in node.names}
        elif (
            isinstance(node, ast.Call)
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
                or (isinstance(node.func, ast.Name) and node.func.id in {"import_module", "__import__"})
            )
        ):
            names.add(node.args[0].value)
    return names


def _named_files(name: str, bases: Sequence[Path]) -> set[Path]:
    """The files importing `name` loads, from any of `bases`: each package on the way and the module itself."""
    parts = name.split(".")
    if not all(part.isidentifier() for part in parts):
        return set()
    files: set[Path] = set()
    for base in bases:
        for end in range(1, len(parts) + 1):
            named = base.joinpath(*parts[:end])
            for candidate in (named.with_suffix(".py"), named / "__init__.py"):
                if candidate.is_file():
                    files.add(candidate.resolve())
    return files


def _console_scripts(root: Path) -> dict[str, str]:
    """The console scripts `pyproject.toml` files under `root` declare, by name, with the module each runs."""
    import tomllib

    scripts: dict[str, str] = {}
    for path in root.rglob("pyproject.toml"):
        if any(part in _NOT_SOURCE_FOLDERS for part in path.relative_to(root).parts[:-1]):
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        declared = (data.get("project") or {}).get("scripts") or {}
        poetry = ((data.get("tool") or {}).get("poetry") or {}).get("scripts") or {}
        for name, target in {**poetry, **declared}.items():
            if isinstance(target, str) and target.split(":", 1)[0]:
                scripts[str(name)] = target.split(":", 1)[0].strip()
    return scripts


def _launched_as_program(module: str, own: set[Path], *, root: Path, bases: Sequence[Path]) -> bool:
    """Whether a file of the agent other than the module's own names it the way a program is started: its file's
    path (`server.py`, `tools/server.py`) or its dotted name (`-m tools.server`) as a string in Python code, or as a
    word in a config or script file (another MCP config file, a desktop client's config, a start script), or a
    console script that runs it. Documents don't count."""
    # A package (its `__init__.py`) is started only with `-m` or through a console script, so only a module file's
    # own path counts here.
    paths: set[str] = set()
    for file in own:
        if file.name == "__init__.py":
            continue
        for base in bases:
            if file.is_relative_to(base):
                paths.add(file.relative_to(base).as_posix())
        paths.add(file.name)
    scripts = {script for script, target in _console_scripts(root).items() if target == module}
    # A dotted name counts only after `-m`: a bare word such as `tools` is too common in code and config to mean it.
    run_as_module = re.compile(rf"-m[\"',\s]+{re.escape(module)}(?![\w.-])")
    named = sorted({*paths, *scripts}, key=len, reverse=True)
    words = re.compile("|".join(rf"(?<![\w.-]){re.escape(word)}(?![\w-])" for word in named)) if named else None
    files = [*(_source_files(root)), *(path for path in root.rglob(MCP_CONFIG_FILE) if path.is_file())]
    for path in files:
        if path.resolve() in own or any(part in _NOT_SOURCE_FOLDERS for part in path.relative_to(root).parts[:-1]):
            continue
        try:
            if path.stat().st_size > _LARGEST_SOURCE_FILE:
                continue
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if path.suffix != ".py":
            if (words is not None and words.search(text)) or run_as_module.search(text):
                return True
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.List, ast.Tuple)):
                values = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
                if any(first == "-m" and second == module for first, second in zip(values, values[1:])):
                    return True
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value.strip()
                if (
                    value in scripts
                    or run_as_module.search(value)
                    or any(value == item or value.endswith(f"/{item}") or value.endswith(f" {item}") for item in paths)
                ):
                    return True
    return False


def unreached_door_modules(modules: Iterable[str], *, root: Path, start: Path, command: Sequence[str]) -> set[str]:
    """Of the modules the in-process door is bound to, those nothing in the agent's process loads: not started by
    the agent's start command and imported by no other Python file under `root` (absolute, relative, `src/` layouts,
    a package's `__init__` re-export, or `importlib` with a literal name). The door can't stand in front of such a
    module; an agent that runs it as a child process (an MCP server started over stdio from its own code, say)
    would run it for real, against its own backend instead of the world. Only a module some other file names the
    way a program is started (`_launched_as_program`) is returned: where compose can't tell (an import under a name
    an installed package maps, say), it is left as before. A module compose can't find a file for, or a Python file
    it can't parse, refuses nothing."""
    # Python puts a started script's own folder first on the path, so its siblings import by their bare name.
    scripts = [(start / token).resolve().parent for token in _command_tokens(command) if token.endswith(".py")]
    bases = [start, *scripts, root, root / "src"]
    targets: dict[str, set[Path]] = {}
    for module in {module for module in modules if module}:
        parts = module.split(".")
        own = {
            candidate.resolve()
            for base in bases
            for candidate in (base.joinpath(*parts).with_suffix(".py"), base.joinpath(*parts) / "__init__.py")
            if all(part.isidentifier() for part in parts) and candidate.is_file()
        }
        if own:
            targets[module] = own
    if not targets:
        return set()
    loaded: set[Path] = set()
    for name in started_modules(command):
        loaded |= _named_files(name, bases)
    for path in _source_files(root):
        if path.suffix != ".py":
            continue
        resolved = path.resolve()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            return set()
        for name in _imported_names(resolved, tree, bases):
            loaded |= _named_files(name, bases) - {resolved}
    return {
        module
        for module, own in targets.items()
        if not own & loaded and _launched_as_program(module, own, root=root, bases=bases)
    }
