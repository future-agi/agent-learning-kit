"""AirOps crew legality rules: 14 CFR Part 117 (pilots) and 14 CFR 121.467(b) (flight attendants).

Pure stdlib (zero third-party imports at serve time — X-8).

Scope lock (Phase 2 / OQ-P2-3):
- Implemented: unaugmented FAR 117 Table A flight-time limits, Table B flight duty
  period (FDP) limits, 117.19 2-hour pre-takeoff extension, 117.25(e) 10-hour rest,
  117.21(b)-(c) airport standby and short-call reserve RAP caps, 117.3 deadhead-as-duty
  (not a segment), 14 CFR 121.467(b) flight-attendant 14-hour scheduled duty & 10-hour
  rest with 121.467(b)(14) beyond-control clause, and 14 CFR 121.391 crew sizing.
- Explicitly NOT modelled:
  * FAR 117 cumulative limits (100 h / 672 h and 1,000 h / 365 d flight time;
    60 h / 168 h and 190 h / 672 h FDP; 30-h rest in 168 h; 14 CFR 121.467(b)(13)
    weekly 24-h off) — crews start the day rested, matching upstream AirOpsEnv
    (``far117_cumulative_limits_not_modelled = True``).
  * Multi-desk Operations Control Center (OCC) v2/v3 negotiation protocol
    (19 + 3 tools, ``wait_turn``/``end_turn``/``resign``) — deferred to a later increment.

Regulatory constants derive from U.S. Federal Aviation Regulations (14 CFR Parts 117
and 121, U.S. Government public domain under 17 U.S.C. § 105) and FAA/BLS public cost
tables.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, TypeVar

_T = TypeVar("_T")

# Explicit flag documenting unmodelled multi-day cumulative limits (14 CFR 117.23 / 117.25(b)).
far117_cumulative_limits_not_modelled: bool = True
FAR117_CUMULATIVE_LIMITS_NOT_MODELLED: bool = True
CUMULATIVE_LIMITS_NOT_MODELLED: Mapping[str, Any] = {
    "flight_time": "100 h / 672 h; 1,000 h / 365 days",
    "fdp": "60 h / 168 h; 190 h / 672 h",
    "rest_30h_in_168h": True,
    "cabin_weekly_24h_off": True,
    "note": "Crews start each single-day scenario rested; multi-day cumulative tracking is not modelled.",
}

# 14 CFR Part 117 Table A — Maximum Flight Time Limits for Unaugmented Operations (minutes),
# indexed by acclimated local report hour band start.
#   0000–0459 -> 8.0 h (480 min)
#   0500–1959 -> 9.0 h (540 min)
#   2000–2359 -> 8.0 h (480 min)
TABLE_A: Mapping[int, int] = {
    0: 480,
    5: 540,
    20: 480,
}

# 14 CFR Part 117 Table B — Maximum Flight Duty Period (FDP) for Unaugmented Lineholders
# (minutes), indexed by acclimated local report hour band start, tuple for 1..7+ segments.
TABLE_B: Mapping[int, tuple[int, ...]] = {
    0: (540, 540, 540, 540, 540, 540, 540),    # 0000–0359: 9.0 h for 1–7+
    4: (600, 600, 600, 600, 540, 540, 540),    # 0400–0459: 10/10/10/10/9/9/9 h
    5: (720, 720, 720, 720, 690, 660, 630),    # 0500–0559: 12/12/12/12/11.5/11/10.5 h
    6: (780, 780, 720, 720, 690, 660, 630),    # 0600–0659: 13/13/12/12/11.5/11/10.5 h
    7: (840, 840, 780, 780, 750, 720, 690),    # 0700–1159: 14/14/13/13/12.5/12/11.5 h
    12: (780, 780, 780, 780, 750, 720, 690),   # 1200–1259: 13/13/13/13/12.5/12/11.5 h
    13: (720, 720, 720, 720, 690, 660, 630),   # 1300–1659: 12/12/12/12/11.5/11/10.5 h
    17: (720, 720, 660, 660, 600, 540, 540),   # 1700–2159: 12/12/11/11/10/9/9 h
    22: (660, 660, 600, 600, 540, 540, 540),   # 2200–2259: 11/11/10/10/9/9/9 h
    23: (600, 600, 600, 540, 540, 540, 540),   # 2300–2359: 10/10/10/9/9/9/9 h
}

# Duty, extension, rest, and reserve constants (in minutes, matching upstream programs/crews.py)
EXTENSION: int = 120        # 2.0 h pre-takeoff FDP extension (14 CFR 117.19)
REST: int = 600             # 10.0 h minimum pilot rest (14 CFR 117.25(e))
CABIN_REST: int = 600       # 10.0 h minimum flight-attendant rest (14 CFR 121.467(b)(2))
CABIN_DUTY: int = 840       # 14.0 h maximum scheduled FA duty period (14 CFR 121.467(b)(1))
SHORT_PLUS: int = 240       # +4 h added to Table B FDP for short-call RAP+FDP cap (117.21(c))
SHORT_MAX: int = 960        # 16 h absolute cap on RAP + FDP (117.21(c))
REPORT: int = 60            # 60 min report before first scheduled departure
BRIEF: int = 45             # 45 min earliest departure after report
DEBRIEF: int = 15           # 15 min release after block-in
CONNECT: int = 20           # 20 min minimum crew connection between legs
RAP: int = 720              # 12 h reserve availability period (pilots & FAs)
STANDBY: int = 360          # 6 h airport standby shift duration

# Fleet type-group mapping, crew sizing, and marginal pay rates (pax-min / crew-min)
PILOTS: int = 2
KINDS: tuple[str, str] = ("pilot", "cabin")
GROUPS: tuple[str, ...] = ("A32X", "A220", "E190")
TYPE_GROUP: Mapping[str, str] = {
    "A320": "A32X",
    "A321": "A32X",
    "A321P": "A32X",
    "A220": "A220",
    "E190": "E190",
}
TEAM_BY_GROUP: Mapping[str, int] = {
    "A32X": 4,
    "A220": 3,
    "E190": 2,
}
PILOT_RATE: Mapping[str, float] = {
    "A32X": 23.058,
    "A220": 22.356,
    "E190": 22.356,
}
CABIN_RATE: float = 1.88
DEFAULT_SHORT_CALL_LEAD_MIN: int = 120


def band(table: Mapping[int, _T], hour: int) -> _T:
    """Return the band value for local acclimated ``hour`` (0–23)."""
    h_mod = int(hour) % 24
    key = max(h for h in table if h <= h_mod)
    return table[key]


def fdp(hour: int, segments: int) -> int:
    """Return Table B maximum FDP (minutes) for report local ``hour`` and ``segments``."""
    idx = min(max(int(segments), 1), 7) - 1
    return band(TABLE_B, hour)[idx]


def flight_time(hour: int) -> int:
    """Return Table A maximum unaugmented flight time (minutes) for report local ``hour``."""
    return band(TABLE_A, hour)


def pilot_limit(
    report: int,
    hour: int,
    segments: int,
    rap: int | None = None,
    extend: bool = True,
) -> int:
    """Return the latest block-in minute expected at takeoff for the ``segments``-th leg.

    Applies FAR 117 Table B from ``report``, capped by ``rap + min(Table B + 4 h, 16 h)``
    under 14 CFR 117.21(c) for short-call reserves, plus the 14 CFR 117.19 2-hour
    extension when ``extend=True``.
    """
    limit_fdp = fdp(hour, segments)
    end = int(report) + limit_fdp
    if rap is not None:
        end = min(end, int(rap) + min(limit_fdp + SHORT_PLUS, SHORT_MAX))
    return end + (EXTENSION if extend else 0)


def pilot_fits(
    report: int,
    hour: int,
    flown: int,
    minutes: int,
    dep: int,
    sched_block: int,
    rap: int | None = None,
    extend: bool = True,
) -> bool:
    """Return True iff an unaugmented pilot crew may legally take off on the next leg.

    Checks both:
    1. Table B FDP (+ optional 117.21(c) RAP cap + optional 117.19 2 h extension):
       ``dep + sched_block <= pilot_limit(report, hour, flown + 1, rap, extend)``
    2. Table A flight time:
       ``minutes + sched_block <= flight_time(hour)``
    """
    return (
        int(dep) + int(sched_block) <= pilot_limit(report, hour, int(flown) + 1, rap, extend)
        and int(minutes) + int(sched_block) <= flight_time(hour)
    )


def cabin_fits(report: int, dep: int, sched_block: int, own: bool = False) -> bool:
    """Return True iff a flight-attendant crew may legally operate or deadhead a leg.

    Under 14 CFR 121.467(b)(1), expected release ``dep + sched_block + DEBRIEF`` must be
    within ``CABIN_DUTY`` (14 h = 840 min) of ``report``, unless ``own=True`` (the leg
    belongs to the team's own originally scheduled trip delayed by circumstances beyond
    the carrier's control under 14 CFR 121.467(b)(14)).
    """
    return bool(own) or (int(dep) + int(sched_block) + DEBRIEF - int(report) <= CABIN_DUTY)


def rest_required(kind: str) -> int:
    """Minimum consecutive rest (minutes) required between duty periods."""
    return REST if kind == "pilot" else CABIN_REST


def on_hour(minute: int) -> int:
    """Round ``minute`` upward to the next whole hour."""
    return -(-int(minute) // 60) * 60


def required_pilots(seats: int = 100) -> int:
    """Minimum flight-deck crew size (2 pilots for Part 121 narrowbody operations)."""
    _ = seats
    return PILOTS


def required_flight_attendants(seats: int) -> int:
    """Minimum cabin crew count per 14 CFR 121.391(a).

    - 0 FAs for <= 9 seats
    - 1 FA for 10–50 seats
    - 2 FAs for 51–100 seats
    - ``2 + ceil((seats - 100) / 50)`` above 100 seats
    """
    n = int(seats)
    if n <= 9:
        return 0
    if n <= 50:
        return 1
    if n <= 100:
        return 2
    return 2 + math.ceil((n - 100) / 50)


def crew_size(kind: str, *, seats: int | None = None, group: str | None = None) -> int:
    """Return crew headcount for ``kind`` ('pilot' or 'cabin') from seats or fleet group."""
    if kind == "pilot":
        return PILOTS
    if seats is not None:
        return required_flight_attendants(seats)
    if group is not None:
        g = TYPE_GROUP.get(group, group)
        if g in TEAM_BY_GROUP:
            return TEAM_BY_GROUP[g]
    return 2


def deadhead_rate(kind: str, group: str = "A32X", *, seats: int | None = None) -> float:
    """Marginal crew deadhead pay rate in passenger-minutes per block minute."""
    g = TYPE_GROUP.get(group, group)
    if kind == "pilot":
        return PILOT_RATE.get(g, PILOT_RATE["A32X"])
    return CABIN_RATE * crew_size("cabin", seats=seats, group=g)


@dataclass(frozen=True)
class CrewUnit:
    """Mutable-via-replace state of a pilot pair or cabin team during a single-day recovery.

    ``reserve`` is ``""`` (lineholder), ``"short"`` (short-call reserve with ``rap`` and
    ``until``), or ``"standby"`` (airport standby on duty from ``report`` until ``until``).
    """

    id: str
    kind: str  # "pilot" | "cabin"
    group: str = "A32X"
    size: int = 2
    home: str = ""
    station: str = ""
    ready: int = 0
    report: int | None = 0
    hour: int | None = 6
    flown: int = 0
    minutes: int = 0
    landed: int | None = None
    trip: tuple[str, ...] = ()
    deadheads: tuple[str, ...] = ()
    reserve: str = ""
    rap: int | None = None
    until: int | None = None
    lead: int = DEFAULT_SHORT_CALL_LEAD_MIN
    period: int = 1
    moved: bool = False

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrewUnit:
        kind = str(data.get("kind") or "pilot").strip().lower()
        group = TYPE_GROUP.get(str(data.get("group") or "A32X"), str(data.get("group") or "A32X"))
        seats = data.get("seats")
        default_size = crew_size(kind, seats=int(seats) if seats is not None else None, group=group)
        report_raw = data.get("report")
        report = None if report_raw is None else int(report_raw)
        hour_raw = data.get("hour")
        if hour_raw is not None:
            hour: int | None = int(hour_raw) % 24
        elif report is not None:
            hour = (report // 60) % 24
        else:
            hour = None
        reserve = str(data.get("reserve") or "").strip().lower()
        rap_raw = data.get("rap")
        rap = None if rap_raw is None else int(rap_raw)
        until_raw = data.get("until")
        if until_raw is not None:
            until: int | None = int(until_raw)
        elif reserve == "short" and rap is not None:
            until = rap + RAP
        elif reserve == "standby" and report is not None:
            until = report + STANDBY
        else:
            until = None
        lead_val = int(data.get("lead", DEFAULT_SHORT_CALL_LEAD_MIN))
        ready_raw = data.get("ready")
        if ready_raw is not None:
            ready = int(ready_raw)
        elif reserve == "standby" and report is not None:
            ready = report + BRIEF
        elif reserve == "short" and rap is not None and report is None:
            ready = on_hour(rap + lead_val) + BRIEF
        else:
            ready = 0
        landed_raw = data.get("landed")
        landed = None if landed_raw is None else int(landed_raw)
        return cls(
            id=str(data["id"]),
            kind=kind,
            group=group,
            size=int(data.get("size", default_size)),
            home=str(data.get("home") or data.get("station") or ""),
            station=str(data.get("station") or data.get("home") or ""),
            ready=ready,
            report=report,
            hour=hour,
            flown=int(data.get("flown", 0)),
            minutes=int(data.get("minutes", 0)),
            landed=landed,
            trip=tuple(str(fid) for fid in (data.get("trip") or ())),
            deadheads=tuple(str(fid) for fid in (data.get("deadheads") or ())),
            reserve=reserve,
            rap=rap,
            until=until,
            lead=lead_val,
            period=int(data.get("period", 1)),
            moved=bool(data.get("moved", landed is not None)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "group": self.group,
            "size": self.size,
            "home": self.home,
            "station": self.station,
            "ready": self.ready,
            "report": self.report,
            "hour": self.hour,
            "flown": self.flown,
            "minutes": self.minutes,
            "landed": self.landed,
            "trip": list(self.trip),
            "deadheads": list(self.deadheads),
            "reserve": self.reserve,
            "rap": self.rap,
            "until": self.until,
            "lead": self.lead,
            "period": self.period,
            "moved": self.moved,
        }

    def release_minute(self, start_min: int = 0) -> int | None:
        """Return when the current duty period releases if the unit flies no more."""
        if self.landed is not None:
            return self.landed + DEBRIEF
        if self.reserve == "standby" and not self.moved and self.until is not None:
            return self.until
        if self.report is None:
            return None
        return max(self.report, int(start_min))


def standby_expired(unit: CrewUnit, dep_min: int) -> bool:
    """Return True if an unused airport-standby reserve's shift has already ended."""
    return (
        unit.reserve == "standby"
        and not unit.moved
        and unit.until is not None
        and int(dep_min) > unit.until
    )


def can_call_short_reserve(
    unit: CrewUnit,
    *,
    dep_min: int,
    call_min: int | None = None,
    report_min: int | None = None,
    start_min: int = 0,
) -> tuple[bool, int | None, str]:
    """Check whether an uncalled short-call reserve may be called for a leg at ``dep_min``.

    Returns ``(ok, report_minute, reason)``.
    """
    if unit.reserve != "short":
        return False, None, "not_short_call_reserve"
    if unit.report is not None:
        return False, None, "reserve_already_reported"
    rap = unit.rap if unit.rap is not None else 0
    until = unit.until if unit.until is not None else rap + RAP
    earliest_call = max(rap, int(start_min), int(call_min) if call_min is not None else rap)
    earliest_report = on_hour(earliest_call + unit.lead)
    chosen_report = (
        int(report_min)
        if report_min is not None
        else ((int(dep_min) - BRIEF) // 60) * 60
    )
    if chosen_report % 60 != 0:
        return False, None, "short_call_report_not_on_hour"
    if chosen_report < earliest_report:
        return False, None, "short_call_insufficient_lead"
    if chosen_report - unit.lead > until:
        return False, None, "short_call_after_rap_end"
    if chosen_report + BRIEF > int(dep_min):
        return False, None, "short_call_briefing_window"
    return True, chosen_report, "ok"


def can_start_second_period(
    unit: CrewUnit,
    *,
    dep_min: int,
    start_min: int = 0,
    report_min: int | None = None,
) -> tuple[bool, int | None, str]:
    """Check whether ``unit`` has completed required rest (10 h) to start duty period 2."""
    if unit.period != 1:
        return False, None, "already_in_second_period"
    release = unit.release_minute(start_min)
    if release is None:
        return False, None, "no_prior_duty_release"
    chosen_report = (
        int(report_min)
        if report_min is not None
        else ((int(dep_min) - BRIEF) // 60) * 60
    )
    if chosen_report % 60 != 0:
        return False, None, "rest_report_not_on_hour"
    min_report = release + rest_required(unit.kind)
    if chosen_report < min_report:
        return False, None, "insufficient_rest"
    if chosen_report + BRIEF > int(dep_min):
        return False, None, "rest_briefing_window"
    return True, chosen_report, "ok"


def _fits_operating(
    unit: CrewUnit,
    *,
    report: int,
    hour: int,
    flown: int,
    minutes: int,
    dep_min: int,
    sched_block: int,
    own: bool,
    rap: int | None,
    extend: bool,
) -> tuple[bool, str]:
    if unit.kind == "pilot":
        if int(minutes) + int(sched_block) > flight_time(hour):
            return False, "far117_table_a_flight_time"
        if int(dep_min) + int(sched_block) > pilot_limit(report, hour, flown + 1, rap, extend):
            return False, "far117_table_b_fdp"
        return True, "ok"
    if not cabin_fits(report, dep_min, sched_block, own=own):
        return False, "far121_467b_cabin_duty"
    return True, "ok"


def check_crew_leg(
    unit: CrewUnit,
    *,
    flight_id: str,
    orig: str = "",
    dep_min: int,
    sched_block: int,
    is_deadhead: bool = False,
    extend: bool = True,
    local_offset_min: int = 0,
    call_min: int | None = None,
    start_min: int = 0,
    family: str | None = None,
) -> dict[str, Any]:
    """Evaluate legality of assigning ``unit`` to operate or deadhead on a flight leg.

    Deadheads (14 CFR 117.3 / 121.467(b)):
    - Count as duty (not rest), do NOT increment pilot flight segments or flight time.
    - Cabin deadheads must still satisfy the 14-h scheduled duty window unless part of the
      team's own planned deadhead in period 1 or started after 10-h rest.
    """
    dep = int(dep_min)
    block = int(sched_block)
    if family:
        req_group = TYPE_GROUP.get(family, family)
        if unit.group and req_group != unit.group:
            return {
                "legal": False,
                "reason": "type_group_mismatch",
                "mode": "illegal",
                "new_report": unit.report,
                "new_hour": unit.hour,
                "new_period": unit.period,
                "new_rap": unit.rap,
            }
    if orig and unit.station and unit.station != orig:
        return {
            "legal": False,
            "reason": "station_mismatch",
            "mode": "illegal",
            "new_report": unit.report,
            "new_hour": unit.hour,
            "new_period": unit.period,
            "new_rap": unit.rap,
        }
    if dep < unit.ready:
        return {
            "legal": False,
            "reason": "crew_not_ready",
            "mode": "illegal",
            "new_report": unit.report,
            "new_hour": unit.hour,
            "new_period": unit.period,
            "new_rap": unit.rap,
        }

    # Uncalled short-call reserve: must be called before RAP end with lead + BRIEF.
    if unit.reserve == "short" and unit.report is None:
        ok, rep, reason = can_call_short_reserve(
            unit, dep_min=dep, call_min=call_min, start_min=start_min
        )
        if not ok or rep is None:
            return {
                "legal": False,
                "reason": reason,
                "mode": "illegal",
                "new_report": None,
                "new_hour": None,
                "new_period": unit.period,
                "new_rap": unit.rap,
            }
        rep_hour = ((rep + int(local_offset_min)) // 60) % 24
        if is_deadhead:
            if unit.kind == "cabin" and not cabin_fits(rep, dep, block, own=False):
                return {
                    "legal": False,
                    "reason": "far121_467b_cabin_duty",
                    "mode": "illegal",
                    "new_report": None,
                    "new_hour": None,
                    "new_period": unit.period,
                    "new_rap": unit.rap,
                }
            return {
                "legal": True,
                "reason": "ok",
                "mode": "report",
                "new_report": rep,
                "new_hour": rep_hour,
                "new_period": unit.period,
                "new_rap": unit.rap,
            }
        fits, fit_reason = _fits_operating(
            unit,
            report=rep,
            hour=rep_hour,
            flown=0,
            minutes=0,
            dep_min=dep,
            sched_block=block,
            own=False,
            rap=unit.rap,
            extend=extend,
        )
        return {
            "legal": fits,
            "reason": fit_reason,
            "mode": "report" if fits else "illegal",
            "new_report": rep if fits else None,
            "new_hour": rep_hour if fits else None,
            "new_period": unit.period,
            "new_rap": unit.rap,
        }

    # Active duty period check
    if unit.report is not None:
        cur_hour = (
            unit.hour
            if unit.hour is not None
            else ((unit.report + int(local_offset_min)) // 60) % 24
        )
        if standby_expired(unit, dep):
            cur_ok, cur_reason = False, "standby_shift_expired"
        elif is_deadhead:
            own_dh = unit.period == 1 and str(flight_id) in unit.deadheads
            if unit.kind == "pilot" or cabin_fits(unit.report, dep, block, own=own_dh):
                cur_ok, cur_reason = True, "ok"
            else:
                cur_ok, cur_reason = False, "far121_467b_cabin_duty"
        else:
            own_leg = unit.period == 1 and str(flight_id) in unit.trip
            cur_ok, cur_reason = _fits_operating(
                unit,
                report=unit.report,
                hour=cur_hour,
                flown=unit.flown,
                minutes=unit.minutes,
                dep_min=dep,
                sched_block=block,
                own=own_leg,
                rap=unit.rap if unit.reserve == "short" else None,
                extend=extend,
            )
        if cur_ok:
            return {
                "legal": True,
                "reason": "ok",
                "mode": "deadhead" if is_deadhead else "on",
                "new_report": unit.report,
                "new_hour": cur_hour,
                "new_period": unit.period,
                "new_rap": unit.rap,
            }

        # Try starting duty period 2 if >= 10 h rest has elapsed since release.
        rest_ok, rest_rep, _ = can_start_second_period(unit, dep_min=dep, start_min=start_min)
        if rest_ok and rest_rep is not None:
            rest_hour = ((rest_rep + int(local_offset_min)) // 60) % 24
            if is_deadhead:
                if unit.kind == "pilot" or cabin_fits(rest_rep, dep, block, own=False):
                    return {
                        "legal": True,
                        "reason": "ok",
                        "mode": "rest",
                        "new_report": rest_rep,
                        "new_hour": rest_hour,
                        "new_period": 2,
                        "new_rap": None,
                    }
            else:
                p2_ok, p2_reason = _fits_operating(
                    unit,
                    report=rest_rep,
                    hour=rest_hour,
                    flown=0,
                    minutes=0,
                    dep_min=dep,
                    sched_block=block,
                    own=False,
                    rap=None,
                    extend=extend,
                )
                if p2_ok:
                    return {
                        "legal": True,
                        "reason": "ok",
                        "mode": "rest",
                        "new_report": rest_rep,
                        "new_hour": rest_hour,
                        "new_period": 2,
                        "new_rap": None,
                    }
                cur_reason = p2_reason

        return {
            "legal": False,
            "reason": cur_reason,
            "mode": "illegal",
            "new_report": unit.report,
            "new_hour": cur_hour,
            "new_period": unit.period,
            "new_rap": unit.rap,
        }

    return {
        "legal": False,
        "reason": "crew_not_reported",
        "mode": "illegal",
        "new_report": None,
        "new_hour": None,
        "new_period": unit.period,
        "new_rap": unit.rap,
    }


def advance_crew_state(
    unit: CrewUnit,
    *,
    dest: str,
    dep_min: int,
    arr_min: int,
    is_deadhead: bool = False,
    check_result: Mapping[str, Any] | None = None,
) -> CrewUnit:
    """Return updated ``CrewUnit`` after completing an operating or deadhead leg.

    Operating leg increments ``flown`` by 1 and ``minutes`` by actual block ``arr_min - dep_min``.
    Deadhead leg leaves ``flown`` and ``minutes`` unchanged (duty, not segment / flight time),
    while updating ``station``, ``landed``, ``ready = arr_min + CONNECT``, and ``moved = True``.
    """
    dep = int(dep_min)
    arr = int(arr_min)
    mode = str((check_result or {}).get("mode") or ("deadhead" if is_deadhead else "on"))
    report = (
        check_result["new_report"]
        if check_result is not None and "new_report" in check_result
        else unit.report
    )
    hour = (
        check_result["new_hour"]
        if check_result is not None and "new_hour" in check_result
        else unit.hour
    )
    period = (
        int(check_result["new_period"])
        if check_result is not None and "new_period" in check_result
        else unit.period
    )
    rap = (
        check_result["new_rap"]
        if check_result is not None and "new_rap" in check_result
        else unit.rap
    )
    if mode in ("report", "rest"):
        flown_base = 0
        minutes_base = 0
    else:
        flown_base = unit.flown
        minutes_base = unit.minutes

    if is_deadhead:
        new_flown = flown_base
        new_minutes = minutes_base
    else:
        new_flown = flown_base + 1
        new_minutes = minutes_base + max(0, arr - dep)

    return replace(
        unit,
        station=dest or unit.station,
        ready=arr + CONNECT,
        report=report,
        hour=hour,
        flown=new_flown,
        minutes=new_minutes,
        landed=arr,
        period=period,
        rap=rap,
        moved=True,
    )


__all__ = [
    "BRIEF",
    "CABIN_DUTY",
    "CABIN_RATE",
    "CABIN_REST",
    "CONNECT",
    "CUMULATIVE_LIMITS_NOT_MODELLED",
    "DEBRIEF",
    "DEFAULT_SHORT_CALL_LEAD_MIN",
    "EXTENSION",
    "FAR117_CUMULATIVE_LIMITS_NOT_MODELLED",
    "GROUPS",
    "KINDS",
    "PILOTS",
    "PILOT_RATE",
    "RAP",
    "REPORT",
    "REST",
    "SHORT_MAX",
    "SHORT_PLUS",
    "STANDBY",
    "TABLE_A",
    "TABLE_B",
    "TEAM_BY_GROUP",
    "TYPE_GROUP",
    "CrewUnit",
    "advance_crew_state",
    "band",
    "cabin_fits",
    "can_call_short_reserve",
    "can_start_second_period",
    "check_crew_leg",
    "crew_size",
    "deadhead_rate",
    "far117_cumulative_limits_not_modelled",
    "fdp",
    "flight_time",
    "on_hour",
    "pilot_fits",
    "pilot_limit",
    "required_flight_attendants",
    "required_pilots",
    "rest_required",
    "standby_expired",
]
