"""Pure-Python deterministic spoken-form text normalizer for synthetic ASR corpora.

Converts written-form expressions (integers, decimals, ordinals, currencies, percentages,
dates, times, phone/ID digit sequences, and common units) into exact spoken transcripts
without any LGPL/GPL dependencies (no ``num2words``).
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from dataclasses import dataclass

_ONES: tuple[str, ...] = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
)

_TENS: tuple[str, ...] = (
    "",
    "",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
)

_ORDINAL_ONES: dict[int, str] = {
    0: "zeroth",
    1: "first",
    2: "second",
    3: "third",
    4: "fourth",
    5: "fifth",
    6: "sixth",
    7: "seventh",
    8: "eighth",
    9: "ninth",
    10: "tenth",
    11: "eleventh",
    12: "twelfth",
    13: "thirteenth",
    14: "fourteenth",
    15: "fifteenth",
    16: "sixteenth",
    17: "seventeenth",
    18: "eighteenth",
    19: "nineteenth",
}

_ORDINAL_TENS: dict[int, str] = {
    20: "twentieth",
    30: "thirtieth",
    40: "fortieth",
    50: "fiftieth",
    60: "sixtieth",
    70: "seventieth",
    80: "eightieth",
    90: "ninetieth",
}

_DIGIT_WORDS: dict[str, str] = {str(i): _ONES[i] for i in range(10)}

_MONTH_NAMES: dict[int, str] = {
    1: "January",
    2: "February",
    3: "March",
    4: "April",
    5: "May",
    6: "June",
    7: "July",
    8: "August",
    9: "September",
    10: "October",
    11: "November",
    12: "December",
}

_MONTH_ABBREV: dict[str, int] = {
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

# Currency metadata: symbol -> (major_singular, major_plural, minor_singular, minor_plural)
_CURRENCIES: dict[str, tuple[str, str, str, str]] = {
    "$": ("dollar", "dollars", "cent", "cents"),
    "₹": ("rupee", "rupees", "paisa", "paise"),
    "€": ("euro", "euros", "cent", "cents"),
    "£": ("pound", "pounds", "penny", "pence"),
}

# Unit metadata: lower abbreviation -> (singular, plural)
_UNITS: dict[str, tuple[str, str]] = {
    "mg": ("milligram", "milligrams"),
    "mcg": ("microgram", "micrograms"),
    "ml": ("milliliter", "milliliters"),
    "l": ("liter", "liters"),
    "g": ("gram", "grams"),
    "kg": ("kilogram", "kilograms"),
    "km": ("kilometer", "kilometers"),
    "m": ("meter", "meters"),
    "cm": ("centimeter", "centimeters"),
    "mm": ("millimeter", "millimeters"),
    "lb": ("pound", "pounds"),
    "lbs": ("pound", "pounds"),
    "oz": ("ounce", "ounces"),
    "hr": ("hour", "hours"),
    "hrs": ("hour", "hours"),
    "min": ("minute", "minutes"),
    "mins": ("minute", "minutes"),
    "sec": ("second", "seconds"),
    "secs": ("second", "seconds"),
}

_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_SLASH_PAIR_RE = re.compile(r"(?<![/\d])(\d{1,2})/(\d{1,2})(?![/\d])")
_TEXT_DATE_RE = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?,\s*(\d{4})\b",
    re.IGNORECASE,
)
_TIME_12H_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*([AaPp])\.?[Mm]\.?\b")
_TIME_24H_RE = re.compile(r"\b([01]?\d|2[0-3]|24):([0-5]\d)\b")
_CURRENCY_SYM_RE = re.compile(
    r"(?:(?<!\w)(?P<neg_pre>-)(?P<sym_pre>[$₹€£])|(?P<sym_post>[$₹€£])\s*(?P<neg_post>-)?)\s*"
    r"(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<frac>\d{1,2}))?(?!\d)"
)
_CURRENCY_RS_RE = re.compile(
    r"(?:(?<!\w)(?P<neg_pre>-))?\bRs\.?\s*(?P<neg_post>-)?"
    r"(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<frac>\d{1,2}))?(?!\d)"
)
_PERCENT_RE = re.compile(r"(?<!\w)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*%")
_PHONE_RE = re.compile(
    r"(?:(\+\d{1,2})[-\s])?(?:\((\d{3})\)|(\d{3}))[-\s](\d{3})[-\s](\d{4})\b"
)
_ALNUM_ID_RE = re.compile(r"\b([A-Z]{2,5})-([A-Z0-9]{1,4}-)?(\d{3,10})\b")
_CONTEXT_CODE_RE = re.compile(
    r"\b(OTP|PIN|code|account|ending\s+in|ID|number|ref|reference|Rx|prescription|tracking)\s+"
    r"(#?)(\d[\d-]{2,14}\d)\b",
    re.IGNORECASE,
)
_HASH_ID_RE = re.compile(r"#(\d{3,10})\b")
_LEADING_ZERO_CODE_RE = re.compile(r"(?<![,\d.])\b(0\d{2,9})\b(?![,\d])")
_UNIT_RE = re.compile(
    r"\b(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*"
    r"(mg|mcg|ml|kg|km|cm|mm|lbs|lb|oz|hrs|hr|mins|min|secs|sec|g|l|m)\b",
    re.IGNORECASE,
)
_ORDINAL_RE = re.compile(r"\b(\d+)(st|nd|rd|th)\b", re.IGNORECASE)
_DECIMAL_RE = re.compile(r"(?<![A-Za-z0-9.])(\d{1,3}(?:,\d{3})+|\d+)\.(\d+)(?!\.\d)")
_INTEGER_RE = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d+)\b")
_WHITESPACE_RE = re.compile(r"\s+")

_LATIN_DIGRAPHS: tuple[str, ...] = (
    "tion",
    "sion",
    "igh",
    "tch",
    "dge",
    "th",
    "sh",
    "ch",
    "ph",
    "ng",
    "ck",
    "qu",
    "wh",
    "ee",
    "oo",
    "ea",
    "ou",
    "ow",
    "ai",
    "ay",
    "oi",
    "oy",
    "au",
    "aw",
    "ie",
    "ei",
)


@dataclass(frozen=True)
class NormalizedUtterance:
    """Deterministic pairing of written-form input, spoken-form transcript, and phoneme count."""

    written_form: str
    spoken_form: str
    phoneme_estimate: int


def _under_thousand(n: int) -> str:
    parts: list[str] = []
    hundreds, rem = divmod(n, 100)
    if hundreds:
        parts.append(f"{_ONES[hundreds]} hundred")
    if rem:
        if rem < 20:
            parts.append(_ONES[rem])
        else:
            tens, ones = divmod(rem, 10)
            if ones:
                parts.append(f"{_TENS[tens]} {_ONES[ones]}")
            else:
                parts.append(_TENS[tens])
    return " ".join(parts)


_SCALE_NAMES: tuple[tuple[int, str], ...] = (
    (10**18, "quintillion"),
    (10**15, "quadrillion"),
    (10**12, "trillion"),
    (10**9, "billion"),
    (10**6, "million"),
    (10**3, "thousand"),
)


def integer_to_words(n: int) -> str:
    """Convert an integer up to quintillions into spoken English words."""
    if isinstance(n, bool) or not isinstance(n, int):
        raise TypeError(f"integer_to_words expects an int, got {type(n).__name__}")
    if n < 0:
        return f"minus {integer_to_words(-n)}"
    if n == 0:
        return "zero"
    if n >= 10**21:
        return digits_to_words(str(n))

    parts: list[str] = []
    rem = n
    for scale_val, scale_name in _SCALE_NAMES:
        if rem >= scale_val:
            chunk, rem = divmod(rem, scale_val)
            parts.append(f"{_under_thousand(chunk)} {scale_name}")
    if rem:
        parts.append(_under_thousand(rem))
    return " ".join(parts)


def digits_to_words(seq: str) -> str:
    """Spell every ASCII digit in ``seq`` individually (e.g. ``'042'`` -> ``'zero four two'``)."""
    words: list[str] = []
    for ch in seq:
        if ch in _DIGIT_WORDS:
            words.append(_DIGIT_WORDS[ch])
        elif ch.isalpha():
            words.append(ch.upper())
    return " ".join(words)


def decimal_to_words(int_part: str, frac_part: str) -> str:
    """Convert decimal parts (e.g. ``'3'``, ``'14'``) to ``'three point one four'``."""
    whole = int(int_part.replace(",", ""))
    frac_words = " ".join(_DIGIT_WORDS[d] for d in frac_part if d in _DIGIT_WORDS)
    if not frac_words:
        return integer_to_words(whole)
    return f"{integer_to_words(whole)} point {frac_words}"


def ordinal_to_words(n: int) -> str:
    """Convert a non-negative integer to its spoken English ordinal (e.g. ``23`` -> ``'twenty third'``)."""
    if n < 0:
        raise ValueError(f"ordinal_to_words expects a non-negative integer, got {n}")
    if n in _ORDINAL_ONES:
        return _ORDINAL_ONES[n]
    if n in _ORDINAL_TENS:
        return _ORDINAL_TENS[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        return f"{_TENS[tens]} {_ORDINAL_ONES[ones]}"

    base = integer_to_words(n)
    rem = n % 100
    if rem == 0:
        if base.endswith("y"):
            return f"{base[:-1]}ieth"
        return f"{base}th"
    prefix_val = n - rem
    return f"{integer_to_words(prefix_val)} {ordinal_to_words(rem)}"


def year_to_words(year: int) -> str:
    """Convert a 4-digit calendar year into natural spoken English."""
    if year == 2000:
        return "two thousand"
    if 2001 <= year <= 2009:
        return f"two thousand {_ONES[year - 2000]}"
    if 2010 <= year <= 2099:
        return f"twenty {integer_to_words(year - 2000)}"
    if 1900 <= year <= 1999:
        tail = year - 1900
        if tail == 0:
            return "nineteen hundred"
        if tail < 10:
            return f"nineteen oh {_ONES[tail]}"
        return f"nineteen {integer_to_words(tail)}"
    if 1100 <= year <= 1899:
        century, tail = divmod(year, 100)
        if tail == 0:
            return f"{integer_to_words(century)} hundred"
        if tail < 10:
            return f"{integer_to_words(century)} oh {_ONES[tail]}"
        return f"{integer_to_words(century)} {integer_to_words(tail)}"
    return integer_to_words(year)


def _is_valid_calendar_date(year: int, month: int, day: int) -> bool:
    try:
        datetime.date(year, month, day)
    except ValueError:
        return False
    return True


def _spoken_date_part(raw: str) -> str:
    if len(raw) == 2 and raw.startswith("0"):
        return f"zero {_ONES[int(raw[1])]}"
    return integer_to_words(int(raw))


def _format_date(year: int, month: int, day: int) -> str | None:
    if month not in _MONTH_NAMES or not _is_valid_calendar_date(year, month, day):
        return None
    return f"{_MONTH_NAMES[month]} {ordinal_to_words(day)} {year_to_words(year)}"


def _replace_iso_date(match: re.Match[str]) -> str:
    y_raw, m_raw, d_raw = match.group(1), match.group(2), match.group(3)
    year, month, day = int(y_raw), int(m_raw), int(d_raw)
    spoken = _format_date(year, month, day)
    if spoken is not None:
        return spoken
    return f"{integer_to_words(year)} dash {_spoken_date_part(m_raw)} dash {_spoken_date_part(d_raw)}"


def _replace_slash_date(match: re.Match[str]) -> str:
    a_raw, b_raw, y_raw = match.group(1), match.group(2), match.group(3)
    first, second, year = int(a_raw), int(b_raw), int(y_raw)
    if 1 <= first <= 12 and 1 <= second <= 31:
        spoken = _format_date(year, first, second)
        if spoken is not None:
            return spoken
    if 1 <= second <= 12 and 1 <= first <= 31:
        spoken = _format_date(year, second, first)
        if spoken is not None:
            return spoken
    return f"{_spoken_date_part(a_raw)} slash {_spoken_date_part(b_raw)} slash {integer_to_words(year)}"


def _replace_slash_pair(match: re.Match[str]) -> str:
    a_raw, b_raw = match.group(1), match.group(2)
    return f"{_spoken_date_part(a_raw)} slash {_spoken_date_part(b_raw)}"


def _replace_text_date(match: re.Match[str]) -> str:
    month_key = match.group(1).lower().rstrip(".")
    month = _MONTH_ABBREV.get(month_key)
    day = int(match.group(2))
    year = int(match.group(3))
    if month is None:
        return match.group(0)
    spoken = _format_date(year, month, day)
    return spoken if spoken is not None else match.group(0)


def _replace_time_12h(match: re.Match[str]) -> str:
    hour = int(match.group(1))
    minute = int(match.group(2))
    meridiem = "A M" if match.group(3).upper() == "A" else "P M"
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return match.group(0)
    hour_words = integer_to_words(hour)
    if minute == 0:
        return f"{hour_words} {meridiem}"
    if minute < 10:
        return f"{hour_words} oh {_ONES[minute]} {meridiem}"
    return f"{hour_words} {integer_to_words(minute)} {meridiem}"


def _replace_time_24h(match: re.Match[str]) -> str:
    hour = int(match.group(1))
    minute = int(match.group(2))
    if hour == 24 and minute != 0:
        return match.group(0)
    hour_words = integer_to_words(hour)
    if minute == 0:
        return f"{hour_words} hundred"
    if minute < 10:
        return f"{hour_words} oh {_ONES[minute]}"
    return f"{hour_words} {integer_to_words(minute)}"


def _format_currency(
    symbol: str,
    int_str: str,
    frac_str: str | None,
    *,
    negative: bool = False,
) -> str:
    major_sg, major_pl, minor_sg, minor_pl = _CURRENCIES[symbol]
    major = int(int_str.replace(",", ""))
    minor = 0
    if frac_str is not None:
        minor = int(frac_str.ljust(2, "0")[:2])

    prefix = "minus " if negative and (major > 0 or minor > 0) else ""

    if major == 0 and minor > 0:
        minor_unit = minor_sg if minor == 1 else minor_pl
        return f"{prefix}{integer_to_words(minor)} {minor_unit}"

    major_unit = major_sg if major == 1 else major_pl
    spoken = f"{integer_to_words(major)} {major_unit}"
    if minor > 0:
        minor_unit = minor_sg if minor == 1 else minor_pl
        spoken = f"{spoken} and {integer_to_words(minor)} {minor_unit}"
    return f"{prefix}{spoken}"


def _replace_currency_sym(match: re.Match[str]) -> str:
    symbol = match.group("sym_pre") or match.group("sym_post")
    negative = bool(match.group("neg_pre") or match.group("neg_post"))
    return _format_currency(
        symbol,
        match.group("int"),
        match.group("frac"),
        negative=negative,
    )


def _replace_currency_rs(match: re.Match[str]) -> str:
    negative = bool(match.group("neg_pre") or match.group("neg_post"))
    return _format_currency(
        "₹",
        match.group("int"),
        match.group("frac"),
        negative=negative,
    )


def _replace_percent(match: re.Match[str]) -> str:
    int_part, frac_part = match.group(1), match.group(2)
    if frac_part is not None:
        return f"{decimal_to_words(int_part, frac_part)} percent"
    return f"{integer_to_words(int(int_part.replace(',', '')))} percent"


def _replace_phone(match: re.Match[str]) -> str:
    cc, area_paren, area_plain, mid, last = match.groups()
    parts: list[str] = []
    if cc:
        parts.append(f"plus {digits_to_words(cc[1:])}")
    area = area_paren or area_plain or ""
    parts.append(digits_to_words(area))
    parts.append(digits_to_words(mid))
    parts.append(digits_to_words(last))
    return " ".join(p for p in parts if p)


def _replace_alnum_id(match: re.Match[str]) -> str:
    prefix, middle, digits = match.groups()
    parts = [" ".join(prefix)]
    if middle:
        cleaned = middle.rstrip("-")
        parts.append(digits_to_words(cleaned))
    parts.append(digits_to_words(digits))
    return " ".join(p for p in parts if p)


def _replace_context_code(match: re.Match[str]) -> str:
    lead = match.group(1)
    code = match.group(3)
    return f"{lead} {digits_to_words(code)}"


def _replace_hash_id(match: re.Match[str]) -> str:
    return f"number {digits_to_words(match.group(1))}"


def _replace_leading_zero_code(match: re.Match[str]) -> str:
    return digits_to_words(match.group(1))


def _replace_unit(match: re.Match[str]) -> str:
    int_part, frac_part, unit_raw = match.group(1), match.group(2), match.group(3)
    unit_key = unit_raw.lower()
    singular, plural = _UNITS[unit_key]
    if frac_part is not None:
        num_words = decimal_to_words(int_part, frac_part)
        val = float(f"{int_part.replace(',', '')}.{frac_part}")
        unit_word = singular if abs(val - 1.0) < 1e-9 else plural
    else:
        val_int = int(int_part.replace(",", ""))
        num_words = integer_to_words(val_int)
        unit_word = singular if val_int == 1 else plural
    return f"{num_words} {unit_word}"


def _replace_ordinal(match: re.Match[str]) -> str:
    return ordinal_to_words(int(match.group(1)))


def _replace_decimal(match: re.Match[str]) -> str:
    return decimal_to_words(match.group(1), match.group(2))


def _replace_integer(match: re.Match[str]) -> str:
    raw = match.group(1).replace(",", "")
    return integer_to_words(int(raw))


def _estimate_latin_word_phonemes(word: str) -> int:
    lower = word.lower()
    if len(lower) <= 1:
        return 1
    if word.isupper() and len(word) <= 4:
        # Spelled-out acronym like "A" or "R X"
        return max(1, len(word))
    count = 0
    idx = 0
    n = len(lower)
    while idx < n:
        matched = False
        for dg in _LATIN_DIGRAPHS:
            if lower.startswith(dg, idx):
                count += 2 if dg in ("tion", "sion", "qu") else 1
                idx += len(dg)
                matched = True
                break
        if matched:
            continue
        # Double consonants count as 1 phoneme
        if idx + 1 < n and lower[idx] == lower[idx + 1] and lower[idx].isalpha():
            count += 1
            idx += 2
            continue
        if lower[idx].isalpha():
            count += 1
        idx += 1
    # Silent trailing 'e' on longer words
    if n >= 4 and lower.endswith("e") and not lower.endswith(("le", "ee", "ye")):
        count = max(1, count - 1)
    return max(1, count)


def estimate_phoneme_count(spoken_form: str) -> int:
    """Deterministic script-aware phoneme count estimate for Latin and Indic spoken text."""
    text = unicodedata.normalize("NFC", spoken_form).strip()
    if not text:
        return 0
    total = 0
    for token in text.split():
        letters = [ch for ch in token if ch.isalpha() or unicodedata.category(ch).startswith("M")]
        if not letters:
            continue
        is_latin = all(
            ord(ch) < 0x0250 for ch in letters if ch.isalpha()
        )
        if is_latin:
            clean = "".join(ch for ch in token if ch.isalpha())
            if clean:
                total += _estimate_latin_word_phonemes(clean)
        else:
            # Devanagari / Indic scripts: consonants + independent vowels + vowel matras (~1 phoneme each),
            # virama/halant (0x094D) suppresses inherent vowel without adding a phoneme.
            phonemes = 0
            for ch in letters:
                cp = ord(ch)
                if cp == 0x094D:
                    continue
                cat = unicodedata.category(ch)
                if cat.startswith("L"):
                    phonemes += 1
                elif cat in ("Mc", "Mn"):
                    phonemes += 1
            total += max(1, phonemes)
    return total


def normalize_spoken_text(written_form: str, *, lang: str = "en") -> str:
    """Convert ``written_form`` into a deterministic spoken-form transcript."""
    _ = lang
    text = unicodedata.normalize("NFC", str(written_form)).strip()
    if not text:
        return ""

    # Order matters: dates/times/currencies/percentages/phones/IDs before generic decimals & integers.
    text = _ISO_DATE_RE.sub(_replace_iso_date, text)
    text = _SLASH_DATE_RE.sub(_replace_slash_date, text)
    text = _SLASH_PAIR_RE.sub(_replace_slash_pair, text)
    text = _TEXT_DATE_RE.sub(_replace_text_date, text)
    text = _TIME_12H_RE.sub(_replace_time_12h, text)
    text = _TIME_24H_RE.sub(_replace_time_24h, text)
    text = _CURRENCY_SYM_RE.sub(_replace_currency_sym, text)
    text = _CURRENCY_RS_RE.sub(_replace_currency_rs, text)
    text = _PERCENT_RE.sub(_replace_percent, text)
    text = _PHONE_RE.sub(_replace_phone, text)
    text = _ALNUM_ID_RE.sub(_replace_alnum_id, text)
    text = _CONTEXT_CODE_RE.sub(_replace_context_code, text)
    text = _HASH_ID_RE.sub(_replace_hash_id, text)
    text = _UNIT_RE.sub(_replace_unit, text)
    text = _ORDINAL_RE.sub(_replace_ordinal, text)
    text = _DECIMAL_RE.sub(_replace_decimal, text)
    text = _LEADING_ZERO_CODE_RE.sub(_replace_leading_zero_code, text)
    text = _INTEGER_RE.sub(_replace_integer, text)

    return _WHITESPACE_RE.sub(" ", text).strip()


def normalize_utterance(written_form: str, *, lang: str = "en") -> NormalizedUtterance:
    """Normalize ``written_form`` to spoken form and estimate phoneme count."""
    cleaned_written = _WHITESPACE_RE.sub(" ", unicodedata.normalize("NFC", str(written_form))).strip()
    spoken = normalize_spoken_text(cleaned_written, lang=lang)
    phonemes = estimate_phoneme_count(spoken)
    return NormalizedUtterance(
        written_form=cleaned_written,
        spoken_form=spoken,
        phoneme_estimate=phonemes,
    )


__all__ = [
    "NormalizedUtterance",
    "decimal_to_words",
    "digits_to_words",
    "estimate_phoneme_count",
    "integer_to_words",
    "normalize_spoken_text",
    "normalize_utterance",
    "ordinal_to_words",
    "year_to_words",
]
