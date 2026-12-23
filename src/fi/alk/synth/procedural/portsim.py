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
        "crane_outages": 1,
        "priority_fraction": 0.30,
    },
    "hard": {
        "vessels_range": (18, 22),
        "congestion": 0.72,
        "storm_windows_range": (2, 3),
        "closed_blocks": 2,
        "crane_outages": 2,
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


def _normalize_closed_blocks_spec(
    raw_spec: Any,
    *,
    first_section: int,
    last_section: int,
    alongside_end: int,
) -> list[tuple[int, int, int]]:
    """Normalize explicit ``[(berth, t0, t1)]`` or mapping specs into validated section blocks."""
    out: list[tuple[int, int, int]] = []
    n_berths = last_section - first_section + 1
    for item in raw_spec:
        if isinstance(item, Mapping):
            raw_b = item.get("berth", item.get("section", item.get("first")))
            if raw_b is None:
                raise ValueError(f"closed_blocks mapping missing berth/section: {item!r}")
            t0 = int(item.get("start", item.get("t0", 0)))
            t1 = int(item.get("end", item.get("t1", 0)))
        elif isinstance(item, (tuple, list)) and len(item) == 3:
            raw_b, t0, t1 = item[0], int(item[1]), int(item[2])
        else:
            raise ValueError(
                f"closed_blocks entries must be (berth, t0, t1) tuples or mappings, got {item!r}"
            )
        if isinstance(raw_b, str) and raw_b.strip().upper().startswith("S"):
            b_int = int(raw_b.strip()[1:])
        else:
            b_int = int(raw_b)
        if first_section <= b_int <= last_section:
            sec = b_int
        elif 0 <= b_int < n_berths:
            sec = first_section + b_int
        else:
            raise ValueError(
                f"closed_blocks berth {raw_b!r} out of range for quay sections "
                f"{first_section}..{last_section} (or 0..{n_berths - 1})"
            )
        if t1 <= t0 or t0 < 0:
            raise ValueError(f"invalid closed_blocks window ({t0}, {t1}); require 0 <= t0 < t1")
        # Avoid overlapping the initial alongside block on first_section [0, alongside_end).
        if sec == first_section and t0 < alongside_end:
            t0 = alongside_end
            if t1 <= t0:
                t1 = t0 + 4
        out.append((sec, t0, t1))
    return out


def _ship_crane_bounds(length_m: float, *, crane_breakdown_active: bool) -> tuple[int, int, int]:
    """Return ``(min_cranes, max_cranes, std_cranes)`` in 1..4."""
    if not crane_breakdown_active:
        max_c = 2 if length_m < 220.0 else 3 if length_m < 300.0 else 4
        return 1, max_c, 1
    if length_m < 195.0:
        return 1, 2, 1
    if length_m < 285.0:
        return 2, 3, 2
    return 3, 4, 3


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
    crane_breakdown: bool | int | Sequence[Mapping[str, Any]] | None = None,
    crane_pool: int | None = None,
    closed_blocks: int | bool | Sequence[tuple[int, int, int] | Mapping[str, Any]] | None = None,
    berth_closure: int | bool | Sequence[tuple[int, int, int] | Mapping[str, Any]] | None = None,
    urgent_cargo: bool | int = False,
    priority_diversion: bool | int = False,
    tight_turnaround: bool | float = False,
) -> BerthTask:
    """Build one seeded, self-consistent discrete-berth ``BerthTask`` matching ``PortSimWorld``.

    Physics parity contract (so CP-SAT ``berth_solver`` and ``PortSimWorld`` agree 100% on
    both feasibility and objective cost):
    - Discrete 1-section berths (``sections=1`` per vessel, ``n_berths`` discrete berths on
      ``first_section..first_section + n_berths - 1``) so 2D quay no-overlap is identical to
      ``PortSimWorld`` per-berth no-overlap and ``closed_blocks`` checks.
    - ``due = arrival + handling``, ``planned_section = None``, ``workload = None``,
      with ``min_cranes``/``max_cranes`` in 1..4 and real quay-wide ``crane_pool`` +
      ``crane_outages`` cumulative capacity constraints.
    - When ``tight_turnaround`` is active, sets ``berth_deadline = arrival + handling + slack``
      (``slack in [0.0, 0.3] * handling``) with ``deadline_penalty > 0`` and
      ``rules["deadline_on_departure"] = True`` so CP-SAT and ``PortSimWorld`` charge the
      exact same departure-deadline penalty.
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

    # Resolve crane_breakdown configuration.
    explicit_outages: list[dict[str, Any]] | None = None
    if crane_breakdown is None:
        n_crane_outages = int(preset.get("crane_outages", 0))
        crane_breakdown_active = False
    elif isinstance(crane_breakdown, bool):
        crane_breakdown_active = crane_breakdown
        n_crane_outages = max(1, int(preset.get("crane_outages", 1))) if crane_breakdown else 0
    elif isinstance(crane_breakdown, int):
        if crane_breakdown < 0:
            raise ValueError(f"crane_breakdown must be >= 0, got {crane_breakdown}")
        crane_breakdown_active = crane_breakdown > 0
        n_crane_outages = int(crane_breakdown)
    elif isinstance(crane_breakdown, Sequence) and not isinstance(crane_breakdown, (str, bytes)):
        explicit_outages = [dict(o) for o in crane_breakdown]
        crane_breakdown_active = len(explicit_outages) > 0
        n_crane_outages = len(explicit_outages)
    else:
        raise ValueError(f"invalid crane_breakdown value: {crane_breakdown!r}")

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
        length_m = float(spec_d["length_m"])
        is_priority = rng.random() < float(preset["priority_fraction"])
        weight = rng.choice((2, 3)) if is_priority else 1
        prefix = _VESSEL_PREFIXES[(sid + rng.randint(0, len(_VESSEL_PREFIXES) - 1)) % len(_VESSEL_PREFIXES)]
        min_c, max_c, std_c = _ship_crane_bounds(
            length_m, crane_breakdown_active=crane_breakdown_active
        )
        ships.append(
            Ship(
                id=sid,
                name=f"MV {prefix} {100 + sid}",
                imo=f"9{rng.randint(100000, 999999)}",
                length_m=length_m,
                sections=1,
                arrival=arr,
                handling=handling,
                planned_hour=None,
                planned_section=None,
                due=arr + handling,
                from_port=rng.choice(_ORIGIN_PORTS),
                to_port=rng.choice(_DEST_PORTS),
                beam_m=round(length_m * 0.14, 1),
                draught_m=round(rng.uniform(9.5, 14.5), 1),
                workload=None,
                min_cranes=min_c,
                max_cranes=max_c,
                std_cranes=std_c,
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

    # Priority diversion / urgent cargo: elevate weights and apply a mid-horizon ETA diversion shift.
    eff_urgent = urgent_cargo if urgent_cargo else priority_diversion
    if eff_urgent and ships:
        ships[0].weight = max(int(ships[0].weight), 4)
        n_divert = int(eff_urgent) if (isinstance(eff_urgent, int) and not isinstance(eff_urgent, bool)) else 1
        n_divert = max(1, min(n_divert, len(ships)))
        mid_start = len(ships) // 2
        diverted_indices = [
            (mid_start + offset) % len(ships) for offset in range(n_divert)
        ]
        # Shift diverted vessel(s) into the early congested peak while elevating priority weight.
        peak_hour = ships[min(len(ships) - 1, max(0, len(ships) // 3))].arrival
        for d_idx in diverted_indices:
            sh = ships[d_idx]
            orig_arr = sh.arrival
            sh.weight = max(int(sh.weight), 5)
            diverted_arr = max(2, min(orig_arr, peak_hour))
            if diverted_arr == orig_arr and orig_arr > 4:
                diverted_arr = max(2, orig_arr - rng.randint(2, 5))
            sh.arrival = diverted_arr
            sh.due = diverted_arr + sh.handling
            notices.append(
                f"Priority diversion: urgent cargo vessel {sh.name} (S{sh.id}) "
                f"diverted from ETA hour {orig_arr} to hour {diverted_arr} (weight={sh.weight})."
            )
            disruptions.append(
                {
                    "kind": "priority_diversion",
                    "ship_id": sh.id,
                    "original_arrival": orig_arr,
                    "diverted_arrival": diverted_arr,
                    "weight": sh.weight,
                }
            )

    # Configurable berth closures: supports None (preset), bool, int, or explicit [(berth, t0, t1)].
    closure_override = closed_blocks if closed_blocks is not None else berth_closure
    if closure_override is None:
        n_closed = min(int(preset["closed_blocks"]), max(0, n_berths - 1))
        explicit_closures: list[tuple[int, int, int]] | None = None
    elif isinstance(closure_override, bool):
        n_closed = min(max(1, int(preset["closed_blocks"])), max(0, n_berths - 1)) if closure_override else 0
        explicit_closures = None
    elif isinstance(closure_override, int):
        if closure_override < 0:
            raise ValueError(f"closed_blocks must be >= 0, got {closure_override}")
        n_closed = min(int(closure_override), max(0, n_berths - 1))
        explicit_closures = None
    elif isinstance(closure_override, Sequence) and not isinstance(closure_override, (str, bytes)):
        explicit_closures = _normalize_closed_blocks_spec(
            closure_override,
            first_section=first_section,
            last_section=last_section,
            alongside_end=alongside_end,
        )
        n_closed = len(explicit_closures)
    else:
        raise ValueError(f"invalid closed_blocks / berth_closure spec: {closure_override!r}")

    if explicit_closures is not None:
        for b_idx, (b_sec, b_start, b_end) in enumerate(explicit_closures):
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
    elif n_closed > 0:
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

    # Tight turnaround: set departure deadlines with slack in [0.0, 0.3] * handling.
    deadline_on_departure = False
    if tight_turnaround is not False and tight_turnaround is not None:
        if isinstance(tight_turnaround, bool):
            fixed_slack_frac: float | None = None
        else:
            fixed_slack_frac = float(tight_turnaround)
            if not math.isfinite(fixed_slack_frac) or not (0.0 <= fixed_slack_frac <= 0.3):
                raise ValueError(
                    f"tight_turnaround float slack fraction must be in [0.0, 0.3], got {tight_turnaround!r}"
                )
        deadline_on_departure = True
        for sh in ships:
            frac = fixed_slack_frac if fixed_slack_frac is not None else rng.uniform(0.0, 0.3)
            slack_h = int(round(frac * float(sh.handling)))
            sh.berth_deadline = sh.arrival + sh.handling + slack_h
            sh.deadline_penalty = max(2, 2 * int(sh.weight))
        notices.append(
            "Tight turnaround SLA active: vessel departure deadlines set with 0-30% handling slack."
        )
        disruptions.append(
            {
                "kind": "tight_turnaround",
                "slack_fraction_range": [0.0, 0.3],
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

    # Real quay-wide shared crane pool & crane outage windows (affecting both CP-SAT & replay).
    max_ship_min_cranes = max((int(s.min_cranes or 1) for s in ships), default=1)
    if crane_pool is not None:
        eff_crane_pool = max(max_ship_min_cranes + 1, int(crane_pool))
    elif crane_breakdown_active:
        # Tight quay-wide pool that genuinely binds concurrent multi-crane vessels.
        eff_crane_pool = max(max_ship_min_cranes + 1, min(10, n_berths + 1))
    elif n_crane_outages > 0:
        eff_crane_pool = max(max_ship_min_cranes + 2, n_berths)
    else:
        # Easy baseline with no outages: generous enough for non-breakdown baseline, still real.
        eff_crane_pool = max(max_ship_min_cranes + 2, n_berths + 2)

    crane_outages: list[dict[str, Any]] = []
    max_allowed_drop = max(1, eff_crane_pool - max_ship_min_cranes)
    if explicit_outages is not None:
        for raw_o in explicit_outages:
            o_start = max(alongside_end, int(raw_o.get("start", alongside_end)))
            o_end = max(o_start + 1, int(raw_o.get("end", o_start + 4)))
            o_cranes = max(1, min(max_allowed_drop, int(raw_o.get("cranes", 1))))
            entry = {"start": o_start, "end": o_end, "cranes": o_cranes}
            crane_outages.append(entry)
            notices.append(
                f"Crane breakdown outage: {o_cranes} quay crane(s) offline hours {o_start}-{o_end}."
            )
            disruptions.append({"kind": "crane_outage", **entry})
    elif n_crane_outages > 0:
        window_base = max(alongside_end, min(arrivals) + 1)
        span_avail = max(8, nominal_span - window_base)
        stride_c = max(6, span_avail // (n_crane_outages + 1))
        prev_end = window_base
        for c_idx in range(n_crane_outages):
            o_start = max(prev_end + 1, window_base + c_idx * stride_c)
            o_dur = rng.randint(4, 8)
            o_end = o_start + o_dur
            prev_end = o_end
            o_cranes = max(
                1,
                min(
                    max_allowed_drop,
                    max(2, eff_crane_pool // 2) if crane_breakdown_active else max(1, eff_crane_pool // 2),
                ),
            )
            entry = {"start": o_start, "end": o_end, "cranes": o_cranes}
            crane_outages.append(entry)
            notices.append(
                f"Crane breakdown outage: {o_cranes} quay crane(s) offline hours {o_start}-{o_end} "
                f"(pool drops from {eff_crane_pool} to {eff_crane_pool - o_cranes})."
            )
            disruptions.append({"kind": "crane_outage", **entry})

    rules: dict[str, Any] = {
        "reward": 3,
        "gap_k": GAP_K,
        "crane_pool": eff_crane_pool,
        "crane_rate": CRANE_RATE,
        "crane_outages": crane_outages,
        "no_moves": no_moves,
        "deadline_on_departure": deadline_on_departure,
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


def _check_replay_crane_pool(
    world_init: Mapping[str, Any],
    plan_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Verify quay-wide shared crane pool, per-vessel min/max cranes, and crane outages."""
    rules = world_init.get("rules") or {}
    raw_pool = rules.get("crane_pool")
    if not raw_pool:
        return []
    pool = int(raw_pool)
    outages = list(rules.get("crane_outages") or ())
    vessels = {str(v["id"]): v for v in (world_init.get("vessels") or ())}
    usage: dict[int, int] = {}
    problems: list[dict[str, Any]] = []

    for cb in world_init.get("closed_blocks") or ():
        if str(cb.get("kind") or "") == "alongside":
            c_along = int(cb.get("cranes", 1))
            for hr in range(int(cb["start"]), int(cb["end"])):
                usage[hr] = usage.get(hr, 0) + c_along

    for row in plan_rows:
        vid = f"S{int(row['ship'])}"
        v = vessels.get(vid)
        if v is None:
            continue
        cranes = int(row.get("cranes") or v.get("std_cranes") or 1)
        min_c = int(v.get("min_cranes") or 1)
        max_c = int(v.get("max_cranes") or 4)
        if not (min_c <= cranes <= max_c):
            problems.append(
                {
                    "vessel": vid,
                    "rule": "cranes",
                    "problem": f"assigned {cranes} cranes outside [{min_c}, {max_c}]",
                }
            )
        start_h = int(row["berth_hour"])
        dur = max(1, int(v.get("duration", 4)))
        for hr in range(start_h, start_h + dur):
            usage[hr] = usage.get(hr, 0) + cranes

    for hr, used in sorted(usage.items()):
        avail = pool - sum(
            int(o.get("cranes", 0))
            for o in outages
            if int(o.get("start", 0)) <= hr < int(o.get("end", 0))
        )
        if used > avail:
            problems.append(
                {
                    "rule": "crane_pool",
                    "hour": hr,
                    "problem": f"hour {hr}: {used} cranes in use exceeds available pool {avail}",
                }
            )
    return problems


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
            charge = dict(artifacts.get("charge") or {})
            crane_probs = _check_replay_crane_pool(world_init, plan_rows)
            charge["crane_pool_problems"] = crane_probs
            if crane_probs:
                charge["feasible"] = False
                existing = list(charge.get("charged_problems") or ())
                charge["charged_problems"] = existing + crane_probs
            return charge, verdict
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
    crane_breakdown: bool | int | Sequence[Mapping[str, Any]] | None = None,
    crane_pool: int | None = None,
    closed_blocks: int | bool | Sequence[tuple[int, int, int] | Mapping[str, Any]] | None = None,
    berth_closure: int | bool | Sequence[tuple[int, int, int] | Mapping[str, Any]] | None = None,
    urgent_cargo: bool | int = False,
    priority_diversion: bool | int = False,
    tight_turnaround: bool | float = False,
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
                crane_breakdown=crane_breakdown,
                crane_pool=crane_pool,
                closed_blocks=closed_blocks,
                berth_closure=berth_closure,
                urgent_cargo=urgent_cargo,
                priority_diversion=priority_diversion,
                tight_turnaround=tight_turnaround,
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
