"""The agent's prompt, read from the lines that hold it as the text it is.

A prompt written in Python is copied from its lines as the code that holds it: its quotes, the
name it is given to, the brackets around it. When the lines hold one string made only of plain
literals, the prompt is that string's text instead. Nothing is run: the text is read from the
parsed file. Anything whose text is only known when the agent runs (a name, a call, a ``{}``
in an f-string) stays as written, and so does a text holding a control character other than a
line break or a tab, or one that shows as nothing: the escape as written is safer to store and
show than the character.
"""

from __future__ import annotations

import ast
import io
import inspect
import re
import tokenize
import unicodedata
from collections.abc import Mapping, Sequence
from typing import NamedTuple

from .python_source import LARGEST_PARSED_MODULE, parsed, utf8_size

# What may stand on the named lines beside the one string, comments taken out: the name or
# argument it is given to (``instructions=``, ``PROMPT: str =``), the brackets around it and a
# comma after it.
_AROUND = re.compile(
    r"\s*(?:[A-Za-z_]\w*\s*(?::\s*[A-Za-z_][\w.\[\], ]*)?=\s*)?(?:\(\s*)*(?:\)\s*)*,?\s*"
)
_COMMENT = re.compile(r"#[^\n]*")
_PLACEHOLDER = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})")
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


def _extract_env_call(node: ast.expr) -> tuple[str | None, str | None]:
    """Return ``(env_var, default)`` for ``os.environ.get`` / ``os.getenv`` / ``os.environ[...]``."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) and len(node.values) == 2:
        env_var, default = _extract_env_call(node.values[0])
        fallback = _const_str(node.values[1])
        if env_var is not None and default is None and fallback is not None:
            return env_var, fallback
        return None, None
    if isinstance(node, ast.Subscript):
        if (
            isinstance(node.value, ast.Attribute)
            and node.value.attr == "environ"
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "os"
        ):
            env_var = _const_str(node.slice)
            if env_var:
                return env_var, None
        return None, None
    if isinstance(node, ast.Call) and _is_os_environ_get(node.func):
        env_var = _const_str(node.args[0]) if node.args else None
        if not env_var:
            return None, None
        if len(node.args) >= 2:
            return env_var, _const_str(node.args[1])
        for kw in node.keywords:
            if kw.arg == "default":
                return env_var, _const_str(kw.value)
        return env_var, None
    return None, None


def module_bindings(
    tree: ast.Module, *, env_values: Mapping[str, str] | None = None
) -> dict[str, StaticBinding]:
    """Extract top-level static string and env-default bindings without running code."""
    seen: dict[str, StaticBinding | None] = {}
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
        literal = _literal_value(rhs, None)
        if literal is not None:
            seen[name] = (
                None if _holds_a_control(literal) else StaticBinding(literal, None)
            )
            continue
        env_var, default = _extract_env_call(rhs)
        if env_var is not None:
            override = (
                env_values.get(env_var)
                if env_values is not None and isinstance(env_values.get(env_var), str)
                else None
            )
            resolved: str | None = None
            if override:
                resolved = None if _holds_a_control(override) else override
            elif default is not None:
                resolved = None if _holds_a_control(default) else default
            seen[name] = StaticBinding(resolved, env_var)
        else:
            seen[name] = None
    return {name: binding for name, binding in seen.items() if binding is not None}


def resolve_placeholders(
    texts: Sequence[str], bindings: Mapping[str, StaticBinding]
) -> list[str]:
    """Replace ``{NAME}`` placeholders using resolved static/env bindings."""
    if not bindings:
        return list(texts)

    def _replace(match: re.Match[str]) -> str:
        binding = bindings.get(match.group(1))
        if binding is None:
            return match.group(0)
        if binding.value is not None:
            return binding.value
        if binding.env_var is not None:
            return f"value set by {binding.env_var}"
        return match.group(0)

    return [_PLACEHOLDER.sub(_replace, text) for text in texts]


def plain_strings(
    tree: ast.Module,
    *,
    bindings: Mapping[str, StaticBinding] | None = None,
    env_values: Mapping[str, str] | None = None,
) -> PlainStrings:
    """Each plain string in ``tree`` once, for every part of the prompt the file holds."""
    resolved = (
        bindings if bindings is not None else module_bindings(tree, env_values=env_values)
    )
    params = inspect.signature(_plain_strings).parameters
    accepts_bindings = len(params) > 1 or any(
        param.kind
        in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        )
        for param in params.values()
    )
    found = (
        _plain_strings(tree, resolved)
        if resolved and accepts_bindings
        else _plain_strings(tree)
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
    tree: ast.Module, bindings: Mapping[str, StaticBinding] | None = None
) -> list[tuple[ast.expr, str]]:
    """Each string expression made only of plain literals, with its value, outermost only, and
    only where it stands as the text itself: not where code changes it when the agent runs (a
    method called on it, a ``%``, a call's positional argument, a ``+`` with something else).
    Nothing here recurses: a file may hold a chain of ``+`` deeper than Python's call stack."""
    found: list[tuple[ast.expr, str]] = []
    waiting: list[tuple[ast.AST, bool]] = [(tree, True)]
    while waiting:
        node, stands_alone = waiting.pop()
        if not isinstance(node, ast.expr):
            waiting.extend((child, True) for child in ast.iter_child_nodes(node))
            continue
        operands = _operands(node)
        values = [_literal_value(operand, bindings) for operand in operands]
        plain = [value for value in values if value is not None]
        if len(plain) == len(values):
            if stands_alone:
                found.append((node, "".join(plain)))
            continue
        if len(operands) > 1:
            # Joined with something else: its pieces are parts of a text only known at run time.
            waiting.extend((operand, False) for operand in operands)
        elif not isinstance(node, ast.JoinedStr):
            # An f-string with a {} in it: its pieces are not strings of their own.
            waiting.extend(_inside(node, stands_alone))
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
    node: ast.expr, bindings: Mapping[str, StaticBinding] | None = None
) -> str | None:
    """The value of one plain literal: a string, literals side by side, or an f-string whose
    placeholders all resolve from static/env bindings. None for anything else."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        pieces: list[str] = []
        for piece in node.values:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                pieces.append(piece.value)
            elif (
                bindings
                and isinstance(piece, ast.FormattedValue)
                and piece.conversion == -1
                and piece.format_spec is None
                and isinstance(piece.value, ast.Name)
            ):
                binding = bindings.get(piece.value.id)
                if binding is None or binding.value is None:
                    return None
                pieces.append(binding.value)
            else:
                return None
        return "".join(pieces)
    return None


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
