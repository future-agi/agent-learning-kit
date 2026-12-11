"""Anchor Browser cloud browser provider adapter."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any, ClassVar
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from fi.alk.harness.browser_environment import ProxyMode
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.visual_evidence import _strip_url_secrets

from .base import (
    CloudBrowserProvider,
    CloudBrowserSession,
    ProviderCapabilities,
    _browser_error,
    _matches_tag,
)

DEFAULT_BASE_URL = "https://api.anchorbrowser.io"
DEFAULT_CONNECT_WS_URL = "wss://connect.anchorbrowser.io"
_ACTIVE_STATUSES = frozenset({"live", "running", "active"})


class AnchorBrowserProvider(CloudBrowserProvider):
    """Cloud browser provider backed by the Anchor Browser REST API."""

    name: ClassVar[str] = "anchor"
    capabilities: ClassVar[ProviderCapabilities] = ProviderCapabilities(
        isolated_context=True,
        recording=True,
        residential_proxy=True,
        captcha=True,
        verified_identity=False,
        max_session_s=1800,
    )

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(provider={self.name!r}, "
            f"endpoint={_strip_url_secrets(self._base_url)!r})"
        )

    @property
    def _base_url(self) -> str:
        raw = self._cfg.endpoint or DEFAULT_BASE_URL
        return raw.strip().rstrip("/")

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["anchor-api-key"] = self._api_key
        return headers

    def _fallback_ws_url(self, session_id: str) -> str:
        if self._base_url == DEFAULT_BASE_URL:
            ws_base = DEFAULT_CONNECT_WS_URL
        else:
            parts = urlsplit(self._base_url)
            ws_scheme = "wss" if parts.scheme.lower() == "https" else "ws"
            ws_base = urlunsplit((ws_scheme, parts.netloc, parts.path, "", ""))
        query_params: dict[str, str] = {"sessionId": session_id}
        if self._api_key:
            query_params["apiKey"] = self._api_key
        return f"{ws_base}?{urlencode(query_params)}"

    def _create(self) -> CloudBrowserSession:
        url = f"{self._base_url}/v1/sessions"
        timeout_s = int(self._cfg.session_timeout_s)
        max_duration_min = max(1, (timeout_s + 59) // 60)

        proxy_cfg: dict[str, Any]
        if self._cfg.proxy_mode == ProxyMode.PROVIDER_RESIDENTIAL:
            proxy_cfg = {"active": True, "type": "anchor_residential"}
            if self._cfg.proxy_country:
                proxy_cfg["country_code"] = self._cfg.proxy_country.lower()
        elif self._cfg.proxy_mode == ProxyMode.BYO and self._proxy_url:
            proxy_cfg = {
                "active": True,
                "type": "custom",
                "server": self._proxy_url,
            }
        else:
            proxy_cfg = {"active": False}

        payload: dict[str, Any] = {
            "session": {
                "recording": {"active": bool(self._cfg.record_session)},
                "proxy": proxy_cfg,
                "timeout": {
                    "max_duration": max_duration_min,
                    "idle_timeout": max_duration_min,
                },
            },
            "browser": {
                "captcha_solver": {"active": bool(self._cfg.solve_captcha)},
                "adblock": {"active": bool(self._cfg.block_heavy_media)},
                "headless": {"active": True},
            },
        }
        if self._tags:
            payload["metadata"] = dict(self._tags)

        response = self._request_with_429_retry(
            "POST",
            url,
            headers=self._headers(),
            json_body=payload,
        )
        safe_url = _strip_url_secrets(url)
        if response.status_code in (401, 403):
            raise _browser_error(
                "provider_credential_invalid",
                f"anchor rejected credentials with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.PLATFORM_SYNC,
            )
        if response.status_code >= 400:
            raise _browser_error(
                "provider_session_create_failed",
                f"anchor session create failed with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise _browser_error(
                "provider_session_create_failed",
                f"anchor returned non-JSON response on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc

        if not isinstance(data, Mapping):
            raise _browser_error(
                "provider_session_create_failed",
                f"anchor returned unexpected payload shape on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )

        nested = data.get("data")
        body: Mapping[str, Any] = nested if isinstance(nested, Mapping) else data

        raw_id = body.get("id") or body.get("session_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise _browser_error(
                "provider_session_create_failed",
                f"anchor response missing session id on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        session_id = raw_id.strip()

        ws_url: str | None = None
        for key in ("cdp_url", "cdpUrl", "websocketUrl", "connectUrl"):
            candidate = body.get(key)
            if isinstance(candidate, str) and candidate.strip():
                ws_url = candidate.strip()
                break
        if ws_url is None:
            ws_url = self._fallback_ws_url(session_id)

        raw_region = body.get("region")
        region = (
            raw_region.strip()
            if isinstance(raw_region, str) and raw_region.strip()
            else None
        )
        return CloudBrowserSession(
            provider=self.name,
            session_id=session_id,
            ws_url=ws_url,
            replay_ref=session_id,
            region=region,
            created_at=time.time(),
        )

    def _release(self, session_id: str) -> None:
        url = f"{self._base_url}/v1/sessions/{quote(session_id, safe='')}"
        response = self._http.delete(url, headers=self._headers())
        if response.status_code in (404, 410):
            return
        response.raise_for_status()

    def _list_active(self, tag: str) -> list[str]:
        url = f"{self._base_url}/v1/sessions"
        response = self._request_with_429_retry(
            "GET",
            url,
            headers=self._headers(),
        )
        safe_url = _strip_url_secrets(url)
        if response.status_code >= 400:
            raise _browser_error(
                "provider_list_failed",
                f"anchor list active sessions failed with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise _browser_error(
                "provider_list_failed",
                f"anchor list active sessions returned non-JSON on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc

        raw_items: Any
        if isinstance(data, Mapping):
            nested = data.get("data")
            if isinstance(nested, Mapping):
                raw_items = nested.get("items") or nested.get("sessions") or []
            elif isinstance(nested, list):
                raw_items = nested
            else:
                raw_items = data.get("sessions") or data.get("items") or []
        elif isinstance(data, list):
            raw_items = data
        else:
            return []

        if not isinstance(raw_items, list):
            return []

        ids: list[str] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            status = item.get("status")
            if isinstance(status, str):
                if status.strip().lower() not in _ACTIVE_STATUSES:
                    continue
            sid = item.get("id") or item.get("session_id")
            if isinstance(sid, str) and sid.strip() and _matches_tag(item, tag):
                ids.append(sid.strip())
        return ids

    def create_session(self) -> CloudBrowserSession:
        """Create a new Anchor session via the rate-limited template lifecycle."""
        return self.open()

    def close_session(self, session: CloudBrowserSession | str) -> None:
        """Idempotently close an Anchor session by ``CloudBrowserSession`` or session id."""
        if isinstance(session, CloudBrowserSession):
            self.close(session)
            return
        sid = session.strip()
        if not sid:
            return
        if self._release_with_retries(sid):
            self._remove_orphan({sid})

    def list_sessions(self, *, tag: str | None = None) -> list[str]:
        """List active Anchor sessions, optionally filtered by ``tag``."""
        return self._list_active(tag or "")


AnchorProvider = AnchorBrowserProvider

__all__ = [
    "AnchorBrowserProvider",
    "AnchorProvider",
    "DEFAULT_BASE_URL",
    "DEFAULT_CONNECT_WS_URL",
]
