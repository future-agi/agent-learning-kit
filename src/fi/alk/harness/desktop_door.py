"""Managed Linux Desktop (Xvfb + Xauthority + Openbox + authenticated alk-desktopd + headed Chromium).

Starts one virtual display per world slot with per-world random-path Xauthority cookies (no ``-ac``),
allowlisted child environment and optional OS privilege drop (``svc-agent``) on Xvfb, Openbox, and
``xdotool``, strict X11 keysym allowlisting with ``--`` option terminators, serialized HTTP action
execution (no ``open_app``, no agent-callable ``/reset``), secret-redacted WorldDoor logging, and
process-group teardown.

Note on OS isolation: when multiple concurrent worlds share one ``svc-agent`` UID, Xauthority files
are placed in unguessable mode-0700 per-world directories (0600 cookie file); strict OS-level
isolation between simultaneous desktop worlds requires distinct OS users or separate sandboxes.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .browser_door import (
    BrowserSession,
    can_drop_privileges,
    safe_chown,
    safe_token_equal,
    sanitized_child_env,
)
from .privilege import set_no_new_privs
from .visual_evidence import VisualRecorder
from .world_door import AGENT, ActionLog, Executed, ToolCall, WorldDoor

logger = logging.getLogger(__name__)
_ACTIVE_DESKTOP_TMP_LOCK = threading.Lock()
_ACTIVE_DESKTOP_TMP_SESSIONS: set[int] = set()

_DISPLAY_LOCK = threading.Lock()
_ALLOCATED_DISPLAYS: set[int] = set()

_BUTTON_MAP = {"left": "1", "middle": "2", "right": "3"}
_VALID_TERMINATE_STATUSES: frozenset[str] = frozenset({"success", "failure"})

_KEYSYM_MAP: dict[str, str] = {
    "ENTER": "Return",
    "RETURN": "Return",
    "CTRL": "Control_L",
    "CONTROL": "Control_L",
    "CONTROL_L": "Control_L",
    "CONTROL_R": "Control_R",
    "ALT": "Alt_L",
    "ALT_L": "Alt_L",
    "ALT_R": "Alt_R",
    "OPTION": "Alt_L",
    "SHIFT": "Shift_L",
    "SHIFT_L": "Shift_L",
    "SHIFT_R": "Shift_R",
    "CMD": "Super_L",
    "COMMAND": "Super_L",
    "META": "Super_L",
    "SUPER": "Super_L",
    "SUPER_L": "Super_L",
    "SUPER_R": "Super_R",
    "WIN": "Super_L",
    "ESC": "Escape",
    "ESCAPE": "Escape",
    "BACKSPACE": "BackSpace",
    "TAB": "Tab",
    "ISO_LEFT_TAB": "ISO_Left_Tab",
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
    "INSERT": "Insert",
    "HOME": "Home",
    "END": "End",
    "PAGEUP": "Page_Up",
    "PAGE_UP": "Page_Up",
    "PAGEDOWN": "Page_Down",
    "PAGE_DOWN": "Page_Down",
    "CAPS_LOCK": "Caps_Lock",
    "CAPSLOCK": "Caps_Lock",
    "NUM_LOCK": "Num_Lock",
    "SCROLL_LOCK": "Scroll_Lock",
    "PRINT": "Print",
    "PAUSE": "Pause",
    "MENU": "Menu",
    "-": "minus",
    "_": "underscore",
    "=": "equal",
    "+": "plus",
    "[": "bracketleft",
    "]": "bracketright",
    "{": "braceleft",
    "}": "braceright",
    "\\": "backslash",
    "|": "bar",
    ";": "semicolon",
    ":": "colon",
    "'": "apostrophe",
    '"': "quotedbl",
    ",": "comma",
    ".": "period",
    "<": "less",
    ">": "greater",
    "/": "slash",
    "?": "question",
    "`": "grave",
    "~": "asciitilde",
    "!": "exclam",
    "@": "at",
    "#": "numbersign",
    "$": "dollar",
    "%": "percent",
    "^": "asciicircum",
    "&": "ampersand",
    "*": "asterisk",
    "(": "parenleft",
    ")": "parenright",
}
_MODIFIER_KEYSYMS = frozenset(
    {
        "Control_L",
        "Control_R",
        "Alt_L",
        "Alt_R",
        "Shift_L",
        "Shift_R",
        "Super_L",
        "Super_R",
    }
)
_ALLOWED_KEYSYMS = frozenset(
    {
        *_KEYSYM_MAP.values(),
        *(f"F{i}" for i in range(1, 25)),
        *(f"KP_{i}" for i in range(10)),
        "KP_Enter",
        "KP_Add",
        "KP_Subtract",
        "KP_Multiply",
        "KP_Divide",
        "KP_Decimal",
        "KP_Home",
        "KP_End",
        "KP_Up",
        "KP_Down",
        "KP_Left",
        "KP_Right",
        "KP_Page_Up",
        "KP_Page_Down",
        "KP_Insert",
        "KP_Delete",
        "KP_Tab",
        "KP_Space",
        "XF86Back",
        "XF86Forward",
        "XF86Refresh",
        "XF86AudioRaiseVolume",
        "XF86AudioLowerVolume",
        "XF86AudioMute",
    }
)
_ALLOWED_KEYSYM_LOOKUP = {k.lower(): k for k in _ALLOWED_KEYSYMS}
_SINGLE_ASCII_ALNUM_RE = re.compile(r"^[A-Za-z0-9]$")
_UNICODE_KEYSYM_RE = re.compile(r"^U[0-9A-Fa-f]{4,6}$")
_TYPE_CHUNK_SIZE = 200
_DRAG_STEPS = 12


def _normalize_single_key(part: str) -> str:
    """Validate and map a single key name strictly against the X11 keysym allowlist.

    Rejects unknown tokens and xdotool subcommands (e.g. ``exec``, ``search``, ``window*``, flags)
    with ``ValueError`` so command chaining into ``xdotool`` is impossible.
    """
    cleaned = part.strip()
    if not cleaned:
        return ""
    if cleaned in _KEYSYM_MAP:
        return _KEYSYM_MAP[cleaned]
    mapped = _KEYSYM_MAP.get(cleaned.upper())
    if mapped is not None:
        return mapped
    if _SINGLE_ASCII_ALNUM_RE.fullmatch(cleaned):
        return cleaned
    if _UNICODE_KEYSYM_RE.fullmatch(cleaned):
        return cleaned
    canonical = _ALLOWED_KEYSYM_LOOKUP.get(cleaned.lower())
    if canonical is not None:
        return canonical
    raise ValueError(f"unsupported or unsafe X11 keysym token: {cleaned!r}")


def _normalize_key_tokens(raw_keys: Any) -> list[str]:
    """Normalize and strictly validate OpenAI/Anthropic key names into safe X11 keysyms."""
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
        if len(normalized) >= 2 and all(
            k in _MODIFIER_KEYSYMS for k in normalized[:-1]
        ):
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
            if (
                Path(f"/tmp/.X11-unix/X{num}").exists()
                or Path(f"/tmp/.X{num}-lock").exists()
            ):
                continue
            _ALLOCATED_DISPLAYS.add(num)
            return num
    raise RuntimeError("No free X11 display numbers available in range 90..289")


def _release_display(num: int) -> None:
    with _DISPLAY_LOCK:
        _ALLOCATED_DISPLAYS.discard(num)


def _create_xauthority(path: Path, display: str) -> str | None:
    """Generate a per-world MIT-MAGIC-COOKIE-1 Xauthority file inside a mode-0700 directory."""
    xauth = shutil.which("xauth")
    if not xauth:
        return None
    cookie = secrets.token_hex(16)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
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


def _read_atspi_tree(
    display: str,
    xauthority: str | None,
    *,
    dbus_address: str | None = None,
    max_nodes: int = 120,
    run_kwargs: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Linux AT-SPI2 accessibility tree snapshot with roles, names, states, and screen bounding boxes."""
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
        "  if len(out) >= limit or depth > 8 or node is None:\n"
        "    return\n"
        "  try:\n"
        "    role = node.get_role_name() or ''\n"
        "    name = (node.get_name() or '')[:160]\n"
        "    states = []\n"
        "    try:\n"
        "      ss = node.get_state_set()\n"
        "      if ss is not None:\n"
        "        for st in ss.get_states():\n"
        "          states.append(st.value_nick)\n"
        "    except Exception:\n"
        "      pass\n"
        "    bbox = None\n"
        "    try:\n"
        "      comp = node.get_component_iface()\n"
        "      if comp is not None:\n"
        "        rect = comp.get_extents(Atspi.CoordType.SCREEN)\n"
        "        if rect and rect.width > 0 and rect.height > 0:\n"
        "          bbox = {'x': int(rect.x), 'y': int(rect.y), 'width': int(rect.width), 'height': int(rect.height)}\n"
        "    except Exception:\n"
        "      pass\n"
        "    if name or role in ('frame', 'push button', 'text', 'entry', 'link', 'menu item', 'check box', 'page tab', 'application'):\n"
        "      item = {'role': role, 'name': name, 'depth': depth}\n"
        "      if bbox is not None:\n"
        "        item['bbox'] = bbox\n"
        "      if states:\n"
        "        item['states'] = states[:8]\n"
        "      out.append(item)\n"
        "    count = min(node.get_child_count(), 48)\n"
        "    for i in range(count):\n"
        "      walk(node.get_child_at_index(i), depth + 1)\n"
        "  except Exception:\n"
        "    pass\n"
        "try:\n"
        "  desk = Atspi.get_desktop(0)\n"
        "  for i in range(min(desk.get_child_count(), 24)):\n"
        "    walk(desk.get_child_at_index(i), 0)\n"
        "except Exception:\n"
        "  pass\n"
        "print(json.dumps(out))\n"
    )
    if run_kwargs is not None:
        sub_kwargs: dict[str, Any] = dict(run_kwargs)
    else:
        extra: dict[str, str] = {
            "DISPLAY": display,
            "GTK_MODULES": "gail:atk-bridge",
            "NO_AT_BRIDGE": "0",
            "ACCESSIBILITY_ENABLED": "1",
        }
        if xauthority:
            extra["XAUTHORITY"] = xauthority
        if dbus_address:
            extra["DBUS_SESSION_BUS_ADDRESS"] = dbus_address
        sub_kwargs = {
            "env": sanitized_child_env(extra),
            "capture_output": True,
            "text": True,
            "check": False,
        }
    try:
        done = subprocess.run(
            ["/usr/bin/python3", "-I", "-c", script],
            timeout=3.0,
            **sub_kwargs,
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
        first_page: str | None = None,
        spki_pin: str | None = None,
        egress_proxy: Any = None,
        uid: int | None = None,
        gid: int | None = None,
        token: str | None = None,
        log: ActionLog | None = None,
        recorder: VisualRecorder | None = None,
        app: str = "",
        design_width: int = 1080,
        design_height: int = 1080,
    ) -> None:
        cleaned_app = str(app or "").strip().lower()
        if cleaned_app not in ("", "inkscape"):
            raise ValueError(
                f"unsupported desktop app {app!r}; expected '' or 'inkscape'"
            )
        self.app = cleaned_app
        self.design_width = max(1, int(design_width))
        self.design_height = max(1, int(design_height))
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
        self.first_page = str(first_page or "").strip() or None
        self._spki_pin = str(spki_pin or "").strip() or None
        self._egress_proxy = egress_proxy
        self._uid = uid
        self._gid = gid
        self.token = token or secrets.token_urlsafe(24)
        self._log = log
        self._recorder = recorder
        self.door = (
            WorldDoor(_DesktopDoorExecutor(), log, _DesktopDoorExecutor())
            if log is not None
            else None
        )
        self._lock = threading.Lock()
        self._action_lock = threading.RLock()
        self._actions: list[dict[str, Any]] = []
        self._terminated: bool = False
        self._terminate_status: str | None = None
        self._reset_failed: str | None = None
        self._display_num: int | None = None
        self._harness_xauth_dir: Path | None = None
        self._harness_xauthority: str | None = None
        self._xauth_dir: Path | None = None
        self._xauthority: str | None = None
        self._xvfb_proc: subprocess.Popen[bytes] | None = None
        self._dbus_dir: Path | None = None
        self._dbus_proc: subprocess.Popen[bytes] | None = None
        self._dbus_address: str | None = None
        self._atspi_proc: subprocess.Popen[bytes] | None = None
        self._wm_proc: subprocess.Popen[bytes] | None = None
        self._terminal_proc: subprocess.Popen[bytes] | None = None
        self._app_proc: subprocess.Popen[bytes] | None = None
        self._vnc_proc: subprocess.Popen[bytes] | None = None
        self._vnc_port: int | None = None
        self._vnc_auth_file: Path | None = None
        self.browser: BrowserSession | None = None
        self._daemon: ThreadingHTTPServer | None = None
        self._daemon_thread: threading.Thread | None = None
        self._daemon_port: int | None = None
        self._tmp_root: Path = Path("/tmp")
        self._tmp_baseline: dict[str, tuple[int, int]] = {}
        with _ACTIVE_DESKTOP_TMP_LOCK:
            _ACTIVE_DESKTOP_TMP_SESSIONS.add(id(self))
        self._tmp_baseline = self._snapshot_tmp_paths()

    @staticmethod
    def _is_ignored_tmp_name(name: str) -> bool:
        return (
            not name
            or name.startswith(".")
            or name.startswith("alk-")
            or name.startswith("alk_")
            or name.startswith("pytest-")
            or name.startswith("systemd-")
            or name.startswith("playwright")
            or name.startswith("chromium")
            or name.startswith("claude")
            or name.startswith("mcp-")
        )

    def _can_inspect_shared_tmp(self) -> bool:
        """Fail closed on host /tmp scanning when >1 DesktopSession shares the same host /tmp."""
        if self._tmp_root != Path("/tmp"):
            return True
        with _ACTIVE_DESKTOP_TMP_LOCK:
            return len(_ACTIVE_DESKTOP_TMP_SESSIONS) <= 1

    def _snapshot_tmp_paths(self) -> dict[str, tuple[int, int]]:
        """Snapshot non-harness regular files under self._tmp_root (depth <= 2) owned by the session uid."""
        tmp_root = self._tmp_root
        if not tmp_root.is_dir() or not self._can_inspect_shared_tmp():
            return {}
        target_uid = self._uid if self._uid is not None else os.getuid()
        out: dict[str, tuple[int, int]] = {}
        try:
            entries = list(tmp_root.iterdir())
        except OSError:
            return out
        for entry in entries:
            if self._is_ignored_tmp_name(entry.name) or entry.is_symlink():
                continue
            try:
                st = entry.lstat()
            except OSError:
                continue
            if st.st_uid != target_uid:
                continue
            if stat.S_ISREG(st.st_mode):
                out[entry.as_posix()] = (st.st_mtime_ns, st.st_size)
            elif stat.S_ISDIR(st.st_mode):
                try:
                    for child in entry.iterdir():
                        if self._is_ignored_tmp_name(child.name) or child.is_symlink():
                            continue
                        try:
                            cst = child.lstat()
                        except OSError:
                            continue
                        if cst.st_uid == target_uid and stat.S_ISREG(cst.st_mode):
                            out[child.as_posix()] = (cst.st_mtime_ns, cst.st_size)
                except OSError:
                    continue
        return out

    def _safe_unlink_tmp_file(self, abs_path: str) -> None:
        """Unlink a trial-created regular file under self._tmp_root using O_NOFOLLOW + dir_fd."""
        import stat as _stat

        target_uid = self._uid if self._uid is not None else os.getuid()
        try:
            rel = Path(abs_path).relative_to(self._tmp_root)
        except ValueError:
            return
        parts = rel.parts
        if not parts or len(parts) > 2 or any(self._is_ignored_tmp_name(p) for p in parts):
            return
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        root_fd = -1
        parent_fd = -1
        try:
            root_fd = os.open(str(self._tmp_root), dir_flags)
            if len(parts) == 1:
                fd_to_use = root_fd
                leaf = parts[0]
            else:
                parent_fd = os.open(parts[0], dir_flags, dir_fd=root_fd)
                pst = os.fstat(parent_fd)
                if pst.st_uid != target_uid:
                    return
                fd_to_use = parent_fd
                leaf = parts[1]
            fst = os.stat(leaf, dir_fd=fd_to_use, follow_symlinks=False)
            if fst.st_uid == target_uid and _stat.S_ISREG(fst.st_mode):
                os.unlink(leaf, dir_fd=fd_to_use)
        except OSError:
            return
        finally:
            if parent_fd >= 0:
                os.close(parent_fd)
            if root_fd >= 0:
                os.close(root_fd)

    @property
    def display(self) -> str:
        if self._display_num is None:
            raise RuntimeError("DesktopSession has not been started")
        return f":{self._display_num}"

    @property
    def xauthority(self) -> str | None:
        return self._harness_xauthority or self._xauthority

    @property
    def daemon_url(self) -> str:
        if self._daemon_port is None:
            raise RuntimeError("DesktopSession daemon has not been started")
        return f"http://127.0.0.1:{self._daemon_port}"

    @property
    def terminated(self) -> bool:
        """Whether the agent has signalled episode completion via ``terminate``."""
        with self._lock:
            return self._terminated

    @property
    def terminate_status(self) -> str | None:
        """Agent-declared termination status (``'success'`` | ``'failure'`` | ``None``).

        Diagnostic signal only — NEVER used as a self-reported episode reward.
        """
        with self._lock:
            return self._terminate_status

    @property
    def reset_failed(self) -> str | None:
        """Error summary from the most recent failed ``reset()``, or ``None`` if healthy."""
        with self._lock:
            return self._reset_failed

    def screen_size(self) -> tuple[int, int]:
        """Return live ``(width, height)`` from Xvfb geometry, falling back to configured bounds."""
        if self._display_num is not None and shutil.which("xdotool"):
            try:
                raw = self._xdotool("getdisplaygeometry", timeout=3.0)
                parts = raw.split()
                if len(parts) >= 2:
                    w, h = int(parts[0]), int(parts[1])
                    if w > 0 and h > 0:
                        return w, h
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                pass
        return int(self.width), int(self.height)

    def set_recorder(self, recorder: VisualRecorder | None) -> None:
        with self._lock:
            prev = self._recorder
            self._recorder = recorder
        if prev is not None and prev is not recorder:
            detach = getattr(prev, "set_desktop_capture", None)
            if callable(detach):
                detach(None)
        if recorder is not None:
            bind = getattr(recorder, "set_desktop_capture", None)
            if callable(bind):
                bind(self.screenshot)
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
            kwargs["preexec_fn"] = set_no_new_privs
        return kwargs

    def _setup_agent_xauthority(self, harness_xauth_path: Path) -> Path:
        """Create the agent's private ``.xauth-*/.Xauthority`` copy and chown it to the world user."""
        self.desktop_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self._xauth_dir = self.desktop_dir / f".xauth-{secrets.token_hex(12)}"
        self._xauth_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._xauth_dir, 0o700)
        xauth_path = self._xauth_dir / ".Xauthority"
        if self._harness_xauthority:
            cookie_bytes = harness_xauth_path.read_bytes()
            fd = os.open(
                xauth_path,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                os.write(fd, cookie_bytes)
            finally:
                os.close(fd)
            os.chmod(xauth_path, 0o600)
            self._xauthority = str(xauth_path)
        else:
            self._xauthority = None
        if (
            self._uid is not None
            and self._gid is not None
            and can_drop_privileges()
        ):
            if not self._xauthority:
                raise RuntimeError(
                    "xauth failed to generate Xauthority cookie under PER_USER isolation"
                )
            for path in (self.desktop_dir, self.workspace_dir, self._xauth_dir):
                safe_chown(path, self._uid, self._gid)
            safe_chown(xauth_path, self._uid, self._gid)
        return xauth_path

    def start(self) -> None:
        if self._xvfb_proc is not None and self._xvfb_proc.poll() is None:
            return
        try:
            xvfb_bin = shutil.which("Xvfb")
            if not xvfb_bin:
                raise FileNotFoundError(
                    "Xvfb is not installed; run Desktop agents in the hosted image (Dockerfile.hosted)."
                )
            self.desktop_dir.mkdir(parents=True, exist_ok=True)
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            self._display_num = _allocate_display()
            disp = self.display

            self._harness_xauth_dir = Path(tempfile.mkdtemp(prefix="alk-x11-"))
            os.chmod(self._harness_xauth_dir, 0o700)
            harness_xauth_path = self._harness_xauth_dir / ".Xauthority"
            self._harness_xauthority = _create_xauthority(harness_xauth_path, disp)
            self._setup_agent_xauthority(harness_xauth_path)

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
            self._start_accessibility_bus()

            env = self._x11_env(daemon=True)
            openbox = shutil.which("openbox")
            if openbox:
                ob_cmd = [openbox]
                if self.app == "inkscape":
                    rc_path = self._write_no_terminal_openbox_config()
                    ob_cmd.extend(["--config-file", str(rc_path)])
                self._wm_proc = subprocess.Popen(ob_cmd, **self._popen_kwargs(env))
                time.sleep(0.25)
            xsetroot = shutil.which("xsetroot")
            if xsetroot:
                try:
                    subprocess.run(
                        [xsetroot, "-solid", "#1e293b"],
                        timeout=2.0,
                        **self._run_as_agent_kwargs(env),
                    )
                except Exception:  # noqa: BLE001 - purely cosmetic desktop root wallpaper
                    pass

            if self.enable_vnc:
                x11vnc = shutil.which("x11vnc")
                if x11vnc:
                    # Write an 8-byte RFB DES-auth key atomically at mode 0600 (no cleartext
                    # password on disk or in argv; DES is bijective over 8-byte RFB blocks).
                    auth_file = self.desktop_dir / ".vncauth"
                    auth_file.unlink(missing_ok=True)
                    fd = os.open(
                        auth_file,
                        os.O_WRONLY
                        | os.O_CREAT
                        | os.O_EXCL
                        | getattr(os, "O_NOFOLLOW", 0),
                        0o600,
                    )
                    try:
                        os.write(fd, secrets.token_bytes(8))
                    finally:
                        os.close(fd)
                    self._vnc_auth_file = auth_file
                    if (
                        self._uid is not None
                        and self._gid is not None
                        and can_drop_privileges()
                    ):
                        safe_chown(auth_file, self._uid, self._gid)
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
                            str(auth_file),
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
                    dbus_address=self._dbus_address,
                    enable_accessibility=True,
                    egress_proxy=self._egress_proxy,
                    spki_pin=self._spki_pin,
                )
                self.browser.start()
            elif self.app == "inkscape":
                self._launch_inkscape_app()
            else:
                self._launch_workspace_terminal()

            self._start_daemon()
        except BaseException:
            self.close()
            raise

    def _write_no_terminal_openbox_config(self) -> Path:
        """Write an Openbox rc.xml + menu.xml with no terminal entries (prevents hand-editing SVG)."""
        ob_dir = self.desktop_dir / "openbox"
        ob_dir.mkdir(parents=True, exist_ok=True)
        menu_path = ob_dir / "menu.xml"
        rc_path = ob_dir / "rc.xml"
        menu_path.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<openbox_menu>\n"
            '  <menu id="root-menu" label="DesignWorld">\n'
            '    <item label="Inkscape">\n'
            '      <action name="Execute"><command>inkscape</command></action>\n'
            "    </item>\n"
            "  </menu>\n"
            "</openbox_menu>\n",
            encoding="utf-8",
        )
        rc_path.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<openbox_config>\n"
            "  <menu>\n"
            f"    <file>{menu_path}</file>\n"
            "  </menu>\n"
            "  <applications>\n"
            '    <application class="*">\n'
            "      <maximized>yes</maximized>\n"
            "    </application>\n"
            "  </applications>\n"
            "</openbox_config>\n",
            encoding="utf-8",
        )
        return rc_path

    def _clear_inkscape_settings(self) -> None:
        """Delete saved Inkscape preferences, caches, and recent-files history before launch/reset."""
        for base in (self.workspace_dir, self.desktop_dir):
            for rel in (
                ".config/inkscape",
                ".cache/inkscape",
                ".local/share/recently-used.xbel",
            ):
                target = base / rel
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                elif target.exists():
                    target.unlink(missing_ok=True)

    def _write_blank_design_svg(
        self,
        *,
        width: int | None = None,
        height: int | None = None,
        filename: str = "design.svg",
    ) -> Path:
        """Create a fresh blank SVG canvas of the task's dimensions inside ``self.workspace_dir``."""
        w = max(1, int(width if width is not None else self.design_width))
        h = max(1, int(height if height is not None else self.design_height))
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        svg_path = self.workspace_dir / filename
        svg_content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
            f'viewBox="0 0 {w} {h}">\n'
            f'  <rect id="background" x="0" y="0" width="{w}" height="{h}" fill="#ffffff"/>\n'
            "</svg>\n"
        )
        svg_path.write_text(svg_content, encoding="utf-8")
        if self._uid is not None and self._gid is not None and can_drop_privileges():
            safe_chown(svg_path, self._uid, self._gid)
        return svg_path

    def _launch_inkscape_app(
        self,
        *,
        width: int | None = None,
        height: int | None = None,
    ) -> None:
        """Clear Inkscape settings, create blank ``design.svg``, launch Inkscape, and maximize.

        Raises ``WorldUnavailable`` (INV-5) if Inkscape cannot be found or fails to start so
        a blank ``design.svg`` is never silently graded as 0.0.
        """
        from .world.errors import WorldUnavailable

        if self._app_proc is not None:
            _kill_proc_group(self._app_proc)
            self._app_proc = None
        if self._display_num is None or self.start_browser:
            return
        inkscape = shutil.which("inkscape")
        if not inkscape:
            raise WorldUnavailable(
                "inkscape binary not found; Inkscape desktop episode is unavailable"
            )
        self._clear_inkscape_settings()
        svg_path = self._write_blank_design_svg(width=width, height=height)
        app_env = self._x11_env(daemon=False)
        try:
            self._app_proc = subprocess.Popen(
                [inkscape, str(svg_path)],
                **self._popen_kwargs(app_env),
            )
        except OSError as exc:
            svg_path.unlink(missing_ok=True)
            raise WorldUnavailable(
                f"inkscape failed to launch; Inkscape desktop episode is unavailable: {exc}"
            ) from exc
        wmctrl = shutil.which("wmctrl")
        if wmctrl:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if self._app_proc.poll() is not None:
                    break
                try:
                    done = subprocess.run(
                        [wmctrl, "-r", "Inkscape", "-b", "add,maximized_vert,maximized_horz"],
                        timeout=1.5,
                        check=False,
                        **self._run_as_agent_kwargs(app_env),
                    )
                    if done.returncode == 0:
                        break
                except Exception:  # noqa: BLE001
                    break
                time.sleep(0.25)
        if self._app_proc.poll() is not None:
            rc = self._app_proc.returncode
            self._app_proc = None
            svg_path.unlink(missing_ok=True)
            raise WorldUnavailable(
                f"inkscape exited immediately during launch (code {rc}); episode is unavailable"
            )

    def app_exit_status(self) -> int | None:
        """Return managed desktop app process status: ``None`` running, ``>=0`` clean exit, ``<0`` signal crash."""
        proc = self._app_proc
        if proc is None:
            return None
        return proc.poll()

    def _launch_workspace_terminal(self) -> None:
        """Launch a fresh Workspace Terminal in ``self.workspace_dir`` for desktop-only worlds."""
        if self._terminal_proc is not None:
            _kill_proc_group(self._terminal_proc)
            self._terminal_proc = None
        if self._display_num is None or self.start_browser:
            return
        xterm = shutil.which("xterm")
        if not xterm:
            return
        term_env = self._x11_env(daemon=False)
        term_env["HISTFILE"] = "/dev/null"
        try:
            self._terminal_proc = subprocess.Popen(
                [
                    xterm,
                    "-bg",
                    "#0f172a",
                    "-fg",
                    "#e2e8f0",
                    "-geometry",
                    "100x28+80+60",
                    "-title",
                    "Workspace Terminal",
                    "-e",
                    "bash",
                    "-lc",
                    'cd "$HOME" && ls -la; exec bash',
                ],
                **self._popen_kwargs(term_env),
            )
        except OSError as exc:
            logger.warning("desktop: xterm launch skipped: %s", exc)

    def _start_accessibility_bus(self) -> None:
        """Start an isolated per-display D-Bus session and AT-SPI2 registry daemon when installed."""
        dbus_daemon = shutil.which("dbus-daemon")
        if not dbus_daemon:
            return
        # Keep the Unix domain socket path short (<60 bytes) so it never exceeds Linux's 108-byte sun_path limit.
        sock_dir = Path(tempfile.gettempdir()) / f"alk-dbus-{secrets.token_hex(6)}"
        sock_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(sock_dir, 0o700)
        if self._uid is not None and self._gid is not None and can_drop_privileges():
            safe_chown(sock_dir, self._uid, self._gid)
        self._dbus_dir = sock_dir
        sock_path = sock_dir / "bus"
        address = f"unix:path={sock_path}"
        popen_kw = self._popen_kwargs(self._x11_env())
        try:
            self._dbus_proc = subprocess.Popen(
                [
                    dbus_daemon,
                    "--session",
                    f"--address={address}",
                    "--nofork",
                    "--nopidfile",
                ],
                **popen_kw,
            )
        except OSError as exc:
            logger.warning("dbus-daemon failed to start: %s", exc)
            self._dbus_dir = None
            shutil.rmtree(sock_dir, ignore_errors=True)
            return
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._dbus_proc.poll() is not None:
                self._dbus_proc = None
                self._dbus_dir = None
                shutil.rmtree(sock_dir, ignore_errors=True)
                return
            if sock_path.exists():
                self._dbus_address = address
                break
            time.sleep(0.03)
        if not self._dbus_address:
            _kill_proc_group(self._dbus_proc)
            self._dbus_proc = None
            self._dbus_dir = None
            shutil.rmtree(sock_dir, ignore_errors=True)
            return
        # Launch at-spi-bus-launcher so GTK/Qt/Chromium apps register into this display's AT-SPI2 bus.
        for candidate in (
            "/usr/libexec/at-spi-bus-launcher",
            "/usr/lib/at-spi2-core/at-spi-bus-launcher",
            shutil.which("at-spi-bus-launcher") or "",
        ):
            if candidate and Path(candidate).is_file():
                try:
                    self._atspi_proc = subprocess.Popen(
                        [candidate, "--launch-immediately"],
                        **self._popen_kwargs(self._x11_env(daemon=True)),
                    )
                    time.sleep(0.15)
                except OSError as exc:
                    logger.warning("at-spi-bus-launcher failed: %s", exc)
                break

    @property
    def dbus_address(self) -> str | None:
        return self._dbus_address

    def _x11_env(self, *, daemon: bool = False) -> dict[str, str]:
        # Internal X11 daemons (openbox, at-spi-bus-launcher, x11vnc) must write their
        # .cache/openbox logs outside self.workspace_dir so baseline workspace snapshots
        # and post-reset clean workspace snapshots match deterministically.
        if daemon:
            wm_home = self.desktop_dir / ".wm-home"
            wm_home.mkdir(parents=True, exist_ok=True)
            if self._uid is not None and self._gid is not None and can_drop_privileges():
                safe_chown(wm_home, self._uid, self._gid)
            home_dir = str(wm_home)
        else:
            home_dir = str(self.workspace_dir)
        extra: dict[str, str] = {
            "DISPLAY": self.display,
            "HOME": home_dir,
            "GTK_MODULES": "gail:atk-bridge",
            "QT_ACCESSIBILITY": "1",
            "ACCESSIBILITY_ENABLED": "1",
            "NO_AT_BRIDGE": "0",
        }
        if daemon:
            extra["XDG_CACHE_HOME"] = str(Path(home_dir) / ".cache")
            extra["XDG_CONFIG_HOME"] = str(Path(home_dir) / ".config")
            extra["XDG_DATA_HOME"] = str(Path(home_dir) / ".local" / "share")
            extra["XDG_STATE_HOME"] = str(Path(home_dir) / ".local" / "state")
        if self._xauthority:
            extra["XAUTHORITY"] = self._xauthority
        if self._dbus_dir is not None:
            extra["XDG_RUNTIME_DIR"] = str(self._dbus_dir)
        if self._dbus_address:
            extra["DBUS_SESSION_BUS_ADDRESS"] = self._dbus_address
        return sanitized_child_env(extra)

    def _harness_x11_env(self) -> dict[str, str]:
        """Minimal X11 client env for harness-owned observation subprocesses (scrot, ffmpeg, wmctrl)."""
        extra: dict[str, str] = {"DISPLAY": self.display}
        if self._harness_xauth_dir is not None:
            extra["HOME"] = str(self._harness_xauth_dir)
        xauth = self._harness_xauthority or self._xauthority
        if xauth:
            extra["XAUTHORITY"] = xauth
        return sanitized_child_env(extra)

    def _await_x11(self, timeout: float = 10.0) -> None:
        sock_path = Path(f"/tmp/.X11-unix/X{self._display_num}")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._xvfb_proc is not None and self._xvfb_proc.poll() is not None:
                raise RuntimeError(
                    f"Xvfb exited early with code {self._xvfb_proc.returncode}"
                )
            if sock_path.exists():
                return
            time.sleep(0.05)
        raise TimeoutError(
            f"Xvfb display {self.display} did not start within {timeout}s"
        )

    def _start_daemon(self) -> None:
        session = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 30.0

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
                try:
                    if self.path == "/state":
                        self._send_json(200, session.snapshot())
                    elif self.path == "/screenshot":
                        png = session.screenshot()
                        self.send_response(200)
                        self.send_header("Content-Type", "image/png")
                        self.send_header("Content-Length", str(len(png)))
                        self.end_headers()
                        try:
                            self.wfile.write(png)
                        except (BrokenPipeError, ConnectionResetError):
                            pass
                    else:
                        self._send_json(404, {"error": "not_found"})
                except Exception:  # noqa: BLE001
                    logger.exception("alk-desktopd GET %s failed", self.path)
                    self._send_json(500, {"error": "internal_server_error"})

            def do_POST(self) -> None:  # noqa: N802
                if not self._authorized():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                # /reset is deliberately NOT exposed over HTTP so an agent cannot wipe its own evidence.
                if self.path != "/action":
                    self._send_json(404, {"error": "not_found"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                except ValueError:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                if length < 0:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                if length > 65_536:
                    self._send_json(413, {"error": "payload_too_large"})
                    return
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "json_body_must_be_object"})
                    return
                try:
                    result = session.execute_action(payload, actor=AGENT)
                    self._send_json(200, result)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception:  # noqa: BLE001
                    logger.exception("alk-desktopd POST /action failed")
                    self._send_json(500, {"error": "internal_server_error"})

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
        with self._lock:
            reset_failed = self._reset_failed
        if reset_failed is not None:
            raise RuntimeError(
                f"desktop_reset_failed: previous desktop reset failed ({reset_failed}); world must be replaced"
            )
        scrot = shutil.which("scrot")
        env = self._harness_x11_env()
        tmp_dir = (
            str(self._harness_xauth_dir)
            if self._harness_xauth_dir is not None and self._harness_xauth_dir.is_dir()
            else None
        )
        with tempfile.NamedTemporaryFile(
            suffix=".png", dir=tmp_dir, delete=False
        ) as tmp:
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
                if (
                    done.returncode == 0
                    and tmp_path.is_file()
                    and tmp_path.stat().st_size > 0
                ):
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

    def _run_as_agent_kwargs(self, env: dict[str, str]) -> dict[str, Any]:
        """Subprocess kwargs that drop privileges to ``svc-agent`` (never running as the harness user)."""
        kwargs: dict[str, Any] = {
            "env": env,
            "capture_output": True,
            "text": True,
            "check": False,
        }
        if self._uid is not None and can_drop_privileges():
            kwargs["user"] = self._uid
            if self._gid is not None:
                kwargs["group"] = self._gid
            kwargs["extra_groups"] = []
            kwargs["umask"] = 0o022
            kwargs["preexec_fn"] = set_no_new_privs
        return kwargs

    def _xdotool(self, *args: str, timeout: float = 10.0) -> str:
        xdotool = shutil.which("xdotool")
        if not xdotool:
            raise FileNotFoundError("xdotool is not installed")
        done = subprocess.run(
            [xdotool, *args],
            timeout=timeout,
            **self._run_as_agent_kwargs(self._x11_env()),
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"xdotool {' '.join(args)} failed: {done.stderr.strip()}"
            )
        return done.stdout.strip()

    def execute_action(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str = "harness",
        allow_post_terminate: bool = False,
    ) -> dict[str, Any]:
        """Execute one desktop action (Claude/OpenAI/Gemini CUA-compatible verbs) serialized under a lock.

        ``open_app`` and ``run_command`` are deliberately NOT offered: an agent with DISPLAY
        cannot ask the harness daemon to execute arbitrary shell commands.
        ``terminate`` records the stop signal only and NEVER sets an episode reward.
        ``allow_post_terminate=True`` is a harness-only escape hatch (e.g. post-episode document
        auto-save in ``surface_artifacts.capture_document``) and is ALWAYS ignored for ``actor == AGENT``.
        """
        with self._action_lock:
            return self._execute_action_locked(
                payload,
                actor=actor,
                allow_post_terminate=allow_post_terminate,
            )

    def _execute_action_locked(
        self,
        payload: Mapping[str, Any],
        *,
        actor: str = "harness",
        allow_post_terminate: bool = False,
    ) -> dict[str, Any]:
        kind = str(payload.get("action") or payload.get("type") or "").strip().lower()
        if not kind:
            raise ValueError("action is required")
        with self._lock:
            reset_failed = self._reset_failed
            already_terminated = self._terminated
        if reset_failed is not None:
            raise RuntimeError(
                f"desktop_reset_failed: previous desktop reset failed ({reset_failed}); world must be replaced"
            )
        if already_terminated and (actor == AGENT or not allow_post_terminate):
            raise ValueError(
                "desktop session is already terminated; subsequent desktop actions are blocked"
            )

        before_png = (
            self.screenshot()
            if (
                self._recorder is not None
                and kind
                not in ("screenshot", "cursor_position", "get_screen_size", "terminate")
            )
            else None
        )
        normalized_1000 = (
            str(payload.get("coord_space") or "").strip().lower() == "normalized_1000"
        )

        def _scale_x(raw: Any) -> int:
            try:
                v = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid x coordinate: {raw!r}") from exc
            if not math.isfinite(v):
                raise ValueError(f"non-finite x coordinate: {raw!r}")
            scaled = int(v * self.width / 1000) if normalized_1000 else int(v)
            if not (0 <= scaled <= self.width):
                raise ValueError(
                    f"x coordinate {scaled} out of display bounds [0, {self.width}]"
                )
            return scaled

        def _scale_y(raw: Any) -> int:
            try:
                v = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid y coordinate: {raw!r}") from exc
            if not math.isfinite(v):
                raise ValueError(f"non-finite y coordinate: {raw!r}")
            scaled = int(v * self.height / 1000) if normalized_1000 else int(v)
            if not (0 <= scaled <= self.height):
                raise ValueError(
                    f"y coordinate {scaled} out of display bounds [0, {self.height}]"
                )
            return scaled

        coord = payload.get("coordinate")
        raw_x = (
            payload.get("x")
            if payload.get("x") is not None
            else (
                coord[0]
                if isinstance(coord, (list, tuple)) and len(coord) >= 2
                else None
            )
        )
        raw_y = (
            payload.get("y")
            if payload.get("y") is not None
            else (
                coord[1]
                if isinstance(coord, (list, tuple)) and len(coord) >= 2
                else None
            )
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
        elif kind == "get_screen_size":
            w, h = self.screen_size()
            result["width"] = w
            result["height"] = h
            result["size"] = f"{w}x{h}"
        elif kind in (
            "click",
            "left_click",
            "right_click",
            "middle_click",
            "double_click",
            "triple_click",
        ):
            btn_name = str(payload.get("button") or kind.split("_")[0]).lower()
            btn = _BUTTON_MAP.get(btn_name, "1")
            repeat = (
                2 if kind == "double_click" else (3 if kind == "triple_click" else 1)
            )
            mod_tokens = (
                _normalize_key_tokens(payload.get("key")) if payload.get("key") else []
            )
            if x_val is not None and y_val is not None:
                self._xdotool("mousemove", "--", str(x_val), str(y_val))
                result["x"] = x_val
                result["y"] = y_val
            elif kind == "click":
                raise ValueError("click requires x and y")
            try:
                for tok in mod_tokens:
                    self._xdotool("keydown", "--", tok)
                self._xdotool("click", "--repeat", str(repeat), "--", btn)
            finally:
                for tok in reversed(mod_tokens):
                    try:
                        self._xdotool("keyup", "--", tok)
                    except Exception:  # noqa: BLE001
                        pass
        elif kind in ("move", "mouse_move"):
            if x_val is None or y_val is None:
                raise ValueError("move requires x and y")
            self._xdotool("mousemove", "--", str(x_val), str(y_val))
            result["x"] = x_val
            result["y"] = y_val
        elif kind in (
            "mouse_down",
            "left_mouse_down",
            "right_mouse_down",
            "middle_mouse_down",
        ):
            btn_name = str(
                payload.get("button")
                or (kind.split("_")[0] if kind.endswith("_mouse_down") else "left")
            ).lower()
            btn = _BUTTON_MAP.get(btn_name, "1")
            if x_val is not None and y_val is not None:
                self._xdotool("mousemove", "--", str(x_val), str(y_val))
                self._xdotool("mousedown", "--", btn)
                result["x"] = x_val
                result["y"] = y_val
            else:
                self._xdotool("mousedown", "--", btn)
        elif kind in ("mouse_up", "left_mouse_up", "right_mouse_up", "middle_mouse_up"):
            btn_name = str(
                payload.get("button")
                or (kind.split("_")[0] if kind.endswith("_mouse_up") else "left")
            ).lower()
            btn = _BUTTON_MAP.get(btn_name, "1")
            if x_val is not None and y_val is not None:
                self._xdotool("mousemove", "--", str(x_val), str(y_val))
                self._xdotool("mouseup", "--", btn)
                result["x"] = x_val
                result["y"] = y_val
            else:
                self._xdotool("mouseup", "--", btn)
        elif kind in ("drag", "left_click_drag"):
            if (
                "x1" in payload
                and "y1" in payload
                and "x2" in payload
                and "y2" in payload
            ):
                x1, y1 = _scale_x(payload["x1"]), _scale_y(payload["y1"])
                x2, y2 = _scale_x(payload["x2"]), _scale_y(payload["y2"])
            elif isinstance(payload.get("path"), list) and len(payload["path"]) >= 2:
                p0, p1 = payload["path"][0], payload["path"][-1]
                x1, y1 = _scale_x(p0["x"]), _scale_y(p0["y"])
                x2, y2 = _scale_x(p1["x"]), _scale_y(p1["y"])
            elif (
                payload.get("start_coordinate")
                and x_val is not None
                and y_val is not None
            ):
                sc = payload["start_coordinate"]
                x1, y1 = _scale_x(sc[0]), _scale_y(sc[1])
                x2, y2 = x_val, y_val
            else:
                raise ValueError(
                    "drag requires x1/y1/x2/y2 (or path or start_coordinate+coordinate)"
                )
            x_val, y_val = x2, y2
            # Multi-step interpolated drag so HTML5 and GTK drag-and-drop listeners fire reliably.
            self._xdotool("mousemove", "--", str(x1), str(y1))
            self._xdotool("mousedown", "--", "1")
            try:
                for step_i in range(1, _DRAG_STEPS + 1):
                    frac = step_i / _DRAG_STEPS
                    ix = int(round(x1 + (x2 - x1) * frac))
                    iy = int(round(y1 + (y2 - y1) * frac))
                    self._xdotool("mousemove", "--", str(ix), str(iy))
                    time.sleep(0.015)
            finally:
                try:
                    self._xdotool("mouseup", "--", "1")
                except Exception:  # noqa: BLE001
                    pass
            result["x"] = x_val
            result["y"] = y_val
        elif kind == "type":
            text = str(payload.get("text") or "")
            if not text:
                pass
            elif len(text) <= _TYPE_CHUNK_SIZE:
                self._xdotool("type", "--clearmodifiers", "--delay", "8", "--", text)
            else:
                # Chunk long text so xdotool never hits the per-call timeout on >800-char inputs.
                for offset in range(0, len(text), _TYPE_CHUNK_SIZE):
                    chunk = text[offset : offset + _TYPE_CHUNK_SIZE]
                    self._xdotool(
                        "type",
                        "--clearmodifiers",
                        "--delay",
                        "5",
                        "--",
                        chunk,
                        timeout=15.0,
                    )
        elif kind in ("key", "keypress"):
            raw_keys = payload.get("key")
            if raw_keys is None:
                raw_keys = payload.get("keys")
            if raw_keys is None:
                raw_keys = payload.get("text")
            tokens = _normalize_key_tokens(raw_keys)
            if not tokens:
                raise ValueError("key requires a key name")
            # Invoke each validated keysym token separately with `--` terminator so xdotool command chaining is impossible.
            for tok in tokens:
                self._xdotool("key", "--clearmodifiers", "--", tok)
        elif kind == "scroll":
            if x_val is not None and y_val is not None:
                self._xdotool("mousemove", "--", str(x_val), str(y_val))
                result["x"] = x_val
                result["y"] = y_val
            scroll_dir = str(payload.get("scroll_direction") or "").strip().lower()
            if scroll_dir in ("up", "down", "left", "right"):
                dir_btn = {"up": "4", "down": "5", "left": "6", "right": "7"}[
                    scroll_dir
                ]
                clicks = max(
                    1,
                    min(
                        abs(
                            int(payload.get("scroll_amount", payload.get("clicks", 3)))
                        ),
                        30,
                    ),
                )
                self._xdotool("click", "--repeat", str(clicks), "--", dir_btn)
            else:
                dx_raw = payload.get(
                    "dx", payload.get("delta_x", payload.get("scroll_x"))
                )
                dy_raw = payload.get(
                    "dy",
                    payload.get(
                        "delta_y", payload.get("scroll_y", payload.get("clicks"))
                    ),
                )
                if dx_raw is not None and int(dx_raw) != 0:
                    dx_val = int(dx_raw)
                    btn_x = "7" if dx_val > 0 else "6"
                    clicks_x = max(1, min(abs(dx_val), 30))
                    self._xdotool("click", "--repeat", str(clicks_x), "--", btn_x)
                if dy_raw is not None:
                    dy_val = int(dy_raw)
                    if dy_val != 0 or dx_raw is None:
                        btn_y = "5" if dy_val >= 0 else "4"
                        clicks_y = max(1, min(abs(dy_val), 30))
                        self._xdotool("click", "--repeat", str(clicks_y), "--", btn_y)
                elif dx_raw is None:
                    self._xdotool("click", "--repeat", "3", "--", "5")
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
                    self._xdotool("keydown", "--", tok)
                if dur_s > 0:
                    time.sleep(dur_s)
            finally:
                for tok in reversed(tokens):
                    try:
                        self._xdotool("keyup", "--", tok)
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
        elif kind == "terminate":
            raw_status = payload.get("status")
            if not isinstance(raw_status, str):
                raise ValueError(
                    "terminate requires status in {'success', 'failure'}"
                )
            status = raw_status.strip().lower()
            if status not in _VALID_TERMINATE_STATUSES:
                raise ValueError(
                    f"invalid terminate status {raw_status!r}; expected 'success' or 'failure'"
                )
            with self._lock:
                self._terminated = True
                self._terminate_status = status
            # SECURITY: terminate only signals episode stop. It NEVER sets an episode
            # reward — only the verifier-side success check decides the reward.
            result["terminated"] = True
            result["status"] = status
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
                compact_args["keys"] = [
                    tok if len(str(tok)) > 1 else "<char>" for tok in tokens
                ]
            else:
                compact_args[k] = v

        with self._lock:
            if actor == AGENT and len(self._actions) < 2000:
                self._actions.append(
                    {
                        "at": time.time(),
                        "actor": actor,
                        "action": kind,
                        "arguments": compact_args,
                    }
                )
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
        if recorder is not None and kind not in (
            "screenshot",
            "cursor_position",
            "get_screen_size",
            "terminate",
        ):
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
                [wmctrl, "-l", "-p"],
                env=self._harness_x11_env(),
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            out = []
            for line in done.stdout.splitlines():
                parts = line.split(None, 4)
                if len(parts) >= 4 and parts[2].isdigit():
                    out.append(
                        {
                            "id": parts[0],
                            "desktop": parts[1],
                            "pid": parts[2],
                            "host": parts[3],
                            "title": parts[4] if len(parts) >= 5 else "",
                        }
                    )
                else:
                    fallback = line.split(None, 3)
                    if len(fallback) >= 4:
                        out.append(
                            {
                                "id": fallback[0],
                                "desktop": fallback[1],
                                "host": fallback[2],
                                "title": fallback[3],
                            }
                        )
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
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        if self.workspace_dir.is_dir():
            for path in sorted(self.workspace_dir.rglob("*")):
                if path.is_file() and path.name != ".Xauthority":
                    rel = path.relative_to(self.workspace_dir).as_posix()
                    seen.add(rel)
                    out.append(
                        {
                            "path": rel,
                            "size": path.stat().st_size,
                        }
                    )
        # Include trial-created or modified regular files under /tmp (e.g. headless bash/file tools
        # writing /tmp/calc.py) while excluding pre-existing baseline and harness temp files.
        current_tmp = self._snapshot_tmp_paths()
        for abs_path, meta in sorted(current_tmp.items()):
            if self._tmp_baseline.get(abs_path) != meta and abs_path not in seen:
                seen.add(abs_path)
                out.append({"path": abs_path, "size": meta[1]})
        return out

    def actions(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._actions)

    def accessibility_tree(self, max_nodes: int = 120) -> list[dict[str, Any]]:
        """Read the live Linux AT-SPI2 accessibility tree (roles, names, states, screen bounding boxes)."""
        return _read_atspi_tree(
            self.display,
            self._xauthority,
            dbus_address=self._dbus_address,
            max_nodes=max_nodes,
            run_kwargs=self._run_as_agent_kwargs(self._x11_env(daemon=True)),
        )

    def snapshot(self) -> dict[str, Any]:
        snap: dict[str, Any] = {
            "display": self.display,
            "viewport": {"width": self.width, "height": self.height},
            "active_window": self.active_window(),
            "windows": self.windows(),
            "a11y_tree": self.accessibility_tree(),
            "workspace_files": self.workspace_files(),
            "actions": self.actions(),
            "terminated": self.terminated,
            "terminate_status": self.terminate_status,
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
        """Restore a mid-episode desktop surface snapshot while preserving the active ``.Xauthority`` file."""
        from .world import files as world_files

        with self._action_lock:
            ws_snap = state.get("workspace_files")
            if isinstance(ws_snap, Mapping) and "." in ws_snap:
                self.workspace_dir.mkdir(parents=True, exist_ok=True)
                saved = {k: v for k, v in ws_snap.items() if k != ".Xauthority"}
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
                        (self.workspace_dir / rel_path).mkdir(
                            parents=True, exist_ok=True
                        )
                    else:
                        world_files.write(
                            self.workspace_dir, rel_path, entry.data, mode=entry.mode
                        )

            browser_state = state.get("browser")
            if self.browser is not None and isinstance(browser_state, Mapping):
                self.browser.restore_surface_state(browser_state)
            with self._lock:
                self._actions.clear()
                self._terminated = False
                self._terminate_status = None

    def _clean_desktop_runtime_state(self) -> None:
        """Close agent-opened X11 windows, clear clipboard selections, and release held modifier keys."""
        if self._display_num is None:
            return
        env = self._x11_env()
        # 1. Release all potentially stuck modifier keys so state never leaks into the next episode.
        if shutil.which("xdotool"):
            for mod in sorted(_MODIFIER_KEYSYMS):
                try:
                    self._xdotool("keyup", "--", mod, timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
        # 2. Clear X11 clipboard and primary selections without blocking on xclip's background fork.
        # xclip -i forks to own the selection and inherits stdout/stderr pipes, so capture_output=True
        # would hang until the full timeout on every reset.
        xclip = shutil.which("xclip")
        if xclip:
            clip_kwargs = self._run_as_agent_kwargs(env)
            clip_kwargs.pop("capture_output", None)
            clip_kwargs["stdout"] = subprocess.DEVNULL
            clip_kwargs["stderr"] = subprocess.DEVNULL
            for sel in ("clipboard", "primary"):
                try:
                    subprocess.run(
                        [xclip, "-selection", sel, "-i"],
                        input="",
                        timeout=2.0,
                        **clip_kwargs,
                    )
                except Exception:  # noqa: BLE001
                    pass
        # 3. Close agent-opened X11 windows (preserving the managed Chromium window if start_browser=True).
        wmctrl = shutil.which("wmctrl")
        if wmctrl:
            browser_pid: int | None = None
            browser_pgid: int | None = None
            if self.browser is not None:
                bproc = getattr(self.browser, "_proc", None)
                if bproc is not None and getattr(bproc, "pid", None):
                    browser_pid = int(bproc.pid)
                    try:
                        browser_pgid = os.getpgid(browser_pid)
                    except OSError:
                        browser_pgid = None
            for win in self.windows():
                wid = win.get("id", "")
                title = (win.get("title") or "").lower()
                if not wid:
                    continue
                if self.browser is not None:
                    win_pid_raw = str(win.get("pid") or "").strip()
                    win_pid = int(win_pid_raw) if win_pid_raw.isdigit() else 0
                    if browser_pid is not None and win_pid > 0:
                        if win_pid == browser_pid:
                            continue
                        if browser_pgid is not None:
                            try:
                                if os.getpgid(win_pid) == browser_pgid:
                                    continue
                            except OSError:
                                pass
                        # Known non-matching PID: do NOT exempt via title heuristic so agent-spawned
                        # browser windows are still closed across scenarios.
                    elif (
                        "chromium" in title
                        or "chrome" in title
                        or "about:blank" in title
                    ):
                        continue
                try:
                    subprocess.run(
                        [wmctrl, "-i", "-c", wid],
                        timeout=2.0,
                        **self._run_as_agent_kwargs(env),
                    )
                except Exception:  # noqa: BLE001
                    pass

    def reset(self) -> None:
        """Clean ALL workspace files (including dotfiles), close agent windows, clear clipboard,
        release held modifier keys, restart desktop-only terminal, reset browser context, and clear action logs."""
        with self._action_lock:
            try:
                if self._app_proc is not None:
                    _kill_proc_group(self._app_proc)
                    self._app_proc = None
                if self._terminal_proc is not None:
                    _kill_proc_group(self._terminal_proc)
                    self._terminal_proc = None
                self._clean_desktop_runtime_state()
                if self.workspace_dir.is_dir():
                    for child in self.workspace_dir.iterdir():
                        if child.name == ".Xauthority":
                            continue
                        if child.is_dir():
                            shutil.rmtree(child, ignore_errors=True)
                        else:
                            child.unlink(missing_ok=True)
                # Clean trial-created regular files under self._tmp_root via O_NOFOLLOW + dir_fd.
                if self._can_inspect_shared_tmp():
                    for abs_path in list(self._snapshot_tmp_paths().keys()):
                        if abs_path not in self._tmp_baseline:
                            self._safe_unlink_tmp_file(abs_path)
                    self._tmp_baseline = self._snapshot_tmp_paths()
                if self.browser is not None:
                    self.browser.reset()
                elif not self.start_browser:
                    if self.app == "inkscape":
                        self._launch_inkscape_app()
                    else:
                        self._launch_workspace_terminal()
            except Exception as exc:
                with self._lock:
                    self._actions.clear()
                    self._terminated = False
                    self._terminate_status = None
                    self._reset_failed = f"{type(exc).__name__}: {exc}"
                raise
            else:
                with self._lock:
                    self._actions.clear()
                    self._terminated = False
                    self._terminate_status = None
                    self._reset_failed = None

    def environment(self) -> dict[str, str]:
        display_num = (
            str(self._display_num)
            if self._display_num is not None
            else self.display.lstrip(":").split(".", 1)[0]
        )
        env = {
            "DISPLAY": self.display,
            "DISPLAY_NUM": display_num,
            "XDG_SESSION_TYPE": "x11",
            "WIDTH": str(self.width),
            "HEIGHT": str(self.height),
            "ALK_DESKTOP_DISPLAY": self.display,
            "ALK_DESKTOP_URL": self.daemon_url,
            "ALK_DESKTOP_TOKEN": self.token,
            "ALK_DESKTOP_WIDTH": str(self.width),
            "ALK_DESKTOP_HEIGHT": str(self.height),
            "ALK_DESKTOP_WORKSPACE": str(self.workspace_dir),
        }
        if self._xauthority:
            env["XAUTHORITY"] = self._xauthority
        if self._dbus_address:
            env["DBUS_SESSION_BUS_ADDRESS"] = self._dbus_address
            env["GTK_MODULES"] = "gail:atk-bridge"
            env["QT_ACCESSIBILITY"] = "1"
            env["ACCESSIBILITY_ENABLED"] = "1"
            env["NO_AT_BRIDGE"] = "0"
        if self._vnc_port is not None:
            env["ALK_VNC_PORT"] = str(self._vnc_port)
        if self.browser is not None:
            browser_env = self.browser.environment()
            env.update(browser_env)
            cdp_url = browser_env.get("ALK_BROWSER_CDP_URL")
            if cdp_url:
                env.setdefault("BROWSER_USE_CDP_URL", cdp_url)
                env.setdefault("CDP_URL", cdp_url)
        return env

    def close(self) -> None:
        with _ACTIVE_DESKTOP_TMP_LOCK:
            _ACTIVE_DESKTOP_TMP_SESSIONS.discard(id(self))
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
        for proc in (
            self._app_proc,
            self._terminal_proc,
            self._vnc_proc,
            self._wm_proc,
            self._atspi_proc,
            self._dbus_proc,
            self._xvfb_proc,
        ):
            _kill_proc_group(proc)
        self._app_proc = None
        self._terminal_proc = None
        self._vnc_proc = None
        if self._vnc_auth_file is not None:
            self._vnc_auth_file.unlink(missing_ok=True)
            self._vnc_auth_file = None
        self._wm_proc = None
        self._atspi_proc = None
        self._dbus_proc = None
        if self._dbus_address and self._dbus_address.startswith("unix:path="):
            sock_p = Path(self._dbus_address.removeprefix("unix:path="))
            sock_p.unlink(missing_ok=True)
            if sock_p.parent.name.startswith("alk-dbus-"):
                shutil.rmtree(sock_p.parent, ignore_errors=True)
        elif self._dbus_dir is not None and self._dbus_dir.name.startswith("alk-dbus-"):
            shutil.rmtree(self._dbus_dir, ignore_errors=True)
        self._dbus_address = None
        self._dbus_dir = None
        self._xvfb_proc = None
        if self._xauth_dir is not None:
            shutil.rmtree(self._xauth_dir, ignore_errors=True)
            self._xauth_dir = None
        self._xauthority = None
        if self._harness_xauth_dir is not None:
            shutil.rmtree(self._harness_xauth_dir, ignore_errors=True)
            self._harness_xauth_dir = None
        self._harness_xauthority = None
        if self._display_num is not None:
            _release_display(self._display_num)
            self._display_num = None
