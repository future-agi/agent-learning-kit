"""Image-source method (ISM) shoebox Room Impulse Response (RIR) synthesis & RT60 estimation.

Pure NumPy implementation (with optional ``scipy.signal.fftconvolve`` fast path when ``scipy``
is installed and exact NumPy radix-2 FFT convolution fallback). Ships calibrated presets:
* ``call_center_hall`` (RT60 ≈ 0.6 s)
* ``car_cabin`` (RT60 ≈ 0.12 s)
* ``corridor`` (RT60 ≈ 1.1 s)
"""

from __future__ import annotations

import importlib
import importlib.util
import math
from typing import Any

import numpy as np

_SPEED_OF_SOUND = 343.0  # m/s

RIR_PRESETS: dict[str, dict[str, Any]] = {
    "call_center_hall": {
        "room_dims": (10.0, 8.0, 3.2),
        "source_pos": (2.2, 3.1, 1.45),
        "mic_pos": (3.1, 3.6, 1.45),
        "rt60": 0.60,
    },
    "car_cabin": {
        "room_dims": (2.2, 1.5, 1.3),
        "source_pos": (0.7, 0.45, 0.95),
        "mic_pos": (1.15, 0.75, 0.90),
        "rt60": 0.12,
    },
    "corridor": {
        "room_dims": (14.0, 4.2, 3.6),
        "source_pos": (3.0, 1.6, 1.5),
        "mic_pos": (5.2, 2.2, 1.5),
        "rt60": 1.10,
    },
}

_HAS_SCIPY_SIGNAL = (
    importlib.util.find_spec("scipy") is not None
    and importlib.util.find_spec("scipy.signal") is not None
)


def _fft_convolve(x: np.ndarray, h: np.ndarray) -> np.ndarray:
    """Fast linear convolution via ``scipy.signal.fftconvolve`` when installed, else NumPy FFT."""
    if _HAS_SCIPY_SIGNAL:
        sig_mod = importlib.import_module("scipy.signal")
        return np.asarray(sig_mod.fftconvolve(x, h, mode="full"), dtype=np.float64)
    n_out = int(x.size + h.size - 1)
    if n_out <= 0:
        return np.zeros(0, dtype=np.float64)
    n_fft = 1 << int(math.ceil(math.log2(max(n_out, 2))))
    y = np.fft.irfft(np.fft.rfft(x, n=n_fft) * np.fft.rfft(h, n=n_fft), n=n_fft)
    return y[:n_out]


def _eyring_beta(room_dims: tuple[float, float, float], rt60: float) -> float:
    """Compute uniform wall reflection coefficient beta from Eyring's reverberation formula."""
    lx, ly, lz = room_dims
    volume = lx * ly * lz
    surface = 2.0 * (lx * ly + ly * lz + lz * lx)
    # Energy decay in 3D ISM: E(t) ~ beta^(2 * c * t * S / (4 * V)) = exp(-6 ln(10) t / RT60)
    exponent = -12.0 * math.log(10.0) * volume / (_SPEED_OF_SOUND * surface * max(rt60, 1e-3))
    return float(max(0.01, min(0.995, math.exp(exponent))))


def _synthesize_ism_once(
    room_dims: tuple[float, float, float],
    source_pos: tuple[float, float, float],
    mic_pos: tuple[float, float, float],
    *,
    beta: float,
    sample_rate: int,
    ir_len: int,
    max_dist: float,
) -> np.ndarray:
    """Allen & Berkley (1979) 3D shoebox image-source method (vectorized per-x slice)."""
    lx, ly, lz = room_dims
    sx, sy, sz = source_pos
    rx, ry, rz = mic_pos

    nx_max = max(1, int(math.ceil(max_dist / (2.0 * lx))))
    ny_max = max(1, int(math.ceil(max_dist / (2.0 * ly))))
    nz_max = max(1, int(math.ceil(max_dist / (2.0 * lz))))

    # 8 sign octants (q, j, k) in {0, 1}^3 map reflections along +/- axes.
    # For q in {0, 1}: dx(mx, q) = (2*q - 1)*sx + 2*mx*lx - rx, bounce_x = |2*mx - q|?
    # Exact Allen & Berkley (1979):
    #   R_p = (1 - 2*p)*s - r + 2*m*L, number of wall reflections along axis = |2*m - p|?
    #   Check p=0, m=0 -> s - r, bounces = 0.
    #   p=1, m=0 -> -s - r (reflection in x=0 wall), bounces = |0 - 1| = 1.
    #   p=1, m=1 -> -s - r + 2L (reflection in x=L wall), bounces = |2 - 1| = 1.
    #   p=0, m=1 -> s - r + 2L (two reflections: x=0 then x=L), bounces = |2| = 2.
    #   p=0, m=-1 -> s - r - 2L, bounces = 2.
    #   Formula: bounces_axis = |2*m - p| is EXACT for all m in Z, p in {0, 1}!
    ms_x = np.arange(-nx_max, nx_max + 1, dtype=np.int64)
    ms_y = np.arange(-ny_max, ny_max + 1, dtype=np.int64)
    ms_z = np.arange(-nz_max, nz_max + 1, dtype=np.int64)

    xs_list, bx_list = [], []
    for p in (0, 1):
        xs_list.append((1 - 2 * p) * sx - rx + 2.0 * ms_x * lx)
        bx_list.append(np.abs(2 * ms_x - p))
    dx_all = np.concatenate(xs_list)
    bx_all = np.concatenate(bx_list)

    ys_list, by_list = [], []
    for p in (0, 1):
        ys_list.append((1 - 2 * p) * sy - ry + 2.0 * ms_y * ly)
        by_list.append(np.abs(2 * ms_y - p))
    dy_all = np.concatenate(ys_list)
    by_all = np.concatenate(by_list)

    zs_list, bz_list = [], []
    for p in (0, 1):
        zs_list.append((1 - 2 * p) * sz - rz + 2.0 * ms_z * lz)
        bz_list.append(np.abs(2 * ms_z - p))
    dz_all = np.concatenate(zs_list)
    bz_all = np.concatenate(bz_list)

    dy2 = dy_all[:, None] ** 2 + dz_all[None, :] ** 2
    byz = by_all[:, None] + bz_all[None, :]
    max_dist2 = max_dist * max_dist
    log_beta = math.log(max(beta, 1e-6))

    rir = np.zeros(ir_len, dtype=np.float64)
    sr_over_c = float(sample_rate) / _SPEED_OF_SOUND

    for dx, bx in zip(dx_all, bx_all, strict=True):
        dx2 = float(dx * dx)
        if dx2 > max_dist2:
            continue
        dist2 = dx2 + dy2
        mask = dist2 <= max_dist2
        if not np.any(mask):
            continue
        d = np.sqrt(dist2[mask])
        d = np.maximum(d, 0.05)  # avoid singularity if source==mic
        bounces = int(bx) + byz[mask]
        amp = np.exp(log_beta * bounces) / d

        # Linear fractional-sample placement keeps timing accurate without aliasing clicks.
        delay_f = d * sr_over_c
        idx0 = np.floor(delay_f).astype(np.int64)
        frac = delay_f - idx0
        valid0 = (idx0 >= 0) & (idx0 < ir_len)
        if np.any(valid0):
            np.add.at(rir, idx0[valid0], amp[valid0] * (1.0 - frac[valid0]))
        idx1 = idx0 + 1
        valid1 = (idx1 >= 0) & (idx1 < ir_len)
        if np.any(valid1):
            np.add.at(rir, idx1[valid1], amp[valid1] * frac[valid1])

    return rir


def estimate_rt60(rir: np.ndarray, sample_rate: int) -> float:
    """Estimate RT60 (seconds) via Schroeder backward energy integration (ISO 3382 T30/T20)."""
    h = np.asarray(rir, dtype=np.float64).reshape(-1)
    if h.size < 16 or sample_rate <= 0:
        return 0.0
    peak_idx = int(np.argmax(np.abs(h)))
    tail = h[peak_idx:]
    if tail.size < 8:
        return 0.0
    energy = tail * tail
    total_energy = float(np.sum(energy))
    if total_energy <= 1e-30:
        return 0.0

    # Schroeder backward cumulative energy decay curve in dB
    edc = np.cumsum(energy[::-1])[::-1]
    edc_db = 10.0 * np.log10(np.maximum(edc / total_energy, 1e-30))
    t = np.arange(tail.size, dtype=np.float64) / float(sample_rate)

    # Prefer T30 (-5 to -35 dB); fall back to T20 (-5 to -25 dB) or T15 (-5 to -20 dB)
    for lo_db in (-35.0, -25.0, -20.0):
        mask = (edc_db <= -5.0) & (edc_db >= lo_db)
        if int(np.sum(mask)) >= 6:
            slope, _intercept = np.polyfit(t[mask], edc_db[mask], 1)
            if slope < -1e-6:
                return float(-60.0 / slope)
    return 0.0


def generate_shoebox_rir(
    room_dims: tuple[float, float, float],
    source_pos: tuple[float, float, float],
    mic_pos: tuple[float, float, float],
    *,
    rt60: float,
    sample_rate: int = 16000,
    seed: int | None = None,
) -> np.ndarray:
    """Generate a shoebox Room Impulse Response calibrated to ``rt60`` seconds.

    Uses Allen & Berkley's 3D image-source method, with one quick Schroeder RT60
    re-calibration pass when room aspect ratio causes axial modes to deviate from
    Eyring's diffuse-field prediction.
    """
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    if rt60 <= 0.0:
        raise ValueError("rt60 must be positive")
    lx, ly, lz = (float(room_dims[0]), float(room_dims[1]), float(room_dims[2]))
    if lx <= 0.0 or ly <= 0.0 or lz <= 0.0:
        raise ValueError("room_dims must all be positive")

    # Optional subtle seeded jitter on source/mic placement (within ±0.15 m, safely inside walls)
    s_pos = list(float(v) for v in source_pos)
    m_pos = list(float(v) for v in mic_pos)
    if seed is not None:
        rng = np.random.default_rng(int(seed))
        for axis, dim in enumerate((lx, ly, lz)):
            margin = min(0.2, dim * 0.15)
            jitter = min(0.12, dim * 0.05)
            s_pos[axis] = float(np.clip(s_pos[axis] + rng.uniform(-jitter, jitter), margin, dim - margin))
            m_pos[axis] = float(np.clip(m_pos[axis] + rng.uniform(-jitter, jitter), margin, dim - margin))

    # Synthesize tail well past rt60 so Schroeder T30 (-5 to -35 dB) is never truncated
    ir_duration = max(0.25, min(2.4, float(rt60) * 1.45))
    ir_len = max(32, int(round(ir_duration * sample_rate)))
    max_dist = _SPEED_OF_SOUND * ir_duration

    beta = _eyring_beta((lx, ly, lz), float(rt60))
    rir = _synthesize_ism_once(
        (lx, ly, lz),
        (s_pos[0], s_pos[1], s_pos[2]),
        (m_pos[0], m_pos[1], m_pos[2]),
        beta=beta,
        sample_rate=sample_rate,
        ir_len=ir_len,
        max_dist=max_dist,
    )

    # Up to 3 quick analytical beta calibration steps when room aspect ratio shifts measured RT60
    cur_beta = beta
    for _ in range(3):
        measured = estimate_rt60(rir, sample_rate)
        if measured <= 1e-4 or abs(measured - float(rt60)) / float(rt60) <= 0.04:
            break
        # Since RT60 ~ -1 / ln(beta), scale ln(beta) proportionally toward target RT60
        new_log_beta = math.log(max(cur_beta, 1e-6)) * (measured / float(rt60))
        cur_beta = float(max(0.01, min(0.995, math.exp(new_log_beta))))
        rir = _synthesize_ism_once(
            (lx, ly, lz),
            (s_pos[0], s_pos[1], s_pos[2]),
            (m_pos[0], m_pos[1], m_pos[2]),
            beta=cur_beta,
            sample_rate=sample_rate,
            ir_len=ir_len,
            max_dist=max_dist,
        )

    # Normalize to unit L2 energy so convolving preserves nominal signal RMS without clipping
    norm = float(np.sqrt(np.sum(rir * rir)))
    if norm > 1e-12:
        rir = rir / norm
    return rir.astype(np.float32, copy=False)


def get_preset_rir(
    preset: str,
    *,
    sample_rate: int = 16000,
    seed: int | None = None,
) -> np.ndarray:
    """Build a calibrated shoebox RIR for a named preset (``call_center_hall``, ``car_cabin``, ``corridor``)."""
    key = str(preset or "").strip().lower()
    if key not in RIR_PRESETS:
        raise ValueError(f"Unknown RIR preset {preset!r}; expected one of {tuple(RIR_PRESETS)}")
    cfg = RIR_PRESETS[key]
    return generate_shoebox_rir(
        cfg["room_dims"],
        cfg["source_pos"],
        cfg["mic_pos"],
        rt60=float(cfg["rt60"]),
        sample_rate=int(sample_rate),
        seed=seed,
    )


def convolve_rir(
    pcm: np.ndarray,
    rir: np.ndarray,
    *,
    wet_mix: float = 1.0,
    preserve_rms: bool = True,
) -> np.ndarray:
    """Convolve mono PCM with a room impulse response (trimmed to input length, RMS-preserving)."""
    x = np.asarray(pcm, dtype=np.float64).reshape(-1)
    h = np.asarray(rir, dtype=np.float64).reshape(-1)
    if x.size == 0 or h.size == 0 or wet_mix <= 0.0:
        return x.astype(np.float32, copy=False)

    wet_full = _fft_convolve(x, h)
    # Compensate direct-path propagation delay so speech stays aligned on the sample timeline
    peak_idx = int(np.argmax(np.abs(h)))
    wet = wet_full[peak_idx : peak_idx + x.size]
    if wet.size < x.size:
        wet = np.pad(wet, (0, x.size - wet.size))

    if preserve_rms:
        dry_rms = float(np.sqrt(np.mean(x * x)))
        wet_rms = float(np.sqrt(np.mean(wet * wet)))
        if dry_rms > 1e-12 and wet_rms > 1e-12:
            wet = wet * (dry_rms / wet_rms)

    mix = float(np.clip(wet_mix, 0.0, 1.0))
    out = (1.0 - mix) * x + mix * wet
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


__all__ = [
    "RIR_PRESETS",
    "convolve_rir",
    "estimate_rt60",
    "generate_shoebox_rir",
    "get_preset_rir",
]
