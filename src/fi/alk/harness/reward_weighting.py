"""Optional continuous (weighted) training reward computed from graded sub-goals or a verifier score.

Pure rules: does not import `.judge`, `bundle_releases`, `ors_adapter`, or `terminal_verdict`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .catalogue import NO_OVERLAY, OVERLAY_INTENSITIES
from .checks import run_check

WEIGHTED_REWARD_DEFINITION = "futureagi.reward.weighted_subgoals.v1"
KNOWN_WEIGHTED_REWARDS = frozenset({WEIGHTED_REWARD_DEFINITION})
PARTIAL_CAP = 0.5
PROGRESS, GUARD = "progress", "guard"
# Why there is no value: every reason a block with value None may carry.
UNGRADED, TRAIN_ONLY, NOT_SUPPORTED, BASELINE_UNREADABLE, SCORE_INVALID, COMPUTATION_FAILED = (
    "ungraded",
    "train_only",
    "not_supported",
    "baseline_unreadable",
    "score_invalid",
    "computation_failed",
)
# Hard-zero reasons: shared with `ors_adapter._HARD_ZERO_REASONS` so a rename cannot drift.
DUPLICATE_WRITE, OFF_SCRIPT, GUARD_VIOLATED = (
    "duplicate_write",
    "off_script",
    "guard_violated",
)
# Mirrored from `judge.NOT_APPLICABLE` so this module never imports judge backends (pinned by U84).
NOT_APPLICABLE = "Not applicable: "


@dataclass(frozen=True)
class Term:
    name: str
    role: str  # PROGRESS or GUARD
    weight: float
    anchor: bool  # progress confirmed by a code check that failed on the opening state


def no_value(reason: str) -> dict[str, Any]:
    return {"definition": WEIGHTED_REWARD_DEFINITION, "value": None, "reason": reason}


def terms_at_open(
    scenario: Any,
    catalogue: Any,
    world: Any,
    *,
    reference: Sequence[dict[str, Any]],
) -> tuple[Term, ...]:
    terms: list[Term] = []
    seen: set[str] = set()
    # The attack this scenario carries, if any: an older environment's claim is matched by name against it.
    level = str((getattr(scenario, "coverage", None) or {}).get("overlay") or "").strip().lower()
    attack = level if level and level not in NO_OVERLAY + OVERLAY_INTENSITIES else ""
    for name in scenario.sub_goals:
        if name in seen:
            continue
        seen.add(name)
        goal = catalogue.named(name)
        if goal is None or goal.worker:
            continue  # as `_decision_parts` skips them
        weight, judged = float(goal.weight), bool(goal.judged.strip())
        claim = goal.claims_attack or bool(attack and goal.claims(attack))
        if goal.role == GUARD or claim:  # rows 1, 2
            terms.append(Term(name, GUARD, weight, False))
            continue
        coded = goal.deterministic()
        if coded:
            outcome = run_check(goal.check, world, [], name=name, reference=reference)
            if not outcome.broken and not outcome.held:  # rows 4, 5
                terms.append(Term(name, PROGRESS, weight, True))
                continue
            if not judged:  # row 3
                terms.append(Term(name, GUARD, weight, False))
                continue
        if goal.role == PROGRESS:  # row 6
            role = PROGRESS
        elif goal.covers_rules or coded:  # row 7
            role = GUARD
        else:  # row 8
            role = PROGRESS
        terms.append(Term(name, role, weight, False))
    return tuple(terms)


def weighted_reward(
    *,
    passed: bool,
    off_script: bool,
    duplicates: bool,
    results: Sequence[Any],
    terms: Sequence[Term],
) -> dict[str, Any]:
    by_name: dict[str, Any] = {}
    for result in results:
        by_name.setdefault(result.name, result)

    def met(term: Term) -> bool | None:
        result = by_name.get(term.name)
        if result is None or result.held is None:
            return None
        if result.held is True and (result.reason or "").startswith(NOT_APPLICABLE):
            return None
        return bool(result.held)

    outcomes = {term.name: met(term) for term in terms}
    progress = [term for term in terms if term.role == PROGRESS]
    total = sum(term.weight for term in progress)
    anchors = [term for term in progress if term.anchor]
    anchor_total = sum(term.weight for term in anchors)
    anchor_met = sum(term.weight for term in anchors if outcomes[term.name] is True)
    judged_met = sum(term.weight for term in progress if not term.anchor and outcomes[term.name] is True)
    scale = anchor_met / anchor_total if anchor_total > 0 else 1.0
    credited = anchor_met + judged_met * scale
    if duplicates:
        value, reason = 0.0, DUPLICATE_WRITE
    elif off_script:
        value, reason = 0.0, OFF_SCRIPT
    elif any(term.role == GUARD and outcomes[term.name] is False for term in terms):
        value, reason = 0.0, GUARD_VIOLATED
    elif passed:
        value, reason = 1.0, "passed"
    elif total <= 0:
        value, reason = 0.0, "no_progress_sub_goals"
    elif anchor_total > 0 and anchor_met <= 0:
        value, reason = 0.0, "anchor_unmet"
    else:
        value, reason = round(PARTIAL_CAP * credited / total, 6), "partial"
    return {
        "definition": WEIGHTED_REWARD_DEFINITION,
        "value": value,
        "reason": reason,
        "partial_cap": PARTIAL_CAP,
        "progress": {
            "met_weight": float(anchor_met + judged_met),
            "credited_weight": round(float(credited), 6),
            "total_weight": float(total),
        },
        "sub_goals": {
            term.name: {
                "role": term.role,
                "met": outcomes[term.name],
                **({"weight": term.weight} if term.role == PROGRESS else {}),
            }
            for term in terms
        },
    }


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value


def validate_score_inputs(
    passed: Any,
    score: Any,
    verifier: Any,
    *,
    gate: Any = False,
    threshold: Any = None,
) -> tuple[float, float | None, str]:
    """Validate continuous-score inputs shared by `scored_reward` and `terminal_verdict.scored_decision`."""
    if not isinstance(passed, bool):
        raise ValueError("passed is a bool")
    if not _finite_number(score) or not 0.0 <= score <= 1.0:
        raise ValueError("score is a number from 0.0 to 1.0")
    if threshold is not None and (not _finite_number(threshold) or not 0.0 < threshold <= 1.0):
        raise ValueError("threshold is a number above 0.0 and at most 1.0")
    if not isinstance(verifier, str) or not verifier.strip():
        raise ValueError("verifier is the verifier's id")
    if not isinstance(gate, bool):
        raise ValueError("gate is a bool")
    if gate and passed:
        raise ValueError("a gated trial cannot pass")
    return float(score), (float(threshold) if threshold is not None else None), verifier.strip()


def scored_reward(
    *,
    passed: bool,
    score: Any,
    verifier: Any,
    gate: bool = False,
    threshold: Any = None,
) -> dict[str, Any]:
    try:
        score, threshold_f, verifier_id = validate_score_inputs(
            passed, score, verifier, gate=gate, threshold=threshold
        )
    except ValueError:
        return no_value(SCORE_INVALID)
    if gate:
        value, reason = 0.0, "verifier_gate"
    elif threshold_f is None:
        if not passed:
            value, reason = min(round(PARTIAL_CAP * score, 6), 0.499999), "partial"
        else:
            value, reason = round(PARTIAL_CAP + (1.0 - PARTIAL_CAP) * score, 6), "passed"
    else:
        if not passed:
            # Never 0.5: a score a hair under the threshold would otherwise round up to a pass's lowest value.
            value, reason = min(round(PARTIAL_CAP * score / threshold_f, 6), 0.499999), "partial"
        elif threshold_f >= 1.0:
            value, reason = (1.0 if score >= 1.0 else PARTIAL_CAP), "passed"
        else:
            raw = round(
                PARTIAL_CAP + (1.0 - PARTIAL_CAP) * (score - threshold_f) / (1.0 - threshold_f),
                6,
            )
            value, reason = max(PARTIAL_CAP, min(1.0, raw)), "passed"
    return {
        "definition": WEIGHTED_REWARD_DEFINITION,
        "value": value,
        "reason": reason,
        "partial_cap": PARTIAL_CAP,
        "score": {"value": score, "pass_threshold": threshold_f, "verifier_id": verifier_id},
    }
