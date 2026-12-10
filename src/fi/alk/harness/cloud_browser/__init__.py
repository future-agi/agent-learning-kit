"""Cloud browser provider registry (lazy adapter resolution)."""

from __future__ import annotations

from collections.abc import Callable

from .base import (
    DEFAULT_PROVIDER_LIMITS,
    ORPHAN_LEDGER_FILENAME,
    CloudBrowserProvider,
    CloudBrowserSession,
    ProviderCapabilities,
    SessionLimiter,
    get_session_limiter,
    reset_session_limiters,
)

ProviderFactory = Callable[..., CloudBrowserProvider]


def _load_browserbase() -> ProviderFactory:
    from .browserbase import BrowserbaseProvider

    return BrowserbaseProvider


def _load_steel() -> ProviderFactory:
    from .steel import SteelProvider

    return SteelProvider


def _load_anchor() -> ProviderFactory:
    from .anchor import AnchorBrowserProvider

    return AnchorBrowserProvider


def _load_remote_cdp() -> ProviderFactory:
    from .remote_cdp import RemoteCdpProvider

    return RemoteCdpProvider


_BUILTIN_LOADERS: dict[str, Callable[[], ProviderFactory]] = {
    "browserbase": _load_browserbase,
    "steel": _load_steel,
    "anchor": _load_anchor,
    "remote_cdp": _load_remote_cdp,
}
_CUSTOM_REGISTRY: dict[str, ProviderFactory] = {}


def _normalize_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("cloud browser provider name must be a non-empty string")
    return name.strip().lower()


def register_provider(name: str, factory: ProviderFactory) -> None:
    """Register a cloud browser provider factory under ``name``."""
    normalized = _normalize_name(name)
    if not callable(factory):
        raise TypeError("cloud browser provider factory must be callable")
    _CUSTOM_REGISTRY[normalized] = factory


def unregister_provider(name: str) -> None:
    """Remove a dynamically registered provider (no-op if absent; intended for tests)."""
    normalized = _normalize_name(name)
    _CUSTOM_REGISTRY.pop(normalized, None)


def resolve(name: str) -> ProviderFactory:
    """Resolve ``name`` to its provider factory, lazily importing built-in adapters."""
    normalized = _normalize_name(name)
    if normalized in _CUSTOM_REGISTRY:
        return _CUSTOM_REGISTRY[normalized]
    loader = _BUILTIN_LOADERS.get(normalized)
    if loader is not None:
        return loader()
    known = ", ".join(sorted(registered()))
    raise KeyError(
        f"unknown cloud browser provider {normalized!r}; registered providers: {known}"
    )


def registered() -> frozenset[str]:
    """Return the set of all registered cloud browser provider names."""
    return frozenset(_BUILTIN_LOADERS.keys() | _CUSTOM_REGISTRY.keys())


__all__ = [
    "DEFAULT_PROVIDER_LIMITS",
    "ORPHAN_LEDGER_FILENAME",
    "CloudBrowserProvider",
    "CloudBrowserSession",
    "ProviderCapabilities",
    "ProviderFactory",
    "SessionLimiter",
    "get_session_limiter",
    "register_provider",
    "registered",
    "reset_session_limiters",
    "resolve",
    "unregister_provider",
]
