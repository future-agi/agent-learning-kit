"""Indian number parser/canonicalizer, spelled ID canonicalizers, and Devanagari romanizer.

Zero external dependencies (pure Python stdlib). Supports:
* English and Hindi/Hinglish (Romanized & Devanagari) numbers including 0–99,
  ``sau`` (100), ``hazaar`` (1,000), ``lakh`` (100,000), ``crore`` (10,000,000),
  and fractional/decimal scales (e.g. ``"1.5 crore"`` -> ``"15000000"``,
  ``"ek lakh baavan hazaar paanch sau"`` -> ``"152500"``).
* Indian tax/banking identifiers: GSTIN (15-char with valid Mod-36 checksum),
  PAN (``AAAAA9999A``), IFSC (``AAAA0XXXXXX``), and spoken email addresses
  (``"r dot sharma at the rate gmail dot com"`` -> ``"r.sharma@gmail.com"``).
* Zero-dependency Devanagari -> Latin romanization for canonical ASR references.
"""

from __future__ import annotations

import random
import re
import unicodedata
from decimal import Decimal, InvalidOperation

# ---------------------------------------------------------------------------
# Lightweight Devanagari -> Latin transliterator (zero external deps)
# ---------------------------------------------------------------------------

_DEVA_INDEPENDENT_VOWELS: dict[str, str] = {
    "\u0905": "a",
    "\u0906": "aa",
    "\u0907": "i",
    "\u0908": "ee",
    "\u0909": "u",
    "\u090a": "oo",
    "\u090b": "ri",
    "\u090f": "e",
    "\u0910": "ai",
    "\u0913": "o",
    "\u0914": "au",
}
_DEVA_MATRAS: dict[str, str] = {
    "\u093e": "a",
    "\u093f": "i",
    "\u0940": "i",
    "\u0941": "u",
    "\u0942": "u",
    "\u0943": "ri",
    "\u0945": "e",
    "\u0947": "e",
    "\u0948": "ai",
    "\u0949": "o",
    "\u094b": "o",
    "\u094c": "au",
}
_DEVA_CONSONANTS: dict[str, str] = {
    "\u0915": "k",
    "\u0916": "kh",
    "\u0917": "g",
    "\u0918": "gh",
    "\u0919": "ng",
    "\u091a": "ch",
    "\u091b": "chh",
    "\u091c": "j",
    "\u091d": "jh",
    "\u091e": "ny",
    "\u091f": "t",
    "\u0920": "th",
    "\u0921": "d",
    "\u0922": "dh",
    "\u0923": "n",
    "\u0924": "t",
    "\u0925": "th",
    "\u0926": "d",
    "\u0927": "dh",
    "\u0928": "n",
    "\u0929": "n",
    "\u092a": "p",
    "\u092b": "ph",
    "\u092c": "b",
    "\u092d": "bh",
    "\u092e": "m",
    "\u092f": "y",
    "\u0930": "r",
    "\u0931": "r",
    "\u0932": "l",
    "\u0933": "l",
    "\u0935": "v",
    "\u0936": "sh",
    "\u0937": "sh",
    "\u0938": "s",
    "\u0939": "h",
    "\u0958": "q",
    "\u0959": "kh",
    "\u095a": "g",
    "\u095b": "z",
    "\u095c": "r",
    "\u095d": "rh",
    "\u095e": "f",
    "\u095f": "y",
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
_DEVA_WORD_RE = re.compile(r"[\u0900-\u097f]+")


def _romanize_deva_word(word: str) -> str:
    out: list[str] = []
    n = len(word)
    i = 0
    prev_virama = False
    prev_vowel = False
    while i < n:
        ch = word[i]
        if ch in _DEVA_DIGITS:
            out.append(_DEVA_DIGITS[ch])
            prev_virama = False
            prev_vowel = False
            i += 1
            continue
        if ch in ("\u0964", "\u0965"):
            out.append(" ")
            prev_virama = False
            prev_vowel = False
            i += 1
            continue
        if ch in _DEVA_INDEPENDENT_VOWELS:
            v = _DEVA_INDEPENDENT_VOWELS[ch]
            if ch == "\u0906" and prev_vowel:
                v = "a"
            elif ch == "\u090f" and prev_vowel and out and out[-1].endswith("i"):
                v = "ye"
            out.append(v)
            prev_virama = False
            prev_vowel = True
            i += 1
            continue
        if ch in _DEVA_CONSONANTS:
            base = _DEVA_CONSONANTS[ch]
            j = i + 1
            if j < n and word[j] == "\u093c":
                base = _DEVA_NUKTA_MAP.get(ch, base)
                j += 1
            if j < n and word[j] == "\u094d":
                out.append(base)
                prev_virama = True
                prev_vowel = False
                i = j + 1
                continue
            if j < n and word[j] in _DEVA_MATRAS:
                matra = word[j]
                if j + 1 < n and word[j + 1] in ("\u0902", "\u0901"):
                    if matra == "\u0947" and j + 2 == n:
                        out.append(base + "ein")
                        prev_virama = False
                        prev_vowel = False
                        i = j + 2
                        continue
                    if matra == "\u0940" and j + 2 == n:
                        out.append(base + "i")
                        prev_virama = False
                        prev_vowel = True
                        i = j + 2
                        continue
                out.append(base + _DEVA_MATRAS[matra])
                prev_virama = False
                prev_vowel = True
                i = j + 1
                continue
            at_end = j == n or (j + 1 == n and word[j] in ("\u0964", "\u0965"))
            medial_drop = False
            if not at_end and i > 0 and not prev_virama and j < n and word[j] in _DEVA_CONSONANTS:
                nxt = j + 1
                if nxt < n and word[nxt] == "\u093c":
                    nxt += 1
                if nxt < n and word[nxt] in _DEVA_MATRAS:
                    medial_drop = True
            if (at_end and not prev_virama and i > 0) or medial_drop:
                out.append(base)
                prev_vowel = False
            else:
                out.append(base + "a")
                prev_vowel = True
            prev_virama = False
            i = j
            continue
        if ch in _DEVA_MATRAS:
            out.append(_DEVA_MATRAS[ch])
            prev_virama = False
            prev_vowel = True
            i += 1
            continue
        if ch in ("\u0902", "\u0901"):
            out.append("n")
            prev_virama = False
            prev_vowel = False
            i += 1
            continue
        if ch == "\u0903":
            out.append("h")
            prev_virama = False
            prev_vowel = False
            i += 1
            continue
        if ch in ("\u094d", "\u093c"):
            i += 1
            continue
        out.append(ch)
        prev_virama = False
        prev_vowel = False
        i += 1
    return "".join(out)


def romanize_devanagari(text: str) -> str:
    """Convert any Devanagari spans in ``text`` to canonical Romanized Latin."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFC", text)
    if not any("\u0900" <= ch <= "\u097f" for ch in norm):
        return norm
    out = _DEVA_WORD_RE.sub(lambda m: _romanize_deva_word(m.group(0)), norm)
    return " ".join(out.split())


# ---------------------------------------------------------------------------
# Hindi (0-99 + scales) & English number-word tables
# ---------------------------------------------------------------------------

# Canonical Hindi spoken words for 0..99 (for generation)
HINDI_NUMBER_WORDS_0_99: tuple[str, ...] = (
    "shunya",
    "ek",
    "do",
    "teen",
    "chaar",
    "paanch",
    "chhe",
    "saat",
    "aath",
    "nau",
    "das",
    "gyarah",
    "barah",
    "terah",
    "chaudah",
    "pandrah",
    "solah",
    "satrah",
    "atharah",
    "unnis",
    "bees",
    "ikkis",
    "baais",
    "teis",
    "chaubis",
    "pachchis",
    "chhabbis",
    "sattais",
    "atthais",
    "untis",
    "tees",
    "iktis",
    "battis",
    "taintis",
    "chautis",
    "paintis",
    "chhattis",
    "saintis",
    "adtis",
    "untalis",
    "chalis",
    "iktalis",
    "bayalis",
    "taintalis",
    "chawalis",
    "paintalis",
    "chhiyalis",
    "saintalis",
    "adtalis",
    "unchas",
    "pachas",
    "ikyavan",
    "baavan",
    "tirpan",
    "chauvan",
    "pachpan",
    "chhappan",
    "sattavan",
    "atthavan",
    "unsath",
    "saath",
    "iksath",
    "basath",
    "tirsath",
    "chausath",
    "painsath",
    "chhiyasath",
    "sadsath",
    "adsath",
    "unhattar",
    "sattar",
    "ikhattar",
    "bahattar",
    "tihattar",
    "chauhattar",
    "pachhattar",
    "chhihattar",
    "sathattar",
    "athhattar",
    "unyasi",
    "assi",
    "ikyasi",
    "bayasi",
    "tirasi",
    "chaurasi",
    "pachasi",
    "chhiyasi",
    "sattasi",
    "atthasi",
    "navasi",
    "nabbe",
    "ikyanve",
    "baanve",
    "tiranve",
    "chauranve",
    "panchanve",
    "chhiyanve",
    "sattanve",
    "atthanve",
    "ninyanve",
)

# Comprehensive Hindi + Hinglish spelling variants -> integer value (0..99)
_HINDI_WORDS_TO_INT: dict[str, int] = {
    word: idx for idx, word in enumerate(HINDI_NUMBER_WORDS_0_99)
}
_HINDI_WORDS_TO_INT.update(
    {
        "sunya": 0,
        "shoonya": 0,
        "sifar": 0,
        "aik": 1,
        "ik": 1,
        "tin": 3,
        "char": 4,
        "panch": 5,
        "chhah": 6,
        "chha": 6,
        "che": 6,
        "sat": 7,
        "ath": 8,
        "nao": 9,
        "now": 9,
        "dus": 10,
        "gyara": 11,
        "gyarh": 11,
        "bara": 12,
        "baarah": 12,
        "tera": 13,
        "terh": 13,
        "chauda": 14,
        "chodah": 14,
        "pandra": 15,
        "pandrh": 15,
        "sola": 16,
        "satra": 17,
        "attharah": 18,
        "athara": 18,
        "unnees": 19,
        "unees": 19,
        "bis": 20,
        "ikkees": 21,
        "ikees": 21,
        "ekis": 21,
        "bais": 22,
        "teyis": 23,
        "chobis": 24,
        "chaubees": 24,
        "pachees": 25,
        "pachis": 25,
        "pachchees": 25,
        "chhabis": 26,
        "chhabees": 26,
        "sattaais": 27,
        "satais": 27,
        "athais": 28,
        "atthaais": 28,
        "untees": 29,
        "tis": 30,
        "iktees": 31,
        "ikattis": 31,
        "battees": 32,
        "taintees": 33,
        "tentis": 33,
        "chautees": 34,
        "chontis": 34,
        "paintees": 35,
        "pentis": 35,
        "chhattees": 36,
        "chatis": 36,
        "saintees": 37,
        "sentis": 37,
        "artis": 38,
        "artees": 38,
        "arhtis": 38,
        "untalees": 39,
        "chaalis": 40,
        "chalees": 40,
        "iktalees": 41,
        "bayalees": 42,
        "byalis": 42,
        "taintalees": 43,
        "tentalis": 43,
        "chauwalis": 44,
        "chavalis": 44,
        "chauvalis": 44,
        "paintalees": 45,
        "pentalis": 45,
        "chhiyalees": 46,
        "chiyalis": 46,
        "saintalees": 47,
        "artalis": 48,
        "arhtalis": 48,
        "unchaas": 49,
        "pachaas": 50,
        "ikkavan": 51,
        "ikyawan": 51,
        "ikavan": 51,
        "bavan": 52,
        "bawan": 52,
        "baawan": 52,
        "trepan": 53,
        "chauwan": 54,
        "chovan": 54,
        "chappan": 56,
        "sattawan": 57,
        "satavan": 57,
        "atthawan": 58,
        "athavan": 58,
        "unsath": 59,
        "sath": 60,
        "baasath": 62,
        "tresath": 63,
        "chonsath": 64,
        "pensath": 65,
        "chiyasath": 66,
        "sarsath": 67,
        "arsath": 68,
        "arhsath": 68,
        "unhatar": 69,
        "satar": 70,
        "ikhatar": 71,
        "bahatar": 72,
        "tihatar": 73,
        "chohattar": 74,
        "pichhattar": 75,
        "chihattar": 76,
        "satahattar": 77,
        "athahattar": 78,
        "unasi": 79,
        "unaasi": 79,
        "assee": 80,
        "ikyasee": 81,
        "ikyaasi": 81,
        "bayasee": 82,
        "byasi": 82,
        "tirasee": 83,
        "tiraasi": 83,
        "chaurasee": 84,
        "chorasi": 84,
        "pachasee": 85,
        "pachaasi": 85,
        "chiyasi": 86,
        "satasi": 87,
        "sataasi": 87,
        "athasi": 88,
        "athaasi": 88,
        "nawasi": 89,
        "navaasi": 89,
        "nabbey": 90,
        "ikyanbe": 91,
        "ikyaanve": 91,
        "banve": 92,
        "banbe": 92,
        "baanbe": 92,
        "tiranbe": 93,
        "tiraanve": 93,
        "chauranbe": 94,
        "choranve": 94,
        "pachaanve": 95,
        "panchanbe": 95,
        "chiyanve": 96,
        "chhiyanbe": 96,
        "satanve": 97,
        "sattanbe": 97,
        "athanve": 98,
        "atthanbe": 98,
        "ninanve": 99,
        "ninyanbe": 99,
        "ninnanve": 99,
        "ninyaanve": 99,
    }
)

_EN_UNITS: dict[str, int] = {
    "zero": 0,
    "oh": 0,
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
_EN_TENS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

_SCALE_WORDS: dict[str, int] = {
    "sau": 100,
    "sao": 100,
    "so": 100,
    "hundred": 100,
    "hazaar": 1_000,
    "hazar": 1_000,
    "hajaar": 1_000,
    "hajar": 1_000,
    "thousand": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "laakh": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "million": 1_000_000,
    "millions": 1_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
    "karod": 10_000_000,
    "karor": 10_000_000,
    "cr": 10_000_000,
    "billion": 1_000_000_000,
    "billions": 1_000_000_000,
}

# Fractional Hindi idioms: dedh=1.5, dhai=2.5, sava=+0.25, sadhe=+0.5, paune=-0.25
_FRACTIONAL_FIXED: dict[str, Decimal] = {
    "dedh": Decimal("1.5"),
    "derh": Decimal("1.5"),
    "dhai": Decimal("2.5"),
    "dhaai": Decimal("2.5"),
    "adha": Decimal("0.5"),
    "aadha": Decimal("0.5"),
}
_FRACTIONAL_PREFIX: dict[str, Decimal] = {
    "sava": Decimal("0.25"),
    "sawa": Decimal("0.25"),
    "sadhe": Decimal("0.5"),
    "saadhe": Decimal("0.5"),
    "sarhe": Decimal("0.5"),
    "paune": Decimal("-0.25"),
    "pone": Decimal("-0.25"),
}

_CURRENCY_NOISE_WORDS: frozenset[str] = frozenset(
    {"rs", "inr", "rupee", "rupees", "rupaya", "rupaye", "rupiya", "rupiye", "only", "approx"}
)

_NUMBER_TOKEN_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _format_decimal_canonical(val: Decimal) -> str:
    """Format Decimal without trailing zeros or scientific notation."""
    if val == val.to_integral_value():
        return str(int(val))
    normalized = format(val.normalize(), "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized


def _strip_indian_commas(text: str) -> str:
    # Strip commas inside numbers including Indian grouping like 1,52,500 or 12,34,56,789.
    return re.sub(r"(?<=\d),(?=\d{2,3}(?:\D|$))", "", text)


def _tokenize_number_phrase(text: str) -> list[str]:
    norm = romanize_devanagari(unicodedata.normalize("NFKC", text))
    # Remove currency symbols
    norm = norm.replace("₹", " ").replace("$", " ").replace("€", " ").replace("£", " ")
    # Repeatedly remove commas in Indian/Western grouped numerals
    while True:
        updated = _strip_indian_commas(norm)
        if updated == norm:
            break
        norm = updated
    # Separate letters and punctuation cleanly while keeping decimal dots between digits
    out_chars: list[str] = []
    n = len(norm)
    for i, ch in enumerate(norm):
        if ch == "." and 0 < i < n - 1 and norm[i - 1].isdigit() and norm[i + 1].isdigit():
            out_chars.append(ch)
        elif ch == "-" and (i == 0 or norm[i - 1].isspace()) and i + 1 < n and norm[i + 1].isdigit():
            out_chars.append(ch)
        elif ch.isalnum():
            out_chars.append(ch)
        else:
            out_chars.append(" ")
    return "".join(out_chars).lower().split()


def _parse_numeric_tokens(tokens: list[str]) -> Decimal | None:
    """Parse a clean token list representing one English or Hindi/Hinglish number phrase."""
    if not tokens:
        return None
    # Strip leading/trailing currency filler words
    start = 0
    end = len(tokens)
    while start < end and tokens[start] in _CURRENCY_NOISE_WORDS:
        start += 1
    while end > start and tokens[end - 1] in _CURRENCY_NOISE_WORDS:
        end -= 1
    toks = tokens[start:end]
    if not toks:
        return None

    negative = False
    if toks[0] in ("minus", "negative"):
        negative = True
        toks = toks[1:]
        if not toks:
            return None

    total = Decimal(0)
    current = Decimal(0)
    has_current = False
    used_any = False
    has_tens = False
    has_ones = False
    i = 0
    n = len(toks)

    while i < n:
        w = toks[i]
        if w in ("and", "aur"):
            i += 1
            continue

        # Handle "point <digits>" decimal words (e.g. "two point five lakh", "one point five crore")
        if w in ("point", "dashamlav") and has_current and i + 1 < n:
            frac_digits: list[str] = []
            j = i + 1
            while j < n:
                fw = toks[j]
                if fw.isdigit():
                    frac_digits.append(fw)
                    j += 1
                elif fw in _EN_UNITS and _EN_UNITS[fw] < 10:
                    frac_digits.append(str(_EN_UNITS[fw]))
                    j += 1
                elif fw in _HINDI_WORDS_TO_INT and _HINDI_WORDS_TO_INT[fw] < 10:
                    frac_digits.append(str(_HINDI_WORDS_TO_INT[fw]))
                    j += 1
                else:
                    break
            if not frac_digits:
                return None
            frac_str = "".join(frac_digits)
            try:
                current = current + Decimal(f"0.{frac_str}")
            except InvalidOperation:
                return None
            i = j
            continue

        # Fractional fixed Hindi idioms: dedh (1.5), dhai (2.5), adha (0.5)
        if w in _FRACTIONAL_FIXED:
            if has_current:
                return None
            current = _FRACTIONAL_FIXED[w]
            has_current = True
            used_any = True
            has_tens = True
            has_ones = True
            i += 1
            continue

        # Fractional prefix modifiers: sava (+0.25), sadhe (+0.5), paune (-0.25)
        if w in _FRACTIONAL_PREFIX:
            if has_current:
                return None
            delta = _FRACTIONAL_PREFIX[w]
            if i + 1 < n:
                nxt = toks[i + 1]
                base_val: Decimal | None = None
                if _NUMBER_TOKEN_RE.match(nxt):
                    base_val = Decimal(nxt)
                elif nxt in _HINDI_WORDS_TO_INT:
                    base_val = Decimal(_HINDI_WORDS_TO_INT[nxt])
                elif nxt in _EN_UNITS:
                    base_val = Decimal(_EN_UNITS[nxt])
                elif nxt in _EN_TENS:
                    base_val = Decimal(_EN_TENS[nxt])
                elif nxt in _SCALE_WORDS:
                    # e.g. "sava lakh" = 1.25 lakh, "paune lakh" = 0.75 lakh
                    base_val = Decimal(1)
                    current = base_val + delta
                    has_current = True
                    used_any = True
                    i += 1
                    continue
                if base_val is not None:
                    current = base_val + delta
                    has_current = True
                    used_any = True
                    i += 2
                    continue
            return None

        # Literal numeric token ("1.5", "2500", "40")
        if _NUMBER_TOKEN_RE.match(w):
            try:
                val = Decimal(w)
            except InvalidOperation:
                return None
            if has_current:
                return None
            current = val
            has_current = True
            used_any = True
            has_tens = True
            has_ones = True
            i += 1
            continue

        # Scale word: sau/hundred, hazaar/thousand, lakh/lac, crore/karod, million, billion
        if w in _SCALE_WORDS:
            scale = Decimal(_SCALE_WORDS[w])
            if scale == 100:
                if not has_current:
                    current = Decimal(100)
                else:
                    current = current * Decimal(100)
                has_current = True
                used_any = True
                has_tens = False
                has_ones = False
                i += 1
                continue
            mult = current if has_current else Decimal(1)
            total += mult * scale
            current = Decimal(0)
            has_current = False
            used_any = True
            has_tens = False
            has_ones = False
            i += 1
            continue

        # English tens (20..90)
        if w in _EN_TENS:
            val = Decimal(_EN_TENS[w])
            if has_tens or has_ones:
                return None
            current += val
            has_current = True
            used_any = True
            has_tens = True
            i += 1
            continue

        # English units (0..19)
        if w in _EN_UNITS:
            val = Decimal(_EN_UNITS[w])
            if has_ones:
                return None
            if has_tens and val >= 10:
                return None
            current += val
            has_current = True
            used_any = True
            has_ones = True
            i += 1
            continue

        # Hindi 0..99 (each word encodes 0..99 directly, e.g. baavan=52, pachchis=25)
        if w in _HINDI_WORDS_TO_INT:
            val = Decimal(_HINDI_WORDS_TO_INT[w])
            if has_tens or has_ones:
                return None
            current += val
            has_current = True
            used_any = True
            has_tens = val >= 10
            has_ones = True
            i += 1
            continue

        # Unrecognized token -> not a pure number phrase
        return None

    if not used_any:
        return None
    result = total + current
    return -result if negative else result


def parse_indian_number(text: str | int | float | Decimal) -> Decimal | None:
    """Parse an English or Hindi/Hinglish Indian number phrase into a :class:`Decimal`.

    Examples:
        ``"ek lakh baavan hazaar paanch sau"`` -> ``Decimal("152500")``
        ``"two lakh forty thousand"`` -> ``Decimal("240000")``
        ``"1.5 crore"`` -> ``Decimal("15000000")``
        ``"₹1,52,500"`` -> ``Decimal("152500")``
    """
    if isinstance(text, bool) or text is None:
        return None
    if isinstance(text, Decimal):
        return text if text.is_finite() else None
    if isinstance(text, int):
        return Decimal(text)
    if isinstance(text, float):
        try:
            d = Decimal(str(text))
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    if not isinstance(text, str):
        return None
    tokens = _tokenize_number_phrase(text)
    return _parse_numeric_tokens(tokens)


def canonicalize_indian_number(text: str | int | float | Decimal) -> str | None:
    """Canonicalize an English or Hindi/Hinglish Indian number phrase to a plain digit string."""
    parsed = parse_indian_number(text)
    if parsed is None:
        return None
    return _format_decimal_canonical(parsed)


_ALL_NUM_START_TOKENS: frozenset[str] = frozenset(
    {
        *_HINDI_WORDS_TO_INT.keys(),
        *_EN_UNITS.keys(),
        *_EN_TENS.keys(),
        *_SCALE_WORDS.keys(),
        *_FRACTIONAL_FIXED.keys(),
        *_FRACTIONAL_PREFIX.keys(),
    }
)
_ALL_NUM_CONT_TOKENS: frozenset[str] = _ALL_NUM_START_TOKENS | {"and", "aur", "point", "dashamlav"}


def canonicalize_indian_numbers_in_text(text: str) -> str:
    """Replace embedded Indian number phrases in ``text`` with canonical digit strings."""
    if not text:
        return ""
    tokens = _tokenize_number_phrase(text)
    if not tokens:
        return ""
    out: list[str] = []
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        is_start = tok in _ALL_NUM_START_TOKENS or bool(_NUMBER_TOKEN_RE.match(tok))
        if not is_start:
            out.append(tok)
            i += 1
            continue
        # Greedily find the longest valid numeric span starting at i.
        best_j = i
        best_val: Decimal | None = None
        j = i
        while j < n and (tokens[j] in _ALL_NUM_CONT_TOKENS or _NUMBER_TOKEN_RE.match(tokens[j])):
            j += 1
        for k in range(j, i, -1):
            span = tokens[i:k]
            # Do not end on connectors like "and"/"point"
            if span[-1] in ("and", "aur", "point", "dashamlav"):
                continue
            parsed = _parse_numeric_tokens(span)
            if parsed is not None:
                best_j = k
                best_val = parsed
                break
        if best_val is not None:
            out.append(_format_decimal_canonical(best_val))
            i = best_j
        else:
            out.append(tok)
            i += 1
    return " ".join(out)


def number_to_hindi_words(n: int) -> str:
    """Format a non-negative integer into Romanized Hindi words using Indian grouping (sau/hazaar/lakh/crore)."""
    if n < 0:
        return f"minus {number_to_hindi_words(-n)}"
    if n < 100:
        return HINDI_NUMBER_WORDS_0_99[n]
    parts: list[str] = []
    rem = n
    crores, rem = divmod(rem, 10_000_000)
    if crores:
        parts.append(f"{number_to_hindi_words(crores)} crore")
    lakhs, rem = divmod(rem, 100_000)
    if lakhs:
        parts.append(f"{HINDI_NUMBER_WORDS_0_99[lakhs]} lakh")
    thousands, rem = divmod(rem, 1_000)
    if thousands:
        parts.append(f"{HINDI_NUMBER_WORDS_0_99[thousands]} hazaar")
    hundreds, rem = divmod(rem, 100)
    if hundreds:
        parts.append(f"{HINDI_NUMBER_WORDS_0_99[hundreds]} sau")
    if rem:
        parts.append(HINDI_NUMBER_WORDS_0_99[rem])
    return " ".join(parts)


def _en_under_100(n: int) -> str:
    ones = (
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
        "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
        "seventeen", "eighteen", "nineteen",
    )
    tens = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
    if n < 20:
        return ones[n]
    t, o = divmod(n, 10)
    return f"{tens[t]} {ones[o]}" if o else tens[t]


def number_to_indian_english_words(n: int) -> str:
    """Format a non-negative integer into Indian-English words (lakh/crore grouping)."""
    if n < 0:
        return f"minus {number_to_indian_english_words(-n)}"
    if n < 100:
        return _en_under_100(n)
    parts: list[str] = []
    rem = n
    crores, rem = divmod(rem, 10_000_000)
    if crores:
        parts.append(f"{number_to_indian_english_words(crores)} crore")
    lakhs, rem = divmod(rem, 100_000)
    if lakhs:
        parts.append(f"{_en_under_100(lakhs)} lakh")
    thousands, rem = divmod(rem, 1_000)
    if thousands:
        parts.append(f"{_en_under_100(thousands)} thousand")
    hundreds, rem = divmod(rem, 100)
    if hundreds:
        parts.append(f"{_en_under_100(hundreds)} hundred")
    if rem:
        parts.append(_en_under_100(rem))
    return " ".join(parts)


# ---------------------------------------------------------------------------
# GSTIN (Mod-36 checksum), PAN, IFSC, and spoken emails
# ---------------------------------------------------------------------------

_GSTIN_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_GSTIN_RE = re.compile(r"^[0-3][0-9][A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")

_VALID_STATE_CODES: tuple[str, ...] = tuple(f"{c:02d}" for c in range(1, 38))
_VALID_PAN_ENTITY_TYPES: tuple[str, ...] = ("A", "B", "C", "F", "G", "H", "L", "J", "P", "T")
_IFSC_BANK_PREFIXES: tuple[str, ...] = (
    "HDFC", "ICIC", "SBIN", "UTIB", "KKBK", "INDB", "YESB", "BARB", "CNRB", "PUNB",
)

_NATO_AND_LETTER_WORDS: dict[str, str] = {
    "alpha": "A", "alfa": "A", "ay": "A",
    "bravo": "B", "bee": "B",
    "charlie": "C", "see": "C", "sea": "C",
    "delta": "D", "dee": "D",
    "echo": "E",
    "foxtrot": "F", "ef": "F",
    "golf": "G", "gee": "G", "jee": "G",
    "hotel": "H", "aitch": "H",
    "india": "I", "eye": "I",
    "juliet": "J", "juliett": "J", "jay": "J",
    "kilo": "K", "kay": "K",
    "lima": "L", "el": "L",
    "mike": "M", "em": "M",
    "november": "N", "en": "N",
    "oscar": "O",
    "papa": "P", "pee": "P",
    "quebec": "Q", "cue": "Q", "queue": "Q",
    "romeo": "R", "are": "R", "ar": "R",
    "sierra": "S", "ess": "S",
    "tango": "T", "tee": "T", "tea": "T",
    "uniform": "U", "you": "U",
    "victor": "V", "vee": "V",
    "whiskey": "W", "double u": "W",
    "xray": "X", "x-ray": "X", "ex": "X",
    "yankee": "Y", "why": "Y",
    "zulu": "Z", "zed": "Z", "zee": "Z",
}

_SPOKEN_DIGIT_MAP: dict[str, str] = {
    "zero": "0", "oh": "0", "o": "0", "shunya": "0",
    "one": "1", "ek": "1",
    "two": "2", "do": "2",
    "three": "3", "teen": "3", "tin": "3",
    "four": "4", "chaar": "4", "char": "4",
    "five": "5", "paanch": "5", "panch": "5",
    "six": "6", "chhe": "6", "che": "6",
    "seven": "7", "saat": "7", "sat": "7",
    "eight": "8", "aath": "8", "ath": "8",
    "nine": "9", "nau": "9",
}


def gstin_checksum(prefix14: str) -> str:
    """Compute the official Indian GSTN Mod-36 check character for a 14-character GSTIN prefix."""
    cleaned = prefix14.strip().upper()
    if len(cleaned) != 14:
        raise ValueError(f"GSTIN prefix must be 14 characters, got {len(cleaned)}")
    total = 0
    for idx, ch in enumerate(cleaned):
        cp = _GSTIN_ALPHABET.find(ch)
        if cp < 0:
            raise ValueError(f"Invalid GSTIN character {ch!r} at index {idx}")
        factor = 1 if (idx % 2 == 0) else 2
        product = cp * factor
        total += (product // 36) + (product % 36)
    check_cp = (36 - (total % 36)) % 36
    return _GSTIN_ALPHABET[check_cp]


def is_valid_gstin(value: str) -> bool:
    """Return True if ``value`` is a syntactically valid 15-char GSTIN with matching Mod-36 checksum."""
    cleaned = str(value or "").strip().upper()
    if not _GSTIN_RE.match(cleaned):
        return False
    state_num = int(cleaned[:2])
    if not (1 <= state_num <= 38):
        return False
    return gstin_checksum(cleaned[:14]) == cleaned[14]


def generate_valid_gstin(rng: random.Random) -> str:
    """Deterministically generate a syntactically valid 15-character GSTIN with Mod-36 checksum."""
    state = rng.choice(_VALID_STATE_CODES)
    pan = generate_valid_pan(rng)
    entity_num = rng.choice("123456789")
    prefix14 = f"{state}{pan}{entity_num}Z"
    return prefix14 + gstin_checksum(prefix14)


def is_valid_pan(value: str) -> bool:
    """Return True if ``value`` matches Indian PAN format ``AAAAA9999A``."""
    return bool(_PAN_RE.match(str(value or "").strip().upper()))


def generate_valid_pan(rng: random.Random) -> str:
    """Deterministically generate a valid-format Indian PAN (``AAAAA9999A``)."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    first3 = "".join(rng.choice(letters) for _ in range(3))
    fourth = rng.choice(_VALID_PAN_ENTITY_TYPES)
    fifth = rng.choice(letters)
    digits = f"{rng.randint(1000, 9999):04d}"
    last = rng.choice(letters)
    return f"{first3}{fourth}{fifth}{digits}{last}"


def is_valid_ifsc(value: str) -> bool:
    """Return True if ``value`` matches Indian IFSC format ``AAAA0XXXXXX``."""
    return bool(_IFSC_RE.match(str(value or "").strip().upper()))


def generate_valid_ifsc(rng: random.Random) -> str:
    """Deterministically generate a valid-format 11-character Indian IFSC (``AAAA0XXXXXX``)."""
    bank = rng.choice(_IFSC_BANK_PREFIXES)
    branch = f"{rng.randint(100000, 999999):06d}"
    return f"{bank}0{branch}"


def _expand_spelled_alnum_tokens(text: str) -> str:
    """Convert a spelled alphanumeric string (e.g. ``'two seven double A B C U nine six zero three R one Z five'``)
    into an uppercase contiguous alphanumeric string."""
    norm = romanize_devanagari(unicodedata.normalize("NFKC", text))
    # Replace punctuation/hyphens/slashes with spaces
    cleaned = re.sub(r"[^A-Za-z0-9]+", " ", norm).strip()
    if not cleaned:
        return ""
    tokens = cleaned.split()
    out: list[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        low = tok.lower()
        # Handle "double X" / "triple X" multipliers
        if low in ("double", "triple") and i + 1 < n:
            mult = 2 if low == "double" else 3
            nxt = tokens[i + 1]
            nxt_low = nxt.lower()
            if nxt_low in _SPOKEN_DIGIT_MAP and nxt_low != "o":
                out.append(_SPOKEN_DIGIT_MAP[nxt_low] * mult)
                i += 2
                continue
            if nxt_low in _NATO_AND_LETTER_WORDS:
                out.append(_NATO_AND_LETTER_WORDS[nxt_low] * mult)
                i += 2
                continue
            if len(nxt) == 1 and nxt.isalnum():
                out.append(nxt.upper() * mult)
                i += 2
                continue
        # Filler words like "as in" ("A as in alpha")
        if low == "as" and i + 2 < n and tokens[i + 1].lower() == "in":
            i += 3
            continue
        if low in ("for", "dash", "hyphen", "space"):
            i += 1
            continue
        if len(tok) == 1 and tok.isalnum():
            out.append(tok.upper())
            i += 1
            continue
        if low in _SPOKEN_DIGIT_MAP and low != "o":
            out.append(_SPOKEN_DIGIT_MAP[low])
            i += 1
            continue
        if low in _NATO_AND_LETTER_WORDS:
            out.append(_NATO_AND_LETTER_WORDS[low])
            i += 1
            continue
        # Already an alphanumeric chunk (e.g. "27AABCU" or "HDFC0001234" or "9603")
        if tok.isalnum():
            out.append(tok.upper())
            i += 1
            continue
        i += 1
    return "".join(out)


def canonicalize_gstin(text: str) -> str | None:
    """Canonicalize a spelled or spaced GSTIN; returns 15-char uppercase string if format-valid."""
    expanded = _expand_spelled_alnum_tokens(text)
    if len(expanded) == 15:
        # Fix common 'O' vs '0' confusion in digit-only positions (0,1, 7..10)
        chars = list(expanded)
        for pos in (0, 1, 7, 8, 9, 10):
            if chars[pos] == "O":
                chars[pos] = "0"
        candidate = "".join(chars)
        if _GSTIN_RE.match(candidate):
            return candidate
    return None


def canonicalize_pan(text: str) -> str | None:
    """Canonicalize a spelled or spaced PAN (``AAAAA9999A``)."""
    expanded = _expand_spelled_alnum_tokens(text)
    if len(expanded) == 10:
        chars = list(expanded)
        for pos in (5, 6, 7, 8):
            if chars[pos] == "O":
                chars[pos] = "0"
        for pos in (0, 1, 2, 3, 4, 9):
            if chars[pos] == "0":
                chars[pos] = "O"
        candidate = "".join(chars)
        if _PAN_RE.match(candidate):
            return candidate
    return None


def canonicalize_ifsc(text: str) -> str | None:
    """Canonicalize a spelled or spaced IFSC (``AAAA0XXXXXX``)."""
    expanded = _expand_spelled_alnum_tokens(text)
    if len(expanded) == 11:
        chars = list(expanded)
        for pos in (0, 1, 2, 3):
            if chars[pos] == "0":
                chars[pos] = "O"
        if chars[4] == "O":
            chars[4] = "0"
        candidate = "".join(chars)
        if _IFSC_RE.match(candidate):
            return candidate
    return None


def canonicalize_spelled_id(text: str, *, kind: str | None = None) -> str:
    """Canonicalize a spelled ID (GSTIN, PAN, IFSC, OTP/code, or generic alphanumeric)."""
    k = (kind or "").strip().lower()
    if k == "gstin":
        res = canonicalize_gstin(text)
        return res if res is not None else _expand_spelled_alnum_tokens(text)
    if k == "pan":
        res = canonicalize_pan(text)
        return res if res is not None else _expand_spelled_alnum_tokens(text)
    if k == "ifsc":
        res = canonicalize_ifsc(text)
        return res if res is not None else _expand_spelled_alnum_tokens(text)
    return _expand_spelled_alnum_tokens(text)


def canonicalize_spoken_email(text: str) -> str:
    """Canonicalize a spoken email address into standard ``local@domain`` form.

    Example:
        ``"r dot sharma at the rate gmail dot com"`` -> ``"r.sharma@gmail.com"``
    """
    raw = romanize_devanagari(unicodedata.normalize("NFKC", str(text or ""))).strip()
    if not raw:
        return ""
    # Fast path if already formatted cleanly as an email with no spoken tokens
    if "@" in raw and " " not in raw:
        return raw.lower()

    s = raw.lower()
    # Replace spoken email separators
    s = re.sub(r"\bat\s+the\s+rate\s+of\b", " @ ", s)
    s = re.sub(r"\bat\s+the\s+rate\b", " @ ", s)
    s = re.sub(r"\bat\s+sign\b", " @ ", s)
    s = re.sub(r"\bat\b", " @ ", s)
    s = re.sub(r"\bdot\b", " . ", s)
    s = re.sub(r"\bperiod\b", " . ", s)
    s = re.sub(r"\bunderscore\b", " _ ", s)
    s = re.sub(r"\b(?:dash|hyphen)\b", " - ", s)
    s = re.sub(r"\bplus\b", " + ", s)

    tokens = s.split()
    converted: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("@", ".", "_", "-", "+"):
            converted.append(tok)
            i += 1
            continue
        if tok in ("double", "triple") and i + 1 < len(tokens):
            mult = 2 if tok == "double" else 3
            nxt = tokens[i + 1]
            if nxt in _SPOKEN_DIGIT_MAP and nxt != "o":
                converted.append(_SPOKEN_DIGIT_MAP[nxt] * mult)
                i += 2
                continue
            if len(nxt) == 1 and nxt.isalnum():
                converted.append(nxt * mult)
                i += 2
                continue
        if tok in _SPOKEN_DIGIT_MAP and tok != "o":
            converted.append(_SPOKEN_DIGIT_MAP[tok])
            i += 1
            continue
        converted.append(tok)
        i += 1

    joined = "".join(converted)
    # Collapse accidental repeated dots or whitespace
    joined = re.sub(r"\s+", "", joined)
    return joined


def spell_id_for_speech(identifier: str) -> str:
    """Spell an alphanumeric ID into natural spoken tokens for TTS synthesis."""
    digit_words = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
    parts: list[str] = []
    for ch in str(identifier).strip().upper():
        if ch.isdigit():
            parts.append(digit_words[int(ch)])
        elif ch.isalpha():
            parts.append(ch)
    return " ".join(parts)


def spell_email_for_speech(email: str, *, style: str = "at_the_rate") -> str:
    """Convert an email like ``r.sharma@gmail.com`` to natural Indian spoken form."""
    at_phrase = "at the rate" if style == "at_the_rate" else "at"
    digit_words = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
    parts: list[str] = []
    buf: list[str] = []

    def _flush() -> None:
        if buf:
            parts.append("".join(buf))
            buf.clear()

    for ch in str(email).strip().lower():
        if ch == "@":
            _flush()
            parts.append(at_phrase)
        elif ch == ".":
            _flush()
            parts.append("dot")
        elif ch == "_":
            _flush()
            parts.append("underscore")
        elif ch == "-":
            _flush()
            parts.append("hyphen")
        elif ch.isdigit():
            _flush()
            parts.append(digit_words[int(ch)])
        else:
            buf.append(ch)
    _flush()
    return " ".join(parts)


__all__ = [
    "HINDI_NUMBER_WORDS_0_99",
    "canonicalize_gstin",
    "canonicalize_ifsc",
    "canonicalize_indian_number",
    "canonicalize_indian_numbers_in_text",
    "canonicalize_pan",
    "canonicalize_spelled_id",
    "canonicalize_spoken_email",
    "generate_valid_gstin",
    "generate_valid_ifsc",
    "generate_valid_pan",
    "gstin_checksum",
    "is_valid_gstin",
    "is_valid_ifsc",
    "is_valid_pan",
    "number_to_hindi_words",
    "number_to_indian_english_words",
    "parse_indian_number",
    "romanize_devanagari",
    "spell_email_for_speech",
    "spell_id_for_speech",
]
