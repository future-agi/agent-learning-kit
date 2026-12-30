"""Base class for pure-Python local tier code evaluations."""

from __future__ import annotations

import math
import time
from abc import abstractmethod
from collections.abc import Iterable, Mapping
from typing import Any, Dict, List, Optional, Union, overload

from pydantic import ConfigDict

from ...core.result import EvalResult
from ...types import BaseMetricInput, BatchRunResult
from ..base_metric import BaseMetric


class TierEvalInput(BaseMetricInput):
    """Flexible validated input container for local tier code evaluations."""

    model_config = ConfigDict(extra="allow")


def clamp01(value: float) -> float:
    """Clamp a float to ``[0.0, 1.0]``, mapping NaN/-inf to 0.0 and +inf to 1.0."""
    num = float(value)
    if math.isnan(num):
        return 0.0
    if math.isinf(num):
        return 1.0 if num > 0.0 else 0.0
    return max(0.0, min(1.0, num))


def has_any_key(rows: Iterable[Mapping[str, Any]], *keys: str) -> bool:
    """Whether any row holds a value for one of ``keys``."""
    return any(row.get(key) is not None for row in rows for key in keys)


class BaseTierEval(BaseMetric[TierEvalInput]):
    """Pure-Python local Code evaluator compatible with both ``BaseMetric`` and direct calls.

    Supports both:
    - Direct single evaluation: ``eval_inst.evaluate(trajectory=[...], ground_truth={...})``
      returning ``fi.evals.core.result.EvalResult``.
    - Batch ``BaseMetric`` evaluation: ``eval_inst.evaluate([{...}, {...}])``
      returning ``fi.evals.types.BatchRunResult``.

    Inputs that hold nothing to measure give status ``skipped`` and no score.
    """

    name: str = ""
    required_keys: List[str] = []
    output_type: str = "score"
    tier: str = ""

    @property
    def metric_name(self) -> str:
        return self.name

    @abstractmethod
    def _compute(self, **kwargs: Any) -> EvalResult:
        """Compute the metric for a single set of keyword arguments."""
        raise NotImplementedError

    def _skipped(self, reason: str) -> EvalResult:
        """The result for inputs that hold nothing to measure: no score and no verdict."""
        return EvalResult(eval_name=self.name, reason=reason, status="skipped")

    def compute_one(self, inputs: TierEvalInput) -> Dict[str, Any]:
        payload = inputs.model_dump()
        res = self._compute(**payload)
        return {
            "output": res.score,
            "reason": res.reason,
            "status": res.status,
            "error": res.error,
        }

    @overload
    def evaluate(
        self, inputs: List[Union[TierEvalInput, Dict[str, Any]]]
    ) -> BatchRunResult: ...

    @overload
    def evaluate(self, inputs: None = None, **kwargs: Any) -> EvalResult: ...

    def evaluate(
        self,
        inputs: Optional[Union[List[Any], Dict[str, Any]]] = None,
        **kwargs: Any,
    ) -> Union[BatchRunResult, EvalResult]:
        if isinstance(inputs, list):
            return super().evaluate(inputs)
        merged: Dict[str, Any] = {}
        if isinstance(inputs, dict):
            merged.update(inputs)
        elif isinstance(inputs, TierEvalInput):
            merged.update(inputs.model_dump())
        merged.update(kwargs)

        start = time.perf_counter()
        result = self._compute(**merged)
        result.latency_ms = (time.perf_counter() - start) * 1000.0
        if not result.eval_name:
            result.eval_name = self.name
        return result
