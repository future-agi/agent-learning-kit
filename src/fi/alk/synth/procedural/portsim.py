"""On-demand procedural PortSim berth-planning task generator with CP-SAT optimality verification.

CRITICAL (Founder Decision #2):
- ``ortools`` is NEVER imported at module top level. It is imported lazily inside the
  PortSim solver call; when absent, a clear ``RuntimeError`` directs callers to install
  optional ``[bench-or]`` dependencies in SDK / sealer worker environments.
- Seals through ``DiscreteEventOpsRunner -> seal_release_bundle`` preserving strict INV-2
  isolation between ``environment_release.tar.gz`` and ``suite_release.tar.gz``.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from ...bench._errors import BenchError
from ...bench.runners.discrete_event import (
    DiscreteEventOpsRunner,
    portsim_pack_entry_to_task_pair,
)
from ...bench.sealers.berth_solver import (
    CRANE_RATE,
    GAP_K,
    QUAYS,
    BerthTask,
    Block,
    Ship,
    solve_reference,
    unavoidable_cost,
    week_start,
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

PORTSIM_TIER_PRESETS: dict[str, dict[str, Any]] = {
    "easy": {
        "vessels_range": (6, 8),
        "congestion": 0.55,
        "storm_windows_range": (0, 0),
        "closed_blocks": 0,
        "crane_outages": 0,
        "priority_fraction": 0.20,
    },
    "medium": {
        "vessels_range": (12, 14),
        "congestion": 0.68,
        "storm_windows_range": (1, 1),
        "closed_blocks": 1,
        "crane_outages": 0,
        "priority_fraction": 0.30,
    },
    "hard": {
        "vessels_range": (18, 22),
        "congestion": 0.72,
        "storm_windows_range": (2, 3),
        "closed_blocks": 2,
        "crane_outages": 0,
        "priority_fraction": 0.35,
    },
}

_QUAY_BERTH_COUNT: dict[str, int] = {"36A": 6, "24B": 5}

_VESSEL_PREFIXES: tuple[str, ...] = (
    "ATLANTIC",
    "BALTIC",
    "CELTIC",
    "DANUBE",
    "IBERIA",
    "LEVANTE",
    "NORDIC",
    "PACIFIC",
    "RHONE",
    "TAGUS",
    "TYRRHENIAN",
    "VISTULA",
)
_ORIGIN_PORTS: tuple[str, ...] = ("VALENCIA", "GENOA", "MARSEILLE", "ROTTERDAM", "ALGECIRAS", "PIRAEUS")
_DEST_PORTS: tuple[str, ...] = ("LIVORNO", "ANTWERP", "TANGIER", "GIOIA TAURO", "FOS", "HAMBURG")
_MAX_SOLVE_TRIES = 5
_COST_MATCH_TOL = 1e-6


def _require_ortools() -> None:
    try:
        import ortools  # noqa: F401, PLC0415
    except ImportError as exc:
        raise RuntimeError(
            "PortSim/AirOps procedural synthesis requires optional [bench-or] dependencies "
            "(ortools/highspy). Install agent-learning-kit[bench-or] in your SDK or "
            "Platform sealer worker environment."
        ) from exc


def _resolve_quays(quays: str | Sequence[str] | None) -> tuple[str, ...]:
    if quays is None:
        return tuple(sorted(QUAYS.keys()))
    raw = [quays] if isinstance(quays, str) else list(quays)
    resolved: list[str] = []
    for item in raw:
        code = str(item).strip().upper()
        if code not in QUAYS:
            raise ValueError(f"unknown PortSim quay {item!r}; expected one of {sorted(QUAYS)}")
        resolved.append(code)
    if not resolved:
        raise ValueError("quays must contain at least one valid quay code")
    return tuple(resolved)


def _sample_int_or_range(
    rng: random.Random,
    override: int | Sequence[int] | None,
    default_range: tuple[int, int],
    *,
    name: str,
    min_value: int,
) -> int:
    if override is None:
        return rng.randint(default_range[0], default_range[1])
    if isinstance(override, (tuple, list)):
        if len(override) != 2:
            raise ValueError(f"{name} range must be a 2-element (lo, hi) tuple or list")
        if isinstance(override[0], bool) or isinstance(override[1], bool):
            raise ValueError(f"{name} range bounds must be integers, got {override!r}")
        lo, hi = int(override[0]), int(override[1])
        if lo < min_value or hi < lo:
            raise ValueError(f"invalid {name} range {(lo, hi)!r}")
        return rng.randint(lo, hi)
    if isinstance(override, bool):
        raise ValueError(f"{name} must be an integer or (lo, hi) range, got {override!r}")
    val = int(override)
    if val < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {val}")
    return val


def build_procedural_portsim_task(
    task_id: str,
    *,
    split: str,
    tier: str,
    task_seed: int,
    quay_code: str,
    week: int,
    vessels: int | Sequence[int] | None = None,
    congestion: float | None = None,
    storm_windows: int | Sequence[int] | None = None,
) -> BerthTask:
    """Build one seeded, self-consistent discrete-berth ``BerthTask`` matching ``PortSimWorld``.

    Physics parity contract (so CP-SAT ``berth_solver`` and ``PortSimWorld`` agree 100% on
    both feasibility and objective cost):
    - Discrete 1-section berths (``sections=1`` per vessel, ``n_berths`` discrete berths on
      ``first_section..first_section + n_berths - 1``) so 2D quay no-overlap is identical to
      ``PortSimWorld`` per-berth no-overlap and ``closed_blocks`` checks.
    - ``due = arrival + handling``, ``planned_section = None``, ``berth_deadline = None``,
      ``workload = None``, ``min_cranes = max_cranes = std_cranes = 1`` so CP-SAT objective
      ``sum(weight * (departure - due))`` equals ``PortSimWorld`` ``charged_cost``
      ``sum(weight * ((start_h - eta) + (eff_end - raw_end)))`` identically.
    - Non-binding ``crane_pool`` with empty ``crane_outages`` and no ``max_moves_per_hour``
      so ``berth_solver`` enforces ``no_moves`` storm windows identically to ``PortSimWorld``
      without adding constraints that ``PortSimWorld`` does not grade.
    """
    preset = PORTSIM_TIER_PRESETS[tier]
    rng = random.Random(task_seed)
    q = QUAYS[quay_code]
    n_berths = _QUAY_BERTH_COUNT.get(quay_code, 3)
    first_section = q.first_section
    last_section = first_section + n_berths - 1

    n_vessels = _sample_int_or_range(
        rng, vessels, preset["vessels_range"], name="vessels", min_value=1
    )
    eff_congestion = float(congestion) if congestion is not None else float(preset["congestion"])
    if not math.isfinite(eff_congestion) or eff_congestion <= 0.0:
        raise ValueError(f"congestion must be a positive finite float, got {eff_congestion!r}")
    n_storms = _sample_int_or_range(
        rng,
        storm_windows,
        preset["storm_windows_range"],
        name="storm_windows",
        min_value=0,
    )

    # Generate ship specs first so horizon span scales accurately with berth congestion.
    raw_specs: list[dict[str, Any]] = []
    total_berth_hours = 0
    for _ in range(n_vessels):
        length_m = round(rng.uniform(140.0, 350.0), 1)
        handling = rng.randint(4, 10) if length_m < 260.0 else rng.randint(6, 12)
        total_berth_hours += handling
        raw_specs.append(
            {
                "length_m": length_m,
                "handling": handling,
            }
        )

    nominal_span = max(
        16,
        min(144, int(round(total_berth_hours / max(1.0, float(n_berths) * eff_congestion)))),
    )

    arrivals = sorted(rng.randint(2, nominal_span) for _ in range(n_vessels))
    ships: list[Ship] = []
    for sid, (arr, spec_d) in enumerate(zip(arrivals, raw_specs, strict=True)):
        handling = int(spec_d["handling"])
        is_priority = rng.random() < float(preset["priority_fraction"])
        weight = rng.choice((2, 3)) if is_priority else 1
        prefix = _VESSEL_PREFIXES[(sid + rng.randint(0, len(_VESSEL_PREFIXES) - 1)) % len(_VESSEL_PREFIXES)]
        ships.append(
            Ship(
                id=sid,
                name=f"MV {prefix} {100 + sid}",
                imo=f"9{rng.randint(100000, 999999)}",
                length_m=float(spec_d["length_m"]),
                sections=1,
                arrival=arr,
                handling=handling,
                planned_hour=None,
                planned_section=None,
                due=arr + handling,
                from_port=rng.choice(_ORIGIN_PORTS),
                to_port=rng.choice(_DEST_PORTS),
                beam_m=round(float(spec_d["length_m"]) * 0.14, 1),
                draught_m=round(rng.uniform(9.5, 14.5), 1),
                workload=None,
                min_cranes=1,
                max_cranes=1,
                std_cranes=1,
                weight=weight,
                berth_deadline=None,
                deadline_penalty=0,
            )
        )

    blocks: list[Block] = []
    notices: list[str] = []
    disruptions: list[dict[str, Any]] = []

    # Initial alongside vessel on berth 0 at hour 0 (single-berth block).
    alongside_end = rng.randint(4, 9)
    blocks.append(
        Block(
            first=first_section,
            last=first_section,
            start=0,
            end=alongside_end,
            kind="alongside",
            label="MV INITIAL ALONGSIDE",
            cranes=1,
        )
    )

    # Closed maintenance blocks for medium/hard tiers (distinct discrete berths so
    # blocks never overlap one another in AddNoOverlap2D).
    n_closed = min(int(preset["closed_blocks"]), max(0, n_berths - 1))
    closed_berths = rng.sample(range(first_section + 1, last_section + 1), k=n_closed)
    for b_idx, b_sec in enumerate(closed_berths):
        b_start = rng.randint(max(6, nominal_span // 5), max(12, int(nominal_span * 0.75)))
        b_end = b_start + rng.randint(5, 10)
        blocks.append(
            Block(
                first=b_sec,
                last=b_sec,
                start=b_start,
                end=b_end,
                kind="closed",
                label=f"Berth S{b_sec} maintenance block {b_idx + 1}",
                cranes=0,
            )
        )
        notices.append(
            f"Berth S{b_sec} closed for maintenance hours {b_start}-{b_end}."
        )
        disruptions.append(
            {
                "kind": "closure",
                "first": b_sec,
                "last": b_sec,
                "start": b_start,
                "end": b_end,
            }
        )

    # Storm no-movement windows (enforced identically by berth_solver and PortSimWorld).
    no_moves: list[dict[str, Any]] = []
    if n_storms > 0:
        stride = max(10, nominal_span // (n_storms + 1))
        for s_idx in range(n_storms):
            w_start = max(6, (s_idx + 1) * stride + rng.randint(-2, 3))
            w_dur = rng.randint(3, 6)
            min_len = 0 if (s_idx == 0 and tier == "hard") else rng.choice((0, 200, 240))
            win = {"start": w_start, "end": w_start + w_dur, "min_length": min_len}
            no_moves.append(win)
            notices.append(
                f"Storm wind advisory: no vessel movements (length >= {min_len}m) "
                f"during hours {w_start}-{w_start + w_dur}."
            )
            disruptions.append({"kind": "storm_no_move", **win})

    # Non-binding crane pool activates no_moves enforcement in berth_solver without adding
    # crane-pool or moves-per-hour constraints that PortSimWorld does not grade.
    crane_pool = len(ships) + len(blocks) + 4
    rules: dict[str, Any] = {
        "reward": 3,
        "gap_k": GAP_K,
        "crane_pool": crane_pool,
        "crane_rate": CRANE_RATE,
        "crane_outages": [],
        "no_moves": no_moves,
    }

    t0 = week_start(((week - 1) % 52) + 1, 2026) + timedelta(weeks=(week - 1) // 52)
    return BerthTask(
        task_id=task_id,
        split=split,
        quay=quay_code,
        terminal=q.terminal,
        first_section=first_section,
        last_section=last_section,
        section_m=q.section_m,
        week=week,
        week_start_utc=t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ships=ships,
        blocks=blocks,
        notices=notices,
        disruptions=disruptions,
        difficulty=tier,
        rules=rules,
    )


def replay_portsim_plan_in_world(
    world_init: Mapping[str, Any],
    verifier: Mapping[str, Any],
    plan_rows: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Replay a berth plan through ``DiscreteEventOpsRunner`` / ``PortSimWorld`` and return ``(charge, verdict)``."""
    runner = DiscreteEventOpsRunner(
        benchmark_id="synth-portsim-verify",
        sim_domain="portsim",
        upstream_revision=PROCEDURAL_UPSTREAM_REVISION,
        _tasks=((world_init, verifier),),
        _source_mode="synthetic_procedural_verify",
    )
    try:
        tid = str(world_init["task_id"])
        ep = runner.open_episode(tid)
        try:
            for row in plan_rows:
                step = ep.call_tool(
                    "assign_berth",
                    {
                        "vessel_id": f"S{int(row['ship'])}",
                        "berth_id": f"S{int(row['section'])}",
                        "start_hour": int(row["berth_hour"]),
                        "cranes": int(row.get("cranes") or 1),
                    },
                )
                if step.error:
                    return (
                        {
                            "feasible": False,
                            "charged_cost": float("inf"),
                            "error": step.output,
                        },
                        {"passed": False, "reward": 0.0, "grading_status": "error"},
                    )
            ep.call_tool("finalize_schedule", {})
            artifacts = runner.finalize()
            verdict = ep.grade()
            return dict(artifacts.get("charge") or {}), verdict
        finally:
            ep.close()
    finally:
        runner.close()


def _solve_portsim_task(
    task: BerthTask,
    *,
    time_limit: float = 30.0,
    workers: int = 1,
) -> dict[str, Any]:
    """Lazily verify ``ortools`` availability and run exact deterministic CP-SAT ``solve_reference``."""
    _require_ortools()
    return solve_reference(
        task,
        time_limit=time_limit,
        workers=workers,
        require_optimal=True,
    )


def generate_portsim_tasks(
    count: int,
    *,
    seed: int = 42,
    difficulty: str = "mixed",
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    quays: str | Sequence[str] | None = None,
    vessels: int | Sequence[int] | None = None,
    congestion: float | None = None,
    storm_windows: int | Sequence[int] | None = None,
    time_limit: float = 30.0,
    workers: int = 1,
    seal_secret: bytes | str | None = None,
) -> ProceduralBatch:
    """Generate CP-SAT-verified PortSim tasks with ``PortSimWorld`` replay parity and INV-2 sealing."""
    eff_splits = validate_count_and_splits(count, splits)
    eff_difficulty = normalize_difficulty(difficulty)
    eff_secret = resolve_seal_secret(seal_secret)
    quay_list = _resolve_quays(quays)
    tiers_seq = plan_tier_sequence(count, eff_difficulty)
    task_ids = [f"portsim-synth-{idx:04d}" for idx in range(1, count + 1)]
    split_map = plan_procedural_splits(
        task_ids, eff_splits, seed=seed, seal_secret=eff_secret
    )

    berth_tasks: list[BerthTask] = []
    runner_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    tier_by_task_id: dict[str, str] = {}
    per_tier_metrics: dict[str, list[dict[str, Any]]] = {t: [] for t in DIFFICULTY_TIERS}
    per_tier_timing_ms: dict[str, list[float]] = {t: [] for t in DIFFICULTY_TIERS}
    solver_statuses: dict[str, int] = {}
    quality_stats = QualityStats()

    for idx, (tid, tier) in enumerate(zip(task_ids, tiers_seq, strict=True)):
        split = split_map[tid]
        quay_code = quay_list[idx % len(quay_list)]
        base_task_seed = derive_seed(
            seed, "portsim", eff_difficulty, idx, tid, seal_secret=eff_secret
        )

        def _make_and_solve(
            attempt_seed: int,
            *,
            _tid: str = tid,
            _split: str = split,
            _tier: str = tier,
            _quay: str = quay_code,
            _week: int = idx + 1,
        ) -> tuple[BerthTask, dict[str, Any] | None, float, str | None]:
            task = build_procedural_portsim_task(
                _tid,
                split=_split,
                tier=_tier,
                task_seed=attempt_seed,
                quay_code=_quay,
                week=_week,
                vessels=vessels,
                congestion=congestion,
                storm_windows=storm_windows,
            )
            t0 = time.perf_counter()
            try:
                ref = _solve_portsim_task(task, time_limit=time_limit, workers=workers)
            except BenchError as exc:
                return task, None, (time.perf_counter() - t0) * 1000.0, f"cpsat_failed:{exc}"
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return task, ref, elapsed_ms, None

        def _check_solved(
            cand: tuple[BerthTask, dict[str, Any] | None, float, str | None],
        ) -> QualityGateResult:
            task_cand, ref, _elapsed_ms, err = cand
            if ref is None:
                return QualityGateResult.reject(err or "cpsat_failed")
            if not bool(ref.get("proven_optimal")):
                return QualityGateResult.reject("not_proven_optimal")
            opt_plan = ref.get("optimal_plan")
            if not isinstance(opt_plan, Sequence) or not opt_plan:
                return QualityGateResult.reject("missing_optimal_plan")

            ref_with_unav = dict(ref)
            ref_with_unav["unavoidable_cost"] = int(unavoidable_cost(task_cand))
            world_init, verifier = portsim_pack_entry_to_task_pair(
                task_cand.to_dict(public=True), reference=ref_with_unav
            )
            charge, verdict = replay_portsim_plan_in_world(world_init, verifier, opt_plan)
            if not bool(charge.get("feasible")):
                return QualityGateResult.reject("portsim_world_infeasible")
            world_cost = float(charge.get("charged_cost", float("inf")))
            opt_cost = float(ref["optimal_cost"])
            if abs(world_cost - opt_cost) > _COST_MATCH_TOL:
                return QualityGateResult.reject(
                    f"portsim_world_cost_mismatch:world={world_cost},solver={opt_cost}"
                )
            if verdict.get("grading_status") != "graded" or not bool(verdict.get("passed")):
                return QualityGateResult.reject("portsim_world_grade_failed")
            return QualityGateResult.ok()

        accepted, result, _ = run_with_rejection_sampling(
            _make_and_solve,
            _check_solved,
            base_seed=base_task_seed,
            max_retries=_MAX_SOLVE_TRIES - 1,
            stats=quality_stats,
        )
        if accepted is None or accepted[1] is None:
            raise RuntimeError(
                f"PortSim task {tid!r} (tier={tier}) failed to reach proven OPTIMAL "
                f"within {_MAX_SOLVE_TRIES} deterministic retries: {result.reason}"
            )

        task, ref, elapsed_ms, _ = accepted
        ref = dict(ref)
        ref["unavoidable_cost"] = int(unavoidable_cost(task))
        task.reference = ref

        opt_obj = float(ref["optimal_cost"])
        greedy_obj = float(ref["naive_cost"])
        greedy_gap = round(max(0.0, greedy_obj - opt_obj), 4)

        berth_tasks.append(task)
        runner_pairs.append(portsim_pack_entry_to_task_pair(task.to_dict(public=True), reference=ref))
        tier_by_task_id[tid] = tier
        solver_statuses["OPTIMAL"] = solver_statuses.get("OPTIMAL", 0) + 1
        per_tier_timing_ms[tier].append(elapsed_ms)
        per_tier_metrics[tier].append(
            {
                "task_id": tid,
                "vessels": len(task.ships),
                "storm_windows": len(task.rules.get("no_moves") or ()),
                "optimal_objective": opt_obj,
                "greedy_objective": greedy_obj,
                "greedy_gap": greedy_gap,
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
            "avg_vessels": round(sum(int(r["vessels"]) for r in items) / float(n), 2),
            "avg_storm_windows": round(sum(int(r["storm_windows"]) for r in items) / float(n), 2),
            "optimal_objective": round(
                sum(float(r["optimal_objective"]) for r in items) / float(n), 4
            ),
            "greedy_objective": round(
                sum(float(r["greedy_objective"]) for r in items) / float(n), 4
            ),
            "greedy_gap": round(sum(float(r["greedy_gap"]) for r in items) / float(n), 4),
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
        "domain": "portsim",
        "seed": int(seed),
        "seal_secret_hex": eff_secret.hex(),
        "difficulty": eff_difficulty,
        "quays": list(quay_list),
        "split_counts": split_counts,
        "tier_counts": tier_counts,
        "difficulty_curve": difficulty_curve,
        "solver": "ortools-cpsat",
        "solver_statuses": solver_statuses,
        "quality_stats": quality_stats.to_dict(),
    }

    frozen_pairs = tuple(runner_pairs)

    def _build_runner() -> DiscreteEventOpsRunner:
        return DiscreteEventOpsRunner(
            benchmark_id="synth-portsim",
            sim_domain="portsim",
            upstream_revision=PROCEDURAL_UPSTREAM_REVISION,
            _tasks=frozen_pairs,
            _source_mode="synthetic_procedural",
        )

    return ProceduralBatch(
        domain="portsim",
        benchmark_id="synth-portsim",
        seed=int(seed),
        difficulty=eff_difficulty,
        splits=eff_splits,
        tasks=berth_tasks,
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
    "PORTSIM_TIER_PRESETS",
    "build_procedural_portsim_task",
    "generate_portsim_tasks",
    "replay_portsim_plan_in_world",
]
