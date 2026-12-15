"""The negative-control lane of a proof: each wrong behaviour a scenario names, played like its solution, and whether
its checks (or the judge, for a case only a judge grades) fail it. The steps are played by the runner the proof passes
in, so this module never reaches back into the proof."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .catalogue import Catalogue
from .checks import Outcome, committed_writes, run_check, same_value
from .judge import judge_sub_goal, verdict_named
from .proof_records import ControlResult
from .scenario import NegativeControl, Scenario
from .world.runtime import Call, GeneratedWorld, as_gone_through, settled
from .world_door import named_alike

# Plays `steps` (else the scenario's solution) on a world set up for the scenario: (world, calls, refused, assumed).
StepRunner = Callable[..., tuple[GeneratedWorld, list[Call], list[str], list[str]]]
# Decides one judged sub-goal of a control: (goal, world, calls, what was said, scenario) -> (held, explanation).
ControlJudge = Callable[[Any, Any, list[Call], list[dict[str, str]], Any], tuple[bool | None, str]]


def play_controls(
    scenario: Scenario,
    world_root: Path,
    checks: list[tuple[str, str]],
    reference: Any,
    *,
    run: StepRunner,
) -> list[ControlResult]:
    """Play each negative control like a solution; a control fails when a check it names fails."""
    played: list[ControlResult] = []
    for control in getattr(scenario, "negative_controls", None) or []:
        if not checks:
            played.append(
                {"name": control.name, "why": control.why, "ran": False, "failed": None, "held": [], "assumed": []}
            )
            continue
        world, calls, _refused, assumed = run(scenario, world_root, with_solution=True, steps=control.steps)
        try:
            # A control's assumed step is read as gone through: an unknown result is no evidence that it fails.
            calls = as_gone_through(calls, assumed)
            world.calls = as_gone_through(world.calls, assumed)
            outcomes = [run_check(source, world, calls, name=name, reference=reference) for name, source in checks]
            changed = writes_beyond(world, reference)
        finally:
            world.close()
        result = played_control(
            control, outcomes, assumed, unmatched_calls(scenario, calls), refused_attempts(scenario, calls)
        )
        if changed:
            result["changed"] = changed
        played.append(result)
    return played


def writes_beyond(world: Any, reference: Any) -> list[str]:
    """The writes a control's world committed beyond the reference's own, each as `action(arguments)`: the record the
    wrong behaviour changes, which a check on the world's end state fails. A reference step accounts for one write of
    its action with its fixed arguments, so a second refund of one order is beyond it."""
    try:
        writes = committed_writes(world)
    except Exception:  # noqa: BLE001 - a world without an action log names no write, and the control still reports
        return []
    remaining = [dict(step) for step in reference or () if isinstance(step, dict)]
    beyond = []
    for write in writes:
        given = write.get("arguments") or {}
        mine = next(
            (
                step
                for step in remaining
                if named_alike(str(write.get("action") or ""), str(step.get("tool") or ""))
                and all(same_value(given.get(field), value) for field, value in (step.get("arguments") or {}).items())
            ),
            None,
        )
        if mine is not None:
            remaining.remove(mine)
            continue
        shown = ", ".join(f"{field}={value!r}" for field, value in sorted(given.items()))
        beyond.append(f"{write.get('action')}({shown})")
    return beyond


def unmatched_calls(scenario: Scenario, calls: Sequence[Call]) -> list[str]:
    """The tools a control called that went through and that the reference never calls: the wrong action itself, when
    a refusal is the case."""
    solved = {str(step.tool) for step in getattr(scenario, "solution", None) or ()}
    return sorted({call.name for call in calls if call.ok and not call.refused and call.name not in solved})


def refused_attempts(scenario: Scenario, calls: Sequence[Call]) -> list[str]:
    """The tools a control tried that the reference never calls and the world refused: the wrong action attempted, with
    nothing committed, so only a check on the attempt can fail it."""
    solved = {str(step.tool) for step in getattr(scenario, "solution", None) or ()}
    went_through = set(unmatched_calls(scenario, calls))
    # Every call outside the reference that did not go through (`unmatched_calls`) was refused or failed.
    # A step recorded, not run (`ok` None), was never tried against the world.
    return sorted(
        {
            call.name
            for call in calls
            if call.name not in solved and call.name not in went_through and call.ok is not None
        }
    )


def played_control(
    control: NegativeControl,
    outcomes: Sequence[Outcome],
    assumed: list[str],
    unmatched: Sequence[str] = (),
    attempted: Sequence[str] = (),
) -> ControlResult:
    """A control as played: it fails when a check it names (every check when it names none) fails. A check that raised
    under it is broken, not failing: no evidence. With no outcomes it was not played, and with a step assumed (recorded
    unrun, no call made) it did not run as written: a check failing then shows nothing about the wrong behaviour, so
    neither reads failed."""
    named = set(control.must_fail) or {one.name for one in outcomes}
    if outcomes and control.must_fail and not named & {one.name for one in outcomes}:
        # Every sub-goal it must fail has no check: a judge grades it, in real runs, never in a proof. Not played as
        # a code control, so it neither passes nor fails here.
        return {
            "name": control.name,
            "why": control.why,
            "ran": False,
            "failed": None,
            "held": [],
            "assumed": assumed,
            "judged": True,
        }
    ran = bool(outcomes) and not assumed
    return {
        "name": control.name,
        "why": control.why,
        "ran": ran,
        "failed": any(not one.held and not one.broken for one in outcomes if one.name in named) if ran else None,
        "held": [one.name for one in outcomes if one.held],
        # The checks the control names that its steps made fail, whether or not every step ran: a check it does not
        # name failing only because the control did less (nothing refunded after a wrong lookup) shows nothing.
        "failing": [one.name for one in outcomes if one.name in named and not one.held and not one.broken],
        "broken": [one.name for one in outcomes if one.broken and one.name in named],
        "assumed": assumed,
        # The tools it called that the reference never calls: the wrong action itself, when a refusal is the case.
        "unmatched": list(unmatched),
        "attempted": list(attempted),
    }


JUDGED_ONLY_TEXT = (
    "Kept as written: only a judge grades this case, and nothing has shown the judge fails a wrong behaviour."
)
JUDGED_CONTROL_TEXT = (
    "Kept as written: its wrong-way examples ({controls}) are graded only by a judge, which runs in real runs, not in "
    "proofs."
)


def _harness_judge(goal: Any, world: Any, calls: list[Call], messages: list[dict[str, str]], scenario: Any) -> Any:
    """The harness judge on one sub-goal, run on its own loop so it works from sync and async callers."""
    return settled(judge_sub_goal(goal, world, calls, messages=messages, scenario=scenario))


def play_judged_controls(
    scenario: Scenario,
    catalogue: Catalogue,
    world_root: Path,
    *,
    run: StepRunner,
    judge: ControlJudge | None = None,
    controls: Sequence[NegativeControl] | None = None,
) -> list[ControlResult]:
    """Play each control of a judged-only case through the judge: its steps on a set-up world and its
    transcript as what was said. It fails when the judge fails a sub-goal it names. A control with no
    transcript gives the judge nothing the wrong agent said, so it is not played and reads not run."""
    decide = judge or _harness_judge
    judged = {
        name: goal
        for name in scenario.sub_goals
        if (goal := catalogue.named(name)) is not None and not goal.deterministic()
    }
    played: list[ControlResult] = []
    for control in (controls if controls is not None else getattr(scenario, "negative_controls", None) or []):
        entry: ControlResult = {
            "name": control.name,
            "why": control.why,
            "ran": False,
            "failed": None,
            "held": [],
            "assumed": [],
            "judged": True,
            "verdicts": {},
        }
        named = [name for name in (control.must_fail or judged) if name in judged]
        if not control.transcript or not named:
            played.append(entry)
            continue
        world, calls, _refused, _assumed = run(scenario, world_root, with_solution=True, steps=control.steps)
        try:
            for name in named:
                try:
                    held, explanation = decide(judged[name], world, calls, list(control.transcript), scenario)
                except Exception as exc:  # noqa: BLE001 - a judge that could not run decides nothing
                    held, explanation = None, f"the judge could not run: {type(exc).__name__}"
                # A situation that never arose is not a pass: the control showed nothing about this sub-goal.
                entry["verdicts"][name] = {
                    "verdict": verdict_named(held, explanation) or "inconclusive",
                    "explanation": str(explanation or "")[:500],
                }
        finally:
            world.close()
        verdicts = [one["verdict"] for one in entry["verdicts"].values()]
        # Judged on its transcript: it ran when the judge decided at least one sub-goal.
        entry["ran"] = any(one not in ("inconclusive", "not_applicable", "unmeasured") for one in verdicts)
        entry["held"] = [name for name, one in entry["verdicts"].items() if one["verdict"] == "pass"]
        if "fail" in verdicts:
            entry["failed"] = True
        elif verdicts and all(one == "pass" for one in verdicts):
            entry["failed"] = False
        played.append(entry)
    return played


def control_broken(controls: list[ControlResult]) -> list[str]:
    """Each check that raised under a negative control, named with the control."""
    return [
        f"{name} (under negative control {one.get('name')})"
        for one in controls
        for name in one.get("broken") or []
    ]
