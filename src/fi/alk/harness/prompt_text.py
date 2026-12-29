"""The agent's prompt, read from the lines that hold it as the text it is.

A prompt written in Python is copied from its lines as the code that holds it: its quotes, the
name it is given to, the brackets around it. When the lines hold one string made only of plain
literals — or an f-string whose ``{NAME}`` placeholders all resolve to single-bound, unshadowed,
non-credential module constants or environment defaults — the prompt is that string's text instead.
Nothing is run: the text is read from the parsed file. Anything whose text is only known when the
agent runs (a shadowed, dynamically rebound, or unknown name, a call, a format spec) stays as
written, and so does a text holding a control character other than a line break or a tab, or one
that shows as nothing: the escape as written is safer to store and show than the character.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
import unicodedata
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from ..providers.agent import _string_value as _render_prompt_expr
from .model_citation import names_a_credential
from .python_source import LARGEST_PARSED_MODULE, parsed, utf8_size

# What may stand on the named lines beside the one string, comments taken out: the name or
# argument it is given to (``instructions=``, ``PROMPT: str =``), the brackets around it and a
# comma after it.
_AROUND = re.compile(
    r"\s*(?:[A-Za-z_]\w*\s*(?::\s*[A-Za-z_][\w.\[\], ]*)?=\s*)?(?:\(\s*)*(?:\)\s*)*,?\s*"
)
_COMMENT = re.compile(r"#[^\n]*")
_PLACEHOLDER = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})")
_ANY_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")
# Characters that reorder how text is shown, or that show as nothing, so what a reader sees
# isn't what the model reads: the bidi controls, the zero-width space, the word joiner and the
# invisible operators, the byte order mark, the line and paragraph separators, the Mongolian vowel
# separator, the deprecated format controls and the interlinear annotation marks. The tag block
# (U+E0000 to U+E007F) is checked by range. The zero-width joiner and non-joiner are kept: emoji
# and many scripts need them.
_UNSEEN = frozenset(
    "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
    "\u200b\u2060\u2061\u2062\u2063\u2064\ufeff\u2028\u2029\u180e"
    "\u206a\u206b\u206c\u206d\u206e\u206f\ufff9\ufffa\ufffb"
)
_TAGS = range(0xE0000, 0xE0080)
# Bound resolved string expansion so repeated placeholders cannot blow up memory or bypass
# the 1 MiB prompt budget.
_MAX_RESOLVED_STRING_BYTES = 1024 * 1024
_MAX_TOTAL_RESOLVED_BYTES = 1024 * 1024


def python_tree(lines: list[str]) -> ast.Module | None:
    """The file's syntax tree, numbered as ``lines`` are, or None: too large to parse here, a
    lone carriage return (which Python counts as a line end and the copy does not), or a file
    this Python can't parse."""
    if any("\r" in line for line in lines):
        return None
    text = "\n".join(lines)
    if utf8_size(text) > LARGEST_PARSED_MODULE:
        return None
    return parsed(text)


class StaticBinding(NamedTuple):
    """A module-level string or environment-variable binding resolved statically."""

    value: str | None
    env_var: str | None


class PlainStrings(NamedTuple):
    """A file's strings made only of plain literals, walked once, and the strings each line
    holds part of."""

    found: list[tuple[ast.expr, str]]
    by_line: dict[int, list[int]]
    # By index in ``found``: how a string is quoted, read once for all the parts inside it.
    quoted: dict[int, str | None]


def _const_str(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_os_environ_get(func: ast.expr) -> bool:
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr == "getenv" and isinstance(func.value, ast.Name):
        return func.value.id == "os"
    if func.attr == "get" and isinstance(func.value, ast.Attribute):
        return (
            func.value.attr == "environ"
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "os"
        )
    return False


def _extract_env_call(node: ast.expr) -> tuple[str | None, str | None, bool]:
    """Return ``(env_var, default, fallback_on_empty)`` for ``os.environ.get`` /
    ``os.getenv`` / ``os.environ[...]`` (and ``or`` fallbacks)."""
    if (
        isinstance(node, ast.BoolOp)
        and isinstance(node.op, ast.Or)
        and len(node.values) == 2
    ):
        env_var, default, _ = _extract_env_call(node.values[0])
        fallback = _const_str(node.values[1])
        if env_var is not None and default is None and fallback is not None:
            return env_var, fallback, True
        return None, None, False
    if isinstance(node, ast.Subscript):
        if (
            isinstance(node.value, ast.Attribute)
            and node.value.attr == "environ"
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "os"
        ):
            env_var = _const_str(node.slice)
            if env_var:
                return env_var, None, False
        return None, None, False
    if isinstance(node, ast.Call) and _is_os_environ_get(node.func):
        env_var = _const_str(node.args[0]) if node.args else None
        if not env_var:
            return None, None, False
        if len(node.args) >= 2:
            return env_var, _const_str(node.args[1]), False
        for kw in node.keywords:
            if kw.arg == "default":
                return env_var, _const_str(kw.value), False
        return env_var, None, False
    return None, None, False


_SCOPE_NODES = (
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
)


def _bound_names_in_scope(
    nodes: Sequence[ast.AST], *, include_self_defs: bool = True
) -> dict[str, int]:
    """Count every binding/mutation of a name within one lexical scope (without descending into
    nested function/class/comprehension scopes)."""
    counts: dict[str, int] = {}

    def bump(name: str | None) -> None:
        if name:
            counts[name] = counts.get(name, 0) + 1

    waiting: list[ast.AST] = list(nodes)
    while waiting:
        node = waiting.pop()
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bump(node.id)
            continue
        if isinstance(node, ast.AugAssign):
            if isinstance(node.target, ast.Name):
                # Count twice so any augmented assignment disqualifies a single-bind constant.
                bump(node.target.id)
                bump(node.target.id)
            waiting.append(node.value)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                bump(bound)
            continue
        if isinstance(node, ast.ExceptHandler):
            if node.name:
                bump(node.name)
            waiting.extend(node.body)
            if node.type is not None:
                waiting.append(node.type)
            continue
        if isinstance(node, ast.MatchAs):
            if node.name:
                bump(node.name)
            if node.pattern is not None:
                waiting.append(node.pattern)
            continue
        if isinstance(node, ast.MatchStar):
            if node.name:
                bump(node.name)
            continue
        if isinstance(node, ast.MatchMapping):
            if node.rest:
                bump(node.rest)
            waiting.extend(node.keys)
            waiting.extend(node.patterns)
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if include_self_defs:
                bump(node.name)
            # Decorators and defaults/bases run in the enclosing scope; the body is its own scope.
            waiting.extend(node.decorator_list)
            if isinstance(node, ast.ClassDef):
                waiting.extend(node.bases)
                waiting.extend(node.keywords)
            else:
                waiting.extend(node.args.defaults)
                waiting.extend(d for d in node.args.kw_defaults if d is not None)
            continue
        if isinstance(node, ast.Lambda):
            waiting.extend(node.args.defaults)
            waiting.extend(d for d in node.args.kw_defaults if d is not None)
            continue
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # Comprehension loop targets stay local, but PEP 572 walrus targets bind in
            # the enclosing scope.
            comp_waiting: list[ast.AST] = list(ast.iter_child_nodes(node))
            while comp_waiting:
                sub = comp_waiting.pop()
                if isinstance(
                    sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
                ):
                    continue
                if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
                    bump(sub.target.id)
                comp_waiting.extend(ast.iter_child_nodes(sub))
            continue
        waiting.extend(ast.iter_child_nodes(node))
    return counts


def _global_declared_names(tree: ast.Module) -> set[str]:
    declared: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            declared.update(node.names)
    return declared


def _scope_shadowed_names(node: ast.AST) -> frozenset[str]:
    """Names bound locally inside a function, class, lambda, or comprehension scope."""
    names: set[str] = set()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        args = node.args
        for arg in (
            *args.posonlyargs,
            *args.args,
            *args.kwonlyargs,
            *(a for a in (args.vararg, args.kwarg) if a is not None),
        ):
            names.add(arg.arg)
        body: Sequence[ast.AST] = (
            [node.body] if isinstance(node, ast.Lambda) else node.body
        )
        names.update(_bound_names_in_scope(body))
    elif isinstance(node, ast.ClassDef):
        names.update(_bound_names_in_scope(node.body))
    elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        for gen in node.generators:
            for sub in ast.walk(gen.target):
                if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                    names.add(sub.id)
    return frozenset(names)


def module_bindings(
    tree: ast.Module, *, env_values: Mapping[str, str] | None = None
) -> dict[str, StaticBinding]:
    """Extract top-level static string and env-default bindings bound exactly once at module
    level, skipping credential-named variables and env vars."""
    module_counts = _bound_names_in_scope(tree.body)
    if "*" in module_counts:
        return {}
    globals_declared = _global_declared_names(tree)
    resolved_bindings: dict[str, StaticBinding] = {}
    for stmt in tree.body:
        name: str | None = None
        rhs: ast.expr | None = None
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            name, rhs = stmt.targets[0].id, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            name, rhs = stmt.target.id, stmt.value
        if name is None or rhs is None:
            continue
        if module_counts.get(name, 0) != 1 or name in globals_declared:
            continue
        if names_a_credential(name):
            continue
        literal = _literal_value(rhs, None)
        if literal is not None:
            if not _holds_a_control(literal):
                resolved_bindings[name] = StaticBinding(literal, None)
            continue
        env_var, default, fallback_on_empty = _extract_env_call(rhs)
        if env_var is not None:
            if names_a_credential(env_var) or _holds_a_control(env_var):
                continue
            override: str | None = None
            if (
                env_values is not None
                and env_var in env_values
                and isinstance(env_values[env_var], str)
            ):
                override = env_values[env_var]
            resolved: str | None = None
            if override is not None and not (fallback_on_empty and override == ""):
                resolved = None if _holds_a_control(override) else override
            elif default is not None:
                resolved = None if _holds_a_control(default) else default
            resolved_bindings[name] = StaticBinding(resolved, env_var)
    return resolved_bindings


def placeholder_names(text: str) -> set[str]:
    """Return identifier names appearing inside ``{NAME}`` placeholders in ``text``."""
    return set(_ANY_PLACEHOLDER.findall(text))


def _overlaps_any(
    start: int | None, end: int | None, ranges: Sequence[tuple[int, int]]
) -> bool:
    if start is None:
        return False
    node_end = start if end is None else end
    return any(start <= r_end and node_end >= r_start for r_start, r_end in ranges)


def cited_fstring_names(
    tree: ast.Module,
    ranges: Sequence[tuple[int, int]],
    bindings: Mapping[str, StaticBinding],
) -> tuple[set[str], set[str]]:
    """Return ``(resolved, excluded)`` names referenced on cited 1-indexed line ``ranges``
    (``(start, end)`` pairs), walking ``tree`` once."""
    if not ranges:
        return set(), set()
    resolved: set[str] = set()
    excluded: set[str] = set()
    waiting: list[tuple[ast.AST, frozenset[str]]] = [(tree, frozenset())]
    while waiting:
        node, shadowed = waiting.pop()
        if isinstance(node, ast.JoinedStr):
            node_start = getattr(node, "lineno", None)
            node_end = getattr(node, "end_lineno", None)
            if node_end is None:
                node_end = node_start
            if _overlaps_any(node_start, node_end, ranges):
                for piece in node.values:
                    if not isinstance(piece, ast.FormattedValue):
                        continue
                    piece_start = getattr(piece, "lineno", None)
                    if piece_start is None:
                        piece_start = node_start
                    piece_end = getattr(piece, "end_lineno", None)
                    if piece_end is None:
                        piece_end = node_end
                    if not _overlaps_any(piece_start, piece_end, ranges):
                        continue
                    if (
                        piece.conversion == -1
                        and piece.format_spec is None
                        and isinstance(piece.value, ast.Name)
                    ):
                        name = piece.value.id
                        if name in bindings and name not in shadowed:
                            resolved.add(name)
                        else:
                            excluded.add(name)
                    else:
                        for sub in ast.walk(piece):
                            if isinstance(sub, ast.Name) and isinstance(
                                sub.ctx, ast.Load
                            ):
                                excluded.add(sub.id)
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            node_start = getattr(node, "lineno", None)
            node_end = getattr(node, "end_lineno", None)
            if _overlaps_any(node_start, node_end, ranges):
                excluded.update(placeholder_names(node.value))
            continue
        child_shadowed = (
            shadowed | _scope_shadowed_names(node)
            if isinstance(node, _SCOPE_NODES)
            else shadowed
        )
        waiting.extend((child, child_shadowed) for child in ast.iter_child_nodes(node))
    return resolved, excluded


def resolve_placeholders(
    texts: Sequence[str],
    bindings: Mapping[str, StaticBinding] | Sequence[Mapping[str, StaticBinding]],
) -> list[str]:
    """Replace ``{NAME}`` placeholders using resolved static/env bindings.

    ``bindings`` may be a single mapping applied to every entry in ``texts``, or a
    sequence of per-text mappings aligned with ``texts``."""
    if isinstance(bindings, Mapping):
        if not bindings:
            return list(texts)
        per_text: Sequence[Mapping[str, StaticBinding]] | None = None
        shared: Mapping[str, StaticBinding] = bindings
    else:
        if len(bindings) != len(texts):
            raise ValueError("per-text bindings length must match texts length")
        if not any(bindings):
            return list(texts)
        per_text = bindings
        shared = {}

    out: list[str] = []
    total_bytes = 0
    for index, text in enumerate(texts):
        text_bindings = per_text[index] if per_text is not None else shared
        if not text_bindings:
            out.append(text)
            continue
        remaining = min(
            _MAX_RESOLVED_STRING_BYTES, _MAX_TOTAL_RESOLVED_BYTES - total_bytes
        )
        pieces: list[str] = []
        pos = 0
        running_bytes = 0
        changed = False
        exceeded = False
        for match in _PLACEHOLDER.finditer(text):
            if match.start() > pos:
                chunk = text[pos : match.start()]
                running_bytes += utf8_size(chunk)
                if running_bytes > remaining:
                    exceeded = True
                    break
                pieces.append(chunk)
            binding = text_bindings.get(match.group(1))
            if binding is None:
                replacement = match.group(0)
            elif binding.value is not None:
                replacement = binding.value
                changed = True
            elif binding.env_var is not None:
                replacement = f"value set by {binding.env_var}"
                changed = True
            else:
                replacement = match.group(0)
            running_bytes += utf8_size(replacement)
            if running_bytes > remaining:
                exceeded = True
                break
            pieces.append(replacement)
            pos = match.end()
        if not exceeded and changed and pos < len(text):
            tail = text[pos:]
            running_bytes += utf8_size(tail)
            if running_bytes > remaining:
                exceeded = True
            else:
                pieces.append(tail)
        if exceeded or not changed:
            out.append(text)
            continue
        total_bytes += running_bytes
        out.append("".join(pieces))
    return out


def plain_strings(
    tree: ast.Module,
    *,
    bindings: Mapping[str, StaticBinding] | None = None,
    env_values: Mapping[str, str] | None = None,
    allow_dynamic_concat: bool = False,
) -> PlainStrings:
    """Each plain string in ``tree`` once, for every part of the prompt the file holds.

    When ``allow_dynamic_concat`` is true, expressions that combine static string literals with
    dynamic calls or references (such as ``_load_skill(...)`` in a ``+`` chain or ``sep.join``)
    are also rendered cleanly instead of returning ``None``.
    """
    resolved = (
        bindings if bindings is not None else module_bindings(tree, env_values=env_values)
    )
    found = _plain_strings(
        tree, resolved, allow_dynamic_concat=allow_dynamic_concat
    )
    by_line: dict[int, list[int]] = {}
    for index, (node, _) in enumerate(found):
        # The outermost strings don't overlap, so the lines they cover add up to about the
        # file's own.
        for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
            by_line.setdefault(line, []).append(index)
    return PlainStrings(found, by_line, {})


def prompt_text(
    lines: list[str], start: int, end: int, strings: PlainStrings
) -> str | None:
    """The text on lines ``start``-``end`` (counted from 1) when they hold one string made only
    of plain literals, or lie wholly inside one plain multi-line string; None to keep them as
    written."""
    overlapping: set[int] = set()
    for line in range(start, end + 1):
        overlapping.update(strings.by_line.get(line, ()))
        if len(overlapping) > 1:
            return None
    if len(overlapping) != 1:
        return None
    index = overlapping.pop()
    node, value = strings.found[index]
    if start <= node.lineno and node.end_lineno <= end:
        text = value if _only_around(lines, start, end, node) else None
    elif node.lineno < start and end < node.end_lineno:
        if index not in strings.quoted:
            strings.quoted[index] = _one_triple_quoted(lines, node)
        prefix = strings.quoted[index]
        if prefix is None:
            return None
        # Inside the string, with none of its quote marks on the lines: they are text already,
        # unless an escape would change them (a raw string has none).
        text = "\n".join(lines[start - 1 : end])
        if "\\" in text and "r" not in prefix:
            return None
    else:
        return None
    return None if text is None or _holds_a_control(text) else text


def _holds_a_control(text: str) -> bool:
    """Whether ``text`` holds a character a store or a page can't be trusted with: a control
    character other than a line break or a tab (NUL among them), half of a surrogate pair, or one
    that reorders how text is shown or shows as nothing."""
    return any(
        character in _UNSEEN
        or ord(character) in _TAGS
        or (unicodedata.category(character) in ("Cc", "Cs") and character not in "\n\t")
        for character in text
    )


def _plain_strings(
    tree: ast.Module,
    bindings: Mapping[str, StaticBinding] | None = None,
    *,
    allow_dynamic_concat: bool = False,
) -> list[tuple[ast.expr, str]]:
    """Each string expression made only of plain literals, with its value, outermost only, and
    only where it stands as the text itself: not where code changes it when the agent runs (a
    method called on it, a ``%``, a call's positional argument, a ``+`` with something else).
    When ``allow_dynamic_concat`` is true, standalone prompt expressions mixing static string
    literals with dynamic calls/references (e.g. ``_load_skill(...)``) are rendered cleanly.
    Nothing here recurses: a file may hold a chain of ``+`` deeper than Python's call stack."""
    found: list[tuple[ast.expr, str]] = []
    total_resolved_bytes = 0
    cap_reached = False
    waiting: list[tuple[ast.AST, bool, frozenset[str]]] = [(tree, True, frozenset())]
    while waiting:
        node, stands_alone, shadowed = waiting.pop()
        if not isinstance(node, ast.expr):
            child_shadowed = (
                shadowed | _scope_shadowed_names(node)
                if isinstance(node, _SCOPE_NODES)
                else shadowed
            )
            waiting.extend(
                (child, True, child_shadowed)
                for child in reversed(list(ast.iter_child_nodes(node)))
            )
            continue
        active_bindings = None if cap_reached or not stands_alone else bindings
        operands = _operands(node)
        used_binding = False
        chain_bytes = 0
        values: list[str] = []
        all_plain = True
        for operand in operands:
            remaining = min(
                _MAX_RESOLVED_STRING_BYTES - chain_bytes,
                _MAX_TOTAL_RESOLVED_BYTES - total_resolved_bytes - chain_bytes,
            )
            val, resolved_from_binding, hit_cap = _literal_value_with_flag(
                operand, active_bindings, shadowed, max_bytes=remaining
            )
            if (
                val is None
                and not hit_cap
                and len(operands) > 1
                and active_bindings
                and isinstance(operand, ast.Name)
                and operand.id not in shadowed
            ):
                binding = active_bindings.get(operand.id)
                if binding is not None and binding.value is not None:
                    if utf8_size(binding.value) > remaining:
                        hit_cap = True
                    else:
                        val = binding.value
                        resolved_from_binding = True
            if hit_cap:
                cap_reached = True
                all_plain = False
                break
            if val is None:
                all_plain = False
                break
            if resolved_from_binding:
                used_binding = True
            chain_bytes += utf8_size(val)
            if used_binding and (
                chain_bytes > _MAX_RESOLVED_STRING_BYTES
                or total_resolved_bytes + chain_bytes > _MAX_TOTAL_RESOLVED_BYTES
            ):
                cap_reached = True
                all_plain = False
                break
            values.append(val)
        if all_plain:
            if stands_alone:
                joined = "".join(values)
                if used_binding:
                    total_resolved_bytes += chain_bytes
                found.append((node, joined))
            continue
        if (
            allow_dynamic_concat
            and stands_alone
            and not cap_reached
            and (
                len(operands) > 1
                or isinstance(node, (ast.JoinedStr, ast.Call))
            )
        ):
            dyn_used_binding = False
            dyn_binding_bytes = 0
            dyn_hit_cap = False

            def _resolve_name(name: str) -> str | None:
                nonlocal dyn_used_binding, dyn_binding_bytes, dyn_hit_cap
                if not active_bindings or name in shadowed or dyn_hit_cap:
                    return None
                binding = active_bindings.get(name)
                if binding is None or binding.value is None:
                    return None
                size = utf8_size(binding.value)
                remaining_budget = min(
                    _MAX_RESOLVED_STRING_BYTES - dyn_binding_bytes,
                    _MAX_TOTAL_RESOLVED_BYTES - total_resolved_bytes - dyn_binding_bytes,
                )
                if size > remaining_budget:
                    dyn_hit_cap = True
                    return None
                dyn_used_binding = True
                dyn_binding_bytes += size
                return binding.value

            rendered = _render_prompt_expr(node, resolver=_resolve_name)
            if dyn_hit_cap:
                cap_reached = True
            elif rendered is not None:
                rendered_bytes = utf8_size(rendered)
                if (
                    rendered_bytes <= _MAX_RESOLVED_STRING_BYTES
                    and total_resolved_bytes + rendered_bytes <= _MAX_TOTAL_RESOLVED_BYTES
                ):
                    if dyn_used_binding:
                        total_resolved_bytes += rendered_bytes
                    found.append((node, rendered))
                    continue
        if len(operands) > 1:
            # Joined with something else: its pieces are parts of a text only known at run time.
            waiting.extend(
                (operand, False, shadowed)
                for operand in reversed(operands)
                if not isinstance(operand, (ast.Constant, ast.JoinedStr))
            )
        elif not isinstance(node, ast.JoinedStr):
            # An f-string with a {} in it: its pieces are not strings of their own.
            child_shadowed = (
                shadowed | _scope_shadowed_names(node)
                if isinstance(node, _SCOPE_NODES)
                else shadowed
            )
            waiting.extend(
                (child, child_stands_alone, child_shadowed)
                for child, child_stands_alone in reversed(_inside(node, stands_alone))
            )
    return found


def _inside(node: ast.expr, stands_alone: bool) -> list[tuple[ast.AST, bool]]:
    """What ``node`` holds, each with whether a plain string there stands as the text itself;
    ``stands_alone`` is whether ``node`` itself does."""
    if isinstance(node, ast.Attribute):
        return [(node.value, False)]
    if isinstance(node, ast.Subscript):
        # A slice or an index takes part of the text.
        return [(node.value, False), (node.slice, False)]
    if isinstance(node, ast.BinOp):
        # Only a ``+`` chain is read as one string (``_operands``); any other operator, ``%``
        # among them, changes the text.
        return [(node.left, False), (node.right, False)]
    if isinstance(node, ast.Call):
        return [
            (node.func, False),
            *((argument, False) for argument in node.args),
            *((keyword, True) for keyword in node.keywords),
        ]
    if isinstance(node, (ast.IfExp, ast.BoolOp, ast.NamedExpr)):
        # One of its branches is the text, so it is changed when the whole is.
        return [(child, stands_alone) for child in ast.iter_child_nodes(node)]
    return [(child, True) for child in ast.iter_child_nodes(node)]


def _operands(node: ast.expr) -> list[ast.expr]:
    """What a chain of ``+`` joins, in order; the node alone when it isn't one."""
    operands: list[ast.expr] = []
    waiting = [node]
    while waiting:
        one = waiting.pop()
        if isinstance(one, ast.BinOp) and isinstance(one.op, ast.Add):
            waiting.extend((one.right, one.left))
        else:
            operands.append(one)
    return operands


def _literal_value(
    node: ast.expr,
    bindings: Mapping[str, StaticBinding] | None = None,
    shadowed: frozenset[str] = frozenset(),
) -> str | None:
    """The value of one plain literal: a string, literals side by side, or an f-string whose
    placeholders all resolve from static/env bindings. None for anything else."""
    value, _, _ = _literal_value_with_flag(node, bindings, shadowed)
    return value


def _literal_value_with_flag(
    node: ast.expr,
    bindings: Mapping[str, StaticBinding] | None = None,
    shadowed: frozenset[str] = frozenset(),
    *,
    max_bytes: int = _MAX_RESOLVED_STRING_BYTES,
) -> tuple[str | None, bool, bool]:
    if isinstance(node, ast.Constant):
        return (
            (node.value, False, False)
            if isinstance(node.value, str)
            else (None, False, False)
        )
    if isinstance(node, ast.JoinedStr):
        pieces: list[str] = []
        used_binding = False
        running_bytes = 0
        for piece in node.values:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                running_bytes += utf8_size(piece.value)
                if used_binding and running_bytes > max_bytes:
                    return None, True, True
                pieces.append(piece.value)
            elif (
                bindings
                and isinstance(piece, ast.FormattedValue)
                and piece.conversion == -1
                and piece.format_spec is None
                and isinstance(piece.value, ast.Name)
                and piece.value.id not in shadowed
            ):
                binding = bindings.get(piece.value.id)
                if binding is None or binding.value is None:
                    return None, False, False
                used_binding = True
                running_bytes += utf8_size(binding.value)
                if running_bytes > max_bytes:
                    return None, True, True
                pieces.append(binding.value)
            else:
                return None, False, False
        return "".join(pieces), used_binding, False
    return None, False, False


def _column(line: str, offset: int) -> int:
    """The character a parser's UTF-8 byte ``offset`` on ``line`` falls at."""
    return len(line.encode("utf-8", "surrogatepass")[:offset].decode("utf-8", "ignore"))


def _only_around(lines: list[str], start: int, end: int, node: ast.expr) -> bool:
    """Whether the named lines hold nothing beside the string but what ``_AROUND`` allows."""
    first, last = node.lineno - 1, node.end_lineno - 1
    before = lines[first][: _column(lines[first], node.col_offset)]
    after = lines[last][_column(lines[last], node.end_col_offset) :]
    rest = "\n".join([*lines[start - 1 : first], before, after, *lines[last + 1 : end]])
    if "'" in rest or '"' in rest:
        # Another string, or part of one.
        return False
    return _AROUND.fullmatch(_COMMENT.sub("", rest)) is not None


def _one_triple_quoted(lines: list[str], node: ast.expr) -> str | None:
    """The lower-cased prefix of ``node`` when it is written as one triple-quoted literal, neither
    bytes nor an f-string; None otherwise."""
    if not isinstance(node, ast.Constant):
        return None
    first, last = node.lineno - 1, node.end_lineno - 1
    written = "\n".join(
        [
            lines[first][_column(lines[first], node.col_offset) :],
            *lines[first + 1 : last],
            lines[last][: _column(lines[last], node.end_col_offset)],
        ]
    )
    try:
        tokens = [
            token
            for token in tokenize.generate_tokens(io.StringIO(written).readline)
            if token.type
            not in (tokenize.NL, tokenize.NEWLINE, tokenize.ENDMARKER, tokenize.COMMENT)
        ]
    except (tokenize.TokenError, SyntaxError):
        return None
    if len(tokens) != 1 or tokens[0].type != tokenize.STRING:
        return None
    body = tokens[0].string.lstrip("rRuU")
    if not body.startswith(('"""', "'''")):
        return None
    return tokens[0].string[: len(tokens[0].string) - len(body)].lower()
