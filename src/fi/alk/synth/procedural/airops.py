"""On-demand procedural AirOps storm-day task generator with HiGHS MIP optimality verification.

CRITICAL (Founder Decision #2):
- ``highspy`` is NEVER imported at module top level. It is imported lazily inside the
  AirOps MIP solver call; when absent, a clear ``RuntimeError`` directs callers to install
  optional ``[bench-or]`` dependencies in SDK / sealer worker environments.
- Seals through ``DiscreteEventOpsRunner -> seal_release_bundle`` preserving strict INV-2
  isolation between ``environment_release.tar.gz`` and ``suite_release.tar.gz``.
"""

from __future__ import annotations

import copy
import hashlib
import math
import random
import time
from collections import defaultdict
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

from ...bench._errors import BenchError
from ...bench.runners._sim.airops import K_CANCEL
from ...bench.runners._sim.crews import (
    BRIEF,
    EXTENSION,
    RAP,
    STANDBY,
    CrewUnit,
    crew_size,
    fdp,
    standby_expired,
)
from ...bench.runners._sim.pax import (
    DEFAULT_FARE_PAX_MIN,
    LaterSeat,
    PaxFlight,
    book_itineraries,
)
from ...bench.runners.discrete_event import (
    DiscreteEventOpsRunner,
    airops_pack_entry_to_task_pair,
)
from ...bench.sealers.airops_solver import (
    CORE_AIRPORTS,
    DEFAULT_DMAX_MIN,
    DEFAULT_TURN_MIN,
    AirOpsMipSolution,
    build_synthetic_storm_day,
    ferry_cost_between,
    solve_airops_mip,
)
from ...harness.corpora.manifest import canonical_json_bytes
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

AIROPS_TIER_PRESETS: dict[str, dict[str, Any]] = {
    "easy": {
        "capacity_drop": 0.25,
        "delay_scale": 0.75,
        "extra_tails_range": (0, 0),
        "rotations_per_tail": (1, 1),
        "storm_hours": 1,
        "horizon_end": 480,
        "crew_timeout": 0,
        "dmax": DEFAULT_DMAX_MIN,
    },
    "medium": {
        "capacity_drop": 0.35,
        "delay_scale": 1.15,
        "extra_tails_range": (3, 3),
        "rotations_per_tail": (1, 1),
        "storm_hours": 2,
        "horizon_end": 600,
        "crew_timeout": 1,
        "dmax": 240,
    },
    "hard": {
        "capacity_drop": 0.50,
        "delay_scale": 1.60,
        "extra_tails_range": (6, 8),
        "rotations_per_tail": (1, 2),
        "storm_hours": 3,
        "horizon_end": 840,
        "crew_timeout": 2,
        "dmax": 180,
    },
}

_HUBS: tuple[str, ...] = ("JFK", "BOS")
_SPOKE_ROTATIONS: tuple[tuple[str, int, str], ...] = (
    ("MCO", 150, "A320"),
    ("DCA", 70, "A220"),
    ("FLL", 160, "A320"),
    ("SJU", 190, "A320"),
    ("DCA", 75, "A320"),
    ("MCO", 145, "A220"),
)
_MAX_SOLVE_TRIES = 10


def _resolve_relative_storm_cap(
    nominal_cap: int, capacity_drop: float | int
) -> tuple[int, int]:
    """Compute ``(storm_cap, drop_units)`` relative to ``nominal_cap`` (floored at >= 1).

    - ``0`` or ``0.0``: no drop (``storm_cap = nominal_cap``).
    - Float in ``(0.0, 1.0)``: relative drop fraction of ``nominal_cap``.
    - Integer/float ``>= 1``: absolute integer drop subtracted from ``nominal_cap``.
    """
    nom = max(1, int(nominal_cap))
    if isinstance(capacity_drop, bool):
        raise ValueError(f"capacity_drop must be numeric, got {capacity_drop!r}")
    val = float(capacity_drop)
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"capacity_drop must be >= 0, got {capacity_drop!r}")
    if val == 0.0:
        return nom, 0
    if 0.0 < val < 1.0:
        drop_units = max(1, int(round(nom * val)))
    else:
        drop_units = int(round(val))
    storm_cap = max(1, nom - drop_units)
    return storm_cap, nom - storm_cap


def airops_world_digest(task: Mapping[str, Any]) -> str:
    """Compute a canonical SHA-256 digest of an AirOps task's ``(flights, tails, caps)`` world."""
    payload = {
        "flights": list(task.get("flights") or ()),
        "tails": list(task.get("tails") or task.get("aircraft") or ()),
        "caps": task.get("caps") or {},
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _require_highspy() -> None:
    try:
        import highspy  # noqa: F401, PLC0415
    except ImportError as exc:
        raise RuntimeError(
            "PortSim/AirOps procedural synthesis requires optional [bench-or] dependencies "
            "(ortools/highspy). Install agent-learning-kit[bench-or] and highspy in your "
            "SDK or Platform sealer worker environment."
        ) from exc


def greedy_airops_objective(task: Mapping[str, Any]) -> int:
    """Deterministic FCFS greedy recovery baseline matching the exact AirOps MIP objective."""
    flights = list(task.get("flights") or ())
    tails = list(task.get("tails") or task.get("aircraft") or ())
    airports = dict(task.get("airports") or CORE_AIRPORTS)
    start_min = int(task.get("start", task.get("start_min", 0)))
    turn_all = int(task.get("turn_all", DEFAULT_TURN_MIN))
    dmax_default = int(task.get("dmax", DEFAULT_DMAX_MIN))
    raw_caps = task.get("caps") or {}
    caps: dict[str, dict[int, int]] = {
        str(k): {int(h): int(v) for h, v in hours.items()}
        for k, hours in raw_caps.items()
    }

    tail_state: list[dict[str, Any]] = [
        {
            "id": str(t.get("tail", t.get("id", f"T{i}"))),
            "family": str(t.get("family", "A320")),
            "pos": str(t.get("pos", t.get("station", "JFK"))),
            "ready": int(t.get("ready", start_min)),
            "end_req": str(t.get("end_req", t.get("pos", t.get("station", "JFK")))),
        }
        for i, t in enumerate(tails)
    ]

    cap_used: dict[tuple[str, int], int] = defaultdict(int)
    total_cost = 0

    ordered = sorted(
        flights,
        key=lambda f: (
            int(f.get("earliest_dep_min", f.get("scheduled_dep_min", 0))),
            int(f.get("scheduled_dep_min", 0)),
            str(f.get("id", "")),
        ),
    )

    for f in ordered:
        sched_dep = int(f.get("sched_dep", f.get("scheduled_dep_min", 0)))
        block = int(f.get("block", f.get("duration_min", 60)))
        sched_arr = int(f.get("sched_arr", sched_dep + block))
        lb = int(f.get("lb", max(0, int(f.get("earliest_dep_min", sched_dep)) - sched_dep)))
        dmax = int(f.get("dmax", dmax_default))
        orig = str(f.get("orig", "JFK"))
        dest = str(f.get("dest", "BOS"))
        family = str(f.get("family", "A320"))
        pax = max(1, int(f.get("pax", f.get("passengers", 100))))

        earliest_dep = max(sched_dep + lb, start_min)
        latest_dep = sched_dep + dmax

        best_tail: dict[str, Any] | None = None
        best_dep: int | None = None

        for t in tail_state:
            if t["family"] != family or t["pos"] != orig:
                continue
            cand = max(earliest_dep, int(t["ready"]))
            while cand <= latest_dep:
                dep_key = (f"{orig}:dep", cand // 60)
                arr_key = (f"{dest}:arr", (cand + block) // 60)
                dep_cap = caps.get(dep_key[0], {}).get(dep_key[1])
                arr_cap = caps.get(arr_key[0], {}).get(arr_key[1])
                if (dep_cap is None or cap_used[dep_key] < dep_cap) and (
                    arr_cap is None or cap_used[arr_key] < arr_cap
                ):
                    break
                cand += 1
            if cand <= latest_dep and (best_dep is None or cand < best_dep):
                best_dep = cand
                best_tail = t

        if best_tail is None or best_dep is None:
            total_cost += K_CANCEL * pax
            continue

        dep_key = (f"{orig}:dep", best_dep // 60)
        arr_key = (f"{dest}:arr", (best_dep + block) // 60)
        cap_used[dep_key] += 1
        cap_used[arr_key] += 1
        best_tail["pos"] = dest
        best_tail["ready"] = best_dep + block + turn_all
        total_cost += pax * max(0, best_dep + block - sched_arr)

    for t in tail_state:
        total_cost += ferry_cost_between(airports, t["pos"], t["end_req"])
    return int(total_cost)


def build_procedural_airops_task(
    task_id: str,
    *,
    split: str,
    tier: str,
    task_seed: int,
    day_index: int,
    capacity_drop: float | int | None = None,
    delay_scale: float | None = None,
    crew_timeout: int | bool | None = None,
) -> dict[str, Any]:
    """Wrap ``build_synthetic_storm_day`` and scale storm severity, caps, fleet, and crew FDP by tier."""
    preset = AIROPS_TIER_PRESETS[tier]
    rng = random.Random(task_seed)
    hub = _HUBS[day_index % len(_HUBS)]
    day_date = (date(2026, 1, 1) + timedelta(days=day_index)).isoformat()

    raw_cap_drop = preset["capacity_drop"] if capacity_drop is None else capacity_drop
    if isinstance(raw_cap_drop, bool) or not isinstance(raw_cap_drop, (int, float)):
        raise ValueError(f"capacity_drop must be a non-negative int or float, got {raw_cap_drop!r}")
    if not math.isfinite(float(raw_cap_drop)) or float(raw_cap_drop) < 0.0:
        raise ValueError(f"capacity_drop must be >= 0, got {raw_cap_drop!r}")

    eff_delay_scale = (
        float(delay_scale) if delay_scale is not None else float(preset["delay_scale"])
    )
    if not math.isfinite(eff_delay_scale) or eff_delay_scale <= 0.0:
        raise ValueError(f"delay_scale must be a positive finite float, got {eff_delay_scale!r}")

    if crew_timeout is None:
        eff_crew_timeout = int(preset.get("crew_timeout", 0))
    elif isinstance(crew_timeout, bool):
        eff_crew_timeout = max(1, int(preset.get("crew_timeout", 1))) if crew_timeout else 0
    else:
        eff_crew_timeout = int(crew_timeout)
        if eff_crew_timeout < 0:
            raise ValueError(f"crew_timeout must be >= 0, got {eff_crew_timeout}")

    base = build_synthetic_storm_day(
        day_date,
        hub=hub,
        split=split,
        seed=task_seed % (2**31),
        include_crews=True,
        include_passengers=True,
    )
    task = copy.deepcopy(base)
    task["task_id"] = task_id
    task["split"] = split
    task["difficulty"] = tier
    task["horizon_end"] = int(preset["horizon_end"])
    tier_dmax = int(preset.get("dmax", DEFAULT_DMAX_MIN))
    task["dmax"] = tier_dmax

    # Scale GDP delay on primary storm-affected flight(s).
    flights: list[dict[str, Any]] = list(task["flights"])
    tails: list[dict[str, Any]] = list(task["tails"])
    events: list[dict[str, Any]] = list(task["events"])
    airports: dict[str, Any] = dict(task["airports"])
    crews: list[dict[str, Any]] = list(task.get("crews") or ())

    f0 = flights[0]
    scaled_delay = max(
        15,
        min(tier_dmax - 20, int(round(int(f0["lb"]) * eff_delay_scale)) + rng.randint(-4, 4)),
    )
    f0["lb"] = scaled_delay
    f0["earliest_dep_min"] = int(f0["scheduled_dep_min"]) + scaled_delay
    # Apply bounded seeded passenger-load variation across base flights so large
    # batches (including easy tier) maintain high unique-world entropy.
    for fl in flights:
        fl["dmax"] = tier_dmax
        seats_f = int(fl.get("seats", 162))
        base_pax = int(fl.get("passengers", 120))
        fl["passengers"] = max(90, min(seats_f - 5, base_pax + rng.randint(-12, 12)))
    events[0]["text"] = (
        f"GDP issued for {hub} on {day_date} ({tier} storm); "
        f"flight {f0['id']} delayed by {scaled_delay} min."
    )

    # Expand network with deterministic hub-spoke tails & rotations (hard: 20-40 flights, 8-12 tails).
    lo_t, hi_t = preset["extra_tails_range"]
    extra_tails = rng.randint(int(lo_t), int(hi_t))
    rot_lo, rot_hi = preset["rotations_per_tail"]
    next_fnum = len(flights) + 1

    # On hard tier, guarantee total flights lands cleanly in [20, 40] and tails in [8, 12].
    rot_plan: list[int] = [rng.randint(int(rot_lo), int(rot_hi)) for _ in range(extra_tails)]
    if tier == "hard" and extra_tails > 0:
        while len(flights) + 2 * sum(rot_plan) < 20:
            for r_i in range(len(rot_plan)):
                if rot_plan[r_i] < 2:
                    rot_plan[r_i] += 1
                    break
            else:
                break
        while len(flights) + 2 * sum(rot_plan) > 40:
            for r_i in range(len(rot_plan) - 1, -1, -1):
                if rot_plan[r_i] > 1:
                    rot_plan[r_i] -= 1
                    break
            else:
                break

    for r_idx in range(extra_tails):
        spoke, block_min, family = _SPOKE_ROTATIONS[r_idx % len(_SPOKE_ROTATIONS)]
        if spoke not in airports and spoke in CORE_AIRPORTS:
            airports[spoke] = dict(CORE_AIRPORTS[spoke])
        tail_id = f"N{600 + r_idx}JB"
        seats = 162 if family == "A320" else 140
        tails.append(
            {
                "id": tail_id,
                "tail": tail_id,
                "family": family,
                "seats": seats,
                "pos": hub,
                "ready": 0,
                "end_req": hub,
            }
        )
        tail_trip_ids: list[str] = []
        n_rots = rot_plan[r_idx]
        cur_dep = 65 + (r_idx % 4) * 20 + (r_idx // 4) * 15
        for rot_k in range(n_rots):
            leg_spoke, leg_block, _ = _SPOKE_ROTATIONS[(r_idx + rot_k) % len(_SPOKE_ROTATIONS)]
            if leg_spoke not in airports and leg_spoke in CORE_AIRPORTS:
                airports[leg_spoke] = dict(CORE_AIRPORTS[leg_spoke])
            if rot_k == 0:
                delay_extra = max(
                    10,
                    min(tier_dmax - 20, int(round(rng.randint(25, 70) * eff_delay_scale))),
                )
            else:
                delay_extra = 0
            ev_id = f"ev-gdp-{r_idx + 2}-{rot_k + 1}"
            fid_out = f"F{next_fnum}"
            fid_back = f"F{next_fnum + 1}"
            next_fnum += 2
            tail_trip_ids.extend([fid_out, fid_back])
            pax_out = rng.randint(105, seats - 10)
            pax_back = rng.randint(100, seats - 10)
            out_flight: dict[str, Any] = {
                "id": fid_out,
                "flight": f"B6{400 + r_idx * 10 + rot_k * 2 + 1}",
                "tail_id": tail_id,
                "family": family,
                "orig": hub,
                "dest": leg_spoke,
                "scheduled_dep_min": cur_dep,
                "earliest_dep_min": cur_dep + delay_extra,
                "duration_min": leg_block,
                "passengers": pax_out,
                "seats": seats,
                "lb": delay_extra,
                "dmax": tier_dmax,
                "delay_cost_per_min": 2.0,
            }
            if delay_extra > 0:
                out_flight["delay_event_id"] = ev_id
            flights.append(out_flight)
            dep_back = cur_dep + leg_block + DEFAULT_TURN_MIN + 15
            flights.append(
                {
                    "id": fid_back,
                    "flight": f"B6{400 + r_idx * 10 + rot_k * 2 + 2}",
                    "tail_id": tail_id,
                    "family": family,
                    "orig": leg_spoke,
                    "dest": hub,
                    "scheduled_dep_min": dep_back,
                    "earliest_dep_min": dep_back,
                    "duration_min": leg_block,
                    "passengers": pax_back,
                    "seats": seats,
                    "lb": 0,
                    "dmax": tier_dmax,
                    "delay_cost_per_min": 2.0,
                }
            )
            if delay_extra > 0:
                events.append(
                    {
                        "event_id": ev_id,
                        "kind": "advisory",
                        "event_hour": 120 + (r_idx % 3) * 60,
                        "lead": 120,
                        "speaker": "FAA Command Center",
                        "text": (
                            f"Secondary storm flow restriction at {hub} on {day_date}; "
                            f"flight {fid_out} delayed by {delay_extra} min."
                        ),
                    }
                )
            cur_dep = dep_back + leg_block + DEFAULT_TURN_MIN + 20

        # Add matched lineholder pilot and cabin crews for each added tail.
        group = "A220" if family == "A220" else "A32X"
        c_num = len(crews) + 1
        crews.append(
            {
                "id": f"P-{group}-X{c_num}",
                "kind": "pilot",
                "group": group,
                "size": crew_size("pilot"),
                "home": hub,
                "station": hub,
                "ready": 0,
                "report": 0,
                "hour": 6,
                "trip": list(tail_trip_ids),
            }
        )
        crews.append(
            {
                "id": f"C-{group}-X{c_num}",
                "kind": "cabin",
                "group": group,
                "size": crew_size("cabin", seats=seats),
                "home": hub,
                "station": hub,
                "ready": 0,
                "report": 0,
                "hour": 6,
                "trip": list(tail_trip_ids),
            }
        )

    # Wire crew_timeout into _sim/crews.py fdp() / standby_expired() legality fields.
    flight_by_id = {str(f["id"]): f for f in flights}
    crew_timeout_records: list[dict[str, Any]] = []
    if eff_crew_timeout > 0 and crews:
        lineholder_pilots = [
            c
            for c in crews
            if str(c.get("kind")) == "pilot"
            and not str(c.get("reserve") or "")
            and list(c.get("trip") or ())
        ]
        # Prefer pilots whose trip contains a storm-delayed leg so crew FDP genuinely binds.
        lineholder_pilots.sort(
            key=lambda c: (
                -max(
                    (int(flight_by_id.get(str(fid), {}).get("lb", 0)) for fid in c["trip"]),
                    default=0,
                ),
                str(c["id"]),
            )
        )
        selected_pilots = lineholder_pilots[:eff_crew_timeout]
        for c in selected_pilots:
            trip_fids = [str(fid) for fid in c["trip"] if str(fid) in flight_by_id]
            if not trip_fids:
                continue
            # Bind on the crew's first leg at their current station so FDP timeout triggers immediately
            # on the delayed departure (and every subsequent leg in their rotation).
            same_station_legs = [
                flight_by_id[fid]
                for fid in trip_fids
                if str(flight_by_id[fid].get("orig") or "") == str(c.get("station") or "")
            ]
            target_f = (
                same_station_legs[0]
                if same_station_legs
                else flight_by_id[trip_fids[0]]
            )
            bind_dep = int(target_f["earliest_dep_min"])
            bind_block = int(target_f["duration_min"])
            # Early morning report band (0000-0359 -> 540 min Table B FDP) with prior duty elapsed.
            c_hour = 0
            c["hour"] = c_hour
            table_b_fdp = fdp(c_hour, 1)
            margin_over = rng.randint(15, 55)
            # Shorten remaining FDP so flying bind_dep + bind_block exceeds report + fdp + EXTENSION.
            new_report = (bind_dep + bind_block) - table_b_fdp - EXTENSION - margin_over
            c["report"] = int(new_report)
            remaining_fdp = int(new_report) + table_b_fdp + EXTENSION - bind_dep
            crew_timeout_records.append(
                {
                    "crew_id": str(c["id"]),
                    "kind": "fdp_timeout",
                    "flight_id": str(target_f["id"]),
                    "report_min": int(new_report),
                    "report_hour": c_hour,
                    "table_b_fdp_min": table_b_fdp,
                    "binding_dep_min": bind_dep,
                    "binding_arr_min": bind_dep + bind_block,
                    "remaining_fdp_at_dep_min": remaining_fdp,
                }
            )

        # Also tighten airport-standby reserve window so standby_expired() binds on late departures.
        standby_crews = [
            c for c in crews if str(c.get("reserve") or "").strip().lower() == "standby"
        ]
        if not standby_crews:
            stby_new: dict[str, Any] = {
                "id": "RP-A32X-A1",
                "kind": "pilot",
                "group": "A32X",
                "size": crew_size("pilot"),
                "home": hub,
                "station": hub,
                "reserve": "standby",
                "report": 60,
                "hour": 7,
                "ready": 60 + BRIEF,
                "until": 60 + STANDBY,
            }
            crews.append(stby_new)
            standby_crews = [stby_new]
        latest_dep = max(int(f["earliest_dep_min"]) for f in flights)
        for stby in standby_crews[:eff_crew_timeout]:
            stby_rep = int(stby.get("report") or 60)
            tight_until = max(
                stby_rep + BRIEF + 30,
                min(stby_rep + STANDBY - 120, latest_dep - rng.randint(20, 60)),
            )
            stby["until"] = int(tight_until)
            unit_check = CrewUnit.from_dict(stby)
            crew_timeout_records.append(
                {
                    "crew_id": str(stby["id"]),
                    "kind": "standby_expiry",
                    "until_min": int(tight_until),
                    "expired_at_latest_dep": standby_expired(unit_check, latest_dep),
                }
            )

        # Ensure fresh short-call reserve coverage remains available at hub for legal recovery.
        if not any(
            str(c.get("reserve") or "") == "short" and str(c.get("home")) == hub
            for c in crews
        ):
            crews.append(
                {
                    "id": "RP-A32X-S-RECOVERY",
                    "kind": "pilot",
                    "group": "A32X",
                    "size": crew_size("pilot"),
                    "home": hub,
                    "station": hub,
                    "reserve": "short",
                    "report": None,
                    "rap": 0,
                    "until": RAP,
                    "lead": 120,
                }
            )
        events.append(
            {
                "event_id": "ev-crew-timeout-1",
                "kind": "advisory",
                "event_hour": 60,
                "lead": 60,
                "speaker": "Crew Scheduling",
                "text": (
                    f"FAR 117 FDP alert: {len(selected_pilots)} lineholder pilot crew(s) have "
                    "shortened remaining duty periods and standby shift windows are tightened."
                ),
            }
        )

    # Compute nominal hub departure capacity from actual traffic so capacity_drop is relative
    # and never saturates medium & hard identically at cap=1.
    hub_deps_by_hr: dict[int, int] = defaultdict(int)
    for fl in flights:
        if str(fl["orig"]) == hub:
            hub_deps_by_hr[int(fl["scheduled_dep_min"]) // 60] += 1
    peak_hub_deps = max(hub_deps_by_hr.values(), default=2)
    tier_min_nominal = {"easy": 4, "medium": 6, "hard": 8}.get(tier, 4)
    nominal_cap = max(tier_min_nominal, peak_hub_deps + 1)
    storm_cap, drop_units = _resolve_relative_storm_cap(nominal_cap, raw_cap_drop)

    max_flight_hr = max(
        8,
        max(
            (int(fl["scheduled_dep_min"]) + int(fl["duration_min"])) // 60 + 2
            for fl in flights
        ),
    )
    hub_dep_caps: dict[int, int] = {}
    for hr in range(1, max_flight_hr + 1):
        hub_dep_caps[hr] = storm_cap if hr <= int(preset["storm_hours"]) else nominal_cap
    alt_hub = "BOS" if hub == "JFK" else "JFK"
    task["caps"] = {
        f"{hub}:dep": hub_dep_caps,
        f"{alt_hub}:arr": {hr: nominal_cap for hr in range(2, max_flight_hr + 1)},
    }
    task["capacity_metadata"] = {
        "nominal_cap": nominal_cap,
        "storm_cap": storm_cap,
        "drop_units": drop_units,
        "raw_capacity_drop": raw_cap_drop,
        "storm_hours": int(preset["storm_hours"]),
    }
    task["crew_timeout_metadata"] = crew_timeout_records
    task["airports"] = airports
    task["aircraft"] = tails
    task["tails"] = tails
    task["flights"] = flights
    task["events"] = events
    task["crews"] = crews

    # Rebook passenger itineraries consistently over the scaled flight list.
    pax_flights = [
        PaxFlight(
            id=str(f["id"]),
            orig=str(f["orig"]),
            dest=str(f["dest"]),
            sched_dep=int(f["scheduled_dep_min"]),
            sched_arr=int(f["scheduled_dep_min"]) + int(f["duration_min"]),
            pax=int(f["passengers"]),
            seats=int(f["seats"]),
            family=str(f["family"]),
        )
        for f in flights
    ]
    later_seats = [
        LaterSeat(
            flight=f"{pf.id}+{day}",
            orig=pf.orig,
            dest=pf.dest,
            dep=pf.sched_dep + 1440 * day,
            arr=pf.sched_arr + 1440 * day,
            free=max(10, pf.seats - pf.pax),
            day=day,
        )
        for day in range(1, 6)
        for pf in pax_flights
    ]
    booked = book_itineraries(
        pax_flights,
        default_transfer_share=0.2,
        later=later_seats,
        fare=DEFAULT_FARE_PAX_MIN,
        source=f"synthetic-procedural:{day_date}",
    )
    task["passengers"] = booked.to_dict()
    return task


def _solve_airops_task(
    task: Mapping[str, Any],
    *,
    time_limit: float = 30.0,
    step: int = 1,
) -> tuple[AirOpsMipSolution, AirOpsMipSolution]:
    """Lazily verify ``highspy`` availability and solve anchor + floor AirOps MIPs."""
    _require_highspy()
    anchor_sol = solve_airops_mip(
        task,
        floor=False,
        step=step,
        time_limit=time_limit,
        threads=1,
        canonical=True,
    )
    floor_sol = solve_airops_mip(
        task,
        floor=True,
        step=step,
        time_limit=time_limit,
        threads=1,
        canonical=False,
    )
    return anchor_sol, floor_sol


def _deterministic_mip_solution_dict(sol: AirOpsMipSolution) -> dict[str, Any]:
    """Serialize ``AirOpsMipSolution`` without wall-clock ``wall_s`` so suite digests are deterministic."""
    out = sol.to_dict()
    out.pop("wall_s", None)
    return out


def generate_airops_tasks(
    count: int,
    *,
    seed: int = 42,
    difficulty: str = "mixed",
    splits: tuple[float, float, float] = (0.8, 0.1, 0.1),
    capacity_drop: float | int | None = None,
    delay_scale: float | None = None,
    crew_timeout: int | bool | None = None,
    time_limit: float = 30.0,
    step: int | None = None,
    seal_secret: bytes | str | None = None,
) -> ProceduralBatch:
    """Generate HiGHS-verified AirOps storm-day tasks with dedup, difficulty curves, and INV-2 sealing."""
    eff_splits = validate_count_and_splits(count, splits)
    eff_difficulty = normalize_difficulty(difficulty)
    eff_secret = resolve_seal_secret(seal_secret)
    tiers_seq = plan_tier_sequence(count, eff_difficulty)
    task_ids = [f"airops-synth-{idx:04d}" for idx in range(1, count + 1)]
    split_map = plan_procedural_splits(
        task_ids, eff_splits, seed=seed, seal_secret=eff_secret
    )

    seen_world_digests: set[str] = set()
    tasks_out: list[dict[str, Any]] = []
    runner_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    tier_by_task_id: dict[str, str] = {}
    per_tier_metrics: dict[str, list[dict[str, Any]]] = {t: [] for t in DIFFICULTY_TIERS}
    per_tier_timing_ms: dict[str, list[float]] = {t: [] for t in DIFFICULTY_TIERS}
    solver_statuses: dict[str, int] = {}
    quality_stats = QualityStats()

    for idx, (tid, tier) in enumerate(zip(task_ids, tiers_seq, strict=True)):
        split = split_map[tid]
        base_task_seed = derive_seed(
            seed, "airops", eff_difficulty, idx, tid, seal_secret=eff_secret
        )

        def _make_and_solve(
            attempt_seed: int,
            *,
            _tid: str = tid,
            _split: str = split,
            _tier: str = tier,
            _day_idx: int = idx,
        ) -> tuple[dict[str, Any], dict[str, Any] | None, float, str | None]:
            task = build_procedural_airops_task(
                _tid,
                split=_split,
                tier=_tier,
                task_seed=attempt_seed,
                day_index=_day_idx,
                capacity_drop=capacity_drop,
                delay_scale=delay_scale,
                crew_timeout=crew_timeout,
            )
            eff_step = int(step) if step is not None else (5 if _tier == "hard" else 1)
            t0 = time.perf_counter()
            try:
                anchor_sol, floor_sol = _solve_airops_task(
                    task, time_limit=time_limit, step=eff_step
                )
            except BenchError as exc:
                return task, None, (time.perf_counter() - t0) * 1000.0, f"highs_failed:{exc}"
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if not anchor_sol.proven or not floor_sol.proven:
                return (
                    task,
                    None,
                    elapsed_ms,
                    f"non_optimal:anchor={anchor_sol.status},floor={floor_sol.status}",
                )
            greedy_obj = greedy_airops_objective(task)
            is_exact_grid = eff_step == 1
            ref = {
                "anchor_cost": anchor_sol.objective,
                "floor_cost": floor_sol.objective,
                "lower_bound": anchor_sol.bound,
                "proven_optimal": bool(anchor_sol.proven and is_exact_grid),
                "grid_optimal": bool(anchor_sol.proven),
                "grid_step_min": eff_step,
                "optimal_deps": dict(anchor_sol.deps),
                "floor_deps": dict(floor_sol.deps),
                "naive_cost": greedy_obj,
                "solver": "highs-mip",
                "highspy_version": anchor_sol.highspy_version,
                "anchor_solution": _deterministic_mip_solution_dict(anchor_sol),
                "floor_solution": _deterministic_mip_solution_dict(floor_sol),
            }
            return task, ref, elapsed_ms, None

        def _check_solved(
            cand: tuple[dict[str, Any], dict[str, Any] | None, float, str | None],
        ) -> QualityGateResult:
            task_cand, ref, _elapsed_ms, err = cand
            if ref is None:
                return QualityGateResult.reject(err or "highs_failed")
            if not bool(ref.get("grid_optimal")):
                return QualityGateResult.reject("not_proven_optimal")
            w_digest = airops_world_digest(task_cand)
            if w_digest in seen_world_digests:
                return QualityGateResult.reject("duplicate_airops_world")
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
                f"AirOps task {tid!r} (tier={tier}) failed to reach proven Optimal "
                f"within {_MAX_SOLVE_TRIES} deterministic retries: {result.reason}"
            )

        task, ref, elapsed_ms, _ = accepted
        seen_world_digests.add(airops_world_digest(task))
        opt_obj = float(ref["anchor_cost"])
        greedy_obj = float(ref["naive_cost"])
        greedy_gap = round(max(0.0, greedy_obj - opt_obj), 4)

        tasks_out.append(task)
        runner_pairs.append(airops_pack_entry_to_task_pair(task, reference=ref))
        tier_by_task_id[tid] = tier
        status_key = (
            "Optimal"
            if ref["proven_optimal"]
            else f"GridOptimal(step={ref['grid_step_min']})"
        )
        solver_statuses[status_key] = solver_statuses.get(status_key, 0) + 1
        per_tier_timing_ms[tier].append(elapsed_ms)
        per_tier_metrics[tier].append(
            {
                "task_id": tid,
                "flights": len(task["flights"]),
                "tails": len(task["tails"]),
                "grid_step_min": int(ref["grid_step_min"]),
                "proven_optimal": bool(ref["proven_optimal"]),
                "optimal_objective": opt_obj,
                "floor_objective": float(ref["floor_cost"]),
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
            "avg_flights": round(sum(int(r["flights"]) for r in items) / float(n), 2),
            "avg_tails": round(sum(int(r["tails"]) for r in items) / float(n), 2),
            "optimal_objective": round(
                sum(float(r["optimal_objective"]) for r in items) / float(n), 4
            ),
            "floor_objective": round(
                sum(float(r["floor_objective"]) for r in items) / float(n), 4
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
        "domain": "airops",
        "seed": int(seed),
        "seal_secret_hex": eff_secret.hex(),
        "difficulty": eff_difficulty,
        "capacity_drop_override": capacity_drop,
        "delay_scale_override": delay_scale,
        "crew_timeout_override": crew_timeout,
        "split_counts": split_counts,
        "tier_counts": tier_counts,
        "difficulty_curve": difficulty_curve,
        "solver": "highs-mip",
        "solver_statuses": solver_statuses,
        "quality_stats": quality_stats.to_dict(),
    }

    frozen_pairs = tuple(runner_pairs)

    def _build_runner() -> DiscreteEventOpsRunner:
        return DiscreteEventOpsRunner(
            benchmark_id="synth-airops",
            sim_domain="airops",
            upstream_revision=PROCEDURAL_UPSTREAM_REVISION,
            _tasks=frozen_pairs,
            _source_mode="synthetic_procedural",
        )

    return ProceduralBatch(
        domain="airops",
        benchmark_id="synth-airops",
        seed=int(seed),
        difficulty=eff_difficulty,
        splits=eff_splits,
        tasks=tasks_out,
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
    "AIROPS_TIER_PRESETS",
    "airops_world_digest",
    "build_procedural_airops_task",
    "generate_airops_tasks",
    "greedy_airops_objective",
]
