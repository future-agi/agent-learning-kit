"""End-to-end Synthetic OCR & Document Factory: row generation and sealed corpus builds."""

from __future__ import annotations

import json
import random
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...harness.corpora.latex import canonical_latex, normalize_latex
from ...harness.corpora.layout import score_layout
from ...harness.corpora.manifest import MAX_BLIND_TASKS, RenderPolicy
from ...harness.corpora.verdict import PredictionRecord, document_fields_verifier
from ...harness.page_render import PageRenderError
from ...harness.terminal_verdict import Status
from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
from ..rows import DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES, SynthRow, plan_doc_splits, write_synth_parquet
from ..seal import SealedSyntheticCorpus, seal_synthetic_corpus
from ..spec import SynthSpec
from ._pools import (
    is_indic_language,
    normalize_language_code,
    resolve_domain_families,
)
from .degrade import VALID_SCAN_PROFILES, DegradedDocument, degrade_document
from .render import (
    RenderedDocument,
    extract_fields_from_gt,
    extract_layout_regions_from_gt,
    extract_page_text_from_gt,
    make_document_quality_gate,
    render_document_html,
)
from .templates import RenderedTemplateSpec, build_document_template

GENERATOR_VERSION = "document_factory.v1"
VALID_TASK_FAMILIES: tuple[str, ...] = ("fields", "page_ocr", "layout", "latex")
_MULTILINGUAL_OCR_SUPPORTED_FAMILIES: frozenset[str] = frozenset(
    {"page_ocr", "section_ocr", "layout_detection", "mcq_vqa", "descriptive_vqa"}
)
_FIELD_ORIENTED_FAMILIES: frozenset[str] = frozenset(
    {"invoice", "receipt", "table", "kyc_form", "bank_statement"}
)

SealResult = SealedSyntheticCorpus


@dataclass(frozen=True)
class _CandidateRenderFailure:
    """Sentinel returned inside rejection sampling when a candidate hits ``PageRenderError``."""

    reason: str
    detail: str


def default_task_families_for_domain(domain: str, languages: Sequence[str] = ("en",)) -> tuple[str, ...]:
    """Return sensible default task families for a ``SynthSpec.domain``."""
    doc_families = resolve_domain_families(domain)
    if doc_families == ("latex_sheet",):
        return ("latex",)
    if doc_families == ("indic_letter",):
        return ("page_ocr",)
    if doc_families == ("article",):
        return ("page_ocr", "layout")
    if len(doc_families) == 1 and doc_families[0] in _FIELD_ORIENTED_FAMILIES:
        return ("fields",)
    if all(f in _FIELD_ORIENTED_FAMILIES for f in doc_families):
        return ("fields",)
    if any(is_indic_language(lang) for lang in languages) and len(doc_families) == 1:
        return ("page_ocr",)
    return ("page_ocr",)


def _resolve_task_families(spec: SynthSpec) -> tuple[str, ...]:
    raw = spec.extra.get("task_families")
    if raw is None:
        return default_task_families_for_domain(spec.domain, spec.languages)
    if isinstance(raw, str):
        items = [p.strip().lower() for p in raw.split(",") if p.strip()]
    elif isinstance(raw, Sequence):
        items = [str(p).strip().lower() for p in raw if str(p).strip()]
    else:
        raise ValueError(f"spec.extra['task_families'] must be a sequence or string, got {type(raw).__name__}")
    if not items:
        raise ValueError("spec.extra['task_families'] cannot be empty")
    deduped: list[str] = []
    for item in items:
        if item not in VALID_TASK_FAMILIES:
            raise ValueError(
                f"unknown document task family {item!r}; expected one of {VALID_TASK_FAMILIES}"
            )
        if item not in deduped:
            deduped.append(item)
    return tuple(deduped)


def _resolve_profile_for_doc(spec_profile: str, doc_index: int) -> str:
    cleaned = spec_profile.strip().lower()
    if cleaned == "mixed":
        return VALID_SCAN_PROFILES[doc_index % len(VALID_SCAN_PROFILES)]
    if cleaned not in VALID_SCAN_PROFILES:
        raise ValueError(
            f"unknown perturb_profile {spec_profile!r}; expected one of {VALID_SCAN_PROFILES} or 'mixed'"
        )
    return cleaned


def _pad_box(box: Sequence[float], width: int, height: int, pad: float = 8.0) -> list[float]:
    w = float(width)
    h = float(height)
    x0 = round(max(0.0, float(box[0]) - pad), 2)
    y0 = round(max(0.0, float(box[1]) - pad), 2)
    x1 = round(min(w, float(box[2]) + pad), 2)
    y1 = round(min(h, float(box[3]) + pad), 2)
    return [x0, y0, x1, y1]


def _check_post_degrade_payloads(
    template_spec: RenderedTemplateSpec,
    degraded: DegradedDocument,
    *,
    task_families: Sequence[str],
) -> QualityGateResult:
    """Validate that surviving post-degradation GT satisfies every requested verifier contract."""
    w = degraded.image_width
    h = degraded.image_height

    if "fields" in task_families:
        fields, field_types = extract_fields_from_gt(degraded.surviving_elements)
        if not fields:
            return QualityGateResult.reject("no_surviving_fields")
        # Confirm every surviving field passes document_fields_verifier reference validation.
        probe_record = PredictionRecord(
            task="probe",
            family="document_fields",
            language=template_spec.language,
            script=template_spec.script,
            answer=json.dumps(fields, ensure_ascii=False, sort_keys=True),
            kind="fields",
            reference=fields,
            metadata={"field_types": field_types},
        )
        decision = document_fields_verifier(probe_record)
        if decision.status != Status.PASSED:
            return QualityGateResult.reject(
                "invalid_field_reference",
                verifier_status=decision.status.value,
            )

    if "page_ocr" in task_families:
        if degraded.unreadable_rect_indices:
            return QualityGateResult.reject(
                "page_ocr_gt_occluded",
                unreadable_rect_indices=list(degraded.unreadable_rect_indices),
                dropped_keys=list(degraded.dropped_keys),
            )
        page_text = extract_page_text_from_gt(degraded.surviving_elements)
        if not page_text.strip():
            return QualityGateResult.reject("empty_page_ocr_text")

    if "layout" in task_families:
        regions = extract_layout_regions_from_gt(degraded.surviving_elements, width=w, height=h)
        if not regions:
            return QualityGateResult.reject("no_surviving_layout_regions")
        try:
            score_layout(json.dumps(regions), regions, width=w, height=h)
        except ValueError:
            return QualityGateResult.reject("invalid_layout_regions")

    if "latex" in task_families and template_spec.family == "latex_sheet":
        if not template_spec.latex_expressions:
            return QualityGateResult.reject("missing_latex_expression")
        expr = template_spec.latex_expressions[0]
        if not canonical_latex(normalize_latex(expr)):
            return QualityGateResult.reject("invalid_latex_reference")
        formula_el = next(
            (el for el in degraded.surviving_elements if el.role == "formula"),
            None,
        )
        if formula_el is None:
            return QualityGateResult.reject("formula_occluded_or_missing")

    return QualityGateResult.ok(
        surviving_gt=len(degraded.surviving_elements),
        dropped_gt=len(degraded.dropped_keys),
    )


def _build_rows_for_document(
    *,
    doc_id: str,
    split: str,
    template_spec: RenderedTemplateSpec,
    degraded: DegradedDocument,
    task_families: Sequence[str],
) -> list[SynthRow]:
    w = degraded.image_width
    h = degraded.image_height
    is_indic = template_spec.family == "indic_letter" or is_indic_language(template_spec.language)

    common_labels = {
        "document_family": template_spec.family,
        "template_family": template_spec.family,
        "template_variant": template_spec.variant,
        "noise_tier": degraded.profile,
        "difficulty": template_spec.difficulty,
    }
    labels_json = json.dumps(common_labels, ensure_ascii=False, sort_keys=True)

    base_meta: dict[str, Any] = {
        "normalization": "nfc-whitespace.v1",
        "page_width": w,
        "page_height": h,
        "image_width": w,
        "image_height": h,
        "template_family": template_spec.family,
        "template_variant": template_spec.variant,
        "perturb_profile": degraded.profile,
        "dropped_gt_count": len(degraded.dropped_keys),
    }

    rows: list[SynthRow] = []
    for tf in task_families:
        if tf == "fields":
            fields, field_types = extract_fields_from_gt(degraded.surviving_elements)
            if not fields:
                continue
            key_list = ", ".join(sorted(fields.keys()))
            prompt = (
                f"Extract the following fields from this {template_spec.family.replace('_', ' ')} "
                f"image and return a single JSON object with exact keys: {key_list}."
            )
            meta = {**base_meta, "field_types": field_types}
            rows.append(
                SynthRow(
                    row_key=f"{doc_id}:fields",
                    doc_id=doc_id,
                    split=split,
                    family="document_fields",
                    language=template_spec.language,
                    script=template_spec.script,
                    prompt=prompt,
                    reference_json=json.dumps(fields, ensure_ascii=False, sort_keys=True),
                    kind="fields",
                    verifier_id="document_fields.v1",
                    error_unit="",
                    labels_json=labels_json,
                    metadata_json=json.dumps(meta, ensure_ascii=False, sort_keys=True),
                    media_kind="image",
                    media_bytes=degraded.png_bytes,
                    media_mime="image/png",
                    sample_rate=None,
                )
            )
        elif tf == "page_ocr":
            page_text = extract_page_text_from_gt(degraded.surviving_elements)
            if not page_text.strip():
                continue
            verifier_id = "multilingual_ocr.v1" if is_indic else "ocr_cer.v1"
            lang_hint = (
                f" ({template_spec.language}/{template_spec.script} script)" if is_indic else ""
            )
            prompt = (
                f"Transcribe all visible text on this {template_spec.family.replace('_', ' ')} "
                f"document page{lang_hint} in reading order."
            )
            rows.append(
                SynthRow(
                    row_key=f"{doc_id}:page_ocr",
                    doc_id=doc_id,
                    split=split,
                    family="page_ocr",
                    language=template_spec.language,
                    script=template_spec.script,
                    prompt=prompt,
                    reference_json=json.dumps(page_text, ensure_ascii=False),
                    kind="text",
                    verifier_id=verifier_id,
                    error_unit="cer",
                    labels_json=labels_json,
                    metadata_json=json.dumps(base_meta, ensure_ascii=False, sort_keys=True),
                    media_kind="image",
                    media_bytes=degraded.png_bytes,
                    media_mime="image/png",
                    sample_rate=None,
                )
            )
        elif tf == "layout":
            regions = extract_layout_regions_from_gt(degraded.surviving_elements, width=w, height=h)
            if not regions:
                continue
            prompt = (
                f"Detect all document layout regions on this {w}x{h} page. Return a JSON array of "
                'objects with keys "label" (one of: text, title, caption, table, image, formula) '
                'and "bbox" ([x0, y0, x1, y1] in pixel coordinates).'
            )
            rows.append(
                SynthRow(
                    row_key=f"{doc_id}:layout",
                    doc_id=doc_id,
                    split=split,
                    family="layout_detection",
                    language=template_spec.language,
                    script=template_spec.script,
                    prompt=prompt,
                    reference_json=json.dumps(regions, ensure_ascii=False, sort_keys=True),
                    kind="boxes",
                    verifier_id="layout_detection.v1",
                    error_unit="",
                    labels_json=labels_json,
                    metadata_json=json.dumps(base_meta, ensure_ascii=False, sort_keys=True),
                    media_kind="image",
                    media_bytes=degraded.png_bytes,
                    media_mime="image/png",
                    sample_rate=None,
                )
            )
        elif tf == "latex" and template_spec.family == "latex_sheet" and template_spec.latex_expressions:
            expr = template_spec.latex_expressions[0]
            formula_el = next(
                (el for el in degraded.surviving_elements if el.role == "formula"),
                None,
            )
            if formula_el is None:
                continue
            crop_box = _pad_box(formula_el.bbox, w, h, pad=10.0)
            meta = {
                **base_meta,
                "katex_typeset": template_spec.katex_used,
                "region": {"box": crop_box},
            }
            prompt = "Transcribe the displayed mathematical equation into canonical LaTeX."
            rows.append(
                SynthRow(
                    row_key=f"{doc_id}:latex",
                    doc_id=doc_id,
                    split=split,
                    family="latex_ocr",
                    language=template_spec.language,
                    script=template_spec.script,
                    prompt=prompt,
                    reference_json=json.dumps(expr, ensure_ascii=False),
                    kind="text",
                    verifier_id="latex_ocr_cer.v1",
                    error_unit="cer",
                    labels_json=labels_json,
                    metadata_json=json.dumps(meta, ensure_ascii=False, sort_keys=True),
                    media_kind="image",
                    media_bytes=degraded.png_bytes,
                    media_mime="image/png",
                    sample_rate=None,
                )
            )
    return rows


def generate_document_rows(spec: SynthSpec) -> tuple[list[SynthRow], QualityStats]:
    """Generate deterministic, quality-gated synthetic OCR & document ``SynthRow`` tasks."""
    if spec.modality != "ocr_document":
        raise ValueError(
            f"generate_document_rows requires modality='ocr_document', got {spec.modality!r}"
        )

    doc_families = resolve_domain_families(spec.domain)
    task_families = _resolve_task_families(spec)
    if task_families == ("latex",) and "latex_sheet" not in doc_families:
        raise ValueError(
            f"task_families=('latex',) requires domain including 'latex_sheet', got {spec.domain!r}"
        )

    extra_operators = spec.extra.get("extra_operators")
    perturb_params = spec.extra.get("perturb_params")
    font_paths = tuple(str(p) for p in (spec.extra.get("font_paths") or ()))
    katex_dir = spec.extra.get("katex_dir")
    max_retries = int(spec.extra.get("max_retries", 3))
    deadline_seconds = float(spec.extra.get("render_deadline_seconds", 60.0))

    doc_ids = [f"doc_{spec.spec_digest[:8]}_{i:05d}" for i in range(spec.count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    render_gate = make_document_quality_gate(font_paths=font_paths or None)

    stats = QualityStats()
    rows: list[SynthRow] = []

    for idx, doc_id in enumerate(doc_ids):
        split = split_map[doc_id]
        doc_family = doc_families[idx % len(doc_families)]
        raw_lang = spec.languages[idx % len(spec.languages)]
        lang = normalize_language_code(raw_lang)
        if doc_family == "indic_letter" and not is_indic_language(lang):
            # Deterministically cycle through Indic languages when caller left default ["en"].
            indic_cycle = ("hi", "ta", "bn", "kn", "te", "gu", "ml", "pa")
            lang = indic_cycle[idx % len(indic_cycle)]

        doc_profile = _resolve_profile_for_doc(spec.perturb_profile, idx)
        base_seed = spec.task_seed(idx)

        def _generate_one(
            attempt_seed: int,
            *,
            _family: str = doc_family,
            _split: str = split,
            _lang: str = lang,
            _profile: str = doc_profile,
        ) -> tuple[RenderedTemplateSpec, RenderedDocument, DegradedDocument] | _CandidateRenderFailure:
            diff_rng = random.Random(attempt_seed ^ 0x5A5A5A5A)
            doc_diff = (
                spec.difficulty
                if spec.difficulty in ("easy", "medium", "hard")
                else diff_rng.choice(("easy", "medium", "hard"))
            )
            tmpl = build_document_template(
                family=_family,
                split=_split,
                seed=attempt_seed,
                language=_lang,
                difficulty=doc_diff,
                field_schema=spec.field_schema,
                katex_dir=katex_dir,
                font_paths=font_paths,
            )
            try:
                rendered = render_document_html(
                    tmpl.html,
                    width=tmpl.width,
                    height=tmpl.height,
                    seed=attempt_seed & 0xFFFFFFFF,
                    template_family=tmpl.family,
                    template_variant=tmpl.variant,
                    font_paths=tmpl.font_paths,
                    deadline_seconds=deadline_seconds,
                )
            except PageRenderError as exc:
                return _CandidateRenderFailure(reason="page_render_error", detail=str(exc))
            degraded = degrade_document(
                rendered,
                profile=_profile,
                extra_operators=extra_operators,
                seed=(attempt_seed ^ 0x9E3779B9) & 0xFFFFFFFF,
                params=perturb_params,
            )
            return tmpl, rendered, degraded

        def _check_one(
            candidate: tuple[RenderedTemplateSpec, RenderedDocument, DegradedDocument]
            | _CandidateRenderFailure,
        ) -> QualityGateResult:
            if isinstance(candidate, _CandidateRenderFailure):
                return QualityGateResult.reject(candidate.reason, detail=candidate.detail)
            tmpl, rendered, degraded = candidate
            res = render_gate(rendered)
            if not res.passed:
                return res
            return _check_post_degrade_payloads(tmpl, degraded, task_families=task_families)

        accepted, _gate_res, stats = run_with_rejection_sampling(
            _generate_one,
            _check_one,
            base_seed=base_seed,
            max_retries=max_retries,
            stats=stats,
        )
        if accepted is None or isinstance(accepted, _CandidateRenderFailure):
            continue
        tmpl_spec, _rendered_doc, degraded_doc = accepted
        doc_rows = _build_rows_for_document(
            doc_id=doc_id,
            split=split,
            template_spec=tmpl_spec,
            degraded=degraded_doc,
            task_families=task_families,
        )
        rows.extend(doc_rows)

    return rows, stats


def _infer_suite_verifier(rows: Sequence[SynthRow]) -> str | None:
    verifiers = {r.verifier_id for r in rows if r.verifier_id}
    if len(verifiers) == 1:
        return next(iter(verifiers))
    if len(verifiers) > 1:
        return "synthetic_dispatch.v1"
    return None


def build_document_corpus(
    spec: SynthSpec,
    out_dir: str | Path,
    *,
    name: str | None = None,
    verifier_id: str | None = None,
    render_policy: RenderPolicy | None = None,
    hosted: bool = True,
    max_blind: int = MAX_BLIND_TASKS,
    max_row_group_bytes: int = DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES,
    extra_proofs: Mapping[str, Any] | None = None,
) -> SealResult:
    """Generate, write Parquet, and seal a verifiable ALK synthetic OCR & document corpus."""
    rows, stats = generate_document_rows(spec)
    if not rows:
        raise ValueError("generate_document_rows produced 0 accepted rows; cannot seal corpus")

    templates_used: set[str] = set()
    templates_by_split: dict[str, set[str]] = {"train": set(), "validation": set(), "test": set()}
    families_used: set[str] = set()
    profiles_used: set[str] = set()
    task_families_used: set[str] = set()

    for row in rows:
        task_families_used.add(row.family)
        meta = json.loads(row.metadata_json)
        tv = str(meta.get("template_variant") or "").strip()
        tf = str(meta.get("template_family") or "").strip()
        pp = str(meta.get("perturb_profile") or "").strip()
        if tv:
            templates_used.add(tv)
            templates_by_split.setdefault(row.split, set()).add(tv)
        if tf:
            families_used.add(tf)
        if pp:
            profiles_used.add(pp)

    proofs: dict[str, Any] = dict(extra_proofs) if extra_proofs else {}
    proofs.update(
        {
            "generator_version": GENERATOR_VERSION,
            "document_families": sorted(families_used),
            "task_families": sorted(task_families_used),
            "templates_used": sorted(templates_used),
            "templates_by_split": {k: sorted(v) for k, v in sorted(templates_by_split.items()) if v},
            "degradation_profile": spec.perturb_profile,
            "degradation_profiles_used": sorted(profiles_used),
            "quality_stats": stats.to_dict(),
        }
    )

    effective_verifier = verifier_id or _infer_suite_verifier(rows)

    with tempfile.TemporaryDirectory(prefix="alk-synth-doc-rows-") as td:
        rows_dir = Path(td) / "rows"
        write_synth_parquet(
            rows,
            rows_dir,
            max_row_group_bytes=max_row_group_bytes,
            spec=spec,
        )
        return seal_synthetic_corpus(
            spec,
            rows_dir,
            Path(out_dir),
            proofs=proofs,
            name=name,
            verifier_id=effective_verifier,
            render_policy=render_policy,
            hosted=hosted,
            max_blind=max_blind,
            max_row_group_bytes=max_row_group_bytes,
            quality_stats=stats,
        )


__all__ = [
    "GENERATOR_VERSION",
    "VALID_TASK_FAMILIES",
    "SealResult",
    "build_document_corpus",
    "default_task_families_for_domain",
    "generate_document_rows",
]
