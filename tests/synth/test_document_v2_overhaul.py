"""Comprehensive verification suite for Wave 1B: OCR Document Realism Overhaul.

Covers:
  1. Indian GST primitives (Mod-36 GSTIN, PAN, IFSC, IRN, e-way bill, HSN/SAC, lakh/crore words, QR)
  2. Bundled OFL-1.1 handwriting fonts + per-glyph jitter overwrite + safe fallback
  3. ~10x expanded entity/location/bank/lab/form pools
  4. Multi-page A4 pagination, carried/brought-forward subtotals, 2x Retina clip capture & PDF parity
  5. Production-grade skins (Tally/Zoho/SAP B1 GST invoices, dense bank statements, clinical lab reports, dense forms)
  6. Pure NumPy+Pillow photographic physics (paper, MESH curl + exact forward box transform, 8 backgrounds, lighting/glare, sensor/transport, artifacts)
  7. 200-seed property test for content-aware box-anchored damage (IoU > 0, zero >15% clipped non-occluded fields)
  8. Automated document critic pass/fail coverage & factory integration
"""

from __future__ import annotations

import hashlib
import io
import json
import random
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from fi.alk import image_perturb as ip
from fi.alk.synth.document import _pools as pools
from fi.alk.synth.document import critic, degrade, factory, gst, pages, photo, render, templates


# ---------------------------------------------------------------------------
# 1. Indian GST compliance primitives
# ---------------------------------------------------------------------------


def test_gstin_mod36_generation_validation_and_tamper_rejection() -> None:
    rng = random.Random(2026)
    seen: set[str] = set()
    for _ in range(200):
        g = gst.generate_gstin(rng)
        assert len(g) == 15
        assert gst.validate_gstin(g), f"generated invalid GSTIN: {g}"
        seen.add(g)
        # Tampering the checksum digit MUST fail validation.
        bad_check = "0" if g[-1] != "0" else "1"
        assert not gst.validate_gstin(g[:-1] + bad_check)
        # Tampering any body character MUST fail checksum verification.
        alt_char = "B" if g[2] != "B" else "C"
        assert not gst.validate_gstin(g[:2] + alt_char + g[3:])
    assert len(seen) >= 195

    # Invalid state code & short strings fail cleanly.
    assert not gst.validate_gstin("99AABCU9603R1ZM")
    assert not gst.validate_gstin("27ABC")


def test_pan_ifsc_irn_eway_hsn_and_lakh_crore_words() -> None:
    rng = random.Random(77)
    for _ in range(50):
        assert gst.validate_pan(gst.generate_pan(rng))
        assert gst.validate_ifsc(gst.generate_ifsc(rng))
        assert gst.validate_irn(gst.generate_irn(rng, supplier_gstin="27AAACA1234A1Z5", invoice_number="INV/1"))
        assert gst.validate_eway_bill(gst.generate_eway_bill(rng))

    # Exact lakh / crore amount-in-words tests.
    assert (
        gst.amount_to_indian_words(452300)
        == "Rupees Four Lakh Fifty Two Thousand Three Hundred Only"
    )
    assert (
        gst.amount_to_indian_words(Decimal("12500450.50"))
        == "Rupees One Crore Twenty Five Lakh Four Hundred Fifty and Fifty Paise Only"
    )
    assert gst.amount_to_indian_words(0) == "Rupees Zero Only"
    assert gst.format_indian_currency(Decimal("452300.00")) == "₹4,52,300.00"
    assert gst.format_indian_currency(Decimal("12500450.50")) == "₹1,25,00,450.50"

    # Rich HSN/SAC catalog spanning all 4 GST slabs.
    assert len(gst.HSN_SAC_CATALOG) >= 30
    slabs = {item["gst_rate"] for item in gst.HSN_SAC_CATALOG}
    assert {5, 12, 18, 28}.issubset(slabs)

    # Intra-state CGST+SGST vs inter-state IGST exact split.
    intra = gst.compute_gst_split(Decimal("10000.00"), 18, "27", "27")
    assert intra["cgst"] == Decimal("900.00")
    assert intra["sgst"] == Decimal("900.00")
    assert intra["igst"] == Decimal("0.00")
    assert intra["total_tax"] == Decimal("1800.00")

    inter = gst.compute_gst_split(Decimal("10000.00"), 18, "27", "29")
    assert inter["cgst"] == Decimal("0.00")
    assert inter["sgst"] == Decimal("0.00")
    assert inter["igst"] == Decimal("1800.00")


def test_qr_svg_and_png_deterministic_without_segno() -> None:
    payload = "SellerGstin:27AABCK4821M1Z5|DocNo:GST/2025-26/1042|TotInvVal:452300.00"
    svg_a = gst.render_qr_svg(payload, size_px=96)
    svg_b = gst.render_qr_svg(payload, size_px=96)
    assert svg_a == svg_b
    assert "<svg" in svg_a and "</svg>" in svg_a

    png_a = gst.render_qr_png(payload, scale=3)
    png_b = gst.render_qr_png(payload, scale=3)
    assert png_a == png_b and png_a.startswith(b"\x89PNG")
    with Image.open(io.BytesIO(png_a)) as im:
        arr = np.asarray(im.convert("L"))
        assert arr.shape[0] >= 60 and arr.shape[1] >= 60
        assert float(arr.std()) > 40.0


# ---------------------------------------------------------------------------
# 2. Bundled OFL-1.1 handwriting fonts & per-glyph jitter
# ---------------------------------------------------------------------------


def test_ofl_handwriting_fonts_bundle_and_jitter_overwrite(monkeypatch: pytest.MonkeyPatch) -> None:
    fonts_dir = Path(ip.__file__).resolve().parent / "synth" / "_assets" / "fonts"
    manifest_path = fonts_dir / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["license"] == "OFL-1.1"
    assert len(manifest["fonts"]) >= 3

    for entry in manifest["fonts"]:
        assert entry["license"] == "OFL-1.1"
        fpath = fonts_dir / entry["file"]
        lpath = fonts_dir / entry["license_file"]
        assert fpath.is_file()
        assert lpath.is_file()
        assert "SIL OPEN FONT LICENSE" in lpath.read_text(encoding="utf-8").upper()
        assert hashlib.sha256(fpath.read_bytes()).hexdigest() == entry["sha256"]

    # Overwrite uses a bundled OFL font and updates both raster and written_bbox.
    canvas = np.full((300, 420, 3), 250, dtype=np.uint8)
    out, info = ip.handwritten_overwrite(
        canvas,
        target_bbox=[40.0, 120.0, 180.0, 148.0],
        corrected_text="₹58,420.00",
        original_text="₹52,000.00",
        seed=17,
    )
    assert info["font_used"] is not None
    assert info["font_used"].endswith(".ttf")
    assert not np.array_equal(out, canvas)
    wb = info["written_bbox"]
    assert wb[2] > wb[0] and wb[3] > wb[1]

    # Safe fallback if bundled fonts are missing.
    monkeypatch.setattr(ip, "_bundled_handwriting_font_paths", lambda: [])
    out_fb, info_fb = ip.handwritten_overwrite(
        canvas,
        target_bbox=[40.0, 120.0, 180.0, 148.0],
        corrected_text="$450.00",
        seed=17,
    )
    assert info_fb["font_used"] is None
    assert not np.array_equal(out_fb, canvas)


# ---------------------------------------------------------------------------
# 3. Expanded ~10x entity pools
# ---------------------------------------------------------------------------


def test_expanded_pools_scale_and_validity() -> None:
    assert len(pools.COMPANIES) >= 90
    assert len(pools.INDIAN_COMPANIES) >= 80
    assert len(pools.INDIAN_LOCATIONS) >= 40
    assert len(pools.PEOPLE) >= 90
    assert len(pools.INVOICE_ITEMS) >= 100
    assert len(pools.RECEIPT_MERCHANTS) >= 40
    assert len(pools.RECEIPT_ITEMS) >= 80
    assert len(pools.BANK_NAMES) >= 30
    assert len(pools.LAB_ANALYTE_CATALOG) >= 55

    for comp in pools.INDIAN_COMPANIES:
        assert gst.validate_gstin(comp["gstin"]), f"invalid company GSTIN: {comp}"
        assert gst.validate_pan(comp["pan"]), f"invalid company PAN: {comp}"
        assert comp["gstin"][2:12] == comp["pan"], f"GSTIN/PAN mismatch: {comp}"


# ---------------------------------------------------------------------------
# 4 & 5. Pagination, Multi-Page Production Templates, 2x Capture & PDF Parity
# ---------------------------------------------------------------------------


def test_pagination_carried_and_brought_forward_exact_arithmetic() -> None:
    rows = [{"amt": Decimal(f"{(i + 1) * 1250}.50")} for i in range(24)]
    chunks = pages.paginate_rows_with_subtotals(
        rows,
        value_fn=lambda r: r["amt"],
        first_page_rows=10,
        cont_page_rows=10,
        final_page_max_rows=6,
    )
    assert len(chunks) == 3
    assert chunks[0].brought_forward is None
    assert chunks[-1].carried_forward is None
    for i in range(len(chunks) - 1):
        assert chunks[i].carried_forward == chunks[i + 1].brought_forward
    total_direct = sum((r["amt"] for r in rows), Decimal("0.00"))
    last_running = (chunks[-1].brought_forward or Decimal("0.00")) + sum(
        (r["amt"] for r in chunks[-1].rows), Decimal("0.00")
    )
    assert last_running == total_direct

    # Height-based pagination also preserves exact carry continuity.
    h_chunks = pages.paginate_rows_by_heights(
        rows,
        [45.0] * len(rows),
        first_page_budget_px=350.0,
        cont_page_budget_px=450.0,
        value_fn=lambda r: r["amt"],
    )
    assert len(h_chunks) >= 3
    for i in range(len(h_chunks) - 1):
        assert h_chunks[i].carried_forward == h_chunks[i + 1].brought_forward


@pytest.mark.parametrize("skin", ["tally", "zoho", "sap_b1"])
def test_multipage_gst_invoice_skins_render_at_2x_with_pdf_parity(skin: str) -> None:
    tmpl = templates.build_multipage_document_template(
        family="gst_invoice",
        split="train",
        seed=101,
        skin=skin,
        n_items=18,
    )
    assert tmpl.data["is_multipage"] is True
    assert tmpl.data["page_count"] >= 2
    assert gst.validate_gstin(tmpl.data["vendor"]["gstin"])
    assert gst.validate_gstin(tmpl.data["buyer"]["gstin"])
    assert gst.validate_ifsc(tmpl.data["bank"]["ifsc"])
    assert gst.validate_irn(tmpl.data["irn"])

    with render.ChromiumPagePool() as pool:
        packet = pages.render_multipage_document(
            tmpl.html,
            device_scale_factor=2.0,
            include_pdf=True,
            seed=101,
            template_family=tmpl.family,
            template_variant=tmpl.variant,
            font_paths=tmpl.font_paths,
            renderer=pool,
        )

    assert packet.page_count == tmpl.data["page_count"]
    assert packet.pdf_bytes is not None and packet.pdf_bytes.startswith(b"%PDF")
    assert packet.pdf_page_count == packet.page_count
    # 2x deviceScaleFactor -> A4 width (~794 * 2 = 1588px)
    assert packet.pages[0].image_width >= 1500
    assert packet.pages[0].image_height >= 2100
    # Cross-page carried/brought forward GT fields exist and match!
    assert "page_0_carried_forward" in packet.carried_forward_fields
    assert "page_1_brought_forward" in packet.carried_forward_fields
    assert (
        packet.carried_forward_fields["page_0_carried_forward"]
        == packet.carried_forward_fields["page_1_brought_forward"]
    )
    # Page index tracked per element.
    assert packet.field_pages["invoice_number"] == 0
    assert packet.field_pages["grand_total"] == packet.page_count - 1


def test_multipage_bank_statement_lab_report_and_dense_forms_render() -> None:
    with render.ChromiumPagePool() as pool:
        # 1. Dense Bank Statement (44 txns -> >=2 pages, carried/brought forward continuity)
        bs_tmpl = templates.build_multipage_document_template(
            family="bank_statement", split="train", seed=202, n_items=44
        )
        bs_pkt = pages.render_multipage_document(
            bs_tmpl.html, device_scale_factor=2.0, include_pdf=True, seed=202, renderer=pool
        )
        assert bs_pkt.page_count >= 2
        assert bs_pkt.pdf_page_count == bs_pkt.page_count
        assert len(bs_pkt.fields) >= 45
        assert bs_pkt.carried_forward_fields["page_0_carried_forward"] == bs_pkt.carried_forward_fields["page_1_brought_forward"]

        # 2. Clinical Pathology Lab Report (42 analytes -> >=2 pages)
        lab_tmpl = templates.build_multipage_document_template(
            family="lab_report", split="test", seed=303, n_items=42
        )
        lab_pkt = pages.render_multipage_document(
            lab_tmpl.html, device_scale_factor=2.0, include_pdf=False, seed=303, renderer=pool
        )
        assert lab_pkt.page_count >= 2
        assert len(lab_pkt.fields) >= 45

        # 3. Insurance Claim & Customs Declaration Dense Forms (35+ fields -> >=2 pages)
        for form_fam in ("insurance_claim", "customs_declaration"):
            f_tmpl = templates.build_multipage_document_template(
                family=form_fam, split="train", seed=404
            )
            f_pkt = pages.render_multipage_document(
                f_tmpl.html, device_scale_factor=2.0, include_pdf=False, seed=404, renderer=pool
            )
            assert f_pkt.page_count >= 2
            assert len(f_pkt.fields) >= 30


# ---------------------------------------------------------------------------
# 6. Photographic physics & MESH box forward-transform accuracy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", [3, 19, 42, 88, 123])
def test_mesh_page_curl_box_forward_transform_accuracy(seed: int) -> None:
    h, w = 420, 320
    box = [80.0, 110.0, 220.0, 170.0]
    canvas = np.zeros((h, w, 3), dtype=np.uint8)
    canvas[int(box[1]) : int(box[3]), int(box[0]) : int(box[2]), :] = 255

    warped, mesh = photo.apply_page_curl_and_folds(
        canvas,
        amp_x=0.018,
        amp_y=0.015,
        fold_valley=False,
        fill=(0, 0, 0),
        seed=seed,
    )
    predicted = photo.transform_boxes_mesh([box], mesh, image_size=(w, h))[0]

    # Measure actual warped white pixels.
    mask = warped[:, :, 0] > 128
    ys, xs = np.where(mask)
    assert ys.size > 100 and xs.size > 100
    actual = [float(xs.min()), float(ys.min()), float(xs.max() + 1), float(ys.max() + 1)]
    max_err = max(abs(a - p) for a, p in zip(actual, predicted, strict=True))
    assert max_err < 3.0, f"seed={seed}: actual={actual} predicted={predicted} err={max_err:.2f}"


def test_all_procedural_backgrounds_and_photo_profiles() -> None:
    for bg in photo.PROCEDURAL_BACKGROUNDS:
        arr_a = photo.generate_procedural_background(240, 320, kind=bg, seed=11)
        arr_b = photo.generate_procedural_background(240, 320, kind=bg, seed=11)
        assert arr_a.shape == (320, 240, 3) and arr_a.dtype == np.uint8
        assert np.array_equal(arr_a, arr_b)
        assert float(arr_a.std()) > 1.5

    # Synthetic page with text-like dark bars.
    page = np.full((640, 480, 3), 252, dtype=np.uint8)
    boxes = [[60.0, 80.0, 220.0, 108.0], [260.0, 500.0, 420.0, 530.0]]
    for b in boxes:
        page[int(b[1]) : int(b[3]), int(b[0]) : int(b[2])] = 24

    for prof in photo.VALID_PHOTO_PROFILES:
        res_a = photo.apply_photo_pipeline(page, profile=prof, boxes=boxes, seed=55)
        res_b = photo.apply_photo_pipeline(page, profile=prof, boxes=boxes, seed=55)
        assert np.array_equal(res_a.raster, res_b.raster)
        assert res_a.boxes == res_b.boxes
        assert len(res_a.boxes) == len(boxes)
        assert all(f >= 0.85 for f in res_a.visible_fractions)


# ---------------------------------------------------------------------------
# 7. 200-SEED PROPERTY TEST: Box-Anchored Damage (IoU > 0) & Zero >15% Clipped GT
# ---------------------------------------------------------------------------


def _make_seeded_doc(rng: random.Random, *, width: int = 560, height: int = 720) -> render.RenderedDocument:
    img = Image.new("RGB", (width, height), (252, 252, 252))
    draw = ImageDraw.Draw(img)
    # Place 6 realistic fields across all 4 quadrants + center.
    specs = [
        ("vendor_name", "Vindhya Systems Pvt Ltd", (36, 42, 260, 68)),
        ("invoice_number", "GST/2025-26/4821", (340, 44, 518, 68)),
        ("vendor_gstin", "27AABCV4821M1Z5", (36, 110, 245, 134)),
        ("subtotal", "₹3,83,305.08", (350, 520, 510, 546)),
        ("tax_amount", "₹68,994.92", (350, 565, 510, 591)),
        ("grand_total", "₹4,52,300.00", (355, 625, 520, 655)),
    ]
    elements: list[render.DomGtElement] = []
    # Add small seeded jitter to field positions while keeping them comfortably inside margins.
    for key, val, (x0, y0, x1, y1) in specs:
        jx = rng.randint(-10, 10)
        jy = rng.randint(-10, 10)
        bx0 = float(max(24, min(width - 140, x0 + jx)))
        by0 = float(max(24, min(height - 50, y0 + jy)))
        bx1 = float(min(width - 20, bx0 + (x1 - x0)))
        by1 = float(min(height - 20, by0 + (y1 - y0)))
        draw.rectangle([bx0, by0, bx1, by1], outline=(50, 50, 50), fill=(242, 244, 248))
        draw.text((bx0 + 4, by0 + 5), val, fill=(15, 23, 42))
        elements.append(
            render.DomGtElement(
                key=key,
                role="field",
                field_type="currency" if "total" in key or "tax" in key else "string",
                inner_text=val,
                text_content=val,
                bbox=(bx0, by0, bx1, by1),
                overflow=False,
                visible=True,
                font_family="AlkTrainSans",
            )
        )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return render.RenderedDocument(
        png_bytes=buf.getvalue(),
        image_width=width,
        image_height=height,
        viewport={"width": width, "height": height, "scrollWidth": width, "scrollHeight": height},
        gt_elements=tuple(elements),
        template_family="invoice",
        template_variant="prop_test",
    )


def test_200_seeds_target_anchored_damage_iou_positive_and_zero_clipped_non_occluded() -> None:
    """Property test across 200 seeds:
    - Every target-anchored damage op (torn_corner, diagonal_stamp, coffee_stain, black_redaction,
      handwritten_overwrite) achieves iou_with_target > 0.
    - Every destructive target (torn_corner, black_redaction) is marked occluded.
    - Zero non-occluded surviving field boxes are clipped >15% off canvas.
    """
    ops_cycle = (
        ("torn_corner", "grand_total", {}),
        ("diagonal_stamp", "grand_total", {"text": "CANCELLED"}),
        ("coffee_stain", "subtotal", {"opacity": 0.35, "radius": 0.11}),
        ("black_redaction", "vendor_gstin", {}),
        ("partial_occlusion", "invoice_number", {"coverage": 0.15}),
        ("handwritten_overwrite", "grand_total", {"corrected_text": "₹4,95,000.00"}),
    )
    profiles_cycle = ("clean", "office_scan", "phone_desk_photo", "fax")

    for seed in range(200):
        rng = random.Random(seed + 1000)
        doc = _make_seeded_doc(rng)
        op_name, target_field, extra_kw = ops_cycle[seed % len(ops_cycle)]
        profile = profiles_cycle[seed % len(profiles_cycle)]

        deg = degrade.degrade_document(
            doc,
            profile=profile,
            extra_operators=[{"op": op_name, "target_field": target_field, **extra_kw}],
            seed=seed,
        )

        # 1. Target-anchored damage op MUST have recorded damage_bbox with IoU > 0.
        matching = [r for r in deg.damage_records if r["op"] == op_name]
        assert len(matching) == 1, f"seed={seed} op={op_name}: missing damage_record"
        rec = matching[0]
        assert rec["target_field"] == target_field
        assert rec["damage_bbox"] is not None
        assert rec["iou_with_target"] > 0.0, (
            f"seed={seed} op={op_name} profile={profile}: IoU was {rec['iou_with_target']}"
        )

        # 2. Destructive ops targeting a field MUST mark that field occluded!
        if op_name in ("torn_corner", "black_redaction", "partial_occlusion"):
            assert rec["expect_occluded"] is True, (
                f"seed={seed} op={op_name}: expected expect_occluded=True"
            )
            assert target_field in deg.occluded_fields, (
                f"seed={seed} op={op_name}: {target_field!r} missing from occluded_fields={deg.occluded_fields}"
            )

        # 3. Diagonal stamp registers annotation region.
        if op_name == "diagonal_stamp":
            assert len(deg.annotations) == 1
            assert deg.annotations[0]["role"] == "annotation"
            assert deg.annotations[0]["text"] == "CANCELLED"

        # 4. ZERO non-occluded surviving field boxes may be clipped >15% off-canvas!
        occ_set = set(deg.occluded_fields)
        for el in deg.surviving_elements:
            if el.role != "field" or el.key in occ_set:
                continue
            ubox = deg.unclamped_field_bboxes.get(el.key, list(el.bbox))
            inside = critic._inside_canvas_fraction(ubox, deg.image_width, deg.image_height)
            assert inside >= 0.85, (
                f"seed={seed} profile={profile} key={el.key}: clipped >15% off-canvas (inside={inside:.3f})"
            )


# ---------------------------------------------------------------------------
# 8. Automated Document Critic (pass & fail cases) + Factory integration
# ---------------------------------------------------------------------------


def test_document_critic_catches_all_failure_modes() -> None:
    # A. Blank / low-fill page fails fill_ratio & contrast.
    blank = np.full((600, 450, 3), 255, dtype=np.uint8)
    blank_reasons = critic.critique_document(blank, {"family": "invoice", "fields": {"a": "1"}})
    assert any("fill_ratio" in r for r in blank_reasons)
    assert any("field_density_too_low" in r for r in blank_reasons)

    # B. Missed target damage & missing declared occluded target.
    page = np.full((600, 450, 3), 250, dtype=np.uint8)
    page[30:570, 30:420] = 248
    for y in range(40, 560, 26):
        page[y : y + 14, 40:400] = 25
    bad_gt: dict[str, Any] = {
        "family": "invoice",
        "fields": {f"f{i}": f"VAL_{i}" for i in range(20)},
        "field_bboxes": {f"f{i}": [40.0, float(40 + i * 26), 180.0, float(54 + i * 26)] for i in range(20)},
        "unclamped_field_bboxes": {
            "f0": [-60.0, 40.0, 20.0, 54.0],  # >15% clipped off-canvas!
        },
        "occluded_fields": [],
        "declared_occluded_targets": ["grand_total"],
        "damage_records": [
            {
                "op": "torn_corner",
                "target_field": "grand_total",
                "target_bbox": [300.0, 500.0, 400.0, 530.0],
                "damage_bbox": [0.0, 0.0, 40.0, 40.0],  # missed!
                "iou_with_target": 0.0,
                "expect_occluded": True,
            }
        ],
        "page_text": "VAL_0 VAL_1",  # missing VAL_2..VAL_19!
    }
    reasons = critic.critique_document(page, bad_gt, profile="phone_desk_photo")
    assert any("damage_missed_target" in r for r in reasons)
    assert any("declared_occluded_target_missing" in r for r in reasons)
    assert any("field_clipped_off_canvas" in r for r in reasons)
    assert any("gt_page_text_mismatch" in r for r in reasons)
    assert any("photo_realism" in r for r in reasons)


def test_factory_end_to_end_gst_tally_with_photo_physics_passes_critic() -> None:
    res = factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "phone_desk_photo",
            "mutations": [
                {"op": "diagonal_stamp", "text": "PAID", "target_field": "invoice_number"}
            ],
        },
        seed=512,
        split="train",
    )
    assert res.quality["passed"] is True, f"failed gates: {res.quality['gate_results']}"
    gate_names = [g["gate"] for g in res.quality["gate_results"]]
    assert "document_critic" in gate_names
    assert res.ground_truth["page_count"] >= 2
    assert len(res.ground_truth["annotations"]) == 1
    assert "[ANNOTATION] PAID" in res.ground_truth["page_text"]
    assert res.ground_truth["damage_records"][0]["iou_with_target"] > 0.0


# ---------------------------------------------------------------------------
# 9. Round-1 Audit Regression Tests (P1-9, P2-20, P2-23, P2-25)
# ---------------------------------------------------------------------------


def test_p1_9_opaque_occlusion_height_slice_and_untargeted_destructive_ops() -> None:
    """P1-9: Opaque patches covering >=60% of field height (or >=15% area) MUST mark field occluded."""
    doc = _make_seeded_doc(random.Random(7))

    # 1. Targeted partial_occlusion at 10% and 15% erases prefix/suffix across full field height
    # and MUST mark invoice_number occluded with expect_occluded=True.
    for cov in (0.10, 0.15):
        deg = degrade.degrade_document(
            doc,
            profile="clean",
            extra_operators=[
                {"op": "partial_occlusion", "target_field": "invoice_number", "coverage": cov}
            ],
            seed=11,
        )
        assert "invoice_number" in deg.occluded_fields
        assert "invoice_number" in deg.dropped_keys
        assert all(el.key != "invoice_number" for el in deg.surviving_elements)
        assert deg.damage_records[0]["expect_occluded"] is True

    # 2. Untargeted black_redaction and torn_corner across 50 seeds: NO surviving field may be
    # sliced vertically (>=60% height) or overlapped >=15% by any opaque destroyed patch!
    boxes = [list(el.bbox) for el in doc.gt_elements]
    keys = [el.key for el in doc.gt_elements]
    with Image.open(io.BytesIO(doc.png_bytes)) as im:
        raster = np.asarray(im.convert("RGB"), dtype=np.uint8)

    for seed in range(50):
        for op_name in ("black_redaction", "torn_corner"):
            res = ip.apply_document_scan_perturbations(
                raster,
                operators=[{"op": op_name}],
                boxes=boxes,
                protected_rects=boxes,
                field_keys=keys,
                seed=seed,
            )
            unreadable = set(res.unreadable_rect_indices)
            for idx, box in enumerate(res.boxes):
                if idx in unreadable:
                    continue
                area_ov = ip._box_union_overlap_fraction(box, res.destroyed_bboxes)
                h_ov = ip._box_union_height_coverage_fraction(box, res.destroyed_bboxes)
                assert area_ov < 0.15, (
                    f"seed={seed} op={op_name} key={keys[idx]}: surviving area_ov={area_ov:.3f}"
                )
                assert not (area_ov > 0.0 and h_ov >= 0.60), (
                    f"seed={seed} op={op_name} key={keys[idx]}: surviving vertical slice "
                    f"area_ov={area_ov:.3f}, h_ov={h_ov:.3f}"
                )


def test_p2_20_gst_five_percent_rate_label_and_pools_split() -> None:
    """P2-20: 5% intra-state GST slab formats as 2.5+2.5%, never 2+2%."""
    assert gst.format_gst_rate_label(5, is_inter_state=False) == "2.5+2.5%"
    assert gst.format_gst_rate_label(5, is_inter_state=True) == "5%"
    assert gst.format_gst_rate_label(18, is_inter_state=False) == "9+9%"

    # Generate an intra-state GST invoice with enough lines to include 5%-slab items.
    data = pools.sample_gst_invoice_data(
        random.Random(101),
        n_lines=len(gst.HSN_SAC_CATALOG),
        inter_state=False,
    )
    five_pct_lines = [ln for ln in data["lines"] if ln["gst_rate"] == 5]
    assert five_pct_lines
    for ln in five_pct_lines:
        assert ln["cgst_rate"] == pytest.approx(2.5)
        assert ln["sgst_rate"] == pytest.approx(2.5)
        assert ln["gst_rate_label"] == "2.5+2.5%"


def test_p2_23_wide_box_page_curl_16pt_edge_sampling_accuracy() -> None:
    """P2-23: Wide boxes spanning most of page width stay within <2.5 px under strong curl."""
    h, w = 480, 520
    wide_box = [24.0, 140.0, 496.0, 178.0]
    canvas = np.zeros((h, w, 3), dtype=np.uint8)
    canvas[int(wide_box[1]) : int(wide_box[3]), int(wide_box[0]) : int(wide_box[2]), :] = 255

    for seed in (3, 17, 42, 91):
        warped, mesh = photo.apply_page_curl_and_folds(
            canvas,
            amp_x=0.015,
            amp_y=0.025,
            fold_valley=False,
            fill=(0, 0, 0),
            seed=seed,
        )
        predicted = photo.transform_boxes_mesh([wide_box], mesh, image_size=(w, h))[0]
        ys, xs = np.where(warped[:, :, 0] > 128)
        assert ys.size > 100 and xs.size > 100
        actual = [float(xs.min()), float(ys.min()), float(xs.max() + 1), float(ys.max() + 1)]
        max_err = max(abs(a - p) for a, p in zip(actual, predicted, strict=True))
        assert max_err < 2.5, f"seed={seed}: actual={actual} predicted={predicted} err={max_err:.2f}"


def test_p2_25_segno_svg_preserves_viewbox_and_sets_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """P2-25: segno SVG output uses omitsize=True so viewBox is preserved alongside width/height."""
    import sys
    import types

    calls: list[dict[str, Any]] = []

    class _FakeQR:
        def save(self, out: io.BytesIO, **kwargs: Any) -> None:
            calls.append(dict(kwargs))
            assert kwargs.get("omitsize") is True
            out.write(
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 33 33" class="segno">'
                b'<path d="M0 0h1v1H0z"/></svg>'
            )

    fake_segno = types.ModuleType("segno")
    fake_segno.make = lambda payload, error="m": _FakeQR()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "segno", fake_segno)

    svg = gst.render_qr_svg("SellerGstin:27AABCK4821M1Z5", size_px=112, border=2)
    assert len(calls) == 1
    assert 'viewBox="0 0 33 33"' in svg
    assert 'width="112"' in svg
    assert 'height="112"' in svg


# ---------------------------------------------------------------------------
# 10. Lane D Content-Alignment & Audit Fixes (P0-5, P1-1, P1-2, P1-4, P1-8)
# ---------------------------------------------------------------------------


def test_p0_5_decision_keys_never_printed_and_bool_override_typed_cleanly() -> None:
    """P0-5: Answer-key / ERP / oracle / decision keys are NEVER rendered on documents, and bools stay typed."""
    forbidden_overrides = {
        "expected_decision": "REJECT_DUPLICATE",
        "flag_reason": "status_stamp_cancelled",
        "approved_amount": 145000,
        "gstin_valid": False,
        "decision": "HOLD",
        "verdict": "FAIL",
        "oracle_total": 99999,
        "answer_key": "SECRET_42",
        "should_post": False,
        "is_fraud": True,
        "is_duplicate": True,
        "routing_queue": "AP_ESCALATION",
        "erp_action": "BLOCK_POST",
        "ground_truth_status": "INVALID",
        "has_handwritten_override": True,
        # Legitimate non-decision custom overrides:
        "po_verified": True,
        "rush_delivery": False,
        "department_code": "FIN-902",
    }

    # Single-page invoice
    tmpl_sp = templates.build_document_template(
        family="invoice",
        split="train",
        seed=17,
        field_overrides=forbidden_overrides,
    )
    for bad_key in (
        "expected_decision",
        "flag_reason",
        "approved_amount",
        "gstin_valid",
        "decision",
        "verdict",
        "oracle_total",
        "answer_key",
        "should_post",
        "is_fraud",
        "is_duplicate",
        "routing_queue",
        "erp_action",
        "ground_truth_status",
        "has_handwritten_override",
    ):
        assert f'data-gt="{bad_key}"' not in tmpl_sp.html
        assert bad_key not in tmpl_sp.custom_field_keys
    for bad_val in ("REJECT_DUPLICATE", "status_stamp_cancelled", "SECRET_42", "AP_ESCALATION", "BLOCK_POST"):
        assert bad_val not in tmpl_sp.html

    # Legitimate bool overrides keep data-gt-type="bool" and format as Yes/No (never raw "True"/"False").
    cf_map = {cf.key: cf for cf in tmpl_sp.data["custom_fields"]}
    assert cf_map["po_verified"].field_type == "bool"
    assert cf_map["po_verified"].value == "Yes"
    assert cf_map["rush_delivery"].field_type == "bool"
    assert cf_map["rush_delivery"].value == "No"
    assert 'data-gt="po_verified" data-gt-role="field" data-gt-type="bool">Yes<' in tmpl_sp.html
    assert cf_map["department_code"].value == "FIN-902"

    # Defense-in-depth: _render_custom_fields_table itself filters decision keys even if called directly.
    raw_html = templates._render_custom_fields_table(
        [
            pools.CustomFieldEntry(key="expected_decision", label="Expected", field_type="string", value="HOLD"),
            pools.CustomFieldEntry(key="flag_reason", label="Flag", field_type="string", value="fraud"),
        ]
    )
    assert raw_html == ""

    # Multi-page GST invoice also strips all decision keys cleanly.
    tmpl_mp = templates.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split="train",
        seed=17,
        field_overrides=forbidden_overrides,
    )
    assert "REJECT_DUPLICATE" not in tmpl_mp.html
    assert "status_stamp_cancelled" not in tmpl_mp.html


def test_p1_1_and_p1_4_gst_intra_inter_state_line_count_page_count_and_validator() -> None:
    """P1-1 + P1-4: Intra vs inter-state, state codes, n_items, page_count, INR/slab/GSTIN validator."""
    # 1. Intra-state brief (Maharashtra 27 -> 27, 22 lines, 2 pages): same-state GSTINs, CGST+SGST, zero IGST.
    intra_tmpl = templates.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split="train",
        seed=42,
        n_items=22,
        inter_state=False,
        vendor_state_code="27",
        buyer_state_code="27",
        page_count=2,
    )
    d_intra = intra_tmpl.data
    assert d_intra["is_inter_state"] is False
    assert d_intra["vendor"]["gstin"][:2] == "27"
    assert d_intra["buyer"]["gstin"][:2] == "27"
    assert gst.validate_gstin(d_intra["vendor"]["gstin"])
    assert gst.validate_gstin(d_intra["buyer"]["gstin"])
    assert gst.validate_irn(d_intra["irn"])
    assert len(d_intra["lines"]) == 22
    assert d_intra["page_count"] == 2
    assert d_intra["cgst_total"] > Decimal("0.00")
    assert d_intra["sgst_total"] > Decimal("0.00")
    assert d_intra["igst_total"] == Decimal("0.00")
    assert d_intra["cgst_total"] + d_intra["sgst_total"] == d_intra["tax_amount"]
    assert d_intra["subtotal"] + d_intra["tax_amount"] == d_intra["grand_total"]
    assert "igst_total" not in intra_tmpl.html
    assert "cgst_total" in intra_tmpl.html and "sgst_total" in intra_tmpl.html

    # 2. Inter-state brief (KA 29 -> TN 33, 20 lines, 3 pages): different-state GSTINs, IGST only, zero CGST/SGST.
    inter_tmpl = templates.build_document_template(
        family="invoice",
        template_variant="invoice_gst_zoho",
        split="test",
        seed=43,
        line_count=20,
        inter_state=True,
        state_codes=("29", "33"),
        page_count=3,
    )
    d_inter = inter_tmpl.data
    assert d_inter["is_inter_state"] is True
    assert d_inter["vendor"]["gstin"][:2] == "29"
    assert d_inter["buyer"]["gstin"][:2] == "33"
    assert d_inter["place_of_supply"] == "Tamil Nadu (33)"
    assert len(d_inter["lines"]) == 20
    assert d_inter["page_count"] == 3
    assert d_inter["igst_total"] > Decimal("0.00")
    assert d_inter["cgst_total"] == Decimal("0.00")
    assert d_inter["sgst_total"] == Decimal("0.00")
    assert "igst_total" in inter_tmpl.html
    assert "cgst_total" not in inter_tmpl.html

    # 3. Single-company state (Goa "30") intra-state STILL produces same-state GSTINs (never falls back to other state).
    goa_intra = pools.sample_gst_invoice_data(
        random.Random(99), inter_state=False, vendor_state_code="30"
    )
    assert goa_intra["is_inter_state"] is False
    assert goa_intra["vendor"]["gstin"][:2] == "30"
    assert goa_intra["buyer"]["gstin"][:2] == "30"
    assert gst.validate_gstin(goa_intra["buyer"]["gstin"])
    assert goa_intra["igst_total"] == Decimal("0.00")

    # 4. Single-page invoice with GST field_schema enforces INR, GST slabs, valid GSTIN/IRN, no simultaneous taxes.
    sp_gst = pools.sample_invoice_data(
        random.Random(77),
        field_schema={
            "vendor_gstin": "string",
            "buyer_gstin": "string",
            "cgst_amount": "currency",
            "sgst_amount": "currency",
            "igst_amount": "currency",
            "irn": "string",
        },
        inter_state=True,
    )
    assert sp_gst["currency_code"] == "INR"
    assert sp_gst["currency_symbol"] == "₹"
    assert int(sp_gst["tax_rate_pct"]) in (0, 5, 12, 18, 28)
    cf = {c.key: c.value for c in sp_gst["custom_fields"]}
    assert gst.validate_gstin(cf["vendor_gstin"])
    assert gst.validate_gstin(cf["buyer_gstin"])
    assert gst.validate_irn(cf["irn"])
    assert cf["cgst_amount"] == "₹0.00"
    assert cf["sgst_amount"] == "₹0.00"
    assert cf["igst_amount"] == sp_gst["tax_amount_str"]

    # 5. Deterministic validate_gst_invoice_gt catches every GST violation cleanly.
    valid_gt = {
        "currency_code": "INR",
        "vendor_gstin": d_intra["vendor"]["gstin"],
        "buyer_gstin": d_intra["buyer"]["gstin"],
        "place_of_supply": d_intra["place_of_supply"],
        "irn": d_intra["irn"],
        "subtotal": d_intra["subtotal_str"],
        "cgst_total": d_intra["cgst_total_str"],
        "sgst_total": d_intra["sgst_total_str"],
        "tax_amount": d_intra["tax_amount_str"],
        "grand_total": d_intra["grand_total_str"],
    }
    assert factory.validate_gst_invoice_gt(valid_gt) == []

    bad_gt = {
        "currency_code": "GBP",
        "vendor_gstin": "29AABCU9603R1Z9",  # invalid checksum
        "buyer_gstin": "BUY-1234",  # placeholder
        "irn": "IRN-9999",  # placeholder
        "subtotal": "£1000.00",
        "cgst_total": "£50.00",
        "sgst_total": "£50.00",
        "igst_total": "£80.00",  # simultaneous CGST+SGST+IGST!
        "tax_amount": "£90.00",  # doesn't match 180
        "grand_total": "£1500.00",  # doesn't match 1090
        "tax_rate": "7.50%",  # non-GST slab
        "expected_decision": "FLAG",  # leaked decision key
    }
    violations = factory.validate_gst_invoice_gt(bad_gt)
    assert any("gst_non_inr_currency" in v for v in violations)
    assert any("gst_non_inr_symbol" in v for v in violations)
    assert any("gst_invalid_gstin" in v for v in violations)
    assert any("gst_placeholder_id:buyer_gstin" in v for v in violations)
    assert any("gst_placeholder_id:irn" in v for v in violations)
    assert any("gst_simultaneous_cgst_sgst_and_igst" in v for v in violations)
    assert any("gst_tax_components_mismatch" in v for v in violations)
    assert any("gst_grand_total_mismatch" in v for v in violations)
    assert any("gst_invalid_slab_rate" in v for v in violations)
    assert any("gst_decision_key_leaked" in v for v in violations)


def test_p1_4_lab_report_emits_analyte_hl_flag_gt_fields() -> None:
    """P1-4: Clinical Pathology Lab Reports include analyte_*_flag (H/L) GT fields for abnormal analytes."""
    # Single-page lab report
    res_sp = factory.materialize_document(
        {
            "family": "lab_report",
            "perturb_profile": "clean",
            "mutations": [{"op": "diagonal_stamp", "text": "VERIFIED"}],
        },
        seed=88,
        split="train",
    )
    assert res_sp.quality["passed"] is True, res_sp.quality
    fields = res_sp.ground_truth["fields"]
    flag_fields = {k: v for k, v in fields.items() if k.startswith("analyte_") and k.endswith("_flag")}
    assert len(flag_fields) >= 2, f"expected >=2 H/L flag fields, got {flag_fields}"
    assert set(flag_fields.values()).issubset({"H", "L", "N"})
    assert "H" in flag_fields.values()
    assert "L" in flag_fields.values()
    assert res_sp.ground_truth["annotations"][0]["text"] == "VERIFIED"


def test_p1_2_degrade_reconciles_derivable_fields_and_overwrite_gt() -> None:
    """P1-2: Derivable line totals are not falsely occluded; untargeted overwrite anchors & updates GT."""
    img = Image.new("RGB", (600, 760), (252, 252, 252))
    draw = ImageDraw.Draw(img)
    els = [
        render.DomGtElement("invoice_number", "field", "string", "INV-2026-01", "INV-2026-01", (40.0, 40.0, 220.0, 68.0), False, True, "Inter"),
        render.DomGtElement("line_0_qty", "field", "int", "4", "4", (40.0, 640.0, 90.0, 668.0), False, True, "Inter"),
        render.DomGtElement("line_0_unit_price", "field", "currency", "₹1,000.00", "₹1,000.00", (120.0, 640.0, 240.0, 668.0), False, True, "Inter"),
        render.DomGtElement("line_0_total", "field", "currency", "₹4,000.00", "₹4,000.00", (420.0, 660.0, 560.0, 690.0), False, True, "Inter"),
        render.DomGtElement("grand_total", "field", "currency", "₹4,720.00", "₹4,720.00", (420.0, 700.0, 560.0, 730.0), False, True, "Inter"),
    ]
    for el in els:
        draw.text((el.bbox[0] + 2, el.bbox[1] + 4), el.inner_text, fill=(15, 23, 42))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    doc = render.RenderedDocument(
        png_bytes=buf.getvalue(),
        image_width=600,
        image_height=760,
        viewport={"width": 600, "height": 760},
        gt_elements=tuple(els),
        template_family="invoice",
        template_variant="test_reconcile",
    )

    # 1. Torn corner targets grand_total and incidentally catches line_0_total while qty & unit_price survive:
    #    grand_total MUST be occluded, while derivable line_0_total MUST NOT be falsely marked occluded!
    deg_tear = degrade.degrade_document(
        doc,
        profile="clean",
        extra_operators=[{"op": "torn_corner", "target_field": "grand_total"}],
        seed=5,
    )
    assert "grand_total" in deg_tear.occluded_fields
    assert "line_0_total" not in deg_tear.occluded_fields

    # 2. Handwritten overwrite without target_field anchors onto a real surviving field and updates GT + field_metadata!
    deg_ov = degrade.degrade_document(
        doc,
        profile="clean",
        extra_operators=[{"op": "handwritten_overwrite"}],
        seed=12,
    )
    assert deg_ov.field_metadata, "expected field_metadata populated for untargeted overwrite"
    ov_key = next(iter(deg_ov.field_metadata))
    assert deg_ov.field_metadata[ov_key]["was_overwritten"] is True
    surv_map = {el.key: el.inner_text for el in deg_ov.surviving_elements}
    assert surv_map[ov_key] == deg_ov.field_metadata[ov_key]["corrected_value"]


def test_p1_8_critic_runs_on_all_profiles_and_rejects_stacked_fax_low_dpi() -> None:
    """P1-8: critique_document runs on ALL profiles (photo-realism only on photo) & rejects fax+low_dpi."""
    # 1. Classic profiles all execute document_critic and pass cleanly without false photo_realism failures.
    for prof in ("clean", "office_scan", "phone_photo", "fax"):
        res = factory.materialize_document(
            {
                "family": "invoice",
                "perturb_profile": prof,
            },
            seed=201,
            split="train",
        )
        assert res.quality["passed"] is True, f"profile={prof} failed: {res.quality['gate_results']}"
        gate_names = [g["gate"] for g in res.quality["gate_results"]]
        assert "document_critic" in gate_names

    # 2. Stacked fax + low_dpi drops effective scale to ~0.36 (< 0.48) and MUST be rejected by document_critic!
    res_stacked = factory.materialize_document(
        {
            "family": "invoice",
            "perturb_profile": "fax",
            "mutations": [{"op": "low_dpi", "dpi": 100}],
            "max_retries": 0,
        },
        seed=201,
        split="train",
    )
    assert res_stacked.quality["passed"] is False
    critic_gate = next(
        g for g in res_stacked.quality["gate_results"] if g["gate"] == "document_critic"
    )
    assert critic_gate["passed"] is False
    assert any(
        "legibility_stacked_resolution_drop" in r
        for r in critic_gate["metrics"].get("reasons", ())
    )

    # 3. GST multipage runs BOTH document_critic AND gst_domain_valid, and Option 2 PDF stays byte-deterministic!
    res_a = factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
            "field_overrides": {
                "inter_state": False,
                "vendor_state_code": "27",
                "buyer_state_code": "27",
                "page_count": 2,
                "n_items": 18,
            },
        },
        seed=305,
        split="train",
    )
    res_b = factory.materialize_document(
        {
            "family": "invoice",
            "template_variant": "invoice_gst_tally",
            "perturb_profile": "office_scan",
            "field_overrides": {
                "inter_state": False,
                "vendor_state_code": "27",
                "buyer_state_code": "27",
                "page_count": 2,
                "n_items": 18,
            },
        },
        seed=305,
        split="train",
    )
    assert res_a.quality["passed"] is True, res_a.quality["gate_results"]
    gate_names_mp = [g["gate"] for g in res_a.quality["gate_results"]]
    assert "document_critic" in gate_names_mp
    assert "gst_domain_valid" in gate_names_mp
    assert res_a.ground_truth["page_count"] == 2
    assert res_a.ground_truth["fields"]["vendor_gstin"][:2] == "27"
    assert res_a.ground_truth["fields"]["buyer_gstin"][:2] == "27"
    assert "cgst_total" in res_a.ground_truth["fields"]
    assert "sgst_total" in res_a.ground_truth["fields"]
    assert "igst_total" not in res_a.ground_truth["fields"]
    assert res_a.pdf_bytes is not None and res_a.pdf_bytes == res_b.pdf_bytes


# ---------------------------------------------------------------------------
# 10. Part 2 Opus Audit Regression Tests (P0-1, P1-1, P1-2, P1-3, Doc P2s)
# ---------------------------------------------------------------------------


def test_part2_p0_1_all_decision_synonyms_and_nested_values_never_rendered() -> None:
    """Part 2 P0-1: Decision/audit/compliance/fraud/discrepancy/rejection/approval synonyms & dicts/lists NEVER print."""
    leak_overrides: dict[str, Any] = {
        "is_valid": False,
        "fraud_reason": "SYNTH_FRAUD_REASON",
        "compliance_status": "NON_COMPLIANT_SECRET",
        "audit_result": "AUDIT_FAIL_SECRET",
        "discrepancy_reason": "QTY_MISMATCH_SECRET",
        "rejection_reason": "DUPLICATE_INV_SECRET",
        "approval_status": "REJECTED_SECRET",
        "approved_amount": 0.0,
        "risk_score": 99,
        "has_anomaly": True,
        "evaluation_outcome": "FAIL_OUTCOME",
        "custom_flag": "FLAGGED_SECRET",
        "nested_dict_override": {"secret": "NESTED_DICT_SECRET"},
        "nested_list_override": ["NESTED_LIST_SECRET"],
        # Allowed legitimate scalar document fields MUST still render:
        "payment_status": "Unpaid",
        "gst_status": "Active",
        "cost_center": "CC-404",
    }
    for key in (
        "is_valid",
        "fraud_reason",
        "compliance_status",
        "audit_result",
        "discrepancy_reason",
        "rejection_reason",
        "approval_status",
        "approved_amount",
        "risk_score",
        "has_anomaly",
        "evaluation_outcome",
        "custom_flag",
    ):
        assert templates.is_non_document_decision_key(key) is True, f"expected blocked: {key}"

    assert templates.is_non_document_decision_key("payment_status") is False
    assert templates.is_non_document_decision_key("gst_status") is False
    assert templates.is_non_document_decision_key("analyte_hb_flag") is False

    tmpl = templates.build_document_template(
        family="invoice",
        split="test",
        seed=7,
        field_overrides=leak_overrides,
    )
    for forbidden_key in (
        "is_valid",
        "fraud_reason",
        "compliance_status",
        "audit_result",
        "discrepancy_reason",
        "rejection_reason",
        "approval_status",
        "approved_amount",
        "risk_score",
        "has_anomaly",
        "evaluation_outcome",
        "custom_flag",
        "nested_dict_override",
        "nested_list_override",
    ):
        assert f'data-gt="{forbidden_key}"' not in tmpl.html
        assert forbidden_key not in tmpl.custom_field_keys

    for secret_val in (
        "SYNTH_FRAUD_REASON",
        "NON_COMPLIANT_SECRET",
        "AUDIT_FAIL_SECRET",
        "QTY_MISMATCH_SECRET",
        "DUPLICATE_INV_SECRET",
        "REJECTED_SECRET",
        "FAIL_OUTCOME",
        "FLAGGED_SECRET",
        "NESTED_DICT_SECRET",
        "NESTED_LIST_SECRET",
    ):
        assert secret_val not in tmpl.html

    # Allowed scalar fields rendered cleanly.
    assert 'data-gt="payment_status"' in tmpl.html
    assert 'data-gt="gst_status"' in tmpl.html
    assert 'data-gt="cost_center"' in tmpl.html

    # Direct _render_custom_fields_table defense-in-depth blocks decision keys, non-scalars, and empties.
    raw = templates._render_custom_fields_table(
        [
            pools.CustomFieldEntry(key="compliance_status", label="CS", field_type="string", value="FAIL"),
            pools.CustomFieldEntry(key="empty_note", label="Empty", field_type="string", value="   "),
            pools.CustomFieldEntry(key="bad_dict", label="Dict", field_type="string", value={"a": 1}),  # type: ignore[arg-type]
        ]
    )
    assert raw == ""


def test_part2_p1_1_single_page_gst_validation_currency_totals_rcm_and_cgst_sgst() -> None:
    """Part 2 P1-1 + P2s: Single-page GST runs validate_gst_invoice_gt across all task families,
    rejects USD / unreconciled subtotal, checks CGST==SGST, and reconciles reverse_charge=True."""
    # 1. Single-page GST invoice rejects USD currency override (fields AND page_ocr task families!).
    for task_fam in ("fields", "page_ocr"):
        res_usd = factory.materialize_document(
            {
                "family": "invoice",
                "task_family": task_fam,
                "inter_state": False,
                "perturb_profile": "clean",
                "field_overrides": {"currency_code": "USD"},
                "max_retries": 0,
            },
            seed=51,
            split="train",
        )
        assert res_usd.quality["passed"] is False, f"expected USD rejection for {task_fam}"
        gst_gate = next(g for g in res_usd.quality["gate_results"] if g["gate"] == "gst_domain_valid")
        assert gst_gate["passed"] is False
        assert any("gst_non_inr_currency" in v for v in gst_gate["metrics"]["violations"])

    # 2. Single-page GST invoice rejects unreconciled subtotal override vs grand_total.
    res_unrec = factory.materialize_document(
        {
            "family": "invoice",
            "task_family": "fields",
            "inter_state": False,
            "perturb_profile": "clean",
            "field_overrides": {"subtotal": "999999.00"},
            "max_retries": 0,
        },
        seed=52,
        split="train",
    )
    assert res_unrec.quality["passed"] is False
    gst_gate_u = next(g for g in res_unrec.quality["gate_results"] if g["gate"] == "gst_domain_valid")
    assert gst_gate_u["passed"] is False
    assert any("gst_grand_total_mismatch" in v for v in gst_gate_u["metrics"]["violations"])

    # 3. reverse_charge=True flows to single-page sample_invoice_data AND multi-page GST with consistent totals.
    sp_rcm = factory.materialize_document(
        {
            "family": "invoice",
            "inter_state": False,
            "reverse_charge": True,
            "perturb_profile": "clean",
            "max_retries": 0,
        },
        seed=53,
        split="train",
    )
    assert sp_rcm.quality["passed"] is True, sp_rcm.quality["gate_results"]
    assert sp_rcm.ground_truth["fields"]["reverse_charge"] == "Yes"
    assert sp_rcm.ground_truth["fields"]["grand_total"] == sp_rcm.ground_truth["fields"]["subtotal"]

    mp_rcm = templates.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split="train",
        seed=54,
        reverse_charge=True,
        inter_state=False,
    )
    assert mp_rcm.data["reverse_charge"] == "Yes"
    assert mp_rcm.data["grand_total"] == mp_rcm.data["subtotal"]
    assert factory.validate_gst_invoice_gt(
        {
            "currency_code": "INR",
            "vendor_gstin": mp_rcm.data["vendor"]["gstin"],
            "buyer_gstin": mp_rcm.data["buyer"]["gstin"],
            "place_of_supply": mp_rcm.data["place_of_supply"],
            "irn": mp_rcm.data["irn"],
            "reverse_charge": "Yes",
            "subtotal": mp_rcm.data["subtotal_str"],
            "cgst_total": mp_rcm.data["cgst_total_str"],
            "sgst_total": mp_rcm.data["sgst_total_str"],
            "tax_amount": mp_rcm.data["tax_amount_str"],
            "grand_total": mp_rcm.data["grand_total_str"],
        }
    ) == []

    # 4. CGST != SGST (> 0.01 paisa) is rejected by validate_gst_invoice_gt.
    asym_violations = factory.validate_gst_invoice_gt(
        {
            "currency_code": "INR",
            "subtotal": "₹1,000.00",
            "cgst_total": "₹100.00",
            "sgst_total": "₹80.00",
            "tax_amount": "₹180.00",
            "grand_total": "₹1,180.00",
        }
    )
    assert any("gst_cgst_sgst_asymmetric" in v for v in asym_violations)


def test_part2_p1_2_template_native_overrides_unique_data_gt_and_recompute() -> None:
    """Part 2 P1-2: Overriding template-native keys (line_0_qty, analyte_hb) updates in-place with count == 1."""
    # 1. Single-page invoice line_0_qty updates in-place, reconciles line_0_total & totals, zero duplicate data-gt.
    inv_tmpl = templates.build_document_template(
        family="invoice",
        split="train",
        seed=71,
        inter_state=False,
        field_overrides={"line_0_qty": 12},
    )
    assert inv_tmpl.html.count('data-gt="line_0_qty"') == 1
    assert inv_tmpl.data["lines"][0]["qty"] == 12
    assert "line_0_qty" not in inv_tmpl.custom_field_keys
    assert inv_tmpl.data["lines"][0]["line_total"] == (
        inv_tmpl.data["lines"][0]["unit_price"] * 12
    )
    assert inv_tmpl.data["subtotal"] + inv_tmpl.data["tax_amount"] == inv_tmpl.data["grand_total"]

    # 2. Multi-page GST invoice line_0_qty updates in-place with count == 1 and reconciled GST totals.
    gst_tmpl = templates.build_document_template(
        family="invoice",
        template_variant="invoice_gst_tally",
        split="train",
        seed=72,
        inter_state=False,
        reverse_charge=False,
        field_overrides={"line_0_qty": 9},
    )
    assert gst_tmpl.html.count('data-gt="line_0_qty"') == 1
    assert gst_tmpl.data["lines"][0]["qty"] == 9
    assert gst_tmpl.data["cgst_total"] + gst_tmpl.data["sgst_total"] == gst_tmpl.data["tax_amount"]
    assert gst_tmpl.data["subtotal"] + gst_tmpl.data["tax_amount"] == gst_tmpl.data["grand_total"]

    # 3. Lab report analyte_hb updates in-place with count == 1 and recomputes H/L abnormal flag!
    lab_tmpl = templates.build_document_template(
        family="lab_report",
        split="train",
        seed=73,
        field_overrides={"analyte_hb": "21.5"},
    )
    assert lab_tmpl.html.count('data-gt="analyte_hb"') == 1
    assert lab_tmpl.html.count('data-gt="analyte_hb_flag"') == 1
    assert "analyte_hb" not in lab_tmpl.custom_field_keys
    hb_row = next(a for a in lab_tmpl.data["analytes"] if a["gt_key"] == "analyte_hb")
    assert hb_row["value"] == "21.5"
    assert hb_row["flag"] == "H"
    assert hb_row["is_abnormal"] is True


def test_part2_p1_3_blank_no_ink_non_photo_render_rejected_by_critic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Part 2 P1-3: A broken render with dark page borders but blank/no-ink field boxes MUST FAIL document_critic."""
    # Draw dark border rectangle spanning page height (so non_blank_render and fill_ratio pass),
    # while leaving every field bbox pure flat white (missing font / white-on-white bug!).
    img = Image.new("RGB", (600, 800), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((10, 10, 590, 790), outline=(20, 20, 20), width=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    blank_fields_png = buf.getvalue()

    real_tmpl = templates.build_document_template(family="invoice", split="train", seed=19)
    broken_rendered = render.RenderedDocument(
        png_bytes=blank_fields_png,
        image_width=600,
        image_height=800,
        viewport={"width": 600, "height": 800},
        gt_elements=(
            render.DomGtElement(
                key="blk_invoice",
                role="text",
                field_type="string",
                inner_text="Invoice INV-BLANK-01 Total $100.00",
                text_content="Invoice INV-BLANK-01 Total $100.00",
                bbox=(30.0, 30.0, 560.0, 260.0),
                overflow=False,
                visible=True,
                font_family="Inter",
            ),
            render.DomGtElement(
                key="invoice_number",
                role="field",
                field_type="string",
                inner_text="INV-BLANK-01",
                text_content="INV-BLANK-01",
                bbox=(60.0, 80.0, 240.0, 110.0),
                overflow=False,
                visible=True,
                font_family="Inter",
            ),
            render.DomGtElement(
                key="grand_total",
                role="field",
                field_type="currency",
                inner_text="$100.00",
                text_content="$100.00",
                bbox=(60.0, 160.0, 220.0, 190.0),
                overflow=False,
                visible=True,
                font_family="Inter",
            ),
        ),
        errors=(),
        template_family="invoice",
        template_variant=real_tmpl.variant,
        font_paths=real_tmpl.font_paths,
    )
    monkeypatch.setattr(factory, "build_document_template", lambda **_kw: real_tmpl)
    monkeypatch.setattr(factory, "render_document_html", lambda *_a, **_kw: broken_rendered)

    res = factory.materialize_document(
        {"family": "invoice", "perturb_profile": "clean", "max_retries": 0},
        seed=19,
        split="train",
    )
    assert res.quality["passed"] is False
    critic_gate = next(g for g in res.quality["gate_results"] if g["gate"] == "document_critic")
    assert critic_gate["passed"] is False
    reasons = critic_gate["metrics"].get("reasons", ())
    assert any("legibility_low_contrast" in r for r in reasons), reasons


def test_part2_p2_direct_degrade_and_critic_resolve_photo_profile_aliases() -> None:
    """Part 2 P2: Direct calls to degrade_document and critique_document resolve desk_photo/glare/curl aliases."""
    rng = random.Random(61)
    doc = _make_seeded_doc(rng)
    for alias, canonical in (
        ("desk_photo", "phone_desk_photo"),
        ("curl", "phone_desk_photo"),
        ("glare", "phone_flash_photo"),
    ):
        deg = degrade.degrade_document(doc, profile=alias, seed=61)
        assert deg.profile == canonical
        assert deg.is_photo_profile is True

    # critique_document directly with profile="glare" / "desk_photo" enforces photo-realism checks on flat white image.
    white_img = np.full((600, 480, 3), 255, dtype=np.uint8)
    white_img[40:560, 40:440] = 250
    for alias in ("desk_photo", "glare", "curl"):
        reasons = critic.critique_document(white_img, {"fields": {}}, profile=alias)
        assert any("photo_realism_" in r for r in reasons), f"alias={alias} missed photo realism: {reasons}"


def test_r2_p1_3_table_cell_and_column_total_overrides_render_in_html() -> None:
    """R2-P1-3: table r<i>_c<j> and col_<j>_total field overrides update value_strs / col_total_strs in rendered HTML."""
    tmpl = templates.build_document_template(
        family="table",
        language="en",
        split="train",
        seed=73,
        field_overrides={
            "r0_c0": "$1,234.56",
            "col_0_total": "$9,876.54",
        },
    )
    assert 'data-gt="r0_c0" data-gt-role="field" data-gt-type="currency">$1,234.56</td>' in tmpl.html
    assert 'data-gt="col_0_total" data-gt-role="field" data-gt-type="currency">$9,876.54</td>' in tmpl.html
    assert tmpl.data["rows"][0]["value_strs"][0] == "$1,234.56"
    assert tmpl.data["col_total_strs"][0] == "$9,876.54"


# ---------------------------------------------------------------------------
# Wave-2 Lane 2 Regression Tests (v14 Audit: P0-6 Seed Collision, S3 Panels,
# Post-Override H/L Flag Recomputation, Torn-Corner Occlusion, S1 #9 Overwrite)
# ---------------------------------------------------------------------------


def test_p0_6_retry_attempt_and_page_seeds_never_collide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-6: Retry attempt seeds use domain-separated hashing so seed N retry never clones seed N+1."""
    # 1. Pure mathematical collision-freedom across 1,000 sequential scenario seeds x 5 retries.
    base_seeds = set(range(1000))
    seen_retry_seeds: set[int] = set()
    for s in range(1000):
        assert factory._derive_attempt_seed(s, 0) == s
        for attempt in range(1, 6):
            derived = factory._derive_attempt_seed(s, attempt)
            assert derived == factory._derive_attempt_seed(s, attempt)  # deterministic
            assert derived not in base_seeds, f"retry ({s}, {attempt}) collided with base seed {derived}"
            assert derived not in seen_retry_seeds, f"duplicate retry seed {derived} for ({s}, {attempt})"
            seen_retry_seeds.add(derived)
        p0 = factory._derive_page_seed(s, 0)
        p1 = factory._derive_page_seed(s, 1)
        p2 = factory._derive_page_seed(s, 2)
        assert len({p0, p1, p2}) == 3
        assert p1 != factory._derive_page_seed(s + 1, 1)

    # 2. End-to-end: forced attempt=0 gate failure on seed=107 must NOT clone seed=108 attempt=0.
    orig_gates = factory._run_document_gates_detailed
    fail_once = {"triggered": False}

    def _fail_first_call(*args: Any, **kwargs: Any) -> tuple[bool, list[dict[str, Any]]]:
        if not fail_once["triggered"]:
            fail_once["triggered"] = True
            return False, [{"gate": "synthetic_retry_trigger", "passed": False, "reason": "forced_retry", "metrics": {}}]
        return orig_gates(*args, **kwargs)

    with render.ChromiumPagePool() as pool:
        monkeypatch.setattr(factory, "_run_document_gates_detailed", _fail_first_call)
        res_107 = factory.materialize_document(
            {"family": "invoice", "perturb_profile": "clean", "max_retries": 2},
            seed=107,
            split="train",
            renderer=pool,
        )
        monkeypatch.setattr(factory, "_run_document_gates_detailed", orig_gates)
        res_108 = factory.materialize_document(
            {"family": "invoice", "perturb_profile": "clean", "max_retries": 2},
            seed=108,
            split="test",
            renderer=pool,
        )

    assert res_107.quality["passed"] is True
    assert res_108.quality["passed"] is True
    assert res_107.metadata["attempt"] == 1
    assert res_108.metadata["attempt"] == 0
    assert res_107.metadata["seed"] != res_108.metadata["seed"]
    assert res_107.ground_truth["fields"]["invoice_number"] != res_108.ground_truth["fields"]["invoice_number"]
    assert res_107.ground_truth["fields"]["grand_total"] != res_108.ground_truth["fields"]["grand_total"]


def test_p1_s3_clinical_lab_panel_diversity_explicit_and_brief_driven() -> None:
    """P1 (S3): Lab reports render authentic requested panels (Renal, Lipid, Thyroid, Vitamin, Coag, BMP, Urinalysis)."""
    assert set(templates.CLINICAL_LAB_PANELS.keys()) >= {
        "cbc",
        "lft",
        "kft",
        "lipid",
        "thyroid",
        "vitamin",
        "coagulation",
        "metabolic",
        "diabetes",
        "inflammatory",
        "urinalysis",
    }
    assert templates.resolve_lab_panels(panels=["renal", "thyroid"]) == ("kft", "thyroid")
    assert templates.resolve_lab_panels(brief="Lipid Thyroid Verified Stamp Scan") == ("lipid", "thyroid")
    assert templates.resolve_lab_panels(brief="Hepatic Renal Kalam Corrections") == ("kft", "lft")
    assert templates.resolve_lab_panels(brief="Inflammatory Vitamins Torn Corner") == ("vitamin", "inflammatory")
    assert templates.resolve_lab_panels(brief="Coagulation PT/INR & D-Dimer") == ("coagulation",)
    assert templates.resolve_lab_panels(brief="Clean clinical pathology scan") == ()

    panel_cases = (
        ({"panels": ["renal"]}, {"analyte_creat", "analyte_urea", "analyte_egfr"}, "Kidney Function Test (KFT)"),
        (
            {"prompt": "Extract fields from this Lipid Thyroid Verified Stamp Scan report."},
            {"analyte_tchol", "analyte_ldl", "analyte_tsh", "analyte_ft4"},
            "Thyroid Function Panel",
        ),
        (
            {"prompt": "Inflammatory Vitamins clinical pathology report."},
            {"analyte_crp", "analyte_vitd", "analyte_vitb12", "analyte_ferr"},
            "Iron & Vitamin Studies",
        ),
        (
            {"panel_types": ["coagulation"]},
            {"analyte_pt", "analyte_inr", "analyte_aptt", "analyte_ddimer"},
            "Coagulation Profile",
        ),
        (
            {"extra": {"panels": ["metabolic", "diabetes"]}},
            {"analyte_fbs", "analyte_hba1c", "analyte_na", "analyte_k"},
            "Basic Metabolic Panel (BMP)",
        ),
        (
            {"brief": "Quantitative urinalysis with uACR."},
            {"analyte_usg", "analyte_uph", "analyte_uacr"},
            "Quantitative Urinalysis",
        ),
    )

    with render.ChromiumPagePool() as pool:
        for spec_extra, expected_keys, expected_panel_name in panel_cases:
            res = factory.materialize_document(
                {"family": "lab_report", "perturb_profile": "clean", **spec_extra},
                seed=42,
                split="train",
                renderer=pool,
            )
            assert res.quality["passed"] is True, f"{spec_extra} failed: {res.quality}"
            fields = res.ground_truth["fields"]
            missing = expected_keys - set(fields.keys())
            assert not missing, f"{spec_extra} missing {missing}; got {sorted(fields.keys())}"
            assert expected_panel_name in (res.metadata.get("panels") or ()), res.metadata
            # Every panel guarantees testable H/L abnormal flags.
            flags = {k: v for k, v in fields.items() if k.startswith("analyte_") and k.endswith("_flag")}
            assert "H" in flags.values() and "L" in flags.values(), f"missing H/L flags for {spec_extra}: {flags}"

        # Unspecified default stays multi-panel (CBC + LFT).
        res_default = factory.materialize_document(
            {"family": "lab_report", "perturb_profile": "clean"},
            seed=42,
            split="train",
            renderer=pool,
        )
        assert res_default.quality["passed"] is True
        assert "Complete Blood Count (CBC)" in (res_default.metadata.get("panels") or ())
        assert "Liver Function Test (LFT)" in (res_default.metadata.get("panels") or ())

        # Multi-page clinical lab report honors explicit panels too.
        res_mp = factory.materialize_document(
            {
                "family": "lab_report",
                "template_variant": "lab_report_multipage_clinical",
                "panels": ["kft", "lipid", "thyroid", "coagulation"],
                "perturb_profile": "clean",
            },
            seed=43,
            split="test",
            renderer=pool,
        )
        assert res_mp.quality["passed"] is True, res_mp.quality
        mp_keys = set(res_mp.ground_truth["fields"].keys())
        assert {"analyte_creat", "analyte_tchol", "analyte_tsh", "analyte_inr"} <= mp_keys


def test_p1_s3_post_overwrite_recomputes_analyte_hl_flags_and_marks_critical() -> None:
    """P1 (S3): Handwritten pen overwrite on lab analytes recomputes H/L flags and marks field critical."""
    with render.ChromiumPagePool() as pool:
        # 1. Low (printed L) -> Normal: stale L flag MUST be removed from GT.
        res_l_to_n = factory.materialize_document(
            {
                "family": "lab_report",
                "perturb_profile": "clean",
                "field_overrides": {"analyte_hb": "10.2"},  # ref 12.0 - 16.5 -> L
                "mutations": [
                    {"op": "handwritten_overwrite", "target_field": "analyte_hb", "corrected_text": "14.2"}
                ],
            },
            seed=55,
            split="train",
            renderer=pool,
        )
        assert res_l_to_n.quality["passed"] is True, res_l_to_n.quality
        assert res_l_to_n.ground_truth["fields"]["analyte_hb"] == "14.2"
        assert "analyte_hb_flag" not in res_l_to_n.ground_truth["fields"]
        assert res_l_to_n.ground_truth["field_metadata"]["analyte_hb_flag"]["removed_stale_flag"] is True
        assert "analyte_hb" in res_l_to_n.ground_truth["verifier_config"]["critical_fields"]

        # 2. Normal (no printed flag) -> High: H flag MUST be added to GT.
        res_n_to_h = factory.materialize_document(
            {
                "family": "lab_report",
                "perturb_profile": "clean",
                "field_overrides": {"analyte_hb": "14.0"},
                "mutations": [
                    {"op": "handwritten_overwrite", "target_field": "analyte_hb", "corrected_text": "19.8"}
                ],
            },
            seed=56,
            split="train",
            renderer=pool,
        )
        assert res_n_to_h.quality["passed"] is True, res_n_to_h.quality
        assert res_n_to_h.ground_truth["fields"]["analyte_hb"] == "19.8"
        assert res_n_to_h.ground_truth["fields"].get("analyte_hb_flag") == "H"

        # 3. High (printed H) -> Low: flag MUST flip from H to L (on WBC).
        res_h_to_l = factory.materialize_document(
            {
                "family": "lab_report",
                "perturb_profile": "clean",
                "field_overrides": {"analyte_wbc": "15.20"},  # ref 4.00 - 11.00 -> H
                "mutations": [
                    {"op": "handwritten_overwrite", "target_field": "analyte_wbc", "corrected_text": "2.40"}
                ],
            },
            seed=57,
            split="test",
            renderer=pool,
        )
        assert res_h_to_l.quality["passed"] is True, res_h_to_l.quality
        assert res_h_to_l.ground_truth["fields"]["analyte_wbc"] == "2.40"
        assert res_h_to_l.ground_truth["fields"].get("analyte_wbc_flag") == "L"
        assert "analyte_wbc" in res_h_to_l.ground_truth["verifier_config"]["critical_fields"]


def test_p1_torn_corner_populates_occluded_fields_and_invoice_overwrite_coherence() -> None:
    """P1 (S3 #5 / S1 #7 / S1 #9): torn_corner always populates occluded_fields; grand_total overwrite stays coherent."""
    with render.ChromiumPagePool() as pool:
        # 1. Lab report torn_corner across default + all 4 explicit corners always populates occluded_fields.
        for corner in (None, "top_left", "top_right", "bottom_left", "bottom_right"):
            op = {"op": "torn_corner"} if corner is None else {"op": "torn_corner", "corner": corner}
            res_tc = factory.materialize_document(
                {
                    "family": "lab_report",
                    "prompt": "Inflammatory Vitamins Torn Corner Occlusion clinical lab report.",
                    "perturb_profile": "clean",
                    "mutations": [op],
                },
                seed=77,
                split="train",
                renderer=pool,
            )
            assert res_tc.quality["passed"] is True, f"corner={corner} failed: {res_tc.quality}"
            occ = res_tc.ground_truth["occluded_fields"]
            assert len(occ) >= 1, f"corner={corner} left occluded_fields empty"
            for ok in occ:
                assert res_tc.ground_truth["fields"][ok] is None
            assert res_tc.verifier_id == "document_fields_with_damage.v1"

        # 2. Multi-page GST invoice torn corner populates occluded_fields with non-derivable fields.
        res_mp_tc = factory.materialize_document(
            {
                "family": "invoice",
                "template_variant": "invoice_gst_tally",
                "perturb_profile": "clean",
                "mutations": [{"op": "torn_corner", "corner": "top_right"}],
            },
            seed=107,
            split="train",
            renderer=pool,
        )
        assert res_mp_tc.quality["passed"] is True, res_mp_tc.quality
        assert len(res_mp_tc.ground_truth["occluded_fields"]) >= 1
        assert res_mp_tc.verifier_id == "document_fields_with_damage.v1"

        # 3. S1 #9: handwritten_overwrite on grand_total scales invoice coherently & drops stale amount_in_words.
        res_inv = factory.materialize_document(
            {
                "family": "invoice",
                "template_variant": "invoice_gst_zoho",
                "perturb_profile": "clean",
                "mutations": [
                    {"op": "handwritten_overwrite", "target_field": "grand_total", "corrected_text": "₹58,420.00"}
                ],
            },
            seed=109,
            split="train",
            renderer=pool,
        )
        assert res_inv.quality["passed"] is True, res_inv.quality
        inv_fields = res_inv.ground_truth["fields"]
        tax_dec = factory._parse_gst_decimal(inv_fields["tax_amount"])
        grand_dec = factory._parse_gst_decimal(inv_fields["grand_total"])
        assert grand_dec == factory._parse_gst_decimal("58420.00")
        assert tax_dec is not None and tax_dec < grand_dec
        assert "amount_in_words" not in inv_fields
        assert res_inv.ground_truth["field_metadata"]["amount_in_words"]["superseded_by_overwrite"] == "grand_total"
        assert "grand_total" in res_inv.ground_truth["verifier_config"]["critical_fields"]


def test_wave2_p2_calibrate_invoice_scale_small_target_no_stale_totals() -> None:
    """Bonus P2: _calibrate_invoice_scale_for_overwrite never returns stale totals for target < ₹25."""
    import random
    from decimal import Decimal

    from fi.alk.synth.document.templates import (
        _calibrate_invoice_scale_for_overwrite,
        amount_to_indian_words,
        sample_gst_invoice_data,
    )

    rng = random.Random(109)
    base = sample_gst_invoice_data(rng, n_lines=3)
    # Test both tiny target (< ₹25) AND exact-collision target where abs(new_grand - target) < 1.00
    for target in (Decimal("15.00"), Decimal("5.00")):
        calibrated = _calibrate_invoice_scale_for_overwrite(
            base,
            target,
            family="gst_invoice",
            rng=random.Random(109),
        )
        sub = sum(ln["taxable"] for ln in calibrated["lines"])
        cgst = sum(ln["cgst"] for ln in calibrated["lines"])
        sgst = sum(ln["sgst"] for ln in calibrated["lines"])
        igst = sum(ln["igst"] for ln in calibrated["lines"])
        tax = cgst + sgst + igst
        assert calibrated["subtotal"] == sub
        assert calibrated["cgst_total"] == cgst
        assert calibrated["sgst_total"] == sgst
        assert calibrated["igst_total"] == igst
        assert calibrated["tax_amount"] == tax
        is_rcm = str(calibrated.get("reverse_charge", "")).strip().lower() in ("yes", "true", "1")
        expected_grand = sub if is_rcm else (sub + tax)
        assert calibrated["grand_total"] == expected_grand
        assert calibrated["amount_in_words"] == amount_to_indian_words(expected_grand)
        assert abs(calibrated["grand_total"] - target) >= Decimal("1.00")
        assert sum(h["taxable"] for h in calibrated["hsn_summary"]) == sub
        assert sum(h["total_tax"] for h in calibrated["hsn_summary"]) == tax


def test_w3_p1_n5_s3_rendered_flag_cell_overwritten_and_capture_profiles_and_p2_n3() -> None:
    """P1-N5 + P1-5 + P2-N3: Lab flag cell pen overwrite matches GT, brief maps capture profiles, SGPT >= 8.0, gender coherent."""
    # 1. P2-N3: Across 50 seeds (both default and panel-selected lab reports), every analyte is strictly
    #    positive, SGPT >= 8.0, and patient_name <-> patient_sex is 100% gender-coherent.
    male_names = templates._MALE_FIRST_NAMES
    female_names = templates._FEMALE_FIRST_NAMES
    for s in range(50):
        for brief_arg in (None, "Liver function LFT and CBC clinical panel"):
            tmpl = templates.build_document_template(
                family="lab_report",
                template_variant="lab_report_multipage_clinical" if s % 2 == 0 else None,
                split="train" if s % 2 == 0 else "test",
                seed=2000 + s,
                brief=brief_arg,
            )
            data = tmpl.data
            first_tok = str(data["patient_name"]).split()[0].strip(".,").lower()
            sex = str(data["patient_sex"]).strip().lower()
            if first_tok in male_names:
                assert sex in ("male", "m"), f"seed={s}: {data['patient_name']} got {data['patient_sex']}"
            if first_tok in female_names:
                assert sex in ("female", "f"), f"seed={s}: {data['patient_name']} got {data['patient_sex']}"
            for a in data["analytes"]:
                val_f = float(a["value"])
                assert val_f > 0.0, f"seed={s}: analyte {a['code']} printed 0.0"
                if str(a["code"]).upper() == "SGPT":
                    assert val_f >= 8.0, f"seed={s}: SGPT={val_f} < 8.0"

    # 2. P1-5: Brief capture cues map cleanly from default / office_scan.
    assert factory.infer_document_capture_profile_from_brief("Kalam Hb Overwrite Desk Photo") == "phone_desk_photo"
    assert factory.infer_document_capture_profile_from_brief("Angled phone capture of lab report") == "phone_desk_photo"
    assert factory.infer_document_capture_profile_from_brief("Kalam PLT Overwrite WhatsApp forward") == "whatsapp_forward"
    assert factory.infer_document_capture_profile_from_brief("Kalam ALP Overwrite Fax Halftone") == "fax_halftone"
    assert factory.infer_document_capture_profile_from_brief("Invoice with Flash Glare reflection") == "phone_flash_photo"

    # 3. P1-N5 + P1-5 + P1-N4 + P1-N1 end-to-end Chromium materialization checks!
    with render.ChromiumPagePool() as pool:
        # 3a. Multipage S3 lab report: Normal -> High pen overwrite MUST overwrite the printed flag cell too!
        res_s3 = factory.materialize_document(
            {
                "family": "lab_report",
                "template_variant": "lab_report_multipage_clinical",
                "perturb_profile": "office_scan",
                "brief": "Kalam WBC Overwrite WhatsApp forward clinical pathology report.",
                "field_overrides": {"analyte_wbc": "8.49"},  # ref 4.00 - 11.00 -> Normal
                "mutations": [
                    {"op": "handwritten_overwrite", "target_field": "analyte_wbc", "corrected_text": "12.80"}
                ],
            },
            seed=301,
            split="test",
            renderer=pool,
        )
        assert res_s3.quality["passed"] is True, res_s3.quality
        assert res_s3.metadata["perturb_profile"] == "whatsapp_forward"
        assert res_s3.ground_truth["fields"]["analyte_wbc"] == "12.80"
        assert res_s3.ground_truth["fields"]["analyte_wbc_flag"] == "H"
        assert res_s3.ground_truth["field_metadata"]["analyte_wbc_flag"]["flag_cell_overwritten"] is True
        flag_dmg = [
            rec
            for rec in res_s3.ground_truth["damage_records"]
            if rec.get("op") == "handwritten_overwrite" and rec.get("target_field") == "analyte_wbc_flag"
        ]
        assert flag_dmg, "Expected companion handwritten_overwrite damage record on analyte_wbc_flag cell!"
        assert "analyte_wbc" in res_s3.ground_truth["verifier_config"]["critical_fields"]

        # 3b. P1-5: Desk photo & fax halftone brief mapping on office_scan.
        res_fax = factory.materialize_document(
            {
                "family": "lab_report",
                "perturb_profile": "office_scan",
                "brief": "Hepatic panel fax halftone transmission.",
            },
            seed=302,
            split="train",
            renderer=pool,
        )
        assert res_fax.quality["passed"] is True, res_fax.quality
        assert res_fax.metadata["perturb_profile"] == "fax_halftone"

        # 3c. P1-N4: Handwritten overwrite on subtotal scales invoice coherently & marks subtotal critical.
        res_sub = factory.materialize_document(
            {
                "family": "invoice",
                "template_variant": "invoice_gst_sap_b1",
                "perturb_profile": "clean",
                "mutations": [
                    {"op": "handwritten_overwrite", "target_field": "subtotal", "corrected_text": "₹1,45,200.00"}
                ],
            },
            seed=303,
            split="test",
            renderer=pool,
        )
        assert res_sub.quality["passed"] is True, res_sub.quality
        assert "subtotal" in res_sub.ground_truth["verifier_config"]["critical_fields"]
        orig_sub = factory._parse_gst_decimal(res_sub.ground_truth["field_metadata"]["subtotal"]["original_value"])
        new_sub = factory._parse_gst_decimal(res_sub.ground_truth["fields"]["subtotal"])
        assert new_sub == factory._parse_gst_decimal("145200.00")
        assert orig_sub is not None and abs(orig_sub - new_sub) / new_sub <= Decimal("0.35")

        # 3d. P1-N1: Torn corner only places fields with occlusion >= 0.50 into occluded_fields.
        res_occ = factory.materialize_document(
            {
                "family": "invoice",
                "template_variant": "invoice_gst_tally",
                "perturb_profile": "clean",
                "mutations": [{"op": "torn_corner", "corner": "top_right"}],
            },
            seed=304,
            split="train",
            renderer=pool,
        )
        assert res_occ.quality["passed"] is True, res_occ.quality
        occ_list = res_occ.ground_truth["occluded_fields"]
        occ_fracs = res_occ.metadata["occlusion_fractions"]
        assert len(occ_list) >= 1
        for ok in occ_list:
            assert float(occ_fracs.get(ok, 0.0)) >= 0.50, f"Field {ok!r} occluded below 0.50: {occ_fracs.get(ok)}"
            assert res_occ.ground_truth["fields"][ok] is None


def test_w3_p0_1_and_p1_3_unreadable_occlusion_never_restored_and_typed_spec_brief() -> None:
    """W3-P0-1 + W3-P1-3: Never restore unreadable/clipped fields to printed GT; typed DocumentMaterializationSpec accepts brief."""
    import io

    from PIL import Image
    from pydantic import ValidationError

    from fi.alk.synth.materialize import DocumentMaterializationSpec, materialize_scenario

    # 1. W3-P0-1 Mode (b): photo-frame clipping records occlusion_fractions BEFORE unreadable continue.
    img = Image.new("RGB", (800, 1000), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    off_doc = render.RenderedDocument(
        png_bytes=buf.getvalue(),
        image_width=800,
        image_height=1000,
        viewport={"width": 800, "height": 1000},
        gt_elements=(
            render.DomGtElement(
                key="clipped_field",
                role="field",
                field_type="string",
                bbox=(-60.0, 50.0, 10.0, 80.0),
                inner_text="SECRET",
                text_content="SECRET",
                visible=True,
                overflow=False,
                font_family="sans",
            ),
            render.DomGtElement(
                key="visible_field",
                role="field",
                field_type="string",
                bbox=(200.0, 200.0, 400.0, 240.0),
                inner_text="OK",
                text_content="OK",
                visible=True,
                overflow=False,
                font_family="sans",
            ),
        ),
        template_family="invoice",
        template_variant="v",
        font_paths=(),
    )
    deg_ph = degrade.degrade_document(off_doc, profile="phone_desk_photo", seed=1)
    assert "clipped_field" in deg_ph.occluded_fields
    assert "clipped_field" in deg_ph.occlusion_fractions
    assert deg_ph.occlusion_fractions["clipped_field"] > 0.15
    assert 0 in deg_ph.unreadable_rect_indices

    # 2. W3-P1-3: DocumentMaterializationSpec accepts `brief` while preserving extra="forbid".
    spec_ok = DocumentMaterializationSpec.model_validate(
        {"family": "lab_report", "brief": "desk photo of liver function test"}
    )
    assert spec_ok.brief == "desk photo of liver function test"
    with pytest.raises(ValidationError):
        DocumentMaterializationSpec.model_validate({"family": "lab_report", "unknown_extra_key": 1})

    with render.ChromiumPagePool() as pool:
        # 3. W3-P0-1 Mode (a): partial_occlusion(fraction=0.35) MUST keep grand_total occluded & None!
        res_po = factory.materialize_document(
            {
                "family": "invoice",
                "perturb_profile": "clean",
                "mutations": [{"op": "partial_occlusion", "target_field": "grand_total", "fraction": 0.35}],
            },
            seed=42,
            split="train",
            renderer=pool,
        )
        assert "grand_total" in res_po.ground_truth["occluded_fields"]
        assert res_po.ground_truth["fields"]["grand_total"] is None
        assert res_po.verifier_id == "document_fields_with_damage.v1"

        # 4. W3-P1-3 end-to-end through materialize_scenario -> typed DocumentMaterializationSpec -> factory!
        res_brief = materialize_scenario(
            {"type": "document", "spec": {"family": "lab_report", "brief": "desk photo of liver function test"}},
            seed=1,
            split="train",
            renderer=pool,
        )
        assert res_brief.quality["passed"] is True, res_brief.quality
        assert res_brief.metadata["perturb_profile"] == "phone_desk_photo"
        assert "analyte_sgpt" in res_brief.ground_truth["fields"]





