"""Pure-stdlib PortSim discrete-event berth planning simulation (v1-v5).

Zero external dependencies (never imports OR-Tools at serve time — X-8).
"""

from __future__ import annotations

import copy
import itertools
import math
from collections.abc import Collection, Mapping
from typing import Any

from ..._errors import BenchError
from .clock import (
    BULLETIN_HOURS,
    FREEZE_HOURS,
    PORTSIM_LEADS,
    Watch,
    audit_watch_log,
    export_schedule_state,
    schedule,
    virtual_time,
)

PLANNING_CALLS = 3
TURNS_PER_WATCH = 5
MAX_TURNS = 47
WIND_MAX_TURNS = 52
LINES_TURNS_PER_WATCH = 7
LINES_MAX_TURNS = 72
MOVE_PENALTY = 5

INFEASIBLE_CAP = 0.2
GAP_TAU = 0.5
DEFAULT_GAP_K = 100.0

SUPPORTED_REWARD_VERSIONS: frozenset[int] = frozenset({1, 2, 3})

# Problem -> rule mapping for excuse() / charge() machinery
RULES: Mapping[str, str] = {
    "missing": "missing",
    "no_move": "no_move",
    "cranes": "cranes",
    "arrival": "arrival",
    "quay": "quay",
    "closed": "closed",
    "alongside": "alongside",
    "crane_pool": "crane_pool",
    "moves": "moves",
    "pilots": "pilots",
    "tugs": "tugs",
    "queue": "queue",
}


def uniform_turn_budget(rules: Mapping[str, Any] | None = None) -> int:
    """Return uniform turn cap for PortSim variants so turns-left never leaks bulletin count."""
    r = rules or {}
    variant = str(r.get("variant") or "standard").strip().lower()
    if variant == "lines":
        return LINES_MAX_TURNS
    if variant == "wind":
        return WIND_MAX_TURNS
    return MAX_TURNS


def validate_reward_version(rules: Mapping[str, Any] | None) -> int:
    """Read and validate ``rules['reward']`` (must be in {1, 2, 3}; fail-closed otherwise)."""
    if not isinstance(rules, Mapping) or "reward" not in rules:
        return 3
    raw = rules["reward"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw not in SUPPORTED_REWARD_VERSIONS:
        raise BenchError(
            f"sim_reward_version_unsupported: unsupported rules['reward']={raw!r}; "
            f"expected one of {sorted(SUPPORTED_REWARD_VERSIONS)}"
        )
    return int(raw)


def score_v1(cost: float, feasible: bool, optimum: float, naive: float) -> float:
    if not feasible:
        return 0.0
    if naive <= optimum:
        return 1.0 if cost <= optimum + 1e-9 else 0.0
    ratio = max(0.0, min(1.0, (naive - cost) / (naive - optimum)))
    return round(ratio, 6)


def score_v2(
    cost: float,
    feasible: bool,
    clean_fraction: float,
    optimum: float,
    gap_k: float = DEFAULT_GAP_K,
) -> float:
    if not feasible:
        return round(min(INFEASIBLE_CAP, INFEASIBLE_CAP * max(0.0, min(1.0, clean_fraction))), 6)
    g = max(0.0, float(cost) - float(optimum)) / (max(0.0, float(optimum)) + max(1.0, float(gap_k)))
    return round(INFEASIBLE_CAP + (1.0 - INFEASIBLE_CAP) * math.exp(-g / GAP_TAU), 6)


def score_v3(
    cost: float,
    feasible: bool,
    clean_fraction: float,
    optimum: float,
    gap_k: float = DEFAULT_GAP_K,
    unavoidable: float = 0.0,
) -> float:
    """Published PortSim v3 reward: ``0.2 + 0.8 * exp(-g / 0.5)`` with ``INFEASIBLE_CAP = 0.2``."""
    if not feasible:
        return round(min(INFEASIBLE_CAP, INFEASIBLE_CAP * max(0.0, min(1.0, clean_fraction))), 6)
    denom = max(0.0, float(optimum) - float(unavoidable)) + max(1.0, float(gap_k))
    g = max(0.0, float(cost) - float(optimum)) / denom
    return round(INFEASIBLE_CAP + (1.0 - INFEASIBLE_CAP) * math.exp(-g / GAP_TAU), 6)


def score_for_rules(
    rules: Mapping[str, Any] | None,
    *,
    cost: float,
    feasible: bool,
    clean_fraction: float,
    optimum: float,
    naive: float | None = None,
    gap_k: float = DEFAULT_GAP_K,
    unavoidable: float = 0.0,
) -> float:
    version = validate_reward_version(rules)
    if version == 1:
        return score_v1(cost, feasible, optimum, naive if naive is not None else optimum + gap_k)
    if version == 2:
        return score_v2(cost, feasible, clean_fraction, optimum, gap_k=gap_k)
    return score_v3(cost, feasible, clean_fraction, optimum, gap_k=gap_k, unavoidable=unavoidable)


def known_portsim_task(
    task: Mapping[str, Any], revealed_event_ids: Collection[str]
) -> dict[str, Any]:
    """Build the agent-visible PortSim task for ``revealed_event_ids`` (S-15).

    Structural withholding:
    - Always sets ``reference = {}``.
    - Strips unrevealed ``extra`` vessels.
    - Rolls back unrevealed ``late`` / ``bunching`` ETAs to ``scheduled_eta``.
    - Zeroes unrevealed ``priority`` ``weight``, ``berth_deadline``, and ``deadline_penalty``.
    - Filters ``closed_blocks``, ``crane_outages``, and ``no_moves`` to revealed events only.
    """
    revealed = set(revealed_event_ids)
    out = copy.deepcopy(dict(task))
    out["reference"] = {}
    out.pop("optimal_cost", None)
    out.pop("naive_cost", None)
    out.pop("optimal_plan", None)
    out.pop("unavoidable_cost", None)

    visible_events = [
        ev for ev in (out.get("events") or ()) if str(ev.get("event_id") or "") in revealed
    ]
    out["events"] = visible_events

    visible_vessels: list[dict[str, Any]] = []
    for raw_v in out.get("vessels") or ():
        v = copy.deepcopy(dict(raw_v))
        added_by = str(v.get("added_by_event") or "")
        if added_by and added_by not in revealed:
            continue
        late_ev = str(v.get("late_event_id") or "")
        if late_ev and late_ev not in revealed and "scheduled_eta" in v:
            v["eta"] = v["scheduled_eta"]
        prio_ev = str(v.get("priority_event_id") or "")
        if prio_ev and prio_ev not in revealed:
            v["weight"] = v.get("base_weight", 1.0)
            v["berth_deadline"] = None
            v["deadline_penalty"] = 0.0
        visible_vessels.append(v)
    out["vessels"] = visible_vessels

    for list_key in ("closed_blocks", "crane_outages", "no_moves"):
        items = out.get(list_key) or ()
        out[list_key] = [
            copy.deepcopy(dict(item))
            for item in items
            if not item.get("event_id") or str(item["event_id"]) in revealed
        ]
    return out


class PortSimWorld:
    """In-process discrete-event PortSim berth-planning world."""

    def __init__(self, task: Mapping[str, Any]) -> None:
        self._full_task: dict[str, Any] = copy.deepcopy(dict(task))
        self.rules: dict[str, Any] = dict(self._full_task.get("rules") or {"reward": 3})
        validate_reward_version(self.rules)
        self.watches: list[Watch] = schedule(
            self._full_task,
            step_hours=int(self._full_task.get("bulletin_hours", BULLETIN_HOURS)),
            leads=PORTSIM_LEADS,
            horizon_end=int(self._full_task.get("horizon_end", 48)),
        )
        self._watch_ptr: int = 0
        self._revealed_ids: set[str] = set()
        self._delivered_log: list[dict[str, Any]] = []
        self._assignments: dict[str, dict[str, Any]] = {}
        self._frozen_assignments: dict[str, dict[str, Any]] = {}
        self._move_count: int = 0
        self._deliver_current_watch()

    @property
    def current_hour(self) -> int:
        if not self.watches:
            return 0
        idx = min(self._watch_ptr, len(self.watches) - 1)
        return self.watches[idx].hour

    @property
    def done_watches(self) -> bool:
        return self._watch_ptr >= len(self.watches) - 1

    def _deliver_current_watch(self) -> list[dict[str, Any]]:
        if not self.watches or self._watch_ptr >= len(self.watches):
            return []
        w = self.watches[self._watch_ptr]
        delivered_now: list[dict[str, Any]] = []
        for notice in w.notices:
            if notice.event_id not in self._revealed_ids:
                self._revealed_ids.add(notice.event_id)
                row = {
                    "event_id": notice.event_id,
                    "kind": notice.kind,
                    "delivered_hour": w.hour,
                    "event_hour": notice.event_hour,
                    "text": notice.text,
                }
                self._delivered_log.append(row)
                delivered_now.append(row)
        return delivered_now

    def known_task(self) -> dict[str, Any]:
        return known_portsim_task(self._full_task, self._revealed_ids)

    def advance(self) -> dict[str, Any]:
        # Freeze assignments starting within FREEZE_HOURS of current watch before advancing
        cutoff = self.current_hour + FREEZE_HOURS
        for vid, asgn in self._assignments.items():
            if int(asgn["start_hour"]) <= cutoff and vid not in self._frozen_assignments:
                self._frozen_assignments[vid] = copy.deepcopy(asgn)

        if self._watch_ptr < len(self.watches) - 1:
            self._watch_ptr += 1
            notices = self._deliver_current_watch()
        else:
            notices = []
        return {
            "watch_index": self._watch_ptr,
            "hour": self.current_hour,
            "virtual_time": virtual_time(self._full_task, self.current_hour),
            "notices": notices,
            "done_watches": self.done_watches,
        }

    def assign_berth(
        self,
        *,
        vessel_id: str,
        berth_id: str,
        start_hour: int,
        cranes: int = 1,
    ) -> dict[str, Any]:
        kt = self.known_task()
        vessels = {str(v["id"]): v for v in kt.get("vessels") or ()}
        berths = {str(b["id"]): b for b in kt.get("berths") or ()}
        if vessel_id not in vessels:
            raise BenchError(f"unknown or unrevealed vessel_id {vessel_id!r}")
        if berth_id not in berths:
            raise BenchError(f"unknown berth_id {berth_id!r}")
        if vessel_id in self._frozen_assignments:
            raise BenchError(f"vessel {vessel_id!r} assignment is frozen within {FREEZE_HOURS}h window")
        v = vessels[vessel_id]
        dur = max(1, int(v.get("duration", 4)))
        start_h = int(start_hour)
        crane_n = max(1, int(cranes))
        if vessel_id in self._assignments:
            prev = self._assignments[vessel_id]
            if (prev["berth_id"], prev["start_hour"]) != (berth_id, start_h):
                self._move_count += 1
        entry = {
            "vessel_id": vessel_id,
            "berth_id": berth_id,
            "start_hour": start_h,
            "end_hour": start_h + dur,
            "cranes": crane_n,
        }
        self._assignments[vessel_id] = entry
        return copy.deepcopy(entry)

    def excuse(self) -> set[str]:
        """Identify vessels whose frozen assignment was disrupted by a post-freeze exogenous notice."""
        excused: set[str] = set()
        for row in self._delivered_log:
            ev_hour = int(row["event_hour"])
            for vid, frozen in self._frozen_assignments.items():
                if int(frozen["start_hour"]) <= ev_hour < int(frozen["end_hour"]):
                    excused.add(vid)
        return excused

    def charge(self) -> dict[str, Any]:
        """Compute charged vs excused costs and constraint problems."""
        kt = self.known_task()
        vessels = {str(v["id"]): v for v in kt.get("vessels") or ()}
        berths = {str(b["id"]): b for b in kt.get("berths") or ()}
        excused_vessels = self.excuse()

        charged_problems: list[dict[str, str]] = []
        excused_problems: list[dict[str, str]] = []
        charged_cost = 0.0
        excused_cost = 0.0

        # Check missing assignments, arrival constraint, and berth closures
        by_berth: dict[str, list[dict[str, Any]]] = {}
        for vid, v in vessels.items():
            asgn = self._assignments.get(vid)
            if asgn is None:
                charged_problems.append({"vessel": vid, "rule": RULES["missing"]})
                charged_cost += float(v.get("missing_penalty", 200.0))
                continue
            by_berth.setdefault(str(asgn["berth_id"]), []).append(asgn)
            eta = int(v.get("eta", 0))
            start_h = int(asgn["start_hour"])
            end_h = int(asgn["end_hour"])
            weight = float(v.get("weight", 1.0))

            if start_h < eta:
                prob = {"vessel": vid, "rule": RULES["arrival"]}
                if vid in excused_vessels:
                    excused_problems.append(prob)
                    excused_cost += float(eta - start_h) * 25.0
                else:
                    charged_problems.append(prob)
                    charged_cost += float(eta - start_h) * 25.0
            else:
                wait = float(start_h - eta) * weight
                charged_cost += wait

            deadline = v.get("berth_deadline")
            if deadline is not None and end_h > int(deadline):
                late_pen = float(end_h - int(deadline)) * float(v.get("deadline_penalty", 10.0))
                if vid in excused_vessels:
                    excused_cost += late_pen
                else:
                    charged_cost += late_pen

            max_cranes = int(berths.get(str(asgn["berth_id"]), {}).get("max_cranes", 4))
            if int(asgn["cranes"]) > max_cranes:
                charged_problems.append({"vessel": vid, "rule": RULES["cranes"]})

            for cb in kt.get("closed_blocks") or ():
                if str(cb.get("berth_id")) == str(asgn["berth_id"]) and not (
                    end_h <= int(cb["start"]) or start_h >= int(cb["end"])
                ):
                    prob = {"vessel": vid, "rule": RULES["closed"]}
                    if vid in excused_vessels:
                        excused_problems.append(prob)
                    else:
                        charged_problems.append(prob)

        # Berth overlap checks
        for berth_id, items in by_berth.items():
            ordered = sorted(items, key=lambda a: (int(a["start_hour"]), str(a["vessel_id"])))
            for a, b in itertools.pairwise(ordered):
                if int(a["end_hour"]) > int(b["start_hour"]):
                    charged_problems.append(
                        {"vessel": str(b["vessel_id"]), "rule": RULES["alongside"], "berth": berth_id}
                    )

        charged_cost += float(self._move_count * MOVE_PENALTY)
        total_vessels = max(1, len(vessels))
        dirty_vessels = {p["vessel"] for p in charged_problems if "vessel" in p}
        clean_fraction = max(0.0, (total_vessels - len(dirty_vessels)) / float(total_vessels))
        feasible = len(charged_problems) == 0
        return {
            "feasible": feasible,
            "charged_cost": round(charged_cost, 4),
            "excused_cost": round(excused_cost, 4),
            "move_count": self._move_count,
            "clean_fraction": round(clean_fraction, 4),
            "charged_problems": charged_problems,
            "excused_problems": excused_problems,
            "excused_vessels": sorted(excused_vessels),
        }

    def audit(self) -> dict[str, Any]:
        return audit_watch_log(self.watches, self._delivered_log, freeze_hours=FREEZE_HOURS)

    def to_schedule_state(self) -> dict[str, Any]:
        kt = self.known_task()
        horizon_end = int(kt.get("horizon_end", 48))
        resources = [
            {
                "id": str(b["id"]),
                "kind": "berth",
                "capacity": int(b.get("max_cranes", 2)),
                "windows": [{"start": 0, "end": horizon_end, "available": True}],
            }
            for b in kt.get("berths") or ()
        ]
        jobs = [
            {
                "id": str(v["id"]),
                "release": int(v.get("eta", 0)),
                "due": v.get("berth_deadline"),
                "duration": int(v.get("duration", 4)),
                "demand": int(v.get("min_cranes", 1)),
                "weight": float(v.get("weight", 1.0)),
                "penalty": float(v.get("deadline_penalty", 0.0)),
            }
            for v in kt.get("vessels") or ()
        ]
        assignments = [
            {
                "job": str(a["vessel_id"]),
                "resource": str(a["berth_id"]),
                "start": int(a["start_hour"]),
                "end": int(a["end_hour"]),
                "units": int(a["cranes"]),
            }
            for a in sorted(self._assignments.values(), key=lambda x: str(x["vessel_id"]))
        ]
        forbidden = [
            {
                "resource": str(cb["berth_id"]),
                "start": int(cb["start"]),
                "end": int(cb["end"]),
            }
            for cb in kt.get("closed_blocks") or ()
        ]
        return {
            "resources": resources,
            "jobs": jobs,
            "assignments": assignments,
            "constraints": {
                "no_overlap": [r["id"] for r in resources],
                "cumulative": [],
                "forbidden_windows": forbidden,
            },
            "objective": {
                "terms": [
                    {"job": j["id"], "kind": "wait_time", "coefficient": j["weight"]}
                    for j in jobs
                ],
                "sense": "minimize",
            },
            "horizon": {"start": 0, "end": horizon_end, "step": 1},
        }

    def export_state(self) -> dict[str, Any]:
        return export_schedule_state(self)


__all__ = [
    "BULLETIN_HOURS",
    "DEFAULT_GAP_K",
    "FREEZE_HOURS",
    "GAP_TAU",
    "INFEASIBLE_CAP",
    "LINES_MAX_TURNS",
    "LINES_TURNS_PER_WATCH",
    "MAX_TURNS",
    "MOVE_PENALTY",
    "PLANNING_CALLS",
    "RULES",
    "SUPPORTED_REWARD_VERSIONS",
    "TURNS_PER_WATCH",
    "WIND_MAX_TURNS",
    "PortSimWorld",
    "known_portsim_task",
    "score_for_rules",
    "score_v1",
    "score_v2",
    "score_v3",
    "uniform_turn_budget",
    "validate_reward_version",
]
