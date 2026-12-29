"""Lane B tests: Cartesia Sonic-3, Cartesia-first auto resolution, multi-speaker Hinglish
dialogues, pre-codec acoustic ordering, shoebox RIR, PLC caps, silence trimming, telemetry,
and ASR lakh/crore + JSON transcript extraction helpers.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from fi.alk.harness.corpora._verdict_speech import (
    extract_transcript_for_wer,
    normalize_indian_numbers_for_asr,
    spoken_entities_verifier,
)
from fi.alk.harness.corpora.verdict import PredictionRecord
from fi.alk.harness.terminal_verdict import Status
from fi.alk.live import _perturb
from fi.alk.synth.speech.acoustic import (
    compute_silence_ratio,
    process_speech_audio,
    trim_leading_trailing_silence,
)
from fi.alk.synth.speech.factory import (
    materialize_speech,
    materialize_utterance,
)
from fi.alk.synth.speech.indic_numbers import is_valid_gstin, is_valid_ifsc, is_valid_pan
from fi.alk.synth.speech.normalize import estimate_phoneme_count
from fi.alk.synth.speech.scripts import (
    from_scenario_spec,
    resolve_speech_language,
)
from fi.alk.synth.speech.tts_base import (
    ELEVENLABS_REFUSAL_MESSAGE,
    TtsUnavailableError,
    resolve_tts_backend,
)
from fi.alk.synth.speech.tts_cloud import (
    CartesiaTtsBackend,
    HttpResponse,
    select_script_gated_voice,
)


def _make_speech_pcm(
    text: str,
    *,
    sample_rate: int = 24_000,
    seed: int = 0,
    voice: str = "v0",
    min_dur_s: float = 2.6,
    max_dur_s: float = 5.0,
    leading_silence_s: float = 0.0,
    trailing_silence_s: float = 0.0,
) -> np.ndarray:
    digest = hashlib.sha256(f"{voice}:{seed}:{text}".encode("utf-8")).digest()
    rng = np.random.default_rng(int.from_bytes(digest[:8], "big"))
    phonemes = max(18, estimate_phoneme_count(text))
    duration_s = float(np.clip(phonemes * 0.085, min_dur_s, max_dur_s))
    n = int(round(duration_s * sample_rate))
    t = np.arange(n, dtype=np.float64) / float(sample_rate)

    f0_base = 135.0 + float(digest[8] % 60)
    f0 = f0_base * (1.0 + 0.06 * np.sin(2.0 * np.pi * 1.7 * t))
    phase = 2.0 * np.pi * np.cumsum(f0) / float(sample_rate)

    sig = np.zeros(n, dtype=np.float64)
    formants = ((250.0, 0.35), (720.0, 0.30), (1600.0, 0.22), (2800.0, 0.16))
    for k in range(1, 22):
        freq_k = k * f0_base
        if freq_k >= min(3700.0, sample_rate * 0.45):
            break
        gain = sum(w * np.exp(-0.5 * ((freq_k - c) / (180.0 + 0.12 * c)) ** 2) for c, w in formants)
        if gain > 0.01:
            sig += gain * np.sin(k * phase + float(rng.uniform(0.0, 2.0 * np.pi)))

    sig += 0.025 * rng.standard_normal(n)
    syll = 0.35 + 0.65 * (0.5 * (1.0 + np.sin(2.0 * np.pi * 3.6 * t)))
    sig *= syll
    peak = float(np.max(np.abs(sig)))
    if peak > 0.0:
        sig = sig * (0.38 / peak)

    parts = []
    if leading_silence_s > 0.0:
        parts.append(np.zeros(int(round(leading_silence_s * sample_rate)), dtype=np.float64))
    parts.append(sig)
    if trailing_silence_s > 0.0:
        parts.append(np.zeros(int(round(trailing_silence_s * sample_rate)), dtype=np.float64))
    return np.concatenate(parts).astype(np.float32)


class _FakeCartesiaStub(CartesiaTtsBackend):
    """CartesiaTtsBackend subclass using deterministic offline formant synthesis."""

    def __init__(self, *, leading_silence_s: float = 0.0, trailing_silence_s: float = 0.0, **kwargs: Any) -> None:
        self.captured_payloads: list[dict[str, Any]] = []
        self._lead_sil = leading_silence_s
        self._trail_sil = trailing_silence_s

        def _fake_http(
            _method: str,
            _url: str,
            _headers: Any,
            body: bytes | None,
            _timeout: float,
        ) -> HttpResponse:
            payload = json.loads((body or b"{}").decode("utf-8"))
            self.captured_payloads.append(payload)
            pcm = _make_speech_pcm(
                payload["transcript"],
                sample_rate=int(payload["output_format"]["sample_rate"]),
                voice=payload["voice"]["id"],
                leading_silence_s=self._lead_sil,
                trailing_silence_s=self._trail_sil,
            )
            return HttpResponse(status_code=200, body=pcm.astype("<f4").tobytes())

        super().__init__(api_key="test-cartesia-key", http_transport=_fake_http, **kwargs)


# ---------------------------------------------------------------------------
# 1. Cartesia-first resolve_tts_backend, prefer=, strict=True, SIMULATOR_CARTESIA_API_KEY
# ---------------------------------------------------------------------------


def test_resolve_tts_backend_cartesia_first_prefer_and_strict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for var in (
        "VERTEX_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CARTESIA_API_KEY",
        "SIMULATOR_CARTESIA_API_KEY",
        "ALK_SYNTH_TTS_PREFER",
        "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ALK_SYNTH_CACHE_DIR", str(tmp_path / "empty"))

    # SIMULATOR_CARTESIA_API_KEY alone activates Cartesia even when Vertex & Gemini are also set
    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", "ya29.token")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    monkeypatch.setenv("SIMULATOR_CARTESIA_API_KEY", "sim-cartesia-key")

    assert resolve_tts_backend("auto").name == "cartesia"
    assert resolve_tts_backend("auto", lang="hinglish").name == "cartesia"
    assert resolve_tts_backend("auto", lang="hi-IN").name == "cartesia"
    assert resolve_tts_backend("auto", lang="en-IN").name == "cartesia"

    # prefer= and ALK_SYNTH_TTS_PREFER override order
    assert resolve_tts_backend("auto", prefer="vertex").name == "vertex"
    monkeypatch.setenv("ALK_SYNTH_TTS_PREFER", "gemini")
    assert resolve_tts_backend("auto").name == "gemini"
    monkeypatch.setenv("ALK_SYNTH_TTS_PREFER", "cartesia")
    assert resolve_tts_backend("auto").name == "cartesia"

    # strict=True raises TtsUnavailableError instead of silent fallback when requested backend is missing
    monkeypatch.delenv("SIMULATOR_CARTESIA_API_KEY", raising=False)
    with pytest.raises(TtsUnavailableError):
        resolve_tts_backend("cartesia", strict=True)
    with pytest.raises(TtsUnavailableError):
        resolve_tts_backend("auto", prefer="cartesia", strict=True)
    # Without strict=True, prefer="cartesia" falls back cleanly to Vertex
    assert resolve_tts_backend("auto", prefer="cartesia", strict=False).name == "vertex"

    # ElevenLabs refusal applies to prefer= too
    with pytest.raises(ValueError, match=ELEVENLABS_REFUSAL_MESSAGE):
        resolve_tts_backend("auto", prefer="elevenlabs")


# ---------------------------------------------------------------------------
# 2. CartesiaTtsBackend Sonic-3, Hinglish->hi, curated voices, generation_config & metadata
# ---------------------------------------------------------------------------


def test_cartesia_sonic3_hinglish_voices_prosody_and_metadata(tmp_path: Path) -> None:
    backend = _FakeCartesiaStub(speed=1.06, emotion="calm", cache_dir=tmp_path / "cache")
    assert backend.model_id == "sonic-3"

    # Curated real simulator voice UUIDs from simulator_voice.py:885-888 and :960-962
    hi_train = backend.voices("hinglish", "train")
    hi_test = backend.voices("hinglish", "test")
    en_in_train = backend.voices("en-IN", "train")
    en_in_test = backend.voices("en-IN", "test")
    assert "faf0731e-dfb9-4cfc-8119-259a79b27e12" in hi_train
    assert "791d5162-d5eb-40f0-8189-f19db44611d8" in hi_train
    assert "3b554273-4299-48b9-9aaf-eefd438e3941" in en_in_train
    assert "39d518b7-fd0b-4676-9b8b-29d64ff31e12" in en_in_train
    # Zero overlap across train/test and across hi vs en-IN buckets
    assert set(hi_train).isdisjoint(hi_test)
    assert set(en_in_train).isdisjoint(en_in_test)
    assert (set(hi_train) | set(hi_test)).isdisjoint(set(en_in_train) | set(en_in_test))

    # select_script_gated_voice routes Hinglish to "hi" on Cartesia
    v_hing, eff_hing = select_script_gated_voice(
        backend, "Mera order abhi tak deliver nahi hua", lang="hinglish", split="train", seed=7
    )
    assert eff_hing == "hi"
    assert v_hing in hi_train

    backend.synthesize("Mera order abhi tak deliver nahi hua", v_hing, lang="hinglish", seed=7)
    req = backend.captured_payloads[-1]
    assert req["model_id"] == "sonic-3"
    assert req["language"] == "hi"
    assert req["voice"] == {"mode": "id", "id": v_hing}
    assert req["generation_config"] == {"speed": 1.06, "emotion": "calm"}
    assert backend.last_synthesis_metadata == {
        "tts_backend": "cartesia",
        "voice_id": v_hing,
        "model_id": "sonic-3",
        "language": "hi",
        "speed": 1.06,
        "emotion": "calm",
    }

    # en-IN sends Cartesia API language="en" with Indian English voice
    v_enin, eff_enin = select_script_gated_voice(
        backend, "Please verify your GSTIN.", lang="en-IN", split="train", seed=3
    )
    assert eff_enin == "en-IN"
    assert v_enin in en_in_train
    backend.synthesize("Please verify your GSTIN.", v_enin, lang="en-IN", seed=3)
    req_in = backend.captured_payloads[-1]
    assert req_in["language"] == "en"
    assert backend.last_synthesis_metadata["language"] == "en"

    # Unsafe speed clamped to [0.92, 1.10] and unknown emotion safely dropped (no Sonic-3 HTTP 400)
    clamped = _FakeCartesiaStub(speed=2.5, emotion="nonexistent_emotion_xyz")
    assert clamped.speed == 1.10
    assert clamped.emotion is None
    clamped.synthesize("Safe prosody check", v_hing, lang="hinglish")
    assert clamped.captured_payloads[-1]["generation_config"] == {"speed": 1.10}


# ---------------------------------------------------------------------------
# 3. Dialogue routing (Mapping & typed specs), Hinglish domain default, distinct voices,
#    custom turns, hard categories, spoken_entities.v1 + audio_critic on both modes
# ---------------------------------------------------------------------------


def test_hinglish_dialogue_distinct_voices_duration_entities_and_typed_routing(tmp_path: Path) -> None:
    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")

    # Domain language defaulting: hinglish_support -> "hinglish" (NEVER "en" -> en-US!)
    assert resolve_speech_language("hinglish_support", "en") == "hinglish"
    assert resolve_speech_language("hinglish_banking", None) == "hinglish"

    # Simulate a future typed spec (with getattr attributes) routed through materialize_utterance / materialize_speech!
    typed_like_spec = SimpleNamespace(
        domain="hinglish_support",
        language="en",  # default "en" overridden to "hinglish" from domain!
        tts_backend="cartesia",
        acoustic_profile="telephony_8k",
        mode="dialogue",
        speakers=2,
        n_turns=8,
        include_barge_in=True,
        hard_content_category="lakh_crore",
        mutations=[{"op": "street_horn_burst", "snr_db": 10.0}],
    )
    res = materialize_speech(typed_like_spec, seed=42, split="train", tts_backend=backend, cache_dir=tmp_path / "cache")
    assert res.quality["passed"] is True, f"dialogue failed critic: {res.quality}"
    assert res.verifier_id == "spoken_entities.v1"
    assert res.ground_truth["verifiers"] == ["spoken_entities.v1", "asr_error_rate.v1"]
    assert res.ground_truth["spoken_entities"] == res.ground_truth["entities"]
    assert is_valid_gstin(res.ground_truth["spoken_entities"]["gstin"])
    assert is_valid_pan(res.ground_truth["spoken_entities"]["pan"])
    assert is_valid_ifsc(res.ground_truth["spoken_entities"]["ifsc"])
    assert int(res.ground_truth["spoken_entities"]["amount"]) >= 1_000_000  # lakh/crore category honored!

    meta = res.metadata
    assert meta["mode"] == "dialogue"
    assert meta["tts_backend"] == "cartesia"
    assert meta["tts_model_id"] == "sonic-3"
    assert meta["tts_language"] == "hi"
    assert meta["speaker_count"] == 2
    assert meta["distinct_voice_count"] == 2
    assert meta["speaker_voices"]["caller"] != meta["speaker_voices"]["agent"]
    assert meta["speaker_voices"]["caller"] in backend.voices("hinglish", "train")
    assert meta["speaker_voices"]["agent"] in backend.voices("en-IN", "train")
    assert 20.0 <= meta["duration_s"] <= 45.0
    assert meta["overlap_ratio"] > 0.0
    assert meta["silence_ratio"] <= 0.35
    assert meta["realised_loss_rate"] <= 0.03
    # Pre-codec mutation ran inside caller telephony channel BEFORE G.711 codec!
    assert any(
        m["operator"] == "street_horn_burst" and m.get("stage_position") == "pre_codec"
        for m in res.ground_truth["mutations_applied"]
    )


def test_custom_dialogue_turns_and_hard_content_single_utterance_critic(tmp_path: Path) -> None:
    backend = _FakeCartesiaStub(leading_silence_s=1.5, trailing_silence_s=1.5, cache_dir=tmp_path / "cache")

    # 1. Custom builder-supplied dialogue_turns routed via materialize_utterance
    custom_turns = [
        {"speaker": "agent", "text": "Namaste, priority loan desk mein aapka swagat hai, please confirm your company GSTIN and branch IFSC code today."},
        {"speaker": "caller", "text": "Ji mera GSTIN two seven A A B C U nine six zero three R one Z five hai aur IFSC H D F C zero zero zero one two three four hai."},
        {"speaker": "agent", "text": "Thank you, tax profile verified. Could you confirm the crore working capital drawdown amount and six digit OTP?"},
        {"speaker": "caller", "text": "Amount do crore pachaas lakh rupaye hai, aur mera OTP seven four two nine one eight hai, please abhi process kar dijiye."},
        {"speaker": "agent", "text": "Confirmed, two crore fifty lakh rupees drawdown is authorized and queued for immediate RTGS disbursement."},
        {"speaker": "caller", "text": "Dhanyavaad, please UTR confirmation hamare registered email address par bhej dijiye."},
    ]
    res_dlg = materialize_utterance(
        {
            "domain": "hinglish_support",
            "tts_backend": "cartesia",
            "dialogue_turns": custom_turns,
            "include_barge_in": True,
            "entities": {"amount": "25000000", "otp": "742918", "ifsc": "HDFC0001234"},
        },
        seed=19,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_dlg.quality["passed"] is True, f"custom dialogue failed critic: {res_dlg.quality}"
    assert res_dlg.metadata["speaker_count"] == 2
    assert res_dlg.metadata["distinct_voice_count"] == 2
    assert res_dlg.metadata["silence_ratio"] <= 0.35
    assert "do crore pachaas lakh" in res_dlg.ground_truth["spoken_form"].lower()

    # 2. Single-utterance with hard_content_category + excessive TTS silence padding trimmed + audio_critic runs!
    res_single = materialize_utterance(
        {
            "domain": "hinglish_support",
            "tts_backend": "cartesia",
            "hard_content_category": "gstin",
            "acoustic_profile": "telephony_8k",
        },
        seed=23,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_single.quality["passed"] is True, f"single utterance failed gates: {res_single.quality}"
    gate_names = [g["gate"] for g in res_single.quality["gate_results"]]
    assert "audio_quality" in gate_names
    assert "audio_critic" in gate_names
    assert res_single.verifier_id == "spoken_entities.v1"
    assert res_single.ground_truth["verifiers"] == ["spoken_entities.v1", "asr_error_rate.v1"]
    assert is_valid_gstin(res_single.ground_truth["spoken_entities"]["gstin"])
    assert res_single.metadata["tts_backend"] == "cartesia"
    assert res_single.metadata["tts_model_id"] == "sonic-3"
    assert res_single.metadata["tts_language"] == "hi"
    assert res_single.metadata["speaker_count"] == 1
    assert res_single.metadata["silence_ratio"] <= 0.35

    # Short aliases for hard_content_category all work via from_scenario_spec
    for alias in ("gstin", "pan", "ifsc", "lakh_crore", "otp", "self_repair"):
        sc = from_scenario_spec({"domain": "hinglish_support", "hard_content_category": alias}, seed=11)
        assert sc.entities
        assert sc.language == "hinglish"


# ---------------------------------------------------------------------------
# 4. Pre-codec mutation ordering, shoebox RIR, quiet-line PLC <= 3%, silence trim, telemetry
# ---------------------------------------------------------------------------


def test_pre_codec_mutations_shoebox_rir_plc_cap_silence_trim_and_telemetry() -> None:
    sr = 24_000
    speech = _make_speech_pcm(
        "Mera GSTIN aur settlement amount verify kar dijiye please.",
        sample_rate=sr,
        seed=5,
        min_dur_s=3.5,
        max_dur_s=4.0,
        leading_silence_s=2.5,
        trailing_silence_s=2.5,
    )
    assert compute_silence_ratio(speech, sr) > 0.50
    trimmed = trim_leading_trailing_silence(speech, sr)
    assert compute_silence_ratio(trimmed, sr) <= 0.35

    # Crosstalk, horn, and Doppler mutations execute BEFORE bandpass + G.711 telephony_codec!
    proc, gate = process_speech_audio(
        speech,
        src_sr=sr,
        profile="telephony_8k",
        seed=42,
        mutations=[
            {"op": "call_center_crosstalk", "snr_db": 12.0},
            {"op": "street_horn_burst", "snr_db": 10.0},
            {"op": "doppler_passby", "snr_db": 12.0},
            {"op": "packet_loss_jitter", "loss_rate": 0.08, "burst_ms": 80.0},
            {"op": "clipping_distortion", "threshold": 0.80, "drive_db": 8.0, "mode": "soft"},
        ],
        phoneme_estimate=45,
    )
    assert gate.passed is True, f"failed gate: {gate}"
    stage_names = [s["stage"] for s in proc.stanza["stages"]]
    assert "room_rir" in stage_names
    assert "reverb_blend" not in stage_names
    assert "bandpass_filter" in stage_names
    assert "telephony_codec" in stage_names

    codec_idx = stage_names.index("telephony_codec")
    bp_idx = stage_names.index("bandpass_filter")
    for op in ("call_center_crosstalk", "street_horn_burst", "doppler_passby"):
        mut_idx = stage_names.index(f"pre_codec_mutation:{op}")
        assert mut_idx < bp_idx < codec_idx, f"{op} must execute BEFORE bandpass and telephony_codec"

    # Realised packet loss & pre-rescale clip fraction telemetry are logged!
    muts_by_op = {m["operator"]: m for m in proc.stanza["mutations"]}
    assert muts_by_op["packet_loss_jitter"]["realised_loss_rate"] > 0.0
    assert muts_by_op["packet_loss_jitter"]["dropped_frames"] >= 1
    assert muts_by_op["clipping_distortion"]["pre_rescale_clip_fraction"] > 0.0
    assert proc.metrics["silence_ratio"] <= 0.35
    assert proc.metrics["pre_rescale_clip_fraction"] > 0.0
    assert proc.metrics["realised_loss_rate"] > 0.0

    # Quiet-line telephony_8k caps realised PLC loss at <= 3% across 20 deterministic seeds!
    clean_speech = _make_speech_pcm("Testing quiet line telephony packet loss cap.", sample_rate=16_000, seed=1)
    for seed in range(20):
        _out, _sr, stanza = _perturb.apply_synth_acoustic_chain(
            clean_speech, src_sr=16_000, target_sr=8_000, profile="telephony_8k", seed=seed
        )
        codec_stage = next(s for s in stanza["stages"] if s["stage"] == "telephony_codec")
        assert codec_stage["realised_loss_rate"] <= 0.03 + 1e-9, (
            f"seed {seed} exceeded 3% quiet-line cap: {codec_stage['realised_loss_rate']}"
        )


# ---------------------------------------------------------------------------
# 5. _verdict_speech.py: lakh/crore normalizer + JSON transcript extraction for WER
# ---------------------------------------------------------------------------


def test_verdict_speech_lakh_crore_normalizer_and_json_transcript_extractor() -> None:
    # Lakh/crore normalization for ASR WER
    assert normalize_indian_numbers_for_asr("Transfer 1.5 crore today.") == "Transfer 15000000 today."
    assert normalize_indian_numbers_for_asr("Amount is two lakh forty thousand rupees") == "Amount is 240000 rupees"
    assert (
        normalize_indian_numbers_for_asr("Mujhe ek lakh baavan hazaar paanch sau bhejna hai")
        == "Mujhe 152500 bhejna hai"
    )
    assert normalize_indian_numbers_for_asr("Settlement dedh lakh aur ₹1,52,500 hai") == "Settlement 150000 aur 152500 hai"
    assert normalize_indian_numbers_for_asr("तीन करोड़ रुपये transfer करो") == "30000000 रुपये transfer करो"
    # MUST NOT corrupt ordinary Hindi verb "do" ("give") when no scale word is present!
    assert normalize_indian_numbers_for_asr("Mera order cancel kar do please") == "Mera order cancel kar do please"

    # JSON transcript extraction prevents entity JSON from inflating WER
    raw_json = json.dumps(
        {
            "transcript": "Mera GSTIN 27AABCU9603R1Z5 hai aur amount 1.5 crore hai.",
            "entities": {"gstin": "27AABCU9603R1Z5", "amount": "15000000"},
        }
    )
    assert (
        extract_transcript_for_wer(raw_json)
        == "Mera GSTIN 27AABCU9603R1Z5 hai aur amount 1.5 crore hai."
    )
    fenced = f"Here is the output:\n```json\n{raw_json}\n```"
    assert (
        extract_transcript_for_wer(fenced)
        == "Mera GSTIN 27AABCU9603R1Z5 hai aur amount 1.5 crore hai."
    )
    # Dict with turns list
    assert (
        extract_transcript_for_wer({"turns": [{"speaker": "agent", "text": "Hello"}, {"speaker": "caller", "text": "Hi"}]})
        == "Hello Hi"
    )
    # Plain text passes through unchanged
    plain = "Mera order TRK 123456 abhi tak deliver nahi hua."
    assert extract_transcript_for_wer(plain) == plain

    # Joint contract: the SAME JSON response passes spoken_entities_verifier too!
    rec = PredictionRecord(
        task="s4_joint_01",
        family="spoken_entities",
        language="hi_in",
        script="Latn",
        answer=raw_json,
        kind="fields",
        reference={"gstin": "27AABCU9603R1Z5", "amount": "15000000"},
    )
    dec = spoken_entities_verifier(rec)
    assert dec.status == Status.PASSED
    assert dec.score == pytest.approx(1.0)
