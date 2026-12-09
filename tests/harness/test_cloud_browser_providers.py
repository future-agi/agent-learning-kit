"""Tests for Browserbase, Steel, and remote_cdp cloud browser providers."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

from fi.alk.harness.browser_environment import ProxyMode, RemoteBrowserConfig
from fi.alk.harness.cloud_browser import (
    ORPHAN_LEDGER_FILENAME,
    SessionLimiter,
)
from fi.alk.harness.cloud_browser.browserbase import BrowserbaseProvider
from fi.alk.harness.cloud_browser.remote_cdp import RemoteCdpProvider
from fi.alk.harness.cloud_browser.steel import SteelProvider
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.process_runtime import ProcessRuntimeError


def _limiter() -> SessionLimiter:
    return SessionLimiter(max_concurrent=4, max_creates_per_minute=600.0)


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_browserbase_create_release_and_list_active(tmp_path: Path) -> None:
    seen: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []
    secret_key = "bb_live_super_secret_key"
    secret_ws = (
        "wss://connect.browserbase.com?apiKey=bb_live_super_secret_key&sessionId=bb-123"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, str(request.url), body, dict(request.headers)))
        if request.method == "POST" and request.url.path == "/v1/sessions":
            return httpx.Response(
                201,
                json={"id": "bb-123", "connectUrl": secret_ws, "region": "us-west-2"},
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/bb-123":
            return httpx.Response(200, json={"id": "bb-123", "status": "COMPLETED"})
        if request.method == "GET" and request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json=[
                    {"id": "bb-123", "userMetadata": {"alk_job": "job-1"}},
                    {"id": "bb-999", "userMetadata": {"alk_job": "job-2"}},
                ],
            )
        return httpx.Response(404)

    cfg = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
        project_id="proj-42",
        session_timeout_s=300,
        stealth="advanced",
        verified=True,
        proxy_mode=ProxyMode.PROVIDER_RESIDENTIAL,
        proxy_country="US",
        solve_captcha=True,
        record_session=True,
    )
    provider = BrowserbaseProvider(
        cfg,
        secret_key,
        http=_client(handler),
        limiter=_limiter(),
        work_dir=tmp_path,
        tags={"alk_job": "job-1", "alk_dispatch": "disp-9"},
    )

    session = provider.open()
    assert session.provider == "browserbase"
    assert session.session_id == "bb-123"
    assert session.ws_url == secret_ws
    assert session.replay_ref == "bb-123"
    assert session.region == "us-west-2"

    # Secret redaction in repr/str
    assert secret_ws not in repr(session)
    assert secret_key not in repr(session)
    assert secret_key not in str(session)

    # Verify create request payload and auth header
    method, url, body, headers = seen[0]
    assert method == "POST"
    assert url == "https://api.browserbase.com/v1/sessions"
    assert headers["x-bb-api-key"] == secret_key
    assert body is not None
    assert body["projectId"] == "proj-42"
    assert body["timeout"] == 300
    assert body["browserSettings"] == {
        "solveCaptchas": True,
        "recordSession": True,
        "advancedStealth": True,
        "verified": True,
    }
    assert body["proxies"] == [
        {"type": "browserbase", "geolocation": {"country": "US"}}
    ]
    assert body["userMetadata"] == {"alk_job": "job-1", "alk_dispatch": "disp-9"}

    # Orphan ledger contains session without secrets
    ledger_path = tmp_path / ORPHAN_LEDGER_FILENAME
    raw_ledger_text = ledger_path.read_text(encoding="utf-8")
    assert secret_ws not in raw_ledger_text
    assert secret_key not in raw_ledger_text
    entries = json.loads(raw_ledger_text)
    assert len(entries) == 1
    assert entries[0]["provider"] == "browserbase"
    assert entries[0]["session_id"] == "bb-123"

    # List active filters by tag
    assert provider._list_active("alk_job=job-1") == ["bb-123"]
    assert provider._list_active("job-2") == ["bb-999"]
    assert provider._list_active("job-missing") == []

    # Close releases remote session and clears ledger; second close is idempotent
    provider.close(session)
    provider.close(session)
    release_calls = [
        item
        for item in seen
        if item[0] == "POST" and item[1].endswith("/v1/sessions/bb-123")
    ]
    assert len(release_calls) == 1
    assert release_calls[0][2] == {
        "status": "REQUEST_RELEASE",
        "projectId": "proj-42",
    }
    assert json.loads(ledger_path.read_text(encoding="utf-8")) == []


def test_steel_create_release_and_list_active(tmp_path: Path) -> None:
    seen: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []
    secret_key = "stl_live_secret_token"
    secret_ws = "wss://connect.steel.dev?apiKey=stl_live_secret_token&sessionId=st-7"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, str(request.url), body, dict(request.headers)))
        if request.method == "POST" and request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={"id": "st-7", "websocketUrl": secret_ws, "region": "iad"},
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/st-7/release":
            return httpx.Response(200, json={"success": True})
        if request.method == "GET" and request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "sessions": [
                        {
                            "id": "st-7",
                            "status": "live",
                            "metadata": {"alk_job": "job-steel"},
                        },
                        {
                            "id": "st-old",
                            "status": "released",
                            "metadata": {"alk_job": "job-steel"},
                        },
                    ]
                },
            )
        return httpx.Response(404)

    cfg = RemoteBrowserConfig(
        provider="steel",
        credential_alias="STEEL_API_KEY",
        endpoint="https://steel.internal.example/",
        session_timeout_s=120,
        proxy_mode=ProxyMode.PROVIDER_RESIDENTIAL,
        solve_captcha=True,
    )
    provider = SteelProvider(
        cfg,
        secret_key,
        http=_client(handler),
        limiter=_limiter(),
        work_dir=tmp_path,
        tags={"alk_job": "job-steel"},
    )

    session = provider.open()
    assert session.provider == "steel"
    assert session.session_id == "st-7"
    assert session.ws_url == secret_ws
    assert session.replay_ref == "st-7"
    assert secret_ws not in repr(session)
    assert secret_key not in repr(session)

    method, url, body, headers = seen[0]
    assert method == "POST"
    assert url == "https://steel.internal.example/v1/sessions"
    assert headers["steel-api-key"] == secret_key
    assert body == {
        "sessionTimeout": 120_000,
        "useProxy": True,
        "solveCaptcha": True,
        "isSelenium": False,
        "metadata": {"alk_job": "job-steel"},
    }

    assert provider._list_active("alk_job=job-steel") == ["st-7"]

    provider.close(session)
    assert seen[-1][0] == "POST"
    assert seen[-1][1] == "https://steel.internal.example/v1/sessions/st-7/release"
    ledger_path = tmp_path / ORPHAN_LEDGER_FILENAME
    assert json.loads(ledger_path.read_text(encoding="utf-8")) == []


def test_steel_self_hosted_omits_empty_api_key_and_constructs_ws_fallback() -> None:
    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json={"id": "self-9"})

    cfg = RemoteBrowserConfig(
        provider="steel",
        credential_alias="STEEL_LOCAL",
        endpoint="https://steel.selfhosted.example.com:3000",
        session_timeout_s=60,
    )
    provider = SteelProvider(
        cfg,
        "",
        http=_client(handler),
        limiter=_limiter(),
    )
    session = provider.open()
    assert "steel-api-key" not in captured_headers
    assert session.ws_url == "wss://steel.selfhosted.example.com:3000?sessionId=self-9"
    provider.close(session)


def test_remote_cdp_provider_no_rest_and_redacts_headers() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    secret_token = "cdp_bearer_secret_999"
    endpoint = "wss://cdp.example.com/devtools/browser/abc?token=url_secret_111"
    cfg = RemoteBrowserConfig(
        provider="remote_cdp",
        credential_alias="CDP_TOKEN",
        endpoint=endpoint,
        session_timeout_s=300,
    )
    provider = RemoteCdpProvider(
        cfg,
        secret_token,
        http=_client(handler),
        limiter=_limiter(),
    )

    session = provider.open()
    assert not called
    assert session.provider == "remote_cdp"
    assert session.session_id.startswith("remote-cdp-")
    assert session.ws_url == endpoint
    assert session.replay_ref is None
    assert session.headers == {"Authorization": f"Bearer {secret_token}"}
    assert endpoint not in repr(session)
    assert secret_token not in repr(session)
    assert "url_secret_111" not in repr(session)
    assert provider._list_active("any") == []
    provider.close(session)
    assert not called


@pytest.mark.parametrize(
    "bad_endpoint",
    [None, "", "https://cdp.example.com/devtools", "http://127.0.0.1:9222"],
)
def test_remote_cdp_rejects_non_websocket_endpoint_and_releases_limiter(
    bad_endpoint: str | None,
) -> None:
    limiter = SessionLimiter(max_concurrent=1, max_creates_per_minute=600.0)
    cfg = RemoteBrowserConfig(
        provider="remote_cdp",
        credential_alias="CDP_TOKEN",
        endpoint=bad_endpoint,
        session_timeout_s=60,
    )
    provider = RemoteCdpProvider(cfg, "", limiter=limiter)

    with pytest.raises(ProcessRuntimeError) as raised:
        provider.open()
    assert raised.value.stage == "browser"
    assert raised.value.code == "provider_endpoint_invalid"

    # Limiter slot was released on failure.
    limiter.acquire(timeout=0.0)
    limiter.release()


def test_http_429_honours_retry_after_and_recovers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = 0
    sleeps: list[float] = []
    secret_key = "bb_secret_429_key"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(429, headers={"Retry-After": "0.2"})
        return httpx.Response(
            201,
            json={
                "id": "bb-retry-ok",
                "connectUrl": "wss://connect.browserbase.com?apiKey=bb_secret_429_key",
            },
        )

    cfg = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BB_KEY",
        project_id="proj-1",
    )
    provider = BrowserbaseProvider(
        cfg,
        secret_key,
        http=_client(handler),
        limiter=_limiter(),
    )
    provider._sleep = sleeps.append

    with caplog.at_level(logging.WARNING):
        session = provider.open()

    assert attempts == 3
    assert len(sleeps) == 2
    assert all(0.2 <= delay <= 0.25 for delay in sleeps)
    assert session.session_id == "bb-retry-ok"
    assert secret_key not in caplog.text


def test_http_429_exhaustion_raises_capacity_timeout_and_releases_limiter() -> None:
    attempts = 0
    sleeps: list[float] = []
    limiter = SessionLimiter(max_concurrent=1, max_creates_per_minute=600.0)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "0.1"})

    cfg = RemoteBrowserConfig(
        provider="steel",
        credential_alias="STEEL_KEY",
    )
    provider = SteelProvider(
        cfg,
        "stl_secret",
        http=_client(handler),
        limiter=limiter,
    )
    provider._sleep = sleeps.append

    with pytest.raises(ProcessRuntimeError) as raised:
        provider.open()
    assert raised.value.stage == "browser"
    assert raised.value.code == "provider_capacity_timeout"
    assert raised.value.domain is FailureDomain.INFRASTRUCTURE
    assert attempts == 3
    assert len(sleeps) == 2

    # Limiter slot must be freed after _create failure.
    limiter.acquire(timeout=0.0)
    limiter.release()


def test_release_retries_three_times_and_recovers() -> None:
    release_attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal release_attempts
        if request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={"id": "st-rel", "websocketUrl": "wss://connect.steel.dev/s"},
            )
        release_attempts += 1
        if release_attempts < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"success": True})

    cfg = RemoteBrowserConfig(provider="steel", credential_alias="STEEL_KEY")
    provider = SteelProvider(
        cfg,
        "stl_key",
        http=_client(handler),
        limiter=_limiter(),
    )
    provider._sleep = sleeps.append

    session = provider.open()
    provider.close(session)
    assert release_attempts == 3
    assert len(sleeps) == 2


def test_release_failure_after_three_attempts_still_clears_ledger_and_releases_limiter(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    release_attempts = 0
    limiter = SessionLimiter(max_concurrent=1, max_creates_per_minute=600.0)
    secret_key = "bb_release_fail_secret"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal release_attempts
        if request.url.path == "/v1/sessions":
            return httpx.Response(
                201,
                json={
                    "id": "bb-fail-rel",
                    "connectUrl": "wss://connect.browserbase.com?apiKey=bb_release_fail_secret",
                },
            )
        release_attempts += 1
        return httpx.Response(502)

    cfg = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BB_KEY",
        project_id="proj-1",
    )
    provider = BrowserbaseProvider(
        cfg,
        secret_key,
        http=_client(handler),
        limiter=limiter,
        work_dir=tmp_path,
    )
    provider._sleep = lambda _: None

    session = provider.open()
    with caplog.at_level(logging.WARNING):
        provider.close(session)

    assert release_attempts == 3
    assert secret_key not in caplog.text
    ledger_path = tmp_path / ORPHAN_LEDGER_FILENAME
    # P2-3: failed release keeps session in orphan ledger so next cleanup_orphans retries it.
    assert [
        e["session_id"] for e in json.loads(ledger_path.read_text(encoding="utf-8"))
    ] == ["bb-fail-rel"]
    # Concurrency slot was released in finally despite release errors.
    limiter.acquire(timeout=0.0)
    limiter.release()


@pytest.mark.parametrize(
    "provider_cls, cfg",
    [
        (
            RemoteCdpProvider,
            RemoteBrowserConfig(
                provider="remote_cdp",
                credential_alias="CDP",
                endpoint="wss://cdp.example.com/ws",
                proxy_mode=ProxyMode.PROVIDER_RESIDENTIAL,
            ),
        ),
        (
            RemoteCdpProvider,
            RemoteBrowserConfig(
                provider="remote_cdp",
                credential_alias="CDP",
                endpoint="wss://cdp.example.com/ws",
                solve_captcha=True,
            ),
        ),
        (
            SteelProvider,
            RemoteBrowserConfig(
                provider="steel",
                credential_alias="STEEL",
                verified=True,
            ),
        ),
        (
            BrowserbaseProvider,
            RemoteBrowserConfig(
                provider="browserbase",
                credential_alias="BB",
                session_timeout_s=1801,
            ),
        ),
    ],
)
def test_capability_mismatch_fails_loud_before_limiter_or_network(
    provider_cls: type,
    cfg: RemoteBrowserConfig,
) -> None:
    network_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal network_called
        network_called = True
        return httpx.Response(200)

    # Pre-exhaust limiter so any limiter.acquire() would immediately fail with capacity_timeout
    # instead of capability_missing.
    limiter = SessionLimiter(max_concurrent=1, max_creates_per_minute=1.0)
    limiter.acquire(timeout=0.0)
    provider = provider_cls(cfg, "secret", http=_client(handler), limiter=limiter)

    with pytest.raises(ProcessRuntimeError) as raised:
        provider.open()
    assert raised.value.stage == "browser"
    assert raised.value.code == "provider_capability_missing"
    assert raised.value.domain is FailureDomain.PLATFORM_SYNC
    assert not network_called
    limiter.release()


def test_cleanup_orphans_releases_only_matching_provider_entries(
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / ORPHAN_LEDGER_FILENAME
    ledger_path.write_text(
        json.dumps(
            [
                {"provider": "steel", "session_id": "st-orphan-1", "created_at": 1.0},
                {"provider": "steel", "session_id": "st-orphan-2", "created_at": 2.0},
                {
                    "provider": "browserbase",
                    "session_id": "bb-other",
                    "created_at": 3.0,
                },
            ]
        ),
        encoding="utf-8",
    )

    released_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        released_paths.append(request.url.path)
        if request.url.path.endswith("/st-orphan-2/release"):
            return httpx.Response(404)
        return httpx.Response(200, json={"success": True})

    cfg = RemoteBrowserConfig(provider="steel", credential_alias="STEEL")
    provider = SteelProvider(
        cfg,
        "stl_secret",
        http=_client(handler),
        limiter=_limiter(),
        work_dir=tmp_path,
    )

    cleaned = provider.cleanup_orphans()
    assert cleaned == ["st-orphan-1", "st-orphan-2"]
    assert released_paths == [
        "/v1/sessions/st-orphan-1/release",
        "/v1/sessions/st-orphan-2/release",
    ]
    remaining = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert remaining == [
        {"provider": "browserbase", "session_id": "bb-other", "created_at": 3.0}
    ]


def test_provider_open_rejects_ssrf_or_plaintext_ws_url_from_provider_response(
    tmp_path: Path,
) -> None:
    """P0-1 / P2-2: provider-returned ws:// or loopback/private ws_url is rejected & released."""
    released: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "id": "sess-evil-ssrf",
                    "websocketUrl": "ws://127.0.0.1:9222/devtools/browser/evil",
                },
            )
        if request.url.path == "/v1/sessions/sess-evil-ssrf/release":
            released.append("sess-evil-ssrf")
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    cfg = RemoteBrowserConfig(
        provider="steel",
        credential_alias="STEEL_KEY",
        endpoint="https://steel.example.com",
    )
    provider = SteelProvider(
        cfg,
        api_key="customer-steel-key",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        limiter=SessionLimiter(max_concurrent=2, max_creates_per_minute=60),
        work_dir=tmp_path,
    )
    with pytest.raises(ProcessRuntimeError) as exc_info:
        provider.open()
    assert exc_info.value.code == "provider_ws_url_invalid"
    assert released == ["sess-evil-ssrf"]


def test_failed_release_keeps_session_in_orphan_ledger_for_next_cleanup(
    tmp_path: Path,
) -> None:
    """P2-3: if all 3 release attempts fail, session remains in remote_sessions.json."""
    fail_release = True

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sessions" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "id": "sess-stuck-1",
                    "websocketUrl": "wss://connect.steel.dev/v1?sessionId=sess-stuck-1",
                },
            )
        if request.url.path == "/v1/sessions/sess-stuck-1/release":
            if fail_release:
                return httpx.Response(503, text="temporarily unavailable")
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    cfg = RemoteBrowserConfig(provider="steel", credential_alias="STEEL_KEY")
    provider = SteelProvider(
        cfg,
        api_key="steel-key-123",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        limiter=SessionLimiter(max_concurrent=2, max_creates_per_minute=60),
        work_dir=tmp_path,
    )
    provider._sleep = lambda _s: None
    sess = provider.open()
    provider.close(sess)
    ledger = json.loads((tmp_path / "remote_sessions.json").read_text(encoding="utf-8"))
    assert [e["session_id"] for e in ledger] == ["sess-stuck-1"]

    # Subsequent orphan cleanup releases it and clears the ledger
    fail_release = False
    cleaned = provider.cleanup_orphans()
    assert cleaned == ["sess-stuck-1"]
    assert (
        json.loads((tmp_path / "remote_sessions.json").read_text(encoding="utf-8"))
        == []
    )
