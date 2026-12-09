"""Sealed offline replay request handler, CSP builder, and header filter.

Mounted inside ``site_server.build_app`` when a bundle carries a ``replay/``
archive. Keeps one process, one ``X-ALK-Site-Key`` guard, and one readiness
probe across simulated, hybrid, and pure-replay worlds.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import (
    Callable,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from typing import Any
from urllib.parse import urlsplit

import anyio
import psycopg
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from fi.alk.harness.releases import ORIGINAL_HOST_HEADER
from fi.alk.harness.url_gym.replay_archive import ReplayArchive
from fi.alk.harness.url_gym.replay_matcher import (
    ReplayHit,
    ReplayMiss,
    ReplayRequest,
    ReplayStub,
    resolve,
)

logger = logging.getLogger(__name__)

MAX_REPLAY_BODY_BYTES = 5 * 1024 * 1024
_SITE_DIRECT_ACCESS = "site_direct_access"

_CSP_HASH_RE = re.compile(r"^'sha256-[A-Za-z0-9+/]+=*'$", re.ASCII)
_ORIGIN_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$",
    re.ASCII,
)
_ALLOWED_CSP_KEYS = frozenset({"origins", "script_hashes", "style_hashes"})
_FORBIDDEN_CSP_TOKENS = frozenset(
    {
        "'unsafe-inline'",
        "'unsafe-eval'",
        "'unsafe-hashes'",
        "'strict-dynamic'",
        "*",
    }
)

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
_DROPPED_RESPONSE_HEADERS = frozenset(
    {
        "alt-svc",
        "cache-control",
        "content-encoding",
        "content-length",
        "nel",
        "report-to",
        "strict-transport-security",
        "x-content-type-options",
    }
)
_STRIPPED_COOKIE_ATTRS = frozenset({"domain", "expires", "max-age"})

DirectAccessCallback = Callable[[str, str, str], None]
MissCallback = Callable[[dict[str, Any]], None]


def _check_no_ctl(value: str, *, label: str) -> None:
    if "\r" in value or "\n" in value or ";" in value:
        raise ValueError(
            f"{label} contains forbidden control or delimiter character: {value!r}"
        )
    if any(ord(ch) < 32 or ord(ch) > 126 for ch in value):
        raise ValueError(f"{label} must be printable ASCII: {value!r}")


def _validate_explicit_origin(raw: Any, *, label: str) -> str:
    if isinstance(raw, Mapping):
        scheme = str(raw.get("scheme") or "").strip().lower()
        host = str(raw.get("host") or "").strip().lower().rstrip(".")
        port_raw = raw.get("port")
        if scheme not in ("http", "https"):
            raise ValueError(f"{label}: unsupported origin scheme {scheme!r}")
        _check_no_ctl(host, label=label)
        if not host or "*" in host or _ORIGIN_HOST_RE.fullmatch(host) is None:
            raise ValueError(f"{label}: invalid origin host {host!r}")
        port: int | None = None
        if port_raw is not None:
            if isinstance(port_raw, bool) or not isinstance(port_raw, int):
                raise ValueError(
                    f"{label}: origin port must be an integer, got {port_raw!r}"
                )
            if port_raw < 1 or port_raw > 65535:
                raise ValueError(f"{label}: origin port out of range: {port_raw}")
            port = port_raw
        if (
            port is None
            or (scheme == "https" and port == 443)
            or (scheme == "http" and port == 80)
        ):
            return f"{scheme}://{host}"
        return f"{scheme}://{host}:{port}"

    if not isinstance(raw, str):
        raise ValueError(
            f"{label}: origin must be a string or mapping, got {type(raw).__name__}"
        )
    text = raw.strip()
    _check_no_ctl(text, label=label)
    lower = text.lower()
    if "unsafe-" in lower or lower in _FORBIDDEN_CSP_TOKENS or "*" in lower:
        raise ValueError(f"{label}: forbidden CSP token {raw!r}")
    if "://" not in text:
        raise ValueError(
            f"{label}: origin must include explicit scheme and host: {raw!r}"
        )
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"{label}: unsupported origin scheme in {raw!r}")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(
            f"{label}: origin must not contain path, query, or fragment: {raw!r}"
        )
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        raise ValueError(f"{label}: origin must not contain userinfo: {raw!r}")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "*" in host or _ORIGIN_HOST_RE.fullmatch(host) is None:
        raise ValueError(f"{label}: invalid origin host in {raw!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{label}: invalid origin port in {raw!r}") from exc
    if port is not None and (port < 1 or port > 65535):
        raise ValueError(f"{label}: origin port out of range in {raw!r}")
    scheme = parsed.scheme.lower()
    if (
        port is None
        or (scheme == "https" and port == 443)
        or (scheme == "http" and port == 80)
    ):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _validate_csp_hashes(raw_hashes: Any, *, label: str) -> list[str]:
    if raw_hashes is None:
        return []
    if isinstance(raw_hashes, (str, bytes)) or not isinstance(raw_hashes, Sequence):
        raise ValueError(f"{label} must be a sequence of sha256 CSP hashes")
    validated: set[str] = set()
    for item in raw_hashes:
        if not isinstance(item, str):
            raise ValueError(
                f"{label} entry must be a string, got {type(item).__name__}"
            )
        _check_no_ctl(item, label=label)
        lower = item.lower()
        if "unsafe-" in lower or lower in _FORBIDDEN_CSP_TOKENS or "blob:" in lower:
            raise ValueError(f"{label} contains forbidden CSP token: {item!r}")
        if _CSP_HASH_RE.fullmatch(item) is None:
            raise ValueError(
                f"{label} entry must match ^'sha256-[A-Za-z0-9+/]+=*'$, got {item!r}"
            )
        validated.add(item)
    return sorted(validated)


def _format_directive(name: str, *groups: Iterable[str]) -> str:
    tokens = [token for group in groups for token in group if token]
    return f"{name} {' '.join(tokens)}"


def build_csp(manifest: Mapping[str, Any]) -> str:
    """Build the sealed per-bundle Content-Security-Policy header for replay mode.

    Produces the exact Opus §3.2 policy:
    - explicit captured origins only (no wildcards, no scheme-only sources)
    - strict ``'sha256-...'`` hashes for captured inline scripts and styles
    - never ``'unsafe-inline'``, ``'unsafe-eval'``, ``'unsafe-hashes'``,
      ``'strict-dynamic'``, or ``blob:`` in script/worker contexts.

    Raises ``ValueError`` on any malformed origin, non-manifest CSP origin,
    invalid hash, forbidden token, or CR/LF injection attempt.
    """
    if not isinstance(manifest, Mapping):
        raise ValueError(f"manifest must be a mapping, got {type(manifest).__name__}")

    raw_origins = manifest.get("origins")
    if raw_origins is None:
        raw_origins = []
    if isinstance(raw_origins, (str, bytes)) or not isinstance(raw_origins, Sequence):
        raise ValueError("manifest['origins'] must be a sequence")

    manifest_origin_set = {
        _validate_explicit_origin(item, label="manifest.origins")
        for item in raw_origins
    }

    raw_csp = manifest.get("csp")
    if raw_csp is None:
        csp_cfg: Mapping[str, Any] = {}
    elif isinstance(raw_csp, Mapping):
        unknown_keys = set(raw_csp) - _ALLOWED_CSP_KEYS
        if unknown_keys:
            raise ValueError(
                f"manifest.csp contains unknown keys: {sorted(unknown_keys)}"
            )
        csp_cfg = raw_csp
    else:
        raise ValueError(
            f"manifest['csp'] must be a mapping, got {type(raw_csp).__name__}"
        )

    if "origins" in csp_cfg and csp_cfg["origins"] is not None:
        raw_csp_origins = csp_cfg["origins"]
        if isinstance(raw_csp_origins, (str, bytes)) or not isinstance(
            raw_csp_origins, Sequence
        ):
            raise ValueError("manifest.csp['origins'] must be a sequence")
        selected_origins_set: set[str] = set()
        for item in raw_csp_origins:
            origin = _validate_explicit_origin(item, label="manifest.csp.origins")
            if origin not in manifest_origin_set:
                raise ValueError(
                    f"CSP origin {origin!r} is not listed in manifest['origins']"
                )
            selected_origins_set.add(origin)
        origins = sorted(selected_origins_set)
    else:
        origins = sorted(manifest_origin_set)

    script_hashes = _validate_csp_hashes(
        csp_cfg.get("script_hashes"), label="manifest.csp.script_hashes"
    )
    style_hashes = _validate_csp_hashes(
        csp_cfg.get("style_hashes"), label="manifest.csp.style_hashes"
    )

    directives = [
        _format_directive("default-src", ("'self'",), origins),
        _format_directive("script-src", ("'self'",), origins, script_hashes),
        _format_directive("style-src", ("'self'",), origins, style_hashes),
        _format_directive("img-src", ("'self'",), origins, ("data:", "blob:")),
        _format_directive("font-src", ("'self'",), origins, ("data:",)),
        _format_directive("connect-src", ("'self'",), origins),
        _format_directive("frame-src", ("'self'",), origins),
        _format_directive("worker-src", ("'self'",), origins),
        "object-src 'none'",
        "base-uri 'self'",
        _format_directive("form-action", ("'self'",), origins),
        "frame-ancestors 'self'",
    ]
    policy = "; ".join(directives)

    lower_policy = policy.lower()
    if (
        "\r" in policy
        or "\n" in policy
        or "unsafe-" in lower_policy
        or "'strict-dynamic'" in lower_policy
        or "*" in policy
    ):
        raise ValueError("constructed CSP failed safety invariant check")
    return policy


def strip_set_cookie_attributes(raw_cookie: str) -> str:
    """Strip ``Domain``, ``Expires``, and ``Max-Age`` attributes from a ``Set-Cookie`` value."""
    parts = raw_cookie.split(";")
    if not parts:
        return ""
    kept = [parts[0].strip()]
    for attr in parts[1:]:
        stripped = attr.strip()
        if not stripped:
            continue
        attr_name = stripped.split("=", 1)[0].strip().lower()
        if attr_name in _STRIPPED_COOKIE_ATTRS:
            continue
        kept.append(stripped)
    return "; ".join(kept)


def _is_latin1_safe(text: str) -> bool:
    if "\r" in text or "\n" in text:
        return False
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def filter_replay_headers(
    recorded_headers: Mapping[str, str],
    *,
    csp_header: str,
    fallback_content_type: str = "",
) -> list[tuple[str, str]]:
    """Filter recorded upstream headers and attach forced replay security headers."""
    dynamic_hop_by_hop: set[str] = set()
    for raw_k, raw_v in recorded_headers.items():
        if str(raw_k).strip().lower() == "connection":
            for token in str(raw_v).split(","):
                name = token.strip().lower()
                if name:
                    dynamic_hop_by_hop.add(name)

    filtered: list[tuple[str, str]] = []
    has_content_type = False
    for raw_k, raw_v in recorded_headers.items():
        name = str(raw_k).strip()
        lower = name.lower()
        if not name or not _is_latin1_safe(name):
            continue
        if (
            lower in _HOP_BY_HOP_HEADERS
            or lower in dynamic_hop_by_hop
            or lower in _DROPPED_RESPONSE_HEADERS
            or lower.startswith("content-security-policy")
        ):
            continue
        if lower == "set-cookie":
            for line in str(raw_v).splitlines():
                cleaned = strip_set_cookie_attributes(line)
                if cleaned and _is_latin1_safe(cleaned):
                    filtered.append(("set-cookie", cleaned))
            continue
        value = str(raw_v).strip()
        if not _is_latin1_safe(value):
            continue
        if lower == "content-type":
            has_content_type = True
        filtered.append((lower, value))

    if not has_content_type and fallback_content_type:
        ct = fallback_content_type.strip()
        if ct and _is_latin1_safe(ct):
            filtered.append(("content-type", ct))

    filtered.append(("cache-control", "no-store"))
    filtered.append(("content-security-policy", csp_header))
    filtered.append(("x-content-type-options", "nosniff"))
    return filtered


class _ReplayCursorMap(MutableMapping[str, int]):
    """MutableMapping persisted to ``_alk_replay_cursors`` with in-memory fallback."""

    def __init__(self, state: ReplayRuntimeState) -> None:
        self._state = state

    def __getitem__(self, key: str) -> int:
        val = self._state.get_cursor(key)
        if val is None:
            raise KeyError(key)
        return val

    def __setitem__(self, key: str, value: int) -> None:
        self._state.set_cursor(key, int(value))

    def __delitem__(self, key: str) -> None:
        self._state.delete_cursor(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._state.cursor_keys())

    def __len__(self) -> int:
        return len(self._state.cursor_keys())


class ReplayRuntimeState:
    """Manages replay sequence cursors and miss logs in Postgres or in-memory fallback."""

    def __init__(
        self,
        database_url: str | None = None,
        *,
        cursors: MutableMapping[str, int] | None = None,
        on_miss: MissCallback | None = None,
    ) -> None:
        self._database_url = (database_url or "").strip()
        self._custom_cursors = cursors
        self._on_miss = on_miss
        self._lock = threading.Lock()
        self._mem_cursors: dict[str, int] = {}
        self._mem_misses: list[dict[str, Any]] = []
        self._db_probed = False
        self._db_cursors_ready = False
        self._db_misses_ready = False
        self._cursor_view: MutableMapping[str, int] = (
            cursors if cursors is not None else _ReplayCursorMap(self)
        )

    @property
    def cursors(self) -> MutableMapping[str, int]:
        return self._cursor_view

    @property
    def misses(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._mem_misses)

    def _probe_db_locked(self) -> None:
        if self._db_probed:
            return
        self._db_probed = True
        if not self._database_url:
            return
        try:
            with psycopg.connect(
                self._database_url, autocommit=True, connect_timeout=2
            ) as conn:
                row = conn.execute(
                    "SELECT to_regclass('public._alk_replay_cursors'), "
                    "to_regclass('public._alk_replay_misses')"
                ).fetchone()
                if row is not None:
                    self._db_cursors_ready = row[0] is not None
                    self._db_misses_ready = row[1] is not None
        except Exception as exc:  # noqa: BLE001 - fall back to in-memory for standalone tests
            logger.debug(
                "replay Postgres state unavailable (%s); using in-memory fallback",
                type(exc).__name__,
            )

    def get_cursor(self, key: str) -> int | None:
        with self._lock:
            self._probe_db_locked()
            if self._db_cursors_ready:
                try:
                    with psycopg.connect(
                        self._database_url, autocommit=True, connect_timeout=2
                    ) as conn:
                        row = conn.execute(
                            "SELECT n FROM _alk_replay_cursors WHERE key = %s",
                            (key,),
                        ).fetchone()
                        return int(row[0]) if row is not None else None
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "replay cursor read failed (%s); falling back to memory",
                        type(exc).__name__,
                    )
                    self._db_cursors_ready = False
            return self._mem_cursors.get(key)

    def set_cursor(self, key: str, value: int) -> None:
        with self._lock:
            self._probe_db_locked()
            if self._db_cursors_ready:
                try:
                    with psycopg.connect(
                        self._database_url, autocommit=True, connect_timeout=2
                    ) as conn:
                        conn.execute(
                            "INSERT INTO _alk_replay_cursors (key, n) VALUES (%s, %s) "
                            "ON CONFLICT (key) DO UPDATE SET n = EXCLUDED.n",
                            (key, value),
                        )
                        return
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "replay cursor write failed (%s); falling back to memory",
                        type(exc).__name__,
                    )
                    self._db_cursors_ready = False
            self._mem_cursors[key] = value

    def delete_cursor(self, key: str) -> None:
        with self._lock:
            self._probe_db_locked()
            if self._db_cursors_ready:
                try:
                    with psycopg.connect(
                        self._database_url, autocommit=True, connect_timeout=2
                    ) as conn:
                        conn.execute(
                            "DELETE FROM _alk_replay_cursors WHERE key = %s",
                            (key,),
                        )
                        return
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "replay cursor delete failed (%s); falling back to memory",
                        type(exc).__name__,
                    )
                    self._db_cursors_ready = False
            self._mem_cursors.pop(key, None)

    def cursor_keys(self) -> list[str]:
        with self._lock:
            self._probe_db_locked()
            if self._db_cursors_ready:
                try:
                    with psycopg.connect(
                        self._database_url, autocommit=True, connect_timeout=2
                    ) as conn:
                        rows = conn.execute(
                            "SELECT key FROM _alk_replay_cursors ORDER BY key ASC"
                        ).fetchall()
                        return [str(r[0]) for r in rows]
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "replay cursor list failed (%s); falling back to memory",
                        type(exc).__name__,
                    )
                    self._db_cursors_ready = False
            return list(self._mem_cursors)

    def record_miss(
        self,
        *,
        method: str,
        origin: str,
        path: str,
        canonical_key: str,
        tier_reached: int,
        kind: str,
    ) -> None:
        """Record a replay miss or stub in ``_alk_replay_misses`` (never ``_alk_tool_trace``)."""
        record = {
            "at": time.time(),
            "method": method,
            "origin": origin,
            "path": path,
            "canonical_key": canonical_key,
            "tier_reached": int(tier_reached),
            "kind": kind,
        }
        if self._on_miss is not None:
            self._on_miss(record)
        with self._lock:
            self._mem_misses.append(record)
            self._probe_db_locked()
            if self._db_misses_ready:
                try:
                    with psycopg.connect(
                        self._database_url, autocommit=True, connect_timeout=2
                    ) as conn:
                        conn.execute(
                            "INSERT INTO _alk_replay_misses "
                            "(at, method, origin, path, canonical_key, tier_reached, kind) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                            (
                                record["at"],
                                record["method"],
                                record["origin"],
                                record["path"],
                                record["canonical_key"],
                                record["tier_reached"],
                                record["kind"],
                            ),
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "replay miss insert failed (%s); keeping in-memory record",
                        type(exc).__name__,
                    )
                    self._db_misses_ready = False


async def _read_bounded_request_body(request: Request, limit: int) -> bytes | None:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length.strip()) > limit:
                return None
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _build_response_with_headers(
    *,
    content: bytes,
    status_code: int,
    header_pairs: Sequence[tuple[str, str]],
) -> Response:
    response = Response(content=content, status_code=status_code)
    # Preserve content-length from Starlette for non-204, then replace with exact pairs.
    raw: list[tuple[bytes, bytes]] = []
    if status_code != 204:
        raw.append((b"content-length", str(len(content)).encode("ascii")))
    for name, value in header_pairs:
        raw.append((name.encode("latin-1"), value.encode("latin-1")))
    response.raw_headers = raw
    return response


async def handle_replay_request(
    request: Request,
    *,
    archive: ReplayArchive,
    csp_header: str,
    state: ReplayRuntimeState,
    on_direct_access: DirectAccessCallback,
) -> Response:
    """Resolve and serve one HTTP request from a sealed ``ReplayArchive``.

    Assumes ``X-ALK-Site-Key`` has already been verified by ``site_server``.
    Missing ``X-ALK-Original-Host`` returns 400 and records direct access.
    """
    origin = (request.headers.get(ORIGINAL_HOST_HEADER) or "").strip()
    if not origin:
        await anyio.to_thread.run_sync(
            lambda: on_direct_access(
                _SITE_DIRECT_ACCESS, request.method, request.url.path
            )
        )
        return JSONResponse(
            {
                "ok": False,
                "error": f"Missing {ORIGINAL_HOST_HEADER} header in replay mode.",
            },
            status_code=400,
        )

    raw_body = await _read_bounded_request_body(request, MAX_REPLAY_BODY_BYTES)
    if raw_body is None:
        return JSONResponse(
            {"ok": False, "error": "Request body exceeds maximum replay size."},
            status_code=413,
        )

    replay_req = ReplayRequest(
        method=request.method,
        origin=origin,
        path=request.url.path,
        query=request.url.query,
        body=raw_body,
        headers=dict(request.headers),
    )

    def _resolve_and_load() -> tuple[int, bytes, list[tuple[str, str]]]:
        outcome = resolve(
            archive,
            replay_req,
            state.cursors,
            rules=archive.rules,
        )
        if isinstance(outcome, ReplayHit):
            body = (
                b""
                if request.method.upper() == "HEAD" or outcome.exchange.status == 204
                else archive.read_blob(outcome.exchange)
            )
            headers = filter_replay_headers(
                outcome.exchange.headers,
                csp_header=csp_header,
                fallback_content_type=outcome.exchange.mime
                if outcome.exchange.status != 204
                else "",
            )
            return outcome.exchange.status, body, headers

        assert isinstance(outcome, (ReplayStub, ReplayMiss))
        state.record_miss(
            method=outcome.canonical_key.method,
            origin=outcome.canonical_key.origin,
            path=outcome.canonical_key.path,
            canonical_key=outcome.canonical_key.as_string(),
            tier_reached=outcome.tier_reached,
            kind=outcome.kind,
        )
        body = (
            b""
            if request.method.upper() == "HEAD" or outcome.status == 204
            else outcome.body
        )
        stub_headers = outcome.headers if isinstance(outcome, ReplayStub) else {}
        headers = filter_replay_headers(
            stub_headers,
            csp_header=csp_header,
            fallback_content_type=outcome.content_type if outcome.status != 204 else "",
        )
        return outcome.status, body, headers

    status_code, body, header_pairs = await anyio.to_thread.run_sync(_resolve_and_load)
    return _build_response_with_headers(
        content=body,
        status_code=status_code,
        header_pairs=header_pairs,
    )
