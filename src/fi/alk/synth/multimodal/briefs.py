"""Seeded DesignWorld and Watercolour brief minting reusing existing pack public APIs.

Strictly wraps ``fi.alk.environments.designworld.pack`` and
``fi.alk.environments.watercolour.pack`` without modifying either package's internals.
"""

from __future__ import annotations

import io
import json
import random
from collections.abc import Sequence
from typing import Any

from PIL import Image, ImageDraw, ImageStat

from ...environments.designworld import pack as dw_pack
from ...environments.watercolour import pack as wc_pack
from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
from ..rows import SynthRow, plan_doc_splits
from ..spec import SynthSpec

# Disjoint DesignWorld skins & color schemes for train/validation vs held-out test.
DESIGN_TRAIN_SKINS: tuple[str, ...] = ("figma", "canva", "slides")
DESIGN_TEST_SKINS: tuple[str, ...] = ("photoshop", "powerpoint", "inkscape")

DESIGN_TRAIN_PALETTES: tuple[tuple[str, str, str, str, str], ...] = (
    # (palette_id, bg, primary, accent, ink)
    ("dw_sky_light", "#f8fafc", "#1d4ed8", "#0ea5e9", "#0f172a"),
    ("dw_warm_cream", "#fffbeb", "#b45309", "#d97706", "#292524"),
    ("dw_mint_fresh", "#f0fdf4", "#15803d", "#10b981", "#052e16"),
)
DESIGN_TEST_PALETTES: tuple[tuple[str, str, str, str, str], ...] = (
    ("dw_slate_dark", "#0f172a", "#38bdf8", "#f472b6", "#f8fafc"),
    ("dw_editorial_sand", "#faf5ef", "#9b2226", "#2d6a4f", "#1c1917"),
    ("dw_mono_ink", "#ffffff", "#18181b", "#71717a", "#09090b"),
)

_DESIGN_HEADLINES: tuple[str, ...] = (
    "Autumn Product Launch",
    "Annual Design Summit",
    "Quarterly Impact Report",
    "Cloud Platform Release",
    "Open Research Showcase",
    "Enterprise Security Brief",
)
_DESIGN_SUBTITLES: tuple[str, ...] = (
    "San Francisco - October 2026",
    "Key Metrics & Roadmap",
    "Built for Modern Teams",
    "Live Demo & Architecture",
    "Verified Benchmarks",
)

# Disjoint custom Watercolour subject pools (never overlapping TRAIN_SUBJECTS on test).
_WC_TRAIN_ADJECTIVES: tuple[str, ...] = (
    "sunlit",
    "dew-kissed",
    "golden",
    "warm",
    "soft",
    "bright",
)
_WC_TRAIN_NOUNS: tuple[str, ...] = (
    "ceramic bowl of apricots",
    "terracotta pitcher with rosemary",
    "spray of wild poppies",
    "coastal lighthouse on granite",
    "folded paper boat in tide pool",
    "linen notebook beside pears",
)
_WC_TRAIN_SETTINGS: tuple[str, ...] = (
    "in morning light",
    "on warm cream paper",
    "against pale ochre",
    "under gentle shadow",
)

_WC_TEST_ADJECTIVES: tuple[str, ...] = (
    "mist-veiled",
    "twilight",
    "silver",
    "weathered",
    "dusky",
    "translucent",
)
_WC_TEST_NOUNS: tuple[str, ...] = (
    "glazed stoneware vessel with figs",
    "branch of highland eucalyptus",
    "slate harbour rooftops",
    "split ruby pomegranate",
    "solitary ivory dahlia",
    "drifting tidewater nautilus",
)
_WC_TEST_SETTINGS: tuple[str, ...] = (
    "at coastal dusk",
    "on cool cotton paper",
    "in violet sea haze",
    "under quiet twilight",
)

_WC_TRAIN_MOODS: tuple[str, ...] = ("warm_ochre", "morning_botanical", "coastal_light")
_WC_TEST_MOODS: tuple[str, ...] = ("indigo_twilight", "silver_mist", "mineral_slate")

_MOOD_SWATCHES: dict[str, tuple[tuple[int, int, int], ...]] = {
    "warm_ochre": ((250, 245, 234), (217, 119, 6), (180, 83, 9), (120, 53, 15)),
    "morning_botanical": ((248, 250, 244), (34, 139, 94), (224, 122, 95), (45, 64, 89)),
    "coastal_light": ((245, 248, 252), (59, 130, 246), (14, 165, 233), (71, 85, 105)),
    "indigo_twilight": ((242, 244, 250), (49, 46, 129), (129, 140, 248), (30, 41, 59)),
    "silver_mist": ((244, 246, 248), (100, 116, 139), (148, 163, 184), (51, 65, 85)),
    "mineral_slate": ((246, 243, 238), (155, 34, 38), (45, 106, 79), (28, 25, 23)),
}


def mint_design_brief(
    spec: SynthSpec,
    *,
    index: int,
    seed: int,
    split: str,
) -> tuple[dw_pack.DesignTaskSpec, dict[str, Any]]:
    """Mint one seeded DesignWorld :class:`DesignTaskSpec` using ``designworld.pack`` APIs."""
    rng = random.Random(int(seed))
    norm_split = split.strip().lower()
    is_test = norm_split == "test"

    palette_pool = DESIGN_TEST_PALETTES if is_test else DESIGN_TRAIN_PALETTES
    palette_id, bg_hex, primary_hex, accent_hex, ink_hex = rng.choice(palette_pool)
    skin_pool = DESIGN_TEST_SKINS if is_test else DESIGN_TRAIN_SKINS
    skin = rng.choice(skin_pool)
    theme_mode = "dark" if palette_id == "dw_slate_dark" else "light"
    font_family = rng.choice(dw_pack.OFL_FONT_FAMILIES)

    extra = spec.extra or {}
    schema = spec.field_schema or {}
    canvas_w = int(extra.get("canvas_width") or rng.choice((1080, 1200, 1280)))
    canvas_h = int(extra.get("canvas_height") or rng.choice((720, 800, 1080)))
    headline = str(schema.get("headline") or rng.choice(_DESIGN_HEADLINES))
    subtitle = str(schema.get("subtitle") or rng.choice(_DESIGN_SUBTITLES))

    doc: dict[str, Any] = {
        "schema": dw_pack.DESIGN_DOCUMENT_SCHEMA,
        "width": canvas_w,
        "height": canvas_h,
        "background": bg_hex,
        "elements": [],
    }

    # Build document exclusively via DesignWorld's public 12-operation reducer `apply_op`.
    doc = dw_pack.apply_op(doc, {"op": "set_background", "background": bg_hex})
    doc = dw_pack.apply_op(
        doc,
        {
            "op": "add_shape",
            "id": "e1",
            "shape": "rect",
            "x": 0,
            "y": 0,
            "width": canvas_w,
            "height": round(canvas_h * 0.22),
            "fill": primary_hex,
        },
    )
    doc = dw_pack.apply_op(
        doc,
        {
            "op": "add_shape",
            "id": "e2",
            "shape": "circle",
            "x": round(canvas_w * 0.72),
            "y": round(canvas_h * 0.34),
            "width": round(min(canvas_w, canvas_h) * 0.24),
            "height": round(min(canvas_w, canvas_h) * 0.24),
            "fill": accent_hex,
        },
    )
    doc = dw_pack.apply_op(
        doc,
        {
            "op": "add_text",
            "id": "e3",
            "text": headline,
            "x": 64,
            "y": round(canvas_h * 0.36),
            "font_family": font_family,
            "font_size": 48,
            "fill": ink_hex,
        },
    )
    doc = dw_pack.apply_op(
        doc,
        {
            "op": "add_text",
            "id": "e4",
            "text": subtitle,
            "x": 64,
            "y": round(canvas_h * 0.50),
            "font_family": font_family,
            "font_size": 26,
            "fill": ink_hex,
        },
    )
    # Optional extra decorative card for medium/hard difficulty.
    if spec.difficulty in ("medium", "hard", "mixed") and (index % 2 == 1):
        doc = dw_pack.apply_op(
            doc,
            {
                "op": "add_shape",
                "id": "e5",
                "shape": "rect",
                "x": 64,
                "y": round(canvas_h * 0.66),
                "width": round(canvas_w * 0.52),
                "height": round(canvas_h * 0.16),
                "fill": accent_hex,
                "opacity": 0.85,
            },
        )

    step_budget = dw_pack.compute_step_budget(doc)
    task_id = f"synth_dw_{norm_split}_{index:04d}"
    dw_split = "test" if is_test else "train"
    task = dw_pack.DesignTaskSpec(
        task_id=task_id,
        title=f"{headline} ({skin})",
        split=dw_split,
        assets=(),
        document=doc,
        target_png_path=None,
        estimated_bytes=len(json.dumps(doc).encode("utf-8")),
    )
    brief_meta = {
        "palette_id": palette_id,
        "skin": skin,
        "skin_label": dw_pack.SKIN_LABELS.get(skin, skin),
        "theme_mode": theme_mode,
        "font_family": font_family,
        "headline": headline,
        "subtitle": subtitle,
        "background": bg_hex,
        "canvas_width": canvas_w,
        "canvas_height": canvas_h,
        "element_count": len(doc["elements"]),
        "step_budget": step_budget,
    }
    return task, brief_meta


def mint_design_briefs(spec: SynthSpec) -> list[dw_pack.DesignTaskSpec]:
    """Mint ``spec.count`` deterministic DesignWorld tasks with split-isolated palettes/skins."""
    doc_ids = [f"dw_brief_{i:04d}" for i in range(spec.count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    tasks: list[dw_pack.DesignTaskSpec] = []
    for i, doc_id in enumerate(doc_ids):
        task, _meta = mint_design_brief(
            spec,
            index=i,
            seed=spec.task_seed(i),
            split=split_map[doc_id],
        )
        tasks.append(task)
    return tasks


def generate_design_brief_rows(spec: SynthSpec) -> tuple[list[SynthRow], QualityStats]:
    """Generate verifiable ``SynthRow`` records for seeded DesignWorld design briefs."""
    doc_ids = [f"dw_brief_{i:04d}" for i in range(spec.count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    stats = QualityStats()
    rows: list[SynthRow] = []

    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]

        def _gen(seed: int, *, _idx: int = i, _split: str = split) -> tuple[dw_pack.DesignTaskSpec, dict[str, Any], bytes]:
            task, meta = mint_design_brief(spec, index=_idx, seed=seed, split=_split)
            png = dw_pack.render_synthetic_target_png(task.document, max_dim=640)
            return task, meta, png

        def _check(cand: tuple[dw_pack.DesignTaskSpec, dict[str, Any], bytes]) -> QualityGateResult:
            task, meta, png = cand
            if not png:
                return QualityGateResult.reject("empty_png")
            im = Image.open(io.BytesIO(png))
            im.load()
            if max(ImageStat.Stat(im.convert("RGB")).stddev) < 1.0:
                return QualityGateResult.reject("blank_image")
            if meta["element_count"] < 2:
                return QualityGateResult.reject("too_few_elements")
            return QualityGateResult.ok(width=im.width, height=im.height)

        accepted, _res, stats = run_with_rejection_sampling(
            _gen,
            _check,
            base_seed=spec.task_seed(i),
            max_retries=2,
            stats=stats,
        )
        if accepted is None:
            continue
        task, meta, png = accepted
        im = Image.open(io.BytesIO(png))
        ref_fields = {
            "headline": meta["headline"],
            "subtitle": meta["subtitle"],
            "element_count": meta["element_count"],
        }
        field_types = {
            "headline": "string",
            "subtitle": "string",
            "element_count": "int",
        }
        prompt = (
            f"Inspect this DesignWorld target mockup ({meta['skin_label']}) and return a JSON "
            'object with exact keys "headline", "subtitle", and "element_count" '
            "(the total number of visible shapes and text elements rendered on the canvas)."
        )
        rows.append(
            SynthRow(
                row_key=f"design_brief:{doc_id}:0",
                doc_id=doc_id,
                split=split,
                family="design_brief",
                language=spec.languages[0],
                script="Latn",
                prompt=prompt,
                reference_json=json.dumps(ref_fields, sort_keys=True),
                kind="fields",
                verifier_id="document_fields.v1",
                error_unit="",
                labels_json=json.dumps(
                    {
                        "domain": "design_briefs",
                        "palette_id": meta["palette_id"],
                        "skin": meta["skin"],
                        "theme_mode": meta["theme_mode"],
                        "difficulty": spec.difficulty,
                    },
                    sort_keys=True,
                ),
                metadata_json=json.dumps(
                    {
                        "field_types": field_types,
                        "task_id": task.task_id,
                        "design_schema": dw_pack.DESIGN_DOCUMENT_SCHEMA,
                        "skin": meta["skin"],
                        "palette_id": meta["palette_id"],
                        "font_family": meta["font_family"],
                        "image_width": im.width,
                        "image_height": im.height,
                    },
                    sort_keys=True,
                ),
                media_kind="image",
                media_bytes=png,
                media_mime="image/png",
                sample_rate=None,
            )
        )

    return rows, stats


def _render_watercolour_brief_card_png(
    task: wc_pack.WatercolourTaskSpec,
    *,
    mood: str,
    width: int = 640,
    height: int = 400,
) -> bytes:
    """Render a deterministic offline brief preview card PNG (Pillow, zero network)."""
    swatches = _MOOD_SWATCHES.get(mood, _MOOD_SWATCHES["warm_ochre"])
    bg = swatches[0]
    img = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(img)

    # Top pigment band and swatches
    draw.rectangle([0, 0, width, 56], fill=swatches[1])
    draw.text((24, 20), f"WATERCOLOUR BRIEF  |  {mood.upper()}", fill=(255, 255, 255))

    # Decorative pigment swatch circles
    for idx, rgb in enumerate(swatches[1:]):
        cx = 40 + idx * 54
        cy = 104
        draw.ellipse([cx - 18, cy - 18, cx + 18, cy + 18], fill=rgb, outline=(90, 90, 90))

    draw.text((24, 148), f"Task ID: {task.task_id}", fill=(40, 40, 40))
    draw.text((24, 180), f"Subject: {task.subject}", fill=(20, 20, 20))
    draw.text((24, 212), f"Prompt: {task.prompt}", fill=(40, 40, 40))
    draw.text((24, 244), f"Step Budget: {task.step_budget} | Canvas: 600x600", fill=(60, 60, 60))
    draw.rectangle([20, 286, width - 20, height - 20], outline=swatches[2], width=2)
    draw.text((34, 304), "Loose layered translucent washes on pale paper.", fill=(50, 50, 50))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def mint_watercolour_brief(
    spec: SynthSpec,
    *,
    index: int,
    seed: int,
    split: str,
) -> tuple[wc_pack.WatercolourTaskSpec, dict[str, Any]]:
    """Mint one seeded Watercolour :class:`WatercolourTaskSpec` using ``watercolour.pack.mint_task``."""
    rng = random.Random(int(seed))
    norm_split = split.strip().lower()
    is_test = norm_split == "test"
    extra = spec.extra or {}

    custom_subjects = extra.get("subjects")
    if isinstance(custom_subjects, Sequence) and not isinstance(custom_subjects, str) and custom_subjects:
        subject = str(custom_subjects[index % len(custom_subjects)]).strip()
    elif is_test:
        # Either draw from EVAL_SUBJECTS or synthesize a disjoint test subject (never in TRAIN_SUBJECTS).
        if index < len(wc_pack.EVAL_SUBJECTS) and extra.get("use_builtin_eval_subjects", False):
            subject = wc_pack.EVAL_SUBJECTS[index]
        else:
            adj = rng.choice(_WC_TEST_ADJECTIVES)
            noun = rng.choice(_WC_TEST_NOUNS)
            setting = rng.choice(_WC_TEST_SETTINGS)
            subject = f"a {adj} {noun} {setting}"
    else:
        adj = rng.choice(_WC_TRAIN_ADJECTIVES)
        noun = rng.choice(_WC_TRAIN_NOUNS)
        setting = rng.choice(_WC_TRAIN_SETTINGS)
        subject = f"a {adj} {noun} {setting}"

    mood = rng.choice(_WC_TEST_MOODS if is_test else _WC_TRAIN_MOODS)
    max_revisions = int(extra.get("max_revisions", 3))
    step_budget = wc_pack.compute_step_budget(max_revisions=max_revisions)
    composition = extra.get("composition")
    criteria = str(extra.get("criteria") or wc_pack.DEFAULT_JUDGE_CRITERIA)

    # watercolour.pack.mint_task supports 'train' and 'test' splits.
    wc_split = "test" if is_test else "train"
    task = wc_pack.mint_task(
        subject,
        split=wc_split,
        step_budget=step_budget,
        composition=str(composition) if composition is not None else None,
        criteria=criteria,
    )
    meta = {
        "palette_mood": mood,
        "canvas_size": 600,
        "step_budget": task.step_budget,
        "watercolour_verifier_id": wc_pack.WATERCOLOUR_VERIFIER_ID,
    }
    return task, meta


def mint_watercolour_briefs(spec: SynthSpec) -> list[wc_pack.WatercolourTaskSpec]:
    """Mint ``spec.count`` deterministic Watercolour task specs reusing ``watercolour.pack``."""
    doc_ids = [f"wc_brief_{i:04d}" for i in range(spec.count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    tasks: list[wc_pack.WatercolourTaskSpec] = []
    for i, doc_id in enumerate(doc_ids):
        task, _meta = mint_watercolour_brief(
            spec,
            index=i,
            seed=spec.task_seed(i),
            split=split_map[doc_id],
        )
        tasks.append(task)
    return tasks


def generate_watercolour_brief_rows(spec: SynthSpec) -> tuple[list[SynthRow], QualityStats]:
    """Generate verifiable ``SynthRow`` records for seeded Watercolour painting briefs."""
    doc_ids = [f"wc_brief_{i:04d}" for i in range(spec.count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    stats = QualityStats()
    rows: list[SynthRow] = []

    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]

        def _gen(seed: int, *, _idx: int = i, _split: str = split) -> tuple[wc_pack.WatercolourTaskSpec, dict[str, Any], bytes]:
            task, meta = mint_watercolour_brief(spec, index=_idx, seed=seed, split=_split)
            png = _render_watercolour_brief_card_png(task, mood=meta["palette_mood"])
            return task, meta, png

        def _check(cand: tuple[wc_pack.WatercolourTaskSpec, dict[str, Any], bytes]) -> QualityGateResult:
            task, _meta, png = cand
            if not png or not task.subject.strip():
                return QualityGateResult.reject("empty_brief")
            im = Image.open(io.BytesIO(png))
            im.load()
            if max(ImageStat.Stat(im.convert("RGB")).stddev) < 1.0:
                return QualityGateResult.reject("blank_image")
            return QualityGateResult.ok(width=im.width, height=im.height)

        accepted, _res, stats = run_with_rejection_sampling(
            _gen,
            _check,
            base_seed=spec.task_seed(i),
            max_retries=2,
            stats=stats,
        )
        if accepted is None:
            continue
        task, meta, png = accepted
        im = Image.open(io.BytesIO(png))
        ref_fields = {
            "subject": task.subject,
            "palette_mood": meta["palette_mood"],
        }
        field_types = {
            "subject": "string",
            "palette_mood": "string",
        }
        prompt = (
            "Extract the visible brief fields from this Watercolour brief card as a JSON "
            'object with exact keys "subject" and "palette_mood".'
        )
        rows.append(
            SynthRow(
                row_key=f"watercolour_brief:{doc_id}:0",
                doc_id=doc_id,
                split=split,
                family="watercolour_brief",
                language=spec.languages[0],
                script="Latn",
                prompt=prompt,
                reference_json=json.dumps(ref_fields, sort_keys=True),
                kind="fields",
                verifier_id="document_fields.v1",
                error_unit="",
                labels_json=json.dumps(
                    {
                        "domain": "watercolour_briefs",
                        "difficulty": spec.difficulty,
                    },
                    sort_keys=True,
                ),
                metadata_json=json.dumps(
                    {
                        "field_types": field_types,
                        "task_id": task.task_id,
                        "watercolour_verifier_id": meta["watercolour_verifier_id"],
                        "image_width": im.width,
                        "image_height": im.height,
                    },
                    sort_keys=True,
                ),
                media_kind="image",
                media_bytes=png,
                media_mime="image/png",
                sample_rate=None,
            )
        )

    return rows, stats


__all__ = [
    "DESIGN_TEST_PALETTES",
    "DESIGN_TEST_SKINS",
    "DESIGN_TRAIN_PALETTES",
    "DESIGN_TRAIN_SKINS",
    "generate_design_brief_rows",
    "generate_watercolour_brief_rows",
    "mint_design_brief",
    "mint_design_briefs",
    "mint_watercolour_brief",
    "mint_watercolour_briefs",
]
