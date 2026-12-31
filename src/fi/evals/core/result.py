"""
Unified result types for all evaluations.

EvalResult is the ONE result type returned by evaluate() and all engines.
BatchResult wraps multiple EvalResults when running several evals at once.
"""

import copyreg
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional
from weakref import WeakValueDictionary

from ..llm.usage import aggregate_usage

# Results whose verdict the score cutoff made, by id(). The mark is kept here because
# an attribute or a slot of the result would show in saved data and limit its subclasses.
_BY_CUTOFF: "WeakValueDictionary[int, EvalResult]" = WeakValueDictionary()


@dataclass
class EvalResult:
    """The unified result type returned by evaluate() and all engines."""

    eval_name: str
    score: Optional[float] = None
    passed: Optional[bool] = None
    reason: str = ""
    latency_ms: float = 0.0
    status: str = "completed"
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    usage: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        # Auto-derive passed from score if not explicitly set. dataclasses.replace()
        # sets the verdict of the original, unless it is called with passed=None.
        if self.passed is None and self.score is not None:
            self.passed = self.score >= 0.5
            self._by_cutoff = True

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "passed":
            self._by_cutoff = False
        super().__setattr__(name, value)

    @property
    def _by_cutoff(self) -> bool:
        return _BY_CUTOFF.get(id(self)) is self

    @_by_cutoff.setter
    def _by_cutoff(self, value: bool) -> None:
        if value:
            _BY_CUTOFF[id(self)] = self
        else:
            _BY_CUTOFF.pop(id(self), None)

    @property
    def explicit_passed(self) -> Optional[bool]:
        """Verdict supplied by the evaluator, before the default score cutoff."""
        return None if self._by_cutoff else self.passed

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


def _reduce_result(result: EvalResult) -> tuple:
    """Let pickle and copy carry the cutoff mark next to the fields."""
    make, args, state, *items = result.__reduce_ex__(2)
    if result._by_cutoff:
        state = (state, {"_by_cutoff": True})
    return (make, args, state, *items)


# Not a method of the result: a subclass keeps the default protocol, and libraries such
# as jsonpickle, which look for one on the class, keep writing the plain fields.
copyreg.pickle(EvalResult, _reduce_result)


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
