"""Base class for backend-delegated Agent LLM tier evaluations."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any, ClassVar, Optional, TypedDict

from ...core.registry import resolve_engine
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


_CLOUD_OPTIONS = ("model", "strict", "fi_api_key", "fi_secret_key", "fi_base_url")
# Options of ``fi.evals.evaluate``. ``prompt`` is not one here: templates use it as an input name.
_CALL_OPTIONS = frozenset(
    {*_CLOUD_OPTIONS, "engine", "augment", "config", "feedback_store", "generate_prompt"}
)


def _runs_in_cloud(payload: Mapping[str, Any]) -> bool:
    engine, model = payload.get("engine"), payload.get("model")
    if payload.get("augment"):
        return False
    return not (engine or model) or resolve_engine(engine=engine, model=model).lower() == "turing"


class BaseAgentTierEval:
    """Base evaluator for backend-hosted Agent LLM tier evaluations.

    Runs the hosted template ``backend_id`` with the ``turing_flash`` model, which
    needs Future AGI API keys. Pass ``model`` to use another Turing model, or
    ``engine`` or a non-Turing ``model`` to run it through ``fi.evals.evaluate``
    instead. A template that the platform does not have gives a result with status
    ``failed`` that says so.

    ``required_keys`` and ``optional_keys`` are the template's own input names.
    ``input_aliases`` lists other names a caller can use for one of them.
    """

    name: ClassVar[str] = ""
    backend_id: ClassVar[str] = ""
    required_keys: ClassVar[list[str]] = []
    optional_keys: ClassVar[list[str]] = []
    input_aliases: ClassVar[dict[str, tuple[str, ...]]] = {
        "conversation": ("messages", "transcript")
    }
    output_type: ClassVar[str] = "score"
    tier: ClassVar[str] = ""

    def __init__(
        self,
        *,
        backend_caller: Optional[BackendCaller] = None,
        config: Optional[dict[str, Any]] = None,
    ) -> None:
        self._backend_caller = backend_caller
        self.config: dict[str, Any] = dict(config or {})

    @property
    def metric_name(self) -> str:
        return self.name

    def _validate_required_keys(self, payload: Mapping[str, Any]) -> list[str]:
        return [key for key in self.required_keys if key not in payload or payload[key] is None]

    def _use_template_names(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Rename aliased inputs to the template's own input names."""
        declared = {*self.required_keys, *self.optional_keys}
        renamed = dict(payload)
        for key, aliases in self.input_aliases.items():
            if key not in declared or renamed.get(key) is not None:
                continue
            for alias in aliases:
                if alias not in declared and renamed.get(alias) is not None:
                    renamed[key] = renamed.pop(alias)
                    break
        return renamed

    def _run(self, template_id: str, inputs: dict[str, Any]) -> EvalResult:
        from .cloud import run_template

        return run_template(
            template_id,
            {key: value for key, value in inputs.items() if key not in _CALL_OPTIONS},
            **{key: inputs[key] for key in _CLOUD_OPTIONS if key in inputs},
        )

    def _call_backend(self, **kwargs: Any) -> EvalResult:
        start = time.perf_counter()
        missing = self._validate_required_keys(self._use_template_names(kwargs))
        if missing:
            raise ValueError(
                f"{self.__class__.__name__} missing required keys: {', '.join(missing)}"
            )
        template_id = self.backend_id or self.name
        payload = {**self.config, **kwargs}
        if self._backend_caller is None and not _runs_in_cloud(payload):
            from ...core.evaluate import evaluate as core_evaluate

            raw = core_evaluate(template_id, **payload)
        else:
            run = self._backend_caller or self._run
            raw = run(template_id, self._use_template_names(payload))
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
