"""Lazy loaders and in-process cache for optional local voice evaluation models."""

from __future__ import annotations

import importlib
import math
import struct
import threading
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

_CACHE_LOCK = threading.Lock()
_MODEL_CACHE: dict[tuple[str, str], Any] = {}


def clear_model_cache() -> None:
    """Drop all cached audio model instances (primarily for tests)."""
    with _CACHE_LOCK:
        _MODEL_CACHE.clear()


def _cached(kind: str, key: str, loader: Callable[[], Any]) -> Any:
    cache_key = (kind, key)
    with _CACHE_LOCK:
        if cache_key in _MODEL_CACHE:
            return _MODEL_CACHE[cache_key]
    instance = loader()
    with _CACHE_LOCK:
        return _MODEL_CACHE.setdefault(cache_key, instance)


def get_whisper_model(model_size: str = "base") -> Any:
    """Lazy-load and cache an ``openai-whisper`` model instance."""

    def _load() -> Any:
        try:
            whisper = importlib.import_module("whisper")
        except ImportError as exc:
            raise ImportError(
                "openai-whisper is required for local Whisper voice evals; "
                "install it with `pip install openai-whisper`."
            ) from exc
        return whisper.load_model(model_size)

    return _cached("whisper", model_size, _load)


def get_nisqa_session(model_path: str | Path | None = None) -> Any:
    """Lazy-load and cache an ONNX Runtime session for predictive MOS (NISQA/UTMOS)."""
    resolved = str(model_path or "nisqa.onnx")

    def _load() -> Any:
        try:
            ort = importlib.import_module("onnxruntime")
        except ImportError as exc:
            raise ImportError(
                "onnxruntime is required for local predictive MOS evals; "
                "install it with `pip install onnxruntime`."
            ) from exc
        path = Path(resolved)
        if not path.is_file():
            raise FileNotFoundError(
                f"Predictive MOS ONNX model file not found at '{path}'. "
                "Pass model_path pointing to a local NISQA or UTMOS .onnx model."
            )
        return ort.InferenceSession(str(path))

    return _cached("nisqa", resolved, _load)


def get_speaker_encoder(source: str = "speechbrain/spkrec-ecapa-voxceleb") -> Any:
    """Lazy-load and cache a SpeechBrain ECAPA-TDNN speaker embedding encoder."""

    def _load() -> Any:
        try:
            inference = importlib.import_module("speechbrain.inference.speaker")
        except ImportError:
            try:
                inference = importlib.import_module("speechbrain.pretrained")
            except ImportError as exc:
                raise ImportError(
                    "speechbrain is required for local speaker similarity evals; "
                    "install it with `pip install speechbrain torchaudio`."
                ) from exc
        return inference.EncoderClassifier.from_hparams(source=source)

    return _cached("speaker", source, _load)


def _resample(samples: list[float], source_rate: int, target_rate: int) -> list[float]:
    """Change the sample rate and keep only the frequencies that both rates can hold."""
    if source_rate == target_rate:
        return samples
    count = max(1, round(len(samples) * target_rate / source_rate))
    # irfft cuts or zero-pads the spectrum to the bins that ``count`` samples need.
    resampled = np.fft.irfft(np.fft.rfft(samples), count) * (count / len(samples))
    return resampled.clip(-1.0, 1.0).tolist()


def load_audio_waveform(
    audio_path: str | Path,
    *,
    sample_rate: int = 16000,
) -> tuple[list[float], int]:
    """Load mono audio in ``[-1.0, 1.0]`` at ``sample_rate`` from a WAV file or via librosa.

    Uses Python's stdlib ``wave`` module for 8/16-bit PCM WAV files so lightweight
    environments and tests work without extra native audio libraries, falling back
    to ``librosa`` for other formats.
    """
    path = Path(audio_path)
    if not path.is_file():
        raise FileNotFoundError(f"Audio file not found: '{path}'")

    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                channels = wf.getnchannels()
                sampwidth = wf.getsampwidth()
                sr = wf.getframerate()
                frames = wf.readframes(wf.getnframes())
            if sampwidth == 2:
                count = len(frames) // 2
                raw = struct.unpack(f"<{count}h", frames)
                scale = 32768.0
            elif sampwidth == 1:
                raw = tuple(b - 128 for b in frames)
                scale = 128.0
            else:
                raw = ()
                scale = 1.0
            if raw and channels > 0:
                mono = [
                    sum(raw[i : i + channels]) / (channels * scale)
                    for i in range(0, len(raw), channels)
                ]
                return _resample(mono, sr, sample_rate), sample_rate
        except wave.Error:
            pass

    try:
        librosa = importlib.import_module("librosa")
    except ImportError as exc:
        raise ImportError(
            "librosa is required to decode non-PCM audio files; "
            "install it with `pip install librosa`."
        ) from exc
    samples, sr = librosa.load(str(path), sr=sample_rate, mono=True)
    return [float(x) for x in samples if math.isfinite(float(x))], int(sr)
