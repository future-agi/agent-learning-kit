"""Speaker embedding cosine similarity helper and local Hybrid eval class."""

from __future__ import annotations

import importlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
from pydantic import Field

from fi.evals.metrics.base_metric import BaseMetric
from fi.evals.types import BaseMetricInput

from ._models import get_speaker_encoder, load_audio_waveform

# The SpeechBrain ECAPA-TDNN encoders are trained on 16 kHz audio.
_ENCODER_SAMPLE_RATE = 16000


@dataclass(frozen=True)
class SpeakerSimilarityResult:
    """Structured result from speaker embedding comparison."""

    cosine_similarity: float
    normalized_score: float
    embedding_dim: int
    backend: str
    reason: str


def _flatten_embedding(raw: Any) -> list[float]:
    if hasattr(raw, "detach"):
        raw = raw.detach()
    if hasattr(raw, "cpu"):
        raw = raw.cpu()
    if hasattr(raw, "tolist"):
        raw = raw.tolist()
    out: list[float] = []

    def _walk(node: Any) -> None:
        if isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)
        else:
            val = float(node)
            if not math.isfinite(val):
                raise ValueError("Speaker embedding contains non-finite values.")
            out.append(val)

    _walk(raw)
    if not out:
        raise ValueError("Speaker embedding is empty.")
    return out


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute cosine similarity in ``[-1.0, 1.0]`` between two equal-length vectors."""
    if len(vec_a) != len(vec_b) or not vec_a:
        raise ValueError(
            f"Embedding dimensions must match and be non-empty "
            f"(got {len(vec_a)} and {len(vec_b)})."
        )
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_a * norm_b)))


def _as_batch(samples: list[float]) -> Any:
    """One float32 waveform with shape ``[1, time]``: a torch tensor when torch is installed."""
    batch = np.asarray([samples], dtype=np.float32)
    try:
        torch = importlib.import_module("torch")
    except ImportError:
        return batch
    return torch.from_numpy(batch)


def _encode_audio(audio_path: str, encoder: Any) -> list[float]:
    samples, _ = load_audio_waveform(audio_path, sample_rate=_ENCODER_SAMPLE_RATE)
    if hasattr(encoder, "encode_batch"):
        raw = encoder.encode_batch(_as_batch(samples))
    elif callable(encoder):
        raw = encoder(samples)
    else:
        raise TypeError("Speaker encoder must be callable or expose encode_batch().")
    return _flatten_embedding(raw)


def compute_speaker_similarity(
    *,
    reference_audio: str | None = None,
    candidate_audio: str | None = None,
    reference_embedding: Sequence[float] | None = None,
    candidate_embedding: Sequence[float] | None = None,
    encoder_source: str = "speechbrain/spkrec-ecapa-voxceleb",
    encoder: Any = None,
) -> SpeakerSimilarityResult:
    """Compute speaker embedding cosine similarity using ECAPA-TDNN or embeddings."""
    backend = "embeddings"
    if reference_embedding is not None:
        ref_vec = _flatten_embedding(list(reference_embedding))
    elif reference_audio:
        active_encoder = encoder or get_speaker_encoder(encoder_source)
        ref_vec = _encode_audio(reference_audio, active_encoder)
        backend = "ecapa_tdnn"
    else:
        raise ValueError(
            "Provide either 'reference_embedding' or 'reference_audio'."
        )

    if candidate_embedding is not None:
        cand_vec = _flatten_embedding(list(candidate_embedding))
    elif candidate_audio:
        active_encoder = encoder or get_speaker_encoder(encoder_source)
        cand_vec = _encode_audio(candidate_audio, active_encoder)
        backend = "ecapa_tdnn"
    else:
        raise ValueError(
            "Provide either 'candidate_embedding' or 'candidate_audio'."
        )

    cos = cosine_similarity(ref_vec, cand_vec)
    normalized = max(0.0, min(1.0, (cos + 1.0) / 2.0))
    return SpeakerSimilarityResult(
        cosine_similarity=round(cos, 4),
        normalized_score=round(normalized, 4),
        embedding_dim=len(ref_vec),
        backend=backend,
        reason=(
            f"Speaker cosine similarity {cos:.4f} "
            f"(normalized {normalized:.4f}, dim={len(ref_vec)})."
        ),
    )


class SpeakerSimilarityInput(BaseMetricInput):
    """Input schema for :class:`SpeakerSimilarityEval`."""

    reference_audio: Optional[str] = Field(default=None)
    candidate_audio: Optional[str] = Field(default=None)
    reference_embedding: Optional[list[float]] = Field(default=None)
    candidate_embedding: Optional[list[float]] = Field(default=None)


class SpeakerSimilarityEval(BaseMetric[SpeakerSimilarityInput]):
    """Local Hybrid eval measuring speaker embedding cosine similarity."""

    @property
    def metric_name(self) -> str:
        return "speaker_similarity"

    def compute_one(self, inputs: SpeakerSimilarityInput) -> dict[str, Any]:
        encoder_source = str(
            self.config.get("encoder_source")
            or "speechbrain/spkrec-ecapa-voxceleb"
        )
        encoder = self.config.get("encoder")
        normalize = bool(self.config.get("normalize", True))
        try:
            result = compute_speaker_similarity(
                reference_audio=inputs.reference_audio,
                candidate_audio=inputs.candidate_audio,
                reference_embedding=inputs.reference_embedding,
                candidate_embedding=inputs.candidate_embedding,
                encoder_source=encoder_source,
                encoder=encoder,
            )
        except Exception as exc:
            return {
                "output": 0.0,
                "reason": str(exc),
                "error": str(exc),
                "status": "failed",
            }
        score = result.normalized_score if normalize else result.cosine_similarity
        return {"output": score, "reason": result.reason}
