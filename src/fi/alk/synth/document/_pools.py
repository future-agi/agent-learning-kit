"""Deterministic value pools and domain data generators for the Synthetic OCR & Document Factory.

Zero Faker, zero GPL/LGPL dependencies, 100% offline & stdlib-only.
All monetary arithmetic uses exact ``Decimal`` cents (``ROUND_HALF_UP``) so
invoices, receipts, tables, and bank statements reconcile mathematically to the cent.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .gst import (
    HSN_SAC_CATALOG,
    INDIAN_BANK_IFSC_PREFIXES,
    INDIAN_STATE_CODES,
    amount_to_indian_words,
    compute_gst_split,
    format_gst_rate_label,
    format_indian_currency,
    generate_eway_bill,
    generate_gstin,
    generate_ifsc,
    generate_irn,
    generate_pan,
)

DOCUMENT_FAMILIES: tuple[str, ...] = (
    "invoice",
    "receipt",
    "table",
    "kyc_form",
    "article",
    "bank_statement",
    "latex_sheet",
    "indic_letter",
    "lab_report",
)

INDIC_LANGUAGE_SCRIPTS: dict[str, tuple[str, str]] = {
    "hi": ("Deva", "Hindi"),
    "ta": ("Taml", "Tamil"),
    "bn": ("Beng", "Bengali"),
    "kn": ("Knda", "Kannada"),
    "te": ("Telu", "Telugu"),
    "gu": ("Gujr", "Gujarati"),
    "ml": ("Mlym", "Malayalam"),
    "pa": ("Guru", "Punjabi"),
}

_LANGUAGE_ALIASES: dict[str, str] = {
    "hi_in": "hi",
    "hin": "hi",
    "hindi": "hi",
    "devanagari": "hi",
    "ta_in": "ta",
    "tam": "ta",
    "tamil": "ta",
    "bn_in": "bn",
    "ben": "bn",
    "bengali": "bn",
    "kn_in": "kn",
    "kan": "kn",
    "kannada": "kn",
    "te_in": "te",
    "tel": "te",
    "telugu": "te",
    "gu_in": "gu",
    "guj": "gu",
    "gujarati": "gu",
    "ml_in": "ml",
    "mal": "ml",
    "malayalam": "ml",
    "pa_in": "pa",
    "pan": "pa",
    "punjabi": "pa",
    "gurmukhi": "pa",
    "en_us": "en",
    "en_gb": "en",
    "eng": "en",
    "english": "en",
}

SUPPORTED_SCHEMA_FIELD_TYPES: frozenset[str] = frozenset(
    {"string", "currency", "decimal", "date", "int", "bool"}
)

_SCHEMA_TYPE_ALIASES: dict[str, str] = {
    "number": "decimal",
    "float": "decimal",
    "double": "decimal",
    "numeric": "decimal",
    "integer": "int",
    "bigint": "int",
    "long": "int",
    "short": "int",
    "boolean": "bool",
    "str": "string",
    "text": "string",
    "varchar": "string",
    "char": "string",
    "array": "string",
    "list": "string",
    "object": "string",
    "datetime": "date",
    "timestamp": "date",
    "iso_date": "date",
    "money": "currency",
    "amount": "currency",
    "price": "currency",
}


def normalize_schema_field_type(raw_type: str | None) -> str:
    """Normalize JSON-Schema / Pydantic field type names to canonical verifier types."""
    key = str(raw_type or "string").strip().lower()
    if key in SUPPORTED_SCHEMA_FIELD_TYPES:
        return key
    return _SCHEMA_TYPE_ALIASES.get(key, "string")

_CENT = Decimal("0.01")


def normalize_language_code(lang: str | None) -> str:
    """Normalize language codes like ``hi_in`` or ``en_us`` to canonical short codes."""
    raw = str(lang or "en").strip().lower().replace("-", "_")
    if raw in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[raw]
    if raw in INDIC_LANGUAGE_SCRIPTS or raw == "en":
        return raw
    prefix = raw.split("_", 1)[0]
    if prefix in INDIC_LANGUAGE_SCRIPTS or prefix == "en":
        return prefix
    return raw or "en"


def script_for_language(lang: str | None) -> str:
    """Return ISO-15924 script code for a language code (defaults to ``Latn``)."""
    code = normalize_language_code(lang)
    if code in INDIC_LANGUAGE_SCRIPTS:
        return INDIC_LANGUAGE_SCRIPTS[code][0]
    return "Latn"


def is_indic_language(lang: str | None) -> bool:
    """Return True if ``lang`` maps to one of the 8 supported Indic languages."""
    return normalize_language_code(lang) in INDIC_LANGUAGE_SCRIPTS


def resolve_domain_families(domain: str) -> tuple[str, ...]:
    """Map a ``SynthSpec.domain`` string to one or more canonical document families."""
    key = domain.strip().lower().replace("-", "_").replace(" ", "_")
    if key in DOCUMENT_FAMILIES:
        return (key,)
    alias_map: dict[str, tuple[str, ...]] = {
        "mixed": DOCUMENT_FAMILIES,
        "all": DOCUMENT_FAMILIES,
        "general": DOCUMENT_FAMILIES,
        "document": DOCUMENT_FAMILIES,
        "documents": DOCUMENT_FAMILIES,
        "finance": ("invoice", "receipt", "bank_statement", "table"),
        "financial": ("invoice", "receipt", "bank_statement", "table"),
        "invoices": ("invoice",),
        "gst_invoice": ("invoice",),
        "gst": ("invoice",),
        "receipts": ("receipt",),
        "tables": ("table",),
        "kyc": ("kyc_form",),
        "form": ("kyc_form",),
        "forms": ("kyc_form",),
        "insurance": ("kyc_form",),
        "insurance_claim": ("kyc_form",),
        "customs": ("kyc_form",),
        "customs_form": ("kyc_form",),
        "medical": ("lab_report", "kyc_form"),
        "lab": ("lab_report",),
        "clinical_lab_report": ("lab_report",),
        "pathology": ("lab_report",),
        "articles": ("article",),
        "bank": ("bank_statement",),
        "statement": ("bank_statement",),
        "statements": ("bank_statement",),
        "latex": ("latex_sheet",),
        "math": ("latex_sheet",),
        "equations": ("latex_sheet",),
        "indic": ("indic_letter",),
        "multilingual": ("indic_letter",),
    }
    if key in alias_map:
        return alias_map[key]
    valid = sorted(set(DOCUMENT_FAMILIES) | set(alias_map.keys()))
    raise ValueError(f"unknown document domain {domain!r}; expected one of {tuple(valid)}")


# ---------------------------------------------------------------------------
# Curated synthetic entity & value pools (RFC 2606 / 555-01xx safe fiction)
# ---------------------------------------------------------------------------

CURRENCIES: tuple[tuple[str, str], ...] = (
    ("USD", "$"),
    ("EUR", "€"),
    ("GBP", "£"),
    ("INR", "₹"),
)

COMPANIES: tuple[dict[str, str], ...] = (
    {
        "name": "Northstar Precision Systems LLC",
        "street": "410 Harborview Parkway, Suite 320",
        "city_zip": "Seattle, WA 98101",
        "phone": "+1-206-555-0142",
        "email": "billing@northstar-precision.example",
        "tax_id": "US-91-4820193",
    },
    {
        "name": "Redwood Logistics & Freight Co.",
        "street": "825 Market Corridor, Floor 4",
        "city_zip": "Portland, OR 97204",
        "phone": "+1-503-555-0188",
        "email": "accounts@redwood-freight.example",
        "tax_id": "US-93-7104521",
    },
    {
        "name": "Meridian Cloud Infrastructure Inc.",
        "street": "1200 Innovation Drive, Bldg B",
        "city_zip": "Austin, TX 78701",
        "phone": "+1-512-555-0194",
        "email": "invoices@meridian-cloud.example",
        "tax_id": "US-74-3391820",
    },
    {
        "name": "Cobalt Analytical Instruments Ltd.",
        "street": "64 Station Road, Tech Quarter",
        "city_zip": "Cambridge, CB1 2JH",
        "phone": "+44-1223-555017",
        "email": "finance@cobalt-analytical.example",
        "tax_id": "GB-482-9910-44",
    },
    {
        "name": "Kaveri Industrial Components Pvt. Ltd.",
        "street": "18 Outer Ring Tech Park, Phase II",
        "city_zip": "Bengaluru, KA 560103",
        "phone": "+91-80-5550-0114",
        "email": "receivables@kaveri-components.example",
        "tax_id": "IN-29AABCK4821M1Z5",
    },
    {
        "name": "Vanguard Packaging & Supply Corp.",
        "street": "2950 Commerce Boulevard",
        "city_zip": "Chicago, IL 60607",
        "phone": "+1-312-555-0163",
        "email": "ar@vanguard-packaging.example",
        "tax_id": "US-36-5082144",
    },
    {
        "name": "Solstice Renewable Controls GmbH",
        "street": "Alsterufer 42, Kontorhaus West",
        "city_zip": "20354 Hamburg, DE",
        "phone": "+49-40-5550132",
        "email": "buchhaltung@solstice-controls.example",
        "tax_id": "DE-298-441-702",
    },
    {
        "name": "Bluebell Clinical Diagnostics Inc.",
        "street": "740 Beacon Medical Plaza",
        "city_zip": "Boston, MA 02115",
        "phone": "+1-617-555-0129",
        "email": "claims@bluebell-dx.example",
        "tax_id": "US-04-6192058",
    },
    {
        "name": "Aurelia Semiconductor Materials Inc.",
        "street": "3310 Orchard Way, Suite 110",
        "city_zip": "San Jose, CA 95134",
        "phone": "+1-408-555-0177",
        "email": "orders@aurelia-semi.example",
        "tax_id": "US-77-8401296",
    },
    {
        "name": "Granite Peak Engineering Partners",
        "street": "515 Sixteenth Street Mall",
        "city_zip": "Denver, CO 80202",
        "phone": "+1-303-555-0151",
        "email": "billing@granitepeak-eng.example",
        "tax_id": "US-84-2276419",
    },
    {
        "name": "Harborline Maritime Supplies Ltd.",
        "street": "14 Dockside Quay, Unit 9",
        "city_zip": "Bristol, BS1 4TR",
        "phone": "+44-117-555019",
        "email": "accounts@harborline-maritime.example",
        "tax_id": "GB-603-2241-18",
    },
    {
        "name": "Sahyadri Precision Optics Pvt. Ltd.",
        "street": "47 Hinjewadi Industrial Avenue",
        "city_zip": "Pune, MH 411057",
        "phone": "+91-20-5550-0182",
        "email": "billing@sahyadri-optics.example",
        "tax_id": "IN-27AADCS9132H1Z2",
    },
)


# ---------------------------------------------------------------------------
# Expanded (~10x) Indian & Global Entity, Location, Banking, Lab, & Form Pools
# ---------------------------------------------------------------------------

# 40+ Indian commercial hubs with authentic GST state codes and PIN codes.
INDIAN_LOCATIONS: tuple[dict[str, str], ...] = (
    {"city": "Mumbai", "state": "Maharashtra", "state_code": "27", "abbr": "MH", "pin": "400051", "area": "Bandra Kurla Complex"},
    {"city": "Pune", "state": "Maharashtra", "state_code": "27", "abbr": "MH", "pin": "411057", "area": "Hinjewadi Phase II"},
    {"city": "Nagpur", "state": "Maharashtra", "state_code": "27", "abbr": "MH", "pin": "440010", "area": "MIHAN SEZ Corridor"},
    {"city": "Nashik", "state": "Maharashtra", "state_code": "27", "abbr": "MH", "pin": "422010", "area": "Ambad MIDC Industrial Estate"},
    {"city": "Thane", "state": "Maharashtra", "state_code": "27", "abbr": "MH", "pin": "400604", "area": "Wagle Industrial Estate"},
    {"city": "Bengaluru", "state": "Karnataka", "state_code": "29", "abbr": "KA", "pin": "560103", "area": "Outer Ring Road, Bellandur"},
    {"city": "Bengaluru", "state": "Karnataka", "state_code": "29", "abbr": "KA", "pin": "560066", "area": "Whitefield EPIP Zone"},
    {"city": "Mysuru", "state": "Karnataka", "state_code": "29", "abbr": "KA", "pin": "570016", "area": "Hebbal Industrial Area"},
    {"city": "Mangaluru", "state": "Karnataka", "state_code": "29", "abbr": "KA", "pin": "575011", "area": "Baikampady Industrial Area"},
    {"city": "Hubballi", "state": "Karnataka", "state_code": "29", "abbr": "KA", "pin": "580030", "area": "Gokul Road Industrial Hub"},
    {"city": "New Delhi", "state": "Delhi", "state_code": "07", "abbr": "DL", "pin": "110020", "area": "Okhla Industrial Area Phase III"},
    {"city": "New Delhi", "state": "Delhi", "state_code": "07", "abbr": "DL", "pin": "110001", "area": "Connaught Place Inner Circle"},
    {"city": "Gurugram", "state": "Haryana", "state_code": "06", "abbr": "HR", "pin": "122002", "area": "DLF Cyber City Phase II"},
    {"city": "Faridabad", "state": "Haryana", "state_code": "06", "abbr": "HR", "pin": "121003", "area": "Sector 24 Industrial Area"},
    {"city": "Noida", "state": "Uttar Pradesh", "state_code": "09", "abbr": "UP", "pin": "201301", "area": "Sector 62 Institutional Area"},
    {"city": "Lucknow", "state": "Uttar Pradesh", "state_code": "09", "abbr": "UP", "pin": "226010", "area": "Gomti Nagar Vibhuti Khand"},
    {"city": "Kanpur", "state": "Uttar Pradesh", "state_code": "09", "abbr": "UP", "pin": "208012", "area": "Panki Industrial Site"},
    {"city": "Ahmedabad", "state": "Gujarat", "state_code": "24", "abbr": "GJ", "pin": "380054", "area": "SG Highway Corporate Park"},
    {"city": "Surat", "state": "Gujarat", "state_code": "24", "abbr": "GJ", "pin": "395007", "area": "Hazira Textile & Logistics Park"},
    {"city": "Vadodara", "state": "Gujarat", "state_code": "24", "abbr": "GJ", "pin": "390016", "area": "Makarpura GIDC Estate"},
    {"city": "Rajkot", "state": "Gujarat", "state_code": "24", "abbr": "GJ", "pin": "360004", "area": "Metoda GIDC Gate 2"},
    {"city": "Chennai", "state": "Tamil Nadu", "state_code": "33", "abbr": "TN", "pin": "600032", "area": "Guindy Industrial Estate"},
    {"city": "Chennai", "state": "Tamil Nadu", "state_code": "33", "abbr": "TN", "pin": "600113", "area": "Taramani OMR IT Corridor"},
    {"city": "Coimbatore", "state": "Tamil Nadu", "state_code": "33", "abbr": "TN", "pin": "641014", "area": "Peelamedu Precision Park"},
    {"city": "Madurai", "state": "Tamil Nadu", "state_code": "33", "abbr": "TN", "pin": "625020", "area": "Kappalur SIDCO Estate"},
    {"city": "Hosur", "state": "Tamil Nadu", "state_code": "33", "abbr": "TN", "pin": "635126", "area": "SIPCOT Phase I"},
    {"city": "Hyderabad", "state": "Telangana", "state_code": "36", "abbr": "TS", "pin": "500081", "area": "HITEC City Madhapur"},
    {"city": "Hyderabad", "state": "Telangana", "state_code": "36", "abbr": "TS", "pin": "500037", "area": "Balanagar Industrial Park"},
    {"city": "Warangal", "state": "Telangana", "state_code": "36", "abbr": "TS", "pin": "506002", "area": "Kazipet Logistics Zone"},
    {"city": "Kolkata", "state": "West Bengal", "state_code": "19", "abbr": "WB", "pin": "700091", "area": "Salt Lake Sector V"},
    {"city": "Howrah", "state": "West Bengal", "state_code": "19", "abbr": "WB", "pin": "711101", "area": "Jalan Industrial Complex"},
    {"city": "Jaipur", "state": "Rajasthan", "state_code": "08", "abbr": "RJ", "pin": "302022", "area": "Sitapura Industrial Area"},
    {"city": "Udaipur", "state": "Rajasthan", "state_code": "08", "abbr": "RJ", "pin": "313003", "area": "Madri RIICO Zone"},
    {"city": "Kochi", "state": "Kerala", "state_code": "32", "abbr": "KL", "pin": "682042", "area": "Infopark Kakkanad"},
    {"city": "Thiruvananthapuram", "state": "Kerala", "state_code": "32", "abbr": "KL", "pin": "695581", "area": "Technopark Phase I"},
    {"city": "Indore", "state": "Madhya Pradesh", "state_code": "23", "abbr": "MP", "pin": "452010", "area": "Pithampur Industrial Sector III"},
    {"city": "Bhopal", "state": "Madhya Pradesh", "state_code": "23", "abbr": "MP", "pin": "462023", "area": "Govindpura Industrial Area"},
    {"city": "Chandigarh", "state": "Chandigarh", "state_code": "04", "abbr": "CH", "pin": "160002", "area": "Industrial Area Phase I"},
    {"city": "Ludhiana", "state": "Punjab", "state_code": "03", "abbr": "PB", "pin": "141003", "area": "Focal Point Phase IV"},
    {"city": "Visakhapatnam", "state": "Andhra Pradesh", "state_code": "37", "abbr": "AP", "pin": "530012", "area": "Autonagar Industrial Park"},
    {"city": "Bhubaneswar", "state": "Odisha", "state_code": "21", "abbr": "OD", "pin": "751024", "area": "Infocity Chandaka Estate"},
    {"city": "Guwahati", "state": "Assam", "state_code": "18", "abbr": "AS", "pin": "781005", "area": "GS Road Commercial Plaza"},
    {"city": "Dehradun", "state": "Uttarakhand", "state_code": "05", "abbr": "UK", "pin": "248001", "area": "Selaqui SIDCUL Park"},
    {"city": "Panaji", "state": "Goa", "state_code": "30", "abbr": "GA", "pin": "403001", "area": "Verna Industrial Estate"},
)


def _build_expanded_indian_companies() -> tuple[dict[str, str], ...]:
    prefixes = (
        "Vindhya", "Deccan", "Malabar", "Godavari", "Narmada", "Satpura",
        "Coromandel", "Nilgiri", "Chambal", "Aravalli", "Konkan", "Kalinga",
        "Cauvery", "Tungabhadra", "Indus", "Saraswati", "Bharati", "Navratna",
        "Pragati", "Surya", "Shakti", "Kiran", "Triveni", "Shivalik",
        "Kaveri", "Sahyadri", "Meghna", "Nandini", "Vaibhav", "Aarav",
        "Daksh", "Eklavya", "Gaurav", "Harsha", "Ishaan", "Jayanth",
        "Kalpa", "Lakshmi", "Madhav", "Nikhil",
    )
    sectors = (
        "Precision Engineering", "Industrial Automation", "Logistics & Supply",
        "Electricals & Switchgear", "Polymer Packaging", "MedTech Systems",
        "Enterprise Infotech", "Solar Energy", "Steel & Alloys", "Pharma Labs",
        "Hydraulics & Valves", "Cold-Chain Infra", "Textile Mills", "Agro Equipments",
        "Optical Instruments", "Power Electronics", "CNC Tooling", "Chemical Works",
    )
    suffixes = ("Pvt. Ltd.", "Industries Ltd.", "Enterprises LLP", "Systems Pvt. Ltd.")
    rng = random.Random(20260418)
    items: list[dict[str, str]] = []
    for idx in range(96):
        pref = prefixes[idx % len(prefixes)]
        sec = sectors[(idx * 5 + idx // len(prefixes)) % len(sectors)]
        suf = suffixes[idx % len(suffixes)]
        loc = INDIAN_LOCATIONS[idx % len(INDIAN_LOCATIONS)]
        name = f"{pref} {sec} {suf}"
        slug = f"{pref.lower()}-{sec.split()[0].lower()}-{idx + 1}"
        pan = generate_pan(rng, entity_type="C", name_initial=pref[0])
        gstin = generate_gstin(rng, state_code=loc["state_code"], pan=pan, entity_code=str((idx % 9) + 1))
        plot_no = f"Plot {12 + (idx * 7) % 240}, {loc['area']}"
        items.append(
            {
                "name": name,
                "street": plot_no,
                "city": loc["city"],
                "state": loc["state"],
                "state_code": loc["state_code"],
                "pin": loc["pin"],
                "city_zip": f"{loc['city']}, {loc['abbr']} {loc['pin']}",
                "phone": f"+91-{rng.randint(20, 89)}-{rng.randint(2200, 7999)}-{rng.randint(1000, 9999)}",
                "email": f"accounts@{slug}.example",
                "tax_id": gstin,
                "gstin": gstin,
                "pan": pan,
            }
        )
    return tuple(items)


INDIAN_COMPANIES: tuple[dict[str, str], ...] = _build_expanded_indian_companies()
COMPANIES = COMPANIES + INDIAN_COMPANIES


def _build_expanded_people() -> tuple[dict[str, str], ...]:
    first_names = (
        "Aarav", "Vivaan", "Aditya", "Rohan", "Siddharth", "Karthik", "Pranav", "Vikram",
        "Nikhil", "Arjun", "Devansh", "Harsh", "Kunal", "Manish", "Rajesh", "Suresh",
        "Diya", "Ananya", "Kavya", "Meera", "Nandini", "Priya", "Rhea", "Shreya",
        "Tanvi", "Vidya", "Sneha", "Pooja", "Deepika", "Swati", "Neha", "Aishwarya",
        "Liam", "Noah", "Oliver", "Ethan", "Lucas", "Maya", "Sophia", "Zoe",
    )
    last_names = (
        "Sharma", "Verma", "Patel", "Reddy", "Nair", "Iyer", "Kulkarni", "Joshi",
        "Deshmukh", "Mehta", "Agarwal", "Chatterjee", "Banerjee", "Mukherjee", "Bhat", "Rao",
        "Menon", "Subramanian", "Krishnan", "Sinha", "Kapoor", "Malhotra", "Bansal", "Goyal",
        "Pillai", "Shetty", "Hegde", "Choudhary", "Mishra", "Tiwari",
    )
    occupations = (
        "Principal Systems Architect", "Chartered Accountant", "Senior Clinical Pathologist",
        "Supply Chain Director", "Treasury Operations Lead", "Embedded Firmware Engineer",
        "Plant Quality Manager", "Regulatory Compliance Officer", "Procurement Head",
        "Customs Clearing Specialist", "Healthcare Administrator", "Industrial Safety Auditor",
        "Quantitative Risk Analyst", "VP Manufacturing", "Tax Advisory Consultant",
        "Biomedical Instrumentation Lead",
    )
    rng = random.Random(20260419)
    expanded: list[dict[str, str]] = []
    for idx in range(96):
        fn = first_names[idx % len(first_names)]
        ln = last_names[(idx * 7 + idx // len(first_names)) % len(last_names)]
        loc = INDIAN_LOCATIONS[idx % len(INDIAN_LOCATIONS)]
        dob_dt = date(1968, 1, 1) + timedelta(days=rng.randint(0, 12800))
        pan = generate_pan(rng, entity_type="P", name_initial=ln[0])
        expanded.append(
            {
                "name": f"{fn} {ln}",
                "dob": dob_dt.isoformat(),
                "nationality": "Indian" if idx % 6 != 5 else rng.choice(("British", "American", "Singaporean", "Canadian")),
                "id_number": f"KYC-{rng.randint(1000, 9999)}-{rng.randint(1000, 9999)}",
                "pan": pan,
                "phone": f"+91-9{rng.randint(1, 9)}-{rng.randint(1000, 9999)}-{rng.randint(1000, 9999)}",
                "email": f"{fn.lower()}.{ln.lower()}{idx}@mail.example",
                "address": f"Flat {rng.randint(101, 1408)}, {loc['area']}, {loc['city']}, {loc['abbr']} {loc['pin']}",
                "occupation": occupations[idx % len(occupations)],
                "city": loc["city"],
                "state": loc["state"],
                "pin": loc["pin"],
            }
        )
    return tuple(expanded)


PEOPLE: tuple[dict[str, str], ...] = (
    {
        "name": "Ananya Deshmukh",
        "dob": "1989-04-17",
        "nationality": "Indian",
        "id_number": "KYC-8841-2910",
        "phone": "+91-98-5550-0121",
        "email": "ananya.deshmukh@mail.example",
        "address": "24 Indiranagar 12th Main, Bengaluru 560038",
        "occupation": "Principal Systems Architect",
    },
    {
        "name": "Marcus Holloway",
        "dob": "1984-11-03",
        "nationality": "American",
        "id_number": "IDN-4420-8193",
        "phone": "+1-415-555-0134",
        "email": "m.holloway@mail.example",
        "address": "718 Valencia Street, Apt 4B, San Francisco, CA 94110",
        "occupation": "Operations Director",
    },
    {
        "name": "Clara Lindholm",
        "dob": "1991-07-22",
        "nationality": "Swedish",
        "id_number": "EUR-7712-3048",
        "phone": "+46-8-5550148",
        "email": "clara.lindholm@mail.example",
        "address": "Sveavagen 94, 113 50 Stockholm",
        "occupation": "Quantitative Analyst",
    },
    {
        "name": "David Okafor",
        "dob": "1986-02-14",
        "nationality": "British",
        "id_number": "UKC-3198-5520",
        "phone": "+44-20-7946-0142",
        "email": "david.okafor@mail.example",
        "address": "31 Clerkenwell Green, London EC1R 0DU",
        "occupation": "Compliance Officer",
    },
    {
        "name": "Elena Rostova",
        "dob": "1993-09-09",
        "nationality": "Canadian",
        "id_number": "CAN-5510-7742",
        "phone": "+1-416-555-0192",
        "email": "elena.rostova@mail.example",
        "address": "208 King Street West, Toronto, ON M5H 3T9",
        "occupation": "Clinical Trial Coordinator",
    },
    {
        "name": "Kenji Takahashi",
        "dob": "1982-12-28",
        "nationality": "Japanese",
        "id_number": "JPN-6104-9831",
        "phone": "+81-3-5550-0164",
        "email": "k.takahashi@mail.example",
        "address": "2-14-8 Ebisu, Shibuya-ku, Tokyo 150-0013",
        "occupation": "Supply Chain Lead",
    },
    {
        "name": "Priya Subramanian",
        "dob": "1990-06-05",
        "nationality": "Indian",
        "id_number": "KYC-7305-4418",
        "phone": "+91-44-5550-0176",
        "email": "priya.subramanian@mail.example",
        "address": "11 Besant Avenue, Adyar, Chennai 600020",
        "occupation": "Treasury Manager",
    },
    {
        "name": "Mateo Alvarez",
        "dob": "1987-08-19",
        "nationality": "Mexican",
        "id_number": "MEX-2094-6615",
        "phone": "+52-55-5550-0155",
        "email": "mateo.alvarez@mail.example",
        "address": "Av. Reforma 412, Juarez, 06600 CDMX",
        "occupation": "Civil Structural Engineer",
    },
    {
        "name": "Hannah Weber",
        "dob": "1994-03-11",
        "nationality": "German",
        "id_number": "DEU-8941-1207",
        "phone": "+49-30-5550198",
        "email": "hannah.weber@mail.example",
        "address": "Torstrasse 118, 10119 Berlin",
        "occupation": "Product Risk Auditor",
    },
    {
        "name": "Samuel Mensah",
        "dob": "1985-10-30",
        "nationality": "Ghanaian",
        "id_number": "GHA-4719-3384",
        "phone": "+233-30-555-0140",
        "email": "samuel.mensah@mail.example",
        "address": "19 Cantonments Road, Osu, Accra",
        "occupation": "Logistics Controller",
    },
)
PEOPLE = PEOPLE + _build_expanded_people()

INVOICE_ITEMS: tuple[tuple[str, str, int, int], ...] = (
    ("SKU-1042", "Industrial Sensor Array Module", 14500, 48000),
    ("SKU-1188", "Managed GPU Compute Cluster (Monthly)", 32000, 125000),
    ("SKU-1205", "Thermal Calibration Probe Kit", 8500, 29000),
    ("SKU-1319", "Enterprise Security Audit Retainer", 45000, 150000),
    ("SKU-1450", "Optical Fiber Patch Harness 10m", 2400, 9600),
    ("SKU-1573", "Precision CNC Aluminum Enclosure", 6800, 22500),
    ("SKU-1604", "Cold-Chain Telemetry Logger", 11200, 34000),
    ("SKU-1721", "High-Voltage Surge Suppressor Unit", 9400, 27500),
    ("SKU-1844", "Automated QA Test Fixture Assembly", 21500, 76000),
    ("SKU-1960", "Dedicated Cloud Backup Storage (10 TB)", 15000, 42000),
    ("SKU-2031", "Multi-Channel DAQ Interface Board", 18900, 54000),
    ("SKU-2195", "Cleanroom Particulate Filter Pack", 5200, 16800),
    ("SKU-2248", "Annual SLA Support & On-Call Coverage", 38000, 95000),
    ("SKU-2377", "Field Technician Calibration Visit", 16500, 44000),
    ("SKU-2490", "Embedded Linux BSP Maintenance", 28000, 82000),
)


def _build_expanded_invoice_items() -> tuple[tuple[str, str, int, int], ...]:
    extra: list[tuple[str, str, int, int]] = []
    tiers = ("Standard", "Industrial", "Enterprise", "Heavy-Duty")
    for idx, entry in enumerate(HSN_SAC_CATALOG):
        base_lo = int(entry["min_inr"]) * 10
        base_hi = int(entry["max_inr"]) * 10
        for t_idx in range(3):
            sku = f"HSN-{entry['code']}-{t_idx + 1:02d}"
            tier = tiers[(idx + t_idx) % len(tiers)]
            desc = f"{entry['desc']} ({tier})"
            extra.append((sku, desc, max(500, base_lo), max(1500, base_hi)))
    return tuple(extra)


INVOICE_ITEMS = INVOICE_ITEMS + _build_expanded_invoice_items()

RECEIPT_MERCHANTS: tuple[dict[str, str], ...] = (
    {
        "name": "CEDAR STREET MARKET",
        "branch": "Store #104 - Downtown",
        "address": "422 Cedar St, Seattle WA 98101",
        "phone": "206-555-0118",
    },
    {
        "name": "COPPER KETTLE ROASTERS",
        "branch": "Cafe #019 - Westside",
        "address": "890 NW Couch St, Portland OR 97209",
        "phone": "503-555-0147",
    },
    {
        "name": "SUNRISE HARDWARE & TOOL",
        "branch": "Branch #042 - Eastgate",
        "address": "1510 Congress Ave, Austin TX 78701",
        "phone": "512-555-0166",
    },
    {
        "name": "GREENLEAF PHARMACY",
        "branch": "Unit #008 - Midtown",
        "address": "214 Boylston St, Boston MA 02116",
        "phone": "617-555-0190",
    },
    {
        "name": "CORNERSTONE OFFICE DEPOT",
        "branch": "Outlet #215 - Loop",
        "address": "308 W Monroe St, Chicago IL 60606",
        "phone": "312-555-0133",
    },
) + tuple(
    {
        "name": f"{brand} {kind}",
        "branch": f"Store #{110 + i:03d} - {INDIAN_LOCATIONS[i % len(INDIAN_LOCATIONS)]['city']}",
        "address": f"{INDIAN_LOCATIONS[i % len(INDIAN_LOCATIONS)]['area']}, {INDIAN_LOCATIONS[i % len(INDIAN_LOCATIONS)]['city']} {INDIAN_LOCATIONS[i % len(INDIAN_LOCATIONS)]['pin']}",
        "phone": f"+91-80-5550-{1200 + i:04d}",
    }
    for i, (brand, kind) in enumerate(
        (
            (b, k)
            for b in ("NILGIRIS", "SPENCERS", "NATURE BASKET", "RELIANCE FRESH", "MORE SUPERMARKET", "APOLLO PHARMACY", "MEDPLUS", "CROSSWORD", "CAFE COFFEE DAY", "THIRD WAVE")
            for k in ("MART", "EXPRESS", "SUPERSTORE", "OUTLET", "CORNER")
        )
    )
)

RECEIPT_ITEMS: tuple[tuple[str, int, int], ...] = (
    ("Organic Oat Milk 1L", 349, 599),
    ("Sourdough Country Loaf", 499, 749),
    ("Espresso Roast Beans 340g", 1199, 1699),
    ("Sparkling Mineral Water 6pk", 549, 899),
    ("Almond Butter Jar 450g", 799, 1249),
    ("Fresh Hass Avocados 3ct", 399, 649),
    ("Greek Plain Yogurt 500g", 449, 699),
    ("AA Alkaline Batteries 8pk", 699, 1099),
    ("Notebook A5 Ruled 120pg", 425, 850),
    ("Gel Ink Pens Black 4pk", 375, 695),
    ("USB-C Braided Cable 2m", 999, 1599),
    ("Microfiber Cleaning Cloths", 499, 799),
    ("Green Tea Matcha Tin", 899, 1450),
    ("Roasted Pistachios 250g", 649, 999),
) + tuple(
    (f"{item} ({sz})", lo, hi)
    for item, lo, hi in (
        ("Basmati Aged Rice", 499, 1199),
        ("Cold-Pressed Olive Oil", 899, 1899),
        ("Darjeeling First Flush Tea", 699, 1399),
        ("Whole Wheat Atta Flour", 399, 799),
        ("Filter Coffee Decoction", 449, 899),
        ("Wildflower Raw Honey", 599, 1299),
        ("Multigrain Protein Crackers", 325, 649),
        ("Dark Chocolate 70% Bar", 299, 599),
        ("Electrolyte Hydration Pack", 249, 499),
        ("Hand Sanitizer Gel", 199, 449),
        ("Vitamin C Chewable Tabs", 399, 749),
        ("Printer Paper A4 Pack", 549, 999),
        ("Sticky Notes Neon Cube", 299, 549),
        ("Whiteboard Markers 4ct", 425, 795),
        ("Stainless Water Bottle", 1199, 2199),
        ("Cotton Dish Towels 3pk", 599, 1099),
        ("Dishwasher Pods 24ct", 799, 1399),
        ("Laundry Detergent Liquid", 899, 1599),
        ("Herbal Shampoo Botanical", 649, 1199),
        ("Dental Floss Mint 2pk", 349, 599),
    )
    for sz in ("Regular", "Family", "Value", "Mini")
)

TAX_RATES_BPS: tuple[int, ...] = (500, 750, 825, 1000, 1200, 1500)
GST_SLAB_RATES_PCT: tuple[int, ...] = (0, 5, 12, 18, 28)
_POSITIVE_GST_SLAB_RATES_PCT: tuple[int, ...] = (5, 12, 18, 28)

_GST_SCHEMA_SIGNAL_KEYS: frozenset[str] = frozenset(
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
        "hsn",
        "hsn_code",
        "reverse_charge",
    }
)


def _normalize_indian_state_code(raw: str | int | None) -> str | None:
    """Normalize an Indian GST state code (e.g. '29', 29, 'KA', 'Karnataka') to 2-digit code."""
    if raw is None or isinstance(raw, bool):
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        padded = cleaned.zfill(2)
        if padded in INDIAN_STATE_CODES:
            return padded
        raise ValueError(f"unknown Indian GST state code {raw!r}")
    upper = cleaned.upper()
    for code, (name, abbr) in INDIAN_STATE_CODES.items():
        if upper == abbr.upper() or upper == name.upper():
            return code
    # Handle strings like "Karnataka (29)" or "KA(29)".
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if len(digits) in (1, 2):
        padded = digits.zfill(2)
        if padded in INDIAN_STATE_CODES:
            return padded
    raise ValueError(f"unknown Indian GST state code {raw!r}")


def _resolve_gst_state_pair(
    rng: random.Random,
    *,
    inter_state: bool | None = None,
    vendor_state_code: str | int | None = None,
    buyer_state_code: str | int | None = None,
    state_codes: Sequence[str | int] | Mapping[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Select valid Indian supplier & buyer companies honoring state_codes and intra/inter-state."""
    v_sc = _normalize_indian_state_code(vendor_state_code)
    b_sc = _normalize_indian_state_code(buyer_state_code)

    if state_codes is not None:
        if isinstance(state_codes, Mapping):
            if v_sc is None:
                v_sc = _normalize_indian_state_code(
                    state_codes.get("vendor")
                    or state_codes.get("supplier")
                    or state_codes.get("vendor_state_code")
                    or state_codes.get("supplier_state_code")
                )
            if b_sc is None:
                b_sc = _normalize_indian_state_code(
                    state_codes.get("buyer")
                    or state_codes.get("recipient")
                    or state_codes.get("buyer_state_code")
                )
        elif isinstance(state_codes, Sequence) and not isinstance(state_codes, (str, bytes)):
            parsed_codes = [_normalize_indian_state_code(c) for c in state_codes if c is not None]
            parsed_codes = [c for c in parsed_codes if c is not None]
            if len(parsed_codes) == 1:
                if v_sc is None:
                    v_sc = parsed_codes[0]
                if b_sc is None and inter_state is False:
                    b_sc = parsed_codes[0]
            elif len(parsed_codes) >= 2:
                if v_sc is None:
                    v_sc = parsed_codes[0]
                if b_sc is None:
                    b_sc = parsed_codes[1]

    if inter_state is False:
        if v_sc is not None and b_sc is None:
            b_sc = v_sc
        elif b_sc is not None and v_sc is None:
            v_sc = b_sc
        elif v_sc is not None and b_sc is not None and v_sc != b_sc:
            # Explicit intra-state regime takes precedence: align buyer to supplier state.
            b_sc = v_sc

    def _pick_or_synthesize_company(
        target_sc: str | None,
        *,
        exclude_name: str | None = None,
        exclude_state_code: str | None = None,
    ) -> dict[str, str]:
        if target_sc is not None:
            pool = [
                c
                for c in INDIAN_COMPANIES
                if c["state_code"] == target_sc and c["name"] != exclude_name
            ]
            if pool:
                return dict(rng.choice(pool))
            # Synthesize a deterministic Indian company in target_sc with valid Mod-36 GSTIN.
            base_candidates = [c for c in INDIAN_COMPANIES if c["name"] != exclude_name]
            base = dict(rng.choice(base_candidates or INDIAN_COMPANIES))
            state_name, state_abbr = INDIAN_STATE_CODES[target_sc]
            pan = generate_pan(rng, entity_type="C", name_initial=base["name"][:1])
            gstin = generate_gstin(rng, state_code=target_sc, pan=pan)
            pin_prefix = f"{max(11, min(85, int(target_sc) + 10)):02d}"
            pin = f"{pin_prefix}{rng.randint(1000, 9999)}"
            base["state"] = state_name
            base["state_code"] = target_sc
            base["city"] = state_name
            base["pin"] = pin
            base["city_zip"] = f"{state_name}, {state_abbr} {pin}"
            base["pan"] = pan
            base["gstin"] = gstin
            base["tax_id"] = gstin
            return base

        pool = [
            c
            for c in INDIAN_COMPANIES
            if c["name"] != exclude_name
            and (exclude_state_code is None or c["state_code"] != exclude_state_code)
        ]
        return dict(rng.choice(pool or INDIAN_COMPANIES))

    if v_sc is not None:
        supplier = _pick_or_synthesize_company(v_sc)
    elif inter_state is False:
        # Prefer states with >= 2 companies in INDIAN_COMPANIES for authentic intra-state pairs.
        counts: dict[str, int] = {}
        for comp in INDIAN_COMPANIES:
            counts[comp["state_code"]] = counts.get(comp["state_code"], 0) + 1
        multi_state_cos = [c for c in INDIAN_COMPANIES if counts.get(c["state_code"], 0) >= 2]
        supplier = dict(rng.choice(multi_state_cos or INDIAN_COMPANIES))
    else:
        supplier = dict(rng.choice(INDIAN_COMPANIES))

    if b_sc is not None:
        if inter_state is True and b_sc == supplier["state_code"]:
            buyer = _pick_or_synthesize_company(
                None, exclude_name=supplier["name"], exclude_state_code=supplier["state_code"]
            )
        else:
            buyer = _pick_or_synthesize_company(b_sc, exclude_name=supplier["name"])
    elif inter_state is False:
        buyer = _pick_or_synthesize_company(
            supplier["state_code"], exclude_name=supplier["name"]
        )
    elif inter_state is True:
        buyer = _pick_or_synthesize_company(
            None, exclude_name=supplier["name"], exclude_state_code=supplier["state_code"]
        )
    else:
        buyer = _pick_or_synthesize_company(None, exclude_name=supplier["name"])

    return supplier, buyer

BANK_NAMES: tuple[dict[str, str], ...] = (
    {
        "name": "First Meridian Commercial Bank",
        "branch": "Corporate Treasury Division",
        "routing": "021000021",
        "address": "100 Financial Center Plaza, New York, NY 10005",
    },
    {
        "name": "Pacific Crest Business Bank",
        "branch": "Commercial Operations Center",
        "routing": "121000358",
        "address": "550 California St, San Francisco, CA 94104",
    },
    {
        "name": "Thames Valley Clearing Bank",
        "branch": "Enterprise Accounts Desk",
        "routing": "40-05-15",
        "address": "18 Bishopsgate, London EC2N 4BQ",
    },
)


def _build_expanded_banks() -> tuple[dict[str, str], ...]:
    rng = random.Random(20260420)
    out: list[dict[str, str]] = []
    for idx in range(36):
        b_code, b_name = INDIAN_BANK_IFSC_PREFIXES[idx % len(INDIAN_BANK_IFSC_PREFIXES)]
        loc = INDIAN_LOCATIONS[idx % len(INDIAN_LOCATIONS)]
        ifsc = generate_ifsc(rng, bank_code=b_code)
        micr = f"{loc['pin'][:3]}{rng.randint(100, 999)}{rng.randint(100, 999)}"
        out.append(
            {
                "name": b_name,
                "branch": f"{loc['city']} {loc['area'].split(',')[0]} Branch",
                "routing": ifsc,
                "ifsc": ifsc,
                "micr": micr,
                "address": f"{loc['area']}, {loc['city']}, {loc['state']} {loc['pin']}",
                "city": loc["city"],
                "state": loc["state"],
                "state_code": loc["state_code"],
            }
        )
    return tuple(out)


INDIAN_BANKS: tuple[dict[str, str], ...] = _build_expanded_banks()
BANK_NAMES = BANK_NAMES + INDIAN_BANKS

BANK_CREDITS: tuple[str, ...] = (
    "ACH Client Settlement - Northstar",
    "Wire Transfer - Quarterly Milestone",
    "Merchant Card Batch Deposit",
    "Treasury Interest Credit",
    "Vendor Rebate Credit Memo",
    "Customer Invoice Settlement",
    "NEFT CR - Vindhya Precision Engg",
    "RTGS CR - Deccan Industrial Systems",
    "IMPS CR - Customer Advance Receipt",
    "UPI CR - Retail Trade Collection",
    "ECS CR - Dividend Payout Credit",
    "NEFT CR - Export Remittance Realization",
    "RTGS CR - Annual AMC Renewal Settlement",
    "IMPS CR - Dealer Margin Deposit",
    "NEFT CR - GST Input Refund Credit",
    "CHQ DEP - Outstation Clearing Realized",
    "UPI CR - Distributor Settlement",
    "RTGS CR - Project Milestone Tranche II",
    "NEFT CR - Security Deposit Refund",
    "IMPS CR - Scrap Material Realization",
    "POS Settlement Batch Credit",
    "FD Maturity Interest Credit",
    "NEFT CR - Insurance Claim Reimbursement",
    "RTGS CR - Bulk Supply Contract Advance",
    "UPI CR - Walk-In Sales Collection",
)

BANK_DEBITS: tuple[str, ...] = (
    "Cloud Compute Infrastructure Fee",
    "Commercial Office Lease Autopay",
    "Payroll Disbursement Batch",
    "Freight & Customs Clearing",
    "Enterprise Software Subscription",
    "Municipal Utility & Fiber Service",
    "Equipment Calibration Invoice",
    "NEFT DR - Raw Material Supplier Payout",
    "RTGS DR - Capital Machinery Installment",
    "IMPS DR - Logistics Fleet Settlement",
    "UPI DR - Petty Cash Office Supplies",
    "ACH DR - Monthly Commercial Rent",
    "GST PMT - Electronic Cash Ledger Challan",
    "TDS PMT - Section 194C/194J Remittance",
    "PF & ESIC Statutory Challan Payment",
    "CHQ PAID - Vendor Clearing Cheque",
    "NEFT DR - Industrial Electricity Tariff",
    "IMPS DR - Courier & Express Freight",
    "UPI DR - Travel & Hotel Reimbursement",
    "RTGS DR - Customs Duty ICEGATE Challan",
    "NEFT DR - Annual Insurance Premium",
    "IMPS DR - Warehouse Cold Storage Fee",
    "ATM/CMS Cash Withdrawal - Imprest",
    "NEFT DR - Legal & Audit Retainer Fee",
    "UPI DR - Broadband & Leased Line",
    "RTGS DR - Steel Bar Vendor Settlement",
    "NEFT DR - Packaging Material Invoice",
    "Bank Guarantee Commission & Charges",
)


# ---------------------------------------------------------------------------
# Clinical Pathology Lab Analyte Catalog (60 analytes across 9 panels)
# ---------------------------------------------------------------------------

LAB_ANALYTE_CATALOG: tuple[dict[str, Any], ...] = (
    # Panel 1: Complete Blood Count (CBC)
    {"code": "HB", "name": "Haemoglobin (Hb)", "panel": "Complete Blood Count (CBC)", "unit": "g/dL", "lo": 12.0, "hi": 16.5, "dec": 1},
    {"code": "RBC", "name": "Total RBC Count", "panel": "Complete Blood Count (CBC)", "unit": "10^6/uL", "lo": 4.2, "hi": 5.8, "dec": 2},
    {"code": "PCV", "name": "Packed Cell Volume (Hematocrit)", "panel": "Complete Blood Count (CBC)", "unit": "%", "lo": 36.0, "hi": 49.0, "dec": 1},
    {"code": "MCV", "name": "Mean Corpuscular Volume (MCV)", "panel": "Complete Blood Count (CBC)", "unit": "fL", "lo": 80.0, "hi": 98.0, "dec": 1},
    {"code": "MCH", "name": "Mean Corpuscular Haemoglobin (MCH)", "panel": "Complete Blood Count (CBC)", "unit": "pg", "lo": 27.0, "hi": 33.0, "dec": 1},
    {"code": "MCHC", "name": "Mean Corpuscular Hb Conc. (MCHC)", "panel": "Complete Blood Count (CBC)", "unit": "g/dL", "lo": 32.0, "hi": 36.0, "dec": 1},
    {"code": "RDW", "name": "Red Cell Distribution Width (RDW-CV)", "panel": "Complete Blood Count (CBC)", "unit": "%", "lo": 11.5, "hi": 14.5, "dec": 1},
    {"code": "WBC", "name": "Total Leucocyte Count (WBC)", "panel": "Complete Blood Count (CBC)", "unit": "10^3/uL", "lo": 4.0, "hi": 11.0, "dec": 2},
    {"code": "NEUT", "name": "Neutrophils", "panel": "Complete Blood Count (CBC)", "unit": "%", "lo": 40.0, "hi": 75.0, "dec": 1},
    {"code": "LYMPH", "name": "Lymphocytes", "panel": "Complete Blood Count (CBC)", "unit": "%", "lo": 20.0, "hi": 45.0, "dec": 1},
    {"code": "MONO", "name": "Monocytes", "panel": "Complete Blood Count (CBC)", "unit": "%", "lo": 2.0, "hi": 10.0, "dec": 1},
    {"code": "EOS", "name": "Eosinophils", "panel": "Complete Blood Count (CBC)", "unit": "%", "lo": 1.0, "hi": 6.0, "dec": 1},
    {"code": "BASO", "name": "Basophils", "panel": "Complete Blood Count (CBC)", "unit": "%", "lo": 0.0, "hi": 2.0, "dec": 1},
    {"code": "PLT", "name": "Platelet Count", "panel": "Complete Blood Count (CBC)", "unit": "10^3/uL", "lo": 150.0, "hi": 450.0, "dec": 0},
    {"code": "MPV", "name": "Mean Platelet Volume (MPV)", "panel": "Complete Blood Count (CBC)", "unit": "fL", "lo": 7.5, "hi": 11.5, "dec": 1},
    {"code": "ESR", "name": "Erythrocyte Sedimentation Rate (ESR)", "panel": "Complete Blood Count (CBC)", "unit": "mm/hr", "lo": 0.0, "hi": 20.0, "dec": 0},
    # Panel 2: Liver Function Test (LFT)
    {"code": "TBIL", "name": "Bilirubin Total", "panel": "Liver Function Test (LFT)", "unit": "mg/dL", "lo": 0.2, "hi": 1.2, "dec": 2},
    {"code": "DBIL", "name": "Bilirubin Direct (Conjugated)", "panel": "Liver Function Test (LFT)", "unit": "mg/dL", "lo": 0.0, "hi": 0.3, "dec": 2},
    {"code": "IBIL", "name": "Bilirubin Indirect", "panel": "Liver Function Test (LFT)", "unit": "mg/dL", "lo": 0.1, "hi": 0.9, "dec": 2},
    {"code": "SGOT", "name": "AST (SGOT)", "panel": "Liver Function Test (LFT)", "unit": "U/L", "lo": 10.0, "hi": 40.0, "dec": 1},
    {"code": "SGPT", "name": "ALT (SGPT)", "panel": "Liver Function Test (LFT)", "unit": "U/L", "lo": 7.0, "hi": 45.0, "dec": 1},
    {"code": "ALP", "name": "Alkaline Phosphatase (ALP)", "panel": "Liver Function Test (LFT)", "unit": "U/L", "lo": 44.0, "hi": 147.0, "dec": 1},
    {"code": "GGT", "name": "Gamma-Glutamyl Transferase (GGT)", "panel": "Liver Function Test (LFT)", "unit": "U/L", "lo": 8.0, "hi": 61.0, "dec": 1},
    {"code": "TPROT", "name": "Total Protein", "panel": "Liver Function Test (LFT)", "unit": "g/dL", "lo": 6.4, "hi": 8.3, "dec": 2},
    {"code": "ALB", "name": "Serum Albumin", "panel": "Liver Function Test (LFT)", "unit": "g/dL", "lo": 3.5, "hi": 5.2, "dec": 2},
    {"code": "GLOB", "name": "Serum Globulin", "panel": "Liver Function Test (LFT)", "unit": "g/dL", "lo": 2.3, "hi": 3.5, "dec": 2},
    # Panel 3: Kidney / Renal Function Test (KFT)
    {"code": "UREA", "name": "Blood Urea", "panel": "Kidney Function Test (KFT)", "unit": "mg/dL", "lo": 15.0, "hi": 40.0, "dec": 1},
    {"code": "BUN", "name": "Blood Urea Nitrogen (BUN)", "panel": "Kidney Function Test (KFT)", "unit": "mg/dL", "lo": 7.0, "hi": 20.0, "dec": 1},
    {"code": "CREAT", "name": "Serum Creatinine", "panel": "Kidney Function Test (KFT)", "unit": "mg/dL", "lo": 0.6, "hi": 1.3, "dec": 2},
    {"code": "URIC", "name": "Serum Uric Acid", "panel": "Kidney Function Test (KFT)", "unit": "mg/dL", "lo": 3.4, "hi": 7.0, "dec": 2},
    {"code": "EGFR", "name": "Estimated GFR (CKD-EPI)", "panel": "Kidney Function Test (KFT)", "unit": "mL/min", "lo": 90.0, "hi": 140.0, "dec": 0},
    {"code": "CALC", "name": "Serum Calcium (Total)", "panel": "Kidney Function Test (KFT)", "unit": "mg/dL", "lo": 8.6, "hi": 10.2, "dec": 2},
    {"code": "PHOS", "name": "Serum Phosphorus", "panel": "Kidney Function Test (KFT)", "unit": "mg/dL", "lo": 2.5, "hi": 4.5, "dec": 2},
    # Panel 4: Lipid Profile
    {"code": "TCHOL", "name": "Total Cholesterol", "panel": "Lipid Profile", "unit": "mg/dL", "lo": 120.0, "hi": 200.0, "dec": 0},
    {"code": "TRIG", "name": "Serum Triglycerides", "panel": "Lipid Profile", "unit": "mg/dL", "lo": 40.0, "hi": 150.0, "dec": 0},
    {"code": "HDL", "name": "HDL Cholesterol (Direct)", "panel": "Lipid Profile", "unit": "mg/dL", "lo": 40.0, "hi": 80.0, "dec": 0},
    {"code": "LDL", "name": "LDL Cholesterol (Calculated)", "panel": "Lipid Profile", "unit": "mg/dL", "lo": 50.0, "hi": 100.0, "dec": 0},
    {"code": "VLDL", "name": "VLDL Cholesterol", "panel": "Lipid Profile", "unit": "mg/dL", "lo": 8.0, "hi": 30.0, "dec": 1},
    {"code": "NHDL", "name": "Non-HDL Cholesterol", "panel": "Lipid Profile", "unit": "mg/dL", "lo": 70.0, "hi": 130.0, "dec": 0},
    {"code": "CHOL_R", "name": "Total Chol / HDL Ratio", "panel": "Lipid Profile", "unit": "ratio", "lo": 2.0, "hi": 4.5, "dec": 2},
    # Panel 5: Thyroid Function Panel
    {"code": "T3", "name": "Total Triiodothyronine (T3)", "panel": "Thyroid Function Panel", "unit": "ng/dL", "lo": 80.0, "hi": 200.0, "dec": 1},
    {"code": "T4", "name": "Total Thyroxine (T4)", "panel": "Thyroid Function Panel", "unit": "ug/dL", "lo": 5.1, "hi": 14.1, "dec": 2},
    {"code": "TSH", "name": "Thyroid Stimulating Hormone (TSH)", "panel": "Thyroid Function Panel", "unit": "mIU/L", "lo": 0.4, "hi": 4.2, "dec": 2},
    {"code": "FT3", "name": "Free T3 (FT3)", "panel": "Thyroid Function Panel", "unit": "pg/mL", "lo": 2.3, "hi": 4.2, "dec": 2},
    {"code": "FT4", "name": "Free T4 (FT4)", "panel": "Thyroid Function Panel", "unit": "ng/dL", "lo": 0.8, "hi": 1.8, "dec": 2},
    # Panel 6: Glycaemic & Metabolic
    {"code": "FBS", "name": "Fasting Plasma Glucose", "panel": "Glycaemic & Metabolic Panel", "unit": "mg/dL", "lo": 70.0, "hi": 99.0, "dec": 0},
    {"code": "PPBS", "name": "Post-Prandial Glucose (2 hr)", "panel": "Glycaemic & Metabolic Panel", "unit": "mg/dL", "lo": 70.0, "hi": 140.0, "dec": 0},
    {"code": "HBA1C", "name": "Glycosylated Haemoglobin (HbA1c)", "panel": "Glycaemic & Metabolic Panel", "unit": "%", "lo": 4.0, "hi": 5.6, "dec": 1},
    {"code": "EAG", "name": "Estimated Average Glucose (eAG)", "panel": "Glycaemic & Metabolic Panel", "unit": "mg/dL", "lo": 70.0, "hi": 114.0, "dec": 0},
    {"code": "INSUL", "name": "Fasting Serum Insulin", "panel": "Glycaemic & Metabolic Panel", "unit": "uIU/mL", "lo": 2.6, "hi": 24.9, "dec": 1},
    # Panel 7: Serum Electrolytes
    {"code": "NA", "name": "Serum Sodium (Na+)", "panel": "Serum Electrolytes", "unit": "mmol/L", "lo": 136.0, "hi": 145.0, "dec": 1},
    {"code": "K", "name": "Serum Potassium (K+)", "panel": "Serum Electrolytes", "unit": "mmol/L", "lo": 3.5, "hi": 5.1, "dec": 2},
    {"code": "CL", "name": "Serum Chloride (Cl-)", "panel": "Serum Electrolytes", "unit": "mmol/L", "lo": 98.0, "hi": 107.0, "dec": 1},
    {"code": "HCO3", "name": "Serum Bicarbonate (HCO3-)", "panel": "Serum Electrolytes", "unit": "mmol/L", "lo": 22.0, "hi": 29.0, "dec": 1},
    # Panel 8: Iron & Vitamin Studies
    {"code": "IRON", "name": "Serum Iron", "panel": "Iron & Vitamin Studies", "unit": "ug/dL", "lo": 50.0, "hi": 170.0, "dec": 0},
    {"code": "TIBC", "name": "Total Iron Binding Capacity (TIBC)", "panel": "Iron & Vitamin Studies", "unit": "ug/dL", "lo": 250.0, "hi": 450.0, "dec": 0},
    {"code": "FERR", "name": "Serum Ferritin", "panel": "Iron & Vitamin Studies", "unit": "ng/mL", "lo": 20.0, "hi": 250.0, "dec": 1},
    {"code": "VITD", "name": "25-OH Vitamin D (Total)", "panel": "Iron & Vitamin Studies", "unit": "ng/mL", "lo": 30.0, "hi": 100.0, "dec": 1},
    {"code": "VITB12", "name": "Vitamin B12 (Cyanocobalamin)", "panel": "Iron & Vitamin Studies", "unit": "pg/mL", "lo": 211.0, "hi": 911.0, "dec": 0},
    {"code": "CRP", "name": "C-Reactive Protein (hs-CRP)", "panel": "Inflammatory & Cardiac Markers", "unit": "mg/L", "lo": 0.0, "hi": 3.0, "dec": 2},
)

DIAGNOSTIC_LABS: tuple[dict[str, str], ...] = (
    {"name": "Apollo Spectra Clinical Diagnostics", "nabl": "MC-2148", "address": "18 Indiranagar 100ft Rd, Bengaluru 560038", "pathologist": "Dr. Meenakshi Sundaram, MD (Pathology)", "reg_no": "KMC-48219"},
    {"name": "Metropolis Reference Pathology Lab", "nabl": "MC-3092", "address": "240 Worli Sea Face, Mumbai 400030", "pathologist": "Dr. Rajeshwar Deshpande, MD (Pathology)", "reg_no": "MMC-61042"},
    {"name": "SRL Precision Reference Diagnostics", "nabl": "MC-1874", "address": "Sector 18 Institutional Hub, Gurugram 122015", "pathologist": "Dr. Kavita Malhotra, MD (Clinical Biochem)", "reg_no": "DMC-52910"},
    {"name": "Dr. Lal Central Reference Laboratory", "nabl": "MC-2510", "address": "Rohini Sector 18, New Delhi 110085", "pathologist": "Dr. Arvind Kulkarni, MD (Pathology)", "reg_no": "DMC-44781"},
    {"name": "Vijaya Medical & Diagnostic Centre", "nabl": "MC-3411", "address": "3-6-16 Himayatnagar, Hyderabad 500029", "pathologist": "Dr. Padmavathi Reddy, MD (Pathology)", "reg_no": "TSMC-39104"},
    {"name": "Neuberg Anand Clinical Laboratories", "nabl": "MC-2905", "address": "54 Bowring Hospital Rd, Bengaluru 560001", "pathologist": "Dr. Subhashini Nair, MD (Hematology)", "reg_no": "KMC-51822"},
)

INSURANCE_COMPANIES: tuple[dict[str, str], ...] = (
    {"name": "Star Health & Allied Insurance Co. Ltd.", "irdai": "129", "tpa": "MediAssist India TPA Pvt. Ltd."},
    {"name": "HDFC ERGO General Insurance Co. Ltd.", "irdai": "146", "tpa": "Vidal Health Insurance TPA"},
    {"name": "ICICI Lombard General Insurance Co. Ltd.", "irdai": "115", "tpa": "FHPL Health Services TPA"},
    {"name": "Niva Bupa Health Insurance Co. Ltd.", "irdai": "145", "tpa": "Paramount Health Services TPA"},
    {"name": "New India Assurance Co. Ltd.", "irdai": "190", "tpa": "MDIndia Health Insurance TPA"},
    {"name": "Bajaj Allianz General Insurance Co. Ltd.", "irdai": "113", "tpa": "Heritage Health TPA Pvt. Ltd."},
)

CUSTOMS_PORTS: tuple[tuple[str, str, str], ...] = (
    ("INNSA1", "Nhava Sheva (JNPT), Mumbai", "Sea"),
    ("INMAA1", "Chennai Sea Port", "Sea"),
    ("INDEL4", "IGI Airport Air Cargo, New Delhi", "Air"),
    ("INBLR4", "Kempegowda Air Cargo, Bengaluru", "Air"),
    ("INBOM4", "Sahar Air Cargo Complex, Mumbai", "Air"),
    ("INMUN1", "Mundra Port SEZ, Gujarat", "Sea"),
    ("INCCU1", "Kolkata Haldia Dock Complex", "Sea"),
    ("INCOK1", "Cochin Port Trust, Kerala", "Sea"),
)

TABLE_SCENARIOS: tuple[dict[str, Any], ...] = (
    {
        "title": "Quarterly Regional Revenue Summary",
        "subtitle": "Consolidated Operating Units (Amounts in USD)",
        "unit_col": "Region",
        "rows": ("North America", "Western Europe", "South Asia", "East Asia", "Latin America", "Nordics"),
        "metric_cols": ("Q1 Revenue", "Q2 Revenue", "Q3 Revenue"),
        "currency_symbol": "$",
    },
    {
        "title": "Warehouse Inventory Valuation Ledger",
        "subtitle": "Active Distribution Hubs - Audited Close",
        "unit_col": "Facility",
        "rows": ("Seattle Hub", "Austin Depot", "Chicago Central", "Boston North", "Denver West", "Portland Dock"),
        "metric_cols": ("Raw Stock", "In-Transit", "Finished Goods"),
        "currency_symbol": "$",
    },
    {
        "title": "Department Operating Budget Report",
        "subtitle": "FY2025 Cost Center Breakdown",
        "unit_col": "Department",
        "rows": ("Platform Infra", "Applied Research", "Field Quality", "Security Ops", "Customer Eng", "Supply Chain"),
        "metric_cols": ("Personnel", "Compute", "Operations"),
        "currency_symbol": "$",
    },
)

ARTICLE_POOLS: dict[str, tuple[dict[str, Any], ...]] = {
    "train_validation": (
        {
            "section": "SYSTEMS ARCHITECTURE",
            "headline": "Deterministic Verification Pipelines for Offline Document Intelligence",
            "byline": "By Ananya Deshmukh and Marcus Holloway",
            "date": "2025-02-18",
            "caption": "Figure 1: Layout-preserving DOM readback aligns visual glyphs with verified bounding coordinates.",
            "paragraphs": (
                "Modern document understanding systems increasingly operate over heterogeneous financial filings, "
                "scanned receipts, and multi-column technical reports. When training and evaluation corpora rely on "
                "post-hoc optical character recognition to manufacture labels, subtle layout wrapping errors silently "
                "contaminate both character error rates and structured extraction targets.",
                "A cleaner engineering alternative derives ground truth directly from the browser layout engine after "
                "font metrics settle and line breaks finalize. Reading rendered inner text alongside exact bounding "
                "rectangles guarantees that every target token corresponds to pixels actually painted onto the page.",
                "When geometric scan degradations such as skew or four-corner perspective warps are applied downstream, "
                "tracking the composed projective homography ensures every surviving region box remains tightly aligned "
                "with its distorted content without manual re-annotation.",
                "Equally important is split discipline across templates. Holding out distinct visual layouts, color "
                "palettes, and typographic hierarchies exclusively for evaluation prevents models from memorizing "
                "header geometry and provides an honest signal of real-world generalization.",
                "Finally, occlusion awareness protects benchmark integrity. Whenever an ink smudge or photographic "
                "artifact covers a labeled field, omitting the unreadable target rather than guessing its value keeps "
                "every scored field objectively verifiable from the image alone.",
            ),
        },
        {
            "section": "APPLIED METROLOGY",
            "headline": "Reconciling High-Volume Ledger Audits Under Thermal Print Degradation",
            "byline": "By Clara Lindholm and Kenji Takahashi",
            "date": "2025-03-04",
            "caption": "Figure 2: Contrast decay and directional illumination gradients on narrow thermal point-of-sale rolls.",
            "paragraphs": (
                "Thermal point-of-sale receipts remain among the most challenging artifacts in commercial expense "
                "automation. Heat-sensitive coatings fade unevenly under ambient light, while narrow paper widths "
                "force merchants to abbreviate item descriptions and stack numeric totals tightly along the right edge.",
                "Automated audit pipelines benefit substantially when synthetic benchmarks enforce strict cent-level "
                "arithmetic reconciliation. Every line quantity multiplied by unit price must sum cleanly to the printed "
                "subtotal, and tax calculations must match standard half-up rounding conventions.",
                "By separating typographic stress tests from photometric noise profiles, engineering teams can isolate "
                "whether an extraction model struggles with small decimal typography, low-contrast thermal fading, or "
                "perspective distortion captured by mobile phone cameras.",
                "Controlled multi-profile evaluation suites allow rapid regression detection prior to production rollout. "
                "Measuring performance across clean renders, office flatbed scans, fax transmissions, and mobile photos "
                "reveals specific failure modes that aggregate accuracy scores frequently obscure.",
                "Over time, pairing deterministic generation seeds with sealed SHA-256 corpus manifests turns synthetic "
                "data engineering into a reproducible discipline comparable to software build systems.",
            ),
        },
        {
            "section": "MULTILINGUAL COMPUTING",
            "headline": "Shaping Complex Indic Scripts Without Missing-Glyph Artifacts",
            "byline": "By Priya Subramanian and David Okafor",
            "date": "2025-01-27",
            "caption": "Figure 3: Conjunct ligatures and vowel signs across Devanagari, Tamil, Bengali, and Kannada notices.",
            "paragraphs": (
                "Digital document workflows across South Asia span dozens of living scripts featuring rich conjunct "
                "ligatures, reordering vowel matras, and script-specific punctuation. Rendering pipelines built solely "
                "for Latin typography routinely suffer from broken clusters or missing-glyph tofu boxes.",
                "Evaluating optical character recognition models across Devanagari, Tamil, Bengali, Kannada, Telugu, "
                "Gujarati, Malayalam, and Gurmukhi requires unicode-normalized ground truth paired with shaping-aware "
                "browser engines that handle OpenType GSUB and GPOS tables faithfully.",
                "Normalization policies must preserve canonical Unicode NFC sequences while respecting word boundaries "
                "and punctuation. Using character error rate across visually verified DOM transcripts yields a consistent "
                "signal across agglutinative and analytic languages alike.",
                "Pinning local offline font stacks eliminates silent network fallback drift and ensures that every "
                "re-run of a benchmark build produces byte-identical page rasters across developer laptops and CI workers.",
                "Combining authentic administrative letter layouts with held-out typographic styles enables reliable "
                "measurement of cross-script visual robustness without relying on scraped third-party imagery.",
            ),
        },
        {
            "section": "DISTRIBUTED STORAGE",
            "headline": "Content-Addressed Shard Indexing for Auditable Training Datasets",
            "byline": "By Elena Rostova and Samuel Mensah",
            "date": "2025-04-09",
            "caption": "Figure 4: Immutable Parquet row groups paired with compressed SQLite split indices.",
            "paragraphs": (
                "Large evaluation suites frequently break reproducibility when upstream rows are shuffled in memory or "
                "mutated after publication. Content-addressed storage solves this hazard by anchoring every source file "
                "and split shard to cryptographic digests verified before any task executes.",
                "Separating public observation payloads from sealed answer shards enforces strict evaluation hygiene. "
                "Worker sandboxes inspect only the rendered media and task prompt while grading processes resolve "
                "reference records inside an isolated verifier boundary.",
                "Document-level split partitioning guarantees that multi-task derivations from a single rendered page "
                "never straddle training and evaluation boundaries. Whether a document yields field extraction, full "
                "transcription, or bounding box targets, every derived row lands in the same split.",
                "Streaming Parquet row groups within bounded memory budgets keeps indexing responsive even when pages "
                "carry high-resolution raster scans. Metadata columns remain lightweight so manifest checks inspect "
                "verifier assignments and license tags without decoding image bytes.",
                "Auditable provenance proofs recorded alongside each suite enable downstream teams to trace exact "
                "generator versions, template distributions, and rejection counts months after initial release.",
            ),
        },
    ),
    "test": (
        {
            "section": "MARITIME TELEMETRY",
            "headline": "Autonomous Berth Scheduling Across Congested Deep-Water Terminals",
            "byline": "By Henrik Lindqvist and Nadia Benali",
            "date": "2025-05-14",
            "caption": "Figure 1: Tidal draft constraints and crane gang handoffs along a four-quay container basin.",
            "paragraphs": (
                "Port dispatchers coordinate dozens of arriving container vessels under narrow tidal windows, berth "
                "length limits, and crane availability caps. Even minor delays in pilot boarding can ripple across "
                "adjacent quays and stall outbound rail departures for an entire shift.",
                "Discrete-event simulators capture these operational couplings by advancing vessel state chronologically "
                "from anchorage arrival through mooring, discharge, and departure clearance. Checking every dispatch "
                "plan against physical quay capacity prevents optimistic schedule overlaps.",
                "Evaluating planning agents on realistic terminal scenarios requires exact replay verification rather "
                "than approximate heuristic scores. A candidate schedule must satisfy berth geometry, draft depth, and "
                "priority deadlines simultaneously before its total demurrage cost is credited.",
                "Weather advisories and crane maintenance windows further complicate shift planning by shrinking active "
                "service capacity mid-horizon. Robust planners adapt berth assignments early rather than absorbing "
                "compounding queue penalties near peak tide.",
                "Standardized maritime benchmark suites allow logistics researchers to compare exact integer solvers "
                "against learned sequential policies on identical port layouts and arrival manifests.",
            ),
        },
        {
            "section": "OPTICAL ENGINEERING",
            "headline": "Sub-Pixel Calibration Targets for Wide-Angle Document Scanners",
            "byline": "By Vikram Kulkarni and Sofia Morales",
            "date": "2025-06-02",
            "caption": "Figure 2: Radial distortion residuals measured before and after bilinear projective rectification.",
            "paragraphs": (
                "Overhead book scanners and handheld mobile cameras introduce measurable perspective foreshortening "
                "whenever the sensor plane tilts relative to a printed sheet. Uncorrected tilt stretches header lines "
                "near the top margin while compressing footnotes toward the bottom edge.",
                "Modeling the full three-by-three projective matrix maps every vertex of an axis-aligned region directly "
                "into warped pixel space. Computing the tight enclosing rectangle across all four projected corners "
                "preserves detector alignment within half a pixel of actual ink edges.",
                "Bilinear inverse sampling suppresses staircase aliasing along thin horizontal table rules and serif "
                "ascenders. Unlike nearest-neighbor resampling, smooth kernel interpolation reflects the physical point "
                "spread observed on real commercial imaging sensors.",
                "Bounding corner perturbations strictly below foldover thresholds ensures every synthetic warp remains "
                "bijective and invertible. Singular or self-intersecting quadrilaterals cannot occur on rigid paper "
                "sheets and would corrupt downstream geometric labels.",
                "Together, bounded projective warps and directional lighting ramps bridge the visual domain gap between "
                "born-digital PDF renders and field-captured archival photographs.",
            ),
        },
        {
            "section": "CLINICAL INFORMATICS",
            "headline": "Structured Intake Digitization for Regional Diagnostic Laboratories",
            "byline": "By Dr. Meera Natarajan and Thomas Gallagher",
            "date": "2025-07-19",
            "caption": "Figure 3: Typed field validation rules catch malformed specimen dates prior to lab accessioning.",
            "paragraphs": (
                "Regional pathology centers process thousands of paper requisition forms each week from clinics lacking "
                "direct electronic ordering links. Transcription errors in patient birth dates, specimen codes, or "
                "consent checkboxes delay turnaround times and trigger manual re-collection notices.",
                "Typed schema validation provides an essential safeguard during automated form digitization. Checking "
                "that integer identifiers, ISO calendar dates, boolean consent flags, and currency balances parse "
                "cleanly catches silent hallucinations before records enter downstream databases.",
                "Visual layout diversity across clinic networks poses a persistent challenge for template-bound parsers. "
                "Forms printed in multi-column grids, boxed dossiers, or shaded card sections place identical clinical "
                "fields in markedly different screen coordinates.",
                "Evaluating extraction models on held-out form designs measures genuine structural comprehension rather "
                "than brittle coordinate memorization. Strong systems read section headings and field labels reliably "
                "even when borders, fonts, and accent bands shift.",
                "Maintaining strict separation between synthetic benchmark subjects and real patient registries lets "
                "engineering teams iterate rapidly on accuracy while preserving complete privacy compliance.",
            ),
        },
        {
            "section": "GRID RELIABILITY",
            "headline": "Forecasting Feeder Load Imbalances Under High Rooftop Solar Penetration",
            "byline": "By Lukas Lindner and Amara Osei",
            "date": "2025-08-11",
            "caption": "Figure 4: Midday reverse power flow across residential distribution substations.",
            "paragraphs": (
                "Rapid adoption of residential photovoltaic inverters has transformed suburban distribution feeders from "
                "predictable one-way delivery circuits into bidirectional energy networks. Clear afternoon skies push "
                "net substation load sharply downward before evening demand ramps upward after sunset.",
                "Passing cloud fronts introduce steep minute-scale irradiance swings that challenge voltage regulators "
                "and tap-changing transformers. Accurate short-horizon telemetry helps operators dispatch battery "
                "storage before line voltages drift outside statutory tolerances.",
                "Utility engineering reports summarize these operating intervals in dense multi-column tables comparing "
                "feeder capacity, peak export, and reserve headroom across service territories. Automated table parsers "
                "must reconcile every regional row and seasonal column total without dropping decimal precision.",
                "Archive records frequently combine crisp digital exports with faxed field logs and slightly skewed "
                "office scans. Testing extraction pipelines across diverse print degradations confirms that numeric "
                "reconciliation survives real utility record-keeping workflows.",
                "Reliable grid digitization ultimately accelerates capital planning by turning scattered quarterly "
                "ledgers into structured time series ready for feeder reinforcement modeling.",
            ),
        },
    ),
}

ARTICLE_TOPICS: tuple[dict[str, Any], ...] = (
    ARTICLE_POOLS["train_validation"] + ARTICLE_POOLS["test"]
)

# ---------------------------------------------------------------------------
# Original CC0 mathematical LaTeX expression pools (disjoint train_val vs test)
# ---------------------------------------------------------------------------

LATEX_POOLS: dict[str, dict[str, tuple[str, ...]]] = {
    "train_validation": {
        "easy": (
            r"a^2 + b^2 = c^2",
            r"E = m c^2",
            r"F = m a",
            r"y = m x + b",
            r"(a + b)^2 = a^2 + 2ab + b^2",
            r"A = \pi r^2",
            r"P V = n R T",
            r"\sin^2 \theta + \cos^2 \theta = 1",
            r"\log_b(xy) = \log_b x + \log_b y",
            r"V - E + F = 2",
        ),
        "medium": (
            r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}",
            r"\sum_{k=1}^{n} k = \frac{n(n + 1)}{2}",
            r"\int_a^b f'(x) \, dx = f(b) - f(a)",
            r"\lim_{x \to 0} \frac{\sin x}{x} = 1",
            r"P(A \mid B) = \frac{P(B \mid A) P(A)}{P(B)}",
            r"\frac{d}{dx}(x^n) = n x^{n-1}",
            r"e^{i\theta} = \cos\theta + i\sin\theta",
            r"\det\begin{pmatrix} a & b \\ c & d \end{pmatrix} = ad - bc",
            r"H(X) = -\sum_{x} p(x) \log_2 p(x)",
            r"d = \sqrt{(x_2 - x_1)^2 + (y_2 - y_1)^2}",
        ),
        "hard": (
            r"f(x) = \frac{1}{\sigma\sqrt{2\pi}} \exp\left(-\frac{(x - \mu)^2}{2\sigma^2}\right)",
            r"\int_{-\infty}^{\infty} e^{-x^2} \, dx = \sqrt{\pi}",
            r"\nabla^2 u = \frac{\partial^2 u}{\partial x^2} + \frac{\partial^2 u}{\partial y^2}",
            r"D_{\mathrm{KL}}(P \parallel Q) = \sum_{x} P(x) \log \frac{P(x)}{Q(x)}",
            r"(x + y)^n = \sum_{k=0}^{n} \binom{n}{k} x^{n-k} y^k",
            r"\|A\|_F = \sqrt{\sum_{i=1}^{m} \sum_{j=1}^{n} |a_{ij}|^2}",
            r"i \hbar \frac{\partial \psi}{\partial t} = \hat{H} \psi",
            r"\lim_{n \to \infty} \left(1 + \frac{1}{n}\right)^n = e",
        ),
    },
    "test": {
        "easy": (
            r"(a - b)^2 = a^2 - 2ab + b^2",
            r"C = 2\pi r",
            r"K = \frac{1}{2} m v^2",
            r"L = T - V",
            r"S = k_B \ln \Omega",
        ),
        "medium": (
            r"\sum_{k=1}^{n} k^2 = \frac{n(n + 1)(2n + 1)}{6}",
            r"\int_0^{\pi} \sin x \, dx = 2",
            r"\frac{d}{dx}(\arctan x) = \frac{1}{1 + x^2}",
            r"\lim_{x \to 0} \frac{e^x - 1}{x} = 1",
            r"P(X = k) = \frac{\lambda^k e^{-\lambda}}{k!}",
        ),
        "hard": (
            r"\sum_{n=1}^{\infty} \frac{1}{n^2} = \frac{\pi^2}{6}",
            r"\hat{\mathbf{x}} = (A^T A)^{-1} A^T \mathbf{b}",
            r"\frac{\partial^2 u}{\partial t^2} = c^2 \nabla^2 u",
            r"\int_0^{\infty} x^{s-1} e^{-x} \, dx = \Gamma(s)",
            r"G_{\mu\nu} + \Lambda g_{\mu\nu} = \frac{8\pi G}{c^4} T_{\mu\nu}",
        ),
    },
}

# ---------------------------------------------------------------------------
# Authentic synthetic Indic letter/notice pools across 8 scripts
# Strictly partitioned into disjoint train_validation (4/lang) and test (4/lang)
# ---------------------------------------------------------------------------

INDIC_POOLS: dict[str, dict[str, tuple[dict[str, Any], ...]]] = {
    "train_validation": {
        "hi": (
            {
                "org": "नगर जल आपूर्ति एवं स्वच्छता विभाग",
                "office": "केंद्रीय कार्यालय, सेक्टर 14, जयपुर",
                "title": "वार्षिक जल मीटर निरीक्षण सूचना",
                "recipient": "श्री राजेश कुमार शर्मा",
                "subject": "विषय: आवासीय जल मीटर की नियमित जाँच एवं अद्यतन",
                "paragraphs": (
                    "प्रिय उपभोक्ता, आपको सूचित किया जाता है कि आपके परिसर में स्थापित जल मीटर का वार्षिक निरीक्षण आगामी सप्ताह में निर्धारित किया गया है।",
                    "कृपया निरीक्षण के समय मीटर कक्ष को सुलभ रखें तथा पिछली बिल रसीद की प्रति अपने पास तैयार रखें। किसी भी सहायता हेतु हेल्पलाइन पर संपर्क करें।",
                ),
                "signatory": "अशोक वर्मा, कार्यकारी अभियंता",
            },
            {
                "org": "राज्य तकनीकी शिक्षा परिषद",
                "office": "प्रशासनिक भवन, सिविल लाइंस, लखनऊ",
                "title": "छात्रवृत्ति सत्यापन प्रमाणपत्र सूचना",
                "recipient": "सुश्री मीरा जोशी",
                "subject": "विषय: सत्र 2025-26 हेतु दस्तावेज सत्यापन कार्यक्रम",
                "paragraphs": (
                    "आपका छात्रवृत्ति आवेदन प्रारंभिक जाँच में स्वीकृत कर लिया गया है। अंतिम अनुमोदन हेतु मूल अंकतालिका एवं पहचान पत्र प्रस्तुत करना आवश्यक है।",
                    "निर्धारित तिथि पर प्रातः दस बजे से सायं चार बजे के मध्य क्षेत्रीय केंद्र में उपस्थित होकर अपनी सत्यापन प्रक्रिया पूर्ण करें।",
                ),
                "signatory": "डॉ. सुनीता अग्रवाल, संयुक्त निदेशक",
            },
            {
                "org": "जिला विद्युत वितरण निगम",
                "office": "उपभोक्ता सेवा केंद्र, मालवीय नगर, भोपाल",
                "title": "स्मार्ट मीटर स्थापना कार्यक्रम सूचना",
                "recipient": "श्री दिनेश चंद्र तिवारी",
                "subject": "विषय: पुराने विद्युत मीटर के स्थान पर डिजिटल मीटर लगाना",
                "paragraphs": (
                    "क्षेत्र के सभी आवासीय परिसरों में आधुनिक डिजिटल विद्युत मीटर लगाने का अभियान इस माह प्रारंभ किया जा रहा है।",
                    "तकनीकी दल के आगमन पर मुख्य स्विच बोर्ड तक सुगम पहुँच उपलब्ध कराएं तथा नया मीटर क्रमांक अपनी रसीद पर अंकित करवा लें।",
                ),
                "signatory": "रमेश पाण्डेय, सहायक अभियंता",
            },
            {
                "org": "महानगर सार्वजनिक परिवहन प्राधिकरण",
                "office": "यात्री सुविधा भवन, कनॉट प्लेस, नई दिल्ली",
                "title": "मासिक यात्री पास नवीनीकरण परिपत्र",
                "recipient": "श्रीमती कविता सक्सेना",
                "subject": "विषय: रियायती बस एवं मेट्रो पास का वार्षिक नवीनीकरण",
                "paragraphs": (
                    "आपका वर्तमान मासिक यात्री पास अगले पंद्रह दिनों में समाप्त होने जा रहा है। निरंतर यात्रा सुविधा हेतु समय पर नवीनीकरण आवेदन जमा करें।",
                    "नवीन पास प्राप्त करने के लिए पासपोर्ट आकार का फोटो एवं पते का प्रमाण निकटतम टिकट काउंटर पर प्रस्तुत किया जा सकता है।",
                ),
                "signatory": "विवेक मल्होत्रा, मुख्य यातायात प्रबंधक",
            },
        ),
        "ta": (
            {
                "org": "நகராட்சி குடிநீர் வழங்கல் வாரியம்",
                "office": "தலைமை அலுவலகம், அண்ணா சாலை, சென்னை",
                "title": "குடிநீர் இணைப்பு ஆய்வு அறிவிப்பு",
                "recipient": "திரு. கார்த்திக் சுப்பிரமணியன்",
                "subject": "பொருள்: வருடாந்திர குடிநீர் அளவி பரிசோதனை விவரம்",
                "paragraphs": (
                    "அன்புள்ள நுகர்வோர் அவர்களே, உங்கள் இல்லத்தில் பொருத்தப்பட்டுள்ள குடிநீர் அளவியின் வருடாந்திர ஆய்வு அடுத்த வாரம் நடைபெற உள்ளது.",
                    "ஆய்வு பணியாளர் வருகை தரும்போது கடந்த மாத கட்டண ரசீதை தயாராக வைத்திருக்குமாறு அன்புடன் கேட்டுக்கொள்கிறோம்.",
                ),
                "signatory": "மு. செந்தில்நாதன், செயற்பொறியாளர்",
            },
            {
                "org": "மாநில பொது நூலக இயக்ககம்",
                "office": "மண்டல நூலக வளாகம், கோயம்புத்தூர்",
                "title": "உறுப்பினர் புதுப்பித்தல் கடிதம்",
                "recipient": "திருமதி. கலா நாராயணன்",
                "subject": "பொருள்: நூலக உறுப்பினர் அட்டை புதுப்பித்தல் தொடர்பாக",
                "paragraphs": (
                    "உங்கள் வருடாந்திர நூலக உறுப்பினர் பதிவு வரும் மாத இறுதியில் நிறைவடைகிறது. புதிய மின்னணு நூலக சேவைகளைத் தொடர்ந்து பெற உடனடியாக புதுப்பிக்கவும்.",
                    "அடையாள அட்டை நகலுடன் அலுவலக நேரங்களில் நேரில் வந்து புதுப்பித்தல் படிவத்தை சமர்ப்பிக்கலாம்.",
                ),
                "signatory": "இரா. பிரபாகரன், தலைமை நூலகர்",
            },
            {
                "org": "மாவட்ட மின்சார விநியோக கோட்டம்",
                "office": "நுகா்வோர் சேவை மையம், மதுரை",
                "title": "புதிய மின் அளவி பொருத்தும் அறிவிப்பு",
                "recipient": "திரு. அரவிந்த் பாலசுப்பிரமணியன்",
                "subject": "பொருள்: வீட்டு மின் இணைப்பு எண்ம அளவி மாற்றம்",
                "paragraphs": (
                    "உங்கள் பகுதியில் உள்ள பழைய மின் அளவிகளை மாற்றி துல்லியமான எண்ம அளவிகள் பொருத்தும் பணி இந்த வாரம் தொடங்கப்படுகிறது.",
                    "தொழில்நுட்ப பணியாளர்கள் வரும்போது மின் இணைப்பு பெட்டியை அணுக வசதி செய்து தருமாறு கேட்டுக்கொள்கிறோம்.",
                ),
                "signatory": "க. வெங்கடேசன், உதவி பொறியாளர்",
            },
            {
                "org": "மாநகர போக்குவரத்து பயணிகள் பிரிவு",
                "office": "பயணச்சீட்டு மையம், திருச்சிராப்பள்ளி",
                "title": "மாதாந்திர பயண அட்டை புதுப்பிப்பு சுற்றறிக்கை",
                "recipient": "செல்வி. திவ்யா நடராஜன்",
                "subject": "பொருள்: சலுகை பேருந்து பயண அட்டை கால நீட்டிப்பு",
                "paragraphs": (
                    "உங்கள் தற்போதைய மாதாந்திர பயண அட்டை விரைவில் காலாவதியாக உள்ளது. தடையின்றி பயணம் செய்ய புதிய விண்ணப்பத்தை சமர்ப்பிக்கவும்.",
                    "முகவரி சான்று நகலுடன் அருகிலுள்ள பணிமனை கவுண்டரில் காலை ஒன்பது மணி முதல் மாலை ஐந்து மணி வரை புதுப்பிக்கலாம்.",
                ),
                "signatory": "சு. மகேந்திரன், கோட்ட மேலாளர்",
            },
        ),
        "bn": (
            {
                "org": "পৌর জল সরবরাহ ও স্যানিটেশন দপ্তর",
                "office": "সদর কার্যালয়, সল্টলেক, কলকাতা",
                "title": "বার্ষিক জল মিটার পরিদর্শন বিজ্ঞপ্তি",
                "recipient": "শ্রী অরিন্দম চট্টোপাধ্যায়",
                "subject": "বিষয়: আবাসিক জল মিটারের নিয়মিত পরীক্ষা ও নবীকরণ",
                "paragraphs": (
                    "প্রিয় গ্রাহক, আপনাকে জানানো যাচ্ছে যে আপনার বাসভবনে স্থাপিত জল মিটারের বার্ষিক পরিদর্শন আগামী সপ্তাহে সম্পন্ন হবে।",
                    "পরিদর্শনের সময় মিটার কক্ষ খোলা রাখুন এবং পূর্ববর্তী বিলের রসিদ হাতের কাছে রাখুন। সহযোগিতার জন্য ধন্যবাদ।",
                ),
                "signatory": "সৌমিত্র বসু, নির্বাহী প্রকৌশলী",
            },
            {
                "org": "রাজ্য কারিগরি শিক্ষা পর্ষদ",
                "office": "প্রশাসনিক ভবন, বিধাননগর, কলকাতা",
                "title": "বৃত্তি নথি যাচাইকরণ নোটিশ",
                "recipient": "শ্রীমতী অনন্যা মুখার্জি",
                "subject": "বিষয়: শিক্ষাবর্ষ ২০২৫-২৬ এর নথিপত্র যাচাই সূচি",
                "paragraphs": (
                    "আপনার বৃত্তির আবেদন প্রাথমিকভাবে অনুমোদিত হয়েছে। চূড়ান্ত যাচাইয়ের জন্য মূল মার্কশিট ও পরিচয়পত্র নিয়ে উপস্থিত হওয়া আবশ্যক।",
                    "নির্ধারিত দিনে সকাল দশটা থেকে বিকাল চারটার মধ্যে আঞ্চলিক কেন্দ্রে নথি জমা দেওয়ার জন্য অনুরোধ করা হচ্ছে।",
                ),
                "signatory": "ড. তপন সেন, যুগ্ম অধিকর্তা",
            },
            {
                "org": "জেলা বিদ্যুৎ বণ্টন সংস্থা",
                "office": "গ্রাহক সহায়তা কেন্দ্র, হাওড়া",
                "title": "ডিজিটাল বিদ্যুৎ মিটার প্রতিস্থাপন বিজ্ঞপ্তি",
                "recipient": "শ্রী সুব্রত বন্দ্যোপাধ্যায়",
                "subject": "বিষয়: আবাসিক সংযোগে নতুন স্মার্ট মিটার স্থাপন",
                "paragraphs": (
                    "আপনার এলাকায় পুরাতন বিদ্যুৎ মিটার পরিবর্তন করে আধুনিক ডিজিটাল মিটার বসানোর কাজ চলতি মাসে শুরু হচ্ছে।",
                    "কারিগরি দল উপস্থিত হলে মিটার বোর্ডে প্রবেশের ব্যবস্থা রাখুন এবং নতুন মিটার নম্বর রসিদে সংগ্রহ করুন।",
                ),
                "signatory": "দেবাশিস দত্ত, সহকারী প্রকৌশলী",
            },
            {
                "org": "মহানগর গণপরিবহন কর্তৃপক্ষ",
                "office": "যাত্রী পরিষেবা ভবন, ধর্মতলা, কলকাতা",
                "title": "মাসিক যাত্রী পাস নবীকরণ চিঠি",
                "recipient": "শ্রীমতী রূপা চক্রবর্তী",
                "subject": "বিষয়: ভর্তুকিযুক্ত বাস পাসের মেয়াদ বৃদ্ধি প্রসঙ্গে",
                "paragraphs": (
                    "আপনার বর্তমান মাসিক যাত্রী পাসের মেয়াদ আগামী পনেরো দিনের মধ্যে শেষ হতে চলেছে। নিরবচ্ছিন্ন যাতায়াতের জন্য সময়মতো নবীকরণ করুন।",
                    "নতুন পাস সংগ্রহের জন্য ছবি ও ঠিকানার প্রমাণপত্রসহ নিকটবর্তী ডিপো কাউন্টারে যোগাযোগ করা যাবে।",
                ),
                "signatory": "অমিতাব গুপ্ত, পরিবহন আধিকারিক",
            },
        ),
        "kn": (
            {
                "org": "ನಗರ ನೀರು ಸರಬರಾಜು ಮತ್ತು ಒಳಚರಂಡಿ ಮಂಡಳಿ",
                "office": "ಪ್ರಧಾನ ಕಚೇರಿ, ಜಯನಗರ, ಬೆಂಗಳೂರು",
                "title": "ವಾರ್ಷಿಕ ನೀರಿನ ಮೀಟರ್ ತಪಾಸಣೆ ಪ್ರಕಟಣೆ",
                "recipient": "ಶ್ರೀ ರಾಘವೇಂದ್ರ ಕುಲಕರ್ಣಿ",
                "subject": "ವಿಷಯ: ವಸತಿ ನೀರಿನ ಮೀಟರ್ ನಿಯಮಿತ ಪರಿಶೀಲನೆ ಕುರಿತು",
                "paragraphs": (
                    "ಪ್ರಿಯ ಗ್ರಾಹಕರೇ, ನಿಮ್ಮ ನಿವಾಸದಲ್ಲಿ ಅಳವಡಿಸಿರುವ ನೀರಿನ ಮೀಟರ್ ವಾರ್ಷಿಕ ತಪಾಸಣೆಯನ್ನು ಮುಂದಿನ ವಾರ ನಡೆಸಲು ನಿಗದಿಪಡಿಸಲಾಗಿದೆ.",
                    "ತಪಾಸಣಾ ಅಧಿಕಾರಿಗಳು ಭೇಟಿ ನೀಡಿದಾಗ ಹಿಂದಿನ ಬಿಲ್ ರಸೀದಿಯನ್ನು ಸಿದ್ಧವಾಗಿಟ್ಟುಕೊಳ್ಳುವಂತೆ ವಿನಂತಿಸಲಾಗಿದೆ.",
                ),
                "signatory": "ಮಹೇಶ್ ಗೌಡ, ಕಾರ್ಯನಿರ್ವಾಹಕ ಎಂಜಿನಿಯರ್",
            },
            {
                "org": "ರಾಜ್ಯ ಸಾರ್ವಜನಿಕ ಗ್ರಂಥಾಲಯ ಇಲಾಖೆ",
                "office": "ಕೇಂದ್ರ ಗ್ರಂಥಾಲಯ ಭವನ, ಮೈಸೂರು",
                "title": "ಸದಸ್ಯತ್ವ ನವೀಕರಣ ಸೂಚನೆ",
                "recipient": "ಶ್ರೀಮತಿ ದೀಪಾ ಹೆಗಡೆ",
                "subject": "ವಿಷಯ: ವಾರ್ಷಿಕ ಗ್ರಂಥಾಲಯ ಸದಸ್ಯತ್ವ ನವೀಕರಣದ ಬಗ್ಗೆ",
                "paragraphs": (
                    "ನಿಮ್ಮ ವಾರ್ಷಿಕ ಗ್ರಂಥಾಲಯ ಸದಸ್ಯತ್ವವು ಈ ತಿಂಗಳ ಅಂತ್ಯಕ್ಕೆ ಮುಕ್ತಾಯಗೊಳ್ಳಲಿದೆ. ಡಿಜಿಟಲ್ ಪುಸ್ತಕ ಸೇವೆಗಳನ್ನು ಮುಂದುವರಿಸಲು ದಯವಿಟ್ಟು ನವೀಕರಿಸಿ.",
                    "ಗುರುತಿನ ಚೀಟಿಯ ಪ್ರತಿಯೊಂದಿಗೆ ಕಚೇರಿ ವೇಳೆಯಲ್ಲಿ ಭೇಟಿ ನೀಡಿ ನವೀಕರಣ ಪ್ರಕ್ರಿಯೆಯನ್ನು ಪೂರ್ಣಗೊಳಿಸಬಹುದು.",
                ),
                "signatory": "ಡಾ. ಕವಿತಾ ರಾವ್, ಮುಖ್ಯ ಗ್ರಂಥಪಾಲಕರು",
            },
            {
                "org": "ಜಿಲ್ಲಾ ವಿದ್ಯುತ್ ಸರಬರಾಜು ಕಂಪನಿ",
                "office": "ಗ್ರಾಹಕ ಸೇವಾ ಕೇಂದ್ರ, ಹುಬ್ಬಳ್ಳಿ",
                "title": "ಸ್ಮಾರ್ಟ್ ವಿದ್ಯುತ್ ಮೀಟರ್ ಅಳವಡಿಕೆ ಸೂಚನೆ",
                "recipient": "ಶ್ರೀ ಪ್ರಶಾಂತ್ ದೇಶಪಾಂಡೆ",
                "subject": "ವಿಷಯ: ಹಳೆಯ ವಿದ್ಯುತ್ ಮೀಟರ್ ಬದಲಾವಣೆ ಕಾರ್ಯಕ್ರಮ",
                "paragraphs": (
                    "ನಿಮ್ಮ ಬಡಾವಣೆಯಲ್ಲಿ ಹಳೆಯ ವಿದ್ಯುತ್ ಮೀಟರ್ ಬದಲಿಸಿ ಹೊಸ ಡಿಜಿಟಲ್ ಮೀಟರ್ ಅಳವಡಿಸುವ ಕಾರ್ಯವು ಈ ತಿಂಗಳು ಪ್ರಾರಂಭವಾಗುತ್ತದೆ.",
                    "ತಾಂತ್ರಿಕ ಸಿಬ್ಬಂದಿ ಆಗಮಿಸಿದಾಗ ಮೀಟರ್ ಬೋರ್ಡ್ ಪ್ರವೇಶಕ್ಕೆ ಸಹಕರಿಸಿ ಹಾಗೂ ಹೊಸ ಸಂಖ್ಯೆಯನ್ನು ರಸೀದಿಯಲ್ಲಿ ದಾಖಲಿಸಿಕೊಳ್ಳಿ.",
                ),
                "signatory": "ಸುರೇಶ್ ಪಾಟೀಲ್, ಸಹಾಯಕ ಎಂಜಿನಿಯರ್",
            },
            {
                "org": "ಮಹಾನಗರ ಸಾರಿಗೆ ಸಂಸ್ಥೆ",
                "office": "ಪ್ರಯಾಣಿಕರ ಸೇವಾ ವಿಭಾಗ, ಶಿವಾಜಿನಗರ, ಬೆಂಗಳೂರು",
                "title": "ಮಾಸಿಕ ಬಸ್ ಪಾಸ್ ನವೀಕರಣ ಪ್ರಕಟಣೆ",
                "recipient": "ಕುಮಾರಿ ಶ್ರುತಿ ಭಟ್",
                "subject": "ವಿಷಯ: ರಿಯಾಯಿತಿ ಪ್ರಯಾಣ ಪಾಸ್ ಅವಧಿ ವಿಸ್ತರಣೆ",
                "paragraphs": (
                    "ನಿಮ್ಮ ಪ್ರಸ್ತುತ ಮಾಸಿಕ ಪ್ರಯಾಣ ಪಾಸ್ ಮುಂದಿನ ಹದಿನೈದು ದಿನಗಳಲ್ಲಿ ಅಂತ್ಯಗೊಳ್ಳಲಿದೆ. ಅಡೆತಡೆಯಿಲ್ಲದ ಪ್ರಯಾಣಕ್ಕಾಗಿ ಶೀಘ್ರ ನವೀಕರಿಸಿ.",
                    "ಭಾವಚಿತ್ರ ಮತ್ತು ವಿಳಾಸದ ದಾಖಲೆಯೊಂದಿಗೆ ಹತ್ತಿರದ ಬಸ್ ನಿಲ್ದಾಣದ ಕೌಂಟರ್ ಸಂಪರ್ಕಿಸಿ ಹೊಸ ಪಾಸ್ ಪಡೆಯಬಹುದು.",
                ),
                "signatory": "ನಾಗರಾಜ್ ಮೂರ್ತಿ, ವಿಭಾಗೀಯ ವ್ಯವಸ್ಥಾಪಕರು",
            },
        ),
        "te": (
            {
                "org": "నగర మంచినీటి సరఫరా మరియు పారిశుధ్య సంస్థ",
                "office": "ప్రధాన కార్యాలయం, ఖైరతాబాద్, హైదరాబాద్",
                "title": "వార్షిక నీటి మీటర్ తనిఖీ ప్రకటన",
                "recipient": "శ్రీ వెంకటేష్ రెడ్డి",
                "subject": "విషయం: గృహ నీటి మీటర్ సాధారణ పరిశీలన సమాచారం",
                "paragraphs": (
                    "ప్రియమైన వినియోగదారులకు తెలియజేయునది ఏమనగా, మీ నివాసంలోని నీటి మీటర్ వార్షిక తనిఖీ వచ్చే వారం నిర్వహించబడుతుంది.",
                    "తనిఖీ సమయంలో మీటర్ గది అందుబాటులో ఉండేలా చూసుకొని, గత నెల బిల్లు రసీదును సిద్ధంగా ఉంచాలని కోరుచున్నాము.",
                ),
                "signatory": "రమేష్ బాబు, కార్యనిర్వాహక ఇంజనీర్",
            },
            {
                "org": "రాష్ట్ర సాంకేతిక విద్యా మండలి",
                "office": "పరిపాలనా భవనం, విజయవాడ",
                "title": "ఉపకార వేతన ధృవీకరణ నోటీసు",
                "recipient": "కుమారి లక్ష్మి ప్రసన్న",
                "subject": "విషయం: 2025-26 విద్యా సంవత్సరం పత్రాల పరిశీలన",
                "paragraphs": (
                    "మీ ఉపకార వేతన దరఖాస్తు ప్రాథమిక పరిశీలనలో ఆమోదించబడింది. తుది నిర్ధారణ కొరకు అసలు మార్కుల జాబితా మరియు గుర్తింపు కార్డు సమర్పించాలి.",
                    "నిర్ణీత తేదీన ఉదయం పది గంటల నుండి సాయంత్రం నాలుగు గంటల మధ్య ప్రాంతీయ కేంద్రంలో హాజరు కాగలరు.",
                ),
                "signatory": "డా. సుధాకర్ రావు, సంయుక్త సంచాలకులు",
            },
            {
                "org": "జిల్లా విద్యుత్ పంపిణీ సంస్థ",
                "office": "వినియోగదారుల సేవా కేంద్రం, విశాఖపట్నం",
                "title": "డిజిటల్ విద్యుత్ మీటర్ అమరిక ప్రకటన",
                "recipient": "శ్రీ శ్రీనివాస్ నాయుడు",
                "subject": "విషయం: పాత మీటర్ స్థానంలో కొత్త స్మార్ట్ మీటర్ ఏర్పాటు",
                "paragraphs": (
                    "మీ ప్రాంతంలోని గృహ విద్యుత్ కనెక్షన్లకు ఆధునిక డిజిటల్ మీటర్లు అమర్చే కార్యక్రమం ఈ నెలలో ప్రారంభమవుతుంది.",
                    "సాంకేతిక సిబ్బంది వచ్చినప్పుడు మీటర్ బోర్డు వద్ద సహకరించి కొత్త మీటర్ సంఖ్యను రసీదులో నమోదు చేయించుకోండి.",
                ),
                "signatory": "ప్రసాద్ వర్మ, సహాయ ఇంజనీర్",
            },
            {
                "org": "మహానగర ప్రజా రవాణా సంస్థ",
                "office": "ప్రయాణికుల విభాగం, సికింద్రాబాద్",
                "title": "నెలవారీ బస్ పాస్ పునరుద్ధరణ లేఖ",
                "recipient": "శ్రీమతి పద్మజ చౌదరి",
                "subject": "విషయం: రాయితీ ప్రయాణ పాస్ గడువు పొడిగింపు",
                "paragraphs": (
                    "మీ ప్రస్తుత నెలవారీ ప్రయాణ పాస్ త్వరలో ముగియనుంది. అంతరాయం లేకుండా ప్రయాణించుటకు సమయానికి పునరుద్ధరణ చేయించుకోండి.",
                    "చిరునామా ధృవీకరణ పత్రంతో సమీపంలోని డిపో కౌంటర్ వద్ద కార్యాలయ వేళలలో కొత్త పాస్ పొందవచ్చు.",
                ),
                "signatory": "కిరణ్ కుమార్, రవాణా అధికారి",
            },
        ),
        "gu": (
            {
                "org": "મહાનગરપાલિકા પાણી પુરવઠા વિભાગ",
                "office": "મુખ્ય કચેરી, નવરંગપુરા, અમદાવાદ",
                "title": "વાર્ષિક પાણી મીટર તપાસ સૂચના",
                "recipient": "શ્રી નિલેશભાઈ પટેલ",
                "subject": "વિષય: રહેણાંક પાણી મીટરની નિયમિત ચકાસણી બાબત",
                "paragraphs": (
                    "પ્રિય ગ્રાહક, આપને જણાવવામાં આવે છે કે આપના નિવાસસ્થાને લગાવેલ પાણીના મીટરની વાર્ષિક તપાસ આગામી સપ્તાહે હાથ ધરવામાં આવશે.",
                    "તપાસ દરમિયાન મીટર સ્થળ ખુલ્લું રાખવા અને છેલ્લા બિલની રસીદ તૈયાર રાખવા વિનંતી કરવામાં આવે છે.",
                ),
                "signatory": "પ્રકાશ મહેતા, કાર્યપાલક ઇજનેર",
            },
            {
                "org": "રાજ્ય જાહેર ગ્રંથાલય નિયામક કચેરી",
                "office": "સેક્ટર ૧૭, ગાંધીનગર",
                "title": "સભ્યપદ નવીનીકરણ પત્ર",
                "recipient": "શ્રીમતી હેતલબેન શાહ",
                "subject": "વિષય: વાર્ષિક ગ્રંથાલય સભ્યપદ નવીનીકરણ અંગે",
                "paragraphs": (
                    "આપનું વાર્ષિક ગ્રંથાલય સભ્યપદ આ મહિનાના અંતે પૂર્ણ થાય છે. ડિજિટલ વાંચન સેવાઓ ચાલુ રાખવા માટે સમયસર નવીનીકરણ કરાવો.",
                    "ઓળખપત્રની નકલ સાથે કચેરીના સમય દરમિયાન રૂબરૂ મુલાકાત લઈ પ્રક્રિયા પૂર્ણ કરી શકાય છે.",
                ),
                "signatory": "ડૉ. કલ્પના દેસાઈ, મુખ્ય ગ્રંથપાલ",
            },
            {
                "org": "જિલ્લા વીજ વિતરણ કંપની",
                "office": "ગ્રાહક સેવા કેન્દ્ર, અલકાપુરી, વડોદરા",
                "title": "સ્માર્ટ વીજ મીટર સ્થાપન સૂચના",
                "recipient": "શ્રી હર્ષદભાઈ પરીખ",
                "subject": "વિષય: જૂના વીજ મીટરના સ્થાને ડિજિટલ મીટર મૂકવા બાબત",
                "paragraphs": (
                    "આપના વિસ્તારમાં તમામ રહેણાંક જોડાણો માટે આધુનિક ડિજિટલ વીજ મીટર લગાવવાની કામગીરી આ મહિને શરૂ કરવામાં આવી રહી છે.",
                    "તકનીકી ટીમ આવે ત્યારે મીટર બોર્ડ સુધી સરળ પ્રવેશ આપવા અને નવો મીટર નંબર રસીદ પર નોંધાવી લેવા વિનંતી છે.",
                ),
                "signatory": "કેતન જોશી, નાયબ ઇજનેર",
            },
            {
                "org": "મહાનગર જાહેર પરિવહન નિગમ",
                "office": "મુસાફર સુવિધા કેન્દ્ર, અઠવાલાઇન્સ, સુરત",
                "title": "માસિક બસ પાસ નવીનીકરણ પરિપત્ર",
                "recipient": "કુમારી પૂજાબેન ઠાકર",
                "subject": "વિષય: રાહતદરના માસિક મુસાફરી પાસની મુદત વધારવા અંગે",
                "paragraphs": (
                    "આપનો વર્તમાન માસિક મુસાફરી પાસ આગામી પંદર દિવસમાં પૂર્ણ થવાનો છે. અવિરત મુસાફરી માટે સમયસર અરજી રજૂ કરો.",
                    "રહેઠાણના પુરાવાની નકલ સાથે નજીકના બસ ડેપો કાઉન્ટર પરથી નવો પાસ મેળવી શકાય છે.",
                ),
                "signatory": "સંદીપ દવે, પરિવહન વ્યવસ્થાપક",
            },
        ),
        "ml": (
            {
                "org": "നഗര ജലവിതരണ ശുചിത്വ അതോറിറ്റി",
                "office": "ഹെഡ് ഓഫീസ്, പാളയം, തിരുവനന്തപുരം",
                "title": "വാർഷിക വാട്ടർ മീറ്റർ പരിശോധന അറിയിപ്പ്",
                "recipient": "ശ്രീ അരുൺ കുമാർ നായർ",
                "subject": "വിഷയം: ഗാർഹിക വാട്ടർ മീറ്റർ പതിവ് പരിശോധന സംബന്ധിച്ച്",
                "paragraphs": (
                    "പ്രിയ ഉപഭോക്താവേ, നിങ്ങളുടെ വസതിയിൽ സ്ഥാപിച്ചിട്ടുള്ള വാട്ടർ മീറ്ററിന്റെ വാർഷിക പരിശോധന അടുത്ത ആഴ്ച നടക്കുന്നതാണ്.",
                    "പരിശോധനാ സമയത്ത് മീറ്റർ ഭാഗം സൗകര്യപ്രദമായി തുറന്നു വയ്ക്കുകയും കഴിഞ്ഞ മാസത്തെ ബിൽ രസീത് കരുതുകയും ചെയ്യണമെന്ന് അഭ്യർത്ഥിക്കുന്നു.",
                ),
                "signatory": "വി. രാജേഷ്, എക്സിക്യൂട്ടീവ് എഞ്ചിനീയർ",
            },
            {
                "org": "സംസ്ഥാന പൊതുഗ്രന്ഥശാലാ ഡയറക്ടറേറ്റ്",
                "office": "മേഖലാ കാര്യാലയം, എറണാകുളം",
                "title": "അംഗത്വ പുതുക്കൽ അറിയിപ്പ്",
                "recipient": "ശ്രീമതി ലക്ഷ്മി മേനോൻ",
                "subject": "വിഷയം: വാർഷിക ലൈബ്രറി അംഗത്വം പുതുക്കൽ",
                "paragraphs": (
                    "നിങ്ങളുടെ വാർഷിക ലൈബ്രറി അംഗത്വം ഈ മാസം അവസാനത്തോടെ കാലഹരണപ്പെടുന്നതാണ്. ഡിജിറ്റൽ വായനാ സേവനങ്ങൾ തുടരുന്നതിനായി ഉടൻ പുതുക്കുക.",
                    "തിരിച്ചറിയൽ കാർഡിന്റെ പകർപ്പുമായി ഓഫീസ് സമയങ്ങളിൽ നേരിട്ട് എത്തി പുതുക്കൽ നടപടികൾ പൂർത്തിയാക്കാവുന്നതാണ്.",
                ),
                "signatory": "ഡോ. സീമ വർഗീസ്, ചീഫ് ലൈബ്രേറിയൻ",
            },
            {
                "org": "ജില്ലാ വൈദ്യുതി വിതരണ വിഭാഗം",
                "office": "ഉപഭോക്തൃ സേവന കേന്ദ്രം, കോഴിക്കോട്",
                "title": "സ്മാർട്ട് മീറ്റർ സ്ഥാപിക്കൽ അറിയിപ്പ്",
                "recipient": "ശ്രീ മനോജ് പിള്ള",
                "subject": "വിഷയം: പഴയ വൈദ്യുതി മീറ്റർ മാറ്റി ഡിജിറ്റൽ മീറ്റർ സ്ഥാപിക്കൽ",
                "paragraphs": (
                    "നിങ്ങളുടെ പ്രദേശത്തെ ഗാർഹിക കണക്ഷനുകളിൽ ആധുനിക ഡിജിറ്റൽ വൈദ്യുതി മീറ്ററുകൾ സ്ഥാപിക്കുന്ന പദ്ധതി ഈ മാസം ആരംഭിക്കുന്നു.",
                    "സാങ്കേതിക സംഘം എത്തുമ്പോൾ മീറ്റർ ബോർഡ് സമീപിക്കാൻ സൗകര്യം നൽകുകയും പുതിയ നമ്പർ രസീതിൽ രേഖപ്പെടുത്തുകയും ചെയ്യുക.",
                ),
                "signatory": "കെ. സുനിൽകുമാർ, അസിസ്റ്റന്റ് എഞ്ചിനീയർ",
            },
            {
                "org": "നഗര പൊതുഗതാഗത കോർപ്പറേഷൻ",
                "office": "യാത്രാ സേവന വിഭാഗം, തൃശ്ശൂർ",
                "title": "പ്രതിമാസ യാത്രാ പാസ് പുതുക്കൽ കത്ത്",
                "recipient": "കുമാരി അഞ്ജലി കൃഷ്ണൻ",
                "subject": "വിഷയം: സൗജന്യ നിരക്കിലുള്ള ബസ് പാസ് കാലാവധി നീട്ടൽ",
                "paragraphs": (
                    "നിങ്ങളുടെ നിലവിലുള്ള പ്രതിമാസ ബസ് പാസ് അടുത്ത രണ്ടാഴ്ചയ്ക്കുള്ളിൽ അവസാനിക്കുന്നതാണ്. തടസ്സമില്ലാത്ത യാത്രയ്ക്കായി സമയത്ത് പുതുക്കുക.",
                    "വിലാസ രേഖയുടെ പകർപ്പുമായി അടുത്തുള്ള ഡിപ്പോ കൗണ്ടറിൽ എത്തി പുതിയ പാസ് കൈപ്പറ്റാവുന്നതാണ്.",
                ),
                "signatory": "പി. ഹരിദാസ്, ട്രാഫിക് മാനേജർ",
            },
        ),
        "pa": (
            {
                "org": "ਨਗਰ ਜਲ ਸਪਲਾਈ ਅਤੇ ਸੈਨੀਟੇਸ਼ਨ ਵਿਭਾਗ",
                "office": "ਮੁੱਖ ਦਫ਼ਤਰ, ਸੈਕਟਰ 17, ਚੰਡੀਗੜ੍ਹ",
                "title": "ਸਾਲਾਨਾ ਪਾਣੀ ਮੀਟਰ ਜਾਂਚ ਸੂਚਨਾ",
                "recipient": "ਸ੍ਰੀ ਹਰਪ੍ਰੀਤ ਸਿੰਘ ਗਿੱਲ",
                "subject": "ਵਿਸ਼ਾ: ਰਿਹਾਇਸ਼ੀ ਪਾਣੀ ਮੀਟਰ ਦੀ ਨਿਯਮਤ ਜਾਂਚ ਬਾਰੇ",
                "paragraphs": (
                    "ਪਿਆਰੇ ਖਪਤਕਾਰ, ਤੁਹਾਨੂੰ ਸੂਚਿਤ ਕੀਤਾ ਜਾਂਦਾ ਹੈ ਕਿ ਤੁਹਾਡੇ ਘਰ ਵਿੱਚ ਲੱਗੇ ਪਾਣੀ ਦੇ ਮੀਟਰ ਦੀ ਸਾਲਾਨਾ ਜਾਂਚ ਅਗਲੇ ਹਫ਼ਤੇ ਕੀਤੀ ਜਾਵੇਗੀ।",
                    "ਕਿਰਪਾ ਕਰਕੇ ਜਾਂਚ ਸਮੇਂ ਮੀਟਰ ਵਾਲੀ ਥਾਂ ਖੁੱਲ੍ਹੀ ਰੱਖੋ ਅਤੇ ਪਿਛਲੇ ਬਿੱਲ ਦੀ ਰਸੀਦ ਆਪਣੇ ਕੋਲ ਤਿਆਰ ਰੱਖੋ।",
                ),
                "signatory": "ਗੁਰਮੀਤ ਸਿੰਘ, ਕਾਰਜਕਾਰੀ ਇੰਜੀਨੀਅਰ",
            },
            {
                "org": "ਰਾਜ ਜਨਤਕ ਲਾਇਬ੍ਰੇਰੀ ਡਾਇਰੈਕਟੋਰੇਟ",
                "office": "ਕੇਂਦਰੀ ਲਾਇਬ੍ਰੇਰੀ ਭਵਨ, ਪਟਿਆਲਾ",
                "title": "ਮੈਂਬਰਸ਼ਿਪ ਨਵੀਨੀਕਰਨ ਪੱਤਰ",
                "recipient": "ਸ੍ਰੀਮਤੀ ਸਿਮਰਨਜੀਤ ਕੌਰ",
                "subject": "ਵਿਸ਼ਾ: ਸਾਲਾਨਾ ਲਾਇਬ੍ਰੇਰੀ ਮੈਂਬਰਸ਼ਿਪ ਦੇ ਨਵੀਨੀਕਰਨ ਸੰਬੰਧੀ",
                "paragraphs": (
                    "ਤੁਹਾਡੀ ਸਾਲਾਨਾ ਲਾਇਬ੍ਰੇਰੀ ਮੈਂਬਰਸ਼ਿਪ ਇਸ ਮਹੀਨੇ ਦੇ ਅੰਤ ਵਿੱਚ ਸਮਾਪਤ ਹੋ ਰਹੀ ਹੈ। ਡਿਜੀਟਲ ਕਿਤਾਬਾਂ ਦੀ ਸਹੂਲਤ ਜਾਰੀ ਰੱਖਣ ਲਈ ਸਮੇਂ ਸਿਰ ਨਵੀਨੀਕਰਨ ਕਰਵਾਓ।",
                    "ਪਛਾਣ ਪੱਤਰ ਦੀ ਕਾਪੀ ਸਮੇਤ ਦਫ਼ਤਰੀ ਸਮੇਂ ਦੌਰਾਨ ਆ ਕੇ ਆਪਣਾ ਫਾਰਮ ਜਮ੍ਹਾਂ ਕਰਵਾਇਆ ਜਾ ਸਕਦਾ ਹੈ।",
                ),
                "signatory": "ਡਾ. ਮਨਜੀਤ ਕੌਰ, ਮੁੱਖ ਲਾਇਬ੍ਰੇਰੀਅਨ",
            },
            {
                "org": "ਜ਼ਿਲ੍ਹਾ ਬਿਜਲੀ ਵੰਡ ਨਿਗਮ",
                "office": "ਖਪਤਕਾਰ ਸੇਵਾ ਕੇਂਦਰ, ਸਰਾਭਾ ਨਗਰ, ਲੁਧਿਆਣਾ",
                "title": "ਡਿਜੀਟਲ ਬਿਜਲੀ ਮੀਟਰ ਲਗਾਉਣ ਦੀ ਸੂਚਨਾ",
                "recipient": "ਸ੍ਰੀ ਬਲਵਿੰਦਰ ਸਿੰਘ ਸੰਧੂ",
                "subject": "ਵਿਸ਼ਾ: ਪੁਰਾਣੇ ਬਿਜਲੀ ਮੀਟਰ ਦੀ ਥਾਂ ਨਵਾਂ ਸਮਾਰਟ ਮੀਟਰ ਲਗਾਉਣਾ",
                "paragraphs": (
                    "ਤੁਹਾਡੇ ਇਲਾਕੇ ਦੇ ਸਾਰੇ ਘਰੇਲੂ ਕੁਨੈਕਸ਼ਨਾਂ ਉੱਤੇ ਆਧੁਨਿਕ ਡਿਜੀਟਲ ਬਿਜਲੀ ਮੀਟਰ ਲਗਾਉਣ ਦੀ ਮੁਹਿੰਮ ਇਸ ਮਹੀਨੇ ਸ਼ੁਰੂ ਕੀਤੀ ਜਾ ਰਹੀ ਹੈ।",
                    "ਤਕਨੀਕੀ ਟੀਮ ਦੇ ਆਉਣ ਸਮੇਂ ਮੀਟਰ ਬੋਰਡ ਤੱਕ ਪਹੁੰਚ ਯਕੀਨੀ ਬਣਾਓ ਅਤੇ ਨਵਾਂ ਮੀਟਰ ਨੰਬਰ ਰਸੀਦ ਉੱਤੇ ਦਰਜ ਕਰਵਾਓ।",
                ),
                "signatory": "ਜਸਪਾਲ ਸਿੰਘ, ਸਹਾਇਕ ਇੰਜੀਨੀਅਰ",
            },
            {
                "org": "ਮਹਾਨਗਰ ਜਨਤਕ ਟਰਾਂਸਪੋਰਟ ਅਥਾਰਟੀ",
                "office": "ਯਾਤਰੀ ਸੇਵਾ ਭਵਨ, ਮਾਡਲ ਟਾਊਨ, ਜਲੰਧਰ",
                "title": "ਮਾਸਿਕ ਬੱਸ ਪਾਸ ਨਵੀਨੀਕਰਨ ਸਰਕੂਲਰ",
                "recipient": "ਕੁਮਾਰੀ ਨਵਨੀਤ ਕੌਰ",
                "subject": "ਵਿਸ਼ਾ: ਰਿਆਇਤੀ ਮਾਸਿਕ ਯਾਤਰਾ ਪਾਸ ਦੀ ਮਿਆਦ ਵਧਾਉਣ ਬਾਰੇ",
                "paragraphs": (
                    "ਤੁਹਾਡਾ ਮੌਜੂਦਾ ਮਾਸਿਕ ਯਾਤਰਾ ਪਾਸ ਅਗਲੇ ਪੰਦਰਾਂ ਦਿਨਾਂ ਵਿੱਚ ਖਤਮ ਹੋਣ ਜਾ ਰਿਹਾ ਹੈ। ਬਿਨਾਂ ਰੁਕਾਵਟ ਸਫ਼ਰ ਲਈ ਸਮੇਂ ਸਿਰ ਨਵੀਨੀਕਰਨ ਕਰਵਾਓ।",
                    "ਪਤੇ ਦੇ ਸਬੂਤ ਦੀ ਕਾਪੀ ਸਮੇਤ ਨੇੜਲੇ ਬੱਸ ਡਿਪੂ ਕਾਊਂਟਰ ਤੋਂ ਦਫ਼ਤਰੀ ਸਮੇਂ ਵਿੱਚ ਨਵਾਂ ਪਾਸ ਪ੍ਰਾਪਤ ਕੀਤਾ ਜਾ ਸਕਦਾ ਹੈ।",
                ),
                "signatory": "ਪਰਮਜੀਤ ਸਿੰਘ, ਟਰਾਂਸਪੋਰਟ ਅਧਿਕਾਰੀ",
            },
        ),
    },
    "test": {
        "hi": (
            {
                "org": "क्षेत्रीय कृषि अनुसंधान केंद्र",
                "office": "मृदा परीक्षण प्रयोगशाला, पंतनगर",
                "title": "मृदा स्वास्थ्य कार्ड वितरण सूचना",
                "recipient": "श्री महेंद्र सिंह चौहान",
                "subject": "विषय: रबी फसल पूर्व भूमि पोषक तत्व रिपोर्ट प्राप्ति",
                "paragraphs": (
                    "आपके खेत से एकत्रित मिट्टी के नमूने का रासायनिक विश्लेषण सफलतापूर्वक पूर्ण कर लिया गया है तथा संतुलित उर्वरक अनुशंसा तैयार की गई है।",
                    "कृपया किसान पंजीकरण संख्या के साथ विकासखंड केंद्र से अपनी मुद्रित मृदा स्वास्थ्य रिपोर्ट प्राप्त कर लें।",
                ),
                "signatory": "डॉ. राजीव कुलश्रेष्ठ, वरिष्ठ कृषि वैज्ञानिक",
            },
            {
                "org": "नगर निगम संपत्ति कर निदेशालय",
                "office": "राजस्व संभाग, गोमती नगर, लखनऊ",
                "title": "गृह कर स्व-मूल्यांकन अद्यतन पत्र",
                "recipient": "श्रीमती अनुराधा मिश्रा",
                "subject": "विषय: वित्तीय वर्ष 2025-26 हेतु समयपूर्व कर छूट योजना",
                "paragraphs": (
                    "नगर क्षेत्र के आवासीय भवन स्वामियों को आगामी माह की अंतिम तिथि से पूर्व वार्षिक गृह कर जमा करने पर दस प्रतिशत प्रोत्साहन छूट दी जा रही है।",
                    "ऑनलाइन रसीद डाउनलोड करने अथवा विवरण संशोधन हेतु जोनल राजस्व कार्यालय में संपर्क किया जा सकता है।",
                ),
                "signatory": "संजय भटनागर, मुख्य कर निर्धारण अधिकारी",
            },
            {
                "org": "राज्य अग्निशमन एवं आपदा प्रबंधन सेवा",
                "office": "संभागीय सुरक्षा मुख्यालय, इंदौर",
                "title": "वार्षिक अग्नि सुरक्षा अभ्यास परिपत्र",
                "recipient": "श्री प्रदीप कुमार जैन",
                "subject": "विषय: वाणिज्यिक परिसर अग्निशामक यंत्र परीक्षण एवं प्रमाणन",
                "paragraphs": (
                    "सुरक्षा मानकों के अनुपालन में आपके भवन के आपातकालीन निकास मार्ग तथा अग्निशामक उपकरणों की वार्षिक समीक्षा निर्धारित की गई है।",
                    "परीक्षण दिवस पर रखरखाव पंजिका और जल टैंक क्षमता विवरण निरीक्षण दल के समक्ष प्रस्तुत करना सुनिश्चित करें।",
                ),
                "signatory": "कपिल देव राठौर, अग्निशमन अधिकारी",
            },
            {
                "org": "पोस्टल बचत एवं बीमा सेवा मंडल",
                "office": "प्रधान डाकघर परिसर, वाराणसी",
                "title": "परिपक्वता भुगतान सत्यापन सूचना",
                "recipient": "श्रीमती शारदा देवी पाठक",
                "subject": "विषय: सावधि जमा खाता परिपक्वता राशि अंतरण हेतु विवरण",
                "paragraphs": (
                    "आपका पंचवर्षीय डाकघर सावधि बचत खाता अगले माह परिपक्व हो रहा है। सीधे बैंक खाते में राशि अंतरण हेतु केवाईसी पुष्टि आवश्यक है।",
                    "मूल पासबुक एवं आधार प्रति के साथ किसी भी कार्यदिवस में बचत काउंटर पर उपस्थित होकर आवेदन पत्र हस्ताक्षरित करें।",
                ),
                "signatory": "अरविंद श्रीवास्तव, वरिष्ठ डाकपाल",
            },
        ),
        "ta": (
            {
                "org": "மண்டல வேளாண் ஆராய்ச்சி நிலையம்",
                "office": "மண் பரிசோதனை ஆய்வகம், தஞ்சாவூர்",
                "title": "மண் வள அட்டை வழங்கல் அறிவிப்பு",
                "recipient": "திரு. முருகேசன் தேவர்",
                "subject": "பொருள்: சாகுபடி பருவ மண் சத்து ஆய்வு அறிக்கை",
                "paragraphs": (
                    "உங்கள் விளைநிலத்தில் இருந்து பெறப்பட்ட மண் மாதிரியின் வேதியியல் பரிசோதனை நிறைவடைந்து உர பரிந்துரை தயாரிக்கப்பட்டுள்ளது.",
                    "விவசாயி பதிவு எண்ணுடன் வட்டார வேளாண் விரிவாக்க மையத்தில் நேரில் வந்து அச்சிடப்பட்ட அறிக்கையை பெற்றுக்கொள்ளவும்.",
                ),
                "signatory": "முனைவர். பத்மா நாராயணன், முதன்மை விஞ்ஞானி",
            },
            {
                "org": "மாநகராட்சி சொத்து வரி இயக்குநரகம்",
                "office": "வருவாய் பிரிவு, சேலம்",
                "title": "சொத்து வரி முன்கூட்டிய தள்ளுபடி கடிதம்",
                "recipient": "திருமதி. சாந்தி ரங்கநாதன்",
                "subject": "பொருள்: நடப்பு நிதியாண்டு சொத்து வரி ஊக்கத் தள்ளுபடி",
                "paragraphs": (
                    "வரும் மாத இறுதிக்குள் ஆண்டு சொத்து வரியை செலுத்தும் குடியிருப்பு உரிமையாளர்களுக்கு ஐந்து சதவீத ஊக்கத் தள்ளுபடி வழங்கப்படுகிறது.",
                    "வரி மதிப்பீட்டு எண் திருத்தம் அல்லது ரசீது நகல் பெற மண்டல வருவாய் அலுவலகத்தை அணுகலாம்.",
                ),
                "signatory": "நா. தியாகராஜன், வருவாய் அலுவலர்",
            },
            {
                "org": "மாநில தீயணைப்பு மற்றும் மீட்புப் பணி துறை",
                "office": "பாதுகாப்பு தலைமை அலுவலகம், திருநெல்வேலி",
                "title": "வருடாந்திர தீ பாதுகாப்பு ஒத்திகை சுற்றறிக்கை",
                "recipient": "திரு. ரமேஷ் கண்ணன்",
                "subject": "பொருள்: வணிக கட்டிட தீயணைப்பு கருவி சோதனை",
                "paragraphs": (
                    "பாதுகாப்பு விதிமுறைகளின்படி உங்கள் வளாகத்தின் அவசர வெளியேற்ற வழிகள் மற்றும் தீயணைப்பு கருவிகள் ஆய்வு செய்யப்பட உள்ளன.",
                    "ஆய்வு நாளில் பராமரிப்பு பதிவேடு மற்றும் நீர்த்தேக்க விவரங்களை பாதுகாப்பு குழுவிடம் சமர்ப்பிக்கவும்.",
                ),
                "signatory": "வே. சண்முகம், மாவட்ட தீயணைப்பு அலுவலர்",
            },
            {
                "org": "அஞ்சலக சேமிப்பு மற்றும் காப்பீட்டு கோட்டம்",
                "office": "தலைமை அஞ்சல் நிலையம், வேலூர்",
                "title": "முதிர்வுத் தொகை சரிபார்ப்பு கடிதம்",
                "recipient": "திருமதி. மீனாட்சி சுந்தரம்",
                "subject": "பொருள்: ஐந்தாண்டு வைப்பு கணக்கு முதிர்வு பட்டுவாடா",
                "paragraphs": (
                    "உங்கள் அஞ்சலக வைப்பு கணக்கு அடுத்த மாதம் முதிர்வடைகிறது. வங்கிக் கணக்கில் நேரடியாக தொகை பெற விவர சரிபார்ப்பு அவசியம்.",
                    "அசல் கணக்குப் புத்தகம் மற்றும் அடையாள சான்றுடன் வேலை நாட்களில் சேமிப்பு பிரிவில் விண்ணப்பிக்கவும்.",
                ),
                "signatory": "ச. கிருஷ்ணமூர்த்தி, தலைமை அஞ்சல் அலுவலர்",
            },
        ),
        "bn": (
            {
                "org": "আঞ্চলিক কৃষি গবেষণা কেন্দ্র",
                "office": "মৃত্তিকা পরীক্ষাগার, বর্ধমান",
                "title": "মৃত্তিকা স্বাস্থ্য কার্ড বিতরণ বিজ্ঞপ্তি",
                "recipient": "শ্রী প্রবীর কুমার মণ্ডল",
                "subject": "বিষয়: আসন্ন চাষ মৌসুমের মাটির পুষ্টিগুণ প্রতিবেদন",
                "paragraphs": (
                    "আপনার জমির সংগৃহীত মাটির নমুনার রাসায়নিক পরীক্ষা সম্পন্ন হয়েছে এবং সুষম সার প্রয়োগের নির্দেশিকা প্রস্তুত করা হয়েছে।",
                    "কৃষক নিবন্ধন নম্বরসহ ব্লক কৃষি কার্যালয়ে উপস্থিত হয়ে মুদ্রিত মৃত্তিকা স্বাস্থ্য প্রতিবেদন সংগ্রহ করুন।",
                ),
                "signatory": "ড. সুস্মিতা রায়, প্রধান কৃষি বিজ্ঞানী",
            },
            {
                "org": "পৌর কর ও রাজস্ব নিগম",
                "office": "আঞ্চলিক রাজস্ব ভবন, দুর্গাপুর",
                "title": "সম্পত্তি কর অগ্রিম ছাড় পত্র",
                "recipient": "শ্রীমতী মাধবী সরকার",
                "subject": "বিষয়: অর্থবর্ষ ২০২৫-২৬ এর আগাম গৃহ কর ছাড় সুবিধা",
                "paragraphs": (
                    "আগামী মাসের শেষ তারিখের পূর্বে বার্ষিক সম্পত্তি কর পরিশোধ করলে আবাসিক গৃহমালিকরা পাঁচ শতাংশ বিশেষ ছাড় লাভ করবেন।",
                    "কর মূল্যায়ন সংশোধন বা অনলাইন রসিদ সংক্রান্ত সহায়তার জন্য স্থানীয় রাজস্ব দপ্তরে যোগাযোগ করা যাবে।",
                ),
                "signatory": "পার্থসারথি মিত্র, মুখ্য রাজস্ব আধিকারিক",
            },
            {
                "org": "রাজ্য অগ্নিনির্বাপণ ও দুর্যোগ ব্যবস্থাপনা দপ্তর",
                "office": "নিরাপত্তা সদর দপ্তর, শিলিগুড়ি",
                "title": "বার্ষিক অগ্নি নিরাপত্তা মহড়া বিজ্ঞপ্তি",
                "recipient": "শ্রী গৌতম সাহা",
                "subject": "বিষয়: বাণিজ্যিক ভবনের অগ্নিনির্বাপক যন্ত্র পরীক্ষা",
                "paragraphs": (
                    "নিরাপত্তা বিধি অনুসারে আপনার ভবনের জরুরি বহির্গমন পথ এবং অগ্নিনির্বাপণ সরঞ্জামের বার্ষিক পরিদর্শন সূচি নির্ধারিত হয়েছে।",
                    "পরিদর্শনের দিন রক্ষণাবেক্ষণ খাতা ও জলাধারের ধারণক্ষমতার নথি তদন্ত দলের সামনে উপস্থাপন করুন।",
                ),
                "signatory": "রঞ্জিত দাস, বিভাগীয় অগ্নি আধিকারিক",
            },
            {
                "org": "ডাকঘর সঞ্চয় ও বীমা বিভাগ",
                "office": "প্রধান ডাকঘর, মেদিনীপুর",
                "title": "মেয়াদপূর্তি অর্থ প্রদান যাচাই নোটিশ",
                "recipient": "শ্রীমতী কল্পনা ভট্টাচার্য",
                "subject": "বিষয়: পঞ্চবার্ষিক স্থায়ী আমানত হিসাবের মেয়াদপূর্তি",
                "paragraphs": (
                    "আপনার পঞ্চবার্ষিক ডাকঘর স্থায়ী আমানত হিসাব আগামী মাসে মেয়াদপূর্ণ হচ্ছে। সরাসরি ব্যাংক হিসাবে অর্থ স্থানান্তরের জন্য নথি যাচাই প্রয়োজন।",
                    "মূল পাসবুক ও পরিচয়পত্রসহ যেকোনো কর্মদিবসে সঞ্চয় কাউন্টারে আবেদনপত্র জমা দেওয়ার অনুরোধ রইল।",
                ),
                "signatory": "সঞ্জীব মজুমদার, বরিষ্ঠ ডাকপাল",
            },
        ),
        "kn": (
            {
                "org": "ಪ್ರಾದೇಶಿಕ ಕೃಷಿ ಸಂಶೋಧನಾ ಕೇಂದ್ರ",
                "office": "ಮಣ್ಣು ಪರೀಕ್ಷಾ ಪ್ರಯೋಗಾಲಯ, ಧಾರವಾಡ",
                "title": "ಮಣ್ಣಿನ ಆರೋಗ್ಯ ಕಾರ್ಡ್ ವಿತರಣಾ ಸೂಚನೆ",
                "recipient": "ಶ್ರೀ ಬಸವರಾಜ್ ಹಿರೇಮಠ",
                "subject": "ವಿಷಯ: ಹಿಂಗಾರು ಬೆಳೆ ಪೂರ್ವ ಮಣ್ಣಿನ ಪೋಷಕಾಂಶ ವರದಿ",
                "paragraphs": (
                    "ನಿಮ್ಮ ಜಮೀನಿನಿಂದ ಸಂಗ್ರಹಿಸಿದ ಮಣ್ಣಿನ ಮಾದರಿಯ ರಾಸಾಯನಿಕ ವಿಶ್ಲೇಷಣೆ ಪೂರ್ಣಗೊಂಡಿದ್ದು ಸಮತೋಲಿತ ಗೊಬ್ಬರ ಶಿಫಾರಸು ಸಿದ್ಧವಾಗಿದೆ.",
                    "ರೈತ ನೋಂದಣಿ ಸಂಖ್ಯೆಯೊಂದಿಗೆ ತಾಲೂಕು ಕೃಷಿ ಸಂಪರ್ಕ ಕೇಂದ್ರಕ್ಕೆ ಭೇಟಿ ನೀಡಿ ಮುದ್ರಿತ ವರದಿಯನ್ನು ಪಡೆದುಕೊಳ್ಳಿ.",
                ),
                "signatory": "ಡಾ. ವೀಣಾ ಶೆಟ್ಟಿ, ಹಿರಿಯ ಕೃಷಿ ವಿಜ್ಞಾನಿ",
            },
            {
                "org": "ಮಹಾನಗರ ಪಾಲಿಕೆ ಆಸ್ತಿ ತೆರಿಗೆ ನಿರ್ದೇಶನಾಲಯ",
                "office": "ಕಂದಾಯ ವಿಭಾಗ, ಮಂಗಳೂರು",
                "title": "ಆಸ್ತಿ ತೆರಿಗೆ ಮುಂಗಡ ರಿಯಾಯಿತಿ ಪತ್ರ",
                "recipient": "ಶ್ರೀಮತಿ ಸುಧಾ ಕಾಮತ್",
                "subject": "ವಿಷಯ: ಪ್ರಸಕ್ತ ಆರ್ಥಿಕ ವರ್ಷದ ತೆರಿಗೆ ಪಾವತಿ ರಿಯಾಯಿತಿ",
                "paragraphs": (
                    "ಮುಂದಿನ ತಿಂಗಳ ಕೊನೆಯ ದಿನಾಂಕದ ಒಳಗೆ ವಾರ್ಷಿಕ ಆಸ್ತಿ ತೆರಿಗೆ ಪಾವತಿಸುವ ನಿವಾಸಿಗಳಿಗೆ ಐದು ಪ್ರತಿಶತ ಪ್ರೋತ್ಸಾಹಕ ರಿಯಾಯಿತಿ ಲಭ್ಯವಿದೆ.",
                    "ಖಾತಾ ವಿವರ ತಿದ್ದುಪಡಿ ಅಥವಾ ರಸೀದಿ ಪ್ರತಿಗಾಗಿ ವಲಯ ಕಂದಾಯ ಕಚೇರಿಯನ್ನು ಕಚೇರಿ ವೇಳೆಯಲ್ಲಿ ಸಂಪರ್ಕಿಸಬಹುದು.",
                ),
                "signatory": "ಗಣೇಶ್ ನಾಯಕ್, ಮುಖ್ಯ ಕಂದಾಯ ಅಧಿಕಾರಿ",
            },
            {
                "org": "ರಾಜ್ಯ ಅಗ್ನಿಶಾಮಕ ಮತ್ತು ತುರ್ತು ಸೇವಾ ಇಲಾಖೆ",
                "office": "ಸುರಕ್ಷತಾ ಕೇಂದ್ರ ಕಚೇರಿ, ಬೆಳಗಾವಿ",
                "title": "ವಾರ್ಷಿಕ ಅಗ್ನಿ ಸುರಕ್ಷತಾ ತಾಲೀಮು ಪ್ರಕಟಣೆ",
                "recipient": "ಶ್ರೀ ಅನಿಲ್ ಕುಮಾರ್ ಜೋಶಿ",
                "subject": "ವಿಷಯ: ವಾಣಿಜ್ಯ ಕಟ್ಟಡದ ಅಗ್ನಿಶಾಮಕ ಉಪಕರಣಗಳ ಪರಿಶೀಲನೆ",
                "paragraphs": (
                    "ಸುರಕ್ಷತಾ ನಿಯಮಾವಳಿಗಳ ಅನ್ವಯ ನಿಮ್ಮ ಕಟ್ಟಡದ ತುರ್ತು ನಿರ್ಗಮನ ದ್ವಾರ ಮತ್ತು ಅಗ್ನಿಶಾಮಕ ಸಾಧನಗಳ ವಾರ್ಷಿಕ ಪರಿಶೀಲನೆ ನಿಗದಿಯಾಗಿದೆ.",
                    "ಪರಿಶೀಲನಾ ದಿನದಂದು ನಿರ್ವಹಣಾ ದಾಖಲೆ ಮತ್ತು ನೀರಿನ ಸಂಗ್ರಹ ಸಾಮರ್ಥ್ಯದ ವಿವರಗಳನ್ನು ತಂಡಕ್ಕೆ ಸಲ್ಲಿಸಿ.",
                ),
                "signatory": "ವಿನೋದ್ ರೆಡ್ಡಿ, ಜಿಲ್ಲಾ ಅಗ್ನಿಶಾಮಕ ಅಧಿಕಾರಿ",
            },
            {
                "org": "ಅಂಚೆ ಉಳಿತಾಯ ಮತ್ತು ವಿಮಾ ವಿಭಾಗ",
                "office": "ಪ್ರಧಾನ ಅಂಚೆ ಕಚೇರಿ, ಶಿವಮೊಗ್ಗ",
                "title": "ಪಕ್ವತಾ ಮೊತ್ತ ಪಾವತಿ ಪರಿಶೀಲನಾ ಪತ್ರ",
                "recipient": "ಶ್ರೀಮತಿ ಮಾಲತಿ ರಾವ್",
                "subject": "ವಿಷಯ: ಐದು ವರ್ಷದ ನಿಶ್ಚಿತ ಠೇವಣಿ ಖಾತೆ ಪಾವತಿ ವಿವರ",
                "paragraphs": (
                    "ನಿಮ್ಮ ಐದು ವರ್ಷದ ಅಂಚೆ ನಿಶ್ಚಿತ ಠೇವಣಿ ಖಾತೆಯು ಮುಂದಿನ ತಿಂಗಳು ಪಕ್ವವಾಗಲಿದೆ. ನೇರ ಬ್ಯಾಂಕ್ ವರ್ಗಾವಣೆಗೆ ದಾಖಲೆ ದೃಢೀಕರಣ ಅಗತ್ಯವಿದೆ.",
                    "ಮೂಲ ಪಾಸ್‌ಬುಕ್ ಮತ್ತು ಗುರುತಿನ ಚೀಟಿಯೊಂದಿಗೆ ಯಾವುದೇ ಕೆಲಸದ ದಿನದಲ್ಲಿ ಉಳಿತಾಯ ಕೌಂಟರ್‌ನಲ್ಲಿ ಅರ್ಜಿ ಸಲ್ಲಿಸಿ.",
                ),
                "signatory": "ಹರೀಶ್ ಆಚಾರ್ಯ, ಹಿರಿಯ ಅಂಚೆಪಾಲಕರು",
            },
        ),
        "te": (
            {
                "org": "ప్రాంతీయ వ్యవసాయ పరిశోధన కేంద్రం",
                "office": "భూసార పరీక్ష ప్రయోగశాల, గుంటూరు",
                "title": "భూసార ఆరోగ్య కార్డు పంపిణీ ప్రకటన",
                "recipient": "శ్రీ నరసింహారావు యాదవ్",
                "subject": "విషయం: రబీ పంట పూర్వ మట్టి పోషక విశ్లేషణ నివేదిక",
                "paragraphs": (
                    "మీ పొలం నుండి సేకరించిన మట్టి నమూనా రసాయన పరీక్ష పూర్తయి సమతుల్య ఎరువుల సిఫార్సు సిద్ధం చేయబడింది.",
                    "రైతు నమోదు సంఖ్యతో మండల వ్యవసాయ కార్యాలయంలో హాజరై ముద్రించిన భూసార నివేదికను పొందగలరు.",
                ),
                "signatory": "డా. అరుణ కుమారి, ప్రధాన వ్యవసాయ శాస్త్రవేత్త",
            },
            {
                "org": "నగరపాలక ఆస్తి పన్ను సంచాలనాలయం",
                "office": "రెవెన్యూ విభాగం, వరంగల్",
                "title": "ఆస్తి పన్ను ముందస్తు రాయితీ లేఖ",
                "recipient": "శ్రీమతి శైలజ రాజు",
                "subject": "విషయం: ప్రస్తుత ఆర్థిక సంవత్సరం పన్ను ప్రోత్సాహక రాయితీ",
                "paragraphs": (
                    "వచ్చే నెల చివరి తేదీ లోపు వార్షిక ఆస్తి పన్ను చెల్లించే గృహ యజమానులకు ఐదు శాతం ప్రత్యేక రాయితీ వర్తిస్తుంది.",
                    "పన్ను వివరాల సవరణ లేదా రసీదు నకలు కొరకు జోనల్ రెవెన్యూ కార్యాలయాన్ని సంప్రదించవచ్చు.",
                ),
                "signatory": "మోహన్ రావు, ముఖ్య రెవెన్యూ అధికారి",
            },
            {
                "org": "రాష్ట్ర అగ్నిమాపక మరియు విపత్తు నిర్వహణ శాఖ",
                "office": "భద్రతా ప్రధాన కార్యాలయం, తిరుపతి",
                "title": "వార్షిక అగ్ని భద్రతా సాధన ప్రకటన",
                "recipient": "శ్రీ హరీష్ శర్మ",
                "subject": "విషయం: వాణిజ్య భవన అగ్నిమాపక పరికరాల తనిఖీ",
                "paragraphs": (
                    "భద్రతా ప్రమాణాల ప్రకారం మీ భవనంలోని అత్యవసర నిష్క్రమణ మార్గాలు మరియు అగ్నిమాపక యంత్రాల వార్షిక తనిఖీ ఖరారైంది.",
                    "తనిఖీ రోజున నిర్వహణ రిజిస్టర్ మరియు నీటి నిల్వ సామర్థ్య వివరాలను అధికారులకు సమర్పించండి.",
                ),
                "signatory": "సతీష్ కుమార్, జిల్లా అగ్నిమాపక అధికారి",
            },
            {
                "org": "తపాలా పొదుపు మరియు బీమా విభాగం",
                "office": "ప్రధాన తపాలా కార్యాలయం, కాకినాడ",
                "title": "గడువు పూర్తి చెల్లింపు ధృవీకరణ లేఖ",
                "recipient": "శ్రీమతి సరస్వతి దేవి",
                "subject": "విషయం: ఐదేళ్ల కాలపరిమితి డిపాజిట్ ఖాతా చెల్లింపు",
                "paragraphs": (
                    "మీ ఐదేళ్ల తపాలా కాలపరిమితి పొదుపు ఖాతా వచ్చే నెలలో గడువు పూర్తి కానుంది. నేరుగా బ్యాంకు బదిలీ కొరకు పత్రాల నిర్ధారణ అవసరం.",
                    "అసలు పాస్‌బుక్ మరియు గుర్తింపు కార్డుతో పని దినాలలో పొదుపు కౌంటర్ వద్ద దరఖాస్తు సమర్పించండి.",
                ),
                "signatory": "రాజశేఖర్, సీనియర్ పోస్ట్ మాస్టర్",
            },
        ),
        "gu": (
            {
                "org": "પ્રાદેશિક કૃષિ સંશોધન કેન્દ્ર",
                "office": "જમીન ચકાસણી પ્રયોગશાળા, આણંદ",
                "title": "સોઇલ હેલ્થ કાર્ડ વિતરણ સૂચના",
                "recipient": "શ્રી ભરતભાઈ ચૌધરી",
                "subject": "વિષય: રવિ પાક પૂર્વે જમીન પોષક તત્ત્વ અહેવાલ",
                "paragraphs": (
                    "આપના ખેતરમાંથી એકત્રિત માટીના નમૂનાનું રાસાયણિક પરીક્ષણ પૂર્ણ થયું છે અને સંતુલિત ખાતર ભલામણ તૈયાર કરવામાં આવી છે.",
                    "ખેડૂત નોંધણી નંબર સાથે તાલુકા કૃષિ કચેરીમાંથી છાપેલો જમીન સ્વાસ્થ્ય અહેવાલ મેળવી લેવા વિનંતી છે.",
                ),
                "signatory": "ડૉ. રશ્મિ પટેલ, વરિષ્ઠ કૃષિ વૈજ્ઞાનિક",
            },
            {
                "org": "મહાનગરપાલિકા મિલકત વેરા વિભાગ",
                "office": "મહેસૂલ શાખા, રાજકોટ",
                "title": "મિલકત વેરા અગાઉ વળતર પત્ર",
                "recipient": "શ્રીમતી મીનાબેન ત્રિવેદી",
                "subject": "વિષય: ચાલુ નાણાકીય વર્ષ માટે અગાઉ વેરા વળતર યોજના",
                "paragraphs": (
                    "આગામી મહિનાની અંતિમ તારીખ પહેલાં વાર્ષિક મિલકત વેરો ભરનાર રહેણાંક માલિકોને દસ ટકા પ્રોત્સાહક વળતર આપવામાં આવે છે.",
                    "વિગતોમાં સુધારો અથવા રસીદની નકલ મેળવવા માટે ઝોનલ મહેસૂલ કચેરીનો સંપર્ક કરી શકાય છે.",
                ),
                "signatory": "વિપુલ ભટ્ટ, મુખ્ય આકારણી અધિકારી",
            },
            {
                "org": "રાજ્ય અગ્નિશમન અને આપત્તિ વ્યવસ્થાપન સેવા",
                "office": "સુરક્ષા મુખ્ય મથક, ભાવનગર",
                "title": "વાર્ષિક અગ્નિ સુરક્ષા કવાયત પરિપત્ર",
                "recipient": "શ્રી જયેશભાઈ સોલંકી",
                "subject": "વિષય: વ્યાપારી મકાનના અગ્નિશમન સાધનોની તપાસ",
                "paragraphs": (
                    "સુરક્ષા ધોરણો મુજબ આપના પરિસરના કટોકટી નિકાસ માર્ગ અને અગ્નિશમન ઉપકરણોની વાર્ષિક સમીક્ષા નક્કી કરવામાં આવી છે.",
                    "તપાસના દિવસે જાળવણી રજિસ્ટર અને પાણીની ટાંકી ક્ષમતાના દસ્તાવેજો નિરીક્ષણ ટીમને રજૂ કરવા વિનંતી છે.",
                ),
                "signatory": "નરેન્દ્રસિંહ જાડેજા, અગ્નિશમન અધિકારી",
            },
            {
                "org": "ટપાલ બચત અને વીમા વિભાગ",
                "office": "મુખ્ય પોસ્ટ ઓફિસ, જામનગર",
                "title": "પાકતી મુદત ચુકવણી ચકાસણી સૂચના",
                "recipient": "શ્રીમતી કોકિલાબેન નાયક",
                "subject": "વિષય: પાંચ વર્ષીય બાંધી મુદત ખાતાની રકમ ચુકવણી",
                "paragraphs": (
                    "આપનું પાંચ વર્ષીય ટપાલ બાંધી મુદત ખાતું આવતા મહિને પાકી રહ્યું છે. સીધા બેંક ખાતામાં રકમ જમા કરવા માટે વિગત ચકાસણી જરૂરી છે.",
                    "અસલ પાસબુક અને ઓળખપત્ર સાથે કોઈપણ કામકાજના દિવસે બચત કાઉન્ટર પર અરજી રજૂ કરો.",
                ),
                "signatory": "રમેશચંદ્ર વ્યાસ, વરિષ્ઠ પોસ્ટ માસ્તર",
            },
        ),
        "ml": (
            {
                "org": "പ്രാദേശിക കാർഷിക ഗവേഷണ കേന്ദ്രം",
                "office": "മണ്ണ് പരിശോധനാ ലാബ്, പാലക്കാട്",
                "title": "മണ്ണ് ആരോഗ്യ കാർഡ് വിതരണ അറിയിപ്പ്",
                "recipient": "ശ്രീ ഗോപാലകൃഷ്ണൻ നമ്പ്യാർ",
                "subject": "വിഷയം: കൃഷി സീസൺ മുൻപുള്ള മണ്ണ് പോഷക റിപ്പോർട്ട്",
                "paragraphs": (
                    "നിങ്ങളുടെ കൃഷിയിടത്തിൽ നിന്ന് ശേഖരിച്ച മണ്ണ് സാമ്പിളിന്റെ രാസപരിശോധന പൂർത്തിയായി സമതുലിത വളപ്രയോഗ നിർദ്ദേശം തയ്യാറാക്കിയിട്ടുണ്ട്.",
                    "കർഷക രജിസ്ട്രേഷൻ നമ്പറുമായി കൃഷിഭവനിൽ എത്തി അച്ചടിച്ച മണ്ണ് ആരോഗ്യ റിപ്പോർട്ട് കൈപ്പറ്റാവുന്നതാണ്.",
                ),
                "signatory": "ഡോ. രേഖാ കുറുപ്പ്, മുതിർന്ന കാർഷിക ശാസ്ത്രജ്ഞ",
            },
            {
                "org": "കോർപ്പറേഷൻ വസ്തു നികുതി ഡയറക്ടറേറ്റ്",
                "office": "റവന്യൂ വിഭാഗം, കൊല്ലം",
                "title": "കെട്ടിട നികുതി മുൻകൂർ ഇളവ് കത്ത്",
                "recipient": "ശ്രീമതി ഗീത പണിക്കർ",
                "subject": "വിഷയം: നടപ്പു സാമ്പത്തിക വർഷത്തെ നികുതി പ്രോത്സാഹന ഇളവ്",
                "paragraphs": (
                    "അടുത്ത മാസം അവസാനിക്കുന്നതിന് മുൻപ് വാർഷിക കെട്ടിട നികുതി അടയ്ക്കുന്ന വീട്ടുടമകൾക്ക് അഞ്ച് ശതമാനം ഇളവ് അനുവദിക്കുന്നു.",
                    "നികുതി രേഖ തിരുത്തലിനോ രസീത് പകർപ്പിനോ വേണ്ടി മേഖലാ റവന്യൂ ഓഫീസുമായി ബന്ധപ്പെടാവുന്നതാണ്.",
                ),
                "signatory": "എം. പ്രദീപ് കുമാർ, ചീഫ് റവന്യൂ ഓഫീസർ",
            },
            {
                "org": "സംസ്ഥാന അഗ്നിരക്ഷാ ദുരന്തനിവാരണ സേന",
                "office": "സുരക്ഷാ ആസ്ഥാനം, കണ്ണൂർ",
                "title": "വാർഷിക അഗ്നിസുരക്ഷാ പരിശീലന സർക്കുലർ",
                "recipient": "ശ്രീ സന്തോഷ് മാത്യു",
                "subject": "വിഷയം: വാണിജ്യ കെട്ടിടത്തിലെ അഗ്നിരക്ഷാ ഉപകരണ പരിശോധന",
                "paragraphs": (
                    "സുരക്ഷാ മാനദണ്ഡങ്ങൾ പ്രകാരം നിങ്ങളുടെ കെട്ടിടത്തിലെ അടിയന്തര പുറത്തുകടക്കൽ വഴികളും ഉപകരണങ്ങളും വാർഷിക പരിശോധനയ്ക്ക് വിധേയമാക്കും.",
                    "പരിശോധനാ ദിവസം പരിപാലന രജിസ്റ്ററും ജലസംഭരണ ശേഷി രേഖകളും ഉദ്യോഗസ്ഥർക്ക് ഹാജരാക്കുക.",
                ),
                "signatory": "ബി. വിജയൻ, ജില്ലാ ഫയർ ഓഫീസർ",
            },
            {
                "org": "തപാൽ സമ്പാദ്യ ഇൻഷുറൻസ് വിഭാഗം",
                "office": "ഹെഡ് പോസ്റ്റ് ഓഫീസ്, കോട്ടയം",
                "title": "കാലാവധി തുക കൈമാറ്റ പരിശോധന കത്ത്",
                "recipient": "ശ്രീമതി രാധാമണി അമ്മ",
                "subject": "വിഷയം: അഞ്ചുവർഷ സ്ഥിര നിക്ഷേപ കാലാവധി തുക വിതരണം",
                "paragraphs": (
                    "നിങ്ങളുടെ അഞ്ചുവർഷ തപാൽ സ്ഥിര നിക്ഷേപ അക്കൗണ്ട് അടുത്ത മാസം കാലാവധി പൂർത്തിയാകുന്നു. ബാങ്ക് കൈമാറ്റത്തിനായി രേഖാ സ്ഥിരീകരണം ആവശ്യമാണ്.",
                    "അസൽ പാസ്ബുക്കും തിരിച്ചറിയൽ രേഖയുമായി പ്രവൃത്തി ദിവസങ്ങളിൽ സേവിംഗ്സ് കൗണ്ടറിൽ അപേക്ഷ സമർപ്പിക്കുക.",
                ),
                "signatory": "ടി. ജോസഫ്, സീനിയർ പോസ്റ്റ് മാസ്റ്റർ",
            },
        ),
        "pa": (
            {
                "org": "ਖੇਤਰੀ ਖੇਤੀਬਾੜੀ ਖੋਜ ਕੇਂਦਰ",
                "office": "ਮਿੱਟੀ ਪਰਖ ਪ੍ਰਯੋਗਸ਼ਾਲਾ, ਬਠਿੰਡਾ",
                "title": "ਮਿੱਟੀ ਸਿਹਤ ਕਾਰਡ ਵੰਡ ਸੂਚਨਾ",
                "recipient": "ਸ੍ਰੀ ਸੁਖਦੇਵ ਸਿੰਘ ਢਿੱਲੋਂ",
                "subject": "ਵਿਸ਼ਾ: ਹਾੜ੍ਹੀ ਦੀ ਫ਼ਸਲ ਤੋਂ ਪਹਿਲਾਂ ਮਿੱਟੀ ਤੱਤ ਰਿਪੋਰਟ",
                "paragraphs": (
                    "ਤੁਹਾਡੇ ਖੇਤ ਤੋਂ ਲਏ ਗਏ ਮਿੱਟੀ ਦੇ ਨਮੂਨੇ ਦੀ ਰਸਾਇਣਕ ਜਾਂਚ ਪੂਰੀ ਹੋ ਗਈ ਹੈ ਅਤੇ ਸੰਤੁਲਿਤ ਖਾਦ ਦੀ ਸਿਫ਼ਾਰਸ਼ ਤਿਆਰ ਕੀਤੀ ਗਈ ਹੈ।",
                    "ਕਿਸਾਨ ਰਜਿਸਟ੍ਰੇਸ਼ਨ ਨੰਬਰ ਸਮੇਤ ਬਲਾਕ ਖੇਤੀਬਾੜੀ ਦਫ਼ਤਰ ਤੋਂ ਆਪਣੀ ਛਪੀ ਹੋਈ ਮਿੱਟੀ ਸਿਹਤ ਰਿਪੋਰਟ ਪ੍ਰਾਪਤ ਕਰ ਲਵੋ।",
                ),
                "signatory": "ਡਾ. ਰਵਿੰਦਰ ਕੌਰ, ਸੀਨੀਅਰ ਖੇਤੀ ਵਿਗਿਆਨੀ",
            },
            {
                "org": "ਨਗਰ ਨਿਗਮ ਜਾਇਦਾਦ ਕਰ ਡਾਇਰੈਕਟੋਰੇਟ",
                "office": "ਮਾਲੀਆ ਸ਼ਾਖਾ, ਅੰਮ੍ਰਿਤਸਰ",
                "title": "ਜਾਇਦਾਦ ਕਰ ਅਗਾਊਂ ਛੋਟ ਪੱਤਰ",
                "recipient": "ਸ੍ਰੀਮਤੀ ਕੁਲਵਿੰਦਰ ਕੌਰ ਬਰਾੜ",
                "subject": "ਵਿਸ਼ਾ: ਮੌਜੂਦਾ ਵਿੱਤੀ ਸਾਲ ਲਈ ਸਮੇਂ ਸਿਰ ਕਰ ਛੋਟ ਸਕੀਮ",
                "paragraphs": (
                    "ਅਗਲੇ ਮਹੀਨੇ ਦੀ ਆਖਰੀ ਤਰੀਕ ਤੋਂ ਪਹਿਲਾਂ ਸਾਲਾਨਾ ਜਾਇਦਾਦ ਕਰ ਜਮ੍ਹਾਂ ਕਰਵਾਉਣ ਵਾਲੇ ਮਕਾਨ ਮਾਲਕਾਂ ਨੂੰ ਦਸ ਪ੍ਰਤੀਸ਼ਤ ਛੋਟ ਦਿੱਤੀ ਜਾ ਰਹੀ ਹੈ।",
                    "ਵੇਰਵੇ ਵਿੱਚ ਸੋਧ ਜਾਂ ਰਸੀਦ ਦੀ ਕਾਪੀ ਪ੍ਰਾਪਤ ਕਰਨ ਲਈ ਖੇਤਰੀ ਮਾਲੀਆ ਦਫ਼ਤਰ ਨਾਲ ਸੰਪਰਕ ਕੀਤਾ ਜਾ ਸਕਦਾ ਹੈ।",
                ),
                "signatory": "ਅਮਰਜੀਤ ਸਿੰਘ, ਮੁੱਖ ਕਰ ਅਧਿਕਾਰੀ",
            },
            {
                "org": "ਰਾਜ ਅਗਨੀਸ਼ਮਨ ਅਤੇ ਆਫ਼ਤ ਪ੍ਰਬੰਧਨ ਸੇਵਾ",
                "office": "ਸੁਰੱਖਿਆ ਮੁੱਖ ਦਫ਼ਤਰ, ਮੋਹਾਲੀ",
                "title": "ਸਾਲਾਨਾ ਅੱਗ ਸੁਰੱਖਿਆ ਅਭਿਆਸ ਸਰਕੂਲਰ",
                "recipient": "ਸ੍ਰੀ ਰਾਜੇਸ਼ ਕੁਮਾਰ ਗੁਪਤਾ",
                "subject": "ਵਿਸ਼ਾ: ਵਪਾਰਕ ਇਮਾਰਤ ਦੇ ਅੱਗ ਬੁਝਾਊ ਯੰਤਰਾਂ ਦੀ ਜਾਂਚ",
                "paragraphs": (
                    "ਸੁਰੱਖਿਆ ਨਿਯਮਾਂ ਅਨੁਸਾਰ ਤੁਹਾਡੀ ਇਮਾਰਤ ਦੇ ਐਮਰਜੈਂਸੀ ਨਿਕਾਸ ਰਸਤਿਆਂ ਅਤੇ ਅੱਗ ਬੁਝਾਊ ਸਾਧਨਾਂ ਦੀ ਸਾਲਾਨਾ ਸਮੀਖਿਆ ਨਿਰਧਾਰਤ ਕੀਤੀ ਗਈ ਹੈ।",
                    "ਜਾਂਚ ਵਾਲੇ ਦਿਨ ਰੱਖ-ਰਖਾਅ ਰਜਿਸਟਰ ਅਤੇ ਪਾਣੀ ਟੈਂਕੀ ਸਮਰੱਥਾ ਦੇ ਕਾਗ਼ਜ਼ਾਤ ਟੀਮ ਅੱਗੇ ਪੇਸ਼ ਕਰਨਾ ਯਕੀਨੀ ਬਣਾਓ।",
                ),
                "signatory": "ਦਲਜੀਤ ਸਿੰਘ, ਜ਼ਿਲ੍ਹਾ ਫਾਇਰ ਅਧਿਕਾਰੀ",
            },
            {
                "org": "ਡਾਕਖਾਨਾ ਬੱਚਤ ਅਤੇ ਬੀਮਾ ਮੰਡਲ",
                "office": "ਮੁੱਖ ਡਾਕਘਰ, ਸੰਗਰੂਰ",
                "title": "ਮਿਆਦ ਪੂਰੀ ਭੁਗਤਾਨ ਤਸਦੀਕ ਸੂਚਨਾ",
                "recipient": "ਸ੍ਰੀਮਤੀ ਸੁਰਿੰਦਰ ਕੌਰ",
                "subject": "ਵਿਸ਼ਾ: ਪੰਜ ਸਾਲਾ ਮਿਆਦੀ ਜਮ੍ਹਾਂ ਖਾਤੇ ਦੀ ਰਕਮ ਅਦਾਇਗੀ",
                "paragraphs": (
                    "ਤੁਹਾਡਾ ਪੰਜ ਸਾਲਾ ਡਾਕਖਾਨਾ ਮਿਆਦੀ ਬੱਚਤ ਖਾਤਾ ਅਗਲੇ ਮਹੀਨੇ ਪੂਰਾ ਹੋ ਰਿਹਾ ਹੈ। ਸਿੱਧੇ ਬੈਂਕ ਖਾਤੇ ਵਿੱਚ ਭੁਗਤਾਨ ਲਈ ਤਸਦੀਕ ਜ਼ਰੂਰੀ ਹੈ।",
                    "ਅਸਲ ਪਾਸਬੁੱਕ ਅਤੇ ਪਛਾਣ ਪੱਤਰ ਸਮੇਤ ਕਿਸੇ ਵੀ ਕੰਮ ਵਾਲੇ ਦਿਨ ਬੱਚਤ ਕਾਊਂਟਰ ਉੱਤੇ ਅਰਜ਼ੀ ਜਮ੍ਹਾਂ ਕਰਵਾਓ।",
                ),
                "signatory": "ਸਤਪਾਲ ਸ਼ਰਮਾ, ਸੀਨੀਅਰ ਪੋਸਟ ਮਾਸਟਰ",
            },
        ),
    },
}


# ---------------------------------------------------------------------------
# Formatting & arithmetic helpers
# ---------------------------------------------------------------------------


def format_money(amount: Decimal, symbol: str = "$") -> str:
    """Format a ``Decimal`` amount cleanly with currency symbol and thousands separators."""
    quantized = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    if quantized < 0:
        return f"-{symbol}{abs(quantized):,.2f}"
    return f"{symbol}{quantized:,.2f}"


def sample_iso_date(rng: random.Random, *, start_year: int = 2024, span_days: int = 420) -> str:
    """Return a deterministic ISO ``YYYY-MM-DD`` date."""
    base = date(start_year, 1, 15)
    return (base + timedelta(days=rng.randint(0, span_days))).isoformat()


def _money_from_cents(cents: int) -> Decimal:
    return (Decimal(cents) / Decimal(100)).quantize(_CENT, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Custom field_schema generation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CustomFieldEntry:
    """One generated field driven by ``SynthSpec.field_schema``."""

    key: str
    label: str
    field_type: str
    value: str


def _parse_field_schema_entries(field_schema: Mapping[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """Normalize supported ``spec.field_schema`` forms into ``[(key, field_type, meta)]``."""
    if not field_schema:
        return []
    entries: list[tuple[str, str, dict[str, Any]]] = []
    if isinstance(field_schema.get("fields"), Sequence) and not isinstance(
        field_schema.get("fields"), (str, bytes)
    ):
        for item in field_schema["fields"]:
            if not isinstance(item, Mapping):
                continue
            key = str(item.get("name") or item.get("key") or "").strip()
            if not key:
                continue
            ftype = normalize_schema_field_type(item.get("type"))
            entries.append((key, ftype, dict(item)))
        return entries

    for raw_key, raw_spec in field_schema.items():
        key = str(raw_key).strip()
        if not key:
            continue
        if isinstance(raw_spec, str):
            ftype = normalize_schema_field_type(raw_spec)
            entries.append((key, ftype, {}))
        elif isinstance(raw_spec, Mapping):
            ftype = normalize_schema_field_type(raw_spec.get("type"))
            entries.append((key, ftype, dict(raw_spec)))
        else:
            entries.append((key, "string", {}))
    return entries


def generate_custom_field_values(
    field_schema: Mapping[str, Any],
    rng: random.Random,
    *,
    currency_symbol: str = "$",
    builtin_gt_keys: frozenset[str] = frozenset(),
    builtin_aliases: Mapping[str, tuple[str, str]] | None = None,
) -> list[CustomFieldEntry]:
    """Generate type-valid deterministic field entries matching ``spec.field_schema``.

    Keys already rendered natively by the document template (``builtin_gt_keys``)
    are skipped so custom fields never emit duplicate ``data-gt`` attributes that
    would overwrite reconciled document totals or metadata. Recognised aliases
    (``builtin_aliases``) bind to the real rendered document value rather than
    fabricating placeholder tokens.
    """
    parsed = _parse_field_schema_entries(field_schema)
    builtin_norm = frozenset(k.lower() for k in builtin_gt_keys)
    aliases_norm = {k.lower(): v for k, v in (builtin_aliases or {}).items()}
    seen: set[str] = set()
    out: list[CustomFieldEntry] = []
    for key, ftype, meta in parsed:
        key_norm = key.lower()
        if key_norm in builtin_norm or key_norm in seen:
            continue
        seen.add(key_norm)
        label = str(meta.get("label") or key.replace("_", " ").title())
        choices = meta.get("values") or meta.get("choices") or meta.get("enum")
        has_choices = (
            isinstance(choices, Sequence)
            and not isinstance(choices, (str, bytes))
            and len(choices) > 0
        )
        if not has_choices and key_norm in aliases_norm:
            canon_type, canon_val = aliases_norm[key_norm]
            out.append(
                CustomFieldEntry(
                    key=key,
                    label=label,
                    field_type=canon_type,
                    value=canon_val,
                )
            )
            continue
        if has_choices:
            val_str = str(rng.choice(list(choices)))
        elif ftype == "currency":
            lo = int(round(float(meta.get("min", 25.0)) * 100))
            hi = int(round(float(meta.get("max", 4500.0)) * 100))
            if hi < lo:
                hi = lo
            sym = str(meta.get("symbol") or currency_symbol)
            val_str = format_money(_money_from_cents(rng.randint(lo, hi)), sym)
        elif ftype == "decimal":
            lo = int(round(float(meta.get("min", 1.0)) * 100))
            hi = int(round(float(meta.get("max", 999.0)) * 100))
            if hi < lo:
                hi = lo
            val_str = f"{_money_from_cents(rng.randint(lo, hi)):.2f}"
        elif ftype == "int":
            lo = int(meta.get("min", 1))
            hi = int(meta.get("max", 9999))
            if hi < lo:
                hi = lo
            val_str = str(rng.randint(lo, hi))
        elif ftype == "date":
            val_str = sample_iso_date(rng)
        elif ftype == "bool":
            val_str = "Yes" if rng.random() < 0.5 else "No"
        else:
            prefix = str(meta.get("prefix") or key[:3].upper())
            val_str = f"{prefix}-{rng.randint(1000, 9999)}"
        out.append(CustomFieldEntry(key=key, label=label, field_type=ftype, value=val_str))
    return out


# ---------------------------------------------------------------------------
# Family-specific structured data samplers
# ---------------------------------------------------------------------------


def _line_count_for_difficulty(difficulty: str, rng: random.Random, *, lo: int, hi: int) -> int:
    if difficulty == "easy":
        return lo
    if difficulty == "hard":
        return hi
    if difficulty == "medium":
        return max(lo, min(hi, (lo + hi) // 2))
    return rng.randint(lo, hi)


def sample_invoice_data(
    rng: random.Random,
    *,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
    is_gst: bool | None = None,
    inter_state: bool | None = None,
    vendor_state_code: str | int | None = None,
    buyer_state_code: str | int | None = None,
    state_codes: Sequence[str | int] | Mapping[str, Any] | None = None,
    reverse_charge: bool | None = None,
    n_items: int | None = None,
) -> dict[str, Any]:
    """Generate a mathematically reconciled commercial (or Indian GST) invoice payload."""
    schema_keys = {k.lower() for k, _ft, _m in _parse_field_schema_entries(field_schema)}
    gst_mode = bool(
        is_gst is True
        or (
            is_gst is None
            and (
                bool(schema_keys & _GST_SCHEMA_SIGNAL_KEYS)
                or inter_state is not None
                or vendor_state_code is not None
                or buyer_state_code is not None
                or state_codes is not None
                or reverse_charge is True
            )
        )
    )

    if gst_mode:
        supplier, buyer_co = _resolve_gst_state_pair(
            rng,
            inter_state=inter_state,
            vendor_state_code=vendor_state_code,
            buyer_state_code=buyer_state_code,
            state_codes=state_codes,
        )
        vendor = {**supplier, "tax_id": supplier["gstin"]}
        buyer = {**buyer_co, "tax_id": buyer_co["gstin"]}
        currency_code, symbol = ("INR", "₹")
        is_inter = supplier["state_code"] != buyer_co["state_code"]
    else:
        vendor = rng.choice(COMPANIES)
        other_companies = [c for c in COMPANIES if c["name"] != vendor["name"]]
        buyer = rng.choice(other_companies)
        currency_code, symbol = rng.choice(CURRENCIES)
        is_inter = False

    issue_date = sample_iso_date(rng)
    issue_dt = date.fromisoformat(issue_date)
    due_days = rng.choice((15, 30, 45))
    due_date = (issue_dt + timedelta(days=due_days)).isoformat()
    invoice_number = f"INV-{issue_dt.year}-{rng.randint(10000, 99999)}"
    po_number = f"PO-{rng.randint(20000, 99999)}"

    eff_n_items = (
        max(1, min(len(INVOICE_ITEMS), int(n_items)))
        if n_items is not None
        else _line_count_for_difficulty(difficulty, rng, lo=3, hi=6)
    )
    chosen_items = rng.sample(INVOICE_ITEMS, k=eff_n_items)
    lines: list[dict[str, Any]] = []
    subtotal = Decimal("0.00")
    fmt_amt = format_indian_currency if gst_mode else (lambda val: format_money(val, symbol))
    for idx, (sku, desc, lo_c, hi_c) in enumerate(chosen_items):
        qty = rng.randint(1, 8)
        unit_price = _money_from_cents(rng.randint(lo_c, hi_c))
        line_total = (unit_price * qty).quantize(_CENT, rounding=ROUND_HALF_UP)
        subtotal += line_total
        lines.append(
            {
                "index": idx,
                "sku": sku,
                "description": desc,
                "qty": qty,
                "unit_price": unit_price,
                "unit_price_str": fmt_amt(unit_price),
                "line_total": line_total,
                "line_total_str": fmt_amt(line_total),
            }
        )

    if gst_mode:
        is_rcm = bool(reverse_charge) if reverse_charge is not None else False
        gst_rate_pct = rng.choice(_POSITIVE_GST_SLAB_RATES_PCT)
        tax_rate_pct = Decimal(gst_rate_pct).quantize(_CENT, rounding=ROUND_HALF_UP)
        gst_split = compute_gst_split(
            subtotal, gst_rate_pct, vendor["state_code"], buyer["state_code"]
        )
        cgst_amt = gst_split["cgst"]
        sgst_amt = gst_split["sgst"]
        igst_amt = gst_split["igst"]
        tax_amount = gst_split["total_tax"]
        # Under GST Reverse Charge (RCM), tax is remitted directly by the recipient rather than
        # collected by the supplier, so invoice payable grand_total equals taxable subtotal.
        grand_total = (
            subtotal.quantize(_CENT, rounding=ROUND_HALF_UP)
            if is_rcm
            else (subtotal + tax_amount).quantize(_CENT, rounding=ROUND_HALF_UP)
        )
        fy_start = issue_dt.year if issue_dt.month >= 4 else issue_dt.year - 1
        fy_str = f"{fy_start}-{str(fy_start + 1)[-2:]}"
        irn = generate_irn(
            rng, supplier_gstin=vendor["gstin"], invoice_number=invoice_number, fy=fy_str
        )
        eway_bill = generate_eway_bill(rng)
        place_of_supply = f"{buyer['state']} ({buyer['state_code']})"
    else:
        is_rcm = False
        tax_bps = rng.choice(TAX_RATES_BPS)
        tax_rate_pct = (Decimal(tax_bps) / Decimal(100)).quantize(_CENT, rounding=ROUND_HALF_UP)
        tax_amount = (subtotal * Decimal(tax_bps) / Decimal(10_000)).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
        grand_total = (subtotal + tax_amount).quantize(_CENT, rounding=ROUND_HALF_UP)
        cgst_amt = Decimal("0.00")
        sgst_amt = Decimal("0.00")
        igst_amt = Decimal("0.00")
        irn = ""
        eway_bill = ""
        place_of_supply = ""

    subtotal_str = fmt_amt(subtotal)
    tax_amount_str = fmt_amt(tax_amount)
    grand_total_str = fmt_amt(grand_total)
    line_items_summary = "; ".join(
        f"{ln['description']} x{ln['qty']} ({ln['line_total_str']})" for ln in lines
    )
    invoice_builtin_keys = frozenset(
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
            *(("reverse_charge",) if (gst_mode and is_rcm) else ()),
            *(f"line_{ln['index']}_qty" for ln in lines),
            *(f"line_{ln['index']}_unit_price" for ln in lines),
            *(f"line_{ln['index']}_total" for ln in lines),
        }
    )
    invoice_aliases: dict[str, tuple[str, str]] = {
        "invoice_no": ("string", invoice_number),
        "invoice_id": ("string", invoice_number),
        "invoice_date": ("date", issue_date),
        "vendor_gstin": ("string", str(vendor["tax_id"])),
        "gstin": ("string", str(vendor["tax_id"])),
        "tax_id": ("string", str(vendor["tax_id"])),
        "vendor": ("string", str(vendor["name"])),
        "buyer": ("string", str(buyer["name"])),
        "currency": ("string", currency_code),
        "tax": ("currency", tax_amount_str),
        "total": ("currency", grand_total_str),
        "total_amount": ("currency", grand_total_str),
        "amount_due": ("currency", grand_total_str),
        "line_items": ("string", line_items_summary),
        "items": ("string", line_items_summary),
    }
    if gst_mode:
        invoice_aliases.update(
            {
                "buyer_gstin": ("string", str(buyer["gstin"])),
                "customer_gstin": ("string", str(buyer["gstin"])),
                "irn": ("string", irn),
                "eway_bill": ("string", eway_bill),
                "eway_bill_number": ("string", eway_bill),
                "place_of_supply": ("string", place_of_supply),
                "cgst": ("currency", format_indian_currency(cgst_amt)),
                "cgst_amount": ("currency", format_indian_currency(cgst_amt)),
                "cgst_total": ("currency", format_indian_currency(cgst_amt)),
                "sgst": ("currency", format_indian_currency(sgst_amt)),
                "sgst_amount": ("currency", format_indian_currency(sgst_amt)),
                "sgst_total": ("currency", format_indian_currency(sgst_amt)),
                "igst": ("currency", format_indian_currency(igst_amt)),
                "igst_amount": ("currency", format_indian_currency(igst_amt)),
                "igst_total": ("currency", format_indian_currency(igst_amt)),
                "reverse_charge": ("bool", "Yes" if is_rcm else "No"),
            }
        )

    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol=symbol,
        builtin_gt_keys=invoice_builtin_keys,
        builtin_aliases=invoice_aliases,
    )
    out_payload: dict[str, Any] = {
        "vendor": vendor,
        "buyer": buyer,
        "currency_code": currency_code,
        "currency_symbol": symbol,
        "invoice_number": invoice_number,
        "po_number": po_number,
        "issue_date": issue_date,
        "due_date": due_date,
        "payment_terms": f"Net {due_days}",
        "lines": lines,
        "subtotal": subtotal,
        "subtotal_str": subtotal_str,
        "tax_rate_pct": tax_rate_pct,
        "tax_rate_str": f"{tax_rate_pct:.2f}%",
        "tax_amount": tax_amount,
        "tax_amount_str": tax_amount_str,
        "grand_total": grand_total,
        "grand_total_str": grand_total_str,
        "custom_fields": custom_fields,
        "is_gst": gst_mode,
    }
    if gst_mode:
        out_payload.update(
            {
                "is_inter_state": is_inter,
                "cgst_total": cgst_amt,
                "cgst_total_str": format_indian_currency(cgst_amt),
                "sgst_total": sgst_amt,
                "sgst_total_str": format_indian_currency(sgst_amt),
                "igst_total": igst_amt,
                "igst_total_str": format_indian_currency(igst_amt),
                "irn": irn,
                "eway_bill": eway_bill,
                "place_of_supply": place_of_supply,
                "reverse_charge": "Yes" if is_rcm else "No",
            }
        )
    return out_payload


def sample_receipt_data(
    rng: random.Random,
    *,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a mathematically reconciled 58mm/80mm thermal receipt payload."""
    merchant = rng.choice(RECEIPT_MERCHANTS)
    symbol = "$"
    tx_date = sample_iso_date(rng)
    tx_time = f"{rng.randint(8, 20):02d}:{rng.randint(0, 59):02d}"
    receipt_no = f"RCP-{rng.randint(100000, 999999)}"
    cashier = f"CLK-{rng.randint(10, 99)}"

    n_items = _line_count_for_difficulty(difficulty, rng, lo=3, hi=6)
    chosen = rng.sample(RECEIPT_ITEMS, k=n_items)
    lines: list[dict[str, Any]] = []
    subtotal = Decimal("0.00")
    for idx, (name, lo_c, hi_c) in enumerate(chosen):
        qty = rng.randint(1, 3)
        unit_price = _money_from_cents(rng.randint(lo_c, hi_c))
        line_total = (unit_price * qty).quantize(_CENT, rounding=ROUND_HALF_UP)
        subtotal += line_total
        lines.append(
            {
                "index": idx,
                "name": name,
                "qty": qty,
                "unit_price": unit_price,
                "unit_price_str": format_money(unit_price, symbol),
                "line_total": line_total,
                "line_total_str": format_money(line_total, symbol),
            }
        )

    tax_bps = rng.choice((650, 750, 825, 950))
    tax_amount = (subtotal * Decimal(tax_bps) / Decimal(10_000)).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    total = (subtotal + tax_amount).quantize(_CENT, rounding=ROUND_HALF_UP)
    # Round up tender to next multiple of $10 >= total.
    tender_dollars = ((int(total) // 10) + 1) * 10
    tendered = Decimal(tender_dollars).quantize(_CENT, rounding=ROUND_HALF_UP)
    change_due = (tendered - total).quantize(_CENT, rounding=ROUND_HALF_UP)
    payment_method = rng.choice(("CASH", "VISA **** 4821", "MASTERCARD **** 1904"))

    subtotal_str = format_money(subtotal, symbol)
    tax_amount_str = format_money(tax_amount, symbol)
    total_str = format_money(total, symbol)
    receipt_lines_summary = "; ".join(
        f"{ln['name']} x{ln['qty']} ({ln['line_total_str']})" for ln in lines
    )
    receipt_builtin_keys = frozenset(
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
            *(f"item_{ln['index']}_qty" for ln in lines),
            *(f"item_{ln['index']}_total" for ln in lines),
        }
    )
    receipt_aliases: dict[str, tuple[str, str]] = {
        "vendor_name": ("string", str(merchant["name"])),
        "merchant": ("string", str(merchant["name"])),
        "receipt_number": ("string", receipt_no),
        "date": ("date", tx_date),
        "receipt_date": ("date", tx_date),
        "tax": ("currency", tax_amount_str),
        "grand_total": ("currency", total_str),
        "total_amount": ("currency", total_str),
        "line_items": ("string", receipt_lines_summary),
        "items": ("string", receipt_lines_summary),
    }

    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol=symbol,
        builtin_gt_keys=receipt_builtin_keys,
        builtin_aliases=receipt_aliases,
    )
    return {
        "merchant": merchant,
        "receipt_no": receipt_no,
        "tx_date": tx_date,
        "tx_time": tx_time,
        "cashier": cashier,
        "lines": lines,
        "subtotal": subtotal,
        "subtotal_str": subtotal_str,
        "tax_amount": tax_amount,
        "tax_amount_str": tax_amount_str,
        "total": total,
        "total_str": total_str,
        "tendered": tendered,
        "tendered_str": format_money(tendered, symbol),
        "change_due": change_due,
        "change_due_str": format_money(change_due, symbol),
        "payment_method": payment_method,
        "custom_fields": custom_fields,
    }


def sample_table_data(
    rng: random.Random,
    *,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a reconciled multi-column financial/inventory table payload."""
    scenario = rng.choice(TABLE_SCENARIOS)
    symbol = scenario["currency_symbol"]
    report_date = sample_iso_date(rng)
    report_id = f"RPT-{rng.randint(1000, 9999)}"
    n_rows = _line_count_for_difficulty(difficulty, rng, lo=4, hi=len(scenario["rows"]))
    row_names = list(scenario["rows"][:n_rows])
    metric_cols = list(scenario["metric_cols"])

    col_totals = [Decimal("0.00") for _ in metric_cols]
    rows: list[dict[str, Any]] = []
    grand_total = Decimal("0.00")

    for r_idx, r_name in enumerate(row_names):
        vals: list[Decimal] = []
        row_sum = Decimal("0.00")
        for c_idx in range(len(metric_cols)):
            v = _money_from_cents(rng.randint(120_000, 980_000))
            vals.append(v)
            row_sum += v
            col_totals[c_idx] += v
        grand_total += row_sum
        rows.append(
            {
                "index": r_idx,
                "label": r_name,
                "values": vals,
                "value_strs": [format_money(v, symbol) for v in vals],
                "row_total": row_sum,
                "row_total_str": format_money(row_sum, symbol),
            }
        )

    grand_total_str = format_money(grand_total, symbol)
    table_builtin_keys = frozenset(
        {
            "report_id",
            "report_date",
            "grand_total",
            *(f"r{row['index']}_c{c_idx}" for row in rows for c_idx in range(len(metric_cols))),
            *(f"r{row['index']}_total" for row in rows),
            *(f"col_{c_idx}_total" for c_idx in range(len(metric_cols))),
        }
    )
    table_aliases: dict[str, tuple[str, str]] = {
        "total": ("currency", grand_total_str),
        "total_amount": ("currency", grand_total_str),
        "date": ("date", report_date),
    }

    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol=symbol,
        builtin_gt_keys=table_builtin_keys,
        builtin_aliases=table_aliases,
    )
    return {
        "title": scenario["title"],
        "subtitle": scenario["subtitle"],
        "report_id": report_id,
        "report_date": report_date,
        "unit_col": scenario["unit_col"],
        "metric_cols": metric_cols,
        "rows": rows,
        "col_totals": col_totals,
        "col_total_strs": [format_money(v, symbol) for v in col_totals],
        "grand_total": grand_total,
        "grand_total_str": grand_total_str,
        "custom_fields": custom_fields,
    }


def sample_kyc_form_data(
    rng: random.Random,
    *,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a structured KYC / intake form payload with typed fields and checkboxes."""
    person = rng.choice(PEOPLE)
    application_id = f"KYC-APP-{rng.randint(100000, 999999)}"
    submission_date = sample_iso_date(rng)
    account_tier = rng.choice(("Standard Retail", "Premier Private", "Corporate Treasury"))
    annual_income = _money_from_cents(rng.randint(4_500_000, 35_000_000))
    risk_score = rng.randint(10, 95)
    pep_status = rng.random() < 0.25
    tax_resident = rng.random() < 0.80
    consent_signed = True

    annual_income_str = format_money(annual_income, "$")
    kyc_builtin_keys = frozenset(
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
    kyc_aliases: dict[str, tuple[str, str]] = {
        "name": ("string", str(person["name"])),
        "applicant_name": ("string", str(person["name"])),
        "dob": ("date", str(person["dob"])),
        "income": ("currency", annual_income_str),
        "date": ("date", submission_date),
    }

    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol="$",
        builtin_gt_keys=kyc_builtin_keys,
        builtin_aliases=kyc_aliases,
    )
    return {
        "application_id": application_id,
        "submission_date": submission_date,
        "full_name": person["name"],
        "date_of_birth": person["dob"],
        "nationality": person["nationality"],
        "id_number": person["id_number"],
        "phone": person["phone"],
        "email": person["email"],
        "address": person["address"],
        "occupation": person["occupation"],
        "account_tier": account_tier,
        "annual_income": annual_income,
        "annual_income_str": annual_income_str,
        "risk_score": risk_score,
        "pep_status": pep_status,
        "tax_resident": tax_resident,
        "consent_signed": consent_signed,
        "difficulty": difficulty,
        "custom_fields": custom_fields,
    }


def sample_article_data(
    rng: random.Random,
    *,
    split: str = "train",
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a 2- or 3-column printed article payload from split-disjoint topic pools."""
    pool_bucket = "test" if split == "test" else "train_validation"
    topic = rng.choice(ARTICLE_POOLS[pool_bucket])
    issue_no = rng.randint(12, 98)
    columns = 3 if difficulty == "hard" else (2 if difficulty == "easy" else rng.choice((2, 3)))
    n_paras = 3 if difficulty == "easy" else (4 if difficulty == "medium" else 5)
    paragraphs = list(topic["paragraphs"][:n_paras])
    article_builtin_keys = frozenset(
        {"section_name", "issue_no", "publish_date", "headline", "byline"}
    )
    article_aliases: dict[str, tuple[str, str]] = {
        "section": ("string", str(topic["section"])),
        "title": ("string", str(topic["headline"])),
        "author": ("string", str(topic["byline"])),
        "date": ("date", str(topic["date"])),
    }
    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol="$",
        builtin_gt_keys=article_builtin_keys,
        builtin_aliases=article_aliases,
    )
    return {
        "section": topic["section"],
        "headline": topic["headline"],
        "byline": topic["byline"],
        "publish_date": topic["date"],
        "issue_no": f"Vol. {rng.randint(4, 19)}, Issue {issue_no}",
        "caption": topic["caption"],
        "columns": columns,
        "paragraphs": paragraphs,
        "custom_fields": custom_fields,
    }


def sample_bank_statement_data(
    rng: random.Random,
    *,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a mathematically reconciled bank statement payload."""
    bank = rng.choice(BANK_NAMES)
    holder = rng.choice(COMPANIES)
    symbol = "$"
    period_start_iso = sample_iso_date(rng, start_year=2024, span_days=300)
    period_start = date.fromisoformat(period_start_iso)
    period_end = period_start + timedelta(days=29)
    statement_id = f"STMT-{period_end.year}{period_end.month:02d}-{rng.randint(1000, 9999)}"
    account_number = f"XXXX-XXXX-{rng.randint(1000, 9999)}"

    opening_balance = _money_from_cents(rng.randint(800_000, 4_500_000))
    running = opening_balance
    total_credits = Decimal("0.00")
    total_debits = Decimal("0.00")

    n_tx = _line_count_for_difficulty(difficulty, rng, lo=4, hi=7)
    transactions: list[dict[str, Any]] = []
    for idx in range(n_tx):
        tx_dt = period_start + timedelta(days=min(28, 2 + idx * 4))
        is_credit = (idx % 3 == 0)
        if is_credit:
            desc = rng.choice(BANK_CREDITS)
            amount = _money_from_cents(rng.randint(75_000, 450_000))
            running = (running + amount).quantize(_CENT, rounding=ROUND_HALF_UP)
            total_credits = (total_credits + amount).quantize(_CENT, rounding=ROUND_HALF_UP)
            debit_str = "-"
            credit_str = format_money(amount, symbol)
        else:
            desc = rng.choice(BANK_DEBITS)
            max_debit_c = max(15_000, min(280_000, int(running * 25)))
            amount = _money_from_cents(rng.randint(12_000, max_debit_c))
            running = (running - amount).quantize(_CENT, rounding=ROUND_HALF_UP)
            total_debits = (total_debits + amount).quantize(_CENT, rounding=ROUND_HALF_UP)
            debit_str = format_money(amount, symbol)
            credit_str = "-"
        transactions.append(
            {
                "index": idx,
                "date": tx_dt.isoformat(),
                "description": desc,
                "is_credit": is_credit,
                "amount": amount,
                "debit_str": debit_str,
                "credit_str": credit_str,
                "balance": running,
                "balance_str": format_money(running, symbol),
            }
        )

    closing_balance = (opening_balance + total_credits - total_debits).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    assert closing_balance == running

    closing_balance_str = format_money(closing_balance, symbol)
    tx_summary = "; ".join(
        f"{tx['date']} {tx['description']} ({tx['balance_str']})" for tx in transactions
    )
    bank_builtin_keys = frozenset(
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
            *(f"tx_{tx['index']}_balance" for tx in transactions),
        }
    )
    bank_aliases: dict[str, tuple[str, str]] = {
        "account_no": ("string", account_number),
        "holder_name": ("string", str(holder["name"])),
        "start_date": ("date", period_start.isoformat()),
        "end_date": ("date", period_end.isoformat()),
        "ending_balance": ("currency", closing_balance_str),
        "balance": ("currency", closing_balance_str),
        "transactions": ("string", tx_summary),
    }

    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol=symbol,
        builtin_gt_keys=bank_builtin_keys,
        builtin_aliases=bank_aliases,
    )
    return {
        "bank": bank,
        "holder": holder,
        "statement_id": statement_id,
        "account_number": account_number,
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "opening_balance": opening_balance,
        "opening_balance_str": format_money(opening_balance, symbol),
        "total_credits": total_credits,
        "total_credits_str": format_money(total_credits, symbol),
        "total_debits": total_debits,
        "total_debits_str": format_money(total_debits, symbol),
        "closing_balance": closing_balance,
        "closing_balance_str": closing_balance_str,
        "transactions": transactions,
        "custom_fields": custom_fields,
    }


def sample_latex_sheet_data(
    rng: random.Random,
    *,
    split: str = "train",
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a mathematical equation sheet payload with split-disjoint LaTeX pools."""
    pool_bucket = "test" if split == "test" else "train_validation"
    tier = difficulty if difficulty in ("easy", "medium", "hard") else rng.choice(("easy", "medium", "hard"))
    exprs_pool = LATEX_POOLS[pool_bucket][tier]
    primary_expr = rng.choice(exprs_pool)
    sheet_id = f"MATH-{rng.randint(1000, 9999)}"
    sheet_date = sample_iso_date(rng)
    course = rng.choice(
        (
            "Applied Analysis & Differential Equations",
            "Linear Algebra & Spectral Methods",
            "Statistical Inference & Information Theory",
            "Mathematical Physics Problem Set",
        )
    )
    latex_builtin_keys = frozenset({"sheet_id", "sheet_date", "difficulty_tier", "formula_0"})
    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol="$",
        builtin_gt_keys=latex_builtin_keys,
    )
    return {
        "sheet_id": sheet_id,
        "sheet_date": sheet_date,
        "course": course,
        "tier": tier,
        "primary_expression": primary_expr,
        "expressions": (primary_expr,),
        "note": "Verify exact symbolic equivalence and boundary conditions before submission.",
        "custom_fields": custom_fields,
    }


def sample_indic_letter_data(
    rng: random.Random,
    *,
    split: str = "train",
    language: str = "hi",
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a synthetic official Indic script letter/notice payload from split-disjoint pools."""
    pool_bucket = "test" if split == "test" else "train_validation"
    bucket_pools = INDIC_POOLS[pool_bucket]
    code = normalize_language_code(language)
    if code not in bucket_pools:
        code = rng.choice(tuple(bucket_pools.keys()))
    script, lang_name = INDIC_LANGUAGE_SCRIPTS[code]
    entry = rng.choice(bucket_pools[code])
    ref_no = f"IND-{code.upper()}-{rng.randint(10000, 99999)}"
    letter_date = sample_iso_date(rng)
    indic_builtin_keys = frozenset(
        {"organization", "ref_no", "letter_date", "recipient", "signatory"}
    )
    indic_aliases: dict[str, tuple[str, str]] = {
        "org": ("string", str(entry["org"])),
        "reference_number": ("string", ref_no),
        "date": ("date", letter_date),
    }
    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol="₹",
        builtin_gt_keys=indic_builtin_keys,
        builtin_aliases=indic_aliases,
    )
    return {
        "language": code,
        "language_name": lang_name,
        "script": script,
        "ref_no": ref_no,
        "letter_date": letter_date,
        "org": entry["org"],
        "office": entry["office"],
        "title": entry["title"],
        "recipient": entry["recipient"],
        "subject": entry["subject"],
        "paragraphs": entry["paragraphs"],
        "signatory": entry["signatory"],
        "difficulty": difficulty,
        "custom_fields": custom_fields,
    }


# ---------------------------------------------------------------------------
# V2 Production-Grade Samplers (GST Tax Invoice, Dense Bank Statement,
# Clinical Pathology Lab Report, Dense Insurance/Customs/KYC Forms)
# ---------------------------------------------------------------------------


def sample_gst_invoice_data(
    rng: random.Random,
    *,
    skin: str = "tally",
    n_lines: int | None = None,
    inter_state: bool | None = None,
    vendor_state_code: str | int | None = None,
    buyer_state_code: str | int | None = None,
    state_codes: Sequence[str | int] | Mapping[str, Any] | None = None,
    reverse_charge: bool | None = None,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a production-grade Indian B2B GST tax invoice (12–25 lines, HSN/SAC summary, CGST/SGST vs IGST)."""
    supplier, buyer = _resolve_gst_state_pair(
        rng,
        inter_state=inter_state,
        vendor_state_code=vendor_state_code,
        buyer_state_code=buyer_state_code,
        state_codes=state_codes,
    )
    bank = rng.choice(INDIAN_BANKS)

    is_inter = supplier["state_code"] != buyer["state_code"]
    is_rcm = bool(reverse_charge) if reverse_charge is not None else (rng.random() < 0.18)

    issue_date = sample_iso_date(rng, start_year=2025, span_days=360)
    issue_dt = date.fromisoformat(issue_date)
    fy_start = issue_dt.year if issue_dt.month >= 4 else issue_dt.year - 1
    fy_str = f"{fy_start}-{str(fy_start + 1)[-2:]}"
    due_days = rng.choice((15, 30, 45, 60))
    due_date = (issue_dt + timedelta(days=due_days)).isoformat()

    inv_prefix = rng.choice(("GST", "INV", "TI", "TAX"))
    invoice_number = f"{inv_prefix}/{fy_str}/{rng.randint(1001, 9999)}"
    po_number = f"PO/{fy_str}/{rng.randint(2000, 9999)}"
    ack_no = f"{rng.randint(112000000000000, 199999999999999)}"
    irn = generate_irn(rng, supplier_gstin=supplier["gstin"], invoice_number=invoice_number, fy=fy_str)

    if n_lines is not None:
        line_count = max(1, int(n_lines))
    else:
        line_count = _line_count_for_difficulty(difficulty, rng, lo=12, hi=25)
    if line_count <= len(HSN_SAC_CATALOG):
        chosen = rng.sample(HSN_SAC_CATALOG, k=line_count)
    else:
        chosen = list(rng.sample(HSN_SAC_CATALOG, k=len(HSN_SAC_CATALOG)))
        while len(chosen) < line_count:
            chosen.append(rng.choice(HSN_SAC_CATALOG))

    lines: list[dict[str, Any]] = []
    hsn_agg: dict[tuple[str, int], dict[str, Decimal]] = {}
    subtotal = Decimal("0.00")
    total_cgst = Decimal("0.00")
    total_sgst = Decimal("0.00")
    total_igst = Decimal("0.00")

    for idx, item in enumerate(chosen):
        qty = rng.randint(1, 15)
        rate = Decimal(rng.randint(int(item["min_inr"]), int(item["max_inr"]))).quantize(
            _CENT, rounding=ROUND_HALF_UP
        )
        taxable = (rate * qty).quantize(_CENT, rounding=ROUND_HALF_UP)
        gst_rate = int(item["gst_rate"])
        split = compute_gst_split(taxable, gst_rate, supplier["state_code"], buyer["state_code"])
        line_cgst = split["cgst"]
        line_sgst = split["sgst"]
        if not is_inter and line_cgst > line_sgst and total_cgst > total_sgst:
            # Balance odd-paisa rounding across lines so cumulative |CGST - SGST| <= 0.01.
            line_cgst, line_sgst = line_sgst, line_cgst
        line_gross = (taxable + split["total_tax"]).quantize(_CENT, rounding=ROUND_HALF_UP)

        subtotal += taxable
        total_cgst += line_cgst
        total_sgst += line_sgst
        total_igst += split["igst"]

        hsn_key = (str(item["code"]), gst_rate)
        if hsn_key not in hsn_agg:
            hsn_agg[hsn_key] = {
                "taxable": Decimal("0.00"),
                "cgst": Decimal("0.00"),
                "sgst": Decimal("0.00"),
                "igst": Decimal("0.00"),
                "total_tax": Decimal("0.00"),
            }
        hsn_agg[hsn_key]["taxable"] += taxable
        hsn_agg[hsn_key]["cgst"] += line_cgst
        hsn_agg[hsn_key]["sgst"] += line_sgst
        hsn_agg[hsn_key]["igst"] += split["igst"]
        hsn_agg[hsn_key]["total_tax"] += split["total_tax"]

        lines.append(
            {
                "index": idx,
                "sku": f"ITEM-{idx + 1:02d}",
                "hsn": str(item["code"]),
                "kind": str(item["kind"]),
                "description": str(item["desc"]),
                "unit": str(item["unit"]),
                "qty": qty,
                "unit_price": rate,
                "unit_price_str": format_indian_currency(rate),
                "taxable": taxable,
                "taxable_str": format_indian_currency(taxable),
                "gst_rate": gst_rate,
                "cgst_rate": 0 if is_inter else gst_rate / 2,
                "sgst_rate": 0 if is_inter else gst_rate / 2,
                "igst_rate": gst_rate if is_inter else 0,
                "gst_rate_label": format_gst_rate_label(gst_rate, is_inter_state=is_inter),
                "cgst": line_cgst,
                "sgst": line_sgst,
                "igst": split["igst"],
                "line_total": taxable,
                "line_total_str": format_indian_currency(taxable),
                "line_gross": line_gross,
                "line_gross_str": format_indian_currency(line_gross),
            }
        )

    tax_amount = (total_cgst + total_sgst + total_igst).quantize(_CENT, rounding=ROUND_HALF_UP)
    # Under GST Reverse Charge (RCM), recipient remits GST directly; supplier invoice payable total is subtotal.
    grand_total = (
        subtotal.quantize(_CENT, rounding=ROUND_HALF_UP)
        if is_rcm
        else (subtotal + tax_amount).quantize(_CENT, rounding=ROUND_HALF_UP)
    )
    eway_bill = generate_eway_bill(rng) if grand_total >= Decimal("50000.00") else "N/A"
    amount_words = amount_to_indian_words(grand_total)

    hsn_summary: list[dict[str, Any]] = []
    for (hsn_code, rate_pct), agg in sorted(hsn_agg.items()):
        hsn_summary.append(
            {
                "hsn": hsn_code,
                "gst_rate": rate_pct,
                "taxable": agg["taxable"],
                "taxable_str": format_indian_currency(agg["taxable"]),
                "cgst_rate": 0 if is_inter else rate_pct / 2,
                "sgst_rate": 0 if is_inter else rate_pct / 2,
                "igst_rate": rate_pct if is_inter else 0,
                "cgst": agg["cgst"],
                "cgst_str": format_indian_currency(agg["cgst"]),
                "sgst": agg["sgst"],
                "sgst_str": format_indian_currency(agg["sgst"]),
                "igst": agg["igst"],
                "igst_str": format_indian_currency(agg["igst"]),
                "total_tax": agg["total_tax"],
                "total_tax_str": format_indian_currency(agg["total_tax"]),
            }
        )

    qr_payload = (
        f"SellerGstin:{supplier['gstin']}|BuyerGstin:{buyer['gstin']}|DocNo:{invoice_number}|"
        f"DocDt:{issue_date}|TotInvVal:{grand_total:.2f}|ItemCnt:{len(lines)}|"
        f"MainHsnCode:{lines[0]['hsn']}|Irn:{irn}"
    )

    bank_account_no = f"{rng.randint(1000, 9999)}{rng.randint(10000000, 99999999)}"
    vehicle_no = f"{INDIAN_STATE_CODES[supplier['state_code']][1]}{rng.randint(1, 49):02d}{rng.choice(('AB', 'CD', 'EK', 'MH', 'TR'))}{rng.randint(1000, 9999)}"

    gst_aliases: dict[str, tuple[str, str]] = {
        "invoice_no": ("string", invoice_number),
        "invoice_id": ("string", invoice_number),
        "invoice_date": ("date", issue_date),
        "customer_name": ("string", str(buyer["name"])),
        "customer_gstin": ("string", str(buyer["gstin"])),
        "gstin": ("string", str(supplier["gstin"])),
        "eway_bill_number": ("string", eway_bill),
        "cgst_amount": ("currency", format_indian_currency(total_cgst)),
        "sgst_amount": ("currency", format_indian_currency(total_sgst)),
        "igst_amount": ("currency", format_indian_currency(total_igst)),
        "total": ("currency", format_indian_currency(grand_total)),
        "total_amount": ("currency", format_indian_currency(grand_total)),
        "currency": ("string", "INR"),
        "currency_code": ("string", "INR"),
    }
    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol="₹",
        builtin_gt_keys=frozenset(
            {
                "vendor_name",
                "vendor_gstin",
                "vendor_tax_id",
                "buyer_name",
                "buyer_gstin",
                "invoice_number",
                "po_number",
                "issue_date",
                "due_date",
                "place_of_supply",
                "reverse_charge",
                "irn",
                "ack_number",
                "eway_bill",
                "bank_name",
                "bank_account_no",
                "bank_ifsc",
                "subtotal",
                "cgst_total",
                "sgst_total",
                "igst_total",
                "tax_amount",
                "grand_total",
                "amount_in_words",
            }
        ),
        builtin_aliases=gst_aliases,
    )

    return {
        "skin": str(skin).strip().lower(),
        "is_gst": True,
        "vendor": supplier,
        "buyer": buyer,
        "bank": {**bank, "account_number": bank_account_no},
        "currency_code": "INR",
        "currency_symbol": "₹",
        "invoice_number": invoice_number,
        "po_number": po_number,
        "issue_date": issue_date,
        "due_date": due_date,
        "payment_terms": f"Net {due_days} Days",
        "place_of_supply": f"{buyer['state']} ({buyer['state_code']})",
        "is_inter_state": is_inter,
        "reverse_charge": "Yes" if is_rcm else "No",
        "irn": irn,
        "ack_number": ack_no,
        "eway_bill": eway_bill,
        "vehicle_no": vehicle_no,
        "qr_payload": qr_payload,
        "lines": lines,
        "hsn_summary": hsn_summary,
        "subtotal": subtotal,
        "subtotal_str": format_indian_currency(subtotal),
        "cgst_total": total_cgst,
        "cgst_total_str": format_indian_currency(total_cgst),
        "sgst_total": total_sgst,
        "sgst_total_str": format_indian_currency(total_sgst),
        "igst_total": total_igst,
        "igst_total_str": format_indian_currency(total_igst),
        "tax_amount": tax_amount,
        "tax_amount_str": format_indian_currency(tax_amount),
        "grand_total": grand_total,
        "grand_total_str": format_indian_currency(grand_total),
        "amount_in_words": amount_words,
        "custom_fields": custom_fields,
    }


def sample_dense_bank_statement_data(
    rng: random.Random,
    *,
    n_transactions: int | None = None,
    currency: str = "INR",
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a dense 30–90 transaction bank statement with cheque numbers, UPI/NEFT refs, and exact balance."""
    use_inr = str(currency or "INR").strip().upper() == "INR"
    bank = rng.choice(INDIAN_BANKS if use_inr else BANK_NAMES)
    holder = rng.choice(INDIAN_COMPANIES if use_inr else COMPANIES)
    symbol = "₹" if use_inr else "$"
    fmt_fn = format_indian_currency if use_inr else (lambda v: format_money(v, symbol))

    period_start_iso = sample_iso_date(rng, start_year=2025, span_days=280)
    period_start = date.fromisoformat(period_start_iso)
    period_end = period_start + timedelta(days=89)
    statement_id = f"STMT-{period_end.year}{period_end.month:02d}-{rng.randint(10000, 99999)}"
    account_number = f"{rng.randint(1000, 9999)}-{rng.randint(1000, 9999)}-{rng.randint(1000, 9999)}"
    ifsc = str(bank.get("ifsc") or bank.get("routing") or generate_ifsc(rng))

    opening_balance = _money_from_cents(rng.randint(25_000_000, 180_000_000))
    running = opening_balance
    total_credits = Decimal("0.00")
    total_debits = Decimal("0.00")

    if n_transactions is not None:
        n_tx = max(5, int(n_transactions))
    else:
        n_tx = _line_count_for_difficulty(difficulty, rng, lo=30, hi=75)

    transactions: list[dict[str, Any]] = []
    for idx in range(n_tx):
        day_offset = int(round((idx / max(1, n_tx - 1)) * 88))
        tx_dt = period_start + timedelta(days=day_offset)
        is_credit = (idx % 3 == 0) or (running < Decimal("50000.00"))
        channel = rng.choice(("UPI", "NEFT", "IMPS", "RTGS", "CHQ"))
        if channel == "CHQ":
            chq_no = f"{rng.randint(100001, 999999)}"
            ref_no = f"CHQ/{chq_no}"
        elif channel == "UPI":
            chq_no = "-"
            ref_no = f"UPI/{rng.randint(400000000000, 499999999999)}"
        else:
            chq_no = "-"
            ref_no = f"{channel}{tx_dt.strftime('%y%m%d')}{rng.randint(100000, 999999)}"

        if is_credit:
            desc = f"{rng.choice(BANK_CREDITS)} [{ref_no}]"
            amount = _money_from_cents(rng.randint(150_000, 9_500_000))
            running = (running + amount).quantize(_CENT, rounding=ROUND_HALF_UP)
            total_credits = (total_credits + amount).quantize(_CENT, rounding=ROUND_HALF_UP)
            debit_str = "-"
            credit_str = fmt_fn(amount)
            signed_delta = amount
        else:
            desc = f"{rng.choice(BANK_DEBITS)} [{ref_no}]"
            max_debit_c = max(50_000, min(6_500_000, int(running * 20)))
            amount = _money_from_cents(rng.randint(45_000, max_debit_c))
            running = (running - amount).quantize(_CENT, rounding=ROUND_HALF_UP)
            total_debits = (total_debits + amount).quantize(_CENT, rounding=ROUND_HALF_UP)
            debit_str = fmt_fn(amount)
            credit_str = "-"
            signed_delta = -amount

        transactions.append(
            {
                "index": idx,
                "date": tx_dt.isoformat(),
                "value_date": tx_dt.isoformat(),
                "description": desc,
                "cheque_no": chq_no,
                "ref_no": ref_no,
                "is_credit": is_credit,
                "amount": amount,
                "signed_delta": signed_delta,
                "debit_str": debit_str,
                "credit_str": credit_str,
                "balance": running,
                "balance_str": fmt_fn(running),
            }
        )

    closing_balance = (opening_balance + total_credits - total_debits).quantize(
        _CENT, rounding=ROUND_HALF_UP
    )
    assert closing_balance == running

    custom_fields = generate_custom_field_values(
        field_schema or {},
        rng,
        currency_symbol=symbol,
    )
    return {
        "bank": bank,
        "holder": holder,
        "currency_code": "INR" if use_inr else "USD",
        "currency_symbol": symbol,
        "ifsc": ifsc,
        "statement_id": statement_id,
        "account_number": account_number,
        "account_type": rng.choice(("Current Account - Corporate", "Cash Credit Account", "Savings Premium")),
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "opening_balance": opening_balance,
        "opening_balance_str": fmt_fn(opening_balance),
        "total_credits": total_credits,
        "total_credits_str": fmt_fn(total_credits),
        "total_debits": total_debits,
        "total_debits_str": fmt_fn(total_debits),
        "closing_balance": closing_balance,
        "closing_balance_str": fmt_fn(closing_balance),
        "transactions": transactions,
        "custom_fields": custom_fields,
    }


def sample_clinical_lab_report_data(
    rng: random.Random,
    *,
    n_analytes: int | None = None,
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a clinical pathology lab report payload (25–60 analytes, ref ranges, H/L flags, units)."""
    lab = rng.choice(DIAGNOSTIC_LABS)
    patient = rng.choice(PEOPLE)
    report_id = f"LAB-{rng.randint(20250000, 20269999)}"
    uhid = f"UHID-{rng.randint(1000000, 9999999)}"
    sample_date = sample_iso_date(rng, start_year=2025, span_days=340)
    report_date = (date.fromisoformat(sample_date) + timedelta(days=rng.choice((0, 1)))).isoformat()
    patient_age = rng.randint(21, 74)
    patient_sex = rng.choice(("Male", "Female"))
    referring_doctor = rng.choice(
        (
            "Dr. Vikramaditya Rao, MD (Internal Medicine)",
            "Dr. Sunita Krishnan, DM (Endocrinology)",
            "Dr. Nikhil Deshmukh, MS (General Surgery)",
            "Dr. Anjali Chatterjee, MD (Cardiology)",
            "Dr. Pradeep Menon, MD (Family Medicine)",
        )
    )
    sample_type = rng.choice(("EDTA Whole Blood / Serum (Fasting)", "Serum + Fluoride Plasma (Fasting)"))

    if n_analytes is not None:
        count = max(12, min(len(LAB_ANALYTE_CATALOG), int(n_analytes)))
    else:
        count = _line_count_for_difficulty(difficulty, rng, lo=25, hi=55)

    selected = list(LAB_ANALYTE_CATALOG[:count])
    analytes: list[dict[str, Any]] = []
    abnormal_count = 0

    for idx, item in enumerate(selected):
        lo = float(item["lo"])
        hi = float(item["hi"])
        span = max(0.1, hi - lo)
        dec = int(item["dec"])
        roll = rng.random()
        if roll < 0.14:
            val = hi + rng.uniform(0.08 * span, 0.45 * span)
            flag = "H"
            abnormal_count += 1
        elif roll < 0.24 and lo > 0.0:
            val = max(0.01, lo - rng.uniform(0.08 * span, 0.35 * span))
            flag = "L"
            abnormal_count += 1
        else:
            val = rng.uniform(lo + 0.05 * span, hi - 0.05 * span)
            flag = "N"

        val_str = f"{val:.{dec}f}" if dec > 0 else f"{int(round(val))}"
        ref_str = f"{lo:.{dec}f} - {hi:.{dec}f}" if dec > 0 else f"{int(round(lo))} - {int(round(hi))}"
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

    # Guarantee at least one High ('H') and one Low ('L') abnormal analyte within the
    # visible single-page window (first 26 analytes) so H/L clinical flag traps are always testable.
    window_len = min(len(analytes), 26)
    has_hi = any(a["flag"] == "H" for a in analytes[:window_len])
    has_lo = any(a["flag"] == "L" for a in analytes[:window_len])
    if not has_hi and window_len > 0:
        cand_idx = next(
            (i for i in range(window_len) if analytes[i]["flag"] == "N"),
            0,
        )
        item = selected[cand_idx]
        lo, hi, dec = float(item["lo"]), float(item["hi"]), int(item["dec"])
        span = max(0.1, hi - lo)
        val = hi + rng.uniform(0.12 * span, 0.38 * span)
        analytes[cand_idx]["value"] = f"{val:.{dec}f}" if dec > 0 else f"{int(round(val))}"
        analytes[cand_idx]["flag"] = "H"
        analytes[cand_idx]["is_abnormal"] = True
        abnormal_count = sum(1 for a in analytes if a["is_abnormal"])
    if not has_lo and window_len > 1:
        cand_idx = next(
            (
                i
                for i in range(window_len)
                if analytes[i]["flag"] == "N" and float(selected[i]["lo"]) > 0.0
            ),
            None,
        )
        if cand_idx is not None:
            item = selected[cand_idx]
            lo, hi, dec = float(item["lo"]), float(item["hi"]), int(item["dec"])
            span = max(0.1, hi - lo)
            val = max(0.01, lo - rng.uniform(0.10 * span, 0.30 * span))
            analytes[cand_idx]["value"] = f"{val:.{dec}f}" if dec > 0 else f"{int(round(val))}"
            analytes[cand_idx]["flag"] = "L"
            analytes[cand_idx]["is_abnormal"] = True
            abnormal_count = sum(1 for a in analytes if a["is_abnormal"])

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
    return {
        "lab": lab,
        "report_id": report_id,
        "uhid": uhid,
        "patient_name": patient["name"],
        "patient_age": str(patient_age),
        "patient_sex": patient_sex,
        "patient_phone": patient["phone"],
        "referring_doctor": referring_doctor,
        "sample_type": sample_type,
        "sample_date": sample_date,
        "report_date": report_date,
        "nabl_accreditation": lab["nabl"],
        "pathologist_name": lab["pathologist"],
        "pathologist_reg_no": lab["reg_no"],
        "abnormal_count": abnormal_count,
        "analytes": analytes,
        "difficulty": difficulty,
        "custom_fields": custom_fields,
    }


def sample_dense_form_data(
    rng: random.Random,
    *,
    form_kind: str = "insurance_claim",
    difficulty: str = "medium",
    field_schema: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate a dense 30+ field multi-page form (insurance claim, customs declaration, or KYC dossier)."""
    kind = str(form_kind or "insurance_claim").strip().lower()
    person = rng.choice(PEOPLE)
    company = rng.choice(INDIAN_COMPANIES)
    bank = rng.choice(INDIAN_BANKS)
    submission_date = sample_iso_date(rng, start_year=2025, span_days=330)
    sub_dt = date.fromisoformat(submission_date)

    if kind == "customs_declaration":
        port_code, port_name, mode = rng.choice(CUSTOMS_PORTS)
        boe_no = f"BOE-{sub_dt.year}-{rng.randint(1000000, 9999999)}"
        awb_bl = f"{'MAWB' if mode == 'Air' else 'MBL'}-{rng.randint(10000000, 99999999)}"
        iec_code = f"{rng.randint(1000000000, 9999999999)}"
        item = rng.choice(HSN_SAC_CATALOG)
        cif_val = _money_from_cents(rng.randint(12_000_000, 95_000_000))
        bcd = (cif_val * Decimal("0.10")).quantize(_CENT, rounding=ROUND_HALF_UP)
        sws = (bcd * Decimal("0.10")).quantize(_CENT, rounding=ROUND_HALF_UP)
        igst = ((cif_val + bcd + sws) * Decimal("0.18")).quantize(_CENT, rounding=ROUND_HALF_UP)
        total_duty = (bcd + sws + igst).quantize(_CENT, rounding=ROUND_HALF_UP)
        fields_list: list[dict[str, Any]] = [
            {"key": "bill_of_entry_no", "label": "Bill of Entry Number", "value": boe_no, "type": "string", "section": "Header & Port Particulars", "boxed": True},
            {"key": "filing_date", "label": "Filing Date", "value": submission_date, "type": "date", "section": "Header & Port Particulars"},
            {"key": "port_of_discharge", "label": "Port Code", "value": port_code, "type": "string", "section": "Header & Port Particulars", "boxed": True},
            {"key": "port_name", "label": "Customs Station", "value": port_name, "type": "string", "section": "Header & Port Particulars"},
            {"key": "transport_mode", "label": "Mode of Transport", "value": mode, "type": "string", "section": "Header & Port Particulars"},
            {"key": "awb_bl_number", "label": "AWB / Bill of Lading No.", "value": awb_bl, "type": "string", "section": "Header & Port Particulars"},
            {"key": "importer_name", "label": "Importer Legal Name", "value": company["name"], "type": "string", "section": "Importer & Exporter Details"},
            {"key": "importer_gstin", "label": "Importer GSTIN", "value": company["gstin"], "type": "string", "section": "Importer & Exporter Details", "boxed": True},
            {"key": "importer_iec", "label": "Importer IEC Code", "value": iec_code, "type": "string", "section": "Importer & Exporter Details", "boxed": True},
            {"key": "importer_pan", "label": "Importer PAN", "value": company["pan"], "type": "string", "section": "Importer & Exporter Details"},
            {"key": "importer_city", "label": "Importer City & PIN", "value": company["city_zip"], "type": "string", "section": "Importer & Exporter Details"},
            {"key": "exporter_name", "label": "Foreign Consignor / Exporter", "value": rng.choice(COMPANIES[:10])["name"], "type": "string", "section": "Importer & Exporter Details"},
            {"key": "country_of_origin", "label": "Country of Origin", "value": rng.choice(("Germany", "Japan", "Singapore", "United States", "South Korea")), "type": "string", "section": "Shipment & Tariff Details"},
            {"key": "incoterms", "label": "Terms of Delivery (Incoterms)", "value": rng.choice(("CIF", "FOB", "DDP", "FCA")), "type": "string", "section": "Shipment & Tariff Details"},
            {"key": "hs_tariff_code", "label": "CTH / HS Tariff Code", "value": f"{item['code']}00", "type": "string", "section": "Shipment & Tariff Details", "boxed": True},
            {"key": "cargo_description", "label": "Goods Description", "value": item["desc"], "type": "string", "section": "Shipment & Tariff Details"},
            {"key": "package_count", "label": "Total Packages", "value": str(rng.randint(4, 65)), "type": "int", "section": "Shipment & Tariff Details"},
            {"key": "gross_weight_kg", "label": "Gross Weight (kg)", "value": f"{rng.randint(120, 4800)}.50", "type": "decimal", "section": "Shipment & Tariff Details"},
            {"key": "net_weight_kg", "label": "Net Weight (kg)", "value": f"{rng.randint(100, 4400)}.00", "type": "decimal", "section": "Shipment & Tariff Details"},
            {"key": "container_no", "label": "Container / Seal No.", "value": f"MSCU{rng.randint(1000000, 9999999)}", "type": "string", "section": "Shipment & Tariff Details"},
            {"key": "invoice_ref", "label": "Commercial Invoice Ref.", "value": f"CI-{sub_dt.year}-{rng.randint(1000, 9999)}", "type": "string", "section": "Valuation & Duty Assessment"},
            {"key": "exchange_rate", "label": "CBIC Exchange Rate (INR/USD)", "value": "84.25", "type": "decimal", "section": "Valuation & Duty Assessment"},
            {"key": "assessable_value", "label": "Assessable CIF Value", "value": format_indian_currency(cif_val), "type": "currency", "section": "Valuation & Duty Assessment"},
            {"key": "basic_customs_duty", "label": "Basic Customs Duty (BCD 10%)", "value": format_indian_currency(bcd), "type": "currency", "section": "Valuation & Duty Assessment"},
            {"key": "social_welfare_surcharge", "label": "Social Welfare Surcharge (10%)", "value": format_indian_currency(sws), "type": "currency", "section": "Valuation & Duty Assessment"},
            {"key": "igst_customs", "label": "IGST on Imports (18%)", "value": format_indian_currency(igst), "type": "currency", "section": "Valuation & Duty Assessment"},
            {"key": "total_duty_payable", "label": "Total Duty Payable", "value": format_indian_currency(total_duty), "type": "currency", "section": "Valuation & Duty Assessment"},
            {"key": "cha_license_no", "label": "Customs Broker (CHA) License", "value": f"CHA-{port_code}-{rng.randint(100, 999)}", "type": "string", "section": "Declarations & Compliance"},
            {"key": "authorized_signatory", "label": "Declarant Name", "value": person["name"], "type": "string", "section": "Declarations & Compliance"},
            {"key": "ad_code_bank", "label": "Authorized Dealer Bank", "value": bank["name"], "type": "string", "section": "Declarations & Compliance"},
            {"key": "ad_code_ifsc", "label": "Bank IFSC", "value": bank["ifsc"], "type": "string", "section": "Declarations & Compliance"},
            {"key": "rms_facilitated", "label": "RMS Green Channel Eligible", "value": "Yes" if rng.random() < 0.6 else "No", "type": "bool", "section": "Declarations & Compliance", "checkbox": True},
            {"key": "related_party", "label": "Buyer-Seller Related Party", "value": "No", "type": "bool", "section": "Declarations & Compliance", "checkbox": True},
            {"key": "prior_boe_filed", "label": "Prior Bill of Entry Filed", "value": "Yes" if rng.random() < 0.5 else "No", "type": "bool", "section": "Declarations & Compliance", "checkbox": True},
            {"key": "declaration_signed", "label": "Statutory Declaration Signed", "value": "Yes", "type": "bool", "section": "Declarations & Compliance", "checkbox": True},
        ]
        form_title = "INDIAN CUSTOMS — BILL OF ENTRY FOR HOME CONSUMPTION"
        form_id = boe_no
    else:  # insurance_claim (default) or kyc_dossier
        insurer = rng.choice(INSURANCE_COMPANIES)
        claim_id = f"CLM-{sub_dt.year}-{rng.randint(100000, 999999)}"
        policy_no = f"POL/{insurer['irdai']}/{sub_dt.year}/{rng.randint(1000000, 9999999)}"
        admit_dt = sub_dt - timedelta(days=rng.randint(5, 18))
        discharge_dt = admit_dt + timedelta(days=rng.randint(2, 7))
        room_chg = _money_from_cents(rng.randint(1_200_000, 4_800_000))
        surg_chg = _money_from_cents(rng.randint(3_500_000, 14_500_000))
        med_chg = _money_from_cents(rng.randint(850_000, 3_600_000))
        diag_chg = _money_from_cents(rng.randint(450_000, 1_900_000))
        total_claimed = (room_chg + surg_chg + med_chg + diag_chg).quantize(_CENT, rounding=ROUND_HALF_UP)
        icd_code, diag_desc = rng.choice(
            (
                ("K35.80", "Acute Appendicitis — Laparoscopic Appendectomy"),
                ("I25.10", "Atherosclerotic Heart Disease — Angioplasty"),
                ("S82.10", "Closed Tibial Plateau Fracture — ORIF"),
                ("J18.9", "Community-Acquired Pneumonia — Inpatient Care"),
                ("N20.0", "Nephrolithiasis — Ureteroscopic Lithotripsy"),
            )
        )
        fields_list = [
            {"key": "claim_id", "label": "Claim Reference Number", "value": claim_id, "type": "string", "section": "Policy & Insurer Particulars", "boxed": True},
            {"key": "insurer_name", "label": "Insurance Company", "value": insurer["name"], "type": "string", "section": "Policy & Insurer Particulars"},
            {"key": "tpa_name", "label": "TPA Administrator", "value": insurer["tpa"], "type": "string", "section": "Policy & Insurer Particulars"},
            {"key": "policy_number", "label": "Policy Number", "value": policy_no, "type": "string", "section": "Policy & Insurer Particulars", "boxed": True},
            {"key": "tpa_id_card", "label": "TPA Member ID", "value": f"TPA-{rng.randint(10000000, 99999999)}", "type": "string", "section": "Policy & Insurer Particulars"},
            {"key": "submission_date", "label": "Claim Submission Date", "value": submission_date, "type": "date", "section": "Policy & Insurer Particulars"},
            {"key": "policyholder_name", "label": "Primary Insured / Claimant Name", "value": person["name"], "type": "string", "section": "Insured Person Details"},
            {"key": "date_of_birth", "label": "Date of Birth", "value": person["dob"], "type": "date", "section": "Insured Person Details"},
            {"key": "pan_number", "label": "Claimant PAN", "value": person.get("pan") or generate_pan(rng, entity_type="P"), "type": "string", "section": "Insured Person Details", "boxed": True},
            {"key": "kyc_id_number", "label": "CKYC / Gov ID Number", "value": person["id_number"], "type": "string", "section": "Insured Person Details"},
            {"key": "phone", "label": "Registered Mobile", "value": person["phone"], "type": "string", "section": "Insured Person Details"},
            {"key": "email", "label": "Registered Email", "value": person["email"], "type": "string", "section": "Insured Person Details"},
            {"key": "residential_address", "label": "Correspondence Address", "value": person["address"], "type": "string", "section": "Insured Person Details"},
            {"key": "occupation", "label": "Occupation", "value": person["occupation"], "type": "string", "section": "Insured Person Details"},
            {"key": "hospital_name", "label": "Treating Hospital Name", "value": rng.choice(("Manipal Specialty Hospital", "Fortis Memorial Research Institute", "Apollo Multispeciality Hospital", "Max Super Speciality Hospital", "Narayana Health City")), "type": "string", "section": "Hospitalization & Clinical Summary"},
            {"key": "hospital_rohini_id", "label": "Hospital ROHINI ID", "value": f"8900080{rng.randint(100000, 999999)}", "type": "string", "section": "Hospitalization & Clinical Summary"},
            {"key": "admission_date", "label": "Date of Admission", "value": admit_dt.isoformat(), "type": "date", "section": "Hospitalization & Clinical Summary"},
            {"key": "discharge_date", "label": "Date of Discharge", "value": discharge_dt.isoformat(), "type": "date", "section": "Hospitalization & Clinical Summary"},
            {"key": "icd_10_code", "label": "Primary ICD-10 Code", "value": icd_code, "type": "string", "section": "Hospitalization & Clinical Summary", "boxed": True},
            {"key": "primary_diagnosis", "label": "Primary Diagnosis / Procedure", "value": diag_desc, "type": "string", "section": "Hospitalization & Clinical Summary"},
            {"key": "treating_physician", "label": "Attending Physician", "value": rng.choice(("Dr. Raghavendra Shenoy, MS", "Dr. Nandita Sen, MD", "Dr. Harishankar Iyer, DM")), "type": "string", "section": "Hospitalization & Clinical Summary"},
            {"key": "room_category", "label": "Room Category Occupied", "value": rng.choice(("Single Private AC", "Twin Sharing Deluxe", "ICU / Step-Down")), "type": "string", "section": "Hospitalization & Clinical Summary"},
            {"key": "room_nursing_charges", "label": "Room & Nursing Charges", "value": format_indian_currency(room_chg), "type": "currency", "section": "Itemized Claim Expenses"},
            {"key": "surgery_ot_charges", "label": "Surgery / OT / Anaesthesia", "value": format_indian_currency(surg_chg), "type": "currency", "section": "Itemized Claim Expenses"},
            {"key": "pharmacy_consumables", "label": "Medicines & Consumables", "value": format_indian_currency(med_chg), "type": "currency", "section": "Itemized Claim Expenses"},
            {"key": "diagnostics_lab_charges", "label": "Diagnostics & Pathology", "value": format_indian_currency(diag_chg), "type": "currency", "section": "Itemized Claim Expenses"},
            {"key": "total_claimed_amount", "label": "Total Claimed Amount", "value": format_indian_currency(total_claimed), "type": "currency", "section": "Itemized Claim Expenses"},
            {"key": "payee_bank_name", "label": "NEFT Payee Bank Name", "value": bank["name"], "type": "string", "section": "Bank NEFT Settlement & Declarations"},
            {"key": "payee_account_no", "label": "NEFT Account Number", "value": f"{rng.randint(100000000000, 999999999999)}", "type": "string", "section": "Bank NEFT Settlement & Declarations", "boxed": True},
            {"key": "payee_ifsc", "label": "Bank IFSC Code", "value": bank["ifsc"], "type": "string", "section": "Bank NEFT Settlement & Declarations", "boxed": True},
            {"key": "cashless_preauth_availed", "label": "Cashless Pre-Authorization Availed", "value": "No", "type": "bool", "section": "Bank NEFT Settlement & Declarations", "checkbox": True},
            {"key": "pre_existing_condition", "label": "Pre-Existing Condition Declared", "value": "Yes" if rng.random() < 0.25 else "No", "type": "bool", "section": "Bank NEFT Settlement & Declarations", "checkbox": True},
            {"key": "mlc_police_case", "label": "Medico-Legal / Injury Case (MLC)", "value": "No", "type": "bool", "section": "Bank NEFT Settlement & Declarations", "checkbox": True},
            {"key": "original_bills_enclosed", "label": "Original Hospital Bills Enclosed", "value": "Yes", "type": "bool", "section": "Bank NEFT Settlement & Declarations", "checkbox": True},
            {"key": "claimant_declaration_signed", "label": "Claimant Declaration Signed", "value": "Yes", "type": "bool", "section": "Bank NEFT Settlement & Declarations", "checkbox": True},
        ]
        form_title = "HEALTH INSURANCE REIMBURSEMENT CLAIM FORM — PART A & B"
        form_id = claim_id

    custom_fields = generate_custom_field_values(field_schema or {}, rng, currency_symbol="₹")
    return {
        "form_kind": kind,
        "form_title": form_title,
        "form_id": form_id,
        "submission_date": submission_date,
        "fields_list": fields_list,
        "difficulty": difficulty,
        "custom_fields": custom_fields,
    }


__all__ = [
    "ARTICLE_POOLS",
    "ARTICLE_TOPICS",
    "BANK_NAMES",
    "COMPANIES",
    "CURRENCIES",
    "CUSTOMS_PORTS",
    "DIAGNOSTIC_LABS",
    "DOCUMENT_FAMILIES",
    "INDIAN_BANKS",
    "INDIAN_COMPANIES",
    "INDIAN_LOCATIONS",
    "INDIC_LANGUAGE_SCRIPTS",
    "INDIC_POOLS",
    "INSURANCE_COMPANIES",
    "INVOICE_ITEMS",
    "LAB_ANALYTE_CATALOG",
    "LATEX_POOLS",
    "PEOPLE",
    "RECEIPT_ITEMS",
    "RECEIPT_MERCHANTS",
    "SUPPORTED_SCHEMA_FIELD_TYPES",
    "TABLE_SCENARIOS",
    "TAX_RATES_BPS",
    "CustomFieldEntry",
    "format_money",
    "generate_custom_field_values",
    "is_indic_language",
    "normalize_language_code",
    "normalize_schema_field_type",
    "resolve_domain_families",
    "sample_article_data",
    "sample_bank_statement_data",
    "sample_clinical_lab_report_data",
    "sample_dense_bank_statement_data",
    "sample_dense_form_data",
    "sample_gst_invoice_data",
    "sample_indic_letter_data",
    "sample_invoice_data",
    "sample_iso_date",
    "sample_kyc_form_data",
    "sample_latex_sheet_data",
    "sample_receipt_data",
    "sample_table_data",
    "script_for_language",
]
