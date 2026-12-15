"""Direct remote CDP WebSocket provider adapter (no REST lifecycle)."""

from __future__ import annotations

import time
import uuid
from typing import ClassVar
from urllib.parse import urlsplit

from fi.alk.harness.job import FailureDomain
from fi.alk.harness.visual_evidence import _strip_url_secrets

from .base import (
    CloudBrowserProvider,
    CloudBrowserSession,
    ProviderCapabilities,
    _browser_error,
)

_ALLOWED_WS_SCHEMES = frozenset({"ws", "wss"})


class RemoteCdpProvider(CloudBrowserProvider):
    """Connects directly to a caller-supplied ``ws://`` or ``wss://`` CDP endpoint."""

    name: ClassVar[str] = "remote_cdp"
    capabilities: ClassVar[ProviderCapabilities] = ProviderCapabilities(
        isolated_context=True,
        recording=False,
        residential_proxy=False,
        captcha=False,
        verified_identity=False,
        max_session_s=1800,
    )

    def _create(self) -> CloudBrowserSession:
        raw_endpoint = (self._cfg.endpoint or "").strip()
        if not raw_endpoint:
            raise _browser_error(
                "provider_endpoint_invalid",
                "remote_cdp requires a ws:// or wss:// endpoint",
                domain=FailureDomain.PLATFORM_SYNC,
            )
        parsed = urlsplit(raw_endpoint)
        if parsed.scheme.lower() not in _ALLOWED_WS_SCHEMES or not parsed.hostname:
            raise _browser_error(
                "provider_endpoint_invalid",
                f"remote_cdp requires a ws:// or wss:// endpoint (got {_strip_url_secrets(raw_endpoint)!r})",
                domain=FailureDomain.PLATFORM_SYNC,
            )

        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        return CloudBrowserSession(
            provider=self.name,
            session_id=f"remote-cdp-{uuid.uuid4().hex[:12]}",
            ws_url=raw_endpoint,
            replay_ref=None,
            region=None,
            created_at=time.time(),
            headers=headers,
        )

    def _release(self, session_id: str) -> None:
        del session_id

    def _list_active(self, tag: str) -> list[str]:
        del tag
        return []
