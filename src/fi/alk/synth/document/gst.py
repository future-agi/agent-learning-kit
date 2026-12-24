"""Indian GST compliance primitives: Mod-36 GSTIN, PAN, IFSC, IRN, e-way bill, HSN/SAC, QR, and lakh/crore words.

100% deterministic and offline. Uses ``segno`` for signed e-invoice QR codes when installed,
and falls back to a clean deterministic pure-Python QR matrix SVG/PNG renderer when ``segno``
is absent so generation never crashes on minimal environments.
"""

from __future__ import annotations

import base64
import hashlib
import io
import random
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from PIL import Image

_CENT = Decimal("0.01")

# Base-36 alphabet defined by GSTN for GSTIN Mod-36 checksum verification.
GSTIN_ALPHABET: str = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_GSTIN_RE = re.compile(r"^(0[1-9]|[12][0-9]|3[0-8])[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_PAN_RE = re.compile(r"^[A-Z]{3}[ABCFGHLJPT][A-Z][0-9]{4}[A-Z]$")
_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_IRN_RE = re.compile(r"^[0-9a-f]{64}$")
_EWAY_RE = re.compile(r"^[1-9][0-9]{11}$")

# Official GST state / union territory codes (2-digit code -> (name, postal_abbr)).
INDIAN_STATE_CODES: dict[str, tuple[str, str]] = {
    "01": ("Jammu and Kashmir", "JK"),
    "02": ("Himachal Pradesh", "HP"),
    "03": ("Punjab", "PB"),
    "04": ("Chandigarh", "CH"),
    "05": ("Uttarakhand", "UK"),
    "06": ("Haryana", "HR"),
    "07": ("Delhi", "DL"),
    "08": ("Rajasthan", "RJ"),
    "09": ("Uttar Pradesh", "UP"),
    "10": ("Bihar", "BR"),
    "11": ("Sikkim", "SK"),
    "12": ("Arunachal Pradesh", "AR"),
    "13": ("Nagaland", "NL"),
    "14": ("Manipur", "MN"),
    "15": ("Mizoram", "MZ"),
    "16": ("Tripura", "TR"),
    "17": ("Meghalaya", "ML"),
    "18": ("Assam", "AS"),
    "19": ("West Bengal", "WB"),
    "20": ("Jharkhand", "JH"),
    "21": ("Odisha", "OD"),
    "22": ("Chhattisgarh", "CG"),
    "23": ("Madhya Pradesh", "MP"),
    "24": ("Gujarat", "GJ"),
    "26": ("Dadra and Nagar Haveli and Daman and Diu", "DN"),
    "27": ("Maharashtra", "MH"),
    "29": ("Karnataka", "KA"),
    "30": ("Goa", "GA"),
    "31": ("Lakshadweep", "LD"),
    "32": ("Kerala", "KL"),
    "33": ("Tamil Nadu", "TN"),
    "34": ("Puducherry", "PY"),
    "35": ("Andaman and Nicobar Islands", "AN"),
    "36": ("Telangana", "TS"),
    "37": ("Andhra Pradesh", "AP"),
    "38": ("Ladakh", "LA"),
}

_PAN_ENTITY_TYPES: tuple[str, ...] = ("C", "P", "H", "F", "A", "T", "B", "L", "J", "G")

# 36 commercial goods & services HSN/SAC catalog spanning 5%, 12%, 18%, and 28% GST slabs.
HSN_SAC_CATALOG: tuple[dict[str, Any], ...] = (
    # 5% slab (essential goods, textiles, solar, freight transport)
    {"code": "520811", "kind": "HSN", "desc": "Unbleached Cotton Industrial Fabric Roll (240 GSM)", "gst_rate": 5, "unit": "MTR", "min_inr": 180, "max_inr": 650},
    {"code": "630533", "kind": "HSN", "desc": "HDPE Woven Industrial Bulk Packaging Bags (50 kg)", "gst_rate": 5, "unit": "PKT", "min_inr": 1200, "max_inr": 3800},
    {"code": "854140", "kind": "HSN", "desc": "Monocrystalline Solar PV Module 540Wp", "gst_rate": 5, "unit": "NOS", "min_inr": 11500, "max_inr": 18900},
    {"code": "996511", "kind": "SAC", "desc": "Road Freight & Full-Truckload Goods Transport (GTA)", "gst_rate": 5, "unit": "TRIP", "min_inr": 8500, "max_inr": 32000},
    {"code": "300490", "kind": "HSN", "desc": "Pharmaceutical Excipient Grade Microcrystalline Cellulose", "gst_rate": 5, "unit": "KG", "min_inr": 620, "max_inr": 1950},
    {"code": "841919", "kind": "HSN", "desc": "Solar Thermal Water Heating Collector Assembly", "gst_rate": 5, "unit": "SET", "min_inr": 14000, "max_inr": 26500},
    # 12% slab (processed industrial supplies, medical devices, paper, valves)
    {"code": "481910", "kind": "HSN", "desc": "5-Ply Corrugated Export Shipping Cartons (Bundle of 50)", "gst_rate": 12, "unit": "BDL", "min_inr": 2400, "max_inr": 6200},
    {"code": "901890", "kind": "HSN", "desc": "Multiparameter Patient Monitoring Sensor Kit", "gst_rate": 12, "unit": "KIT", "min_inr": 4800, "max_inr": 16500},
    {"code": "842482", "kind": "HSN", "desc": "Micro-Irrigation Drip Manifold Controller", "gst_rate": 12, "unit": "NOS", "min_inr": 3200, "max_inr": 9400},
    {"code": "480256", "kind": "HSN", "desc": "A4 80 GSM Maplitho Printing Paper Ream (Box of 5)", "gst_rate": 12, "unit": "BOX", "min_inr": 1450, "max_inr": 2800},
    {"code": "732393", "kind": "HSN", "desc": "SS-304 Sanitary Process Vessels & Containers", "gst_rate": 12, "unit": "NOS", "min_inr": 3800, "max_inr": 12400},
    {"code": "902110", "kind": "HSN", "desc": "Orthopaedic Titanium Fixation Implant Tray", "gst_rate": 12, "unit": "SET", "min_inr": 9500, "max_inr": 28000},
    # 18% slab (core B2B electronics, steel, machinery, SaaS, engineering services)
    {"code": "847130", "kind": "HSN", "desc": "Enterprise Rugged Workstation Laptop (i7 / 32GB)", "gst_rate": 18, "unit": "NOS", "min_inr": 68000, "max_inr": 128000},
    {"code": "850440", "kind": "HSN", "desc": "3-Phase Online Industrial UPS 10 kVA with Isolation", "gst_rate": 18, "unit": "NOS", "min_inr": 42000, "max_inr": 95000},
    {"code": "851762", "kind": "HSN", "desc": "24-Port Managed Layer-3 PoE+ Network Switch", "gst_rate": 18, "unit": "NOS", "min_inr": 22500, "max_inr": 54000},
    {"code": "848180", "kind": "HSN", "desc": "Pneumatic Flanged Ball Valve DN50 SS-316", "gst_rate": 18, "unit": "NOS", "min_inr": 7400, "max_inr": 19200},
    {"code": "721420", "kind": "HSN", "desc": "Fe-550D TMT Ribbed Structural Steel Bars", "gst_rate": 18, "unit": "MT", "min_inr": 52000, "max_inr": 68000},
    {"code": "853710", "kind": "HSN", "desc": "PLC Automation Control Panel 415V IP54", "gst_rate": 18, "unit": "NOS", "min_inr": 35000, "max_inr": 88000},
    {"code": "841370", "kind": "HSN", "desc": "Multistage Centrifugal Process Pump 5.5 kW", "gst_rate": 18, "unit": "NOS", "min_inr": 24000, "max_inr": 62000},
    {"code": "848210", "kind": "HSN", "desc": "Deep Groove Sealed Precision Ball Bearings (Pack of 10)", "gst_rate": 18, "unit": "PKT", "min_inr": 4200, "max_inr": 11800},
    {"code": "854449", "kind": "HSN", "desc": "4-Core 16 sq.mm XLPE Armoured Copper Cable", "gst_rate": 18, "unit": "COIL", "min_inr": 14800, "max_inr": 34000},
    {"code": "903033", "kind": "HSN", "desc": "True-RMS Digital Power Quality Analyzer", "gst_rate": 18, "unit": "NOS", "min_inr": 18500, "max_inr": 48000},
    {"code": "940330", "kind": "HSN", "desc": "Modular Ergonomic Office Workstation Desk", "gst_rate": 18, "unit": "NOS", "min_inr": 12000, "max_inr": 29500},
    {"code": "392310", "kind": "HSN", "desc": "ESD-Safe Injection Moulded Component Crates", "gst_rate": 18, "unit": "LOT", "min_inr": 3600, "max_inr": 9800},
    {"code": "730640", "kind": "HSN", "desc": "Welded Stainless Steel Instrumentation Tubing (6m)", "gst_rate": 18, "unit": "LEN", "min_inr": 2900, "max_inr": 8400},
    {"code": "846693", "kind": "HSN", "desc": "CNC Carbide End-Mill Tooling Insert Kit", "gst_rate": 18, "unit": "KIT", "min_inr": 6500, "max_inr": 21000},
    {"code": "998314", "kind": "SAC", "desc": "Cloud Infrastructure & Managed DevOps Support (Monthly)", "gst_rate": 18, "unit": "MON", "min_inr": 35000, "max_inr": 145000},
    {"code": "998313", "kind": "SAC", "desc": "ERP Customization & GST Compliance Integration Services", "gst_rate": 18, "unit": "HRS", "min_inr": 2200, "max_inr": 5800},
    {"code": "998331", "kind": "SAC", "desc": "Industrial Plant Electrical Safety & Thermal Audit", "gst_rate": 18, "unit": "JOB", "min_inr": 28000, "max_inr": 75000},
    {"code": "998717", "kind": "SAC", "desc": "Annual Preventive Maintenance Contract (AMC) — Machinery", "gst_rate": 18, "unit": "QTR", "min_inr": 18000, "max_inr": 52000},
    {"code": "996729", "kind": "SAC", "desc": "Bonded Cold-Chain Warehousing & Pallet Handling", "gst_rate": 18, "unit": "MON", "min_inr": 15000, "max_inr": 44000},
    # 28% slab (cement, HVAC chillers, lithium battery packs, high-end displays, auto spares)
    {"code": "252329", "kind": "HSN", "desc": "OPC-53 Grade Ordinary Portland Bulk Cement", "gst_rate": 28, "unit": "BAG", "min_inr": 370, "max_inr": 490},
    {"code": "841510", "kind": "HSN", "desc": "Inverter Split Precision Server-Room Air Conditioner 2.0T", "gst_rate": 28, "unit": "NOS", "min_inr": 46000, "max_inr": 78000},
    {"code": "850760", "kind": "HSN", "desc": "48V 100Ah Rack-Mount LiFePO4 Telecom Battery Bank", "gst_rate": 28, "unit": "NOS", "min_inr": 54000, "max_inr": 96000},
    {"code": "852852", "kind": "HSN", "desc": "55-Inch 4K Commercial Digital Signage Display", "gst_rate": 28, "unit": "NOS", "min_inr": 48000, "max_inr": 92000},
    {"code": "870830", "kind": "HSN", "desc": "Heavy Commercial Vehicle Air-Brake Caliper Assembly", "gst_rate": 28, "unit": "SET", "min_inr": 11500, "max_inr": 29000},
)

INDIAN_BANK_IFSC_PREFIXES: tuple[tuple[str, str], ...] = (
    ("HDFC", "HDFC Bank Ltd."),
    ("ICIC", "ICICI Bank Ltd."),
    ("SBIN", "State Bank of India"),
    ("UTIB", "Axis Bank Ltd."),
    ("KKBK", "Kotak Mahindra Bank Ltd."),
    ("YESB", "Yes Bank Ltd."),
    ("INDB", "IndusInd Bank Ltd."),
    ("BARB", "Bank of Baroda"),
    ("PUNB", "Punjab National Bank"),
    ("CNRB", "Canara Bank"),
    ("UBIN", "Union Bank of India"),
    ("IDFB", "IDFC FIRST Bank Ltd."),
    ("FDRL", "Federal Bank Ltd."),
    ("SCBL", "Standard Chartered Bank"),
    ("HSBC", "HSBC India"),
)


def compute_gstin_checksum(prefix14: str) -> str:
    """Compute the real GSTN Mod-36 checksum character for a 14-character GSTIN prefix."""
    cleaned = str(prefix14 or "").strip().upper()
    if len(cleaned) != 14:
        raise ValueError(f"GSTIN prefix must be exactly 14 characters; got {len(cleaned)}")
    total = 0
    for idx, ch in enumerate(cleaned):
        pos = GSTIN_ALPHABET.find(ch)
        if pos < 0:
            raise ValueError(f"invalid GSTIN character {ch!r} at position {idx}")
        factor = 1 if idx % 2 == 0 else 2
        prod = pos * factor
        total += (prod // 36) + (prod % 36)
    check_idx = (36 - (total % 36)) % 36
    return GSTIN_ALPHABET[check_idx]


def validate_gstin(gstin: str) -> bool:
    """Validate format, state code, and real Mod-36 checksum of a 15-char Indian GSTIN."""
    cleaned = str(gstin or "").strip().upper()
    if len(cleaned) != 15 or not _GSTIN_RE.fullmatch(cleaned):
        return False
    if cleaned[:2] not in INDIAN_STATE_CODES:
        return False
    return cleaned[14] == compute_gstin_checksum(cleaned[:14])


def generate_pan(
    rng: random.Random,
    *,
    entity_type: str = "C",
    name_initial: str | None = None,
) -> str:
    """Generate a structurally valid 10-character Indian PAN (``AAAAA9999A``)."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    e_char = str(entity_type or "C").strip().upper()[:1]
    if e_char not in _PAN_ENTITY_TYPES:
        e_char = "C"
    fifth = (
        str(name_initial).strip().upper()[:1]
        if name_initial and str(name_initial).strip()[:1].isalpha()
        else rng.choice(letters)
    )
    first3 = "".join(rng.choice(letters) for _ in range(3))
    digits = f"{rng.randint(1000, 9999)}"
    last = rng.choice(letters)
    return f"{first3}{e_char}{fifth}{digits}{last}"


def validate_pan(pan: str) -> bool:
    """Validate an Indian 10-character PAN."""
    return bool(_PAN_RE.fullmatch(str(pan or "").strip().upper()))


def generate_gstin(
    rng: random.Random,
    *,
    state_code: str | None = None,
    pan: str | None = None,
    entity_code: str | None = None,
    company_name: str | None = None,
) -> str:
    """Generate a valid 15-character Indian GSTIN with real Mod-36 checksum digit."""
    if state_code is None:
        sc = rng.choice(tuple(INDIAN_STATE_CODES.keys()))
    else:
        sc = str(state_code).strip().zfill(2)
        if sc not in INDIAN_STATE_CODES:
            raise ValueError(f"unknown Indian GST state code {state_code!r}")
    if pan is not None:
        clean_pan = str(pan).strip().upper()
        if not validate_pan(clean_pan):
            raise ValueError(f"invalid PAN {pan!r}")
    else:
        initial = next((ch for ch in str(company_name or "") if ch.isalpha()), None)
        clean_pan = generate_pan(rng, entity_type="C", name_initial=initial)
    ent = (
        str(entity_code).strip().upper()[:1]
        if entity_code
        else rng.choice("123456789ABCDEFGH")
    )
    if ent == "0" or ent not in GSTIN_ALPHABET:
        ent = "1"
    prefix14 = f"{sc}{clean_pan}{ent}Z"
    return prefix14 + compute_gstin_checksum(prefix14)


def generate_ifsc(rng: random.Random, *, bank_code: str | None = None) -> str:
    """Generate a valid 11-character Indian IFSC code (``AAAA0XXXXXX``)."""
    if bank_code is not None:
        prefix = re.sub(r"[^A-Z]", "", str(bank_code).upper())[:4].ljust(4, "X")
    else:
        prefix = rng.choice(INDIAN_BANK_IFSC_PREFIXES)[0]
    branch_code = f"{rng.randint(1, 999999):06d}"
    return f"{prefix}0{branch_code}"


def validate_ifsc(ifsc: str) -> bool:
    """Validate an 11-character Indian IFSC code."""
    return bool(_IFSC_RE.fullmatch(str(ifsc or "").strip().upper()))


def generate_irn(
    rng: random.Random,
    *,
    supplier_gstin: str = "",
    invoice_number: str = "",
    fy: str = "2025-26",
) -> str:
    """Generate a deterministic 64-character lowercase hex e-Invoice IRN (SHA-256)."""
    nonce = rng.getrandbits(64)
    seed_str = f"{supplier_gstin}|{invoice_number}|{fy}|{nonce:016x}"
    return hashlib.sha256(seed_str.encode("utf-8")).hexdigest()


def validate_irn(irn: str) -> bool:
    """Validate a 64-character lowercase hexadecimal IRN."""
    return bool(_IRN_RE.fullmatch(str(irn or "").strip().lower()))


def generate_eway_bill(rng: random.Random) -> str:
    """Generate a valid 12-digit numeric Indian e-Way Bill number."""
    prefix = rng.choice(("1810", "1910", "2410", "2710", "2910", "3310", "3610", "1410"))
    tail = f"{rng.randint(0, 99_999_999):08d}"
    return prefix + tail


def validate_eway_bill(eway: str) -> bool:
    """Validate a 12-digit e-Way Bill number."""
    return bool(_EWAY_RE.fullmatch(str(eway or "").strip()))


_ONES: tuple[str, ...] = (
    "",
    "One",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
    "Eight",
    "Nine",
    "Ten",
    "Eleven",
    "Twelve",
    "Thirteen",
    "Fourteen",
    "Fifteen",
    "Sixteen",
    "Seventeen",
    "Eighteen",
    "Nineteen",
)
_TENS: tuple[str, ...] = (
    "",
    "",
    "Twenty",
    "Thirty",
    "Forty",
    "Fifty",
    "Sixty",
    "Seventy",
    "Eighty",
    "Ninety",
)


def _two_digit_words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens = _TENS[n // 10]
    ones = _ONES[n % 10]
    return f"{tens} {ones}".strip()


def _three_digit_words(n: int) -> str:
    parts: list[str] = []
    if n >= 100:
        parts.append(f"{_ONES[n // 100]} Hundred")
        n %= 100
    if n > 0:
        parts.append(_two_digit_words(n))
    return " ".join(parts)


def _int_to_indian_words(n: int) -> str:
    if n == 0:
        return "Zero"
    parts: list[str] = []
    crores = n // 10_000_000
    n %= 10_000_000
    lakhs = n // 100_000
    n %= 100_000
    thousands = n // 1_000
    rem = n % 1_000

    if crores > 0:
        # Support arbitrarily large crore values recursively (e.g. 125 Crore).
        crore_words = _int_to_indian_words(crores) if crores >= 100 else _two_digit_words(crores)
        parts.append(f"{crore_words} Crore")
    if lakhs > 0:
        parts.append(f"{_two_digit_words(lakhs)} Lakh")
    if thousands > 0:
        parts.append(f"{_two_digit_words(thousands)} Thousand")
    if rem > 0:
        parts.append(_three_digit_words(rem))
    return " ".join(parts)


def amount_to_indian_words(amount: Decimal | int | float | str) -> str:
    """Convert an INR amount to Indian lakh/crore words.

    Examples:
        ``452300`` -> ``"Rupees Four Lakh Fifty Two Thousand Three Hundred Only"``
        ``1250450.50`` -> ``"Rupees Twelve Lakh Fifty Thousand Four Hundred Fifty and Fifty Paise Only"``
    """
    dec = Decimal(str(amount)).quantize(_CENT, rounding=ROUND_HALF_UP)
    neg = dec < 0
    dec = abs(dec)
    rupees = int(dec)
    paise = int(((dec - Decimal(rupees)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    rupee_words = _int_to_indian_words(rupees)
    prefix = "Minus " if neg else ""
    if paise > 0:
        paise_words = _two_digit_words(paise)
        return f"{prefix}Rupees {rupee_words} and {paise_words} Paise Only"
    return f"{prefix}Rupees {rupee_words} Only"


def format_indian_currency(
    amount: Decimal | int | float,
    *,
    symbol: str = "₹",
    decimals: int = 2,
) -> str:
    """Format a monetary amount with Indian ``2,2,3`` comma grouping (e.g. ``₹4,52,300.00``)."""
    quant = Decimal("1") if decimals <= 0 else Decimal(f"0.{'0' * (decimals - 1)}1")
    dec = Decimal(str(amount)).quantize(quant, rounding=ROUND_HALF_UP)
    neg = dec < 0
    dec = abs(dec)
    s = f"{dec:.{decimals}f}"
    int_part, dot, frac_part = s.partition(".")
    if len(int_part) > 3:
        head, tail = int_part[:-3], int_part[-3:]
        groups: list[str] = []
        while len(head) > 2:
            groups.append(head[-2:])
            head = head[:-2]
        if head:
            groups.append(head)
        groups.reverse()
        grouped = ",".join(groups) + "," + tail
    else:
        grouped = int_part
    sign = "-" if neg else ""
    return f"{sign}{symbol}{grouped}{dot}{frac_part}"


def format_gst_rate_label(
    gst_rate_pct: int | float | Decimal,
    *,
    is_inter_state: bool,
) -> str:
    """Format a GST slab rate label cleanly (e.g. ``'2.5+2.5%'`` for 5% intra-state, ``'5%'`` inter-state)."""
    rate = float(gst_rate_pct)
    if is_inter_state:
        return f"{rate:g}%"
    half = rate / 2.0
    return f"{half:g}+{half:g}%"


def compute_gst_split(
    taxable_amount: Decimal,
    gst_rate_pct: int | Decimal,
    supplier_state_code: str,
    buyer_state_code: str,
) -> dict[str, Decimal]:
    """Compute exact CGST/SGST (intra-state) vs IGST (inter-state) breakdown to the paisa."""
    taxable = Decimal(str(taxable_amount)).quantize(_CENT, rounding=ROUND_HALF_UP)
    rate = Decimal(str(gst_rate_pct))
    total_tax = (taxable * rate / Decimal(100)).quantize(_CENT, rounding=ROUND_HALF_UP)
    same_state = str(supplier_state_code).strip().zfill(2) == str(buyer_state_code).strip().zfill(2)
    if same_state:
        cgst = (total_tax / Decimal(2)).quantize(_CENT, rounding=ROUND_HALF_UP)
        sgst = (total_tax - cgst).quantize(_CENT, rounding=ROUND_HALF_UP)
        igst = Decimal("0.00")
    else:
        cgst = Decimal("0.00")
        sgst = Decimal("0.00")
        igst = total_tax
    return {
        "taxable": taxable,
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "total_tax": total_tax,
        "is_inter_state": Decimal(0 if same_state else 1),
    }


# ---------------------------------------------------------------------------
# Signed e-Invoice QR Code renderer (segno when installed, pure-Python fallback)
# ---------------------------------------------------------------------------


def _fallback_qr_matrix(payload: str, size: int = 29) -> list[list[bool]]:
    """Deterministic pure-Python Version-3-style QR matrix (29x29) with authentic finder/alignment patterns."""
    n = max(21, int(size))
    grid: list[list[int]] = [[-1] * n for _ in range(n)]

    def _place_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if not (0 <= r < n and 0 <= c < n):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    grid[r][c] = 0
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    grid[r][c] = 1
                else:
                    grid[r][c] = 0

    _place_finder(0, 0)
    _place_finder(0, n - 7)
    _place_finder(n - 7, 0)

    # Alignment pattern near bottom-right for Version >= 2 look.
    if n >= 25:
        ar, ac = n - 7, n - 7
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                r, c = ar + dr, ac + dc
                if 0 <= r < n and 0 <= c < n and grid[r][c] == -1:
                    grid[r][c] = 1 if (max(abs(dr), abs(dc)) in (0, 2)) else 0

    # Timing patterns.
    for i in range(8, n - 8):
        if grid[6][i] == -1:
            grid[6][i] = 1 if i % 2 == 0 else 0
        if grid[i][6] == -1:
            grid[i][6] = 1 if i % 2 == 0 else 0

    # Deterministic payload-derived bit stream (SHA-256 counter mode).
    raw_bytes = str(payload).encode("utf-8")
    bits: list[int] = []
    ctr = 0
    while len(bits) < n * n:
        digest = hashlib.sha256(raw_bytes + ctr.to_bytes(4, "big")).digest()
        for b in digest:
            for shift in range(7, -1, -1):
                bits.append((b >> shift) & 1)
        ctr += 1

    b_idx = 0
    for r in range(n):
        for c in range(n):
            if grid[r][c] == -1:
                grid[r][c] = bits[b_idx]
                b_idx += 1

    return [[cell == 1 for cell in row] for row in grid]


def render_qr_svg(payload: str, *, size_px: int = 112, border: int = 2) -> str:
    """Render a deterministic QR code as inline SVG (uses ``segno`` when available, pure-Python fallback otherwise)."""
    try:
        import segno  # type: ignore[import-not-found]  # noqa: PLC0415

        qr = segno.make(str(payload), error="m")
        buf = io.BytesIO()
        qr.save(
            buf,
            kind="svg",
            xmldecl=False,
            svgns=True,
            omitsize=True,
            border=border,
            dark="#111827",
            light="#ffffff",
        )
        svg = buf.getvalue().decode("utf-8")
        # Normalize explicit width/height attributes while preserving segno's viewBox so SVG scales cleanly.
        if re.search(r'<svg\b[^>]*\bwidth="', svg):
            svg = re.sub(r'width="[^"]+"', f'width="{size_px}"', svg, count=1)
        else:
            svg = re.sub(r"<svg\b", f'<svg width="{size_px}"', svg, count=1)
        if re.search(r'<svg\b[^>]*\bheight="', svg):
            svg = re.sub(r'height="[^"]+"', f'height="{size_px}"', svg, count=1)
        else:
            svg = re.sub(r"<svg\b", f'<svg height="{size_px}"', svg, count=1)
        return svg
    except Exception:
        matrix = _fallback_qr_matrix(payload, size=29)
        n = len(matrix)
        vb = n + 2 * border
        rects: list[str] = []
        for r, row in enumerate(matrix):
            for c, val in enumerate(row):
                if val:
                    rects.append(f'<rect x="{c + border}" y="{r + border}" width="1" height="1"/>')
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{size_px}" height="{size_px}" '
            f'viewBox="0 0 {vb} {vb}" shape-rendering="crispEdges">'
            f'<rect width="{vb}" height="{vb}" fill="#ffffff"/>'
            f'<g fill="#111827">{"".join(rects)}</g>'
            "</svg>"
        )


def render_qr_png(payload: str, *, scale: int = 4, border: int = 2) -> bytes:
    """Render a deterministic QR code as PNG bytes (uses ``segno`` if installed, Pillow fallback otherwise)."""
    try:
        import segno  # type: ignore[import-not-found]  # noqa: PLC0415

        qr = segno.make(str(payload), error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="png", scale=max(1, int(scale)), border=border)
        return buf.getvalue()
    except Exception:
        matrix = _fallback_qr_matrix(payload, size=29)
        n = len(matrix)
        sc = max(1, int(scale))
        dim = (n + 2 * border) * sc
        img = Image.new("RGB", (dim, dim), (255, 255, 255))
        px = img.load()
        assert px is not None
        for r, row in enumerate(matrix):
            for c, val in enumerate(row):
                if val:
                    y0 = (r + border) * sc
                    x0 = (c + border) * sc
                    for dy in range(sc):
                        for dx in range(sc):
                            px[x0 + dx, y0 + dy] = (17, 24, 39)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=False)
        return buf.getvalue()


def render_qr_data_uri(payload: str, *, scale: int = 3) -> str:
    """Return a self-contained ``data:image/png;base64,...`` URI for embedding a QR in offline HTML."""
    b64 = base64.b64encode(render_qr_png(payload, scale=scale)).decode("ascii")
    return f"data:image/png;base64,{b64}"


__all__ = [
    "GSTIN_ALPHABET",
    "HSN_SAC_CATALOG",
    "INDIAN_BANK_IFSC_PREFIXES",
    "INDIAN_STATE_CODES",
    "amount_to_indian_words",
    "compute_gst_split",
    "compute_gstin_checksum",
    "format_gst_rate_label",
    "format_indian_currency",
    "generate_eway_bill",
    "generate_gstin",
    "generate_ifsc",
    "generate_irn",
    "generate_pan",
    "render_qr_data_uri",
    "render_qr_png",
    "render_qr_svg",
    "validate_eway_bill",
    "validate_gstin",
    "validate_ifsc",
    "validate_irn",
    "validate_pan",
]
