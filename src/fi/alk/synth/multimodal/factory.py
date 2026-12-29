"""Top-level factory and corpus builder for synthetic multimodal VQA (charts, UI & briefs)."""

from __future__ import annotations

import html as _html
import io
import json
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from ...environments.designworld import pack as dw_pack
from ...harness.page_render import DOM_GT_READBACK_JS, RenderedPage, render_page
from ..document.render import (
    ChromiumPagePool,
    extract_fields_from_gt,
    extract_layout_regions_from_gt,
    extract_page_text_from_gt,
    render_document_html,
)
from ..document.templates import prepare_custom_document_html
from ..materialize import (
    MaterializationResult,
    VisualMaterializationSpec,
    compose_framed_prompt,
    compute_materialization_digest,
)
from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
from ..rows import (
    DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES,
    SynthRow,
    plan_doc_splits,
    write_synth_parquet,
)
from ..seal import SealedSyntheticCorpus, seal_synthetic_corpus
from ..spec import SynthSpec
from .briefs import (
    _render_watercolour_brief_card_png,
    generate_design_brief_rows,
    generate_watercolour_brief_rows,
    mint_design_brief,
    mint_watercolour_brief,
)
from .charts import (
    CHART_TYPES,
    TEST_PALETTES,
    TRAIN_PALETTES,
    ChartSpec,
    ChartType,
    chart_summary_metadata,
    chart_to_html,
    compute_chart_mark_geometry,
    detect_colliding_value_labels,
    generate_chart_spec,
    render_chart_png,
)
from .critic import critique_vqa
from .dashboard import (
    DASHBOARD_HEIGHT,
    DASHBOARD_WIDTH,
    RenderedDashboard,
    generate_dashboard_spec,
    render_dashboard,
)
from .qa import ChartQA, generate_chart_qa, generate_dashboard_qa
from .ui import (
    ALL_UI_TASK_TYPES,
    SAAS_SKINS,
    SCREEN_TYPES,
    TEST_UI_THEMES,
    TRAIN_UI_THEMES,
    UI_TASK_TYPES,
    UI_VIEWPORT_PRESETS,
    RenderedUIScreen,
    ScreenType,
    UITaskKind,
    build_ui_tasks,
    extract_ui_grounding_targets,
    generate_ui_screen_spec,
    normalize_viewport_preset,
    render_ui_screen,
    resolve_saas_skin,
    validate_ui_readback_and_extract_boxes,
)

SUPPORTED_MULTIMODAL_DOMAINS: tuple[str, ...] = (
    "charts",
    "dashboard",
    "ui",
    "mixed",
    "design_briefs",
    "watercolour_briefs",
)

MULTIMODAL_GENERATOR_VERSION = "2.0.0"


def _ensure_prompt_has_field_keys(custom_prompt: str, expected_keys: Sequence[str]) -> str:
    """Append required JSON schema keys to a custom designer prompt unless all keys are already mentioned."""
    prompt = str(custom_prompt).strip()
    keys = [str(k).strip() for k in expected_keys if str(k).strip()]
    if not keys:
        return prompt
    missing = [
        k
        for k in keys
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(k)}(?![A-Za-z0-9_])", prompt) is None
    ]
    if missing:
        key_list = ", ".join(keys)
        return f"{prompt}\n\nReturn a single JSON object with exact keys: {key_list}."
    return prompt


def _compose_multitask_prompt(
    custom_prompt: str | None,
    tasks_payload: Sequence[Mapping[str, Any]],
    *,
    fallback_prompt: str,
    single_task_already_framed: bool = False,
) -> str:
    """Compose a prompt guaranteed to include EVERY required task and its exact output contract.

    * 1 required task: asks that exact task with its exact output format.
    * >1 required tasks: numbers every required task by ``task_id`` and specifies the
      ``{"answers": {"<task_id>": ...}}`` JSON contract accepted by
      ``materialized_runner._extract_multitask_answer``.
    """
    required_tasks = [t for t in tasks_payload if bool(t.get("required", True))]
    if not required_tasks:
        return compose_framed_prompt(custom_prompt, fallback_prompt)
    if len(required_tasks) == 1:
        single_prompt = str(required_tasks[0].get("prompt") or fallback_prompt).strip()
        if single_task_already_framed:
            return single_prompt
        return compose_framed_prompt(custom_prompt, single_prompt)

    example_answers = {
        str(t.get("task_id") or f"task_{idx}"): "<answer>"
        for idx, t in enumerate(required_tasks)
    }
    contract_json = json.dumps({"answers": example_answers})
    sections: list[str] = [
        f"Complete ALL {len(required_tasks)} required tasks below and return a single valid JSON "
        f"object matching this exact structure (keyed by task_id):\n{contract_json}"
    ]
    for idx, task in enumerate(required_tasks, start=1):
        tid = str(task.get("task_id") or f"task_{idx - 1}")
        t_prompt = str(task.get("prompt") or "").strip()
        sections.append(f"Task {idx} ({tid}):\n{t_prompt}")
    multi_body = "\n\n".join(sections)
    return compose_framed_prompt(custom_prompt, multi_body)


_DASHBOARD_DOMAIN_ALIASES: frozenset[str] = frozenset(
    {"dashboard", "bi_dashboard", "six_panel_dashboard"}
)
_DASHBOARD_CHART_TYPE_ALIASES: frozenset[str] = frozenset(
    {"dashboard", "bi_dashboard", "six_panel", "six_panel_dashboard"}
)
_DASHBOARD_LAYOUT_ALIASES: frozenset[str] = frozenset(
    {"six_panel", "6_panel", "2x3", "dashboard", "bi_dashboard", "six_panel_dashboard"}
)
_UI_TASK_TYPE_ALIASES: dict[str, UITaskKind] = {
    "fields": "fields",
    "document_fields": "fields",
    "document_fields.v1": "fields",
    "layout": "layout",
    "layout_detection": "layout",
    "layout_detection.v1": "layout",
    "mcq": "mcq",
    "mcq_vqa": "mcq",
    "mcq_vqa.v1": "mcq",
    "mcq_exact.v1": "mcq",
    "grounding": "grounding",
    "bbox_grounding": "grounding",
    "bbox_grounding.v1": "grounding",
    "table_qa": "table_qa",
    "table_qa.v1": "table_qa",
}
_FORWARDED_VISUAL_EXTRA_KEYS: frozenset[str] = frozenset(
    {
        "panels",
        "panel_count",
        "has_footnote",
        "skin",
        "saas_skin",
        "viewport",
        "viewport_preset",
        "overlays",
        "disabled_lookalike",
        "disabled_lookalikes",
        "target_label",
        "target_controls",
        "task_type",
        "ui_task_type",
        "verifier_id",
        "modal_title",
        "modal_body",
        "toast_text",
        "dropdown_options",
        "max_questions",
        "multi_task",
        "brief",
    }
)


def _normalize_ui_task_types(
    explicit_list: Sequence[str] | None,
    extra_ui: Mapping[str, Any],
) -> tuple[UITaskKind, ...]:
    """Resolve UI task types without ever sneaking hidden layout/mcq/fields tasks onto grounding."""
    raw_candidates: list[str] = []
    if explicit_list:
        raw_candidates.extend(str(t) for t in explicit_list)
    elif isinstance(extra_ui.get("ui_task_types"), Sequence) and not isinstance(
        extra_ui.get("ui_task_types"), (str, bytes)
    ):
        raw_candidates.extend(str(t) for t in extra_ui["ui_task_types"])
    else:
        for single_key in ("task_type", "ui_task_type", "verifier_id"):
            raw_val = extra_ui.get(single_key)
            if isinstance(raw_val, str) and raw_val.strip():
                raw_candidates.append(raw_val)
                break

    if raw_candidates:
        resolved: list[UITaskKind] = []
        for item in raw_candidates:
            norm = item.strip().lower()
            mapped = _UI_TASK_TYPE_ALIASES.get(norm)
            if mapped is not None and mapped not in resolved:
                resolved.append(mapped)
        if resolved:
            return tuple(resolved)

    if extra_ui.get("target_label") or extra_ui.get("target_controls"):
        return ("grounding",)
    return UI_TASK_TYPES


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
        valid = tuple(t for t in raw if t in ALL_UI_TASK_TYPES)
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


def _generate_dashboard_rows(
    spec: SynthSpec,
    doc_ids: Sequence[str],
    split_map: Mapping[str, str],
    *,
    seed_offset: int = 0,
) -> tuple[list[SynthRow], QualityStats]:
    extra = spec.extra or {}
    questions_per_dashboard = max(1, int(extra.get("questions_per_dashboard", 3)))
    raw_qa_types = extra.get("qa_types")
    qa_types_filter = (
        list(raw_qa_types)
        if isinstance(raw_qa_types, Sequence) and not isinstance(raw_qa_types, str)
        else None
    )
    vp_w = int(extra.get("viewport_width", DASHBOARD_WIDTH))
    vp_h = int(extra.get("viewport_height", DASHBOARD_HEIGHT))

    stats = QualityStats()
    rows: list[SynthRow] = []

    for i, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]

        def _gen(
            seed: int,
            *,
            _split: str = split,
        ) -> tuple[RenderedDashboard | None, list[ChartQA], list[str], str | None]:
            dash = generate_dashboard_spec(
                spec,
                seed=seed,
                split=_split,
                viewport_width=vp_w,
                viewport_height=vp_h,
            )
            dash_brief = str(extra.get("brief") or extra.get("prompt") or "").strip() or None
            qas = generate_dashboard_qa(
                dash,
                seed=seed ^ 0x3A4B5C6D,
                qa_types=qa_types_filter,
                max_questions=questions_per_dashboard,
                brief=dash_brief,
                spec=spec,
            )
            rendered_dash, err = render_dashboard(dash, seed=seed & 0xFFFFFFFF)
            if rendered_dash is None:
                return None, qas, [], err or "dashboard_render_failed"
            ok_png, png_err, _w, _h = _check_png_non_blank(rendered_dash.png)
            if not ok_png:
                return None, qas, [], png_err or "invalid_png"
            gt_for_critic = {
                **rendered_dash.ground_truth,
                "qa_pairs": [
                    {
                        "qa_type": q.qa_type,
                        "reference": q.reference,
                        "verifier_id": q.verifier_id,
                        "kind": q.kind,
                        "evidence_panels": list(q.evidence_panels),
                        "metadata": dict(q.metadata),
                    }
                    for q in qas
                ],
            }
            critic_issues = critique_vqa(gt_for_critic)
            return rendered_dash, qas, critic_issues, None

        def _check(
            cand: tuple[RenderedDashboard | None, list[ChartQA], list[str], str | None],
        ) -> QualityGateResult:
            rendered_dash, qas, critic_issues, err = cand
            if rendered_dash is None or err is not None:
                return QualityGateResult.reject(err or "dashboard_render_failed")
            if not qas:
                return QualityGateResult.reject("no_valid_qa")
            if critic_issues:
                return QualityGateResult.reject(f"vqa_critic:{critic_issues[0]}")
            return QualityGateResult.ok(
                width=rendered_dash.image_width,
                height=rendered_dash.image_height,
                panel_count=len(rendered_dash.spec.panels),
                qa_count=len(qas),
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

        rendered_dash, qas, _issues, _err = accepted
        assert rendered_dash is not None
        base_meta = {
            "domain": "dashboard",
            "palette_id": rendered_dash.spec.palette_id,
            "panel_count": len(rendered_dash.spec.panels),
            "image_width": rendered_dash.image_width,
            "image_height": rendered_dash.image_height,
        }
        for q_idx, qa in enumerate(qas):
            meta = {**base_meta, **qa.metadata}
            labels = {
                "domain": "dashboard",
                "palette_id": rendered_dash.spec.palette_id,
                "qa_type": qa.qa_type,
                "difficulty": spec.difficulty,
            }
            rows.append(
                SynthRow(
                    row_key=f"dashboard:{doc_id}:{q_idx}",
                    doc_id=doc_id,
                    split=split,
                    family=f"dashboard_{qa.qa_type}",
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
                    media_bytes=rendered_dash.png,
                    media_mime="image/png",
                    sample_rate=None,
                )
            )

    return rows, stats


def generate_multimodal_rows(spec: SynthSpec) -> tuple[list[SynthRow], QualityStats]:
    """Generate deterministic ``SynthRow`` records and ``QualityStats`` for a multimodal spec.

    Supported ``spec.domain`` values:
    * ``"charts"``: Pure-SVG charts across all 12 chart types with exact data-table Q&A.
    * ``"dashboard"``: Dense 1440x900 6-panel BI dashboards with multi-hop & footnote Q&A.
    * ``"ui"``: Deterministic web UI screens with DOM GT readback (fields, layout, action MCQ, grounding).
    * ``"mixed"``: Combined charts + UI screens sharing joint document-level split planning.
    * ``"design_briefs"``: Seeded DesignWorld design tasks reusing ``designworld.pack``.
    * ``"watercolour_briefs"``: Seeded Watercolour painting briefs reusing ``watercolour.pack``.
    """
    domain = spec.domain.strip().lower()
    if domain in _DASHBOARD_DOMAIN_ALIASES:
        domain = "dashboard"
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

    if domain == "dashboard":
        doc_ids = [f"dash_doc_{i:04d}" for i in range(spec.count)]
        split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
        return _generate_dashboard_rows(spec, doc_ids, split_map, seed_offset=0)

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


SUPPORTED_VISUAL_MUTATIONS: tuple[str, ...] = (
    "overlapping_labels",
    "low_contrast_theme",
    "dense_legend",
    "modal_occlusion",
    "mobile_viewport",
    "dual_axis_trap",
)


def _render_html_with_optional_renderer(
    html: str,
    *,
    width: int,
    height: int,
    seed: int,
    readback: str | None = None,
    deadline_seconds: float = 45.0,
    renderer: Any = None,
) -> RenderedPage:
    if renderer is not None:
        if isinstance(renderer, ChromiumPagePool):
            return renderer.render_page(
                html,
                width=width,
                height=height,
                seed=seed,
                deadline_seconds=deadline_seconds,
                readback=readback,
            )
        if callable(renderer):
            out = renderer(
                html,
                width=width,
                height=height,
                seed=seed,
                readback=readback,
                deadline_seconds=deadline_seconds,
            )
            if isinstance(out, RenderedPage):
                return out
            raise TypeError(
                f"custom visual renderer must return RenderedPage, got {type(out).__name__}"
            )
        raise TypeError(
            f"renderer must be ChromiumPagePool, callable, or None; got {type(renderer).__name__}"
        )
    if width < 500 or width >= 1400:
        # Headless Chrome enforces OS window size limits / window chrome height unless CDP
        # device metrics override is applied; ChromiumPagePool sets exact viewport dimensions.
        with ChromiumPagePool() as pool:
            return pool.render_page(
                html,
                width=width,
                height=height,
                seed=seed,
                deadline_seconds=deadline_seconds,
                readback=readback,
            )
    return render_page(
        html,
        width=width,
        height=height,
        seed=seed,
        deadline_seconds=deadline_seconds,
        readback=readback,
    )


def _apply_html_visual_mutations(
    html: str,
    mutations: Sequence[Mapping[str, Any]],
    *,
    is_chart: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Inject deterministic CSS/SVG/DOM visual edge-case mutations into chart/UI HTML."""
    out = html
    applied: list[dict[str, Any]] = []
    css_snippets: list[str] = []
    body_overlays: list[str] = []

    for mut in mutations:
        op = str(mut.get("op") or "").strip().lower()
        params = {k: v for k, v in mut.items() if k != "op"}
        if op == "low_contrast_theme":
            contrast = float(params.get("contrast", 0.52))
            brightness = float(params.get("brightness", 1.12))
            css_snippets.append(
                f"html, body {{ filter: contrast({contrast:.2f}) brightness({brightness:.2f}); }}"
            )
            applied.append({"operator": op, "contrast": contrast, "brightness": brightness})
        elif op == "overlapping_labels":
            css_snippets.append(
                "text, .val-label, .val-label-inv, .axis-label { letter-spacing: -1.5px; font-size: 13px !important; }"
            )
            applied.append({"operator": op, **params})
        elif op == "dense_legend":
            css_snippets.append(
                ".legend-item, g.legend text { font-size: 9px !important; }"
            )
            applied.append({"operator": op, **params})
        elif op == "modal_occlusion":
            title = str(params.get("title") or "Session Notice")
            body = str(params.get("message") or "Background refresh in progress. Review metrics carefully.")
            opacity = float(params.get("opacity", 0.88))
            safe_title = _html.escape(title, quote=True)
            safe_body = _html.escape(body, quote=True)
            body_overlays.append(
                '<div class="alk-modal-occlusion" style="'
                "position:fixed;right:20px;bottom:20px;width:280px;padding:14px 16px;"
                f"background:rgba(15,23,42,{opacity:.2f});color:#f8fafc;border-radius:8px;"
                'box-shadow:0 8px 24px rgba(0,0,0,0.35);font-family:sans-serif;font-size:12px;z-index:9999;">'
                f'<div style="font-weight:700;margin-bottom:4px;">{safe_title}</div>'
                f"<div>{safe_body}</div>"
                "</div>"
            )
            applied.append({"operator": op, "title": title, "opacity": opacity})
        elif op == "dual_axis_trap":
            if not is_chart:
                raise ValueError(
                    "multimodal visual mutation 'dual_axis_trap' is only supported for chart visuals"
                )
            # Dual-axis charts render a real independent right-hand SVG Y-axis (never a fake HTML badge).
            scale_factor = float(params.get("secondary_scale", 10.0))
            applied.append({"operator": op, "secondary_scale": scale_factor, "svg_dual_axis": True})
        elif op == "mobile_viewport":
            css_snippets.append("body { overflow-x: hidden; }")
            applied.append({"operator": op, **params})
        elif op:
            raise ValueError(
                f"unknown multimodal visual mutation: {op!r} "
                f"(supported: {', '.join(SUPPORTED_VISUAL_MUTATIONS)})"
            )

    if css_snippets:
        style_tag = "<style>\n" + "\n".join(css_snippets) + "\n</style>"
        if "</head>" in out:
            out = out.replace("</head>", style_tag + "\n</head>", 1)
        else:
            out = style_tag + "\n" + out
    if body_overlays:
        overlay_html = "\n".join(body_overlays)
        if "</body>" in out:
            out = out.replace("</body>", overlay_html + "\n</body>", 1)
        else:
            out = out + "\n" + overlay_html
    return out, applied


def materialize_visual(
    spec: VisualMaterializationSpec | Mapping[str, Any],
    *,
    seed: int,
    split: str = "train",
    renderer: Any = None,
) -> MaterializationResult:
    """Materialize a single Multimodal VQA scenario (charts, dashboard, UI, briefs, or custom HTML)."""
    is_dashboard_request = False
    if isinstance(spec, Mapping):
        coerced = dict(spec)
        raw_extra = coerced.get("extra")
        extra_bucket = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}
        for fkey in list(coerced.keys()):
            if fkey in _FORWARDED_VISUAL_EXTRA_KEYS:
                extra_bucket.setdefault(fkey, coerced.pop(fkey))
        if extra_bucket:
            coerced["extra"] = extra_bucket
        raw_dom = str(coerced.get("domain") or "").strip().lower()
        if raw_dom in _DASHBOARD_DOMAIN_ALIASES:
            coerced["domain"] = "charts"
            coerced.setdefault("chart_type", "dashboard")
            is_dashboard_request = True
        parsed = VisualMaterializationSpec.model_validate(coerced)
    else:
        parsed = spec

    parsed_extra = dict(parsed.extra or {})
    for _first_class_key in (
        "panels",
        "has_footnote",
        "target_label",
        "target_controls",
        "overlays",
        "disabled_lookalike",
        "viewport",
        "viewport_preset",
        "task_type",
        "skin",
        "series_names",
        "verifier_id",
        "max_questions",
    ):
        _fc_val = getattr(parsed, _first_class_key, None)
        if _fc_val is not None and _first_class_key not in parsed_extra:
            parsed_extra[_first_class_key] = _fc_val
    raw_panels = parsed_extra.get("panels")
    if raw_panels is None:
        raw_panels = parsed_extra.get("panel_count")
    try:
        panels_int = int(raw_panels) if raw_panels is not None and not isinstance(raw_panels, bool) else 0
    except (TypeError, ValueError):
        panels_int = 0
    norm_chart_type = str(parsed.chart_type or "").strip().lower()
    norm_layout_variant = str(
        parsed.layout_variant or parsed_extra.get("layout_variant") or ""
    ).strip().lower()
    norm_domain = str(parsed.domain or "").strip().lower()
    has_custom_html = bool(parsed.custom_html and str(parsed.custom_html).strip())
    can_infer_dashboard_from_panels = (
        not has_custom_html
        and norm_domain not in ("ui", "saas_ui", "interface", "brief", "executive_brief")
    )
    if (
        norm_domain in _DASHBOARD_DOMAIN_ALIASES
        or norm_chart_type in _DASHBOARD_CHART_TYPE_ALIASES
        or norm_layout_variant in _DASHBOARD_LAYOUT_ALIASES
        or bool(parsed_extra.get("dashboard"))
        or bool(parsed_extra.get("is_dashboard"))
        or (panels_int >= 4 and can_infer_dashboard_from_panels)
    ):
        is_dashboard_request = True

    eff_split = str(split or "train").strip().lower() or "train"
    if eff_split in ("val", "dev"):
        eff_split = "validation"

    mut_dicts = [m.to_op_dict() for m in parsed.visual_mutations]
    mut_ops = {str(m["op"]).strip().lower() for m in mut_dicts}
    unknown_muts = sorted(op for op in mut_ops if op and op not in SUPPORTED_VISUAL_MUTATIONS)
    if unknown_muts:
        raise ValueError(
            f"unknown multimodal visual mutation: {unknown_muts[0]!r} "
            f"(supported: {', '.join(SUPPORTED_VISUAL_MUTATIONS)})"
        )
    is_mobile = "mobile_viewport" in mut_ops

    if is_dashboard_request:
        vp_w = int(parsed.viewport_width or parsed.width or DASHBOARD_WIDTH)
        vp_h = int(parsed.viewport_height or parsed.height or DASHBOARD_HEIGHT)
        dash_extra = dict(parsed_extra)
        if parsed.title and "title" not in dash_extra:
            dash_extra["title"] = parsed.title
        synth_spec = SynthSpec(
            modality="multimodal_vqa",
            domain="dashboard",
            count=1,
            seed=int(seed),
            languages=[parsed.language],
            difficulty=parsed.difficulty,
            field_schema=dict(parsed.field_schema),
            extra=dash_extra,
        )
        dash = generate_dashboard_spec(
            synth_spec,
            seed=int(seed),
            split=eff_split,
            viewport_width=vp_w,
            viewport_height=vp_h,
        )
        raw_dash_max_q = dash_extra.get("max_questions")
        if raw_dash_max_q is None:
            raw_dash_max_q = dash_extra.get("questions_per_dashboard")
        if raw_dash_max_q is not None:
            dash_max_q = max(1, int(raw_dash_max_q))
        elif parsed.qa_types:
            dash_max_q = max(1, len(parsed.qa_types))
        elif dash_extra.get("multi_task"):
            dash_max_q = 3
        else:
            dash_max_q = 1
        dash_brief = str(parsed.brief or dash_extra.get("brief") or parsed.prompt or "").strip() or None
        qas = generate_dashboard_qa(
            dash,
            seed=int(seed) ^ 0x3A4B5C6D,
            qa_types=parsed.qa_types,
            max_questions=dash_max_q,
            brief=dash_brief,
            spec=synth_spec,
        )
        rendered_dash, dash_err = render_dashboard(
            dash,
            seed=int(seed) & 0xFFFFFFFF,
            renderer=renderer,
        )
        if rendered_dash is None:
            raise RuntimeError(f"dashboard render failed: {dash_err}")
        ok_png, png_err, png_w, png_h = _check_png_non_blank(rendered_dash.png)
        primary_qa = qas[0] if qas else None
        verifier_id = primary_qa.verifier_id if primary_qa is not None else "numeric_answer.v1"
        dash_tasks_payload = [
            {
                "task_id": f"dq{idx}_{q.qa_type}",
                "qa_type": q.qa_type,
                "prompt": q.prompt,
                "expected": q.reference,
                "reference": q.reference,
                "kind": q.kind,
                "verifier_id": q.verifier_id,
                "abs_tol": q.metadata.get("abs_tol"),
                "rel_tol": q.metadata.get("rel_tol"),
                "unit": q.metadata.get("unit"),
                "evidence_panels": list(q.evidence_panels),
                "required": True,
                "metadata": dict(q.metadata),
            }
            for idx, q in enumerate(qas)
        ]
        prompt = _compose_multitask_prompt(
            parsed.prompt,
            dash_tasks_payload,
            fallback_prompt=f"Analyze dashboard: {dash.title}",
        )
        dash_series_names: list[str] = []
        for p in dash.panels:
            if p.chart is not None:
                for s in p.chart.series:
                    if s.name and s.name not in dash_series_names:
                        dash_series_names.append(s.name)
        gt: dict[str, Any] = {
            **rendered_dash.ground_truth,
            "reference": primary_qa.reference if primary_qa is not None else None,
            "tasks": dash_tasks_payload,
            "qa_pairs": [
                {
                    "qa_type": q.qa_type,
                    "prompt": q.prompt,
                    "reference": q.reference,
                    "verifier_id": q.verifier_id,
                    "evidence_panels": list(q.evidence_panels),
                }
                for q in qas
            ],
            "mutations_applied": [],
            "verifier_id": verifier_id,
        }
        if primary_qa is not None:
            p_vc: dict[str, Any] = {}
            for tol_key in ("abs_tol", "rel_tol", "unit"):
                if primary_qa.metadata.get(tol_key) is not None:
                    p_vc[tol_key] = primary_qa.metadata[tol_key]
            if p_vc:
                gt["verifier_config"] = p_vc
                for k, v in p_vc.items():
                    gt[k] = v
        critic_issues = critique_vqa(gt, prompt=prompt)
        gt["critic_issues"] = critic_issues
        passed = bool(ok_png and primary_qa is not None and not critic_issues)
        return MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=rendered_dash.png,
            sample_rate=None,
            ground_truth=gt,
            prompt=prompt,
            verifier_id=verifier_id,
            quality={
                "passed": passed,
                "gate_results": [
                    {
                        "gate": "png_non_blank",
                        "passed": bool(ok_png),
                        "reason": png_err,
                        "metrics": {"width": png_w, "height": png_h},
                    },
                    {
                        "gate": "vqa_critic",
                        "passed": len(critic_issues) == 0,
                        "reason": critic_issues[0] if critic_issues else None,
                        "metrics": {
                            "panel_count": len(dash.panels),
                            "issue_count": len(critic_issues),
                        },
                    },
                ],
            },
            digest=compute_materialization_digest(
                media_kind="image",
                media_mime="image/png",
                media_bytes=rendered_dash.png,
                sample_rate=None,
                ground_truth=gt,
                prompt=prompt,
                verifier_id=verifier_id,
            ),
            metadata={
                "domain": "dashboard",
                "is_dashboard": True,
                "split": eff_split,
                "palette_id": dash.palette_id,
                "panel_count": len(dash.panels),
                "panel_types": [p.panel_type for p in dash.panels],
                "canvas_width": png_w,
                "canvas_height": png_h,
                "image_width": png_w,
                "image_height": png_h,
                "has_footnote": bool(dash.footnotes),
                "footnote_count": len(dash.footnotes),
                "series_names": dash_series_names,
                "verifier_ids": sorted({str(t["verifier_id"]) for t in dash_tasks_payload}),
                "seed": int(seed),
            },
        )

    domain = parsed.domain
    if domain in ("design_brief", "design_briefs"):
        synth_spec = SynthSpec(
            modality="multimodal_vqa",
            domain="design_briefs",
            count=1,
            seed=int(seed),
            languages=[parsed.language],
            difficulty=parsed.difficulty,
            field_schema=dict(parsed.field_schema),
            extra=dict(parsed.extra),
        )
        task, meta = mint_design_brief(synth_spec, index=0, seed=int(seed), split=eff_split)
        png = dw_pack.render_synthetic_target_png(task.document, max_dim=640)
        ok_png, png_err, png_w, png_h = _check_png_non_blank(png)
        ref_fields = {
            "headline": meta["headline"],
            "subtitle": meta["subtitle"],
            "element_count": meta["element_count"],
        }
        default_dw_prompt = (
            f"Inspect this DesignWorld target mockup ({meta['skin_label']}) and return a JSON "
            'object with exact keys "headline", "subtitle", and "element_count".'
        )
        prompt = (
            _ensure_prompt_has_field_keys(parsed.prompt, sorted(ref_fields.keys()))
            if parsed.prompt and parsed.prompt.strip()
            else default_dw_prompt
        )
        gt = {
            "fields": ref_fields,
            "field_types": {"headline": "string", "subtitle": "string", "element_count": "int"},
            "task_id": task.task_id,
            "mutations_applied": [],
            "verifier_id": "document_fields.v1",
        }
        return MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=png,
            sample_rate=None,
            ground_truth=gt,
            prompt=prompt,
            verifier_id="document_fields.v1",
            quality={
                "passed": bool(ok_png),
                "gate_results": [
                    {"gate": "png_non_blank", "passed": bool(ok_png), "reason": png_err, "metrics": {"width": png_w, "height": png_h}}
                ],
            },
            digest=compute_materialization_digest(
                media_kind="image",
                media_mime="image/png",
                media_bytes=png,
                sample_rate=None,
                ground_truth=gt,
                prompt=prompt,
                verifier_id="document_fields.v1",
            ),
            metadata={
                "domain": "design_brief",
                "split": eff_split,
                "image_width": png_w,
                "image_height": png_h,
                "seed": int(seed),
                **meta,
            },
        )

    if domain in ("watercolour", "watercolour_briefs"):
        synth_spec = SynthSpec(
            modality="multimodal_vqa",
            domain="watercolour_briefs",
            count=1,
            seed=int(seed),
            languages=[parsed.language],
            difficulty=parsed.difficulty,
            field_schema=dict(parsed.field_schema),
            extra=dict(parsed.extra),
        )
        task, meta = mint_watercolour_brief(synth_spec, index=0, seed=int(seed), split=eff_split)
        png = _render_watercolour_brief_card_png(task, mood=meta["palette_mood"])
        ok_png, png_err, png_w, png_h = _check_png_non_blank(png)
        ref_fields = {"subject": task.subject, "palette_mood": meta["palette_mood"]}
        default_wc_prompt = (
            "Extract the visible brief fields from this Watercolour brief card as a JSON "
            'object with exact keys "subject" and "palette_mood".'
        )
        prompt = (
            _ensure_prompt_has_field_keys(parsed.prompt, sorted(ref_fields.keys()))
            if parsed.prompt and parsed.prompt.strip()
            else default_wc_prompt
        )
        gt = {
            "fields": ref_fields,
            "field_types": {"subject": "string", "palette_mood": "string"},
            "task_id": task.task_id,
            "mutations_applied": [],
            "verifier_id": "document_fields.v1",
        }
        return MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=png,
            sample_rate=None,
            ground_truth=gt,
            prompt=prompt,
            verifier_id="document_fields.v1",
            quality={
                "passed": bool(ok_png),
                "gate_results": [
                    {"gate": "png_non_blank", "passed": bool(ok_png), "reason": png_err, "metrics": {"width": png_w, "height": png_h}}
                ],
            },
            digest=compute_materialization_digest(
                media_kind="image",
                media_mime="image/png",
                media_bytes=png,
                sample_rate=None,
                ground_truth=gt,
                prompt=prompt,
                verifier_id="document_fields.v1",
            ),
            metadata={
                "domain": "watercolour",
                "split": eff_split,
                "image_width": png_w,
                "image_height": png_h,
                "seed": int(seed),
                **meta,
            },
        )

    if domain == "custom_html" or (parsed.custom_html and parsed.custom_html.strip()):
        if not parsed.custom_html or not parsed.custom_html.strip():
            raise ValueError("domain='custom_html' requires non-empty custom_html")
        vp_w = int(parsed.viewport_width or parsed.width or (390 if is_mobile else 1024))
        vp_h = int(parsed.viewport_height or parsed.height or (844 if is_mobile else 680))
        html_doc, pinned_fonts = prepare_custom_document_html(
            parsed.custom_html,
            split=eff_split,
            language=parsed.language,
        )
        html_doc, applied_muts = _apply_html_visual_mutations(html_doc, mut_dicts, is_chart=False)
        rendered = render_document_html(
            html_doc,
            width=vp_w,
            height=vp_h,
            seed=int(seed) & 0xFFFFFFFF,
            template_family="visual_custom_html",
            template_variant="custom_html",
            font_paths=pinned_fonts,
            renderer=renderer,
        )
        ok_png, png_err, png_w, png_h = _check_png_non_blank(rendered.png_bytes)
        fields, field_types = extract_fields_from_gt(rendered.gt_elements)
        layout_regions = extract_layout_regions_from_gt(
            rendered.gt_elements, width=rendered.image_width, height=rendered.image_height
        )
        page_text = extract_page_text_from_gt(rendered.gt_elements)
        verifier_id = "document_fields.v1" if fields else "layout_detection.v1"
        default_custom_prompt = (
            f"Extract the visible fields from this visual screen as JSON with keys: {', '.join(sorted(fields))}."
            if fields
            else "Analyze and transcribe the visible visual elements."
        )
        if parsed.prompt and parsed.prompt.strip():
            prompt = (
                _ensure_prompt_has_field_keys(parsed.prompt, sorted(fields.keys()))
                if fields
                else parsed.prompt
            )
        else:
            prompt = default_custom_prompt
        gt = {
            "fields": fields,
            "field_types": field_types,
            "layout_regions": layout_regions,
            "page_text": page_text,
            "mutations_applied": applied_muts,
            "verifier_id": verifier_id,
        }
        has_gt = len(rendered.gt_elements) > 0
        passed = bool(ok_png and has_gt and not rendered.errors)
        return MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=rendered.png_bytes,
            sample_rate=None,
            ground_truth=gt,
            prompt=prompt,
            verifier_id=verifier_id,
            quality={
                "passed": passed,
                "gate_results": [
                    {"gate": "png_non_blank", "passed": bool(ok_png), "reason": png_err, "metrics": {"width": png_w, "height": png_h}},
                    {"gate": "dom_gt_present", "passed": has_gt, "reason": None if has_gt else "no_gt_elements", "metrics": {"gt_count": len(rendered.gt_elements)}},
                ],
            },
            digest=compute_materialization_digest(
                media_kind="image",
                media_mime="image/png",
                media_bytes=rendered.png_bytes,
                sample_rate=None,
                ground_truth=gt,
                prompt=prompt,
                verifier_id=verifier_id,
            ),
            metadata={
                "domain": "custom_html",
                "split": eff_split,
                "image_width": rendered.image_width,
                "image_height": rendered.image_height,
                "seed": int(seed),
            },
        )

    if domain == "ui":
        extra_ui = dict(parsed_extra)
        ui_task_types = _normalize_ui_task_types(parsed.ui_task_types, extra_ui)

        raw_skin_candidate = extra_ui.get("skin") or extra_ui.get("saas_skin")
        raw_vp_preset = extra_ui.get("viewport_preset") or extra_ui.get("viewport")
        wants_saas_features = bool(
            raw_skin_candidate
            or extra_ui.get("overlays")
            or extra_ui.get("disabled_lookalike")
            or extra_ui.get("disabled_lookalikes")
            or extra_ui.get("target_label")
            or extra_ui.get("target_controls")
            or "grounding" in ui_task_types
            or (
                isinstance(raw_vp_preset, str)
                and raw_vp_preset.strip().lower()
                in ("desktop", "desktop_1440", "mobile", "mobile_375", "1440x900", "375x812")
            )
            or (
                parsed.screen_type is not None
                and parsed.screen_type not in SCREEN_TYPES
                and resolve_saas_skin(parsed.screen_type) is not None
            )
        )

        resolved_skin: str | None = None
        if raw_skin_candidate:
            resolved_skin = resolve_saas_skin(str(raw_skin_candidate)) or str(raw_skin_candidate)
        elif wants_saas_features:
            resolved_skin = (
                resolve_saas_skin(parsed.screen_type)
                or SAAS_SKINS[int(seed) % len(SAAS_SKINS)]
            )

        screen_type: ScreenType = (
            parsed.screen_type  # type: ignore[assignment]
            if parsed.screen_type in SCREEN_TYPES
            else SCREEN_TYPES[int(seed) % len(SCREEN_TYPES)]
        )

        norm_vp_preset: str | None = None
        explicit_vp_dims: tuple[int, int] | None = None
        if isinstance(raw_vp_preset, Mapping):
            _rw = raw_vp_preset.get("width")
            _rh = raw_vp_preset.get("height")
            if isinstance(_rw, (int, float)) and isinstance(_rh, (int, float)) and not isinstance(_rw, bool) and not isinstance(_rh, bool):
                explicit_vp_dims = (int(_rw), int(_rh))
        elif raw_vp_preset:
            norm_vp_preset = normalize_viewport_preset(str(raw_vp_preset))
        if explicit_vp_dims is not None:
            def_w, def_h = explicit_vp_dims
        elif norm_vp_preset is not None and norm_vp_preset in UI_VIEWPORT_PRESETS:
            def_w, def_h = UI_VIEWPORT_PRESETS[norm_vp_preset]
        elif resolved_skin and is_mobile:
            norm_vp_preset = "mobile_375"
            def_w, def_h = UI_VIEWPORT_PRESETS["mobile_375"]
        elif resolved_skin:
            norm_vp_preset = "desktop_1440"
            def_w, def_h = UI_VIEWPORT_PRESETS["desktop_1440"]
        elif is_mobile:
            def_w, def_h = (390, 844)
        else:
            def_w, def_h = (1280, 840)

        vp_w = int(parsed.viewport_width or parsed.width or def_w)
        vp_h = int(parsed.viewport_height or parsed.height or def_h)
        if resolved_skin:
            extra_ui["skin"] = resolved_skin
            if norm_vp_preset:
                extra_ui["viewport_preset"] = norm_vp_preset
            elif vp_w <= 520:
                extra_ui["viewport_preset"] = "mobile_375"
            else:
                extra_ui["viewport_preset"] = "desktop_1440"

        # If a SaaS screen already uses real <dialog open> modal overlays, route modal_occlusion
        # mutation parameters into the real dialog rather than injecting a duplicate fixed card.
        mut_dicts_for_html: list[dict[str, Any]] = []
        extra_applied_muts: list[dict[str, Any]] = []
        raw_overlays = extra_ui.get("overlays")
        overlays_list = (
            [str(o).strip().lower() for o in raw_overlays if str(o).strip()]
            if isinstance(raw_overlays, Sequence) and not isinstance(raw_overlays, (str, bytes))
            else ([str(raw_overlays).strip().lower()] if isinstance(raw_overlays, str) and raw_overlays.strip() else [])
        )
        has_real_modal = any(o in ("modal", "dialog", "modal_dialog") for o in overlays_list)
        for mut in mut_dicts:
            op = str(mut.get("op") or "").strip().lower()
            if op == "modal_occlusion" and resolved_skin and has_real_modal:
                if mut.get("title") and "modal_title" not in extra_ui:
                    extra_ui["modal_title"] = str(mut["title"])
                if mut.get("message") and "modal_body" not in extra_ui:
                    extra_ui["modal_body"] = str(mut["message"])
                extra_applied_muts.append(
                    {
                        "operator": "modal_occlusion",
                        "title": str(mut.get("title") or extra_ui.get("modal_title") or "Modal"),
                        "real_dialog": True,
                    }
                )
            else:
                mut_dicts_for_html.append(mut)

        synth_spec = SynthSpec(
            modality="multimodal_vqa",
            domain="ui",
            count=1,
            seed=int(seed),
            languages=[parsed.language],
            difficulty=parsed.difficulty,
            field_schema=dict(parsed.field_schema),
            extra=extra_ui,
        )
        screen = generate_ui_screen_spec(synth_spec, seed=int(seed), split=eff_split, screen_type=screen_type)
        mutated_html, applied_muts = _apply_html_visual_mutations(
            screen.html, mut_dicts_for_html, is_chart=False
        )
        applied_muts = [*extra_applied_muts, *applied_muts]
        screen = replace(screen, html=mutated_html)
        rendered_page = _render_html_with_optional_renderer(
            screen.html,
            width=vp_w,
            height=vp_h,
            seed=int(seed) & 0xFFFFFFFF,
            readback=DOM_GT_READBACK_JS,
            renderer=renderer,
        )
        ok_png, png_err, png_w, png_h = _check_png_non_blank(rendered_page.png)
        ok_ui, ui_err, _w, _h, readback, regions = validate_ui_readback_and_extract_boxes(
            rendered_page, screen
        )
        # Mobile viewport intentionally narrows layouts and may wrap/scroll; allow if PNG + DOM GT valid.
        is_mobile_eff = is_mobile or vp_w <= 520 or screen.viewport_preset in ("mobile_375", "mobile")
        effective_ok = bool(ok_png and (ok_ui or (is_mobile_eff and readback is not None)))
        grounding_info = extract_ui_grounding_targets(
            readback, image_width=png_w or vp_w, image_height=png_h or vp_h
        )
        single_ui_task_requested = len(ui_task_types) == 1
        tasks = build_ui_tasks(
            screen,
            image_width=png_w or vp_w,
            image_height=png_h or vp_h,
            layout_regions=regions or [],
            seed=(int(seed) ^ 0x5A5A5A5A),
            task_types=ui_task_types or UI_TASK_TYPES,
            readback=readback,
            split=eff_split,
            custom_prompt=parsed.prompt if single_ui_task_requested else None,
            target_label=screen.target_label,
        )
        primary_task = tasks[0] if tasks else None
        verifier_id = primary_task.verifier_id if primary_task is not None else "document_fields.v1"
        ui_tasks_payload = [
            {
                "task_id": f"task_{idx}_{t.task_kind}",
                "task_kind": t.task_kind,
                "family": t.family,
                "prompt": t.prompt,
                "expected": t.reference,
                "reference": t.reference,
                "kind": t.kind,
                "verifier_id": t.verifier_id,
                "abs_tol": t.metadata.get("abs_tol"),
                "rel_tol": t.metadata.get("rel_tol"),
                "required": True,
                "metadata": dict(t.metadata),
            }
            for idx, t in enumerate(tasks)
        ]
        if ui_tasks_payload:
            prompt = _compose_multitask_prompt(
                parsed.prompt,
                ui_tasks_payload,
                fallback_prompt="Analyze the UI screenshot.",
                single_task_already_framed=single_ui_task_requested and len(ui_tasks_payload) == 1,
            )
        elif parsed.prompt and parsed.prompt.strip():
            # Never append fields-JSON contract unless this is strictly a document_fields.v1 task.
            if (
                verifier_id == "document_fields.v1"
                and ui_task_types == ("fields",)
                and screen.fields
            ):
                prompt = _ensure_prompt_has_field_keys(parsed.prompt, sorted(screen.fields.keys()))
            else:
                prompt = parsed.prompt
        else:
            prompt = "Analyze the UI screenshot."

        overlays_rendered: list[str] = list(screen.overlays)
        if any(m.get("operator") == "modal_occlusion" for m in applied_muts) and "modal" not in overlays_rendered:
            overlays_rendered.append("modal")

        gt = {
            "fields": dict(screen.fields),
            "field_types": dict(screen.field_types),
            "layout_regions": regions or [],
            "interactive_elements": grounding_info["interactive_elements"],
            "grounding_targets": grounding_info["clickable_targets"],
            "occluded_targets": grounding_info["occluded_targets"],
            "disabled_targets": grounding_info["disabled_targets"],
            "excluded_occluded_ids": grounding_info["excluded_occluded_ids"],
            "excluded_disabled_ids": grounding_info["excluded_disabled_ids"],
            "overlays_rendered": overlays_rendered,
            "primary_reference": primary_task.reference if primary_task is not None else dict(screen.fields),
            "tasks": ui_tasks_payload,
            "mutations_applied": applied_muts,
            "verifier_id": verifier_id,
        }
        critic_issues = critique_vqa(gt, prompt=prompt)
        gt["critic_issues"] = critic_issues
        return MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=rendered_page.png,
            sample_rate=None,
            ground_truth=gt,
            prompt=prompt,
            verifier_id=verifier_id,
            quality={
                "passed": effective_ok and bool(tasks) and not critic_issues,
                "gate_results": [
                    {"gate": "png_non_blank", "passed": bool(ok_png), "reason": png_err, "metrics": {"width": png_w, "height": png_h}},
                    {"gate": "ui_dom_readback", "passed": effective_ok, "reason": None if effective_ok else ui_err, "metrics": {"regions": len(regions or ())}},
                    {"gate": "vqa_critic", "passed": len(critic_issues) == 0, "reason": critic_issues[0] if critic_issues else None, "metrics": {"issue_count": len(critic_issues)}},
                ],
            },
            digest=compute_materialization_digest(
                media_kind="image",
                media_mime="image/png",
                media_bytes=rendered_page.png,
                sample_rate=None,
                ground_truth=gt,
                prompt=prompt,
                verifier_id=verifier_id,
            ),
            metadata={
                "domain": "ui",
                "screen_type": screen.screen_type,
                "skin": screen.skin,
                "theme_id": screen.theme_id,
                "split": eff_split,
                "image_width": png_w,
                "image_height": png_h,
                "viewport_width": png_w or vp_w,
                "viewport_height": png_h or vp_h,
                "overlays_rendered": overlays_rendered,
                "target_label": screen.target_label,
                "verifier_ids": sorted({str(t["verifier_id"]) for t in ui_tasks_payload}),
                "seed": int(seed),
            },
        )

    # Default: charts
    extra_cfg = dict(parsed_extra)
    if "overlapping_labels" in mut_ops:
        extra_cfg["data_labels_shown"] = True
    field_schema_cfg = dict(parsed.field_schema)
    if parsed.title and "title" not in field_schema_cfg:
        field_schema_cfg["title"] = parsed.title
    if parsed_extra.get("series_names") and "series_names" not in field_schema_cfg:
        field_schema_cfg["series_names"] = list(parsed_extra["series_names"])
    if "dense_legend" in mut_ops and "series_names" not in field_schema_cfg:
        field_schema_cfg["series_names"] = [
            "North America Core",
            "EMEA Enterprise",
            "APAC Growth",
            "LATAM Retail",
            "Partner Indirect",
        ]
    if "dual_axis_trap" in mut_ops:
        chart_type: ChartType = "dual_axis"
    elif parsed.chart_type in CHART_TYPES:
        chart_type = parsed.chart_type  # type: ignore[assignment]
    elif "dense_legend" in mut_ops:
        chart_type = "grouped_bar"
    else:
        chart_type = CHART_TYPES[int(seed) % len(CHART_TYPES)]
    svg_w = int(parsed.width or (370 if is_mobile else 960))
    svg_h = int(parsed.height or (520 if is_mobile else 560))
    vp_w = int(parsed.viewport_width or (390 if is_mobile else 1024))
    vp_h = int(parsed.viewport_height or (640 if is_mobile else 680))
    synth_spec = SynthSpec(
        modality="multimodal_vqa",
        domain="charts",
        count=1,
        seed=int(seed),
        languages=[parsed.language],
        difficulty=parsed.difficulty,
        field_schema=field_schema_cfg,
        extra=extra_cfg,
    )
    chart = generate_chart_spec(synth_spec, seed=int(seed), split=eff_split, chart_type=chart_type)
    if svg_w != 960 or svg_h != 560:
        colliding = tuple(sorted(detect_colliding_value_labels(chart, width=svg_w, height=svg_h)))
        chart = replace(chart, colliding_label_points=colliding)
    raw_chart_max_q = extra_cfg.get("max_questions")
    if raw_chart_max_q is None:
        raw_chart_max_q = extra_cfg.get("questions_per_chart")
    if raw_chart_max_q is not None:
        chart_max_q = max(1, int(raw_chart_max_q))
    elif parsed.qa_types:
        chart_max_q = max(1, len(parsed.qa_types))
    elif extra_cfg.get("multi_task"):
        chart_max_q = 2
    else:
        chart_max_q = 1
    qas = generate_chart_qa(
        chart,
        seed=int(seed) ^ 0x1F2E3D4C,
        qa_types=parsed.qa_types,
        max_questions=chart_max_q,
    )
    doc_html = chart_to_html(chart, width=svg_w, height=svg_h)
    doc_html, applied_muts = _apply_html_visual_mutations(doc_html, mut_dicts, is_chart=True)
    rendered_page = _render_html_with_optional_renderer(
        doc_html,
        width=vp_w,
        height=vp_h,
        seed=int(seed) & 0xFFFFFFFF,
        renderer=renderer,
    )
    ok_png, png_err, png_w, png_h = _check_png_non_blank(rendered_page.png)
    mark_geom = compute_chart_mark_geometry(chart, width=svg_w, height=svg_h)
    primary_qa = qas[0] if qas else None
    verifier_id = primary_qa.verifier_id if primary_qa is not None else "numeric_answer.v1"
    primary_verifier_config: dict[str, Any] = {}
    if primary_qa is not None:
        for tol_key in ("abs_tol", "rel_tol", "unit"):
            if primary_qa.metadata.get(tol_key) is not None:
                primary_verifier_config[tol_key] = primary_qa.metadata[tol_key]

    qa_pairs_payload: list[dict[str, Any]] = []
    chart_tasks_payload: list[dict[str, Any]] = []
    for idx, q in enumerate(qas):
        q_abs_tol = q.metadata.get("abs_tol")
        q_rel_tol = q.metadata.get("rel_tol")
        q_unit = q.metadata.get("unit")
        qa_entry: dict[str, Any] = {
            "qa_type": q.qa_type,
            "prompt": q.prompt,
            "reference": q.reference,
            "verifier_id": q.verifier_id,
        }
        if q_abs_tol is not None:
            qa_entry["abs_tol"] = q_abs_tol
        if q_rel_tol is not None:
            qa_entry["rel_tol"] = q_rel_tol
        if q_unit is not None:
            qa_entry["unit"] = q_unit
        qa_pairs_payload.append(qa_entry)
        chart_tasks_payload.append(
            {
                "task_id": f"q{idx}_{q.qa_type}",
                "qa_type": q.qa_type,
                "prompt": q.prompt,
                "expected": q.reference,
                "reference": q.reference,
                "kind": q.kind,
                "verifier_id": q.verifier_id,
                "abs_tol": q_abs_tol,
                "rel_tol": q_rel_tol,
                "unit": q_unit,
                "required": True,
                "metadata": dict(q.metadata),
            }
        )

    prompt = _compose_multitask_prompt(
        parsed.prompt,
        chart_tasks_payload,
        fallback_prompt=f"Analyze the chart: {chart.title}",
    )

    gt = {
        "title": chart.title,
        "categories": list(chart.categories),
        "series": [{"name": s.name, "values": list(s.values)} for s in chart.series],
        "marks": mark_geom["marks"],
        "label_boxes": mark_geom["label_boxes"],
        "min_text_px": mark_geom["min_font_px"],
        "reference": primary_qa.reference if primary_qa is not None else None,
        "qa_pairs": qa_pairs_payload,
        "tasks": chart_tasks_payload,
        "mutations_applied": applied_muts,
        "verifier_id": verifier_id,
    }
    if chart.secondary_y_label:
        gt["secondary_y_label"] = chart.secondary_y_label
        gt["secondary_unit"] = chart.secondary_unit
        gt["secondary_series_indices"] = list(chart.secondary_series_indices)
    if chart.waterfall_cumulative:
        gt["waterfall_roles"] = list(chart.waterfall_roles)
        gt["waterfall_cumulative"] = list(chart.waterfall_cumulative)
    if chart.regression_stats:
        gt["regression_stats"] = dict(chart.regression_stats)
    if chart.event_annotations:
        gt["event_annotations"] = [dict(e) for e in chart.event_annotations]
    if chart.regime_bands:
        gt["regime_bands"] = [dict(b) for b in chart.regime_bands]
    if primary_verifier_config:
        gt["verifier_config"] = dict(primary_verifier_config)
        for tol_key, tol_val in primary_verifier_config.items():
            gt[tol_key] = tol_val
    # Skip label-collision critic failure only when the user explicitly injected overlapping_labels stress.
    critic_gt = dict(gt)
    if "overlapping_labels" in mut_ops:
        critic_gt.pop("label_boxes", None)
    critic_issues = critique_vqa(critic_gt, prompt=prompt)
    gt["critic_issues"] = critic_issues
    passed = bool(ok_png and not rendered_page.errors and primary_qa is not None and not critic_issues)
    chart_meta: dict[str, Any] = {
        "domain": "charts",
        "is_dashboard": False,
        "panel_count": 1,
        "has_footnote": False,
        "series_names": [s.name for s in chart.series],
        "split": eff_split,
        "canvas_width": png_w,
        "canvas_height": png_h,
        "image_width": png_w,
        "image_height": png_h,
        "seed": int(seed),
        **chart_summary_metadata(chart),
    }
    if primary_verifier_config:
        chart_meta["verifier_config"] = dict(primary_verifier_config)
        for tol_key, tol_val in primary_verifier_config.items():
            chart_meta[tol_key] = tol_val
    return MaterializationResult(
        media_kind="image",
        media_mime="image/png",
        media_bytes=rendered_page.png,
        sample_rate=None,
        ground_truth=gt,
        prompt=prompt,
        verifier_id=verifier_id,
        quality={
            "passed": passed,
            "gate_results": [
                {"gate": "png_non_blank", "passed": bool(ok_png), "reason": png_err, "metrics": {"width": png_w, "height": png_h}},
                {"gate": "chart_qa_generated", "passed": primary_qa is not None, "reason": None if primary_qa is not None else "no_valid_qa", "metrics": {"qa_count": len(qas)}},
                {"gate": "vqa_critic", "passed": len(critic_issues) == 0, "reason": critic_issues[0] if critic_issues else None, "metrics": {"issue_count": len(critic_issues)}},
            ],
        },
        digest=compute_materialization_digest(
            media_kind="image",
            media_mime="image/png",
            media_bytes=rendered_page.png,
            sample_rate=None,
            ground_truth=gt,
            prompt=prompt,
            verifier_id=verifier_id,
        ),
        metadata=chart_meta,
    )


__all__ = [
    "MULTIMODAL_GENERATOR_VERSION",
    "SUPPORTED_MULTIMODAL_DOMAINS",
    "SUPPORTED_VISUAL_MUTATIONS",
    "build_multimodal_corpus",
    "generate_multimodal_rows",
    "materialize_visual",
]
