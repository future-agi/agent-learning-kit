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
    _same_numbers,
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

_VOICE_HYPHEN_REF_RE = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Za-z0-9-]*[A-Za-z])(?=[A-Za-z0-9-]*\d)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+(?![A-Za-z0-9])"
)
_VOICE_SPACE_REF_RE = re.compile(
    r"^(?=[A-Za-z0-9 ]*[A-Za-z])(?=[A-Za-z0-9 ]*\d)[A-Za-z0-9]+(?: [A-Za-z0-9]+)+$"
)
_VOICE_REF_SEP_RE = re.compile(r"[-\s]+")
_NON_REF_SPACE_PREFIXES = frozenset(
    {
        "jan", "january", "feb", "february", "mar", "march", "apr", "april",
        "may", "jun", "june", "jul", "july", "aug", "august", "sep", "sept",
        "september", "oct", "october", "nov", "november", "dec", "december",
        "step", "item", "option", "room", "floor", "page", "line", "part",
        "tier", "level", "grade", "stage", "phase", "version", "day", "week",
        "month", "year", "hour", "minute", "second", "case",
    }
)


def _is_space_separated_voice_ref(text: str) -> bool:
    stripped = text.strip()
    if not _VOICE_SPACE_REF_RE.fullmatch(stripped):
        return False
    parts = stripped.split(" ")
    first = parts[0]
    if first.casefold() in _NON_REF_SPACE_PREFIXES:
        return False
    if all(part == part.upper() for part in parts):
        return True
    return len(first) <= 6 and any(part.isdigit() and len(part) >= 2 for part in parts[1:])


def _collect_voice_refs_from_value(
    value: Any, out: list[str], *, allow_space_whole: bool = False
) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if allow_space_whole and _is_space_separated_voice_ref(stripped):
            out.append(stripped)
        out.extend(_VOICE_HYPHEN_REF_RE.findall(value))
    elif isinstance(value, Mapping):
        for item in value.values():
            _collect_voice_refs_from_value(item, out, allow_space_whole=allow_space_whole)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_voice_refs_from_value(item, out, allow_space_whole=allow_space_whole)


def _extract_check_string_literals(check_source: str) -> list[str]:
    if not check_source:
        return []
    try:
        tree = ast.parse(check_source)
    except SyntaxError:
        return []
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def extract_voice_reference_ids(
    *,
    reference: Sequence[Any] = (),
    scenario: Any = None,
    check_source: str = "",
    failure_reason: str = "",
) -> tuple[str, ...]:
    """Collect canonical hyphen- or space-separated alphanumeric reference IDs for voice normalization."""
    found: list[str] = []
    _collect_voice_refs_from_value(reference, found, allow_space_whole=True)
    if scenario is not None:
        solution = getattr(scenario, "solution", None) or ()
        for step in solution:
            args = step.get("arguments") if isinstance(step, Mapping) else getattr(step, "arguments", None)
            _collect_voice_refs_from_value(args, found, allow_space_whole=True)
        for attr in ("presented", "presented_fields", "instruction", "name"):
            _collect_voice_refs_from_value(getattr(scenario, attr, None), found, allow_space_whole=False)
    for literal in _extract_check_string_literals(check_source):
        _collect_voice_refs_from_value(literal, found, allow_space_whole=True)
    if failure_reason:
        _collect_voice_refs_from_value(failure_reason, found, allow_space_whole=False)

    # Deduplicate preserving order, and drop ambiguous compact collisions with distinct canonical forms.
    unique = list(dict.fromkeys(found))
    by_compact: dict[str, set[str]] = {}
    for ref in unique:
        compact = _VOICE_REF_SEP_RE.sub("", ref).casefold()
        by_compact.setdefault(compact, set()).add(ref)
    return tuple(
        ref for ref in unique if len(by_compact[_VOICE_REF_SEP_RE.sub("", ref).casefold()]) == 1
    )


def normalize_voice_ref_text(text: str, refs: Sequence[str]) -> str:
    """Rewrite spoken hyphen/space/case variants of canonical reference IDs while preserving all digits/letters."""
    if not text or not refs:
        return text
    updated = text
    for ref in refs:
        compact = _VOICE_REF_SEP_RE.sub("", ref)
        if not compact:
            continue
        pattern = re.compile(
            r"(?<![A-Za-z0-9])"
            + r"[-\s]*".join(re.escape(ch) for ch in compact)
            + r"(?![A-Za-z0-9])",
            re.IGNORECASE,
        )

        def _replace(match: re.Match[str], canonical: str = ref) -> str:
            token = match.group(0)
            if token == canonical:
                return token
            return canonical if _same_numbers(token, canonical) else token

        updated = pattern.sub(_replace, updated)
    return updated


def normalize_voice_ref_value(value: Any, refs: Sequence[str]) -> Any:
    """Recursively normalize voice reference strings in tool calls and read-only world snapshots."""
    if not refs:
        return value
    if isinstance(value, str):
        return normalize_voice_ref_text(value, refs)
    if isinstance(value, Call):
        return replace(
            value,
            arguments=normalize_voice_ref_value(value.arguments, refs),
            result=normalize_voice_ref_value(value.result, refs),
        )
    if isinstance(value, dict):
        return {k: normalize_voice_ref_value(v, refs) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize_voice_ref_value(item, refs) for item in value]
    if isinstance(value, tuple):
        return tuple(normalize_voice_ref_value(item, refs) for item in value)
    return value


class VoiceRefNormalizedWorld:
    """Read-only proxy that normalizes spoken hyphen/space reference variants for voice check re-evaluation."""

    def __init__(self, world: Any, refs: Sequence[str]) -> None:
        self._world = world
        self._refs = tuple(refs)

    def state(self, *args: Any, **kwargs: Any) -> Any:
        return normalize_voice_ref_value(self._world.state(*args, **kwargs), self._refs)

    def events(self, *args: Any, **kwargs: Any) -> Any:
        return normalize_voice_ref_value(self._world.events(*args, **kwargs), self._refs)

    def read_file(self, *args: Any, **kwargs: Any) -> Any:
        return normalize_voice_ref_value(self._world.read_file(*args, **kwargs), self._refs)

    def query(self, sql: str, params: Any = None) -> Any:
        rows = (
            self._world.query(sql)
            if params is None
            else self._world.query(sql, params)
        )
        if rows:
            return normalize_voice_ref_value(rows, self._refs)
        # Retry SQL queries whose literal/params carry canonical hyphen/space refs against spoken DB forms.
        for variant_fn in (
            lambda r: _VOICE_REF_SEP_RE.sub("", r),
            lambda r: _VOICE_REF_SEP_RE.sub(" ", r),
        ):
            alt_sql = sql
            alt_params = params
            changed = False
            for ref in self._refs:
                alt = variant_fn(ref)
                if alt == ref:
                    continue
                if ref in alt_sql:
                    alt_sql = alt_sql.replace(ref, alt)
                    changed = True
                if isinstance(alt_params, (list, tuple)):
                    replaced = type(alt_params)(
                        item.replace(ref, alt) if isinstance(item, str) and ref in item else item
                        for item in alt_params
                    )
                    if replaced != alt_params:
                        alt_params = replaced
                        changed = True
                elif isinstance(alt_params, dict):
                    replaced_dict = {
                        k: v.replace(ref, alt) if isinstance(v, str) and ref in v else v
                        for k, v in alt_params.items()
                    }
                    if replaced_dict != alt_params:
                        alt_params = replaced_dict
                        changed = True
            if not changed:
                continue
            retry_rows = (
                self._world.query(alt_sql)
                if alt_params is None
                else self._world.query(alt_sql, alt_params)
            )
            if retry_rows:
                return normalize_voice_ref_value(retry_rows, self._refs)
        return normalize_voice_ref_value(rows, self._refs)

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
