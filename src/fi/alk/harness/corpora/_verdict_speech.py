"""Spoken entity extraction verifier (``spoken_entities.v1``).

Reuses :mod:`fi.alk.harness.corpora.verdict` structured-field parsing and comparison
primitives plus :mod:`fi.alk.synth.speech.indic_numbers` canonicalization for:
* Indian lakh/crore numbers in English and Hindi/Hinglish (e.g. ``"ek lakh baavan hazaar paanch sau"`` == ``152500``).
* Spelled GSTIN (15-char), PAN (``AAAAA9999A``), IFSC (``AAAA0XXXXXX``), OTP/codes, and spoken emails.
* Post-repair entity dictionaries with ``pass_threshold`` and ``critical_fields``.
* Strictly INV-2 safe: NEVER leaks any reference value (raw or canonicalized) in details or reasons.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from ..terminal_verdict import Decision, scored_decision
from .verdict import (
    PredictionRecord,
    _cfg_get,
    _compare_document_field,
    _infer_field_type,
    _parse_critical_fields,
    _parse_json_object,
    _parse_non_negative_float,
    _strict_json_loads,
    _verifier_error,
    normalize_text,
    verifier_id_of,
)

_SUPPORTED_SPOKEN_ENTITY_TYPES: frozenset[str] = frozenset(
    {
        "decimal",
        "currency",
        "date",
        "int",
        "bool",
        "string",
        "gstin",
        "pan",
        "ifsc",
        "email",
        "indian_amount",
        "amount",
        "otp",
        "code",
        "phone",
    }
)

_KEY_TYPE_HINTS: tuple[tuple[str, str], ...] = (
    ("gstin", "gstin"),
    ("gst_number", "gstin"),
    ("gst_id", "gstin"),
    ("ifsc", "ifsc"),
    ("email", "email"),
    ("mail", "email"),
    ("otp", "otp"),
    ("pin", "otp"),
    ("pan", "pan"),
    ("amount", "indian_amount"),
    ("total", "indian_amount"),
    ("balance", "indian_amount"),
    ("salary", "indian_amount"),
    ("inr", "indian_amount"),
    ("rupee", "indian_amount"),
    ("phone", "phone"),
    ("mobile", "phone"),
    ("account", "code"),
)


def _infer_spoken_entity_type(key: str, ref_value: Any) -> str:
    low = key.strip().lower()
    for token, entity_type in _KEY_TYPE_HINTS:
        if low == token or low.endswith(f"_{token}") or low.startswith(f"{token}_") or token in low.split("_"):
            return entity_type
    return _infer_field_type(ref_value)


def _is_digits_only_code(value: Any) -> bool:
    from ...synth.speech.indic_numbers import canonicalize_spelled_id  # noqa: PLC0415

    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    raw = str(value).strip()
    if not raw:
        return False
    expanded = canonicalize_spelled_id(raw)
    alnum = re.sub(r"[^A-Za-z0-9]+", "", expanded)
    return bool(alnum) and alnum.isdigit()


def _canonicalize_digit_code(value: Any, *, digits_only: bool = True) -> str:
    """Canonicalize spoken/spaced digit or alphanumeric codes (OTPs, phone numbers, account IDs)."""
    from ...synth.speech.indic_numbers import canonicalize_spelled_id  # noqa: PLC0415

    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    raw = str(value).strip()
    if not raw:
        return ""
    expanded = canonicalize_spelled_id(raw)
    if digits_only:
        digits = re.sub(r"\D+", "", expanded)
        return digits if digits else expanded
    alnum = re.sub(r"[^A-Za-z0-9]+", "", expanded).upper()
    return alnum if alnum else expanded.upper()


def _compare_spoken_entity(
    pred_value: Any,
    ref_value: Any,
    *,
    entity_type: str,
    case_sensitive: bool,
    date_order: str | None,
    abs_tol: Decimal | None,
    rel_tol: Decimal | None,
) -> tuple[bool, bool]:
    """Compare one spoken entity field. Returns ``(matched, reference_valid)``."""
    from ...synth.speech.indic_numbers import (  # noqa: PLC0415
        canonicalize_gstin,
        canonicalize_ifsc,
        canonicalize_pan,
        canonicalize_spelled_id,
        canonicalize_spoken_email,
        parse_indian_number,
        romanize_devanagari,
    )

    if ref_value is None:
        return (pred_value is None), True

    if entity_type == "gstin":
        ref_canon = canonicalize_gstin(str(ref_value)) or canonicalize_spelled_id(str(ref_value), kind="gstin")
        if not ref_canon:
            return False, False
        if pred_value is None or isinstance(pred_value, (bool, list, dict)):
            return False, True
        pred_canon = canonicalize_gstin(str(pred_value)) or canonicalize_spelled_id(str(pred_value), kind="gstin")
        return (pred_canon == ref_canon), True

    if entity_type == "pan":
        ref_canon = canonicalize_pan(str(ref_value)) or canonicalize_spelled_id(str(ref_value), kind="pan")
        if not ref_canon:
            return False, False
        if pred_value is None or isinstance(pred_value, (bool, list, dict)):
            return False, True
        pred_canon = canonicalize_pan(str(pred_value)) or canonicalize_spelled_id(str(pred_value), kind="pan")
        return (pred_canon == ref_canon), True

    if entity_type == "ifsc":
        ref_canon = canonicalize_ifsc(str(ref_value)) or canonicalize_spelled_id(str(ref_value), kind="ifsc")
        if not ref_canon:
            return False, False
        if pred_value is None or isinstance(pred_value, (bool, list, dict)):
            return False, True
        pred_canon = canonicalize_ifsc(str(pred_value)) or canonicalize_spelled_id(str(pred_value), kind="ifsc")
        return (pred_canon == ref_canon), True

    if entity_type == "email":
        ref_canon = canonicalize_spoken_email(str(ref_value))
        if not ref_canon:
            return False, False
        if pred_value is None or isinstance(pred_value, (bool, list, dict)):
            return False, True
        pred_canon = canonicalize_spoken_email(str(pred_value))
        return (pred_canon.casefold() == ref_canon.casefold()), True

    if entity_type in ("indian_amount", "amount", "currency", "decimal"):
        ref_dec = parse_indian_number(ref_value)
        pred_dec = parse_indian_number(pred_value) if pred_value is not None else None
        if ref_dec is not None:
            if pred_dec is not None:
                return _compare_document_field(
                    pred_dec,
                    ref_dec,
                    field_type="currency",
                    case_sensitive=case_sensitive,
                    date_order=date_order,
                    abs_tol=abs_tol,
                    rel_tol=rel_tol,
                )
            return _compare_document_field(
                pred_value,
                ref_dec,
                field_type="currency",
                case_sensitive=case_sensitive,
                date_order=date_order,
                abs_tol=abs_tol,
                rel_tol=rel_tol,
            )
        return _compare_document_field(
            pred_value,
            ref_value,
            field_type="currency",
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol,
            rel_tol=rel_tol,
        )

    if entity_type in ("otp", "code", "phone"):
        ref_digits_only = _is_digits_only_code(ref_value)
        ref_canon = _canonicalize_digit_code(ref_value, digits_only=ref_digits_only)
        if not ref_canon:
            return False, False
        if pred_value is None or isinstance(pred_value, (bool, list, dict)):
            return False, True
        pred_canon = _canonicalize_digit_code(pred_value, digits_only=ref_digits_only)
        if entity_type == "phone" and ref_digits_only:
            if len(ref_canon) == 10 and len(pred_canon) == 12 and pred_canon.startswith("91"):
                pred_canon = pred_canon[2:]
            elif len(pred_canon) == 10 and len(ref_canon) == 12 and ref_canon.startswith("91"):
                ref_canon = ref_canon[2:]
        return (pred_canon == ref_canon), True

    if entity_type in ("int", "date", "bool"):
        # For int, also accept spoken Hindi/English Indian number phrases
        if entity_type == "int" and isinstance(pred_value, str):
            parsed = parse_indian_number(pred_value)
            if parsed is not None and parsed == parsed.to_integral_value():
                pred_value = int(parsed)
        return _compare_document_field(
            pred_value,
            ref_value,
            field_type=entity_type,
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol,
            rel_tol=rel_tol,
        )

    # String fallback: compare via document_fields + romanized Devanagari + Indian number equivalence
    matched, ref_ok = _compare_document_field(
        pred_value,
        ref_value,
        field_type="string",
        case_sensitive=case_sensitive,
        date_order=date_order,
        abs_tol=abs_tol,
        rel_tol=rel_tol,
    )
    if matched or not ref_ok or pred_value is None or isinstance(pred_value, (bool, list, dict)):
        return matched, ref_ok

    # Try romanized Devanagari normalization
    ref_rom = normalize_text(romanize_devanagari(str(ref_value)), case_fold=not case_sensitive)
    pred_rom = normalize_text(romanize_devanagari(str(pred_value)), case_fold=not case_sensitive)
    if ref_rom == pred_rom:
        return True, True

    # Try Indian numeric equivalence if both parse as numbers
    ref_num = parse_indian_number(str(ref_value))
    pred_num = parse_indian_number(str(pred_value))
    if ref_num is not None and pred_num is not None:
        return (ref_num == pred_num), True

    return False, True


def spoken_entities_verifier(
    record: PredictionRecord,
    prediction: Any = None,
    **kwargs: Any,
) -> Decision:
    """Spoken entity extraction verifier (``spoken_entities.v1``).

    Supports both the standard ``Verifier`` calling convention
    ``spoken_entities_verifier(record)`` (reading ``record.answer``) and explicit
    ``spoken_entities_verifier(record, prediction, **kwargs)`` where ``prediction``
    is a JSON string or dict.

    Canonicalizes Indian lakh/crore amounts (English & Hindi/Hinglish), spelled
    GSTIN/PAN/IFSC/emails/OTPs, and delegates typed comparisons to
    ``document_fields`` primitives. Enforces ``pass_threshold`` and ``critical_fields``
    without EVER leaking reference values in provenance or failure details (INV-2).
    """
    meta = record.metadata or {}

    raw_ref = record.reference
    if raw_ref is None:
        return _verifier_error()
    if isinstance(raw_ref, str):
        try:
            raw_ref = _strict_json_loads(raw_ref)
        except (ValueError, TypeError, RecursionError):
            return _verifier_error()
    # Allow passing a full speech ground_truth dict containing an "entities" mapping
    if isinstance(raw_ref, Mapping) and "entities" in raw_ref and isinstance(raw_ref["entities"], Mapping):
        if len(raw_ref["entities"]) > 0:
            raw_ref = raw_ref["entities"]
    if not isinstance(raw_ref, Mapping) or len(raw_ref) == 0:
        return _verifier_error()

    raw_field_types = _cfg_get(kwargs, meta, "field_types")
    field_types: dict[str, str] = {}
    if raw_field_types is not None:
        if not isinstance(raw_field_types, Mapping):
            return _verifier_error()
        for key, ftype in raw_field_types.items():
            if not isinstance(ftype, str):
                return _verifier_error()
            norm_type = ftype.strip().lower()
            if norm_type not in _SUPPORTED_SPOKEN_ENTITY_TYPES:
                return _verifier_error()
            field_types[str(key)] = norm_type

    case_sensitive = bool(_cfg_get(kwargs, meta, "case_sensitive", False))

    raw_date_order = _cfg_get(kwargs, meta, "date_order")
    date_order: str | None = None
    if raw_date_order is not None:
        if not isinstance(raw_date_order, str):
            return _verifier_error()
        norm_order = raw_date_order.strip().lower()
        if norm_order not in ("dmy", "mdy"):
            return _verifier_error()
        date_order = norm_order

    raw_abs_tol = _cfg_get(kwargs, meta, "abs_tol")
    raw_rel_tol = _cfg_get(kwargs, meta, "rel_tol")
    abs_tol_dec: Decimal | None = None
    rel_tol_dec: Decimal | None = None
    if raw_abs_tol is not None:
        abs_tol_f = _parse_non_negative_float(raw_abs_tol)
        if abs_tol_f is None:
            return _verifier_error()
        abs_tol_dec = Decimal(str(abs_tol_f))
    if raw_rel_tol is not None:
        rel_tol_f = _parse_non_negative_float(raw_rel_tol)
        if rel_tol_f is None:
            return _verifier_error()
        rel_tol_dec = Decimal(str(rel_tol_f))

    raw_threshold = _cfg_get(kwargs, meta, "pass_threshold")
    if raw_threshold is None:
        pass_threshold = 1.0
    else:
        if isinstance(raw_threshold, bool):
            return _verifier_error()
        try:
            pass_threshold = float(raw_threshold)
        except (TypeError, ValueError):
            return _verifier_error()
        if not math.isfinite(pass_threshold) or not (0.0 < pass_threshold <= 1.0):
            return _verifier_error()

    critical_fields, crit_ok = _parse_critical_fields(_cfg_get(kwargs, meta, "critical_fields"))
    if not crit_ok or critical_fields is None:
        return _verifier_error()

    # Validate reference upfront (never exposes ref values on error)
    ref_items = [(str(k), v) for k, v in raw_ref.items()]
    ref_key_set = {k for k, _ in ref_items}
    if critical_fields and any(k not in ref_key_set for k in critical_fields):
        return _verifier_error()
    resolved_types: dict[str, str] = {}
    for key, ref_val in ref_items:
        etype = field_types.get(key) or _infer_spoken_entity_type(key, ref_val)
        resolved_types[key] = etype
        _, ref_ok = _compare_spoken_entity(
            None,
            ref_val,
            entity_type=etype,
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        if not ref_ok:
            return _verifier_error()

    total_fields = len(ref_items)

    # Parse prediction from explicit argument or record.answer
    pred_source = record.answer if prediction is None else prediction
    if isinstance(pred_source, Mapping):
        pred_obj: dict[str, Any] | None = {str(k): v for k, v in pred_source.items()}
        parse_err: str | None = None
    else:
        pred_obj, parse_err = _parse_json_object(str(pred_source or ""))

    if pred_obj is None:
        details_err: dict[str, Any] = {
            "parsed_ok": False,
            "reason": parse_err or "invalid_json",
            "matched_fields": 0,
            "total_fields": total_fields,
            "field_matches": {key: False for key, _ in ref_items},
        }
        if critical_fields:
            ref_key_set = {k for k, _ in ref_items}
            details_err["critical_fields"] = list(critical_fields)
            details_err["failed_critical_fields"] = [k for k in critical_fields if k in ref_key_set]
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(spoken_entities_verifier),
            threshold=pass_threshold,
            provenance={"details": details_err},
        )

    # Unwrap {"entities": {...}} if model wrapped its JSON response
    if (
        isinstance(pred_obj.get("entities"), Mapping)
        and not any(k in pred_obj for k, _ in ref_items)
    ):
        pred_obj = {str(k): v for k, v in pred_obj["entities"].items()}

    field_matches: dict[str, bool] = {}
    matched_fields = 0
    for key, ref_val in ref_items:
        if key not in pred_obj:
            field_matches[key] = False
            continue
        matched, _ = _compare_spoken_entity(
            pred_obj[key],
            ref_val,
            entity_type=resolved_types[key],
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        field_matches[key] = matched
        if matched:
            matched_fields += 1

    score = max(0.0, min(1.0, matched_fields / total_fields))
    score_ok = (matched_fields == total_fields) if pass_threshold >= 1.0 else (score >= pass_threshold)
    failed_critical = [k for k in critical_fields if k in field_matches and not field_matches[k]]
    passed = bool(score_ok and not failed_critical)

    # INV-2: ONLY keys, booleans, counts, and entity types — NEVER reference values!
    details_ok: dict[str, Any] = {
        "parsed_ok": True,
        "matched_fields": matched_fields,
        "total_fields": total_fields,
        "field_matches": field_matches,
        "entity_types": resolved_types,
    }
    if critical_fields:
        details_ok["critical_fields"] = list(critical_fields)
        details_ok["failed_critical_fields"] = failed_critical

    return scored_decision(
        passed=passed,
        score=score,
        verifier=verifier_id_of(spoken_entities_verifier),
        threshold=pass_threshold,
        provenance={"details": details_ok},
    )


spoken_entities_verifier.verifier_id = "spoken_entities.v1"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# ASR transcript extraction & Indian lakh/crore normalization helpers
# (Consumed by verdict.py for RC-11 / P1-6 clean WER scoring)
# ---------------------------------------------------------------------------

_INDIAN_SCALE_TRIGGER_WORDS: frozenset[str] = frozenset(
    {
        "lakh",
        "lakhs",
        "lac",
        "lacs",
        "crore",
        "crores",
        "karod",
        "karor",
        "cr",
        "hazaar",
        "hazar",
        "hajaar",
        "sau",
        "arab",
        "kharab",
    }
)
_INDIAN_GROUPED_NUM_RE = re.compile(
    r"(?:₹\s*|\brs\.?\s*|\binr\s+)?\b\d{1,2}(?:,\d{2})+,\d{3}(?:\.\d+)?\b",
    re.IGNORECASE,
)
_INDIAN_CURRENCY_NUM_RE = re.compile(
    r"(?:₹\s*|\brs\.?\s*|\binr\s+)\d+(?:,\d{2,3})*(?:\.\d+)?\b",
    re.IGNORECASE,
)
_CLAUSE_END_PUNCT_RE = re.compile(r"[,;:.!?]+$")
_TRANSCRIPT_JSON_KEYS: tuple[str, ...] = (
    "transcript",
    "verbatim_transcript",
    "spoken_text",
    "transcription",
)


def extract_transcript_for_wer(prediction: Any) -> str:
    """Extract the verbatim transcript string from an agent prediction for WER scoring.

    When a prompt requests structured output such as
    ``{"transcript": "...", "entities": {...}}`` (raw JSON or fenced code block),
    extracts ONLY ``payload["transcript"]`` so requested entity JSON never inflates WER
    as insertion errors (RC-11 / P1-6). Plain-text predictions are returned unchanged.
    """
    if prediction is None:
        return ""
    if isinstance(prediction, Mapping):
        for key in _TRANSCRIPT_JSON_KEYS:
            val = prediction.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        turns = prediction.get("turns")
        if isinstance(turns, (list, tuple)) and turns:
            parts: list[str] = []
            for turn in turns:
                if isinstance(turn, Mapping):
                    txt = turn.get("text") or turn.get("transcript") or turn.get("utterance")
                    if isinstance(txt, str) and txt.strip():
                        parts.append(txt.strip())
                elif isinstance(turn, str) and turn.strip():
                    parts.append(turn.strip())
            if parts:
                return " ".join(parts)
        return ""

    raw = str(prediction)
    stripped = raw.strip()
    if not stripped:
        return ""

    # Only attempt JSON unwrapping when the payload looks like it contains a JSON object
    if "{" in stripped and "}" in stripped:
        parsed, _err = _parse_json_object(stripped)
        if isinstance(parsed, Mapping):
            for key in _TRANSCRIPT_JSON_KEYS:
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            turns = parsed.get("turns")
            if isinstance(turns, (list, tuple)) and turns:
                parts = []
                for turn in turns:
                    if isinstance(turn, Mapping):
                        txt = turn.get("text") or turn.get("transcript") or turn.get("utterance")
                        if isinstance(txt, str) and txt.strip():
                            parts.append(txt.strip())
                    elif isinstance(turn, str) and turn.strip():
                        parts.append(turn.strip())
                if parts:
                    return " ".join(parts)
    return raw


def normalize_indian_numbers_for_asr(text: str) -> str:
    """Normalize Indian lakh/crore/hazaar/sau phrases and Indian comma-grouped numerals in ASR text.

    Converts spans such as ``"1.5 crore"`` -> ``"15000000"``,
    ``"two lakh forty thousand"`` -> ``"240000"``,
    ``"ek lakh baavan hazaar paanch sau"`` -> ``"152500"``,
    ``"dedh lakh"`` -> ``"150000"``, and ``"₹1,52,500"`` -> ``"152500"`` while leaving
    ordinary Hindi/English words (such as the Hindi verb ``"do"`` in ``"cancel kar do"``)
    completely untouched unless paired with an Indian scale word.
    """
    if not text or not isinstance(text, str):
        return ""

    from ...synth.speech.indic_numbers import (  # noqa: PLC0415
        _ALL_NUM_CONT_TOKENS,
        _ALL_NUM_START_TOKENS,
        _NUMBER_TOKEN_RE,
        _format_decimal_canonical,
        _parse_numeric_tokens,
        romanize_devanagari,
    )

    # Step 1: Collapse Indian comma-grouped numerals (e.g. ₹1,52,500 -> 152500) AND
    # currency-prefixed ungrouped numerals (e.g. Rs. 152500 / INR 152500 -> 152500),
    # strictly respecting word boundaries so "hrs 152500" / "hrs 1,00,000" stay untouched.
    def _strip_indian_group(match: re.Match[str]) -> str:
        raw_num = re.sub(r"^(?:₹\s*|rs\.?\s*|inr\s*)", "", match.group(0), flags=re.IGNORECASE)
        return raw_num.replace(",", "")

    cleaned = _INDIAN_GROUPED_NUM_RE.sub(_strip_indian_group, text)
    cleaned = _INDIAN_CURRENCY_NUM_RE.sub(_strip_indian_group, cleaned)

    # Step 2: Token-level scan preserving original script/punctuation for non-number words
    raw_tokens = cleaned.split()
    if not raw_tokens:
        return ""

    def _clean_word(tok: str) -> str:
        rom = romanize_devanagari(tok)
        rom = rom.replace("₹", "").replace(",", "")
        return re.sub(r"^[^a-zA-Z0-9.]+|[^a-zA-Z0-9.]+$", "", rom).lower()

    norm_tokens = [_clean_word(t) for t in raw_tokens]
    n = len(raw_tokens)
    out: list[str] = []
    i = 0
    while i < n:
        w = norm_tokens[i]
        # Never convert bare Indian scale nouns (e.g. "in lakhs and crores") without a leading number/modifier,
        # and never treat bare English conjunction "so" as Hindi "sau" (100).
        if w in _INDIAN_SCALE_TRIGGER_WORDS or w == "so":
            out.append(raw_tokens[i])
            i += 1
            continue
        is_start = bool(w) and (w in _ALL_NUM_START_TOKENS or bool(_NUMBER_TOKEN_RE.match(w)))
        if not is_start:
            out.append(raw_tokens[i])
            i += 1
            continue

        j = i
        while j < n and norm_tokens[j] and norm_tokens[j] != "so" and (
            norm_tokens[j] in _ALL_NUM_CONT_TOKENS or bool(_NUMBER_TOKEN_RE.match(norm_tokens[j]))
        ):
            # Never merge two separate amounts across "and"/"aur" when the next token is a
            # standalone numeral >= 1000 (e.g. "dedh lakh aur 152500" -> "150000 aur 152500").
            if norm_tokens[j] in ("and", "aur") and j + 1 < n:
                nxt = norm_tokens[j + 1]
                if _NUMBER_TOKEN_RE.match(nxt):
                    try:
                        if Decimal(nxt) >= Decimal(1000):
                            break
                    except Exception:
                        pass
            j += 1
            # Never cross clause-ending punctuation (e.g. "five lakh, so we paused").
            if _CLAUSE_END_PUNCT_RE.search(raw_tokens[j - 1]):
                break

        # Require an Indian scale word (lakh/crore/hazaar/sau/arab) inside the candidate span
        # so standalone ambiguous words like Hindi "do" ("give") are never mutated.
        best_j = i
        best_val: Decimal | None = None
        for k in range(j, i, -1):
            span = norm_tokens[i:k]
            if not any(tok in _INDIAN_SCALE_TRIGGER_WORDS for tok in span):
                continue
            # Never swallow trailing connectors or bare Hindi verb "do" ("give" in "ek lakh do").
            if span[-1] in ("and", "aur", "point", "dashamlav", "do", "so"):
                continue
            parsed = _parse_numeric_tokens(span)
            if parsed is not None:
                best_j = k
                best_val = parsed
                break

        if best_val is not None and best_j > i:
            # Preserve trailing punctuation from the last consumed token (e.g. "crore.")
            last_raw = raw_tokens[best_j - 1]
            trailing_match = re.search(r"([.,!?;:]+)$", last_raw)
            trailing = trailing_match.group(1) if trailing_match else ""
            out.append(_format_decimal_canonical(best_val) + trailing)
            i = best_j
        else:
            out.append(raw_tokens[i])
            i += 1

    return " ".join(out)


normalize_lakh_crore_text = normalize_indian_numbers_for_asr


__all__ = [
    "extract_transcript_for_wer",
    "normalize_indian_numbers_for_asr",
    "normalize_lakh_crore_text",
    "spoken_entities_verifier",
]
