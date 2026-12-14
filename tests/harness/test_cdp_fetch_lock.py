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
    """Dedicated browser-session isolation allows root/agent auto-attach & resume while locking Fetch.*, protected sessions, and guarded target detach (by sessionId or targetId)."""
    refusals: list[dict[str, Any]] = []
    proxy = CdpProxy(
        transport=None,
        lock_fetch_domain=False,
        protected_target_id=lambda: "tid-main-page",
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

        # Arm Fetch lock with dedicated browser-session isolation (lock_root_auto_attach=False).
        proxy.set_lock_fetch_domain(True)
        proxy.set_lock_root_auto_attach(False)
        proxy.add_protected_session("sid-guard-browser-1")
        proxy.add_protected_session("sid-guarded-child-1")
        proxy.add_protected_target("tid-guarded-child-1")

        # 1. Agent Target.setAutoAttach & Runtime.runIfWaitingForDebugger on root/agent sessions
        #    are ALLOWED so Playwright connectOverCDP, Puppeteer, and browser-use work natively.
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.setAutoAttach",
                    "params": {
                        "autoAttach": True,
                        "waitForDebuggerOnStart": True,
                        "flatten": True,
                    },
                }
            )
            is None
        )
        assert (
            proxy._blocked_reason(
                {
                    "sessionId": "sid-agent-tab",
                    "method": "Runtime.runIfWaitingForDebugger",
                    "params": {},
                }
            )
            is None
        )

        # 2. Fetch.* & Network.setRequestInterception remain fetch_domain_locked.
        err_fetch = proxy._check_and_observe_command(
            {"id": 1, "method": "Fetch.disable", "params": {}}
        )
        assert err_fetch is not None
        assert "fetch_domain_locked" in err_fetch["error"]["message"]

        err_intercept = proxy._check_and_observe_command(
            {
                "id": 2,
                "method": "Network.setRequestInterception",
                "params": {"patterns": []},
            }
        )
        assert err_intercept is not None
        assert "fetch_domain_locked" in err_intercept["error"]["message"]

        # 3. Target.setAutoAttach & Runtime.runIfWaitingForDebugger targeting protected sessions
        #    (guard_browser_session_id or guarded child sessionId) are refused with fetch_domain_locked.
        err_auto_protected = proxy._check_and_observe_command(
            {
                "id": 3,
                "sessionId": "sid-guard-browser-1",
                "method": "Target.setAutoAttach",
                "params": {
                    "autoAttach": False,
                    "waitForDebuggerOnStart": False,
                    "flatten": True,
                },
            }
        )
        assert err_auto_protected is not None
        assert "fetch_domain_locked" in err_auto_protected["error"]["message"]

        err_resume_protected = proxy._check_and_observe_command(
            {
                "id": 4,
                "sessionId": "sid-guarded-child-1",
                "method": "Runtime.runIfWaitingForDebugger",
                "params": {},
            }
        )
        assert err_resume_protected is not None
        assert "fetch_domain_locked" in err_resume_protected["error"]["message"]

        # 4. Target.detachFromTarget on guarded child sessionId, guard browser sessionId,
        #    guarded child targetId, or main targetId -> fetch_domain_locked.
        err_detach_sid = proxy._check_and_observe_command(
            {
                "id": 5,
                "method": "Target.detachFromTarget",
                "params": {"sessionId": "sid-guarded-child-1"},
            }
        )
        assert err_detach_sid is not None
        assert "fetch_domain_locked" in err_detach_sid["error"]["message"]
        assert "guarded target session" in err_detach_sid["error"]["message"]

        err_detach_bsid = proxy._check_and_observe_command(
            {
                "id": 6,
                "method": "Target.detachFromTarget",
                "params": {"sessionId": "sid-guard-browser-1"},
            }
        )
        assert err_detach_bsid is not None
        assert "fetch_domain_locked" in err_detach_bsid["error"]["message"]

        err_detach_tid = proxy._check_and_observe_command(
            {
                "id": 7,
                "method": "Target.detachFromTarget",
                "params": {"targetId": "tid-guarded-child-1"},
            }
        )
        assert err_detach_tid is not None
        assert "fetch_domain_locked" in err_detach_tid["error"]["message"]
        assert "guarded target" in err_detach_tid["error"]["message"]

        err_detach_main_tid = proxy._check_and_observe_command(
            {
                "id": 8,
                "method": "Target.detachFromTarget",
                "params": {"targetId": "tid-main-page"},
            }
        )
        assert err_detach_main_tid is not None
        assert "fetch_domain_locked" in err_detach_main_tid["error"]["message"]

        # 5. Fallback mode (lock_root_auto_attach=True) still locks root Target.setAutoAttach & resume.
        proxy.set_lock_root_auto_attach(True)
        err_root_auto = proxy._check_and_observe_command(
            {
                "id": 9,
                "method": "Target.setAutoAttach",
                "params": {"autoAttach": False, "flatten": True},
            }
        )
        assert err_root_auto is not None
        assert "fetch_domain_locked" in err_root_auto["error"]["message"]
        err_root_resume = proxy._check_and_observe_command(
            {
                "id": 10,
                "sessionId": "sid-agent-tab",
                "method": "Runtime.runIfWaitingForDebugger",
                "params": {},
            }
        )
        assert err_root_resume is not None
        assert "fetch_domain_locked" in err_root_resume["error"]["message"]
        proxy.set_lock_root_auto_attach(False)

        assert [r["refusal_code"] for r in refusals] == ["fetch_domain_locked"] * 10
        assert [a["refusal_code"] for a in proxy.actions()] == [
            "fetch_domain_locked"
        ] * 10

        # Non-protected agent sessions and targets can still be detached normally.
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"sessionId": "sid-agent-own-1"},
                }
            )
            is None
        )
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"targetId": "tid-agent-unprotected-1"},
                }
            )
            is None
        )

        # Removing or clearing protected sessions & targets lifts the detach guard.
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
        proxy.remove_protected_target("tid-guarded-child-1")
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"targetId": "tid-guarded-child-1"},
                }
            )
            is None
        )
        proxy.add_protected_session("sid-guarded-child-2")
        proxy.add_protected_target("tid-guarded-child-2")
        proxy.clear_protected_sessions()
        proxy.clear_protected_targets()
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"sessionId": "sid-guarded-child-2"},
                }
            )
            is None
        )
        assert (
            proxy._blocked_reason(
                {
                    "method": "Target.detachFromTarget",
                    "params": {"targetId": "tid-guarded-child-2"},
                }
            )
            is None
        )
    finally:
        proxy.close()
