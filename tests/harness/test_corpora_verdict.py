"""Tests for corpus verdict language routing (D1) and Kannada/CER reward_unit support."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from fi.alk.harness.corpora import get_adapter, load_corpus_suite, seal_corpus_suite
from fi.alk.harness.corpora.licenses import license_text_sha256
from fi.alk.harness.corpora.manifest import (
    CorpusDocument,
    CorpusLicense,
    CorpusSummary,
    Group,
    IndexShard,
    SourceFile,
    compute_corpus_snapshot,
)
from fi.alk.harness.corpora.verdict import (
    CER_LANGUAGES,
    PredictionRecord,
    error_unit_for,
    text_error_rate,
)

UNSPACED_CER_LANGUAGES: tuple[str, ...] = (
    "cmn_hans_cn",
    "yue_hant_hk",
    "ja_jp",
    "th_th",
    "lo_la",
    "my_mm",
    "km_kh",
)


def test_japanese_routes_to_cer() -> None:
    """D1: FLEURS Japanese code is ``ja_jp`` (CER); stale typo ``jpn_jp`` must NOT be aliased."""
    assert error_unit_for("ja_jp") == "cer"
    assert error_unit_for("  JA_JP ") == "cer"
    assert error_unit_for("jpn_jp") == "wer"
    assert "ja_jp" in CER_LANGUAGES
    assert "jpn_jp" not in CER_LANGUAGES
    assert CER_LANGUAGES == frozenset(UNSPACED_CER_LANGUAGES)


@pytest.mark.parametrize("language", UNSPACED_CER_LANGUAGES)
def test_all_seven_unspaced_languages_route_to_cer(language: str) -> None:
    assert error_unit_for(language) == "cer"
    assert error_unit_for(language, reward_unit="script") == "cer"
    assert error_unit_for(language, reward_unit="cer") == "cer"


@pytest.mark.parametrize("language", ["kn_in", "en_us", "hi_in", "fr_fr", "jpn_jp", None])
def test_spaced_languages_default_to_wer_and_override_to_cer(language: str | None) -> None:
    assert error_unit_for(language) == "wer"
    assert error_unit_for(language, reward_unit="script") == "wer"
    assert error_unit_for(language, reward_unit="cer") == "cer"


def test_invalid_reward_unit_raises() -> None:
    with pytest.raises(ValueError, match="Unknown reward_unit"):
        error_unit_for("kn_in", reward_unit="wer")  # type: ignore[arg-type]


def test_text_error_rate_kannada_and_english_cer_override() -> None:
    # Kannada (kn_in): fixing 1 character in a 2-word string changes WER by 0.5, CER by 1/12.
    ref_kn = "ಬೆಂಗಳೂರು ನಗರ"
    pred_kn = "ಬೆಂಗಳೂರ ನಗರ"  # 1 char deleted in first word
    wer_rate, wer_unit = text_error_rate(pred_kn, ref_kn, "kn_in", reward_unit="script")
    cer_rate, cer_unit = text_error_rate(pred_kn, ref_kn, "kn_in", reward_unit="cer")
    assert wer_unit == "wer"
    assert wer_rate == pytest.approx(0.5)
    assert cer_unit == "cer"
    assert cer_rate == pytest.approx(1.0 / len(ref_kn))
    assert cer_rate < wer_rate

    # English (en_us): reward_unit="cer" preserves single spaces so removing spaces counts as error.
    en_rate_wer, en_u_wer = text_error_rate("hello wrld", "hello world", "en_us")
    assert en_u_wer == "wer"
    assert en_rate_wer == pytest.approx(0.5)

    en_rate_cer, en_u_cer = text_error_rate("hello wrld", "hello world", "en_us", reward_unit="cer")
    assert en_u_cer == "cer"
    assert en_rate_cer == pytest.approx(1.0 / len("hello world"))

    en_no_space_cer, _ = text_error_rate("helloworld", "hello world", "en_us", reward_unit="cer")
    assert en_no_space_cer == pytest.approx(1.0 / len("hello world"))

    # Japanese (ja_jp) uses CER without spaces by default; typo jpn_jp routes to WER.
    ja_rate, ja_unit = text_error_rate("東京 は 晴れ", "東京は晴れ", "ja_jp")
    assert ja_unit == "cer"
    assert ja_rate == pytest.approx(0.0)

    typo_rate, typo_unit = text_error_rate("東京 は 晴れ", "東京は晴れ", "jpn_jp")
    assert typo_unit == "wer"
    assert typo_rate > 0.0

    # Empty reference cannot define a rate.
    with pytest.raises(ValueError, match="empty"):
        text_error_rate("hello", "   ", "en_us")


def test_prediction_record_reward_unit_and_public_payload() -> None:
    rec = PredictionRecord(
        task="snap.test.kn_in.transcription.0",
        family="transcription",
        language="kn_in",
        script="Knda",
        answer="ಬೆಂಗಳೂರ",
        kind="text",
        reference="SECRET_REF_KN",
        error_unit="wer",
        reward_unit="cer",
    )
    assert rec.effective_error_unit() == "cer"
    pub = rec.to_public_episode_dict()
    assert pub["reward_unit"] == "cer"
    assert "SECRET_REF_KN" not in str(pub)

    rec_default = PredictionRecord(
        task="snap.test.kn_in.transcription.1",
        family="transcription",
        language="kn_in",
        script="Knda",
        answer="ಬೆಂಗಳೂರ",
        kind="text",
        reference="SECRET_REF_KN",
    )
    assert rec_default.reward_unit == "script"
    assert rec_default.effective_error_unit() == "wer"


def test_fleurs_adapter_routes_ja_jp_to_cer_and_jpn_jp_to_wer() -> None:
    adapter = get_adapter("fleurs")
    base_row: dict[str, Any] = {
        "row_key": "rk-1",
        "id": "101",
        "split": "train",
        "transcription": "こんにちは",
        "raw_transcription": "こんにちは",
    }

    ja_tasks, _ = adapter.tasks({**base_row, "lang": "ja_jp"}, source_file=0, row_group=0, row_offset=0)
    ja_tx = next(t for t in ja_tasks if t.family == "transcription")
    assert ja_tx.metadata["error_unit"] == "cer"

    typo_tasks, _ = adapter.tasks({**base_row, "lang": "jpn_jp"}, source_file=0, row_group=0, row_offset=0)
    typo_tx = next(t for t in typo_tasks if t.family == "transcription")
    assert typo_tx.metadata["error_unit"] == "wer"


def test_corpus_summary_reward_unit_manifest_roundtrip(tmp_path: Path) -> None:
    lic = CorpusLicense(
        spdx="CC-BY-4.0",
        commercial_use=True,
        text_sha256=license_text_sha256("CC-BY-4.0"),
        attribution="Google FLEURS dataset contributors (CC BY 4.0)",
    )
    group = Group(
        key="kn_in.transcription",
        split="test",
        labels={"family": "transcription", "language": "kn_in"},
        count=2,
    )
    snapshot = "a" * 64

    # 1. Backward compatibility: legacy JSON without reward_unit defaults cleanly to "script".
    legacy_payload = {
        "snapshot": snapshot,
        "adapter": "fleurs",
        "adapter_version": 1,
        "license": lic.model_dump(mode="json"),
        "verifier_id": "exact_match.v1",
        "evaluation_only": False,
        "cost_mode": "add",
        "hide_task_identity": False,
        "groups": [group.model_dump(mode="json")],
        "blind_count": 0,
    }
    legacy_summary = CorpusSummary.model_validate(legacy_payload)
    assert legacy_summary.reward_unit == "script"

    # 2. Explicit reward_unit="cer" round-trips cleanly.
    cer_summary = CorpusSummary.model_validate({**legacy_payload, "reward_unit": "cer"})
    assert cer_summary.reward_unit == "cer"
    assert CorpusSummary.model_validate(cer_summary.model_dump(mode="json")).reward_unit == "cer"

    # 3. Invalid reward_unit rejected by Pydantic strict validation.
    with pytest.raises(ValidationError):
        CorpusSummary.model_validate({**legacy_payload, "reward_unit": "wer"})

    # 4. Full seal -> load round-trip preserves reward_unit="cer" inside sealed suite.json.
    shard = IndexShard(
        group=0,
        first=0,
        count=2,
        path="shards/g0_0.sqlite.gz",
        size=10,
        sha256="b" * 64,
    )
    source = SourceFile(path="fleurs.parquet", size=100, sha256="c" * 64)
    doc = CorpusDocument(
        snapshot="0" * 64,
        adapter="fleurs",
        adapter_version=1,
        split_rule="published-sentence-id",
        groups=[group],
        shards=[shard],
        sources=[source],
    )
    doc = doc.model_copy(update={"snapshot": compute_corpus_snapshot(doc)})

    suite_dir = tmp_path / "suite_cer"
    sealed = seal_corpus_suite(
        suite_dir,
        name="fleurs_kn_cer",
        environment_digest="sha256:" + ("1" * 64),
        corpus_doc=doc,
        license_info=lic,
        verifier_id="exact_match.v1",
        blind_handles=[],
        proofs={"engine": "corpus_index", "document_overlap": 0, "blind_load_failures": 0},
        attribution_text="FLEURS CC-BY-4.0",
        hosted=True,
        reward_unit="cer",
    )
    assert sealed.corpus.reward_unit == "cer"

    loaded_suite, _, _ = load_corpus_suite(suite_dir, verify_hosted_license=True)
    assert loaded_suite.corpus.reward_unit == "cer"


def test_corpus_releases_threads_reward_unit_cer_into_kannada_grading(tmp_path: Path) -> None:
    """P2-8: sealed reward_unit='cer' threads through CorpusReleases into PredictionRecord & Kannada CER grading."""
    import json
    import struct

    import numpy as np
    import pyarrow as pa
    import pyarrow.parquet as pq

    from fi.alk.harness.corpora import CorpusAccess, CorpusReleases, index_corpus
    from fi.alk.harness.corpora import manifest as manifest_mod
    from fi.alk.harness.corpora import verdict as verdict_mod
    from fi.alk.harness.terminal_verdict import Decision, Status

    # Single source of truth for RewardUnit (no duplicate Literal definition in manifest.py)
    assert manifest_mod.RewardUnit is verdict_mod.RewardUnit

    # Build a minimal valid float32 WAV + Kannada (kn_in) FLEURS Parquet
    sample_rate = 16000
    n_frames = 8000
    t = np.linspace(0.0, 0.5, n_frames, dtype=np.float32)
    pcm = (0.2 * np.sin(2.0 * np.pi * 440.0 * t)).astype("<f4").tobytes()
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 3, 1, sample_rate, sample_rate * 4, 4, 32)
    data_chunk = struct.pack("<4sI", b"data", len(pcm)) + pcm
    wav_bytes = struct.pack("<4sI4s", b"RIFF", 4 + len(fmt) + len(data_chunk), b"WAVE") + fmt + data_chunk

    ref_kn = "ಬೆಂಗಳೂರು ನಗರ"
    pred_kn = "ಬೆಂಗಳೂರ ನಗರ"  # 1 character deleted in first word

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "row_key": "kn_in:test:1",
                    "id": "1",
                    "lang": "kn_in",
                    "split": "test",
                    "transcription": ref_kn,
                    "raw_transcription": ref_kn,
                    "translation": "",
                    "target_lang": "",
                    "num_samples": n_frames,
                    "sample_rate": sample_rate,
                    "audio": wav_bytes,
                }
            ]
        ),
        src_dir / "fleurs_kn.parquet",
    )

    idx_dir = tmp_path / "idx"
    adapter = get_adapter("fleurs")
    report = index_corpus(adapter, src_dir, idx_dir)
    doc = report.document
    assert report.total_tasks >= 1

    env_dir = tmp_path / "env"
    env_dir.mkdir()
    env_digest = "sha256:" + ("2" * 64)
    (env_dir / "release.json").write_text(
        json.dumps({"name": "fleurs_kn_cer_env", "digest": env_digest}),
        encoding="utf-8",
    )

    suite_dir = tmp_path / "suite"
    seal_corpus_suite(
        suite_dir,
        name="fleurs_kn_cer_suite",
        environment_digest=env_digest,
        corpus_doc=doc,
        license_info=adapter.license(),
        verifier_id="cer_check.v1",
        blind_handles=[],
        proofs={"engine": "corpus_index", "document_overlap": 0, "blind_load_failures": 0},
        attribution_text=adapter.license().attribution,
        hosted=True,
        reward_unit="cer",
    )

    served_root = tmp_path / "served"
    served_root.mkdir()
    (served_root / "fleurs_kn.parquet").write_bytes((src_dir / "fleurs_kn.parquet").read_bytes())
    (served_root / "shards").mkdir()
    for p in (idx_dir / "shards").glob("*.sqlite.gz"):
        (served_root / "shards" / p.name).write_bytes(p.read_bytes())

    observed_records: list[PredictionRecord] = []

    def _cer_verifier(record: PredictionRecord) -> Decision:
        observed_records.append(record)
        rate, unit = text_error_rate(
            record.answer,
            str(record.reference),
            record.language,
            reward_unit=record.reward_unit,
        )
        assert unit == "cer"
        return Decision(status=Status.PASSED, score=max(0.0, 1.0 - rate))

    releases = CorpusReleases(
        [(env_dir, suite_dir)],
        access=CorpusAccess(root=served_root),
        verifier=_cer_verifier,
        verify_hosted_license=True,
    )
    try:
        ep = releases.open_episode("fleurs_kn_cer_env", split="test", index=0, task=None)
        ep.set_answer(pred_kn)
        decision = releases.grade(ep)
    finally:
        releases.close()

    assert len(observed_records) == 1
    rec = observed_records[0]
    assert rec.language == "kn_in"
    assert rec.reward_unit == "cer"
    assert rec.error_unit == "cer"
    assert rec.effective_error_unit() == "cer"
    assert decision.status is Status.PASSED
    assert decision.score == pytest.approx(1.0 - 1.0 / len(ref_kn))
    ep_obs = decision.provenance["world_state"]["episode"]
    assert ep_obs["reward_unit"] == "cer"
    assert ep_obs["error_unit"] == "cer"


# ---------------------------------------------------------------------------
# Wave 0: Honest Grader Fixes (critical fields, ASR normalization/multi-ref, multi-task)
# ---------------------------------------------------------------------------


def test_wave0_document_fields_critical_fields_and_verifier_config() -> None:
    import json

    from fi.alk.harness.corpora.verdict import (
        document_fields_verifier,
        document_fields_with_damage_verifier,
    )
    from fi.alk.harness.terminal_verdict import Status

    ref = {f"f{i}": f"val_{i}" for i in range(8)}
    ref["grand_total"] = "$1,250.00"
    ref["invoice_number"] = "INV-2026-0099"
    field_types = {"grand_total": "currency"}

    # 9/10 match (one non-critical field wrong), both critical fields match -> PASS at 0.9
    pred_non_critical_miss = dict(ref)
    pred_non_critical_miss["f0"] = "WRONG"
    rec_pass = PredictionRecord(
        task="w0.doc.1",
        family="fields",
        language="en",
        script="Latn",
        answer=json.dumps(pred_non_critical_miss),
        kind="fields",
        reference=ref,
        metadata={
            "field_types": field_types,
            "verifier_config": {
                "pass_threshold": 0.9,
                "critical_fields": ["grand_total", "invoice_number"],
            },
        },
    )
    dec_pass = document_fields_verifier(rec_pass)
    assert dec_pass.status is Status.PASSED
    assert dec_pass.score == pytest.approx(0.9)
    assert dec_pass.provenance["details"]["failed_critical_fields"] == []

    # 9/10 match, but critical field grand_total wrong -> MUST FAIL despite score == 0.9!
    pred_critical_miss = dict(ref)
    pred_critical_miss["grand_total"] = "$999.00"
    rec_fail = PredictionRecord(
        task="w0.doc.2",
        family="fields",
        language="en",
        script="Latn",
        answer=json.dumps(pred_critical_miss),
        kind="fields",
        reference=ref,
        metadata={
            "field_types": field_types,
            "verifier_config": {
                "pass_threshold": 0.9,
                "critical_fields": ["grand_total", "invoice_number"],
            },
        },
    )
    dec_fail = document_fields_verifier(rec_fail)
    assert dec_fail.status is Status.FAILED
    assert dec_fail.score == pytest.approx(0.9)
    assert dec_fail.provenance["details"]["failed_critical_fields"] == ["grand_total"]

    # Backwards compatibility: without pass_threshold, 9/10 fails (default 1.0).
    dec_default = document_fields_verifier(
        PredictionRecord(
            task="w0.doc.3",
            family="fields",
            language="en",
            script="Latn",
            answer=json.dumps(pred_non_critical_miss),
            kind="fields",
            reference=ref,
            metadata={"field_types": field_types},
        )
    )
    assert dec_default.status is Status.FAILED
    assert dec_default.score_threshold == pytest.approx(1.0)

    # Damage-aware verifier also enforces critical_fields on occluded fields!
    dmg_ref = dict(ref)
    dmg_ref["grand_total"] = None
    hallucinated_critical = dict(ref)
    hallucinated_critical["grand_total"] = "$1,250.00"
    dec_dmg_fail = document_fields_with_damage_verifier(
        PredictionRecord(
            task="w0.doc.4",
            family="fields",
            language="en",
            script="Latn",
            answer=json.dumps(hallucinated_critical),
            kind="fields",
            reference=dmg_ref,
            metadata={
                "occluded_fields": ["grand_total"],
                "verifier_config": {
                    "pass_threshold": 0.9,
                    "critical_fields": ["grand_total"],
                },
            },
        )
    )
    assert dec_dmg_fail.status is Status.FAILED
    assert dec_dmg_fail.provenance["details"]["failed_critical_fields"] == ["grand_total"]

    # Malformed critical_fields config errors loudly.
    dec_err = document_fields_verifier(
        PredictionRecord(
            task="w0.doc.5",
            family="fields",
            language="en",
            script="Latn",
            answer=json.dumps(ref),
            kind="fields",
            reference=ref,
            metadata={"critical_fields": "grand_total"},
        )
    )
    assert dec_err.status is Status.ERRORED


def test_wave0_asr_normalizer_transliteration_multi_ref_and_max_wer() -> None:
    from fi.alk.harness.corpora.verdict import (
        _transliterate_devanagari,
        asr_verifier,
        normalize_asr_text,
    )
    from fi.alk.harness.terminal_verdict import Status

    # 1. Time, currency, number-word equivalence
    assert normalize_asr_text("9:30 AM") == normalize_asr_text("nine thirty a m")
    assert normalize_asr_text("9:30 a.m.") == normalize_asr_text("nine thirty A M")
    assert normalize_asr_text("10:00 AM") == normalize_asr_text("ten A M")
    assert normalize_asr_text("2:05 PM") == normalize_asr_text("two oh five P M")
    assert normalize_asr_text("₹1,500") == normalize_asr_text("1500")
    assert normalize_asr_text("₹1,500") == normalize_asr_text("one thousand five hundred")

    # 2. Devanagari <-> Romanized Hinglish equivalence
    deva_hinglish = "मेरा order अभी तक deliver नहीं हुआ"
    roman_hinglish = "Mera order abhi tak deliver nahi hua"
    assert _transliterate_devanagari(deva_hinglish).lower() == roman_hinglish.lower()
    dec_hinglish = asr_verifier(
        PredictionRecord(
            task="w0.asr.hinglish",
            family="transcription",
            language="hi_in",
            script="Deva",
            answer=roman_hinglish,
            kind="text",
            reference=deva_hinglish,
        )
    )
    assert dec_hinglish.status is Status.PASSED
    assert dec_hinglish.score == pytest.approx(1.0)
    assert dec_hinglish.provenance["details"]["error_rate"] == pytest.approx(0.0)

    # 3. Multi-reference scoring picks best (lowest WER) match across canonical forms
    dec_multi = asr_verifier(
        PredictionRecord(
            task="w0.asr.multi",
            family="transcription",
            language="en_us",
            script="Latn",
            answer="Pay ₹1,500 at 9:30 AM please.",
            kind="text",
            reference={
                "reference": "Pay one thousand five hundred rupees at nine thirty A M please.",
                "written_form": "Pay ₹1,500 at 9:30 AM please.",
                "spoken_form": "Pay one thousand five hundred rupees at nine thirty A M please.",
            },
        )
    )
    assert dec_multi.status is Status.PASSED
    assert dec_multi.score == pytest.approx(1.0)
    assert dec_multi.provenance["details"]["references_evaluated"] == 2

    # 4. Default WER <= 0.10 pass rule + explicit verifier_config["max_wer"] override
    ref_12 = "please confirm my appointment for cardiology on tuesday morning at nine thirty"
    pred_11 = "please confirm my appointment for cardiology on tuesday morning at nine forty"
    # 1 word error in 12 words -> WER = 1/12 = 0.0833 <= 0.10 -> PASSED by default
    dec_wer_pass = asr_verifier(
        PredictionRecord(
            task="w0.asr.wer_pass",
            family="transcription",
            language="en_us",
            script="Latn",
            answer=pred_11,
            kind="text",
            reference=ref_12,
        )
    )
    assert dec_wer_pass.status is Status.PASSED
    assert dec_wer_pass.provenance["details"]["error_rate"] == pytest.approx(1.0 / 12.0)

    # Same prediction fails when caller enforces strict max_wer=0.0
    dec_wer_strict = asr_verifier(
        PredictionRecord(
            task="w0.asr.wer_strict",
            family="transcription",
            language="en_us",
            script="Latn",
            answer=pred_11,
            kind="text",
            reference=ref_12,
            metadata={"verifier_config": {"max_wer": 0.0}},
        )
    )
    assert dec_wer_strict.status is Status.FAILED


def test_wave0_grade_multi_task_and_multimodal_composite_verifier() -> None:
    import json

    from fi.alk.harness.corpora.verdict import (
        grade_multi_task,
        multimodal_composite_verifier,
        resolve_verifier,
    )
    from fi.alk.harness.terminal_verdict import Status

    assert resolve_verifier("multimodal_composite.v1") is multimodal_composite_verifier

    tasks = [
        {
            "task_id": "t_fields",
            "verifier_id": "document_fields.v1",
            "expected": {"plan": "Enterprise", "active_users": 42},
            "field_types": {"plan": "string", "active_users": "int"},
            "required": True,
        },
        {
            "task_id": "t_num",
            "verifier_id": "numeric_answer.v1",
            "expected": 100.0,
            "abs_tol": 1.0,
            "rel_tol": 0.06,
            "required": True,
        },
        {
            "task_id": "t_mcq",
            "verifier_id": "mcq_vqa.v1",
            "expected": "B",
            "required": True,
        },
    ]

    # All 3 tasks answered accurately (numeric 105 is within 6% rel_tol!) -> PASS
    full_answers = {
        "t_fields": {"plan": "Enterprise", "active_users": 42},
        "t_num": "105",
        "t_mcq": "B",
    }
    dec_all = grade_multi_task(tasks, full_answers)
    assert dec_all.status is Status.PASSED
    assert dec_all.score == pytest.approx(1.0)
    assert dec_all.provenance["details"]["passed_tasks"] == 3
    assert dec_all.provenance["details"]["task_count"] == 3

    # Answering ONLY task 0 MUST FAIL (proves tasks 1 and 2 are graded, not ignored!)
    only_task0 = {"t_fields": {"plan": "Enterprise", "active_users": 42}}
    dec_partial = multimodal_composite_verifier(
        PredictionRecord(
            task="w0.mm.1",
            family="multimodal",
            language="en",
            script="Latn",
            answer=json.dumps(only_task0),
            kind="text",
            reference={"tasks": tasks},
        )
    )
    assert dec_partial.status is Status.FAILED
    assert dec_partial.provenance["details"]["passed_tasks"] == 1
    assert dec_partial.score == pytest.approx(1.0 / 3.0)
    # Zero reference leakage in provenance
    assert "Enterprise" not in json.dumps(dec_partial.provenance)


# ---------------------------------------------------------------------------
# Round-1 Audit Regression Tests (P1-3, P1-5, P2-6, P2-7, P2-8, P2-10, P2-11)
# ---------------------------------------------------------------------------


def test_p1_3_and_p2_8_multitask_threshold_isolation_and_all_optional() -> None:
    """P1-3: parent pass_threshold must NOT weaken required sub-tasks.
    P2-8: all-optional multi-task with score 0 must NOT pass."""
    import json

    from fi.alk.harness.corpora.verdict import grade_multi_task
    from fi.alk.harness.materialized_runner import grade_materialized_response
    from fi.alk.harness.terminal_verdict import Status

    # P1-3 via grade_multi_task: parent pass_threshold=0.5, required document_fields has 1/2 wrong -> MUST FAIL!
    tasks = [
        {
            "task_id": "t_fields",
            "verifier_id": "document_fields.v1",
            "expected": {"a": "1", "b": "2"},
            "required": True,
        },
        {
            "task_id": "t_opt",
            "verifier_id": "exact_match.v1",
            "expected": "ok",
            "required": False,
        },
    ]
    dec = grade_multi_task(
        tasks,
        {"t_fields": {"a": "1", "b": "WRONG"}, "t_opt": "ok"},
        pass_threshold=0.5,
        base_metadata={"pass_threshold": 0.5, "verifier_config": {"pass_threshold": 0.5}},
    )
    assert dec.status is Status.FAILED
    assert dec.provenance["details"]["tasks"][0]["passed"] is False

    # P1-3 via materialized_runner.grade_materialized_response
    mat_grade = grade_materialized_response(
        {
            "scenario_key": "mt_p1_3",
            "verifier_id": "document_fields.v1",
            "metadata": {"pass_threshold": 0.5, "verifier_config": {"pass_threshold": 0.5}},
        },
        {
            "verifier_id": "document_fields.v1",
            "verifier_config": {"pass_threshold": 0.5},
            "tasks": [
                {
                    "task_id": "req_fields",
                    "verifier_id": "document_fields.v1",
                    "fields": {"a": "1", "b": "2"},
                    "required": True,
                },
                {
                    "task_id": "opt_exact",
                    "verifier_id": "exact_match.v1",
                    "reference": "ok",
                    "required": False,
                },
            ],
        },
        answer=json.dumps({"req_fields": {"a": "1", "b": "WRONG"}, "opt_exact": "ok"}),
    )
    assert mat_grade.graded is True
    assert mat_grade.passed is False

    # P2-8: all-optional multi-task with score 0 MUST FAIL in both paths
    all_opt_tasks = [
        {
            "task_id": "opt_1",
            "verifier_id": "exact_match.v1",
            "expected": "YES",
            "required": False,
        }
    ]
    dec_opt = grade_multi_task(all_opt_tasks, {"opt_1": "NO"})
    assert dec_opt.status is Status.FAILED
    mat_opt = grade_materialized_response(
        {"scenario_key": "mt_opt", "verifier_id": "exact_match.v1"},
        {
            "verifier_id": "exact_match.v1",
            "tasks": [
                {
                    "task_id": "opt_1",
                    "verifier_id": "exact_match.v1",
                    "reference": "YES",
                    "required": False,
                }
            ],
        },
        answer=json.dumps({"opt_1": "NO"}),
    )
    assert mat_opt.passed is False


def test_p1_5_and_p2_6_hindi_devanagari_same_script_and_asr_normalization() -> None:
    """P1-5: Same-script Devanagari contrasts must never collapse; cross-script Hinglish still works.
    P2-6: Thousands commas, negative signs, and o'clock times normalize cleanly."""
    from fi.alk.harness.corpora.verdict import asr_verifier, normalize_asr_text
    from fi.alk.harness.terminal_verdict import Status

    # P1-5: Same-script Hindi vowel-length & retroflex/dental contrasts MUST NOT match!
    for wrong, ref in (("दीन", "दिन"), ("टाल", "ताल"), ("डाल", "दाल"), ("बाण", "बान")):
        assert normalize_asr_text(wrong) != normalize_asr_text(ref)
        dec = asr_verifier(
            PredictionRecord(
                task="p1_5.deva",
                family="transcription",
                language="hi",
                script="Deva",
                answer=wrong,
                kind="text",
                reference=ref,
            )
        )
        assert dec.status is Status.FAILED
        assert (dec.score or 0.0) < 1.0

    # Same-script exact Devanagari match STILL passes with 1.0!
    dec_same_ok = asr_verifier(
        PredictionRecord(
            task="p1_5.deva.ok",
            family="transcription",
            language="hi",
            script="Deva",
            answer="दिन",
            kind="text",
            reference="दिन",
        )
    )
    assert dec_same_ok.status is Status.PASSED
    assert dec_same_ok.score == pytest.approx(1.0)

    # Cross-script Devanagari <-> Romanized Hinglish STILL passes with 1.0!
    dec_cross = asr_verifier(
        PredictionRecord(
            task="p1_5.cross",
            family="transcription",
            language="hi_in",
            script="Deva",
            answer="Mera order abhi tak deliver nahi hua",
            kind="text",
            reference="मेरा order अभी तक deliver नहीं हुआ",
        )
    )
    assert dec_cross.status is Status.PASSED
    assert dec_cross.score == pytest.approx(1.0)

    # P2-6: non-thousands commas, negative signs, and bare o'clock times
    assert normalize_asr_text("10,20") == "10 20"
    assert normalize_asr_text("10,20") != "1020"
    assert normalize_asr_text("₹1,25,000") == "125000"
    assert normalize_asr_text("-5") == "-5"
    assert normalize_asr_text("-5") != normalize_asr_text("5")
    assert normalize_asr_text("9:00") == normalize_asr_text("nine")


def test_p2_7_p2_10_p2_11_table_qa_non_leak_critical_typos_and_spoken_codes() -> None:
    """P2-10: table_qa labels cells by index (no row-label leak).
    P2-11: misspelled critical_fields errors loudly.
    P2-7: alphanumeric codes reject digit-only matches; +91 phone prefix accepted."""
    import json

    from fi.alk.harness.corpora._verdict_speech import spoken_entities_verifier
    from fi.alk.harness.corpora._verdict_vqa import table_qa_verifier
    from fi.alk.harness.corpora.verdict import (
        document_fields_verifier,
        document_fields_with_damage_verifier,
    )
    from fi.alk.harness.terminal_verdict import Status

    # P2-10: table_qa must NOT expose sensitive row labels in details even on invalid JSON
    dec_table = table_qa_verifier(
        PredictionRecord(
            task="p2_10.table",
            family="table_qa",
            language="en",
            script="Latn",
            answer="not json at all",
            kind="table",
            reference=[
                {"Patient": "SECRET_PATIENT_ALPHA", "Dosage": "25mg"},
                {"Patient": "SECRET_PATIENT_BETA", "Dosage": "50mg"},
            ],
        )
    )
    assert dec_table.status is Status.FAILED
    blob = json.dumps(dec_table.provenance or {})
    assert "SECRET_PATIENT_ALPHA" not in blob
    assert "SECRET_PATIENT_BETA" not in blob
    assert "row_0::col_0" in blob

    # P2-11: misspelled critical_fields returns ERRORED across all 3 structured verifiers
    for verifier_fn in (
        document_fields_verifier,
        document_fields_with_damage_verifier,
        spoken_entities_verifier,
    ):
        dec_typo = verifier_fn(
            PredictionRecord(
                task="p2_11.typo",
                family="document_fields",
                language="en",
                script="Latn",
                answer=json.dumps({"total": "100"}),
                kind="fields",
                reference={"total": "100"},
                metadata={"critical_fields": ["totla_typo"]},
            )
        )
        assert dec_typo.status is Status.ERRORED

    # P2-7: alphanumeric code must NOT match digits-only answer; +91 phone prefix matches 10-digit ref
    dec_code_bad = spoken_entities_verifier(
        PredictionRecord(
            task="p2_7.code",
            family="spoken_entities",
            language="en-IN",
            script="Latn",
            answer=json.dumps({"account_code": "7 9"}),
            kind="fields",
            reference={"account_code": "AB7C9"},
        )
    )
    assert dec_code_bad.status is Status.FAILED

    dec_phone_ok = spoken_entities_verifier(
        PredictionRecord(
            task="p2_7.phone",
            family="spoken_entities",
            language="en-IN",
            script="Latn",
            answer=json.dumps({"phone": "+91 98765 43210"}),
            kind="fields",
            reference={"phone": "9876543210"},
        )
    )
    assert dec_phone_ok.status is Status.PASSED


def test_p1_5_and_r2_p2_4_hindi_asr_devanagari_minimal_pair_and_mixed_hinglish() -> None:
    """P1-5: Devanagari-only prediction against multi-ref {reference, romanized_form} skips
    Latin-only romanized_form so दीन vs दिन FAILS (0.0).
    R2-P2-4: Mixed-script Hinglish matches both Devanagari-only and Romanized references."""
    from fi.alk.harness.corpora.verdict import asr_verifier
    from fi.alk.harness.terminal_verdict import Status

    # P1-5: Devanagari minimal pair must FAIL even when romanized_form="din" is present!
    dec_minimal_fail = asr_verifier(
        PredictionRecord(
            task="p1_5.minimal_pair",
            family="transcription",
            language="hi",
            script="Deva",
            answer="दीन",
            kind="text",
            reference={"reference": "दिन", "romanized_form": "din"},
        )
    )
    assert dec_minimal_fail.status is Status.FAILED
    assert dec_minimal_fail.score == pytest.approx(0.0)

    # Exact Devanagari still PASSES (1.0)
    dec_minimal_pass = asr_verifier(
        PredictionRecord(
            task="p1_5.minimal_pair_ok",
            family="transcription",
            language="hi",
            script="Deva",
            answer="दिन",
            kind="text",
            reference={"reference": "दिन", "romanized_form": "din"},
        )
    )
    assert dec_minimal_pass.status is Status.PASSED
    assert dec_minimal_pass.score == pytest.approx(1.0)

    # R2-P2-4: Mixed-script Hinglish vs Devanagari-only reference -> PASS (1.0)
    dec_mixed_deva = asr_verifier(
        PredictionRecord(
            task="r2_p2_4.mixed_vs_deva",
            family="transcription",
            language="hi",
            script="Deva",
            answer="mera नाम ram है",
            kind="text",
            reference="मेरा नाम राम है",
        )
    )
    assert dec_mixed_deva.status is Status.PASSED
    assert dec_mixed_deva.score == pytest.approx(1.0)

    # R2-P2-4: Mixed-script Hinglish vs Romanized reference -> PASS (1.0)
    dec_mixed_roman = asr_verifier(
        PredictionRecord(
            task="r2_p2_4.mixed_vs_roman",
            family="transcription",
            language="hi",
            script="Deva",
            answer="मेरा order अभी तक deliver नहीं हुआ",
            kind="text",
            reference={
                "reference": "मेरा ऑर्डर अभी तक डिलीवर नहीं हुआ",
                "romanized_form": "mera order abhi tak deliver nahi hua",
            },
        )
    )
    assert dec_mixed_roman.status is Status.PASSED
    assert dec_mixed_roman.score == pytest.approx(1.0)

    # R2-P2-4: Devanagari-only prediction vs mixed-script reference -> PASS (1.0)
    dec_deva_vs_mixed = asr_verifier(
        PredictionRecord(
            task="r2_p2_4.deva_vs_mixed",
            family="transcription",
            language="hi",
            script="Deva",
            answer="मेरा नाम राम है",
            kind="text",
            reference="mera नाम ram है",
        )
    )
    assert dec_deva_vs_mixed.status is Status.PASSED
    assert dec_deva_vs_mixed.score == pytest.approx(1.0)


def test_r2_p2_3_grade_multi_task_strips_parent_critical_and_occluded_fields() -> None:
    """R2-P2-3: Parent critical_fields/occluded_fields must not leak into sub-tasks and cause ERRORED."""
    from fi.alk.harness.corpora.verdict import grade_multi_task
    from fi.alk.harness.terminal_verdict import Status

    dec = grade_multi_task(
        tasks=[
            {
                "task_id": "t0",
                "verifier_id": "document_fields.v1",
                "expected": {"a": "10", "b": "20"},
            },
            {
                "task_id": "t1",
                "verifier_id": "document_fields.v1",
                "expected": {"c": "30", "d": "40"},
                "critical_fields": ["c"],
            },
        ],
        answers={"t0": {"a": "10", "b": "20"}, "t1": {"c": "30", "d": "40"}},
        base_metadata={
            "critical_fields": ["parent_only_field"],
            "occluded_fields": ["parent_occluded"],
            "verifier_config": {
                "pass_threshold": 0.5,
                "critical_fields": ["parent_only_field"],
                "occluded_fields": ["parent_occluded"],
            },
        },
    )
    assert dec.status is Status.PASSED
    assert dec.score == pytest.approx(1.0)

    # Sub-task's OWN critical_fields ("c") is still strictly enforced!
    dec_sub_fail = grade_multi_task(
        tasks=[
            {
                "task_id": "t0",
                "verifier_id": "document_fields.v1",
                "expected": {"a": "10", "b": "20"},
            },
            {
                "task_id": "t1",
                "verifier_id": "document_fields.v1",
                "expected": {"c": "30", "d": "40"},
                "pass_threshold": 0.5,
                "critical_fields": ["c"],
            },
        ],
        answers={"t0": {"a": "10", "b": "20"}, "t1": {"c": "WRONG", "d": "40"}},
        base_metadata={"critical_fields": ["parent_only_field"]},
    )
    assert dec_sub_fail.status is Status.FAILED


def test_r3_p1_1_mixed_script_asr_preserves_devanagari_minimal_pairs_and_digits() -> None:
    """R3-P1-1: Adding ASCII/Latin tokens must never bypass Devanagari minimal pairs."""
    from fi.alk.harness.corpora.verdict import PredictionRecord, asr_verifier
    from fi.alk.harness.terminal_verdict import Status

    def _grade(pred: str, ref: object, **extra: object):
        rec = PredictionRecord(
            task="r3_p1_1",
            family="transcription",
            language="hi",
            script="Deva",
            answer=pred,
            kind="text",
            reference=ref,
            error_unit=extra.get("error_unit"),  # type: ignore[arg-type]
        )
        return asr_verifier(rec)

    # 1. Mixed-script pred with Devanagari vowel error MUST FAIL (even without romanized_form)
    d1 = _grade("aaj दीन", "आज दिन")
    assert d1.status is Status.FAILED
    assert d1.provenance["details"]["error_rate"] == pytest.approx(0.5)

    # 2. Same with romanized_form present: Latin-only ref is skipped when pred has Devanagari
    d2 = _grade("aaj दीन", {"reference": "आज दिन", "romanized_form": "aaj din"})
    assert d2.status is Status.FAILED
    assert d2.provenance["details"]["error_rate"] == pytest.approx(0.5)

    # 3. Anusvara contrast ("नही" vs "नहीं") still fails when paired with Latin word
    d3 = _grade("aaj नही", "आज नहीं")
    assert d3.status is Status.FAILED
    assert d3.provenance["details"]["error_rate"] == pytest.approx(0.5)

    # 3b. Hinglish loanword matches romanized_form while Devanagari error ("नही" vs "नहीं") STILL fails!
    d3b = _grade(
        "मेरा order अभी तक deliver नही हुआ",
        {
            "reference": "मेरा ऑर्डर अभी तक डिलीवर नहीं हुआ",
            "romanized_form": "mera order abhi tak deliver nahi hua",
        },
    )
    assert d3b.status is Status.FAILED
    assert d3b.provenance["details"]["error_rate"] == pytest.approx(1.0 / 7.0)

    # 4. CER mode also preserves Devanagari minimal pair inside mixed-script utterance
    d4 = _grade("aaj दीन", "आज दिन", error_unit="cer")
    assert d4.status is Status.FAILED

    # 5. Valid mixed-script Hinglish (exact Devanagari tokens + transliterated Latin tokens) PASSES
    d5 = _grade("mera नाम ram है", "मेरा नाम राम है")
    assert d5.status is Status.PASSED
    assert d5.score == pytest.approx(1.0)

    # 6. Devanagari digits (०-९) fold to ASCII digits cleanly
    d6 = _grade("दिन ५", {"reference": "दिन 5", "romanized_form": "din 5"})
    assert d6.status is Status.PASSED
    assert d6.score == pytest.approx(1.0)
