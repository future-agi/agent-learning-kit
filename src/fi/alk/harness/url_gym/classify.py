"""Track classifier for URL-to-Gym: Replay vs Hybrid vs Full-Stack Clone."""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from .blueprint import Exchange, SiteBlueprint, UrlGymMode, UrlGymTrack
from .replay_archive import MAX_REPLAY_ALIASES
from .replay_matcher import (
    DEFAULT_TELEMETRY_HOST_PATTERNS,
    DEFAULT_TELEMETRY_PATH_PATTERNS,
    STATIC_ASSET_EXTENSIONS,
)

MAX_API_MISS_RATE = 0.05
MAX_DHASH_DELTA = 18
MAX_HYBRID_MUTATIONS = 8

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_INT_SEGMENT_RE = re.compile(r"^\d+$", re.ASCII)
_UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE | re.ASCII,
)
_HEX_SEGMENT_RE = re.compile(r"^[0-9a-f]{16,}$", re.IGNORECASE | re.ASCII)
_VERSION_SEGMENT_RE = re.compile(r"^v\d+$", re.IGNORECASE | re.ASCII)
_NAMESPACE_SEGMENTS = frozenset({"api", "rest", "internal", "public", "private"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_INLINE_EVENT_HANDLER_ATTR_RE = re.compile(r"^on[a-z]+$", re.ASCII)
_URL_ATTRS = frozenset({"href", "src", "action", "formaction", "xlink:href"})
_DYNAMIC_CODE_EXEC_RE = re.compile(
    r"(?<![\w$.])(?:(?:window|self|globalThis)\s*\.\s*)?eval\s*\("
    r"|(?<![\w$])new\s+(?:(?:window|self|globalThis)\s*\.\s*)?Function\s*\(",
    re.ASCII,
)
_EXECUTABLE_SCRIPT_TYPES = frozenset(
    {
        "",
        "application/ecmascript",
        "application/javascript",
        "application/x-ecmascript",
        "application/x-javascript",
        "module",
        "text/ecmascript",
        "text/javascript",
        "text/javascript1.0",
        "text/javascript1.1",
        "text/javascript1.2",
        "text/javascript1.3",
        "text/javascript1.4",
        "text/javascript1.5",
        "text/jscript",
        "text/livescript",
        "text/x-ecmascript",
        "text/x-javascript",
    }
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
_RAW_TEXT_TAGS = frozenset({"script", "style", "textarea", "title"})
_MAX_CSP_SCAN_BODY_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class TrackDecision:
    """Output of ``classify_track``."""

    track: UrlGymTrack
    reasons: tuple[str, ...] = ()
    mutation_endpoints: tuple[str, ...] = ()
    overlay_reads: tuple[str, ...] = ()
    api_miss_rate: float = 0.0
    csp_violations: int = 0


def _parse_requested_mode(requested: UrlGymMode | str) -> UrlGymMode:
    if isinstance(requested, UrlGymMode):
        return requested
    if isinstance(requested, str):
        normalized = requested.strip().lower()
        try:
            return UrlGymMode(normalized)
        except ValueError as exc:
            raise ValueError(
                f"Unknown UrlGymMode {requested!r}; expected one of "
                f"{tuple(m.value for m in UrlGymMode)}"
            ) from exc
    raise ValueError(
        f"requested mode must be UrlGymMode or str, got {type(requested).__name__}"
    )


def _extract_host(origin: str) -> str:
    raw = str(origin or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        return (urlsplit(raw).hostname or "").strip().lower().rstrip(".")
    if ":" in raw and not raw.endswith("]"):
        raw = raw.rsplit(":", 1)[0]
    return raw.strip("[]").rstrip(".")


def _is_telemetry(origin: str, path: str) -> bool:
    host = _extract_host(origin)
    norm_path = path if path.startswith("/") else f"/{path}"
    lower_path = norm_path.lower()
    if host and any(
        fnmatchcase(host, pattern.lower())
        for pattern in DEFAULT_TELEMETRY_HOST_PATTERNS
    ):
        return True
    return any(
        fnmatchcase(lower_path, pattern.lower())
        for pattern in DEFAULT_TELEMETRY_PATH_PATTERNS
    )


def _is_static_asset_path(path: str) -> bool:
    lower = path.lower().rstrip("/")
    if not lower or lower == "/":
        return False
    last_seg = lower.rsplit("/", 1)[-1]
    dot = last_seg.rfind(".")
    if dot <= 0:
        return False
    return last_seg[dot:] in STATIC_ASSET_EXTENSIONS


def normalize_path_template(path: str) -> str:
    """Collapse numeric, UUID, and long hex path segments into ``{id}``."""
    raw = str(path or "").strip()
    if "?" in raw:
        raw = raw.split("?", 1)[0]
    if "#" in raw:
        raw = raw.split("#", 1)[0]
    if not raw:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    segments = [seg for seg in raw.split("/") if seg]
    if not segments:
        return "/"
    normalized: list[str] = []
    for seg in segments:
        if (
            _INT_SEGMENT_RE.fullmatch(seg)
            or _UUID_SEGMENT_RE.fullmatch(seg)
            or _HEX_SEGMENT_RE.fullmatch(seg)
        ):
            normalized.append("{id}")
        else:
            normalized.append(seg)
    return "/" + "/".join(normalized)


def _resource_prefix(template_path: str) -> tuple[str, ...]:
    """Return the namespace + primary resource prefix for a normalized path template.

    Examples:
    - ``/api/cart/add`` -> ``("api", "cart")``
    - ``/api/v1/orders/{id}/cancel`` -> ``("api", "v1", "orders")``
    - ``/cart`` -> ``("cart",)``
    - ``/`` -> ``()``
    """
    segments = tuple(seg for seg in template_path.split("/") if seg)
    if not segments:
        return ()
    idx = 0
    while idx < len(segments):
        seg_lower = segments[idx].lower()
        if seg_lower in _NAMESPACE_SEGMENTS or _VERSION_SEGMENT_RE.fullmatch(seg_lower):
            idx += 1
            continue
        break
    if idx >= len(segments):
        return ()
    if segments[idx] == "{id}":
        return ()
    return tuple(seg.lower() for seg in segments[: idx + 1])


def _resource_stem(segment: str) -> str:
    """Conservatively normalize a REST resource segment to its singular stem."""
    seg = segment.strip().lower()
    if len(seg) > 5 and seg.endswith(".json"):
        seg = seg[:-5]
    if len(seg) > 4 and seg.endswith("ies"):
        return seg[:-3] + "y"
    if len(seg) > 4 and seg.endswith(("ches", "shes", "sses", "xes", "zes")):
        return seg[:-2]
    if len(seg) > 3 and seg.endswith("s") and not seg.endswith(("ss", "us", "is")):
        return seg[:-1]
    return seg


def _canonical_resource_prefix(template_path: str) -> tuple[str, ...]:
    """Return ``_resource_prefix`` with its primary resource normalized via ``_resource_stem``."""
    prefix = _resource_prefix(template_path)
    if not prefix:
        return ()
    return (*prefix[:-1], _resource_stem(prefix[-1]))


def _is_json_or_xhr_exchange(exchange: Exchange) -> bool:
    """Return True when ``exchange`` is a JSON or XHR/fetch API response."""
    resource_type = exchange.resource_type.strip().lower()
    if resource_type in ("xhr", "fetch"):
        return True
    mime = _effective_exchange_mime(exchange)
    return mime in ("application/json", "text/json") or mime.endswith("+json")


def _collect_mutation_endpoints(bp: SiteBlueprint) -> tuple[str, ...]:
    endpoints: set[str] = set()
    for probe in bp.mutations:
        method = probe.method.strip().upper()
        if method not in _MUTATING_METHODS:
            continue
        if _is_telemetry(probe.origin, probe.path):
            continue
        template = normalize_path_template(probe.path)
        endpoints.add(f"{method} {template}")

    for exchange in bp.exchanges:
        method = exchange.method.strip().upper()
        if method not in _MUTATING_METHODS:
            continue
        if _is_telemetry(exchange.origin, exchange.path):
            continue
        template = normalize_path_template(exchange.path)
        endpoints.add(f"{method} {template}")

    return tuple(sorted(endpoints))


def _collect_overlay_reads(
    bp: SiteBlueprint,
    mutation_endpoints: tuple[str, ...],
) -> tuple[str, ...]:
    if not mutation_endpoints:
        return ()

    mutation_templates: set[str] = set()
    mutation_prefixes: set[tuple[str, ...]] = set()
    mutation_resources: set[str] = set()
    for ep in mutation_endpoints:
        _method, path = ep.split(" ", 1)
        mutation_templates.add(path)
        prefix = _canonical_resource_prefix(path)
        if prefix:
            mutation_prefixes.add(prefix)
            mutation_resources.add(prefix[-1])

    reads: set[str] = set()
    for exchange in bp.exchanges:
        if exchange.method.strip().upper() != "GET":
            continue
        if _is_telemetry(exchange.origin, exchange.path):
            continue
        if _is_static_asset_path(exchange.path):
            continue
        template = normalize_path_template(exchange.path)
        if template in mutation_templates:
            reads.add(f"GET {template}")
            continue
        get_prefix = _canonical_resource_prefix(template)
        if not get_prefix:
            continue
        if get_prefix in mutation_prefixes:
            reads.add(f"GET {template}")
            continue
        if get_prefix[-1] in mutation_resources and _is_json_or_xhr_exchange(exchange):
            reads.add(f"GET {template}")

    return tuple(sorted(reads))


class _HtmlCspBlockerScanner(HTMLParser):
    """Detect un-hashable CSP blockers in captured HTML documents.

    Flags:
    - Inline JS event handler attributes (``onclick="..."``, ``onload="..."``, etc.)
    - ``javascript:`` URLs in navigable/action attributes
    - Dynamic code execution (``eval(`` / ``new Function(``) inside executable inline ``<script>`` blocks
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.violations = 0
        self._raw_tag_name: str | None = None
        self._raw_tag_depth = 0
        self._capturing_script = False
        self._script_chunks: list[str] = []

    def _inspect_attrs(self, attrs: list[tuple[str, str | None]]) -> None:
        for raw_name, raw_val in attrs:
            name = (raw_name or "").strip().lower()
            if not name:
                continue
            if _INLINE_EVENT_HANDLER_ATTR_RE.fullmatch(name):
                self.violations += 1
                continue
            if name in _URL_ATTRS and raw_val:
                # Strip ASCII whitespace and control chars before checking scheme,
                # matching browser URL parser behavior.
                compact = "".join(ch for ch in raw_val if ord(ch) > 32).lower()
                if compact.startswith("javascript:"):
                    self.violations += 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._raw_tag_depth > 0:
            if lower == self._raw_tag_name:
                self._raw_tag_depth += 1
            return
        self._inspect_attrs(attrs)
        if lower in _RAW_TEXT_TAGS:
            self._raw_tag_name = lower
            self._raw_tag_depth = 1
            if lower == "script":
                attr_map = {
                    (k or "").strip().lower(): (v or "") for k, v in attrs
                }
                script_type = (
                    attr_map.get("type", "").split(";", 1)[0].strip().lower()
                )
                if "src" not in attr_map and script_type in _EXECUTABLE_SCRIPT_TYPES:
                    self._capturing_script = True
                    self._script_chunks = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._raw_tag_depth > 0:
            return
        self._inspect_attrs(attrs)

    def handle_data(self, data: str) -> None:
        if self._capturing_script:
            self._script_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._raw_tag_depth > 0 and lower == self._raw_tag_name:
            self._raw_tag_depth -= 1
            if self._raw_tag_depth == 0:
                if self._capturing_script:
                    script_body = "".join(self._script_chunks)
                    self.violations += len(_DYNAMIC_CODE_EXEC_RE.findall(script_body))
                    self._capturing_script = False
                    self._script_chunks = []
                self._raw_tag_name = None


def _effective_exchange_mime(exchange: Exchange) -> str:
    if exchange.mime.strip():
        return exchange.mime.split(";", 1)[0].strip().lower()
    for key, val in exchange.resp_headers.items():
        if key.lower() == "content-type":
            return val.split(";", 1)[0].strip().lower()
    return ""


def _read_blueprint_body_safe(
    blueprint_root: Path, ref: str | None
) -> tuple[bytes | None, bool]:
    """Read a captured response body safely inside ``blueprint_root``.

    Returns ``(body_bytes_or_none, was_truncated)``.
    """
    if not ref:
        return None, False
    raw = ref.strip()
    if not raw:
        return None, False
    root_resolved = blueprint_root.resolve()
    digest = raw.removeprefix("sha256:").strip().lower() if raw.startswith("sha256:") else raw.lower()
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
            return None, False
        candidates.append(blueprint_root / rel_path)

    for candidate in candidates:
        if candidate.is_symlink():
            return None, False
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            continue
        if resolved.is_file():
            try:
                if resolved.stat().st_size > _MAX_CSP_SCAN_BODY_BYTES:
                    with resolved.open("rb") as handle:
                        return handle.read(_MAX_CSP_SCAN_BODY_BYTES), True
                return resolved.read_bytes(), False
            except OSError:
                return None, False
    return None, False


def _exchange_requires_csp_body_scan(exchange: Exchange) -> tuple[bool, bool]:
    """Return ``(is_html, is_js)`` for exchanges expected to carry a scannable body."""
    mime = _effective_exchange_mime(exchange)
    is_html = mime.startswith("text/html") or mime.startswith("application/xhtml")
    is_js = mime in _JS_MIMES
    if not is_html and not is_js:
        return False, False
    if exchange.method.strip().upper() == "HEAD":
        return False, False
    if exchange.status in (204, 205, 304) or (300 <= exchange.status < 400):
        return False, False
    return is_html, is_js


def _scan_static_csp_violations(
    bp: SiteBlueprint,
    blueprint_root: Path | None,
) -> int:
    """Scan captured HTML and JS bodies for un-hashable strict-CSP blockers.

    Fails closed (counts a violation) whenever captured HTML/JS bodies are truncated
    or missing/unreadable under ``blueprint_root`` so an incomplete capture cannot
    silently classify as ``replay``.
    """
    scannable: list[tuple[Exchange, bool, bool]] = []
    for exchange in bp.exchanges:
        is_html, is_js = _exchange_requires_csp_body_scan(exchange)
        if is_html or is_js:
            scannable.append((exchange, is_html, is_js))

    violations = 0
    if blueprint_root is None:
        return violations

    root_path = Path(blueprint_root)
    if not root_path.is_dir() or root_path.is_symlink():
        return violations + (1 if scannable else 0)

    scanned_refs: set[tuple[str, str]] = set()
    for exchange, is_html, _is_js in scannable:
        if not exchange.resp_body_ref:
            violations += 1
            continue
        dedup_key = ("html" if is_html else "js", exchange.resp_body_ref)
        if dedup_key in scanned_refs:
            continue
        scanned_refs.add(dedup_key)

        body, body_truncated = _read_blueprint_body_safe(
            root_path, exchange.resp_body_ref
        )
        if body is None:
            violations += 1
            continue
        if body_truncated:
            violations += 1
        if not body:
            continue
        try:
            text = body.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            text = body.decode("latin-1")
        if is_html:
            scanner = _HtmlCspBlockerScanner()
            scanner.feed(text)
            scanner.close()
            violations += scanner.violations
        else:
            violations += len(_DYNAMIC_CODE_EXEC_RE.findall(text))
    return violations


def _auto_classify(
    bp: SiteBlueprint,
    *,
    mutation_endpoints: tuple[str, ...],
    api_miss_rate: float,
    csp_violations: int,
    max_dhash_delta: int,
) -> tuple[UrlGymTrack, tuple[str, ...]]:
    if bp.realtime_required:
        return UrlGymTrack.CLONE, ("realtime_websocket_required",)

    if csp_violations > 0:
        return UrlGymTrack.CLONE, ("replay_csp_violations",)

    if bp.self_check is not None and (
        api_miss_rate > MAX_API_MISS_RATE or max_dhash_delta > MAX_DHASH_DELTA
    ):
        return UrlGymTrack.CLONE, ("replay_fidelity_too_low",)

    if len(bp.origins) > MAX_REPLAY_ALIASES:
        return UrlGymTrack.CLONE, ("too_many_origins",)

    mutation_count = len(mutation_endpoints)
    if mutation_count == 0:
        return UrlGymTrack.REPLAY, ("read_only_site",)
    if mutation_count <= MAX_HYBRID_MUTATIONS:
        return UrlGymTrack.HYBRID, ("bounded_mutation_surface",)
    return UrlGymTrack.CLONE, ("wide_mutation_surface",)


def _check_override_feasibility(
    bp: SiteBlueprint,
    mode: UrlGymMode,
    *,
    mutation_endpoints: tuple[str, ...],
    api_miss_rate: float,
    csp_violations: int,
    max_dhash_delta: int,
) -> None:
    """Validate that an explicit mode override is feasible; raise ``ValueError`` otherwise."""
    if mode is UrlGymMode.CLONE:
        return

    if mode is UrlGymMode.REPLAY:
        if bp.realtime_required:
            raise ValueError("url_gym_mode_infeasible:realtime_websocket_required")
        if csp_violations > 0:
            raise ValueError("url_gym_mode_infeasible:replay_csp_violations")
        if api_miss_rate > MAX_API_MISS_RATE:
            raise ValueError("url_gym_mode_infeasible:replay_api_miss_rate_too_high")
        if max_dhash_delta > MAX_DHASH_DELTA:
            raise ValueError("url_gym_mode_infeasible:replay_dhash_delta_too_high")
        if len(bp.origins) > MAX_REPLAY_ALIASES:
            raise ValueError("url_gym_mode_infeasible:too_many_origins")
        if len(mutation_endpoints) > 0:
            raise ValueError("url_gym_mode_infeasible:mutations_present")
        return

    if mode is UrlGymMode.HYBRID:
        if bp.realtime_required:
            raise ValueError("url_gym_mode_infeasible:realtime_websocket_required")
        if csp_violations > 0:
            raise ValueError("url_gym_mode_infeasible:replay_csp_violations")
        if len(bp.origins) > MAX_REPLAY_ALIASES:
            raise ValueError("url_gym_mode_infeasible:too_many_origins")
        if len(mutation_endpoints) > MAX_HYBRID_MUTATIONS:
            raise ValueError("url_gym_mode_infeasible:wide_mutation_surface")
        return


def classify_track(
    bp: SiteBlueprint,
    requested: UrlGymMode | str = UrlGymMode.AUTO,
    *,
    blueprint_root: Path | None = None,
) -> TrackDecision:
    """Classify a captured ``SiteBlueprint`` into ``replay``, ``hybrid``, or ``clone``."""
    mode = _parse_requested_mode(requested)

    if bp.self_check is not None:
        csp_violations = bp.self_check.csp_violations
        api_miss_rate = bp.self_check.cache_misses / max(1, bp.self_check.total_requests)
        max_dhash_delta = bp.self_check.max_dhash_delta
    else:
        csp_violations = _scan_static_csp_violations(bp, blueprint_root)
        api_miss_rate = 0.0
        max_dhash_delta = 0

    mutation_endpoints = _collect_mutation_endpoints(bp)
    overlay_reads = _collect_overlay_reads(bp, mutation_endpoints)

    auto_track, auto_reasons = _auto_classify(
        bp,
        mutation_endpoints=mutation_endpoints,
        api_miss_rate=api_miss_rate,
        csp_violations=csp_violations,
        max_dhash_delta=max_dhash_delta,
    )

    if mode is UrlGymMode.AUTO:
        return TrackDecision(
            track=auto_track,
            reasons=auto_reasons,
            mutation_endpoints=mutation_endpoints,
            overlay_reads=overlay_reads,
            api_miss_rate=api_miss_rate,
            csp_violations=csp_violations,
        )

    _check_override_feasibility(
        bp,
        mode,
        mutation_endpoints=mutation_endpoints,
        api_miss_rate=api_miss_rate,
        csp_violations=csp_violations,
        max_dhash_delta=max_dhash_delta,
    )

    override_track = UrlGymTrack(mode.value)
    reasons = (f"explicit_mode_override:{override_track.value}", *auto_reasons)
    return TrackDecision(
        track=override_track,
        reasons=reasons,
        mutation_endpoints=mutation_endpoints,
        overlay_reads=overlay_reads,
        api_miss_rate=api_miss_rate,
        csp_violations=csp_violations,
    )


__all__ = [
    "MAX_API_MISS_RATE",
    "MAX_DHASH_DELTA",
    "MAX_HYBRID_MUTATIONS",
    "TrackDecision",
    "UrlGymMode",
    "UrlGymTrack",
    "classify_track",
    "normalize_path_template",
]
