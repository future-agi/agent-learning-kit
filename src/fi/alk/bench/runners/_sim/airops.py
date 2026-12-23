"""Pure-stdlib AirOps discrete-event airline operations recovery simulation.

Zero external dependencies (never imports OR-Tools or HiGHS at serve time — X-8).

Scope lock (Phase 2 / OQ-P2-3):
- Implemented: v1 aircraft routing & recovery + FAR 117 unaugmented pilot legality &
  14 CFR 121.467(b) flight-attendant duty/rest (``crews.py``) + passenger one-connection
  itineraries, carrier-only rebooking, 5-day / 3-hour-earlier rules, refund fallback,
  late-notice penalty, and final-destination delay costing (``pax.py``) + public-domain
  BTS/FAA/DOT/IEM attribution metadata and ``b6-v2`` 70-date storm manifest.
- Explicitly deferred / not modelled:
  * Multi-desk Operations Control Center (OCC) v2/v3 negotiation protocol
    (19 + 3 tools, ``wait_turn``/``end_turn``/``resign``) — deferred to a later increment.
  * FAR 117 multi-day cumulative limits (100 h / 672 h, 1,000 h / 365 d flight time;
    60 h / 168 h, 190 h / 672 h FDP; 30-h rest in 168 h; 14 CFR 121.467(b)(13) weekly
    24-h off) — flagged via ``crews.far117_cumulative_limits_not_modelled = True``.
"""

from __future__ import annotations

import copy
import itertools
import math
from collections import Counter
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
from .crews import (
    FAR117_CUMULATIVE_LIMITS_NOT_MODELLED,
    CrewUnit,
    advance_crew_state,
    check_crew_leg,
    crew_size,
    far117_cumulative_limits_not_modelled,
)
from .pax import (
    DEFAULT_FARE_PAX_MIN,
    Passengers,
    PaxFlight,
    PaxRun,
    book_itineraries,
    compute_passenger_cost,
    simulate_passengers,
)
from .portsim import INFEASIBLE_CAP, validate_reward_version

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
FERRY_MILES_PER_MIN = 8
AIROPS_MAX_TURNS = 47

AIROPS_REWARD_KAPPA = 0.02
AIROPS_REWARD_TEMPERATURE = 0.5

# Public-domain source attribution metadata (zero third-party commercial prose redistributed).
PUBLIC_DOMAIN_SOURCES: Mapping[str, Mapping[str, str]] = {
    "bts": {
        "name": "U.S. DOT Bureau of Transportation Statistics (On-Time, Form 41 B-43, T-100, DB1B/DB1C)",
        "url": "https://www.transtats.bts.gov/",
        "license": "Public Domain (U.S. Government work, 17 U.S.C. § 105)",
    },
    "faa_atcscc": {
        "name": "FAA Air Traffic Control System Command Center Advisories Database",
        "url": "https://www.fly.faa.gov/adv/adv_list",
        "license": "Public Domain (U.S. Government work, 17 U.S.C. § 105)",
    },
    "faa_registry": {
        "name": "FAA Civil Aviation Registry Releasable Aircraft Database",
        "url": "https://registry.faa.gov/database/ReleasableAircraft.zip",
        "license": "Public Domain (U.S. Government work, 17 U.S.C. § 105)",
    },
    "dot_regulations": {
        "name": "U.S. DOT / FAA Regulations (14 CFR Parts 117, 121, 260.2)",
        "url": "https://www.ecfr.gov/current/title-14",
        "license": "Public Domain (U.S. Government work, 17 U.S.C. § 105)",
    },
    "iem": {
        "name": "Iowa Environmental Mesonet (IEM), Iowa State University (ASOS METAR & AFOS TAF/AFD)",
        "url": "https://mesonet.agron.iastate.edu/",
        "license": "Public Domain",
        "attribution": (
            "Data courtesy of the Iowa Environmental Mesonet (IEM), Iowa State University; "
            "underlying METAR, TAF, and forecast discussion products are U.S. National Weather "
            "Service works (17 U.S.C. § 105)."
        ),
    },
    "airportsdata": {
        "name": "airportsdata IATA airport coordinates and IANA time zones",
        "license": "MIT",
    },
}

# Exact b6-v2 storm-day manifest metadata: 24 eval + 2 control + 44 train = 70 total dates.
B6_V2_EVAL_DATES: Mapping[str, str] = {
    "2022-12-07": "JFK",
    "2023-06-06": "BOS",
    "2023-06-16": "JFK",
    "2023-07-08": "JFK",
    "2023-07-09": "BOS",
    "2023-07-13": "BOS",
    "2023-07-29": "BOS",
    "2023-12-10": "JFK",
    "2023-12-18": "BOS",
    "2024-06-23": "BOS",
    "2024-07-13": "BOS",
    "2024-07-15": "JFK",
    "2024-07-22": "JFK",
    "2025-01-11": "BOS",
    "2025-07-08": "BOS",
    "2025-07-12": "JFK",
    "2025-12-02": "BOS",
    "2025-12-14": "JFK",
    "2025-12-19": "BOS",
    "2025-12-30": "JFK",
    "2026-06-14": "JFK",
    "2026-07-01": "BOS",
    "2026-07-09": "JFK",
    "2026-07-15": "JFK",
}

B6_V2_CONTROL_DATES: tuple[str, ...] = (
    "2024-07-03",
    "2025-01-15",
)

B6_V2_TRAIN_DATES: tuple[str, ...] = (
    "2023-06-24",
    "2023-06-27",
    "2023-07-01",
    "2023-07-02",
    "2023-08-07",
    "2023-08-08",
    "2023-08-10",
    "2023-08-12",
    "2023-08-14",
    "2023-08-15",
    "2023-08-17",
    "2023-08-18",
    "2023-08-20",
    "2023-08-25",
    "2023-08-29",
    "2023-12-26",
    "2024-01-06",
    "2024-01-16",
    "2024-02-28",
    "2024-06-07",
    "2024-06-09",
    "2024-06-14",
    "2024-06-26",
    "2024-06-29",
    "2024-06-30",
    "2024-07-28",
    "2024-07-29",
    "2024-07-30",
    "2024-07-31",
    "2024-08-03",
    "2024-08-09",
    "2024-08-16",
    "2024-08-17",
    "2024-08-18",
    "2025-01-19",
    "2025-02-06",
    "2025-02-18",
    "2025-08-13",
    "2025-12-11",
    "2026-01-19",
    "2026-02-20",
    "2026-07-27",
    "2026-07-29",
    "2026-07-30",
)


def _build_b6_v2_manifest() -> dict[str, Any]:
    tasks: dict[str, dict[str, str]] = {}
    for d, hub in B6_V2_EVAL_DATES.items():
        tid = f"b6-{d.replace('-', '')}-0400"
        tasks[tid] = {"date": d, "split": "eval", "hub": hub}
    for d in B6_V2_CONTROL_DATES:
        tid = f"b6-{d.replace('-', '')}-0400"
        tasks[tid] = {"date": d, "split": "control", "hub": "JFK"}
    for d in B6_V2_TRAIN_DATES:
        tid = f"b6-{d.replace('-', '')}-0400"
        tasks[tid] = {"date": d, "split": "train"}
    return {
        "pack": "b6-v2",
        "total_tasks": len(tasks),
        "eval_count": len(B6_V2_EVAL_DATES),
        "control_count": len(B6_V2_CONTROL_DATES),
        "train_count": len(B6_V2_TRAIN_DATES),
        "tasks": dict(sorted(tasks.items())),
        "sources": PUBLIC_DOMAIN_SOURCES,
    }


B6_V2_MANIFEST: Mapping[str, Any] = _build_b6_v2_manifest()


def airops_reward(
    cost: float,
    anchor: float,
    floor: float,
    *,
    feasible: bool = True,
    clean_fraction: float = 1.0,
) -> float:
    """Published AirOps graded reward curve ready for ``Decision.score``.

    When feasible:
        ``0.2 + 0.8 * exp(-g / 0.5)``
    where
        ``g = max(0, cost - anchor) / max(1, anchor - floor + 0.02 * anchor)``.

    When infeasible, caps reward at ``0.2 * clean_fraction`` (``INFEASIBLE_CAP = 0.2``).
    """
    if not feasible:
        return round(min(INFEASIBLE_CAP, INFEASIBLE_CAP * max(0.0, min(1.0, float(clean_fraction)))), 6)
    denom = max(1.0, float(anchor) - float(floor) + AIROPS_REWARD_KAPPA * float(anchor))
    g = max(0.0, float(cost) - float(anchor)) / denom
    return round(INFEASIBLE_CAP + (1.0 - INFEASIBLE_CAP) * math.exp(-g / AIROPS_REWARD_TEMPERATURE), 6)


def known_airops_task(
    task: Mapping[str, Any], revealed_event_ids: Collection[str]
) -> dict[str, Any]:
    """Build the agent-visible AirOps task for ``revealed_event_ids`` (S-15)."""
    revealed = set(revealed_event_ids)
    out = copy.deepcopy(dict(task))
    out["reference"] = {}
    for _hidden in (
        "optimal_cost",
        "optimal_objective",
        "naive_cost",
        "optimal_plan",
        "unavoidable_cost",
        "anchor_cost",
        "floor_cost",
        "lower_bound",
        "optimal_deps",
        "floor_deps",
        "proven_optimal",
        "solver_reference",
        "reference_status",
    ):
        out.pop(_hidden, None)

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
    """In-process discrete-event AirOps airline recovery simulation.

    Backward-compatible with Phase 1 simple-mode tasks (aircraft + flights + outages)
    and supports full FAR 117 / 14 CFR 121.467(b) crew legality and carrier-only
    passenger rebooking + final-destination delay costing when ``crews`` and/or
    ``passengers`` are present on the task.
    """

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
        self._cancelled_at: dict[str, int] = {}
        self._ferries: list[dict[str, Any]] = []
        self._frozen_flights: dict[str, int] = {}

        # Optional crew and passenger layers
        self._crews_init: dict[str, CrewUnit] = {
            u.id: u
            for u in (CrewUnit.from_dict(raw) for raw in (self._full_task.get("crews") or ()))
        }
        self._crew_assignments: dict[str, dict[str, str]] = {}
        self._deadhead_assignments: dict[str, list[str]] = {}

        # Seed initial schedule & optional crew assignments from task flights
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
            crew_map: dict[str, str] = {}
            raw_crew = raw_f.get("crew")
            if isinstance(raw_crew, Mapping):
                if raw_crew.get("pilot"):
                    crew_map["pilot"] = str(raw_crew["pilot"])
                if raw_crew.get("cabin"):
                    crew_map["cabin"] = str(raw_crew["cabin"])
            if raw_f.get("pilot_id"):
                crew_map["pilot"] = str(raw_f["pilot_id"])
            if raw_f.get("cabin_id"):
                crew_map["cabin"] = str(raw_f["cabin_id"])
            if crew_map:
                self._crew_assignments[fid] = crew_map
            if raw_f.get("deadheads"):
                self._deadhead_assignments[fid] = [str(c) for c in raw_f["deadheads"]]

        # Seed crew assignments from each unit's planned trip if flight didn't specify one
        for unit in self._crews_init.values():
            for fid in unit.trip:
                self._crew_assignments.setdefault(fid, {}).setdefault(unit.kind, unit.id)
            for fid in unit.deadheads:
                dhs = self._deadhead_assignments.setdefault(fid, [])
                if unit.id not in dhs:
                    dhs.append(unit.id)

        self._passengers_spec: Passengers | None = self._init_passengers()
        self._deliver_current_watch()

    def _init_passengers(self) -> Passengers | None:
        raw_pax = self._full_task.get("passengers")
        if isinstance(raw_pax, Mapping):
            return Passengers.from_dict(raw_pax)
        if self._full_task.get("itineraries"):
            return Passengers.from_dict(
                {
                    "groups": self._full_task["itineraries"],
                    "later": self._full_task.get("later_seats") or (),
                    "fare": self._full_task.get("refund_fare", DEFAULT_FARE_PAX_MIN),
                    "lodging_by_station": self._full_task.get("lodging_by_station"),
                    "source": "task_itineraries",
                }
            )
        if self.rules.get("passenger_mode"):
            pax_flights = self._build_pax_flights(self._full_task)
            return book_itineraries(
                pax_flights.values(),
                default_transfer_share=float(self.rules.get("transfer_share", 0.0)),
                fare=float(self._full_task.get("refund_fare", DEFAULT_FARE_PAX_MIN)),
                lodging_by_station=self._full_task.get("lodging_by_station"),
                source="auto_booked",
            )
        return None

    @property
    def has_crews(self) -> bool:
        return bool(self._crews_init)

    @property
    def has_passengers(self) -> bool:
        return self._passengers_spec is not None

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
        self._cancelled_at.pop(flight_id, None)
        entry = {
            "flight_id": flight_id,
            "tail_id": tail_id,
            "dep_min": int(dep_min),
            "arr_min": int(dep_min) + dur,
        }
        self._assignments[flight_id] = entry
        return copy.deepcopy(entry)

    def cancel_flight(self, *, flight_id: str, decided_min: int | None = None) -> dict[str, Any]:
        kt = self.known_task()
        flights = {str(f["id"]): f for f in kt.get("flights") or ()}
        if flight_id not in flights:
            raise BenchError(f"unknown flight_id {flight_id!r}")
        if flight_id in self._frozen_flights:
            raise BenchError(f"flight {flight_id!r} is frozen within {FREEZE}min window")
        self._cancelled.add(flight_id)
        self._cancelled_at[flight_id] = (
            int(decided_min) if decided_min is not None else self.current_min
        )
        self._assignments.pop(flight_id, None)
        return {
            "flight_id": flight_id,
            "cancelled": True,
            "decided_min": self._cancelled_at[flight_id],
        }

    def assign_crew(
        self,
        *,
        flight_id: str,
        pilot_id: str | None = None,
        cabin_id: str | None = None,
    ) -> dict[str, Any]:
        """Assign pilot and/or cabin crew units to a flight."""
        kt = self.known_task()
        flights = {str(f["id"]): f for f in kt.get("flights") or ()}
        if flight_id not in flights:
            raise BenchError(f"unknown flight_id {flight_id!r}")
        if flight_id in self._frozen_flights:
            raise BenchError(f"flight {flight_id!r} is frozen within {FREEZE}min window")
        mapping = self._crew_assignments.setdefault(flight_id, {})
        if pilot_id is not None:
            if pilot_id not in self._crews_init or self._crews_init[pilot_id].kind != "pilot":
                raise BenchError(f"unknown pilot crew unit {pilot_id!r}")
            mapping["pilot"] = pilot_id
        if cabin_id is not None:
            if cabin_id not in self._crews_init or self._crews_init[cabin_id].kind != "cabin":
                raise BenchError(f"unknown cabin crew unit {cabin_id!r}")
            mapping["cabin"] = cabin_id
        return {"flight_id": flight_id, "crew": dict(mapping)}

    def assign_deadhead(self, *, flight_id: str, crew_id: str) -> dict[str, Any]:
        """Schedule a crew unit to deadhead on a flight (duty, not segment)."""
        kt = self.known_task()
        flights = {str(f["id"]): f for f in kt.get("flights") or ()}
        if flight_id not in flights:
            raise BenchError(f"unknown flight_id {flight_id!r}")
        if flight_id in self._frozen_flights:
            raise BenchError(f"flight {flight_id!r} is frozen within {FREEZE}min window")
        if crew_id not in self._crews_init:
            raise BenchError(f"unknown crew unit {crew_id!r}")
        dhs = self._deadhead_assignments.setdefault(flight_id, [])
        if crew_id not in dhs:
            dhs.append(crew_id)
        return {"flight_id": flight_id, "deadheads": list(dhs)}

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

    def _build_pax_flights(self, kt: Mapping[str, Any]) -> dict[str, PaxFlight]:
        tail_seats = {
            str(a["id"]): int(a.get("seats", 150))
            for a in (kt.get("aircraft") or ())
        }
        out: dict[str, PaxFlight] = {}
        for raw_f in kt.get("flights") or ():
            fid = str(raw_f["id"])
            sched_dep = int(raw_f.get("scheduled_dep_min", 0))
            dur = int(raw_f.get("duration_min", 60))
            sched_arr = int(raw_f.get("scheduled_arr_min", sched_dep + dur))
            tail_id = str(raw_f.get("tail_id") or "")
            seats = int(raw_f.get("seats", tail_seats.get(tail_id, 150)))
            out[fid] = PaxFlight(
                id=fid,
                orig=str(raw_f.get("orig") or raw_f.get("origin") or "JFK"),
                dest=str(raw_f.get("dest") or raw_f.get("destination") or "BOS"),
                sched_dep=sched_dep,
                sched_arr=sched_arr,
                pax=max(0, int(raw_f.get("passengers", 100))),
                seats=seats,
                family=str(raw_f.get("family") or "A320"),
            )
        return out

    def _evaluate_crews(
        self,
        flights: Mapping[str, Mapping[str, Any]],
        tail_info: Mapping[str, Mapping[str, Any]],
    ) -> tuple[list[dict[str, str]], dict[str, int], dict[str, Any]]:
        """Validate FAR 117 / 14 CFR 121.467(b) crew legality in chronological departure order."""
        states: dict[str, CrewUnit] = dict(self._crews_init)
        problems: list[dict[str, str]] = []
        riders_by_flight: Counter[str] = Counter()
        start_min = int(self._full_task.get("start_min", 0))

        flown_entries = sorted(
            (
                (int(asgn["dep_min"]), fid, asgn)
                for fid, asgn in self._assignments.items()
                if fid in flights and fid not in self._cancelled
            ),
            key=lambda row: (row[0], row[1]),
        )

        for dep_min, fid, asgn in flown_entries:
            f = flights[fid]
            arr_min = int(asgn["arr_min"])
            sched_block = int(f.get("duration_min", max(0, arr_min - dep_min)))
            orig = str(f.get("orig") or f.get("origin") or "")
            dest = str(f.get("dest") or f.get("destination") or "")
            tail_id = str(asgn.get("tail_id") or "")
            family = str(f.get("family") or tail_info.get(tail_id, {}).get("family") or "")
            seats_val = f.get("seats", tail_info.get(tail_id, {}).get("seats"))
            assigned = self._crew_assignments.get(fid, {})

            for kind in ("pilot", "cabin"):
                cid = assigned.get(kind)
                if not cid or cid not in states:
                    problems.append({"flight": fid, "rule": f"missing_{kind}_crew"})
                    continue
                unit = states[cid]
                if seats_val is not None:
                    min_needed = crew_size(kind, seats=int(seats_val))
                    if unit.size < min_needed:
                        problems.append(
                            {
                                "flight": fid,
                                "rule": "crew_undersized",
                                "crew": cid,
                                "kind": kind,
                            }
                        )
                chk = check_crew_leg(
                    unit,
                    flight_id=fid,
                    orig=orig,
                    dep_min=dep_min,
                    sched_block=sched_block,
                    is_deadhead=False,
                    extend=bool(self.rules.get("allow_pilot_extension", True)),
                    start_min=start_min,
                    family=family or None,
                )
                if not chk["legal"]:
                    problems.append(
                        {
                            "flight": fid,
                            "rule": f"crew_{chk['reason']}",
                            "crew": cid,
                            "kind": kind,
                        }
                    )
                states[cid] = advance_crew_state(
                    unit,
                    dest=dest,
                    dep_min=dep_min,
                    arr_min=arr_min,
                    is_deadhead=False,
                    check_result=chk,
                )

            for dh_cid in self._deadhead_assignments.get(fid, ()):
                if dh_cid not in states:
                    problems.append({"flight": fid, "rule": "unknown_deadhead_crew", "crew": dh_cid})
                    continue
                dh_unit = states[dh_cid]
                chk = check_crew_leg(
                    dh_unit,
                    flight_id=fid,
                    orig=orig,
                    dep_min=dep_min,
                    sched_block=sched_block,
                    is_deadhead=True,
                    extend=bool(self.rules.get("allow_pilot_extension", True)),
                    start_min=start_min,
                )
                if not chk["legal"]:
                    problems.append(
                        {
                            "flight": fid,
                            "rule": f"deadhead_{chk['reason']}",
                            "crew": dh_cid,
                            "kind": dh_unit.kind,
                        }
                    )
                else:
                    riders_by_flight[fid] += dh_unit.size
                states[dh_cid] = advance_crew_state(
                    dh_unit,
                    dest=dest,
                    dep_min=dep_min,
                    arr_min=arr_min,
                    is_deadhead=True,
                    check_result=chk,
                )

        summary = {
            "units": {cid: u.to_dict() for cid, u in sorted(states.items())},
            "riders_by_flight": dict(riders_by_flight),
            "far117_cumulative_limits_not_modelled": far117_cumulative_limits_not_modelled,
            "problem_count": len(problems),
        }
        return problems, dict(riders_by_flight), summary

    def charge(self) -> dict[str, Any]:
        kt = self.known_task()
        flights = {str(f["id"]): f for f in kt.get("flights") or ()}
        tail_info = {str(a["id"]): a for a in kt.get("aircraft") or ()}
        outages = kt.get("outages") or ()

        charged_cost = 0.0
        excused_cost = 0.0
        charged_problems: list[dict[str, str]] = []
        excused_problems: list[dict[str, str]] = []

        by_tail: dict[str, list[dict[str, Any]]] = {}
        for fid, f in flights.items():
            if fid in self._cancelled:
                if not self.has_passengers:
                    pax_n = max(1, int(f.get("passengers", 100)))
                    charged_cost += float(K_CANCEL) * (pax_n / 100.0)
                continue
            asgn = self._assignments.get(fid)
            if asgn is None:
                charged_problems.append({"flight": fid, "rule": "unassigned"})
                if not self.has_passengers:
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
            elif not self.has_passengers:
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

        ferry_total = sum(int(ferry["duration_min"]) * FERRY_PER_MIN for ferry in self._ferries)

        # Optional FAR 117 / 121.467(b) crew evaluation
        riders_by_flight: dict[str, int] = {}
        crew_summary: dict[str, Any] | None = None
        if self.has_crews:
            crew_problems, riders_by_flight, crew_summary = self._evaluate_crews(flights, tail_info)
            charged_problems.extend(crew_problems)

        # Optional passenger itinerary rebooking & Cost P evaluation
        passenger_summary: dict[str, Any] | None = None
        if self.has_passengers and self._passengers_spec is not None:
            pax_flights = self._build_pax_flights(kt)
            start_min = int(self._full_task.get("start_min", 0))
            pax_runs: dict[str, PaxRun] = {}
            for fid, pf in pax_flights.items():
                if fid in self._cancelled or fid not in self._assignments:
                    decided = self._cancelled_at.get(fid, self.current_min)
                    pax_runs[fid] = PaxRun(
                        flight_id=fid,
                        flown=False,
                        dep=None,
                        arr=None,
                        decided=decided,
                        seats=pf.seats,
                        riders=riders_by_flight.get(fid, 0),
                    )
                else:
                    asgn = self._assignments[fid]
                    tid = str(asgn.get("tail_id") or "")
                    run_seats = int(tail_info.get(tid, {}).get("seats", pf.seats))
                    pax_runs[fid] = PaxRun(
                        flight_id=fid,
                        flown=True,
                        dep=int(asgn["dep_min"]),
                        arr=int(asgn["arr_min"]),
                        decided=start_min,
                        seats=run_seats,
                        riders=riders_by_flight.get(fid, 0),
                    )
            pax_day = simulate_passengers(
                pax_flights,
                pax_runs,
                self._passengers_spec,
                start_min=start_min,
            )
            cost_p = compute_passenger_cost(
                pax_flights,
                pax_runs,
                pax_day,
                ferry_cost=ferry_total,
                include_aircraft_operating=bool(self.rules.get("include_aircraft_operating", False)),
            )
            charged_cost += float(cost_p.total)
            passenger_summary = {
                "cost_breakdown": cost_p.to_dict(),
                "outcomes": pax_day.outcomes(),
                "misconnected": pax_day.misconnected(),
                "delay": pax_day.delay,
                "lodging": pax_day.lodging,
                "fare": pax_day.fare,
                "events": list(pax_day.events),
            }
        else:
            charged_cost += float(ferry_total)

        total_flights = max(1, len(flights))
        dirty = {p["flight"] for p in charged_problems if "flight" in p}
        clean_fraction = max(0.0, (total_flights - len(dirty)) / float(total_flights))
        result: dict[str, Any] = {
            "feasible": len(charged_problems) == 0,
            "charged_cost": round(charged_cost, 4),
            "excused_cost": round(excused_cost, 4),
            "cancelled_count": len(self._cancelled),
            "ferry_count": len(self._ferries),
            "clean_fraction": round(clean_fraction, 4),
            "charged_problems": charged_problems,
            "excused_problems": excused_problems,
        }
        if crew_summary is not None:
            result["crew_summary"] = crew_summary
        if passenger_summary is not None:
            result["passenger_summary"] = passenger_summary
        return result

    def reward(self, anchor: float, floor: float) -> float:
        """Compute AirOps graded reward for the current schedule against ``(anchor, floor)``."""
        ch = self.charge()
        return airops_reward(
            cost=float(ch["charged_cost"]),
            anchor=anchor,
            floor=floor,
            feasible=bool(ch["feasible"]),
            clean_fraction=float(ch["clean_fraction"]),
        )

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
    "AIROPS_REWARD_KAPPA",
    "AIROPS_REWARD_TEMPERATURE",
    "B6_V2_CONTROL_DATES",
    "B6_V2_EVAL_DATES",
    "B6_V2_MANIFEST",
    "B6_V2_TRAIN_DATES",
    "CAP_LOOK",
    "EXTRA_TURNS",
    "FAR117_CUMULATIVE_LIMITS_NOT_MODELLED",
    "FERRY_BASE_MIN",
    "FERRY_MILES_PER_MIN",
    "FERRY_PER_MIN",
    "FREEZE",
    "K_CANCEL",
    "LOOK",
    "PLANNING_CALLS",
    "PUBLIC_DOMAIN_SOURCES",
    "STEP",
    "TURNS_PER_WATCH",
    "AirOpsWorld",
    "airops_reward",
    "known_airops_task",
]
