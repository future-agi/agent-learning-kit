"""Reject demonstrably non-executable Python tool examples without importing source.

This is a negative-evidence gate, not a general static registration detector. Dynamic tools,
external packages and non-Python implementations still require runtime proof.
"""

from __future__ import annotations

import ast
import re
import tokenize
from collections.abc import Sequence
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


def defined_tool_names(source: Path) -> set[str]:
    """Names the source's own Python code defines a callable or an explicit tool name for."""
    root = source.resolve()
    names: set[str] = set()
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).parts[:-1]
        if any(part.startswith(".") or part in _NOT_AGENT_CODE for part in parts):
            continue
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


def module_defines_top_level_function(source: Path, module: str, name: str) -> bool:
    """Whether the dotted ``module``, found the way the run imports it (the source root, then its
    ``src/``), defines ``name`` as a module-level ``def`` or ``async def``.

    Only a module-level function is bound by its bare name, which is what the in-run tool watcher wraps;
    a method, a nested function or a name that appears only in a string or comment is not.
    """
    parts = module.split(".")
    if (
        not module
        or not all(part.isidentifier() for part in parts)
        or not name.isidentifier()
    ):
        return False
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
            tree = parsed(text) if text is not None else None
            if tree is None:
                return False
            return any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == name
                for node in tree.body
            )
    return False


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


def _declares_top_level_js_callable(stripped: str, name: str) -> bool:
    escaped = re.escape(name)
    patterns = (
        rf"^(?:export[ \t]+(?:default[ \t]+)?)?(?:async[ \t]+)?function(?:[ \t]*\*)?[ \t]+{escaped}\b",
        rf"^(?:export[ \t]+)?(?:const|let|var)[ \t]+{escaped}(?:[ \t]*:[^=\n]+)?[ \t]*=",
        rf"^(?:export[ \t]+(?:default[ \t]+)?)?(?:abstract[ \t]+)?class[ \t]+{escaped}\b",
        rf"^export[ \t]*\{{[^}}]*?(?<![\w$]){escaped}(?![\w$])[^}}]*?\}}",
        rf"^(?:module\.)?exports\.{escaped}[ \t]*=",
        rf"^module\.exports[ \t]*=[ \t]*\{{[^}}]*?(?<![\w$]){escaped}(?![\w$])[^}}]*?\}}",
    )
    return any(re.search(pat, stripped, re.MULTILINE) for pat in patterns)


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
