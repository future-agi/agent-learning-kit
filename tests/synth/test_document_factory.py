"""Real headless Chromium & end-to-end tests for Track 1: Synthetic OCR & Document Factory."""

from __future__ import annotations

import io
import json
import random
import re
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from fi.alk.harness.corpora import (
    CorpusAccess,
    CorpusReleases,
    load_corpus_suite,
)
from fi.alk.harness.corpora.__main__ import main as corpora_cli_main
from fi.alk.harness.corpora.index import ShardReader
from fi.alk.harness.corpora.layout import LAYOUT_LABELS, score_layout
from fi.alk.harness.corpora.verdict import (
    PredictionRecord,
    document_fields_verifier,
    latex_ocr_verifier,
    layout_detection_verifier,
    multilingual_ocr_verifier,
    ocr_cer_verifier,
)
from fi.alk.harness.page_render import PageRenderError
from fi.alk.harness.terminal_verdict import Status
from fi.alk.media import Media, from_wire
from fi.alk.synth import SynthSpec
from fi.alk.synth.document import (
    DOCUMENT_FAMILIES,
    GENERATOR_VERSION,
    INDIC_LANGUAGE_SCRIPTS,
    TEMPLATE_VARIANTS_BY_FAMILY,
    VALID_SCAN_PROFILES,
    DomGtElement,
    RenderedDocument,
    build_document_corpus,
    build_document_template,
    check_font_cmap_coverage,
    degrade_document,
    extract_fields_from_gt,
    extract_layout_regions_from_gt,
    extract_page_text_from_gt,
    find_katex_dir,
    generate_document_rows,
    latex_to_html_math,
    latex_to_unicode_math,
    make_document_quality_gate,
    render_document_html,
    render_latex_expression_png,
    render_latex_pillow,
    resolve_domain_families,
)
from fi.alk.synth.document._pools import (
    ARTICLE_POOLS,
    INDIC_POOLS,
    sample_article_data,
    sample_bank_statement_data,
    sample_indic_letter_data,
    sample_invoice_data,
    sample_receipt_data,
    sample_table_data,
)
from fi.alk.synth.document.latex import (
    LatexRenderError,
    build_katex_inline_assets,
)
from fi.alk.synth.document.templates import resolve_pinned_font_paths

# Reject http://, https://, and protocol-relative //host URLs while allowing local file:// URIs.
_EXTERNAL_URL_RE = re.compile(r"(?:https?://|(?<![a-zA-Z0-9+.-]:)//)", re.IGNORECASE)
_GENERIC_CSS_FALLBACK_RE = re.compile(
    r"font-family\s*:[^;]*\b(?:sans-serif|serif|monospace)\b", re.IGNORECASE
)
_FONT_FACE_FAMILY_RE = re.compile(r"@font-face\s*\{[^}]*font-family\s*:\s*'([^']+)'", re.DOTALL)
_CENT = Decimal("0.01")


def _parse_money(text: str) -> Decimal:
    cleaned = re.sub(r"[^0-9.\-]", "", text)
    return Decimal(cleaned).quantize(_CENT, rounding=ROUND_HALF_UP)


def _read_episode_reference(releases: CorpusReleases, ep: Any) -> Any:
    """Test-only helper reading the sealed SQLite shard answer to verify positive grading."""
    door = ep.door
    return ShardReader(door.shard_path).read_answer(door.task.ordinal).reference


def _write_synthetic_katex_dist(dest: Path, *, emit_error_dom_without_throw: bool = False) -> Path:
    """Create a minimal offline KaTeX test stub validating the ``throwOnError: true`` contract."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "katex.min.css").write_text(
        ".katex{font-size:1.1em;display:inline-block;padding:4px 8px;}"
        ".katex-error{color:#cc0000;}\n",
        encoding="utf-8",
    )
    if emit_error_dom_without_throw:
        js = (
            "window.katex = {\n"
            "  render: function(src, el, opts) {\n"
            "    if (!opts || opts.throwOnError !== true) {\n"
            "      throw new Error('throwOnError must be true');\n"
            "    }\n"
            "    var err = document.createElement('span');\n"
            "    err.className = 'katex-error';\n"
            "    err.textContent = 'Simulated KaTeX DOM error: ' + src;\n"
            "    el.innerHTML = '';\n"
            "    el.appendChild(err);\n"
            "  }\n"
            "};\n"
        )
    else:
        js = (
            "window.katex = {\n"
            "  render: function(src, el, opts) {\n"
            "    if (!opts || opts.throwOnError !== true) {\n"
            "      throw new Error('throwOnError must be true');\n"
            "    }\n"
            "    if (src.indexOf('\\\\invalidcommand') !== -1 || src.indexOf('\\\\broken') !== -1) {\n"
            "      throw new Error('KaTeX parse error: Undefined control sequence');\n"
            "    }\n"
            "    var depth = 0;\n"
            "    for (var i = 0; i < src.length; i++) {\n"
            "      if (src[i] === '{') depth++;\n"
            "      else if (src[i] === '}') depth--;\n"
            "      if (depth < 0) throw new Error('KaTeX parse error: Extra }');\n"
            "    }\n"
            "    if (depth !== 0) throw new Error('KaTeX parse error: Unbalanced braces');\n"
            "    var span = document.createElement('span');\n"
            "    span.className = 'katex';\n"
            "    span.textContent = src;\n"
            "    el.innerHTML = '';\n"
            "    el.appendChild(span);\n"
            "  }\n"
            "};\n"
        )
    (dest / "katex.min.js").write_text(js, encoding="utf-8")
    return dest


@pytest.fixture
def katex_dist_dir(tmp_path: Path) -> Path:
    """Return real local KaTeX dist when provisioned, else a contract-checked synthetic stub."""
    real = find_katex_dir()
    if real is not None:
        return real
    return _write_synthetic_katex_dist(tmp_path / "katex-stub")


# ---------------------------------------------------------------------------
# 1. All 8 document families: real headless Chromium rendering + DOM readback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("family", DOCUMENT_FAMILIES)
def test_all_eight_families_render_offline_with_dom_gt_readback(
    family: str, katex_dist_dir: Path
) -> None:
    gate = make_document_quality_gate()
    for split in ("train", "test"):
        lang = "hi" if family == "indic_letter" else "en"
        tmpl = build_document_template(
            family=family,
            split=split,
            seed=101 if split == "train" else 202,
            language=lang,
            difficulty="medium",
            katex_dir=katex_dist_dir if family == "latex_sheet" else None,
        )
        # Strictly offline HTML: zero external URLs (allow inline SVG xmlns, local file:// and data: font URIs).
        html_sanitized = tmpl.html.replace("http://www.w3.org/2000/svg", "")
        html_sanitized = re.sub(r"url\('data:[^']+'\)", "url('DATA')", html_sanitized)
        html_sanitized = re.sub(r"url\('file:///[^']+'\)", "url('FILE')", html_sanitized)
        assert not _EXTERNAL_URL_RE.search(html_sanitized), (
            f"external URL detected in {family}/{tmpl.variant}"
        )
        # P1-8: pinned on-disk @font-face via url('file://...'), zero local(), zero generic CSS fallback.
        assert "font-display: block" in tmpl.html
        assert "url('file://" in tmpl.html
        assert "local(" not in tmpl.html
        assert not _GENERIC_CSS_FALLBACK_RE.search(tmpl.html), (
            f"generic CSS font fallback detected in {family}/{tmpl.variant}"
        )
        assert len(tmpl.font_paths) >= 1
        assert all(Path(p).is_file() for p in tmpl.font_paths)

        rendered = render_document_html(
            tmpl.html,
            width=tmpl.width,
            height=tmpl.height,
            seed=42,
            template_family=tmpl.family,
            template_variant=tmpl.variant,
            font_paths=tmpl.font_paths,
        )
        gate_res = gate(rendered)
        assert gate_res.passed, f"{family}/{split}/{tmpl.variant} failed gate: {gate_res}"
        assert gate_res.metrics["cmap_checked"] is True

        # Non-blank valid RGB PNG.
        with Image.open(io.BytesIO(rendered.png_bytes)) as img:
            assert img.mode == "RGB"
            arr = np.asarray(img)
            assert arr.shape[0] > 100 and arr.shape[1] > 100
            assert float(arr.std()) > 5.0

        # Exact DOM readback invariants: zero overflow, all visible, non-empty page text & layout.
        assert len(rendered.gt_elements) >= 3
        assert all(not el.overflow for el in rendered.gt_elements)
        assert all(el.visible for el in rendered.gt_elements)

        page_text = extract_page_text_from_gt(rendered.gt_elements)
        assert len(page_text.strip()) >= 10
        regions = extract_layout_regions_from_gt(
            rendered.gt_elements,
            width=rendered.image_width,
            height=rendered.image_height,
        )
        assert len(regions) >= 2
        assert all(r["label"] in LAYOUT_LABELS for r in regions)


def test_all_eight_indic_scripts_render_cleanly() -> None:
    gate = make_document_quality_gate()
    for idx, (lang, (expected_script, _name)) in enumerate(INDIC_LANGUAGE_SCRIPTS.items()):
        for split in ("train", "test"):
            tmpl = build_document_template(
                family="indic_letter",
                split=split,
                seed=500 + idx,
                language=lang,
                difficulty="medium",
            )
            assert tmpl.language == lang
            assert tmpl.script == expected_script
            assert "url('file://" in tmpl.html
            assert "local(" not in tmpl.html
            rendered = render_document_html(
                tmpl.html,
                width=tmpl.width,
                height=tmpl.height,
                seed=idx,
                template_family=tmpl.family,
                template_variant=tmpl.variant,
                font_paths=tmpl.font_paths,
            )
            res = gate(rendered)
            assert res.passed, f"Indic {lang}/{split} ({expected_script}) failed gate: {res}"
            assert res.metrics["cmap_checked"] is True
            page_text = extract_page_text_from_gt(rendered.gt_elements)
            assert tmpl.data["title"] in page_text


# ---------------------------------------------------------------------------
# 2. Exact mathematical reconciliation (invoice, bank statement, receipt, table)
# ---------------------------------------------------------------------------


def test_invoice_and_bank_statement_arithmetic_reconciles_exactly() -> None:
    for seed in range(10, 35):
        rng = random.Random(seed)
        inv = sample_invoice_data(rng, difficulty="hard")
        line_sum = sum((ln["line_total"] for ln in inv["lines"]), Decimal("0.00"))
        assert line_sum == inv["subtotal"]
        for ln in inv["lines"]:
            assert (ln["unit_price"] * ln["qty"]).quantize(_CENT, rounding=ROUND_HALF_UP) == ln["line_total"]
        assert (inv["subtotal"] + inv["tax_amount"]).quantize(_CENT, rounding=ROUND_HALF_UP) == inv["grand_total"]

        # Verify DOM-rendered invoice fields ALSO reconcile after Chromium rendering.
        if seed == 10:
            tmpl = build_document_template(family="invoice", split="train", seed=seed, difficulty="medium")
            rendered = render_document_html(
                tmpl.html,
                width=tmpl.width,
                height=tmpl.height,
                seed=seed,
                font_paths=tmpl.font_paths,
            )
            fields, _ftypes = extract_fields_from_gt(rendered.gt_elements)
            dom_line_totals = [
                _parse_money(v) for k, v in fields.items() if k.startswith("line_") and k.endswith("_total")
            ]
            assert dom_line_totals
            assert sum(dom_line_totals, Decimal("0.00")) == _parse_money(fields["subtotal"])
            assert _parse_money(fields["subtotal"]) + _parse_money(fields["tax_amount"]) == _parse_money(
                fields["grand_total"]
            )

        stmt = sample_bank_statement_data(random.Random(seed), difficulty="hard")
        running = stmt["opening_balance"]
        credits = Decimal("0.00")
        debits = Decimal("0.00")
        for tx in stmt["transactions"]:
            if tx["is_credit"]:
                running = (running + tx["amount"]).quantize(_CENT, rounding=ROUND_HALF_UP)
                credits = (credits + tx["amount"]).quantize(_CENT, rounding=ROUND_HALF_UP)
            else:
                running = (running - tx["amount"]).quantize(_CENT, rounding=ROUND_HALF_UP)
                debits = (debits + tx["amount"]).quantize(_CENT, rounding=ROUND_HALF_UP)
            assert tx["balance"] == running
        assert credits == stmt["total_credits"]
        assert debits == stmt["total_debits"]
        assert (stmt["opening_balance"] + credits - debits).quantize(_CENT, rounding=ROUND_HALF_UP) == stmt["closing_balance"]

        # Verify DOM-rendered bank statement fields reconcile too.
        if seed == 10:
            stmt_tmpl = build_document_template(family="bank_statement", split="test", seed=seed, difficulty="medium")
            stmt_rendered = render_document_html(
                stmt_tmpl.html,
                width=stmt_tmpl.width,
                height=stmt_tmpl.height,
                seed=seed,
                font_paths=stmt_tmpl.font_paths,
            )
            s_fields, _ = extract_fields_from_gt(stmt_rendered.gt_elements)
            assert (
                _parse_money(s_fields["opening_balance"])
                + _parse_money(s_fields["total_credits"])
                - _parse_money(s_fields["total_debits"])
                == _parse_money(s_fields["closing_balance"])
            )

        # Receipt & Table exact reconciliation as well.
        rcp = sample_receipt_data(random.Random(seed), difficulty="medium")
        assert sum((ln["line_total"] for ln in rcp["lines"]), Decimal("0.00")) == rcp["subtotal"]
        assert rcp["subtotal"] + rcp["tax_amount"] == rcp["total"]
        assert rcp["tendered"] - rcp["total"] == rcp["change_due"]

        tbl = sample_table_data(random.Random(seed), difficulty="medium")
        assert sum((r["row_total"] for r in tbl["rows"]), Decimal("0.00")) == tbl["grand_total"]
        assert sum(tbl["col_totals"], Decimal("0.00")) == tbl["grand_total"]


# ---------------------------------------------------------------------------
# 3. P1-9: Held-out test split disjointness (variants, fonts, articles, Indic)
# ---------------------------------------------------------------------------


def test_held_out_test_split_uses_disjoint_variants_and_fonts(katex_dist_dir: Path) -> None:
    for family in DOCUMENT_FAMILIES:
        train_variants = set(TEMPLATE_VARIANTS_BY_FAMILY[family]["train_validation"])
        test_variants = set(TEMPLATE_VARIANTS_BY_FAMILY[family]["test"])
        assert len(train_variants) >= 2
        assert len(test_variants) >= 2
        assert train_variants.isdisjoint(test_variants)

        k_arg = katex_dist_dir if family == "latex_sheet" else None
        lang = "hi" if family == "indic_letter" else "en"

        train_tmpls = [
            build_document_template(family=family, split="train", seed=s, language=lang, katex_dir=k_arg)
            for s in range(15)
        ]
        val_tmpls = [
            build_document_template(family=family, split="validation", seed=s, language=lang, katex_dir=k_arg)
            for s in range(15)
        ]
        test_tmpls = [
            build_document_template(family=family, split="test", seed=s, language=lang, katex_dir=k_arg)
            for s in range(15)
        ]

        seen_train = {t.variant for t in train_tmpls}
        seen_val = {t.variant for t in val_tmpls}
        seen_test = {t.variant for t in test_tmpls}
        assert seen_train.issubset(train_variants)
        assert seen_val.issubset(train_variants)
        assert seen_test.issubset(test_variants)
        assert (seen_train | seen_val).isdisjoint(seen_test)

        # Strictly disjoint pinned font paths AND CSS @font-face families across ALL 8 families.
        train_font_files = {p for t in (*train_tmpls, *val_tmpls) for p in t.font_paths}
        test_font_files = {p for t in test_tmpls for p in t.font_paths}
        # Exclude shared KaTeX math font files if real KaTeX is installed; document body fonts must be disjoint.
        if family == "latex_sheet":
            train_font_files = {p for p in train_font_files if "KaTeX_" not in Path(p).name}
            test_font_files = {p for p in test_font_files if "KaTeX_" not in Path(p).name}
        assert train_font_files and test_font_files
        assert train_font_files.isdisjoint(test_font_files), (
            f"{family} reused train font files in test: {train_font_files & test_font_files}"
        )

        train_css_faces = {
            m for t in (*train_tmpls, *val_tmpls) for m in _FONT_FACE_FAMILY_RE.findall(t.html)
        }
        test_css_faces = {m for t in test_tmpls for m in _FONT_FACE_FAMILY_RE.findall(t.html)}
        assert train_css_faces and test_css_faces
        assert train_css_faces.isdisjoint(test_css_faces), (
            f"{family} reused CSS @font-face families in test: {train_css_faces & test_css_faces}"
        )

    # Also verify all 8 Indic scripts have strictly disjoint train vs test pinned font files.
    for _lang, (script, _name) in INDIC_LANGUAGE_SCRIPTS.items():
        tr_fonts = set(resolve_pinned_font_paths(script, "train_validation"))
        te_fonts = set(resolve_pinned_font_paths(script, "test"))
        assert tr_fonts and te_fonts
        assert tr_fonts.isdisjoint(te_fonts), f"Indic {script} reused train fonts in test"


def test_held_out_test_split_disjoint_article_and_indic_text_pools() -> None:
    # Article pools: >= 4 distinct entries per bucket, zero headline/section/caption/paragraph overlap.
    assert len(ARTICLE_POOLS["train_validation"]) >= 4
    assert len(ARTICLE_POOLS["test"]) >= 4

    tr_articles = [sample_article_data(random.Random(s), split="train", difficulty="hard") for s in range(40)]
    te_articles = [sample_article_data(random.Random(s), split="test", difficulty="hard") for s in range(40)]
    assert {a["headline"] for a in tr_articles}.isdisjoint({a["headline"] for a in te_articles})
    assert {a["caption"] for a in tr_articles}.isdisjoint({a["caption"] for a in te_articles})
    tr_paras = {p for a in tr_articles for p in a["paragraphs"]}
    te_paras = {p for a in te_articles for p in a["paragraphs"]}
    assert tr_paras.isdisjoint(te_paras)

    # Indic pools across ALL 8 scripts: >= 4 entries per bucket, zero overlap in any text field.
    for lang in INDIC_LANGUAGE_SCRIPTS:
        assert len(INDIC_POOLS["train_validation"][lang]) >= 4
        assert len(INDIC_POOLS["test"][lang]) >= 4

        tr_ind = [sample_indic_letter_data(random.Random(s), split="train", language=lang) for s in range(40)]
        te_ind = [sample_indic_letter_data(random.Random(s), split="test", language=lang) for s in range(40)]
        for field in ("org", "title", "subject", "recipient", "signatory"):
            assert {e[field] for e in tr_ind}.isdisjoint({e[field] for e in te_ind}), (
                f"Indic {lang} overlap in {field}"
            )
        tr_ip = {p for e in tr_ind for p in e["paragraphs"]}
        te_ip = {p for e in te_ind for p in e["paragraphs"]}
        assert tr_ip.isdisjoint(te_ip), f"Indic {lang} paragraph overlap"


# ---------------------------------------------------------------------------
# 4. P1-7 (KaTeX fail-closed + throwOnError + .katex-error) & P1-8 (real cmap)
# ---------------------------------------------------------------------------


def test_latex_fails_closed_when_katex_missing_and_forbids_regex_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing_dir = tmp_path / "no-such-katex"
    monkeypatch.setenv("ALK_KATEX_DIR", str(missing_dir))
    monkeypatch.setattr("fi.alk.synth.document.latex.find_katex_dir", lambda _explicit=None: None)

    expr = r"\lim_{n \to \infty} \left(1 + \frac{1}{n}\right)^n = e"
    with pytest.raises(LatexRenderError, match="ALK_KATEX_DIR|/opt/katex"):
        build_katex_inline_assets()
    with pytest.raises(LatexRenderError, match="ALK_KATEX_DIR|/opt/katex"):
        render_latex_expression_png(expr)
    with pytest.raises(LatexRenderError, match="ALK_KATEX_DIR|/opt/katex"):
        build_document_template(family="latex_sheet", split="train", seed=7)
    with pytest.raises(LatexRenderError):
        latex_to_unicode_math(expr)
    with pytest.raises(LatexRenderError):
        latex_to_html_math(expr)
    with pytest.raises(LatexRenderError):
        render_latex_pillow(expr)


def test_latex_katex_enforces_throw_on_error_and_rejects_katex_error_dom(tmp_path: Path) -> None:
    stub_dir = _write_synthetic_katex_dist(tmp_path / "katex-valid")
    _head, init_script, used = build_katex_inline_assets(stub_dir)
    assert used is True
    assert "throwOnError: true" in init_script
    assert "throwOnError: false" not in init_script
    assert "try" not in init_script
    assert "catch" not in init_script
    assert ".katex-error" in init_script

    # Valid expression renders cleanly via Chromium + KaTeX.
    ok_res = render_latex_expression_png(
        r"\lim_{n \to \infty} \left(1 + \frac{1}{n}\right)^n = e",
        katex_dir=stub_dir,
        seed=7,
    )
    assert ok_res.backend == "chromium_katex"
    assert ok_res.typeset_katex is True
    with Image.open(io.BytesIO(ok_res.png_bytes)) as img:
        assert float(np.asarray(img.convert("RGB")).std()) > 2.0

    # Invalid LaTeX throws via throwOnError: true and is rejected!
    with pytest.raises(LatexRenderError, match="JS error|parse error|KaTeX"):
        render_latex_expression_png(r"\invalidcommand{1}", katex_dir=stub_dir, seed=7)

    # Even if a KaTeX implementation emits a .katex-error element without throwing, it is rejected!
    err_dom_dir = _write_synthetic_katex_dist(
        tmp_path / "katex-err-dom", emit_error_dom_without_throw=True
    )
    with pytest.raises(LatexRenderError, match=r"\.katex-error"):
        render_latex_expression_png(r"a^2 + b^2 = c^2", katex_dir=err_dom_dir, seed=7)

    # Document render quality gate also rejects .katex-error in latex_sheet HTML.
    bad_tmpl = build_document_template(
        family="latex_sheet", split="train", seed=12, katex_dir=err_dom_dir
    )
    bad_rendered = render_document_html(
        bad_tmpl.html,
        width=bad_tmpl.width,
        height=bad_tmpl.height,
        seed=12,
        template_family=bad_tmpl.family,
        template_variant=bad_tmpl.variant,
        font_paths=bad_tmpl.font_paths,
    )
    gate_res = make_document_quality_gate()(bad_rendered)
    assert not gate_res.passed
    assert gate_res.reason == "render_js_errors"


def test_font_cmap_coverage_fails_closed_and_verifies_real_binary_cmap() -> None:
    # 1. Missing/empty font_paths MUST fail closed (never ok(cmap_checked=False)!).
    unpinned_doc = RenderedDocument(
        png_bytes=b"png",
        image_width=100,
        image_height=100,
        viewport={"width": 100, "height": 100},
        gt_elements=(
            DomGtElement(
                key="title",
                role="title",
                field_type="string",
                inner_text="Hello World",
                text_content="Hello World",
                bbox=(10.0, 10.0, 90.0, 30.0),
                overflow=False,
                visible=True,
                font_family="AlkTrainSans",
            ),
        ),
        font_paths=(),
    )
    no_fonts = check_font_cmap_coverage(unpinned_doc)
    assert not no_fonts.passed
    assert no_fonts.reason == "missing_pinned_fonts"

    # 2. Real binary cmap check (NO monkeypatching!) on an on-disk Latin pinned font:
    #    - Pure Latin text passes with cmap_checked=True.
    #    - Unmapped Devanagari character U+0905 MUST be rejected as missing_glyphs!
    latin_fonts = resolve_pinned_font_paths("Latn", "train_validation")
    latin_doc_ok = RenderedDocument(
        png_bytes=b"png",
        image_width=100,
        image_height=100,
        viewport={"width": 100, "height": 100},
        gt_elements=(
            DomGtElement(
                key="title",
                role="title",
                field_type="string",
                inner_text="Invoice $1,250.00",
                text_content="Invoice $1,250.00",
                bbox=(10.0, 10.0, 90.0, 30.0),
                overflow=False,
                visible=True,
                font_family="AlkTrainSans",
            ),
        ),
        font_paths=latin_fonts,
    )
    good = check_font_cmap_coverage(latin_doc_ok)
    assert good.passed is True
    assert good.metrics["cmap_checked"] is True

    latin_doc_bad = RenderedDocument(
        png_bytes=b"png",
        image_width=100,
        image_height=100,
        viewport={"width": 100, "height": 100},
        gt_elements=(
            DomGtElement(
                key="title",
                role="title",
                field_type="string",
                inner_text="ABC\u0905",
                text_content="ABC\u0905",
                bbox=(10.0, 10.0, 90.0, 30.0),
                overflow=False,
                visible=True,
                font_family="AlkTrainSans",
            ),
        ),
        font_paths=latin_fonts,
    )
    bad = check_font_cmap_coverage(latin_doc_bad)
    assert not bad.passed
    assert bad.reason == "missing_glyphs"
    assert "U+0905" in bad.metrics["missing_codepoints"]


# ---------------------------------------------------------------------------
# 5. Custom field_schema override + P2 contract checks
# ---------------------------------------------------------------------------


def test_custom_field_schema_drives_generated_fields() -> None:
    custom_schema = {
        "cost_center": {"type": "string", "prefix": "CC"},
        "approved_budget": {"type": "currency", "min": 500, "max": 2500},
        "approval_date": {"type": "date"},
        "headcount_cap": {"type": "int", "min": 5, "max": 50},
        "expedited_review": {"type": "bool"},
    }
    spec = SynthSpec(
        modality="ocr_document",
        domain="invoice",
        count=3,
        seed=71,
        perturb_profile="clean",
        field_schema=custom_schema,
        extra={"task_families": ["fields"]},
    )
    rows, stats = generate_document_rows(spec)
    assert len(rows) == 3
    assert stats.accepted == 3
    for row in rows:
        ref = json.loads(row.reference_json)
        meta = json.loads(row.metadata_json)
        for key, schema_def in custom_schema.items():
            assert key in ref
            assert meta["field_types"][key] == schema_def["type"]
        # Confirm real document_fields_verifier grades the exact reference as PASSED (1.0).
        dec = document_fields_verifier(
            PredictionRecord(
                task=row.row_key,
                family=row.family,
                language=row.language,
                script=row.script,
                answer=row.reference_json,
                kind="fields",
                reference=ref,
                metadata=meta,
            )
        )
        assert dec.status == Status.PASSED
        assert dec.score == 1.0


def test_custom_field_schema_normalizes_json_types_and_binds_builtin_aliases() -> None:
    from collections import Counter
    import random
    import re

    from fi.alk.synth.document._pools import (
        generate_custom_field_values,
        normalize_schema_field_type,
        sample_invoice_data,
        sample_receipt_data,
    )
    from fi.alk.synth.document.templates import build_document_template

    # 1. JSON-Schema / Pydantic type aliases normalize to verifier canonical types.
    assert normalize_schema_field_type("number") == "decimal"
    assert normalize_schema_field_type("float") == "decimal"
    assert normalize_schema_field_type("integer") == "int"
    assert normalize_schema_field_type("boolean") == "bool"
    assert normalize_schema_field_type("array") == "string"
    assert normalize_schema_field_type("datetime") == "date"
    assert normalize_schema_field_type("money") == "currency"

    # Non-built-in keys using JSON-Schema aliases emit type-valid values (not XXX-9999).
    entries = generate_custom_field_values(
        {
            "discount_rate": "number",
            "retry_count": "integer",
            "is_verified": "boolean",
            "approved_at": "datetime",
        },
        random.Random(42),
    )
    by_key = {e.key: e for e in entries}
    assert by_key["discount_rate"].field_type == "decimal"
    assert re.fullmatch(r"\d+\.\d{2}", by_key["discount_rate"].value)
    assert by_key["retry_count"].field_type == "int"
    assert by_key["retry_count"].value.isdigit()
    assert by_key["is_verified"].field_type == "bool"
    assert by_key["is_verified"].value in {"Yes", "No"}
    assert by_key["approved_at"].field_type == "date"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", by_key["approved_at"].value)

    # 2. Connected-repo invoice schema (e.g. GST procurement agent) never duplicates
    # built-in data-gt keys or fabricates TOT-5896 / SUB-9541 / LIN-9335 filler.
    gst_schema = {
        "vendor_gstin": "string",
        "invoice_no": "string",
        "invoice_date": "date",
        "due_date": "date",
        "subtotal": "number",
        "tax": "number",
        "total": "number",
        "line_items": "array",
        "cost_center": "string",
    }
    inv = sample_invoice_data(random.Random(101), field_schema=gst_schema)
    cf_map = {cf.key: cf for cf in inv["custom_fields"]}
    # Built-in keys already rendered by the invoice template must be skipped.
    assert "subtotal" not in cf_map
    assert "due_date" not in cf_map
    # Alias keys must bind to the exact reconciled document values.
    assert cf_map["vendor_gstin"].value == inv["vendor"]["tax_id"]
    assert cf_map["invoice_no"].value == inv["invoice_number"]
    assert cf_map["invoice_date"].value == inv["issue_date"]
    assert cf_map["tax"].value == inv["tax_amount_str"]
    assert cf_map["tax"].field_type == "currency"
    assert cf_map["total"].value == inv["grand_total_str"]
    assert cf_map["total"].field_type == "currency"
    assert inv["lines"][0]["description"] in cf_map["line_items"].value
    assert not re.fullmatch(r"[A-Z]{3}-\d{4}", cf_map["line_items"].value)
    # Genuinely custom keys still generate deterministic values.
    assert re.fullmatch(r"COS-\d{4}", cf_map["cost_center"].value)

    # Built HTML must have zero duplicate data-gt attributes.
    tpl = build_document_template(
        family="invoice",
        split="train",
        seed=101,
        field_schema=gst_schema,
    )
    gt_counts = Counter(re.findall(r'data-gt="([^"]+)"', tpl.html))
    dupes = {k: v for k, v in gt_counts.items() if v > 1}
    assert dupes == {}, f"duplicate data-gt keys emitted: {dupes}"

    # 3. Receipt aliases bind cleanly without colliding with built-in total/subtotal.
    rcp = sample_receipt_data(
        random.Random(102),
        field_schema={"subtotal": "number", "tax": "number", "total": "number", "grand_total": "number"},
    )
    rcp_cf = {cf.key: cf for cf in rcp["custom_fields"]}
    assert "subtotal" not in rcp_cf
    assert "total" not in rcp_cf
    assert rcp_cf["tax"].value == rcp["tax_amount_str"]
    assert rcp_cf["grand_total"].value == rcp["total_str"]


def test_unknown_domain_raises_value_error() -> None:
    with pytest.raises(ValueError, match="unknown document domain"):
        resolve_domain_families("nonexistent_custom_domain_xyz")

    spec = SynthSpec(
        modality="ocr_document",
        domain="nonexistent_custom_domain_xyz",
        count=2,
        seed=5,
    )
    with pytest.raises(ValueError, match="unknown document domain"):
        generate_document_rows(spec)


def test_page_render_error_is_retried_and_skipped_not_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.synth.document import factory as doc_factory

    real_render = doc_factory.render_document_html
    call_count = 0

    def _flaky_render(*args: Any, **kwargs: Any) -> RenderedDocument:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise PageRenderError("transient Chromium crash on first attempt")
        return real_render(*args, **kwargs)

    monkeypatch.setattr(doc_factory, "render_document_html", _flaky_render)
    spec = SynthSpec(
        modality="ocr_document",
        domain="receipt",
        count=2,
        seed=404,
        perturb_profile="clean",
        extra={"task_families": ["fields"], "max_retries": 2},
    )
    rows, stats = generate_document_rows(spec)
    assert len(rows) == 2
    assert stats.accepted == 2
    assert stats.retried == 1
    assert stats.rejection_reasons.get("page_render_error") == 1


def test_page_ocr_rejects_candidate_when_occlusion_intersects_gt_block() -> None:
    spec = SynthSpec(
        modality="ocr_document",
        domain="article",
        count=1,
        seed=17,
        perturb_profile="clean",
        extra={
            "task_families": ["page_ocr"],
            "extra_operators": [("occlusion", {"coverage": 0.85, "max_avoid_attempts": 2})],
            "max_retries": 1,
        },
    )
    rows, stats = generate_document_rows(spec)
    assert rows == []
    assert stats.skipped == 1
    assert stats.skipped_by_reason.get("page_ocr_gt_occluded") == 1


# ---------------------------------------------------------------------------
# 6. All 5 degradation profiles & homography box validity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile", VALID_SCAN_PROFILES)
def test_all_five_degradation_profiles_and_homography_boxes(profile: str) -> None:
    tmpl = build_document_template(family="invoice", split="train", seed=33, difficulty="medium")
    rendered = render_document_html(
        tmpl.html,
        width=tmpl.width,
        height=tmpl.height,
        seed=33,
        template_family=tmpl.family,
        template_variant=tmpl.variant,
        font_paths=tmpl.font_paths,
    )
    degraded = degrade_document(rendered, profile=profile, seed=99)
    assert degraded.profile == profile
    assert degraded.image_width == rendered.image_width
    assert degraded.image_height == rendered.image_height
    assert len(degraded.surviving_elements) == len(rendered.gt_elements)
    assert degraded.dropped_keys == ()

    # Clean stripped PNG (zero EXIF/text metadata).
    with Image.open(io.BytesIO(degraded.png_bytes)) as img:
        assert img.mode == "RGB"
        assert img.size == (degraded.image_width, degraded.image_height)
        assert len(img.getexif()) == 0
        assert not img.info

    # Verify homography is identity for clean and non-identity for geometric scan profiles.
    h_mat = np.array(degraded.homography, dtype=np.float64)
    assert h_mat.shape == (3, 3)
    if profile == "clean":
        assert np.allclose(h_mat, np.eye(3))
        assert degraded.png_bytes == rendered.png_bytes
    else:
        assert not np.allclose(h_mat, np.eye(3))
        assert degraded.png_bytes != rendered.png_bytes

    # Every transformed layout region must pass strict score_layout bounds validation.
    regions = extract_layout_regions_from_gt(
        degraded.surviving_elements,
        width=degraded.image_width,
        height=degraded.image_height,
    )
    assert len(regions) >= 3
    score, metrics = score_layout(
        json.dumps(regions),
        regions,
        width=degraded.image_width,
        height=degraded.image_height,
    )
    assert score == 1.0
    assert metrics["exact_match"] is True


# ---------------------------------------------------------------------------
# 7. Occlusion-unreadable field dropping (NEVER guess occluded text!)
# ---------------------------------------------------------------------------


def test_occlusion_unreadable_fields_are_dropped_never_guessed() -> None:
    tmpl = build_document_template(family="kyc_form", split="train", seed=44, difficulty="medium")
    rendered = render_document_html(
        tmpl.html,
        width=tmpl.width,
        height=tmpl.height,
        seed=44,
        template_family=tmpl.family,
        template_variant=tmpl.variant,
        font_paths=tmpl.font_paths,
    )
    # Apply large coverage occlusion (0.65 -> covers ~80% of width/height) so it MUST intersect GT rects!
    degraded = degrade_document(
        rendered,
        profile="clean",
        extra_operators=[("occlusion", {"coverage": 0.65, "max_avoid_attempts": 4})],
        seed=1234,
    )
    assert len(degraded.unreadable_rect_indices) > 0
    assert len(degraded.dropped_keys) >= len(degraded.unreadable_rect_indices)

    dropped_set = set(degraded.dropped_keys)
    surviving_keys = {el.key for el in degraded.surviving_elements}
    assert dropped_set.isdisjoint(surviving_keys)

    fields, field_types = extract_fields_from_gt(degraded.surviving_elements)
    for dk in dropped_set:
        assert dk not in fields
        assert dk not in field_types


# ---------------------------------------------------------------------------
# 8. End-to-end build_document_corpus -> load_corpus_suite -> verify -> grade -> determinism
# ---------------------------------------------------------------------------


def test_e2e_build_verify_grade_all_four_verifiers_and_byte_determinism(
    tmp_path: Path, katex_dist_dir: Path
) -> None:
    # A. Invoice fields bundle -> document_fields.v1 + byte-identical determinism across 2 runs!
    inv_spec = SynthSpec(
        modality="ocr_document",
        domain="invoice",
        count=4,
        seed=2025,
        splits=(0.5, 0.25, 0.25),
        perturb_profile="office_scan",
        extra={"task_families": ["fields"]},
    )
    out_a = tmp_path / "inv_bundle_a"
    out_b = tmp_path / "inv_bundle_b"
    # Verify caller extra_proofs cannot overwrite authoritative computed proof keys!
    sealed_a = build_document_corpus(
        inv_spec,
        out_a,
        extra_proofs={"generator_version": "spoofed", "custom_tag": "kept"},
    )
    sealed_b = build_document_corpus(
        inv_spec,
        out_b,
        extra_proofs={"generator_version": "spoofed", "custom_tag": "kept"},
    )

    # Byte-identical determinism across 2 independent runs!
    assert sealed_a.document.snapshot == sealed_b.document.snapshot
    assert sealed_a.suite.digest == sealed_b.suite.digest
    assert sealed_a.blind_handles == sealed_b.blind_handles
    assert [s.sha256 for s in sealed_a.document.shards] == [
        s.sha256 for s in sealed_b.document.shards
    ]
    assert [s.sha256 for s in sealed_a.document.sources] == [
        s.sha256 for s in sealed_b.document.sources
    ]

    # Verify proofs metadata & held-out test template disjointness.
    proofs = json.loads((out_a / "suite" / "proofs.json").read_text(encoding="utf-8"))
    assert proofs["generator_version"] == GENERATOR_VERSION
    assert proofs["custom_tag"] == "kept"
    assert proofs["degradation_profile"] == "office_scan"
    assert proofs["quality_stats"]["accepted"] == 4
    tbs = proofs["templates_by_split"]
    assert set(tbs["train"]).isdisjoint(set(tbs["test"]))

    # load_corpus_suite & CLI `corpora verify --hosted` MUST pass!
    suite, doc, blind = load_corpus_suite(out_a / "suite", verify_hosted_license=True)
    assert suite.corpus.verifier_id == "document_fields.v1"
    assert doc.snapshot == sealed_a.document.snapshot
    assert len(blind) >= 1
    assert corpora_cli_main(["verify", "--bundle", str(out_a), "--hosted"]) == 0

    # Real CorpusReleases grading with document_fields.v1!
    releases = CorpusReleases(
        [(out_a / "environment", out_a / "suite")],
        access=CorpusAccess(root=out_a),
        verify_hosted_license=True,
    )
    try:
        ep = releases.open_episode(suite.name, split="test", index=0, task=None)
        parts = from_wire(ep.blocks)
        assert isinstance(parts[0], Media) and parts[0].kind == "image"
        ref_fields = _read_episode_reference(releases, ep)
        ep.set_answer(json.dumps(ref_fields, sort_keys=True))
        dec_ok = releases.grade(ep)
        assert dec_ok.status == Status.PASSED
        assert dec_ok.score == 1.0
        assert dec_ok.score_verifier == "document_fields.v1"

        ep_bad = releases.open_episode(suite.name, split="train", index=0, task=None)
        ep_bad.set_answer('{"wrong_key": "nope"}')
        dec_bad = releases.grade(ep_bad)
        assert dec_bad.status == Status.FAILED
        assert dec_bad.score == 0.0
    finally:
        releases.close()

    # B. Article multi-task bundle (page_ocr + layout) -> synthetic_dispatch.v1
    art_spec = SynthSpec(
        modality="ocr_document",
        domain="article",
        count=3,
        seed=88,
        splits=(0.66, 0.0, 0.34),
        perturb_profile="phone_photo",
        extra={"task_families": ["page_ocr", "layout"]},
    )
    art_out = tmp_path / "art_bundle"
    art_sealed = build_document_corpus(art_spec, art_out)
    assert corpora_cli_main(["verify", "--bundle", str(art_out), "--hosted"]) == 0
    art_suite, _art_doc, _art_blind = load_corpus_suite(art_out / "suite", verify_hosted_license=True)
    assert art_suite.corpus.verifier_id == "synthetic_dispatch.v1"

    art_rel = CorpusReleases(
        [(art_out / "environment", art_out / "suite")],
        access=CorpusAccess(root=art_out),
        verify_hosted_license=True,
    )
    try:
        seen_families: set[str] = set()
        for split_name in ("train", "test"):
            for idx in range(len(art_rel.task_handles(art_suite.name, split_name))):
                ep = art_rel.open_episode(art_suite.name, split=split_name, index=idx, task=None)
                fam = ep.door.task.family
                seen_families.add(fam)
                ref = _read_episode_reference(art_rel, ep)
                ep.set_answer(ref if isinstance(ref, str) else json.dumps(ref))
                dec = art_rel.grade(ep)
                assert dec.status == Status.PASSED
                assert dec.score == 1.0
                # Also verify standalone ocr_cer_verifier / layout_detection_verifier directly.
                rec = PredictionRecord(
                    task=ep.door.handle,
                    family=fam,
                    language=ep.door.task.language,
                    script=ep.door.task.metadata.get("script"),
                    answer=ref if isinstance(ref, str) else json.dumps(ref),
                    kind=ep.door.task.metadata.get("kind") or ("boxes" if fam == "layout_detection" else "text"),
                    reference=ref,
                    metadata=dict(ep.door.task.metadata),
                )
                if fam == "page_ocr":
                    assert ocr_cer_verifier(rec).status == Status.PASSED
                else:
                    assert layout_detection_verifier(rec).status == Status.PASSED
        assert seen_families == {"page_ocr", "layout_detection"}
    finally:
        art_rel.close()

    # C. Indic letter bundle -> multilingual_ocr.v1
    indic_spec = SynthSpec(
        modality="ocr_document",
        domain="indic_letter",
        count=3,
        seed=77,
        splits=(0.66, 0.0, 0.34),
        languages=["hi", "ta", "bn"],
        perturb_profile="fax",
    )
    indic_out = tmp_path / "indic_bundle"
    build_document_corpus(indic_spec, indic_out)
    assert corpora_cli_main(["verify", "--bundle", str(indic_out), "--hosted"]) == 0
    indic_suite, _, _ = load_corpus_suite(indic_out / "suite", verify_hosted_license=True)
    assert indic_suite.corpus.verifier_id == "multilingual_ocr.v1"

    indic_rel = CorpusReleases(
        [(indic_out / "environment", indic_out / "suite")],
        access=CorpusAccess(root=indic_out),
        verify_hosted_license=True,
    )
    try:
        ep = indic_rel.open_episode(indic_suite.name, split="test", index=0, task=None)
        ref_txt = _read_episode_reference(indic_rel, ep)
        ep.set_answer(ref_txt)
        dec = indic_rel.grade(ep)
        assert dec.status == Status.PASSED
        assert dec.score == 1.0
        assert multilingual_ocr_verifier(
            PredictionRecord(
                task=ep.door.handle,
                family="page_ocr",
                language=ep.door.task.language,
                script=ep.door.task.metadata.get("script"),
                answer=ref_txt,
                kind="text",
                reference=ref_txt,
                metadata=dict(ep.door.task.metadata),
            )
        ).status == Status.PASSED
    finally:
        indic_rel.close()

    # D. LaTeX equation sheet bundle -> latex_ocr_cer.v1 (requires KaTeX dist)
    latex_spec = SynthSpec(
        modality="ocr_document",
        domain="latex_sheet",
        count=3,
        seed=91,
        splits=(0.66, 0.0, 0.34),
        perturb_profile="thermal_faded",
        extra={"katex_dir": str(katex_dist_dir)},
    )
    latex_out = tmp_path / "latex_bundle"
    build_document_corpus(latex_spec, latex_out)
    assert corpora_cli_main(["verify", "--bundle", str(latex_out), "--hosted"]) == 0
    latex_suite, _, _ = load_corpus_suite(latex_out / "suite", verify_hosted_license=True)
    assert latex_suite.corpus.verifier_id == "latex_ocr_cer.v1"

    latex_rel = CorpusReleases(
        [(latex_out / "environment", latex_out / "suite")],
        access=CorpusAccess(root=latex_out),
        verify_hosted_license=True,
    )
    try:
        ep = latex_rel.open_episode(latex_suite.name, split="test", index=0, task=None)
        parts = from_wire(ep.blocks)
        assert isinstance(parts[0], Media) and parts[0].kind == "image"
        ref_tex = _read_episode_reference(latex_rel, ep)
        ep.set_answer(ref_tex)
        dec = latex_rel.grade(ep)
        assert dec.status == Status.PASSED
        assert dec.score == 1.0
        assert dec.score_verifier == "latex_ocr_cer.v1"
        assert latex_ocr_verifier(
            PredictionRecord(
                task=ep.door.handle,
                family="latex_ocr",
                language="en",
                script="Latn",
                answer="wrong_latex",
                kind="text",
                reference=ref_tex,
            )
        ).status == Status.FAILED
    finally:
        latex_rel.close()

    assert art_sealed.suite.digest


def test_wave0_generate_document_rows_enforces_destruction_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave 0: generate_document_rows must enforce check_destructive_occlusion_budget."""
    from fi.alk.synth.document import factory as doc_factory_mod
    from fi.alk.synth.document.degrade import DegradedDocument

    orig_degrade = doc_factory_mod.degrade_document

    def _over_destroyed_degrade(*args: Any, **kwargs: Any) -> DegradedDocument:
        deg = orig_degrade(*args, **kwargs)
        return DegradedDocument(
            png_bytes=deg.png_bytes,
            image_width=deg.image_width,
            image_height=deg.image_height,
            profile=deg.profile,
            homography=deg.homography,
            operators_applied=deg.operators_applied,
            surviving_elements=deg.surviving_elements,
            dropped_keys=deg.dropped_keys or ("vendor_name", "invoice_number", "grand_total"),
            unreadable_rect_indices=deg.unreadable_rect_indices,
            seed=deg.seed,
            occluded_fields=deg.occluded_fields or ("vendor_name", "invoice_number", "grand_total"),
            field_metadata=deg.field_metadata,
            destroyed_fraction=0.95,
            occlusion_fractions=deg.occlusion_fractions,
        )

    monkeypatch.setattr(doc_factory_mod, "degrade_document", _over_destroyed_degrade)
    spec = SynthSpec(
        modality="ocr_document",
        domain="invoice",
        count=1,
        seed=42,
        perturb_profile="clean",
        extra={"task_families": ["fields"], "max_retries": 1},
    )
    rows, stats = generate_document_rows(spec)
    assert rows == []
    assert stats.rejection_reasons.get("excessive_gt_destruction", 0) >= 1
