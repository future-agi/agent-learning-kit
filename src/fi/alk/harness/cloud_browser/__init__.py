"""Cloud browser provider registry (lazy adapter resolution).

Wave 2 contract stub — implemented by Worker W2-1.
"""

from __future__ import annotations

from collections.abc import Callable

from .base import (
    CloudBrowserProvider,
    CloudBrowserSession,
    ProviderCapabilities,
    SessionLimiter,
)

ProviderFactory = Callable[..., CloudBrowserProvider]


def register_provider(name: str, factory: ProviderFactory) -> None:
    raise NotImplementedError


def resolve(name: str) -> ProviderFactory:
    raise NotImplementedError


def registered() -> frozenset[str]:
    raise NotImplementedError


__all__ = [
    "CloudBrowserProvider",
    "CloudBrowserSession",
    "ProviderCapabilities",
    "ProviderFactory",
    "SessionLimiter",
    "register_provider",
    "registered",
    "resolve",
]
