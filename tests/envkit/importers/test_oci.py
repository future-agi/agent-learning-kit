"""Unit tests for SSRF-safe OCI Distribution v2 digest resolver and HttpFetcher caching."""

from __future__ import annotations

import hashlib
import json
import socket
from typing import Any

import httpx
import pytest

from fi.alk.envkit.importers.contracts import ImportErrorCode, UpstreamImportError
from fi.alk.envkit.importers.fetch import HttpFetcher
from fi.alk.envkit.importers.oci import (
    MAX_MANIFEST_BYTES,
    parse_oci_image_ref,
    resolve_oci_image_digest,
)

DIGEST_A = "sha256:" + ("a" * 64)
DIGEST_B = "sha256:" + ("b" * 64)


def _fake_dns(ip_map: dict[str, list[str]]) -> Any:
    def _resolver(hostname: str, port: int) -> list[Any]:
        ips = ip_map.get(hostname)
        if not ips:
            raise socket.gaierror(f"no mock DNS for {hostname}")
        out: list[Any] = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            out.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return out

    return _resolver


PUBLIC_OCI_DNS = _fake_dns(
    {
        "registry-1.docker.io": ["34.195.49.10"],
        "auth.docker.io": ["34.195.49.11"],
        "ghcr.io": ["140.82.121.34"],
        "us-central1-docker.pkg.dev": ["74.125.195.82"],
        "mirror.futureagi.com": ["34.120.1.5"],
    }
)


@pytest.mark.parametrize(
    ("raw_image", "expected"),
    [
        ("python:3.12-slim", ("registry-1.docker.io", "library/python", "3.12-slim")),
        ("ubuntu", ("registry-1.docker.io", "library/ubuntu", "latest")),
        (
            "alexgshaw/adaptive-rejection-sampler:20251031",
            ("registry-1.docker.io", "alexgshaw/adaptive-rejection-sampler", "20251031"),
        ),
        ("docker.io/python:3.12", ("registry-1.docker.io", "library/python", "3.12")),
        ("index.docker.io/org/app:v2", ("registry-1.docker.io", "org/app", "v2")),
        ("ghcr.io/org/tool:1.0.0", ("ghcr.io", "org/tool", "1.0.0")),
        (
            "us-central1-docker.pkg.dev/my-proj/my-repo/img:2026",
            ("us-central1-docker.pkg.dev", "my-proj/my-repo/img", "2026"),
        ),
    ],
)
def test_parse_oci_image_ref_normalizes_docker_hub_and_registries(
    raw_image: str,
    expected: tuple[str, str, str],
) -> None:
    assert parse_oci_image_ref(raw_image) == expected


def test_resolve_oci_digest_anonymous_bearer_token_flow_and_no_token_leak() -> None:
    requests_seen: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        requests_seen.append((request.method, str(request.url), auth))

        # Never leak HF_TOKEN or GITHUB_TOKEN to OCI registries or auth realms.
        assert auth != "Bearer hf_secret_token_999"
        assert auth != "Bearer ghp_secret_token_888"

        if request.url.host == "registry-1.docker.io":
            assert request.method == "HEAD"
            assert request.url.path == "/v2/alexgshaw/adaptive-rejection-sampler/manifests/20251031"
            assert "application/vnd.oci.image.index.v1+json" in request.headers["accept"]
            if auth is None:
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            'Bearer realm="https://auth.docker.io/token",'
                            'service="registry.docker.io",'
                            'scope="repository:alexgshaw/adaptive-rejection-sampler:pull"'
                        )
                    },
                )
            assert auth == "Bearer anon-docker-jwt-123"
            return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST_A})

        if request.url.host == "auth.docker.io":
            assert request.method == "GET"
            assert auth is None
            assert request.url.params["service"] == "registry.docker.io"
            assert request.url.params["scope"] == "repository:alexgshaw/adaptive-rejection-sampler:pull"
            return httpx.Response(200, json={"token": "anon-docker-jwt-123"})

        raise AssertionError(f"Unexpected host: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        digest = resolve_oci_image_digest(
            "alexgshaw/adaptive-rejection-sampler:20251031",
            client=client,
            dns_resolver=PUBLIC_OCI_DNS,
            environ={
                "HF_TOKEN": "hf_secret_token_999",
                "GITHUB_TOKEN": "ghp_secret_token_888",
            },
        )

    assert digest == DIGEST_A
    assert len(requests_seen) == 3
    assert requests_seen[0][0] == "HEAD"
    assert requests_seen[1][0] == "GET"
    assert requests_seen[2][0] == "HEAD"


def test_resolve_oci_digest_falls_back_to_bounded_get_when_head_lacks_digest() -> None:
    manifest_bytes = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json"}).encode("utf-8")
    expected_sha = f"sha256:{hashlib.sha256(manifest_bytes).hexdigest()}"
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "HEAD":
            return httpx.Response(200)
        return httpx.Response(200, content=manifest_bytes)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        digest = resolve_oci_image_digest(
            "ghcr.io/org/demo:v1",
            client=client,
            dns_resolver=PUBLIC_OCI_DNS,
        )

    assert methods == ["HEAD", "GET"]
    assert digest == expected_sha


def test_resolve_oci_digest_rejects_oversized_get_manifest() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200)
        return httpx.Response(200, content=b"x" * (MAX_MANIFEST_BYTES + 10))

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        with pytest.raises(UpstreamImportError) as exc_info:
            resolve_oci_image_digest(
                "ghcr.io/org/huge:v1",
                client=client,
                dns_resolver=PUBLIC_OCI_DNS,
            )
    assert exc_info.value.code is ImportErrorCode.SIZE_LIMIT


@pytest.mark.parametrize(
    "disallowed_image",
    [
        "evil.example.com/org/app:v1",
        "huggingface.co/org/app:v1",
        "169.254.169.254/latest/meta-data:v1",
        "127.0.0.1/app:v1",
        "localhost:5000/app:v1",
        "ghcr.io:8443/org/app:v1",
        "evil.us-central1-docker.pkg.dev/p/r/i:v1",
    ],
)
def test_resolve_oci_digest_rejects_non_allowlisted_registry_hosts(
    disallowed_image: str,
) -> None:
    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Should never send HTTP request to {request.url}")

    with httpx.Client(transport=httpx.MockTransport(fail_if_called), follow_redirects=False) as client:
        with pytest.raises(UpstreamImportError) as exc_info:
            resolve_oci_image_digest(
                disallowed_image,
                client=client,
                dns_resolver=PUBLIC_OCI_DNS,
            )
    assert exc_info.value.code is ImportErrorCode.FETCH_DENIED


def test_resolve_oci_digest_rejects_private_dns_and_malicious_auth_realm() -> None:
    # 1. Private DNS IP on an allowlisted registry host -> FETCH_DENIED
    private_dns = _fake_dns({"ghcr.io": ["169.254.169.254"]})
    with httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200)),
        follow_redirects=False,
    ) as client:
        with pytest.raises(UpstreamImportError) as exc_private:
            resolve_oci_image_digest("ghcr.io/org/app:v1", client=client, dns_resolver=private_dns)
    assert exc_private.value.code is ImportErrorCode.FETCH_DENIED

    # 2. Malicious WWW-Authenticate realm pointing to evil/metadata host -> FETCH_DENIED
    seen_hosts: list[str] = []

    def bad_realm_handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host or "")
        return httpx.Response(
            401,
            headers={
                "WWW-Authenticate": 'Bearer realm="https://169.254.169.254/latest/meta-data/",service="evil"'
            },
        )

    with httpx.Client(transport=httpx.MockTransport(bad_realm_handler), follow_redirects=False) as client:
        with pytest.raises(UpstreamImportError) as exc_realm:
            resolve_oci_image_digest(
                "ghcr.io/org/app:v1",
                client=client,
                dns_resolver=PUBLIC_OCI_DNS,
            )
    assert exc_realm.value.code is ImportErrorCode.FETCH_DENIED
    assert seen_hosts == ["ghcr.io"]


def test_resolve_oci_digest_validates_digest_format_and_allows_configured_mirror() -> None:
    # Invalid digest header -> DIGEST_REQUIRED
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, headers={"Docker-Content-Digest": "sha256:not-64-hex"})
        ),
        follow_redirects=False,
    ) as client:
        with pytest.raises(UpstreamImportError) as exc_bad:
            resolve_oci_image_digest(
                "ghcr.io/org/bad:v1",
                client=client,
                dns_resolver=PUBLIC_OCI_DNS,
            )
    assert exc_bad.value.code is ImportErrorCode.DIGEST_REQUIRED

    # Configured mirror host is allowed
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, headers={"Docker-Content-Digest": DIGEST_B})
        ),
        follow_redirects=False,
    ) as client:
        digest = resolve_oci_image_digest(
            "mirror.futureagi.com/library/python:3.12-slim",
            client=client,
            mirror="https://mirror.futureagi.com",
            dns_resolver=PUBLIC_OCI_DNS,
        )
    assert digest == DIGEST_B


def test_http_fetcher_resolve_oci_digest_caches_per_instance() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, headers={"Docker-Content-Digest": DIGEST_A})

    with HttpFetcher(
        transport=httpx.MockTransport(handler),
        dns_resolver=PUBLIC_OCI_DNS,
    ) as fetcher:
        first = fetcher.resolve_oci_digest("ghcr.io/org/app:v1")
        second = fetcher.resolve_oci_digest("ghcr.io/org/app:v1")
        assert first == DIGEST_A
        assert second == DIGEST_A
        assert calls == 1
