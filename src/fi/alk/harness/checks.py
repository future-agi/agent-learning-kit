"""Running a check the harness wrote, and deciding what its answer means.

A check is Python because an environment can be a database, a filesystem or a page, and any
little assertion language invented here would fit only the first. It is given the two things a
run leaves behind and returns a sentence when something is wrong:

    def check(world, calls):
        rows = world.state()["orders"]
        if len(rows) != 1:
            return f"{len(rows)} orders, expected 1"
        if not any(c.name == "order_combo_meal" for c in calls):
            return "the combo was never ordered"
        return None

``world`` is the environment afterwards. ``calls`` is every tool call that was made, each with
its arguments and whether it succeeded — so a check can insist not only that a call happened but
that it happened with the right arguments, which is the difference between booking 11 PM and
booking 10 PM.

A check that raises is a broken check, not a failed one, and is reported that way. Confusing the
two would let a typo read as a finding about the agent.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Callable

from .world.handler_child import (
    _ID_NOISE,
    answered,
    came_before,
    committed_writes,
    evaluate_authored,
    exactly_once,
    repeated_commits,
    retried_timeouts,
    same_id,
    same_value,
    succeeded,
)
from .world.handler_child import takes_reference as _takes_reference
from .world.runtime import Call, GeneratedWorld


_NUMERIC_PRECISION_RE = re.compile(r"\d[.:/]\d")


def is_non_id_numeric_string(value: str) -> bool:
    """True for strings where '.', ':', '/', or a leading '-' carry numeric meaning (doses, amounts, ratios, negatives)."""
    stripped = value.strip()
    return stripped.startswith("-") or bool(_NUMERIC_PRECISION_RE.search(stripped))


def _is_voice_reference_id(value: str) -> bool:
    """Whether a reference argument string looks like an identifier/reference number."""
    stripped = value.strip()
    if (
        not stripped
        or len(stripped) > 64
        or len(stripped.split()) > 4
        or is_non_id_numeric_string(stripped)
    ):
        return False
    compact = _ID_NOISE.sub("", stripped).lstrip("+")
    return len(compact) >= 2 and compact.isalnum() and any(ch.isdigit() for ch in compact)


def _collect_voice_ref_ids(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if _is_voice_reference_id(stripped):
            out.append(stripped)
    elif isinstance(value, Mapping):
        for item in value.values():
            _collect_voice_ref_ids(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_voice_ref_ids(item, out)


def extract_voice_reference_ids(reference: Sequence[Any]) -> tuple[str, ...]:
    """Collect wanted identifier/reference strings from `reference_of(solution)` steps."""
    found: list[str] = []
    for step in reference or ():
        args = (
            step.get("arguments")
            if isinstance(step, Mapping)
            else getattr(step, "arguments", None)
        )
        _collect_voice_ref_ids(args, found)
    return tuple(dict.fromkeys(found))


def _match_voice_ref(
    value: str,
    refs: Sequence[str],
    ref_set: frozenset[str],
    *,
    blocked: frozenset[str] = frozenset(),
) -> str:
    if not value or value in ref_set or is_non_id_numeric_string(value):
        return value
    for wanted in refs:
        if is_non_id_numeric_string(wanted):
            continue
        if any(same_id(wanted, existing) for existing in blocked):
            continue
        if same_id(value, wanted):
            return wanted
    return value


def _existing_wanted_by_field(
    records: Sequence[Mapping[Any, Any]], ref_set: frozenset[str]
) -> dict[Any, frozenset[str]]:
    """Field -> wanted IDs already present verbatim on at least one sibling record."""
    found: dict[Any, set[str]] = {}
    for record in records:
        for field, val in record.items():
            if isinstance(val, str) and val in ref_set:
                found.setdefault(field, set()).add(val)
    return {field: frozenset(vals) for field, vals in found.items()}


def normalize_voice_ref_value(
    value: Any,
    refs: Sequence[str],
    *,
    _ref_set: frozenset[str] | None = None,
    _blocked_by_field: Mapping[Any, frozenset[str]] | None = None,
) -> Any:
    """Replace whole-string identifier values and dict keys with wanted reference IDs via `same_id`,
    never merging two records that already exist separately in the same collection."""
    if not refs:
        return value
    ref_set = frozenset(refs) if _ref_set is None else _ref_set
    if isinstance(value, str):
        return _match_voice_ref(value, refs, ref_set)
    if isinstance(value, Call):
        return replace(
            value,
            arguments=normalize_voice_ref_value(value.arguments, refs, _ref_set=ref_set),
            result=normalize_voice_ref_value(value.result, refs, _ref_set=ref_set),
        )
    if isinstance(value, dict):
        claimed_keys = {k for k in value if isinstance(k, str) and k in ref_set}
        sibling_mappings = [v for v in value.values() if isinstance(v, Mapping)]
        child_blocked = (
            _existing_wanted_by_field(sibling_mappings, ref_set)
            if len(sibling_mappings) > 1
            else None
        )
        out: dict[Any, Any] = {}
        for k, v in value.items():
            new_k = k
            if isinstance(k, str) and k not in ref_set:
                candidate = _match_voice_ref(
                    k, refs, ref_set, blocked=frozenset(claimed_keys)
                )
                if candidate != k:
                    new_k = candidate
                    claimed_keys.add(new_k)
            if isinstance(v, str):
                blocked = (_blocked_by_field or {}).get(k, frozenset())
                new_v: Any = _match_voice_ref(v, refs, ref_set, blocked=blocked)
            elif isinstance(v, Mapping) and child_blocked:
                new_v = normalize_voice_ref_value(
                    v, refs, _ref_set=ref_set, _blocked_by_field=child_blocked
                )
            else:
                new_v = normalize_voice_ref_value(v, refs, _ref_set=ref_set)
            out[new_k] = new_v
        return out
    if isinstance(value, (list, tuple)):
        sibling_mappings = [item for item in value if isinstance(item, Mapping)]
        child_blocked = (
            _existing_wanted_by_field(sibling_mappings, ref_set)
            if len(sibling_mappings) > 1
            else None
        )
        items = [
            normalize_voice_ref_value(
                item,
                refs,
                _ref_set=ref_set,
                _blocked_by_field=child_blocked if isinstance(item, Mapping) else None,
            )
            for item in value
        ]
        return tuple(items) if isinstance(value, tuple) else items
    return value


class VoiceRefNormalizedWorld:
    """Read-only proxy for voice check retries that normalizes whole-string IDs in `state()`."""

    def __init__(self, world: Any, refs: Sequence[str]) -> None:
        self._world = world
        self._refs = tuple(refs)

    def state(self, *args: Any, **kwargs: Any) -> Any:
        return normalize_voice_ref_value(self._world.state(*args, **kwargs), self._refs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._world, name)


@dataclass
class Outcome:
    """What one check said."""

    name: str
    held: bool
    said: str = ""
    broken: bool = False
    unmeasured: str = ""

    def line(self) -> str:
        mark = "!" if self.broken else ("x" if self.held else " ")
        return f"  [{mark}] {self.name}" + (f" — {self.said}" if self.said else "")


def takes_reference(checker: object) -> bool:
    """Whether a check, or its source, accepts the reference call sequence."""
    return _takes_reference(checker)


def reference_of(solution: Sequence[Any]) -> list[dict[str, Any]]:
    """The reference a check is given: each step's tool and only the arguments it marks fixed."""
    steps = []
    for step in solution or ():
        step = step if isinstance(step, dict) else step.model_dump()
        arguments = dict(step.get("arguments") or {})
        fixed = step.get("fixed")
        if isinstance(fixed, (dict, list)):
            arguments = {
                name: value for name, value in arguments.items() if name in fixed
            }
        steps.append({"tool": step.get("tool"), "arguments": arguments})
    return steps


def _evaluate(
    source: str,
    world: Any,
    *,
    kind: str,
    name: str,
    calls: Sequence[Any] = (),
    reference: Sequence[Any] = (),
) -> Any:
    from .world.handler_host import authored_execution_mode, run_authored

    if mode := authored_execution_mode(world):
        return run_authored(
            source, world, kind=kind, name=name, calls=calls, reference=reference, mode=mode
        )
    return evaluate_authored(
        source,
        world,
        kind=kind,
        name=name,
        calls=calls,
        reference=reference,
        helpers=check_namespace(),
    )


def check_reads(checker: object) -> tuple[str, ...]:
    """The evidence a check reads, from its own code: `world_state` when it reads the world, `tool_calls` when it
    reads the agent's calls or the world's action log (`world.events`). A check whose code cannot be read is taken to
    read both."""
    both = ("world_state", "tool_calls")
    source = checker if isinstance(checker, str) else getattr(checker, "_alk_source", None)
    if not source:
        return both
    try:
        body = ast.parse(source).body
    except SyntaxError:
        return both
    entry = getattr(checker, "_alk_entry", "check")
    function = next(
        (node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == entry),
        None,
    )
    if function is None:
        return both
    params = [one.arg for one in function.args.args]
    world, calls = (params + ["", ""])[:2]
    names = [node.id for node in ast.walk(function) if isinstance(node, ast.Name)]
    used = set(names)
    log_reads = sum(
        1
        for node in ast.walk(function)
        if isinstance(node, ast.Attribute)
        and node.attr == "events"
        and isinstance(node.value, ast.Name)
        and node.value.id == world
    )
    reads_log = log_reads > 0
    receivers = sum(
        1
        for node in ast.walk(function)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == world
    )
    if world and names.count(world) > receivers:
        # The world handed to a helper or another name: what that reads is not followed, so it may read either.
        return both
    out = []
    # The world read for anything but its action log is its state.
    if world and names.count(world) > log_reads:
        out.append("world_state")
    if (calls and calls in used) or reads_log:
        out.append("tool_calls")
    return tuple(out)


# Read-only helpers every check is given beside `world` and `calls`, each with whether it reads what a call came to
# (went through, answered, committed, timed out): a check that uses one is never proof of a step that did not run, as
# a call recorded but not run came to nothing. One table, so a new helper is never given without saying which.
_HELPERS: dict[str, tuple[Callable[..., Any], bool]] = {
    "answered": (answered, True),
    "succeeded": (succeeded, True),
    "came_before": (came_before, True),
    "exactly_once": (exactly_once, True),
    "same_id": (same_id, False),
    "same_value": (same_value, False),
    "retried_timeouts": (retried_timeouts, True),
    "repeated_commits": (repeated_commits, True),
    "committed_writes": (committed_writes, True),
}
CHECK_HELPERS = {name: helper for name, (helper, _reads) in _HELPERS.items()}
# The helpers that read what a call came to.
OUTCOME_HELPERS = frozenset(name for name, (_helper, reads) in _HELPERS.items() if reads)


def check_namespace() -> dict[str, Any]:
    """The names every check is given when it runs, wherever it runs (authoring, a hosted trial's phase worker, an
    injected local world): the helpers authoring tells checks to use, such as ``same_id``. One set, so a check that
    proves while authoring never fails on a name a trial does not give it."""
    return dict(CHECK_HELPERS)


def run_check(
    source: str,
    world: GeneratedWorld,
    calls: Sequence[Call],
    *,
    name: str = "check",
    reference: Sequence[dict[str, Any]] = (),
) -> Outcome:
    """Execute one check against what the run left behind, with the reference when it takes one."""
    result = _evaluate(
        source,
        world,
        kind="check",
        name=name,
        calls=calls,
        reference=reference,
    )
    return Outcome(name, result.ok, result.said, result.broken, result.unmeasured)


def all_held(outcomes: Sequence[Outcome]) -> bool:
    return all(one.held for one in outcomes) and not any(one.broken for one in outcomes)


def broken(outcomes: Sequence[Outcome]) -> list[Outcome]:
    return [one for one in outcomes if one.broken]


def run_world_check(
    source: str, world: GeneratedWorld, *, name: str = "check"
) -> Outcome:
    """Execute one check about the world itself, rather than about a run.

    A world check asks whether the environment is usable at all, so it is written ``check(world)``
    and there are no calls to give it. Both arities are accepted, because the difference is not
    worth a rejection: a check written ``check(world, calls)`` out of habit is answering the same
    question, and gets an empty list.
    """
    result = _evaluate(source, world, kind="world-check", name=name)
    return Outcome(name, result.ok, result.said, result.broken)
