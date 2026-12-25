"""PortSim v3 marine mechanics: shared pilots and tugs, wind-tug uplift, and cuts.

Pure stdlib (never imports OR-Tools at serve time). Ported from FineEnvs
``07-simulation-environments/portsim-live/envs/port_week/core/port_week_core/marine.py``
and ``tasks/dock-v1-marine/manifest.json``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

DEFAULT_PILOTS = 7
DEFAULT_TUGS = 8
MARINE_HORIZON_HOURS = 264
SERVICE_HOURS = 1
PILOT_MIN_LENGTH_M = 45.0

CONTAINER = "Portacontenidors"
NO_TUGS: frozenset[str] = frozenset({"Transbordadors", "Passatge", "Iot"})
WIND_EXEMPT: frozenset[str] = frozenset({"Transbordadors", "Ro-Ro"})
YACHT = "Iot"
CUTS: Mapping[str, str] = {"tug_outage": "tugs", "pilot_shortage": "pilots"}

TUG_OUTAGE_DEFAULTS: Mapping[str, int] = {"tugs": 2, "hours": 24, "notice_hours": 24}
PILOT_SHORTAGE_DEFAULTS: Mapping[str, int] = {"pilots": 2, "hours": 12, "notice_hours": 24}

# Upstream 2024 Port of Barcelona calibration over all 8,784 hours & 17,963 movements
MARINE_CALIBRATION: Mapping[str, Any] = {
    "hours": 8784,
    "movements": 17963,
    "over_pool_percent": {"pilots": 0.25, "tugs": 0.01},
}

MARINE_SPEAKERS: Mapping[str, str] = {
    "tug_outage": "Tug company",
    "pilot_shortage": "Pilot station",
}


def pilot_needed(length_m: float) -> int:
    """Every berthing or departure of a ship >= 45 m requires 1 pilot for 1 hour."""
    return 1 if float(length_m) >= PILOT_MIN_LENGTH_M else 0


def tugs_needed(kind: str, length_m: float, windy: bool) -> int:
    """Tugs required per movement (1 hour service).

    Base by length: 0 (<120 m), 1 (<200 m), 2 (<300 m), 3 (>=300 m);
    ``NO_TUGS`` (``Transbordadors``, ``Passatge``, ``Iot``) take 0 base tugs.
    Inside an announced 25 kn window (``windy=True``), adds +1 tug except for
    yachts (``Iot``) and ``{Transbordadors, Ro-Ro}`` under 200 m.
    """
    length = float(length_m)
    base = (
        0
        if kind in NO_TUGS or length < 120.0
        else 1
        if length < 200.0
        else 2
        if length < 300.0
        else 3
    )
    wind_tug = int(
        bool(windy) and kind != YACHT and not (kind in WIND_EXEMPT and length < 200.0)
    )
    return base + wind_tug


def wind_25kn_windows(
    rules: Mapping[str, Any] | None,
    extra_no_moves: Sequence[Mapping[str, Any]] = (),
) -> list[tuple[int, int]]:
    """Return announced windows of wind above 25 kn (``min_length >= 300``)."""
    raw: list[Mapping[str, Any]] = []
    if isinstance(rules, Mapping):
        raw.extend(rules.get("no_moves") or ())
    raw.extend(extra_no_moves)
    seen: set[tuple[int, int]] = set()
    windows: list[tuple[int, int]] = []
    for w in raw:
        if int(w.get("min_length", 0)) >= 300:
            pair = (int(w["start"]), int(w["end"]))
            if pair not in seen:
                seen.add(pair)
                windows.append(pair)
    return sorted(windows)


def is_windy(hour: int, windows: Sequence[tuple[int, int]]) -> bool:
    return any(a <= hour < b for a, b in windows)


def derive_hourly_occupancy(
    movements: Iterable[Sequence[Any]],
    *,
    hours: int = MARINE_HORIZON_HOURS,
) -> dict[str, list[int]]:
    """Collapse raw ``[hour, kind, length_m]`` other-traffic movements into 264-int vectors.

    Produces sealed, privacy/licensing-clean hourly occupancy vectors (no raw third-party
    rows in released bundles):
    - ``pilots``: hourly pilot occupancy from other traffic.
    - ``tugs``: hourly base tug occupancy (calm conditions).
    - ``tugs_wind_delta``: additional tugs consumed by other traffic if that hour is windy (>25 kn).
    """
    pilots_occ = [0] * hours
    tugs_base = [0] * hours
    tugs_wind_delta = [0] * hours
    for entry in movements:
        hour = int(entry[0])
        kind = str(entry[1])
        length_m = float(entry[2])
        if not (0 <= hour < hours):
            continue
        p = pilot_needed(length_m)
        if p == 0:
            continue
        pilots_occ[hour] += p
        calm_tugs = tugs_needed(kind, length_m, False)
        windy_tugs = tugs_needed(kind, length_m, True)
        tugs_base[hour] += calm_tugs
        tugs_wind_delta[hour] += windy_tugs - calm_tugs
    return {
        "pilots": pilots_occ,
        "tugs": tugs_base,
        "tugs_wind_delta": tugs_wind_delta,
    }


def _cut_pool_and_count(event: Mapping[str, Any]) -> tuple[str, int, int, int] | None:
    kind = str(event.get("kind") or event.get("type") or "").strip()
    pool = CUTS.get(kind)
    if pool is None:
        return None
    start = int(event.get("start", event.get("event_hour", 0)))
    if "end" in event:
        end = int(event["end"])
    else:
        default_dur = (
            TUG_OUTAGE_DEFAULTS["hours"]
            if kind == "tug_outage"
            else PILOT_SHORTAGE_DEFAULTS["hours"]
        )
        end = start + int(event.get("duration", default_dur))
    default_cnt = (
        TUG_OUTAGE_DEFAULTS["tugs"]
        if kind == "tug_outage"
        else PILOT_SHORTAGE_DEFAULTS["pilots"]
    )
    count = int(event.get(pool, event.get("count", default_cnt)))
    return pool, start, end, count


def free_capacity(
    rules: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]] = (),
    *,
    extra_no_moves: Sequence[Mapping[str, Any]] = (),
) -> dict[str, list[int]]:
    """Compute hourly free pilot and tug capacity across the horizon (clamped at 0).

    Supports either:
    - Derived 264-int hourly occupancy vectors under ``rules["marine"]["occupancy"]``
      (``{"pilots": [...], "tugs": [...], optional "tugs_wind_delta": [...]}``), OR
    - Raw ``rules["marine"]["movements"]`` tuples ``[hour, kind, length_m]``.
    """
    marine_cfg = rules.get("marine") or {}
    hours = int(marine_cfg.get("hours", MARINE_HORIZON_HOURS))
    pilots_pool = int(marine_cfg.get("pilots", DEFAULT_PILOTS))
    tugs_pool = int(marine_cfg.get("tugs", DEFAULT_TUGS))
    windows = wind_25kn_windows(rules, extra_no_moves=extra_no_moves)

    left: dict[str, list[int]] = {
        "pilots": [pilots_pool] * hours,
        "tugs": [tugs_pool] * hours,
    }

    occupancy = marine_cfg.get("occupancy")
    if isinstance(occupancy, Mapping):
        p_vec = occupancy.get("pilots") or ()
        t_vec = occupancy.get("tugs") or ()
        delta_vec = occupancy.get("tugs_wind_delta") or ()
        for h in range(min(hours, len(p_vec))):
            left["pilots"][h] -= int(p_vec[h])
        for h in range(min(hours, len(t_vec))):
            extra = int(delta_vec[h]) if h < len(delta_vec) and is_windy(h, windows) else 0
            left["tugs"][h] -= int(t_vec[h]) + extra
    else:
        for entry in marine_cfg.get("movements") or ():
            h = int(entry[0])
            if not (0 <= h < hours):
                continue
            kind = str(entry[1])
            length_m = float(entry[2])
            p = pilot_needed(length_m)
            if p == 0:
                continue
            left["pilots"][h] -= p
            left["tugs"][h] -= tugs_needed(kind, length_m, is_windy(h, windows))

    for ev in events:
        parsed = _cut_pool_and_count(ev)
        if parsed is None:
            continue
        pool, start, end, count = parsed
        for h in range(max(0, start), min(hours, end)):
            left[pool][h] -= count

    return {pool: [max(n, 0) for n in vals] for pool, vals in left.items()}


def charge_marine_moves(
    rules: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    vessel_moves: Sequence[tuple[str, int, float, str]],
    *,
    extra_no_moves: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Charge pilots and tugs per hour across all vessel movements.

    ``vessel_moves`` is a sequence of ``(vessel_id, hour, length_m, ship_kind)`` pairs
    (typically one entry at berthing and one at departure for each assigned vessel).

    When ``use > free_now`` for either pool at hour ``h``, EVERY vessel moving in hour ``h``
    receives the exact upstream error string:
        ``"{pool} short at hour {h}: your ships need {use}, {free_now} free"``
    and the caller marks the whole plan infeasible.
    """
    marine_cfg = rules.get("marine") or {}
    hours = int(marine_cfg.get("hours", MARINE_HORIZON_HOURS))
    pools = {
        "pilots": int(marine_cfg.get("pilots", DEFAULT_PILOTS)),
        "tugs": int(marine_cfg.get("tugs", DEFAULT_TUGS)),
    }
    windows = wind_25kn_windows(rules, extra_no_moves=extra_no_moves)
    room = free_capacity(rules, events, extra_no_moves=extra_no_moves)

    moving: dict[int, list[tuple[str, int, int]]] = defaultdict(list)
    for vid, hour, length_m, kind in vessel_moves:
        h = int(hour)
        p = pilot_needed(length_m)
        t = tugs_needed(kind or CONTAINER, length_m, is_windy(h, windows))
        moving[h].append((str(vid), p, t))

    problems: list[dict[str, Any]] = []
    for hour, moves in sorted(moving.items()):
        use_pilots = sum(p for _, p, _ in moves)
        use_tugs = sum(t for _, _, t in moves)
        for pool, use in (("pilots", use_pilots), ("tugs", use_tugs)):
            free_now = room[pool][hour] if 0 <= hour < hours else pools[pool]
            if use > free_now:
                msg = f"{pool} short at hour {hour}: your ships need {use}, {free_now} free"
                for vid, _, _ in moves:
                    problems.append(
                        {
                            "vessel": vid,
                            "rule": pool,
                            "hour": hour,
                            "problem": msg,
                        }
                    )
    return problems


def step_marine_snapshot(
    rules: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    vessel_moves: Sequence[tuple[str, int, float, str]] = (),
    *,
    extra_no_moves: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build agent-visible marine pool snapshot (free capacity, cuts, own hourly usage)."""
    marine_cfg = rules.get("marine") or {}
    hours = int(marine_cfg.get("hours", MARINE_HORIZON_HOURS))
    windows = wind_25kn_windows(rules, extra_no_moves=extra_no_moves)
    room = free_capacity(rules, events, extra_no_moves=extra_no_moves)

    ours: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for _vid, hour, length_m, kind in vessel_moves:
        h = int(hour)
        ours[h][0] += pilot_needed(length_m)
        ours[h][1] += tugs_needed(kind or CONTAINER, length_m, is_windy(h, windows))

    cuts: list[dict[str, Any]] = []
    for ev in events:
        parsed = _cut_pool_and_count(ev)
        if parsed is None:
            continue
        pool, start, end, count = parsed
        ev_kind = str(ev.get("kind") or ev.get("type") or "")
        cuts.append(
            {
                "from": MARINE_SPEAKERS.get(ev_kind, str(ev.get("speaker") or "dispatch")),
                "pool": pool,
                "count": count,
                "start": start,
                "end": end,
            }
        )

    return {
        "hours": hours,
        "pilots": {"pool": int(marine_cfg.get("pilots", DEFAULT_PILOTS)), "free": room["pilots"]},
        "tugs": {"pool": int(marine_cfg.get("tugs", DEFAULT_TUGS)), "free": room["tugs"]},
        "wind_25kn_windows": [[a, b] for a, b in windows],
        "ours": [[h, *use] for h, use in sorted(ours.items())],
        "cuts": cuts,
    }


__all__ = [
    "CONTAINER",
    "CUTS",
    "DEFAULT_PILOTS",
    "DEFAULT_TUGS",
    "MARINE_CALIBRATION",
    "MARINE_HORIZON_HOURS",
    "MARINE_SPEAKERS",
    "NO_TUGS",
    "PILOT_MIN_LENGTH_M",
    "PILOT_SHORTAGE_DEFAULTS",
    "SERVICE_HOURS",
    "TUG_OUTAGE_DEFAULTS",
    "WIND_EXEMPT",
    "YACHT",
    "charge_marine_moves",
    "derive_hourly_occupancy",
    "free_capacity",
    "is_windy",
    "pilot_needed",
    "step_marine_snapshot",
    "tugs_needed",
    "wind_25kn_windows",
]
