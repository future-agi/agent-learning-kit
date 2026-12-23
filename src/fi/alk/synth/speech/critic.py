"""Automated realism & physics critic for synthetic speech audio.

Pure-NumPy audio quality checks returning a list of failure reason strings
(empty list == pass):
* Duration bounds: dialogue ``[15.0, 45.0]`` s; single utterance ``[3.0, 15.0]`` s.
* Integrated loudness: ITU-R BS.1770-4 K-weighted LUFS in ``[-26.0, -16.0]``.
* Exact pre-mix voiced-stem SNR: measured directly from separate clean target and
  noise stems over VAD-voiced frames only (must land within ±2.0 dB of expected,
  with a calibration helper accurate to ±0.05 dB).
* Clipped-sample ratio: ``<= 1e-4`` unless ``clipping_mutation_active=True``.
* Energy-based VAD speech activity ratio: ``[0.4, 0.9]``.
* Multi-speaker overlap ratio within ``expected_overlap_band`` when provided.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np

DIALOGUE_DURATION_BAND_S: tuple[float, float] = (15.0, 45.0)
SINGLE_DURATION_BAND_S: tuple[float, float] = (3.0, 15.0)
LUFS_BAND: tuple[float, float] = (-26.0, -16.0)
MAX_CLIPPED_SAMPLE_RATIO: float = 1e-4
SPEECH_RATIO_BAND: tuple[float, float] = (0.4, 0.9)
DEFAULT_SNR_TOLERANCE_DB: float = 2.0


def _bs1770_k_weight(pcm: np.ndarray, sample_rate: int) -> np.ndarray:
    """Apply ITU-R BS.1770-4 two-stage K-weighting (high-shelf + RLB high-pass) in pure NumPy."""
    x = np.asarray(pcm, dtype=np.float64).reshape(-1)
    if x.size < 4:
        return x
    sr = float(sample_rate)

    # Stage 1: Head-effect high-shelf pre-filter (+4 dB above ~1.68 kHz)
    f0_s = min(1681.974450955533, sr * 0.45)
    g_db = 3.999843853973347
    q_s = 0.7071752369554196
    k_s = math.tan(math.pi * f0_s / sr)
    vh = 10.0 ** (g_db / 20.0)
    vb = vh ** 0.4996667741545416
    a0_s = 1.0 + k_s / q_s + k_s * k_s
    b0_s = (vh + vb * k_s / q_s + k_s * k_s) / a0_s
    b1_s = 2.0 * (k_s * k_s - vh) / a0_s
    b2_s = (vh - vb * k_s / q_s + k_s * k_s) / a0_s
    a1_s = 2.0 * (k_s * k_s - 1.0) / a0_s
    a2_s = (1.0 - k_s / q_s + k_s * k_s) / a0_s

    # Stage 2: Revised Low-frequency B-weighting (RLB) 2nd-order high-pass (~38.14 Hz)
    f0_h = min(38.13547087602444, sr * 0.45)
    q_h = 0.5003270373238773
    k_h = math.tan(math.pi * f0_h / sr)
    a0_h = 1.0 + k_h / q_h + k_h * k_h
    b0_h = 1.0 / a0_h
    b1_h = -2.0 / a0_h
    b2_h = 1.0 / a0_h
    a1_h = 2.0 * (k_h * k_h - 1.0) / a0_h
    a2_h = (1.0 - k_h / q_h + k_h * k_h) / a0_h

    pad = min(x.size - 1, max(32, int(round(sr * 0.05))))
    padded = np.pad(x, (pad, pad), mode="reflect")
    n_fft = 1 << int(math.ceil(math.log2(max(padded.size, 8))))
    spec = np.fft.rfft(padded, n=n_fft)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    omega = 2.0 * np.pi * freqs / sr
    z1 = np.exp(-1j * omega)
    z2 = z1 * z1

    h1 = (b0_s + b1_s * z1 + b2_s * z2) / (1.0 + a1_s * z1 + a2_s * z2)
    h2 = (b0_h + b1_h * z1 + b2_h * z2) / (1.0 + a1_h * z1 + a2_h * z2)
    filtered = np.fft.irfft(spec * h1 * h2, n=n_fft)
    return filtered[pad : pad + x.size]


def measure_integrated_lufs(pcm: np.ndarray, sample_rate: int) -> float:
    """Measure ITU-R BS.1770-4 gated integrated loudness in LUFS."""
    x = np.asarray(pcm, dtype=np.float64).reshape(-1)
    if x.size == 0 or sample_rate <= 0:
        return -120.0
    if float(np.max(np.abs(x))) <= 1e-12:
        return -120.0

    y = _bs1770_k_weight(x, int(sample_rate))
    block_len = max(1, int(round(0.400 * sample_rate)))
    hop_len = max(1, int(round(0.100 * sample_rate)))

    if y.size < block_len:
        mean_sq = float(np.mean(y * y))
        return -0.691 + 10.0 * math.log10(max(mean_sq, 1e-12))

    # Vectorized 400 ms block mean-square powers with 100 ms hop (75% overlap)
    cs = np.concatenate(([0.0], np.cumsum(y * y)))
    starts = np.arange(0, y.size - block_len + 1, hop_len, dtype=np.int64)
    block_powers = (cs[starts + block_len] - cs[starts]) / float(block_len)

    # Gate 1: absolute gate at -70 LUFS
    abs_thresh_power = 10.0 ** ((-70.0 + 0.691) / 10.0)
    above_abs = block_powers[block_powers > abs_thresh_power]
    if above_abs.size == 0:
        return -120.0

    # Gate 2: relative gate at -10 LU below ungated mean loudness
    ungated_lufs = -0.691 + 10.0 * math.log10(float(np.mean(above_abs)))
    rel_thresh_power = 10.0 ** (((ungated_lufs - 10.0) + 0.691) / 10.0)
    above_rel = above_abs[above_abs > rel_thresh_power]
    if above_rel.size == 0:
        return float(ungated_lufs)

    return float(-0.691 + 10.0 * math.log10(float(np.mean(above_rel))))


def normalize_lufs(
    pcm: np.ndarray,
    sample_rate: int,
    *,
    target_lufs: float = -20.0,
    peak_limit: float = 0.95,
) -> np.ndarray:
    """Scale mono PCM to hit ``target_lufs`` (ITU-R BS.1770) while honoring ``peak_limit``."""
    x = np.asarray(pcm, dtype=np.float64).reshape(-1)
    if x.size == 0:
        return np.zeros(0, dtype=np.float32)
    cur_lufs = measure_integrated_lufs(x, sample_rate)
    if cur_lufs <= -100.0:
        return x.astype(np.float32, copy=False)
    gain = 10.0 ** ((float(target_lufs) - cur_lufs) / 20.0)
    out = x * gain
    peak = float(np.max(np.abs(out)))
    if peak > peak_limit:
        out = out * (float(peak_limit) / peak)
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


def energy_vad_mask(
    pcm: np.ndarray,
    sample_rate: int,
    *,
    frame_ms: float = 20.0,
    rel_db_threshold: float = -26.0,
    abs_floor_rms: float = 1e-3,
) -> np.ndarray:
    """Energy-based per-sample boolean VAD mask over ``frame_ms`` frames."""
    x = np.asarray(pcm, dtype=np.float64).reshape(-1)
    if x.size == 0:
        return np.zeros(0, dtype=bool)
    frame_len = max(1, int(round(sample_rate * float(frame_ms) / 1000.0)))
    n_frames = int(math.ceil(x.size / float(frame_len)))
    pad = n_frames * frame_len - x.size
    frames = (np.pad(x, (0, pad)) if pad > 0 else x).reshape(n_frames, frame_len)
    frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
    if float(np.max(frame_rms)) <= abs_floor_rms:
        return np.zeros(x.size, dtype=bool)

    ref_rms = float(np.percentile(frame_rms, 95))
    thresh = max(abs_floor_rms, ref_rms * (10.0 ** (float(rel_db_threshold) / 20.0)))
    active_frames = frame_rms >= thresh
    sample_mask = np.repeat(active_frames, frame_len)[: x.size]
    return sample_mask


def compute_speech_ratio(pcm: np.ndarray, sample_rate: int, *, frame_ms: float = 20.0) -> float:
    """Fraction of clip duration containing active speech per energy VAD."""
    mask = energy_vad_mask(pcm, sample_rate, frame_ms=frame_ms)
    if mask.size == 0:
        return 0.0
    return float(np.mean(mask))


def measure_voiced_snr_db(
    clean_stem: np.ndarray,
    noise_stem: np.ndarray,
    sample_rate: int,
    *,
    frame_ms: float = 20.0,
) -> float:
    """Compute exact pre-mix SNR (dB) over voiced frames of ``clean_stem`` only."""
    clean = np.asarray(clean_stem, dtype=np.float64).reshape(-1)
    noise = np.asarray(noise_stem, dtype=np.float64).reshape(-1)
    n = min(clean.size, noise.size)
    if n == 0:
        return 0.0
    clean = clean[:n]
    noise = noise[:n]

    voiced = energy_vad_mask(clean, sample_rate, frame_ms=frame_ms)
    if not np.any(voiced):
        voiced = np.ones(n, dtype=bool)

    sig_power = float(np.mean(clean[voiced] ** 2))
    noise_power = float(np.mean(noise[voiced] ** 2))
    if sig_power <= 1e-24:
        return -120.0
    if noise_power <= 1e-24:
        return 120.0
    return float(10.0 * math.log10(sig_power / noise_power))


def calibrate_noise_to_voiced_snr(
    clean_stem: np.ndarray,
    noise_stem: np.ndarray,
    sample_rate: int,
    target_snr_db: float,
    *,
    frame_ms: float = 20.0,
) -> np.ndarray:
    """Scale ``noise_stem`` so ``measure_voiced_snr_db(clean_stem, scaled_noise, sr) == target_snr_db``."""
    clean = np.asarray(clean_stem, dtype=np.float64).reshape(-1)
    noise = np.asarray(noise_stem, dtype=np.float64).reshape(-1)
    if clean.size == 0 or noise.size == 0:
        return np.zeros(clean.size, dtype=np.float32)
    if noise.size < clean.size:
        noise = np.tile(noise, int(math.ceil(clean.size / float(noise.size))))[: clean.size]
    else:
        noise = noise[: clean.size]

    voiced = energy_vad_mask(clean, sample_rate, frame_ms=frame_ms)
    if not np.any(voiced):
        voiced = np.ones(clean.size, dtype=bool)

    sig_power = float(np.mean(clean[voiced] ** 2))
    noise_power = float(np.mean(noise[voiced] ** 2))
    if sig_power <= 1e-24 or noise_power <= 1e-24:
        return np.zeros(clean.size, dtype=np.float32)

    target_noise_power = sig_power / (10.0 ** (float(target_snr_db) / 10.0))
    scale = math.sqrt(target_noise_power / noise_power)
    return (noise * scale).astype(np.float32, copy=False)


def compute_overlap_ratio(
    speaker_stems: Sequence[np.ndarray],
    sample_rate: int,
    *,
    frame_ms: float = 20.0,
) -> float:
    """Compute fraction of active speech frames where >=2 speakers talk simultaneously."""
    if len(speaker_stems) < 2:
        return 0.0
    n = max(int(np.asarray(s).size) for s in speaker_stems)
    if n == 0:
        return 0.0
    active_counts = np.zeros(n, dtype=np.int32)
    for stem in speaker_stems:
        arr = np.asarray(stem, dtype=np.float64).reshape(-1)
        if arr.size < n:
            arr = np.pad(arr, (0, n - arr.size))
        mask = energy_vad_mask(arr[:n], sample_rate, frame_ms=frame_ms)
        active_counts += mask.astype(np.int32)
    any_active = int(np.sum(active_counts >= 1))
    if any_active == 0:
        return 0.0
    overlapping = int(np.sum(active_counts >= 2))
    return float(overlapping) / float(any_active)


def critique_audio(
    mixed: np.ndarray,
    sample_rate: int,
    *,
    clean_stem: np.ndarray | None = None,
    noise_stem: np.ndarray | None = None,
    expected_snr_db: float | None = None,
    snr_tolerance_db: float = DEFAULT_SNR_TOLERANCE_DB,
    is_dialogue: bool = False,
    clipping_mutation_active: bool = False,
    expected_overlap_band: tuple[float, float] | None = None,
    speaker_stems: Sequence[np.ndarray] | None = None,
) -> list[str]:
    """Run all automated speech realism & physics checks; returns list of failure reasons (empty == pass)."""
    reasons: list[str] = []
    arr = np.asarray(mixed, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return ["empty_audio"]
    if sample_rate <= 0:
        return ["invalid_sample_rate"]
    if not np.all(np.isfinite(arr)):
        return ["non_finite_audio"]

    # 1. Duration bounds
    duration_s = float(arr.size) / float(sample_rate)
    min_dur, max_dur = DIALOGUE_DURATION_BAND_S if is_dialogue else SINGLE_DURATION_BAND_S
    if duration_s < min_dur:
        reasons.append(f"duration_too_short:{duration_s:.2f}s<{min_dur:.1f}s")
    elif duration_s > max_dur:
        reasons.append(f"duration_too_long:{duration_s:.2f}s>{max_dur:.1f}s")

    # 2. Integrated LUFS (ITU-R BS.1770 K-weighting)
    lufs = measure_integrated_lufs(arr, sample_rate)
    lo_lufs, hi_lufs = LUFS_BAND
    if lufs < lo_lufs:
        reasons.append(f"lufs_too_quiet:{lufs:.2f}<{lo_lufs:.1f}")
    elif lufs > hi_lufs:
        reasons.append(f"lufs_too_loud:{lufs:.2f}>{hi_lufs:.1f}")

    # 3. Exact pre-mix voiced-stem SNR
    if clean_stem is not None and noise_stem is not None and expected_snr_db is not None:
        measured_snr = measure_voiced_snr_db(clean_stem, noise_stem, sample_rate)
        if abs(measured_snr - float(expected_snr_db)) > float(snr_tolerance_db):
            reasons.append(
                f"voiced_snr_out_of_tolerance:{measured_snr:.2f}dB_vs_{float(expected_snr_db):.2f}dB"
            )

    # 4. Clipped-sample ratio
    if not clipping_mutation_active:
        clipped_ratio = float(np.mean(np.abs(arr) >= 0.99))
        if clipped_ratio > MAX_CLIPPED_SAMPLE_RATIO:
            reasons.append(
                f"clipped_sample_ratio_exceeded:{clipped_ratio:.6f}>{MAX_CLIPPED_SAMPLE_RATIO:.6f}"
            )

    # 5. Energy VAD speech ratio (measure on clean_stem if available, else mixed)
    vad_source = clean_stem if clean_stem is not None else arr
    speech_ratio = compute_speech_ratio(vad_source, sample_rate)
    lo_sr, hi_sr = SPEECH_RATIO_BAND
    if speech_ratio < lo_sr:
        reasons.append(f"speech_ratio_too_low:{speech_ratio:.3f}<{lo_sr:.2f}")
    elif speech_ratio > hi_sr:
        reasons.append(f"speech_ratio_too_high:{speech_ratio:.3f}>{hi_sr:.2f}")

    # 6. Multi-speaker overlap ratio within requested band
    if expected_overlap_band is not None and speaker_stems is not None and len(speaker_stems) >= 2:
        ov_lo, ov_hi = float(expected_overlap_band[0]), float(expected_overlap_band[1])
        overlap_ratio = compute_overlap_ratio(speaker_stems, sample_rate)
        if overlap_ratio < ov_lo or overlap_ratio > ov_hi:
            reasons.append(
                f"overlap_ratio_out_of_band:{overlap_ratio:.3f}_not_in_[{ov_lo:.3f},{ov_hi:.3f}]"
            )

    return reasons


__all__ = [
    "DEFAULT_SNR_TOLERANCE_DB",
    "DIALOGUE_DURATION_BAND_S",
    "LUFS_BAND",
    "MAX_CLIPPED_SAMPLE_RATIO",
    "SINGLE_DURATION_BAND_S",
    "SPEECH_RATIO_BAND",
    "calibrate_noise_to_voiced_snr",
    "compute_overlap_ratio",
    "compute_speech_ratio",
    "critique_audio",
    "energy_vad_mask",
    "measure_integrated_lufs",
    "measure_voiced_snr_db",
    "normalize_lufs",
]
