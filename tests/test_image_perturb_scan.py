"""Wave 1 tests for document-scan image perturbation operators, homography
composition/tracking, named scan profiles, and protected-rect occlusion guards.
"""

from __future__ import annotations

import importlib
from typing import Any

import numpy as np
import pytest

from fi.alk import image_perturb as ip


def _doc_raster(h: int = 160, w: int = 200) -> np.ndarray:
    """Synthetic clean document page (off-white paper with dark text-like bars)."""

    img = np.full((h, w, 3), 246, dtype=np.uint8)
    # Header bar + several dark "text lines".
    img[16:26, 20:150, :] = 24
    img[42:48, 20:170, :] = 32
    img[58:64, 20:140, :] = 32
    img[80:94, 20:110, :] = 18
    img[110:120, 40:180, :] = 28
    return img


def _box_raster(box: list[int], *, h: int = 240, w: int = 280) -> np.ndarray:
    """Synthetic white rectangle on a pure black canvas for exact homography tests."""

    img = np.zeros((h, w, 3), dtype=np.uint8)
    x0, y0, x1, y1 = box
    img[y0:y1, x0:x1, :] = 255
    return img


def _measured_white_box(raster: np.ndarray) -> list[float]:
    """Measure the tight sub-pixel AABB ``[min_x, min_y, max_x, max_y]`` of rendered
    non-background pixels by locating the 0.5-intensity edge crossing along the
    column and row max profiles (avoiding integer-grid rounding artifacts)."""

    plane = raster[:, :, 0].astype(np.float64) / 255.0
    col_max = plane.max(axis=0)
    row_max = plane.max(axis=1)

    def _bounds_1d(profile: np.ndarray) -> tuple[float, float]:
        indices = np.where(profile >= 0.5)[0]
        assert len(indices) > 0, "expected non-empty foreground pixels"
        i0, i1 = int(indices[0]), int(indices[-1])
        if i0 > 0 and profile[i0] > profile[i0 - 1]:
            t_lo = (0.5 - profile[i0 - 1]) / (profile[i0] - profile[i0 - 1])
            lo = (i0 - 0.5) + float(t_lo)
        else:
            lo = float(i0)
        if i1 + 1 < len(profile) and profile[i1] > profile[i1 + 1]:
            t_hi = (profile[i1] - 0.5) / (profile[i1] - profile[i1 + 1])
            hi = (i1 + 0.5) + float(t_hi)
        else:
            hi = float(i1 + 1)
        return lo, hi

    min_x, max_x = _bounds_1d(col_max)
    min_y, max_y = _bounds_1d(row_max)
    return [min_x, min_y, max_x, max_y]


def _measured_centroid(raster: np.ndarray) -> tuple[float, float]:
    """Intensity-weighted centroid in continuous pixel-area coordinates."""

    weights = raster[:, :, 0].astype(np.float64)
    total = float(weights.sum())
    assert total > 0.0
    h, w = weights.shape
    yy, xx = np.meshgrid(
        np.arange(h, dtype=np.float64) + 0.5,
        np.arange(w, dtype=np.float64) + 0.5,
        indexing="ij",
    )
    return (float((weights * xx).sum() / total), float((weights * yy).sum() / total))


# ---------------------------------------------------------------------------
# 1. V1 contract preservation
# ---------------------------------------------------------------------------


def test_v1_contract_and_raise_wall_untouched() -> None:
    assert ip.V1_IMAGE_PERTURBATION_OPERATORS == (
        "blur",
        "jpeg_compress",
        "resolution_drop",
        "occlusion",
    )
    raster = _doc_raster(h=48, w=64)
    for new_op in (
        "rotate_skew",
        "perspective_warp",
        "fold_crease",
        "shadow_gradient",
        "paper_texture",
        "gaussian_noise",
        "salt_pepper",
        "ink_bleed",
        "brightness_contrast",
        "real_jpeg",
    ):
        assert new_op in ip.DOCUMENT_SCAN_OPERATORS
        assert new_op not in ip.V1_IMAGE_PERTURBATION_OPERATORS
        with pytest.raises(ip.ImagePerturbationError) as excinfo:
            ip.apply_image_perturbations(raster, operators=[new_op], seed=0)
        assert new_op in str(excinfo.value)


# ---------------------------------------------------------------------------
# 2. Determinism across all operators and profiles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operator", ip.DOCUMENT_SCAN_OPERATORS)
def test_every_document_scan_operator_is_deterministic(operator: str) -> None:
    raster = _doc_raster(h=64, w=80)
    res_a = ip.apply_document_scan_perturbations(raster, operators=[operator], seed=42)
    res_b = ip.apply_document_scan_perturbations(raster, operators=[operator], seed=42)

    assert res_a.raster.shape == raster.shape
    assert res_a.raster.dtype == np.uint8
    assert np.array_equal(res_a.raster, res_b.raster)
    assert np.array_equal(res_a.homography, res_b.homography)
    assert res_a.operators_applied == res_b.operators_applied
    assert res_a.unreadable_rect_indices == res_b.unreadable_rect_indices
    assert res_a.seed == 42


@pytest.mark.parametrize(
    "operator",
    (
        "rotate_skew",
        "perspective_warp",
        "fold_crease",
        "shadow_gradient",
        "paper_texture",
        "gaussian_noise",
        "salt_pepper",
        "occlusion",
    ),
)
def test_seeded_operators_vary_across_seeds(operator: str) -> None:
    raster = _doc_raster(h=80, w=96)
    res_1 = ip.apply_document_scan_perturbations(raster, operators=[operator], seed=1)
    res_2 = ip.apply_document_scan_perturbations(raster, operators=[operator], seed=99)
    assert not np.array_equal(res_1.raster, res_2.raster)


@pytest.mark.parametrize("profile", tuple(ip.DOCUMENT_SCAN_PROFILES.keys()))
def test_profiles_run_and_are_byte_identical_for_same_seed(profile: str) -> None:
    raster = _doc_raster(h=96, w=120)
    boxes = [[20.0, 16.0, 100.0, 26.0], [20.0, 42.0, 110.0, 48.0]]

    a = ip.apply_document_scan_perturbations(
        raster, profile=profile, boxes=boxes, seed=1337
    )
    b = ip.apply_document_scan_perturbations(
        raster, profile=profile, boxes=boxes, seed=1337
    )

    assert isinstance(a, ip.DocumentPerturbResult)
    assert a.raster.shape == raster.shape
    assert a.raster.dtype == np.uint8
    assert a.homography.shape == (3, 3)
    assert a.homography.dtype == np.float64
    assert len(a.boxes) == len(boxes)

    assert np.array_equal(a.raster, b.raster)
    assert np.array_equal(a.homography, b.homography)
    assert a.boxes == b.boxes
    assert a.operators_applied == b.operators_applied
    assert a.unreadable_rect_indices == b.unreadable_rect_indices
    assert a.seed == 1337

    if profile == "clean":
        assert np.array_equal(a.raster, raster)
        assert np.array_equal(a.homography, np.eye(3, dtype=np.float64))
        assert a.boxes == boxes
        assert a.operators_applied == []
        assert a.unreadable_rect_indices == []
    else:
        assert not np.array_equal(a.raster, raster)
        assert len(a.operators_applied) > 0


def test_profiles_set_contains_all_five_named_profiles() -> None:
    assert set(ip.DOCUMENT_SCAN_PROFILES.keys()) == {
        "clean",
        "office_scan",
        "phone_photo",
        "fax",
        "thermal_faded",
    }


def test_unknown_profile_or_operator_raises() -> None:
    raster = _doc_raster(h=32, w=32)
    with pytest.raises(ip.ImagePerturbationError):
        ip.apply_document_scan_perturbations(raster, profile="xerox_9000", seed=0)
    with pytest.raises(ip.ImagePerturbationError):
        ip.apply_document_scan_perturbations(raster, operators=["sharpen"], seed=0)


# ---------------------------------------------------------------------------
# 3. Homography & box transform accuracy (< 0.5 px)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("angle_deg", [-4.0, -2.3, 0.0, 1.75, 3.8, 12.5])
def test_rotate_skew_box_homography_accuracy_under_half_pixel(angle_deg: float) -> None:
    box = [60, 70, 180, 130]
    canvas = _box_raster(box, h=240, w=280)

    warped, homography = ip.rotate_skew(canvas, angle_deg=angle_deg, fill=0)
    predicted = ip.transform_boxes_homography([box], homography)[0]
    actual = _measured_white_box(warped)

    max_err = max(abs(a - p) for a, p in zip(actual, predicted, strict=True))
    assert max_err < 0.5, f"angle={angle_deg}: actual={actual}, predicted={predicted}, err={max_err}"

    cx_act, cy_act = _measured_centroid(warped)
    cx_pred, cy_pred = ip.apply_homography_point(120.0, 100.0, homography)
    assert abs(cx_act - cx_pred) < 0.05 and abs(cy_act - cy_pred) < 0.05


@pytest.mark.parametrize("seed", [0, 7, 19, 42, 101])
@pytest.mark.parametrize("strength", [0.02, 0.03, 0.05])
def test_perspective_warp_box_homography_accuracy_under_half_pixel(
    seed: int, strength: float
) -> None:
    box = [70, 65, 195, 145]
    canvas = _box_raster(box, h=240, w=280)

    warped, homography = ip.perspective_warp(
        canvas, strength=strength, seed=seed, fill=0
    )
    predicted = ip.transform_boxes_homography([box], homography)[0]
    actual = _measured_white_box(warped)

    max_err = max(abs(a - p) for a, p in zip(actual, predicted, strict=True))
    assert max_err < 0.5, (
        f"seed={seed}, strength={strength}: actual={actual}, predicted={predicted}, err={max_err}"
    )


@pytest.mark.parametrize("bad_strength", [-0.01, 0.151, 0.25, 0.4, float("nan"), float("inf")])
def test_perspective_warp_rejects_out_of_range_strength(bad_strength: float) -> None:
    canvas = _doc_raster(h=64, w=80)
    with pytest.raises(ip.ImagePerturbationError, match="strength"):
        ip.perspective_warp(canvas, strength=bad_strength, seed=0)


def test_perspective_warp_accepts_boundary_strengths() -> None:
    canvas = _doc_raster(h=64, w=80)
    zero_warped, zero_h = ip.perspective_warp(canvas, strength=0.0, seed=3)
    assert np.array_equal(zero_warped, canvas)
    assert np.array_equal(zero_h, np.eye(3, dtype=np.float64))

    max_warped, max_h = ip.perspective_warp(canvas, strength=0.15, seed=3)
    assert max_warped.shape == canvas.shape
    assert not np.array_equal(max_h, np.eye(3, dtype=np.float64))


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
def test_fold_crease_preserves_exact_identity_homography(axis: str) -> None:
    box = [50, 60, 170, 120]
    canvas = _doc_raster(h=200, w=240)

    creased, homography = ip.fold_crease(canvas, axis=axis, intensity=0.3, seed=5)
    assert np.array_equal(homography, np.eye(3, dtype=np.float64))
    assert not np.array_equal(creased, canvas)
    predicted = ip.transform_boxes_homography([box], homography)[0]
    assert predicted == [float(v) for v in box]


def test_composed_geometric_pipeline_homography_under_half_pixel() -> None:
    """Compose perspective_warp + rotate_skew + fold_crease and verify the
    accumulated H_total = H_step @ H_total tracks the rendered box within 0.5 px."""

    box = [75, 70, 195, 135]
    canvas = _box_raster(box, h=260, w=300)

    result = ip.apply_document_scan_perturbations(
        canvas,
        operators=[
            ("perspective_warp", {"strength": 0.03, "fill": 0}),
            ("rotate_skew", {"angle_deg": 2.8, "fill": 0}),
            ("fold_crease", {"axis": "horizontal", "intensity": 0.1}),
        ],
        boxes=[box],
        seed=23,
    )

    predicted = result.boxes[0]
    actual = _measured_white_box(result.raster)
    max_err = max(abs(a - p) for a, p in zip(actual, predicted, strict=True))
    assert max_err < 0.5, f"actual={actual}, predicted={predicted}, err={max_err}"

    # Verify point round-trip through H and H^-1 is exact to floating-point precision.
    h_inv = np.linalg.inv(result.homography)
    for px, py in ((75.0, 70.0), (195.0, 70.0), (195.0, 135.0), (75.0, 135.0)):
        qx, qy = ip.apply_homography_point(px, py, result.homography)
        rx, ry = ip.apply_homography_point(qx, qy, h_inv)
        assert abs(rx - px) < 1e-9
        assert abs(ry - py) < 1e-9


def test_transform_boxes_homography_clamping() -> None:
    shift = np.array(
        [[1.0, 0.0, -20.0], [0.0, 1.0, 15.0], [0.0, 0.0, 1.0]], dtype=np.float64
    )
    unclamped = ip.transform_boxes_homography([[10.0, 80.0, 50.0, 100.0]], shift)
    assert unclamped == [[-10.0, 95.0, 30.0, 115.0]]

    clamped = ip.transform_boxes_homography(
        [[10.0, 80.0, 50.0, 100.0]], shift, image_size=(100, 100)
    )
    assert clamped == [[0.0, 95.0, 30.0, 100.0]]


# ---------------------------------------------------------------------------
# 4. Protected-rect anti-corruption rule for occlusion
# ---------------------------------------------------------------------------


def test_occlusion_avoids_protected_rects_when_space_available() -> None:
    raster = np.full((120, 160, 3), 240, dtype=np.uint8)
    protected = [[10.0, 10.0, 40.0, 30.0]]

    for seed in range(10):
        res = ip.apply_document_scan_perturbations(
            raster,
            operators=[("occlusion", {"coverage": 0.08})],
            protected_rects=protected,
            seed=seed,
        )
        # Either avoided cleanly (pixels inside protected rect untouched) or
        # recorded in unreadable_rect_indices.
        region = res.raster[10:30, 10:40, :]
        if 0 not in res.unreadable_rect_indices:
            assert np.all(region == 240)
        # With plenty of free space and small coverage, avoidance should succeed.
        assert res.unreadable_rect_indices == []


def test_occlusion_records_unreadable_indices_when_unavoidable() -> None:
    raster = np.full((100, 100, 3), 220, dtype=np.uint8)
    # Rect 0 covers the entire page (unavoidable); rect 1 also covers the entire page.
    protected = [
        [0.0, 0.0, 100.0, 100.0],
        [0.0, 0.0, 100.0, 100.0],
    ]
    res = ip.apply_document_scan_perturbations(
        raster,
        operators=[("occlusion", {"coverage": 0.2})],
        protected_rects=protected,
        seed=7,
    )
    assert res.unreadable_rect_indices == [0, 1]
    assert np.any(res.raster == 0)


def test_occlusion_protected_rects_account_for_prior_homography() -> None:
    """When a geometric transform precedes occlusion, protected_rects are checked
    in the warped coordinate frame so the anti-corruption invariant still holds."""

    raster = np.full((120, 120, 3), 235, dtype=np.uint8)
    protected = [[30.0, 30.0, 90.0, 90.0]]

    res = ip.apply_document_scan_perturbations(
        raster,
        operators=[
            ("rotate_skew", {"angle_deg": 4.0, "fill": 235}),
            ("occlusion", {"coverage": 0.5}),
        ],
        protected_rects=protected,
        seed=11,
    )
    warped_rect = ip.transform_boxes_homography(
        protected, res.homography, image_size=(120, 120)
    )[0]
    occ_rect = res.operators_applied[-1]["rect"]
    intersects = ip._rects_intersect(occ_rect, warped_rect)
    assert (0 in res.unreadable_rect_indices) == intersects


# ---------------------------------------------------------------------------
# 5. Photometric operator behavior & optional Pillow fallback
# ---------------------------------------------------------------------------


def test_photometric_operators_expected_effects() -> None:
    uniform = np.full((64, 80, 3), 200, dtype=np.uint8)

    # shadow_gradient darkens the image without exceeding original brightness.
    shaded = ip.shadow_gradient(uniform, strength=0.35, seed=3)
    assert shaded.max() <= 200
    assert shaded.min() < 160
    assert np.array_equal(ip.shadow_gradient(uniform, strength=0.0, seed=3), uniform)

    # paper_texture introduces non-zero spatial grain on a flat sheet.
    textured = ip.paper_texture(uniform, strength=0.1, seed=3)
    assert float(textured.std()) > 1.0
    assert np.array_equal(ip.paper_texture(uniform, strength=0.0, seed=3), uniform)

    # gaussian_noise adds measurable variance; sigma=0 is identity.
    noisy = ip.gaussian_noise(uniform, sigma=10.0, seed=3)
    assert float(noisy.std()) > 5.0
    assert np.array_equal(ip.gaussian_noise(uniform, sigma=0.0, seed=3), uniform)

    # salt_pepper introduces exact 0 and 255 pixels; amount=0 is identity.
    sp = ip.salt_pepper(uniform, amount=0.05, seed=3)
    assert np.any(sp == 0) and np.any(sp == 255)
    assert np.array_equal(ip.salt_pepper(uniform, amount=0.0, seed=3), uniform)

    # ink_bleed spreads dark strokes into adjacent white pixels.
    stroke = np.full((32, 32, 3), 255, dtype=np.uint8)
    stroke[16, 8:24, :] = 0
    bled = ip.ink_bleed(stroke, radius=1, strength=0.5, seed=0)
    assert bled[15, 16, 0] < 255 and bled[17, 16, 0] < 255
    assert np.array_equal(ip.ink_bleed(stroke, radius=0, strength=0.5), stroke)

    # brightness_contrast shifts brightness and compresses contrast predictably.
    brighter = ip.brightness_contrast(uniform, brightness=20.0, contrast=1.0)
    assert np.all(brighter == 220)
    faded = ip.brightness_contrast(
        np.array([[[28, 28, 28], [228, 228, 228]]], dtype=np.uint8),
        brightness=0.0,
        contrast=0.5,
    )
    assert faded[0, 0, 0] == 78 and faded[0, 1, 0] == 178
    assert np.array_equal(
        ip.brightness_contrast(uniform, brightness=0.0, contrast=1.0), uniform
    )


def test_real_jpeg_with_pillow_and_graceful_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rgb = _doc_raster(h=48, w=64)
    out_rgb = ip.real_jpeg(rgb, quality=50, seed=0)
    assert out_rgb.shape == rgb.shape
    assert out_rgb.dtype == np.uint8

    # 1-channel and 4-channel shapes are preserved.
    gray = rgb[:, :, :1]
    assert ip.real_jpeg(gray, quality=50).shape == gray.shape
    rgba = np.concatenate([rgb, np.full((48, 64, 1), 128, dtype=np.uint8)], axis=2)
    out_rgba = ip.real_jpeg(rgba, quality=50)
    assert out_rgba.shape == rgba.shape
    assert np.all(out_rgba[:, :, 3] == 128)

    # Simulate Pillow absence -> must fall back cleanly to pure-numpy jpeg_compress.
    real_import = importlib.import_module

    def _no_pil(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("PIL"):
            raise ImportError("simulated missing Pillow")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(ip.importlib, "import_module", _no_pil)
    fallback = ip.real_jpeg(rgb, quality=45, seed=7)
    expected = ip.jpeg_compress(rgb, quality=45, seed=7)
    assert np.array_equal(fallback, expected)


# ---------------------------------------------------------------------------
# 6. P1-2 Safe operator defaults: stamps, overwrites, coffee_stain, torn_corner
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stamp_text",
    [
        "VERIFIED",
        "APPROVED",
        "PAID",
        "DUPLICATE",
        "VOID",
        "CANCELLED",
        "COPY",
        "URGENT",
        "CONFIDENTIAL",
        "AUDIT HOLD",
    ],
)
def test_p1_2_diagonal_stamp_honors_requested_text_and_label(stamp_text: str) -> None:
    raster = _doc_raster(h=240, w=320)
    res_text = ip.apply_document_scan_perturbations(
        raster,
        operators=[{"op": "diagonal_stamp", "text": stamp_text}],
        seed=13,
    )
    assert len(res_text.annotations) == 1
    assert res_text.annotations[0]["text"] == stamp_text
    assert res_text.operators_applied[0]["stamp_text"] == stamp_text

    res_label = ip.apply_document_scan_perturbations(
        raster,
        operators=[{"op": "diagonal_stamp", "label": stamp_text}],
        seed=13,
    )
    assert res_label.annotations[0]["text"] == stamp_text


def test_p1_2_named_stamp_aliases_preserve_exact_semantics() -> None:
    raster = _doc_raster(h=240, w=320)
    expected = {
        "verified_stamp": "VERIFIED",
        "approved_stamp": "APPROVED",
        "paid_stamp": "PAID",
        "duplicate_stamp": "DUPLICATE",
        "void_stamp": "VOID",
        "cancelled_stamp": "CANCELLED",
        "copy_stamp": "COPY",
        "urgent_stamp": "URGENT",
        "confidential_stamp": "CONFIDENTIAL",
    }
    for op_name, want in expected.items():
        res = ip.apply_document_scan_perturbations(raster, operators=[op_name], seed=5)
        assert res.annotations[0]["text"] == want


def test_p1_2_handwritten_overwrite_anchors_real_field_when_target_missing() -> None:
    raster = _doc_raster(h=240, w=320)
    boxes = [[20.0, 20.0, 140.0, 44.0], [180.0, 160.0, 290.0, 188.0]]
    keys = ["vendor_name", "grand_total"]
    vals = ["Acme Corp", "₹1,45,000.00"]

    res = ip.apply_document_scan_perturbations(
        raster,
        operators=[{"op": "handwritten_overwrite"}],
        boxes=boxes,
        protected_rects=boxes,
        field_keys=keys,
        field_values=vals,
        seed=21,
    )
    # Must anchor onto grand_total (real surviving field) and record its overwrite + GT!
    assert 1 in res.handwritten_overwrites
    ov = res.handwritten_overwrites[1]
    assert ov["original_text"] == "₹1,45,000.00"
    assert ov["corrected_text"] != "₹1,45,000.00"
    assert ov["corrected_text"].startswith("₹")
    assert res.damage_records[0]["target_field"] == "grand_total"
    assert res.damage_records[0]["iou_with_target"] > 0.0
    assert res.operators_applied[0]["target_field"] == "grand_total"

    # When structured field_keys exist but ZERO non-block fields are available, raise clearly.
    with pytest.raises(ip.ImagePerturbationError, match="target_field"):
        ip.apply_document_scan_perturbations(
            raster,
            operators=[{"op": "handwritten_overwrite"}],
            boxes=[[20.0, 20.0, 140.0, 44.0]],
            field_keys=["blk_title"],
            field_values=["INVOICE"],
            seed=21,
        )


def test_p1_2_coffee_stain_damage_bbox_uses_clipped_radius_fraction() -> None:
    raster = _doc_raster(h=400, w=300)
    # Caller mistakenly passes radius=45 (pixel-like); renderer clips to 0.5 -> rad_px = 0.5*300 = 150.
    # Rim coverage factor is 1.20x -> rim_rad_px = 180.0 around (150, 200) -> [0, 20, 300, 380].
    res = ip.apply_document_scan_perturbations(
        raster,
        operators=[{"op": "coffee_stain", "position": (0.5, 0.5), "radius": 45}],
        seed=9,
    )
    dmg_box = res.damage_records[0]["damage_bbox"]
    assert dmg_box is not None
    # Expected box around (150, 200) with rim radius 180 -> [0, 20, 300, 380] (NOT full page [0, 0, 300, 400]!).
    assert dmg_box[1] == pytest.approx(20.0, abs=1.0)
    assert dmg_box[3] == pytest.approx(380.0, abs=1.0)
    assert res.operators_applied[0]["radius_fraction"] == pytest.approx(0.5)

    # Normal radius=0.10 on 400x300 (rad_px=30) -> rim half-width ~1.20*30 = 36px -> width/height ~72px.
    res_small = ip.apply_document_scan_perturbations(
        raster,
        operators=[{"op": "coffee_stain", "position": (0.5, 0.5), "radius": 0.10}],
        seed=9,
    )
    small_box = res_small.damage_records[0]["damage_bbox"]
    assert small_box is not None
    assert (small_box[2] - small_box[0]) == pytest.approx(72.0, abs=1.0)
    assert (small_box[3] - small_box[1]) == pytest.approx(72.0, abs=1.0)


def test_p2_resolve_photo_profile_aliases() -> None:
    assert ip.resolve_document_scan_profile("desk_photo") == "phone_desk_photo"
    assert ip.resolve_document_scan_profile("curl") == "phone_desk_photo"
    assert ip.resolve_document_scan_profile("paper-curl") == "phone_desk_photo"
    assert ip.resolve_document_scan_profile("glare") == "phone_flash_photo"
    assert ip.resolve_document_scan_profile("flash_glare") == "phone_flash_photo"
    assert ip.resolve_document_scan_profile("fax_degraded") == "fax"


def test_p1_2_torn_corner_capped_to_40_percent_of_dimensions() -> None:
    raster = _doc_raster(h=500, w=400)
    # Target in middle of page + high severity MUST still cap tear to <=40% of w and h.
    out, destroyed = ip.torn_corner(
        raster,
        corner="bottom_right",
        severity=0.95,
        target_bbox=[180.0, 100.0, 260.0, 130.0],
        seed=7,
    )
    assert out.shape == raster.shape
    assert destroyed
    union = ip._union_bbox(destroyed)
    assert union is not None
    tear_w = union[2] - union[0]
    tear_h = union[3] - union[1]
    assert tear_w <= 0.40 * 400 + 1.0, f"tear width {tear_w} exceeded 40% of 400"
    assert tear_h <= 0.40 * 500 + 1.0, f"tear height {tear_h} exceeded 40% of 500"
