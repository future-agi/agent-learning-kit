# Portions adapted from FineEnvs 02-watercolour (BSD-3-Clause); see NOTICE.md.

"""Watercolour reward formula, length ramp, and pixel paint-coverage measurement.

Scoring weights follow the upstream watercolour rubric:
- ``0.0`` outright if the admission gate fails (except ``render_unavailable``, which is
  an operational fault and carries no numeric score under INV-1).
- Otherwise ``0.05 + 0.05 * length + 0.30 * quality + 0.60 * judge``.
- Per INV-1, when ``judged=False`` (or ``quality_scored=False``), missing terms are
  dropped and active weights are renormalized so an unavailable judge is NEVER scored 0.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import Any

import numpy as np
from PIL import Image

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
    """Compute elaboration ramp on extracted sketch source.

    Uses ``tokens = len(source) / 4``:
    - ``0.0`` below ``150`` tokens or above ``6000`` tokens;
    - linear ramp from ``0.0`` at ``150`` to ``1.0`` at ``3000``;
    - ``1.0`` across ``[3000, 6000]``.
    """
    tokens = len(source) / 4.0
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

    score: float
    gate_passed: bool
    gate_term: float
    length_raw: float
    length_term: float
    quality_raw: float | None
    quality_term: float | None
    judge_raw: float | None
    judge_term: float | None
    active_weight: float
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
) -> ScoreBreakdown:
    """Compute the bounded ``[0.0, 1.0]`` watercolour score from gate, length, quality, and judge.

    INV-1 rule: if ``judged=False`` (or ``judge_score is None``), the judge term is
    omitted and the remaining active weights are renormalized to sum to ``1.0`` rather
    than treating a missing judge as ``0.0``. The same applies when ``quality_score``
    is absent.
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
            renormalized=False,
            judged=False,
            quality_scored=False,
        )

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

    j_raw: float | None = None
    j_term: float | None = None
    if judge_score is not None and judged:
        j_raw = max(0.0, min(1.0, float(judge_score)))
        j_term = JUDGE_WEIGHT * j_raw
        raw_sum += j_term
        active_weight += JUDGE_WEIGHT

    full_weight = GATE_WEIGHT + LENGTH_WEIGHT + QUALITY_WEIGHT + JUDGE_WEIGHT
    renormalized = abs(active_weight - full_weight) > 1e-9
    final_score = max(0.0, min(1.0, raw_sum / active_weight)) if active_weight > 0 else 0.0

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
        active_weight=active_weight,
        renormalized=renormalized,
        judged=j_term is not None,
        quality_scored=q_term is not None,
    )
