"""Contract tests guaranteeing ZERO TypeError mismatches between MUTATION_CATALOGS
and the underlying image, audio, and visual perturbation operators.
"""

from __future__ import annotations

import numpy as np
import pytest

from fi.alk import image_perturb as ip
from fi.alk.harness.design.materialization import MUTATION_CATALOGS
from fi.alk.live import _perturb as ap
from fi.alk.synth.multimodal.factory import _apply_html_visual_mutations
from fi.alk.synth.speech.acoustic import apply_acoustic_mutations


def _sample_doc_raster(h: int = 240, w: int = 200) -> np.ndarray:
    rng = np.random.default_rng(123)
    arr = np.full((h, w, 3), 245, dtype=np.uint8)
    arr[40:65, 20:140] = 30
    arr[160:190, 110:185] = 25
    noise = rng.integers(-3, 4, size=arr.shape)
    return np.clip(arr.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def _sample_pcm(sr: int = 16000, duration_s: float = 0.6) -> np.ndarray:
    n = int(round(sr * duration_s))
    t = np.arange(n, dtype=np.float64) / float(sr)
    sig = (
        0.3 * np.sin(2.0 * np.pi * 240.0 * t)
        + 0.15 * np.sin(2.0 * np.pi * 720.0 * t)
        + 0.08 * np.sin(2.0 * np.pi * 1600.0 * t)
    )
    return sig.astype(np.float32)


# Every visual mutation in MUTATION_CATALOGS["ocr_document"]["visual_mutations"]
# paired with BOTH its canonical params and its documented/natural aliases.
OCR_CATALOG_EXAMPLES: dict[str, list[dict[str, object]]] = {
    "torn_corner": [
        {"corner": "bottom_right", "severity": 0.25},
        {"corner": "top_left", "fraction": 0.20},
        {"corner": "bottom_left", "size": 0.18},
        {"corner": "top_right", "ratio": 0.15},
    ],
    "diagonal_stamp": [
        {"text": "CANCELLED", "color": "#cc0000", "opacity": 0.65, "rotation_deg": -25.0},
        {"text": "VOID", "color": "#b91c1c", "opacity": 0.7, "angle": -30.0},
        {"text": "PAID", "angle_deg": 20.0},
    ],
    "handwritten_overwrite": [
        {"target_field": "grand_total", "corrected_text": "₹58,420.00", "ink_color": "#1e3a8a"},
        {"target_field": "grand_total", "new_value": "₹61,200.00", "color": "#0f172a"},
    ],
    "coffee_stain": [
        {"position": (0.65, 0.35), "opacity": 0.35, "radius": 0.12},
        {"target_field": "grand_total", "opacity": 0.30, "radius": 0.10},
        {"position": "bottom_right", "opacity": 0.28, "radius": 0.11},
        {"position": {"x": 0.4, "y": 0.6}, "opacity": 0.25, "radius": 0.09},
    ],
    "black_redaction": [
        {"target_field": "vendor_name"},
        {"target_field": "vendor_name", "padding": 4},
        {"target_field": "vendor_name", "pad": 3},
    ],
    "creased_fold": [
        {"axis": "horizontal", "position": 0.5, "intensity": 0.25},
        {"orientation": "vertical", "count": 2},
        {"orientation": "horizontal", "count": 3, "intensity": 0.20},
        {"orientation": "both", "count": 2},
    ],
    "partial_occlusion": [
        {"target_field": "vendor_name", "coverage": 0.20},
        {"target_field": "vendor_name", "fraction": 0.18},
    ],
    "low_dpi": [
        {"dpi": 96},
        {"scale": 0.6},
    ],
    "heavy_blur": [
        {"kernel_radius": 1.5},
        {"radius": 1.8},
        {"sigma": 1.3},
    ],
    "skew_rotation": [
        {"degrees": 4.5},
        {"angle_deg": -5.0},
        {"angle": 3.0},
    ],
}

SPEECH_CATALOG_EXAMPLES: dict[str, list[dict[str, object]]] = {
    "telephony_8k": [{}],
    "street_horn_burst": [
        {"snr_db": 8.0, "duration_ms": 280.0},
        {"snr_db": 6.0, "onset_ratio": 0.4},
    ],
    "call_center_crosstalk": [
        {"snr_db": 12.0},
    ],
    "fast_speech_rate": [
        {"factor": 1.25},
        {"rate": 1.30},
    ],
    "clipping_distortion": [
        {"threshold": 0.80, "mode": "hard"},
        {"drive_db": 12.0},
        {"drive_db": 10.0, "mode": "soft"},
    ],
    "packet_loss_jitter": [
        {"loss_rate": 0.08, "burst_ms": 100.0},
        {"rate": 0.05},
    ],
    "whisper_low_snr": [
        {"snr_db": 6.0, "target_dbfs": -28.0},
    ],
}


def test_ocr_catalog_is_fully_covered_and_executable():
    catalog_ops = set(MUTATION_CATALOGS["ocr_document"]["visual_mutations"].keys())
    assert catalog_ops == set(OCR_CATALOG_EXAMPLES.keys()), (
        f"Update OCR_CATALOG_EXAMPLES to cover all MUTATION_CATALOGS ops: "
        f"missing={catalog_ops - set(OCR_CATALOG_EXAMPLES)}, extra={set(OCR_CATALOG_EXAMPLES) - catalog_ops}"
    )

    raster = _sample_doc_raster()
    boxes = [[20.0, 40.0, 140.0, 65.0], [110.0, 160.0, 185.0, 190.0]]
    keys = ["vendor_name", "grand_total"]
    values = ["Acme Trading Co.", "₹52,340.00"]

    for op_name, param_variants in OCR_CATALOG_EXAMPLES.items():
        for params in param_variants:
            res = ip.apply_document_scan_perturbations(
                raster,
                operators=[{"op": op_name, **params}],
                boxes=boxes,
                protected_rects=boxes,
                field_keys=keys,
                field_values=values,
                seed=42,
            )
            assert res.raster.shape == raster.shape
            assert res.raster.dtype == np.uint8
            assert len(res.operators_applied) == 1
            assert res.operators_applied[0]["operator"] == op_name


def test_ocr_direct_function_calls_accept_documented_aliases():
    raster = _sample_doc_raster()

    r_sev, d_sev = ip.torn_corner(raster, corner="bottom_right", severity=0.25, seed=7)
    r_frac, d_frac = ip.torn_corner(raster, corner="bottom_right", fraction=0.25, seed=7)
    assert np.array_equal(r_sev, r_frac)
    assert d_sev == d_frac

    r_axis = ip.creased_fold(raster, axis="vertical", position=0.5, intensity=0.22, seed=7)
    r_orient = ip.creased_fold(raster, orientation="vertical", count=1, intensity=0.22, seed=7)
    assert np.array_equal(r_axis, r_orient)

    r_multi = ip.creased_fold(raster, orientation="horizontal", count=3, seed=7)
    assert r_multi.shape == raster.shape and not np.array_equal(r_multi, raster)

    r_deg, h_deg = ip.skew_rotation(raster, degrees=-4.0, seed=7)
    r_ang, h_ang = ip.skew_rotation(raster, angle_deg=-4.0, seed=7)
    assert np.array_equal(r_deg, r_ang)
    assert np.array_equal(h_deg, h_ang)

    r_rot = ip.diagonal_stamp(raster, text="VOID", rotation_deg=-20.0, seed=7)
    r_ang_s = ip.diagonal_stamp(raster, text="VOID", angle=-20.0, seed=7)
    assert np.array_equal(r_rot, r_ang_s)

    r_dpi = ip.low_dpi(raster, dpi=96, seed=7)
    assert r_dpi.shape == raster.shape

    r_blur = ip.heavy_blur(raster, radius=1.5, seed=7)
    assert r_blur.shape == raster.shape


def test_ocr_scan_profiles_and_aliases_all_execute():
    raster = _sample_doc_raster()
    for profile in list(MUTATION_CATALOGS["ocr_document"]["scan_profiles"]) + list(
        ip.DOCUMENT_SCAN_PROFILE_ALIASES.keys()
    ):
        res = ip.apply_document_scan_perturbations(raster, profile=profile, seed=11)
        assert res.raster.shape == raster.shape
        # Also works as composable operator entry
        res_op = ip.apply_document_scan_perturbations(
            raster, operators=[{"op": profile}], seed=11
        )
        assert res_op.raster.shape == raster.shape


def test_speech_catalog_is_fully_covered_and_executable():
    catalog_ops = set(MUTATION_CATALOGS["speech_asr"]["acoustic_mutations"].keys())
    assert catalog_ops == set(SPEECH_CATALOG_EXAMPLES.keys()), (
        f"Update SPEECH_CATALOG_EXAMPLES to cover all MUTATION_CATALOGS ops: "
        f"missing={catalog_ops - set(SPEECH_CATALOG_EXAMPLES)}, extra={set(SPEECH_CATALOG_EXAMPLES) - catalog_ops}"
    )

    pcm = _sample_pcm(sr=16000)
    for op_name, param_variants in SPEECH_CATALOG_EXAMPLES.items():
        for params in param_variants:
            out, out_sr, applied = apply_acoustic_mutations(
                pcm,
                sample_rate=16000,
                mutations=[{"op": op_name, **params}],
                seed=42,
            )
            assert out.dtype == np.float32
            assert out.size > 0
            assert out_sr in (8000, 16000)
            assert len(applied) == 1


def test_speech_profiles_and_aliases_all_execute():
    pcm = _sample_pcm(sr=16000)
    for profile in list(MUTATION_CATALOGS["speech_asr"]["acoustic_profiles"]) + list(
        ap.SYNTH_ACOUSTIC_PROFILE_ALIASES.keys()
    ):
        out, out_sr, stanza = ap.apply_synth_acoustic_chain(
            pcm, src_sr=16000, target_sr=16000, profile=profile, seed=19
        )
        assert out.dtype == np.float32 and out.size > 0
        assert out_sr == 16000
        assert stanza["profile"] in ap.SYNTH_ACOUSTIC_PROFILES


def test_multimodal_vqa_catalog_mutations_all_execute():
    html = "<html><head></head><body><div>Chart</div></body></html>"
    for op_name in MUTATION_CATALOGS["multimodal_vqa"]["visual_mutations"]:
        mutated, applied = _apply_html_visual_mutations(html, [{"op": op_name}], is_chart=True)
        assert isinstance(mutated, str)
        assert len(applied) == 1
        assert applied[0]["operator"] == op_name


@pytest.mark.parametrize("bad_profile", ["does_not_exist", "invalid_scan_xyz"])
def test_unknown_profiles_still_raise(bad_profile: str):
    with pytest.raises(ip.ImagePerturbationError):
        ip.apply_document_scan_perturbations(_sample_doc_raster(), profile=bad_profile)
    with pytest.raises(ValueError):
        ap.apply_synth_acoustic_chain(_sample_pcm(), src_sr=16000, profile=bad_profile)
