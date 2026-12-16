from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

# Explicit relative-date placeholders resolved at scenario load / run start:
#   {{TODAY}}, {{TODAY+3d}}, {{TODAY-1d}}, {{TODAY+3}}, {{NEXT_WEEKDAY}}, {{NEXT_MONDAY}}..{{NEXT_SUNDAY}}
_RELATIVE_DATE_RE = re.compile(
    r"\{\{\s*("
    r"today(?:\s*[+-]\s*\d+\s*d?)?"
    r"|next_weekday"
    r"|next_(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r")\s*\}\}",
    re.IGNORECASE,
)

# Hardcoded ISO calendar dates YYYY-MM-DD (reasonable modern range).
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))\b")

# Field names or nearby prose indicating a date is intentionally in the past (not a stale upcoming date).
_PAST_INTENT_RE = re.compile(
    r"\b(dob|date[_ ]of[_ ]birth|birth[_ ]?date|born|birthday|accident|incident|created[_ ]at|"
    r"invoice[_ ]date|past[_ ]date|already[_ ]passed|expired|refuse|refusal|reject|declined|"
    r"last[_ ](?:week|month|year)|yesterday|historical)\b",
    re.IGNORECASE,
)

# Ignore dates more than 365 days old (e.g. historical records) when scanning for recently staled suites.
_STALE_WINDOW_DAYS = 365


@dataclass(frozen=True)
class StaleDateWarning:
    """A hardcoded calendar date in a scenario that has already passed as of ``reference_date``."""

    scenario_key: str
    field: str
    iso_date: str
    reference_date: str


def _default_reference_date() -> date:
    return datetime.now(timezone.utc).date()


def _resolve_token(expr: str, ref: date) -> str:
    compact = re.sub(r"\s+", "", expr).lower()
    if compact == "today":
        return ref.isoformat()
    if compact.startswith("today+") or compact.startswith("today-"):
        sign = 1 if compact[5] == "+" else -1
        days = int(compact[6:].rstrip("d"))
        return (ref + timedelta(days=sign * days)).isoformat()
    if compact == "next_weekday":
        candidate = ref + timedelta(days=1)
        while candidate.weekday() >= 5:
            candidate += timedelta(days=1)
        return candidate.isoformat()
    if compact.startswith("next_"):
        target = _WEEKDAYS[compact[5:]]
        delta = (target - ref.weekday()) % 7 or 7
        return (ref + timedelta(days=delta)).isoformat()
    return expr


def resolve_relative_date_text(text: str, *, reference_date: date | None = None) -> str:
    """Resolve relative-date placeholders inside ``text`` against ``reference_date`` (UTC today by default)."""
    if "{{" not in text:
        return text
    ref = reference_date or _default_reference_date()
    return _RELATIVE_DATE_RE.sub(lambda m: _resolve_token(m.group(1), ref), text)


def resolve_relative_dates(value: Any, *, reference_date: date | None = None) -> Any:
    """Recursively resolve relative-date placeholders across strings, lists, and dicts without mutating input."""
    ref = reference_date or _default_reference_date()
    if isinstance(value, str):
        return resolve_relative_date_text(value, reference_date=ref)
    if isinstance(value, list):
        return [resolve_relative_dates(item, reference_date=ref) for item in value]
    if isinstance(value, tuple):
        return tuple(resolve_relative_dates(item, reference_date=ref) for item in value)
    if isinstance(value, dict):
        return {
            key: resolve_relative_dates(item, reference_date=ref)
            for key, item in value.items()
        }
    return value


def _parse_iso_date(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _is_past_intent(field: str, text: str, start: int, end: int) -> bool:
    if _PAST_INTENT_RE.search(field):
        return True
    window = text[max(0, start - 60) : min(len(text), end + 40)]
    return bool(_PAST_INTENT_RE.search(window))


def _scan_text_for_stale_dates(
    text: str,
    *,
    scenario_key: str,
    field: str,
    ref: date,
    seen: set[tuple[str, str]],
    out: list[StaleDateWarning],
) -> None:
    for match in _ISO_DATE_RE.finditer(text):
        iso = match.group(1)
        parsed = _parse_iso_date(iso)
        if parsed is None or parsed >= ref:
            continue
        if (ref - parsed).days > _STALE_WINDOW_DAYS:
            continue
        if _is_past_intent(field, text, match.start(), match.end()):
            continue
        dedup_key = (field, iso)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        out.append(
            StaleDateWarning(
                scenario_key=scenario_key,
                field=field,
                iso_date=iso,
                reference_date=ref.isoformat(),
            )
        )


def _walk_values(value: Any, *, field: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(value, str):
        found.append((field, value))
    elif isinstance(value, dict):
        for key, item in value.items():
            child_field = f"{field}.{key}" if field else str(key)
            found.extend(_walk_values(item, field=child_field))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            found.extend(_walk_values(item, field=f"{field}[{idx}]"))
    return found


def find_stale_dates(
    body: dict[str, Any],
    *,
    scenario_key: str = "",
    reference_date: date | None = None,
    world_has_clock: bool = False,
) -> tuple[StaleDateWarning, ...]:
    """Find hardcoded ISO calendar dates in a scenario document that are already in the past.

    Returns an empty tuple when ``world_has_clock`` is true (the environment pins its own clock)
    or when dates are explicitly past-intent (e.g. dates of birth, past-date refusal cases).
    """
    if world_has_clock:
        return ()
    ref = reference_date or _default_reference_date()
    key = scenario_key or str(body.get("scenario_key") or body.get("task_id") or "")
    # If the scenario branch/title itself states it tests refusing/rejecting past dates, skip.
    branch = str(body.get("branch") or "")
    if _PAST_INTENT_RE.search(branch) or _PAST_INTENT_RE.search(key):
        return ()

    warnings: list[StaleDateWarning] = []
    seen: set[tuple[str, str]] = set()
    targets: list[tuple[str, Any]] = [
        ("instruction", body.get("instruction")),
        ("persona", body.get("persona")),
        ("solution", body.get("solution")),
        ("checkpoints", body.get("checkpoints")),
    ]
    for root_field, payload in targets:
        if payload is None:
            continue
        for field_name, text in _walk_values(payload, field=root_field):
            _scan_text_for_stale_dates(
                text,
                scenario_key=key,
                field=field_name,
                ref=ref,
                seen=seen,
                out=warnings,
            )
    return tuple(warnings)


def warn_stale_dates(
    warnings: Sequence[StaleDateWarning],
    *,
    reference_date: date | None = None,
) -> tuple[StaleDateWarning, ...]:
    """Log a clear pre-run warning when a suite contains stale past calendar dates."""
    items = tuple(warnings)
    if not items:
        return ()
    ref = (reference_date or _default_reference_date()).isoformat()
    by_scenario: dict[str, list[str]] = {}
    for item in items:
        by_scenario.setdefault(item.scenario_key or "<unnamed>", []).append(
            f"{item.field}={item.iso_date}"
        )
    summary = "; ".join(
        f"{name} ({', '.join(entries)})" for name, entries in by_scenario.items()
    )
    logger.warning(
        "Suite contains hardcoded past calendar date(s) before run date %s; "
        "agents using the real clock may refuse or reschedule these bookings: %s. "
        "Use relative date placeholders (e.g. {{NEXT_WEEKDAY}}, {{TODAY+3d}}) or a fixed world clock.",
        ref,
        summary,
    )
    return items


# --- Passed calendar date detection for reference checks ---------------------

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
    from .checks import reference_of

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
