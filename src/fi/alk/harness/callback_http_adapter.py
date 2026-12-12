"""HTTP bridge embedded into hosted bundles for Python callable entrypoints.

The bundle producer serializes this module into the process command.  It uses only the standard
library plus the submitted agent's own optional ``fi.simulate`` dependency, so repositories with
either a canonical ``agent_callback(agent_input)`` or a generalized ``module:function`` /
``pkg.mod:Class.method`` entrypoint can run without modification.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import inspect
import json
import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

# Main thread only: with livekit installed this import registers plugins.
try:
    from fi.simulate import AgentInput
except Exception:  # noqa: BLE001 - generalized callable repos may not install fi.simulate
    AgentInput = None


_PROMPT_PARAMS = (
    "prompt",
    "message",
    "task",
    "query",
    "user_message",
    "instruction",
    "goal",
    "input",
    "text",
)
_MESSAGES_PARAMS = ("messages", "history", "conversation")
_THREAD_PARAMS = ("thread_id", "session_id", "conversation_id")
_PAYLOAD_PARAMS = ("payload", "request", "state", "data")


def _instantiate_class(cls: type, target: str) -> Any:
    try:
        return cls()
    except TypeError as exc:
        raise RuntimeError(
            f"callback entrypoint {target!r} requires constructor arguments for "
            f"{cls.__name__}.__init__ ({exc}); cannot auto-instantiate without arguments. "
            "If the repository provides a CLI entrypoint, use interface.kind='command' "
            "with runtime.command instead of kind='callable'"
        ) from exc


def _load_callback() -> Any:
    target = os.environ["ALK_CALLBACK_ENTRYPOINT"]
    module_name, separator, attribute = target.partition(":")
    if not separator or not module_name or not attribute:
        raise RuntimeError(f"invalid ALK_CALLBACK_ENTRYPOINT: {target!r}")
    try:
        obj: Any = importlib.import_module(module_name)
        parts = [part for part in attribute.split(".") if part]
        if not parts:
            raise RuntimeError(f"invalid ALK_CALLBACK_ENTRYPOINT: {target!r}")
        parent: Any = None
        for part in parts:
            parent = obj
            obj = getattr(obj, part)
        # Support pkg.mod:Class.method (unbound instance method) by instantiating Class().
        if inspect.isclass(parent) and inspect.isfunction(obj):
            params = list(inspect.signature(obj).parameters.values())
            if params and params[0].name == "self":
                instance = _instantiate_class(parent, target)
                obj = getattr(instance, parts[-1])
        elif inspect.isclass(obj):
            if any(
                "__call__" in cls.__dict__
                for cls in obj.__mro__
                if cls not in (type, object)
            ):
                obj = _instantiate_class(obj, target)
            else:
                instance = _instantiate_class(obj, target)
                bound = None
                for method_name in (
                    "run",
                    "arun",
                    "ainvoke",
                    "invoke",
                    "chat",
                    "respond",
                    "execute",
                    "process",
                    "handle",
                ):
                    candidate = getattr(instance, method_name, None)
                    if callable(candidate):
                        bound = candidate
                        break
                if bound is None:
                    methods = sorted(
                        m
                        for m in dir(instance)
                        if not m.startswith("_") and callable(getattr(instance, m, None))
                    )[:12]
                    raise RuntimeError(
                        f"callback entrypoint {target!r} is a class with no runnable method; "
                        f"specify module:Class.method (public methods: {', '.join(methods) or 'none'})"
                    )
                obj = bound
    except SystemExit as exc:
        raise RuntimeError(
            f"callback entrypoint {target!r} invoked sys.exit({exc.code!r}) "
            "(likely an argparse CLI); use interface.kind='command' with the CLI "
            "command instead of kind='callable'"
        ) from None
    if not callable(obj):
        raise RuntimeError(f"callback entrypoint is not callable: {target!r}")
    return obj


# Set by main(): the callback is loaded after the loop exists, and every coroutine runs
# on that one loop so loop-bound resources survive between turns.
CALLBACK: Any = None
LOOP: asyncio.AbstractEventLoop | None = None


def _extract_content_blocks(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        pieces: list[str] = []
        for item in value:
            if isinstance(item, str):
                pieces.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    pieces.append(item["text"])
                elif isinstance(item.get("content"), str):
                    pieces.append(item["content"])
        return "\n".join(piece for piece in pieces if piece)
    return str(value)


def _extract_messages_list(items: list[Any]) -> str:
    for item in reversed(items):
        if isinstance(item, dict):
            role = str(item.get("role") or "").lower()
            if role in {"assistant", "model", "ai"} and "content" in item:
                text = _extract_content_blocks(item["content"])
                if text:
                    return text
        elif hasattr(item, "content"):
            text = _extract_content_blocks(getattr(item, "content"))
            if text:
                return text
    if items:
        last = items[-1]
        if isinstance(last, dict) and "content" in last:
            return _extract_content_blocks(last["content"])
        return str(last)
    return ""


def _json_body(value: Any) -> dict[str, Any]:
    if value is None:
        return {"content": ""}
    if isinstance(value, str):
        return {"content": value}
    if hasattr(value, "model_dump"):
        body = value.model_dump(mode="json", exclude_none=True)
    elif isinstance(value, dict):
        body = dict(value)
        if "content" not in body:
            for key in (
                "output",
                "result",
                "response",
                "text",
                "answer",
                "final_result",
            ):
                if key in body and body[key] is not None:
                    body["content"] = _extract_content_blocks(body[key])
                    break
            else:
                body["content"] = json.dumps(body, default=str)
    elif isinstance(value, list):
        body = {"content": _extract_messages_list(value)}
    elif callable(getattr(value, "final_result", None)):
        final = value.final_result()
        body = {"content": "" if final is None else str(final)}
    else:
        for attr in ("content", "text", "output", "result"):
            candidate = getattr(value, attr, None)
            if isinstance(candidate, (str, list)):
                body = {"content": _extract_content_blocks(candidate)}
                break
        else:
            rendered = str(value)
            if rendered.startswith("<") and " object at 0x" in rendered and rendered.endswith(">"):
                raise RuntimeError(
                    f"callback returned an unexecuted Python object instance ({rendered}); "
                    "specify a runnable function or module:Class.method entrypoint"
                )
            body = {"content": rendered}
    if not isinstance(body, dict):
        raise TypeError("callback response must serialize to a JSON object")
    body.setdefault("content", "")
    return body


def _utterance_and_messages(
    payload: dict[str, Any],
) -> tuple[str, list[dict[str, Any]], str]:
    raw_messages = payload.get("messages")
    messages = (
        [item for item in raw_messages if isinstance(item, dict)]
        if isinstance(raw_messages, list)
        else []
    )
    new_message = payload.get("new_message")
    utterance = ""
    if isinstance(new_message, dict) and new_message.get("content") is not None:
        utterance = _extract_content_blocks(new_message.get("content"))
    if not utterance:
        for item in reversed(messages):
            if (
                str(item.get("role") or "").lower() == "user"
                and item.get("content") is not None
            ):
                utterance = _extract_content_blocks(item.get("content"))
                break
    if not messages and utterance:
        messages = [{"role": "user", "content": utterance}]
    thread_id = str(payload.get("thread_id") or "")
    return utterance, messages, thread_id


def _build_agent_input(payload: dict[str, Any]) -> Any:
    if AgentInput is not None:
        return AgentInput.model_validate(payload)
    utterance, messages, thread_id = _utterance_and_messages(payload)
    return SimpleNamespace(
        thread_id=thread_id,
        messages=messages,
        new_message=payload.get("new_message")
        or {"role": "user", "content": utterance},
        metadata=payload.get("metadata") or {},
    )


def _wants_agent_input(callback: Any, params: list[inspect.Parameter]) -> bool:
    for param in params:
        if param.name == "agent_input":
            return True
        annotation = param.annotation
        if annotation is not inspect.Parameter.empty:
            if AgentInput is not None and annotation is AgentInput:
                return True
            if "AgentInput" in str(annotation):
                return True
    name = getattr(callback, "__name__", "")
    positional = [
        p
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    return name == "agent_callback" and len(positional) == 1


def _call_with_introspection(callback: Any, payload: dict[str, Any]) -> Any:
    utterance, messages, thread_id = _utterance_and_messages(payload)
    try:
        sig = inspect.signature(callback)
    except (TypeError, ValueError):
        return callback(
            _build_agent_input(payload) if AgentInput is not None else utterance
        )

    params = list(sig.parameters.values())
    if not params:
        return callback()

    if _wants_agent_input(callback, params):
        return callback(_build_agent_input(payload))

    param_map = {p.name: p for p in params}
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)

    bound_kwargs: dict[str, Any] = {}
    matched = False
    for name in _PROMPT_PARAMS:
        if name in param_map:
            bound_kwargs[name] = utterance
            matched = True
            break
    for name in _MESSAGES_PARAMS:
        if name in param_map:
            bound_kwargs[name] = messages
            matched = True
            break
    for name in _THREAD_PARAMS:
        if name in param_map:
            bound_kwargs[name] = thread_id
            break
    if not matched:
        for name in _PAYLOAD_PARAMS:
            if name in param_map:
                bound_kwargs[name] = payload
                matched = True
                break

    if matched:
        pos_args: list[Any] = []
        kw_args: dict[str, Any] = {}
        for p in params:
            if p.name in bound_kwargs:
                if p.kind is inspect.Parameter.POSITIONAL_ONLY:
                    pos_args.append(bound_kwargs[p.name])
                else:
                    kw_args[p.name] = bound_kwargs[p.name]
        return callback(*pos_args, **kw_args)

    positional = [
        p
        for p in params
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    required_positional = [
        p for p in positional if p.default is inspect.Parameter.empty
    ]
    if not required_positional and has_var_kw:
        return callback(
            prompt=utterance,
            message=utterance,
            query=utterance,
            task=utterance,
            input=utterance,
            messages=messages,
            thread_id=thread_id,
        )
    if positional or has_var_pos:
        return callback(utterance)
    return callback()


async def _drain_async_gen(gen: Any) -> Any:
    last: Any = None
    async for item in gen:
        last = item
    return last


async def _invoke_in_loop(payload: dict[str, Any]) -> Any:
    result = _call_with_introspection(CALLBACK, payload)
    if inspect.isasyncgen(result):
        return await _drain_async_gen(result)
    if inspect.isawaitable(result):
        return await result
    if inspect.isgenerator(result):
        last: Any = None
        for item in result:
            last = item
        return last
    return result


async def _guarded(awaitable: Any) -> Any:
    # An exit in the callback must not stop the shared loop; answer it as an error.
    try:
        return await awaitable
    except (SystemExit, KeyboardInterrupt) as exc:
        raise RuntimeError(f"the callback raised {type(exc).__name__}") from exc


DEFAULT_TURN_TIMEOUT_SECONDS = 900.0


def _read_turn_timeout() -> float | None:
    raw = os.environ.get("ALK_CALLBACK_TURN_TIMEOUT_SECONDS")
    if raw is None:
        return DEFAULT_TURN_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        # A typo must not remove the limit: keep the default and say so.
        print(
            "callback_turn_timeout_invalid "
            f"value={raw!r} using={DEFAULT_TURN_TIMEOUT_SECONDS:g}",
            file=sys.stderr,
            flush=True,
        )
        return DEFAULT_TURN_TIMEOUT_SECONDS
    if math.isnan(value) or math.isinf(value) or value <= 0:
        return None
    return value


# Read once: the longest a request thread waits for one callback turn (None = no limit).
TURN_TIMEOUT_SECONDS: float | None = _read_turn_timeout()
HEALTH_LOOP_TIMEOUT_SECONDS = 2.0


async def _noop() -> None:
    return None


def _loop_responsive() -> bool:
    if LOOP is None:
        return True
    probe = _noop()
    try:
        future = asyncio.run_coroutine_threadsafe(probe, LOOP)
    except RuntimeError:
        probe.close()
        return False
    try:
        future.result(HEALTH_LOOP_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 - any failure means the loop cannot serve turns
        future.cancel()
        return False
    return True


def _run_on_loop(coro: Any) -> Any:
    if LOOP is None:
        coro.close()
        raise RuntimeError("the callback event loop is not running")
    future = asyncio.run_coroutine_threadsafe(coro, LOOP)
    try:
        return future.result(TURN_TIMEOUT_SECONDS)
    except concurrent.futures.TimeoutError:
        if future.done():
            # The callback itself raised a timeout; report it as its own error.
            raise
        future.cancel()
        raise RuntimeError(
            f"the callback did not finish within {TURN_TIMEOUT_SECONDS:g} seconds"
        ) from None


def _invoke(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        result = _call_with_introspection(CALLBACK, payload)
    except RuntimeError as exc:
        if "no running event loop" in str(exc).lower():
            return _json_body(_run_on_loop(_guarded(_invoke_in_loop(payload))))
        raise
    if inspect.isasyncgen(result):
        result = _run_on_loop(_guarded(_drain_async_gen(result)))
    elif inspect.isawaitable(result):
        result = _run_on_loop(_guarded(result))
    elif inspect.isgenerator(result):
        last: Any = None
        for item in result:
            last = item
        result = last
    return _json_body(result)


class Handler(BaseHTTPRequestHandler):
    def _respond(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path.rstrip("/") == "/health":
            if _loop_responsive():
                self._respond(200, {"status": "ok"})
            else:
                self._respond(503, {"status": "loop_unresponsive"})
        else:
            self._respond(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path.rstrip("/") != "/invoke":
            self._respond(404, {"error": "not_found"})
            return
        started = time.monotonic()
        status = 500
        error_type = "none"
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise TypeError("request body must be a JSON object")
            self._respond(200, _invoke(payload))
            status = 200
        except SystemExit as exc:
            error_type = "SystemExit"
            self._respond(
                500,
                {
                    "error": (
                        f"SystemExit: callback entrypoint invoked sys.exit({exc.code!r}) "
                        "(likely an argparse CLI); use interface.kind='command' with the "
                        "CLI command instead of kind='callable'"
                    ),
                    "content": "",
                },
            )
        except Exception as exc:  # noqa: BLE001 - target errors cross the HTTP seam
            error_type = type(exc).__name__
            self._respond(
                500,
                {"error": f"{type(exc).__name__}: {exc}", "content": ""},
            )
        finally:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            print(
                "callback_http_request "
                f"status={status} elapsed_ms={elapsed_ms} error_type={error_type}",
                file=sys.stderr,
                flush=True,
            )

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    global CALLBACK, LOOP
    port = int(os.environ.get("PORT", "8080"))
    loop = asyncio.new_event_loop()
    # Set before the callback import so it sees a current loop on the main thread.
    asyncio.set_event_loop(loop)
    try:
        LOOP = loop
        CALLBACK = _load_callback()
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        listener = threading.Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            loop.run_forever()
        finally:
            server.shutdown()
            listener.join()
            server.server_close()
    finally:
        loop.close()


if __name__ == "__main__":
    main()
