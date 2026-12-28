"""Wave 0 (G0) & Wave 1 (G1) tests: Single-Scenario Materializers & Composable Edge-Case Mutations."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from fi.alk import image_perturb as ip
from fi.alk.harness.corpora.verdict import (
    PredictionRecord,
    document_fields_verifier,
    document_fields_with_damage_verifier,
    resolve_verifier,
)
from fi.alk.harness.terminal_verdict import Status
from fi.alk.live import _perturb as live_perturb
from fi.alk.synth import (
    DocumentMaterializationSpec,
    MaterializationDirective,
    MaterializationResult,
    MutationOp,
    ProceduralTaskMaterializationSpec,
    SynthSpec,
    UtteranceMaterializationSpec,
    VisualMaterializationSpec,
    materialize_batch,
    materialize_scenario,
)
from fi.alk.synth.document import (
    ChromiumPagePool,
    DomGtElement,
    RenderedDocument,
    check_destructive_occlusion_budget,
    degrade_document,
    materialize_document,
)
from fi.alk.synth.document.templates import resolve_pinned_font_paths
from fi.alk.synth.multimodal import materialize_visual
from fi.alk.synth.procedural import materialize_task
from fi.alk.synth.speech import (
    TtsBackend,
    estimate_phoneme_count,
    from_scenario_spec,
    generate_speech_script,
    materialize_utterance,
    partition_voices,
    process_speech_audio,
)

_HAS_ORTOOLS = importlib.util.find_spec("ortools") is not None
_HAS_HIGHSPY = importlib.util.find_spec("highspy") is not None


# ---------------------------------------------------------------------------
# Deterministic offline helpers (speech waveform + synthetic RenderedDocument)
# ---------------------------------------------------------------------------


def _make_formant_speech(
    text: str,
    *,
    sample_rate: int = 24_000,
    seed: int = 0,
    voice: str = "v0",
) -> np.ndarray:
    digest = hashlib.sha256(f"{voice}:{seed}:{text}".encode("utf-8")).digest()
    rng = np.random.default_rng(int.from_bytes(digest[:8], "big"))
    phonemes = max(14, estimate_phoneme_count(text))
    duration_s = float(np.clip(phonemes * 0.085, 1.0, 6.0))
    n = int(round(duration_s * sample_rate))
    t = np.arange(n, dtype=np.float64) / float(sample_rate)

    f0_base = 135.0 + float(digest[8] % 55)
    f0 = f0_base * (1.0 + 0.07 * np.sin(2.0 * np.pi * 1.6 * t))
    phase = 2.0 * np.pi * np.cumsum(f0) / float(sample_rate)

    sig = np.zeros(n, dtype=np.float64)
    formant_centers = (
        (250.0, 0.35),
        (720.0, 0.30),
        (1650.0, 0.22),
        (2850.0, 0.16),
    )
    for k in range(1, 22):
        freq_k = k * f0_base
        if freq_k >= min(3700.0, sample_rate * 0.45):
            break
        gain = sum(w * np.exp(-0.5 * ((freq_k - c) / (180.0 + 0.12 * c)) ** 2) for c, w in formant_centers)
        if gain > 0.01:
            sig += gain * np.sin(k * phase + float(rng.uniform(0.0, 2.0 * np.pi)))

    sig += 0.03 * rng.standard_normal(n)
    sig *= 0.35 + 0.65 * (0.5 * (1.0 + np.sin(2.0 * np.pi * 3.8 * t)))
    peak = float(np.max(np.abs(sig)))
    if peak > 0.0:
        sig = sig * (0.45 / peak)
    return sig.astype(np.float32)


class _StubTtsBackend(TtsBackend):
    name = "kokoro_onnx"
    license_spdx = "Apache-2.0"
    is_cloud = False
    deterministic = True
    supported_languages = ("en", "en-US", "hi", "hi-IN", "hinglish")

    def voices(self, lang: str = "en", split: str = "train") -> list[str]:
        _ = lang
        return partition_voices([f"stub_v{i}" for i in range(8)], split)

    def synthesize(
        self,
        text: str,
        voice: str,
        *,
        lang: str = "en",
        seed: int = 0,
    ) -> tuple[np.ndarray, int]:
        _ = lang
        return _make_formant_speech(text, sample_rate=24_000, seed=seed, voice=voice), 24_000


def _make_mock_rendered_doc(
    *,
    width: int = 400,
    height: int = 400,
    elements: tuple[DomGtElement, ...] | None = None,
) -> RenderedDocument:
    img = Image.new("RGB", (width, height), (250, 250, 250))
    draw = ImageDraw.Draw(img)
    default_elements = elements or (
        DomGtElement(
            key="vendor_name",
            role="field",
            field_type="string",
            inner_text="Acme Corp",
            text_content="Acme Corp",
            bbox=(20.0, 20.0, 180.0, 48.0),
            overflow=False,
            visible=True,
            font_family="AlkTrainSans",
        ),
        DomGtElement(
            key="invoice_number",
            role="field",
            field_type="string",
            inner_text="INV-2026-0042",
            text_content="INV-2026-0042",
            bbox=(20.0, 70.0, 180.0, 98.0),
            overflow=False,
            visible=True,
            font_family="AlkTrainSans",
        ),
        DomGtElement(
            key="subtotal",
            role="field",
            field_type="currency",
            inner_text="$420.00",
            text_content="$420.00",
            bbox=(20.0, 130.0, 140.0, 158.0),
            overflow=False,
            visible=True,
            font_family="AlkTrainSans",
        ),
        DomGtElement(
            key="grand_total",
            role="field",
            field_type="currency",
            inner_text="$500.00",
            text_content="$500.00",
            bbox=(300.0, 330.0, 385.0, 365.0),
            overflow=False,
            visible=True,
            font_family="AlkTrainSans",
        ),
    )
    for el in default_elements:
        draw.rectangle(list(el.bbox), outline=(40, 40, 40), fill=(232, 236, 244))
        draw.text((el.bbox[0] + 4, el.bbox[1] + 4), el.inner_text, fill=(15, 23, 42))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    fonts = resolve_pinned_font_paths("Latn", "train_validation")
    return RenderedDocument(
        png_bytes=buf.getvalue(),
        image_width=width,
        image_height=height,
        viewport={
            "width": width,
            "height": height,
            "scrollWidth": width,
            "scrollHeight": height,
            "devicePixelRatio": 1,
        },
        gt_elements=default_elements,
        errors=(),
        template_family="invoice",
        template_variant="mock",
        font_paths=fonts,
    )


# ---------------------------------------------------------------------------
# G0: Pydantic contract & unified single-scenario materialization
# ---------------------------------------------------------------------------


def test_g0_pydantic_directive_and_flat_mutation_ops() -> None:
    op = MutationOp.model_validate(
        {"op": "diagonal_stamp", "text": "VOID", "color": "#cc0000", "opacity": 0.7}
    )
    assert op.op == "diagonal_stamp"
    assert op.params() == {"text": "VOID", "color": "#cc0000", "opacity": 0.7}
    assert op.to_op_dict() == {
        "op": "diagonal_stamp",
        "text": "VOID",
        "color": "#cc0000",
        "opacity": 0.7,
    }

    # String shorthand and nested params coercion
    assert MutationOp.model_validate("office_scan").to_op_dict() == {"op": "office_scan"}
    assert MutationOp.model_validate({"operator": "coffee_stain", "params": {"opacity": 0.4}}).to_op_dict() == {
        "op": "coffee_stain",
        "opacity": 0.4,
    }

    # Directive validates spec into the typed Pydantic model
    directive = MaterializationDirective.model_validate(
        {
            "type": "document",
            "spec": {
                "family": "invoice",
                "language": "en",
                "field_overrides": {"vendor_name": "Acme Trading Co.", "grand_total": 52340.0},
                "mutations": [
                    {"op": "diagonal_stamp", "text": "VOID", "color": "#cc0000", "opacity": 0.7},
                    {"op": "office_scan"},
                ],
            },
        }
    )
    typed = directive.typed_spec()
    assert isinstance(typed, DocumentMaterializationSpec)
    assert typed.field_overrides["vendor_name"] == "Acme Trading Co."
    assert len(typed.mutations) == 2

    # Unknown spec keys are rejected cleanly
    with pytest.raises(Exception):
        MaterializationDirective.model_validate({"type": "document", "spec": {"nonexistent_key": 123}})


def test_g0_materialize_document_builtin_and_custom_html_real_chromium() -> None:
    spec = DocumentMaterializationSpec(
        family="invoice",
        language="en",
        field_overrides={
            "vendor_name": "Acme Trading Co.",
            "vendor_tax_id": "07AABCT1234L1ZP",
            "document_status": "CANCELLED",
        },
        mutations=[
            MutationOp(op="diagonal_stamp", text="VOID", color="#cc0000", opacity=0.7),
            MutationOp(op="office_scan"),
        ],
    )
    res_a = materialize_document(spec, seed=101, split="train")
    res_b = materialize_document(spec, seed=101, split="train")

    assert isinstance(res_a, MaterializationResult)
    assert res_a.media_kind == "image"
    assert res_a.media_mime == "image/png"
    assert res_a.media_bytes and res_a.media_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert res_a.quality["passed"] is True
    assert res_a.digest.startswith("sha256:")
    # Byte-identical determinism across runs
    assert res_a.media_bytes == res_b.media_bytes
    assert res_a.ground_truth == res_b.ground_truth
    assert res_a.digest == res_b.digest
    # Field overrides reflected via exact Chromium DOM GT readback
    assert res_a.ground_truth["fields"]["vendor_name"] == "Acme Trading Co."
    assert res_a.ground_truth["fields"]["vendor_tax_id"] == "07AABCT1234L1ZP"
    assert res_a.ground_truth["fields"]["document_status"] == "CANCELLED"

    # Custom domain HTML with data-gt through the exact same Chromium DOM-GT & font cmap pipeline
    custom_html = """
    <div style="padding:32px; background:#fff; color:#111; border:2px solid #334155;">
      <h1 data-gt="blk_title" data-gt-role="title">CUSTOM SHIPPING BILL</h1>
      <p>AWB Number: <strong data-gt="awb_number" data-gt-role="field" data-gt-type="string">AWB-991042</strong></p>
      <p>Declared Value: <span data-gt="declared_value" data-gt-role="field" data-gt-type="currency">$14,250.00</span></p>
      <p>Port of Exit: <span data-gt="port_exit" data-gt-role="field" data-gt-type="string">INNSA1</span></p>
    </div>
    """
    custom_res = materialize_document(
        {
            "family": "shipping_bill",
            "custom_html": custom_html,
            "width": 640,
            "height": 420,
            "mutations": [{"op": "coffee_stain", "position": [0.75, 0.25], "opacity": 0.3}],
        },
        seed=55,
        split="train",
    )
    assert custom_res.quality["passed"] is True
    assert custom_res.ground_truth["fields"] == {
        "awb_number": "AWB-991042",
        "declared_value": "$14,250.00",
        "port_exit": "INNSA1",
    }
    assert custom_res.verifier_id == "document_fields.v1"


def test_g0_materialize_utterance_authored_and_domain(tmp_path: Path) -> None:
    backend = _StubTtsBackend()

    # Authored self-correction utterance with exact normalized written_form
    spec = UtteranceMaterializationSpec(
        domain="banking_ivr",
        language="en",
        text="My OTP is 4729 and transfer amount is $150.50.",
        tts_backend="kokoro_onnx",
        acoustic_profile="clean",
        mutations=[MutationOp(op="street_horn_burst", snr_db=8.0)],
    )
    script = from_scenario_spec(spec, split="train", seed=17)
    assert script.written_form == "My OTP is 4729 and transfer amount is $150.50."
    assert "one hundred fifty dollars and fifty cents" in script.spoken_form

    res_a = materialize_utterance(spec, seed=17, split="train", tts_backend=backend, cache_dir=tmp_path)
    res_b = materialize_utterance(spec, seed=17, split="train", tts_backend=backend, cache_dir=tmp_path)

    assert res_a.media_kind == "audio"
    assert res_a.media_mime == "audio/wav"
    assert res_a.media_bytes and res_a.media_bytes.startswith(b"RIFF")
    assert res_a.sample_rate == 16_000
    assert res_a.verifier_id == "asr_error_rate.v1"
    assert res_a.quality["passed"] is True
    assert res_a.ground_truth["written_form"] == "My OTP is 4729 and transfer amount is $150.50."
    assert res_a.media_bytes == res_b.media_bytes
    assert res_a.digest == res_b.digest

    # Domain-generated utterance via materialize_scenario
    res_dom = materialize_scenario(
        {
            "type": "utterance",
            "spec": {"domain": "clinic_intake", "language": "en", "tts_backend": "kokoro_onnx"},
        },
        seed=29,
        split="test",
        tts_backend=backend,
    )
    assert res_dom.quality["passed"] is True
    assert res_dom.ground_truth["written_form"]
    assert res_dom.ground_truth["spoken_form"]


def test_g0_materialize_visual_all_domains_and_mutations() -> None:
    # 1. Chart with overlapping_labels + dense_legend + low_contrast_theme + dual_axis_trap
    chart_res = materialize_visual(
        VisualMaterializationSpec(
            domain="charts",
            chart_type="grouped_bar",
            visual_mutations=[
                MutationOp(op="overlapping_labels"),
                MutationOp(op="dense_legend"),
                MutationOp(op="low_contrast_theme"),
                MutationOp(op="dual_axis_trap"),
            ],
        ),
        seed=42,
        split="train",
    )
    assert chart_res.media_kind == "image"
    assert chart_res.quality["passed"] is True
    assert chart_res.media_bytes and chart_res.media_bytes.startswith(b"\x89PNG")
    assert len(chart_res.ground_truth["mutations_applied"]) == 4
    assert len(chart_res.ground_truth["series"]) >= 4

    # 2. UI with modal_occlusion + mobile_viewport
    ui_res = materialize_visual(
        {
            "domain": "ui",
            "screen_type": "dashboard",
            "visual_mutations": [
                {"op": "modal_occlusion", "title": "Maintenance Alert"},
                {"op": "mobile_viewport"},
            ],
        },
        seed=73,
        split="train",
    )
    assert ui_res.media_kind == "image"
    assert ui_res.quality["passed"] is True
    assert ui_res.metadata["image_width"] == 390

    # 3. DesignWorld brief & Watercolour brief (fast pure-Python/PIL)
    dw_res = materialize_visual({"domain": "design_brief"}, seed=11, split="train")
    wc_res = materialize_visual({"domain": "watercolour"}, seed=12, split="test")
    assert dw_res.quality["passed"] is True and dw_res.media_bytes
    assert wc_res.quality["passed"] is True and wc_res.media_bytes
    assert "headline" in dw_res.ground_truth["fields"]
    assert "subject" in wc_res.ground_truth["fields"]

    # 4. Custom HTML visual
    custom_vis = materialize_visual(
        {
            "domain": "custom_html",
            "custom_html": '<div style="padding:20px;background:#fff;"><span data-gt="kpi_total" data-gt-role="field" data-gt-type="int">4096</span></div>',
            "width": 500,
            "height": 300,
        },
        seed=19,
        split="train",
    )
    assert custom_vis.quality["passed"] is True
    assert custom_vis.ground_truth["fields"]["kpi_total"] == "4096"


def test_g0_materialize_task_procedural_domains() -> None:
    # Wordle (always available, zero solver deps)
    wordle_a = materialize_task(
        ProceduralTaskMaterializationSpec(
            domain="wordle",
            difficulty_tier="hard",
            operational_brief="Solve this hard 5-letter Wordle puzzle within 6 guesses.",
        ),
        seed=42,
        split="train",
    )
    wordle_b = materialize_task(
        {"domain": "wordle", "difficulty_tier": "hard", "operational_brief": "Solve this hard 5-letter Wordle puzzle within 6 guesses."},
        seed=42,
        split="train",
    )
    assert wordle_a.media_kind == "image"
    assert wordle_a.media_mime == "image/png"
    assert wordle_a.media_bytes is not None
    assert wordle_a.media_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert wordle_a.quality["passed"] is True
    assert wordle_a.digest == wordle_b.digest
    assert len(wordle_a.ground_truth["target_word"]) == 5

    # Cards (always available, exact rational solver)
    cards_res = materialize_task(
        {"domain": "cards", "difficulty_tier": "easy", "parameters": {"n_cards": 4}},
        seed=101,
        split="test",
    )
    assert cards_res.quality["passed"] is True
    assert cards_res.ground_truth["proven_optimal"] is True
    assert cards_res.ground_truth["solution"]
    assert cards_res.verifier_id == "card_arithmetic.v1"

    # PortSim (when ortools installed)
    if _HAS_ORTOOLS:
        port_res = materialize_task(
            {
                "domain": "portsim",
                "difficulty_tier": "easy",
                "parameters": {"vessels": 6, "storm_windows": 1, "urgent_cargo": True},
                "operational_brief": "Typhoon storm window with urgent medical cargo vessel.",
            },
            seed=77,
            split="train",
        )
        assert port_res.quality["passed"] is True
        assert port_res.ground_truth["proven_optimal"] is True
        assert port_res.metadata["urgent_cargo"] is True
        assert port_res.prompt == "Typhoon storm window with urgent medical cargo vessel."

    # AirOps (when highspy installed)
    if _HAS_HIGHSPY:
        air_res = materialize_task(
            {
                "domain": "airops",
                "difficulty_tier": "easy",
                "parameters": {"capacity_drop": 1, "delay_scale": 0.8},
            },
            seed=88,
            split="train",
        )
        assert air_res.quality["passed"] is True
        assert air_res.ground_truth["proven_optimal"] is True


def test_g0_materialize_batch_reuses_single_chromium_pool() -> None:
    backend = _StubTtsBackend()
    directives = [
        {"type": "document", "spec": {"family": "invoice", "mutations": [{"op": "void_stamp"}]}},
        {"type": "document", "spec": {"family": "receipt", "mutations": [{"op": "creased_fold"}]}},
        {"type": "visual", "spec": {"domain": "charts", "chart_type": "bar"}},
        {"type": "utterance", "spec": {"domain": "banking_ivr", "text": "Transfer $50 to account 1234.", "tts_backend": "kokoro_onnx"}},
        {"type": "procedural_task", "spec": {"domain": "wordle", "difficulty_tier": "medium"}},
    ]

    with ChromiumPagePool() as pool:
        results_a = materialize_batch(
            directives,
            base_seed=1234,
            splits=["train", "train", "test", "train", "test"],
            renderer=pool,
            tts_backend=backend,
        )
        assert pool.browser_launches == 1
        assert pool.render_count == 3

    # Also verify default materialize_batch (auto-pooled) is byte-identical for the same base_seed!
    results_b = materialize_batch(
        directives,
        base_seed=1234,
        splits=["train", "train", "test", "train", "test"],
        tts_backend=backend,
    )
    assert len(results_a) == len(results_b) == 5
    for ra, rb in zip(results_a, results_b, strict=True):
        assert ra.quality["passed"] is True
        assert ra.digest == rb.digest
        assert ra.media_bytes == rb.media_bytes


# ---------------------------------------------------------------------------
# G1: Visual & Acoustic Mutation Determinism + Destructive-Occlusion GT
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("op_name", "kwargs"),
    [
        ("torn_corner", {"corner": "bottom_right", "severity": 0.3}),
        ("diagonal_stamp", {"text": "CANCELLED", "color": "#cc0000", "opacity": 0.7}),
        ("void_stamp", {}),
        ("paid_stamp", {}),
        ("coffee_stain", {"position": (0.65, 0.35), "radius": 0.12, "opacity": 0.35}),
        ("black_redaction", {"target_bbox": [20, 20, 100, 45]}),
        ("creased_fold", {"axis": "horizontal", "position": 0.5, "intensity": 0.25}),
        ("handwritten_overwrite", {"target_bbox": [20, 60, 120, 88], "corrected_text": "$450.00"}),
        ("low_dpi", {"scale": 0.45}),
        ("heavy_blur", {"kernel_radius": 2.5}),
        ("skew_rotation", {"degrees": 5.5}),
        ("partial_occlusion", {"target_bbox": [20, 20, 120, 48], "coverage": 0.15}),
    ],
)
def test_g1_every_visual_mutation_deterministic_and_effective(
    op_name: str,
    kwargs: dict[str, Any],
) -> None:
    rendered = _make_mock_rendered_doc(width=240, height=240)
    with Image.open(io.BytesIO(rendered.png_bytes)) as im:
        raster = np.asarray(im.convert("RGB"), dtype=np.uint8)

    res_a = ip.apply_document_scan_perturbations(
        raster,
        operators=[{"op": op_name, **kwargs}],
        seed=777,
    )
    res_b = ip.apply_document_scan_perturbations(
        raster,
        operators=[{"op": op_name, **kwargs}],
        seed=777,
    )
    assert np.array_equal(res_a.raster, res_b.raster), f"{op_name} is not deterministic"
    assert not np.array_equal(res_a.raster, raster), f"{op_name} had no pixel effect"


def test_g1_torn_corner_and_black_redaction_occluded_fields_and_verifier() -> None:
    mock_doc = _make_mock_rendered_doc(width=400, height=400)

    # 1. torn_corner on bottom_right destroys grand_total at (300, 330, 385, 365)
    torn_res = materialize_document(
        {
            "family": "invoice",
            "mutations": [{"op": "torn_corner", "corner": "bottom_right", "severity": 0.42}],
        },
        seed=42,
        renderer=lambda *a, **kw: mock_doc,
    )
    assert torn_res.quality["passed"] is True
    assert "grand_total" in torn_res.ground_truth["occluded_fields"]
    assert torn_res.ground_truth["fields"]["grand_total"] is None
    assert torn_res.ground_truth["fields"]["vendor_name"] == "Acme Corp"
    assert torn_res.verifier_id == "document_fields_with_damage.v1"

    # 2. black_redaction by target_field redacts invoice_number cleanly
    redacted_res = materialize_document(
        {
            "family": "invoice",
            "mutations": [{"op": "black_redaction", "target_field": "invoice_number"}],
        },
        seed=42,
        renderer=lambda *a, **kw: mock_doc,
    )
    assert redacted_res.quality["passed"] is True
    assert redacted_res.ground_truth["occluded_fields"] == ["invoice_number"]
    assert redacted_res.ground_truth["fields"]["invoice_number"] is None
    assert redacted_res.ground_truth["fields"]["grand_total"] == "$500.00"
    assert redacted_res.verifier_id == "document_fields_with_damage.v1"

    # 3. Verify document_fields_with_damage.v1 grading:
    verifier = resolve_verifier("document_fields_with_damage.v1")
    assert verifier is document_fields_with_damage_verifier

    good_pred = json.dumps(
        {
            "vendor_name": "Acme Corp",
            "invoice_number": None,
            "subtotal": "$420.00",
            "grand_total": "$500.00",
        }
    )
    rec_good = PredictionRecord(
        task="t1",
        family="document_fields",
        language="en",
        script="Latn",
        answer=good_pred,
        kind="fields",
        reference=redacted_res.ground_truth["fields"],
        metadata={
            "field_types": redacted_res.ground_truth["field_types"],
            "occluded_fields": redacted_res.ground_truth["occluded_fields"],
        },
    )
    dec_good = verifier(rec_good)
    assert dec_good.status == Status.PASSED
    assert dec_good.score == pytest.approx(1.0)

    # Hallucinating a value for the redacted field MUST fail!
    hallucinated_pred = json.dumps(
        {
            "vendor_name": "Acme Corp",
            "invoice_number": "INV-2026-0042",
            "subtotal": "$420.00",
            "grand_total": "$500.00",
        }
    )
    rec_bad = PredictionRecord(
        task="t2",
        family="document_fields",
        language="en",
        script="Latn",
        answer=hallucinated_pred,
        kind="fields",
        reference=redacted_res.ground_truth["fields"],
        metadata={
            "field_types": redacted_res.ground_truth["field_types"],
            "occluded_fields": redacted_res.ground_truth["occluded_fields"],
        },
    )
    dec_bad = verifier(rec_bad)
    assert dec_bad.status == Status.FAILED
    assert dec_bad.provenance["details"]["hallucinated_occluded_fields"] == ["invoice_number"]

    # Backwards-compatibility check: document_fields.v1 unchanged for clean non-null refs
    clean_rec = PredictionRecord(
        task="t3",
        family="document_fields",
        language="en",
        script="Latn",
        answer=json.dumps({"vendor_name": "Acme Corp"}),
        kind="fields",
        reference={"vendor_name": "Acme Corp"},
        metadata={"field_types": {"vendor_name": "string"}},
    )
    assert document_fields_verifier(clean_rec).status == Status.PASSED


def test_g1_handwritten_overwrite_updates_authoritative_gt_and_metadata() -> None:
    mock_doc = _make_mock_rendered_doc(width=400, height=400)
    res_a = materialize_document(
        {
            "family": "invoice",
            "mutations": [
                {
                    "op": "handwritten_overwrite",
                    "target_field": "grand_total",
                    "corrected_text": "$450.00",
                }
            ],
        },
        seed=99,
        renderer=lambda *a, **kw: mock_doc,
    )
    res_b = materialize_document(
        {
            "family": "invoice",
            "mutations": [
                {
                    "op": "handwritten_overwrite",
                    "target_field": "grand_total",
                    "corrected_text": "$450.00",
                }
            ],
        },
        seed=99,
        renderer=lambda *a, **kw: mock_doc,
    )
    assert res_a.quality["passed"] is True
    assert res_a.media_bytes == res_b.media_bytes
    assert res_a.ground_truth["fields"]["grand_total"] == "$450.00"
    assert res_a.ground_truth["field_metadata"]["grand_total"] == {
        "was_overwritten": True,
        "original_value": "$500.00",
        "corrected_value": "$450.00",
    }


def test_g1_excessive_gt_destruction_fails_quality_gate() -> None:
    mock_doc = _make_mock_rendered_doc(width=400, height=400)
    # Redacting all 4 fields = 100% > 80% threshold -> must fail quality gate cleanly!
    res = materialize_document(
        {
            "family": "invoice",
            "mutations": [
                {"op": "black_redaction", "target_field": "vendor_name"},
                {"op": "black_redaction", "target_field": "invoice_number"},
                {"op": "black_redaction", "target_field": "subtotal"},
                {"op": "black_redaction", "target_field": "grand_total"},
            ],
        },
        seed=13,
        renderer=lambda *a, **kw: mock_doc,
    )
    assert res.quality["passed"] is False
    failed_gates = [g for g in res.quality["gate_results"] if not g["passed"]]
    assert any(g["reason"] == "excessive_gt_destruction" for g in failed_gates)
    assert res.metadata["destroyed_fraction"] > 0.80

    # Also test degrade_document + check_destructive_occlusion_budget directly
    degraded = degrade_document(
        mock_doc,
        profile="clean",
        extra_operators=[
            {"op": "black_redaction", "target_field": "vendor_name"},
            {"op": "black_redaction", "target_field": "invoice_number"},
            {"op": "black_redaction", "target_field": "subtotal"},
            {"op": "black_redaction", "target_field": "grand_total"},
        ],
        seed=13,
    )
    gate = check_destructive_occlusion_budget(degraded)
    assert not gate.passed
    assert gate.reason == "excessive_gt_destruction"


@pytest.mark.parametrize(
    ("mut_spec",),
    [
        ({"op": "street_horn_burst", "snr_db": 8.0},),
        ({"op": "clipping_distortion", "threshold": 0.85},),
        ({"op": "packet_loss_jitter", "loss_rate": 0.05, "burst_ms": 120.0},),
        ({"op": "fast_speech_rate", "factor": 1.22},),
        ({"op": "whisper_low_snr", "snr_db": 6.0},),
        ({"op": "call_center_crosstalk", "snr_db": 12.0},),
    ],
)
def test_g1_every_acoustic_mutation_deterministic_and_passes_gate(
    mut_spec: dict[str, Any],
) -> None:
    pcm = _make_formant_speech("Please confirm my transfer of fifty dollars.", sample_rate=16_000, seed=5)
    proc_a, gate_a = process_speech_audio(
        pcm,
        src_sr=16_000,
        profile="clean",
        target_sr=16_000,
        seed=321,
        mutations=[mut_spec],
        phoneme_estimate=35,
    )
    proc_b, gate_b = process_speech_audio(
        pcm,
        src_sr=16_000,
        profile="clean",
        target_sr=16_000,
        seed=321,
        mutations=[mut_spec],
        phoneme_estimate=35,
    )
    assert gate_a.passed, f"{mut_spec['op']} unexpectedly failed gate: {gate_a.reason} {gate_a.metrics}"
    assert gate_b.passed
    assert proc_a.wav_bytes == proc_b.wav_bytes
    assert np.array_equal(proc_a.pcm, proc_b.pcm)
    # Confirm waveform actually changed relative to clean pass-through
    clean_proc, _ = process_speech_audio(
        pcm, src_sr=16_000, profile="clean", target_sr=16_000, seed=321, phoneme_estimate=35
    )
    assert proc_a.wav_bytes != clean_proc.wav_bytes


def test_g1_hinglish_transfer_accent_typo_fixed() -> None:
    assert live_perturb.CODE_SWITCH_TABLE["transfer"] == "transfar"
    assert "transfèr" not in live_perturb.CODE_SWITCH_TABLE.values()

    spec = SynthSpec(
        modality="speech_asr",
        domain="hinglish_support",
        count=40,
        seed=123,
        languages=["hi-IN"],
        extra={"code_switch_rate": 1.0},
    )
    for idx in range(40):
        for split in ("train", "test"):
            s = generate_speech_script(spec, split=split, seed=spec.task_seed(idx))
            assert "transfèr" not in s.written_form.lower()
            assert "transfèr" not in s.spoken_form.lower()


@pytest.mark.parametrize(
    ("domain", "bad_param"),
    [
        ("portsim", "storm_outage"),
        ("portsim", "urgent_deadline"),
        ("airops", "delay_cascade"),
        ("airops", "tight_constraint"),
        ("wordle", "unknown_knob"),
        ("cards", "phantom_stress_op"),
        ("card_arithmetic", "nonexistent_param"),
    ],
)
def test_p1_9_procedural_materialize_task_rejects_unknown_parameters(
    domain: str, bad_param: str
) -> None:
    """P1-9: materialize_task must raise ValueError on unknown/phantom procedural parameters."""
    with pytest.raises(ValueError, match="unknown procedural_sim parameter"):
        materialize_task(
            {
                "domain": domain,
                "difficulty_tier": "easy",
                "parameters": {bad_param: True},
            },
            seed=42,
            split="train",
        )


def test_p2_6_multimodal_rejects_unknown_visual_mutation_ops() -> None:
    """P2-6: unknown multimodal visual mutations must raise ValueError, never silently record."""
    from fi.alk.synth.multimodal.factory import _apply_html_visual_mutations

    html = "<html><head></head><body><div>Sample</div></body></html>"
    with pytest.raises(ValueError, match="unknown multimodal visual mutation"):
        _apply_html_visual_mutations(html, [{"op": "phantom_vqa_op"}], is_chart=True)

    with pytest.raises(ValueError, match="dual_axis_trap"):
        _apply_html_visual_mutations(html, [{"op": "dual_axis_trap"}], is_chart=False)

    with pytest.raises(ValueError, match="unknown multimodal visual mutation"):
        materialize_visual(
            {
                "domain": "design_brief",
                "visual_mutations": [{"op": "phantom_vqa_op"}],
            },
            seed=42,
            split="train",
        )


def test_p1_10_card_task_materialization_is_deterministic_without_wall_clock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-10: materialize_task(cards) uses time_limit=None by default and is 100% deterministic."""
    from fi.alk.bench.runners._cards import solver as cards_solver
    from fi.alk.bench.runners._cards import tasks as cards_tasks

    seen_limits: list[tuple[str, float | None]] = []
    orig_make_task = cards_tasks.make_task
    orig_solve = cards_solver.solve

    def _spy_make_task(*args: Any, **kwargs: Any) -> Any:
        seen_limits.append(("make_task", kwargs.get("time_limit")))
        return orig_make_task(*args, **kwargs)

    def _spy_solve(*args: Any, **kwargs: Any) -> Any:
        seen_limits.append(("solve", kwargs.get("time_limit")))
        return orig_solve(*args, **kwargs)

    monkeypatch.setattr(cards_tasks, "make_task", _spy_make_task)
    monkeypatch.setattr(cards_solver, "solve", _spy_solve)

    for tier, seed in (("easy", 101), ("medium", 202), ("hard", 303)):
        seen_limits.clear()
        res_a = materialize_task(
            {"domain": "cards", "difficulty_tier": tier},
            seed=seed,
            split="test",
        )
        res_b = materialize_task(
            {"domain": "cards", "difficulty_tier": tier},
            seed=seed,
            split="test",
        )
        assert res_a.quality["passed"] is True
        assert res_a.ground_truth["cards"] == res_b.ground_truth["cards"]
        assert res_a.ground_truth["target"] == res_b.ground_truth["target"]
        assert res_a.ground_truth["solution"] == res_b.ground_truth["solution"]
        assert res_a.digest == res_b.digest
        assert seen_limits
        assert all(limit is None for _fn, limit in seen_limits), seen_limits


# ---------------------------------------------------------------------------
# Wave 0 Regression Tests: Prompt Override, Verifier Config, Occlusion, Overwrites, Overrides
# ---------------------------------------------------------------------------


def test_wave0_ocr_prompt_override_preserves_keys_and_writes_verifier_config() -> None:
    mock_doc = _make_mock_rendered_doc(width=400, height=400)

    # Custom prompt missing keys MUST have exact schema keys appended
    res_custom = materialize_document(
        {
            "family": "invoice",
            "prompt": "Carefully extract invoice details for accounting review.",
        },
        seed=42,
        renderer=lambda *a, **kw: mock_doc,
    )
    assert res_custom.prompt.startswith("Carefully extract invoice details for accounting review.")
    for key in ("grand_total", "invoice_number", "subtotal", "vendor_name"):
        assert key in res_custom.prompt

    # Custom prompt already listing all exact keys must NOT duplicate key list
    explicit_prompt = "Extract vendor_name, invoice_number, subtotal, and grand_total as JSON."
    res_explicit = materialize_document(
        {"family": "invoice", "prompt": explicit_prompt},
        seed=42,
        renderer=lambda *a, **kw: mock_doc,
    )
    assert res_explicit.prompt == explicit_prompt

    # Sensible verifier_config (pass_threshold=0.9 + critical_fields present in doc)
    vc = res_custom.ground_truth["verifier_config"]
    assert vc["pass_threshold"] == pytest.approx(0.9)
    assert "grand_total" in vc["critical_fields"]
    assert "invoice_number" in vc["critical_fields"]
    assert res_custom.metadata["verifier_config"] == vc


def test_wave0_degrade_tighter_occlusion_threshold_and_overwrite_updates_page_text() -> None:
    from fi.alk.synth.document.degrade import DEFAULT_DESTRUCTIVE_OCCLUSION_THRESHOLD
    from fi.alk.synth.document.render import extract_page_text_from_gt

    assert DEFAULT_DESTRUCTIVE_OCCLUSION_THRESHOLD == pytest.approx(0.15)

    # 1. Partial occlusion at 25% (>15%, <45%) must now mark field as occluded
    mock_doc = _make_mock_rendered_doc(width=400, height=400)
    degraded_occ = degrade_document(
        mock_doc,
        profile="clean",
        extra_operators=[
            {"op": "partial_occlusion", "target_field": "vendor_name", "coverage": 0.25}
        ],
        seed=7,
    )
    assert "vendor_name" in degraded_occ.occluded_fields
    assert "vendor_name" in degraded_occ.dropped_keys

    # 2. Handwritten overwrite MUST update enclosing layout block so page_text reflects new value
    elements_with_block = (
        DomGtElement(
            key="blk_totals",
            role="table",
            field_type="string",
            inner_text="Subtotal $420.00 Total Due $500.00",
            text_content="Subtotal $420.00 Total Due $500.00",
            bbox=(10.0, 120.0, 395.0, 380.0),
            overflow=False,
            visible=True,
            font_family="AlkTrainSans",
        ),
        *mock_doc.gt_elements,
    )
    doc_with_block = _make_mock_rendered_doc(width=400, height=400, elements=elements_with_block)
    res_ov = materialize_document(
        {
            "family": "invoice",
            "mutations": [
                {
                    "op": "handwritten_overwrite",
                    "target_field": "grand_total",
                    "corrected_text": "$450.00",
                }
            ],
        },
        seed=99,
        renderer=lambda *a, **kw: doc_with_block,
    )
    assert res_ov.ground_truth["fields"]["grand_total"] == "$450.00"
    assert "$450.00" in res_ov.ground_truth["page_text"]
    assert "$500.00" not in res_ov.ground_truth["page_text"]

    # Direct degrade_document check as well
    deg_ov = degrade_document(
        doc_with_block,
        profile="clean",
        extra_operators=[
            {"op": "handwritten_overwrite", "target_field": "grand_total", "corrected_text": "$450.00"}
        ],
        seed=99,
    )
    page_txt = extract_page_text_from_gt(deg_ov.surviving_elements)
    assert "$450.00" in page_txt
    assert "$500.00" not in page_txt


def test_wave0_kyc_and_bank_statement_field_overrides() -> None:
    from fi.alk.synth.document.templates import build_document_template

    kyc_tmpl = build_document_template(
        family="kyc_form",
        split="train",
        seed=17,
        field_overrides={
            "full_name": "Priya Nair",
            "dob": "1991-04-18",
            "nationality": "Indian",
            "pep_status": True,
        },
    )
    assert kyc_tmpl.data["full_name"] == "Priya Nair"
    assert kyc_tmpl.data["date_of_birth"] == "1991-04-18"
    assert kyc_tmpl.data["pep_status"] is True
    assert "Priya Nair" in kyc_tmpl.html
    assert "1991-04-18" in kyc_tmpl.html

    bank_tmpl = build_document_template(
        family="bank_statement",
        split="train",
        seed=19,
        field_overrides={
            "account_holder": "Apex Logistics Pvt Ltd",
            "account_number": "XXXX-XXXX-7788",
            "closing_balance": 12345.67,
        },
    )
    assert bank_tmpl.data["holder"]["name"] == "Apex Logistics Pvt Ltd"
    assert bank_tmpl.data["account_number"] == "XXXX-XXXX-7788"
    assert "Apex Logistics Pvt Ltd" in bank_tmpl.html
    assert "XXXX-XXXX-7788" in bank_tmpl.html
    assert "$12,345.67" in bank_tmpl.html

