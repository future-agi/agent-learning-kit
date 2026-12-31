"""Unified exports for local audio-model-backed Hybrid voice evaluations."""

from __future__ import annotations

from .mos import MeanOpinionScoreEval, compute_mos
from .pronunciation import PronunciationAccuracyEval, compute_pronunciation_accuracy
from .speaker import SpeakerSimilarityEval, compute_speaker_similarity
from .stt import STTConfidenceScoreEval, compute_stt_confidence

VOICE_HYBRID_EVALS = {
    "stt_confidence_score": STTConfidenceScoreEval,
    "pronunciation_accuracy": PronunciationAccuracyEval,
    "mean_opinion_score": MeanOpinionScoreEval,
    "speaker_similarity": SpeakerSimilarityEval,
}

__all__ = [
    "MeanOpinionScoreEval",
    "PronunciationAccuracyEval",
    "STTConfidenceScoreEval",
    "SpeakerSimilarityEval",
    "VOICE_HYBRID_EVALS",
    "compute_mos",
    "compute_pronunciation_accuracy",
    "compute_speaker_similarity",
    "compute_stt_confidence",
]
