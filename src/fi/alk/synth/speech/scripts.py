"""Seeded domain script generator for synthetic ASR corpora.

Covers five core domains (``clinic_intake``, ``pharmacy_refill``, ``banking_ivr``,
``logistics``, ``hinglish_support``), custom domain vocabulary / slot overrides from
``SynthSpec.field_schema`` and ``SynthSpec.extra``, Hinglish Romanized & Devanagari+English
code-switching (leveraging :func:`fi.alk.live._perturb.apply_code_switch`), and strictly
disjoint sentence templates between ``train``/``validation`` and held-out ``test`` splits.
"""

from __future__ import annotations

import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ...live._perturb import apply_code_switch
from ..spec import SynthSpec
from .indic_numbers import (
    generate_valid_gstin,
    generate_valid_ifsc,
    generate_valid_pan,
    number_to_hindi_words,
    number_to_indian_english_words,
    romanize_devanagari,
    spell_email_for_speech,
    spell_id_for_speech,
)
from .normalize import normalize_utterance

SUPPORTED_SPEECH_DOMAINS: tuple[str, ...] = (
    "clinic_intake",
    "pharmacy_refill",
    "banking_ivr",
    "logistics",
    "hinglish_support",
)

_DOMAIN_ALIASES: dict[str, str] = {
    "clinic": "clinic_intake",
    "clinic_asr": "clinic_intake",
    "healthcare": "clinic_intake",
    "medical": "clinic_intake",
    "pharmacy": "pharmacy_refill",
    "rx": "pharmacy_refill",
    "banking": "banking_ivr",
    "finance": "banking_ivr",
    "ivr": "banking_ivr",
    "shipping": "logistics",
    "delivery": "logistics",
    "hinglish": "hinglish_support",
    "hindi": "hinglish_support",
    "support_hinglish": "hinglish_support",
    "customer_support": "hinglish_support",
}

_DISFLUENCY_PREFIXES: tuple[str, ...] = (
    "Um, ",
    "Uh, ",
    "Actually, ",
    "So, uh, ",
)

# Strictly disjoint train/val vs held-out test template pools per domain.
# Every template uses natural domain language and written-form slots that normalize cleanly.
_DOMAIN_TEMPLATES: dict[str, dict[str, tuple[tuple[str, str], ...]]] = {
    "clinic_intake": {
        "train": (
            (
                "clinic_tr_01",
                "I need to confirm my appointment on {date} at {time} for {symptom}.",
            ),
            (
                "clinic_tr_02",
                "My date of birth is {dob} and I am currently taking {dosage} of {medication}.",
            ),
            (
                "clinic_tr_03",
                "Please schedule a follow up with {doctor} on {date} at {time}.",
            ),
            (
                "clinic_tr_04",
                "The patient reports {symptom} since {date} and took {dosage} this morning.",
            ),
            (
                "clinic_tr_05",
                "You can reach me at {phone} regarding my {clinic_dept} visit on {date}.",
            ),
            (
                "clinic_tr_06",
                "My copay is {amount} and my patient reference is {record_id}.",
            ),
        ),
        "test": (
            (
                "clinic_te_01",
                "Could we move my {clinic_dept} consultation with {doctor} to {date} at {time}?",
            ),
            (
                "clinic_te_02",
                "For intake verification, born {dob}, prescribed {medication} at {dosage}, contact {phone}.",
            ),
            (
                "clinic_te_03",
                "Checking in under {record_id} with ongoing {symptom} and a balance of {amount}.",
            ),
            (
                "clinic_te_04",
                "Doctor {doctor_last} asked me to log {dosage} of {medication} starting {date}.",
            ),
        ),
    },
    "pharmacy_refill": {
        "train": (
            (
                "pharm_tr_01",
                "I would like to refill prescription {rx_id} for {medication} {dosage}.",
            ),
            (
                "pharm_tr_02",
                "Can I pick up {rx_id} today at {time} from the {pharmacy_branch} counter?",
            ),
            (
                "pharm_tr_03",
                "My insurance copay should be {amount} for a {days} day supply of {medication}.",
            ),
            (
                "pharm_tr_04",
                "Please transfer prescription {rx_id} and confirm by calling {phone}.",
            ),
            (
                "pharm_tr_05",
                "I need {quantity} of {medication} {dosage} ready before {time} on {date}.",
            ),
            (
                "pharm_tr_06",
                "The label says take {dosage} daily until {date}, please verify refill {rx_id}.",
            ),
        ),
        "test": (
            (
                "pharm_te_01",
                "Checking refill availability for {medication} under {rx_id} at {pharmacy_branch} by {time}.",
            ),
            (
                "pharm_te_02",
                "Will {quantity} of {dosage} {medication} cost {amount} on {date}?",
            ),
            (
                "pharm_te_03",
                "Hold my {days} day order {rx_id} and send a text to {phone} once packed.",
            ),
            (
                "pharm_te_04",
                "I finished my last bottle on {date} and need {rx_id} renewed before {time}.",
            ),
        ),
    },
    "banking_ivr": {
        "train": (
            (
                "bank_tr_01",
                "Please verify my account {account_id} and read my current balance.",
            ),
            (
                "bank_tr_02",
                "I want to transfer {amount} to account {dest_account} on {date}.",
            ),
            (
                "bank_tr_03",
                "My one time verification OTP {otp} arrived at {time}.",
            ),
            (
                "bank_tr_04",
                "Confirm the wire transfer of {amount} with an interest rate of {rate}.",
            ),
            (
                "bank_tr_05",
                "Cancel the pending charge of {amount} posted on {date} for account {account_id}.",
            ),
            (
                "bank_tr_06",
                "Update my security callback number to {phone} and verify OTP {otp}.",
            ),
        ),
        "test": (
            (
                "bank_te_01",
                "Authenticate using OTP {otp} to check whether {amount} cleared on {date}.",
            ),
            (
                "bank_te_02",
                "Initiate a domestic wire of {amount} from {account_id} into {dest_account} before {time}.",
            ),
            (
                "bank_te_03",
                "My savings statement shows {rate} APY and a security hold of {amount}.",
            ),
            (
                "bank_te_04",
                "Please delete the scheduled transfer for {date} and call {phone} to confirm.",
            ),
        ),
    },
    "logistics": {
        "train": (
            (
                "logi_tr_01",
                "Track shipment {tracking_id} scheduled for delivery on {date} at {time}.",
            ),
            (
                "logi_tr_02",
                "The package weighs {weight} and is heading to {address} by {time}.",
            ),
            (
                "logi_tr_03",
                "Leave parcel {tracking_id} at the {dropoff} and call {phone} on arrival.",
            ),
            (
                "logi_tr_04",
                "The courier is {distance} away with {parcel_count} boxes for {address}.",
            ),
            (
                "logi_tr_05",
                "Please confirm customs duty of {amount} for freight order {tracking_id}.",
            ),
            (
                "logi_tr_06",
                "Reschedule delivery window for {tracking_id} to {date} between {time} and {time_end}.",
            ),
        ),
        "test": (
            (
                "logi_te_01",
                "Dispatch update requested for {tracking_id} weighing {weight} bound for {address}.",
            ),
            (
                "logi_te_02",
                "Reroute my {parcel_count} cartons to {dropoff} on {date} before {time}.",
            ),
            (
                "logi_te_03",
                "Driver reported {distance} remaining and a cash on delivery fee of {amount}.",
            ),
            (
                "logi_te_04",
                "Verify signature requirement for {tracking_id} and alert {phone} at {time_end}.",
            ),
        ),
    },
    "hinglish_support": {
        "train": (
            (
                "hing_tr_01",
                "Mera order {tracking_id} abhi tak deliver nahi hua, please status verify kar dijiye.",
            ),
            (
                "hing_tr_02",
                "Kya aap mera account {account_id} ka balance {inr_amount} confirm kar sakte hain?",
            ),
            (
                "hing_tr_03",
                "Maine {date} ko {inr_amount} ka transfer kiya tha, please receipt bhej dijiye.",
            ),
            (
                "hing_tr_04",
                "Security check ke liye OTP {otp} aaya hai, ab please order cancel kar dijiye.",
            ),
            (
                "hing_tr_05",
                "मेरा order {tracking_id} अभी तक deliver नहीं हुआ, please status verify कर दीजिए।",
            ),
            (
                "hing_tr_06",
                "क्या आप मेरा account {account_id} का balance {inr_amount} confirm कर सकते हैं?",
            ),
        ),
        "test": (
            (
                "hing_te_01",
                "Bhaiya delivery window {time} tak tha par {tracking_id} abhi tak nahi pahuncha.",
            ),
            (
                "hing_te_02",
                "Refund {inr_amount} mere account {account_id} mein {date} tak credit hoga kya?",
            ),
            (
                "hing_te_03",
                "मेरा refund {inr_amount} account {account_id} में {date} तक transfer हो जाएगा क्या?",
            ),
            (
                "hing_te_04",
                "OTP {otp} verify हो गया है, अब कृपया मेरा booking {tracking_id} cancel कर दीजिए।",
            ),
        ),
    },
}

_DEFAULT_POOLS: dict[str, tuple[str, ...]] = {
    "symptom": (
        "a persistent cough",
        "lower back pain",
        "seasonal allergies",
        "mild migraine headaches",
        "knee joint stiffness",
        "shortness of breath",
    ),
    "medication": (
        "amoxicillin",
        "lisinopril",
        "metformin",
        "atorvastatin",
        "ibuprofen",
        "omeprazole",
        "albuterol",
        "cetirizine",
    ),
    "doctor": (
        "Doctor Patel",
        "Doctor Chen",
        "Doctor Alvarez",
        "Doctor Brooks",
        "Doctor Nair",
        "Doctor Morgan",
    ),
    "doctor_last": ("Patel", "Chen", "Alvarez", "Brooks", "Nair", "Morgan"),
    "clinic_dept": (
        "cardiology",
        "primary care",
        "orthopedics",
        "dermatology",
        "pediatrics",
    ),
    "pharmacy_branch": (
        "Market Street",
        "Oak Plaza",
        "Central Station",
        "Lakeview",
        "Indiranagar",
    ),
    "dropoff": (
        "front porch",
        "building reception",
        "mailroom locker",
        "side gate",
        "security desk",
    ),
    "address": (
        "420 Maple Avenue",
        "185 Cedar Lane",
        "742 Evergreen Terrace",
        "905 Pine Street",
        "310 Harbor Road",
        "128 Residency Road",
    ),
}

_DOSAGE_VALUES: tuple[str, ...] = ("50 mg", "100 mg", "250 mg", "500 mg", "10 ml", "25 ml")
_QUANTITY_VALUES: tuple[str, ...] = ("30 tablets", "60 capsules", "1 bottle", "2 inhalers")
_DAYS_VALUES: tuple[str, ...] = ("14", "30", "60", "90")
_RATES: tuple[str, ...] = ("4.25%", "5.5%", "6.75%", "8.1%", "12.5%")
_WEIGHTS: tuple[str, ...] = ("2.5 kg", "4 kg", "7.2 kg", "12.5 kg", "1.5 kg")
_DISTANCES: tuple[str, ...] = ("3.5 km", "8 km", "12.4 km", "2.1 km", "15 km")
_AMOUNTS: tuple[str, ...] = ("$25.00", "$42.50", "$119.95", "$250.00", "$1,250.50", "€19.99")
_INR_AMOUNTS: tuple[str, ...] = ("₹500", "₹1,250.50", "₹749", "₹2,499", "₹320.50")


@dataclass(frozen=True)
class SpeechScript:
    """One generated synthetic ASR utterance with paired written, spoken, and romanized forms."""

    domain: str
    split: str
    language: str
    script: str
    template_id: str
    template_family: str
    difficulty: str
    written_form: str
    spoken_form: str
    phoneme_estimate: int
    code_switched: bool
    disfluency_applied: bool
    slots: dict[str, str]
    tts_text: str = ""
    romanized_form: str = ""
    entities: dict[str, Any] = field(default_factory=dict)
    crosstalk_text: str = ""
    crosstalk_snr_db: float | None = None


def canonical_speech_domain(domain: str) -> str:
    """Map aliases to a canonical built-in domain, or return the cleaned domain string."""
    cleaned = domain.strip().lower().replace("-", "_").replace(" ", "_")
    if cleaned in _DOMAIN_TEMPLATES:
        return cleaned
    return _DOMAIN_ALIASES.get(cleaned, cleaned or "clinic_intake")


def resolve_speech_language(
    domain: str,
    language: str | None = None,
    *,
    language_explicit: bool = False,
) -> str:
    """Resolve effective speech language, defaulting Hinglish domains to ``'hinglish'`` (not ``'en'``)."""
    raw_dom = str(domain or "").strip().lower().replace("-", "_")
    canon = canonical_speech_domain(raw_dom)
    cleaned_lang = str(language or "").strip()
    is_hinglish_domain = (
        canon == "hinglish_support"
        or raw_dom.startswith("hinglish")
        or raw_dom in ("hindi", "hi", "hi_in")
    )
    if is_hinglish_domain:
        if not cleaned_lang or cleaned_lang.lower() == "en":
            return "hinglish"
    return cleaned_lang or "en"


def _detect_script(text: str) -> str:
    for ch in text:
        if "\u0900" <= ch <= "\u097f":
            return "Deva"
    return "Latn"


def _extract_slot_overrides(spec: SynthSpec) -> dict[str, list[str]]:
    """Extract optional slot override pools from ``spec.field_schema`` and ``spec.extra``."""
    overrides: dict[str, list[str]] = {}
    sources: list[Mapping[str, Any]] = []
    if isinstance(spec.field_schema, Mapping):
        sources.append(spec.field_schema)
        nested = spec.field_schema.get("slots")
        if isinstance(nested, Mapping):
            sources.append(nested)
    if isinstance(spec.extra, Mapping):
        for key in ("slot_overrides", "vocabulary", "slots"):
            sub = spec.extra.get(key)
            if isinstance(sub, Mapping):
                sources.append(sub)
    for src in sources:
        for k, v in src.items():
            if isinstance(v, (list, tuple)) and v:
                cleaned = [str(item).strip() for item in v if str(item).strip()]
                if cleaned:
                    overrides[str(k).strip()] = cleaned
    return overrides


def _build_slots(
    rng: random.Random,
    *,
    overrides: Mapping[str, Sequence[str]],
) -> dict[str, str]:
    def _pick(key: str, default: Sequence[str]) -> str:
        pool = overrides.get(key)
        if pool:
            return str(rng.choice(pool))
        return str(rng.choice(default))

    year = rng.randint(2025, 2027)
    month = rng.randint(1, 12)
    day = rng.randint(1, 28)
    dob_year = rng.randint(1955, 2002)
    dob_month = rng.randint(1, 12)
    dob_day = rng.randint(1, 28)

    hour = rng.randint(8, 11)
    minute = rng.choice((0, 5, 15, 30, 45))
    meridiem = rng.choice(("AM", "PM"))
    end_hour = min(12, hour + rng.randint(1, 2))

    phone = f"555-{rng.randint(100, 999):03d}-{rng.randint(1000, 9999):04d}"
    rx_id = f"RX-{rng.randint(10000, 99999)}"
    record_id = f"PT-{rng.randint(10000, 99999)}"
    account_id = f"{rng.randint(1000, 9999)}"
    dest_account = f"{rng.randint(1000, 9999)}"
    otp = f"{rng.randint(100000, 999999)}"
    tracking_id = f"TRK-{rng.randint(100000, 999999)}"

    slots: dict[str, str] = {
        "date": _pick("date", (f"{year:04d}-{month:02d}-{day:02d}",)),
        "dob": _pick("dob", (f"{dob_year:04d}-{dob_month:02d}-{dob_day:02d}",)),
        "time": _pick("time", (f"{hour}:{minute:02d} {meridiem}",)),
        "time_end": _pick("time_end", (f"{end_hour}:{minute:02d} {meridiem}",)),
        "phone": _pick("phone", (phone,)),
        "rx_id": _pick("rx_id", (rx_id,)),
        "record_id": _pick("record_id", (record_id,)),
        "account_id": _pick("account_id", (account_id,)),
        "dest_account": _pick("dest_account", (dest_account,)),
        "otp": _pick("otp", (otp,)),
        "tracking_id": _pick("tracking_id", (tracking_id,)),
        "dosage": _pick("dosage", _DOSAGE_VALUES),
        "quantity": _pick("quantity", _QUANTITY_VALUES),
        "days": _pick("days", _DAYS_VALUES),
        "rate": _pick("rate", _RATES),
        "weight": _pick("weight", _WEIGHTS),
        "distance": _pick("distance", _DISTANCES),
        "parcel_count": _pick("parcel_count", ("1", "2", "3", "4")),
        "amount": _pick("amount", _AMOUNTS),
        "inr_amount": _pick("inr_amount", _INR_AMOUNTS),
    }
    for key, pool in _DEFAULT_POOLS.items():
        slots[key] = _pick(key, pool)
    # Include any extra custom override keys so custom templates can reference them.
    for key, pool in overrides.items():
        if key not in slots and pool:
            slots[key] = str(rng.choice(pool))
    return slots


def _resolve_templates(
    domain: str,
    split: str,
    spec: SynthSpec,
) -> tuple[tuple[str, str], ...]:
    split_key = "test" if split == "test" else "train"
    extra = spec.extra if isinstance(spec.extra, Mapping) else {}
    custom_key = "test_templates" if split_key == "test" else "train_templates"
    custom = extra.get(custom_key)
    if isinstance(custom, Sequence) and not isinstance(custom, (str, bytes)) and custom:
        return tuple(
            (f"{domain}_{split_key}_custom_{i:02d}", str(t))
            for i, t in enumerate(custom)
            if str(t).strip()
        )
    canon = canonical_speech_domain(domain)
    domain_bank = _DOMAIN_TEMPLATES.get(canon) or _DOMAIN_TEMPLATES["clinic_intake"]
    templates = domain_bank[split_key]

    # Optional script style filter for hinglish_support: "romanized", "devanagari", or "mixed"
    script_style = str(extra.get("script_style") or "mixed").strip().lower()
    if canon == "hinglish_support" and script_style in ("romanized", "devanagari"):
        filtered = tuple(
            pair
            for pair in templates
            if (_detect_script(pair[1]) == "Deva") == (script_style == "devanagari")
        )
        if filtered:
            return filtered
    return templates


def _resolve_difficulty(spec: SynthSpec, rng: random.Random) -> str:
    if spec.difficulty == "mixed":
        return rng.choice(("easy", "medium", "hard"))
    return spec.difficulty


def generate_speech_script(
    spec: SynthSpec,
    *,
    split: str,
    seed: int,
    language: str | None = None,
) -> SpeechScript:
    """Deterministically generate one speech script with disjoint train/test templates."""
    rng = random.Random(int(seed))
    canon_domain = canonical_speech_domain(spec.domain)
    effective_lang = (language or spec.languages[0]).strip() or "en"
    difficulty = _resolve_difficulty(spec, rng)

    overrides = _extract_slot_overrides(spec)
    slots = _build_slots(rng, overrides=overrides)
    templates = _resolve_templates(spec.domain, split, spec)

    # Order template choice deterministically via seed.
    template_id, template_text = rng.choice(templates)
    split_tag = "test" if split == "test" else "train"
    template_family = f"{canon_domain}_{split_tag}_{template_id}"

    # Render template safely (fall back to empty string for missing optional custom keys).
    class _SafeDict(dict[str, str]):
        def __missing__(self, key: str) -> str:
            return key

    written = template_text.format_map(_SafeDict(slots))

    # Optional prompt hints / custom domain terms from spec.extra
    extra = spec.extra if isinstance(spec.extra, Mapping) else {}
    prompt_hints = extra.get("prompt_hints")
    if isinstance(prompt_hints, Sequence) and not isinstance(prompt_hints, (str, bytes)) and prompt_hints:
        hint = str(rng.choice(prompt_hints)).strip()
        if hint and difficulty == "hard":
            written = f"{written} {hint}"

    # Apply realistic disfluency on hard utterances when enabled (default enabled on hard).
    disfluency_rate = float(extra.get("disfluency_rate", 0.35 if difficulty == "hard" else 0.0))
    disfluency_applied = False
    if disfluency_rate > 0.0 and rng.random() < disfluency_rate and _detect_script(written) == "Latn":
        prefix = rng.choice(_DISFLUENCY_PREFIXES)
        written = prefix + written[0].lower() + written[1:]
        disfluency_applied = True

    # Apply optional phonetic code-switching ONLY for TTS synthesis input (`tts_text`),
    # NEVER baking misspelled English words (e.g. "akaunt", "verefai") into ground-truth
    # `written_form` or `spoken_form` / `reference`.
    default_cs_rate = 0.35 if canon_domain == "hinglish_support" else 0.0
    cs_rate = float(extra.get("code_switch_rate", default_cs_rate))
    code_switched = canon_domain == "hinglish_support"
    norm = normalize_utterance(written, lang=effective_lang)
    tts_text = norm.spoken_form
    if cs_rate > 0.0:
        switched = apply_code_switch(written, rate=cs_rate, seed=int(seed) & 0xFFFFFFFF)
        if switched != written:
            tts_norm = normalize_utterance(switched, lang=effective_lang)
            tts_text = tts_norm.spoken_form
            code_switched = True

    script_code = _detect_script(norm.spoken_form)
    romanized = romanize_devanagari(norm.spoken_form)

    return SpeechScript(
        domain=canon_domain,
        split=split,
        language=effective_lang,
        script=script_code,
        template_id=template_id,
        template_family=template_family,
        difficulty=difficulty,
        written_form=norm.written_form,
        spoken_form=norm.spoken_form,
        phoneme_estimate=norm.phoneme_estimate,
        code_switched=code_switched,
        disfluency_applied=disfluency_applied,
        slots=slots,
        tts_text=tts_text,
        romanized_form=romanized,
    )


def from_scenario_spec(
    spec: Mapping[str, Any] | Any,
    *,
    split: str = "train",
    seed: int = 0,
) -> SpeechScript:
    """Build a deterministic :class:`SpeechScript` from an ``UtteranceMaterializationSpec`` or mapping.

    When ``text`` or ``written_form`` is authored on ``spec``, normalizes it deterministically
    via :func:`normalize_utterance` so ``written_form`` and ``spoken_form`` GT are 100% exact
    (INV-3). When ``hard_content_category`` is set, generates a hard spoken entity script.
    Otherwise generates a domain utterance via :func:`generate_speech_script`.
    """
    language_explicit = False
    if isinstance(spec, Mapping):
        data = dict(spec)
        language_explicit = "language" in data and bool(str(data.get("language") or "").strip())
    elif hasattr(spec, "model_dump"):
        data = spec.model_dump(mode="python")
        extra_fields = getattr(spec, "model_extra", None)
        if isinstance(extra_fields, Mapping):
            data.update(extra_fields)
        fields_set = getattr(spec, "model_fields_set", None)
        if isinstance(fields_set, (set, frozenset)):
            language_explicit = "language" in fields_set
    else:
        raise TypeError(f"from_scenario_spec expects a mapping or Pydantic model, got {type(spec).__name__}")

    raw_domain = str(data.get("domain") or "clinic_intake")
    domain = canonical_speech_domain(raw_domain)
    lang = resolve_speech_language(raw_domain, data.get("language"), language_explicit=language_explicit)
    difficulty = str(data.get("difficulty") or "medium").strip().lower() or "medium"
    authored_text = data.get("text")
    explicit_written = data.get("written_form")
    explicit_entities = dict(data["entities"]) if isinstance(data.get("entities"), Mapping) else {}

    raw_written = (
        str(explicit_written).strip()
        if explicit_written is not None and str(explicit_written).strip()
        else (str(authored_text).strip() if authored_text is not None and str(authored_text).strip() else "")
    )
    if raw_written:
        norm = normalize_utterance(raw_written, lang=lang)
        script_code = _detect_script(norm.spoken_form)
        code_switched = domain == "hinglish_support" or lang.lower().startswith(("hi", "hinglish")) or (
            script_code == "Deva" and any("a" <= ch.lower() <= "z" for ch in raw_written)
        )
        return SpeechScript(
            domain=domain,
            split=split,
            language=lang,
            script=script_code,
            template_id=f"{domain}_authored",
            template_family=f"{domain}_{split}_authored",
            difficulty=difficulty,
            written_form=norm.written_form,
            spoken_form=norm.spoken_form,
            phoneme_estimate=norm.phoneme_estimate,
            code_switched=code_switched,
            disfluency_applied=False,
            slots={},
            tts_text=norm.spoken_form,
            romanized_form=romanize_devanagari(norm.spoken_form),
            entities=explicit_entities,
        )

    hard_cat = data.get("hard_content_category")
    if isinstance(hard_cat, str) and hard_cat.strip():
        resolved_cat = resolve_hard_content_category(hard_cat, seed=int(seed))
        return generate_hard_spoken_script(
            category=resolved_cat,
            split=split,
            seed=int(seed),
            language=lang,
            domain=domain,
        )

    extra: dict[str, Any] = {}
    slot_overrides = data.get("slot_overrides")
    if isinstance(slot_overrides, Mapping) and slot_overrides:
        extra["slot_overrides"] = dict(slot_overrides)
    synth_spec = SynthSpec(
        modality="speech_asr",
        domain=domain,
        count=1,
        seed=int(seed),
        languages=[lang],
        difficulty=difficulty if difficulty in ("easy", "medium", "hard", "mixed") else "medium",
        perturb_profile=str(data.get("acoustic_profile") or "clean"),
        field_schema=dict(data.get("field_schema") or {}),
        extra=extra,
    )
    return generate_speech_script(synth_spec, split=split, seed=int(seed), language=lang)


# ---------------------------------------------------------------------------
# Wave 1C: Hard Spoken Content Generators
# (Spelled GSTIN/PAN/IFSC/emails, lakh/crore amounts, OTP, self-repairs, crosstalk)
# ---------------------------------------------------------------------------

HARD_CONTENT_CATEGORIES: tuple[str, ...] = (
    "spelled_gstin",
    "spelled_pan",
    "spelled_ifsc",
    "spoken_email",
    "lakh_crore_amount",
    "spoken_otp",
    "self_repair",
    "crosstalk_trap",
)

HARD_CONTENT_ALIASES: dict[str, str] = {
    "gstin": "spelled_gstin",
    "spelled_gstin": "spelled_gstin",
    "pan": "spelled_pan",
    "spelled_pan": "spelled_pan",
    "ifsc": "spelled_ifsc",
    "spelled_ifsc": "spelled_ifsc",
    "email": "spoken_email",
    "spoken_email": "spoken_email",
    "lakh_crore": "lakh_crore_amount",
    "lakh": "lakh_crore_amount",
    "crore": "lakh_crore_amount",
    "lakh_crore_amount": "lakh_crore_amount",
    "otp": "spoken_otp",
    "spoken_otp": "spoken_otp",
    "self_repair": "self_repair",
    "repair": "self_repair",
    "crosstalk": "crosstalk_trap",
    "crosstalk_trap": "crosstalk_trap",
    "conflicting_crosstalk": "crosstalk_trap",
    "competing_speaker": "crosstalk_trap",
    "competing_speakers": "crosstalk_trap",
    "competing_background_speaker": "crosstalk_trap",
    "background_crosstalk": "crosstalk_trap",
    "background_speaker": "crosstalk_trap",
    "agent_crosstalk": "crosstalk_trap",
    "conflicting_agent_crosstalk": "crosstalk_trap",
    "call_center_crosstalk": "crosstalk_trap",
    "conflicting_speaker": "crosstalk_trap",
}

_CROSSTALK_ALIAS_SUBSTRINGS: tuple[str, ...] = (
    "crosstalk",
    "competing_speaker",
    "competing_background",
    "background_speaker",
    "conflicting_speaker",
)


_NEGATED_CROSSTALK_RE = re.compile(
    r"(?:^|_)(?:no|non|without|disable|disabled|zero|suppress|suppressed|exclude|excluded)_"
    r"|_(?:free|none|off|disabled)(?:$|_)"
)


def is_crosstalk_alias(value: Any) -> bool:
    """Return True when ``value`` names a crosstalk / competing-speaker category or mutation."""
    if not isinstance(value, str):
        return False
    cleaned = re.sub(r"[\s\-]+", "_", value.strip().lower()).strip("_")
    if not cleaned:
        return False
    if _NEGATED_CROSSTALK_RE.search(cleaned):
        return False
    if HARD_CONTENT_ALIASES.get(cleaned) == "crosstalk_trap":
        return True
    return any(tok in cleaned for tok in _CROSSTALK_ALIAS_SUBSTRINGS)


def resolve_hard_content_category(category: str, *, seed: int = 0) -> str:
    """Resolve short aliases (``gstin``, ``pan``, ``ifsc``, ``lakh_crore``, ``otp``, crosstalk) or ``auto``."""
    raw = str(category or "").strip()
    if "," in raw:
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        resolved_parts = [resolve_hard_content_category(p, seed=seed) for p in parts]
        for rp in resolved_parts:
            if rp in HARD_CONTENT_CATEGORIES and rp != "crosstalk_trap":
                return rp
        return resolved_parts[0] if resolved_parts else ""
    cleaned = re.sub(r"[\s\-]+", "_", raw.lower()).strip("_")
    if cleaned == "auto":
        return HARD_CONTENT_CATEGORIES[int(seed) % len(HARD_CONTENT_CATEGORIES)]
    if cleaned in HARD_CONTENT_ALIASES:
        return HARD_CONTENT_ALIASES[cleaned]
    if is_crosstalk_alias(cleaned):
        return "crosstalk_trap"
    return cleaned

_EMAIL_NAMES: tuple[tuple[str, str], ...] = (
    ("r.sharma", "gmail.com"),
    ("priya.nair", "outlook.com"),
    ("v.kulkarni", "company.co.in"),
    ("amit_verma92", "yahoo.in"),
    ("s.iyer", "finserv.in"),
    ("neha.desai", "enterprise.in"),
)

_LAKH_CRORE_AMOUNTS: tuple[int, ...] = (
    152_500,
    240_000,
    375_200,
    485_000,
    725_500,
    1_250_000,
    15_000_000,
    24_500_000,
)


def _format_inr_indian_commas(n: int) -> str:
    s = str(abs(n))
    if len(s) <= 3:
        return f"₹{s}"
    last3 = s[-3:]
    rest = s[:-3]
    groups: list[str] = []
    while len(rest) > 2:
        groups.append(rest[-2:])
        rest = rest[:-2]
    if rest:
        groups.append(rest)
    groups.reverse()
    return f"₹{','.join(groups)},{last3}"


def generate_hard_spoken_script(
    *,
    category: str,
    split: str = "train",
    seed: int = 0,
    language: str = "en-IN",
    domain: str = "banking_ivr",
) -> SpeechScript:
    """Generate a deterministic hard spoken utterance with exact post-repair entity GT.

    Categories:
    * ``spelled_gstin``: valid 15-char Mod-36 GSTIN spelled character-by-character.
    * ``spelled_pan``: valid 10-char ``AAAAA9999A`` PAN spelled out.
    * ``spelled_ifsc``: valid 11-char ``AAAA0XXXXXX`` IFSC spelled out.
    * ``spoken_email``: email dictated with ``dot`` / ``at the rate``.
    * ``lakh_crore_amount``: Indian lakh/crore amount in Hindi/Hinglish or Indian English.
    * ``self_repair``: mid-sentence self-correction (e.g. ``"no wait, not 4821, make it 4871"``)
      whose ``entities`` GT holds ONLY the final post-repair value.
    * ``crosstalk_trap``: target number paired with a conflicting background ``crosstalk_text``
      at −6 to −12 dB.
    """
    cat = resolve_hard_content_category(category, seed=int(seed))
    if cat not in HARD_CONTENT_CATEGORIES:
        raise ValueError(
            f"Unknown hard content category {category!r}; expected one of {HARD_CONTENT_CATEGORIES}"
        )

    rng = random.Random(int(seed))
    split_tag = "test" if split == "test" else "train"
    use_hindi = language.lower().startswith(("hi", "hinglish")) or (rng.random() < 0.5 and cat == "lakh_crore_amount")

    entities: dict[str, Any] = {}
    slots: dict[str, str] = {}
    crosstalk_text = ""
    crosstalk_snr_db: float | None = None

    if cat == "spelled_gstin":
        gstin = generate_valid_gstin(rng)
        spelled = spell_id_for_speech(gstin)
        if use_hindi:
            if split_tag == "train":
                written = f"Bhaiya mera GSTIN {gstin} invoice billing ke liye update kar dijiye."
                spoken = f"Bhaiya mera GSTIN {spelled} invoice billing ke liye update kar dijiye."
            else:
                written = f"Please tax filing ke liye hamara GSTIN {gstin} verify kar dijiye."
                spoken = f"Please tax filing ke liye hamara GSTIN {spelled} verify kar dijiye."
        elif split_tag == "train":
            written = f"Please register my GSTIN {gstin} for invoice billing."
            spoken = f"Please register my GSTIN {spelled} for invoice billing."
        else:
            written = f"Update the tax profile with GSTIN {gstin} before filing."
            spoken = f"Update the tax profile with GSTIN {spelled} before filing."
        entities["gstin"] = gstin
        slots["gstin"] = gstin
    elif cat == "spelled_pan":
        pan = generate_valid_pan(rng)
        spelled = spell_id_for_speech(pan)
        if use_hindi:
            if split_tag == "train":
                written = f"KYC verification ke liye mera PAN number {pan} note kar lijiye."
                spoken = f"KYC verification ke liye mera PAN number {spelled} note kar lijiye."
            else:
                written = f"Mere corporate account mein PAN {pan} turant link kar dijiye."
                spoken = f"Mere corporate account mein PAN {spelled} turant link kar dijiye."
        elif split_tag == "train":
            written = f"My PAN number for KYC verification is {pan}."
            spoken = f"My PAN number for KYC verification is {spelled}."
        else:
            written = f"Link PAN {pan} to my demat account right away."
            spoken = f"Link PAN {spelled} to my demat account right away."
        entities["pan"] = pan
        slots["pan"] = pan
    elif cat == "spelled_ifsc":
        ifsc = generate_valid_ifsc(rng)
        spelled = spell_id_for_speech(ifsc)
        if use_hindi:
            if split_tag == "train":
                written = f"Beneficiary branch ka IFSC code {ifsc} hai, please confirm kijiye."
                spoken = f"Beneficiary branch ka IFSC code {spelled} hai, please confirm kijiye."
            else:
                written = f"NEFT settlement ke liye IFSC {ifsc} use karna hai."
                spoken = f"NEFT settlement ke liye IFSC {spelled} use karna hai."
        elif split_tag == "train":
            written = f"The beneficiary branch IFSC code is {ifsc}."
            spoken = f"The beneficiary branch IFSC code is {spelled}."
        else:
            written = f"Route the NEFT settlement using IFSC {ifsc}."
            spoken = f"Route the NEFT settlement using IFSC {spelled}."
        entities["ifsc"] = ifsc
        slots["ifsc"] = ifsc
    elif cat == "spoken_otp":
        otp = f"{rng.randint(100000, 999999)}"
        spelled_otp = spell_id_for_speech(otp)
        if use_hindi:
            if split_tag == "train":
                written = f"Verification ke liye mera six digit OTP {otp} aaya hai, ab transfer approve kar dijiye."
                spoken = f"Verification ke liye mera six digit OTP {spelled_otp} aaya hai, ab transfer approve kar dijiye."
            else:
                written = f"Mobile par OTP {otp} receive hua hai, please beneficiary confirm kar dijiye."
                spoken = f"Mobile par OTP {spelled_otp} receive hua hai, please beneficiary confirm kar dijiye."
        elif split_tag == "train":
            written = f"My six digit verification OTP is {otp}, please authorize the payout."
            spoken = f"My six digit verification OTP is {spelled_otp}, please authorize the payout."
        else:
            written = f"Authenticate this wire using one time code {otp} right away."
            spoken = f"Authenticate this wire using one time code {spelled_otp} right away."
        entities["otp"] = otp
        slots["otp"] = otp
    elif cat == "spoken_email":
        local, host = rng.choice(_EMAIL_NAMES)
        email = f"{local}@{host}"
        spelled_email = spell_email_for_speech(email, style="at_the_rate")
        if split_tag == "train":
            written = f"Send the statement to {email} please."
            spoken = f"Send the statement to {spelled_email} please."
        else:
            written = f"My registered email address is {email}."
            spoken = f"My registered email address is {spelled_email}."
        entities["email"] = email
        slots["email"] = email
    elif cat == "lakh_crore_amount":
        amount_val = rng.choice(_LAKH_CRORE_AMOUNTS)
        formatted_inr = _format_inr_indian_commas(amount_val)
        if use_hindi:
            spoken_amt = number_to_hindi_words(amount_val)
            if split_tag == "train":
                written = f"Mujhe {formatted_inr} ka RTGS transfer confirm karna hai."
                spoken = f"Mujhe {spoken_amt} rupaye ka RTGS transfer confirm karna hai."
            else:
                written = f"Mera settlement amount {formatted_inr} aaj clear kar dijiye."
                spoken = f"Mera settlement amount {spoken_amt} rupaye aaj clear kar dijiye."
        else:
            spoken_amt = number_to_indian_english_words(amount_val)
            if split_tag == "train":
                written = f"Please disburse {formatted_inr} to the vendor account today."
                spoken = f"Please disburse {spoken_amt} rupees to the vendor account today."
            else:
                written = f"Confirm the invoice settlement of {formatted_inr} immediately."
                spoken = f"Confirm the invoice settlement of {spoken_amt} rupees immediately."
        entities["amount"] = str(amount_val)
        slots["amount"] = formatted_inr
    elif cat == "self_repair":
        wrong_otp = f"{rng.randint(1000, 9999)}"
        final_otp = f"{(int(wrong_otp) + rng.randint(11, 89)) % 9000 + 1000}"
        wrong_amt = rng.choice((125_000, 240_000, 350_000))
        final_amt = wrong_amt + rng.choice((15_000, 25_000, 45_000))
        wrong_otp_sp = spell_id_for_speech(wrong_otp)
        final_otp_sp = spell_id_for_speech(final_otp)
        if split_tag == "train":
            written = (
                f"My verification code is {wrong_otp}, no wait, not {wrong_otp}, make it {final_otp}, "
                f"and the transfer is {_format_inr_indian_commas(wrong_amt)}, sorry, {_format_inr_indian_commas(final_amt)}."
            )
            spoken = (
                f"My verification code is {wrong_otp_sp}, no wait, not {wrong_otp_sp}, make it {final_otp_sp}, "
                f"and the transfer is {number_to_indian_english_words(wrong_amt)} rupees, "
                f"sorry, {number_to_indian_english_words(final_amt)} rupees."
            )
        else:
            written = (
                f"Enter OTP {wrong_otp}, actually scratch that, it is {final_otp}, "
                f"for {_format_inr_indian_commas(final_amt)}."
            )
            spoken = (
                f"Enter OTP {wrong_otp_sp}, actually scratch that, it is {final_otp_sp}, "
                f"for {number_to_indian_english_words(final_amt)} rupees."
            )
        # GT carries strictly the post-repair final values
        entities["otp"] = final_otp
        entities["amount"] = str(final_amt)
        slots["otp"] = final_otp
        slots["repaired_from_otp"] = wrong_otp
        slots["amount"] = str(final_amt)
    else:  # crosstalk_trap
        target_otp = f"{rng.randint(100000, 999999)}"
        distractor_otp = f"{(int(target_otp) + rng.randint(111111, 555555)) % 900000 + 100000}"
        target_amt = rng.choice((152_500, 240_000, 485_000))
        distractor_amt = target_amt + rng.choice((30_000, 65_000, 110_000))
        written = (
            f"Verify my OTP {target_otp} and release {_format_inr_indian_commas(target_amt)}."
        )
        spoken = (
            f"Verify my OTP {spell_id_for_speech(target_otp)} and release "
            f"{number_to_indian_english_words(target_amt)} rupees."
        )
        # Conflicting background agent reads DIFFERENT numbers at -6 to -12 dB
        crosstalk_text = (
            f"Confirming customer OTP {spell_id_for_speech(distractor_otp)} for amount "
            f"{number_to_indian_english_words(distractor_amt)} rupees on desk four."
        )
        crosstalk_snr_db = round(float(rng.uniform(6.0, 12.0)), 2)
        entities["otp"] = target_otp
        entities["amount"] = str(target_amt)
        slots["otp"] = target_otp
        slots["amount"] = str(target_amt)
        slots["distractor_otp"] = distractor_otp
        slots["distractor_amount"] = str(distractor_amt)

    norm_spoken = normalize_utterance(spoken, lang=language)
    script_code = _detect_script(norm_spoken.spoken_form)
    romanized = romanize_devanagari(norm_spoken.spoken_form)

    return SpeechScript(
        domain=canonical_speech_domain(domain),
        split=split,
        language=language,
        script=script_code,
        template_id=f"hard_{cat}_{split_tag}",
        template_family=f"{canonical_speech_domain(domain)}_{split_tag}_hard_{cat}",
        difficulty="hard",
        written_form=written,
        spoken_form=norm_spoken.spoken_form,
        phoneme_estimate=norm_spoken.phoneme_estimate,
        code_switched=use_hindi,
        disfluency_applied=(cat == "self_repair"),
        slots=slots,
        tts_text=norm_spoken.spoken_form,
        romanized_form=romanized,
        entities=entities,
        crosstalk_text=crosstalk_text,
        crosstalk_snr_db=crosstalk_snr_db,
    )


__all__ = [
    "HARD_CONTENT_ALIASES",
    "HARD_CONTENT_CATEGORIES",
    "SUPPORTED_SPEECH_DOMAINS",
    "SpeechScript",
    "canonical_speech_domain",
    "from_scenario_spec",
    "generate_hard_spoken_script",
    "generate_speech_script",
    "is_crosstalk_alias",
    "resolve_hard_content_category",
    "resolve_speech_language",
]
