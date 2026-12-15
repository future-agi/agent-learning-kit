"""Browserbase cloud browser provider adapter."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any, ClassVar
from urllib.parse import quote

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

DEFAULT_BASE_URL = "https://api.browserbase.com"


class BrowserbaseProvider(CloudBrowserProvider):
    """Cloud browser provider backed by the Browserbase REST API."""

    name: ClassVar[str] = "browserbase"
    capabilities: ClassVar[ProviderCapabilities] = ProviderCapabilities(
        isolated_context=True,
        recording=True,
        residential_proxy=True,
        captcha=True,
        verified_identity=True,
        max_session_s=1800,
    )

    @property
    def _base_url(self) -> str:
        # P0-1: Browserbase never accepts a custom endpoint; never send API keys elsewhere.
        return DEFAULT_BASE_URL

    def _headers(self) -> dict[str, str]:
        return {
            "x-bb-api-key": self._api_key,
            "Content-Type": "application/json",
        }

    def _create(self) -> CloudBrowserSession:
        url = f"{self._base_url}/v1/sessions"
        browser_settings: dict[str, Any] = {
            "solveCaptchas": bool(self._cfg.solve_captcha),
            "recordSession": bool(self._cfg.record_session),
        }
        if self._cfg.stealth == "advanced":
            browser_settings["advancedStealth"] = True
        if self._cfg.verified:
            browser_settings["verified"] = True

        payload: dict[str, Any] = {
            "timeout": int(self._cfg.session_timeout_s),
            "browserSettings": browser_settings,
        }
        if self._cfg.project_id:
            payload["projectId"] = self._cfg.project_id

        if self._cfg.proxy_mode == ProxyMode.PROVIDER_RESIDENTIAL:
            if self._cfg.proxy_country:
                payload["proxies"] = [
                    {
                        "type": "browserbase",
                        "geolocation": {"country": self._cfg.proxy_country},
                    }
                ]
            else:
                payload["proxies"] = True
        elif self._cfg.proxy_mode == ProxyMode.BYO and self._proxy_url:
            payload["proxies"] = [{"type": "external", "server": self._proxy_url}]
        else:
            payload["proxies"] = False

        if self._tags:
            payload["userMetadata"] = dict(self._tags)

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
                f"browserbase rejected credentials with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.PLATFORM_SYNC,
            )
        if response.status_code >= 400:
            raise _browser_error(
                "provider_session_create_failed",
                f"browserbase session create failed with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise _browser_error(
                "provider_session_create_failed",
                f"browserbase returned non-JSON response on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            ) from exc

        if not isinstance(data, Mapping):
            raise _browser_error(
                "provider_session_create_failed",
                f"browserbase returned unexpected payload shape on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )

        session_id = data.get("id")
        connect_url = data.get("connectUrl")
        if not isinstance(session_id, str) or not session_id.strip():
            raise _browser_error(
                "provider_session_create_failed",
                f"browserbase response missing id or connectUrl on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        clean_session_id = session_id.strip()
        if not isinstance(connect_url, str) or not connect_url.strip():
            self._release_with_retries(clean_session_id)
            raise _browser_error(
                "provider_session_create_failed",
                f"browserbase response missing id or connectUrl on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )

        raw_region = data.get("region")
        region = (
            raw_region.strip()
            if isinstance(raw_region, str) and raw_region.strip()
            else None
        )
        return CloudBrowserSession(
            provider=self.name,
            session_id=clean_session_id,
            ws_url=connect_url.strip(),
            replay_ref=clean_session_id,
            region=region,
            created_at=time.time(),
        )

    def _release(self, session_id: str) -> None:
        url = f"{self._base_url}/v1/sessions/{quote(session_id, safe='')}"
        payload: dict[str, Any] = {"status": "REQUEST_RELEASE"}
        if self._cfg.project_id:
            payload["projectId"] = self._cfg.project_id
        response = self._http.post(url, headers=self._headers(), json=payload)
        if response.status_code in (404, 410):
            return
        response.raise_for_status()

    def _list_active(self, tag: str) -> list[str]:
        url = f"{self._base_url}/v1/sessions"
        response = self._request_with_429_retry(
            "GET",
            url,
            headers=self._headers(),
            params={"status": "RUNNING"},
        )
        safe_url = _strip_url_secrets(url)
        if response.status_code >= 400:
            raise _browser_error(
                "provider_list_failed",
                f"browserbase list active sessions failed with HTTP {response.status_code} on {safe_url}",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise _browser_error(
                "provider_list_failed",
                f"browserbase list active sessions returned non-JSON on {safe_url}",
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
            sid = item.get("id")
            if isinstance(sid, str) and sid.strip() and _matches_tag(item, tag):
                ids.append(sid.strip())
        return ids
