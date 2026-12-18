"""Daemonless OCI Distribution v2 registry client (pure Python stdlib + ALK helpers).

Resolves OCI/Docker image tags or pinned digests, fetches image config, and streams
layers directly into allowlisted extraction without requiring a Docker daemon or
buffering full layers to disk. Enforces SSRF/DNS-rebinding protection via
``egress_proxy.connect_validated``, HTTPS-only manual redirects with cross-origin
``Authorization`` stripping, sha256 digest verification on every manifest/config/layer,
and strict size/layer/deadline caps.
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import json
import re
import socket
import ssl
import tarfile
import time
import urllib.parse
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import IO, Any

from ..egress_proxy import (
    RefusedAddress,
    connect_validated,
    is_forbidden_host_name,
)
from .models import (
    ContainerImageError,
    InspectionStageId,
    RegistryAuth,
    build_failed_stages,
    validate_inspect_image_ref,
    validate_pinned_image_ref,
)

DEFAULT_OCI_DEADLINE_SECONDS = 150.0
_DEFAULT_READ_TIMEOUT_SECONDS = 30.0
MAX_MANIFEST_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_CONFIG_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_TOKEN_RESPONSE_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_LAYERS = 128
MAX_COMPRESSED_BYTES = 3 * 1024 * 1024 * 1024  # 3 GiB
MAX_REDIRECTS = 5
_READ_CHUNK_BYTES = 65_536

MEDIA_OCI_INDEX = "application/vnd.oci.image.index.v1+json"
MEDIA_DOCKER_MANIFEST_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
MEDIA_OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
MEDIA_DOCKER_MANIFEST_V2 = "application/vnd.docker.distribution.manifest.v2+json"
ACCEPT_MANIFEST_HEADER = (
    f"{MEDIA_OCI_INDEX}, {MEDIA_DOCKER_MANIFEST_LIST}, "
    f"{MEDIA_OCI_MANIFEST}, {MEDIA_DOCKER_MANIFEST_V2}"
)

_DOCKER_HUB_HOST = "registry-1.docker.io"
_DOCKER_HUB_ALIASES = frozenset({"docker.io", "index.docker.io", _DOCKER_HUB_HOST})
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_WWW_AUTH_PARAM_RE = re.compile(
    r'([A-Za-z0-9_-]+)\s*=\s*(?:"((?:\\.|[^"\\])*)"|([^,\s]+))'
)
_AUTH_HEADER_LEAK_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
GZIP_MAGIC = b"\x1f\x8b"


@dataclass(frozen=True)
class ParsedImageRef:
    """Normalized OCI image reference preserving Docker short form for output refs."""

    registry: str
    host: str
    port: int
    repository: str
    display_repo: str
    tag: str | None
    digest: str | None

    @property
    def reference(self) -> str:
        if self.digest is not None:
            return self.digest
        return self.tag or "latest"

    def pinned_ref(self, digest: str) -> str:
        return f"{self.display_repo}@{digest}"


@dataclass(frozen=True)
class OciLayerDescriptor:
    digest: str
    media_type: str
    size: int | None = None


@dataclass(frozen=True)
class ResolvedOciImage:
    parsed_ref: ParsedImageRef
    pinned_digest: str
    pinned_ref: str
    config_digest: str
    working_dir_raw: str | None
    labels: Mapping[str, str]
    layers: tuple[OciLayerDescriptor, ...]


def _split_host_port(authority: str) -> tuple[str, int]:
    if ":" in authority:
        host_part, port_part = authority.rsplit(":", 1)
        try:
            port = int(port_part)
        except ValueError as exc:
            detail = f"invalid registry port in {authority!r}"
            raise ContainerImageError(
                "image_ref_invalid",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            ) from exc
        if not (1 <= port <= 65535):
            detail = f"registry port out of range in {authority!r}"
            raise ContainerImageError(
                "image_ref_invalid",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            )
        return host_part, port
    return authority, 443


def parse_image_ref(image_ref: str) -> ParsedImageRef:
    """Parse an OCI/Docker image ref using Docker Hub normalization rules."""
    validated = validate_inspect_image_ref(image_ref)
    if "@" in validated:
        name_part, digest = validated.split("@", 1)
    else:
        name_part, digest = validated, None

    last_slash = name_part.rfind("/")
    last_colon = name_part.rfind(":")
    if last_colon > last_slash:
        repo_part = name_part[:last_colon]
        tag: str | None = name_part[last_colon + 1 :]
    else:
        repo_part = name_part
        tag = None if digest is not None else "latest"

    if "/" not in repo_part:
        registry = _DOCKER_HUB_HOST
        repository = f"library/{repo_part}"
        display_repo = repo_part
    else:
        first, rest = repo_part.split("/", 1)
        if "." not in first and ":" not in first and first != "localhost":
            registry = _DOCKER_HUB_HOST
            repository = repo_part
            display_repo = repo_part
        elif first in _DOCKER_HUB_ALIASES:
            registry = _DOCKER_HUB_HOST
            if "/" not in rest:
                repository = f"library/{rest}"
                display_repo = rest
            elif rest.startswith("library/") and rest.count("/") == 1:
                repository = rest
                display_repo = rest.split("/", 1)[1]
            else:
                repository = rest
                display_repo = rest
        else:
            registry = first
            repository = rest
            display_repo = f"{first}/{rest}"

    host, port = _split_host_port(registry)
    return ParsedImageRef(
        registry=registry,
        host=host,
        port=port,
        repository=repository,
        display_repo=display_repo,
        tag=tag,
        digest=digest,
    )


def redact_secrets(
    text: str,
    registry_auth: RegistryAuth | None = None,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Redact credentials, Bearer tokens, and auth header values from error text."""
    if not text:
        return text
    cleaned = _AUTH_HEADER_LEAK_RE.sub(r"\1 [REDACTED]", text)
    secrets: list[str] = []
    if registry_auth is not None:
        secrets.append(registry_auth.token)
        secrets.append(registry_auth.docker_auth_b64())
        if len(registry_auth.username) >= 3:
            secrets.append(registry_auth.username)
    for item in extra_secrets:
        if item and len(item) >= 3:
            secrets.append(item)
    for secret in sorted(set(secrets), key=len, reverse=True):
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _parse_www_authenticate(header_value: str) -> tuple[str, dict[str, str]]:
    """Parse a ``WWW-Authenticate`` challenge into ``(scheme_lower, params)``."""
    stripped = (header_value or "").strip()
    if not stripped:
        return "", {}
    parts = stripped.split(None, 1)
    scheme = parts[0].lower()
    rest = parts[1] if len(parts) > 1 else ""
    params: dict[str, str] = {}
    for match in _WWW_AUTH_PARAM_RE.finditer(rest):
        key = match.group(1).lower()
        if match.group(2) is not None:
            val = re.sub(r"\\(.)", r"\1", match.group(2))
        else:
            val = match.group(3) or ""
        params[key] = val
    return scheme, params


def _default_validated_connect(
    host: str, port: int, *, timeout: float
) -> socket.socket:
    if is_forbidden_host_name(host):
        raise RefusedAddress(f"{host} is a forbidden internal/metadata hostname")
    return connect_validated(host, port, allow_loopback=False, timeout=timeout)


class _ValidatedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection routed through ``connect_validated`` to block SSRF & DNS rebinding."""

    def __init__(
        self,
        host: str,
        port: int | None = None,
        *,
        timeout: float = 30.0,
        context: ssl.SSLContext | None = None,
        connector: Callable[..., socket.socket] | None = None,
    ) -> None:
        ssl_ctx = context if context is not None else ssl.create_default_context()
        super().__init__(host, port=port, timeout=timeout, context=ssl_ctx)
        self._connector = connector

    def connect(self) -> None:
        port = self.port if self.port is not None else self.default_port
        timeout = (
            float(self.timeout) if isinstance(self.timeout, (int, float)) else 30.0
        )
        connect_fn = (
            self._connector
            if self._connector is not None
            else _default_validated_connect
        )
        raw_sock = connect_fn(self.host, port, timeout=timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise


def _set_response_timeout(resp: http.client.HTTPResponse, remaining: float) -> None:
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        sock.settimeout(max(0.05, remaining))


@dataclass
class _CompressedBudget:
    max_bytes: int
    total_bytes: int = 0


class _DigestDeadlineStream(io.RawIOBase):
    """Sequential byte stream enforcing sha256 digesting, total compressed byte cap, and deadline."""

    def __init__(
        self,
        resp: http.client.HTTPResponse,
        *,
        host: str,
        deadline: float,
        stage: InspectionStageId,
        budget: _CompressedBudget,
        redact_fn: Callable[[str], str],
    ) -> None:
        self._resp = resp
        self._host = host
        self._deadline = deadline
        self._stage = stage
        self._budget = budget
        self._redact = redact_fn
        self._hasher = hashlib.sha256()
        self._peek_buf = bytearray()
        self._eof = False

    def readable(self) -> bool:
        return True

    def _read_raw_chunk(self, size: int) -> bytes:
        if self._eof:
            return b""
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            detail = (
                f"OCI layer download from {self._host} exceeded inspection deadline"
            )
            raise ContainerImageError(
                "inspection_timeout",
                detail,
                retryable=True,
                failed_stage=self._stage,
                stages=build_failed_stages(self._stage, detail),
            )
        # shortcut: per-read socket timeout caps stalled reads while the overall
        # deadline (plus the sandbox's outer `timeout 170` / 504 wrapper) bounds
        # adversarial slow-trickle streams.
        per_read_timeout = min(_DEFAULT_READ_TIMEOUT_SECONDS, max(0.05, remaining))
        _set_response_timeout(self._resp, per_read_timeout)
        try:
            chunk = self._resp.read(size)
        except TimeoutError as exc:
            detail = f"OCI layer download from {self._host} timed out"
            raise ContainerImageError(
                "inspection_timeout",
                detail,
                retryable=True,
                failed_stage=self._stage,
                stages=build_failed_stages(self._stage, detail),
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            detail = self._redact(
                f"network error reading layer from {self._host}: {exc}"
            )
            raise ContainerImageError(
                "network_refused",
                detail,
                failed_stage=self._stage,
                stages=build_failed_stages(self._stage, detail),
            ) from exc
        if not chunk:
            self._eof = True
            return b""
        self._budget.total_bytes += len(chunk)
        if self._budget.total_bytes > self._budget.max_bytes:
            detail = (
                f"total compressed layer download exceeded cap "
                f"({self._budget.max_bytes} bytes)"
            )
            raise ContainerImageError(
                "image_export_too_large",
                detail,
                failed_stage=self._stage,
                stages=build_failed_stages(self._stage, detail),
            )
        self._hasher.update(chunk)
        return chunk

    def peek_prefix(self, n: int = 4) -> bytes:
        while len(self._peek_buf) < n and not self._eof:
            chunk = self._read_raw_chunk(max(n - len(self._peek_buf), 1024))
            if not chunk:
                break
            self._peek_buf.extend(chunk)
        return bytes(self._peek_buf[:n])

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        if size is None or size < 0:
            parts: list[bytes] = []
            if self._peek_buf:
                parts.append(bytes(self._peek_buf))
                self._peek_buf.clear()
            while not self._eof:
                chunk = self._read_raw_chunk(_READ_CHUNK_BYTES)
                if not chunk:
                    break
                parts.append(chunk)
            return b"".join(parts)
        if self._peek_buf:
            take = bytes(self._peek_buf[:size])
            del self._peek_buf[:size]
            return take
        return self._read_raw_chunk(size)

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def drain(self) -> None:
        """Consume any unread trailing bytes so the sha256 digest covers the entire blob."""
        self._peek_buf.clear()
        while not self._eof:
            chunk = self._read_raw_chunk(_READ_CHUNK_BYTES)
            if not chunk:
                break

    def hexdigest(self) -> str:
        return f"sha256:{self._hasher.hexdigest()}"


def _is_zstd_media_type(media_type: str) -> bool:
    lowered = (media_type or "").lower()
    return "+zstd" in lowered or lowered.endswith("/zstd") or ".zstd" in lowered


def _is_gzip_media_type(media_type: str) -> bool:
    lowered = (media_type or "").lower()
    return "+gzip" in lowered or lowered.endswith(".gzip")


class OciRegistryClient:
    """HTTPS-only OCI Distribution v2 client with SSRF guards, manual redirects, and streaming layers."""

    def __init__(
        self,
        *,
        registry_auth: RegistryAuth | None = None,
        deadline: float | None = None,
        deadline_seconds: float = DEFAULT_OCI_DEADLINE_SECONDS,
        max_manifest_bytes: int = MAX_MANIFEST_BYTES,
        max_config_bytes: int = MAX_CONFIG_BYTES,
        max_layers: int = MAX_LAYERS,
        max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
        ssl_context: ssl.SSLContext | None = None,
        connector: Callable[..., socket.socket] | None = None,
    ) -> None:
        self._registry_auth = registry_auth
        self._deadline = (
            deadline
            if deadline is not None
            else time.monotonic() + max(1.0, float(deadline_seconds))
        )
        self._max_manifest_bytes = max_manifest_bytes
        self._max_config_bytes = max_config_bytes
        self._max_layers = max_layers
        self._compressed_budget = _CompressedBudget(max_bytes=max_compressed_bytes)
        self._ssl_context = ssl_context
        self._connector = connector
        self._cached_auth_header: str | None = None
        self._seen_tokens: list[str] = []

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._registry_auth, self._seen_tokens)

    def _remaining(self, *, stage: InspectionStageId, label: str) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            detail = f"{label} exceeded inspection deadline"
            raise ContainerImageError(
                "inspection_timeout",
                detail,
                retryable=True,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            )
        return remaining

    def _validate_https_url(
        self, url: str, *, stage: InspectionStageId
    ) -> tuple[urllib.parse.SplitResult, str, int, tuple[str, str, int]]:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        if parsed.scheme.lower() != "https" or not host:
            detail = (
                f"refusing non-HTTPS registry URL for host {host or '<unknown>'}: "
                f"scheme {parsed.scheme!r} is not allowed"
            )
            raise ContainerImageError(
                "network_refused",
                detail,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            )
        try:
            port = parsed.port or 443
        except ValueError as exc:
            detail = f"invalid port in URL for host {host}"
            raise ContainerImageError(
                "network_refused",
                detail,
                failed_stage=stage,
                stages=build_failed_stages(stage, detail),
            ) from exc
        origin = ("https", host.lower(), port)
        return parsed, host, port, origin

    def _open_https_follow_redirects(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        stage: InspectionStageId,
    ) -> tuple[_ValidatedHTTPSConnection, http.client.HTTPResponse, str]:
        current_url = url
        req_headers = {
            "User-Agent": "futureagi-alk-oci/1",
            "Connection": "close",
            **dict(headers),
        }
        parsed, host, port, current_origin = self._validate_https_url(
            current_url, stage=stage
        )

        for hop in range(MAX_REDIRECTS + 1):
            remaining = self._remaining(stage=stage, label=f"HTTPS request to {host}")
            conn = _ValidatedHTTPSConnection(
                host,
                port,
                timeout=remaining,
                context=self._ssl_context,
                connector=self._connector,
            )
            target_path = parsed.path or "/"
            if parsed.query:
                target_path = f"{target_path}?{parsed.query}"
            try:
                conn.request("GET", target_path, headers=req_headers)
                resp = conn.getresponse()
            except ContainerImageError:
                conn.close()
                raise
            except RefusedAddress as exc:
                conn.close()
                detail = self._redact(f"network access to {host} refused: {exc}")
                raise ContainerImageError(
                    "network_refused",
                    detail,
                    failed_stage=stage,
                    stages=build_failed_stages(stage, detail),
                ) from exc
            except TimeoutError as exc:
                conn.close()
                detail = f"HTTPS request to {host} timed out"
                raise ContainerImageError(
                    "inspection_timeout",
                    detail,
                    retryable=True,
                    failed_stage=stage,
                    stages=build_failed_stages(stage, detail),
                ) from exc
            except (ssl.SSLError, OSError, http.client.HTTPException) as exc:
                conn.close()
                detail = self._redact(
                    f"network connection to {host} refused or unreachable: {exc}"
                )
                raise ContainerImageError(
                    "network_refused",
                    detail,
                    failed_stage=stage,
                    stages=build_failed_stages(stage, detail),
                ) from exc

            if resp.status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location")
                resp.close()
                conn.close()
                if not location:
                    detail = f"registry redirect ({resp.status}) from {host} missing Location header"
                    raise ContainerImageError(
                        "image_probe_failed",
                        detail,
                        failed_stage=stage,
                        stages=build_failed_stages(stage, detail),
                    )
                if hop >= MAX_REDIRECTS:
                    detail = f"registry redirect limit ({MAX_REDIRECTS}) exceeded"
                    raise ContainerImageError(
                        "image_probe_failed",
                        detail,
                        failed_stage=stage,
                        stages=build_failed_stages(stage, detail),
                    )
                next_url = urllib.parse.urljoin(current_url, location)
                parsed, host, port, next_origin = self._validate_https_url(
                    next_url, stage=stage
                )
                if next_origin != current_origin:
                    req_headers = {
                        k: v
                        for k, v in req_headers.items()
                        if k.lower() != "authorization"
                    }
                current_url = next_url
                current_origin = next_origin
                continue

            return conn, resp, host

        detail = f"registry redirect limit ({MAX_REDIRECTS}) exceeded"
        raise ContainerImageError(
            "image_probe_failed",
            detail,
            failed_stage=stage,
            stages=build_failed_stages(stage, detail),
        )

    def _read_bounded_body(
        self,
        resp: http.client.HTTPResponse,
        *,
        host: str,
        max_bytes: int,
        stage: InspectionStageId,
        label: str,
        expected_digest: str | None = None,
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        hasher = hashlib.sha256()
        while True:
            remaining = self._remaining(stage=stage, label=label)
            _set_response_timeout(resp, remaining)
            try:
                chunk = resp.read(_READ_CHUNK_BYTES)
            except TimeoutError as exc:
                detail = f"{label} from {host} timed out"
                raise ContainerImageError(
                    "inspection_timeout",
                    detail,
                    retryable=True,
                    failed_stage=stage,
                    stages=build_failed_stages(stage, detail),
                ) from exc
            except (OSError, http.client.HTTPException) as exc:
                detail = self._redact(
                    f"network error reading {label} from {host}: {exc}"
                )
                raise ContainerImageError(
                    "network_refused",
                    detail,
                    failed_stage=stage,
                    stages=build_failed_stages(stage, detail),
                ) from exc
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                detail = f"{label} exceeded size cap ({max_bytes} bytes)"
                raise ContainerImageError(
                    "image_export_too_large",
                    detail,
                    failed_stage=stage,
                    stages=build_failed_stages(stage, detail),
                )
            hasher.update(chunk)
            chunks.append(chunk)
        body = b"".join(chunks)
        if expected_digest is not None:
            actual = f"sha256:{hasher.hexdigest()}"
            if actual != expected_digest:
                detail = (
                    f"{label} digest mismatch: expected {expected_digest}, got {actual}"
                )
                raise ContainerImageError(
                    "image_digest_mismatch",
                    detail,
                    failed_stage="resolve_digest",
                    stages=build_failed_stages("resolve_digest", detail),
                )
        return body

    def _fetch_bearer_token(self, params: Mapping[str, str]) -> str:
        realm = params.get("realm", "").strip()
        if not realm:
            detail = "registry Bearer challenge missing realm"
            raise ContainerImageError(
                "private_registry_auth_required",
                detail,
                failed_stage="verify_access",
                stages=build_failed_stages("verify_access", detail),
            )
        parsed = urllib.parse.urlsplit(realm)
        query_items = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        existing_keys = {k for k, _ in query_items}
        for key in ("service", "scope"):
            val = params.get(key)
            if val and key not in existing_keys:
                query_items.append((key, val))
        token_url = urllib.parse.urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urllib.parse.urlencode(query_items),
                "",
            )
        )
        req_headers: dict[str, str] = {"Accept": "application/json"}
        if self._registry_auth is not None:
            req_headers["Authorization"] = (
                f"Basic {self._registry_auth.docker_auth_b64()}"
            )

        conn, resp, host = self._open_https_follow_redirects(
            token_url, headers=req_headers, stage="verify_access"
        )
        try:
            status = resp.status
            body = self._read_bounded_body(
                resp,
                host=host,
                max_bytes=MAX_TOKEN_RESPONSE_BYTES,
                stage="verify_access",
                label="registry token response",
            )
        finally:
            resp.close()
            conn.close()

        if status in (401, 403):
            detail = (
                f"registry token endpoint ({host}) rejected credentials (HTTP {status})"
            )
            raise ContainerImageError(
                "private_registry_auth_required",
                detail,
                failed_stage="verify_access",
                stages=build_failed_stages("verify_access", detail),
            )
        if status != 200:
            detail = f"registry token endpoint ({host}) returned HTTP {status}"
            raise ContainerImageError(
                "private_registry_auth_required",
                detail,
                failed_stage="verify_access",
                stages=build_failed_stages("verify_access", detail),
            )
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError) as exc:
            detail = f"registry token endpoint ({host}) returned invalid JSON"
            raise ContainerImageError(
                "private_registry_auth_required",
                detail,
                failed_stage="verify_access",
                stages=build_failed_stages("verify_access", detail),
            ) from exc
        if not isinstance(payload, dict):
            detail = f"registry token endpoint ({host}) returned unexpected payload"
            raise ContainerImageError(
                "private_registry_auth_required",
                detail,
                failed_stage="verify_access",
                stages=build_failed_stages("verify_access", detail),
            )
        token = payload.get("token") or payload.get("access_token")
        if not isinstance(token, str) or not token.strip():
            detail = f"registry token endpoint ({host}) did not return an access token"
            raise ContainerImageError(
                "private_registry_auth_required",
                detail,
                failed_stage="verify_access",
                stages=build_failed_stages("verify_access", detail),
            )
        self._seen_tokens.append(token)
        return token

    @contextmanager
    def _open_authenticated(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        stage: InspectionStageId,
    ) -> Iterator[tuple[http.client.HTTPResponse, str]]:
        base_headers = dict(headers)
        if self._cached_auth_header is not None:
            base_headers["Authorization"] = self._cached_auth_header

        conn, resp, host = self._open_https_follow_redirects(
            url, headers=base_headers, stage=stage
        )
        if resp.status == 401:
            www_auth = resp.getheader("WWW-Authenticate") or ""
            resp.close()
            conn.close()
            scheme, params = _parse_www_authenticate(www_auth)
            if scheme == "bearer":
                token = self._fetch_bearer_token(params)
                self._cached_auth_header = f"Bearer {token}"
            elif scheme == "basic":
                if self._registry_auth is None:
                    detail = (
                        f"registry {host} requires Basic authentication credentials"
                    )
                    raise ContainerImageError(
                        "private_registry_auth_required",
                        detail,
                        failed_stage="verify_access",
                        stages=build_failed_stages("verify_access", detail),
                    )
                self._cached_auth_header = (
                    f"Basic {self._registry_auth.docker_auth_b64()}"
                )
            else:
                detail = f"registry {host} denied unauthenticated access (HTTP 401)"
                raise ContainerImageError(
                    "private_registry_auth_required",
                    detail,
                    failed_stage="verify_access",
                    stages=build_failed_stages("verify_access", detail),
                )
            retry_headers = {**dict(headers), "Authorization": self._cached_auth_header}
            conn, resp, host = self._open_https_follow_redirects(
                url, headers=retry_headers, stage=stage
            )

        try:
            if resp.status in (401, 403):
                detail = (
                    f"registry {host} rejected access (HTTP {resp.status}); "
                    "verify read-only registry credentials"
                )
                raise ContainerImageError(
                    "private_registry_auth_required",
                    detail,
                    failed_stage="verify_access",
                    stages=build_failed_stages("verify_access", detail),
                )
            if resp.status == 404:
                detail = f"image or artifact not found on registry {host} (HTTP 404)"
                raise ContainerImageError(
                    "image_not_found",
                    detail,
                    failed_stage="resolve_digest",
                    stages=build_failed_stages("resolve_digest", detail),
                )
            if resp.status != 200:
                detail = f"registry {host} returned unexpected HTTP {resp.status}"
                raise ContainerImageError(
                    "image_probe_failed",
                    detail,
                    failed_stage=stage,
                    stages=build_failed_stages(stage, detail),
                )
            yield resp, host
        finally:
            resp.close()
            conn.close()

    def _fetch_manifest(
        self,
        parsed: ParsedImageRef,
        reference: str,
        *,
        expected_digest: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        url = f"https://{parsed.registry}/v2/{parsed.repository}/manifests/{reference}"
        with self._open_authenticated(
            url,
            headers={"Accept": ACCEPT_MANIFEST_HEADER},
            stage="resolve_digest",
        ) as (resp, host):
            header_digest = (resp.getheader("Docker-Content-Digest") or "").strip()
            raw_bytes = self._read_bounded_body(
                resp,
                host=host,
                max_bytes=self._max_manifest_bytes,
                stage="resolve_digest",
                label="OCI manifest",
                expected_digest=expected_digest,
            )

        computed_digest = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"
        if (
            header_digest
            and _DIGEST_RE.fullmatch(header_digest)
            and header_digest != computed_digest
        ):
            detail = (
                f"manifest Docker-Content-Digest ({header_digest}) does not match "
                f"downloaded digest ({computed_digest})"
            )
            raise ContainerImageError(
                "image_digest_mismatch",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            )
        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            detail = f"registry returned invalid manifest JSON: {exc}"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            ) from exc
        if not isinstance(doc, dict):
            detail = "registry manifest payload must be a JSON object"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            )
        return doc, computed_digest

    def _select_platform_manifest_digest(self, index_doc: Mapping[str, Any]) -> str:
        raw_manifests = index_doc.get("manifests")
        if not isinstance(raw_manifests, list) or not raw_manifests:
            detail = "multi-arch image index contains no manifests"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            )
        linux_any: str | None = None
        for entry in raw_manifests:
            if not isinstance(entry, Mapping):
                continue
            digest = entry.get("digest")
            if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
                continue
            annotations = entry.get("annotations")
            if (
                isinstance(annotations, Mapping)
                and annotations.get("vnd.docker.reference.type")
                == "attestation-manifest"
            ):
                continue
            platform = entry.get("platform")
            if not isinstance(platform, Mapping):
                continue
            os_name = str(platform.get("os") or "").lower()
            arch = str(platform.get("architecture") or "").lower()
            if os_name == "unknown" or arch == "unknown":
                continue
            if os_name == "linux" and arch == "amd64":
                return digest
            if os_name == "linux" and linux_any is None:
                linux_any = digest
        if linux_any is not None:
            return linux_any
        detail = "no compatible linux manifest found in multi-arch image index"
        raise ContainerImageError(
            "image_probe_failed",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )

    def resolve_image(self, image_ref: str) -> ResolvedOciImage:
        """Resolve manifest (including multi-arch index) and fetch image config blob."""
        parsed = parse_image_ref(image_ref)
        top_doc, top_digest = self._fetch_manifest(
            parsed, parsed.reference, expected_digest=parsed.digest
        )

        media_type = str(top_doc.get("mediaType") or "")
        is_index = media_type in (
            MEDIA_OCI_INDEX,
            MEDIA_DOCKER_MANIFEST_LIST,
        ) or ("manifests" in top_doc and "layers" not in top_doc)

        if is_index:
            child_digest = self._select_platform_manifest_digest(top_doc)
            manifest_doc, _ = self._fetch_manifest(
                parsed, child_digest, expected_digest=child_digest
            )
        else:
            manifest_doc = top_doc

        config_desc = manifest_doc.get("config")
        if (
            not isinstance(config_desc, Mapping)
            or not isinstance(config_desc.get("digest"), str)
            or not _DIGEST_RE.fullmatch(config_desc["digest"])
        ):
            detail = "image manifest is missing a valid config sha256 digest"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="resolve_digest",
                stages=build_failed_stages("resolve_digest", detail),
            )
        config_digest = config_desc["digest"]

        raw_layers = manifest_doc.get("layers")
        if not isinstance(raw_layers, list):
            detail = "image manifest is missing layers list"
            raise ContainerImageError(
                "image_probe_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )
        if len(raw_layers) > self._max_layers:
            detail = (
                f"image has {len(raw_layers)} layers, exceeding maximum of "
                f"{self._max_layers}"
            )
            raise ContainerImageError(
                "image_export_too_large",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )

        layers: list[OciLayerDescriptor] = []
        declared_compressed = 0
        for entry in raw_layers:
            if not isinstance(entry, Mapping):
                continue
            layer_digest = entry.get("digest")
            if not isinstance(layer_digest, str) or not _DIGEST_RE.fullmatch(
                layer_digest
            ):
                detail = f"invalid layer digest in manifest: {layer_digest!r}"
                raise ContainerImageError(
                    "image_probe_failed",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )
            layer_media = str(entry.get("mediaType") or "")
            if _is_zstd_media_type(layer_media):
                detail = (
                    f"layer {layer_digest} uses zstd compression ({layer_media}), "
                    "which is not supported by daemonless inspection"
                )
                raise ContainerImageError(
                    "unsupported_layer_compression",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )
            raw_size = entry.get("size")
            layer_size = (
                raw_size if isinstance(raw_size, int) and raw_size >= 0 else None
            )
            if layer_size is not None:
                declared_compressed += layer_size
                if declared_compressed > self._compressed_budget.max_bytes:
                    detail = (
                        f"declared compressed image size ({declared_compressed} bytes) "
                        f"exceeds cap ({self._compressed_budget.max_bytes} bytes)"
                    )
                    raise ContainerImageError(
                        "image_export_too_large",
                        detail,
                        failed_stage="inspect_schema",
                        stages=build_failed_stages("inspect_schema", detail),
                    )
            layers.append(
                OciLayerDescriptor(
                    digest=layer_digest, media_type=layer_media, size=layer_size
                )
            )

        config_url = (
            f"https://{parsed.registry}/v2/{parsed.repository}/blobs/{config_digest}"
        )
        with self._open_authenticated(
            config_url, headers={}, stage="inspect_schema"
        ) as (resp, host):
            config_bytes = self._read_bounded_body(
                resp,
                host=host,
                max_bytes=self._max_config_bytes,
                stage="inspect_schema",
                label="OCI image config",
                expected_digest=config_digest,
            )

        try:
            config_doc = json.loads(config_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            detail = f"image config blob is not valid JSON: {exc}"
            raise ContainerImageError(
                "image_export_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            ) from exc
        if not isinstance(config_doc, dict):
            detail = "image config blob must be a JSON object"
            raise ContainerImageError(
                "image_export_failed",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )

        inner_cfg = config_doc.get("config") or config_doc.get("Config") or {}
        working_dir_raw: str | None = None
        labels: dict[str, str] = {}
        if isinstance(inner_cfg, Mapping):
            raw_wd = inner_cfg.get("WorkingDir")
            if isinstance(raw_wd, str) and raw_wd.strip():
                working_dir_raw = raw_wd.strip()
            raw_labels = inner_cfg.get("Labels")
            if isinstance(raw_labels, Mapping):
                labels = {
                    str(k): str(v)
                    for k, v in raw_labels.items()
                    if isinstance(k, str) and v is not None
                }

        return ResolvedOciImage(
            parsed_ref=parsed,
            pinned_digest=top_digest,
            pinned_ref=parsed.pinned_ref(top_digest),
            config_digest=config_digest,
            working_dir_raw=working_dir_raw,
            labels=labels,
            layers=tuple(layers),
        )

    def stream_layer(
        self,
        resolved: ResolvedOciImage,
        layer: OciLayerDescriptor,
        consume_tar: Callable[[IO[bytes]], None],
    ) -> None:
        """Stream a single OCI layer directly into ``consume_tar`` and verify its sha256 digest."""
        if _is_zstd_media_type(layer.media_type):
            detail = (
                f"layer {layer.digest} uses zstd compression ({layer.media_type}), "
                "which is not supported by daemonless inspection"
            )
            raise ContainerImageError(
                "unsupported_layer_compression",
                detail,
                failed_stage="inspect_schema",
                stages=build_failed_stages("inspect_schema", detail),
            )

        blob_url = (
            f"https://{resolved.parsed_ref.registry}/v2/"
            f"{resolved.parsed_ref.repository}/blobs/{layer.digest}"
        )
        with self._open_authenticated(blob_url, headers={}, stage="inspect_schema") as (
            resp,
            host,
        ):
            stream = _DigestDeadlineStream(
                resp,
                host=host,
                deadline=self._deadline,
                stage="inspect_schema",
                budget=self._compressed_budget,
                redact_fn=self._redact,
            )
            magic = stream.peek_prefix(4)
            if not magic:
                # Empty 0-byte blob: verify digest and return.
                actual_empty = stream.hexdigest()
                if actual_empty != layer.digest:
                    detail = (
                        f"layer blob digest mismatch: expected {layer.digest}, "
                        f"got {actual_empty}"
                    )
                    raise ContainerImageError(
                        "image_digest_mismatch",
                        detail,
                        failed_stage="inspect_schema",
                        stages=build_failed_stages("inspect_schema", detail),
                    )
                return

            if magic.startswith(ZSTD_MAGIC):
                detail = (
                    f"layer {layer.digest} is zstd-compressed, "
                    "which is not supported by daemonless inspection"
                )
                raise ContainerImageError(
                    "unsupported_layer_compression",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )

            use_gzip = magic.startswith(GZIP_MAGIC) or _is_gzip_media_type(
                layer.media_type
            )
            try:
                if use_gzip:
                    with gzip.GzipFile(fileobj=stream, mode="rb") as gz_stream:
                        consume_tar(gz_stream)
                else:
                    consume_tar(stream)
            except ContainerImageError:
                raise
            except (
                tarfile.TarError,
                gzip.BadGzipFile,
                zlib.error,
                EOFError,
                OSError,
            ) as exc:
                # Drain remainder (if possible) to distinguish corrupt digest from format error.
                stream.drain()
                actual_err = stream.hexdigest()
                if actual_err != layer.digest:
                    detail = (
                        f"layer blob digest mismatch: expected {layer.digest}, "
                        f"got {actual_err}"
                    )
                    raise ContainerImageError(
                        "image_digest_mismatch",
                        detail,
                        failed_stage="inspect_schema",
                        stages=build_failed_stages("inspect_schema", detail),
                    ) from exc
                detail = self._redact(
                    f"failed decompressing or reading layer {layer.digest}: {exc}"
                )
                raise ContainerImageError(
                    "image_export_failed",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                ) from exc

            stream.drain()
            actual = stream.hexdigest()
            if actual != layer.digest:
                detail = (
                    f"layer blob digest mismatch: expected {layer.digest}, got {actual}"
                )
                raise ContainerImageError(
                    "image_digest_mismatch",
                    detail,
                    failed_stage="inspect_schema",
                    stages=build_failed_stages("inspect_schema", detail),
                )


def verify_oci_image_digest(
    image_ref: str,
    *,
    registry_auth: RegistryAuth | None = None,
    timeout_seconds: float | None = None,
    ssl_context: ssl.SSLContext | None = None,
    connector: Callable[..., socket.socket] | None = None,
) -> str:
    """Verify via OCI Distribution v2 that a pinned image manifest matches its digest."""
    validated_ref = validate_pinned_image_ref(image_ref)
    parsed = parse_image_ref(validated_ref)
    if parsed.digest is None:
        detail = f"image reference {validated_ref!r} is missing a pinned sha256 digest"
        raise ContainerImageError(
            "image_ref_unpinned",
            detail,
            failed_stage="resolve_digest",
            stages=build_failed_stages("resolve_digest", detail),
        )
    client = OciRegistryClient(
        registry_auth=registry_auth,
        deadline_seconds=(
            timeout_seconds
            if timeout_seconds is not None
            else _DEFAULT_READ_TIMEOUT_SECONDS
        ),
        ssl_context=ssl_context,
        connector=connector,
    )
    _, computed_digest = client._fetch_manifest(
        parsed, parsed.digest, expected_digest=parsed.digest
    )
    return parsed.pinned_ref(computed_digest)


__all__ = [
    "ACCEPT_MANIFEST_HEADER",
    "DEFAULT_OCI_DEADLINE_SECONDS",
    "GZIP_MAGIC",
    "MAX_COMPRESSED_BYTES",
    "MAX_CONFIG_BYTES",
    "MAX_LAYERS",
    "MAX_MANIFEST_BYTES",
    "MAX_REDIRECTS",
    "MEDIA_DOCKER_MANIFEST_LIST",
    "MEDIA_DOCKER_MANIFEST_V2",
    "MEDIA_OCI_INDEX",
    "MEDIA_OCI_MANIFEST",
    "ZSTD_MAGIC",
    "OciLayerDescriptor",
    "OciRegistryClient",
    "ParsedImageRef",
    "ResolvedOciImage",
    "parse_image_ref",
    "redact_secrets",
    "verify_oci_image_digest",
]
