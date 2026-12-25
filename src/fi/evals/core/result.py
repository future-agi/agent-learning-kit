"""
Unified result types for all evaluations.

EvalResult is the ONE result type returned by evaluate() and all engines.
BatchResult wraps multiple EvalResults when running several evals at once.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from ..llm.usage import aggregate_usage


_UNSET: Any = object()


@dataclass(init=False)
class EvalResult:
    """The unified result type returned by evaluate() and all engines."""

    # Positional matches follow the public constructor, not the internal verdict fields.
    __match_args__ = ("eval_name", "score", "passed", "reason", "latency_ms", "status", "error", "metadata")

    eval_name: str
    score: Optional[float] = None
    _passed: Optional[bool] = field(init=False)
    reason: str = ""
    latency_ms: float = 0.0
    status: str = "completed"
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    usage: Optional[Dict[str, Any]] = None
    # replace() forwards init fields: copy the input verdict, not the derived cutoff.
    _explicit_passed: Optional[bool] = field(default=None, kw_only=True, repr=False, compare=False)

    def __init__(
        self,
        eval_name: str,
        score: Optional[float] = None,
        passed: Optional[bool] = _UNSET,
        reason: str = "",
        latency_ms: float = 0.0,
        status: str = "completed",
        error: Optional[str] = None,
        metadata: Dict[str, Any] = _UNSET,
        usage: Optional[Dict[str, Any]] = None,
        *,
        _explicit_passed: Optional[bool] = None,
    ) -> None:
        self.eval_name = eval_name
        self.score = score
        self.reason = reason
        self.latency_ms = latency_ms
        self.status = status
        self.error = error
        self.metadata = {} if metadata is _UNSET else metadata
        self.usage = usage
        # An explicit replace(..., passed=...) wins over the forwarded input,
        # including passed=None to go back to deriving the verdict from the score.
        self.passed = _explicit_passed if passed is _UNSET else passed
        if self.passed is None and score is not None:
            self._passed = score >= 0.5

    @property
    def passed(self) -> Optional[bool]:
        return self._passed

    @passed.setter
    def passed(self, value: Optional[bool]) -> None:
        self._explicit_passed = self._passed = value

    @property
    def explicit_passed(self) -> Optional[bool]:
        """Verdict supplied by the evaluator, before the default score cutoff."""
        return self._explicit_passed

    def to_dict(self) -> Dict[str, Any]:
        """Serialize result to a dictionary, preserving usage when present."""
        data: Dict[str, Any] = {
            "eval_name": self.eval_name,
            "score": self.score,
            "passed": self.passed,
            "reason": self.reason,
            "latency_ms": self.latency_ms,
            "status": self.status,
            "error": self.error,
            "metadata": dict(self.metadata),
        }
        if self.usage is not None:
            data["usage"] = dict(self.usage)
        return data


@dataclass
class BatchResult:
    """Returned when multiple evals are run via evaluate()."""

    results: List[EvalResult] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        if not self.results:
            return 0.0
        completed = sum(1 for r in self.results if r.status == "completed")
        return completed / len(self.results)

    @property
    def usage(self) -> Optional[Dict[str, Any]]:
        """Aggregated token usage across results that recorded provider usage."""
        return aggregate_usage(getattr(r, "usage", None) for r in self.results)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize batch results and any aggregated usage."""
        data: Dict[str, Any] = {
            "results": [r.to_dict() for r in self.results],
            "success_rate": self.success_rate,
        }
        batch_usage = self.usage
        if batch_usage is not None:
            data["usage"] = batch_usage
        return data

    def get(self, name: str) -> Optional[EvalResult]:
        """Get result by eval name."""
        for r in self.results:
            if r.eval_name == name:
                return r
        return None

    def __iter__(self) -> Iterator[EvalResult]:
        return iter(self.results)

    def __len__(self) -> int:
        return len(self.results)
