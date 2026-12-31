"""On-demand corpus byte access, SSRF-hardened ``RangeFile``, shard disk cache, and leased ``RowGroupCache``.

Security & reliability invariants:
* **Opus N3 SSRF defense:** remote URLs must use ``https://`` and every DNS-resolved IP address
  must be globally routable (private, loopback, link-local, reserved, multicast, and unspecified
  addresses are refused). Local mounts use ``CorpusAccess(root=...)`` explicitly.
* **Strict range integrity:** ``RangeFile`` accepts HTTP **206** only (never 200), validates exact
  ``Content-Range`` against requested range + pinned total size, checks ``If-Match``/``ETag``, and
  checks exact byte count. Identity failures never retry; transient connection errors retry 3 times.
* **Zero credential/URL leakage:** every error raises ``CorpusUnavailable(OrsError)`` (HTTP 503)
  with fixed message text — never containing URLs, signed query strings, or headers.
* **Bounded caches:** ``ShardDiskCache`` verifies SHA-256 before opening ``mode=ro&immutable=1``.
  ``RowGroupCache`` guarantees single-flight loads per key, non-evictable leased entries, bounded
  cold-load concurrency, and 503 ``corpus_cache_busy`` on wait timeout.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import ipaddress
import os
import re
import socket
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx

from ..ors_adapter import OrsError
from .manifest import IndexShard, SourceFile

DEFAULT_INDEX_CACHE_BYTES = 512 * 1024 * 1024  # 512 MB disk
DEFAULT_GROUP_CACHE_BYTES = 1024 * 1024 * 1024  # 1 GiB memory
DEFAULT_COLD_LOADS = 2
DEFAULT_LEASE_WAIT_SECONDS = 30.0
DEFAULT_REQUEST_DEADLINE_SECONDS = 30.0
MAX_RANGE_READ_BYTES = 64 * 1024 * 1024  # 64 MiB cap on RangeFile.read(-1)
DEFAULT_MAX_SHARD_BYTES = 256 * 1024 * 1024  # 256 MiB max compressed shard fetch
DEFAULT_MAX_SHARD_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB max decompressed shard
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)
_CROSS_HOST_ALLOWED_HEADERS: frozenset[str] = frozenset(
    {"range", "if-match", "accept", "accept-encoding"}
)


class CorpusUnavailable(OrsError):
    """Fixed-text HTTP 503 error for corpus storage/cache failures. Never echoes URLs or headers."""

    def __init__(self, detail: str = "corpus storage unavailable", *, code: str = "corpus_unavailable") -> None:
        super().__init__(503, detail, code=code)


@dataclass(frozen=True)
class CorpusAccess:
    """Where corpus Parquet & shard bytes come from.

    At most one of ``root``, ``urls``, or ``base_url`` may be set. When ``allow_remote_sources``
    is ``True`` (the default), a :class:`SourceFile` carrying a pinned ``remote_url`` can be opened
    directly via :class:`RangeFile` even when no local Parquet file exists under ``root`` or when
    none of ``root``/``urls``/``base_url`` is set.
    """

    root: Path | None = None
    urls: Mapping[str, str] | None = None
    base_url: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    allow_remote_sources: bool = True

    def __post_init__(self) -> None:
        set_count = sum(x is not None for x in (self.root, self.urls, self.base_url))
        if set_count > 1:
            raise ValueError("CorpusAccess accepts at most one of root, urls, or base_url")
        if set_count == 0 and not self.allow_remote_sources:
            raise ValueError(
                "CorpusAccess requires one of root, urls, or base_url when allow_remote_sources=False"
            )
        if self.base_url is not None and not self.base_url.startswith("https://"):
            raise ValueError("CorpusAccess.base_url must use https://")
        if self.urls is not None:
            for rel, u in self.urls.items():
                if not str(u).startswith("https://"):
                    raise ValueError(f"CorpusAccess.urls[{rel!r}] must use https://")

    def resolve_local_optional(self, rel_path: str) -> Path | None:
        """Return safe local path if ``root`` is set and file exists; ``None`` if absent."""
        if self.root is None:
            return None
        base = Path(self.root).resolve()
        candidate = (base / rel_path).resolve()
        try:
            candidate.relative_to(base)
        except ValueError as exc:
            raise CorpusUnavailable("corpus path outside root") from exc
        if not candidate.is_file():
            return None
        return candidate

    def resolve_local(self, rel_path: str) -> Path | None:
        if self.root is None:
            return None
        candidate = self.resolve_local_optional(rel_path)
        if candidate is None:
            raise CorpusUnavailable("corpus object missing")
        return candidate

    def resolve_url(self, rel_path: str) -> str:
        if self.urls is not None:
            if rel_path not in self.urls:
                raise CorpusUnavailable("corpus object not granted")
            return str(self.urls[rel_path])
        if self.base_url is not None:
            return f"{self.base_url.rstrip('/')}/{rel_path.lstrip('/')}"
        raise CorpusUnavailable("corpus access has no remote URL")


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None and _is_forbidden_ip(str(addr.ipv4_mapped)):
            return True
        if addr.sixtofour is not None and _is_forbidden_ip(str(addr.sixtofour)):
            return True
        if addr.teredo is not None and any(_is_forbidden_ip(str(inner)) for inner in addr.teredo):
            return True
    return bool(
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


ResolverFn = Callable[[str, int], list[str]]


def _default_dns_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _validate_and_resolve_remote_url(
    url: str, *, resolver: ResolverFn | None = None
) -> tuple[str, int, str]:
    """Validate ``https://`` and public-only IPs once, returning ``(host, port, pinned_ip)``."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        raise CorpusUnavailable("corpus remote URL refused", code="corpus_url_refused")
    host = parsed.hostname
    if not host:
        raise CorpusUnavailable("corpus remote URL refused", code="corpus_url_refused")
    port = parsed.port or 443

    # Direct IP literal check first.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if _is_forbidden_ip(host):
            raise CorpusUnavailable("corpus remote URL refused", code="corpus_url_refused")
        return host, port, host

    # Resolve hostname and deny if ANY returned IP is non-global/forbidden.
    resolve_fn = resolver or _default_dns_resolver
    try:
        ips = resolve_fn(host, port)
    except OSError as exc:
        raise CorpusUnavailable("corpus remote host unreachable", code="corpus_unavailable") from exc
    if not ips or any(_is_forbidden_ip(ip) for ip in ips):
        raise CorpusUnavailable("corpus remote URL refused", code="corpus_url_refused")
    return host, port, str(ips[0])


def validate_remote_url(url: str, *, resolver: ResolverFn | None = None) -> None:
    """Enforce ``https://``-only and block non-global/private/CGNAT/loopback IPs after DNS resolution."""
    _validate_and_resolve_remote_url(url, resolver=resolver)


class _PinnedIPNetworkBackend(httpcore.SyncBackend):
    """Sync network backend that dials only pre-validated IPs, eliminating DNS rebinding."""

    def __init__(self, pinned_ips: Mapping[tuple[str, int], str]) -> None:
        self._pinned_ips = dict(pinned_ips)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        pinned = self._pinned_ips.get((host.lower(), int(port)))
        if pinned is None:
            raise CorpusUnavailable("corpus remote URL refused", code="corpus_url_refused")
        return super().connect_tcp(
            host=pinned,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


class _PinnedIPTransport(httpx.HTTPTransport):
    """``httpx.HTTPTransport`` pinning TCP connects to validated IPs while keeping TLS SNI and Host."""

    def __init__(self, pinned_ips: Mapping[tuple[str, int], str], **kwargs: Any) -> None:
        super().__init__(trust_env=False, **kwargs)
        self._pool._network_backend = _PinnedIPNetworkBackend(pinned_ips)  # type: ignore[attr-defined]


@dataclass(frozen=True)
class RangeResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


@dataclass(frozen=True)
class RemoteObjectMeta:
    """Probed metadata for one remote HTTPS Parquet object."""

    url: str
    final_url: str
    size: int
    etag: str | None = None


FetcherFn = Callable[[str, Mapping[str, str]], RangeResponse]
TransportFactoryFn = Callable[[Mapping[tuple[str, int], str]], httpx.BaseTransport]

_TRANSIENT_PROBE_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


def _parse_retry_after(raw: str | None, *, default: float, cap: float = 15.0) -> float:
    if not raw:
        return min(default, cap)
    try:
        val = float(raw.strip())
        if val > 0:
            return min(val, cap)
    except ValueError:
        pass
    return min(default, cap)


def probe_remote_parquet(
    url: str,
    *,
    headers: Mapping[str, str] = (),  # type: ignore[assignment]
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
    transport_factory: TransportFactoryFn | None = None,
    timeout_seconds: float = DEFAULT_REQUEST_DEADLINE_SECONDS,
    max_retries: int = 4,
    backoff_seconds: float = 0.5,
) -> RemoteObjectMeta:
    """Probe remote HTTPS Parquet ``(final_url, size, etag)`` with SSRF IP pinning & redirect follow.

    When ``fetcher`` is supplied (e.g. in offline tests), issues a single ``Range: bytes=0-0``
    request through ``fetcher`` and reads total size from ``Content-Range`` and ``ETag`` from headers.
    """
    hdrs = dict(headers) if isinstance(headers, Mapping) else {}
    if fetcher is not None:
        validate_remote_url(url, resolver=resolver)
        resp = fetcher(url, {**hdrs, "Range": "bytes=0-0"})
        if resp.status != 206:
            raise CorpusUnavailable("corpus remote probe rejected")
        cr = _header_ci(resp.headers, "Content-Range")
        if not cr:
            raise CorpusUnavailable("corpus response missing Content-Range")
        match = _CONTENT_RANGE_RE.match(cr.strip())
        if not match:
            raise CorpusUnavailable("corpus response malformed Content-Range")
        total = int(match.group(3))
        etag = _header_ci(resp.headers, "ETag")
        return RemoteObjectMeta(
            url=url,
            final_url=url,
            size=total,
            etag=etag.strip() if etag else None,
        )

    orig_host = (urlparse(url).hostname or "").lower()
    attempts = max(1, int(max_retries))
    last_err: Exception | None = None

    for attempt in range(attempts):
        current_url = url
        deadline = time.monotonic() + max(0.05, float(timeout_seconds))
        retry_sleep: float | None = None
        fallback_to_range = False
        try:
            for _ in range(5):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CorpusUnavailable("corpus storage request timed out")

                hop_host, hop_port, pinned_ip = _validate_and_resolve_remote_url(
                    current_url, resolver=resolver
                )
                req_headers = dict(hdrs)
                if hop_host.lower() != orig_host:
                    req_headers = {
                        k: v
                        for k, v in req_headers.items()
                        if k.lower() in _CROSS_HOST_ALLOWED_HEADERS
                    }

                pinned_map = {(hop_host.lower(), hop_port): pinned_ip}
                transport = (
                    transport_factory(pinned_map)
                    if transport_factory is not None
                    else _PinnedIPTransport(pinned_map)
                )
                with httpx.Client(
                    transport=transport,
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(remaining),
                ) as client:
                    resp = client.head(current_url, headers=req_headers)

                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        break
                    current_url = str(resp.url.join(loc))
                    continue

                if resp.status_code in _TRANSIENT_PROBE_STATUSES and attempt + 1 < attempts:
                    retry_sleep = _parse_retry_after(
                        _header_ci(resp.headers, "Retry-After"),
                        default=float(backoff_seconds) * (2**attempt),
                    )
                    break

                if resp.status_code == 405:
                    fallback_to_range = True
                    break

                if resp.status_code != 200:
                    raise CorpusUnavailable("corpus remote probe rejected")

                resp_headers = dict(resp.headers)
                accept_ranges = _header_ci(resp_headers, "Accept-Ranges")
                if accept_ranges is not None and accept_ranges.strip().lower() == "none":
                    raise CorpusUnavailable("corpus remote object does not support byte ranges")

                cl_raw = _header_ci(resp_headers, "Content-Length")
                if cl_raw is None:
                    fallback_to_range = True
                    break
                try:
                    size = int(cl_raw.strip())
                except ValueError as exc:
                    raise CorpusUnavailable("corpus response invalid Content-Length") from exc
                if size <= 0:
                    raise CorpusUnavailable("corpus response invalid Content-Length")
                etag = _header_ci(resp_headers, "ETag")
                return RemoteObjectMeta(
                    url=url,
                    final_url=current_url,
                    size=size,
                    etag=etag.strip() if etag else None,
                )
            else:
                raise CorpusUnavailable("corpus storage redirect limit exceeded")
        except CorpusUnavailable:
            raise
        except (httpx.HTTPError, OSError, TimeoutError) as exc:
            last_err = exc
            if attempt + 1 < attempts and backoff_seconds > 0:
                time.sleep(float(backoff_seconds) * (2**attempt))
            continue

        if retry_sleep is not None:
            time.sleep(retry_sleep)
            continue

        if fallback_to_range:
            # Fallback to 1-byte Range GET to read Content-Range total and ETag.
            r_resp = _default_http_fetch(
                current_url,
                {
                    **(
                        hdrs
                        if (urlparse(current_url).hostname or "").lower() == orig_host
                        else {}
                    ),
                    "Range": "bytes=0-0",
                },
                expected_status=206,
                max_bytes=1,
                deadline_seconds=timeout_seconds,
                resolver=resolver,
                transport_factory=transport_factory,
            )
            cr = _header_ci(r_resp.headers, "Content-Range")
            if not cr:
                raise CorpusUnavailable("corpus response missing Content-Range")
            match = _CONTENT_RANGE_RE.match(cr.strip())
            if not match:
                raise CorpusUnavailable("corpus response malformed Content-Range")
            total = int(match.group(3))
            etag = _header_ci(r_resp.headers, "ETag")
            return RemoteObjectMeta(
                url=url,
                final_url=current_url,
                size=total,
                etag=etag.strip() if etag else None,
            )

        raise CorpusUnavailable("corpus storage redirect limit exceeded")

    raise CorpusUnavailable("corpus storage temporarily unreachable") from last_err


def _default_http_fetch(
    url: str,
    headers: Mapping[str, str],
    *,
    expected_status: int | tuple[int, ...] | None = None,
    expected_content_range: tuple[int, int, int] | None = None,
    expected_etag: str | None = None,
    max_bytes: int | None = None,
    deadline_seconds: float = DEFAULT_REQUEST_DEADLINE_SECONDS,
    resolver: ResolverFn | None = None,
    transport_factory: TransportFactoryFn | None = None,
) -> RangeResponse:
    # Stream responses, validate status/Content-Range/ETag/Content-Length before reading body bytes,
    # pin validated IPs per hop to eliminate DNS rebinding, strip all custom/auth headers on
    # cross-host redirects, and enforce an overall wall-clock deadline + hard byte ceiling.
    current_url = url
    orig_host = (urlparse(url).hostname or "").lower()
    deadline = time.monotonic() + max(0.05, float(deadline_seconds))
    allowed_statuses: tuple[int, ...] | None = (
        (expected_status,) if isinstance(expected_status, int) else expected_status
    )

    for _ in range(5):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CorpusUnavailable("corpus storage request timed out")

        hop_host, hop_port, pinned_ip = _validate_and_resolve_remote_url(
            current_url, resolver=resolver
        )
        req_headers = dict(headers)
        if hop_host.lower() != orig_host:
            req_headers = {
                k: v for k, v in req_headers.items() if k.lower() in _CROSS_HOST_ALLOWED_HEADERS
            }

        pinned_map = {(hop_host.lower(), hop_port): pinned_ip}
        transport = (
            transport_factory(pinned_map)
            if transport_factory is not None
            else _PinnedIPTransport(pinned_map)
        )
        with (
            httpx.Client(
                transport=transport,
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(remaining),
            ) as client,
            client.stream("GET", current_url, headers=req_headers) as resp,
        ):
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    break
                current_url = str(resp.url.join(loc))
                continue

            resp_headers = dict(resp.headers)
            if allowed_statuses is not None and resp.status_code not in allowed_statuses:
                msg = (
                    "corpus range request rejected"
                    if allowed_statuses == (206,)
                    else "corpus shard fetch rejected"
                )
                raise CorpusUnavailable(msg)

            if expected_content_range is not None:
                cr = _header_ci(resp_headers, "Content-Range")
                if not cr:
                    raise CorpusUnavailable("corpus response missing Content-Range")
                match = _CONTENT_RANGE_RE.match(cr.strip())
                if not match:
                    raise CorpusUnavailable("corpus response malformed Content-Range")
                r_start, r_end, r_total = (
                    int(match.group(1)),
                    int(match.group(2)),
                    int(match.group(3)),
                )
                if (r_start, r_end, r_total) != expected_content_range:
                    raise CorpusUnavailable("corpus response Content-Range mismatch")

            if expected_etag is not None:
                resp_etag = _header_ci(resp_headers, "ETag")
                if not resp_etag or _normalize_etag(resp_etag) != _normalize_etag(expected_etag):
                    raise CorpusUnavailable("corpus object ETag mismatch")

            if max_bytes is not None:
                cl_raw = _header_ci(resp_headers, "Content-Length")
                if cl_raw is not None:
                    try:
                        cl = int(cl_raw.strip())
                    except ValueError as exc:
                        raise CorpusUnavailable("corpus response invalid Content-Length") from exc
                    if cl < 0 or cl > max_bytes:
                        raise CorpusUnavailable("corpus response exceeds byte limit")

            buf = bytearray()
            chunk_size = 16384 if max_bytes is None else min(16384, max(1024, max_bytes + 1))
            for chunk in resp.iter_bytes(chunk_size=chunk_size):
                if time.monotonic() > deadline:
                    raise CorpusUnavailable("corpus storage request timed out")
                if max_bytes is not None and len(buf) + len(chunk) > max_bytes:
                    raise CorpusUnavailable("corpus response exceeds byte limit")
                buf.extend(chunk)

            return RangeResponse(
                status=resp.status_code,
                headers=resp_headers,
                body=bytes(buf),
            )
    raise CorpusUnavailable("corpus storage redirect limit exceeded")


def _header_ci(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


def _normalize_etag(etag: str) -> str:
    return etag.strip().strip('"')


class RangeFile(io.RawIOBase):
    """Seekable read-only ``io.RawIOBase`` backed by strict HTTP 206 Range requests.

    Designed to be passed directly to ``pyarrow.parquet.ParquetFile``.
    """

    def __init__(
        self,
        url: str,
        *,
        size: int,
        etag: str | None = None,
        headers: Mapping[str, str] = (),  # type: ignore[assignment]
        fetcher: FetcherFn | None = None,
        resolver: ResolverFn | None = None,
        max_retries: int = 3,
        backoff_seconds: float = 0.25,
        max_read_bytes: int = MAX_RANGE_READ_BYTES,
        timeout_seconds: float = DEFAULT_REQUEST_DEADLINE_SECONDS,
    ) -> None:
        super().__init__()
        self._url = url
        self._size = int(size)
        self._etag = etag
        self._headers = dict(headers) if isinstance(headers, Mapping) else {}
        self._custom_fetcher = fetcher
        self._fetcher = fetcher or _default_http_fetch
        self._resolver = resolver
        self._max_retries = max(1, int(max_retries))
        self._backoff = float(backoff_seconds)
        self._max_read_bytes = max(1, int(max_read_bytes))
        self._timeout_seconds = float(timeout_seconds)
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._size + offset
        else:
            raise ValueError(f"unsupported whence {whence}")
        if target < 0:
            raise ValueError("negative seek position")
        self._pos = target
        return self._pos

    def _fetch_range(self, start: int, end_inclusive: int) -> bytes:
        expected_len = end_inclusive - start + 1
        req_headers = {
            **self._headers,
            "Range": f"bytes={start}-{end_inclusive}",
        }
        if self._etag:
            req_headers["If-Match"] = self._etag

        if self._custom_fetcher is not None:
            validate_remote_url(self._url, resolver=self._resolver)

        last_transport_err: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                if self._custom_fetcher is not None:
                    resp = self._custom_fetcher(self._url, req_headers)
                else:
                    resp = _default_http_fetch(
                        self._url,
                        req_headers,
                        expected_status=206,
                        expected_content_range=(start, end_inclusive, self._size),
                        expected_etag=self._etag,
                        max_bytes=expected_len,
                        deadline_seconds=self._timeout_seconds,
                        resolver=self._resolver,
                    )
            except CorpusUnavailable:
                raise
            except (httpx.HTTPError, OSError, TimeoutError) as exc:
                last_transport_err = exc
                if attempt + 1 < self._max_retries and self._backoff > 0:
                    time.sleep(self._backoff * (2**attempt))
                continue
            except Exception as exc:
                raise CorpusUnavailable("corpus range fetch failed") from exc

            # Status MUST be exactly 206 (never accept 200 full-object download).
            if resp.status != 206:
                raise CorpusUnavailable("corpus range request rejected")

            # Content-Range MUST match requested bounds and pinned total size.
            cr = _header_ci(resp.headers, "Content-Range")
            if not cr:
                raise CorpusUnavailable("corpus response missing Content-Range")
            match = _CONTENT_RANGE_RE.match(cr.strip())
            if not match:
                raise CorpusUnavailable("corpus response malformed Content-Range")
            r_start, r_end, r_total = int(match.group(1)), int(match.group(2)), int(match.group(3))
            if r_start != start or r_end != end_inclusive or r_total != self._size:
                raise CorpusUnavailable("corpus response Content-Range mismatch")

            # ETag MUST match pinned ETag when set (identity failure never retries).
            if self._etag:
                resp_etag = _header_ci(resp.headers, "ETag")
                if not resp_etag or _normalize_etag(resp_etag) != _normalize_etag(self._etag):
                    raise CorpusUnavailable("corpus object ETag mismatch")

            # Exact byte count check.
            if len(resp.body) != expected_len:
                raise CorpusUnavailable("corpus range response truncated")
            return resp.body

        raise CorpusUnavailable("corpus storage temporarily unreachable") from last_transport_err

    def readinto(self, b: Any) -> int:
        if self._pos >= self._size:
            return 0
        want = len(b)
        if want <= 0:
            return 0
        end = min(self._size - 1, self._pos + want - 1)
        data = self._fetch_range(self._pos, end)
        n = len(data)
        b[:n] = data
        self._pos += n
        return n

    def read(self, size: int | None = -1) -> bytes:
        if self._pos >= self._size:
            return b""
        if size is None or size < 0:
            want = min(self._size - self._pos, self._max_read_bytes)
        else:
            want = min(size, self._size - self._pos)
        if want <= 0:
            return b""
        end = self._pos + want - 1
        data = self._fetch_range(self._pos, end)
        self._pos += len(data)
        return data


def _headers_for_remote_source(access: CorpusAccess, target_url: str) -> Mapping[str, str]:
    """Forward ``access.headers`` only when they target the same host (avoid leaking bucket creds)."""
    if not access.headers:
        return {}
    if access.base_url is None and access.urls is None:
        return access.headers
    target_host = (urlparse(target_url).hostname or "").lower()
    if access.base_url is not None:
        base_host = (urlparse(access.base_url).hostname or "").lower()
        return access.headers if base_host == target_host else {}
    return {}


def open_source_file(
    access: CorpusAccess,
    source: SourceFile,
    *,
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
) -> Any:
    """Open a Parquet source file either from local mount or via strict ``RangeFile``.

    Resolution priority:
    1. Local file under ``access.root`` (if ``access.root`` is set and the file exists on disk).
    2. Explicit per-file grant in ``access.urls[source.path]``.
    3. Pinned ``source.remote_url`` when ``access.allow_remote_sources`` is ``True``.
    4. ``access.base_url / source.path``.
    """
    local = access.resolve_local_optional(source.path)
    if local is not None:
        if local.stat().st_size != source.size:
            raise CorpusUnavailable("corpus source size mismatch")
        return local.open("rb")

    if access.urls is not None and source.path in access.urls:
        url = str(access.urls[source.path])
        req_headers: Mapping[str, str] = access.headers
    elif source.remote_url is not None and access.allow_remote_sources:
        url = source.remote_url
        req_headers = _headers_for_remote_source(access, url)
    elif access.root is not None:
        raise CorpusUnavailable("corpus object missing")
    else:
        url = access.resolve_url(source.path)
        req_headers = access.headers

    return RangeFile(
        url,
        size=source.size,
        etag=source.etag,
        headers=req_headers,
        fetcher=fetcher,
        resolver=resolver,
    )


def fetch_shard_bytes(
    access: CorpusAccess,
    shard: IndexShard,
    *,
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
    max_shard_bytes: int = DEFAULT_MAX_SHARD_BYTES,
    timeout_seconds: float = DEFAULT_REQUEST_DEADLINE_SECONDS,
) -> bytes:
    """Fetch compressed shard bytes with bounded streaming and verify exact SHA-256 against manifest."""
    if shard.size > max_shard_bytes:
        raise CorpusUnavailable("corpus shard exceeds byte limit")
    local = access.resolve_local(shard.path)
    if local is not None:
        if local.stat().st_size != shard.size:
            raise CorpusUnavailable("corpus shard size mismatch")
        data = local.read_bytes()
    else:
        url = access.resolve_url(shard.path)
        try:
            if fetcher is not None:
                validate_remote_url(url, resolver=resolver)
                resp = fetcher(url, dict(access.headers))
            else:
                resp = _default_http_fetch(
                    url,
                    dict(access.headers),
                    expected_status=(200, 206),
                    max_bytes=min(shard.size, max_shard_bytes),
                    deadline_seconds=timeout_seconds,
                    resolver=resolver,
                )
        except CorpusUnavailable:
            raise
        except Exception as exc:
            raise CorpusUnavailable("corpus shard fetch failed") from exc
        if resp.status not in (200, 206):
            raise CorpusUnavailable("corpus shard fetch rejected")
        data = resp.body

    if len(data) != shard.size:
        raise CorpusUnavailable("corpus shard size mismatch")
    actual = hashlib.sha256(data).hexdigest()
    if actual != shard.sha256:
        raise CorpusUnavailable("corpus shard sha256 mismatch")
    return data


def _decompress_gzip_bounded(compressed: bytes, *, max_bytes: int) -> bytes:
    out = bytearray()
    with gzip.GzipFile(fileobj=io.BytesIO(compressed), mode="rb") as gz:
        while True:
            chunk = gz.read(65536)
            if not chunk:
                break
            if len(out) + len(chunk) > max_bytes:
                raise CorpusUnavailable("corpus shard exceeds uncompressed size limit")
            out.extend(chunk)
    return bytes(out)


class ShardDiskCache:
    """Disk-backed LRU cache of verified, decompressed SQLite shards keyed by shard SHA-256."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        max_bytes: int | None = None,
        max_uncompressed_bytes: int = DEFAULT_MAX_SHARD_UNCOMPRESSED_BYTES,
    ) -> None:
        if max_bytes is None:
            max_bytes = int(os.environ.get("ALK_CORPUS_INDEX_BYTES", DEFAULT_INDEX_CACHE_BYTES))
        self._max_bytes = max(1, int(max_bytes))
        self._max_uncompressed_bytes = max(1, int(max_uncompressed_bytes))
        self._owned_tmp: tempfile.TemporaryDirectory[str] | None = None
        if cache_dir is None:
            self._owned_tmp = tempfile.TemporaryDirectory(prefix="alk-corpus-shards-")
            self._dir = Path(self._owned_tmp.name)
        else:
            self._dir = Path(cache_dir)
            self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, tuple[Path, int]] = OrderedDict()
        self._bytes = 0

    def get_or_load(
        self,
        shard: IndexShard,
        loader: Callable[[], bytes],
    ) -> Path:
        """Return path to a verified decompressed SQLite shard on disk."""
        key = shard.sha256
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None and hit[0].is_file():
                self._entries.move_to_end(key)
                return hit[0]

        compressed = loader()
        actual = hashlib.sha256(compressed).hexdigest()
        if actual != shard.sha256:
            raise CorpusUnavailable("corpus shard sha256 mismatch")
        try:
            raw_sqlite = (
                _decompress_gzip_bounded(compressed, max_bytes=self._max_uncompressed_bytes)
                if compressed[:2] == b"\x1f\x8b"
                else compressed
            )
        except CorpusUnavailable:
            raise
        except OSError as exc:
            raise CorpusUnavailable("corpus shard corrupt gzip") from exc
        if len(raw_sqlite) > self._max_uncompressed_bytes:
            raise CorpusUnavailable("corpus shard exceeds uncompressed size limit")

        dest = self._dir / f"{key}.sqlite"
        size = len(raw_sqlite)
        with self._lock:
            if key in self._entries and self._entries[key][0].is_file():
                self._entries.move_to_end(key)
                return self._entries[key][0]
            tmp_path = self._dir / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp"
            tmp_path.write_bytes(raw_sqlite)
            os.replace(tmp_path, dest)
            self._entries[key] = (dest, size)
            self._bytes += size
            while len(self._entries) > 1 and self._bytes > self._max_bytes:
                old_key, (old_path, old_size) = self._entries.popitem(last=False)
                if old_key == key:
                    self._entries[old_key] = (old_path, old_size)
                    break
                self._bytes -= old_size
                try:
                    old_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return dest

    def close(self) -> None:
        if self._owned_tmp is not None:
            self._owned_tmp.cleanup()
            self._owned_tmp = None


# --- Leased, single-flight RowGroupCache ---------------------------------------------------------


@dataclass
class _CacheEntry:
    value: Any
    nbytes: int
    refcount: int = 0


class RowGroupLease:
    """Active lease pinning one cached row group in memory until ``close()``."""

    def __init__(self, cache: RowGroupCache, key: tuple[Any, ...], value: Any) -> None:
        self._cache = cache
        self._key = key
        self.value = value
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._cache._release(self._key)

    def __enter__(self) -> RowGroupLease:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class _InFlight:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.error: BaseException | None = None


class RowGroupCache:
    """Memory-bounded LRU cache for Parquet row groups with leases and single-flight loading.

    * Leased entries (``refcount > 0``) are never evicted.
    * Concurrent requests for the same key share a single load call.
    * At most ``max_cold_loads`` concurrent cold loads run at once.
    * If active leases fill ``max_bytes``, callers wait up to ``wait_timeout`` seconds and then
      receive ``CorpusUnavailable(503, code='corpus_cache_busy')``.
    """

    def __init__(
        self,
        *,
        max_bytes: int | None = None,
        max_cold_loads: int | None = None,
        wait_timeout: float = DEFAULT_LEASE_WAIT_SECONDS,
    ) -> None:
        if max_bytes is None:
            max_bytes = int(os.environ.get("ALK_CORPUS_GROUP_BYTES", DEFAULT_GROUP_CACHE_BYTES))
        if max_cold_loads is None:
            max_cold_loads = int(os.environ.get("ALK_CORPUS_COLD_LOADS", DEFAULT_COLD_LOADS))
        self._max_bytes = max(1, int(max_bytes))
        self._wait_timeout = float(wait_timeout)
        self._cond = threading.Condition(threading.Lock())
        self._cold_sem = threading.Semaphore(max(1, int(max_cold_loads)))
        self._entries: OrderedDict[tuple[Any, ...], _CacheEntry] = OrderedDict()
        self._inflight: dict[tuple[Any, ...], _InFlight] = {}
        self._bytes = 0

    @property
    def size_bytes(self) -> int:
        with self._cond:
            return self._bytes

    def _evict_unleased_locked(self, needed: int) -> bool:
        """Evict LRU entries with ``refcount == 0`` until ``self._bytes + needed <= self._max_bytes``."""
        if self._bytes + needed <= self._max_bytes:
            return True
        for k in list(self._entries.keys()):
            entry = self._entries[k]
            if entry.refcount > 0:
                continue
            del self._entries[k]
            self._bytes -= entry.nbytes
            if self._bytes + needed <= self._max_bytes:
                return True
        return self._bytes + needed <= self._max_bytes

    def _release(self, key: tuple[Any, ...]) -> None:
        with self._cond:
            entry = self._entries.get(key)
            if entry is not None and entry.refcount > 0:
                entry.refcount -= 1
                self._cond.notify_all()

    def acquire(
        self,
        key: tuple[Any, ...],
        loader: Callable[[], tuple[Any, int]],
    ) -> RowGroupLease:
        """Acquire a lease for ``key``, invoking ``loader() -> (value, nbytes)`` once on miss."""
        deadline = time.monotonic() + self._wait_timeout
        while True:
            inflight_to_wait: _InFlight | None = None
            do_load = False
            with self._cond:
                entry = self._entries.get(key)
                if entry is not None:
                    entry.refcount += 1
                    self._entries.move_to_end(key)
                    return RowGroupLease(self, key, entry.value)
                existing_flight = self._inflight.get(key)
                if existing_flight is not None:
                    inflight_to_wait = existing_flight
                else:
                    flight = _InFlight()
                    self._inflight[key] = flight
                    do_load = True

            if inflight_to_wait is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not inflight_to_wait.event.wait(timeout=remaining):
                    raise CorpusUnavailable("corpus cache busy", code="corpus_cache_busy")
                if inflight_to_wait.error is not None:
                    raise inflight_to_wait.error
                continue

            assert do_load
            loaded_val: Any = None
            loaded_bytes = 0
            err: BaseException | None = None
            try:
                with self._cold_sem:
                    loaded_val, loaded_bytes = loader()
                loaded_bytes = max(1, int(loaded_bytes))
                if loaded_bytes > self._max_bytes:
                    raise CorpusUnavailable(
                        "corpus row group exceeds cache capacity", code="corpus_cache_busy"
                    )
                with self._cond:
                    while not self._evict_unleased_locked(loaded_bytes):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise CorpusUnavailable(
                                "corpus cache busy", code="corpus_cache_busy"
                            )
                        self._cond.wait(timeout=remaining)
                    entry = _CacheEntry(value=loaded_val, nbytes=loaded_bytes, refcount=1)
                    self._entries[key] = entry
                    self._bytes += loaded_bytes
                    self._entries.move_to_end(key)
                    return RowGroupLease(self, key, loaded_val)
            except BaseException as exc:
                err = exc
                raise
            finally:
                with self._cond:
                    finished = self._inflight.pop(key, None)
                    if finished is not None:
                        finished.error = err
                        finished.event.set()
                    self._cond.notify_all()


__all__ = [
    "DEFAULT_COLD_LOADS",
    "DEFAULT_GROUP_CACHE_BYTES",
    "DEFAULT_INDEX_CACHE_BYTES",
    "DEFAULT_LEASE_WAIT_SECONDS",
    "DEFAULT_MAX_SHARD_BYTES",
    "DEFAULT_MAX_SHARD_UNCOMPRESSED_BYTES",
    "DEFAULT_REQUEST_DEADLINE_SECONDS",
    "MAX_RANGE_READ_BYTES",
    "CorpusAccess",
    "CorpusUnavailable",
    "FetcherFn",
    "RangeFile",
    "RangeResponse",
    "RemoteObjectMeta",
    "ResolverFn",
    "RowGroupCache",
    "RowGroupLease",
    "ShardDiskCache",
    "fetch_shard_bytes",
    "open_source_file",
    "probe_remote_parquet",
    "validate_remote_url",
]
