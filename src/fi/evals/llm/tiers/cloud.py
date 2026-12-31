"""Run an Agent tier evaluation on its hosted evaluation template."""

from __future__ import annotations

import ast
import json
import time
import warnings
from collections.abc import Mapping
from typing import Any

from fi._alk_internal.utils.routes import Routes

from ...core.cloud_registry import load_registry
from ...core.engines import TuringEngine, _extract_result
from ...core.evaluate import _run_with_tracing
from ...core.registry import Turing
from ...core.result import EvalResult

DEFAULT_MODEL = Turing.FLASH.value


class TemplateEngine(TuringEngine):
    """Turing engine for inputs that already use the template's own names.

    Sends each input under the name it was given. It never fills one input from
    another, as the general engine does for ``input`` and ``output``.
    """

    def run(
        self,
        eval_name: str,
        inputs: dict[str, Any],
        *,
        model: str | None = None,
        prompt: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> EvalResult:
        _ = prompt, config
        start = time.perf_counter()
        evaluator = self._get_evaluator()
        base_url = evaluator._base_url
        account = (base_url, evaluator._fi_api_key, evaluator._fi_secret_key)
        templates = load_registry(*account)
        if templates and eval_name not in templates:
            templates = load_registry(*account, force_refresh=True)
        # An empty list means it could not be read: send the request and let the server answer.
        if templates and eval_name not in templates:
            message = (
                f"Evaluation template '{eval_name}' is not available on {base_url}. "
                "EvalTemplateManager().list_templates() lists the available templates."
            )
            return EvalResult(eval_name=eval_name, status="failed", reason=message, error=message)

        template_config = (templates.get(eval_name) or {}).get("config") or {}
        batch = evaluator.evaluate(
            eval_templates=eval_name,
            inputs=_request_inputs(eval_name, inputs, template_config.get("required_keys") or []),
            model_name=model,
            skip_input_mapping=True,
        )
        scored_choice = None
        row = batch.eval_results[0] if batch.eval_results else None
        if row is not None and (scored_choice := _scored_choice(row.output)):
            row = row.model_copy(update={"output": scored_choice["score"]})
            batch = batch.model_copy(update={"eval_results": [row]})
        result = _extract_result(
            eval_name,
            batch,
            (time.perf_counter() - start) * 1000,
            endpoint=f"{base_url.rstrip('/')}/{Routes.evaluatev2.value}",
        )
        if scored_choice:
            result.metadata["choice"] = scored_choice.get("choice", scored_choice.get("choices"))
        return result


def _scored_choice(output: Any) -> Mapping[str, Any] | None:
    """Read the answer of a template with scored choices: ``{"score": 0.5, "choice": "..."}``.

    A finished async evaluation returns it as the text of a Python dict.
    """
    if isinstance(output, str) and output.startswith("{"):
        try:
            output = ast.literal_eval(output)
        except (ValueError, SyntaxError):
            return None
    return output if isinstance(output, Mapping) and "score" in output else None


def _request_inputs(
    eval_name: str, inputs: Mapping[str, Any], accepted: list[str]
) -> dict[str, Any]:
    """Keep the inputs the template reads, in its order; warn about the others."""
    given = {key: value for key, value in inputs.items() if value is not None}
    if accepted:
        unread = sorted(set(given) - set(accepted))
        if unread:
            warnings.warn(
                f"Evaluation template '{eval_name}' does not read {', '.join(unread)}; "
                f"it reads {', '.join(accepted)}.",
                UserWarning,
                stacklevel=2,
            )
        given = {key: given[key] for key in accepted if key in given}
    # The server runs one evaluation per item when the first input is a list.
    first = next(iter(given), None)
    if first is not None and isinstance(given[first], list):
        given[first] = json.dumps(given[first])
    return given


def run_template(
    template: str,
    inputs: dict[str, Any],
    *,
    model: str | None = None,
    strict: bool = False,
    fi_api_key: str | None = None,
    fi_secret_key: str | None = None,
    fi_base_url: str | None = None,
) -> EvalResult:
    """Run one evaluation on a hosted template and wait for its result.

    A request that is refused, or a template that does not exist, gives a result
    with status ``failed``; with ``strict`` it raises ``RuntimeError``.
    """
    engine = TemplateEngine(
        fi_api_key=fi_api_key, fi_secret_key=fi_secret_key, fi_base_url=fi_base_url
    )
    result = _run_with_tracing(
        engine, template, inputs, model=model or DEFAULT_MODEL, engine_type="turing"
    )
    if strict and result.status == "failed":
        raise RuntimeError(result.error or result.reason)
    return result
