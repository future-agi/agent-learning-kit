# Portions adapted from FineEnvs 01-latex-ocr (BSD-3-Clause, Meta Platforms, Inc. & Hugging Face, Inc.); see LICENSES/BSD-3-Clause-FineEnvs-latex-ocr.txt and NOTICE.
"""LaTeX OCR normalization, character error rate, length guard, and dense grading.

Implements the exact smooth OCR reward formulation from FineEnvs ``01-latex-ocr``:

    reward = ((1 - exact_weight) * (1 - cer) + exact_weight * exact_match) * length_factor

where:

* ``clean_latex`` strips markdown code fences and surrounding ``$`` delimiters (idempotent).
* ``normalize_latex`` collapses whitespace runs to single spaces and strips ends.
* ``canonical_latex`` strips all whitespace so cosmetic LaTeX spacing does not penalize exact matches.
* ``levenshtein`` is a pure-Python two-row edit distance with zero external dependencies.
* ``length_factor`` is measured on the **raw** completion (before whitespace stripping) with
  ``allowed = max(overlong_floor, overlong_ratio * len(target_norm))`` and
  ``max(0.0, 1.0 - (len(raw) - allowed) / allowed)``. When ``length_factor == 0.0``,
  :func:`grade_latex` short-circuits before running quadratic edit distance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_WHITESPACE_RE = re.compile(r"\s+")
_FENCE_RE = re.compile(r"```[a-zA-Z]*\s*(.*?)\s*```", re.DOTALL)

DEFAULT_EXACT_WEIGHT = 0.4
DEFAULT_OVERLONG_RATIO = 4.0
DEFAULT_OVERLONG_FLOOR = 80


def normalize_latex(text: str) -> str:
    """Collapse whitespace runs to single spaces and strip leading/trailing whitespace."""
    return _WHITESPACE_RE.sub(" ", text or "").strip()


def clean_latex(text: str) -> str:
    """Strip markdown code fences and surrounding ``$`` math delimiters from a completion.

    Idempotent: already-clean LaTeX is returned unchanged.
    """
    cleaned = (text or "").strip()
    match = _FENCE_RE.search(cleaned)
    if match:
        cleaned = match.group(1)
    return cleaned.strip().strip("$").strip()


def canonical_latex(text: str) -> str:
    """Remove all whitespace so cosmetic LaTeX spacing differences compare equal."""
    return _WHITESPACE_RE.sub("", text or "")


def levenshtein(a: str, b: str) -> int:
    """Pure-Python two-row Levenshtein edit distance (O(len(a) * len(b)) time, O(min) space)."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            insert = current[j - 1] + 1
            delete = previous[j] + 1
            substitute = previous[j - 1] + (ca != cb)
            current.append(min(insert, delete, substitute))
        previous = current
    return previous[-1]


def char_error_rate(prediction: str, reference: str) -> float:
    """Normalized character error rate over whitespace-stripped canonical LaTeX.

    Returns ``1.0`` when the canonical reference is empty; otherwise returns
    ``min(1.0, levenshtein(pred_canon, ref_canon) / max(len(pred_canon), len(ref_canon)))``.
    """
    pred_canon = canonical_latex(normalize_latex(clean_latex(prediction or "")))
    target_canon = canonical_latex(normalize_latex(reference or ""))
    if not target_canon:
        return 1.0
    distance = levenshtein(pred_canon, target_canon)
    return min(1.0, distance / max(len(pred_canon), len(target_canon)))


def length_factor(
    raw_prediction: str,
    target_norm: str,
    *,
    overlong_ratio: float = DEFAULT_OVERLONG_RATIO,
    overlong_floor: int = DEFAULT_OVERLONG_FLOOR,
) -> float:
    """Degenerate-output length guard measured on the **raw** completion before stripping whitespace.

    Allows up to ``allowed = max(overlong_floor, overlong_ratio * len(target_norm))`` raw
    characters at factor ``1.0``, decaying linearly to ``0.0`` at ``2 * allowed``.
    Set ``overlong_ratio <= 0`` to disable the guard.
    """
    if overlong_ratio <= 0:
        return 1.0
    raw = raw_prediction or ""
    allowed = max(overlong_floor, overlong_ratio * len(target_norm or ""))
    if allowed <= 0:
        return 0.0 if raw else 1.0
    if len(raw) <= allowed:
        return 1.0
    over = (len(raw) - allowed) / allowed
    return max(0.0, 1.0 - over)


@dataclass(frozen=True)
class LatexGrade:
    """Detailed grading output for one LaTeX OCR prediction."""

    reward: float
    exact_match: bool
    char_error_rate: float
    length_factor: float = 1.0


def grade_latex(
    prediction: str,
    reference: str,
    exact_weight: float = DEFAULT_EXACT_WEIGHT,
    *,
    overlong_ratio: float = DEFAULT_OVERLONG_RATIO,
    overlong_floor: int = DEFAULT_OVERLONG_FLOOR,
) -> LatexGrade:
    """Compute dense LaTeX OCR reward with exact-match bonus and raw-length guard.

    Formula:
        ``reward = ((1 - exact_weight) * (1 - cer) + exact_weight * exact) * length_factor``

    Short-circuits before running quadratic :func:`levenshtein` whenever ``length_factor == 0.0``.
    """
    if not 0.0 <= exact_weight <= 1.0:
        raise ValueError("exact_weight must be in [0, 1]")

    raw = prediction or ""
    cleaned = clean_latex(raw)
    pred_canon = canonical_latex(normalize_latex(cleaned))
    target_norm = normalize_latex(reference or "")
    target_canon = canonical_latex(target_norm)

    if not target_canon:
        return LatexGrade(
            reward=0.0,
            exact_match=False,
            char_error_rate=1.0,
            length_factor=1.0,
        )

    exact = pred_canon == target_canon

    # Compute raw-length guard BEFORE edit distance so degenerate padded outputs cannot
    # trigger quadratic Levenshtein work when reward is already guaranteed to be 0.0.
    lf = length_factor(
        raw,
        target_norm,
        overlong_ratio=overlong_ratio,
        overlong_floor=overlong_floor,
    )
    if lf == 0.0:
        return LatexGrade(
            reward=0.0,
            exact_match=exact,
            char_error_rate=0.0 if exact else 1.0,
            length_factor=0.0,
        )

    distance = levenshtein(pred_canon, target_canon)
    cer = min(1.0, distance / max(len(pred_canon), len(target_canon)))
    similarity = 1.0 - cer
    reward = ((1.0 - exact_weight) * similarity + exact_weight * float(exact)) * lf

    return LatexGrade(
        reward=round(reward, 6),
        exact_match=exact,
        char_error_rate=round(cer, 6),
        length_factor=round(lf, 6),
    )


__all__ = [
    "DEFAULT_EXACT_WEIGHT",
    "DEFAULT_OVERLONG_FLOOR",
    "DEFAULT_OVERLONG_RATIO",
    "LatexGrade",
    "canonical_latex",
    "char_error_rate",
    "clean_latex",
    "grade_latex",
    "length_factor",
    "levenshtein",
    "normalize_latex",
]
