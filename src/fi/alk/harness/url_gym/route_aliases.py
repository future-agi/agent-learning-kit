"""Declarative route aliases shared by Hybrid overlays and full-stack clones.

Maps natural REST/GraphQL HTTP routes (e.g. ``POST /api/cart/items``,
``PATCH /api/orders/{id}``, ``GET /api/cart``) onto registered ``WorldTools``
handlers with strict validation, deterministic priority ordering, and pure
argument extraction.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import parse_qsl, unquote, urlsplit

ALLOWED_METHODS: frozenset[str] = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
ALLOWED_ARG_KINDS: frozenset[str] = frozenset(
    {"path", "query", "json", "form", "header_const"}
)
ALLOWED_RESPONSE_MODES: frozenset[str] = frozenset({"tool_result", "envelope"})

RESERVED_HEALTH_PATH = "/healthz"

_PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$", re.ASCII)
_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$", re.ASCII)
_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"(?::[0-9]{1,5})?$",
    re.ASCII,
)
_JSON_PATH_TOKEN_RE = re.compile(
    r"(?:\.([A-Za-z0-9_$-]+))|(?:\[(\d+)\])",
    re.ASCII,
)
_ALLOWED_ALIAS_KEYS: frozenset[str] = frozenset(
    {
        "method",
        "origin",
        "path_template",
        "tool",
        "args",
        "response",
        "status_ok",
        "graphql",
        "graphql_ops",
    }
)
_ALLOWED_ARG_KEYS: frozenset[str] = frozenset({"kind", "ref"})

_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})


class RouteAliasError(ValueError):
    """Raised when a route alias table or definition is malformed."""


@dataclass(frozen=True)
class ArgSource:
    """Declares where a tool argument value is extracted from an HTTP request."""

    kind: Literal["path", "query", "json", "form", "header_const"]
    ref: str


@dataclass(frozen=True)
class RouteAlias:
    """One validated HTTP route -> WorldTools handler mapping."""

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    origin: str | None
    path_template: str
    tool: str | None
    args: Mapping[str, ArgSource] = field(default_factory=lambda: _EMPTY_MAPPING)
    response: Literal["tool_result", "envelope"] = "tool_result"
    status_ok: int = 200
    graphql: bool = False
    graphql_ops: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAPPING)


@dataclass(frozen=True)
class _Segment:
    kind: Literal["literal", "param", "wildcard"]
    value: str


@dataclass(frozen=True)
class _CompiledRoute:
    alias: RouteAlias
    segments: tuple[_Segment, ...]
    has_tail_wildcard: bool
    signature: tuple[str, str | None, tuple[str, ...]]
    priority: tuple[int, int, int, tuple[int, ...], int, int]


@dataclass(frozen=True)
class RouteAliasTable:
    """Immutable, priority-sorted collection of validated route aliases."""

    routes: tuple[RouteAlias, ...] = ()
    _compiled: tuple[_CompiledRoute, ...] = field(default=(), repr=False, compare=False)

    def match(
        self,
        method: str,
        origin: str | None,
        path: str,
    ) -> tuple[RouteAlias, dict[str, str]] | None:
        """Return ``(alias, path_params)`` for the highest-priority matching route."""
        return match(self, method, origin, path)


def normalize_origin(origin: str | None) -> str | None:
    """Normalize an origin or host string to lowercase host[:non-default-port]."""
    if origin is None:
        return None
    if not isinstance(origin, str):
        raise RouteAliasError(
            f"origin must be a string or None, got {type(origin).__name__}"
        )
    text = origin.strip().lower()
    if not text:
        raise RouteAliasError("origin must not be empty; use None for any origin")
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise RouteAliasError(f"origin contains invalid characters: {origin!r}")

    scheme = ""
    if "://" in text:
        parsed = urlsplit(text)
        if parsed.scheme not in ("http", "https"):
            raise RouteAliasError(f"unsupported origin scheme: {origin!r}")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise RouteAliasError(f"origin must not include path/query: {origin!r}")
        if parsed.username or parsed.password:
            raise RouteAliasError(f"origin must not include credentials: {origin!r}")
        scheme = parsed.scheme
        host_port = parsed.netloc
    else:
        if "/" in text or "?" in text or "#" in text or "@" in text:
            raise RouteAliasError(f"invalid origin host: {origin!r}")
        host_port = text

    if not _HOST_RE.fullmatch(host_port):
        raise RouteAliasError(f"invalid origin host syntax: {origin!r}")

    if ":" in host_port:
        host, port_str = host_port.rsplit(":", 1)
        port = int(port_str)
        if port < 1 or port > 65535:
            raise RouteAliasError(f"origin port out of range: {origin!r}")
        if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
            return host
        if not scheme and port in (80, 443):
            return host
        return f"{host}:{port}"
    return host_port


def _parse_path_template(
    template: str,
) -> tuple[tuple[_Segment, ...], frozenset[str], bool]:
    if not isinstance(template, str) or not template:
        raise RouteAliasError("path_template must be a non-empty string")
    if not template.startswith("/"):
        raise RouteAliasError(f"path_template must start with '/': {template!r}")
    if any(ch.isspace() or ord(ch) < 32 for ch in template):
        raise RouteAliasError(
            f"path_template contains whitespace or control chars: {template!r}"
        )
    if "?" in template or "#" in template:
        raise RouteAliasError(
            f"path_template must not include query or fragment: {template!r}"
        )
    if "//" in template:
        raise RouteAliasError(
            f"path_template must not contain empty segments '//': {template!r}"
        )
    if template == "/":
        return (), frozenset(), False

    raw_segments = template[1:].split("/")
    if raw_segments and raw_segments[-1] == "":
        raise RouteAliasError(
            f"path_template must not end with a trailing '/': {template!r}"
        )

    segments: list[_Segment] = []
    param_names: set[str] = set()
    wildcard_count = 0

    for idx, seg in enumerate(raw_segments):
        if seg in (".", ".."):
            raise RouteAliasError(
                f"path_template must not contain dot segments: {template!r}"
            )
        if seg == "*":
            wildcard_count += 1
            if wildcard_count > 1:
                raise RouteAliasError(
                    f"path_template may contain at most one '*' wildcard: {template!r}"
                )
            segments.append(_Segment(kind="wildcard", value="*"))
        elif seg.startswith("{") and seg.endswith("}"):
            name = seg[1:-1]
            if not _PARAM_NAME_RE.fullmatch(name):
                raise RouteAliasError(
                    f"invalid path parameter name {seg!r} in {template!r}"
                )
            if name in param_names:
                raise RouteAliasError(
                    f"duplicate path parameter {{{name}}} in {template!r}"
                )
            param_names.add(name)
            segments.append(_Segment(kind="param", value=name))
        else:
            if "{" in seg or "}" in seg or "*" in seg:
                raise RouteAliasError(
                    f"malformed segment {seg!r} in path_template {template!r}"
                )
            segments.append(_Segment(kind="literal", value=seg))

        if seg == "*" and idx < len(raw_segments) - 1:
            # Middle single-segment wildcard is valid; tail flag is set below.
            pass

    has_tail_wildcard = bool(segments and segments[-1].kind == "wildcard")
    return tuple(segments), frozenset(param_names), has_tail_wildcard


def _validate_json_path(ref: str) -> None:
    if ref == "$":
        return
    if ref.startswith("$"):
        pos = 1
        while pos < len(ref):
            m = _JSON_PATH_TOKEN_RE.match(ref, pos)
            if m is None:
                raise RouteAliasError(f"invalid json path syntax: {ref!r}")
            pos = m.end()
        return
    # Allow simple dotted field paths such as "items.sku" or "id".
    parts = ref.split(".")
    if any(not part or any(ch.isspace() for ch in part) for part in parts):
        raise RouteAliasError(f"invalid json field reference: {ref!r}")


def _parse_arg_sources(
    raw_args: Any,
    *,
    path_params: frozenset[str],
    template: str,
) -> Mapping[str, ArgSource]:
    if raw_args is None:
        return _EMPTY_MAPPING
    if not isinstance(raw_args, Mapping):
        raise RouteAliasError(f"args must be a mapping, got {type(raw_args).__name__}")
    parsed: dict[str, ArgSource] = {}
    for arg_name, raw_source in raw_args.items():
        if not isinstance(arg_name, str) or not _PARAM_NAME_RE.fullmatch(arg_name):
            raise RouteAliasError(f"invalid argument name: {arg_name!r}")
        if isinstance(raw_source, ArgSource):
            kind = raw_source.kind
            ref = raw_source.ref
        elif isinstance(raw_source, Mapping):
            unknown = set(raw_source) - _ALLOWED_ARG_KEYS
            if unknown:
                raise RouteAliasError(
                    f"unknown keys in arg source for {arg_name!r}: {sorted(unknown)}"
                )
            kind = raw_source.get("kind")
            ref = raw_source.get("ref")
        else:
            raise RouteAliasError(
                f"arg source for {arg_name!r} must be a mapping or ArgSource"
            )

        if kind not in ALLOWED_ARG_KINDS:
            raise RouteAliasError(
                f"invalid arg source kind {kind!r} for {arg_name!r}; "
                f"expected one of {sorted(ALLOWED_ARG_KINDS)}"
            )
        if not isinstance(ref, str) or not ref:
            raise RouteAliasError(
                f"arg source ref for {arg_name!r} must be a non-empty string"
            )
        if kind == "path" and ref not in path_params:
            raise RouteAliasError(
                f"path arg {arg_name!r} references {{{ref}}} which is not in "
                f"path_template {template!r}"
            )
        if kind == "json":
            _validate_json_path(ref)
        parsed[arg_name] = ArgSource(kind=kind, ref=ref)
    return MappingProxyType(parsed)


def _check_reserved_collisions(
    *,
    method: str,
    template: str,
    segments: tuple[_Segment, ...],
    has_tail_wildcard: bool,
    known_tools: Collection[str] | None,
) -> None:
    if template == RESERVED_HEALTH_PATH:
        raise RouteAliasError(
            f"route alias {method} {template} collides with reserved "
            f"{RESERVED_HEALTH_PATH}"
        )
    if (
        method == "GET"
        and _segments_match(segments, has_tail_wildcard, ("healthz",)) is not None
    ):
        raise RouteAliasError(
            f"route alias {method} {template} shadows reserved {RESERVED_HEALTH_PATH}"
        )

    if method == "POST":
        # Built-in POST /api/{tool} accepts single-segment /api/<tool>.
        is_literal_api_route = (
            len(segments) == 2
            and not has_tail_wildcard
            and segments[0] == _Segment("literal", "api")
            and segments[1].kind == "literal"
        )
        if is_literal_api_route:
            if known_tools is not None and segments[1].value in known_tools:
                raise RouteAliasError(
                    f"route alias {method} {template} collides with built-in "
                    f"POST /api/{segments[1].value}"
                )
        elif (
            _segments_match(segments, has_tail_wildcard, ("api", "__alk_tool_probe__"))
            is not None
        ):
            raise RouteAliasError(
                f"route alias {method} {template} shadows built-in POST /api/{{tool}}"
            )


def _compile_priority(
    *,
    origin: str | None,
    segments: tuple[_Segment, ...],
    index: int,
) -> tuple[int, int, int, tuple[int, ...], int, int]:
    origin_rank = 1 if origin is None else 0
    has_wildcard = 1 if any(s.kind == "wildcard" for s in segments) else 0
    literal_count = sum(1 for s in segments if s.kind == "literal")
    kind_rank = tuple(
        0 if s.kind == "literal" else (1 if s.kind == "param" else 2) for s in segments
    )
    return (
        origin_rank,
        has_wildcard,
        -literal_count,
        kind_rank,
        -len(segments),
        index,
    )


def _route_signature(
    method: str,
    origin: str | None,
    segments: tuple[_Segment, ...],
) -> tuple[str, str | None, tuple[str, ...]]:
    shape = tuple(
        s.value if s.kind == "literal" else ("{}" if s.kind == "param" else "*")
        for s in segments
    )
    return (method, origin, shape)


def validate_route_alias(
    raw: Mapping[str, Any] | RouteAlias,
    *,
    known_tools: Collection[str] | None = None,
) -> RouteAlias:
    """Validate and normalize a single route alias definition."""
    if isinstance(raw, RouteAlias):
        data: dict[str, Any] = {
            "method": raw.method,
            "origin": raw.origin,
            "path_template": raw.path_template,
            "tool": raw.tool,
            "args": raw.args,
            "response": raw.response,
            "status_ok": raw.status_ok,
            "graphql": raw.graphql,
            "graphql_ops": raw.graphql_ops,
        }
    elif isinstance(raw, Mapping):
        unknown_keys = set(raw) - _ALLOWED_ALIAS_KEYS
        if unknown_keys:
            raise RouteAliasError(
                f"unknown keys in route alias: {sorted(unknown_keys)}"
            )
        data = dict(raw)
    else:
        raise RouteAliasError(
            f"route alias must be a mapping or RouteAlias, got {type(raw).__name__}"
        )

    raw_method = data.get("method")
    if not isinstance(raw_method, str):
        raise RouteAliasError(
            f"method must be a string, got {type(raw_method).__name__}"
        )
    method = raw_method.strip().upper()
    if method not in ALLOWED_METHODS:
        raise RouteAliasError(
            f"unsupported HTTP method {raw_method!r}; "
            f"allowed: {sorted(ALLOWED_METHODS)}"
        )

    origin = normalize_origin(data.get("origin"))
    path_template = data.get("path_template")
    segments, path_params, has_tail_wildcard = _parse_path_template(path_template)

    _check_reserved_collisions(
        method=method,
        template=path_template,
        segments=segments,
        has_tail_wildcard=has_tail_wildcard,
        known_tools=known_tools,
    )

    graphql = data.get("graphql", False)
    if not isinstance(graphql, bool):
        raise RouteAliasError(f"graphql must be a bool, got {type(graphql).__name__}")

    tool = data.get("tool")
    raw_graphql_ops = data.get("graphql_ops")
    graphql_ops: Mapping[str, str] = _EMPTY_MAPPING

    if graphql:
        if method != "POST":
            raise RouteAliasError("graphql route alias must use POST method")
        if tool is not None:
            raise RouteAliasError("graphql route alias must set tool=None")
        if not isinstance(raw_graphql_ops, Mapping) or not raw_graphql_ops:
            raise RouteAliasError(
                "graphql route alias requires a non-empty graphql_ops mapping"
            )
        ops: dict[str, str] = {}
        for op_name, op_tool in raw_graphql_ops.items():
            if not isinstance(op_name, str) or not _PARAM_NAME_RE.fullmatch(op_name):
                raise RouteAliasError(f"invalid GraphQL operationName: {op_name!r}")
            if not isinstance(op_tool, str) or not _TOOL_NAME_RE.fullmatch(op_tool):
                raise RouteAliasError(
                    f"invalid tool name {op_tool!r} for GraphQL op {op_name!r}"
                )
            if known_tools is not None and op_tool not in known_tools:
                raise RouteAliasError(
                    f"unknown tool {op_tool!r} for GraphQL op {op_name!r}"
                )
            ops[op_name] = op_tool
        graphql_ops = MappingProxyType(ops)
    else:
        if raw_graphql_ops:
            raise RouteAliasError("graphql_ops is only allowed when graphql=True")
        if not isinstance(tool, str) or not _TOOL_NAME_RE.fullmatch(tool):
            raise RouteAliasError(f"invalid tool name: {tool!r}")
        if known_tools is not None and tool not in known_tools:
            raise RouteAliasError(f"unknown tool {tool!r} in route alias")

    args = _parse_arg_sources(
        data.get("args"),
        path_params=path_params,
        template=path_template,
    )

    response = data.get("response", "tool_result")
    if response not in ALLOWED_RESPONSE_MODES:
        raise RouteAliasError(
            f"invalid response mode {response!r}; "
            f"allowed: {sorted(ALLOWED_RESPONSE_MODES)}"
        )

    status_ok = data.get("status_ok", 200)
    if isinstance(status_ok, bool) or not isinstance(status_ok, int):
        raise RouteAliasError(
            f"status_ok must be an integer, got {type(status_ok).__name__}"
        )
    if status_ok < 200 or status_ok > 299:
        raise RouteAliasError(f"status_ok must be a 2xx HTTP status, got {status_ok}")

    return RouteAlias(
        method=method,  # type: ignore[arg-type]
        origin=origin,
        path_template=path_template,
        tool=tool,
        args=args,
        response=response,
        status_ok=status_ok,
        graphql=graphql,
        graphql_ops=graphql_ops,
    )


def parse_route_aliases(
    raw: Sequence[Mapping[str, Any] | RouteAlias] | Mapping[str, Any] | None,
    *,
    known_tools: Collection[str] | None = None,
) -> RouteAliasTable:
    """Parse and validate a list or ``site_routes.json`` document into a table.

    Fails loud on unknown tools, malformed path templates, collisions with
    ``/healthz`` or ``POST /api/{tool}``, and duplicate route signatures.
    """
    if raw is None:
        return RouteAliasTable()

    if isinstance(raw, Mapping):
        if "routes" not in raw:
            raise RouteAliasError(
                "route alias document mapping must contain a 'routes' key"
            )
        allowed_top = {"routes", "graphql_ops", "schema_version"}
        unknown_top = set(raw) - allowed_top
        if unknown_top:
            raise RouteAliasError(
                f"unknown top-level keys in route aliases: {sorted(unknown_top)}"
            )
        raw_routes = raw["routes"]
        top_graphql_ops = raw.get("graphql_ops")
    else:
        raw_routes = raw
        top_graphql_ops = None

    if isinstance(raw_routes, (str, bytes)) or not isinstance(raw_routes, Sequence):
        raise RouteAliasError(
            f"routes must be a sequence, got {type(raw_routes).__name__}"
        )

    compiled: list[_CompiledRoute] = []
    seen_signatures: dict[tuple[str, str | None, tuple[str, ...]], str] = {}

    for idx, item in enumerate(raw_routes):
        candidate = item
        if (
            top_graphql_ops is not None
            and isinstance(item, Mapping)
            and item.get("graphql") is True
            and not item.get("graphql_ops")
        ):
            candidate = dict(item)
            candidate["graphql_ops"] = top_graphql_ops

        alias = validate_route_alias(candidate, known_tools=known_tools)
        segments, _, has_tail_wildcard = _parse_path_template(alias.path_template)
        sig = _route_signature(alias.method, alias.origin, segments)
        if sig in seen_signatures:
            raise RouteAliasError(
                f"duplicate route alias collision for {alias.method} "
                f"{alias.path_template} (conflicts with {seen_signatures[sig]})"
            )
        seen_signatures[sig] = alias.path_template
        priority = _compile_priority(
            origin=alias.origin,
            segments=segments,
            index=idx,
        )
        compiled.append(
            _CompiledRoute(
                alias=alias,
                segments=segments,
                has_tail_wildcard=has_tail_wildcard,
                signature=sig,
                priority=priority,
            )
        )

    compiled.sort(key=lambda entry: entry.priority)
    return RouteAliasTable(
        routes=tuple(entry.alias for entry in compiled),
        _compiled=tuple(compiled),
    )


def missing_write_route_error(
    captured_writes: Sequence[str], overlay: Sequence[RouteAlias]
) -> str | None:
    """Why a hybrid site's write overlay is unfinished; ``None`` when it is not.

    One write route is enough: some sites send reads as ``POST``, so not every captured
    endpoint needs a handler.
    """
    if not captured_writes or any(alias.method != "GET" for alias in overlay):
        return None
    return (
        "replay/manifest.json write_overlay has no route for the captured write endpoints "
        f"({', '.join(captured_writes[:8])}); bind each to a handler with save_route_aliases"
    )


def _split_request_path(path: str) -> tuple[str, ...] | None:
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    if "?" in path or "#" in path:
        return None
    if path == "/":
        return ()
    if "//" in path:
        return None
    parts = path[1:].split("/")
    if any(part == "" for part in parts):
        return None
    return tuple(parts)


def _segments_match(
    pattern_segments: tuple[_Segment, ...],
    has_tail_wildcard: bool,
    request_segments: tuple[str, ...],
) -> dict[str, str] | None:
    if has_tail_wildcard:
        prefix_len = len(pattern_segments) - 1
        if len(request_segments) < len(pattern_segments):
            return None
        match_len = prefix_len
    else:
        if len(request_segments) != len(pattern_segments):
            return None
        match_len = len(pattern_segments)

    params: dict[str, str] = {}
    for idx in range(match_len):
        pat = pattern_segments[idx]
        req_seg = request_segments[idx]
        if pat.kind == "literal":
            if req_seg != pat.value:
                return None
        elif pat.kind == "param":
            decoded = unquote(req_seg)
            if not decoded or "/" in decoded or decoded in (".", ".."):
                return None
            params[pat.value] = decoded
        # Single middle wildcard matches any non-empty segment.
    return params


def match(
    table: RouteAliasTable,
    method: str,
    origin: str | None,
    path: str,
) -> tuple[RouteAlias, dict[str, str]] | None:
    """Match an incoming request against ``table`` in deterministic priority order.

    Returns ``(RouteAlias, captured_path_params)`` or ``None`` if no route matches.
    """
    if not table._compiled:
        return None
    if not isinstance(method, str):
        return None
    norm_method = method.strip().upper()
    if norm_method not in ALLOWED_METHODS:
        return None

    norm_origin: str | None = None
    if origin is not None:
        try:
            norm_origin = normalize_origin(origin)
        except RouteAliasError:
            return None

    request_segments = _split_request_path(path)
    if request_segments is None:
        return None

    for entry in table._compiled:
        if entry.alias.method != norm_method:
            continue
        if entry.alias.origin is not None and entry.alias.origin != norm_origin:
            continue
        params = _segments_match(
            entry.segments,
            entry.has_tail_wildcard,
            request_segments,
        )
        if params is not None:
            return entry.alias, params
    return None


def _normalize_query_map(
    query: Mapping[str, str | Sequence[str]] | Sequence[tuple[str, str]] | str | None,
) -> dict[str, str]:
    if query is None:
        return {}
    if isinstance(query, str):
        raw = query[1:] if query.startswith("?") else query
        result: dict[str, str] = {}
        for k, v in parse_qsl(raw, keep_blank_values=True):
            result.setdefault(k, v)
        return result
    if isinstance(query, Mapping):
        result = {}
        for k, v in query.items():
            if isinstance(v, str):
                result[str(k)] = v
            elif isinstance(v, Sequence) and v:
                result[str(k)] = str(v[0])
        return result
    result = {}
    for k, v in query:
        result.setdefault(str(k), str(v))
    return result


def _parse_json_body(body: Any) -> Any:
    if body is None or body == b"" or body == "":
        return None
    if isinstance(body, (bytes, bytearray)):
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise RouteAliasError("request body is not valid UTF-8 JSON") from exc
    if isinstance(body, str):
        try:
            return json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise RouteAliasError("request body is not valid JSON") from exc
    return body


def _extract_json_path(doc: Any, ref: str) -> tuple[bool, Any]:
    if doc is None:
        return False, None
    if ref == "$":
        return True, doc

    current = doc
    if ref.startswith("$"):
        pos = 1
        while pos < len(ref):
            m = _JSON_PATH_TOKEN_RE.match(ref, pos)
            if m is None:
                return False, None
            key, index_str = m.group(1), m.group(2)
            if key is not None:
                if not isinstance(current, Mapping) or key not in current:
                    return False, None
                current = current[key]
            else:
                idx = int(index_str)
                if (
                    not isinstance(current, Sequence)
                    or isinstance(current, (str, bytes, bytearray))
                    or idx >= len(current)
                ):
                    return False, None
                current = current[idx]
            pos = m.end()
        return True, current

    for part in ref.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _parse_form_body(body: Any) -> dict[str, str]:
    if body is None or body == b"" or body == "":
        return {}
    if isinstance(body, Mapping):
        return {str(k): str(v) for k, v in body.items()}
    if isinstance(body, (bytes, bytearray)):
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RouteAliasError("form body is not valid UTF-8") from exc
    elif isinstance(body, str):
        text = body
    else:
        raise RouteAliasError(f"unsupported form body type: {type(body).__name__}")
    result: dict[str, str] = {}
    for k, v in parse_qsl(text, keep_blank_values=True):
        result.setdefault(k, v)
    return result


def extract_args(
    alias: RouteAlias,
    path_params: Mapping[str, str],
    query: Mapping[str, str | Sequence[str]] | Sequence[tuple[str, str]] | str | None,
    body: Any,
) -> dict[str, Any]:
    """Extract tool arguments declared by ``alias.args`` from an HTTP request."""
    if not alias.args:
        return {}

    query_map: dict[str, str] | None = None
    json_doc: Any = None
    json_loaded = False
    form_map: dict[str, str] | None = None

    extracted: dict[str, Any] = {}
    for arg_name, source in alias.args.items():
        if source.kind == "path":
            if source.ref in path_params:
                extracted[arg_name] = path_params[source.ref]
        elif source.kind == "query":
            if query_map is None:
                query_map = _normalize_query_map(query)
            if source.ref in query_map:
                extracted[arg_name] = query_map[source.ref]
        elif source.kind == "json":
            if not json_loaded:
                json_doc = _parse_json_body(body)
                json_loaded = True
            found, value = _extract_json_path(json_doc, source.ref)
            if found:
                extracted[arg_name] = value
        elif source.kind == "form":
            if form_map is None:
                form_map = _parse_form_body(body)
            if source.ref in form_map:
                extracted[arg_name] = form_map[source.ref]
        elif source.kind == "header_const":
            extracted[arg_name] = source.ref
    return extracted
