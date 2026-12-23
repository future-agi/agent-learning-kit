"""Seeded domain script generator for synthetic ASR corpora.

Covers five core domains (``clinic_intake``, ``pharmacy_refill``, ``banking_ivr``,
``logistics``, ``hinglish_support``), custom domain vocabulary / slot overrides from
``SynthSpec.field_schema`` and ``SynthSpec.extra``, Hinglish Romanized & Devanagari+English
code-switching (leveraging :func:`fi.alk.live._perturb.apply_code_switch`), and strictly
disjoint sentence templates between ``train``/``validation`` and held-out ``test`` splits.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...live._perturb import apply_code_switch
from ..spec import SynthSpec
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
    """One generated synthetic ASR utterance with paired written and spoken forms."""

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


def canonical_speech_domain(domain: str) -> str:
    """Map aliases to a canonical built-in domain, or return the cleaned domain string."""
    cleaned = domain.strip().lower().replace("-", "_").replace(" ", "_")
    if cleaned in _DOMAIN_TEMPLATES:
        return cleaned
    return _DOMAIN_ALIASES.get(cleaned, cleaned or "clinic_intake")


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
    (INV-3). Otherwise generates a domain utterance via :func:`generate_speech_script`.
    """
    if isinstance(spec, Mapping):
        data = dict(spec)
    elif hasattr(spec, "model_dump"):
        data = spec.model_dump(mode="python")
    else:
        raise TypeError(f"from_scenario_spec expects a mapping or Pydantic model, got {type(spec).__name__}")

    domain = canonical_speech_domain(str(data.get("domain") or "clinic_intake"))
    lang = str(data.get("language") or "en").strip() or "en"
    difficulty = str(data.get("difficulty") or "medium").strip().lower() or "medium"
    authored_text = data.get("text")
    explicit_written = data.get("written_form")

    raw_written = (
        str(explicit_written).strip()
        if explicit_written is not None and str(explicit_written).strip()
        else (str(authored_text).strip() if authored_text is not None and str(authored_text).strip() else "")
    )
    if raw_written:
        norm = normalize_utterance(raw_written, lang=lang)
        script_code = _detect_script(norm.spoken_form)
        code_switched = domain == "hinglish_support" or (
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


__all__ = [
    "SUPPORTED_SPEECH_DOMAINS",
    "SpeechScript",
    "canonical_speech_domain",
    "from_scenario_spec",
    "generate_speech_script",
]
