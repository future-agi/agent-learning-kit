"""Unit tests for CdpProxy Fetch domain lock, determinism lock, SSRF/nav fast-fail, and refusal callbacks."""

from __future__ import annotations

import threading
from typing import Any

from fi.alk.harness.browser_door import CdpProxy
from fi.alk.harness.browser_environment import BrowserEgressPolicy
from fi.alk.harness.live_web_guard import LiveWebPolicy


class _FakeDoor:
    """Minimal WorldDoor stub verifying _enqueue_door threads exact refusal codes."""

    def __init__(self) -> None:
        self.refused: list[tuple[str, str, str]] = []
        self.entered: list[str] = []

    def refuse(self, call: Any, code: str, reason: str) -> None:
        self.refused.append((str(call.name), code, reason))

    def enter(self, call: Any) -> None:
        self.entered.append(str(call.name))


def test_cdp_proxy_lock_fetch_domain_refuses_fetch_and_interception_without_cdp_blocked() -> (
    None
):
    """lock_fetch_domain=True refuses Fetch.* and Network.setRequestInterception with fetch_domain_locked (not cdp_blocked)."""
    refusals: list[dict[str, Any]] = []
    proxy = CdpProxy(
        transport=None,
        lock_fetch_domain=True,
        on_refusal=refusals.append,
    )
    try:
        locked_methods = (
            "Fetch.enable",
            "Fetch.disable",
            "Fetch.continueRequest",
            "Fetch.failRequest",
            "Fetch.continueResponse",
            "Fetch.fulfillRequest",
            "Network.setRequestInterception",
        )
        for idx, method in enumerate(locked_methods, start=1):
            err = proxy._check_and_observe_command(
                {"id": idx, "method": method, "params": {}}
            )
            assert err is not None, f"{method} must be refused when Fetch is locked"
            assert err["id"] == idx
            assert "fetch_domain_locked" in err["error"]["message"]

        actions = proxy.actions()
        assert len(actions) == len(locked_methods)
        assert all(a["refusal_code"] == "fetch_domain_locked" for a in actions)
        assert all(a["refusal_code"] != "cdp_blocked" for a in actions)

        assert len(refusals) == len(locked_methods)
        assert all(r["refusal_code"] == "fetch_domain_locked" for r in refusals)

        # Page.setBypassCSP and Network.setBypassServiceWorker remain allowed while Fetch is locked.
        assert (
            proxy._blocked_reason(
                {"method": "Page.setBypassCSP", "params": {"enabled": True}}
            )
            is None
        )
        assert (
            proxy._blocked_reason(
                {"method": "Network.setBypassServiceWorker", "params": {"bypass": True}}
            )
            is None
        )

        # Non-Fetch forbidden methods still emit cdp_blocked.
        non_fetch_err = proxy._check_and_observe_command(
            {"id": 99, "method": "Storage.getCookies", "params": {}}
        )
        assert non_fetch_err is not None
        assert proxy.actions()[-1]["refusal_code"] == "cdp_blocked"
        assert refusals[-1]["refusal_code"] == "cdp_blocked"
    finally:
        proxy.close()


def test_cdp_proxy_navigation_policy_fast_fails_ssrf_and_disallowed_hosts() -> None:
    """navigation_policy fast-fails Page.navigate & Target.createTarget SSRF and disallowed hosts before the wire."""
    refusals: list[dict[str, Any]] = []
    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=True,
        block_heavy_media=True,
    )
    proxy = CdpProxy(
        transport=None,
        lock_fetch_domain=True,
        navigation_policy=policy,
        on_refusal=refusals.append,
    )
    try:
        # Allowed site and about:blank pass.
        assert (
            proxy._blocked_reason(
                {
                    "method": "Page.navigate",
                    "params": {"url": "https://allowed.example.com/dashboard"},
                }
            )
            is None
        )
        assert (
            proxy._blocked_reason(
                {"method": "Target.createTarget", "params": {"url": "about:blank"}}
            )
            is None
        )

        # Cloud metadata IP SSRF -> ssrf_blocked on both Page.navigate and Target.createTarget.
        for cid, method in ((1, "Page.navigate"), (2, "Target.createTarget")):
            err = proxy._check_and_observe_command(
                {
                    "id": cid,
                    "method": method,
                    "params": {"url": "http://169.254.169.254/latest/meta-data/"},
                }
            )
            assert err is not None
            assert "ssrf_blocked" in err["error"]["message"]

        assert [r["refusal_code"] for r in refusals[:2]] == [
            "ssrf_blocked",
            "ssrf_blocked",
        ]
        assert [a["refusal_code"] for a in proxy.actions()[:2]] == [
            "ssrf_blocked",
            "ssrf_blocked",
        ]

        # Disallowed public host -> egress_blocked.
        err_nav = proxy._check_and_observe_command(
            {
                "id": 3,
                "method": "Page.navigate",
                "params": {"url": "https://evil.example.org/phish"},
            }
        )
        assert err_nav is not None
        assert "egress_blocked" in err_nav["error"]["message"]
        assert refusals[-1]["refusal_code"] == "egress_blocked"
        assert proxy.actions()[-1]["refusal_code"] == "egress_blocked"
    finally:
        proxy.close()


def test_cdp_proxy_lock_determinism_refuses_emulation_overrides_with_determinism_locked() -> (
    None
):
    """lock_determinism=True refuses timezone, locale, and virtual time overrides with determinism_locked."""
    refusals: list[dict[str, Any]] = []
    proxy = CdpProxy(transport=None, on_refusal=refusals.append)
    try:
        # Before locking, timezone & locale overrides are allowed by the base allowlist.
        assert (
            proxy._blocked_reason(
                {
                    "method": "Emulation.setTimezoneOverride",
                    "params": {"timezoneId": "UTC"},
                }
            )
            is None
        )
        assert (
            proxy._blocked_reason(
                {"method": "Emulation.setLocaleOverride", "params": {"locale": "en-US"}}
            )
            is None
        )

        # Enable lock dynamically (as BrowserSession.arm_determinism does).
        proxy.set_lock_determinism(True)

        locked_calls = (
            ("Emulation.setTimezoneOverride", {"timezoneId": "Asia/Tokyo"}),
            ("Emulation.setLocaleOverride", {"locale": "de-DE"}),
            ("Emulation.setVirtualTimePolicy", {"policy": "advance"}),
        )
        for cid, (method, params) in enumerate(locked_calls, start=1):
            err = proxy._check_and_observe_command(
                {"id": cid, "method": method, "params": params}
            )
            assert err is not None, (
                f"{method} must be refused when determinism is locked"
            )
            assert "determinism_locked" in err["error"]["message"]

        assert [r["refusal_code"] for r in refusals] == [
            "determinism_locked",
            "determinism_locked",
            "determinism_locked",
        ]
        assert [a["refusal_code"] for a in proxy.actions()] == [
            "determinism_locked",
            "determinism_locked",
            "determinism_locked",
        ]
    finally:
        proxy.close()


def test_cdp_proxy_document_responses_capture_bounded_and_cleared_on_release() -> None:
    """Network.responseReceived for Document populates bounded document_responses (100 cap) with filtered bot headers."""
    proxy = CdpProxy(transport=None)
    try:
        for idx in range(120):
            proxy._observe_pipe_message(
                {
                    "method": "Network.responseReceived",
                    "params": {
                        "requestId": f"doc-{idx}",
                        "type": "Document",
                        "frameId": f"frame-{idx}",
                        "response": {
                            "url": f"https://site.example.com/page/{idx}?api_key=TOP_SECRET",
                            "status": 403 if idx == 0 else 200,
                            "mimeType": "text/html",
                            "headers": {
                                "CF-Mitigated": "challenge",
                                "Server": "cloudflare",
                                "X-DataDome": "dd-1",
                                "X-PX": "px-1",
                                "X-Custom": "ignored",
                            },
                        },
                    },
                }
            )
        # Non-Document responses must NOT enter document_responses.
        proxy._observe_pipe_message(
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "img-1",
                    "type": "Image",
                    "frameId": "frame-0",
                    "response": {
                        "url": "https://site.example.com/pic.png",
                        "status": 200,
                        "mimeType": "image/png",
                        "headers": {"Server": "cloudflare"},
                    },
                },
            }
        )

        docs = proxy.document_responses()
        assert len(docs) == 100
        assert docs[0]["status"] == 403
        assert docs[0]["frame_id"] == "frame-0"
        assert "TOP_SECRET" not in docs[0]["url"]
        assert docs[0]["bot_headers"] == {
            "cf-mitigated": "challenge",
            "server": "cloudflare",
            "x-datadome": "dd-1",
            "x-px": "px-1",
        }
        # Existing network_events keeps all 121 events (under its 500 cap).
        assert len(proxy.network_events()) == 121

        # release() clears document_responses.
        proxy.release()
        assert proxy.document_responses() == []
    finally:
        proxy.close()


def test_cdp_proxy_enqueue_door_threads_specific_refusal_codes() -> None:
    """WorldDoor.refuse receives fetch_domain_locked, determinism_locked, and ssrf_blocked (never cdp_blocked)."""
    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=True,
    )
    proxy = CdpProxy(
        transport=None,
        lock_fetch_domain=True,
        lock_determinism=True,
        navigation_policy=policy,
    )
    fake_door = _FakeDoor()
    proxy.door = fake_door  # type: ignore[assignment]
    proxy._door_thread = threading.Thread(
        target=proxy._door_worker, name="test-cdp-door-writer", daemon=True
    )
    proxy._door_thread.start()
    try:
        proxy._check_and_observe_command(
            {"id": 1, "method": "Fetch.enable", "params": {}}
        )
        proxy._check_and_observe_command(
            {
                "id": 2,
                "method": "Emulation.setTimezoneOverride",
                "params": {"timezoneId": "UTC"},
            }
        )
        proxy._check_and_observe_command(
            {
                "id": 3,
                "method": "Page.navigate",
                "params": {"url": "http://169.254.169.254/latest/meta-data/"},
            }
        )
        proxy._check_and_observe_command(
            {"id": 4, "method": "Storage.getCookies", "params": {}}
        )
        proxy.flush(timeout=2.0)

        assert [(name, code) for name, code, _reason in fake_door.refused] == [
            ("Fetch.enable", "fetch_domain_locked"),
            ("Emulation.setTimezoneOverride", "determinism_locked"),
            ("Page.navigate", "ssrf_blocked"),
            ("Storage.getCookies", "cdp_blocked"),
        ]
    finally:
        proxy.close()


def test_cdp_proxy_fetch_lock_blocks_auto_attach_resume_and_guarded_child_detach() -> (
    None
):
    """lock_fetch_domain=True refuses Target.setAutoAttach, Runtime.runIfWaitingForDebugger, and Target.detachFromTarget on guarded child sessions."""
    refusals: list[dict[str, Any]] = []
    proxy = CdpProxy(
        transport=None,
        lock_fetch_domain=False,
        on_refusal=refusals.append,
    )
    try:
        # Before Fetch lock is armed, base allowlist permits Target.setAutoAttach & Runtime.runIfWaitingForDebugger.
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.setAutoAttach",
                    "params": {"autoAttach": False, "flatten": True},
                }
            )
            is None
        )
        assert (
            proxy._blocked_reason(
                {"method": "Runtime.runIfWaitingForDebugger", "params": {}}
            )
            is None
        )

        # Arm Fetch lock and register a guarded child session.
        proxy.set_lock_fetch_domain(True)
        proxy.add_protected_session("sid-guarded-child-1")

        # 1. Target.setAutoAttach -> fetch_domain_locked
        err_auto = proxy._check_and_observe_command(
            {
                "id": 1,
                "method": "Target.setAutoAttach",
                "params": {
                    "autoAttach": False,
                    "waitForDebuggerOnStart": False,
                    "flatten": True,
                },
            }
        )
        assert err_auto is not None
        assert "fetch_domain_locked" in err_auto["error"]["message"]

        # 2. Runtime.runIfWaitingForDebugger -> fetch_domain_locked
        err_resume = proxy._check_and_observe_command(
            {
                "id": 2,
                "sessionId": "sid-agent-tab",
                "method": "Runtime.runIfWaitingForDebugger",
                "params": {},
            }
        )
        assert err_resume is not None
        assert "fetch_domain_locked" in err_resume["error"]["message"]

        # 3. Target.detachFromTarget on a guarded child session -> fetch_domain_locked
        err_detach = proxy._check_and_observe_command(
            {
                "id": 3,
                "method": "Target.detachFromTarget",
                "params": {"sessionId": "sid-guarded-child-1"},
            }
        )
        assert err_detach is not None
        assert "fetch_domain_locked" in err_detach["error"]["message"]
        assert "guarded child" in err_detach["error"]["message"]

        assert [r["refusal_code"] for r in refusals] == [
            "fetch_domain_locked",
            "fetch_domain_locked",
            "fetch_domain_locked",
        ]
        assert [a["refusal_code"] for a in proxy.actions()] == [
            "fetch_domain_locked",
            "fetch_domain_locked",
            "fetch_domain_locked",
        ]

        # Non-protected agent sessions can still be detached normally.
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"sessionId": "sid-agent-own-1"},
                }
            )
            is None
        )

        # Removing or clearing the protected child session lifts the detach guard.
        proxy.remove_protected_session("sid-guarded-child-1")
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"sessionId": "sid-guarded-child-1"},
                }
            )
            is None
        )
        proxy.add_protected_session("sid-guarded-child-2")
        proxy.clear_protected_sessions()
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"sessionId": "sid-guarded-child-2"},
                }
            )
            is None
        )
    finally:
        proxy.close()
