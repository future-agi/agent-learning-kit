"""Wave 1 audio perturbation v2 & generic windowed-sinc resampling tests.

Pure numpy + stdlib only (zero scipy/soxr/librosa/soundfile). Verifies:
- Byte-identical determinism across all v2 operators, resampler, and profiles
- Generic ``resample_pcm`` length accuracy, identity, anti-aliasing, validation
- ``normalize_loudness`` target RMS + peak limiting
- ``speed_perturb`` duration scaling and frequency scaling
- ``pitch_shift`` WSOLA duration preservation and ``2^(semitones/12)`` pitch shift
- ``bandpass_filter`` zero-phase telephony passband/stopband attenuation
- ``mix_colored_noise`` white/pink/brown spectral slopes and SNR accuracy
- ``mix_babble`` peer clip mixing, SNR accuracy, and refusal of file paths
- All 6 ``SYNTH_ACOUSTIC_PROFILES`` via ``apply_synth_acoustic_chain`` with
  non-empty provenance stanzas and zero clipping (``max(abs(out)) <= 0.99``)
"""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import pytest

from fi.alk.live import _codec, _perturb


def _tone(
    hz: float,
    *,
    duration_s: float = 1.0,
    sr: int = 16000,
    amp: float = 0.35,
    dtype: np.dtype[np.floating] | type = np.float32,
) -> np.ndarray:
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / float(sr)
    return (amp * np.sin(2.0 * np.pi * hz * t)).astype(dtype)


def _harmonic(
    f0: float,
    *,
    duration_s: float = 1.0,
    sr: int = 16000,
    amp: float = 0.3,
) -> np.ndarray:
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / float(sr)
    sig = (
        1.0 * np.sin(2.0 * np.pi * f0 * t)
        + 0.45 * np.sin(2.0 * np.pi * 2.0 * f0 * t)
        + 0.20 * np.sin(2.0 * np.pi * 3.0 * f0 * t)
    )
    sig = sig / np.max(np.abs(sig)) * amp
    return sig.astype(np.float32)


def _dominant_freq(pcm: np.ndarray, sr: int) -> float:
    x = pcm.astype(np.float64)
    # Hann window + zero-padding for high frequency resolution.
    win = np.hanning(x.size)
    n_fft = 1 << int(np.ceil(np.log2(max(x.size * 4, 1024))))
    spec = np.abs(np.fft.rfft(x * win, n=n_fft))
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / float(sr))
    # Ignore DC bin.
    peak_idx = 1 + int(np.argmax(spec[1:]))
    return float(freqs[peak_idx])


def _rms_db(pcm: np.ndarray) -> float:
    rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
    return 20.0 * float(np.log10(max(rms, 1e-12)))


# --- Contract & dependency hygiene -------------------------------------------


def test_pure_numpy_stdlib_only_imports():
    forbidden = {"scipy", "soxr", "librosa", "soundfile", "torchaudio", "pydub"}
    for mod in (_codec, _perturb):
        source = Path(mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden


def test_existing_operator_registries_untouched():
    assert _perturb.PERTURBATION_OPERATORS == (
        "noise",
        "interference",
        "asr_error",
        "accent",
        "homophone",
        "code_switch",
        "near_dup",
        "reverb_blend",
    )
    assert _perturb.TEXT_RUNG_OPERATORS == (
        "asr_error",
        "homophone",
        "code_switch",
        "near_dup",
    )
    assert _perturb.ACOUSTIC_RUNG_OPERATORS == (
        "noise",
        "interference",
        "reverb_blend",
    )


# --- resample_pcm ------------------------------------------------------------


@pytest.mark.parametrize(
    ("src_sr", "dst_sr", "n_in"),
    [
        (24000, 16000, 24000),
        (24000, 8000, 24000),
        (44100, 16000, 44100),
        (48000, 16000, 24000),
        (16000, 24000, 8000),
        (8000, 16000, 4000),
        (16000, 16000, 16000),
        (16001, 24007, 4000),  # exercises non-polyphase fallback path
    ],
)
def test_resample_pcm_exact_length_and_determinism(src_sr, dst_sr, n_in):
    t = np.arange(n_in, dtype=np.float64) / float(src_sr)
    x = (0.4 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
    a = _codec.resample_pcm(x, src_sr, dst_sr)
    b = _codec.resample_pcm(x, src_sr, dst_sr)
    assert np.array_equal(a, b)
    assert a.dtype == np.float32
    assert a.size == int(round(n_in * dst_sr / src_sr))


def test_resample_pcm_identity_preserves_values_and_dtype():
    x32 = _tone(440.0, duration_s=0.25, sr=16000, dtype=np.float32)
    y32 = _codec.resample_pcm(x32, 16000, 16000)
    assert y32.dtype == np.float32
    assert np.array_equal(x32, y32)
    assert y32 is not x32

    x64 = _tone(440.0, duration_s=0.25, sr=16000, dtype=np.float64)
    y64 = _codec.resample_pcm(x64, 16000, 16000)
    assert y64.dtype == np.float64
    assert np.array_equal(x64, y64)


def test_resample_pcm_anti_aliasing_attenuates_above_nyquist():
    # 24 kHz -> 16 kHz (target Nyquist = 8 kHz): 10 kHz must be strongly attenuated.
    high_10k = _tone(10000.0, duration_s=1.0, sr=24000, amp=0.5)
    low_1k = _tone(1000.0, duration_s=1.0, sr=24000, amp=0.5)
    out_high = _codec.resample_pcm(high_10k, 24000, 16000)
    out_low = _codec.resample_pcm(low_1k, 24000, 16000)
    attenuation_db = _rms_db(high_10k) - _rms_db(out_high)
    passband_loss_db = abs(_rms_db(low_1k) - _rms_db(out_low))
    assert attenuation_db > 45.0
    assert passband_loss_db < 0.25

    # 24 kHz -> 8 kHz (target Nyquist = 4 kHz): 6 kHz must be strongly attenuated.
    high_6k = _tone(6000.0, duration_s=1.0, sr=24000, amp=0.5)
    out_6k = _codec.resample_pcm(high_6k, 24000, 8000)
    assert (_rms_db(high_6k) - _rms_db(out_6k)) > 45.0


def test_resample_pcm_validation():
    x = _tone(440.0, duration_s=0.1, sr=16000)
    with pytest.raises(ValueError):
        _codec.resample_pcm(x, 0, 16000)
    with pytest.raises(ValueError):
        _codec.resample_pcm(x, 16000, -8000)
    with pytest.raises(ValueError):
        _codec.resample_pcm(x, True, 16000)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _codec.resample_pcm(np.zeros((2, 100), dtype=np.float32), 16000, 8000)
    bad = x.copy()
    bad[10] = np.nan
    with pytest.raises(ValueError):
        _codec.resample_pcm(bad, 16000, 8000)
    bad_inf = x.copy()
    bad_inf[10] = np.inf
    with pytest.raises(ValueError):
        _codec.resample_pcm(bad_inf, 16000, 8000)
    with pytest.raises(ValueError):
        _codec.resample_pcm("not pcm", 16000, 8000)  # type: ignore[arg-type]
    empty = _codec.resample_pcm(np.zeros(0, dtype=np.float32), 24000, 16000)
    assert empty.size == 0 and empty.dtype == np.float32


# --- normalize_loudness ------------------------------------------------------


def test_normalize_loudness_target_and_peak_limit():
    x = _tone(440.0, duration_s=0.5, sr=16000, amp=0.05)
    y = _perturb.normalize_loudness(x, target_dbfs=-20.0, peak_limit=0.95)
    assert y.dtype == np.float32
    assert abs(_rms_db(y) - (-20.0)) < 0.2
    assert float(np.max(np.abs(y))) <= 0.95 + 1e-6

    # Spiky signal where hitting -6 dBFS RMS would exceed peak_limit=0.90.
    spiky = np.zeros(8000, dtype=np.float32)
    spiky[100] = 0.5
    spiky[500] = -0.5
    limited = _perturb.normalize_loudness(spiky, target_dbfs=-6.0, peak_limit=0.90)
    assert float(np.max(np.abs(limited))) <= 0.90 + 1e-6

    # Silence stays finite zero.
    silence = np.zeros(1000, dtype=np.float32)
    out_sil = _perturb.normalize_loudness(silence)
    assert np.all(out_sil == 0.0)


# --- speed_perturb -----------------------------------------------------------


@pytest.mark.parametrize("factor", [0.85, 1.0, 1.15])
def test_speed_perturb_duration_and_pitch_scaling(factor):
    sr = 16000
    x = _tone(440.0, duration_s=1.0, sr=sr, amp=0.4)
    a = _perturb.speed_perturb(x, sample_rate=sr, factor=factor, seed=42)
    b = _perturb.speed_perturb(x, sample_rate=sr, factor=factor, seed=42)
    assert np.array_equal(a, b)
    assert a.dtype == np.float32
    assert float(np.max(np.abs(a))) <= 1.0
    expected_len = int(round(x.size / factor))
    assert a.size == expected_len
    # Dominant frequency scales directly with factor.
    freq = _dominant_freq(a, sr)
    assert abs(freq - 440.0 * factor) / (440.0 * factor) < 0.015


# --- pitch_shift -------------------------------------------------------------


@pytest.mark.parametrize("semitones", [-3.0, -1.5, 0.0, 1.5, 3.0])
def test_pitch_shift_preserves_duration_and_shifts_frequency(semitones):
    sr = 16000
    f0 = 300.0
    x = _harmonic(f0, duration_s=1.0, sr=sr, amp=0.4)
    a = _perturb.pitch_shift(x, sample_rate=sr, semitones=semitones, seed=7)
    b = _perturb.pitch_shift(x, sample_rate=sr, semitones=semitones, seed=7)
    assert np.array_equal(a, b)
    assert a.dtype == np.float32
    assert float(np.max(np.abs(a))) <= 1.0

    # Duration preserved well within ±2% (and ±5%).
    dur_err = abs(a.size - x.size) / float(x.size)
    assert dur_err <= 0.02

    # Dominant frequency shifts by 2^(semitones/12).
    expected_f = f0 * (2.0 ** (semitones / 12.0))
    measured_f = _dominant_freq(a, sr)
    assert abs(measured_f - expected_f) / expected_f < 0.03


# --- bandpass_filter ---------------------------------------------------------


def test_bandpass_filter_telephony_pass_and_stop_bands():
    sr = 16000
    low_80 = _tone(80.0, duration_s=1.0, sr=sr, amp=0.5)
    mid_1000 = _tone(1000.0, duration_s=1.0, sr=sr, amp=0.5)
    high_6000 = _tone(6000.0, duration_s=1.0, sr=sr, amp=0.5)

    out_80 = _perturb.bandpass_filter(
        low_80, sample_rate=sr, low_hz=300.0, high_hz=3400.0
    )
    out_1000 = _perturb.bandpass_filter(
        mid_1000, sample_rate=sr, low_hz=300.0, high_hz=3400.0
    )
    out_6000 = _perturb.bandpass_filter(
        high_6000, sample_rate=sr, low_hz=300.0, high_hz=3400.0
    )

    assert out_1000.dtype == np.float32
    assert (_rms_db(low_80) - _rms_db(out_80)) > 35.0
    assert (_rms_db(high_6000) - _rms_db(out_6000)) > 35.0
    assert abs(_rms_db(mid_1000) - _rms_db(out_1000)) < 0.5

    # Zero-phase verification: filtered 1000 Hz tone stays aligned with original.
    corr = float(
        np.dot(mid_1000.astype(np.float64), out_1000.astype(np.float64))
        / (
            np.linalg.norm(mid_1000.astype(np.float64))
            * np.linalg.norm(out_1000.astype(np.float64))
        )
    )
    assert corr > 0.995


# --- mix_colored_noise -------------------------------------------------------


def test_mix_colored_noise_spectral_slopes_and_snr():
    sr = 16000
    # Use a low-amplitude signal so adding noise never clips at ±1.0.
    sig = _tone(1000.0, duration_s=2.0, sr=sr, amp=0.1)
    snr_db = 12.0

    slopes: dict[str, float] = {}
    for color in ("white", "pink", "brown"):
        a = _perturb.mix_colored_noise(
            sig, color=color, snr_db=snr_db, sample_rate=sr, seed=101
        )
        b = _perturb.mix_colored_noise(
            sig, color=color, snr_db=snr_db, sample_rate=sr, seed=101
        )
        assert np.array_equal(a, b)
        assert a.dtype == np.float32
        assert float(np.max(np.abs(a))) <= 1.0

        noise = a.astype(np.float64) - sig.astype(np.float64)
        measured_snr = 10.0 * np.log10(
            float(np.mean(sig.astype(np.float64) ** 2))
            / float(np.mean(noise**2))
        )
        assert abs(measured_snr - snr_db) < 0.3

        # Measure log-log PSD slope across [100 Hz, 6000 Hz].
        psd = np.abs(np.fft.rfft(noise)) ** 2
        freqs = np.fft.rfftfreq(noise.size, d=1.0 / float(sr))
        band = (freqs >= 100.0) & (freqs <= 6000.0) & (psd > 0.0)
        slope, _ = np.polyfit(np.log10(freqs[band]), np.log10(psd[band]), 1)
        slopes[color] = float(slope)

    # White ~ 0, Pink ~ -1 (1/f), Brown ~ -2 (1/f^2) in power spectral density.
    assert -0.25 < slopes["white"] < 0.25
    assert -1.25 < slopes["pink"] < -0.75
    assert -2.25 < slopes["brown"] < -1.75
    assert slopes["brown"] < slopes["pink"] < slopes["white"]

    # Seed sensitivity & invalid color check.
    c = _perturb.mix_colored_noise(sig, color="pink", snr_db=snr_db, seed=202)
    a = _perturb.mix_colored_noise(sig, color="pink", snr_db=snr_db, seed=101)
    assert not np.array_equal(a, c)
    with pytest.raises(ValueError):
        _perturb.mix_colored_noise(sig, color="violet")


# --- mix_babble --------------------------------------------------------------


def test_mix_babble_snr_determinism_and_no_file_loading():
    sr = 16000
    sig = _tone(350.0, duration_s=1.0, sr=sr, amp=0.1)
    clips = [
        _harmonic(180.0, duration_s=0.6, sr=sr, amp=0.3),
        _harmonic(260.0, duration_s=0.8, sr=sr, amp=0.2),
        _harmonic(310.0, duration_s=0.5, sr=sr, amp=0.4),
        _harmonic(410.0, duration_s=0.7, sr=sr, amp=0.25),
    ]
    a = _perturb.mix_babble(sig, background_clips=clips, snr_db=15.0, seed=77)
    b = _perturb.mix_babble(sig, background_clips=clips, snr_db=15.0, seed=77)
    c = _perturb.mix_babble(sig, background_clips=clips, snr_db=15.0, seed=88)
    assert np.array_equal(a, b)
    assert not np.array_equal(a, c)
    assert a.dtype == np.float32
    assert float(np.max(np.abs(a))) <= 1.0

    added = a.astype(np.float64) - sig.astype(np.float64)
    measured_snr = 10.0 * np.log10(
        float(np.mean(sig.astype(np.float64) ** 2)) / float(np.mean(added**2))
    )
    assert abs(measured_snr - 15.0) < 0.3

    # Refuses string paths (never loads third-party files).
    with pytest.raises(ValueError):
        _perturb.mix_babble(sig, background_clips="some_audio.wav")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        _perturb.mix_babble(sig, background_clips=["some_audio.wav"])  # type: ignore[list-item]


# --- SYNTH_ACOUSTIC_PROFILES & apply_synth_acoustic_chain --------------------


def test_all_six_synth_acoustic_profiles_determinism_provenance_no_clipping():
    expected_profiles = {
        "clean",
        "studio",
        "office",
        "noisy_street",
        "telephony_8k",
        "call_center",
        "whisper_low_snr",
    }
    assert set(_perturb.SYNTH_ACOUSTIC_PROFILES) == expected_profiles

    src_sr = 24000
    target_sr = 16000
    x = _harmonic(250.0, duration_s=1.0, sr=src_sr, amp=0.8)
    peers = [
        _harmonic(190.0, duration_s=0.7, sr=src_sr, amp=0.4),
        _harmonic(320.0, duration_s=0.8, sr=src_sr, amp=0.4),
    ]

    for profile in expected_profiles:
        out1, sr1, stanza1 = _perturb.apply_synth_acoustic_chain(
            x,
            src_sr=src_sr,
            target_sr=target_sr,
            profile=profile,
            seed=1234,
            background_clips=peers,
        )
        out2, sr2, stanza2 = _perturb.apply_synth_acoustic_chain(
            x,
            src_sr=src_sr,
            target_sr=target_sr,
            profile=profile,
            seed=1234,
            background_clips=peers,
        )
        assert np.array_equal(out1, out2)
        assert sr1 == sr2 == target_sr
        assert stanza1 == stanza2
        assert out1.dtype == np.float32
        assert out1.size > 0
        assert np.all(np.isfinite(out1))
        assert float(np.max(np.abs(out1))) <= 0.99

        # Non-empty provenance stanza.
        assert stanza1["profile"] == profile
        assert stanza1["seed"] == 1234
        assert stanza1["src_sr"] == src_sr
        assert stanza1["target_sr"] == target_sr
        assert stanza1["out_sr"] == target_sr
        assert stanza1["output_samples"] == out1.size
        assert isinstance(stanza1["stages"], list) and len(stanza1["stages"]) >= 1

    # Telephony profiles record bandpass + telephony_codec stages.
    for tel_profile in ("telephony_8k", "call_center"):
        _, _, st = _perturb.apply_synth_acoustic_chain(
            x,
            src_sr=src_sr,
            target_sr=target_sr,
            profile=tel_profile,
            seed=99,
            background_clips=peers,
        )
        stage_names = [s["stage"] for s in st["stages"]]
        assert "bandpass_filter" in stage_names
        assert "telephony_codec" in stage_names


def test_synth_acoustic_chain_overrides_and_validation():
    x = _harmonic(220.0, duration_s=0.5, sr=16000, amp=0.5)
    out, out_sr, stanza = _perturb.apply_synth_acoustic_chain(
        x,
        src_sr=16000,
        target_sr=16000,
        profile="clean",
        seed=5,
        overrides={
            "speed_factor": 1.1,
            "pitch_semitones": -2.0,
            "codec": "g711_alaw",
        },
    )
    assert out_sr == 16000
    assert float(np.max(np.abs(out))) <= 0.99
    stage_names = [s["stage"] for s in stanza["stages"]]
    assert "speed_perturb" in stage_names
    assert "pitch_shift" in stage_names
    assert "telephony_codec" in stage_names

    with pytest.raises(ValueError):
        _perturb.apply_synth_acoustic_chain(x, src_sr=16000, profile="unknown_profile")
    with pytest.raises(ValueError):
        _perturb.apply_synth_acoustic_chain(
            x, src_sr=16000, profile="clean", overrides={"nonexistent_key": 1}
        )
    with pytest.raises(ValueError):
        _perturb.apply_synth_acoustic_chain(
            "transcript text",  # type: ignore[arg-type]
            src_sr=16000,
            profile="clean",
        )


def test_acoustic_mutation_catalog_kwarg_aliases_and_profile_aliases():
    sr = 16000
    x = _harmonic(250.0, duration_s=1.0, sr=sr, amp=0.35)

    # street_horn_burst accepts onset_ratio (documented in MUTATION_CATALOGS)
    horn_early = _perturb.street_horn_burst(x, sr=sr, snr_db=8.0, onset_ratio=0.1, seed=11)
    horn_late = _perturb.street_horn_burst(x, sr=sr, snr_db=8.0, onset_ratio=0.75, seed=11)
    assert horn_early.shape == x.shape and horn_early.dtype == np.float32
    assert not np.array_equal(horn_early, horn_late)
    assert np.array_equal(
        horn_early,
        _perturb.street_horn_burst(x, sr=sr, snr_db=8.0, onset_ratio=0.1, seed=11),
    )

    # clipping_distortion accepts drive_db (documented in MUTATION_CATALOGS)
    clipped = _perturb.clipping_distortion(x, drive_db=14.0, seed=5)
    assert clipped.shape == x.shape and clipped.dtype == np.float32
    assert float(np.max(np.abs(clipped))) <= 1.0
    assert not np.array_equal(clipped, x)

    # fast_speech_rate accepts rate alias for factor
    fast_rate = _perturb.fast_speech_rate(x, sr=sr, rate=1.25, seed=3)
    fast_factor = _perturb.fast_speech_rate(x, sr=sr, factor=1.25, seed=3)
    assert np.array_equal(fast_rate, fast_factor)
    assert fast_rate.size < x.size

    # packet_loss_jitter accepts rate alias for loss_rate
    pl_a = _perturb.packet_loss_jitter(x, sr=sr, loss_rate=0.08, seed=9)
    pl_b = _perturb.packet_loss_jitter(x, sr=sr, rate=0.08, seed=9)
    assert np.array_equal(pl_a, pl_b)

    # Profile aliases resolve cleanly to canonical SYNTH_ACOUSTIC_PROFILES
    for alias, canonical in _perturb.SYNTH_ACOUSTIC_PROFILE_ALIASES.items():
        out_alias, sr_alias, st_alias = _perturb.apply_synth_acoustic_chain(
            x, src_sr=sr, target_sr=sr, profile=alias, seed=42
        )
        out_canon, sr_canon, st_canon = _perturb.apply_synth_acoustic_chain(
            x, src_sr=sr, target_sr=sr, profile=canonical, seed=42
        )
        assert sr_alias == sr_canon
        assert np.array_equal(out_alias, out_canon)
        assert st_alias == st_canon


def test_code_switch_and_homophone_tables_have_no_identity_mappings():
    """P2-6: Every entry in CODE_SWITCH_TABLE and HOMOPHONE_TABLE must mutate its key."""
    for key, val in _perturb.CODE_SWITCH_TABLE.items():
        assert key != val, f"CODE_SWITCH_TABLE maps {key!r} to itself"
    for key, val in _perturb.HOMOPHONE_TABLE.items():
        assert key != val, f"HOMOPHONE_TABLE maps {key!r} to itself"

    assert _perturb.CODE_SWITCH_TABLE["transfer"] == "transfar"
    assert "transfèr" not in _perturb.CODE_SWITCH_TABLE.values()
    assert _perturb.apply_code_switch("Please transfer funds", rate=1.0, seed=0) == (
        "Please transfar funds"
    )
