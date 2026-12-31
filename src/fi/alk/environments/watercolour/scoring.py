# Portions adapted from FineEnvs 02-watercolour (BSD-3-Clause); see NOTICE.md.

"""Watercolour reward formula, length ramp, and pixel paint-coverage measurement.

Scoring weights follow the upstream watercolour rubric:
- ``0.0`` outright if the admission gate fails (except ``render_unavailable``, which is
  an operational fault and carries no numeric score under INV-1).
- Full 4-term formula: ``0.05 + 0.05 * length + 0.30 * quality + 0.60 * judge``.
- ``length`` is measured on comment-stripped sketch code so comment padding never
  inflates length.
- Per INV-1 (P1-3), when ``judged=False`` (no real aesthetic judge ran), we NEVER
  renormalize the 5% gate + 5% length terms into ``[0.5, 1.0]``; ``score`` is ``None``
  (unmeasured), except when an offline unit/CI test explicitly passes
  ``allow_mock_judge=True`` with a mock judge score.
- When a real judge ran (``judged=True``) without a separate quality score
  (``quality_scored=False``), the unmeasured 0.30 quality weight is NOT silently
  dropped and divided out (which would distort gate/length weights from 5% to 7.14%);
  the score uses the exact applied weights ``0.05 + 0.05 * length + 0.60 * judge``
  (bounded by ``0.70``, with ``unmeasured_weight = 0.30`` recorded transparently).
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image

from .sketch_source import strip_comments

GATE_WEIGHT = 0.05
LENGTH_WEIGHT = 0.05
QUALITY_WEIGHT = 0.30
JUDGE_WEIGHT = 0.60

MIN_LENGTH_TOKENS = 150
TARGET_LENGTH_TOKENS = 3000
RUNAWAY_LENGTH_TOKENS = 6000

# Euclidean RGB distance from the quantized modal background colour above which a pixel
# counts as pigment.
PAINT_DISTANCE_THRESHOLD = 32.0


def length_score(source: str) -> float:
    """Compute elaboration ramp on comment-stripped sketch source.

    Uses ``tokens = len(strip_comments(source).strip()) / 4`` (so comment padding
    never inflates length):
    - ``0.0`` below ``150`` tokens or above ``6000`` tokens;
    - linear ramp from ``0.0`` at ``150`` to ``1.0`` at ``3000``;
    - ``1.0`` across ``[3000, 6000]``.
    """
    code = strip_comments(source).strip()
    tokens = len(code) / 4.0
    if tokens < MIN_LENGTH_TOKENS or tokens > RUNAWAY_LENGTH_TOKENS:
        return 0.0
    if tokens >= TARGET_LENGTH_TOKENS:
        return 1.0
    return (tokens - MIN_LENGTH_TOKENS) / float(
        TARGET_LENGTH_TOKENS - MIN_LENGTH_TOKENS
    )


def compute_paint_fraction(
    png_bytes: bytes, *, threshold: float = PAINT_DISTANCE_THRESHOLD
) -> float:
    """Measure the fraction of pixels differing from the quantized modal background colour.

    Alpha-composites RGBA onto white, quantizes RGB channels to 4-bit bins, finds the
    modal background colour as the mean RGB of pixels in the modal bin, and returns the
    fraction of pixels with Euclidean RGB distance ``>= threshold`` (32.0 by default).
    """
    image = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    canvas = Image.new("RGBA", image.size, (255, 255, 255, 255))
    canvas.alpha_composite(image)
    rgb = np.asarray(canvas.convert("RGB"), dtype=np.float32)
    if rgb.size == 0:
        return 0.0
    bins = (rgb.astype(np.uint16) >> 4).astype(np.uint32)
    packed = (bins[..., 0] << 16) | (bins[..., 1] << 8) | bins[..., 2]
    values, counts = np.unique(packed, return_counts=True)
    modal_bin = values[int(np.argmax(counts))]
    modal_rgb = rgb[packed == modal_bin].mean(axis=0)
    distance = np.sqrt(((rgb - modal_rgb) ** 2).sum(axis=-1))
    return float((distance >= float(threshold)).sum() / distance.size)


@dataclass(frozen=True)
class ScoreBreakdown:
    """Structured watercolour reward breakdown for Platform replay and auditing."""

    score: float | None
    gate_passed: bool
    gate_term: float
    length_raw: float
    length_term: float
    quality_raw: float | None
    quality_term: float | None
    judge_raw: float | None
    judge_term: float | None
    active_weight: float
    unmeasured_weight: float
    renormalized: bool
    judged: bool
    quality_scored: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "gate_passed": self.gate_passed,
            "components": {
                "gate": self.gate_term,
                "length": self.length_term,
                "quality": self.quality_term,
                "judge": self.judge_term,
            },
            "raw": {
                "length": self.length_raw,
                "quality": self.quality_raw,
                "judge": self.judge_raw,
            },
            "weights": {
                "gate": GATE_WEIGHT,
                "length": LENGTH_WEIGHT,
                "quality": QUALITY_WEIGHT if self.quality_term is not None else 0.0,
                "judge": JUDGE_WEIGHT if self.judge_term is not None else 0.0,
            },
            "active_weight": self.active_weight,
            "unmeasured_weight": self.unmeasured_weight,
            "renormalized": self.renormalized,
            "judged": self.judged,
            "quality_scored": self.quality_scored,
        }


def compute_watercolour_score(
    *,
    gate_passed: bool,
    source: str = "",
    quality_score: float | None = None,
    quality_scored: bool = False,
    judge_score: float | None = None,
    judged: bool = False,
    allow_mock_judge: bool = False,
) -> ScoreBreakdown:
    """Compute the watercolour score from gate, length, quality, and judge.

    INV-1 / P1-3 rules:
    - Gate failure returns ``score=0.0``.
    - Missing aesthetic judge (``judged=False`` and not ``allow_mock_judge``) returns
      ``score=None`` (unmeasured) — NEVER renormalizing length into ``[0.5, 1.0]`` and
      NEVER scoring a missing judge as ``0.0``.
    - When judged (or explicitly ``allow_mock_judge=True`` with a mock score), applies
      the exact declared weights without silently dividing out an unmeasured 0.30
      quality weight: ``0.05 + 0.05 * length + (0.30 * quality if measured) + 0.60 * judge``.
    """
    if not gate_passed:
        return ScoreBreakdown(
            score=0.0,
            gate_passed=False,
            gate_term=0.0,
            length_raw=0.0,
            length_term=0.0,
            quality_raw=None,
            quality_term=None,
            judge_raw=None,
            judge_term=None,
            active_weight=1.0,
            unmeasured_weight=0.0,
            renormalized=False,
            judged=False,
            quality_scored=False,
        )

    full_weight = GATE_WEIGHT + LENGTH_WEIGHT + QUALITY_WEIGHT + JUDGE_WEIGHT
    len_raw = length_score(source)
    gate_term = GATE_WEIGHT
    len_term = LENGTH_WEIGHT * len_raw
    active_weight = GATE_WEIGHT + LENGTH_WEIGHT
    raw_sum = gate_term + len_term

    q_raw: float | None = None
    q_term: float | None = None
    if quality_score is not None and quality_scored:
        q_raw = max(0.0, min(1.0, float(quality_score)))
        q_term = QUALITY_WEIGHT * q_raw
        raw_sum += q_term
        active_weight += QUALITY_WEIGHT

    has_judge_signal = judge_score is not None and (judged or allow_mock_judge)
    j_raw: float | None = None
    j_term: float | None = None
    if has_judge_signal and judge_score is not None:
        j_raw = max(0.0, min(1.0, float(judge_score)))
        j_term = JUDGE_WEIGHT * j_raw
        raw_sum += j_term
        active_weight += JUDGE_WEIGHT

    unmeasured_weight = round(max(0.0, full_weight - active_weight), 6)

    # P1-3 / INV-1: Without an aesthetic judge signal, never fabricate a numeric score
    # from gate + length alone.
    if j_term is None:
        return ScoreBreakdown(
            score=None,
            gate_passed=True,
            gate_term=gate_term,
            length_raw=len_raw,
            length_term=len_term,
            quality_raw=q_raw,
            quality_term=q_term,
            judge_raw=None,
            judge_term=None,
            active_weight=round(active_weight, 6),
            unmeasured_weight=unmeasured_weight,
            renormalized=False,
            judged=False,
            quality_scored=q_term is not None,
        )

    final_score = max(0.0, min(1.0, raw_sum))
    return ScoreBreakdown(
        score=final_score,
        gate_passed=True,
        gate_term=gate_term,
        length_raw=len_raw,
        length_term=len_term,
        quality_raw=q_raw,
        quality_term=q_term,
        judge_raw=j_raw,
        judge_term=j_term,
        active_weight=round(active_weight, 6),
        unmeasured_weight=unmeasured_weight,
        renormalized=False,
        judged=bool(judged),
        quality_scored=q_term is not None,
    )
