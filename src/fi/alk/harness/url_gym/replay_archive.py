"""Immutable offline replay archive writer and read-only reader.

Packages captured HTTP exchanges into deterministic ``replay/`` artifacts:
- ``manifest.json`` (``alk.replay-archive.v1``)
- ``index.sqlite`` (sorted, vacuumed read-only SQLite lookup index)
- ``blobs.pack`` (SHA-256 deduplicated decoded response bodies)

At runtime, ``ReplayArchive`` implements ``ReplayStore`` over an immutable
SQLite connection and read-only ``mmap`` of ``blobs.pack`` with bounded LRU
per-blob SHA-256 verification.
"""

from __future__ import annotations

import base64
import codecs
import hashlib
import ipaddress
import json
import mmap
import os
import re
import sqlite3
import stat
import threading
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlencode, urlsplit

from fi.alk.harness.url_gym.replay_matcher import (
    CanonicalKey,
    EmptyResultStub,
    ReplayEntry,
    ReplayRequest,
    ReplayRules,
    canonical_key_for_request,
    normalize_origin,
    normalize_path,
    rule_key_for_request,
)

REPLAY_ARCHIVE_SCHEMA = "alk.replay-archive.v1"
REPLAY_MAX_BYTES = 768 * 1024 * 1024
MAX_REPLAY_ALIASES = 64

_HASH_CHUNK_BYTES = 1024 * 1024
_DEFAULT_VERIFIED_CACHE_SIZE = 4096
_RESERVED_ALIAS_TLDS = frozenset({"test", "local", "invalid", "internal", "example"})
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
_EXECUTABLE_SCRIPT_TYPES = frozenset(
    {
        "",
        "text/javascript",
        "application/javascript",
        "module",
        "text/ecmascript",
        "application/ecmascript",
    }
)
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_HEADER_CHARSET_RE = re.compile(
    r"""charset\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s;,]+))""",
    re.IGNORECASE,
)
_META_CHARSET_RE = re.compile(
    r"""<meta\b[^>]*?\bcharset\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"';/>]+))""",
    re.IGNORECASE,
)


class ReplayIntegrityError(ValueError):
    """Raised when a replay archive fails read-time integrity verification."""


def _raise_alias_error(detail: str) -> None:
    from fi.alk.harness.releases import ReleaseError

    raise ReleaseError("replay_aliases_invalid", detail)


def _extract_origin_host(raw_origin: Any) -> str:
    if isinstance(raw_origin, Mapping):
        raw = str(raw_origin.get("host") or "")
    else:
        raw = str(raw_origin or "")
    text = raw.strip().lower().rstrip(".")
    if "://" in text:
        parsed = urlsplit(text)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        return host
    if ":" in text and not text.endswith("]"):
        host, _port = text.rsplit(":", 1)
        return host.strip().lower().rstrip(".")
    return text.strip("[]")


def _normalize_single_hostname(raw: Any, *, label: str) -> str:
    if not isinstance(raw, str):
        _raise_alias_error(f"{label} must be a string, got {type(raw).__name__}")
    host = raw.strip().lower().rstrip(".")
    if (
        not host
        or len(host) > 253
        or host.startswith("*.")
        or "://" in host
        or "/" in host
        or ":" in host
        or any(ch.isspace() or ord(ch) < 32 for ch in host)
    ):
        _raise_alias_error(f"invalid {label} hostname: {raw!r}")
    return host


def validate_replay_aliases(
    aliases: Mapping[str, str],
    canonical_host: str,
    *,
    manifest_origins: set[str] | frozenset[str] | Iterable[Any] | None = None,
) -> dict[str, str]:
    """Validate ``site_host_aliases`` for a replay archive.

    Enforces:
    - at most 64 keys
    - normalized hostname keys with >= 2 valid DNS labels
    - no IP literals (checked via ``ipaddress`` and numeric TLD rejection)
    - not ``localhost``, ``*.localhost``, ``metadata``, or ``metadata.*``
    - no reserved TLD (``.test``, ``.local``, ``.invalid``, ``.internal``, ``.example``)
    - every target equals ``canonical_host``
    - when ``manifest_origins`` is supplied, every key must appear in ``manifest_origins``

    Raises ``ReleaseError("replay_aliases_invalid", ...)`` on any violation.
    """
    if not isinstance(aliases, Mapping):
        _raise_alias_error(
            f"site_host_aliases must be a mapping, got {type(aliases).__name__}"
        )
    if len(aliases) > MAX_REPLAY_ALIASES:
        _raise_alias_error(
            f"site_host_aliases exceeds maximum of {MAX_REPLAY_ALIASES} entries "
            f"(got {len(aliases)})"
        )

    norm_canonical = _normalize_single_hostname(canonical_host, label="canonical_host")

    allowed_origin_hosts: set[str] | None = None
    if manifest_origins is not None:
        allowed_origin_hosts = {
            host for item in manifest_origins if (host := _extract_origin_host(item))
        }

    validated: dict[str, str] = {}
    for raw_key, raw_target in aliases.items():
        if not isinstance(raw_key, str):
            _raise_alias_error(
                f"alias key must be a string, got {type(raw_key).__name__}"
            )
        # Check IP literals (including IPv6 bracketed/unbracketed) before host char checks.
        stripped_key = raw_key.strip().lower().rstrip(".")
        try:
            ipaddress.ip_address(stripped_key.strip("[]"))
        except ValueError:
            pass
        else:
            _raise_alias_error(f"alias key must not be an IP literal: {raw_key!r}")

        host = _normalize_single_hostname(raw_key, label="alias key")
        target = _normalize_single_hostname(raw_target, label="alias target")

        if host == "localhost" or host.endswith(".localhost"):
            _raise_alias_error(f"alias key must not target localhost: {raw_key!r}")
        if host == "metadata" or host.startswith("metadata."):
            _raise_alias_error(f"alias key must not target metadata host: {raw_key!r}")

        labels = host.split(".")
        if len(labels) < 2:
            _raise_alias_error(
                f"alias key must be a multi-label public hostname: {raw_key!r}"
            )
        if any(_HOSTNAME_LABEL_RE.fullmatch(lbl) is None for lbl in labels):
            _raise_alias_error(f"alias key has invalid DNS label: {raw_key!r}")

        tld = labels[-1]
        if tld.isdigit():
            _raise_alias_error(
                f"alias key must not have a numeric last label / IP literal: {raw_key!r}"
            )
        if tld in _RESERVED_ALIAS_TLDS:
            _raise_alias_error(f"alias key uses reserved TLD '.{tld}': {raw_key!r}")

        if target != norm_canonical:
            _raise_alias_error(
                f"alias target for {host!r} must be {norm_canonical!r}, got {target!r}"
            )
        if allowed_origin_hosts is not None and host not in allowed_origin_hosts:
            _raise_alias_error(
                f"alias key {host!r} is not listed in replay manifest origins"
            )
        if host in validated:
            _raise_alias_error(f"duplicate alias key after normalization: {host!r}")
        validated[host] = target

    return validated


class _InlineCspHashExtractor(HTMLParser):
    """Extract SHA-256 CSP hashes of inline ``<script>`` and ``<style>`` blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._active_tag: str | None = None
        self._buffer: list[str] = []
        self.script_hashes: set[str] = set()
        self.style_hashes: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        if lower_tag == "script":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            if "src" in attr_map:
                return
            script_type = attr_map.get("type", "").split(";", 1)[0].strip().lower()
            if script_type in _EXECUTABLE_SCRIPT_TYPES:
                self._active_tag = "script"
                self._buffer = []
        elif lower_tag == "style":
            self._active_tag = "style"
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._active_tag is not None:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        lower_tag = tag.lower()
        if self._active_tag is not None and lower_tag == self._active_tag:
            content = "".join(self._buffer).replace("\r\n", "\n").replace("\r", "\n")
            if content:
                digest = hashlib.sha256(content.encode("utf-8")).digest()
                token = f"'sha256-{base64.b64encode(digest).decode('ascii')}'"
                if self._active_tag == "script":
                    self.script_hashes.add(token)
                else:
                    self.style_hashes.add(token)
            self._active_tag = None
            self._buffer = []


_WHATWG_WINDOWS_1252 = "whatwg-windows-1252"
_WHATWG_WINDOWS_1252_UNDEFINED = frozenset({0x81, 0x8D, 0x8F, 0x90, 0x9D})
_WHATWG_WINDOWS_1252_TABLE: tuple[str, ...] = tuple(
    chr(b) if b in _WHATWG_WINDOWS_1252_UNDEFINED else bytes([b]).decode("cp1252")
    for b in range(256)
)
_WHATWG_WINDOWS_1252_TRANS = str.maketrans(
    {chr(b): _WHATWG_WINDOWS_1252_TABLE[b] for b in range(256)}
)
_WHATWG_WINDOWS_1252_LABELS = frozenset(
    {
        "ansi_x3.4-1968",
        "ascii",
        "cp1252",
        "cp819",
        "csisolatin1",
        "ibm819",
        "iso-8859-1",
        "iso-ir-100",
        "iso8859-1",
        "iso88591",
        "iso_8859-1",
        "iso_8859-1:1987",
        "l1",
        "latin-1",
        "latin1",
        "us-ascii",
        "windows-1252",
        "x-cp1252",
    }
)
_WHATWG_UTF8_LABELS = frozenset(
    {
        "unicode-1-1-utf-8",
        "unicode11utf8",
        "unicode20utf8",
        "utf-8",
        "utf8",
        "x-unicode20utf8",
    }
)
_WHATWG_UTF16LE_LABELS = frozenset(
    {
        "csunicode",
        "iso-10646-ucs-2",
        "ucs-2",
        "unicode",
        "unicodefeff",
        "utf-16",
        "utf-16le",
        "utf-16-le",
        "utf16",
        "utf16le",
    }
)
_WHATWG_UTF16BE_LABELS = frozenset(
    {"unicodefffe", "utf-16be", "utf-16-be", "utf16be"}
)


def _decode_whatwg_windows_1252(raw: bytes) -> str:
    """Decode bytes per WHATWG Encoding Standard windows-1252 (all 256 byte values defined)."""
    return raw.decode("latin-1").translate(_WHATWG_WINDOWS_1252_TRANS)


def _normalize_whatwg_charset(
    raw: str | None, *, from_meta: bool = False
) -> str | None:
    if not raw:
        return None
    candidate = raw.strip().strip("\"'").strip().lower()
    if not candidate:
        return None
    if candidate in _WHATWG_WINDOWS_1252_LABELS:
        return _WHATWG_WINDOWS_1252
    if candidate in _WHATWG_UTF8_LABELS:
        return "utf-8"
    if candidate in _WHATWG_UTF16LE_LABELS:
        return "utf-8" if from_meta else "utf-16-le"
    if candidate in _WHATWG_UTF16BE_LABELS:
        return "utf-8" if from_meta else "utf-16-be"
    try:
        info = codecs.lookup(candidate)
    except LookupError:
        return None
    norm_name = info.name.lower()
    if norm_name in ("utf-16", "utf-16-le", "utf-16-be"):
        if from_meta:
            return "utf-8"
        return "utf-16-le" if norm_name == "utf-16" else norm_name
    if norm_name in ("utf-8", "utf-8-sig"):
        return "utf-8"
    if norm_name in ("iso8859-1", "ascii", "cp1252"):
        return _WHATWG_WINDOWS_1252
    return norm_name


def _extract_header_charset(content_type: str | None) -> str | None:
    if not content_type:
        return None
    match = _HEADER_CHARSET_RE.search(content_type)
    if match is None:
        return None
    raw = match.group(1) or match.group(2) or match.group(3)
    return _normalize_whatwg_charset(raw, from_meta=False)


def _extract_meta_charset(html_body: bytes) -> str | None:
    head_sample = html_body[:4096].decode("latin-1")
    match = _META_CHARSET_RE.search(head_sample)
    if match is None:
        return None
    raw = match.group(1) or match.group(2) or match.group(3)
    return _normalize_whatwg_charset(raw, from_meta=True)


def _detect_html_charset(
    html_body: bytes,
    content_type: str | None = None,
) -> str:
    # Per WHATWG Encoding/HTML standards: BOM sniffing ALWAYS takes precedence
    # over HTTP Content-Type charset and <meta charset>.
    if html_body.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if html_body.startswith(b"\xff\xfe"):
        return "utf-16-le"
    if html_body.startswith(b"\xfe\xff"):
        return "utf-16-be"
    header_cs = _extract_header_charset(content_type)
    if header_cs:
        return header_cs
    meta_cs = _extract_meta_charset(html_body)
    if meta_cs:
        return meta_cs
    return "utf-8"


def _decode_html_for_csp(
    html_body: bytes,
    content_type: str | None = None,
) -> str:
    """Decode HTML bytes per WHATWG Encoding/HTML standards before CSP3 UTF-8 hashing."""
    # 1. BOM sniffing FIRST (overrides HTTP Content-Type and <meta charset>).
    if html_body.startswith(b"\xef\xbb\xbf"):
        return html_body[3:].decode("utf-8", errors="replace")
    if html_body.startswith(b"\xff\xfe"):
        return html_body[2:].decode("utf-16-le", errors="replace")
    if html_body.startswith(b"\xfe\xff"):
        return html_body[2:].decode("utf-16-be", errors="replace")

    # 2. HTTP Content-Type charset, else <meta> charset prescan, else default UTF-8.
    charset = _extract_header_charset(content_type)
    if not charset:
        charset = _extract_meta_charset(html_body)
    if not charset:
        charset = "utf-8"

    if charset == _WHATWG_WINDOWS_1252:
        return _decode_whatwg_windows_1252(html_body)
    if charset == "utf-8":
        return html_body.decode("utf-8", errors="replace")
    try:
        return html_body.decode(charset, errors="replace")
    except LookupError:
        return html_body.decode("utf-8", errors="replace")


def extract_inline_csp_hashes(
    html_body: bytes,
    *,
    content_type: str | None = None,
) -> tuple[list[str], list[str]]:
    """Return sorted ``(script_hashes, style_hashes)`` for inline blocks in HTML."""
    if not html_body:
        return [], []
    text = _decode_html_for_csp(html_body, content_type=content_type)
    parser = _InlineCspHashExtractor()
    parser.feed(text)
    parser.close()
    return sorted(parser.script_hashes), sorted(parser.style_hashes)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _parse_origin_parts(
    origin: str,
    *,
    scheme: str | None = None,
    port: int | None = None,
) -> tuple[str, str, int]:
    text = origin.strip().lower()
    parsed_scheme = (scheme or "").strip().lower()
    parsed_port = port

    if "://" in text:
        parts = urlsplit(text)
        parsed_scheme = parsed_scheme or parts.scheme.lower()
        host = (parts.hostname or "").strip().lower().rstrip(".")
        if parsed_port is None and parts.port is not None:
            parsed_port = parts.port
    else:
        host_port = text
        if ":" in host_port and not host_port.endswith("]"):
            host_part, port_str = host_port.rsplit(":", 1)
            host = host_part.strip().lower().rstrip(".")
            if parsed_port is None and port_str.isdigit():
                parsed_port = int(port_str)
        else:
            host = host_port.strip().strip("[]").lower().rstrip(".")

    if not parsed_scheme:
        parsed_scheme = "http" if parsed_port == 80 else "https"
    if parsed_port is None:
        parsed_port = 443 if parsed_scheme == "https" else 80
    return host, parsed_scheme, parsed_port


def _format_csp_origin(host: str, scheme: str, port: int) -> str:
    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _normalize_headers_dict(
    headers: Mapping[str, str] | Sequence[tuple[str, str]] | None,
) -> dict[str, str]:
    if not headers:
        return {}
    if isinstance(headers, Mapping):
        return {str(k): str(v) for k, v in headers.items()}
    result: dict[str, str] = {}
    for k, v in headers:
        key = str(k)
        val = str(v)
        if key.lower() == "set-cookie" and key in result:
            result[key] = result[key] + "\n" + val
        else:
            result[key] = val
    return result


def _serialize_rules(rules: ReplayRules) -> dict[str, Any]:
    stubs: list[dict[str, Any]] = []
    for stub in rules.empty_result_stubs:
        entry: dict[str, Any] = {
            "path_glob": stub.path_glob,
            "origin": stub.origin,
            "method": stub.method,
            "status": stub.status,
            "content_type": stub.content_type,
        }
        try:
            entry["body"] = stub.body.decode("utf-8")
        except UnicodeDecodeError:
            entry["body_b64"] = base64.b64encode(stub.body).decode("ascii")
        stubs.append(entry)
    return {
        "volatile_params": sorted(rules.volatile_params),
        "volatile_json_paths": list(rules.volatile_json_paths),
        "wildcard_volatile_json_paths": list(rules.wildcard_volatile_json_paths),
        "token_sort_params": sorted(rules.token_sort_params),
        "fold_trailing_slash": bool(rules.fold_trailing_slash),
        "nn_endpoints": list(rules.nn_endpoints),
        "enable_nn": bool(rules.enable_nn),
        "nn_threshold": float(rules.nn_threshold),
        "empty_result_stubs": stubs,
        "vary_headers": list(rules.vary_headers),
        "telemetry_hosts": list(rules.telemetry_hosts),
        "telemetry_paths": list(rules.telemetry_paths),
    }


def _deserialize_rules(raw: Mapping[str, Any] | None) -> ReplayRules:
    if not raw or not isinstance(raw, Mapping):
        return ReplayRules()
    stubs: list[EmptyResultStub] = []
    for item in raw.get("empty_result_stubs") or ():
        if not isinstance(item, Mapping):
            continue
        if "body_b64" in item and isinstance(item["body_b64"], str):
            body_bytes = base64.b64decode(item["body_b64"])
        else:
            raw_body = item.get("body", "")
            body_bytes = (
                raw_body.encode("utf-8")
                if isinstance(raw_body, str)
                else bytes(raw_body)
            )
        stubs.append(
            EmptyResultStub(
                path_glob=str(item["path_glob"]),
                body=body_bytes,
                origin=str(item["origin"]) if item.get("origin") is not None else None,
                method=str(item["method"]) if item.get("method") is not None else None,
                status=int(item.get("status", 200)),
                content_type=str(item.get("content_type", "application/json")),
            )
        )
    return ReplayRules(
        volatile_params=frozenset(str(x) for x in (raw.get("volatile_params") or ())),
        volatile_json_paths=tuple(
            str(x) for x in (raw.get("volatile_json_paths") or ())
        ),
        wildcard_volatile_json_paths=tuple(
            str(x) for x in (raw.get("wildcard_volatile_json_paths") or ())
        ),
        token_sort_params=frozenset(
            str(x) for x in (raw.get("token_sort_params") or ())
        ),
        fold_trailing_slash=bool(raw.get("fold_trailing_slash", False)),
        nn_endpoints=tuple(str(x) for x in (raw.get("nn_endpoints") or ())),
        enable_nn=bool(raw.get("enable_nn", False)),
        nn_threshold=float(raw.get("nn_threshold", 0.8)),
        empty_result_stubs=tuple(stubs),
        vary_headers=tuple(str(x) for x in (raw.get("vary_headers") or ())),
        telemetry_hosts=tuple(str(x) for x in (raw.get("telemetry_hosts") or ())),
        telemetry_paths=tuple(str(x) for x in (raw.get("telemetry_paths") or ())),
    )


@dataclass
class _PendingExchange:
    token: int
    method: str
    origin: str
    path: str
    query_canon: str
    body_sig: str
    rule_key: str
    seq: int
    status: int
    headers_json: str
    req_headers_json: str
    blob_sha256: str
    blob_len: int
    mime: str
    raw_query: str


@dataclass(frozen=True)
class _PendingStub:
    origin: str
    path_glob: str
    kind: str
    status: int
    body: bytes


_SCHEMA_SQL = """
CREATE TABLE exchanges (
    id INTEGER PRIMARY KEY,
    method TEXT NOT NULL,
    origin TEXT NOT NULL,
    path TEXT NOT NULL,
    query_canon TEXT NOT NULL,
    body_sig TEXT NOT NULL,
    rule_key TEXT NOT NULL,
    seq INTEGER NOT NULL,
    status INTEGER NOT NULL,
    headers_json TEXT NOT NULL,
    req_headers_json TEXT NOT NULL,
    blob_off INTEGER NOT NULL,
    blob_len INTEGER NOT NULL,
    blob_sha256 TEXT NOT NULL,
    mime TEXT NOT NULL,
    raw_query TEXT NOT NULL
);
CREATE INDEX idx_exchanges_exact
    ON exchanges(method, origin, path, query_canon, body_sig, seq);
CREATE INDEX idx_exchanges_rule
    ON exchanges(method, origin, path, rule_key);
CREATE INDEX idx_exchanges_endpoint
    ON exchanges(method, origin, path, body_sig);

CREATE TABLE spa_shells (
    origin TEXT NOT NULL,
    prefix TEXT NOT NULL,
    exchange_id INTEGER NOT NULL,
    PRIMARY KEY (origin, prefix)
);

CREATE TABLE stubs (
    id INTEGER PRIMARY KEY,
    origin TEXT NOT NULL,
    path_glob TEXT NOT NULL,
    kind TEXT NOT NULL,
    status INTEGER NOT NULL,
    body BLOB NOT NULL
);
CREATE INDEX idx_stubs_origin_kind ON stubs(origin, kind);
"""


class ArchiveWriter:
    """Deterministic builder for ``replay/{manifest.json,index.sqlite,blobs.pack}``."""

    def __init__(
        self,
        root: Path,
        *,
        rules: ReplayRules | None = None,
        max_bytes: int = REPLAY_MAX_BYTES,
    ) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._rules = rules or ReplayRules()
        self._max_bytes = max_bytes

        self._staging_path = self._root / ".blobs.pack.staging"
        self._staging_file = self._staging_path.open("w+b")
        self._staging_pos = 0
        # sha256 -> (staging_offset, blob_len)
        self._staged_blobs: dict[str, tuple[int, int]] = {}

        self._exchanges: list[_PendingExchange] = []
        self._seq_counters: dict[tuple[str, str, str, str, str], int] = {}
        self._spa_shells: dict[tuple[str, str], int] = {}
        self._stubs: list[_PendingStub] = []
        # (host, scheme, port)
        self._origins: set[tuple[str, str, int]] = set()
        self._script_hashes: set[str] = set()
        self._style_hashes: set[str] = set()
        self._cookies_seed: list[dict[str, Any]] = []
        self._local_storage_seed: dict[str, Any] = {}
        self._write_overlay: list[dict[str, Any]] = []
        self._finalized = False

    def close(self) -> None:
        """Close and remove the temporary staging file if still open."""
        if not self._staging_file.closed:
            self._staging_file.close()
        self._staging_path.unlink(missing_ok=True)

    def __enter__(self) -> ArchiveWriter:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def add_origin(
        self, host: str, *, scheme: str = "https", port: int | None = None
    ) -> None:
        """Register an origin served by this archive."""
        norm_host, norm_scheme, norm_port = _parse_origin_parts(
            host, scheme=scheme, port=port
        )
        self._origins.add((norm_host, norm_scheme, norm_port))

    def add_script_hash(self, csp_hash: str) -> None:
        self._script_hashes.add(csp_hash)

    def add_style_hash(self, csp_hash: str) -> None:
        self._style_hashes.add(csp_hash)

    def set_cookies_seed(self, cookies: Sequence[Mapping[str, Any]]) -> None:
        self._cookies_seed = [dict(c) for c in cookies]

    def set_local_storage_seed(self, storage: Mapping[str, Any]) -> None:
        self._local_storage_seed = dict(storage)

    def set_write_overlay(self, overlay: Sequence[Mapping[str, Any]]) -> None:
        self._write_overlay = [dict(item) for item in overlay]

    def set_rules(self, rules: ReplayRules) -> None:
        self._rules = rules

    def add_exchange(
        self,
        *,
        method: str,
        origin: str,
        path: str,
        query: str | Sequence[tuple[str, str]] | Mapping[str, str | Sequence[str]] = "",
        req_body: bytes = b"",
        req_headers: Mapping[str, str] | None = None,
        status: int = 200,
        resp_headers: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
        resp_body: bytes = b"",
        mime: str = "",
        seq: int | None = None,
        scheme: str | None = None,
        port: int | None = None,
    ) -> int:
        """Record one HTTP exchange, deduplicating ``resp_body`` by SHA-256.

        Returns a local exchange token that can be passed to ``add_spa_shell``.
        """
        if self._finalized:
            raise RuntimeError("ArchiveWriter has already been finalized")

        host, parsed_scheme, parsed_port = _parse_origin_parts(
            origin, scheme=scheme, port=port
        )
        self._origins.add((host, parsed_scheme, parsed_port))

        norm_req_headers = {
            str(k).strip().lower(): str(v).strip()
            for k, v in (req_headers or {}).items()
        }
        norm_resp_headers = _normalize_headers_dict(resp_headers)

        req = ReplayRequest(
            method=method,
            origin=origin,
            path=path,
            query=query,
            body=req_body,
            headers=norm_req_headers,
        )
        ckey = canonical_key_for_request(req, rules=self._rules)
        rkey = rule_key_for_request(req, rules=self._rules)

        key_tuple = ckey.as_tuple()
        if seq is None:
            assigned_seq = self._seq_counters.get(key_tuple, 0)
            self._seq_counters[key_tuple] = assigned_seq + 1
        else:
            assigned_seq = int(seq)
            self._seq_counters[key_tuple] = max(
                self._seq_counters.get(key_tuple, 0), assigned_seq + 1
            )

        body_bytes = bytes(resp_body)
        blob_sha256 = hashlib.sha256(body_bytes).hexdigest()
        if blob_sha256 not in self._staged_blobs:
            self._staging_file.seek(self._staging_pos)
            self._staging_file.write(body_bytes)
            self._staged_blobs[blob_sha256] = (self._staging_pos, len(body_bytes))
            self._staging_pos += len(body_bytes)

        raw_content_type = ""
        for hk, hv in norm_resp_headers.items():
            if hk.lower() == "content-type" and hv:
                raw_content_type = hv
                break
        eff_mime = mime.strip()
        if not eff_mime and raw_content_type:
            eff_mime = raw_content_type.split(";", 1)[0].strip().lower()

        if body_bytes and (
            eff_mime.startswith("text/html") or eff_mime.startswith("application/xhtml")
        ):
            s_hashes, st_hashes = extract_inline_csp_hashes(
                body_bytes, content_type=raw_content_type or None
            )
            self._script_hashes.update(s_hashes)
            self._style_hashes.update(st_hashes)

        if isinstance(query, str):
            raw_query = query[1:] if query.startswith("?") else query
        elif isinstance(query, Mapping):
            pairs: list[tuple[str, str]] = []
            for k, v in query.items():
                if isinstance(v, str):
                    pairs.append((str(k), v))
                else:
                    for item in v:
                        pairs.append((str(k), str(item)))
            raw_query = urlencode(pairs, doseq=False)
        else:
            raw_query = urlencode([(str(k), str(v)) for k, v in query], doseq=False)

        headers_json = json.dumps(
            norm_resp_headers, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        req_headers_json = json.dumps(
            norm_req_headers, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )

        token = len(self._exchanges)
        self._exchanges.append(
            _PendingExchange(
                token=token,
                method=ckey.method,
                origin=ckey.origin,
                path=ckey.path,
                query_canon=ckey.query_canon,
                body_sig=ckey.body_sig,
                rule_key=rkey,
                seq=assigned_seq,
                status=int(status),
                headers_json=headers_json,
                req_headers_json=req_headers_json,
                blob_sha256=blob_sha256,
                blob_len=len(body_bytes),
                mime=eff_mime,
                raw_query=raw_query,
            )
        )
        return token

    def add_spa_shell(self, origin: str, prefix: str, exchange_token: int) -> None:
        """Map ``(origin, prefix)`` to an exchange returned by ``add_exchange``."""
        if exchange_token < 0 or exchange_token >= len(self._exchanges):
            raise ValueError(f"unknown exchange_token: {exchange_token}")
        norm_origin = normalize_origin(origin)
        norm_prefix = normalize_path(prefix)
        self._spa_shells[(norm_origin, norm_prefix)] = exchange_token

    def add_stub(
        self,
        *,
        origin: str,
        path_glob: str,
        kind: str,
        status: int,
        body: bytes = b"",
    ) -> None:
        """Add a deterministic stub row (e.g. ``not_found_page``) to ``index.sqlite``."""
        self._stubs.append(
            _PendingStub(
                origin=normalize_origin(origin),
                path_glob=str(path_glob),
                kind=str(kind),
                status=int(status),
                body=bytes(body),
            )
        )

    def add_not_found_page(self, origin: str, html_body: bytes) -> None:
        """Record a captured per-origin HTML 404 page."""
        self.add_stub(
            origin=origin,
            path_glob="*",
            kind="not_found_page",
            status=404,
            body=html_body,
        )

    def finalize(
        self,
        *,
        capture_epoch_ms: int = 0,
        prng_seed: int = 0,
        start_url: str = "",
        canonical_host: str = "",
        site_host_aliases: Mapping[str, str] | None = None,
        spa_fallback_prefixes: Sequence[str] | None = None,
        cookies_seed: Sequence[Mapping[str, Any]] | None = None,
        local_storage_seed: Mapping[str, Any] | None = None,
        write_overlay: Sequence[Mapping[str, Any]] | None = None,
        rules: ReplayRules | None = None,
    ) -> dict[str, Any]:
        """Write deterministic ``blobs.pack``, ``index.sqlite``, and ``manifest.json``."""
        if self._finalized:
            raise RuntimeError("ArchiveWriter has already been finalized")

        from fi.alk.harness.releases import ReleaseError

        eff_rules = rules if rules is not None else self._rules
        eff_cookies = (
            [dict(c) for c in cookies_seed]
            if cookies_seed is not None
            else self._cookies_seed
        )
        eff_local_storage = (
            dict(local_storage_seed)
            if local_storage_seed is not None
            else self._local_storage_seed
        )
        eff_overlay = (
            [dict(item) for item in write_overlay]
            if write_overlay is not None
            else self._write_overlay
        )

        # Deterministic sort order: (origin, path, query_canon, seq) with total tie-break.
        sorted_exchanges = sorted(
            self._exchanges,
            key=lambda ex: (
                ex.origin,
                ex.path,
                ex.query_canon,
                ex.seq,
                ex.method,
                ex.body_sig,
                ex.status,
                ex.blob_sha256,
                ex.headers_json,
                ex.req_headers_json,
                ex.raw_query,
            ),
        )
        token_to_id = {
            ex.token: idx for idx, ex in enumerate(sorted_exchanges, start=1)
        }

        # Write deterministic deduplicated blobs.pack sorted by blob_sha256.
        self._staging_file.flush()
        pack_path = self._root / "blobs.pack"
        pack_hasher = hashlib.sha256()
        blob_layout: dict[str, tuple[int, int]] = {}
        pack_offset = 0

        with pack_path.open("wb") as pack_out:
            for blob_sha in sorted(self._staged_blobs):
                staging_off, blob_len = self._staged_blobs[blob_sha]
                blob_layout[blob_sha] = (pack_offset, blob_len)
                if blob_len > 0:
                    self._staging_file.seek(staging_off)
                    remaining = blob_len
                    while remaining > 0:
                        chunk = self._staging_file.read(
                            min(_HASH_CHUNK_BYTES, remaining)
                        )
                        if not chunk:
                            break
                        pack_out.write(chunk)
                        pack_hasher.update(chunk)
                        remaining -= len(chunk)
                    pack_offset += blob_len

        pack_sha256 = pack_hasher.hexdigest()
        pack_size = pack_offset

        # Remove staging file now that blobs.pack is written.
        self.close()

        # Write deterministic index.sqlite with journal_mode=OFF + VACUUM.
        index_path = self._root / "index.sqlite"
        if index_path.exists():
            index_path.unlink()

        conn = sqlite3.connect(str(index_path))
        try:
            conn.execute("PRAGMA journal_mode=OFF;")
            conn.execute("PRAGMA synchronous=OFF;")
            conn.execute("PRAGMA page_size=4096;")
            conn.executescript(_SCHEMA_SQL)

            conn.executemany(
                """
                INSERT INTO exchanges (
                    id, method, origin, path, query_canon, body_sig, rule_key,
                    seq, status, headers_json, req_headers_json,
                    blob_off, blob_len, blob_sha256, mime, raw_query
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        token_to_id[ex.token],
                        ex.method,
                        ex.origin,
                        ex.path,
                        ex.query_canon,
                        ex.body_sig,
                        ex.rule_key,
                        ex.seq,
                        ex.status,
                        ex.headers_json,
                        ex.req_headers_json,
                        blob_layout[ex.blob_sha256][0],
                        ex.blob_len,
                        ex.blob_sha256,
                        ex.mime,
                        ex.raw_query,
                    )
                    for ex in sorted_exchanges
                ],
            )

            conn.executemany(
                "INSERT INTO spa_shells (origin, prefix, exchange_id) VALUES (?, ?, ?)",
                [
                    (origin, prefix, token_to_id[token])
                    for (origin, prefix), token in sorted(self._spa_shells.items())
                ],
            )

            sorted_stubs = sorted(
                self._stubs,
                key=lambda s: (s.origin, s.kind, s.path_glob, s.status, s.body),
            )
            conn.executemany(
                "INSERT INTO stubs (id, origin, path_glob, kind, status, body) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (idx, s.origin, s.path_glob, s.kind, s.status, s.body)
                    for idx, s in enumerate(sorted_stubs, start=1)
                ],
            )

            conn.commit()
            conn.execute("VACUUM;")
        finally:
            conn.close()

        index_sha256, index_size = _sha256_file(index_path)

        sorted_origins = sorted(self._origins)
        origins_manifest = [
            {"host": h, "scheme": sc, "port": p} for h, sc, p in sorted_origins
        ]
        csp_origins = sorted(
            {_format_csp_origin(h, sc, p) for h, sc, p in sorted_origins}
        )

        eff_prefixes = (
            sorted({normalize_path(p) for p in spa_fallback_prefixes})
            if spa_fallback_prefixes is not None
            else sorted({prefix for _origin, prefix in self._spa_shells})
        )

        validated_aliases: dict[str, str] | None = None
        if site_host_aliases is not None:
            validated_aliases = validate_replay_aliases(
                site_host_aliases,
                canonical_host,
                manifest_origins={h for h, _sc, _p in sorted_origins},
            )

        manifest: dict[str, Any] = {
            "schema_version": REPLAY_ARCHIVE_SCHEMA,
            "capture_epoch_ms": int(capture_epoch_ms),
            "prng_seed": int(prng_seed),
            "start_url": str(start_url),
            "canonical_host": str(canonical_host),
            "origins": origins_manifest,
            "spa_fallback_prefixes": eff_prefixes,
            "cookies_seed": eff_cookies,
            "local_storage_seed": eff_local_storage,
            "rules": _serialize_rules(eff_rules),
            "csp": {
                "origins": csp_origins,
                "script_hashes": sorted(self._script_hashes),
                "style_hashes": sorted(self._style_hashes),
            },
            "write_overlay": eff_overlay,
            "index_sha256": index_sha256,
            "pack_sha256": pack_sha256,
            "stats": {
                "exchanges": len(sorted_exchanges),
                "bytes": pack_size + index_size,
                "origins": len(origins_manifest),
            },
        }
        if validated_aliases is not None:
            manifest["site_host_aliases"] = validated_aliases

        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        total_bytes = pack_size + index_size + len(manifest_bytes)
        if total_bytes > self._max_bytes:
            raise ReleaseError(
                "replay_archive_too_large",
                f"replay archive size {total_bytes} exceeds limit {self._max_bytes}",
            )

        manifest["stats"]["bytes"] = total_bytes
        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        if pack_size + index_size + len(manifest_bytes) > self._max_bytes:
            raise ReleaseError(
                "replay_archive_too_large",
                f"replay archive size {pack_size + index_size + len(manifest_bytes)} "
                f"exceeds limit {self._max_bytes}",
            )

        (self._root / "manifest.json").write_bytes(manifest_bytes)
        self._finalized = True
        return manifest


def _row_to_entry(row: tuple[Any, ...]) -> ReplayEntry:
    (
        entry_id,
        method,
        origin,
        path,
        query_canon,
        body_sig,
        rule_key,
        seq,
        status,
        headers_json,
        req_headers_json,
        blob_off,
        blob_len,
        blob_sha256,
        mime,
        raw_query,
    ) = row
    headers = MappingProxyType(json.loads(headers_json) if headers_json else {})
    req_headers = MappingProxyType(
        json.loads(req_headers_json) if req_headers_json else {}
    )
    return ReplayEntry(
        id=int(entry_id),
        method=str(method),
        origin=str(origin),
        path=str(path),
        query_canon=str(query_canon),
        body_sig=str(body_sig),
        rule_key=str(rule_key),
        seq=int(seq),
        status=int(status),
        headers=headers,
        req_headers=req_headers,
        mime=str(mime),
        raw_query=str(raw_query),
        blob_ref=f"{int(blob_off)}:{int(blob_len)}:{blob_sha256}",
    )


_EXCHANGE_COLUMNS = (
    "id, method, origin, path, query_canon, body_sig, rule_key, seq, "
    "status, headers_json, req_headers_json, blob_off, blob_len, blob_sha256, "
    "mime, raw_query"
)


class ReplayArchive:
    """Read-only mmap-backed replay archive reader implementing ``ReplayStore``."""

    def __init__(
        self,
        *,
        root: Path,
        manifest: Mapping[str, Any],
        rules: ReplayRules,
        conn: sqlite3.Connection,
        pack_file: Any,
        pack_mmap: mmap.mmap | None,
        pack_size: int,
        max_verified_cache: int = _DEFAULT_VERIFIED_CACHE_SIZE,
    ) -> None:
        self._root = root
        self._manifest = manifest
        self._rules = rules
        self._conn = conn
        self._pack_file = pack_file
        self._pack_mmap = pack_mmap
        self._pack_size = pack_size
        self._max_verified_cache = max(1, int(max_verified_cache))
        self._verified_blobs: OrderedDict[tuple[int, int, str], None] = OrderedDict()
        self._lock = threading.RLock()
        self._closed = False

    @classmethod
    def open(
        cls,
        root: Path,
        *,
        max_verified_cache: int = _DEFAULT_VERIFIED_CACHE_SIZE,
        max_bytes: int = REPLAY_MAX_BYTES,
    ) -> ReplayArchive:
        """Open a sealed replay directory read-only with immutable SQLite and mmap.

        Rejects symlinks anywhere under ``root`` (including ``root`` itself),
        enforces ``total_bytes <= max_bytes``, and verifies ``index_sha256`` and
        ``pack_sha256`` by streaming 1 MiB chunks before opening SQLite or mmap.
        """
        raw_root = Path(root)
        if raw_root.is_symlink():
            raise ReplayIntegrityError(f"replay archive contains symlink: {raw_root}")
        if not raw_root.exists():
            raise FileNotFoundError(f"replay archive missing: {raw_root}")
        if not raw_root.is_dir():
            raise ReplayIntegrityError(
                f"replay archive root is not a directory: {raw_root}"
            )

        total_bytes = 0
        for dirpath, dirnames, filenames in os.walk(raw_root, followlinks=False):
            base = Path(dirpath)
            for name in sorted(dirnames):
                entry_path = base / name
                if entry_path.is_symlink():
                    raise ReplayIntegrityError(
                        f"replay archive contains symlink: {entry_path}"
                    )
            for name in sorted(filenames):
                entry_path = base / name
                if entry_path.is_symlink():
                    raise ReplayIntegrityError(
                        f"replay archive contains symlink: {entry_path}"
                    )
                st = entry_path.lstat()
                if not stat.S_ISREG(st.st_mode):
                    raise ReplayIntegrityError(
                        f"replay archive contains non-regular file: {entry_path}"
                    )
                total_bytes += st.st_size

        if total_bytes > max_bytes:
            raise ReplayIntegrityError(
                f"replay archive size {total_bytes} exceeds limit {max_bytes}"
            )

        archive_root = raw_root.resolve()
        manifest_path = archive_root / "manifest.json"
        index_path = archive_root / "index.sqlite"
        pack_path = archive_root / "blobs.pack"

        if not manifest_path.is_file():
            raise FileNotFoundError(f"replay manifest missing: {manifest_path}")
        if not index_path.is_file():
            raise FileNotFoundError(f"replay index missing: {index_path}")
        if not pack_path.is_file():
            raise FileNotFoundError(f"replay blobs pack missing: {pack_path}")

        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReplayIntegrityError(f"replay manifest unreadable: {exc}") from exc
        if not isinstance(manifest, dict):
            raise ReplayIntegrityError("replay manifest must be a JSON object")
        if manifest.get("schema_version") != REPLAY_ARCHIVE_SCHEMA:
            raise ReplayIntegrityError(
                f"unsupported replay schema_version: {manifest.get('schema_version')!r}"
            )

        declared_index = manifest.get("index_sha256")
        declared_pack = manifest.get("pack_sha256")
        if (
            not isinstance(declared_index, str)
            or _SHA256_HEX_RE.fullmatch(declared_index) is None
        ):
            raise ReplayIntegrityError(
                "replay manifest missing or invalid index_sha256"
            )
        if (
            not isinstance(declared_pack, str)
            or _SHA256_HEX_RE.fullmatch(declared_pack) is None
        ):
            raise ReplayIntegrityError(
                "replay manifest missing or invalid pack_sha256"
            )

        def _hash_open_file(handle: Any) -> str:
            h = hashlib.sha256()
            handle.seek(0)
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                h.update(chunk)
            handle.seek(0)
            return h.hexdigest()

        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            idx_fd = os.open(str(index_path), open_flags)
        except OSError as exc:
            raise ReplayIntegrityError(f"cannot open replay index.sqlite: {exc}") from exc
        with os.fdopen(idx_fd, "rb") as idx_file:
            idx_stat_before = os.fstat(idx_file.fileno())
            actual_index = _hash_open_file(idx_file)
        if actual_index != declared_index:
            raise ReplayIntegrityError(
                f"replay index.sqlite sha256 mismatch: expected {declared_index}, "
                f"got {actual_index}"
            )

        try:
            pack_fd = os.open(str(pack_path), open_flags)
        except OSError as exc:
            raise ReplayIntegrityError(f"cannot open replay blobs.pack: {exc}") from exc
        pack_file = os.fdopen(pack_fd, "rb")
        pack_mmap: mmap.mmap | None = None
        conn: sqlite3.Connection | None = None
        try:
            actual_pack = _hash_open_file(pack_file)
            if actual_pack != declared_pack:
                raise ReplayIntegrityError(
                    f"replay blobs.pack sha256 mismatch: expected {declared_pack}, "
                    f"got {actual_pack}"
                )
            rules = _deserialize_rules(manifest.get("rules"))

            sqlite_uri = f"{index_path.as_uri()}?mode=ro&immutable=1"
            conn = sqlite3.connect(sqlite_uri, uri=True, check_same_thread=False)
            # Re-verify inode identity after sqlite opens index.sqlite to detect path swaps.
            idx_stat_after = os.lstat(index_path)
            if (idx_stat_after.st_dev, idx_stat_after.st_ino) != (
                idx_stat_before.st_dev,
                idx_stat_before.st_ino,
            ):
                raise ReplayIntegrityError(
                    "replay index.sqlite changed on disk during integrity verification"
                )
            pack_size = os.fstat(pack_file.fileno()).st_size
            if pack_size > 0:
                pack_mmap = mmap.mmap(pack_file.fileno(), 0, access=mmap.ACCESS_READ)
        except BaseException:
            if pack_mmap is not None:
                pack_mmap.close()
            pack_file.close()
            if conn is not None:
                conn.close()
            raise

        return cls(
            root=archive_root,
            manifest=manifest,
            rules=rules,
            conn=conn,
            pack_file=pack_file,
            pack_mmap=pack_mmap,
            pack_size=pack_size,
            max_verified_cache=max_verified_cache,
        )

    @property
    def root(self) -> Path:
        return self._root

    @property
    def manifest(self) -> Mapping[str, Any]:
        return self._manifest

    @property
    def rules(self) -> ReplayRules:
        return self._rules

    def lookup_exact(self, key: CanonicalKey) -> Sequence[ReplayEntry]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_EXCHANGE_COLUMNS} FROM exchanges "  # noqa: S608
                "WHERE method = ? AND origin = ? AND path = ? "
                "AND query_canon = ? AND body_sig = ? "
                "ORDER BY seq ASC, id ASC",
                (
                    key.method,
                    key.origin,
                    key.path,
                    key.query_canon,
                    key.body_sig,
                ),
            ).fetchall()
        return tuple(_row_to_entry(row) for row in rows)

    def lookup_rule_key(
        self,
        method: str,
        origin: str,
        path: str,
        rule_key: str,
    ) -> Sequence[ReplayEntry]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_EXCHANGE_COLUMNS} FROM exchanges "  # noqa: S608
                "WHERE method = ? AND origin = ? AND path = ? AND rule_key = ? "
                "ORDER BY seq ASC, id ASC",
                (method, origin, path, rule_key),
            ).fetchall()
        return tuple(_row_to_entry(row) for row in rows)

    def lookup_spa_shell(self, origin: str, path: str) -> ReplayEntry | None:
        norm_origin = normalize_origin(origin)
        with self._lock:
            shell_rows = self._conn.execute(
                "SELECT prefix, exchange_id FROM spa_shells "
                "WHERE origin = ? ORDER BY length(prefix) DESC, prefix ASC",
                (norm_origin,),
            ).fetchall()
            matched_exchange_id: int | None = None
            for prefix, exchange_id in shell_rows:
                prefix_str = str(prefix)
                if (
                    prefix_str == "/"
                    or path == prefix_str
                    or path.startswith(prefix_str.rstrip("/") + "/")
                ):
                    matched_exchange_id = int(exchange_id)
                    break
            if matched_exchange_id is None:
                return None
            row = self._conn.execute(
                f"SELECT {_EXCHANGE_COLUMNS} FROM exchanges WHERE id = ?",  # noqa: S608
                (matched_exchange_id,),
            ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def lookup_nn_candidates(
        self,
        method: str,
        origin: str,
        path: str,
        body_sig: str,
    ) -> Sequence[ReplayEntry]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_EXCHANGE_COLUMNS} FROM exchanges "  # noqa: S608
                "WHERE method = ? AND origin = ? AND path = ? AND body_sig = ? "
                "ORDER BY id ASC",
                (method, origin, path, body_sig),
            ).fetchall()
        return tuple(_row_to_entry(row) for row in rows)

    def lookup_not_found_page(self, origin: str) -> bytes | None:
        norm_origin = normalize_origin(origin)
        with self._lock:
            row = self._conn.execute(
                "SELECT body FROM stubs "
                "WHERE origin = ? AND kind = 'not_found_page' "
                "ORDER BY id ASC LIMIT 1",
                (norm_origin,),
            ).fetchone()
        if row is None or row[0] is None:
            return None
        return bytes(row[0])

    def _resolve_blob_location(self, entry: ReplayEntry) -> tuple[int, int, str]:
        ref = entry.blob_ref
        if isinstance(ref, str):
            parts = ref.split(":", 2)
            if (
                len(parts) == 3
                and parts[0].isascii()
                and parts[0].isdigit()
                and parts[1].isascii()
                and parts[1].isdigit()
            ):
                return int(parts[0]), int(parts[1]), parts[2]
        with self._lock:
            row = self._conn.execute(
                "SELECT blob_off, blob_len, blob_sha256 FROM exchanges WHERE id = ?",
                (entry.id,),
            ).fetchone()
        if row is None:
            raise ReplayIntegrityError(f"exchange {entry.id} not found in index.sqlite")
        return int(row[0]), int(row[1]), str(row[2])

    def read_blob(self, entry: ReplayEntry) -> bytes:
        """Read and return decoded response bytes for ``entry``, verifying SHA-256 on first read."""
        if self._closed:
            raise RuntimeError("ReplayArchive is closed")
        blob_off, blob_len, expected_sha = self._resolve_blob_location(entry)
        if blob_off < 0 or blob_len < 0 or blob_off + blob_len > self._pack_size:
            raise ReplayIntegrityError(
                f"blob slice ({blob_off}, {blob_len}) out of bounds for "
                f"blobs.pack size {self._pack_size}"
            )
        if blob_len == 0:
            if expected_sha != _EMPTY_SHA256:
                raise ReplayIntegrityError(
                    f"empty blob digest mismatch for exchange {entry.id}: "
                    f"expected {expected_sha}, got {_EMPTY_SHA256}"
                )
            return b""
        if self._pack_mmap is None:
            raise ReplayIntegrityError(
                "blobs.pack is empty but non-zero blob requested"
            )

        cache_key = (blob_off, blob_len, expected_sha)
        data = self._pack_mmap[blob_off : blob_off + blob_len]
        with self._lock:
            if cache_key in self._verified_blobs:
                self._verified_blobs.move_to_end(cache_key)
                return data

        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != expected_sha:
            raise ReplayIntegrityError(
                f"blob digest mismatch for exchange {entry.id}: "
                f"expected {expected_sha}, got {actual_sha}"
            )

        with self._lock:
            self._verified_blobs[cache_key] = None
            self._verified_blobs.move_to_end(cache_key)
            while len(self._verified_blobs) > self._max_verified_cache:
                self._verified_blobs.popitem(last=False)
        return data

    def close(self) -> None:
        """Close the mmap, file descriptor, and SQLite connection (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._pack_mmap is not None:
                self._pack_mmap.close()
                self._pack_mmap = None
            if self._pack_file is not None:
                self._pack_file.close()
                self._pack_file = None
            self._conn.close()

    def __enter__(self) -> ReplayArchive:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()
