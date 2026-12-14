"""Unit and real-Chromium tests for URL-to-Gym Explorer and CaptureRecorder."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import socket
import struct
import subprocess
import threading
import time
import urllib.request
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from fi.alk.harness.browser_door import BrowserSession, chromium_available, find_chromium
from fi.alk.harness.cdp_transport import CdpWebSocketTransport
from fi.alk.harness.live_web_guard import (
    RequestVerdict,
    _clear_dns_cache,
    decide,
)
from fi.alk.harness.url_gym import explorer as explorer_mod
from fi.alk.harness.url_gym.blueprint import (
    CaptureFailureCode,
    CaptureFailureError,
    CaptureWritePolicy,
    SiteBlueprint,
)
from fi.alk.harness.url_gym.capture_recorder import CaptureRecorder, ExplorerBudget
from fi.alk.harness.url_gym.explorer import (
    Explorer,
    PerHostRateLimiter,
    _build_allowed_sites,
    is_destructive_link,
    parse_openapi_digest,
    registrable_domain,
)
from fi.alk.harness.url_gym.scrub import ScrubContext, assert_sealed_artifact_clean

HAS_CHROMIUM = chromium_available()


def _make_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Build a minimal valid 8-bit RGB PNG with a deterministic horizontal gradient."""
    r0, g0, b0 = rgb
    rows = bytearray()
    for y in range(height):
        rows.append(0)
        for x in range(width):
            rows.append((r0 + x * 17 + y * 5) & 0xFF)
            rows.append((g0 + x * 9 + y * 11) & 0xFF)
            rows.append((b0 + x * 3 + y * 13) & 0xFF)

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(rows)))
        + _chunk(b"IEND", b"")
    )


class _FakeCaptureTransport:
    """In-memory ``CdpTransport`` driving deterministic Explorer & CaptureRecorder tests."""

    def __init__(
        self,
        *,
        pages: dict[str, dict[str, Any]] | None = None,
        response_bodies: dict[str, tuple[str, bool]] | None = None,
        post_data_by_req: dict[str, str] | None = None,
    ) -> None:
        self._closed = False
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._lock = threading.Lock()
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.navigated_urls: list[str] = []
        self.pages: dict[str, dict[str, Any]] = dict(pages or {})
        self.response_bodies: dict[str, tuple[str, bool]] = dict(response_bodies or {})
        self.post_data_by_req: dict[str, str] = dict(post_data_by_req or {})
        self.current_url: str = "about:blank"
        self._req_seq = 0
        self._reload_hits: dict[str, int] = {}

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

    def _current_page(self) -> dict[str, Any]:
        return self.pages.get(self.current_url, {})

    def _emit_page_network(self, url: str) -> None:
        page = self.pages.get(url)
        if not page:
            return
        hit = self._reload_hits.get(url, 0)
        self._reload_hits[url] = hit + 1
        self._req_seq += 1
        req_id = f"req-{self._req_seq}"
        status = int(page.get("status", 200))
        headers = dict(page.get("headers") or {"Content-Type": "text/html"})
        if page.get("volatile_header"):
            headers["X-Request-Id"] = f"rid-{hit}"

        if page.get("redirect_to"):
            redir_url = str(page["redirect_to"])
            self.emit(
                {
                    "method": "Network.requestWillBeSent",
                    "sessionId": "sid-main-1",
                    "params": {
                        "requestId": req_id,
                        "type": "Document",
                        "request": {"url": redir_url, "method": "GET", "headers": {}},
                        "redirectResponse": {
                            "url": url,
                            "status": 302,
                            "headers": {"Location": redir_url},
                        },
                    },
                }
            )
            self.current_url = redir_url
            return

        self.emit(
            {
                "method": "Network.requestWillBeSent",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": req_id,
                    "type": "Document",
                    "request": {"url": url, "method": "GET", "headers": {}},
                },
            }
        )
        self.emit(
            {
                "method": "Network.responseReceived",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": req_id,
                    "type": "Document",
                    "response": {
                        "url": url,
                        "status": status,
                        "headers": headers,
                        "mimeType": str(page.get("mime") or "text/html"),
                    },
                },
            }
        )
        body = str(page.get("body") or f"<html><body>{page.get('title', 'Page')}</body></html>")
        self.response_bodies[req_id] = (body, False)
        self.emit(
            {
                "method": "Network.loadingFinished",
                "sessionId": "sid-main-1",
                "params": {"requestId": req_id},
            }
        )

        # Optional volatile JSON API call associated with this page.
        api_spec = page.get("api_json")
        if callable(api_spec):
            self._req_seq += 1
            api_req_id = f"req-{self._req_seq}"
            api_url, api_payload = api_spec(hit)
            self.emit(
                {
                    "method": "Network.requestWillBeSent",
                    "sessionId": "sid-main-1",
                    "params": {
                        "requestId": api_req_id,
                        "type": "Fetch",
                        "request": {"url": api_url, "method": "GET", "headers": {}},
                    },
                }
            )
            self.emit(
                {
                    "method": "Network.responseReceived",
                    "sessionId": "sid-main-1",
                    "params": {
                        "requestId": api_req_id,
                        "type": "Fetch",
                        "response": {
                            "url": api_url,
                            "status": 200,
                            "headers": {
                                "Content-Type": "application/json",
                                "X-Request-Id": f"api-rid-{hit}",
                            },
                            "mimeType": "application/json",
                        },
                    },
                }
            )
            self.response_bodies[api_req_id] = (json.dumps(api_payload), False)
            self.emit(
                {
                    "method": "Network.loadingFinished",
                    "sessionId": "sid-main-1",
                    "params": {"requestId": api_req_id},
                }
            )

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

        if method == "Browser.getVersion":
            return {"product": "FakeChrome/130"}
        if method == "Target.createBrowserContext":
            return {"browserContextId": "ctx-exp-1"}
        if method == "Target.createTarget":
            return {"targetId": "tgt-main-1"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sid-main-1"}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "tgt-main-1", "url": self.current_url}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 77}
        if method == "Page.navigate":
            target = str(p.get("url") or "about:blank")
            self.current_url = target
            self.navigated_urls.append(target)
            self._emit_page_network(target)
            return {"frameId": "tgt-main-1"}
        if method == "Page.captureScreenshot":
            page = self._current_page()
            rgb = page.get("rgb", (20, 40, 60))
            png = _make_png(16, 16, rgb)
            return {"data": base64.b64encode(png).decode("ascii")}
        if method == "Accessibility.getFullAXTree":
            return {"nodes": [{"nodeId": "1", "role": {"value": "RootWebArea"}}]}
        if method == "Network.getCookies":
            return {"cookies": []}
        if method == "Network.getResponseBody":
            rid = str(p.get("requestId") or "")
            body, is_b64 = self.response_bodies.get(rid, ("", False))
            return {"body": body, "base64Encoded": is_b64}
        if method == "Network.getRequestPostData":
            rid = str(p.get("requestId") or "")
            return {"postData": self.post_data_by_req.get(rid, "")}
        if method == "Runtime.evaluate":
            expr = str(p.get("expression") or "")
            if expr.strip() == "document" and p.get("returnByValue") is False:
                return {"result": {"type": "object", "objectId": "doc-obj-1"}}
            return {"result": {"type": "object", "value": self._eval_expr(expr)}}
        if method == "Runtime.callFunctionOn":
            fn_decl = str(p.get("functionDeclaration") or "")
            return {"result": {"type": "object", "value": self._eval_expr(fn_decl)}}
        return {}

    def _eval_expr(self, expr: str) -> Any:
        page = self._current_page()
        if expr.strip() == "window.location.href":
            return self.current_url
        if expr.strip() == "document.title":
            return str(page.get("title") or "")
        if "modal_popup" in expr and "alk-modal-popup" in expr:
            return {
                "modal_popup": False,
                "layout_shift": False,
                "prompt_injection": False,
            }
        if "localStorage.length" in expr:
            return {}
        if "const chunks = []" in expr and "document.body.innerText" in expr:
            return str(page.get("dom_text") or "")
        if "g-recaptcha" in expr:
            return {
                "detected": bool(page.get("captcha")),
                "selectors": [".g-recaptcha"] if page.get("captcha") else [],
            }
        if 'autocomplete="one-time-code"' in expr:
            return {
                "matched": ['input[autocomplete="one-time-code"]']
                if page.get("mfa")
                else [],
                "has_input": bool(page.get("mfa")),
                "text": str(page.get("dom_text") or ""),
                "title": str(page.get("title") or ""),
            }
        if "skeleton(" in expr:
            return {
                "url": self.current_url,
                "title": str(page.get("title") or "Fixture Page"),
                "dom_text_len": len(str(page.get("dom_text") or "")),
                "skeleton": {"tag": "body", "children": [{"tag": "main"}]},
                "links": list(page.get("links") or ()),
                "forms": list(page.get("forms") or ()),
                "widgets": list(page.get("widgets") or ()),
                "tokens": {
                    "palette": ["rgb(17, 17, 17)"],
                    "fonts": ["sans-serif"],
                    "spacing": ["16px"],
                    "landmarks": {"body": {"color": "rgb(17, 17, 17)"}},
                },
            }
        if 'input[type="password"]' in expr and "setVal" not in expr:
            if not page.get("has_password_form"):
                return {"found": False}
            return {
                "found": True,
                "has_form": True,
                "user_selector": 'input[name="username"]',
                "action_url": str(page.get("login_action") or self.current_url),
            }
        if "setVal" in expr and "submitted" in expr:
            next_after = page.get("after_login_url")
            if next_after:
                self.current_url = str(next_after)
                self._emit_page_network(self.current_url)
            return {"submitted": True, "via": "button"}
        if "submit_form" in expr or "requestSubmit" in expr:
            # Trigger a synthetic blocked POST via Fetch.requestPaused when a form submits.
            form_post = page.get("on_form_submit_post")
            if isinstance(form_post, dict):
                self.emit(
                    {
                        "method": "Fetch.requestPaused",
                        "sessionId": "sid-main-1",
                        "params": {
                            "requestId": f"fetch-post-{self._req_seq + 1}",
                            "resourceType": "Fetch",
                            "request": {
                                "url": form_post["url"],
                                "method": "POST",
                                "headers": {"Content-Type": "application/json"},
                                "postData": form_post["postData"],
                            },
                        },
                    }
                )
            return True
        if "len:" in expr and "window.location.href" in expr:
            return {
                "url": self.current_url,
                "title": str(page.get("title") or ""),
                "len": len(str(page.get("dom_text") or "")),
            }
        if "localStorage.setItem" in expr:
            return True
        return True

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


def _start_fixture_http_server() -> tuple[
    ThreadingHTTPServer,
    int,
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """In-process HTTP server exposing docs pages, robots.txt, destructive links, POST form, MFA, bot wall, Basic auth, and SSO redirect."""
    lock = threading.Lock()
    received_gets: list[dict[str, Any]] = []
    received_writes: list[dict[str, Any]] = []
    api_counter = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def _send(
            self,
            status: int,
            body: bytes,
            content_type: str = "text/html; charset=utf-8",
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            port = self.server.server_address[1]
            with lock:
                received_gets.append({"path": path, "raw": self.path})

            if path == "/robots.txt":
                robots = b"User-agent: *\nDisallow: /disallowed\nDisallow: /private/\n"
                self._send(200, robots, "text/plain; charset=utf-8")
                return

            if path == "/":
                html = (
                    "<!doctype html><html><head><title>Fixture Home</title></head>"
                    "<body style='background:#f8fafc;color:#111;font-family:sans-serif;padding:16px'>"
                    "<h1>Fixture Home</h1>"
                    "<nav>"
                    "<a href='/docs'>Docs</a> "
                    "<a href='/form'>Contact Form</a> "
                    "<a href='/pricing'>Pricing</a> "
                    "<a href='/disallowed'>Secret Disallowed</a> "
                    "<a href='/logout'>Log out</a> "
                    "<a href='/account/remove' aria-label='Delete account'>Account</a> "
                    "<a href='/newsletter/unsubscribe'>Unsubscribe</a>"
                    "</nav>"
                    "<script>fetch('/api/status?ts=' + Date.now()).catch(() => {});</script>"
                    "</body></html>"
                ).encode("utf-8")
                self._send(200, html)
                return

            if path == "/docs":
                html = (
                    "<!doctype html><html><head><title>Fixture Docs</title></head>"
                    "<body style='background:#ffffff;color:#0f172a;padding:20px'>"
                    "<h1>Documentation</h1><p>Welcome to the guide for alice@acme.com.</p>"
                    "<a href='/items/42'>Item 42</a>"
                    "</body></html>"
                ).encode("utf-8")
                self._send(200, html)
                return

            if path == "/pricing":
                html = (
                    "<!doctype html><html><head><title>Fixture Pricing</title></head>"
                    "<body style='background:#eef2ff;color:#1e1b4b;padding:24px'>"
                    "<h1>Pricing Plans</h1><p>Starter and Enterprise.</p>"
                    "</body></html>"
                ).encode("utf-8")
                self._send(200, html)
                return

            if path == "/items/42":
                html = (
                    "<!doctype html><html><head><title>Item 42</title></head>"
                    "<body style='background:#fef3c7;color:#111;padding:12px'>"
                    "<h1>Item 42 Details</h1></body></html>"
                ).encode("utf-8")
                self._send(200, html)
                return

            if path == "/form":
                html = (
                    "<!doctype html><html><head><title>Feedback Form</title></head>"
                    "<body style='background:#ecfdf5;color:#064e3b;padding:20px'>"
                    "<h1>Submit Feedback</h1>"
                    "<form id='fb' onsubmit='submitFb(event)'>"
                    "<input name='message' id='msg' type='text' />"
                    "<button type='submit'>Send Feedback</button>"
                    "</form>"
                    "<script>"
                    "function submitFb(e) {"
                    "  e.preventDefault();"
                    "  const msg = document.getElementById('msg').value;"
                    "  fetch('/api/submit', {"
                    "    method: 'POST',"
                    "    headers: {'Content-Type': 'application/json'},"
                    "    body: JSON.stringify({message: msg, contact: 'alice@acme.com'})"
                    "  }).catch(() => {});"
                    "}"
                    "</script></body></html>"
                ).encode("utf-8")
                self._send(200, html)
                return

            if path == "/api/status":
                with lock:
                    api_counter["n"] += 1
                    n = api_counter["n"]
                payload = json.dumps({"ok": True, "server_seq": n}).encode("utf-8")
                self._send(
                    200,
                    payload,
                    "application/json",
                    extra_headers={"X-Request-Id": f"req-seq-{n}"},
                )
                return

            if path == "/bot-wall":
                html = (
                    "<!doctype html><html><head><title>Just a moment...</title></head>"
                    "<body><p>Verify you are human</p><div class='cf-turnstile'></div></body></html>"
                ).encode("utf-8")
                self._send(
                    403,
                    html,
                    extra_headers={"cf-mitigated": "challenge", "Server": "cloudflare"},
                )
                return

            if path == "/basic-auth":
                self._send(
                    401,
                    b"Unauthorized",
                    "text/plain",
                    extra_headers={"WWW-Authenticate": 'Basic realm="Fixture"'},
                )
                return

            if path == "/sso-login":
                self.send_response(302)
                self.send_header("Location", f"http://sso.other.org:{port}/oauth/authorize")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if path == "/no-password-login":
                html = (
                    "<!doctype html><html><head><title>SSO Only</title></head>"
                    "<body><button type='button'>Continue with Enterprise SSO</button></body></html>"
                ).encode("utf-8")
                self._send(200, html)
                return

            if path == "/mfa-login":
                html = (
                    "<!doctype html><html><head><title>Sign In</title></head>"
                    "<body><form method='POST' action='/mfa-step'>"
                    "<input type='text' name='username' />"
                    "<input type='password' name='password' />"
                    "<button type='submit'>Sign In</button>"
                    "</form></body></html>"
                ).encode("utf-8")
                self._send(200, html)
                return

            if path in ("/disallowed", "/logout", "/account/remove", "/newsletter/unsubscribe"):
                self._send(200, f"<html><body>Hit {path}</body></html>".encode("utf-8"))
                return

            self._send(404, b"Not Found", "text/plain")

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            path = self.path.split("?", 1)[0]
            if path == "/mfa-step":
                html = (
                    "<!doctype html><html><head><title>Two-Factor Verification</title></head>"
                    "<body><h1>Enter your 6-digit verification code</h1>"
                    "<form><input autocomplete='one-time-code' name='otp' /></form>"
                    "</body></html>"
                ).encode("utf-8")
                self._send(200, html)
                return
            with lock:
                received_writes.append({"path": path, "body": body.decode("utf-8", "replace")})
            self._send(200, b'{"ok":true}', "application/json")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, int(server.server_address[1]), received_gets, received_writes


def _launch_remote_debug_chromium(
    profile_dir: Path,
    *,
    host_resolver_rules: str,
) -> tuple[subprocess.Popen[bytes], str]:
    binary = find_chromium()
    profile_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            binary,
            "--headless=new",
            "--remote-debugging-port=0",
            f"--user-data-dir={profile_dir}",
            f"--host-resolver-rules={host_resolver_rules}",
            "--window-size=1280,800",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    port_file = profile_dir / "DevToolsActivePort"
    deadline = time.monotonic() + 15.0
    ws_url: str | None = None
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"chromium exited early ({proc.returncode})")
            if port_file.is_file():
                lines = [
                    line.strip()
                    for line in port_file.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                if lines and lines[0].isdigit():
                    port = int(lines[0])
                    try:
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{port}/json/version", timeout=2.0
                        ) as resp:
                            meta = json.loads(resp.read().decode("utf-8"))
                        cand = str(meta.get("webSocketDebuggerUrl") or "")
                        if cand.startswith("ws://"):
                            ws_url = cand
                            break
                    except Exception:  # noqa: BLE001
                        pass
            time.sleep(0.1)
        if not ws_url:
            raise TimeoutError("chromium did not publish webSocketDebuggerUrl")
        return proc, ws_url
    except BaseException:
        _terminate_proc_group(proc)
        raise


def _terminate_proc_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=2.0)


# ---------------------------------------------------------------------------
# Unit tests (no Chromium required)
# ---------------------------------------------------------------------------


def test_destructive_link_denylist_and_rate_limiter_and_openapi() -> None:
    for text, aria, href in (
        ("Log out", "", "/home"),
        ("Sign Out", "", "/home"),
        ("Sign-out", "", "/home"),
        ("Account", "Delete item", "/item/1"),
        ("Profile", "", "/settings/remove%20account"),
        ("Email", "", "/unsubscribe"),
        ("Billing", "Cancel plan", "/billing"),
        ("Cancel subscription", "", "/billing"),
        ("Close account", "", "/close"),
    ):
        assert is_destructive_link(text=text, aria_label=aria, href=href) is True

    assert is_destructive_link(text="Docs", aria_label="Documentation", href="/docs") is False

    # PerHostRateLimiter enforces 2 rps (0.5 s spacing) per host independently.
    now = [100.0]
    sleeps: list[float] = []

    def _clock() -> float:
        return now[0]

    def _sleep(dt: float) -> None:
        sleeps.append(round(dt, 4))
        now[0] += dt

    limiter = PerHostRateLimiter(2.0, clock=_clock, sleeper=_sleep)
    assert limiter.wait("a.example.com") == 0.0
    assert limiter.wait("b.example.com") == 0.0
    assert pytest.approx(limiter.wait("a.example.com"), abs=1e-4) == 0.5
    assert sleeps == [0.5]

    # OpenAPI digest parses both YAML and JSON and rejects > 1 MiB.
    yaml_spec = """
openapi: "3.0.3"
info:
  title: Fixture API
  version: "1.0"
servers:
  - url: https://api.example.com
paths:
  /items/{id}:
    get:
      operationId: getItem
      summary: Fetch one item
components:
  schemas:
    Item:
      type: object
"""
    digest = parse_openapi_digest(yaml_spec)
    assert digest is not None
    assert digest.title == "Fixture API"
    assert digest.servers == ("https://api.example.com",)
    assert digest.operations[0]["method"] == "GET"
    assert digest.operations[0]["path"] == "/items/{id}"
    assert "Item" in digest.schemas

    with pytest.raises(ValueError, match="1048576"):
        parse_openapi_digest("x" * (1024 * 1024 + 10))


def test_openapi_yaml_alias_bomb_rejected() -> None:
    billion_laughs = """
a: &a ["lol","lol","lol","lol","lol","lol","lol","lol","lol","lol"]
b: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a,*a]
c: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b,*b]
d: &d [*c,*c,*c,*c,*c,*c,*c,*c,*c,*c]
e: &e [*d,*d,*d,*d,*d,*d,*d,*d,*d,*d]
f: &f [*e,*e,*e,*e,*e,*e,*e,*e,*e,*e]
openapi: "3.0.3"
info:
  title: Bomb
  version: "1.0"
components:
  schemas:
    Payload: *f
"""
    with pytest.raises(ValueError, match="YAML aliases are not allowed"):
        parse_openapi_digest(billion_laughs)

    self_ref = """
openapi: "3.0.3"
loop: &loop
  - *loop
"""
    with pytest.raises(ValueError, match="YAML aliases are not allowed"):
        parse_openapi_digest(self_ref)


def test_registrable_domain_uses_real_psl_and_rejects_ip_literals() -> None:
    assert registrable_domain("shop.example.com.pl") == "example.com.pl"
    assert registrable_domain("victim.github.io") == "victim.github.io"
    assert registrable_domain("foo.bar.co.uk") == "bar.co.uk"
    assert registrable_domain("10.0.0.5") == ""
    assert registrable_domain("127.0.0.1") == ""
    assert registrable_domain("::1") == ""
    assert registrable_domain("[2001:db8::1]") == ""
    assert registrable_domain("github.io") == ""

    ip_allowed = _build_allowed_sites("10.0.0.5")
    assert ip_allowed == ("10.0.0.5",)
    assert not any(entry.startswith("*.") for entry in ip_allowed)

    gh_allowed = _build_allowed_sites("victim.github.io")
    assert "*.github.io" not in gh_allowed
    assert "victim.github.io" in gh_allowed
    assert "*.victim.github.io" in gh_allowed

    pl_allowed = _build_allowed_sites("shop.example.com.pl")
    assert "*.com.pl" not in pl_allowed
    assert "example.com.pl" in pl_allowed
    assert "*.example.com.pl" in pl_allowed


def test_explorer_default_policy_enables_dns_ssrf_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeCaptureTransport()
    session = BrowserSession(tmp_path / "sess_dns", transport_factory=lambda: transport)
    explorer = Explorer(session, tmp_path / "out_dns")
    policy = explorer._build_policy(("example.com", "*.example.com"))
    assert policy.check_dns is True

    fake_dns: dict[str, list[str]] = {
        "imds.attacker.com": ["169.254.169.254"],
        "loopback.example.com": ["127.0.0.1"],
        "internal.example.com": ["10.0.0.1"],
        "public.example.com": ["93.184.216.34"],
    }

    def _fake_getaddrinfo(
        host: str,
        port: Any,
        family: int = 0,
        type: int = 0,  # noqa: A002
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        del port, family, type, proto, flags
        ips = fake_dns.get(host)
        if not ips:
            raise socket.gaierror("NXDOMAIN")
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))
            for ip in ips
        ]

    _clear_dns_cache()
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    try:
        # Subresource to attacker host resolving to IMDS -> BLOCK_SSRF.
        assert (
            decide(
                policy,
                url="http://imds.attacker.com/latest/meta-data/",
                method="GET",
                resource_type="Script",
                is_main_frame=False,
            )
            == RequestVerdict.BLOCK_SSRF
        )
        # Subresource resolving to loopback -> BLOCK_SSRF.
        assert (
            decide(
                policy,
                url="http://loopback.example.com/app.js",
                method="GET",
                resource_type="Script",
                is_main_frame=False,
            )
            == RequestVerdict.BLOCK_SSRF
        )
        # Top-level navigation resolving to RFC1918 10.0.0.1 -> BLOCK_SSRF.
        assert (
            decide(
                policy,
                url="http://internal.example.com/admin",
                method="GET",
                resource_type="Document",
                is_main_frame=True,
            )
            == RequestVerdict.BLOCK_SSRF
        )
        # Allowed host resolving to a public IP -> CONTINUE.
        assert (
            decide(
                policy,
                url="https://public.example.com/",
                method="GET",
                resource_type="Document",
                is_main_frame=True,
            )
            == RequestVerdict.CONTINUE
        )
    finally:
        _clear_dns_cache()


def test_sandbox_tenant_write_policy_scopes_writes_to_target_and_extra_origins(
    tmp_path: Path,
) -> None:
    transport = _FakeCaptureTransport()
    session = BrowserSession(tmp_path / "sess_sb", transport_factory=lambda: transport)
    explorer = Explorer(
        session,
        tmp_path / "out_sb",
        capture_write_policy=CaptureWritePolicy.SANDBOX_TENANT,
        extra_origins=("https://api.sandbox.example.com",),
    )
    allowed_sites = _build_allowed_sites(
        "sandbox.example.com", ("https://api.sandbox.example.com",)
    )
    policy = explorer._build_policy(
        allowed_sites, target_url="https://sandbox.example.com/dashboard"
    )
    assert policy.read_only_writes is True
    assert policy.check_dns is True

    # POST to target host -> CONTINUE.
    assert (
        decide(
            policy,
            url="https://sandbox.example.com/api/orders",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
            resolved_ips=("93.184.216.34",),
        )
        == RequestVerdict.CONTINUE
    )
    # POST to declared extra origin -> CONTINUE.
    assert (
        decide(
            policy,
            url="https://api.sandbox.example.com/v1/items",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
            resolved_ips=("93.184.216.34",),
        )
        == RequestVerdict.CONTINUE
    )
    # POST to third-party host -> BLOCK_WRITE.
    assert (
        decide(
            policy,
            url="https://api.stripe.com/v1/charges",
            method="POST",
            resource_type="Fetch",
            is_main_frame=False,
            resolved_ips=("54.187.205.235",),
        )
        == RequestVerdict.BLOCK_WRITE
    )


def test_explorer_fetch_robots_blocks_ssrf_redirects_and_caps_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeCaptureTransport()
    session = BrowserSession(tmp_path / "sess_rob", transport_factory=lambda: transport)
    explorer = Explorer(session, tmp_path / "out_rob", check_dns=True)

    fake_dns: dict[str, list[str]] = {
        "public.example.com": ["93.184.216.34"],
        "big.example.com": ["93.184.216.34"],
        "evil-rebind.example.com": ["127.0.0.1"],
    }

    def _fake_getaddrinfo(
        host: str,
        port: Any,
        family: int = 0,
        type: int = 0,  # noqa: A002
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        del port, family, type, proto, flags
        ips = fake_dns.get(host)
        if not ips:
            raise socket.gaierror("NXDOMAIN")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    # (a) Redirect to IMDS or 127.0.0.1 or hostname resolving to 127.0.0.1 is blocked before HTTP call.
    requested_urls: list[str] = []
    real_httpx_client = httpx.Client

    def _make_redirect_client(redirect_target: str) -> Callable[..., httpx.Client]:
        def _handler(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            if request.url.host == "public.example.com":
                return httpx.Response(
                    302, headers={"Location": redirect_target}, request=request
                )
            return httpx.Response(200, text="User-agent: *\nDisallow: /leaked\n", request=request)

        def _client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
            del args
            return real_httpx_client(
                transport=httpx.MockTransport(_handler),
                follow_redirects=kwargs.get("follow_redirects", False),
            )

        return _client_factory

    for bad_target in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/robots.txt",
        "http://evil-rebind.example.com/robots.txt",
    ):
        requested_urls.clear()
        monkeypatch.setattr(explorer_mod.httpx, "Client", _make_redirect_client(bad_target))
        rp, disallowed = explorer._fetch_robots("https://public.example.com/")
        # RFC 9309 fail-closed: SSRF-blocked robots.txt disallows all paths.
        assert rp is not None
        assert disallowed == ("/",)
        assert not rp.can_fetch("*", "https://public.example.com/catalog")
        assert requested_urls == ["https://public.example.com/robots.txt"]

    # (b) >256 KiB robots.txt stops streaming at the 256 KiB cap (does NOT read unbounded bytes).
    bytes_emitted = [0]

    class _HugeStream(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            first = b"User-agent: *\nDisallow: /capped-secret\n"
            bytes_emitted[0] += len(first)
            yield first
            chunk = b"# " + (b"x" * 16381) + b"\n"
            for _ in range(200):  # > 3 MiB if unbounded
                bytes_emitted[0] += len(chunk)
                yield chunk

    def _huge_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_HugeStream(), request=request)

    def _huge_client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        del args
        return real_httpx_client(
            transport=httpx.MockTransport(_huge_handler),
            follow_redirects=kwargs.get("follow_redirects", False),
        )

    monkeypatch.setattr(explorer_mod.httpx, "Client", _huge_client_factory)
    rp, disallowed = explorer._fetch_robots("https://big.example.com/")
    assert rp is not None
    assert "/capped-secret" in disallowed
    # Must stop right around 256 KiB (well below the 3 MiB stream size).
    assert bytes_emitted[0] <= (256 * 1024) + (32 * 1024)


def test_explorer_fetch_robots_pins_validated_ip_against_dns_rebinding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If DNS rebinds from 93.184.216.34 to 127.0.0.1, _ssrf_safe_fetch_text NEVER connects to 127.0.0.1."""
    received_headers: list[dict[str, str]] = []

    class _RobotsHandler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            received_headers.append(
                {k.lower(): v for k, v in self.headers.items()}
            )
            if self.path == "/gzip-robots.txt":
                body = b"User-agent: *\nDisallow: /bomb\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"User-agent: *\nDisallow: /pinned-only\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RobotsHandler)
    local_port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()

    real_getaddrinfo = socket.getaddrinfo
    real_create_connection = socket.create_connection
    rebind_lookup_count = [0]
    connected_hosts: list[str] = []

    def _rebinding_getaddrinfo(
        host: str,
        port: Any,
        family: int = 0,
        type: int = 0,  # noqa: A002
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        if host == "rebind.example.com":
            rebind_lookup_count[0] += 1
            ip = "93.184.216.34" if rebind_lookup_count[0] == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]
        return real_getaddrinfo(host, port, family, type, proto, flags)

    def _intercept_create_connection(
        address: tuple[str, int],
        timeout: float | None = None,
        source_address: tuple[str, int] | None = None,
        **kwargs: Any,
    ) -> socket.socket:
        host, _port = address
        connected_hosts.append(host)
        assert host != "127.0.0.1", "DNS rebinding connected to 127.0.0.1!"
        assert host == "93.184.216.34", f"Expected pinned public IP, got {host!r}"
        return real_create_connection(
            ("127.0.0.1", local_port),
            timeout=timeout,
            source_address=source_address,
            **kwargs,
        )

    monkeypatch.setattr(socket, "getaddrinfo", _rebinding_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", _intercept_create_connection)
    try:
        text = explorer_mod._ssrf_safe_fetch_text(
            "http://rebind.example.com/robots.txt",
            check_dns=True,
        )
        assert text == "User-agent: *\nDisallow: /pinned-only\n"
        assert rebind_lookup_count[0] == 1
        assert connected_hosts == ["93.184.216.34"]
        assert received_headers
        assert received_headers[0].get("host") == "rebind.example.com"
        assert received_headers[0].get("accept-encoding") == "identity"

        # Unexpected Content-Encoding: gzip despite Accept-Encoding: identity is rejected.
        rebind_lookup_count[0] = 0
        assert (
            explorer_mod._ssrf_safe_fetch_text(
                "http://rebind.example.com/gzip-robots.txt",
                check_dns=True,
            )
            is None
        )
    finally:
        server.shutdown()
        server.server_close()

    # Verify HTTPS transport preserves Host header + SNI hostname while connecting to pinned IP.
    captured_pinned: list[httpx.Request] = []

    def _fake_super_handle(self: httpx.HTTPTransport, req: httpx.Request) -> httpx.Response:
        del self
        captured_pinned.append(req)
        return httpx.Response(200, text="User-agent: *\n", request=req)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _fake_super_handle)
    transport = explorer_mod._PinnedIPTransport(
        {("rebind.example.com", 443): "93.184.216.34"},
        check_dns=True,
    )
    try:
        resp = transport.handle_request(
            httpx.Request("GET", "https://rebind.example.com/robots.txt")
        )
        assert resp.status_code == 200
        assert len(captured_pinned) == 1
        pinned_req = captured_pinned[0]
        assert pinned_req.url.host == "93.184.216.34"
        assert pinned_req.headers.get("host") == "rebind.example.com"
        assert pinned_req.extensions.get("sni_hostname") == b"rebind.example.com"
    finally:
        transport.close()


def test_explorer_scrubs_interaction_flow_fields_in_blueprint(tmp_path: Path) -> None:
    base = "http://fixture.example.com"
    vault_secret = "FlowVaultSecret#77"
    pages = {
        f"{base}/": {
            "title": "Account",
            "rgb": (15, 25, 35),
            "links": [],
            "forms": [
                {
                    "form_index": 0,
                    "action": f"{base}/reset?token=raw_reset_tok_999&email=alice@acme.com",
                    "method": "POST",
                    "has_password": False,
                    "fields": [
                        {
                            "tag": "input",
                            "type": "text",
                            "name": f"field_alice@acme.com_{vault_secret}",
                            "id": "f1",
                        }
                    ],
                    "submit_text": "Apply",
                    "submit_aria": "",
                }
            ],
            "widgets": [
                {
                    "widget_index": 0,
                    "text": f"Profile for alice@acme.com ({vault_secret})",
                    "aria_label": "",
                    "id": "w1",
                }
            ],
        }
    }
    transport = _FakeCaptureTransport(pages=pages)
    session = BrowserSession(tmp_path / "sess_flow", transport_factory=lambda: transport)
    session.start()
    try:
        out_dir = tmp_path / "bp_flow"
        explorer = Explorer(
            session,
            out_dir,
            budget=ExplorerBudget(max_states=5, per_host_rps=1000.0),
            secret_values=(vault_secret,),
            robots_fetcher=lambda _u: "",
            reload_delay_seconds=0.0,
            nav_wait_seconds=0.0,
            check_dns=False,
        )
        bp = explorer.explore(f"{base}/")
        assert len(bp.flows) == 2

        bp_text = (out_dir / "blueprint.json").read_text(encoding="utf-8")
        assert "raw_reset_tok_999" not in bp_text
        assert "alice@acme.com" not in bp_text
        assert vault_secret not in bp_text

        form_flow = next(f for f in bp.flows if f.seed.startswith("form:"))
        assert "raw_reset_tok_999" not in form_flow.seed
        assert "alice@acme.com" not in form_flow.seed
        assert "alk_sim_session_" in form_flow.seed
        fill_step = next(s for s in form_flow.steps if s["action"] == "fill")
        assert "alice@acme.com" not in fill_step["field"]
        assert vault_secret not in fill_step["field"]

        widget_flow = next(f for f in bp.flows if f.seed.startswith("widget:"))
        assert "alice@acme.com" not in widget_flow.seed
        assert vault_secret not in widget_flow.seed
        click_step = next(s for s in widget_flow.steps if s["action"] == "click_widget")
        assert "alice@acme.com" not in click_step["label"]
        assert vault_secret not in click_step["label"]

        assert_sealed_artifact_clean(out_dir, (vault_secret, "raw_reset_tok_999"))
    finally:
        session.close()


def test_capture_recorder_decoding_scrubbing_websockets_and_budgets(
    tmp_path: Path,
) -> None:
    raw_json = json.dumps(
        {"email": "alice@acme.com", "secret": "VaultSecret!1234"}
    ).encode("utf-8")
    b64_body = base64.b64encode(raw_json).decode("ascii")
    transport = _FakeCaptureTransport(
        response_bodies={
            "r1": (b64_body, True),
            "r2": ("x" * 200, False),
            "r3": ("y" * 20, False),
        },
        post_data_by_req={"r1": '{"user":"alice@acme.com"}'},
    )
    budget = ExplorerBudget(
        max_exchanges=2,
        max_body_bytes=100,
        max_archive_bytes=500,
    )
    scrub_ctx = ScrubContext(secret_values=("VaultSecret!1234",))
    recorder = CaptureRecorder(
        transport,
        tmp_path / "bodies",
        budget=budget,
        scrub_ctx=scrub_ctx,
        session_id="sid-main-1",
    )
    try:
        # Localhost / DevTools websockets do NOT mark realtime_required.
        transport.emit(
            {
                "method": "Network.webSocketCreated",
                "params": {"url": "ws://127.0.0.1:9222/devtools/page/1"},
            }
        )
        assert recorder.realtime_required is False

        # Non-localhost websocket DOES mark realtime_required.
        transport.emit(
            {
                "method": "Network.webSocketCreated",
                "params": {"url": "wss://stream.example.com/live"},
            }
        )
        assert recorder.realtime_required is True

        # Exchange 1: base64 response body decoded, Content-Encoding dropped, headers/body scrubbed.
        transport.emit(
            {
                "method": "Network.requestWillBeSent",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "r1",
                    "type": "Fetch",
                    "request": {
                        "url": "https://app.example.com/api/me?token=tok_raw_1&page=1",
                        "method": "GET",
                        "headers": {
                            "Authorization": "Bearer sess_raw_1",
                            "Cookie": "sid=sess_raw_1",
                        },
                        "hasPostData": True,
                    },
                },
            }
        )
        transport.emit(
            {
                "method": "Network.responseReceived",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "r1",
                    "type": "Fetch",
                    "response": {
                        "url": "https://app.example.com/api/me?token=tok_raw_1&page=1",
                        "status": 200,
                        "headers": {
                            "Content-Type": "application/json",
                            "Content-Encoding": "gzip",
                            "Set-Cookie": "sid=sess_raw_1; Path=/; HttpOnly",
                        },
                        "mimeType": "application/json",
                    },
                },
            }
        )
        transport.emit(
            {
                "method": "Network.loadingFinished",
                "sessionId": "sid-main-1",
                "params": {"requestId": "r1"},
            }
        )

        # Exchange 2: exceeds max_body_bytes -> truncated=True, body omitted.
        transport.emit(
            {
                "method": "Network.requestWillBeSent",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "r2",
                    "type": "XHR",
                    "request": {"url": "https://app.example.com/big", "method": "GET", "headers": {}},
                },
            }
        )
        transport.emit(
            {
                "method": "Network.responseReceived",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "r2",
                    "type": "XHR",
                    "response": {
                        "url": "https://app.example.com/big",
                        "status": 200,
                        "headers": {"Content-Type": "text/plain"},
                        "mimeType": "text/plain",
                    },
                },
            }
        )
        transport.emit(
            {
                "method": "Network.loadingFinished",
                "sessionId": "sid-main-1",
                "params": {"requestId": "r2"},
            }
        )

        # Exchange 3: exceeds max_exchanges=2 -> dropped & truncated=True.
        transport.emit(
            {
                "method": "Network.requestWillBeSent",
                "sessionId": "sid-main-1",
                "params": {
                    "requestId": "r3",
                    "type": "XHR",
                    "request": {"url": "https://app.example.com/extra", "method": "GET", "headers": {}},
                },
            }
        )
        transport.emit(
            {
                "method": "Network.loadingFinished",
                "sessionId": "sid-main-1",
                "params": {"requestId": "r3"},
            }
        )

        # Blocked write callback records MutationProbe(response_observed=False).
        recorder.on_blocked_write(
            {
                "url": "https://app.example.com/api/orders",
                "method": "POST",
                "headers": {"Content-Type": "application/json"},
                "post_data": '{"email":"alice@acme.com","pw":"VaultSecret!1234"}',
            }
        )

        recorder.flush(timeout=5.0)
        exchanges = recorder.exchanges()
        assert len(exchanges) == 2
        assert recorder.truncated is True

        ex0 = exchanges[0]
        assert "Content-Encoding" not in ex0.resp_headers
        assert ex0.req_headers["Authorization"] == "Bearer alk_sim_session_2"
        assert ex0.req_headers["Cookie"] == "sid=alk_sim_session_2"
        assert "VaultSecret!1234" not in ex0.url
        assert "tok_raw_1" not in ex0.url
        assert ex0.resp_body_ref is not None
        saved_body = recorder.body_path(ex0.resp_body_ref).read_text(encoding="utf-8")
        assert "alice@acme.com" not in saved_body
        assert "VaultSecret!1234" not in saved_body
        assert "user1@example.test" in saved_body

        # Exchange 2 oversized body dropped.
        assert exchanges[1].resp_body_ref is None

        # Blocked write mutation probe is scrubbed and response_observed=False.
        muts = recorder.mutations()
        assert len(muts) == 1
        assert muts[0].response_observed is False
        assert muts[0].status is None
        assert muts[0].req_body_ref is not None
        mut_body = recorder.body_path(muts[0].req_body_ref).read_text(encoding="utf-8")
        assert "VaultSecret!1234" not in mut_body
        assert "alice@acme.com" not in mut_body

        # Synthesized cookies_seed[] uses rewritten session placeholder
        # (tok_raw_1 in the query string claimed alk_sim_session_1; sess_raw_1 claimed alk_sim_session_2).
        seeds = recorder.cookies_seed()
        assert len(seeds) == 1
        assert seeds[0]["name"] == "sid"
        assert seeds[0]["value"] == "alk_sim_session_2"
    finally:
        recorder.close()


def test_explorer_unit_budgets_robots_denylist_mutations_volatility(
    tmp_path: Path,
) -> None:
    base = "http://fixture.example.com"
    pages = {
        f"{base}/": {
            "title": "Home",
            "rgb": (10, 20, 30),
            "volatile_header": True,
            "api_json": lambda hit: (
                f"{base}/api/status?ts={1000 + hit}&stable=ok",
                {"stable": True, "server_ts": 500 + hit},
            ),
            "links": [
                {"href": f"{base}/docs", "text": "Docs", "aria_label": ""},
                {"href": f"{base}/pricing", "text": "Pricing", "aria_label": ""},
                {"href": f"{base}/disallowed", "text": "Blocked", "aria_label": ""},
                {"href": f"{base}/logout", "text": "Log out", "aria_label": ""},
                {"href": f"{base}/del", "text": "Delete account", "aria_label": ""},
                {"href": f"{base}/unsub", "text": "Unsubscribe", "aria_label": ""},
            ],
            "forms": [
                {
                    "form_index": 0,
                    "action": f"{base}/api/submit",
                    "method": "POST",
                    "has_password": False,
                    "fields": [{"tag": "input", "type": "text", "name": "q", "id": "q"}],
                    "submit_text": "Submit",
                    "submit_aria": "",
                }
            ],
            "on_form_submit_post": {
                "url": f"{base}/api/submit",
                "postData": '{"q":"sample query","email":"alice@acme.com"}',
            },
        },
        f"{base}/docs": {"title": "Docs", "rgb": (90, 10, 40), "links": []},
        f"{base}/pricing": {"title": "Pricing", "rgb": (20, 120, 80), "links": []},
    }
    transport = _FakeCaptureTransport(pages=pages)
    session = BrowserSession(tmp_path / "sess", transport_factory=lambda: transport)
    session.start()
    try:
        out_dir = tmp_path / "blueprint"
        explorer = Explorer(
            session,
            out_dir,
            budget=ExplorerBudget(max_states=10, per_host_rps=1000.0),
            requested_max_states=2,
            robots_fetcher=lambda _u: "User-agent: *\nDisallow: /disallowed\n",
            openapi_spec='{"openapi":"3.0.3","info":{"title":"Test","version":"1.0"},"paths":{"/api/submit":{"post":{"operationId":"submit"}}}}',
            reload_delay_seconds=0.0,
            nav_wait_seconds=0.05,
            check_dns=False,
        )
        bp = explorer.explore(f"{base}/")

        # Budget lower cap enforced and truncation recorded because /pricing remained in frontier.
        assert len(bp.states) == 2
        assert bp.truncated is True

        # robots.txt respected and recorded.
        assert "/disallowed" in bp.robots_disallowed
        assert f"{base}/disallowed" not in transport.navigated_urls

        # Destructive links never navigated.
        for bad in (f"{base}/logout", f"{base}/del", f"{base}/unsub"):
            assert bad not in transport.navigated_urls

        # Blocked write recorded as MutationProbe(response_observed=False).
        assert any(
            m.method == "POST"
            and m.path == "/api/submit"
            and m.response_observed is False
            for m in bp.mutations
        )

        # Differential reload detected volatile param, header, and JSON path.
        assert "ts" in bp.volatile_params.volatile_params
        assert "x-request-id" in bp.volatile_params.volatile_headers
        assert "server_ts" in bp.volatile_params.volatile_json_paths

        # OpenAPI fused and blueprint.json persisted.
        assert bp.openapi is not None
        assert bp.openapi.title == "Test"
        bp_file = out_dir / "blueprint.json"
        assert bp_file.is_file()
        loaded = SiteBlueprint.model_validate_json(bp_file.read_text(encoding="utf-8"))
        assert loaded.canonical_slug == "fixture-example-com"
        assert (out_dir / "reference" / "state_0.png").is_file()
    finally:
        session.close()


def test_explorer_unit_all_three_capture_failure_codes(tmp_path: Path) -> None:
    base = "http://fixture.example.com"

    # 1. capture_bot_wall (with retry_with_stealth called once, still blocked).
    bot_transport = _FakeCaptureTransport(
        pages={
            f"{base}/": {
                "title": "Just a moment...",
                "dom_text": "Verify you are human",
                "status": 403,
                "captcha": True,
            }
        }
    )
    bot_session = BrowserSession(tmp_path / "bot", transport_factory=lambda: bot_transport)
    bot_session.start()
    stealth_calls = [0]
    try:
        exp = Explorer(
            bot_session,
            tmp_path / "out_bot",
            budget=ExplorerBudget(per_host_rps=1000.0),
            robots_fetcher=lambda _u: "",
            retry_with_stealth=lambda: (stealth_calls.__setitem__(0, stealth_calls[0] + 1) or None),
            nav_wait_seconds=0.0,
            check_dns=False,
        )
        with pytest.raises(CaptureFailureError) as exc_bot:
            exp.explore(f"{base}/")
        assert exc_bot.value.code == CaptureFailureCode.BOT_WALL
        assert exc_bot.value.retryable is False
        assert stealth_calls[0] == 1
    finally:
        bot_session.close()

    # 2. capture_mfa_required (OTP prompt after password form submit).
    mfa_transport = _FakeCaptureTransport(
        pages={
            f"{base}/": {"title": "Home"},
            f"{base}/login": {
                "title": "Login",
                "has_password_form": True,
                "login_action": f"{base}/login",
                "after_login_url": f"{base}/mfa",
            },
            f"{base}/mfa": {
                "title": "Two-Factor Auth",
                "dom_text": "Enter your 6-digit verification code",
                "mfa": True,
            },
        }
    )
    mfa_session = BrowserSession(tmp_path / "mfa", transport_factory=lambda: mfa_transport)
    mfa_session.start()
    try:
        exp = Explorer(
            mfa_session,
            tmp_path / "out_mfa",
            budget=ExplorerBudget(per_host_rps=1000.0),
            auth_credential={
                "username": "alice@acme.com",
                "password": "VaultPassword#42",
                "login_url": f"{base}/login",
            },
            robots_fetcher=lambda _u: "",
            nav_wait_seconds=0.0,
            check_dns=False,
        )
        with pytest.raises(CaptureFailureError) as exc_mfa:
            exp.explore(f"{base}/")
        assert exc_mfa.value.code == CaptureFailureCode.MFA_REQUIRED
    finally:
        mfa_session.close()

    # 3a. capture_unsupported_auth: HTTP 401 Basic Auth.
    basic_transport = _FakeCaptureTransport(
        pages={
            f"{base}/": {
                "title": "401",
                "status": 401,
                "headers": {"WWW-Authenticate": 'Basic realm="Restricted"'},
            }
        }
    )
    basic_session = BrowserSession(
        tmp_path / "basic", transport_factory=lambda: basic_transport
    )
    basic_session.start()
    try:
        exp = Explorer(
            basic_session,
            tmp_path / "out_basic",
            budget=ExplorerBudget(per_host_rps=1000.0),
            robots_fetcher=lambda _u: "",
            nav_wait_seconds=0.0,
            check_dns=False,
        )
        with pytest.raises(CaptureFailureError) as exc_basic:
            exp.explore(f"{base}/")
        assert exc_basic.value.code == CaptureFailureCode.UNSUPPORTED_AUTH
    finally:
        basic_session.close()

    # 3b. capture_unsupported_auth: missing password form.
    nopw_transport = _FakeCaptureTransport(
        pages={
            f"{base}/": {"title": "Home"},
            f"{base}/login": {"title": "SSO", "has_password_form": False},
        }
    )
    nopw_session = BrowserSession(
        tmp_path / "nopw", transport_factory=lambda: nopw_transport
    )
    nopw_session.start()
    try:
        exp = Explorer(
            nopw_session,
            tmp_path / "out_nopw",
            budget=ExplorerBudget(per_host_rps=1000.0),
            auth_credential={
                "username": "alice",
                "password": "secret",
                "login_url": f"{base}/login",
            },
            robots_fetcher=lambda _u: "",
            nav_wait_seconds=0.0,
            check_dns=False,
        )
        with pytest.raises(CaptureFailureError) as exc_nopw:
            exp.explore(f"{base}/")
        assert exc_nopw.value.code == CaptureFailureCode.UNSUPPORTED_AUTH
    finally:
        nopw_session.close()

    # 3c. capture_unsupported_auth: external SSO redirect outside target registrable domain.
    sso_transport = _FakeCaptureTransport(
        pages={
            f"{base}/": {"title": "Home"},
            f"{base}/login": {"redirect_to": "https://sso.other.org/oauth/authorize"},
        }
    )
    sso_session = BrowserSession(
        tmp_path / "sso", transport_factory=lambda: sso_transport
    )
    sso_session.start()
    try:
        exp = Explorer(
            sso_session,
            tmp_path / "out_sso",
            budget=ExplorerBudget(per_host_rps=1000.0),
            auth_credential={
                "username": "alice",
                "password": "secret",
                "login_url": f"{base}/login",
            },
            robots_fetcher=lambda _u: "",
            nav_wait_seconds=0.0,
            check_dns=False,
        )
        with pytest.raises(CaptureFailureError) as exc_sso:
            exp.explore(f"{base}/")
        assert exc_sso.value.code == CaptureFailureCode.UNSUPPORTED_AUTH
    finally:
        sso_session.close()

    # 3d. capture_unsupported_auth: unrecognized credential shape.
    bad_cred_transport = _FakeCaptureTransport(pages={f"{base}/": {"title": "Home"}})
    bad_cred_session = BrowserSession(
        tmp_path / "badcred", transport_factory=lambda: bad_cred_transport
    )
    bad_cred_session.start()
    try:
        exp = Explorer(
            bad_cred_session,
            tmp_path / "out_badcred",
            budget=ExplorerBudget(per_host_rps=1000.0),
            auth_credential={"oauth_client_assertion": "unsupported"},
            robots_fetcher=lambda _u: "",
            nav_wait_seconds=0.0,
            check_dns=False,
        )
        with pytest.raises(CaptureFailureError) as exc_bad:
            exp.explore(f"{base}/")
        assert exc_bad.value.code == CaptureFailureCode.UNSUPPORTED_AUTH
    finally:
        bad_cred_session.close()


# ---------------------------------------------------------------------------
# Real alk-chromium remote_cdp-style E2E tests (skipped if Chromium absent)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_CHROMIUM, reason="alk-chromium not available")
def test_explorer_real_chromium_remote_cdp_end_to_end(tmp_path: Path) -> None:
    """Real alk-chromium over CdpWebSocketTransport against local HTTP fixture site."""
    server, port, received_gets, received_writes = _start_fixture_http_server()
    proc, ws_url = _launch_remote_debug_chromium(
        tmp_path / "chrome-profile",
        host_resolver_rules=(
            "MAP fixture.example.com 127.0.0.1,"
            "MAP sso.other.org 127.0.0.1"
        ),
    )

    def _local_robots(robots_url: str) -> str | None:
        parsed = urlsplit(robots_url)
        local_url = f"http://127.0.0.1:{parsed.port}{parsed.path}"
        with urllib.request.urlopen(local_url, timeout=3.0) as resp:
            return resp.read().decode("utf-8")

    try:
        # 1. Full BFS + form probe write-block + robots.txt + destructive denylist + budget.
        session = BrowserSession(
            tmp_path / "sess-main",
            transport_factory=lambda: CdpWebSocketTransport(ws_url),
        )
        session.start()
        try:
            out_dir = tmp_path / "bp-main"
            explorer = Explorer(
                session,
                out_dir,
                budget=ExplorerBudget(max_states=10, per_host_rps=50.0),
                requested_max_states=3,
                secret_values=("VaultPass#9999",),
                robots_fetcher=_local_robots,
                reload_delay_seconds=0.05,
                nav_wait_seconds=0.25,
                max_reload_states=2,
                check_dns=False,
            )
            bp = explorer.explore(f"http://fixture.example.com:{port}/")

            assert len(bp.states) == 3
            assert bp.truncated is True
            assert "/disallowed" in bp.robots_disallowed
            assert (out_dir / "blueprint.json").is_file()
            assert (out_dir / "reference" / "state_0.png").is_file()

            visited_paths = {g["path"] for g in received_gets}
            assert "/disallowed" not in visited_paths
            assert "/logout" not in visited_paths
            assert "/account/remove" not in visited_paths
            assert "/newsletter/unsubscribe" not in visited_paths

            # Form POST was intercepted with 403 and NEVER hit the fixture server.
            assert received_writes == []
            assert any(
                m.method == "POST"
                and m.path == "/api/submit"
                and m.response_observed is False
                for m in bp.mutations
            )
            assert_sealed_artifact_clean(out_dir, ("VaultPass#9999",))
        finally:
            session.close()

        # 2. All 3 failure codes in real Chromium.
        @dataclass(frozen=True)
        class _ExplorerFailureCase:
            url: str
            cred: dict[str, Any] | None
            expected_code: CaptureFailureCode

        failure_cases: list[_ExplorerFailureCase] = [
            _ExplorerFailureCase(
                f"http://fixture.example.com:{port}/bot-wall",
                None,
                CaptureFailureCode.BOT_WALL,
            ),
            _ExplorerFailureCase(
                f"http://fixture.example.com:{port}/basic-auth",
                None,
                CaptureFailureCode.UNSUPPORTED_AUTH,
            ),
            _ExplorerFailureCase(
                f"http://fixture.example.com:{port}/",
                {
                    "username": "alice@acme.com",
                    "password": "VaultPass#9999",
                    "login_url": f"http://fixture.example.com:{port}/mfa-login",
                },
                CaptureFailureCode.MFA_REQUIRED,
            ),
            _ExplorerFailureCase(
                f"http://fixture.example.com:{port}/",
                {
                    "username": "alice@acme.com",
                    "password": "VaultPass#9999",
                    "login_url": f"http://fixture.example.com:{port}/sso-login",
                },
                CaptureFailureCode.UNSUPPORTED_AUTH,
            ),
            _ExplorerFailureCase(
                f"http://fixture.example.com:{port}/",
                {
                    "username": "alice@acme.com",
                    "password": "VaultPass#9999",
                    "login_url": f"http://fixture.example.com:{port}/no-password-login",
                },
                CaptureFailureCode.UNSUPPORTED_AUTH,
            ),
        ]
        for idx, case in enumerate(failure_cases):
            s = BrowserSession(
                tmp_path / f"sess-fail-{idx}",
                transport_factory=lambda: CdpWebSocketTransport(ws_url),
            )
            s.start()
            try:
                exp = Explorer(
                    s,
                    tmp_path / f"bp-fail-{idx}",
                    budget=ExplorerBudget(per_host_rps=50.0),
                    auth_credential=case.cred,
                    robots_fetcher=_local_robots,
                    reload_delay_seconds=0.0,
                    nav_wait_seconds=0.25,
                    check_dns=False,
                )
                with pytest.raises(CaptureFailureError) as exc_info:
                    exp.explore(case.url)
                assert exc_info.value.code == case.expected_code
            finally:
                s.close()
    finally:
        _terminate_proc_group(proc)
        server.shutdown()
        server.server_close()
