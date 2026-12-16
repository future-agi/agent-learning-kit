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
from typing import Any, Self
from urllib.parse import urlparse

import httpx

from ..ors_adapter import OrsError
from .manifest import IndexShard, SourceFile

DEFAULT_INDEX_CACHE_BYTES = 512 * 1024 * 1024  # 512 MB disk
DEFAULT_GROUP_CACHE_BYTES = 1024 * 1024 * 1024  # 1 GiB memory
DEFAULT_COLD_LOADS = 2
DEFAULT_LEASE_WAIT_SECONDS = 30.0
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)


class CorpusUnavailable(OrsError):
    """Fixed-text HTTP 503 error for corpus storage/cache failures. Never echoes URLs or headers."""

    def __init__(self, detail: str = "corpus storage unavailable", *, code: str = "corpus_unavailable") -> None:
        super().__init__(503, detail, code=code)


@dataclass(frozen=True)
class CorpusAccess:
    """Where corpus Parquet & shard bytes come from. Exactly one of ``root``, ``urls``, ``base_url`` is set."""

    root: Path | None = None
    urls: Mapping[str, str] | None = None
    base_url: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        set_count = sum(x is not None for x in (self.root, self.urls, self.base_url))
        if set_count != 1:
            raise ValueError("CorpusAccess requires exactly one of root, urls, or base_url")
        if self.base_url is not None and not self.base_url.startswith("https://"):
            raise ValueError("CorpusAccess.base_url must use https://")
        if self.urls is not None:
            for rel, u in self.urls.items():
                if not str(u).startswith("https://"):
                    raise ValueError(f"CorpusAccess.urls[{rel!r}] must use https://")

    def resolve_local(self, rel_path: str) -> Path | None:
        if self.root is None:
            return None
        base = Path(self.root).resolve()
        candidate = (base / rel_path).resolve()
        try:
            candidate.relative_to(base)
        except ValueError as exc:
            raise CorpusUnavailable("corpus path outside root") from exc
        if not candidate.is_file():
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
    return bool(
        addr.is_private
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


def validate_remote_url(url: str, *, resolver: ResolverFn | None = None) -> None:
    """Enforce ``https://``-only and block private/loopback/link-local IPs after DNS resolution (Opus N3)."""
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
        return

    # Resolve hostname and deny if ANY returned IP is non-public.
    resolve_fn = resolver or _default_dns_resolver
    try:
        ips = resolve_fn(host, port)
    except OSError as exc:
        raise CorpusUnavailable("corpus remote host unreachable", code="corpus_unavailable") from exc
    if not ips or any(_is_forbidden_ip(ip) for ip in ips):
        raise CorpusUnavailable("corpus remote URL refused", code="corpus_url_refused")


@dataclass(frozen=True)
class RangeResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


FetcherFn = Callable[[str, Mapping[str, str]], RangeResponse]


def _default_http_fetch(url: str, headers: Mapping[str, str]) -> RangeResponse:
    # Follow redirects manually so Authorization headers are stripped on cross-host redirects
    # and every redirect target is re-validated against SSRF rules.
    current_url = url
    orig_host = urlparse(url).hostname
    with httpx.Client(follow_redirects=False, timeout=30.0) as client:
        for _ in range(5):
            validate_remote_url(current_url)
            req_headers = dict(headers)
            if urlparse(current_url).hostname != orig_host:
                req_headers = {
                    k: v for k, v in req_headers.items() if k.lower() != "authorization"
                }
            resp = client.get(current_url, headers=req_headers)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    break
                current_url = str(resp.url.join(loc))
                continue
            return RangeResponse(
                status=resp.status_code,
                headers=dict(resp.headers),
                body=resp.content,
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
    ) -> None:
        super().__init__()
        self._url = url
        self._size = int(size)
        self._etag = etag
        self._headers = dict(headers) if isinstance(headers, Mapping) else {}
        self._fetcher = fetcher or _default_http_fetch
        self._resolver = resolver
        self._max_retries = max(1, int(max_retries))
        self._backoff = float(backoff_seconds)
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
        validate_remote_url(self._url, resolver=self._resolver)
        expected_len = end_inclusive - start + 1
        req_headers = {
            **self._headers,
            "Range": f"bytes={start}-{end_inclusive}",
        }
        if self._etag:
            req_headers["If-Match"] = self._etag

        last_transport_err: Exception | None = None
        for attempt in range(self._max_retries):
            try:
                resp = self._fetcher(self._url, req_headers)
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
            want = self._size - self._pos
        else:
            want = min(size, self._size - self._pos)
        if want <= 0:
            return b""
        end = self._pos + want - 1
        data = self._fetch_range(self._pos, end)
        self._pos += len(data)
        return data


def open_source_file(
    access: CorpusAccess,
    source: SourceFile,
    *,
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
) -> Any:
    """Open a Parquet source file either from local mount or via strict ``RangeFile``."""
    local = access.resolve_local(source.path)
    if local is not None:
        if local.stat().st_size != source.size:
            raise CorpusUnavailable("corpus source size mismatch")
        return local.open("rb")
    url = access.resolve_url(source.path)
    return RangeFile(
        url,
        size=source.size,
        etag=source.etag,
        headers=access.headers,
        fetcher=fetcher,
        resolver=resolver,
    )


def fetch_shard_bytes(
    access: CorpusAccess,
    shard: IndexShard,
    *,
    fetcher: FetcherFn | None = None,
    resolver: ResolverFn | None = None,
) -> bytes:
    """Fetch compressed shard bytes and verify exact SHA-256 against manifest."""
    local = access.resolve_local(shard.path)
    if local is not None:
        data = local.read_bytes()
    else:
        url = access.resolve_url(shard.path)
        validate_remote_url(url, resolver=resolver)
        fetch_fn = fetcher or _default_http_fetch
        try:
            resp = fetch_fn(url, dict(access.headers))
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


class ShardDiskCache:
    """Disk-backed LRU cache of verified, decompressed SQLite shards keyed by shard SHA-256."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        max_bytes: int | None = None,
    ) -> None:
        if max_bytes is None:
            max_bytes = int(os.environ.get("ALK_CORPUS_INDEX_BYTES", DEFAULT_INDEX_CACHE_BYTES))
        self._max_bytes = max(1, int(max_bytes))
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
            raw_sqlite = gzip.decompress(compressed) if compressed[:2] == b"\x1f\x8b" else compressed
        except OSError as exc:
            raise CorpusUnavailable("corpus shard corrupt gzip") from exc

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

    def __enter__(self) -> Self:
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
    "CorpusAccess",
    "CorpusUnavailable",
    "FetcherFn",
    "RangeFile",
    "RangeResponse",
    "ResolverFn",
    "RowGroupCache",
    "RowGroupLease",
    "ShardDiskCache",
    "fetch_shard_bytes",
    "open_source_file",
    "validate_remote_url",
]
