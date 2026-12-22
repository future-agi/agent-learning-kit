"""Top-level factory and corpus builder for synthetic multimodal VQA (charts, UI & briefs)."""

from __future__ import annotations

import io
import json
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
from ..rows import (
    DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES,
    SynthRow,
    plan_doc_splits,
    write_synth_parquet,
)
from ..seal import SealedSyntheticCorpus, seal_synthetic_corpus
from ..spec import SynthSpec
from .briefs import generate_design_brief_rows, generate_watercolour_brief_rows
from .charts import (
    CHART_TYPES,
    TEST_PALETTES,
    TRAIN_PALETTES,
    ChartSpec,
    ChartType,
    chart_summary_metadata,
    detect_colliding_value_labels,
    generate_chart_spec,
    render_chart_png,
)
from .qa import ChartQA, generate_chart_qa
from .ui import (
    SCREEN_TYPES,
    TEST_UI_THEMES,
    TRAIN_UI_THEMES,
    UI_TASK_TYPES,
    RenderedUIScreen,
    ScreenType,
    UITaskKind,
    generate_ui_screen_spec,
    render_ui_screen,
)

SUPPORTED_MULTIMODAL_DOMAINS: tuple[str, ...] = (
    "charts",
    "ui",
    "mixed",
    "design_briefs",
    "watercolour_briefs",
)

MULTIMODAL_GENERATOR_VERSION = "1.0.0"


def _check_png_non_blank(png: bytes) -> tuple[bool, str | None, int, int]:
    """Verify ``png`` decodes cleanly and is neither tiny nor blank."""
    if not png:
        return False, "empty_png", 0, 0
    try:
        im = Image.open(io.BytesIO(png))
        im.load()
        w, h = im.size
        rgb = im.convert("RGB")
        stat = ImageStat.Stat(rgb)
    except Exception:
        return False, "corrupt_png", 0, 0
    if w < 200 or h < 200:
        return False, "png_too_small", w, h
    if max(stat.stddev) < 1.0:
        return False, "blank_image", w, h
    return True, None, w, h


def _resolve_allowed_chart_types(spec: SynthSpec) -> tuple[ChartType, ...]:
    raw = (spec.extra or {}).get("chart_types")
    if isinstance(raw, Sequence) and not isinstance(raw, str):
        valid = tuple(t for t in raw if t in CHART_TYPES)
        if valid:
            return valid  # type: ignore[return-value]
    return CHART_TYPES


def _resolve_allowed_screen_types(spec: SynthSpec) -> tuple[ScreenType, ...]:
    raw = (spec.extra or {}).get("screen_types")
    if isinstance(raw, Sequence) and not isinstance(raw, str):
        valid = tuple(s for s in raw if s in SCREEN_TYPES)
        if valid:
            return valid  # type: ignore[return-value]
    return SCREEN_TYPES


def _resolve_ui_task_types(spec: SynthSpec) -> tuple[UITaskKind, ...]:
    raw = (spec.extra or {}).get("ui_task_types")
    if isinstance(raw, Sequence) and not isinstance(raw, str):
        valid = tuple(t for t in raw if t in UI_TASK_TYPES)
        if valid:
            return valid  # type: ignore[return-value]
    return UI_TASK_TYPES


def _generate_chart_rows(
    spec: SynthSpec,
    doc_ids: Sequence[str],
    split_map: Mapping[str, str],
    *,
    seed_offset: int = 0,
) -> tuple[list[SynthRow], QualityStats]:
    extra = spec.extra or {}
    chart_types = _resolve_allowed_chart_types(spec)
    questions_per_chart = max(1, int(extra.get("questions_per_chart", 2)))
    raw_qa_types = extra.get("qa_types")
    qa_types_filter = (
        list(raw_qa_types)
        if isinstance(raw_qa_types, Sequence) and not isinstance(raw_qa_types, str)
        else None
    )
    svg_w = int(extra.get("chart_width", 960))
    svg_h = int(extra.get("chart_height", 560))
    vp_w = int(extra.get("viewport_width", 1024))
    vp_h = int(extra.get("viewport_height", 680))

    stats = QualityStats()
    rows: list[SynthRow] = []

    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]
        chosen_type = chart_types[i % len(chart_types)]

        def _gen(
            seed: int,
            *,
            _split: str = split,
            _ctype: ChartType = chosen_type,
        ) -> tuple[ChartSpec, list[ChartQA], bytes, str | None, int, int]:
            chart = generate_chart_spec(spec, seed=seed, split=_split, chart_type=_ctype)
            if svg_w != 960 or svg_h != 560:
                colliding = tuple(
                    sorted(detect_colliding_value_labels(chart, width=svg_w, height=svg_h))
                )
                chart = replace(chart, colliding_label_points=colliding)
            qas = generate_chart_qa(
                chart,
                seed=seed ^ 0x1F2E3D4C,
                qa_types=qa_types_filter,
                max_questions=questions_per_chart,
            )
            rendered = render_chart_png(
                chart,
                width=svg_w,
                height=svg_h,
                viewport_width=vp_w,
                viewport_height=vp_h,
                seed=seed & 0xFFFFFFFF,
            )
            if rendered.unavailable:
                return chart, qas, b"", "browser_unavailable", 0, 0
            if not rendered.finished or rendered.errors or not rendered.png:
                return chart, qas, b"", "chart_render_failed", 0, 0
            ok_png, png_err, png_w, png_h = _check_png_non_blank(rendered.png)
            if not ok_png:
                return chart, qas, b"", png_err or "invalid_png", png_w, png_h
            return chart, qas, rendered.png, None, png_w, png_h

        def _check(
            cand: tuple[ChartSpec, list[ChartQA], bytes, str | None, int, int],
        ) -> QualityGateResult:
            _chart, qas, png, err, png_w, png_h = cand
            if err is not None:
                return QualityGateResult.reject(err)
            if not png:
                return QualityGateResult.reject("empty_png")
            if not qas:
                return QualityGateResult.reject("no_valid_qa")
            return QualityGateResult.ok(width=png_w, height=png_h, qa_count=len(qas))

        accepted, _res, stats = run_with_rejection_sampling(
            _gen,
            _check,
            base_seed=spec.task_seed(seed_offset + i),
            max_retries=3,
            stats=stats,
        )
        if accepted is None:
            continue

        chart, qas, png, _err, png_w, png_h = accepted
        base_meta = chart_summary_metadata(chart)
        base_meta["image_width"] = png_w
        base_meta["image_height"] = png_h

        for q_idx, qa in enumerate(qas):
            meta = {**base_meta, **qa.metadata}
            labels = {
                "domain": "charts",
                "chart_type": chart.chart_type,
                "topic": chart.topic,
                "palette_id": chart.palette_id,
                "layout_variant": chart.layout_variant,
                "qa_type": qa.qa_type,
                "difficulty": spec.difficulty,
            }
            rows.append(
                SynthRow(
                    row_key=f"chart:{doc_id}:{q_idx}",
                    doc_id=doc_id,
                    split=split,
                    family=f"chart_{qa.qa_type}",
                    language=spec.languages[0],
                    script="Latn",
                    prompt=qa.prompt,
                    reference_json=json.dumps(qa.reference),
                    kind=qa.kind,
                    verifier_id=qa.verifier_id,
                    error_unit="",
                    labels_json=json.dumps(labels, sort_keys=True),
                    metadata_json=json.dumps(meta, sort_keys=True),
                    media_kind="image",
                    media_bytes=png,
                    media_mime="image/png",
                    sample_rate=None,
                )
            )

    return rows, stats


def _generate_ui_rows(
    spec: SynthSpec,
    doc_ids: Sequence[str],
    split_map: Mapping[str, str],
    *,
    seed_offset: int = 0,
) -> tuple[list[SynthRow], QualityStats]:
    extra = spec.extra or {}
    screen_types = _resolve_allowed_screen_types(spec)
    ui_task_types = _resolve_ui_task_types(spec)
    vp_w = int(extra.get("ui_viewport_width", 1280))
    vp_h = int(extra.get("ui_viewport_height", 840))

    stats = QualityStats()
    rows: list[SynthRow] = []

    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]
        chosen_screen = screen_types[i % len(screen_types)]

        def _gen(
            seed: int,
            *,
            _split: str = split,
            _stype: ScreenType = chosen_screen,
        ) -> tuple[RenderedUIScreen | None, str | None]:
            screen = generate_ui_screen_spec(spec, seed=seed, split=_split, screen_type=_stype)
            rendered_ui, err = render_ui_screen(
                screen,
                seed=seed & 0xFFFFFFFF,
                viewport_width=vp_w,
                viewport_height=vp_h,
                task_types=ui_task_types,
            )
            if rendered_ui is None:
                return None, err or "ui_render_failed"
            ok_png, png_err, _w, _h = _check_png_non_blank(rendered_ui.png)
            if not ok_png:
                return None, png_err or "blank_ui_image"
            return rendered_ui, None

        def _check(cand: tuple[RenderedUIScreen | None, str | None]) -> QualityGateResult:
            rendered_ui, err = cand
            if rendered_ui is None or err is not None:
                return QualityGateResult.reject(err or "ui_render_failed")
            if not rendered_ui.tasks:
                return QualityGateResult.reject("no_ui_tasks")
            return QualityGateResult.ok(
                width=rendered_ui.image_width,
                height=rendered_ui.image_height,
                task_count=len(rendered_ui.tasks),
            )

        accepted, _res, stats = run_with_rejection_sampling(
            _gen,
            _check,
            base_seed=spec.task_seed(seed_offset + i),
            max_retries=3,
            stats=stats,
        )
        if accepted is None:
            continue

        rendered_ui, _err = accepted
        assert rendered_ui is not None

        for t_idx, ui_task in enumerate(rendered_ui.tasks):
            labels = {
                "domain": "ui",
                "screen_type": rendered_ui.screen.screen_type,
                "theme_id": rendered_ui.screen.theme_id,
                "ui_task_kind": ui_task.task_kind,
                "difficulty": spec.difficulty,
            }
            rows.append(
                SynthRow(
                    row_key=f"ui:{doc_id}:{t_idx}",
                    doc_id=doc_id,
                    split=split,
                    family=ui_task.family,
                    language=spec.languages[0],
                    script="Latn",
                    prompt=ui_task.prompt,
                    reference_json=json.dumps(ui_task.reference, sort_keys=True),
                    kind=ui_task.kind,
                    verifier_id=ui_task.verifier_id,
                    error_unit="",
                    labels_json=json.dumps(labels, sort_keys=True),
                    metadata_json=json.dumps(ui_task.metadata, sort_keys=True),
                    media_kind="image",
                    media_bytes=rendered_ui.png,
                    media_mime="image/png",
                    sample_rate=None,
                )
            )

    return rows, stats


def generate_multimodal_rows(spec: SynthSpec) -> tuple[list[SynthRow], QualityStats]:
    """Generate deterministic ``SynthRow`` records and ``QualityStats`` for a multimodal spec.

    Supported ``spec.domain`` values:
    * ``"charts"``: Pure-SVG charts across all 7 chart types with exact data-table Q&A.
    * ``"ui"``: Deterministic web UI screens with DOM GT readback (fields, layout, action MCQ).
    * ``"mixed"``: Combined charts + UI screens sharing joint document-level split planning.
    * ``"design_briefs"``: Seeded DesignWorld design tasks reusing ``designworld.pack``.
    * ``"watercolour_briefs"``: Seeded Watercolour painting briefs reusing ``watercolour.pack``.
    """
    domain = spec.domain.strip().lower()
    if domain not in SUPPORTED_MULTIMODAL_DOMAINS:
        raise ValueError(
            f"Unsupported multimodal domain {spec.domain!r}; "
            f"expected one of {SUPPORTED_MULTIMODAL_DOMAINS}"
        )

    if domain == "design_briefs":
        return generate_design_brief_rows(spec)
    if domain == "watercolour_briefs":
        return generate_watercolour_brief_rows(spec)

    if domain == "charts":
        doc_ids = [f"chart_doc_{i:04d}" for i in range(spec.count)]
        split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
        return _generate_chart_rows(spec, doc_ids, split_map, seed_offset=0)

    if domain == "ui":
        doc_ids = [f"ui_doc_{i:04d}" for i in range(spec.count)]
        split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
        return _generate_ui_rows(spec, doc_ids, split_map, seed_offset=0)

    # domain == "mixed": combine charts + UI with joint split planning.
    if spec.count == 1:
        n_charts, n_ui = 1, 0
    else:
        n_charts = max(1, (spec.count + 1) // 2)
        n_ui = spec.count - n_charts

    chart_docs = [f"mixed_chart_{i:04d}" for i in range(n_charts)]
    ui_docs = [f"mixed_ui_{i:04d}" for i in range(n_ui)]
    all_docs = [*chart_docs, *ui_docs]
    split_map = plan_doc_splits(all_docs, spec.splits, seed=spec.seed)

    rows: list[SynthRow] = []
    combined_stats = QualityStats()

    if chart_docs:
        c_rows, c_stats = _generate_chart_rows(spec, chart_docs, split_map, seed_offset=0)
        rows.extend(c_rows)
        combined_stats.merge(c_stats)

    if ui_docs:
        u_rows, u_stats = _generate_ui_rows(spec, ui_docs, split_map, seed_offset=n_charts)
        rows.extend(u_rows)
        combined_stats.merge(u_stats)

    return rows, combined_stats


def build_multimodal_corpus(
    spec: SynthSpec,
    out_dir: str | Path,
    *,
    rows_dir: str | Path | None = None,
    name: str | None = None,
    verifier_id: str | None = None,
    hosted: bool = True,
    max_row_group_bytes: int = DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES,
    proofs: Mapping[str, Any] | None = None,
) -> SealedSyntheticCorpus:
    """Generate multimodal rows, write bounded-row-group Parquet, and seal a corpus bundle."""
    rows, stats = generate_multimodal_rows(spec)
    if not rows:
        raise ValueError(
            f"multimodal factory produced zero accepted rows for domain={spec.domain!r} "
            f"(stats={stats.to_dict()})"
        )

    extra_proofs: dict[str, Any] = dict(proofs) if proofs is not None else {}
    extra_proofs.update(
        {
            "factory": "multimodal",
            "generator_version": MULTIMODAL_GENERATOR_VERSION,
            "domain": spec.domain.strip().lower(),
            "row_count": len(rows),
            "doc_count": len({r.doc_id for r in rows}),
            "verifier_ids": sorted({r.verifier_id for r in rows if r.verifier_id}),
            "chart_train_palettes": list(TRAIN_PALETTES),
            "chart_test_palettes": list(TEST_PALETTES),
            "ui_train_themes": list(TRAIN_UI_THEMES),
            "ui_test_themes": list(TEST_UI_THEMES),
        }
    )

    if rows_dir is not None:
        stage_path = Path(rows_dir).resolve()
        write_synth_parquet(
            rows,
            stage_path,
            max_row_group_bytes=max_row_group_bytes,
            spec=spec,
        )
        return seal_synthetic_corpus(
            spec,
            stage_path,
            out_dir,
            proofs=extra_proofs,
            name=name,
            verifier_id=verifier_id,
            hosted=hosted,
            max_row_group_bytes=max_row_group_bytes,
            quality_stats=stats,
        )

    with tempfile.TemporaryDirectory(prefix="alk-mm-rows-") as td:
        stage_path = Path(td)
        write_synth_parquet(
            rows,
            stage_path,
            max_row_group_bytes=max_row_group_bytes,
            spec=spec,
        )
        return seal_synthetic_corpus(
            spec,
            stage_path,
            out_dir,
            proofs=extra_proofs,
            name=name,
            verifier_id=verifier_id,
            hosted=hosted,
            max_row_group_bytes=max_row_group_bytes,
            quality_stats=stats,
        )


__all__ = [
    "MULTIMODAL_GENERATOR_VERSION",
    "SUPPORTED_MULTIMODAL_DOMAINS",
    "build_multimodal_corpus",
    "generate_multimodal_rows",
]
