"""Unit tests for ``RemoteKitBrowser``, ``remote_browser_factory``, and ``browser_runtime`` dispatch."""

from __future__ import annotations

import ast
import asyncio
import base64
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import browser_runtime, cloud_browser, kit_browser
from fi.alk.harness.browser_environment import (
    BrowserEgressPolicy,
    ProxyMode,
    RemoteBrowserConfig,
    SurfaceConfig,
)
from fi.alk.harness.bundle_v2 import SecretPurpose
from fi.alk.harness.cloud_browser.base import (
    CloudBrowserProvider,
    CloudBrowserSession,
    ProviderCapabilities,
)
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.kit_browser import (
    BROWSER_CDP_URL_ENV,
    PLAYWRIGHT_MCP_ENABLED_ENV,
)
from fi.alk.harness.process_runtime import PortPlan, ProcessRuntimeError, SpawnContext
from fi.alk.harness.remote_kit_browser import (
    RemoteKitBrowser,
    remote_browser_factory,
)

_FAKE_PNG = b"\x89PNG\r\n\x1a\nfake-remote-frame"


class _FakeCdpTransport:
    """Minimal in-memory ``CdpTransport`` answering BrowserSession lifecycle & snapshot calls."""

    def __init__(self, ws_url: str, *, headers: dict[str, str] | None = None) -> None:
        self.ws_url = ws_url
        self.headers = dict(headers or {})
        self.calls: list[tuple[str, dict[str, Any] | None, str | None]] = []
        self._listeners: list[Any] = []
        self._closed = False

    @property
    def is_closed(self) -> bool:
        return self._closed

    def add_listener(self, fn: Any) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn: Any) -> None:
        self._listeners = [cb for cb in self._listeners if cb is not fn]

    def send_raw(self, payload: dict[str, Any]) -> None:
        del payload
        if self._closed:
            raise ConnectionError("closed")

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        del timeout
        if self._closed:
            raise ConnectionError("fake transport closed")
        self.calls.append((method, params, session_id))
        if method == "Browser.getVersion":
            return {"product": "HeadlessChrome/130.0.0.0"}
        if method == "Target.createBrowserContext":
            return {"browserContextId": f"ctx-for-{self.ws_url}"}
        if method == "Target.getTargets":
            return {
                "targetInfos": [
                    {
                        "targetId": "tgt-1",
                        "type": "page",
                        "url": "https://example.com",
                    }
                ]
            }
        if method == "Target.createTarget":
            return {"targetId": "tgt-1"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sid-1"}
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(_FAKE_PNG).decode("ascii")}
        if method == "Page.getFrameTree":
            return {
                "frameTree": {"frame": {"id": "frame-1", "url": "https://example.com"}}
            }
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 7}
        if method == "Runtime.evaluate":
            expr = str((params or {}).get("expression") or "")
            if expr == "window.location.href":
                return {"result": {"type": "string", "value": "https://example.com"}}
            if expr == "document.title":
                return {"result": {"type": "string", "value": "Example Domain"}}
            if "localStorage" in expr:
                return {"result": {"type": "object", "value": {}}}
            return {"result": {"type": "string", "value": "Example Domain"}}
        if method == "Network.getCookies":
            return {"cookies": []}
        if method == "Accessibility.getFullAXTree":
            return {"nodes": []}
        return {}

    def send_async_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        loop: asyncio.AbstractEventLoop,
    ) -> tuple[int, asyncio.Future[dict[str, Any]]]:
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        fut.set_result(self.call(method, params, session_id=session_id))
        return 1, fut

    def cancel_async_call(self, cid: int) -> None:
        del cid

    def close(self) -> None:
        self._closed = True


class _FakeCloudProvider(CloudBrowserProvider):
    """In-memory ``CloudBrowserProvider`` double tracking open, close, and orphan cleanup."""

    name = "browserbase"
    capabilities = ProviderCapabilities(
        isolated_context=True,
        recording=True,
        residential_proxy=True,
        captcha=False,
        verified_identity=False,
        max_session_s=1800,
    )

    def __init__(
        self,
        cfg: RemoteBrowserConfig,
        api_key: str,
        *,
        http: Any = None,
        limiter: Any = None,
        proxy_url: str | None = None,
        work_dir: Path | None = None,
        tags: Any = None,
    ) -> None:
        del http, limiter
        self.cfg = cfg
        self.api_key = api_key
        self.proxy_url = proxy_url
        self.work_dir = work_dir
        self.tags = dict(tags or {})
        self.opened: list[CloudBrowserSession] = []
        self.closed: list[CloudBrowserSession] = []
        self.cleanup_calls = 0
        self._seq = 0

    def open(self) -> CloudBrowserSession:
        self._seq += 1
        session = CloudBrowserSession(
            provider=self.cfg.provider,
            session_id=f"rem-sess-{self._seq}",
            ws_url=f"wss://connect.browserbase.test/s/{self._seq}?signingKey=SUPER_SECRET_WS_TOKEN",
            replay_ref=f"rem-sess-{self._seq}",
            region="us-east-1",
            created_at=100.0 + self._seq,
            headers={"Authorization": f"Bearer {self.api_key}"},
        )
        self.opened.append(session)
        return session

    def close(self, session: CloudBrowserSession) -> None:
        self.closed.append(session)

    def cleanup_orphans(self) -> list[str]:
        self.cleanup_calls += 1
        return ["stale-orphan-1"]

    def _create(self) -> CloudBrowserSession:
        return self.open()

    def _release(self, session_id: str) -> None:
        del session_id

    def _list_active(self, tag: str) -> list[str]:
        del tag
        return []


def _make_spawn_context(
    tmp_path: Path,
    *,
    remote_cfg: RemoteBrowserConfig | None,
    egress_policy: BrowserEgressPolicy = BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
    needs_browser: bool = True,
    secret_values: dict[str, str] | None = None,
    secret_purposes: dict[str, str] | None = None,
) -> SpawnContext:
    surface_cfg = SurfaceConfig(
        remote=remote_cfg,
        egress_policy=egress_policy,
        first_page="https://example.com",
    )
    return SpawnContext(
        work_directory=tmp_path,
        port_plan=PortPlan(
            ordinals={},
            job_shared=frozenset(),
            fixed_ports={},
            effective_instances=1,
            degraded_reason=None,
        ),
        credentials={},
        secret_values=dict(secret_values or {}),
        secret_purposes=dict(secret_purposes or {}),
        job_id="job-remote-1",
        dispatch_id="disp-remote-1",
        surface_config=surface_cfg,
        needs_browser=needs_browser,
    )


def test_remote_kit_browser_lifecycle_reset_metadata_and_no_local_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PLAYWRIGHT_MCP_ENABLED_ENV, "0")

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "remote browser must never use local Chromium/Proxy/SiteTls"
        )

    monkeypatch.setattr(kit_browser, "chromium_binary", _forbid)
    monkeypatch.setattr(kit_browser, "BrowserProxy", _forbid)
    monkeypatch.setattr(kit_browser, "AdoptedBrowserShim", _forbid)
    monkeypatch.setattr(kit_browser, "SiteTls", _forbid)

    cfg = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
        solve_captcha=False,
    )
    work_dir = tmp_path / "w0-browser"
    work_dir.mkdir(parents=True, exist_ok=True)
    # Seed a stale orphan ledger to prove start() cleans orphans once.
    (work_dir / "remote_sessions.json").write_text(
        '["stale-orphan-1"]', encoding="utf-8"
    )

    provider = _FakeCloudProvider(
        cfg, api_key="bb_live_SUPER_SECRET_API_KEY", work_dir=work_dir
    )
    built_transports: list[_FakeCdpTransport] = []

    def _build_transport(session: CloudBrowserSession) -> _FakeCdpTransport:
        tr = _FakeCdpTransport(session.ws_url, headers=dict(session.headers))
        built_transports.append(tr)
        return tr

    browser = RemoteKitBrowser(
        provider=provider,
        cfg=cfg,
        directory=work_dir,
        state_path=tmp_path / "browser-state" / "w0.json",
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        first_page="https://example.com",
        transport_builder=_build_transport,
    )

    try:
        env = browser.start()
        assert provider.cleanup_calls == 1
        assert len(provider.opened) == 1
        assert provider.closed == []
        assert browser.is_alive() is True
        assert browser.browser_session is not None
        assert browser.browser_session.is_remote is True
        assert browser.proxy is browser.cdp_proxy
        assert isinstance(browser.proxy.actions(), list)

        # Environment exports loopback CDP proxy only — never HTTP_PROXY/HTTPS_PROXY/downloads/ws_url/keys.
        assert env[BROWSER_CDP_URL_ENV] == browser.cdp_proxy.authed_http_url
        assert env["BROWSER_USE_CDP_URL"] == browser.cdp_proxy.authed_http_url
        assert env["CDP_URL"] == browser.cdp_proxy.authed_http_url
        assert env["BROWSER_FIRST_PAGE"] == "https://example.com"
        assert "HTTP_PROXY" not in env
        assert "HTTPS_PROXY" not in env
        assert "ALK_BROWSER_DOWNLOADS" not in env
        assert "SUPER_SECRET_WS_TOKEN" not in json.dumps(env)
        assert "SUPER_SECRET_API_KEY" not in json.dumps(env)

        # Transport received the provider ws_url and headers.
        assert built_transports[0].ws_url == provider.opened[0].ws_url
        assert built_transports[0].headers == {
            "Authorization": "Bearer bb_live_SUPER_SECRET_API_KEY"
        }

        # Duck-typed screenshot & snapshot work through the remote BrowserSession.
        assert browser.screenshot() == _FAKE_PNG
        snap = browser.snapshot()
        assert snap["url"] == "https://example.com"
        assert snap["title"] == "Example Domain"

        # Metadata has exact expected keys and never leaks ws_url, signed live-view URLs, or API keys.
        meta = browser.metadata()
        assert set(meta.keys()) == {
            "state",
            "state_path",
            "provider",
            "remote_session_id",
            "replay_ref",
            "context_mode",
            "egress_policy",
            "solve_captcha",
        }
        assert meta["state"] == "started"
        assert meta["provider"] == "browserbase"
        assert meta["remote_session_id"] == "rem-sess-1"
        assert meta["replay_ref"] == "rem-sess-1"
        assert meta["context_mode"] == "isolated"
        assert meta["egress_policy"] == "top_level_and_subresources"
        assert meta["solve_captcha"] is False
        meta_blob = json.dumps(meta)
        assert "SUPER_SECRET_WS_TOKEN" not in meta_blob
        assert "SUPER_SECRET_API_KEY" not in meta_blob
        assert "wss://" not in meta_blob

        # Reset releases the old provider session and opens a fresh one via BrowserSession on_reset.
        browser.reset()
        assert provider.cleanup_calls == 1
        assert len(provider.opened) == 2
        assert [s.session_id for s in provider.closed] == ["rem-sess-1"]
        assert built_transports[0].is_closed is True
        assert built_transports[1].is_closed is False
        assert browser.metadata()["remote_session_id"] == "rem-sess-2"
        assert browser.is_alive() is True
    finally:
        browser.close()

    assert [s.session_id for s in provider.closed] == ["rem-sess-1", "rem-sess-2"]
    assert browser.is_alive() is False


def test_remote_kit_browser_close_releases_provider_session_even_when_browser_session_close_throws(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PLAYWRIGHT_MCP_ENABLED_ENV, "0")
    cfg = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
    )
    provider = _FakeCloudProvider(cfg, api_key="bb_key", work_dir=tmp_path / "w0")
    browser = RemoteKitBrowser(
        provider=provider,
        cfg=cfg,
        directory=tmp_path / "w0",
        state_path=tmp_path / "state.json",
        transport_builder=lambda s: _FakeCdpTransport(
            s.ws_url, headers=dict(s.headers)
        ),
    )
    browser.start()
    assert browser.browser_session is not None

    def _boom_close() -> None:
        raise RuntimeError("transport teardown exploded")

    monkeypatch.setattr(browser.browser_session, "close", _boom_close)
    cdp_closed = False
    orig_cdp_close = browser.cdp_proxy.close

    def _track_cdp_close() -> None:
        nonlocal cdp_closed
        cdp_closed = True
        orig_cdp_close()

    monkeypatch.setattr(browser.cdp_proxy, "close", _track_cdp_close)

    with pytest.raises(RuntimeError, match="transport teardown exploded"):
        browser.close()

    assert [s.session_id for s in provider.closed] == ["rem-sess-1"]
    assert cdp_closed is True


def test_remote_kit_browser_module_has_zero_local_browser_imports() -> None:
    source_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "fi"
        / "alk"
        / "harness"
        / "remote_kit_browser.py"
    )
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    forbidden = {"BrowserProxy", "AdoptedBrowserShim", "SiteTls", "chromium_binary"}
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name)
    assert imported_names.isdisjoint(forbidden)


def test_remote_browser_factory_credential_and_purpose_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
    )

    # 1. Missing secret fails loud with provider_credential_missing.
    ctx_missing = _make_spawn_context(
        tmp_path,
        remote_cfg=cfg,
        secret_values={},
        secret_purposes={},
    )
    with pytest.raises(ProcessRuntimeError) as exc_missing:
        remote_browser_factory(ctx_missing)
    assert exc_missing.value.stage == "browser"
    assert exc_missing.value.code == "provider_credential_missing"
    assert exc_missing.value.domain == FailureDomain.PLATFORM_SYNC

    # 2. Wrong purpose (target_provider instead of browser_provider) fails loud without leaking secret.
    secret_val = "bb_live_NEVER_LEAK_ME_999"
    ctx_wrong_purpose = _make_spawn_context(
        tmp_path,
        remote_cfg=cfg,
        secret_values={"BROWSERBASE_API_KEY": secret_val},
        secret_purposes={"BROWSERBASE_API_KEY": SecretPurpose.TARGET_PROVIDER.value},
    )
    with pytest.raises(ProcessRuntimeError) as exc_wrong:
        remote_browser_factory(ctx_wrong_purpose)
    assert exc_wrong.value.stage == "browser"
    assert exc_wrong.value.code == "provider_credential_missing"
    assert exc_wrong.value.domain == FailureDomain.PLATFORM_SYNC
    assert secret_val not in str(exc_wrong.value)

    # 3. BYO proxy_mode enforces browser_provider purpose on proxy_url_alias too.
    cfg_byo = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
        proxy_mode=ProxyMode.BYO,
        proxy_url_alias="BYO_PROXY_URL",
    )
    ctx_bad_proxy = _make_spawn_context(
        tmp_path,
        remote_cfg=cfg_byo,
        secret_values={
            "BROWSERBASE_API_KEY": "bb_ok_key",
            "BYO_PROXY_URL": "http://user:pass@proxy.example:8080",
        },
        secret_purposes={
            "BROWSERBASE_API_KEY": SecretPurpose.BROWSER_PROVIDER.value,
            "BYO_PROXY_URL": SecretPurpose.TARGET_PROVIDER.value,
        },
    )
    with pytest.raises(ProcessRuntimeError) as exc_proxy:
        remote_browser_factory(ctx_bad_proxy)
    assert exc_proxy.value.stage == "browser"
    assert exc_proxy.value.code == "provider_credential_missing"

    # 4. remote_cdp allows an empty credential_alias.
    captured: list[_FakeCloudProvider] = []

    def _capture_provider(
        remote_cfg: RemoteBrowserConfig,
        api_key: str,
        **kwargs: Any,
    ) -> _FakeCloudProvider:
        inst = _FakeCloudProvider(remote_cfg, api_key, **kwargs)
        captured.append(inst)
        return inst

    monkeypatch.setattr(cloud_browser, "resolve", lambda _name: _capture_provider)

    cfg_cdp = RemoteBrowserConfig(
        provider="remote_cdp",
        credential_alias="",
        endpoint="wss://cdp.example.test/devtools/browser",
    )
    ctx_cdp = _make_spawn_context(
        tmp_path,
        remote_cfg=cfg_cdp,
        secret_values={},
        secret_purposes={},
    )
    make_cdp = remote_browser_factory(ctx_cdp)
    remote_browser = make_cdp(0, None)
    try:
        assert isinstance(remote_browser, RemoteKitBrowser)
        assert captured[-1].api_key == ""
    finally:
        remote_browser.close()

    # 5. Valid BYO proxy secret is forwarded to provider.
    ctx_good_byo = _make_spawn_context(
        tmp_path,
        remote_cfg=cfg_byo,
        secret_values={
            "BROWSERBASE_API_KEY": "bb_ok_key",
            "BYO_PROXY_URL": "http://user:pass@proxy.example:8080",
        },
        secret_purposes={
            "BROWSERBASE_API_KEY": SecretPurpose.BROWSER_PROVIDER.value,
            "BYO_PROXY_URL": SecretPurpose.BROWSER_PROVIDER.value,
        },
    )
    make_byo = remote_browser_factory(ctx_good_byo)
    byo_browser = make_byo(1, None)
    try:
        assert isinstance(byo_browser, RemoteKitBrowser)
        assert captured[-1].api_key == "bb_ok_key"
        assert captured[-1].proxy_url == "http://user:pass@proxy.example:8080"
        assert captured[-1].tags == {
            "alk_job": "job-remote-1",
            "alk_dispatch": "disp-remote-1",
        }
    finally:
        byo_browser.close()


def test_browser_runtime_dispatches_remote_and_logs_info_without_postgres(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(PLAYWRIGHT_MCP_ENABLED_ENV, "0")
    cfg = RemoteBrowserConfig(
        provider="browserbase",
        credential_alias="BROWSERBASE_API_KEY",
    )

    ctx_no_browser = _make_spawn_context(
        tmp_path,
        remote_cfg=cfg,
        needs_browser=False,
    )
    assert browser_runtime.browser_started(ctx_no_browser) is False

    ctx = _make_spawn_context(
        tmp_path,
        remote_cfg=cfg,
        needs_browser=True,
        secret_values={"BROWSERBASE_API_KEY": "bb_runtime_key"},
        secret_purposes={"BROWSERBASE_API_KEY": SecretPurpose.BROWSER_PROVIDER.value},
    )
    assert browser_runtime.browser_started(ctx) is True

    def _forbid_local(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "kit_browser_factory must never be called for remote_browser"
        )

    monkeypatch.setattr(browser_runtime, "kit_browser_factory", _forbid_local)
    monkeypatch.setattr(kit_browser, "chromium_binary", _forbid_local)

    created: list[RemoteKitBrowser] = []

    def _fake_remote_factory(context: SpawnContext) -> Any:
        assert context is ctx

        def _make(world_index: int, log: Any) -> RemoteKitBrowser:
            provider = _FakeCloudProvider(
                cfg,
                api_key="bb_runtime_key",
                work_dir=tmp_path / f"w{world_index}",
            )
            inst = RemoteKitBrowser(
                provider=provider,
                cfg=cfg,
                directory=tmp_path / f"w{world_index}",
                state_path=tmp_path / "browser-state" / f"w{world_index}.json",
                log=log,
                egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
                first_page="https://example.com",
                transport_builder=lambda s: _FakeCdpTransport(
                    s.ws_url, headers=dict(s.headers)
                ),
            )
            created.append(inst)
            return inst

        return _make

    monkeypatch.setattr(
        "fi.alk.harness.remote_kit_browser.remote_browser_factory",
        _fake_remote_factory,
    )

    with caplog.at_level(logging.INFO, logger=browser_runtime.logger.name):
        env = browser_runtime.world_browser_environment(ctx, 0, {})

    try:
        assert len(created) == 1
        assert ctx.browsers[0] is created[0]
        assert env[BROWSER_CDP_URL_ENV] == created[0].cdp_proxy.authed_http_url
        assert "HTTP_PROXY" not in env
        assert any(
            rec.levelno == logging.INFO and "in-memory refusal ledger" in rec.message
            for rec in caplog.records
        )
        assert not any(
            rec.levelno >= logging.WARNING and "no postgres endpoint" in rec.message
            for rec in caplog.records
        )
    finally:
        browser_runtime.close_browsers(ctx)
