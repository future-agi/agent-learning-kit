"""Moving an authored scenario's absolute dates to the run's own date.

Once the run passes a date an authored reference fixes, the world, the reference, the
judge's text and what the caller is told move by the same whole weeks (weekdays stay
true). Text moves only where `scenario_dates` reads a date. `{date:+N}` renders as the
ISO date N days from the world's clock as moved; `{date:+N:spoken}` as e.g. "Friday,
March 6"."""

from __future__ import annotations

import dataclasses
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Any

from .scenario_dates import _ISO_DATE, _dates_in, clock_date
from .source_model import is_harness_table

# The scenario fields a caller is told, read off the document at the call.
_DOCUMENT_FIELDS = ("instruction", "persona", "variables", "actors")
# What the judge is shown of a scenario, and of each sub-goal.
_SCENARIO_FIELDS = ("presented", "presented_fields")
_GOAL_FIELDS = ("what", "judged", "compares")
# Job metadata: each trial's move by execution key, {key: {"anchor": ..., "days": N}}.
METADATA_KEY = "scenario_dates"
TOKENS_HELD = "it writes {date:...} where the run cannot render it; use ISO dates"
CHECKS_HELD = "its checks fix dates in their code, which cannot move with the run"
_TOKEN = re.compile(r"\{date:([+-]\d+)(?::(spoken))?\}")
# One pass over both, so a date a token rendered is never moved again.
_EITHER = re.compile(f"{_TOKEN.pattern}|{_ISO_DATE.pattern}")
_UNIQUE_KEYS = (
    "SELECT i.indexrelid::text AS index_id, c.relname AS table_name, "
    "a.attname AS column_name, i.indisprimary AS is_primary FROM pg_index i "
    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
    "JOIN pg_class c ON c.oid = i.indrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND i.indisunique"
)
_TABLES = "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"


class WorldShiftFailed(RuntimeError):
    """A change did not take once others had: the world holds a mix and is not run."""


def anchor_of(world: Mapping[str, Any] | None) -> date | None:
    """The date of the world's authored clock; None when it records none."""
    return clock_date((world or {}).get("clock"))


def run_offset(anchor: date | None, run_date: date, *, pinned: bool) -> int:
    """Days to move by: the run's distance past the anchor, up to whole weeks. 0 when
    pinned, when the world has no clock, or when the run is not past it."""
    if pinned or anchor is None or run_date <= anchor:
        return 0
    return -(-(run_date - anchor).days // 7) * 7


def _spoken(day: date) -> str:
    return f"{day.strftime('%A, %B')} {day.day}"


def _names_date(value: Any) -> bool:
    """Match the authored strings, not their repr, which escapes Unicode spaces."""
    if isinstance(value, str):
        return bool(_EITHER.search(value))
    if isinstance(value, Mapping):
        return any(_names_date(key) or _names_date(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_names_date(item) for item in value)
    return False


def _fixture_names_date(fixture: Any) -> bool:
    if not isinstance(fixture, Mapping) or not fixture:
        return False
    from .simulator_voice import caller_fixture_facts, fixture_caller_phone

    # The caller gets the facts as knowledge and the selected phone in persona metadata.
    return _names_date(caller_fixture_facts(fixture)) or _names_date(fixture_caller_phone(fixture))


def _in_text(text: str, days: int, anchor: date | None) -> str:
    def replace(found: re.Match[str]) -> str:
        try:
            if found[1] is not None:
                if anchor is None:
                    return found[0]
                day = anchor + timedelta(days=int(found[1]) + days)
                return _spoken(day) if found[2] else day.isoformat()
            moved = date(int(found[3]), int(found[4]), int(found[5]))
            moved += timedelta(days=days)
            return f"{moved.year:04d}-{moved.month:02d}-{moved.day:02d}"
        except (ValueError, OverflowError):
            return found[0]

    return _EITHER.sub(replace, text)


def shift(value: Any, days: int, *, anchor: date | None = None) -> Any:
    """`value` with every ISO date moved `days` and every `{date:...}` token rendered
    (when `anchor` is given), inside str, dict, list, tuple, date and datetime values. A
    new value; with nothing to move and no anchor, the input itself."""
    if days == 0 and anchor is None:
        return value
    if isinstance(value, str):
        return _in_text(value, days, anchor)
    if isinstance(value, (datetime, date)):
        try:
            return value + timedelta(days=days)
        except OverflowError:
            return value
    if isinstance(value, Mapping):
        return {key: shift(item, days, anchor=anchor) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(shift(item, days, anchor=anchor) for item in value)
    return value


def _texts(value: Any, names: Sequence[str], days: int, anchor: date) -> dict[str, Any]:
    """`value`'s non-empty `names`, moved."""
    return {
        name: shift(getattr(value, name), days, anchor=anchor)
        for name in names
        if getattr(value, name, None)
    }


def _replace(value: Any, changes: Mapping[str, Any]) -> Any:
    """`value` (a dataclass or pydantic model) with `changes`; as is otherwise."""
    if not changes:
        return value
    if dataclasses.is_dataclass(value):
        fields = {one.name for one in dataclasses.fields(value) if one.init}
        kept = {name: new for name, new in changes.items() if name in fields}
        return dataclasses.replace(value, **kept)
    if hasattr(value, "model_copy"):
        return value.model_copy(update=dict(changes))
    return value


def dated_scenario(scenario: Any, days: int, anchor: date) -> Any:
    """The scenario with its reference solution's arguments (what the checks compare
    against), the situation the judge is shown and each sub-goal's text moved."""
    changes = _texts(scenario, _SCENARIO_FIELDS, days, anchor)
    solution = getattr(scenario, "solution", None)
    if solution:
        steps = []
        for step in solution:
            if isinstance(step, Mapping):
                arguments = shift(step.get("arguments"), days, anchor=anchor)
                steps.append({**step, "arguments": arguments})
            else:
                arguments = shift(step.arguments, days, anchor=anchor)
                steps.append(step.model_copy(update={"arguments": arguments}))
        is_sequence = isinstance(solution, (list, tuple))
        changes["solution"] = type(solution)(steps) if is_sequence else steps
    goals = getattr(scenario, "sub_goals", None)
    if goals:
        changes["sub_goals"] = type(goals)(
            _replace(goal, _texts(goal, _GOAL_FIELDS, days, anchor)) for goal in goals
        )
    return _replace(scenario, changes)


def _sealed(scenario: Any, *entries: str) -> str:
    """The scenario's sealed source: its sub-goals' checks, and `entries`."""
    goals = getattr(scenario, "sub_goals", None) or ()
    code = [getattr(scenario, name, None) for name in entries]
    code += [getattr(goal, "check", None) for goal in goals]
    return "\n".join(str(getattr(one, "_alk_source", "") or "") for one in code)


def has_tokens(scenario: Any, *, sealed_only: bool = False) -> bool:
    """Whether a `{date:...}` token is in the scenario's sealed code, where none can
    render, or (unless `sealed_only`) in its reference or the judge's text."""
    text = _sealed(scenario, "setup", "ready")
    if not sealed_only:
        goals = getattr(scenario, "sub_goals", None) or ()
        names = ("solution", *_SCENARIO_FIELDS)
        held = [getattr(scenario, name, None) for name in names]
        held += [getattr(goal, name, None) for goal in goals for name in _GOAL_FIELDS]
        text += repr(held)
    return bool(_TOKEN.search(text))


def checks_fix_dates(scenario: Any) -> bool:
    """Whether a sub-goal's check code names an ISO date, which cannot move."""
    return bool(_ISO_DATE.search(_sealed(scenario)))


def _pre_run_sent(pre_run: Any) -> Any:
    """Return only the parts of ``pre_run`` that ``actor_dispatch.replay()`` actually sends.

    For a fixed session (``per_trial`` falsy), only each thread message's ``arguments``
    (or legacy ``text``/``content``) are replayed — never an unreplayed session
    ``description`` or ``topic``. For a ``per_trial`` session, generation reads the
    session's prompt/topic/description rather than any stale static ``thread``.
    """
    if not isinstance(pre_run, (list, tuple)):
        return pre_run
    sent: list[Any] = []
    for session in pre_run:
        if not isinstance(session, Mapping):
            sent.append(session)
            continue
        if session.get("per_trial"):
            for key in ("description", "topic", "brief", "prompt", "situation"):
                if session.get(key) is not None:
                    sent.append(session[key])
            continue
        thread = session.get("thread")
        if isinstance(thread, (list, tuple)):
            for msg in thread:
                if not isinstance(msg, Mapping):
                    sent.append(msg)
                    continue
                if "arguments" in msg:
                    sent.append(msg.get("arguments"))
                elif "text" in msg or "content" in msg:
                    sent.append(msg.get("text"))
                    sent.append(msg.get("content"))
        elif thread is None and not any(
            k in session for k in ("description", "topic", "title", "notes", "id")
        ):
            sent.append(session)
    return sent


def sends_dates(
    scenario: Any,
    *,
    sends_fixture: bool = True,
    projects_voice_fixture: bool = False,
    sends_starts_with: bool = True,
    replays_pre_run: bool = True,
) -> bool:
    """Whether a date or `{date:...}` occurs in fields this runner sends unmoved."""
    has_explicit_fixture = hasattr(scenario, "voice_fixture")
    has_explicit_starts = hasattr(scenario, "starts_with")
    has_explicit_pre_run = hasattr(scenario, "pre_run")
    using_legacy = not (
        has_explicit_fixture and has_explicit_starts and has_explicit_pre_run
    )
    legacy = getattr(scenario, "sent_as_written", None) if using_legacy else None

    if using_legacy and legacy is not None:
        if not isinstance(legacy, (tuple, list)) or (
            len(legacy) not in (0, 2, 3)
        ):
            # Unrecognised legacy sent-text shape: scan in full conservatively.
            return _names_date(legacy)

    if sends_fixture and projects_voice_fixture and not has_explicit_fixture:
        if not isinstance(legacy, (tuple, list)) or len(legacy) < 3:
            # Missing fixture snapshot on a voice trial: fail closed rather than
            # running with a shifted world.
            return True

    def authored(name: str, slot: int) -> Any:
        try:
            return getattr(scenario, name)
        except AttributeError:
            seq = legacy if isinstance(legacy, (tuple, list)) else ()
            return seq[slot] if slot < len(seq) else None

    scan_fixture = _fixture_names_date if projects_voice_fixture else _names_date
    return (
        (sends_fixture and scan_fixture(authored("voice_fixture", 2)))
        or (sends_starts_with and _names_date(authored("starts_with", 0)))
        or (replays_pre_run and _names_date(_pre_run_sent(authored("pre_run", 1))))
    )


def record_date_shift(
    metadata: dict[str, Any], keys: Sequence[str], anchor: date | None, days: int
) -> None:
    """Note in the job's metadata how far each of these trials' dates move, by execution
    key, for the call that reads its document next; no anchor clears it."""
    held = metadata.setdefault(METADATA_KEY, {})
    for key in keys:
        if anchor is None:
            held.pop(key, None)
        else:
            held[key] = {"anchor": anchor.isoformat(), "days": days}


def dated_document(document: dict[str, Any], metadata: Any, key: str) -> dict[str, Any]:
    """The scenario document with what the caller is told moved as noted for this trial
    (`key`, its execution key); as is when none is."""
    noted = metadata.get(METADATA_KEY) if isinstance(metadata, Mapping) else None
    entry = noted.get(key) if isinstance(noted, Mapping) else None
    if not isinstance(entry, Mapping):
        return document
    try:
        anchor, days = date.fromisoformat(str(entry["anchor"])), int(entry["days"])
    except (KeyError, ValueError):
        return document
    return {
        **document,
        **{
            field: shift(document[field], days, anchor=anchor)
            for field in _DOCUMENT_FIELDS
            if field in document
        },
    }


def _latest(row: Mapping[str, Any], names: Any) -> date:
    """The latest date among a row's `names`, in whatever form the store gave it."""
    return max(_dates_in([row.get(name) for name in names]), default=date.min)


def _collides(rows: Any, changed: Any, unique: Sequence[Sequence[str]]) -> bool:
    """Whether making `changed` (row, changes) in order ever gives a row the values of a
    UNIQUE column set another row still holds: the write would fail part way."""
    for columns in unique:
        held = Counter(tuple(row.get(name) for name in columns) for row in rows)
        for row, changes in changed:
            before = tuple(row.get(name) for name in columns)
            after = tuple(changes.get(name, row.get(name)) for name in columns)
            if after == before:
                continue
            if held[after] and None not in after:
                return True
            held[before] -= 1
            held[after] += 1
    return False


def _plan(state: Any, keyed: Any, unique: Any, days: int) -> list[Any] | None:
    """Every change that moves the world, as (table, key, changes, by); None when a
    dated row cannot be addressed or a change would meet a UNIQUE value not yet moved.
    Rows go latest first when moving forward, by their UNIQUE dates where they have
    some; the clock goes last, so a world that fails part way still reads as it was."""
    steps = []
    for table in sorted(state, key=lambda name: name == "clock"):
        rows = state[table]
        changed = []
        for row in rows:
            moved = shift(dict(row), days)
            changes = {name: new for name, new in moved.items() if new != row[name]}
            if changes:
                changed.append((row, changes))
        if not changed:
            continue
        limits = unique.get(table, ())
        constrained = {name for columns in limits for name in columns}
        changed.sort(
            key=lambda pair: _latest(pair[0], constrained & set(pair[1]) or pair[1]),
            reverse=days > 0,
        )
        if _collides(rows, changed, limits):
            return None
        column = keyed.get(table)
        if column:
            steps.extend(
                (table, str(row[column]), changes, column) for row, changes in changed
            )
        elif len(rows) == 1:
            row, changes = changed[0]
            if not all(isinstance(row[name], (str, date)) for name in changes):
                return None
            steps.extend(
                (table, str(row[name]), {name: new}, name)
                for name, new in changes.items()
            )
        else:
            return None
    return steps


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def shift_world(world: Any, days: int) -> bool:
    """Move every date in the world's rows `days`, its clock last. False, with nothing
    written, when the world cannot be read whole (a table `state()` leaves out, as it
    does one over its row cap) or the move cannot be planned; raises `WorldShiftFailed`
    once a change has not taken after others were made."""
    try:
        state = world.state()
        listed = {_text(row["tablename"]) for row in world.query(_TABLES)}
        if any(not is_harness_table(name) for name in listed - set(state)):
            return False
        indexes: dict[str, tuple[str, bool, list[str]]] = {}
        for row in world.query(_UNIQUE_KEYS):
            table, primary = _text(row["table_name"]), bool(row["is_primary"])
            index = indexes.setdefault(str(row["index_id"]), (table, primary, []))
            index[2].append(_text(row["column_name"]))
        unique: dict[str, list[list[str]]] = {}
        for table, _primary, columns in indexes.values():
            unique.setdefault(table, []).append(columns)
        keys = [(table, cols) for table, primary, cols in indexes.values() if primary]
        keyed = {table: cols[0] for table, cols in keys if len(cols) == 1}
        steps = _plan(state, keyed, unique, days)
    except Exception:  # noqa: BLE001 - a world that cannot be read is simply not moved
        return False
    if steps is None:
        return False
    for table, key, changes, by in steps:
        if world.change(table, key, changes, by=by) != 1:
            raise WorldShiftFailed(f"{table} did not take its moved dates")
    return True
