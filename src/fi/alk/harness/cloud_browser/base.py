"""Base abstractions and concurrency limiting for cloud browser providers.

Wave 2 contract stub — implemented by Worker W2-1.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Mapping

import httpx

from fi.alk.harness.browser_environment import RemoteBrowserConfig


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declared feature support and hard limits for a cloud browser provider."""

    isolated_context: bool
    recording: bool
    residential_proxy: bool
    captcha: bool
    verified_identity: bool
    max_session_s: int


@dataclass(frozen=True)
class CloudBrowserSession:
    """One live cloud browser session; ``ws_url`` is redacted from repr."""

    provider: str
    session_id: str
    ws_url: str = field(repr=False)
    replay_ref: str | None = None
    region: str | None = None
    created_at: float = 0.0
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)


class SessionLimiter:
    """Process-wide concurrency semaphore + create-rate token bucket per provider."""

    def __init__(
        self,
        *,
        max_concurrent: int,
        max_creates_per_minute: float,
    ) -> None:
        raise NotImplementedError

    def acquire(self, timeout: float) -> None:
        raise NotImplementedError

    def release(self) -> None:
        raise NotImplementedError


class CloudBrowserProvider(ABC):
    """Template-method base class for cloud browser providers."""

    name: ClassVar[str]
    capabilities: ClassVar[ProviderCapabilities]

    def __init__(
        self,
        cfg: RemoteBrowserConfig,
        api_key: str,
        *,
        http: httpx.Client | None = None,
        limiter: SessionLimiter | None = None,
        proxy_url: str | None = None,
        work_dir: Path | None = None,
        tags: Mapping[str, str] | None = None,
    ) -> None:
        raise NotImplementedError

    def open(self) -> CloudBrowserSession:
        raise NotImplementedError

    def close(self, session: CloudBrowserSession) -> None:
        raise NotImplementedError

    def cleanup_orphans(self) -> list[str]:
        raise NotImplementedError

    @abstractmethod
    def _create(self) -> CloudBrowserSession: ...

    @abstractmethod
    def _release(self, session_id: str) -> None: ...

    @abstractmethod
    def _list_active(self, tag: str) -> list[str]: ...
