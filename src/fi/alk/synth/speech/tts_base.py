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
        volume: float | None = None,
        emotion: str | None = None,
    ) -> str:
        key_obj: dict[str, Any] = {
            "provider": str(provider).strip().lower(),
            "voice": str(voice).strip(),
            "lang": str(lang).strip().lower(),
            "text": str(text),
            "model": str(model or "").strip(),
            "sample_rate": int(sample_rate) if sample_rate is not None else None,
            "speed": round(float(speed), 6) if speed is not None else None,
        }
        if volume is not None:
            key_obj["volume"] = round(float(volume), 6)
        cleaned_emotion = (
            str(emotion).strip().lower()
            if emotion is not None and str(emotion).strip()
            else None
        )
        if cleaned_emotion is not None:
            key_obj["emotion"] = cleaned_emotion
        payload = canonical_json_bytes(key_obj)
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
        volume: float | None = None,
        emotion: str | None = None,
    ) -> Path:
        key = self.cache_key(
            provider,
            voice,
            lang,
            text,
            model=model,
            sample_rate=sample_rate,
            speed=speed,
            volume=volume,
            emotion=emotion,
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
        volume: float | None = None,
        emotion: str | None = None,
    ) -> tuple[np.ndarray, int] | None:
        path = self.path_for(
            provider,
            voice,
            lang,
            text,
            model=model,
            sample_rate=sample_rate,
            speed=speed,
            volume=volume,
            emotion=emotion,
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
        volume: float | None = None,
        emotion: str | None = None,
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
            volume=volume,
            emotion=emotion,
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
        volume: float | None = None,
        emotion: str | None = None,
    ) -> tuple[np.ndarray, int, bool]:
        """Return ``(pcm_f32, sample_rate, cache_hit)``."""
        params = backend.cache_params()
        eff_model = params["model"] if model is None else str(model).strip()
        eff_sr = params["sample_rate"] if sample_rate is None else int(sample_rate)
        eff_speed = params["speed"] if speed is None else round(float(speed), 6)
        eff_volume = params.get("volume") if volume is None else round(float(volume), 6)
        eff_emotion = params.get("emotion") if emotion is None else (
            str(emotion).strip().lower() if str(emotion).strip() else None
        )

        cached = self.get(
            backend.name,
            voice,
            lang,
            text,
            model=eff_model,
            sample_rate=eff_sr,
            speed=eff_speed,
            volume=eff_volume,
            emotion=eff_emotion,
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
            volume=eff_volume,
            emotion=eff_emotion,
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
            volume=eff_volume,
            emotion=eff_emotion,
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
        """Return synthesis parameters (model, sample_rate, speed, volume, emotion) for disk cache keys."""
        model = getattr(self, "model", None) or getattr(self, "model_id", None) or ""
        sample_rate = getattr(self, "sample_rate", None)
        speed = getattr(self, "speed", None)
        volume = getattr(self, "volume", None)
        emotion = getattr(self, "emotion", None)
        cleaned_emotion = str(emotion).strip().lower() if emotion is not None and str(emotion).strip() else None
        return {
            "model": str(model).strip() if model else "",
            "sample_rate": int(sample_rate) if sample_rate is not None else None,
            "speed": round(float(speed), 6) if speed is not None else None,
            "volume": round(float(volume), 6) if volume is not None else None,
            "emotion": cleaned_emotion,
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

    def synthesis_metadata(self, voice: str, lang: str = "en") -> dict[str, Any]:
        """Return effective synthesis metadata (``voice_id``, ``model_id``, ``language``)."""
        model = getattr(self, "model_id", None) or getattr(self, "model", None) or ""
        return {
            "tts_backend": self.name,
            "voice_id": str(voice or "").strip(),
            "model_id": str(model).strip(),
            "language": str(lang or "en").strip(),
        }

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


_INDIC_LANG_PREFIXES: tuple[str, ...] = (
    "hi",
    "hinglish",
    "en-in",
    "en_in",
    "ta",
    "bn",
    "te",
    "kn",
    "mr",
    "gu",
    "pa",
    "ml",
)


def _is_indic_or_hinglish(lang: str | None) -> bool:
    if not lang:
        return False
    low = str(lang).strip().lower().replace("_", "-")
    return any(low == pref or low.startswith(f"{pref}-") for pref in _INDIC_LANG_PREFIXES)


def _canonical_backend_name(name: str) -> str:
    cleaned = check_tts_provider_allowed(name)
    if cleaned == "kokoro":
        return "kokoro_onnx"
    return cleaned


def resolve_tts_backend(
    name: str = "auto",
    *,
    cache_dir: str | Path | None = None,
    lang: str | None = None,
    prefer: str | None = None,
    strict: bool = False,
    **kwargs: Any,
) -> TtsBackend:
    """Resolve a TTS backend by name or auto-discover configured credentials.

    Priority for ``"auto"``:
    Cartesia -> Vertex -> Gemini -> Kokoro ONNX (Cartesia-first whenever
    ``CARTESIA_API_KEY`` or ``SIMULATOR_CARTESIA_API_KEY`` is configured,
    especially for Indic/Hinglish locales or when ``ALK_SYNTH_TTS_PREFER=cartesia``).
    ``"openai"`` is only selected when requested explicitly (``name="openai"`` or ``prefer="openai"``).

    When ``strict=True`` and an explicit backend (or ``prefer=``) is requested, raises
    :class:`TtsUnavailableError` if that backend is not available instead of silently
    falling back.

    Hard refusal wall: ``"elevenlabs"`` always raises :class:`ValueError`.
    """
    cleaned = _canonical_backend_name(name)

    from .tts_cloud import (
        CartesiaTtsBackend,
        GeminiTtsBackend,
        OpenAiTtsBackend,
        VertexTtsBackend,
    )
    from .tts_kokoro import KokoroOnnxBackend

    cache = TtsDiskCache(cache_dir) if cache_dir is not None else None

    def _build(provider: str) -> TtsBackend:
        if provider == "cartesia":
            return CartesiaTtsBackend(cache=cache, **kwargs)
        if provider == "vertex":
            return VertexTtsBackend(cache=cache, **kwargs)
        if provider == "gemini":
            return GeminiTtsBackend(cache=cache, **kwargs)
        if provider == "openai":
            return OpenAiTtsBackend(cache=cache, **kwargs)
        if provider == "kokoro_onnx":
            return KokoroOnnxBackend(cache_dir=cache_dir, **kwargs)
        raise ValueError(
            f"Unknown TTS backend {provider!r}; expected one of "
            "('auto', 'cartesia', 'vertex', 'gemini', 'openai', 'kokoro_onnx')"
        )

    if cleaned == "auto":
        raw_prefer = prefer if prefer is not None else os.environ.get("ALK_SYNTH_TTS_PREFER", "")
        eff_prefer = _canonical_backend_name(raw_prefer) if str(raw_prefer or "").strip() else ""

        # Cartesia-first whenever CARTESIA_API_KEY / SIMULATOR_CARTESIA_API_KEY is configured,
        # including Indic/Hinglish locales and explicit ALK_SYNTH_TTS_PREFER=cartesia.
        order: list[str] = ["cartesia", "vertex", "gemini", "kokoro_onnx"]

        if eff_prefer and eff_prefer != "auto":
            if eff_prefer not in ("cartesia", "vertex", "gemini", "openai", "kokoro_onnx"):
                raise ValueError(
                    f"Unknown preferred TTS backend {raw_prefer!r}; expected one of "
                    "('cartesia', 'vertex', 'gemini', 'openai', 'kokoro_onnx')"
                )
            if strict:
                preferred_backend = _build(eff_prefer)
                if not preferred_backend.is_available():
                    raise TtsUnavailableError(
                        f"Preferred TTS backend {eff_prefer!r} is unavailable (strict=True)."
                    )
                return preferred_backend
            order = [eff_prefer, *[p for p in order if p != eff_prefer]]

        for provider in order:
            backend = _build(provider)
            if backend.is_available():
                return backend
        raise TtsUnavailableError(
            "No TTS backend is configured for auto-resolution. Set credentials for Cartesia "
            "(CARTESIA_API_KEY / SIMULATOR_CARTESIA_API_KEY), Vertex "
            "(GOOGLE_APPLICATION_CREDENTIALS / VERTEX_TTS_ACCESS_TOKEN), or "
            "Gemini (GEMINI_API_KEY / GOOGLE_API_KEY), "
            "pass tts_backend='openai' explicitly with OPENAI_API_KEY, or fetch offline "
            "Kokoro ONNX assets via `fi.alk.synth.speech.fetch_kokoro_models()`."
        )

    backend = _build(cleaned)
    if strict and not backend.is_available():
        raise TtsUnavailableError(
            f"Requested TTS backend {cleaned!r} is unavailable / missing credentials (strict=True)."
        )
    return backend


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
