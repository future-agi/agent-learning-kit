"""Deterministic secret & PII scrubbing and sealed-artifact byte scanning for URL-to-Gym.

Reuses ALK's existing masking primitives (``artifact_masking.mask_artifact``,
``artifact_masking.named_secret``, and ``visual_evidence._strip_url_secrets``) without
forking secret-shape scanners.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import html
import json
import math
import os
import re
import stat
import threading
import zlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import (
    parse_qsl,
    quote,
    quote_plus,
    unquote_to_bytes,
    urlencode,
    urlsplit,
    urlunsplit,
)

from ..artifact_masking import mask_artifact, named_secret
from ..outbound import ArtifactKind
from ..releases import ReleaseError
from ..visual_evidence import _strip_url_secrets

MIN_SCAN_SECRET_LEN = 4
MIN_INLINE_SECRET_LEN = 8
_GENERIC_SHORT_ROUTE_WORDS = frozenset(
    {"admin", "user", "test", "demo", "guest", "root", "staff", "login"}
)
_GENERIC_BOOL_FLAG_WORDS = frozenset({"true", "false", "null", "none"})
_GENERIC_COOKIE_WORDS = frozenset(
    {
        "true",
        "false",
        "dark",
        "light",
        "null",
        "none",
        "auto",
        "enabled",
        "disabled",
        "accepted",
        "declined",
        "essential",
        "necessary",
        "functional",
        "analytics",
        "standard",
        "default",
        "english",
    }
)
_PAGINATION_KEY_NAMES = frozenset(
    {
        "page_token",
        "next_page_token",
        "next_token",
        "continuation_token",
        "next_continuation_token",
        "client_token",
    }
)
_SENSITIVE_NUMERIC_KEYS = frozenset(
    {
        # Card / CVV / PCI fields
        "card_number",
        "cardnumber",
        "card_num",
        "cc_num",
        "ccnum",
        "cc_number",
        "credit_card",
        "pan",
        "primary_account_number",
        "cvv",
        "cvv2",
        "cvc",
        "cvc2",
        "cid",
        "security_code",
        "card_code",
        "card_security_code",
        "verification_value",
        # OTP / PIN / 2FA / MFA fields
        "otp",
        "otp_code",
        "one_time_code",
        "onetimecode",
        "one_time_password",
        "onetimepassword",
        "pin",
        "pin_code",
        "pincode",
        "passcode",
        "sms_code",
        "smscode",
        "two_factor_code",
        "twofactorcode",
        "2fa_code",
        "2_fa_code",
        "mfa",
        "mfa_code",
        "totp",
        "totp_code",
        "hotp",
        "verification_code",
        "auth_code",
        "login_code",
        "security_pin",
        # Tax ID / general credential fields
        "ssn",
        "social_security",
        "social_security_number",
        "secret",
        "token",
        "password",
        "passwd",
        "pwd",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "session_token",
        "auth_token",
    }
)
_SENSITIVE_NUMERIC_SUFFIXES = (
    "_cvv",
    "_cvc",
    "_cvv2",
    "_cvc2",
    "_pin",
    "_pin_code",
    "_otp",
    "_otp_code",
    "_one_time_code",
    "_one_time_password",
    "_sms_code",
    "_two_factor_code",
    "_2fa_code",
    "_mfa_code",
    "_totp",
    "_totp_code",
    "_ssn",
    "_secret",
    "_token",
    "_password",
    "_passwd",
    "_passcode",
    "_security_code",
    "_card_code",
    "_card_security_code",
    "_verification_code",
    "_verification_value",
    "_auth_code",
    "_login_code",
    "_card_number",
    "_cc_number",
    "_cc_num",
    "_primary_account_number",
    "_api_key",
)
_CAMEL_ACRONYM_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_KEY_SEP_RE = re.compile(r"[-\s]+")
_DEFAULT_SCAN_CHUNK_BYTES = 256 * 1024
_MAX_GZIP_SCAN_BYTES = 64 * 1024 * 1024
_GZIP_MAGIC = b"\x1f\x8b"

_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"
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
_HTML_AMP_RE = re.compile(r"&amp;", re.IGNORECASE)
_HTML_ENTITY_BYTES_RE = re.compile(
    rb"&(?:#(\d{1,7})|#[xX]([0-9a-fA-F]{1,6})|(amp|lt|gt|quot|apos));"
)
_JSON_ESCAPE_BYTES_RE = re.compile(rb"\\(?:u([0-9a-fA-F]{4})|(/|\"|\\))")
_HTML_NAMED_ENTITIES: dict[bytes, bytes] = {
    b"amp": b"&",
    b"lt": b"<",
    b"gt": b">",
    b"quot": b'"',
    b"apos": b"'",
}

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
        "code",
        "state",
        "oauth_token",
        "x-amz-signature",
        "x-amz-security-token",
        "x-amz-credential",
        "x-goog-signature",
        "x-goog-credential",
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
        "apikey",
        "x-auth-token",
        "x-access-token",
        "x-session-token",
        "x-session-id",
    }
)

_SENSITIVE_HEADER_NAME_RE = re.compile(
    r"(?:^|[-_])(token|session|secret|key|auth|signature|cookie|credential|apikey|api_key)(?:$|[-_])",
    re.IGNORECASE,
)

_SAFE_STANDARD_HEADERS = frozenset(
    {
        "accept",
        "accept-charset",
        "accept-encoding",
        "accept-language",
        "access-control-allow-credentials",
        "access-control-allow-headers",
        "access-control-allow-methods",
        "access-control-allow-origin",
        "access-control-expose-headers",
        "access-control-max-age",
        "access-control-request-headers",
        "access-control-request-method",
        "cache-control",
        "connection",
        "content-encoding",
        "content-language",
        "content-length",
        "content-security-policy",
        "content-type",
        "cross-origin-embedder-policy",
        "cross-origin-opener-policy",
        "cross-origin-resource-policy",
        "date",
        "etag",
        "expires",
        "host",
        "if-modified-since",
        "if-none-match",
        "last-modified",
        "origin",
        "pragma",
        "sec-ch-ua",
        "sec-ch-ua-mobile",
        "sec-ch-ua-platform",
        "sec-fetch-dest",
        "sec-fetch-mode",
        "sec-fetch-site",
        "sec-fetch-user",
        "sec-websocket-accept",
        "sec-websocket-extensions",
        "sec-websocket-key",
        "sec-websocket-protocol",
        "sec-websocket-version",
        "strict-transport-security",
        "transfer-encoding",
        "upgrade",
        "upgrade-insecure-requests",
        "user-agent",
        "vary",
        "x-content-type-options",
        "x-correlation-id",
        "x-frame-options",
        "x-powered-by",
        "x-request-id",
    }
)

_ALREADY_SCRUBBED_SECRET_RE = re.compile(r"^alk_sim_secret_([1-9]\d*)$")
_ALREADY_SCRUBBED_SESSION_RE = re.compile(r"^alk_sim_session_([1-9]\d*)$")
_ALREADY_SCRUBBED_CSRF_RE = re.compile(r"^alk_sim_csrf_([1-9]\d*)$")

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


def _is_generic_short_word(value: str) -> bool:
    """Return True for short (< 8 char) generic route/boolean words that would corrupt paths or JS."""
    lowered = value.strip().lower()
    return len(value) < MIN_INLINE_SECRET_LEN and (
        lowered in _GENERIC_SHORT_ROUTE_WORDS or lowered in _GENERIC_BOOL_FLAG_WORDS
    )


def _is_generic_bool_flag(value: str) -> bool:
    """Return True for generic boolean/null sentinel values (e.g. ``true``, ``false``, ``null``)."""
    return value.strip().lower() in _GENERIC_BOOL_FLAG_WORDS


def _is_generic_cookie_word(value: str) -> bool:
    """Return True for common preference/consent cookie flag values (e.g. ``true``, ``dark``)."""
    return value.strip().lower() in _GENERIC_COOKIE_WORDS


def _normalize_sensitive_key(key: str) -> str:
    """Normalize camelCase/PascalCase/kebab-case/snake_case keys to lower snake_case."""
    step1 = _CAMEL_ACRONYM_RE.sub(r"\1_\2", key.strip())
    step2 = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", step1)
    return _KEY_SEP_RE.sub("_", step2).lower()


def _is_sensitive_numeric_key(key: str) -> bool:
    """Return True when a JSON key names PCI/OTP/credential material (excluding pagination tokens)."""
    if not key:
        return False
    norm = _normalize_sensitive_key(key)
    if norm in _PAGINATION_KEY_NAMES:
        return False
    if norm in _SENSITIVE_NUMERIC_KEYS:
        return True
    return any(norm.endswith(suffix) for suffix in _SENSITIVE_NUMERIC_SUFFIXES)


def extract_credential_secret_values(
    auth_credential: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    """SSOT extraction of credential secret values shared by capture, compile, and runtime scanning.

    - Explicit secret fields (``password``, ``token``, ``api_key``, ``secret``, ``access_token``,
      ``refresh_token``, ``session_token``, ``bearer``, ``authorization``, and non-cookie
      ``headers``) are registered when length >= ``MIN_SCAN_SECRET_LEN`` (4) and not a generic
      boolean/null flag (``true``/``false``/``null``/``none``).
    - ``username`` is registered when length >= 4 EXCEPT short (< 8 char) generic route/flag words
      (e.g. ``admin``, ``user``, ``test``) so raw substring scrubbing never corrupts paths like
      ``/admin/panel``.
    - Cookie values (``cookies[].value``, ``cookie_header``, and ``headers["Cookie"]``) and
      ``local_storage`` values are ONLY registered for global inline body scrubbing when length
      >= ``MIN_INLINE_SECRET_LEN`` (8) AND not a generic preference/consent flag word (e.g.
      ``true``, ``dark``, ``accepted``, ``essential``), preventing preference cookies from
      corrupting HTML/JS bodies while ``Cookie:``/``Set-Cookie:`` HTTP headers remain
      unconditionally scrubbed by header scrubbing.
    """
    if not isinstance(auth_credential, Mapping):
        return ()
    out: list[str] = []

    def _add_secret(val: Any) -> None:
        if (
            isinstance(val, str)
            and len(val) >= MIN_SCAN_SECRET_LEN
            and not _is_generic_bool_flag(val)
        ):
            out.append(val)

    def _add_cookie_value(val: Any) -> None:
        if (
            isinstance(val, str)
            and len(val) >= MIN_INLINE_SECRET_LEN
            and not _is_generic_cookie_word(val)
        ):
            out.append(val)

    def _add_cookie_header(raw_header: Any) -> None:
        if not isinstance(raw_header, str):
            return
        for chunk in raw_header.split(";"):
            part = chunk.strip()
            if not part:
                continue
            if "=" in part:
                _cname, cval = part.split("=", 1)
                _add_cookie_value(cval.strip())
            else:
                _add_cookie_value(part)

    username = auth_credential.get("username")
    if (
        isinstance(username, str)
        and len(username) >= MIN_SCAN_SECRET_LEN
        and not _is_generic_short_word(username)
    ):
        out.append(username)

    for key in (
        "password",
        "token",
        "api_key",
        "secret",
        "access_token",
        "refresh_token",
        "session_token",
        "bearer",
        "authorization",
    ):
        _add_secret(auth_credential.get(key))

    cookies = auth_credential.get("cookies")
    if isinstance(cookies, Sequence) and not isinstance(cookies, (str, bytes)):
        for item in cookies:
            if isinstance(item, Mapping):
                _add_cookie_value(item.get("value"))

    _add_cookie_header(auth_credential.get("cookie_header"))

    local_storage = auth_credential.get("local_storage")
    if isinstance(local_storage, Mapping):
        for val in local_storage.values():
            _add_cookie_value(val)

    headers = auth_credential.get("headers")
    if isinstance(headers, Mapping):
        for hk, val in headers.items():
            if str(hk).strip().lower() == "cookie":
                _add_cookie_header(val)
            else:
                _add_secret(val)

    return tuple(dict.fromkeys(out))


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
    """Return encoded string representations of ``secret`` for inline scrubbing."""
    if not secret:
        return []
    forms: list[str] = [secret]

    def _add(val: str) -> None:
        if val and val not in forms:
            forms.append(val)

    q_strict = quote(secret, safe="")
    q_plus = quote_plus(secret)
    q_js_component = quote(secret, safe="-_.!~*'()")
    for variant in (q_strict, q_plus, q_js_component):
        _add(variant)
        lower_pct = _PERCENT_HEX_RE.sub(lambda m: m.group(0).lower(), variant)
        _add(lower_pct)

    html_escaped = html.escape(secret, quote=True)
    _add(html_escaped)
    if "&#x27;" in html_escaped:
        _add(html_escaped.replace("&#x27;", "&#39;"))

    if "/" in secret:
        _add(secret.replace("/", r"\/"))
    json_inner = json.dumps(secret, ensure_ascii=False)[1:-1]
    _add(json_inner)

    raw_bytes = secret.encode("utf-8")
    b64_std = base64.b64encode(raw_bytes).decode("ascii")
    b64_url = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    for b64_val in (b64_std, b64_url):
        _add(b64_val)
        unpadded = b64_val.rstrip("=")
        if len(unpadded) >= 6:
            _add(unpadded)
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
        self._vault_placeholders: dict[str, str] = {}
        self._session_map: dict[str, str] = {}
        self._csrf_map: dict[str, str] = {}
        self._email_map: dict[str, str] = {}
        self._phone_map: dict[str, str] = {}
        self._card_map: dict[str, str] = {}
        self._jwt_map: dict[str, str] = {}
        # Pre-assign deterministic placeholders for declared vault secrets and their encodings.
        # Short (< 8 char) generic route words (e.g. "admin") are skipped for inline substring
        # replacement so unrelated paths such as "/admin/panel" are never corrupted; non-generic
        # secrets of length >= MIN_SCAN_SECRET_LEN (e.g. "rhada77") are scrubbed inline everywhere.
        # Store needles and integer placeholder IDs in separate parallel lists so raw secrets
        # never share a container with their replacement tokens.
        raw_text_needles: list[str] = []
        raw_text_slot_ids: list[int] = []
        raw_binary_needles: list[bytes] = []
        raw_binary_slot_ids: list[int] = []
        for secret in self._secret_values:
            if _is_generic_short_word(secret):
                continue
            if _ALREADY_SCRUBBED_SECRET_RE.fullmatch(secret) is not None:
                continue
            slot_id = len(self._vault_placeholders) + 1
            self._vault_placeholders[secret] = f"alk_sim_secret_{slot_id}"
            for form in _secret_encoded_forms(secret):
                raw_text_needles.append(form)
                raw_text_slot_ids.append(slot_id)
                raw_binary_needles.append(form.encode("utf-8"))
                raw_binary_slot_ids.append(slot_id)
        # Longest first so encoded/longer forms match before shorter substrings.
        text_order = sorted(
            range(len(raw_text_needles)),
            key=lambda i: len(raw_text_needles[i]),
            reverse=True,
        )
        self._text_needles: list[str] = [raw_text_needles[i] for i in text_order]
        self._text_slot_ids: list[int] = [raw_text_slot_ids[i] for i in text_order]
        binary_order = sorted(
            range(len(raw_binary_needles)),
            key=lambda i: len(raw_binary_needles[i]),
            reverse=True,
        )
        self._binary_needles: list[bytes] = [
            raw_binary_needles[i] for i in binary_order
        ]
        self._binary_slot_ids: list[int] = [
            raw_binary_slot_ids[i] for i in binary_order
        ]

    @property
    def secret_values(self) -> tuple[str, ...]:
        return self._secret_values

    def redact_binary_payload(self, data: bytes) -> bytes:
        """Replace literal/encoded vault values inside binary payloads without touching unrelated bytes."""
        if not self._binary_needles or not data:
            return data
        out = data
        for idx, needle in enumerate(self._binary_needles):
            if needle in out:
                slot_id = self._binary_slot_ids[idx]
                out = out.replace(needle, f"alk_sim_secret_{slot_id}".encode("ascii"))
        return out

    def _vault_placeholder_unlocked(self, value: str) -> str:
        already = _ALREADY_SCRUBBED_SECRET_RE.fullmatch(value)
        if already is not None:
            return f"alk_sim_secret_{int(already.group(1))}"
        existing = self._vault_placeholders.get(value)
        if existing is not None:
            return existing
        idx = len(self._vault_placeholders) + 1
        placeholder = f"alk_sim_secret_{idx}"
        self._vault_placeholders[value] = placeholder
        return placeholder

    def _vault_placeholder(self, value: str) -> str:
        with self._lock:
            return self._vault_placeholder_unlocked(value)

    def secret_placeholder(self, value: str) -> str:
        with self._lock:
            return self._vault_placeholder_unlocked(value)

    def _session_placeholder_unlocked(self, value: str) -> str:
        if not value:
            return ""
        already = _ALREADY_SCRUBBED_SESSION_RE.fullmatch(value)
        if already is not None:
            return f"alk_sim_session_{int(already.group(1))}"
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
        if not value:
            return ""
        already = _ALREADY_SCRUBBED_CSRF_RE.fullmatch(value)
        if already is not None:
            return f"alk_sim_csrf_{int(already.group(1))}"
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
        if not self._text_needles or not text:
            return text
        out = text
        for idx, needle in enumerate(self._text_needles):
            if needle in out:
                slot_id = self._text_slot_ids[idx]
                out = out.replace(needle, f"alk_sim_secret_{slot_id}")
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
                if not node.startswith(("http://", "https://")) and (
                    _is_sensitive_numeric_key(key) or named_secret(key, node)
                ):
                    if _JWT_RE.fullmatch(node):
                        return self.jwt_placeholder(node)
                    stripped = node.strip()
                    if _CARD_CANDIDATE_RE.fullmatch(stripped):
                        with self._lock:
                            card = self._card_placeholder_unlocked(stripped)
                        if card != stripped:
                            return card
                    return self._vault_placeholder(node)
            return self.scrub_text(node)
        if isinstance(node, dict):
            return {
                self.scrub_text(str(k)): self.scrub_json_value(v, key=str(k))
                for k, v in node.items()
            }
        if isinstance(node, list):
            return [self.scrub_json_value(item, key=key) for item in node]
        if isinstance(node, (int, float)) and not isinstance(node, bool):
            is_int_value = isinstance(node, int) or (
                math.isfinite(node) and node.is_integer()
            )
            if is_int_value:
                digits = str(abs(int(node)))
                if 13 <= len(digits) <= 19 and _passes_luhn(digits):
                    with self._lock:
                        return self._card_placeholder_unlocked(digits)
            if key and (_is_sensitive_numeric_key(key) or named_secret(key, node)):
                canon = str(int(node)) if is_int_value else str(node)
                return self._vault_placeholder(canon)
            return node
        # Keep benign JSON numbers (int/float), booleans, and None untouched so IDs,
        # timestamps, and numeric metrics are never converted into strings.
        return node


def _scrub_query_string(query: str, ctx: ScrubContext) -> str:
    """Scrub a URL query string while preserving HTML-escaped ``&amp;`` separators."""
    if not query:
        return ""
    uses_html_amp = _HTML_AMP_RE.search(query) is not None
    raw_query = _HTML_AMP_RE.sub("&", query) if uses_html_amp else query
    pairs = parse_qsl(raw_query, keep_blank_values=True)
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
    if uses_html_amp:
        return new_query.replace("&", "&amp;")
    return new_query


def _scrub_fragment(fragment: str, ctx: ScrubContext) -> str:
    """Preserve benign URL fragments (e.g. ``#top``) while scrubbing secret/PII fragments."""
    if not fragment:
        return ""
    if "?" in fragment:
        frag_path, frag_query = fragment.split("?", 1)
        return (
            f"{ctx.scrub_text(frag_path, _scrub_inline_urls=False)}"
            f"?{_scrub_query_string(frag_query, ctx)}"
        )
    if "=" in fragment:
        raw_frag = _HTML_AMP_RE.sub("&", fragment)
        pairs = parse_qsl(raw_frag, keep_blank_values=True)
        has_sensitive = any(
            v
            and (
                _is_csrf_form_key(k.strip().lower())
                or k.strip().lower() in _SENSITIVE_QUERY_KEYS
                or named_secret(k, v)
            )
            for k, v in pairs
        )
        if has_sensitive:
            return _scrub_query_string(fragment, ctx)
    return ctx.scrub_text(fragment, _scrub_inline_urls=False)


def scrub_url(
    url: str,
    scrub_ctx: ScrubContext | None = None,
    *,
    strip_query: bool = False,
) -> str:
    """Scrub secrets from a URL, reusing ``visual_evidence._strip_url_secrets``.

    When ``strip_query=True``, delegates directly to ``_strip_url_secrets`` (removing
    userinfo, query, and fragment). When ``strip_query=False`` (default for captured
    exchanges), strips userinfo via ``_strip_url_secrets`` while keeping non-secret
    query parameters (including HTML-escaped ``&amp;`` separators) and benign
    fragments, and deterministically replacing secret values.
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
    new_query = _scrub_query_string(parts.query, ctx) if parts.query else ""
    new_fragment = _scrub_fragment(parts.fragment, ctx) if parts.fragment else ""
    return urlunsplit(
        (base_parts.scheme, base_parts.netloc, scrubbed_path, new_query, new_fragment)
    )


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
        elif lower not in _SAFE_STANDARD_HEADERS and (
            _SENSITIVE_HEADER_NAME_RE.search(lower) is not None
            or named_secret(lower, val.strip())
        ):
            cleaned[name] = ctx.session_placeholder(val.strip())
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
        return _redact_binary_payload(data, ctx)

    # Sniff binary payloads when content-type is absent or ambiguous.
    if b"\x00" in data[:4096]:
        return _redact_binary_payload(data, ctx)

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _redact_binary_payload(data, ctx)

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
                scrubbed_pairs.append((k, ctx._vault_placeholder(v)))
            else:
                scrubbed_pairs.append((ctx.scrub_text(k), ctx.scrub_text(v)))
        return urlencode(scrubbed_pairs, doseq=True).encode("utf-8")

    return ctx.scrub_text(text).encode("utf-8")


def _redact_binary_payload(data: bytes, ctx: ScrubContext) -> bytes:
    """Replace literal/encoded vault values inside binary payloads without touching unrelated bytes."""
    return ctx.redact_binary_payload(data)


def _b64_alignment_needles(raw_bytes: bytes) -> list[bytes]:
    """Return invariant base64 & urlsafe-base64 slices for all 3 byte alignment offsets (0, 1, 2).

    For a secret of length L embedded at byte offset `pad` (mod 3) inside a larger binary blob:
    - pad=0: prefix aligns on a 3-byte boundary; chars [0 : (8*L)//6] depend solely on `raw_bytes`.
    - pad=1: first 2 chars mix with the preceding byte; chars [2 : (8*(1+L))//6] depend solely on `raw_bytes`.
    - pad=2: first 3 chars mix with the preceding 2 bytes; chars [3 : (8*(2+L))//6] depend solely on `raw_bytes`.
    """
    n = len(raw_bytes)
    if n < MIN_SCAN_SECRET_LEN:
        return []
    out: list[bytes] = []
    for encoder in (base64.b64encode, base64.urlsafe_b64encode):
        for pad, drop in ((0, 0), (1, 2), (2, 3)):
            encoded = encoder(b"\x00" * pad + raw_bytes)
            end = (8 * (pad + n)) // 6
            piece = encoded[drop:end]
            if len(piece) >= MIN_SCAN_SECRET_LEN and piece not in out:
                out.append(piece)
    return out


def _build_scan_needles(
    secret_values: Sequence[str],
) -> tuple[tuple[bytes, ...], tuple[bytes, ...]]:
    """Build comprehensive UTF-8 byte needles and raw/case needles for every secret (len >= 4).

    Returns ``(all_needles, raw_case_needles)`` covering raw, case variants, URL percent-encoding
    (``quote``, ``quote_plus``, JS ``encodeURIComponent``/``encodeURI``, full percent-encoding in
    upper and lower hex), HTML decimal/hex/named entities, JSON ``\\uXXXX`` and ``\\/`` escapes,
    and standard + urlsafe base64 at all 3 byte alignment offsets (0, 1, 2).
    """
    needles: list[bytes] = []
    seen: set[bytes] = set()
    raw_needles: list[bytes] = []
    raw_seen: set[bytes] = set()

    def _add(b: bytes) -> None:
        if len(b) >= MIN_SCAN_SECRET_LEN and b not in seen:
            seen.add(b)
            needles.append(b)

    def _add_str(s: str) -> None:
        if s:
            _add(s.encode("utf-8"))

    def _add_raw(s: str) -> None:
        b = s.encode("utf-8")
        if len(b) >= MIN_SCAN_SECRET_LEN and b not in raw_seen:
            raw_seen.add(b)
            raw_needles.append(b)
        _add(b)

    for raw in secret_values:
        if not isinstance(raw, str) or len(raw) < MIN_SCAN_SECRET_LEN:
            continue
        case_variants: list[str] = [raw]
        for cv in (raw.upper(), raw.lower()):
            if cv and cv not in case_variants:
                case_variants.append(cv)

        for idx, variant in enumerate(case_variants):
            _add_raw(variant)
            vb = variant.encode("utf-8")

            # Standard inline encoded forms (quote, quote_plus, encodeURIComponent, %xx, b64, html.escape, JSON).
            for form in _secret_encoded_forms(variant):
                _add_str(form)

            # JS encodeURI and full byte-by-byte percent encoding (upper and lower hex).
            q_uri = quote(variant, safe=";/?:@&=+$,#-_.!~*'()")
            _add_str(q_uri)
            _add_str(_PERCENT_HEX_RE.sub(lambda m: m.group(0).lower(), q_uri))
            _add_str("".join(f"%{byte:02X}" for byte in vb))
            _add_str("".join(f"%{byte:02x}" for byte in vb))

            # HTML decimal and hex entity encodings (lower and upper hex).
            _add_str("".join(f"&#{ord(ch)};" for ch in variant))
            _add_str("".join(f"&#x{ord(ch):x};" for ch in variant))
            _add_str("".join(f"&#x{ord(ch):X};" for ch in variant))
            _add_str("".join(f"&#X{ord(ch):X};" for ch in variant))

            # JSON unicode (\uXXXX lower & upper) and escaped slash (\/) variants.
            if "/" in variant:
                _add_str(variant.replace("/", r"\/"))
            _add_str("".join(f"\\u{ord(ch):04x}" for ch in variant))
            _add_str("".join(f"\\u{ord(ch):04X}" for ch in variant))

            # Base64 & urlsafe base64 at all 3 byte alignment offsets (0, 1, 2).
            if idx == 0 or len(vb) >= 6:
                for b64_piece in _b64_alignment_needles(vb):
                    _add(b64_piece)

    return tuple(needles), tuple(raw_needles)


def _decode_html_entities_bytes(window: bytes) -> bytes:
    """Decode ASCII decimal/hex/named HTML entities inside ``window`` for leak detection."""

    def _repl(match: re.Match[bytes]) -> bytes:
        dec_digits, hex_digits, named = match.group(1), match.group(2), match.group(3)
        if named is not None:
            return _HTML_NAMED_ENTITIES.get(named, match.group(0))
        try:
            cp = int(dec_digits, 10) if dec_digits is not None else int(hex_digits, 16)
        except ValueError:
            return match.group(0)
        if 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
            return chr(cp).encode("utf-8")
        return match.group(0)

    return _HTML_ENTITY_BYTES_RE.sub(_repl, window)


def _decode_json_escapes_bytes(window: bytes) -> bytes:
    """Decode JSON ``\\uXXXX``, ``\\/``, ``\\"``, and ``\\\\`` escapes inside ``window``."""

    def _repl(match: re.Match[bytes]) -> bytes:
        hex_digits, simple = match.group(1), match.group(2)
        if simple is not None:
            return simple
        try:
            cp = int(hex_digits, 16)
        except ValueError:
            return match.group(0)
        if 0 <= cp <= 0xFFFF and not (0xD800 <= cp <= 0xDFFF):
            return chr(cp).encode("utf-8")
        return match.group(0)

    return _JSON_ESCAPE_BYTES_RE.sub(_repl, window)


def _check_window_for_needles(
    window: bytes,
    rel_path: str,
    needles: tuple[bytes, ...],
    raw_needles: tuple[bytes, ...],
    *,
    is_path_name: bool = False,
) -> None:
    detail = (
        "secret leak detected in sealed artifact path name"
        if is_path_name
        else f"secret leak detected in {rel_path}"
    )
    for needle in needles:
        if needle in window:
            raise ReleaseError("url_gym_secret_leak", detail)
    if not raw_needles:
        return
    if b"&" in window:
        decoded_html = _decode_html_entities_bytes(window)
        if decoded_html != window:
            for rn in raw_needles:
                if rn in decoded_html:
                    raise ReleaseError("url_gym_secret_leak", detail)
    if b"\\" in window:
        decoded_json = _decode_json_escapes_bytes(window)
        if decoded_json != window:
            for rn in raw_needles:
                if rn in decoded_json:
                    raise ReleaseError("url_gym_secret_leak", detail)
    if b"%" in window:
        decoded_pct = unquote_to_bytes(window)
        if decoded_pct != window:
            for rn in raw_needles:
                if rn in decoded_pct:
                    raise ReleaseError("url_gym_secret_leak", detail)
            if b"+" in decoded_pct:
                decoded_plus = decoded_pct.replace(b"+", b" ")
                for rn in raw_needles:
                    if rn in decoded_plus:
                        raise ReleaseError("url_gym_secret_leak", detail)


def _scan_stream(
    read_fn: Callable[[int], bytes],
    rel_path: str,
    needles: tuple[bytes, ...],
    raw_needles: tuple[bytes, ...],
    *,
    chunk_size: int,
    max_bytes: int | None = None,
) -> int:
    max_needle_len = max(len(n) for n in needles)
    overlap = max(0, max_needle_len - 1)
    effective_chunk = max(chunk_size, max_needle_len)
    tail = b""
    total_read = 0
    while True:
        to_read = effective_chunk
        if max_bytes is not None:
            remaining = max_bytes - total_read
            if remaining <= 0:
                probe = read_fn(1)
                if probe:
                    raise ReleaseError(
                        "url_gym_secret_leak",
                        f"gzip decompression cap exceeded while scanning {rel_path}",
                    )
                break
            to_read = min(to_read, remaining + 1)
        chunk = read_fn(to_read)
        if not chunk:
            break
        total_read += len(chunk)
        if max_bytes is not None and total_read > max_bytes:
            raise ReleaseError(
                "url_gym_secret_leak",
                f"gzip decompression cap exceeded while scanning {rel_path}",
            )
        window = tail + chunk
        _check_window_for_needles(window, rel_path, needles, raw_needles)
        if overlap > 0:
            tail = window[-overlap:]
    return total_read


def _scan_file_streaming(
    path: Path,
    rel_path: str,
    needles: tuple[bytes, ...],
    raw_needles: tuple[bytes, ...],
    *,
    chunk_size: int,
) -> None:
    is_gz_ext = rel_path.lower().endswith(".gz")
    try:
        with path.open("rb") as handle:
            head = handle.read(2)
            handle.seek(0)
            _scan_stream(
                handle.read,
                rel_path,
                needles,
                raw_needles,
                chunk_size=chunk_size,
            )
            if is_gz_ext or head == _GZIP_MAGIC:
                handle.seek(0)
                produced_any = False
                try:
                    with gzip.GzipFile(fileobj=handle, mode="rb") as gz_handle:
                        def _gz_read(size: int) -> bytes:
                            nonlocal produced_any
                            data = gz_handle.read(size)
                            if data:
                                produced_any = True
                            return data

                        _scan_stream(
                            _gz_read,
                            rel_path,
                            needles,
                            raw_needles,
                            chunk_size=chunk_size,
                            max_bytes=_MAX_GZIP_SCAN_BYTES,
                        )
                except ReleaseError:
                    raise
                except (gzip.BadGzipFile, zlib.error, EOFError, OSError) as exc:
                    if is_gz_ext or produced_any:
                        raise ReleaseError(
                            "url_gym_secret_leak",
                            f"failed to scan gzip stream in {rel_path}: {exc}",
                        ) from exc
    except ReleaseError:
        raise
    except OSError as exc:
        raise ReleaseError(
            "url_gym_secret_leak",
            f"failed to read sealed artifact {rel_path}: {exc}",
        ) from exc


def assert_sealed_artifact_clean(
    root: Path,
    secret_values: tuple[str, ...] | Sequence[str],
    *,
    _chunk_size: int = _DEFAULT_SCAN_CHUNK_BYTES,
) -> None:
    """Fail-closed scan of ``root`` for plain, URL, HTML, JSON, base64 (offsets 0/1/2), and gzip secrets.

    Raises ``ReleaseError("url_gym_secret_leak", ...)`` without echoing the secret value on:
    - missing, inaccessible, or non-file/non-directory ``root``;
    - any symlink or non-regular file under ``root``;
    - any I/O error during traversal, ``lstat``, or file reading;
    - any secret match in relative file/directory names, file contents, or gzip streams.
    """
    root_path = Path(root)
    if root_path.is_symlink():
        raise ReleaseError(
            "url_gym_secret_leak",
            f"symlink forbidden in sealed artifact: {root_path.name}",
        )
    try:
        root_st = root_path.lstat()
    except OSError as exc:
        raise ReleaseError(
            "url_gym_secret_leak",
            f"sealed artifact root does not exist or is inaccessible: {root_path}",
        ) from exc

    if stat.S_ISLNK(root_st.st_mode):
        raise ReleaseError(
            "url_gym_secret_leak",
            f"symlink forbidden in sealed artifact: {root_path.name}",
        )
    if not (stat.S_ISDIR(root_st.st_mode) or stat.S_ISREG(root_st.st_mode)):
        raise ReleaseError(
            "url_gym_secret_leak",
            f"sealed artifact root must be a regular file or directory: {root_path}",
        )

    needles, raw_needles = _build_scan_needles(secret_values)

    if stat.S_ISREG(root_st.st_mode):
        if needles:
            _check_window_for_needles(
                root_path.name.encode("utf-8"),
                root_path.name,
                needles,
                raw_needles,
                is_path_name=True,
            )
            _scan_file_streaming(
                root_path,
                root_path.name,
                needles,
                raw_needles,
                chunk_size=_chunk_size,
            )
        return

    def _on_walk_error(exc: OSError) -> None:
        raise ReleaseError(
            "url_gym_secret_leak",
            f"failed to traverse sealed artifact: {exc}",
        ) from exc

    for dirpath, dirnames, filenames in os.walk(
        root_path, followlinks=False, onerror=_on_walk_error
    ):
        base = Path(dirpath)
        dirnames[:] = sorted(dirnames)
        for dirname in dirnames:
            dir_item = base / dirname
            rel_dir = dir_item.relative_to(root_path).as_posix()
            try:
                st = dir_item.lstat()
            except OSError as exc:
                raise ReleaseError(
                    "url_gym_secret_leak",
                    f"failed to stat sealed artifact entry {rel_dir}: {exc}",
                ) from exc
            if stat.S_ISLNK(st.st_mode):
                raise ReleaseError(
                    "url_gym_secret_leak",
                    f"symlink forbidden in sealed artifact: {rel_dir}",
                )
            if needles:
                _check_window_for_needles(
                    rel_dir.encode("utf-8"),
                    rel_dir,
                    needles,
                    raw_needles,
                    is_path_name=True,
                )

        for filename in sorted(filenames):
            item = base / filename
            rel = item.relative_to(root_path).as_posix()
            try:
                st = item.lstat()
            except OSError as exc:
                raise ReleaseError(
                    "url_gym_secret_leak",
                    f"failed to stat sealed artifact entry {rel}: {exc}",
                ) from exc
            if stat.S_ISLNK(st.st_mode):
                raise ReleaseError(
                    "url_gym_secret_leak",
                    f"symlink forbidden in sealed artifact: {rel}",
                )
            if not stat.S_ISREG(st.st_mode):
                raise ReleaseError(
                    "url_gym_secret_leak",
                    f"non-regular file forbidden in sealed artifact: {rel}",
                )
            if needles:
                _check_window_for_needles(
                    rel.encode("utf-8"),
                    rel,
                    needles,
                    raw_needles,
                    is_path_name=True,
                )
                _scan_file_streaming(
                    item,
                    rel,
                    needles,
                    raw_needles,
                    chunk_size=_chunk_size,
                )


__all__ = [
    "MIN_INLINE_SECRET_LEN",
    "MIN_SCAN_SECRET_LEN",
    "ScrubContext",
    "assert_sealed_artifact_clean",
    "extract_credential_secret_values",
    "scrub_body_bytes",
    "scrub_exchange_headers",
    "scrub_url",
    "synthesize_cookies_seed",
]
