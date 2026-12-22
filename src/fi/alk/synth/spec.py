"""Strict specification model for the ALK Synthetic Modality Engine."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..harness.corpora.manifest import canonical_json_bytes

SynthModality = Literal["ocr_document", "speech_asr", "multimodal_vqa", "procedural_sim"]
SynthDifficulty = Literal["easy", "medium", "hard", "mixed"]
TtsBackendName = Literal["vertex", "gemini", "cartesia", "openai", "kokoro_onnx", "auto"]

CLOUD_TTS_BACKENDS: frozenset[str] = frozenset({"vertex", "gemini", "cartesia", "openai"})
LOCAL_TTS_BACKENDS: frozenset[str] = frozenset({"kokoro_onnx"})
_LOCAL_OBSERVED_TTS_BACKENDS: frozenset[str] = frozenset({"kokoro_onnx", "local", ""})
EXCLUDED_TTS_BACKENDS: frozenset[str] = frozenset(
    {"elevenlabs", "eleven_labs", "eleven-labs", "11labs"}
)


_NON_ALNUM_RE = re.compile(r"[^a-z0-9]")


def is_excluded_tts_backend(backend: str | None) -> bool:
    """Return True if ``backend`` refers to an excluded TTS provider (ElevenLabs)."""
    if backend is None:
        return False
    cleaned = str(backend).strip().lower()
    if not cleaned:
        return False
    normalized = _NON_ALNUM_RE.sub("", cleaned)
    return (
        cleaned in EXCLUDED_TTS_BACKENDS
        or normalized in ("elevenlabs", "11labs")
        or "elevenlabs" in normalized
        or "11labs" in normalized
    )


def is_cloud_tts_backend(backend: str | None) -> bool:
    """Return True if a non-empty observed TTS backend is not an explicitly local engine."""
    if backend is None:
        return False
    cleaned = str(backend).strip().lower()
    if not cleaned:
        return False
    return cleaned not in _LOCAL_OBSERVED_TTS_BACKENDS

DEFAULT_PERTURB_PROFILE_BY_MODALITY: dict[str, str] = {
    "ocr_document": "office_scan",
    "speech_asr": "clean",
    "multimodal_vqa": "clean",
    "procedural_sim": "none",
}


class SynthSpec(BaseModel):
    """Strict, deterministic specification pinning a synthetic environment or corpus build."""

    model_config = ConfigDict(extra="forbid")

    modality: SynthModality
    domain: str = Field(min_length=1)
    count: int = Field(default=100, ge=1, le=2000)
    seed: int = 42
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1)
    languages: list[str] = Field(default_factory=lambda: ["en"])
    difficulty: SynthDifficulty = "mixed"
    perturb_profile: str = "office_scan"
    field_schema: dict[str, Any] = Field(default_factory=dict)
    tts_backend: TtsBackendName = "auto"
    allow_training_with_cloud_tts: bool = False
    extra: dict[str, Any] = Field(default_factory=dict)

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("domain must be a non-empty string")
        return cleaned

    @field_validator("languages")
    @classmethod
    def _validate_languages(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("languages must contain at least one language code")
        cleaned: list[str] = []
        for lang in value:
            item = str(lang).strip()
            if not item:
                raise ValueError("languages cannot contain blank entries")
            cleaned.append(item)
        return cleaned

    @field_validator("splits")
    @classmethod
    def _validate_splits(cls, value: tuple[float, float, float]) -> tuple[float, float, float]:
        if len(value) != 3:
            raise ValueError("splits must be a 3-tuple of (train, validation, test)")
        train, val, test = (float(value[0]), float(value[1]), float(value[2]))
        if not all(math.isfinite(x) for x in (train, val, test)):
            raise ValueError("splits values must be finite numbers")
        if train <= 0.0 or test <= 0.0 or val < 0.0:
            raise ValueError("splits require train > 0, test > 0, and validation >= 0")
        if any(x > 1.0 for x in (train, val, test)):
            raise ValueError("each split ratio must be <= 1.0")
        total = train + val + test
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"splits must sum to 1.0 (got {total:.6f})")
        return (train, val, test)

    @model_validator(mode="after")
    def _apply_modality_defaults(self) -> SynthSpec:
        if "perturb_profile" not in self.model_fields_set or not self.perturb_profile.strip():
            self.perturb_profile = DEFAULT_PERTURB_PROFILE_BY_MODALITY[self.modality]
        else:
            self.perturb_profile = self.perturb_profile.strip()
        return self

    @property
    def spec_digest(self) -> str:
        """Deterministic SHA-256 hex digest of canonical JSON representation."""
        return hashlib.sha256(canonical_json_bytes(self.model_dump(mode="json"))).hexdigest()

    def task_seed(self, index: int) -> int:
        """Deterministic 64-bit per-task seed derived from ``spec_digest`` and ``index``."""
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise ValueError(f"task index must be a non-negative integer, got {index!r}")
        digest = hashlib.sha256(f"{self.spec_digest}:{index}".encode("utf-8")).hexdigest()
        return int(digest[:16], 16)

    def uses_cloud_tts(
        self,
        *,
        resolved_tts_backend: str | None = None,
        observed_tts_backends: Iterable[str] | None = None,
    ) -> bool:
        """Return True when this spec or observed row metadata uses a cloud TTS backend."""
        if observed_tts_backends is not None:
            for item in observed_tts_backends:
                if is_cloud_tts_backend(item):
                    return True
        if resolved_tts_backend is not None:
            backend = str(resolved_tts_backend).strip().lower()
            if backend in CLOUD_TTS_BACKENDS:
                return True
            if backend in LOCAL_TTS_BACKENDS or backend == "local":
                return False
            # Unknown or "auto" backend on speech_asr fails closed as cloud TTS.
            return self.modality == "speech_asr" or bool(backend and backend != "auto")
        if self.modality != "speech_asr":
            return False
        if self.tts_backend in LOCAL_TTS_BACKENDS:
            return False
        return True

    def effective_evaluation_only(
        self,
        *,
        resolved_tts_backend: str | None = None,
        observed_tts_backends: Iterable[str] | None = None,
        explicit: bool | None = None,
    ) -> bool:
        """Compute the enforced ``evaluation_only`` flag for corpus sealing.

        Cloud TTS corpora MUST be sealed ``evaluation_only=True`` unless
        ``allow_training_with_cloud_tts=True`` is explicitly set on the spec.
        """
        cloud_tts = self.uses_cloud_tts(
            resolved_tts_backend=resolved_tts_backend,
            observed_tts_backends=observed_tts_backends,
        )
        if cloud_tts and not self.allow_training_with_cloud_tts:
            return True
        return bool(explicit) if explicit is not None else False


__all__ = [
    "CLOUD_TTS_BACKENDS",
    "DEFAULT_PERTURB_PROFILE_BY_MODALITY",
    "EXCLUDED_TTS_BACKENDS",
    "LOCAL_TTS_BACKENDS",
    "SynthDifficulty",
    "SynthModality",
    "SynthSpec",
    "TtsBackendName",
    "is_cloud_tts_backend",
    "is_excluded_tts_backend",
]
