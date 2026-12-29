"""Tests for Option 2: True Multi-Page Document Synthesis, Multi-Image/PDF Delivery, and media_pages[] Contract."""

from __future__ import annotations

import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from fi.alk.harness.design import materialization as mat_mod
from fi.alk.harness.folder import clean_scenario_document
from fi.alk.harness.materialized_runner import (
    MaterializedGrade,
    _build_multimodal_user_content,
    build_materialized_corpus_episode,
    prepare_scenario_media_input,
    stage_scenario_media,
)
from fi.alk.harness.releases import ReleaseError
from fi.alk.synth.document import factory as doc_factory
from fi.alk.synth.document.pages import RenderedDocumentPacket
from fi.alk.synth.document.render import DomGtElement, RenderedDocument
from fi.alk.synth.document.templates import RenderedTemplateSpec


def _make_distinct_page_png(label_color: tuple[int, int, int], stripe_y: int) -> bytes:
    img = Image.new("RGB", (600, 800), (248, 248, 248))
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 560, 120), fill=label_color)
    draw.rectangle((40, stripe_y, 560, stripe_y + 90), fill=(35, 45, 65))
    # Draw crisp high-contrast ink strokes inside synthetic field regions and footer so
    # production crop-legibility and fill-ratio gates validate genuine text contrast.
    for x in range(56, 270, 14):
        draw.rectangle((x, 58, x + 6, 82), fill=(252, 252, 252))
    for x in range(56, 410, 14):
        draw.rectangle((x, stripe_y + 18, x + 6, stripe_y + 42), fill=(252, 252, 252))
    for x in range(56, 252, 14):
        draw.rectangle((x, 568, x + 6, 592), fill=(20, 28, 40))
    draw.rectangle((40, 700, 560, 720), fill=(40, 48, 60))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_three_page_packet(font_paths: tuple[str, ...] = ()) -> RenderedDocumentPacket:
    p1 = RenderedDocument(
        png_bytes=_make_distinct_page_png((30, 64, 175), 180),
        image_width=600,
        image_height=800,
        viewport={"width": 600, "height": 800},
        gt_elements=(
            DomGtElement(
                key="page_1_header",
                role="title",
                field_type="string",
                inner_text="TAX INVOICE PAGE 1",
                text_content="TAX INVOICE PAGE 1",
                bbox=(40.0, 20.0, 300.0, 44.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=0,
            ),
            DomGtElement(
                key="invoice_number",
                role="field",
                field_type="string",
                inner_text="INV-MP-2026-001",
                text_content="INV-MP-2026-001",
                bbox=(50.0, 50.0, 280.0, 90.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=0,
            ),
            DomGtElement(
                key="vendor_name",
                role="field",
                field_type="string",
                inner_text="Apex MultiPage Logistics Pvt Ltd",
                text_content="Apex MultiPage Logistics Pvt Ltd",
                bbox=(50.0, 190.0, 420.0, 230.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=0,
            ),
        ),
        errors=(),
        template_family="invoice",
        font_paths=font_paths,
    )
    p2 = RenderedDocument(
        png_bytes=_make_distinct_page_png((15, 118, 110), 320),
        image_width=600,
        image_height=800,
        viewport={"width": 600, "height": 800},
        gt_elements=(
            DomGtElement(
                key="invoice_number",
                role="field",
                field_type="string",
                inner_text="INV-MP-2026-001",
                text_content="INV-MP-2026-001",
                bbox=(50.0, 50.0, 280.0, 90.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=1,
            ),
            DomGtElement(
                key="page_2_table",
                role="table",
                field_type="string",
                inner_text="Line Items Continued",
                text_content="Line Items Continued",
                bbox=(40.0, 200.0, 520.0, 300.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=1,
            ),
            DomGtElement(
                key="subtotal_amount",
                role="field",
                field_type="currency",
                inner_text="84,500.00",
                text_content="84,500.00",
                bbox=(50.0, 330.0, 260.0, 370.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=1,
            ),
        ),
        errors=(),
        template_family="invoice",
        font_paths=font_paths,
    )
    p3 = RenderedDocument(
        png_bytes=_make_distinct_page_png((147, 51, 234), 480),
        image_width=600,
        image_height=800,
        viewport={"width": 600, "height": 800},
        gt_elements=(
            DomGtElement(
                key="page_3_summary",
                role="table",
                field_type="string",
                inner_text="Tax Summary & Totals",
                text_content="Tax Summary & Totals",
                bbox=(40.0, 360.0, 520.0, 460.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=2,
            ),
            DomGtElement(
                key="tax_amount",
                role="field",
                field_type="currency",
                inner_text="15,210.00",
                text_content="15,210.00",
                bbox=(50.0, 490.0, 240.0, 530.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=2,
            ),
            DomGtElement(
                key="grand_total",
                role="field",
                field_type="currency",
                inner_text="99,710.00",
                text_content="99,710.00",
                bbox=(50.0, 560.0, 260.0, 600.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=2,
            ),
        ),
        errors=(),
        template_family="invoice",
        font_paths=font_paths,
    )
    return RenderedDocumentPacket(
        pages=(p1, p2, p3),
        pdf_bytes=None,
        fields={
            "invoice_number": "INV-MP-2026-001",
            "vendor_name": "Apex MultiPage Logistics Pvt Ltd",
            "subtotal_amount": "84,500.00",
            "tax_amount": "15,210.00",
            "grand_total": "99,710.00",
        },
        field_types={
            "invoice_number": "string",
            "vendor_name": "string",
            "subtotal_amount": "currency",
            "tax_amount": "currency",
            "grand_total": "currency",
        },
        field_pages={
            "invoice_number": 0,
            "vendor_name": 0,
            "subtotal_amount": 1,
            "tax_amount": 2,
            "grand_total": 2,
        },
        carried_forward_fields={"invoice_number": "INV-MP-2026-001"},
        device_scale_factor=2.0,
        template_family="invoice",
        template_variant="invoice_gst_tally",
        font_paths=font_paths,
    )


def test_three_page_invoice_degrades_all_pages_builds_pdf_and_merges_gt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_tmpl = doc_factory.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split="train",
        seed=42,
    )
    packet = _make_three_page_packet(font_paths=real_tmpl.font_paths)
    fake_tmpl = RenderedTemplateSpec(
        family="invoice",
        variant="invoice_gst_tally",
        split="train",
        difficulty="medium",
        language="en",
        script="Latn",
        width=600,
        height=800,
        html="<html><body>3-page invoice</body></html>",
        data={"is_multipage": True, "page_count": 3},
        font_paths=real_tmpl.font_paths,
    )
    monkeypatch.setattr(doc_factory, "build_document_template", lambda **_kw: fake_tmpl)
    monkeypatch.setattr(
        doc_factory, "render_multipage_document", lambda *_a, **_kw: packet
    )

    res = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
            "mutations": [
                {"op": "black_redaction", "target_field": "grand_total"},
            ],
        },
        seed=42,
        split="train",
    )

    assert res.quality["passed"] is True, res.quality
    assert len(res.media_pages) == 3
    assert res.metadata["page_count"] == 3
    assert res.media_bytes == res.media_pages[0]["media_bytes"]

    # All 3 pages produce valid, distinct PNGs degraded from the original renders.
    page_hashes = set()
    for idx, pg in enumerate(res.media_pages):
        assert pg["page_number"] == idx + 1
        assert pg["media_mime"] == "image/png"
        assert pg["media_kind"] == "image"
        raw = pg["media_bytes"]
        assert raw.startswith(b"\x89PNG\r\n\x1a\n")
        assert raw != packet.pages[idx].png_bytes
        page_hashes.add(hashlib.sha256(raw).hexdigest())
    assert len(page_hashes) == 3

    # Valid 3-page PDF assembled directly from the 3 degraded RGB page images.
    assert res.pdf_bytes is not None
    assert res.pdf_bytes.startswith(b"%PDF-")
    pdf_page_count = len(re.findall(rb"/Type\s*/Page\b", res.pdf_bytes))
    assert pdf_page_count == 3

    # Merged GT includes fields from pages 1, 2, and 3; targeted redaction hit ONLY page 3!
    fields = res.ground_truth["fields"]
    assert fields["invoice_number"] == "INV-MP-2026-001"
    assert fields["vendor_name"] == "Apex MultiPage Logistics Pvt Ltd"
    assert fields["subtotal_amount"] == "84,500.00"
    assert fields["tax_amount"] == "15,210.00"
    assert fields["grand_total"] is None
    assert "grand_total" in res.ground_truth["occluded_fields"]
    assert res.verifier_id == "document_fields_with_damage.v1"

    # F5: Page text joins all 3 pages in natural reading order with plain "\n\n" (no synthetic markers).
    page_text = res.ground_truth["page_text"]
    assert "TAX INVOICE PAGE 1" in page_text
    assert "Line Items Continued" in page_text
    assert "Tax Summary & Totals" in page_text
    assert "--- Page" not in page_text
    assert (
        page_text
        == "TAX INVOICE PAGE 1\n\nLine Items Continued\n\nTax Summary & Totals"
    )

    # Damage record for targeted redaction is tagged with page_number == 3 only.
    assert res.ground_truth["damage_records"]
    assert all(rec["page_number"] == 3 for rec in res.ground_truth["damage_records"])

    # Layout regions include page_number tags across all 3 pages.
    region_pages = {r["page_number"] for r in res.ground_truth["layout_regions"]}
    assert region_pages == {1, 2, 3}


def test_real_chromium_multipage_invoice_gst_tally_end_to_end() -> None:
    res = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
        },
        seed=77,
        split="train",
    )
    assert res.quality["passed"] is True, res.quality
    assert len(res.media_pages) >= 2
    assert res.metadata["page_count"] == len(res.media_pages)
    assert res.media_bytes == res.media_pages[0]["media_bytes"]
    assert res.pdf_bytes is not None and res.pdf_bytes.startswith(b"%PDF-")
    assert len(re.findall(rb"/Type\s*/Page\b", res.pdf_bytes)) == len(res.media_pages)
    assert len(
        {hashlib.sha256(p["media_bytes"]).hexdigest() for p in res.media_pages}
    ) == len(res.media_pages)
    # F5: Natural reading order with plain "\n\n" (no synthetic "--- Page N ---" markers).
    assert "--- Page" not in res.ground_truth["page_text"]
    assert "\n\n" in res.ground_truth["page_text"]


def test_workspace_seal_runner_and_corpus_episode_multipage_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_tmpl = doc_factory.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split="test",
        seed=42,
    )
    packet = _make_three_page_packet(font_paths=real_tmpl.font_paths)
    fake_tmpl = RenderedTemplateSpec(
        family="invoice",
        variant="invoice_gst_tally",
        split="test",
        difficulty="medium",
        language="en",
        script="Latn",
        width=600,
        height=800,
        html="<html><body>3-page invoice</body></html>",
        data={"is_multipage": True, "page_count": 3},
        font_paths=real_tmpl.font_paths,
    )
    monkeypatch.setattr(doc_factory, "build_document_template", lambda **_kw: fake_tmpl)
    monkeypatch.setattr(
        doc_factory, "render_multipage_document", lambda *_a, **_kw: packet
    )

    ws = tmp_path / "mp_ws"
    summary, is_err = mat_mod.materialize_scenario_in_workspace(
        ws,
        design_name="multipage_invoice_env",
        modality="ocr_document",
        args={
            "name": "Three Page GST Invoice",
            "scenario_key": "three_page_gst_invoice",
            "brief": "3-page scanned GST invoice spanning line items and final grand total on page 3.",
            "prompt": "Audit this 3-page GST invoice and return all structured fields as JSON.",
            "passes_when": "Extracts all visible header, subtotal, tax, and grand total fields across all 3 pages.",
            "use_case": "Multi-page Extraction",
            "split": "test",
            "sub_goals": ["field:grand_total"],
            "materialization": {
                "type": "document",
                "spec": {
                    "family": "invoice",
                    "template_variant": "invoice_gst_tally",
                    "perturb_profile": "office_scan",
                },
            },
        },
    )
    assert is_err is False, summary
    assert summary["page_count"] == 3
    assert summary["pdf_path"] == "scenarios/three_page_gst_invoice/document.pdf"

    sc_dir = ws / "scenarios" / "three_page_gst_invoice"
    for fname in (
        "media.png",
        "page_1.png",
        "page_2.png",
        "page_3.png",
        "document.pdf",
    ):
        assert (sc_dir / fname).is_file()

    sc_doc = json.loads((sc_dir / "scenario.json").read_text(encoding="utf-8"))
    assert sc_doc["media_path"] == "scenarios/three_page_gst_invoice/media.png"
    assert sc_doc["metadata"]["page_count"] == 3
    assert (
        sc_doc["metadata"]["pdf_path"]
        == "scenarios/three_page_gst_invoice/document.pdf"
    )
    assert len(sc_doc["media_pages"]) == 3
    for idx, page in enumerate(sc_doc["media_pages"], start=1):
        assert set(page.keys()) == {
            "page_number",
            "media_artifact_id",
            "media_path",
            "media_mime",
            "media_kind",
        }
        assert page["page_number"] == idx
        assert page["media_path"] == f"scenarios/three_page_gst_invoice/page_{idx}.png"
        assert page["media_artifact_id"].startswith("sha256:")
        assert len(page["media_artifact_id"]) == 71

    # clean_scenario_document preserves media_pages verbatim (no redaction mangling).
    assert clean_scenario_document(sc_doc)["media_pages"] == sc_doc["media_pages"]

    # Finalize & seal verification passes cleanly!
    fin = mat_mod.finalize_materialized_workspace(ws, modality="ocr_document")
    assert fin["materialized_count"] == 1
    sealed_meta = mat_mod.verify_materialized_scenario_sealed(
        ws, "three_page_gst_invoice", "scenarios/three_page_gst_invoice"
    )
    assert sealed_meta["verifier_id"] == "document_fields.v1"

    # materialized_runner sends ALL 3 pages as sequential image_url content parts AND stages PDF!
    work_dir = tmp_path / "work"
    mi = prepare_scenario_media_input(ws, work_dir, "three_page_gst_invoice")
    assert mi is not None
    assert isinstance(mi.content, list)
    assert mi.content[0]["type"] == "text"
    image_parts = [p for p in mi.content if p.get("type") == "image_url"]
    assert len(image_parts) == 3
    assert len({p["image_url"]["url"] for p in image_parts}) == 3
    assert len(mi.media) == 3
    assert mi.pdf_path.endswith("document.pdf")
    assert Path(mi.pdf_path).is_file()
    mi_dict = mi.as_dict()
    assert len(mi_dict["media_paths"]) == 3
    assert mi_dict["media_pdf_path"] == mi.pdf_path

    # build_materialized_corpus_episode emits strictly the 4 allowed receipt keys per page.
    grade = MaterializedGrade(
        verifier_id="document_fields.v1",
        graded=True,
        passed=True,
        score=1.0,
        reason="exact match",
    )
    ce = build_materialized_corpus_episode(sc_doc, grade)
    assert len(ce["media_pages"]) == 3
    for idx, rp in enumerate(ce["media_pages"], start=1):
        assert set(rp.keys()) == {
            "page_number",
            "media_artifact_id",
            "media_mime",
            "media_kind",
        }
        assert rp["page_number"] == idx
        assert "media_path" not in rp
    assert ce["reference_redacted"] is True


def test_multipage_path_traversal_and_digest_tamper_rejected(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    sc_dir = bundle / "scenarios" / "doc_a"
    other_dir = bundle / "scenarios" / "doc_b"
    sc_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)
    p1_bytes = _make_distinct_page_png((10, 20, 30), 100)
    (sc_dir / "media.png").write_bytes(p1_bytes)
    (sc_dir / "page_1.png").write_bytes(p1_bytes)
    (other_dir / "page_2.png").write_bytes(p1_bytes)
    (tmp_path / "secret.png").write_bytes(p1_bytes)
    (sc_dir / "page_sym.png").symlink_to(tmp_path / "secret.png")

    base_doc: dict[str, Any] = {
        "key": "doc_a",
        "scenario_key": "doc_a",
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/doc_a/media.png",
        "media_artifact_id": "sha256:" + hashlib.sha256(p1_bytes).hexdigest(),
    }

    for bad_path in (
        "scenarios/doc_a/../../secret.png",
        "scenarios/doc_b/page_2.png",
        "/etc/passwd",
        "scenarios/doc_a/page_sym.png",
    ):
        bad_doc = {
            **base_doc,
            "media_pages": [
                {
                    "page_number": 1,
                    "media_artifact_id": base_doc["media_artifact_id"],
                    "media_path": "scenarios/doc_a/page_1.png",
                    "media_mime": "image/png",
                    "media_kind": "image",
                },
                {
                    "page_number": 2,
                    "media_artifact_id": base_doc["media_artifact_id"],
                    "media_path": bad_path,
                    "media_mime": "image/png",
                    "media_kind": "image",
                },
            ],
        }
        with pytest.raises((ValueError, FileNotFoundError)):
            _build_multimodal_user_content(bundle, bad_doc, "Extract fields.")
        with pytest.raises((ValueError, FileNotFoundError)):
            stage_scenario_media(
                bundle, tmp_path / "work", "doc_a", scenario_doc=bad_doc
            )
        with pytest.raises(ReleaseError):
            mat_mod._verify_media_pages_and_pdf(bundle, bad_doc, "doc_a")

    # Digest mismatch rejected at verification time.
    tampered_doc = {
        **base_doc,
        "media_pages": [
            {
                "page_number": 1,
                "media_artifact_id": "sha256:" + "0" * 64,
                "media_path": "scenarios/doc_a/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            }
        ],
    }
    with pytest.raises(ReleaseError) as exc_info:
        mat_mod._verify_media_pages_and_pdf(bundle, tampered_doc, "doc_a")
    assert exc_info.value.code == "design_media_digest_mismatch"

    # >20 pages rejected at verification time.
    over_cap_doc = {
        **base_doc,
        "media_pages": [
            {
                "page_number": i,
                "media_artifact_id": base_doc["media_artifact_id"],
                "media_path": "scenarios/doc_a/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            }
            for i in range(1, 22)
        ],
    }
    with pytest.raises(ReleaseError) as cap_exc:
        mat_mod._verify_media_pages_and_pdf(bundle, over_cap_doc, "doc_a")
    assert cap_exc.value.code == "design_media_invalid"


def test_callback_and_subprocess_adapters_multipage_and_pdf_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    inputs_dir = tmp_path / "inputs" / "doc_mp"
    inputs_dir.mkdir(parents=True)
    p1 = inputs_dir / "page_1.png"
    p2 = inputs_dir / "page_2.png"
    p3 = inputs_dir / "page_3.png"
    pdf = inputs_dir / "document.pdf"
    for f in (p1, p2, p3):
        f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

    monkeypatch.setenv("ALK_MEDIA_ALLOWED_ROOT", str(tmp_path / "inputs"))
    monkeypatch.setenv(
        "ALK_SUBPROCESS_COMMAND", json.dumps(["echo", "{ALK_MEDIA_PATH}"])
    )
    from fi.alk.harness import callback_http_adapter

    sub_path = (
        Path(callback_http_adapter.__file__).parent / "subprocess_http_adapter.py"
    )
    spec = importlib.util.spec_from_file_location("_test_sub_adapter", sub_path)
    assert spec is not None and spec.loader is not None
    subprocess_http_adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(subprocess_http_adapter)

    base_payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": "Extract totals."}],
        "new_message": {"role": "user", "content": "Extract totals."},
        "metadata": {
            "media": [
                {"path": str(p1), "mime": "image/png", "page_number": 1},
                {"path": str(p2), "mime": "image/png", "page_number": 2},
                {"path": str(p3), "mime": "image/png", "page_number": 3},
            ],
            "media_paths": [str(p1), str(p2), str(p3)],
            "media_pdf_path": str(pdf),
        },
    }

    # 1. Default callback receives page 1 PNG as media_path (backwards-compatible) + all 3 in media_paths + pdf_path.
    seen_default: dict[str, Any] = {}

    def _cb_default(
        prompt: str,
        media_path: str = "",
        media_paths: list[str] | None = None,
        media_pdf_path: str = "",
    ) -> str:
        seen_default.update(
            prompt=prompt,
            media_path=media_path,
            media_paths=media_paths,
            media_pdf_path=media_pdf_path,
        )
        return "ok"

    callback_http_adapter._call_with_introspection(_cb_default, base_payload)
    assert seen_default["media_path"] == str(p1)
    assert seen_default["media_paths"] == [str(p1), str(p2), str(p3)]
    assert seen_default["media_pdf_path"] == str(pdf)

    # 2. PDF-accepting callback receives document.pdf as media_path!
    pdf_payload = {
        **base_payload,
        "metadata": {
            **base_payload["metadata"],
            "media_input": {"mode": "file_path", "accepts_pdf": True},
        },
    }
    seen_pdf: dict[str, Any] = {}

    def _cb_pdf(prompt: str, media_path: str = "") -> str:
        seen_pdf.update(prompt=prompt, media_path=media_path)
        return "ok"

    callback_http_adapter._call_with_introspection(_cb_pdf, pdf_payload)
    assert seen_pdf["media_path"] == str(pdf)

    # 3. Subprocess adapter extracts page 1 by default and PDF when accepted_mimes includes application/pdf.
    eff_default, entries_def, paths_def, pdf_def = (
        subprocess_http_adapter._extract_media(base_payload)
    )
    assert eff_default == str(p1)
    assert len(entries_def) == 3
    assert paths_def == [str(p1), str(p2), str(p3)]
    assert pdf_def == str(pdf)

    pdf_sub_payload = {
        **base_payload,
        "metadata": {
            **base_payload["metadata"],
            "media_input": {"accepted_mimes": ["application/pdf"]},
        },
    }
    eff_pdf, _, _, _ = subprocess_http_adapter._extract_media(pdf_sub_payload)
    assert eff_pdf == str(pdf)


# =============================================================================
# Opus Forensic Audit Regression Tests (F1–F14, F16)
# =============================================================================


def _patch_three_page_doc(
    monkeypatch: pytest.MonkeyPatch,
    *,
    split: str = "train",
    packet: RenderedDocumentPacket | None = None,
) -> RenderedDocumentPacket:
    real_tmpl = doc_factory.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split=split,
        seed=42,
    )
    pkt = packet or _make_three_page_packet(font_paths=real_tmpl.font_paths)
    fake_tmpl = RenderedTemplateSpec(
        family="invoice",
        variant="invoice_gst_tally",
        split=split,
        difficulty="medium",
        language="en",
        script="Latn",
        width=600,
        height=800,
        html="<html><body>3-page invoice</body></html>",
        data={"is_multipage": True, "page_count": len(pkt.pages)},
        font_paths=real_tmpl.font_paths,
    )
    monkeypatch.setattr(doc_factory, "build_document_template", lambda **_kw: fake_tmpl)
    monkeypatch.setattr(
        doc_factory, "render_multipage_document", lambda *_a, **_kw: pkt
    )
    return pkt


def test_f1_f14_multipage_layout_grading_and_prompts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness.corpora.layout import score_layout
    from fi.alk.harness.materialized_runner import grade_materialized_response

    _patch_three_page_doc(monkeypatch, split="train")

    # Multi-page layout materialization + prompt (F1 + F14)
    res_layout = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "task_family": "layout",
            "perturb_profile": "office_scan",
        },
        seed=42,
        split="train",
    )
    assert res_layout.quality["passed"] is True, res_layout.quality
    assert res_layout.verifier_id == "layout_detection.v1"
    assert '"page_number"' in res_layout.prompt
    assert "3 invoice pages" in res_layout.prompt
    assert res_layout.metadata["page_dimensions"] == {
        "1": [600, 800],
        "2": [600, 800],
        "3": [600, 800],
    }

    gt_regions = res_layout.ground_truth["layout_regions"]
    assert {r["page_number"] for r in gt_regions} == {1, 2, 3}

    # Exact prediction grades 1.0 / passed via grade_materialized_response.
    sc_doc = {
        "key": "mp_layout",
        "verifier_id": "layout_detection.v1",
        "metadata": res_layout.metadata,
    }
    grade_ok = grade_materialized_response(
        sc_doc, res_layout.ground_truth, answer=json.dumps(gt_regions)
    )
    assert grade_ok.passed is True
    assert grade_ok.score == pytest.approx(1.0)

    # Wrong page_number on every region MUST NOT match (score == 0.0)!
    wrong_page_pred = [
        {**r, "page_number": (r["page_number"] % 3) + 1} for r in gt_regions
    ]
    grade_wrong_page = grade_materialized_response(
        sc_doc, res_layout.ground_truth, answer=json.dumps(wrong_page_pred)
    )
    assert grade_wrong_page.passed is False
    assert grade_wrong_page.score == pytest.approx(0.0)

    # Out-of-bounds bbox for per-page dimensions is rejected.
    oob_pred = [{"page_number": 2, "label": "table", "bbox": [0, 0, 999, 999]}]
    oob_score, oob_meta = score_layout(
        json.dumps(oob_pred),
        gt_regions,
        page_dimensions={1: (600, 800), 2: (600, 800), 3: (600, 800)},
    )
    assert oob_score == 0.0
    assert oob_meta["valid_format"] is False

    # Single-page layout STILL rejects unexpected "page_number" key (100% backward compat).
    single_ref = [{"label": "title", "bbox": [40.0, 20.0, 300.0, 44.0]}]
    single_with_page = [
        {"page_number": 1, "label": "title", "bbox": [40.0, 20.0, 300.0, 44.0]}
    ]
    single_score, single_meta = score_layout(
        json.dumps(single_with_page), single_ref, width=600, height=800
    )
    assert single_score == 0.0
    assert single_meta["valid_format"] is False

    # Multi-page fields prompt says "these 3 invoice pages" (not "this image").
    res_fields = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "task_family": "fields",
            "perturb_profile": "office_scan",
        },
        seed=42,
        split="train",
    )
    assert "3 invoice pages" in res_fields.prompt
    assert "this image" not in res_fields.prompt


def test_f2_carried_forward_field_overwrite_single_owning_page_and_gt_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_three_page_doc(monkeypatch, split="train")

    # 1. Unrouted handwritten_overwrite with explicit new_value applies consistently to ALL
    #    pages owning repeated field invoice_number (pages 1 & 2) so they never disagree!
    res = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
            "mutations": [
                {
                    "op": "handwritten_overwrite",
                    "target_field": "invoice_number",
                    "new_value": "INV-MP-2026-999-REV",
                }
            ],
        },
        seed=42,
        split="train",
    )
    assert res.quality["passed"] is True, res.quality
    damage = res.ground_truth["damage_records"]
    overwrite_recs = [rec for rec in damage if rec.get("op") == "handwritten_overwrite"]
    assert {rec["page_number"] for rec in overwrite_recs} == {1, 2}
    assert res.ground_truth["fields"]["invoice_number"] == "INV-MP-2026-999-REV"
    inv_meta = res.ground_truth["field_metadata"]["invoice_number"]
    assert inv_meta.get("was_overwritten") is True
    assert inv_meta.get("corrected_value") == "INV-MP-2026-999-REV"
    consistency_gate = next(
        g for g in res.quality["gate_results"] if g["gate"] == "field_value_consistency"
    )
    assert consistency_gate["passed"] is True

    # 2. Unrouted handwritten_overwrite WITHOUT explicit corrected_text resolves ONE shared
    #    value per packet and applies it identically across pages 1 & 2 (P1-A).
    res_auto = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
            "mutations": [
                {
                    "op": "handwritten_overwrite",
                    "target_field": "invoice_number",
                }
            ],
        },
        seed=42,
        split="train",
    )
    assert res_auto.quality["passed"] is True, res_auto.quality
    assert res_auto.ground_truth["fields"]["invoice_number"] != "INV-MP-2026-001"
    auto_recs = [
        rec
        for rec in res_auto.ground_truth["damage_records"]
        if rec.get("op") == "handwritten_overwrite"
    ]
    assert {rec["page_number"] for rec in auto_recs} == {1, 2}

    # 3. Explicit conflicting overwrites across pages MUST fail quality gate with
    #    reason="field_value_inconsistent" (P1-A).
    res_conflict = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
            "max_retries": 0,
            "mutations": [
                {
                    "op": "handwritten_overwrite",
                    "target_field": "invoice_number",
                    "page_number": 1,
                    "new_value": "INV-CONFLICT-A",
                },
                {
                    "op": "handwritten_overwrite",
                    "target_field": "invoice_number",
                    "page_number": 2,
                    "new_value": "INV-CONFLICT-B",
                },
            ],
        },
        seed=42,
        split="train",
    )
    assert res_conflict.quality["passed"] is False
    conflict_gate = next(
        g
        for g in res_conflict.quality["gate_results"]
        if g["gate"] == "field_value_consistency"
    )
    assert conflict_gate["passed"] is False
    assert conflict_gate["reason"] == "field_value_inconsistent"
    assert "invoice_number" in conflict_gate["metrics"]["inconsistent_fields"]


def test_f3_f9_f16_pdf_determinism_1_5s_digest_and_tamper_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from fi.alk.synth.materialize import compute_materialization_digest

    _patch_three_page_doc(monkeypatch, split="train")
    spec = {
        "family": "invoice",
        "template_variant": "invoice_gst_tally",
        "perturb_profile": "office_scan",
    }
    res1 = doc_factory.materialize_document(spec, seed=42, split="train")
    time.sleep(1.5)
    res2 = doc_factory.materialize_document(spec, seed=42, split="train")

    assert res1.pdf_bytes is not None and res2.pdf_bytes is not None
    assert res1.pdf_bytes == res2.pdf_bytes
    # P1-N1: Valid PDF xref table (startxref points directly to b"xref", not shifted by regex!).
    m_xref = re.search(rb"startxref\s+(\d+)\s+%%EOF", res1.pdf_bytes)
    assert m_xref is not None
    assert res1.pdf_bytes[int(m_xref.group(1)) :].startswith(b"xref")
    assert (
        hashlib.sha256(res1.pdf_bytes).hexdigest()
        == hashlib.sha256(res2.pdf_bytes).hexdigest()
    )
    assert res1.digest == res2.digest
    assert res1.metadata["pdf_sha256"] == (
        f"sha256:{hashlib.sha256(res1.pdf_bytes).hexdigest()}"
    )

    # Digest MUST change if pdf_bytes changes (F3).
    d_a = compute_materialization_digest(
        media_kind="image",
        media_mime="image/png",
        media_bytes=res1.media_bytes,
        sample_rate=None,
        ground_truth=res1.ground_truth,
        prompt=res1.prompt,
        verifier_id=res1.verifier_id,
        media_pages=res1.media_pages,
        pdf_bytes=b"%PDF-1.4\na",
    )
    d_b = compute_materialization_digest(
        media_kind="image",
        media_mime="image/png",
        media_bytes=res1.media_bytes,
        sample_rate=None,
        ground_truth=res1.ground_truth,
        prompt=res1.prompt,
        verifier_id=res1.verifier_id,
        media_pages=res1.media_pages,
        pdf_bytes=b"%PDF-1.4\nb",
    )
    assert d_a != d_b

    # F9: Seal and staging MUST reject non-.pdf pdf_path, non-%PDF- bytes, and tampered pdf_sha256.
    bundle = tmp_path / "bundle_pdf"
    sc_dir = bundle / "scenarios" / "doc_pdf"
    sc_dir.mkdir(parents=True)
    p1 = _make_distinct_page_png((10, 20, 30), 100)
    (sc_dir / "media.png").write_bytes(p1)
    (sc_dir / "page_1.png").write_bytes(p1)
    (sc_dir / "page_2.png").write_bytes(p1)
    (sc_dir / "scenario.json").write_text("{}", encoding="utf-8")
    (sc_dir / "bad.pdf").write_bytes(b"NOT_A_PDF_HEADER")
    (sc_dir / "good.pdf").write_bytes(res1.pdf_bytes)
    p1_id = f"sha256:{hashlib.sha256(p1).hexdigest()}"
    base_doc: dict[str, Any] = {
        "key": "doc_pdf",
        "scenario_key": "doc_pdf",
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/doc_pdf/media.png",
        "media_artifact_id": p1_id,
        "media_pages": [
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_pdf/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 2,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_pdf/page_2.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
        ],
    }

    # Non-.pdf pdf_path (e.g. scenario.json) rejected by seal & staging.
    non_pdf_doc = {
        **base_doc,
        "metadata": {"pdf_path": "scenarios/doc_pdf/scenario.json"},
    }
    with pytest.raises(ReleaseError):
        mat_mod._verify_media_pages_and_pdf(bundle, non_pdf_doc, "doc_pdf")
    with pytest.raises(ValueError, match="\\.pdf"):
        stage_scenario_media(
            bundle, tmp_path / "w1", "doc_pdf", scenario_doc=non_pdf_doc
        )

    # Non-%PDF- magic bytes rejected by seal & staging.
    bad_magic_doc = {**base_doc, "metadata": {"pdf_path": "scenarios/doc_pdf/bad.pdf"}}
    with pytest.raises(ReleaseError):
        mat_mod._verify_media_pages_and_pdf(bundle, bad_magic_doc, "doc_pdf")
    with pytest.raises(ValueError, match="%PDF-"):
        stage_scenario_media(
            bundle, tmp_path / "w2", "doc_pdf", scenario_doc=bad_magic_doc
        )

    # Tampered pdf_sha256 rejected by seal & staging.
    tampered_pdf_doc = {
        **base_doc,
        "metadata": {
            "pdf_path": "scenarios/doc_pdf/good.pdf",
            "pdf_sha256": "sha256:" + "f" * 64,
        },
    }
    with pytest.raises(ReleaseError) as pdf_exc:
        mat_mod._verify_media_pages_and_pdf(bundle, tampered_pdf_doc, "doc_pdf")
    assert pdf_exc.value.code == "design_media_digest_mismatch"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        stage_scenario_media(
            bundle, tmp_path / "w3", "doc_pdf", scenario_doc=tampered_pdf_doc
        )

    # Empty media_pages[].media_path raises ValueError in stage_scenario_media.
    empty_page_doc = {
        **base_doc,
        "media_pages": [
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_pdf/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 2,
                "media_artifact_id": p1_id,
                "media_path": "",
                "media_mime": "image/png",
                "media_kind": "image",
            },
        ],
    }
    with pytest.raises(ValueError, match="missing media_path"):
        stage_scenario_media(
            bundle, tmp_path / "w4", "doc_pdf", scenario_doc=empty_page_doc
        )


def test_f4_container_agent_call_runner_multipage_multipart_and_json() -> None:
    from fi.alk.harness.container_agent_call_runner import (
        ContainerAgentCallRunner,
        _ResolvedMedia,
    )

    pages = [
        _ResolvedMedia(filename="page_1.png", data=b"\x89PNG-1", mime_type="image/png"),
        _ResolvedMedia(filename="page_2.png", data=b"\x89PNG-2", mime_type="image/png"),
        _ResolvedMedia(filename="page_3.png", data=b"\x89PNG-3", mime_type="image/png"),
    ]
    pdf = _ResolvedMedia(
        filename="document.pdf", data=b"%PDF-1.4\n%%EOF\n", mime_type="application/pdf"
    )

    # 1. http_multipart default sends ALL 3 pages + page_count="3".
    runner_mp = ContainerAgentCallRunner(
        "http://127.0.0.1:8080",
        contract={
            "protocol": "http_multipart",
            "path": "/extract",
            "field_name": "file",
        },
    )
    _, _, _, kwargs_mp = runner_mp._build_request(
        scenario_key="doc3",
        thread_id="t1",
        prompt="Extract fields",
        user_content="Extract fields",
        media_entries=[],
        primary_media=pages[0],
        all_media=pages,
        pdf_media=pdf,
        accepts_pdf=False,
    )
    assert isinstance(kwargs_mp["files"], list)
    assert len(kwargs_mp["files"]) == 3
    assert [f[1][0] for f in kwargs_mp["files"]] == [
        "page_1.png",
        "page_2.png",
        "page_3.png",
    ]
    assert kwargs_mp["data"]["page_count"] == "3"

    # 2. http_multipart with accepts_pdf=True sends document.pdf.
    _, _, _, kwargs_mp_pdf = runner_mp._build_request(
        scenario_key="doc3",
        thread_id="t1",
        prompt="Extract fields",
        user_content="Extract fields",
        media_entries=[],
        primary_media=pages[0],
        all_media=pages,
        pdf_media=pdf,
        accepts_pdf=True,
    )
    assert isinstance(kwargs_mp_pdf["files"], dict)
    assert kwargs_mp_pdf["files"]["file"][0] == "document.pdf"
    assert kwargs_mp_pdf["files"]["file"][2] == "application/pdf"

    # 3. http_json sends page_count == 3 and all 3 base64 pages in media_pages.
    runner_json = ContainerAgentCallRunner(
        "http://127.0.0.1:8080",
        contract={
            "protocol": "http_json",
            "path": "/extract",
            "field_name": "image_url",
        },
    )
    _, _, _, kwargs_json = runner_json._build_request(
        scenario_key="doc3",
        thread_id="t1",
        prompt="Extract fields",
        user_content="Extract fields",
        media_entries=[],
        primary_media=pages[0],
        all_media=pages,
        pdf_media=pdf,
        accepts_pdf=False,
    )
    body = kwargs_json["json"]
    assert body["page_count"] == 3
    assert len(body["media_pages"]) == 3
    assert [p["page_number"] for p in body["media_pages"]] == [1, 2, 3]
    assert [p["filename"] for p in body["media_pages"]] == [
        "page_1.png",
        "page_2.png",
        "page_3.png",
    ]


def test_f5_multipage_page_ocr_grades_verbatim_without_page_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness.materialized_runner import grade_materialized_response

    _patch_three_page_doc(monkeypatch, split="train")
    res = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "task_family": "page_ocr",
            "perturb_profile": "office_scan",
        },
        seed=42,
        split="train",
    )
    assert res.quality["passed"] is True, res.quality
    assert res.verifier_id == "ocr_cer.v1"
    assert "all 3 invoice document pages in reading order" in res.prompt
    assert "--- Page" not in res.ground_truth["page_text"]

    # Natural verbatim transcription WITHOUT synthetic "--- Page N ---" markers grades 1.0!
    natural_transcript = (
        "TAX INVOICE PAGE 1\n\nLine Items Continued\n\nTax Summary & Totals"
    )
    grade = grade_materialized_response(
        {"key": "mp_ocr", "verifier_id": "ocr_cer.v1", "metadata": res.metadata},
        res.ground_truth,
        answer=natural_transcript,
    )
    assert grade.passed is True
    assert grade.score == pytest.approx(1.0)


def test_f6_page_targeted_mutation_strips_routing_keys_and_rejects_bad_int(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_three_page_doc(monkeypatch, split="train")

    # Explicit page_number=2 routing key is stripped before reaching damage operator.
    res = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
            "mutations": [{"op": "black_redaction", "page_number": 2}],
        },
        seed=42,
        split="train",
    )
    assert res.quality["passed"] is True, res.quality
    assert res.ground_truth["damage_records"]
    assert all(rec["page_number"] == 2 for rec in res.ground_truth["damage_records"])

    # Non-int page_number raises clear ValueError.
    with pytest.raises(ValueError, match="page_number"):
        doc_factory.materialize_document(
            {
                "family": "invoice",
                "template_variant": "invoice_gst_tally",
                "perturb_profile": "office_scan",
                "mutations": [{"op": "black_redaction", "page_number": "two"}],
            },
            seed=42,
            split="train",
        )

    # P2-1: Out-of-range explicit page_number / page_index raises clear ValueError.
    with pytest.raises(ValueError, match="out of range"):
        doc_factory.materialize_document(
            {
                "family": "invoice",
                "template_variant": "invoice_gst_tally",
                "perturb_profile": "office_scan",
                "mutations": [{"op": "black_redaction", "page_number": 5}],
            },
            seed=42,
            split="train",
        )
    with pytest.raises(ValueError, match="out of range"):
        doc_factory.materialize_document(
            {
                "family": "invoice",
                "template_variant": "invoice_gst_tally",
                "perturb_profile": "office_scan",
                "mutations": [{"op": "black_redaction", "page_index": 3}],
            },
            seed=42,
            split="train",
        )


def test_f7_media_pages_strict_mime_kind_unique_page_and_sha256_validation(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "bundle_f7"
    sc_dir = bundle / "scenarios" / "doc_f7"
    sc_dir.mkdir(parents=True)
    p1 = _make_distinct_page_png((10, 20, 30), 100)
    (sc_dir / "media.png").write_bytes(p1)
    (sc_dir / "page_1.png").write_bytes(p1)
    (sc_dir / "page_2.png").write_bytes(p1)
    p1_id = f"sha256:{hashlib.sha256(p1).hexdigest()}"
    base = {
        "key": "doc_f7",
        "scenario_key": "doc_f7",
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/doc_f7/media.png",
        "media_artifact_id": p1_id,
    }

    bad_cases = [
        # Uppercase MIME
        [
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_f7/page_1.png",
                "media_mime": "IMAGE/PNG",
                "media_kind": "image",
            }
        ],
        # Non-canonical image/jpg
        [
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_f7/page_1.png",
                "media_mime": "image/jpg",
                "media_kind": "image",
            }
        ],
        # Wrong media_kind
        [
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_f7/page_1.png",
                "media_mime": "image/png",
                "media_kind": "document",
            }
        ],
        # page_number > 20
        [
            {
                "page_number": 25,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_f7/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            }
        ],
        # Duplicate page_number
        [
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_f7/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_f7/page_2.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
        ],
        # Malformed sha256 artifact id
        [
            {
                "page_number": 1,
                "media_artifact_id": "sha256:not-64-hex",
                "media_path": "scenarios/doc_f7/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            }
        ],
    ]
    for pages in bad_cases:
        with pytest.raises(ReleaseError) as exc_info:
            mat_mod._verify_media_pages_and_pdf(
                bundle, {**base, "media_pages": pages}, "doc_f7"
            )
        assert exc_info.value.code in {
            "design_media_invalid",
            "design_media_digest_mismatch",
        }

    # build_materialized_corpus_episode normalizes image/jpg -> image/jpeg and drops invalid pages.
    grade = MaterializedGrade(
        verifier_id="document_fields.v1",
        graded=True,
        passed=True,
        score=1.0,
        reason="ok",
    )
    ce = build_materialized_corpus_episode(
        {
            **base,
            "media_pages": [
                {
                    "page_number": 1,
                    "media_artifact_id": p1_id,
                    "media_mime": "IMAGE/JPG",
                    "media_kind": "image",
                },
                {
                    "page_number": 2,
                    "media_artifact_id": p1_id,
                    "media_mime": "image/png",
                    "media_kind": "image",
                },
                {
                    "page_number": 2,
                    "media_artifact_id": p1_id,
                    "media_mime": "image/png",
                    "media_kind": "image",
                },  # dup
                {
                    "page_number": 3,
                    "media_artifact_id": "bad",
                    "media_mime": "image/png",
                    "media_kind": "image",
                },  # bad sha
            ],
        },
        grade,
    )
    assert len(ce["media_pages"]) == 2
    assert ce["media_pages"][0]["media_mime"] == "image/jpeg"
    assert ce["media_pages"][1]["page_number"] == 2


def test_f8_symlinked_scenario_directory_rejected_at_runtime(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle_f8"
    real_dir = bundle / "scenarios" / "doc_real"
    real_dir.mkdir(parents=True)
    p1 = _make_distinct_page_png((10, 20, 30), 100)
    (real_dir / "media.png").write_bytes(p1)
    (real_dir / "page_1.png").write_bytes(p1)
    (real_dir / "page_2.png").write_bytes(p1)
    # Symlink scenarios/doc_alias -> scenarios/doc_real
    (bundle / "scenarios" / "doc_alias").symlink_to(real_dir)

    p1_id = f"sha256:{hashlib.sha256(p1).hexdigest()}"
    doc = {
        "key": "doc_alias",
        "scenario_key": "doc_alias",
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/doc_alias/media.png",
        "media_artifact_id": p1_id,
        "media_pages": [
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_alias/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 2,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_alias/page_2.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
        ],
    }
    with pytest.raises(ValueError, match="symlink"):
        _build_multimodal_user_content(bundle, doc, "Extract fields.")
    with pytest.raises(ValueError, match="symlink"):
        stage_scenario_media(bundle, tmp_path / "work", "doc_alias", scenario_doc=doc)

    # P2-4: A symlinked bundle_dir root (e.g. current -> bundle_f8) MUST work cleanly for
    # legitimate non-symlink files inside scenarios/<key>/, while still rejecting internal symlinks.
    bundle_link = tmp_path / "current_release"
    bundle_link.symlink_to(bundle)
    real_doc = {
        "key": "doc_real",
        "scenario_key": "doc_real",
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/doc_real/media.png",
        "media_artifact_id": p1_id,
        "media_pages": [
            {
                "page_number": 1,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_real/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 2,
                "media_artifact_id": p1_id,
                "media_path": "scenarios/doc_real/page_2.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
        ],
    }
    content, _ = _build_multimodal_user_content(
        bundle_link, real_doc, "Extract fields."
    )
    assert isinstance(content, list)
    assert len([p for p in content if p.get("type") == "image_url"]) == 2
    staged = stage_scenario_media(
        bundle_link, tmp_path / "work_link", "doc_real", scenario_doc=real_doc
    )
    assert len(staged) == 2
    # Internal symlink beneath the symlinked bundle root is STILL strictly rejected.
    with pytest.raises(ValueError, match="symlink"):
        _build_multimodal_user_content(bundle_link, doc, "Extract fields.")


def test_f10_pdf_opt_in_strict_and_subprocess_adapter_blocks_etc_passwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util

    inputs_dir = tmp_path / "inputs" / "doc_f10"
    inputs_dir.mkdir(parents=True)
    p1 = inputs_dir / "page_1.png"
    pdf = inputs_dir / "document.pdf"
    p1.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

    monkeypatch.setenv("ALK_MEDIA_ALLOWED_ROOT", str(tmp_path / "inputs"))
    monkeypatch.setenv(
        "ALK_SUBPROCESS_COMMAND", json.dumps(["echo", "{ALK_MEDIA_PATH}"])
    )
    from fi.alk.harness import callback_http_adapter

    sub_path = (
        Path(callback_http_adapter.__file__).parent / "subprocess_http_adapter.py"
    )
    spec = importlib.util.spec_from_file_location("_test_sub_adapter_f10", sub_path)
    assert spec is not None and spec.loader is not None
    subprocess_http_adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(subprocess_http_adapter)

    # Generic top-level metadata.formats / metadata.accepts MUST NOT opt into PDF!
    generic_payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": "Extract."}],
        "new_message": {"role": "user", "content": "Extract."},
        "metadata": {
            "formats": ["pdf"],
            "accepts": ["application/pdf"],
            "media": [{"path": str(p1), "mime": "image/png", "page_number": 1}],
            "media_paths": [str(p1)],
            "media_pdf_path": str(pdf),
        },
    }
    seen_cb: dict[str, Any] = {}

    def _cb(prompt: str, media_path: str = "") -> str:
        seen_cb["media_path"] = media_path
        return "ok"

    callback_http_adapter._call_with_introspection(_cb, generic_payload)
    assert seen_cb["media_path"] == str(p1)

    eff_sub, _, _, _ = subprocess_http_adapter._extract_media(generic_payload)
    assert eff_sub == str(p1)

    # subprocess_http_adapter MUST reject /etc/passwd in media_paths and media_pdf_path!
    evil_payload = {
        "messages": [{"role": "user", "content": "Extract."}],
        "metadata": {
            "media": [{"path": str(p1), "mime": "image/png"}],
            "media_paths": [str(p1), "/etc/passwd"],
            "media_pdf_path": "/etc/passwd",
        },
    }
    with pytest.raises(ValueError, match="allowed media roots|private"):
        subprocess_http_adapter._extract_media(evil_payload)


def test_f11_concurrent_stage_scenario_media_no_permission_error(
    tmp_path: Path,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    bundle = tmp_path / "bundle_f11"
    sc_dir = bundle / "scenarios" / "doc_conc"
    sc_dir.mkdir(parents=True)
    p1 = _make_distinct_page_png((10, 20, 30), 100)
    p2 = _make_distinct_page_png((30, 40, 50), 200)
    p3 = _make_distinct_page_png((50, 60, 70), 300)
    (sc_dir / "media.png").write_bytes(p1)
    (sc_dir / "page_1.png").write_bytes(p1)
    (sc_dir / "page_2.png").write_bytes(p2)
    (sc_dir / "page_3.png").write_bytes(p3)
    doc = {
        "key": "doc_conc",
        "scenario_key": "doc_conc",
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/doc_conc/media.png",
        "media_pages": [
            {
                "page_number": 1,
                "media_artifact_id": f"sha256:{hashlib.sha256(p1).hexdigest()}",
                "media_path": "scenarios/doc_conc/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 2,
                "media_artifact_id": f"sha256:{hashlib.sha256(p2).hexdigest()}",
                "media_path": "scenarios/doc_conc/page_2.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 3,
                "media_artifact_id": f"sha256:{hashlib.sha256(p3).hexdigest()}",
                "media_path": "scenarios/doc_conc/page_3.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
        ],
    }
    work_dir = tmp_path / "shared_work"

    def _run_one(_i: int) -> int:
        entries = stage_scenario_media(bundle, work_dir, "doc_conc", scenario_doc=doc)
        return len(entries)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_run_one, range(40)))
    assert results == [3] * 40


def test_f12_multipage_total_decoded_byte_cap_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import materialized_runner as mr_mod

    bundle = tmp_path / "bundle_f12"
    sc_dir = bundle / "scenarios" / "doc_big"
    sc_dir.mkdir(parents=True)
    p1 = _make_distinct_page_png((10, 20, 30), 100)
    p2 = _make_distinct_page_png((30, 40, 50), 200)
    (sc_dir / "media.png").write_bytes(p1)
    (sc_dir / "page_1.png").write_bytes(p1)
    (sc_dir / "page_2.png").write_bytes(p2)
    doc = {
        "key": "doc_big",
        "scenario_key": "doc_big",
        "media_kind": "image",
        "media_mime": "image/png",
        "media_path": "scenarios/doc_big/media.png",
        "media_pages": [
            {
                "page_number": 1,
                "media_artifact_id": f"sha256:{hashlib.sha256(p1).hexdigest()}",
                "media_path": "scenarios/doc_big/page_1.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
            {
                "page_number": 2,
                "media_artifact_id": f"sha256:{hashlib.sha256(p2).hexdigest()}",
                "media_path": "scenarios/doc_big/page_2.png",
                "media_mime": "image/png",
                "media_kind": "image",
            },
        ],
    }
    monkeypatch.setattr(mr_mod, "MAX_MULTIPAGE_TOTAL_BYTES", len(p1) + 10)
    with pytest.raises(ValueError, match="byte limit"):
        _build_multimodal_user_content(bundle, doc, "Extract fields.")


def test_f13_merged_dropped_keys_occlusion_budget_and_field_pages_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_tmpl = doc_factory.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split="train",
        seed=42,
    )
    pkt = _make_three_page_packet(font_paths=real_tmpl.font_paths)
    # Add an out-of-range page index in field_pages to verify capping (F13).
    pkt_with_extra = RenderedDocumentPacket(
        pages=pkt.pages,
        pdf_bytes=pkt.pdf_bytes,
        fields=pkt.fields,
        field_types=pkt.field_types,
        field_pages={**pkt.field_pages, "ghost_field": 25},
        carried_forward_fields=pkt.carried_forward_fields,
        device_scale_factor=pkt.device_scale_factor,
        template_family=pkt.template_family,
        template_variant=pkt.template_variant,
        font_paths=pkt.font_paths,
    )
    _patch_three_page_doc(monkeypatch, split="train", packet=pkt_with_extra)

    # Redact invoice_number ONLY on page 2 (while it remains 100% legible on page 1!).
    res = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
            "mutations": [
                {
                    "op": "black_redaction",
                    "target_field": "invoice_number",
                    "page_number": 2,
                }
            ],
        },
        seed=42,
        split="train",
    )
    assert res.quality["passed"] is True, res.quality
    # Because invoice_number is legible on page 1, it MUST NOT be dropped or occluded,
    # AND its merged occlusion_fraction MUST be 0.0 (min across pages, P2-6)!
    assert res.ground_truth["fields"]["invoice_number"] == "INV-MP-2026-001"
    assert "invoice_number" not in res.ground_truth["occluded_fields"]
    assert res.metadata["occlusion_fractions"]["invoice_number"] == pytest.approx(0.0)
    # Out-of-range field_pages entry (25 >= 3 rendered pages) MUST be dropped.
    assert "ghost_field" not in res.ground_truth["field_pages"]


def test_p2_3_multipage_page_ocr_occlusion_budget_counts_all_elements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_tmpl = doc_factory.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split="train",
        seed=42,
    )
    # Build a 2-page packet containing only non-field title/table elements.
    p1 = RenderedDocument(
        png_bytes=_make_distinct_page_png((30, 64, 175), 180),
        image_width=600,
        image_height=800,
        viewport={"width": 600, "height": 800},
        gt_elements=(
            DomGtElement(
                key="p1_title",
                role="title",
                field_type="string",
                inner_text="PAGE 1 BODY",
                text_content="PAGE 1 BODY",
                bbox=(40.0, 40.0, 500.0, 120.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=0,
            ),
        ),
        errors=(),
        template_family="invoice",
        font_paths=real_tmpl.font_paths,
    )
    p2 = RenderedDocument(
        png_bytes=_make_distinct_page_png((15, 118, 110), 320),
        image_width=600,
        image_height=800,
        viewport={"width": 600, "height": 800},
        gt_elements=(
            DomGtElement(
                key="p2_table",
                role="table",
                field_type="string",
                inner_text="PAGE 2 TABLE",
                text_content="PAGE 2 TABLE",
                bbox=(40.0, 200.0, 500.0, 320.0),
                overflow=False,
                visible=True,
                font_family="Inter",
                page_index=1,
            ),
        ),
        errors=(),
        template_family="invoice",
        font_paths=real_tmpl.font_paths,
    )
    pkt = RenderedDocumentPacket(
        pages=(p1, p2),
        pdf_bytes=None,
        fields={},
        field_types={},
        field_pages={},
        carried_forward_fields={},
        device_scale_factor=2.0,
        template_family="invoice",
        template_variant="invoice_gst_tally",
        font_paths=real_tmpl.font_paths,
    )
    _patch_three_page_doc(monkeypatch, split="train", packet=pkt)

    res = doc_factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "task_family": "page_ocr",
            "perturb_profile": "office_scan",
            "max_retries": 0,
            "max_destroyed_fraction": 0.4,
            "mutations": [
                {"op": "black_redaction", "target_field": "p1_title", "page_number": 1},
                {"op": "black_redaction", "target_field": "p2_table", "page_number": 2},
            ],
        },
        seed=42,
        split="train",
    )
    assert res.quality["passed"] is False
    budget_gate = next(
        g
        for g in res.quality["gate_results"]
        if g["gate"] == "destructive_occlusion_budget"
    )
    assert budget_gate["passed"] is False
    assert budget_gate["reason"] == "excessive_gt_destruction"
    assert budget_gate["metrics"]["destroyed_fraction"] > 0.4
