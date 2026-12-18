"""Tests for C1 LaTeX-OCR corpus grading, adapters, verifier, and CC0 fixture minter."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from PIL import Image

from fi.alk.harness.corpora import (
    ADAPTERS,
    CorpusAccess,
    CorpusLicense,
    CorpusReleases,
    PredictionRecord,
    get_adapter,
    index_corpus,
    load_corpus_suite,
    seal_corpus_suite,
    select_blind_handles,
    validate_license,
)
from fi.alk.harness.corpora import latex as latex_mod
from fi.alk.harness.corpora.adapters.latex_ocr import (
    LATEX_OCR_FAMILY,
    LATEX_OCR_PROMPT,
    LatexOcrAdapter,
    LatexOcrFixtureAdapter,
)
from fi.alk.harness.corpora.latex import (
    DEFAULT_EXACT_WEIGHT,
    canonical_latex,
    char_error_rate,
    clean_latex,
    grade_latex,
    length_factor,
    levenshtein,
    normalize_latex,
)
from fi.alk.harness.corpora.licenses import license_text_sha256
from fi.alk.harness.corpora.manifest import UNVERIFIED_SPDX
from fi.alk.harness.corpora.verdict import latex_ocr_verifier, verifier_id_of
from fi.alk.harness.releases import ReleaseError
from fi.alk.harness.terminal_verdict import Status, reward_for

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MINTER_PATH = _REPO_ROOT / "scripts" / "mint_latex_fixture.py"

_EXPECTED_UPSTREAM_PROMPT = (
    "Transcribe the mathematical expression in this image into LaTeX. "
    "Return only the LaTeX source, with no surrounding text or code fences."
)


def _load_minter_module() -> Any:
    spec = importlib.util.spec_from_file_location("mint_latex_fixture_test_mod", _MINTER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_png_bytes(text: str = "x^2 + 1") -> bytes:
    img = Image.new("RGB", (160, 48), "white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    del text
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Upstream smoke.py:50-71 assertions ported verbatim
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["x^2 + 1", r"\frac{x^2}{2} + c", "y = 3"])
def test_upstream_smoke_four_assertions(target: str) -> None:
    """Port all 4 assertions from FineEnvs 01-latex-ocr/envs/latex_ocr/smoke.py:50-71."""
    # 1. Empty prediction -> 0.0
    empty = grade_latex("", target)
    assert empty.reward == 0.0
    assert empty.exact_match is False
    assert empty.char_error_rate == pytest.approx(1.0)

    # 2. Exact prediction -> 1.0 & exact_match=True
    exact = grade_latex(target, target)
    assert exact.reward == 1.0
    assert exact.exact_match is True
    assert exact.char_error_rate == pytest.approx(0.0)
    assert exact.length_factor == pytest.approx(1.0)

    # 3. target + "z" -> strictly between 0 and 1
    partial = grade_latex(target + "z", target)
    assert 0.0 < partial.reward < 1.0
    assert partial.exact_match is False
    assert partial.reward <= 1.0 - DEFAULT_EXACT_WEIGHT
    assert 0.0 < partial.char_error_rate < 1.0

    # 4. target + " " * 10000 -> exactly 0.0 (degenerate-output guard)
    padded = grade_latex(target + " " * 10000, target)
    assert padded.reward == 0.0
    assert padded.length_factor == 0.0
    assert padded.exact_match is True


# ---------------------------------------------------------------------------
# 2. Core LaTeX normalization, edit distance, CER, length guard, grading
# ---------------------------------------------------------------------------


def test_clean_normalize_canonical_and_levenshtein() -> None:
    assert normalize_latex("  x  ^  2  ") == "x ^ 2"
    assert normalize_latex("a\n\tb\r\nc") == "a b c"
    assert normalize_latex("") == ""

    assert canonical_latex("  x ^ 2 + 1 ") == "x^2+1"
    assert canonical_latex("a\n\t b") == "ab"

    assert clean_latex("```latex\nx^2 + 1\n```") == "x^2 + 1"
    assert clean_latex("```tex\n\\frac{1}{2}\n```") == r"\frac{1}{2}"
    assert clean_latex("$x^2 + 1$") == "x^2 + 1"
    assert clean_latex("$$x^2 + 1$$") == "x^2 + 1"
    assert clean_latex("x^2 + 1") == "x^2 + 1"
    # Idempotence
    once = clean_latex("```latex\n$x^2 + 1$\n```")
    assert once == "x^2 + 1"
    assert clean_latex(once) == once

    assert levenshtein("abc", "abc") == 0
    assert levenshtein("abc", "abd") == 1
    assert levenshtein("", "abc") == 3
    assert levenshtein("abc", "") == 3
    assert levenshtein("kitten", "sitting") == 3
    assert levenshtein("sitting", "kitten") == 3


def test_char_error_rate_and_length_factor_behaviour() -> None:
    assert char_error_rate("x^2 + 1", "x^2 + 1") == pytest.approx(0.0)
    assert char_error_rate("x ^ 2 + 1", "x^2+1") == pytest.approx(0.0)
    assert char_error_rate("```latex\nx^2 + 1\n```", "x^2 + 1") == pytest.approx(0.0)
    assert char_error_rate("", "x^2 + 1") == pytest.approx(1.0)
    assert char_error_rate("x^2 + 1z", "x^2 + 1") == pytest.approx(1.0 / 6.0)
    assert char_error_rate("x", "") == pytest.approx(1.0)

    # Normal spacing stays well within allowance (floor=80, ratio=4.0)
    target = r"\frac{x^2}{2} + c"
    assert length_factor(r"\frac{x^2}{2}  +  c", target) == pytest.approx(1.0)

    # At exactly 1.5x allowed -> 0.5; at >= 2x allowed -> 0.0
    assert length_factor("a" * 80, "x") == pytest.approx(1.0)
    assert length_factor("a" * 120, "x") == pytest.approx(0.5)
    assert length_factor("a" * 160, "x") == pytest.approx(0.0)
    assert length_factor("a" * 500, "x") == pytest.approx(0.0)

    # Guard disabled when overlong_ratio <= 0
    assert length_factor("a" * 5000, target, overlong_ratio=0.0) == pytest.approx(1.0)

    # Zero floor + empty target never divides by zero
    assert length_factor("", "", overlong_floor=0) == pytest.approx(1.0)
    assert length_factor(" ", "", overlong_floor=0) == pytest.approx(0.0)


def test_grade_latex_edge_cases_and_short_circuit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Whitespace-only difference & fenced completion both score 1.0
    assert grade_latex("x ^ 2 + 1", "x^2+1").reward == pytest.approx(1.0)
    assert grade_latex("```latex\nx^2 + 1\n```", "x^2 + 1").reward == pytest.approx(1.0)

    # Custom exact_weight=0.2 caps partial at 0.8
    g_custom = grade_latex("x^2 + 2", "x^2 + 1", exact_weight=0.2)
    assert g_custom.exact_match is False
    assert 0.0 < g_custom.reward <= 0.8

    # Padding with 500 newlines drives reward & length_factor to 0 (< 0.1)
    target = r"\frac{x^2}{2} + c"
    g_pad = grade_latex(target + "\n" * 500, target)
    assert g_pad.exact_match is True
    assert g_pad.reward < 0.1
    assert g_pad.length_factor < 0.1

    # Empty target always yields 0.0 and exact_match=False
    g_empty_tgt = grade_latex("", "")
    assert g_empty_tgt.reward == 0.0
    assert g_empty_tgt.exact_match is False
    assert g_empty_tgt.char_error_rate == pytest.approx(1.0)

    # exact_weight bounds validated
    with pytest.raises(ValueError, match="exact_weight"):
        grade_latex("x", "x", exact_weight=1.5)
    with pytest.raises(ValueError, match="exact_weight"):
        grade_latex("x", "x", exact_weight=-0.1)

    # Short-circuit: length_factor == 0.0 MUST NOT call levenshtein
    def _boom(*_args: Any) -> int:
        raise AssertionError("levenshtein must not run when length_factor == 0.0")

    monkeypatch.setattr(latex_mod, "levenshtein", _boom)
    g_short = grade_latex("x^2 + 1" + " " * 10000, "x^2 + 1")
    assert g_short.reward == 0.0
    assert g_short.length_factor == 0.0


# ---------------------------------------------------------------------------
# 3. latex_ocr_verifier + RW-1 reward_for integration
# ---------------------------------------------------------------------------


def test_latex_ocr_verifier_with_rw1_graded_rewards() -> None:
    assert verifier_id_of(latex_ocr_verifier) == "latex_ocr_cer.v1"

    def _rec(answer: str, reference: Any) -> PredictionRecord:
        return PredictionRecord(
            task="snap.test.image_to_latex.0",
            family=LATEX_OCR_FAMILY,
            language=None,
            script=None,
            answer=answer,
            kind="text",
            reference=reference,
            error_unit="cer",
            normalization="latex-ocr.v1",
        )

    target = r"\frac{x^2}{2} + c"

    # Exact -> PASSED, score=1.0, reward_for=1.0
    d_exact = latex_ocr_verifier(_rec(target, target))
    assert d_exact.status is Status.PASSED
    assert d_exact.score == pytest.approx(1.0)
    assert reward_for(d_exact) == pytest.approx(1.0)

    # Empty -> FAILED, score=0.0, reward_for=0.0
    d_empty = latex_ocr_verifier(_rec("", target))
    assert d_empty.status is Status.FAILED
    assert d_empty.score == pytest.approx(0.0)
    assert reward_for(d_empty) == pytest.approx(0.0)

    # Partial -> FAILED with continuous score in (0, 0.6]; official reward_for stays binary 0.0
    # while opt-in weighted_block delivers continuous scored_reward on train split.
    from dataclasses import replace

    from fi.alk.harness.ors_adapter import weighted_block
    from fi.alk.harness.reward_weighting import WEIGHTED_REWARD_DEFINITION, scored_reward

    d_partial = latex_ocr_verifier(_rec(target + "z", target))
    assert d_partial.status is Status.FAILED
    assert d_partial.score is not None
    assert 0.0 < d_partial.score <= 0.6
    assert d_partial.score_verifier == "latex_ocr_cer.v1"
    assert reward_for(d_partial) == 0.0
    wb_partial = weighted_block(
        WEIGHTED_REWARD_DEFINITION,
        replace(d_partial, provenance={**(d_partial.provenance or {}), "split": "train"}),
    )
    assert wb_partial == scored_reward(
        passed=False, score=d_partial.score, verifier="latex_ocr_cer.v1"
    )

    # Degenerate padded -> FAILED, score=0.0, reward_for=0.0
    d_padded = latex_ocr_verifier(_rec(target + " " * 10000, target))
    assert d_padded.status is Status.FAILED
    assert d_padded.score == pytest.approx(0.0)
    assert reward_for(d_padded) == pytest.approx(0.0)

    # Missing or whitespace-only reference -> ERRORED (ungraded), score=None, reward_for=None
    for bad_ref in (None, "", "   \n\t "):
        d_err = latex_ocr_verifier(_rec(target, bad_ref))
        assert d_err.status is Status.ERRORED
        assert d_err.score is None
        assert reward_for(d_err) is None
        assert d_err.failure_code == "verifier_failed"
        assert d_err.failure_detail == "the corpus verifier failed"

    # Reference is never exposed in public payload or world observation
    secret_rec = _rec("x", "SECRET_LATEX_GROUND_TRUTH")
    assert "SECRET_LATEX_GROUND_TRUTH" not in json.dumps(secret_rec.to_public_episode_dict())
    assert "SECRET_LATEX_GROUND_TRUTH" not in json.dumps(
        secret_rec.to_world_observation(grader_kind=verifier_id_of(latex_ocr_verifier)).to_dict()
    )


# ---------------------------------------------------------------------------
# 4. LatexOcrAdapter (BYO-only refusal) & LatexOcrFixtureAdapter (hosted CC0)
# ---------------------------------------------------------------------------


def _write_latex_parquet(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    png = _make_png_bytes()
    rows = [
        {"row_key": "train:0", "id": "doc-train-0", "split": "train", "text": "x^2 + 1", "image": png},
        {"row_key": "train:1", "id": "doc-train-1", "split": "train", "text": r"\sin^2 x + \cos^2 x = 1", "image": png},
        {"row_key": "test:0", "id": "doc-test-0", "split": "test", "text": r"\frac{a}{b}", "image": png},
        {"row_key": "test:1", "id": "doc-test-1", "split": "test", "text": "y = 3", "image": png},
    ]
    pq_path = root / "latex.parquet"
    pq.write_table(pa.Table.from_pylist(rows), pq_path, row_group_size=2)
    return pq_path


def test_latex_ocr_adapter_registration_prompt_and_byo_refusal(tmp_path: Path) -> None:
    assert "latex_ocr" in ADAPTERS
    assert "latex_ocr_fixture" in ADAPTERS
    assert LATEX_OCR_PROMPT == _EXPECTED_UPSTREAM_PROMPT

    byo_adapter = get_adapter("latex_ocr")
    assert isinstance(byo_adapter, LatexOcrAdapter)
    assert byo_adapter.META_COLUMNS == ("row_key", "id", "split", "text")
    assert byo_adapter.MEDIA_COLUMN == "image"
    assert byo_adapter.split_rule == "published"

    lic = byo_adapter.license()
    assert lic.spdx == UNVERIFIED_SPDX
    assert lic.commercial_use is False

    # Hosted and unverified BYO sealing MUST refuse UNVERIFIED upstream unsloth/LaTeX_OCR!
    for hosted in (True, False):
        with pytest.raises(ReleaseError) as exc_info:
            validate_license(lic, hosted=hosted)
        assert exc_info.value.code == "corpus_license_unverified"

    src_dir = tmp_path / "byo_src"
    _write_latex_parquet(src_dir)
    idx_dir = tmp_path / "byo_idx"
    report = index_corpus(byo_adapter, src_dir, idx_dir)
    assert report.media_bytes_read == 0
    assert report.total_tasks == 4

    blind, _ = select_blind_handles(
        report.document, index_dir=idx_dir, source_root=src_dir, adapter=byo_adapter, max_blind=2
    )
    assert len(blind) == 2

    with pytest.raises(ReleaseError) as seal_exc:
        seal_corpus_suite(
            tmp_path / "hosted_refused_suite",
            name="latex_ocr_hosted_attempt",
            environment_digest="sha256:" + ("1" * 64),
            corpus_doc=report.document,
            license_info=byo_adapter.license(),
            verifier_id=verifier_id_of(latex_ocr_verifier),
            blind_handles=blind,
            proofs={"engine": "corpus_index", "document_overlap": 0, "blind_load_failures": 0},
            attribution_text=byo_adapter.attribution_markdown(),
            hosted=True,
        )
    assert seal_exc.value.code == "corpus_license_unverified"

    # Customer supplying an explicit non-commercial BYO license still cannot seal hosted=True,
    # but can seal hosted=False (BYO).
    nc_lic = CorpusLicense(
        spdx="CC-BY-NC-4.0",
        commercial_use=False,
        text_sha256=license_text_sha256("CC-BY-NC-4.0"),
        attribution="Customer BYO non-commercial LaTeX dataset",
    )
    byo_custom = LatexOcrAdapter(license_info=nc_lic)
    with pytest.raises(ReleaseError) as hosted_nc_exc:
        validate_license(byo_custom.license(), hosted=True)
    assert hosted_nc_exc.value.code == "corpus_license_not_hostable"
    validate_license(byo_custom.license(), hosted=False)


def test_latex_ocr_fixture_adapter_hosted_cc0_seal_load_and_grade_roundtrip(tmp_path: Path) -> None:
    fixture_adapter = get_adapter("latex_ocr_fixture")
    assert isinstance(fixture_adapter, LatexOcrFixtureAdapter)

    lic = fixture_adapter.license()
    assert lic.spdx == "CC0-1.0"
    assert lic.commercial_use is True
    assert lic.text_sha256 == license_text_sha256("CC0-1.0")
    validate_license(lic, hosted=True)

    src_dir = tmp_path / "fixture_src"
    _write_latex_parquet(src_dir)
    idx_dir = tmp_path / "fixture_idx"
    report = index_corpus(fixture_adapter, src_dir, idx_dir)
    assert report.media_bytes_read == 0
    assert report.total_tasks == 4

    blind, replaced = select_blind_handles(
        report.document, index_dir=idx_dir, source_root=src_dir, adapter=fixture_adapter, max_blind=2
    )
    assert len(blind) == 2 and replaced == 0

    from fi.alk.harness.corpora.__main__ import _write_minimal_corpus_environment

    bundle_dir = tmp_path / "fixture_bundle"
    env_digest = _write_minimal_corpus_environment(
        bundle_dir / "environment", name="latex_ocr_fixture", adapter_name=fixture_adapter.name
    )
    sealed = seal_corpus_suite(
        bundle_dir / "suite",
        name="latex_ocr_fixture",
        environment_digest=env_digest,
        corpus_doc=report.document,
        license_info=lic,
        verifier_id=verifier_id_of(latex_ocr_verifier),
        blind_handles=blind,
        proofs={"engine": "corpus_index", "document_overlap": 0, "blind_load_failures": 0},
        attribution_text=fixture_adapter.attribution_markdown(),
        hosted=True,
    )
    assert sealed.corpus.license.spdx == "CC0-1.0"
    assert sealed.corpus.verifier_id == "latex_ocr_cer.v1"

    loaded_suite, loaded_doc, loaded_blind = load_corpus_suite(
        bundle_dir / "suite", verify_hosted_license=True
    )
    assert loaded_suite.digest == sealed.digest
    assert loaded_doc.adapter == "latex_ocr_fixture"
    assert loaded_blind == blind

    # Serve through CorpusReleases with latex_ocr_verifier and check all 4 smoke cases end-to-end!
    served = tmp_path / "served"
    served.mkdir()
    for p in src_dir.glob("*.parquet"):
        (served / p.name).write_bytes(p.read_bytes())
    (served / "shards").mkdir()
    for p in (idx_dir / "shards").glob("*.sqlite.gz"):
        (served / "shards" / p.name).write_bytes(p.read_bytes())

    releases = CorpusReleases(
        [(bundle_dir / "environment", bundle_dir / "suite")],
        access=CorpusAccess(root=served),
        verifier=latex_ocr_verifier,
        verify_hosted_license=True,
    )
    try:
        target = r"\frac{a}{b}"  # test index 0
        for label, answer in (
            ("empty", ""),
            ("exact", target),
            ("partial", target + "z"),
            ("padded", target + " " * 10000),
        ):
            ep = releases.open_episode("latex_ocr_fixture", split="test", index=0, task=None)
            try:
                blocks = ep.observe().blocks
                assert len(blocks) == 2
                assert blocks[1]["text"] == _EXPECTED_UPSTREAM_PROMPT
                ep.set_answer(answer)
                dec = releases.grade(ep)
                rew = reward_for(dec)
                assert rew is not None
                if label == "empty":
                    assert rew == 0.0 and dec.status is Status.FAILED
                elif label == "exact":
                    assert rew == 1.0 and dec.status is Status.PASSED
                elif label == "partial":
                    from dataclasses import replace

                    from fi.alk.harness.ors_adapter import weighted_block
                    from fi.alk.harness.reward_weighting import (
                        TRAIN_ONLY,
                        WEIGHTED_REWARD_DEFINITION,
                        scored_reward,
                    )

                    assert rew == 0.0 and dec.status is Status.FAILED
                    assert dec.score is not None and 0.0 < dec.score < 1.0
                    # Test split stays train_only; train split delivers continuous scored_reward.
                    wb_test = weighted_block(WEIGHTED_REWARD_DEFINITION, dec)
                    assert wb_test is not None and wb_test["value"] is None and wb_test["reason"] == TRAIN_ONLY
                    wb_train = weighted_block(
                        WEIGHTED_REWARD_DEFINITION,
                        replace(dec, provenance={**(dec.provenance or {}), "split": "train"}),
                    )
                    assert wb_train == scored_reward(
                        passed=False, score=dec.score, verifier="latex_ocr_cer.v1"
                    )
                elif label == "padded":
                    assert rew == 0.0 and dec.status is Status.FAILED
            finally:
                ep.close()
    finally:
        releases.close()


# ---------------------------------------------------------------------------
# 5. scripts/mint_latex_fixture.py (240 unique expressions & Pillow smoke)
# ---------------------------------------------------------------------------


def test_mint_latex_fixture_240_unique_expressions_and_pillow_smoke(tmp_path: Path) -> None:
    minter = _load_minter_module()
    entries = minter.get_fixture_entries()

    # Exact total and split counts: 240 total = 200 train + 40 test
    assert len(entries) == 240
    train_entries = [e for e in entries if e["split"] == "train"]
    test_entries = [e for e in entries if e["split"] == "test"]
    assert len(train_entries) == 200
    assert len(test_entries) == 40

    # All 10 domains covered with 20 train / 4 test each
    expected_domains = {
        "algebra",
        "calculus",
        "matrices",
        "probability",
        "physics",
        "logic",
        "set_theory",
        "series",
        "trigonometry",
        "geometry",
    }
    assert set(minter.DOMAINS) == expected_domains
    for domain in expected_domains:
        d_train = [e for e in train_entries if e["domain"] == domain]
        d_test = [e for e in test_entries if e["domain"] == domain]
        assert len(d_train) == 20, f"domain {domain} expected 20 train, got {len(d_train)}"
        assert len(d_test) == 4, f"domain {domain} expected 4 test, got {len(d_test)}"

    # Strict uniqueness of IDs, row_keys, raw LaTeX, and canonical LaTeX
    assert len({e["id"] for e in entries}) == 240
    assert len({e["row_key"] for e in entries}) == 240
    raw_texts = [e["text"] for e in entries]
    canon_texts = [canonical_latex(normalize_latex(t)) for t in raw_texts]
    assert all(c for c in canon_texts)
    assert len(set(raw_texts)) == 240
    assert len(set(canon_texts)) == 240

    # Pillow rendering smoke across all 10 domains
    for domain in sorted(expected_domains):
        sample = next(e for e in entries if e["domain"] == domain)
        png_bytes = minter.render_expression_pillow(sample["text"])
        assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        img = Image.open(io.BytesIO(png_bytes))
        assert img.format == "PNG"
        assert img.mode == "RGB"
        assert img.size[0] >= 240 and img.size[1] >= 72

    # End-to-end mint + seal smoke (small limit for fast CI, zero network)
    out_dir = tmp_path / "minted"
    summary = minter.mint_fixture(
        out_dir,
        renderer="pillow",
        limit=12,
        write_images=True,
        seal=True,
        max_blind=2,
    )
    assert summary["license"] == "CC0-1.0"
    assert summary["total"] == 12
    assert summary["counts"]["train"] + summary["counts"]["test"] == 12
    assert summary["counts"]["train"] > 0 and summary["counts"]["test"] > 0
    assert (out_dir / "metadata.jsonl").is_file()
    assert len((out_dir / "metadata.jsonl").read_text(encoding="utf-8").splitlines()) == 12

    sealed_info = summary["sealed"]
    assert sealed_info["license_spdx"] == "CC0-1.0"
    assert sealed_info["commercial_use"] is True
    assert sealed_info["verifier_id"] == "latex_ocr_cer.v1"

    loaded_suite, loaded_doc, loaded_blind = load_corpus_suite(
        Path(sealed_info["bundle_dir"]) / "suite", verify_hosted_license=True
    )
    assert loaded_suite.digest == sealed_info["suite_digest"]
    assert loaded_doc.adapter == "latex_ocr_fixture"
    assert len(loaded_blind) == 2


def test_p1_6_bsd_3_clause_license_text_shipped_and_referenced() -> None:
    """P1-6: full verbatim BSD-3-Clause license text with both copyright notices is shipped."""
    repo_root = Path(__file__).resolve().parents[2]
    lic_path = repo_root / "LICENSES" / "BSD-3-Clause-FineEnvs-latex-ocr.txt"
    assert lic_path.is_file(), f"Missing {lic_path}"
    text = lic_path.read_text(encoding="utf-8")
    assert "Redistribution and use in source and binary forms" in text
    assert "Copyright (c) Meta Platforms, Inc. and affiliates." in text
    assert "Copyright (c) 2026, Hugging Face, Inc." in text
    assert "THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS" in text

    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert '"LICENSES/*"' in pyproject_text
    notice_text = (repo_root / "NOTICE").read_text(encoding="utf-8")
    assert "LICENSES/BSD-3-Clause-FineEnvs-latex-ocr.txt" in notice_text


def test_p2_l_latex_ocr_adapter_enforces_byo_only_even_with_custom_license() -> None:
    """P2-L: LatexOcrAdapter NEVER permits hosted sealing even with a commercial license override."""
    commercial_cc_by = CorpusLicense(
        spdx="CC-BY-4.0",
        commercial_use=True,
        text_sha256=license_text_sha256("CC-BY-4.0"),
        attribution="Customer custom BYO CC-BY-4.0 dataset",
    )
    byo_adapter = LatexOcrAdapter(license_info=commercial_cc_by)
    assert byo_adapter.byo_only is True

    # validate_hosted_allowed refuses hosted=True with corpus_byo_only, permits hosted=False
    with pytest.raises(ReleaseError) as byo_exc:
        byo_adapter.validate_hosted_allowed(hosted=True)
    assert byo_exc.value.code == "corpus_byo_only"
    byo_adapter.validate_hosted_allowed(hosted=False)

    # license() forces commercial_use=False so validate_license(..., hosted=True) also refuses!
    effective_lic = byo_adapter.license()
    assert effective_lic.commercial_use is False
    with pytest.raises(ReleaseError) as hosted_exc:
        validate_license(effective_lic, hosted=True)
    assert hosted_exc.value.code == "corpus_license_not_hostable"
    validate_license(effective_lic, hosted=False)

    # Fixture adapter remains hostable under CC0-1.0
    fixture_adapter = LatexOcrFixtureAdapter()
    assert fixture_adapter.byo_only is False
    fixture_adapter.validate_hosted_allowed(hosted=True)
    validate_license(fixture_adapter.license(), hosted=True)


def test_mint_latex_fixture_auto_renderer_prefers_chromium_katex_and_flags_pillow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N9: auto renderer picks Chromium+KaTeX when available, flags pillow plain-text fallback, and fails closed under require_typeset."""
    minter = _load_minter_module()

    # 1. Explicit pillow fallback is clearly flagged as non-typeset
    pil_summary = minter.mint_fixture(tmp_path / "pil_out", renderer="pillow", limit=4)
    assert pil_summary["renderer"] == "pillow"
    assert pil_summary["renderer_label"] == "pillow_plain_text_fallback"
    assert pil_summary["typeset_math"] is False
    assert pil_summary["plain_text_fallback"] is True

    # 2. Without Chromium/KaTeX, require_typeset=True fails closed
    monkeypatch.setattr(minter, "chromium_katex_available", lambda **_kw: (None, None))
    with pytest.raises(RuntimeError, match="latex_typeset_renderer_unavailable"):
        minter.mint_fixture(tmp_path / "fail_out", renderer="auto", require_typeset=True, limit=4)

    # 3. With Chromium + KaTeX available, renderer="auto" defaults to Chromium+KaTeX typeset math
    fake_katex = tmp_path / "katex"
    fake_katex.mkdir()
    (fake_katex / "katex.min.js").write_text("// katex\n", encoding="utf-8")
    (fake_katex / "katex.min.css").write_text("/* katex */\n", encoding="utf-8")
    chromium_calls: list[str] = []

    def _fake_chromium_render(latex: str, **kwargs: Any) -> bytes:
        chromium_calls.append(latex)
        return minter.render_expression_pillow(latex)

    monkeypatch.setattr(
        minter, "chromium_katex_available", lambda **_kw: ("/usr/local/bin/alk-chromium", fake_katex)
    )
    monkeypatch.setattr(minter, "render_expression_chromium", _fake_chromium_render)

    auto_summary = minter.mint_fixture(tmp_path / "auto_out", renderer="auto", limit=4)
    assert auto_summary["renderer"] == "chromium"
    assert auto_summary["renderer_label"] == "chromium+katex"
    assert auto_summary["typeset_math"] is True
    assert auto_summary["plain_text_fallback"] is False
    assert len(chromium_calls) == 4


