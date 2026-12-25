"""M4: Backend-delegated code execution Agent evaluations (3 classes)."""

from __future__ import annotations

from typing import Any, TypedDict

from .base import BaseAgentTierEval


class PassAtKAgentKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``PassAtKAgentEval``."""

    samples: Any
    test_cases: Any


class PassAtKAgentEval(BaseAgentTierEval):
    """Evaluate pass@k functional correctness over generated code samples.

    Example:
        >>> from fi.evals import PassAtKAgentEval
        >>> result = PassAtKAgentEval().evaluate(samples=..., test_cases=...)
    """

    name = "pass_at_k"
    backend_id = "pass_at_k"
    required_keys = ["samples", "test_cases"]
    output_type = "score"
    tier = "m4"


class IssueResolutionRateKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``IssueResolutionRateEval``."""

    patch: Any
    repo_ref: Any
    test_spec: Any


class IssueResolutionRateEval(BaseAgentTierEval):
    """Evaluate whether a candidate patch resolves the target issue.

    Example:
        >>> from fi.evals import IssueResolutionRateEval
        >>> result = IssueResolutionRateEval().evaluate(patch=..., repo_ref=..., test_spec=...)
    """

    name = "issue_resolution_rate"
    backend_id = "issue_resolution_rate"
    required_keys = ["patch", "repo_ref", "test_spec"]
    output_type = "pass_fail"
    tier = "m4"


class SelfRepairAccuracyKwargs(TypedDict, total=False):
    """Typed keyword arguments for ``SelfRepairAccuracyEval``."""

    code: Any
    test_cases: Any


class SelfRepairAccuracyEval(BaseAgentTierEval):
    """Measure iterative self-repair pass rate on failing test cases.

    Example:
        >>> from fi.evals import SelfRepairAccuracyEval
        >>> result = SelfRepairAccuracyEval().evaluate(code=..., test_cases=...)
    """

    name = "self_repair_accuracy"
    backend_id = "self_repair_accuracy"
    required_keys = ["code", "test_cases"]
    output_type = "score"
    tier = "m4"


__all__ = [
    "PassAtKAgentKwargs",
    "PassAtKAgentEval",
    "IssueResolutionRateKwargs",
    "IssueResolutionRateEval",
    "SelfRepairAccuracyKwargs",
    "SelfRepairAccuracyEval",
]
