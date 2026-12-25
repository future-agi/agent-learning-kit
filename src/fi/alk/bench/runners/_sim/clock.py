"""Pure-stdlib in-process virtual clock, bulletin scheduler, audit, and schedule-state export.

No external dependencies, no network, no subprocess, no OR-Tools (X-8).
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

SCHEDULE_STATE_SCHEMA = "futureagi.schedule-state.v1"

FREEZE_HOURS = 6
BULLETIN_HOURS = 6
WATCH_BULLETIN_NOTE = "This watch's bulletin arrives with your next tool result."

PORTSIM_LEADS: Mapping[str, int] = {
    "late": 24,
    "bunching": 24,
    "extra": 24,
    "closure": 24,
    "priority": 12,
    "crane_outage": 12,
    "gale": 12,
    "forecast": FREEZE_HOURS,
    "tug_outage": 24,
    "pilot_shortage": 24,
    "emergency": 6,
}

AIROPS_LEADS: Mapping[str, int] = {
    "delay": 120,
    "weather": 120,
    "airport_closure": 120,
    "aircraft_outage": 60,
    "crew_shortage": 60,
    "priority": 60,
}


@dataclass(frozen=True)
class Notice:
    """One exogenous disruption bulletin delivered at a scheduled watch."""

    event_id: str
    index: int
    kind: str
    speaker: str
    hour: int
    event_hour: int
    text: str
    event: Mapping[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "index": self.index,
            "kind": self.kind,
            "speaker": self.speaker,
            "hour": self.hour,
            "event_hour": self.event_hour,
            "text": self.text,
            "event": copy.deepcopy(dict(self.event)),
        }


@dataclass(frozen=True)
class Watch:
    """One discrete-event clock tick carrying zero or more exogenous notices."""

    index: int
    hour: int
    notices: tuple[Notice, ...]


def schedule(
    task: Mapping[str, Any],
    *,
    step_hours: int = BULLETIN_HOURS,
    leads: Mapping[str, int] | None = None,
    horizon_end: int | None = None,
    extra_hours: Sequence[int] | None = None,
) -> list[Watch]:
    """Build deterministic watch schedule with bulletin flooring and lead-time lookup."""
    step = max(1, int(step_hours))
    lead_table = leads if leads is not None else PORTSIM_LEADS
    raw_events = task.get("events") or ()

    by_hour: dict[int, list[Notice]] = {}
    max_hour = int(
        horizon_end
        if horizon_end is not None
        else task.get("horizon_end", task.get("horizon", 72))
    )

    for idx, raw_ev in enumerate(raw_events):
        if not isinstance(raw_ev, Mapping):
            continue
        kind = str(raw_ev.get("kind") or raw_ev.get("type") or "notice").strip()
        event_hour = int(raw_ev.get("event_hour", raw_ev.get("start", raw_ev.get("hour", 0))))
        lead = int(raw_ev.get("lead", lead_table.get(kind, step)))
        if "announce_hour" in raw_ev:
            announce_hour = max(0, int(raw_ev["announce_hour"]))
        else:
            raw_announce = max(0, event_hour - lead)
            # Floor announcement hour to step boundary (e.g. 6-hour bulletin for PortSim)
            announce_hour = (raw_announce // step) * step
        max_hour = max(max_hour, event_hour, announce_hour)
        notice = Notice(
            event_id=str(raw_ev.get("event_id") or f"ev-{idx}"),
            index=idx,
            kind=kind,
            speaker=str(raw_ev.get("speaker") or "dispatch"),
            hour=announce_hour,
            event_hour=event_hour,
            text=str(raw_ev.get("text") or f"{kind} at t={event_hour}"),
            event=copy.deepcopy(dict(raw_ev)),
        )
        by_hour.setdefault(announce_hour, []).append(notice)

    watch_hours_set: set[int] = set(range(0, max_hour + 1, step))
    if extra_hours:
        for eh in extra_hours:
            watch_hours_set.add(max(0, int(eh)))
    for h in by_hour:
        watch_hours_set.add(h)

    watches: list[Watch] = []
    for watch_idx, hour in enumerate(sorted(watch_hours_set)):
        notices = tuple(
            sorted(by_hour.get(hour, ()), key=lambda n: (n.index, n.event_id))
        )
        watches.append(Watch(index=watch_idx, hour=hour, notices=notices))
    return watches


def virtual_time(
    task: Mapping[str, Any],
    tick: int,
    *,
    unit: str = "hours",
) -> str:
    """Deterministic virtual wall-clock string for a given simulation hour/minute."""
    epoch_str = str(task.get("epoch") or "2026-01-01T00:00:00Z")
    try:
        base = datetime.fromisoformat(epoch_str.replace("Z", "+00:00"))
    except ValueError:
        base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    delta = timedelta(minutes=int(tick)) if unit == "minutes" else timedelta(hours=int(tick))
    return (base + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def audit_watch_log(
    watches: Sequence[Watch],
    delivered: Sequence[Mapping[str, Any]],
    *,
    freeze_hours: int = FREEZE_HOURS,
    untimed_kinds: Sequence[str] = (),
) -> dict[str, Any]:
    """Verify every scheduled notice was delivered in order, once, with sufficient lead.

    Returns ``{"ok": bool, "problems": list[str]}``. A failed audit makes the episode
    ungraded (S-16), never scored 0.0.
    """
    untimed = set(untimed_kinds)
    problems: list[str] = []
    expected_ids: list[str] = []
    expected_by_id: dict[str, Notice] = {}
    for w in watches:
        for n in w.notices:
            expected_ids.append(n.event_id)
            expected_by_id[n.event_id] = n

    seen: list[str] = []
    seen_set: set[str] = set()
    for row in delivered:
        eid = str(row.get("event_id") or "")
        d_hour = int(row.get("delivered_hour", row.get("hour", 0)))
        if eid in seen_set:
            problems.append(f"duplicate_delivery:{eid}")
        seen_set.add(eid)
        seen.append(eid)
        expected = expected_by_id.get(eid)
        if expected is None:
            problems.append(f"unexpected_notice:{eid}")
            continue
        if (
            expected.kind not in untimed
            and expected.event_hour >= freeze_hours
            and (expected.event_hour - d_hour) < freeze_hours
        ):
            problems.append(
                f"lead_below_freeze:{eid}:event={expected.event_hour}:delivered={d_hour}"
            )
        if d_hour != expected.hour:
            problems.append(
                f"wrong_watch_hour:{eid}:expected={expected.hour}:got={d_hour}"
            )

    missing = [eid for eid in expected_ids if eid not in seen_set]
    for eid in missing:
        problems.append(f"undelivered_notice:{eid}")

    if not problems and seen != expected_ids:
        problems.append("notice_order_mismatch")

    return {"ok": len(problems) == 0, "problems": problems}


def export_schedule_state(world: Any) -> dict[str, Any]:
    """Export frozen, solver-ready ``futureagi.schedule-state.v1`` (agent-visible fields ONLY).

    Carries NO reference, NO optimum, NO bound (S-1 / S-2 / X-8).
    """
    if hasattr(world, "to_schedule_state"):
        raw = dict(world.to_schedule_state())
    else:
        raw = dict(world) if isinstance(world, Mapping) else {}
    return {
        "schema_version": SCHEDULE_STATE_SCHEMA,
        "resources": copy.deepcopy(list(raw.get("resources") or ())),
        "jobs": copy.deepcopy(list(raw.get("jobs") or ())),
        "assignments": copy.deepcopy(list(raw.get("assignments") or ())),
        "constraints": copy.deepcopy(
            dict(
                raw.get("constraints")
                or {"no_overlap": [], "cumulative": [], "forbidden_windows": []}
            )
        ),
        "objective": copy.deepcopy(
            dict(raw.get("objective") or {"terms": [], "sense": "minimize"})
        ),
        "horizon": copy.deepcopy(
            dict(raw.get("horizon") or {"start": 0, "end": 72, "step": 1})
        ),
    }


__all__ = [
    "AIROPS_LEADS",
    "BULLETIN_HOURS",
    "FREEZE_HOURS",
    "PORTSIM_LEADS",
    "SCHEDULE_STATE_SCHEMA",
    "WATCH_BULLETIN_NOTE",
    "Notice",
    "Watch",
    "audit_watch_log",
    "export_schedule_state",
    "schedule",
    "virtual_time",
]
