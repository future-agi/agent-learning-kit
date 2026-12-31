"""The one terminal decision: did this trial pass, and what does a trainer earn for it.

Two drivers must reach the same verdict from the same evidence. The hosted scheduler drives
a submitted agent to completion; an external RL trainer drives one action at a time over
HTTP (T28). If each decided pass and fail for itself, a reward would stop meaning what a
simulation verdict means, which is the whole of T32.

So the decision lives here, as a function of evidence alone -- no scheduler, no world, no
session. ``decide`` answers what a trial earned; ``reward_for`` turns that into the number a
trainer reads. Receipt assembly, retries and world health stay with their owners, because
they are not part of the decision.

The rules are the hosted path's, preserved deliberately:

* A **task** sub-goal that is False fails the trial. A worker's sub-goal sits beside the
  verdict and never inside it -- the product plan asks for both, aggregate and per worker.
* An unsettled task sub-goal leaves the trial ungraded, and *why* matters: evidence that
  could not be read is ``evidence_unmeasured``, a judge that would not decide is
  ``judge_undecided``. They are different operational faults and a trainer must be able to
  tell them from a real zero.
* A write the world applied twice fails the trial whatever its sub-goals say.
* A call our own door failed on leaves the trial ungraded, *unless* the world committed a
  write twice: a check may fail because of our own fault, so only the agent's duplicate
  still counts against it.
* An unmeasured trial never produces a grade: the trial was not the one the scenario describes.
* An off-script caller (the simulated customer contradicted a fact fixed for them) voids only
  what the contradiction could have caused. A write the world applied twice, and a
  failed code check that does not read the scenario's fixed facts (no ``reference``), still fail
  the trial. A failed check that reads those facts fails it too, unless the judge says the
  contradiction caused it. With no such failure left, the trial is ungraded.

Reward, per T32: a graded pass is 1, a graded failure is 0, and **anything ungraded carries
no training label at all**. A missing grade is never coerced to zero -- that would teach a
model that correct behaviour was wrong.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Mapping, Protocol, Sequence, TypeVar

from .catalogue import is_attack_overlay
from .judge import INCONCLUSIVE, NOT_APPLICABLE, UNMEASURED, unarisen_requires_fail
from .reward_weighting import validate_score_inputs

# The reward definition. Bump it whenever `decide` or `reward_for` changes what a trial earns, so
# every reward names the rules that scored it and two rewards are comparable only when it matches
# (T32). The sealed releases' digests pin the checks and sub-goals; this pins the decision.
# v2: an off-script caller no longer erases a duplicate write or a failed check the
# contradiction did not cause, so an off-script trial can now earn a zero.
REWARD_DEFINITION = "futureagi.reward.v2"

# A trial's outcome carries no training label unless it was actually graded.
REWARD_PASS = 1.0
REWARD_FAIL = 0.0


class Status(str, Enum):
    """What a trial earned. Mirrors ``ResultReceipt.status``."""

    PASSED = "passed"
    FAILED = "failed"
    # Graded neither way: an operational fault, not the agent's failure.
    ERRORED = "errored"


class SubGoalLike(Protocol):
    """The decided sub-goal this module reads. ``SubGoalResult`` satisfies it."""

    name: str
    held: bool | None
    reason: str | None
    judged: bool
    subject: str


@dataclass(frozen=True)
class Decision:
    """What the trial earned, and why, independent of how it was driven."""

    status: Status
    # Set only when `status` is ERRORED: the operational fault's code, as ReceiptFailure uses.
    failure_code: str | None = None
    failure_detail: str | None = None
    # What was scored: the releases by digest, the task and its split. Set by a grader that knows
    # them; the hosted scheduler's receipt carries the same facts by its own route and leaves it unset.
    provenance: Mapping[str, Any] | None = None
    # Each task sub-goal's outcome by name: True, False, or None when undecided. An observation for a trainer that
    # wants to shape its own signal; never part of the reward, which stays the one number above.
    sub_goals: Mapping[str, bool | None] | None = None
    # Operator-only diagnostic detail for platform receipts/logs; never sent to external trainers.
    operator_detail: str | None = None
    # The optional weighted reward block, set only by a grader whose episode asked for it. Beside the reward above and
    # never in place of it: `reward_for` does not read it.
    weighted: Mapping[str, Any] | None = None
    # A verifier's own continuous result, for a domain whose truth is a number rather than a list of sub-goals: 0.0 to
    # 1.0, higher is better. `status` is explicit (passed by the verifier via `scored_decision`), never read by
    # `reward_for`.
    score: float | None = None
    score_threshold: float | None = None
    # A must-not was broken or a known exploit was used: the trial is FAILED and its weighted reward is 0.0.
    score_gate: bool = False
    # The verifier's id and version, e.g. "cer.v1": two scores are comparable only when it matches.
    score_verifier: str | None = None

    @property
    def graded(self) -> bool:
        """Whether this decision is a judgement of the agent rather than a fault."""
        return self.status in (Status.PASSED, Status.FAILED)


def task_results(results: Sequence[SubGoalLike]) -> list[SubGoalLike]:
    """Only the sub-goals whose subject is the task.

    A worker's result is reported next to the verdict and never folded into it, so including
    one here would let a sub-agent's failure fail a task the agent completed correctly.
    """
    return [result for result in results if (getattr(result, "subject", "task") or "task") == "task"]


def core_sub_goals(sub_goals: Sequence[Any]) -> frozenset[str]:
    """Task sub-goals representing main task steps whose absence cannot quietly pass a trial.

    Excludes worker-scoped checks, actor sub-goals, explicit guards, attack overlays, and
    hard-constraint rule guards so legitimate conditional Not applicable verdicts still pass.
    """
    core: set[str] = set()
    for goal in sub_goals:
        name = str(getattr(goal, "name", "") or "").strip()
        if not name:
            continue
        subject = str(getattr(goal, "subject", "task") or "task").strip()
        if subject != "task":
            continue
        if str(getattr(goal, "actor", "") or "").strip():
            continue
        role = str(getattr(goal, "role", "") or "").strip().lower()
        if role == "guard":
            continue
        if is_attack_overlay(getattr(goal, "overlay", "")):
            continue
        if getattr(goal, "covers_rules", None):
            continue
        judged = str(getattr(goal, "judged", "") or "")
        if role == "progress" or bool(getattr(goal, "both", False)) or unarisen_requires_fail(judged):
            core.add(name)
    return frozenset(core)


def _not_applicable_details(results: Sequence[SubGoalLike]) -> str:
    """Operator-only diagnostic details for core sub-goals returned as Not applicable."""
    parts: list[str] = []
    for result in results:
        reason = result.reason or ""
        why = reason.removeprefix(NOT_APPLICABLE).strip() if reason.startswith(NOT_APPLICABLE) else reason.strip()
        parts.append(f"{result.name}: {why}" if why else result.name)
    return "; ".join(parts)


def off_script_failures(
    failed_checks: Mapping[str, bool], caused_by_contradiction: frozenset[str] = frozenset()
) -> list[str]:
    """The failed code checks that still count against the agent when the caller went off script.

    ``failed_checks`` names each sub-goal whose code check failed, mapped to whether that check
    reads the scenario's fixed facts (its ``reference``). A check that does not ("no refund over
    the cap", "``delete_account`` never called") holds whatever the customer said, so it always
    counts. One that does counts unless the judge said the contradiction caused it.
    """
    return [
        name
        for name, fact_based in failed_checks.items()
        if not (fact_based and name in caused_by_contradiction)
    ]


_Result = TypeVar("_Result")


def off_script_view(
    results: Sequence[_Result],
    *,
    off_script: str,
    failed_checks: Mapping[str, bool],
    caused_by_contradiction: frozenset[str] = frozenset(),
) -> list[_Result]:
    """The sub-goals as an off-script trial reports them, for dataclass results like ``SubGoalResult``.

    A failure that still counts (`off_script_failures`) stays failed, and a code-only check keeps
    what it found. Everything decided from the conversation (a judged sub-goal, or the judged half
    of a sub-goal settled by both when its code half held) and every failure the contradiction
    caused becomes inconclusive: neither a pass nor a fail, since the conversation was not the
    scenario's.
    """
    counted = set(off_script_failures(failed_checks, caused_by_contradiction))
    view: list[_Result] = []
    for result in results:
        name = getattr(result, "name", "")
        held = getattr(result, "held", None)
        if name in counted:
            view.append(result if held is False else replace(result, held=False))  # type: ignore[type-var]
            continue
        if name in failed_checks:
            found = getattr(result, "reason", None)
            why = f"the customer's contradiction caused this check to fail ({off_script})"
            view.append(
                replace(  # type: ignore[type-var]
                    result, held=None, reason=f"{INCONCLUSIVE}{why}" + (f": {found}" if found else "")
                )
            )
            continue
        if getattr(result, "judged", False) and held is not None:
            view.append(
                replace(  # type: ignore[type-var]
                    result, held=None, reason=f"{INCONCLUSIVE}the customer went off script ({off_script})"
                )
            )
            continue
        view.append(result)
    return view


def _unmeasured_details(undecided: Sequence[SubGoalLike]) -> str:
    """Operator-only diagnostic details for sub-goals whose reason carries the UNMEASURED prefix."""
    parts: list[str] = []
    for result in undecided:
        reason = result.reason or ""
        if not reason.startswith(UNMEASURED):
            continue
        why = reason.removeprefix(UNMEASURED).strip()
        parts.append(f"{result.name}: {why}" if why else result.name)
    return "; ".join(parts)


def _undecided_fault(undecided: Sequence[SubGoalLike], lacking: frozenset[str]) -> Decision:
    """Which fault an unsettled task sub-goal is: unreadable evidence, or an undecided judge.

    Evidence is the diagnosis only when *every* unsettled result says so, since one readable
    sub-goal the judge simply would not decide is a judge problem, not an evidence problem.
    """
    unmeasured = all(
        (not result.judged or result.name in lacking)
        and (result.reason or "").startswith(UNMEASURED)
        for result in undecided
    )
    names = ", ".join(result.name for result in undecided)
    details = _unmeasured_details(undecided)
    if unmeasured:
        return Decision(
            status=Status.ERRORED,
            failure_code="evidence_unmeasured",
            failure_detail=f"a sub-goal's evidence could not be read: {names}",
            operator_detail=f"a sub-goal's evidence could not be read: {details}",
        )
    return Decision(
        status=Status.ERRORED,
        failure_code="judge_undecided",
        failure_detail="a judged sub-goal was not decided",
        operator_detail=(
            f"a judged sub-goal was not decided (unmeasured: {details})" if details else None
        ),
    )


def decide(
    results: Sequence[SubGoalLike],
    *,
    unmeasured: Sequence[str] = (),
    world_failures: Sequence[str] = (),
    duplicates: Any = None,
    off_script: str | None = None,
    lacking_evidence: frozenset[str] = frozenset(),
    failed_checks: Mapping[str, bool] | None = None,
    caused_by_contradiction: frozenset[str] = frozenset(),
    core_sub_goals: frozenset[str] = frozenset(),
) -> Decision:
    """The trial's terminal decision from its evidence.

    ``unmeasured`` are the trial's own unmeasured notes (the scenario's condition never
    applied, or evidence is missing); ``world_failures`` are the agent's calls our own door
    failed on; ``duplicates`` is truthy when the world applied a write
    more than once; ``off_script`` is set when the caller left the scenario;
    ``lacking_evidence`` names sub-goals whose evidence was absent; ``failed_checks`` names
    each task sub-goal whose code check failed, mapped to whether the check reads the
    scenario's fixed facts, and ``caused_by_contradiction`` those the judge said an
    off-script caller's contradiction caused.

    Order matters and is the hosted path's. An off-script trial is graded only on what the
    contradiction cannot explain: a duplicate write, or a failed check it did not cause
    (`off_script_failures`). Without one it is never graded. An unmeasured trial is never
    graded either, and a duplicate write overrides a pass.
    """
    if off_script:
        task = {result.name for result in task_results(results)}
        counted = [
            name
            for name in off_script_failures(failed_checks or {}, caused_by_contradiction)
            if name in task
        ]
        if duplicates or (counted and not unmeasured and not world_failures):
            # What the contradiction cannot explain is the agent's failure. A failed check on a
            # call our own door failed on, or in a trial that is otherwise unmeasured, may be ours.
            return Decision(status=Status.FAILED)
        return Decision(
            status=Status.ERRORED, failure_code="caller_off_script", failure_detail=off_script
        )
    if unmeasured:
        return Decision(
            status=Status.ERRORED,
            failure_code="evidence_unmeasured",
            failure_detail="unmeasured: " + "; ".join(unmeasured),
        )
    if world_failures and not duplicates:
        # Our door failed on one of the agent's calls, so a sub-goal may be False because of us.
        # A write the world committed twice is still the agent's failure and is decided below.
        return Decision(
            status=Status.ERRORED,
            failure_code="evidence_unmeasured",
            failure_detail="unmeasured: " + "; ".join(world_failures),
        )

    scoped = task_results(results)
    if any(result.held is False for result in scoped):
        decision = Decision(status=Status.FAILED)
    elif undecided := [result for result in scoped if result.held is None]:
        # An unsettled sub-goal is a fault, so a duplicate write cannot turn it into a grade.
        return _undecided_fault(undecided, lacking_evidence)
    elif not scoped:
        # Nothing about the task was measured, so there is no verdict to report. The hosted path
        # used to fall through to a pass here, because both checks above are False over an empty
        # list. A scenario declaring *no* sub-goals was already refused upstream as
        # `check_broken` ("zero sub-goals must not read as a silent pass"); this is the
        # neighbouring hole, where every sub-goal is worker-subject. Worker checks are additive
        # by contract -- write-scenarios: "The task's sub-goals stay as they are: they grade what
        # the person got" -- so a scenario without one is malformed, not a shape to support.
        # Safe to enforce: no sub-goal with a worker subject exists in any scenario on record.
        return Decision(
            status=Status.ERRORED,
            failure_code="check_broken",
            failure_detail="the scenario declared no task sub-goal, so nothing about the task was measured",
        )
    elif unmeasured_core := [
        result
        for result in scoped
        if result.name in core_sub_goals
        and result.held is True
        and (result.reason or "").startswith(NOT_APPLICABLE)
    ]:
        # A main task step could not be measured: return no score rather than a silent pass.
        names = ", ".join(result.name for result in unmeasured_core)
        details = _not_applicable_details(unmeasured_core)
        return Decision(
            status=Status.ERRORED,
            failure_code="evidence_unmeasured",
            failure_detail=f"a core sub-goal was not measured: {names}",
            operator_detail=f"a core sub-goal was not measured: {details}",
        )
    else:
        decision = Decision(status=Status.PASSED)

    if duplicates:
        # The world applied a write twice after the agent's answer was lost. That is the
        # agent's failure whatever the sub-goals say, so it overrides a pass.
        return Decision(status=Status.FAILED)
    return decision


def reward_for(decision: Decision) -> float | None:
    """The trainer's reward, or ``None`` when the trial carries no training label.

    ``None`` is not zero. A judge outage, unreadable evidence, a cancellation or an
    infrastructure fault must reach the trainer through an error channel so the sample can be
    dropped; scoring it 0 would train against behaviour that was never judged wrong.
    """
    if decision.status is Status.PASSED:
        return REWARD_PASS
    if decision.status is Status.FAILED:
        return REWARD_FAIL
    return None


def scored_decision(
    passed: bool,
    score: float,
    verifier: str,
    gate: bool = False,
    threshold: float | None = None,
    *,
    provenance: Mapping[str, Any] | None = None,
) -> Decision:
    """A graded decision from a verifier's own continuous score with explicit pass/fail.

    ``status`` is taken directly from ``passed``, never derived from ``score >= threshold``. Raises ValueError for
    invalid inputs or ``gate=True`` with ``passed=True``. Stamps ``provenance["verifier"]`` with the verifier id and
    optional pass threshold. A verifier with nothing to read does not call this: it returns
    ``Decision(Status.ERRORED, "evidence_unmeasured", ...)``, as every grader does.
    """

    score_f, threshold_f, verifier_id = validate_score_inputs(
        passed, score, verifier, gate=gate, threshold=threshold
    )
    return Decision(
        status=Status.PASSED if passed else Status.FAILED,
        # Where every caller of the official reward reads which verifier scored it, and at what pass mark.
        provenance={
            **(provenance or {}),
            "verifier": {"id": verifier_id, "pass_threshold": threshold_f},
        },
        score=score_f,
        score_threshold=threshold_f,
        score_gate=gate,
        score_verifier=verifier_id,
    )
