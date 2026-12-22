"""Leakage & split-isolation security tests for the ALK Synthetic Modality Engine."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import sqlite3
import struct
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from PIL import Image

from fi.alk.harness.corpora import (
    CorpusAccess,
    CorpusReleases,
    PredictionRecord,
    index_corpus,
)
from fi.alk.harness.corpora.index import ShardReader
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.terminal_verdict import Decision, Status
from fi.alk.media import Media, from_wire
from fi.alk.synth import (
    SynthRow,
    SynthSpec,
    SyntheticCorpusAdapter,
    plan_doc_splits,
    seal_synthetic_corpus,
    write_synth_parquet,
)


def _make_jpeg_with_secret_exif(secret_tag: str) -> bytes:
    rng = np.random.default_rng(7)
    arr = rng.integers(0, 255, size=(96, 128, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    exif = Image.Exif()
    exif[0x010E] = secret_tag
    exif[0x8825] = {1: "N", 2: (37.0, 46.0, 30.0), 3: "W", 4: (122.0, 25.0, 10.0)}
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92, exif=exif.tobytes())
    raw = buf.getvalue()
    assert secret_tag.encode("ascii") in raw
    return raw


def _make_wav_with_secret_list(secret_tag: str) -> bytes:
    sr = 16_000
    n_frames = int(sr * 0.6)
    t = np.linspace(0.0, 0.6, n_frames, dtype=np.float32)
    pcm16 = np.round(0.2 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype("<i2").tobytes()
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, sr, sr * 2, 2, 16)
    tag_bytes = secret_tag.encode("ascii")
    if len(tag_bytes) % 2 == 1:
        tag_bytes += b"\x00"
    info = b"INFOINAM" + struct.pack("<I", len(tag_bytes)) + tag_bytes
    list_chunk = struct.pack("<4sI", b"LIST", len(info)) + info
    data = struct.pack("<4sI", b"data", len(pcm16)) + pcm16
    riff_size = 4 + len(fmt) + len(list_chunk) + len(data)
    raw = struct.pack("<4sI4s", b"RIFF", riff_size, b"WAVE") + fmt + list_chunk + data
    assert secret_tag.encode("ascii") in raw
    return raw


def test_zero_reference_leakage_across_sqlite_tasks_labels_manifests_media_and_world_state(
    tmp_path: Path,
) -> None:
    spec = SynthSpec(modality="ocr_document", domain="invoice", count=10, seed=55)
    doc_ids = [f"doc_{i:03d}" for i in range(10)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)

    exif_secret = "EXIF_GPS_CANARY_987654"
    raw_img = _make_jpeg_with_secret_exif(exif_secret)

    canaries: list[str] = []
    rows: list[SynthRow] = []
    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]
        canary = f"ULTRA_SECRET_CANARY_REF_{i:03d}_XYZ"
        canaries.append(canary)
        rows.append(
            SynthRow(
                row_key=f"synth:{doc_id}:0",
                doc_id=doc_id,
                split=split,
                family="page_ocr",
                language="en",
                script="Latn",
                prompt="Transcribe every line of text in this document.",
                reference_json=json.dumps(canary),
                kind="text",
                verifier_id="ocr_cer.v1",
                error_unit="cer",
                # Deliberately try to sneak forbidden keys into labels_json and metadata_json:
                # SyntheticCorpusAdapter MUST strip them before indexing.
                labels_json=json.dumps(
                    {
                        "template_family": "test_tmpl" if split == "test" else "train_tmpl",
                        "noise_tier": "office_scan",
                        "difficulty": "hard" if i % 2 else "easy",
                        "reference": canary,
                        "answer": canary,
                        "ground_truth": canary,
                    }
                ),
                metadata_json=json.dumps(
                    {
                        "normalization": "nfc-whitespace.v1",
                        "reference": canary,
                        "reference_text": canary,
                        "expected": canary,
                        "target": canary,
                    }
                ),
                media_kind="image",
                media_bytes=raw_img,
                media_mime="image/jpeg",
                sample_rate=None,
            )
        )

    rows_dir = tmp_path / "rows"
    bundle_dir = tmp_path / "bundle"
    write_synth_parquet(rows, rows_dir)
    sealed = seal_synthetic_corpus(spec, rows_dir, bundle_dir)

    # 1. Zero canary strings in corpus.json, suite.json, blind.json, proofs.json, environment/*.
    manifest_files = [
        bundle_dir / "suite" / "corpus.json",
        bundle_dir / "suite" / "suite.json",
        bundle_dir / "suite" / "blind.json",
        bundle_dir / "suite" / "proofs.json",
        bundle_dir / "suite" / "provision.json",
        bundle_dir / "suite" / "ATTRIBUTION.md",
        bundle_dir / "environment" / "release.json",
        bundle_dir / "environment" / "tools.json",
        bundle_dir / "environment" / "policy.json",
    ]
    for path in manifest_files:
        text = path.read_text(encoding="utf-8")
        for canary in canaries:
            assert canary not in text, f"reference canary leaked into {path.name}"
        assert exif_secret not in text

    # 2. Check every SQLite shard: `tasks` table has ZERO reference canaries, while `answers` has them.
    found_answers: set[str] = set()
    adapter = SyntheticCorpusAdapter()
    for idx, shard in enumerate(sealed.document.shards):
        gz_path = bundle_dir / shard.path
        db_path = tmp_path / f"check_{idx}.sqlite"
        db_path.write_bytes(gzip.decompress(gz_path.read_bytes()))
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            task_rows = conn.execute("SELECT * FROM tasks").fetchall()
            for tr in task_rows:
                serialized = json.dumps(tr)
                for canary in canaries:
                    assert canary not in serialized, (
                        f"reference canary leaked into SQLite tasks table of {shard.path}"
                    )
            for (ref_json,) in conn.execute("SELECT reference FROM answers").fetchall():
                found_answers.add(str(json.loads(ref_json)))
        finally:
            conn.close()

        # Verify post_grade_metadata never leaks any canary.
        reader = ShardReader(db_path)
        for offset in range(shard.count):
            indexed_task = reader.read_task(shard.first + offset)
            pgm = json.dumps(adapter.post_grade_metadata(indexed_task))
            for canary in canaries:
                assert canary not in pgm

    assert found_answers == set(canaries)

    # 3. Verify CorpusReleases observation strips EXIF secret AND world_state / provenance never
    #    leak reference even when a verifier crashes with the reference in its exception message!
    def leaky_verifier(record: PredictionRecord) -> Decision:
        raise RuntimeError(f"CRASH_WITH_SECRET: {record.reference}")

    for verifier in (None, leaky_verifier):
        releases = CorpusReleases(
            [(bundle_dir / "environment", bundle_dir / "suite")],
            access=CorpusAccess(root=bundle_dir),
            verifier=verifier,
            verify_hosted_license=True,
        )
        try:
            # Observations on EVERY split (train and test) must strip EXIF and NEVER leak reference.
            for obs_split in ("train", "test"):
                ep_obs = releases.open_episode(
                    sealed.suite.name, split=obs_split, index=0, task=None
                )
                wire_blob = json.dumps(ep_obs.blocks)
                for canary in canaries:
                    assert canary not in wire_blob
                parts = from_wire(ep_obs.blocks)
                assert isinstance(parts[0], Media) and parts[0].kind == "image"
                img_media = parts[0]
                assert exif_secret.encode("ascii") not in img_media.data
                assert len(Image.open(io.BytesIO(img_media.data)).getexif()) == 0
                ep_obs.close()

            # Held-out test split MUST NEVER leak reference in world_state or provenance!
            ep = releases.open_episode(sealed.suite.name, split="test", index=0, task=None)
            ep.set_answer("model guess")
            dec = releases.grade(ep)
            if verifier is leaky_verifier:
                assert dec.status == Status.ERRORED
                assert dec.failure_code == "verifier_failed"
            assert dec.provenance is not None
            ws = dec.provenance["world_state"]
            assert ws["corpus_episode"]["reference_redacted"] is True
            assert "reference" not in ws["corpus_episode"]
            decision_blob = json.dumps(
                {
                    "failure_detail": dec.failure_detail,
                    "provenance": dec.provenance,
                }
            )
            for canary in canaries:
                assert canary not in decision_blob, (
                    "reference canary leaked into test decision provenance or world_state"
                )

            # Even on train split, a crashing verifier MUST NEVER leak reference!
            if verifier is leaky_verifier:
                ep_tr = releases.open_episode(sealed.suite.name, split="train", index=0, task=None)
                ep_tr.set_answer("model guess")
                dec_tr = releases.grade(ep_tr)
                assert dec_tr.status == Status.ERRORED
                assert dec_tr.failure_code == "verifier_failed"
                assert dec_tr.provenance is not None
                assert dec_tr.provenance["world_state"]["corpus_episode"]["reference_redacted"] is True
                assert "reference" not in dec_tr.provenance["world_state"]["corpus_episode"]
                err_blob = json.dumps(
                    {
                        "failure_detail": dec_tr.failure_detail,
                        "provenance": dec_tr.provenance,
                    }
                )
                for canary in canaries:
                    assert canary not in err_blob
        finally:
            releases.close()


def test_audio_wav_list_metadata_stripped_on_observation(tmp_path: Path) -> None:
    spec = SynthSpec(
        modality="speech_asr",
        domain="clinic_asr",
        count=4,
        seed=11,
        tts_backend="kokoro_onnx",
    )
    wav_secret = "WAV_LIST_CANARY_424242"
    raw_wav = _make_wav_with_secret_list(wav_secret)

    rows = [
        SynthRow(
            row_key=f"asr:d{i}:0",
            doc_id=f"d{i}",
            split="test" if i == 3 else "train",
            family="transcription",
            language="en_us",
            script="Latn",
            prompt="Transcribe audio.",
            reference_json=json.dumps(f"SECRET_SPOKEN_TEXT_{i}"),
            kind="text",
            verifier_id="asr_error_rate.v1",
            error_unit="wer",
            labels_json=json.dumps({"voice_id": "v_test" if i == 3 else "v_train"}),
            metadata_json=json.dumps({}),
            media_kind="audio",
            media_bytes=raw_wav,
            media_mime="audio/wav",
            sample_rate=16_000,
        )
        for i in range(4)
    ]
    rows_dir = tmp_path / "rows"
    bundle_dir = tmp_path / "bundle"
    write_synth_parquet(rows, rows_dir)
    sealed = seal_synthetic_corpus(spec, rows_dir, bundle_dir)

    releases = CorpusReleases(
        [(bundle_dir / "environment", bundle_dir / "suite")],
        access=CorpusAccess(root=bundle_dir),
        verify_hosted_license=True,
    )
    try:
        ep = releases.open_episode(sealed.suite.name, split="train", index=0, task=None)
        parts = from_wire(ep.blocks)
        assert isinstance(parts[0], Media) and parts[0].kind == "audio"
        audio_media = parts[0]
        assert wav_secret.encode("ascii") not in audio_media.data
        assert b"LIST" not in audio_media.data
        assert b"SECRET_SPOKEN_TEXT" not in audio_media.data
    finally:
        releases.close()


def test_cross_split_document_overlap_fails_closed_at_write_and_index(tmp_path: Path) -> None:
    img = _make_jpeg_with_secret_exif("IGNORE_TAG")
    row_train = SynthRow(
        row_key="k:train",
        doc_id="shared_doc_001",
        split="train",
        family="page_ocr",
        language="en",
        script="Latn",
        prompt="Read page.",
        reference_json=json.dumps("hello world"),
        kind="text",
        verifier_id="ocr_cer.v1",
        error_unit="cer",
        labels_json="{}",
        metadata_json="{}",
        media_kind="image",
        media_bytes=img,
        media_mime="image/jpeg",
    )
    row_test = SynthRow(
        row_key="k:test",
        doc_id="shared_doc_001",
        split="test",
        family="page_ocr",
        language="en",
        script="Latn",
        prompt="Read page.",
        reference_json=json.dumps("hello world"),
        kind="text",
        verifier_id="ocr_cer.v1",
        error_unit="cer",
        labels_json="{}",
        metadata_json="{}",
        media_kind="image",
        media_bytes=img,
        media_mime="image/jpeg",
    )

    # 1. write_synth_parquet refuses cross-split doc_id overlap immediately.
    with pytest.raises(ValueError, match="split isolation violation"):
        write_synth_parquet([row_train, row_test], tmp_path / "bad_write")

    # 2. Even if someone bypasses write_synth_parquet with raw PyArrow, index_corpus fails closed!
    raw_dir = tmp_path / "raw_overlap"
    raw_dir.mkdir()
    pq.write_table(
        pa.Table.from_pylist([row_train.to_record(), row_test.to_record()]),
        raw_dir / "overlap.parquet",
    )
    with pytest.raises(ReleaseError) as exc_info:
        index_corpus(SyntheticCorpusAdapter(), raw_dir, tmp_path / "idx_overlap")
    assert exc_info.value.code == "corpus_split_leak"


def test_public_label_matching_reference_fails_closed(tmp_path: Path) -> None:
    img = _make_jpeg_with_secret_exif("TAG")
    # Put a custom benign-named label whose value equals the reference answer -> must fail closed!
    leaking_row = SynthRow(
        row_key="k:leak:0",
        doc_id="doc_leak_0",
        split="train",
        family="mcq_vqa",
        language="en",
        script="Latn",
        prompt="Pick the chart type.",
        reference_json=json.dumps("stacked_bar"),
        kind="label",
        verifier_id="exact_match.v1",
        error_unit="",
        labels_json=json.dumps({"chart_style": "stacked_bar"}),
        metadata_json="{}",
        media_kind="image",
        media_bytes=img,
        media_mime="image/jpeg",
    )
    rows_dir = tmp_path / "label_leak"
    write_synth_parquet([leaking_row], rows_dir)

    with pytest.raises(ReleaseError) as exc_info:
        index_corpus(SyntheticCorpusAdapter(), rows_dir, tmp_path / "idx_label_leak")
    assert exc_info.value.code == "corpus_label_leak"


def test_held_out_test_template_separation_preserved_in_corpus_groups(tmp_path: Path) -> None:
    spec = SynthSpec(modality="ocr_document", domain="invoice", count=10, seed=19)
    doc_ids = [f"doc_{i:03d}" for i in range(10)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    img = _make_jpeg_with_secret_exif("CLEAN")

    rows: list[SynthRow] = []
    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]
        tmpl = "heldout_template_test" if split == "test" else "train_template_base"
        rows.append(
            SynthRow(
                row_key=f"r:{doc_id}",
                doc_id=doc_id,
                split=split,
                family="page_ocr",
                language="en",
                script="Latn",
                prompt="Transcribe text.",
                reference_json=json.dumps(f"Doc content {i}"),
                kind="text",
                verifier_id="ocr_cer.v1",
                error_unit="cer",
                labels_json=json.dumps({"template_family": tmpl}),
                metadata_json="{}",
                media_kind="image",
                media_bytes=img,
                media_mime="image/jpeg",
            )
        )
    rows_dir = tmp_path / "rows"
    out_dir = tmp_path / "bundle"
    write_synth_parquet(rows, rows_dir)
    sealed = seal_synthetic_corpus(spec, rows_dir, out_dir)

    train_templates = {
        g.labels.get("template_family") for g in sealed.document.groups if g.split == "train"
    }
    test_templates = {
        g.labels.get("template_family") for g in sealed.document.groups if g.split == "test"
    }
    assert train_templates == {"train_template_base"}
    assert test_templates == {"heldout_template_test"}
    assert train_templates.isdisjoint(test_templates)


def test_written_form_and_secret_metadata_keys_stripped_from_sqlite_tasks(tmp_path: Path) -> None:
    spec = SynthSpec(
        modality="speech_asr",
        domain="clinic_asr",
        count=4,
        seed=73,
        tts_backend="kokoro_onnx",
    )
    raw_wav = _make_wav_with_secret_list("CLEAN_LIST")

    canaries = {
        "written_form": "SECRET_WRITTEN_FORM_2025_01_22_AT_9_05_AM",
        "transcript": "SECRET_TRANSCRIPT_CANARY_ALPHA",
        "ground_truth": "SECRET_GROUND_TRUTH_CANARY_BETA",
        "solution": "SECRET_SOLUTION_CANARY_GAMMA",
        "target_word": "SECRET_TARGET_WORD_DELTA",
        "nested_written": "SECRET_NESTED_WRITTEN_FORM_EPSILON",
    }

    rows = [
        SynthRow(
            row_key=f"asr:wf_{i}:0",
            doc_id=f"wf_{i}",
            split="test" if i == 3 else "train",
            family="transcription",
            language="en_us",
            script="Latn",
            prompt="Transcribe the audio.",
            reference_json=json.dumps(f"spoken form utterance number {i}"),
            kind="text",
            verifier_id="asr_error_rate.v1",
            error_unit="wer",
            labels_json=json.dumps(
                {
                    "voice_id": "v_test" if i == 3 else "v_train",
                    "written_form": canaries["written_form"],
                    "transcript": canaries["transcript"],
                    "target_word": canaries["target_word"],
                }
            ),
            metadata_json=json.dumps(
                {
                    "normalization": "nfc-whitespace.v1",
                    "tts_backend": "kokoro_onnx",
                    "written_form": canaries["written_form"],
                    "transcript": canaries["transcript"],
                    "ground_truth": canaries["ground_truth"],
                    "solution": canaries["solution"],
                    "target_word": canaries["target_word"],
                    "nested": [{"written_form": canaries["nested_written"]}],
                }
            ),
            media_kind="audio",
            media_bytes=raw_wav,
            media_mime="audio/wav",
            sample_rate=16_000,
        )
        for i in range(4)
    ]

    rows_dir = tmp_path / "wf_rows"
    bundle_dir = tmp_path / "wf_bundle"
    write_synth_parquet(rows, rows_dir)
    sealed = seal_synthetic_corpus(spec, rows_dir, bundle_dir)

    adapter = SyntheticCorpusAdapter()
    for idx, shard in enumerate(sealed.document.shards):
        gz_path = bundle_dir / shard.path
        db_path = tmp_path / f"wf_check_{idx}.sqlite"
        db_path.write_bytes(gzip.decompress(gz_path.read_bytes()))
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            task_rows = conn.execute("SELECT * FROM tasks").fetchall()
            assert task_rows
            for tr in task_rows:
                blob = json.dumps(tr)
                assert "written_form" not in blob
                for secret_val in canaries.values():
                    assert secret_val not in blob
        finally:
            conn.close()

        reader = ShardReader(db_path)
        for offset in range(shard.count):
            indexed_task = reader.read_task(shard.first + offset)
            assert "written_form" not in indexed_task.metadata
            assert "transcript" not in indexed_task.metadata
            assert "ground_truth" not in indexed_task.metadata
            assert "solution" not in indexed_task.metadata
            assert "target_word" not in indexed_task.metadata
            pgm = json.dumps(adapter.post_grade_metadata(indexed_task))
            for secret_val in canaries.values():
                assert secret_val not in pgm


def test_corpus_episode_field_matches_redacted_on_test_and_blind(tmp_path: Path) -> None:
    spec = SynthSpec(modality="ocr_document", domain="invoice", count=4, seed=91)
    img = _make_jpeg_with_secret_exif("CLEAN")
    secret_vendor = "SECRET_TEST_VENDOR_CANARY_999"
    secret_total = "9876.54"

    rows = [
        SynthRow(
            row_key=f"docf:{i}",
            doc_id=f"docf_{i}",
            split="test" if i == 3 else "train",
            family="document_extraction",
            language="en",
            script="Latn",
            prompt="Extract vendor and total as JSON.",
            reference_json=json.dumps(
                {"vendor": secret_vendor if i == 3 else f"TrainVendor_{i}", "total": secret_total if i == 3 else "10.00"}
            ),
            kind="fields",
            verifier_id="document_fields.v1",
            error_unit="",
            labels_json=json.dumps({"difficulty": "medium"}),
            metadata_json=json.dumps({"field_types": {"vendor": "string", "total": "currency"}}),
            media_kind="image",
            media_bytes=img,
            media_mime="image/jpeg",
        )
        for i in range(4)
    ]
    rows_dir = tmp_path / "fm_rows"
    bundle_dir = tmp_path / "fm_bundle"
    write_synth_parquet(rows, rows_dir)
    sealed = seal_synthetic_corpus(spec, rows_dir, bundle_dir)

    releases = CorpusReleases(
        [(bundle_dir / "environment", bundle_dir / "suite")],
        access=CorpusAccess(root=bundle_dir),
        verify_hosted_license=True,
    )
    try:
        # Test split: field_matches MUST contain booleans only and ZERO secret reference values!
        ep_test = releases.open_episode(sealed.suite.name, split="test", index=0, task=None)
        ep_test.set_answer(json.dumps({"vendor": "Wrong", "total": "0.00"}))
        dec_test = releases.grade(ep_test)
        assert dec_test.provenance is not None
        ws_test = dec_test.provenance["world_state"]
        ce_test = ws_test["corpus_episode"]
        assert ce_test["reference_redacted"] is True
        assert "reference" not in ce_test
        assert isinstance(ce_test["media_artifact_id"], str)
        served_test_media = from_wire(ep_test.blocks)[0]
        assert isinstance(served_test_media, Media)
        assert ce_test["media_artifact_id"] == (
            f"sha256:{hashlib.sha256(served_test_media.data).hexdigest()}"
        )
        assert ce_test["media_mime"] == served_test_media.mime_type
        assert ce_test["field_matches"]
        for fm in ce_test["field_matches"]:
            assert set(fm.keys()) == {"field", "matched"}
            assert isinstance(fm["matched"], bool)
        ws_blob = json.dumps(ws_test)
        assert secret_vendor not in ws_blob
        assert secret_total not in ws_blob

        # Train split: field_matches includes expected values and reference is populated.
        ep_train = releases.open_episode(sealed.suite.name, split="train", index=0, task=None)
        ep_train.set_answer(json.dumps({"vendor": "TrainVendor_0", "total": "10.00"}))
        dec_train = releases.grade(ep_train)
        assert dec_train.provenance is not None
        ce_train = dec_train.provenance["world_state"]["corpus_episode"]
        assert ce_train["reference_redacted"] is False
        assert isinstance(ce_train["reference"], dict)
        assert ce_train["field_matches"]
        assert all("expected" in fm for fm in ce_train["field_matches"])
    finally:
        releases.close()
