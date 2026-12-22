"""Pure-stdlib PortSim discrete-event berth planning simulation (v1-v5).

Supports:
- v1/v2: static & live berth planning with 6h freeze window, bulletins, excuses
- v3 (``marine.py``): shared pilots (7) & tugs (8), length matrix, ``NO_TUGS``,
  25 kn wind tug uplift, 24h-announced outages/shortages, 264h occupancy vectors
- v4 (``wind.py``): ECMWF IFS HRES wind writing ``no_moves`` windows (never delay
  minutes), 12-hourly forecast watches, per-ship wind excuses over HOURLY rules
- v5 (``lines.py``): deterministic A2A shipping-line agents via ``message_agent``,
  strict role isolation, anchor waiting cost, and FCFS queue rule

Zero external dependencies (never imports OR-Tools at serve time — X-8).
"""

from __future__ import annotations

import copy
import itertools
import math
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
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
from .lines import (
    REPORTS as LINE_REPORTS,
    ShippingLineState,
    anchor_wait_cost,
    attach_line_reports,
    check_fcfs_queue,
    executed_assignments,
)
from .marine import (
    CONTAINER,
    charge_marine_moves,
    step_marine_snapshot,
)
from .wind import (
    apply_known_wind,
    compute_wind_excuses,
    extra_watch_hours,
    forecast_entry,
    step_wind_snapshot,
    wind_manifest_metadata,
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
    if variant == "lines" or "lines" in r:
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


def _vessel_no_move_windows(
    length_m: float,
    rules: Mapping[str, Any] | None,
    top_no_moves: Sequence[Mapping[str, Any]] = (),
) -> list[tuple[int, int]]:
    raw: list[Mapping[str, Any]] = []
    if isinstance(rules, Mapping):
        raw.extend(rules.get("no_moves") or ())
    raw.extend(top_no_moves)
    ws = sorted(
        (int(w["start"]), int(w["end"]))
        for w in raw
        if float(length_m) >= float(w.get("min_length", 0))
    )
    merged: list[list[int]] = []
    for a, b in ws:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def _effective_departure(finish_h: int, windows: Sequence[tuple[int, int]]) -> int:
    """A ship finishing inside a no-movement window waits alongside until the window ends."""
    for a, b in windows:
        if a <= finish_h < b:
            return b
    return finish_h


def known_portsim_task(
    task: Mapping[str, Any], revealed_event_ids: Collection[str]
) -> dict[str, Any]:
    """Build the agent-visible PortSim task for ``revealed_event_ids`` (S-15).

    Structural withholding:
    - Always sets ``reference = {}`` and strips future ``weather`` runs.
    - Strips unrevealed ``extra`` vessels.
    - Rolls back unrevealed ``late`` / ``bunching`` ETAs to ``scheduled_eta``.
    - Zeroes unrevealed ``priority`` ``weight``, ``berth_deadline``, and ``deadline_penalty``.
    - Filters ``closed_blocks``, ``crane_outages``, and ``no_moves`` to revealed events only.
    - For v4 wind, keeps only the latest revealed forecast and writes its observed + forecast
      windows into ``rules["no_moves"]`` (never adding delay minutes).
    """
    revealed = set(revealed_event_ids)
    out = copy.deepcopy(dict(task))
    out["reference"] = {}
    for _hidden in (
        "optimal_cost",
        "optimal_objective",
        "naive_cost",
        "optimal_plan",
        "unavoidable_cost",
        "lower_bound",
        "proven_optimal",
        "solver_reference",
        "reference_status",
        "weather",
    ):
        out.pop(_hidden, None)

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
        # Strip hidden shipping-line agent parameters from agent-visible vessels.
        for hidden_vkey in ("eta_bias", "bias", "leg_nm", "before_news", "v4_arrival"):
            v.pop(hidden_vkey, None)
        visible_vessels.append(v)
    out["vessels"] = visible_vessels

    for list_key in ("closed_blocks", "crane_outages", "no_moves"):
        items = out.get(list_key) or ()
        out[list_key] = [
            copy.deepcopy(dict(item))
            for item in items
            if not item.get("event_id") or str(item["event_id"]) in revealed
        ]

    if isinstance(out.get("rules"), Mapping):
        rules = copy.deepcopy(dict(out["rules"]))
        for rkey in ("crane_outages", "no_moves"):
            if rkey in rules and isinstance(rules[rkey], list):
                rules[rkey] = [
                    item
                    for item in rules[rkey]
                    if not isinstance(item, Mapping)
                    or not item.get("event_id")
                    or str(item["event_id"]) in revealed
                ]
        # G2-P1-3: strip rules["lines"] down to public firm directory only (NEVER expose
        # bias, leg_nm, scheduled, before_news, v4_arrival, or turns).
        if "lines" in rules and isinstance(rules["lines"], Mapping):
            raw_lines = rules["lines"]
            public_firms = {
                str(k): str(v) for k, v in (raw_lines.get("firms") or {}).items()
            }
            public_ships: list[dict[str, Any]] = []
            raw_ships = raw_lines.get("ships") or ()
            if isinstance(raw_ships, Mapping):
                for k, entry in sorted(raw_ships.items(), key=lambda kv: int(kv[0])):
                    if isinstance(entry, Mapping):
                        public_ships.append(
                            {"ship": int(k), "firm": str(entry.get("firm") or "")}
                        )
            else:
                for idx, entry in enumerate(raw_ships):
                    if isinstance(entry, Mapping):
                        public_ships.append(
                            {
                                "ship": int(entry.get("ship", idx)),
                                "firm": str(entry.get("firm") or ""),
                            }
                        )
            rules["lines"] = {
                "firms": public_firms,
                "ships": public_ships,
            }
        out["rules"] = rules

    # v4 wind: keep only latest forecast and write observed + forecast windows to rules["no_moves"]
    if any(str(ev.get("kind") or ev.get("type") or "") == "forecast" for ev in visible_events):
        out = apply_known_wind(out)

    return out


class PortSimWorld:
    """In-process discrete-event PortSim berth-planning world (v1-v5)."""

    def __init__(self, task: Mapping[str, Any]) -> None:
        self._full_task: dict[str, Any] = copy.deepcopy(dict(task))
        self.rules: dict[str, Any] = dict(self._full_task.get("rules") or {"reward": 3})
        validate_reward_version(self.rules)
        self._variant: str = str(self.rules.get("variant") or "standard").strip().lower()

        raw_events = list(self._full_task.get("events") or ())
        self._has_marine: bool = bool(self.rules.get("marine")) or self._variant in (
            "marine",
            "wind",
            "lines",
        )
        self._has_wind: bool = (
            bool(self._full_task.get("weather"))
            or self._variant in ("wind", "lines")
            or any(str(ev.get("kind") or ev.get("type") or "") == "forecast" for ev in raw_events)
        )
        self._has_lines: bool = bool(self.rules.get("lines")) or self._variant == "lines"

        # v4 wind: inject 12-hourly forecast watches when a weather object is supplied.
        # P2-13: fail loudly on malformed wind packs rather than swallowing ValueError and
        # leaving true no_moves exposed.
        extra_hours: list[int] | None = None
        weather = self._full_task.get("weather")
        if weather is not None:
            if not isinstance(weather, Mapping) or not weather.get("runs"):
                raise ValueError(
                    "malformed wind pack: weather must be a mapping with non-empty 'runs'"
                )
            base_watches = schedule(
                self._full_task,
                step_hours=int(self._full_task.get("bulletin_hours", BULLETIN_HOURS)),
                leads=PORTSIM_LEADS,
                horizon_end=int(self._full_task.get("horizon_end", 48)),
            )
            base_hours = [w.hour for w in base_watches]
            all_hours = extra_watch_hours(base_hours, weather, freeze_hours=FREEZE_HOURS)
            extra_hours = all_hours
            # Build forecast notices for every watch hour not already covered by an explicit forecast
            existing_f_hours = {
                int(ev.get("hour", -1))
                for ev in raw_events
                if str(ev.get("kind") or ev.get("type") or "") == "forecast"
            }
            for h in all_hours:
                if h in existing_f_hours:
                    continue
                fe = forecast_entry(weather, h, freeze_hours=FREEZE_HOURS, validate_timing=True)
                fe["announce_hour"] = h
                raw_events.append(fe)
            self._full_task["events"] = raw_events
            # Ground-truth rules["no_moves"] from weather observed/windows (never delay minutes)
            truth_windows = weather.get("windows") or weather.get("observed") or ()
            if truth_windows and not self.rules.get("no_moves"):
                self.rules["no_moves"] = copy.deepcopy(list(truth_windows))
                self._full_task["rules"] = copy.deepcopy(self.rules)

        self.watches: list[Watch] = schedule(
            self._full_task,
            step_hours=int(self._full_task.get("bulletin_hours", BULLETIN_HOURS)),
            leads=PORTSIM_LEADS,
            horizon_end=int(self._full_task.get("horizon_end", 48)),
            extra_hours=extra_hours,
        )
        self._watch_ptr: int = 0
        self._revealed_ids: set[str] = set()
        self._revealed_by_watch: dict[int, set[str]] = {}
        self._delivered_log: list[dict[str, Any]] = []
        self._assignments: dict[str, dict[str, Any]] = {}
        self._frozen_assignments: dict[str, dict[str, Any]] = {}
        self._frozen_watch: dict[str, int] = {}
        self._move_count: int = 0
        self.planner_calls: int = 0

        self._lines: ShippingLineState | None = (
            ShippingLineState(
                lines_rules=self.rules.get("lines") or {},
                vessels=self._full_task.get("vessels") or (),
                events=self._full_task.get("events") or (),
            )
            if self._has_lines
            else None
        )
        if self._lines is not None:
            self.watches = attach_line_reports(self.watches, self._lines)

        self._deliver_current_watch()

    @property
    def has_marine(self) -> bool:
        return self._has_marine

    @property
    def has_wind(self) -> bool:
        return self._has_wind

    @property
    def has_lines(self) -> bool:
        return self._has_lines

    @property
    def lines_state(self) -> ShippingLineState | None:
        return self._lines

    @property
    def line_agent_calls(self) -> int:
        return self._lines.line_agent_calls if self._lines is not None else 0

    def line_firms(self) -> list[str]:
        return self._lines.firm_ids if self._lines is not None else []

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
                extra_notes: list[str] = []
                if self._lines is not None:
                    extra_notes = self._lines.on_news_revealed(
                        notice.event, hour=w.hour, revealed=self._revealed_ids
                    )
                text = (
                    " ".join([notice.text, *extra_notes])
                    if extra_notes
                    else notice.text
                )
                row = {
                    "event_id": notice.event_id,
                    "kind": notice.kind,
                    "delivered_hour": w.hour,
                    "event_hour": notice.event_hour,
                    "text": text,
                }
                self._delivered_log.append(row)
                delivered_now.append(row)
        self._revealed_by_watch[self._watch_ptr] = set(self._revealed_ids)
        return delivered_now

    def known_task(self) -> dict[str, Any]:
        kt = known_portsim_task(self._full_task, self._revealed_ids)
        if self._lines is not None:
            for v in kt.get("vessels") or ():
                sid = self._lines.ship_id_for_vessel(str(v["id"]))
                if sid is None:
                    continue
                v["eta"] = self._lines.known_arrival(
                    sid, hour=self.current_hour, view_eta=int(v.get("eta", 0))
                )
                v["turn"] = self._lines.known_turn(
                    sid,
                    hour=self.current_hour,
                    view_eta=int(v.get("eta", 0)),
                    revealed=self._revealed_ids,
                )
                v["agreed"] = sid in self._lines.locks
        return kt

    def _truth_task(self) -> dict[str, Any]:
        """Full truth view used at end of week (includes true observed wind & true arrivals)."""
        out = copy.deepcopy(self._full_task)
        out["reference"] = {}
        out.pop("weather", None)
        if self._has_wind:
            rules = dict(out.get("rules") or {})
            weather = self._full_task.get("weather")
            if isinstance(weather, Mapping):
                obs = weather.get("windows") or weather.get("observed") or ()
                if obs:
                    rules["no_moves"] = copy.deepcopy(list(obs))
                    out["no_moves"] = copy.deepcopy(list(obs))
            out["rules"] = rules
        return out

    def advance(self) -> dict[str, Any]:
        # Freeze assignments starting within FREEZE_HOURS of current watch before advancing
        cutoff = self.current_hour + FREEZE_HOURS
        next_watch = min(self._watch_ptr + 1, max(0, len(self.watches) - 1))
        for vid, asgn in self._assignments.items():
            if int(asgn["start_hour"]) <= cutoff and vid not in self._frozen_assignments:
                self._frozen_assignments[vid] = copy.deepcopy(asgn)
                self._frozen_watch[vid] = next_watch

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
            raise BenchError(
                f"vessel {vessel_id!r} assignment is frozen within {FREEZE_HOURS}h window"
            )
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

    def message_agent(self, agent: str, requests: Any) -> dict[str, Any]:
        """Deterministic A2A message to a shipping-line agent (v5 lines only)."""
        if self._lines is None:
            raise BenchError("message_agent is only available in PortSim lines (v5) tasks")
        kt = self.known_task()
        visible_sids: set[int] = set()
        for v in kt.get("vessels") or ():
            sid = self._lines.ship_id_for_vessel(str(v["id"]))
            if sid is not None:
                visible_sids.add(sid)
        return self._lines.message_agent(
            agent,
            requests,
            hour=self.current_hour,
            watch=self._watch_ptr,
            visible_sids=visible_sids,
            revealed=self._revealed_ids,
        )

    def marine_snapshot(self) -> dict[str, Any] | None:
        if not self._has_marine:
            return None
        kt = self.known_task()
        vessels = {str(v["id"]): v for v in kt.get("vessels") or ()}
        moves = self._collect_vessel_moves(kt, vessels)
        return step_marine_snapshot(
            kt.get("rules") or {},
            kt.get("events") or (),
            moves,
            extra_no_moves=kt.get("no_moves") or (),
        )

    def wind_snapshot(self) -> dict[str, Any] | None:
        if not self._has_wind:
            return None
        snap = step_wind_snapshot(self.known_task())
        if snap is not None:
            return snap
        return {
            "hour": self.current_hour,
            "windows": copy.deepcopy(list((self.known_task().get("rules") or {}).get("no_moves") or ())),
            "observed": [],
            "metadata": wind_manifest_metadata(),
        }

    def lines_snapshot(self) -> dict[str, Any] | None:
        if self._lines is None:
            return None
        return self._lines.snapshot(revealed=self._revealed_ids, done=self.done_watches)

    def _collect_vessel_moves(
        self,
        view: Mapping[str, Any],
        vessels: Mapping[str, Mapping[str, Any]],
        assignments: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> list[tuple[str, int, float, str]]:
        rules = view.get("rules") or {}
        top_nm = view.get("no_moves") or ()
        source = self._assignments if assignments is None else assignments
        moves: list[tuple[str, int, float, str]] = []
        for vid, asgn in source.items():
            v = vessels.get(vid)
            if v is None:
                continue
            length_m = float(v.get("length_m", 200.0))
            kind = str(v.get("ship_type") or v.get("kind") or CONTAINER)
            start_h = int(asgn["start_hour"])
            raw_end = int(asgn["end_hour"])
            nm = _vessel_no_move_windows(length_m, rules, top_nm)
            eff_end = _effective_departure(raw_end, nm)
            moves.append((vid, start_h, length_m, kind))
            moves.append((vid, eff_end, length_m, kind))
        return moves

    def _evaluate_view(
        self,
        view: Mapping[str, Any],
        *,
        truth: bool = False,
    ) -> tuple[
        dict[str, list[dict[str, Any]]],
        dict[str, float],
        float,
        dict[str, dict[str, float]],
        dict[str, dict[str, Any]],
    ]:
        """Evaluate current assignments against ``view``.

        Returns ``(problems_by_v, cost_by_v, anchor_total, cost_breakdown_by_v, evaluated_assignments)``.
        """
        vessels = {str(v["id"]): v for v in view.get("vessels") or ()}
        berths = {str(b["id"]): b for b in view.get("berths") or ()}
        rules = view.get("rules") or {}
        top_nm = view.get("no_moves") or ()

        problems_by_v: dict[str, list[dict[str, Any]]] = {vid: [] for vid in vessels}
        cost_by_v: dict[str, float] = {vid: 0.0 for vid in vessels}
        breakdown_by_v: dict[str, dict[str, float]] = {
            vid: {"arrival": 0.0, "deadline": 0.0, "other": 0.0} for vid in vessels
        }
        anchor_cost_total = 0.0

        arrivals_map: dict[str, int] = {}
        turns_map: dict[str, int] = {}
        agreed_set: set[str] = set()
        if self._lines is not None:
            arrivals_map = self._lines.arrivals_by_vessel(
                truth=truth, hour=self.current_hour, revealed=self._revealed_ids
            )
            turns_map = self._lines.turns_by_vessel(
                truth=truth, hour=self.current_hour, revealed=self._revealed_ids
            )
            agreed_set = self._lines.agreed_vessel_ids()

        nm_by_vessel: dict[str, list[tuple[int, int]]] = {
            vid: _vessel_no_move_windows(float(v.get("length_m", 200.0)), rules, top_nm)
            for vid, v in vessels.items()
        }

        # G2-P1-5: In v5 lines, port execution berths ships that arrive after their planned
        # window at the first valid hour >= actual arrival (upstream lines.executed()).
        active_assignments: dict[str, dict[str, Any]]
        if self._lines is not None and self._assignments:
            extra_fit = None
            if self._has_marine and rules.get("marine"):
                def _marine_fit(trial: dict[str, dict[str, Any]], vid: str) -> bool:
                    trial_moves = self._collect_vessel_moves(view, vessels, assignments=trial)
                    probs = charge_marine_moves(
                        rules, view.get("events") or (), trial_moves, extra_no_moves=top_nm
                    )
                    return not any(str(p.get("vessel")) == vid for p in probs)

                extra_fit = _marine_fit

            active_assignments = executed_assignments(
                vessels=vessels,
                berths=berths,
                assignments=self._assignments,
                arrivals=arrivals_map,
                turns=turns_map,
                agreed=agreed_set,
                no_move_windows_by_vessel=nm_by_vessel,
                closed_blocks=view.get("closed_blocks") or (),
                extra_fit_check=extra_fit,
            )
        else:
            active_assignments = {
                vid: copy.deepcopy(asgn) for vid, asgn in self._assignments.items()
            }

        by_berth: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
        effective_assignments: dict[str, dict[str, Any]] = {}

        for vid, v in vessels.items():
            asgn = active_assignments.get(vid)
            if asgn is None:
                problems_by_v[vid].append(
                    {"vessel": vid, "rule": RULES["missing"], "problem": "missing from the plan"}
                )
                miss_pen = float(v.get("missing_penalty", 200.0))
                cost_by_v[vid] += miss_pen
                breakdown_by_v[vid]["other"] += miss_pen
                continue

            eta = int(arrivals_map[vid]) if vid in arrivals_map else int(v.get("eta", 0))
            start_h = int(asgn["start_hour"])
            raw_end = int(asgn["end_hour"])
            nm_windows = nm_by_vessel[vid]
            eff_end = _effective_departure(raw_end, nm_windows)
            effective_assignments[vid] = {**asgn, "end_hour": eff_end}
            by_berth[str(asgn["berth_id"])].append((vid, start_h, eff_end))

            weight = float(v.get("weight", 1.0))

            # v4 wind / gale no-movement windows check (NEVER delay minutes!)
            for a, b in nm_windows:
                if a <= start_h < b:
                    problems_by_v[vid].append(
                        {
                            "vessel": vid,
                            "rule": RULES["no_move"],
                            "hour": start_h,
                            "problem": f"berths at hour {start_h}, inside the no-movement window {a}-{b}",
                        }
                    )

            if start_h < eta:
                problems_by_v[vid].append(
                    {
                        "vessel": vid,
                        "rule": RULES["arrival"],
                        "problem": f"berths at hour {start_h} but cannot arrive before hour {eta}",
                    }
                )
                arr_pen = float(eta - start_h) * 25.0
                cost_by_v[vid] += arr_pen
                breakdown_by_v[vid]["arrival"] += arr_pen
            else:
                if self._lines is not None:
                    sections = int(v.get("sections", 1))
                    a_wait = float(anchor_wait_cost(sections, eta, start_h))
                    anchor_cost_total += a_wait
                    cost_by_v[vid] += a_wait
                    breakdown_by_v[vid]["other"] += a_wait
                    # If vessel also has a planned due departure, add lateness over due
                    if v.get("due") is not None and eff_end > int(v["due"]):
                        due_pen = float(sections * (eff_end - int(v["due"])) * weight)
                        cost_by_v[vid] += due_pen
                        breakdown_by_v[vid]["other"] += due_pen
                else:
                    wait_c = float(start_h - eta) * weight
                    cost_by_v[vid] += wait_c
                    breakdown_by_v[vid]["other"] += wait_c
                    if eff_end > raw_end:
                        # Extended alongside stay due to no_moves window on departure
                        ext_c = float(eff_end - raw_end) * weight
                        cost_by_v[vid] += ext_c
                        breakdown_by_v[vid]["other"] += ext_c

            deadline = v.get("berth_deadline")
            if deadline is not None and eff_end > int(deadline):
                dl_pen = float(eff_end - int(deadline)) * float(v.get("deadline_penalty", 10.0))
                cost_by_v[vid] += dl_pen
                breakdown_by_v[vid]["deadline"] += dl_pen

            max_cranes = int(berths.get(str(asgn["berth_id"]), {}).get("max_cranes", 4))
            if int(asgn["cranes"]) > max_cranes:
                problems_by_v[vid].append(
                    {
                        "vessel": vid,
                        "rule": RULES["cranes"],
                        "problem": f"gets {asgn['cranes']} cranes (max {max_cranes})",
                    }
                )

            for cb in view.get("closed_blocks") or ():
                if str(cb.get("berth_id")) == str(asgn["berth_id"]) and not (
                    eff_end <= int(cb["start"]) or start_h >= int(cb["end"])
                ):
                    problems_by_v[vid].append(
                        {
                            "vessel": vid,
                            "rule": RULES["closed"],
                            "problem": f"overlaps closed sections during hours {cb['start']}-{cb['end']}",
                        }
                    )

        # Berth overlap checks
        for berth_id, items in by_berth.items():
            ordered = sorted(items, key=lambda x: (x[1], x[0]))
            for (va, _sa, ea), (vb, sb, _eb) in itertools.pairwise(ordered):
                if ea > sb:
                    problems_by_v[vb].append(
                        {
                            "vessel": vb,
                            "rule": RULES["alongside"],
                            "berth": berth_id,
                            "problem": f"overlaps {va} (alongside) on berth {berth_id}",
                        }
                    )

        # v3 marine: shared pilots & tugs hourly capacity check
        if self._has_marine and rules.get("marine"):
            vessel_moves = self._collect_vessel_moves(view, vessels, assignments=active_assignments)
            marine_probs = charge_marine_moves(
                rules,
                view.get("events") or (),
                vessel_moves,
                extra_no_moves=top_nm,
            )
            for mp in marine_probs:
                vid = str(mp["vessel"])
                if vid in problems_by_v:
                    problems_by_v[vid].append(mp)

        # v5 lines: FCFS queue rule check
        if self._lines is not None and effective_assignments:
            q_probs = check_fcfs_queue(
                vessels=vessels,
                assignments=effective_assignments,
                turns=turns_map,
                agreed=agreed_set,
                arrivals=arrivals_map,
                no_move_windows_by_vessel=nm_by_vessel,
                closed_blocks=view.get("closed_blocks") or (),
                first_section=view.get("first_section"),
                last_section=view.get("last_section"),
            )
            for qp in q_probs:
                vid = str(qp["vessel"])
                if vid in problems_by_v:
                    problems_by_v[vid].append(qp)

        return problems_by_v, cost_by_v, anchor_cost_total, breakdown_by_v, effective_assignments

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
        """Compute charged vs excused costs and constraint problems across v1-v5."""
        target_view = (
            self._truth_task() if (self._has_wind or self._has_lines) and self.done_watches else self.known_task()
        )
        vessels = {str(v["id"]): v for v in target_view.get("vessels") or ()}
        probs_by_v, cost_by_v, anchor_total, breakdown_by_v, eval_assignments = self._evaluate_view(
            target_view, truth=bool((self._has_wind or self._has_lines) and self.done_watches)
        )

        charged_problems: list[dict[str, Any]] = []
        excused_problems_out: list[dict[str, Any]] = []
        excused_vessels: set[str] = set()
        charged_cost = 0.0
        excused_cost = 0.0

        if self._has_wind:
            decided_watch: dict[str, int] = {
                vid: (
                    max(0, self._frozen_watch[vid] - 1)
                    if vid in self._frozen_watch
                    else self._watch_ptr
                )
                for vid in vessels
            }

            def _eval_at_watch(w_idx: int) -> tuple[dict[str, list[dict[str, Any]]], dict[str, float]]:
                rev = self._revealed_by_watch.get(w_idx, set())
                past_view = known_portsim_task(self._full_task, rev)
                p_map, c_map, _, _, _ = self._evaluate_view(past_view, truth=False)
                return p_map, c_map

            exc_pairs, exc_cost_map = compute_wind_excuses(
                vessel_ids=list(vessels.keys()),
                decided_watch=decided_watch,
                target_problems_by_vessel=probs_by_v,
                target_cost_by_vessel=cost_by_v,
                eval_at_watch=_eval_at_watch,
            )
            for vid in vessels:
                waived = min(float(cost_by_v[vid]), float(exc_cost_map.get(vid, 0.0)))
                excused_cost += waived
                charged_cost += max(0.0, float(cost_by_v[vid]) - waived)
                for p in probs_by_v[vid]:
                    if (vid, str(p["rule"])) in exc_pairs:
                        excused_problems_out.append(p)
                        excused_vessels.add(vid)
                    else:
                        charged_problems.append(p)
        else:
            # G2-P1-4: exact v1/v2 per-component excusal (arrival penalty and deadline penalty
            # excused independently for any excused vessel, wait/other cost always charged).
            excused_vessels = self.excuse()
            for vid in vessels:
                v_probs = probs_by_v[vid]
                is_excused = vid in excused_vessels
                bd = breakdown_by_v[vid]
                if is_excused:
                    excused_cost += bd["arrival"] + bd["deadline"]
                    charged_cost += bd["other"]
                else:
                    charged_cost += float(cost_by_v[vid])
                for p in v_probs:
                    if is_excused and p["rule"] in (RULES["arrival"], RULES["closed"]):
                        excused_problems_out.append(p)
                    else:
                        charged_problems.append(p)

        charged_cost += float(self._move_count * MOVE_PENALTY)
        total_vessels = max(1, len(vessels))
        dirty_vessels = {str(p["vessel"]) for p in charged_problems if "vessel" in p}
        clean_fraction = max(0.0, (total_vessels - len(dirty_vessels)) / float(total_vessels))
        feasible = len(charged_problems) == 0

        out: dict[str, Any] = {
            "feasible": feasible,
            "charged_cost": round(charged_cost, 4),
            "excused_cost": round(excused_cost, 4),
            "move_count": self._move_count,
            "clean_fraction": round(clean_fraction, 4),
            "charged_problems": charged_problems,
            "excused_problems": excused_problems_out,
            "excused_vessels": sorted(excused_vessels),
        }
        if self._lines is not None:
            out["anchor_wait_cost"] = round(anchor_total, 4)
            out["executed_assignments"] = copy.deepcopy(eval_assignments)
        return out

    def audit(self) -> dict[str, Any]:
        base = audit_watch_log(
            self.watches,
            self._delivered_log,
            freeze_hours=FREEZE_HOURS,
            untimed_kinds=LINE_REPORTS if self._lines is not None else (),
        )
        if self._lines is not None:
            lock_probs = self._lines.audit_locks()
            if lock_probs:
                problems = list(base["problems"]) + lock_probs
                return {"ok": False, "problems": problems}
        return base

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
