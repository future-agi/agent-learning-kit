"""Normalized LLM token usage and cost extraction helpers."""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Mapping
from typing import Any

logger = logging.getLogger(__name__)


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    return None


def _read_field(obj: Any, *names: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return None
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return None


def _extract_cost(
    response: Any,
    usage: Any,
    *,
    model: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
) -> float | None:
    for source in (usage, response):
        explicit = _as_float(
            _read_field(source, "cost_usd", "response_cost", "cost", "total_cost")
        )
        if explicit is not None:
            return explicit

    hidden = getattr(response, "_hidden_params", None)
    if isinstance(hidden, Mapping):
        hidden_cost = _as_float(hidden.get("response_cost"))
        if hidden_cost is not None:
            return hidden_cost

    try:
        import litellm
    except ImportError:
        return None

    was_suppressed = getattr(litellm, "suppress_debug_info", False)
    litellm.suppress_debug_info = True
    try:
        try:
            computed = litellm.completion_cost(completion_response=response)
            cost_val = _as_float(computed)
            if cost_val is not None:
                return cost_val
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            logger.debug("litellm.completion_cost unavailable: %s", exc)
        except Exception as exc:  # noqa: BLE001 — litellm maps unknown models to provider errors
            logger.debug("litellm.completion_cost failed: %s", exc)

        if model and (prompt_tokens is not None or completion_tokens is not None):
            try:
                p_cost, c_cost = litellm.cost_per_token(
                    model=model,
                    prompt_tokens=prompt_tokens or 0,
                    completion_tokens=completion_tokens or 0,
                )
                total = _as_float((p_cost or 0.0) + (c_cost or 0.0))
                if total is not None:
                    return total
            except Exception as exc:  # noqa: BLE001 — unmapped model pricing stays unavailable
                logger.debug("litellm.cost_per_token unavailable: %s", exc)
    finally:
        litellm.suppress_debug_info = was_suppressed
    return None


def extract_response_usage(
    response: Any,
    *,
    model: str | None = None,
) -> dict[str, Any] | None:
    """Extract normalized token usage, model, and known/unavailable cost.

    Returns ``None`` when the response carries neither token counts nor cost.
    Unknown cost is preserved as ``cost_usd=None`` with ``cost_known=False``
    and ``cost_status="unavailable"`` (distinct from a genuine ``0.0`` cost).
    """
    if response is None:
        return None

    resolved_model = _read_field(response, "model") or model
    resolved_model_str = str(resolved_model) if resolved_model else None
    usage_obj = _read_field(response, "usage")

    prompt_tokens = _as_int(
        _read_field(
            usage_obj,
            "prompt_tokens",
            "input_tokens",
            "promptTokens",
            "num_input_tokens",
        )
    )
    completion_tokens = _as_int(
        _read_field(
            usage_obj,
            "completion_tokens",
            "output_tokens",
            "completionTokens",
            "num_output_tokens",
        )
    )
    total_tokens = _as_int(
        _read_field(usage_obj, "total_tokens", "totalTokens")
    )
    if (
        total_tokens is None
        and prompt_tokens is not None
        and completion_tokens is not None
    ):
        total_tokens = prompt_tokens + completion_tokens

    cost_usd = _extract_cost(
        response,
        usage_obj,
        model=resolved_model_str,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )
    if (
        prompt_tokens is None
        and completion_tokens is None
        and total_tokens is None
        and cost_usd is None
    ):
        return None

    payload: dict[str, Any] = {}
    if resolved_model_str:
        payload["model"] = resolved_model_str
    if prompt_tokens is not None:
        payload["prompt_tokens"] = prompt_tokens
    if completion_tokens is not None:
        payload["completion_tokens"] = completion_tokens
    if total_tokens is not None:
        payload["total_tokens"] = total_tokens
    payload["cost_usd"] = cost_usd
    payload["cost_known"] = cost_usd is not None
    payload["cost_status"] = "known" if cost_usd is not None else "unavailable"
    return payload


def aggregate_usage(
    usages: Iterable[Mapping[str, Any] | None],
) -> dict[str, Any] | None:
    """Aggregate normalized usage records across multiple calls or cases."""
    items = [dict(u) for u in usages if isinstance(u, Mapping) and u]
    if not items:
        return None

    prompt_vals = [_as_int(u.get("prompt_tokens")) for u in items]
    completion_vals = [_as_int(u.get("completion_tokens")) for u in items]
    total_vals = [_as_int(u.get("total_tokens")) for u in items]

    prompt_sum = (
        sum(v for v in prompt_vals if v is not None)
        if any(v is not None for v in prompt_vals)
        else None
    )
    completion_sum = (
        sum(v for v in completion_vals if v is not None)
        if any(v is not None for v in completion_vals)
        else None
    )
    total_sum = (
        sum(v for v in total_vals if v is not None)
        if any(v is not None for v in total_vals)
        else None
    )
    if (
        total_sum is None
        and prompt_sum is not None
        and completion_sum is not None
    ):
        total_sum = prompt_sum + completion_sum

    models: list[str] = []
    for u in items:
        m = u.get("model")
        if isinstance(m, str) and m and m not in models:
            models.append(m)

    known_costs = [_as_float(u.get("cost_usd")) for u in items]
    known_only = [c for c in known_costs if c is not None]
    if len(known_only) == len(items):
        cost_usd: float | None = round(sum(known_only), 10)
        cost_known = True
        cost_status = "known"
    elif known_only:
        cost_usd = None
        cost_known = False
        cost_status = "partial"
    else:
        cost_usd = None
        cost_known = False
        cost_status = "unavailable"

    summary: dict[str, Any] = {}
    if len(models) == 1:
        summary["model"] = models[0]
    if models:
        summary["models"] = models
    if prompt_sum is not None:
        summary["prompt_tokens"] = prompt_sum
    if completion_sum is not None:
        summary["completion_tokens"] = completion_sum
    if total_sum is not None:
        summary["total_tokens"] = total_sum
    summary["cost_usd"] = cost_usd
    summary["cost_known"] = cost_known
    summary["cost_status"] = cost_status
    if cost_status == "partial":
        summary["known_cost_usd"] = round(sum(known_only), 10)
    return summary
