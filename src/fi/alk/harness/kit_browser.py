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

import ipaddress
import json
import logging
import os
import select
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from .egress_proxy import (
    _CLIENT_SECONDS,
    _PIECE,
    EgressProxy,
    RefusedAddress,
    _max_clients,
    _tunnel_seconds,
    entry_admits,
)
from .releases import SITE_KEY_HEADER, ReleaseError, validate_site_host
from .world_door import ActionLog

logger = logging.getLogger(__name__)

BROWSER_CDP_URL_ENV = "ALK_BROWSER_CDP_URL"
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


def chromium_arguments(binary: str, *, profile: Path, proxy_url: str) -> list[str]:
    """How the kit starts its browser: headless, on ``profile``, every request through ``proxy_url``."""
    housekeeping = f"http://{HOUSEKEEPING_HOST}"
    return [
        binary,
        "--headless=new",
        # The image's sandbox has no user namespaces for Chromium's own sandbox (as in its certification).
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        f"--user-data-dir={profile}",
        "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=0",
        f"--proxy-server={proxy_url}",
        # Chromium sends loopback around its proxy unless told otherwise.
        "--proxy-bypass-list=<-loopback>",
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


def _validate_routes(
    routes: Mapping[str, tuple[int, str]] | None,
) -> dict[str, tuple[int, str]]:
    """Validate simulated-site proxy routes: reserved-TLD host -> (loopback port, ASCII site key)."""
    if not routes:
        return {}
    validated: dict[str, tuple[int, str]] = {}
    for raw_host, target in routes.items():
        try:
            host = validate_site_host(raw_host)
        except ReleaseError as exc:
            raise ValueError(str(exc)) from exc
        if not isinstance(target, tuple) or len(target) != 2:
            raise ValueError(
                f"simulated site route for {host!r} must be a (port, site_key) tuple"
            )
        port, site_key = target
        if (
            not isinstance(port, int)
            or isinstance(port, bool)
            or not 1 <= port <= 65535
        ):
            raise ValueError(
                f"simulated site route for {host!r} has invalid port {port!r}"
            )
        if (
            not isinstance(site_key, str)
            or not site_key
            or any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in site_key)
        ):
            raise ValueError(f"simulated site route for {host!r} has invalid site key")
        existing = validated.get(host)
        if existing is not None and existing != (port, site_key):
            raise ValueError(f"conflicting simulated site routes for {host!r}")
        validated[host] = (port, site_key)
    return validated


def _leads_back(address: str) -> bool:
    found = ipaddress.ip_address(address.split("%", 1)[0])
    # An IPv4 address written as IPv6 is read as the IPv4 one, whatever the Python release says of it.
    mapped = getattr(found, "ipv4_mapped", None)
    found = mapped if mapped is not None else found
    return found.is_loopback or found.is_unspecified


class BrowserProxy(EgressProxy):
    """The browser's own refusing proxy: the environment's sites, never loopback, and nothing else.

    A refusal is logged as the agent's ``egress_blocked`` attempt, marked ``via: browser``, while a browser runs,
    whether or not its client attached through the relay: with no client the browser asks only for the housekeeping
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
        running: Callable[[], bool] = lambda: True,
        used: Callable[[], None] = lambda: None,
        connect: Callable[[str, int], socket.socket] | None = None,
        resolve: Callable[[str], list[str]] = _resolve,
    ) -> None:
        self._routes: dict[str, tuple[int, str]] = _validate_routes(routes)
        self._running = running
        self._used = used
        self._connect = connect
        self._resolve = resolve
        super().__init__(sites, log)

    def set_routes(self, routes: Mapping[str, tuple[int, str]] | None) -> None:
        """Atomically validate and replace simulated-site routes (e.g. after per-lease SITE_KEY rotation)."""
        self._routes = _validate_routes(routes)

    def _route_for(self, host: str) -> tuple[int, str] | None:
        return self._routes.get(_normalize_host(host))

    def allows(self, host: str) -> bool:
        # Read as the sandbox firewall reads each entry, never wider: a host this let through and the firewall
        # dropped would be in no blocked list. Loopback is never a site; validated simulated sites route locally.
        return self._route_for(host) is not None or any(
            entry_admits(site, host) for site in self.allowed
        )

    def allows_connect(self, host: str) -> bool:
        # Simulated sites are http-only in v1; refuse CONNECT tunnels so traffic never leaks to DNS or TLS.
        if self._route_for(host) is not None:
            if self._running() and not _housekeeping(host):
                self._used()
            return False
        return self.allows(host)

    def stripped_request_headers(self) -> tuple[str, ...]:
        # Strip any client-supplied site key on every host so it can never spoof or leak externally.
        return (SITE_KEY_HEADER,)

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

    def _open_non_routed(self, host: str, port: int) -> socket.socket:
        if self._running() and not _housekeeping(host):
            self._used()
        if self._connect is not None:
            return self._connect(host, port)
        addresses = self._resolve(host)
        if not addresses:
            raise OSError(f"{host} resolves to no address")
        if any(_leads_back(address) for address in addresses):
            # A site's name that leads back to this machine would reach the world itself, whichever address is used.
            raise RefusedAddress(
                f"{host} resolves to a loopback address, outside the test world"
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
        return self._open_non_routed(host, port)

    def open_http(self, host: str, port: int) -> tuple[socket.socket, dict[str, str]]:
        # Snapshot the route once so the injected key always pairs with the exact loopback socket it opens.
        route = self._route_for(host)
        if route is not None:
            return self._open_route(host, route), {SITE_KEY_HEADER: route[1]}
        return self._open_non_routed(host, port), {}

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


class KitBrowser:
    """One world's browser, its proxy and its DevTools relay. ``start`` runs a new browser on an empty profile;
    the relay's address stays the same."""

    def __init__(
        self,
        *,
        binary: str,
        sites: Iterable[str],
        log: ActionLog | None,
        directory: Path,
        state_path: Path,
        launch: Callable[[list[str], Path, dict[str, str], Path], Any],
        stop: Callable[[Any], None],
        routes: Mapping[str, tuple[int, str]] | None = None,
        prepare: Callable[[Path], None] = lambda path: None,
        connect: Callable[[str, int], socket.socket] | None = None,
        retain_log: Callable[[Path], None] | None = None,
        recorder: Any = None,
    ) -> None:
        self.binary = binary
        self.log = log
        # The kit's own client to the browser: what the agent did there, kept as the world's record.
        self.recorder = recorder
        self.directory = directory
        self.relay = DevToolsRelay(state_path)
        try:
            self.proxy = BrowserProxy(
                sites,
                log,
                routes=routes,
                running=self.relay.running,
                used=self.relay.used,
                connect=connect,
            )
        except BaseException:
            self.relay.close()
            raise
        self._launch = launch
        self._stop = stop
        self._prepare = prepare
        self._retain_log = retain_log
        self._handle: Any = None
        self._temporary: Path | None = None

    def environment(self) -> dict[str, str]:
        return {BROWSER_CDP_URL_ENV: self.relay.url}

    def set_routes(self, routes: Mapping[str, tuple[int, str]] | None) -> None:
        """Update simulated-site routes on this browser's proxy (never exposing SITE_KEY in env)."""
        self.proxy.set_routes(routes)

    def metadata(self) -> dict[str, str]:
        found = {"state": "started", "state_path": str(self.relay.state_path)}
        if self.recorder is not None:
            found["record_path"] = str(self.recorder.record_path)
        if isinstance(getattr(self.log, "path", None), Path):
            # A world with no door keeps the browser's refusals in a kit-owned file.
            found["blocked_log_path"] = str(self.log.path)
        return found

    def start(self) -> None:
        """Stop any browser running now and start a new one that remembers nothing: a new, empty profile folder,
        whether or not the last one could be removed."""
        self.stop()
        reset = getattr(self.log, "reset", None)
        if callable(reset):
            # A new trial: the last one's refusals are not this one's.
            reset()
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
        argv = chromium_arguments(
            self.binary, profile=profile, proxy_url=self.proxy.url
        )
        self._handle = self._launch(
            argv,
            profile,
            browser_environment(home=profile, temporary=self._temporary),
            self.directory / "browser.log",
        )
        port = self._devtools_port(profile)
        if self.recorder is not None:
            # Before the relay lets the agent in, so every tab it opens is watched from its first page.
            self.recorder.attach(port)
        self.relay.target(port)

    def stop(self) -> None:
        """Stop the browser. From here no refusal is the agent's until the next browser has started."""
        self.relay.release()
        if self.recorder is not None:
            self.recorder.detach()
        handle, self._handle = self._handle, None
        try:
            if handle is not None:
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
                if self.recorder is not None:
                    self.recorder.close()
            finally:
                try:
                    self.relay.close()
                finally:
                    self.proxy.close()

    def _devtools_port(self, profile: Path) -> int:
        """The port Chromium chose, from the file it writes in its profile once its DevTools port is open. A browser
        that exits first, or never opens it, is stopped; its output is kept and the end of it quoted."""
        written = profile / "DevToolsActivePort"
        deadline = time.monotonic() + _START_SECONDS
        exited = False
        while time.monotonic() < deadline:
            first = _first_line(written)
            if first.isdigit():
                return int(first)
            running = getattr(self._handle, "is_running", None)
            if callable(running) and not running():
                exited = True
                break
            time.sleep(_START_POLL_SECONDS)
        code = _exit_code(self._handle)
        self.stop()
        log_path = self.directory / "browser.log"
        if self._retain_log is not None:
            try:
                self._retain_log(log_path)
            except Exception:  # noqa: BLE001 - the start failure is reported whatever becomes of its log
                logger.warning("browser: its output could not be kept", exc_info=True)
        said = _log_tail(log_path)
        if exited:
            what = "the browser exited before it opened its DevTools port" + (
                f" (exit code {code})" if code is not None else ""
            )
        else:
            what = f"the browser did not open its DevTools port within {_START_SECONDS:.0f} seconds"
        raise RuntimeError(f"{what}: {said}" if said else what)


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


def browser_used(state_path: Any) -> bool:
    """Whether the world's browser was used since it last started: a client attached through the relay, or its proxy
    was asked for anything. A state that can't be read is never taken for a used browser."""
    path = Path(str(state_path or ""))
    try:
        if not path.is_file():
            return False
        with open(path, "rb") as handle:
            state = json.loads(handle.read(4096))
    except (OSError, ValueError):
        return False
    if not isinstance(state, dict):
        return False
    attached = state.get("attached", 0)
    return (
        isinstance(attached, int) and not isinstance(attached, bool) and attached > 0
    ) or state.get("requested") is True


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
    if browser_used(browser.get("state_path")):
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
