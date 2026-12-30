"""End-to-end synthetic speech & ASR corpus factory.

Generates seeded domain utterances, synthesizes audio through the resolved TTS backend
(with deterministic disk caching and OOV/acoustic rejection sampling), mixes license-clean
peer clips for babble profiles without crossing train/test splits, writes bounded-row-group
Parquet rows, and seals an ``asr_error_rate.v1`` ALK corpus bundle enforcing
``evaluation_only=True`` whenever cloud TTS is used without explicit training opt-in.
"""

from __future__ import annotations

import json
import math
import random
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ...harness.corpora.manifest import RenderPolicy
from ...harness.corpora.verdict import error_unit_for
from ...live._perturb import (
    SYNTH_ACOUSTIC_PROFILES,
    pitch_shift,
    resolve_synth_acoustic_profile,
)
from ..materialize import (
    MaterializationResult,
    MutationOp,
    UtteranceMaterializationSpec,
    compute_materialization_digest,
)
from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
from ..rows import SynthRow, plan_doc_splits, write_synth_parquet
from ..seal import SealedSyntheticCorpus, seal_synthetic_corpus
from ..spec import SynthSpec
from .acoustic import (
    _PRE_CODEC_MUTATION_OPS,
    ProcessedAudio,
    apply_acoustic_mutations,
    compute_silence_ratio,
    process_speech_audio,
    render_policy_for_profile,
    run_audio_critic,
)
from .dialogue import (
    build_conflicting_crosstalk,
    generate_dialogue_script,
    parse_dialogue_turns,
    synthesize_dialogue,
)
from .scripts import (
    HARD_CONTENT_CATEGORIES,
    SpeechScript,
    from_scenario_spec,
    generate_hard_spoken_script,
    generate_speech_script,
    is_crosstalk_alias,
    resolve_hard_content_category,
    resolve_speech_language,
)
from .tts_base import (
    OutOfLexiconError,
    TtsBackend,
    TtsDiskCache,
    check_tts_provider_allowed,
    resolve_tts_backend,
)
from .tts_cloud import resolve_script_gated_lang, select_script_gated_voice

SPEECH_FACTORY_VERSION = "1.0.0"
DEFAULT_ASR_PROMPT = "Transcribe the spoken audio verbatim."

# Diverse telephony / acoustic dialogue presets honored from explicit spec, mutations,
# brief/prompt cues, or deterministic seeded rotation (never stamping identical car_cabin +
# 12 dB cafe_babble onto every call).
_DIALOGUE_ACOUSTIC_PRESETS: dict[str, dict[str, Any]] = {
    "office_hum": {
        "base_profile": "office",
        "soundscape": "office_hum",
        "caller_rir": "call_center_hall",
        "agent_rir": "call_center_hall",
        "caller_channel": "telephony",
        "agent_channel": "telephony",
        "snr_range": (14.5, 17.5),
    },
    "street_traffic": {
        "base_profile": "noisy_street",
        "soundscape": "street_traffic",
        "caller_rir": None,
        "agent_rir": "call_center_hall",
        "caller_channel": "telephony",
        "agent_channel": "telephony",
        "snr_range": (10.5, 13.5),
    },
    "car_cabin": {
        "base_profile": "telephony_8k",
        "soundscape": "car_cabin",
        "caller_rir": "car_cabin",
        "agent_rir": "call_center_hall",
        "caller_channel": "telephony",
        "agent_channel": "telephony",
        "snr_range": (11.0, 14.0),
    },
    "cafe_babble": {
        "base_profile": "call_center",
        "soundscape": "cafe_babble",
        "caller_rir": "call_center_hall",
        "agent_rir": "call_center_hall",
        "caller_channel": "telephony",
        "agent_channel": "telephony",
        "snr_range": (11.0, 13.5),
    },
    "clean_telephony": {
        "base_profile": "telephony_8k",
        "soundscape": "clean_telephony",
        "caller_rir": None,
        "agent_rir": None,
        "caller_channel": "clean_telephony",
        "agent_channel": "clean_telephony",
        "snr_range": (22.0, 26.0),
    },
    "voip_jitter": {
        "base_profile": "telephony_8k",
        "soundscape": "voip_jitter",
        "caller_rir": None,
        "agent_rir": "call_center_hall",
        "caller_channel": "voip_jitter",
        "agent_channel": "telephony",
        "snr_range": (15.0, 18.5),
    },
}

_DIALOGUE_ROTATION_PRESETS: tuple[str, ...] = (
    "office_hum",
    "street_traffic",
    "car_cabin",
    "cafe_babble",
    "clean_telephony",
    "voip_jitter",
)

_PRESET_NAME_ALIASES: dict[str, str] = {
    "office_hum": "office_hum",
    "office": "office_hum",
    "office_noise": "office_hum",
    "mains_hum": "office_hum",
    "street_traffic": "street_traffic",
    "street": "street_traffic",
    "traffic": "street_traffic",
    "noisy_street": "street_traffic",
    "street_noise": "street_traffic",
    "car_cabin": "car_cabin",
    "car_interior": "car_cabin",
    "car": "car_cabin",
    "cafe_babble": "cafe_babble",
    "call_center": "cafe_babble",
    "babble": "cafe_babble",
    "clean_telephony": "clean_telephony",
    "clean_pstn": "clean_telephony",
    "quiet_telephony": "clean_telephony",
    "voip_jitter": "voip_jitter",
    "voip": "voip_jitter",
    "voip_plc": "voip_jitter",
}

_SINGLE_PROFILE_EXTRAS: dict[str, tuple[str, dict[str, Any] | None]] = {
    "office_hum": ("office", None),
    "street_traffic": ("noisy_street", None),
    "car_cabin": ("telephony_8k", {"rir_preset": "car_cabin"}),
    "car_interior": ("telephony_8k", {"rir_preset": "car_cabin"}),
    "cafe_babble": ("call_center", {"rir_preset": "call_center_hall"}),
    "clean_telephony": (
        "telephony_8k",
        {"rir_preset": None, "noise_snr_db": 32.0, "packet_loss_avg": 0.0},
    ),
    "voip_jitter": (
        "telephony_8k",
        {"rir_preset": None, "packet_loss_avg": 0.020, "packet_loss_burst_ms": 80.0},
    ),
    "voip": (
        "telephony_8k",
        {"rir_preset": None, "packet_loss_avg": 0.020, "packet_loss_burst_ms": 80.0},
    ),
}


def _resolve_speech_acoustic_profile(raw_profile: str) -> tuple[str, dict[str, Any] | None]:
    """Map canonical or extended acoustic profile names to ``(synth_profile, overrides)``."""
    cleaned = str(raw_profile or "").strip().lower().replace("-", "_")
    if cleaned in _SINGLE_PROFILE_EXTRAS:
        base, ov = _SINGLE_PROFILE_EXTRAS[cleaned]
        return base, (dict(ov) if ov is not None else None)
    return resolve_synth_acoustic_profile(cleaned), None


def _spec_requests_crosstalk(
    data: Mapping[str, Any],
    mutation_dicts: Sequence[Mapping[str, Any]],
) -> tuple[bool, float | None]:
    """Return ``(wants_crosstalk, snr_db_hint)`` from flags, hard categories, or mutations."""
    wants = bool(data.get("include_crosstalk", False))
    snr_hint: float | None = (
        float(data["crosstalk_snr_db"]) if data.get("crosstalk_snr_db") is not None else None
    )

    hard_cat = data.get("hard_content_category")
    cats_raw: list[str] = []
    if isinstance(hard_cat, str) and hard_cat.strip():
        cats_raw = [p.strip() for p in hard_cat.split(",") if p.strip()]
    elif isinstance(hard_cat, Sequence) and not isinstance(hard_cat, (str, bytes)):
        cats_raw = [str(p).strip() for p in hard_cat if str(p).strip()]
    for c in cats_raw:
        if is_crosstalk_alias(c) or resolve_hard_content_category(c) == "crosstalk_trap":
            wants = True

    for m in mutation_dicts:
        op_name = str(m.get("op") or m.get("operator") or "").strip().lower()
        if op_name == "call_center_crosstalk" or is_crosstalk_alias(op_name):
            wants = True
            if snr_hint is None and m.get("snr_db") is not None:
                snr_hint = max(10.0, float(m["snr_db"]))
    return wants, snr_hint


def _infer_dialogue_acoustic_preset(
    data: Mapping[str, Any],
    *,
    raw_profile: str,
    mutation_dicts: Sequence[Mapping[str, Any]],
    wants_crosstalk: bool,
    seed: int,
) -> str:
    """Resolve a diverse dialogue acoustic preset from explicit spec, mutations, brief cues, or seed."""
    # Tier 1a: explicit soundscape
    raw_soundscape = str(data.get("soundscape") or "").strip().lower().replace("-", "_")
    if raw_soundscape in _PRESET_NAME_ALIASES:
        return _PRESET_NAME_ALIASES[raw_soundscape]

    # Tier 1b: specific acoustic_profile (beyond generic telephony_8k / pstn_8khz)
    raw_prof_clean = str(raw_profile or "").strip().lower().replace("-", "_")
    if raw_prof_clean in _PRESET_NAME_ALIASES:
        return _PRESET_NAME_ALIASES[raw_prof_clean]

    # Tier 2: mutation cues
    for m in mutation_dicts:
        op_name = str(m.get("op") or m.get("operator") or "").strip().lower()
        if op_name in ("street_horn_burst", "doppler_passby", "modulated_traffic"):
            return "street_traffic"
        if op_name == "packet_loss_jitter":
            return "voip_jitter"
        if op_name == "mains_hum":
            return "office_hum"
        if op_name == "room_rir":
            rir_p = str(m.get("preset") or "").strip().lower()
            if rir_p == "car_cabin":
                return "car_cabin"
            if rir_p == "call_center_hall":
                return "cafe_babble"
        if op_name == "soundscape":
            kind = str(m.get("kind") or "").strip().lower().replace("-", "_")
            if kind in _PRESET_NAME_ALIASES:
                return _PRESET_NAME_ALIASES[kind]

    if wants_crosstalk:
        return "cafe_babble"

    # Tier 3: brief / title / description / prompt cues
    cue_parts = [
        str(data.get(k) or "")
        for k in ("brief", "title", "scenario_title", "description", "prompt")
        if data.get(k)
    ]
    cue_text = " ".join(cue_parts).lower()
    if cue_text:
        if re.search(r"\b(voip|jitter|packet[\s_-]*loss|plc)\b", cue_text):
            return "voip_jitter"
        if re.search(r"\b(car[\s_-]*cabin|in[\s_-]*car|vehicle|highway|driving|cabin\s+reverb)\b", cue_text):
            return "car_cabin"
        if re.search(r"\b(street|traffic|roadside|horn|outdoor)\b", cue_text):
            return "street_traffic"
        if re.search(r"\b(office|cubicle|hvac|mains[\s_-]*hum|desk\s+hum)\b", cue_text):
            return "office_hum"
        if re.search(
            r"\b(clean[\s_-]*telephony|quiet[\s_-]*line|clean[\s_-]*pstn|clean\s+narrowband)\b",
            cue_text,
        ):
            return "clean_telephony"
        if re.search(
            r"\b(cafe|café|babble|call[\s_-]*center|call[\s_-]*centre|helpdesk|crosstalk|competing\s+speaker)\b",
            cue_text,
        ):
            return "cafe_babble"

    # Tier 4: deterministic seeded rotation across all 6 diverse presets
    rot_rng = random.Random(int(seed) ^ 0xAC0571C)
    return rot_rng.choice(_DIALOGUE_ROTATION_PRESETS)


def _resolve_dialogue_acoustics(
    data: Mapping[str, Any],
    *,
    raw_profile: str,
    target_speaker: str,
    mutation_dicts: Sequence[Mapping[str, Any]],
    wants_crosstalk: bool,
    seed: int,
) -> dict[str, Any]:
    """Compute effective profile, soundscape, RIR map, speaker channels, and SNR for a dialogue."""
    raw_prof_clean = str(raw_profile or "telephony_8k").strip().lower().replace("-", "_")
    base_profile, _ = _resolve_speech_acoustic_profile(raw_prof_clean)
    if base_profile not in SYNTH_ACOUSTIC_PROFILES:
        base_profile = "telephony_8k"

    preset_name = _infer_dialogue_acoustic_preset(
        data,
        raw_profile=raw_prof_clean,
        mutation_dicts=mutation_dicts,
        wants_crosstalk=wants_crosstalk,
        seed=seed,
    )
    preset = _DIALOGUE_ACOUSTIC_PRESETS[preset_name]

    # Soundscape: explicit spec overrides preset default
    explicit_soundscape = str(data.get("soundscape") or "").strip().lower().replace("-", "_")
    soundscape = explicit_soundscape or str(preset["soundscape"])

    # SNR: explicit spec overrides preset seeded range (clamped >= 10 dB target-speaker floor)
    if data.get("expected_snr_db") is not None:
        expected_snr_db = max(10.0, float(data["expected_snr_db"]))
    else:
        snr_rng = random.Random(int(seed) ^ 0x5A4D8)
        lo_snr, hi_snr = preset["snr_range"]
        expected_snr_db = round(float(snr_rng.uniform(lo_snr, hi_snr)), 1)

    # Speaker channels: explicit spec overrides; non-telephony clean/studio uses headset unless telephony=True
    explicit_channels = data.get("speaker_channels")
    if isinstance(explicit_channels, Mapping) and explicit_channels:
        speaker_channels = dict(explicit_channels)
    elif raw_prof_clean in ("clean", "studio") and not bool(data.get("telephony", False)):
        speaker_channels = {target_speaker: "headset", "agent": "headset"}
    else:
        speaker_channels = {
            target_speaker: str(preset["caller_channel"]),
            "agent": str(preset["agent_channel"]),
        }

    # Speaker RIR presets: explicit spec overrides preset default
    explicit_rirs = data.get("speaker_rir_presets")
    if isinstance(explicit_rirs, Mapping):
        speaker_rir_presets = dict(explicit_rirs)
    else:
        speaker_rir_presets = {
            target_speaker: preset["caller_rir"],
            "agent": preset["agent_rir"],
        }

    return {
        "acoustic_profile": base_profile,
        "acoustic_preset": preset_name,
        "soundscape": soundscape,
        "expected_snr_db": expected_snr_db,
        "speaker_channels": speaker_channels,
        "speaker_rir_presets": speaker_rir_presets,
    }


def _build_verifiers_list(
    verifier_id: str,
    *,
    has_entities: bool,
) -> list[str]:
    """Emit dual ``['spoken_entities.v1', 'asr_error_rate.v1']`` whenever entity extraction runs."""
    if verifier_id == "spoken_entities.v1" and has_entities:
        return ["spoken_entities.v1", "asr_error_rate.v1"]
    if verifier_id == "asr_error_rate.v1":
        return ["asr_error_rate.v1"]
    if has_entities:
        return list(dict.fromkeys([verifier_id, "spoken_entities.v1", "asr_error_rate.v1"]))
    return [verifier_id]


def _extract_verifier_config_for_gt(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """Propagate optional ``verifier_config`` / ``max_wer`` / ``max_cer`` into ground truth."""
    cfg: dict[str, Any] = {}
    raw_vc = data.get("verifier_config")
    if isinstance(raw_vc, Mapping):
        for k, v in raw_vc.items():
            if v is not None:
                cfg[str(k)] = v
    for key in ("max_wer", "max_cer"):
        if data.get(key) is not None and key not in cfg:
            cfg[key] = float(data[key])
    return cfg or None


def _default_dialogue_asr_prompt(target_speaker: str) -> str:
    speaker_label = str(target_speaker or "caller").strip() or "caller"
    return f"Transcribe only the {speaker_label}'s spoken turns verbatim."


_CONFLICTING_ALL_SPEAKERS_RE = re.compile(
    r"\b(?:"
    r"transcribe\s+(?:the\s+|this\s+|entire\s+|full\s+|complete\s+)?(?:dialogue|dialog|conversation|call\s+dialogue|exchange|both\s+speakers|all\s+speakers)"
    r"|both\s+speakers"
    r"|all\s+speakers"
    r"|full\s+(?:conversation|dialogue|dialog|call\s+transcript)"
    r"|entire\s+(?:conversation|dialogue|dialog)"
    r"|caller(?:'s)?\s+(?:(?:spoken\s+)?(?:turns?|speech|lines?|utterances?|replies|responses)\s+)?and\s+(?:the\s+)?agent(?:'s)?"
    r"|agent(?:'s)?\s+(?:(?:spoken\s+)?(?:turns?|speech|lines?|utterances?|replies|responses)\s+)?and\s+(?:the\s+)?caller(?:'s)?"
    r")\b",
    re.IGNORECASE,
)


def _extract_dialogue_cue_text(data: Mapping[str, Any]) -> str:
    """Concatenate available brief/title/description/prompt cues from a dialogue spec."""
    return " ".join(
        str(data.get(k) or "").strip()
        for k in ("brief", "title", "scenario_title", "description", "prompt")
        if data.get(k) and str(data.get(k)).strip()
    )


def _resolve_dialogue_n_turns(
    data: Mapping[str, Any],
    *,
    domain: str,
    seed: int,
) -> int:
    """Resolve dialogue turn count, defaulting to 6–8 turns for 30–45s or multi-turn calls."""
    cue_text = _extract_dialogue_cue_text(data).lower()
    asks_long_call = bool(
        cue_text
        and re.search(
            r"\b(?:3[0-9]|4[0-5])\s*(?:[-–—]|to)\s*(?:3[5-9]|4[0-5])\s*s(?:ec(?:ond)?s?)?\b"
            r"|\b(?:3[0-9]|4[0-5])\s*s(?:ec(?:ond)?s?)?\b"
            r"|\bmulti[\s_-]*turn\b"
            r"|\bextended\s+(?:call|dialogue|conversation)\b",
            cue_text,
        )
    )
    raw_n = data.get("n_turns")
    if raw_n is not None and not isinstance(raw_n, bool):
        try:
            n_val = int(raw_n)
        except (TypeError, ValueError):
            n_val = None
        if n_val is not None:
            return max(2, min(10, n_val))
    if asks_long_call:
        return 8
    if domain.lower().startswith("hinglish"):
        return 8
    return random.Random(int(seed) ^ 0x704A5).choice((6, 8))


def _ensure_target_speaker_scope(
    prompt: str,
    target_speaker: str,
    *,
    include_entities: bool = False,
) -> str:
    """Ensure a custom multi-speaker dialogue prompt strictly restricts transcription to ``target_speaker``.

    Even when a custom prompt mentions ``target_speaker`` or ``dialogue``, if it asks to
    transcribe the dialogue / both speakers / full conversation or does not explicitly restrict
    transcription to ONLY ``target_speaker``, always append the crisp caller-only scoping directive.
    """
    _ = include_entities
    base = str(prompt or "").strip()
    speaker_label = str(target_speaker or "caller").strip() or "caller"
    if not base:
        return base
    directive = (
        f"IMPORTANT: Transcribe ONLY the {speaker_label}'s spoken turns verbatim "
        "(exclude the other speaker's turns)."
    )
    if directive.casefold() in base.casefold():
        return base

    spk = re.escape(speaker_label)
    if speaker_label.lower() == "agent":
        other_spk_pat = r"caller|customer|user|client|other\s+speaker|other\s+speakers"
    else:
        other_spk_pat = r"agent|other\s+speaker|other\s+speakers|interviewer|operator|representative"
    has_conflicting_scope = _CONFLICTING_ALL_SPEAKERS_RE.search(base) is not None
    has_strict_target_only = (
        re.search(
            rf"\b(?:only|solely|exclusively)\s+(?:the\s+|what\s+the\s+)?{spk}\b",
            base,
            re.IGNORECASE,
        )
        is not None
        or re.search(
            rf"\b{spk}(?:'s|\s+spoken|\s+turns?)?\s+only\b",
            base,
            re.IGNORECASE,
        )
        is not None
        or re.search(
            rf"\b(?:exclude|excluding|ignore|ignoring|omit|omitting|do\s+not\s+transcribe)\s+"
            rf"(?:the\s+)?(?:{other_spk_pat})\b",
            base,
            re.IGNORECASE,
        )
        is not None
    )
    if has_strict_target_only and not has_conflicting_scope:
        return base

    sep = " " if base.endswith((".", "!", "?", ":")) else ". "
    return f"{base}{sep}{directive}"


def _ensure_crosstalk_focus_prompt(prompt: str) -> str:
    """Ensure a single-utterance crosstalk-trap prompt instructs focusing on the foreground speaker."""
    base = str(prompt or "").strip()
    if not base:
        base = DEFAULT_ASR_PROMPT
    if re.search(
        r"\b(foreground|primary\s+speaker|main\s+speaker|crosstalk|background\s+(?:speaker|voice|chatter|conversation))\b",
        base,
        re.IGNORECASE,
    ):
        return base
    suffix = "Focus only on the primary foreground speaker and ignore any background crosstalk voices."
    sep = " " if base.endswith((".", "!", "?", ":")) else ". "
    return f"{base}{sep}{suffix}"


def _ensure_spoken_entities_prompt(
    raw_prompt: str,
    entity_keys: Sequence[str],
    *,
    target_speaker: str | None = None,
    is_dialogue: bool = False,
) -> str:
    """Ensure a ``spoken_entities.v1`` prompt always declares the exact JSON schema contract.

    Emits/appends ``{"transcript": "...", "entities": {<exact_sorted_keys>}}`` for BOTH
    default and custom prompts so every required entity key is visible to the agent while
    allowing ``asr_error_rate.v1`` to extract ``transcript`` cleanly.
    """
    keys = sorted({str(k).strip() for k in entity_keys if str(k).strip()})
    base = str(raw_prompt or "").strip()
    if not base:
        if is_dialogue and target_speaker:
            speaker_label = str(target_speaker).strip() or "caller"
            base = (
                f"Transcribe only the {speaker_label}'s spoken turns verbatim and extract "
                f"the {speaker_label}'s spoken entities."
            )
        else:
            base = "Transcribe the spoken audio verbatim and extract the spoken entities."
    elif is_dialogue and target_speaker:
        base = _ensure_target_speaker_scope(base, target_speaker, include_entities=True)
    if not keys:
        return base

    has_transcript_key = re.search(r'"transcript"\s*:', base) is not None
    has_entities_key = re.search(r'"entities"\s*:', base) is not None
    missing_keys = [
        k
        for k in keys
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(k)}(?![A-Za-z0-9_])", base) is None
    ]
    if has_transcript_key and has_entities_key and not missing_keys:
        return base

    entities_schema = ", ".join(f'"{k}": "..."' for k in keys)
    contract = (
        "Return a single JSON object matching exact schema: "
        f'{{"transcript": "...", "entities": {{{entities_schema}}}}}.'
    )
    return f"{base}\n\n{contract}"


@dataclass(frozen=True)
class _CleanClipCandidate:
    script: SpeechScript
    voice_id: str
    pcm: np.ndarray
    sample_rate: int
    error_reason: str | None = None


@dataclass(frozen=True)
class _RowCandidate:
    row: SynthRow | None
    gate: QualityGateResult


def _normalize_corpus_language(lang: str) -> str:
    cleaned = str(lang or "en_us").strip().lower().replace("-", "_")
    if cleaned == "en":
        return "en_us"
    if cleaned == "hi":
        return "hi_in"
    if cleaned == "hinglish":
        return "hi_in"
    return cleaned


def _select_language(spec: SynthSpec, task_seed: int) -> str:
    langs = spec.languages
    if len(langs) == 1:
        return langs[0]
    return langs[int(task_seed) % len(langs)]


def _synthesize_with_optional_cache(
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
        return pcm, sr
    return backend.synthesize(text, voice, lang=lang, seed=seed)


def _build_synth_row(
    *,
    spec: SynthSpec,
    doc_id: str,
    split: str,
    script: SpeechScript,
    voice_id: str,
    processed: ProcessedAudio,
    backend: TtsBackend,
) -> SynthRow:
    extra = spec.extra if isinstance(spec.extra, Mapping) else {}
    family = str(extra.get("family") or "transcription").strip() or "transcription"
    prompt = str(extra.get("prompt") or DEFAULT_ASR_PROMPT).strip() or DEFAULT_ASR_PROMPT
    stanza_mutations = processed.stanza.get("mutations") if isinstance(processed.stanza, Mapping) else ()
    has_crosstalk_mut = isinstance(stanza_mutations, Sequence) and not isinstance(
        stanza_mutations, (str, bytes)
    ) and any(
        (
            isinstance(m, Mapping)
            and str(m.get("operator") or m.get("op") or "").strip().lower() == "call_center_crosstalk"
        )
        or (isinstance(m, str) and m.strip().lower() == "call_center_crosstalk")
        for m in stanza_mutations
    )
    has_crosstalk = bool((script.crosstalk_text or "").strip() or has_crosstalk_mut)
    if has_crosstalk:
        prompt = _ensure_crosstalk_focus_prompt(prompt)
    corpus_lang = _normalize_corpus_language(script.language)
    unit = error_unit_for(corpus_lang)

    resolved_profile = resolve_synth_acoustic_profile(spec.perturb_profile)
    labels = {
        "domain": script.domain,
        "template_family": script.template_family,
        "voice_id": voice_id,
        "noise_tier": resolved_profile,
        "difficulty": script.difficulty,
    }
    synth_meta = backend.synthesis_metadata(voice_id, script.language)
    metadata = {
        "acoustic_profile": resolved_profile,
        "acoustic_stanza": processed.stanza,
        "code_switched": script.code_switched,
        "domain": script.domain,
        "duration_s": round(processed.duration_s, 4),
        "has_crosstalk": has_crosstalk,
        "normalization": "nfc-whitespace.v1",
        "phoneme_estimate": script.phoneme_estimate,
        "silence_ratio": round(float(processed.metrics.get("silence_ratio", 0.0)), 4),
        "speaker_count": 1,
        "template_id": script.template_id,
        "tts_backend": backend.name,
        "tts_language": synth_meta.get("language", script.language),
        "tts_license_spdx": backend.license_spdx,
        "tts_model_id": synth_meta.get("model_id", ""),
        "tts_voice_id": voice_id,
        "voice": voice_id,
    }

    return SynthRow(
        row_key=f"speech:{doc_id}:0",
        doc_id=doc_id,
        split=split,
        family=family,
        language=corpus_lang,
        script=script.script,
        prompt=prompt,
        reference_json=json.dumps(script.spoken_form, ensure_ascii=False),
        kind="text",
        verifier_id="asr_error_rate.v1",
        error_unit=unit,
        labels_json=json.dumps(labels, sort_keys=True, ensure_ascii=False),
        metadata_json=json.dumps(metadata, sort_keys=True, ensure_ascii=False),
        media_kind="audio",
        media_bytes=processed.wav_bytes,
        media_mime="audio/wav",
        sample_rate=processed.sample_rate,
    )


def _extract_spec_mutations(extra: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = extra.get("mutations")
    if not raw:
        return []
    if isinstance(raw, (str, Mapping, MutationOp)):
        items: Sequence[Any] = (raw,)
    elif isinstance(raw, Sequence):
        items = raw
    else:
        return []
    return [MutationOp.model_validate(item).to_op_dict() for item in items]


def _normalize_single_utterance_mutations(
    mutation_dicts: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize crosstalk alias mutation ops to ``call_center_crosstalk`` for acoustic chain."""
    out: list[dict[str, Any]] = []
    seen_crosstalk = False
    for m in mutation_dicts:
        op_name = str(m.get("op") or m.get("operator") or "").strip().lower()
        if op_name == "call_center_crosstalk" or is_crosstalk_alias(op_name):
            if seen_crosstalk:
                continue
            seen_crosstalk = True
            norm_m = {k: v for k, v in m.items() if k not in ("op", "operator")}
            norm_m["op"] = "call_center_crosstalk"
            out.append(norm_m)
        else:
            out.append(dict(m))
    return out


def _generate_clean_clip(
    spec: SynthSpec,
    *,
    split: str,
    seed: int,
    backend: TtsBackend,
    cache: TtsDiskCache | None,
) -> _CleanClipCandidate:
    lang = _select_language(spec, seed)
    extra = spec.extra if isinstance(spec.extra, Mapping) else {}
    hard_cat = extra.get("hard_content_category")
    spec_muts = _extract_spec_mutations(extra)
    wants_ct, _ct_snr = _spec_requests_crosstalk(extra, spec_muts)
    if isinstance(hard_cat, str) and hard_cat.strip():
        cat = resolve_hard_content_category(hard_cat, seed=seed)
        if cat not in HARD_CONTENT_CATEGORIES:
            cat = HARD_CONTENT_CATEGORIES[int(seed) % len(HARD_CONTENT_CATEGORIES)]
        script = generate_hard_spoken_script(
            category=cat,
            split=split,
            seed=seed,
            language=lang,
            domain=spec.domain,
        )
    elif wants_ct:
        script = generate_hard_spoken_script(
            category="crosstalk_trap",
            split=split,
            seed=seed,
            language=lang,
            domain=spec.domain,
        )
    else:
        script = generate_speech_script(spec, split=split, seed=seed, language=lang)
    if not script.spoken_form.strip():
        return _CleanClipCandidate(
            script=script,
            voice_id="",
            pcm=np.zeros(0, dtype=np.float32),
            sample_rate=0,
            error_reason="empty_transcript",
        )
    synth_text = script.tts_text.strip() or script.spoken_form
    voice_id, eff_lang = select_script_gated_voice(
        backend,
        synth_text,
        lang=lang,
        split=split,
        seed=seed,
    )
    try:
        pcm, sr = _synthesize_with_optional_cache(
            backend,
            cache,
            text=synth_text,
            voice=voice_id,
            lang=eff_lang,
            seed=seed,
        )
    except OutOfLexiconError:
        return _CleanClipCandidate(
            script=script,
            voice_id=voice_id,
            pcm=np.zeros(0, dtype=np.float32),
            sample_rate=0,
            error_reason="out_of_lexicon",
        )
    return _CleanClipCandidate(
        script=script,
        voice_id=voice_id,
        pcm=np.asarray(pcm, dtype=np.float32).reshape(-1),
        sample_rate=int(sr),
        error_reason=None,
    )


def _resolve_and_validate_backend(
    spec: SynthSpec,
    *,
    tts_backend: TtsBackend | None,
    cache_dir: str | Path | None,
) -> TtsBackend:
    """Resolve the TTS backend and enforce ElevenLabs refusal and spec/backend agreement."""
    first_lang = spec.languages[0] if spec.languages else "en"
    backend = (
        tts_backend
        if tts_backend is not None
        else resolve_tts_backend(spec.tts_backend, cache_dir=cache_dir, lang=first_lang)
    )
    backend_name = check_tts_provider_allowed(backend.name)
    if spec.tts_backend != "auto" and backend_name != spec.tts_backend:
        raise ValueError(
            f"TTS backend mismatch: spec.tts_backend={spec.tts_backend!r} "
            f"does not match resolved backend name={backend.name!r}"
        )
    if backend_name == "kokoro_onnx" and backend.is_cloud:
        raise ValueError("Local TTS backend 'kokoro_onnx' cannot have is_cloud=True")
    return backend


def generate_speech_rows(
    spec: SynthSpec,
    *,
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
    render_policy: RenderPolicy | None = None,
    max_retries: int = 3,
) -> tuple[list[SynthRow], QualityStats]:
    """Generate deterministic ``SynthRow`` records for a ``speech_asr`` specification.

    * Uses rejection sampling (:func:`run_with_rejection_sampling`) for OOV and acoustic gates.
    * Collects clean peer TTS clips per split for license-clean babble mixing without ever
      mixing train audio into test clips.
    * Emits ``asr_error_rate.v1`` rows with ``reference = spoken_form`` and non-leaking
      metadata facets (never ``written_form``).
    """
    if spec.modality != "speech_asr":
        raise ValueError(
            f"generate_speech_rows requires modality='speech_asr', got {spec.modality!r}"
        )
    profile, profile_extra_overrides = _resolve_speech_acoustic_profile(spec.perturb_profile)
    if profile not in SYNTH_ACOUSTIC_PROFILES:
        raise ValueError(
            f"Unknown speech perturb_profile {spec.perturb_profile!r}; "
            f"expected one of {tuple(SYNTH_ACOUSTIC_PROFILES)}"
        )

    backend = _resolve_and_validate_backend(
        spec,
        tts_backend=tts_backend,
        cache_dir=cache_dir,
    )
    cache = TtsDiskCache(cache_dir) if cache_dir is not None else None
    eff_policy = render_policy_for_profile(profile, base=render_policy)
    extra = spec.extra if isinstance(spec.extra, Mapping) else {}
    acoustic_overrides: dict[str, Any] | None = (
        dict(profile_extra_overrides) if profile_extra_overrides is not None else None
    )
    if isinstance(extra.get("acoustic_overrides"), Mapping):
        acoustic_overrides = {**(acoustic_overrides or {}), **dict(extra["acoustic_overrides"])}
    spec_mutations = _extract_spec_mutations(extra)
    is_dialogue_mode = bool(extra.get("dialogue")) or str(extra.get("mode") or "").strip().lower() == "dialogue"

    doc_ids = [f"{spec.domain}_utt_{i:05d}" for i in range(spec.count)]
    split_map = plan_doc_splits(doc_ids, spec.splits, seed=spec.seed)
    uses_babble = (
        SYNTH_ACOUSTIC_PROFILES[profile].get("babble_snr_db") is not None
        or any(
            str(m.get("op") or "").lower() == "call_center_crosstalk"
            or is_crosstalk_alias(str(m.get("op") or ""))
            for m in spec_mutations
        )
    )
    single_mutations = _normalize_single_utterance_mutations(spec_mutations)

    stats = QualityStats()
    rows: list[SynthRow] = []

    if is_dialogue_mode:
        dialogue_cfg = extra.get("dialogue") if isinstance(extra.get("dialogue"), Mapping) else {}
        verifier_override = str(extra.get("verifier_id") or "").strip()
        merged_dlg_data = {**extra, **dialogue_cfg}
        cue_text = _extract_dialogue_cue_text(merged_dlg_data)
        wants_ct, ct_snr_hint = _spec_requests_crosstalk(merged_dlg_data, spec_mutations)
        for i, doc_id in enumerate(doc_ids):
            split = split_map[doc_id]
            base_seed = spec.task_seed(i)
            lang = _select_language(spec, base_seed)
            n_turns = _resolve_dialogue_n_turns(merged_dlg_data, domain=spec.domain, seed=base_seed)
            ac = _resolve_dialogue_acoustics(
                merged_dlg_data,
                raw_profile=spec.perturb_profile,
                target_speaker=str(merged_dlg_data.get("target_speaker") or "caller"),
                mutation_dicts=spec_mutations,
                wants_crosstalk=wants_ct,
                seed=base_seed,
            )
            dlg_script = generate_dialogue_script(
                domain=spec.domain,
                split=split,
                seed=base_seed,
                language=lang,
                n_turns=n_turns,
                include_barge_in=bool(dialogue_cfg.get("include_barge_in", True)),
                include_repair=bool(dialogue_cfg.get("include_repair", True)),
                include_crosstalk=wants_ct,
                hard_content_category=merged_dlg_data.get("hard_content_category"),
                brief=cue_text or None,
            )
            eff_ct_snr = ct_snr_hint if ct_snr_hint is not None else dlg_script.crosstalk_snr_db
            dlg_res = synthesize_dialogue(
                dlg_script.turns,
                backend,
                target_speaker=dlg_script.target_speaker,
                speaker_channels=ac["speaker_channels"],
                speaker_rir_presets=ac["speaker_rir_presets"],
                target_sr=eff_policy.audio_sample_rate,
                expected_snr_db=ac["expected_snr_db"],
                soundscape=ac["soundscape"],
                crosstalk_text=dlg_script.crosstalk_text,
                crosstalk_snr_db=eff_ct_snr,
                seed=base_seed,
                split=split,
                lang=lang,
                cache=cache,
                entities=dlg_script.entities,
            )
            out_pcm = dlg_res.mixed_pcm
            out_sr = dlg_res.sample_rate
            mut_records: list[dict[str, Any]] = []
            non_ct_muts = [
                m
                for m in spec_mutations
                if not (
                    dlg_script.crosstalk_text
                    and (
                        str(m.get("op") or m.get("operator") or "").strip().lower() == "call_center_crosstalk"
                        or is_crosstalk_alias(str(m.get("op") or m.get("operator") or ""))
                    )
                )
            ]
            if non_ct_muts:
                out_pcm, out_sr, mut_records = apply_acoustic_mutations(
                    out_pcm,
                    sample_rate=out_sr,
                    mutations=non_ct_muts,
                    seed=base_seed,
                )
            from ...harness.corpora.render import encode_pcm16_wav  # noqa: PLC0415

            wav_bytes = encode_pcm16_wav(out_pcm, out_sr) if mut_records else dlg_res.wav_bytes
            corpus_lang = _normalize_corpus_language(lang)
            verifier_id = verifier_override or ("spoken_entities.v1" if dlg_script.entities and extra.get("entity_extraction") else "asr_error_rate.v1")
            verifiers_list = _build_verifiers_list(verifier_id, has_entities=bool(dlg_script.entities))
            ref_payload: Any = (
                dlg_script.entities if verifier_id == "spoken_entities.v1" else dlg_res.ground_truth["spoken_form"]
            )
            row_kind = "fields" if verifier_id == "spoken_entities.v1" else "text"
            raw_extra_prompt = str(extra.get("prompt") or "").strip()
            is_multi_spk_row = (
                int(dlg_res.metadata.get("speaker_count", 1)) > 1
                or bool(dlg_script.crosstalk_text)
            )
            if verifier_id == "spoken_entities.v1" and dlg_script.entities:
                prompt = _ensure_spoken_entities_prompt(
                    raw_extra_prompt,
                    sorted(dlg_script.entities.keys()),
                    target_speaker=dlg_script.target_speaker,
                    is_dialogue=is_multi_spk_row,
                )
            elif raw_extra_prompt:
                prompt = (
                    _ensure_target_speaker_scope(
                        raw_extra_prompt, dlg_script.target_speaker, include_entities=False
                    )
                    if is_multi_spk_row
                    else raw_extra_prompt
                )
            elif is_multi_spk_row:
                prompt = _default_dialogue_asr_prompt(dlg_script.target_speaker)
            else:
                prompt = DEFAULT_ASR_PROMPT
            if dlg_script.crosstalk_text:
                prompt = _ensure_crosstalk_focus_prompt(prompt)
            labels = {
                "domain": spec.domain,
                "template_family": f"{spec.domain}_{split}_dialogue",
                "noise_tier": profile,
                "difficulty": "hard",
                "mode": "dialogue",
            }
            metadata = {
                **dlg_res.metadata,
                "acoustic_profile": ac["acoustic_profile"],
                "acoustic_preset": ac["acoustic_preset"],
                "domain": spec.domain,
                "mutations": mut_records,
                "verifiers": verifiers_list,
                "tts_backend": backend.name,
                "tts_license_spdx": backend.license_spdx,
            }
            rows.append(
                SynthRow(
                    row_key=f"speech:{doc_id}:0",
                    doc_id=doc_id,
                    split=split,
                    family=str(extra.get("family") or "transcription"),
                    language=corpus_lang,
                    script="Latn",
                    prompt=prompt,
                    reference_json=json.dumps(ref_payload, ensure_ascii=False),
                    kind=row_kind,
                    verifier_id=verifier_id,
                    error_unit=error_unit_for(corpus_lang),
                    labels_json=json.dumps(labels, sort_keys=True, ensure_ascii=False),
                    metadata_json=json.dumps(metadata, sort_keys=True, ensure_ascii=False),
                    media_kind="audio",
                    media_bytes=wav_bytes,
                    media_mime="audio/wav",
                    sample_rate=out_sr,
                )
            )
            stats.attempted += 1
            stats.accepted += 1
        return rows, stats

    if uses_babble:
        # Phase 1: synthesize split-isolated clean clips so babble mixing only uses license-clean
        # peer utterances from the SAME split (zero cross-split audio leakage).
        clean_by_index: dict[int, _CleanClipCandidate] = {}
        peers_by_split: dict[str, list[tuple[int, np.ndarray]]] = {}

        for i, doc_id in enumerate(doc_ids):
            split = split_map[doc_id]
            base_seed = spec.task_seed(i)
            chosen: _CleanClipCandidate | None = None
            for attempt in range(max_retries + 1):
                cand = _generate_clean_clip(
                    spec,
                    split=split,
                    seed=base_seed + attempt,
                    backend=backend,
                    cache=cache,
                )
                if cand.error_reason is None and cand.pcm.size > 0:
                    chosen = cand
                    break
            if chosen is not None:
                clean_by_index[i] = chosen
                peers_by_split.setdefault(split, []).append((i, chosen.pcm))

        # Phase 2: apply acoustic chain (with same-split peer babble) + rejection sampling.
        for i, doc_id in enumerate(doc_ids):
            split = split_map[doc_id]
            base_seed = spec.task_seed(i)
            split_peers = [pcm for idx, pcm in peers_by_split.get(split, []) if idx != i]
            if split_peers:
                rot = base_seed % len(split_peers)
                ordered_peers = (split_peers[rot:] + split_peers[:rot])[:4]
            else:
                ordered_peers = []

            def _gen_with_babble(
                attempt_seed: int,
                *,
                _idx: int = i,
                _doc_id: str = doc_id,
                _split: str = split,
                _base_seed: int = base_seed,
                _peers: list[np.ndarray] = ordered_peers,
            ) -> _RowCandidate:
                if attempt_seed == _base_seed and _idx in clean_by_index:
                    clean = clean_by_index[_idx]
                else:
                    clean = _generate_clean_clip(
                        spec,
                        split=_split,
                        seed=attempt_seed,
                        backend=backend,
                        cache=cache,
                    )
                if clean.error_reason is not None:
                    return _RowCandidate(row=None, gate=QualityGateResult.reject(clean.error_reason))
                eff_peers = list(_peers)
                eff_mutations = list(single_mutations)
                if clean.script.crosstalk_text:
                    ct_voice, ct_lang = select_script_gated_voice(
                        backend,
                        clean.script.crosstalk_text,
                        lang=clean.script.language,
                        split=_split,
                        seed=attempt_seed + 777,
                        exclude_voices={clean.voice_id} if clean.voice_id else None,
                    )
                    ct_pcm, _ct_sr = _synthesize_with_optional_cache(
                        backend, cache, text=clean.script.crosstalk_text, voice=ct_voice, lang=ct_lang, seed=attempt_seed + 777
                    )
                    eff_peers = [np.asarray(ct_pcm, dtype=np.float32).reshape(-1), *eff_peers]
                    if not any(m.get("op") == "call_center_crosstalk" for m in eff_mutations):
                        eff_mutations.append(
                            {"op": "call_center_crosstalk", "snr_db": float(clean.script.crosstalk_snr_db or 9.0)}
                        )
                elif not eff_peers and any(m.get("op") == "call_center_crosstalk" for m in eff_mutations) and clean.pcm.size > 0:
                    eff_peers.append(
                        pitch_shift(clean.pcm, sample_rate=int(clean.sample_rate), semitones=2.5, seed=attempt_seed + 61)
                    )
                processed, gate = process_speech_audio(
                    clean.pcm,
                    src_sr=clean.sample_rate,
                    profile=profile,
                    target_sr=eff_policy.audio_sample_rate,
                    seed=attempt_seed,
                    background_clips=eff_peers,
                    overrides=acoustic_overrides,
                    mutations=eff_mutations,
                    phoneme_estimate=clean.script.phoneme_estimate,
                    policy=eff_policy,
                )
                if not gate.passed:
                    return _RowCandidate(row=None, gate=gate)
                row = _build_synth_row(
                    spec=spec,
                    doc_id=_doc_id,
                    split=_split,
                    script=clean.script,
                    voice_id=clean.voice_id,
                    processed=processed,
                    backend=backend,
                )
                return _RowCandidate(row=row, gate=gate)

            accepted, _res, _stats = run_with_rejection_sampling(
                _gen_with_babble,
                lambda c: c.gate,
                base_seed=base_seed,
                max_retries=max_retries,
                stats=stats,
            )
            if accepted is not None and accepted.row is not None:
                rows.append(accepted.row)
    else:
        for i, doc_id in enumerate(doc_ids):
            split = split_map[doc_id]
            base_seed = spec.task_seed(i)

            def _gen_single(
                attempt_seed: int,
                *,
                _doc_id: str = doc_id,
                _split: str = split,
            ) -> _RowCandidate:
                clean = _generate_clean_clip(
                    spec,
                    split=_split,
                    seed=attempt_seed,
                    backend=backend,
                    cache=cache,
                )
                if clean.error_reason is not None:
                    return _RowCandidate(row=None, gate=QualityGateResult.reject(clean.error_reason))
                eff_peers: list[np.ndarray] = []
                eff_mutations = list(single_mutations)
                if clean.script.crosstalk_text:
                    ct_voice, ct_lang = select_script_gated_voice(
                        backend,
                        clean.script.crosstalk_text,
                        lang=clean.script.language,
                        split=_split,
                        seed=attempt_seed + 777,
                        exclude_voices={clean.voice_id} if clean.voice_id else None,
                    )
                    ct_pcm, _ct_sr = _synthesize_with_optional_cache(
                        backend, cache, text=clean.script.crosstalk_text, voice=ct_voice, lang=ct_lang, seed=attempt_seed + 777
                    )
                    eff_peers.append(np.asarray(ct_pcm, dtype=np.float32).reshape(-1))
                    if not any(m.get("op") == "call_center_crosstalk" for m in eff_mutations):
                        eff_mutations.append(
                            {"op": "call_center_crosstalk", "snr_db": float(clean.script.crosstalk_snr_db or 9.0)}
                        )
                processed, gate = process_speech_audio(
                    clean.pcm,
                    src_sr=clean.sample_rate,
                    profile=profile,
                    target_sr=eff_policy.audio_sample_rate,
                    seed=attempt_seed,
                    background_clips=eff_peers,
                    overrides=acoustic_overrides,
                    mutations=eff_mutations,
                    phoneme_estimate=clean.script.phoneme_estimate,
                    policy=eff_policy,
                )
                if not gate.passed:
                    return _RowCandidate(row=None, gate=gate)
                row = _build_synth_row(
                    spec=spec,
                    doc_id=_doc_id,
                    split=_split,
                    script=clean.script,
                    voice_id=clean.voice_id,
                    processed=processed,
                    backend=backend,
                )
                return _RowCandidate(row=row, gate=gate)

            accepted, _res, _stats = run_with_rejection_sampling(
                _gen_single,
                lambda c: c.gate,
                base_seed=base_seed,
                max_retries=max_retries,
                stats=stats,
            )
            if accepted is not None and accepted.row is not None:
                rows.append(accepted.row)

    return rows, stats


def build_speech_corpus(
    spec: SynthSpec,
    out_dir: str | Path,
    *,
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
    render_policy: RenderPolicy | None = None,
    name: str | None = None,
    hosted: bool = True,
    max_retries: int = 3,
    proofs: Mapping[str, Any] | None = None,
) -> SealedSyntheticCorpus:
    """Build and seal a synthetic speech ASR corpus bundle via ``write_synth_parquet`` -> ``seal_synthetic_corpus``.

    Enforces ``evaluation_only=True`` whenever ``tts_backend.is_cloud`` is True and
    ``spec.allow_training_with_cloud_tts`` is False.
    """
    backend = _resolve_and_validate_backend(
        spec,
        tts_backend=tts_backend,
        cache_dir=cache_dir,
    )
    resolved_profile, _ = _resolve_speech_acoustic_profile(spec.perturb_profile)
    eff_policy = render_policy_for_profile(resolved_profile, base=render_policy)

    rows, stats = generate_speech_rows(
        spec,
        tts_backend=backend,
        cache_dir=cache_dir,
        render_policy=eff_policy,
        max_retries=max_retries,
    )
    if not rows:
        raise RuntimeError(
            f"Speech corpus generation produced zero valid rows (stats={stats.to_dict()})"
        )

    enforce_eval_only: bool = bool(backend.is_cloud and not spec.allow_training_with_cloud_tts)

    # Merge caller-supplied proofs BEFORE authoritative factory keys so caller proofs
    # can never overwrite sealed flags (evaluation_only, tts_backend, spec_digest, etc.).
    merged_proofs: dict[str, Any] = dict(proofs) if proofs is not None else {}
    merged_proofs.update(
        {
            "speech_factory_version": SPEECH_FACTORY_VERSION,
            "tts_backend": backend.name,
            "tts_license_spdx": backend.license_spdx,
            "tts_is_cloud": backend.is_cloud,
            "tts_deterministic": backend.deterministic,
            "acoustic_profile": resolved_profile,
            "audio_sample_rate": eff_policy.audio_sample_rate,
            "evaluation_only": enforce_eval_only,
            "spec_digest": spec.spec_digest,
        }
    )

    with tempfile.TemporaryDirectory(prefix="alk-synth-speech-") as td:
        rows_dir = Path(td) / "rows"
        write_synth_parquet(rows, rows_dir, spec=spec)
        return seal_synthetic_corpus(
            spec,
            rows_dir,
            out_dir,
            proofs=merged_proofs,
            evaluation_only=enforce_eval_only,
            name=name,
            verifier_id="asr_error_rate.v1",
            render_policy=eff_policy,
            hosted=hosted,
            quality_stats=stats,
        )


def _spec_to_mapping(spec: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Convert a Mapping or typed Pydantic spec (preserving model_extra) into a plain dict."""
    if isinstance(spec, Mapping):
        return dict(spec)
    out: dict[str, Any] = {}
    if hasattr(spec, "model_dump"):
        out.update(spec.model_dump(mode="python"))
    extra = getattr(spec, "model_extra", None)
    if isinstance(extra, Mapping):
        out.update(extra)
    # Also inspect explicit attributes via getattr for dynamically-extended typed specs
    for attr in (
        "domain",
        "language",
        "difficulty",
        "text",
        "written_form",
        "tts_backend",
        "voice",
        "acoustic_profile",
        "mutations",
        "slot_overrides",
        "field_schema",
        "prompt",
        "brief",
        "target_sample_rate",
        "max_retries",
        "turns",
        "dialogue_turns",
        "dialogue",
        "mode",
        "speakers",
        "n_turns",
        "target_speaker",
        "include_barge_in",
        "include_repair",
        "include_crosstalk",
        "hard_content_category",
        "entities",
        "entity_extraction",
        "verifier_id",
        "expected_snr_db",
        "expected_overlap_band",
        "soundscape",
        "speaker_channels",
        "speaker_rir_presets",
        "crosstalk_text",
        "crosstalk_snr_db",
        "telephony",
        "strict_tts",
        "prefer_tts_backend",
        "brief",
        "title",
        "scenario_title",
        "description",
        "max_wer",
        "max_cer",
        "verifier_config",
    ):
        val = getattr(spec, attr, None)
        if val is not None and attr not in out:
            out[attr] = val
    return out


def _spec_get(spec: Mapping[str, Any] | Any, key: str, default: Any = None) -> Any:
    if isinstance(spec, Mapping):
        return spec.get(key, default)
    val = getattr(spec, key, None)
    if val is not None:
        return val
    extra = getattr(spec, "model_extra", None)
    if isinstance(extra, Mapping) and key in extra:
        return extra[key]
    return default


def _looks_like_multiline_dialogue(text: Any) -> bool:
    if not isinstance(text, str) or "\n" not in text:
        return False
    labeled = 0
    speakers: set[str] = set()
    for line in text.splitlines():
        s = line.strip()
        if not s or ":" not in s:
            continue
        head, body = s.split(":", 1)
        head_clean = head.strip().lower()
        if head_clean and len(head_clean) <= 20 and " " not in head_clean and body.strip():
            labeled += 1
            speakers.add(head_clean)
    return labeled >= 2 and len(speakers) >= 2


def _is_dialogue_spec(spec: Mapping[str, Any] | Any) -> bool:
    """Return True when a Mapping OR typed utterance spec requests multi-speaker dialogue."""
    turns = _spec_get(spec, "turns")
    if isinstance(turns, Sequence) and not isinstance(turns, (str, bytes)) and len(turns) > 0:
        return True
    dlg_turns = _spec_get(spec, "dialogue_turns")
    if isinstance(dlg_turns, Sequence) and not isinstance(dlg_turns, (str, bytes)) and len(dlg_turns) > 0:
        return True
    if _spec_get(spec, "dialogue"):
        return True
    if str(_spec_get(spec, "mode") or "").strip().lower() == "dialogue":
        return True
    speakers = _spec_get(spec, "speakers")
    if isinstance(speakers, int) and not isinstance(speakers, bool) and speakers >= 2:
        return True
    if isinstance(speakers, Sequence) and not isinstance(speakers, (str, bytes)) and len(speakers) >= 2:
        return True
    n_turns = _spec_get(spec, "n_turns")
    if isinstance(n_turns, int) and not isinstance(n_turns, bool) and n_turns >= 2:
        return True
    if _spec_get(spec, "include_barge_in") is True:
        return True
    if _looks_like_multiline_dialogue(_spec_get(spec, "text")):
        return True
    return False


def materialize_dialogue(
    spec: Mapping[str, Any] | Any,
    *,
    seed: int,
    split: str = "train",
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
    background_clips: Sequence[np.ndarray] = (),
) -> MaterializationResult:
    """Materialize a multi-speaker dialogue scenario into WAV bytes, exact GT, critic gates, and digest."""
    data = _spec_to_mapping(spec)
    if isinstance(data.get("dialogue"), Mapping):
        for k, v in data["dialogue"].items():
            data.setdefault(k, v)

    eff_split = str(split or "train").strip().lower() or "train"
    if eff_split in ("val", "dev"):
        eff_split = "validation"

    domain = str(data.get("domain") or "banking_ivr")
    language_explicit = (
        ("language" in spec and bool(str(spec.get("language") or "").strip()))
        if isinstance(spec, Mapping)
        else (
            "language" in getattr(spec, "model_fields_set", frozenset())
            if hasattr(spec, "model_fields_set")
            else bool(data.get("language"))
        )
    )
    language = resolve_speech_language(domain, data.get("language"), language_explicit=language_explicit)

    tts_name = str(data.get("tts_backend") or "auto")
    prefer_backend = data.get("prefer_tts_backend")
    strict_tts = bool(data.get("strict_tts", False))
    backend = (
        tts_backend
        if tts_backend is not None
        else resolve_tts_backend(
            tts_name,
            cache_dir=cache_dir,
            lang=language,
            prefer=str(prefer_backend) if prefer_backend else None,
            strict=strict_tts,
        )
    )
    backend_name = check_tts_provider_allowed(backend.name)
    if tts_name != "auto" and backend_name != tts_name:
        raise ValueError(
            f"TTS backend mismatch: spec.tts_backend={tts_name!r} "
            f"does not match resolved backend name={backend.name!r}"
        )
    cache = TtsDiskCache(cache_dir) if cache_dir is not None else None
    target_speaker = str(data.get("target_speaker") or "caller")
    acoustic_profile_explicit = (
        bool(
            ("acoustic_profile" in spec and str(spec.get("acoustic_profile") or "").strip())
            or ("perturb_profile" in spec and str(spec.get("perturb_profile") or "").strip())
        )
        if isinstance(spec, Mapping)
        else (
            bool(
                {"acoustic_profile", "perturb_profile"}
                & set(getattr(spec, "model_fields_set", frozenset()))
            )
            if hasattr(spec, "model_fields_set")
            else bool(str(data.get("acoustic_profile") or "").strip())
        )
    )
    raw_profile = (
        str(data.get("acoustic_profile") or "telephony_8k")
        if acoustic_profile_explicit
        else "telephony_8k"
    )
    mutation_dicts = _extract_spec_mutations(data)
    wants_crosstalk, ct_snr_hint = _spec_requests_crosstalk(data, mutation_dicts)

    ac = _resolve_dialogue_acoustics(
        data,
        raw_profile=raw_profile,
        target_speaker=target_speaker,
        mutation_dicts=mutation_dicts,
        wants_crosstalk=wants_crosstalk,
        seed=int(seed),
    )
    profile = ac["acoustic_profile"]
    acoustic_preset = ac["acoustic_preset"]
    default_sr = 8_000 if profile == "telephony_8k" and data.get("target_sample_rate") is None else 16_000
    target_sr = int(data.get("target_sample_rate") or default_sr)
    expected_snr_db = float(ac["expected_snr_db"])
    soundscape = str(ac["soundscape"])
    speaker_channels = ac["speaker_channels"]
    speaker_rir_presets = ac["speaker_rir_presets"]
    include_barge_in = bool(data.get("include_barge_in", True))
    raw_turns = data.get("dialogue_turns") if data.get("dialogue_turns") is not None else data.get("turns")
    dialogue_flow = ""

    if (
        isinstance(raw_turns, Sequence)
        and not isinstance(raw_turns, (str, bytes))
        and len(raw_turns) > 0
    ):
        turns = parse_dialogue_turns(
            raw_turns,
            default_lang=language,
            seed=int(seed),
            include_barge_in=include_barge_in,
        )
        entities = dict(data.get("entities") or {})
        crosstalk_text = str(data.get("crosstalk_text") or "")
        crosstalk_snr_db = ct_snr_hint
        if wants_crosstalk and not crosstalk_text.strip():
            gen_ct_text, gen_ct_snr = build_conflicting_crosstalk(
                entities=entities,
                seed=int(seed),
                language=language,
            )
            crosstalk_text = gen_ct_text
            if crosstalk_snr_db is None:
                crosstalk_snr_db = gen_ct_snr
    elif _looks_like_multiline_dialogue(data.get("text")):
        turns = parse_dialogue_turns(
            str(data["text"]),
            default_lang=language,
            seed=int(seed),
            include_barge_in=include_barge_in,
        )
        entities = dict(data.get("entities") or {})
        crosstalk_text = str(data.get("crosstalk_text") or "")
        crosstalk_snr_db = ct_snr_hint
        if wants_crosstalk and not crosstalk_text.strip():
            gen_ct_text, gen_ct_snr = build_conflicting_crosstalk(
                entities=entities,
                seed=int(seed),
                language=language,
            )
            crosstalk_text = gen_ct_text
            if crosstalk_snr_db is None:
                crosstalk_snr_db = gen_ct_snr
    else:
        eff_n_turns = _resolve_dialogue_n_turns(data, domain=domain, seed=int(seed))
        cue_text = _extract_dialogue_cue_text(data)
        dlg_script = generate_dialogue_script(
            domain=domain,
            split=eff_split,
            seed=int(seed),
            language=language,
            n_turns=eff_n_turns,
            target_speaker=target_speaker,
            include_barge_in=include_barge_in,
            include_repair=bool(data.get("include_repair", True)),
            include_crosstalk=wants_crosstalk,
            hard_content_category=data.get("hard_content_category"),
            brief=cue_text or None,
        )
        turns = dlg_script.turns
        entities = dict(dlg_script.entities)
        if isinstance(data.get("entities"), Mapping):
            entities.update(data["entities"])
        crosstalk_text = str(data.get("crosstalk_text") or dlg_script.crosstalk_text)
        crosstalk_snr_db = ct_snr_hint if ct_snr_hint is not None else dlg_script.crosstalk_snr_db
        dialogue_flow = dlg_script.flow_id

    pre_codec_muts: list[dict[str, Any]] = []
    post_codec_muts: list[dict[str, Any]] = []
    promoted_crosstalk_records: list[dict[str, Any]] = []
    for m in mutation_dicts:
        op_name = str(m.get("op") or m.get("operator") or "").strip().lower()
        if crosstalk_text.strip() and (op_name == "call_center_crosstalk" or is_crosstalk_alias(op_name)):
            promoted_crosstalk_records.append(
                {
                    "operator": "call_center_crosstalk",
                    "requested_op": op_name,
                    "stage_position": "pre_codec",
                    "snr_db": float(crosstalk_snr_db if crosstalk_snr_db is not None else 10.0),
                    "synthesized_competing_speaker": True,
                }
            )
            continue
        if op_name in _PRE_CODEC_MUTATION_OPS:
            pre_codec_muts.append(m)
        else:
            post_codec_muts.append(m)

    dlg_res = synthesize_dialogue(
        turns,
        backend,
        target_speaker=target_speaker,
        speaker_channels=speaker_channels,
        speaker_rir_presets=speaker_rir_presets,
        target_sr=target_sr,
        expected_snr_db=expected_snr_db,
        soundscape=soundscape,
        crosstalk_text=crosstalk_text,
        crosstalk_snr_db=crosstalk_snr_db,
        background_clips=background_clips,
        pre_codec_mutations=pre_codec_muts,
        seed=int(seed),
        split=eff_split,
        lang=language,
        cache=cache,
        entities=entities,
    )

    out_pcm = dlg_res.mixed_pcm
    out_sr = dlg_res.sample_rate
    mut_records: list[dict[str, Any]] = [
        *list(dlg_res.metadata.get("pre_codec_mutations") or ()),
        *promoted_crosstalk_records,
    ]
    if post_codec_muts:
        out_pcm, out_sr, post_records = apply_acoustic_mutations(
            out_pcm,
            sample_rate=out_sr,
            mutations=post_codec_muts,
            seed=int(seed) + len(pre_codec_muts) * 17,
            background_clips=background_clips,
        )
        for rec in post_records:
            rec["stage_position"] = "post_codec"
        mut_records.extend(post_records)
    from ...harness.corpora.render import encode_pcm16_wav  # noqa: PLC0415

    wav_bytes = encode_pcm16_wav(out_pcm, out_sr) if post_codec_muts else dlg_res.wav_bytes
    clipping_active = any(r.get("operator") == "clipping_distortion" for r in mut_records)
    raw_overlap_band = data.get("expected_overlap_band")
    expected_overlap_band: tuple[float, float] | None = None
    if isinstance(raw_overlap_band, Sequence) and not isinstance(raw_overlap_band, (str, bytes)) and len(raw_overlap_band) == 2:
        expected_overlap_band = (float(raw_overlap_band[0]), float(raw_overlap_band[1]))

    # When both soundscape noise and competing-speaker crosstalk are mixed into noise_stem,
    # their combined power sets the expected voiced SNR for audio_critic verification.
    ct_expected_snr = dlg_res.metadata.get("expected_crosstalk_snr_db")
    if ct_expected_snr is not None and expected_snr_db is not None:
        critic_expected_snr_db: float | None = -10.0 * math.log10(
            10.0 ** (-float(expected_snr_db) / 10.0) + 10.0 ** (-float(ct_expected_snr) / 10.0)
        )
    elif ct_expected_snr is not None:
        critic_expected_snr_db = float(ct_expected_snr)
    else:
        critic_expected_snr_db = expected_snr_db

    critic_gate = run_audio_critic(
        out_pcm,
        out_sr,
        clean_stem=dlg_res.clean_target_stem if not post_codec_muts else None,
        noise_stem=dlg_res.noise_stem if not post_codec_muts else None,
        expected_snr_db=critic_expected_snr_db if not post_codec_muts else None,
        is_dialogue=True,
        clipping_mutation_active=clipping_active,
        expected_overlap_band=expected_overlap_band,
        speaker_stems=list(dlg_res.speaker_stems.values()),
    )

    corpus_lang = _normalize_corpus_language(language)
    explicit_verifier = str(data.get("verifier_id") or "").strip()
    entity_extraction_flag = data.get("entity_extraction")
    if explicit_verifier:
        verifier_id = explicit_verifier
    elif entities and (entity_extraction_flag is not False):
        verifier_id = "spoken_entities.v1"
    else:
        verifier_id = "asr_error_rate.v1"

    verifiers_list = _build_verifiers_list(verifier_id, has_entities=bool(entities))

    raw_custom_prompt = str(data.get("prompt") or "").strip()
    has_crosstalk_active = bool(crosstalk_text and crosstalk_text.strip())
    is_multi_speaker_dialogue = (
        int(dlg_res.metadata.get("speaker_count", 1)) > 1
        or has_crosstalk_active
    )
    if verifier_id == "spoken_entities.v1" and entities:
        base_for_entities = raw_custom_prompt
        if has_crosstalk_active:
            base_for_entities = _ensure_crosstalk_focus_prompt(
                base_for_entities
                or (
                    f"Transcribe only the {target_speaker}'s spoken turns verbatim and extract "
                    f"the {target_speaker}'s spoken entities."
                )
            )
        prompt = _ensure_spoken_entities_prompt(
            base_for_entities,
            sorted(entities.keys()),
            target_speaker=target_speaker,
            is_dialogue=is_multi_speaker_dialogue,
        )
    elif raw_custom_prompt:
        prompt = (
            _ensure_target_speaker_scope(
                raw_custom_prompt, target_speaker, include_entities=False
            )
            if is_multi_speaker_dialogue
            else raw_custom_prompt
        )
        if has_crosstalk_active:
            prompt = _ensure_crosstalk_focus_prompt(prompt)
    elif is_multi_speaker_dialogue:
        prompt = _default_dialogue_asr_prompt(target_speaker)
        if has_crosstalk_active:
            prompt = _ensure_crosstalk_focus_prompt(prompt)
    else:
        prompt = DEFAULT_ASR_PROMPT

    silence_ratio = compute_silence_ratio(out_pcm, out_sr)
    ground_truth: dict[str, Any] = {
        **dlg_res.ground_truth,
        "entities": dict(entities),
        "spoken_entities": dict(entities),
        "error_unit": error_unit_for(corpus_lang),
        "verifier_id": verifier_id,
        "verifiers": verifiers_list,
        "mutations_applied": mut_records,
    }
    vc_for_gt = _extract_verifier_config_for_gt(data)
    if vc_for_gt:
        ground_truth["verifier_config"] = vc_for_gt
    digest = compute_materialization_digest(
        media_kind="audio",
        media_mime="audio/wav",
        media_bytes=wav_bytes,
        sample_rate=out_sr,
        ground_truth=ground_truth,
        prompt=prompt,
        verifier_id=verifier_id,
    )
    return MaterializationResult(
        media_kind="audio",
        media_mime="audio/wav",
        media_bytes=wav_bytes,
        sample_rate=out_sr,
        ground_truth=ground_truth,
        prompt=prompt,
        verifier_id=verifier_id,
        quality={
            "passed": critic_gate.passed,
            "gate_results": [
                {
                    "gate": "audio_critic",
                    "passed": critic_gate.passed,
                    "reason": critic_gate.reason,
                    "metrics": dict(critic_gate.metrics),
                }
            ],
        },
        digest=digest,
        metadata={
            **dlg_res.metadata,
            "domain": domain,
            "language": corpus_lang,
            "acoustic_profile": profile,
            "acoustic_preset": acoustic_preset,
            "dialogue_flow": dialogue_flow,
            "tts_backend": backend.name,
            "tts_license_spdx": backend.license_spdx,
            "silence_ratio": round(silence_ratio, 4),
            "seed": int(seed),
            "mode": "dialogue",
        },
    )


def materialize_utterance(
    spec: UtteranceMaterializationSpec | Mapping[str, Any],
    *,
    seed: int,
    split: str = "train",
    tts_backend: TtsBackend | None = None,
    cache_dir: str | Path | None = None,
    background_clips: Sequence[np.ndarray] = (),
) -> MaterializationResult:
    """Materialize a single Speech/ASR utterance (or multi-speaker dialogue spec) into WAV bytes, exact GT, quality, and digest."""
    if _is_dialogue_spec(spec):
        return materialize_dialogue(
            spec,
            seed=seed,
            split=split,
            tts_backend=tts_backend,
            cache_dir=cache_dir,
            background_clips=background_clips,
        )

    raw_data = _spec_to_mapping(spec)
    hard_content_cat = _spec_get(spec, "hard_content_category")
    explicit_entities = _spec_get(spec, "entities")
    entity_extraction_flag = _spec_get(spec, "entity_extraction")
    explicit_verifier = str(_spec_get(spec, "verifier_id") or "").strip()
    telephony_flag = bool(_spec_get(spec, "telephony", False))
    strict_tts = bool(_spec_get(spec, "strict_tts", False))
    prefer_backend = _spec_get(spec, "prefer_tts_backend")

    # Strip dialogue/extended keys before validating against UtteranceMaterializationSpec (extra="forbid")
    if isinstance(spec, UtteranceMaterializationSpec):
        parsed = spec
        language_explicit = "language" in spec.model_fields_set
    else:
        allowed_fields = set(UtteranceMaterializationSpec.model_fields.keys()) | {"perturb_profile"}
        core_mapping = {k: v for k, v in raw_data.items() if k in allowed_fields}
        parsed = UtteranceMaterializationSpec.model_validate(core_mapping)
        language_explicit = "language" in raw_data and bool(str(raw_data.get("language") or "").strip())

    eff_split = str(split or "train").strip().lower() or "train"
    if eff_split in ("val", "dev"):
        eff_split = "validation"

    eff_lang_input = resolve_speech_language(
        parsed.domain,
        parsed.language,
        language_explicit=language_explicit,
    )

    profile, profile_extra_overrides = _resolve_speech_acoustic_profile(parsed.acoustic_profile or "clean")
    if not profile:
        profile = "clean"
    if profile not in SYNTH_ACOUSTIC_PROFILES:
        raise ValueError(
            f"Unknown speech acoustic_profile {parsed.acoustic_profile!r}; "
            f"expected one of {tuple(SYNTH_ACOUSTIC_PROFILES)}"
        )

    acoustic_overrides: dict[str, Any] | None = (
        dict(profile_extra_overrides) if profile_extra_overrides is not None else None
    )
    if telephony_flag and SYNTH_ACOUSTIC_PROFILES[profile].get("codec") is None:
        acoustic_overrides = {
            **(acoustic_overrides or {}),
            "bandpass": (300.0, 3400.0),
            "codec": "g711_ulaw",
            "codec_sr": 8000,
            "packet_loss_avg": 0.012,
            "packet_loss_burst_ms": 80.0,
            "rir_preset": "car_cabin" if profile == "noisy_street" else "call_center_hall",
        }

    backend = (
        tts_backend
        if tts_backend is not None
        else resolve_tts_backend(
            parsed.tts_backend,
            cache_dir=cache_dir,
            lang=eff_lang_input,
            prefer=str(prefer_backend) if prefer_backend else None,
            strict=strict_tts,
        )
    )
    backend_name = check_tts_provider_allowed(backend.name)
    if parsed.tts_backend != "auto" and backend_name != parsed.tts_backend:
        raise ValueError(
            f"TTS backend mismatch: spec.tts_backend={parsed.tts_backend!r} "
            f"does not match resolved backend name={backend.name!r}"
        )
    cache = TtsDiskCache(cache_dir) if cache_dir is not None else None
    eff_policy = render_policy_for_profile(profile)
    target_sr = int(parsed.target_sample_rate) if parsed.target_sample_rate is not None else eff_policy.audio_sample_rate
    mutation_dicts = [m.to_op_dict() for m in parsed.mutations]
    wants_crosstalk, ct_snr_hint = _spec_requests_crosstalk(raw_data, mutation_dicts)
    normalized_mutations = _normalize_single_utterance_mutations(mutation_dicts)
    is_authored = bool((parsed.text and parsed.text.strip()) or (parsed.written_form and parsed.written_form.strip()))
    attempts = 1 if is_authored else max(1, int(parsed.max_retries) + 1)

    last_result: MaterializationResult | None = None
    for attempt in range(attempts):
        attempt_seed = int(seed) + attempt
        if not is_authored and isinstance(hard_content_cat, str) and hard_content_cat.strip():
            resolved_cat = resolve_hard_content_category(hard_content_cat, seed=attempt_seed)
            script = generate_hard_spoken_script(
                category=resolved_cat,
                split=eff_split,
                seed=attempt_seed,
                language=eff_lang_input,
                domain=parsed.domain,
            )
        elif not is_authored and wants_crosstalk:
            script = generate_hard_spoken_script(
                category="crosstalk_trap",
                split=eff_split,
                seed=attempt_seed,
                language=eff_lang_input,
                domain=parsed.domain,
            )
        else:
            spec_for_script = {
                **parsed.model_dump(mode="python"),
                "language": eff_lang_input,
            }
            if isinstance(explicit_entities, Mapping) and explicit_entities:
                spec_for_script["entities"] = dict(explicit_entities)
            script = from_scenario_spec(spec_for_script, split=eff_split, seed=attempt_seed)

        synth_text = script.tts_text.strip() or script.spoken_form
        if parsed.voice and parsed.voice.strip():
            voice_id = parsed.voice.strip()
            eff_lang = (
                "hi"
                if backend.name == "cartesia" and script.language.lower().startswith(("hi", "hinglish"))
                else resolve_script_gated_lang(synth_text, script.language)
            )
        else:
            voice_id, eff_lang = select_script_gated_voice(
                backend,
                synth_text,
                lang=script.language,
                split=eff_split,
                seed=attempt_seed,
            )
        synth_meta = backend.synthesis_metadata(voice_id, eff_lang)
        try:
            pcm, sr = _synthesize_with_optional_cache(
                backend,
                cache,
                text=synth_text,
                voice=voice_id,
                lang=eff_lang,
                seed=attempt_seed,
            )
        except OutOfLexiconError as exc:
            gate_results = [
                {
                    "gate": "tts_lexicon",
                    "passed": False,
                    "reason": "out_of_lexicon",
                    "metrics": {"detail": str(exc)},
                }
            ]
            gt_err = {
                "written_form": script.written_form,
                "spoken_form": script.spoken_form,
                "verifier_id": "asr_error_rate.v1",
                "mutations_applied": [],
            }
            prompt_err = parsed.prompt if parsed.prompt else DEFAULT_ASR_PROMPT
            last_result = MaterializationResult(
                media_kind="audio",
                media_mime="audio/wav",
                media_bytes=b"",
                sample_rate=target_sr,
                ground_truth=gt_err,
                prompt=prompt_err,
                verifier_id="asr_error_rate.v1",
                quality={"passed": False, "gate_results": gate_results},
                digest=compute_materialization_digest(
                    media_kind="audio",
                    media_mime="audio/wav",
                    media_bytes=b"",
                    sample_rate=target_sr,
                    ground_truth=gt_err,
                    prompt=prompt_err,
                    verifier_id="asr_error_rate.v1",
                ),
                metadata={
                    "domain": script.domain,
                    "language": _normalize_corpus_language(script.language),
                    "script": script.script,
                    "voice": voice_id,
                    "tts_backend": backend.name,
                    "tts_voice_id": voice_id,
                    "tts_model_id": synth_meta.get("model_id", ""),
                    "tts_language": synth_meta.get("language", eff_lang),
                    "speaker_count": 1,
                    "seed": attempt_seed,
                },
            )
            continue

        raw_pcm = np.asarray(pcm, dtype=np.float32).reshape(-1)
        eff_bg_clips: list[np.ndarray] = list(background_clips)
        eff_mutations = list(normalized_mutations)
        eff_ct_text = script.crosstalk_text
        eff_ct_snr = ct_snr_hint if ct_snr_hint is not None else script.crosstalk_snr_db
        if wants_crosstalk and not eff_ct_text:
            eff_ct_text, gen_ct_snr = build_conflicting_crosstalk(
                entities=script.entities,
                seed=attempt_seed,
                language=script.language,
            )
            if eff_ct_snr is None:
                eff_ct_snr = gen_ct_snr
        if eff_ct_text:
            ct_voice, ct_lang = select_script_gated_voice(
                backend,
                eff_ct_text,
                lang=script.language,
                split=eff_split,
                seed=attempt_seed + 777,
                exclude_voices={voice_id} if voice_id else None,
            )
            ct_pcm, _ct_sr = _synthesize_with_optional_cache(
                backend,
                cache,
                text=eff_ct_text,
                voice=ct_voice,
                lang=ct_lang,
                seed=attempt_seed + 777,
            )
            eff_bg_clips = [np.asarray(ct_pcm, dtype=np.float32).reshape(-1), *eff_bg_clips]
            if not any(str(m.get("op") or "").lower() == "call_center_crosstalk" for m in eff_mutations):
                eff_mutations.append(
                    {"op": "call_center_crosstalk", "snr_db": max(10.0, float(eff_ct_snr or 10.0))}
                )

        # Ensure babble/crosstalk profiles work on single-utterance materialization even when no peer pool is supplied.
        needs_bg = (
            SYNTH_ACOUSTIC_PROFILES[profile].get("babble_snr_db") is not None
            or any(str(m.get("op") or "").lower() == "call_center_crosstalk" for m in eff_mutations)
        )
        if not eff_bg_clips and needs_bg and raw_pcm.size > 0:
            eff_bg_clips.append(
                pitch_shift(raw_pcm, sample_rate=int(sr), semitones=2.5, seed=attempt_seed + 61)
            )

        processed, gate = process_speech_audio(
            raw_pcm,
            src_sr=int(sr),
            profile=profile,
            target_sr=target_sr,
            seed=attempt_seed,
            background_clips=eff_bg_clips,
            overrides=acoustic_overrides,
            mutations=eff_mutations,
            phoneme_estimate=script.phoneme_estimate,
            policy=eff_policy,
        )
        applied_muts = list(processed.stanza.get("mutations") or ())
        clipping_active = any(r.get("operator") == "clipping_distortion" for r in applied_muts)
        whisper_active = profile == "whisper_low_snr" or any(
            r.get("operator") == "whisper_low_snr" for r in applied_muts
        )
        critic_gate = run_audio_critic(
            processed.pcm,
            processed.sample_rate,
            is_dialogue=False,
            clipping_mutation_active=clipping_active,
            allow_short_single=True,
            allow_dense_single=True,
            whisper_active=whisper_active,
        )
        overall_passed = bool(gate.passed and critic_gate.passed)
        gate_results = [
            {
                "gate": "audio_quality",
                "passed": gate.passed,
                "reason": gate.reason,
                "metrics": dict(gate.metrics),
            },
            {
                "gate": "audio_critic",
                "passed": critic_gate.passed,
                "reason": critic_gate.reason,
                "metrics": dict(critic_gate.metrics),
            },
        ]
        corpus_lang = _normalize_corpus_language(script.language)
        merged_entities: dict[str, Any] = dict(script.entities)
        if isinstance(explicit_entities, Mapping) and explicit_entities:
            merged_entities.update(explicit_entities)

        if explicit_verifier:
            verifier_id = explicit_verifier
        elif merged_entities and (entity_extraction_flag is not False):
            verifier_id = "spoken_entities.v1"
        else:
            verifier_id = "asr_error_rate.v1"

        verifiers_list = _build_verifiers_list(verifier_id, has_entities=bool(merged_entities))

        raw_custom_prompt = str(parsed.prompt or "").strip()
        has_crosstalk_trap = bool(script.crosstalk_text and script.crosstalk_text.strip()) or any(
            str(m.get("operator") or "").lower() == "call_center_crosstalk" for m in applied_muts
        )
        if verifier_id == "spoken_entities.v1" and merged_entities:
            base_for_entities = raw_custom_prompt
            if has_crosstalk_trap:
                base_for_entities = _ensure_crosstalk_focus_prompt(
                    base_for_entities
                    or "Transcribe the spoken audio verbatim and extract the spoken entities."
                )
            prompt = _ensure_spoken_entities_prompt(
                base_for_entities,
                sorted(merged_entities.keys()),
                is_dialogue=False,
            )
        else:
            prompt = raw_custom_prompt or DEFAULT_ASR_PROMPT
            if has_crosstalk_trap:
                prompt = _ensure_crosstalk_focus_prompt(prompt)
        ground_truth: dict[str, Any] = {
            "written_form": script.written_form,
            "spoken_form": script.spoken_form,
            "reference": script.spoken_form,
            "error_unit": error_unit_for(corpus_lang),
            "verifier_id": verifier_id,
            "verifiers": verifiers_list,
            "mutations_applied": applied_muts,
        }
        vc_for_gt = _extract_verifier_config_for_gt(raw_data)
        if vc_for_gt:
            ground_truth["verifier_config"] = vc_for_gt
        if script.romanized_form:
            ground_truth["romanized_form"] = script.romanized_form
        if merged_entities:
            ground_truth["entities"] = dict(merged_entities)
            ground_truth["spoken_entities"] = dict(merged_entities)
        digest = compute_materialization_digest(
            media_kind="audio",
            media_mime="audio/wav",
            media_bytes=processed.wav_bytes,
            sample_rate=processed.sample_rate,
            ground_truth=ground_truth,
            prompt=prompt,
            verifier_id=verifier_id,
        )
        res = MaterializationResult(
            media_kind="audio",
            media_mime="audio/wav",
            media_bytes=processed.wav_bytes,
            sample_rate=processed.sample_rate,
            ground_truth=ground_truth,
            prompt=prompt,
            verifier_id=verifier_id,
            quality={"passed": overall_passed, "gate_results": gate_results},
            digest=digest,
            metadata={
                "domain": script.domain,
                "language": corpus_lang,
                "script": script.script,
                "voice": voice_id,
                "acoustic_profile": profile,
                "acoustic_stanza": processed.stanza,
                "duration_s": round(processed.duration_s, 4),
                "has_crosstalk": has_crosstalk_trap,
                "overlap_ratio": 0.0,
                "silence_ratio": round(float(processed.metrics.get("silence_ratio", 0.0)), 4),
                "speaker_count": 1,
                "code_switched": script.code_switched,
                "tts_backend": backend.name,
                "tts_voice_id": voice_id,
                "tts_model_id": synth_meta.get("model_id", ""),
                "tts_language": synth_meta.get("language", eff_lang),
                "tts_license_spdx": backend.license_spdx,
                "seed": attempt_seed,
                "attempt": attempt,
            },
        )
        last_result = res
        if overall_passed:
            return res

    assert last_result is not None
    return last_result


materialize_speech = materialize_utterance


__all__ = [
    "DEFAULT_ASR_PROMPT",
    "SPEECH_FACTORY_VERSION",
    "build_speech_corpus",
    "generate_speech_rows",
    "materialize_dialogue",
    "materialize_speech",
    "materialize_utterance",
]
