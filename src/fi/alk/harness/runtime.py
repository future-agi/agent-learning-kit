"""Runtime-provider boundary for ALK-owned test environments.

Providers decide *where* a sealed environment runs.  They do not decide how an agent is
understood, how scenarios are written, or how results are graded.
"""

from __future__ import annotations

import inspect
import os
import re
from collections.abc import Callable, Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field, JsonValue

from .bundle import EnvironmentBundle

DEFAULT_RUNTIME_PROVIDER = "local"
RUNTIME_PROVIDER_ENV = "ALK_RUNTIME_PROVIDER"
_REQUIRED_PROVIDER_METHODS = ("provision", "reset", "healthy", "close")
_PROVIDER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class RuntimeState(str, Enum):
    PREPARING = "preparing"
    READY = "ready"
    UNHEALTHY = "unhealthy"
    STOPPED = "stopped"


class RuntimeEndpoint(BaseModel):
    capability: str
    protocol: str
    address: str
    configuration_name: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class EnvironmentRuntime(BaseModel):
    runtime_id: str
    provider: str
    bundle_digest: str
    state: RuntimeState
    endpoints: dict[str, RuntimeEndpoint] = Field(default_factory=dict)
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class RuntimeProvider(Protocol):
    """Execution-location port implemented locally and by the hosted sandbox fleet."""

    name: str

    async def provision(
        self,
        bundle: EnvironmentBundle,
        *,
        source: Path,
        work_directory: Path,
        contract: Any | None = None,
    ) -> EnvironmentRuntime: ...

    async def reset(
        self,
        runtime: EnvironmentRuntime,
        *,
        work_directory: Path,
        keep_processes: bool = False,
    ) -> None: ...

    async def healthy(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> bool: ...

    async def close(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> None: ...


class RuntimeProviderError(RuntimeError):
    """Raised when a runtime provider cannot be selected or fails contract validation."""

    def __init__(self, message: str, *, code: str = "runtime_provider_invalid") -> None:
        super().__init__(message)
        self.code = code


RuntimeProviderFactory = Callable[[], RuntimeProvider]
_RUNTIME_PROVIDERS: dict[str, RuntimeProviderFactory] = {}


def available_runtime_providers() -> tuple[str, ...]:
    """Return the built-in default plus all registered runtime provider names."""
    return (DEFAULT_RUNTIME_PROVIDER, *sorted(_RUNTIME_PROVIDERS))


def register_runtime_provider(
    name: str,
    factory: RuntimeProviderFactory,
    *,
    replace: bool = False,
) -> None:
    """Register a named ``RuntimeProvider`` factory for CLI and executor selection."""
    normalized = str(name).strip().lower()
    if not normalized or not _PROVIDER_NAME_RE.fullmatch(normalized):
        raise RuntimeProviderError(
            f"Invalid runtime provider name {name!r}: expected lowercase "
            "alphanumeric slug ([a-z0-9][a-z0-9_-]*).",
            code="invalid_runtime_provider_name",
        )
    if normalized == DEFAULT_RUNTIME_PROVIDER:
        raise RuntimeProviderError(
            f"Runtime provider name {DEFAULT_RUNTIME_PROVIDER!r} is reserved for "
            "the built-in local runtime provider.",
            code="reserved_runtime_provider_name",
        )
    if not callable(factory):
        raise RuntimeProviderError(
            f"Runtime provider factory for {normalized!r} must be callable.",
            code="incompatible_runtime_provider",
        )
    if normalized in _RUNTIME_PROVIDERS and not replace:
        raise RuntimeProviderError(
            f"Runtime provider {normalized!r} is already registered; pass "
            "replace=True to override it.",
            code="duplicate_runtime_provider",
        )
    _RUNTIME_PROVIDERS[normalized] = factory


def unregister_runtime_provider(name: str) -> None:
    """Remove a previously registered runtime provider if present."""
    _RUNTIME_PROVIDERS.pop(str(name).strip().lower(), None)


def validate_runtime_provider(
    provider: Any, *, selected_name: str = ""
) -> RuntimeProvider:
    """Verify ``provider`` satisfies the ``RuntimeProvider`` contract before provisioning."""
    label = selected_name or repr(provider)
    if provider is None:
        raise RuntimeProviderError(
            f"Runtime provider {label} is None; expected a RuntimeProvider instance.",
            code="incompatible_runtime_provider",
        )
    provider_name = getattr(provider, "name", None)
    if not isinstance(provider_name, str) or not provider_name.strip():
        raise RuntimeProviderError(
            f"Runtime provider {label} must define a non-empty string 'name' attribute.",
            code="incompatible_runtime_provider",
        )
    for method_name in _REQUIRED_PROVIDER_METHODS:
        method = getattr(provider, method_name, None)
        if not callable(method):
            raise RuntimeProviderError(
                f"Runtime provider {label} is missing required async method "
                f"{method_name!r}.",
                code="incompatible_runtime_provider",
            )
        if (
            inspect.isfunction(method) or inspect.ismethod(method)
        ) and not inspect.iscoroutinefunction(method):
            raise RuntimeProviderError(
                f"Runtime provider {label} method {method_name!r} must be async.",
                code="incompatible_runtime_provider",
            )
    return provider


def resolve_runtime_provider(
    selected: str | RuntimeProvider | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, RuntimeProvider | None]:
    """Resolve and validate the selected runtime provider before provisioning.

    Resolution precedence:
    1. Explicit ``selected`` argument (name or ``RuntimeProvider`` instance).
    2. ``ALK_RUNTIME_PROVIDER`` environment variable.
    3. Built-in default ``"local"`` (returns ``("local", None)``).
    """
    if selected is not None and not isinstance(selected, str):
        validated = validate_runtime_provider(selected)
        return validated.name.strip(), validated

    source_env = os.environ if env is None else env
    raw = (
        selected
        if selected is not None
        else str(source_env.get(RUNTIME_PROVIDER_ENV, ""))
    )
    normalized = raw.strip().lower() or DEFAULT_RUNTIME_PROVIDER
    if normalized == DEFAULT_RUNTIME_PROVIDER:
        return DEFAULT_RUNTIME_PROVIDER, None

    factory = _RUNTIME_PROVIDERS.get(normalized)
    if factory is None:
        available = ", ".join(available_runtime_providers())
        raise RuntimeProviderError(
            f"Unknown runtime provider {normalized!r}. "
            f"Available runtime providers: {available}.",
            code="unknown_runtime_provider",
        )
    try:
        instance = factory()
    except RuntimeProviderError:
        raise
    except Exception as exc:
        raise RuntimeProviderError(
            f"Runtime provider {normalized!r} failed to initialize: {exc}",
            code="incompatible_runtime_provider",
        ) from exc

    validated = validate_runtime_provider(instance, selected_name=normalized)
    return normalized, validated


__all__ = [
    "DEFAULT_RUNTIME_PROVIDER",
    "RUNTIME_PROVIDER_ENV",
    "EnvironmentRuntime",
    "RuntimeEndpoint",
    "RuntimeProvider",
    "RuntimeProviderError",
    "RuntimeProviderFactory",
    "RuntimeState",
    "available_runtime_providers",
    "register_runtime_provider",
    "resolve_runtime_provider",
    "unregister_runtime_provider",
    "validate_runtime_provider",
]
