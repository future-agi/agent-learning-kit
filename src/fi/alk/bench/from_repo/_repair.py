"""Deterministic, LLM-free bounded repair loop for ``alk bench from-repo``.

Enforces ``PROTECTED_PATHS = ("solution", "tests")`` so no repair can modify the
held-out oracle patch or tests (``repair_touches_oracle`` refusal).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .._errors import BenchError
from ._contrast import ContrastOutcome, verify_candidate
from ._discover import RepoCandidate

PROTECTED_PATHS: tuple[str, ...] = ("solution", "tests")
MAX_REPAIRS_CAP = 5
MAX_VERIFIER_TIMEOUT_CAP = 600.0


def assert_repair_path_allowed(rel_path: str | Path) -> None:
    """Refuse any repair targeting protected oracle paths (``solution/``, ``tests/``)."""
    norm = Path(str(rel_path).replace("\\", "/")).parts
    if norm and norm[0].lower() in PROTECTED_PATHS:
        raise BenchError(
            f"repair_touches_oracle: repair attempted to modify protected path {str(rel_path)!r}"
        )


@dataclass(frozen=True)
class RepairResult:
    outcome: ContrastOutcome
    attempts: int
    effective_timeout_seconds: float
    actions: tuple[str, ...]


def bounded_deterministic_repair(
    candidate: RepoCandidate,
    initial_outcome: ContrastOutcome,
    *,
    max_repairs: int = 3,
    contrast_runs: int = 3,
    timeout_seconds: float = 120.0,
    min_fail_to_pass: int = 1,
    verifier: Callable[..., ContrastOutcome] = verify_candidate,
) -> RepairResult:
    """Apply up to ``max_repairs`` (0..5) mechanical repairs without calling any LLM."""
    budget = int(max_repairs)
    if budget < 0 or budget > MAX_REPAIRS_CAP:
        raise BenchError(f"max_repairs must be between 0 and {MAX_REPAIRS_CAP}, got {budget}")

    if initial_outcome.status == "verified" or budget == 0:
        return RepairResult(
            outcome=initial_outcome,
            attempts=0,
            effective_timeout_seconds=float(timeout_seconds),
            actions=(),
        )

    outcome = initial_outcome
    cur_timeout = float(timeout_seconds)
    actions: list[str] = []
    attempts = 0

    for _ in range(budget):
        if outcome.status == "verified":
            break
        attempts += 1

        # Mechanical repair (a): widen test command to full test suite if targeted files had no f2p
        if outcome.reason in {"no_fail_to_pass", "baseline_did_not_fail"} and "widen_test_cmds" not in actions:
            actions.append("widen_test_cmds")
            outcome = verifier(
                candidate,
                contrast_runs=contrast_runs,
                timeout_seconds=cur_timeout,
                min_fail_to_pass=min_fail_to_pass,
                test_cmds=(".",),
            )
            continue

        # Mechanical repair (b): raise timeout within MAX_VERIFIER_TIMEOUT_CAP on timeout infra errors
        if "timed out" in (outcome.pre_log_tail + outcome.post_log_tail).lower():
            next_timeout = cur_timeout * 2.0
            if next_timeout > MAX_VERIFIER_TIMEOUT_CAP:
                return RepairResult(
                    outcome=ContrastOutcome(
                        status="skipped",
                        fail_to_pass=outcome.fail_to_pass,
                        pass_to_pass=outcome.pass_to_pass,
                        flaky=outcome.flaky,
                        reason="verifier_timeout_over_cap",
                        pre_log_tail=outcome.pre_log_tail,
                        post_log_tail=outcome.post_log_tail,
                        test_cmds=outcome.test_cmds,
                    ),
                    attempts=attempts,
                    effective_timeout_seconds=cur_timeout,
                    actions=tuple(actions),
                )
            cur_timeout = next_timeout
            actions.append(f"raise_timeout:{int(cur_timeout)}")
            outcome = verifier(
                candidate,
                contrast_runs=contrast_runs,
                timeout_seconds=cur_timeout,
                min_fail_to_pass=min_fail_to_pass,
            )
            continue

        # Mechanical repair (c): drop flaky tests explicitly by targeting only stable f2p + p2p nodes
        if outcome.flaky and outcome.fail_to_pass and "drop_flaky" not in actions:
            actions.append("drop_flaky")
            stable_targets = tuple(list(outcome.fail_to_pass) + list(outcome.pass_to_pass))
            outcome = verifier(
                candidate,
                contrast_runs=contrast_runs,
                timeout_seconds=cur_timeout,
                min_fail_to_pass=min_fail_to_pass,
                test_cmds=stable_targets,
            )
            continue

        break

    return RepairResult(
        outcome=outcome,
        attempts=attempts,
        effective_timeout_seconds=cur_timeout,
        actions=tuple(actions),
    )


__all__ = [
    "MAX_REPAIRS_CAP",
    "MAX_VERIFIER_TIMEOUT_CAP",
    "PROTECTED_PATHS",
    "RepairResult",
    "assert_repair_path_allowed",
    "bounded_deterministic_repair",
]
