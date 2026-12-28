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

    # Page text contains all 3 pages separated with "--- Page N ---".
    page_text = res.ground_truth["page_text"]
    assert "TAX INVOICE PAGE 1" in page_text
    assert "Line Items Continued" in page_text
    assert "Tax Summary & Totals" in page_text
    assert "--- Page 2 ---" in page_text
    assert "--- Page 3 ---" in page_text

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
    assert "--- Page 2 ---" in res.ground_truth["page_text"]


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
