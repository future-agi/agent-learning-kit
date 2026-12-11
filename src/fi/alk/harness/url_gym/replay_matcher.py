"""Pure deterministic request matcher for sealed offline replay archives.

Implements the canonicalization rules, four-tier matching ladder, Vary-header
disambiguation, sequential cursor consumption, and ``strict_offline`` miss
policy specified for URL-to-Gym replay runtime.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from types import MappingProxyType
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit

DEFAULT_VOLATILE_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "_",
        "_t",
        "cachebuster",
        "cb",
        "correlation_id",
        "fbclid",
        "gclid",
        "msclkid",
        "nonce",
        "request_id",
        "timestamp",
        "ts",
    }
)
DEFAULT_VOLATILE_QUERY_PATTERNS: tuple[str, ...] = ("utm_*",)

DEFAULT_VOLATILE_GRAPHQL_VAR_KEYS: frozenset[str] = frozenset(
    {"clientMutationId", "requestId", "timestamp"}
)

DEFAULT_CSRF_FORM_FIELDS: frozenset[str] = frozenset(
    {
        "__RequestVerificationToken",
        "_csrf",
        "authenticity_token",
        "csrfmiddlewaretoken",
    }
)

STATIC_ASSET_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".css",
        ".eot",
        ".gif",
        ".ico",
        ".jpeg",
        ".jpg",
        ".js",
        ".map",
        ".mjs",
        ".otf",
        ".png",
        ".svg",
        ".ttf",
        ".webp",
        ".woff",
        ".woff2",
    }
)

DEFAULT_TELEMETRY_HOST_PATTERNS: tuple[str, ...] = (
    "*.doubleclick.net",
    "*.google-analytics.com",
    "*.googletagmanager.com",
    "*.hotjar.com",
    "*.mixpanel.com",
    "*.segment.com",
    "*.segment.io",
    "*.sentry.io",
    "analytics.*",
    "google-analytics.com",
    "sentry.io",
    "telemetry.*",
    "www.google-analytics.com",
)

DEFAULT_TELEMETRY_PATH_PATTERNS: tuple[str, ...] = (
    "/__utm.gif",
    "/analytics",
    "/analytics/*",
    "/beacon",
    "/beacon/*",
    "/collect",
    "/collect/*",
    "/g/collect",
    "/j/collect",
    "/metrics",
    "/metrics/*",
    "/pixel",
    "/pixel/*",
    "/rum",
    "/rum/*",
    "/telemetry",
    "/telemetry/*",
)

REPLAY_MISS_BODY = b'{"error":"replay_miss"}'
TIER_EXACT = 1
TIER_RULE = 2
TIER_SPA_SHELL = 3
TIER_NEAREST_NEIGHBOR = 4
OFFLINE_NOT_FOUND_HTML = (
    b'<!doctype html><html><head><meta charset="utf-8">'
    b"<title>Not available offline</title></head>"
    b"<body><h1>Not available offline</h1>"
    b"<p>This page was not captured in the offline replay archive.</p>"
    b"</body></html>"
)

_EMPTY_MAPPING: Mapping[str, str] = MappingProxyType({})
_GRAPHQL_PUNCTUATORS = frozenset("!$&():=@[]{|}")
_GRAPHQL_GET_KEYS = frozenset({"query", "operationName", "variables", "extensions"})
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_NON_VARY_HEADERS = frozenset(
    {"*", "accept-encoding", "cookie", "authorization", "user-agent"}
)


@dataclass(frozen=True)
class CanonicalKey:
    """Canonical 5-tuple identifying a normalized HTTP request."""

    method: str
    origin: str
    path: str
    query_canon: str
    body_sig: str

    def as_tuple(self) -> tuple[str, str, str, str, str]:
        return (
            self.method,
            self.origin,
            self.path,
            self.query_canon,
            self.body_sig,
        )

    def as_string(self) -> str:
        return "|".join(self.as_tuple())


@dataclass(frozen=True)
class EmptyResultStub:
    """Configured deterministic stub response for missed endpoints."""

    path_glob: str
    body: bytes
    origin: str | None = None
    method: str | None = None
    status: int = 200
    content_type: str = "application/json"


@dataclass(frozen=True)
class ReplayRules:
    """Per-archive replay canonicalization and fallback rules."""

    volatile_params: frozenset[str] = frozenset()
    volatile_json_paths: tuple[str, ...] = ()
    wildcard_volatile_json_paths: tuple[str, ...] = ()
    token_sort_params: frozenset[str] = frozenset()
    fold_trailing_slash: bool = False
    nn_endpoints: tuple[str, ...] = ()
    enable_nn: bool = False
    nn_threshold: float = 0.8
    empty_result_stubs: tuple[EmptyResultStub, ...] = ()
    vary_headers: tuple[str, ...] = ()
    telemetry_hosts: tuple[str, ...] = ()
    telemetry_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReplayRequest:
    """Normalized incoming HTTP request passed into the replay matcher."""

    method: str
    origin: str
    path: str
    query: str | Sequence[tuple[str, str]] | Mapping[str, str | Sequence[str]] = ""
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAPPING)


@dataclass(frozen=True)
class ReplayEntry:
    """One recorded exchange row indexed for offline replay."""

    id: int
    method: str
    origin: str
    path: str
    query_canon: str
    body_sig: str
    rule_key: str = ""
    seq: int = 0
    status: int = 200
    headers: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAPPING)
    req_headers: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAPPING)
    mime: str = ""
    raw_query: str = ""
    blob_ref: str | int | None = None


@dataclass(frozen=True)
class ReplayHit:
    """Successful match from Tiers 1 through 4."""

    exchange: ReplayEntry
    tier: int
    canonical_key: CanonicalKey
    cursor_index: int = 0
    similarity: float | None = None


@dataclass(frozen=True)
class ReplayStub:
    """Deterministic offline stub (telemetry 204, static 404, empty stub, HTML 404)."""

    status: int
    body: bytes
    content_type: str
    kind: str
    tier_reached: int
    canonical_key: CanonicalKey
    headers: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAPPING)


@dataclass(frozen=True)
class ReplayMiss:
    """Explicit strict-offline miss when no tier or stub matched."""

    canonical_key: CanonicalKey
    tier_reached: int = 4
    status: int = 404
    body: bytes = REPLAY_MISS_BODY
    content_type: str = "application/json"
    kind: str = "replay_miss"


MatchResult = ReplayHit | ReplayStub | ReplayMiss


class ReplayStore(Protocol):
    """Read-only lookup interface implemented by ``ReplayArchive`` and test stores."""

    @property
    def rules(self) -> ReplayRules: ...

    def lookup_exact(self, key: CanonicalKey) -> Sequence[ReplayEntry]: ...

    def lookup_rule_key(
        self,
        method: str,
        origin: str,
        path: str,
        rule_key: str,
    ) -> Sequence[ReplayEntry]: ...

    def lookup_spa_shell(self, origin: str, path: str) -> ReplayEntry | None: ...

    def lookup_nn_candidates(
        self,
        method: str,
        origin: str,
        path: str,
        body_sig: str,
    ) -> Sequence[ReplayEntry]: ...

    def lookup_not_found_page(self, origin: str) -> bytes | None: ...


def normalize_origin(origin: str) -> str:
    """Normalize an origin or host to lowercase with default port stripped."""
    text = origin.strip().lower()
    scheme = ""
    if "://" in text:
        parsed = urlsplit(text)
        scheme = parsed.scheme
        host_port = parsed.netloc
    else:
        host_port = text

    if ":" in host_port and not host_port.endswith("]"):
        host, port_str = host_port.rsplit(":", 1)
        if port_str.isdigit():
            port = int(port_str)
            if (
                (scheme == "http" and port == 80)
                or (scheme == "https" and port == 443)
                or (not scheme and port in (80, 443))
            ):
                return host
    return host_port


def normalize_path(path: str, *, fold_trailing_slash: bool = False) -> str:
    """Normalize a request path; trailing slash is folded only when enabled."""
    if not path:
        return "/"
    if not path.startswith("/"):
        path = "/" + path
    if fold_trailing_slash and len(path) > 1 and path.endswith("/"):
        return path.rstrip("/") or "/"
    return path


def _lower_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {str(k).strip().lower(): str(v).strip() for k, v in headers.items()}


def _to_query_pairs(
    query: str | Sequence[tuple[str, str]] | Mapping[str, str | Sequence[str]] | None,
) -> list[tuple[str, str]]:
    if not query:
        return []
    if isinstance(query, str):
        raw = query[1:] if query.startswith("?") else query
        return parse_qsl(raw, keep_blank_values=True)
    if isinstance(query, Mapping):
        pairs: list[tuple[str, str]] = []
        for k, v in query.items():
            if isinstance(v, str):
                pairs.append((str(k), v))
            else:
                for item in v:
                    pairs.append((str(k), str(item)))
        return pairs
    return [(str(k), str(v)) for k, v in query]


def _is_volatile_query_param(
    name: str,
    extra_volatile: Iterable[str],
) -> bool:
    lowered = name.lower()
    if lowered in DEFAULT_VOLATILE_QUERY_PARAMS:
        return True
    for pattern in DEFAULT_VOLATILE_QUERY_PATTERNS:
        if fnmatchcase(lowered, pattern):
            return True
    for extra in extra_volatile:
        pat = extra.lower()
        if "*" in pat or "?" in pat:
            if fnmatchcase(lowered, pat):
                return True
        elif lowered == pat:
            return True
    return False


def canonicalize_query(
    query: str | Sequence[tuple[str, str]] | Mapping[str, str | Sequence[str]] | None,
    *,
    extra_volatile: Iterable[str] = (),
    token_sort_params: Iterable[str] = (),
    exclude_keys: frozenset[str] = frozenset(),
) -> str:
    """Strip volatile query parameters, optionally token-sort values, and sort pairs."""
    pairs = _to_query_pairs(query)
    if not pairs:
        return ""
    sort_set = {p.lower() for p in token_sort_params}
    cleaned: list[tuple[str, str]] = []
    for k, v in pairs:
        if k in exclude_keys:
            continue
        if _is_volatile_query_param(k, extra_volatile):
            continue
        if k.lower() in sort_set:
            v = " ".join(sorted(v.lower().split()))
        cleaned.append((k, v))
    cleaned.sort(key=lambda item: (item[0], item[1]))
    return urlencode(cleaned, doseq=False)


def normalize_graphql_query(source: str) -> str:
    """Strip comments and normalize insignificant whitespace outside GraphQL strings."""
    tokens: list[tuple[str, str]] = []
    n = len(source)
    i = 0

    while i < n:
        ch = source[i]
        # Whitespace and insignificant commas
        if ch in " \t\r\n,\ufeff":
            i += 1
            continue
        # Line comment
        if ch == "#":
            while i < n and source[i] not in "\r\n":
                i += 1
            continue
        # Block string """..."""
        if source[i : i + 3] == '"""':
            start = i
            i += 3
            while i < n:
                if source[i : i + 4] == '\\"""':
                    i += 4
                    continue
                if source[i : i + 3] == '"""':
                    i += 3
                    break
                i += 1
            tokens.append(("str", source[start:i]))
            continue
        # Regular string "..."
        if ch == '"':
            start = i
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                    continue
                if source[i] == '"':
                    i += 1
                    break
                i += 1
            tokens.append(("str", source[start:i]))
            continue
        # Spread operator ...
        if source[i : i + 3] == "...":
            tokens.append(("punc", "..."))
            i += 3
            continue
        # Single-character punctuators
        if ch in _GRAPHQL_PUNCTUATORS:
            tokens.append(("punc", ch))
            i += 1
            continue
        # Name / Number / Keyword
        start = i
        while (
            i < n
            and source[i] not in ' \t\r\n,\ufeff#"'
            and source[i] not in _GRAPHQL_PUNCTUATORS
            and source[i : i + 3] != "..."
        ):
            i += 1
        tokens.append(("word", source[start:i]))

    out: list[str] = []
    prev_kind = ""
    for kind, text in tokens:
        if prev_kind == "word" and kind == "word":
            out.append(" ")
        out.append(text)
        prev_kind = kind
    return "".join(out)


def _match_json_path_pattern(
    current_path: tuple[str, ...],
    pattern_parts: tuple[str, ...],
) -> bool:
    if len(current_path) != len(pattern_parts):
        return False
    for cur, pat in zip(current_path, pattern_parts, strict=True):
        if pat == "*":
            continue
        if pat == "[*]":
            if not (cur.startswith("[") and cur.endswith("]")):
                return False
            continue
        if cur != pat:
            return False
    return True


def _compile_json_path_rules(
    paths: Iterable[str],
) -> tuple[frozenset[str], tuple[tuple[str, ...], ...], tuple[str, ...]]:
    bare_keys: set[str] = set()
    anchored: list[tuple[str, ...]] = []
    suffix_wildcards: list[str] = []
    for raw in paths:
        spec = raw.strip()
        if not spec:
            continue
        if spec.startswith("$."):
            normalized = spec[2:].replace("[*]", ".[*]")
            parts = tuple(p for p in normalized.split(".") if p)
            if parts:
                anchored.append(("$",) + parts)
        elif spec.startswith("*."):
            suffix_wildcards.append(spec[2:])
        elif "." not in spec and "[" not in spec and "*" not in spec:
            bare_keys.add(spec)
        else:
            normalized = spec.replace("[*]", ".[*]")
            parts = tuple(p for p in normalized.split(".") if p)
            if parts:
                anchored.append(("$",) + parts)
    return frozenset(bare_keys), tuple(anchored), tuple(suffix_wildcards)


def _strip_json_volatile(
    obj: Any,
    bare_keys: frozenset[str],
    anchored_patterns: tuple[tuple[str, ...], ...],
    suffix_wildcards: tuple[str, ...],
    current_path: tuple[str, ...] = ("$",),
) -> Any:
    if isinstance(obj, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if key_str in bare_keys:
                continue
            child_path = current_path + (key_str,)
            if any(
                _match_json_path_pattern(child_path, pat) for pat in anchored_patterns
            ):
                continue
            if suffix_wildcards:
                dotted = ".".join(child_path[1:])
                if any(
                    dotted == suf or dotted.endswith("." + suf)
                    for suf in suffix_wildcards
                ):
                    continue
            cleaned[key_str] = _strip_json_volatile(
                v,
                bare_keys,
                anchored_patterns,
                suffix_wildcards,
                child_path,
            )
        return cleaned
    if isinstance(obj, list):
        return [
            _strip_json_volatile(
                item,
                bare_keys,
                anchored_patterns,
                suffix_wildcards,
                current_path + (f"[{idx}]",),
            )
            for idx, item in enumerate(obj)
        ]
    return obj


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _extract_apq_hash(extensions: Any) -> str | None:
    if not isinstance(extensions, Mapping):
        return None
    pq = extensions.get("persistedQuery")
    if not isinstance(pq, Mapping):
        return None
    digest = pq.get("sha256Hash")
    if isinstance(digest, str) and digest.strip():
        return digest.strip().lower()
    return None


def _graphql_signature(
    *,
    query_text: str | None,
    operation_name: str | None,
    variables: Any,
    extensions: Any,
    volatile_json_paths: Iterable[str],
) -> str:
    apq_hash = _extract_apq_hash(extensions)
    if apq_hash is not None:
        query_id = f"apq:{apq_hash}"
    elif isinstance(query_text, str) and query_text.strip():
        normalized = normalize_graphql_query(query_text)
        query_id = f"q:{_sha256_hex(normalized.encode('utf-8'))}"
    else:
        query_id = "q:"

    all_paths = list(DEFAULT_VOLATILE_GRAPHQL_VAR_KEYS) + list(volatile_json_paths)
    bare_keys, anchored, suffixes = _compile_json_path_rules(all_paths)
    cleaned_vars = _strip_json_volatile(
        variables if variables is not None else {},
        bare_keys,
        anchored,
        suffixes,
    )
    payload = {
        "op": operation_name or "",
        "qid": query_id,
        "vars": cleaned_vars,
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return f"gql:{_sha256_hex(encoded)}"


def _detect_graphql_get(
    method: str,
    pairs: Sequence[tuple[str, str]],
) -> dict[str, Any] | None:
    if method != "GET" or not pairs:
        return None
    by_key: dict[str, str] = {}
    for k, v in pairs:
        by_key.setdefault(k, v)

    raw_query = by_key.get("query")
    raw_ext = by_key.get("extensions")
    parsed_ext: Any = None
    if raw_ext:
        try:
            parsed_ext = json.loads(raw_ext)
        except ValueError:
            parsed_ext = None

    has_apq = _extract_apq_hash(parsed_ext) is not None
    looks_like_gql_query = False
    if raw_query is not None:
        stripped = raw_query.lstrip()
        if (
            stripped.startswith(("{", "query", "mutation", "subscription", "#"))
            or "operationName" in by_key
            or has_apq
        ):
            looks_like_gql_query = True

    if not looks_like_gql_query and not has_apq:
        return None

    raw_vars = by_key.get("variables")
    parsed_vars: Any = {}
    if raw_vars:
        try:
            parsed_vars = json.loads(raw_vars)
        except ValueError:
            parsed_vars = raw_vars

    return {
        "query": raw_query,
        "operationName": by_key.get("operationName"),
        "variables": parsed_vars,
        "extensions": parsed_ext,
    }


def compute_body_sig(
    body: bytes,
    *,
    content_type: str = "",
    method: str = "",
    query: str | Sequence[tuple[str, str]] | Mapping[str, str | Sequence[str]] = "",
    volatile_json_paths: Iterable[str] = (),
    extra_volatile_form_fields: Iterable[str] = (),
) -> tuple[str, bool]:
    """Compute canonical ``body_sig`` and whether a GraphQL GET query was folded.

    Returns ``(body_sig, folded_graphql_get)``.
    """
    norm_method = method.strip().upper()
    ct_base = content_type.split(";", 1)[0].strip().lower()

    if not body:
        gql_get = _detect_graphql_get(norm_method, _to_query_pairs(query))
        if gql_get is not None:
            sig = _graphql_signature(
                query_text=gql_get["query"],
                operation_name=gql_get["operationName"],
                variables=gql_get["variables"],
                extensions=gql_get["extensions"],
                volatile_json_paths=volatile_json_paths,
            )
            return sig, True
        return "", False

    # Form-urlencoded body
    if ct_base == "application/x-www-form-urlencoded":
        try:
            decoded = body.decode("utf-8")
        except UnicodeDecodeError:
            return f"raw:{_sha256_hex(body)}", False
        csrf_and_volatile = {
            f.lower()
            for f in (set(DEFAULT_CSRF_FORM_FIELDS) | set(extra_volatile_form_fields))
        }
        pairs = [
            (k, v)
            for k, v in parse_qsl(decoded, keep_blank_values=True)
            if k.lower() not in csrf_and_volatile
        ]
        pairs.sort(key=lambda item: (item[0], item[1]))
        canonical_form = urlencode(pairs, doseq=False).encode("utf-8")
        return f"form:{_sha256_hex(canonical_form)}", False

    # JSON or GraphQL JSON body
    looks_json = (
        ct_base == "application/json"
        or ct_base.endswith("+json")
        or ct_base == "application/graphql+json"
        or (not ct_base and body.lstrip()[:1] in (b"{", b"["))
    )
    if looks_json:
        try:
            parsed = json.loads(body.decode("utf-8"))
            if (
                isinstance(parsed, Mapping)
                and set(parsed) <= _GRAPHQL_GET_KEYS
                and (
                    (
                        isinstance(parsed.get("query"), str)
                        and bool(parsed["query"].strip())
                    )
                    or _extract_apq_hash(parsed.get("extensions")) is not None
                )
            ):
                sig = _graphql_signature(
                    query_text=parsed.get("query")
                    if isinstance(parsed.get("query"), str)
                    else None,
                    operation_name=parsed.get("operationName")
                    if isinstance(parsed.get("operationName"), str)
                    else None,
                    variables=parsed.get("variables"),
                    extensions=parsed.get("extensions"),
                    volatile_json_paths=volatile_json_paths,
                )
                return sig, False

            bare_keys, anchored, suffixes = _compile_json_path_rules(
                volatile_json_paths
            )
            cleaned = _strip_json_volatile(parsed, bare_keys, anchored, suffixes)
            encoded = json.dumps(
                cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            return f"json:{_sha256_hex(encoded)}", False
        except (UnicodeDecodeError, ValueError, RecursionError):
            return f"raw:{_sha256_hex(body)}", False

    return f"raw:{_sha256_hex(body)}", False


def canonical_key_for_request(
    request: ReplayRequest,
    *,
    rules: ReplayRules | None = None,
) -> CanonicalKey:
    """Compute the exact-match canonical key for an incoming request."""
    eff_rules = rules or ReplayRules()
    headers = _lower_headers(request.headers)
    method = request.method.strip().upper()
    origin = normalize_origin(request.origin)
    path = normalize_path(
        request.path,
        fold_trailing_slash=eff_rules.fold_trailing_slash,
    )
    body_sig, folded_gql = compute_body_sig(
        request.body,
        content_type=headers.get("content-type", ""),
        method=method,
        query=request.query,
        volatile_json_paths=eff_rules.volatile_json_paths,
        extra_volatile_form_fields=eff_rules.volatile_params,
    )
    query_canon = canonicalize_query(
        request.query,
        extra_volatile=eff_rules.volatile_params,
        exclude_keys=_GRAPHQL_GET_KEYS if folded_gql else frozenset(),
    )
    return CanonicalKey(
        method=method,
        origin=origin,
        path=path,
        query_canon=query_canon,
        body_sig=body_sig,
    )


def rule_key_for_request(
    request: ReplayRequest,
    *,
    rules: ReplayRules | None = None,
) -> str:
    """Compute the Tier 2 rule key (token-sorted params + wildcard volatile JSON)."""
    eff_rules = rules or ReplayRules()
    headers = _lower_headers(request.headers)
    method = request.method.strip().upper()
    combined_json_paths = (
        eff_rules.volatile_json_paths + eff_rules.wildcard_volatile_json_paths
    )
    body_sig, folded_gql = compute_body_sig(
        request.body,
        content_type=headers.get("content-type", ""),
        method=method,
        query=request.query,
        volatile_json_paths=combined_json_paths,
        extra_volatile_form_fields=eff_rules.volatile_params,
    )
    query_rule = canonicalize_query(
        request.query,
        extra_volatile=eff_rules.volatile_params,
        token_sort_params=eff_rules.token_sort_params,
        exclude_keys=_GRAPHQL_GET_KEYS if folded_gql else frozenset(),
    )
    return f"{query_rule}|{body_sig}"


def build_replay_entry(
    *,
    entry_id: int,
    method: str,
    origin: str,
    path: str,
    query: str | Sequence[tuple[str, str]] | Mapping[str, str | Sequence[str]] = "",
    body: bytes = b"",
    req_headers: Mapping[str, str] | None = None,
    status: int = 200,
    resp_headers: Mapping[str, str] | None = None,
    mime: str = "",
    seq: int = 0,
    blob_ref: str | int | None = None,
    rules: ReplayRules | None = None,
) -> ReplayEntry:
    """Build a ``ReplayEntry`` whose canonical and rule keys match runtime lookups."""
    norm_req_headers = MappingProxyType(_lower_headers(req_headers))
    norm_resp_headers = MappingProxyType(
        {str(k): str(v) for k, v in (resp_headers or {}).items()}
    )
    req = ReplayRequest(
        method=method,
        origin=origin,
        path=path,
        query=query,
        body=body,
        headers=norm_req_headers,
    )
    ckey = canonical_key_for_request(req, rules=rules)
    rkey = rule_key_for_request(req, rules=rules)
    raw_query = (
        query
        if isinstance(query, str)
        else urlencode(_to_query_pairs(query), doseq=False)
    )
    return ReplayEntry(
        id=entry_id,
        method=ckey.method,
        origin=ckey.origin,
        path=ckey.path,
        query_canon=ckey.query_canon,
        body_sig=ckey.body_sig,
        rule_key=rkey,
        seq=seq,
        status=status,
        headers=norm_resp_headers,
        req_headers=norm_req_headers,
        mime=mime,
        raw_query=raw_query,
        blob_ref=blob_ref,
    )


class InMemoryReplayStore:
    """Pure in-memory ``ReplayStore`` for unit testing and draft verification."""

    def __init__(
        self,
        entries: Sequence[ReplayEntry] = (),
        *,
        rules: ReplayRules | None = None,
        spa_shells: Mapping[tuple[str, str], ReplayEntry] | None = None,
        not_found_pages: Mapping[str, bytes] | None = None,
    ) -> None:
        self._rules = rules or ReplayRules()
        self._by_exact: dict[CanonicalKey, list[ReplayEntry]] = {}
        self._by_rule: dict[tuple[str, str, str, str], list[ReplayEntry]] = {}
        self._by_endpoint: dict[tuple[str, str, str, str], list[ReplayEntry]] = {}

        for entry in entries:
            ckey = CanonicalKey(
                method=entry.method,
                origin=entry.origin,
                path=entry.path,
                query_canon=entry.query_canon,
                body_sig=entry.body_sig,
            )
            self._by_exact.setdefault(ckey, []).append(entry)
            if entry.rule_key:
                self._by_rule.setdefault(
                    (entry.method, entry.origin, entry.path, entry.rule_key), []
                ).append(entry)
            self._by_endpoint.setdefault(
                (entry.method, entry.origin, entry.path, entry.body_sig), []
            ).append(entry)

        for bucket in self._by_exact.values():
            bucket.sort(key=lambda e: (e.seq, e.id))
        for bucket in self._by_rule.values():
            bucket.sort(key=lambda e: (e.seq, e.id))
        for bucket in self._by_endpoint.values():
            bucket.sort(key=lambda e: e.id)

        self._spa_shells: dict[str, list[tuple[str, ReplayEntry]]] = {}
        for (origin, prefix), shell in (spa_shells or {}).items():
            norm_o = normalize_origin(origin)
            norm_p = normalize_path(prefix)
            self._spa_shells.setdefault(norm_o, []).append((norm_p, shell))
        for shells in self._spa_shells.values():
            shells.sort(key=lambda item: len(item[0]), reverse=True)

        self._not_found_pages: dict[str, bytes] = {
            normalize_origin(o): body for o, body in (not_found_pages or {}).items()
        }

    @property
    def rules(self) -> ReplayRules:
        return self._rules

    def lookup_exact(self, key: CanonicalKey) -> Sequence[ReplayEntry]:
        return tuple(self._by_exact.get(key, ()))

    def lookup_rule_key(
        self,
        method: str,
        origin: str,
        path: str,
        rule_key: str,
    ) -> Sequence[ReplayEntry]:
        return tuple(self._by_rule.get((method, origin, path, rule_key), ()))

    def lookup_spa_shell(self, origin: str, path: str) -> ReplayEntry | None:
        shells = self._spa_shells.get(normalize_origin(origin))
        if not shells:
            return None
        for prefix, entry in shells:
            if (
                prefix == "/"
                or path == prefix
                or path.startswith(prefix.rstrip("/") + "/")
            ):
                return entry
        return None

    def lookup_nn_candidates(
        self,
        method: str,
        origin: str,
        path: str,
        body_sig: str,
    ) -> Sequence[ReplayEntry]:
        return tuple(self._by_endpoint.get((method, origin, path, body_sig), ()))

    def lookup_not_found_page(self, origin: str) -> bytes | None:
        return self._not_found_pages.get(normalize_origin(origin))


def _parse_vary_header_names(
    candidates: Sequence[ReplayEntry],
    configured_vary: Sequence[str],
) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()

    def _add(name: str) -> None:
        clean = name.strip().lower()
        if clean and clean not in _NON_VARY_HEADERS and clean not in seen:
            seen.add(clean)
            names.append(clean)

    for h in configured_vary:
        _add(h)
    for entry in candidates:
        resp_lower = _lower_headers(entry.headers)
        vary_val = resp_lower.get("vary", "")
        if vary_val:
            for part in vary_val.split(","):
                _add(part)
    return tuple(names)


def _normalize_vary_value(header_name: str, value: str) -> str:
    clean = " ".join(value.strip().lower().split())
    if header_name == "accept":
        # Compare primary media type (first comma-separated entry, without q=).
        first = clean.split(",", 1)[0].split(";", 1)[0].strip()
        return first
    if header_name == "accept-language":
        return clean.split(",", 1)[0].split(";", 1)[0].strip()
    return clean


def _filter_by_vary(
    candidates: Sequence[ReplayEntry],
    req_headers: Mapping[str, str],
    configured_vary: Sequence[str],
) -> tuple[list[ReplayEntry], str]:
    vary_names = _parse_vary_header_names(candidates, configured_vary)
    if not vary_names:
        return list(candidates), ""

    has_recorded_vary_headers = any(
        any(name in _lower_headers(c.req_headers) for name in vary_names)
        for c in candidates
    )
    if not has_recorded_vary_headers:
        return list(candidates), ""

    req_sig = tuple(
        _normalize_vary_value(name, req_headers.get(name, "")) for name in vary_names
    )
    matched: list[ReplayEntry] = []
    for cand in candidates:
        cand_headers = _lower_headers(cand.req_headers)
        cand_sig = tuple(
            _normalize_vary_value(name, cand_headers.get(name, ""))
            for name in vary_names
        )
        if cand_sig == req_sig:
            matched.append(cand)

    vary_tag = "|".join(f"{k}={v}" for k, v in zip(vary_names, req_sig, strict=True))
    return matched, vary_tag


def _consume_sequence(
    candidates: Sequence[ReplayEntry],
    cursor_key: str,
    cursors: MutableMapping[str, int] | None,
) -> tuple[ReplayEntry, int]:
    ordered = sorted(candidates, key=lambda e: (e.seq, e.id))
    if len(ordered) == 1:
        return ordered[0], 0
    if cursors is None:
        return ordered[0], 0
    pos = cursors.get(cursor_key, 0)
    chosen_idx = min(max(pos, 0), len(ordered) - 1)
    cursors[cursor_key] = pos + 1
    return ordered[chosen_idx], chosen_idx


def _query_tokens(
    query: str | Sequence[tuple[str, str]] | Mapping[str, str | Sequence[str]],
    *,
    extra_volatile: Iterable[str],
) -> frozenset[str]:
    pairs = _to_query_pairs(query)
    tokens: set[str] = set()
    for k, v in pairs:
        if _is_volatile_query_param(k, extra_volatile):
            continue
        k_norm = k.strip().lower()
        parts = [p for p in _TOKEN_SPLIT_RE.split(v.lower()) if p]
        if not parts:
            tokens.add(f"{k_norm}=")
        else:
            for part in parts:
                tokens.add(f"{k_norm}={part}")
    return frozenset(tokens)


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    if union == 0:
        return 0.0
    return len(a & b) / union


def _endpoint_in_nn(
    origin: str,
    path: str,
    nn_endpoints: Sequence[str],
) -> bool:
    origin_path = f"{origin}{path}"
    for ep in nn_endpoints:
        ep_clean = ep.strip()
        if not ep_clean:
            continue
        if ep_clean == path or ep_clean.lower() == origin_path:
            return True
    return False


def _is_telemetry(origin: str, path: str, rules: ReplayRules) -> bool:
    for pat in DEFAULT_TELEMETRY_HOST_PATTERNS + rules.telemetry_hosts:
        if fnmatchcase(origin, pat.lower()):
            return True
    path_lower = path.lower()
    for pat in DEFAULT_TELEMETRY_PATH_PATTERNS + rules.telemetry_paths:
        if fnmatchcase(path_lower, pat.lower()):
            return True
    return False


def _is_static_extension(path: str) -> bool:
    last_seg = path.rsplit("/", 1)[-1].lower()
    if "." not in last_seg:
        return False
    ext = "." + last_seg.rsplit(".", 1)[-1]
    return ext in STATIC_ASSET_EXTENSIONS


def _accepts_html(req_headers: Mapping[str, str]) -> bool:
    accept = req_headers.get("accept", "").lower()
    return "text/html" in accept


def _match_empty_result_stub(
    method: str,
    origin: str,
    path: str,
    stubs: Sequence[EmptyResultStub],
) -> EmptyResultStub | None:
    for stub in stubs:
        if stub.method is not None and stub.method.strip().upper() != method:
            continue
        if stub.origin is not None and normalize_origin(stub.origin) != origin:
            continue
        if fnmatchcase(path, stub.path_glob):
            return stub
    return None


def resolve(
    store: ReplayStore,
    request: ReplayRequest,
    cursors: MutableMapping[str, int] | None = None,
    *,
    rules: ReplayRules | None = None,
) -> MatchResult:
    """Resolve an incoming HTTP request against ``store`` using the 4-tier ladder."""
    eff_rules = rules if rules is not None else store.rules
    req_headers = _lower_headers(request.headers)
    ckey = canonical_key_for_request(request, rules=eff_rules)

    # --- Ladder level 1: Exact canonical key ---
    exact_candidates = store.lookup_exact(ckey)
    if exact_candidates:
        filtered, vary_tag = _filter_by_vary(
            exact_candidates, req_headers, eff_rules.vary_headers
        )
        if filtered:
            cursor_key = f"t1:{ckey.as_string()}|{vary_tag}"
            entry, idx = _consume_sequence(filtered, cursor_key, cursors)
            return ReplayHit(
                exchange=entry,
                tier=TIER_EXACT,
                canonical_key=ckey,
                cursor_index=idx,
            )

    # --- Ladder level 2: Rule key (token_sort + wildcard volatile JSON paths) ---
    tier_reached = TIER_EXACT
    if eff_rules.token_sort_params or eff_rules.wildcard_volatile_json_paths:
        tier_reached = TIER_RULE
        rkey = rule_key_for_request(request, rules=eff_rules)
        rule_candidates = store.lookup_rule_key(
            ckey.method, ckey.origin, ckey.path, rkey
        )
        if rule_candidates:
            filtered, vary_tag = _filter_by_vary(
                rule_candidates, req_headers, eff_rules.vary_headers
            )
            if filtered:
                cursor_key = (
                    f"t2:{ckey.method}|{ckey.origin}|{ckey.path}|{rkey}|{vary_tag}"
                )
                entry, idx = _consume_sequence(filtered, cursor_key, cursors)
                return ReplayHit(
                    exchange=entry,
                    tier=TIER_RULE,
                    canonical_key=ckey,
                    cursor_index=idx,
                )

    # --- Ladder level 3: SPA shell fallback ---
    if ckey.method == "GET" and _accepts_html(req_headers):
        tier_reached = TIER_SPA_SHELL
        shell = store.lookup_spa_shell(ckey.origin, ckey.path)
        if shell is not None:
            return ReplayHit(
                exchange=shell,
                tier=TIER_SPA_SHELL,
                canonical_key=ckey,
                cursor_index=0,
            )

    # --- Ladder level 4: Optional nearest neighbour (off by default) ---
    if (
        eff_rules.enable_nn
        and eff_rules.nn_endpoints
        and _endpoint_in_nn(ckey.origin, ckey.path, eff_rules.nn_endpoints)
    ):
        tier_reached = TIER_NEAREST_NEIGHBOR
        req_tokens = _query_tokens(
            request.query,
            extra_volatile=eff_rules.volatile_params,
        )
        if req_tokens:
            nn_candidates = store.lookup_nn_candidates(
                ckey.method, ckey.origin, ckey.path, ckey.body_sig
            )
            best_entry: ReplayEntry | None = None
            best_score = -1.0
            for cand in nn_candidates:
                cand_query = cand.raw_query or cand.query_canon
                cand_tokens = _query_tokens(
                    cand_query,
                    extra_volatile=eff_rules.volatile_params,
                )
                score = _jaccard(req_tokens, cand_tokens)
                if score < eff_rules.nn_threshold:
                    continue
                if (
                    best_entry is None
                    or score > best_score
                    or (score == best_score and cand.id < best_entry.id)
                ):
                    best_entry = cand
                    best_score = score
            if best_entry is not None:
                return ReplayHit(
                    exchange=best_entry,
                    tier=TIER_NEAREST_NEIGHBOR,
                    canonical_key=ckey,
                    cursor_index=0,
                    similarity=best_score,
                )

    # --- Deterministic strict_offline miss policy ---
    if _is_telemetry(ckey.origin, ckey.path, eff_rules):
        return ReplayStub(
            status=204,
            body=b"",
            content_type="",
            kind="telemetry",
            tier_reached=tier_reached,
            canonical_key=ckey,
        )

    if _is_static_extension(ckey.path):
        return ReplayStub(
            status=404,
            body=b"",
            content_type="",
            kind="static_miss",
            tier_reached=tier_reached,
            canonical_key=ckey,
        )

    empty_stub = _match_empty_result_stub(
        ckey.method, ckey.origin, ckey.path, eff_rules.empty_result_stubs
    )
    if empty_stub is not None:
        return ReplayStub(
            status=empty_stub.status,
            body=empty_stub.body,
            content_type=empty_stub.content_type,
            kind="empty_result_stub",
            tier_reached=tier_reached,
            canonical_key=ckey,
        )

    if ckey.method == "GET" and _accepts_html(req_headers):
        captured_404 = store.lookup_not_found_page(ckey.origin)
        return ReplayStub(
            status=404,
            body=captured_404 if captured_404 is not None else OFFLINE_NOT_FOUND_HTML,
            content_type="text/html; charset=utf-8",
            kind="html_not_found",
            tier_reached=tier_reached,
            canonical_key=ckey,
        )

    return ReplayMiss(
        canonical_key=ckey,
        tier_reached=tier_reached,
    )


class ReplayMatcher:
    """Stateful-optional facade around ``resolve`` with resettable cursor support."""

    def __init__(
        self,
        store: ReplayStore,
        *,
        rules: ReplayRules | None = None,
    ) -> None:
        self._store = store
        self._rules = rules

    def resolve(
        self,
        request: ReplayRequest,
        cursors: MutableMapping[str, int] | None = None,
    ) -> MatchResult:
        """Resolve ``request`` using the supplied cursor map (if any)."""
        return resolve(self._store, request, cursors, rules=self._rules)

    @staticmethod
    def reset_cursors(cursors: MutableMapping[str, int]) -> None:
        """Reset all sequence cursor state for a fresh deterministic episode."""
        cursors.clear()
