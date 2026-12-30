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


def test_p0_1_speech_prompts_emit_explicit_entity_contract_and_caller_only_asr(tmp_path: Path) -> None:
    """P0-1: spoken_entities.v1 ALWAYS emits JSON schema contract; multi-speaker ASR names target_speaker."""
    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")

    # 1. Default dialogue with entities -> spoken_entities.v1 prompt declares {"transcript", "entities": {...}}
    res_dlg_ent = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "tts_backend": "cartesia",
        },
        seed=42,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_dlg_ent.verifier_id == "spoken_entities.v1"
    assert '"transcript"' in res_dlg_ent.prompt
    assert '"entities"' in res_dlg_ent.prompt
    for key in sorted(res_dlg_ent.ground_truth["entities"].keys()):
        assert f'"{key}"' in res_dlg_ent.prompt

    # 2. Custom prompt on spoken_entities.v1 utterance STILL appends the exact JSON entity contract
    res_utt_ent = materialize_utterance(
        {
            "domain": "hinglish_support",
            "hard_content_category": "spelled_gstin",
            "tts_backend": "cartesia",
            "prompt": "Listen carefully to the caller's tax details.",
        },
        seed=23,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_utt_ent.verifier_id == "spoken_entities.v1"
    assert '"transcript"' in res_utt_ent.prompt
    assert '"entities"' in res_utt_ent.prompt
    for key in sorted(res_utt_ent.ground_truth["entities"].keys()):
        assert f'"{key}"' in res_utt_ent.prompt

    # 3. Default prompt on spoken_entities.v1 utterance ALSO emits the exact JSON entity contract
    res_utt_default = materialize_utterance(
        {
            "domain": "hinglish_support",
            "hard_content_category": "spelled_gstin",
            "tts_backend": "cartesia",
        },
        seed=24,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_utt_default.verifier_id == "spoken_entities.v1"
    assert '"transcript"' in res_utt_default.prompt
    assert '"entities"' in res_utt_default.prompt
    for key in sorted(res_utt_default.ground_truth["entities"].keys()):
        assert f'"{key}"' in res_utt_default.prompt

    # 4. Multi-speaker dialogue with entity_extraction=False -> asr_error_rate.v1 prompt names caller ONLY!
    res_dlg_asr = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "entity_extraction": False,
            "tts_backend": "cartesia",
        },
        seed=43,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_dlg_asr.verifier_id == "asr_error_rate.v1"
    assert res_dlg_asr.prompt == "Transcribe only the caller's spoken turns verbatim."


def test_p1_1_gilbert_elliott_loss_realized_cap_and_telemetry(tmp_path: Path) -> None:
    """P1-1: Realised Gilbert-Elliott loss uses 'loss_realized' key, caps quiet lines <= 3%, and reports > 0."""
    from fi.alk.live._perturb import apply_synth_acoustic_chain

    sr = 16000
    t = np.arange(sr * 6, dtype=np.float32) / float(sr)
    tone = (0.3 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)

    # Quiet-line telephony profile (loss_avg=0.015 <= 0.03): realised_loss_rate MUST stay <= 0.03 and be > 0 across seeds
    saw_nonzero = False
    for s in range(1, 25):
        _, _, stanza = apply_synth_acoustic_chain(
            tone,
            src_sr=sr,
            target_sr=sr,
            profile="telephony_8k",
            seed=s,
        )
        codec_stage = next(st for st in stanza["stages"] if st["stage"] == "telephony_codec")
        realised = float(codec_stage["realised_loss_rate"])
        raw_realised = float((codec_stage.get("packet_loss") or {}).get("loss_realized", 0.0))
        assert realised == pytest.approx(raw_realised, abs=1e-6)
        assert realised <= 0.03
        if realised > 0.0:
            saw_nonzero = True
    assert saw_nonzero, "expected non-zero realised_loss_rate across 24 telephony seeds"


def test_p1_2_and_p1_3_dialogue_soundscape_bandlimited_and_crosstalk_voice_distinct(tmp_path: Path) -> None:
    """P1-2: Dialogue soundscape is band-limited through telephony codec; P1-3: crosstalk voice never collides."""
    from fi.alk.synth.speech.dialogue import generate_dialogue_script, synthesize_dialogue

    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")
    dlg_script = generate_dialogue_script(
        domain="hinglish_support",
        split="test",
        seed=77,
        language="hinglish",
        n_turns=6,
        include_barge_in=True,
        include_crosstalk=True,
    )
    assert dlg_script.crosstalk_text.strip() != ""

    # Run across multiple test-split seeds where hi test split has only 2 voices (previously ~50% collision!)
    for s in range(10, 20):
        res = synthesize_dialogue(
            dlg_script.turns,
            backend,
            target_speaker=dlg_script.target_speaker,
            target_sr=16000,
            expected_snr_db=12.0,
            soundscape="office_hum",
            crosstalk_text=dlg_script.crosstalk_text,
            crosstalk_snr_db=10.0,
            seed=s,
            split="test",
            lang="hinglish",
            cache=None,
            entities=dlg_script.entities,
        )
        caller_voice = res.metadata["speaker_voices"]["caller"]
        agent_voice = res.metadata["speaker_voices"]["agent"]
        ct_voice = res.metadata["crosstalk_voice_id"]
        assert ct_voice is not None
        assert ct_voice != caller_voice
        assert ct_voice != agent_voice
        assert res.metadata["distinct_voice_count"] == 3
        assert res.metadata["soundscape_telephony_bandlimited"] is True

        # Verify soundscape noise stem is strictly band-limited to telephony (minimal energy < 200 Hz or > 4000 Hz)
        noise = res.noise_stem.astype(np.float64)
        spec_mag = np.abs(np.fft.rfft(noise)) ** 2
        freqs = np.fft.rfftfreq(noise.size, d=1.0 / 16000.0)
        in_band = float(np.sum(spec_mag[(freqs >= 300.0) & (freqs <= 3400.0)]))
        out_of_band = float(np.sum(spec_mag[(freqs < 200.0) | (freqs > 4200.0)]))
        assert in_band > 20.0 * out_of_band


def test_p1_4_and_p2_1_verdict_wires_speech_helpers_and_handles_recursion_error() -> None:
    """P1-4 & P2-1: verdict.py uses _verdict_speech helpers, fixes hrs regex, handles Hindi numbers & RecursionError."""
    from fi.alk.harness.corpora.verdict import asr_verifier, normalize_asr_text

    # P1-4 regex fix: "hrs 1,00,000" must NOT corrupt into "h100000"
    assert normalize_indian_numbers_for_asr("hrs 1,00,000") == "hrs 100000"
    assert normalize_indian_numbers_for_asr("in lakhs and crores") == "in lakhs and crores"

    # P1-4 wired into verdict.normalize_asr_text: Hindi words + compound digit+word phrases
    assert normalize_asr_text("ek lakh baavan hazaar paanch sau") == "152500"
    assert normalize_asr_text("dedh lakh") == "150000"
    assert normalize_asr_text("dhai crore") == "25000000"
    assert normalize_asr_text("1 lakh fifty thousand") == "150000"
    assert normalize_asr_text("two point five lakh") == "250000"

    # P1-4 wired into asr_verifier: alternate JSON keys ("verbatim_transcript", "spoken_text", "turns")
    rec_alt = PredictionRecord(
        task="asr_alt_json",
        family="transcription",
        language="hi_in",
        script="Latn",
        answer=json.dumps({"verbatim_transcript": "Mera amount dedh lakh hai", "entities": {"amount": "150000"}}),
        kind="text",
        reference="Mera amount 150000 hai",
    )
    dec_alt = asr_verifier(rec_alt)
    assert dec_alt.status == Status.PASSED
    assert dec_alt.score == pytest.approx(1.0)

    # Empty "transcript": "" preserves raw_pred instead of silently collapsing to ""
    raw_empty_tx = json.dumps({"transcript": "", "other": "val"})
    assert extract_transcript_for_wer(raw_empty_tx) == raw_empty_tx

    # P2-1: Deeply nested malicious JSON payload does NOT crash asr_verifier with RecursionError
    nested_evil = "{" + ("[" * 2500) + ("]" * 2500) + "}"
    rec_evil = PredictionRecord(
        task="asr_nested_evil",
        family="transcription",
        language="en",
        script="Latn",
        answer=nested_evil,
        kind="text",
        reference="hello world",
    )
    dec_evil = asr_verifier(rec_evil)
    assert dec_evil.status == Status.FAILED


def test_p2_2_and_p2_14_cartesia_test_split_genders_devanagari_and_cache_params() -> None:
    """P2-2: Cartesia en-in test split is 1F+1M & detects Devanagari on en-IN; P2-14: cache_params includes volume+emotion."""
    import json as _json
    from pathlib import Path as _Path

    from fi.alk.synth.speech.tts_cloud import _CARTESIA_VOICES_BY_LANG, select_script_gated_voice

    catalog_path = (
        _Path(__file__).resolve().parents[2]
        / "src"
        / "fi"
        / "alk"
        / "harness"
        / "run"
        / "data"
        / "voices_by_language_and_gender.json"
    )
    catalog = _json.loads(catalog_path.read_text(encoding="utf-8"))
    female_ids = {v for gd in catalog.values() for v in gd.get("female", [])}
    male_ids = {v for gd in catalog.values() for v in gd.get("male", [])}

    backend = CartesiaTtsBackend(api_key="test-key", volume=1.2, emotion="calm")
    en_in_test = backend.voices(lang="en-IN", split="test")
    assert len(en_in_test) == 2
    assert any(v in female_ids for v in en_in_test)
    assert any(v in male_ids for v in en_in_test)

    # Devanagari text with lang="en-IN" must route to "hi", never Cartesia "en"
    _voice, eff_lang = select_script_gated_voice(
        backend, "नमस्ते मेरा ऑर्डर चेक करें", lang="en-IN", split="test", seed=1
    )
    assert eff_lang == "hi"
    assert backend.synthesis_metadata(_voice, eff_lang)["language"] == "hi"

    # P2-14: volume and emotion included in cache_params() so changing them invalidates cached WAVs
    b1 = CartesiaTtsBackend(api_key="k", volume=1.0, emotion="calm")
    b2 = CartesiaTtsBackend(api_key="k", volume=1.5, emotion="calm")
    b3 = CartesiaTtsBackend(api_key="k", volume=1.0, emotion="confident")
    assert b1.cache_params()["volume"] == pytest.approx(1.0)
    assert b1.cache_params()["emotion"] == "calm"
    assert b1.cache_params() != b2.cache_params()
    assert b1.cache_params() != b3.cache_params()
    assert len(_CARTESIA_VOICES_BY_LANG["en-in"]) == 8


def test_r2_p1_1_custom_dialogue_prompt_scopes_target_speaker_and_crosstalk_trap_focus(
    tmp_path: Path,
) -> None:
    """R2-P1-1: Custom dialogue prompts always scope target_speaker; crosstalk_trap prompts instruct foreground focus."""
    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")

    # 1. Custom prompt on multi-speaker ASR dialogue lacking 'caller' -> appends caller-only instruction
    res_dlg_asr = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "entity_extraction": False,
            "tts_backend": "cartesia",
            "prompt": "Provide an accurate verbatim transcript of this support call.",
        },
        seed=51,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_dlg_asr.verifier_id == "asr_error_rate.v1"
    assert "caller" in res_dlg_asr.prompt.lower()
    assert "only the caller's spoken turns" in res_dlg_asr.prompt.lower()

    # 2. Custom prompt on multi-speaker spoken_entities dialogue lacking 'caller' -> scopes caller + JSON contract
    res_dlg_ent = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "tts_backend": "cartesia",
            "prompt": "Extract all payment details from this phone recording.",
        },
        seed=52,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_dlg_ent.verifier_id == "spoken_entities.v1"
    assert "only the caller's spoken turns" in res_dlg_ent.prompt.lower()
    assert '"transcript"' in res_dlg_ent.prompt
    assert '"entities"' in res_dlg_ent.prompt

    # 3. Custom prompt ALREADY mentioning 'caller' is NOT duplicated
    res_dlg_already = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "entity_extraction": False,
            "tts_backend": "cartesia",
            "prompt": "Transcribe only what the caller says verbatim.",
        },
        seed=53,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_dlg_already.prompt == "Transcribe only what the caller says verbatim."

    # 4. Single-utterance crosstalk_trap (both default and custom prompt) instructs foreground focus
    res_ct_default = materialize_utterance(
        {
            "domain": "hinglish_support",
            "hard_content_category": "crosstalk_trap",
            "tts_backend": "cartesia",
        },
        seed=54,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert "foreground" in res_ct_default.prompt.lower()
    assert "crosstalk" in res_ct_default.prompt.lower()

    res_ct_custom = materialize_utterance(
        {
            "domain": "hinglish_support",
            "hard_content_category": "crosstalk_trap",
            "entity_extraction": False,
            "tts_backend": "cartesia",
            "prompt": "Transcribe this customer call.",
        },
        seed=55,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_ct_custom.verifier_id == "asr_error_rate.v1"
    assert "foreground" in res_ct_custom.prompt.lower()
    assert "crosstalk" in res_ct_custom.prompt.lower()


def test_r2_p2_1_tts_disk_cache_keys_include_volume_and_emotion(tmp_path: Path) -> None:
    """R2-P2-1: TtsDiskCache & cloud backend synthesize include volume and emotion in cache keys."""
    from fi.alk.synth.speech.tts_base import TtsDiskCache
    from fi.alk.synth.speech.tts_cloud import HttpResponse

    cache = TtsDiskCache(tmp_path / "disk_cache")
    k_base = cache.cache_key("cartesia", "v1", "hi", "hello", model="sonic-3", sample_rate=24000, speed=1.0)
    k_vol1 = cache.cache_key("cartesia", "v1", "hi", "hello", model="sonic-3", sample_rate=24000, speed=1.0, volume=1.0, emotion="calm")
    k_vol2 = cache.cache_key("cartesia", "v1", "hi", "hello", model="sonic-3", sample_rate=24000, speed=1.0, volume=1.5, emotion="calm")
    k_emo2 = cache.cache_key("cartesia", "v1", "hi", "hello", model="sonic-3", sample_rate=24000, speed=1.0, volume=1.0, emotion="confident")
    assert len({k_base, k_vol1, k_vol2, k_emo2}) == 4

    calls: list[dict[str, Any]] = []

    def _transport(
        method: str, url: str, headers: dict[str, str], body: bytes, timeout_s: float
    ) -> HttpResponse:
        _ = method, url, headers, timeout_s
        payload = json.loads(body.decode("utf-8"))
        calls.append(payload)
        pcm = np.full(2400, 0.1 * len(calls), dtype="<f4")
        return HttpResponse(status_code=200, body=pcm.tobytes(), headers={"content-type": "application/octet-stream"})

    b_calm = CartesiaTtsBackend(
        api_key="k", volume=1.0, emotion="calm", cache=cache, http_transport=_transport
    )
    b_conf = CartesiaTtsBackend(
        api_key="k", volume=1.0, emotion="confident", cache=cache, http_transport=_transport
    )
    b_loud = CartesiaTtsBackend(
        api_key="k", volume=1.5, emotion="calm", cache=cache, http_transport=_transport
    )
    voice = b_calm.voices("hi", "train")[0]
    b_calm.synthesize("Namaste", voice, lang="hi", seed=1)
    b_calm.synthesize("Namaste", voice, lang="hi", seed=1)  # cache hit!
    b_conf.synthesize("Namaste", voice, lang="hi", seed=1)  # distinct emotion -> miss!
    b_loud.synthesize("Namaste", voice, lang="hi", seed=1)  # distinct volume -> miss!
    assert len(calls) == 3

    # Also verify get_or_synthesize passes volume & emotion from backend.cache_params()
    b_calm_nocache = CartesiaTtsBackend(api_key="k", volume=1.0, emotion="calm", http_transport=_transport)
    b_conf_nocache = CartesiaTtsBackend(api_key="k", volume=1.0, emotion="confident", http_transport=_transport)
    _, _, hit1 = cache.get_or_synthesize(b_calm_nocache, "Namaste", voice, lang="hi", seed=1)
    _, _, hit2 = cache.get_or_synthesize(b_conf_nocache, "Namaste", voice, lang="hi", seed=1)
    assert hit1 is True
    assert hit2 is True
    assert len(calls) == 3


def test_r2_p2_2_and_r2_p2_3_indian_number_clause_so_do_and_ungrouped_currency() -> None:
    """R2-P2-2: Never swallow trailing 'so'/'do' across clauses; R2-P2-3: strip Rs./INR on ungrouped numerals."""
    from fi.alk.harness.corpora.verdict import normalize_asr_text

    # R2-P2-2: English 'so' (with or without comma) & trailing Hindi verb 'do' are never swallowed
    assert normalize_indian_numbers_for_asr("It costs five lakh, so we paused") == "It costs 500000, so we paused"
    assert normalize_asr_text("It costs five lakh, so we paused") == "it costs 500000 so we paused"
    assert normalize_indian_numbers_for_asr("five lakh so we paused") == "500000 so we paused"
    assert normalize_indian_numbers_for_asr("mujhe ek lakh do") == "mujhe 100000 do"
    assert normalize_indian_numbers_for_asr("ek lakh do hazaar") == "102000"
    assert normalize_indian_numbers_for_asr("do lakh") == "200000"
    assert normalize_indian_numbers_for_asr("ek lakh do sau") == "100200"

    # R2-P2-3: Ungrouped Rs./INR/₹ numerals normalize identically to Indian-grouped numerals, preserving 'hrs'
    assert normalize_indian_numbers_for_asr("Rs. 152500") == "152500"
    assert normalize_indian_numbers_for_asr("INR 152500") == "152500"
    assert normalize_indian_numbers_for_asr("₹152500") == "152500"
    assert normalize_indian_numbers_for_asr("Rs. 1,52,500") == "152500"
    assert normalize_indian_numbers_for_asr("hrs 152500") == "hrs 152500"
    assert normalize_indian_numbers_for_asr("hrs 1,00,000") == "hrs 100000"
    assert normalize_asr_text("Rs. 152500") == normalize_asr_text("Rs. 1,52,500")
    assert normalize_asr_text("INR 152500") == normalize_asr_text("ek lakh baavan hazaar paanch sau")


def test_r3_p1_1_generate_speech_rows_single_utterance_crosstalk_trap_prompt(tmp_path: Path) -> None:
    """R3-P1-1: generate_speech_rows single-utterance crosstalk_trap rows carry foreground focus prompt + has_crosstalk."""
    from fi.alk.synth.spec import SynthSpec
    from fi.alk.synth.speech.factory import generate_speech_rows

    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")
    spec = SynthSpec(
        modality="speech_asr",
        domain="hinglish_support",
        count=1,
        seed=61,
        perturb_profile="telephony_8k",
        languages=("hinglish",),
        extra={
            "mode": "single",
            "hard_content_category": "crosstalk_trap",
            "entity_extraction": False,
            "tts_backend": "cartesia",
        },
    )
    rows, _stats = generate_speech_rows(spec, tts_backend=backend, cache_dir=tmp_path / "cache")
    assert len(rows) == 1
    row = rows[0]
    assert "foreground" in row.prompt.lower()
    assert "crosstalk" in row.prompt.lower()
    assert json.loads(row.metadata_json).get("has_crosstalk") is True

    # Also test R4-P1-1: explicit call_center_crosstalk mutation (empty script.crosstalk_text) -> dict in stanza["mutations"]
    spec_mut = SynthSpec(
        modality="speech_asr",
        domain="hinglish_support",
        count=1,
        seed=62,
        perturb_profile="telephony_8k",
        languages=("hinglish",),
        extra={
            "mode": "single",
            "hard_content_category": "spelled_gstin",
            "entity_extraction": False,
            "tts_backend": "cartesia",
            "mutations": [{"op": "call_center_crosstalk", "snr_db": 10.0}],
        },
    )
    rows_mut, _ = generate_speech_rows(spec_mut, tts_backend=backend, cache_dir=tmp_path / "cache")
    assert len(rows_mut) == 1
    meta_mut = json.loads(rows_mut[0].metadata_json)
    assert any(
        isinstance(m, dict) and m.get("operator") == "call_center_crosstalk"
        for m in (meta_mut.get("acoustic_stanza") or {}).get("mutations", [])
    )
    assert meta_mut.get("has_crosstalk") is True
    assert "foreground" in rows_mut[0].prompt.lower()

    # And materialize_utterance emits metadata["has_crosstalk"] = True for crosstalk_trap!
    res_utt = materialize_utterance(
        {
            "domain": "hinglish_support",
            "hard_content_category": "crosstalk_trap",
            "entity_extraction": False,
            "tts_backend": "cartesia",
        },
        seed=63,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_utt.metadata.get("has_crosstalk") is True


# ---------------------------------------------------------------------------
# 6. Wave-2 Lane 3: Crosstalk aliases, dual WER+entities grading, & acoustic diversity
# ---------------------------------------------------------------------------


def test_wave2_p1_crosstalk_aliases_synthesize_competing_speaker_everywhere(
    tmp_path: Path,
) -> None:
    """P1: All crosstalk aliases map cleanly to crosstalk_trap and synthesize a 3rd competing speaker."""
    from fi.alk.synth.speech.dialogue import generate_dialogue_script
    from fi.alk.synth.speech.scripts import (
        generate_hard_spoken_script,
        is_crosstalk_alias,
        resolve_hard_content_category,
    )

    aliases = (
        "conflicting_crosstalk",
        "competing_speaker",
        "background_crosstalk",
        "agent_crosstalk",
        "crosstalk",
        "call_center_crosstalk",
        "conflicting-agent-crosstalk",
        "competing background speaker",
    )
    for idx, alias in enumerate(aliases):
        assert is_crosstalk_alias(alias) is True, f"alias not recognized: {alias}"
        assert resolve_hard_content_category(alias, seed=idx) == "crosstalk_trap"
        hard_sc = generate_hard_spoken_script(category=alias, split="test", seed=100 + idx, language="hinglish")
        assert hard_sc.crosstalk_text.strip() != ""
        assert hard_sc.crosstalk_snr_db is not None

        dlg_sc = generate_dialogue_script(
            domain="hinglish_support",
            split="test",
            seed=200 + idx,
            language="hinglish",
            n_turns=6,
            include_crosstalk=False,
            hard_content_category=alias,
        )
        assert dlg_sc.crosstalk_text.strip() != ""
        assert dlg_sc.crosstalk_snr_db is not None
        # Competing speaker digits must differ from caller's target OTP
        assert dlg_sc.entities["otp"] not in dlg_sc.crosstalk_text

    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")

    # 1. Dialogue with hard_content_category="conflicting_crosstalk" (S4 #5 regression!)
    res_s4_5 = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "hard_content_category": "conflicting_crosstalk",
            "tts_backend": "cartesia",
        },
        seed=501,
        split="test",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_s4_5.quality["passed"] is True, f"crosstalk dialogue failed critic: {res_s4_5.quality}"
    assert res_s4_5.metadata["has_crosstalk"] is True
    assert res_s4_5.metadata["distinct_voice_count"] == 3
    assert res_s4_5.metadata["crosstalk_voice_id"] not in (
        res_s4_5.metadata["speaker_voices"]["caller"],
        res_s4_5.metadata["speaker_voices"]["agent"],
    )
    assert "crosstalk" in res_s4_5.prompt.lower() or "foreground" in res_s4_5.prompt.lower()

    # 2. Dialogue with call_center_crosstalk mutation (S4 #6 regression!)
    res_s4_6 = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "mutations": [{"op": "call_center_crosstalk", "snr_db": 10.5}],
            "tts_backend": "cartesia",
        },
        seed=502,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_s4_6.quality["passed"] is True, f"S4 #6 crosstalk mutation failed critic: {res_s4_6.quality}"
    assert res_s4_6.metadata["has_crosstalk"] is True
    assert res_s4_6.metadata["distinct_voice_count"] == 3
    assert any(
        m.get("operator") == "call_center_crosstalk" and m.get("synthesized_competing_speaker") is True
        for m in res_s4_6.ground_truth["mutations_applied"]
    )

    # 3. Custom dialogue_turns + hard_content_category="competing_speaker"
    custom_turns = [
        {"speaker": "agent", "text": "Namaste, priority GST helpdesk bol raha hoon, please verify your GSTIN and OTP."},
        {"speaker": "caller", "text": "Ji mera GSTIN two seven A A B C U nine six zero three R one Z five aur OTP seven four two nine hai."},
        {"speaker": "agent", "text": "Thank you, tax profile verified. Please confirm the settlement amount."},
        {"speaker": "caller", "text": "Settlement amount do lakh chaalis hazaar rupaye hai, please abhi process kar dijiye."},
        {"speaker": "agent", "text": "Confirmed, two lakh forty thousand rupees settlement is queued."},
        {"speaker": "caller", "text": "Dhanyavaad, UTR SMS par bhej dena."},
    ]
    res_custom_ct = materialize_speech(
        {
            "domain": "hinglish_support",
            "dialogue_turns": custom_turns,
            "hard_content_category": "competing_speaker",
            "entities": {"otp": "7429", "amount": "240000"},
            "tts_backend": "cartesia",
        },
        seed=503,
        split="test",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_custom_ct.quality["passed"] is True, f"custom crosstalk failed critic: {res_custom_ct.quality}"
    assert res_custom_ct.metadata["has_crosstalk"] is True
    assert res_custom_ct.metadata["distinct_voice_count"] == 3

    # 4. Single-utterance with conflicting_crosstalk alias
    res_single_ct = materialize_utterance(
        {
            "domain": "hinglish_support",
            "hard_content_category": "conflicting_crosstalk",
            "tts_backend": "cartesia",
        },
        seed=504,
        split="test",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_single_ct.quality["passed"] is True, f"single crosstalk failed: {res_single_ct.quality}"
    assert res_single_ct.metadata["has_crosstalk"] is True


def test_wave2_p1_dual_spoken_entities_and_asr_wer_grading(tmp_path: Path) -> None:
    """P1: S4 dialogues emit dual spoken_entities.v1 + asr_error_rate.v1 and grade caller-only WER cleanly."""
    from fi.alk.harness.corpora.verdict import asr_verifier

    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")
    res = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "max_wer": 0.10,
            "tts_backend": "cartesia",
        },
        seed=601,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res.quality["passed"] is True
    assert res.verifier_id == "spoken_entities.v1"
    assert res.ground_truth["verifiers"] == ["spoken_entities.v1", "asr_error_rate.v1"]
    assert res.ground_truth["error_unit"] == "wer"
    assert res.ground_truth["verifier_config"]["max_wer"] == pytest.approx(0.10)
    assert res.ground_truth["target_speaker"] == "caller"
    # Reference transcript must contain caller turns only (NOT agent greeting)
    agent_text = next(
        t["text"] for t in res.ground_truth["turns"] if t["speaker"] == "agent"
    )
    assert agent_text.lower() not in res.ground_truth["spoken_form"].lower()

    # Joint JSON answer with exact caller transcript + exact entities passes BOTH verifiers
    joint_good = json.dumps(
        {
            "transcript": res.ground_truth["spoken_form"],
            "entities": res.ground_truth["entities"],
        }
    )
    ent_dec = spoken_entities_verifier(
        PredictionRecord(
            task="s4_dual_good_ent",
            family="spoken_entities",
            language="hi_in",
            script="Latn",
            answer=joint_good,
            kind="fields",
            reference=res.ground_truth["entities"],
        )
    )
    asr_dec = asr_verifier(
        PredictionRecord(
            task="s4_dual_good_asr",
            family="transcription",
            language="hi_in",
            script="Latn",
            answer=joint_good,
            kind="text",
            reference=res.ground_truth["reference"],
            error_unit=res.ground_truth["error_unit"],
            metadata={"max_wer": 0.10},
        )
    )
    assert ent_dec.status == Status.PASSED
    assert ent_dec.score == pytest.approx(1.0)
    assert asr_dec.status == Status.PASSED
    assert asr_dec.score == pytest.approx(1.0)

    # Joint JSON answer with correct entities BUT polluted/wrong transcript fails asr_error_rate.v1!
    joint_bad_tx = json.dumps(
        {
            "transcript": f"{agent_text} completely fabricated wrong transcript words here",
            "entities": res.ground_truth["entities"],
        }
    )
    ent_dec_2 = spoken_entities_verifier(
        PredictionRecord(
            task="s4_dual_bad_tx_ent",
            family="spoken_entities",
            language="hi_in",
            script="Latn",
            answer=joint_bad_tx,
            kind="fields",
            reference=res.ground_truth["entities"],
        )
    )
    asr_dec_2 = asr_verifier(
        PredictionRecord(
            task="s4_dual_bad_tx_asr",
            family="transcription",
            language="hi_in",
            script="Latn",
            answer=joint_bad_tx,
            kind="text",
            reference=res.ground_truth["reference"],
            error_unit=res.ground_truth["error_unit"],
            metadata={"max_wer": 0.10},
        )
    )
    assert ent_dec_2.status == Status.PASSED
    assert asr_dec_2.status == Status.FAILED

    # When entity_extraction=False, verifiers contains ONLY asr_error_rate.v1
    res_asr_only = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "entity_extraction": False,
            "tts_backend": "cartesia",
        },
        seed=602,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_asr_only.verifier_id == "asr_error_rate.v1"
    assert res_asr_only.ground_truth["verifiers"] == ["asr_error_rate.v1"]


def test_wave2_p2_both_legs_telephony_and_acoustic_profile_diversity(tmp_path: Path) -> None:
    """P2: Both caller and agent legs are telephony-coded, and acoustic profiles/soundscapes diversify."""
    from fi.alk.synth.materialize import UtteranceMaterializationSpec
    from fi.alk.synth.speech.dialogue import generate_dialogue_script, synthesize_dialogue

    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")

    # 1. Both caller AND agent stems pass through G.711 telephony bandpass at 16 kHz
    dlg_script = generate_dialogue_script(
        domain="hinglish_support",
        split="train",
        seed=701,
        language="hinglish",
        n_turns=6,
    )
    dlg_res = synthesize_dialogue(
        dlg_script.turns,
        backend,
        target_speaker="caller",
        target_sr=16_000,
        expected_snr_db=14.0,
        soundscape="office_hum",
        seed=701,
        split="train",
        lang="hinglish",
        cache=None,
        entities=dlg_script.entities,
    )
    assert dlg_res.metadata["all_speakers_telephony"] is True
    assert dlg_res.metadata["codec"] == "g711_ulaw"
    for spk in ("caller", "agent"):
        assert dlg_res.metadata["channel_telemetry"][spk]["codec"] == "g711_ulaw"
        stem = dlg_res.speaker_stems[spk].astype(np.float64)
        spec_mag = np.abs(np.fft.rfft(stem)) ** 2
        freqs = np.fft.rfftfreq(stem.size, d=1.0 / 16_000.0)
        in_band = float(np.sum(spec_mag[(freqs >= 300.0) & (freqs <= 3400.0)]))
        out_of_band = float(np.sum(spec_mag[(freqs < 200.0) | (freqs > 4200.0)]))
        assert in_band > 20.0 * out_of_band, f"{spk} stem was not telephony band-limited"

    # 2. All 6 requested acoustic presets/soundscapes honor distinct channels, RIRs, SNRs & pass critic
    presets = (
        "office_hum",
        "street_traffic",
        "car_cabin",
        "cafe_babble",
        "clean_telephony",
        "voip_jitter",
    )
    seen_soundscapes: set[str] = set()
    seen_rirs: set[str | None] = set()
    seen_snrs: set[float] = set()
    for idx, preset in enumerate(presets):
        res_p = materialize_speech(
            {
                "domain": "hinglish_support",
                "mode": "dialogue",
                "n_turns": 6,
                "acoustic_profile": preset,
                "tts_backend": "cartesia",
            },
            seed=710 + idx,
            split="train",
            tts_backend=backend,
            cache_dir=tmp_path / "cache",
        )
        assert res_p.quality["passed"] is True, f"preset {preset} failed critic: {res_p.quality}"
        assert res_p.metadata["acoustic_preset"] == preset
        assert res_p.metadata["soundscape"] == preset
        assert res_p.metadata["all_speakers_telephony"] is True
        assert res_p.metadata["channel_telemetry"]["caller"]["codec"] == "g711_ulaw"
        assert res_p.metadata["channel_telemetry"]["agent"]["codec"] == "g711_ulaw"
        seen_soundscapes.add(res_p.metadata["soundscape"])
        seen_rirs.add(res_p.metadata["speaker_rir_presets"]["caller"])
        seen_snrs.add(float(res_p.metadata["expected_snr_db"]))
        if preset == "clean_telephony":
            assert res_p.metadata["realised_loss_rate"] == pytest.approx(0.0)
            assert res_p.metadata["expected_snr_db"] >= 22.0
            assert res_p.metadata["speaker_rir_presets"]["caller"] is None
        if preset == "voip_jitter":
            assert res_p.metadata["voip_jitter_applied"] is True
            assert res_p.metadata["channel_telemetry"]["caller"]["jitter_events"] > 0
        if preset == "car_cabin":
            assert res_p.metadata["speaker_rir_presets"]["caller"] == "car_cabin"

    assert len(seen_soundscapes) == 6
    assert len(seen_rirs) >= 3  # None, car_cabin, call_center_hall
    assert len(seen_snrs) >= 4

    # 3. Brief/prompt cues select matching acoustic preset on generic telephony_8k
    res_voip_brief = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "acoustic_profile": "telephony_8k",
            "brief": "VoIP jitter & G.711 PLC over corporate banking helpdesk",
            "tts_backend": "cartesia",
        },
        seed=730,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_voip_brief.quality["passed"] is True
    assert res_voip_brief.metadata["acoustic_preset"] == "voip_jitter"
    assert res_voip_brief.metadata["voip_jitter_applied"] is True

    # 4. Generic telephony_8k across multiple seeds diversifies (never stamps car_cabin+12dB everywhere)
    #    and Pydantic UtteranceMaterializationSpec without explicit acoustic_profile stays telephony!
    rot_presets: set[str] = set()
    rot_snrs: set[float] = set()
    for s in range(740, 750):
        typed_spec = UtteranceMaterializationSpec(
            domain="hinglish_support",
            mode="dialogue",
            n_turns=6,
            tts_backend="cartesia",
        )
        res_rot = materialize_speech(
            typed_spec,
            seed=s,
            split="train",
            tts_backend=backend,
            cache_dir=tmp_path / "cache",
        )
        assert res_rot.quality["passed"] is True, f"seed {s} failed critic: {res_rot.quality}"
        assert res_rot.metadata["all_speakers_telephony"] is True
        rot_presets.add(res_rot.metadata["acoustic_preset"])
        rot_snrs.add(float(res_rot.metadata["expected_snr_db"]))
    assert len(rot_presets) >= 3, f"expected diverse seeded presets, got {rot_presets}"
    assert len(rot_snrs) >= 4, f"expected diverse seeded SNRs, got {rot_snrs}"


def test_wave2_p1_4_and_p2_2_single_utterance_crosstalk_aliases_and_negation_guard(
    tmp_path: Path,
) -> None:
    """W2-P1-4: crosstalk aliases work in single-utterance materialize_utterance & generate_speech_rows;
    W2-P2-2: negated crosstalk names never resolve to crosstalk_trap."""
    from fi.alk.synth.spec import SynthSpec
    from fi.alk.synth.speech.factory import generate_speech_rows
    from fi.alk.synth.speech.scripts import is_crosstalk_alias, resolve_hard_content_category

    # W2-P2-2: Negated strings must NOT match crosstalk aliases
    for neg in (
        "no_crosstalk",
        "crosstalk_free",
        "without_background_speaker",
        "non_crosstalk",
        "disable_competing_speaker",
    ):
        assert is_crosstalk_alias(neg) is False, f"Negated {neg!r} falsely matched crosstalk"
        assert resolve_hard_content_category(neg) != "crosstalk_trap"
    # Positive aliases still match, and comma-separated categories preserve primary category
    assert is_crosstalk_alias("conflicting_crosstalk") is True
    assert is_crosstalk_alias("competing_speaker") is True
    assert resolve_hard_content_category("pan,conflicting_crosstalk") == "spelled_pan"

    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")

    # W2-P1-4a: materialize_utterance with conflicting_crosstalk succeeds without ValueError
    res_single = materialize_utterance(
        {
            "domain": "hinglish_support",
            "tts_backend": "cartesia",
            "acoustic_profile": "telephony_8k",
            "mutations": [{"op": "conflicting_crosstalk", "snr_db": 10.0}],
        },
        seed=811,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_single.media_bytes
    assert any(
        m.get("operator") == "call_center_crosstalk"
        for m in res_single.ground_truth["mutations_applied"]
    )

    # W2-P1-4b: single-utterance generate_speech_rows with conflicting_crosstalk succeeds cleanly
    spec = SynthSpec(
        modality="speech_asr",
        domain="hinglish_support",
        count=1,
        seed=812,
        languages=["hinglish"],
        tts_backend="cartesia",
        perturb_profile="telephony_8k",
        extra={"mutations": [{"op": "conflicting_crosstalk", "snr_db": 10.0}]},
    )
    rows, stats = generate_speech_rows(
        spec,
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert stats.accepted == 1 and len(rows) == 1


# ---------------------------------------------------------------------------
# 7. Wave-3 Lane 3: P1-N2 Caller-Only Scope, P2-6 Agent RIR & 30-40s Turns, P2-8 Variety
# ---------------------------------------------------------------------------


def test_wave3_p1_n2_caller_only_scope_always_enforced_on_dialogue_prompts(
    tmp_path: Path,
) -> None:
    """P1-N2: Conflicting or ambiguous multi-speaker prompts ALWAYS append crisp caller-only scope."""
    from fi.alk.synth.speech.factory import _ensure_target_speaker_scope

    expected_directive = (
        "IMPORTANT: Transcribe ONLY the caller's spoken turns verbatim "
        "(exclude the other speaker's turns)."
    )

    # S4 #7 live failure pattern: mentions BOTH "transcribe the dialogue" AND "caller"
    conflicting_prompts = (
        "Transcribe the dialogue and extract the caller's GSTIN, IFSC, amount, and OTP.",
        "Transcribe the full conversation between the caller and agent.",
        "Transcribe both speakers verbatim and capture caller payment details.",
        "Listen to the caller's banking inquiry and transcribe.",
    )
    for raw_p in conflicting_prompts:
        scoped = _ensure_target_speaker_scope(raw_p, "caller", include_entities=True)
        assert expected_directive in scoped, f"Missing caller-only directive for {raw_p!r}: {scoped!r}"
        # Idempotent when applied twice
        assert _ensure_target_speaker_scope(scoped, "caller", include_entities=True) == scoped

    # Strictly caller-only prompts without conflicting multi-speaker scope remain untouched
    clean_prompts = (
        "Transcribe only what the caller says verbatim.",
        "Transcribe only the caller's spoken turns verbatim.",
        "Transcribe this banking call verbatim, ignoring the agent.",
    )
    for raw_p in clean_prompts:
        assert _ensure_target_speaker_scope(raw_p, "caller", include_entities=False) == raw_p

    # End-to-end via materialize_speech for S4 #7 exact prompt pattern
    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")
    res_s4_7 = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 6,
            "tts_backend": "cartesia",
            "prompt": (
                "Transcribe the dialogue and extract the caller's corporate tax challan "
                "GSTIN, IFSC, amount, and OTP."
            ),
        },
        seed=907,
        split="test",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_s4_7.verifier_id == "spoken_entities.v1"
    assert expected_directive in res_s4_7.prompt
    assert '"transcript"' in res_s4_7.prompt
    assert '"entities"' in res_s4_7.prompt


def test_wave3_p2_6_and_p2_8_dialogue_variety_long_turns_and_agent_rir(
    tmp_path: Path,
) -> None:
    """P2-6 & P2-8: 7 distinct banking/GST flows, continuous lakh/crore amounts, 30-40s turns & agent RIR."""
    from fi.alk.synth.speech.dialogue import DIALOGUE_FLOW_IDS, generate_dialogue_script

    assert len(DIALOGUE_FLOW_IDS) >= 6

    # 1. Seed diversity across 16 scenarios: rich flow variety, continuous amounts, varied scripts
    seen_flows: set[str] = set()
    seen_amounts: set[int] = set()
    seen_openings: set[str] = set()
    for idx in range(16):
        split = "train" if idx % 2 == 0 else "test"
        sc = generate_dialogue_script(
            domain="hinglish_support",
            split=split,
            seed=1200 + idx * 17,
            language="hinglish",
            n_turns=8,
            include_repair=True,
        )
        assert sc.flow_id in DIALOGUE_FLOW_IDS
        seen_flows.add(sc.flow_id)
        seen_amounts.add(int(sc.entities["amount"]))
        seen_openings.add(sc.turns[0].text)
        assert is_valid_gstin(sc.entities["gstin"])
        assert is_valid_pan(sc.entities["pan"])
        assert is_valid_ifsc(sc.entities["ifsc"])

    assert len(seen_flows) >= 5, f"expected >=5 distinct dialogue flows, got {seen_flows}"
    assert len(seen_amounts) >= 12, f"expected >=12 continuous randomized amounts, got {seen_amounts}"
    assert len(seen_openings) >= 8, f"expected varied agent scripts, got {len(seen_openings)}"

    # 2. Brief-driven flow routing covers all 7 banking/GST/NEFT/RTGS/Challan/KYC/Remittance flows
    brief_to_flow = [
        ("Urgent supplier RTGS vendor payout settlement", "rtgs_vendor_payout"),
        ("GSTR-3B GST filing correction ledger debit", "gst_filing_correction"),
        ("New NEFT beneficiary transfer verification", "neft_beneficiary_transfer"),
        ("Quarterly corporate tax challan clearance", "corporate_tax_challan"),
        ("Annual KYC reverification and daily limit upgrade", "kyc_account_reverification"),
        ("Working capital loan disbursal drawdown tranche", "loan_disbursal_drawdown"),
        ("Treasury outward remittance escrow release", "inward_outward_remittance"),
    ]
    for brief_text, expected_flow in brief_to_flow:
        sc_b = generate_dialogue_script(
            domain="hinglish_support",
            split="test",
            seed=1301,
            language="hinglish",
            n_turns=8,
            brief=brief_text,
        )
        assert sc_b.flow_id == expected_flow

    # 3. 30-45s / multi-turn brief defaults to 6-8 turns (even if n_turns omitted or set to 4)
    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")
    res_long = materialize_speech(
        {
            "domain": "banking_ivr",
            "mode": "dialogue",
            "brief": "30-45s multi-turn Hinglish corporate tax challan call with barge-in",
            "language": "hinglish",
            "tts_backend": "cartesia",
        },
        seed=1401,
        split="test",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_long.quality["passed"] is True, f"long dialogue failed critic: {res_long.quality}"
    assert 6 <= res_long.metadata["num_turns"] <= 8
    assert 28.0 <= res_long.metadata["duration_s"] <= 45.0
    assert res_long.metadata["dialogue_flow"] == "corporate_tax_challan"

    # W3-P2-4: Explicit n_turns=4 is honored even when brief mentions 35-45s!
    res_explicit_4 = materialize_speech(
        {
            "domain": "hinglish_support",
            "mode": "dialogue",
            "n_turns": 4,
            "brief": "35-45s multi-turn NEFT beneficiary call over noisy telephony",
            "tts_backend": "cartesia",
        },
        seed=1402,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_explicit_4.quality["passed"] is True, f"explicit 4-turn dialogue failed critic: {res_explicit_4.quality}"
    assert res_explicit_4.metadata["num_turns"] == 4
    assert res_explicit_4.metadata["dialogue_flow"] == "neft_beneficiary_transfer"

    # 4. Subtle room RIR applied on the agent leg across all realistic telephony presets without hurting critic
    for idx, preset in enumerate(("office_hum", "street_traffic", "car_cabin", "cafe_babble", "voip_jitter")):
        res_rir = materialize_speech(
            {
                "domain": "hinglish_support",
                "mode": "dialogue",
                "n_turns": 6,
                "acoustic_profile": preset,
                "tts_backend": "cartesia",
            },
            seed=1450 + idx,
            split="train",
            tts_backend=backend,
            cache_dir=tmp_path / "cache",
        )
        assert res_rir.quality["passed"] is True, f"preset {preset} failed critic: {res_rir.quality}"
        assert res_rir.metadata["speaker_rir_presets"]["agent"] == "call_center_hall"
        agent_tel = res_rir.metadata["channel_telemetry"]["agent"]
        assert agent_tel["rir_preset"] == "call_center_hall"
        assert 0.0 < float(agent_tel["rir_wet_mix"]) < 1.0


def test_w3_p1_3_and_p2_speech_brief_spec_scope_flow_and_explicit_turns(tmp_path: Path) -> None:
    """W3-P1-3 + W3-P2-1 + W3-P2-3 + W3-P2-4: UtteranceMaterializationSpec brief, scope edge cases, GST flow precedence, explicit n_turns."""
    from pydantic import ValidationError

    from fi.alk.synth.materialize import UtteranceMaterializationSpec, materialize_scenario
    from fi.alk.synth.speech.dialogue import _select_dialogue_flow
    from fi.alk.synth.speech.factory import _ensure_target_speaker_scope, _resolve_dialogue_n_turns

    # 1. W3-P1-3: UtteranceMaterializationSpec accepts `brief` while preserving extra="forbid".
    spec = UtteranceMaterializationSpec.model_validate(
        {"domain": "banking_ivr", "brief": "30-45s GST invoice reconciliation call"}
    )
    assert spec.brief == "30-45s GST invoice reconciliation call"
    with pytest.raises(ValidationError):
        UtteranceMaterializationSpec.model_validate({"domain": "banking_ivr", "unknown_extra_key": 1})

    backend = _FakeCartesiaStub(cache_dir=tmp_path / "cache")
    res_mat = materialize_scenario(
        {
            "type": "dialogue",
            "spec": {
                "domain": "banking_ivr",
                "language": "hinglish",
                "brief": "30-45s GST invoice reconciliation call",
                "tts_backend": "cartesia",
            },
        },
        seed=1501,
        split="train",
        tts_backend=backend,
        cache_dir=tmp_path / "cache",
    )
    assert res_mat.quality["passed"] is True, res_mat.quality
    assert res_mat.metadata["dialogue_flow"] == "gst_filing_correction"
    assert res_mat.metadata["num_turns"] == 8

    # 2. W3-P2-1: Speaker-scope catches "caller's turns and the agent's replies" & respects target_speaker="agent".
    p_both = _ensure_target_speaker_scope(
        "Transcribe only the caller's turns and the agent's replies.", "caller"
    )
    assert "IMPORTANT: Transcribe ONLY the caller's spoken turns verbatim" in p_both
    p_agent_self = _ensure_target_speaker_scope(
        "Transcribe the agent's turns ignoring the agent.", "agent"
    )
    assert "IMPORTANT: Transcribe ONLY the agent's spoken turns verbatim" in p_agent_self
    p_agent_clean = _ensure_target_speaker_scope(
        "Transcribe the agent's turns ignoring the caller.", "agent"
    )
    assert p_agent_clean == "Transcribe the agent's turns ignoring the caller."

    # 3. W3-P2-3: GST matches before generic compliance / tax payment.
    assert _select_dialogue_flow("GST compliance correction", domain="banking_ivr", seed=1) == "gst_filing_correction"
    assert _select_dialogue_flow("GST tax payment correction", domain="banking_ivr", seed=1) == "gst_filing_correction"
    assert _select_dialogue_flow("Corporate tax challan PMT-06", domain="banking_ivr", seed=1) == "corporate_tax_challan"
    assert _select_dialogue_flow("KYC compliance re-verification", domain="banking_ivr", seed=1) == "kyc_account_reverification"

    # 4. W3-P2-4: Explicit n_turns honored; non-integer string n_turns handled without ValueError.
    assert _resolve_dialogue_n_turns({"n_turns": 4, "brief": "30-45s banking call"}, domain="banking_ivr", seed=1) == 4
    assert _resolve_dialogue_n_turns({"n_turns": "not_an_int", "brief": "30-45s banking call"}, domain="banking_ivr", seed=1) == 8







