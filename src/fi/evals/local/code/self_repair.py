"""Iterative self-repair loop driven by a sandboxed code runner."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence

from .runner import SandboxResult, SandboxedRunner

RepairFn = Callable[[str, str, str], str]


@dataclasses.dataclass(frozen=True)
class SelfRepairResult:
    """Outcome of running iterative self-repair on buggy code."""

    final_code: str
    final_pass_rate: float
    iterations: int
    history: list[float]
    succeeded: bool


def _pass_rate(result: SandboxResult) -> float:
    total = result.tests_passed + result.tests_failed
    if total <= 0:
        return 1.0 if result.all_pass else 0.0
    return max(0.0, min(1.0, result.tests_passed / total))


class SelfRepairLoop:
    """Iteratively test code and ask a repair function/model to fix failures."""

    def __init__(
        self,
        *,
        model: str = "gpt-4",
        max_iterations: int = 3,
        runner: SandboxedRunner | None = None,
        repair_fn: RepairFn | None = None,
    ) -> None:
        self.model = model
        self.max_iterations = max(1, int(max_iterations))
        self.runner = runner or SandboxedRunner()
        self._repair_fn = repair_fn

    def run(
        self,
        code: str,
        test_cases: str | Sequence[str],
    ) -> SelfRepairResult:
        """Execute up to ``max_iterations`` repair rounds, stopping early on full pass."""
        current = code
        history: list[float] = []
        iterations = 0
        last_result: SandboxResult | None = None

        for step in range(1, self.max_iterations + 1):
            iterations = step
            last_result = self.runner.run_tests(current, test_cases)
            rate = _pass_rate(last_result)
            history.append(round(rate, 4))
            if last_result.all_pass:
                return SelfRepairResult(
                    final_code=current,
                    final_pass_rate=rate,
                    iterations=iterations,
                    history=history,
                    succeeded=True,
                )
            if self._repair_fn is None or step >= self.max_iterations:
                break
            feedback = (last_result.stderr or last_result.stdout or last_result.summary).strip()
            current = self._repair_fn(current, feedback, self.model)

        final_rate = history[-1] if history else 0.0
        return SelfRepairResult(
            final_code=current,
            final_pass_rate=final_rate,
            iterations=iterations,
            history=history,
            succeeded=bool(last_result and last_result.all_pass),
        )
