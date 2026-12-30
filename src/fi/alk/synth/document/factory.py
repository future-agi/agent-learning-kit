"""End-to-end Synthetic OCR & Document Factory: row generation and sealed corpus builds."""

from __future__ import annotations

import hashlib
import io
import json
import random
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from PIL import Image

from ...image_perturb import (
    _derive_realistic_overwrite_text,
    resolve_document_scan_profile,
)
from ...harness.corpora.latex import canonical_latex, normalize_latex
from ...harness.corpora.layout import score_layout
from ...harness.corpora.manifest import MAX_BLIND_TASKS, RenderPolicy
from ...harness.corpora.verdict import PredictionRecord, document_fields_verifier
from ...harness.page_render import PageRenderError
from ...harness.terminal_verdict import Status
from ..materialize import (
    DocumentMaterializationSpec,
    MaterializationResult,
    compose_framed_prompt,
    compute_materialization_digest,
)
from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
from ..rows import DEFAULT_SYNTH_MAX_ROW_GROUP_BYTES, SynthRow, plan_doc_splits, write_synth_parquet
from ..seal import SealedSyntheticCorpus, seal_synthetic_corpus
from ..spec import SynthSpec
from ._pools import (
    is_indic_language,
    normalize_language_code,
    resolve_domain_families,
    script_for_language,
)
from .critic import MIN_FIELDS_BY_FAMILY, critique_document
from .degrade import (
    ALL_DEGRADATION_PROFILES,
    DEFAULT_MAX_DESTROYED_GT_FRACTION,
    VALID_PHOTO_PROFILES,
    VALID_SCAN_PROFILES,
    DegradedDocument,
    check_destructive_occlusion_budget,
    degrade_document,
)
from .gst import (
    INDIAN_STATE_CODES,
    validate_eway_bill,
    validate_gstin,
    validate_irn,
)
from .pages import render_multipage_document
from .render import (
    RenderedDocument,
    check_font_cmap_coverage,
    check_gt_visibility_and_bounds,
    check_non_blank_render,
    check_zero_overflow,
    extract_fields_from_gt,
    extract_layout_regions_from_gt,
    extract_page_text_from_gt,
    make_document_quality_gate,
    render_document_html,
)
from .templates import (
    RenderedTemplateSpec,
    build_document_template,
    is_non_document_decision_key,
    prepare_custom_document_html,
)

GENERATOR_VERSION = "document_factory.v1"
VALID_TASK_FAMILIES: tuple[str, ...] = ("fields", "page_ocr", "layout", "latex")
_MULTILINGUAL_OCR_SUPPORTED_FAMILIES: frozenset[str] = frozenset(
    {"page_ocr", "section_ocr", "layout_detection", "mcq_vqa", "descriptive_vqa"}
)
_FIELD_ORIENTED_FAMILIES: frozenset[str] = frozenset(
    {"invoice", "receipt", "table", "kyc_form", "bank_statement", "lab_report"}
)
_CRITICAL_DOCUMENT_FIELDS: tuple[str, ...] = (
    "grand_total",
    "invoice_total",
    "total",
    "total_amount",
    "amount_due",
    "invoice_number",
    "receipt_no",
    "gstin",
    "vendor_gstin",
    "vendor_tax_id",
    "account_number",
    "closing_balance",
    "id_number",
    "application_id",
)
DEFAULT_DOCUMENT_PASS_THRESHOLD: float = 0.9


_VALID_GST_SLABS: frozenset[Decimal] = frozenset(
    {Decimal("0"), Decimal("5"), Decimal("12"), Decimal("18"), Decimal("28")}
)
_NON_INR_CURRENCY_RE = re.compile(r"(?:[$€£¥]|\b(?:USD|EUR|GBP|JPY|AUD|CAD)\b)", re.IGNORECASE)
_PLACEHOLDER_GST_ID_RE = re.compile(r"^(?:BUY|VEN|GST|TAX|IRN)-\d{3,6}$", re.IGNORECASE)
_ANALYTE_REF_RANGE_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*$")
_DERIVABLE_LINE_TOTAL_RE = re.compile(r"^(?:line|item)_\d+_total$")
_TORN_CORNER_NAMES: tuple[str, ...] = ("top_left", "top_right", "bottom_left", "bottom_right")
MIN_OCCLUDED_FIELD_FRACTION: float = 0.50

_CAPTURE_PROFILE_BRIEF_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("whatsapp_forward", re.compile(r"\bwhats[\s_-]?app\b", re.IGNORECASE)),
    ("fax_halftone", re.compile(r"\b(?:fax|halftone|telefax)\b", re.IGNORECASE)),
    (
        "phone_flash_photo",
        re.compile(r"\b(?:flash[\s_-]+glare|flash[\s_-]+photo|specular[\s_-]+glare|camera[\s_-]+flash)\b", re.IGNORECASE),
    ),
    (
        "phone_desk_photo",
        re.compile(
            r"\b(?:desk[\s_-]+photo|angled(?:\s+(?:desk|phone|mobile|camera|capture|shot|photo))?|wooden[\s_-]+desk|handheld[\s_-]+photo|phone[\s_-]+photo)\b",
            re.IGNORECASE,
        ),
    ),
)

_BRIEF_OCCLUSION_TARGET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:occlud(?:ing|es|ed)|obscur(?:ing|es|ed)|redact(?:ing|ed|s)|tearing\s+off)\s+"
        r"(?:the\s+)?(?:printed\s+)?([a-z][a-z0-9_]+(?:\s+[a-z][a-z0-9_]+){0,2})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:torn\s+corner|black\s+redaction|redaction\s+box|opaque\s+patch)\s+"
        r"(?:over|on|covering|occluding|hiding)\s+(?:the\s+)?(?:printed\s+)?([a-z][a-z0-9_]+(?:\s+[a-z][a-z0-9_]+){0,2})",
        re.IGNORECASE,
    ),
    re.compile(
        r"\breturn\s+null\s+for\s+(?:the\s+)?(?:torn|redacted|occluded|unreadable)\s+"
        r"([a-z][a-z0-9_]+(?:\s+[a-z][a-z0-9_]+){0,2})",
        re.IGNORECASE,
    ),
)

_BRIEF_OCCLUSION_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "grand_total": ("grand_total", "invoice_total", "total", "total_amount"),
    "subtotal": ("subtotal", "taxable_subtotal"),
    "tax_amount": ("tax_amount", "total_tax", "igst_total", "cgst_total", "sgst_total"),
    "invoice_number": ("invoice_number", "invoice_no"),
    "invoice_no": ("invoice_number", "invoice_no"),
    "vendor_gstin": ("vendor_gstin", "vendor_tax_id", "gstin"),
    "buyer_gstin": ("buyer_gstin", "customer_gstin"),
    "po_number": ("po_number",),
    "bank_account_no": ("bank_account_no", "account_number", "bank_account"),
    "account_number": ("account_number", "bank_account_no"),
    "bilirubin": ("analyte_tbil", "tbil"),
    "total_bilirubin": ("analyte_tbil", "tbil"),
    "hemoglobin": ("analyte_hb", "hb"),
    "haemoglobin": ("analyte_hb", "hb"),
    "wbc": ("analyte_wbc",),
    "platelets": ("analyte_plt",),
    "sgpt": ("analyte_sgpt",),
    "sgot": ("analyte_sgot",),
    "irn": ("irn",),
    "closing_balance": ("closing_balance",),
}


def infer_document_capture_profile_from_brief(text: str | None) -> str | None:
    """Map explicit capture cues in a brief/prompt to a canonical photo/scan profile (P1-5)."""
    raw = str(text or "").strip()
    if not raw:
        return None
    for profile_name, pat in _CAPTURE_PROFILE_BRIEF_RULES:
        if pat.search(raw):
            return profile_name
    return None


_BRIEF_OCCLUSION_NEGATION_RE = re.compile(
    r"\b(?:without|not|never|avoid(?:ing)?|no|preserve|preserving|keep(?:ing)?|unoccluded)\b",
    re.IGNORECASE,
)


def _extract_brief_occlusion_target(
    text: str | None,
    available_keys: Sequence[str],
) -> str | None:
    """Resolve an explicitly named occlusion target field from brief/prompt prose."""
    raw = str(text or "").strip()
    if not raw or not available_keys:
        return None
    avail_map = {str(k).lower(): str(k) for k in available_keys}
    for pat in _BRIEF_OCCLUSION_TARGET_PATTERNS:
        for m in pat.finditer(raw):
            prefix_window = raw[max(0, m.start() - 32) : m.start()]
            if _BRIEF_OCCLUSION_NEGATION_RE.search(prefix_window):
                continue
            phrase = re.sub(r"[\s-]+", "_", m.group(1).strip().lower()).strip("_")
            words = phrase.split("_")
            for n_words in range(len(words), 0, -1):
                cand = "_".join(words[:n_words])
                if cand in avail_map:
                    return avail_map[cand]
                for alias in _BRIEF_OCCLUSION_FIELD_ALIASES.get(cand, ()):
                    if alias in avail_map:
                        return avail_map[alias]
    return None


def _derive_attempt_seed(seed: int, attempt: int) -> int:
    """Derive a deterministic, collision-free seed for retry ``attempt`` of ``seed``.

    Keeps ``attempt == 0`` equal to ``int(seed)`` for first-try determinism and uses a
    domain-separated blake2b hash for retries (``attempt > 0``) so retries on seed ``N``
    can NEVER collide with ``attempt == 0`` of seed ``N + 1`` (P0-6).
    """
    base = int(seed)
    att = int(attempt)
    if att == 0:
        return base
    digest = hashlib.blake2b(
        f"doc_attempt:{base}:{att}".encode("utf-8"),
        digest_size=4,
    ).digest()
    derived = int.from_bytes(digest, "big")
    if derived == base:
        derived = (derived ^ 0x9E3779B9) & 0xFFFFFFFF
    return derived


def _derive_page_seed(attempt_seed: int, page_index: int) -> int:
    """Derive a deterministic, collision-free per-page degradation seed."""
    base = int(attempt_seed)
    p_idx = int(page_index)
    if p_idx == 0:
        return (base ^ 0x9E3779B9) & 0xFFFFFFFF
    digest = hashlib.blake2b(
        f"doc_page:{base}:{p_idx}".encode("utf-8"),
        digest_size=4,
    ).digest()
    return int.from_bytes(digest, "big")


def _is_overwritten_field_meta(meta: Any) -> bool:
    return isinstance(meta, Mapping) and (
        str(meta.get("source") or "").lower() == "handwritten_overwrite"
        or bool(meta.get("overwritten"))
        or bool(meta.get("was_overwritten"))
        or "original_value" in meta
    )


def _extract_invoice_overwrite_hint(
    mutation_dicts: Sequence[Mapping[str, Any]],
    field_overrides: Mapping[str, Any] | None,
) -> tuple[str, Decimal] | None:
    """Return ``(target_field, target_decimal)`` for a ``grand_total`` or ``subtotal`` overwrite when safe to scale."""
    ovr = field_overrides or {}
    for k in ovr:
        kn = str(k or "").strip().lower()
        if kn in ("subtotal", "tax_amount", "grand_total", "total") or re.match(
            r"^(?:line|item)_\d+_", kn
        ):
            return None
    for op in mutation_dicts:
        if str(op.get("op") or "").strip().lower() != "handwritten_overwrite":
            continue
        tf = str(op.get("target_field") or op.get("field") or "").strip().lower()
        if tf not in ("grand_total", "subtotal"):
            continue
        for val_key in ("corrected_text", "new_value", "corrected", "replacement", "text"):
            raw_v = op.get(val_key)
            if raw_v is not None and str(raw_v).strip():
                dec = _parse_gst_decimal(raw_v)
                if dec is not None and dec > Decimal("0"):
                    return tf, dec
    return None


def _extract_grand_total_overwrite_hint(
    mutation_dicts: Sequence[Mapping[str, Any]],
    field_overrides: Mapping[str, Any] | None,
) -> Decimal | None:
    """Return explicit numeric target for a ``grand_total`` handwritten overwrite when safe to scale."""
    hint = _extract_invoice_overwrite_hint(mutation_dicts, field_overrides)
    if hint is not None and hint[0] == "grand_total":
        return hint[1]
    return None


def _inject_companion_lab_flag_overwrites(
    ops: Sequence[dict[str, Any]],
    *,
    tmpl_spec: RenderedTemplateSpec | None,
    rendered_pages: Sequence[RenderedDocument],
) -> list[dict[str, Any]]:
    """P1-N5: Draw a matching pen strike-through + H/L/Normal annotation on the printed flag cell
    whenever a handwritten analyte overwrite changes an analyte's clinical H/L band."""
    if tmpl_spec is None or tmpl_spec.family != "lab_report":
        return list(ops)
    analytes = tmpl_spec.data.get("analytes")
    if not isinstance(analytes, Sequence):
        return list(ops)
    analyte_by_key: dict[str, Mapping[str, Any]] = {
        str(a.get("gt_key") or "").strip(): a
        for a in analytes
        if isinstance(a, Mapping) and str(a.get("gt_key") or "").strip()
    }
    dom_keys: set[str] = {
        el.key for pg in rendered_pages for el in pg.gt_elements
    }
    already_targeted: set[str] = {
        str(op.get("target_field") or op.get("field") or "").strip()
        for op in ops
        if str(op.get("op") or "").strip().lower() == "handwritten_overwrite"
    }
    out: list[dict[str, Any]] = list(ops)
    for op in ops:
        if str(op.get("op") or "").strip().lower() != "handwritten_overwrite":
            continue
        tf = str(op.get("target_field") or op.get("field") or "").strip()
        analyte = analyte_by_key.get(tf)
        if analyte is None:
            continue
        corr_raw = next(
            (
                op.get(k)
                for k in ("corrected_text", "new_value", "corrected", "replacement", "text")
                if op.get(k) is not None and str(op.get(k)).strip() != ""
            ),
            None,
        )
        if corr_raw is None:
            continue
        num_val = _parse_gst_decimal(corr_raw)
        if num_val is None:
            continue
        m_ref = _ANALYTE_REF_RANGE_RE.fullmatch(str(analyte.get("reference_range") or ""))
        if not m_ref:
            continue
        lo_v = Decimal(m_ref.group(1))
        hi_v = Decimal(m_ref.group(2))
        if num_val > hi_v:
            new_flag = "H"
        elif num_val < lo_v:
            new_flag = "L"
        else:
            new_flag = "N"
        old_flag = str(analyte.get("flag") or "N")
        if new_flag == old_flag:
            continue
        flag_key = str(analyte.get("flag_gt_key") or f"{tf}_flag")
        if flag_key in already_targeted or flag_key not in dom_keys:
            continue
        companion_op: dict[str, Any] = {
            "op": "handwritten_overwrite",
            "target_field": flag_key,
            "corrected_text": "Normal" if new_flag == "N" else new_flag,
        }
        if op.get("ink_color") is not None:
            companion_op["ink_color"] = op["ink_color"]
        elif op.get("color") is not None:
            companion_op["color"] = op["color"]
        if op.get("page_index") is not None:
            companion_op["page_index"] = op["page_index"]
        if op.get("page_number") is not None:
            companion_op["page_number"] = op["page_number"]
        out.append(companion_op)
        already_targeted.add(flag_key)
    return out


def _reconcile_post_overwrite_lab_flags(
    fields_gt: dict[str, Any],
    field_types: dict[str, str],
    field_metadata: dict[str, Any],
    tmpl_spec: RenderedTemplateSpec | None,
    *,
    field_pages: dict[str, int] | None = None,
) -> None:
    """Recompute ``analyte_*_flag`` (H/L, or remove stale flag when normal) after handwritten overwrites."""
    if tmpl_spec is None or tmpl_spec.family != "lab_report":
        return
    analytes = tmpl_spec.data.get("analytes")
    if not isinstance(analytes, Sequence):
        return
    analyte_by_key: dict[str, Mapping[str, Any]] = {
        str(a.get("gt_key") or "").strip(): a
        for a in analytes
        if isinstance(a, Mapping) and str(a.get("gt_key") or "").strip()
    }
    for fk, fmeta in list(field_metadata.items()):
        if not _is_overwritten_field_meta(fmeta):
            continue
        analyte = analyte_by_key.get(fk)
        if analyte is None:
            continue
        raw_val = fields_gt.get(fk)
        if raw_val is None:
            continue
        num_val = _parse_gst_decimal(raw_val)
        if num_val is None:
            continue
        m_ref = _ANALYTE_REF_RANGE_RE.fullmatch(str(analyte.get("reference_range") or ""))
        if not m_ref:
            continue
        lo_v = Decimal(m_ref.group(1))
        hi_v = Decimal(m_ref.group(2))
        if num_val > hi_v:
            new_flag = "H"
        elif num_val < lo_v:
            new_flag = "L"
        else:
            new_flag = "N"
        flag_key = str(analyte.get("flag_gt_key") or f"{fk}_flag")
        old_flag = str(analyte.get("flag") or "N")
        existing_flag_meta = (
            dict(field_metadata.get(flag_key))
            if isinstance(field_metadata.get(flag_key), Mapping)
            else {}
        )
        was_cell_overwritten = bool(existing_flag_meta.get("was_overwritten"))
        if new_flag in ("H", "L"):
            fields_gt[flag_key] = new_flag
            field_types[flag_key] = "string"
            if field_pages is not None and fk in field_pages:
                field_pages[flag_key] = field_pages[fk]
            if old_flag != new_flag or was_cell_overwritten:
                field_metadata[flag_key] = {
                    **existing_flag_meta,
                    "recomputed_from_overwrite": True,
                    "source_field": fk,
                    "previous_flag": old_flag,
                    "recomputed_flag": new_flag,
                    "flag_cell_overwritten": was_cell_overwritten,
                }
        else:
            had_flag = flag_key in fields_gt
            fields_gt.pop(flag_key, None)
            field_types.pop(flag_key, None)
            if field_pages is not None:
                field_pages.pop(flag_key, None)
            if had_flag or old_flag in ("H", "L") or was_cell_overwritten:
                field_metadata[flag_key] = {
                    **existing_flag_meta,
                    "recomputed_from_overwrite": True,
                    "source_field": fk,
                    "previous_flag": old_flag,
                    "recomputed_flag": "N",
                    "removed_stale_flag": True,
                    "flag_cell_overwritten": was_cell_overwritten,
                }


def _reconcile_post_overwrite_invoice_words(
    fields_gt: dict[str, Any],
    field_types: dict[str, str],
    field_metadata: dict[str, Any],
    *,
    field_pages: dict[str, int] | None = None,
) -> None:
    """Drop stale printed ``amount_in_words`` from GT when ``grand_total`` was overwritten in pen."""
    if not _is_overwritten_field_meta(field_metadata.get("grand_total")):
        return
    if "amount_in_words" not in fields_gt:
        return
    if _is_overwritten_field_meta(field_metadata.get("amount_in_words")):
        return
    printed_words = fields_gt.pop("amount_in_words")
    field_types.pop("amount_in_words", None)
    if field_pages is not None:
        field_pages.pop("amount_in_words", None)
    field_metadata["amount_in_words"] = {
        "superseded_by_overwrite": "grand_total",
        "printed_value": printed_words,
    }


def _corner_coords(corner: str, width: float, height: float) -> tuple[float, float]:
    if corner == "top_left":
        return (0.0, 0.0)
    if corner == "top_right":
        return (width, 0.0)
    if corner == "bottom_left":
        return (0.0, height)
    return (width, height)


def _pick_torn_corner_field_and_corner(
    page_rendered: RenderedDocument,
    *,
    requested_corner: str | None = None,
    all_page_field_counts: Mapping[str, int] | None = None,
) -> tuple[str | None, str | None]:
    """Select the closest reachable non-derivable field (and corner) for ``torn_corner``."""
    w = max(1.0, float(page_rendered.image_width))
    h = max(1.0, float(page_rendered.image_height))
    field_els = [
        el
        for el in page_rendered.gt_elements
        if el.role == "field"
        and not _DERIVABLE_LINE_TOTAL_RE.fullmatch(el.key)
        and not el.key.endswith("_flag")
    ]
    if not field_els:
        field_els = [el for el in page_rendered.gt_elements if el.role == "field"]
    if not field_els:
        return None, None

    # Prefer fields unique to this page on multi-page packets so occlusion is not rescued by page 2.
    if all_page_field_counts:
        unique_els = [el for el in field_els if int(all_page_field_counts.get(el.key, 1)) == 1]
        if unique_els:
            field_els = unique_els

    def _dist_and_reachable(el: Any, corner_name: str) -> tuple[bool, float]:
        kx, ky = _corner_coords(corner_name, w, h)
        bx0, by0, bx1, by1 = (float(v) for v in el.bbox)
        cx = 0.5 * (bx0 + bx1)
        cy = 0.5 * (by0 + by1)
        nx = abs(cx - kx) / w
        ny = abs(cy - ky) / h
        # torn_corner caps legs at 40% of W/H; centroid inside u+v < 1 requires nx/0.4 + ny/0.4 < 1.
        reachable = nx <= 0.36 and ny <= 0.36 and (nx + ny) <= 0.38
        return reachable, (nx * nx + ny * ny)

    norm_req = str(requested_corner or "").strip().lower()
    if norm_req in _TORN_CORNER_NAMES:
        scored = [(_dist_and_reachable(el, norm_req), el) for el in field_els]
        reachable_cands = [(d, el) for (ok, d), el in scored if ok]
        if reachable_cands:
            reachable_cands.sort(key=lambda item: item[0])
            return reachable_cands[0][1].key, norm_req

    # Fall back to whichever corner has the closest reachable non-derivable field.
    best_reach: tuple[float, str, str] | None = None
    best_any: tuple[float, str, str] | None = None
    for corner_name in _TORN_CORNER_NAMES:
        for el in field_els:
            ok, dist_sq = _dist_and_reachable(el, corner_name)
            if ok and (best_reach is None or dist_sq < best_reach[0]):
                best_reach = (dist_sq, el.key, corner_name)
            if best_any is None or dist_sq < best_any[0]:
                best_any = (dist_sq, el.key, corner_name)
    if best_reach is not None:
        return best_reach[1], best_reach[2]
    if best_any is not None:
        return best_any[1], best_any[2]
    return None, None


def _anchor_torn_corner_ops(
    ops: Sequence[dict[str, Any]],
    *,
    page_rendered: RenderedDocument,
    all_page_field_counts: Mapping[str, int] | None = None,
    force_retarget: bool = False,
) -> list[dict[str, Any]]:
    """Anchor untargeted ``torn_corner`` ops to a reachable corner field so occlusion is real."""
    anchored: list[dict[str, Any]] = []
    for raw_op in ops:
        op = dict(raw_op)
        if str(op.get("op") or "").strip().lower() == "torn_corner":
            raw_sev = next(
                (op.get(k) for k in ("severity", "fraction", "size", "ratio") if op.get(k) is not None),
                None,
            )
            is_zero_sev = False
            if raw_sev is not None:
                try:
                    is_zero_sev = float(raw_sev) <= 0.0
                except (TypeError, ValueError):
                    is_zero_sev = False
            has_target = bool(str(op.get("target_field") or op.get("field") or "").strip())
            if not is_zero_sev and (force_retarget or not has_target):
                req_corner = None if force_retarget else op.get("corner")
                picked_field, picked_corner = _pick_torn_corner_field_and_corner(
                    page_rendered,
                    requested_corner=str(req_corner) if req_corner is not None else None,
                    all_page_field_counts=all_page_field_counts,
                )
                if picked_field:
                    op["target_field"] = picked_field
                    op.pop("field", None)
                    if picked_corner:
                        op["corner"] = picked_corner
                    if force_retarget:
                        for sk in ("severity", "fraction", "size", "ratio"):
                            if sk in op and op[sk] is not None:
                                try:
                                    if float(op[sk]) < 0.35:
                                        op[sk] = 0.38
                                except (TypeError, ValueError):
                                    pass
                        if not any(op.get(sk) is not None for sk in ("severity", "fraction", "size", "ratio")):
                            op["severity"] = 0.38
        anchored.append(op)
    return anchored


def _has_active_torn_corner(ops: Sequence[Mapping[str, Any]]) -> bool:
    for op in ops:
        if str(op.get("op") or "").strip().lower() != "torn_corner":
            continue
        raw_sev = next(
            (op.get(k) for k in ("severity", "fraction", "size", "ratio") if op.get(k) is not None),
            None,
        )
        if raw_sev is not None:
            try:
                if float(raw_sev) <= 0.0:
                    continue
            except (TypeError, ValueError):
                pass
        return True
    return False


def _reconcile_torn_corner_occlusions(
    degraded: DegradedDocument,
    fields_gt: dict[str, Any],
    occluded_fields: list[str],
    field_types: dict[str, str],
    rendered: RenderedDocument,
    *,
    surviving_anywhere: set[str] | frozenset[str] | None = None,
) -> None:
    """Ensure fields genuinely occluded (>=50%) by ``torn_corner`` / ``black_redaction`` are marked occluded."""
    has_destructive = any(
        str(rec.get("op") or "").strip().lower() in ("torn_corner", "black_redaction")
        for rec in degraded.damage_records
    )
    if not has_destructive:
        return
    survived_other_page = surviving_anywhere or frozenset()
    for fk in list(fields_gt.keys()):
        if fk in occluded_fields or fields_gt.get(fk) is None or fk in survived_other_page:
            continue
        occ_frac = float(degraded.occlusion_fractions.get(fk, 0.0))
        if occ_frac >= MIN_OCCLUDED_FIELD_FRACTION:
            occluded_fields.append(fk)
            fields_gt[fk] = None
            if fk not in field_types:
                orig_el = next((el for el in rendered.gt_elements if el.key == fk), None)
                if orig_el is not None:
                    field_types[fk] = orig_el.field_type


def _parse_gst_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw
    if isinstance(raw, (int, float)):
        return Decimal(str(raw))
    s = str(raw).strip()
    if not s:
        return None
    cleaned = re.sub(r"[₹$€£¥,\s%]", "", s)
    cleaned = re.sub(r"^(?:INR|Rs\.?)", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def validate_gst_invoice_gt(
    fields: Mapping[str, Any],
    *,
    allow_invalid_gstin: bool = False,
    overwritten_fields: set[str] | frozenset[str] | None = None,
    reverse_charge: bool | None = None,
) -> list[str]:
    """Deterministically validate Indian GST invoice ground truth (P1-4).

    Returns a list of violation strings (empty list == valid GST invoice GT).
    Checks:
      - INR currency only (rejects USD/EUR/GBP/$/€/£).
      - No placeholder GSTIN/IRN tokens (e.g. ``BUY-####``, ``IRN-####``).
      - Valid Mod-36 GSTIN checksums (unless ``allow_invalid_gstin=True``) & 64-hex IRN.
      - Never CGST+SGST and IGST simultaneously positive; intra-state uses CGST+SGST (zero IGST)
        with ``abs(cgst - sgst) <= 0.01``, inter-state uses IGST (zero CGST/SGST).
      - Valid Indian GST slab bounds (0%, 5%, 12%, 18%, 28%).
      - Exact arithmetic consistency (``cgst + sgst + igst == tax_amount`` and
        ``subtotal + tax_amount == grand_total`` for forward charge or ``subtotal == grand_total``
        under Reverse Charge Mechanism, within ±0.02 rounding tolerance).
      - Zero leaked decision / oracle / answer-key / ERP fields.
    """
    violations: list[str] = []
    if not isinstance(fields, Mapping):
        return ["gst_fields_not_mapping"]

    overwritten = set(overwritten_fields or ())

    # 1. Decision / answer-key leakage check.
    for key in fields:
        if is_non_document_decision_key(str(key)):
            violations.append(f"gst_decision_key_leaked:{key}")

    # 2. INR currency check.
    for cur_key in ("currency_code", "currency"):
        cur_val = fields.get(cur_key)
        if cur_val is not None and str(cur_val).strip():
            if str(cur_val).strip().upper() != "INR":
                violations.append(f"gst_non_inr_currency:{cur_key}={cur_val!r}")

    money_keys = (
        "subtotal",
        "tax_amount",
        "grand_total",
        "cgst_total",
        "sgst_total",
        "igst_total",
        "cgst_amount",
        "sgst_amount",
        "igst_amount",
    )
    for mk in money_keys:
        mv = fields.get(mk)
        if mv is not None and isinstance(mv, str) and _NON_INR_CURRENCY_RE.search(mv):
            violations.append(f"gst_non_inr_symbol:{mk}={mv!r}")

    # 3. GSTIN / IRN / e-Way Bill format & Mod-36 checksum checks.
    v_gstin_key = "vendor_gstin" if fields.get("vendor_gstin") is not None else "vendor_tax_id"
    v_gstin_raw = fields.get(v_gstin_key)
    b_gstin_raw = fields.get("buyer_gstin")
    v_gstin = str(v_gstin_raw).strip().upper() if v_gstin_raw is not None else None
    b_gstin = str(b_gstin_raw).strip().upper() if b_gstin_raw is not None else None

    for g_key, g_val in ((v_gstin_key, v_gstin), ("buyer_gstin", b_gstin)):
        if not g_val or g_key in overwritten:
            continue
        if _PLACEHOLDER_GST_ID_RE.fullmatch(g_val):
            violations.append(f"gst_placeholder_id:{g_key}={g_val!r}")
        elif not allow_invalid_gstin and not validate_gstin(g_val):
            violations.append(f"gst_invalid_gstin:{g_key}={g_val!r}")

    irn_raw = fields.get("irn")
    if irn_raw is not None and "irn" not in overwritten:
        irn_str = str(irn_raw).strip()
        if irn_str:
            if _PLACEHOLDER_GST_ID_RE.fullmatch(irn_str):
                violations.append(f"gst_placeholder_id:irn={irn_str!r}")
            elif not validate_irn(irn_str):
                violations.append(f"gst_invalid_irn:{irn_str!r}")

    eway_raw = fields.get("eway_bill")
    if eway_raw is not None and "eway_bill" not in overwritten:
        eway_str = str(eway_raw).strip()
        if eway_str and eway_str.upper() != "N/A" and not validate_eway_bill(eway_str):
            violations.append(f"gst_invalid_eway_bill:{eway_str!r}")

    # 4. Tax component exclusivity (NEVER CGST/SGST and IGST simultaneously > 0), 50/50 split & state alignment.
    cgst_key = "cgst_total" if "cgst_total" in fields else "cgst_amount"
    sgst_key = "sgst_total" if "sgst_total" in fields else "sgst_amount"
    igst_key = "igst_total" if "igst_total" in fields else "igst_amount"
    cgst_val = _parse_gst_decimal(fields.get(cgst_key)) if cgst_key not in overwritten else None
    sgst_val = _parse_gst_decimal(fields.get(sgst_key)) if sgst_key not in overwritten else None
    igst_val = _parse_gst_decimal(fields.get(igst_key)) if igst_key not in overwritten else None

    has_cgst_sgst = (cgst_val is not None and cgst_val > 0) or (sgst_val is not None and sgst_val > 0)
    has_igst = igst_val is not None and igst_val > 0
    if has_cgst_sgst and has_igst:
        violations.append("gst_simultaneous_cgst_sgst_and_igst")
    if cgst_val is not None and sgst_val is not None and abs(cgst_val - sgst_val) > Decimal("0.01"):
        violations.append(
            f"gst_cgst_sgst_asymmetric:cgst={cgst_val},sgst={sgst_val}"
        )

    if (
        v_gstin
        and b_gstin
        and len(v_gstin) == 15
        and len(b_gstin) == 15
        and v_gstin[:2] in INDIAN_STATE_CODES
        and b_gstin[:2] in INDIAN_STATE_CODES
    ):
        same_state = v_gstin[:2] == b_gstin[:2]
        if same_state and has_igst:
            violations.append(
                f"gst_intra_state_has_igst:vendor_state={v_gstin[:2]},buyer_state={b_gstin[:2]}"
            )
        if not same_state and has_cgst_sgst:
            violations.append(
                f"gst_inter_state_has_cgst_sgst:vendor_state={v_gstin[:2]},buyer_state={b_gstin[:2]}"
            )
        pos_raw = fields.get("place_of_supply")
        if pos_raw is not None and "place_of_supply" not in overwritten:
            pos_str = str(pos_raw).strip()
            if pos_str:
                buyer_state_name = INDIAN_STATE_CODES[b_gstin[:2]][0]
                if b_gstin[:2] not in pos_str and buyer_state_name.lower() not in pos_str.lower():
                    violations.append(
                        f"gst_place_of_supply_mismatch:pos={pos_str!r},buyer_state={b_gstin[:2]}"
                    )

    # 5. Arithmetic consistency & GST slab validation.
    subtotal_val = _parse_gst_decimal(fields.get("subtotal")) if "subtotal" not in overwritten else None
    tax_val = _parse_gst_decimal(fields.get("tax_amount")) if "tax_amount" not in overwritten else None
    grand_val = _parse_gst_decimal(fields.get("grand_total")) if "grand_total" not in overwritten else None

    if tax_val is not None and any(v is not None for v in (cgst_val, sgst_val, igst_val)):
        # Only check component sum if all present non-null tax component keys are un-overwritten.
        comp_sum = (cgst_val or Decimal("0")) + (sgst_val or Decimal("0")) + (igst_val or Decimal("0"))
        # Skip if any present component key was occluded (None) or overwritten.
        any_comp_missing = any(
            (k in fields and (fields[k] is None or k in overwritten))
            for k in (cgst_key, sgst_key, igst_key)
        )
        if not any_comp_missing and abs(comp_sum - tax_val) > Decimal("0.02"):
            violations.append(
                f"gst_tax_components_mismatch:sum={comp_sum},tax_amount={tax_val}"
            )

    rcm_raw = (
        reverse_charge
        if reverse_charge is not None
        else (fields.get("reverse_charge") if "reverse_charge" not in overwritten else None)
    )
    is_rcm = (
        rcm_raw
        if isinstance(rcm_raw, bool)
        else str(rcm_raw or "").strip().lower() in ("yes", "true", "1")
    )
    if subtotal_val is not None and tax_val is not None and grand_val is not None:
        expected_grand = subtotal_val if is_rcm else (subtotal_val + tax_val)
        if abs(expected_grand - grand_val) > Decimal("0.02"):
            violations.append(
                f"gst_grand_total_mismatch:subtotal={subtotal_val},tax={tax_val},grand_total={grand_val},reverse_charge={is_rcm}"
            )

    # Explicit single-rate slab check (when present) and blended effective slab bounds [0%, 28%].
    for rk in ("tax_rate", "gst_rate"):
        rv = fields.get(rk)
        if rv is not None and rk not in overwritten:
            r_dec = _parse_gst_decimal(rv)
            if r_dec is not None and r_dec.normalize() not in _VALID_GST_SLABS:
                violations.append(f"gst_invalid_slab_rate:{rk}={rv!r}")

    if subtotal_val is not None and subtotal_val > 0 and tax_val is not None:
        eff_pct = (tax_val / subtotal_val) * Decimal("100")
        if eff_pct < Decimal("-0.05") or eff_pct > Decimal("28.05"):
            violations.append(f"gst_effective_rate_out_of_slab_range:{eff_pct:.2f}%")

    return violations


def _ensure_prompt_has_field_keys(
    custom_prompt: str,
    expected_keys: Sequence[str],
    *,
    has_occluded: bool = False,
) -> str:
    """Ensure a custom designer prompt always lists the exact required JSON schema keys."""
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
        prompt = f"{prompt}\n\nReturn a single JSON object with exact keys: {key_list}."
    if has_occluded and "null" not in prompt.lower():
        prompt = f"{prompt} Report null for any field that is torn off, redacted, or unreadable."
    return prompt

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
    cleaned = resolve_document_scan_profile(spec_profile)
    if cleaned == "mixed":
        return VALID_SCAN_PROFILES[doc_index % len(VALID_SCAN_PROFILES)]
    if cleaned not in ALL_DEGRADATION_PROFILES:
        raise ValueError(
            f"unknown perturb_profile {spec_profile!r}; expected one of {ALL_DEGRADATION_PROFILES} or 'mixed'"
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
            if degraded.field_metadata:
                _reconcile_post_overwrite_lab_flags(
                    fields,
                    field_types,
                    dict(degraded.field_metadata),
                    template_spec,
                )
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
    lab_panels = spec.extra.get("panels")
    lab_panel_types = spec.extra.get("panel_types")
    lab_brief = spec.extra.get("brief") or spec.domain
    max_retries = int(spec.extra.get("max_retries", 3))
    deadline_seconds = float(spec.extra.get("render_deadline_seconds", 60.0))
    max_destroyed_fraction = float(
        spec.extra.get("max_destroyed_fraction", DEFAULT_MAX_DESTROYED_GT_FRACTION)
    )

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
            raw_attempt_seed: int,
            *,
            _family: str = doc_family,
            _split: str = split,
            _lang: str = lang,
            _profile: str = doc_profile,
            _base_seed: int = base_seed,
        ) -> tuple[RenderedTemplateSpec, RenderedDocument, DegradedDocument] | _CandidateRenderFailure:
            attempt_idx = max(0, int(raw_attempt_seed) - int(_base_seed))
            attempt_seed = _derive_attempt_seed(_base_seed, attempt_idx)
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
                panels=lab_panels if _family == "lab_report" else None,
                panel_types=lab_panel_types if _family == "lab_report" else None,
                brief=str(lab_brief) if _family == "lab_report" and lab_brief else None,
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
            budget_res = check_destructive_occlusion_budget(
                degraded, max_destroyed_fraction=max_destroyed_fraction
            )
            if not budget_res.passed:
                return budget_res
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


MAX_MULTIPAGE_DOCUMENT_PAGES = 20


def _assemble_pdf_from_pngs(png_pages: Sequence[bytes]) -> bytes:
    """Assemble degraded page PNG bytes into a byte-deterministic multi-page PDF via Pillow.

    Passes fixed ``creationDate`` and ``modDate`` (epoch 0) directly to Pillow so the
    PDF xref table and ``startxref`` offsets remain 100% valid AND byte-identical across runs.
    """
    rgb_images: list[Image.Image] = []
    try:
        for raw in png_pages:
            if not raw:
                continue
            with Image.open(io.BytesIO(raw)) as img:
                rgb_images.append(img.convert("RGB"))
        if not rgb_images:
            return b""
        buf = io.BytesIO()
        first, *rest = rgb_images
        epoch = time.gmtime(0)
        first.save(
            buf,
            format="PDF",
            save_all=True,
            append_images=rest,
            resolution=150.0,
            creationDate=epoch,
            modDate=epoch,
        )
        return buf.getvalue()
    finally:
        for im in rgb_images:
            im.close()


def _strict_int_routing_value(raw: Any, *, name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"mutation routing key {name!r} must be an integer, got {raw!r}")
    return raw


def _prepare_multipage_mutations(
    mutation_dicts: Sequence[dict[str, Any]],
    *,
    rendered_pages: Sequence[RenderedDocument],
    attempt_seed: int,
) -> list[dict[str, Any]]:
    """Resolve one shared ``corrected_text`` for unrouted multi-page ``handwritten_overwrite`` ops.

    Ensures a repeated/carried-forward field overwritten without an explicit page index receives
    the exact same handwritten value on every page where it appears (P1-A).
    """
    first_val_by_field: dict[str, str] = {}
    for pg in rendered_pages:
        for el in pg.gt_elements:
            if el.role == "field" and el.key not in first_val_by_field:
                first_val_by_field[el.key] = str(el.inner_text or el.text_content or "")

    prepared: list[dict[str, Any]] = []
    preferred_overwrite_keys = (
        "grand_total",
        "subtotal",
        "tax_amount",
        "closing_balance",
        "invoice_number",
    )
    field_page_counts: dict[str, int] = {}
    for pg in rendered_pages:
        seen_on_page = {el.key for el in pg.gt_elements if el.role == "field"}
        for k in seen_on_page:
            field_page_counts[k] = field_page_counts.get(k, 0) + 1

    for idx, raw_op in enumerate(mutation_dicts):
        op = dict(raw_op)
        op_name = str(op.get("op") or "").strip().lower()
        if (
            op_name == "torn_corner"
            and op.get("page_index") is None
            and op.get("page_number") is None
            and not str(op.get("target_field") or op.get("field") or "").strip()
            and rendered_pages
        ):
            raw_sev = next(
                (op.get(k) for k in ("severity", "fraction", "size", "ratio") if op.get(k) is not None),
                None,
            )
            zero_sev = False
            if raw_sev is not None:
                try:
                    zero_sev = float(raw_sev) <= 0.0
                except (TypeError, ValueError):
                    zero_sev = False
            if not zero_sev:
                picked_field, picked_corner = _pick_torn_corner_field_and_corner(
                    rendered_pages[0],
                    requested_corner=str(op.get("corner")) if op.get("corner") is not None else None,
                    all_page_field_counts=field_page_counts,
                )
                if picked_field:
                    op["target_field"] = picked_field
                    if picked_corner:
                        op["corner"] = picked_corner
        if (
            op_name == "handwritten_overwrite"
            and op.get("page_index") is None
            and op.get("page_number") is None
        ):
            tf = str(op.get("target_field") or op.get("field") or "").strip()
            if not tf and first_val_by_field:
                # Pick one real surviving field deterministically so an unrouted overwrite
                # without target_field anchors onto a real field instead of firing on every page.
                cand_keys = [
                    k
                    for k in first_val_by_field
                    if not k.startswith("blk_") and not k.endswith("_flag")
                ]
                chosen_tf = next((pk for pk in preferred_overwrite_keys if pk in cand_keys), None)
                if chosen_tf is None and cand_keys:
                    numeric_cands = [
                        k for k in cand_keys if any(ch.isdigit() for ch in first_val_by_field[k])
                    ]
                    pool = numeric_cands or cand_keys
                    pick_rng = random.Random((attempt_seed ^ ((idx + 1) * 0x9E3779B9)) & 0xFFFFFFFF)
                    chosen_tf = pick_rng.choice(pool)
                if chosen_tf:
                    tf = chosen_tf
                    op["target_field"] = chosen_tf
            has_explicit_corr = any(
                op.get(k) is not None and str(op.get(k)).strip() != ""
                for k in ("corrected_text", "new_value", "corrected", "replacement", "text")
            )
            if not has_explicit_corr:
                orig_val = first_val_by_field.get(tf) if tf else None
                shared_seed = (attempt_seed ^ ((idx + 1) * 0x517CC1B7)) & 0xFFFFFFFF
                op["corrected_text"] = _derive_realistic_overwrite_text(
                    orig_val, shared_seed
                )
        prepared.append(op)
    return prepared


def _mutations_for_page(
    mutation_dicts: Sequence[dict[str, Any]],
    *,
    page_index: int,
    page_count: int = 1,
    page_field_keys: set[str],
    field_pages: Mapping[str, int],
    first_page_by_field: Mapping[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Route field- or page-targeted mutations across pages and strip routing keys before dispatch."""
    eff_page_count = max(1, int(page_count))
    routed: list[dict[str, Any]] = []
    for raw_op in mutation_dicts:
        op = dict(raw_op)
        raw_pi = op.pop("page_index", None)
        raw_pn = op.pop("page_number", None)
        if raw_pi is not None:
            pi = _strict_int_routing_value(raw_pi, name="page_index")
            if pi < 0 or pi >= eff_page_count:
                raise ValueError(
                    f"mutation page_index {pi} out of range for {eff_page_count}-page document "
                    f"(valid: 0..{eff_page_count - 1})"
                )
            if pi == page_index:
                routed.append(op)
            continue
        if raw_pn is not None:
            pn = _strict_int_routing_value(raw_pn, name="page_number")
            if pn < 1 or pn > eff_page_count:
                raise ValueError(
                    f"mutation page_number {pn} out of range for {eff_page_count}-page document "
                    f"(valid: 1..{eff_page_count})"
                )
            if pn == page_index + 1:
                routed.append(op)
            continue
        target_field = op.get("target_field") or op.get("field")
        op_name = str(op.get("op") or "").strip().lower()
        if isinstance(target_field, str) and target_field.strip():
            tf = target_field.strip()
            if op_name == "handwritten_overwrite":
                # P1-A: Apply unrouted handwritten_overwrite consistently to EVERY page
                # displaying target_field so carried-forward headers never disagree across pages.
                if tf in page_field_keys:
                    routed.append(op)
                elif (
                    (not first_page_by_field or tf not in first_page_by_field)
                    and tf not in field_pages
                    and page_index == 0
                ):
                    routed.append(op)
                continue
            # Route other target_field mutations to ONE authoritative owning page.
            if tf in field_pages:
                owner_page = int(field_pages[tf])
            elif first_page_by_field and tf in first_page_by_field:
                owner_page = int(first_page_by_field[tf])
            elif tf in page_field_keys:
                owner_page = page_index
            else:
                owner_page = 0
            if owner_page == page_index:
                routed.append(op)
            continue
        routed.append(op)
    return routed


def _run_document_gates_detailed(
    rendered: RenderedDocument,
    degraded: DegradedDocument,
    *,
    font_paths: Sequence[str] | None,
    max_destroyed_fraction: float,
    task_family: str,
    template_spec: RenderedTemplateSpec | None,
    is_multipage_page: bool = False,
    is_custom_html: bool = False,
) -> tuple[bool, list[dict[str, Any]]]:
    """Run all document quality gates and return ``(all_passed, gate_results_list)``."""
    gates: list[tuple[str, QualityGateResult]] = [
        ("non_blank_render", check_non_blank_render(rendered)),
        ("zero_overflow", check_zero_overflow(rendered)),
        ("gt_visibility_and_bounds", check_gt_visibility_and_bounds(rendered)),
        ("font_cmap_coverage", check_font_cmap_coverage(rendered, font_paths=font_paths)),
        (
            "destructive_occlusion_budget",
            check_destructive_occlusion_budget(
                degraded, max_destroyed_fraction=max_destroyed_fraction
            ),
        ),
    ]
    # Verify non-empty surviving payload for the chosen task family.
    if task_family == "fields":
        surviving_fields, _ = extract_fields_from_gt(degraded.surviving_elements)
        if not surviving_fields and not degraded.occluded_fields:
            gates.append(("fields_present", QualityGateResult.reject("no_surviving_fields")))
        else:
            gates.append(
                (
                    "fields_present",
                    QualityGateResult.ok(
                        surviving_fields=len(surviving_fields),
                        occluded_fields=len(degraded.occluded_fields),
                    ),
                )
            )
    elif task_family == "page_ocr":
        page_text = extract_page_text_from_gt(degraded.surviving_elements)
        if not page_text.strip():
            gates.append(("page_ocr_non_empty", QualityGateResult.reject("empty_page_ocr_text")))
        else:
            gates.append(("page_ocr_non_empty", QualityGateResult.ok(chars=len(page_text))))
    elif task_family == "layout":
        regions = extract_layout_regions_from_gt(
            degraded.surviving_elements,
            width=degraded.image_width,
            height=degraded.image_height,
        )
        if not regions:
            gates.append(("layout_regions_present", QualityGateResult.reject("no_surviving_layout_regions")))
        else:
            gates.append(("layout_regions_present", QualityGateResult.ok(regions=len(regions))))
    elif task_family == "latex" and template_spec is not None and template_spec.family == "latex_sheet":
        formula_el = next((el for el in degraded.surviving_elements if el.role == "formula"), None)
        if formula_el is None or not template_spec.latex_expressions:
            gates.append(("latex_formula_present", QualityGateResult.reject("formula_occluded_or_missing")))
        else:
            gates.append(("latex_formula_present", QualityGateResult.ok()))

    # Automated realism, geometry, legibility, and GT-consistency critic runs on ALL profiles
    # (clean, office_scan, phone_photo, fax, thermal_faded, and v2 photo_* profiles; P1-8).
    # Photo-realism checks are strictly scoped inside critique_document to photo profiles only.
    surviving_fields, _ = extract_fields_from_gt(degraded.surviving_elements)
    fields_map: dict[str, Any] = dict(surviving_fields)
    for ok_k in degraded.occluded_fields:
        fields_map[ok_k] = None
    field_bboxes = {
        el.key: list(el.bbox)
        for el in degraded.surviving_elements
        if el.role == "field"
    }
    # Repeated clinical flag tokens ("Normal", "H", "L") legitimately appear on OTHER rows of a
    # lab report even after one analyte's flag cell is overwritten in pen; exclude analyte_*_flag
    # from the page-wide stale-original substring check in critique_document while keeping full
    # overwrite metadata on the final ground_truth.
    critic_field_meta = {
        k: v
        for k, v in degraded.field_metadata.items()
        if not (str(k).startswith("analyte_") and str(k).endswith("_flag"))
    }
    critic_gt: dict[str, Any] = {
        "family": template_spec.family if template_spec is not None else "",
        "fields": fields_map,
        "field_bboxes": field_bboxes,
        "unclamped_field_bboxes": dict(degraded.unclamped_field_bboxes),
        "occluded_fields": list(degraded.occluded_fields),
        "field_metadata": critic_field_meta,
        "damage_records": list(degraded.damage_records),
        "operators_applied": list(degraded.operators_applied),
        "page_text": extract_page_text_from_gt(degraded.surviving_elements),
        "page_quad": list(degraded.page_quad) if degraded.page_quad else None,
        "is_photo_profile": degraded.is_photo_profile,
    }
    is_v2_tmpl = bool(template_spec is not None and template_spec.data.get("is_multipage"))
    is_v2_photo = degraded.profile in VALID_PHOTO_PROFILES
    # When a synthetic layout fixture supplies standalone role="field" elements outside
    # non-field blocks (so even pre-degradation rendered page_text omits them), skip
    # page_text_consistency while ALWAYS enforcing fill-ratio and crop-legibility gates.
    raw_rendered_page_text = extract_page_text_from_gt(rendered.gt_elements)
    rendered_fields_raw, _ = extract_fields_from_gt(rendered.gt_elements)
    rendered_text_covers_fields = bool(
        not rendered_fields_raw
        or all(
            str(v).strip() in raw_rendered_page_text
            for v in rendered_fields_raw.values()
            if str(v).strip()
        )
    )
    enforce_fill = bool(
        is_v2_photo
        or (
            not is_custom_html
            and (template_spec is None or template_spec.family != "latex_sheet")
        )
    )
    dropped_key_set = set(degraded.dropped_keys)
    has_dropped_layout_block = any(
        el.role != "field" and el.key in dropped_key_set for el in rendered.gt_elements
    )
    enforce_text_consistency = bool(
        (is_v2_photo or (not is_custom_html and rendered_text_covers_fields))
        and not (
            task_family != "page_ocr"
            and has_dropped_layout_block
            and degraded.occluded_fields
        )
    )
    critic_reasons = critique_document(
        degraded.png_bytes,
        critic_gt,
        profile=degraded.profile,
        is_final_page=True,
        enforce_field_density=bool(is_v2_tmpl and not is_multipage_page),
        enforce_fill_ratio=enforce_fill,
        enforce_crop_legibility=True,
        enforce_page_text_consistency=enforce_text_consistency,
    )
    if not isinstance(critic_reasons, (list, tuple)):
        if getattr(critic_reasons, "passed", False) is True:
            critic_reasons = []
        else:
            critic_reasons = [str(critic_reasons)] if critic_reasons else []
    if critic_reasons:
        gates.append(
            (
                "document_critic",
                QualityGateResult.reject("document_critic_failed", reasons=critic_reasons),
            )
        )
    else:
        gates.append(("document_critic", QualityGateResult.ok(profile=degraded.profile)))

    gate_results = [
        {
            "gate": name,
            "passed": res.passed,
            "reason": res.reason,
            "metrics": dict(res.metrics),
        }
        for name, res in gates
    ]
    return all(r["passed"] for r in gate_results), gate_results


def materialize_document(
    spec: DocumentMaterializationSpec | Mapping[str, Any],
    *,
    seed: int,
    split: str = "train",
    renderer: Any = None,
) -> MaterializationResult:
    """Materialize a single OCR/document scenario into PNG bytes, DOM-derived GT, quality, and digest.

    Supports both built-in families (8 templates + ``field_overrides`` + ``field_schema`` +
    ``language`` + ``template_variant``) and arbitrary ``custom_html`` with ``data-gt`` elements.
    """
    raw_panels: Any = None
    raw_panel_types: Any = None
    raw_brief: str | None = None
    if isinstance(spec, DocumentMaterializationSpec):
        parsed = spec
        if parsed.brief is not None and str(parsed.brief).strip():
            raw_brief = str(parsed.brief).strip()
    else:
        spec_dict = dict(spec)
        raw_extra = spec_dict.pop("extra", None)
        extra_map = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}
        raw_panels = (
            spec_dict.pop("panels", None)
            or spec_dict.pop("panel", None)
            or spec_dict.pop("lab_panels", None)
            or extra_map.get("panels")
            or extra_map.get("panel")
            or extra_map.get("lab_panels")
        )
        raw_panel_types = spec_dict.pop("panel_types", None) or extra_map.get("panel_types")
        brief_cand = spec_dict.get("brief") or extra_map.get("brief")
        if brief_cand is not None and str(brief_cand).strip():
            raw_brief = str(brief_cand).strip()
            spec_dict["brief"] = raw_brief
        parsed = DocumentMaterializationSpec.model_validate(spec_dict)
    eff_split = str(split or "train").strip().lower() or "train"
    if eff_split in ("val", "dev"):
        eff_split = "validation"

    lang = normalize_language_code(parsed.language)
    font_paths_tuple = tuple(str(p) for p in parsed.font_paths if str(p).strip())
    mutation_dicts = [m.to_op_dict() for m in parsed.mutations]

    # Resolve profile: default "clean" unless specified on spec. Any scan profile included in
    # ``mutations`` (e.g. ``{"op": "office_scan"}``) is expanded directly by image_perturb.
    profile = resolve_document_scan_profile(parsed.perturb_profile or "clean") or "clean"
    if profile not in ALL_DEGRADATION_PROFILES:
        raise ValueError(
            f"unknown perturb_profile {parsed.perturb_profile!r}; expected one of {ALL_DEGRADATION_PROFILES}"
        )
    # P1-5: When perturb_profile is default ("clean") or "office_scan", honor explicit capture
    # cues from brief / prompt (desk photo, WhatsApp, fax halftone, flash glare).
    brief_capture_text = " ".join(
        part
        for part in (
            raw_brief,
            str(parsed.field_overrides.get("brief") or "").strip() if parsed.field_overrides else "",
            parsed.prompt.strip() if parsed.prompt else "",
        )
        if part
    )
    if profile in ("clean", "office_scan") and brief_capture_text:
        has_explicit_scan_op = any(
            str(m.get("op") or "").strip().lower() in ALL_DEGRADATION_PROFILES
            for m in mutation_dicts
        )
        if not has_explicit_scan_op:
            inferred_profile = infer_document_capture_profile_from_brief(brief_capture_text)
            if inferred_profile is not None and inferred_profile in ALL_DEGRADATION_PROFILES:
                profile = inferred_profile

    is_custom = bool(parsed.custom_html and parsed.custom_html.strip())
    if is_custom:
        doc_family = parsed.family.strip().lower() or "custom"
    else:
        resolved_families = resolve_domain_families(parsed.family)
        doc_family = resolved_families[0]
        if doc_family == "indic_letter" and not is_indic_language(lang):
            lang = "hi"

    last_result: MaterializationResult | None = None
    attempts = 1 if is_custom else max(1, int(parsed.max_retries) + 1)
    mutation_target_fields = [
        str(m.get("target_field") or m.get("field") or "").strip()
        for m in mutation_dicts
        if str(m.get("target_field") or m.get("field") or "").strip()
    ]
    invoice_overwrite_hint = (
        _extract_invoice_overwrite_hint(mutation_dicts, parsed.field_overrides)
        if doc_family == "invoice"
        else None
    )

    for attempt in range(attempts):
        attempt_seed = _derive_attempt_seed(seed, attempt)
        tmpl_spec: RenderedTemplateSpec | None = None
        if is_custom:
            assert parsed.custom_html is not None
            html_doc, eff_fonts = prepare_custom_document_html(
                parsed.custom_html,
                split=eff_split,
                language=lang,
                font_paths=font_paths_tuple,
            )
            eff_w = int(parsed.width)
            eff_h = int(parsed.height)
            eff_script = script_for_language(lang)
            eff_variant = "custom_html"
            eff_diff = parsed.difficulty
        else:
            diff_rng = random.Random(attempt_seed ^ 0x5A5A5A5A)
            doc_diff = (
                parsed.difficulty
                if parsed.difficulty in ("easy", "medium", "hard")
                else diff_rng.choice(("easy", "medium", "hard"))
            )
            tmpl_kwargs: dict[str, Any] = {
                "family": doc_family,
                "split": eff_split,
                "seed": attempt_seed,
                "language": lang,
                "difficulty": doc_diff,
                "field_schema": parsed.field_schema or None,
                "katex_dir": parsed.katex_dir,
                "font_paths": font_paths_tuple,
                "template_variant": parsed.template_variant,
                "field_overrides": parsed.field_overrides or None,
            }
            if doc_family == "lab_report":
                if raw_panels is not None:
                    tmpl_kwargs["panels"] = raw_panels
                if raw_panel_types is not None:
                    tmpl_kwargs["panel_types"] = raw_panel_types
                eff_brief = raw_brief or (
                    parsed.prompt.strip() if parsed.prompt and parsed.prompt.strip() else None
                )
                if eff_brief:
                    tmpl_kwargs["brief"] = eff_brief
                if mutation_target_fields:
                    tmpl_kwargs["target_fields"] = mutation_target_fields
            if doc_family == "invoice" and invoice_overwrite_hint is not None:
                if invoice_overwrite_hint[0] == "grand_total":
                    tmpl_kwargs["grand_total_hint"] = invoice_overwrite_hint[1]
                elif invoice_overwrite_hint[0] == "subtotal":
                    tmpl_kwargs["subtotal_hint"] = invoice_overwrite_hint[1]
            for opt_attr in (
                "n_items",
                "line_count",
                "inter_state",
                "vendor_state_code",
                "buyer_state_code",
                "state_codes",
                "page_count",
                "reverse_charge",
            ):
                opt_val = getattr(parsed, opt_attr, None)
                if opt_val is not None:
                    tmpl_kwargs[opt_attr] = opt_val
            tmpl_spec = build_document_template(**tmpl_kwargs)
            html_doc = tmpl_spec.html
            eff_w = tmpl_spec.width
            eff_h = tmpl_spec.height
            eff_fonts = tmpl_spec.font_paths
            eff_script = tmpl_spec.script
            eff_variant = tmpl_spec.variant
            eff_diff = tmpl_spec.difficulty
            lang = tmpl_spec.language

        packet_meta: dict[str, Any] = {}
        rendered_pages: list[RenderedDocument] = []
        field_pages_map: dict[str, int] = {}
        try:
            if tmpl_spec is not None and tmpl_spec.data.get("is_multipage"):
                from .render import ChromiumPagePool  # noqa: PLC0415

                pool_arg = renderer if isinstance(renderer, ChromiumPagePool) else None
                packet = render_multipage_document(
                    html_doc,
                    device_scale_factor=2.0,
                    include_pdf=False,
                    seed=attempt_seed & 0xFFFFFFFF,
                    template_family=doc_family,
                    template_variant=eff_variant,
                    font_paths=eff_fonts,
                    deadline_seconds=float(parsed.deadline_seconds),
                    renderer=pool_arg,
                )
                rendered_pages = list(packet.pages[:MAX_MULTIPAGE_DOCUMENT_PAGES])
                rendered = rendered_pages[0]
                # F13: Keep only field_pages entries pointing to rendered pages (< len(rendered_pages)).
                field_pages_map = {
                    k: int(v)
                    for k, v in packet.field_pages.items()
                    if 0 <= int(v) < len(rendered_pages)
                }
                packet_meta = {
                    "page_count": len(rendered_pages),
                    "device_scale_factor": packet.device_scale_factor,
                    "field_pages": field_pages_map,
                    "carried_forward_fields": dict(packet.carried_forward_fields),
                }
            else:
                rendered = render_document_html(
                    html_doc,
                    width=eff_w,
                    height=eff_h,
                    seed=attempt_seed & 0xFFFFFFFF,
                    template_family=doc_family,
                    template_variant=eff_variant,
                    font_paths=eff_fonts,
                    deadline_seconds=float(parsed.deadline_seconds),
                    renderer=renderer,
                )
                rendered_pages = [rendered]
        except PageRenderError as exc:
            gate_results = [
                {
                    "gate": "chromium_render",
                    "passed": False,
                    "reason": "page_render_error",
                    "metrics": {"detail": str(exc)},
                }
            ]
            gt_err: dict[str, Any] = {
                "fields": {},
                "page_text": "",
                "occluded_fields": [],
                "field_metadata": {},
                "mutations_applied": [],
                "verifier_id": "document_fields.v1",
            }
            prompt_err = parsed.prompt or f"Extract fields from this {doc_family} document."
            last_result = MaterializationResult(
                media_kind="image",
                media_mime="image/png",
                media_bytes=b"",
                sample_rate=None,
                ground_truth=gt_err,
                prompt=prompt_err,
                verifier_id="document_fields.v1",
                quality={"passed": False, "gate_results": gate_results},
                digest=compute_materialization_digest(
                    media_kind="image",
                    media_mime="image/png",
                    media_bytes=b"",
                    sample_rate=None,
                    ground_truth=gt_err,
                    prompt=prompt_err,
                    verifier_id="document_fields.v1",
                ),
                metadata={
                    "family": doc_family,
                    "template_variant": eff_variant,
                    "split": eff_split,
                    "language": lang,
                    "script": eff_script,
                    "seed": attempt_seed,
                    "attempt": attempt,
                },
            )
            continue

        # Anchor untargeted torn_corner to an explicit brief occlusion target when stated (P1-N1).
        all_rendered_field_keys = [
            el.key for pg in rendered_pages for el in pg.gt_elements if el.role == "field"
        ]
        brief_occ_target = _extract_brief_occlusion_target(
            brief_capture_text, all_rendered_field_keys
        )
        eff_mutation_dicts: list[dict[str, Any]] = []
        for raw_m in mutation_dicts:
            m_copy = dict(raw_m)
            if (
                str(m_copy.get("op") or "").strip().lower() == "torn_corner"
                and not str(m_copy.get("target_field") or m_copy.get("field") or "").strip()
                and brief_occ_target is not None
            ):
                m_copy["target_field"] = brief_occ_target
                m_copy.pop("corner", None)
            eff_mutation_dicts.append(m_copy)

        is_multipage_packet = len(rendered_pages) > 1
        degraded_pages: list[DegradedDocument] = []
        if is_multipage_packet:
            prepared_muts = _prepare_multipage_mutations(
                eff_mutation_dicts,
                rendered_pages=rendered_pages,
                attempt_seed=attempt_seed,
            )
            prepared_muts = _inject_companion_lab_flag_overwrites(
                prepared_muts,
                tmpl_spec=tmpl_spec,
                rendered_pages=rendered_pages,
            )
            first_page_by_field: dict[str, int] = {}
            packet_field_counts: dict[str, int] = {}
            for p_idx, page_rendered in enumerate(rendered_pages):
                page_seen_fields: set[str] = set()
                for el in page_rendered.gt_elements:
                    if el.key not in first_page_by_field:
                        first_page_by_field[el.key] = p_idx
                    if el.role == "field":
                        page_seen_fields.add(el.key)
                for fk in page_seen_fields:
                    packet_field_counts[fk] = packet_field_counts.get(fk, 0) + 1
            for p_idx, page_rendered in enumerate(rendered_pages):
                page_seed = _derive_page_seed(attempt_seed, p_idx)
                page_muts = _mutations_for_page(
                    prepared_muts,
                    page_index=p_idx,
                    page_count=len(rendered_pages),
                    page_field_keys={el.key for el in page_rendered.gt_elements},
                    field_pages=field_pages_map,
                    first_page_by_field=first_page_by_field,
                )
                page_muts = _anchor_torn_corner_ops(
                    page_muts,
                    page_rendered=page_rendered,
                    all_page_field_counts=packet_field_counts,
                )
                pg_deg = degrade_document(
                    page_rendered,
                    profile=profile,
                    extra_operators=page_muts or None,
                    seed=page_seed,
                    destructive_occlusion_threshold=MIN_OCCLUDED_FIELD_FRACTION,
                )
                has_real_occ = any(
                    float(pg_deg.occlusion_fractions.get(k, 0.0)) >= MIN_OCCLUDED_FIELD_FRACTION
                    for k in pg_deg.occluded_fields
                )
                if (
                    _has_active_torn_corner(page_muts)
                    and not has_real_occ
                    and any(el.role == "field" for el in page_rendered.gt_elements)
                ):
                    retargeted = _anchor_torn_corner_ops(
                        page_muts,
                        page_rendered=page_rendered,
                        all_page_field_counts=packet_field_counts,
                        force_retarget=True,
                    )
                    pg_deg = degrade_document(
                        page_rendered,
                        profile=profile,
                        extra_operators=retargeted or None,
                        seed=page_seed,
                        destructive_occlusion_threshold=MIN_OCCLUDED_FIELD_FRACTION,
                    )
                degraded_pages.append(pg_deg)
            degraded = degraded_pages[0]
        else:
            prepared_single = _prepare_multipage_mutations(
                eff_mutation_dicts,
                rendered_pages=rendered_pages,
                attempt_seed=attempt_seed,
            )
            prepared_single = _inject_companion_lab_flag_overwrites(
                prepared_single,
                tmpl_spec=tmpl_spec,
                rendered_pages=rendered_pages,
            )
            single_muts = _mutations_for_page(
                prepared_single,
                page_index=0,
                page_count=1,
                page_field_keys={el.key for el in rendered.gt_elements},
                field_pages={},
            )
            single_muts = _anchor_torn_corner_ops(
                single_muts,
                page_rendered=rendered,
            )
            single_seed = _derive_page_seed(attempt_seed, 0)
            degraded = degrade_document(
                rendered,
                profile=profile,
                extra_operators=single_muts or None,
                seed=single_seed,
                destructive_occlusion_threshold=MIN_OCCLUDED_FIELD_FRACTION,
            )
            has_real_single_occ = any(
                float(degraded.occlusion_fractions.get(k, 0.0)) >= MIN_OCCLUDED_FIELD_FRACTION
                for k in degraded.occluded_fields
            )
            if (
                _has_active_torn_corner(single_muts)
                and not has_real_single_occ
                and any(el.role == "field" for el in rendered.gt_elements)
            ):
                retargeted_single = _anchor_torn_corner_ops(
                    single_muts,
                    page_rendered=rendered,
                    force_retarget=True,
                )
                degraded = degrade_document(
                    rendered,
                    profile=profile,
                    extra_operators=retargeted_single or None,
                    seed=single_seed,
                    destructive_occlusion_threshold=MIN_OCCLUDED_FIELD_FRACTION,
                )
            degraded_pages = [degraded]

        # Determine primary task family.
        if parsed.task_family is not None:
            task_family = parsed.task_family
        elif is_custom:
            has_fields = any(
                el.role == "field" for pg in rendered_pages for el in pg.gt_elements
            )
            task_family = "fields" if has_fields else "page_ocr"
        else:
            task_family = default_task_families_for_domain(doc_family, (lang,))[0]

        if is_multipage_packet:
            # Merge surviving fields, occluded fields, field_metadata, page_text, layout_regions,
            # damage_records, and annotations across ALL pages (Page 1..N).
            fields_gt: dict[str, Any] = {}
            field_types: dict[str, str] = {}
            all_surviving_keys: set[str] = set()
            all_surviving_element_keys: set[str] = set()
            all_packet_field_keys: set[str] = set()
            all_packet_element_keys: set[str] = set()
            overwritten_field_keys: set[str] = set()
            field_values_by_page: dict[str, dict[int, Any]] = {}
            raw_occluded_keys: list[str] = []
            merged_field_metadata: dict[str, Any] = {}
            merged_operators: list[dict[str, Any]] = []
            merged_damage_records: list[dict[str, Any]] = []
            merged_annotations: list[dict[str, Any]] = []
            raw_dropped_keys: list[str] = []
            merged_occlusion_fractions: dict[str, float] = {}
            layout_regions: list[dict[str, Any]] = []
            page_text_chunks: list[tuple[int, str]] = []
            page_dimensions_map: dict[int, tuple[int, int]] = {}

            gate_results: list[dict[str, Any]] = []
            all_pages_passed = True

            for p_idx, (pg_rendered, pg_degraded) in enumerate(
                zip(rendered_pages, degraded_pages, strict=True)
            ):
                page_number = p_idx + 1
                page_dimensions_map[page_number] = (
                    int(pg_degraded.image_width),
                    int(pg_degraded.image_height),
                )
                for el in pg_rendered.gt_elements:
                    all_packet_element_keys.add(el.key)
                    if el.role == "field":
                        all_packet_field_keys.add(el.key)
                for el in pg_degraded.surviving_elements:
                    all_surviving_element_keys.add(el.key)
                pg_passed, pg_gates = _run_document_gates_detailed(
                    pg_rendered,
                    pg_degraded,
                    font_paths=font_paths_tuple or None,
                    max_destroyed_fraction=float(parsed.max_destroyed_fraction),
                    task_family=task_family,
                    template_spec=tmpl_spec,
                    is_multipage_page=True,
                    is_custom_html=is_custom,
                )
                for g in pg_gates:
                    # Per-page structural/visual gates must pass on every page; task-family
                    # presence and overall destructive occlusion budget are checked on the
                    # merged packet below (F1 / F13).
                    if g["gate"] in (
                        "fields_present",
                        "layout_regions_present",
                        "destructive_occlusion_budget",
                    ):
                        continue
                    tagged = dict(g)
                    if p_idx > 0:
                        tagged["gate"] = f"page_{page_number}_{g['gate']}"
                    tagged_metrics = dict(tagged.get("metrics") or {})
                    tagged_metrics["page_number"] = page_number
                    tagged["metrics"] = tagged_metrics
                    gate_results.append(tagged)
                    if not tagged["passed"]:
                        all_pages_passed = False

                pg_overwritten: set[str] = {
                    fk
                    for fk, fmeta in pg_degraded.field_metadata.items()
                    if isinstance(fmeta, Mapping)
                    and (
                        str(fmeta.get("source") or "").lower() == "handwritten_overwrite"
                        or bool(fmeta.get("overwritten"))
                        or bool(fmeta.get("was_overwritten"))
                        or "original_value" in fmeta
                    )
                }
                pg_surviving, pg_types = extract_fields_from_gt(
                    pg_degraded.surviving_elements
                )
                # P1-A / F2: Track every surviving occurrence per field across pages so we can
                # verify cross-occurrence consistency and preserve overwritten values cleanly.
                for fk, fv in pg_surviving.items():
                    field_values_by_page.setdefault(fk, {})[page_number] = fv
                    if fk in pg_overwritten:
                        fields_gt[fk] = fv
                        overwritten_field_keys.add(fk)
                    elif fk not in overwritten_field_keys:
                        fields_gt.setdefault(fk, fv)
                field_types.update(pg_types)
                all_surviving_keys.update(pg_surviving.keys())
                for occ_key in pg_degraded.occluded_fields:
                    if occ_key not in raw_occluded_keys:
                        raw_occluded_keys.append(occ_key)
                    if occ_key not in field_types:
                        orig_el = next(
                            (el for el in pg_rendered.gt_elements if el.key == occ_key),
                            None,
                        )
                        if orig_el is not None:
                            field_types[occ_key] = orig_el.field_type

                for fk, fmeta in pg_degraded.field_metadata.items():
                    entry = dict(fmeta) if isinstance(fmeta, Mapping) else {"value": fmeta}
                    entry["page_number"] = page_number
                    if fk in pg_overwritten or fk not in merged_field_metadata:
                        merged_field_metadata[fk] = entry

                for op_rec in pg_degraded.operators_applied:
                    op_copy = dict(op_rec)
                    op_copy["page_number"] = page_number
                    merged_operators.append(op_copy)
                for dmg_rec in pg_degraded.damage_records:
                    dmg_copy = dict(dmg_rec)
                    dmg_copy["page_number"] = page_number
                    merged_damage_records.append(dmg_copy)
                for ann_rec in pg_degraded.annotations:
                    ann_copy = dict(ann_rec)
                    ann_copy["page_number"] = page_number
                    merged_annotations.append(ann_copy)
                for dk in pg_degraded.dropped_keys:
                    if dk not in raw_dropped_keys:
                        raw_dropped_keys.append(dk)
                # P2-6: Take min occlusion fraction across ALL pages where a key appears
                # (including clean 0.0 pages where occlusion_fractions may omit the key).
                page_seen_keys = {el.key for el in pg_rendered.gt_elements}
                for ok_k in page_seen_keys | set(pg_degraded.occlusion_fractions.keys()):
                    frac = float(pg_degraded.occlusion_fractions.get(ok_k, 0.0))
                    if ok_k in merged_occlusion_fractions:
                        merged_occlusion_fractions[ok_k] = min(
                            merged_occlusion_fractions[ok_k], frac
                        )
                    else:
                        merged_occlusion_fractions[ok_k] = frac

                pg_text = extract_page_text_from_gt(pg_degraded.surviving_elements)
                if pg_degraded.annotations:
                    ann_lines = [
                        f"[ANNOTATION] {str(a.get('text') or '').strip()}"
                        for a in pg_degraded.annotations
                        if str(a.get("text") or "").strip()
                    ]
                    if ann_lines:
                        pg_text = (pg_text + "\n" + "\n".join(ann_lines)).strip()
                page_text_chunks.append((page_number, pg_text))

                for reg in extract_layout_regions_from_gt(
                    pg_degraded.surviving_elements,
                    width=pg_degraded.image_width,
                    height=pg_degraded.image_height,
                ):
                    reg_copy = dict(reg)
                    reg_copy["page_number"] = page_number
                    layout_regions.append(reg_copy)

            # A carried-forward header field visible on another page stays readable; only fields
            # with zero unoccluded occurrences remain occluded or dropped (INV-3 / F13).
            # Also exclude cross-page / arithmetic derivable fields (e.g. page_k_brought_forward
            # when page_{k-1}_carried_forward survived, or line_i_total when qty & unit_price
            # survived) unless explicitly targeted by a destructive operator (RC-12).
            explicit_pkt_occluded = {
                str(rec["target_field"])
                for rec in merged_damage_records
                if rec.get("expect_occluded") and rec.get("target_field")
            }

            def _is_packet_derivable(field_key: str) -> bool:
                m_bf = re.fullmatch(r"page_(\d+)_brought_forward", field_key)
                if m_bf:
                    prev_idx = int(m_bf.group(1)) - 1
                    if prev_idx >= 0 and f"page_{prev_idx}_carried_forward" in all_surviving_keys:
                        return True
                m_cf = re.fullmatch(r"page_(\d+)_carried_forward", field_key)
                if m_cf:
                    next_idx = int(m_cf.group(1)) + 1
                    if f"page_{next_idx}_brought_forward" in all_surviving_keys:
                        return True
                m_ln = re.fullmatch(r"(line|item)_(\d+)_total", field_key)
                if m_ln:
                    prefix, idx_s = m_ln.groups()
                    if (
                        f"{prefix}_{idx_s}_qty" in all_surviving_keys
                        and f"{prefix}_{idx_s}_unit_price" in all_surviving_keys
                    ):
                        return True
                return False

            # P1-N1 / W3-P0-1: Never restore pre-degradation printed values for fields already
            # marked unreadable by destructive erasure (full-height slices, partial_occlusion,
            # black_redaction, torn_corner) or photo-frame clipping, and default missing
            # occlusion fractions to 1.0 (never 0.0).
            pre_degrade_fields_pkt: dict[str, str] = {}
            pre_degrade_types_pkt: dict[str, str] = {}
            hard_unreadable_pkt: set[str] = set()
            for pg_r, pg_d in zip(rendered_pages, degraded_pages, strict=True):
                pg_rf, pg_rt = extract_fields_from_gt(pg_r.gt_elements)
                for k_r, v_r in pg_rf.items():
                    pre_degrade_fields_pkt.setdefault(k_r, v_r)
                for k_t, v_t in pg_rt.items():
                    pre_degrade_types_pkt.setdefault(k_t, v_t)
                for u_idx in pg_d.unreadable_rect_indices:
                    if 0 <= u_idx < len(pg_r.gt_elements):
                        hard_unreadable_pkt.add(pg_r.gt_elements[u_idx].key)
            for drec in merged_damage_records:
                if (
                    drec.get("expect_occluded") is True
                    and str(drec.get("op") or "").strip().lower()
                    in ("partial_occlusion", "black_redaction", "torn_corner", "canvas_clip")
                    and drec.get("target_field")
                ):
                    hard_unreadable_pkt.add(str(drec["target_field"]))

            merged_occluded_fields: list[str] = []
            for k in raw_occluded_keys:
                if k in all_surviving_keys:
                    continue
                if k not in explicit_pkt_occluded and _is_packet_derivable(k):
                    continue
                occ_frac_k = float(merged_occlusion_fractions.get(k, 1.0))
                if k in hard_unreadable_pkt or occ_frac_k >= MIN_OCCLUDED_FIELD_FRACTION:
                    merged_occluded_fields.append(k)
                elif k in pre_degrade_fields_pkt:
                    fields_gt[k] = pre_degrade_fields_pkt[k]
                    all_surviving_keys.add(k)
                    if k in pre_degrade_types_pkt and k not in field_types:
                        field_types[k] = pre_degrade_types_pkt[k]
            merged_dropped_keys: list[str] = [
                k for k in raw_dropped_keys if k not in all_surviving_element_keys
            ]
            for occ_key in merged_occluded_fields:
                fields_gt[occ_key] = None
            for pg_rendered, pg_degraded in zip(rendered_pages, degraded_pages, strict=True):
                _reconcile_torn_corner_occlusions(
                    pg_degraded,
                    fields_gt,
                    merged_occluded_fields,
                    field_types,
                    pg_rendered,
                    surviving_anywhere=all_surviving_keys,
                )
            _reconcile_post_overwrite_lab_flags(
                fields_gt,
                field_types,
                merged_field_metadata,
                tmpl_spec,
                field_pages=field_pages_map,
            )
            _reconcile_post_overwrite_invoice_words(
                fields_gt,
                field_types,
                merged_field_metadata,
                field_pages=field_pages_map,
            )

            # Reconcile cross-page field_pages so every graded field points to an actual surviving
            # page (when visible) and only keys present in fields_gt remain in field_pages.
            if packet_meta:
                reconciled_field_pages: dict[str, int] = {}
                for fk in fields_gt:
                    if fk in field_values_by_page and field_values_by_page[fk]:
                        reconciled_field_pages[fk] = min(field_values_by_page[fk].keys()) - 1
                    elif fk in field_pages_map:
                        reconciled_field_pages[fk] = field_pages_map[fk]
                field_pages_map = reconciled_field_pages
                packet_meta["field_pages"] = reconciled_field_pages

            # Packet-level field density check for v2 photo profiles (replaces sparse per-page check).
            if (
                tmpl_spec is not None
                and tmpl_spec.data.get("is_multipage")
                and degraded.profile in VALID_PHOTO_PROFILES
            ):
                min_pkt_fields = MIN_FIELDS_BY_FAMILY.get(doc_family)
                if min_pkt_fields is not None and len(fields_gt) < min_pkt_fields:
                    gate_results.append(
                        {
                            "gate": "packet_field_density",
                            "passed": False,
                            "reason": "field_density_too_low",
                            "metrics": {
                                "family": doc_family,
                                "field_count": len(fields_gt),
                                "min_fields": min_pkt_fields,
                            },
                        }
                    )
                    all_pages_passed = False

            # P1-A: Cross-occurrence consistency gate — every surviving non-occluded occurrence
            # of a repeated/carried-forward field across pages must agree on the same value.
            inconsistent_fields: dict[str, dict[int, Any]] = {
                fk: page_vals
                for fk, page_vals in field_values_by_page.items()
                if len({str(v).strip() for v in page_vals.values()}) > 1
            }
            consistency_ok = not inconsistent_fields
            gate_results.append(
                {
                    "gate": "field_value_consistency",
                    "passed": consistency_ok,
                    "reason": None if consistency_ok else "field_value_inconsistent",
                    "metrics": {
                        "checked_fields": len(field_values_by_page),
                        "inconsistent_fields": sorted(inconsistent_fields.keys()),
                        "page_count": len(degraded_pages),
                    },
                }
            )
            if not consistency_ok:
                all_pages_passed = False

            # F13 / P2-3: Packet-level destructive occlusion budget across ALL pages.
            # Evaluate fields for fields-extraction tasks and ALL GT elements for page_ocr/layout.
            if task_family == "fields":
                budget_total_count = max(
                    1, len(all_packet_field_keys | set(fields_gt.keys()))
                )
                budget_destroyed_count = len(merged_occluded_fields)
            else:
                budget_total_count = max(1, len(all_packet_element_keys))
                budget_destroyed_count = len(merged_dropped_keys)
            eff_destroyed_fraction = round(
                budget_destroyed_count / budget_total_count, 4
            )
            occ_budget_ok = eff_destroyed_fraction <= float(
                parsed.max_destroyed_fraction
            )
            gate_results.append(
                {
                    "gate": "destructive_occlusion_budget",
                    "passed": occ_budget_ok,
                    "reason": None if occ_budget_ok else "excessive_gt_destruction",
                    "metrics": {
                        "destroyed_fraction": eff_destroyed_fraction,
                        "occluded_field_count": len(merged_occluded_fields),
                        "dropped_element_count": len(merged_dropped_keys),
                        "total_count": budget_total_count,
                        "page_count": len(degraded_pages),
                    },
                }
            )
            if not occ_budget_ok:
                all_pages_passed = False

            if task_family == "fields":
                fields_ok = bool(fields_gt or merged_occluded_fields)
                gate_results.append(
                    {
                        "gate": "fields_present",
                        "passed": fields_ok,
                        "reason": None if fields_ok else "no_surviving_fields",
                        "metrics": {
                            "surviving_fields": len(all_surviving_keys),
                            "occluded_fields": len(merged_occluded_fields),
                            "page_count": len(degraded_pages),
                        },
                    }
                )
                if not fields_ok:
                    all_pages_passed = False
            elif task_family == "layout":
                # F1: Run real score_layout self-check on merged multi-page regions!
                layout_ok = False
                layout_reason: str | None = "no_surviving_layout_regions"
                if layout_regions:
                    try:
                        self_reward, self_metrics = score_layout(
                            json.dumps(layout_regions),
                            layout_regions,
                            page_dimensions=page_dimensions_map,
                        )
                        layout_ok = bool(
                            self_metrics.get("exact_match") and self_reward >= 0.999
                        )
                        layout_reason = (
                            None if layout_ok else "layout_self_check_failed"
                        )
                    except (ValueError, TypeError) as exc:
                        layout_ok = False
                        layout_reason = f"layout_self_check_error:{type(exc).__name__}"
                gate_results.append(
                    {
                        "gate": "layout_regions_present",
                        "passed": layout_ok,
                        "reason": layout_reason,
                        "metrics": {
                            "regions": len(layout_regions),
                            "page_count": len(degraded_pages),
                        },
                    }
                )
                if not layout_ok:
                    all_pages_passed = False

            passed = all_pages_passed
            # F5: Join multi-page OCR text in natural reading order with plain "\n\n"
            # (NO undisclosed "--- Page N ---" markers that break verbatim CER grading).
            page_text = "\n\n".join(
                chunk for _, chunk in page_text_chunks if chunk
            ).strip()

            eff_occluded_fields = merged_occluded_fields
            eff_dropped_keys = merged_dropped_keys
            eff_field_metadata = merged_field_metadata
            eff_operators_applied = merged_operators
            eff_damage_records = merged_damage_records
            eff_annotations = merged_annotations
            eff_occlusion_fractions = merged_occlusion_fractions
            media_pages_payload: list[dict[str, Any]] = [
                {
                    "page_number": idx + 1,
                    "media_bytes": pg_deg.png_bytes,
                    "media_mime": "image/png",
                    "media_kind": "image",
                }
                for idx, pg_deg in enumerate(degraded_pages)
            ]
            pdf_bytes_payload: bytes | None = _assemble_pdf_from_pngs(
                [pg_deg.png_bytes for pg_deg in degraded_pages]
            ) or None
            page_dimensions_json: dict[str, list[int]] | None = {
                str(pnum): [dims[0], dims[1]]
                for pnum, dims in page_dimensions_map.items()
            }
        else:
            passed, gate_results = _run_document_gates_detailed(
                rendered,
                degraded,
                font_paths=font_paths_tuple or None,
                max_destroyed_fraction=float(parsed.max_destroyed_fraction),
                task_family=task_family,
                template_spec=tmpl_spec,
                is_multipage_page=False,
                is_custom_html=is_custom,
            )

            surviving_fields, field_types = extract_fields_from_gt(
                degraded.surviving_elements
            )
            pre_degrade_fields_s, pre_degrade_types_s = extract_fields_from_gt(rendered.gt_elements)
            hard_unreadable_s: set[str] = {
                rendered.gt_elements[u_idx].key
                for u_idx in degraded.unreadable_rect_indices
                if 0 <= u_idx < len(rendered.gt_elements)
            }
            for drec in degraded.damage_records:
                if (
                    drec.get("expect_occluded") is True
                    and str(drec.get("op") or "").strip().lower()
                    in ("partial_occlusion", "black_redaction", "torn_corner", "canvas_clip")
                    and drec.get("target_field")
                ):
                    hard_unreadable_s.add(str(drec["target_field"]))
            # Destructive-occlusion GT contract (INV-3 / P1-N1 / W3-P0-1): never restore printed
            # text for fields already marked unreadable by destructive erasure or photo clipping,
            # and default missing occlusion fractions to 1.0 (never 0.0).
            fields_gt = dict(surviving_fields)
            eff_occluded_fields = []
            for occ_key in degraded.occluded_fields:
                occ_frac_k = float(degraded.occlusion_fractions.get(occ_key, 1.0))
                if occ_key in hard_unreadable_s or occ_frac_k >= MIN_OCCLUDED_FIELD_FRACTION:
                    eff_occluded_fields.append(occ_key)
                    fields_gt[occ_key] = None
                    if occ_key not in field_types:
                        orig_el = next(
                            (el for el in rendered.gt_elements if el.key == occ_key), None
                        )
                        if orig_el is not None:
                            field_types[occ_key] = orig_el.field_type
                elif occ_key in pre_degrade_fields_s:
                    fields_gt[occ_key] = pre_degrade_fields_s[occ_key]
                    if occ_key in pre_degrade_types_s and occ_key not in field_types:
                        field_types[occ_key] = pre_degrade_types_s[occ_key]

            page_text = extract_page_text_from_gt(degraded.surviving_elements)
            if degraded.annotations:
                ann_lines = [
                    f"[ANNOTATION] {str(a.get('text') or '').strip()}"
                    for a in degraded.annotations
                    if str(a.get("text") or "").strip()
                ]
                if ann_lines:
                    page_text = (page_text + "\n" + "\n".join(ann_lines)).strip()
            layout_regions = extract_layout_regions_from_gt(
                degraded.surviving_elements,
                width=degraded.image_width,
                height=degraded.image_height,
            )
            eff_dropped_keys = list(degraded.dropped_keys)
            eff_field_metadata = dict(degraded.field_metadata)
            _reconcile_torn_corner_occlusions(
                degraded,
                fields_gt,
                eff_occluded_fields,
                field_types,
                rendered,
            )
            _reconcile_post_overwrite_lab_flags(
                fields_gt,
                field_types,
                eff_field_metadata,
                tmpl_spec,
            )
            _reconcile_post_overwrite_invoice_words(
                fields_gt,
                field_types,
                eff_field_metadata,
            )
            eff_operators_applied = list(degraded.operators_applied)
            eff_damage_records = list(degraded.damage_records)
            eff_annotations = list(degraded.annotations)
            eff_destroyed_fraction = degraded.destroyed_fraction
            eff_occlusion_fractions = dict(degraded.occlusion_fractions)
            media_pages_payload = []
            pdf_bytes_payload = None
            page_dimensions_json = None

        # P1-4 / Part 2 P1-1: Deterministic GST domain validation gate for ALL GST invoices
        # (both multi-page invoice_gst_* and single-page invoice in gst_mode=True) across ALL task families.
        is_gst_doc = bool(
            eff_variant.startswith("invoice_gst_")
            or (tmpl_spec is not None and tmpl_spec.data.get("is_gst"))
        )
        if is_gst_doc:
            ov_keys = {
                fk
                for fk, fm in eff_field_metadata.items()
                if isinstance(fm, Mapping) and fm.get("was_overwritten")
            }
            allow_bad_gstin = bool(
                parsed.field_overrides
                and any(
                    k in parsed.field_overrides
                    for k in ("vendor_gstin", "vendor_tax_id", "buyer_gstin")
                )
            )
            gst_check_fields = dict(fields_gt)
            if tmpl_spec is not None:
                if "currency_code" not in gst_check_fields and tmpl_spec.data.get("currency_code"):
                    gst_check_fields["currency_code"] = tmpl_spec.data["currency_code"]
            if parsed.field_overrides:
                for ck in ("currency_code", "currency"):
                    if ck in parsed.field_overrides and ck not in gst_check_fields:
                        gst_check_fields[ck] = parsed.field_overrides[ck]
            eff_rcm_val: bool | None = None
            if (
                "reverse_charge" not in gst_check_fields
                and tmpl_spec is not None
                and "reverse_charge" in tmpl_spec.data
            ):
                eff_rcm_val = str(tmpl_spec.data.get("reverse_charge") or "").strip().lower() in (
                    "yes",
                    "true",
                    "1",
                )
            gst_violations = validate_gst_invoice_gt(
                gst_check_fields,
                allow_invalid_gstin=allow_bad_gstin,
                overwritten_fields=ov_keys,
                reverse_charge=eff_rcm_val,
            )
            gst_ok = not gst_violations
            gate_results.append(
                {
                    "gate": "gst_domain_valid",
                    "passed": gst_ok,
                    "reason": None if gst_ok else "gst_domain_validation_failed",
                    "metrics": {"violations": gst_violations},
                }
            )
            if not gst_ok:
                passed = False

        is_indic = doc_family == "indic_letter" or is_indic_language(lang)
        if task_family == "fields":
            verifier_id = (
                "document_fields_with_damage.v1"
                if eff_occluded_fields
                else "document_fields.v1"
            )
            key_list = ", ".join(sorted(fields_gt.keys()))
            if is_multipage_packet:
                default_prompt = (
                    f"Extract the following fields across these {len(degraded_pages)} "
                    f"{doc_family.replace('_', ' ')} pages and return a single JSON object "
                    f"with exact keys: {key_list}."
                )
            else:
                default_prompt = (
                    f"Extract the following fields from this {doc_family.replace('_', ' ')} "
                    f"image and return a single JSON object with exact keys: {key_list}."
                )
            if eff_occluded_fields:
                default_prompt += " Report null for any field that is torn off, redacted, or unreadable."
        elif task_family == "layout":
            verifier_id = "layout_detection.v1"
            if is_multipage_packet and page_dimensions_json:
                dims_summary = ", ".join(
                    f"page {p}: {wh[0]}x{wh[1]}"
                    for p, wh in page_dimensions_json.items()
                )
                default_prompt = (
                    f"Detect all document layout regions across these {len(degraded_pages)} "
                    f"{doc_family.replace('_', ' ')} pages ({dims_summary}). Return a JSON array "
                    'of objects with keys "page_number" (1-indexed), "label", and "bbox" ([x0, y0, x1, y1]).'
                )
            else:
                default_prompt = (
                    f"Detect all document layout regions on this {degraded.image_width}x{degraded.image_height} "
                    'page. Return a JSON array of objects with keys "label" and "bbox" ([x0, y0, x1, y1]).'
                )
        elif task_family == "latex":
            verifier_id = "latex_ocr_cer.v1"
            default_prompt = "Transcribe the displayed mathematical equation into canonical LaTeX."
        else:
            verifier_id = "multilingual_ocr.v1" if is_indic else "ocr_cer.v1"
            if is_multipage_packet:
                default_prompt = (
                    f"Transcribe all visible text across all {len(degraded_pages)} "
                    f"{doc_family.replace('_', ' ')} document pages in reading order."
                )
            else:
                default_prompt = (
                    f"Transcribe all visible text on this {doc_family.replace('_', ' ')} "
                    "document page in reading order."
                )

        if parsed.prompt and parsed.prompt.strip():
            if task_family == "fields":
                prompt = _ensure_prompt_has_field_keys(
                    parsed.prompt,
                    sorted(fields_gt.keys()),
                    has_occluded=bool(eff_occluded_fields),
                )
            elif task_family == "layout":
                prompt = compose_framed_prompt(parsed.prompt, default_prompt)
            else:
                prompt = parsed.prompt
        else:
            prompt = default_prompt

        verifier_config: dict[str, Any] | None = None
        if task_family == "fields":
            critical_fields = [k for k in _CRITICAL_DOCUMENT_FIELDS if k in fields_gt]
            for ov_k, ov_meta in eff_field_metadata.items():
                if (
                    _is_overwritten_field_meta(ov_meta)
                    and ov_k in fields_gt
                    and ov_k not in critical_fields
                ):
                    critical_fields.append(ov_k)
            # P1-N4: Ensure handwritten-overwritten invoice fields (grand_total, subtotal, tax_amount)
            # and any other explicitly overwritten fields from damage_records are ALWAYS critical.
            for dmg_rec in eff_damage_records:
                if str(dmg_rec.get("op") or "").strip().lower() == "handwritten_overwrite":
                    tf_dmg = str(dmg_rec.get("target_field") or "").strip()
                    if tf_dmg and tf_dmg in fields_gt and tf_dmg not in critical_fields:
                        critical_fields.append(tf_dmg)
            verifier_config = {
                "pass_threshold": DEFAULT_DOCUMENT_PASS_THRESHOLD,
                "critical_fields": critical_fields,
            }

        ground_truth: dict[str, Any] = {
            "fields": fields_gt,
            "field_types": field_types,
            "page_text": page_text,
            "layout_regions": layout_regions,
            "occluded_fields": eff_occluded_fields,
            "dropped_keys": eff_dropped_keys,
            "field_metadata": eff_field_metadata,
            "mutations_applied": eff_operators_applied,
            "damage_records": eff_damage_records,
            "annotations": eff_annotations,
            "verifier_id": verifier_id,
        }
        if packet_meta:
            ground_truth["page_count"] = packet_meta["page_count"]
            ground_truth["field_pages"] = packet_meta["field_pages"]
            if packet_meta["carried_forward_fields"]:
                ground_truth["carried_forward_fields"] = packet_meta["carried_forward_fields"]
        if page_dimensions_json:
            ground_truth["page_dimensions"] = page_dimensions_json
        if verifier_config is not None:
            ground_truth["verifier_config"] = verifier_config
        if tmpl_spec is not None and tmpl_spec.latex_expressions:
            ground_truth["latex"] = tmpl_spec.latex_expressions[0]

        digest = compute_materialization_digest(
            media_kind="image",
            media_mime="image/png",
            media_bytes=degraded.png_bytes,
            sample_rate=None,
            ground_truth=ground_truth,
            prompt=prompt,
            verifier_id=verifier_id,
            media_pages=media_pages_payload or None,
            pdf_bytes=pdf_bytes_payload,
        )

        result_metadata: dict[str, Any] = {
            "family": doc_family,
            "task_family": task_family,
            "template_variant": eff_variant,
            "difficulty": eff_diff,
            "split": eff_split,
            "language": lang,
            "script": eff_script,
            "perturb_profile": profile,
            "image_width": degraded.image_width,
            "image_height": degraded.image_height,
            "destroyed_fraction": eff_destroyed_fraction,
            "occlusion_fractions": eff_occlusion_fractions,
            "seed": attempt_seed,
            "attempt": attempt,
        }
        if len(degraded_pages) > 1:
            result_metadata["page_count"] = len(degraded_pages)
        if page_dimensions_json:
            result_metadata["page_dimensions"] = page_dimensions_json
        if pdf_bytes_payload:
            result_metadata["pdf_sha256"] = (
                f"sha256:{hashlib.sha256(pdf_bytes_payload).hexdigest()}"
            )
        if verifier_config is not None:
            result_metadata["verifier_config"] = dict(verifier_config)
        if tmpl_spec is not None and tmpl_spec.data.get("panels"):
            result_metadata["panels"] = list(tmpl_spec.data["panels"])
        if tmpl_spec is not None and tmpl_spec.data.get("panel_ids"):
            result_metadata["panel_ids"] = list(tmpl_spec.data["panel_ids"])

        result = MaterializationResult(
            media_kind="image",
            media_mime="image/png",
            media_bytes=degraded.png_bytes,
            media_pages=media_pages_payload,
            pdf_bytes=pdf_bytes_payload,
            sample_rate=None,
            ground_truth=ground_truth,
            prompt=prompt,
            verifier_id=verifier_id,
            quality={"passed": passed, "gate_results": gate_results},
            digest=digest,
            metadata=result_metadata,
        )
        last_result = result
        if passed:
            return result
        # Do not retry deterministic failures caused by caller's requested mutations.
        if any(
            g["reason"] in ("excessive_gt_destruction", "field_value_inconsistent")
            or (
                g["reason"] == "document_critic_failed"
                and isinstance((g.get("metrics") or {}).get("reasons"), (list, tuple))
                and any(
                    "legibility_stacked_resolution_drop" in str(r)
                    for r in (g.get("metrics") or {}).get("reasons") or ()
                )
            )
            for g in gate_results
        ):
            return result

    assert last_result is not None
    return last_result


__all__ = [
    "GENERATOR_VERSION",
    "MIN_OCCLUDED_FIELD_FRACTION",
    "VALID_TASK_FAMILIES",
    "SealResult",
    "build_document_corpus",
    "default_task_families_for_domain",
    "generate_document_rows",
    "infer_document_capture_profile_from_brief",
    "materialize_document",
    "validate_gst_invoice_gt",
]
