"""The simulated website server a composed site release bundle runs once per world.

Serves the release's static `site/` assets (`GET /<path>` with `index.html` fallback for SPA page
routes), maps `POST /api/<tool>` onto `WorldTools.call(tool, args)` so every site read and write
runs through the release's handlers in one transaction with `_alk_tool_trace`, and answers
`GET /healthz` once ready.

Every request except `GET /healthz` must carry `X-ALK-Site-Key` matching `SITE_KEY` (injected only
by the kit browser proxy). Missing or wrong keys receive HTTP 403 and leave one refused
`site_direct_access` row in `_alk_tool_trace` attributed to the agent.

Every response carries `Content-Security-Policy: default-src 'self'` and `Cache-Control: no-store`.

    PORT=8090 DATABASE_URL=postgresql://... SITE_KEY=... python -m fi.alk.harness.site_server
"""

from __future__ import annotations

import contextlib
import hmac
import inspect
import json
import logging
import math
import mimetypes
import os
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping, MutableMapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio
import psycopg
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fi.alk.harness.releases import ORIGINAL_HOST_HEADER, REPLAY, SITE_KEY_HEADER
from fi.alk.harness.world_door import (
    CALL_EXECUTION_ID_HEADER,
    read_call_execution_id_file,
)
from fi.alk.harness.url_gym.route_aliases import (
    RouteAlias,
    RouteAliasError,
    RouteAliasTable,
    extract_args,
    parse_route_aliases,
)
from fi.alk.harness.world_tools import WorldTools, attach_servers, load_handlers

if TYPE_CHECKING:
    from fi.alk.harness.url_gym.replay_archive import ReplayArchive

logger = logging.getLogger(__name__)

HEALTH_PATH = "/healthz"
SITE_DIRECTORY = "site"
SITE_DIRECT_ACCESS = "site_direct_access"
DIRECT_ACCESS_MESSAGE = "Direct access to the simulated site is refused."
CSP_HEADER = "default-src 'self'"
CACHE_CONTROL_HEADER = "no-store"
NOSNIFF_HEADER = "nosniff"
MAX_API_BODY_BYTES = 1024 * 1024
_MAX_STATIC_PATH_BYTES = 1024
_MAX_PATH_SEGMENT_BYTES = 255

_CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}

_ERROR_STATUS = {
    "refused": 422,
    "invalid": 400,
    "fault": 500,
}

DirectAccessRecorder = Callable[[str, str, str], None]


def record_direct_access(
    database_url: str,
    *,
    name: str,
    method: str,
    path: str,
    call_execution_id: str | None = None,
) -> None:
    """Insert one refused `site_direct_access` row directly into `_alk_tool_trace`.

    `WorldTools.call` does not write this row because the request never reached a tool handler;
    writing it here ensures an agent bypassing the browser proxy shows up as Denied in World
    changes. Database errors are logged by type only (never leaking DSN credentials) so the caller
    always still receives 403.
    """
    active_call_id = (
        call_execution_id.strip()
        if isinstance(call_execution_id, str) and call_execution_id.strip()
        else None
    )
    try:
        with psycopg.connect(
            database_url, autocommit=True, connect_timeout=5
        ) as connection:
            cursor = connection.execute("SELECT * FROM _alk_tool_trace LIMIT 0")
            logged = {col.name for col in cursor.description or ()}
            row: dict[str, Any] = {
                "name": name,
                "arguments": json.dumps(
                    {"method": method, "path": path}, sort_keys=True
                ),
                "result": json.dumps(None),
                "ok": False,
                "error": DIRECT_ACCESS_MESSAGE,
                "at": time.time(),
            }
            optional = {
                "actor_id": "agent",
                "outcome": "refused",
                "refusal": DIRECT_ACCESS_MESSAGE,
                "refusal_code": SITE_DIRECT_ACCESS,
                "status": "refused",
                "effect": "write",
                "method": method,
                "endpoint": path,
                "call_execution_id": active_call_id,
            }
            for column, value in optional.items():
                if column in logged:
                    row[column] = value
            connection.execute(
                f"INSERT INTO _alk_tool_trace ({', '.join(row)}) "  # noqa: S608 - fixed columns
                f"VALUES ({', '.join(['%s'] * len(row))})",
                list(row.values()),
            )
    except Exception as exc:  # noqa: BLE001 - never leak DSN or replace 403 with 500
        logger.warning("site_direct_access trace insert failed: %s", type(exc).__name__)


class _SecurityHeadersMiddleware:
    """Attach strict CSP and no-store caching headers to every HTTP response."""

    def __init__(self, app: ASGIApp, *, csp_header: str = CSP_HEADER) -> None:
        self._app = app
        self._csp_bytes = csp_header.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if k.lower()
                    not in (
                        b"content-security-policy",
                        b"cache-control",
                        b"x-content-type-options",
                    )
                ]
                headers.append((b"content-security-policy", self._csp_bytes))
                headers.append((b"cache-control", CACHE_CONTROL_HEADER.encode("ascii")))
                headers.append(
                    (b"x-content-type-options", NOSNIFF_HEADER.encode("ascii"))
                )
                message = {**message, "headers": headers}
            await send(message)

        await self._app(scope, receive, send_with_headers)


def _media_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _CONTENT_TYPES:
        return _CONTENT_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _is_valid_static_path(raw_path: str) -> bool:
    """Reject NUL bytes and overlong paths/segments before touching the filesystem."""
    if "\x00" in raw_path:
        return False
    if len(raw_path.encode("utf-8")) > _MAX_STATIC_PATH_BYTES:
        return False
    return all(
        len(segment.encode("utf-8")) <= _MAX_PATH_SEGMENT_BYTES
        for segment in raw_path.split("/")
    )


def _resolve_static_file(site_root: Path, raw_path: str) -> Path | None:
    """Resolve `raw_path` under `site_root`, falling back to `index.html` for page routes."""
    if "\x00" in raw_path:
        return None
    rel = raw_path.lstrip("/")
    if not rel:
        index = site_root / "index.html"
        return index if index.is_file() else None
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        return None
    try:
        candidate = (site_root / rel_path).resolve()
        candidate.relative_to(site_root)
        is_file = candidate.is_file()
        is_dir = False if is_file else candidate.is_dir()
    except (OSError, ValueError):
        return None
    if is_file:
        return candidate
    if is_dir:
        nested_index = candidate / "index.html"
        try:
            if nested_index.is_file():
                return nested_index
        except OSError:
            return None
        return None
    # A missing static asset with an extension fails 404 rather than serving HTML as JS/CSS.
    if rel_path.suffix:
        return None
    index = site_root / "index.html"
    return index if index.is_file() else None


async def _read_bounded_body(request: Request, limit: int) -> bytes | None:
    """Read up to `limit` bytes from `request`; return None if the body exceeds `limit`."""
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


def _direct_access_name(path: str) -> str:
    if path.startswith("/api/"):
        tail = path[len("/api/") :].strip("/")
        if tail and "/" not in tail:
            return tail
    return SITE_DIRECT_ACCESS


_EXACT_INT_RE = re.compile(r"^[+-]?\d+$")


def _schema_types(prop: Mapping[str, Any]) -> set[str]:
    types: set[str] = set()
    raw_type = prop.get("type")
    if isinstance(raw_type, str):
        types.add(raw_type)
    elif isinstance(raw_type, (list, tuple)):
        for item in raw_type:
            if isinstance(item, str):
                types.add(item)
    for branch_key in ("anyOf", "oneOf"):
        branches = prop.get(branch_key)
        if isinstance(branches, (list, tuple)):
            for branch in branches:
                if isinstance(branch, Mapping):
                    types.update(_schema_types(branch))
    return types


def _find_tool_properties(world: WorldTools, tool_name: str) -> Mapping[str, Any] | None:
    candidates: list[Any] = list(getattr(world, "environment_tools", ()) or ())
    if not candidates and hasattr(world, "tools") and callable(world.tools):
        try:
            candidates = list(world.tools() or ())
        except Exception:  # noqa: BLE001
            candidates = []
    for tool_def in candidates:
        name = (
            tool_def.get("name")
            if isinstance(tool_def, Mapping)
            else getattr(tool_def, "name", None)
        )
        if name != tool_name:
            continue
        params = (
            tool_def.get("parameters")
            if isinstance(tool_def, Mapping)
            else getattr(tool_def, "parameters", None)
        )
        if isinstance(params, Mapping):
            props = params.get("properties")
            if isinstance(props, Mapping):
                return props
    return None


def _coerce_form_string(value: str, types: set[str]) -> Any:
    if not types or "string" in types:
        return value
    stripped = value.strip()
    if not stripped:
        return value
    if "integer" in types and _EXACT_INT_RE.fullmatch(stripped):
        return int(stripped)
    if "number" in types:
        try:
            num = float(stripped)
        except ValueError:
            num = math.nan
        if math.isfinite(num):
            return int(stripped) if _EXACT_INT_RE.fullmatch(stripped) else num
    if "boolean" in types:
        lower = stripped.lower()
        if lower == "true":
            return True
        if lower == "false":
            return False
    return value


def _coerce_form_arguments(
    world: WorldTools, tool_name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Losslessly coerce string form values to declared integer/number/boolean parameter types.

    Invalid strings (e.g. ``"0.5"`` or ``"abc"`` for an ``integer`` field) are left untouched so
    strict JSON Schema validation inside ``WorldTools.call`` still refuses them.
    """
    props = _find_tool_properties(world, tool_name)
    if not props:
        return arguments
    coerced: dict[str, Any] = {}
    for key, value in arguments.items():
        if isinstance(value, str) and key in props and isinstance(props[key], Mapping):
            coerced[key] = _coerce_form_string(value, _schema_types(props[key]))
        else:
            coerced[key] = value
    return coerced


def _known_world_tools(world: WorldTools) -> set[str]:
    names: set[str] = set()
    handlers = getattr(world, "handlers", None)
    if isinstance(handlers, Mapping):
        names.update(str(k) for k in handlers)
    candidates: list[Any] = list(getattr(world, "environment_tools", ()) or ())
    if not candidates and hasattr(world, "tools") and callable(world.tools):
        try:
            candidates = list(world.tools() or ())
        except Exception:  # noqa: BLE001
            candidates = []
    for tool_def in candidates:
        name = (
            tool_def.get("name")
            if isinstance(tool_def, Mapping)
            else getattr(tool_def, "name", None)
        )
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _normalize_request_origin(raw: str | None) -> str | None:
    """Normalize ``X-ALK-Original-Host`` to lowercase host[:non-default-port]."""
    if not raw:
        return None
    text = raw.strip().lower()
    if not text:
        return None
    scheme = ""
    if "://" in text:
        parsed = urlsplit(text)
        if (
            parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            return text
        scheme = parsed.scheme
        host_port = parsed.netloc
    else:
        host_port = text

    if ":" in host_port and not host_port.endswith("]"):
        host, port_str = host_port.rsplit(":", 1)
        host = host.rstrip(".")
        if port_str.isdigit():
            port = int(port_str)
            if (
                (scheme == "http" and port == 80)
                or (scheme == "https" and port == 443)
                or (not scheme and port in (80, 443))
            ):
                return host or None
            return f"{host}:{port}" if host else None
        return f"{host}:{port_str}" if host else None
    host = host_port.rstrip(".")
    return host or None


def build_app(
    world: WorldTools,
    *,
    site_dir: Path,
    site_key: str,
    on_direct_access: DirectAccessRecorder | None = None,
    replay: ReplayArchive | None = None,
    aliases: RouteAliasTable | None = None,
    replay_cursors: MutableMapping[str, int] | None = None,
    on_replay_miss: Callable[[dict[str, Any]], None] | None = None,
) -> ASGIApp:
    """Build the Starlette app serving simulated sites, route aliases, `/api/<tool>`, and replay."""
    if not site_key:
        raise ValueError("site_key must be non-empty")
    site_root = Path(site_dir).resolve()
    recorder = on_direct_access or (
        lambda name, method, path: record_direct_access(
            world.database_url, name=name, method=method, path=path
        )
    )

    if replay is not None:
        from fi.alk.harness.replay_server import (
            ReplayRuntimeState,
            build_csp,
            handle_replay_request,
        )

        csp_header = build_csp(replay.manifest)
        replay_state: ReplayRuntimeState | None = ReplayRuntimeState(
            getattr(world, "database_url", None),
            cursors=replay_cursors,
            on_miss=on_replay_miss,
        )
    else:
        csp_header = CSP_HEADER
        replay_state = None

    known_world_tools = _known_world_tools(world)
    resolved_aliases = aliases
    if (
        replay is not None
        and resolved_aliases is None
        and replay.manifest.get("write_overlay")
    ):
        resolved_aliases = parse_route_aliases(
            replay.manifest["write_overlay"],
            known_tools=known_world_tools,
        )
    expected_key_bytes = site_key.encode("utf-8")
    try:
        call_params = inspect.signature(world.call).parameters
        pass_call_execution_id = "call_execution_id" in call_params or any(
            param.kind is inspect.Parameter.VAR_KEYWORD
            for param in call_params.values()
        )
    except (TypeError, ValueError):
        pass_call_execution_id = False

    def _call_world(
        tool_name: str, arguments: Any, call_execution_id: str | None
    ) -> Any:
        if pass_call_execution_id:
            return world.call(
                tool_name, arguments, call_execution_id=call_execution_id
            )
        return world.call(tool_name, arguments)

    def _request_call_execution_id(request: Request) -> str | None:
        return (
            request.headers.get(CALL_EXECUTION_ID_HEADER) or ""
        ).strip() or read_call_execution_id_file()

    async def _check_site_key(request: Request) -> JSONResponse | None:
        provided = request.headers.get(SITE_KEY_HEADER) or ""
        if provided and hmac.compare_digest(
            provided.encode("latin-1"), expected_key_bytes
        ):
            return None
        action_name = _direct_access_name(request.url.path)
        call_execution_id = _request_call_execution_id(request)
        if on_direct_access is not None:
            await anyio.to_thread.run_sync(
                lambda: on_direct_access(action_name, request.method, request.url.path)
            )
        else:
            await anyio.to_thread.run_sync(
                lambda: record_direct_access(
                    world.database_url,
                    name=action_name,
                    method=request.method,
                    path=request.url.path,
                    call_execution_id=call_execution_id,
                )
            )
        return JSONResponse(
            {"ok": False, "error": DIRECT_ACCESS_MESSAGE},
            status_code=403,
        )

    async def _dispatch_route_alias(
        request: Request,
        alias: RouteAlias,
        path_params: Mapping[str, str],
    ) -> Response:
        response = await _dispatch_route_alias_inner(request, alias, path_params)
        if replay is not None:
            response.headers["cache-control"] = CACHE_CONTROL_HEADER
        return response

    async def _dispatch_route_alias_inner(
        request: Request,
        alias: RouteAlias,
        path_params: Mapping[str, str],
    ) -> Response:
        raw = await _read_bounded_body(request, MAX_API_BODY_BYTES)
        if raw is None:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Request body exceeds the maximum allowed size.",
                },
                status_code=413,
            )

        if alias.graphql:
            try:
                doc = json.loads(raw.decode("utf-8")) if raw and raw.strip() else {}
            except (UnicodeDecodeError, ValueError, RecursionError):
                return JSONResponse(
                    {"errors": [{"message": "Request body must be valid JSON."}]},
                    status_code=400,
                )
            if not isinstance(doc, Mapping):
                return JSONResponse(
                    {"errors": [{"message": "Request body must be a JSON object."}]},
                    status_code=400,
                )
            op_name = doc.get("operationName")
            if not isinstance(op_name, str) or op_name not in alias.graphql_ops:
                return JSONResponse(
                    {"errors": [{"message": f"Unknown GraphQL operation: {op_name!r}"}]},
                    status_code=400,
                )
            tool_name = alias.graphql_ops[op_name]
            raw_vars = doc.get("variables")
            if raw_vars is None:
                arguments: dict[str, Any] = {}
            elif isinstance(raw_vars, Mapping):
                arguments = dict(raw_vars)
            else:
                return JSONResponse(
                    {"errors": [{"message": "GraphQL variables must be a JSON object."}]},
                    status_code=400,
                )
            coerced = _coerce_form_arguments(world, tool_name, arguments)
            call_execution_id = _request_call_execution_id(request)
            outcome = await anyio.to_thread.run_sync(
                lambda: _call_world(tool_name, coerced, call_execution_id)
            )
            if outcome.status == "ok":
                return JSONResponse(
                    {"data": outcome.result}, status_code=alias.status_ok
                )
            if outcome.status == "refused":
                return JSONResponse(
                    {"errors": [{"message": outcome.error or "refused"}]},
                    status_code=200,
                )
            status_code = _ERROR_STATUS.get(outcome.status, 500)
            return JSONResponse(
                {"errors": [{"message": outcome.error or outcome.status}]},
                status_code=status_code,
            )

        assert alias.tool is not None
        try:
            extracted = extract_args(alias, path_params, request.url.query, raw)
        except RouteAliasError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        coerced = _coerce_form_arguments(world, alias.tool, extracted)
        call_execution_id = _request_call_execution_id(request)
        outcome = await anyio.to_thread.run_sync(
            lambda: _call_world(alias.tool, coerced, call_execution_id)
        )
        if outcome.status == "ok":
            if alias.status_ok == 204:
                return Response(content=b"", status_code=204)
            if alias.response == "envelope":
                return JSONResponse(
                    {"ok": True, "result": outcome.result},
                    status_code=alias.status_ok,
                )
            return JSONResponse(outcome.result, status_code=alias.status_ok)
        if outcome.status == "refused":
            if isinstance(outcome.result, Mapping) and outcome.result:
                return JSONResponse(dict(outcome.result), status_code=422)
            return JSONResponse(
                {"ok": False, "error": outcome.error or "refused"},
                status_code=422,
            )
        status_code = _ERROR_STATUS.get(outcome.status, 500)
        return JSONResponse(
            {"ok": False, "error": outcome.error or outcome.status},
            status_code=status_code,
        )

    def _match_alias(request: Request) -> tuple[RouteAlias, dict[str, str]] | None:
        if resolved_aliases is None:
            return None
        origin = _normalize_request_origin(request.headers.get(ORIGINAL_HOST_HEADER))
        return resolved_aliases.match(request.method, origin, request.url.path)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    async def api_tool(request: Request) -> Response:
        denied = await _check_site_key(request)
        if denied is not None:
            return denied
        matched = _match_alias(request)
        if matched is not None:
            alias, path_params = matched
            return await _dispatch_route_alias(request, alias, path_params)
        tool = str(request.path_params.get("tool") or "").strip()
        if (
            replay is not None
            and replay_state is not None
            and tool not in known_world_tools
        ):
            return await handle_replay_request(
                request,
                archive=replay,
                csp_header=csp_header,
                state=replay_state,
                on_direct_access=recorder,
            )
        raw = await _read_bounded_body(request, MAX_API_BODY_BYTES)
        if raw is None:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Request body exceeds the maximum allowed size.",
                },
                status_code=413,
            )
        if not raw or not raw.strip():
            arguments: Any = {}
        else:
            try:
                arguments = json.loads(raw)
            except (UnicodeDecodeError, ValueError, RecursionError):
                return JSONResponse(
                    {"ok": False, "error": "Request body must be valid JSON."},
                    status_code=400,
                )
        if not isinstance(arguments, dict):
            return JSONResponse(
                {"ok": False, "error": "Request body must be a JSON object."},
                status_code=400,
            )
        coerced_arguments = _coerce_form_arguments(world, tool, arguments)
        call_execution_id = _request_call_execution_id(request)
        outcome = await anyio.to_thread.run_sync(
            lambda: _call_world(tool, coerced_arguments, call_execution_id)
        )
        if outcome.status == "ok":
            return JSONResponse({"ok": True, "result": outcome.result}, status_code=200)
        status_code = _ERROR_STATUS.get(outcome.status, 500)
        return JSONResponse(
            {"ok": False, "error": outcome.error or outcome.status},
            status_code=status_code,
        )

    async def catch_all(request: Request) -> Response:
        denied = await _check_site_key(request)
        if denied is not None:
            return denied
        matched = _match_alias(request)
        if matched is not None:
            alias, path_params = matched
            return await _dispatch_route_alias(request, alias, path_params)
        if replay is not None and replay_state is not None:
            return await handle_replay_request(
                request,
                archive=replay,
                csp_header=csp_header,
                state=replay_state,
                on_direct_access=recorder,
            )
        rel = str(request.path_params.get("path") or "")
        if rel == "api" or rel.startswith("api/"):
            return JSONResponse(
                {"ok": False, "error": "API endpoints accept POST /api/<tool> only."},
                status_code=405,
            )
        if request.method not in ("GET", "HEAD"):
            return JSONResponse(
                {"ok": False, "error": "Method not allowed."},
                status_code=405,
            )
        if not _is_valid_static_path(rel):
            return JSONResponse(
                {"ok": False, "error": "Invalid request path."},
                status_code=400,
            )
        target = _resolve_static_file(site_root, rel)
        if target is None and rel == "favicon.ico":
            # A browser asks for it on its own: a missing one is no fault of the page.
            return Response(status_code=204)
        if target is None:
            return Response("Not found", status_code=404, media_type="text/plain")
        body = b"" if request.method == "HEAD" else target.read_bytes()
        return Response(content=body, status_code=200, media_type=_media_type(target))

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            try:
                if replay_state is not None:
                    await anyio.to_thread.run_sync(replay_state.close)
            finally:
                await anyio.to_thread.run_sync(world.close)

    catch_all_methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
    app = Starlette(
        routes=[
            Route(HEALTH_PATH, endpoint=health, methods=["GET"]),
            Route("/api/{tool:str}", endpoint=api_tool, methods=["POST"]),
            Route("/", endpoint=catch_all, methods=catch_all_methods),
            Route("/{path:path}", endpoint=catch_all, methods=catch_all_methods),
        ],
        lifespan=lifespan,
    )
    return _SecurityHeadersMiddleware(app, csp_header=csp_header)


def main() -> None:
    import uvicorn

    from fi.alk.harness.releases import load_servers, load_tools
    from fi.alk.harness.url_gym.replay_archive import ReplayArchive

    here = Path.cwd()
    database_url = os.environ["DATABASE_URL"]
    site_key = os.environ.get("SITE_KEY", "").strip()
    if not site_key:
        raise RuntimeError("SITE_KEY environment variable is required")
    site_dir = Path(os.environ.get("SITE_DIR") or (here / SITE_DIRECTORY))
    tools = load_tools(here)
    known_tools = {tool.name for tool in tools}
    world = WorldTools(
        load_handlers(here / "tools.json", here / "handlers"),
        tools,
        database_url,
        binding=None,
        attached=attach_servers(
            load_servers(here), os.environ.get("WORLD_READER_DATABASE_URL"), cwd=here
        ),
    )

    replay: ReplayArchive | None = None
    replay_dir = here / REPLAY
    if (replay_dir / "manifest.json").is_file():
        replay = ReplayArchive.open(replay_dir)

    aliases: RouteAliasTable | None = None
    routes_path = here / "site_routes.json"
    if routes_path.is_file():
        raw_routes = json.loads(routes_path.read_text(encoding="utf-8"))
        aliases = parse_route_aliases(raw_routes, known_tools=known_tools)

    try:
        uvicorn.run(
            build_app(
                world,
                site_dir=site_dir,
                site_key=site_key,
                replay=replay,
                aliases=aliases,
            ),
            host="0.0.0.0",  # the world's own port, reached from inside the sandbox
            port=int(os.environ["PORT"]),
            log_level="warning",
        )
    finally:
        if replay is not None:
            replay.close()


if __name__ == "__main__":
    main()
