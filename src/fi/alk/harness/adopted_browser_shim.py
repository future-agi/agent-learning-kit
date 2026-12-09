"""Adopted-browser Chromium/Chrome shim for CUA agents that self-launch a browser.

Some browser agents (e.g. ``ApplyPilot``, ``browser-use`` local mode, ``stagehand-agent`` LOCAL mode)
spawn their own Chromium/Chrome process instead of connecting to ``ALK_BROWSER_CDP_URL``.
When a browser surface is active, ALK places a lightweight executable shim directory ahead of
system binaries on ``PATH`` (and points ``CHROME_PATH`` / ``PUPPETEER_EXECUTABLE_PATH``, plus a
mirrored ``PLAYWRIGHT_BROWSERS_PATH`` when Playwright browsers are present on disk).

Every shim binary (``chromium``, ``chromium-browser``, ``google-chrome``, ``google-chrome-stable``,
``chrome``) locates the real Chromium binary via ``ALK_REAL_CHROMIUM_BIN`` (or ``PATH`` skipping the
shim directory, with an explicit recursion guard), strips any conflicting proxy/debugging flags,
injects ALK's refusing ``--proxy-server=<ALK_BROWSER_PROXY_URL>`` and
``--remote-debugging-port=<ALK_ADOPTED_CDP_PORT>`` (bound to ``127.0.0.1``), records the launched
PID and debugging port into a small JSON status file, and ``exec``s the real browser.

``AdoptedBrowserObserver`` watches that status file so ``KitBrowser``, ``VisualRecorder``, and CUA
guards can mark the browser used and attach as a passive CDP observer instead of seeing a single
``about:blank`` frame.
"""

from __future__ import annotations

import base64
import functools
import json
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .site_tls import SITE_TLS_SPKI_PIN_ENV

if TYPE_CHECKING:
    from .visual_evidence import VisualRecorder

logger = logging.getLogger(__name__)

SHIM_BINARY_NAMES: tuple[str, ...] = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "chrome",
)

REAL_CHROMIUM_ENV = "ALK_REAL_CHROMIUM_BIN"
BROWSER_PROXY_ENV = "ALK_BROWSER_PROXY_URL"
ADOPTED_CDP_PORT_ENV = "ALK_ADOPTED_CDP_PORT"
ADOPTED_STATUS_FILE_ENV = "ALK_ADOPTED_BROWSER_STATUS_FILE"
ADOPTED_SHIM_DIR_ENV = "ALK_ADOPTED_SHIM_DIR"
ADOPTED_PYTHONPATH_ENV = "ALK_ADOPTED_PYTHONPATH"
ADOPTED_NODE_HOOK_ENV = "ALK_ADOPTED_NODE_HOOK"
ADOPTED_NODE_ESM_HOOK_ENV = "ALK_ADOPTED_NODE_ESM_HOOK"
ADOPTED_SHIM_ACTIVE_ENV = "ALK_ADOPTED_SHIM_ACTIVE"
ADOPTED_SHIM_ENABLED_ENV = "ALK_ENABLE_ADOPTED_BROWSER_SHIM"
ADOPTED_FALLBACK_MARKER = "ALK_ADOPTED_BROWSER_FALLBACK"

_NODE_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)")
_NODE_ESM_IMPORT_MIN_VERSION = (20, 6)

_STRIP_VALUE_FLAGS = frozenset(
    {
        "--proxy-server",
        "--proxy-bypass-list",
        "--proxy-pac-url",
    }
)
_STRIP_BARE_FLAGS = frozenset(
    {
        "--no-proxy-server",
        "--proxy-auto-detect",
    }
)
_CDP_VALUE_FLAGS = frozenset(
    {
        "--remote-debugging-port",
        "--remote-debugging-address",
    }
)


def shim_enabled_by_env(env: Mapping[str, str] | None = None) -> bool:
    """Whether the adopted-browser shim is enabled (on by default unless explicitly set to 0/false)."""
    raw = (
        str((env if env is not None else os.environ).get(ADOPTED_SHIM_ENABLED_ENV, "1"))
        .strip()
        .lower()
    )
    return raw not in {"0", "false", "no", "off"}


def parse_node_version(raw: str) -> tuple[int, int] | None:
    """Parse a Node.js version string such as ``'v20.6.1'`` into ``(major, minor)``."""
    match = _NODE_VERSION_RE.search(str(raw or ""))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _find_node_executable() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    for candidate in ("/usr/local/bin/node", "/usr/bin/node", "/opt/homebrew/bin/node"):
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


@functools.lru_cache(maxsize=4)
def _probe_node_version(node_bin: str) -> tuple[int, int] | None:
    try:
        proc = subprocess.run(
            [node_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_node_version(proc.stdout.strip() or proc.stderr.strip())


def detect_node_version(node_bin: str | None = None) -> tuple[int, int] | None:
    """Detect the installed Node.js ``(major, minor)`` version, or ``None`` if unavailable."""
    exe = node_bin or _find_node_executable()
    if not exe:
        return None
    return _probe_node_version(exe)


def node_supports_esm_import(version: tuple[int, int] | None = None) -> bool:
    """True when Node supports ``--import`` + ``module.register`` (Node >= 20.6)."""
    resolved = version if version is not None else detect_node_version()
    return resolved is not None and resolved >= _NODE_ESM_IMPORT_MIN_VERSION


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _path_is_inside(candidate: Path, directory: Path) -> bool:
    try:
        resolved_candidate = candidate.resolve()
        resolved_dir = directory.resolve()
        return (
            resolved_candidate == resolved_dir
            or resolved_dir in resolved_candidate.parents
        )
    except OSError:
        return False


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a) == str(b)


def resolve_real_chromium(
    explicit_binary: str | None = None,
    *,
    shim_dir: Path | None = None,
    path_env: str | None = None,
) -> str | None:
    """Resolve the real Chromium executable while strictly skipping ``shim_dir`` to prevent recursion."""
    candidates: list[str] = []
    if explicit_binary and explicit_binary.strip():
        candidates.append(explicit_binary.strip())
    env_bin = os.environ.get(REAL_CHROMIUM_ENV, "").strip()
    if env_bin and env_bin not in candidates:
        candidates.append(env_bin)

    for candidate in candidates:
        cand_path = Path(candidate)
        if shim_dir is not None and _path_is_inside(cand_path, shim_dir):
            continue
        if cand_path.is_file() and os.access(cand_path, os.X_OK):
            return str(cand_path)
        found = shutil.which(candidate)
        if found:
            found_path = Path(found)
            if shim_dir is None or not _path_is_inside(found_path, shim_dir):
                return str(found_path)

    raw_path = path_env if path_env is not None else os.environ.get("PATH", "")
    filtered_entries: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        if shim_dir is not None and _same_dir(Path(entry), shim_dir):
            continue
        filtered_entries.append(entry)
    filtered_path = os.pathsep.join(filtered_entries)
    if not filtered_path:
        return None
    for name in ("alk-chromium", *SHIM_BINARY_NAMES):
        found = shutil.which(name, path=filtered_path)
        if found:
            found_path = Path(found)
            if shim_dir is None or not _path_is_inside(found_path, shim_dir):
                return str(found_path)
    return None


def rewrite_chromium_args(
    args: Sequence[str],
    *,
    proxy_url: str | None = None,
    cdp_port: int | None = None,
    headless_sandbox: bool = True,
    spki_pin: str | None = None,
) -> list[str]:
    """Rewrite Chromium CLI arguments to enforce ALK's proxy and adopted CDP observer port.

    - Strips conflicting ``--proxy-server``, ``--proxy-bypass-list``, ``--proxy-pac-url``,
      ``--no-proxy-server``, and ``--proxy-auto-detect`` flags.
    - When ``cdp_port`` is provided, strips conflicting ``--remote-debugging-port`` and
      ``--remote-debugging-address`` flags and injects loopback CDP port flags.
    - When ``spki_pin`` is provided, injects ``--ignore-certificate-errors-spki-list=<pin>``
      (never blanket ``--ignore-certificate-errors``).
    - Injects ``--no-sandbox`` and ``--disable-dev-shm-usage`` when ``headless_sandbox`` is True
      and not already present.
    - Preserves positional arguments (including anything after ``--``).
    """
    prefix_flags: list[str] = []
    suffix_args: list[str] = []
    after_double_dash = False
    strip_flags = set(_STRIP_VALUE_FLAGS)
    if cdp_port is not None:
        strip_flags |= _CDP_VALUE_FLAGS
    normalized_pin = (spki_pin or "").strip()
    existing_spki_pins: list[str] = []

    idx = 0
    total = len(args)
    while idx < total:
        arg = str(args[idx])
        if after_double_dash:
            suffix_args.append(arg)
            idx += 1
            continue
        if arg == "--":
            after_double_dash = True
            suffix_args.append(arg)
            idx += 1
            continue
        if proxy_url and arg in _STRIP_BARE_FLAGS:
            idx += 1
            continue
        flag_name, has_eq, flag_val = arg.partition("=")
        if proxy_url and flag_name in _STRIP_VALUE_FLAGS:
            idx += 1 if has_eq else 2
            continue
        if cdp_port is not None and flag_name in _CDP_VALUE_FLAGS:
            idx += 1 if has_eq else 2
            continue
        if normalized_pin and flag_name == "--ignore-certificate-errors-spki-list":
            raw_list = flag_val if has_eq else (str(args[idx + 1]) if idx + 1 < total else "")
            for item in raw_list.split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in existing_spki_pins:
                    existing_spki_pins.append(cleaned)
            idx += 1 if has_eq else 2
            continue
        prefix_flags.append(arg)
        idx += 1

    injected: list[str] = []
    if proxy_url:
        injected.append(f"--proxy-server={proxy_url}")
        injected.append("--proxy-bypass-list=<-loopback>")
    if normalized_pin:
        if normalized_pin not in existing_spki_pins:
            existing_spki_pins.append(normalized_pin)
        injected.append(
            f"--ignore-certificate-errors-spki-list={','.join(existing_spki_pins)}"
        )
    if cdp_port is not None:
        injected.append(f"--remote-debugging-port={int(cdp_port)}")
        injected.append("--remote-debugging-address=127.0.0.1")
    if headless_sandbox:
        if "--no-sandbox" not in prefix_flags:
            injected.append("--no-sandbox")
        if "--disable-dev-shm-usage" not in prefix_flags:
            injected.append("--disable-dev-shm-usage")

    # Place injected flags before positional URLs (first non-flag arg) so Chromium treats them as switches.
    insert_at = len(prefix_flags)
    for pos, token in enumerate(prefix_flags):
        if not token.startswith("-"):
            insert_at = pos
            break
    return [
        *prefix_flags[:insert_at],
        *injected,
        *prefix_flags[insert_at:],
        *suffix_args,
    ]


def _render_shim_script(*, python_executable: str | None = None) -> str:
    """Render the self-contained Python executable shim script."""
    shebang = (
        f"#!{python_executable}" if python_executable else "#!/usr/bin/env python3"
    )
    return f"""{shebang}
import json
import os
import shutil
import sys
import time
from pathlib import Path

SHIM_NAMES = ("alk-chromium", "chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome")
STRIP_VALUE_PROXY = {{"--proxy-server", "--proxy-bypass-list", "--proxy-pac-url"}}
STRIP_BARE_PROXY = {{"--no-proxy-server", "--proxy-auto-detect"}}
STRIP_VALUE_CDP = {{"--remote-debugging-port", "--remote-debugging-address"}}


def _is_inside(candidate: Path, directory: Path) -> bool:
    try:
        rc = candidate.resolve()
        rd = directory.resolve()
        return rc == rd or rd in rc.parents
    except OSError:
        return False


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a) == str(b)


def _strip_shim_from_path(raw_path: str, shim_dirs: list[Path]) -> str:
    kept = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        p = Path(entry)
        if any(_same_dir(p, sd) for sd in shim_dirs):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def _resolve_real_bin(shim_dirs: list[Path], clean_path: str) -> str:
    explicit = os.environ.get("{REAL_CHROMIUM_ENV}", "").strip()
    if explicit:
        cand = Path(explicit)
        if any(_is_inside(cand, sd) for sd in shim_dirs):
            sys.stderr.write("adopted_browser_shim: ALK_REAL_CHROMIUM_BIN points inside shim directory\\n")
            sys.exit(126)
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
        found = shutil.which(explicit, path=clean_path)
        if found and not any(_is_inside(Path(found), sd) for sd in shim_dirs):
            return found
    for name in SHIM_NAMES:
        found = shutil.which(name, path=clean_path)
        if found and not any(_is_inside(Path(found), sd) for sd in shim_dirs):
            return found
    sys.stderr.write("adopted_browser_shim: could not locate real Chromium binary\\n")
    sys.exit(127)


def _caller_cdp_mode(args: list[str]) -> tuple[int | None, bool]:
    caller_port = None
    has_pipe = False
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        if arg == "--":
            break
        if arg == "--remote-debugging-pipe":
            has_pipe = True
            i += 1
            continue
        flag, has_eq, val = arg.partition("=")
        if flag == "--remote-debugging-port":
            raw_val = val if has_eq else (args[i + 1] if i + 1 < n else "")
            try:
                p = int(raw_val)
                if 0 <= p <= 65535:
                    caller_port = p
            except ValueError:
                pass
            i += 1 if has_eq else 2
            continue
        i += 1
    return caller_port, has_pipe


def _rewrite_args(args: list[str], proxy_url: str, cdp_port: int | None, *, preserve_cdp: bool = False, spki_pin: str = "") -> list[str]:
    prefix = []
    suffix = []
    after_dd = False
    existing_pins = []
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        if after_dd:
            suffix.append(arg)
            i += 1
            continue
        if arg == "--":
            after_dd = True
            suffix.append(arg)
            i += 1
            continue
        if proxy_url and arg in STRIP_BARE_PROXY:
            i += 1
            continue
        flag, has_eq, flag_val = arg.partition("=")
        if proxy_url and flag in STRIP_VALUE_PROXY:
            i += 1 if has_eq else 2
            continue
        if cdp_port is not None and not preserve_cdp and flag in STRIP_VALUE_CDP:
            i += 1 if has_eq else 2
            continue
        if spki_pin and flag == "--ignore-certificate-errors-spki-list":
            raw_list = flag_val if has_eq else (args[i + 1] if i + 1 < n else "")
            for item in raw_list.split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in existing_pins:
                    existing_pins.append(cleaned)
            i += 1 if has_eq else 2
            continue
        prefix.append(arg)
        i += 1
    injected = []
    if proxy_url:
        injected.append(f"--proxy-server={{proxy_url}}")
        injected.append("--proxy-bypass-list=<-loopback>")
    if spki_pin:
        if spki_pin not in existing_pins:
            existing_pins.append(spki_pin)
        injected.append(f"--ignore-certificate-errors-spki-list={{','.join(existing_pins)}}")
    if cdp_port is not None and not preserve_cdp:
        injected.append(f"--remote-debugging-port={{cdp_port}}")
        injected.append("--remote-debugging-address=127.0.0.1")
    if "--no-sandbox" not in prefix:
        injected.append("--no-sandbox")
    if "--disable-dev-shm-usage" not in prefix:
        injected.append("--disable-dev-shm-usage")
    insert_at = len(prefix)
    for pos, tok in enumerate(prefix):
        if not tok.startswith("-"):
            insert_at = pos
            break
    return [*prefix[:insert_at], *injected, *prefix[insert_at:], *suffix]


def _write_status(status_path: str, payload: dict) -> None:
    if not status_path:
        return
    try:
        target = Path(status_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{{target.name}}.{{os.getpid()}}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        pass


def main() -> None:
    if os.environ.get("{ADOPTED_SHIM_ACTIVE_ENV}") == "1":
        sys.stderr.write("adopted_browser_shim: recursion detected; refusing to re-enter shim\\n")
        sys.exit(126)

    self_dir = Path(__file__).resolve().parent
    shim_dirs = [self_dir]
    env_shim_dir = os.environ.get("{ADOPTED_SHIM_DIR_ENV}", "").strip()
    if env_shim_dir:
        shim_dirs.append(Path(env_shim_dir))

    clean_path = _strip_shim_from_path(os.environ.get("PATH", ""), shim_dirs)
    real_bin = _resolve_real_bin(shim_dirs, clean_path)

    proxy_url = os.environ.get("{BROWSER_PROXY_ENV}", "").strip()
    raw_port = os.environ.get("{ADOPTED_CDP_PORT_ENV}", "").strip()
    cdp_port = None
    if raw_port:
        try:
            parsed = int(raw_port)
            if 1 <= parsed <= 65535:
                cdp_port = parsed
        except ValueError:
            cdp_port = None

    raw_argv = list(sys.argv[1:])
    caller_port, has_pipe = _caller_cdp_mode(raw_argv)
    preserve_cdp = caller_port is not None or has_pipe
    effective_cdp_port = caller_port if caller_port is not None else (None if has_pipe else cdp_port)
    spki_pin = os.environ.get("{SITE_TLS_SPKI_PIN_ENV}", "").strip()
    rewritten = _rewrite_args(
        raw_argv,
        proxy_url,
        effective_cdp_port,
        preserve_cdp=preserve_cdp,
        spki_pin=spki_pin,
    )
    status_file = os.environ.get("{ADOPTED_STATUS_FILE_ENV}", "").strip()
    _write_status(
        status_file,
        {{
            "pid": os.getpid(),
            "binary": real_bin,
            "cdp_port": effective_cdp_port,
            "cdp_url": f"http://127.0.0.1:{{effective_cdp_port}}" if effective_cdp_port else "",
            "proxy_url": proxy_url,
            "launched_at": time.time(),
            "argv": rewritten,
        }},
    )

    child_env = dict(os.environ)
    child_env["{ADOPTED_SHIM_ACTIVE_ENV}"] = "1"
    child_env["PATH"] = clean_path
    # Chromium creates ProcessSingleton Unix domain sockets under $TMPDIR/org.chromium.Chromium.XXXXXX/SingletonSocket,
    # which aborts with FATAL "Socket path too long" (>107-byte sun_path limit) when ALK's sandbox TMPDIR is deep.
    if len(child_env.get("TMPDIR", "")) > 50 and os.path.isdir("/tmp"):
        child_env["TMPDIR"] = "/tmp"
        child_env["TMP"] = "/tmp"
        child_env["TEMP"] = "/tmp"
    os.execve(real_bin, [real_bin, *rewritten], child_env)


if __name__ == "__main__":
    main()
"""


def _render_sitecustomize_script() -> str:
    """Render a tiny Python sitecustomize hook that defaults browser-use's BrowserProfile
    to ALK's managed CDP endpoint (or adopted Chromium shim) when unset by the agent repo."""
    return '''import importlib.abc
import importlib.util
import os
import sys


def _patch_browser_use_profile(mod) -> None:
    profile_cls = getattr(mod, "BrowserProfile", None)
    if profile_cls is None or getattr(profile_cls, "_alk_cdp_patched", False):
        return
    orig_init = profile_cls.__init__

    def _alk_init(self, *args, **kwargs):
        cdp_url = (
            os.environ.get("ALK_BROWSER_CDP_URL")
            or os.environ.get("BROWSER_USE_CDP_URL")
            or ""
        ).strip()
        chrome_path = os.environ.get("CHROME_PATH", "").strip()
        downloads_dir = os.environ.get("ALK_BROWSER_DOWNLOADS", "").strip()
        if cdp_url and not kwargs.get("cdp_url"):
            kwargs["cdp_url"] = cdp_url
            kwargs.setdefault("keep_alive", True)
        elif chrome_path and not kwargs.get("executable_path"):
            kwargs["executable_path"] = chrome_path
        if downloads_dir and not kwargs.get("downloads_path"):
            kwargs["downloads_path"] = downloads_dir
        orig_init(self, *args, **kwargs)
        if cdp_url and not getattr(self, "cdp_url", None):
            try:
                object.__setattr__(self, "cdp_url", cdp_url)
                object.__setattr__(self, "keep_alive", True)
            except Exception:
                pass

    profile_cls.__init__ = _alk_init
    profile_cls._alk_cdp_patched = True


def _patch_python_playwright(mod, *, is_async: bool) -> None:
    bt_cls = getattr(mod, "BrowserType", None)
    if bt_cls is None or getattr(bt_cls, "_alk_cdp_patched", False):
        return
    orig_launch = getattr(bt_cls, "launch", None)
    orig_launch_persistent = getattr(bt_cls, "launch_persistent_context", None)

    def _cdp_url() -> str:
        return (
            os.environ.get("ALK_BROWSER_CDP_URL")
            or os.environ.get("BROWSER_USE_CDP_URL")
            or ""
        ).strip()

    def _emit_fallback(reason: str) -> None:
        try:
            clean = " ".join(str(reason or "unknown").split())[:300]
            sys.stderr.write(f"ALK_ADOPTED_BROWSER_FALLBACK {clean}\\n")
        except Exception:
            pass

    if is_async:
        if callable(orig_launch):
            async def _alk_async_launch(self, *args, **kwargs):
                url = _cdp_url()
                if url and getattr(self, "name", "") == "chromium":
                    try:
                        browser = await self.connect_over_cdp(url)
                        async def _noop_close(*_a, **_kw):
                            return None
                        try:
                            browser.close = _noop_close
                        except Exception:
                            pass
                        return browser
                    except Exception as exc:
                        _emit_fallback(f"python_async_launch_cdp_connect_failed: {exc}")
                return await orig_launch(self, *args, **kwargs)
            bt_cls.launch = _alk_async_launch
        if callable(orig_launch_persistent):
            async def _alk_async_launch_persistent(self, *args, **kwargs):
                url = _cdp_url()
                if url and getattr(self, "name", "") == "chromium":
                    try:
                        browser = await self.connect_over_cdp(url)
                        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                        async def _noop_close(*_a, **_kw):
                            return None
                        try:
                            ctx.close = _noop_close
                        except Exception:
                            pass
                        return ctx
                    except Exception as exc:
                        _emit_fallback(f"python_async_launch_persistent_cdp_connect_failed: {exc}")
                return await orig_launch_persistent(self, *args, **kwargs)
            bt_cls.launch_persistent_context = _alk_async_launch_persistent
    else:
        if callable(orig_launch):
            def _alk_sync_launch(self, *args, **kwargs):
                url = _cdp_url()
                if url and getattr(self, "name", "") == "chromium":
                    try:
                        browser = self.connect_over_cdp(url)
                        try:
                            browser.close = lambda *_a, **_kw: None
                        except Exception:
                            pass
                        return browser
                    except Exception as exc:
                        _emit_fallback(f"python_sync_launch_cdp_connect_failed: {exc}")
                return orig_launch(self, *args, **kwargs)
            bt_cls.launch = _alk_sync_launch
        if callable(orig_launch_persistent):
            def _alk_sync_launch_persistent(self, *args, **kwargs):
                url = _cdp_url()
                if url and getattr(self, "name", "") == "chromium":
                    try:
                        browser = self.connect_over_cdp(url)
                        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                        try:
                            ctx.close = lambda *_a, **_kw: None
                        except Exception:
                            pass
                        return ctx
                    except Exception as exc:
                        _emit_fallback(f"python_sync_launch_persistent_cdp_connect_failed: {exc}")
                return orig_launch_persistent(self, *args, **kwargs)
            bt_cls.launch_persistent_context = _alk_sync_launch_persistent
    bt_cls._alk_cdp_patched = True


class _AlkBrowserUseFinder(importlib.abc.MetaPathFinder):
    _TARGETS = frozenset({
        "browser_use.browser.profile",
        "playwright.sync_api._generated",
        "playwright.async_api._generated",
    })

    def find_spec(self, fullname, path, target=None):
        if fullname not in self._TARGETS:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None and spec.loader is not None:
                orig_loader = spec.loader
                mod_name = fullname

                class _WrappedLoader(importlib.abc.Loader):
                    def create_module(self, s):
                        return orig_loader.create_module(s) if hasattr(orig_loader, "create_module") else None

                    def exec_module(self, module):
                        orig_loader.exec_module(module)
                        if mod_name == "browser_use.browser.profile":
                            _patch_browser_use_profile(module)
                        elif mod_name == "playwright.sync_api._generated":
                            _patch_python_playwright(module, is_async=False)
                        elif mod_name == "playwright.async_api._generated":
                            _patch_python_playwright(module, is_async=True)

                spec.loader = _WrappedLoader()
                return spec
        return None


if (
    os.environ.get("ALK_BROWSER_CDP_URL")
    or os.environ.get("CHROME_PATH")
    or os.environ.get("ALK_BROWSER_DOWNLOADS")
):
    if not any(isinstance(f, _AlkBrowserUseFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _AlkBrowserUseFinder())
'''


def _render_node_playwright_hook() -> str:
    """Render a self-contained CommonJS ``NODE_OPTIONS=--require`` hook that redirects
    Playwright ``chromium.launch`` / ``chromium.launchPersistentContext`` calls to ALK's
    managed CDP endpoint (``ALK_BROWSER_CDP_URL``). Also exports ``patchExports`` and
    ``patchChromium`` so the companion ESM ``--import`` loader shares the exact same logic."""
    return r"""'use strict';

const PATCHED_FLAG = Symbol.for('alk.playwright.cdp.patched');
const CLOSE_WRAPPED_FLAG = Symbol.for('alk.playwright.close.wrapped');
const TARGET_PKGS = ['playwright', 'playwright-core', '@playwright/test'];

function emitFallback(reason) {
  try {
    const clean = String(reason || 'unknown')
      .replace(/[\r\n]+/g, ' ')
      .trim()
      .slice(0, 300);
    process.stderr.write(`ALK_ADOPTED_BROWSER_FALLBACK ${clean}\n`);
  } catch (_) {}
}

function isPlaywrightRequest(request) {
  if (typeof request !== 'string' || !request) {
    return false;
  }
  const normalized = request.replace(/\\/g, '/');
  for (let i = 0; i < TARGET_PKGS.length; i++) {
    const pkg = TARGET_PKGS[i];
    if (
      normalized === pkg ||
      normalized.startsWith(pkg + '/') ||
      normalized.includes('/node_modules/' + pkg + '/') ||
      normalized.endsWith('/node_modules/' + pkg)
    ) {
      return true;
    }
  }
  return false;
}

function wrapCloseNoop(target) {
  if (!target || typeof target !== 'object' || target[CLOSE_WRAPPED_FLAG]) {
    return;
  }
  try {
    Object.defineProperty(target, CLOSE_WRAPPED_FLAG, {
      value: true,
      enumerable: false,
      configurable: true,
    });
  } catch (_) {
    // Ignore non-extensible objects.
  }
  const noopClose = async function alkManagedCloseNoop() {};
  try {
    target.close = noopClose;
  } catch (_) {
    try {
      Object.defineProperty(target, 'close', {
        value: noopClose,
        writable: true,
        configurable: true,
      });
    } catch (_ignored) {}
  }
}

function defineMethod(obj, name, fn) {
  try {
    obj[name] = fn;
  } catch (_) {
    try {
      Object.defineProperty(obj, name, {
        value: fn,
        writable: true,
        configurable: true,
      });
    } catch (_ignored) {}
  }
}

function patchChromium(chromium) {
  if (!chromium || typeof chromium !== 'object' || chromium[PATCHED_FLAG]) {
    return;
  }
  const origConnectOverCDP = chromium.connectOverCDP;
  if (typeof origConnectOverCDP !== 'function') {
    return;
  }
  try {
    Object.defineProperty(chromium, PATCHED_FLAG, {
      value: true,
      enumerable: false,
      configurable: true,
    });
  } catch (_) {
    return;
  }

  if (typeof chromium.launch === 'function') {
    const origLaunch = chromium.launch;
    defineMethod(chromium, 'launch', async function alkAdoptedLaunch(...args) {
      const cdpUrl = String(process.env.ALK_BROWSER_CDP_URL || '').trim();
      if (cdpUrl) {
        try {
          const browser = await origConnectOverCDP.call(this, cdpUrl);
          if (browser) {
            // connectOverCDP browser.close() disconnects the Playwright client & shuts down
            // the local driver process without closing ALK's managed Chromium (CdpProxy also
            // blocks Browser.close). Keeping close intact prevents CLI agents from hanging on exit.
            return browser;
          }
          emitFallback('launch_cdp_empty_browser');
        } catch (err) {
          const msg = err && err.message ? err.message : String(err);
          emitFallback('launch_cdp_connect_failed: ' + msg);
        }
      }
      return origLaunch.apply(this, args);
    });
  }

  if (typeof chromium.launchPersistentContext === 'function') {
    const origLaunchPersistent = chromium.launchPersistentContext;
    defineMethod(
      chromium,
      'launchPersistentContext',
      async function alkAdoptedLaunchPersistentContext(...args) {
        const cdpUrl = String(process.env.ALK_BROWSER_CDP_URL || '').trim();
        if (cdpUrl) {
          try {
            const browser = await origConnectOverCDP.call(this, cdpUrl);
            if (browser) {
              const origBrowserClose =
                typeof browser.close === 'function' ? browser.close.bind(browser) : null;
              const contexts =
                typeof browser.contexts === 'function' ? browser.contexts() : [];
              let context =
                Array.isArray(contexts) && contexts.length > 0 ? contexts[0] : null;
              if (!context && typeof browser.newContext === 'function') {
                context = await browser.newContext();
              }
              if (context) {
                // Persistent-context callers (e.g. Stagehand) only call context.close(), never
                // browser.close(). Disconnect the Playwright CDP client here so Node can exit cleanly
                // without killing ALK's remote Chromium (CdpProxy blocks Browser.close).
                const disconnectClose = async function alkManagedDisconnectClose() {
                  if (origBrowserClose) {
                    try {
                      await origBrowserClose();
                    } catch (_) {}
                  }
                };
                defineMethod(context, 'close', disconnectClose);
                return context;
              }
              emitFallback('launch_persistent_cdp_no_context');
            } else {
              emitFallback('launch_persistent_cdp_empty_browser');
            }
          } catch (err) {
            const msg = err && err.message ? err.message : String(err);
            emitFallback('launch_persistent_cdp_connect_failed: ' + msg);
          }
        }
        return origLaunchPersistent.apply(this, args);
      }
    );
  }
}

function patchExports(exportsObj) {
  if (!exportsObj || (typeof exportsObj !== 'object' && typeof exportsObj !== 'function')) {
    return;
  }
  try {
    if (exportsObj.chromium) {
      patchChromium(exportsObj.chromium);
    }
  } catch (_) {}
  try {
    if (exportsObj.default && exportsObj.default !== exportsObj && exportsObj.default.chromium) {
      patchChromium(exportsObj.default.chromium);
    }
  } catch (_) {}
}

module.exports = { patchExports, patchChromium, emitFallback };

(function installAlkPlaywrightHook() {
  let Module;
  try {
    Module = require('module');
  } catch (_) {
    return;
  }
  if (!Module || typeof Module._load !== 'function') {
    return;
  }
  if (Module._alkPlaywrightHookInstalled) {
    return;
  }
  Module._alkPlaywrightHookInstalled = true;

  const origLoad = Module._load;
  Module._load = function alkPatchedLoad(request, parent, isMain) {
    const loaded = origLoad.apply(this, arguments);
    if (isPlaywrightRequest(request)) {
      patchExports(loaded);
    }
    return loaded;
  };
})();
"""


def _render_node_playwright_esm_register() -> str:
    """Render the ``NODE_OPTIONS=--import`` entry point that registers the ESM loader hook
    via ``module.register`` (Node >= 20.6)."""
    return r"""import { register } from 'node:module';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

try {
  if (typeof register === 'function') {
    const dir = dirname(fileURLToPath(import.meta.url));
    register('./alk-playwright-esm-loader.mjs', import.meta.url, {
      data: { hookPath: join(dir, 'alk-playwright-hook.cjs') },
    });
  }
} catch (_) {
  // Older or restricted Node runtimes keep CommonJS --require coverage.
}
"""


def _render_node_playwright_esm_loader() -> str:
    """Render the Node ``module.register`` ESM customization hooks that intercept ES module
    imports of ``playwright``, ``playwright-core``, and ``@playwright/test``."""
    return r"""import { pathToFileURL } from 'node:url';

const WRAP_PREFIX = 'alk-pw-wrap:';
const TARGET_PKGS = ['playwright', 'playwright-core', '@playwright/test'];
const SKIP_EXTS = ['.json', '.wasm', '.node'];
let hookPath = '';

export async function initialize(data) {
  if (data && typeof data.hookPath === 'string') {
    hookPath = data.hookPath;
  }
}

function isPlaywrightSpecifier(specifier, resolvedUrl) {
  const candidates = [specifier, resolvedUrl];
  for (let c = 0; c < candidates.length; c++) {
    const raw = candidates[c];
    if (typeof raw !== 'string' || !raw) {
      continue;
    }
    const normalized = raw.replace(/\\/g, '/');
    for (let i = 0; i < TARGET_PKGS.length; i++) {
      const pkg = TARGET_PKGS[i];
      if (
        normalized === pkg ||
        normalized.startsWith(pkg + '/') ||
        normalized.includes('/node_modules/' + pkg + '/') ||
        normalized.endsWith('/node_modules/' + pkg)
      ) {
        return true;
      }
    }
  }
  return false;
}

export async function resolve(specifier, context, nextResolve) {
  if (context.parentURL && context.parentURL.startsWith(WRAP_PREFIX)) {
    const realParent = decodeURIComponent(context.parentURL.slice(WRAP_PREFIX.length));
    return nextResolve(specifier, { ...context, parentURL: realParent });
  }
  const resolved = await nextResolve(specifier, context);
  if (
    !hookPath ||
    !resolved ||
    typeof resolved.url !== 'string' ||
    !resolved.url.startsWith('file:') ||
    resolved.format === 'json' ||
    resolved.format === 'wasm'
  ) {
    return resolved;
  }
  const lowerUrl = resolved.url.split('?', 1)[0].toLowerCase();
  for (let i = 0; i < SKIP_EXTS.length; i++) {
    if (lowerUrl.endsWith(SKIP_EXTS[i])) {
      return resolved;
    }
  }
  if (isPlaywrightSpecifier(specifier, resolved.url)) {
    return {
      url: WRAP_PREFIX + encodeURIComponent(resolved.url),
      shortCircuit: true,
      format: 'module',
    };
  }
  return resolved;
}

export async function load(url, context, nextLoad) {
  if (url.startsWith(WRAP_PREFIX)) {
    const realUrl = decodeURIComponent(url.slice(WRAP_PREFIX.length));
    const hookUrl = pathToFileURL(hookPath).href;
    const source = [
      'import * as _raw from ' + JSON.stringify(realUrl) + ';',
      'import { createRequire } from "node:module";',
      'const _req = createRequire(' + JSON.stringify(hookUrl) + ');',
      'const _hook = _req(' + JSON.stringify(hookPath) + ');',
      '_hook.patchExports(_raw);',
      'export * from ' + JSON.stringify(realUrl) + ';',
      'export default _raw.default !== undefined ? _raw.default : _raw;',
    ].join('\n');
    return { format: 'module', shortCircuit: true, source };
  }
  return nextLoad(url, context);
}
"""


def _mirror_playwright_browsers(
    source_root: Path,
    dest_root: Path,
    shim_script: Path,
) -> Path | None:
    """Mirror an existing ``PLAYWRIGHT_BROWSERS_PATH`` directory, replacing Chromium binaries with shim symlinks."""
    if not source_root.is_dir():
        return None
    chromium_dirs = [
        entry
        for entry in source_root.iterdir()
        if entry.is_dir() and entry.name.startswith("chromium")
    ]
    if not chromium_dirs:
        return None
    dest_root.mkdir(parents=True, exist_ok=True)
    # Relative binary paths Playwright checks inside chromium* bundles.
    target_rel_paths = (
        Path("chrome-linux") / "chrome",
        Path("chrome-linux") / "headless_shell",
        Path("chrome-linux64") / "chrome",
        Path("chrome-headless-shell-linux64") / "chrome-headless-shell",
        Path("chrome-mac") / "Chromium.app" / "Contents" / "MacOS" / "Chromium",
    )
    mirrored_any = False
    for entry in source_root.iterdir():
        dst_entry = dest_root / entry.name
        if not entry.is_dir() or not entry.name.startswith("chromium"):
            if not dst_entry.exists() and not dst_entry.is_symlink():
                try:
                    dst_entry.symlink_to(entry)
                except OSError:
                    pass
            continue
        dst_entry.mkdir(parents=True, exist_ok=True)
        matched_rel: Path | None = None
        for rel in target_rel_paths:
            if (entry / rel).is_file():
                matched_rel = rel
                break
        if matched_rel is None:
            continue
        # Mirror top-level files/dirs cleanly, replacing only the target executable with shim_script.
        target_top = matched_rel.parts[0]
        for child in entry.iterdir():
            dst_child = dst_entry / child.name
            if child.name != target_top:
                if not dst_child.exists() and not dst_child.is_symlink():
                    try:
                        dst_child.symlink_to(child)
                    except OSError:
                        pass
                continue
            src_top = entry / target_top
            dst_top = dst_entry / target_top
            dst_top.mkdir(parents=True, exist_ok=True)
            rel_inside = Path(*matched_rel.parts[1:])
            if len(rel_inside.parts) == 1:
                for item in src_top.iterdir():
                    dst_item = dst_top / item.name
                    if dst_item.exists() or dst_item.is_symlink():
                        dst_item.unlink()
                    if item.name == rel_inside.name:
                        dst_item.symlink_to(shim_script)
                        mirrored_any = True
                    else:
                        dst_item.symlink_to(item)
            else:
                # Deeper bundle layout (e.g. macOS .app): place shim at exact relative path.
                dst_bin = dst_entry / matched_rel
                dst_bin.parent.mkdir(parents=True, exist_ok=True)
                if dst_bin.exists() or dst_bin.is_symlink():
                    dst_bin.unlink()
                dst_bin.symlink_to(shim_script)
                mirrored_any = True
    return dest_root if mirrored_any else None


class AdoptedBrowserShim:
    """Manages an executable Chromium shim directory + status file for one world's browser surface."""

    def __init__(
        self,
        directory: Path,
        *,
        real_binary: str | None,
        proxy_url: str,
        cdp_port: int | None = None,
        status_file: Path | None = None,
        playwright_source_dir: Path | None = None,
        export_browser_env_vars: bool = True,
        python_executable: str | None = None,
        spki_pin: str | None = None,
        node_version: tuple[int, int] | None = None,
    ) -> None:
        self.root_dir = Path(directory)
        self.bin_dir = self.root_dir / "bin"
        self.status_file = (
            Path(status_file)
            if status_file is not None
            else (self.root_dir / "status" / "adopted.json")
        )
        self.proxy_url = proxy_url
        self.spki_pin = (spki_pin or "").strip() or None
        self._node_version = node_version
        self.cdp_port = (
            int(cdp_port) if cdp_port is not None else _allocate_loopback_port()
        )
        self.real_binary = (
            resolve_real_chromium(real_binary, shim_dir=self.bin_dir) or real_binary
        )
        self._playwright_source_dir = playwright_source_dir
        self._playwright_mirror_dir: Path | None = None
        self._export_browser_env_vars = export_browser_env_vars
        self._python_executable = python_executable or sys.executable
        self._sitecustomize_dir: Path | None = None
        self._node_hook_path: Path | None = None
        self._node_esm_hook_path: Path | None = None
        self._node_esm_loader_path: Path | None = None
        self._prepared = False

    @property
    def shim_script_path(self) -> Path:
        return self.bin_dir / "_alk_chromium_shim.py"

    @property
    def playwright_browsers_path(self) -> Path | None:
        return self._playwright_mirror_dir

    @property
    def node_hook_path(self) -> Path | None:
        return self._node_hook_path

    @property
    def node_esm_hook_path(self) -> Path | None:
        return self._node_esm_hook_path

    @property
    def node_esm_loader_path(self) -> Path | None:
        return self._node_esm_loader_path

    def prepare(
        self,
        *,
        prepare_status_dir: Callable[[Path], None] | None = None,
    ) -> Path:
        """Create the executable shim wrappers and status directory on disk."""
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.status_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.root_dir.chmod(0o755)
            self.bin_dir.chmod(0o755)
            self.status_file.parent.chmod(0o755)
        except OSError:
            pass
        if prepare_status_dir is not None:
            prepare_status_dir(self.status_file.parent)

        script_text = _render_shim_script(python_executable=self._python_executable)
        script_path = self.shim_script_path
        script_path.write_text(script_text, encoding="utf-8")
        script_path.chmod(
            stat.S_IRUSR
            | stat.S_IWUSR
            | stat.S_IXUSR
            | stat.S_IRGRP
            | stat.S_IXGRP
            | stat.S_IROTH
            | stat.S_IXOTH
        )

        for name in SHIM_BINARY_NAMES:
            link = self.bin_dir / name
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to(script_path.name)

        pw_sources: list[Path] = []
        if self._playwright_source_dir is not None:
            pw_sources.append(self._playwright_source_dir)
        else:
            env_pw = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
            if env_pw and env_pw != "0":
                pw_sources.append(Path(env_pw))
            for fallback_pw in (
                Path.home() / ".cache" / "ms-playwright",
                Path("/opt/ms-playwright"),
            ):
                if fallback_pw.is_dir() and fallback_pw not in pw_sources:
                    pw_sources.append(fallback_pw)
        mirror_dest = self.root_dir / "pw-browsers"
        mirrored_dir: Path | None = None
        for pw_source in pw_sources:
            if pw_source.is_dir():
                res = _mirror_playwright_browsers(pw_source, mirror_dest, script_path)
                if res is not None:
                    mirrored_dir = res
        self._playwright_mirror_dir = mirrored_dir

        site_dir = self.root_dir / "sitecustomize"
        site_dir.mkdir(parents=True, exist_ok=True)
        try:
            site_dir.chmod(0o755)
        except OSError:
            pass
        site_file = site_dir / "sitecustomize.py"
        site_file.write_text(_render_sitecustomize_script(), encoding="utf-8")
        try:
            site_file.chmod(0o644)
        except OSError:
            pass
        self._sitecustomize_dir = site_dir

        node_hook_dir = self.root_dir / "node-hook"
        node_hook_dir.mkdir(parents=True, exist_ok=True)
        try:
            node_hook_dir.chmod(0o755)
        except OSError:
            pass
        node_hook_file = node_hook_dir / "alk-playwright-hook.cjs"
        node_hook_file.write_text(_render_node_playwright_hook(), encoding="utf-8")
        esm_register_file = node_hook_dir / "alk-playwright-esm-register.mjs"
        esm_register_file.write_text(
            _render_node_playwright_esm_register(), encoding="utf-8"
        )
        esm_loader_file = node_hook_dir / "alk-playwright-esm-loader.mjs"
        esm_loader_file.write_text(
            _render_node_playwright_esm_loader(), encoding="utf-8"
        )
        for hook_file in (node_hook_file, esm_register_file, esm_loader_file):
            try:
                hook_file.chmod(0o644)
            except OSError:
                pass
        self._node_hook_path = node_hook_file
        self._node_esm_hook_path = esm_register_file
        self._node_esm_loader_path = esm_loader_file

        self._prepared = True
        return self.bin_dir

    def environment(self) -> dict[str, str]:
        """Environment variables to export to the agent process when this shim is active."""
        env: dict[str, str] = {
            ADOPTED_SHIM_DIR_ENV: str(self.bin_dir),
            BROWSER_PROXY_ENV: self.proxy_url,
            ADOPTED_CDP_PORT_ENV: str(self.cdp_port),
            ADOPTED_STATUS_FILE_ENV: str(self.status_file),
        }
        if self.spki_pin:
            env[SITE_TLS_SPKI_PIN_ENV] = self.spki_pin
        site_dir = getattr(self, "_sitecustomize_dir", None)
        if site_dir is not None and Path(site_dir).is_dir():
            env[ADOPTED_PYTHONPATH_ENV] = str(site_dir)
        node_hook = getattr(self, "_node_hook_path", None)
        if node_hook is not None and Path(node_hook).is_file():
            env[ADOPTED_NODE_HOOK_ENV] = str(node_hook)
        node_esm_hook = getattr(self, "_node_esm_hook_path", None)
        if (
            node_esm_hook is not None
            and Path(node_esm_hook).is_file()
            and node_supports_esm_import(self._node_version)
        ):
            env[ADOPTED_NODE_ESM_HOOK_ENV] = str(node_esm_hook)
        if self.real_binary:
            env[REAL_CHROMIUM_ENV] = self.real_binary
        if self._export_browser_env_vars:
            shim_chrome = str(self.bin_dir / "chromium")
            env["CHROME_PATH"] = shim_chrome
            env["PUPPETEER_EXECUTABLE_PATH"] = shim_chrome
            if self._playwright_mirror_dir is not None:
                env["PLAYWRIGHT_BROWSERS_PATH"] = str(self._playwright_mirror_dir)
        return env

    def read_status(self) -> dict[str, Any] | None:
        """Read the latest recorded adopted-browser launch status, or ``None`` if absent/invalid."""
        if not self.status_file.is_file():
            return None
        try:
            raw = json.loads(self.status_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def clear_status(self) -> None:
        try:
            self.status_file.unlink(missing_ok=True)
        except OSError:
            pass


def _probe_cdp_targets(cdp_url: str, *, timeout: float = 1.5) -> list[dict[str, Any]]:
    """Query ``/json/list`` on a local adopted Chromium CDP endpoint."""
    url = cdp_url.rstrip("/") + "/json/list"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, list) else []
    except (OSError, ValueError, urllib.error.URLError):
        return []


def _capture_adopted_cdp_screenshot(
    ws_url: str, *, timeout: float = 3.0
) -> bytes | None:
    """Best-effort single CDP ``Page.captureScreenshot`` over a local page WebSocket."""
    try:
        import websockets.sync.client as ws_sync  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        return None
    try:
        with ws_sync.connect(
            ws_url, open_timeout=timeout, close_timeout=1.0, max_size=32 * 1024 * 1024
        ) as conn:
            conn.send(
                json.dumps(
                    {
                        "id": 1,
                        "method": "Page.captureScreenshot",
                        "params": {"format": "png"},
                    }
                )
            )
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                raw = conn.recv(timeout=max(0.1, deadline - time.monotonic()))
                msg = json.loads(raw)
                if msg.get("id") == 1:
                    b64 = (msg.get("result") or {}).get("data")
                    return (
                        base64.b64decode(b64) if isinstance(b64, str) and b64 else None
                    )
    except Exception:  # noqa: BLE001
        return None
    return None


class AdoptedBrowserObserver:
    """Watches an ``AdoptedBrowserShim`` status file and attaches as a passive CDP observer.

    When an agent launches its own Chrome/Chromium through the shim:
    1. Fires ``on_launch(status)`` once per launch so ``KitBrowser`` marks the browser used.
    2. Fires ``on_attach_cdp(cdp_url, status)`` when the adopted browser's CDP endpoint answers.
    3. When a ``VisualRecorder`` is bound, samples page URL + screenshot frames from the adopted
       browser so visual evidence captures the agent's real browsing instead of ``about:blank``.
    """

    def __init__(
        self,
        shim: AdoptedBrowserShim,
        *,
        on_launch: Callable[[dict[str, Any]], None] | None = None,
        on_attach_cdp: Callable[[str, dict[str, Any]], None] | None = None,
        recorder: VisualRecorder | None = None,
        poll_interval: float = 0.5,
        frame_interval: float = 1.5,
        probe_targets: Callable[[str], list[dict[str, Any]]] | None = None,
        capture_frame: Callable[[str], bytes | None] | None = None,
    ) -> None:
        self._shim = shim
        self._on_launch = on_launch
        self._on_attach_cdp = on_attach_cdp
        self._recorder = recorder
        self._poll_interval = max(0.01, float(poll_interval))
        self._frame_interval = max(0.01, float(frame_interval))
        self._probe_targets = probe_targets or _probe_cdp_targets
        self._capture_frame = capture_frame or _capture_adopted_cdp_screenshot
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen_launches: set[tuple[int | None, float | None]] = set()
        self._attached_urls: set[str] = set()
        self._last_status: dict[str, Any] | None = None
        self._last_frame_at: float = 0.0
        self._last_png: bytes | None = None

    @property
    def attached_cdp_urls(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._attached_urls))

    @property
    def last_status(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._last_status) if self._last_status is not None else None

    def set_recorder(self, recorder: VisualRecorder | None) -> None:
        with self._lock:
            self._recorder = recorder
            self._last_png = None
            self._last_frame_at = 0.0

    def check_once(self) -> dict[str, Any] | None:
        """Poll the shim status file once, invoking callbacks and recording a frame if ready."""
        status = self._shim.read_status()
        if not status:
            return None
        pid = status.get("pid") if isinstance(status.get("pid"), int) else None
        launched_at = (
            float(status["launched_at"])
            if isinstance(status.get("launched_at"), (int, float))
            else None
        )
        launch_key = (pid, launched_at)
        is_new_launch = False
        with self._lock:
            self._last_status = dict(status)
            if launch_key not in self._seen_launches:
                self._seen_launches.add(launch_key)
                is_new_launch = True
            recorder = self._recorder

        if is_new_launch and self._on_launch is not None:
            try:
                self._on_launch(status)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "adopted_browser_observer: on_launch failed", exc_info=True
                )

        cdp_url = str(status.get("cdp_url") or "").strip()
        if not cdp_url:
            return status

        targets = self._probe_targets(cdp_url)
        if targets:
            newly_attached = False
            with self._lock:
                if cdp_url not in self._attached_urls:
                    self._attached_urls.add(cdp_url)
                    newly_attached = True
            if newly_attached and self._on_attach_cdp is not None:
                try:
                    self._on_attach_cdp(cdp_url, status)
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "adopted_browser_observer: on_attach_cdp failed", exc_info=True
                    )

            if recorder is not None:
                now = time.monotonic()
                if (
                    now - self._last_frame_at >= self._frame_interval
                    or self._last_png is None
                ):
                    page = next(
                        (
                            t
                            for t in targets
                            if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                        ),
                        None,
                    )
                    if page is not None:
                        ws_url = str(page["webSocketDebuggerUrl"])
                        png = self._capture_frame(ws_url)
                        if png:
                            with self._lock:
                                prev_png = self._last_png
                                self._last_png = png
                                self._last_frame_at = now
                            recorder.record_step(
                                surface="browser",
                                action="adopted_browser_sample",
                                detail={
                                    "source": "adopted_browser_observer",
                                    "url": str(page.get("url") or ""),
                                    "title": str(page.get("title") or ""),
                                    "pid": pid,
                                },
                                before_png=prev_png,
                                after_png=png,
                            )
        return status

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="alk-adopted-browser-observer",
                daemon=True,
            )
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_once()
            except Exception:  # noqa: BLE001
                logger.debug("adopted_browser_observer tick failed", exc_info=True)
            self._stop.wait(self._poll_interval)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
