"""Managed Linux Desktop (Xvfb + Xauthority + Openbox + authenticated alk-desktopd + headed Chromium).

Starts one isolated virtual display per world slot with per-world Xauthority cookies (no ``-ac``),
allowlisted child environment and optional OS privilege drop (``svc-agent``), authenticated HTTP
daemon (no ``open_app``, no agent-callable ``/reset``), secret-redacted WorldDoor logging, and
process-group teardown.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .browser_door import can_drop_privileges, safe_chown, safe_token_equal, BrowserSession, sanitized_child_env
from .visual_evidence import VisualRecorder
from .world_door import AGENT, ActionLog, Executed, ToolCall, WorldDoor

logger = logging.getLogger(__name__)

_DISPLAY_LOCK = threading.Lock()
_ALLOCATED_DISPLAYS: set[int] = set()

_BUTTON_MAP = {"left": "1", "middle": "2", "right": "3"}

_KEYSYM_MAP: dict[str, str] = {
    "ENTER": "Return",
    "RETURN": "Return",
    "CTRL": "Control_L",
    "CONTROL": "Control_L",
    "ALT": "Alt_L",
    "OPTION": "Alt_L",
    "SHIFT": "Shift_L",
    "CMD": "Super_L",
    "COMMAND": "Super_L",
    "META": "Super_L",
    "SUPER": "Super_L",
    "WIN": "Super_L",
    "ESC": "Escape",
    "ESCAPE": "Escape",
    "BACKSPACE": "BackSpace",
    "TAB": "Tab",
    "SPACE": "space",
    "ARROWUP": "Up",
    "UP": "Up",
    "ARROWDOWN": "Down",
    "DOWN": "Down",
    "ARROWLEFT": "Left",
    "LEFT": "Left",
    "ARROWRIGHT": "Right",
    "RIGHT": "Right",
    "DELETE": "Delete",
    "DEL": "Delete",
    "HOME": "Home",
    "END": "End",
    "PAGEUP": "Page_Up",
    "PAGE_UP": "Page_Up",
    "PAGEDOWN": "Page_Down",
    "PAGE_DOWN": "Page_Down",
}
_MODIFIER_KEYSYMS = frozenset({"Control_L", "Alt_L", "Shift_L", "Super_L"})


def _normalize_single_key(part: str) -> str:
    cleaned = part.strip()
    if not cleaned:
        return ""
    return _KEYSYM_MAP.get(cleaned.upper(), cleaned)


def _normalize_key_tokens(raw_keys: Any) -> list[str]:
    """Normalize OpenAI/Anthropic key names (e.g. ENTER, CTRL+a, ['CTRL', 'a']) into X11 keysyms."""
    if isinstance(raw_keys, list):
        raw_list = [str(tok).strip() for tok in raw_keys if str(tok).strip()]
        normalized: list[str] = []
        for tok in raw_list:
            if "+" in tok and tok != "+":
                parts = [_normalize_single_key(p) for p in tok.split("+") if p.strip()]
                if parts:
                    normalized.append("+".join(parts))
            else:
                mapped = _normalize_single_key(tok)
                if mapped:
                    normalized.append(mapped)
        if len(normalized) >= 2 and all(k in _MODIFIER_KEYSYMS for k in normalized[:-1]):
            return ["+".join(normalized)]
        return normalized
    raw_str = str(raw_keys or "")
    if raw_str == " ":
        return ["space"]
    out: list[str] = []
    for tok in raw_str.split():
        if "+" in tok and tok != "+":
            parts = [_normalize_single_key(p) for p in tok.split("+") if p.strip()]
            if parts:
                out.append("+".join(parts))
        else:
            mapped = _normalize_single_key(tok)
            if mapped:
                out.append(mapped)
    return out


def _allocate_display(start: int = 90, end: int = 290) -> int:
    with _DISPLAY_LOCK:
        for num in range(start, end):
            if num in _ALLOCATED_DISPLAYS:
                continue
            if Path(f"/tmp/.X11-unix/X{num}").exists() or Path(f"/tmp/.X{num}-lock").exists():
                continue
            _ALLOCATED_DISPLAYS.add(num)
            return num
    raise RuntimeError("No free X11 display numbers available in range 90..289")


def _release_display(num: int) -> None:
    with _DISPLAY_LOCK:
        _ALLOCATED_DISPLAYS.discard(num)


def _create_xauthority(path: Path, display: str) -> str | None:
    """Generate a per-world MIT-MAGIC-COOKIE-1 Xauthority file so sibling worlds cannot hijack X11."""
    xauth = shutil.which("xauth")
    if not xauth:
        return None
    cookie = secrets.token_hex(16)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    os.chmod(path, 0o600)
    done = subprocess.run(
        [xauth, "-f", str(path), "add", display, ".", cookie],
        env=sanitized_child_env(),
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    if done.returncode != 0:
        logger.warning("xauth failed for %s: %s", display, done.stderr.strip())
        return None
    return str(path)


class _DesktopDoorExecutor:
    def run(self, call: ToolCall) -> Executed:
        return Executed(200, result={"recorded": True, "action": call.action})

    def actor(self, actor_id: str) -> Mapping[str, Any] | None:
        return None


def _read_atspi_tree(display: str, xauthority: str | None, *, max_nodes: int = 120) -> list[dict[str, Any]]:
    """Best-effort Linux AT-SPI2 accessibility tree snapshot; empty list if unavailable."""
    script = (
        "import json, sys\n"
        "try:\n"
        "  import gi\n"
        "  gi.require_version('Atspi', '2.0')\n"
        "  from gi.repository import Atspi\n"
        "except Exception:\n"
        "  print('[]'); sys.exit(0)\n"
        f"limit = {int(max_nodes)}\n"
        "out = []\n"
        "def walk(node, depth=0):\n"
        "  if len(out) >= limit or depth > 6 or node is None:\n"
        "    return\n"
        "  try:\n"
        "    role = node.get_role_name() or ''\n"
        "    name = (node.get_name() or '')[:160]\n"
        "    if name or role in ('frame', 'push button', 'text', 'entry', 'link'):\n"
        "      out.append({'role': role, 'name': name, 'depth': depth})\n"
        "    count = min(node.get_child_count(), 32)\n"
        "    for i in range(count):\n"
        "      walk(node.get_child_at_index(i), depth + 1)\n"
        "  except Exception:\n"
        "    pass\n"
        "try:\n"
        "  desk = Atspi.get_desktop(0)\n"
        "  for i in range(min(desk.get_child_count(), 16)):\n"
        "    walk(desk.get_child_at_index(i), 0)\n"
        "except Exception:\n"
        "  pass\n"
        "print(json.dumps(out))\n"
    )
    extra = {"DISPLAY": display}
    if xauthority:
        extra["XAUTHORITY"] = xauthority
    try:
        done = subprocess.run(
            ["/usr/bin/python3", "-c", script],
            env=sanitized_child_env(extra),
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if done.returncode == 0 and done.stdout.strip():
            parsed = json.loads(done.stdout.strip())
            if isinstance(parsed, list):
                return parsed
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        logger.warning("at-spi2 snapshot failed: %s", exc)
    return []


def _kill_proc_group(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass


class DesktopSession:
    """One isolated Linux desktop (Xvfb + Xauthority + Openbox + alk-desktopd + headed Chromium)."""

    def __init__(
        self,
        work_dir: Path,
        *,
        width: int = 1280,
        height: int = 800,
        depth: int = 24,
        proxy_url: str | None = None,
        host_overrides: Mapping[str, str] | None = None,
        storage_state_path: str | None = None,
        enable_vnc: bool = False,
        start_browser: bool = True,
        uid: int | None = None,
        gid: int | None = None,
        token: str | None = None,
        log: ActionLog | None = None,
        recorder: VisualRecorder | None = None,
    ) -> None:
        self.work_dir = Path(work_dir)
        self.desktop_dir = self.work_dir / "desktop"
        self.workspace_dir = self.desktop_dir / "workspace"
        self.width = width
        self.height = height
        self.depth = depth
        self.proxy_url = proxy_url
        self.host_overrides = dict(host_overrides or {})
        self.storage_state_path = storage_state_path
        self.enable_vnc = enable_vnc
        self.start_browser = start_browser
        self._uid = uid
        self._gid = gid
        self.token = token or secrets.token_urlsafe(24)
        self._log = log
        self._recorder = recorder
        self.door = WorldDoor(_DesktopDoorExecutor(), log, _DesktopDoorExecutor()) if log is not None else None
        self._lock = threading.Lock()
        self._actions: list[dict[str, Any]] = []
        self._display_num: int | None = None
        self._xauthority: str | None = None
        self._xvfb_proc: subprocess.Popen[bytes] | None = None
        self._wm_proc: subprocess.Popen[bytes] | None = None
        self._vnc_proc: subprocess.Popen[bytes] | None = None
        self._vnc_port: int | None = None
        self.browser: BrowserSession | None = None
        self._daemon: ThreadingHTTPServer | None = None
        self._daemon_thread: threading.Thread | None = None
        self._daemon_port: int | None = None

    @property
    def display(self) -> str:
        if self._display_num is None:
            raise RuntimeError("DesktopSession has not been started")
        return f":{self._display_num}"

    @property
    def xauthority(self) -> str | None:
        return self._xauthority

    @property
    def daemon_url(self) -> str:
        if self._daemon_port is None:
            raise RuntimeError("DesktopSession daemon has not been started")
        return f"http://127.0.0.1:{self._daemon_port}"

    def set_recorder(self, recorder: VisualRecorder | None) -> None:
        with self._lock:
            self._recorder = recorder
        if self.browser is not None:
            self.browser.set_recorder(recorder)

    def _popen_kwargs(self, env: dict[str, str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "env": env,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "start_new_session": True,
        }
        if self._uid is not None and can_drop_privileges():
            kwargs["user"] = self._uid
            if self._gid is not None:
                kwargs["group"] = self._gid
            kwargs["extra_groups"] = []
            kwargs["umask"] = 0o022
        return kwargs

    def start(self) -> None:
        if self._xvfb_proc is not None and self._xvfb_proc.poll() is None:
            return
        try:
            xvfb_bin = shutil.which("Xvfb")
            if not xvfb_bin:
                raise FileNotFoundError(
                    "Xvfb is not installed; run Desktop agents inside Dockerfile.hosted.desktop."
                )
            self.desktop_dir.mkdir(parents=True, exist_ok=True)
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            self._display_num = _allocate_display()
            disp = self.display

            xauth_path = self.desktop_dir / ".Xauthority"
            self._xauthority = _create_xauthority(xauth_path, disp)
            if self._uid is not None and self._gid is not None and can_drop_privileges():
                for path in (self.desktop_dir, self.workspace_dir):
                    safe_chown(path, self._uid, self._gid)
                if self._xauthority:
                    safe_chown(xauth_path, self._uid, self._gid)

            xvfb_cmd = [
                xvfb_bin,
                disp,
                "-screen",
                "0",
                f"{self.width}x{self.height}x{self.depth}",
                "+extension",
                "RANDR",
                "-nolisten",
                "tcp",
            ]
            if self._xauthority:
                xvfb_cmd.extend(["-auth", self._xauthority])
            self._xvfb_proc = subprocess.Popen(
                xvfb_cmd, **self._popen_kwargs(sanitized_child_env())
            )
            self._await_x11()

            env = self._x11_env()
            openbox = shutil.which("openbox")
            if openbox:
                self._wm_proc = subprocess.Popen([openbox], **self._popen_kwargs(env))
                time.sleep(0.25)

            if self.enable_vnc:
                x11vnc = shutil.which("x11vnc")
                if x11vnc:
                    # Generate a random session token and store it via x11vnc's obfuscated
                    # -rfbauth format instead of writing cleartext credentials to disk.
                    vnc_token = secrets.token_urlsafe(12)[:8]
                    pw_file = self.desktop_dir / ".vncauth"
                    subprocess.run(
                        [x11vnc, "-storepasswd", str(pw_file)],
                        input=f"{vnc_token}\n{vnc_token}\ny\n",
                        text=True,
                        check=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    os.chmod(pw_file, 0o600)
                    if self._uid is not None and self._gid is not None and can_drop_privileges():
                        safe_chown(pw_file, self._uid, self._gid)
                    # Bind x11vnc on localhost port 5900 + display_num.
                    self._vnc_port = 5900 + self._display_num
                    self._vnc_proc = subprocess.Popen(
                        [
                            x11vnc,
                            "-display",
                            disp,
                            *(["-auth", self._xauthority] if self._xauthority else []),
                            "-rfbport",
                            str(self._vnc_port),
                            "-localhost",
                            "-rfbauth",
                            str(pw_file),
                            "-forever",
                            "-shared",
                        ],
                        **self._popen_kwargs(env),
                    )

            if self.start_browser:
                self.browser = BrowserSession(
                    self.work_dir,
                    headless=False,
                    width=self.width,
                    height=self.height,
                    display=disp,
                    xauthority=self._xauthority,
                    proxy_url=self.proxy_url,
                    host_overrides=self.host_overrides,
                    storage_state_path=self.storage_state_path,
                    uid=self._uid,
                    gid=self._gid,
                    log=self._log,
                    recorder=self._recorder,
                    workspace_dir=self.workspace_dir,
                )
                self.browser.start()

            self._start_daemon()
        except BaseException:
            self.close()
            raise

    def _x11_env(self) -> dict[str, str]:
        extra: dict[str, str] = {
            "DISPLAY": self.display,
            "HOME": str(self.workspace_dir),
            "GTK_MODULES": "gail:atk-bridge",
            "NO_AT_BRIDGE": "0",
        }
        if self._xauthority:
            extra["XAUTHORITY"] = self._xauthority
        return sanitized_child_env(extra)

    def _await_x11(self, timeout: float = 10.0) -> None:
        sock_path = Path(f"/tmp/.X11-unix/X{self._display_num}")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._xvfb_proc is not None and self._xvfb_proc.poll() is not None:
                raise RuntimeError(f"Xvfb exited early with code {self._xvfb_proc.returncode}")
            if sock_path.exists():
                return
            time.sleep(0.05)
        raise TimeoutError(f"Xvfb display {self.display} did not start within {timeout}s")

    def _start_daemon(self) -> None:
        session = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                return

            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization", "")
                return auth.startswith("Bearer ") and safe_token_equal(
                    auth[7:].strip(), session.token
                )

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/healthz":
                    self._send_json(200, {"ok": True})
                    return
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if self.path == "/state":
                    self._send_json(200, session.snapshot())
                elif self.path == "/screenshot":
                    png = session.screenshot()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                else:
                    self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                # /reset is deliberately NOT exposed over HTTP so an agent cannot wipe its own evidence.
                if self.path != "/action":
                    self._send_json(404, {"error": "not_found"})
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length > 65_536:
                    self._send_json(413, {"error": "payload_too_large"})
                    return
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                try:
                    result = session.execute_action(payload, actor=AGENT)
                    self._send_json(200, result)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})

        # Bind port 0 directly to avoid TOCTOU races.
        self._daemon = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._daemon_port = int(self._daemon.server_address[1])
        self._daemon.daemon_threads = True
        self._daemon_thread = threading.Thread(
            target=self._daemon.serve_forever, name="alk-desktopd", daemon=True
        )
        self._daemon_thread.start()

    # -- screen capture & desktop actions ------------------------------------------------------

    def screenshot(self) -> bytes:
        scrot = shutil.which("scrot")
        env = self._x11_env()
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            if scrot:
                done = subprocess.run(
                    [scrot, "--overwrite", str(tmp_path)],
                    env=env,
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
                if done.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                    return tmp_path.read_bytes()
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-loglevel",
                        "error",
                        "-f",
                        "x11grab",
                        "-video_size",
                        f"{self.width}x{self.height}",
                        "-i",
                        self.display,
                        "-frames:v",
                        "1",
                        str(tmp_path),
                    ],
                    env=env,
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
                if tmp_path.is_file() and tmp_path.stat().st_size > 0:
                    return tmp_path.read_bytes()
            raise RuntimeError("Neither scrot nor ffmpeg could capture X11 screenshot")
        finally:
            tmp_path.unlink(missing_ok=True)

    def _xdotool(self, *args: str) -> str:
        xdotool = shutil.which("xdotool")
        if not xdotool:
            raise FileNotFoundError("xdotool is not installed")
        done = subprocess.run(
            [xdotool, *args],
            env=self._x11_env(),
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        if done.returncode != 0:
            raise RuntimeError(f"xdotool {' '.join(args)} failed: {done.stderr.strip()}")
        return done.stdout.strip()

    def execute_action(self, payload: Mapping[str, Any], *, actor: str = "harness") -> dict[str, Any]:
        """Execute one desktop action (Claude/OpenAI/Gemini CUA-compatible verbs).

        ``open_app`` is deliberately NOT offered: an agent with DISPLAY spawns its own apps as
        ``svc-agent`` rather than asking the harness daemon to execute arbitrary commands.
        """
        kind = str(payload.get("action") or payload.get("type") or "").strip().lower()
        if not kind:
            raise ValueError("action is required")

        before_png = (
            self.screenshot()
            if (self._recorder is not None and kind not in ("screenshot", "cursor_position"))
            else None
        )
        normalized_1000 = str(payload.get("coord_space") or "").strip().lower() == "normalized_1000"

        def _scale_x(raw: Any) -> int:
            v = float(raw)
            return int(v * self.width / 1000) if normalized_1000 else int(v)

        def _scale_y(raw: Any) -> int:
            v = float(raw)
            return int(v * self.height / 1000) if normalized_1000 else int(v)

        coord = payload.get("coordinate")
        raw_x = (
            payload.get("x")
            if payload.get("x") is not None
            else (coord[0] if isinstance(coord, (list, tuple)) and len(coord) >= 2 else None)
        )
        raw_y = (
            payload.get("y")
            if payload.get("y") is not None
            else (coord[1] if isinstance(coord, (list, tuple)) and len(coord) >= 2 else None)
        )
        x_val = _scale_x(raw_x) if raw_x is not None else None
        y_val = _scale_y(raw_y) if raw_y is not None else None
        result: dict[str, Any] = {"ok": True, "action": kind}

        if kind == "screenshot":
            png = self.screenshot()
            result["image_base64"] = base64.b64encode(png).decode("ascii")
            result["width"] = self.width
            result["height"] = self.height
        elif kind == "cursor_position":
            raw_loc = self._xdotool("getmouselocation", "--shell")
            pos: dict[str, int] = {}
            for line in raw_loc.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    if k in ("X", "Y"):
                        pos[k.lower()] = int(v.strip())
            x_val = pos.get("x", 0)
            y_val = pos.get("y", 0)
            result["x"] = x_val
            result["y"] = y_val
        elif kind in ("click", "left_click", "right_click", "middle_click", "double_click", "triple_click"):
            btn_name = str(payload.get("button") or kind.split("_")[0]).lower()
            btn = _BUTTON_MAP.get(btn_name, "1")
            repeat = 2 if kind == "double_click" else (3 if kind == "triple_click" else 1)
            mod_tokens = _normalize_key_tokens(payload.get("key")) if payload.get("key") else []
            args: list[str] = []
            if x_val is not None and y_val is not None:
                args.extend(["mousemove", str(x_val), str(y_val)])
                result["x"] = x_val
                result["y"] = y_val
            elif kind == "click":
                raise ValueError("click requires x and y")
            for tok in mod_tokens:
                args.extend(["keydown", tok])
            args.extend(["click", "--repeat", str(repeat), btn])
            for tok in reversed(mod_tokens):
                args.extend(["keyup", tok])
            self._xdotool(*args)
        elif kind in ("move", "mouse_move"):
            if x_val is None or y_val is None:
                raise ValueError("move requires x and y")
            self._xdotool("mousemove", str(x_val), str(y_val))
            result["x"] = x_val
            result["y"] = y_val
        elif kind in ("mouse_down", "left_mouse_down", "right_mouse_down", "middle_mouse_down"):
            btn_name = str(
                payload.get("button") or (kind.split("_")[0] if kind.endswith("_mouse_down") else "left")
            ).lower()
            btn = _BUTTON_MAP.get(btn_name, "1")
            if x_val is not None and y_val is not None:
                self._xdotool("mousemove", str(x_val), str(y_val), "mousedown", btn)
                result["x"] = x_val
                result["y"] = y_val
            else:
                self._xdotool("mousedown", btn)
        elif kind in ("mouse_up", "left_mouse_up", "right_mouse_up", "middle_mouse_up"):
            btn_name = str(
                payload.get("button") or (kind.split("_")[0] if kind.endswith("_mouse_up") else "left")
            ).lower()
            btn = _BUTTON_MAP.get(btn_name, "1")
            if x_val is not None and y_val is not None:
                self._xdotool("mousemove", str(x_val), str(y_val), "mouseup", btn)
                result["x"] = x_val
                result["y"] = y_val
            else:
                self._xdotool("mouseup", btn)
        elif kind in ("drag", "left_click_drag"):
            if "x1" in payload and "y1" in payload and "x2" in payload and "y2" in payload:
                x1, y1 = _scale_x(payload["x1"]), _scale_y(payload["y1"])
                x2, y2 = _scale_x(payload["x2"]), _scale_y(payload["y2"])
            elif isinstance(payload.get("path"), list) and len(payload["path"]) >= 2:
                p0, p1 = payload["path"][0], payload["path"][-1]
                x1, y1 = _scale_x(p0["x"]), _scale_y(p0["y"])
                x2, y2 = _scale_x(p1["x"]), _scale_y(p1["y"])
            elif payload.get("start_coordinate") and x_val is not None and y_val is not None:
                sc = payload["start_coordinate"]
                x1, y1 = _scale_x(sc[0]), _scale_y(sc[1])
                x2, y2 = x_val, y_val
            else:
                raise ValueError("drag requires x1/y1/x2/y2 (or path or start_coordinate+coordinate)")
            x_val, y_val = x2, y2
            self._xdotool(
                "mousemove", str(x1), str(y1),
                "mousedown", "1",
                "mousemove", str(x2), str(y2),
                "mouseup", "1",
            )
            result["x"] = x_val
            result["y"] = y_val
        elif kind == "type":
            text = str(payload.get("text") or "")
            self._xdotool("type", "--clearmodifiers", "--delay", "12", "--", text)
        elif kind in ("key", "keypress"):
            raw_keys = payload.get("key")
            if raw_keys is None:
                raw_keys = payload.get("keys")
            if raw_keys is None:
                raw_keys = payload.get("text")
            tokens = _normalize_key_tokens(raw_keys)
            if not tokens:
                raise ValueError("key requires a key name")
            self._xdotool("key", "--clearmodifiers", *tokens)
        elif kind == "scroll":
            if x_val is not None and y_val is not None:
                self._xdotool("mousemove", str(x_val), str(y_val))
                result["x"] = x_val
                result["y"] = y_val
            scroll_dir = str(payload.get("scroll_direction") or "").strip().lower()
            if scroll_dir in ("up", "down", "left", "right"):
                dir_btn = {"up": "4", "down": "5", "left": "6", "right": "7"}[scroll_dir]
                clicks = max(1, min(abs(int(payload.get("scroll_amount", payload.get("clicks", 3)))), 30))
                self._xdotool("click", "--repeat", str(clicks), dir_btn)
            else:
                dx_raw = payload.get("dx", payload.get("delta_x", payload.get("scroll_x")))
                dy_raw = payload.get("dy", payload.get("delta_y", payload.get("scroll_y", payload.get("clicks"))))
                if dx_raw is not None and int(dx_raw) != 0:
                    dx_val = int(dx_raw)
                    btn_x = "7" if dx_val > 0 else "6"
                    clicks_x = max(1, min(abs(dx_val), 30))
                    self._xdotool("click", "--repeat", str(clicks_x), btn_x)
                if dy_raw is not None:
                    dy_val = int(dy_raw)
                    if dy_val != 0 or dx_raw is None:
                        btn_y = "5" if dy_val >= 0 else "4"
                        clicks_y = max(1, min(abs(dy_val), 30))
                        self._xdotool("click", "--repeat", str(clicks_y), btn_y)
                elif dx_raw is None:
                    self._xdotool("click", "--repeat", "3", "5")
        elif kind == "hold_key":
            raw_keys = payload.get("key")
            if raw_keys is None:
                raw_keys = payload.get("keys")
            if raw_keys is None:
                raw_keys = payload.get("text")
            tokens = _normalize_key_tokens(raw_keys)
            if not tokens:
                raise ValueError("hold_key requires a key name")
            dur_s = min(max(float(payload.get("duration", 0.25)), 0.0), 10.0)
            try:
                for tok in tokens:
                    self._xdotool("keydown", tok)
                if dur_s > 0:
                    time.sleep(dur_s)
            finally:
                for tok in reversed(tokens):
                    try:
                        self._xdotool("keyup", tok)
                    except Exception:  # noqa: BLE001
                        pass
            result["duration"] = dur_s
        elif kind == "wait":
            if payload.get("duration") is not None:
                dur_s = min(max(float(payload["duration"]), 0.0), 10.0)
                time.sleep(dur_s)
                result["duration"] = dur_s
            else:
                ms = min(max(int(payload.get("ms", 500)), 0), 10_000)
                time.sleep(ms / 1000.0)
                result["ms"] = ms
        else:
            raise ValueError(f"unsupported desktop action: {kind!r}")

        # Redact typed text / keystrokes so passwords or PII never land in logs or artifacts.
        compact_args: dict[str, Any] = {}
        for k, v in payload.items():
            if k == "image_base64":
                continue
            if k == "text":
                compact_args["length"] = len(str(v or ""))
            elif k in ("key", "keys"):
                tokens = v if isinstance(v, list) else str(v or "").split()
                compact_args["keys"] = [tok if len(str(tok)) > 1 else "<char>" for tok in tokens]
            else:
                compact_args[k] = v

        with self._lock:
            if actor == AGENT and len(self._actions) < 2000:
                self._actions.append({"at": time.time(), "actor": actor, "action": kind, "arguments": compact_args})
            recorder = self._recorder
        if actor == AGENT and self.door is not None:
            self.door.enter(
                ToolCall(
                    action=f"desktop.{kind}",
                    name=kind,
                    arguments=compact_args,
                    actor=AGENT,
                    method="POST",
                )
            )
        if recorder is not None and kind not in ("screenshot", "cursor_position"):
            time.sleep(0.1)
            after_png = self.screenshot()
            recorder.record_step(
                surface="desktop",
                action=kind,
                detail={"actor": actor, **compact_args},
                before_png=before_png,
                after_png=after_png,
                x=x_val,
                y=y_val,
            )
        return result

    # -- inspection & HostedWorld snapshot -----------------------------------------------------

    def windows(self) -> list[dict[str, str]]:
        wmctrl = shutil.which("wmctrl")
        if not wmctrl:
            return []
        try:
            done = subprocess.run(
                [wmctrl, "-l"],
                env=self._x11_env(),
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            out = []
            for line in done.stdout.splitlines():
                parts = line.split(None, 3)
                if len(parts) >= 4:
                    out.append({"id": parts[0], "desktop": parts[1], "host": parts[2], "title": parts[3]})
            return out
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("wmctrl failed: %s", exc)
            return []

    def active_window(self) -> str:
        try:
            return self._xdotool("getactivewindow", "getwindowname")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return ""

    def workspace_files(self) -> list[dict[str, Any]]:
        if not self.workspace_dir.is_dir():
            return []
        out = []
        for path in sorted(self.workspace_dir.rglob("*")):
            if path.is_file() and path.name != ".Xauthority":
                out.append(
                    {
                        "path": path.relative_to(self.workspace_dir).as_posix(),
                        "size": path.stat().st_size,
                    }
                )
        return out

    def actions(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._actions)

    def snapshot(self) -> dict[str, Any]:
        snap: dict[str, Any] = {
            "display": self.display,
            "viewport": {"width": self.width, "height": self.height},
            "active_window": self.active_window(),
            "windows": self.windows(),
            "a11y_tree": _read_atspi_tree(self.display, self._xauthority),
            "workspace_files": self.workspace_files(),
            "actions": self.actions(),
        }
        if self.browser is not None:
            try:
                snap["browser"] = self.browser.snapshot()
            except (RuntimeError, TimeoutError, OSError) as exc:
                logger.warning("desktop browser snapshot failed: %s", exc)
                snap["browser_error"] = str(exc)
        return snap

    def capture_surface_state(self) -> dict[str, Any]:
        """Capture mid-episode desktop workspace files (excluding .Xauthority) and optional browser surface state."""
        from .world import files as world_files

        ws_snap: dict[str, Any] = {}
        if self.workspace_dir.is_dir():
            ws_snap = dict(world_files.snapshot(self.workspace_dir))
            ws_snap.pop(".Xauthority", None)
        browser_state = (
            self.browser.capture_surface_state() if self.browser is not None else None
        )
        return {
            "kind": "desktop_surface_state",
            "workspace_files": ws_snap,
            "browser": browser_state,
        }

    def restore_surface_state(self, state: Mapping[str, Any]) -> None:
        """Restore a mid-episode desktop surface snapshot while preserving ``.Xauthority``."""
        from .world import files as world_files

        ws_snap = state.get("workspace_files")
        if isinstance(ws_snap, Mapping) and "." in ws_snap:
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            saved = {k: v for k, v in ws_snap.items() if k != ".Xauthority"}
            xauth_path = self.workspace_dir / ".Xauthority"
            xauth_data: bytes | None = None
            xauth_mode: int | None = None
            if xauth_path.is_file() and not xauth_path.is_symlink():
                xauth_data = xauth_path.read_bytes()
                xauth_mode = xauth_path.stat().st_mode & 0o777
            # Remove current workspace entries except .Xauthority, then materialize saved snapshot cleanly.
            current = world_files.snapshot(self.workspace_dir)
            current.pop(".", None)
            current.pop(".Xauthority", None)
            for rel_path in sorted(
                current, key=lambda val: (val.count("/"), val), reverse=True
            ):
                target = self.workspace_dir / rel_path
                if current[rel_path].data is None:
                    try:
                        target.rmdir()
                    except OSError:
                        pass
                else:
                    target.unlink(missing_ok=True)
            for rel_path, entry in saved.items():
                if rel_path == ".":
                    continue
                if entry.data is None:
                    (self.workspace_dir / rel_path).mkdir(parents=True, exist_ok=True)
                else:
                    world_files.write(self.workspace_dir, rel_path, entry.data, mode=entry.mode)
            if xauth_data is not None and not xauth_path.exists():
                world_files.write(self.workspace_dir, ".Xauthority", xauth_data, mode=xauth_mode or 0o600)

        browser_state = state.get("browser")
        if self.browser is not None and isinstance(browser_state, Mapping):
            self.browser.restore_surface_state(browser_state)
        with self._lock:
            self._actions.clear()

    def reset(self) -> None:
        """Clean ALL workspace files (including dotfiles), browser context, and action logs."""
        if self.workspace_dir.is_dir():
            for child in self.workspace_dir.iterdir():
                if child.name == ".Xauthority":
                    continue
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
        if self.browser is not None:
            self.browser.reset()
        with self._lock:
            self._actions.clear()

    def environment(self) -> dict[str, str]:
        env = {
            "DISPLAY": self.display,
            "ALK_DESKTOP_URL": self.daemon_url,
            "ALK_DESKTOP_TOKEN": self.token,
            "ALK_DESKTOP_WIDTH": str(self.width),
            "ALK_DESKTOP_HEIGHT": str(self.height),
            "ALK_DESKTOP_WORKSPACE": str(self.workspace_dir),
        }
        if self._xauthority:
            env["XAUTHORITY"] = self._xauthority
        if self._vnc_port is not None:
            env["ALK_VNC_PORT"] = str(self._vnc_port)
        if self.browser is not None:
            env.update(self.browser.environment())
        return env

    def close(self) -> None:
        if self._daemon is not None:
            try:
                self._daemon.shutdown()
                self._daemon.server_close()
            except OSError as exc:
                logger.warning("desktop daemon close warning: %s", exc)
            self._daemon = None
        if self.browser is not None:
            self.browser.close()
            self.browser = None
        for proc in (self._vnc_proc, self._wm_proc, self._xvfb_proc):
            _kill_proc_group(proc)
        self._vnc_proc = None
        self._wm_proc = None
        self._xvfb_proc = None
        if self._display_num is not None:
            _release_display(self._display_num)
            self._display_num = None
