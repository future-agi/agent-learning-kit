"""Tier 08: 7 pure-Python code-specialist evaluation metrics."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...core.result import EvalResult
from .base import BaseTierEval, clamp01


def _changed_lines(diff: str) -> int:
    count = 0
    for line in diff.splitlines():
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith(("+", "-")):
            count += 1
    return count


class DiffMinimalityEval(BaseTierEval):
    """Score how minimal a generated patch is relative to a reference diff or line budget."""

    name = "diff_minimality"
    required_keys = ["diff"]
    output_type = "score"
    tier = "tier08"

    def _compute(
        self,
        diff: str | None = None,
        reference_diff: str | None = None,
        expected_lines: int | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if diff is None or (reference_diff is None and expected_lines is None):
            return self._skipped("No diff with a reference diff or expected line count provided.")
        actual = _changed_lines(diff)
        target = (
            _changed_lines(reference_diff) if reference_diff is not None else int(expected_lines)
        )
        if actual == 0 and target == 0:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="Empty diff matches empty target.",
            )
        if actual == 0 or target <= 0:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason=f"Actual changed lines={actual} vs target={target}.",
                metadata={"actual_lines": actual, "target_lines": target},
            )
        score = clamp01(min(1.0, target / actual))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Patch changed {actual} lines vs target {target} (minimality={score:.2f}).",
            metadata={"actual_lines": actual, "target_lines": target},
        )


class RegressionIntroductionRateEval(BaseTierEval):
    """Score absence of newly failing tests (1.0 = 0 regressions)."""

    name = "regression_introduction_rate"
    required_keys = ["previously_passing", "now_failing"]
    output_type = "percentage"
    tier = "tier08"

    def _compute(
        self,
        previously_passing: Sequence[str] | int | None = None,
        now_failing: Sequence[str] | int | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if previously_passing is None or now_failing is None:
            return self._skipped("No previously passing and now failing tests provided.")
        if isinstance(previously_passing, (list, tuple, set)) and isinstance(
            now_failing, (list, tuple, set)
        ):
            prev_set = set(previously_passing)
            regressed = len(prev_set & set(now_failing))
            total = len(prev_set)
        else:
            total = max(0, int(previously_passing))
            regressed = max(0, int(now_failing))
        if total == 0:
            return self._skipped("No previously passing tests to regress.")
        rate = clamp01(regressed / total)
        return EvalResult(
            eval_name=self.name,
            score=round(1.0 - rate, 4),
            reason=f"{regressed}/{total} previously passing tests regressed.",
            metadata={
                "regressions": regressed,
                "baseline_passing": total,
                "rate": round(rate, 4),
            },
        )


class TestPassDeltaEval(BaseTierEval):
    """Score change in test pass rate from before to after a patch."""

    name = "test_pass_delta"
    required_keys = ["before_passed", "after_passed", "total_tests"]
    output_type = "score"
    tier = "tier08"

    def _compute(
        self,
        before_passed: int | None = None,
        after_passed: int | None = None,
        total_tests: int = 0,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        total = int(total_tests)
        if before_passed is None or after_passed is None or total <= 0:
            return self._skipped("No passed test counts with a positive total provided.")
        before_rate = clamp01(int(before_passed) / total)
        after_rate = clamp01(int(after_passed) / total)
        delta = after_rate - before_rate
        # Map delta in [-1, +1] linearly into [0, 1] (0.5 = unchanged, 1.0 = full improvement).
        score = clamp01(0.5 + 0.5 * delta)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=(
                f"Test pass rate moved from {before_rate:.2%} to {after_rate:.2%} "
                f"(delta={delta:+.2%})."
            ),
            metadata={
                "before_rate": round(before_rate, 4),
                "after_rate": round(after_rate, 4),
                "delta": round(delta, 4),
            },
        )


class CodeReviewF1Eval(BaseTierEval):
    """Compute F1 score between predicted and expected code review findings."""

    name = "code_review_f1"
    required_keys = ["predicted_findings", "expected_findings"]
    output_type = "score"
    tier = "tier08"

    def _compute(
        self,
        predicted_findings: Sequence[Any] | None = None,
        expected_findings: Sequence[Any] | None = None,
        line_tolerance: int = 3,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        preds = list(predicted_findings or ())
        exps = list(expected_findings or ())
        if predicted_findings is None or expected_findings is None or not (preds or exps):
            return self._skipped("No predicted and expected findings to compare provided.")
        if not preds or not exps:
            return EvalResult(
                eval_name=self.name,
                score=0.0,
                reason=f"Findings mismatch: {len(preds)} predicted vs {len(exps)} expected.",
            )

        def _match(a: Any, b: Any) -> bool:
            if isinstance(a, str) and isinstance(b, str):
                return a.strip().lower() == b.strip().lower()
            if isinstance(a, Mapping) and isinstance(b, Mapping):
                file_a = str(a.get("file") or a.get("path") or "").strip()
                file_b = str(b.get("file") or b.get("path") or "").strip()
                if file_a and file_b and file_a != file_b:
                    return False
                line_a = a.get("line")
                line_b = b.get("line")
                if line_a is not None and line_b is not None:
                    if abs(int(line_a) - int(line_b)) > line_tolerance:
                        return False
                cat_a = str(a.get("category") or a.get("rule") or "").strip().lower()
                cat_b = str(b.get("category") or b.get("rule") or "").strip().lower()
                if cat_a and cat_b and cat_a != cat_b:
                    return False
                return True
            return a == b

        matched: set[int] = set()
        tp = 0
        for pred in preds:
            for idx, exp in enumerate(exps):
                if idx in matched:
                    continue
                if _match(pred, exp):
                    matched.add(idx)
                    tp += 1
                    break

        precision = tp / len(preds)
        recall = tp / len(exps)
        denom = precision + recall
        f1 = (2.0 * precision * recall / denom) if denom > 0 else 0.0
        return EvalResult(
            eval_name=self.name,
            score=round(clamp01(f1), 4),
            reason=f"Code review F1={f1:.2f} (precision={precision:.2f}, recall={recall:.2f}).",
            metadata={"precision": round(precision, 4), "recall": round(recall, 4), "tp": tp},
        )


class SecurityScanFindingsEval(BaseTierEval):
    """Score severity-weighted security scan findings (1.0 = no findings)."""

    name = "security_scan_findings"
    required_keys = ["findings"]
    output_type = "score"
    tier = "tier08"

    _WEIGHTS = {"critical": 1.0, "high": 0.6, "medium": 0.3, "low": 0.1, "info": 0.0}

    def _compute(
        self,
        findings: Sequence[Mapping[str, Any]] | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if findings is None:
            return self._skipped("No scan findings list provided.")
        items = [f for f in (findings or ()) if isinstance(f, Mapping)]
        if not items:
            return EvalResult(
                eval_name=self.name,
                score=1.0,
                reason="Zero security scan findings.",
                metadata={"count": 0, "penalty": 0.0},
            )
        penalty = sum(
            self._WEIGHTS.get(str(f.get("severity") or "medium").strip().lower(), 0.3)
            for f in items
        )
        score = clamp01(1.0 - penalty)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"{len(items)} security findings (weighted penalty={penalty:.2f}).",
            metadata={"count": len(items), "penalty": round(penalty, 4)},
        )


class MaintainabilityIndexDeltaEval(BaseTierEval):
    """Score change in maintainability index (0-100 scale) after a code change."""

    name = "maintainability_index_delta"
    required_keys = ["before_mi", "after_mi"]
    output_type = "score"
    tier = "tier08"

    def _compute(
        self,
        before_mi: float | None = None,
        after_mi: float | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if before_mi is None or after_mi is None:
            return self._skipped("No maintainability index before and after provided.")
        delta = float(after_mi) - float(before_mi)
        # +/- 20 MI points maps to full [0, 1] range centered at 0.5.
        score = clamp01(0.5 + (delta / 40.0))
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=(
                f"Maintainability index changed {float(before_mi):.1f} -> "
                f"{float(after_mi):.1f} (delta={delta:+.1f})."
            ),
            metadata={
                "before_mi": float(before_mi),
                "after_mi": float(after_mi),
                "delta": round(delta, 4),
            },
        )


class CoverageDeltaEval(BaseTierEval):
    """Score change in test line/branch coverage percentage (0-100 or 0-1)."""

    name = "coverage_delta"
    required_keys = ["before_coverage", "after_coverage"]
    output_type = "score"
    tier = "tier08"

    def _compute(
        self,
        before_coverage: float | None = None,
        after_coverage: float | None = None,
        **kwargs: Any,
    ) -> EvalResult:
        _ = kwargs
        if before_coverage is None or after_coverage is None:
            return self._skipped("No coverage before and after provided.")
        b = float(before_coverage)
        a = float(after_coverage)
        if b > 1.0 or a > 1.0:
            b /= 100.0
            a /= 100.0
        delta = a - b
        score = clamp01(0.5 + 0.5 * delta)
        return EvalResult(
            eval_name=self.name,
            score=round(score, 4),
            reason=f"Coverage changed {b:.1%} -> {a:.1%} (delta={delta:+.1%}).",
            metadata={"before": round(b, 4), "after": round(a, 4), "delta": round(delta, 4)},
        )
