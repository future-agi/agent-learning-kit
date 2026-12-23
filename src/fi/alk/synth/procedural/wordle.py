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
from collections.abc import Sequence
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


def _select_greedy_guess(candidates: Sequence[str]) -> str:
    """Pick the highest-information candidate by positional + distinct letter coverage."""
    if len(candidates) == 1:
        return candidates[0]
    pos_freq: list[Counter[str]] = [Counter() for _ in range(WORDLE_WORD_LENGTH)]
    overall_freq: Counter[str] = Counter()
    for w in candidates:
        for idx, ch in enumerate(w):
            pos_freq[idx][ch] += 1
        for ch in set(w):
            overall_freq[ch] += 1

    best_word = candidates[0]
    best_score = -1.0
    for w in candidates:
        pos_score = sum(pos_freq[idx][ch] for idx, ch in enumerate(w))
        cov_score = sum(overall_freq[ch] for ch in set(w))
        total = pos_score * 1.5 + cov_score
        if total > best_score or (total == best_score and w < best_word):
            best_score = total
            best_word = w
    return best_word


@lru_cache(maxsize=1)
def _default_greedy_opener() -> str:
    return _select_greedy_guess(load_enable5_words())


def solve_wordle_greedy(
    target: str,
    vocab: Sequence[str] | None = None,
    *,
    opener: str | None = None,
    max_steps: int = 10,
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

    for step_num in range(1, max(WORDLE_MAX_GUESSES, int(max_steps)) + 1):
        if guess == cleaned_target:
            return step_num, step_num <= WORDLE_MAX_GUESSES
        fb = wordle_feedback(guess, cleaned_target)
        candidates = [w for w in candidates if wordle_feedback(guess, w) == fb]
        if not candidates:
            return step_num + 1, False
        guess = _select_greedy_guess(candidates)
    return max_steps + 1, False


def generate_wordle_tasks(
    count: int,
    *,
    seed: int = 42,
    difficulty: str = "mixed",
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    reward_shape: RewardShape = REWARD_SHAPE_BINARY,
    seal_secret: bytes | str | None = None,
) -> ProceduralBatch:
    """Deterministically sample, tier-calibrate, and package Wordle tasks for INV-2 sealing."""
    eff_splits = validate_count_and_splits(count, splits)
    eff_difficulty = normalize_difficulty(difficulty)
    eff_secret = resolve_seal_secret(seal_secret)
    tiers_seq = plan_tier_sequence(count, eff_difficulty)

    vocab = load_enable5_words()
    tier_buckets = partition_wordle_tiers()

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
            derive_seed(seed, "wordle", eff_difficulty, tier_name, seal_secret=eff_secret)
        )
        sampled_by_tier[tier_name] = rng.sample(list(tier_buckets[tier_name]), needed)

    tier_cursors = {t: 0 for t in DIFFICULTY_TIERS}
    task_ids = [f"wordle-synth-{idx:04d}" for idx in range(1, count + 1)]
    split_map = plan_procedural_splits(
        task_ids, eff_splits, seed=seed, seal_secret=eff_secret
    )

    opener = _default_greedy_opener()
    benchmark_id = "synth-wordle"
    wordle_prompt = (
        f"Play Wordle! Guess the secret {WORDLE_WORD_LENGTH}-letter English word "
        f"within {WORDLE_MAX_GUESSES} guesses.\n"
        "Call guess(word=...) with a 5-letter lowercase word to receive per-letter "
        "feedback (correct, present, absent), or get_state() to review your board."
    )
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
        guesses, solved_in_6 = solve_wordle_greedy(word, vocab, opener=opener)

        tier_by_task_id[tid] = tier
        agent_tasks[tid] = {
            "task_id": tid,
            "benchmark_id": benchmark_id,
            "split": split,
            "domain": "wordle",
            "prompt": wordle_prompt,
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": WORDLE_MAX_GUESSES,
            "metadata": {"game": "wordle", "word_length": WORDLE_WORD_LENGTH},
        }
        world_inits[tid] = {
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": WORDLE_MAX_GUESSES,
        }
        verifier_tasks[tid] = {
            "task_id": tid,
            "answer_sha256": hashlib.sha256(word.encode("utf-8")).hexdigest(),
            "target_word": word,
            "word_length": WORDLE_WORD_LENGTH,
            "max_guesses": WORDLE_MAX_GUESSES,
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
        difficulty_curve[tier] = {
            "count": n,
            "avg_guesses": round(avg_guesses, 4),
            "solve_rate_within_6": round(solve_rate, 4),
            "avg_rarity_score": round(avg_rarity, 4),
            "repeated_letter_fraction": round(rep_frac, 4),
        }

    split_counts = count_splits(split_map)
    tier_counts = count_tiers(tier_by_task_id)
    proofs: dict[str, Any] = {
        "domain": "wordle",
        "dictionary": "enable5_public_domain",
        "dictionary_size": len(vocab),
        "seed": int(seed),
        "seal_secret_hex": eff_secret.hex(),
        "difficulty": eff_difficulty,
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
    "ENGLISH_LETTER_FREQ",
    "REPEATED_LETTER_PENALTY",
    "TRIPLE_LETTER_PENALTY",
    "generate_wordle_tasks",
    "load_enable5_words",
    "partition_wordle_tiers",
    "solve_wordle_greedy",
    "word_difficulty_score",
]
