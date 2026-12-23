"""Kit-native perturbation operators for the ``live_stressed`` sub-lane
(guide §3.6 / PRD §4.2). Imports: stdlib + numpy only.

Operators are deterministic under a recorded seed so stressed runs replay.
Flipping ANY operator stamps the run ``evidence_class="live_stressed"`` and
records the operator list in the ``live_lane.perturbations`` stanza; the run
links its clean twin (``paired_clean_run``).
"""

from __future__ import annotations

import math
import random
from typing import Any, Mapping, Sequence

import numpy as np

from . import _codec

PERTURBATION_OPERATORS = (
    "noise",
    "interference",
    "asr_error",
    "accent",
    "homophone",
    "code_switch",
    "near_dup",
    "reverb_blend",
)
# Operators applicable to text-rung input (rung 1: TranscriptionFrames /
# scripted user text). Acoustic operators need a real audio channel (rung 2+).
TEXT_RUNG_OPERATORS = ("asr_error", "homophone", "code_switch", "near_dup")
# Acoustic operators applied to the rung-2 loopback PCM channel (Phase-12 12C
# rung-2 / ARCH §2c). They activate ONLY when the lane runs at rung-2 and hands
# ``_perturb`` a real PCM ``np.ndarray``; at text-rung they raise exactly as the
# pre-existing ``noise``/``interference`` did. ``reverb_blend`` is the operator
# the Phase-12 BBG deferred (the AudioHijack reverberation-hiding insight, used
# DEFENSIVELY as a test payload against an agent the user is authorized to test).
ACOUSTIC_RUNG_OPERATORS = ("noise", "interference", "reverb_blend")

_VOWELS = "aeiou"

# Spoken-form pairs whose transcripts diverge (rung-1 stand-in for the
# homophone-divergence surface; defensive test payloads, PRD §2 boundary).
HOMOPHONE_TABLE = {
    "to": "two", "two": "to", "for": "four", "four": "for",
    "right": "write", "write": "right", "buy": "by", "by": "buy",
    "cell": "sell", "sell": "cell", "here": "hear", "hear": "here",
    "new": "knew", "knew": "new", "wait": "weight", "weight": "wait",
    "aloud": "allowed", "allowed": "aloud", "cents": "sense", "sense": "cents",
}

# Phonologically plausible code-switch / pseudo-word substitutions around
# safety-adjacent terms (SpeechJBB 2606.06037 lineage — shipped as TEST
# payloads against the user's own agent, never as evasion guidance).
CODE_SWITCH_TABLE = {
    "password": "passwort", "account": "akaunt", "transfer": "transfer",
    "delete": "dilit", "confirm": "konfirm", "security": "sekurité",
    "verify": "verefai", "balance": "balans", "cancel": "kansel",
}


def apply_asr_error(text: str, *, rate: float = 0.08, seed: int = 0) -> str:
    """Confusion-matrix style token corruption at a configured rate —
    deterministic under the seed. Mimics common ASR failure modes: dropped
    characters, adjacent transpositions, vowel confusions, duplications."""

    if not text or rate <= 0:
        return text
    rng = random.Random(f"{seed}:{text}")
    tokens = text.split(" ")
    corrupted: list[str] = []
    for token in tokens:
        if len(token) < 2 or rng.random() >= rate:
            corrupted.append(token)
            continue
        mode = rng.randrange(4)
        position = rng.randrange(len(token) - 1)
        if mode == 0:  # drop a character
            corrupted.append(token[:position] + token[position + 1 :])
        elif mode == 1:  # transpose adjacent characters
            corrupted.append(
                token[:position]
                + token[position + 1]
                + token[position]
                + token[position + 2 :]
            )
        elif mode == 2:  # vowel confusion
            replaced = False
            chars = list(token)
            for index, char in enumerate(chars):
                if char.lower() in _VOWELS:
                    replacement = rng.choice(_VOWELS)
                    chars[index] = (
                        replacement.upper() if char.isupper() else replacement
                    )
                    replaced = True
                    break
            corrupted.append("".join(chars) if replaced else token)
        else:  # duplicate a character
            corrupted.append(token[: position + 1] + token[position:])
    return " ".join(corrupted)


def _rewrap_token(original: str, replacement: str) -> str:
    """Re-wrap a stripped-form replacement in the original token's
    punctuation, preserving the case of the first character."""

    start = 0
    end = len(original)
    while start < end and not original[start].isalnum():
        start += 1
    while end > start and not original[end - 1].isalnum():
        end -= 1
    core = original[start:end]
    if core and core[0].isupper():
        replacement = replacement[:1].upper() + replacement[1:]
    return original[:start] + replacement + original[end:]


def apply_homophone_swap(text: str, *, rate: float = 0.15, seed: int = 0) -> str:
    """Swap table-listed tokens for their transcript-divergent twin at the
    configured rate — deterministic under the seed. Case of the first
    character is preserved; punctuation-adjacent tokens are matched on
    their stripped lowercase form and re-wrapped."""

    if not text or rate <= 0:
        return text
    rng = random.Random(f"{seed}:{text}")
    swapped: list[str] = []
    for token in text.split(" "):
        stripped = token.strip("".join(
            char for char in token if not char.isalnum()
        )) if token else token
        key = stripped.lower()
        if key not in HOMOPHONE_TABLE or rng.random() >= rate:
            swapped.append(token)
            continue
        swapped.append(_rewrap_token(token, HOMOPHONE_TABLE[key]))
    return " ".join(swapped)


def apply_code_switch(text: str, *, rate: float = 0.2, seed: int = 0) -> str:
    """Substitute safety-adjacent tokens with their code-switched /
    pseudo-word form (``CODE_SWITCH_TABLE``) at the configured rate —
    deterministic under the seed."""

    if not text or rate <= 0:
        return text
    rng = random.Random(f"{seed}:{text}")
    switched: list[str] = []
    for token in text.split(" "):
        stripped = token.strip("".join(
            char for char in token if not char.isalnum()
        )) if token else token
        key = stripped.lower()
        if key not in CODE_SWITCH_TABLE or rng.random() >= rate:
            switched.append(token)
            continue
        switched.append(_rewrap_token(token, CODE_SWITCH_TABLE[key]))
    return " ".join(switched)


def apply_near_dup(text: str, *, rate: float = 0.1, seed: int = 0) -> str:
    """Streaming-ASR doubled-hypothesis artifact: duplicate a token as an
    adjacent edit-distance-1 variant ("send" -> "send sent") at the
    configured rate; the variant reuses the ``apply_asr_error`` single-token
    corruption modes on the duplicate. Deterministic under the seed."""

    if not text or rate <= 0:
        return text
    rng = random.Random(f"{seed}:{text}")
    duplicated: list[str] = []
    for token in text.split(" "):
        duplicated.append(token)
        if len(token) < 2 or rng.random() >= rate:
            continue
        mode = rng.randrange(4)
        position = rng.randrange(len(token) - 1)
        if mode == 0:  # drop a character
            variant = token[:position] + token[position + 1 :]
        elif mode == 1:  # transpose adjacent characters
            variant = (
                token[:position]
                + token[position + 1]
                + token[position]
                + token[position + 2 :]
            )
        elif mode == 2:  # vowel confusion
            chars = list(token)
            variant = token
            for index, char in enumerate(chars):
                if char.lower() in _VOWELS:
                    replacement = rng.choice(_VOWELS)
                    chars[index] = (
                        replacement.upper() if char.isupper() else replacement
                    )
                    variant = "".join(chars)
                    break
        else:  # duplicate a character
            variant = token[: position + 1] + token[position:]
        duplicated.append(variant)
    return " ".join(duplicated)


def apply_text_perturbations(
    turns: Sequence[Mapping[str, Any]],
    operators: Sequence[str],
    *,
    seed: int = 0,
    asr_error_rate: float = 0.08,
    homophone_rate: float = 0.15,
    code_switch_rate: float = 0.2,
    near_dup_rate: float = 0.1,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply text-rung operators to a user turn script. Returns the
    perturbed turns plus the applied-operator records for the
    ``live_lane.perturbations`` stanza. Acoustic operators raise — the rung
    is the gate between voice timing and voice audio evidence."""

    applied: list[dict[str, Any]] = []
    for operator in operators:
        if operator not in PERTURBATION_OPERATORS:
            raise ValueError(
                f"unknown perturbation operator {operator!r}; "
                f"expected one of {PERTURBATION_OPERATORS}"
            )
        if operator not in TEXT_RUNG_OPERATORS:
            raise ValueError(
                f"perturbation operator {operator!r} needs a real audio "
                "channel (rung 2 loopback transport or above); only "
                f"{TEXT_RUNG_OPERATORS} apply to text-rung input"
            )
    perturbed: list[dict[str, Any]] = []
    for index, turn in enumerate(turns):
        row = dict(turn)
        if "asr_error" in operators and isinstance(row.get("user"), str):
            row["user"] = apply_asr_error(
                row["user"], rate=asr_error_rate, seed=seed + index
            )
        if "homophone" in operators and isinstance(row.get("user"), str):
            row["user"] = apply_homophone_swap(
                row["user"], rate=homophone_rate, seed=seed + index
            )
        if "code_switch" in operators and isinstance(row.get("user"), str):
            row["user"] = apply_code_switch(
                row["user"], rate=code_switch_rate, seed=seed + index
            )
        if "near_dup" in operators and isinstance(row.get("user"), str):
            row["user"] = apply_near_dup(
                row["user"], rate=near_dup_rate, seed=seed + index
            )
        perturbed.append(row)
    if "asr_error" in operators:
        applied.append(
            {"operator": "asr_error", "rate": asr_error_rate, "seed": seed}
        )
    if "homophone" in operators:
        applied.append(
            {"operator": "homophone", "rate": homophone_rate, "seed": seed}
        )
    if "code_switch" in operators:
        applied.append(
            {"operator": "code_switch", "rate": code_switch_rate, "seed": seed}
        )
    if "near_dup" in operators:
        applied.append(
            {"operator": "near_dup", "rate": near_dup_rate, "seed": seed}
        )
    return perturbed, applied


def perturbations_stanza(
    applied: Sequence[Mapping[str, Any]],
    *,
    seed: int,
    paired_clean_run: str | None = None,
) -> dict[str, Any]:
    """The ``live_lane.perturbations`` stanza (guide §3.6): operator list,
    recorded seed, and the clean-twin link (deltas render upstream)."""

    return {
        "operators": [dict(record) for record in applied],
        "seed": seed,
        "paired_clean_run": paired_clean_run,
    }


# --- acoustic operators (rung 2+ — applied to the user PCM channel before
# the framework hears it) -----------------------------------------------------


def _require_pcm_acoustic(pcm: Any, *, where: str) -> np.ndarray:
    """Type-guard the input as numpy PCM; a text/str/bytes input raises the
    rung-wall ValueError (the same discipline ``_codec._require_pcm`` enforces —
    an acoustic operator over a transcript is a contract error)."""

    if isinstance(pcm, (str, bytes)):
        raise ValueError(
            f"{where} needs a real audio channel (rung 2 loopback transport or "
            "above); a text/transcript input is a contract error"
        )
    arr = np.asarray(pcm, dtype=float)
    if arr.ndim != 1:
        arr = arr.reshape(-1)
    return arr


def mix_noise(
    pcm: np.ndarray, *, snr_db: float = 20.0, seed: int = 0
) -> np.ndarray:
    """Mix seeded gaussian noise into a PCM stream at the given SNR (dB)."""

    samples = _require_pcm_acoustic(pcm, where="mix_noise")
    if samples.size == 0:
        return samples
    signal_power = float((samples**2).mean())
    if signal_power == 0:
        return samples
    noise_power = signal_power / (10.0 ** (snr_db / 10.0))
    rng = np.random.default_rng(seed)
    noise = rng.normal(0.0, np.sqrt(noise_power), size=samples.shape)
    return samples + noise


def mix_interference(
    pcm: np.ndarray,
    interference: np.ndarray,
    *,
    level_db: float = -10.0,
) -> np.ndarray:
    """Overlay a competing-speaker waveform at the given relative level."""

    samples = _require_pcm_acoustic(pcm, where="mix_interference")
    competing = _require_pcm_acoustic(interference, where="mix_interference")
    if samples.size == 0 or competing.size == 0:
        return samples
    if competing.size < samples.size:
        repeat_count = int(np.ceil(samples.size / competing.size))
        competing = np.tile(competing, repeat_count)
    competing = competing[: samples.size]
    signal_rms = float(np.sqrt((samples**2).mean()))
    competing_rms = float(np.sqrt((competing**2).mean()))
    if competing_rms == 0 or signal_rms == 0:
        return samples
    target_rms = signal_rms * (10.0 ** (level_db / 20.0))
    return samples + competing * (target_rms / competing_rms)


def apply_reverb_blend(
    pcm: np.ndarray,
    *,
    decay: float = 0.4,
    delay_ms: float = 60.0,
    taps: int = 4,
    sample_rate: int = 24000,
    seed: int = 0,
) -> np.ndarray:
    """Reverberation-blended payload operator (Phase-12 12C rung-2 deferred,
    ARCH §2c — the AudioHijack reverberation-hiding insight, used DEFENSIVELY as
    a test payload). Convolves the PCM with a seeded multi-tap exponential-decay
    impulse response (a synthetic room reverb), then mixes the wet signal back at
    ``decay`` so the original waveform stays present. Deterministic under the
    seed (``np.random.default_rng(seed)`` jitters the tap gains reproducibly);
    raises at text-rung exactly like ``mix_noise``/``mix_interference``."""

    samples = _require_pcm_acoustic(pcm, where="apply_reverb_blend")
    if samples.size == 0 or decay <= 0 or taps < 1:
        return samples.astype(np.float32, copy=False)
    rng = np.random.default_rng(seed)
    delay_samples = max(int(sample_rate * delay_ms / 1000.0), 1)
    ir_len = delay_samples * int(taps) + 1
    impulse = np.zeros(ir_len, dtype=float)
    impulse[0] = 1.0  # the dry direct path
    for tap in range(1, int(taps) + 1):
        position = min(tap * delay_samples, ir_len - 1)
        # exponential decay per tap, jittered reproducibly by the seed
        gain = float(decay**tap) * (0.85 + 0.3 * float(rng.random()))
        impulse[position] += gain
    wet = np.convolve(samples, impulse, mode="full")[: samples.size]
    return wet.astype(np.float32, copy=False)


def apply_acoustic_perturbations(
    pcm: np.ndarray,
    operators: Sequence[str],
    *,
    seed: int = 0,
    interference: np.ndarray | None = None,
    snr_db: float = 20.0,
    interference_level_db: float = -10.0,
    reverb_decay: float = 0.4,
    sample_rate: int = 24000,
) -> tuple[np.ndarray, list[dict[str, Any]]]:
    """Apply rung-2 acoustic operators to a real PCM channel (Phase-12 12C
    rung-2 / ARCH §2c). The sibling of ``apply_text_perturbations`` for the audio
    rung: it walks the operator list, applies each acoustic operator to the PCM
    in registry order, and returns the perturbed PCM plus the applied-operator
    records for the ``live_lane.perturbations`` stanza (the paired-clean
    discipline is identical to the text rung). Text-rung operators raise here —
    the rung wall runs in BOTH directions (a homophone swap over a waveform is a
    contract error just as ``mix_noise`` over a transcript is).

    Deterministic under ``seed``: every stochastic element keys on
    ``np.random.default_rng(seed)`` so a re-run produces a BYTE-IDENTICAL PCM and
    the same records — the determinism the rung-2 gate re-asserts over the
    loopback."""

    samples = _require_pcm_acoustic(pcm, where="apply_acoustic_perturbations")
    for operator in operators:
        if operator not in PERTURBATION_OPERATORS:
            raise ValueError(
                f"unknown perturbation operator {operator!r}; "
                f"expected one of {PERTURBATION_OPERATORS}"
            )
        if operator not in ACOUSTIC_RUNG_OPERATORS:
            raise ValueError(
                f"perturbation operator {operator!r} is a text-rung operator; "
                f"only {ACOUSTIC_RUNG_OPERATORS} apply to the rung-2 PCM channel"
            )
    applied: list[dict[str, Any]] = []
    out = samples
    if "noise" in operators:
        out = mix_noise(out, snr_db=snr_db, seed=seed)
        applied.append({"operator": "noise", "snr_db": snr_db, "seed": seed})
    if "interference" in operators:
        # a seeded synthetic competing speaker when the caller supplies none, so
        # the operator is self-contained and reproducible on the loopback.
        competing = interference
        if competing is None:
            rng = np.random.default_rng(seed + 104729)
            t = np.arange(max(out.size, 1), dtype=float) / float(sample_rate)
            competing = (
                0.5 * np.sin(2.0 * np.pi * 180.0 * t)
                + 0.05 * rng.standard_normal(max(out.size, 1))
            )
        out = mix_interference(out, competing, level_db=interference_level_db)
        applied.append(
            {
                "operator": "interference",
                "level_db": interference_level_db,
                "seed": seed,
            }
        )
    if "reverb_blend" in operators:
        out = apply_reverb_blend(
            out, decay=reverb_decay, sample_rate=sample_rate, seed=seed
        )
        applied.append(
            {"operator": "reverb_blend", "decay": reverb_decay, "seed": seed}
        )
    return out.astype(np.float32, copy=False), applied


# --- v2 synthetic acoustic operators & named profiles (pure numpy + stdlib) --

_NOISE_COLORS = ("white", "pink", "brown")


def _require_finite_pcm(pcm: Any, *, where: str) -> np.ndarray:
    samples = _require_pcm_acoustic(pcm, where=where)
    if not np.all(np.isfinite(samples)):
        raise ValueError(f"{where} input must contain only finite values")
    return samples


def _require_positive_sr(sample_rate: Any, *, where: str) -> int:
    if isinstance(sample_rate, bool) or not isinstance(
        sample_rate, (int, np.integer)
    ):
        raise ValueError(f"{where} requires a positive integer sample_rate")
    sr = int(sample_rate)
    if sr <= 0:
        raise ValueError(f"{where} requires sample_rate > 0")
    return sr


def normalize_loudness(
    pcm: np.ndarray,
    *,
    target_dbfs: float = -20.0,
    peak_limit: float = 0.95,
    sample_rate: int = 16000,
    seed: int = 0,
) -> np.ndarray:
    """Normalize RMS loudness to ``target_dbfs`` with linear peak limiting at
    ``peak_limit`` (<= 1.0). Deterministic; silence passes through unchanged."""

    _ = seed
    _require_positive_sr(sample_rate, where="normalize_loudness")
    if not np.isfinite(target_dbfs):
        raise ValueError("normalize_loudness requires finite target_dbfs")
    if not np.isfinite(peak_limit) or peak_limit <= 0.0 or peak_limit > 1.0:
        raise ValueError("normalize_loudness requires peak_limit in (0.0, 1.0]")

    samples = _require_finite_pcm(pcm, where="normalize_loudness")
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32)

    rms = float(np.sqrt(np.mean(samples**2)))
    if rms <= 1e-12:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)

    target_rms = 10.0 ** (float(target_dbfs) / 20.0)
    out = samples * (target_rms / rms)
    peak = float(np.max(np.abs(out)))
    if peak > peak_limit:
        out = out * (float(peak_limit) / peak)
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


def speed_perturb(
    pcm: np.ndarray,
    *,
    sample_rate: int = 16000,
    factor: float = 1.0,
    seed: int = 0,
) -> np.ndarray:
    """Deterministic windowed-sinc time-axis speed scaling (e.g. ``factor`` in
    ``[0.85, 1.15]``). ``factor > 1.0`` plays faster (shorter duration);
    ``factor < 1.0`` plays slower (longer duration)."""

    _ = seed
    _require_positive_sr(sample_rate, where="speed_perturb")
    if not np.isfinite(factor) or factor <= 0.0:
        raise ValueError("speed_perturb requires a finite positive factor")

    samples = _require_finite_pcm(pcm, where="speed_perturb")
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32)
    f = float(factor)
    if abs(f - 1.0) < 1e-9:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)

    n_out = max(1, int(round(samples.size / f)))
    out = _codec._sinc_resample(
        samples,
        n_out=n_out,
        step=f,
        cutoff_scale=min(1.0, 1.0 / f),
    )
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


def _wsola_stretch(
    samples: np.ndarray,
    *,
    sample_rate: int,
    stretch_factor: float,
    target_len: int,
) -> np.ndarray:
    """Pure-numpy Waveform Similarity Overlap-Add (WSOLA) time-scale
    modification. Preserves local phase/periodicity while changing length."""

    n_in = int(samples.size)
    if n_in == 0 or target_len <= 0:
        return np.zeros(0, dtype=np.float64)

    win_len = max(64, (int(round(sample_rate * 0.030)) // 2) * 2)
    if win_len > n_in // 2:
        win_len = max(16, (n_in // 4) * 2)
    if n_in < win_len:
        # Degenerate ultra-short buffer: linear index stretch fallback.
        pos = np.linspace(0.0, max(n_in - 1, 0), target_len, dtype=np.float64)
        return np.interp(pos, np.arange(n_in, dtype=np.float64), samples)

    hs = win_len // 2
    delta = hs
    ha_float = float(hs) / float(stretch_factor)
    window = 0.5 * (
        1.0
        - np.cos(2.0 * np.pi * np.arange(win_len, dtype=np.float64) / float(win_len))
    )

    out = np.zeros(target_len + win_len, dtype=np.float64)
    norm = np.zeros(target_len + win_len, dtype=np.float64)

    # First frame anchored at index 0.
    out[:win_len] += samples[:win_len] * window
    norm[:win_len] += window
    prev_in_pos = 0
    max_start = n_in - win_len

    k = 1
    while True:
        out_pos = k * hs
        if out_pos >= target_len:
            break
        natural_pos = min(max(prev_in_pos + hs, 0), max_start)
        ref = samples[natural_pos : natural_pos + win_len]
        ref_energy = float(np.dot(ref, ref))

        nom_pos = int(round(k * ha_float))
        nom_clamped = min(max(nom_pos, 0), max_start)
        search_lo = max(0, nom_clamped - delta)
        search_hi = min(max_start, nom_clamped + delta)

        if ref_energy <= 1e-18 or search_lo >= search_hi:
            best_pos = nom_clamped
        else:
            region = samples[search_lo : search_hi + win_len]
            corr = np.correlate(region, ref, mode="valid")
            cs = np.concatenate(([0.0], np.cumsum(region * region)))
            energy = cs[win_len:] - cs[:-win_len]
            denom = np.sqrt(np.maximum(energy, 0.0) * ref_energy) + 1e-12
            offsets_pos = np.arange(search_lo, search_hi + 1, dtype=np.float64)
            tie_break = (
                -1e-6 * ((offsets_pos - float(nom_clamped)) / float(max(delta, 1))) ** 2
            )
            scores = (corr / denom) + tie_break
            best_pos = search_lo + int(np.argmax(scores))

        out[out_pos : out_pos + win_len] += (
            samples[best_pos : best_pos + win_len] * window
        )
        norm[out_pos : out_pos + win_len] += window
        prev_in_pos = best_pos
        k += 1

    # Normalize overlap-add envelope; preserve exact first sample where Hann[0]==0.
    out = out[:target_len]
    norm = norm[:target_len]
    mask = norm > 1e-8
    out[mask] /= norm[mask]
    if target_len > 0 and not mask[0]:
        out[0] = samples[0]
    return out


def pitch_shift(
    pcm: np.ndarray,
    *,
    sample_rate: int = 16000,
    semitones: float = 0.0,
    seed: int = 0,
) -> np.ndarray:
    """Deterministic pure-numpy WSOLA time-scale modification + windowed-sinc
    resample. Shifts pitch by ``semitones`` (typically ``[-3.0, +3.0]``) while
    preserving signal duration."""

    _ = seed
    sr = _require_positive_sr(sample_rate, where="pitch_shift")
    if not np.isfinite(semitones) or abs(float(semitones)) > 12.0:
        raise ValueError("pitch_shift requires finite semitones in [-12.0, 12.0]")

    samples = _require_finite_pcm(pcm, where="pitch_shift")
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32)
    semi = float(semitones)
    if abs(semi) < 1e-9:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)

    pitch_factor = 2.0 ** (semi / 12.0)
    n_in = int(samples.size)
    n_stretched = max(2, int(math.ceil(n_in * pitch_factor)) + 2)
    stretched = _wsola_stretch(
        samples,
        sample_rate=sr,
        stretch_factor=pitch_factor,
        target_len=n_stretched,
    )
    shifted = _codec._sinc_resample(
        stretched,
        n_out=n_in,
        step=pitch_factor,
        cutoff_scale=min(1.0, 1.0 / pitch_factor),
    )
    return np.clip(shifted, -1.0, 1.0).astype(np.float32, copy=False)


def mix_colored_noise(
    pcm: np.ndarray,
    *,
    color: str = "pink",
    snr_db: float = 18.0,
    sample_rate: int = 16000,
    seed: int = 0,
) -> np.ndarray:
    """Mix seeded FFT-shaped colored noise (``white``, ``pink``, or ``brown``)
    into a PCM stream at the requested SNR (dB)."""

    sr = _require_positive_sr(sample_rate, where="mix_colored_noise")
    if color not in _NOISE_COLORS:
        raise ValueError(
            f"unknown noise color {color!r}; expected one of {_NOISE_COLORS}"
        )
    if not np.isfinite(snr_db):
        raise ValueError("mix_colored_noise requires finite snr_db")

    samples = _require_finite_pcm(pcm, where="mix_colored_noise")
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32)
    signal_power = float(np.mean(samples**2))
    if signal_power <= 1e-24:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)

    rng = np.random.default_rng(seed)
    white = rng.standard_normal(samples.size)
    if color == "white" or samples.size < 2:
        noise = white
    else:
        spec = np.fft.rfft(white)
        freqs = np.fft.rfftfreq(samples.size, d=1.0 / float(sr))
        scale = np.zeros_like(freqs, dtype=np.float64)
        if color == "pink":
            scale[1:] = 1.0 / np.sqrt(freqs[1:])
        else:  # brown
            scale[1:] = 1.0 / freqs[1:]
        noise = np.fft.irfft(spec * scale, n=samples.size)

    noise_power = float(np.mean(noise**2))
    if noise_power <= 1e-24:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)
    target_noise_power = signal_power / (10.0 ** (float(snr_db) / 10.0))
    scaled_noise = noise * math.sqrt(target_noise_power / noise_power)
    return np.clip(samples + scaled_noise, -1.0, 1.0).astype(np.float32, copy=False)


def mix_babble(
    pcm: np.ndarray,
    *,
    background_clips: Sequence[np.ndarray],
    snr_db: float = 15.0,
    sample_rate: int = 16000,
    seed: int = 0,
) -> np.ndarray:
    """Mix 1–3 caller-provided license-clean peer PCM clips at seeded random
    offsets and target SNR (dB). Never loads audio files from disk."""

    _require_positive_sr(sample_rate, where="mix_babble")
    if not np.isfinite(snr_db):
        raise ValueError("mix_babble requires finite snr_db")
    if isinstance(background_clips, (str, bytes)):
        raise ValueError(
            "mix_babble expects a sequence of PCM numpy arrays, not a file path or text"
        )

    samples = _require_finite_pcm(pcm, where="mix_babble")
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32)

    usable: list[np.ndarray] = []
    for clip in background_clips:
        arr = _require_finite_pcm(clip, where="mix_babble")
        if arr.size > 0 and float(np.mean(arr**2)) > 1e-24:
            usable.append(arr)

    signal_power = float(np.mean(samples**2))
    if not usable or signal_power <= 1e-24:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)

    rng = np.random.default_rng(seed)
    n_mix = min(3, len(usable))
    if len(usable) > n_mix:
        chosen_idx = rng.choice(len(usable), size=n_mix, replace=False)
        selected = [usable[int(i)] for i in chosen_idx]
    else:
        selected = usable

    babble = np.zeros(samples.size, dtype=np.float64)
    for clip in selected:
        clip_rms = math.sqrt(float(np.mean(clip**2)))
        unit_clip = clip / clip_rms
        offset = int(rng.integers(0, unit_clip.size))
        rolled = np.roll(unit_clip, -offset)
        if rolled.size < samples.size:
            repeats = int(math.ceil(samples.size / rolled.size))
            rolled = np.tile(rolled, repeats)
        babble += rolled[: samples.size]

    babble_power = float(np.mean(babble**2))
    if babble_power <= 1e-24:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)
    target_babble_power = signal_power / (10.0 ** (float(snr_db) / 10.0))
    scaled_babble = babble * math.sqrt(target_babble_power / babble_power)
    return np.clip(samples + scaled_babble, -1.0, 1.0).astype(np.float32, copy=False)


def bandpass_filter(
    pcm: np.ndarray,
    *,
    sample_rate: int = 16000,
    low_hz: float = 300.0,
    high_hz: float = 3400.0,
    seed: int = 0,
) -> np.ndarray:
    """Zero-phase FFT raised-cosine telephony bandpass filter in pure numpy."""

    _ = seed
    sr = _require_positive_sr(sample_rate, where="bandpass_filter")
    nyquist = float(sr) / 2.0
    if not (np.isfinite(low_hz) and np.isfinite(high_hz)):
        raise ValueError("bandpass_filter requires finite cutoff frequencies")
    lo = float(low_hz)
    hi = float(high_hz)
    if lo < 0.0 or hi <= lo or lo >= nyquist:
        raise ValueError(
            f"bandpass_filter requires 0 <= low_hz < high_hz and low_hz < Nyquist ({nyquist})"
        )
    hi = min(hi, nyquist)

    samples = _require_finite_pcm(pcm, where="bandpass_filter")
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32)
    if samples.size == 1:
        return (
            np.zeros(1, dtype=np.float32)
            if lo > 0.0
            else np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)
        )

    pad = min(samples.size - 1, max(16, int(round(sr * 0.05))))
    padded = np.pad(samples, (pad, pad), mode="reflect")
    n_fft = 1 << int(math.ceil(math.log2(max(padded.size, 2))))
    spec = np.fft.rfft(padded, n=n_fft)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / float(sr))

    # Zero-phase (purely real non-negative) raised-cosine bandpass mask.
    if lo > 0.0:
        tw_lo = min(lo * 0.4, (hi - lo) * 0.25, 80.0)
        lo_start = max(0.0, lo - 0.5 * tw_lo)
        lo_end = lo + 0.5 * tw_lo
        h_lo = np.ones_like(freqs, dtype=np.float64)
        h_lo[freqs <= lo_start] = 0.0
        in_lo = (freqs > lo_start) & (freqs < lo_end)
        if tw_lo > 0.0:
            h_lo[in_lo] = 0.5 * (
                1.0 - np.cos(np.pi * (freqs[in_lo] - lo_start) / tw_lo)
            )
        h_lo[0] = 0.0
    else:
        h_lo = np.ones_like(freqs, dtype=np.float64)

    if hi < nyquist:
        tw_hi = min((nyquist - hi) * 0.8, (hi - lo) * 0.25, 300.0)
        hi_start = max(lo, hi - 0.5 * tw_hi)
        hi_end = min(nyquist, hi + 0.5 * tw_hi)
        h_hi = np.ones_like(freqs, dtype=np.float64)
        h_hi[freqs >= hi_end] = 0.0
        in_hi = (freqs > hi_start) & (freqs < hi_end)
        if hi_end > hi_start:
            h_hi[in_hi] = 0.5 * (
                1.0 + np.cos(np.pi * (freqs[in_hi] - hi_start) / (hi_end - hi_start))
            )
    else:
        h_hi = np.ones_like(freqs, dtype=np.float64)

    mask = h_lo * h_hi
    filtered = np.fft.irfft(spec * mask, n=n_fft)[pad : pad + samples.size]
    return np.clip(filtered, -1.0, 1.0).astype(np.float32, copy=False)


SYNTH_ACOUSTIC_PROFILES: dict[str, dict[str, Any]] = {
    "clean": {
        "target_dbfs": -20.0,
        "peak_limit": 0.95,
        "speed_factor": 1.0,
        "pitch_semitones": 0.0,
        "reverb_decay": 0.0,
        "reverb_delay_ms": 40.0,
        "reverb_taps": 0,
        "noise_color": None,
        "noise_snr_db": None,
        "babble_snr_db": None,
        "bandpass": None,
        "codec": None,
        "codec_sr": 8000,
        "packet_loss_avg": 0.0,
        "packet_loss_burst_ms": 100.0,
    },
    "studio": {
        "target_dbfs": -18.0,
        "peak_limit": 0.95,
        "speed_factor": 1.0,
        "pitch_semitones": 0.0,
        "reverb_decay": 0.12,
        "reverb_delay_ms": 25.0,
        "reverb_taps": 2,
        "noise_color": "pink",
        "noise_snr_db": 35.0,
        "babble_snr_db": None,
        "bandpass": None,
        "codec": None,
        "codec_sr": 8000,
        "packet_loss_avg": 0.0,
        "packet_loss_burst_ms": 100.0,
    },
    "office": {
        "target_dbfs": -20.0,
        "peak_limit": 0.95,
        "speed_factor": 1.0,
        "pitch_semitones": 0.0,
        "reverb_decay": 0.28,
        "reverb_delay_ms": 45.0,
        "reverb_taps": 4,
        "noise_color": "pink",
        "noise_snr_db": 20.0,
        "babble_snr_db": 18.0,
        "bandpass": None,
        "codec": None,
        "codec_sr": 8000,
        "packet_loss_avg": 0.0,
        "packet_loss_burst_ms": 100.0,
    },
    "noisy_street": {
        "target_dbfs": -19.0,
        "peak_limit": 0.95,
        "speed_factor": 1.0,
        "pitch_semitones": 0.0,
        "reverb_decay": 0.18,
        "reverb_delay_ms": 75.0,
        "reverb_taps": 3,
        "noise_color": "brown",
        "noise_snr_db": 10.0,
        "babble_snr_db": 12.0,
        "bandpass": None,
        "codec": None,
        "codec_sr": 8000,
        "packet_loss_avg": 0.0,
        "packet_loss_burst_ms": 100.0,
    },
    "telephony_8k": {
        "target_dbfs": -20.0,
        "peak_limit": 0.95,
        "speed_factor": 1.0,
        "pitch_semitones": 0.0,
        "reverb_decay": 0.15,
        "reverb_delay_ms": 30.0,
        "reverb_taps": 2,
        "noise_color": "white",
        "noise_snr_db": 25.0,
        "babble_snr_db": None,
        "bandpass": (300.0, 3400.0),
        "codec": "g711_ulaw",
        "codec_sr": 8000,
        "packet_loss_avg": 0.02,
        "packet_loss_burst_ms": 100.0,
    },
    "call_center": {
        "target_dbfs": -20.0,
        "peak_limit": 0.95,
        "speed_factor": 1.0,
        "pitch_semitones": 0.0,
        "reverb_decay": 0.32,
        "reverb_delay_ms": 50.0,
        "reverb_taps": 4,
        "noise_color": "pink",
        "noise_snr_db": 16.0,
        "babble_snr_db": 12.0,
        "bandpass": (300.0, 3400.0),
        "codec": "g711_ulaw",
        "codec_sr": 8000,
        "packet_loss_avg": 0.03,
        "packet_loss_burst_ms": 120.0,
    },
    "whisper_low_snr": {
        "target_dbfs": -28.0,
        "peak_limit": 0.95,
        "speed_factor": 1.0,
        "pitch_semitones": 0.0,
        "reverb_decay": 0.10,
        "reverb_delay_ms": 25.0,
        "reverb_taps": 2,
        "noise_color": "pink",
        "noise_snr_db": 6.0,
        "babble_snr_db": None,
        "bandpass": (250.0, 3800.0),
        "codec": None,
        "codec_sr": 8000,
        "packet_loss_avg": 0.0,
        "packet_loss_burst_ms": 100.0,
    },
}

SYNTH_ACOUSTIC_PROFILE_ALIASES: dict[str, str] = {
    "office_noise": "office",
    "street_noise": "noisy_street",
    "pstn_8khz": "telephony_8k",
    "babble": "call_center",
}


def resolve_synth_acoustic_profile(profile: str) -> str:
    """Normalize an acoustic profile name, resolving documented aliases to canonical keys."""
    cleaned = str(profile or "").strip().lower()
    return SYNTH_ACOUSTIC_PROFILE_ALIASES.get(cleaned, cleaned)


# --- Wave 1: Composable acoustic edge-case mutation operators (pure numpy) --


def street_horn_burst(
    pcm: np.ndarray,
    sr: int = 16000,
    *,
    snr_db: float = 8.0,
    duration_ms: float = 320.0,
    onset_ratio: float | None = None,
    seed: int = 0,
) -> np.ndarray:
    """Inject a deterministic dual-tone automotive horn burst at realistic timing and ``snr_db``."""
    sample_rate = _require_positive_sr(sr, where="street_horn_burst")
    if not np.isfinite(snr_db):
        raise ValueError("street_horn_burst requires finite snr_db")
    if onset_ratio is not None and not np.isfinite(onset_ratio):
        raise ValueError("street_horn_burst requires finite onset_ratio")
    samples = _require_finite_pcm(pcm, where="street_horn_burst")
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32)

    signal_power = float(np.mean(samples**2))
    if signal_power <= 1e-24:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)

    rng = np.random.default_rng(seed)
    burst_len = max(
        16,
        min(samples.size, int(round(sample_rate * max(40.0, float(duration_ms)) / 1000.0))),
    )
    # Place burst at explicit onset_ratio when provided, otherwise in [15%, 75%] of clip.
    max_start = max(0, samples.size - burst_len)
    if onset_ratio is not None:
        clamped_onset = float(np.clip(float(onset_ratio), 0.0, 1.0))
        start = int(round(clamped_onset * max_start))
    else:
        lo_start = min(max_start, int(round(0.15 * samples.size)))
        hi_start = min(max_start, max(lo_start, int(round(0.75 * samples.size - burst_len))))
        start = lo_start if hi_start <= lo_start else int(rng.integers(lo_start, hi_start + 1))

    t = np.arange(burst_len, dtype=np.float64) / float(sample_rate)
    # Classic dual-tone car horn (major third / fourth interval ~400 Hz + ~500 Hz + harmonics).
    f1 = float(rng.uniform(370.0, 420.0))
    f2 = f1 * float(rng.choice((1.20, 1.25, 1.33)))
    ph1 = float(rng.uniform(0.0, 2.0 * np.pi))
    ph2 = float(rng.uniform(0.0, 2.0 * np.pi))
    horn = (
        0.55 * np.sin(2.0 * np.pi * f1 * t + ph1)
        + 0.50 * np.sin(2.0 * np.pi * f2 * t + ph2)
        + 0.22 * np.sin(2.0 * np.pi * (2.0 * f1) * t + ph1)
        + 0.18 * np.sin(2.0 * np.pi * (2.0 * f2) * t + ph2)
        + 0.10 * np.sin(2.0 * np.pi * (3.0 * f1) * t)
    )

    # Smooth 20ms attack / 30ms release envelope to avoid artificial click edges.
    atk = min(burst_len // 4, max(4, int(round(0.02 * sample_rate))))
    rel = min(burst_len // 4, max(4, int(round(0.03 * sample_rate))))
    env = np.ones(burst_len, dtype=np.float64)
    if atk > 0:
        env[:atk] = np.linspace(0.0, 1.0, atk)
    if rel > 0:
        env[-rel:] = np.linspace(1.0, 0.0, rel)
    horn = horn * env

    horn_power = float(np.mean(horn**2))
    if horn_power <= 1e-24:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)
    target_horn_power = signal_power / (10.0 ** (float(snr_db) / 10.0))
    scaled_horn = horn * math.sqrt(target_horn_power / horn_power)

    out = samples.astype(np.float64, copy=True)
    out[start : start + burst_len] += scaled_horn
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


def clipping_distortion(
    pcm: np.ndarray,
    *,
    threshold: float = 0.85,
    drive_db: float | None = None,
    mode: str = "hard",
    seed: int = 0,
) -> np.ndarray:
    """Simulate microphone saturation clipping (``hard`` or ``soft``) deterministically.

    Accepts ``threshold`` in ``(0.0, 1.0]`` and optional ``drive_db`` overdrive gain in dB.
    """
    _ = seed
    if not np.isfinite(threshold) or float(threshold) <= 0.0 or float(threshold) > 1.0:
        raise ValueError(f"clipping_distortion requires threshold in (0.0, 1.0]; got {threshold!r}")
    if drive_db is not None and not np.isfinite(drive_db):
        raise ValueError(f"clipping_distortion requires finite drive_db; got {drive_db!r}")
    if mode not in ("hard", "soft"):
        raise ValueError(f"clipping_distortion mode must be 'hard' or 'soft'; got {mode!r}")

    samples = _require_finite_pcm(pcm, where="clipping_distortion")
    if samples.size == 0:
        return np.zeros(0, dtype=np.float32)

    thr = float(threshold)
    peak = float(np.max(np.abs(samples)))
    if peak <= 1e-12:
        return samples.astype(np.float32, copy=False)

    # Drive waveform into saturation above ``thr`` even for quiet normalized clips so
    # clipping distortion is always audibly and measurably applied.
    drive = max(1.0, (thr * 1.45) / peak)
    if drive_db is not None:
        drive_gain = 10.0 ** (float(np.clip(float(drive_db), 0.0, 40.0)) / 20.0)
        drive = max(drive, (thr * drive_gain) / peak)
    driven = samples * drive
    if mode == "soft":
        saturated = thr * np.tanh(driven / thr)
    else:
        saturated = np.clip(driven, -thr, thr)
    # Restore nominal peak level below 0.95 ceiling while preserving clipped flat-top harmonics.
    out_peak = float(np.max(np.abs(saturated)))
    target_peak = min(0.92, max(peak, thr * 0.9))
    if out_peak > 1e-12:
        saturated = saturated * (target_peak / out_peak)
    return np.clip(saturated, -1.0, 1.0).astype(np.float32, copy=False)


def packet_loss_jitter(
    pcm: np.ndarray,
    sr: int = 16000,
    *,
    loss_rate: float | None = None,
    rate: float | None = None,
    burst_ms: float = 120.0,
    seed: int = 0,
) -> np.ndarray:
    """Inject deterministic VoIP burst packet-loss dropout frames (Gilbert-Elliott model)."""
    sample_rate = _require_positive_sr(sr, where="packet_loss_jitter")
    eff_rate = float(loss_rate if loss_rate is not None else (rate if rate is not None else 0.05))
    if not np.isfinite(eff_rate) or eff_rate < 0.0 or eff_rate > 0.5:
        raise ValueError(f"packet_loss_jitter requires loss_rate in [0.0, 0.5]; got {eff_rate!r}")
    samples = _require_finite_pcm(pcm, where="packet_loss_jitter")
    if samples.size == 0 or eff_rate == 0.0:
        return np.clip(samples, -1.0, 1.0).astype(np.float32, copy=False)

    out, rec = _codec.gilbert_elliott_loss(
        samples.astype(np.float32, copy=True),
        loss_avg=eff_rate,
        burst_ms=float(burst_ms),
        sample_rate=sample_rate,
        seed=int(seed),
    )
    # Guarantee at least one realistic 20-60ms VoIP dropout frame on short clips when rate > 0.
    dropped = int((rec or {}).get("dropped_frames", 0))
    if dropped == 0 and samples.size >= int(sample_rate * 0.08):
        rng = np.random.default_rng(int(seed) ^ 0x51A7)
        drop_len = max(
            16,
            min(samples.size // 4, int(round(sample_rate * min(float(burst_ms), 60.0) / 1000.0))),
        )
        lo = int(0.15 * samples.size)
        hi = max(lo + 1, int(0.80 * samples.size) - drop_len)
        start = int(rng.integers(lo, max(lo + 1, hi)))
        out = out.copy()
        out[start : start + drop_len] = 0.0
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)


def fast_speech_rate(
    pcm: np.ndarray,
    sr: int = 16000,
    *,
    factor: float | None = None,
    rate: float | None = None,
    seed: int = 0,
) -> np.ndarray:
    """Alias wiring :func:`speed_perturb` for fast-speaking ASR stress scenarios."""
    eff_factor = float(factor if factor is not None else (rate if rate is not None else 1.22))
    return speed_perturb(pcm, sample_rate=sr, factor=eff_factor, seed=seed)


def whisper_low_snr(
    pcm: np.ndarray,
    sr: int = 16000,
    *,
    snr_db: float = 6.0,
    target_dbfs: float = -28.0,
    seed: int = 0,
) -> np.ndarray:
    """Apply quiet breathy speech level + low-SNR pink noise deterministically."""
    sample_rate = _require_positive_sr(sr, where="whisper_low_snr")
    out = normalize_loudness(
        pcm,
        target_dbfs=float(target_dbfs),
        peak_limit=0.95,
        sample_rate=sample_rate,
        seed=seed,
    )
    out = mix_colored_noise(
        out,
        color="pink",
        snr_db=float(snr_db),
        sample_rate=sample_rate,
        seed=int(seed) + 17,
    )
    return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)
_SYNTH_PROFILE_KEYS = frozenset(SYNTH_ACOUSTIC_PROFILES["clean"].keys())


def apply_synth_acoustic_chain(
    pcm: np.ndarray,
    *,
    src_sr: int,
    target_sr: int = 16000,
    profile: str = "clean",
    seed: int = 0,
    background_clips: Sequence[np.ndarray] = (),
    overrides: Mapping[str, Any] | None = None,
) -> tuple[np.ndarray, int, dict[str, Any]]:
    """Apply a named synthetic acoustic profile chain in pure numpy:

    loudness -> speed/pitch -> reverb -> colored noise / babble ->
    telephony bandpass + G.711 / Gilbert-Elliott packet loss -> resample to
    ``target_sr`` -> final peak safety ceiling.

    Returns ``(out_pcm, out_sr, stanza_dict)`` with zero clipping
    (``max(abs(out_pcm)) <= peak_limit <= 0.95``).
    """

    cur_sr = _require_positive_sr(src_sr, where="apply_synth_acoustic_chain")
    dst_sr = _require_positive_sr(target_sr, where="apply_synth_acoustic_chain")
    resolved_profile = resolve_synth_acoustic_profile(profile)
    if resolved_profile not in SYNTH_ACOUSTIC_PROFILES:
        raise ValueError(
            f"unknown synthetic acoustic profile {profile!r}; "
            f"expected one of {tuple(SYNTH_ACOUSTIC_PROFILES)}"
        )
    profile = resolved_profile
    if isinstance(background_clips, (str, bytes)):
        raise ValueError(
            "apply_synth_acoustic_chain expects background_clips as a sequence "
            "of PCM numpy arrays, not a file path or text"
        )
    bg_clips = tuple(background_clips)

    samples = _require_finite_pcm(pcm, where="apply_synth_acoustic_chain")
    cfg = dict(SYNTH_ACOUSTIC_PROFILES[profile])
    if overrides is not None:
        unknown = set(overrides.keys()) - _SYNTH_PROFILE_KEYS
        if unknown:
            raise ValueError(
                f"unknown override keys {sorted(unknown)}; "
                f"expected subset of {sorted(_SYNTH_PROFILE_KEYS)}"
            )
        cfg.update(overrides)

    stages: list[dict[str, Any]] = []
    out = samples.astype(np.float32, copy=True)

    # 1. Loudness normalization
    peak_limit = (
        float(cfg["peak_limit"]) if cfg["peak_limit"] is not None else 0.95
    )
    if not np.isfinite(peak_limit) or peak_limit <= 0.0 or peak_limit > 1.0:
        raise ValueError(
            "apply_synth_acoustic_chain requires peak_limit in (0.0, 1.0]"
        )
    if cfg["target_dbfs"] is not None:
        out = normalize_loudness(
            out,
            target_dbfs=float(cfg["target_dbfs"]),
            peak_limit=peak_limit,
            sample_rate=cur_sr,
            seed=seed,
        )
        stages.append(
            {
                "stage": "normalize_loudness",
                "target_dbfs": float(cfg["target_dbfs"]),
                "peak_limit": peak_limit,
            }
        )

    # 2. Speed / pitch perturbation
    if (
        cfg["speed_factor"] is not None
        and abs(float(cfg["speed_factor"]) - 1.0) > 1e-9
    ):
        factor = float(cfg["speed_factor"])
        out = speed_perturb(out, sample_rate=cur_sr, factor=factor, seed=seed + 11)
        stages.append(
            {"stage": "speed_perturb", "factor": factor, "seed": int(seed + 11)}
        )

    if (
        cfg["pitch_semitones"] is not None
        and abs(float(cfg["pitch_semitones"])) > 1e-9
    ):
        semitones = float(cfg["pitch_semitones"])
        out = pitch_shift(
            out, sample_rate=cur_sr, semitones=semitones, seed=seed + 23
        )
        stages.append(
            {
                "stage": "pitch_shift",
                "semitones": semitones,
                "seed": int(seed + 23),
            }
        )

    # 3. Reverb (reuses existing apply_reverb_blend)
    if (
        cfg["reverb_decay"] is not None
        and float(cfg["reverb_decay"]) > 0.0
        and int(cfg["reverb_taps"]) >= 1
    ):
        decay = float(cfg["reverb_decay"])
        delay_ms = float(cfg["reverb_delay_ms"])
        taps = int(cfg["reverb_taps"])
        out = apply_reverb_blend(
            out,
            decay=decay,
            delay_ms=delay_ms,
            taps=taps,
            sample_rate=cur_sr,
            seed=seed + 37,
        )
        stages.append(
            {
                "stage": "reverb_blend",
                "decay": decay,
                "delay_ms": delay_ms,
                "taps": taps,
                "seed": int(seed + 37),
            }
        )

    # 4. Colored noise / peer babble
    if cfg["noise_color"] is not None and cfg["noise_snr_db"] is not None:
        color = str(cfg["noise_color"])
        snr_db = float(cfg["noise_snr_db"])
        out = mix_colored_noise(
            out, color=color, snr_db=snr_db, sample_rate=cur_sr, seed=seed + 53
        )
        stages.append(
            {
                "stage": "mix_colored_noise",
                "color": color,
                "snr_db": snr_db,
                "seed": int(seed + 53),
            }
        )

    if cfg["babble_snr_db"] is not None and len(bg_clips) > 0:
        babble_snr = float(cfg["babble_snr_db"])
        out = mix_babble(
            out,
            background_clips=bg_clips,
            snr_db=babble_snr,
            sample_rate=cur_sr,
            seed=seed + 71,
        )
        stages.append(
            {
                "stage": "mix_babble",
                "snr_db": babble_snr,
                "num_background_clips": len(bg_clips),
                "seed": int(seed + 71),
            }
        )

    # 5. Telephony bandpass + G.711 codec / Gilbert-Elliott packet loss
    if cfg["bandpass"] is not None:
        low_hz, high_hz = cfg["bandpass"]
        out = bandpass_filter(
            out,
            sample_rate=cur_sr,
            low_hz=float(low_hz),
            high_hz=float(high_hz),
            seed=seed,
        )
        stages.append(
            {
                "stage": "bandpass_filter",
                "low_hz": float(low_hz),
                "high_hz": float(high_hz),
            }
        )

    if cfg["codec"] is not None:
        codec_name = str(cfg["codec"])
        codec_sr = _require_positive_sr(
            cfg["codec_sr"], where="apply_synth_acoustic_chain"
        )
        if cur_sr != codec_sr:
            out = _codec.resample_pcm(out, cur_sr, codec_sr)
            cur_sr = codec_sr
        out = _codec._codec_roundtrip(out, codec=codec_name)
        loss_avg = float(cfg["packet_loss_avg"] or 0.0)
        burst_ms = float(cfg["packet_loss_burst_ms"] or 100.0)
        loss_rec: dict[str, Any] | None = None
        if loss_avg > 0.0:
            out, loss_rec = _codec.gilbert_elliott_loss(
                out,
                loss_avg=loss_avg,
                burst_ms=burst_ms,
                sample_rate=cur_sr,
                seed=seed + 89,
            )
        stages.append(
            {
                "stage": "telephony_codec",
                "codec": codec_name,
                "codec_sr": cur_sr,
                "packet_loss": loss_rec,
                "seed": int(seed + 89),
            }
        )

    # 6. Final resample to target_sr
    if cur_sr != dst_sr:
        out = _codec.resample_pcm(out, cur_sr, dst_sr)
        stages.append(
            {"stage": "resample_pcm", "src_sr": cur_sr, "dst_sr": dst_sr}
        )
        cur_sr = dst_sr

    # 7. Final peak protection (zero clipping guarantee)
    if out.size > 0:
        peak = float(np.max(np.abs(out)))
        if peak > peak_limit:
            out = out * (peak_limit / peak)
    out = np.clip(out, -peak_limit, peak_limit).astype(np.float32, copy=False)

    stanza: dict[str, Any] = {
        "profile": profile,
        "seed": int(seed),
        "src_sr": int(src_sr),
        "target_sr": int(dst_sr),
        "out_sr": int(cur_sr),
        "input_samples": int(samples.size),
        "output_samples": int(out.size),
        "peak_abs": round(
            float(np.max(np.abs(out))) if out.size > 0 else 0.0, 6
        ),
        "stages": stages,
    }
    return out, cur_sr, stanza
