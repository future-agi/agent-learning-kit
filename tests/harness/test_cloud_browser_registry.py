"""Tests for the lazy cloud browser provider registry."""

from __future__ import annotations

import pytest

from fi.alk.harness import cloud_browser
from fi.alk.harness.cloud_browser import (
    CloudBrowserProvider,
    CloudBrowserSession,
    ProviderCapabilities,
    register_provider,
    registered,
    resolve,
    unregister_provider,
)


class _DummyProvider(CloudBrowserProvider):
    name = "dummy_cloud"
    capabilities = ProviderCapabilities(
        isolated_context=True,
        recording=False,
        residential_proxy=False,
        captcha=False,
        verified_identity=False,
        max_session_s=600,
    )

    def _create(self) -> CloudBrowserSession:
        return CloudBrowserSession(
            provider=self.name,
            session_id="dummy-1",
            ws_url="wss://dummy.example/cdp?token=secret",
        )

    def _release(self, session_id: str) -> None:
        del session_id

    def _list_active(self, tag: str) -> list[str]:
        del tag
        return []


def test_registered_returns_implemented_builtin_providers() -> None:
    names = registered()
    assert isinstance(names, frozenset)
    assert names == frozenset({"browserbase", "steel", "remote_cdp"})
    assert "anchor" not in names


def test_registered_does_not_invoke_lazy_loaders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _spy(label: str):
        def _loader():
            calls.append(label)
            return _DummyProvider

        return _loader

    monkeypatch.setattr(
        cloud_browser,
        "_BUILTIN_LOADERS",
        {
            "browserbase": _spy("browserbase"),
            "steel": _spy("steel"),
            "remote_cdp": _spy("remote_cdp"),
        },
    )

    assert registered() == frozenset({"browserbase", "steel", "remote_cdp"})
    assert calls == []

    factory = resolve("steel")
    assert factory is _DummyProvider
    assert calls == ["steel"]


def test_resolve_builtin_providers_and_normalizes_name() -> None:
    from fi.alk.harness.cloud_browser.browserbase import BrowserbaseProvider
    from fi.alk.harness.cloud_browser.remote_cdp import RemoteCdpProvider
    from fi.alk.harness.cloud_browser.steel import SteelProvider

    assert resolve("browserbase") is BrowserbaseProvider
    assert resolve("  BROWSERBASE ") is BrowserbaseProvider
    assert resolve("steel") is SteelProvider
    assert resolve("remote_cdp") is RemoteCdpProvider


def test_register_and_resolve_custom_provider() -> None:
    try:
        register_provider("Custom_Cloud", _DummyProvider)
        assert "custom_cloud" in registered()
        assert resolve("custom_cloud") is _DummyProvider
    finally:
        unregister_provider("custom_cloud")
    assert "custom_cloud" not in registered()


def test_resolve_unknown_provider_fails_loud() -> None:
    with pytest.raises(KeyError, match="unknown_provider"):
        resolve("unknown_provider")


def test_register_provider_validates_inputs() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        register_provider("   ", _DummyProvider)
    with pytest.raises(TypeError, match="callable"):
        register_provider("bad_factory", "not-callable")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty"):
        resolve("")
