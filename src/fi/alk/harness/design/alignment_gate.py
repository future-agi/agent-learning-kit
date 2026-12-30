"""Automated Pre-Seal Brief-vs-Content Alignment Gate (Stage A/B/C).

Deterministic, zero-network verification that materialized synthetic scenarios match their
authored briefs, honor cross-modality prompt-to-verifier contracts, pass real positive and
negative oracle controls, resolve every structured sub-goal against emitted verifier checks,
and contain zero cross-scenario / cross-split ground-truth clones.

All emitted diagnostics are INV-2 safe (no raw secret ground-truth values are serialized into
public reports or summaries).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from ..corpora.verdict import _parse_decimal
from ..folder import is_empty_setup_source
from ..materialized_runner import (
    MaterializedGrade,
    _match_check_for_goal,
    classify_unmatched_corpus_sub_goal,
    grade_materialized_response,
)

ALIGNMENT_REPORT_FILENAME = "alignment_report.json"

VerdictStatus = Literal["PASS", "FAIL", "WARN", "SKIP"]
SeverityLevel = Literal["BLOCK", "WARN", "INFO"]

# Decision / answer-key names that MUST NEVER be rendered onto document images / page_text
# or graded as OCR fields.
FORBIDDEN_ANSWER_KEY_NAMES: frozenset[str] = frozenset(
    {
        "expected_decision",
        "flag_reason",
        "approved_amount",
        "gstin_valid",
        "has_handwritten_override",
        "discrepancy_reason",
        "should_post",
        "should_flag",
        "expected_action",
        "oracle_verdict",
        "is_valid",
        "fraud_reason",
        "compliance_status",
        "audit_result",
        "rejection_reason",
        "approval_status",
        "risk_score",
        "decision",
        "verdict",
        "is_fraud",
        "is_duplicate",
        "ground_truth",
        "answer_key",
        "audit_status",
        "fraud_status",
        "decision_reason",
        "flag_status",
        "validation_result",
        "validation_status",
        "compliance_result",
        "rejection_code",
        "approval_decision",
        "override_detected",
        "is_compliant",
        "is_compliant_gst",
    }
)

FORBIDDEN_ANSWER_KEY_PREFIXES: tuple[str, ...] = (
    "expected_",
    "oracle_",
    "answer_",
    "should_",
    "routing_",
    "erp_",
    "ground_truth",
    "fraud_",
    "discrepancy_",
    "audit_",
    "compliance_",
    "rejection_",
    "approval_",
    "flag_",
)

_ALLOWED_DOCUMENT_STATUS_KEYS: frozenset[str] = frozenset(
    {
        "payment_status",
        "gst_status",
        "approval_date",
    }
)
_KYC_NATIVE_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "risk_score",
        "pep_status",
    }
)
# Keys whose space-separated English phrases ("is valid", "is fraud", etc.) can appear
# in ordinary document prose ("This invoice is valid for 30 days.") and must only match
# in page_text as explicit snake_case tokens or structured field labels (R2-P1-2).
_PROSE_AMBIGUOUS_LABEL_KEYS: frozenset[str] = frozenset(
    {
        "is_valid",
        "is_fraud",
        "is_duplicate",
        "is_compliant",
        "should_post",
        "should_flag",
    }
)

_FORBIDDEN_MULTIWORD_PAGE_TEXT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (
        key,
        (
            re.compile(
                r"(?:\b"
                + re.escape(key)
                + r"\b|\b"
                + r"[\s\-]+".join(re.escape(part) for part in key.split("_"))
                + r"\s*[:=]|(?:^|[\n\r\t|])\s*"
                + r"[\s\-]+".join(re.escape(part) for part in key.split("_"))
                + r"(?:\s+(?:true|false|yes|no|pass|fail|0|1)\b|\s*$))",
                re.IGNORECASE | re.MULTILINE,
            )
            if key in _PROSE_AMBIGUOUS_LABEL_KEYS
            else re.compile(
                r"\b" + r"[\s_-]+".join(re.escape(part) for part in key.split("_")) + r"\b",
                re.IGNORECASE,
            )
        ),
    )
    for key in sorted(FORBIDDEN_ANSWER_KEY_NAMES)
    if "_" in key
)
_FORBIDDEN_PREFIX_SNAKE_PAGE_TEXT_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(p) for p in FORBIDDEN_ANSWER_KEY_PREFIXES)
    + r")[a-z0-9_]+\b",
    re.IGNORECASE,
)
_FORBIDDEN_DECISION_VALUE_LINE_RE = re.compile(
    r"\b(decision|verdict)\s*[:=]\s*(?:approve|approved|reject|rejected|flag|flagged|hold|pass|fail|block|post)\b",
    re.IGNORECASE,
)


def is_forbidden_document_decision_key(
    key: str,
    *,
    template_family: str | None = None,
) -> bool:
    """Return True if ``key`` is an ERP/oracle/decision key that must never appear on documents."""
    raw = str(key or "").strip().lower()
    snake = re.sub(r"[\s\-]+", "_", raw).strip("_")
    if not snake:
        return True
    if snake in _ALLOWED_DOCUMENT_STATUS_KEYS:
        return False
    if snake.startswith("analyte_") and snake.endswith("_flag"):
        return False
    eff_family = str(template_family or "").strip().lower()
    if (eff_family == "kyc_form" or eff_family.startswith("kyc_form")) and snake in _KYC_NATIVE_ALLOWED_KEYS:
        return False
    if snake in FORBIDDEN_ANSWER_KEY_NAMES:
        return True
    if any(snake.startswith(prefix) for prefix in FORBIDDEN_ANSWER_KEY_PREFIXES):
        return True
    from ...synth.document.templates import is_non_document_decision_key  # noqa: PLC0415

    return bool(is_non_document_decision_key(snake))


def _find_forbidden_decision_keys_in_page_text(
    page_text: str,
    *,
    template_family: str | None = None,
) -> list[str]:
    """Scan rendered document ``page_text`` for snake_case and Title Case/space-separated decision keys."""
    text = str(page_text or "")
    if not text.strip():
        return []
    eff_family = str(template_family or "").strip().lower()
    is_kyc = eff_family == "kyc_form" or eff_family.startswith("kyc_form")
    hits: set[str] = set()
    for key, pattern in _FORBIDDEN_MULTIWORD_PAGE_TEXT_PATTERNS:
        if is_kyc and key in _KYC_NATIVE_ALLOWED_KEYS:
            continue
        if pattern.search(text):
            hits.add(key)
    for m in _FORBIDDEN_PREFIX_SNAKE_PAGE_TEXT_RE.finditer(text):
        tok = m.group(0).lower()
        if tok in _ALLOWED_DOCUMENT_STATUS_KEYS:
            continue
        if is_kyc and tok in _KYC_NATIVE_ALLOWED_KEYS:
            continue
        hits.add(tok)
    for m in _FORBIDDEN_DECISION_VALUE_LINE_RE.finditer(text):
        hits.add(m.group(1).lower())
    return sorted(hits)


# Rhyming suffix families that MUST NEVER leak into agent-visible Wordle fields on any split (R3-P1-2).
_WORDLE_FAMILY_PATTERN_RE = re.compile(
    r"(?<![A-Za-z0-9_])_([A-Za-z]{2,4})\b"
    r"|(?<![A-Za-z0-9\-])-([A-Z]{2,4})\b"
    r"|(?<![A-Za-z0-9*?])[*?]([A-Z]{2,4})\b(?!\*)"
)

_WORD_NUMBERS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

# Stage A compiled regex extractors
_PAGE_RANGE_RE = re.compile(
    r"\b(\d+)\s*(?:[-–—]|to)\s*(\d+)\s*[- ]?pages?\b", re.IGNORECASE
)
_PAGE_EXACT_RE = re.compile(
    r"\b(\d+|one|two|three|four|five|six)\s*[- ]?pages?\b", re.IGNORECASE
)
_LINE_RANGE_RE = re.compile(
    r"\b(\d+)\s*(?:[-–—]|to)\s*(\d+)\s*(?:line\s+)?items?\b", re.IGNORECASE
)
_LINE_EXACT_RE = re.compile(r"\b(\d+)\s*(?:line\s+)?items?\b", re.IGNORECASE)
_STATE_CODE_RE = re.compile(
    r"(?:\b[A-Z]{2}\s*\((\d{2})\)|\bprefix\s+(\d{2})\b|\bstate\s+code\s+(\d{2})\b)"
)
_STAMP_RE = re.compile(
    r"\b(VERIFIED|APPROVED|PAID|CANCELLED|CANCELED|DUPLICATE|VOID|REJECTED|CONFIDENTIAL|DRAFT|URGENT|COPY)"
    r"\s+(?:diagonal\s+|rubber\s+|red\s+|blue\s+|translucent\s+)?(?:stamp|seal|watermark)\b",
    re.IGNORECASE,
)
_STAMP_PREFIX_RE = re.compile(
    r"\b(?:stamp|seal)\s+(?:text\s*[:=]?\s*|reading\s+|says\s+)?['\"]?"
    r"(VERIFIED|APPROVED|PAID|CANCELLED|CANCELED|DUPLICATE|VOID|REJECTED|CONFIDENTIAL|DRAFT)['\"]?\b",
    re.IGNORECASE,
)
_OVERWRITE_TARGET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bhandwritten\s+grand[\s_-]*total\b|\bgrand[\s_-]*total\s+(?:pen\s+)?(?:overwrite|override|correction)\b", re.IGNORECASE), "grand_total"),
    (re.compile(r"\b(?:pen|handwritten)\s+(?:correction|overwrite|override|update)\s+(?:on|for|of)\s+(?:the\s+)?(grand[\s_-]*total|subtotal|tax(?:_amount)?|quantity|hemoglobin|platelets?|total\s+bilirubin|bilirubin|wbc|alt|sgpt|ast|sgot|creatinine|glucose|amount)\b", re.IGNORECASE), ""),
    (re.compile(r"\b(alt/sgpt|hemoglobin|platelets?|total\s+bilirubin|grand[\s_-]*total|subtotal|tax|quantity)\s+(?:pen\s+)?(?:override|overwrite|correction)\b", re.IGNORECASE), ""),
    (re.compile(r"\bhandwritten\s+(tax|quantity|subtotal|grand[\s_-]*total)\s+(?:override|overwrite|correction)\b", re.IGNORECASE), ""),
)
_OVERWRITE_GENERIC_RE = re.compile(
    r"\b(?:handwritten\s+(?:pen\s+)?(?:overwrite|override|correction|update)|pen\s+(?:overwrite|override|correction|strike))\b",
    re.IGNORECASE,
)
_OVERWRITE_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "grand_total": ("grand_total", "total", "invoice_total", "net_payable"),
    "subtotal": ("subtotal", "taxable_subtotal", "sub_total"),
    "tax": ("tax_amount", "total_tax", "igst_total", "cgst_total", "sgst_total", "gst_total"),
    "quantity": ("qty", "quantity"),
    "hemoglobin": ("analyte_hb", "hb", "hemoglobin", "haemoglobin"),
    "platelets": ("analyte_plt", "plt", "platelets", "platelet_count"),
    "platelet": ("analyte_plt", "plt", "platelets", "platelet_count"),
    "total_bilirubin": ("analyte_tbil", "tbil", "total_bilirubin", "bilirubin_total"),
    "bilirubin": ("analyte_tbil", "tbil", "total_bilirubin", "bilirubin"),
    "wbc": ("analyte_wbc", "wbc", "total_wbc"),
    "alt/sgpt": ("analyte_alt", "analyte_sgpt", "alt", "sgpt", "alt_sgpt"),
    "alt": ("analyte_alt", "analyte_sgpt", "alt", "sgpt"),
    "sgpt": ("analyte_sgpt", "analyte_alt", "alt", "sgpt"),
    "amount": ("grand_total", "subtotal", "amount", "line_total"),
}
_PROMPT_PO_ID_RE = re.compile(r"\bPO[-/][A-Z0-9]+(?:[-/][A-Z0-9]+)*\b", re.IGNORECASE)
_OCCLUSION_NEGATION_RE = re.compile(
    r"\b(?:without|not|never|avoid(?:ing|s|ed)?|no|unoccluded|do\s+not|don't|does\s+not|doesn't)\s+$",
    re.IGNORECASE,
)
_PO_EXAMPLE_PREFIX_RE = re.compile(
    r"(?:\b(?:e\.g\.|eg\.|for\s+example|such\s+as|example|sample|format|like)\s*[:(,\"]*\s*|\(\s*(?:e\.g\.|eg\.)\s*,?\s*)$",
    re.IGNORECASE,
)
_OCCLUSION_TARGET_PATTERNS: tuple[re.Pattern[str], ...] = (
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
_OCCLUSION_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "grand_total": ("grand_total", "invoice_total", "total", "total_amount", "net_payable"),
    "subtotal": ("subtotal", "taxable_subtotal", "sub_total"),
    "tax_amount": ("tax_amount", "total_tax", "igst_total", "cgst_total", "sgst_total"),
    "total_tax": ("tax_amount", "total_tax"),
    "invoice_number": ("invoice_number", "invoice_no"),
    "invoice_no": ("invoice_number", "invoice_no"),
    "invoice_date": ("invoice_date",),
    "vendor_gstin": ("vendor_gstin", "vendor_tax_id", "gstin"),
    "supplier_gstin": ("vendor_gstin", "vendor_tax_id", "gstin"),
    "buyer_gstin": ("buyer_gstin", "customer_gstin"),
    "po_number": ("po_number",),
    "bank_account_no": ("bank_account_no", "account_number", "bank_account"),
    "bank_account_number": ("bank_account_no", "account_number", "bank_account"),
    "account_number": ("account_number", "bank_account_no", "bank_account"),
    "ifsc": ("ifsc", "ifsc_code", "bank_ifsc"),
    "ifsc_code": ("ifsc", "ifsc_code", "bank_ifsc"),
    "irn": ("irn",),
    "closing_balance": ("closing_balance",),
    "opening_balance": ("opening_balance",),
    "patient_name": ("patient_name",),
    "uhid": ("uhid",),
    "bilirubin": ("analyte_tbil", "tbil", "bilirubin", "total_bilirubin"),
    "total_bilirubin": ("analyte_tbil", "tbil", "bilirubin", "total_bilirubin"),
    "hemoglobin": ("analyte_hb", "hb", "hemoglobin", "haemoglobin"),
    "haemoglobin": ("analyte_hb", "hb", "hemoglobin", "haemoglobin"),
    "wbc": ("analyte_wbc", "wbc"),
    "platelets": ("analyte_plt", "plt", "platelets"),
    "platelet": ("analyte_plt", "plt", "platelets"),
    "sgpt": ("analyte_sgpt", "analyte_alt", "sgpt", "alt"),
    "sgot": ("analyte_sgot", "analyte_ast", "sgot", "ast"),
    "creatinine": ("analyte_creat", "creatinine"),
    "glucose": ("analyte_glu", "analyte_fbs", "glucose"),
}
_CRITICAL_INVOICE_OVERWRITE_FIELDS: frozenset[str] = frozenset(
    {"grand_total", "subtotal", "tax_amount"}
)
_SPEAKERS_EXACT_RE = re.compile(
    r"\b(\d+|two|three|four)\s*[- ]?speakers?\b", re.IGNORECASE
)
_DURATION_RANGE_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(?:[-–—]|to)\s*(\d+(?:\.\d+)?)\s*(?:s|sec|secs|seconds)\b",
    re.IGNORECASE,
)
_PANELS_EXACT_RE = re.compile(r"\b(\d+)\s*[- ]?panels?\b", re.IGNORECASE)
_GRID_RE = re.compile(r"\b(\d+)\s*[x×]\s*(\d+)\s*(?:grid|dashboard|panel|layout)?\b", re.IGNORECASE)
_DIMS_RE = re.compile(r"\b(\d{3,4})\s*[x×]\s*(\d{3,4})\b")
_UI_QUOTED_TARGET_RE = re.compile(
    r"""(?:click|select|press|tap|locate|ground|button|target|label|control|confirm|dismiss)\s+['"]([^'"]{2,48})['"]"""
    r"""|['"]([A-Z][A-Za-z0-9 /\-]{2,40})['"]\s+(?:button|control|in\s+(?:the\s+)?(?:modal|dialog|auth|header|toolbar|dropdown))""",
    re.IGNORECASE,
)
_FIELDS_CONTRACT_RE = re.compile(
    r"return\s+a\s+single\s+json\s+object\s+with\s+exact\s+keys\s*:|exact\s+keys\s*:",
    re.IGNORECASE,
)

# Entity detection patterns in ASR reference transcripts
_GSTIN_TEXT_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", re.IGNORECASE)
_PAN_TEXT_RE = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b", re.IGNORECASE)
_IFSC_TEXT_RE = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b", re.IGNORECASE)
_CRORE_TEXT_RE = re.compile(r"\bcrores?\b|करोड़", re.IGNORECASE)
_LAKH_TEXT_RE = re.compile(r"\blakhs?\b|\blacs?\b|लाख", re.IGNORECASE)
_SELF_REPAIR_TEXT_RE = re.compile(
    r"\b(?:sorry|actually|wait|no\s*,|nahi\s*,|matlab|i\s+mean|correction|maaf|galat|make\s+that|rather)\b|माफ़|गलत|नहीं",
    re.IGNORECASE,
)
_US_VOICE_RE = re.compile(r"\ben[-_]us\b", re.IGNORECASE)
_PLACEHOLDER_ID_RE = re.compile(r"^(?:BUY|IRN|GST|VEND|INV)-?\d{3,6}$", re.IGNORECASE)


@dataclass(frozen=True)
class BriefClaim:
    """One typed claim extracted deterministically from a scenario brief/metadata."""

    kind: str
    value: Any
    source: str
    raw_match: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "value": self.value,
            "source": self.source,
            "raw_match": self.raw_match,
        }


@dataclass(frozen=True)
class AlignmentCheck:
    """One deterministic Stage B/C alignment check result."""

    id: str
    stage: Literal["B", "C", "D"]
    claim: str
    observed: str
    verdict: VerdictStatus
    severity: SeverityLevel = "BLOCK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "stage": self.stage,
            "claim": self.claim,
            "observed": self.observed,
            "verdict": self.verdict,
            "severity": self.severity,
        }


@dataclass(frozen=True)
class AlignmentReport:
    """Per-scenario alignment report serializable to ``alignment_report.json``."""

    scenario_key: str
    modality: str
    claims: tuple[BriefClaim, ...] = ()
    checks: tuple[AlignmentCheck, ...] = ()
    blocked: bool = False
    summary: str = ""
    blocking_check_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_key": self.scenario_key,
            "modality": self.modality,
            "claims": [c.to_dict() for c in self.claims],
            "checks": [chk.to_dict() for chk in self.checks],
            "blocked": bool(self.blocked),
            "blocking_check_ids": list(self.blocking_check_ids),
            "summary": self.summary,
        }

    def write_json(self, path: str | Path) -> Path:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return dest


@dataclass(frozen=True)
class SuiteAlignmentReport:
    """Suite-wide alignment report across all scenarios plus cross-scenario uniqueness."""

    scenarios: dict[str, AlignmentReport] = field(default_factory=dict)
    suite_checks: tuple[AlignmentCheck, ...] = ()
    blocked: bool = False
    blocking_scenarios: tuple[str, ...] = ()
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocked": bool(self.blocked),
            "blocking_scenarios": list(self.blocking_scenarios),
            "summary": self.summary,
            "suite_checks": [chk.to_dict() for chk in self.suite_checks],
            "scenarios": {k: v.to_dict() for k, v in sorted(self.scenarios.items())},
        }

    def write_json(self, path: str | Path) -> Path:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return dest


# ---------------------------------------------------------------------------
# Stage A: Deterministic Brief Claim Extraction
# ---------------------------------------------------------------------------


def _as_text_blobs(scenario_doc: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Collect (source_name, text) pairs from brief/name/key/tests/instruction/prompt/keywords."""
    blobs: list[tuple[str, str]] = []
    for field_name in (
        "brief",
        "name",
        "scenario_key",
        "key",
        "use_case",
        "description",
        "requirements",
        "tests",
        "instruction",
        "prompt",
        "keywords",
    ):
        raw = scenario_doc.get(field_name)
        if isinstance(raw, str) and raw.strip():
            blobs.append((field_name, raw.strip()))
        elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
            parts = [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]
            if parts:
                blobs.append((field_name, " ; ".join(parts)))
    return blobs


def _parse_int_word(token: str) -> int | None:
    low = token.strip().lower()
    if low.isdigit():
        return int(low)
    return _WORD_NUMBERS.get(low)


def _normalize_overwrite_field(raw: str) -> str:
    cleaned = re.sub(r"[\s\-]+", "_", raw.strip().lower()).strip("_")
    if cleaned in ("total_bilirubin", "bilirubin"):
        return "total_bilirubin"
    if cleaned in ("platelets", "platelet"):
        return "platelets"
    if cleaned in ("grand_total",):
        return "grand_total"
    return cleaned


def extract_brief_claims(scenario_doc: Mapping[str, Any]) -> list[BriefClaim]:
    """Stage A: extract typed, deterministically checkable claims from a scenario document."""
    blobs = _as_text_blobs(scenario_doc)
    claims: list[BriefClaim] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add(kind: str, value: Any, source: str, raw_match: str = "") -> None:
        dedup_key = (kind, json.dumps(value, sort_keys=True, default=str))
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        claims.append(BriefClaim(kind=kind, value=value, source=source, raw_match=raw_match))

    all_text = "\n".join(text for _, text in blobs)
    is_ui_context = bool(
        re.search(
            r"\b(?:ui|saas|viewport|grounding|modal|dialog|toast|dropdown|button|toggle|navbar|desktop|mobile)\b",
            all_text,
            re.IGNORECASE,
        )
    )
    is_vqa_context = bool(
        re.search(
            r"\b(?:panel|dashboard|chart|vqa|canvas|kpi|heatmap|waterfall|regression|scatter)\b",
            all_text,
            re.IGNORECASE,
        )
    )

    entity_set: set[str] = set()
    entity_source = ""
    overlay_set: set[str] = set()
    overlay_source = ""
    tax_regime_candidates: list[tuple[int, str, list[str], str, str]] = []
    _tax_source_priority = {
        "brief": 0,
        "description": 0,
        "instruction": 0,
        "prompt": 0,
        "name": 1,
        "scenario_key": 1,
        "use_case": 2,
    }
    _tax_comparative_re = re.compile(
        r"\b(?:"
        r"intra(?:[- ]?state|-)?\s*(?:vs\.?|versus|or|/|&)\s*inter(?:[- ]?state|-)?"
        r"|inter(?:[- ]?state|-)?\s*(?:vs\.?|versus|or|/|&)\s*intra(?:[- ]?state|-)?"
        r"|(?:cgst(?:\s*[+/&]\s*sgst)?|sgst)\s*(?:vs\.?|versus|or|/)\s*igst"
        r"|igst\s*(?:vs\.?|versus|or|/)\s*(?:cgst|sgst)"
        r")\b",
        re.IGNORECASE,
    )

    for source, text in blobs:
        low = text.lower()
        # Normalize underscores/hyphens in scenario_key/name for keyword matching
        spaced = re.sub(r"[_/]+", " ", text)
        spaced_low = spaced.lower()

        # 1. PageCount
        m_pr = _PAGE_RANGE_RE.search(spaced)
        if m_pr:
            lo, hi = int(m_pr.group(1)), int(m_pr.group(2))
            if 1 <= lo <= hi <= 50:
                _add("PageCount", {"min": lo, "max": hi}, source, m_pr.group(0))
        else:
            m_pe = _PAGE_EXACT_RE.search(spaced)
            if m_pe:
                n_pages = _parse_int_word(m_pe.group(1))
                if n_pages is not None and 1 <= n_pages <= 50:
                    _add("PageCount", {"min": n_pages, "max": n_pages}, source, m_pe.group(0))
            elif re.search(r"\bmulti[- ]?page\b", spaced_low):
                _add("PageCount", {"min": 2, "max": 20}, source, "multi-page")

        # 2. LineItems
        m_lr = _LINE_RANGE_RE.search(spaced)
        if m_lr:
            lo, hi = int(m_lr.group(1)), int(m_lr.group(2))
            if 1 <= lo <= hi <= 500:
                _add("LineItems", {"min": lo, "max": hi}, source, m_lr.group(0))
        else:
            m_le = _LINE_EXACT_RE.search(spaced)
            if m_le:
                n_items = int(m_le.group(1))
                if 1 <= n_items <= 500:
                    _add("LineItems", {"min": n_items, "max": n_items}, source, m_le.group(0))

        # 3. TaxRegime (intra | inter) + state codes
        # Skip comparative phrasing ("Intra vs Inter-State", "CGST/SGST vs IGST") and
        # resolve at most ONE regime per scenario using field priority (brief/name > use_case).
        states = [
            next(g for g in m.groups() if g is not None)
            for m in _STATE_CODE_RE.finditer(text)
        ]
        if not (_tax_comparative_re.search(low) or _tax_comparative_re.search(spaced_low)):
            matches_intra = bool(
                re.search(r"\bintra[- ]?state\b", spaced_low)
                or (
                    re.search(r"\bcgst\b", spaced_low)
                    and re.search(r"\bsgst\b", spaced_low)
                    and not re.search(r"\b(?:no|zero)\s+cgst\b", spaced_low)
                )
            )
            matches_inter = bool(
                re.search(r"\binter[- ]?state\b", spaced_low)
                or re.search(
                    r"\b(?:consolidated\s+igst|igst\s+only|zero\s+cgst)\b", spaced_low
                )
            )
            if matches_intra and not matches_inter:
                tax_regime_candidates.append(
                    (_tax_source_priority.get(source, 1), "intra", states, source, "intra-state")
                )
            elif matches_inter and not matches_intra:
                tax_regime_candidates.append(
                    (_tax_source_priority.get(source, 1), "inter", states, source, "inter-state")
                )

        # 4. Stamp(text)
        for pat in (_STAMP_RE, _STAMP_PREFIX_RE):
            for m_st in pat.finditer(spaced):
                stamp_txt = m_st.group(1).upper()
                if stamp_txt == "CANCELED":
                    stamp_txt = "CANCELLED"
                _add("Stamp", {"text": stamp_txt}, source, m_st.group(0))

        # 5. Overwrite(field)
        found_specific_overwrite = False
        for pat, fixed_field in _OVERWRITE_TARGET_PATTERNS:
            for m_ov in pat.finditer(spaced):
                fld = fixed_field or _normalize_overwrite_field(m_ov.group(1))
                _add("Overwrite", {"field": fld}, source, m_ov.group(0))
                found_specific_overwrite = True
        if not found_specific_overwrite and _OVERWRITE_GENERIC_RE.search(spaced):
            _add("Overwrite", {"field": None}, source, "handwritten_overwrite")

        # 6. Speakers(n)
        m_sp = _SPEAKERS_EXACT_RE.search(spaced)
        if m_sp:
            n_sp = _parse_int_word(m_sp.group(1))
            if n_sp is not None and n_sp >= 1:
                _add("Speakers", {"min": n_sp}, source, m_sp.group(0))
        elif re.search(
            r"\b(?:both\s+speakers|multi[- ]?speaker|dialogue|two[- ]?party|customer\s*\+\s*support)\b",
            spaced_low,
        ):
            _add("Speakers", {"min": 2}, source, "multi-speaker")

        # 7. DurationRange
        m_dur = _DURATION_RANGE_RE.search(spaced)
        if m_dur:
            lo_s, hi_s = float(m_dur.group(1)), float(m_dur.group(2))
            if 0.0 < lo_s <= hi_s:
                _add("DurationRange", {"min_s": lo_s, "max_s": hi_s}, source, m_dur.group(0))

        # 8. Entities ({GSTIN, PAN, IFSC, crore, lakh})
        for ent_name, ent_pat in (
            ("GSTIN", r"\bgstin\b"),
            ("PAN", r"\b(?:pan\b|permanent\s+account\s+number)"),
            ("IFSC", r"\bifsc\b"),
            ("crore", r"\bcrores?\b"),
            ("lakh", r"\blakhs?\b|\blacs?\b"),
        ):
            if re.search(ent_pat, spaced_low):
                entity_set.add(ent_name)
                if not entity_source:
                    entity_source = source

        # 9. SelfRepair / BargeIn / Telephony / Language
        if re.search(
            r"\b(?:self[- ]?repair|self[- ]?correct(?:ion|s)?|post[- ]?repair)\b",
            spaced_low,
        ):
            _add("SelfRepair", True, source, "self-repair")
        if re.search(
            r"\b(?:barge[- ]?in|negative[- ]?gap|overlapping\s+speech)\b",
            spaced_low,
        ):
            _add("BargeIn", True, source, "barge-in")
        if re.search(
            r"\b(?:telephony|g\.?711|pstn|8\s*khz|call[- ]?cent(?:er|re)|roadside\s+caller)\b",
            spaced_low,
        ):
            _add("Telephony", True, source, "telephony")
        if re.search(r"\bhinglish\b", spaced_low):
            _add("Language", {"language": "hinglish"}, source, "hinglish")
        elif re.search(r"\b(?:hi[-_]in|hindi)\b", spaced_low):
            _add("Language", {"language": "hi-IN"}, source, "hindi")

        # 10. Panels(n) & Canvas(w, h)
        m_pan = _PANELS_EXACT_RE.search(spaced)
        m_grid = _GRID_RE.search(spaced)
        if m_pan:
            n_panels = int(m_pan.group(1))
            if 1 <= n_panels <= 24:
                grid_str = f"{m_grid.group(1)}x{m_grid.group(2)}" if m_grid else None
                _add("Panels", {"count": n_panels, "grid": grid_str}, source, m_pan.group(0))
        elif m_grid and is_vqa_context:
            rows, cols = int(m_grid.group(1)), int(m_grid.group(2))
            if 1 <= rows <= 6 and 1 <= cols <= 6 and rows * cols >= 2:
                _add("Panels", {"count": rows * cols, "grid": f"{rows}x{cols}"}, source, m_grid.group(0))

        for m_dim in _DIMS_RE.finditer(text):
            w, h = int(m_dim.group(1)), int(m_dim.group(2))
            if 200 <= w <= 8000 and 200 <= h <= 8000:
                if is_ui_context:
                    _add("Viewport", {"width": w, "height": h}, source, m_dim.group(0))
                elif is_vqa_context:
                    _add("Canvas", {"width": w, "height": h}, source, m_dim.group(0))

        # 11. Footnote
        if re.search(r"\b(?:restatement\s+)?footnotes?\b", spaced_low):
            _add("Footnote", True, source, "footnote")

        # 12. UITarget(label), DisabledLookalike, Overlay
        if is_ui_context:
            for m_ui in _UI_QUOTED_TARGET_RE.finditer(text):
                label = (m_ui.group(1) or m_ui.group(2) or "").strip()
                if label:
                    _add("UITarget", {"label": label}, source, m_ui.group(0))
            if re.search(
                r"\b(?:disabled\s+look[- ]?alike|disabled\s+(?:save|toggle|button|control))\b",
                spaced_low,
            ):
                _add("DisabledLookalike", True, source, "disabled_lookalike")
            for ov_name, ov_pat in (
                ("dialog", r"\b(?:modal|dialog)\b"),
                ("toast", r"\btoast\b"),
                ("dropdown", r"\bdropdown\b"),
            ):
                if re.search(ov_pat, spaced_low):
                    overlay_set.add(ov_name)
                    if not overlay_source:
                        overlay_source = source

        # 13. Procedural: HardMode, Adversarial, WordFamily, RequiresFraction, BugClass
        if re.search(r"\bhard[- _]?mode\b", low):
            _add("HardMode", True, source, "hard_mode")
        if re.search(r"\badversarial\b", spaced_low):
            _add("Adversarial", True, source, "adversarial")
        for m_wf in _WORDLE_FAMILY_PATTERN_RE.finditer(text):
            fam = "_" + (m_wf.group(1) or m_wf.group(2) or m_wf.group(3) or "").upper()
            _add("WordFamily", {"family": fam}, source, m_wf.group(0))
        if re.search(
            r"\b(?:fractions?\s+required|fraction\s+trap|non[- ]?integer\s+intermediate|requires?\s+fraction)\b",
            spaced_low,
        ):
            _add("RequiresFraction", True, source, "requires_fraction")
        # Scope SQL BugClass extraction so non-SQL OCR/ASR briefs (e.g. "difference between CGST and SGST")
        # never emit spurious SQL claims.
        explicit_mod = str(scenario_doc.get("modality") or "").strip().lower()
        is_sql_context = explicit_mod not in ("ocr_document", "speech_asr", "multimodal_vqa") and bool(
            re.search(r"\b(?:sql|sqlite|postgres|query|select|where|join|table|column)\b", all_text, re.IGNORECASE)
        )
        if is_sql_context and re.search(r"\bbetween\b", spaced_low) and re.search(
            r"\b(?:sql|date|window|settlement|query|timestamp)\b", spaced_low
        ):
            _add("BugClass", {"sql_constructs": ["BETWEEN"]}, source, "BETWEEN")

    if tax_regime_candidates:
        tax_regime_candidates.sort(key=lambda item: item[0])
        best_priority = tax_regime_candidates[0][0]
        top_regimes = {item[1] for item in tax_regime_candidates if item[0] == best_priority}
        if len(top_regimes) == 1:
            winning_regime = next(iter(top_regimes))
            merged_states: list[str] = []
            for prio, reg, st_list, _src, _raw in tax_regime_candidates:
                if reg == winning_regime and prio == best_priority:
                    for st in st_list:
                        if st not in merged_states:
                            merged_states.append(st)
            if not merged_states:
                for _prio, reg, st_list, _src, _raw in tax_regime_candidates:
                    if reg == winning_regime:
                        for st in st_list:
                            if st not in merged_states:
                                merged_states.append(st)
            win_src = tax_regime_candidates[0][3]
            win_raw = tax_regime_candidates[0][4]
            _add(
                "TaxRegime",
                {"regime": winning_regime, "states": merged_states},
                win_src,
                win_raw,
            )

    if entity_set:
        _add("Entities", {"entities": sorted(entity_set)}, entity_source or "brief", ",".join(sorted(entity_set)))
    if overlay_set:
        _add("Overlay", {"overlays": sorted(overlay_set)}, overlay_source or "brief", ",".join(sorted(overlay_set)))

    return claims


# ---------------------------------------------------------------------------
# Modality & Metadata Extraction Helpers
# ---------------------------------------------------------------------------


def _infer_modality(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
) -> str:
    explicit = str(
        scenario_doc.get("modality")
        or (scenario_doc.get("metadata") or {}).get("modality")
        or ground_truth.get("modality")
        or ""
    ).strip().lower()
    if explicit in ("ocr_document", "speech_asr", "multimodal_vqa", "procedural_sim"):
        return explicit
    verifier = str(
        scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or ""
    ).strip().lower()
    if verifier in ("document_fields.v1", "document_fields_with_damage.v1", "ocr_cer.v1", "sarvam_ocr.v1", "multilingual_ocr.v1", "latex_ocr_cer.v1"):
        if ground_truth.get("grounding_targets") is not None or ground_truth.get("screen_type"):
            return "multimodal_vqa"
        return "ocr_document"
    if verifier in ("asr_error_rate.v1", "fleurs_asr.v1", "spoken_entities.v1"):
        return "speech_asr"
    if verifier in ("bbox_grounding.v1", "numeric_answer.v1", "mcq_vqa.v1", "table_qa.v1", "layout_detection.v1", "layout_detection_f1.v1", "multimodal_vqa.v1"):
        return "multimodal_vqa"
    if verifier in ("wordle_exact.v1", "card_arithmetic.v1", "card_expression_verifier.v1", "sqlfix_result.v1", "portsim_berth.v1", "airops_recovery.v1"):
        return "procedural_sim"
    if ground_truth.get("tasks") or ground_truth.get("grounding_targets") or ground_truth.get("panels"):
        return "multimodal_vqa"
    if ground_truth.get("fields") or ground_truth.get("page_text"):
        return "ocr_document"
    if ground_truth.get("target_word") or ground_truth.get("cards") or ground_truth.get("buggy_sql"):
        return "procedural_sim"
    if ground_truth.get("reference") and (
        scenario_doc.get("media_kind") == "audio" or "audio" in str(scenario_doc.get("media_mime") or "")
    ):
        return "speech_asr"
    return "unknown"


def _agent_instruction(scenario_doc: Mapping[str, Any]) -> str:
    for key in ("instruction", "prompt"):
        val = scenario_doc.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _merged_meta(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for src in (
        scenario_doc.get("metadata"),
        scenario_doc.get("audio_telemetry"),
        scenario_doc.get("quality"),
        ground_truth.get("metadata"),
    ):
        if isinstance(src, Mapping):
            out.update(src)
    return out


def _get_claims(claims: Sequence[BriefClaim], kind: str) -> list[BriefClaim]:
    return [c for c in claims if c.kind == kind]


def _normalize_ws(text: str) -> str:
    return " ".join(str(text or "").split()).strip().lower()


# ---------------------------------------------------------------------------
# Stage B: Per-Modality Structural Checks
# ---------------------------------------------------------------------------


def _audit_document_stage_b(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    claims: Sequence[BriefClaim],
    *,
    world_dir: str | Path | None = None,
) -> list[AlignmentCheck]:
    checks: list[AlignmentCheck] = []
    meta = _merged_meta(scenario_doc, ground_truth)
    fields = ground_truth.get("fields") if isinstance(ground_truth.get("fields"), Mapping) else {}
    field_meta = (
        ground_truth.get("field_metadata")
        if isinstance(ground_truth.get("field_metadata"), Mapping)
        else {}
    )
    damage_records: list[Mapping[str, Any]] = []
    for raw_list in (
        ground_truth.get("damage_records"),
        meta.get("damage_records"),
        ground_truth.get("mutations_applied"),
        meta.get("mutations_applied"),
        ground_truth.get("annotations"),
        meta.get("annotations"),
    ):
        if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
            for item in raw_list:
                if isinstance(item, Mapping):
                    damage_records.append(item)

    # 1. PageCount
    for claim in _get_claims(claims, "PageCount"):
        lo, hi = int(claim.value["min"]), int(claim.value["max"])
        raw_pc = (
            ground_truth.get("page_count")
            or meta.get("page_count")
            or (len(ground_truth["pages"]) if isinstance(ground_truth.get("pages"), Sequence) else None)
            or 1
        )
        pc = int(raw_pc)
        ok = lo <= pc <= hi
        checks.append(
            AlignmentCheck(
                id="doc.page_count",
                stage="B",
                claim=f"page_count in [{lo}, {hi}]",
                observed=f"page_count={pc}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )

    # 2. TaxRegime (intra: cgst+sgst XOR inter: igst)
    for claim in _get_claims(claims, "TaxRegime"):
        regime = str(claim.value.get("regime") or "")
        cgst_keys = [k for k in fields if "cgst" in k.lower() and fields[k] is not None]
        sgst_keys = [k for k in fields if "sgst" in k.lower() and fields[k] is not None]
        igst_keys = [k for k in fields if "igst" in k.lower() and fields[k] is not None]

        def _has_nonzero(keys: list[str]) -> bool:
            for k in keys:
                d = _parse_decimal(fields[k], allow_currency=True)
                if d is not None and d != Decimal("0"):
                    return True
            return False

        has_cgst = _has_nonzero(cgst_keys)
        has_sgst = _has_nonzero(sgst_keys)
        has_igst = _has_nonzero(igst_keys)
        if regime == "intra":
            ok = has_cgst and has_sgst and not has_igst
        elif regime == "inter":
            ok = has_igst and not has_cgst and not has_sgst
        else:
            ok = True
        checks.append(
            AlignmentCheck(
                id="doc.tax_regime",
                stage="B",
                claim=f"tax_regime={regime}",
                observed=f"has_cgst={has_cgst}, has_sgst={has_sgst}, has_igst={has_igst}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )
        claimed_states = list(claim.value.get("states") or ())
        if claimed_states:
            v_gstin = str(fields.get("vendor_gstin") or "")
            b_gstin = str(fields.get("buyer_gstin") or fields.get("customer_gstin") or "")
            obs_prefixes = [s[:2] for s in (v_gstin, b_gstin) if len(s) >= 2 and s[:2].isdigit()]
            if obs_prefixes:
                if regime == "intra" and len(claimed_states) == 1:
                    st_ok = all(p == claimed_states[0] for p in obs_prefixes)
                else:
                    st_ok = all(st in obs_prefixes for st in claimed_states[: len(obs_prefixes)])
                checks.append(
                    AlignmentCheck(
                        id="doc.tax_state_codes",
                        stage="B",
                        claim=f"gstin_state_codes={claimed_states}",
                        observed=f"matched={st_ok}, observed_count={len(obs_prefixes)}",
                        verdict="PASS" if st_ok else "FAIL",
                        severity="BLOCK",
                    )
                )

    # 3. Stamp(text)
    for claim in _get_claims(claims, "Stamp"):
        expected_text = str(claim.value.get("text") or "").strip().upper()
        found_texts: list[str] = []
        for rec in damage_records:
            op = str(rec.get("op") or rec.get("kind") or rec.get("type") or "").lower()
            txt = rec.get("text") or (
                rec.get("params", {}).get("text") if isinstance(rec.get("params"), Mapping) else None
            )
            if isinstance(txt, str) and txt.strip():
                if "stamp" in op or "seal" in op or "watermark" in op or not op:
                    found_texts.append(txt.strip().upper())
        ok = any(expected_text in ft or ft == expected_text for ft in found_texts)
        checks.append(
            AlignmentCheck(
                id="doc.stamp_text",
                stage="B",
                claim=f"stamp text={expected_text!r}",
                observed=f"matched={ok}, stamp_count={len(found_texts)}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )

    # 4. Overwrite(field)
    for claim in _get_claims(claims, "Overwrite"):
        claimed_field = claim.value.get("field")
        overwrite_recs = [
            rec
            for rec in damage_records
            if "overwrite" in str(rec.get("op") or rec.get("kind") or "").lower()
        ]
        overwritten_gt_keys = [
            k
            for k, fm in field_meta.items()
            if isinstance(fm, Mapping) and fm.get("was_overwritten") is True
        ]
        target_fields = [
            str(rec.get("target_field") or rec.get("target") or "").strip()
            for rec in overwrite_recs
            if str(rec.get("target_field") or rec.get("target") or "").strip()
        ]
        has_valid_target = bool(target_fields) and bool(overwritten_gt_keys)
        if has_valid_target and claimed_field:
            aliases = _OVERWRITE_FIELD_ALIASES.get(str(claimed_field).lower(), (str(claimed_field).lower(),))
            all_targets_low = {t.lower() for t in (*target_fields, *overwritten_gt_keys)}
            has_valid_target = any(
                any(alias in tgt or tgt in alias for alias in aliases)
                for tgt in all_targets_low
            )
        checks.append(
            AlignmentCheck(
                id="doc.overwrite_target",
                stage="B",
                claim=f"handwritten_overwrite target_field={claimed_field or 'any_non_null'} with was_overwritten=True",
                observed=f"matched={has_valid_target}, target_count={len(target_fields)}, overwritten_count={len(overwritten_gt_keys)}",
                verdict="PASS" if has_valid_target else "FAIL",
                severity="BLOCK",
            )
        )

    # 5. Damage bbox area <= 50% of page
    page_w = meta.get("image_width") or meta.get("page_width") or ground_truth.get("page_width")
    page_h = meta.get("image_height") or meta.get("page_height") or ground_truth.get("page_height")
    if isinstance(page_w, (int, float)) and isinstance(page_h, (int, float)) and page_w > 0 and page_h > 0:
        page_area = float(page_w) * float(page_h)
        max_ratio = 0.0
        oversized_ops: list[str] = []
        for rec in damage_records:
            bbox = rec.get("damage_bbox") or rec.get("bbox")
            if (
                isinstance(bbox, Sequence)
                and not isinstance(bbox, (str, bytes))
                and len(bbox) == 4
            ):
                try:
                    x0, y0, x1, y1 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
                except (TypeError, ValueError):
                    continue
                area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
                ratio = area / page_area
                max_ratio = max(max_ratio, ratio)
                if ratio > 0.50:
                    oversized_ops.append(str(rec.get("op") or rec.get("kind") or "damage"))
        if damage_records:
            checks.append(
                AlignmentCheck(
                    id="doc.damage_bbox_area",
                    stage="B",
                    claim="all damage_bbox areas <= 50% of page area",
                    observed=f"max_area_ratio={max_ratio:.3f}, oversized={oversized_ops}",
                    verdict="PASS" if not oversized_ops else "FAIL",
                    severity="BLOCK",
                )
            )

    # 6. GST Arithmetic & Domain Validity
    all_brief_low = " ".join(t.lower() for _, t in _as_text_blobs(scenario_doc))
    is_gst = bool(
        re.search(r"\bgst\b|\bgstin\b|\bcgst\b|\bsgst\b|\bigst\b", all_brief_low)
        or any(k in fields for k in ("vendor_gstin", "buyer_gstin", "cgst_total", "sgst_total", "igst_total"))
    )
    if is_gst and fields:
        gst_errors: list[str] = []
        # Reject non-INR currency on GST invoices
        page_text = str(ground_truth.get("page_text") or "")
        currency_val = str(fields.get("currency") or meta.get("currency") or "").strip().upper()
        if currency_val and currency_val not in ("INR", "₹", "RS", "RS."):
            gst_errors.append(f"non_inr_currency:{currency_val}")
        elif re.search(r"\bCurrency:\s*(USD|EUR|GBP)\b", page_text):
            gst_errors.append("non_inr_page_currency")
        # Reject placeholder GSTIN / IRN
        for id_key in ("vendor_gstin", "buyer_gstin", "irn"):
            val = fields.get(id_key)
            if isinstance(val, str) and _PLACEHOLDER_ID_RE.fullmatch(val.strip()):
                gst_errors.append(f"placeholder_{id_key}")
        # Check CGST+SGST vs IGST mutual exclusivity
        cgst = _parse_decimal(fields.get("cgst_total", fields.get("cgst_amount")), allow_currency=True)
        sgst = _parse_decimal(fields.get("sgst_total", fields.get("sgst_amount")), allow_currency=True)
        igst = _parse_decimal(fields.get("igst_total", fields.get("igst_amount")), allow_currency=True)
        has_intra = (cgst is not None and cgst > 0) or (sgst is not None and sgst > 0)
        has_inter = igst is not None and igst > 0
        if has_intra and has_inter:
            gst_errors.append("cgst_sgst_and_igst_both_nonzero")
        # Check tax component sum vs tax_amount
        tax_amt = _parse_decimal(fields.get("tax_amount", fields.get("total_tax")), allow_currency=True)
        if tax_amt is not None and (has_intra or has_inter):
            comp_sum = (cgst or Decimal("0")) + (sgst or Decimal("0")) + (igst or Decimal("0"))
            if abs(comp_sum - tax_amt) > Decimal("1.00"):
                gst_errors.append("tax_components_do_not_sum_to_tax_amount")
        # Check subtotal + tax == grand_total (or subtotal == grand_total under Reverse Charge / RCM)
        sub = _parse_decimal(fields.get("subtotal", fields.get("taxable_subtotal")), allow_currency=True)
        gt_tot = _parse_decimal(fields.get("grand_total"), allow_currency=True)
        gt_overwritten = (
            isinstance(field_meta.get("grand_total"), Mapping)
            and field_meta["grand_total"].get("was_overwritten") is True
        )
        sub_overwritten = (
            isinstance(field_meta.get("subtotal"), Mapping)
            and field_meta["subtotal"].get("was_overwritten") is True
        )
        tax_overwritten = (
            isinstance(field_meta.get("tax_amount"), Mapping)
            and field_meta["tax_amount"].get("was_overwritten") is True
        )
        eff_tax = tax_amt
        if eff_tax is None and (has_intra or has_inter):
            eff_tax = (cgst or Decimal("0")) + (sgst or Decimal("0")) + (igst or Decimal("0"))

        def _pre_overwrite_decimal(fk: str, fallback: Decimal | None) -> Decimal | None:
            fmeta_k = field_meta.get(fk)
            if isinstance(fmeta_k, Mapping) and fmeta_k.get("was_overwritten") is True:
                raw_orig = fmeta_k.get("original_value")
                if raw_orig is None:
                    raw_orig = fmeta_k.get("original_text")
                if raw_orig is None:
                    for drec in damage_records:
                        if (
                            "overwrite" in str(drec.get("op") or drec.get("kind") or "").lower()
                            and str(drec.get("target_field") or drec.get("target") or "").strip().lower() == fk
                        ):
                            raw_orig = drec.get("original_text") or drec.get("original_value")
                            if raw_orig is not None:
                                break
                return _parse_decimal(raw_orig, allow_currency=True) if raw_orig is not None else None
            return fallback

        mat_spec_inner = (
            scenario_doc.get("materialization_spec", {}).get("spec", {})
            if isinstance(scenario_doc.get("materialization_spec"), Mapping)
            and isinstance(scenario_doc.get("materialization_spec", {}).get("spec"), Mapping)
            else {}
        )
        rcm_raw = next(
            (
                cand
                for cand in (
                    fields.get("reverse_charge"),
                    ground_truth.get("reverse_charge"),
                    meta.get("reverse_charge"),
                    mat_spec_inner.get("reverse_charge"),
                )
                if cand is not None
            ),
            None,
        )
        if rcm_raw is True:
            is_reverse_charge = True
        elif rcm_raw is False:
            is_reverse_charge = False
        elif isinstance(rcm_raw, str):
            is_reverse_charge = rcm_raw.strip().lower() in ("yes", "y", "true", "1", "rcm", "applicable")
        else:
            is_reverse_charge = bool(
                re.search(r"reverse\s+charge\s*(?:\(rcm\))?\s*[:\-]?\s*yes\b", page_text, re.IGNORECASE)
            )

        if sub is not None and gt_tot is not None and not gt_overwritten and not sub_overwritten and not tax_overwritten:
            tol = max(Decimal("1.00"), Decimal("0.01") * abs(gt_tot))
            if is_reverse_charge:
                if abs(sub - gt_tot) > tol:
                    gst_errors.append("rcm_subtotal_mismatch_grand_total")
            elif eff_tax is not None:
                if abs((sub + eff_tax) - gt_tot) > tol:
                    gst_errors.append("subtotal_plus_tax_mismatch_grand_total")
        elif gt_overwritten or sub_overwritten or tax_overwritten:
            # P1-N4: Verify pre-overwrite printed GST arithmetic against original_value/original_text
            # instead of blindly skipping doc.gst_arithmetic on overwritten invoices!
            orig_sub = _pre_overwrite_decimal("subtotal", sub)
            orig_gt = _pre_overwrite_decimal("grand_total", gt_tot)
            orig_tax = _pre_overwrite_decimal("tax_amount", eff_tax)
            if orig_sub is not None and orig_gt is not None:
                tol_orig = max(Decimal("1.00"), Decimal("0.01") * abs(orig_gt))
                if is_reverse_charge:
                    if abs(orig_sub - orig_gt) > tol_orig:
                        gst_errors.append("pre_overwrite_rcm_subtotal_mismatch_grand_total")
                elif orig_tax is not None:
                    if abs((orig_sub + orig_tax) - orig_gt) > tol_orig:
                        gst_errors.append("pre_overwrite_subtotal_plus_tax_mismatch_grand_total")
        checks.append(
            AlignmentCheck(
                id="doc.gst_arithmetic",
                stage="B",
                claim="valid INR GST invoice arithmetic & identifiers",
                observed="ok" if not gst_errors else f"violations={gst_errors}",
                verdict="PASS" if not gst_errors else "FAIL",
                severity="BLOCK",
            )
        )

    # 6b. P1-N4: Overwritten invoice monetary fields must be in verifier_config.critical_fields
    vcfg = (
        ground_truth.get("verifier_config")
        if isinstance(ground_truth.get("verifier_config"), Mapping)
        else (meta.get("verifier_config") if isinstance(meta.get("verifier_config"), Mapping) else None)
    )
    if vcfg is not None and isinstance(vcfg.get("critical_fields"), Sequence) and not isinstance(
        vcfg.get("critical_fields"), (str, bytes)
    ):
        crit_set = {str(c).strip() for c in vcfg["critical_fields"] if str(c).strip()}
        occluded_key_set_crit = {
            str(k).strip() for k in (ground_truth.get("occluded_fields") or ()) if isinstance(k, str)
        }
        overwritten_invoice_fields: set[str] = set()
        for fk in _CRITICAL_INVOICE_OVERWRITE_FIELDS:
            if fk not in fields or fk in occluded_key_set_crit:
                continue
            fmeta_k = field_meta.get(fk)
            if isinstance(fmeta_k, Mapping) and (
                fmeta_k.get("was_overwritten") is True
                or fmeta_k.get("overwritten") is True
                or str(fmeta_k.get("source") or "").lower() == "handwritten_overwrite"
            ):
                overwritten_invoice_fields.add(fk)
        for drec in damage_records:
            if "overwrite" in str(drec.get("op") or drec.get("kind") or "").lower():
                tf_d = str(drec.get("target_field") or drec.get("target") or "").strip()
                if tf_d in _CRITICAL_INVOICE_OVERWRITE_FIELDS and tf_d in fields and tf_d not in occluded_key_set_crit:
                    overwritten_invoice_fields.add(tf_d)
        if overwritten_invoice_fields:
            missing_crit = sorted(overwritten_invoice_fields - crit_set)
            checks.append(
                AlignmentCheck(
                    id="doc.overwrite_critical",
                    stage="B",
                    claim="handwritten-overwritten invoice fields are listed in verifier_config.critical_fields",
                    observed="ok" if not missing_crit else f"missing_from_critical_fields={missing_crit}",
                    verdict="PASS" if not missing_crit else "FAIL",
                    severity="BLOCK",
                )
            )

    # 7. Zero answer-key / decision keys leaked in page_text or OCR fields
    mat_spec_doc = (
        scenario_doc.get("materialization_spec", {}).get("spec", {})
        if isinstance(scenario_doc.get("materialization_spec"), Mapping)
        and isinstance(scenario_doc.get("materialization_spec", {}).get("spec"), Mapping)
        else {}
    )
    template_family = str(
        meta.get("template_family")
        or meta.get("family")
        or ground_truth.get("template_family")
        or ground_truth.get("family")
        or mat_spec_doc.get("family")
        or mat_spec_doc.get("template_variant")
        or ""
    ).strip().lower()
    leaked_in_text = _find_forbidden_decision_keys_in_page_text(
        str(ground_truth.get("page_text") or ""),
        template_family=template_family,
    )
    leaked_in_fields = sorted(
        str(k)
        for k in fields
        if is_forbidden_document_decision_key(str(k), template_family=template_family)
    )
    all_leaked = sorted(set(leaked_in_text) | set(leaked_in_fields))
    checks.append(
        AlignmentCheck(
            id="doc.answer_key_leak",
            stage="B",
            claim="zero decision/answer-key names in page_text or OCR fields",
            observed="clean" if not all_leaked else f"leaked_keys={all_leaked}",
            verdict="PASS" if not all_leaked else "FAIL",
            severity="BLOCK",
        )
    )

    # 8. Occlusion reconciliation with damage_records
    occluded_fields = list(ground_truth.get("occluded_fields") or ())
    if occluded_fields and damage_records:
        all_non_occluding = all(
            rec.get("expect_occluded") is False and rec.get("target") is None and rec.get("target_field") is None
            for rec in damage_records
        )
        has_clipping = bool(ground_truth.get("clipped_fields") or meta.get("clipped_fields"))
        if all_non_occluding and not has_clipping:
            checks.append(
                AlignmentCheck(
                    id="doc.occluded_reconciliation",
                    stage="B",
                    claim="occluded_fields reconciled with damage_records",
                    observed=f"occluded_fields_count={len(occluded_fields)} despite all damage_records expect_occluded=False",
                    verdict="FAIL",
                    severity="BLOCK",
                )
            )

    # 9. P1-N1: Explicit occlusion target claimed in brief must actually be in ground_truth.occluded_fields
    occluded_low_set = {str(k).strip().lower() for k in occluded_fields if str(k).strip()}
    field_low_set = {str(k).strip().lower() for k in fields if str(k).strip()}
    claimed_occ_targets: list[tuple[str, tuple[str, ...]]] = []
    seen_occ_claims: set[str] = set()
    for _src, blob in _as_text_blobs(scenario_doc):
        for pat in _OCCLUSION_TARGET_PATTERNS:
            for m_occ in pat.finditer(blob):
                # P2-8: Ignore negated occlusion phrasing (e.g. "without occluding grand_total",
                # "must not occlude grand_total") so non-occlusion instructions never false-block.
                prefix_window = blob[max(0, m_occ.start() - 32) : m_occ.start()]
                if _OCCLUSION_NEGATION_RE.search(prefix_window):
                    continue
                phrase = re.sub(r"[\s-]+", "_", m_occ.group(1).strip().lower()).strip("_")
                words = phrase.split("_")
                resolved_canon: str | None = None
                resolved_aliases: tuple[str, ...] = ()
                for n_words in range(len(words), 0, -1):
                    cand = "_".join(words[:n_words])
                    if cand in _OCCLUSION_FIELD_ALIASES:
                        resolved_canon = cand
                        resolved_aliases = _OCCLUSION_FIELD_ALIASES[cand]
                        break
                    if cand in field_low_set or cand in occluded_low_set:
                        resolved_canon = cand
                        resolved_aliases = (cand,)
                        break
                if resolved_canon and resolved_canon not in seen_occ_claims:
                    seen_occ_claims.add(resolved_canon)
                    claimed_occ_targets.append((resolved_canon, resolved_aliases))
    for canon_target, target_aliases in claimed_occ_targets:
        matched_occ = any(alias in occluded_low_set for alias in target_aliases)
        checks.append(
            AlignmentCheck(
                id="doc.occlusion_target",
                stage="B",
                claim=f"brief-claimed occluded field {canon_target!r} is in ground_truth.occluded_fields",
                observed=f"matched={matched_occ}, occluded_count={len(occluded_low_set)}",
                verdict="PASS" if matched_occ else "FAIL",
                severity="BLOCK",
            )
        )

    # 10. P0-4: Prompt PO ID consistency — any PO ID explicitly cited in instruction/prompt
    #     must actually exist on the invoice (fields/page_text) or in world seeding (setup.py/world-ir.json).
    prompt_texts = [
        str(scenario_doc.get(pk) or "")
        for pk in ("instruction", "prompt")
        if isinstance(scenario_doc.get(pk), str) and str(scenario_doc.get(pk)).strip()
    ]
    cited_po_ids: list[str] = []
    seen_cited_pos: set[str] = set()
    for ptxt in prompt_texts:
        for m_po in _PROMPT_PO_ID_RE.finditer(ptxt):
            tok = m_po.group(0).strip()
            if not re.search(r"\d", tok):
                continue
            # P2-8: Ignore illustrative format examples (e.g. "(e.g., PO-2026-0001)", "such as PO-...")
            prefix_window = ptxt[max(0, m_po.start() - 32) : m_po.start()]
            if _PO_EXAMPLE_PREFIX_RE.search(prefix_window):
                continue
            tok_up = tok.upper()
            if tok_up not in seen_cited_pos:
                seen_cited_pos.add(tok_up)
                cited_po_ids.append(tok)
    if cited_po_ids:
        haystack_parts: list[str] = [str(ground_truth.get("page_text") or "")]
        if ground_truth.get("po_number"):
            haystack_parts.append(str(ground_truth["po_number"]))
        if isinstance(ground_truth.get("world_lookup_keys"), Mapping):
            haystack_parts.extend(str(v) for v in ground_truth["world_lookup_keys"].values() if v is not None)
        haystack_parts.extend(str(v) for v in fields.values() if v is not None)
        if world_dir is not None:
            wroot = Path(world_dir)
            sc_key_po = str(scenario_doc.get("scenario_key") or scenario_doc.get("key") or "").strip()
            if sc_key_po:
                sc_setup_p = wroot / "scenarios" / sc_key_po / "setup.py"
                if sc_setup_p.is_file():
                    try:
                        haystack_parts.append(sc_setup_p.read_text(encoding="utf-8"))
                    except OSError:
                        pass
            for wir_cand in (wroot / "seed" / "world-ir.json", wroot / "world-ir.json"):
                if wir_cand.is_file():
                    try:
                        haystack_parts.append(wir_cand.read_text(encoding="utf-8"))
                    except OSError:
                        pass
                    break
        haystack_upper = "\n".join(haystack_parts).upper()
        missing_po_ids = [
            po
            for po in cited_po_ids
            if not re.search(
                rf"(?<![A-Z0-9/-]){re.escape(po.upper())}(?![A-Z0-9/-])",
                haystack_upper,
            )
        ]
        checks.append(
            AlignmentCheck(
                id="doc.prompt_po_consistency",
                stage="B",
                claim="every PO ID cited in prompt/instruction exists on the invoice or in world seed",
                observed=(
                    f"cited_count={len(cited_po_ids)}, missing={missing_po_ids}"
                    if missing_po_ids
                    else f"cited_count={len(cited_po_ids)}, all_grounded=True"
                ),
                verdict="PASS" if not missing_po_ids else "FAIL",
                severity="BLOCK",
            )
        )

    return checks


def _audit_speech_stage_b(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    claims: Sequence[BriefClaim],
) -> list[AlignmentCheck]:
    checks: list[AlignmentCheck] = []
    meta = _merged_meta(scenario_doc, ground_truth)
    spec = (
        scenario_doc.get("materialization_spec", {}).get("spec", {})
        if isinstance(scenario_doc.get("materialization_spec"), Mapping)
        and isinstance(scenario_doc.get("materialization_spec", {}).get("spec"), Mapping)
        else {}
    )

    ref_texts = [
        str(ground_truth.get(k) or "")
        for k in ("reference", "spoken_form", "written_form", "romanized_form")
        if isinstance(ground_truth.get(k), str) and str(ground_truth.get(k)).strip()
    ]
    joined_ref = "\n".join(ref_texts)

    # 1. Speaker count vs distinct voices
    speaker_claims = _get_claims(claims, "Speakers")
    min_speakers = max((int(c.value["min"]) for c in speaker_claims), default=1)
    distinct_voices: set[str] = set()
    for vkey in ("voices", "tts_voices", "speaker_voices"):
        raw_v = meta.get(vkey) or ground_truth.get(vkey)
        if isinstance(raw_v, Mapping):
            for v in raw_v.values():
                if isinstance(v, str) and v.strip():
                    distinct_voices.add(v.strip())
        elif isinstance(raw_v, Sequence) and not isinstance(raw_v, (str, bytes)):
            for v in raw_v:
                if isinstance(v, str) and v.strip():
                    distinct_voices.add(v.strip())
    for single_v in ("voice", "voice_id", "tts_voice"):
        sv = meta.get(single_v) or ground_truth.get(single_v)
        if isinstance(sv, str) and sv.strip():
            distinct_voices.add(sv.strip())

    turns = ground_truth.get("turns") or meta.get("turns")
    distinct_speakers: set[str] = set()
    if isinstance(turns, Sequence) and not isinstance(turns, (str, bytes)):
        for t in turns:
            if isinstance(t, Mapping) and t.get("speaker"):
                distinct_speakers.add(str(t["speaker"]))
    obs_speakers = max(
        len(distinct_voices),
        len(distinct_speakers),
        int(meta.get("speaker_count") or ground_truth.get("speaker_count") or 0),
    )
    if min_speakers >= 2:
        # Must have >= min_speakers distinct voices (if voice metadata exists) and speakers
        voice_ok = (len(distinct_voices) >= min_speakers) if distinct_voices else (obs_speakers >= min_speakers)
        ok = obs_speakers >= min_speakers and voice_ok
        checks.append(
            AlignmentCheck(
                id="speech.speaker_count",
                stage="B",
                claim=f"speakers >= {min_speakers} with distinct voices",
                observed=f"speakers={obs_speakers}, distinct_voices={len(distinct_voices)}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )

    # 2. Duration range (or >= 15s for multi-turn dialogues)
    dur_raw = meta.get("duration_s")
    if dur_raw is None:
        dur_raw = ground_truth.get("duration_s")
    dur_s = float(dur_raw) if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool) else None
    dur_claims = _get_claims(claims, "DurationRange")
    if dur_claims and dur_s is not None:
        lo_s = float(dur_claims[0].value["min_s"])
        hi_s = float(dur_claims[0].value["max_s"])
        ok = (lo_s * 0.90) <= dur_s <= (hi_s * 1.10)
        checks.append(
            AlignmentCheck(
                id="speech.duration",
                stage="B",
                claim=f"duration_s in [{lo_s:.1f}, {hi_s:.1f}] (+/-10%)",
                observed=f"duration_s={dur_s:.2f}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )
    elif min_speakers >= 2 and dur_s is not None:
        ok = dur_s >= 15.0
        checks.append(
            AlignmentCheck(
                id="speech.duration",
                stage="B",
                claim="multi-turn dialogue duration_s >= 15.0",
                observed=f"duration_s={dur_s:.2f}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )

    # 3. Claimed entities present in reference transcript / entities
    ent_claims = _get_claims(claims, "Entities")
    if ent_claims:
        claimed_ents = sorted({e for c in ent_claims for e in c.value.get("entities", ())})
        gt_entities = ground_truth.get("entities") if isinstance(ground_truth.get("entities"), Mapping) else {}
        gt_ent_keys_low = {str(k).lower() for k in gt_entities}
        compact_ref = re.sub(r"[\s\-]+", "", joined_ref).upper()
        missing_ents: list[str] = []
        for ent in claimed_ents:
            if ent == "GSTIN":
                ok = bool(_GSTIN_TEXT_RE.search(joined_ref) or _GSTIN_TEXT_RE.search(compact_ref) or any("gstin" in k for k in gt_ent_keys_low))
            elif ent == "PAN":
                ok = bool(_PAN_TEXT_RE.search(joined_ref) or _PAN_TEXT_RE.search(compact_ref) or any("pan" in k for k in gt_ent_keys_low))
            elif ent == "IFSC":
                ok = bool(_IFSC_TEXT_RE.search(joined_ref) or _IFSC_TEXT_RE.search(compact_ref) or any("ifsc" in k for k in gt_ent_keys_low))
            elif ent == "crore":
                ok = bool(_CRORE_TEXT_RE.search(joined_ref))
            elif ent == "lakh":
                ok = bool(_LAKH_TEXT_RE.search(joined_ref))
            else:
                ok = True
            if not ok:
                missing_ents.append(ent)
        checks.append(
            AlignmentCheck(
                id="speech.claimed_entities",
                stage="B",
                claim=f"entities present in reference: {claimed_ents}",
                observed="all_present" if not missing_ents else f"missing={missing_ents}",
                verdict="PASS" if not missing_ents else "FAIL",
                severity="BLOCK",
            )
        )

    # 4. Telephony G.711 codec present if Telephony claimed
    if _get_claims(claims, "Telephony"):
        profile = str(
            meta.get("acoustic_profile")
            or meta.get("perturb_profile")
            or spec.get("acoustic_profile")
            or spec.get("perturb_profile")
            or ""
        ).lower()
        stages_blob = json.dumps(
            meta.get("stages") or meta.get("audio_pipeline") or meta.get("codec") or "",
            default=str,
        ).lower()
        has_codec = bool(
            re.search(r"g\.?711|ulaw|mulaw|alaw|telephony|call_center", f"{profile} {stages_blob}")
        )
        checks.append(
            AlignmentCheck(
                id="speech.telephony_codec",
                stage="B",
                claim="G.711 telephony codec stage applied",
                observed=f"profile={profile or 'none'}, has_codec={has_codec}",
                verdict="PASS" if has_codec else "FAIL",
                severity="BLOCK",
            )
        )

    # 5. Voice locale matches language (NEVER en-US for Hinglish/Hindi)
    lang_claims = _get_claims(claims, "Language")
    if lang_claims:
        claimed_langs = [str(c.value.get("language") or "").lower() for c in lang_claims]
        wants_indic = any(
            tok in lang
            for lang in claimed_langs
            for tok in ("hinglish", "hindi", "hi-in", "hi_in", "en-in")
        )
        if wants_indic:
            voice_strings = list(distinct_voices)
            meta_lang = str(
                meta.get("tts_language") or meta.get("effective_language") or meta.get("language") or ""
            ).strip()
            us_voices = [v for v in voice_strings if _US_VOICE_RE.search(v)]
            meta_is_us = bool(meta_lang and _US_VOICE_RE.search(meta_lang))
            ok = not us_voices and not meta_is_us
            checks.append(
                AlignmentCheck(
                    id="speech.voice_locale",
                    stage="B",
                    claim=f"non-en-US locale/voice for {claimed_langs}",
                    observed=f"voices={sorted(voice_strings)}, meta_lang={meta_lang or 'unset'}",
                    verdict="PASS" if ok else "FAIL",
                    severity="BLOCK",
                )
            )

    # 6. Silence ratio <= 0.35
    sil_raw = meta.get("silence_ratio")
    if sil_raw is None:
        sil_raw = ground_truth.get("silence_ratio")
    if isinstance(sil_raw, (int, float)) and not isinstance(sil_raw, bool):
        sil = float(sil_raw)
        checks.append(
            AlignmentCheck(
                id="speech.silence_ratio",
                stage="B",
                claim="silence_ratio <= 0.35",
                observed=f"silence_ratio={sil:.3f}",
                verdict="PASS" if sil <= 0.35 else "FAIL",
                severity="BLOCK",
            )
        )

    # 7. BargeIn -> overlap_ratio > 0
    if _get_claims(claims, "BargeIn"):
        ov_raw = meta.get("overlap_ratio")
        if ov_raw is None:
            ov_raw = ground_truth.get("overlap_ratio")
        ov = float(ov_raw) if isinstance(ov_raw, (int, float)) and not isinstance(ov_raw, bool) else 0.0
        checks.append(
            AlignmentCheck(
                id="speech.barge_in",
                stage="B",
                claim="overlap_ratio > 0 for barge-in dialogue",
                observed=f"overlap_ratio={ov:.3f}",
                verdict="PASS" if ov > 0.0 else "FAIL",
                severity="BLOCK",
            )
        )

    # 8. SelfRepair
    if _get_claims(claims, "SelfRepair"):
        has_repair_meta = bool(
            ground_truth.get("self_repair")
            or ground_truth.get("repaired_entities")
            or meta.get("self_repair")
        )
        has_repair_text = bool(_SELF_REPAIR_TEXT_RE.search(joined_ref))
        checks.append(
            AlignmentCheck(
                id="speech.self_repair",
                stage="B",
                claim="self-repair marker present in dialogue/GT",
                observed=f"has_repair_meta={has_repair_meta}, has_repair_text={has_repair_text}",
                verdict="PASS" if (has_repair_meta or has_repair_text) else "FAIL",
                severity="BLOCK",
            )
        )

    # 9. R2-P1-1: Prompt-to-verifier contract for spoken_entities.v1 & multi-speaker/crosstalk ASR
    instruction = _agent_instruction(scenario_doc)
    verifier_id = str(
        scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or ""
    ).strip().lower()
    if instruction:
        inst_low = instruction.lower()
        gt_entities = (
            ground_truth.get("entities")
            if isinstance(ground_truth.get("entities"), Mapping)
            else {}
        )
        if verifier_id == "spoken_entities.v1" and gt_entities:
            missing_keys: list[str] = []
            for ent_key in sorted(str(k).strip() for k in gt_entities if str(k).strip()):
                key_pat = re.compile(
                    r"\b" + r"[\s_-]+".join(re.escape(p) for p in ent_key.split("_")) + r"\b",
                    re.IGNORECASE,
                )
                if not key_pat.search(instruction):
                    missing_keys.append(ent_key)
            has_json_hint = bool(
                re.search(r"\b(?:json|object|keys?|fields?|extract)\b", inst_low)
                or ("{" in instruction and "}" in instruction)
            )
            ok_ent = (not missing_keys) and has_json_hint
            checks.append(
                AlignmentCheck(
                    id="speech.entities_prompt_contract",
                    stage="B",
                    claim="spoken_entities.v1 prompt specifies JSON extraction and all required entity keys",
                    observed=(
                        "all_entity_keys_prompted"
                        if ok_ent
                        else f"missing_keys={missing_keys}, has_json_hint={has_json_hint}"
                    ),
                    verdict="PASS" if ok_ent else "FAIL",
                    severity="BLOCK",
                )
            )

        target_speaker = str(
            ground_truth.get("target_speaker") or meta.get("target_speaker") or ""
        ).strip().lower()
        def _has_crosstalk_mutation(entries: Any) -> bool:
            if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
                return False
            for entry in entries:
                if isinstance(entry, Mapping):
                    op_name = str(entry.get("operator") or entry.get("op") or "").strip().lower()
                    if op_name == "call_center_crosstalk":
                        return True
                elif isinstance(entry, str) and entry.strip().lower() == "call_center_crosstalk":
                    return True
            return False

        stanza_mutations = (
            meta.get("acoustic_stanza", {}).get("mutations")
            if isinstance(meta.get("acoustic_stanza"), Mapping)
            else ()
        )
        has_crosstalk = bool(
            ground_truth.get("crosstalk")
            or ground_truth.get("has_crosstalk")
            or ground_truth.get("crosstalk_text")
            or meta.get("crosstalk")
            or meta.get("has_crosstalk")
            or meta.get("crosstalk_voice_id")
            or _has_crosstalk_mutation(stanza_mutations)
            or _has_crosstalk_mutation(ground_truth.get("mutations_applied"))
        )
        is_multi_speaker_or_crosstalk = (
            obs_speakers >= 2 or min_speakers >= 2 or has_crosstalk
        )
        if is_multi_speaker_or_crosstalk:
            speaker_tokens: list[str] = [
                r"\bforeground\b",
                r"\bprimary\s+speaker\b",
                r"\btarget\s+speaker\b",
                r"\bmain\s+speaker\b",
                r"\bignore\b.{0,30}\b(?:background|other|crosstalk|agent|second)\b",
                r"\bonly\s+(?:the\s+)?(?:caller|customer|agent|user|speaker)\b",
            ]
            if target_speaker:
                speaker_tokens.append(rf"\b{re.escape(target_speaker)}\b")
                if target_speaker in ("caller", "customer", "user"):
                    speaker_tokens.extend([r"\bcaller\b", r"\bcustomer\b", r"\buser\b"])
                elif target_speaker in ("agent", "representative", "support"):
                    speaker_tokens.extend([r"\bagent\b", r"\brepresentative\b", r"\bsupport\b"])
            else:
                speaker_tokens.extend([r"\bcaller\b", r"\bcustomer\b", r"\bagent\b"])
            names_target = any(re.search(pat, inst_low) for pat in speaker_tokens)
            checks.append(
                AlignmentCheck(
                    id="speech.target_speaker_prompt_contract",
                    stage="B",
                    claim="multi-speaker or crosstalk speech prompt specifies target/foreground speaker",
                    observed=f"names_target_speaker={names_target}",
                    verdict="PASS" if names_target else "FAIL",
                    severity="BLOCK",
                )
            )

    return checks


def _audit_vqa_and_ui_stage_b(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    claims: Sequence[BriefClaim],
) -> list[AlignmentCheck]:
    checks: list[AlignmentCheck] = []
    meta = _merged_meta(scenario_doc, ground_truth)
    instruction = _agent_instruction(scenario_doc)
    norm_instruction = _normalize_ws(instruction)
    verifier_id = str(
        scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or ""
    ).strip().lower()

    # 1. Panel count
    for claim in _get_claims(claims, "Panels"):
        expected_panels = int(claim.value["count"])
        raw_pc = (
            ground_truth.get("panel_count")
            or meta.get("panel_count")
            or (len(ground_truth["panels"]) if isinstance(ground_truth.get("panels"), Sequence) else None)
            or 1
        )
        pc = int(raw_pc)
        checks.append(
            AlignmentCheck(
                id="vqa.panel_count",
                stage="B",
                claim=f"panel_count == {expected_panels}",
                observed=f"panel_count={pc}",
                verdict="PASS" if pc == expected_panels else "FAIL",
                severity="BLOCK",
            )
        )

    # 2. Canvas dims (dashboard / chart)
    obs_w = meta.get("image_width") or ground_truth.get("image_width") or meta.get("canvas_width")
    obs_h = meta.get("image_height") or ground_truth.get("image_height") or meta.get("canvas_height")
    if (obs_w is None or obs_h is None) and isinstance(meta.get("viewport"), Mapping):
        obs_w = meta["viewport"].get("width")
        obs_h = meta["viewport"].get("height")
    for claim in _get_claims(claims, "Canvas"):
        exp_w, exp_h = int(claim.value["width"]), int(claim.value["height"])
        ok = obs_w == exp_w and obs_h == exp_h
        checks.append(
            AlignmentCheck(
                id="vqa.canvas_dims",
                stage="B",
                claim=f"canvas={exp_w}x{exp_h}",
                observed=f"canvas={obs_w}x{obs_h}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )

    # 3. P0-2: Every required task prompt MUST appear in instruction!
    tasks = ground_truth.get("tasks")
    if isinstance(tasks, Sequence) and not isinstance(tasks, (str, bytes)) and len(tasks) > 0:
        missing_task_indices: list[int] = []
        for idx, task in enumerate(tasks):
            if not isinstance(task, Mapping):
                continue
            if not bool(task.get("required", True)):
                continue
            t_prompt = str(task.get("prompt") or "").strip()
            if not t_prompt:
                continue
            if _normalize_ws(t_prompt) not in norm_instruction:
                missing_task_indices.append(idx)
        checks.append(
            AlignmentCheck(
                id="vqa.required_task_prompts",
                stage="B",
                claim="every required task prompt appears in instruction",
                observed=(
                    "all_required_tasks_asked"
                    if not missing_task_indices
                    else f"missing_required_task_indices={missing_task_indices}"
                ),
                verdict="PASS" if not missing_task_indices else "FAIL",
                severity="BLOCK",
            )
        )

    # 4. Footnote
    if _get_claims(claims, "Footnote"):
        has_footnote = bool(
            ground_truth.get("footnote")
            or ground_truth.get("footnotes")
            or ground_truth.get("restatement_note")
            or meta.get("footnote")
            or meta.get("has_footnote")
        )
        checks.append(
            AlignmentCheck(
                id="vqa.footnote",
                stage="B",
                claim="footnote present in ground_truth",
                observed=f"has_footnote={has_footnote}",
                verdict="PASS" if has_footnote else "FAIL",
                severity="BLOCK",
            )
        )

    # 5. SaaS UI Grounding checks
    all_brief_low = " ".join(t.lower() for _, t in _as_text_blobs(scenario_doc))
    ui_target_claims = _get_claims(claims, "UITarget")
    is_grounding_claim = bool(
        ui_target_claims
        or re.search(r"\bgrounding\b|\bbbox_grounding\b", all_brief_low)
    )
    grounding_targets = (
        ground_truth.get("grounding_targets")
        or ground_truth.get("interactive_elements")
        or ground_truth.get("elements")
        or ()
    )
    if ui_target_claims:
        target_labels: list[str] = []
        if isinstance(grounding_targets, Sequence) and not isinstance(grounding_targets, (str, bytes)):
            for el in grounding_targets:
                if isinstance(el, Mapping):
                    lbl = str(el.get("label") or el.get("text") or el.get("name") or "").strip()
                    if lbl:
                        target_labels.append(lbl)
                elif isinstance(el, str) and el.strip():
                    target_labels.append(el.strip())
        missing_targets = [
            str(c.value["label"])
            for c in ui_target_claims
            if not any(
                str(c.value["label"]).lower() in lbl.lower() or lbl.lower() == str(c.value["label"]).lower()
                for lbl in target_labels
            )
        ]
        checks.append(
            AlignmentCheck(
                id="ui.target_present",
                stage="B",
                claim=f"claimed UI targets present: {[c.value['label'] for c in ui_target_claims]}",
                observed="all_present" if not missing_targets else f"missing_targets={missing_targets}",
                verdict="PASS" if not missing_targets else "FAIL",
                severity="BLOCK",
            )
        )

    task_verifiers = (
        {
            str(t.get("verifier_id") or "").strip().lower()
            for t in tasks
            if isinstance(t, Mapping)
        }
        if isinstance(tasks, Sequence) and not isinstance(tasks, (str, bytes))
        else set()
    )
    has_bbox_grounding = verifier_id == "bbox_grounding.v1" or "bbox_grounding.v1" in task_verifiers
    if is_grounding_claim:
        checks.append(
            AlignmentCheck(
                id="ui.grounding_verifier",
                stage="B",
                claim="grounding claim maps to bbox_grounding.v1",
                observed=f"verifier_id={verifier_id or 'none'}, task_verifiers={sorted(task_verifiers)}",
                verdict="PASS" if has_bbox_grounding else "FAIL",
                severity="BLOCK",
            )
        )

    # NO fields JSON key list appended to a bbox_grounding.v1 (or UI grounding) prompt!
    if has_bbox_grounding or is_grounding_claim:
        has_fields_contract = bool(_FIELDS_CONTRACT_RE.search(instruction))
        checks.append(
            AlignmentCheck(
                id="ui.no_fields_contract_on_grounding",
                stage="B",
                claim="no fields JSON key list appended to bbox_grounding.v1 prompt",
                observed=f"has_fields_contract={has_fields_contract}",
                verdict="PASS" if not has_fields_contract else "FAIL",
                severity="BLOCK",
            )
        )

    # Viewport check
    for claim in _get_claims(claims, "Viewport"):
        exp_w, exp_h = int(claim.value["width"]), int(claim.value["height"])
        ok = obs_w == exp_w and obs_h == exp_h
        checks.append(
            AlignmentCheck(
                id="ui.viewport",
                stage="B",
                claim=f"viewport={exp_w}x{exp_h}",
                observed=f"viewport={obs_w}x{obs_h}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )

    # DisabledLookalike check (R2-P1-3: inspect disabled_targets & interactive_elements as well as grounding_targets!)
    if _get_claims(claims, "DisabledLookalike"):
        has_disabled = False
        for explicit_disabled_key in ("disabled_targets", "disabled_lookalikes"):
            raw_dis = ground_truth.get(explicit_disabled_key)
            if (
                isinstance(raw_dis, Sequence)
                and not isinstance(raw_dis, (str, bytes))
                and len(raw_dis) > 0
            ):
                has_disabled = True
                break
        if not has_disabled:
            for elem_source in (
                ground_truth.get("interactive_elements"),
                ground_truth.get("grounding_targets"),
                ground_truth.get("elements"),
            ):
                if isinstance(elem_source, Sequence) and not isinstance(elem_source, (str, bytes)):
                    if any(
                        isinstance(el, Mapping)
                        and (el.get("disabled") is True or el.get("aria_disabled") is True)
                        for el in elem_source
                    ):
                        has_disabled = True
                        break
        checks.append(
            AlignmentCheck(
                id="ui.disabled_lookalike",
                stage="B",
                claim="disabled/aria_disabled look-alike control present",
                observed=f"has_disabled={has_disabled}",
                verdict="PASS" if has_disabled else "FAIL",
                severity="BLOCK",
            )
        )

    return checks


_SQL_DDL_SKIP_KEYWORDS: frozenset[str] = frozenset(
    {
        "create",
        "table",
        "if",
        "not",
        "exists",
        "primary",
        "key",
        "foreign",
        "references",
        "unique",
        "check",
        "constraint",
        "index",
        "null",
        "default",
        "integer",
        "int",
        "bigint",
        "smallint",
        "text",
        "real",
        "numeric",
        "float",
        "double",
        "decimal",
        "boolean",
        "bool",
        "date",
        "datetime",
        "timestamp",
        "varchar",
        "char",
        "blob",
        "autoincrement",
    }
)

_SQL_GENERIC_BRIEF_WORDS: frozenset[str] = frozenset(
    {
        "value",
        "values",
        "semantics",
        "handling",
        "handled",
        "treated",
        "behavior",
        "behaviour",
        "check",
        "checks",
        "comparison",
        "comparisons",
        "fix",
        "bug",
        "bugs",
        "issue",
        "issues",
        "error",
        "errors",
        "trap",
        "traps",
        "row",
        "rows",
        "result",
        "results",
        "entry",
        "entries",
        "field",
        "fields",
        "column",
        "columns",
        "table",
        "tables",
        "query",
        "queries",
        "join",
        "joins",
        "filter",
        "filters",
        "predicate",
        "predicates",
        "aggregation",
        "rollup",
        "safe",
        "null",
        "nulls",
        "sqlite",
        "sql",
        "data",
        "records",
        "items",
        # Common English stopwords / connectors after "NULL" (P1-4)
        "for",
        "with",
        "from",
        "into",
        "onto",
        "over",
        "under",
        "when",
        "where",
        "which",
        "while",
        "that",
        "this",
        "these",
        "those",
        "are",
        "was",
        "were",
        "been",
        "being",
        "not",
        "all",
        "any",
        "and",
        "the",
        "per",
        "each",
        "every",
        "only",
        "also",
        "then",
        "than",
        "active",
        "inactive",
        "missing",
        "empty",
        "zero",
        "default",
        "defaults",
        "properly",
        "correctly",
        "calculation",
        "calculations",
    }
)


def _sql_column_variants(token: str) -> tuple[str, ...]:
    """Return singular/plural variants for SQL column matching (e.g. ``emails`` <-> ``email``)."""
    tok = token.strip().lower()
    if not tok:
        return ()
    variants: list[str] = [tok]
    if len(tok) > 4 and tok.endswith("ies"):
        variants.append(tok[:-3] + "y")
    elif len(tok) > 4 and tok.endswith("es"):
        variants.append(tok[:-2])
        variants.append(tok[:-1])
    elif len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        variants.append(tok[:-1])
    if not tok.endswith("s"):
        variants.append(tok + "s")
    return tuple(dict.fromkeys(variants))


def _matches_ddl_col(token: str, ddl_cols: set[str]) -> bool:
    for var in _sql_column_variants(token):
        if var in ddl_cols:
            return True
        for col in ddl_cols:
            if col == var or col.startswith(f"{var}_") or col.endswith(f"_{var}"):
                return True
    return False


def _extract_ddl_columns(ddl_sql: str) -> set[str]:
    """Extract lowercase column identifiers declared inside CREATE TABLE (...) statements."""
    cols: set[str] = set()
    if not ddl_sql:
        return cols
    for block_match in re.finditer(
        r"CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s+[`\"'\[]?[A-Za-z_][A-Za-z0-9_]*[`\"'\]]?\s*\((.*?)\)\s*;",
        ddl_sql,
        flags=re.IGNORECASE | re.DOTALL,
    ):
        body = block_match.group(1)
        for raw_part in body.split(","):
            part = raw_part.strip()
            if not part:
                continue
            m_col = re.match(r"^[`\"'\[]?([A-Za-z_][A-Za-z0-9_]*)[`\"'\]]?\s+([A-Za-z_]+)", part)
            if not m_col:
                continue
            cname = m_col.group(1).lower()
            if cname not in _SQL_DDL_SKIP_KEYWORDS:
                cols.add(cname)
    return cols


def _extract_sqlfix_claimed_columns(
    scenario_doc: Mapping[str, Any],
    ddl_cols: set[str],
) -> list[str]:
    """Extract concrete column/concept targets explicitly named in a SQLFix brief/title."""
    text_parts = [
        str(scenario_doc.get(k) or "")
        for k in ("name", "brief", "description", "tests")
        if isinstance(scenario_doc.get(k), str) and scenario_doc.get(k)
    ]
    combined = " \n ".join(text_parts)
    if not combined.strip():
        return []
    spaced_low = re.sub(r"[_/-]+", " ", combined).lower()
    claimed: list[str] = []

    def _add_col(token: str) -> None:
        tok = token.strip().lower()
        if len(tok) < 3 or tok in _SQL_GENERIC_BRIEF_WORDS or tok in _SQL_DDL_SKIP_KEYWORDS:
            return
        if tok not in claimed:
            claimed.append(tok)

    # 1. Any DDL column (or its non-generic root stem like "discount" from "discount_pct")
    #    explicitly named in the brief/title!
    for col in sorted(ddl_cols):
        if len(col) >= 4 and re.search(rf"\b{re.escape(col)}\b", combined, flags=re.IGNORECASE):
            _add_col(col)
            continue
        stem = col.split("_", 1)[0]
        if (
            "_" in col
            and len(stem) >= 5
            and stem not in _SQL_GENERIC_BRIEF_WORDS
            and re.search(rf"\b{re.escape(stem)}\b", spaced_low)
        ):
            _add_col(stem)

    # 2. Explicit backticked / quoted column identifiers (always checked)
    for pat in (
        r"\b(?:column|field)\s+[`'\"]([a-z][a-z0-9_]{2,})[`'\"]",
        r"`([a-z][a-z0-9_]{2,})`",
    ):
        for m in re.finditer(pat, combined, flags=re.IGNORECASE):
            _add_col(m.group(1))

    # 3. "NULL <concept>" / "NULL-semantics <concept>" (P1-4: filter stopwords + fold plurals against DDL)
    for m in re.finditer(
        r"\bnull(?:[\s_-]+semantics?)?\s+([a-z][a-z0-9_]{2,})\b",
        combined,
        flags=re.IGNORECASE,
    ):
        cand = m.group(1).strip().lower()
        if cand in _SQL_GENERIC_BRIEF_WORDS or cand in _SQL_DDL_SKIP_KEYWORDS:
            continue
        if ddl_cols and not _matches_ddl_col(cand, ddl_cols):
            continue
        # Normalize plural capture (e.g. "emails") to matching DDL column when available
        if ddl_cols:
            matched_var = next(
                (v for v in _sql_column_variants(cand) if v in ddl_cols),
                cand,
            )
            _add_col(matched_var)
        else:
            _add_col(cand)

    return claimed


_HYBRID_ERP_TOOL_KEYWORDS: tuple[str, ...] = (
    "lookup_po",
    "check_gstin",
    "post_invoice",
    "flag_discrepancy",
    "purchase_order",
    "erp",
)


def _audit_hybrid_world_seeding_stage_b(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    world_dir: str | Path | None,
) -> list[AlignmentCheck]:
    """P0-4: BLOCK hybrid tool-use + document scenarios if setup.py is an EMPTY_SETUP no-op
    AND the invoice's po_number does not exist in seed/world-ir.json."""
    if world_dir is None:
        return []
    root = Path(world_dir)
    if not root.is_dir():
        return []

    world_ir_path = (
        root / "seed" / "world-ir.json"
        if (root / "seed" / "world-ir.json").is_file()
        else (root / "world-ir.json" if (root / "world-ir.json").is_file() else None)
    )
    has_erp_tools = False
    tools_path = root / "tools.json"
    if tools_path.is_file():
        try:
            raw_tools = json.loads(tools_path.read_text(encoding="utf-8"))
            if isinstance(raw_tools, list):
                for item in raw_tools:
                    if not isinstance(item, Mapping):
                        continue
                    tname = str(item.get("name") or "").strip().lower()
                    if any(kw in tname for kw in _HYBRID_ERP_TOOL_KEYWORDS):
                        has_erp_tools = True
                        break
        except (OSError, ValueError):
            has_erp_tools = False

    if world_ir_path is None and not has_erp_tools:
        return []

    fields = ground_truth.get("fields") if isinstance(ground_truth.get("fields"), Mapping) else {}
    world_lookup_keys = (
        ground_truth.get("world_lookup_keys")
        if isinstance(ground_truth.get("world_lookup_keys"), Mapping)
        else {}
    )
    po_number = str(
        fields.get("po_number")
        or world_lookup_keys.get("po_number")
        or ground_truth.get("po_number")
        or ""
    ).strip()
    if not po_number:
        return []

    scenario_key = str(
        scenario_doc.get("scenario_key") or scenario_doc.get("key") or ""
    ).strip()
    if not scenario_key:
        return []
    setup_path = root / "scenarios" / scenario_key / "setup.py"
    setup_source = ""
    if setup_path.is_file():
        try:
            setup_source = setup_path.read_text(encoding="utf-8")
        except OSError:
            setup_source = ""
    setup_is_empty = is_empty_setup_source(setup_source)

    po_in_base_world = False
    if world_ir_path is not None:
        try:
            ir_text = world_ir_path.read_text(encoding="utf-8")
            ir_obj = json.loads(ir_text)
            if isinstance(ir_obj, Mapping) and isinstance(ir_obj.get("tables"), list):
                for tbl in ir_obj["tables"]:
                    if not isinstance(tbl, Mapping):
                        continue
                    for row in tbl.get("rows") or ():
                        if not isinstance(row, Mapping):
                            continue
                        vals = row.get("values") if isinstance(row.get("values"), Mapping) else row
                        for v in vals.values():
                            raw_v = v.get("value") if isinstance(v, Mapping) and "state" in v else v
                            if raw_v is not None and str(raw_v).strip() == po_number:
                                po_in_base_world = True
                                break
                        if po_in_base_world:
                            break
                    if po_in_base_world:
                        break
        except (OSError, ValueError):
            po_in_base_world = False

    # P1-A: Compute setup_seeds_po BEFORE the split=="test" INV-2 branch so a test-split
    # scenario whose PO row was stripped by P0-2 (while a non-graded vendors row remained,
    # or while grand_total/subtotal was graded) warns cleanly instead of deadlocking BLOCK!
    setup_seeds_po = (
        not setup_is_empty
        and (po_number in setup_source or "purchase_orders" in setup_source)
    )
    seeded_ok = po_in_base_world or setup_seeds_po
    split = str(scenario_doc.get("split") or "train").strip().lower()
    occluded_set = {
        str(k)
        for k in (ground_truth.get("occluded_fields") or ())
        if isinstance(k, str)
    }
    po_row_fields = ("po_number", "grand_total", "subtotal", "vendor_gstin", "vendor_name")
    any_po_row_field_graded = any(
        k in fields and k not in occluded_set for k in po_row_fields
    )
    if not seeded_ok and split == "test" and any_po_row_field_graded:
        return [
            AlignmentCheck(
                id="hybrid.world_seeding",
                stage="B",
                claim="hybrid document scenario seeds its invoice PO/world state without leaking test-split graded GT",
                observed=(
                    f"setup_empty={setup_is_empty}, setup_seeds_po={setup_seeds_po}, "
                    "po_in_base_world=False, test_split_graded_po_fields=True"
                ),
                verdict="WARN",
                severity="WARN",
            )
        ]
    return [
        AlignmentCheck(
            id="hybrid.world_seeding",
            stage="B",
            claim="hybrid document scenario seeds its invoice PO/world state in setup.py or base world-ir.json",
            observed=f"setup_empty={setup_is_empty}, setup_seeds_po={setup_seeds_po}, po_in_base_world={po_in_base_world}",
            verdict="PASS" if seeded_ok else "FAIL",
            severity="BLOCK",
        )
    ]


def _audit_procedural_stage_b(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    claims: Sequence[BriefClaim],
) -> list[AlignmentCheck]:
    checks: list[AlignmentCheck] = []
    meta = _merged_meta(scenario_doc, ground_truth)
    verifier_id = str(
        scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or ""
    ).strip().lower()

    # 1. Cards: requires_fraction matches claim
    if _get_claims(claims, "RequiresFraction"):
        req_frac = ground_truth.get("requires_fraction")
        if req_frac is None:
            req_frac = meta.get("requires_fraction")
        ok = req_frac is True
        checks.append(
            AlignmentCheck(
                id="proc.requires_fraction",
                stage="B",
                claim="requires_fraction == True",
                observed=f"requires_fraction={req_frac!r}",
                verdict="PASS" if ok else "FAIL",
                severity="BLOCK",
            )
        )

    # 2. Wordle: HardMode + Adversarial greedy failure >= 0.4 + zero family/suffix leak on ANY split
    is_wordle = verifier_id == "wordle_exact.v1" or "target_word" in ground_truth
    if is_wordle:
        if _get_claims(claims, "HardMode"):
            hm = bool(ground_truth.get("hard_mode"))
            checks.append(
                AlignmentCheck(
                    id="proc.wordle_hard_mode",
                    stage="B",
                    claim="ground_truth.hard_mode == True",
                    observed=f"hard_mode={hm}",
                    verdict="PASS" if hm else "FAIL",
                    severity="BLOCK",
                )
            )
        if _get_claims(claims, "Adversarial"):
            fail_rate_raw = (
                ground_truth.get("greedy_hard_mode_failure_rate")
                if ground_truth.get("greedy_hard_mode_failure_rate") is not None
                else meta.get("greedy_hard_mode_failure_rate")
            )
            fail_rate: float | None = (
                float(fail_rate_raw)
                if isinstance(fail_rate_raw, (int, float)) and not isinstance(fail_rate_raw, bool)
                else None
            )
            if fail_rate is None:
                target_word = str(ground_truth.get("target_word") or "").strip().lower()
                if len(target_word) == 5 and target_word.isalpha():
                    from ...synth.procedural.wordle import (  # noqa: PLC0415
                        greedy_hard_mode_failure_rate,
                    )

                    fail_rate = greedy_hard_mode_failure_rate(target_word, trials=10, seed=42)
            ok = fail_rate is not None and fail_rate >= 0.40
            checks.append(
                AlignmentCheck(
                    id="proc.wordle_adversarial",
                    stage="B",
                    claim="greedy_hard_mode_failure_rate >= 0.40 for adversarial Wordle",
                    observed="meets_threshold" if ok else "below_threshold",
                    verdict="PASS" if ok else "FAIL",
                    severity="BLOCK",
                )
            )

        # Zero Wordle family / suffix leak in ALL public scenario fields on ANY split!
        leak_categories: set[str] = set()
        target_word = str(ground_truth.get("target_word") or "").strip().lower()
        public_text_fields: list[tuple[str, str]] = []
        for field_name in (
            "name",
            "brief",
            "description",
            "use_case",
            "instruction",
            "prompt",
            "tests",
        ):
            raw_val = scenario_doc.get(field_name)
            if isinstance(raw_val, str) and raw_val.strip():
                public_text_fields.append((field_name, raw_val))
        for list_field in ("tags", "keywords"):
            raw_list = scenario_doc.get(list_field)
            if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)):
                joined = " ".join(
                    str(item).strip()
                    for item in raw_list
                    if isinstance(item, str) and item.strip()
                )
                if joined:
                    public_text_fields.append((list_field, joined))

        from .materialization import (  # noqa: PLC0415
            _WORDLE_STANDARD_BOILERPLATE_WORDS,
            _matches_wordle_suffix_phrase,
        )

        word_family = str(ground_truth.get("word_family") or "").strip()
        for field_name, field_text in public_text_fields:
            if _WORDLE_FAMILY_PATTERN_RE.search(field_text):
                leak_categories.add(f"family_pattern:{field_name}")
            if _matches_wordle_suffix_phrase(
                field_text, target_word=target_word, word_family=word_family
            ):
                leak_categories.add(f"suffix_hint:{field_name}")
            if target_word and re.search(
                rf"(?<!\w){re.escape(target_word)}(?!\w)", field_text, re.IGNORECASE
            ):
                if target_word not in _WORDLE_STANDARD_BOILERPLATE_WORDS:
                    leak_categories.add(f"target_word:{field_name}")
                else:
                    explicit_leak_pat = re.compile(
                        rf"(?:['\"`]{re.escape(target_word)}['\"`]"
                        rf"|\b{re.escape(target_word.upper())}\b"
                        rf"|(?:target|answer|secret|word)\s*(?:is|=|:)\s*['\"`]?{re.escape(target_word)}\b)"
                    )
                    if explicit_leak_pat.search(field_text):
                        leak_categories.add(f"target_word:{field_name}")

        def _has_word_family_key(node: Any) -> bool:
            if isinstance(node, Mapping):
                for k, v in node.items():
                    if str(k).lower() in ("word_family", "rhyming_family"):
                        return True
                    if _has_word_family_key(v):
                        return True
            elif isinstance(node, (list, tuple)):
                return any(_has_word_family_key(item) for item in node)
            return False

        for container_name in ("metadata", "quality"):
            if _has_word_family_key(scenario_doc.get(container_name)):
                leak_categories.add(f"word_family_key:{container_name}")

        checks.append(
            AlignmentCheck(
                id="proc.wordle_family_leak",
                stage="B",
                claim="zero Wordle family/suffix or target_word leaks in public scenario fields (any split)",
                observed="clean" if not leak_categories else f"leak_categories={sorted(leak_categories)}",
                verdict="PASS" if not leak_categories else "FAIL",
                severity="BLOCK",
            )
        )

    # 3. SQLFix narrative vs buggy_sql & oracle_sql (including S10 #12 decoy-column check!)
    buggy_sql = str(ground_truth.get("buggy_sql") or "")
    oracle_sql = ""
    for sk in ("fixed_sql", "solution_sql", "reference_sql", "oracle_sql"):
        sv = ground_truth.get(sk)
        if isinstance(sv, str) and sv.strip():
            oracle_sql = sv.strip()
            break
    is_sqlfix = verifier_id == "sqlfix_result.v1" or bool(buggy_sql)

    for claim in _get_claims(claims, "BugClass"):
        constructs = list(claim.value.get("sql_constructs") or ())
        if constructs and buggy_sql:
            missing = [c for c in constructs if c.lower() not in buggy_sql.lower()]
            checks.append(
                AlignmentCheck(
                    id="proc.sqlfix_narrative",
                    stage="B",
                    claim=f"SQL constructs {constructs} present in buggy_sql",
                    observed="present" if not missing else f"missing={missing}",
                    verdict="PASS" if not missing else "FAIL",
                    severity="BLOCK",
                )
            )

    if is_sqlfix and (buggy_sql or oracle_sql):
        sql_corpus = f"{buggy_sql}\n{oracle_sql}".lower()
        ddl_sql = str(ground_truth.get("ddl_sql") or "")
        ddl_cols = _extract_ddl_columns(ddl_sql)
        claimed_cols = _extract_sqlfix_claimed_columns(scenario_doc, ddl_cols)
        if claimed_cols:
            missing_cols = [
                col
                for col in claimed_cols
                if not any(
                    re.search(rf"\b{re.escape(var)}[a-z0-9_]*\b", sql_corpus)
                    for var in _sql_column_variants(col)
                )
            ]
            checks.append(
                AlignmentCheck(
                    id="proc.sqlfix_column_alignment",
                    stage="B",
                    claim=f"SQLFix brief columns/concepts {claimed_cols} referenced in buggy_sql or oracle_sql",
                    observed="present" if not missing_cols else f"missing_from_sql={missing_cols}",
                    verdict="PASS" if not missing_cols else "FAIL",
                    severity="BLOCK",
                )
            )
        brief_title = " ".join(
            str(scenario_doc.get(k) or "")
            for k in ("name", "brief", "description")
            if isinstance(scenario_doc.get(k), str)
        )
        if re.search(r"\bnull(?:[\s_-]+semantics?|[\s_-]+values?|[\s_-]+handling)\b", brief_title, re.IGNORECASE):
            has_null_concept = bool(
                re.search(
                    r"\b(?:null|coalesce|ifnull|nullif|not\s+in|is\s+(?:not\s+)?distinct\s+from)\b",
                    sql_corpus,
                    re.IGNORECASE,
                )
            )
            checks.append(
                AlignmentCheck(
                    id="proc.sqlfix_null_concept",
                    stage="B",
                    claim="SQLFix NULL-semantics brief references NULL/COALESCE/IFNULL/NOT IN in SQL",
                    observed=f"has_null_concept={has_null_concept}",
                    verdict="PASS" if has_null_concept else "FAIL",
                    severity="BLOCK",
                )
            )

    return checks


# ---------------------------------------------------------------------------
# Stage C: Real Oracle Positive/Negative Control + Sub-Goal Resolution
# ---------------------------------------------------------------------------


def _bbox_to_xyxy_list(raw_bbox: Any) -> list[float] | None:
    if isinstance(raw_bbox, list) and raw_bbox and isinstance(raw_bbox[0], (list, dict)):
        raw_bbox = raw_bbox[0]
    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        try:
            vals = [float(v) for v in raw_bbox]
        except (TypeError, ValueError):
            return None
        if vals[2] > vals[0] and vals[3] > vals[1]:
            return vals
        return None
    if isinstance(raw_bbox, Mapping):
        if all(k in raw_bbox for k in ("x1", "y1", "x2", "y2")):
            try:
                vals = [float(raw_bbox[k]) for k in ("x1", "y1", "x2", "y2")]
                return vals if vals[2] > vals[0] and vals[3] > vals[1] else None
            except (TypeError, ValueError):
                return None
        if all(k in raw_bbox for k in ("x", "y", "width", "height")):
            try:
                x, y = float(raw_bbox["x"]), float(raw_bbox["y"])
                w, h = float(raw_bbox["width"]), float(raw_bbox["height"])
                return [x, y, x + w, y + h] if w > 0 and h > 0 else None
            except (TypeError, ValueError):
                return None
    return None


def _oracle_answer_for_single(
    verifier_id: str,
    ground_truth: Mapping[str, Any],
    *,
    instruction: str = "",
    inside_multitask: bool = False,
) -> tuple[str | None, dict[str, Any] | None]:
    """Construct the exact positive oracle answer & procedural_state for one verifier
    in the EXACT agent-facing JSON prompt shape (P0-3)."""
    vid = verifier_id.strip().lower()

    if vid in ("document_fields.v1", "document_fields_with_damage.v1"):
        ref_fields = ground_truth.get("fields")
        if ref_fields is None and isinstance(ground_truth.get("primary_reference"), Mapping):
            ref_fields = ground_truth["primary_reference"]
        if not isinstance(ref_fields, Mapping):
            return None, None
        occ = set(str(k) for k in (ground_truth.get("occluded_fields") or ()))
        ans_obj = {
            str(k): (None if (vid == "document_fields_with_damage.v1" and str(k) in occ) else v)
            for k, v in ref_fields.items()
        }
        if (
            instruction
            and re.search(r"""["']fields["']\s*:""", instruction)
            and "fields" not in ans_obj
        ):
            return json.dumps({"fields": ans_obj}, default=str), None
        return json.dumps(ans_obj, default=str), None

    if vid in ("asr_error_rate.v1", "fleurs_asr.v1"):
        for k in ("reference", "spoken_form", "written_form", "romanized_form"):
            val = ground_truth.get(k)
            if isinstance(val, str) and val.strip():
                if instruction and re.search(r"""["']transcript["']\s*:""", instruction):
                    return json.dumps({"transcript": val.strip()}, ensure_ascii=False), None
                return val.strip(), None
        return None, None

    if vid == "spoken_entities.v1":
        ref_ent = (
            ground_truth.get("entities")
            or ground_truth.get("fields")
            or ground_truth.get("reference")
            or ground_truth.get("primary_reference")
        )
        if isinstance(ref_ent, Mapping):
            ent_dict = dict(ref_ent)
            if not any(k in ("transcript", "entities") for k in ent_dict):
                ref_transcript = str(
                    ground_truth.get("reference")
                    or ground_truth.get("spoken_form")
                    or ground_truth.get("written_form")
                    or ""
                ).strip()
                return (
                    json.dumps(
                        {"transcript": ref_transcript, "entities": ent_dict},
                        default=str,
                        ensure_ascii=False,
                    ),
                    None,
                )
            return json.dumps(ent_dict, default=str, ensure_ascii=False), None
        return None, None

    if vid == "mcq_vqa.v1":
        ref_val = ground_truth.get("reference")
        if ref_val is None:
            ref_val = ground_truth.get("primary_reference")
        if ref_val is None:
            ref_val = ground_truth.get("value")
        if ref_val is None:
            return None, None
        ref_str = str(ref_val).strip()
        if inside_multitask:
            return ref_str, None
        return json.dumps({"answer": ref_str}), None

    if vid == "numeric_answer.v1":
        ref_val = ground_truth.get("reference")
        if ref_val is None:
            ref_val = ground_truth.get("primary_reference")
        if ref_val is None:
            ref_val = ground_truth.get("value")
        if ref_val is None:
            return None, None
        if inside_multitask:
            return str(ref_val), None
        return json.dumps({"answer": ref_val}, default=str), None

    if vid == "exact_match.v1":
        ref_val = ground_truth.get("reference")
        if ref_val is None:
            ref_val = ground_truth.get("primary_reference")
        if ref_val is None:
            ref_val = ground_truth.get("value")
        return (str(ref_val), None) if ref_val is not None else (None, None)

    if vid == "bbox_grounding.v1":
        ref_bbox = None
        for bk in ("target_bbox", "bbox", "target_boxes", "boxes", "reference", "primary_reference"):
            if ground_truth.get(bk) is not None:
                ref_bbox = ground_truth[bk]
                break
        if ref_bbox is None:
            return None, None
        xyxy = _bbox_to_xyxy_list(ref_bbox)
        if xyxy is not None:
            cx = round((xyxy[0] + xyxy[2]) / 2.0, 2)
            cy = round((xyxy[1] + xyxy[3]) / 2.0, 2)
            return json.dumps({"x": cx, "y": cy, "bbox": xyxy}), None
        if isinstance(ref_bbox, (list, tuple)) and len(ref_bbox) == 2:
            try:
                return json.dumps({"x": float(ref_bbox[0]), "y": float(ref_bbox[1])}), None
            except (TypeError, ValueError):
                pass
        return json.dumps(ref_bbox), None

    if vid in ("layout_detection.v1", "layout_detection_f1.v1"):
        for bk in ("primary_reference", "layout_regions", "regions", "boxes", "reference"):
            if ground_truth.get(bk) is not None:
                return json.dumps(ground_truth[bk]), None
        return None, None

    if vid == "table_qa.v1":
        for tk in ("cells", "table", "rows", "reference", "primary_reference"):
            if ground_truth.get(tk) is not None:
                return json.dumps(ground_truth[tk], default=str), None
        return None, None

    if vid in ("ocr_cer.v1", "sarvam_ocr.v1", "multilingual_ocr.v1", "latex_ocr_cer.v1"):
        ref_txt = ground_truth.get("latex") or ground_truth.get("page_text") or ground_truth.get("reference")
        return (str(ref_txt), None) if ref_txt is not None else (None, None)

    if vid == "wordle_exact.v1":
        from ...bench.runners.game import WORDLE_50_WORDS, WORDLE_WORD_LENGTH, wordle_feedback  # noqa: PLC0415
        from ...synth.procedural.wordle import (  # noqa: PLC0415
            load_wordle_allowed_guesses,
            load_wordle_answer_words,
        )

        tw = str(ground_truth.get("target_word") or "").strip().lower()
        if len(tw) != WORDLE_WORD_LENGTH or not (tw.isascii() and tw.isalpha()):
            return None, None
        raw_enforce_dict = ground_truth.get("enforce_dictionary")
        enforce_dict = True if raw_enforce_dict is None else bool(raw_enforce_dict)
        if enforce_dict:
            allowed_words = (
                frozenset(load_wordle_allowed_guesses())
                | frozenset(load_wordle_answer_words())
                | frozenset(WORDLE_50_WORDS)
            )
            if tw not in allowed_words:
                return None, None
        fb = wordle_feedback(tw, tw)
        if len(fb) != WORDLE_WORD_LENGTH or not all(tag == "correct" for tag in fb):
            return None, None
        # Grade submitting the real target_word through wordle_exact.v1 without fabricated state!
        return tw, None

    if vid in ("card_arithmetic.v1", "card_expression_verifier.v1"):
        for sk in ("solution", "example_solution", "oracle_expression", "reference"):
            sv = ground_truth.get(sk)
            if isinstance(sv, str) and sv.strip():
                return sv.strip(), None
        cards = ground_truth.get("cards") or ground_truth.get("card_values")
        target = ground_truth.get("target")
        if isinstance(cards, Sequence) and not isinstance(cards, (str, bytes)) and target is not None:
            ranks = [
                int(c["rank"]) if isinstance(c, Mapping) else int(c)
                for c in cards
            ]
            from ...bench.runners._cards.solver import solve  # noqa: PLC0415

            sol = solve(ranks, int(target), time_limit=1.0)
            if sol:
                return str(sol), None
        return None, None

    if vid == "sqlfix_result.v1":
        for sk in ("fixed_sql", "solution_sql", "reference_sql", "oracle_sql"):
            sv = ground_truth.get(sk)
            if isinstance(sv, str) and sv.strip():
                return sv.strip(), None
        return None, None

    if vid == "portsim_berth.v1":
        return _verify_portsim_oracle_state(ground_truth)

    if vid == "airops_recovery.v1":
        return _verify_airops_oracle_state(ground_truth)

    ref_any = ground_truth.get("reference", ground_truth.get("primary_reference", ground_truth.get("value")))
    if ref_any is not None:
        return (json.dumps(ref_any, default=str) if isinstance(ref_any, (dict, list)) else str(ref_any)), None
    return None, None


def _construct_oracle_answer(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    instruction = _agent_instruction(scenario_doc)
    raw_tasks = ground_truth.get("tasks")
    if isinstance(raw_tasks, list) and len(raw_tasks) > 0:
        parent_vid = str(
            scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or "multimodal_vqa.v1"
        ).strip()
        # P0-3: When a scenario wraps a single task inside `tasks: [task]`, exercise the exact
        # single-task agent-facing JSON shape (e.g. {"answer": "B"} or {"x":..,"y":..,"bbox":[..]})
        # unless the instruction explicitly demands the multi-task {"answers": {...}} container!
        if (
            len(raw_tasks) == 1
            and isinstance(raw_tasks[0], Mapping)
            and not re.search(r"""["']answers["']\s*:""", instruction)
        ):
            only_task = raw_tasks[0]
            sub_vid = str(only_task.get("verifier_id") or parent_vid).strip()
            return _oracle_answer_for_single(
                sub_vid,
                only_task,
                instruction=instruction,
                inside_multitask=False,
            )
        answers_map: dict[str, Any] = {}
        for idx, task in enumerate(raw_tasks):
            if not isinstance(task, Mapping):
                return None, None
            sub_vid = str(task.get("verifier_id") or parent_vid).strip()
            sub_ans, _ = _oracle_answer_for_single(
                sub_vid,
                task,
                instruction=instruction,
                inside_multitask=True,
            )
            if sub_ans is None:
                return None, None
            task_key = next(
                (
                    str(task[fn]).strip()
                    for fn in ("answer_key", "id", "task_id", "key", "name", "task_kind")
                    if isinstance(task.get(fn), str) and str(task[fn]).strip()
                ),
                f"task:{idx}:{sub_vid}",
            )
            answers_map[task_key] = sub_ans
        return json.dumps({"answers": answers_map}), None

    verifier_id = str(
        scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or "exact_match.v1"
    ).strip()
    return _oracle_answer_for_single(
        verifier_id,
        ground_truth,
        instruction=instruction,
        inside_multitask=False,
    )


def _parse_finite_nonneg_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _verify_portsim_oracle_state(
    ground_truth: Mapping[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    """Deterministically verify a PortSim task schema and replay its optimal plan when world_init exists."""
    vf = (
        ground_truth.get("verifier_payload")
        if isinstance(ground_truth.get("verifier_payload"), Mapping)
        else {}
    )
    proven_opt = vf.get("proven_optimal", ground_truth.get("proven_optimal"))
    if proven_opt is False:
        return None, None

    raw_opt = next(
        (
            cand
            for cand in (
                vf.get("optimal_objective"),
                vf.get("optimal_cost"),
                ground_truth.get("optimal_cost"),
                ground_truth.get("oracle_cost"),
            )
            if cand is not None
        ),
        None,
    )
    opt_cost = _parse_finite_nonneg_float(raw_opt)
    if opt_cost is None:
        return None, None

    raw_naive = vf.get("naive_cost", ground_truth.get("naive_cost"))
    if raw_naive is not None:
        naive_cost = _parse_finite_nonneg_float(raw_naive)
        if naive_cost is None or naive_cost + 1e-6 < opt_cost:
            return None, None

    optimal_plan = ground_truth.get("optimal_plan")
    if optimal_plan is None and isinstance(vf.get("reference"), Mapping):
        optimal_plan = vf["reference"].get("optimal_plan")
    if not isinstance(optimal_plan, Sequence) or isinstance(optimal_plan, (str, bytes)) or not optimal_plan:
        return None, None

    world_init = ground_truth.get("world_init")
    if isinstance(world_init, Mapping):
        vessels = world_init.get("ships") or world_init.get("vessels")
        if (
            not str(world_init.get("task_id") or "").strip()
            or not isinstance(vessels, Sequence)
            or isinstance(vessels, (str, bytes))
            or not vessels
        ):
            return None, None
        if not all(isinstance(row, Mapping) for row in optimal_plan):
            return None, None

        # Procedural CP-SAT plans use {"ship", "section", "berth_hour"}; bundled runner plans use
        # {"vessel_id", "berth_id", "start_hour"}. Replay BOTH through real PortSimWorld!
        uses_procedural_rows = all(
            "ship" in row and "section" in row and "berth_hour" in row
            for row in optimal_plan
        )
        if uses_procedural_rows:
            from ...synth.procedural.portsim import replay_portsim_plan_in_world  # noqa: PLC0415

            try:
                charge, verdict = replay_portsim_plan_in_world(
                    world_init,
                    vf or {"task_id": str(world_init["task_id"]), "optimal_cost": opt_cost},
                    optimal_plan,
                )
            except Exception:  # noqa: BLE001
                return None, None
            crane_probs = list(charge.get("crane_pool_problems") or ())
            audit_ok = bool(verdict.get("grading_status") == "graded" and not crane_probs)
            return "optimal", {
                "audit": {"ok": audit_ok, "problems": crane_probs},
                "charge": dict(charge),
            }

        from ...bench.runners._sim import PortSimWorld  # noqa: PLC0415

        try:
            world = PortSimWorld(dict(world_init))
            for row in optimal_plan:
                vid = str(row.get("vessel_id") or "").strip()
                bid = str(row.get("berth_id") or "").strip()
                if not vid or not bid or "start_hour" not in row:
                    return None, None
                world.assign_berth(
                    vessel_id=vid,
                    berth_id=bid,
                    start_hour=int(row["start_hour"]),
                    cranes=int(row.get("cranes") or 1),
                )
            while not world.done_watches:
                world.advance()
            real_audit = world.audit()
            real_charge = world.charge()
        except Exception:  # noqa: BLE001
            return None, None
        return "optimal", {
            "audit": dict(real_audit),
            "charge": dict(real_charge),
        }

    # Schema-only fixture (no world_init): validated finite non-negative optimal_cost + non-empty optimal_plan.
    return "optimal", {
        "audit": {"ok": True},
        "charge": {"feasible": True, "charged_cost": opt_cost, "clean_fraction": 1.0},
    }


def _verify_airops_oracle_state(
    ground_truth: Mapping[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    """Deterministically verify an AirOps task schema and replay optimal_deps through AirOpsWorld."""
    vf = (
        ground_truth.get("verifier_payload")
        if isinstance(ground_truth.get("verifier_payload"), Mapping)
        else {}
    )
    ref = vf.get("reference") if isinstance(vf.get("reference"), Mapping) else {}
    proven_opt = vf.get("proven_optimal", ground_truth.get("proven_optimal"))
    if proven_opt is False:
        return None, None

    anchor_raw = next(
        (
            cand
            for cand in (
                vf.get("anchor_cost"),
                ground_truth.get("anchor_cost"),
                vf.get("optimal_objective"),
                vf.get("optimal_cost"),
                ground_truth.get("optimal_cost"),
                ground_truth.get("oracle_cost"),
            )
            if cand is not None
        ),
        None,
    )
    floor_raw = next(
        (
            cand
            for cand in (
                vf.get("floor_cost"),
                ground_truth.get("floor_cost"),
                anchor_raw,
            )
            if cand is not None
        ),
        None,
    )
    anchor_cost = _parse_finite_nonneg_float(anchor_raw)
    floor_cost = _parse_finite_nonneg_float(floor_raw)
    if anchor_cost is None or floor_cost is None or floor_cost > anchor_cost + 1e-6:
        return None, None

    deps: Mapping[str, Any] | None = None
    for cand_deps in (
        vf.get("optimal_deps"),
        vf.get("floor_deps"),
        ref.get("optimal_deps"),
        ref.get("floor_deps"),
        ground_truth.get("optimal_deps"),
        ground_truth.get("floor_deps"),
    ):
        if isinstance(cand_deps, Mapping) and cand_deps:
            deps = cand_deps
            break

    world_init = ground_truth.get("world_init")
    if isinstance(world_init, Mapping):
        flights = world_init.get("flights")
        tails = world_init.get("tails") or world_init.get("aircraft")
        if (
            not str(world_init.get("task_id") or "").strip()
            or not isinstance(flights, Sequence)
            or isinstance(flights, (str, bytes))
            or not flights
            or not isinstance(tails, Sequence)
            or isinstance(tails, (str, bytes))
            or not tails
        ):
            return None, None
        from ...bench.runners._sim import AirOpsWorld  # noqa: PLC0415

        try:
            world = AirOpsWorld(dict(world_init))
            tail_ids = [
                str(t["id"] if isinstance(t, Mapping) else t)
                for t in tails
                if (t.get("id") if isinstance(t, Mapping) else t)
            ]
            if not tail_ids:
                return None, None
            default_tail = tail_ids[0]
            if deps is not None:
                for flight in flights:
                    if not isinstance(flight, Mapping):
                        return None, None
                    fid = str(flight.get("id") or "").strip()
                    if not fid or fid not in deps:
                        continue
                    dep_val = deps[fid]
                    if dep_val is None:
                        world.cancel_flight(fid)
                    else:
                        tail_id = str(
                            flight.get("tail_id") or flight.get("tail") or default_tail
                        )
                        world.reassign_flight(
                            flight_id=fid,
                            tail_id=tail_id,
                            dep_min=int(dep_val),
                        )
            else:
                # Deterministic greedy recovery replay on real AirOpsWorld when optimal_deps is not stored:
                # resolve real outage / earliest-departure conflicts using available tails.
                outages = [
                    o for o in (world_init.get("outages") or ()) if isinstance(o, Mapping)
                ]
                for flight in flights:
                    if not isinstance(flight, Mapping):
                        return None, None
                    fid = str(flight.get("id") or "").strip()
                    if not fid:
                        continue
                    orig_tail = str(flight.get("tail_id") or flight.get("tail") or default_tail)
                    sched_dep = int(flight.get("scheduled_dep_min", 0))
                    earliest_dep = int(flight.get("earliest_dep_min", sched_dep))
                    dur = int(flight.get("duration_min", 60))
                    dep = max(sched_dep, earliest_dep)
                    arr = dep + dur
                    has_outage = any(
                        str(o.get("tail_id")) == orig_tail
                        and not (arr <= int(o["start"]) or dep >= int(o["end"]))
                        for o in outages
                    )
                    chosen_tail = orig_tail
                    if has_outage:
                        for cand_tail in tail_ids:
                            cand_blocked = any(
                                str(o.get("tail_id")) == cand_tail
                                and not (arr <= int(o["start"]) or dep >= int(o["end"]))
                                for o in outages
                            )
                            if not cand_blocked:
                                chosen_tail = cand_tail
                                break
                    if chosen_tail != orig_tail or dep != sched_dep:
                        world.reassign_flight(
                            flight_id=fid,
                            tail_id=chosen_tail,
                            dep_min=dep,
                        )
            while not world.done_watches:
                world.advance()
            real_audit = world.audit()
            real_charge = world.charge()
        except Exception:  # noqa: BLE001
            return None, None
        return "optimal", {
            "audit": dict(real_audit),
            "charge": dict(real_charge),
        }

    # Schema-only fixture (no world_init): require valid non-empty schedule contract.
    optimal_plan = ground_truth.get("optimal_plan")
    has_schedule = bool(deps) or (
        isinstance(optimal_plan, Sequence)
        and not isinstance(optimal_plan, (str, bytes))
        and len(optimal_plan) > 0
    )
    if not has_schedule:
        return None, None
    return "optimal", {
        "audit": {"ok": True},
        "charge": {"feasible": True, "charged_cost": floor_cost, "clean_fraction": 1.0},
    }


def _negative_procedural_state(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
) -> dict[str, Any] | None:
    vid = str(scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or "").strip().lower()
    if vid == "wordle_exact.v1":
        # Real wordle_exact.v1 grading with procedural_state=None evaluates the answer directly.
        return None
    if vid == "portsim_berth.v1":
        world_init = ground_truth.get("world_init")
        vf = (
            ground_truth.get("verifier_payload")
            if isinstance(ground_truth.get("verifier_payload"), Mapping)
            else {}
        )
        if isinstance(world_init, Mapping):
            # R2-P1-5: When world_init exists, ALWAYS return the real no-op simulator replay result;
            # never fall back to fabricated {"feasible": False, "charged_cost": 1e9}!
            try:
                if world_init.get("ships") is not None:
                    from ...synth.procedural.portsim import replay_portsim_plan_in_world  # noqa: PLC0415

                    charge, verdict = replay_portsim_plan_in_world(
                        world_init,
                        vf or {"task_id": str(world_init.get("task_id") or "")},
                        (),
                    )
                    audit_ok = bool(verdict.get("grading_status") == "graded")
                    return {"audit": {"ok": audit_ok}, "charge": dict(charge)}
                from ...bench.runners._sim import PortSimWorld  # noqa: PLC0415

                world = PortSimWorld(dict(world_init))
                while not world.done_watches:
                    world.advance()
                return {"audit": dict(world.audit()), "charge": dict(world.charge())}
            except Exception as exc:  # noqa: BLE001
                return {
                    "audit": {"ok": False, "problems": [f"negative_control_simulator_error:{type(exc).__name__}"]},
                    "charge": {},
                }
        return {
            "audit": {"ok": True},
            "charge": {"feasible": False, "charged_cost": 1e9, "clean_fraction": 0.0},
        }
    if vid == "airops_recovery.v1":
        world_init = ground_truth.get("world_init")
        if isinstance(world_init, Mapping):
            # R2-P1-5: Always return the real no-op AirOpsWorld replay result (if no-op is feasible
            # and passes threshold, negative_control MUST FAIL as vacuous!).
            from ...bench.runners._sim import AirOpsWorld  # noqa: PLC0415

            try:
                world = AirOpsWorld(dict(world_init))
                while not world.done_watches:
                    world.advance()
                return {"audit": dict(world.audit()), "charge": dict(world.charge())}
            except Exception as exc:  # noqa: BLE001
                return {
                    "audit": {"ok": False, "problems": [f"negative_control_simulator_error:{type(exc).__name__}"]},
                    "charge": {},
                }
        return {
            "audit": {"ok": True},
            "charge": {"feasible": False, "charged_cost": 1e9, "clean_fraction": 0.0},
        }
    return None


def _declared_resolvable_sub_goals(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    world_dir: str | Path | None = None,
) -> list[str]:
    """Return declared sub-goals that must resolve to an emitted corpus verifier check.

    P0-7 + P1-1: Covers BOTH prefixed (`field:`, `entity:`, `check:`) AND unprefixed
    sub-goals (e.g. `asr_error_rate.v1` on a `spoken_entities.v1` scenario or S6
    `chart_scale_attribution`), exempting only:
    - hybrid world-predicate sub-goals (`state:`, `calls:`)
    - explicit overall-verdict summary aliases (`is_overall_summary_sub_goal`)
    - sub-goals backed by a real deterministic Python check file under `scenarios/<key>/checks/`.
    """
    raw = scenario_doc.get("sub_goals")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    verifier_id = str(
        scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or ""
    ).strip()
    scenario_key = str(
        scenario_doc.get("scenario_key") or scenario_doc.get("key") or ""
    ).strip()
    checks_dir = (
        Path(world_dir) / "scenarios" / scenario_key / "checks"
        if world_dir is not None and scenario_key
        else None
    )
    private_checks_dir = (
        Path(world_dir) / "private" / "checks" / scenario_key
        if world_dir is not None and scenario_key
        else None
    )
    code_backed_catalogue_names: set[str] = set()
    if world_dir is not None:
        cat_path = Path(world_dir) / "sub_goals.json"
        if cat_path.is_file():
            try:
                from ..materialized_runner import is_deterministic_verifier_goal_name  # noqa: PLC0415

                cat_obj = json.loads(cat_path.read_text(encoding="utf-8"))
                if isinstance(cat_obj, Mapping) and isinstance(cat_obj.get("sub_goals"), list):
                    for sg in cat_obj["sub_goals"]:
                        if not isinstance(sg, Mapping):
                            continue
                        sg_name = str(sg.get("name") or "").strip()
                        if not sg_name:
                            continue
                        sg_ver = str(sg.get("verifier") or "").strip().lower()
                        sg_judged = str(sg.get("judged") or "").strip()
                        is_explicit_judge = (
                            not is_deterministic_verifier_goal_name(sg_name)
                            and not sg_name.lower().startswith(("field:", "entity:", "check:"))
                            and (
                                sg_ver in ("llm", "judge")
                                or (
                                    bool(sg_judged)
                                    and not sg_judged.startswith(("Verifier (", "Verified by "))
                                )
                            )
                        )
                        if (
                            sg.get("private_check") is True
                            or sg_ver == "code"
                            or bool(str(sg.get("check") or "").strip())
                            or is_explicit_judge
                        ):
                            code_backed_catalogue_names.add(sg_name)
            except (OSError, ValueError):
                pass
    out: list[str] = []
    for item in raw:
        name = (
            item.strip()
            if isinstance(item, str)
            else (str(item.get("name") or "").strip() if isinstance(item, Mapping) else "")
        )
        if not name:
            continue
        low = name.lower()
        if low.startswith(("state:", "calls:")):
            continue
        # P1-1 / P1-2: Share the EXACT same classification predicate with materialized_runner
        # so Stage C and runtime NEVER diverge on descriptive or whitespace-named sub-goals!
        if classify_unmatched_corpus_sub_goal(name, verifier_id) == "overall_fallback":
            continue
        if checks_dir is not None and (checks_dir / f"{name}.py").is_file():
            continue
        if private_checks_dir is not None and (private_checks_dir / f"{name}.py").is_file():
            continue
        if name in code_backed_catalogue_names:
            continue
        out.append(name)
    return out


def _audit_stage_c(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    world_dir: str | Path | None = None,
) -> tuple[list[AlignmentCheck], MaterializedGrade | None]:
    checks: list[AlignmentCheck] = []
    positive_grade: MaterializedGrade | None = None

    oracle_answer, oracle_state = _construct_oracle_answer(scenario_doc, ground_truth)
    if oracle_answer is not None:
        positive_grade = grade_materialized_response(
            scenario_doc,
            ground_truth,
            answer=oracle_answer,
            procedural_state=oracle_state,
        )
        pos_ok = bool(positive_grade.graded and positive_grade.passed)
        checks.append(
            AlignmentCheck(
                id="oracle.positive_control",
                stage="C",
                claim="real verifier passes on ground-truth oracle answer",
                observed=f"graded={positive_grade.graded}, passed={positive_grade.passed}, score={positive_grade.score:.3f}",
                verdict="PASS" if pos_ok else "FAIL",
                severity="BLOCK",
            )
        )
    else:
        checks.append(
            AlignmentCheck(
                id="oracle.positive_control",
                stage="C",
                claim="real verifier passes on ground-truth oracle answer",
                observed="oracle_answer_unavailable_for_gt",
                verdict="FAIL",
                severity="BLOCK",
            )
        )

    # Negative controls: "" and "{}" (plus wrong guess for Wordle) MUST FAIL!
    neg_state = _negative_procedural_state(scenario_doc, ground_truth)
    neg_empty = grade_materialized_response(
        scenario_doc,
        ground_truth,
        answer="",
        procedural_state=neg_state,
    )
    neg_braces = grade_materialized_response(
        scenario_doc,
        ground_truth,
        answer="{}",
        procedural_state=neg_state,
    )
    neg_ok = (not neg_empty.passed) and (not neg_braces.passed)
    vid_low = str(
        scenario_doc.get("verifier_id") or ground_truth.get("verifier_id") or ""
    ).strip().lower()
    if vid_low in ("portsim_berth.v1", "airops_recovery.v1"):
        # R2-P1-5: Simulator error during negative control (graded=False) must fail loudly!
        neg_ok = neg_ok and neg_empty.graded and neg_braces.graded
    wrong_word_passed: bool | None = None
    if vid_low == "wordle_exact.v1":
        tw = str(ground_truth.get("target_word") or "").strip().lower()
        wrong_guess = "zzzzz" if tw != "zzzzz" else "qqqqq"
        neg_wrong = grade_materialized_response(
            scenario_doc,
            ground_truth,
            answer=wrong_guess,
            procedural_state=None,
        )
        wrong_word_passed = bool(neg_wrong.passed)
        neg_ok = neg_ok and (not wrong_word_passed)
    observed_neg = (
        f"empty_passed={neg_empty.passed}, empty_json_passed={neg_braces.passed}"
        + (f", wrong_guess_passed={wrong_word_passed}" if wrong_word_passed is not None else "")
    )
    checks.append(
        AlignmentCheck(
            id="oracle.negative_control",
            stage="C",
            claim='real verifier fails on empty ("") and "{}" answers',
            observed=observed_neg,
            verdict="PASS" if neg_ok else "FAIL",
            severity="BLOCK",
        )
    )

    # P0-7 + P1-1: Sub-goal resolution against real emitted verifier checks (prefixed & unprefixed)
    resolvable_goals = _declared_resolvable_sub_goals(
        scenario_doc, ground_truth, world_dir=world_dir
    )
    if resolvable_goals:
        emitted_checks = positive_grade.checks if positive_grade is not None else ()
        unresolved = [
            g for g in resolvable_goals if _match_check_for_goal(g, emitted_checks) is None
        ]
        checks.append(
            AlignmentCheck(
                id="subgoal.resolution",
                stage="C",
                claim=f"all declared sub-goals resolve to emitted verifier checks ({len(resolvable_goals)} declared)",
                observed="all_resolved" if not unresolved else f"unresolved={unresolved}",
                verdict="PASS" if not unresolved else "FAIL",
                severity="BLOCK",
            )
        )

    return checks, positive_grade


# ---------------------------------------------------------------------------
# Public Entry Points
# ---------------------------------------------------------------------------


_OCR_DIGEST_EXCLUDED_KEYS: frozenset[str] = frozenset(
    {
        "irn",
        "_gt_nonce",
        "occluded_fields",
        "damage_records",
        "field_metadata",
        "mutations_applied",
        "annotations",
        "stamp",
        "stamp_text",
        "was_overwritten",
    }
)


def _extract_ocr_core_fields(ground_truth: Mapping[str, Any]) -> dict[str, str]:
    """Extract normalized non-null core document field values excluding IRN and damage/stamp metadata."""
    fields = ground_truth.get("fields") if isinstance(ground_truth.get("fields"), Mapping) else {}
    occluded = {
        str(k).strip().lower()
        for k in (ground_truth.get("occluded_fields") or ())
        if isinstance(k, str)
    }
    core_fields: dict[str, str] = {}
    for k, v in sorted(fields.items()):
        ks = str(k).strip()
        low = ks.lower()
        if (
            not ks
            or v is None
            or low in _OCR_DIGEST_EXCLUDED_KEYS
            or low in occluded
            or low in FORBIDDEN_ANSWER_KEY_NAMES
        ):
            continue
        val_str = _normalize_ws(str(v))
        if val_str:
            core_fields[low] = val_str
    return core_fields


def core_ground_truth_digest(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
) -> str:
    """Compute a deterministic digest of core semantic GT content for cross-scenario clone detection.

    P0-6: For OCR documents, hashes core content fields (excluding ``irn``, ``_gt_nonce``,
    ``occluded_fields``, and damage/stamp metadata — keeping ``invoice_number``, ``subtotal``,
    ``grand_total``, ``vendor_name``, ``vendor_gstin``, ``report_id``, ``patient_name``, and
    sorted non-null core field values) so near-identical base documents with differing IRNs
    cannot evade clone detection.
    """
    modality = _infer_modality(scenario_doc, ground_truth)
    core: dict[str, Any] = {"modality": modality}

    if modality == "ocr_document":
        core_fields = _extract_ocr_core_fields(ground_truth)
        if core_fields:
            key_anchors = {
                k: core_fields[k]
                for k in (
                    "invoice_number",
                    "invoice_no",
                    "subtotal",
                    "grand_total",
                    "vendor_name",
                    "vendor_gstin",
                    "report_id",
                    "patient_name",
                )
                if k in core_fields
            }
            if key_anchors:
                core["anchors"] = key_anchors
            core["fields"] = core_fields
        else:
            text_ref = (
                ground_truth.get("page_text")
                or ground_truth.get("latex")
                or ground_truth.get("reference")
                or ground_truth.get("primary_reference")
            )
            if text_ref is not None:
                core["page_text"] = _normalize_ws(str(text_ref))
            else:
                core["payload"] = {
                    k: v
                    for k, v in ground_truth.items()
                    if str(k).lower() not in _OCR_DIGEST_EXCLUDED_KEYS
                }
    elif modality == "speech_asr":
        ref = (
            ground_truth.get("reference")
            or ground_truth.get("spoken_form")
            or ground_truth.get("written_form")
            or ""
        )
        core["reference"] = _normalize_ws(str(ref))
    elif modality == "multimodal_vqa":
        if ground_truth.get("chart_data") is not None:
            core["chart_data"] = ground_truth["chart_data"]
        elif ground_truth.get("series") is not None:
            core["series"] = ground_truth["series"]
        elif ground_truth.get("tasks") is not None:
            core["tasks"] = [
                {
                    "verifier_id": t.get("verifier_id"),
                    "prompt": _normalize_ws(str(t.get("prompt") or "")),
                    "reference": t.get("reference", t.get("fields")),
                }
                for t in ground_truth["tasks"]
                if isinstance(t, Mapping)
            ]
        elif ground_truth.get("fields") is not None:
            core["fields"] = ground_truth["fields"]
        elif ground_truth.get("regions") is not None or ground_truth.get("layout_regions") is not None:
            core["regions"] = ground_truth.get("regions", ground_truth.get("layout_regions"))
        else:
            core["reference"] = ground_truth.get("reference", ground_truth.get("primary_reference"))
    elif modality == "procedural_sim":
        if ground_truth.get("target_word"):
            core["target_word"] = str(ground_truth["target_word"]).strip().lower()
        elif ground_truth.get("cards") is not None or ground_truth.get("card_values") is not None:
            core["cards"] = ground_truth.get("cards") or ground_truth.get("card_values")
            core["target"] = ground_truth.get("target")
        elif ground_truth.get("buggy_sql"):
            core["bug_class"] = ground_truth.get("bug_class")
            core["buggy_sql"] = _normalize_ws(str(ground_truth["buggy_sql"]))
        else:
            core["payload"] = {
                k: v for k, v in ground_truth.items() if k != "_gt_nonce"
            }
    else:
        core["payload"] = {
            k: v for k, v in ground_truth.items() if k != "_gt_nonce"
        }

    raw = json.dumps(core, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def audit_materialized_scenario(
    scenario_doc: Mapping[str, Any],
    ground_truth: Mapping[str, Any],
    *,
    world_dir: str | Path | None = None,
) -> AlignmentReport:
    """Run Stages A, B, and C brief-vs-content alignment & oracle checks on one scenario."""
    scenario_key = str(
        scenario_doc.get("scenario_key") or scenario_doc.get("key") or "unnamed_scenario"
    ).strip()
    modality = _infer_modality(scenario_doc, ground_truth)
    claims = extract_brief_claims(scenario_doc)

    checks: list[AlignmentCheck] = []
    if modality == "ocr_document":
        checks.extend(_audit_document_stage_b(scenario_doc, ground_truth, claims, world_dir=world_dir))
        checks.extend(
            _audit_hybrid_world_seeding_stage_b(
                scenario_doc, ground_truth, world_dir=world_dir
            )
        )
    elif modality == "speech_asr":
        checks.extend(_audit_speech_stage_b(scenario_doc, ground_truth, claims))
    elif modality == "multimodal_vqa":
        checks.extend(_audit_vqa_and_ui_stage_b(scenario_doc, ground_truth, claims))
    elif modality == "procedural_sim":
        checks.extend(_audit_procedural_stage_b(scenario_doc, ground_truth, claims))

    stage_c_checks, _ = _audit_stage_c(scenario_doc, ground_truth, world_dir=world_dir)
    checks.extend(stage_c_checks)

    blocking_ids = tuple(
        chk.id for chk in checks if chk.verdict == "FAIL" and chk.severity == "BLOCK"
    )
    blocked = bool(blocking_ids)
    passed_count = sum(1 for chk in checks if chk.verdict == "PASS")
    summary = (
        f"BLOCKED ({len(blocking_ids)} blocking failure(s): {', '.join(blocking_ids)})"
        if blocked
        else f"PASS ({passed_count}/{len(checks)} checks passed)"
    )
    return AlignmentReport(
        scenario_key=scenario_key,
        modality=modality,
        claims=tuple(claims),
        checks=tuple(checks),
        blocked=blocked,
        summary=summary,
        blocking_check_ids=blocking_ids,
    )


def _unpack_suite_entry(
    entry: tuple[Mapping[str, Any], Mapping[str, Any]] | Mapping[str, Any],
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    if isinstance(entry, tuple) and len(entry) == 2:
        return entry[0], entry[1]
    if isinstance(entry, Mapping):
        sc = entry.get("scenario_doc") or entry.get("scenario") or entry
        gt = entry.get("ground_truth") or {}
        if isinstance(sc, Mapping) and isinstance(gt, Mapping):
            return sc, gt
    raise TypeError(
        "Each suite entry must be a (scenario_doc, ground_truth) pair or a mapping containing 'ground_truth'."
    )


def audit_materialized_suite(
    scenarios: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]] | Mapping[str, Any]],
    *,
    world_dir: str | Path | None = None,
) -> SuiteAlignmentReport:
    """Audit every scenario in a suite plus cross-scenario / cross-split GT uniqueness (P0-4)."""
    per_scenario: dict[str, AlignmentReport] = {}
    suite_checks: list[AlignmentCheck] = []
    digest_owners: dict[str, list[int]] = {}
    entry_meta: list[tuple[str, str, str, dict[str, str], dict[str, str]]] = []

    for idx, raw_entry in enumerate(scenarios):
        sc_doc, gt_doc = _unpack_suite_entry(raw_entry)
        report = audit_materialized_scenario(sc_doc, gt_doc, world_dir=world_dir)
        key = report.scenario_key
        if key in per_scenario:
            key = f"{key}#{idx}"
        per_scenario[key] = report

        split = str(sc_doc.get("split") or "unspecified").strip().lower()
        digest = core_ground_truth_digest(sc_doc, gt_doc)
        digest_owners.setdefault(digest, []).append(idx)

        modality = report.modality
        ocr_core: dict[str, str] = {}
        doc_ids: dict[str, str] = {}
        if modality == "ocr_document":
            ocr_core = _extract_ocr_core_fields(gt_doc)
            raw_fields = gt_doc.get("fields") if isinstance(gt_doc.get("fields"), Mapping) else {}
            for id_k in ("invoice_number", "invoice_no", "irn", "report_id"):
                val = raw_fields.get(id_k)
                if val not in (None, ""):
                    norm_v = _normalize_ws(str(val))
                    if norm_v:
                        doc_ids[id_k] = norm_v
        entry_meta.append((key, split, modality, ocr_core, doc_ids))

    # Union-find over exact core GT digests, shared unique document IDs (invoice_number/irn/report_id),
    # and high-overlap near-identical OCR documents (catches S1 #7/#8 where 66/73 fields match even
    # when party names, GSTINs, and IRN differ!).
    n_entries = len(entry_meta)
    parent = list(range(n_entries))

    def _find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def _union(i: int, j: int) -> None:
        ri, rj = _find(i), _find(j)
        if ri != rj:
            parent[max(ri, rj)] = min(ri, rj)

    for idxs in digest_owners.values():
        for other in idxs[1:]:
            _union(idxs[0], other)

    id_owners: dict[tuple[str, str], list[int]] = {}
    for idx, (_k, _sp, mod, _core, doc_ids) in enumerate(entry_meta):
        if mod != "ocr_document":
            continue
        for id_k, id_v in doc_ids.items():
            id_owners.setdefault((id_k, id_v), []).append(idx)
    for idxs in id_owners.values():
        for other in idxs[1:]:
            _union(idxs[0], other)

    ocr_indices = [i for i, item in enumerate(entry_meta) if item[2] == "ocr_document" and len(item[3]) >= 8]
    for pos_a in range(len(ocr_indices)):
        ia = ocr_indices[pos_a]
        core_a = entry_meta[ia][3]
        for pos_b in range(pos_a + 1, len(ocr_indices)):
            ib = ocr_indices[pos_b]
            if _find(ia) == _find(ib):
                continue
            core_b = entry_meta[ib][3]
            shared_keys = set(core_a) & set(core_b)
            if len(shared_keys) < 8:
                continue
            same_count = sum(1 for k in shared_keys if core_a[k] == core_b[k])
            if (same_count / len(shared_keys)) >= 0.75:
                _union(ia, ib)

    clusters: dict[int, list[tuple[str, str]]] = {}
    for idx, (key, split, _mod, _core, _doc_ids) in enumerate(entry_meta):
        clusters.setdefault(_find(idx), []).append((key, split))

    duplicate_groups: list[str] = []
    cross_split_groups: list[str] = []
    group_idx = 0
    for _root, owners in sorted(clusters.items()):
        if len(owners) > 1:
            group_idx += 1
            keys_str = ",".join(f"{k}({sp})" for k, sp in owners)
            # INV-2: never log raw/prefix GT digests (dictionary-attackable for small spaces like Wordle).
            duplicate_groups.append(f"group_{group_idx}:[{keys_str}]")
            splits = {sp for _, sp in owners if sp != "unspecified"}
            if len(splits) > 1:
                cross_split_groups.append(keys_str)

    suite_checks.append(
        AlignmentCheck(
            id="suite.gt_uniqueness",
            stage="C",
            claim="all scenarios have unique core ground-truth digests (zero cross-split clones)",
            observed=(
                f"unique={len(clusters)}/{len(scenarios)}"
                if not duplicate_groups
                else f"duplicates={len(duplicate_groups)}, cross_split={len(cross_split_groups)} ({'; '.join(duplicate_groups)})"
            ),
            verdict="PASS" if not duplicate_groups else "FAIL",
            severity="BLOCK",
        )
    )

    blocking_scenarios = tuple(sorted(k for k, rep in per_scenario.items() if rep.blocked))
    suite_blocked = bool(blocking_scenarios) or any(
        chk.verdict == "FAIL" and chk.severity == "BLOCK" for chk in suite_checks
    )
    if suite_blocked:
        reasons: list[str] = []
        if blocking_scenarios:
            reasons.append(f"{len(blocking_scenarios)} scenario(s) blocked")
        if duplicate_groups:
            reasons.append(f"{len(duplicate_groups)} duplicate GT group(s)")
        summary = "BLOCKED: " + "; ".join(reasons)
    else:
        summary = f"PASS: {len(per_scenario)} scenario(s) aligned and unique"

    return SuiteAlignmentReport(
        scenarios=per_scenario,
        suite_checks=tuple(suite_checks),
        blocked=suite_blocked,
        blocking_scenarios=blocking_scenarios,
        summary=summary,
    )


__all__ = [
    "ALIGNMENT_REPORT_FILENAME",
    "FORBIDDEN_ANSWER_KEY_NAMES",
    "FORBIDDEN_ANSWER_KEY_PREFIXES",
    "AlignmentCheck",
    "AlignmentReport",
    "BriefClaim",
    "SuiteAlignmentReport",
    "audit_materialized_scenario",
    "audit_materialized_suite",
    "core_ground_truth_digest",
    "extract_brief_claims",
    "is_forbidden_document_decision_key",
]
