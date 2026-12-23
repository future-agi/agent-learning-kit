"""Seal-time CP-SAT berth planning solver and Barcelona CSV weekly pack minter.

CRITICAL: ``ortools`` is imported ONLY inside the solver function (never at module
top level) so the default serve runtime never depends on ``ortools`` (opt-in
``bench-or`` extra, seal-time only).

Ported variable-for-variable from FineEnvs ``07-simulation-environments/portsim-v1``
(``berth_core/solve.py:80-191``, ``berth_core/model.py``, ``berth_core/check.py``,
``berth_core/data.py``, ``berth_core/generate.py``, ``berth_core/dock.py``).

Barcelona open data attribution (CC-BY-SA-4.0):
    "Contains data from the Port de Barcelona open data portal"
"""

from __future__ import annotations

import csv
import hashlib
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .._errors import BenchError
from ..runners._sim.marine import (
    CONTAINER,
    MARINE_HORIZON_HOURS,
    PILOT_MIN_LENGTH_M,
    derive_hourly_occupancy,
    pilot_needed,
    tugs_needed,
)

MOVE_PENALTY = 5

BARCELONA_LICENSE_SPDX = "CC-BY-SA-4.0"
BARCELONA_ATTRIBUTION = "Contains data from the Port de Barcelona open data portal"
BARCELONA_CAVEAT = (
    "ETA/ETD are effectively berthing and unberthing times; the source has no crane "
    "counts, moves, or anchorage waiting times."
)

CRANE_POOL: Mapping[str, int] = {"36A": 13, "24B": 9}
CRANE_RATE = 28
BASE_MOVES_PER_HOUR: Mapping[str, int] = {"36A": 3, "24B": 2}
HELD_OUT_WEEKS: frozenset[int] = frozenset({5, 6, 7, 10, 15, 16, 17, 35, 36, 37})
GAP_K = 100


@dataclass(frozen=True)
class Quay:
    code: str
    terminal: str
    first_section: int
    last_section: int
    section_m: float = 42.0


QUAYS: Mapping[str, Quay] = {
    "36A": Quay("36A", "Terminal Catalunya (BEST)", 2, 30),
    "24B": Quay("24B", "APM Terminals Barcelona", 2, 22),
}


@dataclass(frozen=True)
class BarcelonaCall:
    call: str
    quay: str
    ship: str
    imo: str
    length_m: float
    beam_m: float | None
    draught_m: float | None
    first: int
    last: int
    eta: datetime
    etd: datetime
    from_port: str
    to_port: str
    ship_type: str = CONTAINER
    agent: str = ""


@dataclass
class Ship:
    id: int
    name: str
    imo: str
    length_m: float
    sections: int
    arrival: int
    handling: int
    planned_hour: int | None
    planned_section: int | None
    due: int
    from_port: str = ""
    to_port: str = ""
    beam_m: float | None = None
    draught_m: float | None = None
    workload: int | None = None
    min_cranes: int | None = None
    max_cranes: int | None = None
    std_cranes: int | None = None
    weight: int = 1
    berth_deadline: int | None = None
    deadline_penalty: int = 0

    @property
    def planned_departure(self) -> int:
        return self.due

    def handling_for(self, cranes: int | None) -> int:
        if self.workload is None or cranes is None:
            return self.handling
        return max(1, math.ceil(self.workload / cranes))


@dataclass
class Block:
    first: int
    last: int
    start: int
    end: int
    kind: str  # "alongside" | "closed"
    label: str = ""
    cranes: int = 0


@dataclass
class BerthTask:
    task_id: str
    split: str
    quay: str
    terminal: str
    first_section: int
    last_section: int
    section_m: float
    week: int
    week_start_utc: str
    ships: list[Ship]
    blocks: list[Block]
    notices: list[str] = field(default_factory=list)
    disruptions: list[dict[str, Any]] = field(default_factory=list)
    difficulty: str = "standard"
    reference: dict[str, Any] = field(default_factory=dict)
    rules: dict[str, Any] = field(default_factory=dict)

    @property
    def n_sections(self) -> int:
        return self.last_section - self.first_section + 1

    def ship(self, sid: int) -> Ship:
        return self.ships[sid]

    @property
    def cranes(self) -> bool:
        return bool(self.rules.get("crane_pool"))

    def crane_pool_at(self, hour: int) -> int:
        pool = int(self.rules["crane_pool"])
        for o in self.rules.get("crane_outages", []):
            if int(o["start"]) <= hour < int(o["end"]):
                pool -= int(o["cranes"])
        return pool

    def no_move_windows(self, ship: Ship) -> list[tuple[int, int]]:
        ws = sorted(
            (int(w["start"]), int(w["end"]))
            for w in self.rules.get("no_moves", [])
            if ship.length_m >= float(w.get("min_length", 0))
        )
        out: list[list[int]] = []
        for a, b in ws:
            if out and a <= out[-1][1]:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        return [(a, b) for a, b in out]

    def departure(self, ship: Ship, finish: int) -> int:
        for a, b in self.no_move_windows(ship):
            if a <= finish < b:
                return b
        return finish

    def planned(self) -> dict[int, tuple[int, ...]]:
        return {
            s.id: (s.planned_hour, s.planned_section)
            + ((s.std_cranes,) if self.cranes else ())
            for s in self.ships
            if s.planned_section is not None and s.planned_hour is not None
        }

    def to_dict(self, *, public: bool = False) -> dict[str, Any]:
        d = asdict(self)
        if public:
            d.pop("reference", None)
        return d

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> BerthTask:
        d = dict(raw)
        d["ships"] = [Ship(**s) for s in d["ships"]]
        d["blocks"] = [Block(**b) for b in d["blocks"]]
        d.setdefault("notices", [])
        d.setdefault("disruptions", [])
        d.setdefault("difficulty", "standard")
        d.setdefault("reference", {})
        d.setdefault("rules", {})
        return cls(**d)


Task = BerthTask
Plan = dict[int, tuple[int, ...]]


@dataclass
class ShipResult:
    ship: int
    berth_hour: int | None
    section: int | None
    departure: int | None
    delay_h: int
    moved: bool
    cost: int
    problems: list[str] = field(default_factory=list)
    cranes: int | None = None


@dataclass
class PlanResult:
    feasible: bool
    ships: list[ShipResult]
    cost: int | None
    delay_cost: int | None
    moves: int | None

    @property
    def clean_fraction(self) -> float:
        return sum(1 for s in self.ships if not s.problems) / max(1, len(self.ships))

    @property
    def violations(self) -> list[dict[str, Any]]:
        return [{"ship": s.ship, "problem": p} for s in self.ships for p in s.problems]


def plan_to_list(plan: Plan) -> list[dict[str, int]]:
    out: list[dict[str, int]] = []
    for sid, entry in sorted(plan.items()):
        row = {"ship": int(sid), "berth_hour": int(entry[0]), "section": int(entry[1])}
        if len(entry) > 2 and entry[2] is not None:
            row["cranes"] = int(entry[2])
        out.append(row)
    return out


def plan_from_list(rows: Sequence[Mapping[str, Any]]) -> Plan:
    out: Plan = {}
    for r in rows:
        base: tuple[int, ...] = (int(r["berth_hour"]), int(r["section"]))
        if r.get("cranes") is not None:
            base = base + (int(r["cranes"]),)
        out[int(r["ship"])] = base
    return out


def ship_delay_cost(
    s: Ship,
    berth_hour: int,
    delay_h: int,
    *,
    departure: int | None = None,
    deadline_on_departure: bool = False,
) -> int:
    cost = s.sections * delay_h * s.weight
    if s.berth_deadline is not None:
        ref_hour = (
            int(departure)
            if (deadline_on_departure and departure is not None)
            else int(berth_hour)
        )
        if ref_hour > s.berth_deadline:
            cost += s.deadline_penalty * (ref_hour - s.berth_deadline)
    return cost


def _span(a0: int, a1: int) -> str:
    return f"{a0}" if a0 == a1 else f"{a0}-{a1}"


def _hours(hs: list[int]) -> str:
    out: list[str] = []
    run: list[int] = []
    for h in sorted(set(hs)):
        if run and h == run[-1] + 1:
            run.append(h)
        else:
            if run:
                out.append(_span(run[0], run[-1]))
            run = [h]
    if run:
        out.append(_span(run[0], run[-1]))
    return ", ".join(out[:4]) + (" …" if len(out) > 4 else "")


def evaluate_berth_plan(task: BerthTask, plan: Plan) -> PlanResult:
    """Pure-Python feasibility and cost evaluator matching upstream ``berth_core.check.evaluate``."""
    lo, hi = task.first_section, task.last_section
    out: list[ShipResult] = []
    rects: dict[int, tuple[int, int, int, int, int]] = {}
    for s in task.ships:
        if s.id not in plan:
            out.append(ShipResult(s.id, None, None, None, 0, False, 0, ["missing from the plan"]))
            continue
        entry = plan[s.id]
        h, sec = int(entry[0]), int(entry[1])
        c: int | None = (
            int(entry[2])
            if task.cranes and len(entry) > 2 and entry[2] is not None
            else (s.std_cranes if task.cranes else None)
        )
        bad_cranes = bool(
            task.cranes
            and (
                c is None
                or s.min_cranes is None
                or s.max_cranes is None
                or not (s.min_cranes <= c <= s.max_cranes)
            )
        )
        work = s.handling_for(s.std_cranes if bad_cranes else c)
        dep = task.departure(s, h + work) if task.cranes else h + work
        stay = dep - h
        r = ShipResult(
            s.id,
            h,
            sec,
            dep,
            max(0, dep - s.due),
            s.planned_section is not None and sec != s.planned_section,
            0,
            cranes=c,
        )
        if task.cranes:
            for a, b in task.no_move_windows(s):
                if a <= h < b:
                    r.problems.append(f"berths at hour {h}, inside the no-movement window {a}-{b}")
        if bad_cranes:
            r.problems.append(f"gets {c} cranes but can be worked by {s.min_cranes}-{s.max_cranes}")
        if h < s.arrival:
            r.problems.append(f"berths at hour {h} but cannot arrive before hour {s.arrival}")
        last = sec + s.sections - 1
        if sec < lo or last > hi:
            r.problems.append(f"needs sections {_span(sec, last)} but the quay has sections {lo}-{hi}")
        for b in task.blocks:
            if sec <= b.last and b.first <= last and h < b.end and b.start < h + stay:
                what = f"{b.label} (alongside)" if b.kind == "alongside" else "closed sections"
                r.problems.append(
                    f"overlaps {what} {_span(b.first, b.last)} during hours {b.start}-{b.end}"
                )
        rects[s.id] = (h, h + stay, sec, last, h + work)
        out.append(r)

    ids = sorted(rects)
    for i, a in enumerate(ids):
        t0, t1, m0, m1 = rects[a][:4]
        for b in ids[i + 1 :]:
            u0, u1, n0, n1 = rects[b][:4]
            if t0 < u1 and u0 < t1 and m0 <= n1 and n0 <= m1:
                hrs = f"{max(t0, u0)}-{min(t1, u1)}"
                secs = _span(max(m0, n0), min(m1, n1))
                out[a].problems.append(
                    f"overlaps ship {b} ({task.ships[b].name}) in sections {secs} during hours {hrs}"
                )
                out[b].problems.append(
                    f"overlaps ship {a} ({task.ships[a].name}) in sections {secs} during hours {hrs}"
                )

    if task.cranes:
        use: dict[int, int] = {}
        moves: dict[int, list[int]] = {}
        fixed_moves: dict[int, int] = {}
        for b in task.blocks:
            if b.kind == "alongside":
                for t in range(b.start, b.end):
                    use[t] = use.get(t, 0) + b.cranes
                fixed_moves[b.end] = fixed_moves.get(b.end, 0) + 1
        for sid, (t0, t1, _, _, tw) in rects.items():
            c_val = out[sid].cranes or 0
            for t in range(t0, tw):
                use[t] = use.get(t, 0) + c_val
            moves.setdefault(t0, []).append(sid)
            moves.setdefault(t1, []).append(sid)
        over = {t for t, u in use.items() if u > task.crane_pool_at(t)}
        if over:
            for sid, (t0, _t1, _, _, tw) in rects.items():
                hs = [t for t in range(t0, tw) if t in over]
                if hs:
                    worst = max(hs, key=lambda t: use[t] - task.crane_pool_at(t))
                    out[sid].problems.append(
                        f"cranes over the pool at hours {_hours(hs)} "
                        f"(e.g. hour {worst}: {use[worst]} in use, {task.crane_pool_at(worst)} available)"
                    )
        cap = task.rules.get("max_moves_per_hour")
        if cap:
            for t, sids in sorted(moves.items()):
                n = len(sids) + fixed_moves.get(t, 0)
                if n > int(cap):
                    for sid in sids:
                        kind = "berths" if rects[sid][0] == t else "leaves"
                        out[sid].problems.append(
                            f"{kind} at hour {t}, when {n} ships move (limit {cap} per hour)"
                        )

    feasible = not any(r.problems for r in out)
    dl_on_dep = bool(task.rules.get("deadline_on_departure"))
    for r in out:
        if r.berth_hour is not None:
            r.cost = ship_delay_cost(
                task.ships[r.ship],
                r.berth_hour,
                r.delay_h,
                departure=r.departure,
                deadline_on_departure=dl_on_dep,
            ) + (MOVE_PENALTY if r.moved else 0)
    if not feasible:
        return PlanResult(False, out, None, None, None)
    delay = sum(
        ship_delay_cost(
            task.ships[r.ship],
            r.berth_hour,
            r.delay_h,
            departure=r.departure,
            deadline_on_departure=dl_on_dep,
        )
        for r in out
        if r.berth_hour is not None
    )
    n_moves = sum(1 for r in out if r.moved)
    return PlanResult(True, out, delay + MOVE_PENALTY * n_moves, delay, n_moves)


def unavoidable_cost(task: BerthTask) -> int:
    total = 0
    dl_on_dep = bool(task.rules.get("deadline_on_departure"))
    for s in task.ships:
        h = s.arrival
        if task.cranes:
            for a, b in task.no_move_windows(s):
                if a <= h < b:
                    h = b
            dep = task.departure(s, h + s.handling_for(s.max_cranes))
        else:
            dep = h + s.handling
        total += ship_delay_cost(
            s,
            h,
            max(0, dep - s.due),
            departure=dep,
            deadline_on_departure=dl_on_dep,
        )
    return total


class Ledger:
    """Occupied rectangles, cranes in use per hour, and movements per hour for greedy placement."""

    def __init__(self, task: BerthTask) -> None:
        self.task = task
        self.rects: list[tuple[int, int, int, int]] = [
            (b.start, b.end, b.first, b.last) for b in task.blocks
        ]
        self.use: dict[int, int] = {}
        self.moves: dict[int, int] = {}
        for b in task.blocks:
            if b.kind == "alongside":
                for t in range(b.start, b.end):
                    self.use[t] = self.use.get(t, 0) + b.cranes
                self.moves[b.end] = self.moves.get(b.end, 0) + 1

    def _times(self, s: Ship, h: int, cranes: int | None) -> tuple[int, int]:
        work = s.handling_for(cranes)
        dep = self.task.departure(s, h + work) if self.task.cranes else h + work
        return h + work, dep

    def fits(self, s: Ship, h: int, sec: int, cranes: int | None) -> bool:
        finish, dep = self._times(s, h, cranes)
        last = sec + s.sections - 1
        if any(h < r[1] and r[0] < dep and sec <= r[3] and r[2] <= last for r in self.rects):
            return False
        if self.task.cranes:
            c = int(cranes or 0)
            if any(a <= h < b for a, b in self.task.no_move_windows(s)):
                return False
            if any(self.use.get(t, 0) + c > self.task.crane_pool_at(t) for t in range(h, finish)):
                return False
            cap = self.task.rules.get("max_moves_per_hour")
            if cap and (
                self.moves.get(h, 0) + 1 > int(cap) or self.moves.get(dep, 0) + 1 > int(cap)
            ):
                return False
        return True

    def add(self, s: Ship, h: int, sec: int, cranes: int | None) -> None:
        finish, dep = self._times(s, h, cranes)
        self.rects.append((h, dep, sec, sec + s.sections - 1))
        if self.task.cranes:
            c = int(cranes or 0)
            for t in range(h, finish):
                self.use[t] = self.use.get(t, 0) + c
            self.moves[h] = self.moves.get(h, 0) + 1
            self.moves[dep] = self.moves.get(dep, 0) + 1


def naive_replan(task: BerthTask) -> Plan:
    """Keep each ship's published slot if it still works; otherwise earliest legal hour & nearest section."""
    led = Ledger(task)
    plan: Plan = {}
    order = sorted(
        task.ships,
        key=lambda s: (s.planned_hour if s.planned_hour is not None else s.arrival, s.id),
    )
    for s in order:
        if task.cranes:
            std_c = s.std_cranes if s.std_cranes is not None else (s.min_cranes or 1)
            min_c = s.min_cranes if s.min_cranes is not None else 1
            crane_choices: list[int | None] = [std_c] + [
                c for c in range(std_c - 1, min_c - 1, -1) if c != std_c
            ]
        else:
            crane_choices = [None]
        anchor = s.planned_section if s.planned_section is not None else task.first_section
        h = max(s.arrival, s.planned_hour if s.planned_hour is not None else s.arrival)
        positions = sorted(
            range(task.first_section, task.last_section - s.sections + 2),
            key=lambda k: (abs(k - anchor), k),
        )
        chosen_sec: int | None = None
        chosen_cranes: int | None = crane_choices[0]
        while True:
            for cand_c in crane_choices:
                sec = next((k for k in positions if led.fits(s, h, k, cand_c)), None)
                if sec is not None:
                    chosen_sec = sec
                    chosen_cranes = cand_c
                    break
            if chosen_sec is not None:
                break
            h += 1
        led.add(s, h, chosen_sec, chosen_cranes)
        plan[s.id] = (h, chosen_sec) + (
            (int(chosen_cranes),) if task.cranes and chosen_cranes is not None else ()
        )
    return plan


def optimal_plan(
    task: BerthTask,
    *,
    time_limit: float = 60.0,
    workers: int = 8,
    hint: Plan | None = None,
) -> tuple[Plan | None, int | None, int | None, str]:
    """Minimum-cost plan by CP-SAT, ported variable-for-variable from upstream ``solve.py:80-191``.

    Imports ``ortools`` strictly inside this function (opt-in ``bench-or`` extra only).
    Returns ``(plan, cost, bound, status_name)``.
    """
    try:
        from ortools.sat.python import cp_model
    except ImportError as exc:
        raise BenchError(
            "berth_solver requires optional 'bench-or' dependency (ortools==9.15.6755); "
            "ortools is seal-time only and never imported at serve time"
        ) from exc

    if not task.ships:
        return {}, 0, 0, "OPTIMAL"

    horizon = (
        max(s.arrival for s in task.ships)
        + sum(s.handling_for(s.min_cranes if task.cranes else None) for s in task.ships)
        + max([b.end for b in task.blocks] + [0])
        + max([int(o["end"]) for o in task.rules.get("crane_outages", [])] + [0])
        + max([int(w["end"]) for w in task.rules.get("no_moves", [])] + [0])
    )
    md = cp_model.CpModel()
    xs: list[Any] = []
    ys: list[Any] = []
    terms: list[Any] = []
    T: dict[int, Any] = {}
    M: dict[int, Any] = {}
    C: dict[int, dict[int, Any]] = {}
    crane_iv: list[Any] = []
    crane_dem: list[int] = []
    move_iv: list[Any] = []

    for s in task.ships:
        t = md.NewIntVar(s.arrival, horizon, f"t{s.id}")
        m = md.NewIntVar(task.first_section, task.last_section - s.sections + 1, f"m{s.id}")
        end = md.NewIntVar(s.arrival, horizon * 2, f"e{s.id}")
        pres: dict[int, Any] = {}
        if not task.cranes:
            stay = s.handling
            xs.append(md.NewIntervalVar(t, stay, t + stay, f"x{s.id}"))
            ys.append(md.NewIntervalVar(m, s.sections, m + s.sections, f"y{s.id}"))
            md.Add(end == t + stay)
        else:
            finish = md.NewIntVar(s.arrival, horizon * 2, f"f{s.id}")
            assert s.min_cranes is not None and s.max_cranes is not None
            for k in range(s.min_cranes, s.max_cranes + 1):
                p = md.NewBoolVar(f"p{s.id}_{k}")
                pres[k] = p
                work = s.handling_for(k)
                md.Add(finish == t + work).OnlyEnforceIf(p)
                crane_iv.append(md.NewOptionalIntervalVar(t, work, t + work, p, f"c{s.id}_{k}"))
                crane_dem.append(k)
            md.AddExactlyOne(pres.values())
            # Departure: finish hour, or end of a no-movement window finish lands in (wait alongside)
            inside: list[Any] = []
            for a, b in task.no_move_windows(s):
                lt, ge = md.NewBoolVar(""), md.NewBoolVar("")
                md.Add(t <= a - 1).OnlyEnforceIf(lt)
                md.Add(t >= b).OnlyEnforceIf(ge)
                md.AddBoolOr([lt, ge])
                w = md.NewBoolVar(f"w{s.id}_{a}")
                md.Add(finish >= a).OnlyEnforceIf(w)
                md.Add(finish <= b - 1).OnlyEnforceIf(w)
                below, above = md.NewBoolVar(""), md.NewBoolVar("")
                md.Add(finish <= a - 1).OnlyEnforceIf(below)
                md.Add(finish >= b).OnlyEnforceIf(above)
                md.AddBoolOr([w, below, above])
                md.Add(end == b).OnlyEnforceIf(w)
                inside.append(w)
            if inside:
                none = md.NewBoolVar(f"n{s.id}")
                md.AddBoolAnd([x.Not() for x in inside]).OnlyEnforceIf(none)
                md.AddBoolOr(inside + [none])
                md.Add(end == finish).OnlyEnforceIf(none)
            else:
                md.Add(end == finish)
            size = md.NewIntVar(1, horizon * 2, f"sz{s.id}")
            md.Add(size == end - t)
            xs.append(md.NewIntervalVar(t, size, end, f"x{s.id}"))
            ys.append(md.NewIntervalVar(m, s.sections, m + s.sections, f"y{s.id}"))
            move_iv.append(md.NewFixedSizeIntervalVar(t, 1, f"mb{s.id}"))
            move_iv.append(md.NewFixedSizeIntervalVar(end, 1, f"md{s.id}"))
        late = md.NewIntVar(0, horizon * 2, f"late{s.id}")
        md.Add(late >= end - s.due)
        terms.append(s.sections * s.weight * late)
        if s.berth_deadline is not None and s.deadline_penalty:
            over = md.NewIntVar(0, horizon * 2, f"over{s.id}")
            if task.rules.get("deadline_on_departure"):
                md.Add(over >= end - s.berth_deadline)
            else:
                md.Add(over >= t - s.berth_deadline)
            terms.append(s.deadline_penalty * over)
        if s.planned_section is not None:
            moved = md.NewBoolVar(f"moved{s.id}")
            md.Add(m == s.planned_section).OnlyEnforceIf(moved.Not())
            terms.append(MOVE_PENALTY * moved)
        T[s.id], M[s.id], C[s.id] = t, m, pres

    for k, b in enumerate(task.blocks):
        bx = md.NewFixedSizeIntervalVar(b.start, b.end - b.start, f"bx{k}")
        xs.append(bx)
        ys.append(md.NewFixedSizeIntervalVar(b.first, b.last - b.first + 1, f"by{k}"))
        if task.cranes and b.kind == "alongside":
            if b.cranes:
                crane_iv.append(bx)
                crane_dem.append(b.cranes)
            move_iv.append(md.NewFixedSizeIntervalVar(b.end, 1, f"bm{k}"))

    md.AddNoOverlap2D(xs, ys)
    if task.cranes:
        for k, o in enumerate(task.rules.get("crane_outages", [])):
            crane_iv.append(
                md.NewFixedSizeIntervalVar(int(o["start"]), int(o["end"]) - int(o["start"]), f"out{k}")
            )
            crane_dem.append(int(o["cranes"]))
        md.AddCumulative(crane_iv, crane_dem, int(task.rules["crane_pool"]))
        cap = task.rules.get("max_moves_per_hour")
        if cap:
            md.AddCumulative(move_iv, [1] * len(move_iv), int(cap))

    md.Minimize(sum(terms))
    if hint:
        for sid, entry in hint.items():
            if sid not in T:
                continue
            md.AddHint(T[sid], int(entry[0]))
            md.AddHint(M[sid], int(entry[1]))
            if task.cranes and len(entry) > 2:
                for k, p in C[sid].items():
                    md.AddHint(p, int(k == entry[2]))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(time_limit)
    solver.parameters.num_workers = int(workers)
    status = solver.Solve(md)
    name = solver.StatusName(status)
    if name not in ("OPTIMAL", "FEASIBLE"):
        return None, None, None, name

    plan: Plan = {}
    for s in task.ships:
        entry_t: tuple[int, ...] = (int(solver.Value(T[s.id])), int(solver.Value(M[s.id])))
        if task.cranes:
            chosen_k = next(k for k, p in C[s.id].items() if solver.Value(p))
            entry_t = entry_t + (int(chosen_k),)
        plan[s.id] = entry_t
    return (
        plan,
        int(round(solver.ObjectiveValue())),
        int(round(solver.BestObjectiveBound())),
        name,
    )


def solve_reference(
    task: BerthTask,
    *,
    time_limit: float = 60.0,
    workers: int = 8,
    require_optimal: bool = True,
    max_gap: float = 0.01,
) -> dict[str, Any]:
    """Compute naive warm-start and CP-SAT reference record for sealing.

    - Hosted packs use ``require_optimal=True`` (accept ``OPTIMAL`` only).
    - Frontier/dock packs use ``require_optimal=False`` and accept ``(cost - bound) <= max_gap * max(cost, 1)``.
    """
    try:
        import ortools
    except ImportError as exc:
        raise BenchError(
            "solve_reference requires optional 'bench-or' dependency (ortools==9.15.6755)"
        ) from exc

    naive = naive_replan(task)
    naive_res = evaluate_berth_plan(task, naive)
    if not naive_res.feasible or naive_res.cost is None:
        raise BenchError(f"naive_replan produced infeasible baseline for {task.task_id}")
    naive_cost = int(naive_res.cost)

    plan, cost, bound, status = optimal_plan(
        task, time_limit=time_limit, workers=workers, hint=naive
    )
    if plan is None or cost is None or bound is None:
        raise BenchError(f"CP-SAT solver failed for {task.task_id}: status={status}")
    if require_optimal and status != "OPTIMAL":
        raise BenchError(
            f"hosted pack requires OPTIMAL proof for {task.task_id}, got status={status} "
            f"(cost={cost}, bound={bound})"
        )
    if not require_optimal and (cost - bound) > max_gap * max(cost, 1):
        raise BenchError(
            f"CP-SAT gap exceeds max_gap={max_gap} for {task.task_id}: "
            f"status={status}, cost={cost}, bound={bound}"
        )

    opt_res = evaluate_berth_plan(task, plan)
    if not opt_res.feasible or opt_res.cost != cost:
        raise BenchError(
            f"CP-SAT solution verification mismatch for {task.task_id}: "
            f"solver_cost={cost}, eval_cost={opt_res.cost}, feasible={opt_res.feasible}"
        )

    return {
        "naive_cost": naive_cost,
        "naive_plan": plan_to_list(naive),
        "optimal_cost": cost,
        "optimal_plan": plan_to_list(plan),
        "lower_bound": bound,
        "proven_optimal": status == "OPTIMAL",
        "solver": "ortools-cpsat",
        "ortools_version": str(getattr(ortools, "__version__", "unknown")),
    }


# ---------------------------------------------------------------------------
# Barcelona open data CSV loader & weekly pack + 264h occupancy minter
# ---------------------------------------------------------------------------


def _parse_optional_float(val: str | None) -> float | None:
    if val is None or not str(val).strip():
        return None
    try:
        return float(str(val).strip().replace(",", "."))
    except ValueError:
        return None


def _parse_utc(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    if "T" in text:
        dt = datetime.fromisoformat(text)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def week_start(week: int, year: int = 2024) -> datetime:
    return datetime.combine(
        date.fromisocalendar(year, week, 1), datetime.min.time(), tzinfo=timezone.utc
    )


def hour_offset(t0: datetime, ts: datetime) -> int:
    return int(round((ts - t0).total_seconds() / 3600.0))


def crane_class(length_m: float) -> tuple[int, int, int]:
    """Return ``(min_cranes, max_cranes, std_cranes)`` matching upstream ``generate.crane_class``."""
    std = 1 if length_m < 180 else 2 if length_m < 260 else 3 if length_m < 330 else 4
    hi = max(std, min(7, int(length_m // 50)))
    lo = 1 if length_m < 330 else 2
    return lo, hi, std


def load_barcelona_csv(csv_path: str | Path) -> tuple[list[BarcelonaCall], dict[str, Any]]:
    """Load Port de Barcelona container calls CSV (CC-BY-SA-4.0) with attribution metadata."""
    path = Path(csv_path)
    raw_bytes = path.read_bytes()
    file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    calls: list[BarcelonaCall] = []
    with path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            sec_raw = str(row["sections"]).strip()
            a_str, b_str = sec_raw.split("-", 1)
            calls.append(
                BarcelonaCall(
                    call=str(row["call"]).strip(),
                    quay=str(row["quay"]).strip(),
                    ship=str(row["ship"]).strip(),
                    imo=str(row.get("imo") or "").strip(),
                    length_m=float(str(row["length_m"]).strip().replace(",", ".")),
                    beam_m=_parse_optional_float(row.get("beam_m")),
                    draught_m=_parse_optional_float(row.get("draught_m")),
                    first=int(a_str),
                    last=int(b_str),
                    eta=_parse_utc(row["eta_utc"]),
                    etd=_parse_utc(row["etd_utc"]),
                    from_port=str(row.get("from_port") or "").strip(),
                    to_port=str(row.get("to_port") or "").strip(),
                    ship_type=str(row.get("ship_type") or CONTAINER).strip() or CONTAINER,
                    agent=str(row.get("agent") or "").strip(),
                )
            )
    meta = {
        "source_path": path.name,
        "source_sha256": file_sha256,
        "row_count": len(calls),
        "license_spdx": BARCELONA_LICENSE_SPDX,
        "attribution": BARCELONA_ATTRIBUTION,
        "caveat": BARCELONA_CAVEAT,
    }
    return calls, meta


def mint_weekly_pack(
    calls: Sequence[BarcelonaCall],
    quay: str,
    week: int,
    *,
    year: int = 2024,
    split: str | None = None,
    with_cranes: bool = True,
    source_sha256: str = "",
    solve: bool = False,
    time_limit: float = 60.0,
    workers: int = 8,
    require_optimal: bool = True,
    max_gap: float = 0.01,
) -> tuple[BerthTask, dict[str, Any]]:
    """Mint a clean one-week ``BerthTask`` and derived 264h other-traffic occupancy vector.

    When ``solve=True``, also invokes :func:`solve_reference` (requiring optional
    ``bench-or`` / ``ortools``) and populates ``task.reference`` (verifier-only; stripped
    by ``task.to_dict(public=True)``) plus solver provenance in ``pack_meta``.
    """
    if quay not in QUAYS:
        raise BenchError(f"unknown Barcelona quay {quay!r}; expected one of {sorted(QUAYS)}")
    q = QUAYS[quay]
    t0 = week_start(week, year)
    t1 = t0 + timedelta(days=7)
    rows = sorted(
        (c for c in calls if c.quay == quay and c.eta < t1 and c.etd > t0),
        key=lambda c: (c.eta, c.call),
    )

    ships: list[Ship] = []
    blocks: list[Block] = []
    for c in rows:
        first, last = max(q.first_section, c.first), min(q.last_section, c.last)
        a, e = hour_offset(t0, c.eta), hour_offset(t0, c.etd)
        if e <= 0:
            continue
        if a < 0:
            blocks.append(Block(first, last, 0, e, "alongside", c.ship, cranes=2 if with_cranes else 0))
            continue
        ships.append(
            Ship(
                id=len(ships),
                name=c.ship,
                imo=c.imo,
                length_m=c.length_m,
                sections=last - first + 1,
                arrival=a,
                handling=max(1, e - a),
                planned_hour=a,
                planned_section=first,
                due=max(a + 1, e),
                from_port=c.from_port,
                to_port=c.to_port,
                beam_m=c.beam_m,
                draught_m=c.draught_m,
            )
        )

    # Trim minor 1h record overlaps so published schedule is self-consistent
    trims = 0
    rects: list[tuple[str, int, int, int, int, int]] = [
        ("b", i, b.start, b.end, b.first, b.last) for i, b in enumerate(blocks)
    ] + [
        (
            "s",
            s.id,
            int(s.planned_hour or 0),
            int(s.planned_hour or 0) + s.handling,
            int(s.planned_section or q.first_section),
            int(s.planned_section or q.first_section) + s.sections - 1,
        )
        for s in ships
    ]
    for _ in range(3):
        changed = False
        for i in range(len(rects)):
            for j in range(len(rects)):
                ki, ii, a0, a1, m0, m1 = rects[i]
                kj, jj, b0, b1, n0, n1 = rects[j]
                if i == j or not (a0 <= b0 < a1 and m0 <= n1 and n0 <= m1):
                    continue
                if (a0, i) >= (b0, j):
                    continue
                if b0 > a0:
                    if ki == "s":
                        ships[ii].handling = max(1, b0 - a0)
                        ships[ii].due = min(ships[ii].due, b0)
                    else:
                        blocks[ii].end = b0
                    rects[i] = (ki, ii, a0, b0, m0, m1)
                elif kj == "s":
                    s = ships[jj]
                    s.planned_hour = s.arrival = a1
                    s.due = max(s.due, a1 + s.handling)
                    rects[j] = (kj, jj, a1, a1 + s.handling, n0, n1)
                trims += 1
                changed = True
        if not changed:
            break

    rules: dict[str, Any] = {"reward": 3, "gap_k": GAP_K}
    if with_cranes:
        for s in ships:
            lo_c, hi_c, std_c = crane_class(s.length_m)
            s.min_cranes, s.max_cranes, s.std_cranes = lo_c, hi_c, std_c
            s.workload = s.handling * std_c
        use_peak: dict[int, int] = {}
        move_peak: dict[int, int] = {}
        for b in blocks:
            if b.kind == "alongside":
                for t in range(b.start, b.end):
                    use_peak[t] = use_peak.get(t, 0) + b.cranes
                move_peak[b.end] = move_peak.get(b.end, 0) + 1
        for s in ships:
            if s.planned_hour is None or s.std_cranes is None:
                continue
            for t in range(s.planned_hour, s.planned_hour + s.handling):
                use_peak[t] = use_peak.get(t, 0) + s.std_cranes
            move_peak[s.planned_hour] = move_peak.get(s.planned_hour, 0) + 1
            move_peak[s.planned_hour + s.handling] = move_peak.get(s.planned_hour + s.handling, 0) + 1
        rules.update(
            {
                "crane_pool": max(CRANE_POOL[quay], max(use_peak.values(), default=0)),
                "crane_rate": CRANE_RATE,
                "max_moves_per_hour": max(BASE_MOVES_PER_HOUR[quay], max(move_peak.values(), default=0)),
                "crane_outages": [],
                "no_moves": [],
            }
        )

    occupancy = derive_other_traffic_occupancy(
        calls, exclude_quay=quay, week=week, year=year, hours=MARINE_HORIZON_HOURS
    )
    resolved_split = split or ("eval" if week in HELD_OUT_WEEKS else "train")
    task = BerthTask(
        task_id=f"bcn-{quay}-w{week:02d}",
        split=resolved_split,
        quay=quay,
        terminal=q.terminal,
        first_section=q.first_section,
        last_section=q.last_section,
        section_m=q.section_m,
        week=week,
        week_start_utc=t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ships=ships,
        blocks=blocks,
        rules=rules,
    )
    pack_meta: dict[str, Any] = {
        "task_id": task.task_id,
        "license_spdx": BARCELONA_LICENSE_SPDX,
        "attribution": BARCELONA_ATTRIBUTION,
        "caveat": BARCELONA_CAVEAT,
        "source_sha256": source_sha256,
        "record_trims": trims,
        "other_traffic_occupancy": occupancy,
        "reference_solved": False,
        "proven_optimal": False,
        "solver": None,
    }
    if solve and task.ships:
        ref = solve_reference(
            task,
            time_limit=time_limit,
            workers=workers,
            require_optimal=require_optimal,
            max_gap=max_gap,
        )
        task.reference = ref
        pack_meta.update(
            {
                "reference_solved": True,
                "proven_optimal": bool(ref.get("proven_optimal", False)),
                "solver": str(ref.get("solver") or "ortools-cpsat"),
                "ortools_version": str(ref.get("ortools_version") or "unknown"),
            }
        )
    return task, pack_meta


def derive_other_traffic_occupancy(
    calls: Iterable[BarcelonaCall],
    *,
    exclude_quay: str,
    week: int,
    year: int = 2024,
    hours: int = MARINE_HORIZON_HOURS,
) -> dict[str, list[int]]:
    """Derive 264-hour other-traffic pilot/tug occupancy vectors (no raw rows retained).

    Counts every call of length >= 45 m not stopping at ``exclude_quay``: one movement on
    berthing and one on departure within ``[0, hours)``, plus departures of alongside ships.
    """
    t0 = week_start(week, year)
    movements: list[tuple[int, str, float]] = []
    for c in calls:
        if c.quay == exclude_quay or c.length_m < PILOT_MIN_LENGTH_M:
            continue
        a = hour_offset(t0, c.eta)
        e = hour_offset(t0, c.etd)
        if 0 <= a < hours:
            movements.append((a, c.ship_type, c.length_m))
        if 0 <= e < hours:
            movements.append((e, c.ship_type, c.length_m))
    return derive_hourly_occupancy(movements, hours=hours)


__all__ = [
    "BARCELONA_ATTRIBUTION",
    "BARCELONA_CAVEAT",
    "BARCELONA_LICENSE_SPDX",
    "BASE_MOVES_PER_HOUR",
    "CRANE_POOL",
    "CRANE_RATE",
    "GAP_K",
    "HELD_OUT_WEEKS",
    "MOVE_PENALTY",
    "QUAYS",
    "BarcelonaCall",
    "BerthTask",
    "Block",
    "Ledger",
    "Plan",
    "PlanResult",
    "Quay",
    "Ship",
    "ShipResult",
    "Task",
    "crane_class",
    "derive_other_traffic_occupancy",
    "evaluate_berth_plan",
    "hour_offset",
    "load_barcelona_csv",
    "mint_weekly_pack",
    "naive_replan",
    "optimal_plan",
    "pilot_needed",
    "plan_from_list",
    "plan_to_list",
    "ship_delay_cost",
    "solve_reference",
    "tugs_needed",
    "unavoidable_cost",
    "week_start",
]
