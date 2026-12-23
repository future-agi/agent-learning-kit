"""Acoustic perturbation pipeline, speech quality gates, and RIFF PCM16 WAV encoding."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from ...harness.corpora.manifest import RenderPolicy
from ...harness.corpora.render import encode_pcm16_wav
from ...live import _codec
from ...live._perturb import (
    SYNTH_ACOUSTIC_PROFILES,
    apply_reverb_blend,
    apply_room_rir,
    apply_soundscape_layer,
    apply_synth_acoustic_chain,
    bandpass_filter,
    clipping_distortion,
    doppler_vehicle_passby,
    fast_speech_rate,
    mains_hum,
    mix_babble,
    mix_colored_noise,
    modulated_traffic_noise,
    normalize_loudness,
    packet_loss_jitter,
    pitch_shift,
    resolve_synth_acoustic_profile,
    speed_perturb,
    street_horn_burst,
    whisper_low_snr,
)
from ..quality import QualityGateResult
from .critic import (
    critique_audio,
    measure_integrated_lufs,
    measure_voiced_snr_db,
)

DEFAULT_MAX_PEAK = 0.99
DEFAULT_MAX_PRE_LIMITER_PEAK = 1.5
DEFAULT_MAX_CLIPPED_FRACTION = 0.001
DEFAULT_MIN_RMS_DBFS = -45.0
DEFAULT_MIN_SEC_PER_PHONEME = 0.03
DEFAULT_MAX_SEC_PER_PHONEME = 0.30
DEFAULT_MAX_SPECTRAL_FLATNESS = 0.72
DEFAULT_MIN_SPECTRAL_FLATNESS = 0.001
DEFAULT_MAX_SINGLE_BIN_RATIO = 0.55
DEFAULT_MIN_ACTIVE_FORMANT_BANDS = 3

# Four speech-formant bands inside 8 kHz Nyquist (4000 Hz) so gating works identically
# for 16 kHz wideband and 8 kHz telephony_8k corpora.
_SPEECH_FORMANT_BANDS_HZ: tuple[tuple[float, float], ...] = (
    (80.0, 400.0),
    (400.0, 1000.0),
    (1000.0, 2200.0),
    (2200.0, 3800.0),
)


@dataclass(frozen=True)
class ProcessedAudio:
    """Acoustic-chain output bundled with encoded RIFF PCM16 mono WAV bytes and audit metadata."""

    pcm: np.ndarray
    sample_rate: int
    wav_bytes: bytes
    duration_s: float
    stanza: dict[str, Any]
    metrics: dict[str, Any]


def target_sample_rate_for_profile(profile: str, *, policy: RenderPolicy | None = None) -> int:
    """Resolve target WAV sample rate: 8 kHz for ``telephony_8k``, else ``policy.audio_sample_rate`` (16 kHz)."""
    if policy is not None:
        return int(policy.audio_sample_rate)
    if profile == "telephony_8k":
        return 8_000
    return 16_000


def render_policy_for_profile(profile: str, *, base: RenderPolicy | None = None) -> RenderPolicy:
    """Return a :class:`RenderPolicy` whose ``audio_sample_rate`` matches the acoustic profile."""
    if base is not None:
        return base
    sr = 8_000 if profile == "telephony_8k" else 16_000
    return RenderPolicy(audio_sample_rate=sr)


def _compute_spectral_speech_metrics(pcm: np.ndarray, sample_rate: int) -> dict[str, float | int]:
    """Compute averaged short-time spectral flatness, single-bin concentration, and formant-band count."""
    x = np.asarray(pcm, dtype=np.float64)
    if x.size < 32:
        return {
            "spectral_flatness": 0.0,
            "peak_bin_ratio": 1.0,
            "active_formant_bands": 0,
            "ac_rms": 0.0,
        }

    # Remove DC offset before spectral analysis so flat DC cannot fake spectral energy.
    x_ac = x - float(np.mean(x))
    ac_rms = float(np.sqrt(np.mean(x_ac**2)))
    if ac_rms <= 1e-12:
        return {
            "spectral_flatness": 0.0,
            "peak_bin_ratio": 1.0,
            "active_formant_bands": 0,
            "ac_rms": ac_rms,
        }

    # Frame-averaged Welch-style power spectrum (32 ms Hann frames, 50% overlap).
    frame_len = max(128, min(x_ac.size, 1 << int(math.ceil(math.log2(max(64, int(sample_rate * 0.032)))))))
    hop = max(64, frame_len // 2)
    window = np.hanning(frame_len)
    win_energy = float(np.sum(window**2)) or 1.0

    n_frames = max(1, 1 + (x_ac.size - frame_len) // hop)
    acc_power = np.zeros(frame_len // 2 + 1, dtype=np.float64)
    for idx in range(n_frames):
        start = idx * hop
        frame = x_ac[start : start + frame_len]
        if frame.size < frame_len:
            padded = np.zeros(frame_len, dtype=np.float64)
            padded[: frame.size] = frame
            frame = padded
        spec = np.fft.rfft(frame * window)
        acc_power += (np.abs(spec) ** 2) / win_energy
    avg_power = acc_power / float(n_frames)
    freqs = np.fft.rfftfreq(frame_len, d=1.0 / float(sample_rate))

    upper_hz = min(3800.0, float(sample_rate) * 0.49)
    speech_mask = (freqs >= 80.0) & (freqs <= upper_hz)
    speech_power = avg_power[speech_mask]
    total_speech_power = float(np.sum(speech_power))
    if speech_power.size == 0 or total_speech_power <= 1e-24:
        return {
            "spectral_flatness": 0.0,
            "peak_bin_ratio": 1.0,
            "active_formant_bands": 0,
            "ac_rms": ac_rms,
        }

    eps = 1e-24
    geom_mean = float(np.exp(np.mean(np.log(speech_power + eps))))
    arith_mean = float(np.mean(speech_power)) + eps
    spectral_flatness = geom_mean / arith_mean
    peak_bin_ratio = float(np.max(speech_power)) / total_speech_power

    active_bands = 0
    for lo_hz, hi_hz in _SPEECH_FORMANT_BANDS_HZ:
        band_hi = min(hi_hz, upper_hz)
        if band_hi <= lo_hz:
            continue
        band_mask = (freqs >= lo_hz) & (freqs < band_hi)
        band_energy = float(np.sum(avg_power[band_mask]))
        if (band_energy / total_speech_power) >= 0.02:
            active_bands += 1

    return {
        "spectral_flatness": round(spectral_flatness, 6),
        "peak_bin_ratio": round(peak_bin_ratio, 6),
        "active_formant_bands": int(active_bands),
        "ac_rms": round(ac_rms, 8),
    }


def _probe_pre_limiter_clipping(
    raw_arr: np.ndarray,
    *,
    src_sr: int,
    profile: str,
    seed: int,
    background_clips: Sequence[np.ndarray],
    overrides: Mapping[str, Any] | None,
    clip_threshold: float = DEFAULT_MAX_PEAK,
) -> tuple[float, float]:
    """Measure peak overshoot and clipped sample fraction BEFORE the chain's final 0.95 ceiling.

    Reverb, colored noise, babble mixing, or bandpass filtering can saturate samples past
    ``±1.0`` and get hard-clipped inside the chain before the final rescale to ``0.95``
    hides the peak. Tracking pre-limiter peak and ``clipped_fraction`` exposes hidden clipping.
    """
    cfg = dict(SYNTH_ACOUSTIC_PROFILES[profile])
    if overrides is not None:
        cfg.update(overrides)

    has_post_norm_stage = bool(
        (cfg["speed_factor"] is not None and abs(float(cfg["speed_factor"]) - 1.0) > 1e-9)
        or (cfg["pitch_semitones"] is not None and abs(float(cfg["pitch_semitones"])) > 1e-9)
        or (
            cfg["reverb_decay"] is not None
            and float(cfg["reverb_decay"]) > 0.0
            and int(cfg["reverb_taps"]) >= 1
        )
        or (cfg["noise_color"] is not None and cfg["noise_snr_db"] is not None)
        or (cfg["babble_snr_db"] is not None and len(background_clips) > 0)
        or (cfg["bandpass"] is not None)
    )
    if not has_post_norm_stage:
        return 0.0, 0.0

    cur_sr = int(src_sr)
    out = raw_arr.astype(np.float32, copy=True)
    peak_limit = float(cfg["peak_limit"]) if cfg["peak_limit"] is not None else 0.95

    if cfg["target_dbfs"] is not None:
        out = normalize_loudness(
            out,
            target_dbfs=float(cfg["target_dbfs"]),
            peak_limit=peak_limit,
            sample_rate=cur_sr,
            seed=seed,
        )

    max_peak_seen = float(np.max(np.abs(out))) if out.size > 0 else 0.0
    max_clipped_frac = 0.0

    def _observe(sig: np.ndarray) -> None:
        nonlocal max_peak_seen, max_clipped_frac
        if sig.size == 0:
            return
        abs_sig = np.abs(sig)
        stage_peak = float(np.max(abs_sig))
        stage_clip_frac = float(np.mean(abs_sig >= clip_threshold))
        if stage_peak > max_peak_seen:
            max_peak_seen = stage_peak
        if stage_clip_frac > max_clipped_frac:
            max_clipped_frac = stage_clip_frac

    if cfg["speed_factor"] is not None and abs(float(cfg["speed_factor"]) - 1.0) > 1e-9:
        out = speed_perturb(
            out,
            sample_rate=cur_sr,
            factor=float(cfg["speed_factor"]),
            seed=seed + 11,
        )
        _observe(out)

    if cfg["pitch_semitones"] is not None and abs(float(cfg["pitch_semitones"])) > 1e-9:
        out = pitch_shift(
            out,
            sample_rate=cur_sr,
            semitones=float(cfg["pitch_semitones"]),
            seed=seed + 23,
        )
        _observe(out)

    if (
        cfg["reverb_decay"] is not None
        and float(cfg["reverb_decay"]) > 0.0
        and int(cfg["reverb_taps"]) >= 1
    ):
        out = apply_reverb_blend(
            out,
            decay=float(cfg["reverb_decay"]),
            delay_ms=float(cfg["reverb_delay_ms"]),
            taps=int(cfg["reverb_taps"]),
            sample_rate=cur_sr,
            seed=seed + 37,
        )
        _observe(out)

    if cfg["noise_color"] is not None and cfg["noise_snr_db"] is not None:
        out = mix_colored_noise(
            out,
            color=str(cfg["noise_color"]),
            snr_db=float(cfg["noise_snr_db"]),
            sample_rate=cur_sr,
            seed=seed + 53,
        )
        _observe(out)

    if cfg["babble_snr_db"] is not None and len(background_clips) > 0:
        out = mix_babble(
            out,
            background_clips=background_clips,
            snr_db=float(cfg["babble_snr_db"]),
            sample_rate=cur_sr,
            seed=seed + 71,
        )
        _observe(out)

    if cfg["bandpass"] is not None:
        low_hz, high_hz = cfg["bandpass"]
        out = bandpass_filter(
            out,
            sample_rate=cur_sr,
            low_hz=float(low_hz),
            high_hz=float(high_hz),
            seed=seed,
        )
        _observe(out)

    return max_peak_seen, max_clipped_frac


def check_audio_quality(
    pcm: np.ndarray,
    sample_rate: int,
    *,
    phoneme_estimate: int,
    policy: RenderPolicy | None = None,
    max_peak: float = DEFAULT_MAX_PEAK,
    min_rms_dbfs: float = DEFAULT_MIN_RMS_DBFS,
    min_sec_per_phoneme: float = DEFAULT_MIN_SEC_PER_PHONEME,
    max_sec_per_phoneme: float = DEFAULT_MAX_SEC_PER_PHONEME,
    pre_limiter_peak: float | None = None,
    clipped_fraction: float | None = None,
    max_pre_limiter_peak: float = DEFAULT_MAX_PRE_LIMITER_PEAK,
    max_clipped_fraction: float = DEFAULT_MAX_CLIPPED_FRACTION,
) -> QualityGateResult:
    """Enforce deterministic speech-audio quality gates before corpus sealing."""
    eff_policy = policy if policy is not None else RenderPolicy(audio_sample_rate=sample_rate)
    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return QualityGateResult.reject("empty_audio")
    if not np.all(np.isfinite(arr)):
        return QualityGateResult.reject("non_finite_audio")

    duration_s = float(arr.size) / float(sample_rate)
    peak = float(np.max(np.abs(arr)))
    out_clipped_frac = float(np.mean(np.abs(arr) >= max_peak))
    eff_pre_limiter_peak = (
        max(peak, float(pre_limiter_peak)) if pre_limiter_peak is not None else peak
    )
    eff_clipped_fraction = (
        max(out_clipped_frac, float(clipped_fraction))
        if clipped_fraction is not None
        else out_clipped_frac
    )
    rms = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2)))
    rms_dbfs = 20.0 * math.log10(max(rms, 1e-12))
    sec_per_phoneme = duration_s / float(max(1, int(phoneme_estimate)))
    spec_metrics = _compute_spectral_speech_metrics(arr, sample_rate)

    metrics: dict[str, Any] = {
        "duration_s": round(duration_s, 4),
        "peak": round(peak, 6),
        "pre_limiter_peak": round(eff_pre_limiter_peak, 6),
        "clipped_fraction": round(eff_clipped_fraction, 6),
        "rms_dbfs": round(rms_dbfs, 3),
        "sec_per_phoneme": round(sec_per_phoneme, 4),
        **spec_metrics,
    }

    if (
        peak >= max_peak
        or eff_pre_limiter_peak > max_pre_limiter_peak
        or eff_clipped_fraction > max_clipped_fraction
    ):
        return QualityGateResult.reject("audio_clipped", **metrics)

    # Reject flat DC signals (high DC level, near-zero AC variance).
    if float(spec_metrics["ac_rms"]) <= 1e-5:
        if rms_dbfs <= min_rms_dbfs:
            return QualityGateResult.reject("audio_silent", **metrics)
        return QualityGateResult.reject("degenerate_dc_audio", **metrics)

    if rms_dbfs <= min_rms_dbfs:
        return QualityGateResult.reject("audio_silent", **metrics)

    if duration_s < eff_policy.audio_min_seconds:
        return QualityGateResult.reject("duration_too_short", **metrics)
    if duration_s > eff_policy.audio_max_seconds:
        return QualityGateResult.reject("duration_too_long", **metrics)

    if sec_per_phoneme < min_sec_per_phoneme:
        return QualityGateResult.reject("speech_rate_too_fast", **metrics)
    if sec_per_phoneme > max_sec_per_phoneme:
        return QualityGateResult.reject("speech_rate_too_slow", **metrics)

    # Multi-band formant & spectral flatness guard against sine waves, beeps, and flat white noise.
    sf = float(spec_metrics["spectral_flatness"])
    peak_ratio = float(spec_metrics["peak_bin_ratio"])
    active_bands = int(spec_metrics["active_formant_bands"])
    if (
        active_bands < DEFAULT_MIN_ACTIVE_FORMANT_BANDS
        or peak_ratio >= DEFAULT_MAX_SINGLE_BIN_RATIO
        or sf < DEFAULT_MIN_SPECTRAL_FLATNESS
    ):
        return QualityGateResult.reject("degenerate_tonal_audio", **metrics)
    if sf > DEFAULT_MAX_SPECTRAL_FLATNESS:
        return QualityGateResult.reject("degenerate_noise_audio", **metrics)

    return QualityGateResult.ok(**metrics)


def _normalize_acoustic_mutation(
    item: str | Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    if isinstance(item, str):
        return item.strip().lower(), {}
    if isinstance(item, Mapping):
        op_name = str(item.get("op") or item.get("operator") or "").strip().lower()
        if not op_name:
            raise ValueError(f"acoustic mutation mapping missing 'op': {item!r}")
        kwargs = {k: v for k, v in item.items() if k not in ("op", "operator")}
        return op_name, kwargs
    raise TypeError(f"invalid acoustic mutation spec {item!r}")


def apply_acoustic_mutations(
    pcm: np.ndarray,
    *,
    sample_rate: int,
    mutations: Sequence[str | Mapping[str, Any]] = (),
    seed: int = 0,
    background_clips: Sequence[np.ndarray] = (),
) -> tuple[np.ndarray, int, list[dict[str, Any]]]:
    """Apply composable Wave 1 acoustic edge-case mutation operators deterministically."""
    cur = np.asarray(pcm, dtype=np.float32).reshape(-1).copy()
    cur_sr = int(sample_rate)
    applied: list[dict[str, Any]] = []

    for idx, raw_mut in enumerate(mutations):
        op, kwargs = _normalize_acoustic_mutation(raw_mut)
        op_seed = int(seed) + 1009 + idx * 17
        if op == "street_horn_burst":
            cur = street_horn_burst(cur, sr=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "clipping_distortion":
            cur = clipping_distortion(cur, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "packet_loss_jitter":
            cur = packet_loss_jitter(cur, sr=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op in ("fast_speech_rate", "speed_perturb"):
            factor = float(kwargs.get("factor", kwargs.get("rate", 1.22)))
            cur = fast_speech_rate(cur, sr=cur_sr, factor=factor, seed=op_seed)
            applied.append({"operator": "fast_speech_rate", "factor": factor, "seed": op_seed})
        elif op == "whisper_low_snr":
            cur = whisper_low_snr(cur, sr=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "call_center_crosstalk":
            snr_db = float(kwargs.get("snr_db", 12.0))
            if background_clips:
                cur = mix_babble(
                    cur,
                    background_clips=background_clips,
                    snr_db=snr_db,
                    sample_rate=cur_sr,
                    seed=op_seed,
                )
            else:
                # Synthesize deterministic shifted/pitch-altered self-crosstalk when no peer clips provided.
                shifted = pitch_shift(cur, sample_rate=cur_sr, semitones=3.0, seed=op_seed)
                cur = mix_babble(
                    cur,
                    background_clips=(shifted,),
                    snr_db=snr_db,
                    sample_rate=cur_sr,
                    seed=op_seed,
                )
            applied.append({"operator": op, "snr_db": snr_db, "seed": op_seed})
        elif resolve_synth_acoustic_profile(op) in SYNTH_ACOUSTIC_PROFILES:
            resolved_prof = resolve_synth_acoustic_profile(op)
            target_sr = 8000 if resolved_prof == "telephony_8k" else cur_sr
            cur, cur_sr, prof_stanza = apply_synth_acoustic_chain(
                cur,
                src_sr=cur_sr,
                target_sr=target_sr,
                profile=resolved_prof,
                seed=op_seed,
                background_clips=background_clips,
            )
            applied.append({"operator": resolved_prof, "seed": op_seed, "profile_stanza": prof_stanza})
        elif op == "reverb_blend":
            cur = apply_reverb_blend(cur, sample_rate=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "colored_noise":
            cur = mix_colored_noise(cur, sample_rate=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "bandpass_filter":
            cur = bandpass_filter(cur, sample_rate=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "butterworth_bandpass":
            cur = _codec.butterworth_bandpass(cur, sample_rate=cur_sr, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "agc":
            cur = _codec.apply_agc(cur, sample_rate=cur_sr, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "room_rir":
            cur = apply_room_rir(cur, sample_rate=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "modulated_traffic":
            cur = modulated_traffic_noise(cur, sample_rate=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "doppler_passby":
            cur = doppler_vehicle_passby(cur, sample_rate=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "mains_hum":
            cur = mains_hum(cur, sample_rate=cur_sr, seed=op_seed, **kwargs)
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        elif op == "soundscape":
            cur, _noise = apply_soundscape_layer(
                cur, sample_rate=cur_sr, background_clips=background_clips, seed=op_seed, **kwargs
            )
            applied.append({"operator": op, "seed": op_seed, **kwargs})
        else:
            raise ValueError(f"Unknown acoustic mutation operator {op!r}")

    return cur, cur_sr, applied


def process_speech_audio(
    pcm: np.ndarray,
    *,
    src_sr: int,
    profile: str = "clean",
    target_sr: int | None = None,
    seed: int = 0,
    background_clips: Sequence[np.ndarray] = (),
    overrides: Mapping[str, Any] | None = None,
    mutations: Sequence[str | Mapping[str, Any]] = (),
    phoneme_estimate: int,
    policy: RenderPolicy | None = None,
) -> tuple[ProcessedAudio, QualityGateResult]:
    """Run :func:`apply_synth_acoustic_chain`, enforce speech quality gates, and encode RIFF PCM16 WAV."""
    resolved_profile = resolve_synth_acoustic_profile(profile)
    if resolved_profile not in SYNTH_ACOUSTIC_PROFILES:
        raise ValueError(
            f"Unknown acoustic profile {profile!r}; expected one of {tuple(SYNTH_ACOUSTIC_PROFILES)}"
        )
    profile = resolved_profile
    eff_policy = render_policy_for_profile(profile, base=policy)
    dst_sr = int(target_sr) if target_sr is not None else int(eff_policy.audio_sample_rate)

    # Validate raw input for severe clipping or silence BEFORE normalization hides it!
    raw_arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if raw_arr.size == 0:
        empty = ProcessedAudio(
            pcm=raw_arr,
            sample_rate=dst_sr,
            wav_bytes=b"",
            duration_s=0.0,
            stanza={"profile": profile, "seed": int(seed)},
            metrics={},
        )
        return empty, QualityGateResult.reject("empty_audio")
    if not np.all(np.isfinite(raw_arr)):
        empty = ProcessedAudio(
            pcm=np.zeros(0, dtype=np.float32),
            sample_rate=dst_sr,
            wav_bytes=b"",
            duration_s=0.0,
            stanza={"profile": profile, "seed": int(seed)},
            metrics={},
        )
        return empty, QualityGateResult.reject("non_finite_audio")

    raw_peak = float(np.max(np.abs(raw_arr)))
    raw_rms = float(np.sqrt(np.mean(raw_arr.astype(np.float64) ** 2)))
    raw_rms_dbfs = 20.0 * math.log10(max(raw_rms, 1e-12))
    if raw_peak >= DEFAULT_MAX_PEAK:
        out_wav = encode_pcm16_wav(raw_arr, src_sr)
        return (
            ProcessedAudio(
                pcm=raw_arr,
                sample_rate=src_sr,
                wav_bytes=out_wav,
                duration_s=float(raw_arr.size) / float(src_sr),
                stanza={"profile": profile, "seed": int(seed)},
                metrics={"raw_peak": round(raw_peak, 6)},
            ),
            QualityGateResult.reject("audio_clipped", raw_peak=round(raw_peak, 6)),
        )
    if raw_rms_dbfs <= DEFAULT_MIN_RMS_DBFS:
        out_wav = encode_pcm16_wav(raw_arr, src_sr)
        return (
            ProcessedAudio(
                pcm=raw_arr,
                sample_rate=src_sr,
                wav_bytes=out_wav,
                duration_s=float(raw_arr.size) / float(src_sr),
                stanza={"profile": profile, "seed": int(seed)},
                metrics={"raw_rms_dbfs": round(raw_rms_dbfs, 3)},
            ),
            QualityGateResult.reject("audio_silent", raw_rms_dbfs=round(raw_rms_dbfs, 3)),
        )

    out_pcm, out_sr, stanza = apply_synth_acoustic_chain(
        raw_arr,
        src_sr=int(src_sr),
        target_sr=dst_sr,
        profile=profile,
        seed=int(seed),
        background_clips=background_clips,
        overrides=overrides,
    )
    pre_limiter_peak, clipped_fraction = _probe_pre_limiter_clipping(
        raw_arr,
        src_sr=int(src_sr),
        profile=profile,
        seed=int(seed),
        background_clips=background_clips,
        overrides=overrides,
    )
    mut_records: list[dict[str, Any]] = []
    has_intentional_clipping = False
    has_fast_speech = False
    if mutations:
        out_pcm, out_sr, mut_records = apply_acoustic_mutations(
            out_pcm,
            sample_rate=out_sr,
            mutations=mutations,
            seed=int(seed),
            background_clips=background_clips,
        )
        # Keep output safely below peak ceiling after mutations.
        if out_pcm.size > 0:
            peak_after = float(np.max(np.abs(out_pcm)))
            if peak_after > 0.95:
                out_pcm = (out_pcm * (0.95 / peak_after)).astype(np.float32, copy=False)
        mut_ops = {str(r.get("operator") or "") for r in mut_records}
        has_intentional_clipping = "clipping_distortion" in mut_ops
        has_fast_speech = "fast_speech_rate" in mut_ops
        stanza = dict(stanza)
        stanza["mutations"] = mut_records
        stanza["out_sr"] = int(out_sr)
        stanza["output_samples"] = int(out_pcm.size)

    gate = check_audio_quality(
        out_pcm,
        out_sr,
        phoneme_estimate=phoneme_estimate,
        policy=eff_policy,
        pre_limiter_peak=pre_limiter_peak,
        clipped_fraction=clipped_fraction,
        max_clipped_fraction=1.0 if has_intentional_clipping else DEFAULT_MAX_CLIPPED_FRACTION,
        min_sec_per_phoneme=0.015 if has_fast_speech else DEFAULT_MIN_SEC_PER_PHONEME,
    )
    wav_bytes = encode_pcm16_wav(out_pcm, out_sr)
    duration_s = float(out_pcm.size) / float(out_sr) if out_sr > 0 else 0.0
    processed = ProcessedAudio(
        pcm=out_pcm,
        sample_rate=out_sr,
        wav_bytes=wav_bytes,
        duration_s=duration_s,
        stanza=stanza,
        metrics=dict(gate.metrics),
    )
    return processed, gate


def run_audio_critic(
    pcm: np.ndarray,
    sample_rate: int,
    *,
    clean_stem: np.ndarray | None = None,
    noise_stem: np.ndarray | None = None,
    expected_snr_db: float | None = None,
    is_dialogue: bool = False,
    clipping_mutation_active: bool = False,
    expected_overlap_band: tuple[float, float] | None = None,
    speaker_stems: Sequence[np.ndarray] | None = None,
) -> QualityGateResult:
    """Wrap :func:`critique_audio` as a :class:`QualityGateResult` with acoustic metrics."""
    reasons = critique_audio(
        pcm,
        sample_rate,
        clean_stem=clean_stem,
        noise_stem=noise_stem,
        expected_snr_db=expected_snr_db,
        is_dialogue=is_dialogue,
        clipping_mutation_active=clipping_mutation_active,
        expected_overlap_band=expected_overlap_band,
        speaker_stems=speaker_stems,
    )
    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    metrics: dict[str, Any] = {
        "duration_s": round(float(arr.size) / float(max(1, sample_rate)), 4),
        "integrated_lufs": round(measure_integrated_lufs(arr, sample_rate), 3) if arr.size > 0 else -120.0,
        "critic_reasons": list(reasons),
    }
    if clean_stem is not None and noise_stem is not None:
        metrics["measured_voiced_snr_db"] = round(
            measure_voiced_snr_db(clean_stem, noise_stem, sample_rate), 3
        )
    if reasons:
        return QualityGateResult.reject(reasons[0], **metrics)
    return QualityGateResult.ok(**metrics)


__all__ = [
    "DEFAULT_MAX_CLIPPED_FRACTION",
    "DEFAULT_MAX_PEAK",
    "DEFAULT_MAX_PRE_LIMITER_PEAK",
    "DEFAULT_MAX_SEC_PER_PHONEME",
    "DEFAULT_MAX_SPECTRAL_FLATNESS",
    "DEFAULT_MIN_ACTIVE_FORMANT_BANDS",
    "DEFAULT_MIN_RMS_DBFS",
    "DEFAULT_MIN_SEC_PER_PHONEME",
    "DEFAULT_MIN_SPECTRAL_FLATNESS",
    "ProcessedAudio",
    "apply_acoustic_mutations",
    "check_audio_quality",
    "critique_audio",
    "process_speech_audio",
    "render_policy_for_profile",
    "run_audio_critic",
    "target_sample_rate_for_profile",
]
