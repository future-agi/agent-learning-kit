"""
Unified result types for all evaluations.

EvalResult is the ONE result type returned by evaluate() and all engines.
BatchResult wraps multiple EvalResults when running several evals at once.
"""

from dataclasses import InitVar, dataclass, field
from typing import Any, Dict, Iterator, List, Optional

from ..llm.usage import aggregate_usage


class _VerdictSource:
    """Marks for where a verdict came from. As slots they stay out of vars() and asdict()."""

    __slots__ = ("_by_cutoff", "_copied_verdict")


@dataclass
class EvalResult(_VerdictSource):
    """The unified result type returned by evaluate() and all engines."""

    # Not a field of the result: replace() reads it here and hands it to the copy.
    # It has to stand before ``passed``, see __new__.
    _explicit_passed: InitVar[Optional[bool]] = field(
        default=property(lambda self: self.explicit_passed), kw_only=True
    )
    eval_name: str
    score: Optional[float] = None
    passed: Optional[bool] = None
    reason: str = ""
    latency_ms: float = 0.0
    status: str = "completed"
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    usage: Optional[Dict[str, Any]] = None

    def __new__(cls, *args: Any, **kwargs: Any) -> "EvalResult":
        self = super().__new__(cls)
        # replace() names the changed fields first and then the others in field order.
        # A ``passed`` after ``_explicit_passed`` is therefore the old verdict, not a new one.
        names = list(kwargs)
        self._copied_verdict = ()
        if "_explicit_passed" in names and "passed" in names[names.index("_explicit_passed"):]:
            self._copied_verdict = (kwargs["_explicit_passed"],)
        return self

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        own = cls.__dict__.get("__post_init__")
        if own is not None:
            # dataclass hands ``_explicit_passed`` to __post_init__ as the first argument.
            # A class built on the result does not have to know about it.
            def __post_init__(self: Any, *init_vars: Any) -> None:
                own(self, *init_vars[1:])

            cls.__post_init__ = __post_init__

    def __post_init__(self, _explicit_passed: Any = None) -> None:
        if self._copied_verdict:
            self.passed = self._copied_verdict[0]
        # Auto-derive passed from score if not explicitly set
        if self.passed is None and self.score is not None:
            self.passed = self.score >= 0.5
            self._by_cutoff = True

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "passed":
            self._by_cutoff = False
        super().__setattr__(name, value)

    def __getstate__(self) -> tuple:
        # Pickle protocols 0 and 1 refuse slots without this method.
        return self.__dict__, {"_by_cutoff": getattr(self, "_by_cutoff", False)}

    @property
    def explicit_passed(self) -> Optional[bool]:
        """Verdict supplied by the evaluator, before the default score cutoff."""
        # The mark is missing on a result that an older version saved with pickle.
        return None if getattr(self, "_by_cutoff", False) else self.passed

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
