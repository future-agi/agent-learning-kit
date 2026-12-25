"""Runtime hook for LangChain ``init_chat_model()`` behind an OpenAI-compatible gateway.

When ALK supplies a target model routed through an OpenAI-compatible gateway (e.g. LiteLLM
with ``MODEL=vertex_ai/gemini-3.7-flash`` alongside ``OPENAI_BASE_URL``), LangChain's
``init_chat_model`` raises ``ValueError: Unsupported provider='vertex_ai'`` (when the caller
splits ``provider, model = name.split("/", 1)``) or ``ValueError: Unable to infer model
provider`` (when the caller passes ``"vertex_ai/..."`` with ``model_provider=None``).

This module is copied beside ``sitecustomize.py`` into the agent's world directory and must
stay stdlib-only.  It rewrites ``vertex_ai`` / ``vertex_ai_global`` routes to
``model_provider="openai"`` while preserving the full ``<prefix>/<model>`` selector so the
OpenAI-compatible gateway receives the exact model route.  It only activates when
``OPENAI_BASE_URL`` or ``OPENAI_API_BASE`` is configured in the environment and the caller
did not explicitly pass its own ``base_url`` / ``openai_api_base`` / ``api_base``.
"""

from __future__ import annotations

import functools
import os
from typing import Any

_UNSUPPORTED_GATEWAY_PROVIDERS = frozenset({"vertex_ai", "vertex_ai_global"})
_PATCHED_ATTR = "_alk_langchain_gateway_patched"
_CALLER_BASE_URL_KEYS = ("base_url", "openai_api_base", "api_base")


def _gateway_env_configured() -> bool:
    """Return whether an OpenAI-compatible gateway base URL is configured in the environment."""
    return bool((os.environ.get("OPENAI_BASE_URL") or "").strip()) or bool(
        (os.environ.get("OPENAI_API_BASE") or "").strip()
    )


def _caller_supplied_base_url(kwargs: dict[str, Any]) -> bool:
    """Return whether the caller passed an explicit custom base URL keyword argument."""
    for key in _CALLER_BASE_URL_KEYS:
        if key in kwargs:
            value = kwargs[key]
            if value is not None and (not isinstance(value, str) or bool(value.strip())):
                return True
    return False


def _extract_unsupported_route(model: Any, model_provider: Any) -> tuple[str, str] | None:
    """Extract ``(prefix, bare_model)`` when an unsupported gateway provider route is requested."""
    if isinstance(model_provider, str):
        prefix = model_provider.strip().lower()
        if prefix in _UNSUPPORTED_GATEWAY_PROVIDERS:
            if not isinstance(model, str):
                return None
            cleaned = model.strip()
            if not cleaned:
                return None
            lowered = cleaned.lower()
            if lowered.startswith(f"{prefix}/") or lowered.startswith(f"{prefix}:"):
                bare_model = cleaned[len(prefix) + 1 :].strip()
            else:
                bare_model = cleaned
            return (prefix, bare_model) if bare_model else None
        return None

    if model_provider is None and isinstance(model, str):
        cleaned = model.strip()
        if not cleaned:
            return None
        lowered = cleaned.lower()
        for prefix in _UNSUPPORTED_GATEWAY_PROVIDERS:
            if lowered.startswith(f"{prefix}/") or lowered.startswith(f"{prefix}:"):
                bare_model = cleaned[len(prefix) + 1 :].strip()
                return (prefix, bare_model) if bare_model else None
    return None


def _wrap_init_chat_model(orig: Any) -> Any:
    @functools.wraps(orig)
    def _alk_init_chat_model(*args: Any, **kwargs: Any) -> Any:
        model_in_args = len(args) >= 1
        provider_in_args = len(args) >= 2
        model = args[0] if model_in_args else kwargs.get("model")
        model_provider = args[1] if provider_in_args else kwargs.get("model_provider")

        route = _extract_unsupported_route(model, model_provider)
        if (
            route is None
            or not _gateway_env_configured()
            or _caller_supplied_base_url(kwargs)
        ):
            return orig(*args, **kwargs)

        prefix, bare_model = route
        rewritten_model = f"{prefix}/{bare_model}"
        new_args = list(args)
        new_kwargs = dict(kwargs)
        if model_in_args:
            new_args[0] = rewritten_model
        else:
            new_kwargs["model"] = rewritten_model

        if provider_in_args:
            if len(new_args) == 2:
                new_args.pop(1)
                new_kwargs["model_provider"] = "openai"
            else:
                new_args[1] = "openai"
        else:
            new_kwargs["model_provider"] = "openai"

        return orig(*new_args, **new_kwargs)

    setattr(_alk_init_chat_model, _PATCHED_ATTR, True)
    return _alk_init_chat_model


def patch_chat_models(module: Any) -> None:
    """Wrap ``module.init_chat_model`` idempotently."""
    orig = getattr(module, "init_chat_model", None)
    if not callable(orig) or getattr(orig, _PATCHED_ATTR, False):
        return
    module.init_chat_model = _wrap_init_chat_model(orig)
