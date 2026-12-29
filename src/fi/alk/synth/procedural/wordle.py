"""On-demand procedural Wordle task generator backed by public-domain 5-letter English words.

Zero optional solver dependencies (pure stdlib + ``StatefulGameRunner``).
Preserves strict INV-2 / S-17 isolation: target words and ``answer_sha256`` digests live
exclusively in ``suite_release.tar.gz`` and never appear in ``environment_release.tar.gz``.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections import Counter
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from ...bench.runners.game import (
    REWARD_SHAPE_BINARY,
    WORDLE_MAX_GUESSES,
    WORDLE_WORD_LENGTH,
    RewardShape,
    StatefulGameRunner,
    wordle_feedback,
)
from ..quality import QualityStats
from ._wordle_lists import (
    WORDLE_ALLOWED_GUESS_COUNT,
    WORDLE_ANSWER_COUNT,
    load_wordle_allowed_guesses,
    load_wordle_answer_words,
)
from .factory import (
    DIFFICULTY_TIERS,
    PROCEDURAL_UPSTREAM_REVISION,
    ProceduralBatch,
    count_splits,
    count_tiers,
    derive_seed,
    normalize_difficulty,
    plan_procedural_splits,
    plan_tier_sequence,
    resolve_seal_secret,
    validate_count_and_splits,
)

_ENABLE5_PATH: Path = Path(__file__).resolve().parent / "_data" / "enable5.txt"

RHYMING_FAMILIES: tuple[str, ...] = (
    "_IGHT",
    "_ATCH",
    "_OUND",
    "_AKE",
    "_ILL",
    "_OWER",
    "_ASTE",
    "_ORE",
    "_EAT",
    "_ASH",
    "_OCK",
    "_UMP",
    "_INK",
    "_ANK",
    "_ARE",
    "_ACK",
    "_ELL",
    "_OVE",
    "_OWN",
    "_ATE",
)
ADVERSARIAL_MIN_FAILURE_RATE: float = 0.40

# Standard English letter frequencies (public linguistic statistics).
ENGLISH_LETTER_FREQ: dict[str, float] = {
    "e": 0.1270,
    "t": 0.0906,
    "a": 0.0817,
    "o": 0.0751,
    "i": 0.0697,
    "n": 0.0675,
    "s": 0.0633,
    "h": 0.0609,
    "r": 0.0599,
    "d": 0.0425,
    "l": 0.0403,
    "c": 0.0278,
    "u": 0.0276,
    "m": 0.0241,
    "w": 0.0236,
    "f": 0.0223,
    "g": 0.0202,
    "y": 0.0197,
    "p": 0.0193,
    "b": 0.0149,
    "v": 0.0098,
    "k": 0.0077,
    "j": 0.0015,
    "x": 0.0015,
    "q": 0.0010,
    "z": 0.0007,
}

REPEATED_LETTER_PENALTY: float = 1.25
TRIPLE_LETTER_PENALTY: float = 0.50


@lru_cache(maxsize=1)
def load_enable5_words() -> tuple[str, ...]:
    """Load the bundled public-domain 5-letter lowercase ASCII word list."""
    if not _ENABLE5_PATH.is_file():
        raise FileNotFoundError(f"wordle dictionary missing: {_ENABLE5_PATH}")
    words: list[str] = []
    seen: set[str] = set()
    for raw_line in _ENABLE5_PATH.read_text(encoding="utf-8").splitlines():
        word = raw_line.strip().lower()
        if not word:
            continue
        if len(word) != WORDLE_WORD_LENGTH or not (word.isascii() and word.isalpha()):
            raise ValueError(f"invalid entry {word!r} in {_ENABLE5_PATH}")
        if word not in seen:
            seen.add(word)
            words.append(word)
    words.sort()
    return tuple(words)


def word_difficulty_score(word: str) -> float:
    """Compute difficulty score from English letter-frequency rarity + repeated-letter penalty."""
    cleaned = str(word or "").strip().lower()
    if len(cleaned) != WORDLE_WORD_LENGTH or not (cleaned.isascii() and cleaned.isalpha()):
        raise ValueError(f"word must be a {WORDLE_WORD_LENGTH}-letter ASCII string, got {word!r}")
    rarity = sum(-math.log(ENGLISH_LETTER_FREQ.get(ch, 0.0005)) for ch in cleaned) / float(
        WORDLE_WORD_LENGTH
    )
    counts = Counter(cleaned)
    dup_letters = WORDLE_WORD_LENGTH - len(counts)
    triple_bonus = sum(1 for c in counts.values() if c >= 3)
    return round(
        rarity + REPEATED_LETTER_PENALTY * dup_letters + TRIPLE_LETTER_PENALTY * triple_bonus,
        6,
    )


@lru_cache(maxsize=1)
def partition_wordle_tiers() -> dict[str, tuple[str, ...]]:
    """Deterministically partition the enable5 dictionary into disjoint easy/medium/hard buckets."""
    words = load_enable5_words()
    unique_words = [w for w in words if len(set(w)) == WORDLE_WORD_LENGTH]
    repeated_words = [w for w in words if len(set(w)) < WORDLE_WORD_LENGTH]

    ranked_unique = sorted(unique_words, key=lambda w: (word_difficulty_score(w), w))
    n_total = len(words)
    easy_cut = min(len(ranked_unique), n_total // 3)
    easy = tuple(sorted(ranked_unique[:easy_cut]))

    remaining = sorted(
        [*ranked_unique[easy_cut:], *repeated_words],
        key=lambda w: (word_difficulty_score(w), w),
    )
    med_cut = len(remaining) // 2
    medium = tuple(sorted(remaining[:med_cut]))
    hard = tuple(sorted(remaining[med_cut:]))
    return {"easy": easy, "medium": medium, "hard": hard}


def _select_greedy_ties(candidates: Sequence[str]) -> list[str]:
    """Return all candidates tied for the highest greedy positional + coverage score."""
    if len(candidates) <= 1:
        return list(candidates)
    pos_freq: list[Counter[str]] = [Counter() for _ in range(WORDLE_WORD_LENGTH)]
    overall_freq: Counter[str] = Counter()
    for w in candidates:
        for idx, ch in enumerate(w):
            pos_freq[idx][ch] += 1
        for ch in set(w):
            overall_freq[ch] += 1

    best_score = -1.0
    tied: list[str] = []
    for w in candidates:
        pos_score = sum(pos_freq[idx][ch] for idx, ch in enumerate(w))
        cov_score = sum(overall_freq[ch] for ch in set(w))
        total = pos_score * 1.5 + cov_score
        if total > best_score:
            best_score = total
            tied = [w]
        elif total == best_score:
            tied.append(w)
    tied.sort()
    return tied


def _select_greedy_guess(candidates: Sequence[str]) -> str:
    """Pick the highest-information candidate by positional + distinct letter coverage."""
    return _select_greedy_ties(candidates)[0]


@lru_cache(maxsize=1)
def _default_greedy_opener() -> str:
    return _select_greedy_guess(load_enable5_words())


@lru_cache(maxsize=1)
def _extended_greedy_opener() -> str:
    return _select_greedy_guess(load_wordle_answer_words())


def check_wordle_hard_mode(
    guess: str, history: Sequence[Mapping[str, Any]]
) -> str | None:
    """Validate ``guess`` against all revealed green and yellow constraints in ``history``.

    Accepts history entries using either ``"word"`` (``StatefulGameRunner``) or
    ``"guess"`` (``materialized_runner``), ignores rows marked with
    ``hard_mode_violation=True``, locks every revealed green (``correct``) position,
    and enforces minimum per-letter multiplicities from all revealed green + yellow
    (``present``) clues in each prior guess.

    Returns a clear violation reason string if ``guess`` violates hard mode, or
    ``None`` if compliant.
    """
    word = str(guess or "").strip().lower()
    if len(word) != WORDLE_WORD_LENGTH or not (word.isascii() and word.isalpha()):
        return (
            f"Hard-mode violation: guess must be a {WORDLE_WORD_LENGTH}-letter "
            "alphabetic word"
        )

    greens: dict[int, str] = {}
    min_counts: Counter[str] = Counter()

    for row in history:
        if not isinstance(row, Mapping) or row.get("hard_mode_violation"):
            continue
        raw_prev = row.get("word") if row.get("word") is not None else row.get("guess")
        prev_word = str(raw_prev or "").strip().lower()
        prev_fb = row.get("feedback") or ()
        if (
            len(prev_word) != WORDLE_WORD_LENGTH
            or isinstance(prev_fb, (str, bytes))
            or len(prev_fb) != WORDLE_WORD_LENGTH
        ):
            continue
        row_needed: Counter[str] = Counter()
        for idx, (ch, raw_tag) in enumerate(zip(prev_word, prev_fb, strict=True)):
            tag = str(raw_tag or "").strip().lower()
            if tag in ("correct", "green", "g"):
                greens[idx] = ch
                row_needed[ch] += 1
            elif tag in ("present", "yellow", "y"):
                row_needed[ch] += 1
        for ch, cnt in row_needed.items():
            if cnt > min_counts[ch]:
                min_counts[ch] = cnt

    green_counts: Counter[str] = Counter(greens.values())
    for ch, cnt in green_counts.items():
        if cnt > min_counts[ch]:
            min_counts[ch] = cnt

    for pos in sorted(greens):
        expected = greens[pos]
        if word[pos] != expected:
            return (
                f"Hard-mode violation: position {pos + 1} must be '{expected}' "
                f"(got '{word[pos]}')"
            )

    guess_counts = Counter(word)
    for ch in sorted(min_counts):
        needed = min_counts[ch]
        if guess_counts[ch] < needed:
            if needed == 1:
                return f"Hard-mode violation: guess must reuse revealed letter '{ch}'"
            return (
                f"Hard-mode violation: guess must include at least {needed} "
                f"occurrences of revealed letter '{ch}' (got {guess_counts[ch]})"
            )
    return None


def match_rhyming_family(
    word: str, families: Sequence[str] = RHYMING_FAMILIES
) -> str | None:
    """Return the matching rhyming family pattern (e.g. ``'_IGHT'``) or ``None``."""
    cleaned = str(word or "").strip().lower()
    if len(cleaned) != WORDLE_WORD_LENGTH:
        return None
    for fam in families:
        suffix = fam.lstrip("_").lower()
        if suffix and cleaned.endswith(suffix):
            return fam
    return None


def solve_wordle_greedy(
    target: str,
    vocab: Sequence[str] | None = None,
    *,
    opener: str | None = None,
    max_steps: int = 10,
    hard_mode: bool = False,
) -> tuple[int, bool]:
    """Run a fast deterministic greedy Wordle solver for difficulty calibration.

    Returns ``(guesses_used, solved_within_standard_6)``.
    """
    cleaned_target = str(target).strip().lower()
    pool = list(vocab if vocab is not None else load_enable5_words())
    if cleaned_target not in pool:
        pool.append(cleaned_target)
    guess = opener if opener is not None else _default_greedy_opener()
    candidates = pool
    history: list[dict[str, Any]] = []

    for step_num in range(1, max(WORDLE_MAX_GUESSES, int(max_steps)) + 1):
        if guess == cleaned_target:
            return step_num, step_num <= WORDLE_MAX_GUESSES
        fb = wordle_feedback(guess, cleaned_target)
        history.append({"word": guess, "feedback": fb})
        candidates = [w for w in candidates if wordle_feedback(guess, w) == fb]
        if hard_mode:
            candidates = [
                w for w in candidates if check_wordle_hard_mode(w, history) is None
            ]
        if not candidates:
            return step_num + 1, False
        guess = _select_greedy_guess(candidates)
    return max_steps + 1, False


@lru_cache(maxsize=8)
def _opener_feedback_buckets(
    opener: str,
) -> dict[tuple[str, ...], tuple[str, ...]]:
    """Pre-partition the allowed-guess vocabulary by feedback pattern from ``opener``."""
    buckets: dict[tuple[str, ...], list[str]] = {}
    for w in sorted(load_wordle_allowed_guesses()):
        key = tuple(wordle_feedback(opener, w))
        buckets.setdefault(key, []).append(w)
    return {k: tuple(v) for k, v in buckets.items()}


def greedy_hard_mode_failure_rate(
    target: str,
    vocab: Sequence[str] | None = None,
    *,
    opener: str | None = None,
    trials: int = 25,
    seed: int = 42,
) -> float:
    """Estimate greedy hard-mode failure rate (>6 guesses) from ``opener``.

    Runs ``trials`` deterministic seeded rollouts starting from ``opener`` where
    hard-mode surviving candidates tied at the top greedy score (common in rhyming
    traps like ``_IGHT`` / ``_ATCH`` / ``_OUND``) are broken uniformly at random.
    """
    cleaned_target = str(target).strip().lower()
    eff_opener = opener if opener is not None else _extended_greedy_opener()
    if eff_opener == cleaned_target:
        return 0.0

    fb0 = tuple(wordle_feedback(eff_opener, cleaned_target))
    if vocab is None:
        cands0 = list(_opener_feedback_buckets(eff_opener).get(fb0, ()))
        if cleaned_target not in cands0:
            cands0.append(cleaned_target)
    else:
        pool = list(vocab)
        if cleaned_target not in pool:
            pool.append(cleaned_target)
        cands0 = [w for w in pool if tuple(wordle_feedback(eff_opener, w)) == fb0]

    rng = random.Random(seed)
    n_trials = max(1, int(trials))
    failures = 0
    for _ in range(n_trials):
        cands = cands0
        solved = False
        for _step in range(2, WORDLE_MAX_GUESSES + 1):
            if not cands:
                break
            tied = _select_greedy_ties(cands)
            guess = tied[0] if len(tied) == 1 else rng.choice(tied)
            if guess == cleaned_target:
                solved = True
                break
            fb = wordle_feedback(guess, cleaned_target)
            cands = [w for w in cands if wordle_feedback(guess, w) == fb]
        if not solved:
            failures += 1
    return round(failures / float(n_trials), 4)


@lru_cache(maxsize=4)
def select_adversarial_wordle_targets(
    min_failure_rate: float = ADVERSARIAL_MIN_FAILURE_RATE,
    *,
    opener: str | None = None,
    trials: int = 25,
) -> tuple[dict[str, Any], ...]:
    """Select rhyming-family Wordle targets whose greedy hard-mode failure rate >= ``min_failure_rate``."""
    answers = load_wordle_answer_words()
    eff_opener = opener if opener is not None else _extended_greedy_opener()
    selected: list[dict[str, Any]] = []
    for word in answers:
        fam = match_rhyming_family(word, RHYMING_FAMILIES)
        if fam is None:
            continue
        fail_rate = greedy_hard_mode_failure_rate(
            word,
            vocab=None,
            opener=eff_opener,
            trials=trials,
            seed=42,
        )
        if fail_rate >= float(min_failure_rate):
            selected.append(
                {
                    "word": word,
                    "rhyming_family": fam,
                    "greedy_hard_mode_failure_rate": fail_rate,
                }
            )
    selected.sort(
        key=lambda item: (-float(item["greedy_hard_mode_failure_rate"]), str(item["word"]))
    )
    return tuple(selected)


def generate_wordle_tasks(
    count: int,
    *,
    seed: int = 42,
    difficulty: str = "mixed",
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    reward_shape: RewardShape = REWARD_SHAPE_BINARY,
    hard_mode: bool | None = None,
    enforce_dictionary: bool = True,
    adversarial: bool | None = None,
    seal_secret: bytes | str | None = None,
) -> ProceduralBatch:
    """Deterministically sample, tier-calibrate, and package Wordle tasks for INV-2 sealing."""
    eff_splits = validate_count_and_splits(count, splits)
    raw_diff = str(difficulty or "").strip().lower()
    is_adversarial_tier = raw_diff == "adversarial"
    eff_difficulty = "hard" if is_adversarial_tier else normalize_difficulty(difficulty)
    eff_secret = resolve_seal_secret(seal_secret)
    tiers_seq = plan_tier_sequence(count, eff_difficulty)

    use_adversarial = (
        bool(adversarial)
        if adversarial is not None
        else (is_adversarial_tier or eff_difficulty == "hard")
    )

    vocab = load_enable5_words()
    answer_vocab = load_wordle_answer_words()
    tier_buckets = partition_wordle_tiers()

    adversarial_meta_by_word: dict[str, dict[str, Any]] = {}
    if use_adversarial:
        adv_entries = select_adversarial_wordle_targets(
            min_failure_rate=ADVERSARIAL_MIN_FAILURE_RATE,
        )
        adv_pool = [str(e["word"]) for e in adv_entries]
        for e in adv_entries:
            adversarial_meta_by_word[str(e["word"])] = e
        needed_hard = tiers_seq.count("hard")
        if needed_hard > len(adv_pool):
            raise ValueError(
                f"requested {needed_hard} adversarial Wordle tasks, but only "
                f"{len(adv_pool)} rhyming-family targets meet greedy failure rate "
                f">= {ADVERSARIAL_MIN_FAILURE_RATE:.2f}"
            )
        tier_buckets = {**tier_buckets, "hard": tuple(adv_pool)}

    needed_per_tier = Counter(tiers_seq)
    for tier_name, needed in needed_per_tier.items():
        avail = len(tier_buckets[tier_name])
        if needed > avail:
            raise ValueError(
                f"requested {needed} {tier_name!r} Wordle tasks, but dictionary tier has only {avail} words"
            )

    sampled_by_tier: dict[str, list[str]] = {}
    for tier_name in DIFFICULTY_TIERS:
        needed = needed_per_tier.get(tier_name, 0)
        if needed <= 0:
            sampled_by_tier[tier_name] = []
            continue
        rng = random.Random(
            derive_seed(seed, "wordle", raw_diff, tier_name, seal_secret=eff_secret)
        )
        sampled_by_tier[tier_name] = rng.sample(list(tier_buckets[tier_name]), needed)

    tier_cursors = {t: 0 for t in DIFFICULTY_TIERS}
    task_ids = [f"wordle-synth-{idx:04d}" for idx in range(1, count + 1)]
    split_map = plan_procedural_splits(
        task_ids, eff_splits, seed=seed, seal_secret=eff_secret
    )

    opener = _extended_greedy_opener() if use_adversarial else _default_greedy_opener()
    benchmark_id = "synth-wordle"
    tasks_records: list[dict[str, Any]] = []
    agent_tasks: dict[str, dict[str, Any]] = {}
    world_inits: dict[str, dict[str, Any]] = {}
    verifier_tasks: dict[str, dict[str, Any]] = {}
    tier_by_task_id: dict[str, str] = {}
    per_tier_metrics: dict[str, list[dict[str, Any]]] = {t: [] for t in DIFFICULTY_TIERS}
    quality_stats = QualityStats(attempted=count, accepted=count)

    for tid, tier in zip(task_ids, tiers_seq, strict=True):
        word = sampled_by_tier[tier][tier_cursors[tier]]
        tier_cursors[tier] += 1
        split = split_map[tid]
        rarity = word_difficulty_score(word)
        task_hard_mode = (
            bool(hard_mode)
            if hard_mode is not None
            else (tier == "hard" or use_adversarial)
        )
        guesses, solved_in_6 = solve_wordle_greedy(
            word,
            answer_vocab if use_adversarial else vocab,
            opener=opener,
            hard_mode=task_hard_mode,
        )
        adv_info = adversarial_meta_by_word.get(word)
        fam = (
            str(adv_info["rhyming_family"])
            if adv_info is not None
            else match_rhyming_family(word, RHYMING_FAMILIES)
        )
        hm_fail_rate = (
            float(adv_info["greedy_hard_mode_failure_rate"])
            if adv_info is not None
            else (
                greedy_hard_mode_failure_rate(word, opener=opener)
                if task_hard_mode
                else None
            )
        )

        hard_note = (
            " HARD MODE is active: every revealed green letter must stay in its exact position, "
            "and every revealed yellow letter must be reused in all subsequent guesses; "
            "violating hard mode rejects the guess and still consumes a turn."
            if task_hard_mode
            else ""
        )
        wordle_prompt = (
            f"Play Wordle! Guess the secret {WORDLE_WORD_LENGTH}-letter English word "
            f"within {WORDLE_MAX_GUESSES} guesses.{hard_note}\n"
            "Call guess(word=...) with a valid 5-letter lowercase English dictionary word to "
            "receive per-letter feedback (correct, present, absent), or get_state() to review your board."
        )

        tier_by_task_id[tid] = tier
        agent_tasks[tid] = {
            "task_id": tid,
            "benchmark_id": benchmark_id,
            "split": split,
            "domain": "wordle",
            "prompt": wordle_prompt,
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": WORDLE_MAX_GUESSES,
            "metadata": {
                "game": "wordle",
                "word_length": WORDLE_WORD_LENGTH,
                "hard_mode": task_hard_mode,
                "enforce_dictionary": bool(enforce_dictionary),
            },
        }
        world_inits[tid] = {
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": WORDLE_MAX_GUESSES,
            "hard_mode": task_hard_mode,
            "enforce_dictionary": bool(enforce_dictionary),
        }
        verifier_tasks[tid] = {
            "task_id": tid,
            "answer_sha256": hashlib.sha256(word.encode("utf-8")).hexdigest(),
            "target_word": word,
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": WORDLE_MAX_GUESSES,
            "hard_mode": task_hard_mode,
            "enforce_dictionary": bool(enforce_dictionary),
            "known_failure": False,
            "expected_verdict": "pass",
        }
        rec = {
            "task_id": tid,
            "split": split,
            "tier": tier,
            "target_word": word,
            "rarity_score": rarity,
            "has_repeated_letters": len(set(word)) < WORDLE_WORD_LENGTH,
            "greedy_guesses": guesses,
            "greedy_solved_within_6": solved_in_6,
            "hard_mode": task_hard_mode,
            "adversarial": use_adversarial,
            "rhyming_family": fam,
            "word_family": fam,
            "greedy_failure_rate": hm_fail_rate,
            "greedy_hard_mode_failure_rate": hm_fail_rate,
        }
        tasks_records.append(rec)
        per_tier_metrics[tier].append(rec)

    difficulty_curve: dict[str, dict[str, Any]] = {}
    for tier in DIFFICULTY_TIERS:
        items = per_tier_metrics[tier]
        if not items:
            continue
        n = len(items)
        avg_guesses = sum(int(r["greedy_guesses"]) for r in items) / float(n)
        solve_rate = sum(1.0 for r in items if r["greedy_solved_within_6"]) / float(n)
        avg_rarity = sum(float(r["rarity_score"]) for r in items) / float(n)
        rep_frac = sum(1.0 for r in items if r["has_repeated_letters"]) / float(n)
        hm_rates = [
            float(r["greedy_hard_mode_failure_rate"])
            for r in items
            if r["greedy_hard_mode_failure_rate"] is not None
        ]
        difficulty_curve[tier] = {
            "count": n,
            "avg_guesses": round(avg_guesses, 4),
            "solve_rate_within_6": round(solve_rate, 4),
            "avg_rarity_score": round(avg_rarity, 4),
            "repeated_letter_fraction": round(rep_frac, 4),
            "avg_hard_mode_failure_rate": (
                round(sum(hm_rates) / float(len(hm_rates)), 4) if hm_rates else None
            ),
        }

    split_counts = count_splits(split_map)
    tier_counts = count_tiers(tier_by_task_id)
    runner_hard_mode = (
        bool(hard_mode) if hard_mode is not None else bool(use_adversarial)
    )
    proofs: dict[str, Any] = {
        "domain": "wordle",
        "dictionary": "public_domain_wordle_lists_v2",
        "dictionary_size": WORDLE_ANSWER_COUNT,
        "allowed_guesses_size": WORDLE_ALLOWED_GUESS_COUNT,
        "enable5_size": len(vocab),
        "seed": int(seed),
        "seal_secret_hex": eff_secret.hex(),
        "difficulty": raw_diff,
        "hard_mode": runner_hard_mode,
        "enforce_dictionary": bool(enforce_dictionary),
        "adversarial": use_adversarial,
        "reward_shape": reward_shape,
        "greedy_opener": opener,
        "split_counts": split_counts,
        "tier_counts": tier_counts,
        "difficulty_curve": difficulty_curve,
        "solver_statuses": {"greedy_calibrated": count},
        "quality_stats": quality_stats.to_dict(),
    }

    def _build_runner() -> StatefulGameRunner:
        return StatefulGameRunner(
            benchmark_id=benchmark_id,
            upstream_revision=PROCEDURAL_UPSTREAM_REVISION,
            reward_shape=reward_shape,
            hard_mode=runner_hard_mode,
            enforce_dictionary=bool(enforce_dictionary),
            _agent_tasks=agent_tasks,
            _world_inits=world_inits,
            _verifier_tasks=verifier_tasks,
            _source_mode="synthetic_procedural",
        )

    return ProceduralBatch(
        domain="wordle",
        benchmark_id=benchmark_id,
        seed=int(seed),
        difficulty=eff_difficulty,
        splits=eff_splits,
        tasks=tasks_records,
        task_ids=task_ids,
        split_by_task_id=split_map,
        tier_by_task_id=tier_by_task_id,
        split_counts=split_counts,
        tier_counts=tier_counts,
        difficulty_curve=difficulty_curve,
        proofs=proofs,
        quality_stats=quality_stats,
        _runner_factory=_build_runner,
    )


__all__ = [
    "ADVERSARIAL_MIN_FAILURE_RATE",
    "ENGLISH_LETTER_FREQ",
    "REPEATED_LETTER_PENALTY",
    "RHYMING_FAMILIES",
    "TRIPLE_LETTER_PENALTY",
    "WORDLE_ALLOWED_GUESS_COUNT",
    "WORDLE_ANSWER_COUNT",
    "check_wordle_hard_mode",
    "generate_wordle_tasks",
    "greedy_hard_mode_failure_rate",
    "load_enable5_words",
    "load_wordle_allowed_guesses",
    "load_wordle_answer_words",
    "match_rhyming_family",
    "partition_wordle_tiers",
    "select_adversarial_wordle_targets",
    "solve_wordle_greedy",
    "word_difficulty_score",
]
