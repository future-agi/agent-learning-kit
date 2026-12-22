"""Abstract TTS backend protocol, ElevenLabs refusal wall, and deterministic disk cache."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

from ...harness.corpora.manifest import canonical_json_bytes
from ...harness.corpora.render import encode_pcm16_wav
from ...media import parse_wav_mono_float32

ELEVENLABS_REFUSAL_MESSAGE = (
    "ElevenLabs is excluded due to Terms of Service prohibiting ML dataset/training use"
)

EXCLUDED_TTS_PROVIDERS: frozenset[str] = frozenset(
    {"elevenlabs", "eleven_labs", "eleven-labs", "11labs"}
)

_UNSET: object = object()


class TtsError(RuntimeError):
    """Base error for synthetic speech TTS backends."""


class TtsUnavailableError(TtsError):
    """Raised when a requested TTS backend lacks credentials, binaries, or local model assets."""


class OutOfLexiconError(TtsError):
    """Raised by lexicon-only offline G2P when a word is outside the Apache-2.0 lexicon."""

    def __init__(self, words: Sequence[str]) -> None:
        self.words: tuple[str, ...] = tuple(words)
        joined = ", ".join(self.words)
        super().__init__(f"out-of-lexicon word(s): {joined}")


_NON_ALNUM_RE = re.compile(r"[^a-z0-9]")


def check_tts_provider_allowed(name: str) -> str:
    """Validate provider name against the hard ElevenLabs refusal wall."""
    cleaned = str(name or "").strip().lower()
    normalized = _NON_ALNUM_RE.sub("", cleaned)
    if (
        cleaned in EXCLUDED_TTS_PROVIDERS
        or normalized in ("elevenlabs", "11labs")
        or "elevenlabs" in normalized
        or "11labs" in normalized
    ):
        raise ValueError(ELEVENLABS_REFUSAL_MESSAGE)
    return cleaned


def partition_voices(all_voices: Sequence[str], split: str) -> list[str]:
    """Partition a voice roster into strictly disjoint ``train``/``validation`` and ``test`` sets."""
    ordered = list(dict.fromkeys(str(v).strip() for v in all_voices if str(v).strip()))
    if not ordered:
        return []
    if len(ordered) == 1:
        return ordered
    n_test = max(1, len(ordered) // 4)
    if split == "test":
        return ordered[-n_test:]
    return ordered[:-n_test]


def default_synth_cache_root() -> Path:
    """Return the root cache directory for synthetic TTS models and audio cache."""
    env_dir = os.environ.get("ALK_SYNTH_CACHE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".cache" / "fi-alk" / "synth"


class TtsDiskCache:
    """Deterministic disk cache keyed by ``sha256(provider, voice, lang, text, model, sample_rate, speed)``.

    Stores clean RIFF PCM16 mono WAV files so cloud-TTS corpora reseal deterministically
    without re-calling external APIs.
    """

    def __init__(self, cache_dir: str | Path | None = None) -> None:
        base = Path(cache_dir).expanduser() if cache_dir is not None else default_synth_cache_root() / "tts_cache"
        self.root: Path = base

    @staticmethod
    def cache_key(
        provider: str,
        voice: str,
        lang: str,
        text: str,
        *,
        model: str = "",
        sample_rate: int | None = None,
        speed: float | None = None,
    ) -> str:
        payload = canonical_json_bytes(
            {
                "provider": str(provider).strip().lower(),
                "voice": str(voice).strip(),
                "lang": str(lang).strip().lower(),
                "text": str(text),
                "model": str(model or "").strip(),
                "sample_rate": int(sample_rate) if sample_rate is not None else None,
                "speed": round(float(speed), 6) if speed is not None else None,
            }
        )
        return hashlib.sha256(payload).hexdigest()

    def path_for(
        self,
        provider: str,
        voice: str,
        lang: str,
        text: str,
        *,
        model: str = "",
        sample_rate: int | None = None,
        speed: float | None = None,
    ) -> Path:
        key = self.cache_key(
            provider,
            voice,
            lang,
            text,
            model=model,
            sample_rate=sample_rate,
            speed=speed,
        )
        safe_provider = "".join(c if c.isalnum() or c in "-_" else "_" for c in provider.lower())
        return self.root / safe_provider / key[:2] / f"{key}.wav"

    def get(
        self,
        provider: str,
        voice: str,
        lang: str,
        text: str,
        *,
        model: str = "",
        sample_rate: int | None = None,
        speed: float | None = None,
    ) -> tuple[np.ndarray, int] | None:
        path = self.path_for(
            provider,
            voice,
            lang,
            text,
            model=model,
            sample_rate=sample_rate,
            speed=speed,
        )
        if not path.is_file():
            return None
        samples, sr, _frames = parse_wav_mono_float32(path.read_bytes())
        return samples.astype(np.float32, copy=False), int(sr)

    def put(
        self,
        provider: str,
        voice: str,
        lang: str,
        text: str,
        pcm: np.ndarray,
        sample_rate: int,
        *,
        model: str = "",
        cache_sample_rate: Any = _UNSET,
        speed: float | None = None,
    ) -> Path:
        if cache_sample_rate is _UNSET:
            key_sr: int | None = int(sample_rate)
        elif cache_sample_rate is None:
            key_sr = None
        else:
            key_sr = int(cache_sample_rate)
        path = self.path_for(
            provider,
            voice,
            lang,
            text,
            model=model,
            sample_rate=key_sr,
            speed=speed,
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        wav_bytes = encode_pcm16_wav(np.asarray(pcm, dtype=np.float32), int(sample_rate))
        # Atomic write so concurrent or interrupted runs never leave partial WAV files.
        fd, tmp_name = tempfile.mkstemp(prefix=".tts-", suffix=".wav.tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(wav_bytes)
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return path

    def get_or_synthesize(
        self,
        backend: TtsBackend,
        text: str,
        voice: str,
        *,
        lang: str = "en",
        seed: int = 0,
        model: str | None = None,
        sample_rate: int | None = None,
        speed: float | None = None,
    ) -> tuple[np.ndarray, int, bool]:
        """Return ``(pcm_f32, sample_rate, cache_hit)``."""
        params = backend.cache_params()
        eff_model = params["model"] if model is None else str(model).strip()
        eff_sr = params["sample_rate"] if sample_rate is None else int(sample_rate)
        eff_speed = params["speed"] if speed is None else round(float(speed), 6)

        cached = self.get(
            backend.name,
            voice,
            lang,
            text,
            model=eff_model,
            sample_rate=eff_sr,
            speed=eff_speed,
        )
        if cached is not None:
            return cached[0], cached[1], True
        pcm, sr = backend.synthesize(text, voice, lang=lang, seed=seed)
        self.put(
            backend.name,
            voice,
            lang,
            text,
            pcm,
            sr,
            model=eff_model,
            cache_sample_rate=eff_sr,
            speed=eff_speed,
        )
        # Re-read quantized PCM16 representation so first run and cached reseal are byte-identical!
        roundtripped = self.get(
            backend.name,
            voice,
            lang,
            text,
            model=eff_model,
            sample_rate=eff_sr,
            speed=eff_speed,
        )
        if roundtripped is not None:
            return roundtripped[0], roundtripped[1], False
        return np.asarray(pcm, dtype=np.float32), int(sr), False


class TtsBackend(ABC):
    """Abstract base class for hosted cloud and local offline TTS providers."""

    name: str
    license_spdx: str
    is_cloud: bool
    deterministic: bool
    supported_languages: tuple[str, ...]

    def is_available(self) -> bool:
        """Return True if credentials / local assets are configured for this backend."""
        return True

    def cache_params(self) -> dict[str, Any]:
        """Return synthesis parameters (model, sample_rate, speed) included in disk cache keys."""
        model = getattr(self, "model", None) or getattr(self, "model_id", None) or ""
        sample_rate = getattr(self, "sample_rate", None)
        speed = getattr(self, "speed", None)
        return {
            "model": str(model).strip() if model else "",
            "sample_rate": int(sample_rate) if sample_rate is not None else None,
            "speed": round(float(speed), 6) if speed is not None else None,
        }

    @abstractmethod
    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        """Return available voice IDs for ``lang`` partitioned by ``split`` (disjoint test)."""

    @abstractmethod
    def synthesize(
        self,
        text: str,
        voice: str,
        *,
        lang: str = "en",
        seed: int = 0,
    ) -> tuple[np.ndarray, int]:
        """Synthesize ``text`` with ``voice`` returning ``(mono_float32_pcm, sample_rate)``."""

    def select_voice(self, *, lang: str = "en", split: str = "train", seed: int = 0) -> str:
        """Deterministically pick a voice ID from the split's disjoint voice roster."""
        roster = self.voices(lang=lang, split=split)
        if not roster:
            raise TtsUnavailableError(
                f"TTS backend {self.name!r} has no voices for lang={lang!r}, split={split!r}"
            )
        digest = hashlib.sha256(f"{self.name}:{lang}:{split}:{int(seed)}".encode("utf-8")).digest()
        idx = int.from_bytes(digest[:8], "big") % len(roster)
        return roster[idx]


def resolve_tts_backend(
    name: str = "auto",
    *,
    cache_dir: str | Path | None = None,
    **kwargs: Any,
) -> TtsBackend:
    """Resolve a TTS backend by name or auto-discover configured credentials.

    Priority for ``"auto"`` (per Founder Decisions #1 & #5):
    Vertex -> Gemini -> Cartesia -> Kokoro ONNX (if local assets cached).
    ``"openai"`` is only selected when requested explicitly (``name="openai"``).

    Hard refusal wall: ``"elevenlabs"`` always raises :class:`ValueError`.
    """
    cleaned = check_tts_provider_allowed(name)

    from .tts_cloud import (
        CartesiaTtsBackend,
        GeminiTtsBackend,
        OpenAiTtsBackend,
        VertexTtsBackend,
    )
    from .tts_kokoro import KokoroOnnxBackend

    cache = TtsDiskCache(cache_dir) if cache_dir is not None else None

    if cleaned == "auto":
        candidates: list[TtsBackend] = [
            VertexTtsBackend(cache=cache, **kwargs),
            GeminiTtsBackend(cache=cache, **kwargs),
            CartesiaTtsBackend(cache=cache, **kwargs),
            KokoroOnnxBackend(cache_dir=cache_dir),
        ]
        for backend in candidates:
            if backend.is_available():
                return backend
        raise TtsUnavailableError(
            "No TTS backend is configured for auto-resolution. Set credentials for Vertex "
            "(GOOGLE_APPLICATION_CREDENTIALS / VERTEX_TTS_ACCESS_TOKEN), "
            "Gemini (GEMINI_API_KEY / GOOGLE_API_KEY), or Cartesia (CARTESIA_API_KEY), "
            "pass tts_backend='openai' explicitly with OPENAI_API_KEY, or fetch offline "
            "Kokoro ONNX assets via `fi.alk.synth.speech.fetch_kokoro_models()`."
        )

    if cleaned == "vertex":
        return VertexTtsBackend(cache=cache, **kwargs)
    if cleaned == "gemini":
        return GeminiTtsBackend(cache=cache, **kwargs)
    if cleaned == "cartesia":
        return CartesiaTtsBackend(cache=cache, **kwargs)
    if cleaned == "openai":
        return OpenAiTtsBackend(cache=cache, **kwargs)
    if cleaned in ("kokoro_onnx", "kokoro"):
        return KokoroOnnxBackend(cache_dir=cache_dir, **kwargs)

    raise ValueError(
        f"Unknown TTS backend {name!r}; expected one of "
        "('auto', 'vertex', 'gemini', 'cartesia', 'openai', 'kokoro_onnx')"
    )


__all__ = [
    "ELEVENLABS_REFUSAL_MESSAGE",
    "EXCLUDED_TTS_PROVIDERS",
    "OutOfLexiconError",
    "TtsBackend",
    "TtsDiskCache",
    "TtsError",
    "TtsUnavailableError",
    "check_tts_provider_allowed",
    "default_synth_cache_root",
    "partition_voices",
    "resolve_tts_backend",
]
