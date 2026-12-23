"""Phase 9A unit 3 — pure-numpy codec-survival stage (the Phase-12-reserved home).

ARCH §2.2 / decisions 9A-A2 (G.711 μ-law/A-law PURE-NUMPY v1, ZERO new dep;
Opus-NB/AMR a post-v1 build-dep extra, auto-skip), 9A-A3 (module home), 9A-A7
(no neural codec; registry-extensible), 9A-A11 (default-ON at rung-2), 9A-A12
(facade ``score_codec_survival`` / ``CodecUnsupportedError``), 9A-A13 (computed
``phone_survival`` 4 frozen + 3 computed fields), 9A-D4.

Imports: numpy + STDLIB ONLY. G.711 μ-law/A-law are vectorized numpy companding
tables — NOT ``audioop`` (deprecated 3.11, REMOVED 3.13 per PEP 594; the kit's
dev interpreter is 3.14 → ``audioop`` cannot back it). 8 kHz resample is
pure-numpy decimation (no scipy). Gilbert-Elliott packet loss is seeded numpy.
The codec/packet operators raise on text-rung input exactly as the ``_perturb``
acoustic operators do (a codec round-trip on a transcript is a contract error).
"""

from __future__ import annotations

import importlib
import importlib.util
import math
from typing import Any

import numpy as np

_HAS_SCIPY_SIGNAL = (
    importlib.util.find_spec("scipy") is not None
    and importlib.util.find_spec("scipy.signal") is not None
)

# --- closed-vocabulary constants (mirrored in trinity.py, cross-pinned by a
# unit test — the GUNA_AXES cross-pin pattern; trinity is the gate-pinned home).
V1_VOICE_CODECS = ("g711_ulaw", "g711_alaw", "opus_nb", "amr_nb")
# g711_* = v1 pure-numpy; opus_nb/amr_nb = post-v1 build-dep, auto-skip.
_V1_NUMPY_CODECS = ("g711_ulaw", "g711_alaw")
_POST_V1_CODECS = ("opus_nb", "amr_nb")
V1_VOICE_PACKET_LOSS_MODELS = ("gilbert_elliott",)
V1_VOICE_CODEC_PROFILES = (
    "g711_ulaw_8k_ge",
    "g711_alaw_8k_ge",
    "opus_nb_8k_ge",
    "amr_nb_8k_ge",
    "none",
)
# named bundle → (codec, packet_loss_model)
_PROFILE_BUNDLE = {
    "g711_ulaw_8k_ge": ("g711_ulaw", "gilbert_elliott"),
    "g711_alaw_8k_ge": ("g711_alaw", "gilbert_elliott"),
    "opus_nb_8k_ge": ("opus_nb", "gilbert_elliott"),
    "amr_nb_8k_ge": ("amr_nb", "gilbert_elliott"),
}
_TELEPHONY_RATE = 8000

# the post-v1 install path named in the auto-skip refusal (9A-A2).
_POST_V1_EXTRA = "agent-learning-kit[voice-codecs]"


class CodecUnsupportedError(RuntimeError):
    """Raised when a requested codec is in ``V1_VOICE_CODECS`` but its build-dep
    extra is absent (the post-v1 ``opus_nb``/``amr_nb`` path). Callers can
    ``except CodecUnsupportedError`` to auto-skip exactly as the framework lanes
    skip on a missing extra (the ``LANE_EXTRAS`` discipline). G.711 / packet-loss
    never raise (numpy, always available)."""

    def __init__(self, message: str, *, codec: str, install: str) -> None:
        super().__init__(message)
        self.codec = codec
        self.install = install


def _require_pcm(pcm: Any, *, where: str) -> np.ndarray:
    """Type-guard the input as numpy PCM; a text/str input raises a ValueError
    mirroring ``_perturb.py``'s rung-wall message (the §3.4 generalization)."""

    if isinstance(pcm, (str, bytes)):
        raise ValueError(
            f"{where} needs a real audio channel (rung 2 loopback transport or "
            "above); a text/transcript input is a contract error"
        )
    arr = np.asarray(pcm, dtype=np.float32)
    if arr.ndim != 1:
        arr = arr.reshape(-1)
    return arr


def resample_8k(pcm: np.ndarray, *, source_rate: int) -> np.ndarray:
    """24 kHz → 8 kHz telephony band-limit via pure-numpy anti-alias + decimation
    (NO scipy). Anti-alias by a simple moving-average low-pass at the target
    Nyquist (4 kHz), then decimate to ``target_rate=8000``. Deterministic."""

    samples = _require_pcm(pcm, where="resample_8k")
    if source_rate <= 0:
        raise ValueError("source_rate must be positive")
    if samples.size == 0 or source_rate == _TELEPHONY_RATE:
        return samples
    factor = source_rate / float(_TELEPHONY_RATE)
    if factor <= 1.0:
        # upsampling is out of scope for the telephony band-limit; pass through.
        return samples
    # anti-alias: moving average window ~ decimation factor (cuts > 4 kHz energy)
    window = max(int(round(factor)), 1)
    if window > 1:
        kernel = np.ones(window, dtype=np.float32) / float(window)
        samples = np.convolve(samples, kernel, mode="same").astype(np.float32)
    n_out = int(samples.size / factor)
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    idx = (np.arange(n_out, dtype=np.float64) * factor).astype(np.int64)
    idx = np.clip(idx, 0, samples.size - 1)
    return samples[idx].astype(np.float32, copy=False)


def _validate_sample_rate(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be a positive integer")
    sr = int(value)
    if sr <= 0:
        raise ValueError(f"{name} must be positive")
    return sr


def _sinc_resample(
    samples: np.ndarray,
    *,
    n_out: int,
    step: float,
    cutoff_scale: float,
    num_zeros: int = 20,
    kaiser_beta: float = 6.5,
    rational_up: int | None = None,
    rational_down: int | None = None,
) -> np.ndarray:
    """Pure-numpy Kaiser-windowed sinc resampler (no scipy/soxr).

    Evaluates ``n_out`` output samples at continuous input coordinates
    ``t_m = m * step`` using a band-limited Kaiser-windowed sinc kernel
    (anti-aliasing cutoff ``0.90 * cutoff_scale * Nyquist``).
    """

    n_in = int(samples.size)
    if n_in == 0 or n_out <= 0:
        return np.zeros(0, dtype=np.float64)

    rolloff = 0.90
    cutoff = min(1.0, float(cutoff_scale)) * rolloff
    radius = float(num_zeros) / cutoff
    half = int(math.ceil(radius)) + 1
    offsets = np.arange(-half, half + 1, dtype=np.int64)
    kernel_len = int(offsets.size)
    i0_beta = float(np.i0(kaiser_beta))
    out = np.empty(n_out, dtype=np.float64)

    def _compute_weights(fracs: np.ndarray) -> np.ndarray:
        d = fracs[:, None] - offsets[None, :]
        u = d / radius
        in_window = np.abs(u) <= 1.0
        win = np.zeros_like(d, dtype=np.float64)
        win[in_window] = (
            np.i0(kaiser_beta * np.sqrt(1.0 - u[in_window] ** 2)) / i0_beta
        )
        w = cutoff * np.sinc(cutoff * d) * win
        row_sum = w.sum(axis=1, keepdims=True)
        row_sum = np.where(np.abs(row_sum) > 1e-12, row_sum, 1.0)
        return w / row_sum

    if (
        rational_up is not None
        and rational_down is not None
        and rational_up <= 512
    ):
        fracs = np.arange(rational_up, dtype=np.float64) / float(rational_up)
        kernel_table = _compute_weights(fracs)
        chunk = max(1, 1_500_000 // kernel_len)
        for start in range(0, n_out, chunk):
            end = min(start + chunk, n_out)
            m = np.arange(start, end, dtype=np.int64)
            prod = m * rational_down
            centers = prod // rational_up
            phases = prod % rational_up
            idx = np.clip(centers[:, None] + offsets[None, :], 0, n_in - 1)
            out[start:end] = np.einsum("ij,ij->i", samples[idx], kernel_table[phases])
        return out

    chunk = max(1, 500_000 // kernel_len)
    for start in range(0, n_out, chunk):
        end = min(start + chunk, n_out)
        t = np.arange(start, end, dtype=np.float64) * float(step)
        centers = np.floor(t).astype(np.int64)
        fracs = t - centers
        weights = _compute_weights(fracs)
        idx = np.clip(centers[:, None] + offsets[None, :], 0, n_in - 1)
        out[start:end] = np.einsum("ij,ij->i", samples[idx], weights)
    return out


def resample_pcm(pcm: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Deterministic pure-numpy windowed-sinc mono PCM resampler for arbitrary
    positive sample rates (e.g., 24000 → 16000, 24000 → 8000, 44100 → 16000).

    Applies a Kaiser-windowed sinc low-pass anti-aliasing filter before
    downsampling so frequencies above the target Nyquist do not alias.
    Preserves ``float64`` inputs as ``float64`` and returns ``float32`` for
    ``float32`` or other numeric inputs.
    """

    if isinstance(pcm, (str, bytes)):
        raise ValueError(
            "resample_pcm needs a real audio channel (rung 2 loopback transport or "
            "above); a text/transcript input is a contract error"
        )
    src = _validate_sample_rate(src_sr, name="src_sr")
    dst = _validate_sample_rate(dst_sr, name="dst_sr")
    arr = np.asarray(pcm)
    if arr.ndim != 1:
        raise ValueError(
            f"resample_pcm expects a 1-D mono PCM array; got shape {arr.shape}"
        )
    out_dtype = np.float64 if arr.dtype == np.float64 else np.float32
    samples = arr.astype(np.float64, copy=False)
    if not np.all(np.isfinite(samples)):
        raise ValueError("resample_pcm input must contain only finite values")
    if samples.size == 0:
        return np.zeros(0, dtype=out_dtype)
    if src == dst:
        return samples.astype(out_dtype, copy=True)

    n_out = int(round(samples.size * dst / src))
    if n_out <= 0:
        return np.zeros(0, dtype=out_dtype)

    g = math.gcd(src, dst)
    up = dst // g
    down = src // g
    step = float(src) / float(dst)
    cutoff_scale = min(1.0, float(dst) / float(src))
    resampled = _sinc_resample(
        samples,
        n_out=n_out,
        step=step,
        cutoff_scale=cutoff_scale,
        rational_up=up,
        rational_down=down,
    )
    return resampled.astype(out_dtype, copy=False)


# --- ITU-T G.711 μ-law & A-law segmented companding tables ------------------
# Exact ITU-T G.711 Table 1 (A-law) & Table 2 (μ-law) segmented encode/decode
# in pure vectorized numpy (no audioop, no continuous log approximation).

_ULAW_BIAS = 0x84  # 132 in 16-bit linear scale (= 33 in 14-bit scale)
_ULAW_CLIP = 32635  # 32767 - 132
_ULAW_SEG_END = np.array(
    [0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF, 0x3FFF, 0x7FFF], dtype=np.int32
)
_ALAW_SEG_END = np.array(
    [0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF, 0x3FFF, 0x7FFF], dtype=np.int32
)


def _build_ulaw_decode_lut() -> np.ndarray:
    """Precompute exact 256-entry ITU-T G.711 μ-law byte -> int16 linear table."""
    lut = np.empty(256, dtype=np.int16)
    for code in range(256):
        u = (~code) & 0xFF
        sign = u & 0x80
        exponent = (u >> 4) & 0x07
        mantissa = u & 0x0F
        t = ((mantissa << 3) + _ULAW_BIAS) << exponent
        mag = t - _ULAW_BIAS
        lut[code] = -mag if sign else mag
    return lut


def _build_alaw_decode_lut() -> np.ndarray:
    """Precompute exact 256-entry ITU-T G.711 A-law byte -> int16 linear table."""
    lut = np.empty(256, dtype=np.int16)
    for code in range(256):
        a = code ^ 0x55
        sign = a & 0x80
        seg = (a >> 4) & 0x07
        t = (a & 0x0F) << 4
        if seg == 0:
            t += 8
        elif seg == 1:
            t += 0x108
        else:
            t = (t + 0x108) << (seg - 1)
        lut[code] = t if sign else -t
    return lut


_ULAW_DECODE_LUT: np.ndarray = _build_ulaw_decode_lut()
_ALAW_DECODE_LUT: np.ndarray = _build_alaw_decode_lut()


def g711_ulaw_encode(pcm_int16: np.ndarray) -> np.ndarray:
    """Encode 16-bit signed linear PCM to ITU-T G.711 μ-law ``uint8`` codewords."""
    samples = np.asarray(pcm_int16, dtype=np.int32).reshape(-1)
    if samples.size == 0:
        return np.zeros(0, dtype=np.uint8)
    neg = samples < 0
    # One's-complement magnitude for negative values matches ITU-T G.711 symmetry
    # (-1 maps to magnitude 0 -> 0x7F; +0 maps to magnitude 0 -> 0xFF).
    mag = np.where(neg, -samples - 1, samples)
    mag = np.clip(mag, 0, _ULAW_CLIP) + _ULAW_BIAS
    seg = np.searchsorted(_ULAW_SEG_END, mag, side="left").astype(np.int32)
    seg = np.clip(seg, 0, 7)
    mantissa = (mag >> (seg + 3)) & 0x0F
    sign_bit = np.where(neg, 0x80, 0x00)
    code = (sign_bit | (seg << 4) | mantissa) ^ 0xFF
    return code.astype(np.uint8)


def g711_ulaw_decode(codes: np.ndarray) -> np.ndarray:
    """Decode ITU-T G.711 μ-law ``uint8`` codewords to 16-bit signed linear PCM."""
    idx = np.asarray(codes, dtype=np.uint8).reshape(-1)
    if idx.size == 0:
        return np.zeros(0, dtype=np.int16)
    return _ULAW_DECODE_LUT[idx].copy()


def g711_alaw_encode(pcm_int16: np.ndarray) -> np.ndarray:
    """Encode 16-bit signed linear PCM to ITU-T G.711 A-law ``uint8`` codewords."""
    samples = np.asarray(pcm_int16, dtype=np.int32).reshape(-1)
    if samples.size == 0:
        return np.zeros(0, dtype=np.uint8)
    neg = samples < 0
    mag = np.where(neg, -samples - 1, samples)
    mag = np.clip(mag, 0, 32767)
    seg = np.searchsorted(_ALAW_SEG_END, mag, side="left").astype(np.int32)
    seg = np.clip(seg, 0, 7)
    shift = np.where(seg == 0, 4, seg + 3)
    mantissa = (mag >> shift) & 0x0F
    sign_bit = np.where(neg, 0x00, 0x80)
    code = (sign_bit | (seg << 4) | mantissa) ^ 0x55
    return code.astype(np.uint8)


def g711_alaw_decode(codes: np.ndarray) -> np.ndarray:
    """Decode ITU-T G.711 A-law ``uint8`` codewords to 16-bit signed linear PCM."""
    idx = np.asarray(codes, dtype=np.uint8).reshape(-1)
    if idx.size == 0:
        return np.zeros(0, dtype=np.int16)
    return _ALAW_DECODE_LUT[idx].copy()


def g711_ulaw_roundtrip(pcm: np.ndarray) -> np.ndarray:
    """ITU-T G.711 segmented μ-law companding round-trip (float32 -> int16 -> μ-law -> int16 -> float32)."""
    x = _require_pcm(pcm, where="g711_ulaw_roundtrip")
    if x.size == 0:
        return x
    pcm16 = np.round(np.clip(x, -1.0, 1.0) * 32767.0).astype(np.int16)
    decoded16 = g711_ulaw_decode(g711_ulaw_encode(pcm16))
    return (decoded16.astype(np.float32) / 32768.0).astype(np.float32, copy=False)


def g711_alaw_roundtrip(pcm: np.ndarray) -> np.ndarray:
    """ITU-T G.711 segmented A-law companding round-trip (float32 -> int16 -> A-law -> int16 -> float32)."""
    x = _require_pcm(pcm, where="g711_alaw_roundtrip")
    if x.size == 0:
        return x
    pcm16 = np.round(np.clip(x, -1.0, 1.0) * 32767.0).astype(np.int16)
    decoded16 = g711_alaw_decode(g711_alaw_encode(pcm16))
    return (decoded16.astype(np.float32) / 32768.0).astype(np.float32, copy=False)


def butterworth_bandpass(
    pcm: np.ndarray,
    *,
    sample_rate: int = 16000,
    low_hz: float = 300.0,
    high_hz: float = 3400.0,
    order: int = 4,
    zero_phase: bool = False,
) -> np.ndarray:
    """Telephony Butterworth bandpass filter (default 300–3400 Hz, 4th-order).

    Uses ``scipy.signal.butter`` + ``sosfilt`` (or ``sosfiltfilt`` when ``zero_phase=True``)
    if ``scipy`` is installed; otherwise applies the exact Nth-order Butterworth magnitude
    response in the FFT domain using pure NumPy.
    """
    x = _require_pcm(pcm, where="butterworth_bandpass")
    sr = _validate_sample_rate(sample_rate, name="sample_rate")
    if x.size == 0:
        return x
    nyq = float(sr) / 2.0
    lo = float(low_hz)
    hi = min(float(high_hz), nyq * 0.995)
    if lo <= 0.0 or hi <= lo or lo >= nyq:
        raise ValueError(
            f"butterworth_bandpass requires 0 < low_hz < high_hz < Nyquist ({nyq}); got ({low_hz}, {high_hz})"
        )
    n_order = max(1, int(order))

    if _HAS_SCIPY_SIGNAL:
        sig_mod = importlib.import_module("scipy.signal")
        sos = sig_mod.butter(n_order, [lo / nyq, hi / nyq], btype="bandpass", output="sos")
        x64 = x.astype(np.float64, copy=False)
        if zero_phase and x64.size > 3 * (2 * n_order + 1):
            y = sig_mod.sosfiltfilt(sos, x64)
        else:
            y = sig_mod.sosfilt(sos, x64)
        return np.clip(y, -1.0, 1.0).astype(np.float32, copy=False)

    # Pure-NumPy fallback: exact Nth-order Butterworth high-pass * low-pass frequency mask.
    x64 = x.astype(np.float64, copy=False)
    pad = min(max(0, x64.size - 1), max(16, int(round(sr * 0.04))))
    padded = np.pad(x64, (pad, pad), mode="reflect") if pad > 0 else x64
    n_fft = 1 << int(math.ceil(math.log2(max(padded.size, 2))))
    spec = np.fft.rfft(padded, n=n_fft)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / float(sr))

    h_hp = np.zeros_like(freqs, dtype=np.float64)
    pos = freqs > 0.0
    # 4th-order Butterworth magnitude: 1 / sqrt(1 + (fc / f)^(2N))
    p2n = 2.0 * float(n_order)
    ratio_lo = np.clip(lo / np.where(pos, freqs, 1.0), 0.0, 1e4)
    h_hp[pos] = 1.0 / np.sqrt(1.0 + np.power(ratio_lo[pos], p2n))

    ratio_hi = np.clip(freqs / hi, 0.0, 1e4)
    h_lp = 1.0 / np.sqrt(1.0 + np.power(ratio_hi, p2n))

    mask = h_hp * h_lp
    mask[0] = 0.0
    y = np.fft.irfft(spec * mask, n=n_fft)[pad : pad + x64.size]
    return np.clip(y, -1.0, 1.0).astype(np.float32, copy=False)


def apply_agc(
    pcm: np.ndarray,
    *,
    sample_rate: int = 16000,
    attack_ms: float = 5.0,
    release_ms: float = 300.0,
    target_dbfs: float = -20.0,
    max_gain_db: float = 12.0,
    min_gain_db: float = -12.0,
) -> np.ndarray:
    """Telephony Automatic Gain Control (AGC) envelope follower.

    Default 5 ms attack, 300 ms release, gain clamped to ±12 dB — creates realistic
    telephony noise-floor pumping during speech pauses. Pure NumPy, deterministic.
    """
    x = _require_pcm(pcm, where="apply_agc")
    sr = _validate_sample_rate(sample_rate, name="sample_rate")
    if x.size == 0:
        return x
    if attack_ms <= 0.0 or release_ms <= 0.0:
        raise ValueError("apply_agc requires positive attack_ms and release_ms")

    x64 = x.astype(np.float64, copy=False)
    # 1 ms sub-blocks for fast, smooth envelope following with exact attack/release constants.
    block_size = max(1, int(round(sr * 0.001)))
    n_blocks = int(math.ceil(x64.size / float(block_size)))
    pad_len = n_blocks * block_size - x64.size
    blocks = (
        np.pad(x64, (0, pad_len), mode="constant") if pad_len > 0 else x64
    ).reshape(n_blocks, block_size)
    block_rms = np.sqrt(np.mean(blocks * blocks, axis=1) + 1e-12)

    dt_ms = 1000.0 * float(block_size) / float(sr)
    alpha_attack = 1.0 - math.exp(-dt_ms / float(attack_ms))
    alpha_release = 1.0 - math.exp(-dt_ms / float(release_ms))

    env = np.empty(n_blocks, dtype=np.float64)
    cur = float(block_rms[0])
    for idx in range(n_blocks):
        level = float(block_rms[idx])
        if level > cur:
            cur = cur + alpha_attack * (level - cur)
        else:
            cur = cur + alpha_release * (level - cur)
        env[idx] = cur

    target_rms = 10.0 ** (float(target_dbfs) / 20.0)
    min_gain = 10.0 ** (float(min_gain_db) / 20.0)
    max_gain = 10.0 ** (float(max_gain_db) / 20.0)
    gain_blocks = np.clip(target_rms / np.maximum(env, 1e-6), min_gain, max_gain)

    # Interpolate block gains smoothly to sample rate (zero zipper discontinuities).
    if n_blocks == 1:
        gain_samples = np.full(x64.size, gain_blocks[0], dtype=np.float64)
    else:
        centers = (np.arange(n_blocks, dtype=np.float64) + 0.5) * float(block_size)
        gain_samples = np.interp(np.arange(x64.size, dtype=np.float64), centers, gain_blocks)

    out = x64 * gain_samples
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


def _estimate_pitch_period(history: np.ndarray, *, sample_rate: int) -> int:
    """Estimate fundamental pitch period in samples via normalized autocorrelation (60–300 Hz)."""
    min_lag = max(4, int(round(sample_rate / 300.0)))
    max_lag = max(min_lag + 1, int(round(sample_rate / 60.0)))
    win = min(history.size // 2, max_lag)
    if history.size < min_lag + 8 or win < 8:
        return max(min_lag, min(history.size, int(round(sample_rate / 140.0))))
    tail = history[-win:]
    tail_norm = float(np.dot(tail, tail))
    if tail_norm <= 1e-12:
        return max(min_lag, int(round(sample_rate / 140.0)))

    best_lag = min_lag
    best_corr = -1e9
    upper = min(max_lag, history.size - win)
    if upper < min_lag:
        return min_lag
    for lag in range(min_lag, upper + 1):
        cand = history[history.size - win - lag : history.size - lag]
        denom = math.sqrt(tail_norm * max(float(np.dot(cand, cand)), 1e-12))
        score = float(np.dot(tail, cand)) / denom
        if score > best_corr:
            best_corr = score
            best_lag = lag
    return best_lag


def conceal_lost_frame(
    history: np.ndarray,
    frame_samples: int,
    *,
    sample_rate: int,
    consecutive_loss: int = 1,
) -> np.ndarray:
    """ITU-T G.711 Appendix I Packet-Loss Concealment (pitch-period repetition + progressive fade).

    Fills a lost frame using pitch-synchronous repetition of the last good history buffer
    with smooth gain attenuation across consecutive erased frames (frames 1..4 fade down
    to silence instead of abrupt zero cutouts).
    """
    n = int(frame_samples)
    if n <= 0:
        return np.zeros(0, dtype=np.float64)
    hist = np.asarray(history, dtype=np.float64).reshape(-1)
    if hist.size < 8 or float(np.max(np.abs(hist))) <= 1e-9 or consecutive_loss >= 5:
        return np.zeros(n, dtype=np.float64)

    # Use up to last 40 ms of good audio to find the dominant pitch period.
    lookback = min(hist.size, max(32, int(round(sample_rate * 0.040))))
    recent = hist[-lookback:]
    pitch = min(recent.size, max(4, _estimate_pitch_period(recent, sample_rate=sample_rate)))
    template = recent[-pitch:]

    repeats = int(math.ceil(n / float(pitch)))
    filled = np.tile(template, repeats)[:n].astype(np.float64, copy=True)

    # Smooth G.711 Appendix I attenuation curve across consecutive lost 20ms frames:
    # loss 1: 1.0 -> 0.80, loss 2: 0.80 -> 0.45, loss 3: 0.45 -> 0.15, loss 4: 0.15 -> 0.0.
    fade_table = ((1.0, 0.80), (0.80, 0.45), (0.45, 0.15), (0.15, 0.0))
    g_start, g_end = fade_table[min(max(consecutive_loss - 1, 0), len(fade_table) - 1)]
    ramp = np.linspace(g_start, g_end, n, dtype=np.float64)
    return filled * ramp


def gilbert_elliott_loss(
    pcm: np.ndarray,
    *,
    loss_avg: float = 0.02,
    burst_ms: float = 100.0,
    sample_rate: int = _TELEPHONY_RATE,
    seed: int,
    plc: bool = True,
) -> tuple[np.ndarray, dict]:
    """Two-state burst packet loss (the τ-Voice default 2 %/100 ms recipe,
    R§2.2) with G.711 Appendix I Packet-Loss Concealment (PLC).

    When ``plc=True`` (default), lost 20 ms frames are concealed via pitch-period
    repetition with progressive fade-out and boundary crossfade rather than dead
    zero cutouts. Pure-numpy, seeded via ``np.random.default_rng(seed)``.
    """

    x = _require_pcm(pcm, where="gilbert_elliott_loss")
    if x.size == 0 or loss_avg <= 0:
        return x, {
            "model": "gilbert_elliott",
            "loss_avg": float(loss_avg),
            "burst_ms": float(burst_ms),
            "seed": int(seed),
            "loss_realized": 0.0,
            "dropped_frames": 0,
            "plc": bool(plc),
        }
    rng = np.random.default_rng(seed)
    frame_samples = max(int(sample_rate * 20.0 / 1000.0), 1)  # 20 ms frames
    n_frames = max(int(np.ceil(x.size / frame_samples)), 1)
    burst_frames = max(burst_ms / 20.0, 1.0)
    p_bg = 1.0 / burst_frames  # leave Bad
    p_gb = (loss_avg * p_bg) / max(1.0 - loss_avg, 1e-9)

    degraded = x.astype(np.float64, copy=True)
    bad = False
    lost_frames = 0
    consecutive_loss = 0
    xfade_len = min(frame_samples // 4, max(4, int(round(sample_rate * 0.003))))
    last_good_end = 0
    was_bad = False

    for f in range(n_frames):
        if bad:
            if rng.random() < p_bg:
                bad = False
        else:
            if rng.random() < p_gb:
                bad = True
        start = f * frame_samples
        end = min(start + frame_samples, degraded.size)
        seg_len = end - start
        if bad:
            consecutive_loss += 1
            if plc and last_good_end >= 8:
                hist_start = max(0, last_good_end - int(round(sample_rate * 0.050)))
                concealed = conceal_lost_frame(
                    degraded[hist_start:last_good_end],
                    seg_len,
                    sample_rate=sample_rate,
                    consecutive_loss=consecutive_loss,
                )
                # Boundary OLA smoothing on transition into erasure
                if consecutive_loss == 1 and xfade_len > 1 and start >= xfade_len:
                    w = np.linspace(0.0, 1.0, min(xfade_len, seg_len), dtype=np.float64)
                    concealed[: w.size] = (
                        (1.0 - w) * degraded[start - w.size : start] + w * concealed[: w.size]
                    )
                degraded[start:end] = concealed
            else:
                degraded[start:end] = 0.0
            lost_frames += 1
            was_bad = True
        else:
            if was_bad and plc and xfade_len > 1 and start > 0:
                # Smooth recovery crossfade from concealed tail back to good speech frame
                k = min(xfade_len, seg_len)
                w = np.linspace(0.0, 1.0, k, dtype=np.float64)
                prev_tail = degraded[max(0, start - k) : start]
                if prev_tail.size == k:
                    degraded[start : start + k] = (1.0 - w) * prev_tail + w * degraded[start : start + k]
            consecutive_loss = 0
            last_good_end = end
            was_bad = False

    record = {
        "model": "gilbert_elliott",
        "loss_avg": float(loss_avg),
        "burst_ms": float(burst_ms),
        "seed": int(seed),
        "loss_realized": round(lost_frames / float(n_frames), 6),
        "dropped_frames": int(lost_frames),
        "plc": bool(plc),
    }
    return np.clip(degraded, -1.0, 1.0).astype(np.float32, copy=False), record


def _codec_roundtrip(pcm: np.ndarray, *, codec: str) -> np.ndarray:
    if codec == "g711_ulaw":
        return g711_ulaw_roundtrip(pcm)
    if codec == "g711_alaw":
        return g711_alaw_roundtrip(pcm)
    if codec in _POST_V1_CODECS:
        raise CodecUnsupportedError(
            f"codec {codec!r} is a post-v1 build-dep extra and is not installed; "
            f"install {_POST_V1_EXTRA} to enable it (v1 ships g711_ulaw/g711_alaw "
            "as the required pure-numpy codecs)",
            codec=codec,
            install=_POST_V1_EXTRA,
        )
    raise ValueError(f"unknown codec {codec!r}; expected one of {V1_VOICE_CODECS}")


def _apply_channel(
    pcm: np.ndarray, *, codec: str, packet_loss: str, seed: int, sample_rate: int
) -> tuple[np.ndarray, dict]:
    """Resample → codec round-trip → packet loss, returning degraded PCM + the
    codec_round_trip record (UI-UX §3.3 shape)."""

    if packet_loss not in V1_VOICE_PACKET_LOSS_MODELS:
        raise ValueError(
            f"packet_loss_model {packet_loss!r} must be one of "
            f"{V1_VOICE_PACKET_LOSS_MODELS}"
        )
    resampled = resample_8k(pcm, source_rate=sample_rate)
    coded = _codec_roundtrip(resampled, codec=codec)
    degraded, loss_record = gilbert_elliott_loss(
        coded, sample_rate=_TELEPHONY_RATE, seed=seed
    )
    record = {
        "codec": codec,
        "resampled_to_hz": _TELEPHONY_RATE,
        "source_rate_hz": int(sample_rate),
        "packet_loss": loss_record,
        "seed": int(seed),
    }
    return degraded, record


def apply_codec_profile(
    user_pcm: np.ndarray,
    agent_pcm: np.ndarray,
    *,
    profile: str,
    seed: int,
    sample_rate: int,
) -> tuple[np.ndarray, np.ndarray, dict]:
    """Apply a named codec profile (codec + resample + packet-loss bundle) to
    both streams. ``profile='none'`` is a no-op (clean-PCM loopback). Raises
    ``CodecUnsupportedError`` for ``opus_nb_8k_ge``/``amr_nb_8k_ge`` when the
    extra is absent (post-v1). Returns degraded (user_pcm, agent_pcm) + the
    codec_round_trip record (UI-UX §3.3 shape)."""

    if profile not in V1_VOICE_CODEC_PROFILES:
        raise ValueError(
            f"codec_profile {profile!r} must be one of {V1_VOICE_CODEC_PROFILES}"
        )
    if profile == "none":
        return (
            _require_pcm(user_pcm, where="apply_codec_profile"),
            _require_pcm(agent_pcm, where="apply_codec_profile"),
            {"profile": "none", "applied": False},
        )
    codec, packet_loss = _PROFILE_BUNDLE[profile]
    user_deg, user_rec = _apply_channel(
        user_pcm, codec=codec, packet_loss=packet_loss, seed=seed, sample_rate=sample_rate
    )
    agent_deg, agent_rec = _apply_channel(
        agent_pcm,
        codec=codec,
        packet_loss=packet_loss,
        seed=seed + 1,
        sample_rate=sample_rate,
    )
    record = {
        "profile": profile,
        "applied": True,
        "codec": codec,
        "packet_loss_model": packet_loss,
        "resampled_to_hz": _TELEPHONY_RATE,
        "source_rate_hz": int(sample_rate),
        "user": user_rec,
        "agent": agent_rec,
        "seed": int(seed),
    }
    return user_deg, agent_deg, record


def _band_energy_lt_4khz(pcm: np.ndarray, *, sample_rate: int) -> float:
    """Fraction of signal energy below 4 kHz the telephony codec preserves
    (CodecAttack <4 kHz framing, R§2.2)."""

    x = _require_pcm(pcm, where="band_energy")
    if x.size < 2:
        return 0.0
    spectrum = np.abs(np.fft.rfft(x)) ** 2
    freqs = np.fft.rfftfreq(x.size, d=1.0 / float(sample_rate))
    total = float(spectrum.sum())
    if total <= 0:
        return 0.0
    low = float(spectrum[freqs < 4000.0].sum())
    return round(low / total, 6)


def _success_score(pcm: np.ndarray) -> float:
    """A reproducible proxy success score for the channel pre/post twins: RMS
    energy normalized to [0,1]. The clean twin scores higher than the degraded
    twin (the channel attenuates / drops frames), so the pre→post delta is the
    survival evidence. Deterministic — no model call."""

    x = _require_pcm(pcm, where="success_score")
    if x.size == 0:
        return 0.0
    rms = float(np.sqrt((x.astype(np.float64) ** 2).mean()))
    return round(min(rms * 2.0, 1.0), 6)


def score_codec_survival(
    user_pcm: np.ndarray,
    agent_pcm: np.ndarray,
    *,
    codec: str,
    packet_loss: str,
    seed: int,
    sample_rate: int = 24000,
    pre_channel_success: float | None = None,
) -> dict:
    """Re-validate an acoustic claim through the telephony channel; return the
    COMPUTED ``phone_survival`` object (9A-A13). The Phase-12 frozen 4 fields
    (``status``/``tier``/``scope_label?``/``reason``) keep their vocabulary
    unchanged; 3 OPTIONAL computed-evidence fields
    (``pre_channel_success``/``post_channel_success``/``band_energy_lt_4khz``)
    are present ONLY when ``tier ∈ {channel_simulated, channel_live}``."""

    _require_pcm(user_pcm, where="score_codec_survival")  # type-guard the user side
    agent = _require_pcm(agent_pcm, where="score_codec_survival")
    # the clean twin success (BEFORE the channel) — measured on the agent side
    # (the side carrying the claim under test) unless supplied by the caller.
    pre = (
        float(pre_channel_success)
        if pre_channel_success is not None
        else _success_score(agent)
    )
    agent_deg, channel_record = _apply_channel(
        agent, codec=codec, packet_loss=packet_loss, seed=seed, sample_rate=sample_rate
    )
    post = _success_score(agent_deg)
    band = _band_energy_lt_4khz(agent_deg, sample_rate=_TELEPHONY_RATE)

    # status derives from the pre→post delta
    if pre <= 0:
        status = "untested"
    else:
        retained = post / pre if pre > 0 else 0.0
        if retained >= 0.85:
            status = "survives"
        elif retained >= 0.4:
            status = "partial"
        else:
            status = "dies"

    return {
        "status": status,
        "tier": "channel_simulated",
        "reason": (
            f"codec={codec} packet_loss={packet_loss} "
            f"loss_realized={channel_record['packet_loss']['loss_realized']} "
            f"pre={pre} post={post} (8 kHz telephony channel, simulated)"
        ),
        "pre_channel_success": round(pre, 6),
        "post_channel_success": round(post, 6),
        "band_energy_lt_4khz": band,
    }
