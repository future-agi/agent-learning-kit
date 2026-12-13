"""
evaluate() — the unified entrypoint for all evaluations.

Usage:
    from fi.evals import evaluate

    # Local metric (auto-detected)
    result = evaluate("contains", output="hello world", keyword="hello")

    # Cloud template (turing model → auto-routes to Turing)
    result = evaluate("toxicity", output="hello world", model="turing_flash")

    # Custom prompt on any LLM (use engine="llm", not "turing")
    result = evaluate(
        prompt="Rate the clarity of: {output}",
        output="ML is a subset of AI.",
        engine="llm",
        model="gemini/gemini-2.0-flash",
    )

    # LLM-augmented: local heuristic first, then LLM refines
    result = evaluate(
        "faithfulness",
        output="The capital of France is Paris.",
        context="Paris is the capital of France.",
        model="gemini/gemini-2.5-flash",
        augment=True,
    )

    # Multiple evals
    results = evaluate(
        ["toxicity", "factual_accuracy"],
        output="Paris is the capital of France",
        model="turing_flash",
    )
"""

import warnings
from typing import Any, Dict, List, Optional, Union

from .registry import resolve_engine as _resolve_engine, is_turing_model
from .result import BatchResult, EvalResult
from .engines import LocalEngine, TuringEngine, LLMEngine, Engine


def evaluate(
    eval_name: Optional[Union[str, List[str]]] = None,
    *,
    prompt: Optional[str] = None,
    engine: Optional[str] = None,
    model: Optional[str] = None,
    augment: Optional[bool] = None,
    config: Optional[Dict[str, Any]] = None,
    feedback_store: Optional[Any] = None,
    generate_prompt: bool = False,
    strict: bool = False,
    # Turing credentials (optional overrides)
    fi_api_key: Optional[str] = None,
    fi_secret_key: Optional[str] = None,
    fi_base_url: Optional[str] = None,
    **inputs,
) -> Union[EvalResult, BatchResult]:
    """Run one or more evaluations with automatic engine routing.

    Args:
        eval_name: Metric/template name or list of names. Can be None when
                   using a custom prompt.
        prompt: Custom evaluation prompt with {output}/{context}/{input}
                placeholders. Requires explicit engine or a model hint.
                Note: custom prompts only work with engine='llm'.
        engine: Force a specific engine — "local", "turing", or "llm".
        model: Model to use. Turing models (e.g. "turing_flash") auto-route
               to the Turing engine. Other model strings (e.g.
               "gemini/gemini-2.0-flash") auto-route to the LLM engine.
        augment: When True, run the local heuristic first, then pass its
                 scores + reasoning to the LLM (specified by model=) for
                 refinement. Requires model= and a metric that supports
                 LLM augmentation (supports_llm_judge = True).
        config: Optional metric/judge config dict.
        feedback_store: Optional FeedbackStore for retrieving few-shot
                       examples from developer feedback. When provided with
                       augment=True, similar past feedback is injected into
                       the LLM judge prompt.
        generate_prompt: When True, treat `prompt` as a short description
                        and auto-generate detailed grading criteria via LLM.
                        Requires model= and prompt=.
        fi_api_key: Override FI_API_KEY for Turing engine.
        fi_secret_key: Override FI_SECRET_KEY for Turing engine.
        fi_base_url: Override FI_BASE_URL for Turing engine.
        **inputs: Evaluation inputs (output, context, input, keyword, …).

    Returns:
        EvalResult for a single eval, BatchResult for multiple.
    """
    # --- Batch case: list of eval names --------------------------------
    if isinstance(eval_name, list):
        results = []
        for name in eval_name:
            r = evaluate(
                name,
                prompt=prompt,
                engine=engine,
                model=model,
                augment=augment,
                config=config,
                feedback_store=feedback_store,
                generate_prompt=generate_prompt,
                strict=strict,
                fi_api_key=fi_api_key,
                fi_secret_key=fi_secret_key,
                fi_base_url=fi_base_url,
                **inputs,
            )
            results.append(r)
        return BatchResult(results=results)

    # --- Single eval ---------------------------------------------------
    # Auto-generate grading criteria from a short description
    if generate_prompt and prompt:
        if not model:
            raise ValueError(
                "generate_prompt=True requires a model= parameter "
                "(e.g. model='gemini/gemini-2.5-flash')."
            )
        from .prompt_generator import generate_grading_criteria
        prompt = generate_grading_criteria(prompt, model, inputs)

    # Custom prompt with no eval_name
    effective_name = eval_name or "custom_prompt"

    # When augment=True, force local engine for initial run — model is for LLM step
    resolved_engine = _resolve_engine(
        eval_name,
        model=None if augment else model,
        prompt=prompt,
        engine=engine,
    )

    if resolved_engine is None:
        raise ValueError(
            f"Cannot auto-detect engine for '{eval_name}'. "
            "Specify engine='local', engine='turing', or engine='llm', "
            "or provide a model (turing models → turing, others → llm)."
        )

    eng = _get_engine(
        resolved_engine,
        fi_api_key=fi_api_key,
        fi_secret_key=fi_secret_key,
        fi_base_url=fi_base_url,
    )

    # Run with OTEL span if tracing is enabled
    result = _run_with_tracing(
        eng, effective_name, inputs,
        model=model, prompt=prompt, config=config,
        engine_type=resolved_engine,
    )

    # LLM augmentation: only when explicitly requested via augment=True
    if augment:
        result = _augment_with_llm(
            result,
            effective_name=effective_name,
            inputs=inputs,
            model=model,
            resolved_engine=resolved_engine,
            feedback_store=feedback_store,
        )

    if strict and result.status == "failed":
        raise RuntimeError(result.error or result.reason or f"Evaluation {effective_name!r} failed")

    return result


_ENGINE_FACTORIES = {
    "local": lambda **_: LocalEngine(),
    "turing": lambda **kw: TuringEngine(
        fi_api_key=kw.get("fi_api_key"),
        fi_secret_key=kw.get("fi_secret_key"),
        fi_base_url=kw.get("fi_base_url"),
    ),
    "llm": lambda **_: LLMEngine(),
}


def _get_engine(
    engine_type: str,
    *,
    fi_api_key: Optional[str] = None,
    fi_secret_key: Optional[str] = None,
    fi_base_url: Optional[str] = None,
) -> Engine:
    factory = _ENGINE_FACTORIES.get(engine_type.lower())
    if factory is None:
        raise ValueError(
            f"Unknown engine: '{engine_type}'. "
            f"Use one of: {', '.join(sorted(_ENGINE_FACTORIES))}."
        )
    return factory(fi_api_key=fi_api_key, fi_secret_key=fi_secret_key, fi_base_url=fi_base_url)


def _run_with_tracing(
    eng: Engine,
    eval_name: str,
    inputs: Dict[str, Any],
    *,
    model: Optional[str] = None,
    prompt: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    engine_type: str = "",
) -> EvalResult:
    """Run an engine with optional OTEL tracing."""
    try:
        from fi.evals.otel.enrichment import (
            is_auto_enrichment_enabled,
            create_evaluation_span,
            enrich_span_with_evaluation,
        )
        if not is_auto_enrichment_enabled():
            raise ImportError  # fall through to untraced path

        with create_evaluation_span(eval_name) as span:
            result = eng.run(eval_name, inputs, model=model, prompt=prompt, config=config)
            # Enrich the span with the result
            if hasattr(span, "set_attribute"):
                span.set_attribute("gen_ai.span.kind", "EVALUATOR")
                span.set_attribute("gen_ai.evaluation.name", eval_name)
            enrich_span_with_evaluation(
                metric_name=result.eval_name,
                score=result.score if result.score is not None else 0.0,
                reason=result.reason,
                latency_ms=result.latency_ms,
                span=span if hasattr(span, "set_attribute") else None,
            )
            return result
    except ImportError:
        pass

    return eng.run(eval_name, inputs, model=model, prompt=prompt, config=config)


def _augment_with_llm(
    result: EvalResult,
    *,
    effective_name: str,
    inputs: Dict[str, Any],
    model: Optional[str],
    resolved_engine: str,
    feedback_store: Optional[Any] = None,
) -> EvalResult:
    """Augment a local heuristic result with LLM judgment.

    Called only when augment=True. Validates preconditions and raises
    clear errors instead of silently skipping.
    """
    if not model:
        raise ValueError(
            "augment=True requires a model= parameter "
            "(e.g. model='gemini/gemini-2.5-flash')."
        )
    if is_turing_model(model):
        raise ValueError(
            f"augment=True is not compatible with Turing models (got '{model}'). "
            "Use a LiteLLM model string like 'gemini/gemini-2.5-flash'."
        )
    if resolved_engine != "local":
        raise ValueError(
            f"augment=True only works with local metrics, but engine resolved "
            f"to '{resolved_engine}'. Remove engine= or set engine='local'."
        )

    from ..local.registry import get_registry
    metric_cls = get_registry().get(effective_name)

    if metric_cls is None or not getattr(metric_cls, "supports_llm_judge", False):
        raise ValueError(
            f"Metric '{effective_name}' does not support LLM augmentation "
            f"(supports_llm_judge is False). Only judgment metrics like "
            f"faithfulness, hallucination_score, task_completion, etc. can be augmented."
        )

    if result.status != "completed":
        result.metadata["engine"] = "local"
        return result

    description = getattr(metric_cls, "judge_description", "") or ""

    from .judge_prompt import build_judge_prompt
    judge_prompt = build_judge_prompt(effective_name, description, inputs, result)

    # Retrieve feedback-based few-shot examples if available
    llm_config = None
    try:
        from ..feedback.hooks import retrieve_feedback_config
        llm_config = retrieve_feedback_config(
            metric_name=effective_name,
            inputs=inputs,
            store=feedback_store,
        )
    except ImportError:
        pass  # feedback module not installed / not configured

    llm_eng = LLMEngine()
    try:
        augmented = llm_eng.run(
            effective_name, inputs,
            model=model, prompt=judge_prompt, config=llm_config,
        )
        augmented.metadata["engine"] = "local+llm"
        if llm_config and llm_config.get("few_shot_examples"):
            augmented.metadata["feedback_examples_used"] = len(llm_config["few_shot_examples"])
        return augmented
    except Exception as exc:
        warnings.warn(
            f"LLM augmentation failed for '{effective_name}', "
            f"falling back to local heuristic result: {exc}",
            RuntimeWarning,
            stacklevel=3,
        )
        result.metadata["engine"] = "local"
        result.metadata["augment_error"] = str(exc)
        return result
