"""Per-world ephemeral TLS termination for simulated and aliased browser/egress hosts.

A simulated site runs over plain HTTP on loopback behind a per-lease ``SITE_KEY``. When an agent
or page navigates to an ``https://`` URL for a simulated or aliased host (e.g. a hardcoded
external LMS URL aliased to a simulated host), the proxy terminates TLS on port 443 using a
per-world ephemeral ECDSA CA generated solely in proxy memory and forwards the inner HTTP request
through the existing plain-HTTP route path (preserving ``X-ALK-Site-Key`` injection and ``Host``
rewriting).

Security invariants:
- The CA private key lives exclusively in proxy memory: never written to disk, never exported in
  environment variables, and never included in ``environment()``.
- Chromium bypasses certificate errors for chains presenting this per-world CA SPKI via
  ``--ignore-certificate-errors-spki-list=<spki_pin>`` (never blanket
  ``--ignore-certificate-errors``).
- TLS termination applies ONLY to hosts resolving to a simulated route on port 443; all live
  external hosts (including aliases pointing to live hosts) retain end-to-end TLS.

# shortcut: non-browser HTTPS clients in the agent (e.g. curl, requests, node fetch) do not
# receive this ephemeral CA trust root and still fail TLS verification against simulated hosts.
# shortcut: CPython's ssl.SSLContext.load_cert_chain requires filesystem paths, so the ephemeral
# leaf cert/key (never the CA private key) are briefly written to 0600 temp files and unlinked
# immediately in a finally block.
# shortcut: each terminated CONNECT tunnel serves one HTTP/1.1 request and closes cleanly.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import ipaddress
import ssl
import tempfile
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

SITE_TLS_SPKI_PIN_ENV = "ALK_SITE_TLS_SPKI_PIN"

_CERT_BACKDATE = datetime.timedelta(minutes=5)
_CERT_LIFETIME = datetime.timedelta(days=1)


def _normalize_tls_host(host: str) -> str:
    return host.strip().strip("[]").lower().rstrip(".")


def _build_san(host: str) -> x509.SubjectAlternativeName:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return x509.SubjectAlternativeName([x509.DNSName(host)])
    return x509.SubjectAlternativeName([x509.IPAddress(ip)])


class SiteTls:
    """In-memory per-world ephemeral ECDSA CA that mints leaf ``ssl.SSLContext`` objects on demand."""

    def __init__(
        self,
        *,
        ca_key: ec.EllipticCurvePrivateKey,
        ca_cert: x509.Certificate,
        ca_cert_pem: bytes,
        spki_pin: str,
    ) -> None:
        self._ca_key = ca_key
        self._ca_cert = ca_cert
        self._ca_cert_pem = ca_cert_pem
        self._spki_pin = spki_pin
        self._lock = threading.Lock()
        self._contexts: dict[str, ssl.SSLContext] = {}

    def __repr__(self) -> str:
        return f"SiteTls(spki_pin={self._spki_pin!r})"

    @classmethod
    def create(cls) -> SiteTls:
        """Generate a fresh ephemeral ECDSA P-256 CA kept strictly in memory."""
        ca_key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        subject = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ALK Ephemeral Test World"),
                x509.NameAttribute(NameOID.COMMON_NAME, "ALK Ephemeral Site CA"),
            ]
        )
        ca_cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - _CERT_BACKDATE)
            .not_valid_after(now + _CERT_LIFETIME)
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=0),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
                critical=False,
            )
            .sign(private_key=ca_key, algorithm=hashes.SHA256())
        )
        spki_der = ca_key.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        spki_pin = base64.b64encode(hashlib.sha256(spki_der).digest()).decode("ascii")
        ca_cert_pem = ca_cert.public_bytes(serialization.Encoding.PEM)
        return cls(
            ca_key=ca_key,
            ca_cert=ca_cert,
            ca_cert_pem=ca_cert_pem,
            spki_pin=spki_pin,
        )

    @property
    def spki_pin(self) -> str:
        """Base64-encoded SHA-256 of the CA SubjectPublicKeyInfo (for Chromium SPKI pinning)."""
        return self._spki_pin

    @property
    def ca_cert_pem(self) -> bytes:
        """Public PEM certificate of this ephemeral CA (never includes any private key)."""
        return self._ca_cert_pem

    def context_for(self, host: str) -> ssl.SSLContext:
        """Return a cached server-side ``ssl.SSLContext`` presenting a leaf cert for ``host``."""
        norm = _normalize_tls_host(host)
        if not norm:
            raise ValueError(f"invalid TLS host: {host!r}")
        with self._lock:
            cached = self._contexts.get(norm)
            if cached is not None:
                return cached
            ctx = self._mint_context(norm)
            self._contexts[norm] = ctx
            return ctx

    def _mint_context(self, host: str) -> ssl.SSLContext:
        leaf_key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.timezone.utc)
        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(self._ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - _CERT_BACKDATE)
            .not_valid_after(now + _CERT_LIFETIME)
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .add_extension(_build_san(host), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._ca_key.public_key()
                ),
                critical=False,
            )
            .sign(private_key=self._ca_key, algorithm=hashes.SHA256())
        )
        chain_pem = (
            leaf_cert.public_bytes(serialization.Encoding.PEM) + self._ca_cert_pem
        )
        leaf_key_pem = leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            ctx.set_alpn_protocols(["http/1.1"])
        except NotImplementedError:
            pass

        # CPython's ssl.SSLContext.load_cert_chain requires filesystem paths; we load ONLY the
        # ephemeral leaf cert/key + public CA cert through an immediately unlinked 0600 temp file.
        # The CA private key is NEVER written to disk.
        cert_path: Path | None = None
        key_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix="alk-leaf-cert-", suffix=".pem", delete=False
            ) as cf:
                cf.write(chain_pem)
                cert_path = Path(cf.name)
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix="alk-leaf-key-", suffix=".pem", delete=False
            ) as kf:
                kf.write(leaf_key_pem)
                key_path = Path(kf.name)
            ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        finally:
            for path in (cert_path, key_path):
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
        return ctx
