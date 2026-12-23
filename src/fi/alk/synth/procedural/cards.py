"""On-demand procedural Card Arithmetic task generator wrapping ALK's Scott Wu engine.

Zero optional solver dependencies (pure stdlib + ``_cards/tasks.py`` + ``_cards/solver.py``
+ ``CardArithmeticRunner``). Preserves strict INV-2 isolation: verified reference solutions
live exclusively in ``suite_release.tar.gz`` and never appear in ``environment_release.tar.gz``.
"""

from __future__ import annotations

import random
import time
from typing import Any

from ...bench.runners._cards.expr import check, steps, to_text
from ...bench.runners._cards.solver import CardSolverTimeoutError, solve
from ...bench.runners._cards.tasks import (
    LEVELS,
    MAX_CARDS,
    MIN_CARDS,
    Card,
    deal_key,
    make_task,
)
from ...bench.runners.card_arithmetic import (
    REWARD_SHAPE_BINARY,
    CardArithmeticRunner,
    CardTaskDefinition,
    RewardShape,
)
from ..quality import QualityGateResult, QualityStats, run_with_rejection_sampling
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

CARDS_TIER_TO_LEVELS: dict[str, tuple[str, ...]] = {
    "easy": ("24",),
    "medium": ("three-digit",),
    "hard": ("year", "four-digit"),
}

_PROMPT_EXAMPLE_EXPR = "(3 + 5) * 2 - 1"
_MAX_DEAL_RETRIES = 8


def generate_card_tasks(
    count: int,
    *,
    seed: int = 42,
    difficulty: str = "mixed",
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    n_cards: int | None = None,
    reward_shape: RewardShape = REWARD_SHAPE_BINARY,
    solver_time_limit: float | None = 2.0,
    seal_secret: bytes | str | None = None,
) -> ProceduralBatch:
    """Generate and solver-verify procedural card-arithmetic tasks across canonical levels."""
    eff_splits = validate_count_and_splits(count, splits)
    eff_difficulty = normalize_difficulty(difficulty)
    eff_secret = resolve_seal_secret(seal_secret)
    if n_cards is not None:
        if isinstance(n_cards, bool) or not isinstance(n_cards, int):
            raise ValueError(f"n_cards must be an integer, got {n_cards!r}")
        if not MIN_CARDS <= n_cards <= MAX_CARDS:
            raise ValueError(
                f"n_cards must be between {MIN_CARDS} and {MAX_CARDS}, got {n_cards}"
            )

    tiers_seq = plan_tier_sequence(count, eff_difficulty)
    task_ids = [f"cards-synth-{idx:04d}" for idx in range(1, count + 1)]
    split_map = plan_procedural_splits(
        task_ids, eff_splits, seed=seed, seal_secret=eff_secret
    )

    seen_deal_keys: set[tuple[int, tuple[int, ...]]] = set()
    tier_counters = {t: 0 for t in DIFFICULTY_TIERS}
    task_defs: list[CardTaskDefinition] = []
    tier_by_task_id: dict[str, str] = {}
    per_tier_metrics: dict[str, list[dict[str, Any]]] = {t: [] for t in DIFFICULTY_TIERS}
    per_tier_timing_ms: dict[str, list[float]] = {t: [] for t in DIFFICULTY_TIERS}
    quality_stats = QualityStats()

    for idx, (tid, tier) in enumerate(zip(task_ids, tiers_seq, strict=True)):
        level_choices = CARDS_TIER_TO_LEVELS[tier]
        level = level_choices[tier_counters[tier] % len(level_choices)]
        tier_counters[tier] += 1
        split = split_map[tid]
        base_task_seed = derive_seed(
            seed, "cards", eff_difficulty, idx, tid, seal_secret=eff_secret
        )

        def _make_candidate(
            attempt_seed: int,
            *,
            _level: str = level,
            _tid: str = tid,
        ) -> tuple[dict[str, Any] | None, float, str | None]:
            rng = random.Random(attempt_seed)
            t0 = time.perf_counter()
            try:
                raw = make_task(
                    rng,
                    level=_level,
                    n_cards=n_cards,
                    task_id=_tid,
                    time_limit=solver_time_limit,
                )
            except (ValueError, CardSolverTimeoutError) as exc:
                return None, (time.perf_counter() - t0) * 1000.0, f"make_task_failed:{type(exc).__name__}"

            card_values = [int(c["rank"]) for c in raw["cards"]]
            target = int(raw["target"])
            try:
                tree = solve(card_values, target, time_limit=solver_time_limit)
            except CardSolverTimeoutError:
                return None, (time.perf_counter() - t0) * 1000.0, "solver_timeout"
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if tree is None:
                return None, elapsed_ms, "unsolvable_deal"

            sol_text = to_text(tree)
            sol_steps = steps(tree)
            chk = check(sol_text, card_values, target)
            if not chk.exact:
                return None, elapsed_ms, "solution_check_failed"
            raw["solution"] = sol_text
            raw["solution_steps"] = sol_steps
            return raw, elapsed_ms, None

        def _check_candidate(
            cand: tuple[dict[str, Any] | None, float, str | None],
        ) -> QualityGateResult:
            raw, _elapsed_ms, err = cand
            if raw is None:
                return QualityGateResult.reject(err or "deal_generation_failed")
            dk = deal_key(raw)
            if dk in seen_deal_keys:
                return QualityGateResult.reject("duplicate_deal_key")
            if str(raw.get("solution") or "").strip() == _PROMPT_EXAMPLE_EXPR:
                return QualityGateResult.reject("prompt_example_collision")
            return QualityGateResult.ok()

        accepted, result, _ = run_with_rejection_sampling(
            _make_candidate,
            _check_candidate,
            base_seed=base_task_seed,
            max_retries=_MAX_DEAL_RETRIES,
            stats=quality_stats,
        )
        if accepted is None or accepted[0] is None:
            raise RuntimeError(
                f"failed to generate solvable unique card task {tid!r} (tier={tier}, level={level}): "
                f"{result.reason}"
            )

        raw_task, elapsed_ms, _ = accepted
        seen_deal_keys.add(deal_key(raw_task))
        cards = tuple(Card.from_dict(c) for c in raw_task["cards"])
        td = CardTaskDefinition(
            task_id=tid,
            level=level,
            target=int(raw_task["target"]),
            cards=cards,
            split=split,
            solution=str(raw_task["solution"]),
            solution_steps=tuple(str(s) for s in raw_task["solution_steps"]),
        )
        task_defs.append(td)
        tier_by_task_id[tid] = tier
        per_tier_timing_ms[tier].append(elapsed_ms)
        per_tier_metrics[tier].append(
            {
                "task_id": tid,
                "level": level,
                "n_cards": len(cards),
                "target": int(raw_task["target"]),
                "solution_steps": len(td.solution_steps),
            }
        )

    difficulty_curve: dict[str, dict[str, Any]] = {}
    timing_per_tier: dict[str, float] = {}
    for tier in DIFFICULTY_TIERS:
        items = per_tier_metrics[tier]
        if not items:
            continue
        n = len(items)
        difficulty_curve[tier] = {
            "count": n,
            "levels": sorted({str(r["level"]) for r in items}),
            "avg_cards": round(sum(int(r["n_cards"]) for r in items) / float(n), 2),
            "avg_target": round(sum(int(r["target"]) for r in items) / float(n), 2),
            "avg_solution_steps": round(
                sum(int(r["solution_steps"]) for r in items) / float(n), 2
            ),
        }
        timing_per_tier[tier] = round(sum(per_tier_timing_ms[tier]) / float(n), 3)

    timing = {
        "avg_solve_time_ms_by_tier": timing_per_tier,
        "total_solve_time_ms": round(
            sum(ms for vals in per_tier_timing_ms.values() for ms in vals), 3
        ),
    }

    split_counts = count_splits(split_map)
    tier_counts = count_tiers(tier_by_task_id)
    proofs: dict[str, Any] = {
        "domain": "card_arithmetic",
        "seed": int(seed),
        "seal_secret_hex": eff_secret.hex(),
        "difficulty": eff_difficulty,
        "n_cards_override": n_cards,
        "reward_shape": reward_shape,
        "levels_catalog": sorted(LEVELS.keys()),
        "split_counts": split_counts,
        "tier_counts": tier_counts,
        "difficulty_curve": difficulty_curve,
        "solver_statuses": {"SOLVED_EXACT": len(task_defs)},
        "quality_stats": quality_stats.to_dict(),
    }

    frozen_defs = tuple(task_defs)

    def _build_runner() -> CardArithmeticRunner:
        return CardArithmeticRunner(
            benchmark_id="synth-card-arithmetic",
            upstream_revision=PROCEDURAL_UPSTREAM_REVISION,
            reward_shape=reward_shape,
            tasks=frozen_defs,
            _source_mode="synthetic_procedural",
        )

    return ProceduralBatch(
        domain="card_arithmetic",
        benchmark_id="synth-card-arithmetic",
        seed=int(seed),
        difficulty=eff_difficulty,
        splits=eff_splits,
        tasks=task_defs,
        task_ids=task_ids,
        split_by_task_id=split_map,
        tier_by_task_id=tier_by_task_id,
        split_counts=split_counts,
        tier_counts=tier_counts,
        difficulty_curve=difficulty_curve,
        proofs=proofs,
        quality_stats=quality_stats,
        _runner_factory=_build_runner,
        timing=timing,
    )


__all__ = [
    "CARDS_TIER_TO_LEVELS",
    "generate_card_tasks",
]
