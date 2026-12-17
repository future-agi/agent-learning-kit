"""Seal-time AirOps HiGHS time-line network MIP solver and public-domain day-pack builder.

CRITICAL INVARIANT (X-8 / bench-or):
- ``highspy`` is NEVER imported at module top level. It is imported strictly inside the
  MIP solver function so default serve runtimes remain 100% free of OR solver binaries.
- All public-domain data sources (BTS On-Time/B-43/T-100/DB1B, FAA ATCSCC & Registry,
  IEM Iowa State University ASOS/AFOS) carry U.S. Government 17 U.S.C. § 105 or IEM
  public-domain attribution. Zero third-party carrier legal prose is redistributed.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .._errors import BenchError
from ..runners._sim.airops import (
    B6_V2_CONTROL_DATES,
    B6_V2_EVAL_DATES,
    B6_V2_TRAIN_DATES,
    FERRY_BASE_MIN,
    FERRY_MILES_PER_MIN,
    FERRY_PER_MIN,
    K_CANCEL,
    PUBLIC_DOMAIN_SOURCES,
)
from ..runners._sim.crews import BRIEF, CONNECT, RAP, REPORT, STANDBY, crew_size
from ..runners._sim.pax import DEFAULT_FARE_PAX_MIN, LaterSeat, PaxFlight, book_itineraries

GAP: float = 1e-4
EARTH_MILES: float = 3958.8
DEFAULT_TURN_MIN: int = 40
DEFAULT_DMAX_MIN: int = 360

# Public-domain source URL templates (BTS, FAA ATCSCC, FAA Registry, IEM ISU)
BTS_ONTIME_URL = (
    "https://transtats.bts.gov/PREZIP/"
    "On_Time_Reporting_Carrier_On_Time_Performance_1987_present_{year}_{month}.zip"
)
FAA_ATCSCC_LIST_URL = (
    "https://www.fly.faa.gov/adv/adv_list?whichAdvisories=ATCSCC&advisoryCategory=All"
    "&date={day}&gDelay=true&gStop=true&airflow=true&ctop=true&route=true&other=true"
)
FAA_REGISTRY_URL = "https://registry.faa.gov/database/ReleasableAircraft.zip"
IEM_ASOS_URL = (
    "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?"
    "station={station}&data=all&sts={sts}T00:00Z&ets={ets}T00:00Z"
    "&tz=Etc/UTC&format=onlycomma&latlon=no&missing=empty&trace=T&report_type=3"
)
IEM_AFOS_URL = (
    "https://mesonet.agron.iastate.edu/cgi-bin/afos/retrieve.py?"
    "pil={pil}&sdate={sts}&edate={ets}&fmt=text&limit=9999"
)
FETCH_USER_AGENT = "futureagi-alk-airops-sealer/1.0 (public-domain BTS/FAA/IEM builder)"
RETRY_HTTP_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})

# Honest provenance metadata for deterministic offline synthetic fixtures (NEVER real BTS/FAA)
SYNTHETIC_FIXTURE_SOURCES: Mapping[str, Mapping[str, str]] = {
    "synthetic_offline_fixture": {
        "name": (
            "Future AGI deterministic synthetic AirOps storm-day fixture "
            "(CI/offline smoke only; NOT real BTS/FAA/IEM flight records)"
        ),
        "license": "CC0-1.0",
    }
}

# Reference station coordinates for deterministic offline synthetic packs (public aviation facts)
CORE_AIRPORTS: Mapping[str, Mapping[str, Any]] = {
    "JFK": {"name": "John F. Kennedy International", "lat": 40.6398, "lon": -73.7789, "tz": "America/New_York"},
    "BOS": {"name": "Boston Logan International", "lat": 42.3656, "lon": -71.0096, "tz": "America/New_York"},
    "FLL": {"name": "Fort Lauderdale-Hollywood International", "lat": 26.0726, "lon": -80.1527, "tz": "America/New_York"},
    "MCO": {"name": "Orlando International", "lat": 28.4294, "lon": -81.3089, "tz": "America/New_York"},
    "SJU": {"name": "Luis Munoz Marin International", "lat": 18.4394, "lon": -66.0018, "tz": "America/Puerto_Rico"},
    "DCA": {"name": "Ronald Reagan Washington National", "lat": 38.8512, "lon": -77.0402, "tz": "America/New_York"},
    "LAX": {"name": "Los Angeles International", "lat": 33.9416, "lon": -118.4085, "tz": "America/Los_Angeles"},
}


@dataclass(frozen=True)
class AirOpsMipSolution:
    """Result of solving the AirOps v1 time-line network MIP via HiGHS."""

    status: str
    objective: int
    bound: float
    gap_pct: float
    wall_s: float
    deps: dict[str, int | None]
    cols: int
    rows: int
    floor: bool = False
    canonical: bool = False
    highspy_version: str = ""

    @property
    def proven(self) -> bool:
        return self.status == "Optimal" and self.gap_pct <= 100.0 * GAP

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "objective": self.objective,
            "bound": self.bound,
            "gap_pct": self.gap_pct,
            "wall_s": self.wall_s,
            "deps": dict(self.deps),
            "cols": self.cols,
            "rows": self.rows,
            "floor": self.floor,
            "canonical": self.canonical,
            "proven": self.proven,
            "solver": "highs-mip",
            "highspy_version": self.highspy_version,
        }


def great_circle_miles(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
    """Great-circle distance in statute miles between two airport coordinate dicts."""
    lat1, lon1 = float(a["lat"]), float(a["lon"])
    lat2, lon2 = float(b["lat"]), float(b["lon"])
    if abs(lat1 - lat2) < 1e-9 and abs(lon1 - lon2) < 1e-9:
        return 0.0
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    cos_val = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(dl)
    return EARTH_MILES * math.acos(max(-1.0, min(1.0, cos_val)))


def ferry_cost_between(
    airports: Mapping[str, Mapping[str, Any]], orig: str, dest: str
) -> int:
    """End-of-day overnight ferry cost in passenger-minutes (upstream v1 formula)."""
    if orig == dest:
        return 0
    if orig in airports and dest in airports:
        dist = great_circle_miles(airports[orig], airports[dest])
    else:
        dist = 200.0
    return round(FERRY_PER_MIN * (FERRY_BASE_MIN + dist / FERRY_MILES_PER_MIN))


def _flight_weight(idx: int, total_flights: int) -> float:
    return 1.0 + float(idx) / float(total_flights + 1)


@dataclass
class _MipFormulation:
    """Pure-Python intermediate representation of the AirOps time-line network MIP."""

    cost: list[float]
    second: list[float]
    ub: list[float]
    integer: list[bool]
    rows: list[tuple[dict[int, float], float, float]]
    flight_ids: list[str]
    copies: dict[str, list[int]]
    xs: dict[tuple[str, int], int]

    def col(self, cost: float, ub: float, integer: bool, second: float = 0.0) -> int:
        self.cost.append(float(cost))
        self.second.append(float(second))
        self.ub.append(float(ub))
        self.integer.append(bool(integer))
        return len(self.cost) - 1

    def row(self, coefs: Mapping[int, float], lo: float, up: float) -> None:
        self.rows.append((dict(coefs), float(lo), float(up)))


def build_airops_mip_formulation(
    task: Mapping[str, Any],
    *,
    lb: Mapping[str, int] | None = None,
    caps: Mapping[str, Mapping[int, int]] | None = None,
    fixed: Mapping[str, int | None] | None = None,
    earliest: int | None = None,
    floor: bool = False,
    step: int = 1,
) -> _MipFormulation:
    """Build the upstream AirOps v1 time-line network MIP formulation (pure stdlib).

    - One binary departure-minute arc per flight from ``earliest`` to ``deadline``.
    - Event-time nodes per ``(family, station)`` at departures, arrival + turn ready times,
      and initial tail availability, connected by ground arcs to overnight nodes.
    - Overnight ferry arcs from overnight nodes into required end stations per family.
    - Flight cover rows (flown by one departure copy or cancelled at ``K_CANCEL * pax``).
    - Hourly airport arrival/departure capacity constraints (counting departure copies).
    - ``floor=True`` drops aircraft flow conservation so each flight solves independently
      at its earliest feasible minute under hourly caps.
    """
    raw_flights = list(task.get("flights") or ())
    raw_tails = list(task.get("tails") or task.get("aircraft") or ())
    airports = dict(task.get("airports") or CORE_AIRPORTS)
    start_min = int(task.get("start", task.get("start_min", 0)))
    turn_map = dict(task.get("turn") or {})
    turn_all = int(task.get("turn_all", DEFAULT_TURN_MIN))
    dmax_default = int(task.get("dmax", DEFAULT_DMAX_MIN))
    lb_map = {str(k): int(v) for k, v in (lb or {}).items()}
    fixed_map = {str(k): (None if v is None else int(v)) for k, v in (fixed or {}).items()}
    caps_map: dict[str, dict[int, int]] = {}
    raw_caps = caps if caps is not None else (task.get("caps") or {})
    for key, hours in raw_caps.items():
        caps_map[str(key)] = {int(h): int(v) for h, v in hours.items()}

    step_i = max(1, int(step))
    form = _MipFormulation([], [], [], [], [], [], {}, {})
    events: dict[tuple[str, str], set[int]] = defaultdict(set)
    flights_norm: list[dict[str, Any]] = []

    for raw_f in raw_flights:
        fid = str(raw_f["id"])
        sched_dep = int(raw_f.get("sched_dep", raw_f.get("scheduled_dep_min", 0)))
        block = int(raw_f.get("block", raw_f.get("duration_min", 60)))
        sched_arr = int(raw_f.get("sched_arr", raw_f.get("scheduled_arr_min", sched_dep + block)))
        orig = str(raw_f.get("orig", raw_f.get("origin", "JFK")))
        dest = str(raw_f.get("dest", raw_f.get("destination", "BOS")))
        family = str(raw_f.get("family", "A320"))
        pax = max(1, int(raw_f.get("pax", raw_f.get("passengers", 100))))
        f_lb = lb_map.get(fid, int(raw_f.get("lb", max(0, int(raw_f.get("earliest_dep_min", sched_dep)) - sched_dep))))
        f_dmax = int(raw_f.get("dmax", dmax_default))
        turn = int(turn_map.get(family, turn_all))
        flights_norm.append(
            {
                "id": fid,
                "sched_dep": sched_dep,
                "sched_arr": sched_arr,
                "block": block,
                "orig": orig,
                "dest": dest,
                "family": family,
                "pax": pax,
                "lb": f_lb,
                "dmax": f_dmax,
                "turn": turn,
            }
        )
        form.flight_ids.append(fid)
        if fid in fixed_map:
            form.copies[fid] = [] if fixed_map[fid] is None else [int(fixed_map[fid])]
        else:
            lo = max(sched_dep + f_lb, start_min, int(earliest) if earliest is not None else 0)
            hi = sched_dep + f_dmax
            form.copies[fid] = list(range(lo, hi + 1, step_i)) if lo <= hi else []
        for d in form.copies[fid]:
            events[(family, orig)].add(d)
            events[(family, dest)].add(d + block + turn)

    tails_norm: list[dict[str, Any]] = []
    for raw_t in raw_tails:
        tid = str(raw_t.get("tail", raw_t.get("id", "")))
        family = str(raw_t.get("family", "A320"))
        pos = str(raw_t.get("pos", raw_t.get("station", "JFK")))
        ready = int(raw_t.get("ready", start_min))
        end_req = str(raw_t.get("end_req", pos))
        tails_norm.append(
            {"id": tid, "family": family, "pos": pos, "ready": ready, "end_req": end_req}
        )
        events[(family, pos)].add(ready)

    node: dict[tuple[tuple[str, str], int], int] = {}
    for key in sorted(events):
        for t_ev in sorted(events[key]):
            node[(key, t_ev)] = len(node)
    over: dict[tuple[str, str], int] = {
        key: len(node) + idx for idx, key in enumerate(sorted(events))
    }
    flow: dict[int, dict[int, float]] = defaultdict(dict)

    def _arc(u: int | None, v: int | None, col_idx: int) -> None:
        if u is not None:
            flow[u][col_idx] = flow[u].get(col_idx, 0.0) - 1.0
        if v is not None:
            flow[v][col_idx] = flow[v].get(col_idx, 0.0) + 1.0

    cover: dict[str, dict[int, float]] = defaultdict(dict)
    capr: dict[tuple[str, int], dict[int, float]] = defaultdict(dict)
    pinned_use: dict[tuple[str, int], int] = defaultdict(int)
    n_flights = len(flights_norm)

    for idx, f in enumerate(flights_norm):
        fid = f["id"]
        w = _flight_weight(idx, n_flights)
        for d in form.copies[fid]:
            delay_cost = f["pax"] * max(0, d + f["block"] - f["sched_arr"])
            second_cost = (d - f["sched_dep"] + 1) * w
            col_idx = form.col(delay_cost, 1.0, True, second_cost)
            form.xs[(fid, d)] = col_idx
            _arc(
                node[((f["family"], f["orig"]), d)],
                node[((f["family"], f["dest"]), d + f["block"] + f["turn"])],
                col_idx,
            )
            cover[fid][col_idx] = 1.0
            for cap_key, tm in ((f"{f['orig']}:dep", d), (f"{f['dest']}:arr", d + f["block"])):
                hr = tm // 60
                if hr in caps_map.get(cap_key, {}):
                    if fid in fixed_map:
                        pinned_use[(cap_key, hr)] += 1
                    else:
                        capr[(cap_key, hr)][col_idx] = 1.0
        must_fly = fid in fixed_map and fixed_map[fid] is not None
        cancel_col = form.col(
            K_CANCEL * f["pax"],
            0.0 if must_fly else 1.0,
            True,
            (f["dmax"] + 2) * w,
        )
        cover[fid][cancel_col] = 1.0

    if not floor and tails_norm:
        n_tails = float(len(tails_norm))
        for key in sorted(events):
            ts = sorted(events[key])
            for a, b in zip(ts, ts[1:], strict=False):
                _arc(node[(key, a)], node[(key, b)], form.col(0.0, n_tails, False))
            _arc(node[(key, ts[-1])], over[key], form.col(0.0, n_tails, False))

        need: dict[tuple[str, str], int] = defaultdict(int)
        for t in tails_norm:
            need[(t["family"], t["end_req"])] += 1
        into: dict[tuple[str, str], dict[int, float]] = defaultdict(dict)
        for fam, a in sorted(events):
            for fam2, b in sorted(need):
                if fam2 == fam:
                    c_ferry = form.col(ferry_cost_between(airports, a, b), n_tails, True)
                    _arc(over[(fam, a)], None, c_ferry)
                    into[(fam, b)][c_ferry] = 1.0
        for key, n_req in sorted(need.items()):
            form.row(into[key], float(n_req), float(n_req))

        supply: dict[int, int] = defaultdict(int)
        for t in tails_norm:
            supply[node[((t["family"], t["pos"]), t["ready"])]] += 1
        for v in range(len(node) + len(over)):
            s_val = float(-supply[v])
            form.row(flow[v], s_val, s_val)

    for fid in form.flight_ids:
        form.row(cover[fid], 1.0, 1.0)
    for (cap_key, hr), row_coefs in sorted(capr.items()):
        rem_cap = float(max(0, caps_map[cap_key][hr] - pinned_use[(cap_key, hr)]))
        form.row(row_coefs, -math.inf, rem_cap)

    return form


def solve_airops_mip(
    task: Mapping[str, Any],
    *,
    lb: Mapping[str, int] | None = None,
    caps: Mapping[str, Mapping[int, int]] | None = None,
    fixed: Mapping[str, int | None] | None = None,
    earliest: int | None = None,
    floor: bool = False,
    step: int = 1,
    time_limit: float = 60.0,
    gap: float = GAP,
    threads: int = 1,
    canonical: bool = True,
) -> AirOpsMipSolution:
    """Solve the AirOps v1 time-line network MIP using HiGHS (``bench-or`` extra only).

    ``highspy`` is imported strictly inside this function, never at module top level.
    """
    try:
        import highspy  # noqa: PLC0415
    except ImportError as exc:
        raise BenchError(
            "airops_highs_unavailable: install optional 'bench-or' extra (highspy) "
            "for seal-time AirOps MIP reference solving."
        ) from exc

    form = build_airops_mip_formulation(
        task,
        lb=lb,
        caps=caps,
        fixed=fixed,
        earliest=earliest,
        floor=floor,
        step=step,
    )

    inf = float(highspy.kHighsInf)

    def _run_pass(
        costs: Sequence[float],
        rows: Sequence[tuple[dict[int, float], float, float]],
        rel_gap: float,
    ) -> tuple[str, float, float, float, float, list[float]]:
        h = highspy.Highs()
        h.setOptionValue("output_flag", False)
        h.setOptionValue("time_limit", float(time_limit))
        h.setOptionValue("threads", int(threads))
        h.setOptionValue("mip_rel_gap", float(rel_gap))
        n = len(costs)
        h.addVars(n, [0.0] * n, [float(u) for u in form.ub])
        h.changeColsCost(n, list(range(n)), [float(c) for c in costs])

        lowers: list[float] = []
        uppers: list[float] = []
        starts: list[int] = []
        indices: list[int] = []
        values: list[float] = []
        for coefs, lo, up in rows:
            starts.append(len(indices))
            lowers.append(-inf if math.isinf(lo) and lo < 0 else float(lo))
            uppers.append(inf if math.isinf(up) and up > 0 else float(up))
            for col_i, val in coefs.items():
                if val:
                    indices.append(int(col_i))
                    values.append(float(val))
        if rows:
            h.addRows(len(rows), lowers, uppers, len(indices), starts, indices, values)

        int_cols = [c for c, is_int in enumerate(form.integer) if is_int]
        if int_cols:
            h.changeColsIntegrality(
                len(int_cols),
                int_cols,
                [highspy.HighsVarType.kInteger] * len(int_cols),
            )
        t0 = time.monotonic()
        h.run()
        wall = time.monotonic() - t0
        status = str(h.modelStatusToString(h.getModelStatus()))
        info = h.getInfo()
        if int(info.primal_solution_status) != 2:
            raise BenchError(f"airops_mip_infeasible: HiGHS status={status!r}")
        sol_vec = list(h.getSolution().col_value)
        return (
            status,
            float(info.objective_function_value),
            float(info.mip_dual_bound),
            float(info.mip_gap),
            wall,
            sol_vec,
        )

    status, objective, bound, mip_gap, wall, x = _run_pass(form.cost, form.rows, gap)
    total_rows = len(form.rows)

    # Canonical second pass pinned by sum(cost * x) <= round(objective) + 0.5
    if canonical and status == "Optimal":
        pin_coefs = {c: v for c, v in enumerate(form.cost) if v}
        pinned_rows = [*form.rows, (pin_coefs, -math.inf, round(objective) + 0.5)]
        status2, _, _, _, wall2, x2 = _run_pass(form.second, pinned_rows, 0.0)
        wall += wall2
        total_rows = len(pinned_rows)
        if status2 == "Optimal":
            x = x2

    deps: dict[str, int | None] = {}
    for fid in form.flight_ids:
        chosen = [d for d in form.copies[fid] if x[form.xs[(fid, d)]] > 0.5]
        deps[fid] = chosen[0] if chosen else None

    highspy_ver = str(getattr(highspy, "__version__", "unknown"))
    return AirOpsMipSolution(
        status=status,
        objective=round(objective),
        bound=bound,
        gap_pct=round(100.0 * mip_gap, 4),
        wall_s=round(wall, 3),
        deps=deps,
        cols=len(form.cost),
        rows=total_rows,
        floor=floor,
        canonical=canonical,
        highspy_version=highspy_ver,
    )


def solve_airops_reference(
    task: Mapping[str, Any],
    *,
    time_limit: float = 60.0,
    step: int | None = None,
    canonical: bool | None = None,
) -> dict[str, Any]:
    """Compute sealable ``(anchor, floor)`` reference bundle via HiGHS.

    Automatically scales the departure-copy grid step to FAA slot grids (15/30 min)
    for full-network JetBlue storm days (>100 flights) while keeping 1-minute exact
    grids for smaller schedules unless ``step`` is explicitly supplied.
    """
    n_flights = len(task.get("flights") or ())
    eff_step = int(step) if step is not None else (30 if n_flights > 300 else (15 if n_flights > 100 else 1))
    eff_canonical = bool(canonical) if canonical is not None else (n_flights <= 100)
    anchor_sol = solve_airops_mip(
        task, floor=False, step=eff_step, time_limit=time_limit, canonical=eff_canonical
    )
    floor_sol = solve_airops_mip(
        task, floor=True, step=eff_step, time_limit=time_limit, canonical=False
    )
    return {
        "anchor_cost": anchor_sol.objective,
        "floor_cost": floor_sol.objective,
        "lower_bound": anchor_sol.bound,
        "proven_optimal": anchor_sol.proven,
        "optimal_deps": dict(anchor_sol.deps),
        "floor_deps": dict(floor_sol.deps),
        "solver": "highs-mip",
        "highspy_version": anchor_sol.highspy_version,
        "anchor_solution": anchor_sol.to_dict(),
        "floor_solution": floor_sol.to_dict(),
    }


# ---------------------------------------------------------------------------
# Deterministic offline synthetic storm-day pack builder (CI / tests)
# ---------------------------------------------------------------------------


def _det_int(seed_key: str, lo: int, hi: int) -> int:
    digest = hashlib.sha256(seed_key.encode("utf-8")).digest()
    val = int.from_bytes(digest[:4], "big")
    return lo + (val % (hi - lo + 1))


def build_synthetic_storm_day(
    date_str: str,
    *,
    hub: str | None = None,
    split: str = "eval",
    seed: int = 0,
    include_crews: bool = True,
    include_passengers: bool = True,
) -> dict[str, Any]:
    """Build a deterministic offline AirOps storm-day task for CI and sealer tests.

    Uses only public-domain airport/regulatory geometry and deterministic SHA-256
    hashing — zero network access and zero third-party redistribution.
    """
    resolved_hub = hub or B6_V2_EVAL_DATES.get(date_str) or "JFK"
    alt_hub = "BOS" if resolved_hub == "JFK" else "JFK"
    spokes = ("FLL", "MCO", "DCA")
    base_key = f"airops-day:{date_str}:{resolved_hub}:{seed}"
    delay_min = _det_int(f"{base_key}:delay", 30, 110)
    cap_drop = _det_int(f"{base_key}:cap", 1, 2)
    task_id = f"b6-{date_str.replace('-', '')}-0400"

    tails = [
        {"id": "N501JB", "tail": "N501JB", "family": "A320", "seats": 162, "pos": resolved_hub, "ready": 0, "end_req": resolved_hub},
        {"id": "N502JB", "tail": "N502JB", "family": "A320", "seats": 162, "pos": alt_hub, "ready": 0, "end_req": alt_hub},
        {"id": "N201JB", "tail": "N201JB", "family": "A220", "seats": 140, "pos": resolved_hub, "ready": 0, "end_req": resolved_hub},
    ]

    flights = [
        {
            "id": "F1",
            "flight": "B6101",
            "tail_id": "N501JB",
            "family": "A320",
            "orig": resolved_hub,
            "dest": alt_hub,
            "scheduled_dep_min": 60,
            "earliest_dep_min": 60 + delay_min,
            "duration_min": 75,
            "passengers": 135,
            "seats": 162,
            "lb": delay_min,
            "dmax": 360,
            "delay_event_id": "ev-gdp-1",
            "delay_cost_per_min": 2.0,
        },
        {
            "id": "F2",
            "flight": "B6102",
            "tail_id": "N501JB",
            "family": "A320",
            "orig": alt_hub,
            "dest": resolved_hub,
            "scheduled_dep_min": 180,
            "earliest_dep_min": 180,
            "duration_min": 75,
            "passengers": 128,
            "seats": 162,
            "lb": 0,
            "dmax": 360,
            "delay_cost_per_min": 2.0,
        },
        {
            "id": "F3",
            "flight": "B6201",
            "tail_id": "N502JB",
            "family": "A320",
            "orig": alt_hub,
            "dest": spokes[0],
            "scheduled_dep_min": 195,
            "earliest_dep_min": 195,
            "duration_min": 165,
            "passengers": 140,
            "seats": 162,
            "lb": 0,
            "dmax": 360,
            "delay_cost_per_min": 2.0,
        },
        {
            "id": "F4",
            "flight": "B6301",
            "tail_id": "N201JB",
            "family": "A220",
            "orig": resolved_hub,
            "dest": spokes[0],
            "scheduled_dep_min": 240,
            "earliest_dep_min": 240,
            "duration_min": 165,
            "passengers": 110,
            "seats": 140,
            "lb": 0,
            "dmax": 360,
            "delay_cost_per_min": 2.0,
        },
    ]

    events = [
        {
            "event_id": "ev-gdp-1",
            "kind": "advisory",
            "event_hour": 120,
            "lead": 120,
            "speaker": "FAA Command Center",
            "text": f"GDP issued for {resolved_hub} on {date_str}; flight F1 delayed by {delay_min} min.",
        }
    ]
    caps = {
        f"{resolved_hub}:dep": {1: max(1, 3 - cap_drop), 2: 3, 3: 3, 4: 3},
        f"{alt_hub}:arr": {2: 3, 3: 3, 4: 3},
    }

    task: dict[str, Any] = {
        "task_id": task_id,
        "date": date_str,
        "split": split,
        "hub": resolved_hub,
        "sim_domain": "airops",
        "start_min": 0,
        "horizon_end": 480,
        "turn_all": DEFAULT_TURN_MIN,
        "dmax": DEFAULT_DMAX_MIN,
        "rules": {"reward": 3},
        "airports": {k: dict(CORE_AIRPORTS[k]) for k in (resolved_hub, alt_hub, spokes[0])},
        "aircraft": tails,
        "tails": tails,
        "flights": flights,
        "caps": caps,
        "events": events,
        "outages": [],
        "synthetic_fixture": True,
        "provenance": "synthetic_offline_fixture",
        "sources": dict(SYNTHETIC_FIXTURE_SOURCES),
    }

    if include_crews:
        crews_list = [
            {
                "id": "P-A32X-1",
                "kind": "pilot",
                "group": "A32X",
                "size": crew_size("pilot"),
                "home": resolved_hub,
                "station": resolved_hub,
                "ready": 0,
                "report": 0,
                "hour": 6,
                "trip": ["F1", "F2"],
            },
            {
                "id": "C-A32X-1",
                "kind": "cabin",
                "group": "A32X",
                "size": crew_size("cabin", seats=162),
                "home": resolved_hub,
                "station": resolved_hub,
                "ready": 0,
                "report": 0,
                "hour": 6,
                "trip": ["F1", "F2"],
            },
            {
                "id": "P-A32X-2",
                "kind": "pilot",
                "group": "A32X",
                "size": crew_size("pilot"),
                "home": alt_hub,
                "station": alt_hub,
                "ready": 120,
                "report": 120,
                "hour": 8,
                "trip": ["F3"],
            },
            {
                "id": "C-A32X-2",
                "kind": "cabin",
                "group": "A32X",
                "size": crew_size("cabin", seats=162),
                "home": alt_hub,
                "station": alt_hub,
                "ready": 120,
                "report": 120,
                "hour": 8,
                "trip": ["F3"],
            },
            {
                "id": "P-A220-1",
                "kind": "pilot",
                "group": "A220",
                "size": crew_size("pilot"),
                "home": resolved_hub,
                "station": resolved_hub,
                "ready": 180,
                "report": 180 - REPORT,
                "hour": 8,
                "trip": ["F4"],
            },
            {
                "id": "C-A220-1",
                "kind": "cabin",
                "group": "A220",
                "size": crew_size("cabin", seats=140),
                "home": resolved_hub,
                "station": resolved_hub,
                "ready": 180,
                "report": 180 - REPORT,
                "hour": 8,
                "trip": ["F4"],
            },
            {
                "id": "RP-A32X-S0",
                "kind": "pilot",
                "group": "A32X",
                "size": crew_size("pilot"),
                "home": resolved_hub,
                "station": resolved_hub,
                "reserve": "short",
                "report": None,
                "rap": 0,
                "until": RAP,
                "lead": 120,
            },
            {
                "id": "RP-A32X-A0",
                "kind": "pilot",
                "group": "A32X",
                "size": crew_size("pilot"),
                "home": alt_hub,
                "station": alt_hub,
                "reserve": "standby",
                "report": 60,
                "hour": 7,
                "ready": 60 + BRIEF,
                "until": 60 + STANDBY,
            },
        ]
        task["crews"] = crews_list
        task["crew_connect_min"] = CONNECT

    if include_passengers:
        pax_flights = [
            PaxFlight(
                id=f["id"],
                orig=f["orig"],
                dest=f["dest"],
                sched_dep=f["scheduled_dep_min"],
                sched_arr=f["scheduled_dep_min"] + f["duration_min"],
                pax=f["passengers"],
                seats=f["seats"],
                family=f["family"],
            )
            for f in flights
        ]
        later_seats = [
            LaterSeat(
                flight=f"{f.id}+{day}",
                orig=f.orig,
                dest=f.dest,
                dep=f.sched_dep + 1440 * day,
                arr=f.sched_arr + 1440 * day,
                free=max(10, f.seats - f.pax),
                day=day,
            )
            for day in range(1, 6)
            for f in pax_flights
        ]
        booked = book_itineraries(
            pax_flights,
            default_transfer_share=0.2,
            later=later_seats,
            fare=DEFAULT_FARE_PAX_MIN,
            source=f"synthetic-od:{date_str}",
        )
        task["passengers"] = booked.to_dict()

    return task


def build_offline_day_pack(
    dates: Sequence[str] | None = None,
    *,
    include_train: bool = False,
    include_crews: bool = True,
    include_passengers: bool = True,
    seed: int = 0,
) -> dict[str, Any]:
    """Build a deterministic offline storm-day pack (default: 24 eval + 2 control = 26 days)."""
    if dates is not None:
        selected = [(str(d), B6_V2_EVAL_DATES.get(str(d)), "custom") for d in dates]
    else:
        selected = [(d, hub, "eval") for d, hub in B6_V2_EVAL_DATES.items()]
        selected.extend((d, "JFK", "control") for d in B6_V2_CONTROL_DATES)
        if include_train:
            selected.extend((d, "JFK", "train") for d in B6_V2_TRAIN_DATES)

    tasks: list[dict[str, Any]] = []
    manifest_hashes: dict[str, str] = {}
    for date_str, hub, split in selected:
        t = build_synthetic_storm_day(
            date_str,
            hub=hub,
            split=split,
            seed=seed,
            include_crews=include_crews,
            include_passengers=include_passengers,
        )
        canonical_bytes = json.dumps(t, sort_keys=True, separators=(",", ":")).encode("utf-8")
        manifest_hashes[t["task_id"]] = hashlib.sha256(canonical_bytes).hexdigest()
        tasks.append(t)

    return {
        "pack": "airops-b6-v2-offline-synthetic",
        "synthetic_fixture": True,
        "provenance": "synthetic_offline_fixture",
        "task_count": len(tasks),
        "tasks": tasks,
        "sha256_by_task": manifest_hashes,
        "sources": dict(SYNTHETIC_FIXTURE_SOURCES),
    }


# ---------------------------------------------------------------------------
# Real public-domain BTS / FAA / IEM raw-dir storm-day ingestion (N3)
# ---------------------------------------------------------------------------


_BTS_REQUIRED_COLUMNS: frozenset[str] = frozenset(
    {"FlightDate", "Reporting_Airline", "Origin", "Dest", "CRSDepTime"}
)
_ATCSCC_TITLE_RE = re.compile(r"(?:GDP|GROUND\s+DELAY|GROUND\s+STOP|GS|AFP)[^\n<]{0,160}", re.IGNORECASE)


def _parse_hhmm_minutes(raw: str | None) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        val = int(float(text))
    except ValueError:
        return None
    hours, mins = divmod(val, 100)
    if not (0 <= hours <= 24 and 0 <= mins < 60):
        return None
    return hours * 60 + mins


def _parse_float_or_zero(raw: str | None) -> float:
    text = str(raw or "").strip()
    if not text:
        return 0.0
    try:
        v = float(text)
        return v if math.isfinite(v) else 0.0
    except ValueError:
        return 0.0


def _infer_aircraft_family_and_seats(
    tail: str,
    registry: Mapping[str, tuple[str, int]] | None = None,
) -> tuple[str, int]:
    if registry and tail in registry:
        return registry[tail]
    norm = tail.strip().upper()
    if norm.startswith(("N2", "N3")):
        return "A220", 140
    if norm.startswith(("N9", "N4")):
        return "A321", 200
    if norm.startswith("N1"):
        return "E190", 100
    return "A320", 162


def _load_faa_registry_map(raw_dir: Path) -> tuple[dict[str, tuple[str, int]], dict[str, str]]:
    """Optionally load tail -> (family, seats) from FAA ReleasableAircraft.zip / MASTER.txt."""
    reg: dict[str, tuple[str, int]] = {}
    hashes: dict[str, str] = {}
    candidates = [
        raw_dir / "faa" / "ReleasableAircraft.zip",
        raw_dir / "ReleasableAircraft.zip",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        raw_bytes = path.read_bytes()
        hashes[path.relative_to(raw_dir).as_posix()] = hashlib.sha256(raw_bytes).hexdigest()
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                master_name = next(
                    (n for n in zf.namelist() if n.upper().endswith(("MASTER.TXT", "MASTER.CSV"))),
                    None,
                )
                if master_name is None:
                    continue
                with zf.open(master_name) as fh:
                    reader = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8", errors="replace"))
                    for row in reader:
                        n_num = str(row.get("N-NUMBER") or row.get("TAIL") or "").strip().upper()
                        if not n_num:
                            continue
                        tail = n_num if n_num.startswith("N") else f"N{n_num}"
                        model = str(row.get("MFR MDL CODE") or row.get("MODEL") or "").upper()
                        if "220" in model or "BD-500" in model:
                            reg[tail] = ("A220", 140)
                        elif "321" in model:
                            reg[tail] = ("A321", 200)
                        elif "190" in model:
                            reg[tail] = ("E190", 100)
                        elif "320" in model:
                            reg[tail] = ("A320", 162)
        except (zipfile.BadZipFile, OSError, ValueError):
            continue
    return reg, hashes


def _load_atcscc_events_for_day(raw_dir: Path, date_str: str, hub: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    events: list[dict[str, Any]] = []
    hashes: dict[str, str] = {}
    day_dir = raw_dir / "atcscc" / date_str
    if not day_dir.is_dir():
        return events, hashes
    for p in sorted(day_dir.iterdir()):
        if not p.is_file():
            continue
        raw_bytes = p.read_bytes()
        hashes[p.relative_to(raw_dir).as_posix()] = hashlib.sha256(raw_bytes).hexdigest()
        text = raw_bytes.decode("utf-8", errors="replace")
        for idx, m in enumerate(_ATCSCC_TITLE_RE.finditer(text)):
            snippet = " ".join(m.group(0).split())
            if hub.upper() not in snippet.upper() and idx >= 3:
                continue
            events.append(
                {
                    "event_id": f"ev-atcscc-{date_str}-{idx + 1}",
                    "kind": "advisory",
                    "event_hour": 120 + idx * 60,
                    "lead": 120,
                    "speaker": "FAA ATCSCC",
                    "text": snippet[:240],
                }
            )
            if len(events) >= 4:
                break
    return events, hashes


def _iter_bts_csv_rows(raw_dir: Path) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Read BTS On-Time rows from ``*.zip`` and ``*.csv`` files inside ``raw_dir``."""
    rows: list[dict[str, str]] = []
    hashes: dict[str, str] = {}

    zip_files = sorted(
        p for p in raw_dir.rglob("*.zip") if "releasableaircraft" not in p.name.lower()
    )
    for zp in zip_files:
        raw_bytes = zp.read_bytes()
        rel = zp.relative_to(raw_dir).as_posix()
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
                csv_members = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                matched_any = False
                for member in csv_members:
                    with zf.open(member) as fh:
                        reader = csv.DictReader(
                            io.TextIOWrapper(fh, encoding="utf-8-sig", errors="replace")
                        )
                        cols = set(reader.fieldnames or ())
                        if not _BTS_REQUIRED_COLUMNS.issubset(cols):
                            continue
                        matched_any = True
                        for r in reader:
                            rows.append(dict(r))
                if matched_any:
                    hashes[rel] = hashlib.sha256(raw_bytes).hexdigest()
        except zipfile.BadZipFile as exc:
            raise BenchError(f"airops_bts_invalid_zip: {zp.name}: {exc}") from exc

    csv_files = sorted(
        p for p in raw_dir.rglob("*.csv") if "iem/metar" not in p.relative_to(raw_dir).as_posix()
    )
    for cp in csv_files:
        raw_bytes = cp.read_bytes()
        rel = cp.relative_to(raw_dir).as_posix()
        reader = csv.DictReader(
            io.StringIO(raw_bytes.decode("utf-8-sig", errors="replace"))
        )
        cols = set(reader.fieldnames or ())
        if not _BTS_REQUIRED_COLUMNS.issubset(cols):
            continue
        hashes[rel] = hashlib.sha256(raw_bytes).hexdigest()
        for r in reader:
            rows.append(dict(r))

    return rows, hashes


def _resolve_b6_v2_date_meta(date_str: str) -> tuple[str, str]:
    """Return ``(split, hub)`` matching the published ``b6-v2`` 70-date split."""
    if date_str in B6_V2_EVAL_DATES:
        return "eval", str(B6_V2_EVAL_DATES[date_str])
    if date_str in B6_V2_CONTROL_DATES:
        return "control", "JFK"
    if date_str in B6_V2_TRAIN_DATES:
        return "train", "JFK"
    return "train", "JFK"


def _build_day_task_from_bts_rows(
    date_str: str,
    day_rows: Sequence[Mapping[str, str]],
    *,
    hub: str,
    split: str,
    registry: Mapping[str, tuple[str, int]],
    atcscc_events: Sequence[Mapping[str, Any]],
    include_crews: bool = True,
    include_passengers: bool = True,
) -> dict[str, Any] | None:
    """Build one AirOps storm-day task directly from real BTS On-Time rows."""
    parsed_legs: list[dict[str, Any]] = []
    for r in day_rows:
        orig = str(r.get("Origin") or "").strip().upper()
        dest = str(r.get("Dest") or "").strip().upper()
        if not orig or not dest:
            continue
        sched_dep = _parse_hhmm_minutes(r.get("CRSDepTime"))
        if sched_dep is None:
            continue
        elapsed = int(round(_parse_float_or_zero(r.get("CRSElapsedTime"))))
        if elapsed <= 0:
            crs_arr = _parse_hhmm_minutes(r.get("CRSArrTime"))
            if crs_arr is not None:
                elapsed = (crs_arr - sched_dep) % 1440
        elapsed = max(30, elapsed if elapsed > 0 else 75)
        dep_delay = max(0.0, _parse_float_or_zero(r.get("DepDelay")))
        late_ac = max(0.0, _parse_float_or_zero(r.get("LateAircraftDelay")))
        lb = int(round(max(0.0, dep_delay - late_ac)))
        tail = str(r.get("Tail_Number") or "").strip().upper()
        flt_num = str(r.get("Flight_Number_Reporting_Airline") or "").strip()
        cancelled = int(round(_parse_float_or_zero(r.get("Cancelled"))))
        cancel_code = str(r.get("CancellationCode") or "").strip().upper()
        parsed_legs.append(
            {
                "orig": orig,
                "dest": dest,
                "sched_dep": sched_dep,
                "duration_min": elapsed,
                "lb": lb,
                "tail": tail,
                "flight_num": flt_num,
                "cancelled": cancelled,
                "cancel_code": cancel_code,
            }
        )

    if not parsed_legs:
        return None

    # Prefer legs whose tails touch the hub; if none explicitly touch hub, keep all carrier legs
    hub_tails = {
        leg["tail"]
        for leg in parsed_legs
        if leg["tail"] and (leg["orig"] == hub or leg["dest"] == hub)
    }
    scoped_legs = [
        leg
        for leg in parsed_legs
        if ((leg["tail"] in hub_tails) if hub_tails else bool(leg["tail"]))
    ]
    if not scoped_legs:
        # Synthesize deterministic tail labels only if BTS rows lacked Tail_Number
        scoped_legs = parsed_legs
    scoped_legs.sort(key=lambda x: (x["sched_dep"], x["orig"], x["dest"], x["flight_num"]))

    min_dep = min(leg["sched_dep"] for leg in scoped_legs)
    base_min = max(0, (min_dep // 60) * 60 - 60)

    tails_by_id: dict[str, dict[str, Any]] = {}
    tail_trips: dict[str, list[str]] = defaultdict(list)
    flights: list[dict[str, Any]] = []
    airports_used: set[str] = {hub}
    dep_counts_by_station_hour: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    arr_counts_by_station_hour: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    delayed_events: list[dict[str, Any]] = []

    for idx, leg in enumerate(scoped_legs, start=1):
        fid = f"F{idx}"
        tail_id = leg["tail"] or f"N{500 + (idx % 90)}JB"
        family, seats = _infer_aircraft_family_and_seats(tail_id, registry)
        rel_dep = max(0, leg["sched_dep"] - base_min)
        dur = leg["duration_min"]
        lb = leg["lb"]
        orig = leg["orig"]
        dest = leg["dest"]
        airports_used.add(orig)
        airports_used.add(dest)

        if tail_id not in tails_by_id:
            tails_by_id[tail_id] = {
                "id": tail_id,
                "tail": tail_id,
                "family": family,
                "seats": seats,
                "pos": orig,
                "ready": 0,
                "end_req": dest,
            }
        else:
            tails_by_id[tail_id]["end_req"] = dest

        tail_trips[tail_id].append(fid)
        dep_h = rel_dep // 60
        arr_h = (rel_dep + dur) // 60
        dep_counts_by_station_hour[f"{orig}:dep"][dep_h] += 1
        arr_counts_by_station_hour[f"{dest}:arr"][arr_h] += 1

        pax_count = max(40, int(round(seats * 0.82)))
        delay_ev_id: str | None = None
        if lb > 0:
            delay_ev_id = f"ev-bts-delay-{fid}"
            delayed_events.append(
                {
                    "event_id": delay_ev_id,
                    "kind": "advisory",
                    "event_hour": max(60, ((rel_dep // 60) * 60)),
                    "lead": 120,
                    "speaker": "BTS/FAA Operations Log",
                    "text": f"Flight {fid} ({orig}->{dest}) exogenous delay floor {lb} min on {date_str}.",
                }
            )

        flight_entry: dict[str, Any] = {
            "id": fid,
            "flight": f"B6{leg['flight_num'] or idx}",
            "tail_id": tail_id,
            "family": family,
            "orig": orig,
            "dest": dest,
            "scheduled_dep_min": rel_dep,
            "earliest_dep_min": rel_dep + lb,
            "duration_min": dur,
            "passengers": pax_count,
            "seats": seats,
            "lb": lb,
            "dmax": DEFAULT_DMAX_MIN,
            "delay_cost_per_min": 2.0,
        }
        if delay_ev_id is not None:
            flight_entry["delay_event_id"] = delay_ev_id
        flights.append(flight_entry)

    tails = [tails_by_id[k] for k in sorted(tails_by_id)]
    horizon_end = max(
        480,
        max(int(f["scheduled_dep_min"]) + int(f["duration_min"]) + 120 for f in flights),
    )

    caps: dict[str, dict[int, int]] = {}
    for station_key, hour_counts in (*dep_counts_by_station_hour.items(), *arr_counts_by_station_hour.items()):
        caps[station_key] = {int(h): max(2, int(cnt) + 1) for h, cnt in sorted(hour_counts.items())}

    events: list[dict[str, Any]] = [dict(ev) for ev in atcscc_events]
    events.extend(delayed_events[:12])
    if not events:
        events.append(
            {
                "event_id": f"ev-bts-day-{date_str}",
                "kind": "advisory",
                "event_hour": 120,
                "lead": 120,
                "speaker": "FAA Command Center",
                "text": f"Routine operations advisory for {hub} on {date_str} (BTS On-Time record).",
            }
        )

    airports_map: dict[str, dict[str, Any]] = {}
    for code in sorted(airports_used):
        if code in CORE_AIRPORTS:
            airports_map[code] = dict(CORE_AIRPORTS[code])
        else:
            airports_map[code] = {
                "name": code,
                "lat": CORE_AIRPORTS["JFK"]["lat"],
                "lon": CORE_AIRPORTS["JFK"]["lon"],
                "tz": "America/New_York",
            }

    task_id = f"b6-{date_str.replace('-', '')}-0400"
    task: dict[str, Any] = {
        "task_id": task_id,
        "date": date_str,
        "split": split,
        "hub": hub,
        "sim_domain": "airops",
        "start_min": 0,
        "horizon_end": horizon_end,
        "turn_all": DEFAULT_TURN_MIN,
        "dmax": DEFAULT_DMAX_MIN,
        "rules": {"reward": 3},
        "airports": airports_map,
        "aircraft": tails,
        "tails": tails,
        "flights": flights,
        "caps": caps,
        "events": events,
        "outages": [],
        "synthetic_fixture": False,
        "provenance": "public_domain_bts_faa_iem",
        "sources": dict(PUBLIC_DOMAIN_SOURCES),
    }

    if include_crews:
        crews_list: list[dict[str, Any]] = []
        for idx, t in enumerate(tails, start=1):
            tid_s = str(t["id"])
            group = "A220" if t["family"] == "A220" else "E190" if t["family"] == "E190" else "A32X"
            trip = list(tail_trips.get(tid_s) or ())
            if not trip:
                continue
            crews_list.append(
                {
                    "id": f"P-{group}-{idx}",
                    "kind": "pilot",
                    "group": group,
                    "size": crew_size("pilot"),
                    "home": str(t["pos"]),
                    "station": str(t["pos"]),
                    "ready": 0,
                    "report": 0,
                    "hour": 6,
                    "trip": trip,
                }
            )
            crews_list.append(
                {
                    "id": f"C-{group}-{idx}",
                    "kind": "cabin",
                    "group": group,
                    "size": crew_size("cabin", seats=int(t["seats"])),
                    "home": str(t["pos"]),
                    "station": str(t["pos"]),
                    "ready": 0,
                    "report": 0,
                    "hour": 6,
                    "trip": trip,
                }
            )
        task["crews"] = crews_list
        task["crew_connect_min"] = CONNECT

    if include_passengers:
        pax_flights = [
            PaxFlight(
                id=f["id"],
                orig=f["orig"],
                dest=f["dest"],
                sched_dep=f["scheduled_dep_min"],
                sched_arr=f["scheduled_dep_min"] + f["duration_min"],
                pax=f["passengers"],
                seats=f["seats"],
                family=f["family"],
            )
            for f in flights
        ]
        later_seats = [
            LaterSeat(
                flight=f"{f.id}+{day}",
                orig=f.orig,
                dest=f.dest,
                dep=f.sched_dep + 1440 * day,
                arr=f.sched_arr + 1440 * day,
                free=max(10, f.seats - f.pax),
                day=day,
            )
            for day in range(1, 6)
            for f in pax_flights
        ]
        booked = book_itineraries(
            pax_flights,
            default_transfer_share=0.2,
            later=later_seats,
            fare=DEFAULT_FARE_PAX_MIN,
            source=f"bts-ontime:{date_str}",
        )
        task["passengers"] = booked.to_dict()

    return task


def _normalize_upstream_jsonl_task(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a pre-built real BTS/FAA JSONL task record into ``AirOpsWorld`` schema."""
    if raw.get("synthetic_fixture") is True or str(raw.get("provenance") or "") == "synthetic_offline_fixture":
        raise BenchError(
            "airops_synthetic_in_raw_dir: raw_dir contains a synthetic fixture task; "
            "provide real public-domain BTS/FAA records or pass --offline-fixtures"
        )
    tid = str(raw.get("task_id") or "").strip()
    if not tid:
        raise BenchError("airops_raw_task_missing_id: JSONL task missing task_id")
    date_str = str(raw.get("date") or "").strip()
    default_split, default_hub = _resolve_b6_v2_date_meta(date_str) if date_str else ("train", "JFK")
    split = str(raw.get("split") or default_split).strip()
    hub = str(raw.get("hub") or default_hub).strip()

    raw_tails = list(raw.get("aircraft") or raw.get("tails") or ())
    norm_tails: list[dict[str, Any]] = []
    for t in raw_tails:
        td = dict(t)
        t_id = str(td.get("id") or td.get("tail") or "").strip()
        if not t_id:
            continue
        td["id"] = t_id
        td["tail"] = t_id
        td.setdefault("family", "A320")
        td.setdefault("seats", 162)
        td.setdefault("pos", hub)
        td.setdefault("ready", 0)
        td.setdefault("end_req", td["pos"])
        norm_tails.append(td)

    raw_flights = list(raw.get("flights") or ())
    norm_flights: list[dict[str, Any]] = []
    for f in raw_flights:
        fd = dict(f)
        sched_dep = int(fd.get("scheduled_dep_min", fd.get("sched_dep", 0)))
        dur = int(fd.get("duration_min", fd.get("block", 60)))
        lb = int(fd.get("lb", max(0, int(fd.get("earliest_dep_min", sched_dep)) - sched_dep)))
        fd["scheduled_dep_min"] = sched_dep
        fd["earliest_dep_min"] = int(fd.get("earliest_dep_min", sched_dep + lb))
        fd["duration_min"] = max(1, dur)
        fd["passengers"] = max(1, int(fd.get("passengers", fd.get("pax", 100))))
        fd["seats"] = max(fd["passengers"], int(fd.get("seats", 162)))
        fd["lb"] = lb
        fd.setdefault("dmax", int(raw.get("dmax", DEFAULT_DMAX_MIN)))
        fd.setdefault("tail_id", str(fd.get("tail") or (norm_tails[0]["id"] if norm_tails else "")))
        fd.setdefault("family", "A320")
        fd.setdefault("orig", hub)
        fd.setdefault("dest", "BOS" if hub == "JFK" else "JFK")
        fd.setdefault("delay_cost_per_min", 2.0)
        norm_flights.append(fd)

    if not norm_flights:
        raise BenchError(f"airops_raw_task_empty: task {tid!r} has zero flights")

    out: dict[str, Any] = {
        k: v
        for k, v in raw.items()
        if k not in ("reference", "optimal_cost", "optimal_objective", "anchor_cost", "floor_cost", "lower_bound", "optimal_deps", "floor_deps")
    }
    out.update(
        {
            "task_id": tid,
            "date": date_str,
            "split": split,
            "hub": hub,
            "sim_domain": "airops",
            "start_min": int(raw.get("start_min", raw.get("start", 0))),
            "horizon_end": int(
                raw.get(
                    "horizon_end",
                    max(480, max(f["scheduled_dep_min"] + f["duration_min"] + 120 for f in norm_flights)),
                )
            ),
            "turn_all": int(raw.get("turn_all", DEFAULT_TURN_MIN)),
            "dmax": int(raw.get("dmax", DEFAULT_DMAX_MIN)),
            "rules": dict(raw.get("rules") or {"reward": 3}),
            "airports": dict(raw.get("airports") or CORE_AIRPORTS),
            "aircraft": norm_tails,
            "tails": norm_tails,
            "flights": norm_flights,
            "caps": dict(raw.get("caps") or {}),
            "events": list(raw.get("events") or raw.get("news") or ()),
            "outages": list(raw.get("outages") or ()),
            "synthetic_fixture": False,
            "provenance": "public_domain_bts_faa_iem",
            "sources": dict(PUBLIC_DOMAIN_SOURCES),
        }
    )
    return out


def load_bts_faa_raw_dir(
    raw_dir: str | Path,
    *,
    dates: Sequence[str] | None = None,
    carrier: str = "B6",
    include_crews: bool = True,
    include_passengers: bool = True,
) -> dict[str, Any]:
    """Ingest real public-domain BTS/FAA/IEM storm-day data from ``raw_dir`` (pure stdlib).

    Supports two real-data layouts under ``raw_dir``:
    1. Public-domain BTS On-Time monthly ``*.zip`` / ``*.csv`` files (matching
       :func:`fetch_public_domain_inputs` & upstream ``bts.py``), optionally paired
       with ``faa/ReleasableAircraft.zip`` and ``atcscc/<date>/*`` advisories.
    2. Pre-extracted real BTS/FAA ``tasks.jsonl`` / ``*.jsonl`` packs matching the
       ``b6-v2`` schema (refuses any synthetic fixture records).
    """
    root = Path(raw_dir).expanduser().resolve()
    if not root.is_dir():
        raise BenchError(f"airops_raw_dir_missing: {root} does not exist")

    allowed_dates = {str(d).strip() for d in dates} if dates is not None else None
    input_hashes: dict[str, str] = {}
    tasks: list[dict[str, Any]] = []

    # Layout 1: BTS On-Time zips / CSVs
    bts_rows, bts_hashes = _iter_bts_csv_rows(root)
    input_hashes.update(bts_hashes)
    if bts_rows:
        registry, reg_hashes = _load_faa_registry_map(root)
        input_hashes.update(reg_hashes)
        by_date: dict[str, list[dict[str, str]]] = defaultdict(list)
        target_carrier = carrier.strip().upper()
        for row in bts_rows:
            airline = str(row.get("Reporting_Airline") or "").strip().upper()
            if target_carrier and airline != target_carrier:
                continue
            fdate = str(row.get("FlightDate") or "").strip()
            if not fdate:
                continue
            if allowed_dates is not None and fdate not in allowed_dates:
                continue
            by_date[fdate].append(row)

        for fdate in sorted(by_date):
            split, hub = _resolve_b6_v2_date_meta(fdate)
            atcscc_events, atcscc_hashes = _load_atcscc_events_for_day(root, fdate, hub)
            input_hashes.update(atcscc_hashes)
            task = _build_day_task_from_bts_rows(
                fdate,
                by_date[fdate],
                hub=hub,
                split=split,
                registry=registry,
                atcscc_events=atcscc_events,
                include_crews=include_crews,
                include_passengers=include_passengers,
            )
            if task is not None:
                tasks.append(task)
    else:
        # Layout 2: real BTS/FAA pre-extracted tasks.jsonl
        jsonl_files = sorted(root.rglob("*.jsonl"))
        for jf in jsonl_files:
            raw_bytes = jf.read_bytes()
            input_hashes[jf.relative_to(root).as_posix()] = hashlib.sha256(raw_bytes).hexdigest()
            for line in raw_bytes.decode("utf-8").splitlines():
                line_s = line.strip()
                if not line_s:
                    continue
                rec = json.loads(line_s)
                if not isinstance(rec, Mapping):
                    continue
                task = _normalize_upstream_jsonl_task(rec)
                if allowed_dates is not None and task.get("date") not in allowed_dates:
                    continue
                tasks.append(task)

    if not tasks:
        raise BenchError(
            f"airops_raw_dir_empty: {root} yielded zero real BTS/FAA storm-day tasks "
            "(expected BTS On-Time .zip/.csv or real tasks.jsonl)"
        )

    manifest_hashes: dict[str, str] = {}
    for t in tasks:
        canonical_bytes = json.dumps(t, sort_keys=True, separators=(",", ":")).encode("utf-8")
        manifest_hashes[str(t["task_id"])] = hashlib.sha256(canonical_bytes).hexdigest()

    return {
        "pack": "airops-b6-v2-bts",
        "synthetic_fixture": False,
        "provenance": "public_domain_bts_faa_iem",
        "task_count": len(tasks),
        "tasks": tasks,
        "sha256_by_task": manifest_hashes,
        "input_sha256s": input_hashes,
        "sources": dict(PUBLIC_DOMAIN_SOURCES),
    }


# ---------------------------------------------------------------------------
# Real public-domain BTS / FAA / IEM fetcher (VM-3 sealing path)
# ---------------------------------------------------------------------------


def bts_ontime_url(month: str) -> str:
    """Return public-domain BTS On-Time monthly zip URL for ``YYYY-MM``."""
    year_s, month_s = month.split("-")
    return BTS_ONTIME_URL.format(year=int(year_s), month=int(month_s))


def faa_atcscc_list_url(day: str) -> str:
    """Return public-domain FAA ATCSCC advisory list URL for UTC ``YYYY-MM-DD``."""
    return FAA_ATCSCC_LIST_URL.format(day=day)


def faa_registry_url() -> str:
    """Return public-domain FAA Civil Aviation Registry zip URL."""
    return FAA_REGISTRY_URL


def _month_span(month: str) -> tuple[str, str]:
    year_s, month_s = month.split("-")
    year_i, month_i = int(year_s), int(month_s)
    return f"{year_i}-{month_i:02d}-01", f"{year_i + month_i // 12}-{month_i % 12 + 1:02d}-01"


def iem_metar_url(hub: str, month: str) -> str:
    """Return public-domain IEM ASOS METAR CSV URL for ``hub`` and ``YYYY-MM``."""
    sts, ets = _month_span(month)
    return IEM_ASOS_URL.format(station=hub.upper(), sts=sts, ets=ets)


def iem_afos_url(pil: str, month: str) -> str:
    """Return public-domain IEM AFOS text archive URL for ``pil`` and ``YYYY-MM``."""
    sts, ets = _month_span(month)
    return IEM_AFOS_URL.format(pil=pil.upper(), sts=sts, ets=ets)


def _fetch_bytes(
    url: str,
    *,
    opener: Callable[[urllib.request.Request, float], bytes] | None = None,
    attempts: int = 4,
    timeout: float = 120.0,
) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": FETCH_USER_AGENT})
    for attempt in range(attempts):
        try:
            if opener is not None:
                return opener(req, timeout)
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return bytes(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_HTTP_STATUS or attempt == attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == attempts - 1:
                raise
        time.sleep(min(30.0, 1.5 * (2**attempt)))
    raise BenchError(f"failed to fetch public-domain source {url!r}")


def _write_atomic(path: Path, data: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.part")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return hashlib.sha256(data).hexdigest()


def fetch_public_domain_inputs(
    dates: Sequence[str],
    cache_dir: Path | str,
    *,
    hubs: Mapping[str, str] | None = None,
    opener: Callable[[urllib.request.Request, float], bytes] | None = None,
) -> dict[str, Any]:
    """Fetch & SHA-256 pin public-domain BTS/FAA/IEM inputs for storm ``dates`` (VM-3).

    Accepts an injectable ``opener`` for deterministic offline unit testing.
    """
    root = Path(cache_dir)
    hub_map = dict(hubs or B6_V2_EVAL_DATES)
    months = sorted({str(d)[:7] for d in dates})
    pinned: dict[str, dict[str, Any]] = {}

    def _ensure(rel: str, url: str) -> None:
        dest = root / rel
        if dest.exists():
            digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        else:
            blob = _fetch_bytes(url, opener=opener)
            digest = _write_atomic(dest, blob)
        pinned[rel] = {"url": url, "sha256": digest, "bytes": dest.stat().st_size}

    for m in months:
        _ensure(f"bts/ontime_{m.replace('-', '_')}.zip", bts_ontime_url(m))
    _ensure("faa/ReleasableAircraft.zip", faa_registry_url())
    for d in sorted({str(x) for x in dates}):
        hub = hub_map.get(d, "JFK")
        _ensure(f"atcscc/{d}/list.html", faa_atcscc_list_url(d))
        m = d[:7]
        _ensure(f"iem/metar/{hub}_{m.replace('-', '_')}.csv", iem_metar_url(hub, m))

    manifest = {
        "dates": sorted({str(x) for x in dates}),
        "files": pinned,
        "sources": PUBLIC_DOMAIN_SOURCES,
    }
    _write_atomic(
        root / "public_domain_inputs.json",
        (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return manifest


__all__ = [
    "BTS_ONTIME_URL",
    "CORE_AIRPORTS",
    "DEFAULT_DMAX_MIN",
    "DEFAULT_TURN_MIN",
    "FAA_ATCSCC_LIST_URL",
    "FAA_REGISTRY_URL",
    "GAP",
    "IEM_AFOS_URL",
    "IEM_ASOS_URL",
    "SYNTHETIC_FIXTURE_SOURCES",
    "AirOpsMipSolution",
    "bts_ontime_url",
    "build_airops_mip_formulation",
    "build_offline_day_pack",
    "build_synthetic_storm_day",
    "faa_atcscc_list_url",
    "faa_registry_url",
    "ferry_cost_between",
    "fetch_public_domain_inputs",
    "great_circle_miles",
    "iem_afos_url",
    "iem_metar_url",
    "load_bts_faa_raw_dir",
    "solve_airops_mip",
    "solve_airops_reference",
]
