"""Zero-repo-edit ASGI launcher embedded into hosted bundles.

Some repositories expose their FastAPI/Starlette/ASGI app on a class instance attribute
(e.g. ``cua_agent.playground.server:PlaygroundServer`` where ``PlaygroundServer().app`` is the
ASGI app) or through a factory callable, which causes bare ``uvicorn pkg:Class`` to fail with
``TypeError: '...' object is not callable``.

This module uses only the Python standard library plus the repository's own ``uvicorn`` package
so Bundle V2 can launch ``module:app``, ``module:Class``, ``module:Class.app``, and
``module:create_app`` uniformly without modifying any submitted repository.
"""

from __future__ import annotations

import importlib
import inspect
import json
import os
import sys
from typing import Any

_APP_ATTR_CANDIDATES = ("app", "asgi_app", "fastapi_app", "starlette_app")
_MISSING = object()

_UVICORN_BOOL_FLAGS = frozenset(
    {
        "--factory",
        "--reload",
        "--proxy-headers",
        "--no-proxy-headers",
        "--access-log",
        "--no-access-log",
        "--use-colors",
        "--no-use-colors",
        "--server-header",
        "--no-server-header",
        "--date-header",
        "--no-date-header",
        "--h11-max-incomplete-event-size",
    }
)


def _asgi_args() -> list[str]:
    raw = os.environ.get("ALK_ASGI_ARGS", "").strip()
    if not raw:
        return []
    parsed = json.loads(raw)
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise RuntimeError("ALK_ASGI_ARGS must be a JSON list of strings")
    return parsed


def _resolve_port(raw: str | None) -> int:
    if raw is None or raw.strip() in {"", "$PORT", "${PORT}"}:
        env_port = os.environ.get("PORT", "").strip()
        return int(env_port) if env_port else 8000
    return int(raw.strip())


def parse_uvicorn_args(args: list[str]) -> tuple[dict[str, Any], bool, list[str]]:
    """Translate uvicorn CLI arguments into ``uvicorn.run(...)`` kwargs, factory flag, and app dirs."""

    kwargs: dict[str, Any] = {}
    factory = False
    app_dirs: list[str] = []
    explicit_port: str | None = None

    index = 0
    while index < len(args):
        token = args[index]
        index += 1
        if not token.startswith("-"):
            continue
        flag, has_eq, value = token.partition("=")

        def _take_value() -> str:
            nonlocal index
            if has_eq:
                return value
            if index < len(args):
                taken = args[index]
                index += 1
                return taken
            return ""

        if flag == "--factory":
            factory = True
        elif flag == "--host":
            host = _take_value()
            if host:
                kwargs["host"] = host
        elif flag == "--port":
            explicit_port = _take_value()
        elif flag == "--app-dir":
            app_dir = _take_value()
            if app_dir:
                app_dirs.append(app_dir)
        elif flag == "--root-path":
            kwargs["root_path"] = _take_value()
        elif flag == "--log-level":
            level = _take_value()
            if level:
                kwargs["log_level"] = level
        elif flag == "--proxy-headers":
            kwargs["proxy_headers"] = True
        elif flag == "--no-proxy-headers":
            kwargs["proxy_headers"] = False
        elif flag == "--access-log":
            kwargs["access_log"] = True
        elif flag == "--no-access-log":
            kwargs["access_log"] = False
        elif flag == "--forwarded-allow-ips":
            kwargs["forwarded_allow_ips"] = _take_value()
        elif flag == "--timeout-keep-alive":
            raw_val = _take_value()
            if raw_val:
                kwargs["timeout_keep_alive"] = int(raw_val)
        elif flag == "--limit-concurrency":
            raw_val = _take_value()
            if raw_val:
                kwargs["limit_concurrency"] = int(raw_val)
        elif flag == "--ws":
            ws_val = _take_value()
            if ws_val:
                kwargs["ws"] = ws_val
        elif flag == "--http":
            http_val = _take_value()
            if http_val:
                kwargs["http"] = http_val
        elif flag == "--loop":
            loop_val = _take_value()
            if loop_val:
                kwargs["loop"] = loop_val
        elif flag in {"--reload", "--workers"}:
            # Running an already-resolved ASGI object does not support reload/multi-worker mode.
            if flag == "--workers" and not has_eq and index < len(args) and not args[index].startswith("-"):
                index += 1
        elif flag in _UVICORN_BOOL_FLAGS:
            continue
        else:
            # Skip unknown value-taking flags cleanly without failing startup.
            if not has_eq and index < len(args) and not args[index].startswith("-"):
                index += 1

    kwargs.setdefault("host", os.environ.get("HOST", "0.0.0.0"))
    kwargs["port"] = _resolve_port(explicit_port)
    return kwargs, factory, app_dirs


def _instantiate(cls: type, target: str) -> Any:
    try:
        return cls()
    except TypeError as exc:
        raise RuntimeError(
            f"ASGI target {target!r} requires constructor arguments for "
            f"{cls.__name__}.__init__ ({exc}); cannot auto-instantiate without arguments"
        ) from exc


def _is_asgi_callable(obj: Any) -> bool:
    if not callable(obj) or inspect.isclass(obj):
        return False
    call_target = obj if inspect.isfunction(obj) or inspect.ismethod(obj) else getattr(obj, "__call__", obj)
    try:
        sig = inspect.signature(call_target)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    names = [p.name for p in positional]
    if len(names) >= 3 and names[:3] == ["scope", "receive", "send"]:
        return True
    if inspect.iscoroutinefunction(call_target) and len(positional) >= 3:
        return True
    return False


def _is_zero_arg_factory(obj: Any) -> bool:
    if not callable(obj) or inspect.isclass(obj) or _is_asgi_callable(obj):
        return False
    call_target = obj if inspect.isfunction(obj) or inspect.ismethod(obj) else getattr(obj, "__call__", obj)
    if inspect.iscoroutinefunction(call_target):
        return False
    try:
        sig = inspect.signature(call_target)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    has_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
    if has_varargs:
        return False
    required = [
        p
        for p in params
        if p.default is inspect.Parameter.empty
        and p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]
    return len(required) == 0


def _unwrap_app_attribute(instance: Any) -> Any | None:
    for attr in _APP_ATTR_CANDIDATES:
        candidate = getattr(instance, attr, None)
        if callable(candidate):
            return candidate
    return None


def resolve_asgi_app(target: str, *, factory: bool = False) -> Any:
    """Resolve ``module:attr[.subattr]`` into a callable ASGI application."""

    module_name, separator, attr_path = target.partition(":")
    if not separator or not module_name or not attr_path:
        raise RuntimeError(f"invalid ALK_ASGI_TARGET: {target!r}")
    parts = [part for part in attr_path.split(".") if part]
    if not parts:
        raise RuntimeError(f"invalid ALK_ASGI_TARGET: {target!r}")

    obj: Any = importlib.import_module(module_name)
    for part in parts:
        if inspect.isclass(obj):
            static_attr = inspect.getattr_static(obj, part, _MISSING)
            if isinstance(static_attr, (classmethod, staticmethod)):
                obj = getattr(obj, part)
            else:
                instance = _instantiate(obj, target)
                obj = getattr(instance, part)
        else:
            obj = getattr(obj, part)

    if inspect.isclass(obj):
        instance = _instantiate(obj, target)
        if _is_asgi_callable(instance):
            obj = instance
        else:
            unwrapped = _unwrap_app_attribute(instance)
            if unwrapped is not None:
                obj = unwrapped
            elif callable(instance):
                obj = instance
            else:
                attrs = sorted(
                    name for name in dir(instance) if not name.startswith("_")
                )[:12]
                raise RuntimeError(
                    f"ASGI target {target!r} instantiated {type(instance).__name__}, "
                    "which is neither callable nor exposes a callable .app/.asgi_app/.fastapi_app "
                    f"(public attributes: {', '.join(attrs) or 'none'})"
                )

    if factory or _is_zero_arg_factory(obj):
        produced = obj()
        if callable(produced):
            obj = produced
        else:
            unwrapped = _unwrap_app_attribute(produced)
            if unwrapped is not None:
                obj = unwrapped
            else:
                raise RuntimeError(
                    f"ASGI factory {target!r} returned non-callable {type(produced).__name__}"
                )

    if not callable(obj):
        raise RuntimeError(
            f"resolved ASGI target {target!r} is not callable (got {type(obj).__name__})"
        )
    return obj


def main() -> None:
    target = os.environ.get("ALK_ASGI_TARGET", "").strip()
    if not target:
        raise RuntimeError("ALK_ASGI_TARGET must be set")
    kwargs, factory, app_dirs = parse_uvicorn_args(_asgi_args())
    if "" not in sys.path:
        sys.path.insert(0, "")
    for app_dir in reversed(app_dirs):
        resolved_dir = os.path.abspath(app_dir)
        if resolved_dir not in sys.path:
            sys.path.insert(0, resolved_dir)
    app = resolve_asgi_app(target, factory=factory)
    import uvicorn

    uvicorn.run(app, **kwargs)


if __name__ == "__main__":
    main()
