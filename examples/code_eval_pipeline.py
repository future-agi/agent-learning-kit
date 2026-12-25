"""Run pure-Python Tier 08 code specialist metrics and local static analysis."""

from __future__ import annotations

from fi.evals import (
    CodeReviewF1Eval,
    CoverageDeltaEval,
    DiffMinimalityEval,
    MaintainabilityIndexDeltaEval,
    RegressionIntroductionRateEval,
    SecurityScanFindingsEval,
    TestPassDeltaEval,
)
from fi.evals.local.code import compute_radon_metrics, parse_ast, run_bandit_scan


def main() -> None:
    candidate_code = (
        "def compute_total(prices: list[float]) -> float:\n"
        "    return sum(p for p in prices if p > 0)\n"
    )
    patch = (
        "@@ -1,2 +1,2 @@\n"
        "-def compute_total(prices): return sum(prices)\n"
        "+def compute_total(prices: list[float]) -> float:\n"
        "+    return sum(p for p in prices if p > 0)\n"
    )

    ast_info = parse_ast(candidate_code, language="python")
    radon_info = compute_radon_metrics(candidate_code)
    bandit_findings = run_bandit_scan(candidate_code, use_cli=False)
    print(
        f"AST valid={ast_info.valid}, functions={ast_info.functions}, "
        f"MI={radon_info.maintainability_index}, findings={len(bandit_findings)}"
    )

    results = [
        DiffMinimalityEval().evaluate(diff=patch, expected_lines=3),
        RegressionIntroductionRateEval().evaluate(
            previously_passing=["test_add", "test_total"],
            now_failing=[],
        ),
        TestPassDeltaEval().evaluate(before_passed=8, after_passed=10, total_tests=10),
        CodeReviewF1Eval().evaluate(
            predicted_findings=[{"file": "billing.py", "line": 2, "category": "validation"}],
            expected_findings=[{"file": "billing.py", "line": 2, "category": "validation"}],
        ),
        SecurityScanFindingsEval().evaluate(
            findings=[{"severity": f.severity} for f in bandit_findings]
        ),
        MaintainabilityIndexDeltaEval().evaluate(
            before_mi=72.0,
            after_mi=radon_info.maintainability_index,
        ),
        CoverageDeltaEval().evaluate(before_coverage=82.0, after_coverage=90.0),
    ]
    for res in results:
        print(f"{res.eval_name}: score={res.score:.3f} ({res.reason})")


if __name__ == "__main__":
    main()
