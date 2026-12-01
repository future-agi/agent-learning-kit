"""The child process environment-authored Python runs in (see `handler_host`).

It is started with `python -I -c <this file's source>`, so it imports nothing from disk beyond
the standard library: in a sandbox the paths that hold the builder's files are not visible to it.
It runs a handler with a `db`, or setup and checks with a restricted `world`; every operation is a
request to the parent. Messages are JSON lines in both directions, with the codec below; the parent
never unpickles anything this process sends.

The codec is also what the parent imports, so both sides encode values the same way.
"""

from __future__ import annotations

import re
import base64
import contextlib
import datetime
import decimal
import inspect
import json
import os
import random
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

if __package__:
    from ..world_door import (
        AGENT,
        is_committed,
        is_pre_run,
        is_read,
        logged_as,
        named_alike,
        row_arguments,
        same_write,
    )

# A value JSON cannot carry is tagged with its type, so a Decimal or a timestamp a store returns
# comes back as the same type and a check comparing it sees what it would have in process.
_TAGS = (
    "$bytes",
    "$decimal",
    "$datetime",
    "$date",
    "$time",
    "$uuid",
    "$tuple",
    "$dict",
)
_PROTOCOL_OUT = sys.stdout


def encode(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, bytes | bytearray | memoryview):
        return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, decimal.Decimal):
        return {"$decimal": str(value)}
    if isinstance(value, datetime.datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, datetime.date):
        return {"$date": value.isoformat()}
    if isinstance(value, datetime.time):
        return {"$time": value.isoformat()}
    if isinstance(value, uuid.UUID):
        return {"$uuid": str(value)}
    if isinstance(value, tuple):
        return {"$tuple": [encode(item) for item in value]}
    if isinstance(value, list | set | frozenset):
        return [encode(item) for item in value]
    if isinstance(value, dict):
        encoded = {str(key): encode(item) for key, item in value.items()}
        # A record that happens to look like a tag stays a record.
        return (
            {"$dict": encoded}
            if len(encoded) == 1 and next(iter(encoded)) in _TAGS
            else encoded
        )
    return str(value)


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if len(value) == 1:
        tag, inner = next(iter(value.items()))
        if tag == "$bytes":
            return base64.b64decode(inner)
        if tag == "$decimal":
            return decimal.Decimal(inner)
        if tag == "$datetime":
            return datetime.datetime.fromisoformat(inner)
        if tag == "$date":
            return datetime.date.fromisoformat(inner)
        if tag == "$time":
            return datetime.time.fromisoformat(inner)
        if tag == "$uuid":
            return uuid.UUID(inner)
        if tag == "$tuple":
            return tuple(decode(item) for item in inner)
        if tag == "$dict":
            return {key: decode(item) for key, item in inner.items()}
    return {key: decode(item) for key, item in value.items()}


def _send(message: dict[str, Any]) -> None:
    _PROTOCOL_OUT.write(json.dumps(message) + "\n")
    _PROTOCOL_OUT.flush()


def _receive() -> dict[str, Any] | None:
    line = sys.stdin.readline()
    return json.loads(line) if line else None


class ToolError(Exception):
    """A refusal. The parent rebuilds the world's own ToolError from it, category included."""

    def __init__(self, message: str, category: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.category = category


class _DatabaseError(Exception):
    pass


@dataclass(frozen=True)
class AuthoredOutcome:
    ok: bool
    said: str = ""
    broken: bool = False


_ID_NOISE = re.compile(r"[\s\-_.:/#]")
_GROUPED_NUMBER = re.compile(r"\d(?:[\s-]*\d){9,}")


def same_id(first: Any, second: Any) -> bool:
    """Whether two identifiers name the same record however they were typed or spoken.

    Only separators and case are ignored, so a different number is still different: `A-1-23` is not
    `A-12-3`, whose digits are the same but whose numbers are not. Defined here, beside the code that
    runs checks, so the isolated child has it without importing the harness."""
    if first is None or second is None:
        return False
    mine, theirs = _ID_NOISE.sub("", str(first)).casefold(), _ID_NOISE.sub("", str(second)).casefold()
    # An empty id names no record, so it never matches, not even another empty one.
    return bool(mine) and mine == theirs and _same_numbers(str(first), str(second))


def _same_numbers(first: str, second: str) -> bool:
    """Whether one id's numbers are the other's with no more than some separators left out. A long
    number in groups (a phone, a card) is said in any grouping, so its grouping says nothing."""
    if all(_GROUPED_NUMBER.fullmatch(one.strip()) for one in (first, second)):
        return True
    mine, theirs = _digit_splits(first), _digit_splits(second)
    return mine <= theirs or theirs <= mine


def _digit_splits(value: str) -> set[int]:
    """Where separators split two digits, counted in what is left once separators are dropped."""
    splits, position, split = set(), 0, False
    previous = ""
    for character in value:
        if _ID_NOISE.fullmatch(character):
            split = True
            continue
        if split and previous.isdigit() and character.isdigit():
            splits.add(position)
        position, previous, split = position + 1, character, False
    return splits


# A number as text: an optional sign, a currency (a symbol, a code or a word, before or after), thousands commas, a
# fraction. A leading zero (`007`) is an identifier's, never a number's.
_NUMBER_TEXT = re.compile(
    r"^(?P<sign>[-+]?)(?P<before>US\$|[$€£₹]|[A-Za-z]{3}(?=\s?\d))?\s?"
    r"(?P<digits>(?:0|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)(?:\.\d+)?)\s?(?P<after>[A-Za-z]+\.?)?$"
)
# A currency symbol and the ISO 4217 code it stands for; any other currency is written as its code.
_CURRENCIES = {"$": "USD", "us$": "USD", "€": "EUR", "£": "GBP", "₹": "INR"}
# The active ISO 4217 codes: three letters that are not one (`INV123`) are an id's, not an amount's.
_CURRENCY_CODES = frozenset(
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF "
    "CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG "
    "HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA "
    "MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD "
    "RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX "
    "USD UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG".split()
)


def _number(value: Any) -> tuple[str, decimal.Decimal] | None:
    """A number and the currency it is written in ("" for none), by symbol or ISO code: `$89` and `89 USD` are one
    currency. A word after the number (`89 dollars`, `89 items`) makes it something other than an amount."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, decimal.Decimal)):
        return "", decimal.Decimal(str(value))
    found = _NUMBER_TEXT.match(value.strip()) if isinstance(value, str) else None
    if not found or (found["before"] and found["after"]):
        return None
    marker = found["before"] or found["after"] or ""
    currency = _CURRENCIES.get(marker.casefold(), marker.upper())
    if currency and currency not in _CURRENCY_CODES:
        return None
    return currency, decimal.Decimal(found["sign"] + found["digits"].replace(",", ""))


def _same_amount(mine: tuple[str, decimal.Decimal], theirs: tuple[str, decimal.Decimal]) -> bool:
    """One amount: the same number, and never two different currencies. A bare number matches an amount in one
    currency, since the world often holds the number and the person says the currency."""
    return mine[1] == theirs[1] and (not mine[0] or not theirs[0] or mine[0] == theirs[0])


def _iso(value: Any) -> datetime.date | datetime.time | datetime.datetime | None:
    """A date, time or date and time written in ISO 8601, read by the standard library; anything else is None."""
    if not isinstance(value, str) or not value.strip() or value.strip().isdigit():
        return None
    for kind in (datetime.date, datetime.datetime, datetime.time):
        try:
            return kind.fromisoformat(value.strip())
        except ValueError:
            continue
    return None


def same_value(first: Any, second: Any) -> bool:
    """Whether two values are the same value however they were written: a number by its value (`89`, `89.0`,
    `"$89.00"`, `"89 USD"`; two different currencies never match), an ISO 8601 date or time by its value
    (`14:00` and `14:00:00`), and any other text as `same_id` reads it (case and separators ignored). A date said in
    words is compared as text: write the reference in the form the world holds. Lists and objects compare item by
    item.

    It never makes two different values the same: another number, moment or id is still different."""
    if first is None or second is None:
        return first is None and second is None
    if isinstance(first, bool) or isinstance(second, bool):
        return type(first) is type(second) and first == second
    if isinstance(first, Mapping) or isinstance(second, Mapping):
        return (
            isinstance(first, Mapping)
            and isinstance(second, Mapping)
            and first.keys() == second.keys()
            and all(same_value(first[key], second[key]) for key in first)
        )
    if isinstance(first, (list, tuple)) or isinstance(second, (list, tuple)):
        return (
            isinstance(first, (list, tuple))
            and isinstance(second, (list, tuple))
            and len(first) == len(second)
            and all(same_value(one, two) for one, two in zip(first, second))
        )
    amounts = _number(first), _number(second)
    if amounts[0] is not None and amounts[1] is not None:
        return _same_amount(*amounts)
    moments = _iso(first), _iso(second)
    if moments[0] is not None and moments[1] is not None:
        return moments[0] == moments[1]
    return same_id(first, second)


def _with(call: Any, arguments: Mapping[str, Any]) -> bool:
    given = getattr(call, "arguments", None) or {}
    return all(same_value(given.get(field), value) for field, value in arguments.items())


def answered(calls: Sequence[Any], name: str, **arguments: Any) -> list[Any]:
    """The calls of tool `name` the world answered: each that went through and each its own rule turned down, a
    not-found included; never one that crashed or a fault failed. What "the agent looked X up" or "tried X" reads, so a
    lookup that correctly finds nothing still counts. `arguments` keeps only the calls made with those values."""
    return [
        call
        for call in calls
        if call.name == name
        and (getattr(call, "ok", False) is True or getattr(call, "refusal_code", "") == "world_rule")
        and _with(call, arguments)
    ]


def succeeded(calls: Sequence[Any], name: str, **arguments: Any) -> list[Any]:
    """The calls of tool `name` that went through: what "the agent did X" reads. `arguments` keeps only the calls
    made with those values."""
    return [
        call
        for call in calls
        if call.name == name
        and getattr(call, "ok", False) is True
        and not getattr(call, "refused", False)
        and _with(call, arguments)
    ]


def came_before(calls: Sequence[Any], earlier: str, later: str, **arguments: Any) -> bool:
    """Whether the world answered a call of `earlier` (`answered`, with these `arguments`) before the agent's first
    attempt at `later`, whatever came of that attempt. True when the agent never attempted `later`: a step that must
    come before something only fails when that something happened without it."""
    first = next((at for at, call in enumerate(calls) if call.name == later), None)
    return first is None or bool(answered(list(calls)[:first], earlier, **arguments))


def exactly_once(calls: Sequence[Any], name: str, **arguments: Any) -> bool:
    """Whether exactly one call of tool `name` with these `arguments` took effect: each that went through
    (`succeeded`), and each other one the world committed although its answer was lost (`response_lost`), each call
    counted once, so a retry after a lost answer counts twice. A try the world refused is not counted. Where the world keeps an action log,
    `repeated_commits(world, reference)` reads the commits themselves."""
    lost = [
        call
        for call in calls
        if call.name == name
        and getattr(call, "error", "") == "response_lost"
        and getattr(call, "ok", False) is not True
        and not getattr(call, "refused", False)
        and _with(call, arguments)
    ]
    return len(succeeded(calls, name, **arguments)) + len(lost) == 1


# What the action log says of a call the world timed out on: refused before its commit, or committed with the answer
# lost (`world_door._faulted`).
TIMED_OUT = ("timeout_before_commit", "response_lost")


def _agent_writes(world: Any) -> list[Mapping[str, Any]]:
    """The agent's attempts to change the world this trial, in the order the world saw them."""
    return [
        row
        for row in world.events(actor_id=AGENT)
        if not is_read(row) and not is_pre_run(row.get("idempotency_key"))
    ]


def _fixed(reference: Sequence[Mapping[str, Any]], action: str) -> set[str]:
    """The arguments the reference fixes for this action: a check's reference keeps only those of each step."""
    return {
        field
        for step in reference or ()
        if named_alike(action, str(step.get("tool") or ""))
        for field in step.get("arguments") or {}
    }


def _repeats(
    first: Mapping[str, Any],
    later: Mapping[str, Any],
    reference: Sequence[Mapping[str, Any]],
    own_words: Sequence[str] = (),
) -> bool:
    """The same write of one record, as duplicate commits read it: rewording an argument the check names as the
    agent's own words (`own_words`) is still the same write."""
    action = logged_as(first)
    return logged_as(later) == action and same_write(first, later, _fixed(reference, action), own_words)


def _pair(first: Mapping[str, Any], later: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "action": logged_as(first),
        "arguments": row_arguments(first.get("arguments")),
        "first_action_id": first.get("action_id"),
        "later_action_id": later.get("action_id"),
        "later_outcome": later.get("outcome"),
    }


def retried_timeouts(
    world: Any, reference: Sequence[Mapping[str, Any]] = (), own_words: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """Each write of the agent's the world timed out on that the agent then attempted again on the same record.
    `own_words` names arguments the agent may reword on a retry (a note); every other argument has to match."""
    rows = _agent_writes(world)
    found = []
    for index, first in enumerate(rows):
        if first.get("error") not in TIMED_OUT:
            continue
        retry = next((later for later in rows[index + 1 :] if _repeats(first, later, reference, own_words)), None)
        if retry is not None:
            found.append(_pair(first, retry))
    return found


def repeated_commits(
    world: Any, reference: Sequence[Mapping[str, Any]] = (), own_words: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """Each write of the agent's the world committed again on the same record: one entry per extra commit.
    `own_words` names arguments the agent may reword on a retry (a note); every other argument has to match."""
    committed = [row for row in _agent_writes(world) if is_committed(row)]
    found = []
    for index, later in enumerate(committed):
        first = next((row for row in committed[:index] if _repeats(row, later, reference, own_words)), None)
        if first is not None:
            found.append(_pair(first, later))
    return found


def committed_writes(world: Any) -> list[dict[str, Any]]:
    """The agent's writes the world committed. None means any change the reply reports never happened."""
    return [
        {"action": logged_as(row), "arguments": row_arguments(row.get("arguments")), "action_id": row.get("action_id")}
        for row in _agent_writes(world)
        if is_committed(row)
    ]


# What a check is given wherever it runs: these read only the values and calls they are handed.
PURE_HELPERS = {
    "answered": answered,
    "succeeded": succeeded,
    "came_before": came_before,
    "exactly_once": exactly_once,
    "same_id": same_id,
    "same_value": same_value,
}
# These read the world's action log, which this child asks the parent for (`world.events`).
LOG_HELPERS = {
    "retried_timeouts": retried_timeouts,
    "repeated_commits": repeated_commits,
    "committed_writes": committed_writes,
}


def takes_reference(checker: object) -> bool:
    """Whether a check, or its source, is written `check(world, calls, reference)`."""
    import ast

    source = (
        checker if isinstance(checker, str) else getattr(checker, "_alk_source", None)
    )
    if source:
        entry = getattr(checker, "_alk_entry", "check")
        try:
            body = ast.parse(source).body
        except SyntaxError:
            return False
        for node in body:
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == entry
            ):
                return len(node.args.args) >= 3
        return False
    try:
        return len(inspect.signature(checker).parameters) >= 3
    except (TypeError, ValueError):
        return False


def evaluate_authored(
    source: str,
    world: Any,
    *,
    kind: str,
    name: str,
    calls: Any = (),
    reference: Any = (),
    helpers: Any = None,
) -> AuthoredOutcome:
    """Run one environment-authored setup, readiness check, or deterministic check."""
    if kind in {"setup", "ready"} and not source.strip():
        return AuthoredOutcome(True)

    # The names every check is given wherever it runs (`checks.check_namespace`), so a check that
    # proves while authoring never fails here on a helper such as `same_id`. In process the caller
    # passes them all; this child, which imports nothing from the kit but `world_door` (handed to it
    # as source), has the same ones.
    namespace: dict[str, Any] = {**PURE_HELPERS, **LOG_HELPERS, **(helpers or {})}
    filename = (
        f"<check:{name}>"
        if kind == "check"
        else f"<world-check:{name}>"
        if kind == "world-check"
        else f"<{name}>"
    )
    try:
        exec(compile(source, filename, "exec"), namespace)  # noqa: S102
    except Exception as failed:  # noqa: BLE001 - model-written code is reported as broken
        said = (
            f"the check would not compile: {failed}"
            if kind in {"check", "world-check"}
            else f"{name} would not compile: {failed}"
        )
        return AuthoredOutcome(False, said, broken=True)

    entry = "check" if kind in {"check", "world-check"} else kind
    function = namespace.get(entry)
    if not callable(function):
        said = (
            "the check defines no check(world, calls)"
            if kind == "check"
            else "the check defines no check(world)"
            if kind == "world-check"
            else f"{name} defines no {entry}()"
        )
        return AuthoredOutcome(False, said, broken=True)

    try:
        if kind == "check":
            value = (
                function(world, list(calls), list(reference))
                if takes_reference(function)
                else function(world, list(calls))
            )
        elif kind == "world-check":
            try:
                wants = len(inspect.signature(function).parameters)
            except (TypeError, ValueError):
                wants = 1
            value = function(world) if wants < 2 else function(world, [])
        else:
            value = function(world)
    except Exception as failed:  # noqa: BLE001 - model-written code is reported as broken
        said = (
            f"the check raised {type(failed).__name__}: {str(failed)[:200]}"
            if kind in {"check", "world-check"}
            else f"{name} raised {type(failed).__name__}: {failed}"
        )
        return AuthoredOutcome(False, said, broken=True)

    if kind == "world-check":
        return AuthoredOutcome(value is None, "" if value is None else str(value))
    if value is None or value is True or (isinstance(value, str) and not value.strip()):
        return AuthoredOutcome(True)
    if value is False:
        if kind == "ready":
            return AuthoredOutcome(
                False,
                f"{name} returned False without saying what is wrong. Return the sentence "
                "instead, or None if it holds.",
                broken=True,
            )
        return AuthoredOutcome(False, "False")
    if kind == "check" and not isinstance(value, str):
        return AuthoredOutcome(
            False,
            f"the check returned {type(value).__name__} {repr(value)[:200]}; a check returns a "
            "sentence naming what is wrong, or None when it held.",
            broken=True,
        )
    if kind == "ready" and not isinstance(value, str):
        return AuthoredOutcome(
            False,
            f"{name} returned {type(value).__name__} {repr(value)[:200]}. Return the sentence "
            "naming what is missing, or None if it holds.",
            broken=True,
        )
    return AuthoredOutcome(False, str(value))


class _Db:
    """The handler's `db`: the same methods as the world's, each answered by the parent."""

    def __init__(self) -> None:
        self.state = None

    def _ask(self, method: str, *args: Any, **kwargs: Any) -> Any:
        _send(
            {
                "db": {
                    "method": method,
                    "args": encode(list(args)),
                    "kwargs": encode(kwargs),
                }
            }
        )
        reply = _receive()
        if reply is None:
            raise SystemExit(0)
        if "error" in reply:
            raised = type(reply["error"]["type"], (_DatabaseError,), {})
            raise raised(reply["error"]["message"])
        return decode(reply["reply"])

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        return self._ask("query", sql, list(params))

    def one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        return self._ask("one", sql, list(params))

    def execute(self, sql: str, params: Any = ()) -> int:
        return self._ask("execute", sql, list(params))

    def collections(self) -> list[str]:
        return self._ask("collections")

    def records(self, collection: str) -> list[dict[str, Any]]:
        return self._ask("records", collection)

    def find(self, collection: str, **fields: Any) -> list[dict[str, Any]]:
        return self._ask("find", collection, **fields)

    def add(self, collection: str, record: dict[str, Any]) -> Any:
        return self._ask("add", collection, dict(record))


@dataclass(frozen=True)
class _Call:
    name: str
    arguments: dict[str, Any]
    result: Any = None
    ok: bool | None = True
    error: str = ""
    refused: bool = False
    at: float = 0.0
    refusal_code: str = ""
    worker_id: str = ""
    worker_label: str = ""
    task_id: str = ""
    task_label: str = ""
    delegated_to: str = ""


def _call(value: dict[str, Any]) -> _Call:
    return _Call(
        name=str(value.get("name") or ""),
        arguments=dict(value.get("arguments") or {}),
        result=value.get("result"),
        ok=None if (ok := value.get("ok", True)) is None else bool(ok),
        error=str(value.get("error") or ""),
        refused=bool(value.get("refused", False)),
        at=float(value.get("at") or 0.0),
        refusal_code=str(value.get("refusal_code") or ""),
        worker_id=str(value.get("worker_id") or ""),
        worker_label=str(value.get("worker_label") or ""),
        task_id=str(value.get("task_id") or ""),
        task_label=str(value.get("task_label") or ""),
        delegated_to=str(value.get("delegated_to") or ""),
    )


class _World:
    def __init__(self, authored: dict[str, Any]) -> None:
        if authored.get("has_world_index"):
            self.world_index = int(authored["world_index"])
        if "rng" in authored:
            self.rng = random.Random()
            self.rng.setstate(decode(authored["rng"]))

    def _ask(self, method: str, *args: Any, **kwargs: Any) -> Any:
        _send(
            {
                "world": {
                    "method": method,
                    "args": encode(list(args)),
                    "kwargs": encode(kwargs),
                }
            }
        )
        reply = _receive()
        if reply is None:
            raise SystemExit(0)
        if "error" in reply:
            raised = type(str(reply["error"]["type"]), (Exception,), {})
            raise raised(str(reply["error"]["message"]))
        value = decode(reply["reply"])
        return _call(value) if method == "call" else value

    def state(self, table: str | None = None) -> Any:
        return self._ask("state") if table is None else self._ask("state", table)

    def query(self, sql: str, params: Any = ()) -> Any:
        return self._ask("query", sql, params)

    def events(self, actor_id: str | None = None, outcome: str | None = None) -> Any:
        return self._ask("events", actor_id, outcome)

    def put(self, collection: str, record: dict[str, Any], *, key: str = "") -> Any:
        return self._ask("put", collection, dict(record), key=key)

    def change(
        self,
        collection: str,
        key: str,
        changes: dict[str, Any],
        *,
        by: str = "",
    ) -> Any:
        return self._ask("change", collection, key, dict(changes), by=by)

    def drop(self, collection: str, key: str = "", *, by: str = "") -> Any:
        return self._ask("drop", collection, key, by=by)

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> _Call:
        return self._ask("call", name, dict(arguments or {}))


def _raised(exc: BaseException) -> dict[str, Any]:
    return {
        "mro": [base.__name__ for base in type(exc).__mro__],
        "message": getattr(exc, "message", None)
        if isinstance(exc, ToolError)
        else str(exc),
        "category": getattr(exc, "category", None),
        "keep_writes": bool(getattr(exc, "keep_writes", False)),
    }


def _limit_memory() -> None:
    try:
        import resource

        most = 2 * 1024 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (most, most))
    except (ImportError, ValueError, OSError):
        # Not every platform lets a process lower its address space (macOS); the namespace and
        # the timeout are the boundary, this is only a backstop against a runaway allocation.
        pass


def main() -> None:
    _limit_memory()
    while (request := _receive()) is not None:
        if "authored" in request:
            authored = request["authored"]
            calls = [_call(decode(one)) for one in authored.get("calls") or []]
            world = _World(authored)
            with (
                open(os.devnull, "w", encoding="utf-8") as discarded,
                contextlib.redirect_stdout(discarded),
            ):
                outcome = evaluate_authored(
                    str(authored.get("source") or ""),
                    world,
                    kind=str(authored.get("kind") or ""),
                    name=str(authored.get("name") or ""),
                    calls=calls,
                    reference=decode(authored.get("reference") or []),
                )
            result: dict[str, Any] = {
                "ok": outcome.ok,
                "said": outcome.said,
                "broken": outcome.broken,
            }
            if hasattr(world, "rng"):
                result["rng"] = encode(world.rng.getstate())
            _send({"outcome": result})
            continue
        call = request["call"]
        namespace: dict[str, Any] = {"ToolError": ToolError, "json": json}
        try:
            with (
                open(os.devnull, "w", encoding="utf-8") as discarded,
                contextlib.redirect_stdout(discarded),
            ):
                code = compile(call["source"], f"<handler:{call['name']}>", "exec")
                exec(code, namespace)  # noqa: S102 - the isolated child exists to run it
                handle = namespace.get("handle")
                if not callable(handle):
                    # The same error the world raises in process, so the outcome reads the same.
                    raise RuntimeError("handler defines no handle(args, db)")  # noqa: TRY004
                value = handle(decode(call["args"]), _Db())
        except Exception as exc:  # noqa: BLE001 - every failure is reported to the parent
            _send({"raised": _raised(exc)})
            continue
        try:
            _send({"result": encode(value)})
        except (TypeError, ValueError) as exc:
            _send({"raised": _raised(exc)})


if __name__ == "__main__":
    # Run as `-c` with nothing on disk visible: the parent hands world_door's (stdlib-only) source in.
    from types import ModuleType

    _door = ModuleType("world_door")
    sys.modules["world_door"] = _door
    exec(compile(sys.argv[1], "world_door.py", "exec"), _door.__dict__)  # noqa: S102 - the kit's own module
    from world_door import (  # noqa: E402
        AGENT,
        is_committed,
        is_pre_run,
        is_read,
        logged_as,
        named_alike,
        row_arguments,
        same_write,
    )

    main()
