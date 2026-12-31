"""Reject demonstrably non-executable Python tool examples without importing source.

This is a negative-evidence gate, not a general static registration detector. Dynamic tools,
external packages and non-Python implementations still require runtime proof.
"""

from __future__ import annotations

import ast
import os
import re
import tokenize
from collections.abc import Iterator, Sequence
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
# Runs at contract save (under the save's path-lookup budget) and during certification; uses
# the same module size cap as bundling.
_LARGEST_TOOL_MODULE = 1024 * 1024


def contract_search_bases(contract: AgentContract, source: Path) -> list[Path]:
    """Ordered search directories inside ``source`` for resolving a contract's tool modules.

    Shared by tool certification and static tool binding so both resolve the same file.
    Checks ``workdir`` (both with ``source_subfolder`` stripped when ``source`` is already
    scoped and directly under ``source``), then ``source_subfolder`` via ``agent_folder``,
    walking up to ``source`` with each folder before its ``src/`` subdirectory.
    """
    root = source.resolve()
    starts: list[Path] = []
    runtime = contract.runtime
    if runtime is not None:
        workdir = runtime.workdir.strip().strip("/")
        subfolder = (runtime.source_subfolder or "").strip().strip("/")
        candidates_rel: list[str] = []
        if workdir:
            if subfolder and (
                workdir == subfolder or workdir.startswith(subfolder + "/")
            ):
                stripped = workdir[len(subfolder) :].lstrip("/")
                if stripped:
                    candidates_rel.append(stripped)
            candidates_rel.append(workdir)
        for rel in candidates_rel:
            if "\\" in rel or ".." in Path(rel).parts:
                continue
            try:
                candidate = (root / rel).resolve()
            except OSError:
                continue
            if candidate.is_relative_to(root) and candidate.is_dir():
                starts.append(candidate)
                break
        if subfolder:
            try:
                folder = agent_folder(root, subfolder)
            except SubfolderNotFound:
                pass
            else:
                if folder.is_dir() and folder not in starts:
                    starts.append(folder)
    if not starts:
        starts.append(root)

    bases: list[Path] = []
    seen: set[Path] = set()
    for start in starts:
        cur = start
        while True:
            for folder in (cur, cur / "src"):
                if folder not in seen:
                    seen.add(folder)
                    bases.append(folder)
            if cur == root or not cur.is_relative_to(root):
                break
            cur = cur.parent
    return bases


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


def _agent_code(root: Path, skipped: frozenset[str] | set[str] = _NOT_AGENT_CODE) -> Iterator[Path]:
    """Python files belonging to the agent itself, skipping hidden/test/venv directories and external symlinks."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name
            for name in sorted(dirnames)
            if not name.startswith(".") and name not in skipped
        ]
        current = Path(dirpath)
        try:
            charged_path(current)
        except (OSError, RuntimeError, ValueError):
            continue
        for filename in sorted(filenames):
            if not filename.endswith(".py"):
                continue
            path = current / filename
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


_SCRIPT_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_DECLARATION_SUFFIXES = (".d.ts", ".d.mts", ".d.cts")
_TS_SIBLING = {".js": ".ts", ".mjs": ".mts", ".cjs": ".cts"}
_JS_IDENT = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
_JS_MODULE_PART = re.compile(r"^[\w$@-]+$")


_REGEX_PREDECESSORS = frozenset("=([{,:!&|?;}\n")
_EXPR_KEYWORDS = frozenset(
    {
        "return",
        "typeof",
        "void",
        "delete",
        "in",
        "of",
        "instanceof",
        "new",
        "throw",
        "case",
        "do",
        "else",
        "yield",
        "await",
    }
)


def _prev_non_ws_index(text: str, pos: int) -> int:
    k = pos - 1
    while k >= 0 and text[k] in " \t":
        k -= 1
    return k


def _ident_ending_at(text: str, end: int) -> str:
    """Return the JS identifier ending right before ``end`` (exclusive), or ``""`` when property-accessed."""
    start = end
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] in "_$"):
        start -= 1
    before = start - 1
    while before >= 0 and text[before] in " \t\n":
        before -= 1
    if before >= 0 and text[before] == ".":
        return ""
    return text[start:end]


def _scan_regex_literal(text: str, start: int) -> int | None:
    """If ``text[start]`` begins a single-line JS regex literal ``/.../``, return index past closing ``/``."""
    n = len(text)
    j = start + 1
    in_class = False
    while j < n:
        cur = text[j]
        if cur == "\n":
            return None
        if cur == "\\" and j + 1 < n:
            if text[j + 1] == "\n":
                return None
            j += 2
            continue
        if cur == "[":
            in_class = True
        elif cur == "]":
            in_class = False
        elif cur == "/" and not in_class:
            return j + 1
        j += 1
    return None


def _strip_js_comments(text: str) -> str:
    """Remove // and /* */ comments while preserving string literals and newlines.

    Line endings are normalized to LF first so CRLF continuations cannot split across lines.
    Regex literals (``/.../``) after punctuation or expression-introducing keywords are skipped
    so quotes inside them never open strings; quotes immediately following a non-keyword
    identifier character (e.g. JSX apostrophes like ``Don't``) are treated as plain text; and
    unclosed single/double-quoted strings rewind so stray quotes never swallow same-line ``/*``
    or ``//`` comments. Multiline template-literal and escaped-continuation lines are indented
    after newlines so embedded text cannot forge column-0 declarations.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            if (
                i > 0
                and (text[i - 1].isalnum() or text[i - 1] in "_$")
                and _ident_ending_at(text, i) not in _EXPR_KEYWORDS
            ):
                out.append(ch)
                i += 1
                continue
            quote = ch
            buf = [ch]
            j = i + 1
            closed = False
            while j < n:
                cur = text[j]
                if cur == "\n":
                    break
                buf.append(cur)
                j += 1
                if cur == "\\" and j < n:
                    escaped = text[j]
                    buf.append(escaped)
                    if escaped == "\n":
                        buf.append(" ")
                    j += 1
                elif cur == quote:
                    closed = True
                    break
            if closed:
                out.extend(buf)
                i = j
            else:
                out.append(quote)
                i += 1
            continue
        if ch == "`":
            out.append(ch)
            i += 1
            while i < n:
                cur = text[i]
                out.append(cur)
                i += 1
                if cur == "\\" and i < n:
                    escaped = text[i]
                    out.append(escaped)
                    if escaped == "\n":
                        out.append(" ")
                    i += 1
                elif cur == "\n":
                    out.append(" ")
                elif cur == "`":
                    break
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            out.append(" ")
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    i += 2
                    break
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            continue
        if ch == "/":
            prev_idx = _prev_non_ws_index(text, i)
            if (
                prev_idx < 0
                or text[prev_idx] in _REGEX_PREDECESSORS
                or _ident_ending_at(text, prev_idx + 1) in _EXPR_KEYWORDS
            ):
                end = _scan_regex_literal(text, i)
                if end is not None:
                    out.append(text[i:end])
                    i = end
                    continue
        if ch == "\\" and i + 1 < n and text[i + 1] == "\n":
            out.append("\\\n ")
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _script_relative_paths(module: str) -> list[Path]:
    raw = module.strip()
    if not raw or "\x00" in raw or "\\" in raw or raw.startswith("/"):
        return []
    if raw.startswith("./"):
        raw = raw[2:]
    lower = raw.lower()
    if "/" in raw or lower.endswith(_SCRIPT_SUFFIXES):
        parts = raw.split("/")
        if any(
            not part or part in {".", "..", "node_modules"} or part.startswith(".")
            for part in parts
        ):
            return []
        return [Path(*parts)]
    parts = raw.split(".")
    if any(
        not part
        or part in {"node_modules"}
        or part.startswith(".")
        or not _JS_MODULE_PART.fullmatch(part)
        for part in parts
    ):
        return []
    paths = [Path(*parts)]
    if len(parts) > 1:
        # Also allow bare dotted file stems like ``weather.tool`` -> ``weather.tool.ts``.
        paths.append(Path(raw))
    return paths


def _script_file_in(candidate: Path, root: Path) -> bool:
    if candidate.name.lower().endswith(_DECLARATION_SUFFIXES):
        return False
    if not _file_in(candidate, root):
        return False
    try:
        rel = candidate.resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    if rel.name.lower().endswith(_DECLARATION_SUFFIXES):
        return False
    return not any(
        part == "node_modules" or part.startswith(".") for part in rel.parts
    )


def _script_candidates(base: Path, relative: Path) -> list[Path]:
    suffix = relative.suffix.lower()
    if suffix in _SCRIPT_SUFFIXES:
        candidates = [base / relative]
        sibling = _TS_SIBLING.get(suffix)
        if sibling is not None:
            candidates.append((base / relative).with_suffix(sibling))
        return candidates
    candidates = [
        base / relative.parent / f"{relative.name}{ext}" for ext in _SCRIPT_SUFFIXES
    ]
    candidates.extend(base / relative / f"index{ext}" for ext in _SCRIPT_SUFFIXES)
    return candidates


def _find_top_level_js_callable(
    stripped: str, name: str
) -> tuple[str, re.Match[str]] | None:
    """Locate a column-0 JS/TS declaration for ``name``, preferring concrete declarations over re-exports."""
    if not _JS_IDENT.fullmatch(name):
        return None
    escaped = re.escape(name)
    patterns: tuple[tuple[str, str], ...] = (
        (
            "function",
            rf"^(?:export[ \t]+(?:default[ \t]+)?)?(?:async[ \t]+)?function(?:[ \t]*\*)?[ \t]+{escaped}\b",
        ),
        (
            "var",
            rf"^(?:export[ \t]+)?(?:const|let|var)[ \t]+{escaped}(?:[ \t]*:[^=\n]+)?[ \t]*=",
        ),
        (
            "class",
            rf"^(?:export[ \t]+(?:default[ \t]+)?)?(?:abstract[ \t]+)?class[ \t]+{escaped}\b",
        ),
        ("var", rf"^(?:module\.)?exports\.{escaped}[ \t]*="),
        (
            "export",
            rf"^export[ \t]*\{{[^}}]*?(?<![\w$]){escaped}(?![\w$])[^}}]*?\}}",
        ),
        (
            "export",
            rf"^module\.exports[ \t]*=[ \t]*\{{[^}}]*?(?<![\w$]){escaped}(?![\w$])[^}}]*?\}}",
        ),
    )
    for kind, pat in patterns:
        match = re.search(pat, stripped, re.MULTILINE)
        if match is not None:
            return kind, match
    return None


def _declares_top_level_js_callable(stripped: str, name: str) -> bool:
    return _find_top_level_js_callable(stripped, name) is not None


def _skip_js_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos] in " \t\n\r":
        pos += 1
    return pos


def _scan_js_string(text: str, start: int) -> int:
    quote = text[start]
    n = len(text)
    i = start + 1
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "\n":
            return i
        if ch == quote:
            return i + 1
        i += 1
    return n


def _scan_js_template(text: str, start: int) -> int:
    n = len(text)
    i = start + 1
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            return i + 1
        if ch == "$" and i + 1 < n and text[i + 1] == "{":
            end = _scan_js_balanced(text, i + 1, "{", "}")
            if end is None:
                return n
            i = end
            continue
        i += 1
    return n


def _scan_js_balanced(
    text: str, start: int, open_ch: str, close_ch: str
) -> int | None:
    """Return index immediately after the matching ``close_ch`` for ``text[start] == open_ch``."""
    n = len(text)
    if start >= n or text[start] != open_ch:
        return None
    depth = 0
    i = start
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            if (
                i > 0
                and (text[i - 1].isalnum() or text[i - 1] in "_$")
                and _ident_ending_at(text, i) not in _EXPR_KEYWORDS
            ):
                i += 1
                continue
            i = _scan_js_string(text, i)
            continue
        if ch == "`":
            i = _scan_js_template(text, i)
            continue
        if ch == "/":
            prev_idx = _prev_non_ws_index(text, i)
            if (
                prev_idx < 0
                or text[prev_idx] in _REGEX_PREDECESSORS
                or _ident_ending_at(text, prev_idx + 1) in _EXPR_KEYWORDS
            ):
                end = _scan_regex_literal(text, i)
                if end is not None:
                    i = end
                    continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _scan_js_function_body(stripped: str, pos: int) -> tuple[int, int] | None:
    """Given ``pos`` right after ``function name`` (or anonymous ``function``), return ``(start, end)`` of ``{...}``."""
    n = len(stripped)
    i = _skip_js_ws(stripped, pos)
    if i < n and stripped[i] == "<":
        end = _scan_js_balanced(stripped, i, "<", ">")
        if end is None:
            return None
        i = _skip_js_ws(stripped, end)
    if i >= n or stripped[i] != "(":
        return None
    after_params = _scan_js_balanced(stripped, i, "(", ")")
    if after_params is None:
        return None
    i = _skip_js_ws(stripped, after_params)
    # Optional TS return type annotation (``: ReturnType``) before the body ``{``.
    if i < n and stripped[i] == ":":
        i += 1
        while i < n:
            ch = stripped[i]
            if ch in ("'", '"'):
                i = _scan_js_string(stripped, i)
                continue
            if ch == "`":
                i = _scan_js_template(stripped, i)
                continue
            if ch == "(":
                end = _scan_js_balanced(stripped, i, "(", ")")
                if end is None:
                    return None
                i = end
                continue
            if ch == "[":
                end = _scan_js_balanced(stripped, i, "[", "]")
                if end is None:
                    return None
                i = end
                continue
            if ch == "<":
                end = _scan_js_balanced(stripped, i, "<", ">")
                if end is None:
                    return None
                i = end
                continue
            if ch == "{":
                block_end = _scan_js_balanced(stripped, i, "{", "}")
                if block_end is None:
                    return None
                # If another ``{`` immediately follows, the first was an object return type.
                next_i = _skip_js_ws(stripped, block_end)
                if next_i < n and stripped[next_i] == "{":
                    i = next_i
                    break
                return (i, block_end)
            if ch == ";":
                return None
            i += 1
    i = _skip_js_ws(stripped, i)
    if i < n and stripped[i] == "{":
        body_end = _scan_js_balanced(stripped, i, "{", "}")
        if body_end is not None:
            return (i, body_end)
    return None


def _js_callable_body_span(
    stripped: str, kind: str, match: re.Match[str]
) -> tuple[str, tuple[int, int] | None]:
    """Classify a top-level JS declaration and locate its callable body span when it is a callable.

    Returns ``("callable", (start, end))`` for a function/arrow/class whose body could be scoped,
    ``("value", None)`` for a non-function top-level value (such as ``export const t = defineTool(...)``),
    or ``("unknown", None)`` when syntax could not be scoped (callers fail safe toward ``bound``).
    """
    n = len(stripped)
    if kind == "function":
        span = _scan_js_function_body(stripped, match.end())
        return ("callable", span) if span is not None else ("unknown", None)
    if kind == "class":
        i = match.end()
        while i < n and stripped[i] != "{":
            if stripped[i] == ";":
                return ("unknown", None)
            i += 1
        if i < n and stripped[i] == "{":
            end = _scan_js_balanced(stripped, i, "{", "}")
            if end is not None:
                return ("callable", (i, end))
        return ("unknown", None)
    if kind == "var":
        i = _skip_js_ws(stripped, match.end())
        # Function expression: ``const createTools = [async] function[*](...) { ... }``
        fn_expr = re.match(r"(?:async[ \t]+)?function(?:[ \t]*\*)?(?:[ \t]+[A-Za-z_$][\w$]*)?", stripped[i:])
        if fn_expr is not None:
            span = _scan_js_function_body(stripped, i + fn_expr.end())
            return ("callable", span) if span is not None else ("unknown", None)
        # Arrow function: ``const createTools = [async] [<T>] (...) [: Ret] => ...``
        arrow_i = i
        async_m = re.match(r"async(?=[ \t(<A-Za-z_$])[ \t]*", stripped[arrow_i:])
        if async_m is not None:
            arrow_i += async_m.end()
        if arrow_i < n and stripped[arrow_i] == "<":
            end = _scan_js_balanced(stripped, arrow_i, "<", ">")
            if end is not None:
                arrow_i = _skip_js_ws(stripped, end)
        is_arrow = False
        if arrow_i < n and stripped[arrow_i] == "(":
            after_params = _scan_js_balanced(stripped, arrow_i, "(", ")")
            if after_params is not None:
                probe = _skip_js_ws(stripped, after_params)
                if probe < n and stripped[probe] == ":":
                    # Scan past optional TS return type to ``=>``.
                    arrow_pos = stripped.find("=>", probe + 1)
                    semi_pos = stripped.find(";", probe + 1)
                    if arrow_pos != -1 and (semi_pos == -1 or arrow_pos < semi_pos):
                        probe = arrow_pos
                if stripped.startswith("=>", probe):
                    is_arrow = True
                    arrow_i = _skip_js_ws(stripped, probe + 2)
        else:
            single_param = re.match(r"[A-Za-z_$][\w$]*[ \t]*=>", stripped[arrow_i:])
            if single_param is not None:
                is_arrow = True
                arrow_i = _skip_js_ws(stripped, arrow_i + single_param.end())
        if is_arrow:
            if arrow_i < n and stripped[arrow_i] in "{([":
                pairs = {"{": "}", "(": ")", "[": "]"}
                end = _scan_js_balanced(
                    stripped, arrow_i, stripped[arrow_i], pairs[stripped[arrow_i]]
                )
                if end is not None:
                    return ("callable", (arrow_i, end))
            return ("unknown", None)
        # Non-function top-level value (e.g. ``export const verifyRequester = defineTool({...})``).
        return ("value", None)
    return ("unknown", None)


def _locate_script_file(
    root: Path, bases: Sequence[Path], module: str
) -> tuple[Path, Path] | None:
    relatives = _script_relative_paths(module)
    if not relatives:
        return None
    resolved_root = root.resolve()
    for base in bases:
        for relative in relatives:
            for candidate in _script_candidates(base, relative):
                if _script_file_in(candidate, resolved_root):
                    return candidate, candidate.resolve().relative_to(resolved_root)
    return None


def script_module_path(
    root: Path, bases: Sequence[Path], module: str
) -> Path | None:
    """Return the root-relative path of the JS/TS ``module`` under ``bases``, or ``None``."""
    found = _locate_script_file(root, bases, module)
    return found[1] if found is not None else None


def _prev_token_is_case(text: str, pos: int) -> bool:
    """Whether the non-whitespace identifier immediately preceding ``pos`` is ``case``."""
    k = pos - 1
    while k >= 0 and text[k] in " \t\n\r":
        k -= 1
    if k < 0:
        return False
    return _ident_ending_at(text, k + 1) == "case"


def _js_body_defines_tool(body: str, tool_name: str) -> bool:
    """Whether ``body`` defines ``tool_name`` as a tool (``name:``/``name =`` property, object key,
    ``defineTool(``/``tool(`` first argument, or nested declaration) — never a bare string or
    switch ``case`` label."""
    escaped = re.escape(tool_name)
    if re.search(rf"""\bname[ \t]*[:=][ \t]*(['"]){escaped}\1""", body):
        return True
    if re.search(
        rf"""\b(?:defineTool|tool|dynamicTool|createTool)[ \t]*\([ \t]*(['"]){escaped}\1""",
        body,
    ):
        return True
    for m in re.finditer(
        rf"""(?:^|[\{{,])[ \t]*((['"]){escaped}\2)[ \t]*:(?!:)""",
        body,
        re.MULTILINE,
    ):
        if not _prev_token_is_case(body, m.start(1)):
            return True
    if _JS_IDENT.fullmatch(tool_name):
        for m in re.finditer(
            rf"""(?:^|[\{{,])[ \t]*({escaped})[ \t]*:(?!:)""",
            body,
            re.MULTILINE,
        ):
            if not _prev_token_is_case(body, m.start(1)):
                return True
        if re.search(
            rf"""\b(?:async[ \t]+)?function(?:[ \t]*\*)?[ \t]+{escaped}\b""",
            body,
        ):
            return True
        if re.search(
            rf"""\b(?:const|let|var)[ \t]+{escaped}(?:[ \t]*:[^=\n]+)?[ \t]*=""",
            body,
        ):
            return True
    return False


def script_tool_site(
    root: Path,
    bases: Sequence[Path],
    module: str,
    callable_name: str,
    tool: str,
) -> tuple[str, Path, int] | None:
    """Classify where a JS/TS tool is declared in ``module``.

    Returns ``("module_level" | "inside_callable", relpath, line)`` when the site is
    statically proven, or ``None`` when the file is missing, the callable isn't top-level,
    the tool isn't defined as a tool inside the body, or syntax cannot be scoped
    (callers fail safe toward ``bound``).
    """
    cname = callable_name.strip()
    tname = tool.strip()
    if not _JS_IDENT.fullmatch(cname) or not tname:
        return None
    located = _locate_script_file(root, bases, module)
    if located is None:
        return None
    candidate, relpath = located
    text = read_module(candidate, _LARGEST_TOOL_MODULE)
    if text is None:
        return None
    stripped = _strip_js_comments(text)
    decl = _find_top_level_js_callable(stripped, cname)
    if decl is None:
        return None
    kind, match = decl
    line = stripped.count("\n", 0, match.start()) + 1
    if tname == cname:
        return ("module_level", relpath, line)
    tool_decl = _find_top_level_js_callable(stripped, tname)
    if tool_decl is not None:
        tool_line = stripped.count("\n", 0, tool_decl[1].start()) + 1
        return ("module_level", relpath, tool_line)
    tool_matches = list(
        re.finditer(rf"(?<![\w$]){re.escape(tname)}(?![\w$])", stripped)
    )
    if not tool_matches:
        return None
    shape, span = _js_callable_body_span(stripped, kind, match)
    if shape == "value":
        return ("module_level", relpath, line)
    if shape == "callable" and span is not None:
        body_start, body_end = span
        if all(
            body_start <= m.start() and m.end() <= body_end for m in tool_matches
        ) and _js_body_defines_tool(stripped[body_start:body_end], tname):
            return ("inside_callable", relpath, line)
        return None
    return None


def _locate_python_file(
    root: Path, bases: Sequence[Path], module: str
) -> tuple[Path, Path] | None:
    parts = module.strip().split(".")
    if not module.strip() or not all(part.isidentifier() for part in parts):
        return None
    resolved_root = root.resolve()
    relative = Path(*parts)
    for base in bases:
        for candidate in (
            base / relative.with_suffix(".py"),
            base / relative / "__init__.py",
        ):
            if _file_in(candidate, resolved_root):
                return candidate, candidate.resolve().relative_to(resolved_root)
    return None


_TRY_STAR = getattr(ast, "TryStar", None)
_MATCH = getattr(ast, "Match", None)
_PYTHON_TOOL_CONSTRUCTORS = frozenset(
    {
        "tool",
        "Tool",
        "StructuredTool",
        "BaseTool",
        "FunctionTool",
        "function_tool",
        "from_function",
        "as_tool",
    }
)


def _iter_module_scope_stmts(stmts: Sequence[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield statements executing at module scope (descending into ``if``/``try``/``try*``/``with``/``match``
    blocks, never into ``def`` or ``class`` bodies)."""
    compound: tuple[type, ...] = (ast.If, ast.Try, ast.With, ast.AsyncWith)
    if _TRY_STAR is not None:
        compound = (*compound, _TRY_STAR)
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, compound):
            yield from _iter_module_scope_stmts(stmt.body)
            for branch in getattr(stmt, "orelse", ()):
                yield from _iter_module_scope_stmts((branch,))
            for handler in getattr(stmt, "handlers", ()):
                yield from _iter_module_scope_stmts(handler.body)
            for final in getattr(stmt, "finalbody", ()):
                yield from _iter_module_scope_stmts((final,))
        elif _MATCH is not None and isinstance(stmt, _MATCH):
            for case in stmt.cases:
                yield from _iter_module_scope_stmts(case.body)


def _stmt_binds_name(stmt: ast.stmt, name: str) -> bool:
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return stmt.name == name
    if isinstance(stmt, ast.Assign):
        return any(name in _bound_names_in_target(target) for target in stmt.targets)
    if isinstance(stmt, ast.AnnAssign):
        return name in _bound_names_in_target(stmt.target)
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return any(
            (alias.asname or alias.name.split(".")[0]) == name for alias in stmt.names
        )
    return False


def _python_module_has_dynamic_exports(top_stmts: Sequence[ast.stmt]) -> bool:
    """Whether module scope uses ``from x import *`` or defines ``__getattr__``."""
    for stmt in top_stmts:
        if isinstance(stmt, ast.ImportFrom) and any(
            alias.name == "*" for alias in stmt.names
        ):
            return True
        if _stmt_binds_name(stmt, "__getattr__"):
            return True
    return False


def python_module_binding_status(
    root: Path, bases: Sequence[Path], module: str
) -> tuple[str, Path] | None:
    """Return ``("closed" | "dynamic", relpath)`` when Python ``module`` exists and parses cleanly.

    ``"dynamic"`` means the module has a star import (``from x import *``) or module-level
    ``__getattr__``, so absent static bindings cannot prove ``not_module_level``.
    """
    located = _locate_python_file(root, bases, module)
    if located is None:
        return None
    candidate, relpath = located
    text = read_module(candidate, _LARGEST_TOOL_MODULE)
    if text is None:
        return None
    tree = parsed(text)
    if tree is None:
        return None
    top_stmts = list(_iter_module_scope_stmts(tree.body))
    if _python_module_has_dynamic_exports(top_stmts):
        return ("dynamic", relpath)
    return ("closed", relpath)


def _call_leaf_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _python_body_defines_tool(body: Sequence[ast.stmt], tool_name: str) -> bool:
    """Whether ``body`` defines a nested ``def`` named ``tool_name`` or passes ``name="tool_name"``
    to a recognized tool-constructor call."""
    for stmt in body:
        for node in ast.walk(stmt):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == tool_name
            ):
                return True
            if (
                isinstance(node, ast.Call)
                and _call_leaf_name(node.func) in _PYTHON_TOOL_CONSTRUCTORS
                and any(
                    kw.arg == "name"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value == tool_name
                    for kw in node.keywords
                )
            ):
                return True
    return False


def _enclosing_function_defining(
    stmts: Sequence[ast.stmt], names: set[str]
) -> int | None:
    """Return the line of an enclosing ``def``/``async def`` whose body nests a definition of any name in ``names``."""
    for stmt in _iter_module_scope_stmts(stmts):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(_python_body_defines_tool(stmt.body, target) for target in names):
                return stmt.lineno
        elif isinstance(stmt, ast.ClassDef):
            for member in stmt.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if any(
                        _python_body_defines_tool(member.body, target)
                        for target in names
                    ):
                        return member.lineno
    return None


def python_tool_site(
    root: Path,
    bases: Sequence[Path],
    module: str,
    callable_name: str,
    tool: str,
) -> tuple[str, Path, int] | None:
    """Classify where a Python tool is declared in ``module`` without importing it.

    Returns ``("module_level" | "inside_callable", relpath, line)`` when statically proven,
    or ``None`` when the file is absent, unparseable, dynamically exported, or defines neither
    a top-level nor nested site.
    """
    cname = callable_name.strip()
    tname = tool.strip()
    if not cname or not tname:
        return None
    located = _locate_python_file(root, bases, module)
    if located is None:
        return None
    candidate, relpath = located
    text = read_module(candidate, _LARGEST_TOOL_MODULE)
    if text is None:
        return None
    tree = parsed(text)
    if tree is None:
        return None

    top_stmts = list(_iter_module_scope_stmts(tree.body))

    if "." in cname:
        owner, _, attr = cname.partition(".")
        if not owner.isidentifier() or not attr.isidentifier():
            return None
        for stmt in top_stmts:
            if isinstance(stmt, ast.ClassDef) and stmt.name == owner:
                for member in stmt.body:
                    if _stmt_binds_name(member, attr):
                        return ("module_level", relpath, member.lineno)
                # Inherited methods live on base classes outside this AST; fail safe toward bound.
                if stmt.bases:
                    return ("module_level", relpath, stmt.lineno)
                return None
        if _python_module_has_dynamic_exports(top_stmts):
            return None
        # Class itself nested inside a function?
        for stmt in top_stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(
                    isinstance(node, ast.ClassDef) and node.name == owner
                    for body_stmt in stmt.body
                    for node in ast.walk(body_stmt)
                ):
                    return ("inside_callable", relpath, stmt.lineno)
        return None

    if not cname.isidentifier():
        return None

    tool_is_top_level = tname.isidentifier() and any(
        _stmt_binds_name(stmt, tname) for stmt in top_stmts
    )
    for stmt in top_stmts:
        if not _stmt_binds_name(stmt, cname):
            continue
        if (
            isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            and tname != cname
            and not tool_is_top_level
            and _python_body_defines_tool(stmt.body, tname)
        ):
            return ("inside_callable", relpath, stmt.lineno)
        return ("module_level", relpath, stmt.lineno)

    if _python_module_has_dynamic_exports(top_stmts):
        return None
    enclosing_line = _enclosing_function_defining(tree.body, {cname, tname})
    if enclosing_line is not None:
        return ("inside_callable", relpath, enclosing_line)
    return None


def _may_name(key: ast.AST, name: str) -> bool:
    """Whether a namespace key is ``name``, or cannot be read (any name may be written)."""
    return not isinstance(key, ast.Constant) or key.value == name


_NAMESPACE_READS = frozenset({"get", "keys", "values", "items", "copy"})
_PATTERNS_BINDING_BY_NAME = tuple(
    kind for kind in (getattr(ast, one, None) for one in ("MatchAs", "MatchStar", "MatchMapping")) if kind is not None
)
_TYPE_ALIAS = getattr(ast, "TypeAlias", None)


# Ways a file gets hold of a module object or a module's namespace other than ``globals()`` and an import.
_MODULE_HANDLES = frozenset({"modules", "import_module", "__import__", "getmodule", "f_globals", "__globals__"})
_MODULE_WRITERS = frozenset({"__dict__", "__setattr__"})
# A test helper the agent imports can set a module's attribute too, so test directories are read for writes.
_NOT_READ_FOR_WRITES = frozenset(_NOT_AGENT_CODE - {"tests", "test"})


def _may_be_a_module(node: ast.AST) -> bool:
    """Whether an expression may be a module object. What a name or a call gives is not followed, so only an
    instance's or a class's own ``self``/``cls``/``super()`` is ruled out."""
    if isinstance(node, ast.Call):
        return not (isinstance(node.func, ast.Name) and node.func.id == "super")
    return not (isinstance(node, ast.Name) and node.id in {"self", "cls"})


def _reaches_a_module_object(tree: ast.Module) -> bool:
    """Whether the file names any way to get hold of a module object: ``sys.modules``, an import call, a frame's
    or a function's globals."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _MODULE_HANDLES:
            return True
        if isinstance(node, ast.Attribute) and node.attr in _MODULE_HANDLES:
            return True
        if isinstance(node, ast.ImportFrom) and any(alias.name in _MODULE_HANDLES for alias in node.names):
            return True
    return False


def _literal_name(key: ast.AST) -> str | bool:
    """The name a key spells, or True when it cannot be read (any name may be meant)."""
    return key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else True


def _namespace_write(use: ast.AST | None, call: ast.AST) -> str | bool:
    """What is done with a namespace (``globals()``, module-level ``vars()``/``locals()``, a ``__dict__`` or
    ``vars(x)``): False for a plain read, the name for a write under a literal key, True for anything else."""
    if isinstance(use, ast.Attribute) and use.value is call:
        return use.attr not in _NAMESPACE_READS
    if isinstance(use, ast.Subscript) and use.value is call:
        return _literal_name(use.slice) if isinstance(use.ctx, ast.Store) else False
    return not isinstance(use, ast.Compare)


def _namespace_use_may_bind(use: ast.AST | None, call: ast.AST, name: str) -> bool:
    wrote = _namespace_write(use, call)
    return wrote is True or wrote == name


def _module_object_writes(tree: ast.Module) -> tuple[bool, set[str]]:
    """Attribute writes in one file that may land on a module object: whether any is under a name that cannot be
    read, and the names that can. ``setattr`` handed on as a value and ``getattr(x, "__dict__")`` count as their
    direct forms."""
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    wrote: list[str | bool] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if not _may_be_a_module(node.value):
                continue
            if isinstance(node.ctx, ast.Store):
                wrote.append(True if node.attr == "__class__" else node.attr)
            elif node.attr == "__setattr__":
                wrote.append(True)
            elif node.attr == "__dict__":
                wrote.append(_namespace_write(parents.get(node), node))
        elif isinstance(node, ast.Name) and node.id == "setattr":
            call = parents.get(node)
            if not (isinstance(call, ast.Call) and call.func is node and len(call.args) >= 2):
                wrote.append(True)
            elif _may_be_a_module(call.args[0]):
                wrote.append(_literal_name(call.args[1]))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.args:
            if node.func.id == "vars":
                wrote.append(_namespace_write(parents.get(node), node))
            elif node.func.id == "getattr" and len(node.args) >= 2:
                key = node.args[1]
                wrote.append(isinstance(key, ast.Constant) and key.value in _MODULE_WRITERS)
    return True in wrote, {one for one in wrote if isinstance(one, str)}


def module_attribute_writes(source: Path) -> frozenset[str] | None:
    """The attribute names the agent's own code may set on a module object, over the Python files of the source
    (test directories included; hidden, virtualenv, ``site-packages`` and ``node_modules`` directories not):
    an attribute store or a ``setattr`` with a literal name on anything but ``self``/``cls``, and a literal key
    written into a ``__dict__`` or ``vars(x)``. None when any name may be set: some file names a way to reach a
    module object (``sys.modules``, an import call, a frame's or a function's globals) and some file, the same or
    another, writes under a name that cannot be read (a computed ``setattr``, ``__setattr__``, a ``__class__``
    store, a ``__dict__`` or ``vars(x)`` use that is not a plain read); or a file cannot be read or parsed.

    Read over the whole source because the write may sit in another file than the module it lands on."""
    handle = computed = False
    names: set[str] = set()
    for path in _agent_code(source.resolve(), _NOT_READ_FOR_WRITES):
        text = read_module(path, _LARGEST_TOOL_MODULE)
        tree = parsed(text) if text is not None else None
        if tree is None:
            return None
        handle = handle or _reaches_a_module_object(tree)
        any_name, named = _module_object_writes(tree)
        computed = computed or any_name
        names |= named
    return None if handle and computed else frozenset(names)


def _tree_never_binds(tree: ast.Module, module: str, name: str) -> bool:
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    package, _, leaf = module.rpartition(".")
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    scope = list(_module_scope_nodes(tree))
    # Stores of the name that bind nothing the door could wrap: a comprehension's own variable, a type alias, and
    # a plain name set to a literal.
    harmless: set[int] = set()
    for node in scope:
        if isinstance(node, ast.comprehension):
            harmless.update(id(one) for one in ast.walk(node.target))
        elif _TYPE_ALIAS is not None and isinstance(node, _TYPE_ALIAS):
            harmless.add(id(node.name))
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and isinstance(node.value, ast.Constant):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            harmless.update(id(target) for target in targets if isinstance(target, ast.Name))
    for node in scope:
        # A def or class in a loop body: `_module_scope_nodes` yields the loop, never the definition itself.
        if any(isinstance(child, definitions) and child.name == name for child in ast.iter_child_nodes(node)):
            return False
        if isinstance(node, ast.Name):
            if node.id == name and isinstance(node.ctx, ast.Store) and id(node) not in harmless:
                return False
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            # A star import may bring the name; an import of this module gives a handle to set it through.
            if isinstance(node, ast.ImportFrom):
                sibling = bool(node.level) or node.module == package
                if any(alias.name == "*" or (sibling and alias.name == leaf) for alias in node.names):
                    return False
            elif any(alias.name == module for alias in node.names):
                return False
            if _stmt_binds_name(node, name):
                return False
        elif isinstance(node, _PATTERNS_BINDING_BY_NAME):
            if name in (getattr(node, "name", None), getattr(node, "rest", None)):
                return False
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"exec", "eval"}:
                return False
            if node.func.id in {"vars", "locals"} and not node.args:
                if _namespace_use_may_bind(parents.get(node), node, name):
                    return False
    # Writes to the module's namespace bind at import from inside a function too (a registering decorator).
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            if name in node.names:
                return False
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "globals" and not node.args:
                if _namespace_use_may_bind(parents.get(node), node, name):
                    return False
    return True


def python_module_never_binds(
    root: Path, bases: Sequence[Path], module: str, name: str, written: frozenset[str] | None
) -> bool:
    """Whether the source proves that running ``module`` never leaves ``name`` as a module attribute holding
    something other than what ``python_tool_site`` read. Only then is a same-named ``def`` nested in a function the
    one object that name ever is, out of reach of a by-attribute lookup on the module. ``written`` is
    ``module_attribute_writes`` of the source.

    Anything that may bind the name refuses the proof. In the module's own file: a ``def``, ``class``, assignment,
    import, loop target, ``with ... as``, walrus or ``match`` capture of it at module scope (loop bodies included);
    a ``global`` declaration; a write to ``globals()`` (or module-level ``vars()``/``locals()``) under that key or
    a key that cannot be read, and any use of those that is not a plain read; an import of the module itself or a
    star import; a module-level ``exec`` or ``eval``. In any file of the source: what ``module_attribute_writes``
    reads. Known not to bind: a read of ``globals()``, a comprehension variable, an ``except ... as`` name, a type
    alias, a name set to a literal, and a write under another literal key.

    Also true when ``python_tool_site`` itself reads a binding of ``name`` (its verdict then stands), and false when
    the file is absent or cannot be parsed.
    """
    if not name.isidentifier():
        return False
    located = _locate_python_file(root, bases, module)
    if located is None:
        return False
    text = read_module(located[0], _LARGEST_TOOL_MODULE)
    tree = parsed(text) if text is not None else None
    if tree is None:
        return False
    if any(_stmt_binds_name(stmt, name) for stmt in _iter_module_scope_stmts(tree.body)):
        return True
    if written is None or name in written:
        return False
    return _tree_never_binds(tree, module.strip(), name)


def _iter_nested_defs(
    stmts: Sequence[ast.stmt], name: str
) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef]:
    """Yield ``def``/``async def``/``class`` nodes named ``name`` directly inside ``stmts``
    (descending into compound blocks like ``if``/``try``/``with``/``for``/``while``/``match``,
    never into other ``def`` or ``class`` bodies)."""
    compound: tuple[type, ...] = (ast.If, ast.Try, ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)
    if _TRY_STAR is not None:
        compound = (*compound, _TRY_STAR)
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name == name:
                yield stmt
            continue
        if isinstance(stmt, compound):
            yield from _iter_nested_defs(stmt.body, name)
            for branch in getattr(stmt, "orelse", ()):
                yield from _iter_nested_defs((branch,), name)
            for handler in getattr(stmt, "handlers", ()):
                yield from _iter_nested_defs(handler.body, name)
            for final in getattr(stmt, "finalbody", ()):
                yield from _iter_nested_defs((final,), name)
        elif _MATCH is not None and isinstance(stmt, _MATCH):
            for case in stmt.cases:
                yield from _iter_nested_defs(case.body, name)


def _body_defines_nested_chain(body: Sequence[ast.stmt], tail: Sequence[str]) -> bool:
    """Whether ``body`` defines a nested ``def``/``async def``/``class`` chain matching ``tail``."""
    if not tail:
        return True
    head, rest = tail[0], tail[1:]
    return any(_body_defines_nested_chain(nested.body, rest) for nested in _iter_nested_defs(body, head))


def _function_attr_may_be_written(tree: ast.Module, head: str, attr: str) -> bool:
    """Whether ``tree`` contains a dynamic write to ``head``'s attributes (``setattr``, ``__setattr__``,
    ``__dict__``, or ``vars(head)``) that may bind ``attr``."""
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == head:
            if node.attr == "__setattr__":
                return True
            if node.attr == "__dict__" and _namespace_use_may_bind(parents.get(node), node, attr):
                return True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if (
                node.func.id == "setattr"
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == head
                and _may_name(node.args[1], attr)
            ):
                return True
            if (
                node.func.id == "vars"
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == head
                and _namespace_use_may_bind(parents.get(node), node, attr)
            ):
                return True
    return False


def python_module_binds_nested_local(
    root: Path,
    bases: Sequence[Path],
    module: str,
    callable_name: str,
    written: frozenset[str] | None,
) -> bool:
    """Whether ``module`` proves that a dotted ``callable_name`` (such as ``make_db_tools.run_sql``)
    names a local nested inside an undecorated module-scope ``def`` or ``async def``, so no attribute
    lookup on the module can reach it.

    Refuses the proof when the module has dynamic exports (star imports or ``__getattr__``), when the
    head is decorated or may be rebound at module scope (assignment, class, import, loop/with/match
    target, ``global``, ``globals()``/``vars()``/``locals()`` writes, ``exec``/``eval``), when
    ``written`` (from ``module_attribute_writes``) or the module itself may write the first tail
    attribute on the head, or when no nested ``def``/``async def``/``class`` chain matching the tail
    exists inside the head function's body."""
    parts = callable_name.strip().split(".")
    if len(parts) < 2 or not all(part.isidentifier() for part in parts):
        return False
    head, tail = parts[0], parts[1:]
    if written is None or tail[0] in written:
        return False
    located = _locate_python_file(root, bases, module)
    if located is None:
        return False
    text = read_module(located[0], _LARGEST_TOOL_MODULE)
    tree = parsed(text) if text is not None else None
    if tree is None:
        return False
    top_stmts = list(_iter_module_scope_stmts(tree.body))
    if _python_module_has_dynamic_exports(top_stmts):
        return False
    head_defs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for stmt in top_stmts:
        if not _stmt_binds_name(stmt, head):
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and not stmt.decorator_list:
            head_defs.append(stmt)
        else:
            return False
    if not head_defs:
        return False
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    head_def_ids = {id(fn) for fn in head_defs}
    for node in _module_scope_nodes(tree):
        if any(
            isinstance(child, definitions) and child.name == head and id(child) not in head_def_ids
            for child in ast.iter_child_nodes(node)
        ):
            return False
        if isinstance(node, ast.Name) and node.id == head and isinstance(node.ctx, ast.Store):
            return False
        if isinstance(node, (ast.Import, ast.ImportFrom)) and _stmt_binds_name(node, head):
            return False
        if isinstance(node, _PATTERNS_BINDING_BY_NAME) and head in (
            getattr(node, "name", None),
            getattr(node, "rest", None),
        ):
            return False
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"exec", "eval"}:
                return False
            if node.func.id in {"vars", "locals"} and not node.args:
                if _namespace_use_may_bind(parents.get(node), node, head):
                    return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Global) and head in node.names:
            return False
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "globals" and not node.args:
                if _namespace_use_may_bind(parents.get(node), node, head):
                    return False
    if _function_attr_may_be_written(tree, head, tail[0]):
        return False
    return any(_body_defines_nested_chain(fn.body, tail) for fn in head_defs)


def script_module_defines(
    root: Path, bases: Sequence[Path], module: str, name: str, tool: str
) -> bool:
    """Whether the JS/TS ``module`` under ``bases`` (within ``root``) defines ``name`` at
    column 0 outside comments and references ``tool`` outside comments."""
    callable_name = name.strip()
    tool_name = tool.strip()
    if not _JS_IDENT.fullmatch(callable_name) or not tool_name:
        return False
    relatives = _script_relative_paths(module)
    if not relatives:
        return False
    resolved_root = root.resolve()
    for base in bases:
        for relative in relatives:
            for candidate in _script_candidates(base, relative):
                if not _script_file_in(candidate, resolved_root):
                    continue
                text = read_module(candidate, _LARGEST_TOOL_MODULE)
                if text is None:
                    return False
                stripped = _strip_js_comments(text)
                if not _declares_top_level_js_callable(stripped, callable_name):
                    return False
                if tool_name == callable_name:
                    return True
                return (
                    re.search(rf"(?<![\w$]){re.escape(tool_name)}(?![\w$])", stripped)
                    is not None
                )
    return False
