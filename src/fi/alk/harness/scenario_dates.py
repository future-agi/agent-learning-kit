"""Calendar dates a scenario's reference fixes that the run's own date has already passed.

A scenario that fixes an absolute date in what its checks compare against (the reference's fixed
arguments, `checks.reference_of`) stops being passable once the real date is past it: an agent
that reads today's date refuses the booking or moves it, and the check fails whatever the agent
does. These helpers find such dates so the trial is held as the scenario's problem, not graded as
the agent's failure.

Only dates on or after the world's recorded clock count. A date already before that clock was in
the past when the case was written, so the case asks for it on purpose (a past-date refusal) and
is never reported. A world that records no clock gives nothing to compare against, so nothing is
reported for it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any

from .checks import reference_of

# A calendar date, alone or opening a datetime: `2026-11-06`, `2026-11-06T10:00:00`.
_ISO_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
# The agent's own "today" may be a day behind the run's UTC date, so a date is passed only when it
# is more than this far behind.
_SLACK = timedelta(days=1)


def _dates_in(value: Any) -> list[date]:
    if isinstance(value, datetime):
        return [value.date()]
    if isinstance(value, date):
        return [value]
    if isinstance(value, str):
        found = []
        for match in _ISO_DATE.finditer(value):
            try:
                found.append(date(int(match[1]), int(match[2]), int(match[3])))
            except ValueError:
                continue
        return found
    if isinstance(value, Mapping):
        return [one for item in value.values() for one in _dates_in(item)]
    if isinstance(value, (list, tuple)):
        return [one for item in value for one in _dates_in(item)]
    return []


def fixed_dates(solution: Sequence[Any] | None) -> list[date]:
    """Every calendar date in the arguments the reference fixes: what the checks compare against."""
    return [
        one
        for step in reference_of(solution or ())
        for one in _dates_in(step.get("arguments"))
    ]


def clock_date(rows: Sequence[Any] | None) -> date | None:
    """The date of the world's one-row clock (`clock(now ...)`), or None when it has no row whose
    `now` reads as a date."""
    first = rows[0] if rows else None
    if not isinstance(first, Mapping):
        return None
    found = _dates_in(first.get("now"))
    return found[0] if found else None


def passed_dates(
    solution: Sequence[Any] | None, *, run_date: date, world_now: date | None
) -> list[str]:
    """One sentence per date the reference fixes that the run's date has passed, oldest first.

    Empty when the world records no clock (`world_now` None): a deliberate past date and a stale
    one cannot be told apart there."""
    if world_now is None:
        return []
    cutoff = run_date - _SLACK
    stale = sorted({one for one in fixed_dates(solution) if world_now <= one < cutoff})
    return [
        f"the reference fixes {one.isoformat()}, which has passed (run date "
        f"{run_date.isoformat()}); re-author the case with a date after the run date"
        for one in stale
    ]


def may_have_passed(solution: Sequence[Any] | None, *, run_date: date) -> bool:
    """Whether the reference fixes any date the run's date has passed, before the world's clock is
    known: when it fixes none, the clock need not be read at all."""
    cutoff = run_date - _SLACK
    return any(one < cutoff for one in fixed_dates(solution))
