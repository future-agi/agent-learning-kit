"""Fast deterministic unit tests for local audio-model voice Hybrid evals."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from typing import Any

import pytest

from fi.evals.local.voice import _models, speaker
from fi.evals.local.voice.hybrid import (
    VOICE_HYBRID_EVALS,
    MeanOpinionScoreEval,
    PronunciationAccuracyEval,
    SpeakerSimilarityEval,
    STTConfidenceScoreEval,
)


def _write_pcm_wav(path: Path, samples: list[float], sample_rate: int = 16000) -> Path:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        packed = b"".join(
            struct.pack("<h", max(-32768, min(32767, int(s * 32767)))) for s in samples
        )
        wf.writeframes(packed)
    return path


def test_lazy_model_cache_reuses_instance_and_clear_resets(monkeypatch) -> None:
    _models.clear_model_cache()
    calls = {"n": 0}

    class _FakeWhisper:
        @staticmethod
        def load_model(size: str) -> dict[str, Any]:
            calls["n"] += 1
            return {"size": size, "call": calls["n"]}

    monkeypatch.setattr(_models.importlib, "import_module", lambda name: _FakeWhisper)
    first = _models.get_whisper_model("base")
    second = _models.get_whisper_model("base")
    assert first is second
    assert calls["n"] == 1

    _models.clear_model_cache()
    third = _models.get_whisper_model("base")
    assert third is not first
    assert calls["n"] == 2
    _models.clear_model_cache()


def test_stt_confidence_score_eval_with_segments_words_and_mock_whisper(
    tmp_path: Path,
) -> None:
    # 1. Whisper-style segments with avg_logprob
    eval_inst = STTConfidenceScoreEval()
    batch = eval_inst.evaluate(
        [
            {
                "segments": [
                    {"text": "hello world", "avg_logprob": math.log(0.9), "tokens": [1, 2]},
                    {"text": "good day", "avg_logprob": math.log(0.7), "tokens": [3, 4]},
                ]
            }
        ]
    )
    assert len(batch.eval_results) == 1
    assert batch.eval_results[0].output == pytest.approx(0.8, abs=1e-4)

    # 2. Deepgram-style word confidences
    dg_batch = eval_inst.evaluate(
        [
            {
                "words": [
                    {"word": "refund", "confidence": 0.95},
                    {"word": "policy", "confidence": 0.55},
                ]
            }
        ]
    )
    assert dg_batch.eval_results[0].output == pytest.approx(0.75, abs=1e-4)
    assert "1 below 0.70" in (dg_batch.eval_results[0].reason or "")

    # 3. Mocked Whisper model on a real PCM WAV file
    wav = _write_pcm_wav(tmp_path / "sample.wav", [0.1, -0.1, 0.2, -0.2])

    class _MockWhisper:
        def transcribe(self, path: str) -> dict[str, Any]:
            assert path == str(wav)
            return {
                "segments": [
                    {"text": "confirmed", "avg_logprob": math.log(0.85), "tokens": [1]}
                ]
            }

    mock_eval = STTConfidenceScoreEval(config={"whisper_model": _MockWhisper()})
    res = mock_eval.evaluate([{"audio_path": str(wav)}]).eval_results[0]
    assert res.output == pytest.approx(0.85, abs=1e-4)


def test_pronunciation_accuracy_eval_phoneme_alignment_and_mock_whisper(
    tmp_path: Path,
) -> None:
    eval_inst = PronunciationAccuracyEval()
    exact = eval_inst.evaluate(
        [{"reference_text": "shipping status", "hypothesis_text": "shipping status"}]
    ).eval_results[0]
    assert exact.output == 1.0

    mismatched = eval_inst.evaluate(
        [
            {
                "reference_phonemes": ["SH", "IH", "P", "IH", "NG"],
                "hypothesis_phonemes": ["S", "IH", "P", "IH", "NG"],
            }
        ]
    ).eval_results[0]
    assert mismatched.output == pytest.approx(0.8, abs=1e-4)

    wav = _write_pcm_wav(tmp_path / "speech.wav", [0.0, 0.25, -0.25, 0.0])

    class _MockWhisper:
        def transcribe(self, path: str) -> dict[str, Any]:
            assert path == str(wav)
            return {"text": "check balance"}

    whisper_eval = PronunciationAccuracyEval(config={"whisper_model": _MockWhisper()})
    res = whisper_eval.evaluate(
        [{"reference_text": "check balance", "audio_path": str(wav)}]
    ).eval_results[0]
    assert res.output == 1.0


def test_mean_opinion_score_eval_with_mock_nisqa_onnx_session(tmp_path: Path) -> None:
    wav = _write_pcm_wav(tmp_path / "mos.wav", [0.1, 0.2, -0.1, -0.2])

    class _Input:
        name = "audio"

    class _FakeSession:
        def get_inputs(self) -> list[_Input]:
            return [_Input()]

        def run(self, _outputs: Any, feed: dict[str, Any]) -> list[list[float]]:
            assert "audio" in feed
            assert len(feed["audio"][0]) == 4
            return [[4.0]]

    norm_eval = MeanOpinionScoreEval(config={"nisqa_session": _FakeSession()})
    norm_res = norm_eval.evaluate([{"audio_path": str(wav)}]).eval_results[0]
    assert norm_res.output == pytest.approx(0.75, abs=1e-4)
    assert "4.00/5.00" in (norm_res.reason or "")

    raw_eval = MeanOpinionScoreEval(
        config={"nisqa_session": _FakeSession(), "normalize": False}
    )
    raw_res = raw_eval.evaluate([{"audio_path": str(wav)}]).eval_results[0]
    assert raw_res.output == pytest.approx(4.0, abs=1e-4)


def test_speaker_similarity_eval_embeddings_and_mock_ecapa_encoder(
    tmp_path: Path,
) -> None:
    eval_inst = SpeakerSimilarityEval()
    same = eval_inst.evaluate(
        [{"reference_embedding": [1.0, 0.0], "candidate_embedding": [2.0, 0.0]}]
    ).eval_results[0]
    assert same.output == pytest.approx(1.0, abs=1e-4)

    ortho = eval_inst.evaluate(
        [{"reference_embedding": [1.0, 0.0], "candidate_embedding": [0.0, 1.0]}]
    ).eval_results[0]
    assert ortho.output == pytest.approx(0.5, abs=1e-4)

    opposite = eval_inst.evaluate(
        [{"reference_embedding": [1.0, 0.0], "candidate_embedding": [-1.0, 0.0]}]
    ).eval_results[0]
    assert opposite.output == pytest.approx(0.0, abs=1e-4)

    wav_a = _write_pcm_wav(tmp_path / "a.wav", [0.5, 0.5, 0.5, 0.5])
    wav_b = _write_pcm_wav(tmp_path / "b.wav", [0.25, 0.25, 0.25, 0.25])

    class _FakeEncoder:
        def encode_batch(self, batch: list[list[float]]) -> list[list[float]]:
            mean_amp = sum(abs(x) for x in batch[0]) / len(batch[0])
            return [[mean_amp, 1.0]]

    enc_eval = SpeakerSimilarityEval(config={"encoder": _FakeEncoder()})
    enc_res = enc_eval.evaluate(
        [{"reference_audio": str(wav_a), "candidate_audio": str(wav_b)}]
    ).eval_results[0]
    assert enc_res.output is not None and enc_res.output > 0.95


def _tone(sample_rate: int, *frequencies: float, seconds: float = 0.5) -> list[float]:
    return [
        sum(0.4 * math.sin(2 * math.pi * hz * n / sample_rate) for hz in frequencies)
        for n in range(int(sample_rate * seconds))
    ]


@pytest.mark.parametrize("sample_rate", [8000, 16000, 22050, 44100, 48000])
def test_wav_audio_is_loaded_at_the_requested_rate(tmp_path: Path, sample_rate: int) -> None:
    wav = _write_pcm_wav(tmp_path / "tone.wav", _tone(sample_rate, 1000), sample_rate)

    samples, rate = _models.load_audio_waveform(wav, sample_rate=16000)

    assert rate == 16000
    assert samples == pytest.approx(_tone(16000, 1000), abs=1e-3)


def test_downsampling_removes_frequencies_the_new_rate_cannot_hold(tmp_path: Path) -> None:
    wav = _write_pcm_wav(tmp_path / "tones.wav", _tone(48000, 1000, 12000), 48000)
    samples, _ = _models.load_audio_waveform(wav, sample_rate=16000)
    assert samples == pytest.approx(_tone(16000, 1000), abs=1e-3)


@pytest.mark.parametrize("torch_installed", [True, False])
def test_speaker_encoder_gets_one_float32_waveform_at_16_khz(
    tmp_path: Path, monkeypatch, torch_installed: bool
) -> None:
    wav_a = _write_pcm_wav(tmp_path / "a.wav", _tone(8000, 300), 8000)
    wav_b = _write_pcm_wav(tmp_path / "b.wav", _tone(44100, 300), 44100)

    class _Tensor:
        def __init__(self, array: Any) -> None:
            self.array, self.shape, self.dtype = array, array.shape, array.dtype

    class _Torch:
        from_numpy = _Tensor

    def import_module(name: str) -> Any:
        assert name == "torch"
        if not torch_installed:
            raise ImportError(name)
        return _Torch

    monkeypatch.setattr(speaker.importlib, "import_module", import_module)
    batches: list[Any] = []

    class _Encoder:
        def encode_batch(self, wavs: Any) -> list[list[float]]:
            batches.append(wavs)
            return [[1.0, float(len(wavs.shape))]]

    result = SpeakerSimilarityEval(config={"encoder": _Encoder()}).evaluate(
        [{"reference_audio": str(wav_a), "candidate_audio": str(wav_b)}]
    ).eval_results[0]

    assert result.output == pytest.approx(1.0)
    assert [(batch.shape, str(batch.dtype)) for batch in batches] == [((1, 8000), "float32")] * 2
    assert all(isinstance(batch, _Tensor) is torch_installed for batch in batches)


def test_voice_hybrid_evals_registry_exports_all_four_classes() -> None:
    assert set(VOICE_HYBRID_EVALS) == {
        "stt_confidence_score",
        "pronunciation_accuracy",
        "mean_opinion_score",
        "speaker_similarity",
    }
    for name, cls in VOICE_HYBRID_EVALS.items():
        assert cls().metric_name == name
