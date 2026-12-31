"""SSRF-safe, token-hygienic HTTPS fetcher for pinned upstream RL environments."""

from __future__ import annotations

import codecs
import hashlib
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import tarfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, Final
from urllib.parse import quote, urljoin, urlsplit

import httpx

from fi.alk._user_agent import with_alk_user_agent
from fi.alk.envkit import hub

from .contracts import (
    SHA40_RE,
    ImportErrorCode,
    SourceKind,
    UpstreamImportError,
    UpstreamProbe,
    UpstreamRef,
)
from .pins import parse_floating_ref

__all__ = [
    "ALLOWED_EXACT_HOSTS",
    "ALLOWED_SUFFIX_HOSTS",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_REDIRECTS",
    "MAX_TOTAL_BYTES",
    "MIRROR_ENV_VAR",
    "HttpFetcher",
    "probe_upstream",
    "redact_text",
    "resolve_floating_ref",
    "resolve_upstream_token",
    "validate_fetch_url",
    "validate_safe_relpath",
]

logger = logging.getLogger(__name__)

MAX_FILE_BYTES: Final[int] = 64 * 1024 * 1024
MAX_TOTAL_BYTES: Final[int] = 200 * 1024 * 1024
MAX_FILES: Final[int] = 20_000
MAX_REDIRECTS: Final[int] = 5
DEFAULT_TIMEOUT_SECONDS: Final[float] = 30.0
MIRROR_ENV_VAR: Final[str] = "ENV_HUB_REGISTRY_MIRROR"
_PARQUET_RANGE_THRESHOLD_BYTES: Final[int] = 16 * 1024 * 1024
_PARQUET_RANGE_TAIL_BYTES: Final[int] = 256 * 1024
_PARQUET_RANGE_CHUNK_BYTES: Final[int] = 4 * 1024 * 1024
_CONTENT_RANGE_RE: Final[re.Pattern[str]] = re.compile(
    r"^bytes\s+(\d+)-(\d+)/(\d+|\*)\Z", re.IGNORECASE
)


class _RangeNotSupportedError(Exception):
    """Raised when an upstream server does not serve HTTP 206 Partial Content."""


class _HttpRangeFile(io.RawIOBase):
    """Seekable, read-only file backed by SSRF-validated HTTP Range requests."""

    def __init__(
        self,
        *,
        size: int,
        fetch_range: Callable[[int, int], bytes],
        tail_prefetch: int = _PARQUET_RANGE_TAIL_BYTES,
        chunk_size: int = _PARQUET_RANGE_CHUNK_BYTES,
    ) -> None:
        self._size = size
        self._pos = 0
        self._fetch_range = fetch_range
        self._tail_prefetch = max(65536, tail_prefetch)
        self._chunk_size = max(65536, chunk_size)
        self._tail_start: int | None = None
        self._tail_bytes: bytes = b""
        self._buf_start: int = 0
        self._buf_bytes: bytes = b""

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
            raise ValueError(f"Unsupported whence: {whence}")
        if target < 0:
            raise ValueError("Cannot seek before start of stream")
        self._pos = min(target, self._size)
        return self._pos

    def _read_exact_slice(self, start: int, length: int) -> bytes:
        end_excl = min(start + length, self._size)
        if start >= end_excl:
            return b""
        # Serve from cached tail if fully contained (Parquet footer / metadata reads).
        if (
            self._tail_start is not None
            and start >= self._tail_start
            and end_excl <= self._size
        ):
            rel = start - self._tail_start
            return self._tail_bytes[rel : rel + (end_excl - start)]
        # Serve from sliding forward read-ahead buffer if fully contained.
        if (
            self._buf_bytes
            and start >= self._buf_start
            and end_excl <= self._buf_start + len(self._buf_bytes)
        ):
            rel = start - self._buf_start
            return self._buf_bytes[rel : rel + (end_excl - start)]
        # Prefetch tail window on first seek near EOF (Parquet magic + footer).
        tail_window_start = max(0, self._size - self._tail_prefetch)
        if self._tail_start is None and start >= tail_window_start:
            self._tail_bytes = self._fetch_range(tail_window_start, self._size - 1)
            self._tail_start = tail_window_start
            rel = start - self._tail_start
            return self._tail_bytes[rel : rel + (end_excl - start)]
        # For large direct reads (e.g. a whole Parquet column chunk or large footer),
        # fetch the exact requested span without inflating the transfer budget.
        need = end_excl - start
        if need >= self._chunk_size:
            return self._fetch_range(start, end_excl - 1)
        # Otherwise populate the bounded forward read-ahead chunk cache.
        fetch_end = min(self._size - 1, start + self._chunk_size - 1)
        data = self._fetch_range(start, fetch_end)
        self._buf_start = start
        self._buf_bytes = data
        return data[:need]

    def readinto(self, b: bytearray | memoryview) -> int:
        if self._pos >= self._size:
            return 0
        view = memoryview(b).cast("B")
        want = min(len(view), self._size - self._pos)
        if want <= 0:
            return 0
        data = self._read_exact_slice(self._pos, want)
        got = len(data)
        view[:got] = data
        self._pos += got
        return got

_HF_EXACT_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "huggingface.co",
        "cdn-lfs.huggingface.co",
        "cdn-lfs-us-1.huggingface.co",
        "cdn-lfs-eu-1.huggingface.co",
    }
)
_HF_SUFFIX_HOSTS: Final[tuple[str, ...]] = (".hf.co",)

_GITHUB_EXACT_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "github.com",
        "api.github.com",
        "raw.githubusercontent.com",
        "codeload.github.com",
        "objects.githubusercontent.com",
        "media.githubusercontent.com",
    }
)

ALLOWED_EXACT_HOSTS: Final[frozenset[str]] = _HF_EXACT_HOSTS | _GITHUB_EXACT_HOSTS
ALLOWED_SUFFIX_HOSTS: Final[tuple[str, ...]] = _HF_SUFFIX_HOSTS

_TOKEN_ENV_VARS: Final[tuple[str, ...]] = (
    "ALK_UPSTREAM_TOKEN",
    "HF_TOKEN",
    "GITHUB_TOKEN",
    hub.HUB_TOKEN_ENV_VAR,
)
_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_DRIVE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z]:")
_SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z", re.ASCII)
_SPLIT_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z", re.ASCII)
_NEXT_LINK_RE: Final[re.Pattern[str]] = re.compile(r'<([^>]+)>;\s*rel="next"')

_FALLBACK_TOKEN_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"',;]+"), r"\1***"),
    (re.compile(r"\b(Bearer\s+)[^\s\"',;]{6,}"), r"\1***"),
    (re.compile(r"\bhf_[A-Za-z0-9_-]{8,}\b"), "***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_-]{8,}\b"), "***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_-]{8,}\b"), "***"),
)

_REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})
_README_MAX_BYTES: Final[int] = 8192
_GITHUB_CODELOAD_MAX_BYTES: Final[int] = 128 * 1024 * 1024
_ROOT_LICENSE_NOTICE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "license",
        "license.md",
        "license.txt",
        "licence",
        "notice",
        "notice.md",
        "notice.txt",
    }
)
_GITHUB_RAW_LICENSE_CANDIDATES: Final[tuple[str, ...]] = (
    "LICENSE",
    "LICENSE.txt",
    "LICENSE.md",
    "LICENCE",
)
_GITHUB_RAW_SUBPATH_PROBE_FILES: Final[tuple[str, ...]] = (
    "README.md",
    "pyproject.toml",
    "data/example.jsonl",
    "data/train.jsonl",
    "data/validation.jsonl",
    "data/test.jsonl",
)
_NON_DATA_JSON_FILENAMES: Final[frozenset[str]] = frozenset(
    {
        "dataset_infos.json",
        "dataset_dict.json",
        "state.json",
        "config.json",
        "manifest.json",
        "package.json",
        "tsconfig.json",
        "images.lock.json",
        "upstream.lock.json",
        "parity_experiment.json",
    }
)
_SPLIT_VARIANT_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:train|test|val|validation|dev)[_-]", re.ASCII
)
_OTHER_SPLIT_SHARD_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:validation|test)-\d+(?:[-_.].*)?\Z", re.ASCII
)

DnsResolver = Callable[[str, int], Sequence[Any]]


def redact_text(
    text: str,
    extra_secrets: Sequence[str] = (),
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Scrub explicit secrets, upstream token env vars, and token patterns from text."""
    candidates: list[str] = [val for val in extra_secrets if isinstance(val, str) and val]
    for env_map in (environ, os.environ):
        if env_map is None:
            continue
        for var_name in _TOKEN_ENV_VARS:
            raw = env_map.get(var_name)
            if isinstance(raw, str) and raw:
                candidates.append(raw)

    ordered = tuple(sorted(set(candidates), key=len, reverse=True))
    cleaned = text
    for secret in ordered:
        cleaned = cleaned.replace(secret, "***")

    cleaned = hub._redact_text_with_secrets(cleaned, ordered)

    for pattern, repl in _FALLBACK_TOKEN_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    # Re-apply exact substring replacement after pattern cleaning in case a secret
    # had unusual characters or was shorter than outbound's threshold.
    for secret in ordered:
        cleaned = cleaned.replace(secret, "***")
    return cleaned


def _is_hf_host(hostname: str) -> bool:
    normalized = hostname.rstrip(".").lower()
    if not normalized:
        return False
    if normalized in _HF_EXACT_HOSTS:
        return True
    return any(
        normalized.endswith(suffix) and len(normalized) > len(suffix)
        for suffix in _HF_SUFFIX_HOSTS
    )


def _is_github_host(hostname: str) -> bool:
    normalized = hostname.rstrip(".").lower()
    return bool(normalized) and normalized in _GITHUB_EXACT_HOSTS


def _host_matches_provider(hostname: str, source_kind: SourceKind | None) -> bool:
    if source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
        return _is_hf_host(hostname)
    if source_kind is SourceKind.GITHUB:
        return _is_github_host(hostname)
    return False


def resolve_upstream_token(
    source_kind: SourceKind | None = None,
    *,
    token: str | None = None,
    environ: Mapping[str, str] | None = None,
    hostname: str | None = None,
) -> str | None:
    """Resolve an upstream bearer token strictly bound to provider and host.

    - ``HF_TOKEN`` is only sent to Hugging Face hosts (``huggingface.co``, ``*.hf.co``, ``cdn-lfs*.huggingface.co``).
    - ``GITHUB_TOKEN`` is only sent to GitHub hosts (``github.com``, ``api.github.com``,
      ``raw.githubusercontent.com``, ``codeload.github.com``, ``objects.githubusercontent.com``,
      ``media.githubusercontent.com``).
    - ``ALK_UPSTREAM_TOKEN`` is only sent to hosts matching the requested ``source_kind``.
    """
    env = os.environ if environ is None else environ
    norm_host = hostname.rstrip(".").lower() if hostname else None

    raw: str | None = None
    if token is not None and token != "":
        if norm_host is None:
            raw = token
        elif source_kind is not None:
            raw = token if _host_matches_provider(norm_host, source_kind) else None
        else:
            raw = token if (_is_hf_host(norm_host) or _is_github_host(norm_host)) else None
    else:
        if norm_host is not None:
            if source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
                var_order: tuple[str, ...] = (
                    ("ALK_UPSTREAM_TOKEN", "HF_TOKEN") if _is_hf_host(norm_host) else ()
                )
            elif source_kind is SourceKind.GITHUB:
                var_order = (
                    ("ALK_UPSTREAM_TOKEN", "GITHUB_TOKEN") if _is_github_host(norm_host) else ()
                )
            elif _is_hf_host(norm_host):
                var_order = ("HF_TOKEN",)
            elif _is_github_host(norm_host):
                var_order = ("GITHUB_TOKEN",)
            else:
                var_order = ()
        elif source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
            var_order = ("ALK_UPSTREAM_TOKEN", "HF_TOKEN")
        elif source_kind is SourceKind.GITHUB:
            var_order = ("ALK_UPSTREAM_TOKEN", "GITHUB_TOKEN")
        else:
            var_order = ()

        for var_name in var_order:
            candidate = env.get(var_name)
            if candidate:
                raw = candidate
                break

    if raw is None or raw == "":
        return None

    if any(ch.isspace() or ord(ch) < 0x21 or ord(ch) > 0x7E for ch in raw):
        raise UpstreamImportError(
            ImportErrorCode.TOKEN_REQUIRED,
            "Upstream auth token is malformed (contains whitespace or control characters).",
            "Export a clean token in HF_TOKEN, GITHUB_TOKEN, or ALK_UPSTREAM_TOKEN and retry.",
            exit_code=2,
        )
    return raw


def validate_safe_relpath(path: str) -> str:
    """Validate that an upstream member path is a clean relative POSIX path."""
    if not isinstance(path, str) or not path:
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe empty upstream path: {path!r}.",
            "Upstream file paths must be non-empty relative POSIX paths.",
            exit_code=2,
        )
    if (
        _CONTROL_CHAR_RE.search(path)
        or "\\" in path
        or path.startswith("/")
        or path.endswith("/")
        or _WINDOWS_DRIVE_RE.match(path) is not None
    ):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe upstream file path: {path!r}.",
            "Refusing absolute paths, backslashes, drive prefixes, or control characters.",
            exit_code=2,
        )

    raw_segments = path.split("/")
    if any(seg in ("", ".", "..") or _WINDOWS_DRIVE_RE.match(seg) is not None for seg in raw_segments):
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Unsafe upstream path traversal or empty segment in {path!r}.",
            "Refusing '..', '.', empty segments, or drive prefixes in upstream paths.",
            exit_code=2,
        )

    parsed = PurePosixPath(path)
    if parsed.is_absolute() or parsed.as_posix() != path:
        raise UpstreamImportError(
            ImportErrorCode.PATH_UNSAFE,
            f"Non-canonical upstream file path: {path!r}.",
            "Upstream file paths must be canonical relative POSIX paths.",
            exit_code=2,
        )
    return path


def _extract_mirror_host(raw_mirror: str | None) -> str | None:
    if not raw_mirror or not raw_mirror.strip():
        return None
    cleaned = raw_mirror.strip()
    parsed = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host or _CONTROL_CHAR_RE.search(host):
        return None
    return host


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        if _is_forbidden_ip(ip.ipv4_mapped):
            return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or not ip.is_global
    )


def _is_host_allowed(
    hostname: str,
    *,
    extra_allowed_hosts: Sequence[str] = (),
) -> bool:
    normalized = hostname.rstrip(".").lower()
    if not normalized:
        return False
    if normalized in ALLOWED_EXACT_HOSTS:
        return True
    if any(normalized == extra.rstrip(".").lower() for extra in extra_allowed_hosts if extra):
        return True
    return any(
        normalized.endswith(suffix) and len(normalized) > len(suffix)
        for suffix in ALLOWED_SUFFIX_HOSTS
    )


def _default_dns_resolver(hostname: str, port: int) -> Sequence[Any]:
    return socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)


def validate_fetch_url(
    url: str,
    *,
    extra_allowed_hosts: Sequence[str] = (),
    dns_resolver: DnsResolver | None = None,
    secrets_to_redact: Sequence[str] = (),
    environ: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """Validate URL against SSRF invariants: HTTPS-only, strict host allowlist, public DNS IPs.

    Returns ``(normalized_url, normalized_hostname)``.
    """
    if not isinstance(url, str) or not url or _CONTROL_CHAR_RE.search(url):
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            "Refusing malformed or control-character fetch URL.",
            "Only clean HTTPS URLs on allowlisted upstream hosts are permitted.",
            exit_code=2,
        )

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            redact_text(f"Invalid fetch URL: {exc}", secrets_to_redact, environ=environ),
            "Provide a valid HTTPS URL on an allowlisted upstream host.",
            exit_code=2,
        ) from exc

    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Refusing non-HTTPS scheme {scheme!r}; only HTTPS fetches are allowed.",
            "All upstream requests must use HTTPS on allowlisted hosts.",
            exit_code=2,
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            "Refusing fetch URL containing embedded userinfo credentials.",
            "Pass authentication exclusively via Authorization headers (HF_TOKEN / GITHUB_TOKEN / ALK_UPSTREAM_TOKEN).",
            exit_code=2,
        )

    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            "Refusing fetch URL with empty hostname.",
            "Provide an HTTPS URL on an allowlisted upstream host.",
            exit_code=2,
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Invalid port in fetch URL: {exc}",
            "Use standard HTTPS port 443.",
            exit_code=2,
        ) from exc

    if port not in (None, 443):
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Refusing non-standard port {port} for host {hostname!r}.",
            "Only standard HTTPS port 443 is permitted.",
            exit_code=2,
        )

    if not _is_host_allowed(hostname, extra_allowed_hosts=extra_allowed_hosts):
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Refusing fetch to non-allowlisted host {hostname!r}.",
            "Only Hugging Face, GitHub, and configured ENV_HUB_REGISTRY_MIRROR hosts are allowed.",
            exit_code=2,
        )

    # Check if hostname itself is a raw IP literal (e.g., if a bad mirror value was set).
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and _is_forbidden_ip(literal_ip):
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Refusing fetch to forbidden IP address {hostname!r}.",
            "Private, loopback, link-local, multicast, unspecified, and reserved IPs are blocked.",
            exit_code=2,
        )

    resolver = dns_resolver if dns_resolver is not None else _default_dns_resolver
    try:
        addrinfos = resolver(hostname, 443)
    except OSError as exc:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            redact_text(
                f"DNS resolution failed for {hostname!r}: {exc}",
                secrets_to_redact,
                environ=environ,
            ),
            "Verify network connectivity and hostname resolution.",
            exit_code=2,
        ) from exc

    if not addrinfos:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"DNS resolution returned no addresses for {hostname!r}.",
            "Verify hostname resolution and retry.",
            exit_code=2,
        )

    for info in addrinfos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise UpstreamImportError(
                ImportErrorCode.FETCH_DENIED,
                f"DNS resolution returned invalid IP {raw_ip!r} for {hostname!r}.",
                "Refusing host with unparseable DNS record.",
                exit_code=2,
            ) from exc
        if _is_forbidden_ip(resolved_ip):
            raise UpstreamImportError(
                ImportErrorCode.FETCH_DENIED,
                f"Refusing fetch to {hostname!r}: DNS resolved to forbidden non-global IP {resolved_ip}.",
                "Private, loopback, link-local (169.254.169.254), multicast, unspecified, and reserved IPs are blocked.",
                exit_code=2,
            )

    return url, hostname


def _normalize_expected_sha256(expected_sha256: str) -> str:
    cleaned = expected_sha256.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:") :]
    if not _SHA256_HEX_RE.fullmatch(cleaned):
        raise UpstreamImportError(
            ImportErrorCode.INTEGRITY_MISMATCH,
            f"Invalid expected sha256 digest format: {expected_sha256!r}.",
            "Supply a 64-character lowercase hex SHA-256 digest.",
            exit_code=2,
        )
    return cleaned


def _quote_posix_path(path: str) -> str:
    return "/".join(quote(part, safe="") for part in path.split("/"))


class HttpFetcher:
    """SSRF-safe, size-bounded HTTPS implementation of the ``Fetcher`` protocol."""

    def __init__(
        self,
        *,
        token: str | None = None,
        environ: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_total_bytes: int = MAX_TOTAL_BYTES,
        max_files: int = MAX_FILES,
        max_redirects: int = MAX_REDIRECTS,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
        dns_resolver: DnsResolver | None = None,
    ) -> None:
        self._explicit_token = token
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self.timeout = timeout
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes
        self.max_files = max_files
        self.max_redirects = max_redirects
        self._dns_resolver = dns_resolver
        self._total_bytes_read = 0
        self._known_sha256: dict[tuple[SourceKind, str, str, str], str] = {}
        self._single_file_subpaths: set[tuple[SourceKind, str, str, str]] = set()
        self._oci_digest_cache: dict[tuple[str, str], str] = {}
        self._github_tar_cache: dict[tuple[str, str, str, str], bytes] = {}
        self._github_tar_listings: dict[tuple[str, str, str], tuple[tuple[str, int], ...]] = {}
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            self._client = httpx.Client(
                follow_redirects=False,
                timeout=timeout,
                transport=transport,
            )

        mirror_host = _extract_mirror_host(self._environ.get(MIRROR_ENV_VAR))
        self._extra_allowed_hosts: tuple[str, ...] = (mirror_host,) if mirror_host else ()

    def __enter__(self) -> HttpFetcher:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def for_hf_only(self) -> HttpFetcher:
        """Return a derived fetcher scoped strictly to Hugging Face credentials.

        Drops any explicit ``token=``, ``ALK_UPSTREAM_TOKEN``, and ``GITHUB_TOKEN`` so
        a GitHub import resolving a referenced Hugging Face dataset never forwards
        GitHub credentials to ``huggingface.co``.
        """
        hf_env: dict[str, str] = {}
        for key in ("HF_TOKEN", MIRROR_ENV_VAR):
            val = self._environ.get(key)
            if val:
                hf_env[key] = val
        return HttpFetcher(
            token=None,
            environ=hf_env,
            timeout=self.timeout,
            max_file_bytes=self.max_file_bytes,
            max_total_bytes=self.max_total_bytes,
            max_files=self.max_files,
            max_redirects=self.max_redirects,
            client=self._client,
            dns_resolver=self._dns_resolver,
        )

    @property
    def total_bytes_read(self) -> int:
        return self._total_bytes_read

    def _secrets(self, active_token: str | None = None) -> tuple[str, ...]:
        vals: list[str] = []
        if self._explicit_token:
            vals.append(self._explicit_token)
        if active_token:
            vals.append(active_token)
        return tuple(vals)

    def _redact(self, message: str, *, active_token: str | None = None) -> str:
        return redact_text(
            message,
            self._secrets(active_token),
            environ=self._environ,
        )

    def _get_bytes_with_headers(
        self,
        url: str,
        *,
        source_kind: SourceKind | None = None,
        max_bytes: int | None = None,
        extra_headers: Mapping[str, str] | None = None,
        count_toward_total: bool = True,
        allow_shard_cap: bool = False,
    ) -> tuple[bytes, httpx.Headers]:
        ceiling = self.max_total_bytes if allow_shard_cap else self.max_file_bytes
        effective_max = ceiling if max_bytes is None else min(max_bytes, ceiling)

        current_url, initial_host = validate_fetch_url(
            url,
            extra_allowed_hosts=self._extra_allowed_hosts,
            dns_resolver=self._dns_resolver,
            secrets_to_redact=self._secrets(),
            environ=self._environ,
        )
        active_token = resolve_upstream_token(
            source_kind,
            token=self._explicit_token,
            environ=self._environ,
            hostname=initial_host,
        )

        redirects = 0
        while True:
            current_url, current_host = validate_fetch_url(
                current_url,
                extra_allowed_hosts=self._extra_allowed_hosts,
                dns_resolver=self._dns_resolver,
                secrets_to_redact=self._secrets(active_token),
                environ=self._environ,
            )

            headers: dict[str, str] = {"Accept": "*/*"}
            if extra_headers:
                headers.update(extra_headers)
            # Never forward bearer token across different hosts/domains on redirect.
            if active_token and current_host == initial_host:
                headers["Authorization"] = f"Bearer {active_token}"
            req_headers = with_alk_user_agent(headers)

            try:
                with self._client.stream(
                    "GET",
                    current_url,
                    headers=req_headers,
                    follow_redirects=False,
                ) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if not location:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                self._redact(
                                    f"Redirect response ({response.status_code}) missing Location header.",
                                    active_token=active_token,
                                ),
                                "Retry later or verify the upstream URL.",
                                exit_code=2,
                            )
                        redirects += 1
                        if redirects > self.max_redirects:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                f"Too many redirects (exceeded limit of {self.max_redirects}).",
                                "Refusing redirect chain exceeding maximum hop count.",
                                exit_code=2,
                            )
                        current_url = urljoin(current_url, location)
                        continue

                    if response.status_code in (401, 403):
                        raise UpstreamImportError(
                            ImportErrorCode.TOKEN_REQUIRED,
                            self._redact(
                                f"Upstream authentication required or access denied (HTTP {response.status_code}) for {current_host}.",
                                active_token=active_token,
                            ),
                            "Export HF_TOKEN, GITHUB_TOKEN, or ALK_UPSTREAM_TOKEN with access to this repository and retry.",
                            exit_code=2,
                        )

                    if response.status_code in (404, 410):
                        raise UpstreamImportError(
                            ImportErrorCode.UPSTREAM_GONE,
                            self._redact(
                                f"Upstream resource not found (HTTP {response.status_code}) on {current_host}.",
                                active_token=active_token,
                            ),
                            "Verify the repository name, pinned 40-char commit SHA, and subpath.",
                            exit_code=2,
                        )

                    if response.status_code >= 400:
                        raise UpstreamImportError(
                            ImportErrorCode.FETCH_DENIED,
                            self._redact(
                                f"Upstream fetch failed with HTTP {response.status_code} on {current_host}.",
                                active_token=active_token,
                            ),
                            "Check upstream availability and retry.",
                            exit_code=2,
                        )

                    content_length_raw = response.headers.get("content-length")
                    if content_length_raw is not None:
                        try:
                            declared_len = int(content_length_raw.strip())
                        except ValueError:
                            declared_len = -1
                        if declared_len > effective_max:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Upstream file size ({declared_len} bytes) exceeds per-file cap ({effective_max} bytes).",
                                "Refuse oversized upstream files above MAX_FILE_BYTES.",
                                exit_code=2,
                            )
                        if (
                            count_toward_total
                            and declared_len >= 0
                            and self._total_bytes_read + declared_len > self.max_total_bytes
                        ):
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Cumulative download size would exceed MAX_TOTAL_BYTES ({self.max_total_bytes} bytes).",
                                "Reduce the imported subset using '#subpath' or stay within size caps.",
                                exit_code=2,
                            )

                    chunks: list[bytes] = []
                    file_bytes = 0
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        file_bytes += len(chunk)
                        if file_bytes > effective_max:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Upstream file exceeded per-file cap ({effective_max} bytes) while streaming.",
                                "Refuse oversized upstream files above MAX_FILE_BYTES.",
                                exit_code=2,
                            )
                        if count_toward_total:
                            if self._total_bytes_read + len(chunk) > self.max_total_bytes:
                                raise UpstreamImportError(
                                    ImportErrorCode.SIZE_LIMIT,
                                    f"Cumulative download size exceeded MAX_TOTAL_BYTES ({self.max_total_bytes} bytes).",
                                    "Reduce the imported subset using '#subpath' or stay within size caps.",
                                    exit_code=2,
                                )
                            self._total_bytes_read += len(chunk)
                        chunks.append(chunk)

                    return b"".join(chunks), response.headers
            except UpstreamImportError:
                raise
            except (httpx.HTTPError, OSError) as exc:
                safe_msg = self._redact(
                    f"Upstream HTTP request failed: {exc}",
                    active_token=active_token,
                )
                logger.warning("Upstream fetch error: %s", safe_msg)
                raise UpstreamImportError(
                    ImportErrorCode.FETCH_DENIED,
                    safe_msg,
                    "Verify network connectivity and upstream host availability.",
                    exit_code=2,
                ) from None

    def _get_json(
        self,
        url: str,
        *,
        source_kind: SourceKind | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[Any, httpx.Headers]:
        req_headers = {"Accept": "application/json"}
        if extra_headers:
            req_headers.update(extra_headers)
        raw, headers = self._get_bytes_with_headers(
            url,
            source_kind=source_kind,
            max_bytes=min(self.max_file_bytes, 32 * 1024 * 1024),
            extra_headers=req_headers,
            count_toward_total=False,
        )
        try:
            return json.loads(raw.decode("utf-8")), headers
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                self._redact(f"Upstream API returned invalid JSON: {exc}"),
                "Verify the upstream endpoint and retry.",
                exit_code=2,
            ) from None

    def _filter_subpath(self, ref: UpstreamRef, raw_path: str) -> str | None:
        clean = validate_safe_relpath(raw_path)
        if not ref.subpath:
            return clean
        if clean == ref.subpath:
            self._single_file_subpaths.add(
                (ref.source_kind, ref.repo, ref.revision, ref.subpath)
            )
            return PurePosixPath(clean).name
        prefix = f"{ref.subpath}/"
        if clean.startswith(prefix):
            return validate_safe_relpath(clean[len(prefix) :])
        return None

    def list_files(self, ref: UpstreamRef) -> Sequence[tuple[str, int]]:
        """List files under a pinned ``UpstreamRef`` respecting ``MAX_FILES``."""
        if ref.source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
            return self._list_hf_files(ref)
        return self._list_github_files(ref)

    def list_files_sample(
        self, ref: UpstreamRef, *, max_items: int = 500
    ) -> Sequence[tuple[str, int]]:
        """List up to ``max_items`` files for metadata probing without tripping MAX_FILES."""
        if ref.source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
            return self._list_hf_files(ref, sample_limit=max_items)
        return self._list_github_files(ref)[:max_items]

    def list_top_level_files(self, ref: UpstreamRef) -> tuple[tuple[str, int], ...]:
        """List non-recursive top-level files under ``ref`` (single HF tree API call)."""
        if ref.source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
            return self._list_hf_files(ref, recursive=False)
        return self._list_github_files(ref)

    def _list_hf_files(
        self,
        ref: UpstreamRef,
        *,
        sample_limit: int | None = None,
        recursive: bool = True,
    ) -> tuple[tuple[str, int], ...]:
        kind_seg = "datasets" if ref.source_kind is SourceKind.HF_DATASET else "spaces"
        base_url = f"https://huggingface.co/api/{kind_seg}/{ref.repo}/tree/{ref.revision}"
        suffix = "?recursive=true" if recursive else ""
        if ref.subpath:
            subpath_url = f"{base_url}/{_quote_posix_path(ref.subpath)}"
            next_url: str | None = f"{subpath_url}{suffix}"
        else:
            next_url = f"{base_url}{suffix}"

        results: list[tuple[str, int]] = []
        seen_pages = 0
        fallback_to_parent = False
        fallback_error: UpstreamImportError | None = None
        while next_url is not None:
            seen_pages += 1
            if seen_pages > 200:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    "Upstream file tree pagination exceeded safety limit.",
                    "Narrow the import using '#subpath'.",
                    exit_code=2,
                )
            try:
                payload, headers = self._get_json(next_url, source_kind=ref.source_kind)
            except UpstreamImportError as exc:
                if (
                    ref.subpath
                    and not fallback_to_parent
                    and seen_pages == 1
                    and exc.code is ImportErrorCode.UPSTREAM_GONE
                ):
                    # Single-file '#subpath' (e.g. '#music.parquet') returns 404 on HF /tree/<rev>/<file>.
                    # Query its parent directory once and let _filter_subpath select the exact file.
                    fallback_to_parent = True
                    fallback_error = exc
                    parent_dir = str(PurePosixPath(ref.subpath).parent)
                    if parent_dir in ("", "."):
                        next_url = base_url
                    else:
                        next_url = f"{base_url}/{_quote_posix_path(parent_dir)}"
                    continue
                raise
            if not isinstance(payload, list):
                raise UpstreamImportError(
                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                    "Hugging Face tree API did not return a JSON list.",
                    "Verify the repository and pinned revision.",
                    exit_code=2,
                )
            for item in payload:
                if not isinstance(item, Mapping):
                    continue
                if item.get("type") != "file":
                    continue
                raw_path = item.get("path")
                if not isinstance(raw_path, str):
                    continue
                rel_path = self._filter_subpath(ref, raw_path)
                if rel_path is None:
                    continue
                size_val = item.get("size", 0)
                size = int(size_val) if isinstance(size_val, int) and not isinstance(size_val, bool) else 0
                lfs = item.get("lfs")
                if isinstance(lfs, Mapping):
                    oid = lfs.get("oid")
                    if isinstance(oid, str) and _SHA256_HEX_RE.fullmatch(oid.lower()):
                        self._known_sha256[
                            (ref.source_kind, ref.repo, ref.revision, rel_path)
                        ] = oid.lower()
                results.append((rel_path, max(0, size)))
                if sample_limit is not None and len(results) >= sample_limit:
                    results.sort(key=lambda pair: pair[0])
                    return tuple(results[:sample_limit])
                if len(results) > self.max_files:
                    raise UpstreamImportError(
                        ImportErrorCode.SIZE_LIMIT,
                        f"Upstream file count exceeded MAX_FILES ({self.max_files}).",
                        "Narrow the imported tree using '#subpath'.",
                        exit_code=2,
                    )

            link_header = headers.get("link", "")
            match = _NEXT_LINK_RE.search(link_header)
            next_url = match.group(1) if match else None

        if fallback_error is not None and not results:
            raise fallback_error

        results.sort(key=lambda pair: pair[0])
        return tuple(results)

    def _list_github_files(self, ref: UpstreamRef) -> tuple[tuple[str, int], ...]:
        url = f"https://api.github.com/repos/{ref.repo}/git/trees/{ref.revision}?recursive=1"
        try:
            payload, _headers = self._get_json(
                url,
                source_kind=SourceKind.GITHUB,
                extra_headers={"Accept": "application/vnd.github+json"},
            )
        except UpstreamImportError as exc:
            if (
                exc.code is ImportErrorCode.TOKEN_REQUIRED
                and "HTTP 401" not in exc.what
            ):
                return self._list_github_files_from_codeload(ref, original_error=exc)
            raise
        if not isinstance(payload, Mapping):
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                "GitHub git trees API did not return a JSON object.",
                "Verify the repository and pinned commit SHA.",
                exit_code=2,
            )
        if payload.get("truncated") is True:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                "GitHub repository tree response was truncated (too many files).",
                "Pin a smaller repository or subset.",
                exit_code=2,
            )
        tree = payload.get("tree")
        if not isinstance(tree, list):
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                "GitHub git trees API response is missing 'tree' list.",
                "Verify the repository and pinned commit SHA.",
                exit_code=2,
            )
        results: list[tuple[str, int]] = []
        for item in tree:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") != "blob":
                continue
            raw_path = item.get("path")
            if not isinstance(raw_path, str):
                continue
            rel_path = self._filter_subpath(ref, raw_path)
            if rel_path is None:
                continue
            size_val = item.get("size", 0)
            size = int(size_val) if isinstance(size_val, int) and not isinstance(size_val, bool) else 0
            results.append((rel_path, max(0, size)))
            if len(results) > self.max_files:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    f"Upstream file count exceeded MAX_FILES ({self.max_files}).",
                    "Narrow the imported tree using '#subpath'.",
                    exit_code=2,
                )
        results.sort(key=lambda pair: pair[0])
        return tuple(results)

    def _list_github_files_from_codeload(
        self,
        ref: UpstreamRef,
        *,
        original_error: UpstreamImportError,
    ) -> tuple[tuple[str, int], ...]:
        """Fallback to ``codeload.github.com`` tar.gz when ``api.github.com`` is rate-limited."""
        listing_key = (ref.repo, ref.revision, ref.subpath)
        cached_listing = self._github_tar_listings.get(listing_key)
        if cached_listing is not None:
            if len(cached_listing) > self.max_files:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    f"Upstream file count exceeded MAX_FILES ({self.max_files}).",
                    "Narrow the imported tree using '#subpath'.",
                    exit_code=2,
                )
            return cached_listing

        tar_url = f"https://codeload.github.com/{ref.repo}/tar.gz/{ref.revision}"
        try:
            tar_bytes, _headers = self._get_bytes_with_headers(
                tar_url,
                source_kind=SourceKind.GITHUB,
                max_bytes=min(self.max_total_bytes, _GITHUB_CODELOAD_MAX_BYTES),
                count_toward_total=False,
                allow_shard_cap=True,
            )
        except UpstreamImportError as fallback_exc:
            if fallback_exc.code in (
                ImportErrorCode.TOKEN_REQUIRED,
                ImportErrorCode.UPSTREAM_GONE,
            ):
                raise original_error from None
            if fallback_exc.code is ImportErrorCode.SIZE_LIMIT and ref.subpath:
                probed = self._list_github_subpath_from_raw(ref)
                if probed:
                    self._github_tar_listings[listing_key] = probed
                    return probed
            raise

        results: list[tuple[str, int]] = []
        cached_bytes = 0
        try:
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tf:
                for member in tf.getmembers():
                    raw_name = member.name
                    if (
                        not isinstance(raw_name, str)
                        or not raw_name
                        or _CONTROL_CHAR_RE.search(raw_name)
                        or "\\" in raw_name
                        or raw_name.startswith("/")
                        or _WINDOWS_DRIVE_RE.match(raw_name) is not None
                    ):
                        raise UpstreamImportError(
                            ImportErrorCode.PATH_UNSAFE,
                            f"Unsafe archive member path in GitHub tar.gz: {raw_name!r}.",
                            "Refusing absolute paths, backslashes, drive prefixes, or control characters.",
                            exit_code=2,
                        )
                    raw_segments = raw_name.split("/")
                    if ".." in raw_segments or any(
                        _WINDOWS_DRIVE_RE.match(seg) is not None for seg in raw_segments
                    ):
                        raise UpstreamImportError(
                            ImportErrorCode.PATH_UNSAFE,
                            f"Unsafe path traversal in GitHub tar.gz member {raw_name!r}.",
                            "Refusing '..' traversal segments in GitHub tar.gz archives.",
                            exit_code=2,
                        )
                    segments = [seg for seg in raw_segments if seg not in ("", ".")]
                    if member.isdir():
                        continue
                    is_special = (
                        member.issym()
                        or member.islnk()
                        or member.isdev()
                        or member.isfifo()
                        or not member.isreg()
                    )
                    if len(segments) < 2:
                        if is_special and not ref.subpath:
                            raise UpstreamImportError(
                                ImportErrorCode.PATH_UNSAFE,
                                f"Symlink or special file not allowed in GitHub tar.gz archive: {raw_name!r}.",
                                "Refusing symlinks, hardlinks, and special files in GitHub tar.gz archives.",
                                exit_code=2,
                            )
                        continue
                    stripped_path = validate_safe_relpath("/".join(segments[1:]))
                    rel_path = self._filter_subpath(ref, stripped_path)
                    is_root_license_or_notice = (
                        "/" not in stripped_path
                        and stripped_path.lower() in _ROOT_LICENSE_NOTICE_NAMES
                    )
                    if rel_path is None and not is_root_license_or_notice:
                        continue
                    if is_special:
                        if rel_path is not None:
                            raise UpstreamImportError(
                                ImportErrorCode.PATH_UNSAFE,
                                f"Symlink or special file not allowed in GitHub tar.gz archive: {raw_name!r}.",
                                "Refusing symlinks, hardlinks, and special files in GitHub tar.gz archives.",
                                exit_code=2,
                            )
                        continue
                    size = max(0, int(member.size))
                    if rel_path is not None:
                        results.append((rel_path, size))
                        if len(results) > self.max_files:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Upstream file count exceeded MAX_FILES ({self.max_files}).",
                                "Narrow the imported tree using '#subpath'.",
                                exit_code=2,
                            )

                    per_file_cap = (
                        self.max_file_bytes
                        if rel_path is not None
                        else min(self.max_file_bytes, 256 * 1024)
                    )
                    remaining_cache = self.max_total_bytes - cached_bytes
                    if size <= per_file_cap and size <= remaining_cache:
                        extracted = tf.extractfile(member)
                        if extracted is not None:
                            max_read = min(per_file_cap, remaining_cache)
                            chunks: list[bytes] = []
                            read_len = 0
                            exceeded = False
                            while True:
                                buf = extracted.read(65536)
                                if not buf:
                                    break
                                read_len += len(buf)
                                if read_len > max_read:
                                    exceeded = True
                                    break
                                chunks.append(buf)
                            if not exceeded:
                                data = b"".join(chunks)
                                cached_bytes += len(data)
                                if rel_path is not None:
                                    self._github_tar_cache[
                                        (ref.repo, ref.revision, ref.subpath, rel_path)
                                    ] = data
                                if is_root_license_or_notice or (
                                    rel_path is not None and stripped_path != rel_path
                                ):
                                    self._github_tar_cache[
                                        (ref.repo, ref.revision, "", stripped_path)
                                    ] = data
        except UpstreamImportError:
            raise
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                self._redact(f"Invalid GitHub tar.gz archive from codeload: {exc}"),
                "Verify the repository and pinned commit SHA.",
                exit_code=2,
            ) from None

        results.sort(key=lambda pair: pair[0])
        listing = tuple(results)
        self._github_tar_listings[listing_key] = listing
        return listing

    def _head_url_size(
        self,
        url: str,
        *,
        source_kind: SourceKind | None = None,
    ) -> int | None:
        """SSRF-validated HEAD probe returning Content-Length (>=0) when present, else None."""
        current_url, initial_host = validate_fetch_url(
            url,
            extra_allowed_hosts=self._extra_allowed_hosts,
            dns_resolver=self._dns_resolver,
            secrets_to_redact=self._secrets(),
            environ=self._environ,
        )
        active_token = resolve_upstream_token(
            source_kind,
            token=self._explicit_token,
            environ=self._environ,
            hostname=initial_host,
        )
        redirects = 0
        while True:
            current_url, current_host = validate_fetch_url(
                current_url,
                extra_allowed_hosts=self._extra_allowed_hosts,
                dns_resolver=self._dns_resolver,
                secrets_to_redact=self._secrets(active_token),
                environ=self._environ,
            )
            headers: dict[str, str] = {"Accept": "*/*"}
            if active_token and current_host == initial_host:
                headers["Authorization"] = f"Bearer {active_token}"
            req_headers = with_alk_user_agent(headers)
            try:
                response = self._client.request(
                    "HEAD",
                    current_url,
                    headers=req_headers,
                    follow_redirects=False,
                )
            except (httpx.HTTPError, OSError):
                return None
            if response.status_code in _REDIRECT_STATUSES:
                location = response.headers.get("location")
                if not location:
                    return None
                redirects += 1
                if redirects > self.max_redirects:
                    return None
                current_url = urljoin(current_url, location.strip())
                continue
            if response.status_code == 405:
                try:
                    data, _hdrs = self._get_bytes_with_headers(
                        current_url,
                        source_kind=source_kind,
                        max_bytes=self.max_file_bytes,
                        count_toward_total=False,
                    )
                    return len(data)
                except UpstreamImportError:
                    return None
            if 200 <= response.status_code < 300:
                raw_len = response.headers.get("content-length")
                if raw_len is not None:
                    try:
                        return max(0, int(raw_len.strip()))
                    except ValueError:
                        return 0
                return 0
            return None

    def _list_github_subpath_from_raw(
        self,
        ref: UpstreamRef,
    ) -> tuple[tuple[str, int], ...]:
        """Probe standard subpath files directly via ``raw.githubusercontent.com`` for large monorepos."""
        if not ref.subpath:
            return ()
        subpath = validate_safe_relpath(ref.subpath)
        found: list[tuple[str, int]] = []
        for rel in _GITHUB_RAW_SUBPATH_PROBE_FILES:
            clean_rel = validate_safe_relpath(rel)
            quoted_path = _quote_posix_path(f"{subpath}/{clean_rel}")
            raw_url = (
                f"https://raw.githubusercontent.com/{ref.repo}/{ref.revision}/{quoted_path}"
            )
            size = self._head_url_size(raw_url, source_kind=SourceKind.GITHUB)
            if size is not None:
                found.append((clean_rel, size))
        found.sort(key=lambda pair: pair[0])
        return tuple(found)

    def resolve_oci_digest(self, raw_image: str, *, mirror: str = "") -> str:
        """Resolve a tagged OCI image reference to an immutable ``sha256:<64hex>`` digest."""
        effective_mirror = mirror.strip() or self._environ.get(MIRROR_ENV_VAR, "").strip()
        cache_key = (raw_image.strip(), effective_mirror)
        cached = self._oci_digest_cache.get(cache_key)
        if cached is not None:
            return cached

        from .oci import resolve_oci_image_digest

        digest = resolve_oci_image_digest(
            raw_image,
            client=self._client,
            mirror=effective_mirror,
            timeout=min(self.timeout, 15.0),
            dns_resolver=self._dns_resolver,
            environ=self._environ,
        )
        self._oci_digest_cache[cache_key] = digest
        return digest

    def _resolve_upstream_path(self, ref: UpstreamRef, clean_path: str) -> str:
        if not ref.subpath:
            return clean_path
        if clean_path == ref.subpath or (
            clean_path == PurePosixPath(ref.subpath).name
            and (ref.source_kind, ref.repo, ref.revision, ref.subpath)
            in self._single_file_subpaths
        ):
            return ref.subpath
        return f"{ref.subpath}/{clean_path}"

    def _resolve_file_url(self, ref: UpstreamRef, path: str) -> tuple[str, str]:
        """Validate ``path`` and build the pinned HTTPS file URL for ``ref``."""
        clean_path = validate_safe_relpath(path)
        upstream_path = self._resolve_upstream_path(ref, clean_path)
        quoted_path = _quote_posix_path(upstream_path)
        if ref.source_kind is SourceKind.HF_DATASET:
            url = f"https://huggingface.co/datasets/{ref.repo}/resolve/{ref.revision}/{quoted_path}"
        elif ref.source_kind is SourceKind.HF_SPACE:
            url = f"https://huggingface.co/spaces/{ref.repo}/resolve/{ref.revision}/{quoted_path}"
        else:
            url = f"https://raw.githubusercontent.com/{ref.repo}/{ref.revision}/{quoted_path}"
        return clean_path, url

    def read_bytes(
        self,
        ref: UpstreamRef,
        path: str,
        *,
        max_bytes: int = MAX_FILE_BYTES,
        expected_sha256: str | None = None,
        allow_shard_cap: bool = False,
    ) -> bytes:
        """Download one file from a pinned ``UpstreamRef`` with size and SHA-256 verification."""
        clean_path, url = self._resolve_file_url(ref, path)

        cached_data: bytes | None = None
        if ref.source_kind is SourceKind.GITHUB and self._github_tar_cache:
            upstream_path = self._resolve_upstream_path(ref, clean_path)
            cached_data = self._github_tar_cache.get(
                (ref.repo, ref.revision, "", upstream_path)
            )
            if cached_data is None:
                cached_data = self._github_tar_cache.get(
                    (ref.repo, ref.revision, ref.subpath, clean_path)
                )
            if cached_data is None and clean_path.upper() in (
                "LICENSE",
                "LICENSE.MD",
                "LICENSE.TXT",
                "COPYING",
                "NOTICE",
                "NOTICE.MD",
                "NOTICE.TXT",
            ):
                cached_data = self._github_tar_cache.get(
                    (ref.repo, ref.revision, "", clean_path)
                )

        if cached_data is not None:
            ceiling = self.max_total_bytes if allow_shard_cap else self.max_file_bytes
            effective_max = min(max_bytes, ceiling)
            if len(cached_data) > effective_max:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    f"Upstream file size ({len(cached_data)} bytes) exceeds per-file cap ({effective_max} bytes).",
                    "Refuse oversized upstream files above MAX_FILE_BYTES.",
                    exit_code=2,
                )
            if self._total_bytes_read + len(cached_data) > self.max_total_bytes:
                raise UpstreamImportError(
                    ImportErrorCode.SIZE_LIMIT,
                    f"Cumulative download size would exceed MAX_TOTAL_BYTES ({self.max_total_bytes} bytes).",
                    "Reduce the imported subset using '#subpath' or stay within size caps.",
                    exit_code=2,
                )
            self._total_bytes_read += len(cached_data)
            data = cached_data
        else:
            data, _headers = self._get_bytes_with_headers(
                url,
                source_kind=ref.source_kind,
                max_bytes=max_bytes,
                count_toward_total=True,
                allow_shard_cap=allow_shard_cap,
            )

        target_sha = expected_sha256
        if target_sha is None:
            target_sha = self._known_sha256.get(
                (ref.source_kind, ref.repo, ref.revision, clean_path)
            )
        if target_sha is not None:
            expected_hex = _normalize_expected_sha256(target_sha)
            actual_hex = hashlib.sha256(data).hexdigest()
            if not secrets.compare_digest(actual_hex, expected_hex):
                raise UpstreamImportError(
                    ImportErrorCode.INTEGRITY_MISMATCH,
                    f"SHA-256 mismatch for {clean_path!r}: expected {expected_hex}, got {actual_hex}.",
                    "Refusing corrupted or substituted upstream file bytes.",
                    exit_code=2,
                )

        return data

    def _stream_jsonl_rows(
        self,
        ref: UpstreamRef,
        rel_path: str,
        *,
        remaining: int | None,
    ) -> Iterator[Mapping[str, Any]]:
        """Stream JSONL rows over SSRF-validated HTTP, stopping immediately at ``remaining``."""
        _clean_path, url = self._resolve_file_url(ref, rel_path)

        current_url, initial_host = validate_fetch_url(
            url,
            extra_allowed_hosts=self._extra_allowed_hosts,
            dns_resolver=self._dns_resolver,
            secrets_to_redact=self._secrets(),
            environ=self._environ,
        )
        active_token = resolve_upstream_token(
            ref.source_kind,
            token=self._explicit_token,
            environ=self._environ,
            hostname=initial_host,
        )
        redirects = 0
        while True:
            current_url, current_host = validate_fetch_url(
                current_url,
                extra_allowed_hosts=self._extra_allowed_hosts,
                dns_resolver=self._dns_resolver,
                secrets_to_redact=self._secrets(active_token),
                environ=self._environ,
            )
            headers: dict[str, str] = {"Accept": "*/*"}
            if active_token and current_host == initial_host:
                headers["Authorization"] = f"Bearer {active_token}"
            req_headers = with_alk_user_agent(headers)
            try:
                with self._client.stream(
                    "GET", current_url, headers=req_headers, follow_redirects=False
                ) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        redirects += 1
                        if redirects > self.max_redirects:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                f"Too many redirects (>{self.max_redirects}) fetching {rel_path!r}.",
                                "Check upstream redirect chain.",
                                exit_code=2,
                            )
                        location = response.headers.get("location")
                        if not location:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                "Upstream redirect response missing Location header.",
                                "Retry or inspect the upstream URL.",
                                exit_code=2,
                            )
                        current_url = urljoin(current_url, location.strip())
                        continue
                    if response.status_code in (401, 403):
                        raise UpstreamImportError(
                            ImportErrorCode.TOKEN_REQUIRED,
                            self._redact(
                                f"Upstream authentication required (HTTP {response.status_code}) for {current_host}.",
                                active_token=active_token,
                            ),
                            "Export HF_TOKEN or GITHUB_TOKEN and retry.",
                            exit_code=2,
                        )
                    if response.status_code in (404, 410):
                        raise UpstreamImportError(
                            ImportErrorCode.UPSTREAM_GONE,
                            f"Upstream resource not found (HTTP {response.status_code}) on {current_host}.",
                            "Verify repo and commit SHA.",
                            exit_code=2,
                        )
                    if response.status_code >= 400:
                        raise UpstreamImportError(
                            ImportErrorCode.FETCH_DENIED,
                            f"Upstream fetch failed with HTTP {response.status_code} on {current_host}.",
                            "Check upstream availability.",
                            exit_code=2,
                        )
                    buf = bytearray()
                    line_no = 0
                    yielded = 0
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        if self._total_bytes_read + len(chunk) > self.max_total_bytes:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Cumulative download size exceeded MAX_TOTAL_BYTES ({self.max_total_bytes} bytes).",
                                "Reduce the imported subset using '#subpath' or stay within size caps.",
                                exit_code=2,
                            )
                        self._total_bytes_read += len(chunk)
                        buf.extend(chunk)
                        while True:
                            nl = buf.find(b"\n")
                            if nl < 0:
                                break
                            raw_line = bytes(buf[:nl])
                            del buf[: nl + 1]
                            line_no += 1
                            try:
                                stripped = raw_line.decode("utf-8").strip()
                            except UnicodeDecodeError as exc:
                                raise UpstreamImportError(
                                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                                    f"Invalid UTF-8 encoding in {rel_path!r}: {exc}",
                                    "Verify the upstream JSONL split is valid UTF-8.",
                                    exit_code=2,
                                ) from None
                            if not stripped:
                                continue
                            try:
                                row = json.loads(stripped)
                            except json.JSONDecodeError as exc:
                                raise UpstreamImportError(
                                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                                    f"Invalid JSON on line {line_no} of {rel_path!r}: {exc}",
                                    "Verify the upstream JSONL split format.",
                                    exit_code=2,
                                ) from None
                            if not isinstance(row, Mapping):
                                raise UpstreamImportError(
                                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                                    f"Expected JSON object row in {rel_path!r}.",
                                    "Verify the upstream JSONL split format.",
                                    exit_code=2,
                                )
                            yield row
                            yielded += 1
                            if remaining is not None and yielded >= remaining:
                                return
                    if buf:
                        line_no += 1
                        try:
                            stripped = bytes(buf).decode("utf-8").strip()
                        except UnicodeDecodeError as exc:
                            raise UpstreamImportError(
                                ImportErrorCode.FORMAT_UNRECOGNIZED,
                                f"Invalid UTF-8 encoding in {rel_path!r}: {exc}",
                                "Verify the upstream JSONL split is valid UTF-8.",
                                exit_code=2,
                            ) from None
                        if stripped:
                            try:
                                row = json.loads(stripped)
                            except json.JSONDecodeError as exc:
                                raise UpstreamImportError(
                                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                                    f"Invalid JSON on line {line_no} of {rel_path!r}: {exc}",
                                    "Verify the upstream JSONL split format.",
                                    exit_code=2,
                                ) from None
                            if not isinstance(row, Mapping):
                                raise UpstreamImportError(
                                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                                    f"Expected JSON object row in {rel_path!r}.",
                                    "Verify the upstream JSONL split format.",
                                    exit_code=2,
                                )
                            yield row
                    return
            except UpstreamImportError:
                raise
            except httpx.HTTPError as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FETCH_DENIED,
                    self._redact(
                        f"Network error fetching {current_host}: {exc}",
                        active_token=active_token,
                    ),
                    "Check network connectivity and retry.",
                    exit_code=2,
                ) from None

    def _stream_json_array_rows(
        self,
        ref: UpstreamRef,
        rel_path: str,
        *,
        remaining: int | None,
    ) -> Iterator[Mapping[str, Any]]:
        """Stream rows from a top-level JSON array ``[{...}, ...]`` over SSRF-validated HTTPS."""
        _clean_path, url = self._resolve_file_url(ref, rel_path)

        current_url, initial_host = validate_fetch_url(
            url,
            extra_allowed_hosts=self._extra_allowed_hosts,
            dns_resolver=self._dns_resolver,
            secrets_to_redact=self._secrets(),
            environ=self._environ,
        )
        active_token = resolve_upstream_token(
            ref.source_kind,
            token=self._explicit_token,
            environ=self._environ,
            hostname=initial_host,
        )
        redirects = 0
        while True:
            current_url, current_host = validate_fetch_url(
                current_url,
                extra_allowed_hosts=self._extra_allowed_hosts,
                dns_resolver=self._dns_resolver,
                secrets_to_redact=self._secrets(active_token),
                environ=self._environ,
            )
            headers: dict[str, str] = {"Accept": "*/*"}
            if active_token and current_host == initial_host:
                headers["Authorization"] = f"Bearer {active_token}"
            req_headers = with_alk_user_agent(headers)
            try:
                with self._client.stream(
                    "GET", current_url, headers=req_headers, follow_redirects=False
                ) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        redirects += 1
                        if redirects > self.max_redirects:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                f"Too many redirects (>{self.max_redirects}) fetching {rel_path!r}.",
                                "Check upstream redirect chain.",
                                exit_code=2,
                            )
                        location = response.headers.get("location")
                        if not location:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                "Upstream redirect response missing Location header.",
                                "Retry or inspect the upstream URL.",
                                exit_code=2,
                            )
                        current_url = urljoin(current_url, location.strip())
                        continue
                    if response.status_code in (401, 403):
                        raise UpstreamImportError(
                            ImportErrorCode.TOKEN_REQUIRED,
                            self._redact(
                                f"Upstream authentication required (HTTP {response.status_code}) for {current_host}.",
                                active_token=active_token,
                            ),
                            "Export HF_TOKEN or GITHUB_TOKEN and retry.",
                            exit_code=2,
                        )
                    if response.status_code in (404, 410):
                        raise UpstreamImportError(
                            ImportErrorCode.UPSTREAM_GONE,
                            f"Upstream resource not found (HTTP {response.status_code}) on {current_host}.",
                            "Verify repo and commit SHA.",
                            exit_code=2,
                        )
                    if response.status_code >= 400:
                        raise UpstreamImportError(
                            ImportErrorCode.FETCH_DENIED,
                            f"Upstream fetch failed with HTTP {response.status_code} on {current_host}.",
                            "Check upstream availability.",
                            exit_code=2,
                        )

                    utf8_decoder = codecs.getincrementaldecoder("utf-8")("strict")
                    json_decoder = json.JSONDecoder()
                    text_buf = ""
                    pos = 0
                    started = False
                    single_object = False
                    expect_comma = False
                    done = False
                    yielded = 0

                    def _drain(*, eof: bool) -> Iterator[Mapping[str, Any]]:
                        nonlocal text_buf, pos, started, single_object, expect_comma, done, yielded
                        length = len(text_buf)
                        while True:
                            while pos < length and text_buf[pos] in " \t\r\n":
                                pos += 1
                            if done:
                                if eof and pos < length:
                                    raise UpstreamImportError(
                                        ImportErrorCode.FORMAT_UNRECOGNIZED,
                                        f"Trailing garbage after JSON payload in {rel_path!r}.",
                                        "Verify the upstream JSON split format.",
                                        exit_code=2,
                                    )
                                return
                            if pos >= length:
                                if eof:
                                    raise UpstreamImportError(
                                        ImportErrorCode.FORMAT_UNRECOGNIZED,
                                        f"Truncated or empty JSON payload in {rel_path!r}.",
                                        "Verify the upstream JSON split format.",
                                        exit_code=2,
                                    )
                                return
                            if not started:
                                ch = text_buf[pos]
                                if ch == "[":
                                    started = True
                                    pos += 1
                                    continue
                                if ch == "{":
                                    started = True
                                    single_object = True
                                else:
                                    raise UpstreamImportError(
                                        ImportErrorCode.FORMAT_UNRECOGNIZED,
                                        f"Expected JSON array or object in {rel_path!r}.",
                                        "Verify the upstream JSON split format.",
                                        exit_code=2,
                                    )
                            if single_object:
                                try:
                                    obj, next_pos = json_decoder.raw_decode(text_buf, pos)
                                except json.JSONDecodeError as exc:
                                    if eof:
                                        raise UpstreamImportError(
                                            ImportErrorCode.FORMAT_UNRECOGNIZED,
                                            f"Invalid JSON in {rel_path!r}: {exc}",
                                            "Verify the upstream JSON split format.",
                                            exit_code=2,
                                        ) from None
                                    return
                                if not isinstance(obj, Mapping):
                                    raise UpstreamImportError(
                                        ImportErrorCode.FORMAT_UNRECOGNIZED,
                                        f"Expected JSON object entry in {rel_path!r}.",
                                        "Verify the upstream JSON split format.",
                                        exit_code=2,
                                    )
                                pos = next_pos
                                done = True
                                yielded += 1
                                yield obj
                                continue

                            if expect_comma:
                                ch = text_buf[pos]
                                if ch == ",":
                                    pos += 1
                                    expect_comma = False
                                    continue
                                if ch == "]":
                                    pos += 1
                                    done = True
                                    continue
                                raise UpstreamImportError(
                                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                                    f"Invalid JSON array delimiter {ch!r} in {rel_path!r}.",
                                    "Verify the upstream JSON split format.",
                                    exit_code=2,
                                )

                            ch = text_buf[pos]
                            if yielded == 0 and ch == "]":
                                pos += 1
                                done = True
                                continue
                            if ch != "{":
                                raise UpstreamImportError(
                                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                                    f"Expected JSON object entry in {rel_path!r}.",
                                    "Verify the upstream JSON split format.",
                                    exit_code=2,
                                )
                            try:
                                obj, next_pos = json_decoder.raw_decode(text_buf, pos)
                            except json.JSONDecodeError as exc:
                                if eof:
                                    raise UpstreamImportError(
                                        ImportErrorCode.FORMAT_UNRECOGNIZED,
                                        f"Invalid JSON in {rel_path!r}: {exc}",
                                        "Verify the upstream JSON split format.",
                                        exit_code=2,
                                    ) from None
                                return
                            if not isinstance(obj, Mapping):
                                raise UpstreamImportError(
                                    ImportErrorCode.FORMAT_UNRECOGNIZED,
                                    f"Expected JSON object entry in {rel_path!r}.",
                                    "Verify the upstream JSON split format.",
                                    exit_code=2,
                                )
                            pos = next_pos
                            expect_comma = True
                            yielded += 1
                            yield obj
                            if remaining is not None and yielded >= remaining:
                                return

                    for chunk in response.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        if self._total_bytes_read + len(chunk) > self.max_total_bytes:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Cumulative download size exceeded MAX_TOTAL_BYTES ({self.max_total_bytes} bytes).",
                                "Reduce the imported subset using '#subpath' or stay within size caps.",
                                exit_code=2,
                            )
                        self._total_bytes_read += len(chunk)
                        try:
                            decoded = utf8_decoder.decode(chunk, final=False)
                        except UnicodeDecodeError as exc:
                            raise UpstreamImportError(
                                ImportErrorCode.FORMAT_UNRECOGNIZED,
                                f"Invalid UTF-8 encoding in {rel_path!r}: {exc}",
                                "Verify the upstream JSON split is valid UTF-8.",
                                exit_code=2,
                            ) from None
                        if decoded:
                            if pos > 0:
                                text_buf = text_buf[pos:]
                                pos = 0
                            text_buf += decoded
                            if len(text_buf) > self.max_file_bytes:
                                raise UpstreamImportError(
                                    ImportErrorCode.SIZE_LIMIT,
                                    f"Single JSON entry in {rel_path!r} exceeded per-file cap ({self.max_file_bytes} bytes).",
                                    "Verify the upstream JSON array contains reasonably sized object rows.",
                                    exit_code=2,
                                )
                            for row in _drain(eof=False):
                                yield row
                                if remaining is not None and yielded >= remaining:
                                    return
                            if done:
                                return

                    try:
                        tail = utf8_decoder.decode(b"", final=True)
                    except UnicodeDecodeError as exc:
                        raise UpstreamImportError(
                            ImportErrorCode.FORMAT_UNRECOGNIZED,
                            f"Invalid UTF-8 encoding in {rel_path!r}: {exc}",
                            "Verify the upstream JSON split is valid UTF-8.",
                            exit_code=2,
                        ) from None
                    if tail:
                        if pos > 0:
                            text_buf = text_buf[pos:]
                            pos = 0
                        text_buf += tail
                    for row in _drain(eof=True):
                        yield row
                        if remaining is not None and yielded >= remaining:
                            return
                    return
            except UpstreamImportError:
                raise
            except httpx.HTTPError as exc:
                raise UpstreamImportError(
                    ImportErrorCode.FETCH_DENIED,
                    self._redact(
                        f"Network error fetching {current_host}: {exc}",
                        active_token=active_token,
                    ),
                    "Check network connectivity and retry.",
                    exit_code=2,
                ) from None

    def _fetch_range_bytes(
        self,
        url: str,
        *,
        source_kind: SourceKind,
        start: int,
        end: int,
        expected_total_size: int | None = None,
    ) -> bytes:
        """Fetch an exact byte range ``[start, end]`` over SSRF-validated HTTP 206."""
        if start < 0 or end < start:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                f"Invalid byte range [{start}, {end}].",
                "Verify the upstream Parquet file metadata.",
                exit_code=2,
            )
        span = end - start + 1
        if self._total_bytes_read + span > self.max_total_bytes:
            raise UpstreamImportError(
                ImportErrorCode.SIZE_LIMIT,
                f"Cumulative download size would exceed MAX_TOTAL_BYTES ({self.max_total_bytes} bytes).",
                "Reduce the imported subset using '#subpath' or stay within size caps.",
                exit_code=2,
            )

        current_url, initial_host = validate_fetch_url(
            url,
            extra_allowed_hosts=self._extra_allowed_hosts,
            dns_resolver=self._dns_resolver,
            secrets_to_redact=self._secrets(),
            environ=self._environ,
        )
        active_token = resolve_upstream_token(
            source_kind,
            token=self._explicit_token,
            environ=self._environ,
            hostname=initial_host,
        )
        redirects = 0
        while True:
            current_url, current_host = validate_fetch_url(
                current_url,
                extra_allowed_hosts=self._extra_allowed_hosts,
                dns_resolver=self._dns_resolver,
                secrets_to_redact=self._secrets(active_token),
                environ=self._environ,
            )
            headers: dict[str, str] = {
                "Accept": "*/*",
                "Range": f"bytes={start}-{end}",
            }
            if active_token and current_host == initial_host:
                headers["Authorization"] = f"Bearer {active_token}"
            req_headers = with_alk_user_agent(headers)
            try:
                with self._client.stream(
                    "GET", current_url, headers=req_headers, follow_redirects=False
                ) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if not location:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                self._redact(
                                    f"Redirect response ({response.status_code}) missing Location header.",
                                    active_token=active_token,
                                ),
                                "Retry later or verify the upstream URL.",
                                exit_code=2,
                            )
                        redirects += 1
                        if redirects > self.max_redirects:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                f"Too many redirects (exceeded limit of {self.max_redirects}).",
                                "Refusing redirect chain exceeding maximum hop count.",
                                exit_code=2,
                            )
                        current_url = urljoin(current_url, location.strip())
                        continue
                    if response.status_code in (401, 403):
                        raise UpstreamImportError(
                            ImportErrorCode.TOKEN_REQUIRED,
                            self._redact(
                                f"Upstream authentication required (HTTP {response.status_code}) for {current_host}.",
                                active_token=active_token,
                            ),
                            "Export HF_TOKEN, GITHUB_TOKEN, or ALK_UPSTREAM_TOKEN and retry.",
                            exit_code=2,
                        )
                    if response.status_code in (404, 410):
                        raise UpstreamImportError(
                            ImportErrorCode.UPSTREAM_GONE,
                            self._redact(
                                f"Upstream resource not found (HTTP {response.status_code}) on {current_host}.",
                                active_token=active_token,
                            ),
                            "Verify repo and commit SHA.",
                            exit_code=2,
                        )
                    if response.status_code == 200 or response.status_code == 416:
                        raise _RangeNotSupportedError(
                            f"Upstream returned HTTP {response.status_code} for Range request"
                        )
                    if response.status_code != 206:
                        raise UpstreamImportError(
                            ImportErrorCode.FETCH_DENIED,
                            self._redact(
                                f"Upstream range fetch failed with HTTP {response.status_code} on {current_host}.",
                                active_token=active_token,
                            ),
                            "Check upstream availability and retry.",
                            exit_code=2,
                        )
                    content_range = response.headers.get("content-range", "").strip()
                    if not content_range:
                        raise _RangeNotSupportedError(
                            "HTTP 206 Partial Content response missing required Content-Range header"
                        )
                    match = _CONTENT_RANGE_RE.fullmatch(content_range)
                    if match is None:
                        raise _RangeNotSupportedError(
                            f"Unexpected Content-Range header: {content_range!r}"
                        )
                    cr_start = int(match.group(1))
                    cr_end = int(match.group(2))
                    cr_total = match.group(3)
                    if cr_start != start or cr_end != end:
                        raise _RangeNotSupportedError(
                            f"Server returned range {cr_start}-{cr_end} instead of {start}-{end}"
                        )
                    if (
                        expected_total_size is not None
                        and cr_total != "*"
                        and int(cr_total) != expected_total_size
                    ):
                        raise UpstreamImportError(
                            ImportErrorCode.INTEGRITY_MISMATCH,
                            f"Upstream Parquet size changed ({cr_total} != {expected_total_size}).",
                            "Refusing inconsistent upstream file size during range streaming.",
                            exit_code=2,
                        )
                    chunks: list[bytes] = []
                    got = 0
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if not chunk:
                            continue
                        got += len(chunk)
                        if got > span:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Range response exceeded requested span ({span} bytes).",
                                "Refusing oversized partial response.",
                                exit_code=2,
                            )
                        if self._total_bytes_read + len(chunk) > self.max_total_bytes:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Cumulative download size exceeded MAX_TOTAL_BYTES ({self.max_total_bytes} bytes).",
                                "Reduce the imported subset using '#subpath' or stay within size caps.",
                                exit_code=2,
                            )
                        self._total_bytes_read += len(chunk)
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    if len(data) != span:
                        raise UpstreamImportError(
                            ImportErrorCode.FETCH_DENIED,
                            f"Truncated range response ({len(data)} != {span} bytes).",
                            "Retry upstream import.",
                            exit_code=2,
                        )
                    return data
            except (UpstreamImportError, _RangeNotSupportedError):
                raise
            except (httpx.HTTPError, OSError) as exc:
                safe_msg = self._redact(
                    f"Upstream HTTP range request failed: {exc}",
                    active_token=active_token,
                )
                logger.warning("Upstream range fetch error: %s", safe_msg)
                raise UpstreamImportError(
                    ImportErrorCode.FETCH_DENIED,
                    safe_msg,
                    "Verify network connectivity and upstream host availability.",
                    exit_code=2,
                ) from None

    def _stream_parquet_rows(
        self,
        ref: UpstreamRef,
        rel_path: str,
        *,
        file_size: int,
        remaining: int | None,
    ) -> Iterator[Mapping[str, Any]]:
        """Stream Parquet rows over HTTP 206 Range requests, reading only needed row groups/pages."""
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                "pyarrow is required to read Parquet upstream splits.",
                "Install pyarrow (e.g. 'pip install agent-learning-kit[corpora]') and retry.",
                exit_code=2,
            ) from exc

        _clean_path, url = self._resolve_file_url(ref, rel_path)
        range_file = _HttpRangeFile(
            size=file_size,
            fetch_range=lambda start, end: self._fetch_range_bytes(
                url,
                source_kind=ref.source_kind,
                start=start,
                end=end,
                expected_total_size=file_size,
            ),
        )
        batch_size = min(remaining, 512) if remaining is not None else 512
        yielded = 0
        try:
            parquet_file = pq.ParquetFile(range_file, pre_buffer=False)
            for batch in parquet_file.iter_batches(
                batch_size=batch_size, use_threads=False
            ):
                for row in batch.to_pylist():
                    if isinstance(row, Mapping):
                        yield row
                        yielded += 1
                        if remaining is not None and yielded >= remaining:
                            return
        except (UpstreamImportError, _RangeNotSupportedError):
            raise
        except Exception as exc:
            raise UpstreamImportError(
                ImportErrorCode.FORMAT_UNRECOGNIZED,
                self._redact(f"Invalid Parquet split file {rel_path!r}: {exc}"),
                "Verify the upstream Parquet split format.",
                exit_code=2,
            ) from None

    def _select_split_files(
        self,
        files: Sequence[tuple[str, int]],
        split: str,
    ) -> list[str]:
        split_lower = split.lower()
        shard_re = re.compile(rf"^{re.escape(split_lower)}-\d+(?:[-_.].*)?\Z")
        exact: list[str] = []
        sharded: list[str] = []
        for path, _size in files:
            lower = path.lower()
            if not lower.endswith((".jsonl", ".ndjson", ".json", ".parquet")):
                continue
            posix = PurePosixPath(lower)
            stem = posix.stem
            parts = posix.parts
            if stem == split_lower or split_lower in parts[:-1]:
                exact.append(path)
            elif shard_re.fullmatch(stem):
                sharded.append(path)
        if exact:
            return sorted(exact)
        if sharded:
            return sorted(sharded)
        if split_lower != "train":
            return []

        has_explicit_split = False
        fallback: list[str] = []
        for path, _size in files:
            lower = path.lower()
            if not lower.endswith((".jsonl", ".ndjson", ".json", ".parquet")):
                continue
            posix = PurePosixPath(lower)
            name = posix.name
            stem = posix.stem
            parts = posix.parts
            if (
                stem in ("validation", "test")
                or "validation" in parts[:-1]
                or "test" in parts[:-1]
                or _OTHER_SPLIT_SHARD_RE.fullmatch(stem) is not None
                or _SPLIT_VARIANT_PREFIX_RE.match(stem) is not None
            ):
                has_explicit_split = True
                break
            if (
                name in _NON_DATA_JSON_FILENAMES
                or "outputs" in parts[:-1]
                or name.endswith("_metrics.json")
                or "_rollouts" in name
                or "_materialized_inputs" in name
            ):
                continue
            fallback.append(path)
        return [] if has_explicit_split else sorted(fallback)

    def read_rows(
        self,
        ref: UpstreamRef,
        split: str,
        *,
        limit: int | None = None,
    ) -> Iterator[Mapping[str, Any]]:
        """Stream structured rows for a named split from JSONL, JSON, or Parquet files."""
        if not isinstance(split, str) or not _SPLIT_TOKEN_RE.fullmatch(split):
            raise UpstreamImportError(
                ImportErrorCode.PATH_UNSAFE,
                f"Invalid dataset split name: {split!r}.",
                "Use a simple split name such as 'train', 'validation', or 'test'.",
                exit_code=2,
            )
        if limit is not None and limit <= 0:
            return

        try:
            files = self.list_files(ref)
        except UpstreamImportError as exc:
            if (
                exc.code is ImportErrorCode.SIZE_LIMIT
                and ref.source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE)
            ):
                files = self.list_top_level_files(ref)
                if not self._select_split_files(files, split):
                    files = self.list_files_sample(ref, max_items=1000)
            else:
                raise
        file_sizes = dict(files)
        split_files = self._select_split_files(files, split)
        if not split_files:
            raise UpstreamImportError(
                ImportErrorCode.SPLIT_NOT_FOUND,
                f"No JSONL/JSON/Parquet data files found for split {split!r} in {ref.canonical_ref}.",
                "Check the repository layout or split name.",
                exit_code=2,
            )

        yielded = 0
        for rel_path in split_files:
            lower = rel_path.lower()
            if lower.endswith((".jsonl", ".ndjson")):
                for row in self._stream_jsonl_rows(
                    ref,
                    rel_path,
                    remaining=(limit - yielded) if limit is not None else None,
                ):
                    yield row
                    yielded += 1
                    if limit is not None and yielded >= limit:
                        return
                continue
            if lower.endswith(".json"):
                file_size = file_sizes.get(rel_path, 0)
                if limit is not None and (
                    file_size > _PARQUET_RANGE_THRESHOLD_BYTES
                    or file_size > self.max_file_bytes
                    or file_size == 0
                ):
                    for row in self._stream_json_array_rows(
                        ref,
                        rel_path,
                        remaining=limit - yielded,
                    ):
                        yield row
                        yielded += 1
                        if yielded >= limit:
                            return
                    continue
            is_parquet = lower.endswith(".parquet")
            if is_parquet:
                file_size = file_sizes.get(rel_path, 0)
                # Keep full-file SHA-256 verification via read_bytes(allow_shard_cap=True)
                # whenever limit is None and the shard fits within the remaining budget.
                # Stream via HTTP 206 Range only for bounded partial reads (>16 MiB) or
                # shards exceeding the remaining cumulative byte cap.
                should_stream_parquet = file_size > 0 and (
                    self._total_bytes_read + file_size > self.max_total_bytes
                    or (
                        limit is not None
                        and file_size > _PARQUET_RANGE_THRESHOLD_BYTES
                    )
                )
                if should_stream_parquet:
                    remaining = (limit - yielded) if limit is not None else None
                    file_yielded = 0
                    try:
                        for row in self._stream_parquet_rows(
                            ref,
                            rel_path,
                            file_size=file_size,
                            remaining=remaining,
                        ):
                            yield row
                            yielded += 1
                            file_yielded += 1
                            if limit is not None and yielded >= limit:
                                return
                        continue
                    except _RangeNotSupportedError:
                        # Never fall back after already yielding rows from this file —
                        # doing so would silently emit duplicate rows from row 0.
                        if file_yielded > 0:
                            raise UpstreamImportError(
                                ImportErrorCode.FETCH_DENIED,
                                f"Upstream stopped honoring HTTP Range requests mid-file for {rel_path!r} after {file_yielded} row(s).",
                                "Retry the import or use a mirror with stable HTTP 206 Range support.",
                                exit_code=2,
                            ) from None
                        # Server does not support HTTP 206 Range requests; fall back to
                        # full-file download only if it fits within the cumulative cap.
                        if self._total_bytes_read + file_size > self.max_total_bytes:
                            raise UpstreamImportError(
                                ImportErrorCode.SIZE_LIMIT,
                                f"Cumulative download size would exceed MAX_TOTAL_BYTES ({self.max_total_bytes} bytes) and upstream does not support HTTP Range streaming.",
                                "Reduce the imported subset using '#subpath' or stay within size caps.",
                                exit_code=2,
                            ) from None
            raw = self.read_bytes(
                ref,
                rel_path,
                max_bytes=self.max_total_bytes if is_parquet else self.max_file_bytes,
                allow_shard_cap=is_parquet,
            )
            if lower.endswith(".json"):
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise UpstreamImportError(
                        ImportErrorCode.FORMAT_UNRECOGNIZED,
                        f"Invalid UTF-8/JSON in {rel_path!r}: {exc}",
                        "Verify the upstream JSON split format.",
                        exit_code=2,
                    ) from None
                rows_list = parsed if isinstance(parsed, list) else [parsed]
                for row in rows_list:
                    if not isinstance(row, Mapping):
                        raise UpstreamImportError(
                            ImportErrorCode.FORMAT_UNRECOGNIZED,
                            f"Expected JSON object entry in {rel_path!r}.",
                            "Verify the upstream JSON split format.",
                            exit_code=2,
                        )
                    yield row
                    yielded += 1
                    if limit is not None and yielded >= limit:
                        return
            elif lower.endswith(".parquet"):
                try:
                    import pyarrow.parquet as pq
                except ImportError as exc:
                    raise UpstreamImportError(
                        ImportErrorCode.FORMAT_UNRECOGNIZED,
                        "pyarrow is required to read Parquet upstream splits.",
                        "Install pyarrow (e.g. 'pip install agent-learning-kit[corpora]') and retry.",
                        exit_code=2,
                    ) from exc
                batch_size = min(limit, 512) if limit is not None else 512
                try:
                    parquet_file = pq.ParquetFile(io.BytesIO(raw))
                    for batch in parquet_file.iter_batches(batch_size=batch_size):
                        for row in batch.to_pylist():
                            if isinstance(row, Mapping):
                                yield row
                                yielded += 1
                                if limit is not None and yielded >= limit:
                                    return
                except UpstreamImportError:
                    raise
                except Exception as exc:
                    raise UpstreamImportError(
                        ImportErrorCode.FORMAT_UNRECOGNIZED,
                        self._redact(f"Invalid Parquet split file {rel_path!r}: {exc}"),
                        "Verify the upstream Parquet split format.",
                        exit_code=2,
                    ) from None


def resolve_floating_ref(
    raw: str,
    *,
    token: str | None = None,
    fetcher: HttpFetcher | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve a floating upstream ref to a canonical 40-char commit SHA pinned ref."""
    source_kind, repo, branch_or_ref, subpath = parse_floating_ref(raw)
    owns_fetcher = fetcher is None
    active_fetcher = (
        HttpFetcher(token=token, environ=environ) if fetcher is None else fetcher
    )
    try:
        if source_kind is SourceKind.HF_DATASET:
            url = f"https://huggingface.co/api/datasets/{repo}/revision/{quote(branch_or_ref, safe='')}"
            data, _ = active_fetcher._get_json(url, source_kind=source_kind)
        elif source_kind is SourceKind.HF_SPACE:
            url = f"https://huggingface.co/api/spaces/{repo}/revision/{quote(branch_or_ref, safe='')}"
            data, _ = active_fetcher._get_json(url, source_kind=source_kind)
        else:
            url = f"https://api.github.com/repos/{repo}/commits/{quote(branch_or_ref, safe='')}"
            data, _ = active_fetcher._get_json(
                url,
                source_kind=source_kind,
                extra_headers={"Accept": "application/vnd.github+json"},
            )
    finally:
        if owns_fetcher:
            active_fetcher.close()

    sha = data.get("sha") if isinstance(data, Mapping) else None
    if not isinstance(sha, str) or not SHA40_RE.fullmatch(sha):
        raise UpstreamImportError(
            ImportErrorCode.FLOATING_REF,
            f"Upstream API did not return a valid 40-char commit SHA for {raw!r}.",
            "Verify the repository and branch/tag name and retry.",
            exit_code=2,
        )

    if source_kind is SourceKind.HF_DATASET:
        pinned = f"hf://datasets/{repo}@{sha}"
    elif source_kind is SourceKind.HF_SPACE:
        pinned = f"hf://spaces/{repo}@{sha}"
    else:
        pinned = f"gh://{repo}@{sha}"
    return f"{pinned}#{subpath}" if subpath else pinned


def _extract_hf_license(meta: Mapping[str, Any], tags: Sequence[str]) -> str | None:
    card_data = meta.get("cardData")
    if isinstance(card_data, Mapping):
        raw_lic = card_data.get("license")
        if isinstance(raw_lic, str) and raw_lic.strip():
            return raw_lic.strip()
        if isinstance(raw_lic, list):
            for entry in raw_lic:
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()
    for tag in tags:
        if tag.lower().startswith("license:"):
            candidate = tag[len("license:") :].strip()
            if candidate:
                return candidate
    return None


def _extract_hf_dataset_info(
    meta: Mapping[str, Any],
) -> tuple[tuple[str, ...], dict[str, int]]:
    card_data = meta.get("cardData")
    if not isinstance(card_data, Mapping):
        return (), {}
    dataset_info = card_data.get("dataset_info")
    info_blocks: list[Mapping[str, Any]] = []
    if isinstance(dataset_info, Mapping):
        info_blocks.append(dataset_info)
    elif isinstance(dataset_info, list):
        info_blocks.extend(item for item in dataset_info if isinstance(item, Mapping))

    columns: list[str] = []
    split_counts: dict[str, int] = {}
    for block in info_blocks:
        features = block.get("features")
        if isinstance(features, list):
            for feat in features:
                if isinstance(feat, Mapping) and isinstance(feat.get("name"), str):
                    name = feat["name"]
                    if name not in columns:
                        columns.append(name)
        splits = block.get("splits")
        if isinstance(splits, list):
            for split_entry in splits:
                if not isinstance(split_entry, Mapping):
                    continue
                split_name = split_entry.get("name")
                num_examples = split_entry.get("num_examples")
                if (
                    isinstance(split_name, str)
                    and isinstance(num_examples, int)
                    and not isinstance(num_examples, bool)
                ):
                    split_counts[split_name] = num_examples
    return tuple(columns), split_counts


def _probe_columns_fallback(
    ref: UpstreamRef,
    fetcher: HttpFetcher,
    file_paths: Sequence[str],
    split_counts: Mapping[str, int],
) -> tuple[str, ...]:
    """Infer column names when ``cardData.dataset_info.features`` is absent."""
    has_data_file = any(
        path.lower().endswith((".jsonl", ".ndjson", ".json", ".parquet"))
        for path in file_paths
    )
    if not has_data_file:
        return ()

    candidate_splits: list[str] = ["train", "test", "validation"]
    for split_name in split_counts:
        if split_name not in candidate_splits and _SPLIT_TOKEN_RE.fullmatch(split_name):
            candidate_splits.append(split_name)

    for split_name in candidate_splits:
        try:
            first_row = next(iter(fetcher.read_rows(ref, split_name, limit=1)), None)
        except UpstreamImportError:
            continue
        if isinstance(first_row, Mapping) and first_row:
            return tuple(str(key) for key in first_row.keys())

    parquet_files = [path for path in file_paths if path.lower().endswith(".parquet")]
    if parquet_files:
        try:
            import pyarrow.parquet as pq
        except ImportError:
            return ()
        for rel_path in parquet_files:
            try:
                raw = fetcher.read_bytes(ref, rel_path)
                parquet_file = pq.ParquetFile(io.BytesIO(raw))
                schema = getattr(parquet_file, "schema_arrow", None) or parquet_file.schema
                names = tuple(str(name) for name in schema.names)
                if names:
                    return names
            except Exception:
                continue
    return ()


def _infer_spdx_from_license_text(text: str | None) -> str | None:
    if not text:
        return None
    head = text[:4096].lower()
    if "apache license" in head and "version 2.0" in head:
        return "Apache-2.0"
    if "permission is hereby granted, free of charge" in head:
        return "MIT"
    if (
        "creative commons attribution-noncommercial-sharealike 4.0" in head
        or "cc-by-nc-sa-4.0" in head
    ):
        return "CC-BY-NC-SA-4.0"
    if (
        "creative commons attribution-noncommercial 4.0" in head
        or "cc-by-nc-4.0" in head
    ):
        return "CC-BY-NC-4.0"
    if (
        "creative commons attribution-noderivatives 4.0" in head
        or "cc-by-nd-4.0" in head
    ):
        return "CC-BY-ND-4.0"
    if (
        "creative commons attribution-sharealike 4.0" in head
        or "cc-by-sa-4.0" in head
    ):
        return "CC-BY-SA-4.0"
    if "creative commons attribution 4.0" in head or "cc-by-4.0" in head:
        return "CC-BY-4.0"
    if "cc0 1.0 universal" in head or "cc0-1.0" in head:
        return "CC0-1.0"
    if "redistribution and use in source and binary forms" in head:
        if "neither the name of" in head or "three-clause" in head:
            return "BSD-3-Clause"
        return "BSD-2-Clause"
    if "permission to use, copy, modify, and/or distribute this software" in head:
        return "ISC"
    if "mozilla public license" in head and "version 2.0" in head:
        return "MPL-2.0"
    if "gnu general public license" in head:
        if "version 2" in head and "version 3" not in head:
            return "GPL-2.0-only"
        return "GPL-3.0-only"
    if "free and unencumbered software released into the public domain" in head:
        return "Unlicense"
    return None


def _probe_github_raw_license(ref: UpstreamRef, fetcher: HttpFetcher) -> str | None:
    """Read root LICENSE files from raw.githubusercontent.com (no GitHub API rate limit)."""
    for candidate in _GITHUB_RAW_LICENSE_CANDIDATES:
        raw_url = f"https://raw.githubusercontent.com/{ref.repo}/{ref.revision}/{candidate}"
        try:
            data, _headers = fetcher._get_bytes_with_headers(
                raw_url,
                source_kind=SourceKind.GITHUB,
                max_bytes=min(fetcher.max_file_bytes, 256 * 1024),
                count_toward_total=False,
            )
        except UpstreamImportError as exc:
            if exc.code in (ImportErrorCode.UPSTREAM_GONE, ImportErrorCode.SIZE_LIMIT):
                continue
            return None
        inferred = _infer_spdx_from_license_text(data.decode("utf-8", errors="replace"))
        if inferred is not None:
            return inferred
    return None


def probe_upstream(
    ref: UpstreamRef,
    *,
    token: str | None = None,
    fetcher: HttpFetcher | None = None,
    environ: Mapping[str, str] | None = None,
) -> UpstreamProbe:
    """Perform a metadata-only probe of a pinned ``UpstreamRef`` (no task bytes downloaded)."""
    owns_fetcher = fetcher is None
    active_fetcher = (
        HttpFetcher(token=token, environ=environ) if fetcher is None else fetcher
    )
    try:
        card_license: str | None = None
        tags: tuple[str, ...] = ()
        columns: tuple[str, ...] = ()
        split_counts: dict[str, int] = {}
        gated = False
        private = False

        if ref.source_kind in (SourceKind.HF_DATASET, SourceKind.HF_SPACE):
            kind_seg = "datasets" if ref.source_kind is SourceKind.HF_DATASET else "spaces"
            meta_url = f"https://huggingface.co/api/{kind_seg}/{ref.repo}/revision/{ref.revision}"
            meta, _ = active_fetcher._get_json(meta_url, source_kind=ref.source_kind)
            if isinstance(meta, Mapping):
                raw_tags = meta.get("tags") or ()
                if isinstance(raw_tags, list):
                    tags = tuple(str(item) for item in raw_tags if isinstance(item, str))
                gated = bool(meta.get("gated"))
                private = bool(meta.get("private"))
                card_license = _extract_hf_license(meta, tags)
                columns, split_counts = _extract_hf_dataset_info(meta)
        else:
            meta_url = f"https://api.github.com/repos/{ref.repo}"
            try:
                meta, _ = active_fetcher._get_json(
                    meta_url,
                    source_kind=SourceKind.GITHUB,
                    extra_headers={"Accept": "application/vnd.github+json"},
                )
            except UpstreamImportError as exc:
                if (
                    exc.code is ImportErrorCode.TOKEN_REQUIRED
                    and "HTTP 401" not in exc.what
                ):
                    meta = None
                    card_license = _probe_github_raw_license(ref, active_fetcher)
                else:
                    raise
            if isinstance(meta, Mapping):
                private = bool(meta.get("private"))
                raw_topics = meta.get("topics") or ()
                if isinstance(raw_topics, list):
                    tags = tuple(str(item) for item in raw_topics if isinstance(item, str))
                lic_obj = meta.get("license")
                if isinstance(lic_obj, Mapping):
                    spdx_id = lic_obj.get("spdx_id")
                    if (
                        isinstance(spdx_id, str)
                        and spdx_id.strip()
                        and spdx_id.strip().upper() not in ("NOASSERTION", "NONE", "OTHER")
                    ):
                        card_license = spdx_id.strip()

        files = active_fetcher.list_files_sample(ref, max_items=500)
        file_paths = tuple(path for path, _size in files)

        if (
            ref.source_kind is SourceKind.GITHUB
            and card_license is None
            and active_fetcher._github_tar_cache
        ):
            for lic_name in _GITHUB_RAW_LICENSE_CANDIDATES:
                cached_lic = active_fetcher._github_tar_cache.get(
                    (ref.repo, ref.revision, "", lic_name)
                )
                if cached_lic is not None:
                    card_license = _infer_spdx_from_license_text(
                        cached_lic.decode("utf-8", errors="replace")
                    )
                    if card_license is not None:
                        break

        if not columns:
            columns = _probe_columns_fallback(ref, active_fetcher, file_paths, split_counts)

        readme_excerpt = ""
        readme_candidate = next(
            (path for path in file_paths if path.lower() == "readme.md"),
            None,
        )
        if readme_candidate is not None:
            try:
                readme_bytes = active_fetcher.read_bytes(
                    ref,
                    readme_candidate,
                    max_bytes=_README_MAX_BYTES,
                )
                readme_excerpt = readme_bytes.decode("utf-8", errors="replace")[:4096]
            except UpstreamImportError as exc:
                if exc.code is not ImportErrorCode.SIZE_LIMIT:
                    raise

        return UpstreamProbe(
            ref=ref,
            card_license=card_license,
            tags=tags,
            columns=columns,
            split_counts=split_counts,
            gated=gated,
            private=private,
            file_paths=file_paths,
            readme_excerpt=readme_excerpt,
        )
    finally:
        if owns_fetcher:
            active_fetcher.close()
