"""The shapes a scenario's proof writes and reads across the prove lane: what each control did, each cited source
and rule, each leak, and the proof record saved per case. Files on disk are read as raw JSON and narrowed where used."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

try:
    from typing import NotRequired
except ImportError:  # Python 3.10
    from typing_extensions import NotRequired


class JudgeVerdict(TypedDict):
    """The judge's call on one sub-goal a judged control names."""

    verdict: Literal["pass", "fail", "inconclusive"]
    explanation: str


class _PlayedControl(TypedDict):
    name: str
    why: str
    # Whether every step of the control ran: False when it was not played, or a step was assumed (recorded unrun).
    ran: bool
    # True or False only for a control that ran; None otherwise, never evidence either way.
    failed: bool | None
    held: list[str]
    assumed: list[str]


class ControlResult(_PlayedControl, total=False):
    """One negative control as played. ``failed`` is None when it could not be played: no evidence either way."""

    broken: list[str]
    # Every check the control's steps made fail, named or not; read only with `ran` or a check of the calls alone.
    failing: list[str]
    judged: bool
    verdicts: dict[str, JudgeVerdict]
    error: str
    # The tools the control called that the reference solution never calls.
    unmatched: list[str]
    # The tools the control tried that the reference never calls and the world refused: nothing committed.
    attempted: list[str]
    # The writes the control committed beyond the reference's own, as `action(arguments)`: the records it changes.
    changed: list[str]


class _CitedSource(TypedDict):
    kind: str
    ref: str
    resolved: bool | None
    problem: str


class SourceResult(_CitedSource, total=False):
    """One cited source and whether it resolved; ``resolved`` None means the platform decides it."""

    resolved_ref: str
    # A resolved rule's place among the agent's rules.
    rule_index: int
    matched_digest: str
    # "agent_source" for a file found in the agent's own source rather than the authoring tree.
    origin: str


class PolicyCheck(TypedDict):
    """One cited rule checked against the expected outcome; ``conflict`` None when the judge decided nothing."""

    rule: str
    ref: str
    conflict: bool | None
    why: str
    # Judged against rules the case does not cite (`all_rules_check_on`): advice, never a conflict that holds it.
    advisory: NotRequired[bool]


class LeakRecord(TypedDict):
    """Visible text that repeats grader-only material."""

    who: str
    field: str
    grader_field: str
    excerpt: str


class CheckRecord(TypedDict):
    """One check's outcome as a live proof keeps it."""

    name: str
    held: bool
    said: str
    broken: bool


class _LiveFields(TypedDict):
    assumed: list[str]
    refused: list[str]
    with_solution: list[CheckRecord]
    with_nothing: list[CheckRecord]
    outcome: Literal["change", "no_change"]
    controls: list[ControlResult]


class LiveResult(_LiveFields, total=False):
    """One case played on the live runtime: its reference, the empty run and its controls."""

    # Tools whose reference steps were recorded, not run: they touch no world and nothing there runs them.
    recorded: list[str]
    # Checks the reference failed only because an assumed step's outcome is unknown (`prove.inconclusive_on_assumed`).
    inconclusive: list[str]
    # Where the reference failed its own checks: each call those checks were handed, with its outcome flags.
    calls_checked: list[dict[str, Any]]


class _ProofFields(TypedDict):
    format: int
    holds: bool
    proved: bool
    kept_as_written: bool
    ready: bool
    solvable: bool
    not_vacuous: bool
    why: str
    proved_at: str
    assumed: list[str]
    solution_steps: int
    deferred: bool
    judged_only: bool
    outcome: str
    controls: list[ControlResult]
    leaks: list[LeakRecord]
    sources: list[SourceResult]
    policy_checks: list[PolicyCheck]
    evidence: dict[str, list[str]]
    # Checks the reference failed only because a step it took was assumed (they read the world alone).
    excused: list[str]
    blocked_reason: str | None


class ProofEntry(_ProofFields, total=False):
    """One case's latest proof in ``proofs.json`` (format 2)."""

    reviewed_source_digest: str
    trial: dict[str, Any]
    unchanged_setup_rows: list[str]
    # Why no setup row is vouched for, in a few plain words: setup or readiness that is not plain seeding, that drops
    # from and puts into one table, that writes where the schema a hosted run adopts has a cascade or trigger or cannot
    # be read, or whose writes may reach every starting record. Written only when rows were withheld for that.
    unchanged_setup_rows_withheld: str
    # Whether the case was played on the live runtime (a certification's proving).
    live: bool
    # Whether a submit refuses a case with this proof (`prove.refuses_keeping`): the one rule, so no reader copies it.
    refused: bool
    # Tools the reference solution calls that the agent version under test lacks (`tool_not_on_agent`), by name;
    # empty when none, or when the agent's tools are not known.
    missing_tools: list[str]
    # Tools whose reference steps were recorded, not run (no world effect), and the line that says so.
    recorded: list[str]
    recorded_note: str
