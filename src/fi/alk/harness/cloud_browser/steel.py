"""Steel cloud and self-hosted browser provider adapter."""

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

DEFAULT_BASE_URL = "https://api.steel.dev"
DEFAULT_CONNECT_WS_URL = "wss://connect.steel.dev"
_ACTIVE_STATUSES = frozenset({"live", "running", "active"})


class SteelProvider(CloudBrowserProvider):
    """Cloud/self-hosted browser provider backed by the Steel Sessions API."""

    name: ClassVar[str] = "steel"
    capabilities: ClassVar[ProviderCapabilities] = ProviderCapabilities(
        isolated_context=True,
        recording=True,
        residential_proxy=True,
        captcha=True,
        verified_identity=False,
        max_session_s=1800,
    )

    @property
    def _base_url(self) -> str:
        raw = self._cfg.endpoint or DEFAULT_BASE_URL
        return raw.strip().rstrip("/")

    def _headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["steel-api-key"] = self._api_key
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
        payload: dict[str, Any] = {
            "sessionTimeout": int(self._cfg.session_timeout_s) * 1000,
            "useProxy": self._cfg.proxy_mode == ProxyMode.PROVIDER_RESIDENTIAL,
            "solveCaptcha": bool(self._cfg.solve_captcha),
            "isSelenium": False,
        }
        if self._cfg.proxy_mode == ProxyMode.BYO and self._proxy_url:
            payload["proxyUrl"] = self._proxy_url
        if (
            self._cfg.proxy_mode == ProxyMode.PROVIDER_RESIDENTIAL
            and self._cfg.proxy_country
        ):
            payload["region"] = self._cfg.proxy_country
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
                f"steel rejected credentials with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.PLATFORM_SYNC,
            )
        if response.status_code >= 400:
            raise _browser_error(
                "provider_session_create_failed",
                f"steel session create failed with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise _browser_error(
                "provider_session_create_failed",
                f"steel returned non-JSON response on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc

        if not isinstance(data, Mapping):
            raise _browser_error(
                "provider_session_create_failed",
                f"steel returned unexpected payload shape on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )

        session_id = data.get("id")
        if not isinstance(session_id, str) or not session_id.strip():
            raise _browser_error(
                "provider_session_create_failed",
                f"steel response missing session id on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        session_id = session_id.strip()

        raw_ws = data.get("websocketUrl")
        ws_url = (
            raw_ws.strip()
            if isinstance(raw_ws, str) and raw_ws.strip()
            else self._fallback_ws_url(session_id)
        )
        raw_region = data.get("region")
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
        url = f"{self._base_url}/v1/sessions/{quote(session_id, safe='')}/release"
        response = self._http.post(url, headers=self._headers())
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
                f"steel list active sessions failed with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise _browser_error(
                "provider_list_failed",
                f"steel list active sessions returned non-JSON on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc

        if isinstance(data, Mapping):
            raw_items = data.get("sessions", [])
        elif isinstance(data, list):
            raw_items = data
        else:
            return []

        ids: list[str] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            status = item.get("status")
            if isinstance(status, str):
                if status.strip().lower() not in _ACTIVE_STATUSES:
                    continue
            sid = item.get("id")
            if isinstance(sid, str) and sid.strip() and _matches_tag(item, tag):
                ids.append(sid.strip())
        return ids
