"""SSRF-safe OCI Distribution v2 tag-to-digest resolver."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from typing import Final
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from fi.alk._user_agent import with_alk_user_agent

from .contracts import OCI_DIGEST_RE, ImportErrorCode, UpstreamImportError
from .fetch import (
    MAX_REDIRECTS,
    MIRROR_ENV_VAR,
    DnsResolver,
    _extract_mirror_host,
    _quote_posix_path,
    redact_text,
    validate_fetch_url,
)

__all__ = [
    "ALLOWED_OCI_EXACT_HOSTS",
    "ALLOWED_OCI_SUFFIX_HOSTS",
    "MAX_MANIFEST_BYTES",
    "OCI_MANIFEST_ACCEPT",
    "parse_oci_image_ref",
    "resolve_oci_image_digest",
]

ALLOWED_OCI_EXACT_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "registry-1.docker.io",
        "auth.docker.io",
        "index.docker.io",
        "docker.io",
        "ghcr.io",
        "gcr.io",
        "quay.io",
        "public.ecr.aws",
        "mcr.microsoft.com",
        "nvcr.io",
    }
)
ALLOWED_OCI_SUFFIX_HOSTS: Final[tuple[str, ...]] = ("-docker.pkg.dev",)
_PKG_DEV_REGION_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\Z", re.ASCII
)

OCI_MANIFEST_ACCEPT: Final[str] = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)

MAX_MANIFEST_BYTES: Final[int] = 1024 * 1024  # 1 MiB
_MAX_TOKEN_BYTES: Final[int] = 256 * 1024  # 256 KiB
_REDIRECT_STATUSES: Final[frozenset[int]] = frozenset({301, 302, 303, 307, 308})

_CONTROL_CHAR_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_OCI_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}\Z", re.ASCII
)
_OCI_REPO_RE: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9._-]+(?:/[a-z0-9._-]+)*\Z", re.ASCII
)
_BEARER_PARAM_RE: Final[re.Pattern[str]] = re.compile(
    r'([A-Za-z0-9_-]+)=(?:"([^"]*)"|([^,\s]*))'
)


def _is_oci_host_allowed(
    hostname: str,
    *,
    mirror_host: str | None = None,
) -> bool:
    normalized = hostname.rstrip(".").lower()
    if not normalized:
        return False
    if normalized in ALLOWED_OCI_EXACT_HOSTS:
        return True
    if mirror_host and normalized == mirror_host.rstrip(".").lower():
        return True
    for suffix in ALLOWED_OCI_SUFFIX_HOSTS:
        if normalized.endswith(suffix) and len(normalized) > len(suffix):
            prefix = normalized[: -len(suffix)]
            if _PKG_DEV_REGION_RE.fullmatch(prefix):
                return True
    return False


def _validate_oci_url(
    url: str,
    *,
    mirror_host: str | None,
    dns_resolver: DnsResolver | None,
    environ: Mapping[str, str] | None,
    secrets_to_redact: tuple[str, ...] = (),
) -> tuple[str, str]:
    """Validate an OCI registry or auth-realm URL against strict allowlist + SSRF checks."""
    if not isinstance(url, str) or not url or _CONTROL_CHAR_RE.search(url):
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            "Refusing malformed or control-character OCI registry URL.",
            "Only clean HTTPS URLs on allowlisted public OCI registries are permitted.",
            exit_code=2,
        )

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            redact_text(f"Invalid OCI registry URL: {exc}", secrets_to_redact, environ=environ),
            "Only clean HTTPS URLs on allowlisted public OCI registries are permitted.",
            exit_code=2,
        ) from exc

    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Refusing non-HTTPS OCI registry scheme {scheme!r}; only HTTPS is allowed.",
            "All OCI registry requests must use HTTPS on allowlisted public hosts.",
            exit_code=2,
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            "Refusing OCI registry URL containing embedded userinfo credentials.",
            "Only anonymous OCI Distribution v2 requests are permitted.",
            exit_code=2,
        )

    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            "Refusing OCI registry URL with empty hostname.",
            "Provide a valid public OCI image reference.",
            exit_code=2,
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Invalid port in OCI registry URL: {exc}",
            "Only standard HTTPS port 443 is permitted.",
            exit_code=2,
        ) from exc

    if port not in (None, 443):
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Refusing non-standard port {port} for OCI registry host {hostname!r}.",
            "Only standard HTTPS port 443 is permitted.",
            exit_code=2,
        )

    if not _is_oci_host_allowed(hostname, mirror_host=mirror_host):
        raise UpstreamImportError(
            ImportErrorCode.FETCH_DENIED,
            f"Refusing OCI request to non-allowlisted registry host {hostname!r}.",
            "Only public OCI registries (Docker Hub, GHCR, GCR, Quay, ECR Public, MCR, NVCR, *-docker.pkg.dev, or ENV_HUB_REGISTRY_MIRROR) are allowed.",
            exit_code=2,
        )

    return validate_fetch_url(
        url,
        extra_allowed_hosts=(hostname,),
        dns_resolver=dns_resolver,
        secrets_to_redact=secrets_to_redact,
        environ=environ,
    )


def parse_oci_image_ref(raw_image: str) -> tuple[str, str, str]:
    """Normalize an OCI image reference into ``(registry_host, repository, tag)``.

    Docker Hub short names are normalized to ``registry-1.docker.io``:
    - ``python:3.12-slim`` -> ``("registry-1.docker.io", "library/python", "3.12-slim")``
    - ``alexgshaw/adaptive-rejection-sampler:20251031`` ->
      ``("registry-1.docker.io", "alexgshaw/adaptive-rejection-sampler", "20251031")``
    """
    if not isinstance(raw_image, str):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            "Container image reference must be a string.",
            "Specify a valid OCI image reference.",
            exit_code=2,
        )
    cleaned = raw_image.strip()
    if (
        not cleaned
        or _CONTROL_CHAR_RE.search(cleaned)
        or any(ch.isspace() for ch in cleaned)
        or "://" in cleaned
        or "@" in cleaned
    ):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Invalid OCI image reference: {raw_image!r}.",
            "Use a clean '<registry>/<repo>:<tag>' or '<repo>@sha256:<64hex>' image reference.",
            exit_code=2,
        )

    last_slash = cleaned.rfind("/")
    last_colon = cleaned.rfind(":")
    if last_colon > last_slash:
        repo_part = cleaned[:last_colon]
        tag = cleaned[last_colon + 1 :]
    else:
        repo_part = cleaned
        tag = "latest"

    if not tag or not _OCI_TAG_RE.fullmatch(tag):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Invalid OCI image tag {tag!r} in {raw_image!r}.",
            "Provide a valid OCI tag or pin with '@sha256:<64hex>'.",
            exit_code=2,
        )

    if "/" not in repo_part:
        registry = "registry-1.docker.io"
        repository = f"library/{repo_part.lower()}"
    else:
        first, rest = repo_part.split("/", 1)
        if "." in first or ":" in first or first.lower() == "localhost":
            reg_lower = first.lower()
            if reg_lower in ("docker.io", "index.docker.io", "registry-1.docker.io"):
                registry = "registry-1.docker.io"
                repository = rest.lower() if "/" in rest else f"library/{rest.lower()}"
            else:
                registry = reg_lower
                repository = rest.lower()
        else:
            registry = "registry-1.docker.io"
            repository = repo_part.lower()

    if not repository or ".." in repository.split("/") or not _OCI_REPO_RE.fullmatch(repository):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Invalid OCI repository path {repository!r} in {raw_image!r}.",
            "Use a valid lowercase OCI repository path.",
            exit_code=2,
        )

    return registry, repository, tag


def _parse_www_authenticate_bearer(header_val: str) -> tuple[str, dict[str, str]] | None:
    stripped = header_val.strip()
    if not stripped.lower().startswith("bearer "):
        return None
    params_str = stripped[len("bearer ") :].strip()
    parsed: dict[str, str] = {}
    for match in _BEARER_PARAM_RE.finditer(params_str):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        parsed[key] = val
    realm = parsed.get("realm", "").strip()
    if not realm:
        return None
    query_params: dict[str, str] = {}
    if parsed.get("service"):
        query_params["service"] = parsed["service"]
    if parsed.get("scope"):
        query_params["scope"] = parsed["scope"]
    return realm, query_params


def _build_token_url(realm: str, query_params: Mapping[str, str]) -> str:
    parts = urlsplit(realm)
    merged = list(parse_qsl(parts.query, keep_blank_values=True))
    existing_keys = {k for k, _ in merged}
    for key, val in query_params.items():
        if key not in existing_keys:
            merged.append((key, val))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(merged), "")
    )


def _oci_request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    max_bytes: int,
    mirror_host: str | None,
    dns_resolver: DnsResolver | None,
    environ: Mapping[str, str] | None,
    bearer_token: str | None = None,
) -> tuple[int, httpx.Headers, bytes]:
    secrets_to_redact = (bearer_token,) if bearer_token else ()
    current_url, initial_host = _validate_oci_url(
        url,
        mirror_host=mirror_host,
        dns_resolver=dns_resolver,
        environ=environ,
        secrets_to_redact=secrets_to_redact,
    )

    redirects = 0
    while True:
        current_url, current_host = _validate_oci_url(
            current_url,
            mirror_host=mirror_host,
            dns_resolver=dns_resolver,
            environ=environ,
            secrets_to_redact=secrets_to_redact,
        )
        req_headers = dict(headers)
        if bearer_token and current_host == initial_host:
            req_headers["Authorization"] = f"Bearer {bearer_token}"
        final_headers = with_alk_user_agent(req_headers)

        try:
            with client.stream(
                method,
                current_url,
                headers=final_headers,
                follow_redirects=False,
            ) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location:
                        raise UpstreamImportError(
                            ImportErrorCode.FETCH_DENIED,
                            f"OCI registry redirect ({response.status_code}) missing Location header.",
                            "Verify the container image reference and registry availability.",
                            exit_code=2,
                        )
                    redirects += 1
                    if redirects > MAX_REDIRECTS:
                        raise UpstreamImportError(
                            ImportErrorCode.FETCH_DENIED,
                            f"OCI registry redirect chain exceeded {MAX_REDIRECTS} hops.",
                            "Verify the container image reference and registry configuration.",
                            exit_code=2,
                        )
                    current_url = urljoin(current_url, location.strip())
                    continue

                if method == "HEAD":
                    return response.status_code, response.headers, b""

                content_len_raw = response.headers.get("content-length")
                if content_len_raw is not None:
                    try:
                        declared = int(content_len_raw.strip())
                    except ValueError:
                        declared = -1
                    if declared > max_bytes:
                        raise UpstreamImportError(
                            ImportErrorCode.SIZE_LIMIT,
                            f"OCI registry response ({declared} bytes) exceeds cap ({max_bytes} bytes).",
                            "Refusing oversized OCI manifest or token payload.",
                            exit_code=2,
                        )

                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes(chunk_size=32768):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise UpstreamImportError(
                            ImportErrorCode.SIZE_LIMIT,
                            f"OCI registry response exceeded cap ({max_bytes} bytes) while streaming.",
                            "Refusing oversized OCI manifest or token payload.",
                            exit_code=2,
                        )
                    chunks.append(chunk)
                return response.status_code, response.headers, b"".join(chunks)
        except UpstreamImportError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise UpstreamImportError(
                ImportErrorCode.DIGEST_REQUIRED,
                redact_text(
                    f"OCI registry request failed for {current_host}: {exc}",
                    secrets_to_redact,
                    environ=environ,
                ),
                "Verify network connectivity or pin the image with '@sha256:<64hex>'.",
                exit_code=2,
            ) from None


def _exchange_anonymous_bearer_token(
    client: httpx.Client,
    www_authenticate: str,
    *,
    mirror_host: str | None,
    dns_resolver: DnsResolver | None,
    environ: Mapping[str, str] | None,
) -> str:
    parsed = _parse_www_authenticate_bearer(www_authenticate)
    if parsed is None:
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            "OCI registry returned HTTP 401 without a supported Bearer WWW-Authenticate challenge.",
            "Pin the container image with '@sha256:<64hex>' or pass it via UpstreamRef.oci_digests.",
            exit_code=2,
        )
    realm, query_params = parsed
    token_url = _build_token_url(realm, query_params)
    status, _headers, body = _oci_request(
        client,
        "GET",
        token_url,
        headers={"Accept": "application/json"},
        max_bytes=_MAX_TOKEN_BYTES,
        mirror_host=mirror_host,
        dns_resolver=dns_resolver,
        environ=environ,
        bearer_token=None,
    )
    if status != 200:
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"OCI anonymous token exchange failed with HTTP {status}.",
            "Verify the image is publicly accessible or supply its '@sha256:<64hex>' digest.",
            exit_code=2,
        )
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"OCI token endpoint returned invalid JSON: {exc}",
            "Pin the container image with '@sha256:<64hex>'.",
            exit_code=2,
        ) from None
    token = payload.get("token") or payload.get("access_token") if isinstance(payload, Mapping) else None
    if not isinstance(token, str) or not token or any(ch.isspace() or ord(ch) < 0x21 or ord(ch) > 0x7E for ch in token):
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            "OCI token endpoint response did not contain a valid bearer token.",
            "Pin the container image with '@sha256:<64hex>'.",
            exit_code=2,
        )
    return token


def _extract_valid_digest(headers: httpx.Headers) -> str | None:
    raw = headers.get("docker-content-digest")
    if not raw:
        return None
    cleaned = raw.strip().lower()
    if OCI_DIGEST_RE.fullmatch(cleaned):
        return cleaned
    return None


def resolve_oci_image_digest(
    raw_image: str,
    *,
    client: httpx.Client | None = None,
    mirror: str = "",
    timeout: float = 15.0,
    dns_resolver: DnsResolver | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve an OCI image tag reference to an immutable ``sha256:<64hex>`` digest.

    Enforces a strict public OCI registry allowlist and SSRF private-IP checks on
    every manifest request, redirect, and ``WWW-Authenticate: Bearer realm=...``
    token exchange. Never forwards ``HF_TOKEN``, ``GITHUB_TOKEN``, or
    ``ALK_UPSTREAM_TOKEN`` to container registries.
    """
    cleaned = raw_image.strip() if isinstance(raw_image, str) else ""
    if "@" in cleaned:
        _repo_part, digest_part = cleaned.split("@", 1)
        norm_digest = digest_part.strip().lower()
        if OCI_DIGEST_RE.fullmatch(norm_digest):
            return norm_digest
        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Container image {raw_image!r} has invalid digest {digest_part!r}.",
            "Use an immutable '@sha256:<64 lowercase hex>' digest.",
            exit_code=2,
        )

    env = os.environ if environ is None else environ
    mirror_raw = mirror.strip() if isinstance(mirror, str) and mirror.strip() else env.get(MIRROR_ENV_VAR, "")
    mirror_host = _extract_mirror_host(mirror_raw)

    registry, repository, tag = parse_oci_image_ref(cleaned)
    manifest_url = (
        f"https://{registry}/v2/{_quote_posix_path(repository)}/manifests/{quote(tag, safe='')}"
    )

    # Validate upfront before creating any client or sending traffic.
    _validate_oci_url(
        manifest_url,
        mirror_host=mirror_host,
        dns_resolver=dns_resolver,
        environ=env,
    )

    owns_client = client is None
    active_client = (
        httpx.Client(follow_redirects=False, timeout=timeout)
        if client is None
        else client
    )
    try:
        manifest_headers = {"Accept": OCI_MANIFEST_ACCEPT}
        bearer_token: str | None = None

        status, resp_headers, _ = _oci_request(
            active_client,
            "HEAD",
            manifest_url,
            headers=manifest_headers,
            max_bytes=MAX_MANIFEST_BYTES,
            mirror_host=mirror_host,
            dns_resolver=dns_resolver,
            environ=env,
            bearer_token=None,
        )

        if status == 401:
            www_auth = resp_headers.get("www-authenticate", "")
            bearer_token = _exchange_anonymous_bearer_token(
                active_client,
                www_auth,
                mirror_host=mirror_host,
                dns_resolver=dns_resolver,
                environ=env,
            )
            status, resp_headers, _ = _oci_request(
                active_client,
                "HEAD",
                manifest_url,
                headers=manifest_headers,
                max_bytes=MAX_MANIFEST_BYTES,
                mirror_host=mirror_host,
                dns_resolver=dns_resolver,
                environ=env,
                bearer_token=bearer_token,
            )

        if status == 200:
            digest = _extract_valid_digest(resp_headers)
            if digest is not None:
                return digest

        # Fallback to bounded GET only if HEAD succeeded without Docker-Content-Digest
        # or if registry returned 405 Method Not Allowed for HEAD.
        if status in (200, 405):
            get_status, get_headers, body = _oci_request(
                active_client,
                "GET",
                manifest_url,
                headers=manifest_headers,
                max_bytes=MAX_MANIFEST_BYTES,
                mirror_host=mirror_host,
                dns_resolver=dns_resolver,
                environ=env,
                bearer_token=bearer_token,
            )
            if get_status == 200:
                digest = _extract_valid_digest(get_headers)
                if digest is not None:
                    return digest
                if body:
                    computed = f"sha256:{hashlib.sha256(body).hexdigest()}"
                    if OCI_DIGEST_RE.fullmatch(computed):
                        return computed
            status = get_status

        raise UpstreamImportError(
            ImportErrorCode.DIGEST_REQUIRED,
            f"Could not resolve immutable OCI digest for {raw_image!r} (HTTP {status}).",
            "Verify the image tag exists on a public registry or supply '@sha256:<64hex>' explicitly.",
            exit_code=2,
        )
    finally:
        if owns_client:
            active_client.close()
