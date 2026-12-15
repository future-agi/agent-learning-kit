"""The browser a browser environment gives its agent: one headless Chromium for each world.

The kit starts it, not the agent, so it can be held to the environment's sites and watched without
the agent's help. The agent attaches to it by its DevTools address, given in ``ALK_BROWSER_CDP_URL``.

Two bounds hold, and they are not the same:

- The browser reaches only the environment's sites, through a refusing proxy of its own
  (``BrowserProxy``). Unlike the agent's proxy it never admits loopback, where the world's database
  and the kit's own services listen, and Chromium is told to send loopback through it too. QUIC, which
  would go around a proxy, is off, and WebRTC is kept to the proxy: it sends no UDP the proxy does not carry.
- The sandbox as a whole reaches the firewall's wider list. The agent's own code, or a browser it
  starts itself, is bound only by that.

The first bound covers what the browser is asked to load over the network. It does not hold against a
client that changes the browser's own settings through its DevTools address, which that address
allows; a filter between the agent and the browser would be needed for that. Nor does it cover
local files: the browser can open what the agent's user can read, as the agent itself can.

The browser runs as the agent's user with a bare environment, starts on an empty profile at each
reset, and its own background traffic is switched off as far as Chromium's switches allow. With no
client attached it asks only for its own service name, so a refusal while it runs comes from whoever
is attached.

What the proxy logs is per host: it sees a host name, not who asked. Once a client has attached, a
refused request is logged whether the agent's navigation asked for it or a page it opened did (a
script, a font, a favicon), and a refused https site is asked for again by the browser itself.
This module does not tell those apart.
"""

from __future__ import annotations

import ctypes
import inspect
import ipaddress
import json
import logging
import os
import queue
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, TypeVar

from .adopted_browser_shim import (
    AdoptedBrowserObserver,
    AdoptedBrowserShim,
    shim_enabled_by_env,
)
from .browser_environment import DeterminismConfig
from .egress_proxy import (
    _CLIENT_SECONDS,
    _PIECE,
    LOOPBACK,
    EgressProxy,
    RefusedAddress,
    _max_clients,
    _tunnel_seconds,
    entry_admits,
    is_forbidden_ip,
)
from .releases import (
    ORIGINAL_HOST_HEADER,
    ORIGINAL_SCHEME_HEADER,
    SITE_KEY_HEADER,
)
from .site_tls import SiteTls
from .world_door import ActionLog

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_DEFAULT_LISTENER_UID: Any = object()

BROWSER_CDP_URL_ENV = "ALK_BROWSER_CDP_URL"
PLAYWRIGHT_MCP_URL_ENV = "ALK_PLAYWRIGHT_MCP_URL"
PLAYWRIGHT_MCP_BIN_ENV = "ALK_PLAYWRIGHT_MCP_BIN"
PLAYWRIGHT_MCP_ENABLED_ENV = "ALK_ENABLE_PLAYWRIGHT_MCP"
PLAYWRIGHT_MCP_PORT_ENV = "ALK_PLAYWRIGHT_MCP_PORT"
PLAYWRIGHT_MCP_OWNER_PID_ENV = "ALK_OWNER_PID"
FIXED_PORT_MULTI_WORLD_ERROR = "fixed_port_dependency_requires_single_world"
_DEFAULT_PLAYWRIGHT_MCP_PORT = 8931
_PLAYWRIGHT_MCP_START_SECONDS = 4.0
_PR_SET_PDEATHSIG = 1
BROWSER_NOT_USED = "browser_not_used"
BROWSER_NOT_STARTED = "browser_not_started"
# Where Chromium's own account, messaging and update services are pointed instead of Google's: a
# name that resolves nowhere (`.invalid` is reserved), refused by the browser's proxy and never logged.
HOUSEKEEPING_HOST = "kit-browser.invalid"
# How long Chromium may take to open its DevTools port, and how often to look.
_START_SECONDS = 30.0
_START_POLL_SECONDS = 0.05
# How long the browser's proxy tries a site's addresses, all of them together.
_CONNECT_SECONDS = 30.0
# How much of a browser's output a start failure quotes.
_FAILURE_TAIL = 1024

# Features that fetch on their own. Chromium reads only the last `--disable-features`, so they are one switch.
_QUIET_FEATURES = (
    "AcceptCHFrame",
    "AutofillServerCommunication",
    "CaptivePortalDetection",
    "CertificateTransparencyComponentUpdater",
    "DialMediaRouteProvider",
    "HttpsUpgrades",
    "InterestFeedContentSuggestions",
    "LensOverlay",
    "MediaRouter",
    "NetworkTimeServiceQuerying",
    "OptimizationGuideModelDownloading",
    "OptimizationHints",
    "OptimizationHintsFetching",
    "OptimizationTargetPrediction",
    "PreconnectToSearch",
    "SearchPrefetchServicePrefetching",
    "Translate",
)
# The service addresses Chromium takes as switches, each pointed at the housekeeping name.
_SERVICE_URLS = (
    "gaia-url",
    "google-apis-url",
    "google-base-url",
    "lso-url",
    "gcm-checkin-url",
    "gcm-mcs-endpoint",
    "gcm-registration-url",
    "sync-url",
    "variations-server-url",
)


def chromium_binary() -> str | None:
    """The kit's Chromium: ``ALK_CHROMIUM`` for a local run, else ``alk-chromium`` from the image."""
    configured = os.environ.get("ALK_CHROMIUM", "").strip()
    if configured:
        return configured
    return shutil.which("alk-chromium")


def _playwright_mcp_enabled_by_env(env: Mapping[str, str] | None = None) -> bool:
    raw = (
        str(
            (env if env is not None else os.environ).get(
                PLAYWRIGHT_MCP_ENABLED_ENV, "1"
            )
        )
        .strip()
        .lower()
    )
    return raw not in {"0", "false", "no", "off"}


def _find_node_binary() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    for candidate in ("/usr/local/bin/node", "/usr/bin/node", "/opt/homebrew/bin/node"):
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _resolve_playwright_mcp_command() -> list[str] | None:
    """Locate an already-installed local ``@playwright/mcp`` CLI without invoking ``npx``."""
    configured = os.environ.get(PLAYWRIGHT_MCP_BIN_ENV, "").strip()
    if configured:
        cand = Path(configured)
        if cand.is_file():
            if os.access(cand, os.X_OK):
                return [str(cand)]
            if cand.suffix in {".js", ".mjs", ".cjs"}:
                node_bin = _find_node_binary()
                if node_bin:
                    return [node_bin, str(cand)]
        found = shutil.which(configured)
        if found:
            return [found]

    for binary_name in ("playwright-mcp", "mcp-server-playwright"):
        found = shutil.which(binary_name)
        if found:
            return [found]

    home = Path.home()
    bin_candidates: list[Path] = [
        Path("/usr/local/bin/playwright-mcp"),
        Path("/usr/local/bin/mcp-server-playwright"),
        Path("/usr/bin/playwright-mcp"),
        Path("/usr/bin/mcp-server-playwright"),
        Path("/opt/homebrew/bin/playwright-mcp"),
        home / ".npm-global" / "bin" / "playwright-mcp",
        home / ".npm-global" / "bin" / "mcp-server-playwright",
        home / ".local" / "bin" / "playwright-mcp",
    ]
    nvm_dir = Path(os.environ.get("NVM_DIR", "") or (home / ".nvm"))
    nvm_versions = nvm_dir / "versions" / "node"
    if nvm_versions.is_dir():
        try:
            for version_dir in sorted(nvm_versions.iterdir(), reverse=True):
                bin_candidates.append(version_dir / "bin" / "playwright-mcp")
                bin_candidates.append(version_dir / "bin" / "mcp-server-playwright")
        except OSError:
            pass
    for path in bin_candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return [str(path)]

    js_candidates: list[Path] = [
        Path("/usr/lib/node_modules/@playwright/mcp/cli.js"),
        Path("/usr/local/lib/node_modules/@playwright/mcp/cli.js"),
        Path("/opt/homebrew/lib/node_modules/@playwright/mcp/cli.js"),
        home
        / ".npm-global"
        / "lib"
        / "node_modules"
        / "@playwright"
        / "mcp"
        / "cli.js",
    ]
    node_bin = _find_node_binary()
    if node_bin:
        for script_path in js_candidates:
            if script_path.is_file():
                return [node_bin, str(script_path)]
    return None


def validate_fixed_port_worlds(fixed_port: int | None, world_count: int) -> None:
    """Reject multi-world runs when a fixed port dependency requires a single world per namespace."""
    if fixed_port is not None and int(world_count) > 1:
        raise ValueError(FIXED_PORT_MULTI_WORLD_ERROR)


def _decode_proc_net_ip(hex_ip: str, *, ipv6: bool) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        raw = bytes.fromhex(hex_ip)
    except ValueError:
        return None
    if not ipv6:
        if len(raw) != 4:
            return None
        addr_int = int.from_bytes(raw, sys.byteorder)
        return ipaddress.IPv4Address(addr_int)
    if len(raw) != 16:
        return None
    words = [
        int.from_bytes(raw[offset : offset + 4], sys.byteorder).to_bytes(4, "big")
        for offset in range(0, 16, 4)
    ]
    return ipaddress.IPv6Address(b"".join(words))


def _is_loopback_or_unspecified(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address | None,
) -> bool:
    if addr is None:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return bool(addr.is_loopback or addr.is_unspecified)


def _parse_proc_net_tcp_listeners(
    text: str, port: int, *, ipv6: bool = False
) -> list[tuple[int, str]]:
    """Parse ``/proc/net/tcp{,6}`` lines returning ``(uid, inode)`` for ``TCP_LISTEN`` (``0A``)
    sockets bound to loopback/unspecified on ``port``."""
    matches: list[tuple[int, str]] = []
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 10:
            continue
        if cols[3].upper() != "0A":
            continue
        local_hex, sep, port_hex = cols[1].partition(":")
        if not sep:
            continue
        try:
            local_port = int(port_hex, 16)
            uid = int(cols[7])
        except ValueError:
            continue
        if local_port != port:
            continue
        addr = _decode_proc_net_ip(local_hex, ipv6=ipv6)
        if not _is_loopback_or_unspecified(addr):
            continue
        matches.append((uid, cols[9]))
    return matches


def procfs_loopback_listener_uid(
    port: int, *, proc_root: Path = Path("/proc")
) -> int | None:
    """Return the owner UID of the loopback TCP listener on ``port`` via procfs, or ``None``."""
    for rel, ipv6 in (("net/tcp", False), ("net/tcp6", True)):
        table_path = proc_root / rel
        try:
            text = table_path.read_text(encoding="utf-8")
        except OSError:
            continue
        listeners = _parse_proc_net_tcp_listeners(text, port, ipv6=ipv6)
        if listeners:
            return listeners[0][0]
    return None


def _procfs_listening_pids_for_port(
    port: int, *, proc_root: Path = Path("/proc")
) -> list[int]:
    """Find PIDs owning loopback ``TCP_LISTEN`` sockets on ``port`` via Linux procfs."""
    inodes: set[str] = set()
    for rel, ipv6 in (("net/tcp", False), ("net/tcp6", True)):
        try:
            text = (proc_root / rel).read_text(encoding="utf-8")
        except OSError:
            continue
        for _uid, inode in _parse_proc_net_tcp_listeners(text, port, ipv6=ipv6):
            if inode and inode != "0":
                inodes.add(inode)
    if not inodes:
        return []
    targets = {f"socket:[{inode}]" for inode in inodes}
    pids: list[int] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        fd_dir = entry / "fd"
        try:
            for fd_link in fd_dir.iterdir():
                try:
                    dest = os.readlink(fd_link)
                except OSError:
                    continue
                if dest in targets:
                    pids.append(int(entry.name))
                    break
        except OSError:
            continue
    return pids


def _procfs_read_environ(pid: int, *, proc_root: Path = Path("/proc")) -> dict[str, str]:
    """Read ``/proc/<pid>/environ`` into a dict; returns empty dict if unreadable."""
    try:
        raw = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return {}
    env: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" not in entry:
            continue
        key, val = entry.split(b"=", 1)
        try:
            env[key.decode("utf-8", errors="replace")] = val.decode(
                "utf-8", errors="replace"
            )
        except Exception:  # noqa: BLE001
            continue
    return env


def _pid_is_alive(pid: int, *, proc_root: Path = Path("/proc")) -> bool:
    """Return True if ``pid`` exists and is not a zombie."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    stat_path = proc_root / str(pid) / "stat"
    try:
        stat_text = stat_path.read_text(encoding="utf-8")
    except OSError:
        return True
    close_paren = stat_text.rfind(")")
    if close_paren != -1:
        rest = stat_text[close_paren + 1 :].strip().split()
        if rest and rest[0] == "Z":
            return False
    return True


def _reconcile_orphan_playwright_mcp(
    port: int,
    *,
    find_listeners: Callable[[int], list[int]] = _procfs_listening_pids_for_port,
    read_environ: Callable[[int], dict[str, str]] = _procfs_read_environ,
    is_alive: Callable[[int], bool] = _pid_is_alive,
    kill_pid: Callable[[int, int], None] = os.kill,
) -> bool:
    """Kill orphaned ``playwright-mcp`` sidecars holding ``port`` ONLY when their environ carries
    ``ALK_OWNER_PID`` and that owner PID is dead. Never touches foreign or live-owned processes."""
    killed_any = False
    self_pid = os.getpid()
    for pid in find_listeners(port):
        if pid == self_pid or pid <= 0:
            continue
        env = read_environ(pid)
        raw_owner = str(env.get(PLAYWRIGHT_MCP_OWNER_PID_ENV, "")).strip()
        if not raw_owner:
            continue
        try:
            owner_pid = int(raw_owner)
        except ValueError:
            continue
        if owner_pid <= 0 or is_alive(owner_pid):
            continue
        logger.info(
            "browser: reaping orphan playwright-mcp pid=%s on port %s (dead owner pid=%s)",
            pid,
            port,
            owner_pid,
        )
        try:
            kill_pid(pid, signal.SIGTERM)
            killed_any = True
        except (ProcessLookupError, PermissionError, OSError):
            continue
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline and is_alive(pid):
            time.sleep(0.05)
        if is_alive(pid):
            try:
                kill_pid(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
    return killed_any


def _try_bind_loopback(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _pick_playwright_mcp_port(
    *,
    try_bind: Callable[[int], bool] = _try_bind_loopback,
    reconcile_orphan: Callable[[int], bool] = _reconcile_orphan_playwright_mcp,
) -> int:
    raw = os.environ.get(
        PLAYWRIGHT_MCP_PORT_ENV, str(_DEFAULT_PLAYWRIGHT_MCP_PORT)
    ).strip()
    preferred: int | None = None
    try:
        parsed = int(raw)
        if 1 <= parsed <= 65535:
            preferred = parsed
    except ValueError:
        preferred = None
    if preferred is not None:
        if try_bind(preferred):
            return preferred
        if reconcile_orphan(preferred):
            for _ in range(6):
                if try_bind(preferred):
                    return preferred
                time.sleep(0.05)
        logger.warning(
            "browser: preferred playwright-mcp port %s is occupied; falling back to an ephemeral port",
            preferred,
        )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _linux_pdeathsig_preexec(
    parent_pid: int | None = None,
    *,
    platform: str | None = None,
) -> Callable[[], None] | None:
    """Return a ``preexec_fn`` that sets ``PR_SET_PDEATHSIG(SIGKILL)`` on Linux (None elsewhere).

    Resolves ``prctl`` from libc in the parent process before ``fork()`` so the post-fork
    child never invokes dynamic-linker locks.
    """
    target_platform = platform if platform is not None else sys.platform
    if not target_platform.startswith("linux"):
        return None
    expected_ppid = os.getpid() if parent_pid is None else int(parent_pid)
    prctl_fn: Any = None
    try:
        prctl_fn = ctypes.CDLL(None, use_errno=True).prctl
    except (OSError, AttributeError):
        prctl_fn = None

    def _set_pdeathsig() -> None:
        if prctl_fn is not None:
            prctl_fn(_PR_SET_PDEATHSIG, int(signal.SIGKILL))
        if os.getppid() != expected_ppid:
            os.kill(os.getpid(), signal.SIGKILL)

    return _set_pdeathsig


class _PersistentSidecarSpawner:
    """Long-lived daemon thread that spawns sidecars so Linux ``PR_SET_PDEATHSIG`` tracks the
    harness process rather than a transient worker thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queue: queue.Queue[
            tuple[Callable[[], Any], threading.Event, list[Any], list[BaseException]]
        ] = queue.Queue()
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run,
                name="alk-sidecar-spawner",
                daemon=True,
            )
            self._thread.start()

    def _run(self) -> None:
        while True:
            fn, done, result_box, err_box = self._queue.get()
            try:
                result_box.append(fn())
            except BaseException as exc:  # noqa: BLE001
                err_box.append(exc)
            finally:
                done.set()

    def call(self, fn: Callable[[], _T], *, timeout: float = 30.0) -> _T:
        self._ensure_started()
        done = threading.Event()
        result_box: list[Any] = []
        err_box: list[BaseException] = []
        self._queue.put((fn, done, result_box, err_box))
        if not done.wait(timeout=timeout):
            raise TimeoutError(
                f"sidecar spawner timed out after {timeout:.1f}s"
            )
        if err_box:
            raise err_box[0]
        return result_box[0]


_SIDECAR_SPAWNER = _PersistentSidecarSpawner()


def _terminate_sidecar_process(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
    except OSError:
        pass


def chromium_arguments(
    binary: str,
    *,
    profile: Path,
    proxy_url: str,
    spki_pin: str | None = None,
) -> list[str]:
    """How the kit starts its browser: headless, over private ``--remote-debugging-pipe``, on ``profile``,
    every request through ``proxy_url``."""
    housekeeping = f"http://{HOUSEKEEPING_HOST}"
    pin = (spki_pin or "").strip()
    spki_args = [f"--ignore-certificate-errors-spki-list={pin}"] if pin else []
    return [
        binary,
        "--headless=new",
        # The image's sandbox has no user namespaces for Chromium's own sandbox (as in its certification).
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        f"--user-data-dir={profile}",
        "--remote-debugging-pipe",
        f"--proxy-server={proxy_url}",
        # Chromium sends loopback around its proxy unless told otherwise.
        "--proxy-bypass-list=<-loopback>",
        *spki_args,
        # UDP that would go around the proxy.
        "--disable-quic",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        # The browser's own background traffic.
        "--no-first-run",
        "--no-default-browser-check",
        "--no-pings",
        "--no-service-autorun",
        "--disable-background-networking",
        "--disable-breakpad",
        "--disable-client-side-phishing-detection",
        "--disable-component-extensions-with-background-pages",
        "--disable-component-update",
        "--disable-default-apps",
        "--disable-domain-reliability",
        "--disable-extensions",
        "--disable-field-trial-config",
        "--disable-search-engine-choice-screen",
        "--disable-sync",
        "--metrics-recording-only",
        "--safebrowsing-disable-auto-update",
        "--password-store=basic",
        "--use-mock-keychain",
        f"--disable-features={','.join(_QUIET_FEATURES)}",
        *(f"--{switch}={housekeeping}" for switch in _SERVICE_URLS),
        "about:blank",
    ]


# On Linux, Chromium keeps one browser to a profile through a socket under its temporary folder:
# <TMPDIR>/org.chromium.Chromium.XXXXXX/SingletonSocket. A socket's path holds at most 107 bytes, and a longer one
# stops the browser at start. So the temporary folder is the kit's own, short and under /tmp, whatever the work
# folder is. (On macOS Chromium puts this socket under the system's own temporary folder.)
_SINGLETON_SOCKET_TAIL = len("/org.chromium.Chromium.XXXXXX/SingletonSocket")
_SOCKET_PATH_MAX = 107
_BROWSER_TEMPORARY_BASE = "/tmp"


def browser_environment(*, home: Path, temporary: Path) -> dict[str, str]:
    """The browser's whole environment: no key, no kit token and no proxy variable. Its proxy is on its command
    line, and whoever holds its DevTools address controls it."""
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "LANG": "C.UTF-8",
    }


def _browser_temporary_folder() -> Path:
    """A new, empty temporary folder for one browser, short enough for Chromium's socket under it on Linux."""
    base = _BROWSER_TEMPORARY_BASE if os.path.isdir(_BROWSER_TEMPORARY_BASE) else None
    folder = Path(tempfile.mkdtemp(prefix="alk-browser-", dir=base))
    room = _SOCKET_PATH_MAX - _SINGLETON_SOCKET_TAIL
    taken = len(os.fsencode(folder))
    if sys.platform.startswith("linux") and taken > room:
        shutil.rmtree(folder, ignore_errors=True)
        raise RuntimeError(
            f"the browser's temporary folder {folder} is too long for the browser: its path takes {taken} bytes, "
            f"and Chromium's socket under it leaves room for {room}"
        )
    return folder


def _resolve(host: str) -> list[str]:
    """Every address of a name, in the resolver's order, each once."""
    addresses: list[str] = []
    for *_, place in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
        if place[0] not in addresses:
            addresses.append(place[0])
    return addresses


def _normalize_host(host: str) -> str:
    return host.strip().strip("[]").lower().rstrip(".")


def _housekeeping(host: str) -> bool:
    name = _normalize_host(host)
    return name == HOUSEKEEPING_HOST or name.endswith("." + HOUSEKEEPING_HOST)


def _leads_back(address: str) -> bool:
    """True for any loopback, private/RFC1918, CGNAT, link-local/IMDS, unspecified, or IPv4-mapped IPv6 address."""
    return is_forbidden_ip(address, allow_loopback=False)


class BrowserProxy(EgressProxy):
    """The browser's own refusing proxy: the environment's sites, validated simulated routes and host overrides,
    never arbitrary loopback or RFC1918/link-local/IMDS addresses, and nothing else.

    A refusal is logged as the agent's ``egress_blocked`` attempt, marked ``via: browser``, while a browser runs,
    whether or not its client attached through the CDP proxy: with no client the browser asks only for the housekeeping
    name, which is never logged. Nothing is logged between a browser's stop and the next one's start, so what a
    stopping browser still asks for is never the next trial's. It is logged by host, whoever in the browser asked.
    Every request but the housekeeping one, let through or refused, says the browser was used.
    """

    via = "browser"

    def __init__(
        self,
        sites: Iterable[str],
        log: ActionLog | None,
        *,
        routes: Mapping[str, tuple[int, str]] | None = None,
        host_overrides: Mapping[str, str] | None = None,
        host_aliases: Mapping[str, str] | str | None = None,
        read_only_writes: bool = False,
        fetch_guard_active: bool = False,
        allow_local_world_ports: Iterable[int] | None = None,
        agent_uid: int | None = None,
        harness_uid: int | None = None,
        listener_uid: Callable[[int], int | None] | None = _DEFAULT_LISTENER_UID,
        site_tls: SiteTls | None = None,
        running: Callable[[], bool] = lambda: True,
        used: Callable[[], None] = lambda: None,
        connect: Callable[[str, int], socket.socket] | None = None,
        resolve: Callable[[str], list[str]] = _resolve,
    ) -> None:
        self._local_world_ports: frozenset[int] = frozenset(
            int(p)
            for p in (allow_local_world_ports or ())
            if isinstance(p, int) and 1 <= p <= 65535
        )
        self._agent_uid: int | None = agent_uid
        self._harness_uid: int = (
            os.getuid() if harness_uid is None else int(harness_uid)
        )
        self._listener_uid: Callable[[int], int | None] | None = (
            procfs_loopback_listener_uid
            if listener_uid is _DEFAULT_LISTENER_UID
            else listener_uid
        )
        self._running = running
        self._used = used
        self._connect = connect
        super().__init__(
            sites,
            log,
            routes=routes,
            host_overrides=host_overrides,
            host_aliases=host_aliases,
            read_only_writes=read_only_writes,
            fetch_guard_active=fetch_guard_active,
            resolve=resolve,
            site_tls=site_tls,
        )

    def _route_for(self, host: str) -> tuple[int, str] | None:
        normalized = _normalize_host(host)
        with self._routes_lock:
            direct = self._routes.get(normalized)
            if direct is not None:
                return direct
            aliased = self.host_aliases.get(normalized)
            if aliased is not None:
                return self._routes.get(aliased)
        return None

    def _can_check_agent_loopback(self) -> bool:
        return (
            self._agent_uid is not None
            and self._listener_uid is not None
            and self._agent_uid != self._harness_uid
        )

    def _allows_agent_loopback_port(self, port: int) -> bool:
        if not self._can_check_agent_loopback():
            return False
        assert self._listener_uid is not None
        with self._routes_lock:
            route_ports = {route_port for route_port, _ in self._routes.values()}
        if port in route_ports:
            return False
        owner_uid = self._listener_uid(port)
        return owner_uid is not None and owner_uid == self._agent_uid

    def allows(self, host: str) -> bool:
        # Read as the sandbox firewall reads each entry, never wider: a host this let through and the firewall
        # dropped would be in no blocked list. Loopback is admitted ONLY for explicit local-world HTTP ports
        # or verified svc-agent-owned listeners (checked again in open()); validated simulated sites, aliases,
        # and host_overrides route locally.
        if self._route_for(host) is not None or self.is_overridden(host):
            return True
        if self.is_aliased(host):
            target = self.resolve_alias(host)
            if self._route_for(target) is not None or self.is_overridden(target):
                return True
            return any(entry_admits(site, target) for site in self.allowed)
        if (
            self._local_world_ports or self._can_check_agent_loopback()
        ) and _normalize_host(host) in LOOPBACK:
            return True
        return any(entry_admits(site, host) for site in self.allowed)

    def should_terminate_tls(self, host: str, port: int) -> bool:
        if not self._running():
            return False
        return super().should_terminate_tls(host, port)

    def on_tls_connect(self, host: str) -> None:
        if self._running() and not _housekeeping(host):
            self._used()

    def allows_connect(self, host: str) -> bool:
        # Without TLS termination, simulated sites are http-only: refuse CONNECT so traffic never leaks.
        if self._route_for(host) is not None:
            if self._running() and not _housekeeping(host):
                self._used()
            return False
        return self.allows(host)

    def stripped_request_headers(self) -> tuple[str, ...]:
        # Strip any client-supplied site key or original-origin headers on every host
        # so they can never spoof or leak externally.
        return (SITE_KEY_HEADER, ORIGINAL_HOST_HEADER, ORIGINAL_SCHEME_HEADER)

    def request_headers(self, host: str) -> dict[str, str]:
        route = self._route_for(host)
        if route is None or not self._running():
            return {}
        return {SITE_KEY_HEADER: route[1]}

    def _open_route(self, host: str, route: tuple[int, str]) -> socket.socket:
        if not self._running():
            raise RefusedAddress(f"{host} is unavailable while the browser is stopped")
        if not _housekeeping(host):
            self._used()
        route_port, _ = route
        return socket.create_connection(
            ("127.0.0.1", route_port), timeout=_CONNECT_SECONDS
        )

    def _open_override(self, host: str) -> socket.socket:
        if not self._running():
            raise RefusedAddress(f"{host} is unavailable while the browser is stopped")
        if not _housekeeping(host):
            self._used()
        norm = _normalize_host(host)
        target = self.host_overrides.get(norm)
        if target is None and norm in self.host_aliases:
            target = self.host_overrides.get(self.host_aliases[norm])
        if target is None:
            raise RefusedAddress(f"{host} has no override target")
        target_host, target_port = target
        return socket.create_connection(
            (target_host, target_port), timeout=_CONNECT_SECONDS
        )

    def _open_non_routed(self, host: str, port: int) -> socket.socket:
        if self._running() and not _housekeeping(host):
            self._used()
        if self._connect is not None:
            return self._connect(host, port)
        addresses = self._resolve(host)
        if not addresses:
            raise OSError(f"{host} resolves to no address")
        if any(_leads_back(address) for address in addresses):
            # A site's name that resolves to loopback/RFC1918/link-local/IMDS must never be reached.
            raise RefusedAddress(
                f"{host} resolves to a private, link-local, or loopback address, outside the test world"
            )
        # Each address in turn, as a direct connection would, all within one time limit.
        deadline = time.monotonic() + _CONNECT_SECONDS
        failed: OSError | None = None
        for address in addresses:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                return socket.create_connection((address, port), timeout=left)
            except OSError as error:
                failed = error
        raise failed or OSError(
            f"{host} could not be reached in {_CONNECT_SECONDS} seconds"
        )

    def open(self, host: str, port: int) -> socket.socket:
        route = self._route_for(host)
        if route is not None:
            return self._open_route(host, route)
        if self.is_overridden(host):
            return self._open_override(host)
        if _normalize_host(host) in LOOPBACK:
            if self._running() and (
                port in self._local_world_ports
                or self._allows_agent_loopback_port(port)
            ):
                self._used()
                return socket.create_connection(
                    (_normalize_host(host), port), timeout=_CONNECT_SECONDS
                )
            raise RefusedAddress(
                f"{host}:{port} is a loopback address, outside the test world"
            )
        return self._open_non_routed(host, port)

    def open_http(self, host: str, port: int) -> tuple[socket.socket, dict[str, str]]:
        # Snapshot the route once so the injected key always pairs with the exact loopback socket it opens.
        route = self._route_for(host)
        if route is not None:
            return self._open_route(host, route), {SITE_KEY_HEADER: route[1]}
        return self.open(host, port), {}

    def refuse(self, host: str, method: str) -> None:
        if _housekeeping(host) or not self._running():
            return
        self._used()
        super().refuse(host, method)


def _write_json(path: Path, value: Any) -> None:
    fresh = path.with_name(path.name + ".new")
    fresh.write_text(json.dumps(value), encoding="utf-8")
    os.replace(fresh, path)


class DevToolsRelay:
    """The browser's DevTools address as the agent is given it: fixed for the world's life, relayed to
    whichever browser runs now. It counts the clients that attach (a websocket to ``/devtools/``) since the
    browser last started, and whether the browser's proxy was asked for anything, in ``state_path``, for the trial
    to say whether the browser was used.

    Chromium names the address it was asked on in the websocket address it hands back, so a client that
    asked here attaches here too.
    """

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self._lock = threading.Lock()
        self._upstream: int | None = None
        self._attached = 0
        self._requested = False
        # The same bounds as the egress proxy beside it: so many clients at once, and a connection idle both ways
        # as long as the longest call the runner allows.
        self._slots = threading.BoundedSemaphore(_max_clients())
        self._idle = _tunnel_seconds()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._closed = False
        self._write()
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def port(self) -> int:
        return self._listener.getsockname()[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def target(self, port: int) -> None:
        """Relay to the browser now listening on ``port``, which knows no client yet."""
        with self._lock:
            self._upstream = port
            self._attached = 0
            self._requested = False
            self._write()

    def release(self) -> None:
        """No browser behind the relay: no client is taken to hold one until the next ``target``. The count in the
        state file stays, for the trial that ended to be read."""
        with self._lock:
            self._upstream = None

    def attached(self) -> bool:
        with self._lock:
            return self._upstream is not None and self._attached > 0

    def running(self) -> bool:
        """Whether a browser is behind the relay now."""
        with self._lock:
            return self._upstream is not None

    def used(self) -> None:
        """The browser now running was asked for something through its proxy: written once, until the next one."""
        with self._lock:
            if self._upstream is None or self._requested:
                return
            self._requested = True
            self._write()

    def close(self) -> None:
        self._closed = True
        # Shut down first: on Linux a listening socket closed while the serving thread waits in accept() goes on
        # listening until that wait ends, and the shutdown is what ends it.
        try:
            self._listener.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._listener.close()
        except OSError:
            pass

    def _write(self) -> None:
        try:
            _write_json(
                self.state_path,
                {"attached": self._attached, "requested": self._requested},
            )
        except OSError:
            logger.warning(
                "browser: its state could not be written to %s", self.state_path
            )

    def _serve(self) -> None:
        while not self._closed:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            if not self._slots.acquire(blocking=False):
                logger.warning(
                    "browser: a DevTools client was turned away, the relay holds as many as it serves"
                )
                client.close()
                continue
            threading.Thread(target=self._held, args=(client,), daemon=True).start()

    def _held(self, client: socket.socket) -> None:
        try:
            self._relay(client)
        finally:
            self._slots.release()

    def _relay(self, client: socket.socket) -> None:
        with self._lock:
            port = self._upstream
        if port is None:
            client.close()
            return
        try:
            client.settimeout(_CLIENT_SECONDS)
            first = client.recv(_PIECE)
        except OSError:
            client.close()
            return
        try:
            upstream = socket.create_connection(
                ("127.0.0.1", port), timeout=_CLIENT_SECONDS
            )
        except OSError:
            logger.warning(
                "browser: the relay could not reach the browser on its DevTools port %s",
                port,
            )
            client.close()
            return
        if first.startswith(b"GET /devtools/"):
            with self._lock:
                if self._upstream == port:
                    self._attached += 1
                    self._write()
        try:
            upstream.sendall(first)
        except OSError:
            client.close()
            upstream.close()
            return
        _pipe(client, upstream, self._idle)


def _pipe(client: socket.socket, upstream: socket.socket, idle: float) -> None:
    """Carry bytes both ways until either side closes, or neither sends for ``idle`` seconds."""
    sockets = [client, upstream]
    try:
        while True:
            ready, _, _ = select.select(sockets, [], [], idle)
            if not ready:
                return
            for one in ready:
                data = one.recv(_PIECE)
                if not data:
                    return
                (upstream if one is client else client).sendall(data)
    except (OSError, ValueError):
        return
    finally:
        for one in sockets:
            try:
                one.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            one.close()


class _BrowserStateTracker:
    """Tracks whether the currently running browser was attached to or asked for any site,
    writing ``{"attached": N, "requested": bool}`` atomically to ``state_path`` for ``browser_notices``."""

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self._lock = threading.Lock()
        self._running = False
        self._attached = 0
        self._requested = False
        self._write()

    def mark_started(self) -> None:
        with self._lock:
            self._running = True
            self._attached = 0
            self._requested = False
            self._write()

    def mark_stopped(self) -> None:
        with self._lock:
            self._running = False

    def running(self) -> bool:
        with self._lock:
            return self._running

    def attached(self) -> bool:
        with self._lock:
            return self._running and self._attached > 0

    def on_attach(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._attached += 1
            self._write()

    def used(self) -> None:
        with self._lock:
            if not self._running or self._requested:
                return
            self._requested = True
            self._write()

    def _write(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            _write_json(
                self.state_path,
                {"attached": self._attached, "requested": self._requested},
            )
        except OSError:
            logger.warning(
                "browser: its state could not be written to %s", self.state_path
            )


def _start_playwright_mcp_sidecar(
    directory: Path,
    cdp_url: str,
    *,
    tmp_dir: Path | None = None,
) -> tuple[subprocess.Popen[Any], str, str] | None:
    """Start a local ``@playwright/mcp`` sidecar pointed at ``cdp_url``.

    Returns ``(proc, mcp_url, target_cdp_url)`` once the sidecar binds its loopback port, or
    ``None`` when disabled, unavailable, or unable to start.
    """
    if not _playwright_mcp_enabled_by_env():
        return None
    cmd = _resolve_playwright_mcp_command()
    if not cmd:
        return None
    port = _pick_playwright_mcp_port()
    target_cdp_url = cdp_url
    argv = [
        *cmd,
        "--port",
        str(port),
        "--host",
        "127.0.0.1",
        "--cdp-endpoint",
        target_cdp_url,
    ]
    sidecar_home = directory / "playwright-mcp-home"
    try:
        sidecar_home.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    sidecar_tmp = tmp_dir if tmp_dir is not None else sidecar_home
    sidecar_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(sidecar_home),
        "TMPDIR": str(sidecar_tmp),
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        PLAYWRIGHT_MCP_OWNER_PID_ENV: str(os.getpid()),
    }
    log_path = directory / "playwright-mcp.log"
    preexec_fn = _linux_pdeathsig_preexec()
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "env": sidecar_env,
        "start_new_session": True,
    }
    if preexec_fn is not None:
        popen_kwargs["preexec_fn"] = preexec_fn
    proc: subprocess.Popen[Any] | None = None
    try:
        with open(log_path, "wb") as log_fh:
            popen_kwargs["stdout"] = log_fh
            proc = _SIDECAR_SPAWNER.call(lambda: subprocess.Popen(argv, **popen_kwargs))
    except OSError as exc:
        logger.warning(
            "browser: playwright-mcp sidecar could not be started (%s): %s",
            argv[0],
            exc,
        )
        return None

    deadline = time.monotonic() + _PLAYWRIGHT_MCP_START_SECONDS
    bound = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                bound = True
                break
        except OSError:
            time.sleep(0.05)

    if bound and proc.poll() is None:
        return proc, f"http://127.0.0.1:{port}/mcp", target_cdp_url

    logger.warning(
        "browser: playwright-mcp sidecar did not bind 127.0.0.1:%s (exit=%s); continuing without it",
        port,
        proc.poll(),
    )
    _terminate_sidecar_process(proc)
    return None


def _cdp_environment(
    cdp_proxy: Any,
    first_page: str | None = None,
    mcp_url: str | None = None,
    *,
    downloads_dir: Path | str | None = None,
    adopted_shim: Any | None = None,
) -> dict[str, str]:
    """Build the agent environment exposing an authenticated loopback ``CdpProxy``."""
    cdp_url = cdp_proxy.authed_http_url
    env: dict[str, str] = {
        BROWSER_CDP_URL_ENV: cdp_url,
        "BROWSER_USE_CDP_URL": cdp_url,
        "CDP_URL": cdp_url,
    }
    if downloads_dir is not None:
        env["ALK_BROWSER_DOWNLOADS"] = str(downloads_dir)
    if first_page:
        env["BROWSER_FIRST_PAGE"] = first_page
    if mcp_url:
        env[PLAYWRIGHT_MCP_URL_ENV] = mcp_url
    if adopted_shim is not None:
        env.update(adopted_shim.environment())
    return env


class KitBrowser:
    """One world's browser, its ``BrowserProxy`` and its authenticated ``CdpProxy`` over
    ``--remote-debugging-pipe``. ``start`` runs a new browser on an empty profile; ``ALK_BROWSER_CDP_URL``
    stays fixed for the world's life."""

    def __init__(
        self,
        *,
        binary: str,
        sites: Iterable[str],
        log: ActionLog | None,
        directory: Path,
        state_path: Path,
        launch: Callable[[list[str], Path, dict[str, str], Path], Any] | None = None,
        stop: Callable[[Any], None] | None = None,
        routes: Mapping[str, tuple[int, str]] | None = None,
        host_overrides: Mapping[str, str] | None = None,
        host_aliases: Mapping[str, str] | str | None = None,
        read_only_writes: bool = False,
        fetch_guard_active: bool = False,
        allow_local_world_ports: Iterable[int] | None = None,
        width: int = 1280,
        height: int = 800,
        storage_state_path: str | None = None,
        first_page: str | None = None,
        uid: int | None = None,
        gid: int | None = None,
        prepare: Callable[[Path], None] = lambda path: None,
        connect: Callable[[str, int], socket.socket] | None = None,
        retain_log: Callable[[Path], None] | None = None,
        enable_adopted_shim: bool | None = None,
        site_tls: SiteTls | None = None,
        listener_uid: Callable[[int], int | None] | None = _DEFAULT_LISTENER_UID,
        determinism: DeterminismConfig | None = None,
    ) -> None:
        from .browser_door import CdpProxy

        self.binary = binary
        self.directory = directory
        self._log = log
        self._width = width
        self._height = height
        self._host_overrides = dict(host_overrides or {})
        self._storage_state_path = storage_state_path
        self._first_page = first_page
        self._uid = uid
        self._gid = gid
        self._determinism: DeterminismConfig | None = determinism
        self._live_web_policy: Any = None
        self._fetch_guard_active: bool = bool(fetch_guard_active)
        self._site_tls: SiteTls = site_tls if site_tls is not None else SiteTls.create()
        self._tracker = _BrowserStateTracker(state_path)
        self.cdp_proxy = CdpProxy(
            transport=None,
            action_log=log,
            on_attach=self._tracker.on_attach,
            log_allowed_actions=False,
        )
        self.cdp_proxy.start()
        try:
            self.proxy = BrowserProxy(
                sites,
                log,
                routes=routes,
                host_overrides=self._host_overrides,
                host_aliases=host_aliases,
                read_only_writes=read_only_writes,
                fetch_guard_active=self._fetch_guard_active,
                allow_local_world_ports=allow_local_world_ports,
                agent_uid=uid,
                listener_uid=listener_uid,
                site_tls=self._site_tls,
                running=self._tracker.running,
                used=self._tracker.used,
                connect=connect,
            )
        except BaseException:
            self.cdp_proxy.close()
            raise
        self._launch = launch
        self._stop = stop
        self._prepare = prepare
        self._retain_log = retain_log
        self._enable_adopted_shim = (
            shim_enabled_by_env()
            if enable_adopted_shim is None
            else bool(enable_adopted_shim)
        )
        self._handle: Any = None
        self._session: Any = None
        self._temporary: Path | None = None
        self._recorder: Any = None
        self._adopted_shim: AdoptedBrowserShim | None = None
        self._adopted_observer: AdoptedBrowserObserver | None = None
        self._playwright_mcp_proc: subprocess.Popen[Any] | None = None
        self._playwright_mcp_url: str | None = None
        self._playwright_mcp_cdp_url: str | None = None

    @property
    def site_tls(self) -> SiteTls:
        return self._site_tls

    @property
    def spki_pin(self) -> str:
        return self._site_tls.spki_pin

    @property
    def browser_session(self) -> Any:
        return self._session

    @property
    def determinism(self) -> DeterminismConfig | None:
        return self._determinism

    @property
    def fetch_guard_active(self) -> bool:
        return bool(self.proxy.fetch_guard_active)

    @fetch_guard_active.setter
    def fetch_guard_active(self, value: bool) -> None:
        self.set_fetch_guard_active(value)

    def set_fetch_guard_active(self, active: bool) -> None:
        """Update whether the browser-side CDP Fetch guard is actively enforcing read-only writes."""
        flag = bool(active)
        self._fetch_guard_active = flag
        self.proxy.fetch_guard_active = flag

    def arm_live_web_guard(self, policy: Any) -> None:
        """Arm the live-web CDP Fetch guard on the running browser session and mark the proxy."""
        self._live_web_policy = policy
        if self._session is not None:
            self._session.arm_live_web_guard(policy)
        self.set_fetch_guard_active(True)

    def _sync_fetch_guard_state(self, session: Any | None) -> None:
        session_guarded = (
            session is not None
            and getattr(session, "_live_web_policy", None) is not None
        )
        if session_guarded:
            self.set_fetch_guard_active(True)
        else:
            self.proxy.fetch_guard_active = self._fetch_guard_active

    @property
    def adopted_shim(self) -> AdoptedBrowserShim | None:
        return self._adopted_shim

    @property
    def adopted_observer(self) -> AdoptedBrowserObserver | None:
        return self._adopted_observer

    @property
    def playwright_mcp_url(self) -> str | None:
        return self._playwright_mcp_url

    @property
    def cdp_url(self) -> str:
        return self.cdp_proxy.authed_http_url

    def set_recorder(self, recorder: Any | None) -> None:
        """Bind a ``VisualRecorder`` to both the managed session and the adopted-browser observer."""
        self._recorder = recorder
        if self._session is not None:
            self._session.set_recorder(recorder)
        if self._adopted_observer is not None:
            self._adopted_observer.set_recorder(recorder)

    def _on_adopted_launch(self, _status: dict[str, Any]) -> None:
        self._tracker.on_attach()
        self._tracker.used()

    def _prepare_adopted_shim(self) -> None:
        if not self._enable_adopted_shim:
            return
        status_file = (
            self._temporary / "adopted-browser-status.json"
            if self._temporary is not None
            else self.directory / ".adopted-shim" / "status" / "adopted.json"
        )
        shim = AdoptedBrowserShim(
            self.directory / ".adopted-shim",
            real_binary=self.binary,
            proxy_url=self.proxy.url,
            status_file=status_file,
            spki_pin=self.spki_pin,
        )
        shim.prepare()
        observer = AdoptedBrowserObserver(
            shim,
            on_launch=self._on_adopted_launch,
            recorder=self._recorder,
        )
        observer.start()
        self._adopted_shim = shim
        self._adopted_observer = observer

    def _start_playwright_mcp_sidecar(self) -> None:
        if self._session is None or not _playwright_mcp_enabled_by_env():
            return
        if self._playwright_mcp_proc is not None:
            self._stop_playwright_mcp_sidecar()
        started = _start_playwright_mcp_sidecar(
            self.directory,
            self.cdp_url,
            tmp_dir=self._temporary,
        )
        if started is not None:
            (
                self._playwright_mcp_proc,
                self._playwright_mcp_url,
                self._playwright_mcp_cdp_url,
            ) = started

    def ensure_playwright_mcp_sidecar(self) -> None:
        """Ensure ``playwright-mcp`` is running and pointed at the current ``self.cdp_url``,
        restarting it whenever ``cdp_url`` changes or the child has exited."""
        if self._session is None or not _playwright_mcp_enabled_by_env():
            return
        current_cdp = self.cdp_url
        proc = self._playwright_mcp_proc
        if (
            proc is not None
            and proc.poll() is None
            and self._playwright_mcp_cdp_url == current_cdp
        ):
            return
        self._stop_playwright_mcp_sidecar()
        self._start_playwright_mcp_sidecar()

    def _stop_playwright_mcp_sidecar(self) -> None:
        proc, self._playwright_mcp_proc = self._playwright_mcp_proc, None
        self._playwright_mcp_url = None
        self._playwright_mcp_cdp_url = None
        _terminate_sidecar_process(proc)

    def environment(self) -> dict[str, str]:
        return _cdp_environment(
            self.cdp_proxy,
            self._first_page,
            self._playwright_mcp_url,
            downloads_dir=(
                self._session.downloads_dir if self._session is not None else None
            ),
            adopted_shim=self._adopted_shim,
        )

    def set_routes(
        self,
        routes: Mapping[str, tuple[int, str]] | None,
        *,
        host_aliases: Mapping[str, str] | str | None = None,
    ) -> None:
        """Update simulated-site routes (and optional host aliases) on this browser's proxy."""
        self.proxy.set_routes(routes, host_aliases=host_aliases)

    def metadata(self) -> dict[str, str]:
        return {"state": "started", "state_path": str(self._tracker.state_path)}

    def start(self) -> None:
        """Stop any browser running now and start a new one that remembers nothing: a new, empty profile folder,
        whether or not the last one could be removed."""
        from .browser_door import BrowserSession

        self.stop()
        if self.directory.exists():
            try:
                shutil.rmtree(self.directory)
            except OSError:
                logger.warning(
                    "browser: the last profile under %s could not be removed",
                    self.directory,
                )
        profile = self.directory / f"p{uuid.uuid4().hex[:8]}"
        profile.mkdir(parents=True)
        # Under per-user isolation the harness's umask keeps this folder to itself, yet the browser runs as the
        # agent's user and opens its profile by a path through it: it lets others pass through, not list it.
        self.directory.chmod(0o711)
        self._temporary = _browser_temporary_folder()
        self._prepare(profile)
        self._prepare(self._temporary)
        log_path = self.directory / "browser.log"

        if self._launch is not None:
            # Dependency-injected test spy seam (no live Chromium process).
            argv = chromium_arguments(
                self.binary,
                profile=profile,
                proxy_url=self.proxy.url,
                spki_pin=self.spki_pin,
            )
            self._handle = self._launch(
                argv,
                profile,
                browser_environment(home=profile, temporary=self._temporary),
                log_path,
            )
            running = getattr(self._handle, "is_running", None)
            if callable(running) and not running():
                code = _exit_code(self._handle)
                self.stop()
                self._retain_failure_log(log_path)
                said = _log_tail(log_path)
                what = "the browser exited before it opened its DevTools pipe" + (
                    f" (exit code {code})" if code is not None else ""
                )
                raise RuntimeError(f"{what}: {said}" if said else what)
            self._tracker.mark_started()
            self._prepare_adopted_shim()
            return

        # Production & live Chromium path: private --remote-debugging-pipe + CdpProxy.
        session_kwargs: dict[str, Any] = {
            "headless": True,
            "width": self._width,
            "height": self._height,
            "proxy_url": self.proxy.url,
            "host_overrides": self._host_overrides,
            "storage_state_path": self._storage_state_path,
            "action_log": self._log,
            "chromium_path": self.binary,
            "uid": self._uid,
            "gid": self._gid,
            "profile_dir": profile,
            "temp_dir": self._temporary,
            "log_path": log_path,
            "external_proxy": self.cdp_proxy,
            "start_timeout": _START_SECONDS,
        }
        try:
            sig = inspect.signature(BrowserSession.__init__)
            if "spki_pin" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                session_kwargs["spki_pin"] = self.spki_pin
        except (TypeError, ValueError):
            pass
        session = BrowserSession(self.directory, **session_kwargs)
        try:
            session.start()
            if self._live_web_policy is not None:
                session.arm_live_web_guard(self._live_web_policy)
            if self._determinism is not None:
                session.arm_determinism(self._determinism)
            self._sync_fetch_guard_state(session)
        except BaseException as exc:
            session.close()
            self.stop()
            self._retain_failure_log(log_path)
            said = _log_tail(log_path)
            if isinstance(exc, (RuntimeError, TimeoutError)):
                raise RuntimeError(f"{exc}: {said}" if said else str(exc)) from exc
            raise
        self._session = session
        if self._recorder is not None:
            session.set_recorder(self._recorder)
        self._tracker.mark_started()
        self._prepare_adopted_shim()
        self._start_playwright_mcp_sidecar()

    def _retain_failure_log(self, log_path: Path) -> None:
        if self._retain_log is not None:
            try:
                self._retain_log(log_path)
            except Exception:  # noqa: BLE001
                logger.warning("browser: its output could not be kept", exc_info=True)

    def reset(self) -> None:
        """Reset live browser surface and clear browser proxy logs between scenarios."""
        if self._session is not None:
            self._session.reset()
            if self._live_web_policy is not None:
                self._session.arm_live_web_guard(self._live_web_policy)
            if self._determinism is not None:
                self._session.arm_determinism(self._determinism)
            self._sync_fetch_guard_state(self._session)
        if self._adopted_shim is not None:
            self._adopted_shim.clear_status()
        self.proxy.clear_requests_log()
        self.ensure_playwright_mcp_sidecar()

    def stop(self) -> None:
        """Stop the browser. From here no refusal is the agent's until the next browser has started."""
        self._stop_playwright_mcp_sidecar()
        self._tracker.mark_stopped()
        self.cdp_proxy.release()
        observer, self._adopted_observer = self._adopted_observer, None
        self._adopted_shim = None
        if observer is not None:
            observer.stop()
        session, self._session = self._session, None
        handle, self._handle = self._handle, None
        try:
            if session is not None:
                session.close()
            if handle is not None and self._stop is not None:
                self._stop(handle)
        finally:
            temporary, self._temporary = self._temporary, None
            if temporary is not None:
                try:
                    shutil.rmtree(temporary)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning(
                        "browser: its temporary folder %s could not be removed",
                        temporary,
                    )

    def close(self) -> None:
        try:
            self.stop()
        finally:
            try:
                self.cdp_proxy.close()
            finally:
                self.proxy.close()


def _exit_code(handle: Any) -> int | None:
    popen = getattr(handle, "popen", None)
    code = popen.poll() if popen is not None else None
    return code if isinstance(code, int) else None


def _first_line(path: Path) -> str:
    """The first line of a file the browser's own user can write: a regular file only, never followed through a
    link, never waited on, read for a bounded size."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        raw = os.read(fd, 256)
    except OSError:
        return ""
    finally:
        os.close(fd)
    return raw.decode("utf-8", errors="replace").split("\n", 1)[0].strip()


def _log_tail(path: Path) -> str:
    """The end of the browser's output, which its own user can write: a regular file only, never followed through a
    link, read for a bounded size, and cleaned as the kit cleans what it sends."""
    from .outbound import redact_outbound_text

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return ""
        offset = max(0, info.st_size - _FAILURE_TAIL)
        os.lseek(fd, offset, os.SEEK_SET)
        raw = os.read(fd, _FAILURE_TAIL)
    except OSError:
        return ""
    finally:
        os.close(fd)
    if offset:
        raw = raw.partition(b"\n")[2]
    text = " ".join(raw.decode("utf-8", errors="replace").split())
    return "".join(one for one in redact_outbound_text(text) if one.isprintable())


def browser_notices(runtime: Any) -> list[dict[str, Any]]:
    """What a trial says of its world's browser: not started for sites the agent was not read to need, and not
    used when no client attached to it and its proxy was asked for nothing. A state that can't be read is never
    taken for a used browser."""
    browser = (getattr(runtime, "metadata", None) or {}).get("browser")
    if not isinstance(browser, dict):
        return []
    if browser.get("state") == "not_started":
        return [
            {
                "code": BROWSER_NOT_STARTED,
                "message": "This environment has sites for a browser, and the agent was not read as a browser "
                "agent, so no browser was started for it.",
            }
        ]
    if browser.get("state") != "started":
        return []
    state: Any = None
    path = Path(str(browser.get("state_path") or ""))
    try:
        if path.is_file():
            with open(path, "rb") as handle:
                state = json.loads(handle.read(4096))
    except (OSError, ValueError):
        state = None
    state = state if isinstance(state, dict) else {}
    attached = state.get("attached", 0)
    if (isinstance(attached, int) and attached > 0) or state.get("requested") is True:
        return []
    return [
        {
            "code": BROWSER_NOT_USED,
            "message": "The environment's browser was not used in this trial: no client attached to it, and it was "
            "asked for no site. An agent "
            f"drives it by attaching to the address in {BROWSER_CDP_URL_ENV}. A browser the agent starts itself is "
            "bound only by the sandbox's firewall, not by the environment's sites.",
        }
    ]
