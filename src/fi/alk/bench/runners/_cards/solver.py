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

from .expr import Tree, check, evaluate, leaves, to_text

LOOKUP_SIZE: int = 4
# Every multiset of up to 4 values in 1..13 across both passes is 4,758 entries.
CACHE_SIZE: int = 8_192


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
    "CardSolverTimeoutError",
    "Timeout",
    "solve",
]
