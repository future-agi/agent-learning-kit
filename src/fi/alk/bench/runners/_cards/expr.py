"""Exact arithmetic expression parser, normalizer, evaluator, and checker for card arithmetic.

Portions adapted from FineEnvs ``08-math-environments/scott-wu-math`` (Apache-2.0).

An answer is an arithmetic expression over the dealt card values using only
``+``, ``-``, ``*``, ``/``, and parentheses (e.g. ``(13 - 12 + 11 - 10 + 7) * 9 * 5 * 5``).
Every dealt card must be used exactly once (checked as a value multiset).
Division is exact rational arithmetic (``fractions.Fraction``), so intermediate
fractions are allowed (e.g. ``8 / (3 - 8 / 3) = 24``). Unary ``+``/``-``, powers,
floats, identifiers, function calls, and digit concatenation are rejected.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Union

Tree = Union[int, tuple[str, Any, Any]]

OPS: tuple[str, ...] = ("+", "-", "*", "/")
_PRECEDENCE: dict[str, int] = {"+": 1, "-": 1, "*": 2, "/": 2}
_AST_OPS: dict[type[ast.operator], str] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
}
_LETTERS: dict[str, str] = {"A": "1", "J": "11", "Q": "12", "K": "13"}
MAX_LENGTH: int = 400

# 30-entry Unicode operator, bracket, and whitespace translation table covering
# all upstream FineEnvs translations plus fullwidth square/curly brackets.
UNICODE_SYMBOL_MAP: dict[str, str] = {
    "×": "*",
    "x": "*",
    "X": "*",
    "·": "*",
    "∙": "*",
    "⋅": "*",
    "∗": "*",
    "＊": "*",
    "÷": "/",
    "／": "/",
    "∕": "/",
    "＋": "+",
    "−": "-",
    "–": "-",
    "—": "-",
    "－": "-",
    "[": "(",
    "]": ")",
    "{": "(",
    "}": ")",
    "（": "(",
    "）": ")",
    "［": "(",
    "］": ")",
    "｛": "(",
    "｝": ")",
    "\u00a0": " ",  # no-break space
    "\u2009": " ",  # thin space
    "\u202f": " ",  # narrow no-break space
    "\u3000": " ",  # ideographic space
}
_SYMBOLS = str.maketrans(UNICODE_SYMBOL_MAP)
_CARD_LETTER_RE = re.compile(r"\b([AJQK])\b")


class ExpressionError(ValueError):
    """Raised when a card arithmetic expression is malformed or uses disallowed syntax."""


def apply(op: str, a: Fraction, b: Fraction) -> Fraction:
    """Apply one binary arithmetic operator over exact rationals."""
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if op == "/":
        if b == 0:
            raise ZeroDivisionError("division by zero")
        return a / b
    raise ExpressionError(f"unsupported operator {op!r}")


def evaluate(tree: Tree) -> Fraction:
    """Evaluate a parsed expression tree exactly using ``fractions.Fraction``."""
    if isinstance(tree, int):
        return Fraction(tree)
    op, left, right = tree
    return apply(op, evaluate(left), evaluate(right))


def leaves(tree: Tree) -> list[int]:
    """Return all integer leaf values in left-to-right order."""
    if isinstance(tree, int):
        return [tree]
    return leaves(tree[1]) + leaves(tree[2])


def to_text(tree: Tree, pretty: bool = False) -> str:
    """Render an expression tree with minimal parentheses."""
    symbols = (
        {"+": "+", "-": "−", "*": "×", "/": "÷"} if pretty else {o: o for o in OPS}
    )

    def _walk(node: Tree) -> tuple[str, int]:
        if isinstance(node, int):
            return str(node), 3
        op, left, right = node
        prec = _PRECEDENCE[op]
        ltext, lprec = _walk(left)
        rtext, rprec = _walk(right)
        if lprec < prec:
            ltext = f"({ltext})"
        if rprec < prec or (rprec == prec and op in "-/"):
            rtext = f"({rtext})"
        return f"{ltext} {symbols[op]} {rtext}", prec

    return _walk(tree)[0]


def fmt(value: Fraction) -> str:
    """Format an exact rational as an integer string or ``num/den``."""
    return (
        str(value.numerator)
        if value.denominator == 1
        else f"{value.numerator}/{value.denominator}"
    )


def steps(tree: Tree) -> list[str]:
    """Format the solution step-by-step, one binary operation per line."""
    lines: list[str] = []

    def _walk(node: Tree) -> Fraction:
        if isinstance(node, int):
            return Fraction(node)
        op, left, right = node
        a, b = _walk(left), _walk(right)
        value = apply(op, a, b)
        sym = {"+": "+", "-": "−", "*": "×", "/": "÷"}[op]
        lines.append(f"{fmt(a)} {sym} {fmt(b)} = {fmt(value)}")
        return value

    _walk(tree)
    return lines


def normalize(text: str) -> str:
    """Normalize unicode operators/brackets, keep LHS of first ``=``, map A/J/Q/K."""
    normalized = text.strip().translate(_SYMBOLS).replace("**", "^")
    # Keep left-hand side of first '=' (e.g. "(3 + 5) * 3 = 24").
    if "=" in normalized:
        normalized = normalized.split("=", 1)[0]
    # Translate card face letters as standalone tokens only.
    normalized = _CARD_LETTER_RE.sub(lambda m: _LETTERS[m.group(1)], normalized)
    return normalized.strip()


def parse(text: str) -> Tree:
    """Parse an expression via ``ast.parse(mode='eval')`` whitelist walk.

    Admits ONLY non-negative integer constants, binary ``+ - * /``, and parentheses.
    Rejects unary ``+``/``-``, floats, powers (``**`` / ``^``), identifiers, calls,
    booleans, empty input, and expressions longer than ``MAX_LENGTH`` characters.
    """
    if not isinstance(text, str) or not text.strip():
        raise ExpressionError("empty expression")
    if len(text) > MAX_LENGTH:
        raise ExpressionError(f"expression longer than {MAX_LENGTH} characters")
    source = normalize(text)
    if not source:
        raise ExpressionError("empty expression")
    if "^" in source:
        raise ExpressionError("powers are not allowed")
    try:
        node = ast.parse(source, mode="eval").body
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise ExpressionError(f"not an arithmetic expression: {source!r}") from exc

    def _build(n: ast.AST) -> Tree:
        if isinstance(n, ast.Constant) and type(n.value) is int and n.value >= 0:
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _AST_OPS:
            return (_AST_OPS[type(n.op)], _build(n.left), _build(n.right))
        if isinstance(n, ast.UnaryOp):
            raise ExpressionError(
                "unary minus or plus is not allowed; every card must be combined with a binary operator"
            )
        if isinstance(n, ast.Constant):
            raise ExpressionError(
                f"only whole card values are allowed, not {n.value!r}"
            )
        raise ExpressionError(
            f"only + - * / and parentheses are allowed (found {type(n).__name__})"
        )

    return _build(node)


@dataclass
class Check:
    """Structured result of checking one candidate card arithmetic expression."""

    expression: str
    parsed: bool = False
    uses_all_cards: bool = False
    value: Fraction | None = None
    exact: bool = False
    error: str | None = None
    missing: list[int] = field(default_factory=list)
    extra: list[int] = field(default_factory=list)
    canonical: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "expression": self.expression,
            "parsed": self.parsed,
            "uses_all_cards": self.uses_all_cards,
            "value": None if self.value is None else fmt(self.value),
            "exact": self.exact,
            "error": self.error,
            "missing": list(self.missing),
            "extra": list(self.extra),
            "canonical": self.canonical,
        }


def check(expression: str, card_values: Sequence[int], target: int) -> Check:
    """Parse, multiset-check cards, and exact-rational evaluate an expression."""
    result = Check(expression=expression)
    try:
        tree = parse(expression)
    except ExpressionError as exc:
        result.error = str(exc)
        return result
    result.parsed = True
    result.canonical = to_text(tree)
    used = Counter(leaves(tree))
    have = Counter(int(v) for v in card_values)
    result.missing = sorted((have - used).elements())
    result.extra = sorted((used - have).elements())
    result.uses_all_cards = not result.missing and not result.extra
    try:
        result.value = evaluate(tree)
    except ZeroDivisionError:
        result.error = "division by zero"
        return result
    if not result.uses_all_cards:
        parts: list[str] = []
        if result.missing:
            parts.append("unused cards " + ", ".join(map(str, result.missing)))
        if result.extra:
            parts.append(
                "numbers that are not cards on the table "
                + ", ".join(map(str, result.extra))
            )
        result.error = "; ".join(parts)
        return result
    result.exact = result.value == target
    return result


__all__ = [
    "MAX_LENGTH",
    "OPS",
    "UNICODE_SYMBOL_MAP",
    "Check",
    "ExpressionError",
    "Tree",
    "apply",
    "check",
    "evaluate",
    "fmt",
    "leaves",
    "normalize",
    "parse",
    "steps",
    "to_text",
]
