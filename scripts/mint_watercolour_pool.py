#!/usr/bin/env python3
"""Mint the 24-render CC0-1.0 watercolour reference pool (`watercolour_reference_pool`).

Generates 24 deterministic reference sketches (12 ``love`` tier + 12 ``okay`` tier)
authored by Future AGI under CC0-1.0, renders each to a 600x600 PNG via either
headless Chromium (``SketchRenderer`` in the certified E2B image) or the deterministic
offline Pillow fallback (for unit tests and CI without Chromium/vendor JS), and seals
the output directory with ``pool_manifest.json``, ``LICENSE``, and ``manifest.sha256``.

Usage::

    python scripts/mint_watercolour_pool.py --out dist/watercolour_reference_pool --backend auto
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFilter

from fi.alk.environments.watercolour.gate import MIN_PAINT_FRACTION, run_static_gate
from fi.alk.environments.watercolour.render import (
    CANVAS_SIZE,
    SketchRenderer,
    load_vendor_scripts,
)
from fi.alk.environments.watercolour.scoring import compute_paint_fraction

POOL_NAME = "watercolour_reference_pool"
POOL_SCHEMA = "futureagi.watercolour-reference-pool.v1"
POOL_LICENSE = "CC0-1.0"
POOL_SIZE = 24

_CC0_NOTICE = """CC0 1.0 Universal (Public Domain Dedication)

All 24 reference watercolour sketch sources and rendered PNG images in
`watercolour_reference_pool` are original works minted by Future AGI and
dedicated to the public domain under CC0-1.0
(https://creativecommons.org/publicdomain/zero/1.0/legalcode).
"""


@dataclass(frozen=True)
class PoolRecipe:
    """Deterministic specification for one CC0-1.0 reference pool painting."""

    item_id: str
    tier: Literal["love", "okay"]
    subject: str
    seed: int
    paper_hex: str
    primary_hex: str
    secondary_hex: str
    accent_hex: str
    foliage_hex: str
    petal_count: int
    radius: int
    bleed: float
    layers: int


# 24 deterministic recipes: 12 richer multi-glaze `love` paintings + 12 simpler `okay` paintings.
POOL_RECIPES: tuple[PoolRecipe, ...] = (
    PoolRecipe("love_01_coral_hibiscus", "love", "coral hibiscus", 101, "#f8f3e8", "#e57f6a", "#cc4c49", "#7d1f2e", "#5f7e58", 5, 215, 0.25, 3),
    PoolRecipe("love_02_peach_peony", "love", "peach peony", 102, "#faf5eb", "#eea088", "#d86e63", "#9b3342", "#68875f", 7, 210, 0.27, 3),
    PoolRecipe("love_03_cobalt_iris", "love", "cobalt iris", 103, "#f6f4ec", "#5e79b8", "#3e528f", "#d9a944", "#56765a", 6, 205, 0.26, 3),
    PoolRecipe("love_04_saffron_lotus", "love", "saffron lotus", 104, "#faf6ec", "#ebb55b", "#d9823c", "#9c3b28", "#5b7d65", 8, 220, 0.24, 3),
    PoolRecipe("love_05_crimson_poppy", "love", "crimson poppy", 105, "#f9f3e7", "#d9524c", "#a92930", "#3a252c", "#5d7a52", 5, 212, 0.28, 3),
    PoolRecipe("love_06_magenta_camellia", "love", "magenta camellia", 106, "#faf4ec", "#cf5d8a", "#9c2f5c", "#e4b756", "#4f6f51", 7, 208, 0.25, 3),
    PoolRecipe("love_07_ivory_magnolia", "love", "ivory magnolia", 107, "#f4efe4", "#e3c5b2", "#c89588", "#8d5852", "#637c5b", 6, 218, 0.26, 3),
    PoolRecipe("love_08_violet_anemone", "love", "violet anemone", 108, "#f7f3eb", "#8b6eb3", "#5c4185", "#2d2342", "#5d7c60", 6, 204, 0.27, 3),
    PoolRecipe("love_09_apricot_rose", "love", "apricot rose", 109, "#faf5ea", "#eda477", "#d3734f", "#9e3d33", "#64825b", 8, 214, 0.25, 3),
    PoolRecipe("love_10_terracotta_dahlia", "love", "terracotta dahlia", 110, "#f8f2e6", "#d77353", "#b14836", "#6b2321", "#5a7450", 9, 216, 0.24, 3),
    PoolRecipe("love_11_cerulean_delphinium", "love", "cerulean delphinium", 111, "#f6f5ee", "#6d9ac4", "#466e9b", "#d5b45b", "#597b62", 6, 206, 0.26, 3),
    PoolRecipe("love_12_amber_marigold", "love", "amber marigold", 112, "#faf5e9", "#e99e3e", "#cf6e26", "#8c3518", "#5f7e51", 8, 210, 0.25, 3),
    PoolRecipe("okay_01_pale_hibiscus", "okay", "pale hibiscus", 201, "#faf6ee", "#e49b88", "#cf7b6a", "#964642", "#748d6c", 5, 165, 0.20, 2),
    PoolRecipe("okay_02_soft_tulip", "okay", "soft tulip", 202, "#f9f5ec", "#df8a96", "#c46273", "#883a4b", "#6f8968", 4, 160, 0.21, 2),
    PoolRecipe("okay_03_sky_bellflower", "okay", "sky bellflower", 203, "#f7f5ed", "#85a6cc", "#5e82ad", "#435d82", "#6c876e", 5, 155, 0.20, 2),
    PoolRecipe("okay_04_ochre_daisy", "okay", "ochre daisy", 204, "#faf6eb", "#e3be6b", "#c99640", "#8c5c26", "#728a65", 6, 158, 0.22, 2),
    PoolRecipe("okay_05_rose_cosmos", "okay", "rose cosmos", 205, "#faf5ed", "#dc89a5", "#be6484", "#8a3c58", "#6d8667", 5, 162, 0.21, 2),
    PoolRecipe("okay_06_lavender_bloom", "okay", "lavender bloom", 206, "#f8f5ee", "#a58ec2", "#816aa1", "#574375", "#6e856d", 5, 156, 0.22, 2),
    PoolRecipe("okay_07_sage_eucalyptus", "okay", "sage eucalyptus", 207, "#f7f4eb", "#82a38a", "#5f816a", "#425f4d", "#74927a", 4, 164, 0.20, 2),
    PoolRecipe("okay_08_coral_zinnia", "okay", "coral zinnia", 208, "#faf5ec", "#e18b74", "#c56853", "#8d3c2e", "#708866", 6, 160, 0.21, 2),
    PoolRecipe("okay_09_plum_clematis", "okay", "plum clematis", 209, "#f8f4ec", "#9e6b99", "#784975", "#4c284b", "#6b8468", 5, 158, 0.20, 2),
    PoolRecipe("okay_10_lemon_buttercup", "okay", "lemon buttercup", 210, "#faf6ec", "#e8cf68", "#cfa83d", "#946f21", "#718b64", 5, 154, 0.21, 2),
    PoolRecipe("okay_11_rust_chrysanthemum", "okay", "rust chrysanthemum", 211, "#f9f3e8", "#d58462", "#b35f41", "#7b3523", "#6a8161", 6, 162, 0.22, 2),
    PoolRecipe("okay_12_seafoam_hydrangea", "okay", "seafoam hydrangea", 212, "#f6f5ed", "#7fb3ad", "#598d88", "#3a6562", "#69856d", 6, 156, 0.20, 2),
)


def build_recipe_sketch_js(recipe: PoolRecipe) -> str:
    """Emit a deterministic, admissible p5.js + p5.brush sketch for ``recipe``."""
    return (
        f"// SPDX-License-Identifier: CC0-1.0\n"
        f"// Watercolour reference pool item: {recipe.item_id} ({recipe.subject})\n\n"
        f"async function setup() {{\n"
        f"  createCanvas({CANVAS_SIZE}, {CANVAS_SIZE}, WEBGL);\n"
        f"  brush.scaleBrushes(3);\n"
        f"  angleMode(DEGREES);\n"
        f"  noLoop();\n"
        f"}}\n\n"
        f"function paintLobe(cx, cy, angDeg, rad, spread, hexColor, alpha) {{\n"
        f"  brush.noStroke();\n"
        f"  brush.fill(hexColor, alpha);\n"
        f"  brush.fillBleed({recipe.bleed:.2f});\n"
        f"  brush.fillTexture(0.45, 0.30);\n"
        f"  brush.beginShape(0.8);\n"
        f"  const steps = 8;\n"
        f"  for (let i = 0; i < steps; i++) {{\n"
        f"    const t = angDeg - spread + (2 * spread * i) / (steps - 1);\n"
        f"    const scale = i === 0 || i === steps - 1 ? 0.35 : 0.86 + 0.14 * Math.sin((i / steps) * Math.PI);\n"
        f"    const x = cx + Math.cos((t * Math.PI) / 180) * rad * scale;\n"
        f"    const y = cy + Math.sin((t * Math.PI) / 180) * rad * scale;\n"
        f"    brush.vertex(x, y);\n"
        f"  }}\n"
        f"  brush.vertex(cx, cy);\n"
        f"  brush.endShape(true);\n"
        f"}}\n\n"
        f"function draw() {{\n"
        f"  translate(-width / 2, -height / 2);\n"
        f"  background({json.dumps(recipe.paper_hex)});\n\n"
        f"  paintLobe(300, 325, 132, {recipe.radius}, 20, {json.dumps(recipe.foliage_hex)}, 175);\n"
        f"  paintLobe(300, 325, 48, {int(recipe.radius * 0.92)}, 18, {json.dumps(recipe.foliage_hex)}, 165);\n\n"
        f"  brush.noStroke();\n"
        f"  brush.fill({json.dumps(recipe.foliage_hex)}, 195);\n"
        f"  brush.fillBleed(0.18);\n"
        f"  brush.beginShape(0.2);\n"
        f"  brush.vertex(294, 330);\n"
        f"  brush.vertex(306, 330);\n"
        f"  brush.vertex(314, 520);\n"
        f"  brush.vertex(300, 524);\n"
        f"  brush.endShape(true);\n\n"
        f"  const count = {recipe.petal_count};\n"
        f"  for (let i = 0; i < count; i++) {{\n"
        f"    const ang = -90 + (360 * i) / count;\n"
        f"    paintLobe(300, 285, ang, {recipe.radius}, 30, {json.dumps(recipe.primary_hex)}, 185);\n"
        f"    paintLobe(300, 285, ang + 5, {int(recipe.radius * 0.72)}, 22, {json.dumps(recipe.secondary_hex)}, 205);\n"
        f"  }}\n\n"
        f"  brush.fill({json.dumps(recipe.accent_hex)}, 220);\n"
        f"  brush.fillBleed(0.22);\n"
        f"  brush.circle(300, 285, 34, 0.35);\n"
        f"  brush.noFill();\n"
        f"}}\n"
    )


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def render_recipe_pillow(recipe: PoolRecipe) -> bytes:
    """Deterministic offline Pillow watercolour-style synthesis (600x600 PNG)."""
    rng = random.Random(recipe.seed)
    bg_rgb = _hex_to_rgb(recipe.paper_hex)
    base = Image.new("RGBA", (CANVAS_SIZE, CANVAS_SIZE), (*bg_rgb, 255))

    def _add_soft_layer(
        draw_fn: Any,
        *,
        blur_radius: float,
    ) -> None:
        layer = Image.new("RGBA", (CANVAS_SIZE, CANVAS_SIZE), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer, "RGBA")
        draw_fn(draw)
        if blur_radius > 0:
            layer = layer.filter(ImageFilter.GaussianBlur(radius=blur_radius))
        base.alpha_composite(layer)

    foliage = _hex_to_rgb(recipe.foliage_hex)
    primary = _hex_to_rgb(recipe.primary_hex)
    secondary = _hex_to_rgb(recipe.secondary_hex)
    accent = _hex_to_rgb(recipe.accent_hex)

    # Stem and two soft foliage washes.
    def _draw_foliage(draw: ImageDraw.ImageDraw) -> None:
        draw.polygon([(293, 330), (307, 330), (315, 522), (300, 526)], fill=(*foliage, 185))
        for leaf_ang in (132.0, 48.0):
            pts: list[tuple[float, float]] = [(300.0, 325.0)]
            for i in range(9):
                ang = math.radians(leaf_ang - 22 + 44 * i / 8.0)
                r = recipe.radius * (0.45 + 0.50 * math.sin(math.pi * i / 8.0))
                pts.append((300.0 + math.cos(ang) * r, 325.0 + math.sin(ang) * r))
            draw.polygon(pts, fill=(*foliage, 145))

    _add_soft_layer(_draw_foliage, blur_radius=5.0)

    # Layered translucent petal washes.
    cx, cy = 300.0, 285.0
    for layer_idx in range(recipe.layers):
        scale = 1.0 - 0.24 * layer_idx
        color = primary if layer_idx == 0 else (secondary if layer_idx == 1 else accent)
        alpha = 135 + 28 * layer_idx
        blur = 7.5 - 2.0 * layer_idx

        def _draw_petals(
            draw: ImageDraw.ImageDraw,
            *,
            _scale: float = scale,
            _color: tuple[int, int, int] = color,
            _alpha: int = alpha,
        ) -> None:
            for p_idx in range(recipe.petal_count):
                base_ang = -90.0 + (360.0 * p_idx) / recipe.petal_count + rng.uniform(-4.0, 4.0)
                pts: list[tuple[float, float]] = [(cx, cy)]
                for s_idx in range(10):
                    t = s_idx / 9.0
                    ang = math.radians(base_ang - 32.0 + 64.0 * t)
                    jitter = rng.uniform(0.92, 1.06)
                    r = recipe.radius * _scale * (0.38 + 0.62 * math.sin(math.pi * t)) * jitter
                    pts.append((cx + math.cos(ang) * r, cy + math.sin(ang) * r))
                draw.polygon(pts, fill=(*_color, _alpha))

        _add_soft_layer(_draw_petals, blur_radius=max(1.5, blur))

    # Central pigment bloom.
    def _draw_center(draw: ImageDraw.ImageDraw) -> None:
        r = 32 if recipe.tier == "love" else 24
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(*accent, 210))

    _add_soft_layer(_draw_center, blur_radius=3.0)

    buf = io.BytesIO()
    base.convert("RGB").save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _can_use_chromium(vendor_dir: Path | str | None = None) -> bool:
    try:
        from fi.alk.harness.browser_door import chromium_available

        if not chromium_available():
            return False
        load_vendor_scripts(vendor_dir)
        return True
    except Exception:
        return False


def mint_watercolour_pool(
    out_dir: str | Path,
    *,
    backend: Literal["auto", "pillow", "chromium"] = "auto",
    vendor_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Mint and seal the 24-render CC0-1.0 ``watercolour_reference_pool``."""
    root = Path(out_dir)
    images_dir = root / "images"
    sources_dir = root / "sources"
    images_dir.mkdir(parents=True, exist_ok=True)
    sources_dir.mkdir(parents=True, exist_ok=True)

    resolved_backend: Literal["pillow", "chromium"]
    if backend == "auto":
        resolved_backend = "chromium" if _can_use_chromium(vendor_dir) else "pillow"
    else:
        resolved_backend = backend

    renderer = SketchRenderer(vendor_dir=vendor_dir) if resolved_backend == "chromium" else None

    entries: list[dict[str, Any]] = []
    for recipe in POOL_RECIPES:
        source_js = build_recipe_sketch_js(recipe)
        static = run_static_gate(source_js)
        if not static.passed:
            raise RuntimeError(
                f"Pool recipe {recipe.item_id} failed static gate: {static.violations}"
            )

        if resolved_backend == "chromium":
            assert renderer is not None
            render = renderer.render(source_js, seed=recipe.seed)
            png_bytes = render.png
            pf = render.paint_fraction
        else:
            png_bytes = render_recipe_pillow(recipe)
            pf = compute_paint_fraction(png_bytes)

        if pf < MIN_PAINT_FRACTION:
            raise RuntimeError(
                f"Pool recipe {recipe.item_id} rendered below MIN_PAINT_FRACTION ({pf:.4f})"
            )

        img_rel = f"images/{recipe.item_id}.png"
        src_rel = f"sources/{recipe.item_id}.js"
        (root / img_rel).write_bytes(png_bytes)
        (root / src_rel).write_text(source_js, encoding="utf-8")

        entries.append(
            {
                "id": recipe.item_id,
                "tier": recipe.tier,
                "subject": recipe.subject,
                "seed": recipe.seed,
                "image_path": img_rel,
                "image_sha256": hashlib.sha256(png_bytes).hexdigest(),
                "source_path": src_rel,
                "source_sha256": hashlib.sha256(source_js.encode("utf-8")).hexdigest(),
                "paint_fraction": round(pf, 6),
            }
        )

    (root / "LICENSE").write_text(_CC0_NOTICE, encoding="utf-8")

    manifest: dict[str, Any] = {
        "schema": POOL_SCHEMA,
        "pool_name": POOL_NAME,
        "license": POOL_LICENSE,
        "count": len(entries),
        "tiers": {
            "love": sum(1 for e in entries if e["tier"] == "love"),
            "okay": sum(1 for e in entries if e["tier"] == "okay"),
        },
        "backend": resolved_backend,
        "entries": entries,
    }
    (root / "pool_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    sha_lines: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name == "manifest.sha256":
            continue
        rel = path.relative_to(root).as_posix()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        sha_lines.append(f"{digest}  {rel}")
    (root / "manifest.sha256").write_text("\n".join(sha_lines) + "\n", encoding="utf-8")

    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint the 24-render CC0-1.0 watercolour_reference_pool."
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination directory for the sealed reference pool.",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "pillow", "chromium"),
        default="auto",
        help="Render backend (default: auto -> chromium if available, else pillow).",
    )
    parser.add_argument(
        "--vendor-dir",
        type=Path,
        default=None,
        help="Optional override for p5.js / p5.brush runtime vendor directory.",
    )
    args = parser.parse_args(argv)
    manifest = mint_watercolour_pool(
        args.out,
        backend=args.backend,
        vendor_dir=args.vendor_dir,
    )
    print(
        f"Minted {manifest['pool_name']} ({manifest['count']} renders, "
        f"license={manifest['license']}, backend={manifest['backend']}) -> {args.out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
