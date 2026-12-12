"""Pure live-web request guard policy and decision model.

Implements the Lane 3 §4.1 decision table (first match wins) with zero I/O by default
(and optional bounded cached DNS SSRF checking when ``LiveWebPolicy.check_dns=True``)
so it can be shared across CDP Fetch enforcement, `CdpProxy` navigation fast-fail, and
unit tests.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import socket
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from urllib.parse import SplitResult, unquote, urlsplit

from fi.alk.harness.browser_environment import BrowserEgressPolicy
from fi.alk.harness.egress_proxy import (
    FORBIDDEN_SSRF_HOSTS as _FORBIDDEN_SSRF_HOSTS,
    entry_admits,
    is_forbidden_host_name,
    is_forbidden_ip,
    is_numeric_ipv4_host,
)
from fi.alk.harness.web_hosts import is_ad_tracker_host, is_telemetry_request

_HTTP_SCHEMES = frozenset({"http", "https"})
_INTERNAL_SUBRESOURCE_SCHEMES = frozenset({"data", "blob", "about"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_TELEMETRY_RESOURCE_TYPES = frozenset({"ping", "cspviolationreport"})

_DNS_CACHE_MAX_ENTRIES = 512
_DNS_CACHE_TTL_SECONDS = 60.0
_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE: OrderedDict[str, tuple[float, tuple[str, ...]]] = OrderedDict()


class RequestVerdict(str, Enum):
    CONTINUE = "continue"
    BLOCK_NAV = "egress_blocked"
    BLOCK_WRITE = "write_blocked"
    BLOCK_TELEMETRY_WRITE = "telemetry_write_blocked"
    DROP_SUBRESOURCE = "subresource_blocked"
    BLOCK_SSRF = "ssrf_blocked"


@dataclass(frozen=True)
class LiveWebPolicy:
    egress_policy: BrowserEgressPolicy
    allowed_sites: tuple[str, ...] = ()
    read_only_writes: bool = True
    allowed_write_patterns: tuple[str, ...] = ()
    block_heavy_media: bool = True
    check_dns: bool = False


def _is_forbidden_ssrf_host_name(host: str) -> bool:
    """Return True when ``host`` is a reserved loopback, internal, or metadata hostname."""
    return is_forbidden_host_name(host, include_non_public_suffixes=False)


def _is_ip_literal(host: str) -> bool:
    """Return True if ``host`` is an IPv4/IPv6 literal or WHATWG numeric IPv4 host."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return is_numeric_ipv4_host(host)


def _clear_dns_cache() -> None:
    """Clear the bounded DNS resolution cache (primarily for unit tests)."""
    with _DNS_CACHE_LOCK:
        _DNS_CACHE.clear()


def resolve_host_ips(host: str, *, timeout: float = 1.0) -> tuple[str, ...]:
    """Resolve ``host`` to unique IP strings with a bounded TTL LRU cache.

    Catches ``OSError`` and bounds wait time to ``timeout`` seconds, returning ``()``
    on lookup failure or timeout.
    """
    norm_host = (host or "").strip().strip("[]").lower().rstrip(".")
    if not norm_host:
        return ()

    now = time.monotonic()
    with _DNS_CACHE_LOCK:
        cached = _DNS_CACHE.get(norm_host)
        if cached is not None:
            expires_at, ips = cached
            if now < expires_at:
                _DNS_CACHE.move_to_end(norm_host)
                return ips
            _DNS_CACHE.pop(norm_host, None)

    result_holder: list[tuple[str, ...]] = []

    def _lookup() -> None:
        try:
            infos = socket.getaddrinfo(norm_host, None, type=socket.SOCK_STREAM)
        except OSError:
            result_holder.append(())
            return
        ips_seen: list[str] = []
        seen_set: set[str] = set()
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            ip_str = str(sockaddr[0]).split("%", 1)[0]
            if ip_str and ip_str not in seen_set:
                seen_set.add(ip_str)
                ips_seen.append(ip_str)
        result_holder.append(tuple(ips_seen))

    if timeout > 0:
        worker = threading.Thread(
            target=_lookup,
            name="live-web-dns",
            daemon=True,
        )
        worker.start()
        worker.join(timeout=timeout)
        if worker.is_alive() or not result_holder:
            return ()
        resolved = result_holder[0]
    else:
        _lookup()
        resolved = result_holder[0] if result_holder else ()

    if resolved:
        expires_at = time.monotonic() + _DNS_CACHE_TTL_SECONDS
        with _DNS_CACHE_LOCK:
            _DNS_CACHE[norm_host] = (expires_at, resolved)
            _DNS_CACHE.move_to_end(norm_host)
            while len(_DNS_CACHE) > _DNS_CACHE_MAX_ENTRIES:
                _DNS_CACHE.popitem(last=False)

    return resolved


def _parse_ipv4_number(part: str) -> int | None:
    """Parse one WHATWG IPv4 number token (decimal, octal, or ``0x`` hexadecimal)."""
    if not part:
        return None
    if part.startswith(("0x", "0X")):
        digits = part[2:]
        if not digits:
            return 0
        if not all(ch in "0123456789abcdefABCDEF" for ch in digits):
            return None
        return int(digits, 16)
    if len(part) >= 2 and part.startswith("0"):
        if not all(ch in "01234567" for ch in part):
            return None
        return int(part, 8)
    if not part.isascii() or not part.isdigit():
        return None
    return int(part, 10)


def _is_forbidden_host_ip(host: str) -> bool:
    """Return True if ``host`` is a forbidden IP literal (including obfuscated IPv4).

    Delegates CIDR and IPv4-mapped IPv6 classification to ``egress_proxy.is_forbidden_ip``
    with ``allow_loopback=False``. Malformed numeric IPv4 literals fail closed.
    """
    try:
        return is_forbidden_ip(host, allow_loopback=False)
    except ValueError:
        pass

    parts = host.split(".")
    if not parts or not is_numeric_ipv4_host(host):
        return False
    if len(parts) > 4:
        return True

    numbers: list[int] = []
    for part in parts:
        value = _parse_ipv4_number(part)
        if value is None:
            return True
        numbers.append(value)

    for value in numbers[:-1]:
        if value > 255:
            return True
    if numbers[-1] >= 256 ** (5 - len(numbers)):
        return True

    ipv4_int = numbers[-1]
    for idx, value in enumerate(numbers[:-1]):
        ipv4_int += value * (256 ** (3 - idx))
    canonical = str(ipaddress.IPv4Address(ipv4_int))
    return is_forbidden_ip(canonical, allow_loopback=False)


def _extract_http_host_and_port(parsed: SplitResult) -> tuple[str, int | None] | None:
    if "\\" in parsed.netloc:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None

    raw_host = (parsed.hostname or "").strip()
    if not raw_host or ".." in raw_host or raw_host.startswith("."):
        return None

    host = raw_host.strip("[]").lower().rstrip(".")
    if not host:
        return None

    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            return None
        if not host:
            return None

    return host, port


def _any_forbidden_resolved_ip(resolved_ips: Sequence[str]) -> bool:
    for ip in resolved_ips:
        if not isinstance(ip, str) or not ip.strip():
            return True
        try:
            if is_forbidden_ip(ip, allow_loopback=False):
                return True
        except ValueError:
            return True
    return False


def is_ssrf_url(
    url: str,
    *,
    resolved_ips: Sequence[str] | None = None,
) -> bool:
    """Return True when ``url`` (or any of its ``resolved_ips``) is an SSRF target."""
    raw_url = (url or "").strip()
    if not raw_url:
        return True
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return True
    if parsed.scheme.lower() not in _HTTP_SCHEMES:
        return True
    extracted = _extract_http_host_and_port(parsed)
    if extracted is None:
        return True
    host, _port = extracted
    if _is_forbidden_ssrf_host_name(host) or _is_forbidden_host_ip(host):
        return True
    if resolved_ips is not None:
        if not resolved_ips or _any_forbidden_resolved_ip(resolved_ips):
            return True
    return False


def _host_admitted(host: str, allowed_sites: Sequence[str]) -> bool:
    return any(entry_admits(entry, host) for entry in allowed_sites)


def _has_dotdot_segment(path: str) -> bool:
    """Return True if ``path`` contains a ``..`` traversal segment (raw or percent-encoded)."""
    if not path:
        return False
    for candidate in (path, unquote(path)):
        for seg in candidate.replace("\\", "/").split("/"):
            if seg.lower() in {"..", "%2e%2e", "%2e.", ".%2e"}:
                return True
    return False


def _host_matches_pattern(url_host: str, pat_host: str) -> bool:
    """Match ``url_host`` against ``pat_host`` without crossing host boundaries."""
    if not url_host or not pat_host:
        return False
    if pat_host.startswith("*."):
        suffix = pat_host[1:]
        if len(suffix) <= 1 or suffix.startswith(".."):
            return False
        if not any(ch in suffix for ch in "*?["):
            return url_host.endswith(suffix) and len(url_host) > len(suffix)
        return "." in url_host and fnmatch.fnmatchcase(url_host, pat_host)
    if any(ch in pat_host for ch in "*?["):
        return fnmatch.fnmatchcase(url_host, pat_host)
    return url_host == pat_host


def _matches_write_pattern(url: str, pattern: str) -> bool:
    """Return True when ``url`` matches ``pattern`` with strict host/path boundaries."""
    raw_url = (url or "").strip()
    raw_pattern = (pattern or "").strip()
    if not raw_url or not raw_pattern:
        return False

    try:
        url_parsed = urlsplit(raw_url)
        pat_parsed = urlsplit(raw_pattern)
    except ValueError:
        return False

    url_scheme = url_parsed.scheme.lower()
    pat_scheme = pat_parsed.scheme.lower()
    if (
        url_scheme not in _HTTP_SCHEMES
        or pat_scheme not in _HTTP_SCHEMES
        or url_scheme != pat_scheme
    ):
        return False

    for parsed in (url_parsed, pat_parsed):
        if (
            parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
            or "\\" in parsed.netloc
        ):
            return False

    try:
        url_port = url_parsed.port
        pat_port = pat_parsed.port
    except ValueError:
        return False
    if url_port is not None and not (1 <= url_port <= 65535):
        return False
    if pat_port is not None and not (1 <= pat_port <= 65535):
        return False

    raw_url_host = (url_parsed.hostname or "").strip()
    raw_pat_host = (pat_parsed.hostname or "").strip()
    if (
        not raw_url_host
        or not raw_pat_host
        or raw_url_host.startswith(".")
        or ".." in raw_url_host
        or any(ch.isspace() for ch in raw_pat_host)
    ):
        return False

    url_host = raw_url_host.strip("[]").lower().rstrip(".")
    pat_host = raw_pat_host.strip("[]").lower().rstrip(".")
    if not url_host or not pat_host:
        return False

    if not url_host.isascii():
        try:
            url_host = url_host.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            return False
        if not url_host:
            return False

    if not _host_matches_pattern(url_host, pat_host):
        return False

    default_port = 443 if url_scheme == "https" else 80
    effective_url_port = url_port if url_port is not None else default_port
    effective_pat_port = pat_port if pat_port is not None else default_port
    if effective_url_port != effective_pat_port:
        return False

    if _has_dotdot_segment(url_parsed.path):
        return False

    url_path = url_parsed.path or "/"
    pat_path = pat_parsed.path or "/"
    if not fnmatch.fnmatchcase(url_path, pat_path):
        return False

    if pat_parsed.query:
        if not fnmatch.fnmatchcase(url_parsed.query, pat_parsed.query):
            return False

    return True


def _matches_write_patterns(*, url: str, patterns: Sequence[str]) -> bool:
    if not patterns:
        return False
    return any(_matches_write_pattern(url, pattern) for pattern in patterns)


def decide(
    policy: LiveWebPolicy,
    *,
    url: str,
    method: str,
    resource_type: str,
    is_main_frame: bool,
    resolved_ips: Sequence[str] | None = None,
) -> RequestVerdict:
    """Decide whether a browser request continues or is blocked (first match wins).

    Rule order:
    1. Scheme & SSRF check (applies to every request, including redirect hops);
    2. Top-level Document navigation allowlist under ``STRICT`` / ``TOP_LEVEL_AND_SUBRESOURCES``;
    3. Mutating writes under ``read_only_writes`` (``allowed_write_patterns`` -> telemetry -> block);
    4. Subresources (``STRICT`` off-allowlist safe reads -> ``DROP_SUBRESOURCE``, mutating ->
       ``BLOCK_NAV``; otherwise ``block_heavy_media`` / ad-tracker drop);
    5. Default ``CONTINUE``.
    """
    norm_method = (method or "GET").strip().upper()
    norm_rt = (resource_type or "").strip().lower()
    is_main_document = norm_rt == "document" and bool(is_main_frame)

    raw_url = (url or "").strip()
    if not raw_url:
        return RequestVerdict.BLOCK_SSRF

    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return RequestVerdict.BLOCK_SSRF

    scheme = parsed.scheme.lower()

    # Rule 1: Scheme & SSRF
    if scheme not in _HTTP_SCHEMES:
        if norm_rt == "document" or is_main_frame:
            return RequestVerdict.BLOCK_SSRF
        if scheme in _INTERNAL_SUBRESOURCE_SCHEMES:
            return RequestVerdict.CONTINUE
        return RequestVerdict.BLOCK_SSRF

    extracted = _extract_http_host_and_port(parsed)
    if extracted is None:
        return RequestVerdict.BLOCK_SSRF
    host, _port = extracted

    if _is_forbidden_ssrf_host_name(host) or _is_forbidden_host_ip(host):
        return RequestVerdict.BLOCK_SSRF

    effective_resolved_ips: Sequence[str] | None
    if resolved_ips is None:
        if policy.check_dns and not _is_ip_literal(host):
            try:
                effective_resolved_ips = resolve_host_ips(host)
            except OSError:
                return RequestVerdict.BLOCK_SSRF
            if not effective_resolved_ips:
                return RequestVerdict.BLOCK_SSRF
        else:
            effective_resolved_ips = None
    else:
        effective_resolved_ips = resolved_ips

    if is_ssrf_url(raw_url, resolved_ips=effective_resolved_ips):
        return RequestVerdict.BLOCK_SSRF

    # Rule 2: Top-level Document navigation
    if is_main_document and policy.egress_policy in (
        BrowserEgressPolicy.STRICT,
        BrowserEgressPolicy.TOP_LEVEL_AND_SUBRESOURCES,
    ):
        if not _host_admitted(host, policy.allowed_sites):
            return RequestVerdict.BLOCK_NAV

    # Rule 3: Mutating writes under `read_only_writes`
    if policy.read_only_writes and norm_method not in _SAFE_METHODS:
        if _matches_write_patterns(
            url=raw_url,
            patterns=policy.allowed_write_patterns,
        ):
            # Explicit write opt-in falls through to Rule 4 so STRICT egress
            # cannot be bypassed by an overly broad write pattern.
            pass
        elif norm_rt in _TELEMETRY_RESOURCE_TYPES or is_telemetry_request(
            host, parsed.path
        ):
            return RequestVerdict.BLOCK_TELEMETRY_WRITE
        else:
            return RequestVerdict.BLOCK_WRITE

    # Rule 4: Subresources / non-main-frame
    if not is_main_document:
        if policy.egress_policy is BrowserEgressPolicy.STRICT:
            if not _host_admitted(host, policy.allowed_sites):
                if not is_main_frame and norm_method in _SAFE_METHODS:
                    return RequestVerdict.DROP_SUBRESOURCE
                return RequestVerdict.BLOCK_NAV
        elif policy.block_heavy_media and (
            norm_rt == "media" or is_ad_tracker_host(host)
        ):
            return RequestVerdict.DROP_SUBRESOURCE

    # Rule 5: Default allow
    return RequestVerdict.CONTINUE


def build_realtime_guard_js(policy: LiveWebPolicy) -> str:
    """Return a document/worker init script blocking WebSocket/WebTransport/WebRTC/SSE bypasses.

    Chrome's CDP ``Fetch.requestPaused`` does not intercept WebSocket handshakes or WebRTC/WebTransport
    connections, so this script enforces ``policy`` at the JS constructor boundary (keeping original
    constructors strictly private inside the closure).
    """
    import json

    cfg = json.dumps(
        {
            "egressPolicy": policy.egress_policy.value,
            "allowedSites": [
                s.strip().lower().rstrip(".") for s in policy.allowed_sites if s.strip()
            ],
            "readOnlyWrites": bool(policy.read_only_writes),
            "allowedWritePatterns": [
                p.strip() for p in policy.allowed_write_patterns if p.strip()
            ],
            "forbiddenHosts": sorted(_FORBIDDEN_SSRF_HOSTS),
        },
        separators=(",", ":"),
    )
    return (
        "(() => {\n"
        f"  const cfg = {cfg};\n"
        "  const g = typeof globalThis !== 'undefined' ? globalThis : self;\n"
        "  const forbiddenSet = new Set(cfg.forbiddenHosts);\n"
        "  const isPrivateIp = (h) => {\n"
        "    if (!h) return true;\n"
        "    const clean = h.replace(/^\\[|\\]$/g, '').toLowerCase().replace(/\\.+$/, '');\n"
        "    if (!clean) return true;\n"
        "    if (forbiddenSet.has(clean) || clean.startsWith('metadata.') || clean.endsWith('.internal') || clean.endsWith('.localhost') || clean.endsWith('.local') || clean.endsWith('.home.arpa')) return true;\n"
        "    if (clean.includes(':')) {\n"
        "      if (clean === '::' || clean === '::1' || clean.startsWith('::') || clean.startsWith('fe80:') || clean.startsWith('fc') || clean.startsWith('fd') || clean.startsWith('fec') || clean.startsWith('ff') || clean.startsWith('64:ff9b:') || clean.startsWith('100::') || clean.startsWith('2002:') || clean.startsWith('2001:0:') || clean.startsWith('2001:0000:')) return true;\n"
        "    }\n"
        "    const parts = clean.split('.');\n"
        "    const last = parts[parts.length - 1] || '';\n"
        "    if (/^(?:[0-9]+|0x[0-9a-f]*)$/i.test(last)) {\n"
        "      if (parts.length !== 4 || parts.some((p) => !/^(?:0|[1-9][0-9]{0,2})$/.test(p) || Number(p) > 255)) return true;\n"
        "      const a = Number(parts[0]), b = Number(parts[1]), c = Number(parts[2]);\n"
        "      if (a === 0 || a === 10 || a === 127 || a >= 224) return true;\n"
        "      if (a === 100 && b >= 64 && b <= 127) return true;\n"
        "      if (a === 169 && b === 254) return true;\n"
        "      if (a === 172 && b >= 16 && b <= 31) return true;\n"
        "      if (a === 192 && b === 168) return true;\n"
        "      if (a === 192 && b === 0 && c === 0) return true;\n"
        "      if (a === 198 && (b === 18 || b === 19)) return true;\n"
        "    }\n"
        "    return false;\n"
        "  };\n"
        "  const hostAdmitted = (h) => {\n"
        "    const clean = (h || '').replace(/^\\[|\\]$/g, '').toLowerCase().replace(/\\.+$/, '');\n"
        "    return cfg.allowedSites.some((pat) => {\n"
        "      if (pat.startsWith('*.')) {\n"
        "        const base = pat.slice(2);\n"
        "        return clean.endsWith('.' + base);\n"
        "      }\n"
        "      return clean === pat;\n"
        "    });\n"
        "  };\n"
        "  const globToRe = (pat) => new RegExp('^' + pat.replace(/[.+^${}()|[\\]\\\\]/g, '\\\\$&').replace(/\\*/g, '.*').replace(/\\?/g, '.') + '$', 'i');\n"
        "  const writeRes = cfg.allowedWritePatterns.map(globToRe);\n"
        "  const matchesWrite = (u) => writeRes.some((re) => re.test(u));\n"
        "  const deny = (code, kind) => {\n"
        "    const msg = 'Blocked by ALK live-web guard (' + code + '): ' + kind;\n"
        "    if (typeof DOMException === 'function') throw new DOMException(msg, 'SecurityError');\n"
        "    throw new Error(msg);\n"
        "  };\n"
        "  const checkUrl = (rawUrl, kind, isWriteCapable) => {\n"
        "    let parsed;\n"
        "    try {\n"
        "      const base = (typeof location !== 'undefined' && location && location.href) ? location.href : 'https://invalid.invalid/';\n"
        "      parsed = new URL(String(rawUrl), base);\n"
        "    } catch (_e) {\n"
        "      deny('ssrf_blocked', kind);\n"
        "    }\n"
        "    const scheme = (parsed.protocol || '').toLowerCase();\n"
        "    if (scheme !== 'ws:' && scheme !== 'wss:' && scheme !== 'http:' && scheme !== 'https:') deny('ssrf_blocked', kind);\n"
        "    if (isPrivateIp(parsed.hostname)) deny('ssrf_blocked', kind);\n"
        "    if (isWriteCapable && cfg.readOnlyWrites && !matchesWrite(parsed.href)) deny('write_blocked', kind);\n"
        "    if (cfg.egressPolicy === 'strict' && !hostAdmitted(parsed.hostname)) deny('egress_blocked', kind);\n"
        "  };\n"
        "  const sealProtoCtor = (Orig, Guarded) => {\n"
        "    Guarded.prototype = Orig.prototype;\n"
        "    try { Object.defineProperty(Orig.prototype, 'constructor', {value: Guarded, writable: false, configurable: false}); } catch (_e) {}\n"
        "  };\n"
        "  if (typeof g.WebSocket === 'function' && !g.WebSocket.__alkGuarded) {\n"
        "    const OrigWS = g.WebSocket;\n"
        "    function GuardedWebSocket(url, protocols) {\n"
        "      checkUrl(url, 'WebSocket', true);\n"
        "      return arguments.length > 1 ? new OrigWS(url, protocols) : new OrigWS(url);\n"
        "    }\n"
        "    sealProtoCtor(OrigWS, GuardedWebSocket);\n"
        "    GuardedWebSocket.CONNECTING = OrigWS.CONNECTING;\n"
        "    GuardedWebSocket.OPEN = OrigWS.OPEN;\n"
        "    GuardedWebSocket.CLOSING = OrigWS.CLOSING;\n"
        "    GuardedWebSocket.CLOSED = OrigWS.CLOSED;\n"
        "    Object.defineProperty(GuardedWebSocket, '__alkGuarded', {value: true});\n"
        "    try { Object.defineProperty(g, 'WebSocket', {value: GuardedWebSocket, writable: false, configurable: false}); } catch (_e) { g.WebSocket = GuardedWebSocket; }\n"
        "  }\n"
        "  if (typeof g.WebTransport === 'function' && !g.WebTransport.__alkGuarded) {\n"
        "    const OrigWT = g.WebTransport;\n"
        "    function GuardedWebTransport(url, opts) {\n"
        "      checkUrl(url, 'WebTransport', true);\n"
        "      return arguments.length > 1 ? new OrigWT(url, opts) : new OrigWT(url);\n"
        "    }\n"
        "    sealProtoCtor(OrigWT, GuardedWebTransport);\n"
        "    Object.defineProperty(GuardedWebTransport, '__alkGuarded', {value: true});\n"
        "    try { Object.defineProperty(g, 'WebTransport', {value: GuardedWebTransport, writable: false, configurable: false}); } catch (_e) { g.WebTransport = GuardedWebTransport; }\n"
        "  }\n"
        "  if (typeof g.EventSource === 'function' && !g.EventSource.__alkGuarded) {\n"
        "    const OrigES = g.EventSource;\n"
        "    function GuardedEventSource(url, opts) {\n"
        "      checkUrl(url, 'EventSource', false);\n"
        "      return arguments.length > 1 ? new OrigES(url, opts) : new OrigES(url);\n"
        "    }\n"
        "    sealProtoCtor(OrigES, GuardedEventSource);\n"
        "    GuardedEventSource.CONNECTING = OrigES.CONNECTING;\n"
        "    GuardedEventSource.OPEN = OrigES.OPEN;\n"
        "    GuardedEventSource.CLOSED = OrigES.CLOSED;\n"
        "    Object.defineProperty(GuardedEventSource, '__alkGuarded', {value: true});\n"
        "    try { Object.defineProperty(g, 'EventSource', {value: GuardedEventSource, writable: false, configurable: false}); } catch (_e) { g.EventSource = GuardedEventSource; }\n"
        "  }\n"
        "  for (const rtcName of ['RTCPeerConnection', 'webkitRTCPeerConnection']) {\n"
        "    if (typeof g[rtcName] === 'function' && !g[rtcName].__alkGuarded) {\n"
        "      const OrigRTC = g[rtcName];\n"
        "      function GuardedRTCPeerConnection(config) {\n"
        "        if (cfg.readOnlyWrites || cfg.egressPolicy === 'strict') deny('write_blocked', rtcName);\n"
        "        return new OrigRTC(config);\n"
        "      }\n"
        "      sealProtoCtor(OrigRTC, GuardedRTCPeerConnection);\n"
        "      Object.defineProperty(GuardedRTCPeerConnection, '__alkGuarded', {value: true});\n"
        "      try { Object.defineProperty(g, rtcName, {value: GuardedRTCPeerConnection, writable: false, configurable: false}); } catch (_e) { g[rtcName] = GuardedRTCPeerConnection; }\n"
        "    }\n"
        "  }\n"
        "})();"
    )
