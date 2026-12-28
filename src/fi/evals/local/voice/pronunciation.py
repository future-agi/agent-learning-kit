"""Phoneme-level pronunciation accuracy helper and local Hybrid eval class."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional

from pydantic import Field

from fi.evals.metrics.base_metric import BaseMetric
from fi.evals.types import BaseMetricInput

from ._models import get_whisper_model

_DIGRAPHS: tuple[tuple[str, str], ...] = (
    ("tion", "SH AH N"),
    ("sion", "ZH AH N"),
    ("ch", "CH"),
    ("sh", "SH"),
    ("th", "TH"),
    ("ph", "F"),
    ("wh", "W"),
    ("ck", "K"),
    ("ng", "NG"),
    ("ee", "IY"),
    ("oo", "UW"),
    ("ai", "EY"),
    ("ay", "EY"),
    ("ea", "IY"),
    ("ou", "AW"),
    ("ow", "OW"),
)
_WORD_RE = re.compile(r"[a-zA-Z']+")


@dataclass(frozen=True)
class PronunciationResult:
    """Structured result from phoneme-level pronunciation comparison."""

    score: float
    phoneme_error_rate: float
    reference_phonemes: tuple[str, ...]
    hypothesis_phonemes: tuple[str, ...]
    reason: str


def text_to_phonemes(text: str) -> list[str]:
    """Convert English text into a deterministic approximate phoneme sequence."""
    phonemes: list[str] = []
    for word in _WORD_RE.findall(text.lower()):
        cleaned = word.replace("'", "")
        idx = 0
        length = len(cleaned)
        while idx < length:
            matched = False
            for seq, phones in _DIGRAPHS:
                if cleaned.startswith(seq, idx):
                    phonemes.extend(phones.split())
                    idx += len(seq)
                    matched = True
                    break
            if not matched:
                phonemes.append(cleaned[idx].upper())
                idx += 1
    return phonemes


def _levenshtein(seq_a: Sequence[str], seq_b: Sequence[str]) -> int:
    if len(seq_a) < len(seq_b):
        seq_a, seq_b = seq_b, seq_a
    if not seq_b:
        return len(seq_a)
    prev = list(range(len(seq_b) + 1))
    for i, item_a in enumerate(seq_a, start=1):
        curr = [i]
        for j, item_b in enumerate(seq_b, start=1):
            cost = 0 if item_a == item_b else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def compute_pronunciation_accuracy(
    reference_text: str | None = None,
    *,
    hypothesis_text: str | None = None,
    audio_path: str | None = None,
    reference_phonemes: Sequence[str] | None = None,
    hypothesis_phonemes: Sequence[str] | None = None,
    model_size: str = "base",
    whisper_model: Any = None,
) -> PronunciationResult:
    """Compute phoneme-level pronunciation accuracy in ``[0.0, 1.0]``.

    Compares reference phonemes against hypothesis phonemes (either passed
    directly, derived from ``hypothesis_text``, or transcribed from ``audio_path``
    using a lazy-loaded Whisper model).
    """
    ref_phones = (
        [str(p).strip().upper() for p in reference_phonemes if str(p).strip()]
        if reference_phonemes is not None
        else text_to_phonemes(reference_text or "")
    )
    if not ref_phones:
        raise ValueError(
            "Provide non-empty 'reference_text' or 'reference_phonemes'."
        )

    if hypothesis_phonemes is not None:
        hyp_phones = [
            str(p).strip().upper() for p in hypothesis_phonemes if str(p).strip()
        ]
    elif hypothesis_text is not None:
        hyp_phones = text_to_phonemes(hypothesis_text)
    elif audio_path:
        model = whisper_model or get_whisper_model(model_size)
        transcription = model.transcribe(str(audio_path))
        transcript_text = (
            str(transcription.get("text") or "")
            if isinstance(transcription, Mapping)
            else str(transcription or "")
        )
        hyp_phones = text_to_phonemes(transcript_text)
    else:
        raise ValueError(
            "Provide 'hypothesis_phonemes', 'hypothesis_text', or 'audio_path'."
        )

    dist = _levenshtein(ref_phones, hyp_phones)
    denom = max(len(ref_phones), len(hyp_phones), 1)
    per = dist / denom
    accuracy = max(0.0, min(1.0, 1.0 - per))
    return PronunciationResult(
        score=round(accuracy, 4),
        phoneme_error_rate=round(per, 4),
        reference_phonemes=tuple(ref_phones),
        hypothesis_phonemes=tuple(hyp_phones),
        reason=(
            f"Phoneme accuracy {accuracy:.4f} (PER {per:.4f}, "
            f"edit distance {dist}/{denom})."
        ),
    )


class PronunciationAccuracyInput(BaseMetricInput):
    """Input schema for :class:`PronunciationAccuracyEval`."""

    reference_text: Optional[str] = Field(default=None)
    hypothesis_text: Optional[str] = Field(default=None)
    audio_path: Optional[str] = Field(default=None)
    reference_phonemes: Optional[list[str]] = Field(default=None)
    hypothesis_phonemes: Optional[list[str]] = Field(default=None)


class PronunciationAccuracyEval(BaseMetric[PronunciationAccuracyInput]):
    """Local Hybrid eval measuring phoneme-level pronunciation accuracy."""

    @property
    def metric_name(self) -> str:
        return "pronunciation_accuracy"

    def compute_one(self, inputs: PronunciationAccuracyInput) -> dict[str, Any]:
        model_size = str(self.config.get("model_size") or "base")
        whisper_model = self.config.get("whisper_model")
        try:
            result = compute_pronunciation_accuracy(
                reference_text=inputs.reference_text,
                hypothesis_text=inputs.hypothesis_text,
                audio_path=inputs.audio_path,
                reference_phonemes=inputs.reference_phonemes,
                hypothesis_phonemes=inputs.hypothesis_phonemes,
                model_size=model_size,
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
