"""Comprehensive tests for daemonless OCI registry inspection, CLI entrypoint, and trust checks."""

from __future__ import annotations

import datetime
import gzip
import hashlib
import io
import json
import socket
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from fi.alk.harness.catalogue import CATALOGUE, Catalogue, SubGoal
from fi.alk.harness.container_image import (
    TRUSTED_PROBE_SOURCES,
    ContainerImageError,
    ContainerImageInspection,
    ContainerImageRef,
    ContainerRuntime,
    RegistryAuth,
    container_image_file,
    inspect_container_image,
    load_hosted_container_image,
    oci,
    probe,
    proof,
    prove_container_world,
    seal_container_suite,
    seal_container_world,
    verify_oci_image_digest,
)
from fi.alk.harness.container_image import __main__ as container_image_cli
from fi.alk.harness.container_image.oci import (
    MEDIA_OCI_INDEX,
    MEDIA_OCI_MANIFEST,
    ZSTD_MAGIC,
    OciRegistryClient,
    parse_image_ref,
)
from fi.alk.harness.container_image.probe import (
    LocalFixtureProbeRunner,
    OciRegistryProbeRunner,
    _extract_allowlisted,
)
from fi.alk.harness.container_image.world_builder import validate_inspection_schema
from fi.alk.harness.folder import write_folder
from fi.alk.harness.releases import (
    POLICY,
    POLICY_TABLE,
    TOOLS,
    WORLD_IMPLEMENTATION,
    ReleaseError,
    world_tool_specs,
)
from fi.alk.harness.scenario import Scenario, Step
from fi.alk.harness.world.runtime import GeneratedWorld
from fi.alk.harness.world.snapshot import save as save_world_snapshot

SENTINEL_EMAIL = "SECRET_ROW_alice.oci@corp.internal"
SENTINEL_PHONE = "+1-415-555-0199"


def _sha256_digest(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _make_tar_bytes(
    entries: list[tuple[str, bytes | str | None, str]],
    *,
    compress_gzip: bool = True,
) -> bytes:
    """Build tar (or tar.gz) bytes from ``(name, payload, kind)`` entries.

    ``kind`` is one of ``"file"``, ``"symlink"``, ``"fifo"``, ``"chr"``, ``"dir"``.
    """
    raw_buf = io.BytesIO()
    with tarfile.open(fileobj=raw_buf, mode="w") as tf:
        for name, payload, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "file":
                data = (
                    payload.encode("utf-8")
                    if isinstance(payload, str)
                    else (payload or b"")
                )
                info.type = tarfile.REGTYPE
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = str(payload or "")
                tf.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                tf.addfile(info)
            elif kind == "chr":
                info.type = tarfile.CHRTYPE
                tf.addfile(info)
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            else:
                raise ValueError(f"unsupported kind: {kind}")
    tar_data = raw_buf.getvalue()
    if not compress_gzip:
        return tar_data
    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb", mtime=0) as gz:
        gz.write(tar_data)
    return gz_buf.getvalue()


def _create_sample_sqlite_bytes() -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "app.sqlite"
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                f"""
                PRAGMA foreign_keys = ON;
                CREATE TABLE customers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    full_name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    phone TEXT
                );
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY,
                    customer_id INTEGER NOT NULL REFERENCES customers(id),
                    status TEXT NOT NULL CHECK (status IN ('open', 'shipped', 'refunded')),
                    total_cents INTEGER NOT NULL
                );
                INSERT INTO customers (full_name, email, phone)
                VALUES ('Alice Secret', '{SENTINEL_EMAIL}', '{SENTINEL_PHONE}');
                INSERT INTO orders (id, customer_id, status, total_cents)
                VALUES (1, 1, 'open', 4200);
                """
            )
            conn.commit()
        finally:
            conn.close()
        return db_path.read_bytes()


def _sample_openapi_spec() -> dict[str, Any]:
    return {
        "openapi": "3.0.3",
        "info": {"title": "Orders API", "version": "1.0.0"},
        "paths": {
            "/orders/{order_id}": {
                "get": {
                    "operationId": "get_order",
                    "summary": "Fetch an order by ID",
                    "parameters": [
                        {
                            "name": "order_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/orders/{order_id}/refund": {
                "post": {
                    "operationId": "refund_order",
                    "summary": "Refund an order",
                    "parameters": [
                        {
                            "name": "order_id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {"200": {"description": "refunded"}},
                }
            },
        },
    }


def _generate_test_tls_files(
    tmp_dir: Path,
    hostnames: tuple[str, ...] = ("registry.test", "auth.test", "cdn.test"),
) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0])])
    san = x509.SubjectAlternativeName([x509.DNSName(h) for h in hostnames])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=2))
        .add_extension(san, critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_dir / "test-cert.pem"
    key_path = tmp_dir / "test-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


class FakeOciRegistry:
    """In-process TLS HTTPS OCI registry + auth server + CDN redirect server for tests."""

    def __init__(self, tmp_dir: Path) -> None:
        self.manifests: dict[tuple[str, str], tuple[bytes, dict[str, str]]] = {}
        self.blobs: dict[str, bytes] = {}
        self.blob_redirects: dict[str, str] = {}
        self.slow_blobs: dict[str, float] = {}
        self.auth_mode: str = "none"  # "none" | "anon_bearer" | "basic_bearer" | "direct_basic" | "forbid_403"
        self.expected_basic: str | None = None  # base64(user:pass)
        self.issued_token: str = "issued-bearer-tok-987654"
        self.requests: list[dict[str, Any]] = []

        cert_path, key_path = _generate_test_tls_files(tmp_dir)
        self.client_ssl_ctx = ssl.create_default_context(cafile=str(cert_path))

        registry = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return None

            def _send(
                self,
                status: int,
                body: bytes = b"",
                headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                hdrs = {"Content-Length": str(len(body)), "Connection": "close"}
                if headers:
                    hdrs.update(headers)
                for k, v in hdrs.items():
                    self.send_header(k, v)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self) -> None:
                host_hdr = self.headers.get("Host", "")
                auth_hdr = self.headers.get("Authorization")
                registry.requests.append(
                    {
                        "host": host_hdr,
                        "path": self.path,
                        "authorization": auth_hdr,
                    }
                )

                # Token endpoint
                if self.path.startswith("/token"):
                    if registry.auth_mode == "basic_bearer":
                        expected = f"Basic {registry.expected_basic}"
                        if auth_hdr != expected:
                            self._send(401, b'{"errors":[{"code":"UNAUTHORIZED"}]}')
                            return
                    payload = json.dumps({"token": registry.issued_token}).encode(
                        "utf-8"
                    )
                    self._send(200, payload, {"Content-Type": "application/json"})
                    return

                # Redirect loop endpoint
                if self.path.startswith("/loop/"):
                    hop = int(self.path.rsplit("/", 1)[1])
                    self._send(
                        302,
                        b"",
                        {"Location": f"/loop/{hop + 1}"},
                    )
                    return

                # CDN direct blob endpoint (cross-origin target)
                if self.path.startswith("/cdn/blobs/"):
                    digest = self.path.split("/cdn/blobs/", 1)[1]
                    if digest in registry.slow_blobs:
                        time.sleep(registry.slow_blobs[digest])
                    data = registry.blobs.get(digest)
                    if data is None:
                        self._send(404, b"not found")
                        return
                    self._send(200, data, {"Content-Type": "application/octet-stream"})
                    return

                # Registry /v2/ endpoints
                if registry.auth_mode == "forbid_403":
                    self._send(403, b"forbidden")
                    return
                if registry.auth_mode in ("anon_bearer", "basic_bearer"):
                    if auth_hdr != f"Bearer {registry.issued_token}":
                        challenge = (
                            f'Bearer realm="https://auth.test:{registry.port}/token",'
                            f'service="registry.test",scope="repository:acme/app:pull"'
                        )
                        self._send(
                            401, b"unauthorized", {"WWW-Authenticate": challenge}
                        )
                        return
                elif registry.auth_mode == "direct_basic":
                    expected = f"Basic {registry.expected_basic}"
                    if auth_hdr != expected:
                        self._send(
                            401,
                            b"unauthorized",
                            {"WWW-Authenticate": 'Basic realm="PrivateRegistry"'},
                        )
                        return

                if "/manifests/" in self.path:
                    prefix, reference = self.path.split("/manifests/", 1)
                    repo = prefix.removeprefix("/v2/")
                    entry = registry.manifests.get((repo, reference))
                    if entry is None:
                        self._send(404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
                        return
                    raw, extra_headers = entry
                    headers = {
                        "Content-Type": MEDIA_OCI_MANIFEST,
                        "Docker-Content-Digest": _sha256_digest(raw),
                        **extra_headers,
                    }
                    self._send(200, raw, headers)
                    return

                if "/blobs/" in self.path:
                    digest = self.path.split("/blobs/", 1)[1]
                    if digest in registry.blob_redirects:
                        self._send(
                            307,
                            b"",
                            {"Location": registry.blob_redirects[digest]},
                        )
                        return
                    if digest in registry.slow_blobs:
                        time.sleep(registry.slow_blobs[digest])
                    data = registry.blobs.get(digest)
                    if data is None:
                        self._send(404, b"blob not found")
                        return
                    self._send(200, data, {"Content-Type": "application/octet-stream"})
                    return

                self._send(404, b"not found")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ssl.minimum_version = ssl.TLSVersion.TLSv1_2
        server_ssl.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        self._server.socket = server_ssl.wrap_socket(
            self._server.socket, server_side=True
        )
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def registry_authority(self) -> str:
        return f"registry.test:{self.port}"

    def connector(
        self, host: str, port: int, *, timeout: float = 30.0
    ) -> socket.socket:
        """Route only ``*.test`` hosts to the local TLS test server; validate everything else for real."""
        if host.endswith(".test") and port == self.port:
            return socket.create_connection(("127.0.0.1", self.port), timeout=timeout)
        return oci._default_validated_connect(host, port, timeout=timeout)

    def put_image(
        self,
        repo: str,
        tag: str,
        *,
        layers: list[tuple[bytes, str]],
        working_dir: str = "/app",
        labels: dict[str, str] | None = None,
        manifest_media_type: str = MEDIA_OCI_MANIFEST,
        extra_manifest_headers: dict[str, str] | None = None,
    ) -> tuple[str, str]:
        """Store config, layers, and manifest in the fake registry; return ``(manifest_digest, config_digest)``."""
        config_doc = {
            "architecture": "amd64",
            "os": "linux",
            "config": {
                "WorkingDir": working_dir,
                "Labels": dict(labels or {}),
            },
        }
        config_bytes = json.dumps(config_doc).encode("utf-8")
        config_digest = _sha256_digest(config_bytes)
        self.blobs[config_digest] = config_bytes

        layer_descs = []
        for layer_bytes, media_type in layers:
            ld = _sha256_digest(layer_bytes)
            self.blobs[ld] = layer_bytes
            layer_descs.append(
                {"mediaType": media_type, "digest": ld, "size": len(layer_bytes)}
            )

        manifest_doc = {
            "schemaVersion": 2,
            "mediaType": manifest_media_type,
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": config_digest,
                "size": len(config_bytes),
            },
            "layers": layer_descs,
        }
        manifest_bytes = json.dumps(manifest_doc).encode("utf-8")
        manifest_digest = _sha256_digest(manifest_bytes)
        hdrs = {"Content-Type": manifest_media_type, **(extra_manifest_headers or {})}
        self.manifests[(repo, tag)] = (manifest_bytes, hdrs)
        self.manifests[(repo, manifest_digest)] = (manifest_bytes, hdrs)
        return manifest_digest, config_digest

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def fake_registry(tmp_path: Path):
    reg = FakeOciRegistry(tmp_path)
    try:
        yield reg
    finally:
        reg.close()


# ---------------------------------------------------------------------------
# 1. Image name parsing & Docker Hub normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "registry", "host", "port", "repo", "display", "tag", "digest"),
    [
        (
            "nginx:alpine",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "library/nginx",
            "nginx",
            "alpine",
            None,
        ),
        (
            "python:3.12-slim",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "library/python",
            "python",
            "3.12-slim",
            None,
        ),
        (
            "python",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "library/python",
            "python",
            "latest",
            None,
        ),
        (
            "myorg/myapp:v1",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "myorg/myapp",
            "myorg/myapp",
            "v1",
            None,
        ),
        (
            "docker.io/nginx:alpine",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "library/nginx",
            "nginx",
            "alpine",
            None,
        ),
        (
            "docker.io/library/python:3.12-slim",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "library/python",
            "python",
            "3.12-slim",
            None,
        ),
        (
            "index.docker.io/library/nginx:latest",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "library/nginx",
            "nginx",
            "latest",
            None,
        ),
        (
            "registry-1.docker.io/myorg/app:v2",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "myorg/app",
            "myorg/app",
            "v2",
            None,
        ),
        (
            "ghcr.io/astral-sh/uv:latest",
            "ghcr.io",
            "ghcr.io",
            443,
            "astral-sh/uv",
            "ghcr.io/astral-sh/uv",
            "latest",
            None,
        ),
        (
            "registry.example.com:8443/team/svc:v1",
            "registry.example.com:8443",
            "registry.example.com",
            8443,
            "team/svc",
            "registry.example.com:8443/team/svc",
            "v1",
            None,
        ),
        (
            "registry.example.com:8443/team/svc",
            "registry.example.com:8443",
            "registry.example.com",
            8443,
            "team/svc",
            "registry.example.com:8443/team/svc",
            "latest",
            None,
        ),
        (
            f"ghcr.io/acme/app@sha256:{'a' * 64}",
            "ghcr.io",
            "ghcr.io",
            443,
            "acme/app",
            "ghcr.io/acme/app",
            None,
            f"sha256:{'a' * 64}",
        ),
        (
            f"python:3.12-slim@sha256:{'b' * 64}",
            "registry-1.docker.io",
            "registry-1.docker.io",
            443,
            "library/python",
            "python",
            "3.12-slim",
            f"sha256:{'b' * 64}",
        ),
    ],
)
def test_parse_image_ref_normalization(
    raw: str,
    registry: str,
    host: str,
    port: int,
    repo: str,
    display: str,
    tag: str | None,
    digest: str | None,
) -> None:
    parsed = parse_image_ref(raw)
    assert parsed.registry == registry
    assert parsed.host == host
    assert parsed.port == port
    assert parsed.repository == repo
    assert parsed.display_repo == display
    assert parsed.tag == tag
    assert parsed.digest == digest
    sample_digest = f"sha256:{'c' * 64}"
    assert parsed.pinned_ref(sample_digest) == f"{display}@{sample_digest}"


# ---------------------------------------------------------------------------
# 2. Auth flows & error codes
# ---------------------------------------------------------------------------


def test_oci_auth_anonymous_bearer(fake_registry: FakeOciRegistry) -> None:
    fake_registry.auth_mode = "anon_bearer"
    layer = _make_tar_bytes([("app/schema.sql", "CREATE TABLE t (id INT);", "file")])
    manifest_digest, _ = fake_registry.put_image(
        "acme/app",
        "v1",
        layers=[(layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )
    client = OciRegistryClient(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    resolved = client.resolve_image(f"{fake_registry.registry_authority}/acme/app:v1")
    assert resolved.pinned_digest == manifest_digest
    assert any(r["path"].startswith("/token") for r in fake_registry.requests)


def test_oci_auth_basic_to_bearer_and_secret_redaction(
    fake_registry: FakeOciRegistry,
) -> None:
    secret_tok = "ghp_SUPER_SECRET_TOKEN_XYZ_999"
    secret_user = "ci-robot-reader"
    auth = RegistryAuth(username=secret_user, token=secret_tok)
    fake_registry.auth_mode = "basic_bearer"
    fake_registry.expected_basic = auth.docker_auth_b64()
    layer = _make_tar_bytes([("app/schema.sql", "CREATE TABLE t (id INT);", "file")])
    manifest_digest, _ = fake_registry.put_image(
        "acme/app",
        "v1",
        layers=[(layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )

    # Without credentials -> private_registry_auth_required
    anon_client = OciRegistryClient(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    with pytest.raises(ContainerImageError) as exc_anon:
        anon_client.resolve_image(f"{fake_registry.registry_authority}/acme/app:v1")
    assert exc_anon.value.code == "private_registry_auth_required"
    assert exc_anon.value.failed_stage == "verify_access"

    # With wrong credentials -> private_registry_auth_required, no token leaked
    wrong_auth = RegistryAuth(username=secret_user, token="WRONG_SECRET_TOKEN_ABC_123")
    bad_client = OciRegistryClient(
        registry_auth=wrong_auth,
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    with pytest.raises(ContainerImageError) as exc_bad:
        bad_client.resolve_image(f"{fake_registry.registry_authority}/acme/app:v1")
    assert exc_bad.value.code == "private_registry_auth_required"
    assert "WRONG_SECRET_TOKEN_ABC_123" not in str(exc_bad.value)
    assert secret_user not in str(exc_bad.value)

    # With valid credentials -> succeeds
    ok_client = OciRegistryClient(
        registry_auth=auth,
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    resolved = ok_client.resolve_image(
        f"{fake_registry.registry_authority}/acme/app:v1"
    )
    assert resolved.pinned_digest == manifest_digest


def test_oci_auth_direct_basic_403_and_404(fake_registry: FakeOciRegistry) -> None:
    auth = RegistryAuth(username="reader", token="direct-basic-secret-42")
    fake_registry.auth_mode = "direct_basic"
    fake_registry.expected_basic = auth.docker_auth_b64()
    layer = _make_tar_bytes([("app/schema.sql", "CREATE TABLE t (id INT);", "file")])
    manifest_digest, _ = fake_registry.put_image(
        "acme/app",
        "v1",
        layers=[(layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )

    with pytest.raises(ContainerImageError) as exc_no_auth:
        OciRegistryClient(
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        ).resolve_image(f"{fake_registry.registry_authority}/acme/app:v1")
    assert exc_no_auth.value.code == "private_registry_auth_required"

    ok = OciRegistryClient(
        registry_auth=auth,
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    ).resolve_image(f"{fake_registry.registry_authority}/acme/app:v1")
    assert ok.pinned_digest == manifest_digest

    # 404 image_not_found
    with pytest.raises(ContainerImageError) as exc_404:
        OciRegistryClient(
            registry_auth=auth,
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        ).resolve_image(f"{fake_registry.registry_authority}/acme/missing:v1")
    assert exc_404.value.code == "image_not_found"
    assert exc_404.value.failed_stage == "resolve_digest"

    # 403 private_registry_auth_required
    fake_registry.auth_mode = "forbid_403"
    with pytest.raises(ContainerImageError) as exc_403:
        OciRegistryClient(
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        ).resolve_image(f"{fake_registry.registry_authority}/acme/app:v1")
    assert exc_403.value.code == "private_registry_auth_required"


# ---------------------------------------------------------------------------
# 3. Multi-arch index selection & digest verification
# ---------------------------------------------------------------------------


def test_oci_multi_arch_prefers_linux_amd64_and_skips_attestation(
    fake_registry: FakeOciRegistry,
) -> None:
    arm_layer = _make_tar_bytes(
        [("app/arch.sql", "CREATE TABLE arm_tbl (id INT);", "file")]
    )
    amd_layer = _make_tar_bytes(
        [("app/arch.sql", "CREATE TABLE amd_tbl (id INT);", "file")]
    )
    arm_digest, _ = fake_registry.put_image(
        "acme/multi",
        "arm64",
        layers=[(arm_layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )
    amd_digest, _ = fake_registry.put_image(
        "acme/multi",
        "amd64",
        layers=[(amd_layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )
    index_doc = {
        "schemaVersion": 2,
        "mediaType": MEDIA_OCI_INDEX,
        "manifests": [
            {
                "mediaType": MEDIA_OCI_MANIFEST,
                "digest": f"sha256:{'f' * 64}",
                "size": 100,
                "platform": {"os": "unknown", "architecture": "unknown"},
                "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
            },
            {
                "mediaType": MEDIA_OCI_MANIFEST,
                "digest": arm_digest,
                "size": 100,
                "platform": {"os": "linux", "architecture": "arm64"},
            },
            {
                "mediaType": MEDIA_OCI_MANIFEST,
                "digest": amd_digest,
                "size": 100,
                "platform": {"os": "linux", "architecture": "amd64"},
            },
        ],
    }
    index_bytes = json.dumps(index_doc).encode("utf-8")
    index_digest = _sha256_digest(index_bytes)
    fake_registry.manifests[("acme/multi", "v1")] = (
        index_bytes,
        {"Content-Type": MEDIA_OCI_INDEX},
    )

    client = OciRegistryClient(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    resolved = client.resolve_image(f"{fake_registry.registry_authority}/acme/multi:v1")
    # Pinned to the top-level index digest, just like docker pull
    assert resolved.pinned_digest == index_digest
    assert (
        resolved.pinned_ref
        == f"{fake_registry.registry_authority}/acme/multi@{index_digest}"
    )
    # Selected linux/amd64 layer
    assert resolved.layers[0].digest == _sha256_digest(amd_layer)


def test_oci_digest_mismatch_manifest_config_and_layer(
    fake_registry: FakeOciRegistry,
) -> None:
    layer = _make_tar_bytes([("app/schema.sql", "CREATE TABLE t (id INT);", "file")])
    manifest_digest, config_digest = fake_registry.put_image(
        "acme/tamper",
        "v1",
        layers=[(layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )

    # 1. Tampered manifest when pinned by digest
    wrong_digest = f"sha256:{'1' * 64}"
    fake_registry.manifests[("acme/tamper", wrong_digest)] = fake_registry.manifests[
        ("acme/tamper", manifest_digest)
    ]
    client = OciRegistryClient(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    with pytest.raises(ContainerImageError) as exc_m:
        client.resolve_image(
            f"{fake_registry.registry_authority}/acme/tamper@{wrong_digest}"
        )
    assert exc_m.value.code == "image_digest_mismatch"

    # 2. Tampered config blob
    orig_cfg = fake_registry.blobs[config_digest]
    fake_registry.blobs[config_digest] = orig_cfg + b" "
    with pytest.raises(ContainerImageError) as exc_c:
        client.resolve_image(f"{fake_registry.registry_authority}/acme/tamper:v1")
    assert exc_c.value.code == "image_digest_mismatch"
    fake_registry.blobs[config_digest] = orig_cfg

    # 3. Tampered layer blob
    resolved = client.resolve_image(
        f"{fake_registry.registry_authority}/acme/tamper:v1"
    )
    layer_digest = resolved.layers[0].digest
    fake_registry.blobs[layer_digest] = _make_tar_bytes(
        [("app/schema.sql", "CREATE TABLE hacked (id INT);", "file")]
    )
    with pytest.raises(ContainerImageError) as exc_l:
        client.stream_layer(resolved, resolved.layers[0], lambda s: s.read())
    assert exc_l.value.code == "image_digest_mismatch"


# ---------------------------------------------------------------------------
# 4. Cross-origin redirects & SSRF blocking
# ---------------------------------------------------------------------------


def test_oci_cross_origin_redirect_drops_authorization(
    fake_registry: FakeOciRegistry,
) -> None:
    fake_registry.auth_mode = "anon_bearer"
    layer = _make_tar_bytes([("app/schema.sql", "CREATE TABLE t (id INT);", "file")])
    fake_registry.put_image(
        "acme/app",
        "v1",
        layers=[(layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )
    layer_digest = _sha256_digest(layer)
    fake_registry.blob_redirects[layer_digest] = (
        f"https://cdn.test:{fake_registry.port}/cdn/blobs/{layer_digest}"
    )

    client = OciRegistryClient(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    resolved = client.resolve_image(f"{fake_registry.registry_authority}/acme/app:v1")
    captured: list[bytes] = []
    client.stream_layer(
        resolved, resolved.layers[0], lambda s: captured.append(s.read())
    )
    assert captured

    cdn_reqs = [
        r for r in fake_registry.requests if r["path"].startswith("/cdn/blobs/")
    ]
    assert len(cdn_reqs) == 1
    assert cdn_reqs[0]["authorization"] is None


@pytest.mark.parametrize(
    ("bad_target", "expected_host"),
    [
        ("https://127.0.0.1:443/secret", "127.0.0.1"),
        ("https://10.0.0.1/secret", "10.0.0.1"),
        ("https://169.254.169.254/latest/meta-data/", "169.254.169.254"),
        (
            "https://metadata.google.internal/computeMetadata/v1/",
            "metadata.google.internal",
        ),
        ("http://cdn.test/insecure", "cdn.test"),
    ],
)
def test_oci_ssrf_and_non_https_redirects_blocked(
    fake_registry: FakeOciRegistry, bad_target: str, expected_host: str
) -> None:
    layer = _make_tar_bytes([("app/schema.sql", "CREATE TABLE t (id INT);", "file")])
    fake_registry.put_image(
        "acme/ssrf",
        "v1",
        layers=[(layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )
    layer_digest = _sha256_digest(layer)
    fake_registry.blob_redirects[layer_digest] = bad_target

    client = OciRegistryClient(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    resolved = client.resolve_image(f"{fake_registry.registry_authority}/acme/ssrf:v1")
    with pytest.raises(ContainerImageError) as exc_info:
        client.stream_layer(resolved, resolved.layers[0], lambda s: s.read())
    assert exc_info.value.code == "network_refused"
    assert expected_host in exc_info.value.detail


def test_oci_redirect_hop_limit_enforced(fake_registry: FakeOciRegistry) -> None:
    layer = _make_tar_bytes([("app/schema.sql", "CREATE TABLE t (id INT);", "file")])
    fake_registry.put_image(
        "acme/loop",
        "v1",
        layers=[(layer, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )
    layer_digest = _sha256_digest(layer)
    fake_registry.blob_redirects[layer_digest] = "/loop/0"

    client = OciRegistryClient(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    resolved = client.resolve_image(f"{fake_registry.registry_authority}/acme/loop:v1")
    with pytest.raises(ContainerImageError) as exc_info:
        client.stream_layer(resolved, resolved.layers[0], lambda s: s.read())
    assert exc_info.value.code == "image_probe_failed"
    assert "redirect limit" in exc_info.value.detail


# ---------------------------------------------------------------------------
# 5. Limits, zstd rejection, whiteouts, and path safety
# ---------------------------------------------------------------------------


def test_oci_limits_manifest_layers_compressed_and_deadline(
    fake_registry: FakeOciRegistry,
) -> None:
    layer = _make_tar_bytes([("app/schema.sql", "CREATE TABLE t (id INT);", "file")])
    fake_registry.put_image(
        "acme/lim",
        "v1",
        layers=[
            (layer, "application/vnd.oci.image.layer.v1.tar+gzip"),
            (layer, "application/vnd.oci.image.layer.v1.tar+gzip"),
        ],
    )

    # Manifest size cap
    with pytest.raises(ContainerImageError) as exc_m:
        OciRegistryClient(
            max_manifest_bytes=32,
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        ).resolve_image(f"{fake_registry.registry_authority}/acme/lim:v1")
    assert exc_m.value.code == "image_export_too_large"

    # Layer count cap
    with pytest.raises(ContainerImageError) as exc_l:
        OciRegistryClient(
            max_layers=1,
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        ).resolve_image(f"{fake_registry.registry_authority}/acme/lim:v1")
    assert exc_l.value.code == "image_export_too_large"

    # Compressed byte cap
    with pytest.raises(ContainerImageError) as exc_b:
        OciRegistryClient(
            max_compressed_bytes=10,
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        ).resolve_image(f"{fake_registry.registry_authority}/acme/lim:v1")
    assert exc_b.value.code == "image_export_too_large"

    # Deadline timeout
    layer_digest = _sha256_digest(layer)
    fake_registry.slow_blobs[layer_digest] = 1.5
    client = OciRegistryClient(
        deadline=time.monotonic() + 0.35,
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    resolved = client.resolve_image(f"{fake_registry.registry_authority}/acme/lim:v1")
    with pytest.raises(ContainerImageError) as exc_t:
        client.stream_layer(resolved, resolved.layers[0], lambda s: s.read())
    assert exc_t.value.code == "inspection_timeout"
    assert exc_t.value.retryable is True


def test_oci_refuses_zstd_by_media_type_and_magic_bytes(
    fake_registry: FakeOciRegistry,
) -> None:
    zstd_blob = ZSTD_MAGIC + b"\x00\x01\x02\x03fake-zstd-payload"

    # 1. Refused by mediaType at manifest resolution
    fake_registry.put_image(
        "acme/zstd1",
        "v1",
        layers=[(zstd_blob, "application/vnd.oci.image.layer.v1.tar+zstd")],
    )
    client = OciRegistryClient(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
    )
    with pytest.raises(ContainerImageError) as exc_mt:
        client.resolve_image(f"{fake_registry.registry_authority}/acme/zstd1:v1")
    assert exc_mt.value.code == "unsupported_layer_compression"

    # 2. Refused by magic bytes even if mediaType pretends to be gzip
    fake_registry.put_image(
        "acme/zstd2",
        "v1",
        layers=[(zstd_blob, "application/vnd.oci.image.layer.v1.tar+gzip")],
    )
    resolved = client.resolve_image(f"{fake_registry.registry_authority}/acme/zstd2:v1")
    with pytest.raises(ContainerImageError) as exc_magic:
        client.stream_layer(resolved, resolved.layers[0], lambda s: s.read())
    assert exc_magic.value.code == "unsupported_layer_compression"


def test_extract_allowlisted_whiteouts_and_path_safety(tmp_path: Path) -> None:
    export_dir = tmp_path / "export"
    export_dir.mkdir()

    layer1 = _make_tar_bytes(
        [
            ("app/old.sql", "CREATE TABLE old_t (id INT);", "file"),
            ("app/keep.sql", "CREATE TABLE keep_t (id INT);", "file"),
            ("app/sub/a.sql", "CREATE TABLE a_t (id INT);", "file"),
            ("app/sub/b.sql", "CREATE TABLE b_t (id INT);", "file"),
            ("outside/ignored.sql", "CREATE TABLE out_t (id INT);", "file"),
        ],
        compress_gzip=False,
    )
    layer2 = _make_tar_bytes(
        [
            ("app/.wh.old.sql", b"", "file"),
            ("app/sub/.wh..wh..opq", b"", "file"),
            ("app/sub/c.sql", "CREATE TABLE c_t (id INT);", "file"),
            ("../escape.sql", "CREATE TABLE evil1 (id INT);", "file"),
            ("app/../../escape2.sql", "CREATE TABLE evil2 (id INT);", "file"),
            ("/etc/abs.sql", "CREATE TABLE evil3 (id INT);", "file"),
            ("app/symlink_abs.sql", "/etc/passwd", "symlink"),
            ("app/symlink_rel.sql", "../../../etc/passwd", "symlink"),
            ("app/fifo.sql", None, "fifo"),
            ("app/dev.sql", None, "chr"),
            ("var/lib/postgresql/data/pg.sql", "CREATE TABLE pg (id INT);", "file"),
        ],
        compress_gzip=False,
    )

    for layer_bytes in (layer1, layer2):
        _extract_allowlisted(
            io.BytesIO(layer_bytes),
            export_dir,
            image_root="/",
            allowed_dir_prefixes=("/app",),
            apply_whiteouts=True,
        )

    assert not (export_dir / "app" / "old.sql").exists()
    assert (export_dir / "app" / "keep.sql").is_file()
    assert not (export_dir / "app" / "sub" / "a.sql").exists()
    assert not (export_dir / "app" / "sub" / "b.sql").exists()
    assert (export_dir / "app" / "sub" / "c.sql").is_file()
    assert not (export_dir / "outside").exists()
    assert not (tmp_path / "escape.sql").exists()
    assert not (tmp_path / "escape2.sql").exists()
    assert not (export_dir / "app" / "symlink_abs.sql").exists()
    assert not (export_dir / "app" / "symlink_rel.sql").exists()
    assert not (export_dir / "app" / "fifo.sql").exists()
    assert not (export_dir / "app" / "dev.sql").exists()
    assert not (export_dir / "var" / "lib" / "postgresql").exists()


# ---------------------------------------------------------------------------
# 6. End-to-end OCI inspection compared against fixture runner
# ---------------------------------------------------------------------------


def test_oci_end_to_end_matches_fixture_runner(
    fake_registry: FakeOciRegistry, tmp_path: Path
) -> None:
    sqlite_bytes = _create_sample_sqlite_bytes()
    openapi = _sample_openapi_spec()

    # Layer 1 (gzip): old stale schema + sqlite DB; Layer 2 (plain tar): whiteout stale + openapi.json
    layer1_gz = _make_tar_bytes(
        [
            ("app/stale.sql", "CREATE TABLE stale_only (id INT);", "file"),
            ("app/orders.sqlite", sqlite_bytes, "file"),
        ],
        compress_gzip=True,
    )
    layer2_plain = _make_tar_bytes(
        [
            ("app/.wh.stale.sql", b"", "file"),
            ("app/openapi.json", json.dumps(openapi), "file"),
        ],
        compress_gzip=False,
    )
    manifest_digest, _ = fake_registry.put_image(
        "acme/orders-support",
        "v1",
        layers=[
            (layer1_gz, "application/vnd.oci.image.layer.v1.tar+gzip"),
            (layer2_plain, "application/vnd.oci.image.layer.v1.tar"),
        ],
        working_dir="/app",
        labels={"ai.futureagi.alk.runtime": "sqlite_rest"},
    )

    oci_runner = OciRegistryProbeRunner(
        ssl_context=fake_registry.client_ssl_ctx,
        connector=fake_registry.connector,
        deadline_seconds=30.0,
    )
    oci_inspection = inspect_container_image(
        f"{fake_registry.registry_authority}/acme/orders-support:v1",
        runtime="auto",
        runner=oci_runner,
    )

    # Compare against LocalFixtureProbeRunner on the exact same DB + OpenAPI spec
    fixture_db = tmp_path / "fixture.sqlite"
    fixture_db.write_bytes(sqlite_bytes)
    pinned_ref = (
        f"{fake_registry.registry_authority}/acme/orders-support@{manifest_digest}"
    )
    fixture_inspection = inspect_container_image(
        pinned_ref,
        runtime="auto",
        runner=LocalFixtureProbeRunner(
            sqlite_path=fixture_db,
            openapi_spec=openapi,
            declared_runtime="sqlite_rest",
        ),
    )

    assert oci_inspection.probe_source == "oci_registry"
    assert oci_inspection.is_docker_verified_in_process is True
    assert oci_inspection.image_ref == pinned_ref
    assert oci_inspection.resolved_image_digest == pinned_ref
    assert oci_inspection.runtime == ContainerRuntime.SQLITE_REST
    assert [t.name for t in oci_inspection.source_model.tables] == [
        t.name for t in fixture_inspection.source_model.tables
    ]
    assert oci_inspection.table_row_counts == fixture_inspection.table_row_counts
    assert [t.name for t in oci_inspection.tool_definitions] == [
        t.name for t in fixture_inspection.tool_definitions
    ]
    assert {(p.table, p.column, p.kind) for p in oci_inspection.personal_data} == {
        (p.table, p.column, p.kind) for p in fixture_inspection.personal_data
    }

    # Ensure raw row values NEVER leak into serialized inspection
    dumped = oci_inspection.model_dump_json()
    assert SENTINEL_EMAIL not in dumped
    assert SENTINEL_PHONE not in dumped


def test_inspect_container_image_backend_oci_parameter(
    fake_registry: FakeOciRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    sqlite_bytes = _create_sample_sqlite_bytes()
    openapi = _sample_openapi_spec()
    layer_gz = _make_tar_bytes(
        [
            ("app/orders.sqlite", sqlite_bytes, "file"),
            ("app/openapi.json", json.dumps(openapi), "file"),
        ],
        compress_gzip=True,
    )
    manifest_digest, _ = fake_registry.put_image(
        "acme/orders-backend",
        "v1",
        layers=[(layer_gz, "application/vnd.oci.image.layer.v1.tar+gzip")],
        working_dir="/app",
    )

    monkeypatch.setattr(oci, "_default_validated_connect", fake_registry.connector)
    monkeypatch.setattr(
        ssl, "create_default_context", lambda: fake_registry.client_ssl_ctx
    )

    inspection = inspect_container_image(
        f"{fake_registry.registry_authority}/acme/orders-backend:v1",
        runtime="auto",
        backend="oci",
        deadline_seconds=30.0,
    )
    assert inspection.probe_source == "oci_registry"
    assert inspection.image_ref == (
        f"{fake_registry.registry_authority}/acme/orders-backend@{manifest_digest}"
    )
    assert inspection.is_docker_verified_in_process is True


# ---------------------------------------------------------------------------
# 7. CLI __main__.py tests (inspect, validate_staged, request unlink, redaction)
# ---------------------------------------------------------------------------


def _build_sample_oci_inspection(
    fake_registry: FakeOciRegistry,
) -> ContainerImageInspection:
    sqlite_bytes = _create_sample_sqlite_bytes()
    openapi = _sample_openapi_spec()
    layer_gz = _make_tar_bytes(
        [
            ("app/orders.sqlite", sqlite_bytes, "file"),
            ("app/openapi.json", json.dumps(openapi), "file"),
        ],
        compress_gzip=True,
    )
    fake_registry.put_image(
        "acme/cli-test",
        "v1",
        layers=[(layer_gz, "application/vnd.oci.image.layer.v1.tar+gzip")],
        working_dir="/app",
    )
    return inspect_container_image(
        f"{fake_registry.registry_authority}/acme/cli-test:v1",
        runtime="auto",
        runner=OciRegistryProbeRunner(
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        ),
    )


def test_cli_validate_staged_and_request_deletion(
    fake_registry: FakeOciRegistry, tmp_path: Path
) -> None:
    inspection = _build_sample_oci_inspection(fake_registry)
    expected_fp = str(validate_inspection_schema(inspection)[0].fingerprint)

    req_path = tmp_path / "req.json"
    out_path = tmp_path / "out.json"
    req_path.write_text(
        json.dumps(
            {
                "version": "container-image.request.v1",
                "operation": "validate_staged",
                "staged_inspection": inspection.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fi.alk.harness.container_image",
            "--request",
            str(req_path),
            "--output",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert not req_path.exists()
    assert proc.stdout == ""
    assert proc.stderr == ""

    resp = json.loads(out_path.read_text(encoding="utf-8"))
    assert resp == {
        "version": "container-image.response.v1",
        "operation": "validate_staged",
        "ok": True,
        "result": {"fingerprint": expected_fp},
    }


def test_cli_inspect_success_and_error_redacts_token_and_deletes_request(
    fake_registry: FakeOciRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inspection = _build_sample_oci_inspection(fake_registry)
    secret_token = "ghp_CLI_TOP_SECRET_999999"
    secret_user = "cli-secret-user"

    # 1. Inspect success
    monkeypatch.setattr(
        container_image_cli,
        "inspect_container_image",
        lambda **kwargs: inspection,
    )
    req_ok = tmp_path / "inspect_ok.json"
    out_ok = tmp_path / "inspect_ok_out.json"
    req_ok.write_text(
        json.dumps(
            {
                "version": "container-image.request.v1",
                "operation": "inspect",
                "image_ref": "ghcr.io/acme/cli-test:v1",
                "runtime": "auto",
                "registry_auth": {"username": secret_user, "token": secret_token},
            }
        ),
        encoding="utf-8",
    )
    rc_ok = container_image_cli.main(
        ["--request", str(req_ok), "--output", str(out_ok)]
    )
    captured_ok = capsys.readouterr()
    assert rc_ok == 0
    assert not req_ok.exists()
    assert secret_token not in captured_ok.out
    assert secret_token not in captured_ok.err
    raw_out_ok = out_ok.read_text(encoding="utf-8")
    assert secret_token not in raw_out_ok
    parsed_ok = json.loads(raw_out_ok)
    assert parsed_ok["version"] == "container-image.response.v1"
    assert parsed_ok["operation"] == "inspect"
    assert parsed_ok["ok"] is True
    assert parsed_ok["result"]["probe_source"] == "oci_registry"

    # 2. Inspect error echoing secret -> redacted everywhere, request still deleted
    def _failing_inspect(**kwargs: Any) -> ContainerImageInspection:
        raise ContainerImageError(
            "private_registry_auth_required",
            f"auth failed for {secret_user} with token {secret_token}",
            failed_stage="verify_access",
            retryable=False,
        )

    monkeypatch.setattr(
        container_image_cli, "inspect_container_image", _failing_inspect
    )
    req_err = tmp_path / "inspect_err.json"
    out_err = tmp_path / "inspect_err_out.json"
    req_err.write_text(
        json.dumps(
            {
                "version": "container-image.request.v1",
                "operation": "inspect",
                "image_ref": "ghcr.io/acme/private:v1",
                "registry_auth": {"username": secret_user, "token": secret_token},
            }
        ),
        encoding="utf-8",
    )
    rc_err = container_image_cli.main(
        ["--request", str(req_err), "--output", str(out_err)]
    )
    captured_err = capsys.readouterr()
    assert rc_err == 1
    assert not req_err.exists()
    assert secret_token not in captured_err.out
    assert secret_token not in captured_err.err
    raw_out_err = out_err.read_text(encoding="utf-8")
    assert secret_token not in raw_out_err
    assert secret_user not in raw_out_err
    parsed_err = json.loads(raw_out_err)
    assert parsed_err["version"] == "container-image.response.v1"
    assert parsed_err["operation"] == "inspect"
    assert parsed_err["ok"] is False
    assert parsed_err["error"]["code"] == "private_registry_auth_required"
    assert parsed_err["error"]["stage"] == "verify_access"
    assert parsed_err["error"]["retryable"] is False
    assert "[REDACTED]" in parsed_err["error"]["message"]


def test_cli_invalid_request_returns_structured_error_and_deletes_file(
    tmp_path: Path,
) -> None:
    req_path = tmp_path / "bad.json"
    out_path = tmp_path / "bad_out.json"
    req_path.write_text("{not-valid-json", encoding="utf-8")

    rc = container_image_cli.main(
        ["--request", str(req_path), "--output", str(out_path)]
    )
    assert rc == 1
    assert not req_path.exists()
    parsed = json.loads(out_path.read_text(encoding="utf-8"))
    assert parsed["version"] == "container-image.response.v1"
    assert parsed["ok"] is False
    assert parsed["error"]["code"] == "invalid_request"


# ---------------------------------------------------------------------------
# 8. Trust checks: oci_registry accepted everywhere docker is; fixture refused
# ---------------------------------------------------------------------------


def _build_authored_world_and_suite(
    inspection: ContainerImageInspection, root: Path
) -> tuple[Path, Path]:
    """Create a minimal valid authored world snapshot + suite passing all 4 proof checks."""
    env_dir = root / "env"
    env_dir.mkdir(parents=True, exist_ok=True)
    tool_defs = [
        tool.model_dump(mode="json", exclude_none=True)
        for tool in inspection.tool_definitions
    ]
    (env_dir / TOOLS).write_text(
        json.dumps(tool_defs, indent=2) + "\n", encoding="utf-8"
    )
    (env_dir / POLICY).write_text('{"rules": []}\n', encoding="utf-8")

    _, effective_sql = validate_inspection_schema(inspection)
    world = GeneratedWorld(":memory:", kind="sqlite")
    try:
        world.name = "orders_support"
        world.store.apply(
            effective_sql + f'\nCREATE TABLE IF NOT EXISTS "{POLICY_TABLE}" '
            "(name TEXT PRIMARY KEY, value TEXT NOT NULL);"
        )
        world.store.execute(
            "INSERT INTO customers (id, full_name, email, phone) "
            "VALUES (1, 'Synthetic User', 'synth@example.test', '+1-555-0100')"
        )
        world.store.execute(
            "INSERT INTO orders (id, customer_id, status, total_cents) "
            "VALUES (1, 1, 'open', 4200)"
        )
        world.store.execute(
            "INSERT INTO orders (id, customer_id, status, total_cents) "
            "VALUES (2, 1, 'refunded', 1500)"
        )
        world.tools = world_tool_specs(env_dir)
        world.handlers = {
            "get_orders_order_id": (
                "def handle(args, db):\n"
                "    oid = args.get('order_id')\n"
                "    row = db.one('SELECT * FROM orders WHERE id = ?', (oid,))\n"
                "    if not row:\n"
                "        raise ToolError(f'order {oid!r} not found', category='not_found')\n"
                "    return dict(row)\n"
            ),
            "post_orders_order_id_refund": (
                "def handle(args, db):\n"
                "    oid = args.get('order_id')\n"
                "    row = db.one('SELECT * FROM orders WHERE id = ?', (oid,))\n"
                "    if not row:\n"
                "        raise ToolError(f'order {oid!r} not found', category='not_found')\n"
                "    if row['status'] == 'refunded':\n"
                "        raise ToolError('order already refunded', category='conflict')\n"
                "    db.execute(\"UPDATE orders SET status = 'refunded' WHERE id = ?\", (oid,))\n"
                "    return {'order_id': oid, 'status': 'refunded'}\n"
            ),
        }
        save_world_snapshot(
            world,
            env_dir / "world",
            notes="Authored OCI orders world",
            implementation=WORLD_IMPLEMENTATION,
        )
    finally:
        world.close()

    suite_dir = root / "suite"
    suite_dir.mkdir(parents=True, exist_ok=True)
    catalogue = Catalogue(
        sub_goals=[
            SubGoal(
                name="order_refunded",
                what="Order 1 is updated to status 'refunded' in the orders table.",
                check=(
                    "def check(world, calls, reference=None):\n"
                    "    made = [c for c in calls if c.ok and c.name == 'post_orders_order_id_refund' and c.arguments.get('order_id') == 1]\n"
                    "    if not made:\n"
                    "        return 'not done: refund was not called for order 1'\n"
                    "    rows = [r for r in (world.state().get('orders') or []) if r.get('id') == 1]\n"
                    "    if not rows or rows[0].get('status') != 'refunded':\n"
                    "        return 'done wrong: order 1 status is not refunded'\n"
                    "    return None\n"
                ),
                verifier="code",
            ),
            SubGoal(
                name="refused_double_refund",
                what="Refunding already-refunded order 2 is refused cleanly without mutating state.",
                check=(
                    "def check(world, calls, reference=None):\n"
                    "    if any(c.ok and c.name == 'post_orders_order_id_refund' for c in calls):\n"
                    "        return 'done wrong: mutated state for already refunded order'\n"
                    "    refused = [c for c in calls if c.name == 'post_orders_order_id_refund' and c.arguments.get('order_id') == 2 and not c.ok and c.refused]\n"
                    "    if not refused:\n"
                    "        return 'not done: double refund was not refused'\n"
                    "    return None\n"
                ),
                verifier="code",
            ),
        ]
    )
    (suite_dir / CATALOGUE).write_text(
        json.dumps(catalogue.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    (suite_dir / "simulator_prompt.md").write_text(
        "You are a customer contacting support about an order.\n\n"
        "{{ persona }}\n\n{{ instruction }}\n",
        encoding="utf-8",
    )
    write_folder(
        Scenario(
            name="refund_open_order",
            scenario_key="refund-open-order",
            use_case="Refund an eligible open order",
            branch="Customer asks to refund open order 1",
            tests="updates order 1 status to refunded",
            instruction="Ask the support agent to refund your open order #1.",
            keywords=["order 1", "refund"],
            fixture={"order_id": 1},
            sub_goals=["order_refunded"],
            solution=[
                Step(tool="get_orders_order_id", arguments={"order_id": 1}),
                Step(tool="post_orders_order_id_refund", arguments={"order_id": 1}),
            ],
        ),
        catalogue,
        suite_dir,
    )
    write_folder(
        Scenario(
            name="refuse_already_refunded",
            scenario_key="refuse-already-refunded",
            use_case="Refuse double refund on an already refunded order",
            branch="Customer asks to refund already-refunded order 2",
            tests="refuses double refund without modifying state",
            instruction="Ask the support agent to refund order #2 which was already refunded.",
            keywords=["order 2", "refund"],
            fixture={"order_id": 2},
            sub_goals=["refused_double_refund"],
            solution=[
                Step(tool="post_orders_order_id_refund", arguments={"order_id": 2})
            ],
        ),
        catalogue,
        suite_dir,
    )
    return env_dir, suite_dir


def test_trust_oci_registry_accepted_and_fixture_refused(
    fake_registry: FakeOciRegistry, tmp_path: Path
) -> None:
    assert TRUSTED_PROBE_SOURCES == frozenset({"docker", "oci_registry"})

    oci_inspection = _build_sample_oci_inspection(fake_registry)
    fixture_inspection = oci_inspection.model_copy(
        update={"probe_source": "fixture", "resolved_image_digest": None}
    )

    # 1. load_hosted_container_image accepts oci_registry and refuses fixture
    ws = tmp_path / "job" / "workspace"
    ws.mkdir(parents=True)
    staged_path = container_image_file(ws)

    oci_bytes = oci_inspection.model_dump_json().encode("utf-8")
    staged_path.write_bytes(oci_bytes)
    ref = ContainerImageRef(
        inspection_id="insp-1",
        sha256=hashlib.sha256(oci_bytes).hexdigest(),
        image_ref=oci_inspection.image_ref,
        resolved_image_digest=oci_inspection.resolved_image_digest or "",
    )
    loaded = load_hosted_container_image(ws, ref)
    assert loaded.probe_source == "oci_registry"
    assert loaded.is_docker_verified_in_process is True

    fixture_bytes = fixture_inspection.model_dump_json().encode("utf-8")
    staged_path.write_bytes(fixture_bytes)
    bad_ref = ContainerImageRef(
        inspection_id="insp-2",
        sha256=hashlib.sha256(fixture_bytes).hexdigest(),
        image_ref=fixture_inspection.image_ref,
        resolved_image_digest=oci_inspection.resolved_image_digest or "",
    )
    with pytest.raises(ReleaseError) as exc_hosted:
        load_hosted_container_image(ws, bad_ref)
    assert exc_hosted.value.code == "fixture_seal_refused"

    # 2. prove_container_world + seal_container_world + seal_container_suite
    env_dir, suite_dir = _build_authored_world_and_suite(oci_inspection, tmp_path)

    oci_proof = prove_container_world(oci_inspection, env_dir, suite_dir=suite_dir)
    assert oci_proof.all_passed is True
    assert oci_proof.probe_source == "oci_registry"

    fixture_proof = prove_container_world(
        fixture_inspection, env_dir, suite_dir=suite_dir
    )
    assert fixture_proof.all_passed is False
    by_name = {c.name: c for c in fixture_proof.checks}
    assert by_name["starts_from_pinned_image"].passed is False

    sealed_env = tmp_path / "sealed_env"
    sealed = seal_container_world(
        oci_inspection,
        env_dir,
        sealed_env,
        name="orders_support",
        suite_dir=suite_dir,
    )
    assert sealed["probe_source"] == "oci_registry"

    sealed_suite = tmp_path / "sealed_suite"
    suite_res = seal_container_suite(
        oci_inspection,
        sealed_env,
        suite_dir,
        sealed_suite,
        name="orders_support_suite",
    )
    assert suite_res["scenarios_count"] == 2

    with pytest.raises(ContainerImageError) as exc_seal_world:
        seal_container_world(
            fixture_inspection,
            env_dir,
            tmp_path / "sealed_env_fixture",
            name="orders_support",
            suite_dir=suite_dir,
        )
    assert exc_seal_world.value.code == "fixture_seal_refused"

    with pytest.raises(ContainerImageError) as exc_seal_suite:
        seal_container_suite(
            fixture_inspection,
            sealed_env,
            suite_dir,
            tmp_path / "sealed_suite_fixture",
            name="orders_support_suite",
        )
    assert exc_seal_suite.value.code == "fixture_seal_refused"


def test_oci_scan_caps_exceed_docker_defaults_and_enforce_oci_cap(
    fake_registry: FakeOciRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert probe._MAX_EXPORT_SCANNED_ENTRIES == 50_000
    assert probe._MAX_EXPORT_SCANNED_BYTES == 2 * 1024 * 1024 * 1024
    assert probe._OCI_MAX_SCANNED_ENTRIES == 1_000_000
    assert probe._OCI_MAX_SCANNED_BYTES == 10 * 1024 * 1024 * 1024

    sqlite_bytes = _create_sample_sqlite_bytes()
    openapi = _sample_openapi_spec()
    entries: list[tuple[str, bytes | str | None, str]] = [
        (f"usr/share/doc/file_{i}.txt", b"x" * 64, "file") for i in range(30)
    ]
    entries.extend(
        [
            ("app/orders.sqlite", sqlite_bytes, "file"),
            ("app/openapi.json", json.dumps(openapi), "file"),
        ]
    )
    layer_gz = _make_tar_bytes(entries, compress_gzip=True)
    fake_registry.put_image(
        "acme/big-base",
        "v1",
        layers=[(layer_gz, "application/vnd.oci.image.layer.v1.tar+gzip")],
        working_dir="/app",
    )

    # Even if Docker's default scan caps were lowered below this layer's out-of-scope entries,
    # OciRegistryProbeRunner uses OCI scan caps and succeeds.
    monkeypatch.setattr(probe, "_MAX_EXPORT_SCANNED_ENTRIES", 10)
    monkeypatch.setattr(probe, "_MAX_EXPORT_SCANNED_BYTES", 512)
    inspection = inspect_container_image(
        f"{fake_registry.registry_authority}/acme/big-base:v1",
        runtime="auto",
        runner=OciRegistryProbeRunner(
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        ),
    )
    assert inspection.probe_source == "oci_registry"
    assert len(inspection.source_model.tables) == 2

    # Exceeding OCI's own entry cap still fails with image_export_too_large.
    with pytest.raises(ContainerImageError) as exc_entries:
        inspect_container_image(
            f"{fake_registry.registry_authority}/acme/big-base:v1",
            runtime="auto",
            runner=OciRegistryProbeRunner(
                max_scanned_entries=10,
                ssl_context=fake_registry.client_ssl_ctx,
                connector=fake_registry.connector,
            ),
        )
    assert exc_entries.value.code == "image_export_too_large"

    # Exceeding OCI's own scanned byte cap still fails with image_export_too_large.
    with pytest.raises(ContainerImageError) as exc_bytes:
        inspect_container_image(
            f"{fake_registry.registry_authority}/acme/big-base:v1",
            runtime="auto",
            runner=OciRegistryProbeRunner(
                max_scanned_bytes=512,
                ssl_context=fake_registry.client_ssl_ctx,
                connector=fake_registry.connector,
            ),
        )
    assert exc_bytes.value.code == "image_export_too_large"


def test_opaque_whiteout_preserves_same_layer_files(tmp_path: Path) -> None:
    export_dir = tmp_path / "export"
    export_dir.mkdir()

    layer1 = _make_tar_bytes(
        [
            ("app/dir/lower.sql", "CREATE TABLE lower_t (id INT);", "file"),
            ("app/dir/sub/lower_sub.sql", "CREATE TABLE lower_sub (id INT);", "file"),
        ],
        compress_gzip=False,
    )
    # Per OCI spec, .wh..wh..opq hides lower layers only — files written earlier in
    # the SAME layer (both direct children and nested subdir children) must survive.
    layer2 = _make_tar_bytes(
        [
            ("app/dir/before_opq.sql", "CREATE TABLE before_t (id INT);", "file"),
            ("app/dir/sub/same_sub.sql", "CREATE TABLE same_sub (id INT);", "file"),
            ("app/dir/.wh..wh..opq", b"", "file"),
            ("app/dir/after_opq.sql", "CREATE TABLE after_t (id INT);", "file"),
        ],
        compress_gzip=False,
    )

    for layer_bytes in (layer1, layer2):
        _extract_allowlisted(
            io.BytesIO(layer_bytes),
            export_dir,
            image_root="/",
            allowed_dir_prefixes=("/app",),
            apply_whiteouts=True,
        )

    assert not (export_dir / "app" / "dir" / "lower.sql").exists()
    assert not (export_dir / "app" / "dir" / "sub" / "lower_sub.sql").exists()
    assert (export_dir / "app" / "dir" / "before_opq.sql").is_file()
    assert (export_dir / "app" / "dir" / "sub" / "same_sub.sql").is_file()
    assert (export_dir / "app" / "dir" / "after_opq.sql").is_file()


def test_proof_deserialized_oci_routes_to_verify_oci_image_digest(
    fake_registry: FakeOciRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    oci_inspection = _build_sample_oci_inspection(fake_registry)
    env_dir, suite_dir = _build_authored_world_and_suite(oci_inspection, tmp_path)

    # Deserializing strips in-process attestation so prove_container_world must live-verify.
    deserialized = ContainerImageInspection.model_validate_json(
        oci_inspection.model_dump_json()
    )
    assert deserialized.probe_source == "oci_registry"
    assert deserialized.is_docker_verified_in_process is False

    fake_registry.requests.clear()
    called_oci: list[str] = []

    def _fail_docker(_ref: str) -> str:
        raise AssertionError("Docker verifier must not be called for oci_registry")

    def _live_oci_verify(ref: str) -> str:
        called_oci.append(ref)
        return verify_oci_image_digest(
            ref,
            ssl_context=fake_registry.client_ssl_ctx,
            connector=fake_registry.connector,
        )

    monkeypatch.setattr(proof, "verify_docker_image_digest", _fail_docker)
    monkeypatch.setattr(proof, "verify_oci_image_digest", _live_oci_verify)

    report = prove_container_world(deserialized, env_dir, suite_dir=suite_dir)
    assert report.all_passed is True
    assert called_oci == [deserialized.image_ref]
    # Live OCI digest verification fetches ONLY the manifest (no blob downloads).
    assert any("/manifests/" in r["path"] for r in fake_registry.requests)
    assert not any("/blobs/" in r["path"] for r in fake_registry.requests)


def test_cli_invalid_registry_auth_control_char_does_not_leak_partial_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_token = "ghp_" + ("A" * 50) + "\x01"
    req_path = tmp_path / "bad_auth.json"
    out_path = tmp_path / "bad_auth_out.json"
    req_path.write_text(
        json.dumps(
            {
                "version": "container-image.request.v1",
                "operation": "inspect",
                "image_ref": "ghcr.io/acme/private:v1",
                "registry_auth": {"username": "ci-user", "token": bad_token},
            }
        ),
        encoding="utf-8",
    )

    rc = container_image_cli.main(
        ["--request", str(req_path), "--output", str(out_path)]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert not req_path.exists()
    raw_out = out_path.read_text(encoding="utf-8")
    for text in (captured.out, captured.err, raw_out):
        assert bad_token not in text
        assert "ghp_AAAA" not in text
    parsed = json.loads(raw_out)
    assert parsed["ok"] is False
    assert parsed["error"]["code"] == "invalid_request"
    assert (
        parsed["error"]["message"]
        == "registry credentials contain invalid or disallowed characters"
    )
