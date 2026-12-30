"""Multi-speaker dialogue synthesis engine with exact barge-in timelines & per-speaker channels.

Supports:
* ``DialogueTurn(speaker, voice, text, gap_ms)`` where negative ``gap_ms`` produces exact
  sample-accurate barge-in / overlapping speech.
* Independent per-speaker channel chains (e.g. caller -> telephony G.711 + RIR + AGC + PLC;
  agent -> clean headset chain) mixed **after** per-channel processing.
* 4–10 turns, 15–45 s duration, returning exact pre-mix ``clean_target_stem`` and ``noise_stem``
  aligned on the same sample timeline so voiced-frame SNR is exact.
* Ground truth carrying target-speaker ``written_form``, ``spoken_form``, ``romanized_form``,
  and post-repair ``entities`` (GSTIN, PAN, IFSC, lakh/crore amount, OTP, email).
"""

from __future__ import annotations

import math
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ...harness.corpora.render import encode_pcm16_wav
from ...live import _codec, _perturb
from .acoustic import (
    apply_acoustic_mutations,
    compute_silence_ratio,
    trim_leading_trailing_silence,
)
from .critic import (
    calibrate_noise_to_voiced_snr,
    compute_overlap_ratio,
    measure_integrated_lufs,
    measure_voiced_snr_db,
)
from .indic_numbers import (
    generate_valid_gstin,
    generate_valid_ifsc,
    number_to_hindi_words,
    number_to_indian_english_words,
    romanize_devanagari,
    spell_email_for_speech,
    spell_id_for_speech,
)
from .normalize import normalize_utterance
from .scripts import is_crosstalk_alias, resolve_hard_content_category, resolve_speech_language
from .tts_base import TtsBackend, TtsDiskCache
from .tts_cloud import resolve_script_gated_lang, select_script_gated_voice


@dataclass(frozen=True)
class DialogueTurn:
    """Single turn in a multi-speaker dialogue timeline.

    ``gap_ms`` is the silence gap after the previous turn ends:
    * ``gap_ms > 0``: normal turn-taking pause.
    * ``gap_ms < 0``: barge-in / overlapping speech starting ``|gap_ms|`` before the
      previous turn finishes.
    """

    speaker: str
    voice: str
    text: str
    gap_ms: float = 250.0
    written_text: str = ""
    lang: str = ""


@dataclass(frozen=True)
class DialogueScript:
    """Generated multi-speaker dialogue script with exact target-speaker GT & post-repair entities."""

    domain: str
    split: str
    language: str
    target_speaker: str
    turns: tuple[DialogueTurn, ...]
    written_form: str
    spoken_form: str
    romanized_form: str
    entities: dict[str, Any] = field(default_factory=dict)
    crosstalk_text: str = ""
    crosstalk_snr_db: float | None = None
    flow_id: str = ""


@dataclass(frozen=True)
class DialogueResult:
    """Synthesized multi-speaker dialogue audio plus aligned clean/noise stems & audit metadata."""

    mixed_pcm: np.ndarray
    clean_target_stem: np.ndarray
    all_speech_stem: np.ndarray
    noise_stem: np.ndarray
    speaker_stems: dict[str, np.ndarray]
    sample_rate: int
    wav_bytes: bytes
    duration_s: float
    turn_timeline: tuple[dict[str, Any], ...]
    overlap_ratio: float
    measured_voiced_snr_db: float
    integrated_lufs: float
    ground_truth: dict[str, Any]
    metadata: dict[str, Any]


def _format_inr(n: int) -> str:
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


def _sample_turn_gap_ms(rng: random.Random, *, barge_in: bool = False) -> float:
    """Sample a realistic inter-turn pause (150–550 ms) or negative barge-in overlap (-280..-580 ms)."""
    if barge_in:
        return -round(float(rng.uniform(280.0, 580.0)), 1)
    return round(float(rng.uniform(150.0, 550.0)), 1)


def parse_dialogue_turns(
    raw_turns: Sequence[DialogueTurn | Mapping[str, Any] | str] | str,
    *,
    default_lang: str = "en-IN",
    seed: int = 0,
    include_barge_in: bool = False,
) -> tuple[DialogueTurn, ...]:
    """Parse builder-supplied ``dialogue_turns`` (objects, dicts, or ``'Speaker: text'`` lines)."""
    rng = random.Random(int(seed) ^ 0xD1A109)
    items: list[DialogueTurn | Mapping[str, Any] | str] = []
    if isinstance(raw_turns, str):
        for line in raw_turns.splitlines():
            cleaned = line.strip()
            if cleaned:
                items.append(cleaned)
    else:
        items = list(raw_turns)

    parsed: list[DialogueTurn] = []
    barge_indices: set[int] = set()
    if include_barge_in and len(items) >= 3:
        # 10–25% of transitions as negative-gap barge-ins
        candidates = list(range(1, len(items)))
        n_barge = max(1, min(len(candidates), int(round(len(items) * 0.2))))
        barge_indices = set(rng.sample(candidates, k=n_barge))

    for idx, item in enumerate(items):
        if isinstance(item, DialogueTurn):
            parsed.append(item)
            continue
        if isinstance(item, Mapping):
            spk = str(item.get("speaker") or ("agent" if idx % 2 == 0 else "caller")).strip().lower()
            txt = str(item.get("text") or item.get("spoken_text") or item.get("utterance") or "").strip()
            if not txt:
                continue
            written = str(item.get("written_text") or txt).strip()
            raw_gap = item.get("gap_ms")
            if idx == 0:
                gap_ms = 0.0
            elif raw_gap is not None:
                gap_ms = float(raw_gap)
            else:
                gap_ms = _sample_turn_gap_ms(rng, barge_in=(idx in barge_indices))
            turn_lang = str(item.get("lang") or item.get("language") or default_lang).strip() or default_lang
            parsed.append(
                DialogueTurn(
                    speaker=spk,
                    voice=str(item.get("voice") or "").strip(),
                    text=txt,
                    gap_ms=gap_ms,
                    written_text=written,
                    lang=turn_lang,
                )
            )
            continue
        if isinstance(item, str):
            line = item.strip()
            if not line:
                continue
            if ":" in line:
                head, body = line.split(":", 1)
                head_clean = head.strip().lower().replace(" ", "_")
                if head_clean and len(head_clean) <= 24 and body.strip():
                    spk = head_clean
                    txt = body.strip()
                else:
                    spk = "agent" if idx % 2 == 0 else "caller"
                    txt = line
            else:
                spk = "agent" if idx % 2 == 0 else "caller"
                txt = line
            gap_ms = 0.0 if idx == 0 else _sample_turn_gap_ms(rng, barge_in=(idx in barge_indices))
            parsed.append(
                DialogueTurn(
                    speaker=spk,
                    voice="",
                    text=txt,
                    gap_ms=gap_ms,
                    written_text=txt,
                    lang=default_lang,
                )
            )
    return tuple(parsed)


def _normalize_hard_categories(raw: str | Sequence[str] | None, *, seed: int) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
    else:
        parts = [str(p).strip() for p in raw if str(p).strip()]
    resolved: list[str] = []
    for p in parts:
        cat = resolve_hard_content_category(p, seed=seed)
        if cat and cat not in resolved:
            resolved.append(cat)
    return tuple(resolved)


def build_conflicting_crosstalk(
    *,
    entities: Mapping[str, Any] | None = None,
    seed: int = 0,
    language: str = "en-IN",
) -> tuple[str, float]:
    """Build deterministic conflicting-number background agent crosstalk text & target SNR (dB).

    Ensures distractor OTP and settlement amount strictly differ from the foreground caller's
    entities so the competing speaker acts as a true numeric interference trap.
    """
    _ = language
    rng = random.Random(int(seed) ^ 0xC4057A1)
    ent = entities if isinstance(entities, Mapping) else {}

    raw_otp = "".join(ch for ch in str(ent.get("otp") or "") if ch.isdigit())
    if len(raw_otp) >= 6:
        fake_otp = f"{(int(raw_otp[:6]) + rng.randint(111_111, 555_555)) % 900_000 + 100_000}"
    elif len(raw_otp) >= 4:
        fake_otp = f"{(int(raw_otp[:4]) + rng.randint(113, 887)) % 9_000 + 1_000}"
    else:
        fake_otp = f"{rng.randint(1000, 9999)}"

    raw_amt = "".join(ch for ch in str(ent.get("amount") or "") if ch.isdigit())
    if raw_amt:
        base_amt = max(50_000, int(raw_amt))
        delta = rng.randint(35, 195) * 1_000
        fake_amt = base_amt + delta
    else:
        fake_amt = rng.randint(145, 785) * 1_000

    desk_num = rng.choice(("three", "four", "six", "seven", "nine", "eleven", "twelve"))
    ct_templates = (
        (
            f"Agent desk {desk_num} verifying OTP {spell_id_for_speech(fake_otp)} "
            f"for {number_to_indian_english_words(fake_amt)} rupees."
        ),
        (
            f"Desk {desk_num} clearing NEFT transfer of {number_to_indian_english_words(fake_amt)} rupees "
            f"with token {spell_id_for_speech(fake_otp)}."
        ),
        (
            f"Counter {desk_num} reading back challan amount {number_to_indian_english_words(fake_amt)} rupees "
            f"and code {spell_id_for_speech(fake_otp)}."
        ),
        (
            f"Support bay {desk_num} approving {number_to_indian_english_words(fake_amt)} rupees "
            f"under OTP {spell_id_for_speech(fake_otp)}."
        ),
    )
    crosstalk_text = rng.choice(ct_templates)
    crosstalk_snr_db = round(float(rng.uniform(10.0, 12.0)), 2)
    return crosstalk_text, crosstalk_snr_db


DIALOGUE_FLOW_IDS: tuple[str, ...] = (
    "rtgs_vendor_payout",
    "gst_filing_correction",
    "neft_beneficiary_transfer",
    "corporate_tax_challan",
    "kyc_account_reverification",
    "loan_disbursal_drawdown",
    "inward_outward_remittance",
)

_TRAIN_EMAIL_HANDLES: tuple[str, ...] = (
    "r.sharma",
    "a.deshmukh",
    "n.verma",
    "s.iyer",
    "k.patel",
    "m.joshi",
    "d.bhatia",
    "p.chatterjee",
)
_TEST_EMAIL_HANDLES: tuple[str, ...] = (
    "priya.nair",
    "v.kulkarni",
    "t.menon",
    "r.banerjee",
    "a.kapoor",
    "s.reddy",
    "g.malhotra",
    "c.nambiar",
)
_TRAIN_EMAIL_DOMAINS: tuple[str, ...] = (
    "gmail.com",
    "finserve.co.in",
    "bharatsteel.in",
    "vyaparops.com",
)
_TEST_EMAIL_DOMAINS: tuple[str, ...] = (
    "outlook.com",
    "company.co.in",
    "meridiantrade.in",
    "treasurydesk.co.in",
)


def _select_dialogue_flow(brief: str | None, *, domain: str, seed: int) -> str:
    """Choose a realistic banking/GST flow from brief/domain cues or seeded rotation."""
    cue = f"{brief or ''} {domain or ''}".strip().lower()
    if cue:
        if re.search(r"\b(challan|pmt[\s_-]*06|advance\s+tax|corporate\s+tax)\b", cue):
            return "corporate_tax_challan"
        if re.search(r"\b(loan|disburs|drawdown|tranche|credit\s+line|working\s+capital)\b", cue):
            return "loan_disbursal_drawdown"
        if re.search(r"\b(remittance|escrow|treasury\s+transfer|outward|inward|forex)\b", cue):
            return "inward_outward_remittance"
        if re.search(r"\b(neft|beneficiary)\b", cue):
            return "neft_beneficiary_transfer"
        if re.search(r"\b(rtgs|supplier|vendor\s+payout)\b", cue):
            return "rtgs_vendor_payout"
        if re.search(r"\b(kyc|re[\s_-]*verif)\b", cue):
            return "kyc_account_reverification"
        if re.search(
            r"\b(gst\s+filing|gstr|gst\s+return|gst\s+credit|gst\s+compliance|gst\s+tax\s+payment|gst\s+correction|gst\s+invoice|tax\s+filing|gst)\b",
            cue,
        ):
            return "gst_filing_correction"
        if re.search(r"\b(tax\s+payment)\b", cue):
            return "corporate_tax_challan"
        if re.search(r"\b(compliance|limit\s+enhance|account\s+upgrade|onboarding)\b", cue):
            return "kyc_account_reverification"
    flow_rng = random.Random(int(seed) ^ 0xF10B4A)
    return flow_rng.choice(DIALOGUE_FLOW_IDS)


def _sample_dialogue_amounts(
    rng: random.Random,
    *,
    lakh_crore_heavy: bool,
) -> tuple[int, int]:
    """Sample diverse, continuous Indian lakh/crore ``(wrong_amt, final_amt)`` rupee amounts."""
    if lakh_crore_heavy:
        if rng.random() < 0.70:
            crores = rng.randint(1, 5)
            lakhs = rng.randint(2, 94)
            thousands = rng.choice((0, 0, 15, 25, 40, 50, 75))
            final_amt = crores * 10_000_000 + lakhs * 100_000 + thousands * 1_000
            delta_lakhs = rng.choice((-18, -12, -7, -4, 4, 7, 12, 18))
            wrong_amt = max(1_050_000, final_amt + delta_lakhs * 100_000)
        else:
            lakhs = rng.randint(11, 94)
            thousands = rng.randint(5, 95)
            final_amt = lakhs * 100_000 + thousands * 1_000
            delta_lakhs = rng.choice((-6, -4, -2, 2, 4, 6))
            wrong_amt = max(1_050_000, (lakhs + delta_lakhs) * 100_000 + rng.randint(0, 90) * 1_000)
    else:
        lakhs = rng.randint(1, 88)
        thousands = rng.randint(1, 98)
        hundreds = rng.choice((0, 0, 200, 500, 800))
        final_amt = lakhs * 100_000 + thousands * 1_000 + hundreds
        wrong_lakhs = max(1, lakhs + rng.choice((-3, -2, -1, 1, 2, 3)))
        wrong_thousands = rng.randint(0, 95)
        wrong_amt = wrong_lakhs * 100_000 + wrong_thousands * 1_000
    if wrong_amt == final_amt:
        wrong_amt = final_amt + (150_000 if lakh_crore_heavy else 35_000)
    return wrong_amt, final_amt


def _build_flow_dialogue_lines(
    *,
    flow_id: str,
    use_hinglish: bool,
    split_tag: str,
    gstin: str,
    ifsc: str,
    pan: str,
    email: str,
    wrong_amt: int,
    final_amt: int,
    wrong_amt_spoken: str,
    amt_spoken: str,
    wrong_otp: str,
    final_otp: str,
    include_repair: bool,
) -> dict[str, str]:
    """Return flow-specific agent/caller written & spoken lines across 7 distinct Indian banking flows."""
    is_train = split_tag == "train"
    spelled_gstin = spell_id_for_speech(gstin)
    spelled_ifsc = spell_id_for_speech(ifsc)
    spelled_pan = spell_id_for_speech(pan)
    spelled_email = spell_email_for_speech(email, style="at_the_rate")
    spelled_w_otp = spell_id_for_speech(wrong_otp)
    spelled_f_otp = spell_id_for_speech(final_otp)
    fmt_w_amt = _format_inr(wrong_amt)
    fmt_f_amt = _format_inr(final_amt)

    if use_hinglish:
        hinglish_flows: dict[str, dict[str, str]] = {
            "rtgs_vendor_payout": {
                "open_agent": (
                    "Namaste, Future FinServe priority corporate desk mein aapka swagat hai, aaj main aapki kya madad kar sakta hoon?"
                    if is_train
                    else "Good afternoon, corporate treasury support bol raha hoon. Kripya batayein kaunsa vendor settlement authorize karna hai."
                ),
                "caller_t1": (
                    "Hello bhaiya, mujhe aaj hamare current account se ek urgent supplier RTGS settlement clear karwana hai."
                    if is_train
                    else "Namaste, main corporate treasury account se ek high value vendor RTGS payout approve karwane ke liye call kar raha hoon."
                ),
                "ask_id": (
                    "Ji bilkul, verification ke liye apna fifteen character GSTIN aur beneficiary branch ka IFSC code spell karke bata dijiye."
                    if is_train
                    else "Aage badhne se pehle apna registered GSTIN aur beneficiary bank ka IFSC code ek ek akshar bolkar verify karwaiye."
                ),
                "caller_t2_w": f"Ji mera GSTIN {gstin} hai aur beneficiary branch ka IFSC code {ifsc} hai.",
                "caller_t2_s": f"Ji mera GSTIN {spelled_gstin} hai aur beneficiary branch ka IFSC code {spelled_ifsc} hai.",
                "ask_amt": (
                    "Dhanyavaad, tax profile verify ho gaya hai. Ab exact rupee settlement amount aur verification OTP confirm kar dijiye."
                    if is_train
                    else "Profile match ho gaya hai. Ab exact RTGS settlement amount rupaye mein aur apna one time verification code bata dijiye."
                ),
                "repair_w": f"Transfer amount {fmt_w_amt} hai, nahi rukiye sorry, {fmt_f_amt} kar dijiye, aur OTP {wrong_otp} nahi, wait {final_otp} hai.",
                "repair_s": f"Transfer amount {wrong_amt_spoken} rupaye hai, nahi rukiye sorry, {amt_spoken} rupaye kar dijiye, aur OTP {spelled_w_otp} nahi, wait {spelled_f_otp} hai.",
                "norepair_w": f"Settlement amount {fmt_f_amt} hai aur mera verification OTP {final_otp} hai.",
                "norepair_s": f"Settlement amount {amt_spoken} rupaye hai aur mera verification OTP {spelled_f_otp} hai.",
                "ask_email": (
                    "Theek hai, settlement receipt kis email address par bhejni hai, aur apna ten character PAN number bhi confirm kijiye."
                    if is_train
                    else "Receipt ke liye apna registered email address aur ten character PAN number dobara confirm kar dijiye."
                ),
                "caller_t4_w": f"Receipt {email} par bhej dijiye aur mera PAN number {pan} note kar lijiye.",
                "caller_t4_s": f"Receipt {spelled_email} par bhej dijiye aur mera PAN number {spelled_pan} note kar lijiye.",
                "close_agent": (
                    "Sab details confirm ho gayi hain aur aapka RTGS payout immediate processing ke liye queue kar diya gaya hai."
                    if is_train
                    else "Aapka updated RTGS settlement authorize ho gaya hai aur confirmation advice email par bhej di gayi hai."
                ),
                "caller_t5": (
                    "Haan ji, please abhi process kar dijiye aur UTR reference number SMS kar dena."
                    if is_train
                    else "Bahut shukriya, UTR confirmation aate hi hamare finance desk par share kar dijiye."
                ),
            },
            "gst_filing_correction": {
                "open_agent": (
                    "Namaste, GST corporate tax reconciliation desk bol raha hoon. Aaj kis filing adjustment mein madad chahiye?"
                    if is_train
                    else "Good morning, indirect tax banking helpline mein aapka swagat hai. Kripya apni GST filing query batayein."
                ),
                "caller_t1": (
                    "Hello sir, hamare GSTR three B return ka tax credit mismatch correct karke electronic cash ledger debit karwana hai."
                    if is_train
                    else "Namaste, humne pichhle mahine ke GST filing mein ek debit entry revise ki hai, usi ka payment release karwana hai."
                ),
                "ask_id": (
                    "Sure, portal match ke liye apna fifteen character GSTIN aur authorized bank branch ka IFSC code spell kijiye."
                    if is_train
                    else "Kripya apna registered GSTIN aur tax debit account ke branch ka IFSC code ek ek akshar batayein."
                ),
                "caller_t2_w": f"Hamara company GSTIN {gstin} hai aur debit branch ka IFSC {ifsc} hai.",
                "caller_t2_s": f"Hamara company GSTIN {spelled_gstin} hai aur debit branch ka IFSC {spelled_ifsc} hai.",
                "ask_amt": (
                    "GSTIN record active dikh raha hai. Ab revised GST liability amount rupaye mein aur apna verification OTP batayein."
                    if is_train
                    else "Tax profile verified hai. Ab final GST ledger deposit amount aur SMS par aaya OTP confirm kijiye."
                ),
                "repair_w": f"GST debit {fmt_w_amt} bol raha tha, ek second galat bol diya, {fmt_f_amt} lock kijiye, aur OTP {wrong_otp} nahi, {final_otp} hai.",
                "repair_s": f"GST debit {wrong_amt_spoken} rupaye bol raha tha, ek second galat bol diya, {amt_spoken} rupaye lock kijiye, aur OTP {spelled_w_otp} nahi, {spelled_f_otp} hai.",
                "norepair_w": f"Revised GST deposit {fmt_f_amt} hai aur verification OTP {final_otp} hai.",
                "norepair_s": f"Revised GST deposit {amt_spoken} rupaye hai aur verification OTP {spelled_f_otp} hai.",
                "ask_email": (
                    "Acknowledged. Filing acknowledgement kis email par bhejein, aur authorized signatory ka PAN bhi verify kar dijiye."
                    if is_train
                    else "Challan receipt ke liye company email address aur ten character PAN number confirm kar dijiye."
                ),
                "caller_t4_w": f"Acknowledgement {email} par bhej dena aur company PAN {pan} hai.",
                "caller_t4_s": f"Acknowledgement {spelled_email} par bhej dena aur company PAN {spelled_pan} hai.",
                "close_agent": (
                    "Aapka revised GST ledger debit approve ho gaya hai aur CIN number kuch hi minute mein generate ho jayega."
                    if is_train
                    else "GST payment adjustment authorize ho chuka hai aur acknowledgement mail par bhej diya gaya hai."
                ),
                "caller_t5": (
                    "Theek hai sir, CIN slip aate hi portal par update kar dijiye, dhanyavaad."
                    if is_train
                    else "Ji bilkul, filing reference number email par zaroor bhej dena, thank you."
                ),
            },
            "neft_beneficiary_transfer": {
                "open_agent": (
                    "Namaste, Bharat Commercial NEFT beneficiary support bol raha hoon. Aaj kis transfer mein aapki help karoon?"
                    if is_train
                    else "Hello, corporate NEFT clearing desk mein swagat hai. Batayein kaunsa beneficiary transfer process karna hai."
                ),
                "caller_t1": (
                    "Hi ma'am, naye added vendor beneficiary ke liye NEFT payout approve karwana hai jo cooling period ke baad active hua hai."
                    if is_train
                    else "Namaste ji, hamare logistics partner ka NEFT batch hold par hai, uska beneficiary verification complete karna hai."
                ),
                "ask_id": (
                    "Beneficiary match ke liye apna GSTIN number aur receiver bank branch ka eleven character IFSC code spell kijiye."
                    if is_train
                    else "Pehle apna business GSTIN aur beneficiary branch ka IFSC code saaf saaf spell karke batayein."
                ),
                "caller_t2_w": f"Note kijiye GSTIN {gstin} hai aur receiver ka IFSC code {ifsc} hai.",
                "caller_t2_s": f"Note kijiye GSTIN {spelled_gstin} hai aur receiver ka IFSC code {spelled_ifsc} hai.",
                "ask_amt": (
                    "Beneficiary bank code validate ho gaya. Ab NEFT transfer ka exact amount aur apna mobile OTP bata dijiye."
                    if is_train
                    else "IFSC branch mil gayi hai. Ab exact NEFT payout amount aur apna authorization OTP confirm kijiye."
                ),
                "repair_w": f"NEFT amount {fmt_w_amt} nahi, sorry revise kar dijiye, exact {fmt_f_amt} bhejna hai, aur OTP {wrong_otp} ki jagah {final_otp} hai.",
                "repair_s": f"NEFT amount {wrong_amt_spoken} rupaye nahi, sorry revise kar dijiye, exact {amt_spoken} rupaye bhejna hai, aur OTP {spelled_w_otp} ki jagah {spelled_f_otp} hai.",
                "norepair_w": f"NEFT transfer amount {fmt_f_amt} hai aur mera OTP {final_otp} hai.",
                "norepair_s": f"NEFT transfer amount {amt_spoken} rupaye hai aur mera OTP {spelled_f_otp} hai.",
                "ask_email": (
                    "Done, payment advice kis email address par bhejni hai aur compliance ke liye apna PAN number confirm kijiye."
                    if is_train
                    else "NEFT advice bhejne ke liye email ID aur ten character PAN number dobara bata dijiye."
                ),
                "caller_t4_w": f"Payment advice {email} par bhejiye aur PAN number {pan} register hai.",
                "caller_t4_s": f"Payment advice {spelled_email} par bhejiye aur PAN number {spelled_pan} register hai.",
                "close_agent": (
                    "NEFT batch release ho gaya hai aur agle clearing cycle mein beneficiary account mein credit ho jayega."
                    if is_train
                    else "Aapka beneficiary NEFT transfer authorize ho chuka hai aur UTR alert bhej diya gaya hai."
                ),
                "caller_t5": (
                    "Shukriya, beneficiary ko credit hote hi confirmation message bhej dijiyega."
                    if is_train
                    else "Okay done, please batch reference number aur receipt mail kar dena."
                ),
            },
            "corporate_tax_challan": {
                "open_agent": (
                    "Namaste, corporate advance tax aur challan clearance desk mein aapka swagat hai. Kaise madad kar sakta hoon?"
                    if is_train
                    else "Good afternoon, direct tax challan authorization desk bol raha hoon. Kaunsa challan clear karwana hai?"
                ),
                "caller_t1": (
                    "Hello sir, mujhe is quarter ka corporate advance tax challan hamare current account se clear karwana hai."
                    if is_train
                    else "Namaste, hamara quarterly tax challan pending approval mein dikh raha hai, uska debit authorize karna hai."
                ),
                "ask_id": (
                    "Challan verify karne ke liye apna fifteen character GSTIN aur nodal bank branch ka IFSC code spell kijiye."
                    if is_train
                    else "Verification ke liye apna corporate GSTIN aur tax collecting branch ka IFSC code bata dijiye."
                ),
                "caller_t2_w": f"Sir GSTIN {gstin} hai aur nodal branch ka IFSC {ifsc} hai.",
                "caller_t2_s": f"Sir GSTIN {spelled_gstin} hai aur nodal branch ka IFSC {spelled_ifsc} hai.",
                "ask_amt": (
                    "Entity profile match ho gayi hai. Ab exact challan amount rupaye mein aur apna security OTP bata dijiye."
                    if is_train
                    else "Taxpayer details confirm hain. Ab challan ki exact rashi aur apna one time passcode read out kijiye."
                ),
                "repair_w": f"Challan amount {fmt_w_amt} hai, wait sir correct kar lijiye, final amount {fmt_f_amt} hai, aur OTP {wrong_otp} nahi {final_otp} daaliye.",
                "repair_s": f"Challan amount {wrong_amt_spoken} rupaye hai, wait sir correct kar lijiye, final amount {amt_spoken} rupaye hai, aur OTP {spelled_w_otp} nahi {spelled_f_otp} daaliye.",
                "norepair_w": f"Challan ka exact amount {fmt_f_amt} hai aur security OTP {final_otp} hai.",
                "norepair_s": f"Challan ka exact amount {amt_spoken} rupaye hai aur security OTP {spelled_f_otp} hai.",
                "ask_email": (
                    "Challan counterfoil kis email address par bhejein, aur saath mein corporate PAN number bhi confirm kar dijiye."
                    if is_train
                    else "Paid challan PDF bhejne ke liye email address aur ten digit PAN number verify karwaiye."
                ),
                "caller_t4_w": f"Challan copy {email} par bhej dijiye aur hamara PAN {pan} hai.",
                "caller_t4_s": f"Challan copy {spelled_email} par bhej dijiye aur hamara PAN {spelled_pan} hai.",
                "close_agent": (
                    "Aapka corporate tax challan authorize ho gaya hai aur BSR code ke saath receipt email par bhej di gayi hai."
                    if is_train
                    else "Tax challan debit successful hai aur stamped PDF receipt aapke mail par aa jayegi."
                ),
                "caller_t5": (
                    "Bahut badhiya, please BSR serial number bhi email body mein mention kar dena."
                    if is_train
                    else "Dhanyavaad sir, paid challan PDF milte hi auditor ko forward kar dunga."
                ),
            },
            "kyc_account_reverification": {
                "open_agent": (
                    "Namaste, corporate KYC compliance aur trade limit desk bol raha hoon. Aaj main aapki kya sahayata karoon?"
                    if is_train
                    else "Hello, business KYC reverification desk mein swagat hai. Kripya apni account upgrade request batayein."
                ),
                "caller_t1": (
                    "Namaste, hamare corporate current account ka annual KYC update aur daily transfer limit enhance karwana hai."
                    if is_train
                    else "Hello, compliance hold hatane ke liye KYC reverification aur treasury payout limit review karwana hai."
                ),
                "ask_id": (
                    "KYC file open karne ke liye apna GSTIN number aur home branch ka IFSC code ek ek akshar spell kijiye."
                    if is_train
                    else "Record pull karne ke liye registered GSTIN aur account branch ka IFSC code batayein."
                ),
                "caller_t2_w": f"Hamara registered GSTIN {gstin} hai aur home branch IFSC {ifsc} hai.",
                "caller_t2_s": f"Hamara registered GSTIN {spelled_gstin} hai aur home branch IFSC {spelled_ifsc} hai.",
                "ask_amt": (
                    "KYC record mil gaya hai. Ab aap kitni daily transfer limit set karwana chahte hain aur apna verification OTP batayein."
                    if is_train
                    else "Account details verified hain. Ab requested daily settlement limit rupaye mein aur apna OTP confirm kijiye."
                ),
                "repair_w": f"Limit {fmt_w_amt} rakhni thi, actually rukiye, {fmt_f_amt} approve kar dijiye, aur OTP {wrong_otp} galat tha, {final_otp} note kijiye.",
                "repair_s": f"Limit {wrong_amt_spoken} rupaye rakhni thi, actually rukiye, {amt_spoken} rupaye approve kar dijiye, aur OTP {spelled_w_otp} galat tha, {spelled_f_otp} note kijiye.",
                "norepair_w": f"Requested daily limit {fmt_f_amt} hai aur mera OTP {final_otp} hai.",
                "norepair_s": f"Requested daily limit {amt_spoken} rupaye hai aur mera OTP {spelled_f_otp} hai.",
                "ask_email": (
                    "Updated KYC certificate kis email par bhejein, aur corporate PAN number bhi ek baar spell karke confirm kijiye."
                    if is_train
                    else "Compliance confirmation ke liye registered email ID aur ten character PAN verify kar dijiye."
                ),
                "caller_t4_w": f"Certificate {email} par bhej dena aur hamara PAN number {pan} hai.",
                "caller_t4_s": f"Certificate {spelled_email} par bhej dena aur hamara PAN number {spelled_pan} hai.",
                "close_agent": (
                    "Aapka corporate KYC update complete ho gaya hai aur nayi daily transfer limit immediately active kar di gayi hai."
                    if is_train
                    else "Reverification approve ho gaya hai aur enhanced limit ka confirmation email bhej diya gaya hai."
                ),
                "caller_t5": (
                    "Great, thank you so much, please SMS par bhi limit activation alert bhej dijiye."
                    if is_train
                    else "Dhanyavaad, compliance team ko email receipt milte hi hum transfers start kar denge."
                ),
            },
            "loan_disbursal_drawdown": {
                "open_agent": (
                    "Namaste, corporate credit aur working capital loan desk bol raha hoon. Aaj kis drawdown mein help chahiye?"
                    if is_train
                    else "Good afternoon, commercial loan disbursal desk mein aapka swagat hai. Kripya apni tranche request batayein."
                ),
                "caller_t1": (
                    "Hello bhaiya, hamari sanctioned working capital facility se naya loan disbursal tranche release karwana hai."
                    if is_train
                    else "Namaste, factory machinery invoice ke against sanctioned term loan ka agla drawdown disburse karwana hai."
                ),
                "ask_id": (
                    "Sanction letter match karne ke liye apna GSTIN aur disbursement account branch ka IFSC code spell kijiye."
                    if is_train
                    else "Loan profile verify karne ke liye apna business GSTIN aur credit branch ka IFSC code bata dijiye."
                ),
                "caller_t2_w": f"Ji GSTIN {gstin} hai aur loan credit branch ka IFSC {ifsc} hai.",
                "caller_t2_s": f"Ji GSTIN {spelled_gstin} hai aur loan credit branch ka IFSC {spelled_ifsc} hai.",
                "ask_amt": (
                    "Sanction line active hai. Ab exact loan disbursal tranche amount rupaye mein aur apna verification OTP confirm kijiye."
                    if is_train
                    else "Credit facility verified hai. Ab exact drawdown amount aur authorized signatory ka OTP bata dijiye."
                ),
                "repair_w": f"Drawdown {fmt_w_amt} bola tha, galti se purana figure bol diya, {fmt_f_amt} disburse kijiye, aur OTP {wrong_otp} nahi {final_otp} hai.",
                "repair_s": f"Drawdown {wrong_amt_spoken} rupaye bola tha, galti se purana figure bol diya, {amt_spoken} rupaye disburse kijiye, aur OTP {spelled_w_otp} nahi {spelled_f_otp} hai.",
                "norepair_w": f"Disbursal tranche amount {fmt_f_amt} hai aur verification OTP {final_otp} hai.",
                "norepair_s": f"Disbursal tranche amount {amt_spoken} rupaye hai aur verification OTP {spelled_f_otp} hai.",
                "ask_email": (
                    "Disbursal schedule kis email par bhejna hai, aur company ka ten character PAN number bhi confirm kar dijiye."
                    if is_train
                    else "Loan advice aur repayment schedule ke liye email address aur PAN number verify kijiye."
                ),
                "caller_t4_w": f"Schedule {email} par bhej dijiye aur company PAN {pan} note kar lijiye.",
                "caller_t4_s": f"Schedule {spelled_email} par bhej dijiye aur company PAN {spelled_pan} note kar lijiye.",
                "close_agent": (
                    "Aapka loan disbursal tranche approve ho gaya hai aur funds same day credit ke liye schedule ho gaye hain."
                    if is_train
                    else "Drawdown request authorize ho chuki hai aur disbursal advice aapke registered email par bhej di gayi hai."
                ),
                "caller_t5": (
                    "Thank you sir, credit advice aate hi hamare accounts department ko inform ho jayega."
                    if is_train
                    else "Bahut dhanyavaad, please UTR aur repayment schedule mail par zaroor bhej dena."
                ),
            },
            "inward_outward_remittance": {
                "open_agent": (
                    "Namaste, treasury remittance aur escrow settlement desk mein aapka swagat hai. Kaise madad kar sakta hoon?"
                    if is_train
                    else "Good morning, corporate remittance desk bol raha hoon. Kripya batayein kaunsa escrow transfer release karna hai."
                ),
                "caller_t1": (
                    "Hello, mujhe hamare escrow collection account se regional vendor ke liye ek outward remittance release karwana hai."
                    if is_train
                    else "Namaste, hamare distribution hub ka inward remittance reconciliation complete karke payout release karwana hai."
                ),
                "ask_id": (
                    "Escrow mapping ke liye apna fifteen character GSTIN aur settlement branch ka IFSC code spell karke batayein."
                    if is_train
                    else "Remittance verify karne ke liye apna registered GSTIN aur beneficiary branch ka IFSC code bata dijiye."
                ),
                "caller_t2_w": f"Mera GSTIN {gstin} hai aur settlement branch ka IFSC code {ifsc} hai.",
                "caller_t2_s": f"Mera GSTIN {spelled_gstin} hai aur settlement branch ka IFSC code {spelled_ifsc} hai.",
                "ask_amt": (
                    "Escrow account active hai. Ab exact remittance amount rupaye mein aur apna security OTP confirm kar dijiye."
                    if is_train
                    else "Remittance mandate verified hai. Ab final transfer amount aur SMS par aaya verification code batayein."
                ),
                "repair_w": f"Remittance {fmt_w_amt} hai, ek minute change kijiye, exact {fmt_f_amt} release karna hai, aur OTP {wrong_otp} nahi {final_otp} hai.",
                "repair_s": f"Remittance {wrong_amt_spoken} rupaye hai, ek minute change kijiye, exact {amt_spoken} rupaye release karna hai, aur OTP {spelled_w_otp} nahi {spelled_f_otp} hai.",
                "norepair_w": f"Remittance amount {fmt_f_amt} hai aur security OTP {final_otp} hai.",
                "norepair_s": f"Remittance amount {amt_spoken} rupaye hai aur security OTP {spelled_f_otp} hai.",
                "ask_email": (
                    "Remittance advice kis email par bhejni hai, aur compliance record ke liye apna PAN number bhi confirm kijiye."
                    if is_train
                    else "Settlement confirmation ke liye apna registered email aur ten character PAN verify kijiye."
                ),
                "caller_t4_w": f"Advice {email} par bhej dijiye aur hamara PAN number {pan} hai.",
                "caller_t4_s": f"Advice {spelled_email} par bhej dijiye aur hamara PAN number {spelled_pan} hai.",
                "close_agent": (
                    "Aapka escrow remittance release authorize ho gaya hai aur advice aapke email par dispatch kar di gayi hai."
                    if is_train
                    else "Treasury remittance queue ho gaya hai aur settlement advice thodi der mein email par mil jayegi."
                ),
                "caller_t5": (
                    "Shukriya ji, remittance reference number SMS aur email dono par bhej dena."
                    if is_train
                    else "Thank you, settlement complete hote hi confirmation alert zaroor bhejiyega."
                ),
            },
        }
        chosen = hinglish_flows[flow_id]
    else:
        en_flows: dict[str, dict[str, str]] = {
            "rtgs_vendor_payout": {
                "open_agent": (
                    "Welcome to Future FinServe priority desk, how may I assist you with your business transfer today?"
                    if is_train
                    else "Good afternoon, corporate treasury support speaking. Please state the transaction you want to authorize."
                ),
                "caller_t1": (
                    "Hello, I need to authorize an urgent vendor RTGS settlement from our current account today."
                    if is_train
                    else "Hi, I am calling to clear a high value supplier payout from our corporate treasury account."
                ),
                "ask_id": (
                    "Sure, could you please spell out your fifteen character GSTIN and your branch IFSC code for verification?"
                    if is_train
                    else "Before we proceed, please dictate your registered GSTIN along with the beneficiary IFSC code."
                ),
                "caller_t2_w": f"My GSTIN is {gstin} and the branch IFSC code is {ifsc}.",
                "caller_t2_s": f"My GSTIN is {spelled_gstin} and the branch IFSC code is {spelled_ifsc}.",
                "ask_amt": (
                    "Thank you, I have verified the tax profile. What is the settlement amount and the verification OTP?"
                    if is_train
                    else "Profile matched. Now read out the exact rupee settlement amount and the one time verification code."
                ),
                "repair_w": f"The transfer amount is {fmt_w_amt}, no wait, sorry, make it {fmt_f_amt}, and the OTP is {wrong_otp}, wait not {wrong_otp}, it is {final_otp}.",
                "repair_s": f"The transfer amount is {wrong_amt_spoken} rupees, no wait, sorry, make it {amt_spoken} rupees, and the OTP is {spelled_w_otp}, wait not {spelled_w_otp}, it is {spelled_f_otp}.",
                "norepair_w": f"The transfer amount is {fmt_f_amt} and the OTP is {final_otp}.",
                "norepair_s": f"The transfer amount is {amt_spoken} rupees and the OTP is {spelled_f_otp}.",
                "ask_email": (
                    "Got it, and which email address should I send the settlement advice to, plus confirm your PAN number?"
                    if is_train
                    else "Please confirm the registered email address for the receipt and verify your ten character PAN."
                ),
                "caller_t4_w": f"Send the receipt to {email} and my PAN is {pan}.",
                "caller_t4_s": f"Send the receipt to {spelled_email} and my PAN is {spelled_pan}.",
                "close_agent": (
                    "Everything is confirmed and queued for immediate RTGS settlement. Thank you for calling."
                    if is_train
                    else "Your updated settlement request has been authorized and the receipt is on its way."
                ),
                "caller_t5": (
                    "Yes, please process it right away and keep the UTR reference handy."
                    if is_train
                    else "Thank you, please email the settlement advice as soon as it clears."
                ),
            },
            "gst_filing_correction": {
                "open_agent": (
                    "Welcome to the GST tax reconciliation desk, how can I help with your return payment today?"
                    if is_train
                    else "Good morning, corporate indirect tax support speaking. Which GST adjustment are you authorizing?"
                ),
                "caller_t1": (
                    "Hello, I need to release a revised GST cash ledger debit after correcting our monthly filing."
                    if is_train
                    else "Hi, we reconciled an input credit difference on our GSTR return and need to clear the debit."
                ),
                "ask_id": (
                    "Please spell out your fifteen character company GSTIN and the debit branch IFSC code."
                    if is_train
                    else "To locate your tax profile, dictate your registered GSTIN and bank branch IFSC code."
                ),
                "caller_t2_w": f"Our company GSTIN is {gstin} and the debit branch IFSC is {ifsc}.",
                "caller_t2_s": f"Our company GSTIN is {spelled_gstin} and the debit branch IFSC is {spelled_ifsc}.",
                "ask_amt": (
                    "The GST profile is active. Please confirm the revised tax deposit amount and your security OTP."
                    if is_train
                    else "Tax profile verified. State the exact GST ledger amount in rupees and the verification code."
                ),
                "repair_w": f"The GST deposit is {fmt_w_amt}, sorry hold on, update it to {fmt_f_amt}, and the OTP is {wrong_otp}, no actually {final_otp}.",
                "repair_s": f"The GST deposit is {wrong_amt_spoken} rupees, sorry hold on, update it to {amt_spoken} rupees, and the OTP is {spelled_w_otp}, no actually {spelled_f_otp}.",
                "norepair_w": f"The revised GST deposit is {fmt_f_amt} and my verification OTP is {final_otp}.",
                "norepair_s": f"The revised GST deposit is {amt_spoken} rupees and my verification OTP is {spelled_f_otp}.",
                "ask_email": (
                    "Where should we email the filing acknowledgement, and please confirm the ten character PAN."
                    if is_train
                    else "Please provide the email address for the CIN receipt and confirm your corporate PAN."
                ),
                "caller_t4_w": f"Email the acknowledgement to {email} and our PAN is {pan}.",
                "caller_t4_s": f"Email the acknowledgement to {spelled_email} and our PAN is {spelled_pan}.",
                "close_agent": (
                    "Your revised GST ledger payment is approved and the CIN receipt will arrive shortly."
                    if is_train
                    else "The GST debit adjustment is authorized and confirmation has been emailed."
                ),
                "caller_t5": (
                    "Thanks, please ensure the CIN reference appears on the receipt."
                    if is_train
                    else "Great, thank you for clearing the filing payment promptly."
                ),
            },
            "neft_beneficiary_transfer": {
                "open_agent": (
                    "Welcome to corporate NEFT beneficiary support, how may I assist you today?"
                    if is_train
                    else "Hello, NEFT clearing desk speaking. Which beneficiary payout would you like to release?"
                ),
                "caller_t1": (
                    "Hi, I want to authorize a NEFT payout to a newly activated supplier beneficiary."
                    if is_train
                    else "Good afternoon, our logistics partner NEFT transfer is on hold for verification."
                ),
                "ask_id": (
                    "Please spell your business GSTIN and the beneficiary branch IFSC code to verify the payee."
                    if is_train
                    else "Read out your registered GSTIN and the receiving branch IFSC code letter by letter."
                ),
                "caller_t2_w": f"My GSTIN is {gstin} and the beneficiary IFSC code is {ifsc}.",
                "caller_t2_s": f"My GSTIN is {spelled_gstin} and the beneficiary IFSC code is {spelled_ifsc}.",
                "ask_amt": (
                    "Beneficiary bank code validated. What is the exact NEFT amount and your one time passcode?"
                    if is_train
                    else "Payee branch confirmed. Now give me the NEFT payout amount and the verification OTP."
                ),
                "repair_w": f"Send {fmt_w_amt}, wait please revise that to {fmt_f_amt}, and the OTP is {wrong_otp}, sorry it is {final_otp}.",
                "repair_s": f"Send {wrong_amt_spoken} rupees, wait please revise that to {amt_spoken} rupees, and the OTP is {spelled_w_otp}, sorry it is {spelled_f_otp}.",
                "norepair_w": f"The NEFT payout amount is {fmt_f_amt} and the OTP is {final_otp}.",
                "norepair_s": f"The NEFT payout amount is {amt_spoken} rupees and the OTP is {spelled_f_otp}.",
                "ask_email": (
                    "Which email address should receive the NEFT advice, and please confirm your corporate PAN."
                    if is_train
                    else "Confirm the email address for payment advice and read out your ten character PAN."
                ),
                "caller_t4_w": f"Send the NEFT advice to {email} and our PAN is {pan}.",
                "caller_t4_s": f"Send the NEFT advice to {spelled_email} and our PAN is {spelled_pan}.",
                "close_agent": (
                    "Your NEFT transfer is released for the next clearing batch and advice has been queued."
                    if is_train
                    else "Beneficiary verification is complete and your NEFT batch is now authorized."
                ),
                "caller_t5": (
                    "Thank you, please notify us once the beneficiary credit completes."
                    if is_train
                    else "Appreciate the help, please include the batch reference in the email."
                ),
            },
            "corporate_tax_challan": {
                "open_agent": (
                    "Welcome to the corporate tax challan clearance desk, how may I help you today?"
                    if is_train
                    else "Good afternoon, direct tax challan support speaking. Which challan payment are we clearing?"
                ),
                "caller_t1": (
                    "Hello, I need to authorize our quarterly corporate advance tax challan from our current account."
                    if is_train
                    else "Hi, our quarterly tax challan is awaiting debit authorization on the banking portal."
                ),
                "ask_id": (
                    "Please spell out your company GSTIN and the nodal branch IFSC code for verification."
                    if is_train
                    else "Dictate your registered GSTIN and the collecting bank branch IFSC code."
                ),
                "caller_t2_w": f"The company GSTIN is {gstin} and the nodal IFSC code is {ifsc}.",
                "caller_t2_s": f"The company GSTIN is {spelled_gstin} and the nodal IFSC code is {spelled_ifsc}.",
                "ask_amt": (
                    "Taxpayer profile matched. Confirm the exact challan amount in rupees and the security OTP."
                    if is_train
                    else "Account verified. Please read out the exact challan value and your verification OTP."
                ),
                "repair_w": f"The challan is {fmt_w_amt}, hold on correct that to {fmt_f_amt}, and the OTP is {wrong_otp}, no make it {final_otp}.",
                "repair_s": f"The challan is {wrong_amt_spoken} rupees, hold on correct that to {amt_spoken} rupees, and the OTP is {spelled_w_otp}, no make it {spelled_f_otp}.",
                "norepair_w": f"The exact challan amount is {fmt_f_amt} and my security OTP is {final_otp}.",
                "norepair_s": f"The exact challan amount is {amt_spoken} rupees and my security OTP is {spelled_f_otp}.",
                "ask_email": (
                    "Where should I send the stamped challan counterfoil, and please verify your PAN number."
                    if is_train
                    else "Confirm the email address for the paid challan PDF and state your corporate PAN."
                ),
                "caller_t4_w": f"Send the challan copy to {email} and our PAN is {pan}.",
                "caller_t4_s": f"Send the challan copy to {spelled_email} and our PAN is {spelled_pan}.",
                "close_agent": (
                    "Your corporate tax challan has been debited and the receipt with BSR code is emailed."
                    if is_train
                    else "The tax challan is authorized and the stamped PDF counterfoil is on its way."
                ),
                "caller_t5": (
                    "Thanks, please make sure the BSR serial number is listed on the email."
                    if is_train
                    else "Thank you, I will forward the paid challan to our auditor right away."
                ),
            },
            "kyc_account_reverification": {
                "open_agent": (
                    "Welcome to corporate KYC compliance and limit review, how can I assist you?"
                    if is_train
                    else "Hello, business KYC reverification desk speaking. What account update do you need?"
                ),
                "caller_t1": (
                    "Hello, we need to complete annual KYC reverification and raise our daily transfer limit."
                    if is_train
                    else "Hi, I am calling to clear a compliance hold and update our daily treasury payout limit."
                ),
                "ask_id": (
                    "To open your KYC record, please spell your GSTIN and home branch IFSC code."
                    if is_train
                    else "Please provide your registered GSTIN and account branch IFSC code letter by letter."
                ),
                "caller_t2_w": f"Our registered GSTIN is {gstin} and our home branch IFSC is {ifsc}.",
                "caller_t2_s": f"Our registered GSTIN is {spelled_gstin} and our home branch IFSC is {spelled_ifsc}.",
                "ask_amt": (
                    "KYC file verified. What daily settlement limit in rupees are you requesting, plus your OTP?"
                    if is_train
                    else "Record matched. Please state the requested daily limit amount and your verification OTP."
                ),
                "repair_w": f"Set the limit to {fmt_w_amt}, actually wait, make it {fmt_f_amt}, and the OTP is {wrong_otp}, sorry it is {final_otp}.",
                "repair_s": f"Set the limit to {wrong_amt_spoken} rupees, actually wait, make it {amt_spoken} rupees, and the OTP is {spelled_w_otp}, sorry it is {spelled_f_otp}.",
                "norepair_w": f"The requested daily limit is {fmt_f_amt} and my OTP is {final_otp}.",
                "norepair_s": f"The requested daily limit is {amt_spoken} rupees and my OTP is {spelled_f_otp}.",
                "ask_email": (
                    "Which email should receive the updated KYC certificate, and confirm your ten character PAN."
                    if is_train
                    else "Please verify the registered email address and corporate PAN for compliance records."
                ),
                "caller_t4_w": f"Send the certificate to {email} and our PAN is {pan}.",
                "caller_t4_s": f"Send the certificate to {spelled_email} and our PAN is {spelled_pan}.",
                "close_agent": (
                    "Your KYC reverification is approved and the enhanced daily transfer limit is active."
                    if is_train
                    else "Compliance update is complete and confirmation has been emailed to your team."
                ),
                "caller_t5": (
                    "Thank you, please send an SMS confirmation once the new limit reflects."
                    if is_train
                    else "Thanks for the quick turnaround, we will watch for the confirmation email."
                ),
            },
            "loan_disbursal_drawdown": {
                "open_agent": (
                    "Welcome to corporate credit and loan disbursal support, how may I assist you today?"
                    if is_train
                    else "Good afternoon, commercial loan drawdown desk speaking. Which tranche are you requesting?"
                ),
                "caller_t1": (
                    "Hello, I need to release a working capital drawdown tranche from our sanctioned loan facility."
                    if is_train
                    else "Hi, I am calling to authorize the next term loan disbursal against our equipment invoice."
                ),
                "ask_id": (
                    "Please spell your business GSTIN and the credit account branch IFSC code."
                    if is_train
                    else "To verify the credit line, dictate your registered GSTIN and disbursement branch IFSC."
                ),
                "caller_t2_w": f"Our GSTIN is {gstin} and the loan branch IFSC is {ifsc}.",
                "caller_t2_s": f"Our GSTIN is {spelled_gstin} and the loan branch IFSC is {spelled_ifsc}.",
                "ask_amt": (
                    "Credit facility is active. Confirm the exact drawdown amount in rupees and your security OTP."
                    if is_train
                    else "Sanction line verified. State the exact loan disbursal tranche and verification OTP."
                ),
                "repair_w": f"Disburse {fmt_w_amt}, sorry wrong figure, change it to {fmt_f_amt}, and the OTP is {wrong_otp}, wait it is {final_otp}.",
                "repair_s": f"Disburse {wrong_amt_spoken} rupees, sorry wrong figure, change it to {amt_spoken} rupees, and the OTP is {spelled_w_otp}, wait it is {spelled_f_otp}.",
                "norepair_w": f"The loan disbursal amount is {fmt_f_amt} and my verification OTP is {final_otp}.",
                "norepair_s": f"The loan disbursal amount is {amt_spoken} rupees and my verification OTP is {spelled_f_otp}.",
                "ask_email": (
                    "Where should we email the disbursal schedule, and please confirm the corporate PAN."
                    if is_train
                    else "Confirm the email address for the repayment schedule and your ten character PAN."
                ),
                "caller_t4_w": f"Email the schedule to {email} and our corporate PAN is {pan}.",
                "caller_t4_s": f"Email the schedule to {spelled_email} and our corporate PAN is {spelled_pan}.",
                "close_agent": (
                    "Your loan disbursal tranche is approved for same day credit and advice is emailed."
                    if is_train
                    else "Drawdown request is authorized and the disbursal schedule has been dispatched."
                ),
                "caller_t5": (
                    "Thank you, please include the UTR and repayment schedule in the email."
                    if is_train
                    else "Great, our accounts team will track the credit advice once received."
                ),
            },
            "inward_outward_remittance": {
                "open_agent": (
                    "Welcome to the treasury remittance and escrow desk, how can I help you today?"
                    if is_train
                    else "Good morning, corporate remittance desk speaking. Which escrow release are you authorizing?"
                ),
                "caller_t1": (
                    "Hello, I need to release an outward remittance from our escrow collection account."
                    if is_train
                    else "Hi, we need to reconcile an inward remittance and release the regional vendor payout."
                ),
                "ask_id": (
                    "For escrow verification, please spell your GSTIN and the settlement branch IFSC code."
                    if is_train
                    else "Read out your registered GSTIN and the beneficiary settlement branch IFSC code."
                ),
                "caller_t2_w": f"My GSTIN is {gstin} and the settlement branch IFSC is {ifsc}.",
                "caller_t2_s": f"My GSTIN is {spelled_gstin} and the settlement branch IFSC is {spelled_ifsc}.",
                "ask_amt": (
                    "Escrow mandate verified. Please state the exact remittance amount and your security OTP."
                    if is_train
                    else "Remittance profile matched. Confirm the transfer amount in rupees and verification OTP."
                ),
                "repair_w": f"Release {fmt_w_amt}, one moment please adjust to {fmt_f_amt}, and the OTP is {wrong_otp}, no make it {final_otp}.",
                "repair_s": f"Release {wrong_amt_spoken} rupees, one moment please adjust to {amt_spoken} rupees, and the OTP is {spelled_w_otp}, no make it {spelled_f_otp}.",
                "norepair_w": f"The remittance amount is {fmt_f_amt} and my security OTP is {final_otp}.",
                "norepair_s": f"The remittance amount is {amt_spoken} rupees and my security OTP is {spelled_f_otp}.",
                "ask_email": (
                    "Which email address should get the remittance advice, and confirm your corporate PAN."
                    if is_train
                    else "Verify your registered email address and ten character PAN for the remittance receipt."
                ),
                "caller_t4_w": f"Send the remittance advice to {email} and our PAN is {pan}.",
                "caller_t4_s": f"Send the remittance advice to {spelled_email} and our PAN is {spelled_pan}.",
                "close_agent": (
                    "Your escrow remittance release is authorized and the advice has been emailed."
                    if is_train
                    else "The treasury remittance is queued and confirmation advice is on the way."
                ),
                "caller_t5": (
                    "Thanks, please send the remittance reference by both SMS and email."
                    if is_train
                    else "Thank you, please notify us as soon as settlement completes."
                ),
            },
        }
        chosen = en_flows[flow_id]

    return {
        "open_agent": chosen["open_agent"],
        "ask_id": chosen["ask_id"],
        "ask_amt": chosen["ask_amt"],
        "ask_email": chosen["ask_email"],
        "close_agent": chosen["close_agent"],
        "caller_t1_written": chosen["caller_t1"],
        "caller_t2_written": chosen["caller_t2_w"],
        "caller_t2_spoken": chosen["caller_t2_s"],
        "caller_t3_written": chosen["repair_w"] if include_repair else chosen["norepair_w"],
        "caller_t3_spoken": chosen["repair_s"] if include_repair else chosen["norepair_s"],
        "caller_t4_written": chosen["caller_t4_w"],
        "caller_t4_spoken": chosen["caller_t4_s"],
        "caller_t5_written": chosen["caller_t5"],
    }


def generate_dialogue_script(
    *,
    domain: str = "banking_ivr",
    split: str = "train",
    seed: int = 0,
    language: str | None = None,
    n_turns: int = 6,
    target_speaker: str = "caller",
    include_barge_in: bool = True,
    include_repair: bool = True,
    include_crosstalk: bool = False,
    hard_content_category: str | Sequence[str] | None = None,
    brief: str | None = None,
) -> DialogueScript:
    """Generate a realistic 4–10 turn Indian banking/GST/KYC/Hinglish support dialogue script.

    Targets 20–45 s duration for multi-turn dialogues across 7 distinct Indian banking/GST/NEFT/
    RTGS/Challan/KYC/Remittance flows, with realistic 150–550 ms turn gaps, 10–20% negative-gap
    barge-in overlaps when enabled, distinct caller/agent languages (caller = Hinglish/Hindi voice;
    agent = Indian English voice), spelled GSTIN/PAN/IFSC/email, continuous randomized lakh/crore
    amounts, mid-sentence self-repairs (with ONLY final post-repair values in ``entities``), and
    optional conflicting-number crosstalk.
    """
    eff_turns = max(4, min(10, int(n_turns)))
    rng = random.Random(int(seed))
    split_tag = "test" if split == "test" else "train"
    eff_language = resolve_speech_language(domain, language, language_explicit=bool(language))
    use_hinglish = eff_language.lower().startswith(("hi", "hinglish"))
    caller_lang = "hinglish" if use_hinglish else eff_language
    agent_lang = "en-IN" if use_hinglish else eff_language
    cats = _normalize_hard_categories(hard_content_category, seed=int(seed))
    flow_id = _select_dialogue_flow(brief, domain=domain, seed=int(seed))

    if "crosstalk_trap" in cats or (
        isinstance(hard_content_category, str) and is_crosstalk_alias(hard_content_category)
    ):
        include_crosstalk = True
    if "self_repair" in cats:
        include_repair = True

    gstin = generate_valid_gstin(rng)
    pan = gstin[2:12]
    ifsc = generate_valid_ifsc(rng)
    wrong_otp = f"{rng.randint(100000, 999999)}" if "spoken_otp" in cats else f"{rng.randint(1000, 9999)}"
    if len(wrong_otp) == 6:
        final_otp = f"{(int(wrong_otp) + rng.randint(113, 887)) % 900000 + 100000}"
    else:
        final_otp = f"{(int(wrong_otp) + rng.randint(13, 87)) % 9000 + 1000}"

    wrong_amt, final_amt = _sample_dialogue_amounts(
        rng,
        lakh_crore_heavy=("lakh_crore_amount" in cats or flow_id == "loan_disbursal_drawdown"),
    )
    handle_pool = _TRAIN_EMAIL_HANDLES if split_tag == "train" else _TEST_EMAIL_HANDLES
    domain_pool = _TRAIN_EMAIL_DOMAINS if split_tag == "train" else _TEST_EMAIL_DOMAINS
    email = f"{rng.choice(handle_pool)}@{rng.choice(domain_pool)}"

    amt_spoken = (
        number_to_hindi_words(final_amt)
        if use_hinglish
        else number_to_indian_english_words(final_amt)
    )
    wrong_amt_spoken = (
        number_to_hindi_words(wrong_amt)
        if use_hinglish
        else number_to_indian_english_words(wrong_amt)
    )

    lines = _build_flow_dialogue_lines(
        flow_id=flow_id,
        use_hinglish=use_hinglish,
        split_tag=split_tag,
        gstin=gstin,
        ifsc=ifsc,
        pan=pan,
        email=email,
        wrong_amt=wrong_amt,
        final_amt=final_amt,
        wrong_amt_spoken=wrong_amt_spoken,
        amt_spoken=amt_spoken,
        wrong_otp=wrong_otp,
        final_otp=final_otp,
        include_repair=include_repair,
    )
    open_agent = lines["open_agent"]
    ask_id = lines["ask_id"]
    ask_amt = lines["ask_amt"]
    ask_email = lines["ask_email"]
    close_agent = lines["close_agent"]
    caller_t1_written = lines["caller_t1_written"]
    caller_t2_written = lines["caller_t2_written"]
    caller_t2_spoken = lines["caller_t2_spoken"]
    caller_t3_written = lines["caller_t3_written"]
    caller_t3_spoken = lines["caller_t3_spoken"]
    caller_t4_written = lines["caller_t4_written"]
    caller_t4_spoken = lines["caller_t4_spoken"]
    caller_t5_written = lines["caller_t5_written"]

    # Realistic 150–550 ms inter-turn gaps + negative barge-in overlaps when requested
    full_turns: list[DialogueTurn] = [
        DialogueTurn(speaker="agent", voice="", text=open_agent, written_text=open_agent, gap_ms=0.0, lang=agent_lang),
        DialogueTurn(speaker="caller", voice="", text=caller_t1_written, written_text=caller_t1_written, gap_ms=_sample_turn_gap_ms(rng), lang=caller_lang),
        DialogueTurn(speaker="agent", voice="", text=ask_id, written_text=ask_id, gap_ms=_sample_turn_gap_ms(rng), lang=agent_lang),
        DialogueTurn(speaker="caller", voice="", text=caller_t2_spoken, written_text=caller_t2_written, gap_ms=_sample_turn_gap_ms(rng, barge_in=include_barge_in), lang=caller_lang),
        DialogueTurn(speaker="agent", voice="", text=ask_amt, written_text=ask_amt, gap_ms=_sample_turn_gap_ms(rng), lang=agent_lang),
        DialogueTurn(speaker="caller", voice="", text=caller_t3_spoken, written_text=caller_t3_written, gap_ms=_sample_turn_gap_ms(rng, barge_in=include_barge_in), lang=caller_lang),
        DialogueTurn(speaker="agent", voice="", text=ask_email, written_text=ask_email, gap_ms=_sample_turn_gap_ms(rng), lang=agent_lang),
        DialogueTurn(speaker="caller", voice="", text=caller_t4_spoken, written_text=caller_t4_written, gap_ms=_sample_turn_gap_ms(rng), lang=caller_lang),
        DialogueTurn(speaker="agent", voice="", text=close_agent, written_text=close_agent, gap_ms=_sample_turn_gap_ms(rng), lang=agent_lang),
        DialogueTurn(speaker="caller", voice="", text=caller_t5_written, written_text=caller_t5_written, gap_ms=_sample_turn_gap_ms(rng, barge_in=include_barge_in), lang=caller_lang),
    ]

    # When n_turns < 10, ensure core entity turns (GSTIN/IFSC + amount/OTP, and PAN/email if requested
    # via hard_content_category OR brief cues) stay included so speech.claimed_entities never drops PAN/email!
    if (
        "spelled_pan" in cats
        or "spoken_email" in cats
        or (
            brief
            and re.search(
                r"\b(?:pan|permanent\s+account\s+number|email|e-mail)\b",
                brief,
                re.IGNORECASE,
            )
        )
    ):
        eff_turns = max(eff_turns, 8)
    if eff_turns == 4:
        selected_turns = [full_turns[2], full_turns[3], full_turns[4], full_turns[5]]
    elif eff_turns == 5:
        selected_turns = [full_turns[0], full_turns[2], full_turns[3], full_turns[4], full_turns[5]]
    else:
        selected_turns = full_turns[:eff_turns]

    # First turn always starts at gap_ms=0
    first = selected_turns[0]
    selected_turns[0] = DialogueTurn(
        speaker=first.speaker,
        voice=first.voice,
        text=first.text,
        written_text=first.written_text,
        gap_ms=0.0,
        lang=first.lang,
    )

    entities: dict[str, Any] = {
        "gstin": gstin,
        "ifsc": ifsc,
        "amount": str(final_amt),
        "otp": final_otp,
    }
    if eff_turns >= 8:
        entities["email"] = email
        entities["pan"] = pan

    # Target speaker transcript combines all turns spoken by target_speaker
    target_turns = [t for t in selected_turns if t.speaker == target_speaker]
    written_joined = " ".join((t.written_text or t.text).strip() for t in target_turns if (t.written_text or t.text).strip())
    spoken_joined = " ".join(
        normalize_utterance(t.text, lang=t.lang or eff_language).spoken_form
        for t in target_turns
        if t.text.strip()
    )
    romanized_joined = romanize_devanagari(spoken_joined)

    crosstalk_text = ""
    crosstalk_snr_db: float | None = None
    if include_crosstalk:
        crosstalk_text, crosstalk_snr_db = build_conflicting_crosstalk(
            entities=entities,
            seed=int(seed),
            language=eff_language,
        )

    return DialogueScript(
        domain=domain,
        split=split,
        language=eff_language,
        target_speaker=target_speaker,
        turns=tuple(selected_turns),
        written_form=written_joined,
        spoken_form=spoken_joined,
        romanized_form=romanized_joined,
        entities=entities,
        crosstalk_text=crosstalk_text,
        crosstalk_snr_db=crosstalk_snr_db,
        flow_id=flow_id,
    )


_TELEPHONY_CHANNELS: frozenset[str] = frozenset(
    {
        "telephony",
        "telephony_8k",
        "call_center",
        "pstn",
        "clean_telephony",
        "voip_jitter",
        "voip",
        "agent_telephony",
    }
)

_SOUNDSCAPE_LAYER_MAP: dict[str, str] = {
    "street_traffic": "street_traffic",
    "traffic": "street_traffic",
    "noisy_street": "street_traffic",
    "cafe_babble": "cafe_babble",
    "call_center": "cafe_babble",
    "babble": "cafe_babble",
    "office_hum": "office_hum",
    "office": "office_hum",
    "mains_hum": "office_hum",
    "car_interior": "car_interior",
    "car_cabin": "car_interior",
    "car": "car_interior",
    "clean_telephony": "office_hum",
    "voip_jitter": "office_hum",
    "voip": "office_hum",
}


def _apply_voip_jitter_8k(
    pcm_8k: np.ndarray,
    *,
    seed: int,
    jitter_prob: float = 0.045,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Simulate deterministic VoIP jitter-buffer micro-retiming on 20 ms 8 kHz frames.

    Randomly stretches or trims a small fraction of 20 ms frames by 5–10 ms using smooth
    2 ms Hann crossfades (zero clicks/clipping), preserving total sample length.
    """
    arr = np.asarray(pcm_8k, dtype=np.float32).reshape(-1)
    n = arr.size
    frame_len = 160  # 20 ms @ 8 kHz
    xfade = 16  # 2 ms crossfade
    if n < frame_len * 4:
        return arr, {"jitter_applied": True, "jitter_events": 0, "jitter_ms_p95": 0.0}

    rng = np.random.default_rng(int(seed) ^ 0x7019)
    fade_out = np.linspace(1.0, 0.0, xfade, dtype=np.float32)
    fade_in = 1.0 - fade_out

    chunks: list[np.ndarray] = []
    jitter_deltas_ms: list[float] = []
    pos = 0
    while pos < n:
        end = min(n, pos + frame_len)
        frame = arr[pos:end]
        pos = end
        if frame.size == frame_len and rng.random() < float(jitter_prob):
            delta = int(rng.integers(40, 81))  # 5–10 ms @ 8 kHz
            if rng.random() < 0.5:
                # Buffer underrun micro-stretch: smoothly repeat tail segment
                tail = frame[-delta:].copy()
                if tail.size >= xfade:
                    tail[:xfade] = tail[:xfade] * fade_in + frame[-xfade:] * fade_out
                chunks.append(np.concatenate((frame, tail)))
            else:
                # Buffer overrun micro-trim: drop `delta` samples from middle with crossfade
                keep_left = max(xfade, (frame_len - delta) // 2)
                keep_right = max(xfade, frame_len - delta - keep_left)
                left = frame[:keep_left].copy()
                right = frame[-keep_right:].copy()
                blend = left[-xfade:] * fade_out + right[:xfade] * fade_in
                chunks.append(np.concatenate((left[:-xfade], blend, right[xfade:])))
            jitter_deltas_ms.append(1000.0 * float(delta) / 8000.0)
        else:
            chunks.append(frame)

    out = np.concatenate(chunks) if chunks else arr
    if out.size < n:
        out = np.pad(out, (0, n - out.size))
    elif out.size > n:
        out = out[:n]
    p95 = float(np.percentile(jitter_deltas_ms, 95)) if jitter_deltas_ms else 0.0
    return out.astype(np.float32, copy=False), {
        "jitter_applied": True,
        "jitter_events": len(jitter_deltas_ms),
        "jitter_ms_p95": round(p95, 2),
    }


def _apply_speaker_channel_clean(
    pcm: np.ndarray,
    *,
    sample_rate: int,
    channel: str,
    rir_preset: str | None,
    rir_wet_mix: float = 1.0,
    use_agc: bool,
    seed: int,
    pre_codec_mutations: Sequence[str | Mapping[str, Any]] = (),
    background_clips: Sequence[np.ndarray] = (),
    loss_avg: float = 0.015,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Apply speaker-specific physical channel (speech + pre-codec env mutations -> G.711 codec)."""
    out = np.asarray(pcm, dtype=np.float32).reshape(-1)
    chan_key = str(channel or "telephony").strip().lower()
    telemetry: dict[str, Any] = {
        "channel": chan_key,
        "rir_preset": rir_preset,
        "rir_wet_mix": round(float(rir_wet_mix), 3) if rir_preset else 0.0,
        "agc": bool(use_agc),
        "pre_codec_mutations": [],
        "realised_loss_rate": 0.0,
        "jitter_applied": False,
        "jitter_events": 0,
    }
    if out.size == 0:
        return out, telemetry
    cur_sr = int(sample_rate)

    if chan_key in _TELEPHONY_CHANNELS:
        if rir_preset:
            out = _perturb.apply_room_rir(
                out,
                preset=rir_preset,
                sample_rate=cur_sr,
                wet_mix=float(rir_wet_mix),
                seed=seed + 11,
            )
        if pre_codec_mutations:
            out, cur_sr, pre_recs = apply_acoustic_mutations(
                out,
                sample_rate=cur_sr,
                mutations=pre_codec_mutations,
                seed=seed + 17,
                background_clips=background_clips,
            )
            for rec in pre_recs:
                rec["stage_position"] = "pre_codec"
            telemetry["pre_codec_mutations"] = pre_recs
        out = _codec.butterworth_bandpass(out, sample_rate=cur_sr, low_hz=300.0, high_hz=3400.0, order=4)
        if use_agc:
            out = _codec.apply_agc(out, sample_rate=cur_sr, attack_ms=5.0, release_ms=300.0)
        # 8 kHz G.711 μ-law roundtrip + optional VoIP jitter + quiet-line-capped (<= 3%) Gilbert-Elliott PLC
        pcm_8k = _codec.resample_pcm(out, cur_sr, 8000) if cur_sr != 8000 else out
        pcm_8k = _codec.g711_ulaw_roundtrip(pcm_8k)
        if chan_key in ("voip_jitter", "voip"):
            pcm_8k, jitter_tel = _apply_voip_jitter_8k(pcm_8k, seed=seed + 43)
            telemetry.update(jitter_tel)
        eff_loss = 0.0 if chan_key == "clean_telephony" else max(0.0, float(loss_avg))
        loss_rec: dict[str, Any] | None = None
        if eff_loss > 0.0:
            def _realized_loss(rec: Mapping[str, Any] | None, default: float = 0.0) -> float:
                if not isinstance(rec, Mapping):
                    return default
                val = rec.get("loss_realized")
                if val is None:
                    val = rec.get("loss_rate")
                return float(val) if val is not None else default

            quiet_cap = 0.03 if eff_loss <= 0.03 else 1.0
            best_pcm = pcm_8k
            for retry_idx in range(8):
                cand_pcm, cand_rec = _codec.gilbert_elliott_loss(
                    pcm_8k,
                    loss_avg=eff_loss,
                    burst_ms=80.0,
                    sample_rate=8000,
                    seed=seed + 29 + retry_idx * 131,
                    plc=True,
                )
                cand_rate = _realized_loss(cand_rec, 0.0)
                if loss_rec is None or cand_rate < _realized_loss(loss_rec, 1.0):
                    best_pcm = cand_pcm
                    loss_rec = cand_rec
                if cand_rate <= quiet_cap:
                    break
            if (
                loss_rec is not None
                and quiet_cap < 1.0
                and _realized_loss(loss_rec, 0.0) > quiet_cap
            ):
                cand_pcm, cand_rec = _codec.gilbert_elliott_loss(
                    pcm_8k,
                    loss_avg=min(eff_loss, 0.008),
                    burst_ms=40.0,
                    sample_rate=8000,
                    seed=seed + 1999,
                    plc=True,
                )
                if _realized_loss(cand_rec, 1.0) <= _realized_loss(loss_rec, 1.0):
                    best_pcm, loss_rec = cand_pcm, cand_rec
            pcm_8k = best_pcm
            if loss_rec is not None:
                telemetry["realised_loss_rate"] = round(_realized_loss(loss_rec, 0.0), 6)
        out = _codec.resample_pcm(pcm_8k, 8000, cur_sr) if cur_sr != 8000 else pcm_8k
        # Align exact length after resample roundtrip
        if out.size < pcm.size:
            out = np.pad(out, (0, pcm.size - out.size))
        elif out.size > pcm.size:
            out = out[: pcm.size]
        telemetry["codec"] = "g711_ulaw"
        return out.astype(np.float32, copy=False), telemetry

    # Clean headset / studio channel: gentle close-mic normalization + optional subtle cabin/studio RIR
    if rir_preset:
        out = _perturb.apply_room_rir(out, preset=rir_preset, sample_rate=cur_sr, wet_mix=0.25, seed=seed + 13)
    return (
        _perturb.normalize_loudness(out, target_dbfs=-20.0, peak_limit=0.95, sample_rate=cur_sr, seed=seed),
        telemetry,
    )


def _synth_turn_audio(
    backend: TtsBackend,
    cache: TtsDiskCache | None,
    *,
    text: str,
    voice: str,
    lang: str,
    seed: int,
) -> tuple[np.ndarray, int]:
    if cache is not None:
        pcm, sr, _hit = cache.get_or_synthesize(backend, text, voice, lang=lang, seed=seed)
        return np.asarray(pcm, dtype=np.float32).reshape(-1), int(sr)
    pcm, sr = backend.synthesize(text, voice, lang=lang, seed=seed)
    return np.asarray(pcm, dtype=np.float32).reshape(-1), int(sr)


def synthesize_dialogue(
    turns: Sequence[DialogueTurn],
    tts_backend: TtsBackend,
    *,
    target_speaker: str = "caller",
    speaker_channels: Mapping[str, str] | None = None,
    speaker_rir_presets: Mapping[str, str | None] | None = None,
    agc_speakers: Sequence[str] = ("caller",),
    target_sr: int = 16000,
    expected_snr_db: float | None = 12.0,
    soundscape: str = "cafe_babble",
    crosstalk_text: str = "",
    crosstalk_snr_db: float | None = None,
    background_clips: Sequence[np.ndarray] = (),
    pre_codec_mutations: Sequence[str | Mapping[str, Any]] = (),
    seed: int = 0,
    split: str = "train",
    lang: str = "en-IN",
    cache: TtsDiskCache | None = None,
    entities: Mapping[str, Any] | None = None,
    target_lufs: float = -20.0,
    allow_low_snr: bool = False,
) -> DialogueResult:
    """Synthesize a multi-speaker dialogue with exact barge-in overlap & per-speaker channels.

    Pipeline:
    1. Synthesize each turn independently with strictly distinct per-speaker (script-gated) voices,
       trimming excessive leading/trailing TTS padding so silence ratio stays <= 0.35.
    2. Place turns onto per-speaker dry timelines using exact sample-accurate ``gap_ms``
       (negative ``gap_ms`` produces exact barge-in overlap).
    3. Apply independent per-speaker channel chains (caller -> RIR + pre-codec env mutations ->
       telephony G.711 + bandpass + AGC + quiet-line PLC; agent -> clean headset) BEFORE mixing.
    4. Synthesize additive noise/soundscape (+ optional conflicting-number crosstalk) and calibrate
       it against the voiced frames of ``clean_target_stem`` so exact pre-mix voiced-stem SNR
       matches ``expected_snr_db`` within ±0.1 dB (with a >= 10 dB target-speaker floor).
    5. Mix after per-channel processing and apply a single uniform LUFS gain across mixed and
       stems so both integrated LUFS and exact stem SNR are preserved.
    """
    if not turns:
        raise ValueError("synthesize_dialogue requires at least one DialogueTurn")
    sr = int(target_sr)
    if sr <= 0:
        raise ValueError("target_sr must be positive")

    eff_expected_snr_db = (
        (float(expected_snr_db) if allow_low_snr else max(10.0, float(expected_snr_db)))
        if expected_snr_db is not None
        else None
    )

    channels = dict(speaker_channels or {"caller": "telephony", "agent": "telephony"})
    rir_map = dict(
        speaker_rir_presets
        if speaker_rir_presets is not None
        else {"caller": "call_center_hall", "agent": "call_center_hall"}
    )
    agc_set = {str(s) for s in agc_speakers}

    # Assign strictly distinct deterministic voices per speaker when turn.voice is omitted.
    # For Hinglish/Hindi dialogues: caller gets Hindi/Hinglish voice; agent gets Indian English voice.
    speakers_ordered = list(dict.fromkeys(t.speaker for t in turns))
    speaker_voice_cache: dict[str, str] = {}
    speaker_lang_cache: dict[str, str] = {}
    used_voices: set[str] = set()
    is_hinglish_dlg = str(lang or "").strip().lower().startswith(("hi", "hinglish"))

    for idx, spk in enumerate(speakers_ordered):
        explicit_voice = next((t.voice.strip() for t in turns if t.speaker == spk and t.voice and t.voice.strip()), "")
        sample_text = next((t.text for t in turns if t.speaker == spk and t.text.strip()), "hello")
        turn_lang_raw = next((t.lang for t in turns if t.speaker == spk and t.lang), "")
        if turn_lang_raw:
            sample_lang = turn_lang_raw
        elif is_hinglish_dlg:
            sample_lang = "hinglish" if spk == target_speaker else "en-IN"
        else:
            sample_lang = lang

        if explicit_voice:
            v_id = explicit_voice
            eff_l = (
                "hi"
                if getattr(tts_backend, "name", "") == "cartesia"
                and sample_lang.lower().startswith(("hi", "hinglish"))
                else resolve_script_gated_lang(sample_text, sample_lang)
            )
        else:
            v_id, eff_l = select_script_gated_voice(
                tts_backend,
                sample_text,
                lang=sample_lang,
                split=split,
                seed=int(seed) + 101 * (idx + 1),
                exclude_voices=used_voices,
            )
        used_voices.add(v_id)
        speaker_voice_cache[spk] = v_id
        speaker_lang_cache[spk] = eff_l

    # Step 1: Synthesize every turn independently, trim excess TTS padding, and resample to target_sr
    turn_pcms: list[np.ndarray] = []
    turn_voices: list[str] = []
    turn_eff_langs: list[str] = []
    for idx, turn in enumerate(turns):
        turn_lang = turn.lang or speaker_lang_cache.get(turn.speaker) or lang
        if getattr(tts_backend, "name", "") == "cartesia" and turn_lang.lower().startswith(("hi", "hinglish")):
            eff_lang = "hi"
        else:
            eff_lang = resolve_script_gated_lang(turn.text, turn_lang)
        voice = turn.voice.strip() if turn.voice and turn.voice.strip() else speaker_voice_cache[turn.speaker]
        raw_pcm, raw_sr = _synth_turn_audio(
            tts_backend,
            cache,
            text=turn.text,
            voice=voice,
            lang=eff_lang,
            seed=int(seed) + 31 * (idx + 1),
        )
        if raw_sr != sr and raw_pcm.size > 0:
            raw_pcm = _codec.resample_pcm(raw_pcm, raw_sr, sr)
        raw_pcm = trim_leading_trailing_silence(raw_pcm, sr, margin_ms=35.0, max_silence_ratio=0.30)
        raw_pcm = _perturb.normalize_loudness(raw_pcm, target_dbfs=-20.0, peak_limit=0.90, sample_rate=sr, seed=seed)
        turn_pcms.append(raw_pcm.astype(np.float32, copy=False))
        turn_voices.append(voice)
        turn_eff_langs.append(eff_lang)

    # Step 2: Lay turns on exact sample timeline (negative gap_ms == exact barge-in overlap)
    timeline_entries: list[dict[str, Any]] = []
    cursor_end = 0
    total_samples = 0
    for idx, (turn, pcm) in enumerate(zip(turns, turn_pcms, strict=True)):
        n_samp = int(pcm.size)
        if idx == 0:
            start_sample = 0
            overlap_samples = 0
        else:
            gap_samples = int(round(float(turn.gap_ms) * float(sr) / 1000.0))
            start_sample = max(0, cursor_end + gap_samples)
            overlap_samples = max(0, min(cursor_end - start_sample, n_samp))
        end_sample = start_sample + n_samp
        cursor_end = max(cursor_end, end_sample)
        total_samples = max(total_samples, end_sample)
        timeline_entries.append(
            {
                "turn_index": idx,
                "speaker": turn.speaker,
                "voice": turn_voices[idx],
                "lang": turn_eff_langs[idx],
                "text": turn.text,
                "written_text": turn.written_text or turn.text,
                "gap_ms": float(turn.gap_ms),
                "start_sample": start_sample,
                "end_sample": end_sample,
                "start_ms": round(1000.0 * start_sample / float(sr), 3),
                "end_ms": round(1000.0 * end_sample / float(sr), 3),
                "duration_ms": round(1000.0 * n_samp / float(sr), 3),
                "overlap_ms_with_prev": round(1000.0 * overlap_samples / float(sr), 3),
            }
        )

    # Place each turn onto its own speaker dry buffer
    dry_by_speaker: dict[str, np.ndarray] = {
        spk: np.zeros(total_samples, dtype=np.float64) for spk in speakers_ordered
    }
    for entry, pcm in zip(timeline_entries, turn_pcms, strict=True):
        s0 = int(entry["start_sample"])
        s1 = int(entry["end_sample"])
        dry_by_speaker[entry["speaker"]][s0:s1] += pcm.astype(np.float64)

    # Step 3: Apply independent per-speaker channel chains BEFORE mixing
    processed_by_speaker: dict[str, np.ndarray] = {}
    channel_telemetry: dict[str, dict[str, Any]] = {}
    effective_channels: dict[str, str] = {}
    pre_codec_applied: list[dict[str, Any]] = []
    for idx, spk in enumerate(speakers_ordered):
        chan = str(channels.get(spk, "telephony")).strip().lower()
        effective_channels[spk] = chan
        if spk in rir_map:
            rir_preset = rir_map[spk]
        elif chan in _TELEPHONY_CHANNELS and chan != "clean_telephony":
            rir_preset = "call_center_hall"
        else:
            rir_preset = None
        spk_rir_wet = 1.0 if spk == target_speaker else 0.30
        spk_pre_muts = pre_codec_mutations if spk == target_speaker else ()
        if chan == "clean_telephony":
            spk_loss_avg = 0.0
        elif chan in ("voip_jitter", "voip"):
            spk_loss_avg = 0.020 if spk == target_speaker else 0.008
        elif spk == target_speaker:
            spk_loss_avg = 0.015
        else:
            spk_loss_avg = 0.005
        proc, chan_tel = _apply_speaker_channel_clean(
            dry_by_speaker[spk].astype(np.float32),
            sample_rate=sr,
            channel=chan,
            rir_preset=rir_preset,
            rir_wet_mix=spk_rir_wet,
            use_agc=(spk in agc_set),
            seed=int(seed) + 503 * (idx + 1),
            pre_codec_mutations=spk_pre_muts,
            background_clips=background_clips,
            loss_avg=spk_loss_avg,
        )
        processed_by_speaker[spk] = proc
        channel_telemetry[spk] = chan_tel
        pre_codec_applied.extend(chan_tel.get("pre_codec_mutations") or ())

    # Speech stems (clean target speaker stem + full multi-speaker speech stem)
    if target_speaker in processed_by_speaker:
        clean_target_stem = processed_by_speaker[target_speaker].copy()
    else:
        clean_target_stem = processed_by_speaker[speakers_ordered[0]].copy()

    all_speech_f64 = np.zeros(total_samples, dtype=np.float64)
    for stem in processed_by_speaker.values():
        all_speech_f64 += stem.astype(np.float64)
    all_speech_stem = all_speech_f64.astype(np.float32)

    # Step 4: Build additive noise stem: route environmental soundscape through the telephony
    # 300-3400 Hz bandpass + 8 kHz G.711 codec when target_speaker is on telephony (matching
    # acoustic.py & crosstalk_stem), calibrate it FIRST, then add crosstalk at its own SNR
    # without rescaling the combined stem afterwards (so crosstalk SNR stays exact).
    target_chan = effective_channels.get(target_speaker, "telephony")
    target_is_telephony = target_chan in _TELEPHONY_CHANNELS

    def _bandlimit_for_telephony(sig: np.ndarray, expected_len: int | None = None) -> np.ndarray:
        arr = np.asarray(sig, dtype=np.float32).reshape(-1)
        if arr.size == 0 or not target_is_telephony:
            return arr
        arr = _codec.butterworth_bandpass(arr, sample_rate=sr, low_hz=300.0, high_hz=3400.0, order=4)
        arr_8k = _codec.resample_pcm(arr, sr, 8000) if sr != 8000 else arr
        arr_8k = _codec.g711_ulaw_roundtrip(arr_8k)
        arr = _codec.resample_pcm(arr_8k, 8000, sr) if sr != 8000 else arr_8k
        if expected_len is not None:
            if arr.size < expected_len:
                arr = np.pad(arr, (0, expected_len - arr.size))
            elif arr.size > expected_len:
                arr = arr[:expected_len]
        return arr.astype(np.float32, copy=False)

    soundscape_clean = str(soundscape or "cafe_babble").strip().lower().replace("-", "_")
    soundscape_layer_kind = _SOUNDSCAPE_LAYER_MAP.get(soundscape_clean, soundscape_clean)
    soundscape_noise = np.zeros(total_samples, dtype=np.float64)
    if eff_expected_snr_db is not None:
        _, sc_noise = _perturb.apply_soundscape_layer(
            clean_target_stem,
            kind=soundscape_layer_kind,
            sample_rate=sr,
            snr_db=float(eff_expected_snr_db),
            background_clips=background_clips,
            seed=int(seed) + 919,
        )
        if float(np.max(np.abs(sc_noise))) > 1e-12:
            if target_is_telephony:
                sc_noise = _bandlimit_for_telephony(sc_noise, expected_len=total_samples)
            if float(np.max(np.abs(sc_noise))) > 1e-12:
                sc_noise = calibrate_noise_to_voiced_snr(
                    clean_target_stem,
                    sc_noise.astype(np.float32),
                    sr,
                    target_snr_db=float(eff_expected_snr_db),
                )
        soundscape_noise = sc_noise.astype(np.float64)

    crosstalk_stem = np.zeros(total_samples, dtype=np.float64)
    ct_target_snr: float | None = None
    ct_voice_used: str | None = None
    if crosstalk_text and crosstalk_text.strip():
        ct_voice, ct_lang = select_script_gated_voice(
            tts_backend,
            crosstalk_text,
            lang=lang,
            split=split,
            seed=int(seed) + 777,
            exclude_voices=used_voices,
        )
        ct_voice_used = ct_voice
        used_voices.add(ct_voice)
        ct_pcm, ct_sr = _synth_turn_audio(
            tts_backend,
            cache,
            text=crosstalk_text,
            voice=ct_voice,
            lang=ct_lang,
            seed=int(seed) + 777,
        )
        if ct_sr != sr and ct_pcm.size > 0:
            ct_pcm = _codec.resample_pcm(ct_pcm, ct_sr, sr)
        if ct_pcm.size > 0:
            # Pass crosstalk through telephony bandpass + G.711 when target speaker is on telephony
            if target_is_telephony:
                ct_pcm = _bandlimit_for_telephony(ct_pcm)
            if ct_pcm.size < total_samples:
                ct_full = np.tile(ct_pcm, int(math.ceil(total_samples / float(ct_pcm.size))))[:total_samples]
            else:
                ct_full = ct_pcm[:total_samples]
            ct_target_snr = float(crosstalk_snr_db) if crosstalk_snr_db is not None else 10.0
            ct_scaled = calibrate_noise_to_voiced_snr(
                clean_target_stem,
                ct_full,
                sr,
                target_snr_db=ct_target_snr,
            )
            crosstalk_stem = ct_scaled.astype(np.float64)

    noise_stem = (soundscape_noise + crosstalk_stem).astype(np.float32)

    # Step 5: Mix AFTER per-channel processing & apply uniform LUFS gain across mixed & stems
    mixed_f64 = all_speech_f64 + noise_stem.astype(np.float64)
    cur_lufs = measure_integrated_lufs(mixed_f64, sr)
    uniform_gain = 1.0
    if cur_lufs > -100.0:
        uniform_gain = 10.0 ** ((float(target_lufs) - cur_lufs) / 20.0)
    peak_after = float(np.max(np.abs(mixed_f64 * uniform_gain))) if total_samples > 0 else 0.0
    if peak_after > 0.94:
        uniform_gain *= 0.94 / peak_after

    mixed_pcm = np.clip(mixed_f64 * uniform_gain, -0.95, 0.95).astype(np.float32, copy=False)
    clean_target_stem = (clean_target_stem.astype(np.float64) * uniform_gain).astype(np.float32)
    all_speech_stem = (all_speech_f64 * uniform_gain).astype(np.float32)
    noise_stem = (noise_stem.astype(np.float64) * uniform_gain).astype(np.float32)
    soundscape_scaled = (soundscape_noise * uniform_gain).astype(np.float32)
    crosstalk_scaled = (crosstalk_stem * uniform_gain).astype(np.float32)
    scaled_speaker_stems = {
        spk: (stem.astype(np.float64) * uniform_gain).astype(np.float32)
        for spk, stem in processed_by_speaker.items()
    }

    measured_snr = measure_voiced_snr_db(clean_target_stem, noise_stem, sr)
    measured_soundscape_snr = (
        measure_voiced_snr_db(clean_target_stem, soundscape_scaled, sr)
        if float(np.max(np.abs(soundscape_scaled))) > 1e-12
        else None
    )
    measured_crosstalk_snr = (
        measure_voiced_snr_db(clean_target_stem, crosstalk_scaled, sr)
        if float(np.max(np.abs(crosstalk_scaled))) > 1e-12
        else None
    )
    final_lufs = measure_integrated_lufs(mixed_pcm, sr)
    overlap_ratio = compute_overlap_ratio(list(scaled_speaker_stems.values()), sr)
    silence_ratio = compute_silence_ratio(mixed_pcm, sr)
    wav_bytes = encode_pcm16_wav(mixed_pcm, sr)
    duration_s = float(mixed_pcm.size) / float(sr)

    target_turns = [t for t in turns if t.speaker == target_speaker]
    if not target_turns:
        target_turns = list(turns)
    written_form = " ".join((t.written_text or t.text).strip() for t in target_turns if (t.written_text or t.text).strip())
    spoken_form = " ".join(
        normalize_utterance(t.text, lang=t.lang or lang).spoken_form
        for t in target_turns
        if t.text.strip()
    )
    romanized_form = romanize_devanagari(spoken_form)

    target_voice_id = speaker_voice_cache.get(target_speaker) or (turn_voices[0] if turn_voices else "")
    target_eff_lang = speaker_lang_cache.get(target_speaker) or (turn_eff_langs[0] if turn_eff_langs else lang)
    synth_meta = tts_backend.synthesis_metadata(target_voice_id, target_eff_lang)

    turn_references = [
        {
            "turn_index": idx,
            "speaker": t.speaker,
            "written_text": t.written_text or t.text,
            "spoken_text": normalize_utterance(t.text, lang=t.lang or lang).spoken_form,
        }
        for idx, t in enumerate(turns)
    ]

    gt: dict[str, Any] = {
        "target_speaker": target_speaker,
        "written_form": written_form,
        "spoken_form": spoken_form,
        "romanized_form": romanized_form,
        "reference": spoken_form,
        "entities": dict(entities or {}),
        "spoken_entities": dict(entities or {}),
        "turns": [dict(e) for e in timeline_entries],
        "turn_references": turn_references,
    }
    realised_loss_rate = max(
        (float(t.get("realised_loss_rate", 0.0)) for t in channel_telemetry.values()),
        default=0.0,
    )
    all_used_voice_ids = list(
        dict.fromkeys([*turn_voices, *([ct_voice_used] if ct_voice_used else [])])
    )
    distinct_voice_ids = set(speaker_voice_cache.values())
    if ct_voice_used:
        distinct_voice_ids.add(ct_voice_used)
    any_telephony_codec = any(t.get("codec") == "g711_ulaw" for t in channel_telemetry.values())
    all_telephony_codec = bool(channel_telemetry) and all(
        t.get("codec") == "g711_ulaw" for t in channel_telemetry.values()
    )
    voip_jitter_applied = any(bool(t.get("jitter_applied")) for t in channel_telemetry.values())
    meta: dict[str, Any] = {
        "speaker_channels": effective_channels,
        "speaker_rir_presets": rir_map,
        "speaker_voices": dict(speaker_voice_cache),
        "speaker_languages": dict(speaker_lang_cache),
        "speaker_count": len(speakers_ordered),
        "distinct_voice_count": len(distinct_voice_ids),
        "crosstalk_voice_id": ct_voice_used,
        "codec": "g711_ulaw" if any_telephony_codec else None,
        "all_speakers_telephony": all_telephony_codec,
        "voip_jitter_applied": voip_jitter_applied,
        "tts_backend": tts_backend.name,
        "tts_voice_id": target_voice_id,
        "tts_voice_ids": all_used_voice_ids,
        "tts_model_id": synth_meta.get("model_id", ""),
        "tts_language": synth_meta.get("language", target_eff_lang),
        "agc_speakers": sorted(agc_set),
        "soundscape": soundscape_clean,
        "soundscape_telephony_bandlimited": bool(target_is_telephony and eff_expected_snr_db is not None),
        "expected_snr_db": eff_expected_snr_db,
        "measured_voiced_snr_db": round(measured_snr, 3),
        "soundscape_snr_db": (
            round(measured_soundscape_snr, 3) if measured_soundscape_snr is not None else None
        ),
        "expected_crosstalk_snr_db": ct_target_snr,
        "crosstalk_snr_db": (
            round(measured_crosstalk_snr, 3) if measured_crosstalk_snr is not None else None
        ),
        "integrated_lufs": round(final_lufs, 3),
        "overlap_ratio": round(overlap_ratio, 4),
        "silence_ratio": round(silence_ratio, 4),
        "realised_loss_rate": round(realised_loss_rate, 6),
        "num_turns": len(turns),
        "duration_s": round(duration_s, 4),
        "has_crosstalk": bool(crosstalk_text and crosstalk_text.strip()),
        "channel_telemetry": channel_telemetry,
        "pre_codec_mutations": pre_codec_applied,
    }

    return DialogueResult(
        mixed_pcm=mixed_pcm,
        clean_target_stem=clean_target_stem,
        all_speech_stem=all_speech_stem,
        noise_stem=noise_stem,
        speaker_stems=scaled_speaker_stems,
        sample_rate=sr,
        wav_bytes=wav_bytes,
        duration_s=duration_s,
        turn_timeline=tuple(timeline_entries),
        overlap_ratio=overlap_ratio,
        measured_voiced_snr_db=measured_snr,
        integrated_lufs=final_lufs,
        ground_truth=gt,
        metadata=meta,
    )


__all__ = [
    "DIALOGUE_FLOW_IDS",
    "DialogueResult",
    "DialogueScript",
    "DialogueTurn",
    "build_conflicting_crosstalk",
    "generate_dialogue_script",
    "parse_dialogue_turns",
    "synthesize_dialogue",
]
