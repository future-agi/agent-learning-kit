"""On-demand procedural Card Arithmetic task generator wrapping ALK's Scott Wu engine.

Zero optional solver dependencies (pure stdlib + ``_cards/tasks.py`` + ``_cards/solver.py``
+ ``CardArithmeticRunner``). Preserves strict INV-2 isolation: verified reference solutions
live exclusively in ``suite_release.tar.gz`` and never appear in ``environment_release.tar.gz``.
"""

from __future__ import annotations

from fractions import Fraction
import random
import time
from typing import Any

from ...bench.runners._cards.expr import check, steps, to_text
from ...bench.runners._cards.solver import (
    CardSolverTimeoutError,
    _reach_small,
    count_solutions,
    requires_fraction,
    solve,
)
from ...bench.runners._cards.tasks import (
    LEVELS,
    MAX_CARDS,
    MIN_CARDS,
    Card,
    deal,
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
    "fraction_trap": ("fraction_trap",),
    "prime_target": ("prime_target",),
}
HARD_CARD_TIERS: frozenset[str] = frozenset({"fraction_trap", "prime_target"})


def _is_prime(n: int) -> bool:
    if n < 2:
        return False
    if n == 2:
        return True
    if n % 2 == 0:
        return False
    d = 3
    while d * d <= n:
        if n % d == 0:
            return False
        d += 2
    return True


PRIME_TARGETS_101_997: tuple[int, ...] = tuple(
    n for n in range(101, 998) if _is_prime(n)
)
_PRIME_TARGET_SET: frozenset[int] = frozenset(PRIME_TARGETS_101_997)

_PROMPT_EXAMPLE_EXPR = "(3 + 5) * 2 - 1"
_MAX_DEAL_RETRIES = 8
_MAX_HARD_DEAL_ATTEMPTS = 250


def _collect_fraction_trap_candidates_5(ordered: tuple[int, ...]) -> list[int]:
    """Collect integer targets in 12..300 reachable via fractional intermediates from 5 cards."""
    cands: set[int] = set()
    seen_first: set[int] = set()
    for idx in range(5):
        a_int = ordered[idx]
        if a_int in seen_first:
            continue
        seen_first.add(a_int)
        a = Fraction(a_int)
        rest = tuple(ordered[j] for j in range(5) if j != idx)
        rat_map = _reach_small(rest, False)
        for v in rat_map:
            if v.denominator == 1:
                continue
            for res in (a + v, a * v, a - v, v - a):
                if res.denominator == 1 and 12 <= res.numerator <= 300:
                    cands.add(int(res.numerator))
            if v:
                res = a / v
                if res.denominator == 1 and 12 <= res.numerator <= 300:
                    cands.add(int(res.numerator))
            if a:
                res = v / a
                if res.denominator == 1 and 12 <= res.numerator <= 300:
                    cands.add(int(res.numerator))
    return sorted(cands)


def _collect_reachable_primes(ordered: tuple[int, ...], rng: random.Random) -> list[int]:
    """Collect reachable prime targets in 101..997 from a 5- or 6-card hand."""
    n = len(ordered)
    primes_found: set[int] = set()
    if n == 5:
        for idx in range(5):
            a = Fraction(ordered[idx])
            rest = tuple(ordered[j] for j in range(5) if j != idx)
            for integers in (True, False):
                rmap = _reach_small(rest, integers)
                for v in rmap:
                    for res in (a + v, a * v, a - v, v - a):
                        if res.denominator == 1 and res.numerator in _PRIME_TARGET_SET:
                            primes_found.add(int(res.numerator))
                    if v:
                        res = a / v
                        if res.denominator == 1 and res.numerator in _PRIME_TARGET_SET:
                            primes_found.add(int(res.numerator))
                    if a:
                        res = v / a
                        if res.denominator == 1 and res.numerator in _PRIME_TARGET_SET:
                            primes_found.add(int(res.numerator))
                if len(primes_found) >= 24:
                    break
            if len(primes_found) >= 24:
                break
    elif n == 6:
        # Split into 2 + 4 (both cached in _reach_small!) for fast prime discovery.
        indices = list(range(6))
        rng.shuffle(indices)
        left_idx = set(indices[:2])
        left = tuple(sorted(ordered[i] for i in left_idx))
        right = tuple(sorted(ordered[i] for i in range(6) if i not in left_idx))
        lmap = _reach_small(left, True)
        rmap = _reach_small(right, True)
        for a in lmap:
            for b in rmap:
                for res in (a + b, a * b, a - b, b - a):
                    if res.denominator == 1 and res.numerator in _PRIME_TARGET_SET:
                        primes_found.add(int(res.numerator))
                if b:
                    res = a / b
                    if res.denominator == 1 and res.numerator in _PRIME_TARGET_SET:
                        primes_found.add(int(res.numerator))
                if a:
                    res = b / a
                    if res.denominator == 1 and res.numerator in _PRIME_TARGET_SET:
                        primes_found.add(int(res.numerator))
                if len(primes_found) >= 32:
                    break
            if len(primes_found) >= 32:
                break
    out = sorted(primes_found)
    rng.shuffle(out)
    return out


def make_hard_card_task(
    rng: random.Random,
    *,
    level: str,
    n_cards: int | None = None,
    task_id: str | None = None,
    time_limit: float | None = 2.0,
) -> dict[str, Any]:
    """Generate a verified ``fraction_trap`` or ``prime_target`` hard card-arithmetic deal."""
    if level == "fraction_trap":
        if n_cards is not None and n_cards not in (4, 5):
            raise ValueError(f"fraction_trap requires 4 or 5 cards, got {n_cards}")
        for _ in range(_MAX_HARD_DEAL_ATTEMPTS):
            n = n_cards if n_cards is not None else rng.choice((4, 5))
            cards = deal(n, rng)
            ranks = [c.rank for c in cards]
            ordered = tuple(sorted(ranks))
            if n == 4:
                int_map = _reach_small(ordered, True)
                rat_map = _reach_small(ordered, False)
                candidates = [
                    int(v.numerator)
                    for v in rat_map
                    if v.denominator == 1 and 12 <= v.numerator <= 200 and v not in int_map
                ]
                candidates.sort()
                rng.shuffle(candidates)
            else:
                candidates = _collect_fraction_trap_candidates_5(ordered)
                rng.shuffle(candidates)
                candidates = candidates[:35]

            for target in candidates:
                try:
                    if not requires_fraction(ranks, target, time_limit=time_limit):
                        continue
                    sol_count = count_solutions(ranks, target, cap=4, time_limit=time_limit)
                    if not (1 <= sol_count <= 3):
                        continue
                    tree = solve(ranks, target, time_limit=time_limit)
                except CardSolverTimeoutError:
                    continue
                if tree is None:
                    continue
                sol_text = to_text(tree)
                if not check(sol_text, ranks, target).exact:
                    continue
                return {
                    "id": task_id or f"fraction_trap-{target}-" + "".join(c.label for c in cards),
                    "level": "fraction_trap",
                    "target": target,
                    "cards": [c.to_dict() for c in cards],
                    "solution": sol_text,
                    "solution_steps": steps(tree),
                    "solution_count": sol_count,
                    "requires_fraction": True,
                }
        raise ValueError("failed to generate fraction_trap card deal within attempt budget")

    if level == "prime_target":
        if n_cards is not None and n_cards not in (5, 6):
            raise ValueError(f"prime_target requires 5 or 6 cards, got {n_cards}")
        for _ in range(_MAX_HARD_DEAL_ATTEMPTS):
            n = n_cards if n_cards is not None else rng.choice((5, 6))
            cards = deal(n, rng)
            ranks = [c.rank for c in cards]
            ordered = tuple(sorted(ranks))
            candidates = _collect_reachable_primes(ordered, rng)[:30]
            for target in candidates:
                try:
                    sol_count = count_solutions(ranks, target, cap=6, time_limit=time_limit)
                    if not (1 <= sol_count <= 5):
                        continue
                    tree = solve(ranks, target, time_limit=time_limit)
                    req_frac = requires_fraction(ranks, target, time_limit=time_limit)
                except CardSolverTimeoutError:
                    continue
                if tree is None:
                    continue
                sol_text = to_text(tree)
                if not check(sol_text, ranks, target).exact:
                    continue
                return {
                    "id": task_id or f"prime_target-{target}-" + "".join(c.label for c in cards),
                    "level": "prime_target",
                    "target": target,
                    "cards": [c.to_dict() for c in cards],
                    "solution": sol_text,
                    "solution_steps": steps(tree),
                    "solution_count": sol_count,
                    "requires_fraction": bool(req_frac),
                }
        raise ValueError("failed to generate prime_target card deal within attempt budget")

    raise ValueError(f"unsupported hard card level {level!r}")


def generate_card_tasks(
    count: int,
    *,
    seed: int = 42,
    difficulty: str = "mixed",
    level: str | None = None,
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    n_cards: int | None = None,
    reward_shape: RewardShape = REWARD_SHAPE_BINARY,
    solver_time_limit: float | None = 2.0,
    seal_secret: bytes | str | None = None,
) -> ProceduralBatch:
    """Generate and solver-verify procedural card-arithmetic tasks across canonical and hard levels."""
    eff_splits = validate_count_and_splits(count, splits)
    raw_diff = str(difficulty or "").strip().lower()
    if raw_diff in HARD_CARD_TIERS:
        eff_difficulty: str = raw_diff
        tiers_seq = ["hard"] * count
        forced_level: str | None = raw_diff
    else:
        eff_difficulty = normalize_difficulty(difficulty)
        tiers_seq = plan_tier_sequence(count, eff_difficulty)
        forced_level = str(level).strip().lower() if level is not None else None

    if forced_level is not None and forced_level not in LEVELS and forced_level not in HARD_CARD_TIERS:
        raise ValueError(
            f"unknown card level {forced_level!r}; expected one of "
            f"{sorted((*LEVELS.keys(), *HARD_CARD_TIERS))}"
        )

    eff_secret = resolve_seal_secret(seal_secret)
    if n_cards is not None:
        if isinstance(n_cards, bool) or not isinstance(n_cards, int):
            raise ValueError(f"n_cards must be an integer, got {n_cards!r}")
        if not MIN_CARDS <= n_cards <= MAX_CARDS:
            raise ValueError(
                f"n_cards must be between {MIN_CARDS} and {MAX_CARDS}, got {n_cards}"
            )

    task_ids = [f"cards-synth-{idx:04d}" for idx in range(1, count + 1)]
    split_map = plan_procedural_splits(
        task_ids, eff_splits, seed=seed, seal_secret=eff_secret
    )

    seen_deal_keys: set[tuple[int, tuple[int, ...]]] = set()
    tier_counters = {t: 0 for t in DIFFICULTY_TIERS}
    task_defs: list[CardTaskDefinition] = []
    task_meta_by_id: dict[str, dict[str, Any]] = {}
    tier_by_task_id: dict[str, str] = {}
    per_tier_metrics: dict[str, list[dict[str, Any]]] = {t: [] for t in DIFFICULTY_TIERS}
    per_tier_timing_ms: dict[str, list[float]] = {t: [] for t in DIFFICULTY_TIERS}
    quality_stats = QualityStats()

    for idx, (tid, tier) in enumerate(zip(task_ids, tiers_seq, strict=True)):
        if forced_level is not None:
            chosen_level = forced_level
        else:
            level_choices = CARDS_TIER_TO_LEVELS[tier]
            chosen_level = level_choices[tier_counters[tier] % len(level_choices)]
        tier_counters[tier] += 1
        split = split_map[tid]
        base_task_seed = derive_seed(
            seed, "cards", eff_difficulty, chosen_level, idx, tid, seal_secret=eff_secret
        )

        def _make_candidate(
            attempt_seed: int,
            *,
            _level: str = chosen_level,
            _tid: str = tid,
        ) -> tuple[dict[str, Any] | None, float, str | None]:
            rng = random.Random(attempt_seed)
            t0 = time.perf_counter()
            if _level in HARD_CARD_TIERS:
                try:
                    raw = make_hard_card_task(
                        rng,
                        level=_level,
                        n_cards=n_cards,
                        task_id=_tid,
                        time_limit=solver_time_limit,
                    )
                except (ValueError, CardSolverTimeoutError) as exc:
                    return (
                        None,
                        (time.perf_counter() - t0) * 1000.0,
                        f"make_hard_task_failed:{type(exc).__name__}",
                    )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return raw, elapsed_ms, None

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

            req_frac: bool | None
            try:
                req_frac = requires_fraction(card_values, target, time_limit=solver_time_limit)
            except CardSolverTimeoutError:
                req_frac = None
            sol_count: int | None
            if len(card_values) <= 6:
                try:
                    sol_count = count_solutions(
                        card_values, target, cap=50, time_limit=solver_time_limit
                    )
                except CardSolverTimeoutError:
                    sol_count = None
            else:
                try:
                    sol_count = count_solutions(
                        card_values, target, cap=50, time_limit=0.05
                    )
                except CardSolverTimeoutError:
                    sol_count = None

            raw["solution"] = sol_text
            raw["solution_steps"] = sol_steps
            raw["solution_count"] = sol_count
            raw["requires_fraction"] = req_frac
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
                f"failed to generate solvable unique card task {tid!r} "
                f"(tier={tier}, level={chosen_level}): {result.reason}"
            )

        raw_task, elapsed_ms, _ = accepted
        seen_deal_keys.add(deal_key(raw_task))
        cards = tuple(Card.from_dict(c) for c in raw_task["cards"])
        td = CardTaskDefinition(
            task_id=tid,
            level=chosen_level,
            target=int(raw_task["target"]),
            cards=cards,
            split=split,
            solution=str(raw_task["solution"]),
            solution_steps=tuple(str(s) for s in raw_task["solution_steps"]),
        )
        sol_count_val = raw_task.get("solution_count")
        req_frac_val = raw_task.get("requires_fraction")
        task_meta_by_id[tid] = {
            "solution_count": sol_count_val,
            "requires_fraction": req_frac_val,
            "level": chosen_level,
        }
        task_defs.append(td)
        tier_by_task_id[tid] = tier
        per_tier_timing_ms[tier].append(elapsed_ms)
        per_tier_metrics[tier].append(
            {
                "task_id": tid,
                "level": chosen_level,
                "n_cards": len(cards),
                "target": int(raw_task["target"]),
                "solution_steps": len(td.solution_steps),
                "solution_count": sol_count_val,
                "requires_fraction": req_frac_val,
            }
        )

    difficulty_curve: dict[str, dict[str, Any]] = {}
    timing_per_tier: dict[str, float] = {}
    for tier in DIFFICULTY_TIERS:
        items = per_tier_metrics[tier]
        if not items:
            continue
        n = len(items)
        counted = [int(r["solution_count"]) for r in items if r["solution_count"] is not None]
        known_frac = [r["requires_fraction"] for r in items if r["requires_fraction"] is not None]
        difficulty_curve[tier] = {
            "count": n,
            "levels": sorted({str(r["level"]) for r in items}),
            "avg_cards": round(sum(int(r["n_cards"]) for r in items) / float(n), 2),
            "avg_target": round(sum(int(r["target"]) for r in items) / float(n), 2),
            "avg_solution_steps": round(
                sum(int(r["solution_steps"]) for r in items) / float(n), 2
            ),
            "avg_solution_count": (
                round(sum(counted) / float(len(counted)), 2) if counted else None
            ),
            "fraction_required_rate": (
                round(sum(1.0 for v in known_frac if v) / float(len(known_frac)), 4)
                if known_frac
                else None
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
        "level_override": forced_level,
        "n_cards_override": n_cards,
        "reward_shape": reward_shape,
        "levels_catalog": sorted((*LEVELS.keys(), *HARD_CARD_TIERS)),
        "split_counts": split_counts,
        "tier_counts": tier_counts,
        "difficulty_curve": difficulty_curve,
        "task_metadata": task_meta_by_id,
        "solver_statuses": {"SOLVED_EXACT": len(task_defs)},
        "quality_stats": quality_stats.to_dict(),
    }

    frozen_defs = tuple(task_defs)
    frozen_meta = dict(task_meta_by_id)

    def _build_runner() -> CardArithmeticRunner:
        benchmark_id = "synth-card-arithmetic"
        agent_tasks: dict[str, dict[str, Any]] = {}
        world_inits: dict[str, dict[str, Any]] = {}
        verifier_tasks: dict[str, dict[str, Any]] = {}
        for td in frozen_defs:
            agent_payload = td.to_agent_visible_dict(benchmark_id)
            tmeta = frozen_meta.get(td.task_id) or {}
            agent_payload["metadata"]["solution_count"] = tmeta.get("solution_count")
            agent_payload["metadata"]["requires_fraction"] = tmeta.get("requires_fraction")
            agent_tasks[td.task_id] = agent_payload
            world_inits[td.task_id] = {
                "level": td.level,
                "target": int(td.target),
                "cards": [c.to_dict() for c in td.cards],
                "card_values": td.card_values,
            }
            vf_payload = td.to_verifier_dict()
            vf_payload["solution_count"] = tmeta.get("solution_count")
            vf_payload["requires_fraction"] = tmeta.get("requires_fraction")
            verifier_tasks[td.task_id] = vf_payload
        return CardArithmeticRunner(
            benchmark_id=benchmark_id,
            upstream_revision=PROCEDURAL_UPSTREAM_REVISION,
            reward_shape=reward_shape,
            _agent_tasks=agent_tasks,
            _world_inits=world_inits,
            _verifier_tasks=verifier_tasks,
            _source_mode="synthetic_procedural",
        )

    batch_difficulty = eff_difficulty if eff_difficulty in ("easy", "medium", "hard", "mixed") else "hard"
    return ProceduralBatch(
        domain="card_arithmetic",
        benchmark_id="synth-card-arithmetic",
        seed=int(seed),
        difficulty=batch_difficulty,  # type: ignore[arg-type]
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
    "HARD_CARD_TIERS",
    "PRIME_TARGETS_101_997",
    "generate_card_tasks",
    "make_hard_card_task",
]
