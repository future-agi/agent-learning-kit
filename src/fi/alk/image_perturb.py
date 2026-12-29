"""Phase 9B unit 1b — pure-numpy seeded image perturbation operators (the image
analogue of 9A's ``live/_perturb.py`` acoustic operators).

ARCH-9B §2.1 / decision 9B-A1b (companion module home — substrate not loop),
9B-A6 (PURE-NUMPY v1, ZERO new dep — settles Open Q4).

MANDATORY (9B-A6): imports are **numpy + stdlib ONLY**. There is NO Pillow, no
scipy, no cv2, no imageio, no scikit-image — verified ``pyproject.toml`` carries
only ``numpy>=1.26.4``. Adding Pillow for the perturbation set would be a NEW
dependency + a license-audit obligation on the public repo's Apache-2.0 posture.
The kit's live substrate already imports numpy directly. A true-libjpeg or
PNG-render path is a NAMED post-v1 Pillow extra, auto-skip when absent, never a
v1 gate dependency.

Operators are deterministic under a recorded seed so stressed runs replay
byte-identically (the determinism the gate re-asserts). Each operates on a numpy
``uint8`` raster (H x W x C) and is computed as a paired clean-vs-stressed delta
(the ``_perturb.apply_text_perturbations`` discipline).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib
import io
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

# closed set; analogue of _perturb.py PERTURBATION_OPERATORS. All pure-numpy, all
# deterministic-under-seed. apply_image_perturbations RAISES for any operator not
# in this set (the _perturb.py raise-wall pattern generalized).
V1_IMAGE_PERTURBATION_OPERATORS = ("blur", "jpeg_compress", "resolution_drop", "occlusion")


class ImagePerturbationError(ValueError):
    """Raised for an unknown operator or a mis-shaped raster (a contract error —
    the _perturb.py raise-wall analogue). A ``ValueError`` subclass."""


def _require_raster(raster: Any, *, where: str) -> np.ndarray:
    """Type-guard the input as a numpy ``uint8`` H x W x C raster. A non-uint8 /
    non-3D input raises ``ImagePerturbationError`` — we never silently
    mis-shape."""

    if not isinstance(raster, np.ndarray):
        raise ImagePerturbationError(
            f"{where} needs a numpy uint8 H x W x C raster; got {type(raster).__name__}"
        )
    if raster.ndim != 3:
        raise ImagePerturbationError(
            f"{where} needs a 3-D (H x W x C) raster; got ndim={raster.ndim}"
        )
    if raster.dtype != np.uint8:
        raise ImagePerturbationError(
            f"{where} needs a uint8 raster; got dtype={raster.dtype}"
        )
    return raster


def blur(
    raster: np.ndarray,
    *,
    kernel_radius: int | None = None,
    radius: int | None = None,
    seed: int = 0,
) -> np.ndarray:
    """Separable box-kernel blur as a numpy stride convolution (no scipy). A box
    average over a ``(2*kernel_radius+1)`` window, applied separably across rows
    then columns with edge replication. Deterministic (no rng draw); the ``seed``
    is accepted for a uniform operator signature."""

    arr = _require_raster(raster, where="blur").astype(np.float64)
    raw_radius = kernel_radius if kernel_radius is not None else (radius if radius is not None else 1)
    rad = max(int(raw_radius), 0)
    if rad == 0:
        return arr.astype(np.uint8)
    width = 2 * rad + 1

    def _box_axis(data: np.ndarray, axis: int) -> np.ndarray:
        padded = np.pad(
            data,
            [(rad, rad) if a == axis else (0, 0) for a in range(data.ndim)],
            mode="edge",
        )
        acc = np.zeros_like(data)
        for offset in range(width):
            sl = [slice(None)] * data.ndim
            sl[axis] = slice(offset, offset + data.shape[axis])
            acc = acc + padded[tuple(sl)]
        return acc / float(width)

    out = _box_axis(_box_axis(arr, 0), 1)
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def jpeg_compress(raster: np.ndarray, *, quality: int = 50, seed: int = 0) -> np.ndarray:
    """Block-DCT quantization approximation in pure numpy (8x8 DCT-II matrices +
    a quality-keyed quant table). A true libjpeg path is the post-v1 Pillow extra
    (auto-skip). Deterministic (no rng draw); ``seed`` accepted for a uniform
    signature."""

    arr = _require_raster(raster, where="jpeg_compress").astype(np.float64)
    q = int(np.clip(quality, 1, 100))
    # the standard JPEG quality -> scale heuristic.
    if q < 50:
        scale = 5000.0 / q
    else:
        scale = 200.0 - 2.0 * q
    quant = max(1.0, scale / 16.0)  # a single flat quantization step (luma-ish)

    n = 8
    k = np.arange(n)
    # DCT-II orthonormal basis (8x8), built deterministically.
    basis = np.cos(np.pi * (2 * k[:, None] + 1) * k[None, :] / (2 * n))
    basis *= np.sqrt(2.0 / n)
    basis[0, :] = np.sqrt(1.0 / n)
    # basis[i, x] applies the i-th cosine over sample x; forward = basis @ block.

    h, w, c = arr.shape
    pad_h = (-h) % n
    pad_w = (-w) % n
    padded = np.pad(arr, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge")

    out = np.empty_like(padded)
    for ch in range(c):
        plane = padded[:, :, ch] - 128.0
        for r0 in range(0, padded.shape[0], n):
            for c0 in range(0, padded.shape[1], n):
                block = plane[r0:r0 + n, c0:c0 + n]
                coeffs = basis @ block @ basis.T
                quantized = np.round(coeffs / quant) * quant
                restored = basis.T @ quantized @ basis
                out[r0:r0 + n, c0:c0 + n, ch] = restored + 128.0

    out = out[:h, :w, :]
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def resolution_drop(raster: np.ndarray, *, scale: float = 0.5, seed: int = 0) -> np.ndarray:
    """numpy decimate -> upsample (nearest), the band-limit analogue (the
    ``resample_8k`` analogue from voice). Downscale by ``scale`` then nearest-
    neighbour back to the original shape, destroying high-frequency detail.
    Deterministic (no rng draw); ``seed`` accepted for a uniform signature."""

    arr = _require_raster(raster, where="resolution_drop")
    s = float(scale)
    if not 0.0 < s < 1.0:
        # scale outside (0,1) is a no-op (full resolution).
        return arr.copy()
    h, w, _ = arr.shape
    small_h = max(1, int(round(h * s)))
    small_w = max(1, int(round(w * s)))
    # deterministic nearest-neighbour decimation.
    row_idx = (np.arange(small_h) * (h / small_h)).astype(np.int64)
    col_idx = (np.arange(small_w) * (w / small_w)).astype(np.int64)
    small = arr[np.ix_(row_idx, col_idx, np.arange(arr.shape[2]))]
    # nearest-neighbour upsample back to (h, w).
    up_rows = (np.arange(h) * (small_h / h)).astype(np.int64)
    up_cols = (np.arange(w) * (small_w / w)).astype(np.int64)
    up = small[np.ix_(up_rows, up_cols, np.arange(arr.shape[2]))]
    return up.astype(np.uint8)


def occlusion(raster: np.ndarray, *, coverage: float = 0.2, seed: int = 0) -> np.ndarray:
    """Seeded rectangular mask zeroing a region (``np.random.default_rng(seed)``).
    The mask covers approximately ``coverage`` of the area; its position is keyed
    on the seed so a re-run is byte-identical."""

    arr = _require_raster(raster, where="occlusion").copy()
    cov = float(np.clip(coverage, 0.0, 1.0))
    if cov <= 0.0:
        return arr
    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    side = float(np.sqrt(cov))
    box_h = max(1, int(round(h * side)))
    box_w = max(1, int(round(w * side)))
    top = int(rng.integers(0, max(1, h - box_h + 1)))
    left = int(rng.integers(0, max(1, w - box_w + 1)))
    arr[top:top + box_h, left:left + box_w, :] = 0
    return arr


_OPERATOR_FNS = {
    "blur": blur,
    "jpeg_compress": jpeg_compress,
    "resolution_drop": resolution_drop,
    "occlusion": occlusion,
}


def perturbations_stanza(
    applied: Sequence[Mapping[str, Any]],
    *,
    seed: int,
    paired_clean_run: str | None = None,
) -> dict[str, Any]:
    """The applied-operator stanza (the ``_perturb.perturbations_stanza``
    analogue): operator list, recorded seed, and the clean-twin link (deltas
    render upstream)."""

    return {
        "operators": [dict(record) for record in applied],
        "seed": seed,
        "paired_clean_run": paired_clean_run,
    }


def apply_image_perturbations(
    raster: np.ndarray,
    *,
    operators: Sequence[str],
    seed: int = 0,
    params: Mapping[str, Any] | None = None,
    paired_clean_run: str | None = None,
) -> dict[str, Any]:
    """Walk the operator list applying each with ``seed + index`` (the
    ``_perturb.apply_text_perturbations`` pattern). Returns
    ``{"raster": np.ndarray, "stanza": {...}, "paired_clean_run": <ref>}``.

    The stanza mirrors ``perturbations_stanza`` — the applied-operator list + the
    ``paired_clean_run`` link. The ``WorldSpec.perturbation_profile`` field
    (contract.py:214) carries the profile LABEL on the stressed run.

    RAISES ``ImagePerturbationError`` for any operator not in
    ``V1_IMAGE_PERTURBATION_OPERATORS`` (a contract error — the raise-wall).

    DETERMINISM (the gate asserts this, unit 5): same raster + same operators +
    same seed => byte-identical output raster. No wall-clock, no randomness
    outside the keyed rng."""

    out = _require_raster(raster, where="apply_image_perturbations").copy()
    params = dict(params or {})
    applied: list[dict[str, Any]] = []
    for index, operator in enumerate(operators):
        if operator not in V1_IMAGE_PERTURBATION_OPERATORS:
            raise ImagePerturbationError(
                f"unknown perturbation operator {operator!r}; "
                f"expected one of {V1_IMAGE_PERTURBATION_OPERATORS}"
            )
        op_seed = seed + index
        op_params = dict(params.get(operator) or {})
        out = _OPERATOR_FNS[operator](out, seed=op_seed, **op_params)
        applied.append({"operator": operator, "seed": op_seed, **op_params})

    return {
        "raster": out,
        "stanza": perturbations_stanza(applied, seed=seed, paired_clean_run=paired_clean_run),
        "paired_clean_run": paired_clean_run,
    }


# ---------------------------------------------------------------------------
# Wave 1: Document scan perturbation operators, homography tracking, profiles
# ---------------------------------------------------------------------------

DOCUMENT_SCAN_GEOMETRIC_OPERATORS: tuple[str, ...] = (
    "rotate_skew",
    "skew_rotation",
    "perspective_warp",
    "fold_crease",
)

DOCUMENT_SCAN_PHOTOMETRIC_OPERATORS: tuple[str, ...] = (
    "shadow_gradient",
    "paper_texture",
    "gaussian_noise",
    "salt_pepper",
    "ink_bleed",
    "brightness_contrast",
    "real_jpeg",
    "diagonal_stamp",
    "void_stamp",
    "paid_stamp",
    "cancelled_stamp",
    "duplicate_stamp",
    "verified_stamp",
    "approved_stamp",
    "copy_stamp",
    "urgent_stamp",
    "confidential_stamp",
    "coffee_stain",
    "creased_fold",
    "low_dpi",
    "heavy_blur",
)

DOCUMENT_SCAN_DESTRUCTIVE_OPERATORS: tuple[str, ...] = (
    "torn_corner",
    "black_redaction",
    "partial_occlusion",
)

DOCUMENT_SCAN_ANNOTATION_OPERATORS: tuple[str, ...] = (
    "handwritten_overwrite",
)

DOCUMENT_SCAN_OPERATORS: tuple[str, ...] = (
    *DOCUMENT_SCAN_GEOMETRIC_OPERATORS,
    *DOCUMENT_SCAN_PHOTOMETRIC_OPERATORS,
    *DOCUMENT_SCAN_DESTRUCTIVE_OPERATORS,
    *DOCUMENT_SCAN_ANNOTATION_OPERATORS,
    *V1_IMAGE_PERTURBATION_OPERATORS,
)

DOCUMENT_SCAN_PROFILES: dict[str, tuple[tuple[str, dict[str, Any]], ...]] = {
    "clean": (),
    "office_scan": (
        ("rotate_skew", {"max_deg": 2.5, "fill": 248}),
        ("paper_texture", {"strength": 0.06}),
        ("ink_bleed", {"radius": 1, "strength": 0.2}),
        ("gaussian_noise", {"sigma": 4.0}),
        ("real_jpeg", {"quality": 82}),
    ),
    "phone_photo": (
        ("perspective_warp", {"strength": 0.035, "fill": 240}),
        ("rotate_skew", {"max_deg": 3.5, "fill": 240}),
        ("fold_crease", {"axis": "horizontal", "intensity": 0.22}),
        ("shadow_gradient", {"strength": 0.30}),
        ("paper_texture", {"strength": 0.08}),
        ("gaussian_noise", {"sigma": 7.0}),
        ("real_jpeg", {"quality": 65}),
    ),
    "fax": (
        ("rotate_skew", {"max_deg": 2.0, "fill": 255}),
        ("resolution_drop", {"scale": 0.65}),
        ("ink_bleed", {"radius": 1, "strength": 0.45}),
        ("brightness_contrast", {"brightness": 0.0, "contrast": 1.35}),
        ("salt_pepper", {"amount": 0.008}),
    ),
    "thermal_faded": (
        ("rotate_skew", {"max_deg": 2.0, "fill": 245}),
        ("paper_texture", {"strength": 0.10}),
        ("brightness_contrast", {"brightness": 28.0, "contrast": 0.62}),
        ("shadow_gradient", {"strength": 0.18}),
        ("gaussian_noise", {"sigma": 6.0}),
        ("real_jpeg", {"quality": 75}),
    ),
}

DOCUMENT_SCAN_PROFILE_ALIASES: dict[str, str] = {
    "fax_degraded": "fax",
    "desk_photo": "phone_desk_photo",
    "curl": "phone_desk_photo",
    "paper_curl": "phone_desk_photo",
    "glare": "phone_flash_photo",
    "flash_glare": "phone_flash_photo",
    "flash_photo": "phone_flash_photo",
}


def resolve_document_scan_profile(profile: str) -> str:
    """Normalize a scan/photo profile name, resolving documented aliases to canonical keys."""
    cleaned = str(profile or "").strip().lower().replace("-", "_")
    return DOCUMENT_SCAN_PROFILE_ALIASES.get(cleaned, cleaned)


@dataclass(frozen=True)
class DocumentPerturbResult:
    """Structured result of ``apply_document_scan_perturbations``."""

    raster: np.ndarray
    homography: np.ndarray
    boxes: list[list[float]]
    operators_applied: list[dict[str, Any]]
    unreadable_rect_indices: list[int]
    seed: int
    destroyed_bboxes: list[list[float]] = field(default_factory=list)
    occlusion_fractions: dict[int, float] = field(default_factory=dict)
    handwritten_overwrites: dict[int, dict[str, Any]] = field(default_factory=dict)
    damage_records: list[dict[str, Any]] = field(default_factory=list)
    annotations: list[dict[str, Any]] = field(default_factory=list)


def _require_homography(homography: Any, *, where: str) -> np.ndarray:
    """Validate and return a finite ``(3, 3)`` float64 homography matrix."""

    mat = np.asarray(homography, dtype=np.float64)
    if mat.shape != (3, 3):
        raise ImagePerturbationError(
            f"{where} needs a (3, 3) homography matrix; got shape={mat.shape}"
        )
    if not np.all(np.isfinite(mat)):
        raise ImagePerturbationError(f"{where} homography contains non-finite entries")
    return mat


def apply_homography_point(x: float, y: float, H: np.ndarray) -> tuple[float, float]:
    """Map a 2-D point ``(x, y)`` through a ``3x3`` projective homography ``H``."""

    mat = _require_homography(H, where="apply_homography_point")
    fx = float(x)
    fy = float(y)
    denom = mat[2, 0] * fx + mat[2, 1] * fy + mat[2, 2]
    if abs(denom) < 1e-12:
        raise ImagePerturbationError(
            "apply_homography_point encountered a degenerate denominator near zero"
        )
    out_x = (mat[0, 0] * fx + mat[0, 1] * fy + mat[0, 2]) / denom
    out_y = (mat[1, 0] * fx + mat[1, 1] * fy + mat[1, 2]) / denom
    return (float(out_x), float(out_y))


def transform_boxes_homography(
    boxes: Sequence[Sequence[float]],
    homography: np.ndarray,
    *,
    image_size: tuple[int, int] | None = None,
) -> list[list[float]]:
    """Transform axis-aligned boxes ``[x0, y0, x1, y1]`` through ``homography`` by
    projecting all four corners and taking the tight AABB ``[min_x, min_y, max_x, max_y]``.

    When ``image_size=(W, H)`` is supplied, coordinates are clamped to
    ``[0, W] x [0, H]``.
    """

    mat = _require_homography(homography, where="transform_boxes_homography")
    clamp_w: float | None = None
    clamp_h: float | None = None
    if image_size is not None:
        if len(image_size) != 2:
            raise ImagePerturbationError(
                f"transform_boxes_homography needs image_size=(W, H); got {image_size!r}"
            )
        clamp_w = float(image_size[0])
        clamp_h = float(image_size[1])

    transformed: list[list[float]] = []
    for idx, box in enumerate(boxes):
        if len(box) != 4:
            raise ImagePerturbationError(
                f"transform_boxes_homography box[{idx}] must have 4 coordinates; got {len(box)}"
            )
        x0, y0, x1, y1 = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
        corners = (
            apply_homography_point(x0, y0, mat),
            apply_homography_point(x1, y0, mat),
            apply_homography_point(x1, y1, mat),
            apply_homography_point(x0, y1, mat),
        )
        xs = [pt[0] for pt in corners]
        ys = [pt[1] for pt in corners]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        if clamp_w is not None and clamp_h is not None:
            min_x = float(np.clip(min_x, 0.0, clamp_w))
            max_x = float(np.clip(max_x, 0.0, clamp_w))
            min_y = float(np.clip(min_y, 0.0, clamp_h))
            max_y = float(np.clip(max_y, 0.0, clamp_h))
        transformed.append([min_x, min_y, max_x, max_y])
    return transformed


def _solve_homography(src_pts: np.ndarray, dst_pts: np.ndarray) -> np.ndarray:
    """Solve the exact 3x3 homography mapping four ``src_pts`` to four ``dst_pts``
    using pure-numpy linear algebra (no cv2/scipy)."""

    a_mat = np.zeros((8, 8), dtype=np.float64)
    b_vec = np.zeros(8, dtype=np.float64)
    for i in range(4):
        x, y = float(src_pts[i, 0]), float(src_pts[i, 1])
        u, v = float(dst_pts[i, 0]), float(dst_pts[i, 1])
        a_mat[2 * i] = [x, y, 1.0, 0.0, 0.0, 0.0, -u * x, -u * y]
        b_vec[2 * i] = u
        a_mat[2 * i + 1] = [0.0, 0.0, 0.0, x, y, 1.0, -v * x, -v * y]
        b_vec[2 * i + 1] = v
    try:
        sol = np.linalg.solve(a_mat, b_vec)
    except np.linalg.LinAlgError as exc:
        raise ImagePerturbationError(f"failed to solve projective homography: {exc}") from exc
    return np.array(
        [
            [sol[0], sol[1], sol[2]],
            [sol[3], sol[4], sol[5]],
            [sol[6], sol[7], 1.0],
        ],
        dtype=np.float64,
    )


def _normalize_fill(fill: int | float | Sequence[int | float], channels: int) -> np.ndarray:
    """Convert a scalar or per-channel fill value to a ``(1, 1, C)`` float64 array."""

    if isinstance(fill, (int, float, np.integer, np.floating)):
        return np.full((1, 1, channels), float(np.clip(fill, 0, 255)), dtype=np.float64)
    fill_seq = [float(np.clip(v, 0, 255)) for v in fill]
    if len(fill_seq) != channels:
        raise ImagePerturbationError(
            f"fill sequence length {len(fill_seq)} does not match channel count {channels}"
        )
    return np.array(fill_seq, dtype=np.float64).reshape(1, 1, channels)


def _warp_homography_bilinear(
    raster: np.ndarray,
    homography: np.ndarray,
    *,
    fill: int | float | Sequence[int | float] = 248,
) -> np.ndarray:
    """Warp ``raster`` (H x W x C uint8) under forward ``homography`` using pure-numpy
    inverse-mapped bilinear interpolation.

    Uses continuous pixel-area coordinates where pixel ``[r, c]`` covers
    ``[c, c + 1] x [r, r + 1]`` with center ``(c + 0.5, r + 0.5)``, matching
    DOM/OCR ``[x0, y0, x1, y1]`` box semantics cleanly without half-pixel drift.
    """

    arr = _require_raster(raster, where="_warp_homography_bilinear")
    mat = _require_homography(homography, where="_warp_homography_bilinear")
    if np.allclose(mat, np.eye(3, dtype=np.float64), atol=1e-12):
        return arr.copy()

    try:
        h_inv = np.linalg.inv(mat)
    except np.linalg.LinAlgError as exc:
        raise ImagePerturbationError(f"homography is singular: {exc}") from exc

    h, w, c = arr.shape
    fill_arr = _normalize_fill(fill, c)
    src = arr.astype(np.float64)

    # Pixel-center grid in continuous coordinates.
    gx = np.arange(w, dtype=np.float64) + 0.5
    gy = np.arange(h, dtype=np.float64) + 0.5
    xx, yy = np.meshgrid(gx, gy)

    denom = h_inv[2, 0] * xx + h_inv[2, 1] * yy + h_inv[2, 2]
    safe_denom = np.where(np.abs(denom) < 1e-12, 1e-12, denom)
    # Convert continuous source coords back to array-index space (subtract 0.5).
    sx = (h_inv[0, 0] * xx + h_inv[0, 1] * yy + h_inv[0, 2]) / safe_denom - 0.5
    sy = (h_inv[1, 0] * xx + h_inv[1, 1] * yy + h_inv[1, 2]) / safe_denom - 0.5

    x0 = np.floor(sx).astype(np.int64)
    y0 = np.floor(sy).astype(np.int64)
    x1 = x0 + 1
    y1 = y0 + 1

    wx = (sx - x0)[..., None]
    wy = (sy - y0)[..., None]

    def _sample(ix: np.ndarray, iy: np.ndarray) -> np.ndarray:
        in_bounds = (ix >= 0) & (ix < w) & (iy >= 0) & (iy < h)
        cx = np.clip(ix, 0, w - 1)
        cy = np.clip(iy, 0, h - 1)
        sampled = src[cy, cx]
        return np.where(in_bounds[..., None], sampled, fill_arr)

    v00 = _sample(x0, y0)
    v10 = _sample(x1, y0)
    v01 = _sample(x0, y1)
    v11 = _sample(x1, y1)

    top = (1.0 - wx) * v00 + wx * v10
    bot = (1.0 - wx) * v01 + wx * v11
    out = (1.0 - wy) * top + wy * bot
    out = np.where((np.abs(denom) < 1e-12)[..., None], fill_arr, out)
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def _upsample_2d_bilinear(grid: np.ndarray, out_h: int, out_w: int) -> np.ndarray:
    """Pure-numpy 2-D bilinear resize of a float64 ``(gh, gw)`` field to ``(out_h, out_w)``."""

    gh, gw = grid.shape
    if gh == out_h and gw == out_w:
        return grid.copy()
    ys = np.linspace(0.0, float(gh - 1), out_h) if out_h > 1 else np.array([0.0])
    xs = np.linspace(0.0, float(gw - 1), out_w) if out_w > 1 else np.array([0.0])
    y0 = np.floor(ys).astype(np.int64)
    x0 = np.floor(xs).astype(np.int64)
    y1 = np.minimum(y0 + 1, gh - 1)
    x1 = np.minimum(x0 + 1, gw - 1)
    wy = (ys - y0)[:, None]
    wx = (xs - x0)[None, :]
    top = (1.0 - wx) * grid[y0[:, None], x0[None, :]] + wx * grid[y0[:, None], x1[None, :]]
    bot = (1.0 - wx) * grid[y1[:, None], x0[None, :]] + wx * grid[y1[:, None], x1[None, :]]
    return (1.0 - wy) * top + wy * bot


# --- Geometric document scan operators --------------------------------------


def rotate_skew(
    raster: np.ndarray,
    *,
    angle_deg: float | None = None,
    degrees: float | None = None,
    angle: float | None = None,
    max_deg: float = 4.0,
    seed: int = 0,
    fill: int | float | Sequence[int | float] = 248,
) -> tuple[np.ndarray, np.ndarray]:
    """Rotate a scanned document around its geometric center ``(W/2, H/2)``.

    Returns ``(warped_raster, homography)`` where ``homography`` maps input pixel
    coordinates ``(x, y, 1)`` to output coordinates ``(x', y', 1)``.
    """

    arr = _require_raster(raster, where="rotate_skew")
    explicit_angle = (
        angle_deg
        if angle_deg is not None
        else (degrees if degrees is not None else angle)
    )
    if explicit_angle is None:
        bound = abs(float(max_deg))
        if bound == 0.0:
            rot_angle = 0.0
        else:
            rng = np.random.default_rng(seed)
            rot_angle = float(rng.uniform(-bound, bound))
    else:
        rot_angle = float(explicit_angle)

    if rot_angle == 0.0:
        return arr.copy(), np.eye(3, dtype=np.float64)

    h, w, _ = arr.shape
    cx = w / 2.0
    cy = h / 2.0
    rad = np.deg2rad(rot_angle)
    cos_a = float(np.cos(rad))
    sin_a = float(np.sin(rad))

    t_to_origin = np.array(
        [[1.0, 0.0, -cx], [0.0, 1.0, -cy], [0.0, 0.0, 1.0]], dtype=np.float64
    )
    rot = np.array(
        [[cos_a, -sin_a, 0.0], [sin_a, cos_a, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64
    )
    t_back = np.array(
        [[1.0, 0.0, cx], [0.0, 1.0, cy], [0.0, 0.0, 1.0]], dtype=np.float64
    )
    homography = t_back @ rot @ t_to_origin
    warped = _warp_homography_bilinear(arr, homography, fill=fill)
    return warped, homography


def perspective_warp(
    raster: np.ndarray,
    *,
    strength: float = 0.03,
    seed: int = 0,
    fill: int | float | Sequence[int | float] = 248,
) -> tuple[np.ndarray, np.ndarray]:
    """Apply a seeded 4-corner projective perspective warp in pure numpy.

    Returns ``(warped_raster, homography)`` where ``homography`` maps input pixel
    coordinates ``(x, y, 1)`` to output coordinates ``(x', y', 1)``.
    """

    arr = _require_raster(raster, where="perspective_warp")
    raw_s = float(strength)
    if not np.isfinite(raw_s) or raw_s < 0.0 or raw_s > 0.15:
        raise ImagePerturbationError(
            f"perspective_warp strength must be in [0.0, 0.15]; got {strength!r}"
        )
    s = raw_s
    if s <= 0.0:
        return arr.copy(), np.eye(3, dtype=np.float64)

    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    src_pts = np.array(
        [[0.0, 0.0], [float(w), 0.0], [float(w), float(h)], [0.0, float(h)]],
        dtype=np.float64,
    )
    dx = rng.uniform(-s, s, size=4) * float(w)
    dy = rng.uniform(-s, s, size=4) * float(h)
    dst_pts = src_pts + np.stack([dx, dy], axis=1)

    homography = _solve_homography(src_pts, dst_pts)
    warped = _warp_homography_bilinear(arr, homography, fill=fill)
    return warped, homography


def fold_crease(
    raster: np.ndarray,
    *,
    axis: str | None = None,
    orientation: str | None = None,
    intensity: float = 0.25,
    seed: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """Simulate a paper fold crease with realistic shadow/highlight shading.

    Returns ``(creased_raster, np.eye(3, dtype=np.float64))`` so box coordinates
    remain exact with zero geometric drift.
    """

    arr = _require_raster(raster, where="fold_crease").astype(np.float64)
    eff_axis = str(axis if axis is not None else (orientation if orientation is not None else "horizontal")).strip().lower()
    if eff_axis not in ("horizontal", "vertical"):
        raise ImagePerturbationError(
            f"fold_crease axis must be 'horizontal' or 'vertical'; got {eff_axis!r}"
        )
    inten = float(np.clip(intensity, 0.0, 1.0))
    eye = np.eye(3, dtype=np.float64)
    if inten <= 0.0:
        return arr.astype(np.uint8), eye

    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    yy, xx = np.meshgrid(
        np.arange(h, dtype=np.float64),
        np.arange(w, dtype=np.float64),
        indexing="ij",
    )

    if eff_axis == "horizontal":
        dim = float(h)
        center = rng.uniform(0.25, 0.75) * float(h)
        slope = rng.uniform(-0.015, 0.015)
        dist = yy - (center + slope * (xx - w / 2.0))
    else:
        dim = float(w)
        center = rng.uniform(0.25, 0.75) * float(w)
        slope = rng.uniform(-0.015, 0.015)
        dist = xx - (center + slope * (yy - h / 2.0))

    sign = 1.0 if rng.random() < 0.5 else -1.0
    sigma_core = max(1.5, 0.008 * dim)
    sigma_wide = max(4.0, 0.03 * dim)

    # Asymmetric shadow trough on one side of the crease, bright ridge on the other.
    shadow = np.exp(-0.5 * ((dist - sign * sigma_core * 0.7) / sigma_core) ** 2)
    highlight = np.exp(-0.5 * ((dist + sign * sigma_core * 0.7) / sigma_core) ** 2)
    ambient = np.exp(-0.5 * (dist / sigma_wide) ** 2)

    gain = 1.0 - inten * (0.65 * shadow + 0.20 * ambient)
    lift = inten * 40.0 * highlight

    out = arr * gain[..., None] + lift[..., None]
    return np.clip(np.rint(out), 0, 255).astype(np.uint8), eye


# --- Photometric document scan operators ------------------------------------


def shadow_gradient(
    raster: np.ndarray,
    *,
    strength: float = 0.28,
    seed: int = 0,
) -> np.ndarray:
    """Apply a seeded directional lighting / phone-shadow falloff across the page."""

    arr = _require_raster(raster, where="shadow_gradient").astype(np.float64)
    s = float(np.clip(strength, 0.0, 0.95))
    if s <= 0.0:
        return arr.astype(np.uint8)

    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    theta = float(rng.uniform(0.0, 2.0 * np.pi))
    power = float(rng.uniform(0.85, 1.5))

    ny = np.linspace(-1.0, 1.0, h) if h > 1 else np.array([0.0])
    nx = np.linspace(-1.0, 1.0, w) if w > 1 else np.array([0.0])
    xx, yy = np.meshgrid(nx, ny)

    proj = xx * np.cos(theta) + yy * np.sin(theta)
    p_min = float(proj.min())
    p_span = float(proj.max()) - p_min
    t = (proj - p_min) / p_span if p_span > 1e-12 else np.zeros_like(proj)

    gain = 1.0 - s * (t ** power)
    out = arr * gain[..., None]
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def paper_texture(
    raster: np.ndarray,
    *,
    strength: float = 0.08,
    seed: int = 0,
) -> np.ndarray:
    """Apply seeded multi-scale paper grain (coarse fiber + medium + fine tooth)."""

    arr = _require_raster(raster, where="paper_texture").astype(np.float64)
    s = float(np.clip(strength, 0.0, 1.0))
    if s <= 0.0:
        return arr.astype(np.uint8)

    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)

    coarse_h = max(2, h // 16)
    coarse_w = max(2, w // 16)
    med_h = max(2, h // 4)
    med_w = max(2, w // 4)

    coarse = _upsample_2d_bilinear(rng.normal(0.0, 1.0, size=(coarse_h, coarse_w)), h, w)
    medium = _upsample_2d_bilinear(rng.normal(0.0, 1.0, size=(med_h, med_w)), h, w)
    fine = rng.normal(0.0, 1.0, size=(h, w))

    grain = 0.50 * coarse + 0.30 * medium + 0.20 * fine
    grain = grain - float(grain.mean())
    std = float(grain.std())
    if std > 1e-9:
        grain = grain / std

    out = arr + (s * 45.0) * grain[..., None]
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def gaussian_noise(
    raster: np.ndarray,
    *,
    sigma: float = 8.0,
    seed: int = 0,
) -> np.ndarray:
    """Add seeded zero-mean Gaussian sensor noise (``sigma`` in uint8 intensity units)."""

    arr = _require_raster(raster, where="gaussian_noise").astype(np.float64)
    sig = float(sigma)
    if sig <= 0.0:
        return arr.astype(np.uint8)

    rng = np.random.default_rng(seed)
    noise = rng.normal(0.0, sig, size=arr.shape)
    return np.clip(np.rint(arr + noise), 0, 255).astype(np.uint8)


def salt_pepper(
    raster: np.ndarray,
    *,
    amount: float = 0.005,
    seed: int = 0,
) -> np.ndarray:
    """Add seeded impulse salt-and-pepper scanner/fax speckle noise."""

    arr = _require_raster(raster, where="salt_pepper").copy()
    amt = float(np.clip(amount, 0.0, 1.0))
    if amt <= 0.0:
        return arr

    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    draws = rng.random((h, w))
    salt_mask = draws < (amt * 0.5)
    pepper_mask = (draws >= (amt * 0.5)) & (draws < amt)
    arr[salt_mask] = 255
    arr[pepper_mask] = 0
    return arr


def ink_bleed(
    raster: np.ndarray,
    *,
    radius: int = 1,
    strength: float = 0.35,
    seed: int = 0,
) -> np.ndarray:
    """Separable morphological min-filter simulating dark ink spread on paper.

    Deterministic (no rng draw); ``seed`` is accepted for a uniform operator
    signature.
    """

    arr = _require_raster(raster, where="ink_bleed").astype(np.float64)
    rad = max(int(radius), 0)
    s = float(np.clip(strength, 0.0, 1.0))
    if rad == 0 or s <= 0.0:
        return arr.astype(np.uint8)

    width = 2 * rad + 1

    def _min_axis(data: np.ndarray, axis: int) -> np.ndarray:
        padded = np.pad(
            data,
            [(rad, rad) if a == axis else (0, 0) for a in range(data.ndim)],
            mode="edge",
        )
        acc = data.copy()
        for offset in range(width):
            sl = [slice(None)] * data.ndim
            sl[axis] = slice(offset, offset + data.shape[axis])
            acc = np.minimum(acc, padded[tuple(sl)])
        return acc

    spread = _min_axis(_min_axis(arr, 0), 1)
    out = (1.0 - s) * arr + s * spread
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def brightness_contrast(
    raster: np.ndarray,
    *,
    brightness: float = 0.0,
    contrast: float = 1.0,
    seed: int = 0,
) -> np.ndarray:
    """Adjust brightness (additive uint8 units) and contrast (gain around 128.0).

    Deterministic (no rng draw); ``seed`` is accepted for a uniform operator
    signature.
    """

    arr = _require_raster(raster, where="brightness_contrast").astype(np.float64)
    b = float(brightness)
    c = float(contrast)
    if b == 0.0 and c == 1.0:
        return arr.astype(np.uint8)
    out = (arr - 128.0) * c + 128.0 + b
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def real_jpeg(
    raster: np.ndarray,
    *,
    quality: int = 65,
    seed: int = 0,
) -> np.ndarray:
    """Encode and decode via Pillow's real libjpeg path when Pillow is installed,
    falling back gracefully to pure-numpy ``jpeg_compress`` otherwise.

    Loaded dynamically via stdlib ``importlib`` so the module retains its
    zero-required-CV-dependency import contract.
    """

    arr = _require_raster(raster, where="real_jpeg")
    q = int(np.clip(quality, 1, 100))
    try:
        pil_image = importlib.import_module("PIL.Image")
    except ImportError:
        return jpeg_compress(arr, quality=q, seed=seed)

    channels = arr.shape[2]
    buf = io.BytesIO()
    if channels == 3:
        pil_image.fromarray(arr, mode="RGB").save(buf, format="JPEG", quality=q)
        buf.seek(0)
        with pil_image.open(buf) as decoded:
            return np.asarray(decoded.convert("RGB"), dtype=np.uint8).copy()
    if channels == 1:
        pil_image.fromarray(arr[:, :, 0], mode="L").save(buf, format="JPEG", quality=q)
        buf.seek(0)
        with pil_image.open(buf) as decoded:
            return np.asarray(decoded.convert("L"), dtype=np.uint8)[:, :, None].copy()
    if channels == 4:
        pil_image.fromarray(arr[:, :, :3], mode="RGB").save(buf, format="JPEG", quality=q)
        buf.seek(0)
        with pil_image.open(buf) as decoded:
            rgb = np.asarray(decoded.convert("RGB"), dtype=np.uint8)
        return np.concatenate([rgb, arr[:, :, 3:4]], axis=2).copy()
    return jpeg_compress(arr, quality=q, seed=seed)


# --- Wave 1: Composable edge-case document mutation operators ---------------

_TORN_CORNERS: tuple[str, ...] = (
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
)

# Minimal 5x7 uppercase bitmap font (pure-numpy fallback when Pillow is absent).
_BITMAP_5X7: dict[str, tuple[str, ...]] = {
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "C": ("01110", "10001", "10000", "10000", "10000", "10001", "01110"),
    "D": ("11100", "10010", "10001", "10001", "10001", "10010", "11100"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "G": ("01110", "10001", "10000", "10111", "10001", "10001", "01110"),
    "H": ("10001", "10001", "10001", "11111", "10001", "10001", "10001"),
    "I": ("01110", "00100", "00100", "00100", "00100", "00100", "01110"),
    "J": ("00111", "00010", "00010", "00010", "10010", "10010", "01100"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "L": ("10000", "10000", "10000", "10000", "10000", "10000", "11111"),
    "M": ("10001", "11011", "10101", "10101", "10001", "10001", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "Q": ("01110", "10001", "10001", "10001", "10101", "10010", "01101"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "T": ("11111", "00100", "00100", "00100", "00100", "00100", "00100"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "V": ("10001", "10001", "10001", "10001", "10001", "01010", "00100"),
    "W": ("10001", "10001", "10001", "10101", "10101", "11011", "10001"),
    "X": ("10001", "10001", "01010", "00100", "01010", "10001", "10001"),
    "Y": ("10001", "10001", "01010", "00100", "00100", "00100", "00100"),
    "Z": ("11111", "00001", "00010", "00100", "01000", "10000", "11111"),
    "0": ("01110", "10011", "10101", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00110", "01000", "10000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("01110", "10000", "11110", "10001", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00001", "01110"),
    ".": ("00000", "00000", "00000", "00000", "00000", "01100", "01100"),
    ",": ("00000", "00000", "00000", "00000", "00100", "00100", "01000"),
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    "/": ("00001", "00010", "00010", "00100", "01000", "01000", "10000"),
    ":": ("00000", "00100", "00100", "00000", "00100", "00100", "00000"),
    "$": ("00100", "01111", "10100", "01110", "00101", "11110", "00100"),
    " ": ("00000", "00000", "00000", "00000", "00000", "00000", "00000"),
}


def _parse_hex_rgb(color: str | Sequence[int | float]) -> tuple[int, int, int]:
    """Parse ``'#rrggbb'``, ``'#rgb'``, or an RGB 3-sequence into ``(r, g, b)`` ints."""
    if isinstance(color, str):
        s = color.strip().lstrip("#")
        if len(s) == 3:
            s = "".join(ch * 2 for ch in s)
        if len(s) != 6:
            raise ImagePerturbationError(f"invalid hex color {color!r}")
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError as exc:
            raise ImagePerturbationError(f"invalid hex color {color!r}") from exc
    if isinstance(color, Sequence) and len(color) >= 3:
        return (
            int(np.clip(color[0], 0, 255)),
            int(np.clip(color[1], 0, 255)),
            int(np.clip(color[2], 0, 255)),
        )
    raise ImagePerturbationError(f"invalid RGB color {color!r}")


def _render_bitmap_text_mask(text: str, *, scale: int = 2) -> np.ndarray:
    """Render ASCII text into a boolean ``(H, W)`` glyph mask using pure numpy."""
    cleaned = (str(text or "").upper()) or "X"
    sc = max(1, int(scale))
    char_w = 5
    gap = 1
    char_h = 7
    total_w = len(cleaned) * (char_w + gap) - gap
    grid = np.zeros((char_h, max(1, total_w)), dtype=bool)
    for idx, ch in enumerate(cleaned):
        glyph = _BITMAP_5X7.get(ch, _BITMAP_5X7[" "])
        col0 = idx * (char_w + gap)
        for r, row_str in enumerate(glyph):
            for c, bit in enumerate(row_str):
                if bit == "1":
                    grid[r, col0 + c] = True
    if sc > 1:
        grid = np.repeat(np.repeat(grid, sc, axis=0), sc, axis=1)
    return grid


def _rotate_mask_bilinear(mask: np.ndarray, angle_deg: float) -> np.ndarray:
    """Rotate a float64 2D alpha mask around its center with pure-numpy bilinear sampling."""
    if abs(angle_deg) < 1e-6:
        return mask.copy()
    h, w = mask.shape
    rad = np.deg2rad(float(angle_deg))
    cos_a = float(np.cos(rad))
    sin_a = float(np.sin(rad))
    out_w = max(1, int(np.ceil(abs(w * cos_a) + abs(h * sin_a))))
    out_h = max(1, int(np.ceil(abs(h * cos_a) + abs(w * sin_a))))
    cx_in, cy_in = (w - 1) / 2.0, (h - 1) / 2.0
    cx_out, cy_out = (out_w - 1) / 2.0, (out_h - 1) / 2.0

    yy, xx = np.meshgrid(
        np.arange(out_h, dtype=np.float64) - cy_out,
        np.arange(out_w, dtype=np.float64) - cx_out,
        indexing="ij",
    )
    sx = cos_a * xx + sin_a * yy + cx_in
    sy = -sin_a * xx + cos_a * yy + cy_in

    x0 = np.floor(sx).astype(np.int64)
    y0 = np.floor(sy).astype(np.int64)
    wx = sx - x0
    wy = sy - y0

    def _samp(ix: np.ndarray, iy: np.ndarray) -> np.ndarray:
        ok = (ix >= 0) & (ix < w) & (iy >= 0) & (iy < h)
        return np.where(ok, mask[np.clip(iy, 0, h - 1), np.clip(ix, 0, w - 1)], 0.0)

    top = (1.0 - wx) * _samp(x0, y0) + wx * _samp(x0 + 1, y0)
    bot = (1.0 - wx) * _samp(x0, y0 + 1) + wx * _samp(x0 + 1, y0 + 1)
    return np.clip((1.0 - wy) * top + wy * bot, 0.0, 1.0)


def _blend_rgba_overlay(
    dst_rgb: np.ndarray,
    alpha_mask: np.ndarray,
    color_rgb: tuple[int, int, int],
    *,
    top: int,
    left: int,
) -> np.ndarray:
    """Alpha-composite a float64 ``[0, 1]`` mask colored with ``color_rgb`` onto ``dst_rgb``."""
    out = dst_rgb.astype(np.float64, copy=True)
    h, w, c = out.shape
    mh, mw = alpha_mask.shape

    y0 = max(0, int(top))
    x0 = max(0, int(left))
    y1 = min(h, int(top) + mh)
    x1 = min(w, int(left) + mw)
    if y1 <= y0 or x1 <= x0:
        return dst_rgb.copy()

    my0 = y0 - int(top)
    mx0 = x0 - int(left)
    my1 = my0 + (y1 - y0)
    mx1 = mx0 + (x1 - x0)

    a = np.clip(alpha_mask[my0:my1, mx0:mx1], 0.0, 1.0)[..., None]
    col = np.array(color_rgb[:c], dtype=np.float64).reshape(1, 1, min(c, 3))
    if c == 1:
        col = np.array([0.299 * color_rgb[0] + 0.587 * color_rgb[1] + 0.114 * color_rgb[2]]).reshape(1, 1, 1)
    elif c == 4:
        col = np.array([*color_rgb, 255.0], dtype=np.float64).reshape(1, 1, 4)

    out[y0:y1, x0:x1, :] = (1.0 - a) * out[y0:y1, x0:x1, :] + a * col
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def _font_covers_text(font_path: str, text: str) -> bool:
    """Return True if ``font_path`` has cmap coverage for every non-space char in ``text``."""
    needed = {ord(ch) for ch in text if not ch.isspace()}
    if not needed:
        return True
    try:
        ttlib = importlib.import_module("fontTools.ttLib")
        tt = ttlib.TTFont(font_path, fontNumber=0)
        try:
            cmap = tt.getBestCmap() or {}
            return needed.issubset(cmap.keys())
        finally:
            tt.close()
    except Exception:
        return True


def _load_pil_font(size: int, *, text: str | None = None) -> Any:
    """Dynamically load a clean Pillow TrueType font covering ``text`` if available."""
    pil_font = importlib.import_module("PIL.ImageFont")
    candidates = (
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/opentype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/System/Library/Fonts/Kohinoor.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Geneva.ttf",
    )
    fallback = None
    for path in candidates:
        try:
            loaded = pil_font.truetype(path, max(10, int(size)))
        except OSError:
            continue
        if fallback is None:
            fallback = loaded
        if not text or _font_covers_text(path, text):
            return loaded
    return fallback if fallback is not None else pil_font.load_default()


def _mask_to_strip_bboxes(mask: np.ndarray, *, n_strips: int = 16) -> list[list[float]]:
    """Decompose a boolean 2D region mask into non-overlapping horizontal strip AABBs.

    Using horizontal strips makes downstream exact area-overlap checks with GT boxes
    accurate for diagonal tears (avoiding 2x false-positive AABB inflation).
    """
    h, w = mask.shape
    ys = np.where(mask.any(axis=1))[0]
    if ys.size == 0:
        return []
    y_min = int(ys[0])
    y_max = int(ys[-1]) + 1
    span = max(1, y_max - y_min)
    step = max(1, int(np.ceil(span / float(max(1, n_strips)))))
    bboxes: list[list[float]] = []
    for y0 in range(y_min, y_max, step):
        y1 = min(y_max, y0 + step)
        sub = mask[y0:y1, :]
        xs = np.where(sub.any(axis=0))[0]
        if xs.size == 0:
            continue
        x0 = float(int(xs[0]))
        x1 = float(min(w, int(xs[-1]) + 1))
        if x1 > x0 and y1 > y0:
            bboxes.append([x0, float(y0), x1, float(y1)])
    return bboxes


_BUNDLED_OFL_HANDWRITING_FONTS: tuple[str, ...] = (
    "Caveat-Regular.ttf",
    "Kalam-Regular.ttf",
    "PatrickHand-Regular.ttf",
    "IndieFlower-Regular.ttf",
)


def _bundled_handwriting_font_paths() -> list[Path]:
    """Return existing OFL-1.1 handwriting TTF files from hosted or local synth font dirs."""
    candidate_dirs: list[Path] = []
    env_dir = os.environ.get("ALK_SYNTH_FONTS_DIR", "").strip()
    if env_dir:
        candidate_dirs.append(Path(env_dir))
    candidate_dirs.append(Path("/opt/synth-fonts"))
    candidate_dirs.append(Path(__file__).resolve().parent / "synth" / "_assets" / "fonts")
    found: list[Path] = []
    seen_names: set[str] = set()
    for fonts_dir in candidate_dirs:
        if not fonts_dir.is_dir():
            continue
        for name in _BUNDLED_OFL_HANDWRITING_FONTS:
            if name in seen_names:
                continue
            cand = fonts_dir / name
            if cand.is_file():
                found.append(cand)
                seen_names.add(name)
    return found


def _load_handwriting_pil_font(
    size: int,
    *,
    seed: int = 0,
    text: str | None = None,
) -> tuple[Any, str | None]:
    """Load a bundled OFL-1.1 handwriting TTF covering ``text`` deterministically under ``seed``."""
    pil_font = importlib.import_module("PIL.ImageFont")
    eff_size = max(12, int(size))
    paths = _bundled_handwriting_font_paths()
    if paths:
        # Filter to fonts covering every non-space char in text (e.g. ₹ -> Kalam-Regular.ttf).
        covering = [p for p in paths if not text or _font_covers_text(str(p), text)]
        pool = covering if covering else paths
        chosen = pool[int(abs(seed)) % len(pool)]
        try:
            return pil_font.truetype(str(chosen), eff_size), chosen.name
        except OSError:
            pass
    return _load_pil_font(eff_size, text=text), None


def _box_iou_xyxy(a: Sequence[float], b: Sequence[float]) -> float:
    ax0, ay0 = min(float(a[0]), float(a[2])), min(float(a[1]), float(a[3]))
    ax1, ay1 = max(float(a[0]), float(a[2])), max(float(a[1]), float(a[3]))
    bx0, by0 = min(float(b[0]), float(b[2])), min(float(b[1]), float(b[3]))
    bx1, by1 = max(float(b[0]), float(b[2])), max(float(b[1]), float(b[3]))
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return 0.0
    union = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0) + max(0.0, bx1 - bx0) * max(0.0, by1 - by0) - inter
    return float(inter / union) if union > 0.0 else 0.0


def _union_bbox(rects: Sequence[Sequence[float]]) -> list[float] | None:
    if not rects:
        return None
    x0 = min(min(float(r[0]), float(r[2])) for r in rects)
    y0 = min(min(float(r[1]), float(r[3])) for r in rects)
    x1 = max(max(float(r[0]), float(r[2])) for r in rects)
    y1 = max(max(float(r[1]), float(r[3])) for r in rects)
    return [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]


def _nearest_corner_for_bbox(target_bbox: Sequence[float], width: int, height: int) -> str:
    cx = 0.5 * (float(target_bbox[0]) + float(target_bbox[2]))
    cy = 0.5 * (float(target_bbox[1]) + float(target_bbox[3]))
    corners = (
        ("top_left", 0.0, 0.0),
        ("top_right", float(width - 1), 0.0),
        ("bottom_left", 0.0, float(height - 1)),
        ("bottom_right", float(width - 1), float(height - 1)),
    )
    return min(corners, key=lambda item: (cx - item[1]) ** 2 + (cy - item[2]) ** 2)[0]


def torn_corner(
    raster: np.ndarray,
    *,
    corner: str | None = None,
    target_bbox: Sequence[float] | None = None,
    severity: float | None = None,
    fraction: float | None = None,
    size: float | None = None,
    ratio: float | None = None,
    seed: int = 0,
    background: Sequence[int] = (212, 208, 202),
) -> tuple[np.ndarray, list[list[float]]]:
    """Tear a jagged triangular corner off a document with paper-fiber edge and void background.

    When ``target_bbox`` is supplied, selects the nearest canvas corner (unless ``corner`` is
    explicitly given) and sizes the tear so its jagged hypotenuse crosses the target centroid,
    guaranteeing non-zero IoU and destructive overlap with the targeted field.
    Accepts ``severity`` (and natural aliases ``fraction``, ``size``, ``ratio``) in ``[0.0, 0.95]``.
    Returns ``(mutated_raster, destroyed_bboxes)`` where ``destroyed_bboxes`` is a list of
    non-overlapping ``[x0, y0, x1, y1]`` strips covering the exact destroyed tear region.
    """
    arr = _require_raster(raster, where="torn_corner").copy()
    h, w, c = arr.shape

    if corner is None or str(corner).strip().lower() in ("", "auto"):
        if target_bbox is not None and len(target_bbox) == 4:
            norm_corner = _nearest_corner_for_bbox(target_bbox, w, h)
        else:
            norm_corner = "bottom_right"
    else:
        norm_corner = str(corner).strip().lower()
    if norm_corner not in _TORN_CORNERS:
        raise ImagePerturbationError(
            f"torn_corner corner must be one of {_TORN_CORNERS}; got {corner!r}"
        )

    raw_sev = next(
        (v for v in (severity, fraction, size, ratio) if v is not None),
        None,
    )
    rng = np.random.default_rng(seed)

    max_leg_x = max(4.0, 0.40 * float(w))
    max_leg_y = max(4.0, 0.40 * float(h))

    if target_bbox is not None and len(target_bbox) == 4:
        bx0 = min(float(target_bbox[0]), float(target_bbox[2]))
        by0 = min(float(target_bbox[1]), float(target_bbox[3]))
        bx1 = max(float(target_bbox[0]), float(target_bbox[2]))
        by1 = max(float(target_bbox[1]), float(target_bbox[3]))
        cx = 0.5 * (bx0 + bx1)
        cy = 0.5 * (by0 + by1)
        bw = max(4.0, bx1 - bx0)
        bh = max(4.0, by1 - by0)
        if norm_corner == "bottom_right":
            dx = max(1.0, float(w - 1) - cx)
            dy = max(1.0, float(h - 1) - cy)
        elif norm_corner == "bottom_left":
            dx = max(1.0, cx)
            dy = max(1.0, float(h - 1) - cy)
        elif norm_corner == "top_right":
            dx = max(1.0, float(w - 1) - cx)
            dy = max(1.0, cy)
        else:  # top_left
            dx = max(1.0, cx)
            dy = max(1.0, cy)
        # Size triangle legs so hypotenuse crosses cleanly past centroid while staying a real
        # corner tear (capped strictly to <=40% of page width and <=40% of page height).
        min_leg_x = max(24.0, (dx + 0.35 * bw) * 2.35)
        min_leg_y = max(24.0, (dy + 0.35 * bh) * 2.35)
        jitter = float(rng.uniform(0.96, 1.06))
        if raw_sev is not None:
            sev = float(np.clip(raw_sev, 0.0, 0.40))
            if sev <= 0.0:
                return arr, []
            leg_x = min(max_leg_x, max(min_leg_x, sev * float(w) * jitter))
            leg_y = min(max_leg_y, max(min_leg_y, sev * float(h) * jitter))
        else:
            leg_x = min(max_leg_x, min_leg_x * jitter)
            leg_y = min(max_leg_y, min_leg_y * jitter)
    else:
        sev = float(np.clip(0.3 if raw_sev is None else raw_sev, 0.0, 0.40))
        if sev <= 0.0:
            return arr, []
        leg_x = min(max_leg_x, max(4.0, sev * float(w) * float(rng.uniform(0.92, 1.08))))
        leg_y = min(max_leg_y, max(4.0, sev * float(h) * float(rng.uniform(0.92, 1.08))))

    yy, xx = np.meshgrid(
        np.arange(h, dtype=np.float64),
        np.arange(w, dtype=np.float64),
        indexing="ij",
    )
    # Distance from the chosen corner normalized so u + v < 1 is the torn triangle.
    if norm_corner == "bottom_right":
        u = (float(w - 1) - xx) / leg_x
        v = (float(h - 1) - yy) / leg_y
    elif norm_corner == "bottom_left":
        u = xx / leg_x
        v = (float(h - 1) - yy) / leg_y
    elif norm_corner == "top_right":
        u = (float(w - 1) - xx) / leg_x
        v = yy / leg_y
    else:  # top_left
        u = xx / leg_x
        v = yy / leg_y

    # Seeded multi-harmonic jagged tear line parameterized along (u - v).
    t_param = np.clip(0.5 * (u - v + 1.0), 0.0, 1.0)
    jagged = np.zeros_like(t_param)
    for freq, amp in ((5.0, 0.045), (13.0, 0.025), (29.0, 0.014), (61.0, 0.008)):
        phase = float(rng.uniform(0.0, 2.0 * np.pi))
        jagged += amp * np.sin(2.0 * np.pi * freq * t_param + phase)
    # Signed normalized distance from the tear edge (< 0 is torn off), bounded strictly to
    # the <=40% corner quadrant so jagged harmonics never tear off >40% of page width/height.
    signed_dist = (u + v) - (1.0 + jagged)
    torn_mask = (signed_dist < 0.0) & (u <= 1.0) & (v <= 1.0)

    bg_rgb = _parse_hex_rgb(background)
    bg_noise = rng.normal(0.0, 3.5, size=(h, w, 1))
    bg_fill = np.empty((h, w, c), dtype=np.float64)
    for ch in range(c):
        bg_val = float(bg_rgb[ch]) if ch < 3 else 255.0
        bg_fill[:, :, ch] = bg_val
    bg_fill = np.clip(bg_fill + bg_noise, 0.0, 255.0)

    out = arr.astype(np.float64)
    # Subtle drop shadow just inside the void along the torn edge.
    edge_px = max(2.0, 0.006 * float(min(h, w)))
    px_scale = 0.5 * (leg_x + leg_y)
    dist_px = signed_dist * px_scale

    void_shadow = (dist_px < 0.0) & (dist_px > -(edge_px * 2.5))
    shadow_factor = np.clip(1.0 + dist_px / (edge_px * 2.5), 0.0, 1.0)
    bg_with_shadow = np.where(
        void_shadow[..., None],
        bg_fill * (1.0 - 0.18 * shadow_factor[..., None]),
        bg_fill,
    )
    out = np.where(torn_mask[..., None], bg_with_shadow, out)

    # White paper-fiber torn edge fringe just on the surviving side of the tear.
    fiber_band = (dist_px >= 0.0) & (dist_px <= edge_px * 1.6)
    fiber_strength = np.clip(1.0 - dist_px / (edge_px * 1.6), 0.0, 1.0)
    fiber_tex = 0.65 + 0.35 * rng.random((h, w))
    fiber_alpha = np.where(fiber_band, fiber_strength * fiber_tex * 0.85, 0.0)[..., None]
    out = (1.0 - fiber_alpha) * out + fiber_alpha * 250.0

    destroyed = _mask_to_strip_bboxes(torn_mask, n_strips=16)
    return np.clip(np.rint(out), 0, 255).astype(np.uint8), destroyed


def diagonal_stamp(
    raster: np.ndarray,
    *,
    text: str | None = None,
    label: str | None = None,
    stamp_text: str | None = None,
    color: str | Sequence[int | float] = "#cc0000",
    opacity: float = 0.7,
    rotation_deg: float | None = None,
    angle: float | None = None,
    angle_deg: float | None = None,
    degrees: float | None = None,
    target_bbox: Sequence[float] | None = None,
    return_info: bool = False,
    seed: int = 0,
) -> Any:
    """Render a crisp bordered ink stamp overlay rotated across a document.

    Honors any clean custom stamp string passed in ``text`` / ``label`` / ``stamp_text``
    (e.g. ``VERIFIED``, ``APPROVED``, ``PAID``, ``DUPLICATE``, ``VOID``, ``CANCELLED``,
    ``COPY``, ``URGENT``, ``CONFIDENTIAL``). When ``target_bbox`` is supplied, positions the
    stamp overlapping the target box with a 30–70% target overlap ratio. When
    ``return_info=True``, returns ``(mutated_raster, {"text": label, "bbox": [...], "role": "annotation"})``.
    """
    arr = _require_raster(raster, where="diagonal_stamp")
    op = float(np.clip(opacity, 0.0, 1.0))
    raw_label = next(
        (v for v in (text, label, stamp_text) if v is not None and str(v).strip()),
        None,
    )
    resolved_label = str(raw_label).strip().upper() if raw_label is not None else "CANCELLED"
    if op <= 0.0:
        out_noop = arr.copy()
        if return_info:
            return out_noop, {"text": resolved_label, "bbox": [0.0, 0.0, 0.0, 0.0], "role": "annotation"}
        return out_noop

    eff_rot = float(
        next(
            (v for v in (rotation_deg, angle, angle_deg, degrees) if v is not None),
            -25.0,
        )
    )
    rgb = _parse_hex_rgb(color)
    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)

    stamp_alpha: np.ndarray | None = None
    try:
        pil_image = importlib.import_module("PIL.Image")
        pil_draw = importlib.import_module("PIL.ImageDraw")
        font_size = max(16, int(round(min(w, h) * 0.085)))
        font = _load_pil_font(font_size)
        probe = pil_image.new("L", (1, 1), 0)
        pdraw = pil_draw.Draw(probe)
        tb = pdraw.textbbox((0, 0), resolved_label, font=font)
        tw = max(1, tb[2] - tb[0])
        th = max(1, tb[3] - tb[1])
        pad_x = max(12, int(round(font_size * 0.45)))
        pad_y = max(8, int(round(font_size * 0.32)))
        bw = max(2, int(round(font_size * 0.09)))
        sw = tw + 2 * pad_x + 2 * bw
        sh = th + 2 * pad_y + 2 * bw
        canvas = pil_image.new("L", (sw, sh), 0)
        draw = pil_draw.Draw(canvas)
        draw.rectangle([0, 0, sw - 1, sh - 1], outline=255, width=bw)
        inset = bw + max(2, bw // 2)
        if sw > 2 * inset + 2 and sh > 2 * inset + 2:
            draw.rectangle([inset, inset, sw - 1 - inset, sh - 1 - inset], outline=220, width=max(1, bw // 2))
        draw.text((pad_x + bw - tb[0], pad_y + bw - tb[1]), resolved_label, fill=255, font=font)
        rotated = canvas.rotate(
            -eff_rot,
            resample=pil_image.Resampling.BILINEAR,
            expand=True,
        )
        stamp_alpha = np.asarray(rotated, dtype=np.float64) / 255.0
    except ImportError:
        scale = max(1, int(round(min(w, h) / 140.0)))
        txt_mask = _render_bitmap_text_mask(resolved_label, scale=scale)
        th, tw = txt_mask.shape
        pad = max(3, scale * 3)
        bw = max(1, scale)
        box = np.zeros((th + 2 * pad, tw + 2 * pad), dtype=np.float64)
        box[:bw, :] = 1.0
        box[-bw:, :] = 1.0
        box[:, :bw] = 1.0
        box[:, -bw:] = 1.0
        box[pad : pad + th, pad : pad + tw] = np.where(txt_mask, 1.0, box[pad : pad + th, pad : pad + tw])
        stamp_alpha = _rotate_mask_bilinear(box, eff_rot)

    # Subtle seeded rubber-stamp ink texture / micro-speckle distress.
    mh, mw = stamp_alpha.shape
    ink_grain = np.clip(0.86 + 0.18 * rng.random((mh, mw)), 0.0, 1.0)
    mask = stamp_alpha * ink_grain * op

    if target_bbox is not None and len(target_bbox) == 4:
        bx0 = min(float(target_bbox[0]), float(target_bbox[2]))
        by0 = min(float(target_bbox[1]), float(target_bbox[3]))
        bx1 = max(float(target_bbox[0]), float(target_bbox[2]))
        by1 = max(float(target_bbox[1]), float(target_bbox[3]))
        bw = max(2.0, bx1 - bx0)
        bh = max(2.0, by1 - by0)
        # Position stamp so its bounding box overlaps 30–70% of target_bbox along one axis
        # (or covers the center cleanly when target is very small).
        target_cov = float(rng.uniform(0.35, 0.65))
        side_x = -1.0 if rng.random() < 0.5 else 1.0
        # Place stamp edge to cover target_cov of target width while vertically centering on target.
        if side_x > 0:
            left_f = bx1 - target_cov * bw
        else:
            left_f = bx0 + target_cov * bw - float(mw)
        top_f = 0.5 * (by0 + by1) - 0.5 * float(mh) + float(rng.uniform(-0.18, 0.18)) * bh
        left = int(round(np.clip(left_f, -mw // 4, max(0, w - mw // 2))))
        top = int(round(np.clip(top_f, -mh // 4, max(0, h - mh // 2))))
        # Guarantee positive overlap even if target sits right at canvas edge.
        cand_box = [float(max(0, left)), float(max(0, top)), float(min(w, left + mw)), float(min(h, top + mh))]
        if _box_iou_xyxy(cand_box, [bx0, by0, bx1, by1]) <= 0.0:
            left = int(round(np.clip(0.5 * (bx0 + bx1) - 0.5 * mw, 0, max(0, w - mw))))
            top = int(round(np.clip(0.5 * (by0 + by1) - 0.5 * mh, 0, max(0, h - mh))))
    else:
        # Center stamp with small seeded jitter near document middle.
        jitter_x = int(round(rng.uniform(-0.08, 0.08) * w))
        jitter_y = int(round(rng.uniform(-0.08, 0.08) * h))
        top = (h - mh) // 2 + jitter_y
        left = (w - mw) // 2 + jitter_x

    out = _blend_rgba_overlay(arr, mask, rgb, top=top, left=left)
    stamp_bbox = [
        float(max(0, left)),
        float(max(0, top)),
        float(min(w, left + mw)),
        float(min(h, top + mh)),
    ]
    if return_info:
        return out, {"text": resolved_label, "bbox": stamp_bbox, "role": "annotation"}
    return out


_NAMED_POSITIONS: dict[str, tuple[float, float]] = {
    "center": (0.5, 0.5),
    "middle": (0.5, 0.5),
    "top_left": (0.22, 0.22),
    "top_right": (0.78, 0.22),
    "bottom_left": (0.22, 0.78),
    "bottom_right": (0.78, 0.78),
    "top": (0.5, 0.22),
    "bottom": (0.5, 0.78),
    "left": (0.22, 0.5),
    "right": (0.78, 0.5),
}


def _resolve_normalized_position(
    position: Sequence[float] | Mapping[str, Any] | str,
) -> tuple[float, float]:
    if isinstance(position, str):
        key = position.strip().lower().replace("-", "_").replace(" ", "_")
        if key in _NAMED_POSITIONS:
            return _NAMED_POSITIONS[key]
        raise ImagePerturbationError(
            f"coffee_stain position string must be one of {tuple(_NAMED_POSITIONS)}; got {position!r}"
        )
    if isinstance(position, Mapping):
        px = float(np.clip(float(position.get("x", 0.65)), 0.0, 1.0))
        py = float(np.clip(float(position.get("y", 0.35)), 0.0, 1.0))
        return px, py
    px = float(np.clip(position[0], 0.0, 1.0)) if len(position) >= 1 else 0.65
    py = float(np.clip(position[1], 0.0, 1.0)) if len(position) >= 2 else 0.35
    return px, py


def coffee_stain(
    raster: np.ndarray,
    *,
    position: Sequence[float] | Mapping[str, Any] | str = (0.65, 0.35),
    radius: float = 0.1,
    opacity: float = 0.35,
    seed: int = 0,
) -> np.ndarray:
    """Apply a seeded organic coffee-cup ring stain with edge darkening and subtle splatter."""
    arr = _require_raster(raster, where="coffee_stain")
    op = float(np.clip(opacity, 0.0, 1.0))
    rad_frac = float(np.clip(radius, 0.01, 0.5))
    if op <= 0.0:
        return arr.copy()

    h, w, c = arr.shape
    rng = np.random.default_rng(seed)
    px, py = _resolve_normalized_position(position)
    cx = px * float(w)
    cy = py * float(h)
    base_r = max(4.0, rad_frac * float(min(w, h)))

    yy, xx = np.meshgrid(
        np.arange(h, dtype=np.float64),
        np.arange(w, dtype=np.float64),
        indexing="ij",
    )
    dx = xx - cx
    dy = yy - cy
    dist = np.hypot(dx, dy)
    theta = np.arctan2(dy, dx)

    # Organic contour perturbation via seeded angular harmonics.
    r_mod = np.ones_like(theta)
    for k, amp in ((1, 0.06), (2, 0.05), (3, 0.04), (4, 0.025), (5, 0.018)):
        phase = float(rng.uniform(0.0, 2.0 * np.pi))
        r_mod += amp * np.cos(float(k) * theta + phase)
    eff_r = base_r * r_mod
    norm_r = dist / np.maximum(eff_r, 1.0)

    # Coffee-ring meniscus: darker outer evaporation rim + lighter warm amber interior wash.
    rim_thickness = max(0.06, float(rng.uniform(0.07, 0.13)))
    rim = np.exp(-0.5 * ((norm_r - 0.96) / rim_thickness) ** 2)
    # Slight directional pooling so one side of the ring is darker.
    pool_angle = float(rng.uniform(0.0, 2.0 * np.pi))
    pool = 0.72 + 0.28 * np.cos(theta - pool_angle)
    interior = np.clip(1.0 - norm_r, 0.0, 1.0)
    interior_mask = (norm_r < 0.96).astype(np.float64) * (0.28 + 0.18 * (1.0 - interior))

    stain_density = np.clip((0.88 * rim * pool + interior_mask) * op, 0.0, 0.85)

    # Subtle seeded splatter droplets around the ring.
    n_drops = int(rng.integers(4, 9))
    for _ in range(n_drops):
        ang = float(rng.uniform(0.0, 2.0 * np.pi))
        d_dist = base_r * float(rng.uniform(1.08, 1.55))
        drop_x = cx + d_dist * np.cos(ang)
        drop_y = cy + d_dist * np.sin(ang)
        drop_r = max(1.2, base_r * float(rng.uniform(0.03, 0.075)))
        d2 = (xx - drop_x) ** 2 + (yy - drop_y) ** 2
        drop = np.exp(-0.5 * d2 / (drop_r ** 2)) * (0.55 * op)
        stain_density = np.maximum(stain_density, drop)

    # Multiplicative + warm amber coffee tint (darker on rim, warm brown inside).
    stain_rgb = np.array([112.0, 68.0, 32.0], dtype=np.float64)
    if c == 1:
        tint = np.array([76.0]).reshape(1, 1, 1)
    elif c == 4:
        tint = np.array([112.0, 68.0, 32.0, 255.0]).reshape(1, 1, 4)
    else:
        tint = stain_rgb[:c].reshape(1, 1, c)

    src = arr.astype(np.float64)
    a = stain_density[..., None]
    # Multiply-like translucent tea/coffee darkening blended with tint.
    multiplied = src * (tint / 255.0)
    out = (1.0 - a) * src + a * (0.55 * multiplied + 0.45 * tint)
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def black_redaction(
    raster: np.ndarray,
    target_bbox: Sequence[float] | None = None,
    *,
    seed: int = 0,
    padding: int | None = None,
    pad: int | None = None,
) -> tuple[np.ndarray, list[list[float]]]:
    """Draw a solid black redaction bar over ``target_bbox`` and return destroyed region."""
    arr = _require_raster(raster, where="black_redaction").copy()
    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    eff_pad = max(0, int(padding if padding is not None else (pad if pad is not None else 2)))

    if target_bbox is None:
        bar_w = max(8, int(round(w * float(rng.uniform(0.18, 0.35)))))
        bar_h = max(6, int(round(h * float(rng.uniform(0.04, 0.08)))))
        left = int(rng.integers(0, max(1, w - bar_w + 1)))
        top = int(rng.integers(0, max(1, h - bar_h + 1)))
        x0, y0, x1, y1 = left, top, min(w, left + bar_w), min(h, top + bar_h)
    else:
        if len(target_bbox) != 4:
            raise ImagePerturbationError(
                f"black_redaction target_bbox must have 4 coordinates; got {target_bbox!r}"
            )
        x0 = max(0, int(np.floor(min(float(target_bbox[0]), float(target_bbox[2])))) - eff_pad)
        y0 = max(0, int(np.floor(min(float(target_bbox[1]), float(target_bbox[3])))) - eff_pad)
        x1 = min(w, int(np.ceil(max(float(target_bbox[0]), float(target_bbox[2])))) + eff_pad)
        y1 = min(h, int(np.ceil(max(float(target_bbox[1]), float(target_bbox[3])))) + eff_pad)

    if x1 <= x0 or y1 <= y0:
        return arr, []

    # Solid black redaction bar with tiny deterministic toner micro-variation (8-16).
    bar = rng.integers(8, 17, size=(y1 - y0, x1 - x0, arr.shape[2]), dtype=np.uint8)
    arr[y0:y1, x0:x1, :] = bar
    return arr, [[float(x0), float(y0), float(x1), float(y1)]]


def _apply_single_creased_fold(
    arr: np.ndarray,
    *,
    axis: str,
    position: float,
    intensity: float,
    seed: int,
) -> np.ndarray:
    pos = float(np.clip(position, 0.05, 0.95))
    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    yy, xx = np.meshgrid(
        np.arange(h, dtype=np.float64),
        np.arange(w, dtype=np.float64),
        indexing="ij",
    )

    jitter = float(rng.uniform(-0.02, 0.02))
    slope = float(rng.uniform(-0.012, 0.012))
    if axis == "horizontal":
        dim = float(h)
        center = float(np.clip(pos + jitter, 0.05, 0.95)) * float(h)
        dist = yy - (center + slope * (xx - w / 2.0))
    else:
        dim = float(w)
        center = float(np.clip(pos + jitter, 0.05, 0.95)) * float(w)
        dist = xx - (center + slope * (yy - h / 2.0))

    sign = 1.0 if rng.random() < 0.5 else -1.0
    sigma_core = max(1.5, 0.008 * dim)
    sigma_wide = max(4.0, 0.03 * dim)
    shadow = np.exp(-0.5 * ((dist - sign * sigma_core * 0.7) / sigma_core) ** 2)
    highlight = np.exp(-0.5 * ((dist + sign * sigma_core * 0.7) / sigma_core) ** 2)
    ambient = np.exp(-0.5 * (dist / sigma_wide) ** 2)

    gain = 1.0 - intensity * (0.65 * shadow + 0.20 * ambient)
    lift = intensity * 42.0 * highlight
    out = arr * gain[..., None] + lift[..., None]
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def creased_fold(
    raster: np.ndarray,
    *,
    axis: str | None = None,
    orientation: str | None = None,
    position: float | None = None,
    count: int = 1,
    intensity: float = 0.22,
    seed: int = 0,
) -> np.ndarray:
    """Apply one or more paper fold lines with highlight/shadow shading.

    Accepts ``axis`` (alias ``orientation``: ``'horizontal'``, ``'vertical'``, or ``'both'``),
    optional normalized ``position`` in ``[0, 1]``, and ``count`` (>= 1) for multi-fold creases.
    """
    arr = _require_raster(raster, where="creased_fold")
    eff_axis = str(
        axis if axis is not None else (orientation if orientation is not None else "horizontal")
    ).strip().lower()
    if eff_axis not in ("horizontal", "vertical", "both"):
        raise ImagePerturbationError(
            f"creased_fold axis must be 'horizontal', 'vertical', or 'both'; got {eff_axis!r}"
        )
    inten = float(np.clip(intensity, 0.0, 1.0))
    n_folds = int(count)
    if n_folds <= 0 or inten <= 0.0:
        return arr.copy()

    if eff_axis == "both":
        axes_to_apply: list[str] = (
            ["horizontal", "vertical"]
            if n_folds == 1
            else [("horizontal" if i % 2 == 0 else "vertical") for i in range(n_folds)]
        )
    else:
        axes_to_apply = [eff_axis] * n_folds

    out = arr.copy()
    total = len(axes_to_apply)
    for idx, fold_axis in enumerate(axes_to_apply):
        if total == 1:
            fold_pos = 0.5 if position is None else float(position)
        else:
            fold_pos = float(idx + 1) / float(total + 1)
        out = _apply_single_creased_fold(
            out.astype(np.float64),
            axis=fold_axis,
            position=fold_pos,
            intensity=inten,
            seed=int(seed) + idx * 31,
        )
    return out


def handwritten_overwrite(
    raster: np.ndarray,
    target_bbox: Sequence[float] | None = None,
    corrected_text: str | None = None,
    *,
    new_value: str | None = None,
    original_text: str | None = None,
    ink_color: str | Sequence[int | float] | None = None,
    color: str | Sequence[int | float] | None = None,
    seed: int = 0,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Draw a hand-drawn pen strikethrough over ``target_bbox`` and angled ink replacement text.

    Returns ``(mutated_raster, overwrite_info)``.
    """
    arr = _require_raster(raster, where="handwritten_overwrite").copy()
    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    eff_color = ink_color if ink_color is not None else (color if color is not None else "#1e3a8a")
    rgb = _parse_hex_rgb(eff_color)
    replacement = str(
        corrected_text
        if corrected_text is not None
        else (new_value if new_value is not None else "0.00")
    )

    if target_bbox is None:
        bx0 = int(round(w * 0.35))
        by0 = int(round(h * 0.45))
        bx1 = min(w, bx0 + max(20, int(round(w * 0.22))))
        by1 = min(h, by0 + max(10, int(round(h * 0.05))))
    else:
        if len(target_bbox) != 4:
            raise ImagePerturbationError(
                f"handwritten_overwrite target_bbox must have 4 coordinates; got {target_bbox!r}"
            )
        bx0 = max(0, int(np.floor(min(float(target_bbox[0]), float(target_bbox[2])))))
        by0 = max(0, int(np.floor(min(float(target_bbox[1]), float(target_bbox[3])))))
        bx1 = min(w, int(np.ceil(max(float(target_bbox[0]), float(target_bbox[2])))))
        by1 = min(h, int(np.ceil(max(float(target_bbox[1]), float(target_bbox[3])))))

    if bx1 <= bx0 or by1 <= by0:
        return arr, {
            "corrected_text": replacement,
            "original_text": original_text,
            "target_bbox": [float(bx0), float(by0), float(bx1), float(by1)],
            "written_bbox": [float(bx0), float(by0), float(bx1), float(by1)],
        }

    # 1. Draw 2 slightly wavy pen strikethrough strokes across the target bbox.
    out = arr.astype(np.float64)
    strike_h = max(2, by1 - by0)
    xs = np.arange(max(0, bx0 - 3), min(w, bx1 + 3), dtype=np.int64)
    if xs.size > 0:
        t_norm = np.linspace(0.0, 1.0, xs.size)
        mid_y = 0.5 * (by0 + by1)
        thickness = max(1, int(round(max(1.5, strike_h * 0.11))))
        col_arr = np.array(rgb[: arr.shape[2]], dtype=np.float64)
        for stroke_idx in range(2):
            offset_y = (stroke_idx - 0.5) * max(1.5, strike_h * 0.18)
            slope_y = float(rng.uniform(-0.18, 0.18)) * strike_h
            wave = float(rng.uniform(0.5, 1.4)) * np.sin(
                2.0 * np.pi * float(rng.uniform(1.0, 2.2)) * t_norm + float(rng.uniform(0, 6.28))
            )
            ys = np.rint(mid_y + offset_y + slope_y * (t_norm - 0.5) + wave).astype(np.int64)
            for px_i, py_i in zip(xs, ys):
                y_lo = max(0, int(py_i) - thickness // 2)
                y_hi = min(h, y_lo + thickness + 1)
                out[y_lo:y_hi, int(px_i), : len(col_arr)] = (
                    0.18 * out[y_lo:y_hi, int(px_i), : len(col_arr)] + 0.82 * col_arr
                )
    arr = np.clip(np.rint(out), 0, 255).astype(np.uint8)

    # 2. Render angled ink replacement text with bundled OFL handwriting font + per-glyph jitter.
    angle_deg = float(rng.uniform(-5.0, 3.5))
    font_used: str | None = None
    txt_alpha: np.ndarray
    try:
        pil_image = importlib.import_module("PIL.Image")
        pil_draw = importlib.import_module("PIL.ImageDraw")
        font_sz = max(14, min(32, int(round(strike_h * 1.05))))
        font, font_used = _load_handwriting_pil_font(font_sz, seed=seed, text=replacement)
        # Render each glyph individually with +/-1.5px baseline jitter, +/-3 deg rotation,
        # and subtle ink-pressure alpha variation (0.82..0.98) for authentic handwriting.
        probe = pil_image.new("L", (1, 1), 0)
        pdraw = pil_draw.Draw(probe)
        glyph_imgs: list[tuple[np.ndarray, int, float]] = []
        max_gh = 1
        total_gw = 6
        for ch in replacement:
            if ch == " ":
                space_w = max(4, int(round(font_sz * 0.28)))
                glyph_imgs.append((np.zeros((1, space_w), dtype=np.float64), 0, 1.0))
                total_gw += space_w
                continue
            gb = pdraw.textbbox((0, 0), ch, font=font)
            gw = max(2, gb[2] - gb[0] + 4)
            gh = max(2, gb[3] - gb[1] + 4)
            gcanv = pil_image.new("L", (gw, gh), 0)
            pil_draw.Draw(gcanv).text((2 - gb[0], 2 - gb[1]), ch, fill=255, font=font)
            g_rot = float(rng.uniform(-3.0, 3.0))
            g_rotated = gcanv.rotate(-g_rot, resample=pil_image.Resampling.BILINEAR, expand=True)
            g_arr = np.asarray(g_rotated, dtype=np.float64) / 255.0
            dy_jit = int(round(float(rng.uniform(-1.5, 1.5))))
            pressure = float(rng.uniform(0.82, 0.98))
            glyph_imgs.append((g_arr, dy_jit, pressure))
            max_gh = max(max_gh, g_arr.shape[0] + 6)
            total_gw += g_arr.shape[1] + max(0, int(round(float(rng.uniform(-1.0, 1.0)))))

        line_arr = np.zeros((max_gh + 6, max(8, total_gw + 6)), dtype=np.float64)
        cursor_x = 3
        base_y = (line_arr.shape[0]) // 2
        for g_arr, dy_jit, pressure in glyph_imgs:
            gh, gw = g_arr.shape
            if gh <= 1:
                cursor_x += gw
                continue
            y0_g = max(0, min(line_arr.shape[0] - gh, base_y - gh // 2 + dy_jit))
            x0_g = max(0, min(line_arr.shape[1] - gw, cursor_x))
            line_arr[y0_g : y0_g + gh, x0_g : x0_g + gw] = np.maximum(
                line_arr[y0_g : y0_g + gh, x0_g : x0_g + gw],
                g_arr * pressure,
            )
            cursor_x += max(1, gw - 1)

        line_u8 = np.clip(np.rint(line_arr * 255.0), 0, 255).astype(np.uint8)
        line_img = pil_image.fromarray(line_u8, mode="L")
        rotated = line_img.rotate(
            -angle_deg, resample=pil_image.Resampling.BILINEAR, expand=True
        )
        txt_alpha = (np.asarray(rotated, dtype=np.float64) / 255.0) * 0.94
        # Tightly crop non-empty alpha rows/cols so written_bbox tightly wraps ink.
        nz_y = np.where(txt_alpha.max(axis=1) > 0.04)[0]
        nz_x = np.where(txt_alpha.max(axis=0) > 0.04)[0]
        if nz_y.size > 0 and nz_x.size > 0:
            y_lo_c = max(0, int(nz_y[0]) - 2)
            y_hi_c = min(txt_alpha.shape[0], int(nz_y[-1]) + 3)
            x_lo_c = max(0, int(nz_x[0]) - 2)
            x_hi_c = min(txt_alpha.shape[1], int(nz_x[-1]) + 3)
            txt_alpha = txt_alpha[y_lo_c:y_hi_c, x_lo_c:x_hi_c]
    except ImportError:
        scale = max(1, int(round(strike_h / 10.0)))
        bm = _render_bitmap_text_mask(replacement, scale=scale).astype(np.float64)
        txt_alpha = _rotate_mask_bilinear(bm, angle_deg) * 0.92

    mh, mw = txt_alpha.shape
    # Pick the cleanest whitespace slot adjacent to target_bbox (below, above, left, right)
    # so the handwritten correction doesn't collide with neighboring printed table rows.
    jitter_x = int(rng.integers(-4, 5))
    slot_candidates: list[tuple[int, int]] = []
    if by1 + 3 + mh <= h:
        slot_candidates.append((by1 + 3, int(np.clip(bx0 + jitter_x, 0, max(0, w - mw)))))
    if by0 - mh - 3 >= 0:
        slot_candidates.append((by0 - mh - 3, int(np.clip(bx0 + jitter_x, 0, max(0, w - mw)))))
    if bx0 - mw - 6 >= 0:
        slot_candidates.append((int(np.clip(by0, 0, max(0, h - mh))), bx0 - mw - 6))
    if bx1 + 6 + mw <= w:
        slot_candidates.append((int(np.clip(by0, 0, max(0, h - mh))), bx1 + 6))

    if slot_candidates:
        best_top, best_left = slot_candidates[0]
        best_lum = -1.0
        for cand_top, cand_left in slot_candidates:
            patch = arr[cand_top : cand_top + mh, cand_left : cand_left + mw, :3]
            lum = float(patch.mean()) if patch.size else 0.0
            if lum > best_lum:
                best_lum = lum
                best_top, best_left = cand_top, cand_left
        top, left = best_top, best_left
    else:
        top = int(np.clip(by0, 0, max(0, h - mh)))
        left = int(np.clip(bx0, 0, max(0, w - mw)))

    arr = _blend_rgba_overlay(arr, txt_alpha, rgb, top=top, left=left)
    info = {
        "corrected_text": replacement,
        "original_text": original_text,
        "target_bbox": [float(bx0), float(by0), float(bx1), float(by1)],
        "written_bbox": [float(left), float(top), float(min(w, left + mw)), float(min(h, top + mh))],
        "font_used": font_used,
    }
    return arr, info


def low_dpi(
    raster: np.ndarray,
    *,
    scale: float | None = None,
    dpi: float | None = None,
    seed: int = 0,
) -> np.ndarray:
    """Simulate a low-DPI scan by downsampling and upsampling back to original dimensions.

    Accepts ``scale`` in ``(0, 1)`` or ``dpi`` (e.g. ``72..150``).
    """
    if scale is not None:
        eff_scale = float(scale)
    elif dpi is not None:
        eff_scale = float(np.clip(float(dpi) / 180.0, 0.48, 0.85))
    else:
        eff_scale = 0.58
    return resolution_drop(raster, scale=eff_scale, seed=seed)


def heavy_blur(
    raster: np.ndarray,
    *,
    kernel_radius: float | None = None,
    radius: float | None = None,
    sigma: float | None = None,
    seed: int = 0,
) -> np.ndarray:
    """Separable Gaussian blur supporting fractional ``kernel_radius`` (aliases ``radius``, ``sigma``)."""
    _ = seed
    arr = _require_raster(raster, where="heavy_blur").astype(np.float64)
    raw_sigma = next(
        (v for v in (kernel_radius, radius, sigma) if v is not None),
        1.45,
    )
    eff_sigma = float(raw_sigma)
    if eff_sigma <= 0.0:
        return arr.astype(np.uint8)
    rad = max(1, int(np.ceil(eff_sigma * 2.5)))
    offsets = np.arange(-rad, rad + 1, dtype=np.float64)
    kernel = np.exp(-0.5 * (offsets / eff_sigma) ** 2)
    kernel /= float(kernel.sum())

    def _conv_axis(data: np.ndarray, axis: int) -> np.ndarray:
        padded = np.pad(
            data,
            [(rad, rad) if a == axis else (0, 0) for a in range(data.ndim)],
            mode="edge",
        )
        acc = np.zeros_like(data)
        for idx, weight in enumerate(kernel):
            sl = [slice(None)] * data.ndim
            sl[axis] = slice(idx, idx + data.shape[axis])
            acc += float(weight) * padded[tuple(sl)]
        return acc

    out = _conv_axis(_conv_axis(arr, 0), 1)
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def skew_rotation(
    raster: np.ndarray,
    *,
    degrees: float | None = None,
    angle_deg: float | None = None,
    angle: float | None = None,
    fill: int | float | Sequence[int | float] = 248,
    seed: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """Rotate a document by an explicit ``degrees`` (aliases ``angle_deg``, ``angle``) skew angle."""
    eff_deg = float(
        next(
            (v for v in (degrees, angle_deg, angle) if v is not None),
            5.5,
        )
    )
    return rotate_skew(raster, angle_deg=eff_deg, fill=fill, seed=seed)


def partial_occlusion(
    raster: np.ndarray,
    target_bbox: Sequence[float] | None = None,
    *,
    coverage: float | None = None,
    fraction: float | None = None,
    ratio: float | None = None,
    color: Sequence[int] = (176, 172, 166),
    seed: int = 0,
) -> tuple[np.ndarray, list[list[float]]]:
    """Partially occlude ``coverage`` fraction of ``target_bbox`` (e.g., smudge/thumb/tape)."""
    arr = _require_raster(raster, where="partial_occlusion").copy()
    raw_cov = next((v for v in (coverage, fraction, ratio) if v is not None), 0.15)
    cov = float(np.clip(raw_cov, 0.0, 1.0))
    if cov <= 0.0:
        return arr, []
    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)

    if target_bbox is None:
        bx0 = int(round(w * 0.25))
        by0 = int(round(h * 0.25))
        bx1 = min(w, bx0 + max(12, int(round(w * 0.25))))
        by1 = min(h, by0 + max(10, int(round(h * 0.10))))
    else:
        if len(target_bbox) != 4:
            raise ImagePerturbationError(
                f"partial_occlusion target_bbox must have 4 coordinates; got {target_bbox!r}"
            )
        bx0 = max(0, int(np.floor(min(float(target_bbox[0]), float(target_bbox[2])))))
        by0 = max(0, int(np.floor(min(float(target_bbox[1]), float(target_bbox[3])))))
        bx1 = min(w, int(np.ceil(max(float(target_bbox[0]), float(target_bbox[2])))))
        by1 = min(h, int(np.ceil(max(float(target_bbox[1]), float(target_bbox[3])))))

    bw = bx1 - bx0
    bh = by1 - by0
    if bw <= 0 or bh <= 0:
        return arr, []

    occ_w = max(1, int(round(bw * cov)))
    side = int(rng.integers(0, 2))
    if side == 0:
        ox0, ox1 = bx0, min(bx1, bx0 + occ_w)
    else:
        ox0, ox1 = max(bx0, bx1 - occ_w), bx1
    oy0, oy1 = by0, by1

    rgb = _parse_hex_rgb(color)
    patch = np.empty((oy1 - oy0, ox1 - ox0, arr.shape[2]), dtype=np.uint8)
    for ch in range(arr.shape[2]):
        val = rgb[ch] if ch < 3 else 255
        patch[:, :, ch] = val
    noise = rng.integers(-6, 7, size=patch.shape)
    arr[oy0:oy1, ox0:ox1, :] = np.clip(patch.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    return arr, [[float(ox0), float(oy0), float(ox1), float(oy1)]]


def _stamp_alias(default_text: str, default_color: str) -> Any:
    def _fn(
        raster: np.ndarray,
        *,
        text: str | None = None,
        label: str | None = None,
        stamp_text: str | None = None,
        color: str | Sequence[int | float] = default_color,
        opacity: float = 0.7,
        rotation_deg: float | None = None,
        angle: float | None = None,
        angle_deg: float | None = None,
        degrees: float | None = None,
        target_bbox: Sequence[float] | None = None,
        return_info: bool = False,
        seed: int = 0,
    ) -> Any:
        eff_text = next(
            (v for v in (text, label, stamp_text) if v is not None and str(v).strip()),
            default_text,
        )
        return diagonal_stamp(
            raster,
            text=eff_text,
            color=color,
            opacity=opacity,
            rotation_deg=rotation_deg,
            angle=angle,
            angle_deg=angle_deg,
            degrees=degrees,
            target_bbox=target_bbox,
            return_info=return_info,
            seed=seed,
        )

    return _fn


_DOCUMENT_GEOMETRIC_FNS = {
    "rotate_skew": rotate_skew,
    "skew_rotation": skew_rotation,
    "perspective_warp": perspective_warp,
    "fold_crease": fold_crease,
}

_DOCUMENT_PHOTOMETRIC_FNS = {
    "shadow_gradient": shadow_gradient,
    "paper_texture": paper_texture,
    "gaussian_noise": gaussian_noise,
    "salt_pepper": salt_pepper,
    "ink_bleed": ink_bleed,
    "brightness_contrast": brightness_contrast,
    "real_jpeg": real_jpeg,
    "blur": blur,
    "jpeg_compress": jpeg_compress,
    "resolution_drop": resolution_drop,
    "diagonal_stamp": diagonal_stamp,
    "void_stamp": _stamp_alias("VOID", "#cc0000"),
    "paid_stamp": _stamp_alias("PAID", "#15803d"),
    "cancelled_stamp": _stamp_alias("CANCELLED", "#cc0000"),
    "duplicate_stamp": _stamp_alias("DUPLICATE", "#1d4ed8"),
    "verified_stamp": _stamp_alias("VERIFIED", "#15803d"),
    "approved_stamp": _stamp_alias("APPROVED", "#15803d"),
    "copy_stamp": _stamp_alias("COPY", "#1d4ed8"),
    "urgent_stamp": _stamp_alias("URGENT", "#b91c1c"),
    "confidential_stamp": _stamp_alias("CONFIDENTIAL", "#7c2d12"),
    "coffee_stain": coffee_stain,
    "creased_fold": creased_fold,
    "low_dpi": low_dpi,
    "heavy_blur": heavy_blur,
}


def _box_union_overlap_fraction(
    rect: Sequence[float],
    destroyed_rects: Sequence[Sequence[float]],
) -> float:
    """Compute the exact fraction of ``rect`` covered by the union of ``destroyed_rects``."""
    rx0 = min(float(rect[0]), float(rect[2]))
    ry0 = min(float(rect[1]), float(rect[3]))
    rx1 = max(float(rect[0]), float(rect[2]))
    ry1 = max(float(rect[1]), float(rect[3]))
    if rx1 <= rx0 or ry1 <= ry0 or not destroyed_rects:
        return 0.0

    # Clip destroyed rects to rect's local bounds.
    clipped: list[tuple[float, float, float, float]] = []
    xs: set[float] = {rx0, rx1}
    ys: set[float] = {ry0, ry1}
    for d in destroyed_rects:
        dx0 = max(rx0, min(float(d[0]), float(d[2])))
        dy0 = max(ry0, min(float(d[1]), float(d[3])))
        dx1 = min(rx1, max(float(d[0]), float(d[2])))
        dy1 = min(ry1, max(float(d[1]), float(d[3])))
        if dx1 > dx0 and dy1 > dy0:
            clipped.append((dx0, dy0, dx1, dy1))
            xs.add(dx0)
            xs.add(dx1)
            ys.add(dy0)
            ys.add(dy1)
    if not clipped:
        return 0.0

    # Exact 2D rectangle-union area via coordinate compression (zero discretization error).
    sx = sorted(xs)
    sy = sorted(ys)
    covered = 0.0
    for ix in range(len(sx) - 1):
        cx0, cx1 = sx[ix], sx[ix + 1]
        mid_x = 0.5 * (cx0 + cx1)
        x_hits = [r for r in clipped if r[0] <= mid_x <= r[2]]
        if not x_hits:
            continue
        dx = cx1 - cx0
        for iy in range(len(sy) - 1):
            cy0, cy1 = sy[iy], sy[iy + 1]
            mid_y = 0.5 * (cy0 + cy1)
            if any(r[1] <= mid_y <= r[3] for r in x_hits):
                covered += dx * (cy1 - cy0)
    total_area = (rx1 - rx0) * (ry1 - ry0)
    return float(np.clip(covered / total_area, 0.0, 1.0)) if total_area > 0.0 else 0.0


def _box_union_height_coverage_fraction(
    rect: Sequence[float],
    destroyed_rects: Sequence[Sequence[float]],
) -> float:
    """Compute the fraction of ``rect``'s vertical span covered by intersecting destroyed rects.

    Catches opaque vertical slices (e.g. partial occlusion, black redaction, or torn corner)
    that erase prefix/suffix characters across a text field's height even when area overlap
    is below the area threshold.
    """
    rx0 = min(float(rect[0]), float(rect[2]))
    ry0 = min(float(rect[1]), float(rect[3]))
    rx1 = max(float(rect[0]), float(rect[2]))
    ry1 = max(float(rect[1]), float(rect[3]))
    rh = ry1 - ry0
    if rx1 <= rx0 or rh <= 0.0 or not destroyed_rects:
        return 0.0

    y_intervals: list[tuple[float, float]] = []
    for d in destroyed_rects:
        dx0 = max(rx0, min(float(d[0]), float(d[2])))
        dy0 = max(ry0, min(float(d[1]), float(d[3])))
        dx1 = min(rx1, max(float(d[0]), float(d[2])))
        dy1 = min(ry1, max(float(d[1]), float(d[3])))
        if dx1 > dx0 and dy1 > dy0:
            y_intervals.append((dy0, dy1))
    if not y_intervals:
        return 0.0

    y_intervals.sort()
    merged_len = 0.0
    cur_lo, cur_hi = y_intervals[0]
    for lo, hi in y_intervals[1:]:
        if lo <= cur_hi:
            cur_hi = max(cur_hi, hi)
        else:
            merged_len += cur_hi - cur_lo
            cur_lo, cur_hi = lo, hi
    merged_len += cur_hi - cur_lo
    return float(np.clip(merged_len / rh, 0.0, 1.0))


def _is_opaque_destructively_occluded(
    rect: Sequence[float],
    destroyed_rects: Sequence[Sequence[float]],
    *,
    area_threshold: float,
    height_threshold: float = 0.60,
) -> tuple[bool, float]:
    """Return ``(is_unreadable, overlap_fraction)`` for opaque destructive patches on ``rect``."""
    frac = _box_union_overlap_fraction(rect, destroyed_rects)
    if frac <= 0.0:
        return False, 0.0
    if frac >= area_threshold:
        return True, frac
    h_cov = _box_union_height_coverage_fraction(rect, destroyed_rects)
    return h_cov >= height_threshold, frac


def _rects_intersect(rect_a: Sequence[float], rect_b: Sequence[float]) -> bool:
    """Return True if two ``[x0, y0, x1, y1]`` rects have positive-area overlap."""

    ax0, ay0, ax1, ay1 = (
        min(float(rect_a[0]), float(rect_a[2])),
        min(float(rect_a[1]), float(rect_a[3])),
        max(float(rect_a[0]), float(rect_a[2])),
        max(float(rect_a[1]), float(rect_a[3])),
    )
    bx0, by0, bx1, by1 = (
        min(float(rect_b[0]), float(rect_b[2])),
        min(float(rect_b[1]), float(rect_b[3])),
        max(float(rect_b[0]), float(rect_b[2])),
        max(float(rect_b[1]), float(rect_b[3])),
    )
    return max(ax0, bx0) < min(ax1, bx1) and max(ay0, by0) < min(ay1, by1)


def _apply_protected_occlusion(
    raster: np.ndarray,
    *,
    coverage: float = 0.2,
    seed: int = 0,
    protected_rects: Sequence[Sequence[float]] | None = None,
    max_avoid_attempts: int = 32,
) -> tuple[np.ndarray, list[int], list[int] | None]:
    """Apply seeded rectangular occlusion while respecting ``protected_rects``.

    When ``protected_rects`` is supplied, tries up to ``max_avoid_attempts``
    deterministic seeded placements to avoid intersecting any protected rect.
    If every placement still intersects at least one protected rect, selects the
    candidate with the fewest intersected protected rects and returns all
    intersected indices so downstream callers never guess occluded text.
    """

    arr = _require_raster(raster, where="occlusion").copy()
    cov = float(np.clip(coverage, 0.0, 1.0))
    if cov <= 0.0:
        return arr, [], None

    h, w, _ = arr.shape
    rng = np.random.default_rng(seed)
    side = float(np.sqrt(cov))
    box_h = max(1, int(round(h * side)))
    box_w = max(1, int(round(w * side)))
    max_top = max(1, h - box_h + 1)
    max_left = max(1, w - box_w + 1)

    if not protected_rects:
        top = int(rng.integers(0, max_top))
        left = int(rng.integers(0, max_left))
        arr[top : top + box_h, left : left + box_w, :] = 0
        return arr, [], [left, top, left + box_w, top + box_h]

    best_rect: list[int] | None = None
    best_hits: list[int] | None = None
    attempts = max(1, int(max_avoid_attempts))
    for _ in range(attempts):
        top = int(rng.integers(0, max_top))
        left = int(rng.integers(0, max_left))
        cand = [left, top, left + box_w, top + box_h]
        hits = [
            idx
            for idx, prect in enumerate(protected_rects)
            if _rects_intersect(cand, prect)
        ]
        if not hits:
            best_rect = cand
            best_hits = []
            break
        if best_hits is None or len(hits) < len(best_hits):
            best_rect = cand
            best_hits = hits

    assert best_rect is not None and best_hits is not None
    left, top, right, bottom = best_rect
    arr[top:bottom, left:right, :] = 0
    return arr, best_hits, best_rect


def _parse_operator_spec(
    item: str | tuple[str, Mapping[str, Any]] | Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Normalize an operator specification into ``(operator_name, kwargs_dict)``."""

    if isinstance(item, str):
        return item, {}
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
        return item[0], dict(item[1] or {})
    if isinstance(item, Mapping):
        if isinstance(item.get("operator"), str):
            op_name = str(item["operator"])
            kwargs = {k: v for k, v in item.items() if k != "operator"}
            return op_name, kwargs
        if isinstance(item.get("op"), str):
            op_name = str(item["op"])
            kwargs = {k: v for k, v in item.items() if k != "op"}
            return op_name, kwargs
    raise ImagePerturbationError(
        f"invalid document scan operator spec {item!r}; expected operator name, "
        "(name, kwargs) tuple, or {'operator'|'op': name, ...} mapping"
    )


def _format_int_with_grouping(value: int, *, indian: bool) -> str:
    """Format an integer with Western (3,3) or Indian (2,2,3) comma grouping."""
    s = str(abs(value))
    if not indian or len(s) <= 3:
        return f"{value:,d}"
    head, tail = s[:-3], s[-3:]
    groups: list[str] = []
    while len(head) > 2:
        groups.append(head[-2:])
        head = head[:-2]
    if head:
        groups.append(head)
    groups.reverse()
    grouped = ",".join(groups) + "," + tail
    return f"-{grouped}" if value < 0 else grouped


def _derive_realistic_overwrite_text(original: str | None, seed: int) -> str:
    """Derive a realistic non-zero handwritten correction from ``original`` when omitted.

    Guarantees:
    - Date strings (``YYYY-MM-DD``, ``DD/MM/YYYY``, ``DD-MM-YYYY``, ``MM/DD/YYYY``) adjust
      the day within ``[1..28]`` while preserving valid year, month, separator, and padding.
    - Numeric/currency values preserve currency prefix, grouping, and decimal precision,
      and are ALWAYS strictly different from ``original`` (even for ``"1"`` or ``"0.01"``).
    """
    import re as _re

    rng = np.random.default_rng(seed)
    raw = str(original or "").strip()
    if raw:
        # 1. Date strings (ISO: YYYY-MM-DD / YYYY/MM/DD).
        m_iso = _re.match(r"^(\d{4})([-/.])(\d{1,2})\2(\d{1,2})$", raw)
        if m_iso:
            y_s, sep, m_s, d_s = m_iso.groups()
            month, day = int(m_s), int(d_s)
            if 1 <= month <= 12 and 1 <= day <= 31:
                delta = int(rng.integers(1, 7))
                new_day = ((day - 1 + delta) % 28) + 1
                return f"{y_s}{sep}{m_s}{sep}{new_day:0{len(d_s)}d}"

        # 2. Date strings (DD/MM/YYYY, DD-MM-YYYY, MM/DD/YYYY, MM-DD-YYYY).
        m_dmy = _re.match(r"^(\d{1,2})([-/.])(\d{1,2})\2(\d{4})$", raw)
        if m_dmy:
            a_s, sep, b_s, y_s = m_dmy.groups()
            a_val, b_val = int(a_s), int(b_s)
            if a_val > 12 and 1 <= a_val <= 31 and 1 <= b_val <= 12:
                # Unambiguously DD/MM/YYYY: adjust day within [1..28].
                delta = int(rng.integers(1, 7))
                new_day = ((a_val - 1 + delta) % 28) + 1
                return f"{new_day:0{len(a_s)}d}{sep}{b_s}{sep}{y_s}"
            if b_val > 12 and 1 <= b_val <= 31 and 1 <= a_val <= 12:
                # Unambiguously MM/DD/YYYY: adjust day within [1..28].
                delta = int(rng.integers(1, 7))
                new_day = ((b_val - 1 + delta) % 28) + 1
                return f"{a_s}{sep}{new_day:0{len(b_s)}d}{sep}{y_s}"
            if 1 <= a_val <= 12 and 1 <= b_val <= 12:
                # Ambiguous DMY/MDY: adjust first component within [1..12] so output stays valid in both.
                delta = int(rng.integers(1, 6))
                new_a = ((a_val - 1 + delta) % 12) + 1
                return f"{new_a:0{len(a_s)}d}{sep}{b_s}{sep}{y_s}"

        # 3. Monetary / numeric fields (preserve currency prefix, grouping & decimal precision).
        m_num = _re.match(
            r"^([₹$€£¥]?\s*-?\s*|-?\s*[₹$€£¥]?\s*)(\d[\d,]*(?:\.\d+)?)([^\d]*)$",
            raw,
        )
        if m_num:
            prefix, num_str, suffix = m_num.group(1), m_num.group(2), m_num.group(3)
            # Only treat as standalone number/currency if suffix doesn't look like a date/code separator.
            if not suffix.startswith(("-", "/")):
                try:
                    int_str, _, frac_str = num_str.partition(".")
                    decimals = len(frac_str)
                    scale = 10**decimals
                    clean_int = int_str.replace(",", "")
                    scaled = int(clean_int) * scale + (int(frac_str) if frac_str else 0)
                    if scaled > 0:
                        factor = float(rng.uniform(1.06, 1.18))
                        new_scaled = int(round(scaled * factor))
                        if new_scaled == scaled:
                            new_scaled = scaled + 1
                    else:
                        new_scaled = int(rng.integers(1, 5))

                    has_comma = "," in int_str
                    is_indian = bool(_re.search(r",\d{2},", int_str)) or ("₹" in prefix)
                    new_int = new_scaled // scale
                    if has_comma:
                        int_fmt = _format_int_with_grouping(new_int, indian=is_indian)
                    else:
                        int_fmt = str(new_int)
                    if decimals > 0:
                        frac_fmt = f"{new_scaled % scale:0{decimals}d}"
                        fmt = f"{int_fmt}.{frac_fmt}"
                    else:
                        fmt = int_fmt
                    candidate = f"{prefix}{fmt}{suffix}"
                    if candidate != raw:
                        return candidate
                except ValueError:
                    pass

        # 4. Mutate trailing digits on IDs/codes deterministically.
        m_tail = _re.search(r"(\d+)(\D*)$", raw)
        if m_tail:
            digits = m_tail.group(1)
            delta = int(rng.integers(1, 9))
            bumped = str(int(digits) + delta).zfill(len(digits))
            return raw[: m_tail.start(1)] + bumped + m_tail.group(2)
    return f"{int(rng.integers(12, 98)) * 50}.00"


def apply_document_scan_perturbations(
    raster: np.ndarray,
    *,
    profile: str | None = None,
    operators: Sequence[str | tuple[str, Mapping[str, Any]] | Mapping[str, Any]] | None = None,
    boxes: Sequence[Sequence[float]] | None = None,
    protected_rects: Sequence[Sequence[float]] | None = None,
    field_keys: Sequence[str] | None = None,
    field_values: Sequence[str] | None = None,
    destructive_occlusion_threshold: float = 0.15,
    seed: int = 0,
    params: Mapping[str, Mapping[str, Any]] | None = None,
) -> DocumentPerturbResult:
    """Apply a document-scan perturbation profile and/or explicit operator list,
    tracking the composed 3x3 homography and bounding boxes accurately.

    - Composes homographies as ``H_total = H_step @ H_total``.
    - Transforms ``boxes`` through ``H_total`` (clamped to ``(W, H)``).
    - Protects ``protected_rects`` during ``"occlusion"``: tries deterministic
      seeded placements avoiding them, and records any intersected rect indices
      in ``unreadable_rect_indices`` so callers never guess occluded text.
    - Tracks destructive regions from ``torn_corner``, ``black_redaction``, and
      ``partial_occlusion`` and marks any ``protected_rects`` entry covered above
      ``destructive_occlusion_threshold`` as unreadable.
    """

    out = _require_raster(raster, where="apply_document_scan_perturbations").copy()
    h, w, _ = out.shape
    steps: list[tuple[str, dict[str, Any]]] = []

    if profile is not None:
        resolved_profile = resolve_document_scan_profile(profile)
        if resolved_profile not in DOCUMENT_SCAN_PROFILES:
            raise ImagePerturbationError(
                f"unknown document scan profile {profile!r}; "
                f"expected one of {tuple(DOCUMENT_SCAN_PROFILES.keys())}"
            )
        for op_name, op_kwargs in DOCUMENT_SCAN_PROFILES[resolved_profile]:
            steps.append((op_name, dict(op_kwargs)))

    if operators is not None:
        for item in operators:
            op_name, op_kwargs = _parse_operator_spec(item)
            resolved_op_profile = resolve_document_scan_profile(op_name)
            # Allow scan profile names (e.g. "office_scan", "fax_degraded") inside composable operator lists.
            if (
                resolved_op_profile in DOCUMENT_SCAN_PROFILES
                and op_name not in DOCUMENT_SCAN_OPERATORS
            ):
                for p_op, p_kwargs in DOCUMENT_SCAN_PROFILES[resolved_op_profile]:
                    steps.append((p_op, dict(p_kwargs)))
            else:
                steps.append((op_name, op_kwargs))

    override_params = dict(params or {})
    # Pre-scan ALL requested steps (including expanded profile steps) so stacked low-res +
    # heavy_blur capping is strictly order-independent.
    has_low_res = any(
        step_op in ("low_dpi", "resolution_drop") for step_op, _ in steps
    )
    h_total = np.eye(3, dtype=np.float64)
    applied: list[dict[str, Any]] = []
    unreadable_set: set[int] = set()
    all_destroyed: list[list[float]] = []
    occlusion_fracs: dict[int, float] = {}
    overwrites: dict[int, dict[str, Any]] = {}
    damage_records: list[dict[str, Any]] = []
    annotations: list[dict[str, Any]] = []
    key_to_idx: dict[str, int] = (
        {str(k): i for i, k in enumerate(field_keys)} if field_keys is not None else {}
    )
    key_lower_to_canon: dict[str, str] = {k.lower(): k for k in key_to_idx}
    stamp_ops = frozenset(
        {
            "diagonal_stamp",
            "void_stamp",
            "paid_stamp",
            "cancelled_stamp",
            "duplicate_stamp",
            "verified_stamp",
            "approved_stamp",
            "copy_stamp",
            "urgent_stamp",
            "confidential_stamp",
        }
    )

    def _current_boxes() -> list[list[float]] | None:
        if boxes is None:
            return None
        return transform_boxes_homography(boxes, h_total, image_size=(w, h))

    def _current_protected() -> list[list[float]] | None:
        if protected_rects is None:
            return None
        return transform_boxes_homography(protected_rects, h_total, image_size=(w, h))

    def _resolve_target_bbox(
        kwargs: dict[str, Any],
        *,
        strict_field: bool = False,
        operator_name: str = "operator",
    ) -> tuple[list[float] | None, int | None, str | None]:
        target_idx: int | None = None
        raw_tf = kwargs.pop("target_field", None)
        raw_f = kwargs.pop("field", None)
        target_field = raw_tf if raw_tf is not None and str(raw_tf).strip() else raw_f
        resolved_name: str | None = None
        if target_field is not None:
            field_name = str(target_field).strip()
            if field_name:
                canon_name = field_name if field_name in key_to_idx else key_lower_to_canon.get(field_name.lower())
                resolved_name = canon_name or field_name
                if canon_name is not None:
                    target_idx = key_to_idx[canon_name]
                    cur_b = _current_boxes()
                    if cur_b is not None and 0 <= target_idx < len(cur_b):
                        return list(cur_b[target_idx]), target_idx, resolved_name
                if strict_field and kwargs.get("target_bbox") is None:
                    raise ImagePerturbationError(
                        f"{operator_name} target_field {target_field!r} not found in document fields: "
                        f"{sorted(key_to_idx)}"
                    )
        raw_bbox = kwargs.pop("target_bbox", None)
        if raw_bbox is not None:
            bbox_list = [float(v) for v in raw_bbox]
            if target_idx is None:
                cur_b = _current_boxes()
                if cur_b is not None:
                    best_i = None
                    best_ov = 0.0
                    for bi, b in enumerate(cur_b):
                        ov = _box_union_overlap_fraction(b, [bbox_list])
                        if ov > best_ov:
                            best_ov = ov
                            best_i = bi
                    if best_ov >= 0.5:
                        target_idx = best_i
                        if resolved_name is None and field_keys is not None and 0 <= best_i < len(field_keys):
                            resolved_name = str(field_keys[best_i])
            return bbox_list, target_idx, resolved_name
        return None, target_idx, resolved_name

    def _record_damage(
        *,
        op: str,
        target_field: str | None,
        target_bbox: Sequence[float] | None,
        damage_bbox: Sequence[float] | None,
        expect_occluded: bool = False,
    ) -> dict[str, Any]:
        t_box = [round(float(v), 2) for v in target_bbox] if target_bbox is not None else None
        d_box = [round(float(v), 2) for v in damage_bbox] if damage_bbox is not None else None
        iou_val = (
            round(_box_iou_xyxy(d_box, t_box), 4)
            if (d_box is not None and t_box is not None)
            else 0.0
        )
        rec = {
            "op": op,
            "target_field": target_field,
            "target_bbox": t_box,
            "damage_bbox": d_box,
            "iou_with_target": iou_val,
            "expect_occluded": bool(expect_occluded),
        }
        damage_records.append(rec)
        return rec

    for index, (op_name, step_kwargs) in enumerate(steps):
        if op_name not in DOCUMENT_SCAN_OPERATORS:
            raise ImagePerturbationError(
                f"unknown document scan operator {op_name!r}; "
                f"expected one of {DOCUMENT_SCAN_OPERATORS}"
            )
        op_seed = seed + index
        merged_kwargs = {**step_kwargs, **dict(override_params.get(op_name) or {})}

        if op_name in _DOCUMENT_GEOMETRIC_FNS:
            out, h_step = _DOCUMENT_GEOMETRIC_FNS[op_name](
                out, seed=op_seed, **merged_kwargs
            )
            h_total = h_step @ h_total
            if abs(h_total[2, 2]) > 1e-12:
                h_total = h_total / h_total[2, 2]
            if all_destroyed:
                all_destroyed = transform_boxes_homography(
                    all_destroyed, h_step, image_size=(w, h)
                )
            for rec in damage_records:
                if rec.get("damage_bbox") is not None:
                    rec["damage_bbox"] = [
                        round(v, 2)
                        for v in transform_boxes_homography([rec["damage_bbox"]], h_step, image_size=(w, h))[0]
                    ]
                if rec.get("target_bbox") is not None:
                    rec["target_bbox"] = [
                        round(v, 2)
                        for v in transform_boxes_homography([rec["target_bbox"]], h_step, image_size=(w, h))[0]
                    ]
                if rec.get("damage_bbox") is not None and rec.get("target_bbox") is not None:
                    rec["iou_with_target"] = round(
                        _box_iou_xyxy(rec["damage_bbox"], rec["target_bbox"]), 4
                    )
            for ann in annotations:
                if ann.get("bbox") is not None:
                    ann["bbox"] = [
                        round(v, 2)
                        for v in transform_boxes_homography([ann["bbox"]], h_step, image_size=(w, h))[0]
                    ]
            for ov_info in overwrites.values():
                if ov_info.get("written_bbox") is not None:
                    ov_info["written_bbox"] = [
                        round(v, 2)
                        for v in transform_boxes_homography([ov_info["written_bbox"]], h_step, image_size=(w, h))[0]
                    ]
            applied.append({"operator": op_name, "seed": op_seed, **merged_kwargs})
        elif op_name == "occlusion":
            cur_protected = _current_protected()
            out, hit_indices, rect = _apply_protected_occlusion(
                out,
                seed=op_seed,
                protected_rects=cur_protected,
                **merged_kwargs,
            )
            unreadable_set.update(hit_indices)
            if rect is not None:
                all_destroyed.append([float(v) for v in rect])
            record: dict[str, Any] = {
                "operator": op_name,
                "seed": op_seed,
                **merged_kwargs,
            }
            if rect is not None:
                record["rect"] = rect
            applied.append(record)
        elif op_name == "torn_corner":
            call_kw = dict(merged_kwargs)
            resolved_bbox, resolved_idx, resolved_field = _resolve_target_bbox(call_kw)
            out, destroyed = torn_corner(
                out, target_bbox=resolved_bbox, seed=op_seed, **call_kw
            )
            all_destroyed.extend(destroyed)
            cur_protected = _current_protected()
            if cur_protected is not None and destroyed:
                for p_idx, prect in enumerate(cur_protected):
                    is_unreadable, frac = _is_opaque_destructively_occluded(
                        prect,
                        destroyed,
                        area_threshold=destructive_occlusion_threshold,
                    )
                    if frac > 0.0:
                        occlusion_fracs[p_idx] = max(occlusion_fracs.get(p_idx, 0.0), round(frac, 4))
                    if is_unreadable:
                        unreadable_set.add(p_idx)
            dmg_bbox = _union_bbox(destroyed)
            dmg_rec = _record_damage(
                op=op_name,
                target_field=resolved_field,
                target_bbox=resolved_bbox,
                damage_bbox=dmg_bbox,
                expect_occluded=(
                    resolved_field is not None
                    and resolved_idx is not None
                    and resolved_idx in unreadable_set
                ),
            )
            applied.append(
                {
                    "operator": op_name,
                    "seed": op_seed,
                    "destroyed_count": len(destroyed),
                    "damage_bbox": dmg_rec["damage_bbox"],
                    "iou_with_target": dmg_rec["iou_with_target"],
                    **merged_kwargs,
                }
            )
        elif op_name == "black_redaction":
            call_kw = dict(merged_kwargs)
            resolved_bbox, resolved_idx, resolved_field = _resolve_target_bbox(call_kw)
            out, destroyed = black_redaction(
                out, target_bbox=resolved_bbox, seed=op_seed, **call_kw
            )
            all_destroyed.extend(destroyed)
            if resolved_idx is not None and destroyed:
                unreadable_set.add(resolved_idx)
                occlusion_fracs[resolved_idx] = 1.0
            cur_protected = _current_protected()
            if cur_protected is not None and destroyed:
                for p_idx, prect in enumerate(cur_protected):
                    is_unreadable, frac = _is_opaque_destructively_occluded(
                        prect,
                        destroyed,
                        area_threshold=destructive_occlusion_threshold,
                    )
                    if frac > 0.0:
                        occlusion_fracs[p_idx] = max(occlusion_fracs.get(p_idx, 0.0), round(frac, 4))
                    if is_unreadable:
                        unreadable_set.add(p_idx)
            dmg_bbox = _union_bbox(destroyed)
            dmg_rec = _record_damage(
                op=op_name,
                target_field=resolved_field,
                target_bbox=resolved_bbox,
                damage_bbox=dmg_bbox,
                expect_occluded=(
                    resolved_field is not None
                    and resolved_idx is not None
                    and resolved_idx in unreadable_set
                ),
            )
            applied.append(
                {
                    "operator": op_name,
                    "seed": op_seed,
                    "destroyed_bboxes": destroyed,
                    "damage_bbox": dmg_rec["damage_bbox"],
                    "iou_with_target": dmg_rec["iou_with_target"],
                    **merged_kwargs,
                }
            )
        elif op_name == "partial_occlusion":
            call_kw = dict(merged_kwargs)
            resolved_bbox, resolved_idx, resolved_field = _resolve_target_bbox(call_kw)
            out, destroyed = partial_occlusion(
                out, target_bbox=resolved_bbox, seed=op_seed, **call_kw
            )
            all_destroyed.extend(destroyed)
            if resolved_idx is not None and destroyed:
                unreadable_set.add(resolved_idx)
            cur_protected = _current_protected()
            if cur_protected is not None and destroyed:
                for p_idx, prect in enumerate(cur_protected):
                    is_unreadable, frac = _is_opaque_destructively_occluded(
                        prect,
                        destroyed,
                        area_threshold=destructive_occlusion_threshold,
                    )
                    if frac > 0.0:
                        occlusion_fracs[p_idx] = max(occlusion_fracs.get(p_idx, 0.0), round(frac, 4))
                    if is_unreadable:
                        unreadable_set.add(p_idx)
            dmg_bbox = _union_bbox(destroyed)
            dmg_rec = _record_damage(
                op=op_name,
                target_field=resolved_field,
                target_bbox=resolved_bbox,
                damage_bbox=dmg_bbox,
                expect_occluded=(
                    resolved_field is not None
                    and resolved_idx is not None
                    and resolved_idx in unreadable_set
                ),
            )
            applied.append(
                {
                    "operator": op_name,
                    "seed": op_seed,
                    "occluded_bboxes": destroyed,
                    "damage_bbox": dmg_rec["damage_bbox"],
                    "iou_with_target": dmg_rec["iou_with_target"],
                    **merged_kwargs,
                }
            )
        elif op_name == "handwritten_overwrite":
            call_kw = dict(merged_kwargs)
            # Pop ALL alias keys cleanly in precedence order so passing multiple aliases never
            # leaks an unexpected kwarg into handwritten_overwrite().
            corr_candidates = [
                call_kw.pop(k, None)
                for k in ("corrected_text", "new_value", "corrected", "replacement", "text")
            ]
            eff_corr = next(
                (v for v in corr_candidates if v is not None and str(v).strip() != ""),
                None,
            )
            if eff_corr is not None:
                call_kw["corrected_text"] = eff_corr

            orig_candidates = [call_kw.pop(k, None) for k in ("original_text", "original")]
            eff_orig = next((v for v in orig_candidates if v is not None), None)
            if eff_orig is not None:
                call_kw["original_text"] = eff_orig

            color_candidates = [call_kw.pop(k, None) for k in ("ink_color", "color")]
            eff_color = next((v for v in color_candidates if v is not None), None)
            if eff_color is not None:
                call_kw["ink_color"] = eff_color

            resolved_bbox, resolved_idx, resolved_field = _resolve_target_bbox(
                call_kw, strict_field=True, operator_name="handwritten_overwrite"
            )
            # When target_field is omitted on a structured document (field_keys + boxes present),
            # deterministically anchor onto a real surviving field instead of drawing at an
            # unlinked hardcoded box so GT and field_metadata always match the pen override 100%.
            if (
                resolved_idx is None
                and resolved_bbox is None
                and field_keys is not None
                and boxes is not None
            ):
                cur_b = _current_boxes() or []
                surviving_indices = [
                    i
                    for i, fk in enumerate(field_keys)
                    if i < len(cur_b)
                    and i not in unreadable_set
                    and str(fk).strip()
                    and not str(fk).startswith("blk_")
                    and not str(fk).endswith("_flag")
                ]
                if not surviving_indices:
                    raise ImagePerturbationError(
                        "handwritten_overwrite requires a valid surviving target_field on structured documents"
                    )
                preferred_priority = (
                    "grand_total",
                    "subtotal",
                    "tax_amount",
                    "total",
                    "closing_balance",
                    "invoice_number",
                )
                picked_idx: int | None = None
                for pref_key in preferred_priority:
                    if pref_key in key_to_idx and key_to_idx[pref_key] in surviving_indices:
                        picked_idx = key_to_idx[pref_key]
                        break
                if picked_idx is None:
                    numeric_cands = [
                        i
                        for i in surviving_indices
                        if field_values is not None
                        and i < len(field_values)
                        and any(ch.isdigit() for ch in str(field_values[i]))
                    ]
                    pool_cands = numeric_cands or surviving_indices
                    pick_rng = np.random.default_rng(op_seed)
                    picked_idx = int(pool_cands[int(pick_rng.integers(0, len(pool_cands)))])
                resolved_idx = picked_idx
                resolved_field = str(field_keys[picked_idx])
                resolved_bbox = list(cur_b[picked_idx])

            if (
                "original_text" not in call_kw
                and resolved_idx is not None
                and field_values is not None
                and 0 <= resolved_idx < len(field_values)
            ):
                call_kw["original_text"] = str(field_values[resolved_idx])
            if not str(call_kw.get("corrected_text") or "").strip():
                call_kw["corrected_text"] = _derive_realistic_overwrite_text(
                    call_kw.get("original_text"), op_seed
                )
            out, ov_info = handwritten_overwrite(
                out, target_bbox=resolved_bbox, seed=op_seed, **call_kw
            )
            if resolved_idx is not None:
                overwrites[resolved_idx] = dict(ov_info)
            dmg_bbox = _union_bbox([ov_info["target_bbox"], ov_info["written_bbox"]])
            dmg_rec = _record_damage(
                op=op_name,
                target_field=resolved_field,
                target_bbox=resolved_bbox,
                damage_bbox=dmg_bbox,
                expect_occluded=False,
            )
            applied_entry = {
                "operator": op_name,
                "seed": op_seed,
                "overwrite_info": ov_info,
                "damage_bbox": dmg_rec["damage_bbox"],
                "iou_with_target": dmg_rec["iou_with_target"],
                **merged_kwargs,
            }
            if resolved_field is not None:
                applied_entry["target_field"] = resolved_field
            applied.append(applied_entry)
        elif op_name in stamp_ops:
            call_kw = dict(merged_kwargs)
            stamp_text_cands = [
                call_kw.pop(k, None)
                for k in ("text", "label", "stamp_text", "stamp")
            ]
            eff_stamp_text = next(
                (v for v in stamp_text_cands if v is not None and str(v).strip()),
                None,
            )
            if eff_stamp_text is not None:
                call_kw["text"] = str(eff_stamp_text).strip()
            resolved_bbox, _resolved_idx, resolved_field = _resolve_target_bbox(call_kw)
            out, stamp_info = _DOCUMENT_PHOTOMETRIC_FNS[op_name](
                out,
                target_bbox=resolved_bbox,
                return_info=True,
                seed=op_seed,
                **call_kw,
            )
            stamp_bbox = stamp_info["bbox"]
            annotations.append(
                {
                    "key": f"ann_stamp_{len(annotations)}",
                    "role": "annotation",
                    "text": stamp_info["text"],
                    "bbox": list(stamp_bbox),
                    "op": op_name,
                }
            )
            dmg_rec = _record_damage(
                op=op_name,
                target_field=resolved_field,
                target_bbox=resolved_bbox,
                damage_bbox=stamp_bbox,
                expect_occluded=False,
            )
            applied.append(
                {
                    "operator": op_name,
                    "seed": op_seed,
                    "stamp_text": stamp_info["text"],
                    "damage_bbox": dmg_rec["damage_bbox"],
                    "iou_with_target": dmg_rec["iou_with_target"],
                    **merged_kwargs,
                }
            )
        else:
            call_kw = dict(merged_kwargs)
            if op_name == "coffee_stain":
                resolved_bbox, _resolved_idx, resolved_field = _resolve_target_bbox(call_kw)
                if resolved_bbox is not None and "position" not in call_kw:
                    cx_norm = 0.5 * (resolved_bbox[0] + resolved_bbox[2]) / float(max(w, 1))
                    cy_norm = 0.5 * (resolved_bbox[1] + resolved_bbox[3]) / float(max(h, 1))
                    call_kw["position"] = (
                        float(np.clip(cx_norm, 0.0, 1.0)),
                        float(np.clip(cy_norm, 0.0, 1.0)),
                    )
                out = _DOCUMENT_PHOTOMETRIC_FNS[op_name](out, seed=op_seed, **call_kw)
                px_n, py_n = _resolve_normalized_position(call_kw.get("position", (0.65, 0.35)))
                rad_frac = float(np.clip(float(call_kw.get("radius", 0.1)), 0.01, 0.5))
                rad_px = max(4.0, rad_frac * float(min(w, h)))
                # Cover angular harmonic rim excursion (~1.193 * base_r in coffee_stain).
                rim_rad_px = 1.20 * rad_px
                stain_box = [
                    max(0.0, px_n * float(w) - rim_rad_px),
                    max(0.0, py_n * float(h) - rim_rad_px),
                    min(float(w), px_n * float(w) + rim_rad_px),
                    min(float(h), py_n * float(h) + rim_rad_px),
                ]
                dmg_rec = _record_damage(
                    op=op_name,
                    target_field=resolved_field,
                    target_bbox=resolved_bbox,
                    damage_bbox=stain_box,
                    expect_occluded=False,
                )
                applied.append(
                    {
                        "operator": op_name,
                        "seed": op_seed,
                        "radius_fraction": rad_frac,
                        "damage_bbox": dmg_rec["damage_bbox"],
                        "iou_with_target": dmg_rec["iou_with_target"],
                        **call_kw,
                    }
                )
                continue
            elif op_name == "heavy_blur":
                # Keep stacked low_dpi/resolution_drop + heavy_blur human-legible regardless of order.
                raw_kr = call_kw.pop("kernel_radius", None)
                raw_rad = call_kw.pop("radius", None)
                raw_sig = call_kw.pop("sigma", None)
                eff_r = next((v for v in (raw_kr, raw_rad, raw_sig) if v is not None), None)
                if has_low_res:
                    cur_r = float(eff_r) if eff_r is not None else 1.45
                    call_kw["kernel_radius"] = min(cur_r, 1.05)
                elif eff_r is not None:
                    call_kw["kernel_radius"] = eff_r
            elif op_name == "low_dpi":
                raw_scale = call_kw.pop("scale", None)
                raw_dpi = call_kw.pop("dpi", None)
                if raw_scale is not None:
                    call_kw["scale"] = float(raw_scale)
                elif raw_dpi is not None:
                    call_kw["scale"] = float(np.clip(float(raw_dpi) / 180.0, 0.48, 0.85))
            out = _DOCUMENT_PHOTOMETRIC_FNS[op_name](
                out, seed=op_seed, **call_kw
            )
            applied.append({"operator": op_name, "seed": op_seed, **call_kw})

    # Re-evaluate cumulative destructive union overlap after all operators complete.
    if protected_rects is not None and all_destroyed:
        final_protected = transform_boxes_homography(
            protected_rects, h_total, image_size=(w, h)
        )
        for p_idx, prect in enumerate(final_protected):
            is_unreadable, frac = _is_opaque_destructively_occluded(
                prect,
                all_destroyed,
                area_threshold=destructive_occlusion_threshold,
            )
            if frac > 0.0:
                occlusion_fracs[p_idx] = max(occlusion_fracs.get(p_idx, 0.0), round(frac, 4))
            if is_unreadable:
                unreadable_set.add(p_idx)

    out_boxes = (
        transform_boxes_homography(boxes, h_total, image_size=(w, h))
        if boxes is not None
        else []
    )
    return DocumentPerturbResult(
        raster=out,
        homography=h_total,
        boxes=out_boxes,
        operators_applied=applied,
        unreadable_rect_indices=sorted(unreadable_set),
        seed=seed,
        destroyed_bboxes=all_destroyed,
        occlusion_fractions=occlusion_fracs,
        handwritten_overwrites=overwrites,
        damage_records=damage_records,
        annotations=annotations,
    )
