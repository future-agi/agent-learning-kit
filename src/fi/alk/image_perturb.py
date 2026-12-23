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

from dataclasses import dataclass
import importlib
import io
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


def blur(raster: np.ndarray, *, kernel_radius: int = 1, seed: int = 0) -> np.ndarray:
    """Separable box-kernel blur as a numpy stride convolution (no scipy). A box
    average over a ``(2*kernel_radius+1)`` window, applied separably across rows
    then columns with edge replication. Deterministic (no rng draw); the ``seed``
    is accepted for a uniform operator signature."""

    arr = _require_raster(raster, where="blur").astype(np.float64)
    radius = max(int(kernel_radius), 0)
    if radius == 0:
        return arr.astype(np.uint8)
    width = 2 * radius + 1

    def _box_axis(data: np.ndarray, axis: int) -> np.ndarray:
        padded = np.pad(
            data,
            [(radius, radius) if a == axis else (0, 0) for a in range(data.ndim)],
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
)

DOCUMENT_SCAN_OPERATORS: tuple[str, ...] = (
    *DOCUMENT_SCAN_GEOMETRIC_OPERATORS,
    *DOCUMENT_SCAN_PHOTOMETRIC_OPERATORS,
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


@dataclass(frozen=True)
class DocumentPerturbResult:
    """Structured result of ``apply_document_scan_perturbations``."""

    raster: np.ndarray
    homography: np.ndarray
    boxes: list[list[float]]
    operators_applied: list[dict[str, Any]]
    unreadable_rect_indices: list[int]
    seed: int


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
    max_deg: float = 4.0,
    seed: int = 0,
    fill: int | float | Sequence[int | float] = 248,
) -> tuple[np.ndarray, np.ndarray]:
    """Rotate a scanned document around its geometric center ``(W/2, H/2)``.

    Returns ``(warped_raster, homography)`` where ``homography`` maps input pixel
    coordinates ``(x, y, 1)`` to output coordinates ``(x', y', 1)``.
    """

    arr = _require_raster(raster, where="rotate_skew")
    if angle_deg is None:
        bound = abs(float(max_deg))
        if bound == 0.0:
            angle = 0.0
        else:
            rng = np.random.default_rng(seed)
            angle = float(rng.uniform(-bound, bound))
    else:
        angle = float(angle_deg)

    if angle == 0.0:
        return arr.copy(), np.eye(3, dtype=np.float64)

    h, w, _ = arr.shape
    cx = w / 2.0
    cy = h / 2.0
    rad = np.deg2rad(angle)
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
    axis: str = "horizontal",
    intensity: float = 0.25,
    seed: int = 0,
) -> tuple[np.ndarray, np.ndarray]:
    """Simulate a paper fold crease with realistic shadow/highlight shading.

    Returns ``(creased_raster, np.eye(3, dtype=np.float64))`` so box coordinates
    remain exact with zero geometric drift.
    """

    arr = _require_raster(raster, where="fold_crease").astype(np.float64)
    if axis not in ("horizontal", "vertical"):
        raise ImagePerturbationError(
            f"fold_crease axis must be 'horizontal' or 'vertical'; got {axis!r}"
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

    if axis == "horizontal":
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


_DOCUMENT_GEOMETRIC_FNS = {
    "rotate_skew": rotate_skew,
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
}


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
    if isinstance(item, Mapping) and isinstance(item.get("operator"), str):
        op_name = str(item["operator"])
        kwargs = {k: v for k, v in item.items() if k != "operator"}
        return op_name, kwargs
    raise ImagePerturbationError(
        f"invalid document scan operator spec {item!r}; expected operator name, "
        "(name, kwargs) tuple, or {'operator': name, ...} mapping"
    )


def apply_document_scan_perturbations(
    raster: np.ndarray,
    *,
    profile: str | None = None,
    operators: Sequence[str | tuple[str, Mapping[str, Any]] | Mapping[str, Any]] | None = None,
    boxes: Sequence[Sequence[float]] | None = None,
    protected_rects: Sequence[Sequence[float]] | None = None,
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
    """

    out = _require_raster(raster, where="apply_document_scan_perturbations").copy()
    h, w, _ = out.shape
    steps: list[tuple[str, dict[str, Any]]] = []

    if profile is not None:
        if profile not in DOCUMENT_SCAN_PROFILES:
            raise ImagePerturbationError(
                f"unknown document scan profile {profile!r}; "
                f"expected one of {tuple(DOCUMENT_SCAN_PROFILES.keys())}"
            )
        for op_name, op_kwargs in DOCUMENT_SCAN_PROFILES[profile]:
            steps.append((op_name, dict(op_kwargs)))

    if operators is not None:
        for item in operators:
            steps.append(_parse_operator_spec(item))

    override_params = dict(params or {})
    h_total = np.eye(3, dtype=np.float64)
    applied: list[dict[str, Any]] = []
    unreadable_set: set[int] = set()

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
            applied.append({"operator": op_name, "seed": op_seed, **merged_kwargs})
        elif op_name == "occlusion":
            cur_protected = (
                transform_boxes_homography(
                    protected_rects, h_total, image_size=(w, h)
                )
                if protected_rects is not None
                else None
            )
            out, hit_indices, rect = _apply_protected_occlusion(
                out,
                seed=op_seed,
                protected_rects=cur_protected,
                **merged_kwargs,
            )
            unreadable_set.update(hit_indices)
            record: dict[str, Any] = {
                "operator": op_name,
                "seed": op_seed,
                **merged_kwargs,
            }
            if rect is not None:
                record["rect"] = rect
            applied.append(record)
        else:
            out = _DOCUMENT_PHOTOMETRIC_FNS[op_name](
                out, seed=op_seed, **merged_kwargs
            )
            applied.append({"operator": op_name, "seed": op_seed, **merged_kwargs})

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
    )
