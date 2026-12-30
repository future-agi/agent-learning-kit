"""Corpus verifier handoff seam: ``PredictionRecord``, ``Verifier`` protocol, and ``exact_match``.

Track C never edits ``terminal_verdict.py``. It builds a :class:`PredictionRecord`, calls a
:data:`Verifier` returning a :class:`~fi.alk.harness.terminal_verdict.Decision`, and attaches a
reference-free :class:`~fi.alk.bench.world_observation.WorldObservation` payload for the rewards
owner. ``PredictionRecord.reference`` is NEVER logged or serialised.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, DecimalException
from typing import Any, Literal

from ...bench.world_observation import WorldObservation
from ..terminal_verdict import Decision, Status, scored_decision
from .latex import canonical_latex, grade_latex, normalize_latex
from .layout import score_layout
from .vqa_judge import DescriptiveVqaJudge, JudgeUnavailable

# Seven FLEURS languages written without spaces between words (plan_track_c.md §5).
CER_LANGUAGES: frozenset[str] = frozenset(
    {
        "cmn_hans_cn",
        "yue_hant_hk",
        "ja_jp",
        "th_th",
        "lo_la",
        "my_mm",
        "km_kh",
    }
)

RewardUnit = Literal["script", "cer"]
REWARD_UNITS: tuple[RewardUnit, ...] = ("script", "cer")

_WHITESPACE_RE = re.compile(r"\s+")
_LATLON_PAIR_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*[,;\s]\s*(-?\d+(?:\.\d+)?)")
DEFAULT_LATLON_PASS_KM = 25.0
DEFAULT_ASR_MAX_WER = 0.10
DEFAULT_ASR_MAX_CER = 0.05
ERROR_WEIGHT = 0.8
EXACT_WEIGHT = 0.2
OVERLONG_MIN_CHARS = 1024
OVERLONG_REF_MULTIPLIER = 4

# Lightweight Devanagari -> Latin transliteration tables (zero external deps).
_DEVA_INDEPENDENT_VOWELS: dict[str, str] = {
    "\u0905": "a",    # अ
    "\u0906": "aa",   # आ
    "\u0907": "i",    # इ
    "\u0908": "ee",   # ई
    "\u0909": "u",    # उ
    "\u090a": "oo",   # ऊ
    "\u090b": "ri",   # ऋ
    "\u090f": "e",    # ए
    "\u0910": "ai",   # ऐ
    "\u0913": "o",    # ओ
    "\u0914": "au",   # औ
}
_DEVA_MATRAS: dict[str, str] = {
    "\u093e": "a",    # ा
    "\u093f": "i",    # ि
    "\u0940": "i",    # ी
    "\u0941": "u",    # ु
    "\u0942": "u",    # ू
    "\u0943": "ri",   # ृ
    "\u0945": "e",    # ॅ
    "\u0947": "e",    # े
    "\u0948": "ai",   # ै
    "\u0949": "o",    # ॉ
    "\u094b": "o",    # ो
    "\u094c": "au",   # ौ
}
_DEVA_CONSONANTS: dict[str, str] = {
    "\u0915": "k",    # क
    "\u0916": "kh",   # ख
    "\u0917": "g",    # ग
    "\u0918": "gh",   # घ
    "\u0919": "ng",   # ङ
    "\u091a": "ch",   # च
    "\u091b": "chh",  # छ
    "\u091c": "j",    # ज
    "\u091d": "jh",   # झ
    "\u091e": "ny",   # ञ
    "\u091f": "t",    # ट
    "\u0920": "th",   # ठ
    "\u0921": "d",    # ड
    "\u0922": "dh",   # ढ
    "\u0923": "n",    # ण
    "\u0924": "t",    # त
    "\u0925": "th",   # थ
    "\u0926": "d",    # द
    "\u0927": "dh",   # ध
    "\u0928": "n",    # न
    "\u0929": "n",    # ऩ
    "\u092a": "p",    # प
    "\u092b": "ph",   # फ
    "\u092c": "b",    # ब
    "\u092d": "bh",   # भ
    "\u092e": "m",    # म
    "\u092f": "y",    # य
    "\u0930": "r",    # र
    "\u0931": "r",    # ऱ
    "\u0932": "l",    # ल
    "\u0933": "l",    # ळ
    "\u0935": "v",    # व
    "\u0936": "sh",   # श
    "\u0937": "sh",   # ष
    "\u0938": "s",    # स
    "\u0939": "h",    # ह
    "\u0958": "q",    # क़
    "\u0959": "kh",   # ख़
    "\u095a": "g",    # ग़
    "\u095b": "z",    # ज़
    "\u095c": "r",    # ड़
    "\u095d": "rh",   # ढ़
    "\u095e": "f",    # फ़
    "\u095f": "y",    # य़
}
_DEVA_NUKTA_MAP: dict[str, str] = {
    "\u0915": "q",
    "\u0916": "kh",
    "\u0917": "g",
    "\u091c": "z",
    "\u0921": "r",
    "\u0922": "rh",
    "\u092b": "f",
}
_DEVA_DIGITS: dict[str, str] = {chr(0x0966 + d): str(d) for d in range(10)}
_DEVA_VIRAMA = "\u094d"
_DEVA_NUKTA = "\u093c"
_DEVA_ANUSVARA = "\u0902"
_DEVA_CHANDRABINDU = "\u0901"
_DEVA_VISARGA = "\u0903"
_DEVA_WORD_RE = re.compile(r"[\u0900-\u097f]+")

# Spoken English number word tables for zero-dependency ASR canonicalization.
_ASR_UNIT_WORDS: dict[str, int] = {
    "zero": 0,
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
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_ASR_TENS_WORDS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_ASR_SCALE_WORDS: dict[str, int] = {
    "hundred": 100,
    "thousand": 1000,
    "hazaar": 1000,
    "hazar": 1000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "million": 1_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
    "billion": 1_000_000_000,
}
_ASR_INDIAN_SCALE_WORDS: frozenset[str] = frozenset(
    {"hazaar", "hazar", "lakh", "lakhs", "lac", "lacs", "crore", "crores"}
)
_ASR_NUMERIC_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?$")
_ASR_NUMBER_WORDS: frozenset[str] = frozenset(
    (*_ASR_UNIT_WORDS.keys(), *_ASR_TENS_WORDS.keys(), *_ASR_SCALE_WORDS.keys())
)
_ASR_THOUSANDS_COMMA_RE = re.compile(
    r"(?<=\d),(?=\d{3}(?:\D|$)|\d{2}(?:,\d{2})*,\d{3}(?:\D|$))"
)
_ASR_TIME_OCLOCK_RE = re.compile(r"\b(\d{1,2}):00\b", re.IGNORECASE)
_ASR_TIME_ZERO_MIN_RE = re.compile(r"\b(\d{1,2}):0([1-9])\b")
_ASR_TIME_COLON_RE = re.compile(r"\b(\d{1,2}):([1-5]\d)\b")
_ASR_AM_DOT_RE = re.compile(r"\ba\.m\.(?=\W|$)", re.IGNORECASE)
_ASR_PM_DOT_RE = re.compile(r"\bp\.m\.(?=\W|$)", re.IGNORECASE)
_ASR_SPLIT_AM_RE = re.compile(r"(?<=\d)\s+a\s+m\b")
_ASR_SPLIT_PM_RE = re.compile(r"(?<=\d)\s+p\s+m\b")
_ASR_OH_BETWEEN_DIGITS_RE = re.compile(r"(?<=\d)\s+oh\s+(?=\d\b)")


def error_unit_for(
    language: str | None,
    *,
    reward_unit: RewardUnit = "script",
) -> Literal["cer", "wer"]:
    """Return ``'cer'`` for the seven unspaced scripts (or when ``reward_unit='cer'``), else ``'wer'``.

    When ``reward_unit == 'cer'``, character error rate is selected regardless of language
    script (e.g. agglutinative spaced scripts such as Kannada ``kn_in``). Default ``'script'``
    routes the seven unspaced scripts to ``'cer'`` and all others to ``'wer'``.
    """
    if reward_unit not in REWARD_UNITS:
        raise ValueError(f"Unknown reward_unit {reward_unit!r}; expected one of {REWARD_UNITS}")
    if reward_unit == "cer":
        return "cer"
    if language and language.strip().lower() in CER_LANGUAGES:
        return "cer"
    return "wer"


def _levenshtein(seq_a: Sequence[str], seq_b: Sequence[str]) -> int:
    """Two-row Levenshtein edit distance over arbitrary token sequences (stdlib only)."""
    if len(seq_a) < len(seq_b):
        seq_a, seq_b = seq_b, seq_a
    if not seq_b:
        return len(seq_a)
    prev = list(range(len(seq_b) + 1))
    for i, tok_a in enumerate(seq_a, start=1):
        curr = [i]
        for j, tok_b in enumerate(seq_b, start=1):
            cost = 0 if tok_a == tok_b else 1
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def text_error_rate(
    prediction: str,
    reference: str,
    language: str | None = None,
    *,
    reward_unit: RewardUnit = "script",
    case_fold: bool = False,
) -> tuple[float, Literal["cer", "wer"]]:
    """Compute edit-distance error rate and the unit it was measured in.

    * ``reward_unit='script'`` (default): computes CER without whitespace for the seven
      unspaced scripts in :data:`CER_LANGUAGES`, and WER over whitespace-delimited words
      for all other languages.
    * ``reward_unit='cer'``: computes CER regardless of language script. For spaced scripts
      (e.g. ``kn_in``, ``en_us``), collapsed single spaces are preserved so removing word
      boundaries still counts as errors.
    """
    unit = error_unit_for(language, reward_unit=reward_unit)
    pred_norm = normalize_text(prediction, case_fold=case_fold)
    ref_norm = normalize_text(reference, case_fold=case_fold)
    is_unspaced = bool(language and language.strip().lower() in CER_LANGUAGES)

    if unit == "cer":
        if is_unspaced:
            ref_tokens = [c for c in ref_norm if not c.isspace()]
            pred_tokens = [c for c in pred_norm if not c.isspace()]
        else:
            ref_tokens = list(ref_norm)
            pred_tokens = list(pred_norm)
    else:
        ref_tokens = ref_norm.split()
        pred_tokens = pred_norm.split()

    if not ref_tokens:
        raise ValueError("Reference is empty after normalization; cannot score")
    return _levenshtein(pred_tokens, ref_tokens) / len(ref_tokens), unit


def normalize_text(text: str, *, case_fold: bool = False) -> str:
    """Unicode NFC + collapse whitespace + strip (``nfc-whitespace.v1``)."""
    out = _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", text)).strip()
    return out.casefold() if case_fold else out


def _transliterate_devanagari_word(word: str) -> str:
    """Transliterate one Devanagari token into natural Romanized Hindi/Hinglish."""
    out: list[str] = []
    n = len(word)
    i = 0
    prev_was_virama = False
    prev_was_vowel = False
    while i < n:
        ch = word[i]
        if ch in _DEVA_DIGITS:
            out.append(_DEVA_DIGITS[ch])
            prev_was_virama = False
            prev_was_vowel = False
            i += 1
            continue
        if ch in ("\u0964", "\u0965"):  # danda / double danda
            out.append(" ")
            prev_was_virama = False
            prev_was_vowel = False
            i += 1
            continue
        if ch in _DEVA_INDEPENDENT_VOWELS:
            vowel = _DEVA_INDEPENDENT_VOWELS[ch]
            if ch == "\u0906" and prev_was_vowel:
                vowel = "a"
            elif ch == "\u090f" and prev_was_vowel and out and out[-1].endswith("i"):
                vowel = "ye"
            out.append(vowel)
            prev_was_virama = False
            prev_was_vowel = True
            i += 1
            continue
        if ch in _DEVA_CONSONANTS:
            base = _DEVA_CONSONANTS[ch]
            j = i + 1
            if j < n and word[j] == _DEVA_NUKTA:
                base = _DEVA_NUKTA_MAP.get(ch, base)
                j += 1
            # Inspect following sign.
            if j < n and word[j] == _DEVA_VIRAMA:
                out.append(base)
                prev_was_virama = True
                prev_was_vowel = False
                i = j + 1
                continue
            if j < n and word[j] in _DEVA_MATRAS:
                matra = word[j]
                matra_str = _DEVA_MATRAS[matra]
                # Common Hinglish endings: में -> mein, नहीं -> nahi, हैं -> hain
                if j + 1 < n and word[j + 1] in (_DEVA_ANUSVARA, _DEVA_CHANDRABINDU):
                    if matra == "\u0947" and j + 2 == n:
                        out.append(base + "ein")
                        prev_was_virama = False
                        prev_was_vowel = False
                        i = j + 2
                        continue
                    if matra == "\u0940" and j + 2 == n:
                        out.append(base + "i")
                        prev_was_virama = False
                        prev_was_vowel = True
                        i = j + 2
                        continue
                out.append(base + matra_str)
                prev_was_virama = False
                prev_was_vowel = True
                i = j + 1
                continue
            # Inherent schwa decision:
            # Drop word-final schwa unless preceded by virama cluster.
            at_word_end = j == n or (
                j + 1 == n and word[j] in ("\u0964", "\u0965")
            )
            # Medial schwa deletion: non-initial consonant without cluster followed by
            # consonant+matra (e.g. सकते -> sakte, करना -> karna).
            medial_drop = False
            if not at_word_end and i > 0 and not prev_was_virama and j < n and word[j] in _DEVA_CONSONANTS:
                nxt = j + 1
                if nxt < n and word[nxt] == _DEVA_NUKTA:
                    nxt += 1
                if nxt < n and word[nxt] in _DEVA_MATRAS:
                    medial_drop = True
            if (at_word_end and not prev_was_virama and i > 0) or medial_drop:
                out.append(base)
                prev_was_vowel = False
            else:
                out.append(base + "a")
                prev_was_vowel = True
            prev_was_virama = False
            i = j
            continue
        if ch in _DEVA_MATRAS:
            out.append(_DEVA_MATRAS[ch])
            prev_was_virama = False
            prev_was_vowel = True
            i += 1
            continue
        if ch in (_DEVA_ANUSVARA, _DEVA_CHANDRABINDU):
            out.append("n")
            prev_was_virama = False
            prev_was_vowel = False
            i += 1
            continue
        if ch == _DEVA_VISARGA:
            out.append("h")
            prev_was_virama = False
            prev_was_vowel = False
            i += 1
            continue
        if ch in (_DEVA_VIRAMA, _DEVA_NUKTA):
            i += 1
            continue
        out.append(ch)
        prev_was_virama = False
        prev_was_vowel = False
        i += 1
    return "".join(out)


def _has_devanagari(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097f" for ch in text)


def _has_latin(text: str) -> bool:
    return any(("a" <= ch <= "z") or ("A" <= ch <= "Z") for ch in text)


def _transliterate_devanagari(text: str) -> str:
    """Transliterate any Devanagari spans in ``text`` to Romanized Latin (zero external deps)."""
    if not _has_devanagari(text):
        return text
    return _DEVA_WORD_RE.sub(lambda m: _transliterate_devanagari_word(m.group(0)), text)


def _replace_spoken_number_words(tokens: Sequence[str]) -> list[str]:
    """Convert canonical English number-word sequences into digit tokens without merging disjoint numbers.

    Examples:
    * ``["nine", "thirty", "a", "m"]`` -> ``["9", "30", "a", "m"]``
    * ``["one", "thousand", "five", "hundred"]`` -> ``["1500"]``
    * ``["forty", "two"]`` -> ``["42"]``
    * ``["five", "five", "five"]`` -> ``["5", "5", "5"]``
    """
    out: list[str] = []
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        # Handle digit + Indian/Western scale sequences like "5 lakh", "2.5 crore",
        # or "2 crore 50 lakh" -> "25000000".
        if (
            _ASR_NUMERIC_TOKEN_RE.fullmatch(tok)
            and i + 1 < n
            and tokens[i + 1] in _ASR_SCALE_WORDS
            and _ASR_SCALE_WORDS[tokens[i + 1]] >= 1000
        ):
            total_dec = Decimal("0")
            last_scale_num: int | None = None
            j = i
            while j < n:
                if (
                    _ASR_NUMERIC_TOKEN_RE.fullmatch(tokens[j])
                    and j + 1 < n
                    and tokens[j + 1] in _ASR_SCALE_WORDS
                ):
                    scale_v = _ASR_SCALE_WORDS[tokens[j + 1]]
                    if scale_v < 1000 or (last_scale_num is not None and scale_v >= last_scale_num):
                        break
                    total_dec += Decimal(tokens[j]) * Decimal(scale_v)
                    last_scale_num = scale_v
                    j += 2
                    continue
                if tokens[j] == "and" and j + 1 < n and _ASR_NUMERIC_TOKEN_RE.fullmatch(tokens[j + 1]):
                    j += 1
                    continue
                if _ASR_NUMERIC_TOKEN_RE.fullmatch(tokens[j]) and last_scale_num is not None:
                    # Only fold trailing integer smaller than the last scale (e.g. "2 lakh 500").
                    cand_dec = Decimal(tokens[j])
                    if cand_dec < Decimal(last_scale_num):
                        total_dec += cand_dec
                        j += 1
                    break
                break
            if j > i:
                if total_dec == total_dec.to_integral_value():
                    out.append(str(int(total_dec)))
                else:
                    out.append(format(total_dec.normalize(), "f"))
                i = j
                continue

        # Do not convert bare Indian scale nouns ("in lakhs and crores") without a leading number.
        if tok in _ASR_INDIAN_SCALE_WORDS:
            out.append(tok)
            i += 1
            continue

        if tok not in _ASR_NUMBER_WORDS:
            out.append(tok)
            i += 1
            continue

        # Parse one grammatically valid compound number starting at index i.
        total = 0
        current = 0
        used_any = False
        has_tens = False
        has_ones = False
        last_scale: int | None = None
        j = i

        while j < n:
            w = tokens[j]
            if w == "and":
                # Allow "one hundred and fifty" only when a scale preceded and a number follows.
                if (
                    used_any
                    and last_scale is not None
                    and not has_tens
                    and not has_ones
                    and j + 1 < n
                    and (tokens[j + 1] in _ASR_UNIT_WORDS or tokens[j + 1] in _ASR_TENS_WORDS)
                ):
                    j += 1
                    continue
                break
            if w in _ASR_UNIT_WORDS:
                val = _ASR_UNIT_WORDS[w]
                if not used_any:
                    current = val
                    used_any = True
                    has_ones = True
                    j += 1
                    # "zero" never starts a compound number (e.g. "zero five" -> "0 5").
                    if val == 0:
                        break
                    continue
                if has_tens and not has_ones and 1 <= val <= 9:
                    current += val
                    has_ones = True
                    j += 1
                    continue
                if last_scale is not None and not has_tens and not has_ones and val > 0:
                    current += val
                    has_ones = True
                    j += 1
                    continue
                break
            if w in _ASR_TENS_WORDS:
                val = _ASR_TENS_WORDS[w]
                if not used_any:
                    current = val
                    used_any = True
                    has_tens = True
                    j += 1
                    continue
                if last_scale is not None and not has_tens and not has_ones:
                    current += val
                    has_tens = True
                    j += 1
                    continue
                break
            if w in _ASR_SCALE_WORDS:
                scale = _ASR_SCALE_WORDS[w]
                if scale == 100:
                    if not used_any:
                        current = 100
                        used_any = True
                    elif current > 0 and current < 100 and last_scale != 100:
                        current *= 100
                    else:
                        break
                    has_tens = False
                    has_ones = False
                    last_scale = 100
                    j += 1
                    continue
                # thousand / million / billion
                if last_scale is not None and scale >= last_scale and last_scale >= 1000:
                    break
                if not used_any:
                    total += scale
                    used_any = True
                else:
                    if current == 0:
                        break
                    total += current * scale
                    current = 0
                has_tens = False
                has_ones = False
                last_scale = scale
                j += 1
                continue
            break

        if used_any:
            out.append(str(total + current))
            i = j
        else:
            out.append(tok)
            i += 1
    return out


_DEVANAGARI_DIGITS_TRANS = str.maketrans("०१२३४५६७८९", "0123456789")


def _levenshtein_script_aware(
    a: Sequence[str],
    b: Sequence[str],
    matcher: Callable[[str, str], bool],
) -> int:
    """Levenshtein distance using a custom token equality predicate."""
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, start=1):
            cost = 0 if matcher(ca, cb) else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[-1]


def _asr_tokens_match_by_script(a: str, b: str) -> bool:
    """Compare two normalized ASR tokens: lossless within same script, transliterated across scripts."""
    if a == b:
        return True
    a_deva = _has_devanagari(a)
    b_deva = _has_devanagari(b)
    # Same-script Devanagari tokens (e.g. "दीन" vs "दिन", "नही" vs "नहीं") must match losslessly.
    if a_deva == b_deva:
        return False
    # Exactly one token contains Devanagari: compare via transliteration only if the other is Latin.
    a_latin = _has_latin(a)
    b_latin = _has_latin(b)
    if (a_deva and not a_latin and b_latin) or (b_deva and not b_latin and a_latin):
        ta = normalize_asr_text(a, "transcription", transliterate_devanagari=True)
        tb = normalize_asr_text(b, "transcription", transliterate_devanagari=True)
        return bool(ta) and ta == tb
    return False


def normalize_asr_text(
    text: str,
    family: str = "transcription",
    *,
    transliterate_devanagari: bool = False,
) -> str:
    """Normalize an ASR transcript before scoring (ported from FineEnvs ``06-multilingual/asr``).

    * ``transcription``: Unicode NFKC, optional Devanagari->Latin transliteration (enabled ONLY
      when comparing across Devanagari and Latin scripts so same-script Hindi contrasts such as
      ``"दीन"`` vs ``"दिन"`` are never collapsed), currency/thousands-comma/time/number-word
      canonicalization (e.g. ``"9:30 AM"`` == ``"nine thirty a m"``, ``"₹1,500"`` == ``"1500"``),
      punctuation removal (preserving decimal dots and negative signs before digits), casefold,
      and whitespace collapse.
    * ``verbatim_transcription``: Unicode NFKC and collapse whitespace ONLY (preserving
      capitalization, punctuation, and numerals).
    """
    out = unicodedata.normalize("NFKC", text)
    if family == "transcription":
        out = out.translate(_DEVANAGARI_DIGITS_TRANS)
        # Normalize Indian lakh/crore/hazaar/sau phrases (Hindi, Hinglish, Devanagari, English,
        # and mixed digit+word like "1 lakh fifty thousand" or "two point five lakh") and
        # Indian comma-grouped numerals (e.g. "₹1,52,500") via shared _verdict_speech helper.
        from ._verdict_speech import normalize_indian_numbers_for_asr  # noqa: PLC0415

        out = normalize_indian_numbers_for_asr(out)
        if transliterate_devanagari:
            out = _transliterate_devanagari(out)
        # Strip grouped thousands-separator commas (Western 1,500 & Indian 1,25,000) ONLY.
        while True:
            updated = _ASR_THOUSANDS_COMMA_RE.sub("", out)
            if updated == out:
                break
            out = updated
        # Canonicalize clock times and meridiem abbreviations before stripping punctuation.
        out = _ASR_AM_DOT_RE.sub("am", out)
        out = _ASR_PM_DOT_RE.sub("pm", out)
        out = _ASR_TIME_OCLOCK_RE.sub(r"\1", out)
        out = _ASR_TIME_ZERO_MIN_RE.sub(r"\1 0 \2", out)
        out = _ASR_TIME_COLON_RE.sub(r"\1 \2", out)
        # Replace currency symbols (Sc) and Unicode punctuation (P*) with spaces,
        # preserving decimal dots flanked by digits (e.g. "3.14") and negative signs before digits.
        chars: list[str] = []
        n_out = len(out)
        for idx, ch in enumerate(out):
            cat = unicodedata.category(ch)
            if ch == "." and 0 < idx < n_out - 1 and out[idx - 1].isdigit() and out[idx + 1].isdigit():
                chars.append(ch)
            elif (
                ch == "-"
                and idx + 1 < n_out
                and out[idx + 1].isdigit()
                and (idx == 0 or not out[idx - 1].isalnum())
            ):
                chars.append(ch)
            elif cat.startswith("P") or cat == "Sc":
                chars.append(" ")
            else:
                chars.append(ch)
        out = "".join(chars).casefold()
        tokens = _replace_spoken_number_words(out.split())
        out = " ".join(tokens)
        out = _ASR_OH_BETWEEN_DIGITS_RE.sub(" 0 ", out)
        out = _ASR_SPLIT_AM_RE.sub(" am", out)
        out = _ASR_SPLIT_PM_RE.sub(" pm", out)
    return " ".join(out.split())


def is_overlong(raw_prediction: str, reference: str) -> bool:
    """Upstream raw-length guard: ``len(raw) > max(1024, 4 * len(reference))``.

    Measured on the **raw** prediction string before normalization or stripping so whitespace
    padding cannot bypass the guard.
    """
    return len(raw_prediction) > max(OVERLONG_MIN_CHARS, OVERLONG_REF_MULTIPLIER * len(reference))


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two WGS-84 coordinates."""
    r = 6371.0088
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * r * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def _parse_latlon(value: Any) -> tuple[float, float] | None:
    if isinstance(value, Mapping):
        lat = value.get("lat", value.get("latitude"))
        lon = value.get("lon", value.get("lng", value.get("longitude")))
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            lat_f, lon_f = float(lat), float(lon)
            if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
                return lat_f, lon_f
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            lat_f, lon_f = float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
        if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
            return lat_f, lon_f
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith(("{", "[")):
            try:
                return _parse_latlon(json.loads(text))
            except ValueError:
                pass
        match = _LATLON_PAIR_RE.search(text)
        if match:
            lat_f, lon_f = float(match.group(1)), float(match.group(2))
            if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
                return lat_f, lon_f
    return None


@dataclass(frozen=True)
class PredictionRecord:
    """Grader input for one corpus episode.

    ``reference`` is ``repr=False`` and MUST NEVER be serialised into public output, logs,
    or ``world_state``.
    """

    task: str
    family: str
    language: str | None
    script: str | None
    answer: str
    kind: Literal["text", "choice", "label", "boxes", "latlon", "fields", "number"]
    reference: Any = field(repr=False)
    error_unit: Literal["cer", "wer"] | None = None
    normalization: str = "nfc-whitespace.v1"
    image_size: tuple[int, int] | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    reward_unit: RewardUnit = "script"

    def effective_error_unit(self) -> Literal["cer", "wer"]:
        """Resolve scoring unit honouring ``reward_unit='cer'`` over script/task defaults."""
        if self.reward_unit == "cer":
            return "cer"
        if self.reward_unit not in REWARD_UNITS:
            raise ValueError(
                f"Unknown reward_unit {self.reward_unit!r}; expected one of {REWARD_UNITS}"
            )
        if self.error_unit in ("cer", "wer"):
            return self.error_unit
        return error_unit_for(self.language, reward_unit=self.reward_unit)

    def to_public_episode_dict(self) -> dict[str, Any]:
        """Serialisable episode payload for ``world_state.episode`` — NEVER includes ``reference``."""
        payload: dict[str, Any] = {
            "task": self.task,
            "family": self.family,
            "language": self.language,
            "script": self.script,
            "answer": self.answer,
            "kind": self.kind,
            "error_unit": self.error_unit,
            "reward_unit": self.reward_unit,
            "normalization": self.normalization,
        }
        if self.image_size is not None:
            payload["image_size"] = [int(self.image_size[0]), int(self.image_size[1])]
        return payload

    def to_world_observation(self, *, grader_kind: str = "corpus_verifier") -> WorldObservation:
        """Build the Rewards-handoff ``WorldObservation`` envelope (reference strictly excluded)."""
        return WorldObservation(
            world_runtime="corpus_world",
            grader_kind=grader_kind,
            episode=self.to_public_episode_dict(),
        )


Verifier = Callable[[PredictionRecord], Decision]


def exact_match(record: PredictionRecord) -> Decision:
    """Default corpus verifier: NFC + whitespace normalisation, case-folding for choice/label.

    ``latlon`` passes within 25 km (placeholder until the verifier owner ships graded verifiers).
    """
    if record.kind == "latlon":
        pred_ll = _parse_latlon(record.answer)
        ref_ll = _parse_latlon(record.reference)
        if ref_ll is None:
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        if pred_ll is None:
            return Decision(status=Status.FAILED)
        dist_km = haversine_km(pred_ll[0], pred_ll[1], ref_ll[0], ref_ll[1])
        return Decision(
            status=Status.PASSED if dist_km <= DEFAULT_LATLON_PASS_KM else Status.FAILED
        )

    if record.kind == "boxes":
        if record.reference is None:
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        try:
            ref_obj = (
                json.loads(record.reference)
                if isinstance(record.reference, str)
                else record.reference
            )
        except (ValueError, TypeError):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        if not isinstance(ref_obj, (list, dict)):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        try:
            pred_obj = json.loads(record.answer)
        except (ValueError, TypeError):
            return Decision(status=Status.FAILED)
        return Decision(status=Status.PASSED if pred_obj == ref_obj else Status.FAILED)

    if record.reference is None:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    fold = record.kind in ("choice", "label")
    pred_norm = normalize_text(str(record.answer or ""), case_fold=fold)
    ref_norm = normalize_text(str(record.reference), case_fold=fold)
    return Decision(status=Status.PASSED if pred_norm == ref_norm else Status.FAILED)


exact_match.verifier_id = "exact_match.v1"  # type: ignore[attr-defined]


def latex_ocr_verifier(record: PredictionRecord) -> Decision:
    """Graded LaTeX OCR verifier using FineEnvs ``01-latex-ocr`` CER + exact bonus + length guard.

    Returns ``Status.ERRORED`` (ungraded, ``score=None``) when ``record.reference`` is missing
    or empty after normalization. Otherwise returns a graded :class:`Decision` whose ``score``
    is the continuous reward in ``[0.0, 1.0]`` consumed by
    :func:`~fi.alk.harness.terminal_verdict.reward_for`.
    """
    if record.reference is None or not isinstance(record.reference, str):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    if not canonical_latex(normalize_latex(record.reference)):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    grade = grade_latex(str(record.answer or ""), record.reference)
    passed = grade.exact_match and grade.length_factor == 1.0
    return scored_decision(
        passed=passed,
        score=grade.reward,
        verifier=verifier_id_of(latex_ocr_verifier),
        gate=(grade.length_factor == 0.0 and not passed),
    )


latex_ocr_verifier.verifier_id = "latex_ocr_cer.v1"  # type: ignore[attr-defined]


def ocr_cer_verifier(record: PredictionRecord) -> Decision:
    """Graded OCR CER verifier (``0.8 * max(0, 1 - cer) + 0.2 * exact`` + raw overlong guard).

    Used for both ``section_ocr`` and ``page_ocr`` (including Sarvam Indic OCR crops, whose
    official Sarvam metrics are reported separately and NEVER rewarded).
    """
    if record.reference is None or not isinstance(record.reference, str):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_ref = record.reference
    target = normalize_text(raw_ref)
    if not target:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_pred = str(record.answer or "")
    if is_overlong(raw_pred, raw_ref):
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(ocr_cer_verifier),
            gate=True,
        )
    predicted = normalize_text(raw_pred)
    cer = _levenshtein(list(predicted), list(target)) / len(target)
    exact = predicted == target
    reward = ERROR_WEIGHT * max(0.0, 1.0 - cer) + EXACT_WEIGHT * float(exact)
    return scored_decision(
        passed=exact,
        score=reward,
        verifier=verifier_id_of(ocr_cer_verifier),
        provenance={"details": {"error_rate": float(cer), "error_unit": "cer"}},
    )


ocr_cer_verifier.verifier_id = "ocr_cer.v1"  # type: ignore[attr-defined]


def _collect_asr_references(record: PredictionRecord) -> list[str]:
    """Collect unique non-empty canonical reference forms from ``record.reference`` and ``record.metadata``."""
    refs: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned not in refs:
                refs.append(cleaned)

    raw_ref = record.reference
    if isinstance(raw_ref, str):
        _add(raw_ref)
    elif isinstance(raw_ref, Mapping):
        for key in ("reference", "spoken_form", "written_form", "romanized_form"):
            _add(raw_ref.get(key))
        extra_refs = raw_ref.get("references")
        if isinstance(extra_refs, Sequence) and not isinstance(extra_refs, (str, bytes)):
            for item in extra_refs:
                _add(item)
    elif isinstance(raw_ref, Sequence) and not isinstance(raw_ref, (bytes, bytearray)):
        for item in raw_ref:
            _add(item)

    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    for key in ("spoken_form", "written_form", "romanized_form"):
        _add(meta.get(key))
    for seq_key in ("references", "reference_forms"):
        extra_refs = meta.get(seq_key)
        if isinstance(extra_refs, Sequence) and not isinstance(extra_refs, (str, bytes)):
            for item in extra_refs:
                _add(item)

    return refs


def asr_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Graded ASR verifier for ``transcription``, ``verbatim_transcription``, and ``language_id``.

    Uses ``0.8 * max(0, 1 - err) + 0.2 * exact`` with the raw overlong guard
    (``len(raw) > max(1024, 4 * len(reference))``), family-specific normalization
    (:func:`normalize_asr_text`), multi-reference best-match evaluation
    (``reference``, ``spoken_form``, ``written_form``, ``romanized_form``), and
    configurable WER/CER pass threshold (default ``max_wer=0.10`` for WER
    ``transcription``, ``max_cer=0.05`` for CER ``transcription``, and ``0.0``
    for ``verbatim_transcription``).
    """
    raw_refs = _collect_asr_references(record)
    if not raw_refs:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_pred = str(record.answer or "")
    extracted_from_json = False
    if record.family != "language_id":
        from ._verdict_speech import extract_transcript_for_wer  # noqa: PLC0415

        extracted = extract_transcript_for_wer(raw_pred)
        if extracted != raw_pred:
            raw_pred = extracted
            extracted_from_json = True
    longest_ref = max(raw_refs, key=len)
    overlong = is_overlong(raw_pred, longest_ref)

    if record.family == "language_id":
        correct = any(
            raw_pred.strip().casefold() == ref.strip().casefold() for ref in raw_refs
        ) and not overlong
        return scored_decision(
            passed=correct,
            score=1.0 if correct else 0.0,
            verifier=verifier_id_of(asr_verifier),
            gate=overlong,
        )

    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    vc = meta.get("verifier_config") if isinstance(meta.get("verifier_config"), Mapping) else {}
    family = (
        record.family
        if record.family in ("transcription", "verbatim_transcription")
        else "transcription"
    )
    unit = record.effective_error_unit()
    is_unspaced = bool(record.language and record.language.strip().lower() in CER_LANGUAGES)

    # Resolve error-rate pass threshold (kwargs > metadata > verifier_config > family/unit default).
    raw_max_err = kwargs.get("max_wer")
    if raw_max_err is None and unit == "cer":
        raw_max_err = kwargs.get("max_cer")
    if raw_max_err is None:
        raw_max_err = meta.get("max_wer")
    if raw_max_err is None and unit == "cer":
        raw_max_err = meta.get("max_cer")
    if raw_max_err is None:
        raw_max_err = vc.get("max_wer")
    if raw_max_err is None and unit == "cer":
        raw_max_err = vc.get("max_cer")

    if raw_max_err is None:
        if family == "verbatim_transcription":
            max_err = 0.0
        elif unit == "cer":
            max_err = DEFAULT_ASR_MAX_CER
        else:
            max_err = DEFAULT_ASR_MAX_WER
    else:
        if isinstance(raw_max_err, bool):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        try:
            max_err = float(raw_max_err)
        except (TypeError, ValueError):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )
        if not math.isfinite(max_err) or not (0.0 <= max_err <= 1.0):
            return Decision(
                status=Status.ERRORED,
                failure_code="verifier_failed",
                failure_detail="the corpus verifier failed",
            )

    def _tokenize(norm_text: str) -> list[str]:
        if unit == "cer":
            if is_unspaced:
                return [c for c in norm_text if not c.isspace()]
            return list(norm_text)
        return norm_text.split()

    normalized_refs: list[tuple[str, str, list[str]]] = []
    for cand_ref in raw_refs:
        ref_norm = normalize_asr_text(cand_ref, family)
        if not ref_norm:
            continue
        ref_tokens = _tokenize(ref_norm)
        if ref_tokens:
            normalized_refs.append((cand_ref, ref_norm, ref_tokens))

    if not normalized_refs:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    if overlong:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(asr_verifier),
            gate=True,
        )

    pred_has_deva = _has_devanagari(raw_pred)
    pred_has_latin = _has_latin(raw_pred)
    pred_is_latin_only = pred_has_latin and not pred_has_deva
    pred_is_mixed = pred_has_deva and pred_has_latin
    any_ref_has_deva = any(_has_devanagari(cand_ref) for cand_ref, _, _ in normalized_refs)
    # P1-5 & R3-P1-1: When the prediction contains Devanagari and at least one Devanagari
    # reference exists, skip Latin-only references (e.g. `romanized_form`) so lossy
    # cross-script transliteration cannot bypass Devanagari minimal pairs (दीन vs दिन),
    # even when the prediction also includes an ASCII token ("aaj दीन").
    # Collect any Latin-only companion references (e.g. `romanized_form`) so mixed-script
    # Hinglish predictions can match Latin loanwords ("order", "deliver") against their
    # exact Latin spelling while keeping EVERY Devanagari token strictly lossless against
    # the Devanagari reference ("दीन" != "दिन", "नही" != "नहीं").
    latin_companion_refs: list[list[str]] = [
        entry[2]
        for entry in normalized_refs
        if not _has_devanagari(entry[0]) and _has_latin(entry[0])
    ]
    if pred_has_deva and any_ref_has_deva:
        candidate_refs = [
            entry
            for entry in normalized_refs
            if _has_devanagari(entry[0])
        ]
        if not candidate_refs:
            candidate_refs = normalized_refs
    else:
        candidate_refs = normalized_refs

    pred_norm_native = normalize_asr_text(raw_pred, family)
    pred_tokens_native = _tokenize(pred_norm_native)
    pred_norm_translit: str | None = None
    pred_tokens_translit: list[str] | None = None

    best_err = float("inf")
    best_exact = False
    best_reward = -1.0
    for cand_ref, ref_norm_native, ref_tokens_native in candidate_refs:
        ref_has_deva = _has_devanagari(cand_ref)
        ref_has_latin = _has_latin(cand_ref)
        ref_is_latin_only = ref_has_latin and not ref_has_deva
        ref_is_mixed = ref_has_deva and ref_has_latin
        # R3-P1-1: Never run whole mixed-script strings through lossy transliteration
        # when comparing against a Devanagari reference. Instead:
        # - Whole-string transliteration ONLY when one side is purely Latin (no Devanagari
        #   tokens to conflate on that side).
        # - Token-by-token script-aware comparison whenever either side is mixed-script
        #   against a Devanagari reference: same-script Devanagari tokens stay lossless
        #   ("दीन" != "दिन"), while cross-script token pairs ("aaj" == "आज") match and
        #   Latin loanwords ("order", "deliver") may also match aligned `romanized_form` tokens.
        pure_cross_script = family == "transcription" and (
            (pred_has_deva and ref_is_latin_only)
            or (ref_has_deva and pred_is_latin_only)
        )
        mixed_with_deva = family == "transcription" and (
            (pred_is_mixed and ref_has_deva)
            or (ref_is_mixed and pred_has_deva)
        )
        if pure_cross_script:
            if pred_norm_translit is None or pred_tokens_translit is None:
                pred_norm_translit = normalize_asr_text(
                    raw_pred, family, transliterate_devanagari=True
                )
                pred_tokens_translit = _tokenize(pred_norm_translit)
            eff_pred_norm = pred_norm_translit
            eff_pred_tokens = pred_tokens_translit
            eff_ref_norm = normalize_asr_text(
                cand_ref, family, transliterate_devanagari=True
            )
            eff_ref_tokens = _tokenize(eff_ref_norm)
            if not eff_ref_tokens:
                eff_ref_norm = ref_norm_native
                eff_ref_tokens = ref_tokens_native
            err = _levenshtein(eff_pred_tokens, eff_ref_tokens) / len(eff_ref_tokens)
            exact = eff_pred_norm == eff_ref_norm
        elif mixed_with_deva:
            if unit == "wer":
                # Build per-position accepted Latin aliases from same-length Latin-only
                # companion references (e.g. `romanized_form`), applied ONLY to Latin pred tokens.
                aligned_companions = [
                    comp for comp in latin_companion_refs if len(comp) == len(ref_tokens_native)
                ]
                # Position-aware token matching when aligned companions exist, else plain token matcher.
                if aligned_companions:
                    m_len = len(pred_tokens_native)
                    n_len = len(ref_tokens_native)
                    dp_prev = list(range(n_len + 1))
                    for i_idx, p_tok in enumerate(pred_tokens_native, start=1):
                        dp_curr = [i_idx] + [0] * n_len
                        p_is_latin_only = _has_latin(p_tok) and not _has_devanagari(p_tok)
                        for j_idx, r_tok in enumerate(ref_tokens_native, start=1):
                            matched = _asr_tokens_match_by_script(p_tok, r_tok) or (
                                p_is_latin_only
                                and any(comp[j_idx - 1] == p_tok for comp in aligned_companions)
                            )
                            dp_curr[j_idx] = min(
                                dp_prev[j_idx] + 1,
                                dp_curr[j_idx - 1] + 1,
                                dp_prev[j_idx - 1] + (0 if matched else 1),
                            )
                        dp_prev = dp_curr
                    err = dp_prev[-1] / n_len
                    exact = m_len == n_len and dp_prev[-1] == 0
                else:
                    err = _levenshtein_script_aware(
                        pred_tokens_native, ref_tokens_native, _asr_tokens_match_by_script
                    ) / len(ref_tokens_native)
                    exact = len(pred_tokens_native) == len(ref_tokens_native) and all(
                        _asr_tokens_match_by_script(p, r)
                        for p, r in zip(pred_tokens_native, ref_tokens_native)
                    )
            else:
                # CER with mixed-script + Devanagari: align word-by-word so only
                # cross-script word pairs transliterate while same-script Devanagari
                # words keep exact character-level error rates.
                p_words = pred_norm_native.split()
                r_words = ref_norm_native.split()
                if len(p_words) == len(r_words) and r_words:
                    aligned_p: list[str] = []
                    aligned_r: list[str] = []
                    for pw, rw in zip(p_words, r_words):
                        if _has_devanagari(pw) != _has_devanagari(rw) and (
                            (_has_devanagari(pw) and not _has_latin(pw) and _has_latin(rw))
                            or (_has_devanagari(rw) and not _has_latin(rw) and _has_latin(pw))
                        ):
                            aligned_p.append(
                                normalize_asr_text(pw, "transcription", transliterate_devanagari=True)
                            )
                            aligned_r.append(
                                normalize_asr_text(rw, "transcription", transliterate_devanagari=True)
                            )
                        else:
                            aligned_p.append(pw)
                            aligned_r.append(rw)
                    eff_p = " ".join(aligned_p)
                    eff_r = " ".join(aligned_r)
                    eff_p_toks = _tokenize(eff_p)
                    eff_r_toks = _tokenize(eff_r) or ref_tokens_native
                    err = _levenshtein(eff_p_toks, eff_r_toks) / len(eff_r_toks)
                    exact = eff_p == eff_r
                else:
                    err = _levenshtein(pred_tokens_native, ref_tokens_native) / len(ref_tokens_native)
                    exact = pred_norm_native == ref_norm_native
        else:
            err = _levenshtein(pred_tokens_native, ref_tokens_native) / len(ref_tokens_native)
            exact = pred_norm_native == ref_norm_native

        reward = ERROR_WEIGHT * max(0.0, 1.0 - err) + EXACT_WEIGHT * float(exact)
        if (
            err < best_err
            or (err == best_err and exact and not best_exact)
            or (err == best_err and exact == best_exact and reward > best_reward)
        ):
            best_err = err
            best_exact = exact
            best_reward = reward

    passed = best_exact if max_err <= 0.0 else (best_err <= max_err + 1e-12)
    asr_details: dict[str, Any] = {
        "error_rate": float(best_err),
        "error_unit": unit,
        "max_error_rate": float(max_err),
        "references_evaluated": len(candidate_refs),
    }
    if extracted_from_json:
        asr_details["extracted_from_json"] = True
    return scored_decision(
        passed=passed,
        score=best_reward,
        verifier=verifier_id_of(asr_verifier),
        provenance={"details": asr_details},
    )


asr_verifier.verifier_id = "asr_error_rate.v1"  # type: ignore[attr-defined]


def _extract_mcq_choice_from_json(raw_pred: str) -> str | None:
    """Extract a single MCQ choice string from a JSON object response when unambiguous.

    Supports singular keys (``answer``, ``choice``, ``option``, ``selected``, ``value``),
    single-key dicts (e.g. ``{"task_0_mcq": "B"}``), and single-entry ``{"answers": ...}``
    wrappers while failing closed on ambiguous multi-key objects without a recognized key.
    """
    if "{" not in raw_pred:
        return None
    obj, _err = _parse_json_object(raw_pred)
    if obj is None:
        return None

    # Unwrap single-level {"answers": ...} or {"tasks": ...} wrappers if present.
    for container_key in ("answers", "tasks"):
        if container_key in obj and len(obj) == 1:
            inner = obj[container_key]
            if isinstance(inner, str):
                return inner.strip()
            if isinstance(inner, dict):
                obj = inner
                break
            if isinstance(inner, list) and len(inner) == 1 and isinstance(inner[0], str):
                return inner[0].strip()

    for key in ("answer", "choice", "option", "selected", "value"):
        if key in obj:
            val = obj[key]
            if isinstance(val, str):
                return val.strip()
            return None

    if len(obj) == 1:
        sole_val = next(iter(obj.values()))
        if isinstance(sole_val, str):
            return sole_val.strip()
    return None


def mcq_vqa_verifier(record: PredictionRecord) -> Decision:
    """Multiple-choice VQA verifier: exact uppercase letter match + raw overlong guard.

    Accepts both bare choice strings (``"B"``) and single-question JSON wrappers such as
    ``{"answer": "B"}``, ``{"choice": "B"}``, ``{"option": "B"}``, ``{"selected": "B"}``,
    ``{"value": "B"}``, or unambiguous single-key dicts while preserving strict uppercase
    matching and the raw overlong guard.
    """
    if record.reference is None or not isinstance(record.reference, str):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_ref = record.reference.strip()
    if not raw_ref:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    raw_pred = str(record.answer or "")
    overlong = is_overlong(raw_pred, raw_ref)
    extracted = None if overlong else _extract_mcq_choice_from_json(raw_pred)
    candidate = extracted if extracted is not None else raw_pred.strip()
    exact = (candidate == raw_ref) and not overlong
    provenance = {"details": {"extracted_from_json": True}} if extracted is not None else None
    return scored_decision(
        passed=exact,
        score=1.0 if exact else 0.0,
        verifier=verifier_id_of(mcq_vqa_verifier),
        gate=overlong,
        provenance=provenance,
    )


mcq_vqa_verifier.verifier_id = "mcq_vqa.v1"  # type: ignore[attr-defined]


def layout_detection_verifier(record: PredictionRecord) -> Decision:
    """Document layout detection verifier: class-aware mean F1 over IoU ``0.50:0.05:0.95``.

    Unparseable predictions receive ``Decision(status=Status.FAILED, score=0.0)``.
    Missing or malformed references return ``Status.ERRORED`` (``score=None``).
    """
    if record.reference is None:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    width: int | None = None
    height: int | None = None
    # Prefer original unscaled image dimensions from task metadata over downscaled door.image_size.
    orig_w = record.metadata.get("image_width")
    orig_h = record.metadata.get("image_height")
    if not (isinstance(orig_w, int) and not isinstance(orig_w, bool) and isinstance(orig_h, int) and not isinstance(orig_h, bool)):
        orig_w = record.metadata.get("page_width")
        orig_h = record.metadata.get("page_height")
    if (
        isinstance(orig_w, int)
        and not isinstance(orig_w, bool)
        and isinstance(orig_h, int)
        and not isinstance(orig_h, bool)
    ):
        width, height = orig_w, orig_h
    elif record.image_size is not None:
        width, height = int(record.image_size[0]), int(record.image_size[1])
    page_dimensions = (
        record.metadata.get("page_dimensions")
        if isinstance(record.metadata.get("page_dimensions"), Mapping)
        else None
    )
    try:
        reward, metrics = score_layout(
            str(record.answer or ""),
            record.reference,
            width=width,
            height=height,
            page_dimensions=page_dimensions,
        )
    except (ValueError, TypeError):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    return scored_decision(
        passed=bool(metrics.get("exact_match")),
        score=reward,
        verifier=verifier_id_of(layout_detection_verifier),
    )


layout_detection_verifier.verifier_id = "layout_detection.v1"  # type: ignore[attr-defined]


def descriptive_vqa_verifier(
    record: PredictionRecord,
    *,
    judge: DescriptiveVqaJudge | None = None,
) -> Decision:
    """Strict 6-boolean reference-based ``descriptive_vqa`` verifier.

    All 6 schema booleans must pass -> ``Status.PASSED, score=1.0``, else ``Status.FAILED, score=0.0``.
    Transport, credential, or schema failures (:class:`JudgeUnavailable`) return
    ``Status.ERRORED, score=None`` per INV-1 (never silently scored as 0).
    """
    if record.reference is None or not isinstance(record.reference, str) or not normalize_text(record.reference):
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    active_judge = judge if judge is not None else DescriptiveVqaJudge()
    question = str(record.metadata.get("question") or record.metadata.get("prompt") or "")
    try:
        reward, metrics = active_judge.score(
            language=str(record.language or "en"),
            question=question,
            reference=record.reference,
            candidate=str(record.answer or ""),
        )
    except JudgeUnavailable:
        return Decision(
            status=Status.ERRORED,
            score=None,
            failure_code="judge_unavailable",
            failure_detail="the descriptive VQA judge is unavailable",
        )
    except (ValueError, TypeError):
        return Decision(
            status=Status.ERRORED,
            score=None,
            failure_code="verifier_failed",
            failure_detail="the corpus verifier failed",
        )
    passed = bool(metrics.get("judge_accepted"))
    return scored_decision(
        passed=passed,
        score=reward,
        verifier=verifier_id_of(descriptive_vqa_verifier),
    )


descriptive_vqa_verifier.verifier_id = "descriptive_vqa.v1"  # type: ignore[attr-defined]


def make_descriptive_vqa_verifier(judge: DescriptiveVqaJudge) -> Verifier:
    """Bind a configured :class:`DescriptiveVqaJudge` into a standard :data:`Verifier`."""

    def _bound(record: PredictionRecord) -> Decision:
        return descriptive_vqa_verifier(record, judge=judge)

    _bound.verifier_id = descriptive_vqa_verifier.verifier_id  # type: ignore[attr-defined]
    return _bound


def multilingual_ocr_verifier(
    record: PredictionRecord,
    *,
    judge: DescriptiveVqaJudge | None = None,
) -> Decision:
    """Dispatch multilingual OCR/VQA grading across all 5 canonical upstream families."""
    if record.family in ("section_ocr", "page_ocr"):
        return ocr_cer_verifier(record)
    if record.family == "mcq_vqa":
        return mcq_vqa_verifier(record)
    if record.family == "layout_detection":
        return layout_detection_verifier(record)
    if record.family == "descriptive_vqa":
        return descriptive_vqa_verifier(record, judge=judge)
    return Decision(
        status=Status.ERRORED,
        score=None,
        failure_code="verifier_failed",
        failure_detail="the corpus verifier failed",
    )


multilingual_ocr_verifier.verifier_id = "multilingual_ocr.v1"  # type: ignore[attr-defined]


def verifier_id_of(verifier: Verifier) -> str:
    return str(getattr(verifier, "verifier_id", None) or getattr(verifier, "__name__", "custom"))


def street_geolocation_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Delegate to C5 ``geo_session.street_geolocation_verifier`` (avoids circular import)."""
    from .geo_session import street_geolocation_verifier as _geo_verifier

    return _geo_verifier(record, **kwargs)


street_geolocation_verifier.verifier_id = "street_geolocation_haversine.v1"  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Synthetic modality verifiers (document_fields.v1, numeric_answer.v1)
# ---------------------------------------------------------------------------

_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_-]*)\s*\n?(.*?)\n?```", re.DOTALL)
_CURRENCY_PREFIX_RE = re.compile(
    r"^(?:"
    r"US\$|CA\$|A\$|S\$|HK\$|[$€£₹¥₩₽]"
    r"|(?:USD|EUR|GBP|INR|JPY|CAD|AUD|CHF|CNY|RMB|SGD|AED|HKD|NZD|Rs\.?)(?=\s|$|[+\-0-9.(])"
    r")\s*",
    re.IGNORECASE,
)
_CURRENCY_SUFFIX_RE = re.compile(
    r"(?:"
    r"\s*(?:US\$|CA\$|A\$|S\$|HK\$|[$€£₹¥₩₽])"
    r"|\s+(?:USD|EUR|GBP|INR|JPY|CAD|AUD|CHF|CNY|RMB|SGD|AED|HKD|NZD|Rs\.?)"
    r"|(?<=[0-9)])(?:USD|EUR|GBP|INR|JPY|CAD|AUD|CHF|CNY|RMB|SGD|AED|HKD|NZD)"
    r")$",
    re.IGNORECASE,
)
_STRICT_DECIMAL_RE = re.compile(
    r"^[+-]?(?:"
    r"\d{1,3}(?:,\d{3})+(?:\.\d+)?"
    r"|\d{1,2}(?:,\d{2})+,\d{3}(?:\.\d+)?"
    r"|\d+(?:\.\d+)?"
    r"|\.\d+"
    r")(?:[eE][+-]?\d+)?$"
)
_STRICT_INT_RE = re.compile(
    r"^[+-]?(?:"
    r"\d{1,3}(?:,\d{3})+"
    r"|\d{1,2}(?:,\d{2})+,\d{3}"
    r"|\d+"
    r")(?:\.0+)?$"
)
_NON_FINITE_WORD_RE = re.compile(r"^[+-]?(?:nan|inf|infinity)$", re.IGNORECASE)
_PERCENT_SUFFIX_RE = re.compile(r"\s*(?:%|percent|pct)$", re.IGNORECASE)
_ANSWER_PREFIX_RE = re.compile(
    r"^(?:final\s+answer|answer|result|value)\s*[:=]\s*",
    re.IGNORECASE,
)
_TRAILING_PROSE_DELIM_RE = re.compile(r"(?:—|–|;|\s\(|,\s[A-Za-z])")
_DATE_YMD_RE = re.compile(r"^(\d{4})([-/.])(\d{1,2})\2(\d{1,2})$")
_DATE_DMY_MDY_RE = re.compile(r"^(\d{1,2})([-/.])(\d{1,2})\2(\d{4})$")
_DATE_MDY_TEXT_RE = re.compile(
    r"^([A-Za-z]+\.?)[\s-]+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,\s*|[\s-]+)(\d{4})$",
    re.IGNORECASE,
)
_DATE_DMY_TEXT_RE = re.compile(
    r"^(\d{1,2})(?:st|nd|rd|th)?[\s-]+([A-Za-z]+\.?)(?:\s*,\s*|[\s-]+)(\d{4})$",
    re.IGNORECASE,
)
_DATE_YMD_TEXT_RE = re.compile(
    r"^(\d{4})[\s-]+([A-Za-z]+\.?)[\s-]+(\d{1,2})(?:st|nd|rd|th)?$",
    re.IGNORECASE,
)
_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_SUPPORTED_FIELD_TYPES: frozenset[str] = frozenset(
    {"decimal", "currency", "date", "int", "bool", "string"}
)
_BOOL_TRUE_TOKENS: frozenset[str] = frozenset({"true", "yes", "y", "1", "t"})
_BOOL_FALSE_TOKENS: frozenset[str] = frozenset({"false", "no", "n", "0", "f"})
_PERCENT_MODES: frozenset[str] = frozenset({"auto", "fraction", "ratio", "points", "percent"})
_PERCENT_UNITS: frozenset[str] = frozenset({"%", "percent", "pct"})

DEFAULT_NUMERIC_ABS_TOL = 1e-6
DEFAULT_NUMERIC_REL_TOL = 0.01


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def _strict_json_loads(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_json_constant)


def _parse_json_object(raw: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse a JSON object from raw text or a fenced markdown block."""
    text = unicodedata.normalize("NFC", raw).strip()
    if not text:
        return None, "empty_answer"

    if text.startswith("{"):
        try:
            obj = _strict_json_loads(text)
        except (ValueError, TypeError, RecursionError):
            pass
        else:
            if isinstance(obj, dict):
                return obj, None
            return None, "expected_json_object"

    fenced = _FENCED_BLOCK_RE.findall(text) if "```" in text else []
    if fenced:
        json_blocks = [body.strip() for lang, body in fenced if lang.strip().lower() == "json"]
        plain_blocks = [body.strip() for lang, body in fenced if not lang.strip()]
        other_blocks = [
            body.strip()
            for lang, body in fenced
            if lang.strip() and lang.strip().lower() != "json"
        ]
        saw_non_dict = False
        for block in (*json_blocks, *plain_blocks, *other_blocks):
            if not block:
                continue
            try:
                obj = _strict_json_loads(block)
            except (ValueError, TypeError, RecursionError):
                continue
            if isinstance(obj, dict):
                return obj, None
            saw_non_dict = True
        if saw_non_dict:
            return None, "expected_json_object"
        return None, "invalid_json"

    try:
        obj = _strict_json_loads(text)
    except (ValueError, TypeError, RecursionError):
        return None, "invalid_json"
    if isinstance(obj, dict):
        return obj, None
    return None, "expected_json_object"


def _parse_decimal(value: Any, *, allow_currency: bool = True) -> Decimal | None:
    """Parse a finite :class:`Decimal` from a numeric value or formatted string."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if not isinstance(value, str):
        return None

    s = " ".join(unicodedata.normalize("NFC", value).replace("\u2212", "-").split())
    if not s:
        return None

    neg = False
    if s.startswith("(") and s.endswith(")"):
        inner = s[1:-1].strip()
        if not inner or inner.startswith(("+", "-")):
            return None
        neg = True
        s = inner

    if not neg and s.startswith(("+", "-")):
        sign_prefix = s[0]
        rest = s[1:].strip()
        if allow_currency and _CURRENCY_PREFIX_RE.match(rest):
            if sign_prefix == "-":
                neg = True
            s = rest

    if allow_currency:
        s = _CURRENCY_PREFIX_RE.sub("", s, count=1).strip()
        s = _CURRENCY_SUFFIX_RE.sub("", s, count=1).strip()

    if not neg and s.startswith("(") and s.endswith(")"):
        inner = s[1:-1].strip()
        if not inner or inner.startswith(("+", "-")):
            return None
        neg = True
        s = inner
        if allow_currency:
            s = _CURRENCY_PREFIX_RE.sub("", s, count=1).strip()
            s = _CURRENCY_SUFFIX_RE.sub("", s, count=1).strip()

    if neg and s.startswith(("+", "-")):
        return None

    if not _STRICT_DECIMAL_RE.fullmatch(s):
        return None

    try:
        parsed = Decimal(s.replace(",", ""))
    except (DecimalException, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return -parsed if neg else parsed


def _parse_date(value: Any, *, date_order: str | None = None) -> str | None:
    """Normalize unambiguous date representations into canonical ISO ``YYYY-MM-DD``."""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        return None

    text = _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", value)).strip()
    if not text:
        return None

    year: int | None = None
    month: int | None = None
    day: int | None = None

    ymd_match = _DATE_YMD_RE.fullmatch(text)
    if ymd_match:
        year = int(ymd_match.group(1))
        month = int(ymd_match.group(3))
        day = int(ymd_match.group(4))
    else:
        dmy_mdy = _DATE_DMY_MDY_RE.fullmatch(text)
        if dmy_mdy:
            a = int(dmy_mdy.group(1))
            b = int(dmy_mdy.group(3))
            year = int(dmy_mdy.group(4))
            if date_order == "dmy":
                day, month = a, b
            elif date_order == "mdy":
                month, day = a, b
            elif a > 12 and 1 <= b <= 12:
                day, month = a, b
            elif b > 12 and 1 <= a <= 12:
                month, day = a, b
            elif a == b and 1 <= a <= 12:
                month, day = a, b
            else:
                return None
        else:
            mdy_text = _DATE_MDY_TEXT_RE.fullmatch(text)
            if mdy_text:
                month = _MONTH_NAMES.get(mdy_text.group(1).rstrip(".").lower())
                day = int(mdy_text.group(2))
                year = int(mdy_text.group(3))
            else:
                dmy_text = _DATE_DMY_TEXT_RE.fullmatch(text)
                if dmy_text:
                    day = int(dmy_text.group(1))
                    month = _MONTH_NAMES.get(dmy_text.group(2).rstrip(".").lower())
                    year = int(dmy_text.group(3))
                else:
                    ymd_text = _DATE_YMD_TEXT_RE.fullmatch(text)
                    if ymd_text:
                        year = int(ymd_text.group(1))
                        month = _MONTH_NAMES.get(ymd_text.group(2).rstrip(".").lower())
                        day = int(ymd_text.group(3))

    if year is None or month is None or day is None:
        return None
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def _parse_int(value: Any) -> int | None:
    """Canonical integer parse (rejects bools and non-integral floats)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, Decimal):
        try:
            if not value.is_finite() or value != value.to_integral_value():
                return None
            return int(value)
        except (DecimalException, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None

    s = " ".join(unicodedata.normalize("NFC", value).replace("\u2212", "-").split())
    if not s or not _STRICT_INT_RE.fullmatch(s):
        return None
    cleaned = s.replace(",", "")
    if "." in cleaned:
        cleaned = cleaned.split(".", 1)[0]
    try:
        return int(cleaned)
    except ValueError:
        return None


def _parse_bool(value: Any) -> bool | None:
    """Canonical boolean parse."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        tok = normalize_text(value, case_fold=True)
        if tok in _BOOL_TRUE_TOKENS:
            return True
        if tok in _BOOL_FALSE_TOKENS:
            return False
    return None


def _parse_non_negative_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out) or out < 0.0:
        return None
    return out


def _infer_field_type(ref_value: Any) -> str:
    if isinstance(ref_value, bool):
        return "bool"
    if isinstance(ref_value, int):
        return "int"
    if isinstance(ref_value, (float, Decimal)):
        return "decimal"
    if isinstance(ref_value, (date, datetime)):
        return "date"
    return "string"


def _compare_document_field(
    pred_value: Any,
    ref_value: Any,
    *,
    field_type: str,
    case_sensitive: bool,
    date_order: str | None,
    abs_tol: Decimal | None,
    rel_tol: Decimal | None,
) -> tuple[bool, bool]:
    """Compare one document field. Returns ``(matched, reference_valid)``."""
    if ref_value is None:
        return (pred_value is None), True

    if field_type in ("decimal", "currency"):
        ref_dec = _parse_decimal(ref_value, allow_currency=True)
        if ref_dec is None:
            return False, False
        pred_dec = _parse_decimal(pred_value, allow_currency=True)
        if pred_dec is None:
            return False, True
        if abs_tol is None and rel_tol is None:
            try:
                return (pred_dec == ref_dec), True
            except (DecimalException, OverflowError):
                return False, True
        a_tol = abs_tol if abs_tol is not None else Decimal("0")
        r_tol = rel_tol if rel_tol is not None else Decimal("0")
        try:
            tol = max(a_tol, r_tol * abs(ref_dec))
        except (DecimalException, OverflowError):
            return False, False
        try:
            return (abs(pred_dec - ref_dec) <= tol), True
        except (DecimalException, OverflowError):
            return False, True

    if field_type == "date":
        ref_date = _parse_date(ref_value, date_order=date_order)
        if ref_date is None:
            return False, False
        pred_date = _parse_date(pred_value, date_order=date_order)
        if pred_date is None:
            return False, True
        return (pred_date == ref_date), True

    if field_type == "int":
        ref_int = _parse_int(ref_value)
        if ref_int is None:
            return False, False
        pred_int = _parse_int(pred_value)
        if pred_int is None:
            return False, True
        return (pred_int == ref_int), True

    if field_type == "bool":
        ref_bool = _parse_bool(ref_value)
        if ref_bool is None:
            return False, False
        pred_bool = _parse_bool(pred_value)
        if pred_bool is None:
            return False, True
        return (pred_bool == ref_bool), True

    # Default: "string"
    if isinstance(ref_value, (list, dict)):
        return (pred_value == ref_value), True
    if pred_value is None or isinstance(pred_value, (bool, list, dict)):
        return False, True
    if isinstance(pred_value, float) and not math.isfinite(pred_value):
        return False, True
    ref_norm = normalize_text(str(ref_value), case_fold=not case_sensitive)
    pred_norm = normalize_text(str(pred_value), case_fold=not case_sensitive)
    return (pred_norm == ref_norm), True


def _verifier_error() -> Decision:
    return Decision(
        status=Status.ERRORED,
        failure_code="verifier_failed",
        failure_detail="the corpus verifier failed",
    )


def _cfg_get(
    kwargs: Mapping[str, Any],
    meta: Mapping[str, Any],
    key: str,
    default: Any = None,
) -> Any:
    """Resolve verifier option with precedence: kwargs > metadata > metadata['verifier_config'] > default."""
    if key in kwargs and kwargs[key] is not None:
        return kwargs[key]
    if key in meta and meta[key] is not None:
        return meta[key]
    vc = meta.get("verifier_config")
    if isinstance(vc, Mapping) and key in vc and vc[key] is not None:
        return vc[key]
    return default


def _parse_critical_fields(raw: Any) -> tuple[list[str] | None, bool]:
    """Validate optional ``critical_fields`` list. Returns ``(fields_or_None, is_valid)``."""
    if raw is None:
        return [], True
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return None, False
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            return None, False
        cleaned = item.strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out, True


def document_fields_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Type-aware structured document field extraction verifier (``document_fields.v1``).

    Parses a JSON object from ``record.answer`` (raw or fenced markdown block) and compares
    each reference field using optional ``field_types`` metadata (``decimal``, ``currency``,
    ``date``, ``int``, ``bool``, ``string``). Supports explicit ``pass_threshold`` (default
    ``1.0`` for backwards compatibility) and optional ``critical_fields`` (every critical field
    present in the reference must match in addition to ``score >= pass_threshold``).
    ``record.reference`` values are NEVER exposed in public decision provenance or details.
    """
    meta = record.metadata or {}

    raw_ref = record.reference
    if raw_ref is None:
        return _verifier_error()
    if isinstance(raw_ref, str):
        try:
            raw_ref = _strict_json_loads(raw_ref)
        except (ValueError, TypeError):
            return _verifier_error()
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
            if norm_type not in _SUPPORTED_FIELD_TYPES:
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

    # Validate reference values upfront so malformed references always return ERRORED.
    ref_items = [(str(k), v) for k, v in raw_ref.items()]
    ref_key_set = {k for k, _ in ref_items}
    if critical_fields and any(k not in ref_key_set for k in critical_fields):
        return _verifier_error()
    resolved_types: dict[str, str] = {}
    for key, ref_val in ref_items:
        ftype = field_types.get(key) or _infer_field_type(ref_val)
        resolved_types[key] = ftype
        _, ref_ok = _compare_document_field(
            None,
            ref_val,
            field_type=ftype,
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        if not ref_ok:
            return _verifier_error()

    total_fields = len(ref_items)
    pred_obj, parse_err = _parse_json_object(str(record.answer or ""))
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
            verifier=verifier_id_of(document_fields_verifier),
            threshold=pass_threshold,
            provenance={"details": details_err},
        )

    field_matches: dict[str, bool] = {}
    matched_fields = 0
    for key, ref_val in ref_items:
        if key not in pred_obj:
            field_matches[key] = False
            continue
        matched, _ = _compare_document_field(
            pred_obj[key],
            ref_val,
            field_type=resolved_types[key],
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
    details_ok: dict[str, Any] = {
        "parsed_ok": True,
        "matched_fields": matched_fields,
        "total_fields": total_fields,
        "field_matches": field_matches,
    }
    if critical_fields:
        details_ok["critical_fields"] = list(critical_fields)
        details_ok["failed_critical_fields"] = failed_critical
    return scored_decision(
        passed=passed,
        score=score,
        verifier=verifier_id_of(document_fields_verifier),
        threshold=pass_threshold,
        provenance={"details": details_ok},
    )


document_fields_verifier.verifier_id = "document_fields.v1"  # type: ignore[attr-defined]


_UNREADABLE_FIELD_SENTINELS: frozenset[str] = frozenset(
    {
        "",
        "null",
        "none",
        "n/a",
        "na",
        "unreadable",
        "illegible",
        "redacted",
        "damaged",
        "torn",
        "missing",
        "occluded",
        "[redacted]",
        "[unreadable]",
    }
)


def _is_unreadable_prediction(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _UNREADABLE_FIELD_SENTINELS
    return False


_LINE_TOTAL_KEY_RE = re.compile(r"^line_(\d+)_total$")
_PAGE_BROUGHT_FORWARD_RE = re.compile(r"^page_(\d+)_brought_forward$")
_PAGE_CARRIED_FORWARD_RE = re.compile(r"^page_(\d+)_carried_forward$")


def _derive_occluded_field_value(
    key: str,
    *,
    visible_ref: Mapping[str, Any],
    all_ref_keys: frozenset[str],
    occluded_keys: frozenset[str],
) -> Decimal | None:
    """Derive an occluded numeric field deterministically from visible fields if possible.

    Supports:
    - ``line_<i>_total`` = ``line_<i>_qty * line_<i>_unit_price``
    - ``page_<p>_brought_forward`` == ``page_<p-1>_carried_forward``
    - ``page_<p>_carried_forward`` == ``page_<p+1>_brought_forward``
    - ``grand_total`` == ``subtotal + tax`` (total tax or CGST+SGST+IGST components)
    - ``subtotal`` / ``taxable_subtotal`` == sum of all visible ``line_<i>_total`` or ``grand_total - tax``
    - ``tax_amount`` / ``total_tax`` / ``gst_total`` == ``cgst + sgst + igst`` or ``grand_total - subtotal`` (non-RCM)
    - ``cgst_*`` / ``sgst_*`` / ``igst_*`` from total tax minus visible siblings (or 50/50 intra-state split)
    - Bank balances: ``closing_balance`` / ``opening_balance`` / ``total_credits`` / ``total_debits``
    - Clinical lab deltas: ``analyte_ibil`` (TBIL - DBIL), ``analyte_glob`` (TPROT - ALB), ``analyte_nhdl`` (TCHOL - HDL)
    """
    m_line = _LINE_TOTAL_KEY_RE.fullmatch(key)
    if m_line:
        idx = m_line.group(1)
        qty_raw = visible_ref.get(f"line_{idx}_qty")
        price_raw = visible_ref.get(f"line_{idx}_unit_price")
        if qty_raw is not None and price_raw is not None:
            qty_dec = _parse_decimal(qty_raw, allow_currency=True)
            price_dec = _parse_decimal(price_raw, allow_currency=True)
            if qty_dec is not None and price_dec is not None:
                return qty_dec * price_dec
        return None

    m_bf = _PAGE_BROUGHT_FORWARD_RE.fullmatch(key)
    if m_bf:
        page_idx = int(m_bf.group(1))
        if page_idx >= 1:
            prev_cf = visible_ref.get(f"page_{page_idx - 1}_carried_forward")
            if prev_cf is not None:
                return _parse_decimal(prev_cf, allow_currency=True)
        return None

    m_cf = _PAGE_CARRIED_FORWARD_RE.fullmatch(key)
    if m_cf:
        page_idx = int(m_cf.group(1))
        next_bf = visible_ref.get(f"page_{page_idx + 1}_brought_forward")
        if next_bf is not None:
            return _parse_decimal(next_bf, allow_currency=True)
        return None

    def _vis_dec(*names: str) -> Decimal | None:
        for nm in names:
            if nm in visible_ref:
                dec = _parse_decimal(visible_ref[nm], allow_currency=True)
                if dec is not None:
                    return dec
        return None

    def _is_rcm_visible() -> bool:
        rcm_raw = visible_ref.get("reverse_charge")
        if isinstance(rcm_raw, bool):
            return rcm_raw
        return str(rcm_raw or "").strip().lower() in ("yes", "y", "true", "1", "rcm", "applicable")

    def _visible_tax_components_sum() -> Decimal | None:
        for comp_group in (
            ("cgst_total", "sgst_total", "igst_total"),
            ("cgst_amount", "sgst_amount", "igst_amount"),
        ):
            present = [k for k in comp_group if k in all_ref_keys]
            if not present:
                continue
            if any(k in occluded_keys for k in present):
                continue
            vals = [_parse_decimal(visible_ref.get(k), allow_currency=True) for k in present]
            if all(v is not None for v in vals):
                return sum((v for v in vals if v is not None), Decimal("0"))
        return None

    def _visible_tax_sum() -> Decimal | None:
        single = _vis_dec("tax_amount", "total_tax", "gst_total")
        if single is not None:
            return single
        return _visible_tax_components_sum()

    def _known_total_tax() -> Decimal | None:
        single = _vis_dec("tax_amount", "total_tax", "gst_total")
        if single is not None:
            return single
        if not _is_rcm_visible():
            gt_dec = _vis_dec("grand_total")
            sub_dec = _vis_dec("subtotal", "taxable_subtotal", "sub_total")
            if gt_dec is not None and sub_dec is not None and gt_dec >= sub_dec:
                return gt_dec - sub_dec
        return None

    if key == "grand_total":
        sub_dec = _vis_dec("subtotal", "taxable_subtotal", "sub_total")
        tax_dec = _visible_tax_sum()
        if sub_dec is not None and tax_dec is not None:
            return sub_dec if _is_rcm_visible() else (sub_dec + tax_dec)
        return None

    if key in ("subtotal", "taxable_subtotal", "sub_total"):
        line_keys = [k for k in all_ref_keys if _LINE_TOTAL_KEY_RE.fullmatch(k)]
        if line_keys and all(k not in occluded_keys for k in line_keys):
            line_vals = [_parse_decimal(visible_ref.get(k), allow_currency=True) for k in line_keys]
            if all(v is not None for v in line_vals):
                return sum((v for v in line_vals if v is not None), Decimal("0"))
        gt_dec = _vis_dec("grand_total")
        if gt_dec is not None:
            if _is_rcm_visible():
                return gt_dec
            tax_dec = _visible_tax_sum()
            if tax_dec is not None:
                return gt_dec - tax_dec
        return None

    if key in ("tax_amount", "total_tax", "gst_total"):
        comp_sum = _visible_tax_components_sum()
        if comp_sum is not None:
            return comp_sum
        if not _is_rcm_visible():
            gt_dec = _vis_dec("grand_total")
            sub_dec = _vis_dec("subtotal", "taxable_subtotal", "sub_total")
            if gt_dec is not None and sub_dec is not None and gt_dec >= sub_dec:
                return gt_dec - sub_dec
        return None

    for cg_k, sg_k, ig_k in (
        ("cgst_total", "sgst_total", "igst_total"),
        ("cgst_amount", "sgst_amount", "igst_amount"),
    ):
        if key in (cg_k, sg_k, ig_k):
            present = [k for k in (cg_k, sg_k, ig_k) if k in all_ref_keys]
            other_present = [k for k in present if k != key]
            tot_tax = _known_total_tax()
            if tot_tax is not None and all(k not in occluded_keys for k in other_present):
                other_vals = [_parse_decimal(visible_ref.get(k), allow_currency=True) for k in other_present]
                if all(v is not None for v in other_vals):
                    rem = tot_tax - sum((v for v in other_vals if v is not None), Decimal("0"))
                    if rem >= Decimal("0"):
                        return rem
            if key == cg_k and sg_k in visible_ref:
                sg_dec = _vis_dec(sg_k)
                ig_dec = _vis_dec(ig_k)
                if sg_dec is not None and sg_dec > Decimal("0") and (ig_dec is None or ig_dec == Decimal("0")):
                    return sg_dec
            if key == sg_k and cg_k in visible_ref:
                cg_dec = _vis_dec(cg_k)
                ig_dec = _vis_dec(ig_k)
                if cg_dec is not None and cg_dec > Decimal("0") and (ig_dec is None or ig_dec == Decimal("0")):
                    return cg_dec
            if key in (cg_k, sg_k) and tot_tax is not None and tot_tax > Decimal("0"):
                ig_absent_or_zero = (ig_k not in all_ref_keys) or (
                    ig_k in visible_ref and _vis_dec(ig_k) == Decimal("0")
                )
                if ig_absent_or_zero and cg_k in occluded_keys and sg_k in occluded_keys:
                    return tot_tax / Decimal("2")
            return None

    # Bank statement balance reconciliation
    if key in ("closing_balance", "opening_balance", "total_credits", "total_debits"):
        op_b = _vis_dec("opening_balance")
        cl_b = _vis_dec("closing_balance")
        cr_t = _vis_dec("total_credits")
        dr_t = _vis_dec("total_debits")
        if key == "closing_balance" and op_b is not None and cr_t is not None and dr_t is not None:
            return op_b + cr_t - dr_t
        if key == "opening_balance" and cl_b is not None and cr_t is not None and dr_t is not None:
            return cl_b - cr_t + dr_t
        if key == "total_credits" and cl_b is not None and op_b is not None and dr_t is not None:
            val = cl_b - op_b + dr_t
            return val if val >= Decimal("0") else None
        if key == "total_debits" and op_b is not None and cr_t is not None and cl_b is not None:
            val = op_b + cr_t - cl_b
            return val if val >= Decimal("0") else None
        return None

    # Clinical pathology derived analyte deltas (IBIL = TBIL - DBIL, GLOB = TPROT - ALB, NHDL = TCHOL - HDL)
    for whole_k, part_a, part_b in (
        ("analyte_tbil", "analyte_dbil", "analyte_ibil"),
        ("analyte_tprot", "analyte_alb", "analyte_glob"),
        ("analyte_tchol", "analyte_hdl", "analyte_nhdl"),
    ):
        if key == part_b:
            w_v, a_v = _vis_dec(whole_k), _vis_dec(part_a)
            if w_v is not None and a_v is not None and w_v >= a_v:
                return w_v - a_v
            return None
        if key == part_a:
            w_v, b_v = _vis_dec(whole_k), _vis_dec(part_b)
            if w_v is not None and b_v is not None and w_v >= b_v:
                return w_v - b_v
            return None
        if key == whole_k:
            a_v, b_v = _vis_dec(part_a), _vis_dec(part_b)
            if a_v is not None and b_v is not None:
                return a_v + b_v
            return None

    return None


def document_fields_with_damage_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Damage-aware structured document field extraction verifier (``document_fields_with_damage.v1``).

    Behaves identically to ``document_fields.v1`` for every readable (non-null) reference field,
    while explicitly grading occluded/torn/redacted fields whose ground-truth value is ``None``:
    predictions match when they report ``null`` (or a standard unreadable/redacted sentinel) and
    fail if the model hallucinates a value for destroyed text.
    """
    meta = record.metadata or {}
    raw_ref = record.reference
    if raw_ref is None:
        return _verifier_error()
    if isinstance(raw_ref, str):
        try:
            raw_ref = _strict_json_loads(raw_ref)
        except (ValueError, TypeError):
            return _verifier_error()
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
            if norm_type not in _SUPPORTED_FIELD_TYPES:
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

    occluded_meta = set(str(k) for k in (_cfg_get(kwargs, meta, "occluded_fields") or ()))
    ref_items = [(str(k), v) for k, v in raw_ref.items()]
    ref_key_set = {k for k, _ in ref_items}
    if critical_fields and any(k not in ref_key_set for k in critical_fields):
        return _verifier_error()
    resolved_types: dict[str, str] = {}
    occluded_keys: set[str] = set()
    for key, ref_val in ref_items:
        if ref_val is None or key in occluded_meta:
            occluded_keys.add(key)
            continue
        ftype = field_types.get(key) or _infer_field_type(ref_val)
        resolved_types[key] = ftype
        _, ref_ok = _compare_document_field(
            None,
            ref_val,
            field_type=ftype,
            case_sensitive=case_sensitive,
            date_order=date_order,
            abs_tol=abs_tol_dec,
            rel_tol=rel_tol_dec,
        )
        if not ref_ok:
            return _verifier_error()

    total_fields = len(ref_items)
    pred_obj, parse_err = _parse_json_object(str(record.answer or ""))
    if pred_obj is None:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(document_fields_with_damage_verifier),
            threshold=pass_threshold,
            provenance={
                "details": {
                    "parsed_ok": False,
                    "reason": parse_err or "invalid_json",
                    "matched_fields": 0,
                    "total_fields": total_fields,
                    "field_matches": {key: False for key, _ in ref_items},
                    "occluded_fields": sorted(occluded_keys),
                }
            },
        )

    visible_ref_map: dict[str, Any] = {
        key: ref_val
        for key, ref_val in ref_items
        if key not in occluded_keys and ref_val is not None
    }
    all_ref_keys_frozen = frozenset(ref_key_set)
    occluded_keys_frozen = frozenset(occluded_keys)
    derivation_abs_tol = abs_tol_dec if abs_tol_dec is not None else Decimal("0.02")

    field_matches: dict[str, bool] = {}
    hallucinated_occluded: list[str] = []
    derived_occluded: list[str] = []
    matched_fields = 0
    for key, ref_val in ref_items:
        if key in occluded_keys:
            if key not in pred_obj or _is_unreadable_prediction(pred_obj[key]):
                field_matches[key] = True
                matched_fields += 1
            else:
                derived_val = _derive_occluded_field_value(
                    key,
                    visible_ref=visible_ref_map,
                    all_ref_keys=all_ref_keys_frozen,
                    occluded_keys=occluded_keys_frozen,
                )
                derived_ok = False
                if derived_val is not None:
                    # If the reference still carries a non-null true value, ensure our
                    # derivation agrees with it (prevents false credit when a discount/override exists).
                    ref_consistent = True
                    if ref_val is not None:
                        ref_consistent, _ = _compare_document_field(
                            derived_val,
                            ref_val,
                            field_type=field_types.get(key) or "currency",
                            case_sensitive=case_sensitive,
                            date_order=date_order,
                            abs_tol=derivation_abs_tol,
                            rel_tol=rel_tol_dec,
                        )
                    if ref_consistent:
                        derived_ok, _ = _compare_document_field(
                            pred_obj[key],
                            derived_val,
                            field_type=field_types.get(key) or "currency",
                            case_sensitive=case_sensitive,
                            date_order=date_order,
                            abs_tol=derivation_abs_tol,
                            rel_tol=rel_tol_dec,
                        )
                if derived_ok:
                    field_matches[key] = True
                    matched_fields += 1
                    derived_occluded.append(key)
                else:
                    field_matches[key] = False
                    hallucinated_occluded.append(key)
            continue
        if key not in pred_obj:
            field_matches[key] = False
            continue
        matched, _ = _compare_document_field(
            pred_obj[key],
            ref_val,
            field_type=resolved_types[key],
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
    raw_occ_fracs = _cfg_get(kwargs, meta, "occlusion_fractions")
    occ_fracs_map = raw_occ_fracs if isinstance(raw_occ_fracs, Mapping) else {}
    gating_hallucinated_occluded: list[str] = []
    for hk in hallucinated_occluded:
        raw_f = occ_fracs_map.get(hk, 1.0)
        try:
            occ_f = float(raw_f)
        except (TypeError, ValueError):
            occ_f = 1.0
        if occ_f >= 0.50:
            gating_hallucinated_occluded.append(hk)
    passed = bool(score_ok and not failed_critical and not gating_hallucinated_occluded)
    details_dmg: dict[str, Any] = {
        "parsed_ok": True,
        "matched_fields": matched_fields,
        "total_fields": total_fields,
        "field_matches": field_matches,
        "occluded_fields": sorted(occluded_keys),
        "hallucinated_occluded_fields": sorted(hallucinated_occluded),
    }
    if derived_occluded:
        details_dmg["derived_occluded_fields"] = sorted(derived_occluded)
    if critical_fields:
        details_dmg["critical_fields"] = list(critical_fields)
        details_dmg["failed_critical_fields"] = failed_critical
    return scored_decision(
        passed=passed,
        score=score,
        verifier=verifier_id_of(document_fields_with_damage_verifier),
        threshold=pass_threshold,
        provenance={"details": details_dmg},
    )


document_fields_with_damage_verifier.verifier_id = "document_fields_with_damage.v1"  # type: ignore[attr-defined]


def _parse_numeric_token(
    text: str,
    *,
    expected_unit: str | None = None,
) -> tuple[float | None, bool, str | None]:
    """Parse one standalone numeric token with optional currency, unit, or ``%``.

    Returns ``(value, is_percent, fail_reason)``.
    """
    s = " ".join(unicodedata.normalize("NFC", text).replace("\u2212", "-").split())
    if not s:
        return None, False, "empty_answer"

    if _NON_FINITE_WORD_RE.fullmatch(s):
        return None, False, "non_finite"

    # Strip a single trailing sentence period (e.g. "42.5." or "42.5%.").
    if s.endswith(".") and not s.endswith(".."):
        stem = s[:-1]
        if stem and (
            stem[-1] == "%"
            or stem[-1].isalpha()
            or "." in stem
            or stem[-1].isdigit()
        ):
            s = stem.strip()

    is_percent = False
    pct_match = _PERCENT_SUFFIX_RE.search(s)
    if pct_match:
        is_percent = True
        s = s[: pct_match.start()].strip()

    if expected_unit:
        unit_clean = expected_unit.strip()
        if unit_clean and unit_clean.lower() not in _PERCENT_UNITS:
            unit_re = re.compile(
                rf"(?:\s+|(?<=[0-9)])){re.escape(unit_clean)}$",
                re.IGNORECASE,
            )
            s = unit_re.sub("", s, count=1).strip()

    if not s:
        return None, False, "invalid_number"
    if _NON_FINITE_WORD_RE.fullmatch(s):
        return None, False, "non_finite"

    dec = _parse_decimal(s, allow_currency=True)
    if dec is None:
        return None, False, "invalid_number"

    try:
        val_f = float(dec)
    except OverflowError:
        return None, False, "non_finite"
    if not math.isfinite(val_f):
        return None, False, "non_finite"
    return val_f, is_percent, None


def _parse_scalar_numeric_text(
    text: str,
    *,
    expected_unit: str | None = None,
) -> tuple[float | None, bool, str | None]:
    """Parse a non-JSON text string containing a numeric answer, failing closed on ambiguity."""
    s = unicodedata.normalize("NFC", text).strip()
    if not s:
        return None, False, "empty_answer"

    if len(s) >= 2 and s[0] == "`" and s[-1] == "`" and "`" not in s[1:-1]:
        s = s[1:-1].strip()

    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if len(lines) > 1:
        labeled = [ln for ln in lines if _ANSWER_PREFIX_RE.match(ln)]
        if len(labeled) == 1:
            s = labeled[0]
        elif len(labeled) > 1:
            return None, False, "ambiguous_answer"
        else:
            first_val, first_pct, _ = _parse_numeric_token(lines[0], expected_unit=expected_unit)
            if first_val is not None:
                return first_val, first_pct, None
            return None, False, "ambiguous_answer"

    s = " ".join(_ANSWER_PREFIX_RE.sub("", s, count=1).split())
    if not s:
        return None, False, "empty_answer"

    val, is_pct, err = _parse_numeric_token(s, expected_unit=expected_unit)
    if val is not None or err == "non_finite":
        return val, is_pct, err

    # Allow clearly delimited trailing prose (e.g. "42.5 (rounded)", "42.5 — total", "42.5; net").
    # Single linear search on whitespace-collapsed text avoids backtracking ReDoS.
    delim_match = _TRAILING_PROSE_DELIM_RE.search(s)
    if delim_match and delim_match.start() > 0:
        lead = s[: delim_match.start()].strip()
        val, is_pct, err = _parse_numeric_token(lead, expected_unit=expected_unit)
        if val is not None or err == "non_finite":
            return val, is_pct, err

    return None, False, "invalid_number"


def _extract_numeric_answer(
    raw_answer: Any,
    *,
    expected_unit: str | None = None,
) -> tuple[float | None, bool, str | None]:
    """Extract a finite float from ``record.answer`` (JSON object or formatted scalar text)."""
    if isinstance(raw_answer, bool) or raw_answer is None:
        return None, False, "invalid_number"
    if isinstance(raw_answer, (int, float, Decimal)):
        try:
            val_f = float(raw_answer)
        except OverflowError:
            return None, False, "non_finite"
        if not math.isfinite(val_f):
            return None, False, "non_finite"
        return val_f, False, None

    text = unicodedata.normalize("NFC", str(raw_answer)).strip()
    if not text:
        return None, False, "empty_answer"

    # Check raw JSON object or fenced JSON block first.
    fenced = _FENCED_BLOCK_RE.findall(text) if "```" in text else []
    is_json_candidate = text.startswith("{") or any(
        body.strip().startswith("{") for _, body in fenced
    )
    if is_json_candidate:
        obj, err = _parse_json_object(text)
        if obj is None:
            return None, False, err or "invalid_json"
        inner: Any = None
        found_key = False
        for num_key in ("answer", "value", "choice", "option", "selected"):
            if num_key in obj:
                inner = obj[num_key]
                found_key = True
                break
        if not found_key:
            return None, False, "missing_answer_key"
        if isinstance(inner, bool) or inner is None or isinstance(inner, (list, dict)):
            return None, False, "invalid_number"
        if isinstance(inner, (int, float)):
            val_f = float(inner)
            if not math.isfinite(val_f):
                return None, False, "non_finite"
            return val_f, False, None
        return _parse_scalar_numeric_text(str(inner), expected_unit=expected_unit)

    return _parse_scalar_numeric_text(text, expected_unit=expected_unit)


def _error_magnitude_bucket(abs_err: float, rel_err: float, *, passed: bool) -> str:
    if abs_err == 0.0:
        return "exact"
    if passed:
        return "within_tolerance"
    if rel_err <= 0.05:
        return "small"
    if rel_err <= 0.25:
        return "moderate"
    if rel_err <= 1.0:
        return "large"
    return "very_large"


def numeric_answer_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Tolerance-based numeric answer verifier (``numeric_answer.v1``).

    Extracts a finite numeric value from ``record.answer`` (raw numbers, JSON ``{"answer": ...}``,
    percentages, currencies, scientific notation, or clearly delimited trailing prose) and
    compares against ``record.reference`` using ``abs_tol`` (default ``1e-6``) and ``rel_tol``
    (default ``0.01``). Fails closed on ambiguous, non-numeric, or non-finite answers and
    NEVER leaks ``record.reference`` in public decision details.
    """
    meta = record.metadata or {}

    abs_tol = _parse_non_negative_float(
        _cfg_get(kwargs, meta, "abs_tol", DEFAULT_NUMERIC_ABS_TOL)
    )
    rel_tol = _parse_non_negative_float(
        _cfg_get(kwargs, meta, "rel_tol", DEFAULT_NUMERIC_REL_TOL)
    )
    if abs_tol is None or rel_tol is None:
        return _verifier_error()

    raw_unit = _cfg_get(kwargs, meta, "unit")
    if raw_unit is not None and not isinstance(raw_unit, str):
        return _verifier_error()
    expected_unit = raw_unit.strip() if isinstance(raw_unit, str) and raw_unit.strip() else None

    raw_pct_mode = _cfg_get(kwargs, meta, "percent_mode", "auto")
    if not isinstance(raw_pct_mode, str):
        return _verifier_error()
    percent_mode = raw_pct_mode.strip().lower()
    if percent_mode not in _PERCENT_MODES:
        return _verifier_error()

    graded = bool(_cfg_get(kwargs, meta, "graded", False))

    # Parse and validate reference (fail with ERRORED if missing/non-finite/unparseable).
    raw_ref = record.reference
    if isinstance(raw_ref, bool) or raw_ref is None:
        return _verifier_error()
    if isinstance(raw_ref, (int, float, Decimal)):
        try:
            ref_val = float(raw_ref)
        except OverflowError:
            return _verifier_error()
        if not math.isfinite(ref_val):
            return _verifier_error()
        ref_is_pct = False
    elif isinstance(raw_ref, str):
        parsed_ref, ref_is_pct, _ = _parse_numeric_token(raw_ref, expected_unit=expected_unit)
        if parsed_ref is None:
            return _verifier_error()
        ref_val = parsed_ref
    else:
        return _verifier_error()

    pred_val, pred_is_pct, fail_reason = _extract_numeric_answer(
        record.answer,
        expected_unit=expected_unit,
    )
    if pred_val is None:
        return scored_decision(
            passed=False,
            score=0.0,
            verifier=verifier_id_of(numeric_answer_verifier),
            provenance={
                "details": {
                    "parsed_ok": False,
                    "within_tolerance": False,
                    "error_magnitude": "unparseable",
                    "reason": fail_reason or "invalid_number",
                }
            },
        )

    # Normalize percent scale consistently.
    if percent_mode in ("fraction", "ratio"):
        if pred_is_pct:
            pred_val /= 100.0
        if ref_is_pct:
            ref_val /= 100.0
    elif percent_mode in ("points", "percent"):
        pass
    else:
        # "auto": if task unit is "%", compare in percentage points;
        # otherwise if exactly one side carries "%", convert that side to fraction.
        unit_is_pct = bool(expected_unit and expected_unit.lower() in _PERCENT_UNITS)
        if not unit_is_pct and (pred_is_pct != ref_is_pct):
            if pred_is_pct:
                pred_val /= 100.0
            else:
                ref_val /= 100.0

    abs_err = abs(pred_val - ref_val)
    tol = max(abs_tol, rel_tol * abs(ref_val))
    passed = abs_err <= tol

    if abs_err == 0.0:
        rel_err = 0.0
    elif ref_val != 0.0:
        rel_err = abs_err / abs(ref_val)
    else:
        rel_err = abs_err

    if passed:
        score = 1.0
    elif graded:
        score = min(0.999999, max(0.0, 1.0 - min(1.0, rel_err)))
    else:
        score = 0.0

    bucket = _error_magnitude_bucket(abs_err, rel_err, passed=passed)
    return scored_decision(
        passed=passed,
        score=score,
        verifier=verifier_id_of(numeric_answer_verifier),
        provenance={
            "details": {
                "parsed_ok": True,
                "within_tolerance": passed,
                "error_magnitude": bucket,
            }
        },
    )


numeric_answer_verifier.verifier_id = "numeric_answer.v1"  # type: ignore[attr-defined]


def synthetic_dispatch_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Per-task dispatch verifier for mixed-verifier synthetic corpora (``synthetic_dispatch.v1``).

    Reads ``record.metadata["verifier_id"]``, refuses recursive or unknown verifier IDs with a
    static ``Status.ERRORED`` decision (never leaking ``record.reference``), and delegates to
    the registered verifier callable.
    """
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    raw_target = meta.get("verifier_id")
    if not isinstance(raw_target, str) or not raw_target.strip():
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="missing per-task verifier_id for synthetic dispatch",
        )
    target_id = raw_target.strip()
    if target_id == "synthetic_dispatch.v1":
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="recursive synthetic_dispatch.v1 verifier is not allowed",
        )
    try:
        target_verifier = resolve_verifier(target_id)
    except KeyError:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="unknown per-task verifier_id for synthetic dispatch",
        )
    if target_verifier is synthetic_dispatch_verifier:
        return Decision(
            status=Status.ERRORED,
            failure_code="verifier_failed",
            failure_detail="recursive synthetic_dispatch.v1 verifier is not allowed",
        )
    if kwargs:
        return target_verifier(record, **kwargs)
    return target_verifier(record)


synthetic_dispatch_verifier.verifier_id = "synthetic_dispatch.v1"  # type: ignore[attr-defined]


def _infer_task_kind(verifier_id: str) -> Literal["text", "choice", "label", "boxes", "latlon", "fields", "number"]:
    if verifier_id in ("document_fields.v1", "document_fields_with_damage.v1"):
        return "fields"
    if verifier_id in ("layout_detection.v1", "layout_detection_f1.v1"):
        return "boxes"
    if verifier_id == "numeric_answer.v1":
        return "number"
    if verifier_id == "mcq_vqa.v1":
        return "choice"
    if verifier_id == "street_geolocation_haversine.v1":
        return "latlon"
    return "text"


def _parse_multi_task_answers(raw_answers: Mapping[str, Any] | Sequence[Any] | str) -> Any:
    if isinstance(raw_answers, Mapping):
        if "answers" in raw_answers and isinstance(raw_answers["answers"], (Mapping, list, tuple)):
            return raw_answers["answers"]
        if "tasks" in raw_answers and isinstance(raw_answers["tasks"], (Mapping, list, tuple)):
            return raw_answers["tasks"]
        return raw_answers
    if isinstance(raw_answers, Sequence) and not isinstance(raw_answers, (str, bytes)):
        return list(raw_answers)
    text = str(raw_answers or "").strip()
    if not text:
        return {}
    obj, _ = _parse_json_object(text)
    if obj is not None:
        if "answers" in obj and isinstance(obj["answers"], (Mapping, list)):
            return obj["answers"]
        if "tasks" in obj and isinstance(obj["tasks"], (Mapping, list)):
            return obj["tasks"]
        return obj
    # Also accept a JSON array (raw or fenced) for positional multi-task answers.
    candidates: list[str] = []
    if "```" in text:
        for _lang, body in _FENCED_BLOCK_RE.findall(text):
            stripped = body.strip()
            if stripped.startswith("["):
                candidates.append(stripped)
    if text.startswith("["):
        candidates.append(text)
    for cand in candidates:
        try:
            parsed = _strict_json_loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(parsed, list):
            return parsed
    return text


def _extract_answer_for_task(
    parsed_answers: Any,
    task: Mapping[str, Any],
    idx: int,
    total_tasks: int,
) -> str:
    val: Any = None
    if isinstance(parsed_answers, Mapping):
        candidate_keys = [
            task.get("task_id"),
            task.get("task_kind"),
            task.get("qa_type"),
            task.get("family"),
            f"q{idx}",
            f"task_{idx}",
            str(idx),
        ]
        found = False
        for k in candidate_keys:
            if isinstance(k, str) and k and k in parsed_answers:
                val = parsed_answers[k]
                found = True
                break
        if not found and total_tasks == 1:
            val = parsed_answers
    elif isinstance(parsed_answers, Sequence) and not isinstance(parsed_answers, (str, bytes)):
        if idx < len(parsed_answers):
            val = parsed_answers[idx]
    elif total_tasks == 1:
        val = parsed_answers

    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False, sort_keys=True)
    return str(val)


def grade_multi_task(
    tasks: Sequence[Mapping[str, Any]],
    answers: Mapping[str, Any] | Sequence[Any] | str,
    *,
    language: str | None = None,
    script: str | None = None,
    image_size: tuple[int, int] | None = None,
    base_metadata: Mapping[str, Any] | None = None,
    pass_threshold: float | None = None,
) -> Decision:
    """Grade ALL sub-tasks of a multi-task UI/VQA scenario (never silently dropping tasks 1..N).

    Each task dict specifies ``verifier_id``, ``expected`` (or ``reference``), optional
    ``abs_tol`` / ``rel_tol`` / ``unit`` / ``field_types`` / ``metadata``, and ``required``
    (default ``True``). Returns a graded :class:`Decision` whose ``score`` is the mean score
    across all tasks and ``passed`` requires every ``required`` task to pass (plus
    ``score >= pass_threshold`` when specified). Reference values are NEVER leaked.
    """
    if not isinstance(tasks, Sequence) or isinstance(tasks, (str, bytes)) or len(tasks) == 0:
        return _verifier_error()

    if pass_threshold is not None:
        if isinstance(pass_threshold, bool) or not math.isfinite(float(pass_threshold)) or not (0.0 < float(pass_threshold) <= 1.0):
            return _verifier_error()
        eff_threshold: float | None = float(pass_threshold)
    else:
        eff_threshold = None

    parsed_answers = _parse_multi_task_answers(answers)
    shared_meta = dict(base_metadata) if isinstance(base_metadata, Mapping) else {}
    shared_meta.pop("tasks", None)
    # P1-3 / R2-P2-3: Never leak parent `pass_threshold`, `critical_fields`, or
    # `occluded_fields` into individual sub-tasks.
    _non_inherited_subtask_keys = frozenset(
        {"pass_threshold", "critical_fields", "occluded_fields"}
    )
    for _strip_key in _non_inherited_subtask_keys:
        shared_meta.pop(_strip_key, None)
    if isinstance(shared_meta.get("verifier_config"), Mapping):
        shared_meta["verifier_config"] = {
            k: v
            for k, v in shared_meta["verifier_config"].items()
            if k not in _non_inherited_subtask_keys
        }

    task_summaries: list[dict[str, Any]] = []
    scores: list[float] = []
    all_required_passed = True
    has_required_task = False

    for idx, task in enumerate(tasks):
        if not isinstance(task, Mapping):
            return _verifier_error()
        t_verifier_id = str(task.get("verifier_id") or "").strip()
        if not t_verifier_id or t_verifier_id in ("multimodal_composite.v1", "synthetic_dispatch.v1"):
            return _verifier_error()
        try:
            t_verifier = resolve_verifier(t_verifier_id)
        except KeyError:
            return _verifier_error()

        t_ref = task["expected"] if "expected" in task else task.get("reference")
        t_required = bool(task.get("required", True))
        if t_required:
            has_required_task = True
        t_id = str(task.get("task_id") or task.get("task_kind") or task.get("qa_type") or f"task_{idx}")

        t_meta: dict[str, Any] = dict(shared_meta)
        raw_t_meta = task.get("metadata")
        if isinstance(raw_t_meta, Mapping):
            t_meta.update(raw_t_meta)
        for cfg_key in (
            "abs_tol",
            "rel_tol",
            "unit",
            "field_types",
            "pass_threshold",
            "critical_fields",
            "occluded_fields",
            "verifier_config",
            "max_wer",
            "max_cer",
            "graded",
        ):
            if cfg_key in task and task[cfg_key] is not None:
                t_meta[cfg_key] = task[cfg_key]

        raw_kind = task.get("kind")
        t_kind = (
            raw_kind
            if raw_kind in ("text", "choice", "label", "boxes", "latlon", "fields", "number")
            else _infer_task_kind(t_verifier_id)
        )
        t_answer = _extract_answer_for_task(parsed_answers, task, idx, len(tasks))

        t_rec = PredictionRecord(
            task=t_id,
            family=str(task.get("family") or task.get("qa_type") or task.get("task_kind") or "multimodal"),
            language=language,
            script=script,
            answer=t_answer,
            kind=t_kind,  # type: ignore[arg-type]
            reference=t_ref,
            image_size=image_size,
            metadata=t_meta,
        )
        t_dec = t_verifier(t_rec)
        if not t_dec.graded or t_dec.status is Status.ERRORED:
            return _verifier_error()

        t_passed = t_dec.status is Status.PASSED
        t_score = (
            max(0.0, min(1.0, float(t_dec.score)))
            if t_dec.score is not None
            else (1.0 if t_passed else 0.0)
        )
        scores.append(t_score)
        if t_required and not t_passed:
            all_required_passed = False
        task_summaries.append(
            {
                "task_id": t_id,
                "verifier_id": t_verifier_id,
                "required": t_required,
                "passed": t_passed,
                "score": round(t_score, 6),
            }
        )

    mean_score = sum(scores) / len(scores)
    if eff_threshold is not None:
        passed = bool(all_required_passed and mean_score >= eff_threshold)
    elif not has_required_task:
        # P2-8: An all-optional multi-task with no explicit threshold must not pass at score 0.
        passed = bool(mean_score >= 1.0 - 1e-12)
    else:
        passed = all_required_passed
    return scored_decision(
        passed=passed,
        score=mean_score,
        verifier="multimodal_composite.v1",
        threshold=eff_threshold,
        provenance={
            "details": {
                "task_count": len(task_summaries),
                "passed_tasks": sum(1 for item in task_summaries if item["passed"]),
                "tasks": task_summaries,
            }
        },
    )


def multimodal_composite_verifier(record: PredictionRecord, **kwargs: Any) -> Decision:
    """Composite multi-task verifier (``multimodal_composite.v1``) grading ALL scenario tasks."""
    meta = record.metadata if isinstance(record.metadata, Mapping) else {}
    tasks: Any = None
    if isinstance(record.reference, Mapping) and isinstance(record.reference.get("tasks"), Sequence):
        tasks = record.reference.get("tasks")
    elif isinstance(record.reference, Sequence) and not isinstance(record.reference, (str, bytes)):
        tasks = record.reference
    elif isinstance(meta.get("tasks"), Sequence) and not isinstance(meta.get("tasks"), (str, bytes)):
        tasks = meta.get("tasks")

    if tasks is None:
        return _verifier_error()

    raw_threshold = _cfg_get(kwargs, meta, "pass_threshold")
    return grade_multi_task(
        tasks,
        str(record.answer or ""),
        language=record.language,
        script=record.script,
        image_size=record.image_size,
        base_metadata=meta,
        pass_threshold=raw_threshold,
    )


multimodal_composite_verifier.verifier_id = "multimodal_composite.v1"  # type: ignore[attr-defined]


VERIFIER_REGISTRY: dict[str, Verifier] = {
    "exact_match": exact_match,
    "exact_match.v1": exact_match,
    "street_geolocation_haversine.v1": street_geolocation_verifier,
    "latex_ocr_cer.v1": latex_ocr_verifier,
    "asr_error_rate.v1": asr_verifier,
    "fleurs_asr.v1": asr_verifier,
    "ocr_cer.v1": ocr_cer_verifier,
    "sarvam_ocr.v1": ocr_cer_verifier,
    "mcq_vqa.v1": mcq_vqa_verifier,
    "layout_detection.v1": layout_detection_verifier,
    "layout_detection_f1.v1": layout_detection_verifier,
    "descriptive_vqa.v1": descriptive_vqa_verifier,
    "multilingual_ocr.v1": multilingual_ocr_verifier,
    "document_fields.v1": document_fields_verifier,
    "document_fields_with_damage.v1": document_fields_with_damage_verifier,
    "numeric_answer.v1": numeric_answer_verifier,
    "multimodal_composite.v1": multimodal_composite_verifier,
    "synthetic_dispatch.v1": synthetic_dispatch_verifier,
}

# Register modular Wave 1 verifiers after core helpers & VERIFIER_REGISTRY are defined
# (avoids circular imports since these modules reuse core helpers from this module).
from ._verdict_speech import (  # noqa: E402
    extract_transcript_for_wer,
    normalize_indian_numbers_for_asr,
    spoken_entities_verifier,
)
from ._verdict_sqlfix import sqlfix_result_verifier  # noqa: E402
from ._verdict_vqa import bbox_grounding_verifier, table_qa_verifier  # noqa: E402

VERIFIER_REGISTRY.update(
    {
        "spoken_entities.v1": spoken_entities_verifier,
        "bbox_grounding.v1": bbox_grounding_verifier,
        "table_qa.v1": table_qa_verifier,
        "sqlfix_result.v1": sqlfix_result_verifier,
    }
)


def resolve_verifier(verifier_id: str | None) -> Verifier:
    """Resolve a sealed ``verifier_id`` string into its corpus :data:`Verifier` callable.

    Falls back to :func:`exact_match` only when ``verifier_id`` is ``None`` or empty; raises
    :class:`KeyError` on unknown non-empty IDs so misconfigured bundles fail loud.
    """
    if verifier_id is None:
        return exact_match
    key = str(verifier_id).strip()
    if not key:
        return exact_match
    resolved = VERIFIER_REGISTRY.get(key)
    if resolved is None:
        raise KeyError(
            f"unknown corpus verifier_id {key!r}; supported: {sorted(VERIFIER_REGISTRY)}"
        )
    return resolved


__all__ = [
    "CER_LANGUAGES",
    "DEFAULT_ASR_MAX_CER",
    "DEFAULT_ASR_MAX_WER",
    "DEFAULT_LATLON_PASS_KM",
    "DEFAULT_NUMERIC_ABS_TOL",
    "DEFAULT_NUMERIC_REL_TOL",
    "ERROR_WEIGHT",
    "EXACT_WEIGHT",
    "OVERLONG_MIN_CHARS",
    "OVERLONG_REF_MULTIPLIER",
    "REWARD_UNITS",
    "VERIFIER_REGISTRY",
    "PredictionRecord",
    "RewardUnit",
    "Verifier",
    "_transliterate_devanagari",
    "asr_verifier",
    "bbox_grounding_verifier",
    "descriptive_vqa_verifier",
    "document_fields_verifier",
    "document_fields_with_damage_verifier",
    "error_unit_for",
    "extract_transcript_for_wer",
    "normalize_indian_numbers_for_asr",
    "exact_match",
    "grade_multi_task",
    "haversine_km",
    "is_overlong",
    "latex_ocr_verifier",
    "layout_detection_verifier",
    "make_descriptive_vqa_verifier",
    "mcq_vqa_verifier",
    "multilingual_ocr_verifier",
    "multimodal_composite_verifier",
    "normalize_asr_text",
    "normalize_text",
    "numeric_answer_verifier",
    "ocr_cer_verifier",
    "resolve_verifier",
    "spoken_entities_verifier",
    "sqlfix_result_verifier",
    "street_geolocation_verifier",
    "synthetic_dispatch_verifier",
    "table_qa_verifier",
    "text_error_rate",
    "verifier_id_of",
]
