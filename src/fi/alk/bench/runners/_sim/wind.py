"""PortSim v4 ECMWF wind mechanics: no-movement windows, 12-hourly forecast watches, and excuses.

CRITICAL MODELING INVARIANT:
    Wind writes **no-movement windows** into ``rules["no_moves"]``. Wind NEVER adds
    delay minutes! A ship cannot berth inside a matching ``no_moves`` window, and a
    ship whose cargo handling finishes inside one waits alongside until the window ends.

LEGAL COMPLIANCE:
    - Weather data uses ECMWF IFS HRES open data under **CC-BY-4.0** (attribution below).
    - Servei Meteorològic de Catalunya (Meteocat) XEMA station Y7 is **NOT** used and
      **NOT** relicensed. Observed-wind ground truth uses the ECMWF HRES analysis step
      (step 0 h) rather than Meteocat Y7 readings, and this fidelity reduction is
      explicitly disclosed in sealed manifest metadata (``wind_manifest_metadata()``).

Pure stdlib (never imports OR-Tools at serve time). Ported from FineEnvs
``07-simulation-environments/portsim-live/envs/port_week/core/port_week_core/wind.py``.
"""

from __future__ import annotations

import copy
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from .clock import FREEZE_HOURS

THRESHOLDS: tuple[tuple[int, int], ...] = ((300, 25), (0, 30))
REASONS: Mapping[int, str] = {300: "wind above 25 kn", 0: "wind above 30 kn"}
GAP_HOURS = 2
STEP_HOURS = 3
HORIZON_HOURS = 72
PUBLISHED_HOURS = 9
WARNING_HOURS = range(12, 168, 12)
WARNING_SPAN = 36
HOURLY: tuple[str, ...] = ("no_move", "moves", "pilots", "tugs")
SHARED: tuple[str, ...] = ("moves", "pilots", "tugs")

FORECAST_SPEAKER = "Barcelona Port Control"

ECMWF_LICENSE_SPDX = "CC-BY-4.0"

# Mandatory ECMWF CC-BY-4.0 attribution block verbatim from data/ecmwf/SOURCE.md
ECMWF_ATTRIBUTION = """Contains modified ECMWF open data.
  Copyright: © 2023-2026 European Centre for Medium-Range Weather Forecasts (ECMWF).
  Source: www.ecmwf.int
  Licence Statement: This data is published under a Creative Commons Attribution 4.0 International (CC BY 4.0). https://creativecommons.org/licenses/by/4.0/
  Disclaimer: ECMWF does not accept any liability whatsoever for any error or omission in the data, their availability, or for any loss or damage arising from their use.
  This data is based on data and products of the European Centre for Medium-Range Weather Forecasts (ECMWF).
  Modified: the IFS HRES 10 m wind components (10u, 10v), oper and scda streams, steps 0-72 h, read at one grid point (0.4°: 41.2° N, 2.0° E for runs before 2024-02-28 06 UTC; 0.25°: 41.25° N, 2.25° E from then) from the GRIB2 messages in s3://ecmwf-forecasts. No GRIB data is included.
  Terms of use: https://apps.ecmwf.int/datasets/licences/general/"""

METEOCAT_Y7_USED = False
WIND_GROUND_TRUTH_SOURCE = "ecmwf_analysis_step"
WIND_GROUND_TRUTH_DISCLOSURE = (
    "Meteocat XEMA station Y7 is NOT used and NOT relicensed. Wind weeks are built from "
    "ECMWF IFS HRES open data (CC-BY-4.0) only, and observed-wind ground truth uses the "
    "ECMWF analysis step (step 0 h) rather than Meteocat Y7 anemometer readings."
)

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def wind_manifest_metadata() -> dict[str, Any]:
    """Return legal/provenance manifest metadata for PortSim v4 wind bundles."""
    return {
        "weather_source": "ECMWF IFS HRES open data",
        "license_spdx": ECMWF_LICENSE_SPDX,
        "attribution": ECMWF_ATTRIBUTION,
        "meteocat_y7_used": METEOCAT_Y7_USED,
        "ground_truth_source": WIND_GROUND_TRUTH_SOURCE,
        "ground_truth_disclosure": WIND_GROUND_TRUTH_DISCLOSURE,
    }


def merge_windows(
    hours: Iterable[int],
    min_length: int,
    gap: int = GAP_HOURS,
) -> list[dict[str, int]]:
    """Merge sorted restricted hours into ``{start, end, min_length}`` windows when gap <= ``gap``."""
    out: list[dict[str, int]] = []
    for h in sorted(set(int(x) for x in hours)):
        if out and h <= out[-1]["end"] + gap:
            out[-1]["end"] = h + 1
        else:
            out.append({"start": h, "end": h + 1, "min_length": int(min_length)})
    return out


def run_windows(init: int, kn: Sequence[int]) -> list[dict[str, int]]:
    """Compute a forecast run's no-movement windows via exact linear interpolation in thirds.

    ``thirds[init + 3*i + r] = (3 - r) * kn[i] + r * kn[i + 1]``;
    an hour is restricted iff ``x > 3 * kn_limit`` for each ``(min_length, kn_limit)`` in
    ``THRESHOLDS = ((300, 25), (0, 30))``.
    """
    if not kn:
        return []
    vals = [int(v) for v in kn]
    init_h = int(init)
    thirds: dict[int, int] = {
        init_h + STEP_HOURS * i + r: (STEP_HOURS - r) * vals[i] + r * vals[i + 1]
        for i in range(len(vals) - 1)
        for r in range(STEP_HOURS)
    }
    thirds[init_h + STEP_HOURS * (len(vals) - 1)] = STEP_HOURS * vals[-1]
    return [
        w
        for min_length, kn_limit in THRESHOLDS
        for w in merge_windows(
            (h for h, x in thirds.items() if x > STEP_HOURS * kn_limit),
            min_length,
        )
    ]


def _run_windows_of(run: Mapping[str, Any]) -> list[dict[str, int]]:
    if "windows" in run and run["windows"] is not None:
        return [
            {
                "start": int(w["start"]),
                "end": int(w["end"]),
                "min_length": int(w.get("min_length", 0)),
            }
            for w in run["windows"]
        ]
    return run_windows(int(run["init"]), run.get("kn") or ())


def delivered_run(weather: Mapping[str, Any], hour: int) -> dict[str, Any]:
    """Return the latest forecast run issued on or before ``hour``."""
    eligible = [r for r in weather.get("runs") or () if int(r["issued"]) <= int(hour)]
    if not eligible:
        raise ValueError(f"no ECMWF forecast run issued at or before hour {hour}")
    chosen = dict(max(eligible, key=lambda r: int(r["init"])))
    chosen["windows"] = _run_windows_of(chosen)
    return chosen


def observed_before(weather: Mapping[str, Any], hour: int) -> list[dict[str, int]]:
    """Return merged observed no-movement windows strictly before ``hour``."""
    obs = weather.get("observed") or ()
    h_cap = int(hour)
    return [
        w
        for min_length, _ in THRESHOLDS
        for w in merge_windows(
            (
                h
                for o in obs
                if int(o.get("min_length", 0)) == min_length
                for h in range(int(o["start"]), min(int(o["end"]), h_cap))
            ),
            min_length,
        )
    ]


def _restricted(run: Mapping[str, Any], a: int, b: int) -> set[tuple[int, int]]:
    return {
        (h, int(w["min_length"]))
        for w in _run_windows_of(run)
        for h in range(max(int(w["start"]), a), min(int(w["end"]), b))
    }


def extra_watch_hours(
    base_hours: Sequence[int],
    weather: Mapping[str, Any],
    *,
    freeze_hours: int = FREEZE_HOURS,
) -> list[int]:
    """Add 12-hourly forecast watch hours when the delivered run newly restricts ``[h+6, h+42)``.

    Exact port of upstream ``wind.py:93-103``.
    """
    hours = sorted({int(x) for x in base_hours} | {0})
    for h in WARNING_HOURS:
        if h not in hours:
            prior = max(x for x in hours if x < h)
            span = (h + freeze_hours, h + freeze_hours + WARNING_SPAN)
            if _restricted(delivered_run(weather, h), *span) - _restricted(
                delivered_run(weather, prior), *span
            ):
                hours = sorted(hours + [h])
    return hours


def _with_reasons(windows: Iterable[Mapping[str, Any]], prefix: str = "") -> list[dict[str, Any]]:
    return [
        {
            "start": int(w["start"]),
            "end": int(w["end"]),
            "min_length": int(w["min_length"]),
            "reason": prefix + REASONS.get(int(w["min_length"]), "wind restriction"),
        }
        for w in windows
    ]


def _issued_label(hour: int) -> str:
    h = int(hour)
    return f"{_DAYS[(h // 24) % 7]} {h % 24:02d}:00"


def _spans(windows: Sequence[Mapping[str, Any]]) -> str:
    return ", ".join(f"{int(w['start'])}–{int(w['end'])}" for w in windows)


def _nodes(entry: Mapping[str, Any]) -> list[tuple[int, int]]:
    init_h = int(entry["init"])
    return [(init_h + STEP_HOURS * i, int(x)) for i, x in enumerate(entry.get("kn") or ())]


def _by_length(windows: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    return [
        [w for w in windows if int(w.get("min_length", 0)) == min_length]
        for min_length, _ in THRESHOLDS
    ]


def forecast_text(entry: Mapping[str, Any]) -> str:
    w25, w30 = _by_length(entry.get("windows") or ())
    nodes = [x for h, x in _nodes(entry) if int(entry["hour"]) <= h <= int(entry["horizon"])]
    peak = max(nodes) if nodes else 0
    return (
        (f"above 25 kn hours {_spans(w25)}" if w25 else "no hour above 25 kn")
        + f", peak {peak} kn"
        + (f"; above 30 kn {_spans(w30)}" if w30 else "")
    )


def forecast_notice(entry: Mapping[str, Any]) -> str:
    return (
        f"Wind forecast issued {_issued_label(int(entry['issued']))} (ECMWF IFS HRES), "
        f"to hour {int(entry['horizon'])}: {forecast_text(entry)}."
    )


def forecast_entry(
    weather: Mapping[str, Any],
    hour: int,
    *,
    freeze_hours: int = FREEZE_HOURS,
    validate_timing: bool = True,
) -> dict[str, Any]:
    """Build one watch's forecast event dict matching upstream ``wind._entry``."""
    h = int(hour)
    run = delivered_run(weather, h)
    init_h = int(run["init"])
    issued_h = int(run["issued"])
    horizon_h = init_h + HORIZON_HOURS
    windows = _with_reasons(
        (
            {**w, "start": max(int(w["start"]), h)}
            for w in run["windows"]
            if int(w["end"]) > h
        ),
        "forecast: ",
    )
    observed = _with_reasons(observed_before(weather, h), "observed: ")
    entry: dict[str, Any] = {
        "event_id": f"forecast-{h}",
        "kind": "forecast",
        "type": "forecast",
        "speaker": FORECAST_SPEAKER,
        "event_hour": h + freeze_hours,
        "start": h + freeze_hours,
        "lead": freeze_hours,
        "hour": h,
        "init": init_h,
        "issued": issued_h,
        "horizon": horizon_h,
        "kn": [int(v) for v in run.get("kn") or ()],
        "windows": windows,
        "observed": observed,
    }
    entry["text"] = forecast_notice(entry)
    if validate_timing:
        if issued_h != init_h + PUBLISHED_HOURS or issued_h > h:
            raise ValueError(
                f"invalid ECMWF forecast timing: init={init_h}, issued={issued_h}, watch_hour={h}"
            )
        if horizon_h <= h + freeze_hours:
            raise ValueError(
                f"ECMWF forecast horizon {horizon_h} does not cover freeze line {h + freeze_hours}"
            )
    return entry


def apply_known_wind(task_view: dict[str, Any]) -> dict[str, Any]:
    """Keep only the latest revealed forecast and write its observed+forecast ``no_moves`` into rules."""
    events = list(task_view.get("events") or ())
    forecast_idxs = [
        i
        for i, ev in enumerate(events)
        if str(ev.get("kind") or ev.get("type") or "") == "forecast"
    ]
    if not forecast_idxs:
        return task_view
    latest_idx = max(forecast_idxs, key=lambda i: int(events[i].get("hour", 0)))
    latest = events[latest_idx]
    kept = [
        ev
        for i, ev in enumerate(events)
        if str(ev.get("kind") or ev.get("type") or "") != "forecast" or i == latest_idx
    ]
    combined_no_moves = copy.deepcopy(list(latest.get("observed") or ())) + copy.deepcopy(
        list(latest.get("windows") or ())
    )
    out = copy.deepcopy(task_view)
    out["events"] = kept
    rules = dict(out.get("rules") or {})
    rules["no_moves"] = combined_no_moves
    out["rules"] = rules
    out["no_moves"] = copy.deepcopy(combined_no_moves)
    # Never leak future weather runs into agent-visible view
    out.pop("weather", None)
    return out


def step_wind_snapshot(task_view: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return agent-visible latest forecast summary for ``get_state`` / observation telemetry."""
    forecasts = [
        ev
        for ev in (task_view.get("events") or ())
        if str(ev.get("kind") or ev.get("type") or "") == "forecast"
    ]
    if not forecasts:
        return None
    e = max(forecasts, key=lambda ev: int(ev.get("hour", 0)))

    def _plain(ws: Sequence[Mapping[str, Any]]) -> list[dict[str, int]]:
        return [
            {"start": int(w["start"]), "end": int(w["end"]), "min_length": int(w["min_length"])}
            for w in ws
        ]

    return {
        "hour": int(e["hour"]),
        "from": FORECAST_SPEAKER,
        "issued": int(e["issued"]),
        "time": _issued_label(int(e["issued"])),
        "horizon": int(e["horizon"]),
        "kn": [[h, x] for h, x in _nodes(e) if h >= int(e["hour"])],
        "windows": _plain(e.get("windows") or ()),
        "observed": _plain(e.get("observed") or ()),
        "metadata": wind_manifest_metadata(),
    }


def problem_key(
    rule_name: str, problem_text: str = "", hour: int | None = None
) -> tuple[str, int | None]:
    """Key a problem by ``(rule, hour)`` when ``rule in HOURLY``, else ``(rule, None)``."""
    if rule_name in HOURLY:
        if hour is not None:
            return rule_name, int(hour)
        m = re.search(r"hour (\d+)", problem_text or "")
        return rule_name, (int(m.group(1)) if m else None)
    return rule_name, None


def compute_wind_excuses(
    *,
    vessel_ids: Sequence[str],
    decided_watch: Mapping[str, int],
    target_problems_by_vessel: Mapping[str, Sequence[Mapping[str, Any]]],
    target_cost_by_vessel: Mapping[str, float],
    eval_at_watch: Callable[
        [int], tuple[Mapping[str, Sequence[Mapping[str, Any]]], Mapping[str, float]]
    ],
) -> tuple[set[tuple[str, str]], dict[str, float]]:
    """Per-ship wind excuses matching upstream ``WindWeek.excuses`` (``wind.py:232-273``).

    Compares each ship frozen at watch ``k`` against the week as known at watch ``k - 1``
    (or the last watch reached if never frozen), keyed by ``(rule, hour)`` over
    ``HOURLY = ("no_move", "moves", "pilots", "tugs")``, with shared problems
    (``SHARED = ("moves", "pilots", "tugs")`` and ship-pair overlaps) judged by the
    latest-deciding ship.
    """
    seen: dict[str, set[tuple[str, int | None]]] = {}
    excused_cost: dict[str, float] = {}

    for watch_idx in sorted(set(decided_watch.values())):
        before_probs, before_costs = eval_at_watch(watch_idx)
        for vid in vessel_ids:
            if decided_watch.get(vid) != watch_idx:
                continue
            seen[vid] = {
                problem_key(
                    str(p.get("rule") or ""),
                    str(p.get("problem") or ""),
                    p.get("hour"),
                )
                for p in before_probs.get(vid, ())
            }
            now_c = float(target_cost_by_vessel.get(vid, 0.0))
            prev_c = float(before_costs.get(vid, 0.0))
            if now_c > prev_c:
                excused_cost[vid] = round(now_c - prev_c, 4)

    sharing: dict[tuple[str, int | None], list[str]] = defaultdict(list)
    for vid in vessel_ids:
        for p in target_problems_by_vessel.get(vid, ()):
            pk = problem_key(str(p.get("rule") or ""), str(p.get("problem") or ""), p.get("hour"))
            if pk[0] in SHARED:
                sharing[pk].append(vid)

    def _was_seen(vid: str, pk: tuple[str, int | None]) -> bool:
        rule_name, _ = pk
        if rule_name.startswith("ship "):
            other = rule_name.split(" ", 1)[1]
            if other in decided_watch and decided_watch[vid] < decided_watch[other]:
                return (f"ship {vid}", None) in seen.get(other, set())
            return pk in seen.get(vid, set())
        if rule_name in SHARED and sharing.get(pk):
            decider = max(sharing[pk], key=lambda s: decided_watch.get(s, 0))
            return pk in seen.get(decider, set())
        return pk in seen.get(vid, set())

    excused_problems: set[tuple[str, str]] = set()
    for vid in vessel_ids:
        probs = target_problems_by_vessel.get(vid, ())
        charged_rules = {
            str(p.get("rule") or "")
            for p in probs
            if _was_seen(
                vid,
                problem_key(str(p.get("rule") or ""), str(p.get("problem") or ""), p.get("hour")),
            )
        }
        for p in probs:
            rname = str(p.get("rule") or "")
            if rname not in charged_rules:
                excused_problems.add((vid, rname))
    return excused_problems, excused_cost


__all__ = [
    "ECMWF_ATTRIBUTION",
    "ECMWF_LICENSE_SPDX",
    "FORECAST_SPEAKER",
    "GAP_HOURS",
    "HORIZON_HOURS",
    "HOURLY",
    "METEOCAT_Y7_USED",
    "PUBLISHED_HOURS",
    "REASONS",
    "SHARED",
    "STEP_HOURS",
    "THRESHOLDS",
    "WARNING_HOURS",
    "WARNING_SPAN",
    "WIND_GROUND_TRUTH_DISCLOSURE",
    "WIND_GROUND_TRUTH_SOURCE",
    "apply_known_wind",
    "compute_wind_excuses",
    "delivered_run",
    "extra_watch_hours",
    "forecast_entry",
    "forecast_notice",
    "forecast_text",
    "merge_windows",
    "observed_before",
    "problem_key",
    "run_windows",
    "step_wind_snapshot",
    "wind_manifest_metadata",
]
