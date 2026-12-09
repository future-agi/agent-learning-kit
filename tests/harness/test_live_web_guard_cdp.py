"""Real-Chromium and unit tests for the single-owner CDP live-web Fetch guard & refusal ledger."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import live_web_guard
from fi.alk.harness.browser_door import BrowserSession, chromium_available
from fi.alk.harness.browser_environment import BrowserEgressPolicy
from fi.alk.harness.live_web_guard import LiveWebPolicy, RequestVerdict

HAS_CHROMIUM = chromium_available()


class _FakeGuardTransport:
    """Minimal in-memory ``CdpTransport`` that records CDP calls and dispatches synthetic events."""

    def __init__(self) -> None:
        self._closed = False
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._lock = threading.Lock()
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self._call_event = threading.Event()

    @property
    def is_closed(self) -> bool:
        return self._closed

    def add_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._listeners = [cb for cb in self._listeners if cb is not fn]

    def send_raw(self, payload: dict[str, Any]) -> None:
        del payload
        if self._closed:
            raise ConnectionError("closed")

    def emit(self, msg: dict[str, Any]) -> None:
        for fn in list(self._listeners):
            fn(msg)

    def wait_for_call(
        self,
        predicate: Callable[[tuple[str, dict[str, Any], str | None]], bool],
        *,
        timeout: float = 3.0,
    ) -> tuple[str, dict[str, Any], str | None]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                for entry in self.calls:
                    if predicate(entry):
                        return entry
            self._call_event.wait(timeout=0.05)
            self._call_event.clear()
        raise AssertionError(f"timed out waiting for CDP call; observed={self.calls!r}")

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
            raise ConnectionError("closed")
        p = dict(params or {})
        with self._lock:
            self.calls.append((method, p, session_id))
            self._call_event.set()
        if method == "Browser.getVersion":
            return {"product": "FakeChrome/130"}
        if method == "Target.createBrowserContext":
            return {"browserContextId": "ctx-guard-1"}
        if method == "Target.createTarget":
            return {"targetId": "tgt-main-1"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sid-main-1"}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "tgt-main-1", "url": "about:blank"}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 42}
        if method == "Runtime.evaluate":
            return {"result": {"type": "string", "value": ""}}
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


def _start_guard_fixture_server() -> tuple[
    ThreadingHTTPServer,
    int,
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """Local HTTP fixture server serving main page, bot-challenge page, cross-origin iframe, and API endpoints."""
    lock = threading.Lock()
    received_writes: list[dict[str, Any]] = []
    received_gets: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def _host_only(self) -> str:
            return str(self.headers.get("Host") or "").split(":", 1)[0].lower()

        def do_GET(self) -> None:  # noqa: N802
            host = self._host_only()
            path = self.path.split("?", 1)[0]
            port = self.server.server_address[1]
            with lock:
                received_gets.append({"host": host, "path": path})

            if path == "/bot-challenge":
                body = (
                    "<!doctype html><html><head><title>Just a moment...</title></head>"
                    "<body><p>Verify you are human</p></body></html>"
                ).encode("utf-8")
                self.send_response(403)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("cf-mitigated", "challenge")
                self.send_header("Server", "cloudflare")
                self.send_header("X-DataDome", "protected")
                self.send_header("X-Unrelated-Header", "should-be-filtered")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/with-iframe":
                body = (
                    "<!doctype html><html><head><title>Parent With Iframe</title></head>"
                    "<body><h1>Parent Page</h1>"
                    "<script>"
                    "window.__iframeResult = null;"
                    "window.addEventListener('message', (e) => { window.__iframeResult = e.data; });"
                    "</script>"
                    f"<iframe id='child-frame' src='http://iframe.example.org:{port}/iframe-page'></iframe>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Server", "fixture-parent")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/iframe-page":
                body = (
                    "<!doctype html><html><head><title>Child Iframe</title></head>"
                    "<body><p>Child Iframe Loaded</p>"
                    "<script>"
                    "fetch('/api/iframe-write', {"
                    "  method: 'POST',"
                    "  headers: {'Content-Type': 'application/json'},"
                    "  body: JSON.stringify({source: 'child-iframe', secret: 'ok'})"
                    "}).then(async (resp) => {"
                    "  const txt = await resp.text();"
                    "  window.parent.postMessage({status: resp.status, body: txt}, '*');"
                    "}).catch((err) => {"
                    "  window.parent.postMessage({error: String(err)}, '*');"
                    "});"
                    "</script></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/with-popup":
                body = (
                    "<!doctype html><html><head><title>Opener Page</title></head>"
                    "<body><h1>Opener Page</h1>"
                    "<button id='open-popup' type='button' onclick='window.__openPopup()'>Open Popup</button>"
                    "<script>"
                    "window.__popupResults = [];"
                    "window.addEventListener('message', (e) => { window.__popupResults.push(e.data); });"
                    "window.__openPopup = () => {"
                    "  window.__popup = window.open('/popup-page', 'alk_guard_popup');"
                    "  return Boolean(window.__popup);"
                    "};"
                    "</script></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/popup-page":
                body = (
                    "<!doctype html><html><head><title>Popup Page</title></head>"
                    "<body><p>Popup Loaded</p>"
                    "<button id='post-btn' type='button' onclick='sendWrite(2)'>Post Write</button>"
                    "<script>"
                    "async function sendWrite(seq) {"
                    "  try {"
                    "    const resp = await fetch('/api/popup-write-' + seq, {"
                    "      method: 'POST',"
                    "      headers: {'Content-Type': 'application/json'},"
                    "      body: JSON.stringify({seq})"
                    "    });"
                    "    const txt = await resp.text();"
                    "    window.opener.postMessage({seq, status: resp.status, body: txt}, '*');"
                    "  } catch (err) {"
                    "    window.opener.postMessage({seq, error: String(err)}, '*');"
                    "  }"
                    "}"
                    "window.addEventListener('message', (e) => {"
                    "  if (e.data === 'post_again') sendWrite(2);"
                    "});"
                    "sendWrite(1);"
                    "</script></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = (
                "<!doctype html><html><head><title>Allowed Fixture</title></head>"
                "<body><h1 id='heading'>Allowed Fixture OK</h1></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Server", "fixture-http")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            with lock:
                received_writes.append(
                    {
                        "host": self._host_only(),
                        "path": self.path,
                        "body": raw_body,
                    }
                )
            payload = b'{"reached_server": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1]), received_writes, received_gets


def test_guard_child_session_reply_telemetry_204_ledger_cap_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unit-level contract verification for child Fetch.enable, reply sessionId, 204 telemetry, ledger cap & fail-closed."""
    transport = _FakeGuardTransport()
    session = BrowserSession(tmp_path, transport_factory=lambda: transport)
    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=True,
        block_heavy_media=True,
    )
    hook_events: list[dict[str, Any]] = []

    try:
        session.start()
        session.set_blocked_write_hook(lambda ev: hook_events.append(dict(ev)))
        session.arm_live_web_guard(policy)

        # Arming enables Fetch on main session and Target.setAutoAttach on root & main session.
        assert any(
            m == "Fetch.enable" and sid == "sid-main-1"
            for m, _p, sid in transport.calls
        )
        assert any(
            m == "Target.setAutoAttach" and p.get("waitForDebuggerOnStart") is True
            for m, p, _sid in transport.calls
        )

        # Simulate a child OOPIF iframe target attaching with waitingForDebugger=True.
        transport.emit(
            {
                "method": "Target.attachedToTarget",
                "sessionId": "sid-main-1",
                "params": {
                    "sessionId": "sid-child-iframe-1",
                    "targetInfo": {
                        "targetId": "tgt-iframe-1",
                        "type": "iframe",
                        "url": "https://iframe.example.org/embed",
                        "browserContextId": "ctx-guard-1",
                    },
                    "waitingForDebugger": True,
                },
            }
        )
        transport.wait_for_call(
            lambda c: c[0] == "Fetch.enable" and c[2] == "sid-child-iframe-1"
        )
        transport.wait_for_call(
            lambda c: c[0] == "Target.setAutoAttach" and c[2] == "sid-child-iframe-1"
        )
        transport.wait_for_call(
            lambda c: (
                c[0] == "Runtime.runIfWaitingForDebugger"
                and c[2] == "sid-child-iframe-1"
            )
        )

        # Stub decide() cleanly so this unit test exercises every verdict path deterministically.
        def _fake_decide(
            _pol: LiveWebPolicy,
            *,
            url: str,
            method: str,
            resource_type: str,
            is_main_frame: bool,
            resolved_ips: Any = (),
        ) -> RequestVerdict:
            del _pol, is_main_frame, resolved_ips
            if "explode.example.com" in url:
                raise RuntimeError("synthetic guard failure")
            if "telemetry.example.com" in url or resource_type == "Ping":
                return RequestVerdict.BLOCK_TELEMETRY_WRITE
            if "ads.example.com" in url:
                return RequestVerdict.DROP_SUBRESOURCE
            if method == "POST":
                return RequestVerdict.BLOCK_WRITE
            return RequestVerdict.CONTINUE

        monkeypatch.setattr(live_web_guard, "decide", _fake_decide)

        # 1. Child-session POST write -> hook receives post_data (with sensitive headers stripped), reply goes to child sessionId (403 write_blocked).
        transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-child-iframe-1",
                "params": {
                    "requestId": "req-child-post",
                    "resourceType": "Fetch",
                    "request": {
                        "url": "https://iframe.example.org/api/submit?token=SECRET_SHOULD_STRIP",
                        "method": "POST",
                        "headers": {
                            "Content-Type": "application/json",
                            "Authorization": "Bearer TOP_SECRET_BEARER",
                            "Proxy-Authorization": "Basic c2VjcmV0",
                            "Cookie": "session=SECRET_COOKIE",
                            "Set-Cookie": "sid=SECRET_SET_COOKIE",
                            "X-Api-Key": "sk-secret-key",
                        },
                        "postData": '{"amount":42}',
                    },
                },
            }
        )
        _, fulfill_params, fulfill_sid = transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.fulfillRequest"
                and c[1].get("requestId") == "req-child-post"
            )
        )
        assert fulfill_sid == "sid-child-iframe-1"
        assert fulfill_params["responseCode"] == 403
        assert (
            base64.b64decode(fulfill_params["body"]).decode("utf-8")
            == '{"error":"write_blocked"}'
        )
        assert len(hook_events) == 1
        assert hook_events[0]["post_data"] == '{"amount":42}'
        assert hook_events[0]["session_id"] == "sid-child-iframe-1"
        assert hook_events[0]["headers"] == {"Content-Type": "application/json"}

        # 2. Telemetry write -> 204 empty response on main sessionId.
        transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-telemetry",
                    "resourceType": "Ping",
                    "request": {
                        "url": "https://telemetry.example.com/collect",
                        "method": "POST",
                    },
                },
            }
        )
        _, tel_params, tel_sid = transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.fulfillRequest"
                and c[1].get("requestId") == "req-telemetry"
            )
        )
        assert tel_sid == "sid-main-1"
        assert tel_params["responseCode"] == 204
        assert tel_params["responseHeaders"] == []
        assert tel_params["body"] == ""

        # 3. Dropped subresource -> Fetch.failRequest(BlockedByClient).
        transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-ad",
                    "resourceType": "Script",
                    "request": {
                        "url": "https://ads.example.com/tracker.js",
                        "method": "GET",
                    },
                },
            }
        )
        _, drop_params, drop_sid = transport.wait_for_call(
            lambda c: c[0] == "Fetch.failRequest" and c[1].get("requestId") == "req-ad"
        )
        assert drop_sid == "sid-main-1"
        assert drop_params["errorReason"] == "BlockedByClient"

        # 4. Fail-closed on decide() exception: POST/Document fails closed, GET subresource continues.
        transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-err-post",
                    "resourceType": "Fetch",
                    "request": {
                        "url": "https://explode.example.com/mutate",
                        "method": "POST",
                    },
                },
            }
        )
        transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.failRequest" and c[1].get("requestId") == "req-err-post"
            )
        )
        transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-err-img",
                    "resourceType": "Image",
                    "request": {
                        "url": "https://explode.example.com/logo.png",
                        "method": "GET",
                    },
                },
            }
        )
        transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.continueRequest"
                and c[1].get("requestId") == "req-err-img"
            )
        )

        # Fetch.disable must NEVER be called while the live-web guard is armed.
        assert not any(m == "Fetch.disable" for m, _p, _sid in transport.calls)

        # 5. Refusal ledger strips URL secrets, bounds rows at 2,000, and keeps exact counts.
        snap = session.snapshot()
        assert snap["refusal_counts"]["write_blocked"] == 1
        assert snap["refusal_counts"]["telemetry_write_blocked"] == 1
        assert snap["refusal_counts"]["subresource_blocked"] == 1
        assert snap["refusal_counts"]["egress_blocked"] == 1
        write_rows = [
            r for r in snap["refusals"] if r["refusal_code"] == "write_blocked"
        ]
        assert len(write_rows) == 1
        assert write_rows[0]["session"] == "child"
        assert "SECRET_SHOULD_STRIP" not in write_rows[0]["url"]

        for idx in range(2050):
            session._record_refusal(
                "subresource_blocked",
                method="GET",
                url=f"https://ads.example.com/p/{idx}",
                resource_type="Script",
            )
        capped = session.snapshot()
        assert len(capped["refusals"]) == 2000
        assert capped["refusal_counts"]["subresource_blocked"] == 2051
        assert capped["refusals_dropped"] == 54

        # Detaching child removes it from guarded sessions.
        transport.emit(
            {
                "method": "Target.detachedFromTarget",
                "params": {"sessionId": "sid-child-iframe-1"},
            }
        )
        assert "sid-child-iframe-1" not in session._guarded_sessions
    finally:
        session.close()


@pytest.mark.skipif(not HAS_CHROMIUM, reason="alk-chromium not available")
def test_live_web_guard_real_chromium_end_to_end(tmp_path: Path) -> None:
    """Real alk-chromium E2E: nav allow/block, 403 write block + hook post_data, OOPIF iframe POST block, 204 telemetry, bot headers, reset re-arm."""
    server, port, received_writes, received_gets = _start_guard_fixture_server()
    host_overrides = {
        "allowed.example.com": "127.0.0.1",
        "blocked.example.com": "127.0.0.1",
        "iframe.example.org": "127.0.0.1",
        "www.google-analytics.com": "127.0.0.1",
    }
    session = BrowserSession(tmp_path / "live-guard", host_overrides=host_overrides)
    blocked_writes: list[dict[str, Any]] = []
    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=True,
        block_heavy_media=True,
    )

    try:
        session.start()
        session.set_blocked_write_hook(lambda ev: blocked_writes.append(dict(ev)))
        session.arm_live_web_guard(policy)

        # 1. Allowed main-frame navigation succeeds.
        session.navigate(f"http://allowed.example.com:{port}/", wait_seconds=0.3)
        assert "Allowed Fixture OK" in session.dom_text()

        # 2. Disallowed main-frame navigation is blocked (both Fetch guard & CdpProxy).
        session.navigate(f"http://blocked.example.com:{port}/", wait_seconds=0.3)
        assert not any(g["host"] == "blocked.example.com" for g in received_gets)

        # 3. Reload allowed page, then POST write -> 403 {"error":"write_blocked"} + hook receives post_data.
        session.navigate(f"http://allowed.example.com:{port}/", wait_seconds=0.3)
        post_result = session.evaluate(
            """(async () => {
                const resp = await fetch('/api/write', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({item: 'widget-99'})
                });
                return {status: resp.status, body: await resp.text()};
            })()""",
            internal=True,
        )
        assert post_result["status"] == 403
        assert json.loads(post_result["body"]) == {"error": "write_blocked"}
        assert received_writes == []
        assert any(
            ev.get("method") == "POST"
            and "/api/write" in str(ev.get("url") or "")
            and "widget-99" in str(ev.get("post_data") or "")
            for ev in blocked_writes
        )

        # 4. Telemetry write (navigator.sendBeacon -> resourceType Ping) returns 204 and never reaches server.
        sent = session.evaluate(
            "navigator.sendBeacon('/beacon', 'evt=heartbeat')",
            internal=True,
        )
        assert sent is True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if (
                session.snapshot()["refusal_counts"].get("telemetry_write_blocked", 0)
                >= 1
            ):
                break
            time.sleep(0.05)
        assert (
            session.snapshot()["refusal_counts"].get("telemetry_write_blocked", 0) >= 1
        )
        assert received_writes == []

        # 5. Cross-origin OOPIF iframe POST write is intercepted and blocked on the child sessionId.
        session.navigate(
            f"http://allowed.example.com:{port}/with-iframe", wait_seconds=0.4
        )
        iframe_result: Mapping[str, Any] | None = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            val = session.evaluate("window.__iframeResult", internal=True)
            if isinstance(val, Mapping):
                iframe_result = val
                break
            time.sleep(0.1)
        assert iframe_result is not None, "child iframe did not report fetch outcome"
        assert iframe_result.get("status") == 403
        assert json.loads(str(iframe_result.get("body") or "{}")) == {
            "error": "write_blocked"
        }
        assert received_writes == []
        assert any(
            "/api/iframe-write" in str(ev.get("url") or "")
            and "child-iframe" in str(ev.get("post_data") or "")
            and ev.get("session_id") != session._session_id
            for ev in blocked_writes
        )

        # 6. Bot-challenge Document response headers (cf-mitigated, server, x-datadome) captured in document_responses.
        session.navigate(
            f"http://allowed.example.com:{port}/bot-challenge", wait_seconds=0.3
        )
        snap = session.snapshot()
        assert snap["refusal_counts"].get("egress_blocked", 0) >= 1
        assert snap["refusal_counts"].get("write_blocked", 0) >= 2
        assert snap["refusal_counts"].get("telemetry_write_blocked", 0) >= 1
        assert any(
            r["refusal_code"] == "write_blocked" and r["session"] == "child"
            for r in snap["refusals"]
        )
        bot_docs = [
            d
            for d in snap["document_responses"]
            if "/bot-challenge" in str(d.get("url") or "")
        ]
        assert len(bot_docs) >= 1
        assert bot_docs[-1]["status"] == 403
        assert bot_docs[-1]["bot_headers"].get("cf-mitigated") == "challenge"
        assert (
            "cloudflare"
            in str(bot_docs[-1]["bot_headers"].get("server") or "").lower()
        )
        assert bot_docs[-1]["bot_headers"].get("x-datadome") == "protected"
        assert "x-unrelated-header" not in bot_docs[-1]["bot_headers"]

        # 7. reset() clears refusal ledger & document_responses AND re-arms the guard!
        session.reset()
        post_reset_snap = session.snapshot()
        assert post_reset_snap["refusals"] == []
        assert post_reset_snap["refusal_counts"] == {}
        assert post_reset_snap["document_responses"] == []

        session.navigate(f"http://allowed.example.com:{port}/", wait_seconds=0.3)
        after_reset_post = session.evaluate(
            """(async () => {
                const resp = await fetch('/api/write', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({after: 'reset'})
                });
                return {status: resp.status, body: await resp.text()};
            })()""",
            internal=True,
        )
        assert after_reset_post["status"] == 403
        assert json.loads(after_reset_post["body"]) == {"error": "write_blocked"}
        assert received_writes == []
        assert session.snapshot()["refusal_counts"].get("write_blocked", 0) == 1
    finally:
        session.close()
        server.shutdown()
        server.server_close()


def test_child_target_fetch_enable_failure_fails_closed(tmp_path: Path) -> None:
    """When Fetch.enable raises on a child target, NEVER resume it: close target, unprotect, record child_guard_failed."""

    class _FailingChildFetchTransport(_FakeGuardTransport):
        def call(
            self,
            method: str,
            params: dict[str, Any] | None = None,
            *,
            session_id: str | None = None,
            timeout: float = 15.0,
        ) -> dict[str, Any]:
            if method == "Fetch.enable" and session_id == "sid-child-fail-1":
                with self._lock:
                    self.calls.append((method, dict(params or {}), session_id))
                    self._call_event.set()
                raise RuntimeError("synthetic child Fetch.enable failure")
            return super().call(method, params, session_id=session_id, timeout=timeout)

    transport = _FailingChildFetchTransport()
    session = BrowserSession(tmp_path, transport_factory=lambda: transport)
    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=True,
    )
    try:
        session.start()
        session.arm_live_web_guard(policy)

        transport.emit(
            {
                "method": "Target.attachedToTarget",
                "sessionId": "sid-main-1",
                "params": {
                    "sessionId": "sid-child-fail-1",
                    "targetInfo": {
                        "targetId": "tgt-fail-1",
                        "type": "page",
                        "url": "https://allowed.example.com/popup",
                        "browserContextId": "ctx-guard-1",
                    },
                    "waitingForDebugger": True,
                },
            }
        )

        # Must close the unguarded child target instead of resuming it.
        transport.wait_for_call(
            lambda c: (
                c[0] == "Target.closeTarget" and c[1].get("targetId") == "tgt-fail-1"
            )
        )
        assert not any(
            m == "Runtime.runIfWaitingForDebugger" and sid == "sid-child-fail-1"
            for m, _p, sid in transport.calls
        )
        assert "sid-child-fail-1" not in session._guarded_sessions
        assert "sid-child-fail-1" not in session.proxy._protected_sessions

        snap = session.snapshot()
        assert snap["refusal_counts"]["child_guard_failed"] == 1
        assert any(
            r["refusal_code"] == "child_guard_failed" and r["session"] == "child"
            for r in snap["refusals"]
        )
    finally:
        session.close()


def test_read_only_writes_perturbation_isolated_on_simulated_and_restored_on_reset(
    tmp_path: Path,
) -> None:
    """read_only_writes honors url_contains & avoids refusal pollution on simulated sessions, and resets cleanly on live-web sessions."""
    # (a) Simulated session (no arm_live_web_guard / _base_live_web_policy is None)
    sim_transport = _FakeGuardTransport()
    sim_session = BrowserSession(
        tmp_path / "sim", transport_factory=lambda: sim_transport
    )
    try:
        sim_session.start()
        sim_session.inject_perturbation(
            "read_only_writes", url_contains="/api/orders"
        )
        assert sim_session._live_web_policy is None
        assert sim_session._base_live_web_policy is None
        assert sim_session.proxy._lock_fetch_domain is False

        # Matching URL POST -> 403 fault rule.
        sim_transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-sim-match",
                    "resourceType": "Fetch",
                    "request": {
                        "url": "https://shop.local/api/orders/123",
                        "method": "POST",
                    },
                },
            }
        )
        _, match_params, _ = sim_transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.fulfillRequest"
                and c[1].get("requestId") == "req-sim-match"
            )
        )
        assert match_params["responseCode"] == 403

        # Non-matching URL POST -> continues (honors url_contains).
        sim_transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-sim-other",
                    "resourceType": "Fetch",
                    "request": {
                        "url": "https://shop.local/api/profile",
                        "method": "POST",
                    },
                },
            }
        )
        sim_transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.continueRequest"
                and c[1].get("requestId") == "req-sim-other"
            )
        )

        # Must NOT pollute refusal_counts with write_blocked on simulated worlds.
        assert sim_session.snapshot()["refusal_counts"] == {}

        # reset() clears fault rules and leaves _live_web_policy None.
        sim_session.reset()
        assert sim_session._fetch_faults == []
        assert sim_session._live_web_policy is None
        assert any(m == "Fetch.disable" for m, _p, _sid in sim_transport.calls)
    finally:
        sim_session.close()

    # (b) Live-web session with read_only_writes=False base policy
    live_transport = _FakeGuardTransport()
    live_session = BrowserSession(
        tmp_path / "live", transport_factory=lambda: live_transport
    )
    base_policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=False,
    )
    try:
        live_session.start()
        live_session.arm_live_web_guard(base_policy)
        assert live_session._live_web_policy is not None
        assert live_session._live_web_policy.read_only_writes is False

        live_session.inject_perturbation("read_only_writes")
        assert live_session._live_web_policy.read_only_writes is True
        assert live_session._base_live_web_policy is base_policy

        live_transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-live-blocked",
                    "resourceType": "Fetch",
                    "request": {
                        "url": "https://allowed.example.com/api/submit",
                        "method": "POST",
                    },
                },
            }
        )
        _, blocked_params, _ = live_transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.fulfillRequest"
                and c[1].get("requestId") == "req-live-blocked"
            )
        )
        assert blocked_params["responseCode"] == 403
        assert live_session.snapshot()["refusal_counts"]["write_blocked"] == 1

        # reset() restores base read_only_writes=False so perturbation never leaks.
        live_session.reset()
        assert live_session._live_web_policy is not None
        assert live_session._live_web_policy.read_only_writes is False
        assert live_session.snapshot()["refusal_counts"] == {}

        live_transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-live-allowed",
                    "resourceType": "Fetch",
                    "request": {
                        "url": "https://allowed.example.com/api/submit",
                        "method": "POST",
                    },
                },
            }
        )
        live_transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.continueRequest"
                and c[1].get("requestId") == "req-live-allowed"
            )
        )
    finally:
        live_session.close()


def test_harness_bootstrap_initiator_tagging_and_counts(tmp_path: Path) -> None:
    """Refusals during harness_bootstrap() tag initiator='harness' and increment harness_refusal_counts."""
    transport = _FakeGuardTransport()
    session = BrowserSession(tmp_path, transport_factory=lambda: transport)
    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=True,
    )
    try:
        session.start()
        session.arm_live_web_guard(policy)

        with session.harness_bootstrap():
            transport.emit(
                {
                    "method": "Fetch.requestPaused",
                    "sessionId": "sid-main-1",
                    "params": {
                        "requestId": "req-bootstrap-nav",
                        "resourceType": "Document",
                        "request": {
                            "url": "https://blocked.example.org/bootstrap",
                            "method": "GET",
                        },
                    },
                }
            )
            transport.wait_for_call(
                lambda c: (
                    c[0] == "Fetch.failRequest"
                    and c[1].get("requestId") == "req-bootstrap-nav"
                )
            )

        transport.emit(
            {
                "method": "Fetch.requestPaused",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "req-agent-nav",
                    "resourceType": "Document",
                    "request": {
                        "url": "https://blocked.example.org/agent",
                        "method": "GET",
                    },
                },
            }
        )
        transport.wait_for_call(
            lambda c: (
                c[0] == "Fetch.failRequest"
                and c[1].get("requestId") == "req-agent-nav"
            )
        )

        snap = session.snapshot()
        assert snap["refusal_counts"]["egress_blocked"] == 2
        assert snap["harness_refusal_counts"]["egress_blocked"] == 1
        by_url = {r["url"]: r for r in snap["refusals"]}
        assert by_url["https://blocked.example.org/bootstrap"]["initiator"] == "harness"
        assert by_url["https://blocked.example.org/agent"]["initiator"] == "agent"

        session.reset()
        assert session.snapshot()["harness_refusal_counts"] == {}
    finally:
        session.close()


@pytest.mark.skipif(not HAS_CHROMIUM, reason="alk-chromium not available")
def test_live_web_guard_real_chromium_popup_and_cdp_lock_e2e(tmp_path: Path) -> None:
    """Real alk-chromium E2E: dedicated guard browser session isolates auto-attach, locks Fetch.* and protected sessions, and blocks Target.detachFromTarget by BOTH sessionId and targetId."""
    from aiohttp import ClientSession

    server, port, received_writes, _received_gets = _start_guard_fixture_server()
    host_overrides = {"allowed.example.com": "127.0.0.1"}
    session = BrowserSession(tmp_path / "live-p0-1", host_overrides=host_overrides)
    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=True,
        block_heavy_media=True,
    )

    async def _ws_cdp_call(
        ws: Any,
        req_id: int,
        method: str,
        params: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        frame: dict[str, Any] = {"id": req_id, "method": method, "params": params}
        if session_id:
            frame["sessionId"] = session_id
        await ws.send_json(frame)
        while True:
            msg = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
            if isinstance(msg, dict) and msg.get("id") == req_id:
                return msg

    try:
        session.start()
        session.arm_live_web_guard(policy)

        guard_bsid = session._guard_browser_session_id
        assert guard_bsid, "expected Target.attachToBrowserTarget to return a dedicated guard browser session"
        assert session.proxy._lock_root_auto_attach is False

        async def _send_proxy_commands(
            commands: list[tuple[int, str, dict[str, Any], str | None]],
        ) -> list[dict[str, Any]]:
            replies: list[dict[str, Any]] = []
            async with ClientSession() as client:
                async with client.ws_connect(session.proxy.authed_ws_url) as ws:
                    for req_id, method, params, sid in commands:
                        replies.append(
                            await _ws_cdp_call(
                                ws, req_id, method, params, session_id=sid
                            )
                        )
            return replies

        # 1. Agent root Target.setAutoAttach(autoAttach=False) is ALLOWED (Playwright/Puppeteer compatibility)
        #    and cannot disarm the harness's dedicated guard browser session; Fetch.disable & touching guard_bsid are refused.
        pre_replies = asyncio.run(
            _send_proxy_commands(
                [
                    (
                        1,
                        "Target.setAutoAttach",
                        {
                            "autoAttach": False,
                            "waitForDebuggerOnStart": False,
                            "flatten": True,
                        },
                        None,
                    ),
                    (2, "Fetch.disable", {}, None),
                    (
                        3,
                        "Target.setAutoAttach",
                        {
                            "autoAttach": False,
                            "waitForDebuggerOnStart": False,
                            "flatten": True,
                        },
                        guard_bsid,
                    ),
                    (
                        4,
                        "Target.detachFromTarget",
                        {"sessionId": guard_bsid},
                        None,
                    ),
                ]
            )
        )
        assert "error" not in pre_replies[0], f"root Target.setAutoAttach should succeed: {pre_replies[0]}"
        for reply in pre_replies[1:]:
            assert "error" in reply
            assert "fetch_domain_locked" in str(reply["error"].get("message") or "")

        # 2. Open a popup via window.open(...) -> popup STILL auto-attaches via guard_bsid and its POST is blocked (403 write_blocked).
        session.navigate(
            f"http://allowed.example.com:{port}/with-popup", wait_seconds=0.3
        )
        open_res = session.cdp_call(
            "Runtime.evaluate",
            {
                "expression": "window.__openPopup()",
                "userGesture": True,
                "returnByValue": True,
            },
            internal=True,
        )
        assert (open_res.get("result") or {}).get("value") is True

        popup_results: list[dict[str, Any]] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            val = session.evaluate("window.__popupResults", internal=True)
            if isinstance(val, list) and len(val) >= 1:
                popup_results = val
                break
            time.sleep(0.1)
        assert len(popup_results) >= 1, "popup did not report initial POST outcome"
        assert popup_results[0].get("seq") == 1
        assert popup_results[0].get("status") == 403
        assert json.loads(str(popup_results[0].get("body") or "{}")) == {
            "error": "write_blocked"
        }
        assert received_writes == []

        assert session._transport is not None
        targets = (
            session._transport.call("Target.getTargets", {}, timeout=5.0).get(
                "targetInfos"
            )
            or []
        )
        popup_targets = [
            str(info.get("targetId") or "")
            for info in targets
            if "/popup-page" in str(info.get("url") or "")
        ]
        assert len(popup_targets) >= 1, f"popup target not found in targets={targets!r}"
        popup_tid = popup_targets[0]
        with session._guarded_sessions_lock:
            popup_sid = session._guarded_targets.get(popup_tid)
        assert popup_sid, f"popup target {popup_tid!r} was not registered in _guarded_targets"

        # 3. Agent attempting Target.detachFromTarget by EITHER sessionId OR targetId is refused with fetch_domain_locked.
        detach_replies = asyncio.run(
            _send_proxy_commands(
                [
                    (5, "Target.detachFromTarget", {"sessionId": popup_sid}, None),
                    (6, "Target.detachFromTarget", {"targetId": popup_tid}, None),
                ]
            )
        )
        for detach_reply in detach_replies:
            assert "error" in detach_reply
            assert "fetch_domain_locked" in str(
                detach_reply["error"].get("message") or ""
            )
        # Disconnecting the agent WebSocket must also keep the popup session and target guarded.
        with session._guarded_sessions_lock:
            assert popup_sid in session._guarded_sessions
            assert session._guarded_targets.get(popup_tid) == popup_sid

        # 4. Subsequent POST inside the popup is STILL blocked with 403 write_blocked and never reaches the server.
        session.evaluate("window.__popup.postMessage('post_again', '*')", internal=True)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            val = session.evaluate("window.__popupResults", internal=True)
            if isinstance(val, list) and len(val) >= 2:
                popup_results = val
                break
            time.sleep(0.1)
        assert len(popup_results) >= 2, "popup did not report second POST outcome"
        assert popup_results[1].get("seq") == 2
        assert popup_results[1].get("status") == 403
        assert json.loads(str(popup_results[1].get("body") or "{}")) == {
            "error": "write_blocked"
        }
        assert received_writes == []

        snap = session.snapshot()
        assert snap["refusal_counts"].get("fetch_domain_locked", 0) >= 5
        assert snap["refusal_counts"].get("write_blocked", 0) >= 2
    finally:
        session.close()
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(not HAS_CHROMIUM, reason="alk-chromium not available")
def test_live_web_guard_playwright_connect_over_cdp_and_popup_post_e2e(
    tmp_path: Path,
) -> None:
    """Real alk-chromium + Playwright connect_over_cdp E2E: Playwright connects natively while live-web guard still blocks popup POSTs and refuses Target.detachFromTarget {targetId}."""
    playwright = pytest.importorskip("playwright.sync_api")
    from aiohttp import ClientSession

    server, port, received_writes, _received_gets = _start_guard_fixture_server()
    host_overrides = {"allowed.example.com": "127.0.0.1"}
    session = BrowserSession(tmp_path / "live-pw-cdp", host_overrides=host_overrides)
    policy = LiveWebPolicy(
        egress_policy=BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
        allowed_sites=("allowed.example.com",),
        read_only_writes=True,
        block_heavy_media=True,
    )

    def _probe_detach_target_by_id(ws_url: str, target_id: str) -> dict[str, Any]:
        box: dict[str, Any] = {}

        async def _run() -> dict[str, Any]:
            async with ClientSession() as client:
                async with client.ws_connect(ws_url) as ws:
                    await ws.send_json(
                        {
                            "id": 42,
                            "method": "Target.detachFromTarget",
                            "params": {"targetId": target_id},
                        }
                    )
                    while True:
                        msg = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
                        if isinstance(msg, dict) and msg.get("id") == 42:
                            return msg

        def _thread_main() -> None:
            try:
                box["reply"] = asyncio.run(_run())
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc

        t = threading.Thread(target=_thread_main, daemon=True)
        t.start()
        t.join(timeout=15.0)
        if t.is_alive():
            raise TimeoutError("Target.detachFromTarget WS probe timed out")
        if "error" in box:
            raise box["error"]
        return box["reply"]

    try:
        session.start()
        session.arm_live_web_guard(policy)
        assert session._guard_browser_session_id

        with playwright.sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(session.proxy.authed_http_url)
            try:
                assert browser.contexts, "Playwright connect_over_cdp returned no browser contexts"
                ctx = browser.contexts[0]
                page = ctx.pages[0] if ctx.pages else ctx.new_page()

                # 1. Playwright navigates cleanly and opens the popup (which immediately fires POST /api/popup-write-1).
                page.goto(
                    f"http://allowed.example.com:{port}/with-popup", wait_until="load"
                )
                with page.expect_popup(timeout=10_000) as popup_info:
                    page.click("#open-popup")
                popup = popup_info.value
                popup.wait_for_load_state("load", timeout=10_000)

                popup_results: list[dict[str, Any]] = []
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    val = page.evaluate("window.__popupResults")
                    if isinstance(val, list) and len(val) >= 1:
                        popup_results = val
                        break
                    time.sleep(0.1)
                assert len(popup_results) >= 1, "popup did not report initial POST outcome"
                assert popup_results[0].get("seq") == 1
                assert popup_results[0].get("status") == 403
                assert json.loads(str(popup_results[0].get("body") or "{}")) == {
                    "error": "write_blocked"
                }
                assert received_writes == []

                # 2. Target.detachFromTarget {targetId: popup_tid} over CdpProxy is refused with fetch_domain_locked.
                assert session._transport is not None
                targets = (
                    session._transport.call("Target.getTargets", {}, timeout=5.0).get(
                        "targetInfos"
                    )
                    or []
                )
                popup_tids = [
                    str(info.get("targetId") or "")
                    for info in targets
                    if "/popup-page" in str(info.get("url") or "")
                ]
                assert len(popup_tids) >= 1, f"popup target missing from targets={targets!r}"
                popup_tid = popup_tids[0]

                detach_reply = _probe_detach_target_by_id(
                    session.proxy.authed_ws_url, popup_tid
                )
                assert "error" in detach_reply
                assert "fetch_domain_locked" in str(
                    detach_reply["error"].get("message") or ""
                )

                # 3. Playwright triggers a second POST inside the popup -> STILL blocked with 403 write_blocked!
                popup.click("#post-btn")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    val = page.evaluate("window.__popupResults")
                    if isinstance(val, list) and len(val) >= 2:
                        popup_results = val
                        break
                    time.sleep(0.1)
                assert len(popup_results) >= 2, "popup did not report second POST outcome"
                assert popup_results[1].get("seq") == 2
                assert popup_results[1].get("status") == 403
                assert json.loads(str(popup_results[1].get("body") or "{}")) == {
                    "error": "write_blocked"
                }
                assert received_writes == []
            finally:
                browser.close()

        snap = session.snapshot()
        assert snap["refusal_counts"].get("write_blocked", 0) >= 2
        assert snap["refusal_counts"].get("fetch_domain_locked", 0) >= 1
    finally:
        session.close()
        server.shutdown()
        server.server_close()
