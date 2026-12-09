"""Pure live-web request guard policy and decision model.

Implements the Lane 3 §4.1 decision table (first match wins) with zero I/O so it can be
shared across CDP Fetch enforcement, `CdpProxy` navigation fast-fail, and unit tests.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlsplit

from fi.alk.harness.browser_environment import BrowserEgressPolicy
from fi.alk.harness.egress_proxy import entry_admits, is_forbidden_ip
from fi.alk.harness.web_hosts import is_ad_tracker_host, is_telemetry_request

_HTTP_SCHEMES = frozenset({"http", "https"})
_INTERNAL_SUBRESOURCE_SCHEMES = frozenset({"data", "blob", "about"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_TELEMETRY_RESOURCE_TYPES = frozenset({"ping", "cspviolationreport"})
_FORBIDDEN_SSRF_HOSTS = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata.azure.internal",
        "metadata.aws.internal",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
# Per WHATWG URL Standard §3.5: a host whose last label is a decimal, octal, or 0x-hex
# number is parsed as an IPv4 address (never resolved as a DNS name).
_NUMBER_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*", re.IGNORECASE | re.ASCII)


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


def _is_forbidden_ssrf_host_name(host: str) -> bool:
    """Return True when ``host`` is a reserved loopback or cloud-metadata hostname."""
    if host in _FORBIDDEN_SSRF_HOSTS:
        return True
    dot = host.find(".")
    while dot != -1:
        if host[dot + 1 :] in _FORBIDDEN_SSRF_HOSTS:
            return True
        dot = host.find(".", dot + 1)
    return False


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
    if not parts or not _NUMBER_LABEL.fullmatch(parts[-1]):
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


def _host_admitted(host: str, allowed_sites: Sequence[str]) -> bool:
    return any(entry_admits(entry, host) for entry in allowed_sites)


def _normalize_url_path(path: str) -> str:
    if not path:
        return "/"
    trailing_slash = path.endswith("/")
    normalized = posixpath.normpath(path)
    normalized = re.sub(r"^/+", "/", normalized)
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    if trailing_slash and not normalized.endswith("/"):
        normalized += "/"
    return normalized


def _normalize_pattern(pattern: str) -> str:
    cleaned = pattern.strip()
    if "://" not in cleaned:
        return cleaned
    scheme, rest = cleaned.split("://", 1)
    authority, sep, path = rest.partition("/")
    norm_scheme = scheme.lower()
    norm_authority = authority.lower().rstrip(".")
    if not sep:
        if norm_authority.endswith("*"):
            return f"{norm_scheme}://{norm_authority}"
        return f"{norm_scheme}://{norm_authority}/"
    return f"{norm_scheme}://{norm_authority}/{path}"


def _matches_write_patterns(
    *,
    scheme: str,
    host: str,
    port: int | None,
    path: str,
    patterns: Sequence[str],
) -> bool:
    if not patterns:
        return False
    host_display = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    authority = (
        f"{host_display}:{port}"
        if port is not None and port != default_port
        else host_display
    )
    target = f"{scheme}://{authority}{_normalize_url_path(path)}"
    for raw_pattern in patterns:
        pattern = _normalize_pattern(raw_pattern)
        if pattern and fnmatch.fnmatchcase(target, pattern):
            return True
    return False


def decide(
    policy: LiveWebPolicy,
    *,
    url: str,
    method: str,
    resource_type: str,
    is_main_frame: bool,
    resolved_ips: Sequence[str] = (),
) -> RequestVerdict:
    """Decide whether a browser request continues or is blocked (first match wins).

    Rule order:
    1. Scheme & SSRF check (applies to every request, including redirect hops);
    2. Top-level Document navigation allowlist under ``STRICT`` / ``TOP_LEVEL_AND_SUBRESOURCES``;
    3. Mutating writes under ``read_only_writes`` (``allowed_write_patterns`` -> telemetry -> block);
    4. Subresources (``STRICT`` allowlist; otherwise ``block_heavy_media`` / ad-tracker drop);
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

    if "\\" in parsed.netloc:
        return RequestVerdict.BLOCK_SSRF

    try:
        port = parsed.port
    except ValueError:
        return RequestVerdict.BLOCK_SSRF
    if port is not None and not (1 <= port <= 65535):
        return RequestVerdict.BLOCK_SSRF

    raw_host = (parsed.hostname or "").strip()
    if not raw_host or ".." in raw_host or raw_host.startswith("."):
        return RequestVerdict.BLOCK_SSRF

    host = raw_host.strip("[]").lower().rstrip(".")
    if not host:
        return RequestVerdict.BLOCK_SSRF

    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            return RequestVerdict.BLOCK_SSRF
        if not host:
            return RequestVerdict.BLOCK_SSRF

    if _is_forbidden_ssrf_host_name(host) or _is_forbidden_host_ip(host):
        return RequestVerdict.BLOCK_SSRF

    for ip in resolved_ips:
        if not isinstance(ip, str) or not ip.strip():
            return RequestVerdict.BLOCK_SSRF
        try:
            if is_forbidden_ip(ip, allow_loopback=False):
                return RequestVerdict.BLOCK_SSRF
        except ValueError:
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
            scheme=scheme,
            host=host,
            port=port,
            path=parsed.path,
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
                return RequestVerdict.BLOCK_NAV
        elif policy.block_heavy_media and (
            norm_rt == "media" or is_ad_tracker_host(host)
        ):
            return RequestVerdict.DROP_SUBRESOURCE

    # Rule 5: Default allow
    return RequestVerdict.CONTINUE
