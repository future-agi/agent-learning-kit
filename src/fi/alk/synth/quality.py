"""Deterministic rejection-sampling quality gates for synthetic task generation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class QualityGateResult:
    """Outcome of running a quality gate on one generated synthetic candidate."""

    passed: bool
    reason: str | None = None
    metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.passed and not (self.reason and self.reason.strip()):
            object.__setattr__(self, "reason", "quality_gate_failed")

    @classmethod
    def ok(cls, **metrics: Any) -> QualityGateResult:
        return cls(passed=True, reason=None, metrics=dict(metrics))

    @classmethod
    def reject(cls, reason: str, **metrics: Any) -> QualityGateResult:
        cleaned = str(reason).strip() or "quality_gate_failed"
        return cls(passed=False, reason=cleaned, metrics=dict(metrics))


@dataclass
class QualityStats:
    """Audit counters for rejection-sampling generation. Nothing is silently dropped."""

    attempted: int = 0
    accepted: int = 0
    retried: int = 0
    skipped: int = 0
    rejection_reasons: dict[str, int] = field(default_factory=dict)
    skipped_by_reason: dict[str, int] = field(default_factory=dict)

    def record_rejection(self, reason: str) -> None:
        key = str(reason).strip() or "quality_gate_failed"
        self.rejection_reasons[key] = self.rejection_reasons.get(key, 0) + 1

    def record_skip(self, reason: str) -> None:
        key = str(reason).strip() or "quality_gate_failed"
        self.skipped += 1
        self.skipped_by_reason[key] = self.skipped_by_reason.get(key, 0) + 1

    def merge(self, other: QualityStats) -> None:
        self.attempted += other.attempted
        self.accepted += other.accepted
        self.retried += other.retried
        self.skipped += other.skipped
        for reason, count in other.rejection_reasons.items():
            self.rejection_reasons[reason] = self.rejection_reasons.get(reason, 0) + int(count)
        for reason, count in other.skipped_by_reason.items():
            self.skipped_by_reason[reason] = self.skipped_by_reason.get(reason, 0) + int(count)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "accepted": self.accepted,
            "retried": self.retried,
            "skipped": self.skipped,
            "rejection_reasons": dict(sorted(self.rejection_reasons.items())),
            "skipped_by_reason": dict(sorted(self.skipped_by_reason.items())),
        }


def compose_gates(*gates: Callable[[T], QualityGateResult]) -> Callable[[T], QualityGateResult]:
    """Combine multiple quality gates into one short-circuiting check preserving metrics."""

    def _combined(candidate: T) -> QualityGateResult:
        merged_metrics: dict[str, Any] = {}
        for gate in gates:
            res = gate(candidate)
            merged_metrics.update(res.metrics)
            if not res.passed:
                return QualityGateResult(
                    passed=False,
                    reason=res.reason or "quality_gate_failed",
                    metrics=merged_metrics,
                )
        return QualityGateResult(passed=True, reason=None, metrics=merged_metrics)

    return _combined


def run_with_rejection_sampling(
    generate_fn: Callable[[int], T],
    check_fn: Callable[[T], QualityGateResult],
    *,
    base_seed: int,
    max_retries: int = 3,
    stats: QualityStats | None = None,
) -> tuple[T | None, QualityGateResult, QualityStats]:
    """Generate a candidate with deterministic ``seed + attempt`` retries on gate failure.

    Tries ``base_seed``, ``base_seed + 1``, ..., ``base_seed + max_retries``. Every failure
    is counted in ``stats.rejection_reasons``; if all attempts fail, ``None`` is returned and
    the final reason is recorded in ``stats.skipped_by_reason`` (never silently dropped).
    """
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        raise ValueError(f"max_retries must be a non-negative integer, got {max_retries!r}")

    effective_stats = stats if stats is not None else QualityStats()
    effective_stats.attempted += 1
    last_result = QualityGateResult.reject("quality_gate_failed")

    for attempt in range(max_retries + 1):
        if attempt > 0:
            effective_stats.retried += 1
        seed = int(base_seed) + attempt
        candidate = generate_fn(seed)
        result = check_fn(candidate)
        if result.passed:
            effective_stats.accepted += 1
            return candidate, result, effective_stats
        reason = (result.reason or "quality_gate_failed").strip() or "quality_gate_failed"
        effective_stats.record_rejection(reason)
        last_result = result

    final_reason = (last_result.reason or "quality_gate_failed").strip() or "quality_gate_failed"
    effective_stats.record_skip(final_reason)
    return None, last_result, effective_stats


__all__ = [
    "QualityGateResult",
    "QualityStats",
    "compose_gates",
    "run_with_rejection_sampling",
]
