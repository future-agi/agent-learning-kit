"""The proxy in front of the agent under test in a controlled run.

A call to a host outside the test world is refused and logged as the agent's `egress_blocked` attempt. The proxy is
cooperative (`HTTP(S)_PROXY`): a client that ignores it goes direct, and the sandbox firewall is the boundary."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import select
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .web_hosts import (
    BROWSER_INTERNAL_TELEMETRY_HOSTS,
)
from .world_door import AGENT, ActionLog, Executed, ToolCall, WorldDoor

if TYPE_CHECKING:
    from .site_tls import SiteTls

REFUSAL_CODE = "egress_blocked"
WRITE_BLOCKED_CODE = "write_blocked"
SITE_HOST_ALIASES_ENV = "ALK_SITE_HOST_ALIASES"
LOOPBACK = ("localhost", "127.0.0.1", "::1")
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
# How long a client may go silent while sending a request before its connection is dropped, unless
# `ALK_EGRESS_CLIENT_TIMEOUT_SECONDS` says otherwise.
_CLIENT_SECONDS = 30.0
# Connections served at once for each CPU the sandbox has, unless `ALK_EGRESS_MAX_CLIENTS` says otherwise.
_CLIENTS_PER_CPU = 32
_PIECE = 65536
# Bounded HTTP/1.1 keep-alive limits inside TLS-terminated simulated-site tunnels.
KEEPALIVE_IDLE_TIMEOUT_S = 15.0
KEEPALIVE_MAX_REQUESTS = 100
_MAX_HEADER_BYTES = 65536
# Request headers that describe the client's hop to this proxy, never forwarded to the host. `host` is rewritten
# from the request URL, so the host that was checked is the host that is asked.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "proxy-connection",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "proxy-authenticate",
        "proxy-authorization",
        "host",
    }
)
_RESPONSE_HOP_BY_HOP = _HOP_BY_HOP - {"host"}
# What marks where a request body ends: a `connection` header cannot list these away.
_FRAMING = frozenset({"content-length", "transfer-encoding"})


def no_proxy_entry(domain: str) -> str:
    """One allowed destination as `NO_PROXY` reads it: `*.hf.co` is `.hf.co`."""
    entry = domain.strip().lower()
    return entry[1:] if entry.startswith("*.") else entry


def no_proxy(allowed: Iterable[str], hosts: Iterable[str] = ()) -> str:
    """`NO_PROXY` for a controlled run: loopback, the environment's own hosts and every allowed domain."""
    entries = [
        *LOOPBACK,
        *(host.strip().lower() for host in hosts),
        *(no_proxy_entry(one) for one in allowed),
    ]
    return ",".join(dict.fromkeys(one for one in entries if one))


def host_allowed(host: str, allowed: Iterable[str]) -> bool:
    """Whether a host is one the run allows, matched the way clients read `NO_PROXY`."""
    host = host.strip().strip("[]").lower().rstrip(".")
    for entry in (*LOOPBACK, *allowed):
        name = no_proxy_entry(entry).lstrip(".")
        if name and (host == name or host.endswith("." + name)):
            return True
    return False


def entry_admits(entry: str, host: str) -> bool:
    """Whether one allowed-host entry admits a host, read as the sandbox firewall reads it: `example.com` is
    that host only; `*.example.com` is every host under it, at any depth, not `example.com` itself."""
    host = host.strip().strip("[]").lower().rstrip(".")
    entry = entry.strip().lower().rstrip(".")
    if entry.startswith("*."):
        return (
            bool(entry[2:]) and host.endswith(entry[1:]) and len(host) > len(entry) - 1
        )
    return bool(entry) and host == entry


def _normalize_alias_host(raw: Any, *, label: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"invalid host_aliases {label}: {raw!r}")
    host = raw.strip().lower().rstrip(".")
    if (
        not host
        or host.startswith("*.")
        or "://" in host
        or "/" in host
        or ":" in host
        or any(ch.isspace() for ch in host)
    ):
        raise ValueError(f"invalid host_aliases {label}: {raw!r}")
    return host


def parse_host_aliases(
    raw: Mapping[str, str] | str | None = None,
    *,
    include_env: bool = False,
) -> dict[str, str]:
    """Parse and validate a ``{external_host: simulated_site_host}`` alias map.

    Accepts a mapping or a string (JSON object or comma/semicolon-separated ``src=dst`` pairs).
    When ``include_env=True``, reads ``ALK_SITE_HOST_ALIASES`` first and merges ``raw`` on top.
    """
    aliases: dict[str, str] = {}

    def _ingest_text(text: str) -> None:
        stripped = text.strip()
        if not stripped:
            return
        if stripped.startswith("{"):
            try:
                loaded = json.loads(stripped)
            except ValueError as exc:
                raise ValueError(f"invalid host_aliases JSON: {exc}") from exc
            if not isinstance(loaded, Mapping):
                raise ValueError(
                    "host_aliases JSON must be an object mapping host to target host"
                )
            for k, v in loaded.items():
                aliases[_normalize_alias_host(k, label="key")] = _normalize_alias_host(
                    v, label="target"
                )
            return
        for item in re.split(r"[,;]+", stripped):
            part = item.strip()
            if not part:
                continue
            if "=" not in part:
                raise ValueError(
                    f"invalid host_aliases entry (expected host=target): {part!r}"
                )
            k, v = part.split("=", 1)
            aliases[_normalize_alias_host(k, label="key")] = _normalize_alias_host(
                v, label="target"
            )

    if include_env:
        env_raw = os.environ.get(SITE_HOST_ALIASES_ENV, "")
        if env_raw.strip():
            _ingest_text(env_raw)

    if raw is None:
        return aliases
    if isinstance(raw, str):
        _ingest_text(raw)
        return aliases
    if isinstance(raw, Mapping):
        for k, v in raw.items():
            aliases[_normalize_alias_host(k, label="key")] = _normalize_alias_host(
                v, label="target"
            )
        return aliases
    raise ValueError(
        f"host_aliases must be a mapping or string, got {type(raw).__name__}"
    )


class _Refused:
    """Neither runs nor knows an actor: the proxy only ever refuses through the door."""

    def run(self, call: ToolCall) -> Executed:  # pragma: no cover - never called
        return Executed(403, error="outside the test world")

    def actor(
        self, actor_id: str
    ) -> Mapping[str, Any] | None:  # pragma: no cover - never called
        return None


def _setting(name: str, default: float) -> float:
    """A positive number from the environment variable `name`, or `default` when it is unset."""
    configured = os.environ.get(name, "").strip()
    if not configured:
        return default
    try:
        value = float(configured)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise ValueError(f"{name} must be a positive number, not {configured!r}")
    return value


def _tunnel_seconds() -> float:
    """How long a tunnel or relay may sit idle: as long as the longest call the runner allows, a voice call or one
    chat turn, since an agent's connection may wait that long; or `ALK_EGRESS_TUNNEL_IDLE_SECONDS`."""
    from .call_runner import _DEFAULT_CALL_TIMEOUT_SECONDS
    from .chat_call_runner import _chat_target_timeout_seconds

    longest = max(_DEFAULT_CALL_TIMEOUT_SECONDS, _chat_target_timeout_seconds())
    return _setting("ALK_EGRESS_TUNNEL_IDLE_SECONDS", longest)


def _max_clients() -> int:
    """Connections served at once: `_CLIENTS_PER_CPU` for each CPU of the sandbox's quota, or of the machine when it
    sets none."""
    from .process_runtime import _cgroup_cpu_quota

    cpus = _cgroup_cpu_quota() or os.cpu_count() or 1
    return max(1, int(_setting("ALK_EGRESS_MAX_CLIENTS", cpus * _CLIENTS_PER_CPU)))


_FORBIDDEN_IPV4_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),  # "this network" / unspecified
    ipaddress.ip_network("10.0.0.0/8"),  # RFC1918
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT (RFC6598)
    ipaddress.ip_network("169.254.0.0/16"),  # link-local & cloud IMDS (169.254.169.254)
    ipaddress.ip_network("172.16.0.0/12"),  # RFC1918
    ipaddress.ip_network("192.0.0.0/24"),  # IETF protocol assignments (RFC6890)
    ipaddress.ip_network("192.168.0.0/16"),  # RFC1918
    ipaddress.ip_network("198.18.0.0/15"),  # benchmarking (RFC2544)
    ipaddress.ip_network("224.0.0.0/4"),  # multicast
    ipaddress.ip_network("240.0.0.0/4"),  # reserved / broadcast
)
_FORBIDDEN_IPV6_NETS = (
    ipaddress.ip_network("::/96"),  # unspecified & deprecated IPv4-compatible (::127.0.0.1, ::a9fe:a9fe)
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64 well-known prefix (RFC6052)
    ipaddress.ip_network("64:ff9b:1::/48"),  # local-use NAT64 prefix (RFC8215)
    ipaddress.ip_network("100::/64"),  # discard-only (RFC6666)
    ipaddress.ip_network("2001::/32"),  # Teredo tunneling (RFC4380)
    ipaddress.ip_network("2002::/16"),  # 6to4 (can embed RFC1918/loopback IPv4)
    ipaddress.ip_network("fc00::/7"),  # ULA private
    ipaddress.ip_network("fe80::/10"),  # link-local
    ipaddress.ip_network("fec0::/10"),  # deprecated site-local
    ipaddress.ip_network("ff00::/8"),  # multicast
)
FORBIDDEN_SSRF_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "ip6-localhost",
        "ip6-loopback",
        "localhost6",
        "localhost.localdomain",
        "localhost6.localdomain6",
        "metadata",
        "metadata.goog",
        "metadata.google.internal",
        "metadata.azure.internal",
        "metadata.aws.internal",
        "metadata.tencentyun.com",
        "metadata.packet.net",
        "metadata.platformequinix.com",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
NON_PUBLIC_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)
# Per WHATWG URL Standard §3.5: a host whose last label is a decimal, octal, or 0x-hex
# number is parsed as an IPv4 address (never resolved as a DNS name).
_NUMERIC_IPV4_LABEL_RE = re.compile(
    r"^(?:[0-9]+|0x[0-9a-f]*)$", re.IGNORECASE | re.ASCII
)
_CONNECT_SECONDS = 30.0


def is_numeric_ipv4_host(host: str) -> bool:
    """True when ``host`` ends with a decimal, octal, or ``0x``-hex label (WHATWG URL §3.5)."""
    norm = (host or "").strip().strip("[]").lower().rstrip(".")
    if not norm or ":" in norm:
        return False
    last_label = norm.rsplit(".", 1)[-1]
    return bool(last_label and _NUMERIC_IPV4_LABEL_RE.fullmatch(last_label) is not None)


def is_forbidden_host_name(
    host: str, *, include_non_public_suffixes: bool = True
) -> bool:
    """True when ``host`` is a reserved loopback, internal, or cloud-metadata hostname."""
    norm = (host or "").strip().strip("[]").lower().rstrip(".")
    if not norm:
        return True
    if norm in FORBIDDEN_SSRF_HOSTS:
        return True
    if norm.startswith("metadata."):
        return True
    if include_non_public_suffixes and any(
        norm.endswith(suffix) for suffix in NON_PUBLIC_HOST_SUFFIXES
    ):
        return True
    if norm.endswith(".internal"):
        return True
    dot = norm.find(".")
    while dot != -1:
        if norm[dot + 1 :] in FORBIDDEN_SSRF_HOSTS:
            return True
        dot = norm.find(".", dot + 1)
    return False


def resolve_addresses(host: str) -> list[str]:
    """Resolve every stream IP address of `host`, in resolver order, deduplicated."""
    addresses: list[str] = []
    for *_, place in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
        addr = str(place[0])
        if addr not in addresses:
            addresses.append(addr)
    return addresses


def is_forbidden_ip(address: str, *, allow_loopback: bool = False) -> bool:
    """True when `address` targets loopback (unless allowed), RFC1918/private, CGNAT, link-local/IMDS,
    ULA, unspecified, multicast, reserved, benchmarking, Teredo/6to4, or any IPv4-mapped/compatible IPv6."""
    raw = address.strip().strip("[]").split("%", 1)[0]
    found = ipaddress.ip_address(raw)
    if found.is_loopback:
        return not allow_loopback
    mapped = getattr(found, "ipv4_mapped", None)
    if mapped is not None:
        return is_forbidden_ip(str(mapped), allow_loopback=allow_loopback)
    sixtofour = getattr(found, "sixtofour", None)
    if sixtofour is not None:
        return True
    teredo = getattr(found, "teredo", None)
    if teredo is not None:
        return True
    if isinstance(found, ipaddress.IPv4Address):
        return any(found in net for net in _FORBIDDEN_IPV4_NETS)
    return any(found in net for net in _FORBIDDEN_IPV6_NETS)


def connect_validated(
    host: str,
    port: int,
    *,
    allow_loopback: bool = False,
    resolve: Callable[[str], list[str]] = resolve_addresses,
    timeout: float = _CONNECT_SECONDS,
) -> socket.socket:
    """Resolve `host` once, reject any forbidden IP (DNS-rebinding/SSRF guard), and connect to the validated IP."""
    addresses = resolve(host)
    if not addresses:
        raise OSError(f"{host} resolves to no address")
    for address in addresses:
        if is_forbidden_ip(address, allow_loopback=allow_loopback):
            raise RefusedAddress(
                f"{host} resolves to forbidden address {address}, outside the test world"
            )
    deadline = time.monotonic() + timeout
    failed: OSError | None = None
    for address in addresses:
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:
            return socket.create_connection((address, port), timeout=left)
        except OSError as error:
            failed = error
    raise failed or OSError(f"{host} could not be reached in {timeout} seconds")


class RefusedAddress(OSError):
    """A host the proxy allows by name, refused for the address it resolves to."""


class _BadBody(Exception):
    """The client's request body does not follow its own framing."""


class _SocketAllWriter:
    """Unbuffered writable stream backed by ``socket.sendall`` (safe for ``SSLSocket``)."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def write(self, data: bytes | bytearray | memoryview) -> int:
        view = memoryview(data)
        self._sock.sendall(view)
        return len(view)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        return None


class _Server(ThreadingHTTPServer):
    """One thread per connection, at most `_max_clients()` of them; one more is closed straight away."""

    daemon_threads = True

    def __init__(
        self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]
    ) -> None:
        super().__init__(address, handler)
        self.slots = threading.BoundedSemaphore(_max_clients())

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


@dataclass
class HttpFaultRule:
    """One deterministic HTTP fault injected by ``EgressProxy`` (e.g. ``transient_500``, ``session_expiry``)."""

    kind: str  # "transient_500" | "session_expiry"
    status: int
    remaining: int = 1
    path_contains: str = ""
    methods: tuple[str, ...] = ()
    body: str = ""
    extra_headers: tuple[tuple[str, str], ...] = ()
    fired: int = 0

    def matches(self, method: str, path: str) -> bool:
        if self.remaining <= 0:
            return False
        if self.methods and method.upper() not in self.methods:
            return False
        if self.path_contains and self.path_contains not in path:
            return False
        return True


class EgressProxy:
    """A local proxy that refuses every host the run does not allow and logs each refusal."""

    # Names the path a refused call took, in its logged arguments, when it is not the agent's own process.
    via: str | None = None

    def __init__(
        self,
        allowed: Iterable[str],
        log: ActionLog | None = None,
        tools_by_host: Mapping[str, str] | None = None,
        *,
        host_overrides: Mapping[str, str] | None = None,
        host_aliases: Mapping[str, str] | str | None = None,
        routes: Mapping[str, tuple[int, str]] | None = None,
        read_only_writes: bool = False,
        fetch_guard_active: bool = False,
        resolve: Callable[[str], list[str]] = resolve_addresses,
        site_tls: SiteTls | None = None,
    ) -> None:
        from .browser_environment import parse_loopback_target

        self._resolve = resolve
        self._site_tls: SiteTls | None = site_tls
        if not hasattr(self, "_routes_lock"):
            self._routes_lock = threading.RLock()

        self.host_overrides: dict[str, tuple[str, int]] = {}
        for raw_host, raw_target in (host_overrides or {}).items():
            h = raw_host.strip().lower()
            if not h or not raw_target or not raw_target.strip() or h.startswith("*."):
                raise ValueError(f"invalid host_override key: {raw_host!r}")
            normalized = parse_loopback_target(raw_target)
            if normalized is None:
                raise ValueError(
                    f"host_override target must be loopback:port (1..65535), got {raw_target!r}"
                )
            if normalized.startswith("["):
                target_host, _, port_s = normalized[1:].partition("]:")
            else:
                target_host, port_s = normalized.rsplit(":", 1)
            self.host_overrides[h] = (target_host, int(port_s))
        self.host_aliases: dict[str, str] = parse_host_aliases(
            host_aliases, include_env=False
        )
        if routes is not None:
            self._routes: dict[str, tuple[int, str]] = self._validate_egress_routes(
                routes
            )
        elif not hasattr(self, "_routes"):
            self._routes = {}
        # Never merge host_overrides into self.allowed: override hosts match EXACTLY only, so
        # overriding example.com never admits *.example.com to the public internet.
        self.allowed = tuple(allowed)
        self.read_only_writes = bool(read_only_writes)
        if fetch_guard_active and self.via != "browser":
            raise ValueError(
                "fetch_guard_active cannot be enabled on a non-browser EgressProxy"
            )
        self._fetch_guard_active: bool = (
            bool(fetch_guard_active) if self.via == "browser" else False
        )
        self._log_lock = threading.Lock()
        self._requests: list[dict[str, Any]] = []
        self._fault_rules: list[HttpFaultRule] = []
        self._fired_faults: list[dict[str, Any]] = []
        self.door = WorldDoor(_Refused(), log, _Refused()) if log is not None else None
        self.tools_by_host = {
            key.lower(): value for key, value in (tools_by_host or {}).items()
        }
        self._blocked_lock = threading.Lock()
        self._blocked_hosts: list[str] = []
        self.server = _Server(("127.0.0.1", 0), _handler(self))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def record_request(
        self,
        *,
        method: str,
        host: str,
        path: str = "",
        status: int = 0,
        blocked: str = "",
        overridden_to: str = "",
    ) -> None:
        with self._log_lock:
            if len(self._requests) < 2000:
                self._requests.append(
                    {
                        "at": time.time(),
                        "method": method,
                        "host": host,
                        "path": path,
                        "status": status,
                        "blocked": blocked,
                        "overridden_to": overridden_to,
                    }
                )

    def requests_log(self) -> list[dict[str, Any]]:
        with self._log_lock:
            return list(self._requests)

    def clear_requests_log(self) -> None:
        with self._log_lock:
            self._requests.clear()

    def inject_http_fault(
        self,
        kind: str,
        *,
        count: int = 1,
        path_contains: str = "",
        methods: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Install a deterministic N-shot HTTP fault (``transient_500`` or ``session_expiry``)."""
        norm = str(kind).strip().lower()
        if norm == "transient_500":
            rule = HttpFaultRule(
                kind="transient_500",
                status=500,
                remaining=max(1, int(count)),
                path_contains=str(path_contains or ""),
                methods=tuple(m.strip().upper() for m in methods if str(m).strip()),
                body=json.dumps(
                    {
                        "error": "internal_server_error",
                        "fault": "transient_500",
                        "retryable": True,
                    }
                ),
            )
        elif norm == "session_expiry":
            rule = HttpFaultRule(
                kind="session_expiry",
                status=401,
                remaining=max(1, int(count)),
                path_contains=str(path_contains or ""),
                methods=tuple(m.strip().upper() for m in methods if str(m).strip()),
                body=json.dumps(
                    {
                        "error": "session_expired",
                        "fault": "session_expiry",
                        "reauth_required": True,
                    }
                ),
                extra_headers=(("Set-Cookie", "session=; Max-Age=0; Path=/"),),
            )
        else:
            raise ValueError(f"unsupported HTTP fault kind: {kind!r}")
        with self._log_lock:
            self._fault_rules.append(rule)
        return {
            "fault": rule.kind,
            "status": rule.status,
            "count": rule.remaining,
            "path_contains": rule.path_contains,
            "methods": list(rule.methods),
        }

    def clear_http_faults(self) -> None:
        with self._log_lock:
            self._fault_rules.clear()
            self._fired_faults.clear()

    def fired_http_faults(self) -> list[dict[str, Any]]:
        with self._log_lock:
            return list(self._fired_faults)

    def consume_http_fault(
        self, method: str, host: str, path: str
    ) -> HttpFaultRule | None:
        """Pop one matching fault shot for ``(method, path)``, logging the injection."""
        with self._log_lock:
            for rule in self._fault_rules:
                if rule.matches(method, path):
                    rule.remaining -= 1
                    rule.fired += 1
                    self._fired_faults.append(
                        {
                            "at": time.time(),
                            "fault": rule.kind,
                            "status": rule.status,
                            "method": method.upper(),
                            "host": host,
                            "path": path,
                        }
                    )
                    return rule
        return None

    @staticmethod
    def _validate_egress_routes(
        routes: Mapping[str, tuple[int, str]] | None,
    ) -> dict[str, tuple[int, str]]:
        from .releases import ReleaseError, validate_site_host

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
                raise ValueError(
                    f"simulated site route for {host!r} has invalid site key"
                )
            existing = validated.get(host)
            if existing is not None and existing != (port, site_key):
                raise ValueError(f"conflicting simulated site routes for {host!r}")
            validated[host] = (port, site_key)
        return validated

    def set_routes(
        self,
        routes: Mapping[str, tuple[int, str]] | None,
        *,
        host_aliases: Mapping[str, str] | str | None = None,
    ) -> None:
        """Atomically validate and replace simulated-site routes (and optional host aliases)."""
        validated_routes = self._validate_egress_routes(routes)
        validated_aliases = (
            parse_host_aliases(host_aliases, include_env=False)
            if host_aliases is not None
            else None
        )
        with self._routes_lock:
            self._routes = validated_routes
            if validated_aliases is not None:
                self.host_aliases = validated_aliases

    def set_host_aliases(self, host_aliases: Mapping[str, str] | str | None) -> None:
        """Atomically validate and replace host -> simulated-site alias mappings."""
        validated = parse_host_aliases(host_aliases, include_env=False)
        with self._routes_lock:
            self.host_aliases = validated

    def resolve_alias(self, host: str) -> str:
        """Return the aliased target host for ``host``, or normalized ``host`` if unaliased."""
        norm = host.strip().strip("[]").lower().rstrip(".")
        with self._routes_lock:
            return self.host_aliases.get(norm, norm)

    def is_aliased(self, host: str) -> bool:
        norm = host.strip().strip("[]").lower().rstrip(".")
        with self._routes_lock:
            return norm in self.host_aliases

    def _route_for(self, host: str) -> tuple[int, str] | None:
        norm = host.strip().strip("[]").lower().rstrip(".")
        with self._routes_lock:
            direct = self._routes.get(norm)
            if direct is not None:
                return direct
            aliased = self.host_aliases.get(norm)
            if aliased is not None:
                return self._routes.get(aliased)
        return None

    @property
    def site_tls(self) -> SiteTls | None:
        return self._site_tls

    def should_terminate_tls(self, host: str, port: int) -> bool:
        """Terminate HTTPS CONNECT on port 443 ONLY when ``host`` resolves to a simulated route.

        Aliases pointing at live external hosts return False so live sites retain end-to-end TLS.
        """
        if self._site_tls is None or port != 443:
            return False
        return self._route_for(host) is not None

    def on_tls_connect(self, host: str) -> None:
        """Hook called when a CONNECT tunnel is terminated for TLS (overridden by ``BrowserProxy``)."""
        return None

    def is_overridden(self, host: str) -> bool:
        norm = host.strip().lower().rstrip(".")
        if norm in self.host_overrides:
            return True
        with self._routes_lock:
            aliased = self.host_aliases.get(norm)
        return bool(aliased and aliased in self.host_overrides)

    def is_host_permitted(self, host: str) -> bool:
        return self.allows(host)

    def resolve_override(self, host: str, default_port: int) -> tuple[str, int, str]:
        norm = host.strip().lower().rstrip(".")
        override = self.host_overrides.get(norm)
        if override is not None:
            return override[0], override[1], f"{override[0]}:{override[1]}"
        with self._routes_lock:
            aliased = self.host_aliases.get(norm)
            route = self._routes.get(aliased) if aliased is not None else None
        if aliased is not None:
            aliased_override = self.host_overrides.get(aliased)
            if aliased_override is not None:
                return (
                    aliased_override[0],
                    aliased_override[1],
                    f"{aliased}->{aliased_override[0]}:{aliased_override[1]}",
                )
            if route is not None:
                return "127.0.0.1", route[0], f"{aliased}->127.0.0.1:{route[0]}"
            return aliased, default_port, aliased
        return host, default_port, ""

    def refuse_write(self, host: str, method: str, path: str) -> None:
        self.record_request(
            method=method, host=host, path=path, status=403, blocked=WRITE_BLOCKED_CODE
        )
        if self.door is None:
            return
        self.door.refuse(
            ToolCall(
                action=f"egress.write_blocked.{host}",
                name=host,
                arguments={"host": host, "method": method, "path": path},
                actor=AGENT,
                method=method,
            ),
            WRITE_BLOCKED_CODE,
            f"{method} to {host} blocked by read_only_writes",
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def environment(self, hosts: Iterable[str] = ()) -> dict[str, str]:
        """The proxy variables for the agent's process, in both cases, since clients read one or the other."""
        # Overridden and aliased hosts MUST stay routed through the proxy so rewrites take effect.
        passthrough = [
            one
            for one in self.allowed
            if one.lower() not in self.host_overrides
            and one.lower() not in self.host_aliases
        ]
        excluded = no_proxy(passthrough, hosts)
        return {
            "HTTP_PROXY": self.url,
            "HTTPS_PROXY": self.url,
            "http_proxy": self.url,
            "https_proxy": self.url,
            "NO_PROXY": excluded,
            "no_proxy": excluded,
            # Node's built-in fetch and http read the variables above only when this is set.
            "NODE_USE_ENV_PROXY": "1",
        }

    # Hardcoded Chromium internal updater/telemetry endpoints: always still refused (HTTP 403)
    # so zero traffic leaves the sandbox, without attributing browser background pings to the agent.
    BROWSER_INTERNAL_TELEMETRY_HOSTS = BROWSER_INTERNAL_TELEMETRY_HOSTS

    def allows(self, host: str) -> bool:
        if self._route_for(host) is not None or self.is_overridden(host):
            return True
        if self.is_aliased(host):
            target = self.resolve_alias(host)
            return (
                self._route_for(target) is not None
                or self.is_overridden(target)
                or host_allowed(target, self.allowed)
            )
        return host_allowed(host, self.allowed)

    def allows_connect(self, host: str) -> bool:
        """Whether `CONNECT` tunnelling is permitted for `host` (default: same as `allows`)."""
        if self._route_for(host) is not None:
            return False
        return self.allows(host)

    @property
    def fetch_guard_active(self) -> bool:
        """Whether a browser-side CDP Fetch write guard is actively enforcing read-only writes.

        Always ``False`` on raw non-browser ``EgressProxy`` instances so non-browser HTTP clients
        never bypass the fail-closed ``read_only_writes`` CONNECT refusal.
        """
        if self.via != "browser":
            return False
        return self._fetch_guard_active

    @fetch_guard_active.setter
    def fetch_guard_active(self, value: bool) -> None:
        if value and self.via != "browser":
            raise ValueError(
                "fetch_guard_active cannot be enabled on a non-browser EgressProxy"
            )
        self._fetch_guard_active = bool(value)

    def allows_read_only_connect(self, host: str) -> bool:
        """Whether HTTPS ``CONNECT`` to ``host`` may proceed under ``read_only_writes``.

        Only a browser proxy (``via == "browser"``) with ``fetch_guard_active=True`` and an
        allowed ``CONNECT`` target may tunnel HTTPS when ``read_only_writes`` is active.
        """
        return (
            self.via == "browser"
            and self.fetch_guard_active
            and self.allows_connect(host)
        )

    def stripped_request_headers(self) -> Iterable[str]:
        """Header names always stripped from client requests before forwarding upstream."""
        from .releases import (
            ORIGINAL_HOST_HEADER,
            ORIGINAL_SCHEME_HEADER,
            SITE_KEY_HEADER,
        )

        if self._routes:
            return (SITE_KEY_HEADER, ORIGINAL_HOST_HEADER, ORIGINAL_SCHEME_HEADER)
        return (ORIGINAL_HOST_HEADER, ORIGINAL_SCHEME_HEADER)

    def request_headers(self, host: str) -> Mapping[str, str]:
        """Extra request headers injected by this proxy for a plain-HTTP request to `host`."""
        route = self._route_for(host)
        if route is not None:
            from .releases import SITE_KEY_HEADER

            return {SITE_KEY_HEADER: route[1]}
        return {}

    def open(self, host: str, port: int) -> socket.socket:
        """A connection to an allowed host. Raises OSError when it can't be reached, `RefusedAddress` when it must
        not be. Resolves DNS once and validates every IP before connecting (DNS-rebinding/SSRF guard)."""
        route = self._route_for(host)
        if route is not None:
            return socket.create_connection(
                ("127.0.0.1", route[0]), timeout=_CONNECT_SECONDS
            )
        norm = host.strip().lower().rstrip(".")
        override = self.host_overrides.get(norm)
        if override is None and norm in self.host_aliases:
            override = self.host_overrides.get(self.host_aliases[norm])
        if override is not None:
            return socket.create_connection(
                (override[0], override[1]), timeout=_CONNECT_SECONDS
            )
        effective = self.resolve_alias(host) if norm in self.host_aliases else host
        normalized = effective.strip().strip("[]").lower().rstrip(".")
        if normalized in LOOPBACK:
            return socket.create_connection(
                (normalized, port), timeout=_CONNECT_SECONDS
            )
        return connect_validated(
            effective, port, allow_loopback=False, resolve=self._resolve
        )

    def open_http(
        self, host: str, port: int
    ) -> tuple[socket.socket, Mapping[str, str]]:
        """Open a plain-HTTP upstream connection together with any proxy-injected headers for `host`."""
        route = self._route_for(host)
        if route is not None:
            from .releases import SITE_KEY_HEADER

            return socket.create_connection(
                ("127.0.0.1", route[0]), timeout=_CONNECT_SECONDS
            ), {SITE_KEY_HEADER: route[1]}
        return self.open(host, port), self.request_headers(host)

    def refuse(self, host: str, method: str) -> None:
        normalized = host.strip().strip("[]").lower().rstrip(".")
        if normalized in self.BROWSER_INTERNAL_TELEMETRY_HOSTS:
            self.record_request(
                method=method,
                host=host,
                status=403,
                blocked="browser_telemetry_blocked",
            )
            return
        if normalized:
            with self._blocked_lock:
                if normalized not in self._blocked_hosts:
                    self._blocked_hosts.append(normalized)
        self.record_request(method=method, host=host, status=403, blocked=REFUSAL_CODE)
        if self.door is None:
            return
        tool = self.tools_by_host.get(normalized)
        arguments = {
            "host": host,
            "method": method,
            **({"tool": tool} if tool else {}),
            **({"via": self.via} if self.via else {}),
        }
        self.door.refuse(
            ToolCall(
                action=f"egress.{host}",
                name=host,
                arguments=arguments,
                actor=AGENT,
                method=method,
            ),
            REFUSAL_CODE,
            f"{host} is outside the test world",
        )

    def blocked_hosts(self) -> tuple[str, ...]:
        with self._blocked_lock:
            return tuple(self._blocked_hosts)

    def clear_blocked(self) -> None:
        with self._blocked_lock:
            self._blocked_hosts.clear()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _handler(proxy: EgressProxy) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = _setting("ALK_EGRESS_CLIENT_TIMEOUT_SECONDS", _CLIENT_SECONDS)
        tunnel = _tunnel_seconds()

        def log_message(self, *_args: object) -> None:
            return

        def do_CONNECT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            host, sep, port_str = self.path.rpartition(":")
            if not sep or (host.startswith("[") and not host.endswith("]")):
                host = self.path.strip("[]")
                port_str = ""
            else:
                host = host.strip("[]") or self.path
            try:
                port = int(port_str) if port_str else 443
                if not 1 <= port <= 65535:
                    raise ValueError("port out of range")
            except ValueError:
                self.send_error(400, "Invalid CONNECT port")
                return
            if not proxy.allows(host):
                proxy.refuse(host, "CONNECT")
                self._refuse(host)
                return
            if proxy.should_terminate_tls(host, port):
                self._terminate_tls_connect(host, port)
                return
            if not proxy.allows_connect(host):
                if port != 443 or proxy.site_tls is not None:
                    proxy.refuse(host, "CONNECT")
                else:
                    proxy.record_request(
                        method="CONNECT",
                        host=host,
                        status=403,
                        blocked="http_only",
                    )
                self._refuse(host, f"{host} is reached over http only")
                return
            # Fail-closed HTTPS write guard: CONNECT tunnels opaque TLS so HTTP methods cannot be
            # inspected; refuse non-loopback, non-overridden HTTPS tunnels when read_only_writes is on,
            # unless a browser proxy has an active CDP Fetch write guard and permits CONNECT to host.
            if (
                proxy.read_only_writes
                and host.lower() not in LOOPBACK
                and not proxy.is_overridden(host)
                and not proxy.allows_read_only_connect(host)
            ):
                proxy.refuse_write(host, "CONNECT", "")
                self.send_error(
                    403, f"HTTPS CONNECT to {host} blocked by read_only_writes"
                )
                return
            _, _, override_label = proxy.resolve_override(host, port)
            upstream = self._upstream(
                host, port, "CONNECT", override_label=override_label
            )
            if upstream is None:
                return
            proxy.record_request(
                method="CONNECT", host=host, status=200, overridden_to=override_label
            )
            self.send_response(200, "Connection established")
            self.end_headers()
            # What the client sent right behind its CONNECT already sits in the read buffer, never seen by `_pipe`.
            self.connection.setblocking(False)
            try:
                early = self.rfile.read1(_PIECE)
            except OSError:
                early = b""
            finally:
                self.connection.settimeout(self.timeout)
            try:
                if early:
                    upstream.sendall(early)
            except OSError:
                upstream.close()
                return
            self._pipe(upstream)

        def _finalize_upstream(self, upstream: socket.socket) -> socket.socket | None:
            if upstream.getpeername()[:2] == proxy.server.server_address[:2]:
                upstream.close()
                self.send_error(400, "The proxy cannot be its own destination")
                return None
            upstream.settimeout(self.tunnel)
            return upstream

        def _upstream(
            self, host: str, port: int | str, method: str, *, override_label: str = ""
        ) -> socket.socket | None:
            """A connection to an allowed host, or None once the client has its error: 403 when its address is one
            the proxy refuses, 502 when it cannot be reached, 400 when the address is this proxy's own, which would
            only relay the client back to itself."""
            try:
                upstream = proxy.open(host, int(port))
            except RefusedAddress as refused:
                proxy.refuse(host, method)
                self._refuse(host, str(refused))
                return None
            except (OSError, ValueError):
                proxy.record_request(
                    method=method, host=host, status=502, overridden_to=override_label
                )
                self.send_error(502)
                return None
            return self._finalize_upstream(upstream)

        def _upstream_http(
            self,
            host: str,
            port: int | str,
            method: str,
            *,
            path: str = "",
            override_label: str = "",
        ) -> tuple[socket.socket, Mapping[str, str]] | None:
            """Open a plain-HTTP upstream socket together with any proxy-injected headers for `host`."""
            try:
                upstream, extra_headers = proxy.open_http(host, int(port))
            except RefusedAddress as refused:
                proxy.refuse(host, method)
                self._refuse(host, str(refused))
                return None
            except (OSError, ValueError):
                proxy.record_request(
                    method=method,
                    host=host,
                    path=path,
                    status=502,
                    overridden_to=override_label,
                )
                self.send_error(502)
                return None
            finalized = self._finalize_upstream(upstream)
            if finalized is None:
                return None
            if any(
                "\r" in key or "\n" in key or "\r" in value or "\n" in value
                for key, value in extra_headers.items()
            ):
                finalized.close()
                self.send_error(500)
                return None
            return finalized, extra_headers

        def _terminate_tls_connect(self, host: str, port: int) -> None:
            """Terminate TLS for a simulated or aliased host on port 443 and serve a bounded
            HTTP/1.1 keep-alive loop through ``_forward(framed=True)`` (preserving
            ``X-ALK-Site-Key``, ``X-ALK-Original-Host``, ``X-ALK-Original-Scheme``, and
            ``Host`` rewriting)."""
            site_tls = proxy.site_tls
            if site_tls is None:
                proxy.refuse(host, "CONNECT")
                self._refuse(host, f"{host} is reached over http only")
                return
            proxy.on_tls_connect(host)
            _, _, override_label = proxy.resolve_override(host, port)
            proxy.record_request(
                method="CONNECT",
                host=host,
                status=200,
                overridden_to=override_label or "tls_terminated",
            )
            self.send_response(200, "Connection established")
            self.end_headers()
            self.close_connection = True
            try:
                tls_ctx = site_tls.context_for(host)
                tls_sock = tls_ctx.wrap_socket(self.connection, server_side=True)
                tls_sock.settimeout(self.timeout)
            except (OSError, ssl.SSLError, ValueError):
                return

            orig_conn = self.connection
            orig_rfile = self.rfile
            orig_wfile = self.wfile
            tls_rfile = None
            tls_wfile: _SocketAllWriter | None = None
            norm_connect_host = host.strip().strip("[]").lower().rstrip(".")
            host_authority = (
                f"[{norm_connect_host}]"
                if ":" in norm_connect_host
                else norm_connect_host
            )
            max_requests = max(1, int(KEEPALIVE_MAX_REQUESTS))
            idle_timeout = float(KEEPALIVE_IDLE_TIMEOUT_S)
            try:
                tls_rfile = tls_sock.makefile("rb", 0)
                tls_wfile = _SocketAllWriter(tls_sock)
                self.connection = tls_sock
                self.rfile = tls_rfile
                self.wfile = tls_wfile  # type: ignore[assignment]
                served = 0
                while served < max_requests:
                    tls_sock.settimeout(idle_timeout if served > 0 else self.timeout)
                    try:
                        self.raw_requestline = self.rfile.readline(
                            _MAX_HEADER_BYTES + 1
                        )
                    except TimeoutError:
                        break
                    if not self.raw_requestline:
                        break
                    tls_sock.settimeout(self.timeout)
                    if len(self.raw_requestline) > _MAX_HEADER_BYTES:
                        self.send_error(414, "Request-URI Too Long")
                        break
                    self.close_connection = True
                    if not self.parse_request():
                        break
                    header_bytes = len(self.raw_requestline) + sum(
                        len(k) + len(v) + 4 for k, v in self.headers.items()
                    )
                    if header_bytes > _MAX_HEADER_BYTES:
                        self.send_error(431, "Request Header Fields Too Large")
                        break
                    if self.command.upper() == "CONNECT":
                        self.send_error(400, "Nested CONNECT is not supported")
                        break
                    if self.path.startswith(("http://", "https://")):
                        inner_target = urlsplit(self.path)
                        inner_host = (
                            (inner_target.hostname or "")
                            .strip()
                            .strip("[]")
                            .lower()
                            .rstrip(".")
                        )
                        if inner_host != norm_connect_host:
                            self.send_error(
                                421,
                                "Inner request host does not match CONNECT host",
                            )
                            break
                        origin_path = inner_target.path or "/"
                        if inner_target.query:
                            origin_path += "?" + inner_target.query
                    elif self.path.startswith("/"):
                        origin_path = self.path
                    else:
                        self.send_error(400, "Invalid inner HTTPS request target")
                        break
                    self.path = f"http://{host_authority}{origin_path}"
                    keep = self._forward(
                        framed=True,
                        original_scheme="https",
                        final_request=(served + 1 >= max_requests),
                    )
                    served += 1
                    if not keep:
                        break
            except (OSError, ssl.SSLError):
                return
            finally:
                for stream in (tls_wfile, tls_rfile):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                try:
                    tls_sock.close()
                except OSError:
                    pass
                self.connection = orig_conn
                self.rfile = orig_rfile
                self.wfile = orig_wfile
                self.close_connection = True

        def _client_wants_keepalive(self) -> bool:
            tokens = {
                one.strip().lower()
                for value in self.headers.get_all("connection") or []
                for one in value.split(",")
                if one.strip()
            }
            return self.request_version == "HTTP/1.1" and "close" not in tokens

        def _relay_framed_response(
            self,
            upstream: socket.socket,
            *,
            allow_keepalive: bool,
        ) -> bool:
            """Relay one HTTP response from ``upstream`` with accurate HTTP/1.1 framing.

            Returns True iff the client TLS tunnel remains cleanly synchronized and may be reused
            for another keep-alive request. Always closes ``upstream``.
            """
            upstream_file = upstream.makefile("rb", _PIECE)
            try:
                while True:
                    status_line = upstream_file.readline(_MAX_HEADER_BYTES + 1)
                    if (
                        not status_line
                        or len(status_line) > _MAX_HEADER_BYTES
                        or not status_line.endswith(b"\n")
                    ):
                        return False
                    header_bytes = len(status_line)
                    parts = status_line.decode("latin-1").strip().split(None, 2)
                    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
                        return False
                    try:
                        status = int(parts[1])
                    except ValueError:
                        return False
                    reason = parts[2] if len(parts) > 2 else ""

                    raw_headers: list[tuple[str, str]] = []
                    while True:
                        line = upstream_file.readline(_MAX_HEADER_BYTES + 1)
                        if not line:
                            return False
                        header_bytes += len(line)
                        if header_bytes > _MAX_HEADER_BYTES:
                            return False
                        if line in (b"\r\n", b"\n"):
                            break
                        decoded = line.decode("latin-1").rstrip("\r\n")
                        if ":" not in decoded:
                            return False
                        key, val = decoded.split(":", 1)
                        raw_headers.append((key.strip(), val.strip()))

                    if 100 <= status < 200 and status != 101:
                        out_status = f"HTTP/1.1 {status} {reason}".rstrip()
                        interim = [out_status, *(f"{k}: {v}" for k, v in raw_headers)]
                        self.wfile.write(
                            ("\r\n".join(interim) + "\r\n\r\n").encode("latin-1")
                        )
                        continue
                    break

                no_body = self.command.upper() == "HEAD" or status in (204, 304)
                te_codings = [
                    one.strip().lower()
                    for key, val in raw_headers
                    if key.lower() == "transfer-encoding"
                    for one in val.split(",")
                    if one.strip()
                ]
                cl_values = [
                    val.strip()
                    for key, val in raw_headers
                    if key.lower() == "content-length"
                ]

                framing_mode: str
                content_length = 0
                if no_body:
                    framing_mode = "none"
                elif status == 101:
                    framing_mode = "eof"
                elif te_codings:
                    if te_codings[-1] == "chunked" and not cl_values:
                        framing_mode = "chunked"
                    else:
                        framing_mode = "eof"
                elif cl_values:
                    unique_cl = set(cl_values)
                    if len(unique_cl) == 1 and re.fullmatch(r"[0-9]+", cl_values[0]):
                        framing_mode = "length"
                        content_length = int(cl_values[0])
                    else:
                        framing_mode = "eof"
                else:
                    framing_mode = "eof"

                keep_alive = allow_keepalive and framing_mode != "eof"

                conn_named = {
                    one.strip().lower()
                    for key, val in raw_headers
                    if key.lower() == "connection"
                    for one in val.split(",")
                    if one.strip()
                }
                dropped = _RESPONSE_HOP_BY_HOP | (conn_named - _FRAMING)

                out_version = (
                    "HTTP/1.1" if self.request_version == "HTTP/1.1" else parts[0]
                )
                out_status = f"{out_version} {status} {reason}".rstrip()
                out_headers = [
                    f"{k}: {v}" for k, v in raw_headers if k.lower() not in dropped
                ]
                out_headers.append(
                    "connection: keep-alive" if keep_alive else "connection: close"
                )
                self.wfile.write(
                    ("\r\n".join([out_status, *out_headers]) + "\r\n\r\n").encode(
                        "latin-1"
                    )
                )

                if framing_mode == "none":
                    return keep_alive

                if framing_mode == "length":
                    remaining = content_length
                    while remaining > 0:
                        piece = upstream_file.read(min(remaining, _PIECE))
                        if not piece:
                            return False
                        self.wfile.write(piece)
                        remaining -= len(piece)
                    return keep_alive

                if framing_mode == "chunked":
                    while True:
                        chunk_line = upstream_file.readline(_MAX_HEADER_BYTES + 1)
                        if (
                            not chunk_line
                            or len(chunk_line) > _MAX_HEADER_BYTES
                            or not chunk_line.endswith(b"\n")
                        ):
                            return False
                        size_token = chunk_line.split(b";", 1)[0].strip()
                        if not re.fullmatch(rb"[0-9A-Fa-f]+", size_token):
                            return False
                        chunk_size = int(size_token, 16)
                        self.wfile.write(chunk_line)
                        if chunk_size == 0:
                            break
                        to_read = chunk_size
                        while to_read > 0:
                            piece = upstream_file.read(min(to_read, _PIECE))
                            if not piece:
                                return False
                            self.wfile.write(piece)
                            to_read -= len(piece)
                        crlf = upstream_file.readline(3)
                        if crlf not in (b"\r\n", b"\n"):
                            return False
                        self.wfile.write(crlf)
                    trailer_bytes = 0
                    while True:
                        tline = upstream_file.readline(_MAX_HEADER_BYTES + 1)
                        if not tline or not tline.endswith(b"\n"):
                            return False
                        trailer_bytes += len(tline)
                        if trailer_bytes > _MAX_HEADER_BYTES:
                            return False
                        self.wfile.write(tline)
                        if tline in (b"\r\n", b"\n"):
                            break
                    return keep_alive

                while True:
                    piece = upstream_file.read(_PIECE)
                    if not piece:
                        break
                    self.wfile.write(piece)
                return False
            except (OSError, ssl.SSLError):
                return False
            finally:
                try:
                    upstream_file.close()
                except OSError:
                    pass
                try:
                    upstream.close()
                except OSError:
                    pass

        def _pipe(self, upstream: socket.socket) -> None:
            sockets = [self.connection, upstream]
            try:
                while True:
                    if (
                        isinstance(self.connection, ssl.SSLSocket)
                        and self.connection.pending() > 0
                    ):
                        ready = [self.connection]
                    else:
                        ready, _, _ = select.select(sockets, [], [], self.tunnel)
                    if not ready:
                        return
                    for one in ready:
                        data = one.recv(65536)
                        if not data:
                            return
                        (
                            upstream if one is self.connection else self.connection
                        ).sendall(data)
            except (OSError, ssl.SSLError):
                return
            finally:
                upstream.close()

        def _forward(
            self,
            *,
            framed: bool = False,
            original_scheme: str = "http",
            final_request: bool = False,
        ) -> bool:
            target = urlsplit(self.path)
            host = target.hostname or ""
            try:
                port = target.port or 80
            except ValueError:
                port = 0
            if target.scheme.lower() != "http" or not host or not port:
                # Not a proxy request (`GET /x` names no host): nothing was asked of the world, so nothing is logged.
                self.send_error(400, "A proxy request names an absolute http:// URL")
                return False
            if not proxy.allows(host):
                proxy.refuse(host, self.command)
                self._refuse(host)
                return False
            if (
                proxy.read_only_writes
                and self.command.upper() not in _SAFE_METHODS
                and host.lower() not in LOOPBACK
                and not proxy.is_overridden(host)
                and proxy._route_for(host) is None
            ):
                proxy.refuse_write(host, self.command.upper(), target.path or "/")
                self.send_error(
                    403, f"{self.command.upper()} to {host} blocked by read_only_writes"
                )
                return False
            upgrade_tokens = {
                tok.strip().lower()
                for val in (self.headers.get_all("upgrade") or ())
                for tok in val.split(",")
                if tok.strip()
            }
            if (
                proxy.read_only_writes
                and "websocket" in upgrade_tokens
                and host.lower() not in LOOPBACK
                and not proxy.is_overridden(host)
                and proxy._route_for(host) is None
            ):
                proxy.refuse_write(host, "WEBSOCKET", target.path or "/")
                self.send_error(
                    403, f"WebSocket upgrade to {host} blocked by read_only_writes"
                )
                return False
            path = target.path or "/"
            if target.query:
                path += "?" + target.query
            fault = proxy.consume_http_fault(self.command.upper(), host, path)
            if fault is not None:
                # Drain any request body cleanly before replying with the injected fault.
                framing_f = self._framing()
                if isinstance(framing_f, int) and framing_f > 0:
                    try:
                        self.rfile.read(min(framing_f, 1024 * 1024))
                    except OSError:
                        pass
                payload = fault.body.encode("utf-8")
                proxy.record_request(
                    method=self.command.upper(),
                    host=host,
                    path=path,
                    status=fault.status,
                    blocked=f"fault_{fault.kind}",
                )
                reason = (
                    "Internal Server Error" if fault.status == 500 else "Unauthorized"
                )
                self.send_response(fault.status, reason)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                for hk, hv in fault.extra_headers:
                    self.send_header(hk, hv)
                self.send_header("connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                self.close_connection = True
                return False
            framing = self._framing()
            if framing is None:
                self.send_error(400, "The request body's length cannot be told")
                return False
            routed = proxy._route_for(host) is not None
            effective_host = (
                proxy.resolve_alias(host) if proxy.is_aliased(host) else host
            )
            if routed:
                authority = (
                    f"[{effective_host}]" if ":" in effective_host else effective_host
                )
            else:
                authority = (
                    f"[{effective_host}]" if ":" in effective_host else effective_host
                ) + (f":{target.port}" if target.port else "")
            _, _, override_label = proxy.resolve_override(host, port)
            opened = self._upstream_http(
                host,
                port,
                self.command.upper(),
                path=path,
                override_label=override_label,
            )
            if opened is None:
                return False
            upstream, raw_extra_headers = opened
            extra_headers = dict(raw_extra_headers)
            if routed:
                from .releases import ORIGINAL_HOST_HEADER, ORIGINAL_SCHEME_HEADER

                orig_host = host.strip().strip("[]").lower().rstrip(".")
                orig_scheme = original_scheme.strip().lower()
                if any("\r" in v or "\n" in v for v in (orig_host, orig_scheme)):
                    upstream.close()
                    self.send_error(500)
                    return False
                extra_headers[ORIGINAL_HOST_HEADER] = orig_host
                extra_headers[ORIGINAL_SCHEME_HEADER] = orig_scheme
            proxy.record_request(
                method=self.command.upper(),
                host=host,
                path=path,
                status=200,
                overridden_to=override_label,
            )
            # Connection names more hop-by-hop headers of its own.
            named = {
                one.strip().lower()
                for value in self.headers.get_all("connection") or []
                for one in value.split(",")
            }
            dropped = (
                _HOP_BY_HOP
                | (named - _FRAMING)
                | {name.lower() for name in proxy.stripped_request_headers()}
                | {name.lower() for name in extra_headers}
            )
            # Relayed as bytes, as a CONNECT tunnel is: the answer goes back exactly as the host sent it.
            head = (
                [f"{self.command} {path} {self.request_version}", f"host: {authority}"]
                + [
                    f"{key}: {value}"
                    for key, value in self.headers.items()
                    if key.lower() not in dropped
                ]
                + [f"{key}: {value}" for key, value in extra_headers.items()]
            )
            self.close_connection = True
            try:
                upstream.sendall(
                    ("\r\n".join([*head, "connection: close"]) + "\r\n\r\n").encode(
                        "latin-1"
                    )
                )
                if framing == "chunked":
                    self._relay_chunks(upstream)
                else:
                    self._relay(upstream, framing)
            except _BadBody:
                upstream.close()
                self.send_error(400, "The request body does not match its framing")
                return False
            except OSError:
                upstream.close()
                return False
            if framed:
                allow_keepalive = not final_request and self._client_wants_keepalive()
                return self._relay_framed_response(
                    upstream, allow_keepalive=allow_keepalive
                )
            self._pipe(upstream)
            return False

        def _framing(self) -> int | str | None:
            """Where the request body ends: `"chunked"`, its length in bytes, or None when that cannot be told."""
            codings = [
                one.strip().lower()
                for value in self.headers.get_all("transfer-encoding") or []
                for one in value.split(",")
            ]
            lengths = {
                value.strip() for value in self.headers.get_all("content-length") or []
            }
            if codings:
                return "chunked" if codings[-1] == "chunked" and not lengths else None
            if len(lengths) > 1 or not all(
                re.fullmatch(r"[0-9]+", value) for value in lengths
            ):
                return None
            return int(lengths.pop()) if lengths else 0

        def _relay(self, upstream: socket.socket, size: int) -> None:
            """Stream exactly `size` bytes of the request body on, a piece at a time."""
            while size:
                piece = self.rfile.read(min(size, _PIECE))
                if not piece:
                    raise _BadBody
                upstream.sendall(piece)
                size -= len(piece)

        def _relay_chunks(self, upstream: socket.socket) -> None:
            """Stream a chunked request body on as it was sent, up to the end of its trailer section."""
            while True:
                line = self._line()
                size = line.split(b";", 1)[0].strip()
                if not re.fullmatch(rb"[0-9A-Fa-f]+", size):
                    raise _BadBody
                upstream.sendall(line)
                if not int(size, 16):
                    break
                self._relay(upstream, int(size, 16) + 2)
            while (line := self._line()) not in (b"\r\n", b"\n"):
                upstream.sendall(line)
            upstream.sendall(line)

        def _line(self) -> bytes:
            line = self.rfile.readline(_PIECE + 1)
            if len(line) > _PIECE or not line.endswith(b"\n"):
                raise _BadBody
            return line

        def _refuse(self, host: str, why: str = "") -> None:
            content = (why or f"{host} is outside the test world").encode()
            self.send_response(403, "Forbidden")
            self.send_header("content-type", "text/plain")
            self.send_header("content-length", str(len(content)))
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(content)
            self.close_connection = True

        do_GET = do_POST = do_PUT = do_PATCH = _forward  # noqa: N815 - BaseHTTPRequestHandler API
        do_DELETE = do_HEAD = do_OPTIONS = _forward  # noqa: N815 - BaseHTTPRequestHandler API

    return Handler
