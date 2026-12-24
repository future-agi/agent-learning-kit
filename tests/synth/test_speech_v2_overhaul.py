"""Comprehensive Wave 1C tests: Speech & Telephony Realism Overhaul.

Covers:
1. ITU-T G.711 μ-law & A-law segmented encode/decode reference test vectors.
2. 4th-order Butterworth bandpass (300–3400 Hz), AGC (5ms/300ms, ±12 dB), G.711 Appendix I PLC.
3. Image-source shoebox RIR presets (call_center_hall, car_cabin, corridor) RT60 within ±15%.
4. Time-varying soundscapes (modulated traffic, Doppler pass-by, 50 Hz mains hum, profile jitter).
5. Indian numbers (Hindi 0–99, lakh/crore, Devanagari) & spelled IDs (Mod-36 GSTIN, PAN, IFSC, email).
6. Multi-speaker dialogue engine: negative gap_ms barge-in within ±2ms, per-speaker chains,
   exact pre-mix voiced-stem SNR within ±0.5 dB, 4–10 turns, 15–45s duration, post-repair GT.
7. Hard spoken content generators & script-aware voice gating (no Latin -> ta-IN/bn-IN/te-IN/kn-IN).
8. Factory single-utterance & batch mutations + babble + dialogue pass-through.
9. Audio critic (duration, ITU-R BS.1770 LUFS, voiced SNR, clipping, VAD ratio, overlap band).
10. ``spoken_entities.v1`` verifier (Hindi lakh/crore, spelled GSTIN/IFSC/PAN/email, post-repair,
    pass_threshold, critical_fields, and INV-2 non-leakage).
"""

from __future__ import annotations

import base64
import hashlib
import json
import random
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from fi.alk.harness.corpora._verdict_speech import spoken_entities_verifier
from fi.alk.harness.corpora.render import encode_pcm16_wav
from fi.alk.harness.corpora.verdict import PredictionRecord
from fi.alk.harness.terminal_verdict import Status
from fi.alk.live import _codec, _perturb, _rir
from fi.alk.synth.spec import SynthSpec
from fi.alk.synth.speech.critic import (
    calibrate_noise_to_voiced_snr,
    critique_audio,
    measure_integrated_lufs,
    measure_voiced_snr_db,
)
from fi.alk.synth.speech.dialogue import (
    DialogueTurn,
    generate_dialogue_script,
    synthesize_dialogue,
)
from fi.alk.synth.speech.factory import (
    generate_speech_rows,
    materialize_dialogue,
    materialize_utterance,
)
from fi.alk.synth.speech.indic_numbers import (
    HINDI_NUMBER_WORDS_0_99,
    canonicalize_gstin,
    canonicalize_ifsc,
    canonicalize_indian_number,
    canonicalize_indian_numbers_in_text,
    canonicalize_pan,
    canonicalize_spoken_email,
    generate_valid_gstin,
    generate_valid_ifsc,
    generate_valid_pan,
    gstin_checksum,
    is_valid_gstin,
    is_valid_ifsc,
    is_valid_pan,
    number_to_hindi_words,
    parse_indian_number,
    romanize_devanagari,
)
from fi.alk.synth.speech.normalize import estimate_phoneme_count
from fi.alk.synth.speech.scripts import (
    HARD_CONTENT_CATEGORIES,
    generate_hard_spoken_script,
)
from fi.alk.synth.speech.tts_base import TtsBackend, partition_voices
from fi.alk.synth.speech.tts_cloud import (
    HttpResponse,
    VertexTtsBackend,
    detect_text_script,
    resolve_script_gated_lang,
    select_script_gated_voice,
)


# ---------------------------------------------------------------------------
# Deterministic formant speech synthesizer stub for offline tests
# ---------------------------------------------------------------------------


def _make_speech_pcm(
    text: str,
    *,
    sample_rate: int = 16_000,
    seed: int = 0,
    voice: str = "v0",
    min_dur_s: float = 1.5,
    max_dur_s: float = 6.0,
    silence_pad_s: float = 0.0,
) -> np.ndarray:
    digest = hashlib.sha256(f"{voice}:{seed}:{text}".encode("utf-8")).digest()
    rng = np.random.default_rng(int.from_bytes(digest[:8], "big"))
    phonemes = max(16, estimate_phoneme_count(text))
    duration_s = float(np.clip(phonemes * 0.085, min_dur_s, max_dur_s))
    n = int(round(duration_s * sample_rate))
    t = np.arange(n, dtype=np.float64) / float(sample_rate)

    f0_base = 130.0 + float(digest[8] % 60)
    f0 = f0_base * (1.0 + 0.06 * np.sin(2.0 * np.pi * 1.8 * t))
    phase = 2.0 * np.pi * np.cumsum(f0) / float(sample_rate)

    sig = np.zeros(n, dtype=np.float64)
    formants = ((250.0, 0.35), (700.0, 0.30), (1600.0, 0.22), (2800.0, 0.16))
    for k in range(1, 22):
        freq_k = k * f0_base
        if freq_k >= min(3700.0, sample_rate * 0.45):
            break
        gain = sum(w * np.exp(-0.5 * ((freq_k - c) / (180.0 + 0.12 * c)) ** 2) for c, w in formants)
        if gain > 0.01:
            sig += gain * np.sin(k * phase + float(rng.uniform(0.0, 2.0 * np.pi)))

    sig += 0.025 * rng.standard_normal(n)
    # Syllabic envelope with occasional brief inter-word pauses so VAD ratio stays realistic (~0.7)
    syll = 0.35 + 0.65 * (0.5 * (1.0 + np.sin(2.0 * np.pi * 3.6 * t)))
    sig *= syll
    peak = float(np.max(np.abs(sig)))
    if peak > 0.0:
        sig = sig * (0.35 / peak)

    if silence_pad_s > 0.0:
        pad = np.zeros(int(round(silence_pad_s * sample_rate)), dtype=np.float64)
        sig = np.concatenate([pad, sig, pad])
    return sig.astype(np.float32)


class _DialogueStubTtsBackend(TtsBackend):
    name = "kokoro_onnx"
    license_spdx = "Apache-2.0"
    is_cloud = False
    deterministic = True
    supported_languages = ("en", "en-US", "en-IN", "hi", "hi-IN", "hinglish")

    def __init__(self, *, sample_rate: int = 16_000, turn_min_dur_s: float = 2.5) -> None:
        self.sample_rate = sample_rate
        self.turn_min_dur_s = turn_min_dur_s
        self.calls: list[tuple[str, str, str]] = []

    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        _ = lang
        return partition_voices([f"spk_v{i}" for i in range(8)], split)

    def synthesize(
        self,
        text: str,
        voice: str,
        *,
        lang: str = "en",
        seed: int = 0,
    ) -> tuple[np.ndarray, int]:
        self.calls.append((text, voice, lang))
        pcm = _make_speech_pcm(
            text,
            sample_rate=self.sample_rate,
            seed=seed,
            voice=voice,
            min_dur_s=self.turn_min_dur_s,
            max_dur_s=5.5,
        )
        return pcm, self.sample_rate


# ---------------------------------------------------------------------------
# 1. ITU-T G.711 μ-law & A-law Reference Test Vectors
# ---------------------------------------------------------------------------


def test_itu_g711_ulaw_reference_vectors() -> None:
    # Exact ITU-T G.711 Table 2 (μ-law) key linear-16 <-> codeword vectors:
    # +0 -> 0xFF (decodes 0), -1 -> 0x7F (decodes 0), +32635 -> 0x80 (decodes +32124),
    # -32636 -> 0x00 (decodes -32124), smallest positive step -> 0xFE (decodes +8).
    samples = np.array([0, -1, 8, -9, 32635, -32636, 8828, 20860, -8829, -20861], dtype=np.int16)
    encoded = _codec.g711_ulaw_encode(samples)
    assert list(encoded) == [0xFF, 0x7F, 0xFE, 0x7E, 0x80, 0x00, 0x9E, 0x8B, 0x1E, 0x0B]

    # ITU-T G.711 μ-law 1 kHz 0 dBm0 digital milliwatt sequence!
    milliwatt_ulaw = np.array([0x1E, 0x0B, 0x0B, 0x1E, 0x9E, 0x8B, 0x8B, 0x9E], dtype=np.uint8)
    decoded = _codec.g711_ulaw_decode(milliwatt_ulaw)
    assert list(decoded) == [-8828, -20860, -20860, -8828, 8828, 20860, 20860, 8828]

    # Exact idempotency: decode -> encode reproduces every single codeword 0..255
    # (except negative zero 0x7F which decodes to 0 and re-encodes as +0 = 0xFF).
    all_codes = np.arange(256, dtype=np.uint8)
    dec_all = _codec.g711_ulaw_decode(all_codes)
    re_enc = _codec.g711_ulaw_encode(dec_all)
    for c in range(256):
        if c == 0x7F:
            assert int(re_enc[c]) == 0xFF
        else:
            assert int(re_enc[c]) == c, f"μ-law codeword {c:#x} round-tripped to {int(re_enc[c]):#x}"


def test_itu_g711_alaw_reference_vectors() -> None:
    # Exact ITU-T G.711 Table 1 (A-law) key vectors:
    # +0 -> 0xD5 (decodes +8), -1 -> 0x55 (decodes -8), max+ -> 0xAA (+32256), max- -> 0x2A (-32256).
    samples = np.array([0, -1, 32767, -32768, 8960, 20992, -8961, -20993], dtype=np.int16)
    encoded = _codec.g711_alaw_encode(samples)
    assert list(encoded) == [0xD5, 0x55, 0xAA, 0x2A, 0xB4, 0xA1, 0x34, 0x21]

    # ITU-T G.711 A-law 1 kHz 0 dBm0 digital milliwatt sequence!
    milliwatt_alaw = np.array([0x34, 0x21, 0x21, 0x34, 0xB4, 0xA1, 0xA1, 0xB4], dtype=np.uint8)
    decoded = _codec.g711_alaw_decode(milliwatt_alaw)
    assert list(decoded) == [-8960, -20992, -20992, -8960, 8960, 20992, 20992, 8960]

    # Exact idempotency across ALL 256 A-law codewords (since A-law has no 0 decoding value)!
    all_codes = np.arange(256, dtype=np.uint8)
    dec_all = _codec.g711_alaw_decode(all_codes)
    re_enc = _codec.g711_alaw_encode(dec_all)
    assert np.array_equal(re_enc, all_codes)


# ---------------------------------------------------------------------------
# 2. Butterworth Bandpass, AGC Pumping, and G.711 Appendix I PLC
# ---------------------------------------------------------------------------


def test_butterworth_agc_and_g711_appendix_i_plc() -> None:
    sr = 16_000
    t = np.arange(sr, dtype=np.float64) / float(sr)

    # 4th-order Butterworth 300-3400 Hz bandpass: passes 1 kHz, strongly attenuates 60 Hz & 6.5 kHz
    tone_60 = (0.4 * np.sin(2.0 * np.pi * 60.0 * t)).astype(np.float32)
    tone_1k = (0.4 * np.sin(2.0 * np.pi * 1000.0 * t)).astype(np.float32)
    tone_6k5 = (0.4 * np.sin(2.0 * np.pi * 6500.0 * t)).astype(np.float32)
    out_60 = _codec.butterworth_bandpass(tone_60, sample_rate=sr, low_hz=300.0, high_hz=3400.0, order=4)
    out_1k = _codec.butterworth_bandpass(tone_1k, sample_rate=sr, low_hz=300.0, high_hz=3400.0, order=4)
    out_6k5 = _codec.butterworth_bandpass(tone_6k5, sample_rate=sr, low_hz=300.0, high_hz=3400.0, order=4)

    rms_in = float(np.sqrt(np.mean(tone_1k**2)))
    assert abs(float(np.sqrt(np.mean(out_1k**2))) - rms_in) / rms_in < 0.05
    assert float(np.sqrt(np.mean(out_60**2))) < rms_in * 0.01  # >40 dB attenuation
    assert float(np.sqrt(np.mean(out_6k5**2))) < rms_in * 0.08  # >22 dB attenuation (4th-order @ 6.5k/3.4k)

    # AGC: 5ms attack, 300ms release, ±12 dB gain clamp -> quiet noise floor pumps up during pause
    rng = np.random.default_rng(7)
    loud_speech = 0.35 * np.sin(2.0 * np.pi * 300.0 * np.arange(sr // 2) / sr)
    quiet_pause = 0.005 * rng.standard_normal(sr)
    sig = np.concatenate([loud_speech, quiet_pause]).astype(np.float32)
    agc_out = _codec.apply_agc(sig, sample_rate=sr, attack_ms=5.0, release_ms=300.0, max_gain_db=12.0)
    # Pause tail should have higher RMS than input pause (boosted up to +12 dB = 4x)
    pause_in_rms = float(np.sqrt(np.mean(quiet_pause[-sr // 4 :] ** 2)))
    pause_out_rms = float(np.sqrt(np.mean(agc_out[-sr // 4 :] ** 2)))
    assert 2.0 * pause_in_rms < pause_out_rms <= 4.2 * pause_in_rms

    # G.711 Appendix I PLC: lost frames are concealed (non-zero pitch repetition) with progressive fade
    tone_8k = (0.4 * np.sin(2.0 * np.pi * 160.0 * np.arange(8000 * 3) / 8000.0)).astype(np.float32)
    out_plc, rec_plc = _codec.gilbert_elliott_loss(tone_8k, loss_avg=0.15, burst_ms=80.0, sample_rate=8000, seed=42, plc=True)
    out_zero, rec_zero = _codec.gilbert_elliott_loss(tone_8k, loss_avg=0.15, burst_ms=80.0, sample_rate=8000, seed=42, plc=False)
    assert rec_plc["dropped_frames"] > 0
    assert rec_plc["plc"] is True
    assert rec_zero["plc"] is False
    # Where zero-fill had dead silence, PLC concealed with pitch-repeated energy!
    zero_mask = np.abs(out_zero) < 1e-7
    assert np.any(zero_mask)
    assert float(np.sqrt(np.mean(out_plc[zero_mask] ** 2))) > 0.05


# ---------------------------------------------------------------------------
# 3. Image-Source RIR Presets (RT60 within ±15%)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("preset", "target_rt60"),
    [
        ("call_center_hall", 0.60),
        ("car_cabin", 0.12),
        ("corridor", 1.10),
    ],
)
def test_image_source_rir_rt60_within_15_percent(preset: str, target_rt60: float) -> None:
    sr = 16_000
    rir = _rir.get_preset_rir(preset, sample_rate=sr, seed=13)
    assert rir.dtype == np.float32
    assert rir.size > 0
    assert np.all(np.isfinite(rir))

    measured_rt60 = _rir.estimate_rt60(rir, sr)
    rel_err = abs(measured_rt60 - target_rt60) / target_rt60
    assert rel_err <= 0.15, f"{preset}: measured RT60={measured_rt60:.3f}s vs target={target_rt60:.3f}s (err={rel_err:.1%})"

    # Convolving speech is deterministic and preserves finite non-clipped waveform
    speech = _make_speech_pcm("Testing room acoustics reverberation.", sample_rate=sr, seed=1)
    conv_a = _rir.convolve_rir(speech, rir)
    conv_b = _rir.convolve_rir(speech, rir)
    assert np.array_equal(conv_a, conv_b)
    assert conv_a.shape == speech.shape
    assert not np.array_equal(conv_a, speech)


# ---------------------------------------------------------------------------
# 4. Time-Varying Soundscapes & Profile Randomization
# ---------------------------------------------------------------------------


def test_time_varying_soundscapes_and_profile_randomization() -> None:
    sr = 16_000
    speech = _make_speech_pcm("Confirming the street soundscape test audio.", sample_rate=sr, seed=2)

    traffic = _perturb.modulated_traffic_noise(speech, snr_db=12.0, sample_rate=sr, seed=5)
    doppler = _perturb.doppler_vehicle_passby(speech, snr_db=10.0, sample_rate=sr, seed=6)
    hum = _perturb.mains_hum(speech, freq_hz=50.0, snr_db=18.0, sample_rate=sr, seed=7)
    mixed_sc, noise_sc = _perturb.apply_soundscape_layer(
        speech, kind="street_traffic", sample_rate=sr, snr_db=12.0, seed=8
    )

    for arr in (traffic, doppler, hum, mixed_sc, noise_sc):
        assert arr.shape == speech.shape
        assert arr.dtype == np.float32
        assert np.all(np.isfinite(arr))
    assert not np.array_equal(traffic, speech)
    assert not np.array_equal(doppler, speech)
    assert not np.array_equal(hum, speech)

    # Randomized acoustic profile varies per seed deterministically
    p1 = _perturb.randomize_acoustic_profile("call_center", seed=101)
    p2 = _perturb.randomize_acoustic_profile("call_center", seed=101)
    p3 = _perturb.randomize_acoustic_profile("call_center", seed=202)
    assert p1 == p2
    assert p1 != p3


# ---------------------------------------------------------------------------
# 5. Indic Numbers & Spelled IDs (GSTIN Mod-36, PAN, IFSC, Emails)
# ---------------------------------------------------------------------------


def test_indic_numbers_and_spelled_ids() -> None:
    assert len(HINDI_NUMBER_WORDS_0_99) == 100
    for idx, word in enumerate(HINDI_NUMBER_WORDS_0_99):
        assert canonicalize_indian_number(word) == str(idx), f"failed on {idx}: {word}"

    assert canonicalize_indian_number("ek lakh baavan hazaar paanch sau") == "152500"
    assert canonicalize_indian_number("two lakh forty thousand") == "240000"
    assert canonicalize_indian_number("1.5 crore") == "15000000"
    assert canonicalize_indian_number("₹1,52,500") == "152500"
    assert canonicalize_indian_number("dedh lakh") == "150000"
    assert canonicalize_indian_number("dhai crore") == "25000000"
    assert parse_indian_number(number_to_hindi_words(375_200)) == 375_200
    assert "152500" in canonicalize_indian_numbers_in_text("Mujhe ek lakh baavan hazaar paanch sau bhejna hai")

    # Devanagari transliteration + digits
    assert "mera" in romanize_devanagari("मेरा balance ₹500 है").lower()
    assert canonicalize_indian_number("१,५२,५००") == "152500"

    # GSTIN Mod-36 checksum validation & generation
    rng = random.Random(42)
    for _ in range(10):
        g = generate_valid_gstin(rng)
        assert len(g) == 15
        assert is_valid_gstin(g)
        # Flipping the check character invalidates the checksum
        bad_chk = "0" if g[-1] != "0" else "1"
        assert not is_valid_gstin(g[:-1] + bad_chk)
        assert gstin_checksum(g[:14]) == g[14]

    sample_gstin = generate_valid_gstin(random.Random(99))
    spelled_gstin = " ".join(sample_gstin)
    assert canonicalize_gstin(spelled_gstin) == sample_gstin
    assert canonicalize_gstin("two seven double A B C U nine six zero three R one Z five") == "27AABCU9603R1Z5"

    # PAN & IFSC
    pan = generate_valid_pan(random.Random(11))
    assert is_valid_pan(pan)
    assert canonicalize_pan(" ".join(pan)) == pan

    ifsc = generate_valid_ifsc(random.Random(12))
    assert is_valid_ifsc(ifsc)
    assert canonicalize_ifsc("H D F C zero zero zero one two three four") == "HDFC0001234"

    # Spoken email
    assert canonicalize_spoken_email("r dot sharma at the rate gmail dot com") == "r.sharma@gmail.com"
    assert canonicalize_spoken_email("priya underscore nair nine two at outlook dot com") == "priya_nair92@outlook.com"


# ---------------------------------------------------------------------------
# 6. Multi-Speaker Dialogue: Barge-In Overlap (±2ms) & Exact Voiced SNR (±0.5 dB)
# ---------------------------------------------------------------------------


def test_dialogue_barge_in_overlap_and_exact_premix_voiced_snr() -> None:
    backend = _DialogueStubTtsBackend(sample_rate=16_000, turn_min_dur_s=2.8)
    barge_gap_ms = -420.0
    turns = [
        DialogueTurn(speaker="agent", voice="spk_v0", text="Welcome to priority banking support, how can I help today?", gap_ms=0.0),
        DialogueTurn(speaker="caller", voice="spk_v1", text="My GSTIN is two seven A A B C U nine six zero three R one Z five.", gap_ms=barge_gap_ms),
        DialogueTurn(speaker="agent", voice="spk_v0", text="Thank you, please confirm your settlement amount and verification OTP.", gap_ms=260.0),
        DialogueTurn(speaker="caller", voice="spk_v1", text="No wait, not four eight two one, make it four eight seven one for two lakh forty thousand rupees.", gap_ms=-310.0),
        DialogueTurn(speaker="agent", voice="spk_v0", text="Got it, your updated settlement is queued for processing.", gap_ms=240.0),
        DialogueTurn(speaker="caller", voice="spk_v1", text="Please send the advice to r dot sharma at the rate gmail dot com.", gap_ms=220.0),
    ]
    requested_snr_db = 10.0
    res = synthesize_dialogue(
        turns,
        backend,
        target_speaker="caller",
        target_sr=16_000,
        expected_snr_db=requested_snr_db,
        soundscape="cafe_babble",
        seed=55,
        entities={"otp": "4871", "amount": "240000", "email": "r.sharma@gmail.com"},
    )

    # 1. Exact barge-in timeline overlap matches negative gap_ms within ±2 ms!
    t0 = res.turn_timeline[0]
    t1 = res.turn_timeline[1]
    actual_overlap_1 = t0["end_ms"] - t1["start_ms"]
    assert abs(actual_overlap_1 - abs(barge_gap_ms)) <= 2.0, (
        f"expected overlap {abs(barge_gap_ms)}ms, got {actual_overlap_1}ms"
    )
    assert abs(t1["overlap_ms_with_prev"] - abs(barge_gap_ms)) <= 2.0

    t2 = res.turn_timeline[2]
    t3 = res.turn_timeline[3]
    actual_overlap_3 = t2["end_ms"] - t3["start_ms"]
    assert abs(actual_overlap_3 - 310.0) <= 2.0

    # 2. Exact pre-mix voiced-stem SNR lands within ±0.5 dB of requested SNR!
    measured_snr = measure_voiced_snr_db(res.clean_target_stem, res.noise_stem, res.sample_rate)
    assert abs(measured_snr - requested_snr_db) <= 0.5, (
        f"expected voiced SNR {requested_snr_db} dB, measured {measured_snr:.3f} dB"
    )
    assert abs(res.measured_voiced_snr_db - requested_snr_db) <= 0.5

    # 3. Dialogue duration in [15, 45]s, LUFS in [-26, -16], critic passes cleanly!
    assert 15.0 <= res.duration_s <= 45.0
    assert -26.0 <= res.integrated_lufs <= -16.0
    assert res.ground_truth["target_speaker"] == "caller"
    assert res.ground_truth["written_form"]
    assert res.ground_truth["spoken_form"]
    assert res.ground_truth["romanized_form"]
    assert res.ground_truth["entities"]["otp"] == "4871"

    critic_reasons = critique_audio(
        res.mixed_pcm,
        res.sample_rate,
        clean_stem=res.clean_target_stem,
        noise_stem=res.noise_stem,
        expected_snr_db=requested_snr_db,
        is_dialogue=True,
        expected_overlap_band=(0.01, 0.40),
        speaker_stems=list(res.speaker_stems.values()),
    )
    assert critic_reasons == [], f"unexpected critic failures: {critic_reasons}"


def test_generate_dialogue_script_4_to_10_turns_and_post_repair_gt() -> None:
    for n_turns in (4, 6, 8, 10):
        dlg = generate_dialogue_script(
            domain="banking_ivr",
            split="train",
            seed=100 + n_turns,
            language="en-IN",
            n_turns=n_turns,
            include_barge_in=True,
            include_repair=True,
            include_crosstalk=True,
        )
        assert len(dlg.turns) == n_turns
        assert any(t.gap_ms < 0 for t in dlg.turns)
        assert is_valid_gstin(dlg.entities["gstin"])
        if n_turns >= 8:
            assert dlg.entities["pan"] == dlg.entities["gstin"][2:12]
            assert is_valid_pan(dlg.entities["pan"])
        assert is_valid_ifsc(dlg.entities["ifsc"])
        assert dlg.entities["otp"].isdigit()
        assert dlg.crosstalk_text and dlg.crosstalk_snr_db is not None
        assert 6.0 <= dlg.crosstalk_snr_db <= 12.0


# ---------------------------------------------------------------------------
# 7. Hard Spoken Content & Script-Gated Voice Selection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("category", HARD_CONTENT_CATEGORIES)
def test_hard_spoken_content_generators(category: str) -> None:
    s_train = generate_hard_spoken_script(category=category, split="train", seed=42, language="en-IN")
    s_test = generate_hard_spoken_script(category=category, split="test", seed=42, language="en-IN")
    assert s_train.written_form and s_train.spoken_form and s_train.romanized_form
    assert s_train.entities
    assert s_train.template_id != s_test.template_id
    if category == "spelled_gstin":
        assert is_valid_gstin(s_train.entities["gstin"])
    elif category == "spelled_pan":
        assert is_valid_pan(s_train.entities["pan"])
    elif category == "spelled_ifsc":
        assert is_valid_ifsc(s_train.entities["ifsc"])
    elif category == "spoken_email":
        assert "@" in s_train.entities["email"]
        assert "at the rate" in s_train.spoken_form
    elif category == "self_repair":
        assert s_train.entities["otp"] != s_train.slots["repaired_from_otp"]
    elif category == "crosstalk_trap":
        assert s_train.crosstalk_text
        assert s_train.crosstalk_snr_db is not None and 6.0 <= s_train.crosstalk_snr_db <= 12.0
        assert s_train.entities["otp"] != s_train.slots["distractor_otp"]


def test_script_gated_voice_selection_blocks_latin_to_regional_standard_voices() -> None:
    latin_text = "Please verify my GSTIN and transfer two lakh forty thousand rupees."
    tamil_text = "வணக்கம், என் கணக்கு இருப்பை சரிபார்க்கவும்."
    bengali_text = "নমস্কার, আমার অ্যাকাউন্ট ব্যালেন্স যাচাই করুন।"
    kannada_text = "ನಮಸ್ಕಾರ, ನನ್ನ ಖಾತೆಯ ಬ್ಯಾಲೆನ್ಸ್ ಪರಿಶೀಲಿಸಿ."
    telugu_text = "నమస్కారం, నా ఖాతా బ్యాలెన్స్ తనిఖీ చేయండి."
    hindi_deva = "मेरा बैलेंस एक लाख रुपये है।"

    assert detect_text_script(latin_text) == "Latn"
    assert detect_text_script(tamil_text) == "Taml"
    assert detect_text_script(bengali_text) == "Beng"
    assert detect_text_script(kannada_text) == "Knda"
    assert detect_text_script(telugu_text) == "Telu"
    assert detect_text_script(hindi_deva) == "Deva"

    # Latin text requested under ta-IN / bn-IN / te-IN / kn-IN MUST route to en-IN!
    for regional in ("ta-IN", "bn-IN", "te-IN", "kn-IN"):
        assert resolve_script_gated_lang(latin_text, regional) == "en-IN"

    # Native script text keeps its native locale!
    assert resolve_script_gated_lang(tamil_text, "ta-IN") == "ta-IN"
    assert resolve_script_gated_lang(bengali_text, "bn-IN") == "bn-IN"
    assert resolve_script_gated_lang(kannada_text, "kn-IN") == "kn-IN"
    assert resolve_script_gated_lang(telugu_text, "te-IN") == "te-IN"
    assert resolve_script_gated_lang(hindi_deva, "hi-IN") == "hi-IN"

    # End-to-end VertexTtsBackend check: even if caller passes ta-IN-Standard-A with Latin text,
    # the HTTP payload routes to an en-IN voice!
    captured: list[dict[str, Any]] = []
    wav_bytes = encode_pcm16_wav(_make_speech_pcm(latin_text, sample_rate=24_000, seed=3), 24_000)

    def fake_transport(method: str, url: str, headers: Any, body: bytes | None, timeout: float) -> HttpResponse:
        _ = (method, url, headers, timeout)
        captured.append(json.loads(body.decode("utf-8")) if body else {})
        return HttpResponse(
            status_code=200,
            body=json.dumps({"audioContent": base64.b64encode(wav_bytes).decode("ascii")}).encode("utf-8"),
        )

    vertex = VertexTtsBackend(access_token="tok", http_transport=fake_transport, retry_backoff_s=0.0)
    voice_latin, eff_lang = select_script_gated_voice(vertex, latin_text, lang="ta-IN", split="train", seed=5)
    assert eff_lang == "en-IN"
    assert voice_latin.startswith("en-IN-")

    voice_bn, eff_lang_bn = select_script_gated_voice(vertex, latin_text, lang="bn-IN", split="train", seed=5)
    assert eff_lang_bn == "en-IN"
    assert voice_bn.startswith("en-IN-")

    # Direct synthesis call with mismatched ta-IN voice + Latin text is also gated to en-IN!
    vertex.synthesize(latin_text, "ta-IN-Standard-A", lang="ta-IN", seed=9)
    assert captured[-1]["voice"]["languageCode"] == "en-IN"
    assert captured[-1]["voice"]["name"].startswith("en-IN-")

    # Native Tamil text DOES use ta-IN voice!
    vertex.synthesize(tamil_text, "ta-IN-Standard-A", lang="ta-IN", seed=9)
    assert captured[-1]["voice"]["languageCode"] == "ta-IN"
    assert captured[-1]["voice"]["name"] == "ta-IN-Standard-A"


# ---------------------------------------------------------------------------
# 8. Factory Single-Utterance & Batch Mutations + Babble + Dialogue
# ---------------------------------------------------------------------------


def test_factory_mutations_babble_and_dialogue_single_and_batch(tmp_path: Path) -> None:
    backend = _DialogueStubTtsBackend(sample_rate=16_000, turn_min_dur_s=2.6)

    # 1. Single-utterance materialize_utterance with babble profile + mutation
    single_res = materialize_utterance(
        {
            "domain": "banking_ivr",
            "language": "en-IN",
            "text": "Confirm transfer of ₹2,40,000 using OTP 4871.",
            "tts_backend": "kokoro_onnx",
            "acoustic_profile": "call_center",
            "mutations": [{"op": "street_horn_burst", "snr_db": 8.0}],
        },
        seed=17,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert single_res.quality["passed"] is True
    stage_names = [s["stage"] for s in single_res.metadata["acoustic_stanza"]["stages"]]
    assert "mix_babble" in stage_names
    assert any(m["operator"] == "street_horn_burst" for m in single_res.ground_truth["mutations_applied"])

    # 2. Batch generate_speech_rows passes mutations cleanly on babble profiles too
    batch_spec = SynthSpec(
        modality="speech_asr",
        domain="banking_ivr",
        count=3,
        seed=21,
        languages=["en-IN"],
        perturb_profile="call_center",
        tts_backend="kokoro_onnx",
        extra={
            "mutations": [{"op": "street_horn_burst", "snr_db": 9.0}],
        },
    )
    rows, stats = generate_speech_rows(batch_spec, tts_backend=backend, cache_dir=tmp_path / "cache")
    assert len(rows) == 3
    assert stats.accepted == 3
    for row in rows:
        meta = json.loads(row.metadata_json)
        muts = meta["acoustic_stanza"].get("mutations") or []
        assert any(m["operator"] == "street_horn_burst" for m in muts)

    # 3. Single dialogue materialization (via materialize_dialogue & materialize_utterance dispatch)
    dlg_res = materialize_dialogue(
        {
            "domain": "banking_ivr",
            "language": "en-IN",
            "tts_backend": "kokoro_onnx",
            "n_turns": 6,
            "expected_snr_db": 12.0,
            "entity_extraction": True,
        },
        seed=33,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert dlg_res.quality["passed"] is True, f"dialogue failed critic: {dlg_res.quality}"
    assert dlg_res.verifier_id == "spoken_entities.v1"
    assert dlg_res.metadata["mode"] == "dialogue"
    assert is_valid_gstin(dlg_res.ground_truth["entities"]["gstin"])

    # 4. Batch dialogue mode in generate_speech_rows
    dlg_batch_spec = SynthSpec(
        modality="speech_asr",
        domain="banking_ivr",
        count=2,
        seed=44,
        languages=["en-IN"],
        perturb_profile="telephony_8k",
        tts_backend="kokoro_onnx",
        extra={"dialogue": {"n_turns": 6, "expected_snr_db": 11.0}, "entity_extraction": True},
    )
    dlg_rows, dlg_stats = generate_speech_rows(dlg_batch_spec, tts_backend=backend, cache_dir=tmp_path / "cache")
    assert len(dlg_rows) == 2
    assert dlg_stats.accepted == 2
    assert all(r.verifier_id == "spoken_entities.v1" for r in dlg_rows)


# ---------------------------------------------------------------------------
# 9. Audio Critic Tests
# ---------------------------------------------------------------------------


def test_audio_critic_checks_lufs_snr_duration_clipping_and_vad() -> None:
    sr = 16_000
    # 5 s speech with ~70% active speech + ~30% silence pauses
    active = _make_speech_pcm("Please confirm my settlement amount right away.", sample_rate=sr, seed=10, min_dur_s=3.5, max_dur_s=3.5)
    pad = np.zeros(int(0.75 * sr), dtype=np.float32)
    clean_stem = np.concatenate([pad, active, pad])
    # Scale to roughly -20 LUFS
    lufs_cur = measure_integrated_lufs(clean_stem, sr)
    clean_stem = (clean_stem * (10.0 ** ((-20.0 - lufs_cur) / 20.0))).astype(np.float32)

    rng = np.random.default_rng(19)
    raw_noise = rng.standard_normal(clean_stem.size).astype(np.float32)
    noise_stem = calibrate_noise_to_voiced_snr(clean_stem, raw_noise, sr, target_snr_db=12.0)
    mixed = np.clip(clean_stem + noise_stem, -0.95, 0.95).astype(np.float32)

    # Exact voiced SNR within ±0.5 dB
    assert abs(measure_voiced_snr_db(clean_stem, noise_stem, sr) - 12.0) <= 0.5
    assert critique_audio(
        mixed, sr, clean_stem=clean_stem, noise_stem=noise_stem, expected_snr_db=12.0, is_dialogue=False
    ) == []

    # Wrong SNR caught (> ±2 dB)
    snr_errs = critique_audio(
        mixed, sr, clean_stem=clean_stem, noise_stem=noise_stem, expected_snr_db=20.0, is_dialogue=False
    )
    assert any("voiced_snr_out_of_tolerance" in r for r in snr_errs)

    # Too short for dialogue caught
    dur_errs = critique_audio(mixed, sr, is_dialogue=True)
    assert any("duration_too_short" in r for r in dur_errs)

    # Clipped audio caught unless clipping_mutation_active=True
    clipped = mixed.copy()
    clipped[:500] = 0.999
    clip_errs = critique_audio(clipped, sr, is_dialogue=False, clipping_mutation_active=False)
    assert any("clipped_sample_ratio_exceeded" in r for r in clip_errs)
    clip_ok = critique_audio(clipped, sr, is_dialogue=False, clipping_mutation_active=True)
    assert not any("clipped_sample_ratio_exceeded" in r for r in clip_ok)


# ---------------------------------------------------------------------------
# 10. spoken_entities.v1 Verifier Tests (including INV-2 non-leakage)
# ---------------------------------------------------------------------------


def test_spoken_entities_verifier_indic_spelled_repairs_and_inv2() -> None:
    ref_gstin = generate_valid_gstin(random.Random(77))
    ref_ifsc = "HDFC0001234"
    ref_pan = "ABCDE1234F"
    ref_entities = {
        "gstin": ref_gstin,
        "ifsc": ref_ifsc,
        "pan": ref_pan,
        "amount": "152500",
        "email": "r.sharma@gmail.com",
        "otp": "4871",
    }

    # Prediction using spoken Hindi lakh/crore, spelled GSTIN/IFSC/PAN, spoken email & spoken OTP!
    spoken_pred = {
        "gstin": " ".join(ref_gstin),
        "ifsc": "H D F C zero zero zero one two three four",
        "pan": "A B C D E one two three four F",
        "amount": "ek lakh baavan hazaar paanch sau",
        "email": "r dot sharma at the rate gmail dot com",
        "otp": "four eight seven one",
    }

    rec = PredictionRecord(
        task="spoken_ent_01",
        family="spoken_entities",
        language="en_in",
        script="Latn",
        answer=json.dumps(spoken_pred),
        kind="fields",
        reference=ref_entities,
        metadata={"critical_fields": ["gstin", "otp"]},
    )

    # Works both with single-arg Verifier signature AND two-arg (record, prediction) signature
    dec1 = spoken_entities_verifier(rec)
    dec2 = spoken_entities_verifier(rec, spoken_pred)
    assert dec1.status == Status.PASSED
    assert dec1.score == pytest.approx(1.0)
    assert dec2.status == Status.PASSED
    assert dec2.score == pytest.approx(1.0)
    assert spoken_entities_verifier.verifier_id == "spoken_entities.v1"

    # Also test English lakh/crore ("1.5 crore" == "15000000")
    rec_crore = PredictionRecord(
        task="spoken_ent_02",
        family="spoken_entities",
        language="en_in",
        script="Latn",
        answer=json.dumps({"amount": "1.5 crore"}),
        kind="fields",
        reference={"amount": "15000000"},
    )
    assert spoken_entities_verifier(rec_crore).status == Status.PASSED

    # Partial match with pass_threshold=0.80 vs critical_fields enforcement & INV-2 safety:
    # Wrong pre-repair OTP ("4821" instead of post-repair "4871") MUST fail critical_fields!
    pre_repair_pred = {**spoken_pred, "otp": "4821"}
    dec_fail = spoken_entities_verifier(
        rec,
        pre_repair_pred,
        pass_threshold=0.80,
        critical_fields=["gstin", "otp"],
    )
    assert dec_fail.status == Status.FAILED
    assert dec_fail.score == pytest.approx(5 / 6)
    assert dec_fail.provenance["details"]["failed_critical_fields"] == ["otp"]

    # Strict INV-2 check: NO reference secret values appear anywhere in serialized provenance/decision!
    dumped = json.dumps(
        {
            "provenance": dec_fail.provenance,
            "failure_detail": dec_fail.failure_detail,
            "failure_code": dec_fail.failure_code,
        }
    )
    for secret in (ref_gstin, ref_ifsc, ref_pan, "152500", "r.sharma@gmail.com", "4871"):
        assert secret not in dumped, f"INV-2 violation: reference value {secret!r} leaked in verifier output!"


# ---------------------------------------------------------------------------
# 11. Round-1 Audit Regression Tests (P2-21, P2-24)
# ---------------------------------------------------------------------------


def test_p2_24_dialogue_crosstalk_snr_not_attenuated_by_post_add_rescaling() -> None:
    """P2-24: Soundscape is calibrated first; crosstalk is added at its own exact SNR without rescaling."""
    backend = _DialogueStubTtsBackend(sample_rate=16_000, turn_min_dur_s=2.4)
    dlg = generate_dialogue_script(
        domain="banking_ivr",
        split="train",
        seed=42,
        language="en-IN",
        n_turns=8,
        include_barge_in=True,
        include_repair=True,
        include_crosstalk=True,
    )
    assert dlg.entities["pan"] == dlg.entities["gstin"][2:12]

    res = synthesize_dialogue(
        dlg.turns,
        backend,
        target_speaker=dlg.target_speaker,
        target_sr=16_000,
        expected_snr_db=14.0,
        soundscape="cafe_babble",
        crosstalk_text=dlg.crosstalk_text,
        crosstalk_snr_db=6.0,
        seed=42,
        entities=dlg.entities,
    )
    assert res.metadata["has_crosstalk"] is True
    assert res.metadata["expected_crosstalk_snr_db"] == pytest.approx(6.0)
    # Crosstalk SNR stays within ±0.5 dB of requested 6.0 dB (never shifted ~4.8 dB by rescaling!)
    assert abs(float(res.metadata["crosstalk_snr_db"]) - 6.0) <= 0.5
    # Soundscape SNR stays within ±0.5 dB of requested 14.0 dB!
    assert abs(float(res.metadata["soundscape_snr_db"]) - 14.0) <= 0.5
    # Combined noise SNR is strictly louder than either component alone (~5.36 dB for 14 dB + 6 dB).
    assert 4.3 <= res.measured_voiced_snr_db <= 6.2
