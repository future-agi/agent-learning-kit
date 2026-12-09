"""Deterministic secret & PII scrubbing and sealed-artifact byte scanning for URL-to-Gym.

Reuses ALK's existing masking primitives (``artifact_masking.mask_artifact``,
``artifact_masking.named_secret``, and ``visual_evidence._strip_url_secrets``) without
forking secret-shape scanners.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import (
    parse_qsl,
    quote,
    quote_plus,
    urlencode,
    urlsplit,
    urlunsplit,
)

from ..artifact_masking import mask_artifact, named_secret
from ..outbound import ArtifactKind
from ..releases import ReleaseError
from ..visual_evidence import _strip_url_secrets

MIN_SCAN_SECRET_LEN = 4
_DEFAULT_SCAN_CHUNK_BYTES = 256 * 1024

_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9._%+-])"
)
_ALREADY_SCRUBBED_EMAIL_RE = re.compile(r"^user\d+@example\.test$", re.IGNORECASE)
_ALREADY_SCRUBBED_PHONE_RE = re.compile(r"^\+1-555-01\d{2}$")
_ALREADY_SCRUBBED_TOKEN_PREFIX = "alk_sim_"

# Match structured phone numbers without colliding with ISO dates, semantic versions, or IDs.
_PHONE_RE = re.compile(
    r"(?:"
    # International format: +1-415-555-2671, +44 20 7946 0958, +1 (415) 555-2671
    r"(?<![\w.-])\+\d{1,3}[\s.-](?:\(\d{2,4}\)[\s.-]?|\d{2,4}[\s.-])\d{3,4}(?:[\s.-]\d{3,4})?(?!\w)"
    r"|"
    # NANP with area code in parentheses: (415) 555-2671
    r"(?<![\w.-])\(\d{3}\)\s*\d{3}[\s.-]\d{4}(?!\w)"
    r"|"
    # NANP 10-digit with separators: 415-555-2671 or 1-415-555-2671
    r"(?<![\w.-])(?:1[\s.-])?\d{3}[\s.-]\d{3}[\s.-]\d{4}(?!\w)"
    r")"
)

# Candidate 13-19 digit card sequences with optional single space or hyphen separators.
_CARD_CANDIDATE_RE = re.compile(r"(?<![0-9A-Za-z])(?:\d[ -]?){12,18}\d(?![0-9A-Za-z])")

# URL detector used when delegating non-URL segments to `artifact_masking.mask_artifact`
# so known API key prefixes are redacted without stripping benign query strings from URLs.
_INLINE_URL_RE = re.compile(r"https?://[^\s\"'<>`()]+", re.IGNORECASE)

_PERCENT_HEX_RE = re.compile(r"%[0-9A-F]{2}")

_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth",
        "auth_token",
        "authorization",
        "api_key",
        "apikey",
        "key",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "pwd",
        "session",
        "session_id",
        "sessionid",
        "sid",
        "jwt",
        "sig",
        "signature",
        "csrf",
        "_csrf",
        "xsrf",
        "csrf_token",
        "xsrf_token",
    }
)

_CSRF_FORM_KEYS = frozenset(
    {
        "csrfmiddlewaretoken",
        "_csrf",
        "csrf",
        "csrf_token",
        "csrftoken",
        "xsrf",
        "xsrf_token",
        "_xsrf",
        "authenticity_token",
        "__requestverificationtoken",
    }
)

_SESSION_HEADERS = frozenset(
    {
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-access-token",
        "x-session-token",
        "x-session-id",
    }
)

_CSRF_HEADERS = frozenset(
    {
        "csrf-token",
        "x-csrftoken",
        "x-xsrf-token",
    }
)

_BINARY_CONTENT_TYPE_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "font/",
)

_BINARY_CONTENT_TYPES = frozenset(
    {
        "application/octet-stream",
        "application/wasm",
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/font-woff",
        "application/font-woff2",
        "application/vnd.ms-fontobject",
    }
)

_B64URL_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _passes_luhn(digits: str) -> bool:
    """Return True if a 13-19 digit string passes the Luhn checksum."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    # Reject trivial all-zero or repeated-zero sequences.
    if len(set(digits)) == 1:
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return (total % 10) == 0


def _secret_encoded_forms(secret: str) -> list[str]:
    """Return all encoded string representations of ``secret`` to scrub or scan."""
    if not secret:
        return []
    forms: list[str] = [secret]
    q_strict = quote(secret, safe="")
    q_plus = quote_plus(secret)
    for variant in (q_strict, q_plus):
        if variant and variant not in forms:
            forms.append(variant)
        lower_pct = _PERCENT_HEX_RE.sub(lambda m: m.group(0).lower(), variant)
        if lower_pct and lower_pct not in forms:
            forms.append(lower_pct)

    raw_bytes = secret.encode("utf-8")
    b64_std = base64.b64encode(raw_bytes).decode("ascii")
    b64_url = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    for b64_val in (b64_std, b64_url):
        if b64_val and b64_val not in forms:
            forms.append(b64_val)
        unpadded = b64_val.rstrip("=")
        if len(unpadded) >= 6 and unpadded not in forms:
            forms.append(unpadded)
    return forms


def _opaque_segment(seed_key: str, length: int, *, avoid_jwt_prefix: bool = False) -> str:
    """Generate a deterministic URL-safe opaque string of exact ``length``."""
    if length <= 0:
        return ""
    chars: list[str] = []
    counter = 0
    while len(chars) < length:
        digest = hashlib.sha256(f"{seed_key}:{counter}".encode("utf-8")).digest()
        for byte in digest:
            chars.append(_B64URL_ALPHABET[byte & 63])
            if len(chars) >= length:
                break
        counter += 1
    out = "".join(chars)
    if avoid_jwt_prefix and out.startswith("eyJ"):
        out = "a" + out[1:]
    return out


def _is_csrf_header(lower_name: str) -> bool:
    return (
        lower_name in _CSRF_HEADERS
        or lower_name.startswith("x-csrf-")
        or lower_name.startswith("x-xsrf-")
    )


def _is_csrf_form_key(lower_name: str) -> bool:
    return (
        lower_name in _CSRF_FORM_KEYS
        or "csrf" in lower_name
        or "xsrf" in lower_name
    )


def _is_binary_content_type(content_type: str) -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return False
    if mime in _BINARY_CONTENT_TYPES:
        return True
    return any(mime.startswith(prefix) for prefix in _BINARY_CONTENT_TYPE_PREFIXES)


def _is_json_content_type(content_type: str) -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    return mime == "application/json" or mime.endswith("+json")


def _is_form_content_type(content_type: str) -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    return mime == "application/x-www-form-urlencoded"


class ScrubContext:
    """Per-capture deterministic scrubbing context keeping cross-references intact.

    Within one capture, the same email, phone number, card, JWT, session token,
    CSRF token, or vault secret always maps to the same deterministic placeholder.
    Thread-safe for concurrent use from ``CaptureRecorder`` worker threads.
    """

    def __init__(self, secret_values: Sequence[str] = ()) -> None:
        self._lock = threading.Lock()
        cleaned_secrets = sorted(
            {
                str(s)
                for s in secret_values
                if isinstance(s, str) and len(s) >= MIN_SCAN_SECRET_LEN
            },
            key=len,
            reverse=True,
        )
        self._secret_values: tuple[str, ...] = tuple(cleaned_secrets)
        self._secret_map: dict[str, str] = {}
        self._session_map: dict[str, str] = {}
        self._csrf_map: dict[str, str] = {}
        self._email_map: dict[str, str] = {}
        self._phone_map: dict[str, str] = {}
        self._card_map: dict[str, str] = {}
        self._jwt_map: dict[str, str] = {}
        # Pre-assign deterministic placeholders for declared vault secrets and their encodings.
        self._secret_replacements: list[tuple[str, str]] = []
        for secret in self._secret_values:
            placeholder = self._secret_placeholder_unlocked(secret)
            for form in _secret_encoded_forms(secret):
                self._secret_replacements.append((form, placeholder))
        # Longest first so encoded/longer forms match before shorter substrings.
        self._secret_replacements.sort(key=lambda pair: len(pair[0]), reverse=True)

    @property
    def secret_values(self) -> tuple[str, ...]:
        return self._secret_values

    def _secret_placeholder_unlocked(self, value: str) -> str:
        if value.startswith(_ALREADY_SCRUBBED_TOKEN_PREFIX):
            return value
        existing = self._secret_map.get(value)
        if existing is not None:
            return existing
        idx = len(self._secret_map) + 1
        placeholder = f"alk_sim_secret_{idx}"
        self._secret_map[value] = placeholder
        return placeholder

    def secret_placeholder(self, value: str) -> str:
        with self._lock:
            return self._secret_placeholder_unlocked(value)

    def _session_placeholder_unlocked(self, value: str) -> str:
        if not value or value.startswith(_ALREADY_SCRUBBED_TOKEN_PREFIX):
            return value
        existing = self._session_map.get(value)
        if existing is not None:
            return existing
        idx = len(self._session_map) + 1
        placeholder = f"alk_sim_session_{idx}"
        self._session_map[value] = placeholder
        return placeholder

    def session_placeholder(self, value: str) -> str:
        with self._lock:
            return self._session_placeholder_unlocked(value)

    def _csrf_placeholder_unlocked(self, value: str) -> str:
        if not value or value.startswith(_ALREADY_SCRUBBED_TOKEN_PREFIX):
            return value
        existing = self._csrf_map.get(value)
        if existing is not None:
            return existing
        idx = len(self._csrf_map) + 1
        placeholder = f"alk_sim_csrf_{idx}"
        self._csrf_map[value] = placeholder
        return placeholder

    def csrf_placeholder(self, value: str) -> str:
        with self._lock:
            return self._csrf_placeholder_unlocked(value)

    def _email_placeholder_unlocked(self, value: str) -> str:
        if _ALREADY_SCRUBBED_EMAIL_RE.fullmatch(value):
            return value
        key = value.lower()
        existing = self._email_map.get(key)
        if existing is not None:
            return existing
        idx = len(self._email_map) + 1
        placeholder = f"user{idx}@example.test"
        self._email_map[key] = placeholder
        return placeholder

    def email_placeholder(self, value: str) -> str:
        with self._lock:
            return self._email_placeholder_unlocked(value)

    def _phone_placeholder_unlocked(self, value: str) -> str:
        if _ALREADY_SCRUBBED_PHONE_RE.fullmatch(value.strip()):
            return value
        digits_key = re.sub(r"\D+", "", value)
        if len(digits_key) < 10 or len(digits_key) > 15:
            return value
        existing = self._phone_map.get(digits_key)
        if existing is not None:
            return existing
        idx = len(self._phone_map)
        if idx < 100:
            placeholder = f"+1-555-01{idx:02d}"
        else:
            placeholder = f"+1-555-{100 + idx:04d}"
        self._phone_map[digits_key] = placeholder
        return placeholder

    def phone_placeholder(self, value: str) -> str:
        with self._lock:
            return self._phone_placeholder_unlocked(value)

    def _card_placeholder_unlocked(self, raw_match: str) -> str:
        digits = re.sub(r"\D+", "", raw_match)
        if not _passes_luhn(digits):
            return raw_match
        existing = self._card_map.get(digits)
        if existing is not None:
            return existing
        idx = len(self._card_map) + 1
        placeholder = f"XXXX-XXXX-XXXX-{idx:04d}"
        self._card_map[digits] = placeholder
        return placeholder

    def _jwt_placeholder_unlocked(self, token: str) -> str:
        existing = self._jwt_map.get(token)
        if existing is not None:
            return existing
        parts = token.split(".")
        if len(parts) != 3:
            return self._session_placeholder_unlocked(token)
        idx = len(self._jwt_map) + 1
        seg0 = _opaque_segment(f"jwt:{idx}:0", len(parts[0]), avoid_jwt_prefix=True)
        seg1 = _opaque_segment(f"jwt:{idx}:1", len(parts[1]))
        seg2 = _opaque_segment(f"jwt:{idx}:2", len(parts[2]))
        placeholder = f"{seg0}.{seg1}.{seg2}"
        self._jwt_map[token] = placeholder
        return placeholder

    def jwt_placeholder(self, token: str) -> str:
        with self._lock:
            return self._jwt_placeholder_unlocked(token)

    def _replace_declared_secrets_unlocked(self, text: str) -> str:
        if not self._secret_replacements or not text:
            return text
        out = text
        for needle, placeholder in self._secret_replacements:
            if needle in out:
                out = out.replace(needle, placeholder)
        return out

    def _mask_non_url_key_shapes(
        self, text: str, *, scrub_inline_urls: bool = True
    ) -> str:
        """Delegate non-URL text segments to ``artifact_masking.mask_artifact`` for known API-key shapes."""
        if not text:
            return text

        def _mask_segment(segment: str) -> str:
            if not segment:
                return segment
            # Pass as a JSON string to TRACE handler so only key-shape & declared-secret rules run
            # without stripping URLs or mangling surrounding markup.
            encoded = json.dumps(segment, ensure_ascii=False).encode("utf-8")
            masked_bytes = mask_artifact(encoded, ArtifactKind.TRACE, self._secret_values)
            if masked_bytes == encoded:
                return segment
            try:
                decoded = json.loads(masked_bytes.decode("utf-8"))
                return decoded if isinstance(decoded, str) else segment
            except ValueError:
                return segment

        if "://" not in text:
            return _mask_segment(text)

        parts: list[str] = []
        cursor = 0
        for match in _INLINE_URL_RE.finditer(text):
            start, end = match.span()
            if start > cursor:
                parts.append(_mask_segment(text[cursor:start]))
            matched_url = match.group(0)
            if scrub_inline_urls:
                parts.append(scrub_url(matched_url, self, strip_query=False))
            else:
                parts.append(_strip_url_secrets(matched_url))
            cursor = end
        if cursor < len(text):
            parts.append(_mask_segment(text[cursor:]))
        return "".join(parts)

    def scrub_text(self, text: str, *, _scrub_inline_urls: bool = True) -> str:
        """Deterministically scrub vault secrets, JWTs, emails, cards, phones, and API key shapes."""
        if not text:
            return text

        def _scrub_plain_segment(segment: str) -> str:
            if not segment:
                return segment
            with self._lock:
                seg = self._replace_declared_secrets_unlocked(segment)
                # Build regex matching raw JWTs plus any already-issued JWT placeholders
                # so repeated scrub_text calls remain strictly idempotent even after `token=`.
                issued_jwts = sorted(self._jwt_map.values(), key=len, reverse=True)
                pieces: list[tuple[bool, str]] = []
                if "eyJ" in seg or any(p in seg for p in issued_jwts):
                    spans: list[tuple[int, int, str]] = []
                    if "eyJ" in seg:
                        for match in _JWT_RE.finditer(seg):
                            spans.append(
                                (
                                    match.start(),
                                    match.end(),
                                    self._jwt_placeholder_unlocked(match.group(0)),
                                )
                            )
                    for placeholder in issued_jwts:
                        pos = seg.find(placeholder)
                        while pos != -1:
                            end_pos = pos + len(placeholder)
                            if not any(s <= pos < e or s < end_pos <= e for s, e, _ in spans):
                                spans.append((pos, end_pos, placeholder))
                            pos = seg.find(placeholder, end_pos)
                    spans.sort(key=lambda item: item[0])
                    cursor = 0
                    for start, end, repl in spans:
                        if start < cursor:
                            continue
                        if start > cursor:
                            pieces.append((False, seg[cursor:start]))
                        pieces.append((True, repl))
                        cursor = end
                    if cursor < len(seg):
                        pieces.append((False, seg[cursor:]))
                else:
                    pieces = [(False, seg)]

                scrubbed_pieces: list[tuple[bool, str]] = []
                for is_jwt, piece in pieces:
                    if is_jwt or not piece:
                        scrubbed_pieces.append((is_jwt, piece))
                        continue
                    out = piece
                    if "@" in out:
                        out = _EMAIL_RE.sub(
                            lambda m: self._email_placeholder_unlocked(m.group(0)), out
                        )
                    out = _CARD_CANDIDATE_RE.sub(
                        lambda m: self._card_placeholder_unlocked(m.group(0)), out
                    )
                    out = _PHONE_RE.sub(
                        lambda m: self._phone_placeholder_unlocked(m.group(0)), out
                    )
                    scrubbed_pieces.append((False, out))

            # Run artifact_masking key/named-secret rules only on non-JWT chunks so
            # deterministic exact-length JWT placeholders (e.g. `token=<jwt>`) are preserved
            # while non-JWT named secrets and API keys are still masked.
            result_parts: list[str] = []
            for is_jwt, piece in scrubbed_pieces:
                if is_jwt or not piece:
                    result_parts.append(piece)
                else:
                    result_parts.append(
                        self._mask_non_url_key_shapes(piece, scrub_inline_urls=False)
                    )
            return "".join(result_parts)

        if "://" not in text:
            return _scrub_plain_segment(text)

        parts: list[str] = []
        cursor = 0
        for match in _INLINE_URL_RE.finditer(text):
            start, end = match.span()
            if start > cursor:
                parts.append(_scrub_plain_segment(text[cursor:start]))
            matched_url = match.group(0)
            if _scrub_inline_urls:
                parts.append(scrub_url(matched_url, self, strip_query=False))
            else:
                parts.append(_strip_url_secrets(matched_url))
            cursor = end
        if cursor < len(text):
            parts.append(_scrub_plain_segment(text[cursor:]))
        return "".join(parts)

    def scrub_authorization_header(self, value: str) -> str:
        raw = value.strip()
        if not raw:
            return value
        parts = raw.split(None, 1)
        if len(parts) == 2 and parts[0].isalpha():
            scheme, credential = parts[0], parts[1].strip()
            if _JWT_RE.fullmatch(credential):
                return f"{scheme} {self.jwt_placeholder(credential)}"
            return f"{scheme} {self.session_placeholder(credential)}"
        if _JWT_RE.fullmatch(raw):
            return self.jwt_placeholder(raw)
        return self.session_placeholder(raw)

    def scrub_cookie_header(self, value: str) -> str:
        if not value:
            return value
        out_parts: list[str] = []
        for chunk in value.split(";"):
            part = chunk.strip()
            if not part:
                continue
            if "=" in part:
                name, raw_val = part.split("=", 1)
                cname = name.strip()
                cval = raw_val.strip()
                if not cval:
                    out_parts.append(f"{cname}=")
                elif _JWT_RE.fullmatch(cval):
                    out_parts.append(f"{cname}={self.jwt_placeholder(cval)}")
                else:
                    out_parts.append(f"{cname}={self.session_placeholder(cval)}")
            else:
                out_parts.append(self.session_placeholder(part))
        return "; ".join(out_parts)

    def scrub_set_cookie_header(self, value: str) -> str:
        if not value:
            return value
        lines = [line for line in value.splitlines() if line.strip()]
        rewritten: list[str] = []
        for line in lines:
            segments = [seg.strip() for seg in line.split(";")]
            if not segments:
                continue
            first = segments[0]
            if "=" in first:
                name, raw_val = first.split("=", 1)
                cname = name.strip()
                cval = raw_val.strip()
                if not cval:
                    new_first = f"{cname}="
                elif _JWT_RE.fullmatch(cval):
                    new_first = f"{cname}={self.jwt_placeholder(cval)}"
                else:
                    new_first = f"{cname}={self.session_placeholder(cval)}"
            else:
                new_first = self.session_placeholder(first)
            attrs: list[str] = []
            for seg in segments[1:]:
                if not seg:
                    continue
                attrs.append(self.scrub_text(seg))
            rewritten.append("; ".join([new_first, *attrs]))
        return "\n".join(rewritten)

    def scrub_json_value(self, node: Any, *, key: str = "") -> Any:
        """Recursively scrub a parsed JSON document preserving valid JSON structure."""
        if isinstance(node, str):
            if key and node and not node.startswith(_ALREADY_SCRUBBED_TOKEN_PREFIX):
                lower_key = key.strip().lower()
                if _is_csrf_form_key(lower_key):
                    return self.csrf_placeholder(node)
                if not node.startswith(("http://", "https://")) and named_secret(
                    key, node
                ):
                    if _JWT_RE.fullmatch(node):
                        return self.jwt_placeholder(node)
                    return self.secret_placeholder(node)
            return self.scrub_text(node)
        if isinstance(node, dict):
            return {
                self.scrub_text(str(k)): self.scrub_json_value(v, key=str(k))
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [self.scrub_json_value(item, key=key) for item in node]
        if isinstance(node, (int, float)) and not isinstance(node, bool):
            text = str(node)
            if key and named_secret(key, node):
                return self.secret_placeholder(text)
            if isinstance(node, int) and _passes_luhn(text):
                with self._lock:
                    return self._card_placeholder_unlocked(text)
            scrubbed = self._replace_declared_secrets_unlocked(text)
            if scrubbed != text:
                return scrubbed
            return node
        return node


def scrub_url(
    url: str,
    scrub_ctx: ScrubContext | None = None,
    *,
    strip_query: bool = False,
) -> str:
    """Scrub secrets from a URL, reusing ``visual_evidence._strip_url_secrets``.

    When ``strip_query=True``, delegates directly to ``_strip_url_secrets`` (removing
    userinfo, query, and fragment). When ``strip_query=False`` (default for captured
    exchanges), strips userinfo and fragment via ``_strip_url_secrets`` while keeping
    non-secret query parameters and deterministically replacing secret query values.
    """
    if not url or url.startswith("about:"):
        return url
    base = _strip_url_secrets(url)
    if strip_query or base == "<invalid-url>":
        return base
    ctx = scrub_ctx if scrub_ctx is not None else ScrubContext()
    try:
        parts = urlsplit(url)
        base_parts = urlsplit(base)
    except ValueError:
        return "<invalid-url>"

    scrubbed_path = ctx.scrub_text(base_parts.path, _scrub_inline_urls=False)
    if not parts.query:
        return urlunsplit((base_parts.scheme, base_parts.netloc, scrubbed_path, "", ""))

    pairs = parse_qsl(parts.query, keep_blank_values=True)
    scrubbed_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        lower_k = k.strip().lower()
        if not v:
            scrubbed_pairs.append((ctx.scrub_text(k, _scrub_inline_urls=False), ""))
        elif _is_csrf_form_key(lower_k):
            scrubbed_pairs.append((k, ctx.csrf_placeholder(v)))
        elif lower_k in _SENSITIVE_QUERY_KEYS or named_secret(k, v):
            if _JWT_RE.fullmatch(v):
                scrubbed_pairs.append((k, ctx.jwt_placeholder(v)))
            else:
                scrubbed_pairs.append((k, ctx.session_placeholder(v)))
        else:
            scrubbed_pairs.append(
                (
                    ctx.scrub_text(k, _scrub_inline_urls=False),
                    ctx.scrub_text(v, _scrub_inline_urls=False),
                )
            )
    new_query = urlencode(scrubbed_pairs, doseq=True)
    return urlunsplit((base_parts.scheme, base_parts.netloc, scrubbed_path, new_query, ""))


def scrub_exchange_headers(
    headers: Mapping[str, Any],
    scrub_ctx: ScrubContext | None = None,
    *,
    is_response: bool = False,
) -> dict[str, str]:
    """Deterministically rewrite sensitive request/response headers."""
    ctx = scrub_ctx if scrub_ctx is not None else ScrubContext()
    cleaned: dict[str, str] = {}
    for raw_name, raw_val in headers.items():
        name = str(raw_name).strip()
        if not name or raw_val is None:
            continue
        lower = name.lower()
        val = (
            "\n".join(str(v) for v in raw_val)
            if isinstance(raw_val, (list, tuple))
            else str(raw_val)
        )
        if lower in ("authorization", "proxy-authorization"):
            cleaned[name] = ctx.scrub_authorization_header(val)
        elif lower == "cookie":
            cleaned[name] = ctx.scrub_cookie_header(val)
        elif lower == "set-cookie":
            cleaned[name] = ctx.scrub_set_cookie_header(val)
        elif _is_csrf_header(lower):
            cleaned[name] = ctx.csrf_placeholder(val.strip())
        elif lower in _SESSION_HEADERS:
            cleaned[name] = ctx.session_placeholder(val.strip())
        elif lower in ("location", "referer", "referrer"):
            cleaned[name] = scrub_url(val, ctx, strip_query=False)
        else:
            cleaned[name] = ctx.scrub_text(val)
    del is_response
    return cleaned


def synthesize_cookies_seed(
    set_cookie_headers: Sequence[str],
    origin: str,
    *,
    scrub_ctx: ScrubContext | None = None,
) -> list[dict[str, Any]]:
    """Synthesize replay ``cookies_seed[]`` dicts from (rewritten) ``Set-Cookie`` headers."""
    parsed_origin = urlsplit(origin if "://" in origin else f"https://{origin}")
    default_domain = (parsed_origin.hostname or "").strip().lower().rstrip(".")
    default_secure = parsed_origin.scheme.lower() == "https"

    deduped: dict[tuple[str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str]] = []

    for header_block in set_cookie_headers:
        if not header_block:
            continue
        effective_block = (
            scrub_ctx.scrub_set_cookie_header(header_block)
            if scrub_ctx is not None
            else header_block
        )
        for line in effective_block.splitlines():
            line = line.strip()
            if not line:
                continue
            segments = [seg.strip() for seg in line.split(";") if seg.strip()]
            if not segments or "=" not in segments[0]:
                continue
            name, value = segments[0].split("=", 1)
            cname = name.strip()
            cval = value.strip()
            if not cname:
                continue
            domain = default_domain
            path = "/"
            secure = default_secure
            http_only = False
            same_site: str | None = None
            for attr in segments[1:]:
                if "=" in attr:
                    ak, av = attr.split("=", 1)
                    akl = ak.strip().lower()
                    av_clean = av.strip()
                    if akl == "domain" and av_clean:
                        domain = av_clean.lstrip(".").lower()
                    elif akl == "path" and av_clean:
                        path = av_clean if av_clean.startswith("/") else f"/{av_clean}"
                    elif akl == "samesite" and av_clean:
                        norm_ss = av_clean.lower()
                        if norm_ss in ("strict", "lax", "none"):
                            same_site = norm_ss.capitalize()
                else:
                    flag = attr.strip().lower()
                    if flag == "secure":
                        secure = True
                    elif flag == "httponly":
                        http_only = True

            cookie_entry: dict[str, Any] = {
                "name": cname,
                "value": cval,
                "domain": domain,
                "path": path,
                "secure": secure,
                "httpOnly": http_only,
            }
            if same_site is not None:
                cookie_entry["sameSite"] = same_site
            key = (cname, domain, path)
            if key not in deduped:
                order.append(key)
            deduped[key] = cookie_entry

    return [deduped[key] for key in order]


def scrub_body_bytes(
    data: bytes,
    content_type: str = "",
    scrub_ctx: ScrubContext | None = None,
) -> bytes:
    """Scrub secrets and PII from HTTP request/response body bytes."""
    if not data:
        return data
    ctx = scrub_ctx if scrub_ctx is not None else ScrubContext()

    if _is_binary_content_type(content_type):
        return _scrub_binary_secrets(data, ctx)

    # Sniff binary payloads when content-type is absent or ambiguous.
    if b"\x00" in data[:4096]:
        return _scrub_binary_secrets(data, ctx)

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _scrub_binary_secrets(data, ctx)

    if _is_json_content_type(content_type) or (
        not content_type and text.lstrip()[:1] in ("{", "[")
    ):
        try:
            parsed = json.loads(text)
        except ValueError:
            return ctx.scrub_text(text).encode("utf-8")
        scrubbed_obj = ctx.scrub_json_value(parsed)
        return json.dumps(scrubbed_obj, ensure_ascii=False).encode("utf-8")

    if _is_form_content_type(content_type):
        pairs = parse_qsl(text, keep_blank_values=True)
        scrubbed_pairs: list[tuple[str, str]] = []
        for k, v in pairs:
            lower_k = k.strip().lower()
            if not v:
                scrubbed_pairs.append((ctx.scrub_text(k), ""))
            elif _is_csrf_form_key(lower_k):
                scrubbed_pairs.append((k, ctx.csrf_placeholder(v)))
            elif lower_k in _SENSITIVE_QUERY_KEYS or named_secret(k, v):
                scrubbed_pairs.append((k, ctx.secret_placeholder(v)))
            else:
                scrubbed_pairs.append((ctx.scrub_text(k), ctx.scrub_text(v)))
        return urlencode(scrubbed_pairs, doseq=True).encode("utf-8")

    return ctx.scrub_text(text).encode("utf-8")


def _scrub_binary_secrets(data: bytes, ctx: ScrubContext) -> bytes:
    """Replace literal/encoded vault secrets inside binary payloads without touching unrelated bytes."""
    if not ctx.secret_values or not data:
        return data
    out = data
    for secret in ctx.secret_values:
        placeholder = ctx.secret_placeholder(secret).encode("ascii")
        for form in _secret_encoded_forms(secret):
            needle = form.encode("utf-8")
            if needle in out:
                out = out.replace(needle, placeholder)
    return out


def _build_scan_needles(secret_values: Sequence[str]) -> tuple[bytes, ...]:
    """Build deduplicated UTF-8 byte needles for every non-empty secret (len >= 4)."""
    needles: list[bytes] = []
    seen: set[bytes] = set()
    for raw in secret_values:
        if not isinstance(raw, str) or len(raw) < MIN_SCAN_SECRET_LEN:
            continue
        for form in _secret_encoded_forms(raw):
            b = form.encode("utf-8")
            if len(b) >= MIN_SCAN_SECRET_LEN and b not in seen:
                seen.add(b)
                needles.append(b)
    return tuple(needles)


def _scan_file_streaming(
    path: Path,
    rel_path: str,
    needles: tuple[bytes, ...],
    *,
    chunk_size: int,
) -> None:
    max_needle_len = max(len(n) for n in needles)
    overlap = max(0, max_needle_len - 1)
    effective_chunk = max(chunk_size, max_needle_len)
    tail = b""
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(effective_chunk)
            if not chunk:
                break
            window = tail + chunk
            for needle in needles:
                if needle in window:
                    raise ReleaseError(
                        "url_gym_secret_leak",
                        f"secret leak detected in {rel_path}",
                    )
            if overlap > 0:
                tail = window[-overlap:]


def assert_sealed_artifact_clean(
    root: Path,
    secret_values: tuple[str, ...] | Sequence[str],
    *,
    _chunk_size: int = _DEFAULT_SCAN_CHUNK_BYTES,
) -> None:
    """Stream-scan every regular file under ``root`` for plain, URL-encoded, and base64 secrets.

    Raises ``ReleaseError("url_gym_secret_leak", ...)`` on any match without echoing the
    secret value. Skips symlinks and non-regular files cleanly (``followlinks=False``).
    """
    needles = _build_scan_needles(secret_values)
    if not needles:
        return

    root_path = Path(root)
    if not root_path.exists() or root_path.is_symlink():
        return

    if root_path.is_file():
        st = root_path.lstat()
        if stat.S_ISREG(st.st_mode):
            _scan_file_streaming(
                root_path, root_path.name, needles, chunk_size=_chunk_size
            )
        return

    for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
        base = Path(dirpath)
        # Never descend into symlinked subdirectories.
        dirnames[:] = sorted(d for d in dirnames if not (base / d).is_symlink())
        for filename in sorted(filenames):
            item = base / filename
            if item.is_symlink():
                continue
            try:
                st = item.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = item.relative_to(root_path).as_posix()
            _scan_file_streaming(item, rel, needles, chunk_size=_chunk_size)


__all__ = [
    "MIN_SCAN_SECRET_LEN",
    "ScrubContext",
    "assert_sealed_artifact_clean",
    "scrub_body_bytes",
    "scrub_exchange_headers",
    "scrub_url",
    "synthesize_cookies_seed",
]
