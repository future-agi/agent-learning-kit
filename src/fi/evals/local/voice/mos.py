"""Predictive Mean Opinion Score (MOS) wrapper and local Hybrid eval class."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Optional

from pydantic import Field

from fi.evals.metrics.base_metric import BaseMetric
from fi.evals.types import BaseMetricInput

from ._models import get_nisqa_session, load_audio_waveform


@dataclass(frozen=True)
class MOSResult:
    """Structured result from predictive MOS scoring."""

    mos: float
    normalized_score: float
    backend: str
    reason: str


def _extract_scalar(raw: Any) -> float:
    current = raw
    while isinstance(current, (list, tuple)) and current:
        current = current[0]
    if hasattr(current, "item"):
        current = current.item()
    value = float(current)
    if not math.isfinite(value):
        raise ValueError(f"Predictive MOS model returned non-finite score: {value!r}")
    return value


def compute_mos(
    audio_path: str | None = None,
    *,
    waveform: Sequence[float] | None = None,
    sample_rate: int = 16000,
    model_path: str | None = None,
    nisqa_session: Any = None,
) -> MOSResult:
    """Predict perceptual speech quality MOS in ``[1.0, 5.0]`` via NISQA/UTMOS ONNX."""
    if waveform is not None:
        samples = [float(x) for x in waveform]
    elif audio_path:
        samples, sample_rate = load_audio_waveform(audio_path, sample_rate=sample_rate)
    else:
        raise ValueError("Provide either 'audio_path' or 'waveform' to compute MOS.")

    if not samples:
        raise ValueError("Audio waveform is empty; cannot predict MOS.")

    session = nisqa_session or get_nisqa_session(model_path)
    inputs = session.get_inputs() if hasattr(session, "get_inputs") else ()
    input_name = inputs[0].name if inputs else "input"
    raw_out = session.run(None, {input_name: [samples]})
    raw_mos = _extract_scalar(raw_out)
    clamped_mos = max(1.0, min(5.0, raw_mos))
    normalized = (clamped_mos - 1.0) / 4.0
    return MOSResult(
        mos=round(clamped_mos, 4),
        normalized_score=round(normalized, 4),
        backend="nisqa_onnx",
        reason=(
            f"Predicted MOS {clamped_mos:.2f}/5.00 "
            f"(normalized {normalized:.4f}, {len(samples)} samples @ {sample_rate}Hz)."
        ),
    )


class MeanOpinionScoreInput(BaseMetricInput):
    """Input schema for :class:`MeanOpinionScoreEval`."""

    audio_path: Optional[str] = Field(default=None)
    waveform: Optional[list[float]] = Field(default=None)
    sample_rate: int = Field(default=16000)


class MeanOpinionScoreEval(BaseMetric[MeanOpinionScoreInput]):
    """Local Hybrid eval predicting perceptual speech quality (MOS)."""

    @property
    def metric_name(self) -> str:
        return "mean_opinion_score"

    def compute_one(self, inputs: MeanOpinionScoreInput) -> dict[str, Any]:
        model_path = self.config.get("model_path")
        nisqa_session = self.config.get("nisqa_session")
        normalize = bool(self.config.get("normalize", True))
        try:
            result = compute_mos(
                audio_path=inputs.audio_path,
                waveform=inputs.waveform,
                sample_rate=inputs.sample_rate,
                model_path=model_path,
                nisqa_session=nisqa_session,
            )
        except Exception as exc:
            return {
                "output": 0.0,
                "reason": str(exc),
                "error": str(exc),
                "status": "failed",
            }
        score = result.normalized_score if normalize else result.mos
        return {"output": score, "reason": result.reason}
