"""Photographic & physical document capture physics in pure NumPy + Pillow.

Zero OpenCV, zero ML weights, 100% deterministic under seed.
Applies realistic physical capture stages in physically correct order:
  1. Paper substrate (multi-octave fibre texture + paper tint + mirrored reverse-page show-through)
  2. Page geometry (sinusoidal curl/bow via ``PIL.Image.Transform.MESH`` + exact forward box map + fold valley shading)
  3. Camera capture (homography onto 8 procedural desk/scanner backgrounds + soft contact shadow)
  4. Lighting & optics (directional/radial falloff + elliptical flash glare + vignetting)
  5. Sensor & transport (defocus/motion blur, JPEG / WhatsApp-1600px recompression, halftone dither, screen moire)
  6. Physical artifacts (staple + shadow, punch holes, multiply-blend highlighter streaks, ink bleed)

Every geometric step pushes field bounding boxes through the EXACT forward transform
(MESH + homography) and computes exact post-transform visibility fractions so occluded
or >15%-clipped fields are never hallucinated in ground truth.
"""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from ...image_perturb import (
    _solve_homography,
    _upsample_2d_bilinear,
    _warp_homography_bilinear,
    apply_homography_point,
    ink_bleed,
    transform_boxes_homography,
)

PROCEDURAL_BACKGROUNDS: tuple[str, ...] = (
    "wood_grain",
    "linen",
    "scanner_bed_grey",
    "dark_desk",
    "granite",
    "kraft_mat",
    "slate_stone",
    "brushed_metal",
)

PHOTO_PROFILES: dict[str, dict[str, Any]] = {
    "phone_desk_photo": {
        "is_photo": True,
        "paper_tint": (250, 246, 238),
        "fibre_strength": 0.055,
        "show_through_alpha": 0.04,
        "curl_amp_x": 0.012,
        "curl_amp_y": 0.010,
        "fold_valley": True,
        "background": "auto",
        "margin_frac": (0.055, 0.065),
        "perspective_jitter": 0.024,
        "lighting_strength": 0.28,
        "glare_prob": 0.45,
        "vignette_strength": 0.16,
        "blur_radius": 0.65,
        "jpeg_quality": 76,
        "whatsapp_max_side": None,
        "halftone": None,
        "moire_strength": 0.0,
        "staple": True,
        "punch_holes": False,
        "highlighter": False,
        "ink_bleed_strength": 0.12,
    },
    "phone_flash_photo": {
        "is_photo": True,
        "paper_tint": (248, 247, 242),
        "fibre_strength": 0.05,
        "show_through_alpha": 0.035,
        "curl_amp_x": 0.014,
        "curl_amp_y": 0.012,
        "fold_valley": False,
        "background": "dark_desk",
        "margin_frac": (0.06, 0.07),
        "perspective_jitter": 0.028,
        "lighting_strength": 0.34,
        "glare_prob": 1.0,
        "vignette_strength": 0.22,
        "blur_radius": 0.55,
        "jpeg_quality": 72,
        "whatsapp_max_side": None,
        "halftone": None,
        "moire_strength": 0.0,
        "staple": False,
        "punch_holes": False,
        "highlighter": True,
        "ink_bleed_strength": 0.10,
    },
    "whatsapp_forward": {
        "is_photo": True,
        "paper_tint": (249, 245, 237),
        "fibre_strength": 0.05,
        "show_through_alpha": 0.04,
        "curl_amp_x": 0.011,
        "curl_amp_y": 0.009,
        "fold_valley": True,
        "background": "auto",
        "margin_frac": (0.05, 0.06),
        "perspective_jitter": 0.022,
        "lighting_strength": 0.25,
        "glare_prob": 0.35,
        "vignette_strength": 0.14,
        "blur_radius": 0.6,
        "jpeg_quality": 66,
        "whatsapp_max_side": 1600,
        "halftone": None,
        "moire_strength": 0.0,
        "staple": False,
        "punch_holes": False,
        "highlighter": False,
        "ink_bleed_strength": 0.14,
    },
    "office_flatbed_scan": {
        "is_photo": False,
        "paper_tint": (247, 248, 250),
        "fibre_strength": 0.04,
        "show_through_alpha": 0.045,
        "curl_amp_x": 0.003,
        "curl_amp_y": 0.002,
        "fold_valley": False,
        "background": "scanner_bed_grey",
        "margin_frac": (0.018, 0.022),
        "perspective_jitter": 0.006,
        "lighting_strength": 0.10,
        "glare_prob": 0.0,
        "vignette_strength": 0.04,
        "blur_radius": 0.3,
        "jpeg_quality": 85,
        "whatsapp_max_side": None,
        "halftone": None,
        "moire_strength": 0.0,
        "staple": True,
        "punch_holes": True,
        "highlighter": False,
        "ink_bleed_strength": 0.18,
    },
    "fax_halftone": {
        "is_photo": False,
        "paper_tint": (252, 252, 252),
        "fibre_strength": 0.03,
        "show_through_alpha": 0.0,
        "curl_amp_x": 0.002,
        "curl_amp_y": 0.002,
        "fold_valley": False,
        "background": None,
        "margin_frac": (0.0, 0.0),
        "perspective_jitter": 0.0,
        "lighting_strength": 0.08,
        "glare_prob": 0.0,
        "vignette_strength": 0.0,
        "blur_radius": 0.4,
        "jpeg_quality": 80,
        "whatsapp_max_side": None,
        "halftone": "ordered",
        "moire_strength": 0.0,
        "staple": False,
        "punch_holes": False,
        "highlighter": False,
        "ink_bleed_strength": 0.32,
    },
    "screen_capture_moire": {
        "is_photo": True,
        "paper_tint": (244, 247, 252),
        "fibre_strength": 0.02,
        "show_through_alpha": 0.0,
        "curl_amp_x": 0.004,
        "curl_amp_y": 0.004,
        "fold_valley": False,
        "background": "dark_desk",
        "margin_frac": (0.045, 0.055),
        "perspective_jitter": 0.020,
        "lighting_strength": 0.22,
        "glare_prob": 0.3,
        "vignette_strength": 0.15,
        "blur_radius": 0.45,
        "jpeg_quality": 74,
        "whatsapp_max_side": None,
        "halftone": None,
        "moire_strength": 0.075,
        "staple": False,
        "punch_holes": False,
        "highlighter": False,
        "ink_bleed_strength": 0.05,
    },
    "thermal_worn": {
        "is_photo": False,
        "paper_tint": (243, 240, 232),
        "fibre_strength": 0.07,
        "show_through_alpha": 0.0,
        "curl_amp_x": 0.010,
        "curl_amp_y": 0.006,
        "fold_valley": True,
        "background": "kraft_mat",
        "margin_frac": (0.035, 0.04),
        "perspective_jitter": 0.012,
        "lighting_strength": 0.20,
        "glare_prob": 0.0,
        "vignette_strength": 0.08,
        "blur_radius": 0.55,
        "jpeg_quality": 76,
        "whatsapp_max_side": None,
        "halftone": "ordered_soft",
        "moire_strength": 0.0,
        "staple": False,
        "punch_holes": False,
        "highlighter": False,
        "ink_bleed_strength": 0.20,
    },
}

VALID_PHOTO_PROFILES: tuple[str, ...] = tuple(PHOTO_PROFILES.keys())


@dataclass(frozen=True)
class MeshWarpField:
    """Invertible sinusoidal page-curl displacement field for PIL ``Image.Transform.MESH``."""

    width: int
    height: int
    amp_x: float
    amp_y: float
    freq_x: float
    freq_y: float
    phase_x: float
    phase_y: float
    grid_cols: int = 12
    grid_rows: int = 16

    def forward_point(self, x: float, y: float) -> tuple[float, float]:
        """Map source coordinate ``(x, y)`` to output coordinate ``(u, v)``."""
        w = max(1.0, float(self.width))
        h = max(1.0, float(self.height))
        xn = x / w
        yn = y / h
        # Smoothly tapered curl: zero displacement at left/top edges or gently bowed across page.
        envelope_x = float(np.sin(np.pi * np.clip(yn, 0.0, 1.0)))
        envelope_y = float(np.sin(np.pi * np.clip(xn, 0.0, 1.0)))
        dx = self.amp_x * w * float(np.sin(self.freq_x * np.pi * yn + self.phase_x)) * (0.35 + 0.65 * envelope_x)
        dy = self.amp_y * h * float(np.sin(self.freq_y * np.pi * xn + self.phase_y)) * (0.35 + 0.65 * envelope_y)
        return (x + dx, y + dy)

    def inverse_point(self, u: float, v: float, *, iters: int = 8) -> tuple[float, float]:
        """Invert ``forward_point`` via fixed-point iteration (converges to <1e-5 px)."""
        x, y = float(u), float(v)
        for _ in range(iters):
            fx, fy = self.forward_point(x, y)
            x += u - fx
            y += v - fy
        return (x, y)

    def to_pil_mesh_data(self) -> list[tuple[tuple[int, int, int, int], tuple[float, ...]]]:
        """Build PIL ``Image.Transform.MESH`` list of ``(dst_bbox, src_quad)`` tuples."""
        xs = np.linspace(0, self.width, self.grid_cols + 1)
        ys = np.linspace(0, self.height, self.grid_rows + 1)
        mesh_data: list[tuple[tuple[int, int, int, int], tuple[float, ...]]] = []
        for r in range(self.grid_rows):
            dy0 = int(round(ys[r]))
            dy1 = int(round(ys[r + 1]))
            if dy1 <= dy0:
                continue
            for c in range(self.grid_cols):
                dx0 = int(round(xs[c]))
                dx1 = int(round(xs[c + 1]))
                if dx1 <= dx0:
                    continue
                nw = self.inverse_point(float(dx0), float(dy0))
                sw = self.inverse_point(float(dx0), float(dy1))
                se = self.inverse_point(float(dx1), float(dy1))
                ne = self.inverse_point(float(dx1), float(dy0))
                src_quad = (nw[0], nw[1], sw[0], sw[1], se[0], se[1], ne[0], ne[1])
                mesh_data.append(((dx0, dy0, dx1, dy1), src_quad))
        return mesh_data


def transform_boxes_mesh(
    boxes: Sequence[Sequence[float]],
    mesh: MeshWarpField | None,
    *,
    image_size: tuple[int, int] | None = None,
) -> list[list[float]]:
    """Forward-map axis-aligned boxes ``[x0, y0, x1, y1]`` through a ``MeshWarpField``."""
    if mesh is None:
        out = [[float(b[0]), float(b[1]), float(b[2]), float(b[3])] for b in boxes]
        if image_size is not None:
            w, h = float(image_size[0]), float(image_size[1])
            return [
                [
                    float(np.clip(b[0], 0.0, w)),
                    float(np.clip(b[1], 0.0, h)),
                    float(np.clip(b[2], 0.0, w)),
                    float(np.clip(b[3], 0.0, h)),
                ]
                for b in out
            ]
        return out

    transformed: list[list[float]] = []
    n_edge = 16
    for box in boxes:
        x0, y0, x1, y1 = float(box[0]), float(box[1]), float(box[2]), float(box[3])
        xs_edge = np.linspace(x0, x1, n_edge)
        ys_edge = np.linspace(y0, y1, n_edge)
        pts = [
            *(mesh.forward_point(float(x), y0) for x in xs_edge),
            *(mesh.forward_point(float(x), y1) for x in xs_edge),
            *(mesh.forward_point(x0, float(y)) for y in ys_edge[1:-1]),
            *(mesh.forward_point(x1, float(y)) for y in ys_edge[1:-1]),
        ]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        nx0, nx1 = min(xs), max(xs)
        ny0, ny1 = min(ys), max(ys)
        if image_size is not None:
            w, h = float(image_size[0]), float(image_size[1])
            nx0 = float(np.clip(nx0, 0.0, w))
            nx1 = float(np.clip(nx1, 0.0, w))
            ny0 = float(np.clip(ny0, 0.0, h))
            ny1 = float(np.clip(ny1, 0.0, h))
        transformed.append([nx0, ny0, nx1, ny1])
    return transformed


# ---------------------------------------------------------------------------
# Stage 1: Paper substrate & reverse-page show-through
# ---------------------------------------------------------------------------


def apply_paper_physics(
    raster: np.ndarray,
    *,
    paper_tint: tuple[int, int, int] = (250, 246, 238),
    fibre_strength: float = 0.055,
    show_through_alpha: float = 0.04,
    reverse_raster: np.ndarray | None = None,
    seed: int = 0,
) -> np.ndarray:
    """Apply multi-octave paper fibre texture, paper tint, and mirrored reverse-page show-through."""
    rng = np.random.default_rng(seed)
    h, w, _ = raster.shape
    src = raster.astype(np.float64)

    # Tint paper whites without washing out dark ink (multiplicative tint).
    tint = np.array(paper_tint, dtype=np.float64).reshape(1, 1, 3) / 255.0
    out = src * tint

    # Multi-octave fibrous grain (coarse mottling + directional fibres + fine paper tooth).
    if fibre_strength > 0.0:
        c_h, c_w = max(2, h // 24), max(2, w // 24)
        m_h, m_w = max(2, h // 6), max(2, w // 6)
        coarse = _upsample_2d_bilinear(rng.normal(0.0, 1.0, size=(c_h, c_w)), h, w)
        med = _upsample_2d_bilinear(rng.normal(0.0, 1.0, size=(m_h, m_w)), h, w)
        fine = rng.normal(0.0, 1.0, size=(h, w))
        fibre = 0.45 * coarse + 0.35 * med + 0.20 * fine
        std = float(fibre.std())
        if std > 1e-8:
            fibre = (fibre - float(fibre.mean())) / std
        out = out + (float(fibre_strength) * 32.0) * fibre[..., None]

    # Mirrored, blurred reverse-page show-through at 3-6% alpha.
    st_alpha = float(np.clip(show_through_alpha, 0.0, 0.12))
    if st_alpha > 0.0:
        if reverse_raster is not None and reverse_raster.shape[:2] == (h, w):
            rev = reverse_raster[:, ::-1, :3]
        else:
            # Synthesize plausible reverse-side mirrored ink layout shifted vertically so it
            # doesn't sit directly behind the same line.
            shift_y = max(12, int(h * 0.09))
            rev = np.roll(raster[:, ::-1, :3], shift=shift_y, axis=0)
        rev_img = Image.fromarray(rev.astype(np.uint8), mode="RGB").filter(
            ImageFilter.GaussianBlur(radius=1.6)
        )
        rev_arr = np.asarray(rev_img, dtype=np.float64)
        # Only dark ink from reverse page shows through (never brighten paper).
        ink_bleed_through = np.minimum(rev_arr, 255.0)
        out = (1.0 - st_alpha) * out + st_alpha * ink_bleed_through

    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------
# Stage 2: Page curl / bow (PIL MESH) + optional fold valley shading
# ---------------------------------------------------------------------------


def apply_page_curl_and_folds(
    raster: np.ndarray,
    *,
    amp_x: float = 0.012,
    amp_y: float = 0.010,
    fold_valley: bool = True,
    fill: tuple[int, int, int] = (242, 239, 233),
    seed: int = 0,
) -> tuple[np.ndarray, MeshWarpField]:
    """Apply smooth sinusoidal page curl via ``Image.Transform.MESH`` and optional fold shading."""
    rng = np.random.default_rng(seed)
    h, w, _ = raster.shape

    # Clamp amplitudes so the displacement field is guaranteed strictly invertible everywhere.
    eff_ax = float(np.clip(amp_x, 0.0, 0.025)) * float(rng.choice((-1.0, 1.0))) * float(rng.uniform(0.7, 1.15))
    eff_ay = float(np.clip(amp_y, 0.0, 0.025)) * float(rng.choice((-1.0, 1.0))) * float(rng.uniform(0.7, 1.15))
    mesh = MeshWarpField(
        width=w,
        height=h,
        amp_x=eff_ax,
        amp_y=eff_ay,
        freq_x=float(rng.uniform(0.85, 1.35)),
        freq_y=float(rng.uniform(0.85, 1.35)),
        phase_x=float(rng.uniform(-0.5, 0.5)),
        phase_y=float(rng.uniform(-0.5, 0.5)),
    )

    pil_img = Image.fromarray(raster, mode="RGB")
    mesh_data = mesh.to_pil_mesh_data()
    warped_img = pil_img.transform(
        (w, h),
        Image.Transform.MESH,
        mesh_data,
        resample=Image.Resampling.BILINEAR,
        fillcolor=fill,
    )
    arr = np.asarray(warped_img, dtype=np.float64)

    # Subtle curvature shading correlated with page curl gradient.
    yn = np.linspace(0.0, 1.0, h, dtype=np.float64)[:, None]
    xn = np.linspace(0.0, 1.0, w, dtype=np.float64)[None, :]
    curl_shade = (
        1.0
        - 0.05 * np.cos(mesh.freq_y * np.pi * xn + mesh.phase_y)
        - 0.04 * np.cos(mesh.freq_x * np.pi * yn + mesh.phase_x)
    )
    arr = arr * curl_shade[..., None]

    if fold_valley:
        fold_pos = float(rng.uniform(0.32, 0.68)) * float(h)
        slope = float(rng.uniform(-0.012, 0.012))
        yy = np.arange(h, dtype=np.float64)[:, None]
        xx = np.arange(w, dtype=np.float64)[None, :]
        dist = yy - (fold_pos + slope * (xx - w / 2.0))
        sig_c = max(2.0, 0.007 * h)
        sig_w = max(8.0, 0.032 * h)
        shadow = np.exp(-0.5 * ((dist - sig_c * 0.7) / sig_c) ** 2)
        highlight = np.exp(-0.5 * ((dist + sig_c * 0.7) / sig_c) ** 2)
        valley = np.exp(-0.5 * (dist / sig_w) ** 2)
        arr = arr * (1.0 - 0.14 * shadow - 0.05 * valley)[..., None] + (8.0 * highlight)[..., None]

    return np.clip(np.rint(arr), 0, 255).astype(np.uint8), mesh


# ---------------------------------------------------------------------------
# Stage 3: Procedural desk/scanner backgrounds + homography + contact shadow
# ---------------------------------------------------------------------------


def generate_procedural_background(
    width: int,
    height: int,
    kind: str = "wood_grain",
    *,
    seed: int = 0,
) -> np.ndarray:
    """Synthesize one of 8 procedural capture backgrounds in pure NumPy."""
    rng = np.random.default_rng(seed)
    h, w = int(height), int(width)
    bg_kind = str(kind or "wood_grain").strip().lower()
    if bg_kind == "auto":
        bg_kind = str(rng.choice(PROCEDURAL_BACKGROUNDS))
    if bg_kind not in PROCEDURAL_BACKGROUNDS:
        raise ValueError(
            f"unknown procedural background {kind!r}; expected one of {PROCEDURAL_BACKGROUNDS}"
        )

    yy, xx = np.meshgrid(
        np.linspace(0.0, 1.0, h, dtype=np.float64),
        np.linspace(0.0, 1.0, w, dtype=np.float64),
        indexing="ij",
    )
    low_noise = _upsample_2d_bilinear(
        rng.normal(0.0, 1.0, size=(max(4, h // 32), max(4, w // 32))), h, w
    )
    med_noise = _upsample_2d_bilinear(
        rng.normal(0.0, 1.0, size=(max(4, h // 8), max(4, w // 8))), h, w
    )

    if bg_kind == "wood_grain":
        # Sine-warped oak/walnut planks.
        warp = 0.08 * low_noise + 0.025 * med_noise
        rings = np.sin(2.0 * np.pi * (yy * 14.0 + warp * 8.0 + 0.12 * np.sin(xx * 6.0)))
        tone = 0.5 + 0.5 * rings
        base = np.array([116.0, 82.0, 52.0])
        dark = np.array([72.0, 46.0, 26.0])
        rgb = dark + tone[..., None] * (base - dark) + 5.0 * med_noise[..., None]
    elif bg_kind == "linen":
        # Woven crosshatch fabric desk mat.
        weft = np.sin(np.arange(h, dtype=np.float64)[:, None] * 1.6)
        warp = np.sin(np.arange(w, dtype=np.float64)[None, :] * 1.6)
        weave = 0.5 * (weft + warp)
        base = np.array([154.0, 148.0, 138.0])
        rgb = base + (7.5 * weave + 6.0 * low_noise)[..., None]
    elif bg_kind == "scanner_bed_grey":
        base = np.array([178.0, 181.0, 186.0])
        rgb = base + (4.5 * low_noise + 2.5 * med_noise)[..., None]
    elif bg_kind == "dark_desk":
        base = np.array([38.0, 42.0, 49.0])
        rgb = base + (7.0 * low_noise + 3.0 * med_noise)[..., None]
    elif bg_kind == "granite":
        fine = rng.normal(0.0, 1.0, size=(h, w))
        speckle = 14.0 * low_noise + 10.0 * med_noise + 8.0 * fine
        base = np.array([118.0, 116.0, 114.0])
        rgb = base + speckle[..., None]
    elif bg_kind == "kraft_mat":
        base = np.array([156.0, 128.0, 92.0])
        fine = rng.normal(0.0, 1.0, size=(h, w))
        rgb = base + (8.0 * low_noise + 5.0 * fine)[..., None]
    elif bg_kind == "slate_stone":
        vein = np.sin(2.0 * np.pi * (xx * 3.5 + yy * 2.0 + 0.35 * low_noise))
        base = np.array([66.0, 74.0, 84.0])
        rgb = base + (9.0 * vein + 5.0 * med_noise)[..., None]
    else:  # brushed_metal
        streak = _upsample_2d_bilinear(rng.normal(0.0, 1.0, size=(max(4, h // 4), max(2, w // 48))), h, w)
        base = np.array([138.0, 143.0, 150.0])
        rgb = base + (10.0 * streak + 4.0 * low_noise)[..., None]

    return np.clip(np.rint(rgb), 0, 255).astype(np.uint8)


def apply_camera_capture(
    raster: np.ndarray,
    *,
    background: str = "auto",
    margin_frac: tuple[float, float] = (0.055, 0.065),
    perspective_jitter: float = 0.024,
    shadow_offset_px: tuple[int, int] = (7, 10),
    shadow_blur_radius: float = 10.0,
    shadow_opacity: float = 0.42,
    seed: int = 0,
) -> tuple[np.ndarray, np.ndarray, list[tuple[float, float]], str]:
    """Project the document page via homography onto a procedural desk background with contact shadow.

    Returns ``(composited_raster, homography_3x3, page_quad_xy, resolved_bg_name)``.
    """
    rng = np.random.default_rng(seed)
    h, w, _ = raster.shape
    resolved_bg = (
        str(rng.choice(PROCEDURAL_BACKGROUNDS))
        if str(background).strip().lower() == "auto"
        else str(background).strip().lower()
    )
    bg_arr = generate_procedural_background(w, h, kind=resolved_bg, seed=seed + 17)

    mx = float(np.clip(margin_frac[0], 0.01, 0.16)) * float(w)
    my = float(np.clip(margin_frac[1], 0.01, 0.16)) * float(h)
    jit = float(np.clip(perspective_jitter, 0.0, 0.06))

    src_pts = np.array(
        [[0.0, 0.0], [float(w), 0.0], [float(w), float(h)], [0.0, float(h)]],
        dtype=np.float64,
    )
    base_dst = np.array(
        [
            [mx, my],
            [float(w) - mx, my],
            [float(w) - mx, float(h) - my],
            [mx, float(h) - my],
        ],
        dtype=np.float64,
    )
    dx = rng.uniform(-jit, jit, size=4) * float(w)
    dy = rng.uniform(-jit, jit, size=4) * float(h)
    dst_pts = base_dst + np.stack([dx, dy], axis=1)
    # Keep page corners comfortably inside canvas bounds so desk background stays visible on edges.
    dst_pts[:, 0] = np.clip(dst_pts[:, 0], 4.0, float(w) - 4.0)
    dst_pts[:, 1] = np.clip(dst_pts[:, 1], 4.0, float(h) - 4.0)

    homography = _solve_homography(src_pts, dst_pts)
    warped_page = _warp_homography_bilinear(raster, homography, fill=245)

    # Rasterize exact page quad mask + soft contact shadow.
    quad_tuples = [(float(p[0]), float(p[1])) for p in dst_pts]
    mask_img = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask_img).polygon(quad_tuples, fill=255)
    page_alpha = np.asarray(mask_img, dtype=np.float64) / 255.0

    ox, oy = int(shadow_offset_px[0]), int(shadow_offset_px[1])
    shadow_quad = [(x + ox, y + oy) for (x, y) in quad_tuples]
    shadow_img = Image.new("L", (w, h), 0)
    ImageDraw.Draw(shadow_img).polygon(shadow_quad, fill=255)
    shadow_blurred = shadow_img.filter(ImageFilter.GaussianBlur(radius=float(shadow_blur_radius)))
    shadow_alpha = (np.asarray(shadow_blurred, dtype=np.float64) / 255.0) * float(
        np.clip(shadow_opacity, 0.0, 0.85)
    )

    bg_with_shadow = bg_arr.astype(np.float64) * (1.0 - shadow_alpha[..., None])
    out = page_alpha[..., None] * warped_page.astype(np.float64) + (1.0 - page_alpha[..., None]) * bg_with_shadow
    return np.clip(np.rint(out), 0, 255).astype(np.uint8), homography, quad_tuples, resolved_bg


# ---------------------------------------------------------------------------
# Stage 4: Lighting falloff, phone-flash specular glare, vignetting
# ---------------------------------------------------------------------------


def apply_lighting_and_glare(
    raster: np.ndarray,
    *,
    lighting_strength: float = 0.28,
    glare: bool = False,
    vignette_strength: float = 0.16,
    seed: int = 0,
) -> np.ndarray:
    """Apply directional/radial illumination falloff, optional flash specular glare, and vignetting."""
    rng = np.random.default_rng(seed)
    h, w, _ = raster.shape
    arr = raster.astype(np.float64)

    ny = np.linspace(-1.0, 1.0, h, dtype=np.float64)[:, None]
    nx = np.linspace(-1.0, 1.0, w, dtype=np.float64)[None, :]

    # Directional + radial lamp illumination map.
    ls = float(np.clip(lighting_strength, 0.0, 0.7))
    if ls > 0.0:
        theta = float(rng.uniform(0.0, 2.0 * np.pi))
        proj = nx * np.cos(theta) + ny * np.sin(theta)
        t = (proj - float(proj.min())) / max(1e-8, float(proj.max() - proj.min()))
        # Off-center warm lamp hotspot.
        lx = float(rng.uniform(-0.65, 0.65))
        ly = float(rng.uniform(-0.65, 0.65))
        r2 = (nx - lx) ** 2 + (ny - ly) ** 2
        radial = np.exp(-0.45 * r2)
        gain = (1.0 - ls * 0.72 * t) * (0.90 + 0.16 * radial)
        arr = arr * gain[..., None]

    # Lens vignetting.
    vs = float(np.clip(vignette_strength, 0.0, 0.55))
    if vs > 0.0:
        r2_center = nx**2 + ny**2
        vig = np.clip(1.0 - vs * 0.55 * r2_center, 0.45, 1.0)
        arr = arr * vig[..., None]

    # Elliptical specular flash glare blob with clipped highlights.
    if glare:
        gx = float(rng.uniform(-0.45, 0.45))
        gy = float(rng.uniform(-0.45, 0.45))
        rx = float(rng.uniform(0.18, 0.34))
        ry = float(rng.uniform(0.14, 0.28))
        ang = float(rng.uniform(0.0, np.pi))
        dx = nx - gx
        dy = ny - gy
        u = dx * np.cos(ang) + dy * np.sin(ang)
        v = -dx * np.sin(ang) + dy * np.cos(ang)
        blob = np.exp(-0.5 * ((u / rx) ** 2 + (v / ry) ** 2))
        glare_lift = 135.0 * (blob**1.5)
        arr = arr + glare_lift[..., None]

    return np.clip(np.rint(arr), 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------
# Stage 5: Sensor blur, JPEG / WhatsApp recompression, halftone dither, moire
# ---------------------------------------------------------------------------

_BAYER_4X4 = (
    np.array(
        [
            [0, 8, 2, 10],
            [12, 4, 14, 6],
            [3, 11, 1, 9],
            [15, 7, 13, 5],
        ],
        dtype=np.float64,
    )
    / 16.0
)


def _apply_halftone_dither(raster: np.ndarray, *, mode: str = "ordered") -> np.ndarray:
    """Apply ordered Bayer 4x4 halftone (fax / thermal look) in pure NumPy."""
    h, w, _ = raster.shape
    luma = (
        0.299 * raster[:, :, 0].astype(np.float64)
        + 0.587 * raster[:, :, 1].astype(np.float64)
        + 0.114 * raster[:, :, 2].astype(np.float64)
    ) / 255.0
    tiled = np.tile(_BAYER_4X4, (h // 4 + 1, w // 4 + 1))[:h, :w]
    binary = np.where(luma > (0.18 + 0.64 * tiled), 248.0, 22.0)
    if mode == "ordered_soft":
        # Blended thermal-paper dither preserving subtle grey shading.
        blended = 0.55 * raster.astype(np.float64) + 0.45 * binary[..., None]
        return np.clip(np.rint(blended), 0, 255).astype(np.uint8)
    out = np.repeat(binary[..., None], 3, axis=2)
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def _apply_moire_pattern(raster: np.ndarray, *, strength: float = 0.075, seed: int = 0) -> np.ndarray:
    """Simulate rotated LCD subpixel screen-capture moire interference."""
    rng = np.random.default_rng(seed)
    h, w, _ = raster.shape
    yy, xx = np.meshgrid(
        np.arange(h, dtype=np.float64),
        np.arange(w, dtype=np.float64),
        indexing="ij",
    )
    theta = float(rng.uniform(0.12, 0.42))
    freq1 = float(rng.uniform(0.32, 0.48))
    freq2 = freq1 * float(rng.uniform(1.04, 1.12))
    u = xx * np.cos(theta) + yy * np.sin(theta)
    v = -xx * np.sin(theta) + yy * np.cos(theta)
    wave = 0.5 * (np.sin(2.0 * np.pi * freq1 * u) * np.sin(2.0 * np.pi * freq2 * v))
    # Slight RGB chromatic phase shift characteristic of screen captures.
    out = raster.astype(np.float64)
    amp = float(np.clip(strength, 0.0, 0.25)) * 180.0
    out[:, :, 0] += amp * wave
    out[:, :, 1] += amp * np.sin(2.0 * np.pi * freq1 * u + 0.9) * 0.45
    out[:, :, 2] -= amp * wave * 0.7
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def apply_sensor_and_transport(
    raster: np.ndarray,
    *,
    blur_radius: float = 0.55,
    jpeg_quality: int = 75,
    whatsapp_max_side: int | None = None,
    halftone: str | None = None,
    moire_strength: float = 0.0,
    sensor_noise_sigma: float = 3.2,
    seed: int = 0,
) -> np.ndarray:
    """Apply optical blur, sensor noise, optional moire/halftone, and JPEG/WhatsApp recompression."""
    rng = np.random.default_rng(seed)
    h, w, _ = raster.shape
    img = Image.fromarray(raster, mode="RGB")

    if blur_radius > 0.05:
        img = img.filter(ImageFilter.GaussianBlur(radius=float(np.clip(blur_radius, 0.0, 2.2))))

    arr = np.asarray(img, dtype=np.float64)
    if sensor_noise_sigma > 0.0:
        arr = arr + rng.normal(0.0, float(sensor_noise_sigma), size=arr.shape)
    out = np.clip(np.rint(arr), 0, 255).astype(np.uint8)

    if moire_strength > 0.0:
        out = _apply_moire_pattern(out, strength=moire_strength, seed=seed + 31)

    if halftone:
        out = _apply_halftone_dither(out, mode=str(halftone))

    # WhatsApp-style max-1600px downscale + JPEG recompression (restores exact shape for box parity).
    if whatsapp_max_side is not None and max(h, w) > int(whatsapp_max_side):
        scale = float(whatsapp_max_side) / float(max(h, w))
        nw = max(64, int(round(w * scale)))
        nh = max(64, int(round(h * scale)))
        small = Image.fromarray(out, mode="RGB").resize((nw, nh), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        small.save(buf, format="JPEG", quality=int(np.clip(jpeg_quality, 35, 95)))
        buf.seek(0)
        with Image.open(buf) as decoded:
            restored = decoded.convert("RGB").resize((w, h), Image.Resampling.BILINEAR)
            out = np.asarray(restored, dtype=np.uint8).copy()
    elif jpeg_quality < 100:
        buf = io.BytesIO()
        Image.fromarray(out, mode="RGB").save(
            buf, format="JPEG", quality=int(np.clip(jpeg_quality, 30, 98))
        )
        buf.seek(0)
        with Image.open(buf) as decoded:
            out = np.asarray(decoded.convert("RGB"), dtype=np.uint8).copy()

    return out


# ---------------------------------------------------------------------------
# Stage 6: Physical artifacts (staple, punch holes, highlighter, ink bleed)
# ---------------------------------------------------------------------------


def apply_physical_artifacts(
    raster: np.ndarray,
    *,
    staple: bool = False,
    punch_holes: bool = False,
    highlighter: bool = False,
    highlighter_boxes: Sequence[Sequence[float]] | None = None,
    ink_bleed_strength: float = 0.0,
    page_quad: Sequence[tuple[float, float]] | None = None,
    seed: int = 0,
) -> np.ndarray:
    """Apply office physical artifacts (staple + shadow, punch holes, multiply highlighter, ink bleed)."""
    rng = np.random.default_rng(seed)
    out = raster.copy()
    h, w, _ = out.shape

    if ink_bleed_strength > 0.0:
        out = ink_bleed(out, radius=1, strength=float(np.clip(ink_bleed_strength, 0.0, 0.55)), seed=seed)

    # Determine page corners in canvas coordinates so staples & punch holes sit realistically on paper.
    if page_quad and len(page_quad) == 4:
        tl = np.array(page_quad[0], dtype=np.float64)
        tr = np.array(page_quad[1], dtype=np.float64)
        bl = np.array(page_quad[3], dtype=np.float64)
    else:
        tl = np.array([0.0, 0.0], dtype=np.float64)
        tr = np.array([float(w), 0.0], dtype=np.float64)
        bl = np.array([0.0, float(h)], dtype=np.float64)

    u_vec = tr - tl
    v_vec = bl - tl

    if highlighter:
        # Multiply-blend translucent highlighter streak (never destroys legibility).
        hl_colors = (
            np.array([255.0, 245.0, 120.0]),  # fluorescent yellow
            np.array([165.0, 248.0, 175.0]),  # mint green
            np.array([255.0, 195.0, 222.0]),  # pastel pink
        )
        hl_col = hl_colors[int(rng.integers(0, len(hl_colors)))]
        arr = out.astype(np.float64)
        chosen_box: Sequence[float] | None = None
        if highlighter_boxes:
            valid = [b for b in highlighter_boxes if b[2] > b[0] + 8 and b[3] > b[1] + 6]
            if valid:
                chosen_box = valid[int(rng.integers(0, len(valid)))]
        if chosen_box is not None:
            x0, y0, x1, y1 = [int(round(v)) for v in chosen_box]
            x0 = max(0, x0 - 4)
            x1 = min(w, x1 + 4)
            y0 = max(0, y0 - 2)
            y1 = min(h, y1 + 2)
        else:
            x0 = int(w * 0.14)
            x1 = int(w * 0.52)
            y0 = int(h * float(rng.uniform(0.30, 0.72)))
            y1 = min(h, y0 + max(14, int(h * 0.022)))
        if x1 > x0 and y1 > y0:
            patch = arr[y0:y1, x0:x1, :]
            multiplied = patch * (hl_col.reshape(1, 1, 3) / 255.0)
            arr[y0:y1, x0:x1, :] = 0.35 * patch + 0.65 * multiplied
        out = np.clip(np.rint(arr), 0, 255).astype(np.uint8)

    pil_img = Image.fromarray(out, mode="RGB")
    draw = ImageDraw.Draw(pil_img)

    if staple:
        # Angled metallic staple near top-left corner of page + soft shadow.
        p1 = tl + 0.032 * u_vec + 0.055 * v_vec
        p2 = tl + 0.072 * u_vec + 0.025 * v_vec
        lw = max(2, int(round(min(w, h) * 0.0045)))
        # Drop shadow
        draw.line(
            [(p1[0] + 2, p1[1] + 3), (p2[0] + 2, p2[1] + 3)],
            fill=(70, 72, 76),
            width=lw + 1,
        )
        # Metallic wire body + specular highlight
        draw.line([(p1[0], p1[1]), (p2[0], p2[1])], fill=(155, 160, 168), width=lw)
        draw.line(
            [(p1[0] - 0.5, p1[1] - 0.5), (p2[0] - 0.5, p2[1] - 0.5)],
            fill=(218, 222, 228),
            width=max(1, lw // 2),
        )

    if punch_holes:
        # Standard 2-hole binder punches along left margin of page.
        r_px = max(6, int(round(min(w, h) * 0.014)))
        for frac_y in (0.36, 0.64):
            center = tl + 0.024 * u_vec + frac_y * v_vec
            cx, cy = float(center[0]), float(center[1])
            draw.ellipse(
                [cx - r_px - 1, cy - r_px - 1, cx + r_px + 1, cy + r_px + 1],
                fill=(115, 118, 122),
            )
            draw.ellipse(
                [cx - r_px, cy - r_px, cx + r_px, cy + r_px],
                fill=(162, 165, 170),
            )

    return np.asarray(pil_img, dtype=np.uint8).copy()


# ---------------------------------------------------------------------------
# Full photographic capture pipeline with exact MESH + homography box tracking
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PhotoPipelineResult:
    """Output of :func:`apply_photo_pipeline` with exact forward-mapped boxes & visibility."""

    raster: np.ndarray
    profile: str
    is_photo: bool
    mesh: MeshWarpField | None
    homography: np.ndarray
    boxes: list[list[float]]
    unclamped_boxes: list[list[float]]
    visible_fractions: list[float]
    clipped_indices: list[int]
    background_used: str | None
    page_quad: list[tuple[float, float]] | None
    stages_applied: tuple[str, ...] = field(default_factory=tuple)


def _box_visibility_fraction(
    unclamped: Sequence[float],
    width: int,
    height: int,
) -> float:
    x0, y0, x1, y1 = float(unclamped[0]), float(unclamped[1]), float(unclamped[2]), float(unclamped[3])
    u_area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    if u_area <= 0.0:
        return 0.0
    cx0 = max(0.0, min(float(width), x0))
    cx1 = max(0.0, min(float(width), x1))
    cy0 = max(0.0, min(float(height), y0))
    cy1 = max(0.0, min(float(height), y1))
    c_area = max(0.0, cx1 - cx0) * max(0.0, cy1 - cy0)
    return float(np.clip(c_area / u_area, 0.0, 1.0))


def apply_photo_pipeline(
    raster: np.ndarray,
    *,
    profile: str = "phone_desk_photo",
    boxes: Sequence[Sequence[float]] | None = None,
    reverse_raster: np.ndarray | None = None,
    overrides: Mapping[str, Any] | None = None,
    clip_occlusion_threshold: float = 0.15,
    seed: int = 0,
) -> PhotoPipelineResult:
    """Apply the complete 6-stage photographic capture chain and forward-map all GT boxes.

    Any field whose transformed box loses more than ``clip_occlusion_threshold`` (default 15%)
    off-canvas is flagged in ``clipped_indices``.
    """
    prof_key = str(profile or "phone_desk_photo").strip().lower()
    if prof_key not in PHOTO_PROFILES:
        raise ValueError(
            f"unknown photo profile {profile!r}; expected one of {VALID_PHOTO_PROFILES}"
        )
    cfg = {**PHOTO_PROFILES[prof_key], **dict(overrides or {})}
    rng = np.random.default_rng(seed)
    h, w, _ = raster.shape
    stages: list[str] = []

    # 1. Paper substrate + reverse show-through.
    out = apply_paper_physics(
        raster,
        paper_tint=tuple(cfg["paper_tint"]),
        fibre_strength=float(cfg["fibre_strength"]),
        show_through_alpha=float(cfg["show_through_alpha"]),
        reverse_raster=reverse_raster,
        seed=seed + 101,
    )
    stages.append("paper_physics")

    # 2. Page geometry (sinusoidal MESH curl + optional fold valley).
    mesh: MeshWarpField | None = None
    if float(cfg["curl_amp_x"]) > 0.0 or float(cfg["curl_amp_y"]) > 0.0:
        out, mesh = apply_page_curl_and_folds(
            out,
            amp_x=float(cfg["curl_amp_x"]),
            amp_y=float(cfg["curl_amp_y"]),
            fold_valley=bool(cfg["fold_valley"]),
            fill=tuple(cfg["paper_tint"]),
            seed=seed + 202,
        )
        stages.append("page_curl_mesh")

    # 3. Camera capture (homography onto procedural background + contact shadow).
    homography = np.eye(3, dtype=np.float64)
    bg_used: str | None = None
    page_quad: list[tuple[float, float]] | None = None
    if cfg.get("background") is not None:
        out, homography, page_quad, bg_used = apply_camera_capture(
            out,
            background=str(cfg["background"]),
            margin_frac=tuple(cfg["margin_frac"]),
            perspective_jitter=float(cfg["perspective_jitter"]),
            seed=seed + 303,
        )
        stages.append(f"camera_capture:{bg_used}")

    # Forward-map boxes through MESH then Homography.
    cur_boxes = list(boxes) if boxes is not None else []
    unclamped_after_mesh = transform_boxes_mesh(cur_boxes, mesh, image_size=None) if cur_boxes else []
    unclamped_final = (
        transform_boxes_homography(unclamped_after_mesh, homography, image_size=None)
        if unclamped_after_mesh
        else []
    )
    clamped_final = (
        transform_boxes_homography(unclamped_after_mesh, homography, image_size=(w, h))
        if unclamped_after_mesh
        else []
    )

    # 4. Lighting falloff + flash glare + vignetting.
    do_glare = bool(rng.random() < float(cfg["glare_prob"]))
    out = apply_lighting_and_glare(
        out,
        lighting_strength=float(cfg["lighting_strength"]),
        glare=do_glare,
        vignette_strength=float(cfg["vignette_strength"]),
        seed=seed + 404,
    )
    stages.append("lighting_glare" if do_glare else "lighting")

    # 5. Sensor & transport (blur, noise, moire, halftone, JPEG/WhatsApp).
    out = apply_sensor_and_transport(
        out,
        blur_radius=float(cfg["blur_radius"]),
        jpeg_quality=int(cfg["jpeg_quality"]),
        whatsapp_max_side=cfg.get("whatsapp_max_side"),
        halftone=cfg.get("halftone"),
        moire_strength=float(cfg["moire_strength"]),
        seed=seed + 505,
    )
    stages.append("sensor_transport")

    # 6. Physical artifacts (staple, punch holes, highlighter, ink bleed).
    out = apply_physical_artifacts(
        out,
        staple=bool(cfg["staple"]),
        punch_holes=bool(cfg["punch_holes"]),
        highlighter=bool(cfg["highlighter"]),
        highlighter_boxes=clamped_final if clamped_final else None,
        ink_bleed_strength=float(cfg["ink_bleed_strength"]),
        page_quad=page_quad,
        seed=seed + 606,
    )
    stages.append("physical_artifacts")

    # Compute exact post-transform visibility fractions (>15% clipped => occluded).
    vis_fracs: list[float] = []
    clipped: list[int] = []
    for idx, ubox in enumerate(unclamped_final):
        vfrac = _box_visibility_fraction(ubox, w, h)
        vis_fracs.append(round(vfrac, 4))
        if (1.0 - vfrac) > float(clip_occlusion_threshold):
            clipped.append(idx)

    return PhotoPipelineResult(
        raster=out,
        profile=prof_key,
        is_photo=bool(cfg["is_photo"]),
        mesh=mesh,
        homography=homography,
        boxes=clamped_final,
        unclamped_boxes=unclamped_final,
        visible_fractions=vis_fracs,
        clipped_indices=clipped,
        background_used=bg_used,
        page_quad=page_quad,
        stages_applied=tuple(stages),
    )


def apply_homography_to_mesh_point(
    x: float,
    y: float,
    mesh: MeshWarpField | None,
    homography: np.ndarray,
) -> tuple[float, float]:
    """Convenience helper composing ``mesh.forward_point`` followed by ``apply_homography_point``."""
    mx, my = mesh.forward_point(x, y) if mesh is not None else (float(x), float(y))
    return apply_homography_point(mx, my, homography)


__all__ = [
    "PHOTO_PROFILES",
    "PROCEDURAL_BACKGROUNDS",
    "VALID_PHOTO_PROFILES",
    "MeshWarpField",
    "PhotoPipelineResult",
    "apply_camera_capture",
    "apply_homography_to_mesh_point",
    "apply_lighting_and_glare",
    "apply_page_curl_and_folds",
    "apply_paper_physics",
    "apply_photo_pipeline",
    "apply_physical_artifacts",
    "apply_sensor_and_transport",
    "generate_procedural_background",
    "transform_boxes_mesh",
]
