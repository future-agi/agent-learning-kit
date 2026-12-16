"""Pure-stdlib AirOps discrete-event airline operations recovery simulation (v1-v3).

Zero external dependencies (never imports OR-Tools at serve time — X-8).
"""

from __future__ import annotations

import copy
import itertools
from collections.abc import Collection, Mapping
from typing import Any

from ..._errors import BenchError
from .clock import (
    AIROPS_LEADS,
    Watch,
    audit_watch_log,
    export_schedule_state,
    schedule,
    virtual_time,
)
from .portsim import validate_reward_version

LOOK = 120
CAP_LOOK = 240
FREEZE = 60
STEP = 60
PLANNING_CALLS = 3
TURNS_PER_WATCH = 5
EXTRA_TURNS = 4
K_CANCEL = 523
FERRY_PER_MIN = 92
FERRY_BASE_MIN = 30
AIROPS_MAX_TURNS = 47


def known_airops_task(
    task: Mapping[str, Any], revealed_event_ids: Collection[str]
) -> dict[str, Any]:
    """Build the agent-visible AirOps task for ``revealed_event_ids`` (S-15)."""
    revealed = set(revealed_event_ids)
    out = copy.deepcopy(dict(task))
    out["reference"] = {}
    out.pop("optimal_cost", None)
    out.pop("naive_cost", None)
    out.pop("optimal_plan", None)
    out.pop("unavoidable_cost", None)

    out["events"] = [
        ev for ev in (out.get("events") or ()) if str(ev.get("event_id") or "") in revealed
    ]
    flights: list[dict[str, Any]] = []
    for raw_f in out.get("flights") or ():
        f = copy.deepcopy(dict(raw_f))
        delay_ev = str(f.get("delay_event_id") or "")
        if delay_ev and delay_ev not in revealed and "scheduled_dep_min" in f:
            f["earliest_dep_min"] = f["scheduled_dep_min"]
        flights.append(f)
    out["flights"] = flights
    out["outages"] = [
        copy.deepcopy(dict(o))
        for o in (out.get("outages") or ())
        if not o.get("event_id") or str(o["event_id"]) in revealed
    ]
    return out


class AirOpsWorld:
    """In-process discrete-event AirOps airline recovery simulation."""

    def __init__(self, task: Mapping[str, Any]) -> None:
        self._full_task: dict[str, Any] = copy.deepcopy(dict(task))
        self.rules: dict[str, Any] = dict(self._full_task.get("rules") or {"reward": 3})
        validate_reward_version(self.rules)
        self.watches: list[Watch] = schedule(
            self._full_task,
            step_hours=STEP,
            leads=AIROPS_LEADS,
            horizon_end=int(self._full_task.get("horizon_end", 360)),
        )
        self._watch_ptr: int = 0
        self._revealed_ids: set[str] = set()
        self._revealed_at: dict[str, int] = {}
        self._delivered_log: list[dict[str, Any]] = []
        self._assignments: dict[str, dict[str, Any]] = {}
        self._cancelled: set[str] = set()
        self._ferries: list[dict[str, Any]] = []
        self._frozen_flights: dict[str, int] = {}

        # Seed initial schedule from task flights
        for raw_f in self._full_task.get("flights") or ():
            fid = str(raw_f["id"])
            dep = int(raw_f.get("scheduled_dep_min", 0))
            dur = int(raw_f.get("duration_min", 60))
            self._assignments[fid] = {
                "flight_id": fid,
                "tail_id": str(raw_f.get("tail_id") or ""),
                "dep_min": dep,
                "arr_min": dep + dur,
            }
        self._deliver_current_watch()

    @property
    def current_min(self) -> int:
        if not self.watches:
            return 0
        return self.watches[min(self._watch_ptr, len(self.watches) - 1)].hour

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
                self._revealed_at[notice.event_id] = w.hour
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
        return known_airops_task(self._full_task, self._revealed_ids)

    def advance(self) -> dict[str, Any]:
        cutoff = self.current_min + FREEZE
        for fid, asgn in self._assignments.items():
            if int(asgn["dep_min"]) <= cutoff and fid not in self._frozen_flights:
                self._frozen_flights[fid] = self.current_min
        if self._watch_ptr < len(self.watches) - 1:
            self._watch_ptr += 1
            notices = self._deliver_current_watch()
        else:
            notices = []
        return {
            "watch_index": self._watch_ptr,
            "minute": self.current_min,
            "virtual_time": virtual_time(self._full_task, self.current_min, unit="minutes"),
            "notices": notices,
            "done_watches": self.done_watches,
        }

    def reassign_flight(
        self, *, flight_id: str, tail_id: str, dep_min: int
    ) -> dict[str, Any]:
        kt = self.known_task()
        flights = {str(f["id"]): f for f in kt.get("flights") or ()}
        tails = {str(a["id"]) for a in kt.get("aircraft") or ()}
        if flight_id not in flights:
            raise BenchError(f"unknown flight_id {flight_id!r}")
        if tail_id not in tails:
            raise BenchError(f"unknown tail_id {tail_id!r}")
        if flight_id in self._frozen_flights:
            raise BenchError(f"flight {flight_id!r} is frozen within {FREEZE}min window")
        dur = int(flights[flight_id].get("duration_min", 60))
        self._cancelled.discard(flight_id)
        entry = {
            "flight_id": flight_id,
            "tail_id": tail_id,
            "dep_min": int(dep_min),
            "arr_min": int(dep_min) + dur,
        }
        self._assignments[flight_id] = entry
        return copy.deepcopy(entry)

    def cancel_flight(self, *, flight_id: str) -> dict[str, Any]:
        kt = self.known_task()
        flights = {str(f["id"]): f for f in kt.get("flights") or ()}
        if flight_id not in flights:
            raise BenchError(f"unknown flight_id {flight_id!r}")
        if flight_id in self._frozen_flights:
            raise BenchError(f"flight {flight_id!r} is frozen within {FREEZE}min window")
        self._cancelled.add(flight_id)
        self._assignments.pop(flight_id, None)
        return {"flight_id": flight_id, "cancelled": True}

    def ferry_aircraft(
        self,
        *,
        tail_id: str,
        from_airport: str,
        to_airport: str,
        dep_min: int,
        duration_min: int = FERRY_BASE_MIN,
    ) -> dict[str, Any]:
        kt = self.known_task()
        tails = {str(a["id"]) for a in kt.get("aircraft") or ()}
        if tail_id not in tails:
            raise BenchError(f"unknown tail_id {tail_id!r}")
        dur = max(FERRY_BASE_MIN, int(duration_min))
        ferry = {
            "tail_id": tail_id,
            "from_airport": from_airport,
            "to_airport": to_airport,
            "dep_min": int(dep_min),
            "arr_min": int(dep_min) + dur,
            "duration_min": dur,
        }
        self._ferries.append(ferry)
        return copy.deepcopy(ferry)

    def charge(self) -> dict[str, Any]:
        kt = self.known_task()
        flights = {str(f["id"]): f for f in kt.get("flights") or ()}
        outages = kt.get("outages") or ()

        charged_cost = 0.0
        excused_cost = 0.0
        charged_problems: list[dict[str, str]] = []
        excused_problems: list[dict[str, str]] = []

        by_tail: dict[str, list[dict[str, Any]]] = {}
        for fid, f in flights.items():
            if fid in self._cancelled:
                pax = max(1, int(f.get("passengers", 100)))
                charged_cost += float(K_CANCEL) * (pax / 100.0)
                continue
            asgn = self._assignments.get(fid)
            if asgn is None:
                charged_problems.append({"flight": fid, "rule": "unassigned"})
                charged_cost += float(K_CANCEL)
                continue
            by_tail.setdefault(str(asgn["tail_id"]), []).append(asgn)
            sched_dep = int(f.get("scheduled_dep_min", 0))
            earliest_dep = int(f.get("earliest_dep_min", sched_dep))
            dep_min = int(asgn["dep_min"])
            arr_min = int(asgn["arr_min"])

            if dep_min < earliest_dep:
                prob = {"flight": fid, "rule": "earliest_departure"}
                delay_ev = str(f.get("delay_event_id") or "")
                frozen_at = self._frozen_flights.get(fid)
                ev_at = self._revealed_at.get(delay_ev)
                if frozen_at is not None and ev_at is not None and ev_at > frozen_at:
                    excused_problems.append(prob)
                    excused_cost += float(earliest_dep - dep_min) * 5.0
                else:
                    charged_problems.append(prob)
                    charged_cost += float(earliest_dep - dep_min) * 5.0
            else:
                delay = max(0, dep_min - sched_dep)
                charged_cost += float(delay) * float(f.get("delay_cost_per_min", 2.0))

            for o in outages:
                if str(o.get("tail_id")) == str(asgn["tail_id"]) and not (
                    arr_min <= int(o["start"]) or dep_min >= int(o["end"])
                ):
                    prob = {"flight": fid, "rule": "aircraft_outage"}
                    outage_ev = str(o.get("event_id") or "")
                    frozen_at = self._frozen_flights.get(fid)
                    ev_at = self._revealed_at.get(outage_ev)
                    if frozen_at is not None and ev_at is not None and ev_at > frozen_at:
                        excused_problems.append(prob)
                    else:
                        charged_problems.append(prob)

        for tail_id, items in by_tail.items():
            ordered = sorted(items, key=lambda a: (int(a["dep_min"]), str(a["flight_id"])))
            for a, b in itertools.pairwise(ordered):
                if int(a["arr_min"]) > int(b["dep_min"]):
                    charged_problems.append(
                        {"flight": str(b["flight_id"]), "rule": "tail_overlap", "tail": tail_id}
                    )

        for ferry in self._ferries:
            charged_cost += float(int(ferry["duration_min"]) * FERRY_PER_MIN)

        total_flights = max(1, len(flights))
        dirty = {p["flight"] for p in charged_problems if "flight" in p}
        clean_fraction = max(0.0, (total_flights - len(dirty)) / float(total_flights))
        return {
            "feasible": len(charged_problems) == 0,
            "charged_cost": round(charged_cost, 4),
            "excused_cost": round(excused_cost, 4),
            "cancelled_count": len(self._cancelled),
            "ferry_count": len(self._ferries),
            "clean_fraction": round(clean_fraction, 4),
            "charged_problems": charged_problems,
            "excused_problems": excused_problems,
        }

    def audit(self) -> dict[str, Any]:
        return audit_watch_log(self.watches, self._delivered_log, freeze_hours=FREEZE)

    def to_schedule_state(self) -> dict[str, Any]:
        kt = self.known_task()
        horizon_end = int(kt.get("horizon_end", 360))
        resources = [
            {
                "id": str(a["id"]),
                "kind": "aircraft",
                "capacity": 1,
                "windows": [{"start": 0, "end": horizon_end, "available": True}],
            }
            for a in kt.get("aircraft") or ()
        ]
        jobs = [
            {
                "id": str(f["id"]),
                "release": int(f.get("earliest_dep_min", f.get("scheduled_dep_min", 0))),
                "due": int(f.get("scheduled_dep_min", 0)) + int(f.get("duration_min", 60)) + LOOK,
                "duration": int(f.get("duration_min", 60)),
                "demand": 1,
                "weight": float(f.get("delay_cost_per_min", 2.0)),
                "penalty": float(K_CANCEL),
            }
            for f in kt.get("flights") or ()
        ]
        assignments = [
            {
                "job": str(a["flight_id"]),
                "resource": str(a["tail_id"]),
                "start": int(a["dep_min"]),
                "end": int(a["arr_min"]),
                "units": 1,
            }
            for a in sorted(self._assignments.values(), key=lambda x: str(x["flight_id"]))
        ]
        forbidden = [
            {"resource": str(o["tail_id"]), "start": int(o["start"]), "end": int(o["end"])}
            for o in kt.get("outages") or ()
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
                    {"job": j["id"], "kind": "delay_or_cancel", "coefficient": j["weight"]}
                    for j in jobs
                ],
                "sense": "minimize",
            },
            "horizon": {"start": 0, "end": horizon_end, "step": STEP},
        }

    def export_state(self) -> dict[str, Any]:
        return export_schedule_state(self)


__all__ = [
    "AIROPS_MAX_TURNS",
    "CAP_LOOK",
    "EXTRA_TURNS",
    "FERRY_BASE_MIN",
    "FERRY_PER_MIN",
    "FREEZE",
    "K_CANCEL",
    "LOOK",
    "PLANNING_CALLS",
    "STEP",
    "TURNS_PER_WATCH",
    "AirOpsWorld",
    "known_airops_task",
]
