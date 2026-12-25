"""Code complexity and maintainability metrics with optional Radon support."""

from __future__ import annotations

import ast
import dataclasses
import math


@dataclasses.dataclass(frozen=True)
class RadonMetrics:
    """Cyclomatic complexity and maintainability summary for a Python source snippet."""

    cyclomatic_complexity: float
    maintainability_index: float
    loc: int
    sloc: int
    comments: int


_BRANCH_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.ExceptHandler,
    ast.With,
    ast.AsyncWith,
    ast.IfExp,
    ast.Assert,
)


def _fallback_metrics(code: str) -> RadonMetrics:
    lines = code.splitlines()
    loc = len(lines)
    comments = sum(1 for ln in lines if ln.strip().startswith("#"))
    sloc = sum(1 for ln in lines if ln.strip() and not ln.strip().startswith("#"))
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return RadonMetrics(
            cyclomatic_complexity=1.0,
            maintainability_index=0.0,
            loc=loc,
            sloc=sloc,
            comments=comments,
        )
    cc = 1
    for node in ast.walk(tree):
        if isinstance(node, _BRANCH_NODES):
            cc += 1
        elif isinstance(node, ast.BoolOp):
            cc += max(0, len(node.values) - 1)
    volume_term = math.log(max(1, sloc + 1)) * 5.2
    mi = max(0.0, min(100.0, 100.0 - volume_term - (0.23 * cc) * 10.0))
    return RadonMetrics(
        cyclomatic_complexity=float(cc),
        maintainability_index=round(mi, 2),
        loc=loc,
        sloc=sloc,
        comments=comments,
    )


def compute_radon_metrics(code: str) -> RadonMetrics:
    """Compute cyclomatic complexity and maintainability index for Python ``code``."""
    try:
        from radon.complexity import cc_visit  # type: ignore[import-not-found]
        from radon.metrics import mi_visit  # type: ignore[import-not-found]
        from radon.raw import analyze  # type: ignore[import-not-found]

        raw = analyze(code)
        blocks = cc_visit(code)
        avg_cc = sum(b.complexity for b in blocks) / len(blocks) if blocks else 1.0
        mi = float(mi_visit(code, multi=True))
        return RadonMetrics(
            cyclomatic_complexity=round(float(avg_cc), 2),
            maintainability_index=round(max(0.0, min(100.0, mi)), 2),
            loc=int(raw.loc),
            sloc=int(raw.sloc),
            comments=int(raw.comments),
        )
    except Exception:  # noqa: BLE001 - optional dependency or parse fallback
        return _fallback_metrics(code)
