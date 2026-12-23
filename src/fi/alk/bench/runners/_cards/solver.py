"""Complete solver for card arithmetic hands up to 9 cards.

Portions adapted from FineEnvs ``08-math-environments/scott-wu-math`` (Apache-2.0).

Every expression tree splits the dealt cards at its root into two non-empty groups,
where the smaller group has at most half the cards. The search enumerates every value
reachable by a group of at most half the cards and asks the remaining cards for the
completing value under the six rearrangements of the four binary operators:
``target - v``, ``v - target``, ``target + v``, ``target / v``, ``target * v``,
and ``v / target``.

Recursing until ``<= 4`` cards remain (where all reachable values are cached via
``lru_cache``) makes the search complete for up to 9 cards. Two passes run within
``time_limit``: first keeping all intermediate values non-negative integers, then
allowing arbitrary exact rational intermediates. Every returned tree is verified
through ``expr.py`` before being returned.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from fractions import Fraction
from functools import lru_cache
from itertools import combinations
from typing import Any

from .expr import Tree, check, evaluate, leaves, to_text

CanonicalTree = tuple[Any, ...]

LOOKUP_SIZE: int = 4
# Every multiset of up to 4 values in 1..13 across both passes is 4,758 entries.
CACHE_SIZE: int = 8_192
_COUNT_SMALL_SIZE: int = 3
_COUNT_CACHE_SIZE: int = 4_096


class CardSolverTimeoutError(TimeoutError):
    """Raised when the card solver exceeds its wall-clock ``time_limit``.

    Distinct from returning ``None``, which strictly means the search exhausted
    every combination and proved the deal mathematically unsolvable.
    """


Timeout = CardSolverTimeoutError


def _reach(
    values: tuple[int, ...], integers: bool, deadline: float | None = None
) -> dict[Fraction, Tree]:
    """Return all values reachable by ``values`` with one expression tree each."""
    if len(values) <= LOOKUP_SIZE:
        return _reach_small(values, integers)
    return _combine(values, integers, deadline)


@lru_cache(maxsize=CACHE_SIZE)
def _reach_small(values: tuple[int, ...], integers: bool) -> dict[Fraction, Tree]:
    return _combine(values, integers, None)


def _combine(
    values: tuple[int, ...], integers: bool, deadline: float | None
) -> dict[Fraction, Tree]:
    if len(values) == 1:
        return {Fraction(values[0]): values[0]}
    out: dict[Fraction, Tree] = {}
    n = len(values)
    seen: set[tuple[int, ...]] = set()
    for k in range(1, n // 2 + 1):
        for idx in combinations(range(n), k):
            left = tuple(values[i] for i in idx)
            if left in seen:
                continue
            seen.add(left)
            right = tuple(v for i, v in enumerate(values) if i not in idx)
            if k * 2 == n and right in seen and right != left:
                continue
            lr = _reach(left, integers, deadline)
            rr = _reach(right, integers, deadline)
            for a, ta in lr.items():
                if deadline is not None and time.monotonic() > deadline:
                    raise Timeout
                for b, tb in rr.items():
                    _add(out, a + b, ("+", ta, tb), integers)
                    _add(out, a * b, ("*", ta, tb), integers)
                    _add(out, a - b, ("-", ta, tb), integers)
                    _add(out, b - a, ("-", tb, ta), integers)
                    if b:
                        _add(out, a / b, ("/", ta, tb), integers)
                    if a:
                        _add(out, b / a, ("/", tb, ta), integers)
    return out


def _add(
    out: dict[Fraction, Tree], value: Fraction, tree: Tree, integers: bool
) -> None:
    if integers and (value.denominator != 1 or value < 0):
        return
    out.setdefault(value, tree)


class _Search:
    def __init__(self, integers: bool, deadline: float | None) -> None:
        self.integers = integers
        self.deadline = deadline
        self.failed: set[tuple[Fraction, tuple[int, ...]]] = set()

    def solve(self, target: Fraction, values: tuple[int, ...]) -> Tree | None:
        if len(values) <= LOOKUP_SIZE:
            return _reach(values, self.integers).get(target)
        key = (target, values)
        if key in self.failed:
            return None
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise CardSolverTimeoutError("card solver exceeded wall-clock time_limit")
        n = len(values)
        seen: set[tuple[int, ...]] = set()
        for k in range(1, n // 2 + 1):
            for idx in combinations(range(n), k):
                group = tuple(values[i] for i in idx)
                if group in seen:
                    continue
                seen.add(group)
                rest = tuple(v for i, v in enumerate(values) if i not in idx)
                for v, tv in _reach(group, self.integers, self.deadline).items():
                    for need, build in self._needs(target, v, tv):
                        if self.integers and (need.denominator != 1 or need < 0):
                            continue
                        found = self.solve(need, rest)
                        if found is not None:
                            return build(found)
        self.failed.add(key)
        return None

    @staticmethod
    def _needs(
        target: Fraction, v: Fraction, tv: Tree
    ) -> Iterator[tuple[Fraction, Callable[[Tree], Tree]]]:
        yield target - v, lambda r: ("+", tv, r)
        yield v - target, lambda r: ("-", tv, r)
        yield target + v, lambda r: ("-", r, tv)
        if v:
            yield target / v, lambda r: ("*", tv, r)
            yield target * v, lambda r: ("/", r, tv)
        if target and v:
            yield v / target, lambda r: ("/", tv, r)


def _canon_merge_additive(
    left: CanonicalTree, right: CanonicalTree, *, subtract: bool
) -> CanonicalTree:
    pos: list[CanonicalTree] = []
    neg: list[CanonicalTree] = []
    if left[0] == "+":
        pos.extend(left[1])
        neg.extend(left[2])
    else:
        pos.append(left)
    if right[0] == "+":
        if subtract:
            pos.extend(right[2])
            neg.extend(right[1])
        else:
            pos.extend(right[1])
            neg.extend(right[2])
    else:
        if subtract:
            neg.append(right)
        else:
            pos.append(right)
    pos.sort()
    neg.sort()
    return ("+", tuple(pos), tuple(neg))


def _canon_merge_multiplicative(
    left: CanonicalTree, right: CanonicalTree, *, divide: bool
) -> CanonicalTree:
    num: list[CanonicalTree] = []
    den: list[CanonicalTree] = []
    if left[0] == "*":
        num.extend(left[1])
        den.extend(left[2])
    else:
        num.append(left)
    if right[0] == "*":
        if divide:
            num.extend(right[2])
            den.extend(right[1])
        else:
            num.extend(right[1])
            den.extend(right[2])
    else:
        if divide:
            den.append(right)
        else:
            num.append(right)
    num.sort()
    den.sort()
    return ("*", tuple(num), tuple(den))


def _canon_op(op: str, left: CanonicalTree, right: CanonicalTree) -> CanonicalTree:
    if op == "+":
        return _canon_merge_additive(left, right, subtract=False)
    if op == "-":
        return _canon_merge_additive(left, right, subtract=True)
    if op == "*":
        return _canon_merge_multiplicative(left, right, divide=False)
    if op == "/":
        return _canon_merge_multiplicative(left, right, divide=True)
    raise ValueError(f"unsupported operator {op!r}")


def canonicalize_tree(tree: Tree) -> CanonicalTree:
    """Canonicalize an expression tree modulo commutativity and associativity of +,- and *,/."""
    if isinstance(tree, int):
        return ("N", int(tree))
    op, left, right = tree
    return _canon_op(op, canonicalize_tree(left), canonicalize_tree(right))


@lru_cache(maxsize=_COUNT_CACHE_SIZE)
def _reach_all_small(values: tuple[int, ...]) -> dict[Fraction, frozenset[CanonicalTree]]:
    """Return every value reachable by ``values`` (len <= 3) with all canonical trees."""
    if len(values) == 1:
        return {Fraction(values[0]): frozenset({("N", values[0])})}
    out: dict[Fraction, set[CanonicalTree]] = {}
    n = len(values)
    seen: set[tuple[int, ...]] = set()
    for k in range(1, n // 2 + 1):
        for idx in combinations(range(n), k):
            left = tuple(values[i] for i in idx)
            if left in seen:
                continue
            seen.add(left)
            right = tuple(v for i, v in enumerate(values) if i not in idx)
            if k * 2 == n and right in seen and right != left:
                continue
            lr = _reach_all_small(left)
            rr = _reach_all_small(right)
            for a, tas in lr.items():
                for b, tbs in rr.items():
                    for ta in tas:
                        for tb in tbs:
                            out.setdefault(a + b, set()).add(_canon_op("+", ta, tb))
                            out.setdefault(a * b, set()).add(_canon_op("*", ta, tb))
                            out.setdefault(a - b, set()).add(_canon_op("-", ta, tb))
                            out.setdefault(b - a, set()).add(_canon_op("-", tb, ta))
                            if b:
                                out.setdefault(a / b, set()).add(_canon_op("/", ta, tb))
                            if a:
                                out.setdefault(b / a, set()).add(_canon_op("/", tb, ta))
    return {val: frozenset(trees) for val, trees in out.items()}


def _inverse_ops(target: Fraction, v: Fraction) -> Iterator[tuple[Fraction, str, bool]]:
    """Yield ``(need, op, left_first)`` such that ``op(v, need)==target`` or ``op(need, v)==target``."""
    yield target - v, "+", True
    yield v - target, "-", True
    yield target + v, "-", False
    if v:
        yield target / v, "*", True
        yield target * v, "/", False
    if target and v:
        yield v / target, "/", True


def _collect_canonical_solutions(
    target: Fraction,
    values: tuple[int, ...],
    cap: int,
    deadline: float | None,
    out: set[CanonicalTree],
) -> None:
    if len(out) >= cap:
        return
    if deadline is not None and time.monotonic() > deadline:
        raise CardSolverTimeoutError("card solution counter exceeded wall-clock time_limit")
    n = len(values)
    if n <= _COUNT_SMALL_SIZE:
        for ct in _reach_all_small(values).get(target, ()):
            out.add(ct)
            if len(out) >= cap:
                return
        return

    seen: set[tuple[int, ...]] = set()
    for k in range(1, n // 2 + 1):
        for idx in combinations(range(n), k):
            left = tuple(values[i] for i in idx)
            if left in seen:
                continue
            seen.add(left)
            right = tuple(v for i, v in enumerate(values) if i not in idx)
            if k * 2 == n and right in seen and right != left:
                continue
            lr = _reach_all_small(left)
            if len(right) <= _COUNT_SMALL_SIZE:
                rr = _reach_all_small(right)
                for v, left_trees in lr.items():
                    if deadline is not None and time.monotonic() > deadline:
                        raise CardSolverTimeoutError(
                            "card solution counter exceeded wall-clock time_limit"
                        )
                    if target == 0 and v == 0:
                        for rv, right_trees in rr.items():
                            for tl in left_trees:
                                for tr in right_trees:
                                    out.add(_canon_op("*", tl, tr))
                                    if rv:
                                        out.add(_canon_op("/", tl, tr))
                                    if len(out) >= cap:
                                        return
                    for need, op, left_first in _inverse_ops(target, v):
                        right_trees = rr.get(need)
                        if not right_trees:
                            continue
                        for tl in left_trees:
                            for tr in right_trees:
                                ct = (
                                    _canon_op(op, tl, tr)
                                    if left_first
                                    else _canon_op(op, tr, tl)
                                )
                                out.add(ct)
                                if len(out) >= cap:
                                    return
            else:
                right_reach = _reach_small(right, False) if len(right) <= LOOKUP_SIZE else None
                for v, left_trees in lr.items():
                    if deadline is not None and time.monotonic() > deadline:
                        raise CardSolverTimeoutError(
                            "card solution counter exceeded wall-clock time_limit"
                        )
                    for need, op, left_first in _inverse_ops(target, v):
                        if right_reach is not None and need not in right_reach:
                            continue
                        sub: set[CanonicalTree] = set()
                        _collect_canonical_solutions(need, right, cap, deadline, sub)
                        if not sub:
                            continue
                        for tl in left_trees:
                            for tr in sub:
                                ct = (
                                    _canon_op(op, tl, tr)
                                    if left_first
                                    else _canon_op(op, tr, tl)
                                )
                                out.add(ct)
                                if len(out) >= cap:
                                    return


def count_solutions(
    cards: Sequence[int],
    target: int,
    cap: int = 50,
    *,
    time_limit: float | None = None,
) -> int:
    """Count distinct canonical expression trees reaching ``target`` (capped at ``cap``).

    Commutative and associative variants (e.g. ``a + b`` vs ``b + a``, ``(a + b) + c`` vs
    ``a + (b + c)``) are canonicalized so they count as a single solution.
    """
    raw_values = [int(v) for v in cards]
    if not raw_values or cap <= 0:
        return 0
    ordered = tuple(sorted(raw_values))
    goal = Fraction(int(target))
    deadline = (
        time.monotonic() + float(time_limit) if time_limit is not None else None
    )
    found: set[CanonicalTree] = set()
    _collect_canonical_solutions(goal, ordered, int(cap), deadline, found)
    return min(int(cap), len(found))


def solve_integer_only(
    values: Sequence[int], target: int, time_limit: float | None = 2.0
) -> Tree | None:
    """Solve ``(values, target)`` allowing ONLY non-negative integer intermediates."""
    raw_values = [int(v) for v in values]
    if not raw_values:
        return None
    ordered = tuple(sorted(raw_values))
    goal = Fraction(int(target))
    deadline = (
        time.monotonic() + float(time_limit) if time_limit is not None else None
    )
    tree = _Search(True, deadline).solve(goal, ordered)
    if tree is not None:
        if evaluate(tree) != goal or sorted(leaves(tree)) != list(ordered):
            raise AssertionError(
                f"integer solver self-check failed: tree={tree!r} target={target} values={raw_values}"
            )
    return tree


def requires_fraction(
    cards: Sequence[int], target: int, *, time_limit: float | None = 2.0
) -> bool:
    """Return True iff ``(cards, target)`` has NO integer-only solution but HAS a rational solution."""
    raw_values = [int(v) for v in cards]
    if not raw_values:
        return False
    ordered = tuple(sorted(raw_values))
    goal = Fraction(int(target))
    deadline = (
        time.monotonic() + float(time_limit) if time_limit is not None else None
    )
    int_tree = _Search(True, deadline).solve(goal, ordered)
    if int_tree is not None:
        return False
    rat_tree = _Search(False, deadline).solve(goal, ordered)
    return rat_tree is not None


def solve(
    values: Sequence[int], target: int, time_limit: float | None = 2.0
) -> Tree | None:
    """Return a verified expression tree using every card once to make ``target``, or ``None``.

    - Returns ``None`` ONLY when both passes exhaust every combination and prove the
      deal unsolvable.
    - Raises :class:`CardSolverTimeoutError` if ``time_limit`` is set and expires before
      search finishes (never misreporting a slow CPU timeout as unsolvable).
    - Pass ``time_limit=None`` for an unlimited exhaustive search (used at mint/seal time).
    """
    raw_values = [int(v) for v in values]
    if not raw_values:
        return None
    ordered = tuple(sorted(raw_values))
    goal = Fraction(int(target))
    deadline = (
        time.monotonic() + float(time_limit) if time_limit is not None else None
    )
    for integers in (True, False):
        tree = _Search(integers, deadline).solve(goal, ordered)
        if tree is not None:
            # Self-check both direct AST evaluation and full expr.py round-trip.
            if evaluate(tree) != goal or sorted(leaves(tree)) != list(ordered):
                raise AssertionError(
                    f"solver self-check failed: tree={tree!r} target={target} values={raw_values}"
                )
            verified = check(to_text(tree), raw_values, int(target))
            if not verified.exact:
                raise AssertionError(
                    f"solver expr.check verification failed: {verified.to_dict()!r}"
                )
            return tree
    return None


__all__ = [
    "CACHE_SIZE",
    "LOOKUP_SIZE",
    "CanonicalTree",
    "CardSolverTimeoutError",
    "Timeout",
    "canonicalize_tree",
    "count_solutions",
    "requires_fraction",
    "solve",
    "solve_integer_only",
]
