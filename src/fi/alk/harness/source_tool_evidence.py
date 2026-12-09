"""Reject demonstrably non-executable Python tool examples without importing source.

This is a negative-evidence gate, not a general static registration detector. Dynamic tools,
external packages and non-Python implementations still require runtime proof.
"""

from __future__ import annotations

import ast
import re
import tokenize
from collections.abc import Iterator
from pathlib import Path

from .contract import AgentContract, ToolEntry
from .python_source import (
    EscapeBudget,
    ParseBudget,
    TokenBudget,
    parsed,
    parsed_or_syntax_error,
    read_module,
)
from .runtime_selection import charged_path
from .source_folder import SubfolderNotFound, agent_folder, is_within

_NOT_AGENT_CODE = {"tests", "test", "node_modules", "site-packages", "venv", "__pycache__"}
# Certification runs in the job, not while a conversation waits, so it reads what bundling reads.
_LARGEST_TOOL_MODULE = 1024 * 1024


def _file_in(candidate: Path, root: Path) -> bool:
    """A file, resolving inside ``root``. The resolve is charged to the save's path budget: a
    module's name can be dozens of links. A name past the system's limit can't be a file."""
    try:
        return candidate.is_file() and is_within(charged_path(candidate), root)
    except (OSError, RuntimeError, ValueError):
        return False


def tool_evidence_problems(
    contract: AgentContract, source: Path, subfolder: str | None = None
) -> list[str]:
    root = source.resolve()
    bases = [root, root / "src"]
    if subfolder:
        # The run imports from the agent's folder first, so the check reads what will run.
        try:
            folder = agent_folder(root, subfolder)
        except SubfolderNotFound:
            pass  # The folder check reports this.
        else:
            bases = [folder, folder / "src", *bases]
    problems = []
    # Many entries can name one module; each is read once, and all of them under one budget.
    read: dict[Path, tuple[ast.Module, str] | None] = {}
    commented: dict[Path, list[str] | None] = {}
    budget = ParseBudget()
    tokens = TokenBudget()
    escapes = EscapeBudget(reader="tool check")
    for entry in contract.tool_entrypoints:
        if entry.mode not in {"import", "construct"} or not entry.module:
            continue
        parts = entry.module.split(".")
        if not all(part.isidentifier() for part in parts):
            continue
        module = Path(*parts)
        candidates = [
            base / relative
            for base in bases
            for relative in (module.with_suffix(".py"), module / "__init__.py")
        ]
        path = next((p for p in candidates if _file_in(p, root)), None)
        if path is None:
            continue
        if path not in read:
            text = read_module(path, escapes=escapes)
            tree = parsed(text) if text is not None and budget.spend(text) else None
            read[path] = None if tree is None else (tree, text)
        if read[path] is None:
            continue  # The actual source interpreter/package validator owns these failures.
        tree, text = read[path]
        if entry.mode == "construct" and (needed := _unbuilt_arguments(tree, entry)):
            owner = entry.callable.split(".")[0]
            problems.append(
                f"tool[{entry.tool}]:construct-needs-factory:{owner} — {owner}(...) needs {', '.join(needed)}, which "
                "nothing gives it here: the agent builds them before its session starts. Write `factory` as those "
                "steps, ending in `return {owner}(...)`: what the entrypoint does to build them, without the room, "
                "the media or the session (open the session with its tools service, build its state and client). "
                "`await` is allowed. It runs once per episode; return the agent and the session's userdata as a pair "
                "when the tools read `ctx.userdata`."
            )
        name = entry.callable.rsplit(".", 1)[-1]
        if not name.isidentifier():
            continue
        # Assignments/imports may legitimately export a callable without a function definition.
        bindings = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        bindings.update(
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
        )
        bindings.update(
            node.asname or node.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.alias)
        )
        written = re.compile(r"\b(?:async\s+)?def\s+" + re.escape(name) + r"\s*\(")
        # A comment is in the text as written, so only a file with the line is tokenized.
        if name in bindings or not written.search(text):
            continue
        if path not in commented:
            commented[path] = _comments(text, tokens)
        if commented[path] is not None and any(written.search(line) for line in commented[path]):
            problems.append(
                f"tool[{entry.tool}]:commented-only-entrypoint:{entry.module}.{entry.callable} — "
                "the named callable exists only in comments, not executable Python. Remove "
                "the example tool or supply its actual runtime binding. An agent with no "
                "custom tools must use tools=[]; do not invent a tool or backing data."
            )
    return problems


def _unbuilt_arguments(tree: ast.Module, entry: ToolEntry) -> list[str]:
    """The required parameters of a construct entry's class's own `__init__` that nothing fills when its factory is
    empty or calls it bare: past `self` and the session's userdata (named so, or typed as a `RunContext[...]` of the
    class's tools declares it), which the kit fills as LiveKit's session holds it."""
    owner = entry.callable.split(".")[0]
    if entry.factory.strip() not in ("", f"{owner}()"):
        return []
    found = next((node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == owner), None)
    init = next(
        (
            node
            for node in (found.body if found is not None else ())
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "__init__"
        ),
        None,
    )
    if init is None:
        return []
    userdata = {
        _named(node.slice)
        for node in ast.walk(found)
        if isinstance(node, ast.Subscript) and _named(node.value).endswith("RunContext")
    }
    arguments = init.args
    positional = [*arguments.posonlyargs, *arguments.args]
    required = positional[1 : len(positional) - len(arguments.defaults)] + [
        one for one, default in zip(arguments.kwonlyargs, arguments.kw_defaults) if default is None
    ]
    return [one.arg for one in required if one.arg != "userdata" and _named(one.annotation) not in userdata]


def _named(node: ast.expr | None) -> str:
    """A name as an annotation writes it: `Userdata`, `"Userdata"`, `mod.Userdata`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.rsplit(".", 1)[-1]
    return ""


def _comments(text: str, tokens: TokenBudget) -> list[str] | None:
    """The file's comments, or None past the total, which leaves the check unproven."""
    if not tokens.spend(text):
        return None
    try:
        found = tokens.tokens(text)
    except (SyntaxError, tokenize.TokenError):
        return None
    if found is None:
        return None
    return [token.string for token in found if token.type == tokenize.COMMENT]


# What a line search reads as a definition in a file that doesn't parse: a ``def`` at any depth,
# and an explicit ``name="..."``.
_DEFINED_CALLABLE = re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+([A-Za-z_]\w*)", re.MULTILINE)
_EXPLICIT_NAME = re.compile(r"""\bname\s*=\s*(['"])([^'"\\\n]+)\1""")


def _agent_code(root: Path) -> Iterator[Path]:
    """Python files belonging to the agent itself, skipping hidden/test/venv directories and external symlinks."""
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).parts[:-1]
        if any(part.startswith(".") or part in _NOT_AGENT_CODE for part in parts):
            continue
        if not _file_in(path, root):
            continue
        yield path


def defined_tool_names(source: Path) -> set[str]:
    """Names the source's own Python code defines a callable or an explicit tool name for."""
    root = source.resolve()
    names: set[str] = set()
    for path in _agent_code(root):
        text = read_module(path, _LARGEST_TOOL_MODULE)
        if text is None:
            continue
        tree = parsed_or_syntax_error(text)
        if isinstance(tree, SyntaxError):
            # A file the kit's own Python can't parse still defines its tools: a line search
            # finds them, and a name too many only keeps a tool from being rejected.
            names.update(_DEFINED_CALLABLE.findall(text))
            names.update(match.group(2) for match in _EXPLICIT_NAME.finditer(text))
            continue
        if tree is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
            elif (
                isinstance(node, ast.keyword)
                and node.arg == "name"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                names.add(node.value.value)
    return names


def _module_tree(source: Path, module: str) -> ast.Module | None:
    """Parse ``module`` from ``source`` (the source root, then its ``src/``), or None if absent or unparseable."""
    parts = module.split(".")
    if not module or not all(part.isidentifier() for part in parts):
        return None
    root = source.resolve()
    relative = Path(*parts)
    for base in (root, root / "src"):
        for candidate in (
            base / relative.with_suffix(".py"),
            base / relative / "__init__.py",
        ):
            if not _file_in(candidate, root):
                continue
            text = read_module(candidate, _LARGEST_TOOL_MODULE)
            return parsed(text) if text is not None else None
    return None


def module_defines_top_level_function(source: Path, module: str, name: str) -> bool:
    """Whether the dotted ``module``, found the way the run imports it (the source root, then its
    ``src/``), defines ``name`` as a module-level ``def`` or ``async def``.

    Only a module-level function is bound by its bare name, which is what the in-run tool watcher wraps;
    a method, a nested function or a name that appears only in a string or comment is not.
    """
    if not name.isidentifier():
        return False
    tree = _module_tree(source, module)
    if tree is None:
        return False
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        for node in tree.body
    )


_ADK_AGENT_CLASSES = frozenset(
    {"Agent", "LlmAgent", "SequentialAgent", "ParallelAgent", "LoopAgent"}
)


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else None
    return None


def _bound_names_in_target(target: ast.expr) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for elt in target.elts:
            names.update(_bound_names_in_target(elt))
        return names
    if isinstance(target, ast.Starred):
        return _bound_names_in_target(target.value)
    return set()


def _rebound_in_compound_stmt(stmt: ast.stmt) -> set[str]:
    """Names bound inside a module-level compound statement (without entering nested def/class scopes)."""
    names: set[str] = set()
    stack: list[ast.AST] = [stmt]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_bound_names_in_target(target))
        elif isinstance(node, ast.AnnAssign):
            names.update(_bound_names_in_target(node.target))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            names.update(_bound_names_in_target(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    names.update(_bound_names_in_target(item.optional_vars))
        for field in ("body", "orelse", "finalbody"):
            stack.extend(getattr(node, field, ()))
        for handler in getattr(node, "handlers", ()):
            if handler.name:
                names.add(handler.name)
            stack.extend(handler.body)
        for case in getattr(node, "cases", ()):
            stack.extend(case.body)
    return names


_DEF_NAME = re.compile(r"\bdef[ \t]+([^\W\d]\w*)[ \t]*\(")


def _module_adk_bindings(
    tree: ast.Module,
) -> tuple[dict[str, str], set[str], dict[str, ast.expr | None]]:
    """Collect unshadowed top-level ``google.adk`` imports and single-assignment bindings in one pass.

    A binding maps to ``None`` once it is defined by anything other than a single top-level ``Name = expr``
    (or annotated ``Name: T = expr``), or whenever it is rebound anywhere in module scope.
    """
    aliases: dict[str, str] = {}
    bare_modules: set[str] = set()
    bindings: dict[str, ast.expr | None] = {}

    def invalidate(name: str) -> None:
        aliases.pop(name, None)
        if name == "google":
            bare_modules.clear()
        bindings[name] = None

    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            is_adk = (
                stmt.level == 0
                and bool(stmt.module)
                and (stmt.module == "google.adk" or stmt.module.startswith("google.adk."))
            )
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                bound = alias.asname or alias.name
                invalidate(bound)
                if is_adk:
                    aliases[bound] = f"{stmt.module}.{alias.name}"
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                is_adk = alias.name == "google.adk" or alias.name.startswith("google.adk.")
                if alias.asname:
                    invalidate(bound)
                    if is_adk:
                        aliases[bound] = alias.name
                elif is_adk:
                    aliases.pop("google", None)
                    bindings[bound] = None
                    bare_modules.add(alias.name)
                elif not (alias.name == "google" or alias.name.startswith("google.")):
                    invalidate(bound)
                else:
                    bindings[bound] = None
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                for name in _bound_names_in_target(target):
                    aliases.pop(name, None)
                    if name == "google":
                        bare_modules.clear()
                    if isinstance(target, ast.Name) and name not in bindings:
                        bindings[name] = stmt.value
                    else:
                        bindings[name] = None
        elif isinstance(stmt, ast.AnnAssign):
            for name in _bound_names_in_target(stmt.target):
                aliases.pop(name, None)
                if name == "google":
                    bare_modules.clear()
                if (
                    isinstance(stmt.target, ast.Name)
                    and stmt.value is not None
                    and name not in bindings
                ):
                    bindings[name] = stmt.value
                else:
                    bindings[name] = None
        elif isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            invalidate(stmt.name)
        else:
            for name in _rebound_in_compound_stmt(stmt):
                invalidate(name)
    for node in _module_scope_nodes(tree):
        if isinstance(node, ast.NamedExpr):
            invalidate(node.target.id)
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            invalidate(node.target.id)
    return aliases, bare_modules, bindings


def _module_scope_nodes(tree: ast.Module) -> Iterator[ast.AST]:
    """Yield AST nodes evaluated in module scope, skipping nested function/class/lambda bodies."""
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _resolve_adk_call(
    node: ast.expr, aliases: dict[str, str], bare_modules: set[str]
) -> str | None:
    if not isinstance(node, ast.Call):
        return None
    dotted = _dotted_name(node.func)
    if not dotted:
        return None
    head, sep, tail = dotted.partition(".")
    if head in aliases:
        return f"{aliases[head]}.{tail}" if sep else aliases[head]
    if any(dotted.startswith(f"{module}.") for module in bare_modules):
        return dotted
    return None


def _adk_agent_name(
    node: ast.expr, aliases: dict[str, str], bare_modules: set[str]
) -> str | None:
    resolved = _resolve_adk_call(node, aliases, bare_modules)
    if not resolved or not resolved.startswith("google.adk."):
        return None
    if resolved.rpartition(".")[2] not in _ADK_AGENT_CLASSES:
        return None
    assert isinstance(node, ast.Call)
    for kw in node.keywords:
        if (
            kw.arg == "name"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
            and kw.value.value
        ):
            return kw.value.value
    return None


def _adk_agent_tool_target(
    node: ast.expr, aliases: dict[str, str], bare_modules: set[str]
) -> ast.expr | None:
    resolved = _resolve_adk_call(node, aliases, bare_modules)
    if not resolved or not resolved.startswith("google.adk.tools."):
        return None
    if resolved.rpartition(".")[2] != "AgentTool":
        return None
    assert isinstance(node, ast.Call)
    for kw in node.keywords:
        if kw.arg == "agent":
            return kw.value
    return node.args[0] if node.args else None


def _adk_agent_tool_names(tree: ast.Module) -> set[str]:
    """Literal ADK sub-agent names exposed via module-scope ``google.adk`` ``AgentTool`` in ``tree``.

    Only resolves top-level bindings assigned once (rebound names are discarded) or inline ``Agent(...)`` calls.
    shortcut: an ``AgentTool`` wrapping an agent imported from another module is rejected until a real source needs it.
    """
    aliases, bare_modules, bindings = _module_adk_bindings(tree)
    if not aliases and not bare_modules:
        return set()

    exposed: set[str] = set()
    for node in _module_scope_nodes(tree):
        target = _adk_agent_tool_target(node, aliases, bare_modules)
        if target is None:
            continue
        expr = bindings.get(target.id) if isinstance(target, ast.Name) else target
        if expr is None:
            continue
        agent_name = _adk_agent_name(expr, aliases, bare_modules)
        if agent_name is not None:
            exposed.add(agent_name)
    return exposed


def adk_agent_tool_names(source: Path) -> frozenset[str]:
    """Tool names uniquely exposed in ``source`` as a ``google.adk`` ``AgentTool`` sub-agent and
    not defined as a Python function anywhere in ``source``."""
    root = source.resolve()
    defined_defs: set[str] = set()
    counts: dict[str, int] = {}
    for path in _agent_code(root):
        text = read_module(path, _LARGEST_TOOL_MODULE)
        if text is None:
            # shortcut: fail closed when any agent Python file cannot be read or exceeds
            # _LARGEST_TOOL_MODULE, because we cannot prove it contains neither a `def <tool>(`
            # nor a duplicate AgentTool exposure for the same tool name.
            return frozenset()
        defined_defs.update(_DEF_NAME.findall(text))
        if "AgentTool" not in text:
            continue
        tree = parsed(text)
        if tree is None:
            continue
        for name in _adk_agent_tool_names(tree):
            counts[name] = counts.get(name, 0) + 1
    return frozenset(
        name
        for name, count in counts.items()
        if count == 1 and name.isidentifier() and name not in defined_defs
    )


def exposes_adk_agent_tool(source: Path, tool: str) -> bool:
    """Whether ``source`` uniquely exposes an ADK sub-agent named ``tool`` through ``AgentTool`` and defines no
    Python function with that name."""
    if not tool.isidentifier():
        return False
    return tool in adk_agent_tool_names(source)
