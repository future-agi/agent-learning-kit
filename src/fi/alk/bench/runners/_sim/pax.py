"""AirOps passenger itineraries, carrier-only rebooking, and final-destination delay costing.

Pure stdlib (zero third-party imports at serve time — X-8).

Operational rules modelled (cited as operational facts; zero carrier legal prose
redistributed):
- Domestic itineraries have 1 leg (nonstop) or 2 legs through one connecting hub in
  ``CONNECT = ("JFK", "BOS", "FLL", "MCO", "SJU")``, with connection time in
  ``[mct(hub), DWELL]`` where ``MCT`` is 45 min at JFK/BOS and 40 min elsewhere,
  and ``DWELL = 360`` min.
- Disrupted passengers (cancelled leg or missed connection when inbound lands later
  than outbound departure minus ``mct(hub)``) are rebooked first-come, first-served
  onto same-carrier flights only (no interline), prioritizing earliest scheduled arrival
  at the final destination.
- Under U.S. DOT 14 CFR 260.2 (public domain, 17 U.S.C. § 105), a departure 3 hours
  (``EARLIER = 180`` min) or more earlier than booked is a significant change that a
  passenger may decline; such flights are taken only as a last resort after same-day
  and ``DAYS = 5`` following-day seats are exhausted, before refunding.
- Passengers with no seat on the same day or within the next ``DAYS = 5`` days (nor a
  last-resort earlier same-day flight) receive a full fare refund at the disruption time.
- Passenger delay is measured at the final destination (not per leg). For refunded
  passengers, delay is the wait time from booked first departure until refund.
- When passenger mode is active, each cancelled flight's booked passenger incurs
  ``REFUND = 66`` pax-min refund exposure (replacing v1's flat ``K_CANCEL = 523``) plus
  ``NOTICE = 120`` min late-notice penalty for cancellations decided within 2 hours of
  scheduled departure, plus real final-destination delay, overnight lodging, and
  refunded fares priced at ``DOLLARS_PER_PAX_MINUTE = 1.07``.
- Storm-day weather/ATC disruptions are force majeure: no statutory meal/hotel/cash
  compensation is added beyond GSA lodging proxy for overnight stranding.
"""

from __future__ import annotations

import heapq
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# Connecting hubs, minimum connection times (minutes), dwell, and rebooking horizon
CONNECT: tuple[str, ...] = ("JFK", "BOS", "FLL", "MCO", "SJU")
MCT: Mapping[str, int] = {"JFK": 45, "BOS": 45}
MCT_ELSEWHERE: int = 40
DWELL: int = 360        # 6 h maximum scheduled connection dwell
EARLIER: int = 180      # 3 h significant-earlier-departure threshold (14 CFR 260.2)
DAYS: int = 5           # 5-day rebooking window before full refund

# Cost constants in passenger-minutes (FAA 2025 value of time = $1.07 / pax-min)
REFUND: int = 66                # Refund-exposure component per cancelled passenger (replaces K_CANCEL=523)
NOTICE: int = 120               # Late-notice cutoff before scheduled departure (minutes)
DOLLARS_PER_PAX_MINUTE: float = 1.07
DEFAULT_FARE_PAX_MIN: float = 220.0
DEFAULT_LODGING_PAX_MIN: float = 160.0

# FAA Table 4-7 operating cost rates (pax-min per aircraft-minute, 2025 dollars)
FAA_YE_JUNE_2023: Mapping[str, Mapping[str, int]] = {
    "165k lb or more": {"fuel_oil": 2663, "maintenance": 954, "crew": 1378, "fixed": 656, "total": 5650},
    "under 165k lb": {"fuel_oil": 2322, "maintenance": 1004, "crew": 1336, "fixed": 587, "total": 5248},
}
CPI_2025: float = 321.943
CPI_YE_JUNE_2023: float = 299.685
MTOW_CLASS: Mapping[str, str] = {
    "A320": "165k lb or more",
    "A321": "165k lb or more",
    "A321P": "165k lb or more",
    "A220": "under 165k lb",
    "E190": "under 165k lb",
}

FLEW, REBOOKED, STRANDED, REFUNDED = "flew", "rebooked", "stranded", "refunded"


def mct(station: str) -> int:
    """Return minimum connection time (minutes) at ``station`` (45 at JFK/BOS, 40 elsewhere)."""
    return MCT.get(str(station).upper(), MCT_ELSEWHERE)


def late_notice_minutes(sched_dep: int, decided_min: int) -> int:
    """Return minutes a cancellation decided at ``decided_min`` came past the ``NOTICE`` line."""
    return max(0, int(decided_min) - (int(sched_dep) - NOTICE))


def dollars_to_pax_minutes(usd: float) -> float:
    """Convert 2025 USD to passenger-minutes at ``DOLLARS_PER_PAX_MINUTE = 1.07``."""
    return float(usd) / DOLLARS_PER_PAX_MINUTE


def pax_minutes_to_dollars(pax_minutes: float) -> float:
    """Convert passenger-minutes to 2025 USD at ``DOLLARS_PER_PAX_MINUTE = 1.07``."""
    return float(pax_minutes) * DOLLARS_PER_PAX_MINUTE


@dataclass(frozen=True)
class AircraftRates:
    """Operating cost rates in pax-minutes per aircraft-minute."""

    gate: int
    block: int
    saved: int


def _per_minute(dollars_per_block_hour: float) -> int:
    return round(dollars_per_block_hour / 60.0 * CPI_2025 / CPI_YE_JUNE_2023 / DOLLARS_PER_PAX_MINUTE)


RATES: Mapping[str, AircraftRates] = {
    family: AircraftRates(
        gate=_per_minute(FAA_YE_JUNE_2023[mtow]["crew"] + FAA_YE_JUNE_2023[mtow]["fixed"]),
        block=_per_minute(FAA_YE_JUNE_2023[mtow]["total"]),
        saved=_per_minute(FAA_YE_JUNE_2023[mtow]["fuel_oil"] + FAA_YE_JUNE_2023[mtow]["maintenance"]),
    )
    for family, mtow in MTOW_CLASS.items()
}


@dataclass(frozen=True)
class PaxFlight:
    """Flight metadata needed for passenger itinerary booking and rebooking."""

    id: str
    orig: str
    dest: str
    sched_dep: int
    sched_arr: int
    pax: int
    seats: int
    family: str = "A320"

    @property
    def sched_block(self) -> int:
        return max(0, self.sched_arr - self.sched_dep)


@dataclass(frozen=True)
class PaxRun:
    """Observed execution outcome of one flight for the passenger pass."""

    flight_id: str
    flown: bool
    dep: int | None
    arr: int | None
    decided: int
    seats: int | None = None
    riders: int = 0


@dataclass(frozen=True)
class Group:
    """A passenger booking group sharing a 1-leg or 2-leg itinerary."""

    id: int
    legs: tuple[str, ...]
    pax: int

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | list[Any]) -> Group:
        if isinstance(data, list):
            return cls(int(data[0]), tuple(str(x) for x in data[1]), int(data[2]))
        return cls(
            id=int(data["id"]),
            legs=tuple(str(x) for x in data["legs"]),
            pax=int(data["pax"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "legs": list(self.legs), "pax": self.pax}


@dataclass(frozen=True)
class LaterSeat:
    """A carrier flight on a following day (``day`` in 1..DAYS) available for rebooking."""

    flight: str
    orig: str
    dest: str
    dep: int
    arr: int
    free: int
    day: int = 1
    booked: int = 0

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | list[Any]) -> LaterSeat:
        if isinstance(data, list):
            return cls(
                flight=str(data[0]),
                orig=str(data[1]),
                dest=str(data[2]),
                dep=int(data[3]),
                arr=int(data[4]),
                free=int(data[5]),
                day=int(data[6]) if len(data) > 6 else 1,
                booked=int(data[7]) if len(data) > 7 else 0,
            )
        return cls(
            flight=str(data["flight"]),
            orig=str(data["orig"]),
            dest=str(data["dest"]),
            dep=int(data["dep"]),
            arr=int(data["arr"]),
            free=int(data["free"]),
            day=int(data.get("day", 1)),
            booked=int(data.get("booked", 0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "flight": self.flight,
            "orig": self.orig,
            "dest": self.dest,
            "dep": self.dep,
            "arr": self.arr,
            "free": self.free,
            "day": self.day,
            "booked": self.booked,
        }


@dataclass(frozen=True)
class Passengers:
    """Full passenger booking manifest for an AirOps day."""

    groups: tuple[Group, ...]
    later: tuple[LaterSeat, ...] = ()
    fare: float = DEFAULT_FARE_PAX_MIN
    lodging_by_station: Mapping[str, float] | None = None
    source: str = ""

    def booked(self) -> Counter[str]:
        out: Counter[str] = Counter()
        for g in self.groups:
            for fid in g.legs:
                out[fid] += g.pax
        return out

    def lodging_for(self, station: str | None) -> float:
        if self.lodging_by_station and station and station in self.lodging_by_station:
            return float(self.lodging_by_station[station])
        return DEFAULT_LODGING_PAX_MIN

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Passengers:
        groups = tuple(Group.from_dict(g) for g in (data.get("groups") or ()))
        later = tuple(LaterSeat.from_dict(s) for s in (data.get("later") or ()))
        lodging_raw = data.get("lodging_by_station")
        lodging_map = (
            {str(k): float(v) for k, v in lodging_raw.items()}
            if isinstance(lodging_raw, Mapping)
            else None
        )
        return cls(
            groups=groups,
            later=later,
            fare=float(data.get("fare", DEFAULT_FARE_PAX_MIN)),
            lodging_by_station=lodging_map,
            source=str(data.get("source") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "fare": self.fare,
            "groups": [g.to_dict() for g in self.groups],
            "later": [s.to_dict() for s in self.later],
        }
        if self.lodging_by_station:
            out["lodging_by_station"] = dict(self.lodging_by_station)
        return out


@dataclass(frozen=True)
class Part:
    """Terminal outcome for a subset of a passenger group."""

    group: int
    pax: int
    kind: str
    legs: tuple[str, ...]
    arr: int
    delay: int
    at: str | None
    nights: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "group": self.group,
            "pax": self.pax,
            "kind": self.kind,
            "legs": list(self.legs),
            "arr": self.arr,
            "delay": self.delay,
            "at": self.at,
            "nights": self.nights,
        }


@dataclass(frozen=True)
class PaxDay:
    """Aggregated outcome of running all passengers through a completed flight schedule."""

    parts: tuple[Part, ...]
    events: tuple[dict[str, Any], ...]
    delay: int
    lodging: int
    fare: int

    def outcomes(self) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for p in self.parts:
            counts[p.kind] += p.pax
        return {k: counts[k] for k in (FLEW, REBOOKED, STRANDED, REFUNDED)}

    def misconnected(self) -> int:
        return sum(int(e["pax"]) for e in self.events if e.get("kind") == "misconnect")

    def to_dict(self) -> dict[str, Any]:
        return {
            "delay": self.delay,
            "lodging": self.lodging,
            "fare": self.fare,
            "outcomes": self.outcomes(),
            "misconnected": self.misconnected(),
            "parts": [p.to_dict() for p in self.parts],
            "events": list(self.events),
        }


def split_largest_remainder(n: int, weights: Mapping[Any, float]) -> dict[Any, int]:
    """Allocate integer ``n`` across keys by largest remainder (ties to smaller key)."""
    total = sum(weights.values())
    if n <= 0 or total <= 0:
        return {}
    shares = {k: n * w / total for k, w in weights.items()}
    out = {k: int(s) for k, s in shares.items()}
    rem = n - sum(out.values())
    for k in sorted(shares, key=lambda key: (int(shares[key]) - shares[key], str(key)))[:rem]:
        out[k] += 1
    return {k: v for k, v in out.items() if v > 0}


def allot_connections(
    n: int,
    weights: Mapping[tuple[str, str], float],
    left: dict[str, int],
) -> Counter[tuple[str, str]]:
    """Allocate up to ``n`` connecting passengers over ``(inbound, outbound)`` flight pairs."""
    out: Counter[tuple[str, str]] = Counter()
    remaining = int(n)
    while remaining > 0:
        live = {
            pair: w
            for pair, w in weights.items()
            if w > 0 and left.get(pair[0], 0) > 0 and left.get(pair[1], 0) > 0
        }
        if not live:
            break
        got = 0
        for pair, k in sorted(split_largest_remainder(remaining, live).items()):
            take = min(k, left[pair[0]], left[pair[1]])
            if take <= 0:
                continue
            left[pair[0]] -= take
            left[pair[1]] -= take
            out[pair] += take
            got += take
        if got <= 0:
            break
        remaining -= got
    return out


def book_itineraries(
    flights: Iterable[PaxFlight],
    *,
    transfer_shares: Mapping[tuple[str, str], Mapping[str, float]] | None = None,
    default_transfer_share: float = 0.0,
    later: Iterable[LaterSeat] = (),
    fare: float = DEFAULT_FARE_PAX_MIN,
    lodging_by_station: Mapping[str, float] | None = None,
    source: str = "booked",
) -> Passengers:
    """Deterministically book 1-leg nonstop and 2-leg one-connection passenger groups."""
    flight_list = sorted(flights, key=lambda f: (f.sched_dep, f.id))
    left: dict[str, int] = {f.id: int(f.pax) for f in flight_list}
    inbound: dict[str, list[PaxFlight]] = defaultdict(list)
    outbound: dict[tuple[str, str], list[PaxFlight]] = defaultdict(list)
    for f in flight_list:
        if f.dest in CONNECT:
            inbound[f.dest].append(f)
        if f.orig in CONNECT:
            outbound[(f.orig, f.dest)].append(f)

    shares_map: dict[tuple[str, str], Mapping[str, float]] = (
        dict(transfer_shares)
        if transfer_shares is not None
        else (
            {(h, d): {"*": default_transfer_share} for (h, d) in outbound}
            if default_transfer_share > 0.0
            else {}
        )
    )

    pairs: Counter[tuple[str, str]] = Counter()
    for (hub, dest), outs in sorted(outbound.items()):
        by_orig = {o: v for o, v in shares_map.get((hub, dest), {}).items() if o != dest and v > 0}
        if not by_orig:
            continue
        load = sum(f.pax for f in outs)
        total_transfers = round(min(1.0, sum(by_orig.values())) * load)
        for orig, n in sorted(split_largest_remainder(total_transfers, by_orig).items()):
            ins = [f for f in inbound[hub] if (f.orig == orig if orig != "*" else f.orig != dest)]
            weights: dict[tuple[str, str], float] = {}
            for inb in ins:
                for outb in outs:
                    gap = outb.sched_dep - inb.sched_arr
                    if mct(hub) <= gap <= DWELL:
                        weights[(inb.id, outb.id)] = float(inb.pax if orig == "*" else 1.0)
            pairs.update(allot_connections(n, weights, left))

    legs_rows: list[tuple[tuple[str, ...], int]] = [
        (pair, n) for pair, n in pairs.items() if n > 0
    ] + [((fid,), n) for fid, n in left.items() if n > 0]
    legs_rows.sort(key=lambda item: item[0])
    groups = tuple(Group(idx, legs, n) for idx, (legs, n) in enumerate(legs_rows))
    return Passengers(
        groups=groups,
        later=tuple(later),
        fare=fare,
        lodging_by_station=lodging_by_station,
        source=source,
    )


def _item_dep(item: PaxFlight | LaterSeat) -> int:
    return item.sched_dep if isinstance(item, PaxFlight) else item.dep


def _item_arr(item: PaxFlight | LaterSeat) -> int:
    return item.sched_arr if isinstance(item, PaxFlight) else item.arr


def _item_key(item: PaxFlight | LaterSeat) -> str:
    return item.id if isinstance(item, PaxFlight) else item.flight


class Timetable:
    """Published schedule selling 1-leg direct and 2-leg one-connection itineraries."""

    def __init__(self, flights: Iterable[PaxFlight | LaterSeat]) -> None:
        self.od: dict[tuple[str, str], list[PaxFlight | LaterSeat]] = defaultdict(list)
        for f in sorted(flights, key=lambda x: (_item_dep(x), _item_arr(x), _item_key(x))):
            self.od[(f.orig, f.dest)].append(f)

    def itineraries(
        self,
        orig: str,
        dest: str,
        ok: Callable[[Any], bool],
        then: Callable[[Any], bool],
    ) -> list[tuple[Any, ...]]:
        """Return valid 1-leg and 2-leg itineraries sorted by final arrival, dep, leg count, ids."""
        out: list[tuple[int, int, int, tuple[str, ...], tuple[Any, ...]]] = [
            (_item_arr(f), _item_dep(f), 1, (_item_key(f),), (f,))
            for f in self.od.get((orig, dest), ())
            if ok(f)
        ]
        for hub in CONNECT:
            if hub in (orig, dest) or not self.od.get((orig, hub)) or not self.od.get((hub, dest)):
                continue
            seconds = [g for g in self.od[(hub, dest)] if then(g)]
            if not seconds:
                continue
            hub_mct = mct(hub)
            for f in self.od[(orig, hub)]:
                if not ok(f):
                    continue
                for g in seconds:
                    gap = _item_dep(g) - _item_arr(f)
                    if hub_mct <= gap <= DWELL:
                        out.append(
                            (_item_arr(g), _item_dep(f), 2, (_item_key(f), _item_key(g)), (f, g))
                        )
        out.sort(key=lambda row: row[:4])
        return [row[4] for row in out]


class _LaterPool:
    """Next-``DAYS`` (5 days) carrier schedules and remaining seat inventory."""

    def __init__(self, flights: Iterable[PaxFlight], seats: tuple[LaterSeat, ...]) -> None:
        if seats:
            self.flights = tuple(s for s in seats if 1 <= s.day <= DAYS)
        else:
            flight_list = list(flights)
            self.flights = tuple(
                LaterSeat(
                    flight=f"{f.id}+{day}",
                    orig=f.orig,
                    dest=f.dest,
                    dep=f.sched_dep + 1440 * day,
                    arr=f.sched_arr + 1440 * day,
                    free=-1,
                    day=day,
                )
                for day in range(1, DAYS + 1)
                for f in flight_list
            )
        self.table = Timetable(self.flights)
        self.free: dict[str, int] = {s.flight: s.free for s in self.flights}

    def take(
        self, orig: str, dest: str, n: int, after: int
    ) -> list[tuple[tuple[LaterSeat, ...], int]]:
        out: list[tuple[tuple[LaterSeat, ...], int]] = []
        remaining = int(n)
        for legs in self.table.itineraries(
            orig, dest, lambda f: f.dep >= after, lambda f: True
        ):
            limited = [self.free[f.flight] for f in legs if self.free[f.flight] >= 0]
            take_n = min(remaining, *limited) if limited else remaining
            if take_n <= 0:
                continue
            for f in legs:
                if self.free[f.flight] >= 0:
                    self.free[f.flight] -= take_n
            out.append((legs, take_n))
            remaining -= take_n
            if remaining <= 0:
                break
        return out


class _PassengerPass:
    """First-come, first-served carrier-only passenger simulation pass."""

    def __init__(
        self,
        flights: Mapping[str, PaxFlight],
        runs: Mapping[str, PaxRun],
        passengers: Passengers,
        *,
        start_min: int = 0,
        riders: Mapping[str, int] | None = None,
    ) -> None:
        self.flights = dict(flights)
        self.runs = dict(runs)
        self.passengers = passengers
        self.start_min = int(start_min)
        self.table = Timetable(self.flights.values())
        self.later = _LaterPool(self.flights.values(), passengers.later)
        riders_map = riders or {}
        self.cap: dict[str, int] = {}
        for fid, f in self.flights.items():
            run = self.runs.get(fid)
            base_seats = (
                run.seats
                if (run is not None and run.seats is not None)
                else f.seats
            )
            rider_n = (run.riders if run is not None else 0) + int(riders_map.get(fid, 0))
            self.cap[fid] = max(0, int(base_seats) - rider_n)
        self.hold: Counter[str] = passengers.booked()
        self.heap: list[tuple[int, int, int, int, tuple[Any, ...]]] = []
        self.parts: list[Part] = []
        self.events: list[dict[str, Any]] = []

    def run(self) -> PaxDay:
        for g in self.passengers.groups:
            self._walk(g, g.pax, g.legs, (), None, self.start_min)
        while self.heap:
            _, _, _, _, payload = heapq.heappop(self.heap)
            self._disrupted(*payload)
        parts = tuple(
            sorted(self.parts, key=lambda p: (p.group, p.kind, p.arr, p.legs))
        )
        lodging_raw = sum(
            p.pax * p.nights * self.passengers.lodging_for(p.at)
            for p in parts
            if p.kind == STRANDED
        )
        delay_total = sum(p.pax * p.delay for p in parts)
        fare_total = round(
            self.passengers.fare * sum(p.pax for p in parts if p.kind == REFUNDED)
        )
        events = tuple(
            sorted(self.events, key=lambda e: (int(e["t"]), int(e["group"]), str(e["kind"])))
        )
        return PaxDay(
            parts=parts,
            events=events,
            delay=delay_total,
            lodging=round(lodging_raw),
            fare=fare_total,
        )

    def _walk(
        self,
        g: Group,
        n: int,
        legs: tuple[str, ...],
        flew: tuple[str, ...],
        prev: int | None,
        now: int,
    ) -> None:
        for idx, fid in enumerate(legs):
            f = self.flights[fid]
            r = self.runs[fid]
            if not r.flown or r.dep is None or r.arr is None:
                disrupt_t = max(r.decided, now if prev is None else prev)
                self._push(disrupt_t, g, n, f, legs[idx + 1 :], flew, prev)
                return
            if prev is not None and r.dep < prev + mct(f.orig):
                disrupt_t = max(r.dep, now)
                self._push(disrupt_t, g, n, f, legs[idx + 1 :], flew, prev)
                self.events.append(
                    {
                        "t": r.dep,
                        "kind": "misconnect",
                        "at": f.orig,
                        "flight": fid,
                        "from": flew[-1],
                        "pax": n,
                        "group": g.id,
                    }
                )
                return
            flew = (*flew, fid)
            prev = r.arr
        sched_dest_arr = self.flights[g.legs[-1]].sched_arr
        final_arr = prev if prev is not None else sched_dest_arr
        kind = FLEW if flew == g.legs else REBOOKED
        self.parts.append(
            Part(
                group=g.id,
                pax=n,
                kind=kind,
                legs=flew,
                arr=final_arr,
                delay=max(0, final_arr - sched_dest_arr),
                at=None,
            )
        )

    def _push(
        self,
        t: int,
        g: Group,
        n: int,
        was: PaxFlight,
        rest: tuple[str, ...],
        flew: tuple[str, ...],
        prev: int | None,
    ) -> None:
        heapq.heappush(
            self.heap,
            (t, was.sched_dep, g.id, len(self.heap), (t, g, n, was, rest, flew, prev)),
        )

    def _booked_from(self, g: Group, station: str, was: PaxFlight) -> int:
        for fid in g.legs:
            if self.flights[fid].orig == station:
                return self.flights[fid].sched_dep
        return was.sched_dep

    def _disrupted(
        self,
        t: int,
        g: Group,
        n: int,
        was: PaxFlight,
        rest: tuple[str, ...],
        flew: tuple[str, ...],
        prev: int | None,
    ) -> None:
        for fid in rest:
            self.hold[fid] -= n
        station = was.orig
        dest = self.flights[g.legs[-1]].dest
        ready = t + mct(station) if prev is None else max(t, prev + mct(station))
        earlier_line = self._booked_from(g, station, was) - EARLIER

        def _ok(f: PaxFlight) -> bool:
            r = self.runs[f.id]
            if r.flown and r.dep is not None:
                return r.dep >= ready
            return r.decided > t and f.sched_dep >= ready

        def _then(f: PaxFlight) -> bool:
            r = self.runs[f.id]
            if r.flown and r.dep is not None:
                return r.dep >= ready
            return r.decided > t

        # 1. Same-day carrier flights not >= 3 hours earlier than booked.
        rem = self._rebook_today(
            t, g, n, was, flew, prev, station, dest,
            lambda f: _ok(f) and f.sched_dep > earlier_line,
            _then,
        )

        # 2. Next DAYS (5 days) carrier schedules if stranded today.
        sched_dest_arr = self.flights[g.legs[-1]].sched_arr
        if rem > 0:
            for legs, take_n in self.later.take(station, dest, rem, ready):
                self.events.append(
                    {
                        "t": t,
                        "kind": "hotel",
                        "at": station,
                        "flight": was.id,
                        "pax": take_n,
                        "group": g.id,
                        "until": legs[0].dep,
                    }
                )
                self.parts.append(
                    Part(
                        group=g.id,
                        pax=take_n,
                        kind=STRANDED,
                        legs=(*flew, *(s.flight for s in legs)),
                        arr=legs[-1].arr,
                        delay=max(0, legs[-1].arr - sched_dest_arr),
                        at=station,
                        nights=legs[0].day,
                    )
                )
                rem -= take_n

        # 3. Last-resort same-day flights leaving >= 3 h earlier than booked (14 CFR 260.2).
        if rem > 0:
            rem = self._rebook_today(
                t, g, rem, was, flew, prev, station, dest,
                lambda f: _ok(f) and f.sched_dep <= earlier_line,
                _then,
            )

        # 4. Refund fallback if no seat exists within 5 days or earlier today.
        if rem > 0:
            first_sched_dep = self.flights[g.legs[0]].sched_dep
            self.events.append(
                {
                    "t": t,
                    "kind": "refund",
                    "at": station,
                    "flight": was.id,
                    "pax": rem,
                    "group": g.id,
                }
            )
            self.parts.append(
                Part(
                    group=g.id,
                    pax=rem,
                    kind=REFUNDED,
                    legs=flew,
                    arr=t,
                    delay=max(0, t - first_sched_dep),
                    at=station,
                )
            )

    def _rebook_today(
        self,
        t: int,
        g: Group,
        n: int,
        was: PaxFlight,
        flew: tuple[str, ...],
        prev: int | None,
        station: str,
        dest: str,
        ok: Callable[[PaxFlight], bool],
        then: Callable[[PaxFlight], bool],
    ) -> int:
        rem = int(n)
        for legs in self.table.itineraries(station, dest, ok, then):
            ids = tuple(f.id for f in legs)
            take_n = min(rem, *(self.cap[fid] - self.hold[fid] for fid in ids))
            if take_n <= 0:
                continue
            for fid in ids:
                self.hold[fid] += take_n
            self.events.append(
                {
                    "t": t,
                    "kind": "rebook",
                    "at": station,
                    "flight": was.id,
                    "to": ids[0],
                    "pax": take_n,
                    "group": g.id,
                }
            )
            self._walk(g, take_n, ids, flew, prev, t)
            rem -= take_n
            if rem <= 0:
                break
        return rem


def simulate_passengers(
    flights: Mapping[str, PaxFlight],
    runs: Mapping[str, PaxRun],
    passengers: Passengers,
    *,
    start_min: int = 0,
    riders: Mapping[str, int] | None = None,
) -> PaxDay:
    """Run the FCFS carrier-only passenger simulation pass over executed flights."""
    return _PassengerPass(flights, runs, passengers, start_min=start_min, riders=riders).run()


@dataclass(frozen=True)
class PassengerCostBreakdown:
    """Cost P breakdown in passenger-minutes (at FAA $1.07 / pax-min)."""

    delay: int
    cancel: int
    notice: int
    lodging: int
    fare: int
    ferry: int = 0
    gate: int = 0
    overrun: int = 0
    saved: int = 0

    @property
    def flat(self) -> int:
        return (
            self.delay
            + self.cancel
            + self.lodging
            + self.fare
            + self.ferry
            + self.gate
            + self.overrun
            - self.saved
        )

    @property
    def total(self) -> int:
        return self.flat + self.notice

    def to_dict(self) -> dict[str, int]:
        return {
            "delay": self.delay,
            "cancel": self.cancel,
            "notice": self.notice,
            "lodging": self.lodging,
            "fare": self.fare,
            "ferry": self.ferry,
            "gate": self.gate,
            "overrun": self.overrun,
            "saved": self.saved,
            "flat": self.flat,
            "total": self.total,
        }


def compute_passenger_cost(
    flights: Mapping[str, PaxFlight],
    runs: Mapping[str, PaxRun],
    pax_day: PaxDay,
    *,
    ferry_cost: int = 0,
    include_aircraft_operating: bool = False,
) -> PassengerCostBreakdown:
    """Compute Cost P in passenger-minutes for a completed day with passengers.

    Replaces v1's flat ``K_CANCEL = 523`` with ``REFUND = 66`` per cancelled passenger's
    refund exposure, charging real final-destination delay, ``NOTICE = 120`` late-notice
    penalty, stranded overnight lodging, and refunded fares.
    """
    cancelled_pax = 0
    notice = 0
    gate = 0
    overrun = 0
    saved = 0
    for fid, f in flights.items():
        r = runs[fid]
        rate = RATES.get(f.family, RATES["A320"])
        if not r.flown or r.arr is None:
            cancelled_pax += f.pax
            notice += f.pax * late_notice_minutes(f.sched_dep, r.decided)
            if include_aircraft_operating and r.dep is None:
                saved += rate.saved * f.sched_block
        elif include_aircraft_operating and r.dep is not None:
            gate += rate.gate * max(0, r.dep - f.sched_dep)
            overrun += rate.block * max(0, (r.arr - r.dep) - f.sched_block)

    return PassengerCostBreakdown(
        delay=pax_day.delay,
        cancel=REFUND * cancelled_pax,
        notice=notice,
        lodging=pax_day.lodging,
        fare=pax_day.fare,
        ferry=int(ferry_cost),
        gate=gate,
        overrun=overrun,
        saved=saved,
    )


__all__ = [
    "CONNECT",
    "CPI_2025",
    "CPI_YE_JUNE_2023",
    "DAYS",
    "DEFAULT_FARE_PAX_MIN",
    "DEFAULT_LODGING_PAX_MIN",
    "DOLLARS_PER_PAX_MINUTE",
    "DWELL",
    "EARLIER",
    "FAA_YE_JUNE_2023",
    "FLEW",
    "MCT",
    "MCT_ELSEWHERE",
    "MTOW_CLASS",
    "NOTICE",
    "RATES",
    "REBOOKED",
    "REFUND",
    "REFUNDED",
    "STRANDED",
    "AircraftRates",
    "Group",
    "LaterSeat",
    "Part",
    "PassengerCostBreakdown",
    "Passengers",
    "PaxDay",
    "PaxFlight",
    "PaxRun",
    "Timetable",
    "allot_connections",
    "book_itineraries",
    "compute_passenger_cost",
    "dollars_to_pax_minutes",
    "late_notice_minutes",
    "mct",
    "pax_minutes_to_dollars",
    "simulate_passengers",
    "split_largest_remainder",
]
