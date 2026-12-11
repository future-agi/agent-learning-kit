"""Pure, deterministic API surface and entity inference for URL-to-Gym.

Infers REST and GraphQL endpoint templates, JSON Schemas, deterministic endpoint
kinds, domain entities, foreign keys, and validation constraints from a captured
``SiteBlueprint`` (with optional OpenAPI specification precedence).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

from fi.alk.harness.json_file import write_json_atomic
from fi.alk.harness.web_hosts import is_ad_tracker_host, is_telemetry_request

from .blueprint import OpenApiDigest, SiteBlueprint
from .classify import (
    _extract_host,
    _is_static_asset_path,
    _is_telemetry,
)
from .replay_matcher import normalize_graphql_query, normalize_origin

API_SURFACE_FILENAME = "api-surface.json"
ENTITIES_FILENAME = "entities.json"
API_SURFACE_SCHEMA_VERSION = "alk.api-surface.v1"
ENTITIES_SCHEMA_VERSION = "alk.entities.v1"

MAX_SCHEMA_DEPTH = 16
MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_ENUM_VALUES = 12
MIN_ENUM_EXAMPLES = 3
MAX_EXAMPLES_PER_ENDPOINT = 5
MAX_REF_DEPTH = 16

EndpointKind = Literal[
    "list",
    "get",
    "create",
    "update",
    "delete",
    "action",
    "search",
]
ENDPOINT_KINDS: tuple[EndpointKind, ...] = (
    "list",
    "get",
    "create",
    "update",
    "delete",
    "action",
    "search",
)

_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_INT_SEGMENT_RE = re.compile(r"^\d+$", re.ASCII)
_UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$",
    re.ASCII,
)
_HEX_SEGMENT_RE = re.compile(r"^[0-9a-fA-F]{16,}$", re.ASCII)
_SLUG_WITH_DIGITS_RE = re.compile(r"^[a-zA-Z0-9_-]*\d[a-zA-Z0-9_-]*$", re.ASCII)
_VERSION_SEGMENT_RE = re.compile(r"^v\d+$", re.IGNORECASE | re.ASCII)
_NAMESPACE_SEGMENTS = frozenset(
    {"api", "rest", "internal", "public", "private", "rpc", "services"}
)
_OPENAPI_PARAM_RE = re.compile(r"^\{([^{}]+)\}$")

_NON_API_RESOURCE_TYPES = frozenset(
    {
        "cspviolationreport",
        "font",
        "image",
        "manifest",
        "media",
        "ping",
        "script",
        "stylesheet",
    }
)
_NON_API_MIME_PREFIXES = (
    "audio/",
    "font/",
    "image/",
    "text/css",
    "text/html",
    "application/xhtml",
    "video/",
)
_JS_MIMES = frozenset(
    {
        "application/ecmascript",
        "application/javascript",
        "application/x-ecmascript",
        "application/x-javascript",
        "text/ecmascript",
        "text/javascript",
        "text/x-ecmascript",
        "text/x-javascript",
    }
)

_GQL_COMMENT_RE = re.compile(r"#[^\r\n]*")
_GQL_OPERATION_RE = re.compile(
    r"^\s*(query|mutation|subscription)\b(?:\s+([A-Za-z_][A-Za-z0-9_]*))?",
    re.ASCII,
)
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_NON_IDENT_RE = re.compile(r"[^a-z0-9]+")

_SEARCH_QUERY_PARAMS = frozenset(
    {"q", "query", "search", "filter", "keyword", "keywords", "term", "s"}
)
_SEARCH_PATH_SEGMENTS = frozenset(
    {"search", "find", "lookup", "query", "autocomplete", "suggest", "typeahead"}
)
_ACTION_VERB_SEGMENTS = frozenset(
    {
        "accept",
        "activate",
        "add",
        "apply",
        "approve",
        "archive",
        "assign",
        "bookmark",
        "calculate",
        "cancel",
        "capture",
        "charge",
        "checkout",
        "clone",
        "close",
        "complete",
        "confirm",
        "deactivate",
        "decline",
        "demote",
        "disable",
        "dispatch",
        "duplicate",
        "enable",
        "escalate",
        "execute",
        "export",
        "flag",
        "follow",
        "import",
        "invite",
        "like",
        "lock",
        "login",
        "logout",
        "mark",
        "merge",
        "notify",
        "pause",
        "pay",
        "preview",
        "promote",
        "publish",
        "redeem",
        "refresh",
        "refund",
        "register",
        "reject",
        "reopen",
        "report",
        "resend",
        "reset",
        "restore",
        "resume",
        "retry",
        "revoke",
        "run",
        "send",
        "ship",
        "signin",
        "signout",
        "signup",
        "split",
        "star",
        "start",
        "stop",
        "submit",
        "subscribe",
        "sync",
        "transfer",
        "trigger",
        "unarchive",
        "unassign",
        "unfollow",
        "unlike",
        "unlock",
        "unpublish",
        "unstar",
        "unsubscribe",
        "validate",
        "verify",
        "void",
        "vote",
    }
)
_GQL_CREATE_PREFIXES = frozenset(
    {"add", "create", "insert", "make", "new", "post", "register"}
)
_GQL_UPDATE_PREFIXES = frozenset(
    {"change", "edit", "modify", "patch", "rename", "save", "set", "update", "upsert"}
)
_GQL_DELETE_PREFIXES = frozenset(
    {"clear", "delete", "destroy", "drop", "purge", "remove", "revoke"}
)
_GQL_SEARCH_PREFIXES = frozenset(
    {"autocomplete", "filter", "find", "lookup", "search", "suggest"}
)
_GQL_LIST_PREFIXES = frozenset({"all", "browse", "list", "paginate"})

_COLLECTION_ENVELOPE_KEYS = frozenset(
    {
        "data",
        "edges",
        "entries",
        "hits",
        "items",
        "list",
        "matches",
        "nodes",
        "records",
        "results",
        "rows",
    }
)
_PAGINATION_META_KEYS = frozenset(
    {
        "count",
        "cursor",
        "has_more",
        "hasMore",
        "hasNextPage",
        "limit",
        "meta",
        "next",
        "next_cursor",
        "nextCursor",
        "offset",
        "page",
        "pageInfo",
        "page_info",
        "page_size",
        "pageSize",
        "pagination",
        "per_page",
        "perPage",
        "prev",
        "previous",
        "total",
        "total_count",
        "totalCount",
        "total_pages",
        "totalPages",
    }
)
_GENERIC_ERROR_KEYS = frozenset(
    {
        "code",
        "detail",
        "error",
        "error_code",
        "message",
        "msg",
        "non_field_errors",
        "status",
        "status_code",
        "title",
        "type",
    }
)
_VALIDATION_LOC_SCOPES = frozenset(
    {"body", "cookie", "form", "header", "json", "path", "query"}
)


@dataclass(frozen=True)
class EndpointExample:
    """Concrete captured HTTP/GraphQL example attached to an inferred endpoint."""

    exchange_id: int | None
    method: str
    path: str
    status: int | None
    query: tuple[tuple[str, str], ...] = ()
    request_body: Any = None
    response_body: Any = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "method": self.method,
            "path": self.path,
        }
        if self.exchange_id is not None:
            payload["exchange_id"] = self.exchange_id
        if self.status is not None:
            payload["status"] = self.status
        if self.query:
            payload["query"] = [[k, v] for k, v in self.query]
        if self.request_body is not None:
            payload["request_body"] = self.request_body
        if self.response_body is not None:
            payload["response_body"] = self.response_body
        return payload


@dataclass(frozen=True)
class InferredEndpoint:
    """One inferred REST or GraphQL API endpoint."""

    protocol: Literal["rest", "graphql"]
    origin: str
    method: str
    path_template: str
    kind: EndpointKind
    operation_name: str | None = None
    graphql_operation_type: Literal["query", "mutation", "subscription"] | None = None
    apq_hashes: tuple[str, ...] = ()
    path_params: tuple[str, ...] = ()
    query_params: tuple[str, ...] = ()
    request_schema: dict[str, Any] | None = None
    response_schema: dict[str, Any] | None = None
    status_codes: tuple[int, ...] = ()
    examples: tuple[EndpointExample, ...] = ()
    observed_count: int = 0
    schema_source: Literal["openapi", "inferred"] = "inferred"
    openapi_operation_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "protocol": self.protocol,
            "origin": self.origin,
            "method": self.method,
            "path_template": self.path_template,
            "kind": self.kind,
            "path_params": list(self.path_params),
            "query_params": list(self.query_params),
            "request_schema": self.request_schema,
            "response_schema": self.response_schema,
            "status_codes": list(self.status_codes),
            "examples": [ex.to_dict() for ex in self.examples],
            "observed_count": self.observed_count,
            "schema_source": self.schema_source,
        }
        if self.operation_name is not None:
            payload["operation_name"] = self.operation_name
        if self.graphql_operation_type is not None:
            payload["graphql_operation_type"] = self.graphql_operation_type
        if self.apq_hashes:
            payload["apq_hashes"] = list(self.apq_hashes)
        if self.openapi_operation_id is not None:
            payload["openapi_operation_id"] = self.openapi_operation_id
        return payload


@dataclass(frozen=True)
class ForeignKeyRef:
    """Inferred foreign-key relationship from one entity column to another entity."""

    column: str
    target_entity: str
    target_column: str
    inference_source: Literal["suffix_id", "nested_object"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "column": self.column,
            "target_entity": self.target_entity,
            "target_column": self.target_column,
            "inference_source": self.inference_source,
        }


@dataclass(frozen=True)
class ColumnConstraint:
    """Column validation constraint inferred from 400/422 error payloads."""

    column: str
    message: str
    status: int
    source_endpoint: str
    rule: str = "validation"
    code: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "column": self.column,
            "message": self.message,
            "status": self.status,
            "source_endpoint": self.source_endpoint,
            "rule": self.rule,
        }
        if self.code:
            payload["code"] = self.code
        return payload


@dataclass(frozen=True)
class InferredEntity:
    """One inferred domain entity with field schema, foreign keys, and constraints."""

    name: str
    primary_key: str
    fields: dict[str, Any]
    required_fields: tuple[str, ...] = ()
    foreign_keys: tuple[ForeignKeyRef, ...] = ()
    constraints: tuple[ColumnConstraint, ...] = ()
    source_endpoints: tuple[str, ...] = ()
    example_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "primary_key": self.primary_key,
            "fields": self.fields,
            "required_fields": list(self.required_fields),
            "foreign_keys": [fk.to_dict() for fk in self.foreign_keys],
            "constraints": [c.to_dict() for c in self.constraints],
            "source_endpoints": list(self.source_endpoints),
            "example_count": self.example_count,
        }


@dataclass(frozen=True)
class ApiInferenceResult:
    """Combined deterministic output of API surface and entity inference."""

    canonical_slug: str
    target_url: str
    endpoints: tuple[InferredEndpoint, ...]
    entities: tuple[InferredEntity, ...]
    openapi_applied: bool = False

    def to_api_surface_dict(self) -> dict[str, Any]:
        return {
            "schema_version": API_SURFACE_SCHEMA_VERSION,
            "canonical_slug": self.canonical_slug,
            "target_url": self.target_url,
            "openapi_applied": self.openapi_applied,
            "endpoints": [ep.to_dict() for ep in self.endpoints],
        }

    def to_entities_dict(self) -> dict[str, Any]:
        return {
            "schema_version": ENTITIES_SCHEMA_VERSION,
            "canonical_slug": self.canonical_slug,
            "target_url": self.target_url,
            "entities": [ent.to_dict() for ent in self.entities],
        }


@dataclass(frozen=True)
class _CapturedCall:
    """Normalized internal view over an ``Exchange`` or ``MutationProbe``."""

    exchange_id: int | None
    origin: str
    method: str
    path: str
    segments: tuple[str, ...]
    query: tuple[tuple[str, str], ...]
    status: int | None
    mime: str
    resource_type: str
    req_body: Any
    resp_body: Any
    is_mutation_probe: bool = False


@dataclass(frozen=True)
class _OpenApiOperation:
    """Normalized OpenAPI operation entry used for precedence fusion."""

    method: str
    path_template: str
    match_templates: tuple[str, ...]
    origin: str
    operation_id: str | None
    path_params: tuple[str, ...]
    query_params: tuple[str, ...]
    request_schema: dict[str, Any] | None
    response_schema: dict[str, Any] | None
    status_codes: tuple[int, ...]


# ---------------------------------------------------------------------------
# String / identifier normalization helpers
# ---------------------------------------------------------------------------


def _to_snake_case(value: str) -> str:
    text = _CAMEL_BOUNDARY_RE.sub("_", value.strip())
    text = _NON_IDENT_RE.sub("_", text.lower()).strip("_")
    return text


def _singularize(segment: str) -> str:
    """Deterministically singularize an English REST/JSON noun segment."""
    seg = _to_snake_case(segment)
    if seg.endswith("_json") and len(seg) > 5:
        seg = seg[:-5]
    if not seg:
        return ""
    parts = seg.split("_")
    tail = parts[-1]
    if len(tail) > 4 and tail.endswith("ies"):
        tail = tail[:-3] + "y"
    elif len(tail) > 5 and tail.endswith(("sses", "uses")):
        tail = tail[:-2]
    elif len(tail) > 4 and tail.endswith(("ches", "shes", "xes", "zes")):
        tail = tail[:-2]
    elif len(tail) > 3 and tail.endswith("s") and not tail.endswith(("ss", "us", "is", "ics")):
        tail = tail[:-1]
    parts[-1] = tail
    return "_".join(p for p in parts if p)


def _clean_path(raw_path: str) -> str:
    text = str(raw_path or "").strip()
    if "?" in text:
        text = text.split("?", 1)[0]
    if "#" in text:
        text = text.split("#", 1)[0]
    if not text:
        return "/"
    if not text.startswith("/"):
        text = "/" + text
    if len(text) > 1 and text.endswith("/"):
        text = text.rstrip("/") or "/"
    return text


def _path_segments(path: str) -> tuple[str, ...]:
    cleaned = _clean_path(path)
    return tuple(seg for seg in cleaned.split("/") if seg)


def _normalize_origin_key(origin: str, fallback_url: str = "") -> str:
    raw = str(origin or "").strip()
    if not raw and fallback_url:
        parsed = urlsplit(fallback_url)
        if parsed.scheme and parsed.netloc:
            raw = f"{parsed.scheme}://{parsed.netloc}"
    if not raw:
        return ""
    if "://" in raw:
        parsed = urlsplit(raw)
        scheme = (parsed.scheme or "https").lower()
        host_port = normalize_origin(raw)
        return f"{scheme}://{host_port}" if host_port else ""
    return normalize_origin(raw)


def _effective_mime(mime: str, headers: Mapping[str, str] | None = None) -> str:
    if mime and mime.strip():
        return mime.split(";", 1)[0].strip().lower()
    if headers:
        for key, val in headers.items():
            if str(key).strip().lower() == "content-type" and val:
                return str(val).split(";", 1)[0].strip().lower()
    return ""


def _is_ignored_call(origin: str, path: str, mime: str, resource_type: str, method: str) -> bool:
    """Return True for telemetry, ad-tracker, static asset, and non-API document requests."""
    if method not in _HTTP_METHODS:
        return True
    host = _extract_host(origin)
    if _is_telemetry(origin, path) or is_telemetry_request(host, path) or is_ad_tracker_host(host):
        return True
    if _is_static_asset_path(path):
        return True
    rt = resource_type.strip().lower()
    if rt in _NON_API_RESOURCE_TYPES:
        return True
    if rt not in ("xhr", "fetch") and method == "GET":
        if mime in _JS_MIMES or any(mime.startswith(prefix) for prefix in _NON_API_MIME_PREFIXES):
            return True
    return False


# ---------------------------------------------------------------------------
# Safe body loading (symlink & traversal resistant)
# ---------------------------------------------------------------------------


def _has_symlink_component(root: Path, target: Path) -> bool:
    """Return True if ``root`` or any relative component down to ``target`` is a symlink."""
    if root.is_symlink():
        return True
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _read_body_bytes_safe(blueprint_root: Path, ref: str) -> bytes | None:
    """Safely read a body ref inside ``blueprint_root``, refusing symlinks and traversal."""
    raw = ref.strip()
    if not raw:
        return None
    if blueprint_root.is_symlink() or not blueprint_root.is_dir():
        return None

    root_resolved = blueprint_root.resolve()
    digest = (
        raw.removeprefix("sha256:").strip().lower()
        if raw.startswith("sha256:")
        else raw.lower()
    )
    candidates: list[Path] = []
    if _SHA256_HEX_RE.fullmatch(digest):
        candidates.extend(
            [
                blueprint_root / "bodies" / digest[:2] / digest,
                blueprint_root / "bodies" / digest,
                blueprint_root / "blobs" / digest[:2] / digest,
                blueprint_root / "blobs" / digest,
                blueprint_root / digest,
            ]
        )
    else:
        rel_path = Path(raw)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            return None
        candidates.append(blueprint_root / rel_path)

    for candidate in candidates:
        if _has_symlink_component(blueprint_root, candidate):
            return None
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            try:
                if resolved.stat().st_size > MAX_BODY_BYTES:
                    return None
                return resolved.read_bytes()
            except OSError:
                return None
    return None


def _parse_json_value(raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > MAX_BODY_BYTES:
            return None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
        raw = text
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped or stripped[0] not in "{[":
            return None
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return None
        if isinstance(parsed, (dict, list)):
            return parsed
    return None


def _load_json_body(
    ref: Any,
    *,
    blueprint_root: Path | None,
    inline_bodies: Mapping[str, Any] | None,
    inline_fallback: Any = None,
) -> Any:
    if inline_fallback is not None:
        parsed = _parse_json_value(inline_fallback)
        if parsed is not None:
            return parsed
    if ref is None:
        return None
    if isinstance(ref, (Mapping, list)):
        return _parse_json_value(ref)
    if not isinstance(ref, str):
        return None
    cleaned = ref.strip()
    if not cleaned:
        return None
    if inline_bodies is not None and cleaned in inline_bodies:
        return _parse_json_value(inline_bodies[cleaned])
    if cleaned[0] in "{[":
        parsed = _parse_json_value(cleaned)
        if parsed is not None:
            return parsed
    if blueprint_root is not None:
        data = _read_body_bytes_safe(blueprint_root, cleaned)
        if data is not None:
            return _parse_json_value(data)
    return None


def _is_write_blocked_response(status: int | None, body: Any) -> bool:
    return (
        status == 403
        and isinstance(body, Mapping)
        and body.get("error") == "write_blocked"
    )


# ---------------------------------------------------------------------------
# 1. REST path segment classification & templating
# ---------------------------------------------------------------------------


def _classify_id_segment(segment: str) -> str | None:
    """Return ID token class if ``segment`` looks like an identifier, else ``None``."""
    if not segment:
        return None
    if _INT_SEGMENT_RE.fullmatch(segment):
        return "int"
    if _UUID_SEGMENT_RE.fullmatch(segment):
        return "uuid"
    if _HEX_SEGMENT_RE.fullmatch(segment):
        return "hex"
    if _VERSION_SEGMENT_RE.fullmatch(segment):
        return None
    if _SLUG_WITH_DIGITS_RE.fullmatch(segment):
        return "slug_with_digits"
    return None


def _build_param_name(
    segments_so_far: Sequence[str],
    position: int,
    used_names: set[str],
    param_ordinal: int,
) -> str:
    """Deterministically name a templated path parameter with collision avoidance."""
    base: str | None = None
    if position > 0:
        prev = segments_so_far[position - 1]
        if not _OPENAPI_PARAM_RE.fullmatch(prev):
            prev_lower = prev.strip().lower()
            if (
                prev_lower not in _NAMESPACE_SEGMENTS
                and not _VERSION_SEGMENT_RE.fullmatch(prev_lower)
                and _classify_id_segment(prev) is None
            ):
                singular = _singularize(prev)
                if singular and not singular[0].isdigit():
                    base = f"{singular}_id"
    if base is None:
        base = "id" if "id" not in used_names else f"param_{param_ordinal}"

    candidate = base
    suffix = 2
    while candidate in used_names:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used_names.add(candidate)
    return candidate


def _cluster_rest_calls(
    calls: Sequence[_CapturedCall],
) -> dict[tuple[str, str, str], tuple[tuple[str, ...], list[_CapturedCall]]]:
    """Cluster REST calls by ``(origin, method)`` and template varying ID segments.

    Returns mapping ``(origin, method, path_template) -> (path_params, calls)``.
    """
    by_origin_method_depth: dict[tuple[str, str, int], list[_CapturedCall]] = {}
    for call in calls:
        key = (call.origin, call.method, len(call.segments))
        by_origin_method_depth.setdefault(key, []).append(call)

    clusters: dict[tuple[str, str, str], tuple[tuple[str, ...], list[_CapturedCall]]] = {}

    for (origin, method, depth), group in sorted(by_origin_method_depth.items()):
        if depth == 0:
            clusters[(origin, method, "/")] = ((), list(group))
            continue

        # Partition equal-depth paths by their literal-vs-ID skeleton so literal sibling
        # subroutes (e.g. /orders/summary) never block ID templating (/orders/101, /orders/102).
        skeleton_buckets: dict[tuple[str, ...], list[_CapturedCall]] = {}
        for call in group:
            skeleton = tuple(
                "*" if _classify_id_segment(seg) is not None else seg
                for seg in call.segments
            )
            skeleton_buckets.setdefault(skeleton, []).append(call)

        for skeleton, bucket_calls in sorted(skeleton_buckets.items()):
            templated_segments: list[str] = []
            param_names: list[str] = []
            used_names: set[str] = set()
            param_ordinal = 0

            for idx in range(depth):
                if skeleton[idx] != "*":
                    templated_segments.append(skeleton[idx])
                    continue

                observed_values = {c.segments[idx] for c in bucket_calls}
                if len(observed_values) >= 2 and all(
                    _classify_id_segment(v) is not None for v in observed_values
                ):
                    param_ordinal += 1
                    param_name = _build_param_name(
                        templated_segments,
                        idx,
                        used_names,
                        param_ordinal,
                    )
                    templated_segments.append(f"{{{param_name}}}")
                    param_names.append(param_name)
                else:
                    # Single distinct observed value (or non-varying); keep literal.
                    templated_segments.append(next(iter(observed_values)))

            template = "/" + "/".join(templated_segments)
            cluster_key = (origin, method, template)
            if cluster_key in clusters:
                existing_params, existing_calls = clusters[cluster_key]
                existing_calls.extend(bucket_calls)
                clusters[cluster_key] = (existing_params, existing_calls)
            else:
                clusters[cluster_key] = (tuple(param_names), list(bucket_calls))

    return clusters


# ---------------------------------------------------------------------------
# 2. GraphQL detection, operation extraction & APQ resolution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ParsedGraphQLCall:
    call: _CapturedCall
    operation_name: str | None
    operation_type: Literal["query", "mutation", "subscription"] | None
    query_text: str | None
    apq_hash: str | None
    variables: dict[str, Any] | None


def _looks_like_graphql_query_text(text: str) -> bool:
    stripped = _GQL_COMMENT_RE.sub("", text).strip()
    if not stripped:
        return False
    if "{" not in stripped or "}" not in stripped:
        return False
    return bool(
        stripped.startswith("{")
        or _GQL_OPERATION_RE.match(stripped)
        or stripped.startswith("fragment ")
    )


def _extract_graphql_payload(call: _CapturedCall) -> dict[str, Any] | None:
    """Return a GraphQL request payload dict if ``call`` is a GraphQL request, else ``None``."""
    req = call.req_body
    path_has_graphql = "/graphql" in call.path.lower()

    if isinstance(req, Mapping):
        extensions = req.get("extensions")
        persisted = (
            extensions.get("persistedQuery")
            if isinstance(extensions, Mapping)
            else None
        )
        has_apq = isinstance(persisted, Mapping) and isinstance(
            persisted.get("sha256Hash"), str
        )
        raw_query = req.get("query")
        has_query_str = isinstance(raw_query, str) and (
            path_has_graphql or _looks_like_graphql_query_text(raw_query)
        )
        has_op_name = isinstance(req.get("operationName"), str)
        if has_apq or has_op_name or has_query_str or path_has_graphql:
            return dict(req)

    # Support GraphQL over GET (common for Apollo APQ).
    if call.method == "GET" and call.query:
        qmap = {k: v for k, v in call.query}
        has_gql_query = any(
            key in qmap for key in ("query", "operationName", "extensions")
        )
        if has_gql_query and (
            path_has_graphql
            or "operationName" in qmap
            or "extensions" in qmap
            or _looks_like_graphql_query_text(qmap.get("query", ""))
        ):
            payload: dict[str, Any] = {}
            if "query" in qmap and (
                path_has_graphql or _looks_like_graphql_query_text(qmap["query"])
            ):
                payload["query"] = qmap["query"]
            if "operationName" in qmap:
                payload["operationName"] = qmap["operationName"]
            if "variables" in qmap:
                parsed_vars = _parse_json_value(qmap["variables"])
                if isinstance(parsed_vars, Mapping):
                    payload["variables"] = dict(parsed_vars)
            if "extensions" in qmap:
                parsed_ext = _parse_json_value(qmap["extensions"])
                if isinstance(parsed_ext, Mapping):
                    payload["extensions"] = dict(parsed_ext)
            if (
                "query" in payload
                or "operationName" in payload
                or (
                    isinstance(payload.get("extensions"), Mapping)
                    and isinstance(
                        payload["extensions"].get("persistedQuery"), Mapping
                    )
                    and isinstance(
                        payload["extensions"]["persistedQuery"].get("sha256Hash"), str
                    )
                )
            ):
                return payload

    if path_has_graphql and call.method == "POST":
        return {}
    return None


def _parse_graphql_query_header(
    query_text: str,
) -> tuple[Literal["query", "mutation", "subscription"], str | None]:
    stripped = _GQL_COMMENT_RE.sub("", query_text).strip()
    match = _GQL_OPERATION_RE.match(stripped)
    if match:
        op_type = match.group(1).lower()
        op_name = match.group(2)
        if op_type == "mutation":
            return "mutation", op_name
        if op_type == "subscription":
            return "subscription", op_name
        return "query", op_name
    return "query", None


def _is_apq_not_found_response(body: Any) -> bool:
    if not isinstance(body, Mapping):
        return False
    if body.get("data") is not None:
        return False
    errors = body.get("errors")
    if not isinstance(errors, list) or not errors:
        return False
    for err in errors:
        if isinstance(err, Mapping):
            msg = str(err.get("message") or "").lower()
            ext = err.get("extensions")
            code = str(ext.get("code") if isinstance(ext, Mapping) else "").lower()
            if "persistedquerynotfound" in msg.replace(" ", "") or code == "persisted_query_not_found":
                return True
    return False


def _cluster_graphql_calls(
    gql_pairs: Sequence[tuple[_CapturedCall, dict[str, Any]]],
) -> dict[
    tuple[str, str, str],
    tuple[Literal["query", "mutation", "subscription"], tuple[str, ...], list[_ParsedGraphQLCall]],
]:
    """Cluster GraphQL calls by operation name with two-pass APQ hash resolution."""
    parsed_calls: list[_ParsedGraphQLCall] = []
    # Pass 1: parse each request and build APQ hash -> (op_name, op_type, query_text) map.
    apq_registry: dict[
        str, tuple[str | None, Literal["query", "mutation", "subscription"], str]
    ] = {}
    apq_name_hints: dict[str, str] = {}

    for call, payload in gql_pairs:
        raw_op_name = payload.get("operationName")
        op_name = (
            raw_op_name.strip()
            if isinstance(raw_op_name, str) and raw_op_name.strip()
            else None
        )
        raw_query = payload.get("query")
        query_text = (
            raw_query if isinstance(raw_query, str) and raw_query.strip() else None
        )
        extensions = payload.get("extensions")
        persisted = (
            extensions.get("persistedQuery")
            if isinstance(extensions, Mapping)
            else None
        )
        raw_hash = persisted.get("sha256Hash") if isinstance(persisted, Mapping) else None
        apq_hash = (
            raw_hash.strip().lower()
            if isinstance(raw_hash, str) and raw_hash.strip()
            else None
        )
        raw_vars = payload.get("variables")
        variables = dict(raw_vars) if isinstance(raw_vars, Mapping) else None

        op_type: Literal["query", "mutation", "subscription"] | None = None
        if query_text is not None:
            op_type, extracted_name = _parse_graphql_query_header(query_text)
            if op_name is None and extracted_name:
                op_name = extracted_name
            if apq_hash is not None:
                apq_registry[apq_hash] = (op_name, op_type, query_text)
        elif apq_hash is not None and op_name is not None:
            apq_name_hints.setdefault(apq_hash, op_name)

        parsed_calls.append(
            _ParsedGraphQLCall(
                call=call,
                operation_name=op_name,
                operation_type=op_type,
                query_text=query_text,
                apq_hash=apq_hash,
                variables=variables,
            )
        )

    # Pass 2: resolve APQ hashes and assign deterministic operation names.
    clusters: dict[
        tuple[str, str, str],
        tuple[Literal["query", "mutation", "subscription"], set[str], list[_ParsedGraphQLCall]],
    ] = {}

    for item in parsed_calls:
        op_name = item.operation_name
        op_type = item.operation_type
        query_text = item.query_text

        if item.apq_hash is not None and item.apq_hash in apq_registry:
            reg_name, reg_type, reg_query = apq_registry[item.apq_hash]
            if op_name is None:
                op_name = reg_name
            if op_type is None:
                op_type = reg_type
            if query_text is None:
                query_text = reg_query
        if op_name is None and item.apq_hash is not None and item.apq_hash in apq_name_hints:
            op_name = apq_name_hints[item.apq_hash]

        if op_type is None:
            op_type = _infer_graphql_op_type_from_name(op_name)

        if op_name is None:
            if item.apq_hash is not None:
                op_name = f"persisted_{item.apq_hash[:12]}"
            elif query_text is not None:
                normalized = normalize_graphql_query(query_text)
                digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
                op_name = f"anonymous_{op_type}_{digest}"
            else:
                op_name = "anonymous"

        resolved = _ParsedGraphQLCall(
            call=item.call,
            operation_name=op_name,
            operation_type=op_type,
            query_text=query_text,
            apq_hash=item.apq_hash,
            variables=item.variables,
        )
        key = (item.call.origin, item.call.path, op_name)
        if key not in clusters:
            hashes: set[str] = {item.apq_hash} if item.apq_hash else set()
            clusters[key] = (op_type, hashes, [resolved])
        else:
            existing_type, existing_hashes, existing_items = clusters[key]
            if item.apq_hash:
                existing_hashes.add(item.apq_hash)
            existing_items.append(resolved)
            # Prefer explicit mutation/subscription over default query if seen.
            effective_type = existing_type
            if existing_type == "query" and op_type in ("mutation", "subscription"):
                effective_type = op_type
            clusters[key] = (effective_type, existing_hashes, existing_items)

    return {
        key: (op_type, tuple(sorted(hashes)), items)
        for key, (op_type, hashes, items) in clusters.items()
    }


def _infer_graphql_op_type_from_name(
    op_name: str | None,
) -> Literal["query", "mutation", "subscription"]:
    if not op_name:
        return "query"
    first_word = _to_snake_case(op_name).split("_", 1)[0]
    if (
        first_word in _GQL_CREATE_PREFIXES
        or first_word in _GQL_UPDATE_PREFIXES
        or first_word in _GQL_DELETE_PREFIXES
        or first_word in _ACTION_VERB_SEGMENTS
    ):
        return "mutation"
    return "query"


# ---------------------------------------------------------------------------
# 3. JSON Schema inference
# ---------------------------------------------------------------------------


def _json_type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, Mapping):
        return "object"
    return "string"


def _sorted_json_types(type_set: set[str]) -> list[str]:
    effective = set(type_set)
    if "integer" in effective and "number" in effective:
        effective.discard("integer")
    has_null = "null" in effective
    non_null = sorted(t for t in effective if t != "null")
    if has_null:
        non_null.append("null")
    return non_null


def infer_json_schema(
    examples: Sequence[Any],
    *,
    max_depth: int = MAX_SCHEMA_DEPTH,
) -> dict[str, Any]:
    """Merge JSON example values into a deterministic JSON Schema dict."""
    if not examples:
        return {}
    return _infer_schema_recursive(examples, depth=0, max_depth=max(1, max_depth))


def _infer_schema_recursive(
    values: Sequence[Any],
    *,
    depth: int,
    max_depth: int,
) -> dict[str, Any]:
    if not values:
        return {}

    types = _sorted_json_types({_json_type_of(v) for v in values})
    schema: dict[str, Any] = {
        "type": types[0] if len(types) == 1 else types,
    }

    # String enum inference: <= 12 distinct values AND >= 3 string examples.
    str_values = [v for v in values if isinstance(v, str)]
    if len(str_values) >= MIN_ENUM_EXAMPLES and set(types).issubset({"string", "null"}):
        distinct = sorted(set(str_values))
        if 1 <= len(distinct) <= MAX_ENUM_VALUES:
            if "null" in types:
                schema["enum"] = [*distinct, None]
            else:
                schema["enum"] = distinct

    if depth >= max_depth:
        return schema

    obj_examples = [v for v in values if isinstance(v, Mapping)]
    if obj_examples:
        all_keys = sorted({str(k) for obj in obj_examples for k in obj.keys()})
        properties: dict[str, Any] = {}
        required: list[str] = []
        for key in all_keys:
            field_vals = [obj[key] for obj in obj_examples if key in obj]
            if len(field_vals) == len(obj_examples):
                required.append(key)
            properties[key] = _infer_schema_recursive(
                field_vals,
                depth=depth + 1,
                max_depth=max_depth,
            )
        schema["properties"] = properties
        if required:
            schema["required"] = required

    arr_examples = [v for v in values if isinstance(v, list)]
    if arr_examples:
        elem_values = [elem for arr in arr_examples for elem in arr]
        if elem_values:
            schema["items"] = _infer_schema_recursive(
                elem_values,
                depth=depth + 1,
                max_depth=max_depth,
            )
        else:
            schema["items"] = {}

    return schema


# ---------------------------------------------------------------------------
# 4. Deterministic endpoint kind labeling
# ---------------------------------------------------------------------------


def _response_cardinality(
    response_bodies: Sequence[Any],
) -> Literal["collection", "item", "unknown"]:
    saw_item = False
    for body in response_bodies:
        if isinstance(body, list):
            return "collection"
        if isinstance(body, Mapping):
            for key in _COLLECTION_ENVELOPE_KEYS:
                if key in body and isinstance(body[key], list):
                    return "collection"
            # Domain envelope such as {"orders": [...], "total": 10} or {"orders": [...]}.
            list_keys = [k for k, v in body.items() if isinstance(v, list)]
            other_keys = set(body.keys()) - set(list_keys)
            if len(list_keys) == 1 and (
                not other_keys or other_keys.issubset(_PAGINATION_META_KEYS)
            ):
                return "collection"
            saw_item = True
    return "item" if saw_item else "unknown"


def _is_plural_segment(segment: str) -> bool:
    cleaned = _to_snake_case(segment)
    if not cleaned:
        return False
    return _singularize(cleaned) != cleaned


def _is_action_segment(segment: str) -> bool:
    cleaned = _to_snake_case(segment)
    if not cleaned:
        return False
    if cleaned in _ACTION_VERB_SEGMENTS:
        return True
    first_word = cleaned.split("_", 1)[0]
    return first_word in _ACTION_VERB_SEGMENTS and "_" in cleaned


def label_rest_endpoint_kind(
    method: str,
    path_template: str,
    *,
    query_params: Sequence[str] = (),
    response_bodies: Sequence[Any] = (),
) -> EndpointKind:
    """Deterministically label a REST endpoint kind."""
    upper_method = method.strip().upper()
    segments = _path_segments(path_template)
    last_seg = segments[-1] if segments else ""
    last_lower = _to_snake_case(last_seg)
    trailing_is_param = bool(_OPENAPI_PARAM_RE.fullmatch(last_seg))
    prev_is_param = len(segments) >= 2 and bool(_OPENAPI_PARAM_RE.fullmatch(segments[-2]))
    query_lower = {q.strip().lower() for q in query_params if q}

    if upper_method == "DELETE":
        return "delete"

    if upper_method in ("PUT", "PATCH"):
        if not trailing_is_param and _is_action_segment(last_seg):
            return "action"
        return "update"

    if upper_method == "POST":
        if not trailing_is_param and last_lower in _SEARCH_PATH_SEGMENTS:
            return "search"
        if not trailing_is_param and _is_action_segment(last_seg):
            return "action"
        if prev_is_param and not trailing_is_param and not _is_plural_segment(last_seg):
            return "action"
        if trailing_is_param:
            return "action"
        return "create"

    # GET (or fallback read)
    if not trailing_is_param and last_lower in _SEARCH_PATH_SEGMENTS:
        return "search"
    if query_lower & _SEARCH_QUERY_PARAMS:
        return "search"
    if trailing_is_param:
        return "get"

    cardinality = _response_cardinality(response_bodies)
    if cardinality == "collection":
        return "list"
    if cardinality == "item":
        return "get"

    if _is_plural_segment(last_seg):
        return "list"
    return "get"


def label_graphql_endpoint_kind(
    operation_type: Literal["query", "mutation", "subscription"],
    operation_name: str,
    *,
    variable_names: Sequence[str] = (),
    response_bodies: Sequence[Any] = (),
) -> EndpointKind:
    """Deterministically label a GraphQL operation kind."""
    snake = _to_snake_case(operation_name)
    first_word = snake.split("_", 1)[0] if snake else ""
    var_lower = {v.strip().lower() for v in variable_names if v}

    if operation_type == "mutation":
        if first_word in _GQL_CREATE_PREFIXES:
            return "create"
        if first_word in _GQL_UPDATE_PREFIXES:
            return "update"
        if first_word in _GQL_DELETE_PREFIXES:
            return "delete"
        return "action"

    # Query / subscription
    if first_word in _GQL_SEARCH_PREFIXES or (var_lower & _SEARCH_QUERY_PARAMS):
        return "search"
    if first_word in _GQL_LIST_PREFIXES or operation_name.startswith(("getAll", "fetchAll")):
        return "list"

    # Unwrap GraphQL {"data": {rootField: ...}} before inspecting cardinality.
    unwrapped: list[Any] = []
    for body in response_bodies:
        if isinstance(body, Mapping) and isinstance(body.get("data"), Mapping):
            data_map = body["data"]
            values = [v for v in data_map.values() if v is not None]
            if len(values) == 1:
                unwrapped.append(values[0])
            else:
                unwrapped.append(data_map)
        elif body is not None:
            unwrapped.append(body)

    cardinality = _response_cardinality(unwrapped)
    if cardinality == "collection":
        return "list"
    if cardinality == "item":
        return "get"

    if first_word in ("get", "fetch", "load", "read", "me", "viewer", "current"):
        return "get"
    if snake and _is_plural_segment(snake):
        return "list"
    return "get"


# ---------------------------------------------------------------------------
# 5. Entity, foreign key & validation constraint inference
# ---------------------------------------------------------------------------


def _resource_entity_hint_from_path(path_template: str) -> str:
    """Extract the primary singular entity name from a REST path template."""
    segments = _path_segments(path_template)
    for seg in reversed(segments):
        if _OPENAPI_PARAM_RE.fullmatch(seg):
            continue
        if _classify_id_segment(seg) is not None:
            continue
        lower = seg.strip().lower()
        if lower in _NAMESPACE_SEGMENTS or _VERSION_SEGMENT_RE.fullmatch(lower):
            continue
        if _is_action_segment(seg) or lower in _SEARCH_PATH_SEGMENTS:
            continue
        singular = _singularize(seg)
        if singular:
            return singular
    return ""


def _is_non_null_scalar(value: Any) -> bool:
    return value is not None and isinstance(value, (int, float, str)) and not isinstance(value, bool)


def _entity_pk_field(obj: Mapping[str, Any], entity_hint: str) -> str | None:
    if "id" in obj and _is_non_null_scalar(obj["id"]):
        return "id"
    if entity_hint:
        candidate = f"{entity_hint}_id"
        if candidate in obj and _is_non_null_scalar(obj[candidate]):
            return candidate
        # Also allow camelCase <entity>Id
        parts = entity_hint.split("_")
        camel = parts[0] + "".join(p.capitalize() for p in parts[1:]) + "Id"
        if camel in obj and _is_non_null_scalar(obj[camel]):
            return camel
    return None


class _EntityAccumulator:
    """Mutable internal builder for entity candidates, nested refs, and constraints."""

    def __init__(self) -> None:
        self.records: dict[str, list[dict[str, Any]]] = {}
        self.pk_votes: dict[str, dict[str, int]] = {}
        self.source_endpoints: dict[str, set[str]] = {}
        self.nested_refs: dict[str, set[tuple[str, str]]] = {}
        self.constraints: dict[str, set[ColumnConstraint]] = {}

    def add_record(
        self,
        entity_name: str,
        obj: Mapping[str, Any],
        *,
        pk_field: str,
        source_endpoint: str,
        depth: int = 0,
    ) -> None:
        canonical = _singularize(entity_name)
        if not canonical or canonical in _GENERIC_ERROR_KEYS:
            return
        record = dict(obj)
        self.records.setdefault(canonical, []).append(record)
        votes = self.pk_votes.setdefault(canonical, {})
        votes[pk_field] = votes.get(pk_field, 0) + 1
        if source_endpoint:
            self.source_endpoints.setdefault(canonical, set()).add(source_endpoint)

        if depth >= MAX_SCHEMA_DEPTH:
            return

        # Recurse into nested objects carrying id and nested arrays of entity objects.
        for key, val in record.items():
            key_str = str(key)
            if isinstance(val, Mapping):
                child_hint = _singularize(key_str)
                child_pk = _entity_pk_field(val, child_hint)
                if child_pk is not None and child_hint:
                    self.add_record(
                        child_hint,
                        val,
                        pk_field=child_pk,
                        source_endpoint=source_endpoint,
                        depth=depth + 1,
                    )
                    self.nested_refs.setdefault(canonical, set()).add(
                        (key_str, child_hint)
                    )
            elif isinstance(val, list) and val:
                child_hint = _singularize(key_str)
                for elem in val:
                    if isinstance(elem, Mapping):
                        elem_pk = _entity_pk_field(elem, child_hint)
                        if elem_pk is not None and child_hint:
                            self.add_record(
                                child_hint,
                                elem,
                                pk_field=elem_pk,
                                source_endpoint=source_endpoint,
                                depth=depth + 1,
                            )

    def ingest_response_body(
        self,
        body: Any,
        *,
        entity_hint: str,
        source_endpoint: str,
        depth: int = 0,
    ) -> None:
        if body is None or depth >= MAX_SCHEMA_DEPTH:
            return

        if isinstance(body, list):
            for elem in body:
                if isinstance(elem, Mapping):
                    pk = _entity_pk_field(elem, entity_hint)
                    if pk is not None and entity_hint:
                        self.add_record(
                            entity_hint,
                            elem,
                            pk_field=pk,
                            source_endpoint=source_endpoint,
                            depth=depth + 1,
                        )
            return

        if not isinstance(body, Mapping):
            return

        # Direct entity object.
        direct_pk = _entity_pk_field(body, entity_hint)
        if direct_pk is not None and entity_hint:
            self.add_record(
                entity_hint,
                body,
                pk_field=direct_pk,
                source_endpoint=source_endpoint,
                depth=depth + 1,
            )
            return

        # Envelope / paginated / GraphQL data container.
        for key, val in body.items():
            key_str = str(key)
            key_lower = key_str.lower()
            if key_lower in _PAGINATION_META_KEYS:
                continue

            if isinstance(val, list):
                if key_lower == "edges":
                    nodes = [
                        e["node"]
                        for e in val
                        if isinstance(e, Mapping) and isinstance(e.get("node"), Mapping)
                    ]
                    if nodes:
                        self.ingest_response_body(
                            nodes,
                            entity_hint=entity_hint,
                            source_endpoint=source_endpoint,
                            depth=depth + 1,
                        )
                        continue
                child_hint = (
                    entity_hint
                    if key_lower in _COLLECTION_ENVELOPE_KEYS and entity_hint
                    else _singularize(key_str)
                )
                self.ingest_response_body(
                    val,
                    entity_hint=child_hint,
                    source_endpoint=source_endpoint,
                    depth=depth + 1,
                )
            elif isinstance(val, Mapping):
                if key_lower == "data":
                    self.ingest_response_body(
                        val,
                        entity_hint=entity_hint,
                        source_endpoint=source_endpoint,
                        depth=depth + 1,
                    )
                else:
                    child_hint = _singularize(key_str) or entity_hint
                    child_pk = _entity_pk_field(val, child_hint)
                    if child_pk is not None and child_hint:
                        self.add_record(
                            child_hint,
                            val,
                            pk_field=child_pk,
                            source_endpoint=source_endpoint,
                            depth=depth + 1,
                        )
                    else:
                        self.ingest_response_body(
                            val,
                            entity_hint=child_hint,
                            source_endpoint=source_endpoint,
                            depth=depth + 1,
                        )

    def add_constraint(self, entity_name: str, constraint: ColumnConstraint) -> None:
        canonical = _singularize(entity_name)
        if not canonical:
            return
        self.constraints.setdefault(canonical, set()).add(constraint)

    def finalize(self) -> tuple[InferredEntity, ...]:
        all_entity_names = sorted(set(self.records.keys()) | set(self.constraints.keys()))
        if not all_entity_names:
            return ()

        # Determine primary key per entity.
        pk_by_entity: dict[str, str] = {}
        for name in all_entity_names:
            votes = self.pk_votes.get(name)
            if votes:
                # Prefer "id" on ties, else highest count then lexicographical.
                pk_by_entity[name] = sorted(
                    votes.items(),
                    key=lambda item: (-item[1], 0 if item[0] == "id" else 1, item[0]),
                )[0][0]
            else:
                pk_by_entity[name] = "id"

        # Lookup table matching both singular and common plural forms to canonical name.
        known_lookup: dict[str, str] = {}
        for name in all_entity_names:
            known_lookup[name] = name
            known_lookup[_singularize(name)] = name

        entities: list[InferredEntity] = []
        for name in all_entity_names:
            records = self.records.get(name, [])
            merged = infer_json_schema(records) if records else {}
            fields = dict(merged.get("properties", {})) if isinstance(merged, Mapping) else {}
            required_fields = tuple(merged.get("required", ())) if isinstance(merged, Mapping) else ()
            pk = pk_by_entity[name]

            fk_set: set[ForeignKeyRef] = set()

            # 1. Nested {id: ...} object references.
            for col_name, target_entity in sorted(self.nested_refs.get(name, set())):
                if target_entity in pk_by_entity:
                    fk_set.add(
                        ForeignKeyRef(
                            column=col_name,
                            target_entity=target_entity,
                            target_column=pk_by_entity[target_entity],
                            inference_source="nested_object",
                        )
                    )

            # 2. <entity>_id / <entity>Id suffix foreign keys matching known entities.
            for col_name in sorted(fields.keys()):
                if col_name == pk:
                    continue
                target_entity = _match_fk_suffix(col_name, known_lookup)
                if target_entity is not None:
                    fk_set.add(
                        ForeignKeyRef(
                            column=col_name,
                            target_entity=target_entity,
                            target_column=pk_by_entity[target_entity],
                            inference_source="suffix_id",
                        )
                    )

            sorted_fks = tuple(
                sorted(
                    fk_set,
                    key=lambda fk: (
                        fk.column,
                        fk.target_entity,
                        fk.target_column,
                        fk.inference_source,
                    ),
                )
            )
            sorted_constraints = tuple(
                sorted(
                    self.constraints.get(name, set()),
                    key=lambda c: (c.column, c.status, c.message, c.source_endpoint, c.rule),
                )
            )

            entities.append(
                InferredEntity(
                    name=name,
                    primary_key=pk,
                    fields=fields,
                    required_fields=required_fields,
                    foreign_keys=sorted_fks,
                    constraints=sorted_constraints,
                    source_endpoints=tuple(sorted(self.source_endpoints.get(name, set()))),
                    example_count=len(records),
                )
            )

        return tuple(entities)


def _match_fk_suffix(column_name: str, known_lookup: Mapping[str, str]) -> str | None:
    snake = _to_snake_case(column_name)
    if not snake.endswith("_id") or snake == "id":
        return None
    prefix = snake[:-3]
    if not prefix:
        return None
    candidates = [prefix, _singularize(prefix)]
    # Also support role-prefixed FKs such as parent_order_id -> order.
    if "_" in prefix:
        tail = prefix.rsplit("_", 1)[-1]
        candidates.extend([tail, _singularize(tail)])
    for cand in candidates:
        if cand in known_lookup:
            return known_lookup[cand]
    return None


def _classify_constraint_rule(message: str, code: str = "") -> str:
    combined = f"{code} {message}".lower()
    if any(tok in combined for tok in ("required", "missing", "cannot be blank", "may not be null", "must not be empty")):
        return "required"
    if any(tok in combined for tok in ("already exists", "already taken", "unique", "duplicate")):
        return "unique"
    if any(tok in combined for tok in ("must be one of", "not a valid choice", "allowed values", "enum")):
        return "enum"
    if any(tok in combined for tok in (">=", "greater than", "at least", "minimum", "not_ge", "not_gt", "min_length", "too short", "positive")):
        return "min"
    if any(tok in combined for tok in ("<=", "less than", "at most", "maximum", "not_le", "not_lt", "max_length", "too long")):
        return "max"
    if any(tok in combined for tok in ("email", "uuid", "url", "date", "format", "pattern", "regex", "invalid")):
        return "format"
    return "validation"


def _extract_validation_constraints(
    body: Any,
    *,
    status: int,
    source_endpoint: str,
) -> list[ColumnConstraint]:
    """Parse common 400/422 validation error payloads into ``ColumnConstraint`` entries."""
    if status not in (400, 422) or not isinstance(body, Mapping):
        return []

    found: list[ColumnConstraint] = []

    def _add(column: str, message: str, code: str = "") -> None:
        col = column.strip()
        msg = message.strip()
        if not col or not msg or col.lower() in _GENERIC_ERROR_KEYS:
            return
        found.append(
            ColumnConstraint(
                column=col,
                message=msg,
                status=status,
                source_endpoint=source_endpoint,
                rule=_classify_constraint_rule(msg, code),
                code=code.strip(),
            )
        )

    # Pattern 1: {"errors": {"email": ["invalid"]}} or {"field_errors": {...}}
    for container_key in ("errors", "field_errors", "fieldErrors", "validation_errors", "fields"):
        container = body.get(container_key)
        if isinstance(container, Mapping):
            for field_name, raw_msgs in container.items():
                if isinstance(raw_msgs, str):
                    _add(str(field_name), raw_msgs)
                elif isinstance(raw_msgs, list):
                    for item in raw_msgs:
                        if isinstance(item, str):
                            _add(str(field_name), item)
                        elif isinstance(item, Mapping):
                            msg = str(item.get("msg") or item.get("message") or item.get("error") or "")
                            code = str(item.get("code") or item.get("type") or "")
                            _add(str(field_name), msg, code)
        elif isinstance(container, list):
            for item in container:
                if not isinstance(item, Mapping):
                    continue
                col = _extract_error_item_column(item)
                msg = str(
                    item.get("msg")
                    or item.get("message")
                    or item.get("reason")
                    or item.get("error")
                    or ""
                )
                code = str(item.get("code") or item.get("type") or "")
                if col and msg:
                    _add(col, msg, code)

    # Pattern 2: FastAPI / Pydantic {"detail": [{"loc": ["body", "qty"], "msg": "must be >= 1"}]}
    detail = body.get("detail")
    if isinstance(detail, list):
        for item in detail:
            if not isinstance(item, Mapping):
                continue
            col = _extract_error_item_column(item)
            msg = str(item.get("msg") or item.get("message") or item.get("error") or "")
            code = str(item.get("type") or item.get("code") or "")
            if col and msg:
                _add(col, msg, code)

    # Pattern 3: RFC 7807 / Spring / Zod lists: violations / issues / invalid_params
    for list_key in ("violations", "issues", "invalid_params", "invalidParams"):
        items = body.get(list_key)
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                col = _extract_error_item_column(item)
                msg = str(
                    item.get("message")
                    or item.get("msg")
                    or item.get("reason")
                    or item.get("error")
                    or ""
                )
                code = str(item.get("code") or item.get("type") or "")
                if col and msg:
                    _add(col, msg, code)

    # Pattern 4: Flat DRF-style {"email": ["invalid"], "qty": ["must be >= 1"]}
    if not found:
        for key, val in body.items():
            key_str = str(key)
            if key_str.lower() in _GENERIC_ERROR_KEYS:
                continue
            if isinstance(val, list) and val and all(isinstance(v, str) for v in val):
                for msg in val:
                    _add(key_str, msg)

    return found


def _extract_error_item_column(item: Mapping[str, Any]) -> str:
    for direct_key in ("field", "param", "name", "propertyPath", "property_path", "column"):
        raw = item.get(direct_key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    for path_key in ("loc", "path"):
        raw_loc = item.get(path_key)
        if isinstance(raw_loc, list):
            parts = [str(p).strip() for p in raw_loc if str(p).strip()]
            while parts and parts[0].lower() in _VALIDATION_LOC_SCOPES:
                parts.pop(0)
            if parts:
                return ".".join(parts)
        elif isinstance(raw_loc, str) and raw_loc.strip():
            return raw_loc.strip()
    return ""


# ---------------------------------------------------------------------------
# 6. OpenAPI parsing & precedence fusion
# ---------------------------------------------------------------------------


def _parse_openapi_input(
    openapi: Mapping[str, Any] | OpenApiDigest | str | None,
    bp_openapi: OpenApiDigest | None,
) -> Mapping[str, Any] | OpenApiDigest | None:
    if openapi is None:
        return bp_openapi
    if isinstance(openapi, OpenApiDigest):
        return openapi
    if isinstance(openapi, Mapping):
        return openapi
    if isinstance(openapi, str):
        stripped = openapi.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except ValueError:
            try:
                import yaml  # type: ignore[import-untyped]
            except ImportError as exc:
                raise ValueError(
                    "OpenAPI input is not valid JSON and PyYAML is not available"
                ) from exc
            try:
                parsed = yaml.safe_load(stripped)
            except Exception as exc:
                raise ValueError(f"Failed to parse OpenAPI YAML: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise ValueError("OpenAPI specification must parse to a JSON/YAML object")
        return parsed
    raise TypeError(
        f"openapi must be a Mapping, OpenApiDigest, str, or None; got {type(openapi).__name__}"
    )


def _resolve_json_pointer(
    root: Mapping[str, Any],
    ref: str,
) -> Any:
    if not ref.startswith("#/"):
        return None
    parts = [
        part.replace("~1", "/").replace("~0", "~")
        for part in ref[2:].split("/")
    ]
    current: Any = root
    for part in parts:
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return None
    return current


def _resolve_openapi_schema(
    schema: Any,
    root: Mapping[str, Any],
    *,
    seen_refs: frozenset[str] = frozenset(),
    depth: int = 0,
) -> dict[str, Any] | None:
    if not isinstance(schema, Mapping):
        return None
    if depth >= MAX_REF_DEPTH:
        return {"type": "object"}

    ref = schema.get("$ref")
    if isinstance(ref, str):
        if ref in seen_refs:
            return {"type": "object"}
        target = _resolve_json_pointer(root, ref)
        if isinstance(target, Mapping):
            resolved = _resolve_openapi_schema(
                target,
                root,
                seen_refs=seen_refs | {ref},
                depth=depth + 1,
            )
            if resolved is None:
                return None
            # Preserve sibling keys (e.g. description/nullable) if any.
            extras = {
                k: v for k, v in schema.items() if k != "$ref"
            }
            if extras:
                merged = dict(resolved)
                for k, v in extras.items():
                    if k not in merged:
                        merged[k] = v
                return merged
            return resolved
        return dict(schema)

    out: dict[str, Any] = {}
    for key, val in schema.items():
        if key == "properties" and isinstance(val, Mapping):
            out["properties"] = {
                str(pk): _resolve_openapi_schema(
                    pv, root, seen_refs=seen_refs, depth=depth + 1
                )
                or dict(pv)
                if isinstance(pv, Mapping)
                else pv
                for pk, pv in sorted(val.items())
            }
        elif key == "items" and isinstance(val, Mapping):
            out["items"] = (
                _resolve_openapi_schema(val, root, seen_refs=seen_refs, depth=depth + 1)
                or dict(val)
            )
        elif key in ("allOf", "oneOf", "anyOf") and isinstance(val, list):
            out[key] = [
                _resolve_openapi_schema(item, root, seen_refs=seen_refs, depth=depth + 1)
                or dict(item)
                if isinstance(item, Mapping)
                else item
                for item in val
            ]
        elif key == "additionalProperties" and isinstance(val, Mapping):
            out[key] = (
                _resolve_openapi_schema(val, root, seen_refs=seen_refs, depth=depth + 1)
                or dict(val)
            )
        else:
            out[key] = val
    return out


def _pick_json_content_schema(
    content: Any,
    root: Mapping[str, Any],
) -> dict[str, Any] | None:
    if not isinstance(content, Mapping):
        return None
    for preferred in ("application/json", "text/json"):
        entry = content.get(preferred)
        if isinstance(entry, Mapping) and "schema" in entry:
            return _resolve_openapi_schema(entry["schema"], root)
    for mime, entry in sorted(content.items()):
        if isinstance(entry, Mapping) and "schema" in entry:
            mime_lower = str(mime).lower()
            if mime_lower.endswith("+json") or "json" in mime_lower:
                return _resolve_openapi_schema(entry["schema"], root)
    for _mime, entry in sorted(content.items()):
        if isinstance(entry, Mapping) and "schema" in entry:
            return _resolve_openapi_schema(entry["schema"], root)
    return None


def _extract_openapi_operations(
    spec: Mapping[str, Any] | OpenApiDigest,
    *,
    default_origin: str,
) -> list[_OpenApiOperation]:
    operations: list[_OpenApiOperation] = []

    if isinstance(spec, OpenApiDigest):
        origin = default_origin
        base_paths: list[str] = [""]
        if spec.servers:
            parsed = urlsplit(spec.servers[0])
            if parsed.scheme and parsed.netloc:
                origin = _normalize_origin_key(f"{parsed.scheme}://{parsed.netloc}")
            if parsed.path and parsed.path != "/":
                base_paths.append(parsed.path.rstrip("/"))
        root_doc: Mapping[str, Any] = {"components": {"schemas": dict(spec.schemas)}}
        for op in spec.operations:
            if not isinstance(op, Mapping):
                continue
            method = str(op.get("method") or "GET").strip().upper()
            if method not in _HTTP_METHODS:
                continue
            raw_path = _clean_path(str(op.get("path") or "/"))
            path_params = tuple(
                m.group(1)
                for seg in _path_segments(raw_path)
                if (m := _OPENAPI_PARAM_RE.fullmatch(seg))
            )
            req_schema = _resolve_openapi_schema(op.get("request_schema"), root_doc)
            if req_schema is None and isinstance(op.get("requestBody"), Mapping):
                req_schema = _pick_json_content_schema(
                    op["requestBody"].get("content"), root_doc
                )
            resp_schema = _resolve_openapi_schema(op.get("response_schema"), root_doc)
            if resp_schema is None and isinstance(op.get("responses"), Mapping):
                resp_schema, status_codes = _extract_openapi_response(
                    op["responses"], root_doc
                )
            else:
                status_codes = ()
            match_templates = tuple(
                dict.fromkeys(
                    _clean_path(f"{prefix}{raw_path}") for prefix in base_paths
                )
            )
            op_id = op.get("operationId")
            operations.append(
                _OpenApiOperation(
                    method=method,
                    path_template=raw_path,
                    match_templates=match_templates,
                    origin=origin,
                    operation_id=str(op_id) if isinstance(op_id, str) and op_id else None,
                    path_params=path_params,
                    query_params=(),
                    request_schema=req_schema,
                    response_schema=resp_schema,
                    status_codes=status_codes,
                )
            )
        return operations

    # Full OpenAPI 3.x / Swagger 2.0 document
    origin = default_origin
    base_paths = [""]
    servers = spec.get("servers")
    if isinstance(servers, list) and servers:
        first_server = servers[0]
        server_url = (
            first_server.get("url")
            if isinstance(first_server, Mapping)
            else first_server
        )
        if isinstance(server_url, str) and server_url.strip():
            parsed = urlsplit(server_url.strip())
            if parsed.scheme and parsed.netloc:
                origin = _normalize_origin_key(f"{parsed.scheme}://{parsed.netloc}")
            if parsed.path and parsed.path != "/":
                base_paths.append(parsed.path.rstrip("/"))
    elif isinstance(spec.get("basePath"), str) and spec["basePath"].strip() not in ("", "/"):
        base_paths.append(spec["basePath"].strip().rstrip("/"))

    paths = spec.get("paths")
    if not isinstance(paths, Mapping):
        return operations

    for raw_path, path_item in sorted(paths.items()):
        if not isinstance(path_item, Mapping):
            continue
        cleaned_path = _clean_path(str(raw_path))
        path_level_params = (
            path_item.get("parameters")
            if isinstance(path_item.get("parameters"), list)
            else []
        )

        for method_lower in ("get", "post", "put", "patch", "delete"):
            op_obj = path_item.get(method_lower)
            if not isinstance(op_obj, Mapping):
                continue
            method = method_lower.upper()
            op_params = list(path_level_params)
            if isinstance(op_obj.get("parameters"), list):
                op_params.extend(op_obj["parameters"])

            query_params_set: set[str] = set()
            swagger_body_schema: dict[str, Any] | None = None
            for raw_param in op_params:
                param = (
                    _resolve_openapi_schema(raw_param, spec)
                    if isinstance(raw_param, Mapping)
                    else None
                )
                if not isinstance(param, Mapping):
                    continue
                location = str(param.get("in") or "").lower()
                pname = str(param.get("name") or "").strip()
                if location == "query" and pname:
                    query_params_set.add(pname)
                elif location == "body" and "schema" in param:
                    swagger_body_schema = _resolve_openapi_schema(param["schema"], spec)

            req_schema = swagger_body_schema
            req_body = op_obj.get("requestBody")
            if isinstance(req_body, Mapping):
                resolved_req_body = _resolve_openapi_schema(req_body, spec) or req_body
                if isinstance(resolved_req_body, Mapping):
                    req_schema = _pick_json_content_schema(
                        resolved_req_body.get("content"), spec
                    )

            resp_schema, status_codes = _extract_openapi_response(
                op_obj.get("responses"), spec
            )
            path_params = tuple(
                m.group(1)
                for seg in _path_segments(cleaned_path)
                if (m := _OPENAPI_PARAM_RE.fullmatch(seg))
            )
            match_templates = tuple(
                dict.fromkeys(
                    _clean_path(f"{prefix}{cleaned_path}") for prefix in base_paths
                )
            )
            op_id = op_obj.get("operationId")
            operations.append(
                _OpenApiOperation(
                    method=method,
                    path_template=cleaned_path,
                    match_templates=match_templates,
                    origin=origin,
                    operation_id=str(op_id) if isinstance(op_id, str) and op_id else None,
                    path_params=path_params,
                    query_params=tuple(sorted(query_params_set)),
                    request_schema=req_schema,
                    response_schema=resp_schema,
                    status_codes=status_codes,
                )
            )
    return operations


def _extract_openapi_response(
    responses: Any,
    root: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, tuple[int, ...]]:
    if not isinstance(responses, Mapping):
        return None, ()
    codes: list[int] = []
    preferred_keys: list[tuple[int, str]] = []
    for raw_code in responses.keys():
        code_str = str(raw_code).strip()
        if code_str.isdigit():
            code_int = int(code_str)
            codes.append(code_int)
            if 200 <= code_int < 300:
                preferred_keys.append((code_int, code_str))
        elif code_str.upper() == "2XX":
            preferred_keys.append((299, code_str))
        elif code_str.lower() == "default":
            preferred_keys.append((999, code_str))

    preferred_keys.sort(key=lambda item: (item[0], item[1]))
    for _rank, key in preferred_keys:
        resp_obj = responses.get(key)
        if not isinstance(resp_obj, Mapping):
            continue
        resolved = _resolve_openapi_schema(resp_obj, root) or resp_obj
        if not isinstance(resolved, Mapping):
            continue
        schema = _pick_json_content_schema(resolved.get("content"), root)
        if schema is None and "schema" in resolved:
            schema = _resolve_openapi_schema(resolved["schema"], root)
        if schema is not None:
            return schema, tuple(sorted(set(codes)))
    return None, tuple(sorted(set(codes)))


def _openapi_template_matches_path(template: str, concrete_path: str) -> bool:
    t_segs = _path_segments(template)
    p_segs = _path_segments(concrete_path)
    if len(t_segs) != len(p_segs):
        return False
    for t_seg, p_seg in zip(t_segs, p_segs):
        if _OPENAPI_PARAM_RE.fullmatch(t_seg):
            if not p_seg:
                return False
        elif t_seg != p_seg:
            return False
    return True


def _openapi_template_specificity(template: str) -> tuple[int, int]:
    """Higher tuple = more specific match (more literal segments)."""
    segs = _path_segments(template)
    literal_count = sum(1 for s in segs if not _OPENAPI_PARAM_RE.fullmatch(s))
    return (literal_count, len(segs))


# ---------------------------------------------------------------------------
# Main inference pipeline
# ---------------------------------------------------------------------------


def _collect_captured_calls(
    bp: SiteBlueprint,
    *,
    blueprint_root: Path | None,
    inline_bodies: Mapping[str, Any] | None,
) -> list[_CapturedCall]:
    calls: list[_CapturedCall] = []
    seen_mutation_keys: set[tuple[str, str, str, str | None, int | None, str | None]] = set()

    for exchange in bp.exchanges:
        method = exchange.method.strip().upper()
        origin = _normalize_origin_key(exchange.origin, exchange.url)
        path = _clean_path(exchange.path)
        mime = _effective_mime(exchange.mime, exchange.resp_headers)
        if _is_ignored_call(origin, path, mime, exchange.resource_type, method):
            continue

        req_body = _load_json_body(
            exchange.req_body_ref,
            blueprint_root=blueprint_root,
            inline_bodies=inline_bodies,
            inline_fallback=getattr(exchange, "req_body", None),
        )
        resp_body = _load_json_body(
            exchange.resp_body_ref,
            blueprint_root=blueprint_root,
            inline_bodies=inline_bodies,
            inline_fallback=getattr(exchange, "resp_body", None),
        )
        query_pairs = tuple(
            (str(k), str(v)) for k, v in exchange.query
        )
        if not query_pairs and "?" in exchange.url:
            query_pairs = tuple(parse_qsl(urlsplit(exchange.url).query, keep_blank_values=True))

        calls.append(
            _CapturedCall(
                exchange_id=exchange.id,
                origin=origin,
                method=method,
                path=path,
                segments=_path_segments(path),
                query=query_pairs,
                status=exchange.status,
                mime=mime,
                resource_type=exchange.resource_type,
                req_body=req_body,
                resp_body=resp_body,
                is_mutation_probe=False,
            )
        )
        if method in _MUTATING_METHODS:
            seen_mutation_keys.add(
                (
                    method,
                    origin,
                    path,
                    exchange.req_body_ref,
                    exchange.status,
                    exchange.resp_body_ref,
                )
            )

    for probe in bp.mutations:
        method = probe.method.strip().upper()
        origin = _normalize_origin_key(probe.origin, probe.url)
        path = _clean_path(probe.path)
        mime = _effective_mime(probe.content_type, probe.req_headers)
        if _is_ignored_call(origin, path, mime, "fetch", method):
            continue
        dedup_key = (
            method,
            origin,
            path,
            probe.req_body_ref,
            probe.status,
            probe.resp_body_ref,
        )
        if dedup_key in seen_mutation_keys:
            continue
        seen_mutation_keys.add(dedup_key)

        req_body = _load_json_body(
            probe.req_body_ref,
            blueprint_root=blueprint_root,
            inline_bodies=inline_bodies,
            inline_fallback=getattr(probe, "req_body", None),
        )
        resp_body = _load_json_body(
            probe.resp_body_ref,
            blueprint_root=blueprint_root,
            inline_bodies=inline_bodies,
            inline_fallback=getattr(probe, "resp_body", None),
        )
        query_pairs: tuple[tuple[str, str], ...] = ()
        if "?" in probe.url:
            query_pairs = tuple(parse_qsl(urlsplit(probe.url).query, keep_blank_values=True))

        calls.append(
            _CapturedCall(
                exchange_id=None,
                origin=origin,
                method=method,
                path=path,
                segments=_path_segments(path),
                query=query_pairs,
                status=probe.status,
                mime=mime,
                resource_type="fetch",
                req_body=req_body,
                resp_body=resp_body,
                is_mutation_probe=True,
            )
        )

    return calls


def _build_examples(calls: Sequence[_CapturedCall]) -> tuple[EndpointExample, ...]:
    examples: list[EndpointExample] = []
    for call in calls[:MAX_EXAMPLES_PER_ENDPOINT]:
        resp = None if _is_write_blocked_response(call.status, call.resp_body) else call.resp_body
        examples.append(
            EndpointExample(
                exchange_id=call.exchange_id,
                method=call.method,
                path=call.path,
                status=call.status,
                query=call.query,
                request_body=call.req_body,
                response_body=resp,
            )
        )
    return tuple(examples)


def infer_api_surface(
    bp: SiteBlueprint,
    *,
    blueprint_root: Path | None = None,
    openapi: Mapping[str, Any] | OpenApiDigest | str | None = None,
    bodies: Mapping[str, Any] | None = None,
) -> ApiInferenceResult:
    """Infer REST/GraphQL endpoints, JSON schemas, entities, FKs, and constraints.

    Pure and deterministic: identical inputs always produce identical results.
    When ``openapi`` (or ``bp.openapi``) is provided, its paths and schemas take
    precedence for matching endpoints while captured exchanges attach concrete
    examples and supplement unmapped endpoints.
    """
    root_path = Path(blueprint_root) if blueprint_root is not None else None
    default_origin = _normalize_origin_key("", bp.target_url)
    if not default_origin and bp.origins:
        first = bp.origins[0]
        default_origin = _normalize_origin_key(f"{first.scheme}://{first.host}:{first.port}")

    all_calls = _collect_captured_calls(
        bp,
        blueprint_root=root_path,
        inline_bodies=bodies,
    )

    # Separate GraphQL from REST calls.
    gql_pairs: list[tuple[_CapturedCall, dict[str, Any]]] = []
    rest_calls: list[_CapturedCall] = []
    for call in all_calls:
        gql_payload = _extract_graphql_payload(call)
        if gql_payload is not None:
            gql_pairs.append((call, gql_payload))
        else:
            rest_calls.append(call)

    # Parse optional OpenAPI specification.
    parsed_openapi = _parse_openapi_input(openapi, bp.openapi)
    openapi_ops: list[_OpenApiOperation] = (
        _extract_openapi_operations(parsed_openapi, default_origin=default_origin)
        if parsed_openapi is not None
        else []
    )
    openapi_applied = bool(openapi_ops)

    # Match REST calls to OpenAPI operations first so OpenAPI paths/schemas take precedence.
    matched_openapi_calls: dict[int, list[_CapturedCall]] = {
        idx: [] for idx in range(len(openapi_ops))
    }
    unmatched_rest_calls: list[_CapturedCall] = []

    if openapi_ops:
        for call in rest_calls:
            best_idx: int | None = None
            best_score: tuple[int, int, int] = (-1, -1, -1)
            for idx, op in enumerate(openapi_ops):
                if op.method != call.method:
                    continue
                for tmpl in op.match_templates:
                    if _openapi_template_matches_path(tmpl, call.path):
                        origin_match = 1 if (not op.origin or op.origin == call.origin) else 0
                        lit_count, seg_count = _openapi_template_specificity(tmpl)
                        score = (origin_match, lit_count, seg_count)
                        if score > best_score:
                            best_score = score
                            best_idx = idx
            if best_idx is not None:
                matched_openapi_calls[best_idx].append(call)
            else:
                unmatched_rest_calls.append(call)
    else:
        unmatched_rest_calls = rest_calls

    endpoints: list[InferredEndpoint] = []
    entity_acc = _EntityAccumulator()

    def _record_rest_entities_and_constraints(
        path_template: str,
        method: str,
        group_calls: Sequence[_CapturedCall],
    ) -> None:
        entity_hint = _resource_entity_hint_from_path(path_template)
        ep_label = f"{method} {path_template}"
        for call in group_calls:
            if call.status in (400, 422) and call.resp_body is not None:
                constraints = _extract_validation_constraints(
                    call.resp_body,
                    status=call.status,
                    source_endpoint=ep_label,
                )
                for constraint in constraints:
                    target_entity = entity_hint or _singularize(constraint.column)
                    entity_acc.add_constraint(target_entity, constraint)
            elif (
                call.resp_body is not None
                and not _is_write_blocked_response(call.status, call.resp_body)
                and (call.status is None or 200 <= call.status < 300)
            ):
                entity_acc.ingest_response_body(
                    call.resp_body,
                    entity_hint=entity_hint,
                    source_endpoint=ep_label,
                )

    # Emit OpenAPI-authoritative REST endpoints (with concrete captured examples attached).
    for idx, op in enumerate(openapi_ops):
        group_calls = matched_openapi_calls[idx]
        req_bodies = [c.req_body for c in group_calls if c.req_body is not None]
        ok_resp_bodies = [
            c.resp_body
            for c in group_calls
            if c.resp_body is not None
            and not _is_write_blocked_response(c.status, c.resp_body)
            and (c.status is None or 200 <= c.status < 300)
        ]
        inferred_req = infer_json_schema(req_bodies) if req_bodies else None
        inferred_resp = infer_json_schema(ok_resp_bodies) if ok_resp_bodies else None

        req_schema = op.request_schema if op.request_schema is not None else inferred_req
        resp_schema = op.response_schema if op.response_schema is not None else inferred_resp

        query_names = sorted(
            set(op.query_params) | {k for c in group_calls for k, _v in c.query}
        )
        status_codes = tuple(
            sorted(
                set(op.status_codes)
                | {c.status for c in group_calls if c.status is not None}
            )
        )
        effective_origin = group_calls[0].origin if group_calls else op.origin

        # Infer kind from OpenAPI schema shape if no captured responses exist.
        kind_bodies: list[Any] = list(ok_resp_bodies)
        if not kind_bodies and isinstance(resp_schema, Mapping):
            if resp_schema.get("type") == "array":
                kind_bodies.append([])
            elif resp_schema.get("type") == "object":
                props = resp_schema.get("properties")
                if isinstance(props, Mapping) and any(
                    k in _COLLECTION_ENVELOPE_KEYS
                    and isinstance(props[k], Mapping)
                    and props[k].get("type") == "array"
                    for k in props
                ):
                    kind_bodies.append({"items": []})
                else:
                    kind_bodies.append({})

        kind = label_rest_endpoint_kind(
            op.method,
            op.path_template,
            query_params=query_names,
            response_bodies=kind_bodies,
        )
        endpoints.append(
            InferredEndpoint(
                protocol="rest",
                origin=effective_origin,
                method=op.method,
                path_template=op.path_template,
                kind=kind,
                path_params=op.path_params,
                query_params=tuple(query_names),
                request_schema=req_schema,
                response_schema=resp_schema,
                status_codes=status_codes,
                examples=_build_examples(group_calls),
                observed_count=len(group_calls),
                schema_source="openapi",
                openapi_operation_id=op.operation_id,
            )
        )
        _record_rest_entities_and_constraints(op.path_template, op.method, group_calls)

    # Cluster and emit remaining (non-OpenAPI) REST endpoints.
    rest_clusters = _cluster_rest_calls(unmatched_rest_calls)
    for (origin, method, path_template), (path_params, group_calls) in sorted(
        rest_clusters.items()
    ):
        req_bodies = [c.req_body for c in group_calls if c.req_body is not None]
        ok_resp_bodies = [
            c.resp_body
            for c in group_calls
            if c.resp_body is not None
            and not _is_write_blocked_response(c.status, c.resp_body)
            and (c.status is None or 200 <= c.status < 300)
        ]
        query_names = tuple(sorted({k for c in group_calls for k, _v in c.query}))
        status_codes = tuple(
            sorted({c.status for c in group_calls if c.status is not None})
        )
        kind = label_rest_endpoint_kind(
            method,
            path_template,
            query_params=query_names,
            response_bodies=ok_resp_bodies,
        )
        endpoints.append(
            InferredEndpoint(
                protocol="rest",
                origin=origin,
                method=method,
                path_template=path_template,
                kind=kind,
                path_params=path_params,
                query_params=query_names,
                request_schema=infer_json_schema(req_bodies) if req_bodies else None,
                response_schema=infer_json_schema(ok_resp_bodies) if ok_resp_bodies else None,
                status_codes=status_codes,
                examples=_build_examples(group_calls),
                observed_count=len(group_calls),
                schema_source="inferred",
            )
        )
        _record_rest_entities_and_constraints(path_template, method, group_calls)

    # Cluster and emit GraphQL endpoints.
    gql_clusters = _cluster_graphql_calls(gql_pairs)
    for (origin, path, op_name), (op_type, apq_hashes, parsed_items) in sorted(
        gql_clusters.items()
    ):
        group_calls = [item.call for item in parsed_items]
        var_bodies = [item.variables for item in parsed_items if item.variables is not None]
        var_names = sorted({k for v in var_bodies for k in v.keys()})
        ok_resp_bodies = [
            c.resp_body
            for c in group_calls
            if c.resp_body is not None
            and not _is_write_blocked_response(c.status, c.resp_body)
            and not _is_apq_not_found_response(c.resp_body)
            and (c.status is None or 200 <= c.status < 300)
        ]
        status_codes = tuple(
            sorted({c.status for c in group_calls if c.status is not None})
        )
        methods_seen = {c.method for c in group_calls}
        method = "POST" if "POST" in methods_seen else sorted(methods_seen)[0]
        kind = label_graphql_endpoint_kind(
            op_type,
            op_name,
            variable_names=var_names,
            response_bodies=ok_resp_bodies,
        )
        endpoints.append(
            InferredEndpoint(
                protocol="graphql",
                origin=origin,
                method=method,
                path_template=path,
                kind=kind,
                operation_name=op_name,
                graphql_operation_type=op_type,
                apq_hashes=apq_hashes,
                query_params=tuple(var_names),
                request_schema=infer_json_schema(var_bodies) if var_bodies else None,
                response_schema=infer_json_schema(ok_resp_bodies) if ok_resp_bodies else None,
                status_codes=status_codes,
                examples=_build_examples(group_calls),
                observed_count=len(group_calls),
                schema_source="inferred",
            )
        )
        ep_label = f"GRAPHQL {op_name}"
        for body in ok_resp_bodies:
            entity_acc.ingest_response_body(
                body,
                entity_hint="",
                source_endpoint=ep_label,
            )

    endpoints.sort(
        key=lambda ep: (
            ep.origin,
            ep.protocol,
            ep.path_template,
            ep.method,
            ep.operation_name or "",
        )
    )
    entities = entity_acc.finalize()

    return ApiInferenceResult(
        canonical_slug=bp.canonical_slug,
        target_url=bp.target_url,
        endpoints=tuple(endpoints),
        entities=entities,
        openapi_applied=openapi_applied,
    )


def write_api_inference(
    result: ApiInferenceResult,
    out_dir: Path,
) -> tuple[Path, Path]:
    """Atomically write ``api-surface.json`` and ``entities.json`` into ``out_dir``.

    Refuses symlink directories and symlink target files.
    """
    dest = Path(out_dir)
    if dest.is_symlink():
        raise ValueError(f"symlink_refused: output directory is a symlink: {dest}")
    if dest.exists() and not dest.is_dir():
        raise ValueError(f"invalid_output_dir: not a directory: {dest}")
    dest.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        raise ValueError(f"symlink_refused: output directory is a symlink: {dest}")

    api_surface_path = dest / API_SURFACE_FILENAME
    entities_path = dest / ENTITIES_FILENAME

    for target in (api_surface_path, entities_path):
        if target.is_symlink():
            raise ValueError(f"symlink_refused: target file is a symlink: {target}")

    write_json_atomic(api_surface_path, result.to_api_surface_dict(), sort_keys=True)
    write_json_atomic(entities_path, result.to_entities_dict(), sort_keys=True)
    return api_surface_path, entities_path


__all__ = [
    "API_SURFACE_FILENAME",
    "API_SURFACE_SCHEMA_VERSION",
    "ApiInferenceResult",
    "ColumnConstraint",
    "ENDPOINT_KINDS",
    "ENTITIES_FILENAME",
    "ENTITIES_SCHEMA_VERSION",
    "EndpointExample",
    "EndpointKind",
    "ForeignKeyRef",
    "InferredEndpoint",
    "InferredEntity",
    "MAX_ENUM_VALUES",
    "MAX_SCHEMA_DEPTH",
    "MIN_ENUM_EXAMPLES",
    "infer_api_surface",
    "infer_json_schema",
    "label_graphql_endpoint_kind",
    "label_rest_endpoint_kind",
    "write_api_inference",
]
