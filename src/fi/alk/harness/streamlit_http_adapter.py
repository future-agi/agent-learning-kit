"""HTTP bridge embedded into hosted bundles for Streamlit chat applications.

Some repositories expose their agent solely through a Streamlit chat UI (``streamlit run app.py``
using ``st.chat_input(...)`` and ``st.chat_message(...)``) with no separate HTTP API or Python
callback.  This adapter runs the unmodified Streamlit command on an internal loopback port and
bridges ALK's ``GET /health`` and ``POST /invoke`` protocol to it using **Python stdlib only**
(driving a real headless Chromium instance directly over Chrome DevTools Protocol WebSockets,
so the target repository's virtual environment needs neither ``playwright`` nor ``websockets``).
"""

from __future__ import annotations

import atexit
import base64
import json
import math
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Literal

SURFACE_SUBPROCESS_TIMEOUT_SECONDS = 540.0
DEFAULT_STREAMLIT_TIMEOUT_SECONDS = SURFACE_SUBPROCESS_TIMEOUT_SECONDS
DEFAULT_STREAMLIT_STARTUP_TIMEOUT_SECONDS = 120.0
DEFAULT_STREAMLIT_SETTLE_SECONDS = 2.0
TURN_TIMEOUT_HEADER = "X-ALK-Turn-Timeout"

_STRIP_STREAMLIT_OPTIONS = frozenset(
    {
        "--server.port",
        "--server.address",
        "--server.headless",
        "--browser.gatherUsageStats",
        "--server.fileWatcherType",
    }
)

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

_SHIM_ENV_KEYS = (
    "CHROME_PATH",
    "PUPPETEER_EXECUTABLE_PATH",
    "ALK_ADOPTED_SHIM_ACTIVE",
    "ALK_BROWSER_PROXY_URL",
    "ALK_ADOPTED_CDP_PORT",
)

_CHROMIUM_BIN_NAMES = (
    "alk-chromium",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
)

_SYSTEM_CHROMIUM_PATHS = (
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/opt/google/chrome/chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)

_CHAT_INPUT_READY_JS = """
(() => {
  const el =
    document.querySelector('[data-testid="stChatInputTextArea"]') ||
    document.querySelector('[data-testid="stChatInput"] textarea') ||
    document.querySelector('textarea[aria-label]') ||
    document.querySelector('textarea');
  if (!el) return false;
  if (el.disabled) return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
})()
"""

_FOCUS_CHAT_INPUT_JS = """
(() => {
  const el =
    document.querySelector('[data-testid="stChatInputTextArea"]') ||
    document.querySelector('[data-testid="stChatInput"] textarea') ||
    document.querySelector('textarea[aria-label]') ||
    document.querySelector('textarea');
  if (!el) return false;
  el.scrollIntoView({block: 'center'});
  el.focus();
  el.click();
  return true;
})()
"""

_CLICK_SUBMIT_IF_NONEMPTY_JS = """
(() => {
  const el =
    document.querySelector('[data-testid="stChatInputTextArea"]') ||
    document.querySelector('[data-testid="stChatInput"] textarea') ||
    document.querySelector('textarea[aria-label]') ||
    document.querySelector('textarea');
  if (!el || !el.value || !el.value.trim()) return false;
  const btn =
    document.querySelector('[data-testid="stChatInputSubmitButton"]') ||
    document.querySelector('[data-testid="stChatInput"] button');
  if (btn && !btn.disabled) {
    btn.click();
    return true;
  }
  return false;
})()
"""

_READ_STREAMLIT_STATE_JS = """
(() => {
  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };

  let running = false;
  const statusEl = document.querySelector('[data-testid="stStatusWidget"]');
  if (isVisible(statusEl)) {
    const statusText = (statusEl.innerText || '').toLowerCase();
    const stopBtn = statusEl.querySelector('button');
    if (statusText.includes('running') || (stopBtn && isVisible(stopBtn))) {
      running = true;
    }
  }
  const spinnerEl = document.querySelector('[data-testid="stSpinner"]');
  if (isVisible(spinnerEl)) {
    running = true;
  }

  const messages = [];
  for (const node of document.querySelectorAll('[data-testid="stChatMessage"]')) {
    let role = 'unknown';
    const label = (node.getAttribute('aria-label') || '').toLowerCase();
    if (
      node.querySelector('[data-testid="chatAvatarIcon-user"]') ||
      node.querySelector('[data-testid="stChatMessageAvatarUser"]') ||
      label.includes('user')
    ) {
      role = 'user';
    } else if (
      node.querySelector('[data-testid="chatAvatarIcon-assistant"]') ||
      node.querySelector('[data-testid="stChatMessageAvatarAssistant"]') ||
      label.includes('assistant')
    ) {
      role = 'assistant';
    }
    const contentEl = node.querySelector('[data-testid="stChatMessageContent"]') || node;
    const text = (contentEl.innerText || contentEl.textContent || '').trim();
    messages.push({role, text});
  }

  const exceptions = [];
  for (const excEl of document.querySelectorAll('[data-testid="stException"]')) {
    const text = (excEl.innerText || excEl.textContent || '').trim();
    if (text) exceptions.push(text);
  }

  const alerts = [];
  for (const alertEl of document.querySelectorAll('[data-testid="stAlert"], [role="alert"]')) {
    if (!isVisible(alertEl)) continue;
    const text = (alertEl.innerText || alertEl.textContent || '').trim();
    if (text) alerts.push(text);
  }

  const pageText = ((document.body && document.body.innerText) || '').trim().slice(0, 800);

  return {running, messages, exceptions, alerts, pageText};
})()
"""


def _command() -> list[str]:
    value = json.loads(os.environ["ALK_STREAMLIT_COMMAND"])
    if (
        not isinstance(value, list)
        or not value
        or not all(
            isinstance(item, str) and item and "\x00" not in item for item in value
        )
    ):
        raise RuntimeError("ALK_STREAMLIT_COMMAND must be a non-empty JSON argv array")
    return value


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def _resolve_turn_timeout(configured: float, header_value: str | None) -> float:
    if not header_value:
        return configured
    try:
        requested = float(header_value.strip())
    except ValueError:
        return configured
    if not math.isfinite(requested) or requested <= 0:
        return configured
    return min(configured, requested)


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _extract_utterance_and_thread(payload: dict[str, Any]) -> tuple[str, str]:
    thread_id = str(payload.get("thread_id") or "")
    new_message = payload.get("new_message")
    if isinstance(new_message, dict) and new_message.get("content") is not None:
        content = new_message.get("content")
        utterance = (
            content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        )
        return utterance, thread_id
    messages = payload.get("messages")
    if isinstance(messages, list):
        for item in reversed(messages):
            if isinstance(item, dict) and str(item.get("role") or "").lower() == "user":
                content = item.get("content")
                if content is not None:
                    utterance = (
                        content
                        if isinstance(content, str)
                        else json.dumps(content, ensure_ascii=False)
                    )
                    return utterance, thread_id
    return "", thread_id


def normalize_streamlit_command(command: list[str], internal_port: int) -> list[str]:
    """Strip conflicting server flags and enforce headless loopback execution."""

    if "--" in command:
        sep = command.index("--")
        head, tail = command[:sep], command[sep:]
    else:
        head, tail = list(command), []

    cleaned: list[str] = []
    index = 0
    while index < len(head):
        token = head[index]
        flag, has_eq, _ = token.partition("=")
        if flag in _STRIP_STREAMLIT_OPTIONS:
            index += 1 if has_eq else 2
            continue
        cleaned.append(token)
        index += 1

    injected = [
        "--server.port",
        str(internal_port),
        "--server.address",
        "127.0.0.1",
        "--server.headless",
        "true",
        "--browser.gatherUsageStats",
        "false",
        "--server.fileWatcherType",
        "none",
    ]
    return [*cleaned, *injected, *tail]


def _path_inside_dir(candidate: Path, directory: Path | None) -> bool:
    if directory is None:
        return False
    try:
        resolved_candidate = candidate.resolve()
        resolved_dir = directory.resolve()
        return (
            resolved_candidate == resolved_dir
            or resolved_dir in resolved_candidate.parents
        )
    except OSError:
        return False


def _is_usable_binary(path_str: str | None, shim_dir: Path | None) -> str | None:
    if not path_str:
        return None
    candidate = Path(path_str)
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return None
    if _path_inside_dir(candidate, shim_dir):
        return None
    return str(candidate)


def resolve_real_chromium(env: dict[str, str] | None = None) -> str:
    """Locate a real Chromium/Chrome binary, explicitly bypassing ALK's adopted browser shim."""

    active_env = env if env is not None else dict(os.environ)
    raw_shim = active_env.get("ALK_ADOPTED_SHIM_DIR", "").strip()
    shim_dir = Path(raw_shim) if raw_shim else None

    for key in ("ALK_STREAMLIT_CHROMIUM_BIN", "ALK_REAL_CHROMIUM_BIN"):
        found = _is_usable_binary(active_env.get(key, "").strip(), shim_dir)
        if found:
            return found

    for system_path in _SYSTEM_CHROMIUM_PATHS:
        found = _is_usable_binary(system_path, shim_dir)
        if found:
            return found

    path_entries = [
        entry
        for entry in active_env.get("PATH", "").split(os.pathsep)
        if entry and not _path_inside_dir(Path(entry), shim_dir)
    ]
    filtered_path = os.pathsep.join(path_entries)
    if filtered_path:
        for name in _CHROMIUM_BIN_NAMES:
            found = _is_usable_binary(shutil.which(name, path=filtered_path), shim_dir)
            if found:
                return found

    playwright_roots: list[Path] = []
    pw_env = active_env.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if pw_env and pw_env != "0":
        playwright_roots.append(Path(pw_env))
    playwright_roots.extend(
        (
            Path("/ms-playwright"),
            Path.home() / ".cache" / "ms-playwright",
        )
    )
    for root in playwright_roots:
        if not root.is_dir() or _path_inside_dir(root, shim_dir):
            continue
        for pattern in ("chromium*/chrome-linux/chrome", "chromium*/chrome-mac/Chromium.app/Contents/MacOS/Chromium", "chromium_headless_shell*/chrome-linux/headless_shell"):
            for match in sorted(root.glob(pattern)):
                found = _is_usable_binary(str(match), shim_dir)
                if found:
                    return found

    raise RuntimeError(
        "streamlit_http_adapter could not locate a real Chromium binary "
        "(checked ALK_REAL_CHROMIUM_BIN, system paths, PATH outside ALK_ADOPTED_SHIM_DIR, "
        "and Playwright cache)"
    )


def _chromium_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base_env if base_env is not None else os.environ)
    for key in (*_PROXY_ENV_KEYS, *_SHIM_ENV_KEYS):
        env.pop(key, None)
    raw_shim = env.get("ALK_ADOPTED_SHIM_DIR", "").strip()
    if raw_shim:
        shim_dir = Path(raw_shim)
        kept_path = [
            entry
            for entry in env.get("PATH", "").split(os.pathsep)
            if entry and not _path_inside_dir(Path(entry), shim_dir)
        ]
        env["PATH"] = os.pathsep.join(kept_path)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["no_proxy"] = "127.0.0.1,localhost"
    # Keep Chromium's SingletonSocket / temp sockets well below Linux's 107-byte sun_path limit.
    if os.path.isdir("/tmp"):
        for tmp_key in ("TMPDIR", "TMP", "TEMP"):
            if len(env.get(tmp_key, "")) > 50:
                env[tmp_key] = "/tmp"
    return env


def _direct_http_get(url: str, *, timeout: float = 5.0) -> tuple[int, bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="GET")
    with opener.open(request, timeout=timeout) as response:
        return int(response.status), response.read()


class CDPClient:
    """Minimal stdlib RFC 6455 WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, *, timeout: float = 30.0) -> None:
        parsed = urllib.parse.urlsplit(ws_url)
        if parsed.scheme != "ws" or not parsed.hostname:
            raise RuntimeError(f"unsupported CDP WebSocket URL: {ws_url!r}")
        host = parsed.hostname
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._next_id = 0
        self._handshake(host, port, path)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self._sock.sendall(request)
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake closed unexpectedly")
            self._buf.extend(chunk)
        header_end = self._buf.index(b"\r\n\r\n")
        header_bytes = bytes(self._buf[:header_end])
        del self._buf[: header_end + 4]
        status_line = header_bytes.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        if " 101 " not in status_line and not status_line.endswith(" 101"):
            raise RuntimeError(f"CDP WebSocket handshake failed: {status_line}")

    def _recv_exact(self, length: int) -> bytes:
        while len(self._buf) < length:
            chunk = self._sock.recv(max(4096, length - len(self._buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket connection closed")
            self._buf.extend(chunk)
        data = bytes(self._buf[:length])
        del self._buf[:length]
        return data

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length <= 0xFFFF:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[i & 3] for i, byte in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            head = self._recv_exact(2)
            fin = bool(head[0] & 0x80)
            opcode = head[0] & 0x0F
            masked = bool(head[1] & 0x80)
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(byte ^ mask[i & 3] for i, byte in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("CDP WebSocket received close frame")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        self._next_id += 1
        msg_id = self._next_id
        payload = json.dumps(
            {"id": msg_id, "method": method, "params": params or {}},
            separators=(",", ":"),
        ).encode("utf-8")
        self._sock.settimeout(timeout)
        self._send_frame(0x1, payload)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP call {method!r} timed out")
            self._sock.settimeout(remaining)
            raw = self._recv_text()
            message = json.loads(raw)
            if message.get("id") != msg_id:
                continue
            if "error" in message and message["error"] is not None:
                raise RuntimeError(f"CDP {method!r} error: {message['error']}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def evaluate(
        self,
        expression: str,
        *,
        await_promise: bool = False,
        timeout: float = 30.0,
    ) -> Any:
        result = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            raise RuntimeError(f"CDP JS exception: {details}")
        remote = result.get("result")
        if isinstance(remote, dict):
            return remote.get("value")
        return None

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def turn_verdict(
    *,
    now: float,
    submitted_at: float,
    idle_since: float | None,
    running: bool,
    ever_running: bool,
    count: int,
    before: int,
    assistant_text: str,
    new_alerts: Any,
    settle: float,
    retried_submit: bool = False,
) -> Literal["wait", "alert", "no_reply", "retry_submit", "never_started"]:
    """Pure per-poll stall/alert decision for a submitted Streamlit chat turn."""
    if running or assistant_text:
        return "wait"
    has_alerts = bool(new_alerts)
    if has_alerts or count > before:
        if idle_since is None:
            return "wait"
        elapsed_idle = now - idle_since
        if has_alerts and elapsed_idle >= max(settle, 2.0):
            return "alert"
        if elapsed_idle >= max(settle * 4.0, 10.0):
            return "no_reply"
        return "wait"
    if not ever_running and count == before:
        if (now - submitted_at) >= max(settle * 4.0, 15.0):
            return "never_started" if retried_submit else "retry_submit"
    return "wait"


def _extract_new_assistant_text(
    messages: list[dict[str, Any]], before_count: int
) -> str:
    """Extract newly rendered assistant text from Streamlit chat messages."""

    new_items = messages[before_count:]
    if not new_items:
        return ""
    assistant_texts = [
        str(item.get("text") or "").strip()
        for item in new_items
        if item.get("role") == "assistant" and str(item.get("text") or "").strip()
    ]
    if assistant_texts:
        return "\n\n".join(assistant_texts)
    # Fallback when custom avatars omit role markers: skip the echoed user turn if present.
    if len(new_items) >= 2:
        fallback = [
            str(item.get("text") or "").strip()
            for item in new_items[1:]
            if str(item.get("text") or "").strip()
        ]
        if fallback:
            return "\n\n".join(fallback)
    return ""


class CDPStreamlitDriver:
    """Drives a Streamlit chat page via a real headless Chromium subprocess + stdlib CDP."""

    def __init__(
        self,
        *,
        chromium_bin: str | None = None,
        cdp_factory: Callable[[str], CDPClient] = CDPClient,
    ) -> None:
        self._explicit_chromium = chromium_bin
        self._cdp_factory = cdp_factory
        self._proc: subprocess.Popen[bytes] | None = None
        self._user_data_dir: str | None = None
        self._cdp_port: int | None = None
        self._cdp: CDPClient | None = None
        self._active_thread_id: str | None = None

    def _ensure_browser(self, startup_timeout: float = 30.0) -> CDPClient:
        if self._cdp is not None and self._proc is not None and self._proc.poll() is None:
            return self._cdp
        self.close()
        chromium = self._explicit_chromium or resolve_real_chromium()
        cdp_port = _allocate_loopback_port()
        short_tmp = "/tmp" if os.path.isdir("/tmp") else None
        user_data_dir = tempfile.mkdtemp(prefix="alk-st-", dir=short_tmp)
        self._user_data_dir = user_data_dir
        self._cdp_port = cdp_port
        self._proc = subprocess.Popen(  # noqa: S603 - resolved local Chromium binary
            [
                chromium,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
                "--no-proxy-server",
                f"--remote-debugging-port={cdp_port}",
                f"--user-data-dir={user_data_dir}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=_chromium_env(),
        )
        ws_url = self._wait_for_page_ws_url(cdp_port, timeout=startup_timeout)
        self._cdp = self._cdp_factory(ws_url)
        self._cdp.send("Page.enable")
        self._cdp.send("Runtime.enable")
        self._active_thread_id = None
        return self._cdp

    def _wait_for_page_ws_url(self, cdp_port: int, *, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        last_error = ""
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                stderr_bytes = (
                    self._proc.stderr.read() if self._proc.stderr is not None else b""
                )
                stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()[-800:]
                raise RuntimeError(
                    f"headless Chromium exited early (returncode={self._proc.returncode}): {stderr_text}"
                )
            try:
                status, body = _direct_http_get(
                    f"http://127.0.0.1:{cdp_port}/json/list", timeout=2.0
                )
                if status == 200:
                    targets = json.loads(body.decode("utf-8", errors="replace"))
                    if isinstance(targets, list):
                        for target in targets:
                            if (
                                isinstance(target, dict)
                                and target.get("type") == "page"
                                and isinstance(target.get("webSocketDebuggerUrl"), str)
                            ):
                                return target["webSocketDebuggerUrl"]
            except Exception as exc:  # noqa: BLE001 - retry until Chromium binds CDP port
                last_error = str(exc)
            time.sleep(0.15)
        raise TimeoutError(
            f"headless Chromium CDP endpoint did not become ready on port {cdp_port}: {last_error}"
        )

    def send_turn(
        self,
        *,
        url: str,
        utterance: str,
        thread_id: str,
        timeout: float,
        settle_seconds: float,
    ) -> str:
        cdp = self._ensure_browser()
        deadline = time.monotonic() + timeout

        if self._active_thread_id is None or (thread_id and thread_id != self._active_thread_id):
            target_url = url
            if thread_id:
                sep = "&" if "?" in url else "?"
                target_url = f"{url}{sep}alk_thread={urllib.parse.quote(thread_id, safe='')}"
            cdp.send("Page.navigate", {"url": target_url})
            self._active_thread_id = thread_id or "__default__"

        # Wait for the Streamlit chat input textarea to render and become interactive.
        input_deadline = min(deadline, time.monotonic() + 60.0)
        while True:
            if cdp.evaluate(_CHAT_INPUT_READY_JS):
                break
            if time.monotonic() >= input_deadline:
                try:
                    page_snippet = str(
                        cdp.evaluate(
                            "((document.body && document.body.innerText) || '').trim().slice(0, 400)"
                        )
                        or ""
                    ).strip()
                except Exception:  # noqa: BLE001
                    page_snippet = ""
                detail = f" (page text: {page_snippet!r})" if page_snippet else ""
                raise TimeoutError(
                    "streamlit chat input ([data-testid='stChatInputTextArea']) did not appear"
                    + detail
                )
            time.sleep(0.25)

        initial_state = cdp.evaluate(_READ_STREAMLIT_STATE_JS) or {}
        before_messages = initial_state.get("messages") or []
        before_count = len(before_messages) if isinstance(before_messages, list) else 0
        before_alerts = set(
            str(item)
            for item in (initial_state.get("alerts") or [])
            if isinstance(item, str)
        )

        if not cdp.evaluate(_FOCUS_CHAT_INPUT_JS):
            raise RuntimeError("failed to focus Streamlit chat input")
        cdp.send("Input.insertText", {"text": utterance})
        cdp.send(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
            },
        )
        cdp.send(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": "Enter",
                "code": "Enter",
                "windowsVirtualKeyCode": 13,
                "nativeVirtualKeyCode": 13,
            },
        )
        time.sleep(0.3)
        cdp.evaluate(_CLICK_SUBMIT_IF_NONEMPTY_JS)

        submitted_at = time.monotonic()
        ever_running = False
        retried_submit = False
        last_text = ""
        stable_since: float | None = None
        idle_after_user_since: float | None = None
        last_running = True
        last_count = before_count
        last_alerts: list[str] = []
        last_page_text = ""
        while True:
            state = cdp.evaluate(_READ_STREAMLIT_STATE_JS) or {}
            running = bool(state.get("running"))
            if running:
                ever_running = True
            messages = state.get("messages")
            messages = messages if isinstance(messages, list) else []
            exceptions = state.get("exceptions")
            exceptions = exceptions if isinstance(exceptions, list) else []
            alerts = [
                str(item)
                for item in (state.get("alerts") or [])
                if isinstance(item, str) and item.strip()
            ]
            new_alerts = [item for item in alerts if item not in before_alerts]
            last_alerts = new_alerts or alerts
            last_page_text = str(state.get("pageText") or "").strip()

            last_running = running
            last_count = len(messages)
            assistant_text = _extract_new_assistant_text(messages, before_count)

            if exceptions and not running and not assistant_text:
                raise RuntimeError(
                    f"streamlit rendered exception: {str(exceptions[-1])[:1500]}"
                )

            now = time.monotonic()
            if assistant_text != last_text:
                last_text = assistant_text
                stable_since = now if assistant_text else None

            if not running and not assistant_text and (new_alerts or last_count > before_count):
                if idle_after_user_since is None:
                    idle_after_user_since = now
            else:
                idle_after_user_since = None

            verdict = turn_verdict(
                now=now,
                submitted_at=submitted_at,
                idle_since=idle_after_user_since,
                running=running,
                ever_running=ever_running,
                count=last_count,
                before=before_count,
                assistant_text=assistant_text,
                new_alerts=new_alerts,
                settle=settle_seconds,
                retried_submit=retried_submit,
            )
            if verdict == "alert":
                raise RuntimeError(
                    f"streamlit rendered alert: {new_alerts[-1][:1500]}"
                )
            if verdict == "no_reply":
                detail = (
                    f" alerts={last_alerts[-1][:400]!r}"
                    if last_alerts
                    else f" page_text={last_page_text[:400]!r}"
                )
                raise RuntimeError(
                    "streamlit finished without an assistant reply "
                    f"(messages={last_count}, before={before_count}):{detail}"
                )
            if verdict == "retry_submit":
                cdp.evaluate(_CLICK_SUBMIT_IF_NONEMPTY_JS)
                submitted_at = now
                retried_submit = True
            elif verdict == "never_started":
                raise RuntimeError(
                    "streamlit never started the turn "
                    f"(running={running}, messages={last_count}, before={before_count})"
                )

            if (
                not running
                and assistant_text
                and stable_since is not None
                and (now - stable_since) >= settle_seconds
            ):
                return assistant_text

            if now >= deadline:
                if assistant_text and not running:
                    return assistant_text
                detail = f", alert={last_alerts[-1][:300]!r}" if last_alerts else ""
                raise TimeoutError(
                    f"streamlit response timed out after {timeout:.0f}s "
                    f"(running={last_running}, messages={last_count}, before={before_count}{detail})"
                )
            time.sleep(0.3)

    def close(self) -> None:
        cdp = self._cdp
        self._cdp = None
        self._active_thread_id = None
        if cdp is not None:
            cdp.close()
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        user_data_dir = self._user_data_dir
        self._user_data_dir = None
        if user_data_dir:
            shutil.rmtree(user_data_dir, ignore_errors=True)


class StreamlitBridge:
    """Manages the internal Streamlit server subprocess and bridges ``/invoke`` requests."""

    def __init__(
        self,
        command: list[str],
        *,
        timeout_seconds: float = DEFAULT_STREAMLIT_TIMEOUT_SECONDS,
        startup_timeout_seconds: float = DEFAULT_STREAMLIT_STARTUP_TIMEOUT_SECONDS,
        settle_seconds: float = DEFAULT_STREAMLIT_SETTLE_SECONDS,
        driver: Any | None = None,
        internal_port: int | None = None,
    ) -> None:
        self._raw_command = list(command)
        self._timeout = timeout_seconds
        self._startup_timeout = startup_timeout_seconds
        self._settle_seconds = settle_seconds
        self._driver = driver if driver is not None else CDPStreamlitDriver()
        self._internal_port = internal_port
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr_lines: list[str] = []

    @property
    def internal_url(self) -> str:
        if self._internal_port is None:
            raise RuntimeError("streamlit bridge has not been started")
        return f"http://127.0.0.1:{self._internal_port}"

    def _stderr_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stderr
        if stream is None:
            return
        for raw in iter(stream.readline, b""):
            text = raw.decode("utf-8", errors="replace")
            try:
                sys.stderr.write(text)
                sys.stderr.flush()
            except OSError:
                pass
            self._stderr_lines.append(text)
            if len(self._stderr_lines) > 120:
                del self._stderr_lines[:-120]

    def _stderr_tail(self, limit: int = 1600) -> str:
        joined = "".join(self._stderr_lines).strip()
        return joined[-limit:] if joined else ""

    def start(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._stderr_lines = []
            if self._internal_port is None:
                self._internal_port = _allocate_loopback_port()
            argv = normalize_streamlit_command(self._raw_command, self._internal_port)
            child_env = dict(os.environ)
            bin_dir = os.path.dirname(sys.executable)
            if bin_dir:
                existing_path = child_env.get("PATH", "")
                child_env["PATH"] = (
                    f"{bin_dir}{os.pathsep}{existing_path}" if existing_path else bin_dir
                )
            self._proc = subprocess.Popen(  # noqa: S603 - argv is sealed in the bundle manifest
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=child_env,
            )
            reader = threading.Thread(
                target=self._stderr_loop, args=(self._proc,), daemon=True
            )
            reader.start()
            self._wait_for_health_unlocked()

    def _wait_for_health_unlocked(self) -> None:
        health_url = f"http://127.0.0.1:{self._internal_port}/_stcore/health"
        deadline = time.monotonic() + self._startup_timeout
        last_error = ""
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                time.sleep(0.05)
                tail = self._stderr_tail()
                detail = f": stderr: {tail}" if tail else ""
                raise RuntimeError(
                    f"streamlit server exited early (returncode={self._proc.returncode}){detail}"
                )
            try:
                status, _ = _direct_http_get(health_url, timeout=2.0)
                if status == 200:
                    return
            except Exception as exc:  # noqa: BLE001 - retry until Streamlit binds health route
                last_error = str(exc)
            time.sleep(0.25)
        tail = self._stderr_tail()
        detail = f" (stderr: {tail})" if tail else ""
        raise TimeoutError(
            f"streamlit server did not become healthy at {health_url} within "
            f"{self._startup_timeout:.0f}s: {last_error}{detail}"
        )

    def is_healthy(self) -> bool:
        if self._proc is None or self._proc.poll() is not None or self._internal_port is None:
            return False
        try:
            status, _ = _direct_http_get(
                f"http://127.0.0.1:{self._internal_port}/_stcore/health", timeout=2.0
            )
            return status == 200
        except Exception:  # noqa: BLE001
            return False

    def invoke(
        self, payload: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        utterance, thread_id = _extract_utterance_and_thread(payload)
        effective_timeout = (
            min(self._timeout, timeout)
            if timeout is not None and math.isfinite(timeout) and timeout > 0
            else self._timeout
        )
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                tail = self._stderr_tail()
                detail = f": stderr: {tail}" if tail else ""
                raise RuntimeError(f"streamlit server is not running{detail}")
            content = self._driver.send_turn(
                url=self.internal_url,
                utterance=utterance,
                thread_id=thread_id,
                timeout=effective_timeout,
                settle_seconds=self._settle_seconds,
            )
            return {"content": content}

    def close(self) -> None:
        with self._lock:
            try:
                self._driver.close()
            except Exception:  # noqa: BLE001
                pass
            proc = self._proc
            self._proc = None
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)


_BRIDGE: StreamlitBridge | None = None
_BRIDGE_LOCK = threading.Lock()


def _get_bridge() -> StreamlitBridge:
    global _BRIDGE
    with _BRIDGE_LOCK:
        if _BRIDGE is None:
            _BRIDGE = StreamlitBridge(
                _command(),
                timeout_seconds=_float_env(
                    "ALK_STREAMLIT_TIMEOUT_SECONDS", DEFAULT_STREAMLIT_TIMEOUT_SECONDS
                ),
                startup_timeout_seconds=_float_env(
                    "ALK_STREAMLIT_STARTUP_TIMEOUT_SECONDS",
                    DEFAULT_STREAMLIT_STARTUP_TIMEOUT_SECONDS,
                ),
                settle_seconds=_float_env(
                    "ALK_STREAMLIT_SETTLE_SECONDS", DEFAULT_STREAMLIT_SETTLE_SECONDS
                ),
            )
            atexit.register(_BRIDGE.close)
        return _BRIDGE


class Handler(BaseHTTPRequestHandler):
    bridge: StreamlitBridge | None = None

    def _active_bridge(self) -> StreamlitBridge:
        return self.bridge if self.bridge is not None else _get_bridge()

    def _respond(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            if self._active_bridge().is_healthy():
                self._respond(200, {"status": "ok"})
            else:
                self._respond(503, {"status": "unhealthy"})
        else:
            self._respond(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") not in {"/invoke", ""}:
            self._respond(404, {"error": "not_found"})
            return
        started = time.monotonic()
        status = 500
        error_type = "none"
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise TypeError("request body must be a JSON object")
            bridge = self._active_bridge()
            turn_timeout = _resolve_turn_timeout(
                bridge._timeout, self.headers.get(TURN_TIMEOUT_HEADER)
            )
            self._respond(200, bridge.invoke(payload, timeout=turn_timeout))
            status = 200
        except Exception as exc:  # noqa: BLE001 - target failures cross the HTTP seam
            error_type = type(exc).__name__
            self._respond(500, {"error": f"{type(exc).__name__}: {exc}", "content": ""})
        finally:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            print(
                "streamlit_http_request "
                f"status={status} elapsed_ms={elapsed_ms} error_type={error_type}",
                file=sys.stderr,
                flush=True,
            )

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    bridge = _get_bridge()

    def _shutdown(_signum: int, _frame: Any) -> None:
        bridge.close()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    bridge.start()
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    try:
        server.serve_forever()
    finally:
        bridge.close()


if __name__ == "__main__":
    main()
