"""Speech-to-text confidence scoring helper and local Hybrid eval class."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional

from pydantic import Field

from fi.evals.metrics.base_metric import BaseMetric
from fi.evals.types import BaseMetricInput

from ._models import get_whisper_model


@dataclass(frozen=True)
class STTConfidenceResult:
    """Structured result from speech-to-text confidence computation."""

    score: float
    segment_count: int
    word_count: int
    low_confidence_words: tuple[str, ...]
    backend: str
    reason: str


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, value))


def _confidence_from_words(
    words: Sequence[Mapping[str, Any]],
    *,
    low_threshold: float,
) -> tuple[float, int, list[str]] | None:
    scores: list[float] = []
    low_words: list[str] = []
    for item in words:
        if not isinstance(item, Mapping):
            continue
        raw_conf = item.get("confidence", item.get("probability"))
        if raw_conf is None or isinstance(raw_conf, bool):
            continue
        try:
            conf = _clamp01(float(raw_conf))
        except (TypeError, ValueError):
            continue
        scores.append(conf)
        if conf < low_threshold:
            word = str(item.get("word") or item.get("text") or "").strip()
            if word:
                low_words.append(word)
    if not scores:
        return None
    return sum(scores) / len(scores), len(scores), low_words


def _confidence_from_segments(
    segments: Sequence[Mapping[str, Any]],
    *,
    low_threshold: float,
) -> tuple[float, int, int, list[str]] | None:
    weighted_sum = 0.0
    total_weight = 0.0
    seg_count = 0
    word_count = 0
    low_words: list[str] = []

    for seg in segments:
        if not isinstance(seg, Mapping):
            continue
        seg_words = seg.get("words")
        if isinstance(seg_words, Sequence) and not isinstance(seg_words, (str, bytes)):
            word_res = _confidence_from_words(seg_words, low_threshold=low_threshold)
            if word_res is not None:
                avg_w, cnt_w, low_w = word_res
                weighted_sum += avg_w * cnt_w
                total_weight += cnt_w
                word_count += cnt_w
                low_words.extend(low_w)
                seg_count += 1
                continue

        avg_logprob = seg.get("avg_logprob")
        if avg_logprob is None or isinstance(avg_logprob, bool):
            raw_conf = seg.get("confidence")
            if raw_conf is None or isinstance(raw_conf, bool):
                continue
            try:
                prob = _clamp01(float(raw_conf))
            except (TypeError, ValueError):
                continue
        else:
            try:
                lp = float(avg_logprob)
            except (TypeError, ValueError):
                continue
            prob = _clamp01(math.exp(lp)) if math.isfinite(lp) else 0.0

        tokens = seg.get("tokens")
        if isinstance(tokens, Sequence) and not isinstance(tokens, (str, bytes)):
            weight = float(max(1, len(tokens)))
        else:
            text_words = len(str(seg.get("text") or "").split())
            weight = float(max(1, text_words))
        weighted_sum += prob * weight
        total_weight += weight
        seg_count += 1
        word_count += len(str(seg.get("text") or "").split())

    if total_weight <= 0.0:
        return None
    return weighted_sum / total_weight, seg_count, word_count, low_words


def compute_stt_confidence(
    *,
    audio_path: str | None = None,
    segments: Sequence[Mapping[str, Any]] | None = None,
    words: Sequence[Mapping[str, Any]] | None = None,
    model_size: str = "base",
    low_threshold: float = 0.7,
    whisper_model: Any = None,
) -> STTConfidenceResult:
    """Compute speech-to-text confidence in ``[0.0, 1.0]``.

    Accepts precomputed Deepgram/Whisper ``words`` or Whisper ``segments``
    (``avg_logprob`` or ``confidence``), or runs a lazy-loaded Whisper model
    on ``audio_path``.
    """
    if words:
        word_res = _confidence_from_words(words, low_threshold=low_threshold)
        if word_res is not None:
            score, w_cnt, low = word_res
            return STTConfidenceResult(
                score=round(score, 4),
                segment_count=1,
                word_count=w_cnt,
                low_confidence_words=tuple(low),
                backend="words",
                reason=(
                    f"Mean word STT confidence {score:.4f} across {w_cnt} word(s) "
                    f"({len(low)} below {low_threshold:.2f})."
                ),
            )

    if segments:
        seg_res = _confidence_from_segments(segments, low_threshold=low_threshold)
        if seg_res is not None:
            score, s_cnt, w_cnt, low = seg_res
            return STTConfidenceResult(
                score=round(score, 4),
                segment_count=s_cnt,
                word_count=w_cnt,
                low_confidence_words=tuple(low),
                backend="segments",
                reason=(
                    f"Weighted STT confidence {score:.4f} across {s_cnt} segment(s)."
                ),
            )

    if audio_path:
        model = whisper_model or get_whisper_model(model_size)
        transcription = model.transcribe(str(audio_path))
        raw_segments = (
            transcription.get("segments")
            if isinstance(transcription, Mapping)
            else None
        )
        if isinstance(raw_segments, Sequence):
            seg_res = _confidence_from_segments(
                raw_segments, low_threshold=low_threshold
            )
            if seg_res is not None:
                score, s_cnt, w_cnt, low = seg_res
                return STTConfidenceResult(
                    score=round(score, 4),
                    segment_count=s_cnt,
                    word_count=w_cnt,
                    low_confidence_words=tuple(low),
                    backend=f"whisper:{model_size}",
                    reason=(
                        f"Whisper ({model_size}) STT confidence {score:.4f} "
                        f"across {s_cnt} segment(s)."
                    ),
                )
        return STTConfidenceResult(
            score=0.0,
            segment_count=0,
            word_count=0,
            low_confidence_words=(),
            backend=f"whisper:{model_size}",
            reason="Whisper transcription returned no scored segments.",
        )

    raise ValueError(
        "Provide at least one of 'audio_path', 'segments', or 'words' "
        "to compute STT confidence."
    )


class STTConfidenceInput(BaseMetricInput):
    """Input schema for :class:`STTConfidenceScoreEval`."""

    audio_path: Optional[str] = Field(default=None)
    segments: Optional[list[dict[str, Any]]] = Field(default=None)
    words: Optional[list[dict[str, Any]]] = Field(default=None)


class STTConfidenceScoreEval(BaseMetric[STTConfidenceInput]):
    """Local Hybrid eval measuring speech-to-text recognition confidence."""

    @property
    def metric_name(self) -> str:
        return "stt_confidence_score"

    def compute_one(self, inputs: STTConfidenceInput) -> dict[str, Any]:
        model_size = str(self.config.get("model_size") or "base")
        low_threshold = float(self.config.get("low_threshold", 0.7))
        whisper_model = self.config.get("whisper_model")
        try:
            result = compute_stt_confidence(
                audio_path=inputs.audio_path,
                segments=inputs.segments,
                words=inputs.words,
                model_size=model_size,
                low_threshold=low_threshold,
                whisper_model=whisper_model,
            )
        except Exception as exc:
            return {
                "output": 0.0,
                "reason": str(exc),
                "error": str(exc),
                "status": "failed",
            }
        return {"output": result.score, "reason": result.reason}
