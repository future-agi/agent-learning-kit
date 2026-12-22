"""Sample style analysis and SynthSpec inference (strictly sample-isolated).

CRITICAL INVARIANT: Customer sample paths, filenames, raw bytes, and SHA-256 digests
NEVER enter ``SynthSpec.extra`` or any sealed corpus/runner output. Only numeric and
categorical style statistics (e.g. ``perturb_profile``, ``sample_rate``) and abstract
schema field keys are derived from sample inputs.
"""

from __future__ import annotations

import json
import math
import wave
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image

from ..media import parse_wav_mono_float32
from .detect import SynthDetectionResult, detect_synth_modality
from .spec import (
    DEFAULT_PERTURB_PROFILE_BY_MODALITY,
    SynthDifficulty,
    SynthModality,
    SynthSpec,
    TtsBackendName,
)

_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"})
_AUDIO_EXTENSIONS: frozenset[str] = frozenset({".wav", ".wave"})
_VALID_SCHEMA_TYPES: frozenset[str] = frozenset({"string", "currency", "decimal", "date", "int", "bool"})

_DEFAULT_DOMAIN_BY_MODALITY: dict[str, str] = {
    "ocr_document": "invoice",
    "speech_asr": "clinic_intake",
    "multimodal_vqa": "charts",
    "procedural_sim": "wordle",
}


@dataclass(frozen=True)
class SampleStyleStats:
    """Numeric and categorical style statistics extracted from one sample file.

    Deliberately carries NO path, filename, raw bytes, or content hash.
    """

    media_kind: Literal["image", "audio"]
    recommended_profile: str
    width: int | None = None
    height: int | None = None
    color_mode: str | None = None
    estimated_noise_sigma: float | None = None
    brightness: float | None = None
    contrast: float | None = None
    sample_rate: int | None = None
    duration_s: float | None = None
    rms_dbfs: float | None = None
    estimated_snr_db: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "media_kind": self.media_kind,
            "recommended_profile": self.recommended_profile,
        }
        for key in (
            "width",
            "height",
            "color_mode",
            "estimated_noise_sigma",
            "brightness",
            "contrast",
            "sample_rate",
            "duration_s",
            "rms_dbfs",
            "estimated_snr_db",
        ):
            val = getattr(self, key)
            if val is not None:
                payload[key] = val
        return payload


def _estimate_image_noise_sigma(gray: np.ndarray) -> float:
    """Fast robust noise-sigma estimate via 2D Laplacian median absolute deviation."""
    if gray.ndim != 2 or gray.shape[0] < 3 or gray.shape[1] < 3:
        return 0.0
    lap = (
        gray[:-2, 1:-1]
        + gray[2:, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        - 4.0 * gray[1:-1, 1:-1]
    )
    mad = float(np.median(np.abs(lap)))
    # For unit-variance Gaussian noise, 4-neighbor Laplacian has std sqrt(20) and MAD = 0.6745 * sqrt(20).
    sigma = mad / (0.6745 * math.sqrt(20.0))
    return round(max(0.0, sigma), 4)


def _recommend_document_profile(
    *,
    width: int,
    color_mode: str,
    noise_sigma: float,
    brightness: float,
    contrast: float,
) -> str:
    if color_mode == "1":
        return "fax"
    if color_mode == "L":
        if contrast < 32.0:
            return "thermal_faded"
        if noise_sigma >= 10.0 or width < 900:
            return "fax"
    if noise_sigma >= 12.0 or brightness < 140.0:
        return "phone_photo"
    if contrast < 28.0 and brightness > 180.0:
        return "thermal_faded"
    if noise_sigma < 1.5 and brightness >= 195.0:
        return "clean"
    return "office_scan"


def analyze_image_sample(path: str | Path) -> SampleStyleStats:
    """Extract numeric/categorical style stats from an image sample (zero sample retention)."""
    img_path = Path(path).expanduser()
    with Image.open(img_path) as img:
        img.load()
        width, height = img.size
        color_mode = str(img.mode)
        gray = np.asarray(img.convert("L"), dtype=np.float32)

    brightness = round(float(np.mean(gray)), 4)
    contrast = round(float(np.std(gray)), 4)
    noise_sigma = _estimate_image_noise_sigma(gray)
    profile = _recommend_document_profile(
        width=int(width),
        color_mode=color_mode,
        noise_sigma=noise_sigma,
        brightness=brightness,
        contrast=contrast,
    )
    return SampleStyleStats(
        media_kind="image",
        recommended_profile=profile,
        width=int(width),
        height=int(height),
        color_mode=color_mode,
        estimated_noise_sigma=noise_sigma,
        brightness=brightness,
        contrast=contrast,
    )


def _recommend_acoustic_profile(*, sample_rate: int, estimated_snr_db: float) -> str:
    if sample_rate <= 8_500:
        return "telephony_8k"
    if estimated_snr_db < 10.0:
        return "noisy_street"
    if estimated_snr_db < 18.0:
        return "call_center"
    if estimated_snr_db < 26.0:
        return "office"
    if estimated_snr_db < 35.0:
        return "studio"
    return "clean"


def analyze_audio_sample(path: str | Path) -> SampleStyleStats:
    """Extract acoustic style stats from a WAV sample via stdlib ``wave`` + ``parse_wav_mono_float32`` + numpy."""
    wav_path = Path(path).expanduser()
    raw = wav_path.read_bytes()

    # Probe standard PCM WAV header with stdlib wave when supported; always decode mono float32
    # via parse_wav_mono_float32 so 16-bit PCM, 32-bit PCM, and 32-bit IEEE float WAV all work.
    wave_sr: int | None = None
    try:
        with wave.open(str(wav_path), "rb") as wf:
            wave_sr = int(wf.getframerate())
    except (wave.Error, EOFError):
        wave_sr = None

    pcm, parsed_sr, num_frames = parse_wav_mono_float32(raw)
    sample_rate = int(wave_sr or parsed_sr)
    arr = np.asarray(pcm, dtype=np.float64).reshape(-1)
    duration_s = round(float(num_frames) / float(sample_rate), 4) if sample_rate > 0 else 0.0

    rms = float(np.sqrt(np.mean(arr**2))) if arr.size > 0 else 0.0
    rms_dbfs = round(20.0 * math.log10(max(rms, 1e-12)), 3)

    # Frame-level 20 ms RMS percentile SNR estimate.
    frame_len = max(16, int(sample_rate * 0.02))
    n_frames = max(1, arr.size // frame_len)
    if arr.size >= frame_len and n_frames >= 2:
        trimmed = arr[: n_frames * frame_len].reshape(n_frames, frame_len)
        frame_rms = np.sqrt(np.mean(trimmed**2, axis=1))
        noise_floor = float(np.percentile(frame_rms, 10))
        speech_level = float(np.percentile(frame_rms, 90))
        if speech_level <= 1e-12:
            snr_db = 0.0
        elif noise_floor <= 1e-9:
            snr_db = 60.0
        else:
            snr_db = float(np.clip(20.0 * math.log10(speech_level / noise_floor), 0.0, 60.0))
    else:
        snr_db = 40.0 if rms > 1e-5 else 0.0
    snr_db = round(snr_db, 3)

    profile = _recommend_acoustic_profile(sample_rate=sample_rate, estimated_snr_db=snr_db)
    return SampleStyleStats(
        media_kind="audio",
        recommended_profile=profile,
        sample_rate=sample_rate,
        duration_s=duration_s,
        rms_dbfs=rms_dbfs,
        estimated_snr_db=snr_db,
    )


def _classify_and_analyze_sample(path: str | Path) -> SampleStyleStats:
    p = Path(path).expanduser()
    ext = p.suffix.lower()
    if ext in _AUDIO_EXTENSIONS:
        return analyze_audio_sample(p)
    if ext in _IMAGE_EXTENSIONS:
        return analyze_image_sample(p)
    # Sniff magic bytes when extension is missing or non-standard.
    header = p.read_bytes()[:12]
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return analyze_audio_sample(p)
    return analyze_image_sample(p)


def _normalize_schema_dict(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitize a JSON schema or field map into abstract ``field_name -> field_type`` entries."""
    out: dict[str, Any] = {}
    if isinstance(raw.get("properties"), Mapping):
        for k, v in raw["properties"].items():
            key = str(k).strip()
            if not key or key.startswith("_"):
                continue
            if isinstance(v, Mapping):
                fmt = str(v.get("format") or "").strip().lower()
                raw_t = str(v.get("type") or "string").strip().lower()
                if fmt in ("date", "date-time"):
                    ftype = "date"
                elif raw_t == "integer":
                    ftype = "int"
                elif raw_t == "number":
                    ftype = "decimal"
                elif raw_t == "boolean":
                    ftype = "bool"
                else:
                    ftype = raw_t if raw_t in _VALID_SCHEMA_TYPES else "string"
                out[key] = ftype
            else:
                out[key] = "string"
        return out

    if isinstance(raw.get("fields"), Sequence) and not isinstance(raw.get("fields"), (str, bytes)):
        for item in raw["fields"]:
            if not isinstance(item, Mapping):
                continue
            key = str(item.get("name") or item.get("key") or "").strip()
            if not key or key.startswith("_"):
                continue
            raw_t = str(item.get("type") or "string").strip().lower()
            out[key] = raw_t if raw_t in _VALID_SCHEMA_TYPES else "string"
        return out

    for k, v in raw.items():
        key = str(k).strip()
        if not key or key.startswith("_"):
            continue
        if isinstance(v, str):
            raw_t = v.strip().lower()
            out[key] = raw_t if raw_t in _VALID_SCHEMA_TYPES else "string"
        elif isinstance(v, Mapping):
            raw_t = str(v.get("type") or "string").strip().lower()
            ftype = raw_t if raw_t in _VALID_SCHEMA_TYPES else "string"
            clean_meta: dict[str, Any] = {"type": ftype}
            for allowed_key in ("label", "min", "max", "symbol", "prefix"):
                if allowed_key in v and isinstance(v[allowed_key], (str, int, float)):
                    clean_meta[allowed_key] = v[allowed_key]
            out[key] = clean_meta if len(clean_meta) > 1 else ftype
        else:
            out[key] = "string"
    return out


def _majority_value(values: Sequence[str], default: str) -> str:
    if not values:
        return default
    counts = Counter(values)
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def infer_synth_spec(
    *,
    samples: Sequence[str | Path] = (),
    repo_root: str | Path | None = None,
    modality: SynthModality | str | None = None,
    domain: str | None = None,
    schema_path: str | Path | None = None,
    count: int = 100,
    seed: int = 42,
    languages: Sequence[str] | None = None,
    difficulty: SynthDifficulty = "mixed",
    tts_backend: TtsBackendName = "auto",
) -> SynthSpec:
    """Infer a deterministic, sample-isolated :class:`SynthSpec` from samples, repo, and schema.

    Sample files are inspected strictly for numeric/categorical style stats (profile, sample
    rate). Zero sample paths, filenames, raw bytes, or SHA-256 digests are retained.
    """
    detected: SynthDetectionResult | None = (
        detect_synth_modality(repo_root) if repo_root is not None else None
    )

    image_stats: list[SampleStyleStats] = []
    audio_stats: list[SampleStyleStats] = []
    for sample in samples:
        st = _classify_and_analyze_sample(sample)
        if st.media_kind == "image":
            image_stats.append(st)
        else:
            audio_stats.append(st)

    # Resolve modality: explicit > repo detection > sample media kind > default ocr_document.
    resolved_modality: str
    if modality is not None and str(modality).strip():
        resolved_modality = str(modality).strip().lower()
    elif detected is not None and detected.modality is not None:
        resolved_modality = detected.modality
    elif audio_stats and not image_stats:
        resolved_modality = "speech_asr"
    else:
        resolved_modality = "ocr_document"

    # Resolve domain: explicit > repo detection (when modality matches) > modality default.
    if domain is not None and str(domain).strip():
        resolved_domain = str(domain).strip()
    elif (
        detected is not None
        and detected.domain is not None
        and detected.modality == resolved_modality
    ):
        resolved_domain = detected.domain
    else:
        resolved_domain = _DEFAULT_DOMAIN_BY_MODALITY.get(resolved_modality, "invoice")

    # Resolve abstract field_schema: detected schema merged with explicit --schema JSON.
    field_schema: dict[str, Any] = {}
    if detected is not None and detected.inferred_field_schema:
        field_schema.update(_normalize_schema_dict(detected.inferred_field_schema))
    if schema_path is not None:
        schema_raw = json.loads(Path(schema_path).expanduser().read_text(encoding="utf-8"))
        if not isinstance(schema_raw, Mapping):
            raise ValueError(f"schema file must decode to a JSON object, got {type(schema_raw).__name__}")
        field_schema.update(_normalize_schema_dict(schema_raw))

    # Resolve perturb_profile and numeric/categorical style extras (ZERO sample identity/bytes).
    extra: dict[str, Any] = {}
    if resolved_modality == "ocr_document":
        perturb_profile = _majority_value(
            [s.recommended_profile for s in image_stats],
            DEFAULT_PERTURB_PROFILE_BY_MODALITY["ocr_document"],
        )
    elif resolved_modality == "speech_asr":
        perturb_profile = _majority_value(
            [s.recommended_profile for s in audio_stats],
            DEFAULT_PERTURB_PROFILE_BY_MODALITY["speech_asr"],
        )
        if audio_stats:
            rates = [int(s.sample_rate) for s in audio_stats if s.sample_rate is not None]
            if rates:
                target_sr = 8_000 if min(rates) <= 8_500 else 16_000
                extra["sample_rate"] = target_sr
    elif resolved_modality == "multimodal_vqa":
        perturb_profile = DEFAULT_PERTURB_PROFILE_BY_MODALITY["multimodal_vqa"]
    else:
        perturb_profile = DEFAULT_PERTURB_PROFILE_BY_MODALITY["procedural_sim"]

    # Resolve languages.
    if languages:
        resolved_languages = [str(lang).strip() for lang in languages if str(lang).strip()]
    elif detected is not None and detected.detected_languages:
        resolved_languages = list(detected.detected_languages)
    else:
        resolved_languages = ["en"]

    return SynthSpec(
        modality=resolved_modality,  # type: ignore[arg-type]
        domain=resolved_domain,
        count=int(count),
        seed=int(seed),
        languages=resolved_languages,
        difficulty=difficulty,
        perturb_profile=perturb_profile,
        field_schema=field_schema,
        tts_backend=tts_backend,
        extra=extra,
    )


__all__ = [
    "SampleStyleStats",
    "analyze_audio_sample",
    "analyze_image_sample",
    "infer_synth_spec",
]
