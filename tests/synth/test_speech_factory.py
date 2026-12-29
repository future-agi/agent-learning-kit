"""Comprehensive unit and end-to-end tests for the Track 2 Synthetic Speech & ASR Factory."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from fi.alk.harness.corpora import (
    CorpusAccess,
    CorpusReleases,
    load_corpus_suite,
)
from fi.alk.harness.corpora.__main__ import main as corpora_cli_main
from fi.alk.harness.corpora.licenses import SYNTHETIC_LICENSE_SPDX
from fi.alk.harness.corpora.manifest import RenderPolicy
from fi.alk.harness.corpora.render import encode_pcm16_wav
from fi.alk.harness.terminal_verdict import Status
from fi.alk.media import Media, from_wire, parse_wav_mono_float32
from fi.alk.synth import SynthSpec
from fi.alk.synth.speech import (
    ELEVENLABS_REFUSAL_MESSAGE,
    SUPPORTED_SPEECH_DOMAINS,
    CartesiaTtsBackend,
    GeminiTtsBackend,
    HttpResponse,
    KokoroAssetSpec,
    KokoroOnnxBackend,
    NormalizedUtterance,
    OpenAiTtsBackend,
    OutOfLexiconError,
    TtsBackend,
    TtsDiskCache,
    TtsUnavailableError,
    VertexTtsBackend,
    build_speech_corpus,
    check_audio_quality,
    estimate_phoneme_count,
    encode_kokoro_tokens,
    fetch_kokoro_models,
    generate_speech_rows,
    generate_speech_script,
    integer_to_words,
    lexicon_g2p,
    normalize_utterance,
    ordinal_to_words,
    partition_voices,
    process_speech_audio,
    resolve_tts_backend,
)

# ---------------------------------------------------------------------------
# Realistic formant-modulated deterministic test speech waveform
# ---------------------------------------------------------------------------


def _make_formant_speech(
    text: str,
    *,
    sample_rate: int = 24_000,
    seed: int = 0,
    voice: str = "default",
) -> np.ndarray:
    """Synthesize a deterministic multi-formant speech-like waveform for offline tests.

    Duration scales with estimated phoneme count (~0.085 s/phoneme, clamped to [0.9s, 8.0s])
    and distributes energy across F0 + 4 vocal-tract formant bands (150-3500 Hz) with
    syllabic amplitude modulation so spectral-flatness and formant-band guards pass cleanly.
    """
    digest = hashlib.sha256(f"{voice}:{seed}:{text}".encode("utf-8")).digest()
    rng = np.random.default_rng(int.from_bytes(digest[:8], "big"))

    phonemes = max(12, estimate_phoneme_count(text))
    duration_s = float(np.clip(phonemes * 0.085, 0.9, 8.0))
    n = int(round(duration_s * sample_rate))
    t = np.arange(n, dtype=np.float64) / float(sample_rate)

    # Pitch contour (F0 ~ 125-190 Hz with subtle prosody modulation).
    f0_base = 125.0 + float(digest[8] % 65)
    f0 = f0_base * (1.0 + 0.08 * np.sin(2.0 * np.pi * 1.7 * t))
    phase = 2.0 * np.pi * np.cumsum(f0) / float(sample_rate)

    # Multi-formant vocal tract harmonics spanning all 4 speech bands:
    # Band 1: 80-400 Hz, Band 2: 400-1000 Hz, Band 3: 1000-2200 Hz, Band 4: 2200-3800 Hz.
    sig = np.zeros(n, dtype=np.float64)
    formant_centers = (
        (240.0 + float(digest[9] % 80), 0.35),
        (680.0 + float(digest[10] % 180), 0.30),
        (1550.0 + float(digest[11] % 350), 0.22),
        (2750.0 + float(digest[12] % 450), 0.16),
    )
    for k in range(1, 24):
        freq_k = k * f0_base
        if freq_k >= min(3700.0, sample_rate * 0.45):
            break
        gain = 0.0
        for center, weight in formant_centers:
            bw = 180.0 + 0.12 * center
            gain += weight * np.exp(-0.5 * ((freq_k - center) / bw) ** 2)
        if gain > 0.01:
            sig += gain * np.sin(k * phase + float(rng.uniform(0.0, 2.0 * np.pi)))

    # Add light fricative broadband burst energy in 2000-3600 Hz.
    fricative_env = 0.5 * (1.0 + np.sin(2.0 * np.pi * 4.3 * t + 0.7))
    sig += 0.03 * fricative_env * rng.standard_normal(n)

    # Syllabic amplitude envelope (~4 Hz) with gentle onset/offset ramps.
    syllable_env = 0.35 + 0.65 * (0.5 * (1.0 + np.sin(2.0 * np.pi * 3.8 * t)))
    ramp = min(int(0.03 * sample_rate), n // 4)
    env = np.ones(n, dtype=np.float64)
    if ramp > 0:
        env[:ramp] = np.linspace(0.0, 1.0, ramp)
        env[-ramp:] = np.linspace(1.0, 0.0, ramp)
    sig = sig * syllable_env * env

    peak = float(np.max(np.abs(sig)))
    if peak > 0.0:
        sig = sig * (0.45 / peak)
    return sig.astype(np.float32)


class _DeterministicFakeCloudBackend(TtsBackend):
    """In-memory deterministic cloud TTS stub for end-to-end factory tests."""

    name = "vertex"
    license_spdx = "LicenseRef-Google-Cloud-TTS"
    is_cloud = True
    deterministic = True
    supported_languages = ("en", "en-US", "hi", "hi-IN", "hinglish")

    def __init__(self, *, is_cloud: bool = True, backend_name: str = "vertex") -> None:
        self.is_cloud = is_cloud
        self.name = backend_name
        self.license_spdx = (
            "Apache-2.0" if not is_cloud else "LicenseRef-Google-Cloud-TTS"
        )
        self.calls = 0

    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        _ = lang
        roster = [f"{self.name}_v{i}" for i in range(8)]
        return partition_voices(roster, split)

    def synthesize(
        self,
        text: str,
        voice: str,
        *,
        lang: str = "en",
        seed: int = 0,
    ) -> tuple[np.ndarray, int]:
        _ = lang
        self.calls += 1
        return _make_formant_speech(text, sample_rate=24_000, seed=seed, voice=voice), 24_000


# ---------------------------------------------------------------------------
# 1. Text Normalizer Tests (normalize.py)
# ---------------------------------------------------------------------------


def test_normalize_numbers_decimals_ordinals_currency_dates_times_units_and_ids() -> None:
    # Integers across full range
    assert integer_to_words(0) == "zero"
    assert integer_to_words(19) == "nineteen"
    assert integer_to_words(42) == "forty two"
    assert integer_to_words(500) == "five hundred"
    assert (
        integer_to_words(999_999_999)
        == "nine hundred ninety nine million nine hundred ninety nine thousand nine hundred ninety nine"
    )

    # Decimals
    assert normalize_utterance("Pi is 3.14 today.").spoken_form == "Pi is three point one four today."
    assert normalize_utterance("Margin 0.05").spoken_form == "Margin zero point zero five"

    # Ordinals
    assert ordinal_to_words(1) == "first"
    assert ordinal_to_words(2) == "second"
    assert ordinal_to_words(23) == "twenty third"
    assert (
        normalize_utterance("1st place, 2nd floor, 23rd avenue").spoken_form
        == "first place, second floor, twenty third avenue"
    )

    # Currencies
    assert normalize_utterance("$42.50").spoken_form == "forty two dollars and fifty cents"
    assert normalize_utterance("₹500").spoken_form == "five hundred rupees"
    assert normalize_utterance("€19.99").spoken_form == "nineteen euros and ninety nine cents"
    assert normalize_utterance("£25.50").spoken_form == "twenty five pounds and fifty pence"
    assert (
        normalize_utterance("Rs. 1,250.50").spoken_form
        == "one thousand two hundred fifty rupees and fifty paise"
    )

    # Percentages
    assert normalize_utterance("Rate is 12.5%").spoken_form == "Rate is twelve point five percent"

    # Dates & times
    assert (
        normalize_utterance("2026-12-22").spoken_form
        == "December twenty second twenty twenty six"
    )
    assert normalize_utterance("9:30 AM").spoken_form == "nine thirty A M"
    assert normalize_utterance("2:05 PM").spoken_form == "two oh five P M"
    assert normalize_utterance("10:00 AM").spoken_form == "ten A M"

    # Phone & ID digit sequences
    assert (
        normalize_utterance("Call 555-019-2834 for RX-482910").spoken_form
        == "Call five five five zero one nine two eight three four for R X four eight two nine one zero"
    )
    assert (
        normalize_utterance("Verify OTP 048291").spoken_form
        == "Verify OTP zero four eight two nine one"
    )

    # Common units
    assert normalize_utterance("Take 500 mg and 10 ml").spoken_form == "Take five hundred milligrams and ten milliliters"
    assert normalize_utterance("Distance 3.5 km weight 2 kg").spoken_form == "Distance three point five kilometers weight two kilograms"
    assert normalize_utterance("1 mg daily").spoken_form == "one milligram daily"

    # NormalizedUtterance fields & Devanagari phoneme estimate
    res = normalize_utterance("Pay $42.50 on 2026-12-22 at 9:30 AM.")
    assert isinstance(res, NormalizedUtterance)
    assert res.written_form == "Pay $42.50 on 2026-12-22 at 9:30 AM."
    assert (
        res.spoken_form
        == "Pay forty two dollars and fifty cents on December twenty second twenty twenty six at nine thirty A M."
    )
    assert res.phoneme_estimate > 30

    deva = normalize_utterance("मेरा balance ₹500 confirm कर दीजिए।", lang="hi-IN")
    assert "five hundred rupees" in deva.spoken_form
    assert deva.phoneme_estimate >= 15


# ---------------------------------------------------------------------------
# 2. Domain Scripts, Hinglish Code-Switching & Held-Out Disjointness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("domain", SUPPORTED_SPEECH_DOMAINS)
def test_domain_scripts_and_held_out_template_disjointness(domain: str) -> None:
    spec = SynthSpec(
        modality="speech_asr",
        domain=domain,
        count=30,
        seed=42,
        languages=["hi-IN"] if domain == "hinglish_support" else ["en-US"],
        difficulty="mixed",
    )
    train_templates: set[str] = set()
    test_templates: set[str] = set()

    for i in range(24):
        tr = generate_speech_script(spec, split="train", seed=spec.task_seed(i))
        te = generate_speech_script(spec, split="test", seed=spec.task_seed(i + 100))
        assert tr.spoken_form.strip()
        assert te.spoken_form.strip()
        assert tr.phoneme_estimate > 0
        assert te.phoneme_estimate > 0
        # Determinism check
        assert tr == generate_speech_script(spec, split="train", seed=spec.task_seed(i))
        train_templates.add(tr.template_id)
        test_templates.add(te.template_id)

    assert train_templates
    assert test_templates
    assert train_templates.isdisjoint(test_templates)


def test_hinglish_romanized_devanagari_and_code_switch_plus_custom_slots() -> None:
    spec = SynthSpec(
        modality="speech_asr",
        domain="hinglish_support",
        count=24,
        seed=7,
        languages=["hi-IN"],
        extra={"code_switch_rate": 0.9},
    )
    scripts = [
        generate_speech_script(spec, split="train", seed=spec.task_seed(i))
        for i in range(24)
    ]
    detected_scripts = {s.script for s in scripts}
    assert "Latn" in detected_scripts
    assert "Deva" in detected_scripts
    assert any(s.code_switched for s in scripts)
    # Confirm live/_perturb.apply_code_switch produces phonetic forms ONLY in tts_text,
    # NEVER baking misspelled English words like "akaunt"/"verefai" into ground-truth
    # written_form or spoken_form!
    code_switch_tokens = ("verefai", "konfirm", "akaunt", "balans", "kansel", "transfar", "sekurité")
    assert any(
        any(tok in s.tts_text.lower() for tok in code_switch_tokens)
        for s in scripts
    )
    for s in scripts:
        for tok in code_switch_tokens:
            assert tok not in s.written_form.lower(), f"misspelled token {tok!r} leaked into written_form"
            assert tok not in s.spoken_form.lower(), f"misspelled token {tok!r} leaked into spoken_form"

    # Custom domain vocabulary & slot overrides via field_schema / extra
    custom_spec = SynthSpec(
        modality="speech_asr",
        domain="pharmacy_refill",
        count=6,
        seed=15,
        field_schema={"medication": ["levothyroxine"], "pharmacy_branch": ["Indiranagar Central"]},
        extra={
            "train_templates": ["Please prepare {medication} at {pharmacy_branch} by {time}."],
            "test_templates": ["Refill status for {medication} at {pharmacy_branch} on {date}."],
        },
    )
    tr = generate_speech_script(custom_spec, split="train", seed=101)
    te = generate_speech_script(custom_spec, split="test", seed=102)
    assert "levothyroxine" in tr.spoken_form
    assert "Indiranagar Central" in tr.spoken_form
    assert tr.template_id != te.template_id
    assert "Refill status" in te.spoken_form


# ---------------------------------------------------------------------------
# 3. ElevenLabs Hard Refusal & Backend Resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_name",
    [
        "elevenlabs",
        "ElevenLabs",
        "eleven labs",
        "Eleven Labs",
        "eleven_labs",
        "eleven-labs",
        "Eleven-Labs",
        "11labs",
        "11 labs",
    ],
)
def test_elevenlabs_hard_refusal_wall(bad_name: str) -> None:
    from fi.alk.synth.spec import is_excluded_tts_backend

    assert is_excluded_tts_backend(bad_name) is True
    with pytest.raises(ValueError, match=ELEVENLABS_REFUSAL_MESSAGE):
        resolve_tts_backend(bad_name)


def test_auto_resolution_priority_and_disjoint_voices(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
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
    monkeypatch.setenv("ALK_SYNTH_CACHE_DIR", str(tmp_path / "empty_cache"))

    with pytest.raises(TtsUnavailableError):
        resolve_tts_backend("auto")

    # Per Founder Decision #1, OpenAI is NOT silently auto-selected under "auto"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    with pytest.raises(TtsUnavailableError):
        resolve_tts_backend("auto")
    assert resolve_tts_backend("openai").name == "openai"

    # Without Cartesia, Vertex > Gemini priority holds
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test")
    assert resolve_tts_backend("auto").name == "gemini"

    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", "ya29.test")
    assert resolve_tts_backend("auto").name == "vertex"

    # Cartesia-first whenever CARTESIA_API_KEY (or SIMULATOR_CARTESIA_API_KEY) is configured!
    monkeypatch.setenv("CARTESIA_API_KEY", "cartesia-test")
    assert resolve_tts_backend("auto").name == "cartesia"
    assert resolve_tts_backend("auto", lang="hinglish").name == "cartesia"
    assert resolve_tts_backend("auto", prefer="vertex").name == "vertex"

    # Disjoint train/test voice pools across every backend and across en / en-us / en-gb!
    for backend in (
        VertexTtsBackend(access_token="t"),
        GeminiTtsBackend(api_key="k"),
        CartesiaTtsBackend(api_key="k"),
        OpenAiTtsBackend(api_key="k"),
        KokoroOnnxBackend(cache_dir=tmp_path),
    ):
        for lang in ("en", "en-us", "en-gb"):
            tr_voices = set(backend.voices(lang, "train"))
            te_voices = set(backend.voices(lang, "test"))
            assert tr_voices and te_voices
            assert tr_voices.isdisjoint(te_voices)

        # Cross-locale split disjointness (P1-6): en vs en-us and en vs en-gb MUST never overlap across splits!
        en_train = set(backend.voices("en", "train"))
        en_test = set(backend.voices("en", "test"))
        us_train = set(backend.voices("en-us", "train"))
        us_test = set(backend.voices("en-us", "test"))
        gb_train = set(backend.voices("en-gb", "train"))
        gb_test = set(backend.voices("en-gb", "test"))

        assert en_train.isdisjoint(us_test)
        assert en_test.isdisjoint(us_train)
        assert en_train.isdisjoint(gb_test)
        assert en_test.isdisjoint(gb_train)
        assert (en_train | us_train | gb_train).isdisjoint(en_test | us_test | gb_test)


# ---------------------------------------------------------------------------
# 4. Cloud TTS Backends (Vertex, Gemini, Cartesia, OpenAI) + Disk Cache Hit
# ---------------------------------------------------------------------------


def test_vertex_tts_backend_transport_decode_retry_and_cache(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []
    speech_pcm = _make_formant_speech("Confirm appointment at nine thirty", sample_rate=24_000, seed=1)
    wav_bytes = encode_pcm16_wav(speech_pcm, 24_000)

    def fake_transport(
        method: str,
        url: str,
        headers: Any,
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        captured.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "payload": json.loads(body.decode("utf-8")) if body else None,
                "timeout": timeout,
            }
        )
        # First attempt simulates transient 429 to verify retry handling.
        if len(captured) == 1:
            return HttpResponse(status_code=429, body=b'{"error": "rate_limited"}')
        resp_json = json.dumps({"audioContent": base64.b64encode(wav_bytes).decode("ascii")}).encode("utf-8")
        return HttpResponse(status_code=200, body=resp_json)

    cache = TtsDiskCache(tmp_path / "cache")
    backend = VertexTtsBackend(
        access_token="ya29.fake-token",
        project_id="my-gcp-project",
        http_transport=fake_transport,
        cache=cache,
        retry_backoff_s=0.0,
    )

    pcm1, sr1 = backend.synthesize("Confirm appointment at nine thirty", "hi-IN-Neural2-A", lang="hi-IN")
    assert sr1 == 24_000
    assert pcm1.dtype == np.float32
    assert len(captured) == 2  # 1 retry after 429
    req = captured[-1]
    assert req["url"] == "https://texttospeech.googleapis.com/v1/text:synthesize"
    assert req["headers"]["Authorization"] == "Bearer ya29.fake-token"
    assert req["headers"]["x-goog-user-project"] == "my-gcp-project"
    assert req["payload"]["voice"] == {"languageCode": "hi-IN", "name": "hi-IN-Neural2-A"}
    assert req["payload"]["audioConfig"] == {"audioEncoding": "LINEAR16", "sampleRateHertz": 24_000}

    # 2nd call hits disk cache WITHOUT re-invoking HTTP transport and returns byte-identical PCM!
    pcm2, sr2 = backend.synthesize("Confirm appointment at nine thirty", "hi-IN-Neural2-A", lang="hi-IN")
    assert len(captured) == 2
    assert sr2 == sr1
    assert np.array_equal(pcm1, pcm2)


def test_vertex_tts_backend_env_bearer_token_without_disk_creds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for var in (
        "VERTEX_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_ACCESS_TOKEN",
        "GOOGLE_CLOUD_TTS_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "VERTEX_PROJECT_ID",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "CARTESIA_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    # Simulate E2B sandbox where host GOOGLE_APPLICATION_CREDENTIALS path does not exist on disk,
    # while Platform minted a short-lived VERTEX_TTS_ACCESS_TOKEN into env.
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "nonexistent-sa.json"))
    monkeypatch.setenv("VERTEX_TTS_ACCESS_TOKEN", "ya29.pre-minted-sandbox-token")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "futureagi-prod-proj")

    captured: list[dict[str, Any]] = []
    speech_pcm = _make_formant_speech("Token auth speech test", sample_rate=24_000, seed=9)
    wav_bytes = encode_pcm16_wav(speech_pcm, 24_000)

    def fake_transport(
        method: str,
        url: str,
        headers: Any,
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        _ = (method, body, timeout)
        captured.append({"url": url, "headers": dict(headers)})
        resp_json = json.dumps(
            {"audioContent": base64.b64encode(wav_bytes).decode("ascii")}
        ).encode("utf-8")
        return HttpResponse(status_code=200, body=resp_json)

    backend = VertexTtsBackend(http_transport=fake_transport, retry_backoff_s=0.0)
    assert backend.is_available() is True
    assert resolve_tts_backend("auto").name == "vertex"

    pcm, sr = backend.synthesize("Token auth speech test", "en-US-Neural2-C", lang="en-US")
    assert sr == 24_000
    assert pcm.size > 0
    assert len(captured) == 1
    assert captured[0]["headers"]["Authorization"] == "Bearer ya29.pre-minted-sandbox-token"
    assert captured[0]["headers"]["x-goog-user-project"] == "futureagi-prod-proj"


def test_gemini_tts_backend_transport_decode_and_cache(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []
    speech_pcm = _make_formant_speech("Hello from Gemini TTS", sample_rate=24_000, seed=2)
    raw_pcm16 = np.round(np.clip(speech_pcm, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()

    def fake_transport(
        method: str,
        url: str,
        headers: Any,
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        _ = (method, timeout)
        captured.append({"url": url, "headers": dict(headers), "payload": json.loads(body.decode("utf-8"))})
        resp = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "audio/L16;codec=pcm;rate=24000",
                                    "data": base64.b64encode(raw_pcm16).decode("ascii"),
                                }
                            }
                        ]
                    }
                }
            ]
        }
        return HttpResponse(status_code=200, body=json.dumps(resp).encode("utf-8"))

    backend = GeminiTtsBackend(
        api_key="gem-secret-key",
        http_transport=fake_transport,
        cache_dir=tmp_path / "cache",
    )
    pcm1, sr1 = backend.synthesize("Hello from Gemini TTS", "Kore", lang="hi-IN")
    assert sr1 == 24_000
    assert pcm1.size == speech_pcm.size
    assert len(captured) == 1
    assert "generativelanguage.googleapis.com" in captured[0]["url"]
    assert captured[0]["headers"]["x-goog-api-key"] == "gem-secret-key"
    assert captured[0]["payload"]["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert (
        captured[0]["payload"]["generationConfig"]["speechConfig"]["voiceConfig"][
            "prebuiltVoiceConfig"
        ]["voiceName"]
        == "Kore"
    )

    pcm2, sr2 = backend.synthesize("Hello from Gemini TTS", "Kore", lang="hi-IN")
    assert len(captured) == 1
    assert sr2 == sr1
    assert np.array_equal(pcm1, pcm2)


def test_cartesia_tts_backend_f32le_decode_and_cache(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []
    speech_pcm = _make_formant_speech("Cartesia sonic hindi test", sample_rate=24_000, seed=3)
    raw_f32 = speech_pcm.astype("<f4").tobytes()

    def fake_transport(
        method: str,
        url: str,
        headers: Any,
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        _ = (method, timeout)
        captured.append({"url": url, "headers": dict(headers), "payload": json.loads(body.decode("utf-8"))})
        return HttpResponse(status_code=200, body=raw_f32)

    backend = CartesiaTtsBackend(
        api_key="cartesia-secret-key",
        http_transport=fake_transport,
        cache_dir=tmp_path / "cache",
    )
    voice = backend.voices("hi-IN", "train")[0]
    pcm1, sr1 = backend.synthesize("Cartesia sonic hindi test", voice, lang="hi-IN")
    assert sr1 == 24_000
    assert pcm1.size == speech_pcm.size
    assert len(captured) == 1
    assert captured[0]["url"] == "https://api.cartesia.ai/tts/bytes"
    assert captured[0]["headers"]["X-API-Key"] == "cartesia-secret-key"
    assert captured[0]["headers"]["Cartesia-Version"] == "2025-04-16"
    assert captured[0]["payload"]["output_format"] == {
        "container": "raw",
        "encoding": "pcm_f32le",
        "sample_rate": 24_000,
    }
    assert captured[0]["payload"]["language"] == "hi"

    pcm2, sr2 = backend.synthesize("Cartesia sonic hindi test", voice, lang="hi-IN")
    assert len(captured) == 1
    assert sr2 == sr1
    assert np.array_equal(pcm1, pcm2)


def test_openai_tts_backend_pcm_decode_cache_and_missing_creds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[dict[str, Any]] = []
    speech_pcm = _make_formant_speech("OpenAI speech verification", sample_rate=24_000, seed=4)
    raw_pcm16 = np.round(np.clip(speech_pcm, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()

    def fake_transport(
        method: str,
        url: str,
        headers: Any,
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        _ = (method, timeout)
        captured.append({"url": url, "headers": dict(headers), "payload": json.loads(body.decode("utf-8"))})
        return HttpResponse(status_code=200, body=raw_pcm16)

    backend = OpenAiTtsBackend(
        api_key="sk-fake-openai",
        http_transport=fake_transport,
        cache_dir=tmp_path / "cache",
    )
    pcm1, sr1 = backend.synthesize("OpenAI speech verification", "alloy", lang="en")
    assert sr1 == 24_000
    assert pcm1.size == speech_pcm.size
    assert len(captured) == 1
    assert captured[0]["url"] == "https://api.openai.com/v1/audio/speech"
    assert captured[0]["headers"]["Authorization"] == "Bearer sk-fake-openai"
    assert captured[0]["payload"]["response_format"] == "pcm"
    assert captured[0]["payload"]["voice"] == "alloy"

    pcm2, sr2 = backend.synthesize("OpenAI speech verification", "alloy", lang="en")
    assert len(captured) == 1
    assert sr2 == sr1
    assert np.array_equal(pcm1, pcm2)

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    unconfigured = OpenAiTtsBackend(http_transport=fake_transport)
    assert unconfigured.is_available() is False
    with pytest.raises(TtsUnavailableError):
        unconfigured.synthesize("hi", "alloy")


# ---------------------------------------------------------------------------
# 5. Offline Kokoro ONNX Lexicon G2P & Pinned SHA-256 Fetch Tests
# ---------------------------------------------------------------------------


def test_kokoro_lexicon_oov_and_sha256_fetch(tmp_path: Path) -> None:
    backend = KokoroOnnxBackend(cache_dir=tmp_path / "missing_kokoro")
    assert backend.is_available() is False

    gold = {"hello": "həlˈoʊ", "world": {"DEFAULT": "wˈɜːld"}}
    silver = {"appointment": "əpˈɔɪntmənt"}
    assert lexicon_g2p("Hello, world appointment!", gold_lexicon=gold, silver_lexicon=silver) == (
        "həlˈoʊ , wˈɜːld əpˈɔɪntmənt !"
    )

    with pytest.raises(OutOfLexiconError) as exc_info:
        lexicon_g2p("Hello xylophonist", gold_lexicon=gold, silver_lexicon=silver)
    assert exc_info.value.words == ("xylophonist",)

    # fetch_kokoro_models enforces pinned SHA-256 verification
    good_payload = b'{"hello": "h"}'
    good_sha = hashlib.sha256(good_payload).hexdigest()
    manifest = (
        KokoroAssetSpec(filename="us_gold.json", url="https://example.invalid/us_gold.json", sha256=good_sha),
    )
    fetched = fetch_kokoro_models(
        tmp_path / "fetch_ok",
        manifest=manifest,
        downloader=lambda _u: good_payload,
    )
    assert fetched["us_gold.json"].read_bytes() == good_payload

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        fetch_kokoro_models(
            tmp_path / "fetch_bad",
            manifest=manifest,
            downloader=lambda _u: b"tampered-bytes",
        )
    assert not (tmp_path / "fetch_bad" / "kokoro" / "us_gold.json").exists()


# ---------------------------------------------------------------------------
# 6. Acoustic Quality Gates & WAV Encoding Tests (acoustic.py)
# ---------------------------------------------------------------------------


def test_acoustic_quality_gates_reject_degenerate_and_pass_formant_speech() -> None:
    sr = 16_000
    n = sr * 2  # 2.0 seconds
    t = np.arange(n, dtype=np.float32) / float(sr)
    policy = RenderPolicy(audio_sample_rate=sr)

    # 1. Realistic formant-modulated speech passes!
    good_speech = _make_formant_speech("Please confirm your appointment at nine thirty", sample_rate=24_000, seed=10)
    processed, gate = process_speech_audio(
        good_speech,
        src_sr=24_000,
        profile="clean",
        seed=10,
        phoneme_estimate=estimate_phoneme_count("Please confirm your appointment at nine thirty"),
    )
    assert gate.passed is True, f"expected pass, got {gate}"
    assert processed.sample_rate == 16_000
    assert processed.wav_bytes[:4] == b"RIFF"
    decoded, dec_sr, _frames = parse_wav_mono_float32(processed.wav_bytes)
    assert dec_sr == 16_000
    assert float(np.max(np.abs(decoded))) < 0.99

    # 2. Silent audio rejected
    silent = np.zeros(n, dtype=np.float32)
    res_silent = check_audio_quality(silent, sr, phoneme_estimate=25, policy=policy)
    assert res_silent.passed is False
    assert res_silent.reason == "audio_silent"

    # 3. Clipped audio rejected (peak >= 0.99)
    clipped = np.clip(good_speech * 4.0, -1.0, 1.0)
    _p_clip, res_clip = process_speech_audio(
        clipped,
        src_sr=24_000,
        profile="clean",
        seed=10,
        phoneme_estimate=30,
    )
    assert res_clip.passed is False
    assert res_clip.reason == "audio_clipped"

    # 4. Pure sine wave / beep rejected!
    pure_sine = (0.35 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
    res_sine = check_audio_quality(pure_sine, sr, phoneme_estimate=25, policy=policy)
    assert res_sine.passed is False
    assert res_sine.reason == "degenerate_tonal_audio"

    # 5. Flat DC rejected!
    flat_dc = np.full(n, 0.25, dtype=np.float32)
    res_dc = check_audio_quality(flat_dc, sr, phoneme_estimate=25, policy=policy)
    assert res_dc.passed is False
    assert res_dc.reason == "degenerate_dc_audio"

    # 6. Flat white noise rejected!
    rng = np.random.default_rng(123)
    white_noise = (0.15 * rng.standard_normal(n)).astype(np.float32)
    res_noise = check_audio_quality(white_noise, sr, phoneme_estimate=25, policy=policy)
    assert res_noise.passed is False
    assert res_noise.reason == "degenerate_noise_audio"

    # 7. Speech rate bounds rejected
    res_fast = check_audio_quality(
        _make_formant_speech("short", sample_rate=sr, seed=1),
        sr,
        phoneme_estimate=500,
        policy=policy,
    )
    assert res_fast.passed is False
    assert res_fast.reason == "speech_rate_too_fast"

    # 8. telephony_8k emits 8 kHz WAV
    tel_proc, tel_gate = process_speech_audio(
        good_speech,
        src_sr=24_000,
        profile="telephony_8k",
        seed=22,
        phoneme_estimate=estimate_phoneme_count("Please confirm your appointment at nine thirty"),
    )
    assert tel_gate.passed is True, f"expected pass for telephony_8k, got {tel_gate}"
    assert tel_proc.sample_rate == 8_000
    assert any(st["stage"] == "telephony_codec" for st in tel_proc.stanza["stages"])


# ---------------------------------------------------------------------------
# 7. Full Speech Factory E2E: Build -> Verify -> Grade -> Evaluation-Only -> Determinism
# ---------------------------------------------------------------------------


def test_speech_factory_oov_rejection_sampling_and_babble_mixing() -> None:
    class _FlakyOovBackend(_DeterministicFakeCloudBackend):
        def __init__(self) -> None:
            super().__init__(is_cloud=False, backend_name="kokoro_onnx")
            self._seen: dict[int, int] = {}

        def synthesize(
            self,
            text: str,
            voice: str,
            *,
            lang: str = "en",
            seed: int = 0,
        ) -> tuple[np.ndarray, int]:
            # Reject even seeds on first attempt to verify deterministic retry & QualityStats!
            if seed % 2 == 0 and self._seen.get(seed, 0) == 0:
                self._seen[seed] = 1
                raise OutOfLexiconError(["oov_token"])
            return super().synthesize(text, voice, lang=lang, seed=seed)

    spec = SynthSpec(
        modality="speech_asr",
        domain="clinic_intake",
        count=8,
        seed=31,
        perturb_profile="office",
        tts_backend="kokoro_onnx",
    )
    rows, stats = generate_speech_rows(spec, tts_backend=_FlakyOovBackend(), max_retries=3)
    assert len(rows) == 8
    assert stats.accepted == 8
    assert stats.skipped == 0
    # Office profile mixes split-isolated peer babble clips on multi-task splits
    train_stanzas = [
        json.loads(r.metadata_json)["acoustic_stanza"] for r in rows if r.split == "train"
    ]
    assert any(
        any(stage["stage"] == "mix_babble" for stage in st["stages"])
        for st in train_stanzas
    )


def test_build_speech_corpus_e2e_verify_grade_eval_only_and_determinism(tmp_path: Path) -> None:
    spec = SynthSpec(
        modality="speech_asr",
        domain="banking_ivr",
        count=10,
        seed=2026,
        perturb_profile="clean",
        tts_backend="vertex",
    )

    out_a = tmp_path / "run_a"
    out_b = tmp_path / "run_b"
    cache_dir = tmp_path / "tts_cache"

    backend_a = _DeterministicFakeCloudBackend(is_cloud=True, backend_name="vertex")
    backend_b = _DeterministicFakeCloudBackend(is_cloud=True, backend_name="vertex")

    sealed_a = build_speech_corpus(spec, out_a, tts_backend=backend_a, cache_dir=cache_dir)
    sealed_b = build_speech_corpus(spec, out_b, tts_backend=backend_b, cache_dir=cache_dir)

    # 2nd run reused disk cache completely (0 backend calls!)
    assert backend_a.calls == 10
    assert backend_b.calls == 0

    # Byte-identical determinism across 2 independent runs!
    assert sealed_a.document.snapshot == sealed_b.document.snapshot
    assert sealed_a.suite.digest == sealed_b.suite.digest
    assert [s.sha256 for s in sealed_a.document.shards] == [
        s.sha256 for s in sealed_b.document.shards
    ]
    assert sealed_a.blind_handles == sealed_b.blind_handles

    # Cloud TTS enforces evaluation_only=True by default!
    assert sealed_a.evaluation_only is True
    suite, doc, blind = load_corpus_suite(out_a / "suite", verify_hosted_license=True)
    assert suite.corpus.evaluation_only is True
    assert suite.corpus.license.spdx == SYNTHETIC_LICENSE_SPDX
    assert suite.corpus.verifier_id == "asr_error_rate.v1"
    assert doc.snapshot == sealed_a.document.snapshot
    assert len(blind) >= 1

    # Held-out test voices & templates are strictly disjoint from train in corpus groups!
    train_voices = {g.labels.get("voice_id") for g in doc.groups if g.split == "train"}
    test_voices = {g.labels.get("voice_id") for g in doc.groups if g.split == "test"}
    train_tmpls = {g.labels.get("template_family") for g in doc.groups if g.split == "train"}
    test_tmpls = {g.labels.get("template_family") for g in doc.groups if g.split == "test"}
    assert train_voices and test_voices and train_voices.isdisjoint(test_voices)
    assert train_tmpls and test_tmpls and train_tmpls.isdisjoint(test_tmpls)

    # CLI `corpora verify --bundle <out> --hosted` passes cleanly with exit code 0!
    assert corpora_cli_main(["verify", "--bundle", str(out_a), "--hosted"]) == 0

    # End-to-end serving and asr_error_rate.v1 grading via CorpusReleases!
    releases = CorpusReleases(
        [(out_a / "environment", out_a / "suite")],
        access=CorpusAccess(root=out_a),
        verify_hosted_license=True,
    )
    try:
        ep = releases.open_episode(suite.name, split="train", index=0, task=None)
        parts = from_wire(ep.blocks)
        assert isinstance(parts[0], Media) and parts[0].kind == "audio"
        assert parts[0].sample_rate == 16_000
        assert isinstance(parts[1], str) and "Transcribe" in parts[1]

        # Wrong prediction scores < 1.0 and fails
        ep.set_answer("completely unrelated transcript")
        dec_wrong = releases.grade(ep)
        assert dec_wrong.status == Status.FAILED
        assert dec_wrong.score is not None and 0.0 <= dec_wrong.score < 0.8

        # Exact reference transcript passes with score 1.0 via asr_error_rate.v1
        rows_check, _ = generate_speech_rows(spec, tts_backend=backend_b, cache_dir=cache_dir)
        refs_by_key = {r.row_key: json.loads(r.reference_json) for r in rows_check}
        # Inspect non-leaking metadata facets on generated rows (written_form MUST NOT appear!)
        sample_meta = json.loads(rows_check[0].metadata_json)
        assert "written_form" not in sample_meta
        assert "acoustic_stanza" in sample_meta
        assert sample_meta["domain"] == "banking_ivr"
        assert sample_meta["acoustic_profile"] == "clean"
        assert sample_meta["tts_backend"] == "vertex"
        assert "voice" in sample_meta
        assert "template_id" in sample_meta

        ep2 = releases.open_episode(suite.name, split="train", index=0, task=None)
        exact_ref = refs_by_key[ep2.door.task.row_key]  # type: ignore[union-attr]
        ep2.set_answer(exact_ref)
        dec_exact = releases.grade(ep2)
        assert dec_exact.status == Status.PASSED
        assert dec_exact.score == 1.0
    finally:
        releases.close()


def test_build_speech_corpus_eval_only_opt_in_telephony_8k_and_hinglish(tmp_path: Path) -> None:
    # 1. Explicit allow_training_with_cloud_tts=True permits evaluation_only=False
    spec_opt_in = SynthSpec(
        modality="speech_asr",
        domain="logistics",
        count=6,
        seed=77,
        perturb_profile="telephony_8k",
        tts_backend="cartesia",
        allow_training_with_cloud_tts=True,
    )
    out_tel = tmp_path / "tel_8k"
    sealed_tel = build_speech_corpus(
        spec_opt_in,
        out_tel,
        tts_backend=_DeterministicFakeCloudBackend(is_cloud=True, backend_name="cartesia"),
    )
    assert sealed_tel.evaluation_only is False
    assert sealed_tel.document.render.audio_sample_rate == 8_000
    assert corpora_cli_main(["verify", "--bundle", str(out_tel), "--hosted"]) == 0

    # 2. Local offline backend (is_cloud=False) permits evaluation_only=False by default
    spec_hinglish = SynthSpec(
        modality="speech_asr",
        domain="hinglish_support",
        count=8,
        seed=88,
        languages=["hi-IN"],
        perturb_profile="call_center",
        tts_backend="kokoro_onnx",
    )
    out_hi = tmp_path / "hinglish"
    sealed_hi = build_speech_corpus(
        spec_hinglish,
        out_hi,
        tts_backend=_DeterministicFakeCloudBackend(is_cloud=False, backend_name="kokoro_onnx"),
    )
    assert sealed_hi.evaluation_only is False
    assert corpora_cli_main(["verify", "--bundle", str(out_hi), "--hosted"]) == 0


# ---------------------------------------------------------------------------
# 8. Gate G1 Security, Leak, Partition, Cache, Acoustic, and Normalizer Guards
# ---------------------------------------------------------------------------


def test_sealed_sqlite_tasks_table_contains_zero_written_form_leaks(tmp_path: Path) -> None:
    """P1-2: Sealed speech SQLite tasks table must contain ZERO written_form keys or values."""
    spec = SynthSpec(
        modality="speech_asr",
        domain="clinic_intake",
        count=10,
        seed=901,
        perturb_profile="clean",
        tts_backend="vertex",
    )
    out_dir = tmp_path / "sealed_no_leak"
    backend = _DeterministicFakeCloudBackend(is_cloud=True, backend_name="vertex")
    build_speech_corpus(spec, out_dir, tts_backend=backend)

    # Collect actual written_form strings so we verify neither the key nor any written_form value leaks!
    written_forms: set[str] = set()
    for i in range(spec.count):
        for sp in ("train", "test"):
            written_forms.add(generate_speech_script(spec, split=sp, seed=spec.task_seed(i)).written_form)

    rows, _ = generate_speech_rows(spec, tts_backend=backend)
    for row in rows:
        meta = json.loads(row.metadata_json)
        assert "written_form" not in meta
        assert "domain" in meta and "template_id" in meta and "voice" in meta

    shard_files = list((out_dir / "shards").glob("*.sqlite*"))
    assert shard_files, "expected sealed SQLite shard files"

    total_tasks = 0
    for idx, shard_path in enumerate(shard_files):
        if shard_path.name.endswith(".gz"):
            db_path = tmp_path / f"unpacked_shard_{idx}.sqlite"
            db_path.write_bytes(gzip.decompress(shard_path.read_bytes()))
        else:
            db_path = shard_path
        conn = sqlite3.connect(str(db_path))
        try:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()]
            assert "written_form" not in cols
            task_rows = conn.execute("SELECT * FROM tasks").fetchall()
            total_tasks += len(task_rows)
            for row_tuple in task_rows:
                row_text = " ".join(str(val) for val in row_tuple if val is not None)
                assert "written_form" not in row_text
                for wf in written_forms:
                    assert wf not in row_text
                for col_name, col_val in zip(cols, row_tuple):
                    if "meta" in col_name.lower() and isinstance(col_val, str) and col_val.strip().startswith("{"):
                        parsed_meta = json.loads(col_val)
                        assert "written_form" not in parsed_meta
        finally:
            conn.close()
    assert total_tasks == 10


def test_direct_elevenlabs_backend_and_spec_backend_mismatch_refused(tmp_path: Path) -> None:
    """P1-3 & P1-4: Direct ElevenLabs backend and spec/backend mismatches must fail loud."""
    spec_auto = SynthSpec(
        modality="speech_asr",
        domain="clinic_intake",
        count=4,
        seed=11,
        tts_backend="auto",
    )
    for bad_name in ("elevenlabs", "ElevenLabs", "eleven_labs", "11labs"):
        bad_backend = _DeterministicFakeCloudBackend(is_cloud=True, backend_name=bad_name)
        with pytest.raises(ValueError, match=ELEVENLABS_REFUSAL_MESSAGE):
            generate_speech_rows(spec_auto, tts_backend=bad_backend)
        with pytest.raises(ValueError, match=ELEVENLABS_REFUSAL_MESSAGE):
            build_speech_corpus(spec_auto, tmp_path / f"el_{bad_name}", tts_backend=bad_backend)

    # Cloud backend passed under kokoro_onnx spec MUST raise ValueError!
    spec_kokoro = SynthSpec(
        modality="speech_asr",
        domain="clinic_intake",
        count=4,
        seed=12,
        tts_backend="kokoro_onnx",
    )
    cloud_backend = _DeterministicFakeCloudBackend(is_cloud=True, backend_name="vertex")
    with pytest.raises(ValueError, match="TTS backend mismatch"):
        generate_speech_rows(spec_kokoro, tts_backend=cloud_backend)
    with pytest.raises(ValueError, match="TTS backend mismatch"):
        build_speech_corpus(spec_kokoro, tmp_path / "mismatch", tts_backend=cloud_backend)

    # Caller proofs MUST NOT overwrite sealed authoritative keys (evaluation_only, tts_backend, spec_digest).
    spec_cloud = SynthSpec(
        modality="speech_asr",
        domain="clinic_intake",
        count=4,
        seed=13,
        tts_backend="vertex",
        allow_training_with_cloud_tts=False,
    )
    out_proofs = tmp_path / "proofs_sealed"
    sealed = build_speech_corpus(
        spec_cloud,
        out_proofs,
        tts_backend=cloud_backend,
        proofs={
            "evaluation_only": False,
            "tts_backend": "kokoro_onnx",
            "tts_is_cloud": False,
            "spec_digest": "spoofed_digest",
            "custom_note": "preserved",
        },
    )
    assert sealed.evaluation_only is True
    proofs_json = json.loads((out_proofs / "suite" / "proofs.json").read_text(encoding="utf-8"))
    assert proofs_json["evaluation_only"] is True
    assert proofs_json["tts_backend"] == "vertex"
    assert proofs_json["tts_is_cloud"] is True
    assert proofs_json["spec_digest"] == spec_cloud.spec_digest
    assert proofs_json["custom_note"] == "preserved"


def test_kokoro_lexicon_g2p_rejects_non_ascii_devanagari_accented_overlength_and_tampered_assets(
    tmp_path: Path,
) -> None:
    """P1-5: lexicon_g2p rejects non-ASCII/Devanagari/accented/symbols and >510-token inputs; SHA-256 verified on load."""
    gold = {"hello": "həlˈoʊ", "world": "wˈɜːld", "balance": "bˈæləns", "confirm": "kənfˈɜːm"}

    # Devanagari mixed with English and Devanagari-only
    with pytest.raises(OutOfLexiconError):
        lexicon_g2p("मेरा balance confirm कर दीजिए।", gold_lexicon=gold)
    with pytest.raises(OutOfLexiconError):
        lexicon_g2p("मेरा", gold_lexicon=gold)

    # Accented / Hinglish code-switched tokens
    with pytest.raises(OutOfLexiconError):
        lexicon_g2p("hello transfèr world", gold_lexicon=gold)
    with pytest.raises(OutOfLexiconError):
        lexicon_g2p("hello sekurité", gold_lexicon=gold)
    with pytest.raises(OutOfLexiconError):
        lexicon_g2p("café", gold_lexicon=gold)

    # CJK and unnormalized symbols/digits
    with pytest.raises(OutOfLexiconError):
        lexicon_g2p("hello 你好", gold_lexicon=gold)
    with pytest.raises(OutOfLexiconError):
        lexicon_g2p("hello $5", gold_lexicon=gold)

    # Sequence exceeding Kokoro's 510-token limit raises OutOfLexiconError instead of truncating
    long_text = " ".join(["hello"] * 120)  # 120 * 7 chars > 510 Kokoro tokens
    with pytest.raises(OutOfLexiconError, match="sequence_too_long"):
        lexicon_g2p(long_text, gold_lexicon=gold)
    with pytest.raises(OutOfLexiconError, match="sequence_too_long"):
        encode_kokoro_tokens("a" * 511)
    assert encode_kokoro_tokens("a" * 510).shape == (1, 512)

    # Kokoro asset SHA-256 verification on load (not just at fetch time)
    good_payload = json.dumps(gold).encode("utf-8")
    good_sha = hashlib.sha256(good_payload).hexdigest()
    manifest = (
        KokoroAssetSpec(
            filename="us_gold.json",
            url="https://example.invalid/us_gold.json",
            sha256=good_sha,
        ),
    )
    kokoro_dir = tmp_path / "kokoro_verify"
    fetched = fetch_kokoro_models(kokoro_dir, manifest=manifest, downloader=lambda _u: good_payload)

    backend_ok = KokoroOnnxBackend(cache_dir=kokoro_dir, manifest=manifest)
    loaded_gold, _loaded_silver = backend_ok._load_lexicon("en-US")
    assert loaded_gold == gold

    # Tamper with cached file on disk -> load MUST fail loud with ValueError!
    fetched["us_gold.json"].write_bytes(b'{"hello": "tampered"}')
    backend_tampered = KokoroOnnxBackend(cache_dir=kokoro_dir, manifest=manifest)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        backend_tampered._load_lexicon("en-US")


def test_tts_disk_cache_differentiates_model_sample_rate_and_speed(tmp_path: Path) -> None:
    """P2: TtsDiskCache keys include model, sample_rate, and speed."""
    k_base = TtsDiskCache.cache_key(
        "gemini", "Kore", "en", "hello", model="gemini-2.5-flash-preview-tts", sample_rate=24_000, speed=1.0
    )
    k_model = TtsDiskCache.cache_key(
        "gemini", "Kore", "en", "hello", model="gemini-2.5-pro-preview-tts", sample_rate=24_000, speed=1.0
    )
    k_sr = TtsDiskCache.cache_key(
        "gemini", "Kore", "en", "hello", model="gemini-2.5-flash-preview-tts", sample_rate=16_000, speed=1.0
    )
    k_speed = TtsDiskCache.cache_key(
        "gemini", "Kore", "en", "hello", model="gemini-2.5-flash-preview-tts", sample_rate=24_000, speed=1.15
    )
    assert len({k_base, k_model, k_sr, k_speed}) == 4

    # End-to-end cache isolation with GeminiTtsBackend across different model names
    cache = TtsDiskCache(tmp_path / "model_cache")
    calls: list[str] = []
    speech_pcm = _make_formant_speech("Cache key model check", sample_rate=24_000, seed=5)
    raw_pcm16 = np.round(np.clip(speech_pcm, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()

    def fake_transport(_m: str, url: str, _h: Any, _b: bytes | None, _t: float) -> HttpResponse:
        calls.append(url)
        resp = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "audio/L16;codec=pcm;rate=24000",
                                    "data": base64.b64encode(raw_pcm16).decode("ascii"),
                                }
                            }
                        ]
                    }
                }
            ]
        }
        return HttpResponse(status_code=200, body=json.dumps(resp).encode("utf-8"))

    b1 = GeminiTtsBackend(api_key="k", model="gemini-model-a", http_transport=fake_transport, cache=cache)
    b2 = GeminiTtsBackend(api_key="k", model="gemini-model-b", http_transport=fake_transport, cache=cache)
    b1.synthesize("Cache key model check", "Kore", lang="en")
    b1.synthesize("Cache key model check", "Kore", lang="en")  # cache hit
    b2.synthesize("Cache key model check", "Kore", lang="en")  # MUST miss (different model)
    assert len(calls) == 2

    # End-to-end cache isolation with VertexTtsBackend across different sample rates
    v_calls: list[int] = []

    def fake_vertex_transport(_m: str, _u: str, _h: Any, body: bytes | None, _t: float) -> HttpResponse:
        payload = json.loads((body or b"{}").decode("utf-8"))
        sr = int(payload["audioConfig"]["sampleRateHertz"])
        v_calls.append(sr)
        pcm = _make_formant_speech("Sample rate cache test", sample_rate=sr, seed=6)
        wav = encode_pcm16_wav(pcm, sr)
        return HttpResponse(
            status_code=200,
            body=json.dumps({"audioContent": base64.b64encode(wav).decode("ascii")}).encode("utf-8"),
        )

    v24 = VertexTtsBackend(access_token="t", sample_rate=24_000, http_transport=fake_vertex_transport, cache=cache)
    v16 = VertexTtsBackend(access_token="t", sample_rate=16_000, http_transport=fake_vertex_transport, cache=cache)
    _p24, sr24 = v24.synthesize("Sample rate cache test", "en-US-Neural2-C", lang="en-US")
    _p16, sr16 = v16.synthesize("Sample rate cache test", "en-US-Neural2-C", lang="en-US")
    assert sr24 == 24_000
    assert sr16 == 16_000
    assert v_calls == [24_000, 16_000]


def test_acoustic_pre_limiter_clipping_rejected_even_when_rescaled() -> None:
    """P2: Pre-limiter clipping inside reverb/noise stages is detected and rejected."""
    speech = _make_formant_speech("Please confirm your appointment at nine thirty", sample_rate=24_000, seed=10)
    phonemes = estimate_phoneme_count("Please confirm your appointment at nine thirty")

    # Overdriven reverb + loud target_dbfs clips internally even though final output peak is rescaled to 0.95
    proc_rev, gate_rev = process_speech_audio(
        speech,
        src_sr=24_000,
        profile="office",
        seed=10,
        overrides={"target_dbfs": -3.0, "reverb_decay": 0.7, "reverb_taps": 4},
        phoneme_estimate=phonemes,
    )
    assert float(np.max(np.abs(proc_rev.pcm))) <= 0.951
    assert gate_rev.passed is False
    assert gate_rev.reason == "audio_clipped"
    assert gate_rev.metrics["clipped_fraction"] > 0.001

    # Overdriven noise mixer hard-clips internally before final 0.95 rescale
    _proc_noise, gate_noise = process_speech_audio(
        speech,
        src_sr=24_000,
        profile="office",
        seed=10,
        overrides={"target_dbfs": -4.0, "noise_color": "pink", "noise_snr_db": 0.0},
        phoneme_estimate=phonemes,
    )
    assert gate_noise.passed is False
    assert gate_noise.reason == "audio_clipped"


def test_normalizer_edge_cases_negative_currency_2400_trillion_and_invalid_dates() -> None:
    """P2: Negative currencies, 24:00, >=1 trillion, and invalid calendar dates normalize cleanly."""
    # Negative currencies
    assert normalize_utterance("$-3").spoken_form == "minus three dollars"
    assert normalize_utterance("-$3").spoken_form == "minus three dollars"
    assert normalize_utterance("$-3.50").spoken_form == "minus three dollars and fifty cents"
    assert normalize_utterance("-$0.25").spoken_form == "minus twenty five cents"
    assert normalize_utterance("-₹500").spoken_form == "minus five hundred rupees"
    assert normalize_utterance("Rs. -500").spoken_form == "minus five hundred rupees"
    assert normalize_utterance("-Rs. 1,250.50").spoken_form == "minus one thousand two hundred fifty rupees and fifty paise"

    # 24:00 midnight
    assert normalize_utterance("Closes at 24:00").spoken_form == "Closes at twenty four hundred"

    # Large numbers >= 1 trillion and thousands with commas
    assert normalize_utterance("1,000").spoken_form == "one thousand"
    assert normalize_utterance("1,000,000,000").spoken_form == "one billion"
    assert normalize_utterance("1,000,000,000,000").spoken_form == "one trillion"
    assert (
        normalize_utterance("$2,500,000,000,000").spoken_form
        == "two trillion five hundred billion dollars"
    )

    # Invalid calendar dates must NOT fabricate non-existent dates or leave raw slashes/hyphens
    s_31_02 = normalize_utterance("31/02").spoken_form
    assert "February" not in s_31_02 and "/" not in s_31_02
    assert s_31_02 == "thirty one slash zero two"

    s_31_02_yr = normalize_utterance("31/02/2026").spoken_form
    assert "February" not in s_31_02_yr and "/" not in s_31_02_yr

    s_iso_bad = normalize_utterance("2026-02-31").spoken_form
    assert "February" not in s_iso_bad and "-" not in s_iso_bad

    s_non_leap = normalize_utterance("29/02/2025").spoken_form
    assert "February" not in s_non_leap and "/" not in s_non_leap

    # Valid leap year date still normalizes cleanly
    assert (
        normalize_utterance("29/02/2024").spoken_form
        == "February twenty ninth twenty twenty four"
    )
