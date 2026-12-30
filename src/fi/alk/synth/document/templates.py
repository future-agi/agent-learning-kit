"""Jinja-free offline HTML/CSS document templates for all 8 synthetic document families.

Every document family defines strictly disjoint ``train_validation`` and ``test`` CSS/layout
variants AND strictly disjoint pinned on-disk font families so held-out test splits exercise
genuinely unseen visual layouts, typography files, and color palettes. All templates embed
explicit ``@font-face`` rules referencing resolved on-disk font files via ``url('file://...')``
with ``font-display: block``, zero ``local()`` lookups, zero generic CSS fallbacks, and zero
external network URLs.
"""

from __future__ import annotations

import base64
import html as html_lib
import random
import re
import struct
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any

from ._pools import (
    DOCUMENT_FAMILIES,
    INDIC_LANGUAGE_SCRIPTS,
    LAB_ANALYTE_CATALOG,
    CustomFieldEntry,
    format_money,
    generate_custom_field_values,
    normalize_language_code,
    sample_article_data,
    sample_bank_statement_data,
    sample_clinical_lab_report_data,
    sample_dense_bank_statement_data,
    sample_dense_form_data,
    sample_gst_invoice_data,
    sample_indic_letter_data,
    sample_invoice_data,
    sample_kyc_form_data,
    sample_latex_sheet_data,
    sample_receipt_data,
    sample_table_data,
    script_for_language,
)
from .gst import (
    amount_to_indian_words,
    compute_gst_split,
    format_indian_currency,
    render_qr_svg,
)
from .latex import build_katex_inline_assets, build_latex_equation_markup, find_katex_dir
from .pages import (
    A4_CSS_HEIGHT,
    A4_CSS_WIDTH,
    build_multipage_html,
    paginate_rows_with_subtotals,
)

TEMPLATE_VARIANTS_BY_FAMILY: dict[str, dict[str, tuple[str, ...]]] = {
    "invoice": {
        "train_validation": ("invoice_classic_grid", "invoice_modern_band"),
        "test": ("invoice_test_ledger_serif", "invoice_test_sidebar_slate"),
    },
    "receipt": {
        "train_validation": ("receipt_thermal_80mm", "receipt_thermal_58mm"),
        "test": ("receipt_test_compact_boxed", "receipt_test_vintage_mono"),
    },
    "table": {
        "train_validation": ("table_corporate_striped", "table_audit_grid"),
        "test": ("table_test_executive_dark", "table_test_minimal_rules"),
    },
    "kyc_form": {
        "train_validation": ("kyc_form_boxed_classic", "kyc_form_two_column"),
        "test": ("kyc_form_test_serif_dossier", "kyc_form_test_shaded_cards"),
    },
    "article": {
        "train_validation": ("article_broadsheet_serif", "article_journal_clean"),
        "test": ("article_test_magazine_accent", "article_test_monograph_ruled"),
    },
    "bank_statement": {
        "train_validation": ("bank_stmt_standard_blue", "bank_stmt_compact_ledger"),
        "test": ("bank_stmt_test_private_serif", "bank_stmt_test_charcoal_band"),
    },
    "latex_sheet": {
        "train_validation": ("latex_sheet_academic_clean", "latex_sheet_exam_ruled"),
        "test": ("latex_sheet_test_monograph", "latex_sheet_test_framed_slate"),
    },
    "indic_letter": {
        "train_validation": ("indic_letter_official_crest", "indic_letter_memo_clean"),
        "test": ("indic_letter_test_bordered_formal", "indic_letter_test_sidebar_notice"),
    },
    "lab_report": {
        "train_validation": ("lab_report_clinical_panel", "lab_report_nabl_grid"),
        "test": ("lab_report_test_hospital_serif", "lab_report_test_compact_slate"),
    },
}

V2_MULTIPAGE_VARIANTS: dict[str, tuple[str, ...]] = {
    "invoice": ("invoice_gst_tally", "invoice_gst_zoho", "invoice_gst_sap_b1"),
    "bank_statement": ("bank_stmt_multipage_ledger",),
    "lab_report": ("lab_report_multipage_clinical",),
    "kyc_form": ("insurance_claim_multipage", "customs_declaration_multipage", "kyc_dossier_multipage"),
}

_KNOWN_SCRIPTS: frozenset[str] = frozenset(
    {"Latn", *(script for script, _name in INDIC_LANGUAGE_SCRIPTS.values())}
)

# Deterministic on-disk font candidate pools partitioned into train_validation vs test.
# Checks /opt/designworld-fonts, /usr/share/fonts/truetype/{noto,liberation2,dejavu}, and
# macOS /System/Library/Fonts(/Supplemental) & /Library/Fonts for dev parity.
_LATIN_FONT_CANDIDATES: dict[str, dict[str, tuple[str, ...]]] = {
    "train_validation": {
        "sans": (
            "/opt/designworld-fonts/inter/Inter-Variable.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/System/Library/Fonts/Geneva.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
        ),
        "serif": (
            "/opt/designworld-fonts/source-serif-4/SourceSerif4-Variable.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSerif-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            "/System/Library/Fonts/Supplemental/Georgia.ttf",
        ),
        "mono": (
            "/opt/designworld-fonts/jetbrains-mono/JetBrainsMono-Variable.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationMono-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
            "/System/Library/Fonts/SFNSMono.ttf",
        ),
    },
    "test": {
        "sans": (
            "/opt/designworld-fonts/noto-sans/NotoSans-Variable.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
            "/System/Library/Fonts/SFCompact.ttf",
        ),
        "serif": (
            "/usr/share/fonts/truetype/noto/NotoSerif-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSerif.ttf",
            "/System/Library/Fonts/Supplemental/STIXTwoText.ttf",
            "/System/Library/Fonts/NewYork.ttf",
        ),
        "mono": (
            "/usr/share/fonts/truetype/noto/NotoSansMono-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
            "/usr/share/fonts/truetype/freefont/FreeMono.ttf",
            "/System/Library/Fonts/Supplemental/AmericanTypewriter.ttc",
            "/System/Library/Fonts/Courier.ttc",
        ),
    },
}

_INDIC_FONT_CANDIDATES: dict[str, dict[str, tuple[str, ...]]] = {
    "Deva": {
        "train_validation": (
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-devanagari/Lohit-Devanagari.ttf",
            "/System/Library/Fonts/Kohinoor.ttc",
            "/System/Library/Fonts/Supplemental/ITFDevanagari.ttc",
        ),
        "test": (
            "/usr/share/fonts/truetype/noto/NotoSerifDevanagari-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagariUI-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-devanagari/Lohit-Devanagari.ttf",
            "/System/Library/Fonts/Supplemental/Devanagari Sangam MN.ttc",
            "/System/Library/Fonts/Supplemental/DevanagariMT.ttc",
        ),
    },
    "Taml": {
        "train_validation": (
            "/usr/share/fonts/truetype/noto/NotoSansTamil-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-tamil/Lohit-Tamil.ttf",
            "/System/Library/Fonts/Supplemental/Tamil Sangam MN.ttc",
            "/System/Library/Fonts/Supplemental/InaiMathi-MN.ttc",
        ),
        "test": (
            "/usr/share/fonts/truetype/noto/NotoSerifTamil-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansTamilUI-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-tamil/Lohit-Tamil.ttf",
            "/System/Library/Fonts/Supplemental/Tamil MN.ttc",
            "/System/Library/Fonts/Supplemental/InaiMathi-MN.ttc",
        ),
    },
    "Beng": {
        "train_validation": (
            "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-bengali/Lohit-Bengali.ttf",
            "/System/Library/Fonts/KohinoorBangla.ttc",
            "/System/Library/Fonts/Supplemental/Bangla MN.ttc",
        ),
        "test": (
            "/usr/share/fonts/truetype/noto/NotoSerifBengali-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansBengaliUI-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-bengali/Lohit-Bengali.ttf",
            "/System/Library/Fonts/Supplemental/Bangla Sangam MN.ttc",
            "/System/Library/Fonts/Supplemental/Bangla MN.ttc",
        ),
    },
    "Knda": {
        "train_validation": (
            "/usr/share/fonts/truetype/noto/NotoSansKannada-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-kannada/Lohit-Kannada.ttf",
            "/System/Library/Fonts/NotoSansKannada.ttc",
            "/System/Library/Fonts/Supplemental/Kannada MN.ttc",
        ),
        "test": (
            "/usr/share/fonts/truetype/noto/NotoSerifKannada-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansKannadaUI-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-kannada/Lohit-Kannada.ttf",
            "/System/Library/Fonts/Supplemental/Kannada Sangam MN.ttc",
            "/System/Library/Fonts/Supplemental/Kannada MN.ttc",
        ),
    },
    "Telu": {
        "train_validation": (
            "/usr/share/fonts/truetype/noto/NotoSansTelugu-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-telugu/Lohit-Telugu.ttf",
            "/System/Library/Fonts/KohinoorTelugu.ttc",
            "/System/Library/Fonts/Supplemental/Telugu MN.ttc",
        ),
        "test": (
            "/usr/share/fonts/truetype/noto/NotoSerifTelugu-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansTeluguUI-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-telugu/Lohit-Telugu.ttf",
            "/System/Library/Fonts/Supplemental/Telugu Sangam MN.ttc",
            "/System/Library/Fonts/Supplemental/Telugu MN.ttc",
        ),
    },
    "Gujr": {
        "train_validation": (
            "/usr/share/fonts/truetype/noto/NotoSansGujarati-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-gujarati/Lohit-Gujarati.ttf",
            "/System/Library/Fonts/KohinoorGujarati.ttc",
            "/System/Library/Fonts/Supplemental/GujaratiMT.ttc",
        ),
        "test": (
            "/usr/share/fonts/truetype/noto/NotoSerifGujarati-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansGujaratiUI-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-gujarati/Lohit-Gujarati.ttf",
            "/System/Library/Fonts/Supplemental/Gujarati Sangam MN.ttc",
            "/System/Library/Fonts/Supplemental/GujaratiMT.ttc",
        ),
    },
    "Mlym": {
        "train_validation": (
            "/usr/share/fonts/truetype/noto/NotoSansMalayalam-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-malayalam/Lohit-Malayalam.ttf",
            "/System/Library/Fonts/Supplemental/Malayalam Sangam MN.ttc",
        ),
        "test": (
            "/usr/share/fonts/truetype/noto/NotoSerifMalayalam-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansMalayalamUI-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-malayalam/Lohit-Malayalam.ttf",
            "/System/Library/Fonts/Supplemental/Malayalam MN.ttc",
        ),
    },
    "Guru": {
        "train_validation": (
            "/usr/share/fonts/truetype/noto/NotoSansGurmukhi-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-punjabi/Lohit-Gurmukhi.ttf",
            "/System/Library/Fonts/MuktaMahee.ttc",
            "/System/Library/Fonts/Supplemental/Gurmukhi.ttf",
        ),
        "test": (
            "/usr/share/fonts/truetype/noto/NotoSerifGurmukhi-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansGurmukhiUI-Regular.ttf",
            "/usr/share/fonts/truetype/lohit-punjabi/Lohit-Gurmukhi.ttf",
            "/System/Library/Fonts/Supplemental/Gurmukhi Sangam MN.ttc",
            "/System/Library/Fonts/Supplemental/Gurmukhi MN.ttc",
        ),
    },
}

_FONT_ROLE_CSS_NAMES: dict[str, dict[str, str]] = {
    "train_validation": {
        "sans": "AlkTrainSans",
        "serif": "AlkTrainSerif",
        "mono": "AlkTrainMono",
        "indic": "AlkTrainIndic",
    },
    "test": {
        "sans": "AlkTestSans",
        "serif": "AlkTestSerif",
        "mono": "AlkTestMono",
        "indic": "AlkTestIndic",
    },
}


@dataclass(frozen=True)
class RenderedTemplateSpec:
    """Generated offline HTML document and provenance metadata before Chromium rendering."""

    family: str
    variant: str
    split: str
    language: str
    script: str
    difficulty: str
    html: str
    width: int
    height: int
    data: dict[str, Any]
    custom_field_keys: tuple[str, ...] = ()
    latex_expressions: tuple[str, ...] = ()
    katex_used: bool = False
    font_paths: tuple[str, ...] = ()


def _normalize_bucket(bucket: str) -> str:
    cleaned = str(bucket).strip().lower()
    if cleaned in ("train", "validation", "val", "train_validation"):
        return "train_validation"
    if cleaned == "test":
        return "test"
    raise ValueError(f"unknown split bucket {bucket!r}; expected 'train_validation' or 'test'")


def _normalize_script(script: str) -> str:
    raw = str(script or "Latn").strip()
    if raw in _KNOWN_SCRIPTS:
        return raw
    for known in _KNOWN_SCRIPTS:
        if raw.lower() == known.lower():
            return known
    return script_for_language(raw)


def _pick_existing_font(candidates: Sequence[str], *, exclude: set[str]) -> Path | None:
    for raw in candidates:
        cand = Path(raw)
        if cand.is_file():
            resolved = str(cand.resolve())
            if resolved not in exclude:
                return Path(resolved)
    return None


def _resolve_pinned_font_roles(
    script: str,
    bucket: str,
    *,
    font_paths: Sequence[str | Path] = (),
) -> dict[str, Path]:
    """Resolve deterministic, split-disjoint on-disk font paths keyed by semantic role."""
    norm_script = _normalize_script(script)
    norm_bucket = _normalize_bucket(bucket)

    if font_paths:
        resolved_list: list[Path] = []
        for raw in font_paths:
            p = Path(raw)
            if not p.is_file():
                raise FileNotFoundError(f"caller-supplied pinned font file not found: {p}")
            resolved_list.append(p.resolve())
        roles: dict[str, Path] = {
            "sans": resolved_list[0],
            "serif": resolved_list[1 % len(resolved_list)],
            "mono": resolved_list[2 % len(resolved_list)],
        }
        if norm_script != "Latn":
            roles["indic"] = resolved_list[0]
        return roles

    # Resolve train_validation claims first so test is guaranteed strictly disjoint on disk.
    train_roles: dict[str, Path] = {}
    train_claimed: set[str] = set()
    for role in ("sans", "serif", "mono"):
        picked = _pick_existing_font(
            _LATIN_FONT_CANDIDATES["train_validation"][role], exclude=train_claimed
        )
        if picked is None:
            raise FileNotFoundError(
                f"no on-disk pinned Latin {role} font found for train_validation; "
                f"checked {_LATIN_FONT_CANDIDATES['train_validation'][role]}"
            )
        train_roles[role] = picked
        train_claimed.add(str(picked))

    if norm_script != "Latn":
        indic_cands = _INDIC_FONT_CANDIDATES.get(norm_script, {}).get("train_validation", ())
        picked_indic = _pick_existing_font(indic_cands, exclude=train_claimed)
        if picked_indic is None:
            raise FileNotFoundError(
                f"no on-disk pinned Indic font found for script={norm_script!r} (train_validation); "
                f"checked {indic_cands}"
            )
        train_roles["indic"] = picked_indic
        train_claimed.add(str(picked_indic))

    if norm_bucket == "train_validation":
        return train_roles

    test_roles: dict[str, Path] = {}
    test_claimed: set[str] = set(train_claimed)
    for role in ("sans", "serif", "mono"):
        picked = _pick_existing_font(
            _LATIN_FONT_CANDIDATES["test"][role], exclude=test_claimed
        )
        if picked is None:
            raise FileNotFoundError(
                f"no disjoint on-disk pinned Latin {role} font found for test; "
                f"checked {_LATIN_FONT_CANDIDATES['test'][role]}"
            )
        test_roles[role] = picked
        test_claimed.add(str(picked))

    if norm_script != "Latn":
        indic_cands = _INDIC_FONT_CANDIDATES.get(norm_script, {}).get("test", ())
        picked_indic = _pick_existing_font(indic_cands, exclude=test_claimed)
        if picked_indic is None:
            raise FileNotFoundError(
                f"no disjoint on-disk pinned Indic font found for script={norm_script!r} (test); "
                f"checked {indic_cands}"
            )
        test_roles["indic"] = picked_indic
        test_claimed.add(str(picked_indic))

    return test_roles


def resolve_pinned_font_paths(
    script: str,
    bucket: str,
    *,
    font_paths: Sequence[str | Path] = (),
) -> tuple[str, ...]:
    """Return deterministic, on-disk pinned font paths strictly disjoint across split buckets."""
    roles = _resolve_pinned_font_roles(script, bucket, font_paths=font_paths)
    ordered: list[str] = []
    for role in ("indic", "sans", "serif", "mono"):
        p = roles.get(role)
        if p is not None:
            s = str(p)
            if s not in ordered:
                ordered.append(s)
    return tuple(ordered)


def _extract_standalone_sfnt(raw_bytes: bytes, face_index: int = 0) -> tuple[bytes, str, str]:
    """Return ``(font_bytes, mime_type, css_format)``, unpacking face 0 when given a ``.ttc``."""
    if raw_bytes[:4] == b"ttcf":
        num_fonts = struct.unpack_from(">I", raw_bytes, 8)[0]
        idx = min(max(0, int(face_index)), max(0, num_fonts - 1))
        sfnt_off = struct.unpack_from(">I", raw_bytes, 12 + idx * 4)[0]
        sfnt_ver, num_tables, search_range, entry_sel, range_shift = struct.unpack_from(
            ">IHHHH", raw_bytes, sfnt_off
        )
        tables: list[tuple[bytes, int, bytes]] = []
        for i in range(num_tables):
            rec_off = sfnt_off + 12 + i * 16
            tag, checksum, offset, length = struct.unpack_from(">4sIII", raw_bytes, rec_off)
            tables.append((tag, checksum, raw_bytes[offset : offset + length]))
        header_size = 12 + num_tables * 16
        out = bytearray(
            struct.pack(">IHHHH", sfnt_ver, num_tables, search_range, entry_sel, range_shift)
        )
        cur_off = header_size
        body = bytearray()
        for tag, checksum, tdata in tables:
            out.extend(struct.pack(">4sIII", tag, checksum, cur_off, len(tdata)))
            body.extend(tdata)
            pad = (-len(tdata)) % 4
            if pad:
                body.extend(b"\x00" * pad)
            cur_off += len(tdata) + pad
        out.extend(body)
        sfnt_bytes = bytes(out)
    else:
        sfnt_bytes = raw_bytes

    if sfnt_bytes[:4] == b"OTTO":
        return sfnt_bytes, "font/otf", "opentype"
    return sfnt_bytes, "font/ttf", "truetype"


@lru_cache(maxsize=64)
def _font_data_uri_and_format(resolved_path: str) -> tuple[str, str]:
    """Read and base64-encode a pinned font once per process for offline ``about:blank`` rendering."""
    raw = Path(resolved_path).read_bytes()
    sfnt_bytes, mime, fmt = _extract_standalone_sfnt(raw, face_index=0)
    encoded = base64.b64encode(sfnt_bytes).decode("ascii")
    return f"data:{mime};base64,{encoded}", fmt


def _pinned_font_css(
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
    used_roles: Sequence[str],
) -> tuple[str, tuple[str, ...]]:
    """Emit explicit ``@font-face`` rules pinned to on-disk ``file://`` URLs (zero ``local()``).

    Each declaration lists ``url('file:///abs/path')`` first and a base64 ``data:`` mirror of the
    exact same on-disk bytes second so isolated ``Page.setDocumentContent`` (``about:blank``)
    Chromium sessions load the exact pinned font face without ever falling back to system fonts.
    """
    norm_bucket = _normalize_bucket(bucket)
    css_names = _FONT_ROLE_CSS_NAMES[norm_bucket]
    rules: list[str] = []
    pinned_paths: list[str] = []
    for role in used_roles:
        path = role_paths[role]
        resolved = str(path.resolve())
        if resolved not in pinned_paths:
            pinned_paths.append(resolved)
        file_uri = path.resolve().as_uri()
        data_uri, fmt = _font_data_uri_and_format(resolved)
        family_name = css_names[role]
        rules.append(
            "@font-face {\n"
            f"  font-family: '{family_name}';\n"
            f"  src: url('{file_uri}') format('{fmt}'),\n"
            f"       url('{data_uri}') format('{fmt}');\n"
            "  font-display: block;\n"
            "}\n"
        )
    return "\n".join(rules), tuple(pinned_paths)


def select_template_variant(family: str, split: str, rng: random.Random) -> str:
    """Select a deterministic template variant strictly disjoint between train/val and test."""
    if family not in TEMPLATE_VARIANTS_BY_FAMILY:
        raise ValueError(f"unknown document family {family!r}; expected one of {DOCUMENT_FAMILIES}")
    bucket = _normalize_bucket(split)
    return rng.choice(TEMPLATE_VARIANTS_BY_FAMILY[family][bucket])


def _esc(value: Any) -> str:
    return html_lib.escape(str(value), quote=True)


def _base_reset_css() -> str:
    return """
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: #ffffff;
  color: #111827;
  -webkit-font-smoothing: antialiased;
}
"""


_NON_DOCUMENT_DECISION_KEYS: frozenset[str] = frozenset(
    {
        "flag_reason",
        "approved_amount",
        "gstin_valid",
        "decision",
        "verdict",
        "is_fraud",
        "is_duplicate",
        "is_valid",
        "has_handwritten_override",
        "ground_truth",
        "compliance",
        "audit",
        "fraud",
        "discrepancy",
        "rejection",
        "approval",
        "evaluation",
        "risk_score",
        "risk_level",
        "risk_tier",
        "disposition",
        "outcome",
        "escalation",
        "escalate",
        "action",
        "recommended_action",
        "next_action",
        "flag",
        "flags",
        "reason",
        "reasons",
        "status",
        "result",
        "valid",
        "validity",
        "label",
        "classification",
        "score",
    }
)

_NON_DOCUMENT_DECISION_PREFIXES: tuple[str, ...] = (
    "is_",
    "has_",
    "should_",
    "expected_",
    "oracle_",
    "answer_",
    "routing_",
    "erp_",
    "audit_",
    "compliance_",
    "fraud_",
    "discrepancy_",
    "rejection_",
    "approval_",
    "ground_truth",
    "eval_",
    "evaluation_",
    "verdict_",
    "decision_",
    "validation_",
    "risk_",
    "flag_",
)

_NON_DOCUMENT_DECISION_SUFFIXES: tuple[str, ...] = (
    "_reason",
    "_decision",
    "_verdict",
    "_valid",
    "_validity",
    "_result",
    "_score",
    "_action",
    "_outcome",
    "_disposition",
)

_ALLOWED_DOCUMENT_STATUS_KEYS: frozenset[str] = frozenset(
    {
        "payment_status",
        "gst_status",
        "approval_date",
    }
)

_TEMPLATE_CONTROL_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "n_items",
        "line_count",
        "inter_state",
        "vendor_state_code",
        "supplier_state_code",
        "buyer_state_code",
        "state_codes",
        "page_count",
        "reverse_charge_bool",
        "panels",
        "panel_types",
        "panel",
        "lab_panels",
        "brief",
    }
)

_GST_OVERRIDE_SIGNAL_KEYS: frozenset[str] = frozenset(
    {
        "vendor_gstin",
        "buyer_gstin",
        "customer_gstin",
        "gstin",
        "cgst",
        "cgst_amount",
        "cgst_total",
        "sgst",
        "sgst_amount",
        "sgst_total",
        "igst",
        "igst_amount",
        "igst_total",
        "irn",
        "eway_bill",
        "eway_bill_number",
        "place_of_supply",
        "inter_state",
        "vendor_state_code",
        "supplier_state_code",
        "buyer_state_code",
        "state_codes",
        "reverse_charge",
        "reverse_charge_bool",
    }
)


def _is_scalar_override_value(val: Any) -> bool:
    """Return True iff ``val`` is a scalar primitive (never dict/list/tuple/set/object)."""
    return isinstance(val, (str, int, float, bool, Decimal))


def is_non_document_decision_key(key: str) -> bool:
    """Return True if ``key`` is an answer-key / ERP / oracle / decision key that must NEVER be printed."""
    norm = str(key or "").strip().lower()
    if not norm:
        return True
    if norm in _ALLOWED_DOCUMENT_STATUS_KEYS:
        return False
    if norm.startswith("analyte_") and norm.endswith("_flag"):
        return False
    if norm in _NON_DOCUMENT_DECISION_KEYS:
        return True
    if any(norm.startswith(prefix) for prefix in _NON_DOCUMENT_DECISION_PREFIXES):
        return True
    if any(norm.endswith(suffix) for suffix in _NON_DOCUMENT_DECISION_SUFFIXES):
        return True
    if norm.endswith("_status"):
        return True
    if norm.endswith("_flag"):
        return True
    return False


def _render_custom_fields_table(custom_fields: Sequence[CustomFieldEntry]) -> str:
    safe_fields = [
        cf
        for cf in custom_fields
        if not is_non_document_decision_key(cf.key)
        and _is_scalar_override_value(cf.value)
        and str(cf.value).strip() != ""
    ]
    if not safe_fields:
        return ""
    rows_html = "".join(
        "<tr>"
        f'<th class="cf-lbl">{_esc(cf.label)}</th>'
        f'<td class="cf-val" data-gt="{_esc(cf.key)}" data-gt-role="field" '
        f'data-gt-type="{_esc(cf.field_type)}">{_esc(cf.value)}</td>'
        "</tr>"
        for cf in safe_fields
    )
    return (
        '<section class="cf-section">'
        '<div class="cf-heading" data-gt="blk_custom_heading" data-gt-role="caption" data-gt-type="string">'
        "Additional Reference Fields"
        "</div>"
        '<table class="cf-table" data-gt="blk_custom_fields" data-gt-role="table" data-gt-type="string">'
        f"<tbody>{rows_html}</tbody></table>"
        "</section>"
    )


def _inline_brand_svg(accent: str, label: str) -> str:
    return (
        '<div class="brand-logo" data-gt="blk_logo" data-gt-role="image" data-gt-type="string">'
        f'<svg width="44" height="44" viewBox="0 0 44 44" xmlns="http://www.w3.org/2000/svg" aria-label="{_esc(label)}">'
        f'<rect x="2" y="2" width="40" height="40" rx="8" fill="{accent}"/>'
        '<path d="M12 28 L22 12 L32 28 Z" fill="#ffffff" opacity="0.92"/>'
        '<circle cx="22" cy="26" r="4" fill="#111827" opacity="0.35"/>'
        "</svg>"
        "</div>"
    )


def _wrap_html(
    *,
    title: str,
    css: str,
    body_html: str,
    head_extra: str = "",
    body_tail: str = "",
    lang: str = "en",
) -> str:
    return (
        f'<!doctype html><html lang="{_esc(lang)}"><head><meta charset="utf-8">'
        f"<title>{_esc(title)}</title>"
        f"{head_extra}"
        f"<style>{_base_reset_css()}{css}</style>"
        f"</head><body>{body_html}{body_tail}</body></html>"
    )


# ---------------------------------------------------------------------------
# 1. Invoice template (train/val vs held-out test variants)
# ---------------------------------------------------------------------------


def _build_invoice_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...]]:
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    is_test = bucket == "test"
    if variant == "invoice_classic_grid":
        accent, bg_band, body_role = "#1d4ed8", "#eff6ff", "sans"
    elif variant == "invoice_modern_band":
        accent, bg_band, body_role = "#0f766e", "#f0fdfa", "sans"
    elif variant == "invoice_test_ledger_serif":
        accent, bg_band, body_role = "#7c2d12", "#fff7ed", "serif"
    else:  # invoice_test_sidebar_slate
        accent, bg_band, body_role = "#334155", "#f1f5f9", "serif"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role, "mono")
    )
    font_stack = f"'{css_names[body_role]}'"
    mono_stack = f"'{css_names['mono']}'"

    vendor = data["vendor"]
    buyer = data["buyer"]
    lines_html = "".join(
        "<tr>"
        f'<td class="sku">{_esc(ln["sku"])}</td>'
        f'<td>{_esc(ln["description"])}</td>'
        f'<td class="num" data-gt="line_{ln["index"]}_qty" data-gt-role="field" data-gt-type="int">{ln["qty"]}</td>'
        f'<td class="num" data-gt="line_{ln["index"]}_unit_price" data-gt-role="field" data-gt-type="currency">{_esc(ln["unit_price_str"])}</td>'
        f'<td class="num" data-gt="line_{ln["index"]}_total" data-gt-role="field" data-gt-type="currency">{_esc(ln["line_total_str"])}</td>'
        "</tr>"
        for ln in data["lines"]
    )

    css = font_css + f"""
body {{ font-family: {font_stack}; padding: 26px 32px; font-size: 13px; line-height: 1.4; }}
.page {{ width: 100%; border: {"2px solid " + accent if is_test else "1px solid #cbd5e1"}; padding: 22px 24px; background: #ffffff; }}
.header {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2px solid {accent}; padding-bottom: 14px; margin-bottom: 16px; {"flex-direction: row-reverse;" if variant == "invoice_test_sidebar_slate" else ""} }}
.brand-row {{ display: flex; align-items: center; gap: 12px; }}
.doc-title {{ font-size: 24px; font-weight: 700; color: {accent}; letter-spacing: 0.04em; margin: 0 0 4px 0; }}
.vendor-block {{ font-size: 12px; color: #374151; }}
.meta-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }}
.card {{ background: {bg_band}; border: 1px solid #d1d5db; padding: 10px 12px; border-radius: {"0px" if is_test else "6px"}; }}
.card-lbl {{ font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: {accent}; font-weight: 700; margin-bottom: 4px; }}
.meta-row {{ display: flex; justify-content: space-between; gap: 8px; padding: 2px 0; }}
table.items {{ width: 100%; border-collapse: collapse; margin: 10px 0 14px 0; }}
table.items th {{ background: {accent}; color: #ffffff; text-align: left; padding: 7px 8px; font-size: 12px; }}
table.items td {{ border-bottom: 1px solid #e5e7eb; padding: 7px 8px; }}
table.items td.num, table.items th.num {{ text-align: right; white-space: nowrap; }}
table.items td.sku {{ font-family: {mono_stack}; font-size: 12px; white-space: nowrap; }}
.totals-wrap {{ display: flex; justify-content: {"flex-start" if variant == "invoice_test_ledger_serif" else "flex-end"}; }}
table.totals {{ width: 300px; border-collapse: collapse; }}
table.totals td {{ padding: 5px 8px; border-bottom: 1px solid #e5e7eb; }}
table.totals td.val {{ text-align: right; font-weight: 600; white-space: nowrap; }}
table.totals tr.grand td {{ background: {bg_band}; color: {accent}; font-weight: 700; font-size: 14px; border-top: 2px solid {accent}; }}
.footer-note {{ margin-top: 14px; font-size: 11px; color: #4b5563; border-top: 1px dashed #cbd5e1; padding-top: 8px; }}
.cf-section {{ margin-top: 12px; }}
.cf-heading {{ font-size: 11px; font-weight: 700; color: {accent}; text-transform: uppercase; margin-bottom: 4px; }}
table.cf-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
table.cf-table th, table.cf-table td {{ border: 1px solid #d1d5db; padding: 4px 8px; text-align: left; }}
table.cf-table th {{ width: 38%; background: {bg_band}; }}
"""
    is_gst_rcm = bool(
        data.get("is_gst")
        and str(data.get("reverse_charge", "")).strip().lower() in ("yes", "true", "1")
    )
    rcm_meta_row = (
        '<div class="meta-row"><span>Reverse Charge:</span>'
        '<span data-gt="reverse_charge" data-gt-role="field" data-gt-type="bool">Yes</span></div>'
        if is_gst_rcm
        else ""
    )
    tax_row_lbl = (
        f'Tax (RCM — Payable by Recipient, {_esc(data["tax_rate_str"])})'
        if is_gst_rcm
        else f'Tax ({_esc(data["tax_rate_str"])})'
    )
    grand_row_lbl = "Total Payable (Excl. RCM Tax)" if is_gst_rcm else "Total Due"
    body_html = (
        '<div class="page">'
        '<div class="header">'
        '<div class="brand-row">'
        f'{_inline_brand_svg(accent, vendor["name"])}'
        '<div class="vendor-block" data-gt="blk_vendor" data-gt-role="text" data-gt-type="string">'
        f'<div><strong data-gt="vendor_name" data-gt-role="field" data-gt-type="string">{_esc(vendor["name"])}</strong></div>'
        f'<div>{_esc(vendor["street"])}, {_esc(vendor["city_zip"])}</div>'
        f'<div>Tax ID: <span data-gt="vendor_tax_id" data-gt-role="field" data-gt-type="string">{_esc(vendor["tax_id"])}</span></div>'
        "</div>"
        "</div>"
        '<div data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        '<div class="doc-title">COMMERCIAL INVOICE</div>'
        f'<div>Currency: <span data-gt="currency_code" data-gt-role="field" data-gt-type="string">{_esc(data["currency_code"])}</span></div>'
        "</div>"
        "</div>"
        '<div class="meta-grid">'
        '<div class="card" data-gt="blk_buyer" data-gt-role="text" data-gt-type="string">'
        '<div class="card-lbl">Bill To</div>'
        f'<div><strong data-gt="buyer_name" data-gt-role="field" data-gt-type="string">{_esc(buyer["name"])}</strong></div>'
        f'<div>{_esc(buyer["street"])}</div>'
        f'<div>{_esc(buyer["city_zip"])}</div>'
        "</div>"
        '<div class="card" data-gt="blk_invoice_meta" data-gt-role="text" data-gt-type="string">'
        '<div class="card-lbl">Invoice Details</div>'
        f'<div class="meta-row"><span>Invoice Number:</span><strong data-gt="invoice_number" data-gt-role="field" data-gt-type="string">{_esc(data["invoice_number"])}</strong></div>'
        f'<div class="meta-row"><span>PO Number:</span><span data-gt="po_number" data-gt-role="field" data-gt-type="string">{_esc(data["po_number"])}</span></div>'
        f'<div class="meta-row"><span>Issue Date:</span><span data-gt="issue_date" data-gt-role="field" data-gt-type="date">{_esc(data["issue_date"])}</span></div>'
        f'<div class="meta-row"><span>Due Date:</span><span data-gt="due_date" data-gt-role="field" data-gt-type="date">{_esc(data["due_date"])}</span></div>'
        f"{rcm_meta_row}"
        "</div>"
        "</div>"
        '<table class="items" data-gt="blk_line_items" data-gt-role="table" data-gt-type="string">'
        '<thead><tr><th>SKU</th><th>Description</th><th class="num">Qty</th><th class="num">Unit Price</th><th class="num">Line Total</th></tr></thead>'
        f"<tbody>{lines_html}</tbody>"
        "</table>"
        '<div class="totals-wrap">'
        '<table class="totals" data-gt="blk_totals" data-gt-role="table" data-gt-type="string">'
        "<tbody>"
        f'<tr><td>Subtotal</td><td class="val" data-gt="subtotal" data-gt-role="field" data-gt-type="currency">{_esc(data["subtotal_str"])}</td></tr>'
        f'<tr><td>{tax_row_lbl}</td><td class="val" data-gt="tax_amount" data-gt-role="field" data-gt-type="currency">{_esc(data["tax_amount_str"])}</td></tr>'
        f'<tr class="grand"><td>{grand_row_lbl}</td><td class="val" data-gt="grand_total" data-gt-role="field" data-gt-type="currency">{_esc(data["grand_total_str"])}</td></tr>'
        "</tbody></table>"
        "</div>"
        f'{_render_custom_fields_table(data["custom_fields"])}'
        '<div class="footer-note" data-gt="blk_footer" data-gt-role="caption" data-gt-type="string">'
        f'Payment Terms: {_esc(data["payment_terms"])}. Remit payment referencing {_esc(data["invoice_number"])} to {_esc(vendor["email"])}.'
        "</div>"
        "</div>"
    )
    return (
        _wrap_html(title=f"Invoice {data['invoice_number']}", css=css, body_html=body_html),
        860,
        1120,
        pinned_paths,
    )


# ---------------------------------------------------------------------------
# 2. Thermal Receipt template (58mm / 80mm style)
# ---------------------------------------------------------------------------


def _build_receipt_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...]]:
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    if variant == "receipt_thermal_80mm":
        paper_w, paper_bg, border_style = "420px", "#fefefe", "1px dashed #9ca3af"
    elif variant == "receipt_thermal_58mm":
        paper_w, paper_bg, border_style = "340px", "#fdfcf7", "1px dashed #6b7280"
    elif variant == "receipt_test_compact_boxed":
        paper_w, paper_bg, border_style = "390px", "#f8fafc", "2px solid #334155"
    else:  # receipt_test_vintage_mono
        paper_w, paper_bg, border_style = "360px", "#fbf8ee", "2px double #44403c"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=("mono",)
    )
    mono_stack = f"'{css_names['mono']}'"

    merchant = data["merchant"]
    rows_html = "".join(
        "<tr>"
        f'<td class="item-name">{_esc(ln["name"])}</td>'
        f'<td class="qty" data-gt="item_{ln["index"]}_qty" data-gt-role="field" data-gt-type="int">{ln["qty"]}</td>'
        f'<td class="amt" data-gt="item_{ln["index"]}_total" data-gt-role="field" data-gt-type="currency">{_esc(ln["line_total_str"])}</td>'
        "</tr>"
        for ln in data["lines"]
    )

    css = font_css + f"""
body {{ font-family: {mono_stack}; background: #eef2f6; padding: 24px 16px; display: flex; justify-content: center; align-items: flex-start; font-size: 12px; line-height: 1.4; }}
.receipt {{ width: {paper_w}; background: {paper_bg}; border: {border_style}; padding: 18px 16px; color: #111827; }}
.center {{ text-align: center; }}
.store-name {{ font-size: 16px; font-weight: 700; letter-spacing: 0.05em; }}
.divider {{ border-top: 1px dashed #374151; margin: 10px 0; }}
.meta {{ font-size: 11px; }}
.meta-line {{ display: flex; justify-content: space-between; padding: 1px 0; }}
table.r-items {{ width: 100%; border-collapse: collapse; margin: 6px 0; }}
table.r-items th {{ border-bottom: 1px dashed #374151; text-align: left; padding: 3px 2px; font-size: 11px; }}
table.r-items td {{ padding: 4px 2px; vertical-align: top; }}
table.r-items th.qty, table.r-items td.qty {{ text-align: center; width: 32px; }}
table.r-items th.amt, table.r-items td.amt {{ text-align: right; white-space: nowrap; }}
table.r-totals {{ width: 100%; border-collapse: collapse; margin-top: 4px; }}
table.r-totals td {{ padding: 3px 2px; }}
table.r-totals td.val {{ text-align: right; white-space: nowrap; }}
table.r-totals tr.total-row td {{ font-weight: 700; font-size: 14px; border-top: 1px solid #111827; border-bottom: 1px solid #111827; padding: 5px 2px; }}
.thanks {{ text-align: center; font-size: 11px; margin-top: 10px; color: #374151; }}
.cf-section {{ margin-top: 10px; }}
.cf-heading {{ font-size: 10px; font-weight: 700; text-transform: uppercase; margin-bottom: 3px; }}
table.cf-table {{ width: 100%; border-collapse: collapse; font-size: 11px; }}
table.cf-table th, table.cf-table td {{ border: 1px dashed #6b7280; padding: 3px 4px; text-align: left; }}
"""
    body_html = (
        '<div class="receipt">'
        '<div class="center" data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        f'<div class="store-name" data-gt="merchant_name" data-gt-role="field" data-gt-type="string">{_esc(merchant["name"])}</div>'
        f'<div>{_esc(merchant["branch"])}</div>'
        f'<div>{_esc(merchant["address"])}</div>'
        f'<div>TEL: {_esc(merchant["phone"])}</div>'
        "</div>"
        '<div class="divider"></div>'
        '<div class="meta" data-gt="blk_meta" data-gt-role="text" data-gt-type="string">'
        f'<div class="meta-line"><span>RECEIPT:</span><span data-gt="receipt_no" data-gt-role="field" data-gt-type="string">{_esc(data["receipt_no"])}</span></div>'
        f'<div class="meta-line"><span>DATE:</span><span data-gt="tx_date" data-gt-role="field" data-gt-type="date">{_esc(data["tx_date"])}</span></div>'
        f'<div class="meta-line"><span>TIME / CLERK:</span><span>{_esc(data["tx_time"])} / {_esc(data["cashier"])}</span></div>'
        "</div>"
        '<div class="divider"></div>'
        '<table class="r-items" data-gt="blk_items" data-gt-role="table" data-gt-type="string">'
        '<thead><tr><th>ITEM</th><th class="qty">QTY</th><th class="amt">AMT</th></tr></thead>'
        f"<tbody>{rows_html}</tbody>"
        "</table>"
        '<div class="divider"></div>'
        '<table class="r-totals" data-gt="blk_totals" data-gt-role="table" data-gt-type="string">'
        "<tbody>"
        f'<tr><td>SUBTOTAL</td><td class="val" data-gt="subtotal" data-gt-role="field" data-gt-type="currency">{_esc(data["subtotal_str"])}</td></tr>'
        f'<tr><td>SALES TAX</td><td class="val" data-gt="tax_amount" data-gt-role="field" data-gt-type="currency">{_esc(data["tax_amount_str"])}</td></tr>'
        f'<tr class="total-row"><td>TOTAL</td><td class="val" data-gt="total" data-gt-role="field" data-gt-type="currency">{_esc(data["total_str"])}</td></tr>'
        f'<tr><td>TENDERED</td><td class="val" data-gt="tendered" data-gt-role="field" data-gt-type="currency">{_esc(data["tendered_str"])}</td></tr>'
        f'<tr><td>CHANGE</td><td class="val" data-gt="change_due" data-gt-role="field" data-gt-type="currency">{_esc(data["change_due_str"])}</td></tr>'
        "</tbody></table>"
        f'{_render_custom_fields_table(data["custom_fields"])}'
        '<div class="thanks" data-gt="blk_footer" data-gt-role="caption" data-gt-type="string">'
        f'PAID BY: <span data-gt="payment_method" data-gt-role="field" data-gt-type="string">{_esc(data["payment_method"])}</span> — THANK YOU!'
        "</div>"
        "</div>"
    )
    return (
        _wrap_html(title=f"Receipt {data['receipt_no']}", css=css, body_html=body_html),
        560,
        960,
        pinned_paths,
    )


# ---------------------------------------------------------------------------
# 3. Multi-column financial / inventory table template
# ---------------------------------------------------------------------------


def _build_table_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...]]:
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    if variant == "table_corporate_striped":
        header_bg, header_fg, stripe_bg, body_role = "#1e3a8a", "#ffffff", "#f8fafc", "sans"
    elif variant == "table_audit_grid":
        header_bg, header_fg, stripe_bg, body_role = "#065f46", "#ffffff", "#ecfdf5", "sans"
    elif variant == "table_test_executive_dark":
        header_bg, header_fg, stripe_bg, body_role = "#111827", "#f9fafb", "#f3f4f6", "serif"
    else:  # table_test_minimal_rules
        header_bg, header_fg, stripe_bg, body_role = "#f5f5f4", "#1c1917", "#ffffff", "serif"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role,)
    )
    font_stack = f"'{css_names[body_role]}'"

    metric_headers = "".join(f'<th class="num">{_esc(col)}</th>' for col in data["metric_cols"])
    rows_html = ""
    for row in data["rows"]:
        cells = "".join(
            f'<td class="num" data-gt="r{row["index"]}_c{c_idx}" data-gt-role="field" data-gt-type="currency">{_esc(val_str)}</td>'
            for c_idx, val_str in enumerate(row["value_strs"])
        )
        rows_html += (
            "<tr>"
            f'<td class="lbl">{_esc(row["label"])}</td>'
            f"{cells}"
            f'<td class="num row-tot" data-gt="r{row["index"]}_total" data-gt-role="field" data-gt-type="currency">{_esc(row["row_total_str"])}</td>'
            "</tr>"
        )

    col_tot_cells = "".join(
        f'<td class="num" data-gt="col_{c_idx}_total" data-gt-role="field" data-gt-type="currency">{_esc(tot_str)}</td>'
        for c_idx, tot_str in enumerate(data["col_total_strs"])
    )

    css = font_css + f"""
body {{ font-family: {font_stack}; padding: 30px 34px; font-size: 13px; line-height: 1.45; }}
.sheet {{ border: 1px solid #cbd5e1; padding: 24px 26px; background: #ffffff; }}
.title-bar {{ border-bottom: 2px solid #111827; padding-bottom: 10px; margin-bottom: 14px; display: flex; justify-content: space-between; align-items: baseline; }}
.title-bar h1 {{ font-size: 20px; margin: 0 0 4px 0; }}
.subtitle {{ font-size: 12px; color: #4b5563; }}
.meta-right {{ text-align: right; font-size: 12px; color: #374151; }}
table.data-tbl {{ width: 100%; border-collapse: collapse; margin: 14px 0; }}
table.data-tbl th {{ background: {header_bg}; color: {header_fg}; padding: 9px 10px; text-align: left; border: 1px solid #cbd5e1; font-size: 12px; }}
table.data-tbl td {{ padding: 8px 10px; border: 1px solid #d1d5db; }}
table.data-tbl tbody tr:nth-child(even) {{ background: {stripe_bg}; }}
table.data-tbl th.num, table.data-tbl td.num {{ text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }}
table.data-tbl td.row-tot {{ font-weight: 700; }}
table.data-tbl tfoot td {{ font-weight: 700; background: #e5e7eb; border-top: 2px solid #111827; }}
.caption {{ font-size: 11px; color: #4b5563; margin-top: 10px; }}
.cf-section {{ margin-top: 14px; }}
.cf-heading {{ font-size: 11px; font-weight: 700; text-transform: uppercase; margin-bottom: 4px; }}
table.cf-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
table.cf-table th, table.cf-table td {{ border: 1px solid #d1d5db; padding: 5px 8px; text-align: left; }}
"""
    body_html = (
        '<div class="sheet">'
        '<div class="title-bar">'
        '<div data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        f'<h1>{_esc(data["title"])}</h1>'
        f'<div class="subtitle">{_esc(data["subtitle"])}</div>'
        "</div>"
        '<div class="meta-right" data-gt="blk_meta" data-gt-role="text" data-gt-type="string">'
        f'<div>Report ID: <strong data-gt="report_id" data-gt-role="field" data-gt-type="string">{_esc(data["report_id"])}</strong></div>'
        f'<div>As Of: <span data-gt="report_date" data-gt-role="field" data-gt-type="date">{_esc(data["report_date"])}</span></div>'
        "</div>"
        "</div>"
        '<table class="data-tbl" data-gt="blk_table" data-gt-role="table" data-gt-type="string">'
        f'<thead><tr><th>{_esc(data["unit_col"])}</th>{metric_headers}<th class="num">Row Total</th></tr></thead>'
        f"<tbody>{rows_html}</tbody>"
        "<tfoot><tr>"
        f'<td>Grand Total</td>{col_tot_cells}'
        f'<td class="num" data-gt="grand_total" data-gt-role="field" data-gt-type="currency">{_esc(data["grand_total_str"])}</td>'
        "</tr></tfoot>"
        "</table>"
        f'{_render_custom_fields_table(data["custom_fields"])}'
        '<div class="caption" data-gt="blk_caption" data-gt-role="caption" data-gt-type="string">'
        f'Table 1: Verified financial summary for {_esc(data["report_id"])}. All row and column totals reconcile exactly.'
        "</div>"
        "</div>"
    )
    return (
        _wrap_html(title=data["title"], css=css, body_html=body_html),
        880,
        1080,
        pinned_paths,
    )


# ---------------------------------------------------------------------------
# 4. KYC / Intake Form template (CSS-drawn checkboxes & pinned typography)
# ---------------------------------------------------------------------------


def _checkbox_html(checked: bool, *, gt_key: str) -> str:
    state_cls = "cb-checked" if checked else "cb-unchecked"
    val_text = "Yes" if checked else "No"
    return (
        f'<span class="cb-box {state_cls}" aria-hidden="true"></span> '
        f'<span class="cb-val" data-gt="{_esc(gt_key)}" data-gt-role="field" data-gt-type="bool">{val_text}</span>'
    )


def _build_kyc_form_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...]]:
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    is_test = bucket == "test"
    if variant == "kyc_form_boxed_classic":
        accent, bg_tint, body_role, val_role = "#1e40af", "#f8fafc", "sans", "serif"
    elif variant == "kyc_form_two_column":
        accent, bg_tint, body_role, val_role = "#047857", "#f0fdf4", "sans", "serif"
    elif variant == "kyc_form_test_serif_dossier":
        accent, bg_tint, body_role, val_role = "#7e22ce", "#faf5ff", "serif", "sans"
    else:  # kyc_form_test_shaded_cards
        accent, bg_tint, body_role, val_role = "#9a3412", "#fff7ed", "serif", "sans"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role, val_role)
    )
    font_stack = f"'{css_names[body_role]}'"
    val_stack = f"'{css_names[val_role]}'"

    css = font_css + f"""
body {{ font-family: {font_stack}; padding: 24px 30px; font-size: 13px; line-height: 1.45; }}
.form-wrap {{ border: 2px solid {accent}; padding: 20px 24px; background: #ffffff; }}
.form-hdr {{ display: flex; justify-content: space-between; align-items: center; background: {accent if not is_test else bg_tint}; color: {"#ffffff" if not is_test else accent}; padding: 12px 16px; margin-bottom: 16px; border-bottom: 2px solid {accent}; }}
.form-hdr h1 {{ font-size: 18px; margin: 0; }}
.sec-title {{ font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: {accent}; border-bottom: 1px solid #cbd5e1; padding-bottom: 3px; margin: 12px 0 8px 0; }}
.grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px 18px; }}
.field-box {{ background: {bg_tint}; border: 1px solid #cbd5e1; padding: 7px 10px; }}
.field-lbl {{ font-size: 11px; color: #4b5563; display: block; margin-bottom: 2px; }}
.field-val {{ font-family: {val_stack}; font-style: italic; font-size: 14px; color: #0f172a; font-weight: 600; }}
.checks-table {{ width: 100%; border-collapse: collapse; margin-top: 8px; }}
.checks-table td {{ border: 1px solid #cbd5e1; padding: 7px 10px; }}
.cb-box {{ display: inline-block; width: 12px; height: 12px; border: 2px solid {accent}; vertical-align: middle; margin-right: 4px; position: relative; }}
.cb-box.cb-checked {{ background: {accent}; }}
.cb-box.cb-checked::after {{ content: ""; position: absolute; left: 2px; top: 0px; width: 4px; height: 7px; border: solid #ffffff; border-width: 0 2px 2px 0; transform: rotate(45deg); }}
.cb-val {{ font-weight: 700; }}
.decl-box {{ margin-top: 12px; padding: 10px 12px; border: 1px dashed #64748b; background: #f8fafc; font-size: 12px; }}
.cf-section {{ margin-top: 12px; }}
.cf-heading {{ font-size: 11px; font-weight: 700; color: {accent}; text-transform: uppercase; margin-bottom: 4px; }}
table.cf-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
table.cf-table th, table.cf-table td {{ border: 1px solid #cbd5e1; padding: 4px 8px; text-align: left; }}
"""
    body_html = (
        '<div class="form-wrap">'
        '<div class="form-hdr" data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        "<div><h1>CUSTOMER IDENTITY &amp; KYC INTAKE FORM</h1></div>"
        f'<div>App ID: <strong data-gt="application_id" data-gt-role="field" data-gt-type="string">{_esc(data["application_id"])}</strong></div>'
        "</div>"
        '<div data-gt="blk_identity" data-gt-role="text" data-gt-type="string">'
        '<div class="sec-title">Section 1: Applicant Particulars</div>'
        '<div class="grid-2">'
        f'<div class="field-box"><span class="field-lbl">Full Legal Name</span><span class="field-val" data-gt="full_name" data-gt-role="field" data-gt-type="string">{_esc(data["full_name"])}</span></div>'
        f'<div class="field-box"><span class="field-lbl">Date of Birth</span><span class="field-val" data-gt="date_of_birth" data-gt-role="field" data-gt-type="date">{_esc(data["date_of_birth"])}</span></div>'
        f'<div class="field-box"><span class="field-lbl">Government ID Number</span><span class="field-val" data-gt="id_number" data-gt-role="field" data-gt-type="string">{_esc(data["id_number"])}</span></div>'
        f'<div class="field-box"><span class="field-lbl">Nationality</span><span class="field-val" data-gt="nationality" data-gt-role="field" data-gt-type="string">{_esc(data["nationality"])}</span></div>'
        f'<div class="field-box"><span class="field-lbl">Primary Email</span><span class="field-val" data-gt="email" data-gt-role="field" data-gt-type="string">{_esc(data["email"])}</span></div>'
        f'<div class="field-box"><span class="field-lbl">Contact Phone</span><span class="field-val" data-gt="phone" data-gt-role="field" data-gt-type="string">{_esc(data["phone"])}</span></div>'
        f'<div class="field-box"><span class="field-lbl">Declared Annual Income</span><span class="field-val" data-gt="annual_income" data-gt-role="field" data-gt-type="currency">{_esc(data["annual_income_str"])}</span></div>'
        f'<div class="field-box"><span class="field-lbl">Compliance Risk Score</span><span class="field-val" data-gt="risk_score" data-gt-role="field" data-gt-type="int">{data["risk_score"]}</span></div>'
        "</div>"
        "</div>"
        '<table class="checks-table" data-gt="blk_declarations" data-gt-role="table" data-gt-type="string">'
        "<tbody>"
        f'<tr><td>Politically Exposed Person (PEP)</td><td>{_checkbox_html(data["pep_status"], gt_key="pep_status")}</td></tr>'
        f'<tr><td>Domestic Tax Residency Confirmed</td><td>{_checkbox_html(data["tax_resident"], gt_key="tax_resident")}</td></tr>'
        f'<tr><td>Applicant Verification Consent Signed</td><td>{_checkbox_html(data["consent_signed"], gt_key="consent_signed")}</td></tr>'
        f'<tr><td>Account Tier &amp; Submission Date</td><td><span data-gt="account_tier" data-gt-role="field" data-gt-type="string">{_esc(data["account_tier"])}</span> (<span data-gt="submission_date" data-gt-role="field" data-gt-type="date">{_esc(data["submission_date"])}</span>)</td></tr>'
        "</tbody></table>"
        f'{_render_custom_fields_table(data["custom_fields"])}'
        '<div class="decl-box" data-gt="blk_caption" data-gt-role="caption" data-gt-type="string">'
        f'Residential Address: {_esc(data["address"])}. Occupation: {_esc(data["occupation"])}.'
        "</div>"
        "</div>"
    )
    return (
        _wrap_html(title=f"KYC Form {data['application_id']}", css=css, body_html=body_html),
        860,
        1120,
        pinned_paths,
    )


# ---------------------------------------------------------------------------
# 5. Multi-column printed article template (2- and 3-column)
# ---------------------------------------------------------------------------


def _build_article_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...]]:
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    if variant == "article_broadsheet_serif":
        accent, body_role, bg = "#111827", "serif", "#ffffff"
    elif variant == "article_journal_clean":
        accent, body_role, bg = "#1d4ed8", "sans", "#ffffff"
    elif variant == "article_test_magazine_accent":
        accent, body_role, bg = "#be123c", "sans", "#fffbfb"
    else:  # article_test_monograph_ruled
        accent, body_role, bg = "#1f2937", "serif", "#fafaf9"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role,)
    )
    font_stack = f"'{css_names[body_role]}'"

    cols = int(data["columns"])
    col_buckets: list[list[tuple[int, str]]] = [[] for _ in range(cols)]
    for idx, para in enumerate(data["paragraphs"]):
        col_buckets[idx % cols].append((idx, para))

    columns_html = ""
    for c_idx, items in enumerate(col_buckets):
        p_html = "".join(f"<p>{_esc(text)}</p>" for _, text in items)
        columns_html += (
            f'<div class="art-col" data-gt="blk_col_{c_idx}" data-gt-role="text" data-gt-type="string">'
            f"{p_html}</div>"
        )

    css = font_css + f"""
body {{ font-family: {font_stack}; background: {bg}; padding: 28px 34px; font-size: 12.5px; line-height: 1.5; color: #111827; }}
.masthead {{ border-top: 3px solid {accent}; border-bottom: 1px solid #9ca3af; padding: 8px 0; display: flex; justify-content: space-between; font-size: 11px; letter-spacing: 0.08em; text-transform: uppercase; color: {accent}; margin-bottom: 12px; }}
.headline-blk {{ margin-bottom: 14px; }}
.headline-blk h1 {{ font-size: 24px; line-height: 1.2; margin: 0 0 6px 0; color: #0f172a; }}
.byline {{ font-size: 12px; color: #4b5563; }}
.figure-card {{ border: 1px solid #d1d5db; background: #f8fafc; padding: 10px 14px; margin-bottom: 16px; display: flex; align-items: center; gap: 16px; }}
.fig-svg {{ flex: 0 0 auto; }}
.fig-cap {{ font-size: 11.5px; color: #374151; font-style: italic; }}
.cols-grid {{ display: grid; grid-template-columns: repeat({cols}, 1fr); gap: 18px; align-items: start; }}
.art-col {{ text-align: left; border-right: 1px solid #e5e7eb; padding-right: 12px; }}
.art-col:last-child {{ border-right: none; padding-right: 0; }}
.art-col p {{ margin: 0 0 10px 0; }}
.cf-section {{ margin-top: 14px; }}
.cf-heading {{ font-size: 11px; font-weight: 700; color: {accent}; text-transform: uppercase; margin-bottom: 4px; }}
table.cf-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
table.cf-table th, table.cf-table td {{ border: 1px solid #d1d5db; padding: 4px 8px; text-align: left; }}
"""
    chart_svg = (
        '<div class="fig-svg" data-gt="blk_figure" data-gt-role="image" data-gt-type="string">'
        '<svg width="180" height="72" viewBox="0 0 180 72" xmlns="http://www.w3.org/2000/svg">'
        '<rect x="1" y="1" width="178" height="70" fill="#ffffff" stroke="#cbd5e1"/>'
        f'<rect x="18" y="34" width="22" height="28" fill="{accent}" opacity="0.85"/>'
        f'<rect x="52" y="22" width="22" height="40" fill="{accent}" opacity="0.65"/>'
        f'<rect x="86" y="14" width="22" height="48" fill="{accent}" opacity="0.95"/>'
        f'<rect x="120" y="28" width="22" height="34" fill="{accent}" opacity="0.75"/>'
        '<line x1="10" y1="62" x2="168" y2="62" stroke="#334155" stroke-width="1.5"/>'
        "</svg></div>"
    )
    body_html = (
        '<div class="masthead" data-gt="blk_masthead" data-gt-role="caption" data-gt-type="string">'
        f'<span data-gt="section_name" data-gt-role="field" data-gt-type="string">{_esc(data["section"])}</span>'
        f'<span><span data-gt="issue_no" data-gt-role="field" data-gt-type="string">{_esc(data["issue_no"])}</span> · '
        f'<span data-gt="publish_date" data-gt-role="field" data-gt-type="date">{_esc(data["publish_date"])}</span></span>'
        "</div>"
        '<div class="headline-blk" data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        f'<h1 data-gt="headline" data-gt-role="field" data-gt-type="string">{_esc(data["headline"])}</h1>'
        f'<div class="byline" data-gt="byline" data-gt-role="field" data-gt-type="string">{_esc(data["byline"])}</div>'
        "</div>"
        '<div class="figure-card">'
        f"{chart_svg}"
        f'<div class="fig-cap" data-gt="blk_caption" data-gt-role="caption" data-gt-type="string">{_esc(data["caption"])}</div>'
        "</div>"
        f'<div class="cols-grid">{columns_html}</div>'
        f'{_render_custom_fields_table(data["custom_fields"])}'
    )
    return (
        _wrap_html(title=data["headline"], css=css, body_html=body_html),
        900,
        1120,
        pinned_paths,
    )


# ---------------------------------------------------------------------------
# 6. Bank Statement template (opening + credits - debits == closing)
# ---------------------------------------------------------------------------


def _build_bank_statement_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...]]:
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    if variant == "bank_stmt_standard_blue":
        accent, tint, body_role = "#1e3a8a", "#eff6ff", "sans"
    elif variant == "bank_stmt_compact_ledger":
        accent, tint, body_role = "#0f766e", "#f0fdfa", "mono"
    elif variant == "bank_stmt_test_private_serif":
        accent, tint, body_role = "#3f3f46", "#f4f4f5", "serif"
    else:  # bank_stmt_test_charcoal_band
        accent, tint, body_role = "#581c87", "#faf5ff", "serif"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role,)
    )
    font_stack = f"'{css_names[body_role]}'"

    bank = data["bank"]
    holder = data["holder"]
    tx_rows = "".join(
        "<tr>"
        f'<td class="dt">{_esc(tx["date"])}</td>'
        f'<td>{_esc(tx["description"])}</td>'
        f'<td class="num">{_esc(tx["debit_str"])}</td>'
        f'<td class="num">{_esc(tx["credit_str"])}</td>'
        f'<td class="num" data-gt="tx_{tx["index"]}_balance" data-gt-role="field" data-gt-type="currency">{_esc(tx["balance_str"])}</td>'
        "</tr>"
        for tx in data["transactions"]
    )

    css = font_css + f"""
body {{ font-family: {font_stack}; padding: 24px 30px; font-size: 12.5px; line-height: 1.4; }}
.stmt {{ border: 1px solid #94a3b8; padding: 20px 24px; background: #ffffff; }}
.top-band {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 3px solid {accent}; padding-bottom: 12px; margin-bottom: 14px; }}
.bank-name {{ font-size: 19px; font-weight: 700; color: {accent}; }}
.sub-grid {{ display: grid; grid-template-columns: 1.2fr 1fr; gap: 14px; margin-bottom: 14px; }}
.panel {{ background: {tint}; border: 1px solid #cbd5e1; padding: 10px 12px; }}
.summary-bar {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }}
.sum-card {{ border: 1px solid #cbd5e1; padding: 8px 10px; background: #ffffff; }}
.sum-lbl {{ font-size: 10.5px; text-transform: uppercase; color: #4b5563; }}
.sum-val {{ font-size: 14px; font-weight: 700; color: {accent}; margin-top: 2px; }}
table.ledger {{ width: 100%; border-collapse: collapse; }}
table.ledger th {{ background: {accent}; color: #ffffff; padding: 7px 8px; text-align: left; font-size: 11.5px; }}
table.ledger td {{ border-bottom: 1px solid #e2e8f0; padding: 6px 8px; }}
table.ledger th.num, table.ledger td.num {{ text-align: right; white-space: nowrap; }}
table.ledger td.dt {{ white-space: nowrap; }}
.foot {{ margin-top: 12px; font-size: 11px; color: #475569; }}
.cf-section {{ margin-top: 12px; }}
.cf-heading {{ font-size: 11px; font-weight: 700; color: {accent}; text-transform: uppercase; margin-bottom: 4px; }}
table.cf-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
table.cf-table th, table.cf-table td {{ border: 1px solid #cbd5e1; padding: 4px 8px; text-align: left; }}
"""
    body_html = (
        '<div class="stmt">'
        '<div class="top-band">'
        '<div data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        f'<div class="bank-name" data-gt="bank_name" data-gt-role="field" data-gt-type="string">{_esc(bank["name"])}</div>'
        f'<div>{_esc(bank["branch"])} · Routing {_esc(bank["routing"])}</div>'
        "</div>"
        '<div data-gt="blk_stmt_id" data-gt-role="text" data-gt-type="string">'
        "<div><strong>ACCOUNT STATEMENT</strong></div>"
        f'<div>Statement ID: <span data-gt="statement_id" data-gt-role="field" data-gt-type="string">{_esc(data["statement_id"])}</span></div>'
        f'<div>Account: <span data-gt="account_number" data-gt-role="field" data-gt-type="string">{_esc(data["account_number"])}</span></div>'
        "</div>"
        "</div>"
        '<div class="sub-grid">'
        '<div class="panel" data-gt="blk_holder" data-gt-role="text" data-gt-type="string">'
        f'<div><strong data-gt="account_holder" data-gt-role="field" data-gt-type="string">{_esc(holder["name"])}</strong></div>'
        f'<div>{_esc(holder["street"])}, {_esc(holder["city_zip"])}</div>'
        "</div>"
        '<div class="panel" data-gt="blk_period" data-gt-role="text" data-gt-type="string">'
        f'<div>Period Start: <strong data-gt="period_start" data-gt-role="field" data-gt-type="date">{_esc(data["period_start"])}</strong></div>'
        f'<div>Period End: <strong data-gt="period_end" data-gt-role="field" data-gt-type="date">{_esc(data["period_end"])}</strong></div>'
        "</div>"
        "</div>"
        '<div class="summary-bar" data-gt="blk_summary" data-gt-role="text" data-gt-type="string">'
        f'<div class="sum-card"><div class="sum-lbl">Opening Balance</div><div class="sum-val" data-gt="opening_balance" data-gt-role="field" data-gt-type="currency">{_esc(data["opening_balance_str"])}</div></div>'
        f'<div class="sum-card"><div class="sum-lbl">Total Credits</div><div class="sum-val" data-gt="total_credits" data-gt-role="field" data-gt-type="currency">{_esc(data["total_credits_str"])}</div></div>'
        f'<div class="sum-card"><div class="sum-lbl">Total Debits</div><div class="sum-val" data-gt="total_debits" data-gt-role="field" data-gt-type="currency">{_esc(data["total_debits_str"])}</div></div>'
        f'<div class="sum-card"><div class="sum-lbl">Closing Balance</div><div class="sum-val" data-gt="closing_balance" data-gt-role="field" data-gt-type="currency">{_esc(data["closing_balance_str"])}</div></div>'
        "</div>"
        '<table class="ledger" data-gt="blk_transactions" data-gt-role="table" data-gt-type="string">'
        '<thead><tr><th>Date</th><th>Description</th><th class="num">Debit</th><th class="num">Credit</th><th class="num">Balance</th></tr></thead>'
        f"<tbody>{tx_rows}</tbody>"
        "</table>"
        f'{_render_custom_fields_table(data["custom_fields"])}'
        '<div class="foot" data-gt="blk_caption" data-gt-role="caption" data-gt-type="string">'
        f'{_esc(bank["address"])} — Closing balance equals Opening Balance plus Total Credits minus Total Debits.'
        "</div>"
        "</div>"
    )
    return (
        _wrap_html(title=f"Bank Statement {data['statement_id']}", css=css, body_html=body_html),
        880,
        1120,
        pinned_paths,
    )


# ---------------------------------------------------------------------------
# 7. LaTeX Equation Sheet template (requires local KaTeX; fails closed if absent)
# ---------------------------------------------------------------------------


def _build_latex_sheet_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
    katex_dir: str | Path | None = None,
) -> tuple[str, int, int, bool, tuple[str, ...]]:
    head_assets, body_script, katex_used = build_katex_inline_assets(katex_dir)
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    if variant == "latex_sheet_academic_clean":
        accent, bg, body_role = "#1e3a8a", "#ffffff", "serif"
    elif variant == "latex_sheet_exam_ruled":
        accent, bg, body_role = "#0f766e", "#ffffff", "sans"
    elif variant == "latex_sheet_test_monograph":
        accent, bg, body_role = "#4c1d95", "#fafaf9", "serif"
    else:  # latex_sheet_test_framed_slate
        accent, bg, body_role = "#334155", "#f8fafc", "sans"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role,)
    )
    font_stack = f"'{css_names[body_role]}'"

    # When a real KaTeX distribution ships TTF math fonts, include them for cmap verification.
    resolved_katex = find_katex_dir(katex_dir)
    extra_katex_fonts: list[str] = []
    if resolved_katex is not None and (resolved_katex / "fonts").is_dir():
        extra_katex_fonts = [
            str(p.resolve()) for p in sorted((resolved_katex / "fonts").glob("*.ttf"))
        ]
    all_pinned = tuple(dict.fromkeys([*pinned_paths, *extra_katex_fonts]))

    eq_markup = build_latex_equation_markup(
        data["primary_expression"], gt_key="formula_0", katex_used=katex_used
    )
    css = font_css + f"""
body {{ font-family: {font_stack}; background: {bg}; padding: 34px 40px; font-size: 14px; line-height: 1.5; }}
.sheet {{ border: 2px solid {accent}; padding: 26px 30px; background: #ffffff; }}
.hdr {{ border-bottom: 2px solid {accent}; padding-bottom: 12px; margin-bottom: 18px; display: flex; justify-content: space-between; align-items: baseline; }}
.hdr h1 {{ font-size: 20px; margin: 0; color: {accent}; }}
.meta {{ font-size: 12px; color: #374151; }}
.prompt-text {{ margin-bottom: 18px; color: #1f2937; }}
.eq-panel {{ border: 1px solid #cbd5e1; background: #ffffff; padding: 28px 24px; margin: 18px 0; text-align: center; }}
.eq-box {{ display: inline-block; padding: 10px 18px; font-size: 26px; color: #111827; }}
.note {{ margin-top: 18px; font-size: 12px; color: #4b5563; border-top: 1px dashed #cbd5e1; padding-top: 10px; }}
.cf-section {{ margin-top: 14px; }}
.cf-heading {{ font-size: 11px; font-weight: 700; color: {accent}; text-transform: uppercase; margin-bottom: 4px; }}
table.cf-table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
table.cf-table th, table.cf-table td {{ border: 1px solid #cbd5e1; padding: 4px 8px; text-align: left; }}
"""
    body_html = (
        '<div class="sheet">'
        '<div class="hdr">'
        '<div data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        f'<h1>{_esc(data["course"])}</h1>'
        "</div>"
        '<div class="meta" data-gt="blk_meta" data-gt-role="text" data-gt-type="string">'
        f'Sheet <strong data-gt="sheet_id" data-gt-role="field" data-gt-type="string">{_esc(data["sheet_id"])}</strong> · '
        f'<span data-gt="sheet_date" data-gt-role="field" data-gt-type="date">{_esc(data["sheet_date"])}</span>'
        "</div>"
        "</div>"
        '<div class="prompt-text" data-gt="blk_intro" data-gt-role="text" data-gt-type="string">'
        f'Reference Identity (Tier: <span data-gt="difficulty_tier" data-gt-role="field" data-gt-type="string">{_esc(data["tier"])}</span>):'
        "</div>"
        f'<div class="eq-panel">{eq_markup}</div>'
        f'{_render_custom_fields_table(data["custom_fields"])}'
        f'<div class="note" data-gt="blk_caption" data-gt-role="caption" data-gt-type="string">{_esc(data["note"])}</div>'
        "</div>"
    )
    html_doc = _wrap_html(
        title=f"LaTeX Sheet {data['sheet_id']}",
        css=css,
        body_html=body_html,
        head_extra=head_assets,
        body_tail=body_script,
    )
    return html_doc, 860, 760, katex_used, all_pinned


# ---------------------------------------------------------------------------
# 8. Indic Script Official Letter / Notice template (8 Indic scripts)
# ---------------------------------------------------------------------------


def _build_indic_letter_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...]]:
    lang = data["language"]
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    if variant == "indic_letter_official_crest":
        accent, tint = "#1e3a8a", "#eff6ff"
    elif variant == "indic_letter_memo_clean":
        accent, tint = "#065f46", "#ecfdf5"
    elif variant == "indic_letter_test_bordered_formal":
        accent, tint = "#7c2d12", "#fff7ed"
    else:  # indic_letter_test_sidebar_notice
        accent, tint = "#4c1d95", "#f5f3ff"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=("indic", "sans")
    )
    indic_stack = f"'{css_names['indic']}', '{css_names['sans']}'"

    is_sidebar = variant == "indic_letter_test_sidebar_notice"
    paras_html = "".join(f"<p>{_esc(p)}</p>" for p in data["paragraphs"])

    css = font_css + f"""
body {{
  font-family: {indic_stack};
  padding: 28px 34px;
  font-size: 15px;
  line-height: 1.65;
  color: #111827;
}}
.letter {{
  border: {"3px double " + accent if variant == "indic_letter_test_bordered_formal" else "1.5px solid " + accent};
  border-left: {"12px solid " + accent if is_sidebar else "1.5px solid " + accent};
  padding: 24px 28px;
  background: #ffffff;
}}
.letter-hdr {{ text-align: {"left" if is_sidebar else "center"}; border-bottom: 2px solid {accent}; padding-bottom: 12px; margin-bottom: 16px; }}
.org-name {{ font-size: 20px; font-weight: 700; color: {accent}; }}
.office-addr {{ font-size: 13px; color: #374151; margin-top: 2px; }}
.notice-title {{ font-size: 17px; font-weight: 700; margin-top: 6px; color: #0f172a; }}
.meta-row {{ display: flex; justify-content: space-between; background: {tint}; padding: 8px 12px; border: 1px solid #cbd5e1; margin-bottom: 14px; font-size: 13px; }}
.subject-box {{ font-weight: 700; margin-bottom: 12px; color: {accent}; }}
.body-text p {{ margin: 0 0 12px 0; }}
.sig-block {{ margin-top: 22px; text-align: right; font-weight: 700; }}
.cf-section {{ margin-top: 14px; }}
.cf-heading {{ font-size: 11px; font-weight: 700; color: {accent}; text-transform: uppercase; margin-bottom: 4px; }}
table.cf-table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
table.cf-table th, table.cf-table td {{ border: 1px solid #cbd5e1; padding: 4px 8px; text-align: left; }}
"""
    body_html = (
        '<div class="letter">'
        '<div class="letter-hdr" data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        f'<div class="org-name" data-gt="organization" data-gt-role="field" data-gt-type="string">{_esc(data["org"])}</div>'
        f'<div class="office-addr">{_esc(data["office"])}</div>'
        f'<div class="notice-title">{_esc(data["title"])}</div>'
        "</div>"
        '<div class="meta-row" data-gt="blk_meta" data-gt-role="text" data-gt-type="string">'
        f'<span>Ref: <strong data-gt="ref_no" data-gt-role="field" data-gt-type="string">{_esc(data["ref_no"])}</strong></span>'
        f'<span>Date: <strong data-gt="letter_date" data-gt-role="field" data-gt-type="date">{_esc(data["letter_date"])}</strong></span>'
        "</div>"
        '<div class="body-text" data-gt="blk_body" data-gt-role="text" data-gt-type="string">'
        f'<div><strong data-gt="recipient" data-gt-role="field" data-gt-type="string">{_esc(data["recipient"])}</strong></div>'
        f'<div class="subject-box">{_esc(data["subject"])}</div>'
        f"{paras_html}"
        "</div>"
        f'{_render_custom_fields_table(data["custom_fields"])}'
        '<div class="sig-block" data-gt="blk_signature" data-gt-role="caption" data-gt-type="string">'
        f'<span data-gt="signatory" data-gt-role="field" data-gt-type="string">{_esc(data["signatory"])}</span>'
        "</div>"
        "</div>"
    )
    return (
        _wrap_html(title=data["title"], css=css, body_html=body_html, lang=lang),
        860,
        1040,
        pinned_paths,
    )


# ---------------------------------------------------------------------------
# Unified template builder entry point
# ---------------------------------------------------------------------------


def _infer_override_field_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "decimal"
    return "string"


def _format_override_currency(value: Any, symbol: str) -> str:
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        dec = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if symbol == "₹":
            return format_indian_currency(dec)
        return format_money(dec, symbol)
    return str(value)


def _parse_override_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val
    if isinstance(val, (int, float)):
        return Decimal(str(val))
    s = re.sub(r"[₹$€£¥,\s%]", "", str(val).strip())
    s = re.sub(r"^(?:INR|Rs\.?)", "", s, flags=re.IGNORECASE).strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def _format_override_bool(val: Any) -> str:
    if isinstance(val, bool):
        return "Yes" if val else "No"
    norm = str(val).strip().lower()
    if norm in ("true", "yes", "1", "y", "t"):
        return "Yes"
    if norm in ("false", "no", "0", "n", "f"):
        return "No"
    return str(val)


def _native_gt_keys_for_template(family: str, data: Mapping[str, Any]) -> set[str]:
    """Return every template-native ``data-gt`` key rendered by ``family`` for ``data``."""
    keys: set[str] = set()
    if family == "gst_invoice":
        keys.update(
            {
                "irn",
                "ack_number",
                "vendor_name",
                "vendor_gstin",
                "invoice_number",
                "issue_date",
                "due_date",
                "po_number",
                "eway_bill",
                "reverse_charge",
                "place_of_supply",
                "buyer_name",
                "buyer_gstin",
                "amount_in_words",
                "bank_name",
                "bank_account_no",
                "bank_ifsc",
                "subtotal",
                "tax_amount",
                "grand_total",
            }
        )
        if data.get("is_inter_state"):
            keys.add("igst_total")
        else:
            keys.update({"cgst_total", "sgst_total"})
        for ln in data.get("lines") or ():
            idx = ln["index"]
            keys.update({f"line_{idx}_qty", f"line_{idx}_unit_price", f"line_{idx}_total"})
    elif family == "invoice":
        keys.update(
            {
                "vendor_name",
                "vendor_tax_id",
                "currency_code",
                "buyer_name",
                "invoice_number",
                "po_number",
                "issue_date",
                "due_date",
                "subtotal",
                "tax_amount",
                "grand_total",
            }
        )
        if data.get("is_gst") and str(data.get("reverse_charge", "")).strip().lower() in (
            "yes",
            "true",
            "1",
        ):
            keys.add("reverse_charge")
        for ln in data.get("lines") or ():
            idx = ln["index"]
            keys.update({f"line_{idx}_qty", f"line_{idx}_unit_price", f"line_{idx}_total"})
    elif family == "receipt":
        keys.update(
            {
                "merchant_name",
                "receipt_no",
                "tx_date",
                "subtotal",
                "tax_amount",
                "total",
                "tendered",
                "change_due",
                "payment_method",
            }
        )
        for ln in data.get("lines") or ():
            idx = ln["index"]
            keys.update({f"item_{idx}_qty", f"item_{idx}_total"})
    elif family == "table":
        keys.update({"report_id", "report_date", "grand_total"})
        for row in data.get("rows") or ():
            r_idx = row["index"]
            keys.add(f"r{r_idx}_total")
            for c_idx in range(len(row.get("values") or ())):
                keys.add(f"r{r_idx}_c{c_idx}")
        for c_idx in range(len(data.get("col_totals") or ())):
            keys.add(f"col_{c_idx}_total")
    elif family == "kyc_form":
        if isinstance(data.get("fields"), Sequence) and not isinstance(data.get("fields"), (str, bytes)):
            for f in data["fields"]:
                if isinstance(f, Mapping) and f.get("key"):
                    keys.add(str(f["key"]))
        else:
            keys.update(
                {
                    "application_id",
                    "full_name",
                    "date_of_birth",
                    "id_number",
                    "nationality",
                    "email",
                    "phone",
                    "annual_income",
                    "risk_score",
                    "pep_status",
                    "tax_resident",
                    "consent_signed",
                    "account_tier",
                    "submission_date",
                }
            )
    elif family == "article":
        keys.update({"section_name", "issue_no", "publish_date", "headline", "byline"})
    elif family == "bank_statement":
        keys.update(
            {
                "bank_name",
                "statement_id",
                "account_number",
                "account_holder",
                "period_start",
                "period_end",
                "opening_balance",
                "total_credits",
                "total_debits",
                "closing_balance",
            }
        )
        if "ifsc" in data:
            keys.add("bank_ifsc")
        for tx in data.get("transactions") or ():
            keys.add(f"tx_{tx['index']}_balance")
    elif family == "lab_report":
        keys.update(
            {
                "lab_name",
                "nabl_accreditation",
                "report_id",
                "patient_name",
                "uhid",
                "patient_age",
                "patient_sex",
                "sample_date",
                "report_date",
                "referring_doctor",
                "pathologist_name",
                "pathologist_reg_no",
            }
        )
        for a in data.get("analytes") or ():
            keys.add(str(a["gt_key"]))
            if a.get("is_abnormal"):
                keys.add(str(a.get("flag_gt_key") or f"{a['gt_key']}_flag"))
    elif family == "latex_sheet":
        keys.update({"sheet_id", "sheet_date", "difficulty_tier"})
    elif family == "indic_letter":
        keys.update({"organization", "ref_no", "letter_date", "recipient", "signatory"})
    return keys


_DATA_GT_ATTR_RE = re.compile(r'data-gt="([^"]+)"')
_PAGE_SECTION_RE = re.compile(r'<section\s+class="page"[^>]*>.*?</section>', re.DOTALL)


def _assert_unique_data_gt_per_page(html_doc: str, *, family: str, variant: str) -> None:
    """Verify every ``data-gt`` attribute is unique (count == 1 per key per page)."""
    page_sections = _PAGE_SECTION_RE.findall(html_doc)
    pages = page_sections if page_sections else [html_doc]
    for page_idx, page_html in enumerate(pages):
        counts = Counter(_DATA_GT_ATTR_RE.findall(page_html))
        dups = sorted(k for k, c in counts.items() if c > 1)
        if dups:
            raise ValueError(
                f"duplicate data-gt keys on page {page_idx} for {family}/{variant}: {dups}"
            )


def _recompute_analyte_flag(analyte: dict[str, Any]) -> None:
    """Recompute H/L/N abnormal flag on ``analyte`` against its ``reference_range``."""
    m_ref = re.fullmatch(
        r"\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*",
        str(analyte.get("reference_range") or ""),
    )
    if not m_ref:
        return
    try:
        lo_v = float(m_ref.group(1))
        hi_v = float(m_ref.group(2))
        num_v = float(str(analyte.get("value") or "").strip())
    except ValueError:
        return
    if num_v > hi_v:
        analyte["flag"] = "H"
        analyte["is_abnormal"] = True
    elif num_v < lo_v:
        analyte["flag"] = "L"
        analyte["is_abnormal"] = True
    else:
        analyte["flag"] = "N"
        analyte["is_abnormal"] = False


def _apply_field_overrides(
    family: str,
    data: dict[str, Any],
    field_overrides: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Apply scenario-level ``field_overrides`` into sampled template data cleanly.

    Known built-in fields (including ``line_<i>_*``, ``analyte_*``, ``item_<i>_*``, and header
    slots) update their exact native template slots in place (recomputing dependent line totals,
    invoice subtotals/taxes, or analyte H/L flags so there are NEVER duplicate ``data-gt`` nodes);
    any additional safe scalar domain override keys are rendered as ``CustomFieldEntry`` rows with
    ``data-gt="<key>"``. Decision / oracle / answer-key / ERP keys matching
    ``is_non_document_decision_key`` and non-scalar (dict/list) values are strictly filtered out
    and NEVER printed on the document.
    """
    if not field_overrides:
        return data

    out = dict(data)
    is_gst_doc = bool(family == "gst_invoice" or out.get("is_gst"))
    symbol = "₹" if is_gst_doc else str(out.get("currency_symbol") or "$")
    fmt_amt = format_indian_currency if is_gst_doc else (lambda v: format_money(v, symbol))
    cent = Decimal("0.01")

    existing_custom = [
        cf
        for cf in (out.get("custom_fields") or ())
        if not is_non_document_decision_key(cf.key)
        and _is_scalar_override_value(cf.value)
        and str(cf.value).strip() != ""
    ]
    custom_by_key: dict[str, CustomFieldEntry] = {cf.key: cf for cf in existing_custom}
    custom_order: list[str] = [cf.key for cf in existing_custom]

    # Collect cleaned override keys upfront so dependent recomputations respect explicit overrides.
    cleaned_overrides: list[tuple[str, Any]] = []
    explicit_keys: set[str] = set()
    for raw_key, raw_val in field_overrides.items():
        key = str(raw_key).strip()
        if not key or raw_val is None:
            continue
        if key.lower() in _TEMPLATE_CONTROL_OVERRIDE_KEYS:
            continue
        if not _is_scalar_override_value(raw_val):
            continue
        # Native KYC form slots ("risk_score", "pep_status") are allowed ONLY on kyc_form;
        # all other decision/answer-key/status/flag keys are strictly blocked everywhere.
        if is_non_document_decision_key(key) and not (
            family == "kyc_form" and key in ("risk_score", "pep_status")
        ):
            continue
        cleaned_overrides.append((key, raw_val))
        explicit_keys.add(key)

    native_keys_initial = _native_gt_keys_for_template(family, out)

    def _upsert_custom(key: str, val: Any, ftype: str | None = None) -> None:
        if (
            is_non_document_decision_key(key)
            or key.lower() in _TEMPLATE_CONTROL_OVERRIDE_KEYS
            or not _is_scalar_override_value(val)
            or key in native_keys_initial
        ):
            return
        inferred_type = ftype or _infer_override_field_type(val)
        if inferred_type == "bool":
            val_str = _format_override_bool(val)
        else:
            val_str = str(val)
        if not val_str.strip():
            return
        label = key.replace("_", " ").strip().title() or key
        entry = CustomFieldEntry(
            key=key,
            label=label,
            field_type=inferred_type,
            value=val_str,
        )
        if key not in custom_by_key:
            custom_order.append(key)
        custom_by_key[key] = entry

    invoice_lines_modified = False
    receipt_lines_modified = False
    rcm_toggled = False
    lines_copy: list[dict[str, Any]] | None = None
    analytes_copy: list[dict[str, Any]] | None = None
    tx_copy: list[dict[str, Any]] | None = None
    table_rows_copy: list[dict[str, Any]] | None = None
    dense_fields_copy: list[dict[str, Any]] | None = None

    for key, raw_val in cleaned_overrides:
        if family == "gst_invoice":
            m_line = re.fullmatch(r"line_(\d+)_(qty|unit_price|total)", key)
            if m_line:
                idx = int(m_line.group(1))
                sub = m_line.group(2)
                if lines_copy is None:
                    lines_copy = [dict(ln) for ln in (out.get("lines") or ())]
                if 0 <= idx < len(lines_copy):
                    ln = lines_copy[idx]
                    if sub == "qty":
                        dec_q = _parse_override_decimal(raw_val)
                        ln["qty"] = int(dec_q) if dec_q is not None else str(raw_val)
                        if f"line_{idx}_total" not in explicit_keys and dec_q is not None:
                            new_taxable = (Decimal(str(ln["unit_price"])) * int(dec_q)).quantize(
                                cent, rounding=ROUND_HALF_UP
                            )
                            ln["taxable"] = new_taxable
                            ln["taxable_str"] = fmt_amt(new_taxable)
                            ln["line_total"] = new_taxable
                            ln["line_total_str"] = fmt_amt(new_taxable)
                    elif sub == "unit_price":
                        dec_up = _parse_override_decimal(raw_val)
                        if dec_up is not None:
                            up_q = dec_up.quantize(cent, rounding=ROUND_HALF_UP)
                            ln["unit_price"] = up_q
                            ln["unit_price_str"] = fmt_amt(up_q)
                            if f"line_{idx}_total" not in explicit_keys and isinstance(ln["qty"], int):
                                new_taxable = (up_q * ln["qty"]).quantize(
                                    cent, rounding=ROUND_HALF_UP
                                )
                                ln["taxable"] = new_taxable
                                ln["taxable_str"] = fmt_amt(new_taxable)
                                ln["line_total"] = new_taxable
                                ln["line_total_str"] = fmt_amt(new_taxable)
                        else:
                            ln["unit_price_str"] = str(raw_val)
                    else:  # total
                        dec_t = _parse_override_decimal(raw_val)
                        if dec_t is not None:
                            t_q = dec_t.quantize(cent, rounding=ROUND_HALF_UP)
                            ln["taxable"] = t_q
                            ln["taxable_str"] = fmt_amt(t_q)
                            ln["line_total"] = t_q
                            ln["line_total_str"] = fmt_amt(t_q)
                        else:
                            ln["taxable_str"] = str(raw_val)
                            ln["line_total_str"] = str(raw_val)
                    invoice_lines_modified = True
                continue
            if re.fullmatch(r"page_\d+_(brought|carried)_forward", key):
                continue
            if key == "vendor_name":
                out["vendor"] = {**out["vendor"], "name": str(raw_val)}
            elif key in ("vendor_gstin", "vendor_tax_id"):
                out["vendor"] = {**out["vendor"], "gstin": str(raw_val), "tax_id": str(raw_val)}
            elif key == "buyer_name":
                out["buyer"] = {**out["buyer"], "name": str(raw_val)}
            elif key in ("buyer_gstin", "customer_gstin"):
                out["buyer"] = {**out["buyer"], "gstin": str(raw_val), "tax_id": str(raw_val)}
            elif key == "bank_name":
                out["bank"] = {**out["bank"], "name": str(raw_val)}
            elif key == "bank_account_no":
                out["bank"] = {**out["bank"], "account_number": str(raw_val)}
            elif key == "bank_ifsc":
                out["bank"] = {**out["bank"], "ifsc": str(raw_val)}
            elif key in ("currency_code", "currency"):
                out["currency_code"] = str(raw_val)
            elif key in (
                "invoice_number",
                "po_number",
                "issue_date",
                "due_date",
                "place_of_supply",
                "irn",
                "ack_number",
                "eway_bill",
                "payment_terms",
                "amount_in_words",
            ):
                out[key] = str(raw_val)
            elif key == "reverse_charge":
                out["reverse_charge"] = _format_override_bool(raw_val)
                rcm_toggled = True
            elif key in ("subtotal", "tax_amount", "grand_total", "cgst_total", "sgst_total", "igst_total"):
                dec_v = _parse_override_decimal(raw_val)
                if dec_v is not None:
                    out[key] = dec_v.quantize(cent, rounding=ROUND_HALF_UP)
                out[f"{key}_str"] = _format_override_currency(raw_val, symbol)
            else:
                _upsert_custom(key, raw_val)
        elif family == "invoice":
            m_line = re.fullmatch(r"line_(\d+)_(qty|unit_price|total)", key)
            if m_line:
                idx = int(m_line.group(1))
                sub = m_line.group(2)
                if lines_copy is None:
                    lines_copy = [dict(ln) for ln in (out.get("lines") or ())]
                if 0 <= idx < len(lines_copy):
                    ln = lines_copy[idx]
                    if sub == "qty":
                        dec_q = _parse_override_decimal(raw_val)
                        ln["qty"] = int(dec_q) if dec_q is not None else str(raw_val)
                        if f"line_{idx}_total" not in explicit_keys and dec_q is not None:
                            new_lt = (Decimal(str(ln["unit_price"])) * int(dec_q)).quantize(
                                cent, rounding=ROUND_HALF_UP
                            )
                            ln["line_total"] = new_lt
                            ln["line_total_str"] = fmt_amt(new_lt)
                    elif sub == "unit_price":
                        dec_up = _parse_override_decimal(raw_val)
                        if dec_up is not None:
                            up_q = dec_up.quantize(cent, rounding=ROUND_HALF_UP)
                            ln["unit_price"] = up_q
                            ln["unit_price_str"] = fmt_amt(up_q)
                            if f"line_{idx}_total" not in explicit_keys and isinstance(ln["qty"], int):
                                new_lt = (up_q * ln["qty"]).quantize(cent, rounding=ROUND_HALF_UP)
                                ln["line_total"] = new_lt
                                ln["line_total_str"] = fmt_amt(new_lt)
                        else:
                            ln["unit_price_str"] = str(raw_val)
                    else:  # total
                        dec_t = _parse_override_decimal(raw_val)
                        if dec_t is not None:
                            t_q = dec_t.quantize(cent, rounding=ROUND_HALF_UP)
                            ln["line_total"] = t_q
                            ln["line_total_str"] = fmt_amt(t_q)
                        else:
                            ln["line_total_str"] = str(raw_val)
                    invoice_lines_modified = True
                continue
            if key == "vendor_name":
                out["vendor"] = {**out["vendor"], "name": str(raw_val)}
            elif key == "vendor_tax_id":
                out["vendor"] = {**out["vendor"], "tax_id": str(raw_val)}
            elif key == "vendor_gstin":
                out["vendor"] = {**out["vendor"], "tax_id": str(raw_val), "gstin": str(raw_val)}
                _upsert_custom(key, str(raw_val), "string")
            elif key == "buyer_name":
                out["buyer"] = {**out["buyer"], "name": str(raw_val)}
            elif key == "reverse_charge" and out.get("is_gst"):
                out["reverse_charge"] = _format_override_bool(raw_val)
                rcm_toggled = True
            elif key in ("invoice_number", "po_number", "issue_date", "due_date", "currency_code", "payment_terms"):
                out[key] = str(raw_val)
            elif key == "subtotal":
                dec_v = _parse_override_decimal(raw_val)
                if dec_v is not None:
                    out["subtotal"] = dec_v.quantize(cent, rounding=ROUND_HALF_UP)
                out["subtotal_str"] = _format_override_currency(raw_val, symbol)
            elif key == "tax_amount":
                dec_v = _parse_override_decimal(raw_val)
                if dec_v is not None:
                    out["tax_amount"] = dec_v.quantize(cent, rounding=ROUND_HALF_UP)
                out["tax_amount_str"] = _format_override_currency(raw_val, symbol)
            elif key == "grand_total":
                dec_v = _parse_override_decimal(raw_val)
                if dec_v is not None:
                    out["grand_total"] = dec_v.quantize(cent, rounding=ROUND_HALF_UP)
                out["grand_total_str"] = _format_override_currency(raw_val, symbol)
            else:
                if key in ("total", "total_amount", "amount_due"):
                    _upsert_custom(key, _format_override_currency(raw_val, symbol), "currency")
                else:
                    _upsert_custom(key, raw_val)
        elif family == "receipt":
            m_item = re.fullmatch(r"item_(\d+)_(qty|total)", key)
            if m_item:
                idx = int(m_item.group(1))
                sub = m_item.group(2)
                if lines_copy is None:
                    lines_copy = [dict(ln) for ln in (out.get("lines") or ())]
                if 0 <= idx < len(lines_copy):
                    ln = lines_copy[idx]
                    if sub == "qty":
                        dec_q = _parse_override_decimal(raw_val)
                        ln["qty"] = int(dec_q) if dec_q is not None else str(raw_val)
                        if (
                            f"item_{idx}_total" not in explicit_keys
                            and dec_q is not None
                            and ln.get("unit_price") is not None
                        ):
                            new_lt = (Decimal(str(ln["unit_price"])) * int(dec_q)).quantize(
                                cent, rounding=ROUND_HALF_UP
                            )
                            ln["line_total"] = new_lt
                            ln["line_total_str"] = format_money(new_lt, symbol)
                    else:
                        dec_t = _parse_override_decimal(raw_val)
                        if dec_t is not None:
                            t_q = dec_t.quantize(cent, rounding=ROUND_HALF_UP)
                            ln["line_total"] = t_q
                            ln["line_total_str"] = format_money(t_q, symbol)
                        else:
                            ln["line_total_str"] = str(raw_val)
                    receipt_lines_modified = True
                continue
            if key == "merchant_name":
                out["merchant"] = {**out["merchant"], "name": str(raw_val)}
            elif key in ("receipt_no", "tx_date", "payment_method"):
                out[key] = str(raw_val)
            elif key == "subtotal":
                out["subtotal_str"] = _format_override_currency(raw_val, symbol)
            elif key == "tax_amount":
                out["tax_amount_str"] = _format_override_currency(raw_val, symbol)
            elif key in ("total", "grand_total"):
                out["total_str"] = _format_override_currency(raw_val, symbol)
                if key != "total":
                    _upsert_custom(key, out["total_str"], "currency")
            elif key == "tendered":
                out["tendered_str"] = _format_override_currency(raw_val, symbol)
            elif key == "change_due":
                out["change_due_str"] = _format_override_currency(raw_val, symbol)
            else:
                _upsert_custom(key, raw_val)
        elif family == "lab_report":
            if analytes_copy is None:
                analytes_copy = [dict(a) for a in (out.get("analytes") or ())]
            matched_analyte = next(
                (a for a in analytes_copy if str(a["gt_key"]).lower() == key.lower()),
                None,
            )
            if matched_analyte is not None:
                matched_analyte["value"] = str(raw_val)
                flag_k = str(matched_analyte.get("flag_gt_key") or f"{matched_analyte['gt_key']}_flag")
                if flag_k not in explicit_keys:
                    _recompute_analyte_flag(matched_analyte)
                continue
            matched_flag_analyte = next(
                (
                    a
                    for a in analytes_copy
                    if str(a.get("flag_gt_key") or f"{a['gt_key']}_flag").lower() == key.lower()
                ),
                None,
            )
            if matched_flag_analyte is not None:
                flg = str(raw_val).strip().upper()
                matched_flag_analyte["flag"] = flg
                matched_flag_analyte["is_abnormal"] = flg in ("H", "L")
                continue
            if key == "lab_name":
                out["lab"] = {**out["lab"], "name": str(raw_val)}
            elif key == "patient_name":
                out["patient_name"] = str(raw_val)
                if "patient_sex" not in field_overrides:
                    out["patient_sex"] = _coerce_patient_sex_for_name(
                        str(raw_val), str(out.get("patient_sex") or "Male")
                    )
            elif key in (
                "nabl_accreditation",
                "report_id",
                "uhid",
                "patient_sex",
                "sample_date",
                "report_date",
                "referring_doctor",
                "pathologist_name",
                "pathologist_reg_no",
            ):
                out[key] = str(raw_val)
            elif key == "patient_age":
                dec_age = _parse_override_decimal(raw_val)
                out["patient_age"] = int(dec_age) if dec_age is not None else str(raw_val)
            else:
                _upsert_custom(key, raw_val)
        elif family == "kyc_form":
            if isinstance(out.get("fields"), Sequence) and not isinstance(out.get("fields"), (str, bytes)):
                if dense_fields_copy is None:
                    dense_fields_copy = [dict(f) for f in out["fields"]]
                matched_df = next(
                    (f for f in dense_fields_copy if str(f.get("key") or "") == key),
                    None,
                )
                if matched_df is not None:
                    matched_df["value"] = (
                        _format_override_bool(raw_val)
                        if matched_df.get("type") == "bool"
                        else str(raw_val)
                    )
                    continue
            if key == "dob":
                out["date_of_birth"] = str(raw_val)
            elif key in (
                "full_name",
                "date_of_birth",
                "nationality",
                "id_number",
                "phone",
                "email",
                "address",
                "occupation",
                "application_id",
                "submission_date",
                "account_tier",
            ):
                out[key] = str(raw_val)
            elif key == "annual_income":
                out["annual_income_str"] = _format_override_currency(raw_val, symbol)
            elif key == "risk_score":
                if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
                    out["risk_score"] = int(raw_val)
                else:
                    out["risk_score"] = str(raw_val)
            elif key in ("pep_status", "tax_resident", "consent_signed"):
                if isinstance(raw_val, bool):
                    out[key] = raw_val
                else:
                    norm_bool = str(raw_val).strip().lower()
                    if norm_bool in ("true", "yes", "1", "y"):
                        out[key] = True
                    elif norm_bool in ("false", "no", "0", "n"):
                        out[key] = False
                    else:
                        out[key] = bool(raw_val)
            else:
                _upsert_custom(key, raw_val)
        elif family == "bank_statement":
            m_tx = re.fullmatch(r"tx_(\d+)_balance", key)
            if m_tx:
                idx = int(m_tx.group(1))
                if tx_copy is None:
                    tx_copy = [dict(t) for t in (out.get("transactions") or ())]
                if 0 <= idx < len(tx_copy):
                    tx_copy[idx]["balance_str"] = _format_override_currency(raw_val, symbol)
                continue
            if re.fullmatch(r"page_\d+_(brought|carried)_forward", key):
                continue
            if key == "account_holder":
                out["holder"] = {**out["holder"], "name": str(raw_val)}
            elif key == "bank_name":
                out["bank"] = {**out["bank"], "name": str(raw_val)}
            elif key == "bank_ifsc":
                out["ifsc"] = str(raw_val)
            elif key in ("account_number", "statement_id", "period_start", "period_end"):
                out[key] = str(raw_val)
            elif key in ("opening_balance", "closing_balance", "total_credits", "total_debits"):
                out[f"{key}_str"] = _format_override_currency(raw_val, symbol)
            else:
                _upsert_custom(key, raw_val)
        elif family == "table":
            m_cell = re.fullmatch(r"r(\d+)_c(\d+)", key)
            m_rtot = re.fullmatch(r"r(\d+)_total", key)
            m_ctot = re.fullmatch(r"col_(\d+)_total", key)
            if m_cell or m_rtot:
                if table_rows_copy is None:
                    table_rows_copy = [
                        {**r, "value_strs": list(r.get("value_strs") or ())}
                        for r in (out.get("rows") or ())
                    ]
                r_idx = int((m_cell or m_rtot).group(1))
                if 0 <= r_idx < len(table_rows_copy):
                    if m_cell:
                        c_idx = int(m_cell.group(2))
                        if 0 <= c_idx < len(table_rows_copy[r_idx]["value_strs"]):
                            table_rows_copy[r_idx]["value_strs"][c_idx] = _format_override_currency(
                                raw_val, symbol
                            )
                    else:
                        table_rows_copy[r_idx]["row_total_str"] = _format_override_currency(
                            raw_val, symbol
                        )
                continue
            if m_ctot:
                c_idx = int(m_ctot.group(1))
                col_tot_strs = list(out.get("col_total_strs") or ())
                if 0 <= c_idx < len(col_tot_strs):
                    col_tot_strs[c_idx] = _format_override_currency(raw_val, symbol)
                    out["col_total_strs"] = col_tot_strs
                continue
            if key in ("report_id", "report_date"):
                out[key] = str(raw_val)
            elif key == "grand_total":
                out["grand_total_str"] = _format_override_currency(raw_val, symbol)
            else:
                _upsert_custom(key, raw_val)
        elif family == "article":
            if key == "section_name":
                out["section"] = str(raw_val)
            elif key in ("issue_no", "publish_date", "headline", "byline"):
                out[key] = str(raw_val)
            else:
                _upsert_custom(key, raw_val)
        elif family == "latex_sheet":
            if key == "difficulty_tier":
                out["tier"] = str(raw_val)
            elif key in ("sheet_id", "sheet_date"):
                out[key] = str(raw_val)
            else:
                _upsert_custom(key, raw_val)
        elif family == "indic_letter":
            if key == "organization":
                out["org"] = str(raw_val)
            elif key in ("ref_no", "letter_date", "recipient", "signatory"):
                out[key] = str(raw_val)
            else:
                _upsert_custom(key, raw_val)
        else:
            if key in out and isinstance(out[key], str):
                out[key] = str(raw_val)
            else:
                _upsert_custom(key, raw_val)

    # Commit copied mutable collections & reconcile derived totals when line items / RCM changed.
    if lines_copy is not None:
        out["lines"] = lines_copy
    if analytes_copy is not None:
        out["analytes"] = analytes_copy
        out["abnormal_count"] = sum(1 for a in analytes_copy if a.get("is_abnormal"))
    if tx_copy is not None:
        out["transactions"] = tx_copy
    if table_rows_copy is not None:
        out["rows"] = table_rows_copy
    if dense_fields_copy is not None:
        out["fields"] = dense_fields_copy

    if invoice_lines_modified and lines_copy is not None:
        if family == "gst_invoice":
            v_sc = str(out["vendor"]["state_code"])
            b_sc = str(out["buyer"]["state_code"])
            is_inter = bool(out.get("is_inter_state"))
            new_sub = Decimal("0.00")
            new_cgst = Decimal("0.00")
            new_sgst = Decimal("0.00")
            new_igst = Decimal("0.00")
            hsn_agg: dict[tuple[str, int], dict[str, Decimal]] = {}
            for ln in lines_copy:
                taxable = Decimal(str(ln["taxable"])).quantize(cent, rounding=ROUND_HALF_UP)
                gst_rate = int(ln["gst_rate"])
                sp = compute_gst_split(taxable, gst_rate, v_sc, b_sc)
                line_cgst = sp["cgst"]
                line_sgst = sp["sgst"]
                if not is_inter and line_cgst > line_sgst and new_cgst > new_sgst:
                    line_cgst, line_sgst = line_sgst, line_cgst
                ln["cgst"] = line_cgst
                ln["sgst"] = line_sgst
                ln["igst"] = sp["igst"]
                ln["line_gross"] = (taxable + sp["total_tax"]).quantize(
                    cent, rounding=ROUND_HALF_UP
                )
                ln["line_gross_str"] = format_indian_currency(ln["line_gross"])
                new_sub += taxable
                new_cgst += line_cgst
                new_sgst += line_sgst
                new_igst += sp["igst"]
                hk = (str(ln["hsn"]), gst_rate)
                if hk not in hsn_agg:
                    hsn_agg[hk] = {
                        "taxable": Decimal("0.00"),
                        "cgst": Decimal("0.00"),
                        "sgst": Decimal("0.00"),
                        "igst": Decimal("0.00"),
                        "total_tax": Decimal("0.00"),
                    }
                hsn_agg[hk]["taxable"] += taxable
                hsn_agg[hk]["cgst"] += line_cgst
                hsn_agg[hk]["sgst"] += line_sgst
                hsn_agg[hk]["igst"] += sp["igst"]
                hsn_agg[hk]["total_tax"] += sp["total_tax"]
            out["hsn_summary"] = [
                {
                    "hsn": hc,
                    "gst_rate": rp,
                    "taxable": agg["taxable"],
                    "taxable_str": format_indian_currency(agg["taxable"]),
                    "cgst_rate": 0 if is_inter else rp / 2,
                    "sgst_rate": 0 if is_inter else rp / 2,
                    "igst_rate": rp if is_inter else 0,
                    "cgst": agg["cgst"],
                    "cgst_str": format_indian_currency(agg["cgst"]),
                    "sgst": agg["sgst"],
                    "sgst_str": format_indian_currency(agg["sgst"]),
                    "igst": agg["igst"],
                    "igst_str": format_indian_currency(agg["igst"]),
                    "total_tax": agg["total_tax"],
                    "total_tax_str": format_indian_currency(agg["total_tax"]),
                }
                for (hc, rp), agg in sorted(hsn_agg.items())
            ]
            if "subtotal" not in explicit_keys:
                out["subtotal"] = new_sub
                out["subtotal_str"] = format_indian_currency(new_sub)
            if "cgst_total" not in explicit_keys:
                out["cgst_total"] = new_cgst
                out["cgst_total_str"] = format_indian_currency(new_cgst)
            if "sgst_total" not in explicit_keys:
                out["sgst_total"] = new_sgst
                out["sgst_total_str"] = format_indian_currency(new_sgst)
            if "igst_total" not in explicit_keys:
                out["igst_total"] = new_igst
                out["igst_total_str"] = format_indian_currency(new_igst)
            new_tax = (new_cgst + new_sgst + new_igst).quantize(cent, rounding=ROUND_HALF_UP)
            if "tax_amount" not in explicit_keys:
                out["tax_amount"] = new_tax
                out["tax_amount_str"] = format_indian_currency(new_tax)
            is_rcm = str(out.get("reverse_charge", "")).strip().lower() in ("yes", "true", "1")
            if "grand_total" not in explicit_keys:
                eff_sub = Decimal(str(out["subtotal"])).quantize(cent, rounding=ROUND_HALF_UP)
                eff_tax = Decimal(str(out["tax_amount"])).quantize(cent, rounding=ROUND_HALF_UP)
                new_grand = eff_sub if is_rcm else (eff_sub + eff_tax).quantize(
                    cent, rounding=ROUND_HALF_UP
                )
                out["grand_total"] = new_grand
                out["grand_total_str"] = format_indian_currency(new_grand)
                if "amount_in_words" not in explicit_keys:
                    out["amount_in_words"] = amount_to_indian_words(new_grand)
        elif family == "invoice":
            new_sub = sum(
                (Decimal(str(ln["line_total"])) for ln in lines_copy),
                Decimal("0.00"),
            ).quantize(cent, rounding=ROUND_HALF_UP)
            if "subtotal" not in explicit_keys:
                out["subtotal"] = new_sub
                out["subtotal_str"] = fmt_amt(new_sub)
            if out.get("is_gst"):
                sp = compute_gst_split(
                    new_sub,
                    Decimal(str(out["tax_rate_pct"])),
                    str(out["vendor"]["state_code"]),
                    str(out["buyer"]["state_code"]),
                )
                out["cgst_total"] = sp["cgst"]
                out["cgst_total_str"] = format_indian_currency(sp["cgst"])
                out["sgst_total"] = sp["sgst"]
                out["sgst_total_str"] = format_indian_currency(sp["sgst"])
                out["igst_total"] = sp["igst"]
                out["igst_total_str"] = format_indian_currency(sp["igst"])
                new_tax = sp["total_tax"]
            else:
                new_tax = (
                    new_sub * Decimal(str(out["tax_rate_pct"])) / Decimal(100)
                ).quantize(cent, rounding=ROUND_HALF_UP)
            if "tax_amount" not in explicit_keys:
                out["tax_amount"] = new_tax
                out["tax_amount_str"] = fmt_amt(new_tax)
            is_rcm = bool(
                out.get("is_gst")
                and str(out.get("reverse_charge", "")).strip().lower() in ("yes", "true", "1")
            )
            if "grand_total" not in explicit_keys:
                eff_sub = Decimal(str(out["subtotal"])).quantize(cent, rounding=ROUND_HALF_UP)
                eff_tax = Decimal(str(out["tax_amount"])).quantize(cent, rounding=ROUND_HALF_UP)
                new_grand = eff_sub if is_rcm else (eff_sub + eff_tax).quantize(
                    cent, rounding=ROUND_HALF_UP
                )
                out["grand_total"] = new_grand
                out["grand_total_str"] = fmt_amt(new_grand)
    elif rcm_toggled and "grand_total" not in explicit_keys and is_gst_doc:
        is_rcm = str(out.get("reverse_charge", "")).strip().lower() in ("yes", "true", "1")
        eff_sub = Decimal(str(out["subtotal"])).quantize(cent, rounding=ROUND_HALF_UP)
        eff_tax = Decimal(str(out["tax_amount"])).quantize(cent, rounding=ROUND_HALF_UP)
        new_grand = eff_sub if is_rcm else (eff_sub + eff_tax).quantize(
            cent, rounding=ROUND_HALF_UP
        )
        out["grand_total"] = new_grand
        out["grand_total_str"] = format_indian_currency(new_grand)
        if family == "gst_invoice" and "amount_in_words" not in explicit_keys:
            out["amount_in_words"] = amount_to_indian_words(new_grand)

    if receipt_lines_modified and lines_copy is not None:
        new_sub = sum(
            (Decimal(str(ln["line_total"])) for ln in lines_copy),
            Decimal("0.00"),
        ).quantize(cent, rounding=ROUND_HALF_UP)
        if "subtotal" not in explicit_keys:
            out["subtotal"] = new_sub
            out["subtotal_str"] = format_money(new_sub, symbol)
        if "tax_amount" not in explicit_keys and out.get("tax_rate_pct") is not None:
            new_tax = (
                new_sub * Decimal(str(out["tax_rate_pct"])) / Decimal(100)
            ).quantize(cent, rounding=ROUND_HALF_UP)
            out["tax_amount"] = new_tax
            out["tax_amount_str"] = format_money(new_tax, symbol)
        if "total" not in explicit_keys and "grand_total" not in explicit_keys:
            eff_sub = Decimal(str(out["subtotal"])).quantize(cent, rounding=ROUND_HALF_UP)
            eff_tax = Decimal(str(out["tax_amount"])).quantize(cent, rounding=ROUND_HALF_UP)
            new_tot = (eff_sub + eff_tax).quantize(cent, rounding=ROUND_HALF_UP)
            out["total"] = new_tot
            out["total_str"] = format_money(new_tot, symbol)

    # Final uniqueness guard: drop any custom_fields entry colliding with a post-override native data-gt key.
    native_keys_final = _native_gt_keys_for_template(family, out)
    out["custom_fields"] = tuple(
        custom_by_key[k]
        for k in custom_order
        if k not in native_keys_final
        and not is_non_document_decision_key(k)
        and _is_scalar_override_value(custom_by_key[k].value)
        and str(custom_by_key[k].value).strip() != ""
    )
    return out


def prepare_custom_document_html(
    custom_html: str,
    *,
    split: str = "train",
    language: str = "en",
    font_paths: Sequence[str | Path] = (),
) -> tuple[str, tuple[str, ...]]:
    """Inject split-pinned on-disk ``@font-face`` rules into custom HTML when absent."""
    raw = str(custom_html or "").strip()
    if not raw:
        raise ValueError("custom_html must be a non-empty HTML string")
    bucket = _normalize_bucket(split)
    lang = normalize_language_code(language)
    script = script_for_language(lang)
    role_paths = _resolve_pinned_font_roles(script, bucket, font_paths=font_paths)
    used_roles = ("indic", "sans", "serif", "mono") if script != "Latn" and "indic" in role_paths else ("sans", "serif", "mono")
    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket,
        role_paths=role_paths,
        used_roles=used_roles,
    )
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    default_stack = f"'{css_names['indic']}', '{css_names['sans']}'" if script != "Latn" and "indic" in role_paths else f"'{css_names['sans']}'"
    style_block = (
        f"<style>{font_css}\n"
        f"html, body {{ font-family: {default_stack}; margin: 0; }}\n"
        "</style>"
    )

    if "@font-face" in raw:
        return raw, pinned_paths

    lower = raw.lower()
    if "<head>" in lower:
        idx = lower.index("<head>") + len("<head>")
        return raw[:idx] + style_block + raw[idx:], pinned_paths
    if "</head>" in lower:
        idx = lower.index("</head>")
        return raw[:idx] + style_block + raw[idx:], pinned_paths
    if "<html" in lower:
        gt_idx = lower.index(">", lower.index("<html")) + 1
        return raw[:gt_idx] + f"<head><meta charset=\"utf-8\">{style_block}</head>" + raw[gt_idx:], pinned_paths
    return _wrap_html(title="Custom Document", css=font_css + f"\nbody {{ font-family: {default_stack}; padding: 24px; }}", body_html=raw, lang=lang), pinned_paths


def _inline_seal_and_signature_svg(org_name: str, accent: str = "#1e3a8a") -> str:
    """Render an offline inline SVG circular rubber seal + cursive vector signature."""
    short_org = _esc(str(org_name or "AUTHORIZED")[:22].upper())
    return (
        '<div style="display:flex;align-items:center;gap:12px;">'
        '<svg width="64" height="64" viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg">'
        f'<circle cx="32" cy="32" r="29" fill="none" stroke="{accent}" stroke-width="2" opacity="0.72"/>'
        f'<circle cx="32" cy="32" r="23" fill="none" stroke="{accent}" stroke-width="1" stroke-dasharray="2,2" opacity="0.65"/>'
        f'<text x="32" y="29" text-anchor="middle" font-size="6" font-weight="700" fill="{accent}" opacity="0.8">VERIFIED</text>'
        f'<text x="32" y="38" text-anchor="middle" font-size="4.6" fill="{accent}" opacity="0.75">{short_org[:14]}</text>'
        "</svg>"
        '<svg width="110" height="36" viewBox="0 0 110 36" xmlns="http://www.w3.org/2000/svg">'
        '<path d="M6 26 C18 8, 28 32, 42 16 C52 6, 58 28, 72 18 C82 12, 92 22, 104 14" '
        'fill="none" stroke="#1e293b" stroke-width="1.8" stroke-linecap="round"/>'
        '<path d="M14 29 L96 27" fill="none" stroke="#1e293b" stroke-width="0.9" opacity="0.6"/>'
        "</svg>"
        "</div>"
    )


# ---------------------------------------------------------------------------
# 9. Single-page Clinical Pathology Lab Report (split-disjoint variants)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Clinical Pathology Lab Panel Catalogue & Brief-Driven Selection (S3)
# ---------------------------------------------------------------------------

_BASE_ANALYTES_BY_CODE: dict[str, dict[str, Any]] = {
    str(item["code"]).upper(): dict(item) for item in LAB_ANALYTE_CATALOG
}


def _cat_items(*codes: str, panel_override: str | None = None) -> tuple[dict[str, Any], ...]:
    out: list[dict[str, Any]] = []
    for c in codes:
        if c in _BASE_ANALYTES_BY_CODE:
            item = dict(_BASE_ANALYTES_BY_CODE[c])
            if panel_override:
                item["panel"] = panel_override
            out.append(item)
    return tuple(out)


CLINICAL_LAB_PANELS: dict[str, tuple[dict[str, Any], ...]] = {
    "cbc": _cat_items(
        "HB", "WBC", "PLT", "RBC", "PCV", "MCV", "MCH", "MCHC", "RDW",
        "NEUT", "LYMPH", "MONO", "EOS", "BASO", "MPV", "ESR",
    ),
    "lft": _cat_items(
        "TBIL", "DBIL", "IBIL", "SGOT", "SGPT", "ALP", "GGT", "TPROT", "ALB", "GLOB",
    ),
    "kft": (
        *_cat_items("CREAT", "UREA", "BUN", "EGFR", "URIC", "CALC", "PHOS"),
        *_cat_items("NA", "K", "CL", panel_override="Kidney Function Test (KFT)"),
    ),
    "lipid": _cat_items(
        "TCHOL", "LDL", "HDL", "TRIG", "VLDL", "NHDL", "CHOL_R",
    ),
    "thyroid": _cat_items(
        "TSH", "FT4", "FT3", "T3", "T4",
    ),
    "vitamin": (
        *_cat_items("VITD", "VITB12", "FERR", "IRON", "TIBC"),
        {"code": "TSAT", "name": "Transferrin Saturation", "panel": "Iron & Vitamin Studies", "unit": "%", "lo": 20.0, "hi": 50.0, "dec": 1},
        {"code": "FOLATE", "name": "Serum Folate (Vitamin B9)", "panel": "Iron & Vitamin Studies", "unit": "ng/mL", "lo": 3.1, "hi": 20.5, "dec": 1},
    ),
    "coagulation": (
        {"code": "PT", "name": "Prothrombin Time (PT)", "panel": "Coagulation Profile", "unit": "sec", "lo": 11.0, "hi": 13.5, "dec": 1},
        {"code": "INR", "name": "International Normalized Ratio (INR)", "panel": "Coagulation Profile", "unit": "ratio", "lo": 0.85, "hi": 1.15, "dec": 2},
        {"code": "APTT", "name": "Activated Partial Thromboplastin Time (aPTT)", "panel": "Coagulation Profile", "unit": "sec", "lo": 25.0, "hi": 36.0, "dec": 1},
        {"code": "FIB", "name": "Plasma Fibrinogen", "panel": "Coagulation Profile", "unit": "mg/dL", "lo": 200.0, "hi": 400.0, "dec": 0},
        {"code": "DDIMER", "name": "D-Dimer (Quantitative)", "panel": "Coagulation Profile", "unit": "ng/mL FEU", "lo": 0.0, "hi": 500.0, "dec": 0},
        {"code": "TT", "name": "Thrombin Time (TT)", "panel": "Coagulation Profile", "unit": "sec", "lo": 14.0, "hi": 21.0, "dec": 1},
    ),
    "metabolic": (
        *_cat_items(
            "FBS", "HBA1C", "NA", "K", "CL", "HCO3", "BUN", "CREAT", "CALC",
            panel_override="Basic Metabolic Panel (BMP)",
        ),
        {"code": "MG", "name": "Serum Magnesium (Mg2+)", "panel": "Basic Metabolic Panel (BMP)", "unit": "mg/dL", "lo": 1.7, "hi": 2.4, "dec": 2},
    ),
    "diabetes": (
        *_cat_items("FBS", "HBA1C", "PPBS", "EAG", "INSUL"),
        {"code": "CPEPT", "name": "Fasting C-Peptide", "panel": "Glycaemic & Metabolic Panel", "unit": "ng/mL", "lo": 0.8, "hi": 3.1, "dec": 2},
        {"code": "FRUCT", "name": "Serum Fructosamine", "panel": "Glycaemic & Metabolic Panel", "unit": "umol/L", "lo": 200.0, "hi": 285.0, "dec": 0},
    ),
    "inflammatory": (
        *_cat_items("CRP", "ESR", panel_override="Inflammatory & Cardiac Markers"),
        {"code": "PCT", "name": "Procalcitonin (PCT)", "panel": "Inflammatory & Cardiac Markers", "unit": "ng/mL", "lo": 0.0, "hi": 0.5, "dec": 2},
        {"code": "IL6", "name": "Interleukin-6 (IL-6)", "panel": "Inflammatory & Cardiac Markers", "unit": "pg/mL", "lo": 0.0, "hi": 7.0, "dec": 1},
        {"code": "RF", "name": "Rheumatoid Factor (RF)", "panel": "Inflammatory & Cardiac Markers", "unit": "IU/mL", "lo": 0.0, "hi": 14.0, "dec": 1},
        {"code": "LDH", "name": "Lactate Dehydrogenase (LDH)", "panel": "Inflammatory & Cardiac Markers", "unit": "U/L", "lo": 140.0, "hi": 280.0, "dec": 0},
    ),
    "electrolytes": (
        *_cat_items("NA", "K", "CL", "HCO3"),
        {"code": "MG", "name": "Serum Magnesium (Mg2+)", "panel": "Serum Electrolytes", "unit": "mg/dL", "lo": 1.7, "hi": 2.4, "dec": 2},
    ),
    "urinalysis": (
        {"code": "USG", "name": "Urine Specific Gravity", "panel": "Quantitative Urinalysis", "unit": "ratio", "lo": 1.005, "hi": 1.030, "dec": 3},
        {"code": "UPH", "name": "Urine pH", "panel": "Quantitative Urinalysis", "unit": "pH", "lo": 4.8, "hi": 7.4, "dec": 1},
        {"code": "UPROT", "name": "Urine Protein (Spot)", "panel": "Quantitative Urinalysis", "unit": "mg/dL", "lo": 0.0, "hi": 14.0, "dec": 1},
        {"code": "UGLU", "name": "Urine Glucose (Quantitative)", "panel": "Quantitative Urinalysis", "unit": "mg/dL", "lo": 0.0, "hi": 15.0, "dec": 1},
        {"code": "UACR", "name": "Urine Albumin-Creatinine Ratio (uACR)", "panel": "Quantitative Urinalysis", "unit": "mg/g", "lo": 0.0, "hi": 30.0, "dec": 1},
        {"code": "UWBC", "name": "Urine Leucocytes (Microscopy)", "panel": "Quantitative Urinalysis", "unit": "/HPF", "lo": 0.0, "hi": 5.0, "dec": 0},
        {"code": "URBC", "name": "Urine Erythrocytes (Microscopy)", "panel": "Quantitative Urinalysis", "unit": "/HPF", "lo": 0.0, "hi": 2.0, "dec": 0},
    ),
}

_LAB_PANEL_ALIASES: dict[str, str] = {
    "cbc": "cbc",
    "complete_blood_count": "cbc",
    "hematology": "cbc",
    "haematology": "cbc",
    "hemogram": "cbc",
    "haemogram": "cbc",
    "blood_count": "cbc",
    "lft": "lft",
    "liver": "lft",
    "liver_function": "lft",
    "hepatic": "lft",
    "kft": "kft",
    "rft": "kft",
    "renal": "kft",
    "kidney": "kft",
    "kidney_function": "kft",
    "renal_function": "kft",
    "lipid": "lipid",
    "lipids": "lipid",
    "lipid_profile": "lipid",
    "cholesterol": "lipid",
    "thyroid": "thyroid",
    "tft": "thyroid",
    "thyroid_function": "thyroid",
    "vitamin": "vitamin",
    "vitamins": "vitamin",
    "iron": "vitamin",
    "iron_studies": "vitamin",
    "vitamin_iron": "vitamin",
    "iron_vitamin": "vitamin",
    "micronutrient": "vitamin",
    "anemia": "vitamin",
    "anaemia": "vitamin",
    "coagulation": "coagulation",
    "coag": "coagulation",
    "clotting": "coagulation",
    "hemostasis": "coagulation",
    "pt_inr": "coagulation",
    "metabolic": "metabolic",
    "bmp": "metabolic",
    "cmp": "metabolic",
    "basic_metabolic": "metabolic",
    "comprehensive_metabolic": "metabolic",
    "diabetes": "diabetes",
    "diabetic": "diabetes",
    "hba1c": "diabetes",
    "glycaemic": "diabetes",
    "glycemic": "diabetes",
    "glucose": "diabetes",
    "inflammatory": "inflammatory",
    "inflammation": "inflammatory",
    "crp": "inflammatory",
    "cardiac_markers": "inflammatory",
    "electrolyte": "electrolytes",
    "electrolytes": "electrolytes",
    "urinalysis": "urinalysis",
    "urine": "urinalysis",
}

_LAB_PANEL_BRIEF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("kft", re.compile(r"\b(?:renal|kft|rft|kidney|creatinine|egfr|urea|nephrology)\b", re.IGNORECASE)),
    ("lipid", re.compile(r"\b(?:lipids?|cholesterol|triglycerides?|hdl|ldl|dyslipidemia)\b", re.IGNORECASE)),
    ("thyroid", re.compile(r"\b(?:thyroid|tft|tsh|ft3|ft4|thyroxine|triiodothyronine)\b", re.IGNORECASE)),
    ("vitamin", re.compile(r"\b(?:vitamins?|iron|ferritin|tibc|vitd|vitb12|b12|folate|micronutrients?)\b", re.IGNORECASE)),
    ("coagulation", re.compile(r"\b(?:coagulation|coag|clotting|pt/inr|\binr\b|aptt|d-dimer|ddimer|fibrinogen|hemostasis)\b", re.IGNORECASE)),
    ("urinalysis", re.compile(r"\b(?:urinalysis|urine|uacr|microalbumin)\b", re.IGNORECASE)),
    ("metabolic", re.compile(r"\b(?:metabolic|bmp|cmp|electrolytes?)\b", re.IGNORECASE)),
    ("diabetes", re.compile(r"\b(?:diabetes|diabetic|hba1c|glycaemic|glycemic|blood\s+sugar|insulin)\b", re.IGNORECASE)),
    ("inflammatory", re.compile(r"\b(?:inflammatory|inflammation|hs-crp|crp|procalcitonin|rheumatoid)\b", re.IGNORECASE)),
    ("lft", re.compile(r"\b(?:liver|hepatic|lft|bilirubin|sgot|sgpt|transaminase)\b", re.IGNORECASE)),
    ("cbc", re.compile(r"\b(?:cbc|complete\s+blood\s+count|ha?ematology|ha?emogram|ha?emoglobin|platelet|wbc)\b", re.IGNORECASE)),
)
_LAB_MULTIPANEL_RE = re.compile(
    r"\b(?:multi[\s-]?panel|full\s+panel|comprehensive(?:\s+panel|\s+lab|\s+pathology)?)\b",
    re.IGNORECASE,
)
_DEFAULT_MULTIPANEL_ORDER: tuple[str, ...] = ("cbc", "lft", "kft", "lipid", "thyroid", "metabolic")

_ANALYTE_KEY_TO_PANEL: dict[str, str] = {}
_ANALYTE_CODE_REGEXES: list[tuple[str, re.Pattern[str]]] = []
for _pid, _pitems in CLINICAL_LAB_PANELS.items():
    for _pitem in _pitems:
        _code_low = str(_pitem["code"]).lower()
        _gkey = f"analyte_{_code_low}"
        if _gkey not in _ANALYTE_KEY_TO_PANEL:
            _ANALYTE_KEY_TO_PANEL[_gkey] = _pid
            if len(_code_low) >= 2:
                _ANALYTE_CODE_REGEXES.append(
                    (_gkey, re.compile(rf"\b{re.escape(_code_low)}\b", re.IGNORECASE))
                )


def _extract_brief_priority_analyte_keys(brief: str | None) -> list[str]:
    if not brief or not str(brief).strip():
        return []
    text = str(brief)
    return [gk for gk, pat in _ANALYTE_CODE_REGEXES if pat.search(text)]


def _normalize_panel_token(token: str) -> str | None:
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(token or "").strip().lower()).strip("_")
    if not cleaned:
        return None
    if cleaned in _LAB_PANEL_ALIASES:
        return _LAB_PANEL_ALIASES[cleaned]
    if cleaned in CLINICAL_LAB_PANELS:
        return cleaned
    return None


def _parse_explicit_panels(raw: Any) -> list[str]:
    if raw is None:
        return []
    tokens: list[str] = []
    if isinstance(raw, str):
        for part in re.split(r"[,+/;|]+|\band\b", raw, flags=re.IGNORECASE):
            if part.strip():
                tokens.append(part.strip())
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        for item in raw:
            if isinstance(item, str) and item.strip():
                for part in re.split(r"[,+/;|]+", item):
                    if part.strip():
                        tokens.append(part.strip())
    resolved: list[str] = []
    for tok in tokens:
        mapped = _normalize_panel_token(tok)
        if mapped is None:
            for pid, pat in _LAB_PANEL_BRIEF_PATTERNS:
                if pat.search(tok) and pid not in resolved:
                    resolved.append(pid)
        elif mapped not in resolved:
            resolved.append(mapped)
    return resolved


def resolve_lab_panels(
    *,
    panels: Any = None,
    panel_types: Any = None,
    brief: str | None = None,
    template_family: str | None = None,
    field_overrides: Mapping[str, Any] | None = None,
    field_schema: Mapping[str, Any] | None = None,
    target_fields: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Resolve requested clinical pathology panels from explicit params, field hints, or brief text.

    Returns an ordered deduplicated tuple of canonical panel IDs from ``CLINICAL_LAB_PANELS``.
    Returns ``()`` when nothing specifies a panel (caller falls back to default multi-panel).
    """
    ovr = dict(field_overrides or {})
    selected: list[str] = []

    def _add(pid: str) -> None:
        if pid in CLINICAL_LAB_PANELS and pid not in selected:
            selected.append(pid)

    # 1. Explicit panel arguments or control overrides.
    for raw_src in (
        panels,
        panel_types,
        ovr.get("panels"),
        ovr.get("panel_types"),
        ovr.get("panel"),
        ovr.get("lab_panels"),
    ):
        for pid in _parse_explicit_panels(raw_src):
            _add(pid)

    # 2. Specific analyte keys referenced in field_overrides, field_schema, or mutation targets.
    analyte_key_hints: list[str] = []
    for src_keys in (ovr.keys(), (field_schema or {}).keys(), target_fields or ()):
        for k in src_keys:
            kn = str(k or "").strip().lower()
            if kn.endswith("_flag"):
                kn = kn[: -len("_flag")]
            if kn in _ANALYTE_KEY_TO_PANEL:
                analyte_key_hints.append(kn)

    # 3. Natural-language brief / prompt / template_family matching (only if no explicit panels
    #    were already forced, OR combine explicit brief from overrides).
    text_sources = [
        str(s).strip()
        for s in (brief, ovr.get("brief"), template_family)
        if s is not None and str(s).strip()
    ]
    combined_text = " ".join(text_sources)
    has_multipanel_request = False
    if not selected and combined_text:
        for pid, pat in _LAB_PANEL_BRIEF_PATTERNS:
            if pat.search(combined_text):
                _add(pid)
        if _LAB_MULTIPANEL_RE.search(combined_text):
            has_multipanel_request = True

    for ak in analyte_key_hints:
        _add(_ANALYTE_KEY_TO_PANEL[ak])

    if has_multipanel_request:
        for pid in _DEFAULT_MULTIPANEL_ORDER:
            _add(pid)

    return tuple(selected)


_CLINICAL_ANALYTE_MIN_FLOORS: dict[str, float] = {
    "SGPT": 8.0,
    "SGOT": 8.0,
    "ALP": 25.0,
    "GGT": 5.0,
    "HB": 6.0,
    "WBC": 1.5,
    "PLT": 40.0,
    "RBC": 2.0,
    "PCV": 20.0,
    "MCV": 55.0,
    "MCH": 18.0,
    "MCHC": 25.0,
    "RDW": 9.0,
    "NEUT": 15.0,
    "LYMPH": 8.0,
    "MONO": 0.5,
    "EOS": 0.5,
    "BASO": 0.1,
    "MPV": 5.0,
    "ESR": 1.0,
    "TBIL": 0.10,
    "DBIL": 0.05,
    "IBIL": 0.05,
    "TPROT": 4.0,
    "ALB": 2.0,
    "GLOB": 1.2,
    "UREA": 8.0,
    "BUN": 4.0,
    "CREAT": 0.30,
    "URIC": 1.5,
    "EGFR": 25.0,
    "CALC": 6.0,
    "PHOS": 1.5,
    "TCHOL": 80.0,
    "TRIG": 25.0,
    "HDL": 20.0,
    "LDL": 30.0,
    "VLDL": 5.0,
    "NHDL": 40.0,
    "CHOL_R": 1.2,
    "T3": 45.0,
    "T4": 2.5,
    "TSH": 0.10,
    "FT3": 1.2,
    "FT4": 0.4,
    "FBS": 45.0,
    "PPBS": 50.0,
    "HBA1C": 3.5,
    "EAG": 50.0,
    "INSUL": 1.5,
    "NA": 120.0,
    "K": 2.5,
    "CL": 85.0,
    "HCO3": 14.0,
    "IRON": 20.0,
    "TIBC": 150.0,
    "FERR": 5.0,
    "VITD": 6.0,
    "VITB12": 80.0,
    "CRP": 0.05,
    "DDIMER": 20.0,
    "PCT": 0.02,
    "IL6": 0.5,
    "RF": 1.0,
    "UPROT": 0.5,
    "UGLU": 0.5,
    "UACR": 1.0,
    "UWBC": 1.0,
    "URBC": 1.0,
}

_MALE_FIRST_NAMES: frozenset[str] = frozenset(
    {
        "aarav", "vivaan", "aditya", "rohan", "siddharth", "karthik", "pranav", "vikram",
        "nikhil", "arjun", "devansh", "harsh", "kunal", "manish", "rajesh", "suresh",
        "marcus", "david", "kenji", "mateo", "samuel", "liam", "noah", "oliver", "ethan", "lucas",
        "amit", "ankit", "ashish", "deepak", "gaurav", "mohit", "pankaj", "pradeep", "rahul",
        "ravi", "sandeep", "sanjay", "tarun", "varun", "vijay", "vinod", "vivek", "yash",
    }
)

_FEMALE_FIRST_NAMES: frozenset[str] = frozenset(
    {
        "ananya", "clara", "elena", "priya", "hannah", "diya", "kavya", "meera", "nandini",
        "rhea", "shreya", "tanvi", "vidya", "sneha", "pooja", "deepika", "swati", "neha",
        "aishwarya", "maya", "sophia", "zoe", "anjali", "divya", "isha", "jyoti", "kiran",
        "lakshmi", "nisha", "pallavi", "rekha", "ritu", "roshni", "sakshi", "shalini",
        "shilpa", "simran", "sonali", "sunita", "vandana",
    }
)


def _coerce_patient_sex_for_name(patient_name: str, current_sex: str) -> str:
    """Ensure ``patient_sex`` is gender-coherent with ``patient_name`` (P2-N3)."""
    tokens = [t.strip(".,").lower() for t in str(patient_name or "").split() if t.strip(".,")]
    if not tokens:
        return current_sex
    short_fmt = len(str(current_sex or "").strip()) == 1
    male_label = "M" if short_fmt else "Male"
    female_label = "F" if short_fmt else "Female"
    idx = 0
    if tokens[0] in ("mr", "shri", "master"):
        return male_label
    if tokens[0] in ("mrs", "ms", "miss", "smt", "kumari"):
        return female_label
    if tokens[0] in ("dr", "prof") and len(tokens) > 1:
        idx = 1
    first = tokens[idx]
    if first in _MALE_FIRST_NAMES:
        return male_label
    if first in _FEMALE_FIRST_NAMES:
        return female_label
    return current_sex


def _clinical_floor_for_analyte(code: str, lo: float, hi: float, dec: int) -> float:
    """Return a clinically plausible strictly-positive lower bound for an analyte value."""
    step = float(10 ** (-dec)) if dec > 0 else 1.0
    explicit = _CLINICAL_ANALYTE_MIN_FLOORS.get(str(code or "").strip().upper())
    if explicit is not None:
        return max(step, explicit)
    if lo > 0.0:
        return max(step, round(lo * 0.50, dec + 2))
    return max(step, round(max(hi, 1.0) * 0.05, dec + 2))


def _enforce_clinical_analyte_floors(
    analytes: list[dict[str, Any]],
    rng: random.Random,
) -> int:
    """Clamp every sampled lab analyte to its clinically plausible positive floor and reconcile H/L flags."""
    meta_by_code: dict[str, Mapping[str, Any]] = {
        str(it["code"]).upper(): it for it in LAB_ANALYTE_CATALOG
    }
    for items in CLINICAL_LAB_PANELS.values():
        for it in items:
            meta_by_code.setdefault(str(it["code"]).upper(), it)

    for a in analytes:
        code = str(a.get("code") or "").strip().upper()
        spec = meta_by_code.get(code)
        lo_hi = re.fullmatch(
            r"\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*",
            str(a.get("reference_range") or ""),
        )
        lo = float(spec["lo"]) if spec is not None else (float(lo_hi.group(1)) if lo_hi else 0.0)
        hi = float(spec["hi"]) if spec is not None else (float(lo_hi.group(2)) if lo_hi else 100.0)
        if spec is not None:
            dec = int(spec["dec"])
        else:
            raw_s = str(a.get("value") or "")
            dec = len(raw_s.split(".", 1)[1]) if "." in raw_s else 0
        floor_v = _clinical_floor_for_analyte(code, lo, hi, dec)
        try:
            cur_v = float(str(a.get("value") or "0"))
        except ValueError:
            continue
        if cur_v < floor_v:
            if floor_v < lo:
                clamped = rng.uniform(floor_v, max(floor_v, lo - 0.15 * (lo - floor_v)))
            else:
                clamped = rng.uniform(floor_v, max(floor_v, min(hi, floor_v + 0.25 * max(0.1, hi - lo))))
            a["value"] = f"{clamped:.{dec}f}" if dec > 0 else f"{int(round(clamped))}"
            _recompute_analyte_flag(a)

    window_len = min(len(analytes), 28)
    has_hi = any(a["flag"] == "H" for a in analytes[:window_len])
    has_lo = any(a["flag"] == "L" for a in analytes[:window_len])
    if not has_hi and window_len > 0:
        cand_idx = next((i for i in range(window_len) if analytes[i]["flag"] == "N"), 0)
        a = analytes[cand_idx]
        spec = meta_by_code.get(str(a["code"]).upper())
        if spec is not None:
            lo, hi, dec = float(spec["lo"]), float(spec["hi"]), int(spec["dec"])
            span = max(0.1, hi - lo)
            val = hi + rng.uniform(0.12 * span, 0.38 * span)
            a["value"] = f"{val:.{dec}f}" if dec > 0 else f"{int(round(val))}"
            _recompute_analyte_flag(a)
    if not has_lo and window_len > 1:
        for i in range(window_len):
            a = analytes[i]
            if a["flag"] != "N":
                continue
            spec = meta_by_code.get(str(a["code"]).upper())
            if spec is None:
                continue
            lo, hi, dec = float(spec["lo"]), float(spec["hi"]), int(spec["dec"])
            floor_v = _clinical_floor_for_analyte(str(a["code"]), lo, hi, dec)
            if lo > floor_v + (10 ** (-dec) if dec > 0 else 1.0):
                val = rng.uniform(floor_v, lo - 0.15 * (lo - floor_v))
                a["value"] = f"{val:.{dec}f}" if dec > 0 else f"{int(round(val))}"
                _recompute_analyte_flag(a)
                break
    return sum(1 for a in analytes if a.get("is_abnormal"))


def _sample_panel_selected_lab_data(
    rng: random.Random,
    *,
    requested_panels: Sequence[str],
    n_analytes: int | None = None,
    max_analytes: int | None = None,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
    priority_gt_keys: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build clinical pathology lab report data using panel-specific authentic analytes."""
    base_data = sample_clinical_lab_report_data(
        rng,
        n_analytes=n_analytes if not requested_panels else 26,
        difficulty=difficulty,
        field_schema=field_schema,
    )
    base_data["patient_sex"] = _coerce_patient_sex_for_name(
        str(base_data.get("patient_name") or ""),
        str(base_data.get("patient_sex") or "Male"),
    )
    if not requested_panels:
        base_data["abnormal_count"] = _enforce_clinical_analyte_floors(base_data["analytes"], rng)
        panel_names = list(dict.fromkeys(str(a["panel"]) for a in base_data["analytes"]))
        base_data["panels"] = panel_names
        base_data["panel_ids"] = list(
            dict.fromkeys(
                _ANALYTE_KEY_TO_PANEL.get(str(a["gt_key"]).lower(), "cbc")
                for a in base_data["analytes"]
            )
        )
        return base_data

    prio_set = {
        str(k).strip().lower().removesuffix("_flag")
        for k in (priority_gt_keys or ())
        if str(k).strip()
    }

    # Gather unique analytes per requested panel so balanced truncation never drops a panel.
    panel_buckets: list[tuple[str, list[dict[str, Any]]]] = []
    seen_codes: set[str] = set()
    for pid in requested_panels:
        items_for_panel: list[dict[str, Any]] = []
        for item in CLINICAL_LAB_PANELS.get(pid, ()):
            code = str(item["code"]).upper()
            if code in seen_codes:
                continue
            seen_codes.add(code)
            items_for_panel.append(dict(item))
        if items_for_panel:
            panel_buckets.append((pid, items_for_panel))

    cap = max_analytes
    if n_analytes is not None:
        eff_target = max(4, int(n_analytes))
        if cap is not None:
            eff_target = min(cap, eff_target)
    else:
        eff_target = None

    total_avail = sum(len(b) for _, b in panel_buckets)
    limit = eff_target if eff_target is not None else (cap if cap is not None and total_avail > cap else total_avail)

    if total_avail <= limit:
        chosen_items: list[dict[str, Any]] = [
            item for _, bucket in panel_buckets for item in bucket
        ]
        # If caller explicitly asked for MORE analytes than the chosen panels hold, supplement cleanly.
        if eff_target is not None and len(chosen_items) < eff_target:
            for item in LAB_ANALYTE_CATALOG:
                code = str(item["code"]).upper()
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                chosen_items.append(dict(item))
                if len(chosen_items) >= eff_target:
                    break
    else:
        # Balanced quota allocation across ALL requested panels, keeping priority keys first.
        chosen_by_panel: list[list[dict[str, Any]]] = [[] for _ in panel_buckets]
        remaining_by_panel: list[list[dict[str, Any]]] = []
        for b_idx, (_, bucket) in enumerate(panel_buckets):
            prio_items = [it for it in bucket if f"analyte_{str(it['code']).lower()}" in prio_set]
            rest_items = [it for it in bucket if f"analyte_{str(it['code']).lower()}" not in prio_set]
            for it in prio_items:
                if sum(len(c) for c in chosen_by_panel) < limit:
                    chosen_by_panel[b_idx].append(it)
            remaining_by_panel.append(rest_items)
        # Round-robin across panels so every requested panel gets strong representation.
        progressed = True
        while sum(len(c) for c in chosen_by_panel) < limit and progressed:
            progressed = False
            for b_idx, rem in enumerate(remaining_by_panel):
                if rem and sum(len(c) for c in chosen_by_panel) < limit:
                    chosen_by_panel[b_idx].append(rem.pop(0))
                    progressed = True
        chosen_items = [it for group in chosen_by_panel for it in group]

    analytes: list[dict[str, Any]] = []
    for idx, item in enumerate(chosen_items):
        lo = float(item["lo"])
        hi = float(item["hi"])
        span = max(0.1, hi - lo)
        dec = int(item["dec"])
        floor_v = _clinical_floor_for_analyte(str(item["code"]), lo, hi, dec)
        roll = rng.random()
        if roll < 0.16:
            val = hi + rng.uniform(0.10 * span, 0.42 * span)
            flag = "H"
        elif roll < 0.28 and lo > floor_v + (10 ** (-dec) if dec > 0 else 1.0):
            low_span = min(0.32 * span, lo - floor_v)
            val = max(floor_v, lo - rng.uniform(0.15 * low_span, low_span))
            flag = "L"
        else:
            lo_eff = max(floor_v, lo + 0.06 * span)
            hi_eff = max(lo_eff, hi - 0.06 * span)
            val = rng.uniform(lo_eff, hi_eff)
            flag = "N"
        val_str = f"{val:.{dec}f}" if dec > 0 else f"{int(round(val))}"
        ref_str = (
            f"{lo:.{dec}f} - {hi:.{dec}f}"
            if dec > 0
            else f"{int(round(lo))} - {int(round(hi))}"
        )
        gt_key = f"analyte_{str(item['code']).lower()}"
        analytes.append(
            {
                "index": idx,
                "code": str(item["code"]),
                "gt_key": gt_key,
                "flag_gt_key": f"{gt_key}_flag",
                "name": str(item["name"]),
                "panel": str(item["panel"]),
                "value": val_str,
                "unit": str(item["unit"]),
                "reference_range": ref_str,
                "flag": flag,
                "is_abnormal": flag in ("H", "L"),
            }
        )

    abnormal_count = _enforce_clinical_analyte_floors(analytes, rng)
    panel_id_set = set(requested_panels)
    if panel_id_set == {"urinalysis"}:
        sample_type = "Midstream Clean-Catch Urine (Sterile Container)"
    elif panel_id_set == {"coagulation"}:
        sample_type = "Citrated Platelet-Poor Plasma (3.2% Sodium Citrate)"
    elif panel_id_set <= {"lipid", "thyroid", "kft", "lft", "vitamin", "inflammatory", "electrolytes"}:
        sample_type = "Serum (Fasting 10-12 Hours)"
    else:
        sample_type = base_data["sample_type"]

    lab_builtin_keys = frozenset(
        {
            "lab_name",
            "nabl_accreditation",
            "report_id",
            "patient_name",
            "uhid",
            "patient_age",
            "patient_sex",
            "sample_date",
            "report_date",
            "referring_doctor",
            "pathologist_name",
            "pathologist_reg_no",
            *(a["gt_key"] for a in analytes),
            *(a["flag_gt_key"] for a in analytes if a["is_abnormal"]),
        }
    )
    lab_aliases: dict[str, tuple[str, str]] = {
        a["flag_gt_key"]: ("string", str(a["flag"])) for a in analytes
    }
    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol="₹",
        builtin_gt_keys=lab_builtin_keys,
        builtin_aliases=lab_aliases,
    )
    out = dict(base_data)
    out["analytes"] = analytes
    out["abnormal_count"] = abnormal_count
    out["sample_type"] = sample_type
    out["custom_fields"] = custom_fields
    out["panels"] = list(dict.fromkeys(str(a["panel"]) for a in analytes))
    out["panel_ids"] = list(dict.fromkeys(requested_panels))
    return out


def _calibrate_invoice_scale_for_overwrite(
    data: dict[str, Any],
    target_grand: Decimal,
    *,
    family: str,
    rng: random.Random,
    target_field: str = "grand_total",
) -> dict[str, Any]:
    """Scale printed invoice lines near ``target_grand`` when pen overwrite targets ``grand_total`` or ``subtotal``.

    Prevents absurd 100x contradictions (e.g. tax exceeding overwritten grand_total or subtotal
    being 34x off from grand_total) while keeping the printed target strictly distinct
    (~4-8% higher/lower) with exact GST arithmetic.
    """
    cent = Decimal("0.01")
    if target_grand <= Decimal("0"):
        return data
    is_subtotal_target = str(target_field or "grand_total").strip().lower() == "subtotal"
    printed_anchor = _parse_override_decimal(
        data.get("subtotal") if is_subtotal_target else data.get("grand_total")
    )
    printed_tax = _parse_override_decimal(data.get("tax_amount"))
    if printed_anchor is None or printed_anchor <= Decimal("0"):
        return data
    rel_diff = abs(target_grand - printed_anchor) / printed_anchor
    tax_exceeds = (not is_subtotal_target) and printed_tax is not None and printed_tax >= target_grand
    if not tax_exceeds and rel_diff <= Decimal("0.30"):
        return data

    lines = data.get("lines")
    if not isinstance(lines, Sequence) or not lines:
        return data

    # Target printed anchor ~4-8% above target so handwritten override looks like
    # a realistic post-billing discount/rounding correction and tax never exceeds grand_total.
    bump = Decimal(str(round(rng.uniform(1.04, 1.08), 4)))
    desired_printed = (target_grand * bump).quantize(cent, rounding=ROUND_HALF_UP)
    scale = desired_printed / printed_anchor
    if scale <= Decimal("0"):
        return data

    out = dict(data)
    lines_copy = [dict(ln) for ln in lines]
    is_gst_doc = bool(family == "gst_invoice" or out.get("is_gst"))
    symbol = str(out.get("currency_symbol") or ("₹" if is_gst_doc else "$"))

    def _fmt(v: Decimal) -> str:
        return format_indian_currency(v) if is_gst_doc else format_money(v, symbol)

    if family == "gst_invoice":
        v_sc = str(out["vendor"]["state_code"])
        b_sc = str(out["buyer"]["state_code"])
        is_inter = bool(out.get("is_inter_state"))
        new_sub = Decimal("0.00")
        new_cgst = Decimal("0.00")
        new_sgst = Decimal("0.00")
        new_igst = Decimal("0.00")
        hsn_agg: dict[tuple[str, int], dict[str, Decimal]] = {}
        for ln in lines_copy:
            qty = max(1, int(ln.get("qty") or 1))
            old_up = Decimal(str(ln["unit_price"]))
            new_up = max(Decimal("1.00"), (old_up * scale).quantize(cent, rounding=ROUND_HALF_UP))
            taxable = (new_up * qty).quantize(cent, rounding=ROUND_HALF_UP)
            gst_rate = int(ln["gst_rate"])
            sp = compute_gst_split(taxable, gst_rate, v_sc, b_sc)
            line_cgst = sp["cgst"]
            line_sgst = sp["sgst"]
            if not is_inter and line_cgst > line_sgst and new_cgst > new_sgst:
                line_cgst, line_sgst = line_sgst, line_cgst
            ln["unit_price"] = new_up
            ln["unit_price_str"] = format_indian_currency(new_up)
            ln["taxable"] = taxable
            ln["taxable_str"] = format_indian_currency(taxable)
            ln["cgst"] = line_cgst
            ln["sgst"] = line_sgst
            ln["igst"] = sp["igst"]
            ln["line_gross"] = (taxable + sp["total_tax"]).quantize(cent, rounding=ROUND_HALF_UP)
            ln["line_gross_str"] = format_indian_currency(ln["line_gross"])
            new_sub += taxable
            new_cgst += line_cgst
            new_sgst += line_sgst
            new_igst += sp["igst"]
            hk = (str(ln["hsn"]), gst_rate)
            if hk not in hsn_agg:
                hsn_agg[hk] = {
                    "taxable": Decimal("0.00"),
                    "cgst": Decimal("0.00"),
                    "sgst": Decimal("0.00"),
                    "igst": Decimal("0.00"),
                    "total_tax": Decimal("0.00"),
                }
            hsn_agg[hk]["taxable"] += taxable
            hsn_agg[hk]["cgst"] += line_cgst
            hsn_agg[hk]["sgst"] += line_sgst
            hsn_agg[hk]["igst"] += sp["igst"]
            hsn_agg[hk]["total_tax"] += sp["total_tax"]
        new_tax = (new_cgst + new_sgst + new_igst).quantize(cent, rounding=ROUND_HALF_UP)
        is_rcm = str(out.get("reverse_charge", "")).strip().lower() in ("yes", "true", "1")
        new_grand = new_sub if is_rcm else (new_sub + new_tax).quantize(cent, rounding=ROUND_HALF_UP)
        # Ensure printed target stays strictly different from target_grand without recursing
        # with stale summary totals when target_grand is small (< ~₹25).
        check_anchor = new_sub if is_subtotal_target else new_grand
        if abs(check_anchor - target_grand) < Decimal("1.00") and lines_copy:
            ln0 = lines_copy[0]
            qty0 = max(1, int(ln0.get("qty") or 1))
            rate0 = int(ln0["gst_rate"])
            hk0 = (str(ln0["hsn"]), rate0)
            old_taxable0 = ln0["taxable"]
            old_cgst0 = ln0["cgst"]
            old_sgst0 = ln0["sgst"]
            old_igst0 = ln0["igst"]
            bumped_up = (ln0["unit_price"] + Decimal("50.00")).quantize(cent, rounding=ROUND_HALF_UP)
            new_taxable0 = (bumped_up * qty0).quantize(cent, rounding=ROUND_HALF_UP)
            sp0 = compute_gst_split(new_taxable0, rate0, v_sc, b_sc)
            ln0["unit_price"] = bumped_up
            ln0["unit_price_str"] = format_indian_currency(bumped_up)
            ln0["taxable"] = new_taxable0
            ln0["taxable_str"] = format_indian_currency(new_taxable0)
            ln0["cgst"] = sp0["cgst"]
            ln0["sgst"] = sp0["sgst"]
            ln0["igst"] = sp0["igst"]
            ln0["line_gross"] = (new_taxable0 + sp0["total_tax"]).quantize(cent, rounding=ROUND_HALF_UP)
            ln0["line_gross_str"] = format_indian_currency(ln0["line_gross"])
            new_sub = (new_sub - old_taxable0 + new_taxable0).quantize(cent, rounding=ROUND_HALF_UP)
            new_cgst = (new_cgst - old_cgst0 + sp0["cgst"]).quantize(cent, rounding=ROUND_HALF_UP)
            new_sgst = (new_sgst - old_sgst0 + sp0["sgst"]).quantize(cent, rounding=ROUND_HALF_UP)
            new_igst = (new_igst - old_igst0 + sp0["igst"]).quantize(cent, rounding=ROUND_HALF_UP)
            hsn_agg[hk0]["taxable"] += new_taxable0 - old_taxable0
            hsn_agg[hk0]["cgst"] += sp0["cgst"] - old_cgst0
            hsn_agg[hk0]["sgst"] += sp0["sgst"] - old_sgst0
            hsn_agg[hk0]["igst"] += sp0["igst"] - old_igst0
            hsn_agg[hk0]["total_tax"] += sp0["total_tax"] - (old_cgst0 + old_sgst0 + old_igst0)
            new_tax = (new_cgst + new_sgst + new_igst).quantize(cent, rounding=ROUND_HALF_UP)
            new_grand = new_sub if is_rcm else (new_sub + new_tax).quantize(cent, rounding=ROUND_HALF_UP)
        out["lines"] = lines_copy
        out["subtotal"] = new_sub
        out["subtotal_str"] = format_indian_currency(new_sub)
        out["cgst_total"] = new_cgst
        out["cgst_total_str"] = format_indian_currency(new_cgst)
        out["sgst_total"] = new_sgst
        out["sgst_total_str"] = format_indian_currency(new_sgst)
        out["igst_total"] = new_igst
        out["igst_total_str"] = format_indian_currency(new_igst)
        out["tax_amount"] = new_tax
        out["tax_amount_str"] = format_indian_currency(new_tax)
        out["grand_total"] = new_grand
        out["grand_total_str"] = format_indian_currency(new_grand)
        out["amount_in_words"] = amount_to_indian_words(new_grand)
        out["hsn_summary"] = [
            {
                "hsn": hc,
                "gst_rate": rp,
                "taxable": agg["taxable"],
                "taxable_str": format_indian_currency(agg["taxable"]),
                "cgst_rate": 0 if is_inter else rp / 2,
                "sgst_rate": 0 if is_inter else rp / 2,
                "igst_rate": rp if is_inter else 0,
                "cgst": agg["cgst"],
                "cgst_str": format_indian_currency(agg["cgst"]),
                "sgst": agg["sgst"],
                "sgst_str": format_indian_currency(agg["sgst"]),
                "igst": agg["igst"],
                "igst_str": format_indian_currency(agg["igst"]),
                "total_tax": agg["total_tax"],
                "total_tax_str": format_indian_currency(agg["total_tax"]),
            }
            for (hc, rp), agg in sorted(hsn_agg.items())
        ]
        return out

    # Single-page invoice (GST or non-GST)
    new_sub = Decimal("0.00")
    for ln in lines_copy:
        qty = max(1, int(ln.get("qty") or 1))
        old_up = Decimal(str(ln["unit_price"]))
        new_up = max(Decimal("1.00"), (old_up * scale).quantize(cent, rounding=ROUND_HALF_UP))
        lt = (new_up * qty).quantize(cent, rounding=ROUND_HALF_UP)
        ln["unit_price"] = new_up
        ln["unit_price_str"] = _fmt(new_up)
        ln["line_total"] = lt
        ln["line_total_str"] = _fmt(lt)
        new_sub += lt
    if out.get("is_gst"):
        sp = compute_gst_split(
            new_sub,
            Decimal(str(out["tax_rate_pct"])),
            str(out["vendor"]["state_code"]),
            str(out["buyer"]["state_code"]),
        )
        out["cgst_total"] = sp["cgst"]
        out["cgst_total_str"] = format_indian_currency(sp["cgst"])
        out["sgst_total"] = sp["sgst"]
        out["sgst_total_str"] = format_indian_currency(sp["sgst"])
        out["igst_total"] = sp["igst"]
        out["igst_total_str"] = format_indian_currency(sp["igst"])
        new_tax = sp["total_tax"]
    else:
        new_tax = (new_sub * Decimal(str(out["tax_rate_pct"])) / Decimal(100)).quantize(
            cent, rounding=ROUND_HALF_UP
        )
    is_rcm = bool(
        out.get("is_gst")
        and str(out.get("reverse_charge", "")).strip().lower() in ("yes", "true", "1")
    )
    new_grand = new_sub if is_rcm else (new_sub + new_tax).quantize(cent, rounding=ROUND_HALF_UP)
    out["lines"] = lines_copy
    out["subtotal"] = new_sub
    out["subtotal_str"] = _fmt(new_sub)
    out["tax_amount"] = new_tax
    out["tax_amount_str"] = _fmt(new_tax)
    out["grand_total"] = new_grand
    out["grand_total_str"] = _fmt(new_grand)
    return out


def _build_lab_report_html(
    data: dict[str, Any],
    variant: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...]]:
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    if variant == "lab_report_clinical_panel":
        accent, tint, body_role = "#0f766e", "#f0fdfa", "sans"
    elif variant == "lab_report_nabl_grid":
        accent, tint, body_role = "#1d4ed8", "#eff6ff", "sans"
    elif variant == "lab_report_test_hospital_serif":
        accent, tint, body_role = "#7c2d12", "#fff7ed", "serif"
    else:  # lab_report_test_compact_slate
        accent, tint, body_role = "#334155", "#f1f5f9", "serif"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role, "mono")
    )
    font_stack = f"'{css_names[body_role]}'"
    mono_stack = f"'{css_names['mono']}'"

    lab = data["lab"]
    # Display up to 28 analytes in a clean 1- or 2-column pathology panel grid so single-page never overflows.
    analytes = list(data["analytes"][:28])
    panel_names = list(dict.fromkeys(str(a["panel"]) for a in analytes))
    panel_subtitle = " · ".join(panel_names) if panel_names else "Clinical Pathology"
    use_single_col = len(analytes) <= 10
    if use_single_col:
        left_rows = analytes
        right_rows: list[dict[str, Any]] = []
    else:
        mid = (len(analytes) + 1) // 2
        left_rows = analytes[:mid]
        right_rows = analytes[mid:]

    def _render_subtable(rows: Sequence[dict[str, Any]], tbl_key: str) -> str:
        trs = []
        last_panel = ""
        for a in rows:
            if a["panel"] != last_panel:
                last_panel = a["panel"]
                trs.append(
                    f'<tr class="panel-hdr"><td colspan="5">{_esc(last_panel)}</td></tr>'
                )
            flag_cls = "flag-hi" if a["flag"] == "H" else ("flag-lo" if a["flag"] == "L" else "flag-ok")
            flag_txt = a["flag"] if a["is_abnormal"] else ""
            flag_key = str(a.get("flag_gt_key") or f"{a['gt_key']}_flag")
            flag_gt_attr = (
                f' data-gt="{_esc(flag_key)}" data-gt-role="field" data-gt-type="string"'
                if a["is_abnormal"]
                else f' data-gt="{_esc(flag_key)}" data-gt-role="flag_cell" data-gt-type="string"'
            )
            trs.append(
                "<tr>"
                f'<td class="aname">{_esc(a["name"])}</td>'
                f'<td class="aval {flag_cls}" data-gt="{_esc(a["gt_key"])}" data-gt-role="field" data-gt-type="decimal">{_esc(a["value"])}</td>'
                f'<td class="aflag {flag_cls}"{flag_gt_attr}>{_esc(flag_txt)}</td>'
                f'<td class="aunit">{_esc(a["unit"])}</td>'
                f'<td class="aref">{_esc(a["reference_range"])}</td>'
                "</tr>"
            )
        return (
            f'<table class="lab-tbl" data-gt="{tbl_key}" data-gt-role="table" data-gt-type="string">'
            "<thead><tr><th>Analyte</th><th>Result</th><th>Flg</th><th>Unit</th><th>Ref. Range</th></tr></thead>"
            f'<tbody>{"".join(trs)}</tbody></table>'
        )

    panels_markup = (
        f'<div class="panels-1col">{_render_subtable(left_rows, "blk_panel_left")}</div>'
        if use_single_col
        else (
            '<div class="panels-2col">'
            f'{_render_subtable(left_rows, "blk_panel_left")}'
            f'{_render_subtable(right_rows, "blk_panel_right")}'
            "</div>"
        )
    )

    css = font_css + f"""
body {{ font-family: {font_stack}; padding: 14px 18px; margin: 0; box-sizing: border-box; font-size: 10.5px; line-height: 1.28; }}
.report {{ box-sizing: border-box; min-height: calc(100vh - 28px); display: flex; flex-direction: column; border: 1.5px solid {accent}; padding: 14px 16px; background: #ffffff; }}
.lab-hdr {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2.5px solid {accent}; padding-bottom: 7px; margin-bottom: 8px; }}
.lab-title {{ font-size: 16px; font-weight: 700; color: {accent}; }}
.lab-panels-sub {{ font-size: 9.5px; color: #334155; font-weight: 600; margin-top: 2px; }}
.nabl-badge {{ font-family: {mono_stack}; font-size: 10px; background: {tint}; border: 1px solid {accent}; color: {accent}; padding: 3px 6px; font-weight: 700; }}
.pt-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 4px 12px; background: {tint}; border: 1px solid #cbd5e1; padding: 7px 10px; margin-bottom: 9px; font-size: 10.5px; }}
.panels-2col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; align-items: start; }}
.panels-1col {{ width: 100%; }}
table.lab-tbl {{ width: 100%; border-collapse: collapse; font-size: 9.4px; }}
table.lab-tbl th {{ background: {accent}; color: #ffffff; padding: 4px 4px; text-align: left; font-size: 9px; }}
table.lab-tbl td {{ border-bottom: 1px solid #e2e8f0; padding: 3.2px 4px; }}
.panels-1col table.lab-tbl {{ font-size: 10.5px; }}
.panels-1col table.lab-tbl td {{ padding: 6px 6px; }}
table.lab-tbl tr.panel-hdr td {{ background: {tint}; color: {accent}; font-weight: 700; border-top: 1px solid {accent}; font-size: 8.8px; padding: 3px 4px; }}
.panels-1col table.lab-tbl tr.panel-hdr td {{ font-size: 10px; padding: 5px 6px; }}
table.lab-tbl td.aval {{ font-family: {mono_stack}; font-weight: 700; text-align: right; white-space: nowrap; }}
table.lab-tbl td.aflag {{ font-weight: 700; text-align: center; width: 18px; }}
table.lab-tbl td.flag-hi {{ color: #b91c1c; }}
table.lab-tbl td.flag-lo {{ color: #1d4ed8; }}
table.lab-tbl td.aunit, table.lab-tbl td.aref {{ color: #475569; white-space: nowrap; font-size: 8.8px; }}
.sig-footer {{ margin-top: auto; display: flex; justify-content: space-between; align-items: flex-end; border-top: 1px solid #cbd5e1; padding-top: 8px; font-size: 10px; }}
"""
    body_html = (
        '<div class="report">'
        '<div class="lab-hdr">'
        '<div data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
        f'<div class="lab-title" data-gt="lab_name" data-gt-role="field" data-gt-type="string">{_esc(lab["name"])}</div>'
        f'<div>{_esc(lab["address"])}</div>'
        f'<div class="lab-panels-sub">Department of Clinical Pathology · {_esc(panel_subtitle)}</div>'
        "</div>"
        '<div style="text-align:right;" data-gt="blk_nabl" data-gt-role="text" data-gt-type="string">'
        f'<div class="nabl-badge">NABL: <span data-gt="nabl_accreditation" data-gt-role="field" data-gt-type="string">{_esc(data["nabl_accreditation"])}</span></div>'
        f'<div style="margin-top:3px;">Report ID: <strong data-gt="report_id" data-gt-role="field" data-gt-type="string">{_esc(data["report_id"])}</strong></div>'
        "</div>"
        "</div>"
        '<div class="pt-grid" data-gt="blk_patient" data-gt-role="text" data-gt-type="string">'
        f'<div>Patient: <strong data-gt="patient_name" data-gt-role="field" data-gt-type="string">{_esc(data["patient_name"])}</strong></div>'
        f'<div>UHID: <span data-gt="uhid" data-gt-role="field" data-gt-type="string">{_esc(data["uhid"])}</span></div>'
        f'<div>Age/Sex: <span data-gt="patient_age" data-gt-role="field" data-gt-type="int">{_esc(data["patient_age"])}</span> / <span data-gt="patient_sex" data-gt-role="field" data-gt-type="string">{_esc(data["patient_sex"])}</span></div>'
        f'<div>Collected: <span data-gt="sample_date" data-gt-role="field" data-gt-type="date">{_esc(data["sample_date"])}</span></div>'
        f'<div>Reported: <span data-gt="report_date" data-gt-role="field" data-gt-type="date">{_esc(data["report_date"])}</span></div>'
        f'<div>Ref. By: <span data-gt="referring_doctor" data-gt-role="field" data-gt-type="string">{_esc(data["referring_doctor"])}</span></div>'
        "</div>"
        f"{panels_markup}"
        f'{_render_custom_fields_table(data["custom_fields"])}'
        '<div class="sig-footer" data-gt="blk_footer" data-gt-role="caption" data-gt-type="string">'
        f'<div>Sample: {_esc(data["sample_type"])}. Flag H = High, L = Low vs Biological Reference Interval.</div>'
        '<div style="text-align:right;">'
        f'{_inline_seal_and_signature_svg(lab["name"], accent=accent)}'
        f'<div><strong data-gt="pathologist_name" data-gt-role="field" data-gt-type="string">{_esc(data["pathologist_name"])}</strong> (<span data-gt="pathologist_reg_no" data-gt-role="field" data-gt-type="string">{_esc(data["pathologist_reg_no"])}</span>)</div>'
        "</div>"
        "</div>"
        "</div>"
    )
    return (
        _wrap_html(title=f"Lab Report {data['report_id']}", css=css, body_html=body_html),
        920,
        1120,
        pinned_paths,
    )


# ---------------------------------------------------------------------------
# V2 Production-Grade Multi-Page A4 Templates (Tally/Zoho/SAP B1 GST Invoice,
# Multi-Page Bank Statement, Multi-Page Lab Report, Multi-Page Dense Forms)
# ---------------------------------------------------------------------------


def _build_gst_invoice_multipage_html(
    data: dict[str, Any],
    skin: str,
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
    target_page_count: int | None = None,
) -> tuple[str, int, int, tuple[str, ...], int]:
    """Build a 1–4 page A4 Indian GST Tax Invoice with Tally / Zoho / SAP B1 skin + Carried/Brought Forward rows."""
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    eff_skin = str(skin or "tally").strip().lower()
    if eff_skin in ("zoho", "invoice_gst_zoho"):
        accent, bg_band, border_col, body_role = "#0284c7", "#f0f9ff", "#cbd5e1", "sans"
        title_text = "TAX INVOICE"
        skin_tag = "ZOHO BOOKS"
    elif eff_skin in ("sap_b1", "sap", "invoice_gst_sap_b1"):
        accent, bg_band, border_col, body_role = "#334155", "#f1f5f9", "#94a3b8", "sans"
        title_text = "GST TAX INVOICE — ERP DOCUMENT"
        skin_tag = "SAP BUSINESS ONE"
    else:  # tally
        accent, bg_band, border_col, body_role = "#111827", "#f9fafb", "#111827", "serif"
        title_text = "TAX INVOICE"
        skin_tag = "TALLY PRIME"

    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role, "mono")
    )
    font_stack = f"'{css_names[body_role]}'"
    mono_stack = f"'{css_names['mono']}'"

    vendor = data["vendor"]
    buyer = data["buyer"]
    bank = data["bank"]
    qr_svg = render_qr_svg(data["qr_payload"], size_px=84)

    # Paginate line items across A4 pages; reserve final page space for HSN summary + bank + signature.
    lines_seq = data["lines"]
    n_rows = len(lines_seq)
    if target_page_count is not None and int(target_page_count) >= 1 and n_rows > 0:
        tp = max(1, min(4, int(target_page_count)))
        if tp == 1 or n_rows == 1:
            fp_rows, cp_rows, fm_rows = max(1, n_rows), max(1, n_rows), None
        elif tp == 2:
            final_rows = max(1, min(max(7, n_rows // 2), n_rows - 1))
            fp_rows = n_rows - final_rows
            cp_rows = final_rows
            fm_rows = final_rows
        elif n_rows < tp:
            fp_rows, cp_rows, fm_rows = 1, 1, 1
        else:
            final_rows = max(1, min(7, n_rows // tp))
            rem_rows = n_rows - final_rows
            mid_pages = tp - 2
            cp_rows = max(1, rem_rows // (mid_pages + 1))
            fp_rows = max(1, rem_rows - cp_rows * mid_pages)
            fm_rows = final_rows
        chunks = paginate_rows_with_subtotals(
            lines_seq,
            value_fn=lambda ln: ln["taxable"],
            first_page_rows=fp_rows,
            cont_page_rows=cp_rows,
            final_page_max_rows=fm_rows,
        )
    else:
        chunks = paginate_rows_with_subtotals(
            lines_seq,
            value_fn=lambda ln: ln["taxable"],
            first_page_rows=10,
            cont_page_rows=18,
            final_page_max_rows=7,
        )

    is_inter = bool(data["is_inter_state"])
    tax_col_hdr = "IGST %" if is_inter else "CGST+SGST"

    hsn_rows_html = "".join(
        "<tr>"
        f'<td class="mono">{_esc(h["hsn"])}</td>'
        f'<td class="num">{_esc(h["taxable_str"])}</td>'
        + (
            f'<td class="num">{h["igst_rate"]}%</td><td class="num">{_esc(h["igst_str"])}</td>'
            if is_inter
            else (
                f'<td class="num">{h["cgst_rate"]:g}%</td><td class="num">{_esc(h["cgst_str"])}</td>'
                f'<td class="num">{h["sgst_rate"]:g}%</td><td class="num">{_esc(h["sgst_str"])}</td>'
            )
        )
        + f'<td class="num">{_esc(h["total_tax_str"])}</td>'
        "</tr>"
        for h in data["hsn_summary"]
    )
    hsn_head = (
        "<tr><th>HSN/SAC</th><th class='num'>Taxable Value</th><th class='num'>IGST Rate</th><th class='num'>IGST Amt</th><th class='num'>Total Tax</th></tr>"
        if is_inter
        else "<tr><th>HSN/SAC</th><th class='num'>Taxable Value</th><th class='num'>CGST %</th><th class='num'>CGST Amt</th><th class='num'>SGST %</th><th class='num'>SGST Amt</th><th class='num'>Total Tax</th></tr>"
    )

    page_inners: list[str] = []
    for ch in chunks:
        rows_html: list[str] = []
        if ch.brought_forward is not None:
            bf_str = format_indian_currency(ch.brought_forward)
            rows_html.append(
                '<tr class="carry-row">'
                '<td colspan="6"><strong>Brought forward from previous page</strong></td>'
                f'<td class="num" data-gt="page_{ch.page_index}_brought_forward" data-gt-role="field" data-gt-type="currency">{_esc(bf_str)}</td>'
                "</tr>"
            )
        for ln in ch.rows:
            rate_lbl = ln.get("gst_rate_label") or (
                f"{ln['gst_rate']:g}%" if is_inter else f"{ln['gst_rate'] / 2:g}+{ln['gst_rate'] / 2:g}%"
            )
            rows_html.append(
                "<tr>"
                f'<td class="num">{ln["index"] + 1}</td>'
                f'<td>{_esc(ln["description"])}</td>'
                f'<td class="mono">{_esc(ln["hsn"])}</td>'
                f'<td class="num" data-gt="line_{ln["index"]}_qty" data-gt-role="field" data-gt-type="int">{ln["qty"]}</td>'
                f'<td class="num" data-gt="line_{ln["index"]}_unit_price" data-gt-role="field" data-gt-type="currency">{_esc(ln["unit_price_str"])}</td>'
                f'<td class="num">{rate_lbl}</td>'
                f'<td class="num" data-gt="line_{ln["index"]}_total" data-gt-role="field" data-gt-type="currency">{_esc(ln["taxable_str"])}</td>'
                "</tr>"
            )
        if ch.carried_forward is not None:
            cf_str = format_indian_currency(ch.carried_forward)
            rows_html.append(
                '<tr class="carry-row">'
                '<td colspan="6"><strong>Carried forward to next page</strong></td>'
                f'<td class="num" data-gt="page_{ch.page_index}_carried_forward" data-gt-role="field" data-gt-type="currency">{_esc(cf_str)}</td>'
                "</tr>"
            )

        if ch.is_first:
            header_html = (
                '<div class="inv-top">'
                '<div data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
                f'<div class="inv-title">{title_text}</div>'
                f'<div class="skin-sub">{skin_tag} · Original for Recipient · Page {ch.page_index + 1} of {ch.total_pages}</div>'
                "</div>"
                '<div class="qr-wrap" data-gt="blk_qr" data-gt-role="image" data-gt-type="string">'
                f"{qr_svg}"
                '<div class="qr-cap">e-Invoice Signed QR</div>'
                "</div>"
                "</div>"
                '<div class="irn-strip" data-gt="blk_irn" data-gt-role="text" data-gt-type="string">'
                f'<span><strong>IRN:</strong> <span class="mono" data-gt="irn" data-gt-role="field" data-gt-type="string">{_esc(data["irn"])}</span></span>'
                f'<span><strong>Ack No:</strong> <span class="mono" data-gt="ack_number" data-gt-role="field" data-gt-type="string">{_esc(data["ack_number"])}</span></span>'
                "</div>"
                '<div class="party-grid">'
                '<div class="pbox" data-gt="blk_vendor" data-gt-role="text" data-gt-type="string">'
                '<div class="plbl">Supplier (From)</div>'
                f'<div><strong data-gt="vendor_name" data-gt-role="field" data-gt-type="string">{_esc(vendor["name"])}</strong></div>'
                f'<div>{_esc(vendor["street"])}, {_esc(vendor["city_zip"])}</div>'
                f'<div>GSTIN: <strong class="mono" data-gt="vendor_gstin" data-gt-role="field" data-gt-type="string">{_esc(vendor["gstin"])}</strong> · State: {_esc(vendor["state"])} ({_esc(vendor["state_code"])})</div>'
                f'<div>Email: {_esc(vendor["email"])} · Ph: {_esc(vendor["phone"])}</div>'
                "</div>"
                '<div class="pbox" data-gt="blk_meta" data-gt-role="text" data-gt-type="string">'
                '<div class="meta-2col">'
                f'<div><span class="mlbl">Invoice No:</span> <strong data-gt="invoice_number" data-gt-role="field" data-gt-type="string">{_esc(data["invoice_number"])}</strong></div>'
                f'<div><span class="mlbl">Dated:</span> <strong data-gt="issue_date" data-gt-role="field" data-gt-type="date">{_esc(data["issue_date"])}</strong></div>'
                f'<div><span class="mlbl">Due Date:</span> <span data-gt="due_date" data-gt-role="field" data-gt-type="date">{_esc(data["due_date"])}</span></div>'
                f'<div><span class="mlbl">PO Number:</span> <span data-gt="po_number" data-gt-role="field" data-gt-type="string">{_esc(data["po_number"])}</span></div>'
                f'<div><span class="mlbl">e-Way Bill:</span> <span class="mono" data-gt="eway_bill" data-gt-role="field" data-gt-type="string">{_esc(data["eway_bill"])}</span></div>'
                f'<div><span class="mlbl">Reverse Charge:</span> <strong data-gt="reverse_charge" data-gt-role="field" data-gt-type="bool">{_esc(data["reverse_charge"])}</strong></div>'
                f'<div><span class="mlbl">Place of Supply:</span> <span data-gt="place_of_supply" data-gt-role="field" data-gt-type="string">{_esc(data["place_of_supply"])}</span></div>'
                f'<div><span class="mlbl">Terms:</span> <span>{_esc(data["payment_terms"])}</span></div>'
                "</div>"
                "</div>"
                "</div>"
                '<div class="pbox" style="margin-bottom:8px;" data-gt="blk_buyer" data-gt-role="text" data-gt-type="string">'
                '<div class="plbl">Buyer (Bill To &amp; Ship To)</div>'
                f'<div><strong data-gt="buyer_name" data-gt-role="field" data-gt-type="string">{_esc(buyer["name"])}</strong> — {_esc(buyer["street"])}, {_esc(buyer["city_zip"])}</div>'
                f'<div>Buyer GSTIN: <strong class="mono" data-gt="buyer_gstin" data-gt-role="field" data-gt-type="string">{_esc(buyer["gstin"])}</strong> · State: {_esc(buyer["state"])} ({_esc(buyer["state_code"])})</div>'
                "</div>"
            )
        else:
            header_html = (
                f'<div class="cont-hdr" data-gt="blk_cont_hdr_{ch.page_index}" data-gt-role="title" data-gt-type="string">'
                f'<span><strong>{_esc(vendor["name"])}</strong> — TAX INVOICE {_esc(data["invoice_number"])} (Continued)</span>'
                f'<span>Page {ch.page_index + 1} of {ch.total_pages}</span>'
                "</div>"
            )

        footer_html = ""
        if ch.is_last:
            is_rcm = str(data.get("reverse_charge", "")).strip().lower() in ("yes", "true", "1")
            tax_rows = (
                f'<tr><td>IGST</td><td class="num" data-gt="igst_total" data-gt-role="field" data-gt-type="currency">{_esc(data["igst_total_str"])}</td></tr>'
                if is_inter
                else (
                    f'<tr><td>CGST</td><td class="num" data-gt="cgst_total" data-gt-role="field" data-gt-type="currency">{_esc(data["cgst_total_str"])}</td></tr>'
                    f'<tr><td>SGST</td><td class="num" data-gt="sgst_total" data-gt-role="field" data-gt-type="currency">{_esc(data["sgst_total_str"])}</td></tr>'
                )
            )
            total_gst_lbl = "Total GST (RCM — Payable by Recipient)" if is_rcm else "Total GST"
            grand_total_lbl = "Grand Total Payable (INR)" if is_rcm else "Grand Total (INR)"
            footer_html = (
                '<div class="totals-row">'
                '<div class="words-box" data-gt="blk_words" data-gt-role="text" data-gt-type="string">'
                '<div class="plbl">Amount Chargeable (in Words)</div>'
                f'<div class="words-val" data-gt="amount_in_words" data-gt-role="field" data-gt-type="string">{_esc(data["amount_in_words"])}</div>'
                '<div class="bank-mini" style="margin-top:8px;">'
                '<div class="plbl">Company Bank Details</div>'
                f'<div>Bank: <strong data-gt="bank_name" data-gt-role="field" data-gt-type="string">{_esc(bank["name"])}</strong> ({_esc(bank["branch"])})</div>'
                f'<div>A/c No: <strong class="mono" data-gt="bank_account_no" data-gt-role="field" data-gt-type="string">{_esc(bank["account_number"])}</strong> · IFSC: <strong class="mono" data-gt="bank_ifsc" data-gt-role="field" data-gt-type="string">{_esc(bank["ifsc"])}</strong></div>'
                "</div>"
                "</div>"
                '<table class="tot-tbl" data-gt="blk_totals" data-gt-role="table" data-gt-type="string">'
                "<tbody>"
                f'<tr><td>Taxable Subtotal</td><td class="num" data-gt="subtotal" data-gt-role="field" data-gt-type="currency">{_esc(data["subtotal_str"])}</td></tr>'
                f"{tax_rows}"
                f'<tr><td>{total_gst_lbl}</td><td class="num" data-gt="tax_amount" data-gt-role="field" data-gt-type="currency">{_esc(data["tax_amount_str"])}</td></tr>'
                f'<tr class="grand"><td>{grand_total_lbl}</td><td class="num" data-gt="grand_total" data-gt-role="field" data-gt-type="currency">{_esc(data["grand_total_str"])}</td></tr>'
                "</tbody></table>"
                "</div>"
                '<div class="hsn-wrap">'
                '<div class="plbl">HSN / SAC Tax Summary</div>'
                '<table class="hsn-tbl" data-gt="blk_hsn_summary" data-gt-role="table" data-gt-type="string">'
                f"<thead>{hsn_head}</thead><tbody>{hsn_rows_html}</tbody>"
                "</table>"
                "</div>"
                '<div class="sign-row" data-gt="blk_footer" data-gt-role="caption" data-gt-type="string">'
                '<div><strong>Declaration:</strong> We declare that this invoice shows the actual price of the goods/services described and that all particulars are true and correct. Subject to local jurisdiction.</div>'
                '<div style="text-align:right;min-width:210px;">'
                f'<div style="font-size:9.5px;margin-bottom:2px;">For <strong>{_esc(vendor["name"])}</strong></div>'
                f'{_inline_seal_and_signature_svg(vendor["name"], accent=accent)}'
                '<div style="font-size:9px;color:#475569;">Authorized Signatory</div>'
                "</div>"
                "</div>"
            )
        else:
            footer_html = (
                f'<div class="cont-foot" data-gt="blk_cont_foot_{ch.page_index}" data-gt-role="caption" data-gt-type="string">'
                f'Continued on Page {ch.page_index + 2} of {ch.total_pages} · Invoice {_esc(data["invoice_number"])} · E. &amp; O.E.'
                "</div>"
            )

        page_inner = (
            '<div class="a4-pad">'
            f"{header_html}"
            f'<table class="gst-items" data-gt="blk_line_items_{ch.page_index}" data-gt-role="table" data-gt-type="string">'
            f'<thead><tr><th class="num">#</th><th>Description of Goods / Services</th><th>HSN/SAC</th><th class="num">Qty</th><th class="num">Rate</th><th class="num">{tax_col_hdr}</th><th class="num">Taxable Amt</th></tr></thead>'
            f'<tbody>{"".join(rows_html)}</tbody>'
            "</table>"
            f"{footer_html}"
            "</div>"
        )
        page_inners.append(page_inner)

    css = font_css + f"""
.a4-pad {{ font-family: {font_stack}; padding: 11mm 12mm; font-size: 9.8px; line-height: 1.32; height: 100%; display: flex; flex-direction: column; }}
.mono {{ font-family: {mono_stack}; font-size: 9px; }}
.inv-top {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2.5px solid {accent}; padding-bottom: 6px; margin-bottom: 6px; }}
.inv-title {{ font-size: 18px; font-weight: 700; color: {accent}; letter-spacing: 0.04em; }}
.skin-sub {{ font-size: 9px; color: #475569; margin-top: 2px; }}
.qr-wrap {{ text-align: center; }}
.qr-cap {{ font-size: 8px; color: #475569; }}
.irn-strip {{ display: flex; justify-content: space-between; background: {bg_band}; border: 1px solid {border_col}; padding: 4px 8px; margin-bottom: 7px; font-size: 8.5px; }}
.party-grid {{ display: grid; grid-template-columns: 1.05fr 1fr; gap: 8px; margin-bottom: 7px; }}
.pbox {{ border: 1px solid {border_col}; padding: 6px 8px; background: #ffffff; }}
.plbl {{ font-size: 8.5px; text-transform: uppercase; font-weight: 700; color: {accent}; letter-spacing: 0.04em; margin-bottom: 2px; }}
.meta-2col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 3px 8px; font-size: 9.2px; }}
.mlbl {{ color: #475569; }}
.cont-hdr {{ display: flex; justify-content: space-between; border-bottom: 2px solid {accent}; padding-bottom: 5px; margin-bottom: 8px; font-size: 10px; color: {accent}; }}
table.gst-items {{ width: 100%; border-collapse: collapse; margin-bottom: 8px; }}
table.gst-items th {{ background: {accent}; color: #ffffff; padding: 5px 5px; text-align: left; font-size: 9px; border: 1px solid {accent}; }}
table.gst-items td {{ border: 1px solid #cbd5e1; padding: 4.5px 5px; font-size: 9.2px; }}
table.gst-items tbody tr:nth-child(even) {{ background: {bg_band}; }}
table.gst-items tr.carry-row td {{ background: #fef3c7; font-weight: 700; border-top: 1.5px solid {accent}; border-bottom: 1.5px solid {accent}; }}
th.num, td.num {{ text-align: right; white-space: nowrap; }}
.totals-row {{ display: grid; grid-template-columns: 1.35fr 1fr; gap: 10px; margin-bottom: 8px; align-items: start; }}
.words-box {{ border: 1px solid {border_col}; padding: 6px 8px; background: {bg_band}; }}
.words-val {{ font-weight: 700; font-size: 9.6px; }}
table.tot-tbl {{ width: 100%; border-collapse: collapse; }}
table.tot-tbl td {{ border: 1px solid {border_col}; padding: 4.5px 7px; font-size: 9.6px; }}
table.tot-tbl tr.grand td {{ background: {accent}; color: #ffffff; font-weight: 700; font-size: 11px; }}
.hsn-wrap {{ margin-bottom: 8px; }}
table.hsn-tbl {{ width: 100%; border-collapse: collapse; font-size: 8.8px; }}
table.hsn-tbl th {{ background: {bg_band}; border: 1px solid {border_col}; padding: 3.5px 5px; text-align: left; color: {accent}; }}
table.hsn-tbl td {{ border: 1px solid #cbd5e1; padding: 3px 5px; }}
.sign-row {{ margin-top: auto; display: flex; justify-content: space-between; align-items: flex-end; gap: 14px; border-top: 1.5px solid {border_col}; padding-top: 6px; font-size: 8.6px; color: #334155; }}
.cont-foot {{ margin-top: auto; border-top: 1px dashed #94a3b8; padding-top: 5px; font-size: 8.8px; color: #475569; text-align: right; }}
"""
    html_doc = build_multipage_html(
        page_inners,
        title=f"GST Tax Invoice {data['invoice_number']}",
        css=css,
    )
    return html_doc, A4_CSS_WIDTH, A4_CSS_HEIGHT, pinned_paths, len(chunks)


def _build_dense_bank_statement_multipage_html(
    data: dict[str, Any],
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...], int]:
    """Build a 2–6 page A4 dense bank statement (30–90 txns) with per-page opening/closing & carry rows."""
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    accent, tint = "#1e3a8a", "#eff6ff"
    body_role = "serif" if bucket == "test" else "sans"
    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role, "mono")
    )
    font_stack = f"'{css_names[body_role]}'"
    mono_stack = f"'{css_names['mono']}'"

    bank = data["bank"]
    holder = data["holder"]
    use_inr = data.get("currency_code") == "INR"
    fmt_fn = format_indian_currency if use_inr else (lambda v: format_money(v, data.get("currency_symbol", "$")))

    chunks = paginate_rows_with_subtotals(
        data["transactions"],
        value_fn=lambda tx: tx["signed_delta"],
        first_page_rows=18,
        cont_page_rows=26,
        initial_total=data["opening_balance"],
    )

    page_inners: list[str] = []
    for ch in chunks:
        rows_html: list[str] = []
        if ch.brought_forward is not None:
            bf_str = fmt_fn(ch.brought_forward)
            rows_html.append(
                '<tr class="carry-row">'
                '<td colspan="5"><strong>Brought forward balance from previous page</strong></td>'
                f'<td class="num" data-gt="page_{ch.page_index}_brought_forward" data-gt-role="field" data-gt-type="currency">{_esc(bf_str)}</td>'
                "</tr>"
            )
        for tx in ch.rows:
            rows_html.append(
                "<tr>"
                f'<td class="mono">{_esc(tx["date"])}</td>'
                f'<td class="desc">{_esc(tx["description"])}</td>'
                f'<td class="mono">{_esc(tx["cheque_no"])}</td>'
                f'<td class="num">{_esc(tx["debit_str"])}</td>'
                f'<td class="num">{_esc(tx["credit_str"])}</td>'
                f'<td class="num" data-gt="tx_{tx["index"]}_balance" data-gt-role="field" data-gt-type="currency">{_esc(tx["balance_str"])}</td>'
                "</tr>"
            )
        if ch.carried_forward is not None:
            cf_str = fmt_fn(ch.carried_forward)
            rows_html.append(
                '<tr class="carry-row">'
                '<td colspan="5"><strong>Carried forward closing balance to next page</strong></td>'
                f'<td class="num" data-gt="page_{ch.page_index}_carried_forward" data-gt-role="field" data-gt-type="currency">{_esc(cf_str)}</td>'
                "</tr>"
            )

        if ch.is_first:
            hdr = (
                '<div class="bs-top">'
                '<div data-gt="blk_title" data-gt-role="title" data-gt-type="string">'
                f'<div class="bname" data-gt="bank_name" data-gt-role="field" data-gt-type="string">{_esc(bank["name"])}</div>'
                f'<div>{_esc(bank["branch"])} · IFSC: <strong class="mono" data-gt="bank_ifsc" data-gt-role="field" data-gt-type="string">{_esc(data["ifsc"])}</strong></div>'
                "</div>"
                '<div style="text-align:right;" data-gt="blk_stmt_id" data-gt-role="text" data-gt-type="string">'
                "<div><strong>STATEMENT OF ACCOUNT</strong></div>"
                f'<div>Statement ID: <strong data-gt="statement_id" data-gt-role="field" data-gt-type="string">{_esc(data["statement_id"])}</strong></div>'
                f'<div>Page {ch.page_index + 1} of {ch.total_pages}</div>'
                "</div>"
                "</div>"
                '<div class="bs-info">'
                '<div class="bpanel" data-gt="blk_holder" data-gt-role="text" data-gt-type="string">'
                f'<div><strong data-gt="account_holder" data-gt-role="field" data-gt-type="string">{_esc(holder["name"])}</strong></div>'
                f'<div>{_esc(holder["street"])}, {_esc(holder["city_zip"])}</div>'
                f'<div>Account No: <strong class="mono" data-gt="account_number" data-gt-role="field" data-gt-type="string">{_esc(data["account_number"])}</strong> · {_esc(data["account_type"])}</div>'
                "</div>"
                '<div class="bpanel" data-gt="blk_period" data-gt-role="text" data-gt-type="string">'
                f'<div>Period: <strong data-gt="period_start" data-gt-role="field" data-gt-type="date">{_esc(data["period_start"])}</strong> to <strong data-gt="period_end" data-gt-role="field" data-gt-type="date">{_esc(data["period_end"])}</strong></div>'
                f'<div>Currency: {_esc(data["currency_code"])} · Transactions: {len(data["transactions"])}</div>'
                "</div>"
                "</div>"
                '<div class="sum-strip" data-gt="blk_summary" data-gt-role="text" data-gt-type="string">'
                f'<div class="scard"><div class="slbl">Opening Balance</div><div class="sval" data-gt="opening_balance" data-gt-role="field" data-gt-type="currency">{_esc(data["opening_balance_str"])}</div></div>'
                f'<div class="scard"><div class="slbl">Total Credits</div><div class="sval" data-gt="total_credits" data-gt-role="field" data-gt-type="currency">{_esc(data["total_credits_str"])}</div></div>'
                f'<div class="scard"><div class="slbl">Total Debits</div><div class="sval" data-gt="total_debits" data-gt-role="field" data-gt-type="currency">{_esc(data["total_debits_str"])}</div></div>'
                f'<div class="scard"><div class="slbl">Closing Balance</div><div class="sval" data-gt="closing_balance" data-gt-role="field" data-gt-type="currency">{_esc(data["closing_balance_str"])}</div></div>'
                "</div>"
            )
        else:
            hdr = (
                f'<div class="bs-cont" data-gt="blk_cont_{ch.page_index}" data-gt-role="title" data-gt-type="string">'
                f'<span><strong>{_esc(bank["name"])}</strong> · A/c {_esc(data["account_number"])} · {_esc(holder["name"])}</span>'
                f'<span>Page {ch.page_index + 1} of {ch.total_pages}</span>'
                "</div>"
            )

        foot = (
            f'<div class="bs-foot" data-gt="blk_foot_{ch.page_index}" data-gt-role="caption" data-gt-type="string">'
            f'{"End of Statement — Closing Balance reconciled: " + _esc(data["closing_balance_str"]) if ch.is_last else f"Continued on Page {ch.page_index + 2} of {ch.total_pages}"} · Computer generated statement.'
            "</div>"
        )
        page_inners.append(
            '<div class="a4-bs">'
            f"{hdr}"
            f'<table class="bs-tbl" data-gt="blk_tx_{ch.page_index}" data-gt-role="table" data-gt-type="string">'
            '<thead><tr><th>Date</th><th>Narration / UPI / NEFT Ref</th><th>Chq No</th><th class="num">Debit</th><th class="num">Credit</th><th class="num">Balance</th></tr></thead>'
            f'<tbody>{"".join(rows_html)}</tbody>'
            "</table>"
            f"{foot}"
            "</div>"
        )

    css = font_css + f"""
.a4-bs {{ font-family: {font_stack}; padding: 10mm 11mm; font-size: 9.2px; line-height: 1.28; height: 100%; display: flex; flex-direction: column; }}
.mono {{ font-family: {mono_stack}; font-size: 8.4px; white-space: nowrap; }}
.bs-top {{ display: flex; justify-content: space-between; border-bottom: 2.5px solid {accent}; padding-bottom: 6px; margin-bottom: 7px; }}
.bname {{ font-size: 16px; font-weight: 700; color: {accent}; }}
.bs-info {{ display: grid; grid-template-columns: 1.3fr 1fr; gap: 8px; margin-bottom: 7px; }}
.bpanel {{ background: {tint}; border: 1px solid #cbd5e1; padding: 6px 8px; }}
.sum-strip {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; margin-bottom: 8px; }}
.scard {{ border: 1px solid #94a3b8; padding: 5px 7px; background: #ffffff; }}
.slbl {{ font-size: 8px; text-transform: uppercase; color: #475569; }}
.sval {{ font-size: 11px; font-weight: 700; color: {accent}; }}
.bs-cont {{ display: flex; justify-content: space-between; border-bottom: 2px solid {accent}; padding-bottom: 5px; margin-bottom: 7px; font-size: 9.5px; color: {accent}; }}
table.bs-tbl {{ width: 100%; border-collapse: collapse; }}
table.bs-tbl th {{ background: {accent}; color: #ffffff; padding: 4.5px 5px; text-align: left; font-size: 8.6px; }}
table.bs-tbl td {{ border-bottom: 1px solid #e2e8f0; padding: 3.8px 5px; font-size: 8.6px; }}
table.bs-tbl td.desc {{ max-width: 260px; }}
table.bs-tbl tr.carry-row td {{ background: #fef3c7; font-weight: 700; border-top: 1px solid {accent}; border-bottom: 1px solid {accent}; }}
th.num, td.num {{ text-align: right; white-space: nowrap; }}
.bs-foot {{ margin-top: auto; border-top: 1px solid #cbd5e1; padding-top: 5px; font-size: 8.5px; color: #475569; }}
"""
    html_doc = build_multipage_html(page_inners, title=f"Bank Statement {data['statement_id']}", css=css)
    return html_doc, A4_CSS_WIDTH, A4_CSS_HEIGHT, pinned_paths, len(chunks)


def _build_multipage_lab_report_html(
    data: dict[str, Any],
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...], int]:
    """Build a 1–3 page A4 clinical pathology lab report (25–60 analytes) with panels, flags & signature."""
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    accent, tint = ("#0f766e", "#f0fdfa") if bucket != "test" else ("#7c2d12", "#fff7ed")
    body_role = "serif" if bucket == "test" else "sans"
    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role, "mono")
    )
    font_stack = f"'{css_names[body_role]}'"
    mono_stack = f"'{css_names['mono']}'"

    lab = data["lab"]
    chunks = paginate_rows_with_subtotals(
        data["analytes"],
        value_fn=None,
        first_page_rows=22,
        cont_page_rows=26,
        final_page_max_rows=20,
    )

    page_inners: list[str] = []
    for ch in chunks:
        rows_html: list[str] = []
        last_panel = ""
        for a in ch.rows:
            if a["panel"] != last_panel:
                last_panel = a["panel"]
                rows_html.append(f'<tr class="panel-hdr"><td colspan="5">{_esc(last_panel)}</td></tr>')
            fcls = "flag-hi" if a["flag"] == "H" else ("flag-lo" if a["flag"] == "L" else "")
            flag_key = str(a.get("flag_gt_key") or f"{a['gt_key']}_flag")
            flag_badge = (
                f'<span class="fbadge {fcls}" data-gt="{_esc(flag_key)}" data-gt-role="field" data-gt-type="string">{_esc(a["flag"])}</span>'
                if a["is_abnormal"]
                else f'<span data-gt="{_esc(flag_key)}" data-gt-role="flag_cell" data-gt-type="string">Normal</span>'
            )
            rows_html.append(
                "<tr>"
                f'<td>{_esc(a["name"])}</td>'
                f'<td class="num {fcls}" data-gt="{_esc(a["gt_key"])}" data-gt-role="field" data-gt-type="decimal">{_esc(a["value"])}</td>'
                f'<td class="ctr">{flag_badge}</td>'
                f'<td class="mono">{_esc(a["unit"])}</td>'
                f'<td class="mono">{_esc(a["reference_range"])}</td>'
                "</tr>"
            )

        lab_gt_attr = ' data-gt="lab_name" data-gt-role="field" data-gt-type="string"' if ch.is_first else ""
        rep_gt_attr = ' data-gt="report_id" data-gt-role="field" data-gt-type="string"' if ch.is_first else ""
        hdr = (
            '<div class="lr-top">'
            f'<div data-gt="blk_title_{ch.page_index}" data-gt-role="title" data-gt-type="string">'
            f'<div class="lname"{lab_gt_attr}>{_esc(lab["name"])}</div>'
            f'<div>{_esc(lab["address"])} · NABL Accredited ({_esc(data["nabl_accreditation"])})</div>'
            "</div>"
            f'<div style="text-align:right;" data-gt="blk_report_meta_{ch.page_index}" data-gt-role="text" data-gt-type="string">'
            f'<div>Report ID: <strong{rep_gt_attr}>{_esc(data["report_id"])}</strong></div>'
            f'<div>Page {ch.page_index + 1} of {ch.total_pages}</div>'
            "</div>"
            "</div>"
        )
        if ch.is_first:
            hdr += (
                '<div class="lr-pt" data-gt="blk_patient" data-gt-role="text" data-gt-type="string">'
                f'<div>Patient: <strong data-gt="patient_name" data-gt-role="field" data-gt-type="string">{_esc(data["patient_name"])}</strong></div>'
                f'<div>UHID: <span data-gt="uhid" data-gt-role="field" data-gt-type="string">{_esc(data["uhid"])}</span></div>'
                f'<div>Age / Sex: <span data-gt="patient_age" data-gt-role="field" data-gt-type="int">{_esc(data["patient_age"])}</span> / <span data-gt="patient_sex" data-gt-role="field" data-gt-type="string">{_esc(data["patient_sex"])}</span></div>'
                f'<div>Sample Date: <span data-gt="sample_date" data-gt-role="field" data-gt-type="date">{_esc(data["sample_date"])}</span></div>'
                f'<div>Report Date: <span data-gt="report_date" data-gt-role="field" data-gt-type="date">{_esc(data["report_date"])}</span></div>'
                f'<div>Ref. Doctor: <span data-gt="referring_doctor" data-gt-role="field" data-gt-type="string">{_esc(data["referring_doctor"])}</span></div>'
                "</div>"
            )

        if ch.is_last:
            foot = (
                '<div class="lr-sig" data-gt="blk_footer" data-gt-role="caption" data-gt-type="string">'
                f'<div>Sample Matrix: {_esc(data["sample_type"])}. Automated Immunoassay &amp; Biochemistry Analyzer. Correlate clinically.</div>'
                '<div style="text-align:right;">'
                f'{_inline_seal_and_signature_svg(lab["name"], accent=accent)}'
                f'<div><strong data-gt="pathologist_name" data-gt-role="field" data-gt-type="string">{_esc(data["pathologist_name"])}</strong> · Reg: <span data-gt="pathologist_reg_no" data-gt-role="field" data-gt-type="string">{_esc(data["pathologist_reg_no"])}</span></div>'
                "</div>"
                "</div>"
            )
        else:
            foot = f'<div class="lr-cont">*** Continued on Page {ch.page_index + 2} of {ch.total_pages} ***</div>'

        page_inners.append(
            '<div class="a4-lr">'
            f"{hdr}"
            f'<table class="lr-tbl" data-gt="blk_analytes_{ch.page_index}" data-gt-role="table" data-gt-type="string">'
            '<thead><tr><th>Test / Analyte</th><th class="num">Observed Value</th><th class="ctr">Flag</th><th>Units</th><th>Biological Ref. Interval</th></tr></thead>'
            f'<tbody>{"".join(rows_html)}</tbody>'
            "</table>"
            f"{foot}"
            "</div>"
        )

    css = font_css + f"""
.a4-lr {{ font-family: {font_stack}; padding: 10mm 11mm; font-size: 9.4px; line-height: 1.3; height: 100%; display: flex; flex-direction: column; }}
.mono {{ font-family: {mono_stack}; font-size: 8.6px; }}
.lr-top {{ display: flex; justify-content: space-between; border-bottom: 2.5px solid {accent}; padding-bottom: 6px; margin-bottom: 7px; }}
.lname {{ font-size: 16px; font-weight: 700; color: {accent}; }}
.lr-pt {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 4px 10px; background: {tint}; border: 1px solid #cbd5e1; padding: 6px 8px; margin-bottom: 8px; }}
table.lr-tbl {{ width: 100%; border-collapse: collapse; }}
table.lr-tbl th {{ background: {accent}; color: #ffffff; padding: 4.5px 6px; text-align: left; font-size: 8.8px; }}
table.lr-tbl td {{ border-bottom: 1px solid #e2e8f0; padding: 3.8px 6px; font-size: 9px; }}
table.lr-tbl tr.panel-hdr td {{ background: {tint}; font-weight: 700; color: {accent}; border-top: 1px solid {accent}; font-size: 9px; }}
th.num, td.num {{ text-align: right; font-family: {mono_stack}; font-weight: 700; }}
th.ctr, td.ctr {{ text-align: center; }}
.flag-hi {{ color: #b91c1c; font-weight: 700; }}
.flag-lo {{ color: #1d4ed8; font-weight: 700; }}
.fbadge {{ padding: 1px 5px; border-radius: 3px; border: 1px solid currentColor; font-size: 8px; }}
.lr-sig {{ margin-top: auto; display: flex; justify-content: space-between; align-items: flex-end; border-top: 1.5px solid #cbd5e1; padding-top: 6px; font-size: 8.8px; }}
.lr-cont {{ margin-top: auto; text-align: center; font-size: 8.8px; color: #475569; border-top: 1px dashed #94a3b8; padding-top: 5px; }}
"""
    html_doc = build_multipage_html(page_inners, title=f"Clinical Lab Report {data['report_id']}", css=css)
    return html_doc, A4_CSS_WIDTH, A4_CSS_HEIGHT, pinned_paths, len(chunks)


def _build_multipage_dense_form_html(
    data: dict[str, Any],
    *,
    bucket: str,
    role_paths: Mapping[str, Path],
) -> tuple[str, int, int, tuple[str, ...], int]:
    """Build a 2–4 page A4 dense insurance / customs / KYC form (30+ fields, checkboxes, boxed cells, seal)."""
    css_names = _FONT_ROLE_CSS_NAMES[bucket]
    accent, tint = ("#1e40af", "#eff6ff") if data["form_kind"] != "customs_declaration" else ("#065f46", "#ecfdf5")
    body_role = "serif" if bucket == "test" else "sans"
    font_css, pinned_paths = _pinned_font_css(
        bucket=bucket, role_paths=role_paths, used_roles=(body_role, "mono")
    )
    font_stack = f"'{css_names[body_role]}'"
    mono_stack = f"'{css_names['mono']}'"

    fields_list = list(data["fields_list"])
    chunks = paginate_rows_with_subtotals(
        fields_list,
        value_fn=None,
        first_page_rows=18,
        cont_page_rows=20,
    )

    page_inners: list[str] = []
    for ch in chunks:
        cards: list[str] = []
        last_sec = ""
        for f in ch.rows:
            if f["section"] != last_sec:
                last_sec = f["section"]
                cards.append(f'<div class="fsec">{_esc(last_sec)}</div>')
            if f.get("checkbox"):
                checked = str(f["value"]).strip().lower() in ("yes", "true", "1")
                val_html = _checkbox_html(checked, gt_key=f["key"])
            elif f.get("boxed"):
                val_html = f'<span class="boxed-val" data-gt="{_esc(f["key"])}" data-gt-role="field" data-gt-type="{_esc(f["type"])}">{_esc(f["value"])}</span>'
            else:
                val_html = f'<span class="fval" data-gt="{_esc(f["key"])}" data-gt-role="field" data-gt-type="{_esc(f["type"])}">{_esc(f["value"])}</span>'
            cards.append(
                '<div class="fcard">'
                f'<span class="flbl">{_esc(f["label"])}</span>'
                f"{val_html}"
                "</div>"
            )

        hdr = (
            '<div class="df-hdr" data-gt="blk_title_' + str(ch.page_index) + '" data-gt-role="title" data-gt-type="string">'
            f'<div class="dtitle">{_esc(data["form_title"])}</div>'
            f'<div>Ref: <strong>{_esc(data["form_id"])}</strong> · Page {ch.page_index + 1} of {ch.total_pages}</div>'
            "</div>"
        )
        foot = (
            '<div class="df-sign" data-gt="blk_footer" data-gt-role="caption" data-gt-type="string">'
            '<div>I hereby declare that all particulars furnished in this form are true, complete, and supported by original documentary evidence.</div>'
            f'{_inline_seal_and_signature_svg(data["form_id"], accent=accent)}'
            "</div>"
            if ch.is_last
            else f'<div class="df-cont">Continued on Page {ch.page_index + 2} of {ch.total_pages} · Form {_esc(data["form_id"])}</div>'
        )
        page_inners.append(
            '<div class="a4-df">'
            f"{hdr}"
            f'<div class="fgrid" data-gt="blk_form_p{ch.page_index}" data-gt-role="text" data-gt-type="string">{"".join(cards)}</div>'
            f"{foot}"
            "</div>"
        )

    css = font_css + f"""
.a4-df {{ font-family: {font_stack}; padding: 10mm 11mm; font-size: 9.5px; line-height: 1.32; height: 100%; display: flex; flex-direction: column; }}
.df-hdr {{ display: flex; justify-content: space-between; align-items: center; background: {accent}; color: #ffffff; padding: 8px 12px; margin-bottom: 10px; }}
.dtitle {{ font-size: 13px; font-weight: 700; letter-spacing: 0.03em; }}
.fgrid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 6px 10px; }}
.fsec {{ grid-column: 1 / -1; font-size: 10px; font-weight: 700; text-transform: uppercase; color: {accent}; border-bottom: 1.5px solid {accent}; padding-bottom: 2px; margin-top: 6px; }}
.fcard {{ background: {tint}; border: 1px solid #cbd5e1; padding: 5px 8px; display: flex; flex-direction: column; gap: 2px; }}
.flbl {{ font-size: 8.4px; color: #475569; text-transform: uppercase; }}
.fval {{ font-size: 10.2px; font-weight: 700; color: #0f172a; }}
.boxed-val {{ font-family: {mono_stack}; font-size: 10.2px; font-weight: 700; letter-spacing: 0.14em; background: #ffffff; border: 1.5px solid {accent}; padding: 2px 6px; display: inline-block; }}
.cb-box {{ display: inline-block; width: 11px; height: 11px; border: 1.8px solid {accent}; vertical-align: middle; margin-right: 4px; position: relative; }}
.cb-box.cb-checked {{ background: {accent}; }}
.cb-box.cb-checked::after {{ content: ""; position: absolute; left: 2px; top: 0px; width: 3.5px; height: 6px; border: solid #ffffff; border-width: 0 1.8px 1.8px 0; transform: rotate(45deg); }}
.cb-val {{ font-weight: 700; }}
.df-sign {{ margin-top: auto; display: flex; justify-content: space-between; align-items: flex-end; border-top: 1.5px solid {accent}; padding-top: 7px; font-size: 8.8px; color: #334155; gap: 12px; }}
.df-cont {{ margin-top: auto; text-align: right; font-size: 8.8px; color: #475569; border-top: 1px dashed #94a3b8; padding-top: 5px; }}
"""
    html_doc = build_multipage_html(page_inners, title=f"{data['form_title']} {data['form_id']}", css=css)
    return html_doc, A4_CSS_WIDTH, A4_CSS_HEIGHT, pinned_paths, len(chunks)


def _coerce_optional_bool(raw: Any) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    norm = str(raw).strip().lower()
    if norm in ("true", "yes", "1", "y", "inter", "inter_state", "igst"):
        return True
    if norm in ("false", "no", "0", "n", "intra", "intra_state", "cgst", "cgst_sgst"):
        return False
    return None


def _coerce_optional_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def build_multipage_document_template(
    *,
    family: str,
    split: str = "train",
    seed: int = 0,
    skin: str | None = None,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
    font_paths: Sequence[str] = (),
    n_items: int | None = None,
    line_count: int | None = None,
    inter_state: bool | None = None,
    vendor_state_code: str | int | None = None,
    buyer_state_code: str | int | None = None,
    state_codes: Sequence[str | int] | Mapping[str, Any] | None = None,
    page_count: int | None = None,
    reverse_charge: bool | None = None,
    field_overrides: Mapping[str, Any] | None = None,
    panels: Any = None,
    panel_types: Any = None,
    brief: str | None = None,
    target_fields: Sequence[str] | None = None,
    grand_total_hint: Decimal | float | str | None = None,
    subtotal_hint: Decimal | float | str | None = None,
) -> RenderedTemplateSpec:
    """Build a production-grade multi-page A4 (``<section class="page">``) document template.

    Supported families:
      - ``"gst_invoice"`` / ``"invoice"`` (skins: ``"tally"``, ``"zoho"``, ``"sap_b1"``; 1–4 pages, 12–25 lines)
      - ``"bank_statement"`` (2–6 pages, 30–90 txns with carried/brought forward balances)
      - ``"lab_report"`` / ``"clinical_lab_report"`` (1–3 pages, 25–60 analytes)
      - ``"insurance_claim"`` / ``"customs_declaration"`` / ``"kyc_dossier"`` (2–4 pages, 30+ fields)
    """
    fam = str(family or "gst_invoice").strip().lower()
    bucket = _normalize_bucket(split)
    rng = random.Random(int(seed))
    role_paths = _resolve_pinned_font_roles("Latn", bucket, font_paths=font_paths)

    ovr = dict(field_overrides or {})
    eff_n_items = _coerce_optional_int(
        n_items if n_items is not None else (line_count if line_count is not None else (ovr.get("n_items") if ovr.get("n_items") is not None else ovr.get("line_count")))
    )
    eff_inter_state = (
        inter_state
        if inter_state is not None
        else _coerce_optional_bool(ovr.get("inter_state"))
    )
    eff_vendor_sc = (
        vendor_state_code
        if vendor_state_code is not None
        else (ovr.get("vendor_state_code") or ovr.get("supplier_state_code"))
    )
    eff_buyer_sc = (
        buyer_state_code
        if buyer_state_code is not None
        else ovr.get("buyer_state_code")
    )
    eff_state_codes = state_codes if state_codes is not None else ovr.get("state_codes")
    eff_page_count = _coerce_optional_int(
        page_count if page_count is not None else ovr.get("page_count")
    )
    eff_reverse_charge = (
        reverse_charge
        if reverse_charge is not None
        else _coerce_optional_bool(
            ovr.get("reverse_charge_bool")
            if ovr.get("reverse_charge_bool") is not None
            else ovr.get("reverse_charge")
        )
    )

    if fam in ("gst_invoice", "invoice"):
        eff_skin = str(skin or rng.choice(("tally", "zoho", "sap_b1"))).strip().lower()
        if eff_n_items is None and eff_page_count == 1:
            eff_n_items = 6
        data = sample_gst_invoice_data(
            rng,
            skin=eff_skin,
            n_lines=eff_n_items,
            inter_state=eff_inter_state,
            vendor_state_code=eff_vendor_sc,
            buyer_state_code=eff_buyer_sc,
            state_codes=eff_state_codes,
            reverse_charge=eff_reverse_charge,
            difficulty=difficulty,
            field_schema=field_schema,
        )
        if grand_total_hint is not None:
            parsed_hint = _parse_override_decimal(grand_total_hint)
            if parsed_hint is not None:
                data = _calibrate_invoice_scale_for_overwrite(
                    data, parsed_hint, family="gst_invoice", rng=rng, target_field="grand_total"
                )
        elif subtotal_hint is not None:
            parsed_sub_hint = _parse_override_decimal(subtotal_hint)
            if parsed_sub_hint is not None:
                data = _calibrate_invoice_scale_for_overwrite(
                    data, parsed_sub_hint, family="gst_invoice", rng=rng, target_field="subtotal"
                )
        data = _apply_field_overrides("gst_invoice", data, ovr or None)
        html_doc, w, h, pinned, n_pages = _build_gst_invoice_multipage_html(
            data,
            eff_skin,
            bucket=bucket,
            role_paths=role_paths,
            target_page_count=eff_page_count,
        )
        variant = f"invoice_gst_{eff_skin}" if not eff_skin.startswith("invoice_gst_") else eff_skin
        out_family = "invoice"
    elif fam == "bank_statement":
        data = sample_dense_bank_statement_data(
            rng, n_transactions=eff_n_items, difficulty=difficulty, field_schema=field_schema
        )
        data = _apply_field_overrides("bank_statement", data, ovr or None)
        html_doc, w, h, pinned, n_pages = _build_dense_bank_statement_multipage_html(
            data, bucket=bucket, role_paths=role_paths
        )
        variant = "bank_stmt_multipage_ledger"
        out_family = "bank_statement"
    elif fam in ("lab_report", "clinical_lab_report"):
        req_panels = resolve_lab_panels(
            panels=panels,
            panel_types=panel_types,
            brief=brief,
            template_family=family,
            field_overrides=ovr,
            field_schema=field_schema,
            target_fields=target_fields,
        )
        prio_keys = [
            *ovr.keys(),
            *(field_schema or {}).keys(),
            *(target_fields or ()),
            *_extract_brief_priority_analyte_keys(brief),
        ]
        data = _sample_panel_selected_lab_data(
            rng,
            requested_panels=req_panels,
            n_analytes=eff_n_items if eff_n_items is not None else 26,
            max_analytes=None,
            difficulty=difficulty,
            field_schema=field_schema,
            priority_gt_keys=prio_keys,
        )
        data = _apply_field_overrides("lab_report", data, ovr or None)
        html_doc, w, h, pinned, n_pages = _build_multipage_lab_report_html(
            data, bucket=bucket, role_paths=role_paths
        )
        variant = "lab_report_multipage_clinical"
        out_family = "lab_report"
    elif fam in ("insurance_claim", "customs_declaration", "customs_form", "kyc_dossier", "kyc_form"):
        form_kind = "customs_declaration" if "customs" in fam else "insurance_claim"
        data = sample_dense_form_data(
            rng, form_kind=form_kind, difficulty=difficulty, field_schema=field_schema
        )
        data = _apply_field_overrides("kyc_form", data, ovr or None)
        html_doc, w, h, pinned, n_pages = _build_multipage_dense_form_html(
            data, bucket=bucket, role_paths=role_paths
        )
        variant = f"{form_kind}_multipage"
        out_family = "kyc_form"
    else:
        raise ValueError(f"unsupported multipage document family {family!r}")

    _assert_unique_data_gt_per_page(html_doc, family=out_family, variant=variant)
    data = {**data, "is_multipage": True, "page_count": n_pages}
    return RenderedTemplateSpec(
        family=out_family,
        variant=variant,
        split=split,
        language="en",
        script="Latn",
        difficulty=difficulty,
        html=html_doc,
        width=w,
        height=h,
        data=data,
        custom_field_keys=tuple(cf.key for cf in data.get("custom_fields", ())),
        font_paths=pinned,
    )


def build_document_template(
    *,
    family: str,
    split: str,
    seed: int,
    language: str = "en",
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
    katex_dir: str | Path | None = None,
    font_paths: Sequence[str] = (),
    template_variant: str | None = None,
    field_overrides: Mapping[str, Any] | None = None,
    n_items: int | None = None,
    line_count: int | None = None,
    inter_state: bool | None = None,
    vendor_state_code: str | int | None = None,
    buyer_state_code: str | int | None = None,
    state_codes: Sequence[str | int] | Mapping[str, Any] | None = None,
    page_count: int | None = None,
    reverse_charge: bool | None = None,
    panels: Any = None,
    panel_types: Any = None,
    brief: str | None = None,
    target_fields: Sequence[str] | None = None,
    grand_total_hint: Decimal | float | str | None = None,
    subtotal_hint: Decimal | float | str | None = None,
) -> RenderedTemplateSpec:
    """Build a complete, 100% offline HTML document for ``family`` and ``split``."""
    if family not in DOCUMENT_FAMILIES:
        raise ValueError(f"unsupported document family {family!r}; expected one of {DOCUMENT_FAMILIES}")

    bucket = _normalize_bucket(split)
    rng = random.Random(int(seed))
    v2_vars = V2_MULTIPAGE_VARIANTS.get(family, ())
    if template_variant is not None and str(template_variant).strip():
        cand_var = str(template_variant).strip()
        all_vars = (
            *TEMPLATE_VARIANTS_BY_FAMILY[family]["train_validation"],
            *TEMPLATE_VARIANTS_BY_FAMILY[family]["test"],
            *v2_vars,
        )
        if cand_var not in all_vars:
            raise ValueError(
                f"unknown template_variant {cand_var!r} for family {family!r}; expected one of {all_vars}"
            )
        variant = cand_var
        if variant in v2_vars:
            skin_arg = variant.removeprefix("invoice_gst_") if variant.startswith("invoice_gst_") else None
            mp_family = (
                "customs_declaration"
                if "customs" in variant
                else ("insurance_claim" if "insurance" in variant else family)
            )
            return build_multipage_document_template(
                family=mp_family,
                split=split,
                seed=seed,
                skin=skin_arg,
                difficulty=difficulty,
                field_schema=field_schema,
                font_paths=font_paths,
                n_items=n_items,
                line_count=line_count,
                inter_state=inter_state,
                vendor_state_code=vendor_state_code,
                buyer_state_code=buyer_state_code,
                state_codes=state_codes,
                page_count=page_count,
                reverse_charge=reverse_charge,
                field_overrides=field_overrides,
                panels=panels,
                panel_types=panel_types,
                brief=brief,
                target_fields=target_fields,
                grand_total_hint=grand_total_hint,
                subtotal_hint=subtotal_hint,
            )
    else:
        variant = select_template_variant(family, split, rng)
    eff_diff = difficulty if difficulty in ("easy", "medium", "hard") else rng.choice(("easy", "medium", "hard"))
    lang = normalize_language_code(language)
    katex_used = False
    latex_exprs: tuple[str, ...] = ()

    if family == "indic_letter":
        data = sample_indic_letter_data(
            rng, split=split, language=lang, difficulty=eff_diff, field_schema=field_schema
        )
        data = _apply_field_overrides(family, data, field_overrides)
        lang = data["language"]
        script = str(data["script"])
        role_paths = _resolve_pinned_font_roles(script, bucket, font_paths=font_paths)
        html_doc, width, height, pinned_paths = _build_indic_letter_html(
            data, variant, bucket=bucket, role_paths=role_paths
        )
    else:
        script = script_for_language(lang)
        role_paths = _resolve_pinned_font_roles("Latn", bucket, font_paths=font_paths)
        if family == "invoice":
            ovr_keys = {str(k).strip().lower() for k in (field_overrides or ())}
            ovr_dict = dict(field_overrides or {})
            eff_rcm = (
                reverse_charge
                if reverse_charge is not None
                else _coerce_optional_bool(
                    ovr_dict.get("reverse_charge_bool")
                    if ovr_dict.get("reverse_charge_bool") is not None
                    else ovr_dict.get("reverse_charge")
                )
            )
            gst_hint = bool(ovr_keys & _GST_OVERRIDE_SIGNAL_KEYS) or (
                inter_state is not None
                or vendor_state_code is not None
                or buyer_state_code is not None
                or state_codes is not None
                or eff_rcm is True
            )
            eff_n = _coerce_optional_int(
                n_items if n_items is not None else (line_count if line_count is not None else (ovr_dict.get("n_items") if ovr_dict.get("n_items") is not None else ovr_dict.get("line_count")))
            )
            eff_inter = (
                inter_state
                if inter_state is not None
                else _coerce_optional_bool(ovr_dict.get("inter_state"))
            )
            data = sample_invoice_data(
                rng,
                difficulty=eff_diff,
                field_schema=field_schema,
                is_gst=True if gst_hint else None,
                inter_state=eff_inter,
                vendor_state_code=vendor_state_code or ovr_dict.get("vendor_state_code") or ovr_dict.get("supplier_state_code"),
                buyer_state_code=buyer_state_code or ovr_dict.get("buyer_state_code"),
                state_codes=state_codes if state_codes is not None else ovr_dict.get("state_codes"),
                reverse_charge=eff_rcm,
                n_items=eff_n,
            )
            if grand_total_hint is not None:
                parsed_hint = _parse_override_decimal(grand_total_hint)
                if parsed_hint is not None:
                    data = _calibrate_invoice_scale_for_overwrite(
                        data, parsed_hint, family="invoice", rng=rng, target_field="grand_total"
                    )
            elif subtotal_hint is not None:
                parsed_sub_hint = _parse_override_decimal(subtotal_hint)
                if parsed_sub_hint is not None:
                    data = _calibrate_invoice_scale_for_overwrite(
                        data, parsed_sub_hint, family="invoice", rng=rng, target_field="subtotal"
                    )
            data = _apply_field_overrides(family, data, field_overrides)
            html_doc, width, height, pinned_paths = _build_invoice_html(
                data, variant, bucket=bucket, role_paths=role_paths
            )
        elif family == "receipt":
            data = sample_receipt_data(rng, difficulty=eff_diff, field_schema=field_schema)
            data = _apply_field_overrides(family, data, field_overrides)
            html_doc, width, height, pinned_paths = _build_receipt_html(
                data, variant, bucket=bucket, role_paths=role_paths
            )
        elif family == "table":
            data = sample_table_data(rng, difficulty=eff_diff, field_schema=field_schema)
            data = _apply_field_overrides(family, data, field_overrides)
            html_doc, width, height, pinned_paths = _build_table_html(
                data, variant, bucket=bucket, role_paths=role_paths
            )
        elif family == "kyc_form":
            data = sample_kyc_form_data(rng, difficulty=eff_diff, field_schema=field_schema)
            data = _apply_field_overrides(family, data, field_overrides)
            html_doc, width, height, pinned_paths = _build_kyc_form_html(
                data, variant, bucket=bucket, role_paths=role_paths
            )
        elif family == "article":
            data = sample_article_data(
                rng, split=split, difficulty=eff_diff, field_schema=field_schema
            )
            data = _apply_field_overrides(family, data, field_overrides)
            html_doc, width, height, pinned_paths = _build_article_html(
                data, variant, bucket=bucket, role_paths=role_paths
            )
        elif family == "bank_statement":
            data = sample_bank_statement_data(rng, difficulty=eff_diff, field_schema=field_schema)
            data = _apply_field_overrides(family, data, field_overrides)
            html_doc, width, height, pinned_paths = _build_bank_statement_html(
                data, variant, bucket=bucket, role_paths=role_paths
            )
        elif family == "lab_report":
            ovr_dict = dict(field_overrides or {})
            eff_n_lab = _coerce_optional_int(
                n_items if n_items is not None else (line_count if line_count is not None else ovr_dict.get("n_items"))
            )
            req_panels = resolve_lab_panels(
                panels=panels,
                panel_types=panel_types,
                brief=brief,
                template_family=template_variant or family,
                field_overrides=ovr_dict,
                field_schema=field_schema,
                target_fields=target_fields,
            )
            prio_keys = [
                *ovr_dict.keys(),
                *(field_schema or {}).keys(),
                *(target_fields or ()),
                *_extract_brief_priority_analyte_keys(brief),
            ]
            data = _sample_panel_selected_lab_data(
                rng,
                requested_panels=req_panels,
                n_analytes=eff_n_lab if req_panels else (eff_n_lab or 26),
                max_analytes=28,
                difficulty=eff_diff,
                field_schema=field_schema,
                priority_gt_keys=prio_keys,
            )
            data = _apply_field_overrides(family, data, field_overrides)
            html_doc, width, height, pinned_paths = _build_lab_report_html(
                data, variant, bucket=bucket, role_paths=role_paths
            )
        else:  # latex_sheet
            data = sample_latex_sheet_data(
                rng, split=split, difficulty=eff_diff, field_schema=field_schema
            )
            data = _apply_field_overrides(family, data, field_overrides)
            html_doc, width, height, katex_used, pinned_paths = _build_latex_sheet_html(
                data, variant, bucket=bucket, role_paths=role_paths, katex_dir=katex_dir
            )
            latex_exprs = tuple(data["expressions"])

    _assert_unique_data_gt_per_page(html_doc, family=family, variant=variant)
    custom_keys = tuple(cf.key for cf in data.get("custom_fields", ()))
    return RenderedTemplateSpec(
        family=family,
        variant=variant,
        split=split,
        language=lang,
        script=str(script),
        difficulty=eff_diff,
        html=html_doc,
        width=width,
        height=height,
        data=data,
        custom_field_keys=custom_keys,
        latex_expressions=latex_exprs,
        katex_used=katex_used,
        font_paths=pinned_paths,
    )


__all__ = [
    "CLINICAL_LAB_PANELS",
    "DOCUMENT_FAMILIES",
    "TEMPLATE_VARIANTS_BY_FAMILY",
    "V2_MULTIPAGE_VARIANTS",
    "RenderedTemplateSpec",
    "build_document_template",
    "build_multipage_document_template",
    "is_non_document_decision_key",
    "prepare_custom_document_html",
    "resolve_lab_panels",
    "resolve_pinned_font_paths",
    "select_template_variant",
]
