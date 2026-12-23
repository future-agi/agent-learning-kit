"""PortSim v5 A2A shipping-line agents: deterministic protocol, role isolation, FCFS queue.

Pure stdlib, zero LLM calls (deterministic replay: same messages -> identical replies).
Ported from FineEnvs:
- ``07-simulation-environments/portsim-live/envs/port_week/core/port_week_core/lines.py``
- ``07-simulation-environments/portsim-v1/envs/berth_planning/agentenv/agent/agent.py:117-133``
- ``07-simulation-environments/portsim-v1/envs/berth_planning/agentenv/line_agent/agent.py``
- ``07-simulation-environments/portsim-live/envs/port_week/agentenv/port_week_agentenv/contract.py``

Role isolation invariant:
    The planner NEVER sees ``port_notice``, ``ship_status``, or ``agree_arrival``.
    The planner interacts with shipping lines solely through ``message_agent``, and
    internal line-agent tool calls never count against the planner's turn budget.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from .clock import Notice, Watch

CRUISE_KN = 17
SLOWEST_KN = 10
STRETCH = CRUISE_KN / SLOWEST_KN  # 1.7
REPORT_LEADS: tuple[int, int] = (48, 24)
CALL_LEAD = 1
ETA_ERROR = 0.2
ETA_HORIZON = 72
COMMIT_LEAD = 48
DISPATCH_HOURS = 168
MAX_REQUESTS = 20

SPEAKER = "Ship's agent"
REPORTS: tuple[str, str] = ("eta", "call")
NEWS_ETA: tuple[str, str, str] = ("late", "bunching", "extra")
COMMIT_REFUSAL_PREFIX = "can't commit yet: "

MESSAGE_TOOL = "message_agent"
MESSAGE_DESCRIPTION = (
    "Message a ship's agent, the firm that deals with the port for its line: ask for its "
    "ships' ETAs or request arrival hours, several of its ships in one message. Each "
    "request gets the agent's reply."
)

# Role-isolated internal tools that the planner MUST NEVER see or invoke directly
HIDDEN_PLANNER_TOOLS: frozenset[str] = frozenset({"port_notice", "ship_status", "agree_arrival"})

USAGE = (
    'send {"requests": [{"ship": 7, "ask": "eta", "request_arrival": null}, '
    '{"ship": 9, "ask": null, "request_arrival": 130}]}: one entry per ship, '
    "asking for its ETA or requesting an arrival hour"
)


def message_agent_tool_schema(agents: Sequence[str]) -> dict[str, Any]:
    """Exact strict JSON Schema for ``message_agent`` (upstream ``agent.py:117-133``)."""
    request_item: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ship", "ask", "request_arrival"],
        "properties": {
            "ship": {"type": "integer", "description": "ship id from the table"},
            "ask": {
                "type": ["string", "null"],
                "enum": ["eta", None],
                "description": '"eta" to ask for the ship\'s ETA; null when requesting an arrival',
            },
            "request_arrival": {
                "type": ["integer", "null"],
                "description": (
                    "the hour you request the ship arrive at; null when asking for its ETA"
                ),
            },
        },
    }
    parameters: dict[str, Any] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["agent", "requests"],
        "properties": {
            "agent": {
                "type": "string",
                "enum": sorted(str(a) for a in agents),
                "description": "the ship's agent, by its id",
            },
            "requests": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_REQUESTS,
                "items": request_item,
                "description": (
                    '[{"ship": 7, "ask": "eta", "request_arrival": null}, '
                    '{"ship": 9, "ask": null, "request_arrival": 130}, ...]'
                ),
            },
        },
    }
    return {
        "type": "function",
        "function": {
            "name": MESSAGE_TOOL,
            "description": MESSAGE_DESCRIPTION,
            "parameters": parameters,
        },
    }


def leg_hours(leg_nm: float | None) -> float | None:
    return None if leg_nm is None else float(leg_nm) / float(CRUISE_KN)


def departure_hour(arrival: int, leg_nm: float | None) -> float | None:
    leg = leg_hours(leg_nm)
    return None if leg is None else float(arrival) - leg


def slowest_arrival(hour: int, arrival: int, leg_nm: float | None) -> int:
    """Latest arrival hour achievable by slowing from ``CRUISE_KN`` (17) to ``SLOWEST_KN`` (10)."""
    dep = departure_hour(arrival, leg_nm)
    start = float(hour) if dep is None else max(float(hour), dep)
    return math.floor(start + (float(arrival) - start) * STRETCH + 1e-9)


def estimate_eta(hour: int, arrival: int, bias: float, leg_nm: float | None) -> int:
    """Firm's ETA estimate at ``hour``: off by up to ``ETA_ERROR * bias * min(left, 72)``."""
    a = int(arrival)
    h = int(hour)
    if a - h <= CALL_LEAD:
        return a
    eta = a - round(ETA_ERROR * float(bias) * min(a - h, ETA_HORIZON))
    return min(max(h + 1, eta), slowest_arrival(h, a, leg_nm))


def can_commit(hour: int, arrival: int, bias: float, leg_nm: float | None) -> bool:
    """True once the ship has sailed from its previous port OR its ETA is within ``COMMIT_LEAD`` (48h)."""
    dep = departure_hour(arrival, leg_nm)
    return dep is None or float(hour) >= dep or (
        estimate_eta(hour, arrival, bias, leg_nm) - int(hour) <= COMMIT_LEAD
    )


def anchor_wait_cost(sections: int, arrival: int, berth_hour: int) -> int:
    """Anchor waiting penalty: ``sections * (berth_hour - arrival)`` for waiting ships."""
    return int(sections) * max(0, int(berth_hour) - int(arrival))


def format_reply_sentence(reply: Mapping[str, Any]) -> str:
    """Human-readable deterministic reply text matching upstream ``line_agent.sentence``."""
    who = f"{reply['name']} (ship {reply['ship']})" if "name" in reply else f"ship {reply.get('ship')}"
    if "error" in reply:
        return f"{who}: {reply['error']}"
    if "arrived" in reply:
        return f"{who} arrived at hour {reply['arrived']}; its turn is hour {reply['turn']}."
    if reply.get("agreed_before"):
        return f"{who}: ETA hour {reply['eta']}, as agreed; its turn is hour {reply['turn']}."
    if reply.get("agreed") is True:
        slow = ", reducing speed" if reply.get("slowing") else ""
        return (
            f"{who} will arrive at hour {reply['arrival']}{slow}; "
            f"it keeps its turn, hour {reply['turn']}."
        )
    if reply.get("agreed") is False and "eta" in reply:
        reason = str(reply["reason"]).removeprefix(COMMIT_REFUSAL_PREFIX)
        return (
            f"{who} can't commit to hour {reply.get('asked')} yet: "
            f"{reason}; ETA hour {reply['eta']}."
        )
    if reply.get("agreed") is False:
        offer = (
            f"; it can arrive at hour {reply['earliest']} at the earliest"
            if "earliest" in reply
            else f"; it can arrive at hour {reply['latest']} at the latest"
            if "latest" in reply
            else ""
        )
        kept = (
            f"; it still arrives at hour {reply['agreed_arrival']}, as agreed"
            if "agreed_arrival" in reply
            else ""
        )
        return f"{who} can't make hour {reply.get('asked')}: {reply['reason']}{offer}{kept}."
    return f"{who}: ETA hour {reply['eta']}."


def _quay_room_clear(
    sections: int,
    hour: int,
    stay: int,
    *,
    closed_blocks: Sequence[Mapping[str, Any]],
    first_section: int,
    last_section: int,
) -> bool:
    shut = [
        (int(b["first"]), int(b["last"]) + 1)
        for b in closed_blocks
        if "first" in b
        and "last" in b
        and int(b["start"]) < hour + stay
        and hour < int(b["end"])
    ]
    if not shut:
        return True
    return any(
        not any(x < hi and lo < x + sections for lo, hi in shut)
        for x in range(first_section, last_section - sections + 2)
    )


def check_fcfs_queue(
    *,
    vessels: Mapping[str, Mapping[str, Any]],
    assignments: Mapping[str, Mapping[str, Any]],
    turns: Mapping[str, int],
    agreed: Collection[str],
    arrivals: Mapping[str, int],
    no_move_windows_by_vessel: Mapping[str, Sequence[tuple[int, int]]] | None = None,
    closed_blocks: Sequence[Mapping[str, Any]] = (),
    first_section: int | None = None,
    last_section: int | None = None,
) -> list[dict[str, Any]]:
    """Enforce the FCFS queue rule (upstream ``lines._queued``).

    No ship ``y`` may start berthing at ``ty`` while an earlier-turn ship ``x``
    (``turns[x] < turns[y]``) with an agreed arrival waits at anchor at ``ty``
    (``arrivals[x] <= ty < berth_hour[x]``), unless ``x`` is held by wind or
    closures leave no clear stretch of quay for ``x``.
    """
    agreed_set = set(agreed)
    nm_map = no_move_windows_by_vessel or {}
    starts = {
        vid: int(asgn["start_hour"])
        for vid, asgn in assignments.items()
        if vid in vessels and "start_hour" in asgn
    }
    ordered_by_turn = sorted(starts.keys(), key=lambda x: (int(turns.get(x, 0)), x))

    problems: list[dict[str, Any]] = []
    for y, ty in sorted(starts.items()):
        turn_y = int(turns.get(y, 0))
        for x in ordered_by_turn:
            if int(turns.get(x, 0)) >= turn_y:
                break
            if x not in agreed_set:
                continue
            arr_x = int(arrivals.get(x, 0))
            start_x = starts[x]
            if not (arr_x <= ty < start_x):
                continue
            if any(a <= ty < b for a, b in nm_map.get(x, ())):
                continue
            if first_section is not None and last_section is not None and closed_blocks:
                vx = vessels[x]
                sec_x = int(vx.get("sections", 1))
                stay_x = max(
                    1,
                    int(assignments[x].get("end_hour", start_x + int(vx.get("duration", 1))))
                    - start_x,
                )
                if not _quay_room_clear(
                    sec_x,
                    ty,
                    stay_x,
                    closed_blocks=closed_blocks,
                    first_section=first_section,
                    last_section=last_section,
                ):
                    continue
            x_label = str(vessels[x].get("name") or x)
            x_sid = vessels[x].get("ship_id", x)
            msg = (
                f"berths at hour {ty} while ship {x_sid} {x_label}, "
                f"earlier in the queue, waits at anchor"
            )
            problems.append({"vessel": y, "rule": "queue", "hour": ty, "problem": msg})
            break
    return problems


def executed_assignments(
    *,
    vessels: Mapping[str, Mapping[str, Any]],
    berths: Mapping[str, Mapping[str, Any]],
    assignments: Mapping[str, Mapping[str, Any]],
    arrivals: Mapping[str, int],
    turns: Mapping[str, int],
    agreed: Collection[str],
    no_move_windows_by_vessel: Mapping[str, Sequence[tuple[int, int]]] | None = None,
    closed_blocks: Sequence[Mapping[str, Any]] = (),
    extra_fit_check: Callable[[dict[str, dict[str, Any]], str], bool] | None = None,
) -> dict[str, dict[str, Any]]:
    """Port of upstream ``lines.executed()`` (``lines.py:239-303``).

    A ship that arrives before its planned berth window waits at anchor for it. A ship
    that arrives *after* its planned berth window starts (e.g., because the planner followed
    an optimistic line-agent ETA) is berthed by the port at the first hour >= its actual
    arrival when a free berth fits it, with the same cranes, without overlapping any other
    vessel's window or closed block, without violating no-movement windows or the FCFS queue
    rule for earlier agreed ships, and without introducing new marine shortages. Nobody else
    moves. If no such hour exists within ``DISPATCH_HOURS`` (168h), slides the window to the
    ship's arrival (or first hour clear of wind).
    """
    nm_map = no_move_windows_by_vessel or {}
    agreed_set = set(agreed)
    berth_order = list(berths.keys())

    def _eff_end(vid: str, start_h: int, dur: int) -> int:
        raw_end = start_h + dur
        for a, b in nm_map.get(vid, ()):
            if a <= raw_end < b:
                return b
        return raw_end

    def _slid(vid: str, asgn: Mapping[str, Any]) -> dict[str, Any]:
        dur = max(1, int(asgn["end_hour"]) - int(asgn["start_hour"]))
        start = int(arrivals[vid])
        nm = nm_map.get(vid, ())
        while any(a <= start < b for a, b in nm):
            start += 1
        return {
            **dict(asgn),
            "start_hour": start,
            "end_hour": start + dur,
        }

    late = {
        vid
        for vid, asgn in assignments.items()
        if vid in vessels and vid in arrivals and int(asgn["start_hour"]) < int(arrivals[vid])
    }
    out: dict[str, dict[str, Any]] = {
        vid: copy.deepcopy(dict(asgn)) for vid, asgn in assignments.items() if vid not in late
    }
    if not late:
        return out

    min_arr = min(int(arrivals[vid]) for vid in late)
    max_arr = max(int(arrivals[vid]) for vid in late)

    for hour in range(min_arr, max_arr + DISPATCH_HOURS + 1):
        pending = sorted(
            (vid for vid in late if vid not in out and int(arrivals[vid]) <= hour),
            key=lambda vid: (int(turns.get(vid, 0)), vid),
        )
        if not pending:
            if len(out) == len(assignments):
                break
            continue

        for vid in pending:
            asgn = assignments[vid]
            arr_h = int(arrivals[vid])
            if hour == arr_h + DISPATCH_HOURS:
                out[vid] = _slid(vid, asgn)
                continue
            nm = nm_map.get(vid, ())
            if any(a <= hour < b for a, b in nm):
                continue

            # FCFS queue check: no earlier-turn agreed ship waiting at anchor at `hour`
            turn_v = int(turns.get(vid, 0))
            blocked_by_queue = False
            for other_vid in agreed_set:
                if other_vid == vid or other_vid not in vessels:
                    continue
                if int(turns.get(other_vid, 0)) >= turn_v:
                    continue
                other_arr = int(arrivals.get(other_vid, 0))
                if other_vid in out:
                    other_start: float = float(out[other_vid]["start_hour"])
                elif other_vid in late:
                    other_start = math.inf
                else:
                    continue
                if other_arr <= hour < other_start and not any(
                    a <= hour < b for a, b in nm_map.get(other_vid, ())
                ):
                    blocked_by_queue = True
                    break
            if blocked_by_queue:
                continue

            dur = max(1, int(asgn["end_hour"]) - int(asgn["start_hour"]))
            cranes = int(asgn["cranes"])
            planned_berth = str(asgn["berth_id"])
            candidate_berths = [planned_berth] + [b for b in berth_order if b != planned_berth]
            eff_end = _eff_end(vid, hour, dur)

            placed: dict[str, Any] | None = None
            for bid in candidate_berths:
                b_info = berths.get(bid)
                if b_info is not None and cranes > int(b_info.get("max_cranes", 4)):
                    continue
                # Check closed blocks on this berth
                if any(
                    str(cb.get("berth_id")) == bid
                    and not (eff_end <= int(cb["start"]) or hour >= int(cb["end"]))
                    for cb in closed_blocks
                ):
                    continue
                # Check alongside overlap with already placed ships on this berth
                overlap = False
                for other_vid, other_asgn in out.items():
                    if str(other_asgn.get("berth_id")) != bid:
                        continue
                    o_start = int(other_asgn["start_hour"])
                    o_dur = max(1, int(other_asgn["end_hour"]) - o_start)
                    o_end = _eff_end(other_vid, o_start, o_dur)
                    if not (eff_end <= o_start or hour >= o_end):
                        overlap = True
                        break
                if overlap:
                    continue
                cand = {
                    **dict(asgn),
                    "berth_id": bid,
                    "start_hour": hour,
                    "end_hour": hour + dur,
                }
                if extra_fit_check is not None:
                    trial = dict(out)
                    trial[vid] = cand
                    if not extra_fit_check(trial, vid):
                        continue
                placed = cand
                break

            if placed is not None:
                out[vid] = placed
        if len(out) == len(assignments):
            break

    return out


def _opening_reports(made: list[tuple[int, str, int, str]]) -> list[tuple[int, str, int, str]]:
    """Reports made during the week (> 0), plus the latest made before hour 0 which opens it."""
    before = [m for m in made if m[0] <= 0]
    return [m for m in made if m[0] > 0] + ([max(before)] if before else [])


def attach_line_reports(
    watches: Sequence[Watch],
    line_state: ShippingLineState,
) -> list[Watch]:
    """Attach 48h/24h ETA reports (``REPORT_LEADS``) and 1h arrival calls (``CALL_LEAD``)
    onto the existing watch schedule without adding new watches (upstream ``lines.timetable``).
    """
    if not watches:
        return list(watches)
    hours = [w.hour for w in watches]

    # Map ship_id -> hour of watch that first brings its own late/bunching/extra news
    news_hours: dict[int, int] = {}
    for w in watches:
        for n in w.notices:
            if n.kind in NEWS_ETA:
                ev = n.event
                sids: list[int] = []
                if n.kind == "bunching":
                    sids = [int(s) for s in ev.get("ships") or ()]
                elif "ship" in ev:
                    sids = [int(ev["ship"])]
                elif "vessel_id" in ev:
                    sid = line_state.ship_id_for_vessel(str(ev["vessel_id"]))
                    if sid is not None:
                        sids = [sid]
                else:
                    sids = [
                        s for s, eid in line_state._news.items() if eid == n.event_id
                    ]
                for sid in sids:
                    news_hours[sid] = max(news_hours.get(sid, w.hour), w.hour)

    reports_by_watch: dict[int, list[Notice]] = {idx: [] for idx in range(len(watches))}
    for sid in sorted(line_state._vessels):
        arrival = line_state._true_arrival(sid)
        sm = line_state._meta[sid]
        bias = float(sm.get("bias", 0.0))
        leg_nm = sm.get("leg_nm")
        firm_id = str(sm.get("firm") or "")
        speaker = line_state.firm_name(firm_id) if firm_id else SPEAKER
        ship_name = str(line_state._vessels[sid].get("name") or line_state._sid_to_vid[sid])

        made: list[tuple[int, str, int, str]] = [
            (arrival - lead, "eta", lead, "") for lead in REPORT_LEADS
        ] + [(arrival - CALL_LEAD, "call", CALL_LEAD, "")]

        if sid in news_hours:
            n_hour = news_hours[sid]
            made = [m for m in made if m[0] > n_hour]
            planned = line_state._before_news(sid)
            if planned is not None:
                pre_made = _opening_reports(
                    [(planned - lead, "eta", lead, "-plan") for lead in REPORT_LEADS]
                )
                made += [
                    m
                    for m in pre_made
                    if next((h for h in hours if h >= m[0]), n_hour) < n_hour
                ]
        else:
            made = _opening_reports(made)

        for r_hour, kind, lead, tag in made:
            watch_idx = next((idx for idx, h in enumerate(hours) if h >= r_hour), None)
            if watch_idx is None:
                continue
            at = max(r_hour, 0)
            target_arrival = (
                line_state._before_news(sid)
                if tag and line_state._before_news(sid) is not None
                else arrival
            )
            eta_val = (
                int(target_arrival)
                if kind == "call"
                else estimate_eta(at, int(target_arrival), bias, leg_nm)
            )
            event = {
                "type": kind,
                "kind": kind,
                "ship": sid,
                "hour": at,
                "lead": lead,
                "eta": eta_val,
            }
            if kind == "call":
                text = (
                    f"{ship_name} (ship {sid}) calls in: at buoy S, arriving hour {eta_val}."
                )
            else:
                text = f"{ship_name} (ship {sid}): ETA hour {eta_val}, as of hour {at}."
            reports_by_watch[watch_idx].append(
                Notice(
                    event_id=f"{kind}-{sid}-{lead}{tag}",
                    index=-1,
                    kind=kind,
                    speaker=speaker,
                    hour=hours[watch_idx],
                    event_hour=int(target_arrival),
                    text=text,
                    event=event,
                )
            )

    return [
        Watch(
            w.index,
            w.hour,
            w.notices
            + tuple(sorted(reports_by_watch[idx], key=lambda n: (n.hour, n.event_id))),
        )
        for idx, w in enumerate(watches)
    ]


class ShippingLineState:
    """Deterministic in-process shipping-line A2A state machine (no LLM).

    Manages per-firm ship status queries, arrival-time agreements, ETA floor raising
    on too-early refusals, speed-stretch reachability, and news-driven agreement
    retention/lapse. Tracks ``line_agent_calls`` separately from planner budget.
    """

    def __init__(
        self,
        *,
        lines_rules: Mapping[str, Any],
        vessels: Sequence[Mapping[str, Any]],
        events: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self._firms: dict[str, str] = {
            str(k): str(v) for k, v in (lines_rules.get("firms") or {}).items()
        }
        self._sid_to_vid: dict[int, str] = {}
        self._vid_to_sid: dict[str, int] = {}
        self._vessels: dict[int, dict[str, Any]] = {}
        self._meta: dict[int, dict[str, Any]] = {}

        raw_ship_meta = lines_rules.get("ships") or ()
        meta_by_sid: dict[int, dict[str, Any]] = {}
        if isinstance(raw_ship_meta, Mapping):
            for k, v in raw_ship_meta.items():
                meta_by_sid[int(k)] = dict(v)
        else:
            for idx, entry in enumerate(raw_ship_meta):
                d = dict(entry)
                sid = int(d.get("ship", idx))
                meta_by_sid[sid] = d

        for idx, v in enumerate(vessels):
            sid = int(v.get("ship_id", idx))
            vid = str(v["id"])
            self._sid_to_vid[sid] = vid
            self._vid_to_sid[vid] = sid
            self._vessels[sid] = copy.deepcopy(dict(v))
            sm = dict(meta_by_sid.get(sid) or {})
            if "firm" not in sm:
                sm["firm"] = str(
                    v.get("firm") or (next(iter(self._firms)) if self._firms else "line-0")
                )
            sm.setdefault("leg_nm", v.get("leg_nm"))
            sm.setdefault("bias", float(v.get("eta_bias", 0.0)))
            sm.setdefault("scheduled", v.get("scheduled_eta"))
            sm.setdefault(
                "before_news",
                v.get("before_news", v.get("scheduled_eta") if v.get("late_event_id") else None),
            )
            self._meta[sid] = sm
            if sm["firm"] not in self._firms:
                self._firms[sm["firm"]] = sm["firm"]

        # Map ship_id -> news event_id for delayed / bunched ships
        self._news: dict[int, str] = {}
        for v in vessels:
            sid = self._vid_to_sid[str(v["id"])]
            if v.get("late_event_id"):
                self._news[sid] = str(v["late_event_id"])
        for ev in events:
            ekind = str(ev.get("kind") or ev.get("type") or "")
            eid = str(ev.get("event_id") or "")
            if not eid:
                continue
            if ekind == "late" and "ship" in ev:
                self._news[int(ev["ship"])] = eid
            elif ekind == "bunching" and "ships" in ev:
                for s in ev["ships"]:
                    self._news[int(s)] = eid

        self.locks: dict[int, tuple[float, float, int]] = {}
        self.told: dict[int, tuple[int, int]] = {}
        self.arrived: set[int] = set()
        self.floor: dict[int, int] = {}
        self.paces: dict[int, list[tuple[float, float]]] = {}
        self.resumed: dict[int, int] = {}
        self.exchanges: list[dict[str, Any]] = []
        self.line_agent_calls: int = 0

    @property
    def firm_ids(self) -> list[str]:
        return sorted(self._firms.keys())

    def firm_name(self, firm_id: str) -> str:
        return self._firms.get(firm_id, firm_id)

    def ship_id_for_vessel(self, vessel_id: str) -> int | None:
        return self._vid_to_sid.get(str(vessel_id))

    def vessel_id_for_ship(self, sid: int) -> str | None:
        return self._sid_to_vid.get(int(sid))

    def _true_arrival(self, sid: int) -> int:
        return int(self._vessels[sid].get("eta", self._vessels[sid].get("arrival", 0)))

    def _before_news(self, sid: int) -> int | None:
        val = self._meta[sid].get("before_news")
        return None if val is None else int(val)

    def _pending(self, sid: int, revealed: Collection[str]) -> bool:
        return sid in self._news and self._news[sid] not in revealed

    def actual_arrival(self, sid: int) -> int:
        if sid in self.locks:
            return self.locks[sid][2]
        return self.resumed.get(sid, self._true_arrival(sid))

    def basis(self, sid: int, revealed: Collection[str]) -> int:
        bn = self._before_news(sid)
        if self._pending(sid, revealed) and bn is not None:
            return bn
        return self.resumed.get(sid, self._true_arrival(sid))

    def queue_turn(self, sid: int, revealed: Collection[str]) -> int:
        bn = self._before_news(sid)
        if self._pending(sid, revealed) and bn is not None:
            return bn
        return self._true_arrival(sid)

    def _tell(self, sid: int, as_of: int, eta: int) -> None:
        if sid not in self.locks and (sid not in self.told or self.told[sid][0] <= as_of):
            self.told[sid] = (int(as_of), int(eta))

    def remaining(
        self,
        sid: int,
        hour: int,
        *,
        revealed: Collection[str],
        arrival: int | None = None,
    ) -> tuple[float, float]:
        a = self.basis(sid, revealed) if arrival is None else int(arrival)
        leg_nm = self._meta[sid].get("leg_nm")
        dep = departure_hour(a, leg_nm)
        start = float(hour) if dep is None else max(float(hour), dep)
        if sid in self.locks and arrival is None:
            ref, left, at = self.locks[sid]
            start = max(start, ref)
            return start, left * (float(at) - start) / (float(at) - ref) if at > ref else 0.0
        return start, float(a) - start

    def reach(
        self,
        sid: int,
        hour: int,
        *,
        revealed: Collection[str],
        arrival: int | None = None,
    ) -> tuple[int, int]:
        start, left = self.remaining(sid, hour, revealed=revealed, arrival=arrival)
        return math.ceil(start + left - 1e-9), math.floor(start + left * STRETCH + 1e-9)

    def _progress(self, sid: int, hour: int, truth: int) -> tuple[float, float]:
        segments = self.paces[sid]
        dep = departure_hour(truth, self._meta[sid].get("leg_nm"))
        since = segments[0][0] if dep is None else max(segments[0][0], dep)
        start = max(float(hour), since)
        ends = [begin for begin, _ in segments[1:]] + [start]
        sailed = sum(
            pace * max(0.0, min(end, start) - max(begin, since))
            for (begin, pace), end in zip(segments, ends, strict=True)
        )
        return start, float(truth) - since - sailed

    def on_news_revealed(
        self,
        event: Mapping[str, Any],
        *,
        hour: int,
        revealed: Collection[str],
    ) -> list[str]:
        """Handle a revealed ``late``/``bunching``/``extra``/``eta``/``call`` event."""
        ekind = str(event.get("kind") or event.get("type") or "")
        if ekind in ("eta", "call") and "ship" in event and "eta" in event:
            sid = int(event["ship"])
            if sid in self._vessels:
                as_of = int(event.get("hour", hour))
                self._tell(sid, as_of, int(event["eta"]))
                if ekind == "call" and int(hour) >= self.actual_arrival(sid):
                    self.arrived.add(sid)
            return []
        if ekind == "extra" and "ship" in event and "eta" in event:
            self._tell(int(event["ship"]), hour, int(event["eta"]))
            return []
        if ekind not in ("late", "bunching"):
            return []
        sids: list[int] = []
        if ekind == "late":
            if "ship" in event:
                sids = [int(event["ship"])]
            elif "vessel_id" in event and str(event["vessel_id"]) in self._vid_to_sid:
                sids = [self._vid_to_sid[str(event["vessel_id"])]]
            else:
                eid = str(event.get("event_id") or "")
                sids = [s for s, n_eid in self._news.items() if n_eid == eid]
        elif ekind == "bunching":
            sids = [int(s) for s in event.get("ships") or ()]

        notes: list[str] = []
        for sid in sids:
            if sid not in self._vessels:
                continue
            truth = self._true_arrival(sid)
            before = self._before_news(sid)
            if before is None:
                before = truth
            bias = float(self._meta[sid].get("bias", 0.0))
            leg_nm = self._meta[sid].get("leg_nm")
            last = max(estimate_eta(hour, before, bias, leg_nm), self.floor.pop(sid, 0))
            eta_val = min(
                max(hour + 1, last + truth - before),
                slowest_arrival(hour, truth, leg_nm),
            )
            if sid in self.locks:
                at = self.locks[sid][2]
                start, left = self._progress(sid, hour, truth)
                earliest = math.ceil(start + left - 1e-9)
                latest = math.floor(start + left * STRETCH + 1e-9)
                if earliest <= at <= latest:
                    self.locks[sid] = (start, left, at)
                    self.paces[sid] = [(start, left / (at - start) if at > start else 1.0)]
                    eta_val = at
                    notes.append(f"The earlier agreement for ship {sid} stands (hour {at}).")
                    continue
                del self.locks[sid]
                self.paces.pop(sid, None)
                if earliest > truth:
                    self.resumed[sid] = earliest
                eta_val = max(estimate_eta(hour, self.basis(sid, revealed), bias, leg_nm), earliest)
                name = str(self._vessels[sid].get("name") or self._sid_to_vid[sid])
                notes.append(
                    f"{name} (ship {sid}) can no longer arrive at hour {at}: "
                    "the earlier agreement no longer holds."
                )
            self.floor[sid] = min(eta_val, self.actual_arrival(sid))
            self._tell(sid, hour, eta_val)
        return notes

    def _validate_ship(self, firm_id: str, sid: Any, visible_sids: Collection[int]) -> int:
        if isinstance(sid, bool) or not isinstance(sid, int) or sid not in visible_sids:
            raise ValueError(f"no ship {sid!r} in the week")
        owner = str(self._meta[sid]["firm"])
        if owner != firm_id:
            name = str(self._vessels[sid].get("name") or self._sid_to_vid[sid])
            raise ValueError(
                f"ship {sid} {name} is not this agent's: {self.firm_name(owner)} handles it"
            )
        return sid

    def ship_status(
        self,
        firm_id: str,
        sid: Any,
        *,
        hour: int,
        watch: int,
        visible_sids: Collection[int],
        revealed: Collection[str],
    ) -> dict[str, Any]:
        """Internal line-agent ``ship_status`` tool (never exposed directly to planner)."""
        self.line_agent_calls += 1
        s = self._validate_ship(firm_id, sid, visible_sids)
        name = str(self._vessels[s].get("name") or self._sid_to_vid[s])
        h = int(hour)
        if not self._pending(s, revealed) and self.actual_arrival(s) <= h:
            out: dict[str, Any] = {
                "ship": s,
                "name": name,
                "arrived": self.actual_arrival(s),
                "turn": self.queue_turn(s, revealed),
            }
            self.arrived.add(s)
        elif s in self.locks:
            out = {
                "ship": s,
                "name": name,
                "eta": self.actual_arrival(s),
                "agreed": True,
                "turn": self.queue_turn(s, revealed),
            }
        else:
            sm = self._meta[s]
            eta = max(
                estimate_eta(h, self.basis(s, revealed), float(sm.get("bias", 0.0)), sm.get("leg_nm")),
                self.floor.get(s, 0),
            )
            self._tell(s, h, eta)
            out = {"ship": s, "name": name, "eta": eta, "as_of": h}
        self.exchanges.append(
            {
                "watch": watch,
                "hour": h,
                "firm": firm_id,
                "ship": s,
                "ask": "eta",
                "reply": copy.deepcopy(out),
            }
        )
        return out

    def agree_arrival(
        self,
        firm_id: str,
        sid: Any,
        arrival: Any,
        *,
        hour: int,
        watch: int,
        visible_sids: Collection[int],
        revealed: Collection[str],
    ) -> dict[str, Any]:
        """Internal line-agent ``agree_arrival`` tool (never exposed directly to planner)."""
        self.line_agent_calls += 1
        s = self._validate_ship(firm_id, sid, visible_sids)
        if isinstance(arrival, bool) or not isinstance(arrival, int):
            raise ValueError(f"request_arrival must be an hour, got {arrival!r}")
        name = str(self._vessels[s].get("name") or self._sid_to_vid[s])
        h = int(hour)
        sm = self._meta[s]
        bias = float(sm.get("bias", 0.0))
        leg_nm = sm.get("leg_nm")

        if not self._pending(s, revealed) and self.actual_arrival(s) <= h:
            out: dict[str, Any] = {
                "ship": s,
                "name": name,
                "agreed": False,
                "reason": f"already arrived at hour {self.actual_arrival(s)}",
            }
        elif s not in self.locks and not can_commit(h, self.basis(s, revealed), bias, leg_nm):
            eta = max(
                estimate_eta(h, self.basis(s, revealed), bias, leg_nm),
                self.floor.get(s, 0),
            )
            self._tell(s, h, eta)
            from_port = str(self._vessels[s].get("from_port") or "its previous port")
            out = {
                "ship": s,
                "name": name,
                "agreed": False,
                "eta": eta,
                "reason": (
                    f"can't commit yet: it hasn't sailed from {from_port} "
                    f"and is more than {COMMIT_LEAD} hours out"
                ),
            }
        else:
            earliest, latest = self.reach(s, h, revealed=revealed)
            kept: dict[str, Any] = {"agreed_arrival": self.locks[s][2]} if s in self.locks else {}
            if earliest <= arrival <= latest:
                start, left = self.remaining(s, h, revealed=revealed)
                self.locks[s] = (start, left, arrival)
                pace = left / (float(arrival) - start) if float(arrival) > start else 1.0
                self.paces.setdefault(s, []).append((start, pace))
                self.told[s] = (h, arrival)
                out = {
                    "ship": s,
                    "name": name,
                    "agreed": True,
                    "arrival": arrival,
                    "turn": self.queue_turn(s, revealed),
                    "slowing": arrival > earliest,
                }
            elif arrival < earliest:
                if s not in self.locks:
                    self.floor[s] = max(self.floor.get(s, 0), earliest)
                self._tell(s, h, earliest)
                out = {
                    "ship": s,
                    "name": name,
                    "agreed": False,
                    "reason": "can't arrive that early",
                    "earliest": earliest,
                    **kept,
                }
            else:
                out = {
                    "ship": s,
                    "name": name,
                    "agreed": False,
                    "reason": "can't slow down that much",
                    "latest": latest,
                    **kept,
                }

        self.exchanges.append(
            {
                "watch": watch,
                "hour": h,
                "firm": firm_id,
                "ship": s,
                "ask": "request_arrival",
                "arrival": arrival,
                "reply": copy.deepcopy(out),
            }
        )
        return out

    def message_agent(
        self,
        agent: str,
        requests: Any,
        *,
        hour: int,
        watch: int,
        visible_sids: Collection[int],
        revealed: Collection[str],
    ) -> dict[str, Any]:
        """Handle one planner ``message_agent`` A2A exchange deterministically (no LLM)."""
        if agent not in self._firms:
            return {
                "error": f"no agent {agent!r}: message one of {', '.join(self.firm_ids)}"
            }
        if not isinstance(requests, list) or not requests:
            return {"error": "requests must be a non-empty list"}
        if len(requests) > MAX_REQUESTS:
            text = f"at most {MAX_REQUESTS} requests a message"
            return {"agent": agent, "replies": [], "error": text, "text": text}

        replies: list[dict[str, Any]] = []
        for entry in requests:
            if not isinstance(entry, Mapping) or "ship" not in entry:
                replies.append({"error": f"each request names a ship: {USAGE}"})
                continue
            ship_val = entry["ship"]
            ask_val = entry.get("ask")
            req_arr = entry.get("request_arrival")
            try:
                if ask_val == "eta" and req_arr is None:
                    res = self.ship_status(
                        agent,
                        ship_val,
                        hour=hour,
                        watch=watch,
                        visible_sids=visible_sids,
                        revealed=revealed,
                    )
                    if res.get("agreed"):
                        res = {**res, "agreed_before": True}
                    replies.append(res)
                elif ask_val is None and req_arr is not None:
                    res = self.agree_arrival(
                        agent,
                        ship_val,
                        req_arr,
                        hour=hour,
                        watch=watch,
                        visible_sids=visible_sids,
                        revealed=revealed,
                    )
                    replies.append({**res, "asked": req_arr})
                else:
                    replies.append(
                        {
                            "ship": ship_val,
                            "error": f"ask for the ETA or request an arrival, one per request: {USAGE}",
                        }
                    )
            except ValueError as exc:
                replies.append({"ship": ship_val, "error": str(exc)})

        text = " ".join(format_reply_sentence(r) for r in replies)
        return {"agent": agent, "replies": replies, "text": text}

    def known_arrival(self, sid: int, *, hour: int, view_eta: int) -> int:
        if sid in self.locks or sid in self.arrived:
            return self.actual_arrival(sid)
        eta = self.told[sid][1] if sid in self.told else self._meta[sid].get("scheduled")
        return max(view_eta if eta is None else int(eta), int(hour) + 1)

    def known_turn(self, sid: int, *, hour: int, view_eta: int, revealed: Collection[str]) -> int:
        if sid in self.locks or sid in self.arrived:
            return self.queue_turn(sid, revealed)
        return self.known_arrival(sid, hour=hour, view_eta=view_eta)

    def agreed_vessel_ids(self) -> set[str]:
        return {self._sid_to_vid[sid] for sid in self.locks if sid in self._sid_to_vid}

    def arrivals_by_vessel(
        self, *, truth: bool, hour: int, revealed: Collection[str]
    ) -> dict[str, int]:
        out: dict[str, int] = {}
        for sid, vid in self._sid_to_vid.items():
            if truth:
                out[vid] = self.actual_arrival(sid)
            else:
                out[vid] = self.known_arrival(sid, hour=hour, view_eta=self._true_arrival(sid))
        return out

    def turns_by_vessel(
        self, *, truth: bool, hour: int, revealed: Collection[str]
    ) -> dict[str, int]:
        out: dict[str, int] = {}
        for sid, vid in self._sid_to_vid.items():
            if truth:
                out[vid] = self.queue_turn(sid, revealed)
            else:
                out[vid] = self.known_turn(
                    sid, hour=hour, view_eta=self._true_arrival(sid), revealed=revealed
                )
        return out

    def audit_locks(self) -> list[str]:
        problems: list[str] = []
        for sid, (_, _, at) in self.locks.items():
            actual = self.actual_arrival(sid)
            if actual != at:
                problems.append(f"ship {sid} agreed hour {at} but arrives at {actual}")
        return problems

    def snapshot(self, *, revealed: Collection[str], done: bool) -> dict[str, Any]:
        return {
            "firms": dict(self._firms),
            "agreed": [
                {
                    "ship": sid,
                    "vessel": self._sid_to_vid[sid],
                    "arrival": at,
                    "turn": self.queue_turn(sid, revealed),
                }
                for sid, (_, _, at) in sorted(self.locks.items())
            ],
            "exchanges": copy.deepcopy(self.exchanges),
            "line_agent_calls": self.line_agent_calls,
            "arrivals": (
                [
                    {
                        "ship": sid,
                        "vessel": self._sid_to_vid[sid],
                        "arrival": self.actual_arrival(sid),
                        "turn": self.queue_turn(sid, revealed),
                    }
                    for sid in sorted(self._vessels)
                ]
                if done
                else []
            ),
        }


__all__ = [
    "CALL_LEAD",
    "COMMIT_LEAD",
    "COMMIT_REFUSAL_PREFIX",
    "CRUISE_KN",
    "DISPATCH_HOURS",
    "ETA_ERROR",
    "ETA_HORIZON",
    "HIDDEN_PLANNER_TOOLS",
    "MAX_REQUESTS",
    "MESSAGE_DESCRIPTION",
    "MESSAGE_TOOL",
    "NEWS_ETA",
    "REPORTS",
    "REPORT_LEADS",
    "SLOWEST_KN",
    "SPEAKER",
    "STRETCH",
    "USAGE",
    "ShippingLineState",
    "anchor_wait_cost",
    "attach_line_reports",
    "can_commit",
    "check_fcfs_queue",
    "departure_hour",
    "estimate_eta",
    "executed_assignments",
    "format_reply_sentence",
    "leg_hours",
    "message_agent_tool_schema",
    "slowest_arrival",
]
