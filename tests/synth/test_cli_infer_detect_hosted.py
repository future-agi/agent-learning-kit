"""Tests for Wave 3 ALK synthetic detection, sample inference, CLI, and hosted entrypoint."""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
import subprocess
import sys
import tarfile
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from fi.alk import capabilities
from fi.alk.cli import main as alk_cli_main
from fi.alk.harness.browser_door import find_chromium
from fi.alk.harness.corpora.licenses import SYNTHETIC_LICENSE_SPDX
from fi.alk.harness.corpora.manifest import load_corpus_suite
from fi.alk.synth import (
    HOSTED_RESULT_SCHEMA_VERSION,
    SampleStyleStats,
    SynthDetectionResult,
    SynthSpec,
    analyze_audio_sample,
    analyze_image_sample,
    detect_synth_modality,
    infer_synth_spec,
    run_hosted_synth_job,
)
from fi.alk.synth.__main__ import main as synth_cli_main

_MACOS_CHROMIUM_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def _discover_test_chromium() -> str | None:
    try:
        found = find_chromium()
        if found is not None:
            return found
    except FileNotFoundError:
        pass
    for candidate in _MACOS_CHROMIUM_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


_TEST_CHROMIUM = _discover_test_chromium()


@pytest.fixture
def live_chromium(monkeypatch: pytest.MonkeyPatch) -> str:
    if _TEST_CHROMIUM is None:
        pytest.skip("No Chromium/Chrome binary available on host")
    monkeypatch.setenv("ALK_CHROMIUM", _TEST_CHROMIUM)
    return _TEST_CHROMIUM


def _write_sample_png(path: Path, *, noisy: bool = False, width: int = 320, height: int = 240) -> bytes:
    rng = np.random.default_rng(12345 if noisy else 99)
    if noisy:
        arr = rng.integers(30, 210, size=(height, width, 3), dtype=np.uint8)
    else:
        arr = np.full((height, width, 3), 245, dtype=np.uint8)
        arr[40:60, 30:280] = 25
        arr[90:110, 30:220] = 40
    img = Image.fromarray(arr, mode="RGB")
    img.save(path, format="PNG")
    return path.read_bytes()


def _write_sample_wav(
    path: Path,
    *,
    sample_rate: int = 16_000,
    duration_s: float = 1.2,
    noise_level: float = 0.001,
) -> bytes:
    rng = np.random.default_rng(77)
    n = int(sample_rate * duration_s)
    t = np.arange(n, dtype=np.float64) / float(sample_rate)
    # Speech-like modulated burst in middle half with quiet margins so SNR estimate is realistic.
    env = np.zeros(n, dtype=np.float64)
    env[n // 4 : (3 * n) // 4] = 1.0
    sig = env * (0.25 * np.sin(2.0 * np.pi * 220.0 * t) + 0.15 * np.sin(2.0 * np.pi * 880.0 * t))
    sig += rng.normal(0.0, noise_level, size=n)
    sig = np.clip(sig, -0.95, 0.95)
    pcm16 = (sig * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return path.read_bytes()


def _create_ocr_invoice_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "extractor.py").write_text(
        """
from __future__ import annotations
from datetime import date
from decimal import Decimal
import pytesseract
from pdf2image import convert_from_path
from pydantic import BaseModel

class InvoiceExtraction(BaseModel):
    invoice_number: str
    vendor_name: str
    invoice_date: date
    subtotal_amount: Decimal
    total_amount: float
    item_count: int
    is_paid: bool

def parse_invoice(pdf_path: str) -> InvoiceExtraction:
    pages = convert_from_path(pdf_path)
    text = pytesseract.image_to_string(pages[0], lang="eng")
    return InvoiceExtraction.model_validate({"invoice_number": text})
""".lstrip(),
        encoding="utf-8",
    )
    # Plant a decoy in ignored directory that must NOT affect detection.
    ignored = root / "node_modules" / "whisper-fake"
    ignored.mkdir(parents=True)
    (ignored / "index.js").write_text("import whisper from 'whisper'; deepgram; assemblyai;", encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# 1. detect_synth_modality
# ---------------------------------------------------------------------------


def test_detect_ocr_invoice_repo_with_pydantic_schema_and_ignores(tmp_path: Path) -> None:
    repo = _create_ocr_invoice_repo(tmp_path / "ocr_agent")
    res = detect_synth_modality(repo)

    assert isinstance(res, SynthDetectionResult)
    assert res.modality == "ocr_document"
    assert res.domain == "invoice"
    assert res.confidence > 0.6
    assert "ocr:pytesseract" in res.signals
    assert "ocr:pdf2image" in res.signals
    assert "ocr_kw:invoice" in res.signals
    # Ignored node_modules must not leak ASR signals.
    assert not any(s.startswith("asr:") for s in res.signals)
    assert res.inferred_field_schema == {
        "invoice_number": "string",
        "vendor_name": "string",
        "invoice_date": "date",
        "subtotal_amount": "currency",
        "total_amount": "currency",
        "item_count": "int",
        "is_paid": "bool",
    }
    assert "en" in res.detected_languages


def test_detect_whisper_asr_repo(tmp_path: Path) -> None:
    repo = tmp_path / "asr_agent"
    repo.mkdir()
    (repo / "transcribe.py").write_text(
        """
from faster_whisper import WhisperModel

def transcribe_clinic_call(wav_path: str) -> str:
    model = WhisperModel("large-v3")
    # Clinic patient intake audio/transcriptions pipeline
    segments, _ = model.transcribe(wav_path, language="hi")
    return " ".join(s.text for s in segments)
""".lstrip(),
        encoding="utf-8",
    )
    res = detect_synth_modality(repo)
    assert res.modality == "speech_asr"
    assert res.domain == "clinic_intake"
    assert res.confidence > 0.6
    assert "asr:faster_whisper" in res.signals
    assert "hi" in res.detected_languages


def test_detect_chart_vqa_repo(tmp_path: Path) -> None:
    repo = tmp_path / "vqa_agent"
    repo.mkdir()
    (repo / "chart_agent.py").write_text(
        """
def answer_chart_question(image_url: str, question: str) -> str:
    # Visual QA / chart_qa dashboard analysis
    payload = {
        "type": "image_url",
        "image_url": {"url": image_url},
        "task": "visual_qa",
        "chart_type": "bar_chart",
    }
    return str(payload)
""".lstrip(),
        encoding="utf-8",
    )
    res = detect_synth_modality(repo)
    assert res.modality == "multimodal_vqa"
    assert res.domain == "charts"
    assert res.confidence > 0.6
    assert any(s.startswith("vqa:") for s in res.signals)


def test_detect_portsim_ortools_repo(tmp_path: Path) -> None:
    repo = tmp_path / "portsim_agent"
    repo.mkdir()
    (repo / "solver.py").write_text(
        """
from ortools.sat.python import cp_model
import gymnasium as gym

def solve_portsim_berth_plan(vessels: int):
    model = cp_model.CpModel()
    solver = cp_model.CpSolver()
    return solver.Solve(model)
""".lstrip(),
        encoding="utf-8",
    )
    res = detect_synth_modality(repo)
    assert res.modality == "procedural_sim"
    assert res.domain == "portsim"
    assert res.confidence > 0.6
    assert "proc:ortools" in res.signals
    assert "proc:portsim" in res.signals
    assert "proc:gymnasium" in res.signals


def test_detect_empty_or_missing_repo_returns_none(tmp_path: Path) -> None:
    empty = tmp_path / "empty_repo"
    empty.mkdir()
    res = detect_synth_modality(empty)
    assert res.modality is None
    assert res.domain is None
    assert res.confidence == 0.0
    assert res.signals == []

    missing = detect_synth_modality(tmp_path / "does_not_exist")
    assert missing.modality is None
    assert missing.confidence == 0.0


def test_detect_typeddict_and_ts_schema_extraction(tmp_path: Path) -> None:
    repo = tmp_path / "ts_ocr"
    repo.mkdir()
    (repo / "extract.ts").write_text(
        """
export interface ReceiptOutput {
  merchant_name: string;
  receipt_date: string;
  total_price: number;
  verified: boolean;
}
const msg = { type: "input_image", doc: "receipt" };
""".lstrip(),
        encoding="utf-8",
    )
    res = detect_synth_modality(repo)
    assert res.modality == "ocr_document"
    assert res.domain == "receipt"
    assert res.inferred_field_schema["merchant_name"] == "string"
    assert res.inferred_field_schema["receipt_date"] == "date"
    assert res.inferred_field_schema["total_price"] == "currency"
    assert res.inferred_field_schema["verified"] == "bool"


# ---------------------------------------------------------------------------
# 2. Sample style analysis & infer_synth_spec + sample-isolation invariant
# ---------------------------------------------------------------------------


def test_analyze_image_and_audio_samples(tmp_path: Path) -> None:
    clean_png = tmp_path / "clean_doc.png"
    noisy_png = tmp_path / "noisy_photo.png"
    _write_sample_png(clean_png, noisy=False)
    _write_sample_png(noisy_png, noisy=True)

    clean_stats = analyze_image_sample(clean_png)
    noisy_stats = analyze_image_sample(noisy_png)

    assert isinstance(clean_stats, SampleStyleStats)
    assert clean_stats.media_kind == "image"
    assert clean_stats.width == 320 and clean_stats.height == 240
    assert clean_stats.color_mode == "RGB"
    assert clean_stats.recommended_profile == "clean"
    assert noisy_stats.estimated_noise_sigma is not None
    assert noisy_stats.estimated_noise_sigma > clean_stats.estimated_noise_sigma
    assert noisy_stats.recommended_profile == "phone_photo"

    tel_wav = tmp_path / "tel_8k.wav"
    clean_wav = tmp_path / "studio_16k.wav"
    _write_sample_wav(tel_wav, sample_rate=8_000, noise_level=0.01)
    _write_sample_wav(clean_wav, sample_rate=16_000, noise_level=0.0005)

    tel_stats = analyze_audio_sample(tel_wav)
    clean_audio_stats = analyze_audio_sample(clean_wav)

    assert tel_stats.media_kind == "audio"
    assert tel_stats.sample_rate == 8_000
    assert tel_stats.duration_s is not None and tel_stats.duration_s > 1.0
    assert tel_stats.recommended_profile == "telephony_8k"
    assert clean_audio_stats.sample_rate == 16_000
    assert clean_audio_stats.estimated_snr_db is not None
    assert clean_audio_stats.recommended_profile in ("clean", "studio")


def test_infer_synth_spec_sample_isolation_in_spec_and_sealed_output(
    tmp_path: Path,
    live_chromium: str,
) -> None:
    del live_chromium
    repo = _create_ocr_invoice_repo(tmp_path / "invoice_repo")
    sample_name = "secret_customer_sample_xyz987.png"
    sample_png = tmp_path / sample_name
    sample_bytes = _write_sample_png(sample_png, noisy=False)
    sample_sha = hashlib.sha256(sample_bytes).hexdigest()

    schema_file = tmp_path / "extra_schema.json"
    schema_file.write_text(
        json.dumps({"po_number": "string", "tax_amount": "currency"}),
        encoding="utf-8",
    )

    spec = infer_synth_spec(
        samples=[sample_png],
        repo_root=repo,
        schema_path=schema_file,
        count=4,
        seed=17,
    )
    assert isinstance(spec, SynthSpec)
    assert spec.modality == "ocr_document"
    assert spec.domain == "invoice"
    assert spec.perturb_profile == "clean"
    assert "po_number" in spec.field_schema
    assert "invoice_number" in spec.field_schema

    # Verify ZERO sample path, filename, or SHA-256 enters SynthSpec.
    spec_json = json.dumps(spec.model_dump(mode="json"), sort_keys=True)
    assert sample_name not in spec_json
    assert str(sample_png) not in spec_json
    assert sample_sha not in spec_json
    assert sample_sha[:16] not in spec_json

    # Seal the inferred spec and verify ZERO sample SHA-256 / filename / raw bytes in sealed output!
    from fi.alk.synth.document import build_document_corpus

    out_dir = tmp_path / "sealed_ocr"
    build_document_corpus(spec, out_dir)

    sample_slice = sample_bytes[64:192]
    assert len(sample_slice) == 128

    for fpath in sorted(out_dir.rglob("*")):
        if not fpath.is_file():
            continue
        raw = fpath.read_bytes()
        assert sample_bytes not in raw, f"raw sample bytes leaked in {fpath}"
        assert sample_slice not in raw, f"sample byte slice leaked in {fpath}"
        assert sample_sha.encode("utf-8") not in raw, f"sample SHA-256 leaked in {fpath}"
        assert sample_name.encode("utf-8") not in raw, f"sample filename leaked in {fpath}"
        if fpath.name.endswith(".sqlite.gz"):
            decompressed = gzip.decompress(raw)
            assert sample_sha.encode("utf-8") not in decompressed
            assert sample_name.encode("utf-8") not in decompressed


def test_infer_synth_spec_audio_sample_isolation(tmp_path: Path) -> None:
    wav_name = "private_call_recording_4421.wav"
    wav_path = tmp_path / wav_name
    wav_bytes = _write_sample_wav(wav_path, sample_rate=8_000)
    wav_sha = hashlib.sha256(wav_bytes).hexdigest()

    spec = infer_synth_spec(samples=[wav_path], count=12, seed=9)
    assert spec.modality == "speech_asr"
    assert spec.domain == "clinic_intake"
    assert spec.perturb_profile == "telephony_8k"
    assert spec.extra.get("sample_rate") == 8_000

    spec_json = json.dumps(spec.model_dump(mode="json"), sort_keys=True)
    assert wav_name not in spec_json
    assert str(wav_path) not in spec_json
    assert wav_sha not in spec_json


# ---------------------------------------------------------------------------
# 3. CLI (`alk synth detect|infer|preview|build|fetch-models`) + capabilities
# ---------------------------------------------------------------------------


def test_cli_wiring_and_capabilities_include_synth(capsys: pytest.CaptureFixture[str]) -> None:
    assert "synth" in capabilities.COMMANDS
    static = capabilities.static_capabilities()
    assert "synth" in static["commands"]

    rc = alk_cli_main(["--help"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "synth" in out


def test_cli_detect_infer_preview_build_ocr_and_wordle(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    live_chromium: str,
) -> None:
    del live_chromium
    repo = _create_ocr_invoice_repo(tmp_path / "cli_repo")
    sample_png = tmp_path / "cli_sample.png"
    _write_sample_png(sample_png, noisy=False)

    # 1. alk synth detect --repo ... --json
    assert alk_cli_main(["synth", "detect", "--repo", str(repo), "--json"]) == 0
    detect_out = json.loads(capsys.readouterr().out)
    assert detect_out["modality"] == "ocr_document"
    assert detect_out["domain"] == "invoice"

    # 2. alk synth infer --samples ... --repo ... -o spec.json
    spec_path = tmp_path / "inferred_spec.json"
    assert (
        alk_cli_main(
            [
                "synth",
                "infer",
                "--samples",
                str(sample_png),
                "--repo",
                str(repo),
                "--count",
                "4",
                "--seed",
                "11",
                "-o",
                str(spec_path),
            ]
        )
        == 0
    )
    infer_out = json.loads(capsys.readouterr().out)
    assert Path(infer_out["written"]) == spec_path.resolve()
    assert spec_path.is_file()

    # 3. alk synth preview --spec spec.json -n 2 -o preview/
    preview_dir = tmp_path / "preview_ocr"
    assert (
        alk_cli_main(
            ["synth", "preview", "--spec", str(spec_path), "-n", "2", "-o", str(preview_dir)]
        )
        == 0
    )
    preview_out = json.loads(capsys.readouterr().out)
    assert preview_out["count"] == 2
    assert (preview_dir / "preview_manifest.json").is_file()
    for item in preview_out["items"]:
        media_file = preview_dir / item["media_file"]
        assert media_file.is_file() and media_file.stat().st_size > 100

    # 4. alk synth build --spec spec.json -o dist/ocr --hosted-license
    ocr_dist = tmp_path / "dist_ocr"
    assert (
        alk_cli_main(
            [
                "synth",
                "build",
                "--spec",
                str(spec_path),
                "-o",
                str(ocr_dist),
                "--hosted-license",
            ]
        )
        == 0
    )
    build_out = json.loads(capsys.readouterr().out)
    assert build_out["ok"] is True
    assert build_out["verified"] is True
    assert build_out["bundle_kind"] == "corpus"
    assert build_out["license_spdx"] == SYNTHETIC_LICENSE_SPDX
    suite, _doc, _blind = load_corpus_suite(ocr_dist / "suite", verify_hosted_license=True)
    assert suite.corpus.license.spdx == SYNTHETIC_LICENSE_SPDX

    # 5. alk synth build for procedural_sim (wordle) + INV-2 verification
    wordle_spec_path = tmp_path / "wordle_spec.json"
    wordle_spec_path.write_text(
        json.dumps(
            SynthSpec(modality="procedural_sim", domain="wordle", count=6, seed=21).model_dump(
                mode="json"
            )
        ),
        encoding="utf-8",
    )
    wordle_dist = tmp_path / "dist_wordle"
    assert (
        synth_cli_main(
            [
                "build",
                "--spec",
                str(wordle_spec_path),
                "-o",
                str(wordle_dist),
                "--seal-secret-hex",
                "aa" * 32,
            ]
        )
        == 0
    )
    wordle_out = json.loads(capsys.readouterr().out)
    assert wordle_out["ok"] is True
    assert wordle_out["inv2_verified"] is True
    assert wordle_out["bundle_kind"] == "runner"
    assert (wordle_dist / "environment_release.tar.gz").is_file()
    assert (wordle_dist / "suite_release.tar.gz").is_file()


def test_cli_fetch_models_delegates_to_fetch_kokoro_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, Any] = {}

    def _fake_fetch(*, cache_dir: str | Path | None = None) -> dict[str, Path]:
        captured["cache_dir"] = cache_dir
        return {"kokoro-v1.0.int8.onnx": tmp_path / "kokoro-v1.0.int8.onnx"}

    import fi.alk.synth.speech.tts_kokoro as tts_kokoro

    monkeypatch.setattr(tts_kokoro, "fetch_kokoro_models", _fake_fetch)
    rc = alk_cli_main(["synth", "fetch-models", "--tts", "kokoro", "--cache-dir", str(tmp_path)])
    assert rc == 0
    assert captured["cache_dir"] == str(tmp_path)
    payload = json.loads(capsys.readouterr().out)
    assert payload["tts"] == "kokoro"
    assert "kokoro-v1.0.int8.onnx" in payload["assets"]


# ---------------------------------------------------------------------------
# 4. Hosted entrypoint (`python -m fi.alk.synth.hosted`) E2E
# ---------------------------------------------------------------------------


def _extract_corpus_answers(shards_dir: Path) -> list[str]:
    answers: list[str] = []
    for gz in sorted(shards_dir.glob("*.sqlite.gz")):
        raw = gzip.decompress(gz.read_bytes())
        tmp_db = gz.with_suffix(".tmp.sqlite")
        try:
            tmp_db.write_bytes(raw)
            conn = sqlite3.connect(str(tmp_db))
            try:
                for (ref_json,) in conn.execute("SELECT reference FROM answers"):
                    if ref_json:
                        answers.append(str(ref_json))
            finally:
                conn.close()
        finally:
            tmp_db.unlink(missing_ok=True)
    return answers


def test_hosted_entrypoint_ocr_document_e2e_zero_gt_and_sample_leak(
    tmp_path: Path,
    live_chromium: str,
) -> None:
    del live_chromium
    sample_png = tmp_path / "hosted_secret_sample_771.png"
    sample_bytes = _write_sample_png(sample_png, noisy=False)
    sample_sha = hashlib.sha256(sample_bytes).hexdigest()

    job_path = tmp_path / "ocr_job.json"
    job_path.write_text(
        json.dumps(
            {
                "spec": {
                    "modality": "ocr_document",
                    "domain": "invoice",
                    "count": 4,
                    "seed": 31,
                    "languages": ["en"],
                    "difficulty": "easy",
                },
                "samples": [str(sample_png)],
            }
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "hosted_ocr_out"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fi.alk.synth.hosted",
            "--job",
            str(job_path),
            "--output",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"

    result_path = out_dir / "result.json"
    assert result_path.is_file()
    result_text = result_path.read_text(encoding="utf-8")
    result = json.loads(result_text)

    assert result["schema_version"] == HOSTED_RESULT_SCHEMA_VERSION
    assert result["modality"] == "ocr_document"
    assert result["domain"] == "invoice"
    assert result["bundle_kind"] == "corpus"
    assert result["license_spdx"] == SYNTHETIC_LICENSE_SPDX
    assert result["evaluation_only"] is False
    assert Path(result["environment_dir"]).is_dir()
    assert Path(result["suite_dir"]).is_dir()
    assert Path(result["sources_dir"]).is_dir()
    assert Path(result["shards_dir"]).is_dir()
    assert Path(result["proofs_path"]).is_file()
    assert sum(result["counts_by_split"].values()) >= 4
    assert isinstance(result["quality_stats"], dict)

    # Zero sample leakage and zero ground-truth references in result.json!
    assert sample_png.name not in result_text
    assert sample_sha not in result_text
    corpus_answers = _extract_corpus_answers(Path(result["shards_dir"]))
    assert len(corpus_answers) >= 4
    for answer_ref in corpus_answers:
        assert answer_ref not in result_text


def test_hosted_entrypoint_multimodal_vqa_e2e(
    tmp_path: Path,
    live_chromium: str,
) -> None:
    del live_chromium
    job_path = tmp_path / "mm_job.json"
    job_path.write_text(
        json.dumps(
            {
                "spec": {
                    "modality": "multimodal_vqa",
                    "domain": "charts",
                    "count": 3,
                    "seed": 41,
                    "difficulty": "easy",
                }
            }
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "hosted_mm_out"
    result = run_hosted_synth_job(job_path, out_dir)

    assert result["schema_version"] == HOSTED_RESULT_SCHEMA_VERSION
    assert result["modality"] == "multimodal_vqa"
    assert result["domain"] == "charts"
    assert result["bundle_kind"] == "corpus"
    assert result["license_spdx"] == SYNTHETIC_LICENSE_SPDX
    assert (out_dir / "result.json").is_file()
    assert Path(result["shards_dir"]).is_dir()
    assert sum(result["counts_by_split"].values()) >= 3

    result_text = (out_dir / "result.json").read_text(encoding="utf-8")
    assert "reference_json" not in result_text


def test_hosted_entrypoint_procedural_wordle_e2e_deterministic_and_zero_gt(
    tmp_path: Path,
) -> None:
    secret_hex = "11223344556677889900aabbccddeeff" * 2
    job_path = tmp_path / "wordle_job.json"
    job_path.write_text(
        json.dumps(
            {
                "spec": {
                    "modality": "procedural_sim",
                    "domain": "wordle",
                    "count": 6,
                    "seed": 55,
                    "difficulty": "mixed",
                },
                "seal_secret_hex": secret_hex,
            }
        ),
        encoding="utf-8",
    )

    out_a = tmp_path / "hosted_wordle_a"
    out_b = tmp_path / "hosted_wordle_b"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fi.alk.synth.hosted",
            "--job",
            str(job_path),
            "--output",
            str(out_a),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    res_a = json.loads((out_a / "result.json").read_text(encoding="utf-8"))
    res_b = run_hosted_synth_job(job_path, out_b)

    assert res_a["schema_version"] == HOSTED_RESULT_SCHEMA_VERSION
    assert res_a["modality"] == "procedural_sim"
    assert res_a["domain"] == "wordle"
    assert res_a["bundle_kind"] == "runner"
    assert res_a["sources_dir"] is None
    assert res_a["shards_dir"] is None
    assert res_a["evaluation_only"] is False
    assert res_a["license_spdx"] == SYNTHETIC_LICENSE_SPDX
    assert res_a["snapshot"] == res_b["snapshot"]
    assert sum(res_a["counts_by_split"].values()) == 6
    assert Path(res_a["proofs_path"]).is_file()

    # Verify ZERO Wordle target answers leak into result.json or environment_release.tar.gz.
    result_text = (out_a / "result.json").read_text(encoding="utf-8").lower()
    env_tar = out_a / "environment_release.tar.gz"
    assert env_tar.is_file()
    with tarfile.open(env_tar, "r:gz") as tf:
        env_blob = b"".join(
            tf.extractfile(m).read()
            for m in tf.getmembers()
            if m.isfile() and tf.extractfile(m) is not None
        ).decode("utf-8", errors="ignore").lower()

    # Read actual target words from held-out suite directory to assert zero leakage.
    suite_dir = Path(res_a["suite_dir"])
    targets: set[str] = set()
    for p in suite_dir.rglob("*.json"):
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for t in data.get("tasks", []) if isinstance(data.get("tasks"), list) else []:
                if isinstance(t, dict):
                    for k in ("target", "solution", "secret_word"):
                        if isinstance(t.get(k), str) and len(t[k]) == 5:
                            targets.add(t[k].lower())
    for word in targets:
        assert f'"{word}"' not in result_text
        assert f'"{word}"' not in env_blob

    # Verify seal_secret_hex NEVER leaks into suite_release.tar.gz, suite/proofs.json, or environment_release.tar.gz.
    assert secret_hex not in env_blob
    assert secret_hex not in result_text
    suite_proofs_raw = (suite_dir / "proofs.json").read_text(encoding="utf-8")
    assert secret_hex not in suite_proofs_raw
    assert "seal_secret" not in suite_proofs_raw
    suite_proofs_doc = json.loads(suite_proofs_raw)
    assert suite_proofs_doc["parity_proof"]["parity_matched"] is True
    assert suite_proofs_doc["parity_proof"]["known_failure_matched"] is True
    assert res_a["inv2_verified"] is True
    suite_tar = out_a / "suite_release.tar.gz"
    with tarfile.open(suite_tar, "r:gz") as tf:
        suite_blob = b"".join(
            tf.extractfile(m).read()
            for m in tf.getmembers()
            if m.isfile() and tf.extractfile(m) is not None
        ).decode("utf-8", errors="ignore")
    assert secret_hex not in suite_blob

    # Verify packaged environment_release.tar.gz + suite_release.tar.gz round-trip through
    # StatefulGameRunner.from_sealed_release() and actually open + grade an episode!
    from fi.alk.bench.runners.game import StatefulGameRunner

    loaded_runner = StatefulGameRunner.from_sealed_release(
        env_tar,
        suite_archive=suite_tar,
        load_verifier=True,
    )
    loaded_tasks = loaded_runner.list_tasks(split=None)
    assert len(loaded_tasks) == 6
    ep = loaded_runner.open_episode(loaded_tasks[0])
    try:
        assert "Wordle" in ep.get_prompt()
        ep.call_tool("guess", {"word": "crane"})
        verdict = ep.grade()
        assert verdict["grading_status"] == "graded"
    finally:
        ep.close()


def test_procedural_packaging_fails_closed_on_unverified_solver_status(tmp_path: Path) -> None:
    from dataclasses import replace

    from fi.alk.synth.hosted import _package_procedural_harness_release
    from fi.alk.synth.procedural import build_procedural_env

    spec = SynthSpec(
        modality="procedural_sim",
        domain="wordle",
        count=4,
        seed=91,
        difficulty="easy",
    )
    proc_sealed = build_procedural_env(spec, tmp_path / "raw_wordle")
    tampered_proofs = dict(proc_sealed.proofs)
    tampered_proofs["solver_statuses"] = {"INFEASIBLE": 4}
    tampered = replace(proc_sealed, proofs=tampered_proofs)

    with pytest.raises(RuntimeError, match="solver parity"):
        _package_procedural_harness_release(spec, tampered, tmp_path / "pkg_fail")
