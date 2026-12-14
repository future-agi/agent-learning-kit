"""Tests for AnchorBrowserProvider, local-guard do_CONNECT exemption, local egress_policy, and live_web_readiness."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fi.alk.harness.authoring_runtime_validation import (
    _certify_surface,
    _run_live_web_readiness_probe,
)
from fi.alk.harness.browser_environment import (
    BROWSER_REMOTE_CONFLICT,
    HARD_SESSION_CEILING_S,
    BrowserEgressPolicy,
    ProxyMode,
    RemoteBrowserConfig,
    SitesProblem,
    remote_browser_config,
    surface_config,
)
from fi.alk.harness.certification import CheckStatus
from fi.alk.harness.cloud_browser import (
    DEFAULT_PROVIDER_LIMITS,
    ORPHAN_LEDGER_FILENAME,
    CloudBrowserSession,
    SessionLimiter,
    get_session_limiter,
    registered,
    reset_session_limiters,
    resolve,
)
from fi.alk.harness.cloud_browser.anchor import (
    DEFAULT_BASE_URL,
    AnchorBrowserProvider,
)
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.kit_browser import BrowserProxy
from fi.alk.harness.process_runtime import ProcessRuntimeError
from fi.alk.harness.world_door import MemoryLog


def _limiter() -> SessionLimiter:
    return SessionLimiter(max_concurrent=4, max_creates_per_minute=600.0)


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _send_connect(proxy: EgressProxy, target: str) -> bytes:
    port = int(proxy.url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(
            f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii")
        )
        return conn.recv(4096)


class _DummyUpstream(BaseHTTPRequestHandler):
    def log_message(self, *_args: object) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        body = b"ok"
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def upstream_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DummyUpstream)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 1. AnchorBrowserProvider & registry
# ---------------------------------------------------------------------------


def test_anchor_registered_and_resolved_in_registry_and_config() -> None:
    assert "anchor" in registered()
    assert resolve("anchor") is AnchorBrowserProvider
    assert resolve("  ANCHOR ") is AnchorBrowserProvider
    assert DEFAULT_PROVIDER_LIMITS["anchor"] == (100, 60.0)

    cfg = remote_browser_config(
        {
            "remote_browser": {
                "provider": "anchor",
                "credential_alias": "ANCHOR_API_KEY",
                "session_timeout_s": 900,
                "proxy": {"mode": "provider_residential", "country": "de"},
            }
        }
    )
    assert cfg is not None
    assert cfg.provider == "anchor"
    assert cfg.credential_alias == "ANCHOR_API_KEY"
    assert cfg.session_timeout_s == 900
    assert cfg.proxy_mode is ProxyMode.PROVIDER_RESIDENTIAL
    assert cfg.proxy_country == "DE"


def test_anchor_session_limiter_respects_operator_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_session_limiters()
    try:
        monkeypatch.setenv("ALK_REMOTE_BROWSER_MAX_CONCURRENT_ANCHOR", "12")
        monkeypatch.setenv("ALK_REMOTE_BROWSER_CREATES_PER_MIN_ANCHOR", "24")
        limiter = get_session_limiter("anchor", "ANCHOR_API_KEY")
        assert limiter.max_concurrent == 12
        assert limiter.max_creates_per_minute == 24.0
    finally:
        reset_session_limiters()


def test_anchor_create_close_idempotent_404_list_and_secret_redaction(
    tmp_path: Path,
) -> None:
    seen: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []
    secret_key = "anc_live_super_secret_token"
    signed_ws = (
        f"wss://connect.anchorbrowser.io?apiKey={secret_key}&sessionId=anc-sess-1"
    )
    signed_live_view = (
        "https://live.anchorbrowser.io/view?token=signed_viewer_secret&id=anc-sess-1"
    )
    delete_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal delete_calls
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, str(request.url), body, dict(request.headers)))
        if request.method == "POST" and request.url.path == "/v1/sessions":
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": "anc-sess-1",
                        "cdp_url": signed_ws,
                        "live_view_url": signed_live_view,
                        "region": "us-east",
                    }
                },
            )
        if request.method == "DELETE" and request.url.path == "/v1/sessions/anc-sess-1":
            delete_calls += 1
            return httpx.Response(404, json={"error": "already closed"})
        if request.method == "GET" and request.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "items": [
                            {
                                "id": "anc-sess-1",
                                "status": "running",
                                "metadata": {"alk_job": "job-anchor-1"},
                            },
                            {
                                "id": "anc-sess-closed",
                                "status": "completed",
                                "metadata": {"alk_job": "job-anchor-1"},
                            },
                            {
                                "id": "anc-sess-other",
                                "status": "live",
                                "metadata": {"alk_job": "job-anchor-2"},
                            },
                        ]
                    }
                },
            )
        return httpx.Response(404)

    cfg = RemoteBrowserConfig(
        provider="anchor",
        credential_alias="ANCHOR_API_KEY",
        session_timeout_s=300,
        proxy_mode=ProxyMode.PROVIDER_RESIDENTIAL,
        proxy_country="US",
        solve_captcha=True,
        record_session=True,
        block_heavy_media=True,
    )
    provider = AnchorBrowserProvider(
        cfg,
        secret_key,
        http=_client(handler),
        limiter=_limiter(),
        work_dir=tmp_path,
        tags={"alk_job": "job-anchor-1", "alk_dispatch": "disp-42"},
    )

    # Provider repr never leaks credential.
    assert secret_key not in repr(provider)
    assert "anchor" in repr(provider)

    session = provider.create_session()
    assert session.provider == "anchor"
    assert session.session_id == "anc-sess-1"
    assert session.ws_url == signed_ws
    # replay_ref MUST be session_id, never signed viewer URL or ws_url.
    assert session.replay_ref == "anc-sess-1"
    assert session.replay_ref != signed_live_view
    assert session.region == "us-east"

    # Session repr/str and orphan ledger never echo secrets.
    assert secret_key not in repr(session)
    assert signed_ws not in repr(session)
    assert secret_key not in str(session)

    ledger_path = tmp_path / ORPHAN_LEDGER_FILENAME
    raw_ledger = ledger_path.read_text(encoding="utf-8")
    assert secret_key not in raw_ledger
    assert signed_ws not in raw_ledger
    assert json.loads(raw_ledger)[0]["session_id"] == "anc-sess-1"

    # Verify create request wire details.
    method, url, body, headers = seen[0]
    assert method == "POST"
    assert url == f"{DEFAULT_BASE_URL}/v1/sessions"
    assert headers["anchor-api-key"] == secret_key
    assert body is not None
    assert body["metadata"] == {"alk_job": "job-anchor-1", "alk_dispatch": "disp-42"}
    assert body["session"]["recording"] == {"active": True}
    assert body["session"]["proxy"] == {
        "active": True,
        "type": "anchor_residential",
        "country_code": "us",
    }
    assert body["session"]["timeout"]["max_duration"] == 5
    assert body["browser"]["captcha_solver"] == {"active": True}

    # list_sessions filters by status and tag.
    assert provider.list_sessions(tag="alk_job=job-anchor-1") == ["anc-sess-1"]
    assert provider.list_sessions(tag="job-anchor-2") == ["anc-sess-other"]
    assert provider.list_sessions() == ["anc-sess-1", "anc-sess-other"]

    # close_session treats 404 as already closed (idempotent) and clears ledger.
    provider.close_session(session)
    provider.close_session(session)
    assert delete_calls == 1
    assert json.loads(ledger_path.read_text(encoding="utf-8")) == []

    # Direct id close also succeeds idempotently on 404.
    provider.close_session("anc-sess-1")
    assert delete_calls == 2


def test_anchor_429_retry_after_and_timeout_ceiling(
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = 0
    sleeps: list[float] = []
    secret_key = "anc_429_secret_key"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(429, headers={"Retry-After": "0.2"})
        return httpx.Response(
            200,
            json={
                "id": "anc-retry-ok",
                "cdp_url": f"wss://connect.anchorbrowser.io?apiKey={secret_key}&sessionId=anc-retry-ok",
            },
        )

    cfg = RemoteBrowserConfig(
        provider="anchor",
        credential_alias="ANCHOR_API_KEY",
        session_timeout_s=HARD_SESSION_CEILING_S,
    )
    provider = AnchorBrowserProvider(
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
    assert session.session_id == "anc-retry-ok"
    assert secret_key not in caplog.text

    # Enforces session_timeout_s <= 1800 before touching network or limiter.
    bad_cfg = RemoteBrowserConfig(
        provider="anchor",
        credential_alias="ANCHOR_API_KEY",
        session_timeout_s=HARD_SESSION_CEILING_S + 1,
    )
    bad_provider = AnchorBrowserProvider(
        bad_cfg,
        secret_key,
        http=_client(lambda _req: (_ for _ in ()).throw(AssertionError("no network"))),
        limiter=_limiter(),
    )
    with pytest.raises(ProcessRuntimeError) as raised:
        bad_provider.open()
    assert raised.value.code == "provider_capability_missing"
    assert raised.value.domain is FailureDomain.PLATFORM_SYNC


def test_anchor_429_exhaustion_releases_limiter() -> None:
    limiter = SessionLimiter(max_concurrent=1, max_creates_per_minute=600.0)
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, headers={"Retry-After": "0.1"})

    cfg = RemoteBrowserConfig(provider="anchor", credential_alias="ANCHOR_API_KEY")
    provider = AnchorBrowserProvider(
        cfg,
        "anc_secret",
        http=_client(handler),
        limiter=limiter,
    )
    provider._sleep = lambda _s: None

    with pytest.raises(ProcessRuntimeError) as raised:
        provider.open()
    assert raised.value.code == "provider_capacity_timeout"
    assert attempts == 3

    # Limiter slot was released on failure.
    limiter.acquire(timeout=0.0)
    limiter.release()


# ---------------------------------------------------------------------------
# 2. Local-guard do_CONNECT exemption on BrowserProxy vs fail-closed EgressProxy
# ---------------------------------------------------------------------------


def test_browser_proxy_fetch_guard_active_exempts_allowed_connect_under_read_only_writes(
    upstream_server: ThreadingHTTPServer,
) -> None:
    log = MemoryLog()
    proxy = BrowserProxy(
        ["shop.example.com"],
        log,
        read_only_writes=True,
        connect=lambda _h, _p: socket.create_connection(
            ("127.0.0.1", upstream_server.server_port), timeout=5
        ),
    )
    try:
        # Default fetch_guard_active is False -> fail-closed 403 on CONNECT.
        assert proxy.fetch_guard_active is False
        assert proxy.allows_read_only_connect("shop.example.com") is False
        denied = _send_connect(proxy, "shop.example.com:443")
        assert denied.startswith((b"HTTP/1.0 403", b"HTTP/1.1 403"))
        assert any(r["refusal_code"] == "write_blocked" for r in log.rows())

        # Enabling fetch_guard_active on BrowserProxy permits CONNECT to allowed host.
        proxy.fetch_guard_active = True
        assert proxy.fetch_guard_active is True
        assert proxy.allows_read_only_connect("shop.example.com") is True
        allowed = _send_connect(proxy, "shop.example.com:443")
        assert b" 200 " in allowed.split(b"\r\n", 1)[0]

        # Disallowed host STILL returns 403 even when fetch_guard_active=True.
        assert proxy.allows_read_only_connect("evil.example.org") is False
        disallowed = _send_connect(proxy, "evil.example.org:443")
        assert disallowed.startswith((b"HTTP/1.0 403", b"HTTP/1.1 403"))
        assert any(
            r["refusal_code"] == "egress_blocked"
            and r["arguments"].get("host") == "evil.example.org"
            for r in log.rows()
        )
    finally:
        proxy.close()


def test_browser_proxy_routed_http_only_host_still_blocked_with_fetch_guard_active() -> (
    None
):
    log = MemoryLog()
    proxy = BrowserProxy(
        ["app.taskly.test"],
        log,
        routes={"app.taskly.test": (18080, "site-key-1")},
        read_only_writes=True,
    )
    try:
        proxy.fetch_guard_active = True
        assert proxy.allows_connect("app.taskly.test") is False
        assert proxy.allows_read_only_connect("app.taskly.test") is False
        answer = _send_connect(proxy, "app.taskly.test:443")
        assert answer.startswith((b"HTTP/1.0 403", b"HTTP/1.1 403"))
    finally:
        proxy.close()


def test_non_browser_egress_proxy_stays_fail_closed_under_read_only_writes() -> None:
    log = MemoryLog()
    with pytest.raises(ValueError, match="non-browser EgressProxy"):
        EgressProxy(
            ["shop.example.com"],
            log,
            read_only_writes=True,
            fetch_guard_active=True,
        )

    proxy = EgressProxy(["shop.example.com"], log, read_only_writes=True)
    try:
        assert proxy.fetch_guard_active is False
        with pytest.raises(ValueError, match="non-browser EgressProxy"):
            proxy.fetch_guard_active = True

        # Defense in depth: even tampering private state cannot bypass non-browser fail-closed.
        proxy._fetch_guard_active = True
        assert proxy.fetch_guard_active is False
        assert proxy.allows_read_only_connect("shop.example.com") is False

        answer = _send_connect(proxy, "shop.example.com:443")
        assert answer.startswith((b"HTTP/1.0 403", b"HTTP/1.1 403"))
        assert any(r["refusal_code"] == "write_blocked" for r in log.rows())
    finally:
        proxy.close()


# ---------------------------------------------------------------------------
# 3. Local egress_policy conflict lift & remote mutual exclusions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("policy", "expected_enum"),
    [
        ("top_level_and_subresources", BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES),
        ("open_read_only", BrowserEgressPolicy.OPEN_READ_ONLY),
    ],
)
def test_local_live_web_allows_egress_policy_and_write_patterns(
    policy: str,
    expected_enum: BrowserEgressPolicy,
) -> None:
    cfg = surface_config(
        {
            "browser_allowed_sites": ["www.example.com"],
            "browser_egress_policy": policy,
            "browser_read_only_writes": True,
            "browser_allowed_write_patterns": [
                "https://*.algolia.net/1/indexes/*/queries"
            ],
        }
    )
    assert cfg.remote is None
    assert cfg.allowed_sites == ("www.example.com",)
    assert cfg.egress_policy is expected_enum
    assert cfg.read_only_writes is True
    assert cfg.allowed_write_patterns == ("https://*.algolia.net/1/indexes/*/queries",)
    assert cfg.has_browser is True


def test_local_open_read_only_still_requires_read_only_writes() -> None:
    with pytest.raises(SitesProblem) as raised:
        surface_config(
            {
                "browser_allowed_sites": ["www.example.com"],
                "browser_egress_policy": "open_read_only",
                "browser_read_only_writes": False,
            }
        )
    assert raised.value.failure.code == BROWSER_REMOTE_CONFLICT
    assert (
        raised.value.failure.details["reason"]
        == "open_read_only_requires_read_only_writes"
    )


@pytest.mark.parametrize(
    ("conflict_meta", "expected_conflict"),
    [
        ({"simulated_sites": [{"host": "app.taskly.test"}]}, "simulated_sites"),
        ({"browser_local_world": True}, "browser_local_world"),
        ({"desktop_environment": True}, "desktop_environment"),
    ],
)
def test_local_non_strict_egress_policy_still_conflicts_with_local_world_modes(
    conflict_meta: dict[str, Any],
    expected_conflict: str,
) -> None:
    with pytest.raises(SitesProblem) as raised:
        surface_config(
            {
                "browser_egress_policy": "top_level_and_subresources",
                "browser_read_only_writes": True,
                **conflict_meta,
            }
        )
    assert raised.value.failure.code == BROWSER_REMOTE_CONFLICT
    assert raised.value.failure.details["conflict"] == expected_conflict


@pytest.mark.parametrize(
    ("conflict_meta", "expected_conflict"),
    [
        ({"simulated_sites": [{"host": "app.taskly.test"}]}, "simulated_sites"),
        ({"browser_local_world": True}, "browser_local_world"),
        ({"desktop_environment": True}, "desktop_environment"),
        (
            {"browser_host_overrides": {"shop.example.com": "127.0.0.1:8080"}},
            "browser_host_overrides",
        ),
    ],
)
def test_remote_browser_mutual_exclusions_preserved_for_anchor(
    conflict_meta: dict[str, Any],
    expected_conflict: str,
) -> None:
    with pytest.raises(SitesProblem) as raised:
        surface_config(
            {
                "remote_browser": {
                    "provider": "anchor",
                    "credential_alias": "ANCHOR_API_KEY",
                },
                **conflict_meta,
            }
        )
    assert raised.value.failure.code == BROWSER_REMOTE_CONFLICT
    assert raised.value.failure.details["conflict"] == expected_conflict


# ---------------------------------------------------------------------------
# 4. live_web_readiness soft probe & RL-ineligible invariant
# ---------------------------------------------------------------------------


class _FakeReadinessProvider:
    def __init__(self, events: list[str], *, session: CloudBrowserSession) -> None:
        self._events = events
        self._session = session

    def open(self) -> CloudBrowserSession:
        self._events.append(f"open:{self._session.session_id}")
        return self._session

    def close(self, session: CloudBrowserSession) -> None:
        self._events.append(f"close:{session.session_id}")


def test_live_web_readiness_probe_runs_create_version_release() -> None:
    events: list[str] = []
    session = CloudBrowserSession(
        provider="anchor",
        session_id="anc-probe-1",
        ws_url="wss://connect.anchorbrowser.io?apiKey=secret_probe_token&sessionId=anc-probe-1",
        replay_ref="anc-probe-1",
    )
    cfg = RemoteBrowserConfig(provider="anchor", credential_alias="ANCHOR_API_KEY")

    def _probe(sess: CloudBrowserSession) -> dict[str, Any]:
        events.append(f"version:{sess.session_id}")
        return {
            "product": "HeadlessChrome/132.0.0.0",
            "protocolVersion": "1.3",
        }

    result = _run_live_web_readiness_probe(
        cfg,
        provider_factory=lambda _cfg: _FakeReadinessProvider(events, session=session),
        cdp_version_probe=_probe,
    )
    assert result.name == "live_web_readiness"
    assert result.status is CheckStatus.PASSED
    assert result.passed is True
    assert result.evidence["provider"] == "anchor"
    assert result.evidence["session_id"] == "anc-probe-1"
    assert result.evidence["product"] == "HeadlessChrome/132.0.0.0"
    assert events == ["open:anc-probe-1", "version:anc-probe-1", "close:anc-probe-1"]


def test_live_web_readiness_probe_always_releases_on_failure_and_redacts_secrets() -> (
    None
):
    events: list[str] = []
    secret_key = "anc_probe_fail_secret"
    session = CloudBrowserSession(
        provider="anchor",
        session_id="anc-probe-fail",
        ws_url=f"wss://connect.anchorbrowser.io?apiKey={secret_key}&sessionId=anc-probe-fail",
        replay_ref="anc-probe-fail",
    )
    cfg = RemoteBrowserConfig(provider="anchor", credential_alias="ANCHOR_API_KEY")

    def _failing_probe(sess: CloudBrowserSession) -> dict[str, Any]:
        events.append(f"version_fail:{sess.session_id}")
        raise ConnectionError(
            f"handshake failed for wss://connect.anchorbrowser.io?apiKey={secret_key}"
        )

    result = _run_live_web_readiness_probe(
        cfg,
        api_key=secret_key,
        provider_factory=lambda _cfg: _FakeReadinessProvider(events, session=session),
        cdp_version_probe=_failing_probe,
    )
    assert result.name == "live_web_readiness"
    assert result.status is CheckStatus.FAILED
    assert result.passed is False
    assert secret_key not in result.detail
    assert secret_key not in json.dumps(result.evidence)
    # Session MUST be released in finally despite probe exception.
    assert events == [
        "open:anc-probe-fail",
        "version_fail:anc-probe-fail",
        "close:anc-probe-fail",
    ]


@pytest.mark.parametrize("probe_succeeds", [True, False])
def test_certify_surface_runs_soft_readiness_probe_and_never_sets_rl_eligible_true(
    tmp_path: Path,
    probe_succeeds: bool,
) -> None:
    events: list[str] = []
    session = CloudBrowserSession(
        provider="anchor",
        session_id="anc-cert-1",
        ws_url="wss://connect.anchorbrowser.io?apiKey=secret&sessionId=anc-cert-1",
        replay_ref="anc-cert-1",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir(parents=True, exist_ok=True)
    contract = SimpleNamespace(surface=None, environment_needs=("browser",))
    manifest = SimpleNamespace(
        name="live-web-anchor-demo",
        metadata={"environment_needs": ["browser"]},
    )
    job = SimpleNamespace(
        metadata={
            "browser_allowed_sites": ["www.example.com"],
            "remote_browser": {
                "provider": "anchor",
                "credential_alias": "ANCHOR_API_KEY",
            },
        }
    )

    class _MustNotRunLocal:
        async def reset(self, *_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("provider.reset must not run on live_site")

        async def create(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("factory.create must not run on live_site")

    def _probe(sess: CloudBrowserSession) -> dict[str, Any]:
        events.append(f"probe:{sess.session_id}")
        if not probe_succeeds:
            raise TimeoutError("Browser.getVersion timed out")
        return {"product": "HeadlessChrome/132.0.0.0", "protocolVersion": "1.3"}

    rl_eligible, rl_blocked_reason, soft_problems = asyncio.run(
        _certify_surface(
            job=job,
            authoring=authoring,
            bundle=tmp_path / "bundle",
            manifest=manifest,
            contract=contract,
            provider=_MustNotRunLocal(),
            runtime=SimpleNamespace(),
            factory=_MustNotRunLocal(),
            work=tmp_path / "work",
            seed=7,
            live_web_provider_factory=lambda _cfg: _FakeReadinessProvider(
                events, session=session
            ),
            live_web_cdp_version_probe=_probe,
        )
    )

    # Live web MUST NEVER become rl_eligible=True, even when readiness passes!
    assert rl_eligible is False
    assert rl_blocked_reason == "live_site"
    assert events == ["open:anc-cert-1", "probe:anc-cert-1", "close:anc-cert-1"]

    if probe_succeeds:
        assert soft_problems == ()
    else:
        assert len(soft_problems) == 1
        assert soft_problems[0].code == "live_web_readiness_failed"
        assert soft_problems[0].severity == "soft"

    cert_doc = json.loads(
        (authoring / "generic-harness" / "cua-certification.json").read_text(
            encoding="utf-8"
        )
    )
    assert cert_doc["certified"] is False
    readiness_checks = [
        c for c in cert_doc["checks"] if c["name"] == "live_web_readiness"
    ]
    assert len(readiness_checks) == 1
    assert readiness_checks[0]["status"] == ("passed" if probe_succeeds else "failed")
