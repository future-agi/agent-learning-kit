"""Track classifier for URL-to-Gym: Replay vs Hybrid vs Full-Stack Clone."""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from urllib.parse import urlsplit

from .blueprint import SiteBlueprint, UrlGymMode, UrlGymTrack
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
    for ep in mutation_endpoints:
        _method, path = ep.split(" ", 1)
        mutation_templates.add(path)
        prefix = _resource_prefix(path)
        if prefix:
            mutation_prefixes.add(prefix)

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
        get_prefix = _resource_prefix(template)
        if get_prefix and get_prefix in mutation_prefixes:
            reads.add(f"GET {template}")

    return tuple(sorted(reads))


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

    if bp.self_check is not None and csp_violations > 0:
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


def classify_track(
    bp: SiteBlueprint,
    requested: UrlGymMode | str = UrlGymMode.AUTO,
) -> TrackDecision:
    """Classify a captured ``SiteBlueprint`` into ``replay``, ``hybrid``, or ``clone``."""
    mode = _parse_requested_mode(requested)

    csp_violations = bp.self_check.csp_violations if bp.self_check is not None else 0
    api_miss_rate = (
        bp.self_check.cache_misses / max(1, bp.self_check.total_requests)
        if bp.self_check is not None
        else 0.0
    )
    max_dhash_delta = bp.self_check.max_dhash_delta if bp.self_check is not None else 0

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
