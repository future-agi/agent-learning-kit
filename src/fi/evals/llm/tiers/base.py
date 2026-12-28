"""Base class for backend-delegated Agent LLM tier evaluations."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any, ClassVar, Optional, TypedDict

from ...core.result import EvalResult

BackendCaller = Callable[[str, dict[str, Any]], Mapping[str, Any] | EvalResult]


class AgentEvalKwargs(TypedDict, total=False):
    """Common keyword arguments accepted by Agent tier evaluations."""

    input: Any
    output: Any
    expected: Any
    context: Any
    transcript: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    trace: Any
    metadata: dict[str, Any]


def _default_backend_caller(template_id: str, payload: dict[str, Any]) -> EvalResult:
    from ...core.evaluate import evaluate as core_evaluate

    result = core_evaluate(template_id, **payload)
    if isinstance(result, EvalResult):
        return result
    return EvalResult(
        eval_name=template_id,
        score=getattr(result, "score", None),
        passed=getattr(result, "passed", None),
        reason=str(getattr(result, "reason", "") or ""),
        metadata=dict(getattr(result, "metadata", None) or {}),
    )


class BaseAgentTierEval:
    """Base evaluator for backend-hosted Agent LLM tier evaluations.

    Subclasses declare ``name``, ``backend_id``, ``required_keys``, ``output_type``,
    and ``tier``, and delegate execution to the configured backend caller (defaulting
    to ``fi.evals.core.evaluate``).
    """

    name: ClassVar[str] = ""
    backend_id: ClassVar[str] = ""
    required_keys: ClassVar[list[str]] = []
    output_type: ClassVar[str] = "score"
    tier: ClassVar[str] = ""

    def __init__(
        self,
        *,
        backend_caller: Optional[BackendCaller] = None,
        config: Optional[dict[str, Any]] = None,
    ) -> None:
        self._backend_caller: BackendCaller = backend_caller or _default_backend_caller
        self.config: dict[str, Any] = dict(config or {})

    @property
    def metric_name(self) -> str:
        return self.name

    def _validate_required_keys(self, payload: Mapping[str, Any]) -> list[str]:
        return [key for key in self.required_keys if key not in payload or payload[key] is None]

    def _call_backend(self, **kwargs: Any) -> EvalResult:
        start = time.perf_counter()
        missing = self._validate_required_keys(kwargs)
        if missing:
            raise ValueError(
                f"{self.__class__.__name__} missing required keys: {', '.join(missing)}"
            )
        template_id = self.backend_id or self.name
        payload = {**self.config, **kwargs}
        raw = self._backend_caller(template_id, payload)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        if isinstance(raw, EvalResult):
            if not raw.eval_name:
                raw.eval_name = self.name
            if raw.latency_ms == 0.0:
                raw.latency_ms = round(elapsed_ms, 3)
            return raw
        if isinstance(raw, Mapping):
            raw_score = raw.get("score")
            score = float(raw_score) if raw_score is not None else None
            passed = raw.get("passed")
            return EvalResult(
                eval_name=self.name,
                score=score,
                passed=passed if isinstance(passed, bool) else None,
                reason=str(raw.get("reason") or ""),
                latency_ms=round(elapsed_ms, 3),
                status=str(raw.get("status") or "completed"),
                error=raw.get("error"),
                metadata=dict(raw.get("metadata") or {}),
            )
        raise TypeError(
            f"Backend caller for {template_id!r} returned unsupported type {type(raw).__name__}"
        )

    def evaluate(self, **kwargs: Any) -> EvalResult:
        """Evaluate the agent payload via the backend template."""
        return self._call_backend(**kwargs)
