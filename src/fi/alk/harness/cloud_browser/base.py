"""Base abstractions, concurrency limiting, and orphan ledger for cloud browser providers."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import httpx

from fi.alk.harness.browser_environment import ProxyMode, RemoteBrowserConfig
from fi.alk.harness.job import FailureDomain
from fi.alk.harness.visual_evidence import _strip_url_secrets

if TYPE_CHECKING:
    from fi.alk.harness.process_runtime import ProcessRuntimeError

logger = logging.getLogger(__name__)

ORPHAN_LEDGER_FILENAME = "remote_sessions.json"

DEFAULT_PROVIDER_LIMITS: dict[str, tuple[int, float]] = {
    "browserbase": (100, 50.0),
    "steel": (100, 60.0),
    "anchor": (100, 60.0),
    "remote_cdp": (32, 600.0),
}
_FALLBACK_PROVIDER_LIMITS: tuple[int, float] = (32, 60.0)

_MAX_429_ATTEMPTS = 3
_MAX_RETRY_AFTER_S = 30.0
_RELEASE_MAX_ATTEMPTS = 3
_RELEASE_RETRY_BACKOFF_S = 0.1

_LIMITERS_LOCK = threading.Lock()
_LIMITERS: dict[tuple[str, str], SessionLimiter] = {}
_LEDGER_LOCK = threading.Lock()


def _browser_error(
    code: str,
    message: str,
    *,
    domain: FailureDomain,
) -> ProcessRuntimeError:
    """Build a ``ProcessRuntimeError`` lazily to avoid import cycles with ``process_runtime``."""
    from fi.alk.harness.process_runtime import ProcessRuntimeError

    return ProcessRuntimeError("browser", code, message, domain=domain)


def _sanitize_exception(exc: Exception) -> str:
    """Return a log-safe description of an HTTP/runtime exception without query secrets."""
    if isinstance(exc, httpx.HTTPStatusError):
        safe_url = _strip_url_secrets(str(exc.request.url))
        return f"HTTPStatusError(status={exc.response.status_code}, url={safe_url})"
    if isinstance(exc, httpx.RequestError):
        req = getattr(exc, "request", None)
        safe_url = _strip_url_secrets(str(req.url)) if req is not None else "<unknown>"
        return f"{type(exc).__name__}(url={safe_url})"
    return type(exc).__name__


def _parse_retry_after(
    header_value: str | None,
    *,
    max_seconds: float = _MAX_RETRY_AFTER_S,
) -> float | None:
    """Parse an HTTP ``Retry-After`` header (seconds or HTTP-date), capped to ``max_seconds``."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        seconds = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, min(float(max_seconds), seconds))


def _matches_tag(item: Mapping[str, Any], tag: str) -> bool:
    """Match a provider session record against ``tag`` (``key=value`` or plain token)."""
    if not tag:
        return True
    meta: Any = None
    for key in ("userMetadata", "metadata", "tags"):
        if item.get(key) is not None:
            meta = item[key]
            break
    if isinstance(meta, Mapping):
        if "=" in tag:
            key, _, val = tag.partition("=")
            return key in meta and str(meta[key]) == val
        return tag in meta or any(str(val) == tag for val in meta.values())
    if isinstance(meta, (list, tuple, set)):
        return any(str(entry) == tag for entry in meta)
    return False


def _env_suffix(provider: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", provider.strip().upper()).strip("_")


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise ValueError(f"{name} must be >= 1")
    return value


def _parse_positive_float_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive number") from exc
    if value <= 0.0:
        raise ValueError(f"{name} must be > 0")
    return value


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declared feature support and hard limits for a cloud browser provider."""

    isolated_context: bool
    recording: bool
    residential_proxy: bool
    captcha: bool
    verified_identity: bool
    max_session_s: int


@dataclass(frozen=True)
class CloudBrowserSession:
    """One live cloud browser session; ``ws_url`` and ``headers`` are redacted from repr."""

    provider: str
    session_id: str
    ws_url: str = field(repr=False)
    replay_ref: str | None = None
    region: str | None = None
    created_at: float = 0.0
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)


class SessionLimiter:
    """Process-wide concurrency semaphore + create-rate token bucket per provider."""

    def __init__(
        self,
        *,
        max_concurrent: int,
        max_creates_per_minute: float,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if isinstance(max_concurrent, bool) or max_concurrent < 1:
            raise ValueError("max_concurrent must be an integer >= 1")
        if isinstance(max_creates_per_minute, bool) or max_creates_per_minute <= 0.0:
            raise ValueError("max_creates_per_minute must be > 0")
        self._max_concurrent = int(max_concurrent)
        self._max_creates_per_minute = float(max_creates_per_minute)
        self._semaphore = threading.BoundedSemaphore(self._max_concurrent)
        self._bucket_lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._sleep = sleep or time.sleep
        self._capacity = max(1.0, self._max_creates_per_minute)
        self._tokens = self._capacity
        self._rate_per_sec = self._max_creates_per_minute / 60.0
        self._last_refill = self._clock()

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    @property
    def max_creates_per_minute(self) -> float:
        return self._max_creates_per_minute

    def acquire(self, timeout: float) -> None:
        timeout_s = max(0.0, float(timeout))
        deadline = self._clock() + timeout_s
        if timeout_s == 0.0:
            acquired = self._semaphore.acquire(blocking=False)
        else:
            acquired = self._semaphore.acquire(blocking=True, timeout=timeout_s)
        if not acquired:
            raise _browser_error(
                "provider_capacity_timeout",
                f"timed out after {timeout_s:.2f}s waiting for cloud browser concurrency slot "
                f"(max_concurrent={self._max_concurrent})",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        try:
            self._acquire_token(deadline=deadline, timeout_s=timeout_s)
        except BaseException:
            self._semaphore.release()
            raise

    def _acquire_token(self, *, deadline: float, timeout_s: float) -> None:
        while True:
            with self._bucket_lock:
                now = self._clock()
                elapsed = max(0.0, now - self._last_refill)
                if elapsed > 0.0:
                    self._tokens = min(
                        self._capacity,
                        self._tokens + elapsed * self._rate_per_sec,
                    )
                    self._last_refill = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return
                needed = 1.0 - self._tokens
                wait_s = needed / self._rate_per_sec
                remaining = deadline - now
            if remaining <= 0.0 or wait_s > remaining + 1e-9:
                raise _browser_error(
                    "provider_capacity_timeout",
                    f"timed out after {timeout_s:.2f}s waiting for cloud browser create-rate token "
                    f"(max_creates_per_minute={self._max_creates_per_minute:g})",
                    domain=FailureDomain.INFRASTRUCTURE,
                )
            self._sleep(min(wait_s, remaining))
            if self._clock() <= now:
                raise _browser_error(
                    "provider_capacity_timeout",
                    f"timed out after {timeout_s:.2f}s waiting for cloud browser create-rate token "
                    f"(max_creates_per_minute={self._max_creates_per_minute:g})",
                    domain=FailureDomain.INFRASTRUCTURE,
                )

    def release(self) -> None:
        self._semaphore.release()


def get_session_limiter(provider: str, credential_alias: str) -> SessionLimiter:
    """Return the process-wide ``SessionLimiter`` for ``(provider, credential_alias)``."""
    norm_provider = provider.strip().lower()
    key = (norm_provider, credential_alias)
    with _LIMITERS_LOCK:
        existing = _LIMITERS.get(key)
        if existing is not None:
            return existing
        default_concurrent, default_rate = DEFAULT_PROVIDER_LIMITS.get(
            norm_provider,
            _FALLBACK_PROVIDER_LIMITS,
        )
        suffix = _env_suffix(norm_provider)
        max_concurrent = _parse_positive_int_env(
            f"ALK_REMOTE_BROWSER_MAX_CONCURRENT_{suffix}",
            default_concurrent,
        )
        creates_per_min = _parse_positive_float_env(
            f"ALK_REMOTE_BROWSER_CREATES_PER_MIN_{suffix}",
            default_rate,
        )
        limiter = SessionLimiter(
            max_concurrent=max_concurrent,
            max_creates_per_minute=creates_per_min,
        )
        _LIMITERS[key] = limiter
        return limiter


def reset_session_limiters() -> None:
    """Clear all process-wide ``SessionLimiter`` singletons (intended for tests)."""
    with _LIMITERS_LOCK:
        _LIMITERS.clear()


def _read_ledger_unlocked(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    try:
        raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning(
            "cloud_browser: could not read orphan ledger %s (%s)",
            ledger_path,
            type(exc).__name__,
        )
        return []
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def _write_ledger_unlocked(ledger_path: Path, entries: list[dict[str, Any]]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=ledger_path.parent,
            prefix=".remote_sessions.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(entries, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, ledger_path)
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


class _SsrfValidatingHttpTransport(httpx.HTTPTransport):
    """HTTP transport that resolves the host once, blocks forbidden IPs, and pins the connection IP."""

    def __init__(self, *, allow_private: bool = False) -> None:
        super().__init__()
        self._allow_private = allow_private

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._allow_private:
            return super().handle_request(request)
        from fi.alk.harness.egress_proxy import (
            is_forbidden_host_name,
            is_forbidden_ip,
            is_numeric_ipv4_host,
            resolve_addresses,
        )

        host = (request.url.host or "").strip().strip("[]").lower().rstrip(".")
        if not host or is_forbidden_host_name(host, include_non_public_suffixes=True):
            raise httpx.ConnectError(
                f"SSRF blocked: forbidden provider host {host!r}", request=request
            )
        try:
            addresses = [host] if not is_numeric_ipv4_host(host) and ":" in host else []
            if not addresses:
                import ipaddress

                try:
                    ipaddress.ip_address(host)
                    addresses = [host]
                except ValueError:
                    if is_numeric_ipv4_host(host):
                        raise httpx.ConnectError(
                            f"SSRF blocked: numeric IPv4 host {host!r}",
                            request=request,
                        ) from None
                    addresses = resolve_addresses(host)
        except httpx.ConnectError:
            raise
        except OSError as exc:
            raise httpx.ConnectError(
                f"DNS resolution failed for {host!r}: {exc}", request=request
            ) from exc

        if not addresses:
            raise httpx.ConnectError(
                f"DNS returned no addresses for {host!r}", request=request
            )
        for ip_str in addresses:
            if is_forbidden_ip(ip_str, allow_loopback=False):
                raise httpx.ConnectError(
                    f"SSRF blocked: {host!r} resolved to forbidden IP {ip_str}",
                    request=request,
                )
        pinned_ip = addresses[0]
        pinned_url = request.url.copy_with(host=pinned_ip)
        headers = request.headers.copy()
        if "host" not in headers:
            port = request.url.port
            default_port = 443 if request.url.scheme == "https" else 80
            host_hdr = (
                f"[{host}]" if ":" in host else host
            ) + (f":{port}" if port and port != default_port else "")
            headers["host"] = host_hdr
        extensions = dict(request.extensions)
        if request.url.scheme == "https":
            extensions["sni_hostname"] = host.encode("ascii")
        pinned_request = httpx.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return super().handle_request(pinned_request)


class CloudBrowserProvider(ABC):
    """Template-method base class for cloud browser providers."""

    name: ClassVar[str]
    capabilities: ClassVar[ProviderCapabilities]

    def __init__(
        self,
        cfg: RemoteBrowserConfig,
        api_key: str,
        *,
        http: httpx.Client | None = None,
        limiter: SessionLimiter | None = None,
        proxy_url: str | None = None,
        work_dir: Path | None = None,
        tags: Mapping[str, str] | None = None,
    ) -> None:
        self._cfg = cfg
        self._api_key = api_key
        self._owns_http = http is None
        self._http = (
            http
            if http is not None
            else httpx.Client(
                timeout=30.0,
                follow_redirects=False,
                transport=_SsrfValidatingHttpTransport(allow_private=False),
            )
        )
        self._limiter = (
            limiter
            if limiter is not None
            else get_session_limiter(self.name, cfg.credential_alias)
        )
        self._proxy_url = proxy_url
        self._work_dir = Path(work_dir) if work_dir is not None else None
        self._tags: dict[str, str] = {str(k): str(v) for k, v in (tags or {}).items()}
        self._state_lock = threading.Lock()
        self._acquired_sessions: set[str] = set()
        self._closed_sessions: set[str] = set()
        self._sleep: Callable[[float], None] = time.sleep

    @property
    def _ledger_path(self) -> Path | None:
        if self._work_dir is None:
            return None
        return self._work_dir / ORPHAN_LEDGER_FILENAME

    def _validate_capabilities(self) -> None:
        caps = self.capabilities
        cfg = self._cfg
        if (
            cfg.proxy_mode == ProxyMode.PROVIDER_RESIDENTIAL
            and not caps.residential_proxy
        ):
            raise _browser_error(
                "provider_capability_missing",
                f"provider {self.name!r} does not support residential proxies",
                domain=FailureDomain.PLATFORM_SYNC,
            )
        if cfg.solve_captcha and not caps.captcha:
            raise _browser_error(
                "provider_capability_missing",
                f"provider {self.name!r} does not support CAPTCHA solving",
                domain=FailureDomain.PLATFORM_SYNC,
            )
        if cfg.verified and not caps.verified_identity:
            raise _browser_error(
                "provider_capability_missing",
                f"provider {self.name!r} does not support verified identity",
                domain=FailureDomain.PLATFORM_SYNC,
            )
        if cfg.session_timeout_s > caps.max_session_s:
            raise _browser_error(
                "provider_capability_missing",
                f"requested session_timeout_s={cfg.session_timeout_s} exceeds "
                f"provider {self.name!r} limit of {caps.max_session_s}s",
                domain=FailureDomain.PLATFORM_SYNC,
            )

    def _record_orphan(self, session: CloudBrowserSession) -> None:
        ledger_path = self._ledger_path
        if ledger_path is None:
            return
        record: dict[str, Any] = {
            "provider": session.provider,
            "session_id": session.session_id,
            "replay_ref": session.replay_ref,
            "created_at": session.created_at,
        }
        if self._tags:
            record["tags"] = dict(self._tags)
        with _LEDGER_LOCK:
            entries = [
                entry
                for entry in _read_ledger_unlocked(ledger_path)
                if not (
                    entry.get("provider") == session.provider
                    and entry.get("session_id") == session.session_id
                )
            ]
            entries.append(record)
            _write_ledger_unlocked(ledger_path, entries)

    def _remove_orphan(self, session_ids: set[str]) -> None:
        ledger_path = self._ledger_path
        if ledger_path is None or not session_ids:
            return
        with _LEDGER_LOCK:
            entries = _read_ledger_unlocked(ledger_path)
            remaining = [
                entry
                for entry in entries
                if not (
                    entry.get("provider") == self.name
                    and entry.get("session_id") in session_ids
                )
            ]
            if remaining != entries or ledger_path.is_file():
                _write_ledger_unlocked(ledger_path, remaining)

    def _release_with_retries(self, session_id: str) -> bool:
        for attempt in range(1, _RELEASE_MAX_ATTEMPTS + 1):
            try:
                self._release(session_id)
                return True
            except (httpx.HTTPError, OSError, RuntimeError) as exc:
                safe_detail = _sanitize_exception(exc)
                if attempt < _RELEASE_MAX_ATTEMPTS:
                    delay = _RELEASE_RETRY_BACKOFF_S * attempt
                    logger.warning(
                        "cloud_browser[%s]: release attempt %d/%d failed for session %s (%s); retrying in %.2fs",
                        self.name,
                        attempt,
                        _RELEASE_MAX_ATTEMPTS,
                        session_id,
                        safe_detail,
                        delay,
                    )
                    self._sleep(delay)
                else:
                    logger.warning(
                        "cloud_browser[%s]: release failed after %d attempts for session %s (%s)",
                        self.name,
                        _RELEASE_MAX_ATTEMPTS,
                        session_id,
                        safe_detail,
                    )
        return False

    def _request_with_429_retry(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        max_attempts: int = _MAX_429_ATTEMPTS,
        max_retry_after_s: float = _MAX_RETRY_AFTER_S,
    ) -> httpx.Response:
        safe_url = _strip_url_secrets(url)
        for attempt in range(1, max_attempts + 1):
            try:
                response = self._http.request(
                    method,
                    url,
                    headers=headers,
                    json=json_body,
                    params=params,
                )
            except httpx.HTTPError as exc:
                raise _browser_error(
                    "provider_request_failed",
                    f"{self.name} {method} {safe_url} failed ({_sanitize_exception(exc)})",
                    domain=FailureDomain.INFRASTRUCTURE,
                ) from exc
            if response.status_code != 429:
                return response
            if attempt >= max_attempts:
                logger.warning(
                    "cloud_browser[%s]: HTTP 429 exhausted after %d attempts on %s",
                    self.name,
                    max_attempts,
                    safe_url,
                )
                raise _browser_error(
                    "provider_capacity_timeout",
                    f"{self.name} rate-limited (HTTP 429) after {max_attempts} attempts on {safe_url}",
                    domain=FailureDomain.INFRASTRUCTURE,
                )
            retry_after = _parse_retry_after(
                response.headers.get("Retry-After"),
                max_seconds=max_retry_after_s,
            )
            if retry_after is not None:
                jitter = (
                    random.uniform(0.0, 0.25 * retry_after) if retry_after > 0 else 0.0
                )
                delay = min(max_retry_after_s, retry_after + jitter)
            else:
                base = 0.5 * (2 ** (attempt - 1))
                delay = min(max_retry_after_s, base + random.uniform(0.0, 0.25))
            logger.warning(
                "cloud_browser[%s]: HTTP 429 on %s (attempt %d/%d); retrying in %.2fs",
                self.name,
                safe_url,
                attempt,
                max_attempts,
                delay,
            )
            self._sleep(delay)
        raise _browser_error(
            "provider_capacity_timeout",
            f"{self.name} rate-limited (HTTP 429) on {safe_url}",
            domain=FailureDomain.INFRASTRUCTURE,
        )

    def _validate_session_ws_url(self, session: CloudBrowserSession) -> None:
        """Fail closed if a provider returns a non-wss or SSRF-forbidden WebSocket URL."""
        import ipaddress
        from urllib.parse import urlsplit

        from fi.alk.harness.browser_environment import ALLOW_PRIVATE_REMOTE_CDP_ENV
        from fi.alk.harness.egress_proxy import (
            LOOPBACK,
            is_forbidden_host_name,
            is_forbidden_ip,
            is_numeric_ipv4_host,
        )

        raw = (session.ws_url or "").strip()
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        allow_private = (
            self.name == "remote_cdp"
            and os.environ.get(ALLOW_PRIVATE_REMOTE_CDP_ENV) == "1"
        )
        allowed_schemes = ("wss", "ws") if allow_private else ("wss",)
        if scheme not in allowed_schemes or not host:
            raise _browser_error(
                "provider_ws_url_invalid",
                f"{self.name} returned an invalid WebSocket URL ({_strip_url_secrets(raw)})",
                domain=FailureDomain.INFRASTRUCTURE,
            )
        if not allow_private:
            is_bad_ip = False
            try:
                ipaddress.ip_address(host)
                is_bad_ip = is_forbidden_ip(host, allow_loopback=False)
            except ValueError:
                is_bad_ip = is_numeric_ipv4_host(host)
            if (
                host in LOOPBACK
                or is_forbidden_host_name(host, include_non_public_suffixes=True)
                or is_bad_ip
            ):
                raise _browser_error(
                    "provider_ws_url_invalid",
                    f"{self.name} returned a forbidden WebSocket host ({_strip_url_secrets(raw)})",
                    domain=FailureDomain.INFRASTRUCTURE,
                )

    @property
    def work_dir(self) -> Path | None:
        return self._work_dir

    @work_dir.setter
    def work_dir(self, value: Path | None) -> None:
        self._work_dir = Path(value) if value is not None else None

    def open(self) -> CloudBrowserSession:
        self._validate_capabilities()
        self._limiter.acquire(timeout=float(self._cfg.session_timeout_s))
        try:
            session = self._create()
        except BaseException:
            self._limiter.release()
            raise
        try:
            self._validate_session_ws_url(session)
        except BaseException:
            try:
                self._release_with_retries(session.session_id)
            finally:
                self._limiter.release()
            raise
        with self._state_lock:
            self._acquired_sessions.add(session.session_id)
            self._closed_sessions.discard(session.session_id)
        try:
            self._record_orphan(session)
        except OSError as exc:
            logger.warning(
                "cloud_browser[%s]: failed to record session %s in orphan ledger (%s)",
                self.name,
                session.session_id,
                type(exc).__name__,
            )
        return session

    def close(self, session: CloudBrowserSession) -> None:
        with self._state_lock:
            if session.session_id in self._closed_sessions:
                return
            self._closed_sessions.add(session.session_id)
            should_release_limiter = session.session_id in self._acquired_sessions
            self._acquired_sessions.discard(session.session_id)
        try:
            released_ok = self._release_with_retries(session.session_id)
            if released_ok:
                try:
                    self._remove_orphan({session.session_id})
                except OSError as exc:
                    logger.warning(
                        "cloud_browser[%s]: failed to update orphan ledger on close for %s (%s)",
                        self.name,
                        session.session_id,
                        type(exc).__name__,
                    )
        finally:
            if should_release_limiter:
                self._limiter.release()

    def cleanup_orphans(self) -> list[str]:
        ledger_path = self._ledger_path
        if ledger_path is None:
            return []
        with _LEDGER_LOCK:
            entries = _read_ledger_unlocked(ledger_path)
            orphan_ids = [
                str(entry["session_id"])
                for entry in entries
                if entry.get("provider") == self.name
                and isinstance(entry.get("session_id"), str)
                and entry["session_id"].strip()
            ]
        if not orphan_ids:
            return []
        released: list[str] = []
        for session_id in orphan_ids:
            if self._release_with_retries(session_id):
                released.append(session_id)
        if released:
            self._remove_orphan(set(released))
        return released

    @abstractmethod
    def _create(self) -> CloudBrowserSession: ...

    @abstractmethod
    def _release(self, session_id: str) -> None: ...

    @abstractmethod
    def _list_active(self, tag: str) -> list[str]: ...
