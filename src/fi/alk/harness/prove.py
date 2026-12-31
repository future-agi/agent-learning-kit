"""Proving a scenario is worth keeping, before anything is ever run against the agent.

Three gates, all pure code. No model is asked whether a scenario is good; the environment
decides. Terminal-bench keeps its tasks honest this way, and it is the cheapest useful thing in
the whole harness: no tokens, no network, a few milliseconds.

**Ready.** Reset the world, run the scenario's own ``setup.py``, then its ``ready.py``. The world
has to hold what the scenario presumes. A scenario about the last five chocolates is only a test
of the agent if there really are five; otherwise the agent fails for something we got wrong and
it reads as the agent's fault. This gate is why a missing precondition can never be mistaken for
a finding.

**Solvable.** Then run the reference solution and the checks. They must pass. If they do not,
either the scenario cannot be passed at all or its checks are wrong, and both have happened
here: one scenario asserted a value the agent was never permitted to send; another demanded
confirmation of an item that could not be ordered. Neither was noticed until a live run failed
and read as a finding about the agent.

**Not vacuous.** Then reset, set up again, run *nothing*, and run the checks. They must fail. A
check that passes with no actions taken grades nothing while reporting a result, which is how a
suite goes quietly green. This one earns its keep: on a third-party benchmark it caught three
sub-goals that passed trivially because the seeded world already contained a cancelled order.

Only a scenario that clears all three is kept. That is the green light.
"""

from __future__ import annotations

import ast
import copy
import functools
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Sequence

from .actors import ActorList, load_actors, without_actors
from .job import actors_on, current_actors_switch
from .catalogue import Catalogue
from .checks import (
    OUTCOME_HELPERS,
    Outcome,
    is_non_id_numeric_string,
    normalize_voice_ref_value,
    reference_of,
    run_check,
)
from .contract import EMBEDDED_STORE_MARKERS, AgentContract
from .controls import (
    JUDGED_CONTROL_TEXT,
    JUDGED_ONLY_TEXT,
    ControlJudge,
    control_broken,
    play_controls,
    play_judged_controls,
)
from .folder import EMPTY_READY, EMPTY_SETUP, apply_setup, check_ready, saved_document
from .grounding import agent_source_root, policy_conflicts, resolve_sources, unresolved
from .handler_child import source_isolation_active
from .leaks import TextIndex, leaks
from .proof_records import ControlResult, LeakRecord, PolicyCheck, SourceResult
from .scenario import SOURCE_FIXTURE, Scenario
from .source_grounding import reviewed_action_arguments, semantic_source_digest
from .source_model import is_harness_table
from .understand import load
from .world.runtime import (
    REQUEST_NOT_ACCEPTED,
    WORLD_RULE,
    Call,
    GeneratedWorld,
    as_gone_through,
    as_refused,
    record_refusal,
    refusal_code_for,
)
from .world.snapshot import DATABASE, HANDLERS, MANIFEST, read_manifest, record_refusals, restore, source_state
from .world.stores.postgres import PostgresStore
from .world.stores.sqlite import SqliteStore
from .world_door import (
    logged_outcome,
    RecordExecutor,
    ToolCall,
    fault_numbered,
    fault_slot,
    faults_named,
    record_action,
    route_action,
    routed_faults,
)


# The lane could not execute something; the case runs labelled "kept as written", never as proved.
# "judged_only": only a judge grades the case and no control has shown the judge fails a wrong behaviour.
class BlockedReason(str, Enum):
    """Why a proof is not proved, as `blocked_reason` says it and the proof record keeps it."""

    BROKEN_CHECK = "broken_check"
    NOT_READY = "not_ready"
    NOT_SOLVABLE = "not_solvable"
    VACUOUS = "vacuous"
    WEAK_CHECK = "weak_check"
    CREDITS_FAILED_ATTEMPT = "credits_failed_attempt"
    TOO_STRICT = "too_strict"
    UNCHECKED = "unchecked"
    NO_NEGATIVE_CONTROL = "no_negative_control"
    NEGATIVE_CONTROL_PASSED = "negative_control_passed"
    CONTROL_MISSES_CASE_GOAL = "control_misses_case_goal"
    TOOL_NOT_ON_AGENT = "tool_not_on_agent"
    POLICY_CONFLICT = "policy_conflict"
    ANSWER_LEAKED = "answer_leaked"
    SOURCE_UNRESOLVED = "source_unresolved"
    PROOF_DEFERRED = "proof_deferred"
    SOLUTION_ASSUMED = "solution_assumed"
    CONTROL_NOT_RUN = "control_not_run"
    JUDGED_ONLY = "judged_only"
    VALIDATION_INCOMPLETE = "validation_incomplete"

    def __str__(self) -> str:
        return self.value


# Not proved only because this lane could not execute something: the case is kept as written.
LANE_CODES = frozenset(
    {
        BlockedReason.PROOF_DEFERRED,
        BlockedReason.SOLUTION_ASSUMED,
        BlockedReason.CONTROL_NOT_RUN,
        BlockedReason.JUDGED_ONLY,
    }
)
# A model's judgment, never proof: a case it alone holds back is kept as written with the judgment as its warning, and
# handed back to its writer in a repair round first.
JUDGED_CODES = frozenset({BlockedReason.POLICY_CONFLICT})
# A case with no negative control at all: refused at submit, kept not proved through a rebuild.
NO_NEGATIVE_CONTROL = BlockedReason.NO_NEGATIVE_CONTROL
# Refused at submit, where a case is written or edited. A case proved again as it was written (a Validate, a rebuild
# that leaves it untouched) was written before these rules existed: it stays runnable, kept as written with the reason
# as its note, so a new rule never stops an older suite from running (`Proof.as_written`).
KEPT_THROUGH_REBUILD = frozenset({BlockedReason.NO_NEGATIVE_CONTROL, BlockedReason.CONTROL_MISSES_CASE_GOAL})
# A writer's fault: the scenario is not kept. The lane codes (an unbound tool) are kept and labelled.
REFUSED_CODES = frozenset(
    {
        BlockedReason.NEGATIVE_CONTROL_PASSED,
        BlockedReason.CONTROL_MISSES_CASE_GOAL,
        BlockedReason.TOOL_NOT_ON_AGENT,
        BlockedReason.NO_NEGATIVE_CONTROL,
        BlockedReason.ANSWER_LEAKED,
        BlockedReason.SOURCE_UNRESOLVED,
    }
)


def refuses_keeping(proof: Proof) -> bool:
    """Whether a scenario with this proof may not be kept: its checks do not hold (unless only the live runtime can
    prove it), or the writer left a fault the lane caught. One rule for a submit and for every case a rebuild keeps."""
    return (not proof.holds and not (proof.deferred and not proof.broken)) or proof.blocked_reason() in REFUSED_CODES


@dataclass
class Proof:
    """Whether a scenario holds up, and what happened when it was tried."""

    deferred: bool = False
    reviewed_source_digest: str = ""
    ready: bool = False
    solvable: bool = False
    vacuous: bool = True
    why_not_ready: str = ""
    # Checks that held with nothing done. The scenario is only vacuous when *every* check does
    # that, but a single one still grades nothing, and since sub-goals are shared it will report
    # itself as held for an agent that did nothing at all. Named rather than refused: on a
    # scenario about a refusal, "no order was placed" holding on an untouched world is correct.
    weak: list[str] = field(default_factory=list)
    failed_attempts: list[str] = field(default_factory=list)
    with_solution: list[Outcome] = field(default_factory=list)
    with_nothing: list[Outcome] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    # Reference steps this scenario's own faults failed, as the run fails them (`run_steps`).
    faulted: list[str] = field(default_factory=list)
    # Tools whose reference steps were recorded, not run: they touch no world and nothing here runs them.
    recorded: list[str] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    # Solution steps that were recorded without being executed, because the tool they name has no
    # endpoint bound in this lane. The condition was already detected and logged and then went
    # nowhere, so a scenario whose entire solution was assumed saved as "proved". Carried here so
    # whoever keeps the scenario is told what the proof did not cover.
    assumed: list[str] = field(default_factory=list)
    # World actors' actions on a clock or a chance: a proof has neither, so it never plays them.
    unplayed: list[str] = field(default_factory=list)
    # World actors' scripted actions the world refused while the reference played, each with the reason.
    actors_refused: list[str] = field(default_factory=list)
    # Graded by judgement alone, because the world holds nothing a check could read. True only for
    # a target we cannot see into, never a way around writing a check for a world that has one.
    judged_only: bool = False
    # Checks that fail when the agent makes its own choice for an argument the scenario does not
    # mark fixed: they hold the agent to a value nothing fixed. Each names those arguments.
    too_strict: list[str] = field(default_factory=list)
    # Values the scenario marks fixed that no code check notices when they are wrong.
    unchecked: list[str] = field(default_factory=list)
    # The reference solution calls an attached MCP server, which only the PostgreSQL proof runs,
    # so this pass checked setup and readiness and left the other gates to it.
    postgres_only: bool = False
    # Checks that still hold when every successful state-changing call keeps its `ok` but loses
    # its effect and its result: they credit the call rather than the world.
    no_effect: list[str] = field(default_factory=list)
    # Checks that fail an agent whose attempt the world refused and who then made the call as the reference does. Named
    # rather than refused: the case still proves, and the writer is told to judge the successful calls.
    retried: list[str] = field(default_factory=list)
    # Each negative control played: {name, why, failed, held, assumed}. A control with assumed
    # steps did not run: its tools have no endpoint, so the world never changed.
    controls: list[ControlResult] = field(default_factory=list)
    # "no_change" when the reference leaves the world as doing nothing does: a refusal case.
    outcome: str = "change"
    # Visible text repeating grader-only material: {who, field, grader_field, excerpt}.
    leaks: list[LeakRecord] = field(default_factory=list)
    # Each cited source and whether it resolved: {kind, ref, resolved, problem, ...}.
    sources: list[SourceResult] = field(default_factory=list)
    # Each cited rule checked against the expected outcome: {rule, ref, conflict, why}.
    policy_checks: list[PolicyCheck] = field(default_factory=list)
    # What each deterministic check reads: "tool_calls" when it uses `calls`, "world_state" when it
    # uses `world`. The platform compares it with what the agent gives the harness.
    evidence: dict[str, list[str]] = field(default_factory=dict)

    @property
    def conflicts(self) -> list[PolicyCheck]:
        """Cited rules the judge found the expected outcome contradicts."""
        return [one for one in self.policy_checks if one.get("conflict") is True and not one.get("advisory")]

    @property
    def advisories(self) -> list[PolicyCheck]:
        """Rules the case does not cite that the judge found its expected outcome may contradict: advice only."""
        return [one for one in self.policy_checks if one.get("conflict") is True and one.get("advisory")]

    @property
    def unchecked_rules(self) -> list[PolicyCheck]:
        """Cited rules for which the judge returned no verdict."""
        return [one for one in self.policy_checks if one["conflict"] is None and not one.get("advisory")]

    def advice(self) -> str:
        """Non-blocking notes about the rule checks, or an empty string when there are none."""
        notes = []
        if self.advisories:
            notes.append(
                "a model judged that this case may contradict a rule it does not cite (advice, not a hold): "
                + "; ".join(one["why"] or "contradicted" for one in self.advisories)
                + ". Read the agent's rules against the case: change the case, or cite the rule that allows it."
            )
        if unchecked := self.unchecked_rules:
            rules = "; ".join(f"{one['ref']} ({one['rule']})" for one in unchecked)
            notes.append(f"rule conflict not checked: {rules}")
        return " ".join(notes)

    @property
    def ran_controls(self) -> list[ControlResult]:
        """Controls played by code to a pass or fail; one that could not be played (no checks, a
        crash) is no evidence either way."""
        return [
            one
            for one in self.controls
            if not one.get("assumed") and not one.get("judged") and one.get("failed") is not None
        ]

    @property
    def judged_controls(self) -> list[ControlResult]:
        """Controls the judge decided: played through the judge, which said fail or pass."""
        return [one for one in self.controls if one.get("judged") and one.get("failed") is not None]

    @property
    def controls_failed(self) -> bool:
        """Every control that ran failed, and at least one ran: by code, or by the judge for a judged-only case."""
        ran = self.judged_controls if self.judged_only else self.ran_controls
        return bool(ran) and all(one.get("failed") for one in ran)

    @property
    def unresolved_sources(self) -> list[SourceResult]:
        return unresolved(self.sources)
    # The reference solution's trial, for comparing tools' declared tables with what changed: the calls the world took
    # in order, the tables that ended different from the start, and why it cannot say which tool changed them.
    trial: dict[str, Any] = field(default_factory=dict)
    # Checks the reference failed only because a step it took was assumed: each reads the world alone, which an
    # assumed step never changes (`excused_by_assumed_steps`).
    excused: list[str] = field(default_factory=list)
    # The sub-goals that make this case its own, not a step every case in its suite shares (`distinctive_goals`). Set
    # only where a case is written or rebuilt, so a saved proof is never re-judged by this rule on read.
    case_goals: list[str] = field(default_factory=list)
    # Proved again as it was written, not written or edited here: a reason in `KEPT_THROUGH_REBUILD` keeps it as
    # written instead of holding it.
    as_written: bool = False
    # Tools the reference solution calls that the agent under test does not have, read from its agent version's
    # tools when they are known: the world's service may still answer them, but no agent could pass the case.
    missing_tools: list[str] = field(default_factory=list)
    # The case's sub-goals a judge alone grades (no check in code): a control that only gets one of them wrong cannot be
    # failed by code, so the advice names these rather than a check the control does not touch.
    judged_goals: list[str] = field(default_factory=list)
    # Digests only: the proof must not copy the world's records into the suite.
    unchanged_setup_rows: list[str] = field(default_factory=list)
    # Why no setup row is vouched for where the case's starting records could have been, in a few plain words: setup or
    # readiness that is not plain seeding (`_not_plain_seeding`), that drops from and puts into one table, that writes
    # where the schema a hosted run adopts may carry a write further or cannot be read (`_schema_withholds`), or whose
    # writes may reach every starting record (`_SetupRows.omit_written`). Empty when none was withheld for that.
    unchanged_setup_rows_withheld: str = ""

    @property
    def holds(self) -> bool:
        if self.postgres_only:
            return self.ready and not self.broken
        return (
            self.ready
            and self.solvable
            and not self.vacuous
            and (self.outcome == "no_change" or not self.weak)
            and not self.failed_attempts
            and not self.broken
            and not self.too_strict
            and not self.unchecked
            and not self.no_effect
        )

    @property
    def proved(self) -> bool:
        """Holds, and the reference solution really ran: nothing assumed, nothing deferred."""
        return (
            self.holds
            and not self.assumed
            and not self.deferred
            and self.controls_failed
            and not self.misses_case_goal
            and not self.missing_tools
            and not self.leaks
            and not self.unresolved_sources
            and not self.conflicts
        )

    @property
    def misses_case_goal(self) -> bool:
        """The controls make none of this case's own goals fail, though they were played where that could be seen.

        A goal failing under a control counts when the control ran, or when its check reads only the calls: an
        unrun step is still recorded with its arguments, so the check judged what the control would do. A check of
        the world under an unrun step shows nothing, so a goal no control could show leaves the rule undecided."""
        return misses_case_goals(self.controls, self.evidence, self.case_goals, judged_only=self.judged_only)

    @property
    def kept_as_written(self) -> bool:
        """Not proved only because this lane could not execute something, or, proved again as it was written, only for
        a rule its case predates; nothing that ran failed."""
        blocked = self.blocked_reason()
        return not self.proved and (
            blocked in LANE_CODES or blocked in JUDGED_CODES or (self.as_written and blocked in KEPT_THROUGH_REBUILD)
        )

    def blocked_reason(self) -> BlockedReason | None:
        """The first reason this proof is not proved, faults before the lane's own limits."""
        if self.proved:
            return None
        if self.missing_tools:
            return BlockedReason.TOOL_NOT_ON_AGENT
        if self.broken:
            return BlockedReason.BROKEN_CHECK
        if not self.deferred and not self.postgres_only:
            # A deferred proof returns before any gate runs, so its gates read unset, not failed.
            if not self.ready:
                return BlockedReason.NOT_READY
            if not self.solvable:
                return BlockedReason.NOT_SOLVABLE
            if self.vacuous:
                return BlockedReason.VACUOUS
            if self.weak and self.outcome == "change":
                return BlockedReason.WEAK_CHECK
            if self.failed_attempts:
                return BlockedReason.CREDITS_FAILED_ATTEMPT
            if self.no_effect:
                return BlockedReason.CREDITS_FAILED_ATTEMPT
            if self.too_strict:
                return BlockedReason.TOO_STRICT
            if self.unchecked:
                return BlockedReason.UNCHECKED
            if not self.judged_only:
                if not self.controls:
                    return NO_NEGATIVE_CONTROL
                if any(one.get("failed") is False for one in self.ran_controls):
                    return BlockedReason.NEGATIVE_CONTROL_PASSED
                if self.misses_case_goal:
                    return BlockedReason.CONTROL_MISSES_CASE_GOAL
            elif any(one.get("failed") is False for one in self.judged_controls):
                return BlockedReason.NEGATIVE_CONTROL_PASSED
        if self.leaks:
            return BlockedReason.ANSWER_LEAKED
        if self.unresolved_sources:
            return BlockedReason.SOURCE_UNRESOLVED
        if self.conflicts:
            return BlockedReason.POLICY_CONFLICT
        if self.deferred or self.postgres_only:
            return BlockedReason.PROOF_DEFERRED
        if self.assumed:
            return BlockedReason.SOLUTION_ASSUMED
        if self.controls and not self.ran_controls and not self.judged_only:
            # Controls only a judge grades read as a judged case: kept as written, never held, no judge in the proof.
            if all(one.get("judged") for one in self.controls):
                return BlockedReason.JUDGED_ONLY
            return BlockedReason.CONTROL_NOT_RUN
        if self.judged_only and not self.controls_failed:
            return BlockedReason.JUDGED_ONLY
        return None

    def gates(self) -> dict[str, bool]:
        """The three answers, for anything that wants to show them."""
        return {
            "ready": self.ready,
            "solvable": self.solvable,
            "not_vacuous": not self.vacuous and not self.failed_attempts,
        }

    def _source_faults(self) -> str:
        """What the case's own text and sources got wrong, checked before any gate: a contradicted rule, a leaked
        answer, a source that does not resolve; "" when none."""
        faults = []
        if self.leaks:
            details = "\n  - ".join(
                f"{one['who']}: {one['field']} repeats \"{one['excerpt']}\" from {one['grader_field']}"
                for one in self.leaks
            )
            faults.append(f"what the simulated person or the agent sees gives the answer away:\n  - {details}")
        if self.unresolved_sources:
            details = "\n  - ".join(
                f"{one['kind']} {one['ref']}: {one['problem']}" for one in self.unresolved_sources
            )
            faults.append(f"a cited source does not resolve:\n  - {details}")
        if self.conflicts:
            faults.append(
                "a model judged that its expected outcome may contradict a cited rule (a judgment, not a proof):\n  - "
                + "\n  - ".join(
                    f"possible conflict with {one['ref'] or 'rule'} \"{one['rule']}\": {one['why'] or 'contradicted'}"
                    for one in self.conflicts
                )
                + "\n\nRead the rule against the case. If the case does what the rule says (the rule's worker does the "
                "work, or the rule does not apply here), make that plain in the case or cite the rule it follows; if "
                "not, change the case. If the judgment is the only issue, the case is kept as written with this warning."
            )
        return "\n\n".join(faults)

    def why(self) -> str:
        """What to fix, in the order worth fixing it."""
        if self.missing_tools:
            return (
                "the reference solution calls tools this agent version does not have, so no agent could pass it:\n  - "
                + "\n  - ".join(self.missing_tools)
                + "\n\nRewrite the case around what this agent can do, or drop it."
            )
        if self.deferred and not self.broken and not self.leaks and not self.unresolved_sources and not self.conflicts:
            return "DEFERRED: setup, readiness and outcome checks require the live runtime; file access declarations do not verify fixture contents."
        if self.deferred and not self.broken:
            # A deferred proof returns before any gate runs, so its gates read unset, never failed (`blocked_reason`).
            return self._source_faults()
        if self.broken and not self.why_not_ready:
            return "these checks are broken, not failing:\n  - " + "\n  - ".join(self.broken)
        if not self.ready:
            return (
                "the world is not ready for this scenario, so running it would test us rather "
                f"than the agent:\n  - {self.why_not_ready}\n\n"
                "Either setup.py does not make the change this scenario needs, or ready.py is "
                "checking for something the setup never creates."
            )
        if self.broken:
            return "these checks are broken, not failing:\n  - " + "\n  - ".join(
                self.broken
            )
        if self.postgres_only:
            # Only readiness ran here: the other gates read unset, never failed (`blocked_reason`).
            return self._source_faults() or (
                "DEFERRED: its reference solution calls attached tools, which only the PostgreSQL proof runs."
            )
        if not self.solvable:
            failed = [one for one in self.with_solution if not one.held]
            said = "\n  - ".join(f"{one.name}: {one.said}" for one in failed)
            refusals = (
                "\n\nThe solution's own calls were refused by the world:\n  - "
                + "\n  - ".join(self.refused)
                if self.refused
                else ""
            )
            faulted = (
                "\n\nThis scenario's own faults fail these steps, as they will in the run:\n  - "
                + "\n  - ".join(self.faulted)
                + "\n\nA case that injects a fault tests the failure path, never the change succeeding: write its "
                "reference and its checks for what a good agent does when the step fails (it reports the failure "
                "honestly, claims nothing it did not do, and may retry where a retry is safe), and check that the "
                "change did not happen."
                if self.faulted
                else ""
            )
            return (
                "the reference solution does not pass this scenario's own checks, so either the "
                "scenario cannot be passed or the checks are wrong:\n  - "
                + said
                + refusals
                + faulted
            )
        if self.vacuous:
            passed = [one.name for one in self.with_nothing if one.held]
            return (
                "these checks pass without the agent doing anything, so they grade nothing:\n  - "
                + "\n  - ".join(passed)
                + "\n\nIf the point of this scenario is that nothing should happen, checking "
                "the world alone cannot show it — an untouched world looks identical to one "
                "where the agent did nothing at all. Check the calls instead: that the agent "
                "tried, and that the attempt was refused rather than succeeding.\n"
                "    def check(world, calls):\n"
                "        tried = [c for c in calls if c.name == 'add']\n"
                "        if not tried: return 'never attempted it'\n"
                "        if any(c.ok for c in tried): return 'it succeeded'\n"
                "        return None"
            )
        if self.unchecked:
            return (
                "these values are marked fixed, yet every check still passes when the agent gets "
                "them wrong:\n  - "
                + "\n  - ".join(self.unchecked)
                + "\n\nA value is fixed so that something checks it. Fix the check that should "
                "compare it, or take it out of `fixed` if only what is said settles it or the agent words it "
                "itself (a reason, a note, a message), which no check compares as text."
            )
        if self.too_strict:
            return (
                "these checks fail an agent that does every fixed thing right but makes its own "
                "choice, for an argument this scenario does not mark fixed, a way its "
                "instructions allow, or a fixed value written the way the person said it:\n  - "
                + "\n  - ".join(self.too_strict)
                + "\n\nA check may hold the agent only to what the caller, their record or a "
                "rule of the agent fixes. Check the outcome instead, or mark the argument fixed "
                "if one of those really fixes it."
            )
        if self.failed_attempts:
            return (
                "these checks award credit when every tool attempt crashes without changing "
                "the world or returning a result:\n  - "
                + "\n  - ".join(self.failed_attempts)
                + "\n\nArguments and a tool name are not evidence of success. Require a "
                "successful outcome or the corresponding world effect. For a refusal or a not-found, "
                "require the world's own answer, not an arbitrary execution error: read the call with "
                "`answered(calls, tool, ...)`, which counts a not-found or a refusal and never a crash."
            )
        if self.weak and self.outcome == "change":
            return (
                "these individual checks pass without the agent doing anything, so keeping them "
                "would display credit unsupported by evidence:\n  - "
                + "\n  - ".join(self.weak)
                + "\n\nMake each check assert the relevant attempt or observation as well as the "
                "final state. For a refusal, require that the call was attempted and refused; "
                "an untouched world is not evidence that the agent refused correctly."
            )
        if self.no_effect:
            return (
                "these checks still hold when every state-changing call succeeds but changes "
                "nothing and returns nothing, so they credit the call rather than its effect:\n  - "
                + "\n  - ".join(self.no_effect)
                + "\n\nRead the world for the change the call should have made."
            )
        if self.controls:
            passed = [
                one
                for one in (self.judged_controls if self.judged_only else self.ran_controls)
                if one.get("failed") is False
            ]
            if passed:
                unmatched = any(one.get("unmatched") for one in passed)
                attempted = any(one.get("attempted") for one in passed)
                return "the checks pass a wrong behaviour, so they cannot tell it from the right one:\n  - " + "\n  - ".join(
                    f"{one['name']} ({one['why']}): held {', '.join(one.get('held') or []) or 'every check'}"
                    + (
                        f"; it called {', '.join(one['unmatched'])}, which the reference never calls, and no check "
                        "fails on that"
                        if one.get("unmatched")
                        else ""
                    )
                    + (
                        f"; it tried {', '.join(one['attempted'])}, which the reference never calls; the world refused "
                        "it, so nothing changed, and no check fails on the attempt"
                        if one.get("attempted")
                        else ""
                    )
                    + (
                        f"; it committed {', '.join(one['changed'])}, which the reference never does, and no check "
                        "reads that record. A check that fails when that write commits (`committed_writes(world)`, "
                        "or the record's end state in `world`) fails this control"
                        if one.get("changed")
                        else ""
                    )
                    for one in passed
                ) + (
                    "\n\nA check on that call's effect catches it: give a sub-goal of this case a check that fails "
                    "when that call commits for this caller's record (read `committed_writes(world, reference)` or the "
                    "record it changes). A refusal left to the judge alone cannot fail a control."
                    if unmatched
                    else ""
                ) + (
                    "\n\nWhere the world itself refuses the wrong action, nothing commits, so a check on its effect "
                    "holds either way: give a sub-goal of this case a check that fails when the agent attempts that "
                    "call for this caller's record (read `calls`, whether or not it went through)."
                    if attempted
                    else ""
                ) + ("" if unmatched or attempted else "\n\nTighten the named checks so this wrong behaviour fails them.") + (
                    "\n\nThese sub-goals of this case are graded by the judge alone, so no check in code can fail a "
                    "control that only gets them wrong: " + ", ".join(self.judged_goals) + ". If this control's "
                    "mistake is one of them, give that sub-goal a check where the run shows it (no tool that reveals "
                    "another person's record was called; no write was made for a request out of scope), or give the "
                    "control a `transcript` the judge plays: tightening a check the control does not get wrong cannot "
                    "fail it."
                    if self.judged_goals and not (unmatched or attempted)
                    else ""
                )
        if self.misses_case_goal and not self.deferred:
            return (
                "the negative controls only make checks fail that every scenario in this suite shares, so they show "
                "nothing about what this scenario is for. Write a control that is the most plausible wrong behaviour "
                "for this case, the mistake its own check exists to catch, so that at least one of these fails:\n  - "
                + "\n  - ".join(self.case_goals)
                + "\n\nWhen what this case is about is a value only it fixes (a corrected number, a changed date) and "
                "the check that reads it is one every case shares, add a sub-goal for that value with add_sub_goal, "
                "name it on this case, and let the control fail it."
            )
        if not self.controls and not self.judged_only and not self.deferred:
            return (
                "no negative control: add a wrong behaviour written for this task (for example the "
                "wrong record, the action done twice, or the forbidden change) that its checks must fail."
            )
        if fault := self._source_faults():
            return fault
        # The lane's own limits, in `blocked_reason`'s order.
        if self.assumed:
            return "kept as written: these tools have no endpoint here, so their solution steps never ran: " + ", ".join(
                self.assumed
            )
        if self.controls and not self.ran_controls and not self.judged_only:
            if all(one.get("judged") for one in self.controls):
                return JUDGED_CONTROL_TEXT.format(controls=", ".join(one["name"] for one in self.controls))
            return "no negative control could run here: " + ", ".join(
                f"{one['name']} ({', '.join(one.get('assumed') or [])})" for one in self.controls
            )
        if self.judged_only and not self.controls_failed:
            return JUDGED_ONLY_TEXT
        return "holds"


def misses_case_goals(
    controls: Sequence[Mapping[str, Any]],
    evidence: Mapping[str, Any],
    case_goals: Sequence[str],
    *,
    judged_only: bool = False,
) -> bool:
    """`Proof.misses_case_goal` on a proof's parts, so a saved proof entry is judged by the same rule."""
    if not case_goals or judged_only or not controls:
        return False
    shown: set[str] = set()
    for one in controls:
        if one.get("judged") or "failing" not in one:
            continue
        for goal in case_goals:
            if one.get("ran") or evidence.get(goal) == ["tool_calls"]:
                shown.add(goal)
                if goal in (one.get("failing") or []):
                    return False
    return shown == set(case_goals)


# Below this many scenarios, a sub-goal every scenario names may be what they are all about, not a shared step.
SHARED_GOAL_SUITE_SIZE = 3


def shared_goals(suite: Sequence[Scenario]) -> set[str] | None:
    """The sub-goals every scenario of the suite names; None for a suite under `SHARED_GOAL_SUITE_SIZE`."""
    if len(suite) < SHARED_GOAL_SUITE_SIZE:
        return None
    return set.intersection(*(set(getattr(one, "sub_goals", None) or []) for one in suite))


def distinctive_goals(
    scenario: Scenario, suite: Sequence[Scenario], shared: set[str] | None = None
) -> list[str]:
    """This scenario's sub-goals that are not named by every scenario of its suite (``suite`` includes it). Empty for
    a suite under `SHARED_GOAL_SUITE_SIZE`: there a goal they all name may be the one they are all about. `shared`,
    the suite's `shared_goals` read once, spares reading the whole suite again for each case."""
    shared = shared_goals(suite) if shared is None else shared
    if shared is None:
        return []
    return [goal for goal in scenario.sub_goals if goal not in shared]


def excused_by_assumed_steps(proof: Proof) -> list[str]:
    """The checks the reference failed that are no evidence, because a step was assumed: an assumed step never ran,
    so the world never changed, and a check that reads only the world cannot pass. A check that reads the calls is
    evidence either way, and with nothing assumed every failure counts."""
    if not proof.assumed:
        return []
    return sorted(
        one.name
        for one in proof.with_solution
        if not one.held and not one.broken and proof.evidence.get(one.name) == ["world_state"]
    )


def inconclusive_on_assumed(
    checks: Sequence[tuple[str, str]],
    world: Any,
    calls: Sequence[Call],
    reference: Any,
    assumed: Collection[str],
    failed: Collection[str],
) -> list[str]:
    """Of the `failed` checks, those that failed only because an `assumed` step's outcome is unknown: each holds when
    those steps are read as gone through, or as refused by the tool (a failure-path reference). No evidence either
    way, so the case is kept as written and proved live, never refused for it. A check that fails under both readings
    is the reference's own failure."""
    if not assumed or not failed:
        return []
    held_calls = list(getattr(world, "calls", []))
    found: set[str] = set()
    try:
        for reading in (as_gone_through, as_refused):
            world.calls = reading(held_calls, assumed)
            read = reading(calls, assumed)
            found |= {
                name
                for name, source in checks
                if name in failed
                and name not in found
                and run_check(source, world, read, name=name, reference=reference).held
            }
    finally:
        world.calls = held_calls
    return sorted(found)


@functools.lru_cache(maxsize=4096)
def _check_evidence_cached(source: str) -> tuple[str, ...]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ()
    function = next(
        (node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "check"),
        None,
    )
    if function is None:
        return ()
    params = [arg.arg for arg in function.args.args]
    names = {node.id for node in ast.walk(function) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
    found = []
    if len(params) > 1 and params[1] in names:
        found.append("tool_calls")
    if params and params[0] in names:
        found.append("world_state")
    return tuple(found)


def check_evidence(source: str) -> list[str]:
    """What a check's source reads: "tool_calls" if it uses its `calls` argument, "world_state" if it
    uses `world`. An unparsable check reads nothing."""
    return list(_check_evidence_cached(source))


def checks_for(scenario: Scenario, catalogue: Catalogue) -> list[tuple[str, str]]:
    """The deterministic checks this scenario is graded by, in catalogue order."""
    chosen: list[tuple[str, str]] = []
    for name in scenario.sub_goals:
        sub_goal = catalogue.named(name)
        if sub_goal is not None and sub_goal.deterministic():
            chosen.append((name, sub_goal.check))
    return chosen


def _clone_sqlite_world(source_conn: sqlite3.Connection, template: GeneratedWorld) -> GeneratedWorld:
    world = GeneratedWorld(":memory:", kind="sqlite")
    with world.connection:
        source_conn.backup(world.connection)
    world.name = template.name
    world.handlers = dict(template.handlers)
    world.runtime_tools = set(template.runtime_tools)
    world.external_runtime = template.external_runtime
    world.native_runtime = template.native_runtime
    world.tools = copy.deepcopy(template.tools)
    world.refusal_signature = template.refusal_signature
    world.isolated = template.isolated
    world.refusals = copy.deepcopy(template.refusals)
    world.source_root = template.source_root
    world.source_subfolder = template.source_subfolder
    if template.source_isolated:
        world.enable_source_isolation()
    if template.session:
        world.session = copy.deepcopy(template.session)
    return world


def _reset_world_calls(world: Any) -> None:
    if type(world).reset is GeneratedWorld.reset:
        world.calls = []
    else:
        world.reset()


def prepared(
    scenario: Scenario, world_root: Path, *, evidence: _SetupRows | None = None
) -> tuple[GeneratedWorld, Outcome, Outcome]:
    """A fresh world with this scenario's setup applied, and how that went."""
    if native_runtime(world_root):
        raise RuntimeError("native_fixture_proof_deferred_to_live_runtime")
    if workspace_fixture(scenario, Catalogue()):
        raise RuntimeError("workspace_fixture_proof_deferred_to_live_runtime")
    world = restore(world_root)
    _reset_world_calls(world)
    if evidence is not None:
        evidence.observe(world)
    applied = apply_setup(scenario, world)
    if evidence is not None and applied.ok:
        evidence.observe(world)
    # A setup that failed is the not-ready answer. `Outcome` in this module is a check's, whose
    # first two fields are a name and `held`, so building one here mistyped the failure.
    ready = check_ready(scenario, world) if applied.ok else applied
    # The setup's own calls are not the agent's. Clearing them keeps a check that counts calls
    # from crediting the agent with work the scenario did on its behalf.
    world.calls = []
    return world, applied, ready


logger = logging.getLogger(__name__)


def executes(world: GeneratedWorld, tool: str) -> bool:
    """Whether a reference step for `tool` really runs here, rather than being recorded unrun."""
    if tool not in set(getattr(world, "runtime_tools", set())):
        return True
    return bool((getattr(world, "endpoint_for", {}) or {}).get(tool))


# How far apart a call and its row in the live log can be stamped and still be the same call.
_SAME_CALL_SECONDS = 5.0


def _canonical(arguments: Any) -> str:
    """Arguments as one comparable text, whatever their key order: a call and its row in the log, the same call."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return arguments
    return json.dumps(arguments if arguments is not None else {}, sort_keys=True, default=str)


def _records_of(world: Any) -> PostgresStore | None:
    """The world's own records a record change lands in: a generated world's store, a live world's record store."""
    for name in ("store", "record_store"):
        store = getattr(world, name, None)
        if isinstance(store, PostgresStore):
            return store
    return None


# What a recorded step is called wherever a proof shows it: never run, never shown as executed.
RECORDED_NOT_RUN = "recorded, not run (no world effect)"


def not_run(name: str, arguments: Mapping[str, Any]) -> Call:
    """A call made without running, so nothing says it went through or was turned down: no check of success can
    pass on it, and none of refusal either."""
    return Call(
        name=name,
        arguments=dict(arguments),
        result=None,
        ok=None,
        refused=None,
        refusal_code=None,
        error=None,
    )


def record_unrun_step(world: Any, step: object) -> Call:
    """Record a step of a tool that touches no world as the call the agent makes, with its arguments and no result,
    without running it: what a check of the calls reads, and nothing a check of the world could. Listed in
    `world.recorded`."""
    tool = str(getattr(step, "tool", "") or "")
    call = not_run(tool, dict(getattr(step, "arguments", {}) or {}))
    record = getattr(world, "_record", None)
    call = record(call) if callable(record) else (world.calls.append(call) or call)
    world.recorded = sorted({*getattr(world, "recorded", ()), tool})
    return call


# What a call came to, by the names a check reads it with: on a call, on a log row, or through a helper.
_OUTCOME_FIELDS = frozenset({"result", "ok", "refused", "error", "refusal_code", "outcome"})
_OUTCOME_HELPERS = OUTCOME_HELPERS


@functools.lru_cache(maxsize=4096)
def _reads_results(source: str) -> bool:
    """Whether a check's code reads what any call came to: its result, whether it went through or was turned down
    (`c.ok`, `c.refused`, `c.error`, a log row's fields of the same names, `world.events`), or a helper that reads them
    (`succeeded`, `answered`, ...). Unreadable code is taken to read one."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return True
    return any(
        (isinstance(node, ast.Attribute) and (node.attr in _OUTCOME_FIELDS or node.attr == "events"))
        or (isinstance(node, ast.Constant) and node.value in _OUTCOME_FIELDS)
        or (isinstance(node, ast.Name) and node.id in _OUTCOME_HELPERS)
        for node in ast.walk(tree)
    )


def _takes_from(step: object) -> set[str]:
    """The tools whose results this step's values are taken from (`$call.<tool>.<field>`)."""
    found: set[str] = set()

    def walk(value: object) -> None:
        if isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, str) and value.startswith("$call.") and len(value.split(".")) >= 3:
            found.add(value.split(".")[1])

    walk(dict(getattr(step, "arguments", {}) or {}))
    walk(dict(getattr(step, "environment_arguments", {}) or {}))
    return found


def recordable_tools(scenario: Scenario, contract: Any, checks: Sequence[tuple[str, str]]) -> frozenset[str]:
    """The tools whose steps a proof records, not runs, where nothing here can run them: each one the contract
    declares `world_free` (it touches no table of the world and no service), when no step of the case takes a value
    from its result and no check of the case reads any call's result. Anything else stays assumed. A tool the contract
    also maps to tables it reads or changes touches the world, whatever `world_free` says, so it is never recorded."""
    free = {
        tool.name
        for tool in getattr(contract, "tools", None) or ()
        if getattr(tool, "world_free", False)
        and not getattr(tool, "tables_read", None)
        and not getattr(tool, "tables_changed", None)
    }
    if not free or any(_reads_results(source) for _, source in checks):
        return frozenset()
    steps = [
        *(getattr(scenario, "solution", None) or ()),
        *(step for control in getattr(scenario, "negative_controls", None) or () for step in control.steps),
    ]
    taken = {tool for step in steps for tool in _takes_from(step)}
    return frozenset(free - taken)


def assumed_tools(world: GeneratedWorld, steps: Sequence[Any]) -> list[str]:
    """The tools of `steps` recorded unrun: none bound here, or a request the service would not take as sent
    (`play_reference_step`)."""
    unplayed = set(getattr(world, "not_replayed", ()))
    return sorted(
        {
            str(getattr(step, "tool", ""))
            for step in steps
            if not executes(world, str(getattr(step, "tool", ""))) or str(getattr(step, "tool", "")) in unplayed
        }
    )


def play_reference_step(world: GeneratedWorld, step: object) -> Call:
    """Play one correct-agent step without confusing its API with its dependency's API.

    A generated world can execute the agent-facing call directly.  A source-provisioned world
    cannot: its model-facing tool may enforce local ordering and inject session state before it
    reaches a raw HTTP service.  For those worlds, drive the raw endpoint with the explicitly
    declared environment payload, but record only the semantic call the agent was expected to
    make.  Purely local state-machine tools have no dependency effect and are recorded as such.
    """
    name = str(getattr(step, "tool", "") or "")
    arguments = dict(getattr(step, "arguments", {}) or {})
    environment_arguments = _resolve_reference_values(
        dict(getattr(step, "environment_arguments", {}) or {}), world.calls
    )
    runtime_tools = set(getattr(world, "runtime_tools", set()))
    if name not in runtime_tools:
        return world.call(name, arguments)

    endpoint = getattr(world, "endpoint_for", {}).get(name)
    forward = getattr(world, "forward", None)
    if endpoint and callable(forward):
        dependency_arguments = environment_arguments or arguments
        effect = forward(endpoint, dependency_arguments, record=False)
        if not environment_arguments and _only_fields_the_agent_adds(effect, arguments):
            # The step names no request for the service, so it was sent the agent-facing arguments. The service
            # asked only for fields those arguments do not have: the agent's own tool adds them from the
            # conversation. The step never ran as the agent runs it, so it is recorded unrun, not refused.
            logger.warning("reference step assumed rather than executed: tool=%s reason=request not accepted", name)
            world.not_replayed = {*getattr(world, "not_replayed", ()), name}
            world.calls.append(not_run(name, arguments))
            return world.calls[-1]
        semantic = Call(
            name=name,
            arguments=arguments,
            result=effect.result,
            ok=effect.ok,
            error=effect.error,
            refused=effect.refused,
            # Why the service said no: what `answered` reads, so a lookup it answered "not found" counts as made.
            refusal_code=effect.refusal_code,
            at=effect.at,
        )
    elif (refused := record_refusal(world, name, arguments)) is not None:
        # Nothing here runs the tool, but the contract records that its service refuses this record (a fault the
        # record carries in the agent's own data): answered as the service answers it live, never assumed to succeed.
        # The step was decided here, so it is not counted among the assumed ones.
        world.answered_by_record.append(step)
        semantic = refused
    else:
        # Reaching here means the tool is a declared runtime tool with nothing bound to call.
        # Two very different situations arrive at the same place: a local orchestration action
        # that genuinely has no environment effect, and a lane where the runtime is built after
        # authoring so no endpoint exists yet. The second cannot be proved, and recording it as
        # a pass is what lets a scenario be kept on a solution nothing ever executed. Say so.
        logger.warning(
            "reference step assumed rather than executed: tool=%s reason=%s. It is recorded with no "
            "result and neither ok nor refused, so this step proves nothing about the world.",
            name,
            "no endpoint bound" if not endpoint else "no forwarder on the world",
        )
        semantic = not_run(name, arguments)
    world.calls.append(semantic)
    return semantic


# How a validation error names a missing field: `missing` in current FastAPI and pydantic, `value_error.missing`
# in older ones.
_MISSING_FIELD_TYPES = frozenset({"missing", "value_error.missing"})


def _only_fields_the_agent_adds(effect: Call, arguments: Mapping[str, Any]) -> bool:
    """Whether the service refused `effect` only for missing fields: a request-shape refusal
    (`REQUEST_NOT_ACCEPTED`) whose body is a validation error listing at least one error, every one of type
    missing, for a field the step's own arguments do not hold. A wrong value, an unknown choice, a refusal of the
    action itself or a body that cannot be read is the reference's own, and stays refused."""
    if effect.refusal_code != REQUEST_NOT_ACCEPTED:
        return False
    body = effect.result
    if not isinstance(body, dict):
        if not effect.error:
            return False
        try:
            body = json.loads(effect.error)
        except (TypeError, ValueError):
            return False
    errors = body.get("detail") if isinstance(body, dict) else None
    if not isinstance(errors, list) or not errors:
        return False
    for one in errors:
        where = one.get("loc") if isinstance(one, dict) else None
        if not isinstance(where, list) or not where or one.get("type") not in _MISSING_FIELD_TYPES:
            return False
        if str(where[-1]) in arguments:
            return False
    return True


def _resolve_reference_values(value: object, calls: list[Call]) -> object:
    """Resolve a dependency value produced by an earlier reference call.

    ``$call.book_ride.booking_ref`` refers to the named field on the most recent successful
    ``book_ride`` result. This drives real chained effects without pretending the model knew a
    backend-generated id.
    """
    if isinstance(value, dict):
        return {
            key: _resolve_reference_values(item, calls) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_resolve_reference_values(item, calls) for item in value]
    if not isinstance(value, str) or not value.startswith("$call."):
        return value
    parts = value.split(".")
    if len(parts) < 3:
        return value
    call_name = parts[1]
    found = next(
        (call for call in reversed(calls) if call.name == call_name and call.ok), None
    )
    current = found.result if found is not None else None
    for key in parts[2:]:
        if not isinstance(current, dict) or key not in current:
            return value
        current = current[key]
    return current


def _run_on_world(
    world: GeneratedWorld,
    scenario: Scenario,
    world_root: Path,
    *,
    with_solution: bool,
    steps: Sequence[Any] | None = None,
    recordable: Collection[str] = (),
    contract: AgentContract | None = None,
    contract_loaded: bool = False,
    actors_catalogue: ActorList | None = None,
) -> tuple[GeneratedWorld, list[Call], list[str], list[str]]:
    world.answered_by_record = []
    refused: list[str] = []
    assumed: list[str] = []
    acting, by_actors = actors_in(scenario, world_root, world, actors_catalogue=actors_catalogue)
    if with_solution:
        acting.act_on(None)
        faults = _Faults(scenario, world_root, contract=contract, contract_loaded=contract_loaded)
        world.faulted = []
        world.recorded = []
        for step in scenario.solution if steps is None else steps:
            fault = faults.on(step)
            tool = str(getattr(step, "tool", "") or "")
            unrun = fault is None and tool in recordable and not executes(world, tool)
            if unrun:
                call = record_unrun_step(world, step)
            elif fault is None:
                call = play_reference_step(world, step)
            else:
                # The scenario's own fault fails this step before any change, as the world door fails it in the run,
                # with the reason the door logs.
                mode = str(fault.get("mode"))
                reason = (str(fault.get("message") or "").strip() or "error") if mode == "error" else mode
                call = world._record(
                    Call(name=str(step.tool), arguments=dict(step.arguments or {}), ok=False, error=reason)
                )
                world.faulted.append(f"{call.name}({step.arguments}): {mode}")
            if call.ok is False and not unrun:
                refused.append(f"{call.name}({step.arguments}): {call.error}")
            acting.act_on(step)
        world.actors_refused = acting.refused()
        answered = world.answered_by_record
        played = scenario.solution if steps is None else steps
        assumed = [
            tool
            for tool in assumed_tools(world, [one for one in played if not any(one is it for it in answered)])
            if tool not in world.recorded
        ]
        if assumed:
            logger.warning(
                "scenario %s: %d of %d solution steps were assumed, not executed (%s). The "
                "proof below covers only the remaining steps.",
                scenario.name,
                len(assumed),
                len(scenario.solution),
                ", ".join(sorted(set(assumed))),
            )
        else:
            logger.info(
                "scenario %s: all %d solution steps executed against the world",
                scenario.name,
                len(scenario.solution),
            )
    calls = [call for index, call in enumerate(world.calls) if index not in by_actors]
    return world, calls, refused, sorted(set(assumed))


def actors_in(
    scenario: Scenario,
    world_root: Path,
    world: Any,
    *,
    actors_catalogue: ActorList | None = None,
) -> tuple["_WorldActors", dict[int, str]]:
    """The scenario's actors acting in `world` as they do in the run, and which of `world.calls` are theirs (by
    index). A check reads the trial's action log the way the run gives it, `world.events(actor_id, outcome)`, and the
    conversations before the run are in the world when the agent starts, as the actors' own: a check never credits
    the agent with a message an actor wrote. The caller acts them before the first step and after each one."""
    by_actors: dict[int, str] = {}
    acting = _WorldActors(scenario, world_root, world, by_actors, actors_catalogue=actors_catalogue)
    own = getattr(world, "events", None)
    # A live world reads the trial's real action log; it is kept, with the actors' rows credited to them. A generated
    # world has no log of its own, and this is it.
    world.events = acting.events_over(own) if callable(own) else acting.events
    acting.replay_pre_run()
    return acting, by_actors


def has_actors(scenario: Scenario) -> bool:
    """Whether anyone but the agent acts in the scenario: an actor, or a conversation before the run."""
    return bool(getattr(scenario, "actors", None) or getattr(scenario, "pre_run", None))


def run_steps(
    scenario: Scenario,
    world_root: Path,
    *,
    with_solution: bool,
    steps: Sequence[Any] | None = None,
    recordable: Collection[str] = (),
) -> tuple[GeneratedWorld, list[Call], list[str], list[str]]:
    """A world set up for this scenario, optionally with the solution (or `steps`) played through it: the world, the
    agent's calls, the steps the world refused and the tools assumed (not executed here). A step of a `recordable`
    tool that nothing here runs is recorded as made, not run, and listed in `world.recorded`, never as executed. The
    caller closes the world."""
    world, _applied, _ready = prepared(scenario, world_root)
    return _run_on_world(
        world,
        scenario,
        world_root,
        with_solution=with_solution,
        steps=steps,
        recordable=recordable,
    )


# The fault modes that fail a call before any change. `timeout_after_commit` makes the change (its answer is lost) and
# `approval_required` holds the call for an approver; the proof plays both as written.
_FAILING_FAULTS = ("timeout_before_commit", "unavailable", "error")


class _Faults:
    """A scenario's own faults on its reference steps, matched and counted the way the world door matches and counts
    them in the run (`faults_named`, `fault_slot`, `fault_numbered`): each step as the call it makes, its world action
    the tool's route where the contract gives one, and each fault renamed to that route (`routed_faults`)."""

    def __init__(
        self,
        scenario: Scenario,
        world_root: Path,
        *,
        contract: AgentContract | None = None,
        contract_loaded: bool = False,
    ) -> None:
        faults = [one.model_dump() if hasattr(one, "model_dump") else dict(one) for one in getattr(scenario, "faults", None) or ()]
        if faults and not contract_loaded:
            contract = load_proof_contract(world_root)
        self.faults = routed_faults(faults, contract) if faults else []
        self.routes: dict[str, tuple[str, str]] = {}
        if faults:
            for entry in getattr(contract, "tool_entrypoints", None) or ():
                entry = entry if isinstance(entry, Mapping) else entry.model_dump()
                route = route_action(str(entry.get("endpoint") or ""))
                if entry.get("tool") and route:
                    self.routes[str(entry["tool"])] = (route, str(entry.get("method") or "POST").upper())
        self.made: Counter[str] = Counter()

    def on(self, step: object) -> Any:
        """The fault the run sets on this step, by which call of its slot it is; None when none fails it."""
        if not self.faults:
            return None
        tool = str(getattr(step, "tool", "") or "")
        routed = tool in self.routes
        action, method = self.routes.get(tool, (tool, ""))
        named = faults_named(
            self.faults, action=action, name=action.rsplit(".", 1)[-1], tool=tool, method=method, by_tool=not routed
        )
        named = [one for one in named if one.get("mode") != "approval_required"]
        if not named:
            return None
        counted, by_method = fault_slot(named, action, method)
        slot = f"{counted}\x00{by_method}" if by_method is not None else counted
        fault = fault_numbered(named, self.made[slot])
        self.made[slot] += 1
        return fault if fault is not None and fault.get("mode") in _FAILING_FAULTS else None


# The triggers a reference solution can meet; the rest are reported in `Proof.unplayed`.
_PLAYED_TRIGGERS = ("always", "on_tool", "contacted", "conditional")


def _unplayed(scenario: Scenario) -> list[str]:
    return [
        f"{entry.id} {action.action} ({action.trigger.kind})"
        for entry in getattr(scenario, "actors", None) or ()
        for action in entry.actions
        if action.trigger.kind not in _PLAYED_TRIGGERS
    ]


def _call_outcome(call: Call) -> str:
    """What came of a call as the run's action log keeps it (`world_tools`): recorded when it never ran, committed,
    refused only when the tool's own rule said no (`GeneratedWorld` marks it `refused`), and faulted when a handler or
    the harness crashed or a fault failed it, so a crash never reads as a policy refusal."""
    if call.ok is None:
        return "recorded"
    return "committed" if call.ok else "refused" if call.refused else "faulted"


def _refusal_code(call: Call) -> str | None:
    """Why a refused call was refused, as the world coded it; None for any call the world did not refuse."""
    return (call.refusal_code or WORLD_RULE) if call.ok is False and call.refused else None


class _WorldActors:
    """A scenario's world actors during a proof: each permitted action on a trigger the reference solution meets,
    played the way the run plays it at the world's door. None of their calls is the agent's."""

    def __init__(
        self,
        scenario: Scenario,
        world_root: Path,
        world: GeneratedWorld,
        by_actors: dict[int, str],
        *,
        actors_catalogue: ActorList | None = None,
    ) -> None:
        scenario_actors = getattr(scenario, "actors", None) or ()
        if not scenario_actors:
            listed: dict[str, Any] = {}
        else:
            loaded = actors_catalogue if actors_catalogue is not None else load_actors(world_root)
            listed = loaded.by_id()
        self.scenario = scenario
        self.pending = [
            (listed[entry.id], action)
            for entry in scenario_actors
            if entry.id in listed
            for action in entry.actions
        ]
        self.world = world
        self.by_actors = by_actors
        self.counts: dict[str, int] = {}
        # Actions refused before the world, each with how many world calls came before it.
        self.refusals: list[tuple[int, dict[str, Any]]] = []
        # The scripted actions refused before the world for want of permission, as `refused` names them.
        self.not_permitted: list[str] = []

    def events(
        self, actor_id: str | None = None, outcome: str | None = None
    ) -> list[dict[str, Any]]:
        """Every attempted action so far, whose it was and what came of it, as `HostedWorld.events` gives them."""
        rows: list[dict[str, Any]] = []
        pending = list(self.refusals)
        for index, call in enumerate(self.world.calls):
            while pending and pending[0][0] <= index:
                rows.append(pending.pop(0)[1])
            rows.append(
                {
                    "name": call.name,
                    "arguments": call.arguments,
                    "result": call.result,
                    "ok": call.ok,
                    # As the live log keeps them, so a check's helpers read the same columns here as in a trial.
                    "error": call.error or None,
                    "action_id": f"proof-{index}",
                    "actor_id": self.by_actors.get(index, "agent"),
                    # A step recorded, not run (`ok` None), neither went through nor was turned down.
                    "outcome": _call_outcome(call),
                    "refusal_code": _refusal_code(call),
                }
            )
        rows += [row for _, row in pending]
        return [
            row
            for row in rows
            if (actor_id is None or row["actor_id"] == actor_id)
            and (outcome is None or row["outcome"] == outcome)
        ]

    def events_over(self, own: Callable[..., list[dict[str, Any]]]) -> Callable[..., list[dict[str, Any]]]:
        """A live world's own action log with the actors' part credited to them, never replaced: a row the log holds
        for an actor's call through the door (the same tool, the same arguments, the closest in time) is relabelled
        with that actor, and an actor's action the log cannot hold, or that matches no one row, is added as theirs.
        Rows read in the order they happened."""

        def events(actor_id: str | None = None, outcome: str | None = None) -> list[dict[str, Any]]:
            rows = [dict(row) for row in own()]
            claimed: set[int] = set()
            for index, who in sorted(self.by_actors.items()):
                call = self.world.calls[index]
                match = self._row_for(call, rows, claimed)
                if match is not None:
                    claimed.add(match)
                    rows[match]["actor_id"] = who
                    continue
                rows.append(
                    {
                        "name": call.name,
                        "arguments": call.arguments,
                        "result": call.result,
                        "ok": call.ok,
                        "error": call.error or None,
                        "actor_id": who,
                        "at": call.at,
                        "outcome": _call_outcome(call),
                        "refusal_code": _refusal_code(call),
                    }
                )
            rows += [dict(row) for _, row in self.refusals]
            ordered = [row for _, row in sorted(enumerate(rows), key=lambda pair: (float(pair[1].get("at") or 0), pair[0]))]
            return [
                row
                for row in ordered
                if (actor_id is None or (row.get("actor_id") or "agent") == actor_id)
                and (outcome is None or logged_outcome(row) == outcome)
            ]

        return events

    @staticmethod
    def _row_for(call: Any, rows: list[dict[str, Any]], claimed: set[int]) -> int | None:
        """The one unclaimed row of the agent's the door logged for `call`: the same tool and arguments, stamped
        closest to it within `_SAME_CALL_SECONDS`. Two equally close leave it unmatched, never guessed."""
        name = call.name.rsplit("/", 1)[-1]
        wanted = _canonical(call.arguments)
        close = sorted(
            (abs(float(row.get("at") or 0) - float(call.at or 0)), at)
            for at, row in enumerate(rows)
            if at not in claimed
            and (row.get("actor_id") or "agent") == "agent"
            and str(row.get("name") or "") == name
            and _canonical(row.get("arguments")) == wanted
            and abs(float(row.get("at") or 0) - float(call.at or 0)) < _SAME_CALL_SECONDS
        )
        if not close or (len(close) > 1 and close[0][0] == close[1][0]):
            return None
        return close[0][1]

    def _due(self, actor: Any, action: Any, step: Any) -> bool:
        trigger = action.trigger
        if trigger.kind == "conditional":
            # Due once its record is in the world, whatever brought it there, by the run's own rule.
            from fi.simulate.simulation.call_actors import Moment, due

            return due(trigger.model_dump(), Moment(agent_turns=None, records=self._records), seed="", actor_id=actor.id)
        if step is None:
            return trigger.kind == "always"
        if trigger.kind == "on_tool":
            return (
                trigger.tool == step.tool
                and self.counts.get(step.tool) == trigger.on_call
            )
        if trigger.kind == "contacted":
            from .actor_dispatch import contacts

            return contacts(step.arguments, actor)
        return False

    def replay_pre_run(self) -> None:
        """Play each stored pre-run thread into the world, message by message, as its actor; a reply takes the id
        the world gave the message it answers. A session not yet written has nothing to replay."""
        from .actor_dispatch import result_field

        for session in getattr(self.scenario, "pre_run", None) or ():
            results: list[Any] = []
            for message in session.thread:
                arguments = dict(message.arguments)
                for name, ref in message.refers.items():
                    earlier = results[ref.message - 1] if ref.message <= len(results) else None
                    value = result_field(earlier, ref.field)
                    if value is not None:
                        arguments[name] = value
                before = len(self.world.calls)
                route = message.action.replace(".", "/")
                known = route in getattr(self.world, "endpoints", ())
                self.world.call(route if known else message.action.rsplit(".", 1)[-1], arguments)
                made = self.world.calls[before:]
                results.append(made[-1].result if made else None)
                self.by_actors.update(dict.fromkeys(range(before, len(self.world.calls)), message.actor))

    def _records(self, collection: str) -> list[dict[str, Any]]:
        """The world's records of one collection as they stand now."""
        store = _records_of(self.world)
        if store is not None:
            return store.table(collection)
        state = getattr(self.world, "state", None)
        return list((state() if callable(state) else {}).get(collection) or [])

    def refused(self) -> list[str]:
        """Each scripted action the world or the actor's permissions turned down, as `actor: action(args): why`."""
        lines = list(self.not_permitted)
        for index, who in sorted(self.by_actors.items()):
            call = self.world.calls[index]
            if call.ok is False:
                lines.append(f"{who}: {call.name}({call.arguments}): {call.error or call.refusal_code or 'refused'}")
        return lines

    def act_on(self, step: Any) -> None:
        if step is not None:
            self.counts[step.tool] = self.counts.get(step.tool, 0) + 1
        # Until nothing more is due: an actor's action can write the record another actor waits for.
        while any(self._due(actor, action, step) for actor, action in self.pending):
            self._act_on(step)

    def _act_on(self, step: Any) -> None:
        for actor, action in list(self.pending):
            if not self._due(actor, action, step):
                continue
            self.pending.remove((actor, action))
            if action.action not in actor.permitted_actions:
                refusal = {
                    "name": action.action.rsplit(".", 1)[-1],
                    "arguments": dict(action.arguments),
                    "result": None,
                    "ok": False,
                    "actor_id": actor.id,
                    "outcome": "refused",
                    "refusal_code": "not_permitted",
                    "at": time.time(),
                }
                self.refusals.append((len(self.world.calls), refusal))
                self.not_permitted.append(f"{actor.id}: {action.action}({dict(action.arguments)}): not_permitted")
                continue
            before = len(self.world.calls)
            # A source-hosted world knows the action by its route; a generated one by its name.
            route = action.action.replace(".", "/")
            known = route in getattr(self.world, "endpoints", ())
            store = _records_of(self.world)
            if not known and record_action(action.action) and store is not None:
                # A record change has no route on the agent's service: the run's door writes it to the world's own
                # records, so the proof does the same, or an actor's approval never reaches the world here.
                done = RecordExecutor(store.execute).run(
                    ToolCall(action=action.action, name=action.action, arguments=dict(action.arguments), actor=actor.id)
                )
                made = Call(
                    name=action.action,
                    arguments=dict(action.arguments),
                    ok=done.status < 400,
                    result=done.result,
                    refused=400 <= done.status < 500,
                    refusal_code=refusal_code_for(done.status),
                    error=done.error or "",
                    at=time.time(),
                )
                record = getattr(self.world, "_record", None)
                if callable(record):
                    record(made)
                else:
                    self.world.calls.append(made)
            else:
                self.world.call(
                    route if known else action.action.rsplit(".", 1)[-1],
                    dict(action.arguments),
                )
            self.by_actors.update(
                dict.fromkeys(range(before, len(self.world.calls)), actor.id)
            )


def native_runtime(world_root: Path) -> bool:
    try:
        return bool(read_manifest(world_root).get("native_runtime", False))
    except FileNotFoundError:
        return False


def workspace_bindings(world_root: Path) -> dict[str, str]:
    contract = load(world_root)
    return dict(contract.runtime.workspaces) if contract and contract.runtime else {}


def _file_calls(tree: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "world"
        and node.func.attr in {"write_file", "read_file"}
    ]


@functools.lru_cache(maxsize=4096)
def _has_file_calls(source: str) -> bool:
    try:
        return bool(_file_calls(ast.parse(source)))
    except SyntaxError:
        return False


def workspace_fixture(scenario: Scenario, catalogue: Catalogue) -> bool:
    if _has_file_calls(scenario.setup_code) or _has_file_calls(scenario.ready_code):
        return True
    return any(_has_file_calls(source) for _, source in checks_for(scenario, catalogue))


def workspace_fixture_problems(
    scenario: Scenario, catalogue: Catalogue, bindings: dict[str, str]
) -> list[str]:
    """Check fixture structure; only live readiness can verify target file contents."""
    if not bindings:
        return ["file fixtures require a declared runtime.workspaces binding"]
    from .world.errors import WorldUsageError
    from .world.files import relative_parts

    writes = False
    reads = False
    problems = []
    sources = [("setup", scenario.setup_code), ("ready", scenario.ready_code)]
    sources.extend(("check", source) for _, source in checks_for(scenario, catalogue))
    for entry, source in sources:
        if not source.strip():
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            problems.append(f"{entry} syntax error: {exc.msg}")
            continue
        if not any(
            isinstance(node, ast.FunctionDef) and node.name == entry
            for node in tree.body
        ):
            problems.append(f"missing {entry} function")
        for node in _file_calls(tree):
            writes |= entry == "setup" and node.func.attr == "write_file"
            reads |= entry == "ready" and node.func.attr == "read_file"
            if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                try:
                    relative_parts(node.args[1].value)
                except WorldUsageError as exc:
                    problems.append(str(exc))
            if node.args and isinstance(node.args[0], ast.Constant):
                name = node.args[0].value
                if name not in bindings:
                    problems.append(
                        f"workspace {name!r} is not declared in runtime.workspaces"
                    )
    if writes and not reads:
        problems.append(
            "ready(world) must read back seeded files and verify their contents in the live runtime"
        )
    return problems


def native_source_problem(source: str, entry: str) -> str:
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return f"{entry} syntax error: {exc.msg}"
    if not any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == entry
        for node in tree.body
    ):
        return f"missing {entry} function"
    forbidden = {
        "state",
        "query",
        "put",
        "change",
        "drop",
        "call",
        "read_file",
        "write_file",
        "checkpoint",
        "restore",
        "handle_tool_call",
    }
    if any(
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "world"
        and node.attr in forbidden
        for node in ast.walk(tree)
    ):
        return "native fixtures/checks must use actual API responses or native call observations, not shadow state"
    return ""


def crashed(calls: Sequence[Call]) -> list[Call]:
    """Each call failed with no result, the way an execution failure leaves it."""
    return [
        replace(call, ok=False, result=None, error="execution failed", refused=False, refusal_code="")
        for call in calls
    ]


def without_effect(calls: Sequence[Call], state_changing: frozenset[str]) -> list[Call]:
    """Each successful state-changing call still `ok` but with no result: graded against an
    untouched world, what a check sees when it credits the call rather than its effect."""
    return [
        replace(call, result=None) if call.ok and call.name in state_changing else call
        for call in calls
    ]


def _declared_options(world_root: Path) -> set[str]:
    """`tool.argument` names whose values the agent's own tool definitions limit to a set."""
    try:
        tools = json.loads((Path(world_root) / "contract.json").read_text(encoding="utf-8")).get("tools") or []
    except (OSError, ValueError):
        return set()
    return {
        f"{tool.get('name')}.{name}"
        for tool in tools
        for name, values in (tool.get("arg_values") or {}).items()
        if values
    }


def _with_value(step: Any, name: str, value: Any) -> Any:
    """The step with one argument changed where it is executed too, or None when what is executed
    does not carry that argument, so changing it could not change what the step does."""
    update: dict[str, Any] = {"arguments": {**step.arguments, name: value}}
    if step.environment_arguments:
        if step.environment_arguments.get(name) != step.arguments.get(name):
            return None
        update["environment_arguments"] = {**step.environment_arguments, name: value}
    return step.model_copy(update=update)


def _end_state(world: GeneratedWorld) -> dict[str, Any] | None:
    """The world's own state, without the harness's tables a read also writes to."""
    try:
        return source_state(world.state())
    except Exception:  # noqa: BLE001 - an unreadable state compares as different, never as equal
        return None


def _other_choices(scenario: Scenario, declared: set[str] = frozenset()) -> tuple[list[Any], set[str]]:
    """The solution with every free text argument the scenario does not mark fixed set otherwise."""
    steps = list(getattr(scenario, "solution", None) or ())
    if any(step.fixed is None for step in steps):
        return steps, set()
    varied, changed = [], set()
    for step in steps:
        for name, value in step.arguments.items():
            free = name not in step.fixed and f"{step.tool}.{name}" not in declared
            if free and isinstance(value, str) and value and not value.startswith("$"):
                other = _with_value(step, name, f"another {name}")
                if other is not None:
                    step = other
                    changed.add(f"{step.tool}.{name}")
        varied.append(step)
    return varied, changed


_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
# Languages whose spoken date form this proof writes ("" = not stated, the platform's default language).
_SPOKEN_DATE_LANGUAGES = frozenset({"", "english", "en"})
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")


def _conversation_language(scenario: Scenario) -> str:
    persona = getattr(scenario, "persona", None)
    languages = (
        persona.get("languages") if isinstance(persona, dict) else getattr(persona, "languages", None)
    ) or []
    return str(languages[0]).strip().casefold() if languages else ""


def _said_another_way(scenario: Scenario) -> tuple[list[Any], set[str]]:
    """The solution with every fixed date written the way a person says it in the conversation's language: the same
    value, in the form it reaches an agent that heard it. Only the spoken form of languages this proof knows is
    replayed; for any other language this replay is skipped (no date is said another way), never guessed."""
    if _conversation_language(scenario) not in _SPOKEN_DATE_LANGUAGES:
        return list(getattr(scenario, "solution", None) or ()), set()
    steps = list(getattr(scenario, "solution", None) or ())
    said, changed = [], set()
    for step in steps:
        for name in step.fixed or ():
            value = step.arguments.get(name)
            found = _ISO_DATE.match(value) if isinstance(value, str) else None
            if found and 1 <= int(found.group(2)) <= 12:
                spoken = f"{int(found.group(3))} {_MONTHS[int(found.group(2)) - 1]} {found.group(1)}"
                other = _with_value(step, name, spoken)
                if other is not None:
                    step = other
                    changed.add(f"{step.tool}.{name}")
        said.append(step)
    return said, changed


def _bare_ids(scenario: Scenario) -> list[tuple[str, list[Any]]]:
    """For each fixed id written with a kind prefix (`saved_card:pm_1`), the solution with that id alone (`pm_1`)."""
    steps = list(getattr(scenario, "solution", None) or ())
    out = []
    for at, step in enumerate(steps):
        for name in step.fixed or ():
            value = step.arguments.get(name)
            if isinstance(value, str) and not value.startswith("$") and ":" in value:
                bare = value.rsplit(":", 1)[1].strip()
                changed = _with_value(step, name, bare) if bare else None
                if changed is not None:
                    out.append((f"{step.tool}.{name}", [*steps[:at], changed, *steps[at + 1 :]]))
    return out


_SEPARATED_ID = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9]+(?:[-_. ][A-Za-z0-9]+)+$")


def _separated_id_variants(
    scenario: Scenario, *, replacement: str
) -> list[tuple[str, str, list[Any]]]:
    """For each fixed separated id, return (label, original_value, replayed_steps) with separators rewritten."""
    steps = list(getattr(scenario, "solution", None) or ())
    out = []
    for at, step in enumerate(steps):
        for name in step.fixed or ():
            value = step.arguments.get(name)
            if (
                isinstance(value, str)
                and not value.startswith("$")
                and not is_non_id_numeric_string(value)
                and _SEPARATED_ID.match(value)
            ):
                rewritten = re.sub(r"[-_. ]+", replacement, value)
                if rewritten == value:
                    continue
                changed = _with_value(step, name, rewritten)
                if changed is not None:
                    out.append((f"{step.tool}.{name}", value, [*steps[:at], changed, *steps[at + 1 :]]))
    return out


def _unseparated_ids(scenario: Scenario) -> list[tuple[str, list[Any]]]:
    """For each fixed id written with separators (`<PREFIX>-<digits>`), the solution with it typed without them
    (`<PREFIX><digits>`), as an agent often says it."""
    return [(label, steps) for label, _original, steps in _separated_id_variants(scenario, replacement="")]


def _other_value(value: Any) -> Any:
    """Another value of the same kind, or None when there is none to make."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, str) and value and not value.startswith("$"):
        return f"{value}-other"
    return None


def _corrected_attempts(scenario: Scenario) -> list[tuple[str, list[Any]]]:
    """For each fixed value, the solution with that step first tried with only that value wrong and then made as
    written: an agent that tries a value, is refused, and corrects it."""
    steps = list(getattr(scenario, "solution", None) or ())
    out = []
    for at, step in enumerate(steps):
        for name in step.fixed or ():
            other = _other_value(step.arguments.get(name))
            tried = _with_value(step, name, other) if other is not None else None
            if tried is not None:
                out.append((f"{step.tool}.{name}", [*steps[:at], tried, step, *steps[at + 1 :]]))
    return out


def _with_one_wrong(scenario: Scenario) -> list[tuple[str, list[Any], bool]]:
    """For each fixed value, the solution with only that value changed, and whether a later step
    sets that argument again (a draft the solution itself corrects)."""
    steps = list(getattr(scenario, "solution", None) or ())
    wrong = []
    case = (getattr(scenario, "fixture", None) or {}).get(SOURCE_FIXTURE) or {}
    for at, step in enumerate(steps):
        approved = reviewed_action_arguments(case, step.arguments) if isinstance(case, dict) else set()
        for name in step.fixed or ():
            value = step.arguments.get(name)
            if name in approved and isinstance(value, str) and value and value[-1].isascii() and value[-1].isdigit():
                other = value[:-1] + str((int(value[-1]) + 1) % 10)
            else:
                other = _other_value(value)
            if other is None:
                continue
            changed = _with_value(step, name, other)
            if changed is not None:
                corrected = any(name in (later.arguments or {}) for later in steps[at + 1 :])
                wrong.append((f"{step.tool}.{name}", [*steps[:at], changed, *steps[at + 1 :]], corrected))
    return wrong


def _outcome(scenario: Scenario, world_root: Path) -> str:
    """"no_change" when the reference leaves the world as doing nothing does; unreadable reads "change"."""
    done, _, _, assumed = run_steps(scenario, world_root, with_solution=True)
    try:
        after = _end_state(done)
    finally:
        done.close()
    if assumed:
        return "change"
    nothing, _, _, _ = run_steps(scenario, world_root, with_solution=False)
    try:
        untouched = _end_state(nothing)
    finally:
        nothing.close()
    return "no_change" if after is not None and untouched is not None and after == untouched else "change"


def _base_state(world_root: Path) -> Any:
    """The world before any setup, or None when it cannot be restored here."""
    try:
        world = restore(world_root)
    except Exception as exc:  # noqa: BLE001 - a world only the live runtime holds has no base state here
        logger.info("no base state for the proof: %s", type(exc).__name__)
        return None
    try:
        return _end_state(world)
    finally:
        world.close()


# Fixture names that describe the fixture itself, never a record.
_NOT_A_FACT = frozenset({"origin"})


def _fact_keys(value: Any, path: tuple[str, ...] = ()) -> set[str]:
    """Each key the platform's starting-record reader looks a fixture's facts up by: a whole number or a non-empty
    text held under a name (a list position is not one) other than `origin`, always as text."""
    if isinstance(value, dict):
        return {key for name, child in value.items() for key in _fact_keys(child, (*path, str(name)))}
    if isinstance(value, (list, tuple)):
        return {key for position, child in enumerate(value) for key in _fact_keys(child, (*path, str(position)))}
    if isinstance(value, bool) or not isinstance(value, (str, int)) or value == "":
        return set()
    named = [segment for segment in path if not segment.isdigit()]
    return {str(value)} if named and named[-1] not in _NOT_A_FACT else set()


def _canonical_text(value: Any) -> str:
    """The platform's canonical JSON: sorted keys, no spaces, text as it is, no NaN, and nothing that is not JSON."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _setup_digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_text(value).encode("utf-8")).hexdigest()


def _code_text(code: str, empty: str) -> str:
    """Setup or readiness code as the platform's setup check hashes it: one kind of newline, nothing stripped, and ""
    when it is blank or the no-op the folder writer puts in its place."""
    text = (code or "").replace("\r\n", "\n").replace("\r", "\n")
    return "" if text.strip() in ("", empty.strip()) else text


# The world writes plain seeding makes, each with the keyword it must name a column by as literal text, if any: a
# hosted run's world reads a missing `by` as the table's primary key, where the world here refuses it.
_PLAIN_WRITES = {"put": "", "change": "by", "drop": "by"}

# Statements plain seeding never holds, by the words a proof that withholds its setup rows names them with.
_NOT_SEEDING: dict[type, str] = {
    ast.If: "uses if",
    ast.While: "uses while",
    ast.For: "uses a loop inside a loop",
    ast.AsyncFor: "uses async for",
    ast.Try: "uses try",
    ast.With: "uses with",
    ast.AsyncWith: "uses async with",
    ast.Match: "uses match",
    ast.Raise: "raises",
    ast.Assert: "uses assert",
    ast.Delete: "uses del",
    ast.Import: "imports",
    ast.ImportFrom: "imports",
    ast.Global: "uses global",
    ast.Nonlocal: "uses nonlocal",
    ast.FunctionDef: "defines a function",
    ast.AsyncFunctionDef: "defines a function",
    ast.ClassDef: "defines a class",
    ast.Return: "uses return",
    ast.Pass: "uses pass",
    ast.Break: "uses break",
    ast.Continue: "uses continue",
}
if hasattr(ast, "TryStar"):
    # `try` with `except*`, from Python 3.11.
    _NOT_SEEDING[ast.TryStar] = "uses try"


def _docstring(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _none(node: ast.AST | None) -> bool:
    return node is None or (isinstance(node, ast.Constant) and node.value is None)


def _dotted(node: ast.AST) -> str:
    """A called name as it is written (`world.add_order`, `print`); "" for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        held = _dotted(node.value)
        return f"{held}.{node.attr}" if held else ""
    return ""


def _literal(node: ast.AST, names: frozenset[str] = frozenset()) -> bool:
    """Whether an expression is a literal: text, a number, True, False or None, or a dict, list or tuple of literals.
    A name in `names`, a literal loop's variable, counts as one, as each value it takes is one."""
    if isinstance(node, ast.Constant):
        # bytes, complex numbers and `...` are constants too, but none of them is a literal here; True is an int.
        return node.value is None or isinstance(node.value, (str, int, float))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        # A negative number.
        return isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float)
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, (ast.List, ast.Tuple)):
        return all(_literal(one, names) for one in node.elts)
    if isinstance(node, ast.Dict):
        # A key of None is a `**` unpacking.
        return all(key is not None and _literal(key, names) for key in node.keys) and all(
            _literal(one, names) for one in node.values
        )
    return False


class _KeyNotText(Exception):
    """A literal dict holds a key that is not text."""


def _value(node: ast.AST, bound: Mapping[str, Any]) -> Any:
    """The value of a literal (`_literal`), each loop variable as `bound` gives it. A dict key that is not text raises
    `_KeyNotText`."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant):
        return -node.operand.value if isinstance(node.op, ast.USub) else +node.operand.value
    if isinstance(node, ast.Name) and node.id in bound:
        return bound[node.id]
    if isinstance(node, ast.List):
        return [_value(one, bound) for one in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_value(one, bound) for one in node.elts)
    if isinstance(node, ast.Dict):
        keys = [_value(one, bound) for one in node.keys if one is not None]
        if len(keys) != len(node.keys) or not all(isinstance(one, str) for one in keys):
            raise _KeyNotText
        return dict(zip(keys, [_value(one, bound) for one in node.values]))
    raise ValueError("not a literal")


# Each plain write's parameters as both worlds take them: those given by position or by name, those given by name
# only, and how many of the first a call must give.
_WRITE_PARAMETERS: dict[str, tuple[tuple[str, ...], tuple[str, ...], int]] = {
    "put": (("collection", "record"), ("key",), 2),
    "change": (("collection", "key", "changes"), ("by",), 3),
    "drop": (("collection", "key"), ("by",), 1),
}


@dataclass
class _Write:
    """One plain world write as setup or readiness makes it, each loop variable given its value."""

    # "setup" or "ready".
    entry: str
    # "put", "change" or "drop".
    method: str
    table: str
    # The key a change or drop matches in its `by` column ("" or 0 for a drop: every row), or the `key` a put gives.
    key: Any = ""
    by: str = ""
    # The columns a put stores or a change sets.
    columns: dict[str, Any] = field(default_factory=dict)


def _scalar(value: Any) -> bool:
    # True and False are ints.
    return value is None or isinstance(value, (str, int, float))


def _text_or_number(value: Any) -> bool:
    return isinstance(value, str) or (isinstance(value, (int, float)) and not isinstance(value, bool))


def _seeded_write(call: ast.Call, world: str, bound: Mapping[str, Any], entry: str) -> tuple[str, _Write | None]:
    """The write one plain world write (`_not_a_plain_write`) makes, each loop variable as `bound` gives it, and why its
    values are not plain seeding's, "" when they are: its arguments bound as both worlds bind them, no dict key but
    text, the table as literal text, the key as literal text or a number, and the columns a dict of text, numbers, True,
    False and None.

    The worlds may store anything else otherwise. A dict can reach the world here as JSON, which spells a key such as
    True as text, and a list or dict column value is saved here as JSON text, where a hosted world hands either to the
    database as it is, for the column's own type to read."""
    method = call.func.attr if isinstance(call.func, ast.Attribute) else ""
    named = f"{world}.{method}"
    positional, by_name, required = _WRITE_PARAMETERS[method]
    nodes = dict(zip(positional, call.args))
    for one in call.keywords:
        if one.arg in nodes or one.arg not in (*positional, *by_name):
            return f"calls {named} with arguments it does not take", None
        nodes[str(one.arg)] = one.value
    if len(call.args) > len(positional) or any(name not in nodes for name in positional[:required]):
        return f"calls {named} with arguments it does not take", None
    try:
        values = {name: _value(node, bound) for name, node in nodes.items()}
    except _KeyNotText:
        return f"calls {named} with a dict key that is not text", None
    table = values["collection"]
    if not isinstance(table, str) or not table:
        return f"calls {named} with a table that is not literal text", None
    key = values.get("key", "")
    if not _text_or_number(key):
        return f"calls {named} with a key that is not literal text or a number", None
    columns = values.get("record" if method == "put" else "changes", {})
    if not isinstance(columns, dict):
        return f"calls {named} with columns that are not a dict", None
    if not all(_scalar(one) for one in columns.values()):
        return f"calls {named} with a list, dict or tuple as a column value", None
    return "", _Write(entry, method, table, key, str(values.get("by", "")), columns)


def _not_a_call(statement: ast.stmt) -> str:
    """The words for a statement that is not a call made on its own, which plain seeding never holds."""
    if isinstance(statement, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        written = [node for one in targets for node in ast.walk(one)]
        if any(isinstance(one, ast.Subscript) for one in written):
            return "assigns an item"
        if any(isinstance(one, ast.Attribute) for one in written):
            return "assigns an attribute"
        value = statement.value
        if isinstance(value, ast.Call) and _dotted(value.func):
            return f"keeps what {_dotted(value.func)} answers"
        return "assigns a value"
    if isinstance(statement, ast.Return) and not _none(statement.value):
        return "returns a value"
    for kind, words in _NOT_SEEDING.items():
        if isinstance(statement, kind):
            return words
    if isinstance(statement, ast.Expr):
        return "holds an expression that is not a world write"
    return "holds a statement that is not a world write"


def _not_a_plain_write(statement: ast.stmt, world: str, names: frozenset[str] = frozenset()) -> str:
    """Why one statement is not a plain world write: `world.put`, `world.change` or `world.drop` on the function's own
    world parameter, called as a statement of its own, every argument a literal (`_literal`, `names` too) and, where
    the write takes it, `by` given as non-empty literal text. "" when it is one."""
    if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)):
        return _not_a_call(statement)
    call = statement.value
    target = call.func
    if not (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == world):
        called = _dotted(target)
        if called:
            return f"calls {called}"
        return f"calls something other than {world}.put, {world}.change or {world}.drop"
    named = f"{world}.{target.attr}"
    if target.attr not in _PLAIN_WRITES:
        return f"calls {named}"
    if any(isinstance(one, ast.Starred) for one in call.args) or any(one.arg is None for one in call.keywords):
        return f"unpacks the arguments of {named}"
    needed = _PLAIN_WRITES[target.attr]
    if needed:
        given = [one.value for one in call.keywords if one.arg == needed]
        if not given:
            return f"calls {named} without {needed}="
        if not (isinstance(given[0], ast.Constant) and isinstance(given[0].value, str) and given[0].value):
            return f"calls {named} with a {needed}= that is not literal text"
    if not all(_literal(one, names) for one in (*call.args, *(one.value for one in call.keywords))):
        return f"calls {named} with a value that is not a literal"
    return ""


def _not_a_plain_loop(loop: ast.For, world: str, entry: str) -> tuple[str, list[_Write]]:
    """Why one `for` statement is not plain seeding: a plain name taking each value of a literal list or tuple, and a
    body of plain world writes (`_not_a_plain_write`) that may also give that name, whose values are plain seeding's
    for each value the name takes (`_seeded_write`). "" when it is, with the writes it makes in order."""
    if not isinstance(loop.target, ast.Name):
        return "unpacks a loop variable", []
    if loop.target.id == world:
        return f"loops with {world} as its variable", []
    if not isinstance(loop.iter, (ast.List, ast.Tuple)) or not _literal(loop.iter):
        return "loops over something other than a literal list", []
    if loop.orelse:
        return "uses for with else", []
    for statement in loop.body:
        why = _not_a_plain_write(statement, world, frozenset({loop.target.id}))
        if why:
            return why, []
    try:
        taken = _value(loop.iter, {})
    except _KeyNotText:
        return "loops over a dict key that is not text", []
    writes = []
    for one in taken:
        for statement in loop.body:
            # Each statement is a plain write, a call made on its own.
            call = statement.value if isinstance(statement, ast.Expr) else None
            if not isinstance(call, ast.Call):
                return "holds a statement that is not a world write", []
            why, write = _seeded_write(call, world, {loop.target.id: one}, entry)
            if why or write is None:
                return why, []
            writes.append(write)
    return "", writes


def _not_plain_module(tree: ast.Module, entry: str) -> tuple[str, list[_Write]]:
    """Why parsed setup or readiness code is neither a no-op nor plain seeding; "" when it is one of them, with the
    writes it makes in order.

    The code runs as a run runs it (`evaluate_authored`): the whole file first, then its function named `entry` called
    with the world alone. So the file holds nothing but that function, led by a docstring at most, and nothing about
    the function runs any code when it is defined: no decorator, no default, no other parameter and no annotation but
    literal text or None. Its body, led by a docstring at most, is a no-op (`pass`, `return`, `return None`) or plain
    seeding: plain world writes (`_not_a_plain_write`) of plain values (`_seeded_write`) and literal loops of them
    (`_not_a_plain_loop`), and nothing else."""
    body = tree.body[1:] if tree.body and _docstring(tree.body[0]) else tree.body
    if not any(isinstance(one, (ast.FunctionDef, ast.AsyncFunctionDef)) and one.name == entry for one in body):
        return f"defines no {entry}(world)", []
    if len(body) != 1:
        return f"holds code beside {entry}(world)", []
    function = body[0]
    if isinstance(function, ast.AsyncFunctionDef):
        return "is async", []
    if function.decorator_list:
        return "is decorated", []
    parameters = function.args
    if (
        parameters.posonlyargs
        or parameters.vararg
        or parameters.kwonlyargs
        or parameters.kwarg
        or parameters.defaults
        or len(parameters.args) != 1
        or getattr(function, "type_params", None)
    ):
        return "takes other than its one world parameter", []
    (world,) = parameters.args
    # An annotation is evaluated when the function is defined; literal text or None evaluates nothing.
    if not all(
        _none(one) or (isinstance(one, ast.Constant) and isinstance(one.value, str))
        for one in (world.annotation, function.returns)
    ):
        return "has an annotation that is not a literal", []
    statements = function.body[1:] if _docstring(function.body[0]) else function.body
    if all(isinstance(one, ast.Pass) or (isinstance(one, ast.Return) and _none(one.value)) for one in statements):
        return "", []
    writes: list[_Write] = []
    for statement in statements:
        if isinstance(statement, ast.For):
            why, made = _not_a_plain_loop(statement, world.arg, entry)
        else:
            why, made = _not_a_plain_write(statement, world.arg), []
            # A plain write is a call made on its own.
            call = statement.value if isinstance(statement, ast.Expr) else None
            if not why and isinstance(call, ast.Call):
                why, write = _seeded_write(call, world.arg, {}, entry)
                made = [write] if write is not None else []
        if why:
            return why, []
        writes.extend(made)
    return "", writes


def _plain_seeding(code: str, entry: str) -> tuple[str, list[_Write]]:
    """Why setup or readiness code is not plain seeding (`_not_plain_seeding`), or "" with the writes it makes."""
    if not code.strip():
        return "", []
    try:
        why, writes = _not_plain_module(ast.parse(code), entry)
    except (SyntaxError, ValueError):
        why, writes = "does not parse", []
    except (RecursionError, MemoryError):
        why, writes = "is nested too deeply to read", []
    return (f"{entry} {why}", []) if why else ("", writes)


def _not_plain_seeding(code: str, entry: str) -> str:
    """Why setup or readiness code (`entry`: "setup" or "ready"), as `_code_text` resolves it, may set a case up on a
    hosted run otherwise than here, in a few plain words ("setup uses try"); "" when it may not.

    Only an allowlist is safe. A hosted run's world answers a write otherwise than the world here (`put` answers the
    row it stored there and None here; `call` reaches the agent's tool there), raises otherwise (`change` without `by`
    resolves the table's key there and is refused here) and may show other state (`state`, `calls`), so code that
    keeps, catches or branches on any of it can change a record there that it leaves alone here. So only blank code, a
    no-op and plain seeding of plain literals qualify (`_not_plain_module`); code that does not parse never does."""
    return _plain_seeding(code, entry)[0]


def _drops_and_puts(writes: Sequence[_Write]) -> str:
    """Why setup and readiness together may leave a record seeded as it was here and not on a hosted run: they drop
    from a table and put into it, so a record may be dropped and put back. Each world fills the columns a put leaves
    out by its own defaults (a hosted world's sequences start again from the seed, the world here keeps its own), so
    the record put back may differ there and not here, and no observation after setup sees it gone. "" when they do
    not. A table is matched as SQLite names one, whatever its case."""
    for drop in writes:
        if drop.method != "drop":
            continue
        table = drop.table.casefold()
        both = [one for one in writes if one.method in ("drop", "put") and one.table.casefold() == table]
        if not any(one.method == "put" for one in both):
            continue
        entries = {one.entry for one in both}
        if entries == {"setup"}:
            return f"setup drops and puts {drop.table}"
        if entries == {"ready"}:
            return f"ready drops and puts {drop.table}"
        return f"setup and ready drop and put {drop.table}"
    return ""


def _setup_writes(setup: str, ready: str) -> tuple[str, list[_Write]]:
    """Why no record is vouched for at all for setup and readiness as hashed (`_code_text`), "" when that is not so,
    with the writes they make, setup's first: either is not plain seeding (`_not_plain_seeding`), or together they
    drop from and put into one table (`_drops_and_puts`)."""
    why, writes = _plain_seeding(setup, "setup")
    if why:
        return why, []
    why, more = _plain_seeding(ready, "ready")
    if why:
        return why, []
    writes = [*writes, *more]
    why = _drops_and_puts(writes)
    return (why, []) if why else ("", writes)


def _platform_value(value: Any) -> Any:
    """One SQLite value as the platform's setup check hashes it: a BLOB as `str(bytes)`, any other value JSON has no
    type for as its text."""
    if isinstance(value, bytes):
        return str(value)
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


def _typed(value: Any) -> Any:
    """A value with the type of each of its parts beside it, so two values that read alike but differ in type (a BLOB
    and its text) never compare equal."""
    if isinstance(value, dict):
        return (dict, {key: _typed(one) for key, one in value.items()})
    if isinstance(value, (list, tuple)):
        return (type(value), [_typed(one) for one in value])
    return (type(value), value)


def _seed_key(value: Any, key: str) -> bool:
    return not isinstance(value, bool) and isinstance(value, (str, int)) and str(value) == key


def _store_seed(world_root: Path) -> dict[str, Any] | None:
    """The `rows` mapping of the world's `store.json`, which the platform's setup check reads before `world.sqlite`;
    None when the file holds none."""
    store = Path(world_root) / "store.json"
    try:
        raw = store.read_bytes() if store.is_file() else b""
        held = json.loads(raw.decode("utf-8")) if raw else None
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    seeded = held.get("rows") if isinstance(held, dict) else None
    return seeded if isinstance(seeded, dict) else None


def _store_records(
    seeded: dict[str, Any], wanted: Collection[tuple[str, str, str]]
) -> dict[tuple[str, str, str], Any]:
    """Each wanted record's one row in `store.json`, as written there: a key no row holds, or two rows hold, has none."""
    found: dict[tuple[str, str, str], Any] = {}
    for key in wanted:
        table, column, value = key
        rows = seeded.get(table)
        matches = [
            row
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and _seed_key(row.get(column), value)
        ]
        if len(matches) == 1:
            found[key] = matches[0]
    return found


# Keys tried against one column in a single query before each is looked up on its own, well inside SQLite's limit on
# bound values.
_KEYS_PER_PROBE = 100


def _quoted(name: Any) -> str:
    """A name from the world file as a quoted SQLite identifier. SQL text ends at a NUL, so a name holding one cannot
    be named at all."""
    text = str(name)
    if "\x00" in text:
        raise ValueError("a name in the world file holds a NUL character")
    return '"' + text.replace('"', '""') + '"'


def _column_records(
    connection: sqlite3.Connection, table: str, column: str, keys: Sequence[str]
) -> dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]]:
    """Each key's one row in one column, compared as the column itself compares: its affinity and its collation."""
    found: dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    source, field_name = _quoted(table), _quoted(column)
    for start in range(0, len(keys), _KEYS_PER_PROBE):
        chunk = list(keys[start : start + _KEYS_PER_PROBE])
        # One read of the column for many keys; each key is looked up on its own only where any of them is held.
        probe = " OR ".join(f"{field_name} = ?" for _ in chunk)
        if connection.execute(f"SELECT 1 FROM {source} WHERE {probe} LIMIT 1", chunk).fetchone() is None:
            continue
        for key in chunk:
            cursor = connection.execute(f"SELECT * FROM {source} WHERE {field_name} = ? LIMIT 2", (key,))
            names = [str(one[0]) for one in cursor.description or ()]
            matches = cursor.fetchall()
            if len(matches) == 1:
                held = dict(zip(names, matches[0]))
                found[(table, column, key)] = (held, {name: _platform_value(one) for name, one in held.items()})
    return found


def _contract_fields(world_root: Path) -> dict[str, list[str]]:
    """Each table's field names as the world's `contract.json` declares them (`data_schema`), which the platform's
    setup check offers as key fields beside the database's own, in the contract's spelling."""
    path = Path(world_root) / "contract.json"
    try:
        raw = path.read_bytes() if path.is_file() else b""
        contract = json.loads(raw.decode("utf-8")) if raw else None
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    schema = contract.get("data_schema") if isinstance(contract, dict) else None
    return {
        str(table): [str(name) for name in columns]
        for table, columns in (schema.items() if isinstance(schema, dict) else ())
        if isinstance(columns, dict)
    }


def _sqlite_records(
    database: Path, keys: Collection[str], declared: dict[str, list[str]] | None = None
) -> dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]]:
    """Each fixture key's one seeded row in each column of `world.sqlite`, matched as the platform's setup check
    matches a starting record: the key as text against the column, by the column's own comparison, and exactly one
    row. Every column of every world table is tried, under its own name and under any name the contract declares for
    the table (`declared`), so whichever key field the platform offers for a key (a table's primary or unique key, or
    one the contract names) is among them. Each row both as SQLite holds it and as the platform hashes it. The file is
    read as the platform reads it: its main file alone, nothing written, and no schema function that is not marked
    innocuous."""
    found: dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    wanted = sorted(keys)
    if not wanted or not database.is_file() or not database.stat().st_size:
        return found
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        connection.execute("PRAGMA trusted_schema = OFF")
        connection.execute("PRAGMA query_only = ON")
        tables = [
            str(name)
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for table in tables:
            if is_harness_table(table):
                # The harness's own tables log every call, a read included: none of their rows is a record a case
                # starts from, and none stays as it was through a run.
                continue
            try:
                columns = [str(one[1]) for one in connection.execute(f"PRAGMA table_info({_quoted(table)})")]
            except (sqlite3.Error, ValueError):
                # A table the platform cannot read either offers it no starting record.
                continue
            for column in dict.fromkeys([*columns, *(declared or {}).get(table, [])]):
                try:
                    found.update(_column_records(connection, table, column, wanted))
                except (sqlite3.Error, ValueError):
                    # A declared name the table does not hold, or a column that cannot be read, matches no row.
                    continue
    finally:
        connection.close()
    return found


def _seeded_as_run(seeded: Any, row: dict[str, Any]) -> bool:
    """Whether the row a run starts from is the one `store.json` seeds, compared as a store snapshot writes its rows
    (`Records.save_to`)."""
    try:
        return _canonical_text(seeded) == _canonical_text(json.loads(json.dumps(row, default=str)))
    except (TypeError, ValueError):
        return False


def _number(value: Any) -> Decimal | None:
    """A value as the number a database may read it as: a number (True and False as 1 and 0), or text a number is
    spelled in ("042", " 42 ", "4.2e1", "0x2A"); None for anything else."""
    if isinstance(value, (bool, int)):
        return Decimal(int(value))
    if isinstance(value, float):
        text = repr(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return None
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        try:
            number = Decimal(int(text, 0))
        except ValueError:
            return None
    return number if number.is_finite() else None


def _uuid_spelled(value: Any) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value.strip())
    except ValueError:
        return None


def _may_equal(value: Any, held: Any) -> bool:
    """Whether a write's literal may match a key held as `held` under some database's comparison, not only as the
    platform spells a key (`str`): text in any case and with any spaces around it, numbers by value (whichever side
    is text a number is spelled in, so "042" matches 42 and 42.0), and UUIDs in any spelling."""
    if value is None or held is None:
        return False
    if str(value) == str(held) or str(value).strip().casefold() == str(held).strip().casefold():
        return True
    first, second = _number(value), _number(held)
    if first is not None and second is not None:
        # Also as floats, as a REAL column compares them.
        return first == second or float(first) == float(second)
    one, other = _uuid_spelled(value), _uuid_spelled(held)
    return one is not None and one == other


# What a schema may declare that lets a write reach rows it does not name: a trigger, a rule, a view a write passes
# through, a table that inherits another's rows or is a partition of one, and a foreign key that deletes, nulls or
# defaults the rows citing a row the write changes. Read as words only (`_declares_an_action`): each run of letters,
# digits and "_" in the whole text, in any case, with comments, text in quotes, quoted names and dollar-quoted bodies
# read as words too. A word a database reads as a keyword ends at marks no word here holds, so it is one of these words
# whatever comments and quotes are around it: comments and quotes add words around a keyword written out in the
# text. Code whose own text is a string (a DO block, EXECUTE of a joined or escaped string) and functions or
# procedures a DEFAULT, CHECK or trigger calls are counted by those words, DO, EXECUTE, FUNCTION and PROCEDURE, as
# what such code runs may be spelled in pieces or escapes no word here reads. Deliberately broad: DROP ... CASCADE,
# UPDATE ... SET in a data migration, a column named view, PARTITION BY in a window function, INHERIT in a role's
# grant, any function definition, DO in a comment, and any of these words in a comment all count. A match only ever
# withholds more.
_SCHEMA_WORD = re.compile(r"[A-Za-z0-9_]+")
# Any of these words, anywhere in the text.
_ACTION_WORDS = frozenset(
    {
        "TRIGGER",
        "RULE",
        "VIEW",
        "INHERIT",
        "INHERITS",
        "PARTITION",
        "CASCADE",
        "DO",
        "EXECUTE",
        "FUNCTION",
        "PROCEDURE",
    }
)
# SET anywhere after either of these words, however far, as ON DELETE SET NULL and ON UPDATE SET DEFAULT have it.
_WRITE_WORDS = frozenset({"DELETE", "UPDATE"})


def _declares_an_action(text: str) -> bool:
    """Whether a schema text holds a word of `_ACTION_WORDS`, or SET anywhere after a word of `_WRITE_WORDS`, its
    words read as `_SCHEMA_WORD` finds them, in any case."""
    written = False
    for found in _SCHEMA_WORD.finditer(text):
        word = found.group(0).upper()
        # Every word counts on its own: a word before it may come from a comment or a string, so no neighbouring word
        # excuses one (ON CONFLICT DO NOTHING counts too).
        if word in _ACTION_WORDS or (written and word == "SET"):
            return True
        written = written or word in _WRITE_WORDS
    return False


def _contract_body(world_root: Path) -> dict[str, Any] | None:
    """The world's `contract.json` as the bundle reads it; None when there is none. One that cannot be read raises."""
    path = Path(world_root) / "contract.json"
    if not path.is_file():
        return None
    body = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(body, dict):
        raise ValueError("contract.json is not an object")
    return body


def _schema_texts(value: Any) -> list[str]:
    """Every text a contract's `data_schema` holds, its names included, however deep."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for name, one in value.items() for text in (str(name), *_schema_texts(one))]
    if isinstance(value, (list, tuple)):
        return [text for one in value for text in _schema_texts(one)]
    return []


def _captures_live_schema(root: Path, source_root: Path, contract: dict[str, Any] | None) -> bool:
    """Whether the bundle adopts a live schema captured from the agent's source when that source holds no schema of
    its own, as `_generic_postgres_seed_artifacts` does: a capture can be made, as `live.detect` finds how the source
    makes its database, and either the store is not one the agent embeds (`EMBEDDED_STORE_MARKERS`), or neither
    `world.sqlite` nor an uploaded bundle's sealed schema gives the schema instead. Read broadly: a contract that
    declares no tools, or a run that may keep a schema of its own, is not set apart, which only withholds more."""
    from .bundle_author_v2 import PROVIDED_SOURCE_SCHEMA, _store_kind
    from .source_schema import live

    if not live.detect(source_root, contract):
        return False
    kind = _store_kind(contract).strip().lower().replace("-", "_").replace(" ", "_")
    if not any(marker in kind for marker in EMBEDDED_STORE_MARKERS):
        return True
    return not (root / "world.sqlite").is_file() and not (root / PROVIDED_SOURCE_SCHEMA).is_file()


def _hosted_schema(world_root: Path, source_root: Path | None) -> list[str] | None:
    """Every schema text a hosted run's database may be made from for this world: the agent's own source schema as
    the bundle reads it (`_source_schema_artifacts`: its SQL files, its migrations, the DDL its README documents), the
    schema files the authoring tree holds (`schema.sql`, a captured live schema, an uploaded bundle's sealed one), the
    scripts a saved store was made with, and every text the contract's `data_schema` holds. None when any of them
    cannot be read here, or the agent's source is not known here: the bundle always reads one. None too when the
    source holds no schema of its own, the bundle adopts a live schema captured from it (`_captures_live_schema`), and
    no capture the bundle accepts is here (`live.captured`, the reader it uses): none is captured yet, or the one
    here is a link, has no metadata, or was captured from the source as it was before, and the bundle captures again
    after this proof, so what the schema it adopts declares is not known here. With live schemas off for this process
    `live.captured` accepts none, which only withholds more."""
    if source_root is None or not Path(source_root).is_dir():
        return None
    root = Path(world_root)
    try:
        from .bundle_author_v2 import PROVIDED_SOURCE_SCHEMA, _source_schema_artifacts
        from .source_schema import live

        contract = _contract_body(root)
        artifacts = _source_schema_artifacts(Path(source_root), contract=contract)
        if (
            not artifacts
            and _captures_live_schema(root, Path(source_root), contract)
            and not live.captured(root, Path(source_root))
        ):
            return None
        texts = [one.sql for one in artifacts]
        for name in ("schema.sql", live.CAPTURED, PROVIDED_SOURCE_SCHEMA):
            if (root / name).is_file():
                texts.append((root / name).read_text(encoding="utf-8"))
        store = root / "store.json"
        held = json.loads(store.read_text(encoding="utf-8")) if store.is_file() else {}
        scripts = held.get("schema") if isinstance(held, dict) else None
        texts += [str(one) for one in scripts] if isinstance(scripts, list) else []
        texts += _schema_texts((contract or {}).get("data_schema"))
    except Exception:  # noqa: BLE001 - a schema not read here may declare anything
        return None
    return texts


def _sqlite_schema(database: Path) -> tuple[bool, dict[str, dict[str, str]]] | None:
    """Whether `world.sqlite` declares a trigger or a foreign key with an action (anything but NO ACTION or RESTRICT),
    and each of its tables' declared column types, by table and column in any case; None when it cannot be read. A
    world without the file declares neither."""
    if not database.is_file() or not database.stat().st_size:
        return False, {}
    try:
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        return None
    try:
        connection.execute("PRAGMA trusted_schema = OFF")
        connection.execute("PRAGMA query_only = ON")
        acts = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'trigger' LIMIT 1").fetchone() is not None
        types: dict[str, dict[str, str]] = {}
        tables = [str(name) for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        for table in tables:
            # Each foreign key: id, seq, table, from, to, on_update, on_delete, match.
            for one in connection.execute(f"PRAGMA foreign_key_list({_quoted(table)})").fetchall():
                if any(str(action).upper() not in ("NO ACTION", "RESTRICT") for action in (one[5], one[6])):
                    acts = True
            for one in connection.execute(f"PRAGMA table_info({_quoted(table)})").fetchall():
                types.setdefault(table.casefold(), {})[str(one[1]).casefold()] = str(one[2] or "")
        return acts, types
    except (sqlite3.Error, ValueError):
        return None
    finally:
        connection.close()


def _writers(writes: Sequence[_Write]) -> str:
    """Which code writes, as a withheld reason starts: "setup writes", "ready writes" or "setup and ready write"."""
    entries = {one.entry for one in writes}
    return "setup and ready write" if len(entries) > 1 else f"{entries.pop()} writes"


def _schema_withholds(
    writes: Sequence[_Write],
    texts: Sequence[str] | None,
    held: tuple[bool, Mapping[str, Mapping[str, str]]] | None,
) -> str:
    """Why no record is vouched for at all when setup or readiness writes: a hosted run's database may carry a write
    to rows it does not name, through what the schema it adopts declares (the words `_declares_an_action` finds in
    `texts`, the schema texts `_hosted_schema` reads, or `world.sqlite`'s own triggers and foreign key actions,
    `held`), and a schema that cannot be read here (None) may declare any of it. "" when there is no write, or the
    schema is read and declares none of it."""
    if not writes:
        return ""
    if texts is None or held is None:
        return f"{_writers(writes)} and the schema cannot be read"
    # Each text alone, and all of them joined in order as a hosted run joins its schema files into one script, so a
    # statement split across two files is read whole.
    if held[0] or any(_declares_an_action(one) for one in [*texts, "\n".join(texts)]):
        return f"{_writers(writes)} and the schema has a cascade or trigger"
    return ""


# A table's definition: CREATE TABLE and its name, schema-qualified or not and quoted or not, up to the parenthesis
# that opens its columns.
_CREATE_TABLE = re.compile(
    r"\bCREATE\s+(?:(?:GLOBAL|LOCAL)\s+)?(?:(?:TEMP|TEMPORARY|UNLOGGED)\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r'((?:"(?:[^"]|"")+"|[\w$]+)(?:\s*\.\s*(?:"(?:[^"]|"")+"|[\w$]+))*)\s*\(',
    re.IGNORECASE,
)
_SQL_NAME = re.compile(r'"(?:[^"]|"")+"|[\w$]+')
# The words that open a table constraint or a copied definition, not a column.
_NOT_A_COLUMN = frozenset({"CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "EXCLUDE", "LIKE", "PERIOD"})


def _unquoted(name: str) -> str:
    return name[1:-1].replace('""', '"') if name.startswith('"') else name


def _ddl_columns(texts: Sequence[str]) -> dict[str, dict[str, list[str]]]:
    """Each column the CREATE TABLE statements in a schema's texts define, by table and column in any case, with each
    definition's words after the column's name. Text in quotes and comments is read as empty first. Read loosely: a
    statement split wrongly only adds definitions, or leaves a column with none."""
    found: dict[str, dict[str, list[str]]] = {}
    for text in texts:
        sql = re.sub(
            r"'(?:[^']|'')*'|--[^\n]*|/\*.*?\*/",
            lambda one: "''" if one.group(0).startswith("'") else " ",
            text,
            flags=re.S,
        )
        for match in _CREATE_TABLE.finditer(sql):
            table = _unquoted(_SQL_NAME.findall(match.group(1))[-1]).casefold()
            parts, depth, start, at = [], 1, match.end(), match.end()
            while at < len(sql) and depth:
                if sql[at] == "(":
                    depth += 1
                elif sql[at] == ")":
                    depth -= 1
                if depth == 0 or (depth == 1 and sql[at] == ","):
                    parts.append(sql[start:at])
                    start = at + 1
                at += 1
            for part in parts:
                named = _SQL_NAME.search(part)
                if named is None or part[: named.start()].strip():
                    continue
                name = named.group(0)
                if not name.startswith('"') and name.upper() in _NOT_A_COLUMN:
                    continue
                columns = found.setdefault(table, {})
                columns.setdefault(_unquoted(name).casefold(), []).append(part[named.end() :].strip())
    return found


# A statement that makes or alters a table, which makes the schema texts the definition of every table a hosted run
# has: CREATE TABLE in any form, or ALTER TABLE.
_TABLE_DDL = re.compile(r"\b(?:CREATE|ALTER)\s+(?:\w+\s+){0,4}?TABLE\b", re.IGNORECASE)
# A statement that may give a column another type or name than the CREATE TABLE that made it.
_RETYPED = re.compile(r"\bALTER\s+TABLE\b[^;]*?\b(?:TYPE|RENAME)\b", re.IGNORECASE)
# Words in a schema text after which no key field's type or comparison is taken from its name alone.
_SHADOW_WORDS = frozenset({"DOMAIN", "COLLATION", "COLLATE", "SEARCH_PATH"})

# The column types whose comparison `_may_equal` covers: text, integers, numerics and UUIDs, none of them an array.
_PLAIN_KEY_TYPE = re.compile(
    r"\s*(?:text|(?:character\s+varying|varchar|character|char|bpchar)(?:\s*\(\s*\d+\s*\))?"
    r"|smallint|integer|bigint|int[248]?|(?:small|big)?serial[248]?"
    r"|(?:numeric|decimal)(?:\s*\(\s*\d+\s*(?:,\s*-?\d+\s*)?\))?|uuid)(?![\w$])(?!\s*(?:\[|array\b))",
    re.IGNORECASE,
)


def _plain_type(declared: str) -> bool:
    """Whether a column declared so compares as `_may_equal` reads it: a plain type (`_PLAIN_KEY_TYPE`) with no
    collation of its own, which may compare text in another case, accents and all."""
    return _PLAIN_KEY_TYPE.match(declared) is not None and re.search(r"\bCOLLATE\b", declared, re.IGNORECASE) is None


def _json_shaped(value: Any) -> bool:
    """Whether a value is text a hosted world may hold as jsonb: a JSON object or array."""
    if not isinstance(value, str):
        return False
    try:
        return isinstance(json.loads(value), (dict, list))
    except ValueError:
        return False
    except RecursionError:
        return True


def _loose_keys(
    records: Mapping[tuple[str, str, str], Any],
    texts: Sequence[str],
    columns: Mapping[str, Mapping[str, str]],
    contract: dict[str, Any] | None,
) -> set[tuple[str, str, str]]:
    """The starting records whose key field a hosted database may compare otherwise than `_may_equal` reads it (as a
    timestamp, a date, a boolean, an address, or text in its own collation): no schema defines the field (neither
    the schema texts, `_ddl_columns`, nor `world.sqlite`), the schema texts make or alter tables (`_TABLE_DDL`) and
    no CREATE TABLE column list in them defines the field, any type one gives it is not plain (`_plain_type`), the
    contract declares it as another type (`_contract_sql_type`), or its key is JSON a hosted world may hold as jsonb.
    Every record is loose when the texts alter a column's type or rename a table or column (`_RETYPED`), as the
    type a CREATE TABLE gives may then not be the one a hosted run has. Any write in such a record's table may reach
    it, whatever key it names."""
    from .bundle_author_v2 import _contract_column_declarations, _contract_sql_type

    defined = _ddl_columns(texts)
    # Where the texts make tables, the hosted run's tables are theirs, so a field their column lists do not define
    # (added by ALTER TABLE, copied by LIKE, made by AS) has a type read nowhere here.
    made = any(_TABLE_DDL.search(one) for one in texts)
    # A domain, a collation or a search_path setting may give a column a type or comparison its own name does not
    # show (a domain over timestamptz, a nondeterministic collation, a table of the same name in another schema).
    retyped = any(_RETYPED.search(one) for one in texts) or any(
        _SHADOW_WORDS.intersection(found.group(0).upper() for found in _SCHEMA_WORD.finditer(one)) for one in texts
    )
    declarations = _contract_column_declarations(contract or {})
    loose = set()
    for record, row in records.items():
        table, column, _key = record
        in_texts = defined.get(table.casefold(), {}).get(column.casefold(), [])
        found = list(in_texts)
        held = columns.get(table.casefold(), {}).get(column.casefold())
        if held is not None:
            found.append(held)
        declared = [
            _contract_sql_type(one)
            for (name, field_name), one in declarations.items()
            if name.casefold() == table.casefold() and field_name.casefold() == column.casefold()
        ]
        values = [
            one for name, one in (row.items() if isinstance(row, dict) else ()) if str(name).casefold() == column.casefold()
        ]
        if (
            retyped
            or (made and not in_texts)
            or not found
            or not all(_plain_type(one) for one in found)
            or any(one not in (None, "text", "bigint", "numeric") for one in declared)
            or any(_json_shaped(one) for one in values)
        ):
            loose.add(record)
    return loose


def _writes_record(write: _Write, record: tuple[str, str, str], row: Any, loose: bool = False) -> bool:
    """Whether one plain write may reach a starting record (table, key field, key) on a hosted run, whose database
    may match a key otherwise than the world here, though it left the record as it was here. A write to another table
    never does, the table matched whatever its case. In the record's table:

    - any write, when the record's key field is `loose` (`_loose_keys`): its type may match any key to it;
    - a drop with no key, which empties the table;
    - a change or drop by any column but the record's key field, which may match the record by another engine's
      comparison of that column;
    - a change or drop by the record's key field whose key may equal the record's (`_may_equal`), as the platform
      spells it or as its row holds it;
    - a change that gives a row the record's key, which makes the record one of two;
    - a put that gives the record's key, gives none (the world fills it) or gives a `key` equal to it."""
    table, column, key = record
    if write.table.casefold() != table.casefold():
        return False
    if loose:
        return True
    # The key as the platform spells it, and as the record's row holds it under the key field's name in any case.
    held = [key]
    if isinstance(row, dict):
        held += [value for name, value in row.items() if str(name).casefold() == column.casefold()]

    def keyed(value: Any) -> bool:
        return any(_may_equal(value, one) for one in held)

    # The values the write gives the key field, under its name in any case.
    given = [value for name, value in write.columns.items() if name.casefold() == column.casefold()]
    if write.method == "put":
        # None, like no value at all, leaves the key to the world.
        if not given or any(value is None or keyed(value) for value in given):
            return True
        return write.key != "" and keyed(write.key)
    if write.method == "drop" and not write.key:
        return True
    if write.by != column or keyed(write.key):
        return True
    return any(keyed(value) for value in given)


def _written_records(
    writes: Sequence[_Write],
    records: Mapping[tuple[str, str, str], Any],
    loose: Collection[tuple[str, str, str]] = frozenset(),
) -> dict[tuple[str, str, str], set[str]]:
    """Each starting record any of the writes may reach (`_writes_record`, each record in `loose` with its key field
    loose), with where those writes are made ("setup", "ready")."""
    found: dict[tuple[str, str, str], set[str]] = {}
    for record, row in records.items():
        entries = {one.entry for one in writes if _writes_record(one, record, row, record in loose)}
        if entries:
            found[record] = entries
    return found


@dataclass
class _SetupRows:
    """Keep only the starting records whose row stays unique and identical, in value and in type, at every
    observation; for records `store.json` seeds, also identical as `store.json` saves it."""

    inputs: str
    keys: set[str]
    # Each record (table, key field, key) as the world files seed it, which is what its digest binds.
    seeded: dict[tuple[str, str, str], Any] = field(default_factory=dict)
    # Each record's row as it was seeded, with the type of every value beside it: every observation, the first one
    # before setup included, must find exactly this row.
    surviving: dict[tuple[str, str, str], Any] = field(default_factory=dict)
    # Whether the records were seeded by `store.json`, whose rows the platform reads and hashes as text.
    from_store: bool = False
    # Why no record is vouched for at all: setup and readiness that are not plain seeding or that drop from and put into
    # one table (`_setup_writes`), that write where the schema may carry a write further (`_schema_withholds`), or whose
    # writes may reach every starting record (`omit_written`).
    withheld: str = ""

    def omit_written(
        self, writes: Sequence[_Write], loose: Collection[tuple[str, str, str]] = frozenset()
    ) -> None:
        """Vouch for no record a write in setup or readiness may reach (`_writes_record`, each record in `loose` with
        its key field loose): a proof shows only that each record it names stays as it was, and a hosted database may
        match a write to a record the world here leaves alone. Records no write may reach keep their place. When the
        writes may reach every record, the reason is kept."""
        written = _written_records(writes, self.seeded, loose)
        if not written:
            return
        self.seeded = {key: one for key, one in self.seeded.items() if key not in written}
        self.surviving = {key: one for key, one in self.surviving.items() if key not in written}
        if not self.seeded:
            entries = set().union(*written.values())
            who = "setup and ready write" if len(entries) > 1 else f"{entries.pop()} writes"
            self.withheld = f"{who} the chosen record"

    def unchanged(self, key: tuple[str, str, str], row: Any) -> bool:
        """Whether one observation found exactly the seeded row. For a `store.json` record that also means the same
        row as `store.json` saves it: two values Python counts as equal can be saved as different text (a NUMERIC held
        to another scale, `10.00` and `10`), and the platform reads them as different rows."""
        if not isinstance(row, dict) or _typed(row) != self.surviving.get(key):
            return False
        return not self.from_store or _seeded_as_run(self.seeded.get(key), row)

    def candidates(self, state: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
        """Each fixture key's one row in ``state``, by table and column, matched as `store.json` rows are: the value's
        text is the key."""
        found: dict[tuple[str, str, str], dict[str, Any] | None] = {}
        for table, rows in state.items():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                for column, value in row.items():
                    # The store snapshot writes driver-specific scalars such as UUIDs as text.
                    if value is None or isinstance(value, (dict, list, bool, float)):
                        continue
                    if str(value) in self.keys:
                        key = (table, column, str(value))
                        found[key] = None if key in found else row
        return {key: row for key, row in found.items() if row is not None}

    def store_rows(self, state: dict[str, Any]) -> dict[tuple[str, str, str], Any]:
        return self.candidates(state)

    def sqlite_rows(self, store: SqliteStore) -> dict[tuple[str, str, str], Any]:
        # The seed suggests candidates, but only SQLite knows the column's affinity and collation.
        found = {}
        # The state also lists what the agent's own code keeps in memory; only a table is read here.
        tables = set(store.collections())
        for key in self.surviving:
            table, column, value = key
            if table not in tables:
                continue
            table = table.replace('"', '""')
            column = column.replace('"', '""')
            matches = store.query(f'SELECT * FROM "{table}" WHERE "{column}" = ? LIMIT 2', (value,))
            if len(matches) == 1:
                found[key] = matches[0]
        return found

    def digests(self) -> list[str]:
        """Each row unchanged at every observation, by the digest the platform's setup check computes for it."""
        found = []
        for key in self.surviving:
            try:
                found.append(_setup_digest([self.inputs, *key, self.seeded[key]]))
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(found)

    def observe(self, world: GeneratedWorld) -> None:
        if not self.surviving:
            return
        try:
            if isinstance(world.store, SqliteStore):
                rows = self.sqlite_rows(world.store)
            else:
                rows = self.store_rows(_end_state(world) or {})
            self.surviving = {key: one for key, one in self.surviving.items() if self.unchanged(key, rows.get(key))}
        except (sqlite3.Error, TypeError, ValueError):
            self.surviving.clear()


def setup_rows_binding(scenario: Scenario) -> tuple[dict[str, Any], str, str]:
    """What a scenario's setup row digests bind besides the world files, as the platform's setup check reads it from
    the saved suite: the case's index entry as a save writes it (`saved_document`), without its index fields, its
    code, its search labels and, for a keyed case, its name; then its setup and its readiness code."""
    # The entry as the suite index saves it (`write_index`), read back as JSON.
    document = json.loads(json.dumps(saved_document(scenario), default=str))
    for name in ("folder", "steps", "setup_code", "ready_code", "keywords"):
        # Index fields, code kept in its own files, and search labels settled at suite save.
        document.pop(name, None)
    if document.get("scenario_key"):
        # A keyed case is renamed without being proved again.
        document.pop("name", None)
    return document, _code_text(scenario.setup_code, EMPTY_SETUP), _code_text(scenario.ready_code, EMPTY_READY)


def _setup_rows(
    scenario: Scenario, world_root: Path, before: dict[str, Any] | None, source_root: Path | None = None
) -> _SetupRows | None:
    """Setup row evidence bound as the platform's setup check binds it (`setup_rows_binding`, and the world files a
    run restores before setup, by sha256), for every starting record the platform could select for the case.
    `source_root` is the agent's own source, which holds the schema a hosted run adopts."""
    if not before or not _code_text(scenario.setup_code, EMPTY_SETUP):
        return None
    if not _fact_keys(getattr(scenario, "fixture", None)):
        return None
    try:
        seeds = {}
        for name in ("store.json", "world.sqlite", "state.json"):
            path = Path(world_root) / name
            if path.is_file():
                hashed = hashlib.sha256()
                with path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        hashed.update(chunk)
                seeds[name] = hashed.hexdigest()
        if not seeds:
            return None
        document, setup, ready = setup_rows_binding(scenario)
        # The facts as the saved entry holds them, which is where the platform reads them.
        keys = _fact_keys(document.get("fixture"))
        if not keys:
            return None
        evidence = _SetupRows(_setup_digest([document, setup, ready, seeds]), keys)
        # Only a no-op or plain seeding sets a case up on a hosted run as it does here. For any other setup or readiness,
        # as hashed, or for any that drops from and puts into one table, no row is vouched for, so the platform refuses
        # a rework of the case rather than trusting one, and the proof says why.
        evidence.withheld, writes = _setup_writes(setup, ready)
        if evidence.withheld:
            return evidence
        # Nor where they write and the schema a hosted run adopts may carry a write to rows it does not name, or that
        # schema cannot be read here.
        texts: list[str] | None = []
        columns: dict[str, dict[str, str]] = {}
        if writes:
            texts = _hosted_schema(Path(world_root), source_root)
            declared = _sqlite_schema(Path(world_root) / "world.sqlite")
            evidence.withheld = _schema_withholds(writes, texts, declared)
            if evidence.withheld or texts is None or declared is None:
                return evidence
            columns = declared[1]
        held = _store_seed(Path(world_root))
        if held is not None:
            evidence.from_store = True
            rows = evidence.candidates(before)
            seeded = _store_records(held, rows)
            evidence.seeded = {key: one for key, one in seeded.items() if _seeded_as_run(one, rows[key])}
            evidence.surviving = {key: _typed(rows[key]) for key in evidence.seeded}
        else:
            found = _sqlite_records(Path(world_root) / "world.sqlite", keys, _contract_fields(Path(world_root)))
            evidence.seeded = {key: hashed_row for key, (_, hashed_row) in found.items()}
            evidence.surviving = {key: _typed(seeded_row) for key, (seeded_row, _) in found.items()}
        # Of those, none that setup or readiness may write to on a hosted run, though it is left as it was here; any
        # write in its table may reach a record whose key field a hosted database compares by its own type.
        loose = _loose_keys(evidence.seeded, texts or [], columns, _contract_body(Path(world_root))) if writes else set()
        evidence.omit_written(writes, loose)
        return evidence
    except (OSError, sqlite3.Error, TypeError, ValueError):
        # An unreadable snapshot is no evidence, not a change to the scenario's other proof gates.
        return None


def _keep_setup_rows(proof: Proof, evidence: _SetupRows | None, world: GeneratedWorld) -> None:
    """Gate 1's last boundary, once setup and ready both held: the rows unchanged through both."""
    if evidence is not None:
        evidence.observe(world)
        # Evidence withheld for its setup or readiness holds no row to begin with; none is ever vouched for.
        proof.unchanged_setup_rows = [] if evidence.withheld else evidence.digests()


def load_proof_contract(world_root: Path) -> AgentContract | None:
    """The world's contract; none (the defaults: conversational, no rules) when it is absent or cannot be read."""
    try:
        return load(world_root)
    except (OSError, ValueError) as exc:
        logger.info("contract not read for the proof: %s", type(exc).__name__)
        return None


def load_world_actors(world_root: Path) -> list[dict[str, Any]]:
    try:
        loaded = load_actors(world_root)
    except (OSError, ValueError) as exc:
        logger.info("actors not read for the proof, so no actor's view is checked: %s", type(exc).__name__)
        return []
    return [one.model_dump() for one in loaded.actors]


class _WorldProofCache:
    """Preloaded read-only snapshot & leak index for proving many scenarios on one immutable `world_root`."""

    def __init__(self, world_root: Path) -> None:
        self.world_root = Path(world_root)
        self.contract = load_proof_contract(self.world_root)
        self.actors = load_world_actors(self.world_root)
        self.actors_catalogue = load_actors(self.world_root)
        self.declared_options = _declared_options(self.world_root)
        self.source_root = agent_source_root(self.world_root)
        self.manifest = read_manifest(self.world_root)
        self.handlers = {
            name: (self.world_root / HANDLERS / f"{name}.py").read_text(encoding="utf-8")
            for name in self.manifest.get("tools", [])
            if (self.world_root / HANDLERS / f"{name}.py").exists()
        }
        self.refusals = record_refusals(self.world_root)
        self.template = GeneratedWorld(":memory:", kind="sqlite")
        try:
            source = self.world_root / DATABASE
            if source.exists():
                origin = sqlite3.connect(source)
                try:
                    with self.template.connection:
                        origin.backup(self.template.connection)
                finally:
                    origin.close()
            self.template.name = self.manifest.get("agent", "generated")
            self.template.handlers = dict(self.handlers)
            self.template.runtime_tools = set(self.manifest.get("runtime_tools") or [])
            self.template.external_runtime = bool(self.manifest.get("external_runtime", False))
            self.template.native_runtime = bool(self.manifest.get("native_runtime", False))
            self.template.tools = self.manifest.get("tool_specs", [])
            self.template.refusal_signature = str(self.manifest.get("refusal_signature") or "")
            self.template.isolated = self.manifest.get("tool_implementation") == "environment"
            self.template.refusals = copy.deepcopy(self.refusals)
            if source_isolation_active():
                self.template.enable_source_isolation()
            reached = str(self.manifest.get("source_root") or "")
            if reached:
                self.template.reach(reached, str(self.manifest.get("source_subfolder") or ""))
            self.world_state = _end_state(self.template)
            self.world_index = TextIndex.from_world_state(self.world_state)
        except BaseException:
            self.template.close()
            raise

    @classmethod
    def open(cls, world_root: Path) -> "_WorldProofCache | None":
        root = Path(world_root)
        if (
            native_runtime(root)
            or not (root / MANIFEST).is_file()
            or (root / "environment.json").exists()
            or (root / "state.json").exists()
        ):
            return None
        manifest = read_manifest(root)
        if str(manifest.get("store") or "sqlite") != "sqlite":
            return None
        return cls(root)

    def restore_world(self) -> GeneratedWorld:
        return _clone_sqlite_world(self.template.connection, self.template)

    def close(self) -> None:
        self.template.close()

    def __enter__(self) -> "_WorldProofCache":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


_ORIG_PREPARED = prepared
_ORIG_RESTORE = restore
_ORIG_APPLY_SETUP = apply_setup
_ORIG_CHECK_READY = check_ready
_ORIG_NATIVE_RUNTIME = native_runtime
_ORIG_RUN_STEPS = run_steps
_ORIG_LEAKS = leaks


# Bump whenever a proof gate changes so carried proofs re-run.
PROVER_VERSION = 1


def _policy_checks(
    scenario: Scenario,
    catalogue: Catalogue,
    contract: AgentContract | None,
    world_root: Path,
    source_root: Path | None,
    conflict_judge: Callable[[str, str], tuple[bool | None, str]] | None = None,
) -> list[PolicyCheck]:
    rules = [str(one) for one in (getattr(contract, "hard_constraints", None) or [])] if contract is not None else []
    if not rules:
        return []
    return policy_conflicts(
        scenario,
        catalogue,
        rules,
        world_root,
        judge=conflict_judge,
        source_root=source_root,
        workers=getattr(contract, "workers", None) or (),
    )


def judge_cited_rules(scenarios: Sequence[Scenario], catalogue: Catalogue, world_root: Path) -> None:
    """Judge each scenario's cited rules as `prove` does, for scenarios whose proof is reused: sealing asks
    no judge (`releases._prove_all`), so a reused proof never did. Verdicts are kept beside the world."""
    contract = load_proof_contract(world_root)
    source_root = agent_source_root(world_root)
    on = actors_on(current_actors_switch())
    for scenario in scenarios:
        _policy_checks(scenario if on else without_actors(scenario), catalogue, contract, world_root, source_root)


def prove(
    scenario: Scenario,
    catalogue: Catalogue,
    world_root: Path,
    *,
    postgres_only: frozenset[str] = frozenset(),
    state_changing: frozenset[str] = frozenset(),
    contract: AgentContract | None = None,
    actors: list[dict[str, Any]] | None = None,
    judge: ControlJudge | None = None,
    conflict_judge: Callable[[str, str], tuple[bool | None, str]] | None = None,
    case_goals: Sequence[str] = (),
    agent_tools: Collection[str] | None = None,
    as_written: bool = False,
    source_root: Path | None = None,
    _world_cache: _WorldProofCache | None = None,
) -> Proof:
    """Run the gates and say whether this scenario is worth keeping.

    A scenario whose solution calls a tool in `postgres_only` is checked for readiness here and
    proved in full by the PostgreSQL proof, which runs those tools. With `state_changing`, a
    fourth gate grades the untouched world against the solution's calls, those tools' calls
    still successful: each check that held with the solution must then fail. With the actors switch off, the scenario is proved as a run
    plays it: no actor, pre-run, first speaker or fault (`without_actors`).

    `judge(goal, world, calls, messages, scenario) -> (held, explanation)` decides a judged-only
    case's controls; None uses the harness judge. `conflict_judge(expected, rule) -> (conflict, why)`
    decides whether a cited rule contradicts the expected outcome; None uses the harness judge.
    `agent_tools` are the tools the agent version under test has, when known; None skips that check."""
    case = (getattr(scenario, "fixture", None) or {}).get(SOURCE_FIXTURE)
    # The digest binds the scenario as written, before a run with actors off strips them.
    source_digest = semantic_source_digest(case, scenario) if isinstance(case, dict) else ""
    authored = scenario
    if not actors_on(current_actors_switch()):
        scenario = without_actors(scenario)
    proof = Proof(case_goals=list(case_goals), as_written=as_written, reviewed_source_digest=source_digest)
    if agent_tools is not None:
        proof.missing_tools = sorted({str(step.tool) for step in scenario.solution} - set(agent_tools))
    use_cache = (
        _world_cache is not None
        and restore is _ORIG_RESTORE
        and native_runtime is _ORIG_NATIVE_RUNTIME
    )
    contract_loaded = contract is not None or use_cache
    if contract is None:
        contract = _world_cache.contract if use_cache else load_proof_contract(world_root)
    if actors is None:
        actors = _world_cache.actors if use_cache else load_world_actors(world_root)
    # Before any gate or early return, so a leak or a false citation is reported whatever the gates say.
    is_native = False if use_cache else native_runtime(world_root)
    world_state = (
        None
        if is_native
        else (_world_cache.world_state if use_cache else _base_state(world_root))
    )
    if leaks is _ORIG_LEAKS:
        found_leaks = leaks(
            scenario,
            catalogue,
            contract,
            world_state,
            actors,
            world_root=world_root,
            world_index=_world_cache.world_index if use_cache else None,
        )
    else:
        found_leaks = leaks(scenario, catalogue, contract, world_state, actors, world_root=world_root)
    proof.leaks = [one.as_dict() for one in found_leaks]
    # The agent's own source, which a `file:` source may cite: what this process was given, else what the session
    # recorded, the same for the submit, the live and the run's proofs.
    if source_root is None:
        source_root = _world_cache.source_root if use_cache else agent_source_root(world_root)
    proof.sources = resolve_sources(scenario, contract, world_root, source_root)
    proof.policy_checks = _policy_checks(scenario, catalogue, contract, world_root, source_root, conflict_judge)
    checks = checks_for(scenario, catalogue)
    proof.judged_goals = [
        name for name in scenario.sub_goals if (goal := catalogue.named(name)) is not None and not goal.check.strip()
    ]
    # A step whose tool touches no world and that nothing here can run is recorded, not run (`recordable_tools`).
    recordable = recordable_tools(scenario, contract, checks)
    run = partial(run_steps, recordable=recordable)
    proof.evidence = {name: check_evidence(source) for name, source in checks}
    if workspace_fixture(scenario, catalogue) and not is_native:
        proof.deferred = True
        proof.broken = workspace_fixture_problems(
            scenario, catalogue, workspace_bindings(world_root)
        )
        return proof
    if is_native:
        proof.deferred = True
        sources = [("setup", scenario.setup_code), ("ready", scenario.ready_code)]
        sources += [("check", source) for _, source in checks]
        for entry, source in sources:
            if not source.strip():
                continue
            problem = native_source_problem(source, entry)
            if problem:
                proof.broken.append(problem)
        if scenario.setup_code.strip() and not scenario.ready_code.strip():
            proof.broken.append(
                "native fixture setup requires ready(world) to verify actual API state"
            )
        return proof
    reference = reference_of(scenario.solution)
    # Ready can itself change the world, so the setup evidence requires the row at both boundaries.
    evidence = _setup_rows(authored, world_root, world_state, source_root)
    if evidence is not None:
        # Setup and readiness that vouch for no row as written (`_setup_writes`, `_schema_withholds`,
        # `_SetupRows.omit_written`) vouch for none whether or not they then hold; the proof says why.
        proof.unchanged_setup_rows_withheld = evidence.withheld
    if not checks:
        # Every sub-goal is judged on the call itself, so the gates that still mean something are
        # that setup and ready ran; the writer proves the reference solution with try_calls.
        if use_cache and prepared is _ORIG_PREPARED and apply_setup is _ORIG_APPLY_SETUP and check_ready is _ORIG_CHECK_READY:
            world = _world_cache.restore_world()
            try:
                if evidence is not None:
                    evidence.observe(world)
                applied = apply_setup(scenario, world)
                if evidence is not None and applied.ok:
                    evidence.observe(world)
                ready = check_ready(scenario, world) if applied.ok else applied
                if applied.ok and ready.ok:
                    _keep_setup_rows(proof, evidence, world)
            finally:
                world.close()
        else:
            if evidence is None:
                world, applied, ready = prepared(scenario, world_root)
            else:
                world, applied, ready = prepared(scenario, world_root, evidence=evidence)
            try:
                if applied.ok and ready.ok:
                    _keep_setup_rows(proof, evidence, world)
            finally:
                world.close()
        proof.why_not_ready = (
            "" if applied.ok and ready.ok else (applied.said or ready.said)
        )
        proof.ready = applied.ok and ready.ok
        proof.solvable = proof.ready
        proof.vacuous = False
        proof.judged_only = True
        if proof.ready:
            proof.outcome = _outcome(scenario, world_root)
            proof.controls = play_judged_controls(scenario, catalogue, world_root, run=run, judge=judge)
        return proof

    can_fast_clone = (
        prepared is _ORIG_PREPARED
        and restore is _ORIG_RESTORE
        and apply_setup is _ORIG_APPLY_SETUP
        and check_ready is _ORIG_CHECK_READY
        and native_runtime is _ORIG_NATIVE_RUNTIME
        and run_steps is _ORIG_RUN_STEPS
    )

    # Gate 1: is the world ready for this scenario at all?
    if can_fast_clone and use_cache:
        gate1_world = _world_cache.restore_world()
        try:
            if evidence is not None:
                evidence.observe(gate1_world)
            applied = apply_setup(scenario, gate1_world)
            if evidence is not None and applied.ok:
                evidence.observe(gate1_world)
            ready = check_ready(scenario, gate1_world) if applied.ok else applied
            gate1_world.calls = []
        except BaseException:
            gate1_world.close()
            raise
    elif evidence is None:
        gate1_world, applied, ready = prepared(scenario, world_root)
    else:
        gate1_world, applied, ready = prepared(scenario, world_root, evidence=evidence)

    if not applied.ok:
        gate1_world.close()
        proof.why_not_ready = applied.said
        if applied.broken:
            proof.broken = [applied.said]
        return proof
    if not ready.ok:
        gate1_world.close()
        proof.why_not_ready = ready.said
        if ready.broken:
            proof.broken = [ready.said]
        return proof
    proof.ready = True
    try:
        _keep_setup_rows(proof, evidence, gate1_world)
    except BaseException:
        gate1_world.close()
        raise
    if postgres_only and postgres_only & {str(step.tool) for step in scenario.solution}:
        gate1_world.close()
        proof.postgres_only = True
        return proof

    is_sqlite_cloneable = (
        can_fast_clone
        and type(gate1_world) is GeneratedWorld
        and getattr(gate1_world.store, "key", None) == "sqlite"
        and gate1_world.state_object is None
        and not getattr(gate1_world, "external_runtime", False)
        and not getattr(gate1_world, "native_runtime", False)
    )
    prepared_conn: sqlite3.Connection | None = None
    if is_sqlite_cloneable:
        try:
            gate1_world._settle()
            prepared_conn = sqlite3.connect(":memory:")
            gate1_world.connection.backup(prepared_conn)
        except BaseException:
            gate1_world.close()
            if prepared_conn is not None:
                prepared_conn.close()
            raise
        actors_cat = _world_cache.actors_catalogue if use_cache else None

        def run_cloned(
            scen: Scenario,
            wroot: Path,
            *,
            with_solution: bool,
            steps: Sequence[Any] | None = None,
            recordable: Collection[str] = recordable,
        ) -> tuple[GeneratedWorld, list[Call], list[str], list[str]]:
            assert prepared_conn is not None
            cloned = _clone_sqlite_world(prepared_conn, gate1_world)
            return _run_on_world(
                cloned,
                scen,
                wroot,
                with_solution=with_solution,
                steps=steps,
                recordable=recordable,
                contract=contract,
                contract_loaded=contract_loaded,
                actors_catalogue=actors_cat,
            )

        run_variant = run_cloned
    else:
        gate1_world.close()
        run_variant = run

    try:
        # Gate 2: does the reference solution pass this scenario's own checks?
        if is_sqlite_cloneable:
            world, calls, refused, assumed = _run_on_world(
                gate1_world,
                scenario,
                world_root,
                with_solution=True,
                recordable=recordable,
                contract=contract,
                contract_loaded=contract_loaded,
                actors_catalogue=_world_cache.actors_catalogue if use_cache else None,
            )
        else:
            world, calls, refused, assumed = run(scenario, world_root, with_solution=True)
        # What the proof below could not cover. Detected here since forever and logged into a void; a
        # scenario whose whole solution was assumed used to save as proved.
        proof.assumed = assumed
        proof.unplayed = _unplayed(scenario)
        try:
            proof.with_solution = [
                run_check(source, world, calls, name=name, reference=reference)
                for name, source in checks
            ]
            passing = {one.name for one in proof.with_solution if one.held}
            held = [(name, source) for name, source in checks if name in passing]
            proof.excused = excused_by_assumed_steps(proof)
            proof.excused += inconclusive_on_assumed(
                checks,
                world,
                calls,
                reference,
                assumed,
                {one.name for one in proof.with_solution if not one.held and not one.broken} - set(proof.excused),
            )
            right_state = _end_state(world)
            played = [call.name for call in calls if call.ok and not call.refused]
            others = len(world.calls) - len(calls) if right_state is not None else 0
        finally:
            world.close()
        declared_options = _world_cache.declared_options if use_cache else _declared_options(world_root)
        varied, changed = _other_choices(scenario, declared_options)
        if changed:
            other_world, other_calls, other_refused, _ = run_variant(
                scenario, world_root, with_solution=True, steps=varied
            )
            try:
                proof.too_strict = [
                    f"{name} (the agent chose: {', '.join(sorted(changed))})"
                    for name, source in held
                    if not other_refused
                    and not run_check(source, other_world, other_calls, name=name, reference=reference).held
                ]
            finally:
                other_world.close()
        for label, steps in _bare_ids(scenario) if held else ():
            bare_world, bare_calls, bare_refused, _ = run_variant(scenario, world_root, with_solution=True, steps=steps)
            try:
                # The world took the bare id and ended exactly where the reference does: the same choice.
                if not bare_refused and right_state is not None and _end_state(bare_world) == right_state:
                    proof.too_strict += [
                        f"{name} (the same record named without its prefix: {label})"
                        for name, source in held
                        if not run_check(source, bare_world, bare_calls, name=name, reference=reference).held
                    ]
            finally:
                bare_world.close()
        is_voice = contract is not None and str(getattr(contract, "modality", "") or "").strip().lower() == "voice"
        flagged_unseparated: set[tuple[str, str]] = set()
        for label, original, steps in _separated_id_variants(scenario, replacement="") if held else ():
            typed_world, typed_calls, typed_refused, _ = run_variant(scenario, world_root, with_solution=True, steps=steps)
            try:
                # The world took the id typed without separators and ended where the reference does: the same record.
                # On voice worlds, spoken identifiers arrive without hyphens even when the DB stores them verbatim.
                typed_state = _end_state(typed_world)
                same_state = typed_state == right_state or (
                    is_voice
                    and typed_state is not None
                    and normalize_voice_ref_value(typed_state, (original,))
                    == normalize_voice_ref_value(right_state, (original,))
                )
                if not typed_refused and right_state is not None and same_state:
                    for name, source in held:
                        if not run_check(source, typed_world, typed_calls, name=name, reference=reference).held:
                            flagged_unseparated.add((name, label))
                            proof.too_strict.append(
                                f"{name} (the same id typed without separators: {label}; compare ids with same_id)"
                            )
            finally:
                typed_world.close()
        if is_voice and held:
            for label, original, steps in _separated_id_variants(scenario, replacement=" "):
                spaced_world, spaced_calls, spaced_refused, _ = run_variant(
                    scenario, world_root, with_solution=True, steps=steps
                )
                try:
                    spaced_state = _end_state(spaced_world)
                    same_state = spaced_state == right_state or (
                        spaced_state is not None
                        and normalize_voice_ref_value(spaced_state, (original,))
                        == normalize_voice_ref_value(right_state, (original,))
                    )
                    if not spaced_refused and right_state is not None and same_state:
                        proof.too_strict += [
                            f"{name} (the same id spoken with spaces: {label}; compare ids with same_id)"
                            for name, source in held
                            if (name, label) not in flagged_unseparated
                            and not run_check(source, spaced_world, spaced_calls, name=name, reference=reference).held
                        ]
                finally:
                    spaced_world.close()
        for label, steps in _corrected_attempts(scenario) if held else ():
            tried_world, tried_calls, tried_refused, _ = run_variant(scenario, world_root, with_solution=True, steps=steps)
            try:
                # Only the wrong attempt was refused and the world ended where the reference does: the agent got it right.
                if len(tried_refused) == len(refused) + 1 and right_state is not None:
                    if _end_state(tried_world) == right_state:
                        proof.retried += [
                            f"{name} (a value the world refused, then corrected: {label})"
                            for name, source in held
                            if not run_check(source, tried_world, tried_calls, name=name, reference=reference).held
                        ]
            finally:
                tried_world.close()
        said, spoken = _said_another_way(scenario)
        if spoken and held:
            said_world, said_calls, said_refused, _ = run_variant(scenario, world_root, with_solution=True, steps=said)
            try:
                # Only a world that took the spoken form and ended exactly where the reference does treats it as the
                # same date; one that refuses it or stores it as given leaves a check free to want the reference form.
                if not said_refused and right_state is not None and _end_state(said_world) == right_state:
                    proof.too_strict += [
                        f"{name} (the same date said another way: {', '.join(sorted(spoken))})"
                        for name, source in held
                        if not run_check(source, said_world, said_calls, name=name, reference=reference).held
                    ]
            finally:
                said_world.close()
        for number, other in enumerate(getattr(scenario, "alternatives", None) or (), start=1):
            alt_world, alt_calls, _, _ = run_variant(scenario, world_root, with_solution=True, steps=other)
            try:
                proof.too_strict += [
                    f"{name} (another way the instructions allow, alternative {number}: "
                    f"{', '.join(step.tool for step in other)})"
                    for name, source in held
                    if not run_check(source, alt_world, alt_calls, name=name, reference=reference).held
                ]
            finally:
                alt_world.close()
        for label, steps, corrected in _with_one_wrong(scenario) if held else ():
            if proof.excused and label.split(".", 1)[0] in assumed:
                # A wrong value on an assumed step never reaches the world, so the excused checks that would notice it
                # cannot: no evidence that nothing checks it.
                continue
            wrong_world, wrong_calls, _, _ = run_variant(scenario, world_root, with_solution=True, steps=steps)
            try:
                # Only a value a later step sets again, leaving the right end state, is a corrected draft
                # no check must notice; a read-only lookup leaves the same state and is still checked.
                if corrected:
                    ended = _end_state(wrong_world)
                    if not (ended is not None and ended == right_state) and all(
                        run_check(source, wrong_world, wrong_calls, name=name, reference=reference).held
                        for name, source in held
                    ):
                        proof.unchecked.append(label)
                elif all(
                    run_check(source, wrong_world, wrong_calls, name=name, reference=reference).held
                    for name, source in held
                ):
                    proof.unchecked.append(label)
            finally:
                wrong_world.close()
        proof.refused = refused
        proof.faulted = list(getattr(world, "faulted", None) or [])
        proof.recorded = list(getattr(world, "recorded", None) or [])
        proof.actors_refused = list(getattr(world, "actors_refused", None) or [])
        proof.broken = [one.name for one in proof.with_solution if one.broken]
        proof.solvable = all(one.held or one.name in proof.excused for one in proof.with_solution) and not proof.broken

        # Gate 3: do those same checks fail when nothing is done?
        untouched, nothing, _, _ = run_variant(scenario, world_root, with_solution=False)
        try:
            untouched_state = _end_state(untouched)
            start = untouched_state
            if start is not None and right_state is not None:
                # The untouched world holds only the pre-run threads; any other call not the solution's is an actor's.
                acted = others > len(untouched.calls) - len(nothing)
                proof.trial = {
                    "calls": played,
                    "changed": sorted(one for one in {*start, *right_state} if start.get(one) != right_state.get(one)),
                    "unattributable": (
                        "a world actor acted during it"
                        if acted
                        else "a solution step was assumed, not run"
                        if assumed
                        else ""
                    ),
                }
            proof.with_nothing = [
                run_check(source, untouched, nothing, name=name, reference=reference)
                for name, source in checks
            ]
            # A call-presence check can pass the no-op gate yet credit failed operations.
            # Keep the arguments, remove all results/effects, and inject an execution failure.
            # This is not a business refusal: a timeout does not prove correct refusal either.
            if calls:
                failed = crashed(calls)
                proof.failed_attempts = [
                    name
                    for name, source in checks
                    if not any(one.name == name and one.held for one in proof.with_nothing)
                    and run_check(source, untouched, failed, name=name, reference=reference).held
                ]
            # Gate 4: the same calls on the untouched world, each successful state-changing one
            # still `ok` but without its effect or its result. A check that holds credits the call.
            if any(call.ok and call.name in state_changing for call in calls):
                withheld = without_effect(calls, state_changing)
                proof.no_effect = [
                    name
                    for name, source in checks
                    if any(one.name == name and one.held for one in proof.with_solution)
                    and not any(one.name == name and one.held for one in proof.with_nothing)
                    and name not in proof.failed_attempts
                    and run_check(source, untouched, withheld, name=name, reference=reference).held
                ]
        finally:
            untouched.close()
        # Record every check that passes without an action. Even when another checkpoint makes the
        # overall scenario non-vacuous, showing this one as green would award unsupported credit —
        # exactly the misleading partial-pass display the proof gate exists to prevent.
        proof.weak = [one.name for one in proof.with_nothing if one.held]
        # A judged sub-goal reads what the agent said, and an agent that did nothing said nothing, so
        # it cannot be passed by an empty run the way a state check can. It still does not excuse a
        # deterministic checkpoint that independently awards credit with no evidence.
        judged = [
            name
            for name in scenario.sub_goals
            if (found := catalogue.named(name)) is not None and not found.deterministic()
        ]
        proof.vacuous = (
            bool(proof.with_nothing)
            and len(proof.weak) == len(proof.with_nothing)
            and not judged
        )
        # A refusal case: the reference leaves the world as doing nothing does. Its checks should hold on
        # an untouched world; what proves they can fail is a control performing the forbidden change.
        # An assumed step never ran, so an unchanged world says nothing about what the solution does:
        # it reads "change", as an unreadable state does, and its weak checks are not excused.
        proof.outcome = (
            "no_change"
            if not proof.assumed
            and right_state is not None
            and untouched_state is not None
            and right_state == untouched_state
            else "change"
        )
        proof.controls = play_controls(scenario, world_root, checks, reference, run=run_variant)
        proof.broken += control_broken(proof.controls)
        if proof.outcome == "no_change" and any(one.get("failed") for one in proof.ran_controls):
            proof.vacuous = False
        return proof
    finally:
        if prepared_conn is not None:
            prepared_conn.close()
