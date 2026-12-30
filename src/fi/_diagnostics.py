from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit, urlunsplit

_SECRET_FIELD = re.compile(
    r"(?i)(authorization|cookie|password|passwd|secret|token|api[_-]?key|private[_-]?key|credential)"
)
_URL = re.compile(r'https?://[^\s<>"\\]+')
_FIELD = re.compile(
    r"""(?i)((?:["']?)[\w-]*(?:authorization|cookie|password|passwd|secret|token|api[_-]?key|private[_-]?key|credential)[\w-]*["']?\s*[:=]\s*)("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\r\n,;}]+)"""
)
_NON_SECRET_MODEL_NAME = re.compile(r"^(?:[A-Z0-9]+_)*MODEL(?:_NAME|_ID)?$")
_NON_SECRET_LLM_MODEL_NAME = re.compile(
    r"^(?:[A-Z0-9]+_)*(?:MODEL(?:_NAME|_ID|_FAMILY)?|LLM(?:_NAME|_ID|_MODEL|_FAMILY)?)$"
)
_NON_SECRET_HOST_NAME = re.compile(r"^(?:[A-Z0-9]+_)*HOST$")
_NON_SECRET_PORT_NAME = re.compile(r"^(?:[A-Z0-9]+_)*PORT$")
_NON_SECRET_BOOL_FLAG_NAME = re.compile(
    r"^(?:[A-Z0-9]+_)*(?:DEBUG|VERBOSE|RELOAD|HEADLESS|ENABLED|DISABLED|STRICT|STREAMING|TRACE|TRACING|TELEMETRY)$"
)
_NON_SECRET_LOG_LEVEL_NAME = re.compile(r"^(?:[A-Z0-9]+_)*LOG_LEVEL$")
_NON_SECRET_NUMERIC_TUNING_NAME = re.compile(
    r"^(?:[A-Z0-9]+_)*(?:TIMEOUT(?:_S|_SEC|_SECONDS|_MS)?|RETRIES|MAX_RETRIES|WORKERS|CONCURRENCY|MAX_TURNS|BATCH_SIZE|POOL_SIZE|TEMPERATURE)$"
)
_MODEL_SECRET_NAME_PARTS = re.compile(
    r"(?i)(?:^|_)(?:AUTH|KEY|TOKEN|SECRET|PASS|PASSWD|PASSPHRASE|PWD|CREDENTIAL|DSN|WEBHOOK|PRIVATE|CERT|COOKIE|SIGNING)(?:_|$)"
)
_NON_SECRET_BLOCKED_NAME_PARTS = re.compile(
    r"(?i)(?:^|_)(?:AUTH|KEY|TOKEN|SECRET|PASS|PASSWD|PASSPHRASE|PWD|CREDENTIAL|DSN|WEBHOOK|PRIVATE|CERT|COOKIE|SIGNING|PIN|OTP|CODE|SALT|BEARER|HEADER|SESSION|LICENSE|ACCOUNT|CLIENT)(?:_|$)"
)
_NON_SECRET_BLOCKED_SUBSTRINGS = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASS",
    "PWD",
    "AUTH",
    "CREDENTIAL",
    "DSN",
    "WEBHOOK",
    "COOKIE",
    "PRIVATE",
    "CERT",
    "SIGNING",
)
_LOCAL_BIND_HOSTS = frozenset({"0.0.0.0", "127.0.0.1", "localhost", "::", "::1"})
_PLAIN_BOOL_VALUES = frozenset({"true", "false", "yes", "no", "on", "off"})
_LOG_LEVEL_VALUES = frozenset(
    {"debug", "info", "warning", "warn", "error", "critical", "fatal", "trace", "notset", "off"}
)
_NUMERIC_TUNING_RE = re.compile(r"^[0-9]{1,6}(?:\.[0-9]{1,4})?$")
_PORT_RE = re.compile(r"^[1-9][0-9]{0,4}$")
_PLATFORM_RESERVED_PREFIXES = (
    "ALK_",
    "FI_",
    "FUTUREAGI_",
    "AGENTCC_",
    "SIMULATOR_",
    "E2B_",
    "HARNESS_",
)
_PLAIN_MODEL_ID = re.compile(r"^[A-Za-z][A-Za-z0-9._:/-]{0,127}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SECRET_VALUE_PREFIXES = (
    "sk-",
    "pk-",
    "rk-",
    "ak-",
    "ghp_",
    "gho_",
    "ghs_",
    "ghu_",
    "github_pat_",
    "glpat-",
    "xox",
    "akia",
    "aiza",
    "bearer",
)


def _is_plain_model_value(value: str) -> bool:
    if not _PLAIN_MODEL_ID.fullmatch(value):
        return False
    if "//" in value:
        return False
    if value.lower().startswith(_SECRET_VALUE_PREFIXES):
        return False
    if _UUID_RE.fullmatch(value):
        return False
    if any(
        len(piece) >= 16 and not piece.isdigit()
        for piece in re.split(r"[-_./:]", value)
    ):
        return False
    return bool(re.search(r"[A-Za-z]{2,}", value))


def is_non_secret_model_config(name: str, value: Any) -> bool:
    """Return True only when ``(name, value)`` is clearly a plain target model identifier.

    Fail-closed: only ``MODEL`` / ``*_MODEL`` / ``*_MODEL_NAME`` / ``*_MODEL_ID`` settings
    without secret name parts or reserved platform prefixes, whose value matches a strict
    model-ID allowlist (no whitespace, URLs, UUIDs, secret prefixes, or 16+ char non-numeric
    segments; contains at least two consecutive ASCII letters, so short bare IDs like ``o1``
    stay redacted by design).
    """
    if not isinstance(name, str) or not isinstance(value, str):
        return False
    if not (1 <= len(value) <= 128):
        return False
    upper = name.strip().upper()
    if (
        _SECRET_FIELD.search(upper)
        or _MODEL_SECRET_NAME_PARTS.search(upper)
        or upper.startswith(_PLATFORM_RESERVED_PREFIXES)
        or not _NON_SECRET_MODEL_NAME.fullmatch(upper)
    ):
        return False
    return _is_plain_model_value(value)


def is_non_secret_target_config(name: str, value: Any) -> bool:
    """Return True only when ``(name, value)`` is clearly non-secret target runtime config.

    Fail-closed: rejects any secret-like name part/substring or reserved platform prefix, and
    only permits strict allowlisted shapes (plain model/LLM identifiers, local loopback/wildcard
    bind hosts, TCP port numbers, plain booleans/log-levels, and bounded numeric tuning params).
    Private hostnames (e.g. ``HOST=api.example.com``), URLs, custom tags, PINs, and credentials
    stay redacted.
    """
    if not isinstance(name, str) or not isinstance(value, str):
        return False
    if not (1 <= len(value) <= 128):
        return False
    if value != value.strip() or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return False
    upper = name.strip().upper()
    if (
        not upper
        or _SECRET_FIELD.search(upper)
        or _NON_SECRET_BLOCKED_NAME_PARTS.search(upper)
        or any(part in upper for part in _NON_SECRET_BLOCKED_SUBSTRINGS)
        or upper.startswith(_PLATFORM_RESERVED_PREFIXES)
    ):
        return False
    lower = value.lower()
    if lower in _PLAIN_BOOL_VALUES:
        return True
    if _NON_SECRET_LLM_MODEL_NAME.fullmatch(upper):
        return _is_plain_model_value(value)
    if _NON_SECRET_HOST_NAME.fullmatch(upper):
        return lower in _LOCAL_BIND_HOSTS
    if _NON_SECRET_PORT_NAME.fullmatch(upper):
        return bool(_PORT_RE.fullmatch(value)) and 1 <= int(value) <= 65535
    if _NON_SECRET_BOOL_FLAG_NAME.fullmatch(upper):
        return value in {"0", "1"}
    if _NON_SECRET_LOG_LEVEL_NAME.fullmatch(upper):
        return lower in _LOG_LEVEL_VALUES
    if _NON_SECRET_NUMERIC_TUNING_NAME.fullmatch(upper):
        return bool(_NUMERIC_TUNING_RE.fullmatch(value))
    return False


def filter_diagnostic_redaction_values(
    values: Mapping[str, str] | None,
    *,
    purposes: Mapping[str, Any] | None = None,
    target_only: bool = False,
    extra_sensitive_check: Callable[[str], bool] | None = None,
) -> dict[str, str] | None:
    """Return a copy of ``values`` omitting safe ``target_provider`` non-secret config entries.

    Callers MUST supply either ``purposes`` (so only entries explicitly mapped to
    ``"target_provider"`` are eligible) or ``target_only=True`` when the mapping already
    holds exclusively ``target_provider`` values.
    """
    if values is None:
        return None
    if purposes is None and not target_only:
        raise ValueError(
            "filter_diagnostic_redaction_values requires purposes or target_only=True"
        )
    filtered: dict[str, str] = {}
    for key, value in values.items():
        if purposes is not None:
            purpose = purposes.get(key)
            if getattr(purpose, "value", purpose) != "target_provider":
                filtered[key] = value
                continue
        if extra_sensitive_check is not None and extra_sensitive_check(key):
            filtered[key] = value
            continue
        if is_non_secret_target_config(key, value):
            continue
        filtered[key] = value
    return filtered


def safe_endpoint(value: str) -> str:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parsed.port:
            host += f":{parsed.port}"
        return urlunsplit(
            (parsed.scheme, host, parsed.path, "<redacted>" if parsed.query else "", "")
        )
    except ValueError:
        return "<invalid endpoint>"


def sanitize_diagnostic(
    text: str, secrets: Mapping[str, str] | None, *, limit: int = 8192
) -> str:
    if secrets is None:
        return "<diagnostic omitted: credential context unavailable>"
    values: set[str] = set()

    def leaves(value):
        if isinstance(value, str) and value:
            values.add(value)
            values.update(line for line in value.splitlines() if line)
        elif isinstance(value, (int, float, bool)):
            values.add(json.dumps(value))
        elif isinstance(value, Mapping):
            for item in value.values():
                leaves(item)
        elif isinstance(value, list):
            for item in value:
                leaves(item)

    for value in secrets.values():
        leaves(value)
        bearer = re.fullmatch(r"(?i)(?:bearer|basic)\s+(\S+)", value)
        if bearer:
            values.add(bearer.group(1))
        try:
            leaves(json.loads(value))
        except (ValueError, TypeError, RecursionError):
            pass
    variants = set(values)
    if sum(map(len, values)) > 1024 * 1024:
        return "<diagnostic omitted: credential context exceeds safe limit>"
    for value in values:
        for ascii_only in (False, True):
            escaped = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
            variants.update(
                (escaped, json.dumps(escaped)[1:-1], escaped.replace("/", "\\/"))
            )
        variants.update((quote(value, safe=""), quote_plus(value)))
    for value in sorted(variants, key=len, reverse=True):
        text = text.replace(value, "<redacted>")
    text = _URL.sub(lambda match: safe_endpoint(match.group()), text)
    text = re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        "<redacted>",
        text,
        flags=re.DOTALL,
    )
    try:
        document = json.loads(text)
    except (ValueError, RecursionError):
        text = _FIELD.sub(lambda match: match.group(1) + '"<redacted>"', text)
    else:

        def scrub(value):
            if isinstance(value, dict):
                return {
                    key: "<redacted>" if _SECRET_FIELD.search(key) else scrub(item)
                    for key, item in value.items()
                }
            if isinstance(value, list):
                return [scrub(item) for item in value]
            if isinstance(value, str):
                return _FIELD.sub(lambda match: match.group(1) + '"<redacted>"', value)
            return value

        try:
            text = json.dumps(scrub(document), ensure_ascii=True)
        except RecursionError:
            return "<diagnostic omitted: nesting exceeds safe limit>"
    return text[:limit]
