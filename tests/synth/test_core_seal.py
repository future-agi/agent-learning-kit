"""Core unit & E2E tests for ALK Synthetic Modality Engine (spec, rows, quality, adapter, seal)."""

from __future__ import annotations

import hashlib
import io
import json
import struct
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
import pytest
from PIL import Image
from pydantic import ValidationError

from fi.alk.harness.corpora import (
    COMMERCIAL_HOSTABLE_SPDX,
    CorpusAccess,
    CorpusLicense,
    CorpusReleases,
    get_adapter,
    hosted_media_uploader_for,
    is_corpus_bundle,
    load_corpus_suite,
    validate_license,
)
from fi.alk.harness.corpora.__main__ import main as corpora_cli_main
from fi.alk.harness.corpora.licenses import SYNTHETIC_LICENSE_SPDX, license_text_sha256
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.terminal_verdict import Status
from fi.alk.media import Media, from_wire
from fi.alk.synth import (
    QualityGateResult,
    QualityStats,
    SynthRow,
    SynthSpec,
    SyntheticCorpusAdapter,
    assign_split,
    compose_gates,
    plan_doc_splits,
    run_with_rejection_sampling,
    seal_procedural_bundle,
    seal_synthetic_corpus,
    write_synth_parquet,
)


def _make_png(width: int = 128, height: int = 64, *, seed: int = 1) -> bytes:
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 255, size=(height, width, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_pcm16_wav(
    *,
    sample_rate: int = 16_000,
    duration_s: float = 0.7,
    freq_hz: float = 440.0,
    include_list_chunk: bool = False,
) -> bytes:
    n_frames = int(sample_rate * duration_s)
    t = np.linspace(0.0, duration_s, n_frames, dtype=np.float32)
    samples = 0.25 * np.sin(2.0 * np.pi * freq_hz * t)
    pcm16 = np.round(np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    block_align = 2
    byte_rate = sample_rate * block_align
    fmt_chunk = struct.pack(
        "<4sIHHIIHH", b"fmt ", 16, 1, 1, sample_rate, byte_rate, block_align, 16
    )
    extra = b""
    if include_list_chunk:
        info = b"INFOINAM\x0c\x00\x00\x00SECRET_TITLE"
        extra = struct.pack("<4sI", b"LIST", len(info)) + info
    data_chunk = struct.pack("<4sI", b"data", len(pcm16)) + pcm16
    riff_size = 4 + len(fmt_chunk) + len(extra) + len(data_chunk)
    return struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt_chunk + extra + data_chunk


def _build_ocr_rows(spec: SynthSpec, *, count: int = 12) -> list[SynthRow]:
    doc_ids = [f"doc_{i:04d}" for i in range(count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    rows: list[SynthRow] = []
    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]
        template_family = "invoice_test_v2" if split == "test" else "invoice_train_v1"
        difficulty = ("easy", "medium", "hard")[i % 3]
        img = _make_png(128, 64, seed=spec.task_seed(i) % (2**31))
        rows.append(
            SynthRow(
                row_key=f"ocr:{doc_id}:0",
                doc_id=doc_id,
                split=split,
                family="page_ocr",
                language=spec.languages[0],
                script="Latn",
                prompt="Transcribe all text on this synthetic invoice page.",
                reference_json=json.dumps(f"Invoice #{1000 + i} Total $42.{i:02d}"),
                kind="text",
                verifier_id="ocr_cer.v1",
                error_unit="cer",
                labels_json=json.dumps(
                    {
                        "template_family": template_family,
                        "noise_tier": spec.perturb_profile,
                        "difficulty": difficulty,
                    },
                    sort_keys=True,
                ),
                metadata_json=json.dumps(
                    {"normalization": "nfc-whitespace.v1", "page_width": 128, "page_height": 64},
                    sort_keys=True,
                ),
                media_kind="image",
                media_bytes=img,
                media_mime="image/png",
                sample_rate=None,
            )
        )
    return rows


def _build_asr_rows(spec: SynthSpec, *, count: int = 10) -> list[SynthRow]:
    doc_ids = [f"utt_{i:04d}" for i in range(count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    rows: list[SynthRow] = []
    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]
        voice_id = "voice_heldout_0" if split == "test" else "voice_train_0"
        wav = _make_pcm16_wav(
            sample_rate=16_000,
            duration_s=0.7,
            freq_hz=300.0 + (i * 25.0),
            include_list_chunk=True,
        )
        rows.append(
            SynthRow(
                row_key=f"asr:{doc_id}:0",
                doc_id=doc_id,
                split=split,
                family="transcription",
                language="en_us",
                script="Latn",
                prompt="Transcribe the spoken audio verbatim.",
                reference_json=json.dumps(f"confirm appointment number {i + 10}"),
                kind="text",
                verifier_id="asr_error_rate.v1",
                error_unit="wer",
                labels_json=json.dumps(
                    {
                        "voice_id": voice_id,
                        "noise_tier": spec.perturb_profile,
                        "difficulty": "medium",
                    },
                    sort_keys=True,
                ),
                metadata_json=json.dumps(
                    {"normalization": "nfc-whitespace.v1"},
                    sort_keys=True,
                ),
                media_kind="audio",
                media_bytes=wav,
                media_mime="audio/wav",
                sample_rate=16_000,
            )
        )
    return rows


# --- 1. SynthSpec validation & determinism ---------------------------------------------------


def test_synth_spec_validation_defaults_and_task_seed() -> None:
    ocr = SynthSpec(modality="ocr_document", domain="invoice")
    assert ocr.perturb_profile == "office_scan"
    assert ocr.count == 100
    assert ocr.seed == 42
    assert ocr.splits == (0.8, 0.1, 0.1)
    assert ocr.allow_training_with_cloud_tts is False
    assert len(ocr.spec_digest) == 64

    asr = SynthSpec(modality="speech_asr", domain="clinic_asr")
    assert asr.perturb_profile == "clean"
    assert asr.uses_cloud_tts() is True

    # Round-trip preserves exact spec_digest.
    reloaded = SynthSpec.model_validate(ocr.model_dump(mode="json"))
    assert reloaded.spec_digest == ocr.spec_digest

    # task_seed is deterministic and distinct per index.
    s0 = ocr.task_seed(0)
    s1 = ocr.task_seed(1)
    assert s0 == ocr.task_seed(0)
    assert s0 != s1
    assert isinstance(s0, int) and s0 >= 0

    # Extra unknown fields refused (strict model).
    with pytest.raises(ValidationError):
        SynthSpec(modality="ocr_document", domain="invoice", unknown_flag=True)  # type: ignore[call-arg]

    # Invalid splits refused.
    with pytest.raises(ValidationError):
        SynthSpec(modality="ocr_document", domain="invoice", splits=(0.5, 0.2, 0.2))
    with pytest.raises(ValidationError):
        SynthSpec(modality="ocr_document", domain="invoice", splits=(0.0, 0.5, 0.5))
    with pytest.raises(ValidationError):
        SynthSpec(modality="ocr_document", domain="invoice", splits=(0.9, 0.1, 0.0))

    # Count bounds enforced.
    with pytest.raises(ValidationError):
        SynthSpec(modality="ocr_document", domain="invoice", count=0)
    with pytest.raises(ValidationError):
        SynthSpec(modality="ocr_document", domain="invoice", count=2001)


# --- 2. License allowlist & adapter registration ---------------------------------------------


def test_synthetic_license_hostable_and_adapter_registered() -> None:
    assert SYNTHETIC_LICENSE_SPDX == "LicenseRef-FutureAGI-Synthetic"
    assert SYNTHETIC_LICENSE_SPDX in COMMERCIAL_HOSTABLE_SPDX

    adapter = get_adapter("synthetic")
    assert isinstance(adapter, SyntheticCorpusAdapter)
    assert adapter.split_rule == "synthetic-doc-hash-v1"

    lic = adapter.license()
    assert lic.spdx == SYNTHETIC_LICENSE_SPDX
    assert lic.commercial_use is True
    assert lic.text_sha256 == license_text_sha256(SYNTHETIC_LICENSE_SPDX)
    assert len(lic.text_sha256) == 64

    # Must pass hosted license validation cleanly.
    validate_license(lic, hosted=True)
    validate_license(lic, hosted=False)

    # Non-commercial flag on hosted synthetic license must still fail hosted validation.
    non_comm = CorpusLicense(
        spdx=SYNTHETIC_LICENSE_SPDX,
        commercial_use=False,
        text_sha256=lic.text_sha256,
        attribution=lic.attribution,
    )
    with pytest.raises(Exception, match="not hostable"):
        validate_license(non_comm, hosted=True)


# --- 3. Parquet row-group bounds & split determinism -----------------------------------------


def test_parquet_row_group_bounds_and_deterministic_splits(tmp_path: Path) -> None:
    spec = SynthSpec(modality="ocr_document", domain="invoice", count=20, seed=77)

    # assign_split is deterministic per doc_id and respects splits.
    assert assign_split("doc_alpha", spec.splits, seed=spec.seed) == assign_split(
        "doc_alpha", spec.splits, seed=spec.seed
    )
    doc_ids = [f"doc_{i:03d}" for i in range(50)]
    planned = plan_doc_splits(doc_ids, (0.8, 0.1, 0.1), seed=77)
    assert len(planned) == 50
    assert sum(1 for s in planned.values() if s == "train") == 40
    assert sum(1 for s in planned.values() if s == "validation") == 5
    assert sum(1 for s in planned.values() if s == "test") == 5

    # Write rows with a small max_row_group_bytes to force multiple row groups.
    rows = _build_ocr_rows(spec, count=15)
    # Each 128x64 random PNG is ~25 KB; cap at 60 KB to force multiple row groups in train.parquet.
    max_rg = 60 * 1024
    written = write_synth_parquet(rows, tmp_path / "rows", max_row_group_bytes=max_rg)
    assert written

    train_pq = tmp_path / "rows" / "train.parquet"
    assert train_pq.is_file()
    md = pq.read_metadata(train_pq)
    assert md.num_row_groups >= 2
    for rg_idx in range(md.num_row_groups):
        assert md.row_group(rg_idx).total_byte_size <= max_rg


# --- 4. Determinism, seal_synthetic_corpus, load_corpus_suite, corpora verify & serving ------


def test_seal_determinism_verify_cli_and_serving_e2e(tmp_path: Path) -> None:
    spec = SynthSpec(modality="ocr_document", domain="invoice", count=12, seed=123)
    rows = _build_ocr_rows(spec, count=12)

    rows_a = tmp_path / "rows_a"
    rows_b = tmp_path / "rows_b"
    # Shuffle input order on run B to verify order-independent determinism.
    write_synth_parquet(rows, rows_a)
    write_synth_parquet(list(reversed(rows)), rows_b)

    out_a = tmp_path / "bundle_a"
    out_b = tmp_path / "bundle_b"
    sealed_a = seal_synthetic_corpus(spec, rows_a, out_a, proofs={"generator_version": "0.1.0"})
    sealed_b = seal_synthetic_corpus(spec, rows_b, out_b, proofs={"generator_version": "0.1.0"})

    # Exact determinism across two independent runs!
    assert sealed_a.document.snapshot == sealed_b.document.snapshot
    assert sealed_a.suite.digest == sealed_b.suite.digest
    assert [s.sha256 for s in sealed_a.document.shards] == [
        s.sha256 for s in sealed_b.document.shards
    ]
    assert sealed_a.blind_handles == sealed_b.blind_handles
    assert sealed_a.index_report.media_bytes_read == 0
    assert sealed_a.evaluation_only is False
    assert sealed_a.suite.corpus.evaluation_only is False

    # load_corpus_suite with hosted license verification succeeds.
    assert is_corpus_bundle(out_a / "suite")
    suite, doc, blind = load_corpus_suite(out_a / "suite", verify_hosted_license=True)
    assert suite.corpus.license.spdx == SYNTHETIC_LICENSE_SPDX
    assert doc.snapshot == sealed_a.document.snapshot
    assert len(blind) >= 1

    # CLI `corpora verify --bundle <out> --hosted` passes with exit code 0!
    assert corpora_cli_main(["verify", "--bundle", str(out_a), "--hosted"]) == 0

    # Serve through CorpusReleases directly from out_a and grade an episode end-to-end.
    releases = CorpusReleases(
        [(out_a / "environment", out_a / "suite")],
        access=CorpusAccess(root=out_a),
        verify_hosted_license=True,
    )
    try:
        ep = releases.open_episode(suite.name, split="train", index=0, task=None)
        parts = from_wire(ep.blocks)
        assert isinstance(parts[0], Media) and parts[0].kind == "image"
        assert isinstance(parts[1], str)
        ep.set_answer("wrong answer")
        decision = releases.grade(ep)
        assert decision.status in (Status.FAILED, Status.PASSED)
        assert decision.score is not None
        assert 0.0 <= decision.score <= 1.0
    finally:
        releases.close()


# --- 5. Cloud-TTS evaluation_only enforcement ------------------------------------------------


@pytest.mark.parametrize(
    ("tts_backend", "allow_training", "proofs", "explicit_eval", "expected_eval_only"),
    [
        ("vertex", False, None, None, True),
        ("gemini", False, None, False, True),  # Cannot bypass cloud-TTS policy via explicit False!
        ("cartesia", False, None, None, True),
        ("openai", False, None, None, True),
        ("auto", False, None, None, True),  # Auto defaults to cloud TTS -> fail-closed eval_only
        ("vertex", True, None, None, False),  # Explicit enterprise opt-in permits training
        ("kokoro_onnx", False, None, None, False),  # Local Apache-2.0 ONNX permits training
        ("auto", False, {"tts_backend": "kokoro_onnx"}, None, False),
        ("auto", False, {"tts_backend": "cartesia"}, False, True),
    ],
)
def test_cloud_tts_evaluation_only_enforcement(
    tmp_path: Path,
    tts_backend: str,
    allow_training: bool,
    proofs: dict[str, Any] | None,
    explicit_eval: bool | None,
    expected_eval_only: bool,
) -> None:
    spec = SynthSpec(
        modality="speech_asr",
        domain="clinic_asr",
        count=10,
        seed=99,
        tts_backend=tts_backend,  # type: ignore[arg-type]
        allow_training_with_cloud_tts=allow_training,
    )
    rows = _build_asr_rows(spec, count=10)
    rows_dir = tmp_path / "asr_rows"
    out_dir = tmp_path / "asr_bundle"
    write_synth_parquet(rows, rows_dir)

    sealed = seal_synthetic_corpus(
        spec,
        rows_dir,
        out_dir,
        proofs=proofs,
        evaluation_only=explicit_eval,
    )
    assert sealed.evaluation_only is expected_eval_only
    suite, _doc, _blind = load_corpus_suite(out_dir / "suite", verify_hosted_license=True)
    assert suite.corpus.evaluation_only is expected_eval_only

    # Verify audio episode renders cleanly (and strips WAV LIST chunk).
    releases = CorpusReleases(
        [(out_dir / "environment", out_dir / "suite")],
        access=CorpusAccess(root=out_dir),
        verify_hosted_license=True,
    )
    try:
        ep = releases.open_episode(suite.name, split="train", index=0, task=None)
        parts = from_wire(ep.blocks)
        assert isinstance(parts[0], Media) and parts[0].kind == "audio"
        ep.set_answer("confirm appointment")
        dec = releases.grade(ep)
        assert dec.score is not None
    finally:
        releases.close()


# --- 6. Quality gates & rejection sampling ---------------------------------------------------


def test_quality_rejection_sampling_deterministic_retry_and_stats() -> None:
    seen_seeds: list[int] = []

    def gen(seed: int) -> dict[str, int]:
        seen_seeds.append(seed)
        return {"seed": seed, "ok": 1 if seed == 102 else 0}

    def check(item: dict[str, int]) -> QualityGateResult:
        if item["ok"]:
            return QualityGateResult.ok(seed=item["seed"])
        return QualityGateResult.reject("overflow", seed=item["seed"])

    shared = QualityStats()
    item, result, stats = run_with_rejection_sampling(
        gen, check, base_seed=100, max_retries=3, stats=shared
    )
    assert item == {"seed": 102, "ok": 1}
    assert result.passed is True
    assert seen_seeds == [100, 101, 102]
    assert stats.attempted == 1
    assert stats.accepted == 1
    assert stats.retried == 2
    assert stats.skipped == 0
    assert stats.rejection_reasons == {"overflow": 2}
    assert stats.skipped_by_reason == {}

    # Exhausting retries never silently drops: skipped & skipped_by_reason are recorded.
    always_bad_seeds: list[int] = []

    def gen_bad(seed: int) -> int:
        always_bad_seeds.append(seed)
        return seed

    bad_check = compose_gates(
        lambda x: QualityGateResult.ok(step1=x),
        lambda _x: QualityGateResult.reject("glyph_missing"),
    )
    none_item, bad_res, stats = run_with_rejection_sampling(
        gen_bad, bad_check, base_seed=500, max_retries=2, stats=shared
    )
    assert none_item is None
    assert bad_res.passed is False
    assert bad_res.reason == "glyph_missing"
    assert always_bad_seeds == [500, 501, 502]
    assert stats.attempted == 2
    assert stats.accepted == 1
    assert stats.retried == 4
    assert stats.skipped == 1
    assert stats.skipped_by_reason == {"glyph_missing": 1}
    assert stats.rejection_reasons == {"overflow": 2, "glyph_missing": 3}


# --- 7. Procedural bundle sealing delegation -------------------------------------------------


def test_seal_procedural_bundle_delegates_to_runner(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _FakeRunner:
        def seal_release_bundle(
            self,
            output_dir: str | Path,
            *,
            selected_task_ids: list[str] | None = None,
            upstream_revision: str | None = None,
            parity_proof: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            out = Path(output_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "environment_release.tar.gz").write_bytes(b"env-tar")
            (out / "suite_release.tar.gz").write_bytes(b"suite-tar")
            captured["output_dir"] = out
            captured["selected_task_ids"] = selected_task_ids
            captured["upstream_revision"] = upstream_revision
            captured["parity_proof"] = parity_proof
            return {"environment_digest": "sha256:" + "a" * 64, "suite_digest": "sha256:" + "b" * 64}

    out_dir = tmp_path / "proc_out"
    res = seal_procedural_bundle(
        _FakeRunner(),
        out_dir,
        proofs={"optimal_count": 12, "solver": "cp_sat"},
        selected_task_ids=["t1", "t2"],
    )
    assert res["environment_digest"] == "sha256:" + "a" * 64
    assert captured["parity_proof"] == {"optimal_count": 12, "solver": "cp_sat"}
    assert captured["selected_task_ids"] == ["t1", "t2"]
    assert (out_dir / "environment_release.tar.gz").is_file()
    assert (out_dir / "suite_release.tar.gz").is_file()

    with pytest.raises(TypeError, match="seal_release_bundle"):
        seal_procedural_bundle(object(), out_dir)


# --- 8. Mixed-verifier dispatch sealing & E2E grading (P0-1) ---------------------------------


def test_mixed_verifier_corpus_seals_with_dispatch_and_grades_all_tasks_e2e(tmp_path: Path) -> None:
    spec = SynthSpec(modality="multimodal_vqa", domain="mixed_chart_doc", count=8, seed=314)
    img = _make_png(128, 64, seed=314)

    # 8 rows across 4 distinct verifiers (split across train/validation/test with distinct doc_ids).
    row_specs: list[tuple[str, str, str, str, str, Any, str, dict[str, Any], str]] = [
        # (doc_id, split, family, kind, verifier_id, reference, expected_answer, meta, prompt)
        ("mix_00", "train", "mcq_vqa", "choice", "mcq_vqa.v1", "B", "B", {}, "Pick the highest bar (A/B/C/D)."),
        ("mix_01", "train", "numeric_qa", "number", "numeric_answer.v1", 42.5, "42.5", {"abs_tol": 0.01}, "What is the Q3 value?"),
        (
            "mix_02",
            "train",
            "document_extraction",
            "fields",
            "document_fields.v1",
            {"vendor": "Acme Corp", "total": "125.50"},
            json.dumps({"vendor": "Acme Corp", "total": "$125.50"}),
            {"field_types": {"vendor": "string", "total": "currency"}},
            "Extract vendor and total as JSON.",
        ),
        ("mix_03", "train", "page_ocr", "text", "ocr_cer.v1", "Invoice 2026-04", "Invoice 2026-04", {}, "Transcribe the page."),
        ("mix_04", "validation", "mcq_vqa", "choice", "mcq_vqa.v1", "C", "C", {}, "Pick the lowest series (A/B/C/D)."),
        ("mix_05", "validation", "numeric_qa", "number", "numeric_answer.v1", 98.6, "98.6", {}, "Read the temperature."),
        (
            "mix_06",
            "test",
            "document_extraction",
            "fields",
            "document_fields.v1",
            {"invoice_date": "2026-05-01", "qty": 12},
            json.dumps({"invoice_date": "May 1, 2026", "qty": "12"}),
            {"field_types": {"invoice_date": "date", "qty": "int"}},
            "Extract invoice_date and qty as JSON.",
        ),
        ("mix_07", "test", "page_ocr", "text", "ocr_cer.v1", "Subtotal USD 99.00", "Subtotal USD 99.00", {}, "Transcribe all text."),
    ]

    answer_by_prompt: dict[str, str] = {}
    rows: list[SynthRow] = []
    for doc_id, split, family, kind, vid, ref, exact_ans, meta, prompt in row_specs:
        answer_by_prompt[prompt] = exact_ans
        rows.append(
            SynthRow(
                row_key=f"mix:{doc_id}:0",
                doc_id=doc_id,
                split=split,
                family=family,
                language="en",
                script="Latn",
                prompt=prompt,
                reference_json=json.dumps(ref, sort_keys=True),
                kind=kind,
                verifier_id=vid,
                error_unit="cer" if vid == "ocr_cer.v1" else "",
                labels_json=json.dumps({"difficulty": "medium"}, sort_keys=True),
                metadata_json=json.dumps(meta, sort_keys=True),
                media_kind="image",
                media_bytes=img,
                media_mime="image/png",
                sample_rate=None,
            )
        )

    rows_dir = tmp_path / "mixed_rows"
    out_dir = tmp_path / "mixed_bundle"
    write_synth_parquet(rows, rows_dir)

    sealed = seal_synthetic_corpus(spec, rows_dir, out_dir)
    assert sealed.index_report.media_bytes_read == 0
    assert sealed.suite.corpus.verifier_id == "synthetic_dispatch.v1"

    proofs_data = json.loads((out_dir / "suite" / "proofs.json").read_text(encoding="utf-8"))
    assert proofs_data["verifier_id"] == "synthetic_dispatch.v1"
    assert sorted(proofs_data["row_verifier_ids"]) == [
        "document_fields.v1",
        "mcq_vqa.v1",
        "numeric_answer.v1",
        "ocr_cer.v1",
    ]

    # Grade EVERY task across train, validation, and test with its exact reference -> 100% PASS!
    releases = CorpusReleases(
        [(out_dir / "environment", out_dir / "suite")],
        access=CorpusAccess(root=out_dir),
        verify_hosted_license=True,
    )
    graded = 0
    try:
        for split_obj in releases.splits(sealed.suite.name):
            handles = releases.task_handles(sealed.suite.name, split_obj.name)
            for idx in range(len(handles)):
                ep = releases.open_episode(sealed.suite.name, split=split_obj.name, index=idx, task=None)
                parts = from_wire(ep.blocks)
                prompt_text = str(parts[1])
                ep.set_answer(answer_by_prompt[prompt_text])
                dec = releases.grade(ep)
                assert dec.status is Status.PASSED, f"task {prompt_text!r} failed: {dec}"
                assert dec.score == pytest.approx(1.0)
                graded += 1
    finally:
        releases.close()
    assert graded == len(row_specs)

    # Explicit conflicting verifier_id MUST fail closed with ReleaseError.
    with pytest.raises(ReleaseError) as exc_conflict:
        seal_synthetic_corpus(spec, rows_dir, tmp_path / "conflict_out", verifier_id="mcq_vqa.v1")
    assert exc_conflict.value.code == "corpus_verifier_conflict"


def test_seal_rejects_missing_unknown_or_recursive_row_verifiers(tmp_path: Path) -> None:
    spec = SynthSpec(modality="ocr_document", domain="invoice", count=2, seed=7)
    img = _make_png(64, 64, seed=7)

    for bad_vid in ("", "   ", "nonexistent_verifier.v99", "synthetic_dispatch.v1"):
        bad_row = SynthRow(
            row_key="bad:0",
            doc_id="doc_bad_0",
            split="train",
            family="page_ocr",
            language="en",
            script="Latn",
            prompt="Read text.",
            reference_json=json.dumps("hello"),
            kind="text",
            verifier_id=bad_vid,
            error_unit="cer",
            labels_json="{}",
            metadata_json="{}",
            media_kind="image",
            media_bytes=img,
            media_mime="image/png",
        )
        rdir = tmp_path / f"bad_rows_{abs(hash(bad_vid))}"
        write_synth_parquet([bad_row], rdir)
        with pytest.raises(ReleaseError) as exc_info:
            seal_synthetic_corpus(spec, rdir, tmp_path / f"bad_out_{abs(hash(bad_vid))}")
        assert exc_info.value.code == "corpus_verifier_invalid"


# --- 9. Cloud-TTS metadata enforcement, ElevenLabs refusal & authoritative proofs (P1-3, P2) -


def test_parquet_cloud_tts_metadata_forces_eval_only_blocks_elevenlabs_and_protects_proofs(
    tmp_path: Path,
) -> None:
    # Spec claims local kokoro_onnx, but Parquet row metadata contains cloud TTS "vertex".
    spec_local_claim = SynthSpec(
        modality="speech_asr",
        domain="clinic_asr",
        count=6,
        seed=404,
        tts_backend="kokoro_onnx",
        allow_training_with_cloud_tts=False,
    )
    base_rows = _build_asr_rows(spec_local_claim, count=6)
    cloud_rows = [
        SynthRow(
            **{
                **r.to_record(),
                "metadata_json": json.dumps(
                    {"normalization": "nfc-whitespace.v1", "tts_backend": "vertex" if i == 0 else "kokoro_onnx"},
                    sort_keys=True,
                ),
            }
        )
        for i, r in enumerate(base_rows)
    ]
    cloud_dir = tmp_path / "cloud_meta_rows"
    write_synth_parquet(cloud_rows, cloud_dir)

    # 1. Even with spec.tts_backend="kokoro_onnx" AND caller proofs lying about evaluation_only/tts_backend/spec_digest,
    #    seal MUST enforce evaluation_only=True and authoritative proofs!
    out_dir = tmp_path / "cloud_meta_bundle"
    sealed = seal_synthetic_corpus(
        spec_local_claim,
        cloud_dir,
        out_dir,
        proofs={
            "tts_backend": "kokoro_onnx",
            "evaluation_only": False,
            "cloud_tts_used": False,
            "spec_digest": "0" * 64,
            "verifier_id": "fake.v0",
            "custom_note": "keep_me",
        },
    )
    assert sealed.evaluation_only is True
    assert sealed.suite.corpus.evaluation_only is True
    assert sealed.index_report.media_bytes_read == 0

    proofs_json = json.loads((out_dir / "suite" / "proofs.json").read_text(encoding="utf-8"))
    assert proofs_json["evaluation_only"] is True
    assert proofs_json["cloud_tts_used"] is True
    assert proofs_json["spec_digest"] == spec_local_claim.spec_digest
    assert proofs_json["verifier_id"] == "asr_error_rate.v1"
    assert proofs_json["tts_backends"] == ["kokoro_onnx", "vertex"]
    assert proofs_json["tts_backend"] == "kokoro_onnx,vertex"
    assert proofs_json["custom_note"] == "keep_me"

    # 2. Explicitly passing evaluation_only=False with cloud TTS rows and allow_training=False MUST fail closed!
    with pytest.raises(ReleaseError) as exc_policy:
        seal_synthetic_corpus(
            spec_local_claim,
            cloud_dir,
            tmp_path / "cloud_meta_bypass_attempt",
            evaluation_only=False,
        )
    assert exc_policy.value.code == "corpus_cloud_tts_policy"

    # 3. ElevenLabs in Parquet metadata MUST fail closed even with allow_training_with_cloud_tts=True!
    spec_allow = SynthSpec(
        modality="speech_asr",
        domain="clinic_asr",
        count=4,
        seed=405,
        tts_backend="vertex",
        allow_training_with_cloud_tts=True,
    )
    eleven_rows = [
        SynthRow(
            **{
                **r.to_record(),
                "metadata_json": json.dumps({"tts_backend": "elevenlabs"}),
            }
        )
        for r in _build_asr_rows(spec_allow, count=4)
    ]
    eleven_dir = tmp_path / "eleven_rows"
    write_synth_parquet(eleven_rows, eleven_dir)
    with pytest.raises(ReleaseError) as exc_eleven:
        seal_synthetic_corpus(spec_allow, eleven_dir, tmp_path / "eleven_bundle")
    assert exc_eleven.value.code == "corpus_forbidden_tts"


# --- 10. Structured corpus_episode in world_state (P1-8) ------------------------------------


def test_corpus_episode_world_state_emitted_on_train_val_and_redacted_on_test(
    tmp_path: Path,
) -> None:
    spec = SynthSpec(modality="ocr_document", domain="invoice", count=12, seed=2027)
    rows = _build_ocr_rows(spec, count=12)
    rows_dir = tmp_path / "ce_rows"
    out_dir = tmp_path / "ce_bundle"
    write_synth_parquet(rows, rows_dir)
    sealed = seal_synthetic_corpus(spec, rows_dir, out_dir)

    releases = CorpusReleases(
        [(out_dir / "environment", out_dir / "suite")],
        access=CorpusAccess(root=out_dir),
        verify_hosted_license=True,
    )
    try:
        # Train & validation splits emit full corpus_episode including reference.
        for reveal_split in ("train", "validation"):
            ep = releases.open_episode(sealed.suite.name, split=reveal_split, index=0, task=None)
            ep.set_answer("Invoice #1000 Total $42.00")
            dec = releases.grade(ep)
            assert dec.provenance is not None
            ws = dec.provenance["world_state"]
            assert "corpus_episode" in ws
            ce = ws["corpus_episode"]
            assert ws["episode"]["corpus_episode"] == ce
            assert ce["split"] == reveal_split
            assert ce["media_kind"] == "image"
            assert ce["prediction"] == "Invoice #1000 Total $42.00"
            assert ce["score"] == pytest.approx(dec.score)
            assert ce["verifier_id"] == "ocr_cer.v1"
            assert ce["error_unit"] == "cer"
            assert isinstance(ce["error_rate"], float)
            assert ce["license_spdx"] == SYNTHETIC_LICENSE_SPDX
            assert ce["evaluation_only"] is False
            assert ce["reference_redacted"] is False
            assert isinstance(ce["reference"], str) and ce["reference"].startswith("Invoice #")

        # Test split emits corpus_episode with reference_redacted=True and ZERO reference leaked!
        ep_test = releases.open_episode(sealed.suite.name, split="test", index=0, task=None)
        ep_test.set_answer("wrong prediction")
        dec_test = releases.grade(ep_test)
        assert dec_test.provenance is not None
        ws_test = dec_test.provenance["world_state"]
        ce_test = ws_test["corpus_episode"]
        assert ce_test["split"] in ("test", "blind")
        assert ce_test["media_kind"] == "image"
        assert ce_test["prediction"] == "wrong prediction"
        assert ce_test["verifier_id"] == "ocr_cer.v1"
        assert ce_test["license_spdx"] == SYNTHETIC_LICENSE_SPDX
        assert ce_test["reference_redacted"] is True
        assert "reference" not in ce_test
        assert "Invoice #" not in json.dumps(ws_test)
    finally:
        releases.close()


def test_corpus_episode_emits_media_artifact_id_and_invokes_uploader_for_image_and_audio(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.outbound import ArtifactKind

    # 1. Image OCR corpus with hosted_media_uploader_for wrapping an async OutboundAdapter stub.
    ocr_spec = SynthSpec(modality="ocr_document", domain="invoice", count=10, seed=3031)
    ocr_rows = _build_ocr_rows(ocr_spec, count=10)
    ocr_rows_dir = tmp_path / "ocr_rows"
    ocr_bundle = tmp_path / "ocr_bundle"
    write_synth_parquet(ocr_rows, ocr_rows_dir)
    ocr_sealed = seal_synthetic_corpus(ocr_spec, ocr_rows_dir, ocr_bundle)

    async_uploads: list[tuple[ArtifactKind, str | None, str, int]] = []

    class _FakeOutboundAdapter:
        async def upload_artifact(
            self,
            data: bytes,
            *,
            kind: ArtifactKind,
            scenario_key: str | None = None,
        ) -> str:
            digest = hashlib.sha256(data).hexdigest()
            async_uploads.append((kind, scenario_key, digest, len(data)))
            return f"sha256:{digest}"

    ocr_releases = CorpusReleases(
        [(ocr_bundle / "environment", ocr_bundle / "suite")],
        access=CorpusAccess(root=ocr_bundle),
        verify_hosted_license=True,
        media_uploader=hosted_media_uploader_for(_FakeOutboundAdapter()),
    )
    try:
        for split in ("train", "test"):
            ep = ocr_releases.open_episode(ocr_sealed.suite.name, split=split, index=0, task=None)
            served = from_wire(ep.blocks)[0]
            assert isinstance(served, Media) and served.kind == "image"
            expected_digest = hashlib.sha256(served.data).hexdigest()
            expected_id = f"sha256:{expected_digest}"

            door_artifact = ep.door.served_media_artifact()  # type: ignore[union-attr]
            assert door_artifact is not None
            assert door_artifact.data == served.data
            assert door_artifact.sha256 == expected_digest
            assert door_artifact.artifact_id == expected_id
            assert door_artifact.mime_type == served.mime_type

            ep.set_answer("Invoice #1000 Total $42.00")
            dec = ocr_releases.grade(ep)
            assert dec.provenance is not None
            ce = dec.provenance["world_state"]["corpus_episode"]
            assert ce["media_artifact_id"] == expected_id
            assert ce["media_mime"] == served.mime_type
            assert ce["media_ref"].startswith(f"{ocr_sealed.document.snapshot}:")
            if split == "test":
                assert ce["reference_redacted"] is True
                assert "reference" not in ce
            else:
                assert ce["reference_redacted"] is False
                assert "reference" in ce

        assert len(async_uploads) == 2
        assert all(kind is ArtifactKind.SCREENSHOT for kind, *_ in async_uploads)
        assert all(sk is None for _, sk, *_ in async_uploads)
    finally:
        ocr_releases.close()

    # 2. Speech ASR corpus verifies RECORDING_COMBINED upload + media_artifact_id on audio WAV.
    asr_spec = SynthSpec(
        modality="speech_asr",
        domain="clinic_asr",
        count=8,
        seed=3032,
        tts_backend="kokoro_onnx",
    )
    asr_rows = _build_asr_rows(asr_spec, count=8)
    asr_rows_dir = tmp_path / "asr_rows"
    asr_bundle = tmp_path / "asr_bundle"
    write_synth_parquet(asr_rows, asr_rows_dir)
    asr_sealed = seal_synthetic_corpus(asr_spec, asr_rows_dir, asr_bundle)

    sync_uploads: list[tuple[str, str, str | None, str]] = []

    def _recording_uploader(
        data: bytes,
        *,
        kind: str,
        mime_type: str,
        scenario_key: str | None = None,
    ) -> str:
        digest = hashlib.sha256(data).hexdigest()
        sync_uploads.append((kind, mime_type, scenario_key, digest))
        return f"sha256:{digest}"

    asr_releases = CorpusReleases(
        [(asr_bundle / "environment", asr_bundle / "suite")],
        access=CorpusAccess(root=asr_bundle),
        verify_hosted_license=True,
        media_uploader=_recording_uploader,
    )
    try:
        ep_audio = asr_releases.open_episode(asr_sealed.suite.name, split="test", index=0, task=None)
        served_audio = from_wire(ep_audio.blocks)[0]
        assert isinstance(served_audio, Media) and served_audio.kind == "audio"
        expected_audio_sha = hashlib.sha256(served_audio.data).hexdigest()

        ep_audio.set_answer("confirm appointment")
        dec_audio = asr_releases.grade(ep_audio)
        assert dec_audio.provenance is not None
        ce_audio = dec_audio.provenance["world_state"]["corpus_episode"]
        assert ce_audio["media_kind"] == "audio"
        assert ce_audio["media_mime"] == "audio/wav"
        assert ce_audio["media_artifact_id"] == f"sha256:{expected_audio_sha}"
        assert ce_audio["reference_redacted"] is True
        assert "reference" not in ce_audio

        assert len(sync_uploads) == 1
        up_kind, up_mime, up_key, up_sha = sync_uploads[0]
        assert up_kind == "recording_combined"
        assert up_mime == "audio/wav"
        assert up_key is None
        assert up_sha == expected_audio_sha
    finally:
        asr_releases.close()

    # 3. Uploader errors never fail grading and never leak exception text into provenance.
    def _failing_uploader(
        data: bytes, *, kind: str, mime_type: str, scenario_key: str | None = None
    ) -> str | None:
        raise RuntimeError("UPLOAD_BACKEND_SECRET_ERR_42")

    failing_releases = CorpusReleases(
        [(ocr_bundle / "environment", ocr_bundle / "suite")],
        access=CorpusAccess(root=ocr_bundle),
        verify_hosted_license=True,
        media_uploader=_failing_uploader,
    )
    try:
        ep_fail = failing_releases.open_episode(
            ocr_sealed.suite.name, split="test", index=0, task=None
        )
        served_fail = from_wire(ep_fail.blocks)[0]
        assert isinstance(served_fail, Media)
        expected_fail_id = f"sha256:{hashlib.sha256(served_fail.data).hexdigest()}"
        ep_fail.set_answer("guess")
        dec_fail = failing_releases.grade(ep_fail)
        assert dec_fail.status is not Status.ERRORED
        assert dec_fail.provenance is not None
        assert dec_fail.provenance["world_state"]["corpus_episode"]["media_artifact_id"] == expected_fail_id
        assert "UPLOAD_BACKEND_SECRET_ERR_42" not in json.dumps(dec_fail.provenance)
    finally:
        failing_releases.close()


@pytest.mark.parametrize(
    ("raw_name", "expected_name"),
    [
        ("gst-invoice-procurement-agent", "gst_invoice_procurement_agent"),
        ("My Upper-Case Repo!!", "my_upper_case_repo"),
        ("1A_invoice_office_scan", "synth_1a_invoice_office_scan"),
        ("---", "synth_corpus"),
    ],
)
def test_seal_synthetic_corpus_normalizes_caller_bundle_name(
    tmp_path: Path, raw_name: str, expected_name: str
) -> None:
    spec = SynthSpec(modality="ocr_document", domain="invoice", count=4, seed=77)
    rows_dir = tmp_path / "rows"
    out_dir = tmp_path / "bundle"
    write_synth_parquet(_build_ocr_rows(spec, count=4), rows_dir)

    sealed = seal_synthetic_corpus(spec, rows_dir, out_dir, name=raw_name)
    assert sealed.suite.name == expected_name
    loaded_suite, _, _ = load_corpus_suite(out_dir / "suite", verify_hosted_license=True)
    assert loaded_suite.name == expected_name
