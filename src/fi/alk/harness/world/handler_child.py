"""The child process environment-authored Python runs in (see `handler_host`).

It is started with `python -I -c <this file's source>`, so it imports nothing from disk beyond
the standard library: in a sandbox the paths that hold the builder's files are not visible to it.
It runs a handler with a `db`, or setup and checks with a restricted `world`; every operation is a
request to the parent. Messages are JSON lines in both directions, with the codec below; the parent
never unpickles anything this process sends.

The codec is also what the parent imports, so both sides encode values the same way.

The same program runs an agent's sealed handlers (`fi.alk.harness.handler_child`), started with the agent's own
interpreter: then it is given a socket's descriptor as its argument and the agent's import paths on stdin, talks over
that socket, and stands in for `fi.alk.harness.world.runtime`, which the sealed handlers import and which the agent's
interpreter does not have.

A LiveKit agent's tools are methods of its `Agent` subclass that LiveKit calls during a live call, with `self` a running
agent and a `RunContext`. An episode has no live call, so a sealed handler gets stand-ins (`_Episode`, `_RunContext`):
constructing the tool-owning class gives one instance per episode, its constructor's userdata parameter filled; a
context parameter gets `.userdata` (the agent's declared userdata type, built with no arguments or by a zero-argument
function of its module returning one), `.session` (`.userdata`, no-op `say()` and `generate_reply()`),
`.speech_handle` (never interrupted) and a no-op `disallow_interruptions()`. The instance's attributes and the userdata
ride in the world's session between calls, so they persist within an episode, start fresh in the next and go back with
the world's checkpoints. Nothing else of a live call exists here (audio, the room, the job context, a running session
or workflow task): a tool that reaches for it fails the call as `OfflineUnsupported`, the world's failure, never the
model's.
"""

from __future__ import annotations

import base64
import builtins
import contextlib
import contextvars
import datetime
import decimal
import functools
import inspect
import json
import os
import random
import re
import signal
import socket
import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

if __package__:
    from ..world_door import (
        AGENT,
        is_committed,
        is_pre_run,
        is_read,
        logged_as,
        named_alike,
        row_arguments,
        same_write,
    )

# A value JSON cannot carry is tagged with its type, so a Decimal or a timestamp a store returns
# comes back as the same type and a check comparing it sees what it would have in process.
_TAGS = (
    "$bytes",
    "$decimal",
    "$datetime",
    "$date",
    "$time",
    "$uuid",
    "$tuple",
    "$dict",
)
_PROTOCOL_IN = sys.stdin
_PROTOCOL_OUT = sys.stdout
# The most one message to the parent may hold, when the parent says (an agent's child): a longer one is refused here, so
# the two ends stay in step. None: no bound of this side's.
_MOST_BYTES = None


def encode(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, decimal.Decimal):
        return {"$decimal": str(value)}
    if isinstance(value, datetime.datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, datetime.date):
        return {"$date": value.isoformat()}
    if isinstance(value, datetime.time):
        return {"$time": value.isoformat()}
    if isinstance(value, uuid.UUID):
        return {"$uuid": str(value)}
    if isinstance(value, tuple):
        return {"$tuple": [encode(item) for item in value]}
    if isinstance(value, (list, set, frozenset)):
        return [encode(item) for item in value]
    if isinstance(value, dict):
        encoded = {str(key): encode(item) for key, item in value.items()}
        # A record that happens to look like a tag stays a record.
        return (
            {"$dict": encoded}
            if len(encoded) == 1 and next(iter(encoded)) in _TAGS
            else encoded
        )
    return str(value)


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if len(value) == 1:
        tag, inner = next(iter(value.items()))
        if tag == "$bytes":
            return base64.b64decode(inner)
        if tag == "$decimal":
            return decimal.Decimal(inner)
        if tag == "$datetime":
            return datetime.datetime.fromisoformat(inner)
        if tag == "$date":
            return datetime.date.fromisoformat(inner)
        if tag == "$time":
            return datetime.time.fromisoformat(inner)
        if tag == "$uuid":
            return uuid.UUID(inner)
        if tag == "$tuple":
            return tuple(decode(item) for item in inner)
        if tag == "$dict":
            return {key: decode(item) for key, item in inner.items()}
    return {key: decode(item) for key, item in value.items()}


class MessageTooLarge(Exception):
    """A message over the parent's limit, never sent. Not named like an error a refusal signature could claim."""


def _send(message: dict[str, Any]) -> None:
    line = json.dumps(message) + "\n"
    if _MOST_BYTES is not None and len(line) > _MOST_BYTES:
        raise MessageTooLarge(f"a message of {len(line)} bytes is over the handler message limit of {_MOST_BYTES}")
    _PROTOCOL_OUT.write(line)
    _PROTOCOL_OUT.flush()


def _receive() -> dict[str, Any] | None:
    line = _PROTOCOL_IN.readline()
    return json.loads(line) if line else None


class _ParentClosed(BaseException):
    """Raised internally when the parent process closes the child protocol stream."""


class AuthoredExit(Exception):
    """Raised when authored handler code invokes SystemExit, KeyboardInterrupt, or GeneratorExit."""


AUTHORED_EXCEPTIONS = (Exception, SystemExit, KeyboardInterrupt, GeneratorExit)
BLOCKED_AUTHORED_IMPORTS = ("fi.alk.harness",)
HANDLER_ALLOWED_IMPORTS = ("fi.alk.harness.world",)


def _matches_module_prefix(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in prefixes)


def _is_blocked_module(
    module: str,
    *,
    blocked: tuple[str, ...],
    allowed: tuple[str, ...],
) -> bool:
    return _matches_module_prefix(module, blocked) and not _matches_module_prefix(
        module, allowed
    )


def _blocked_import_target(
    name: str,
    globals_dict: Any,
    fromlist: Any,
    level: int,
    *,
    blocked: tuple[str, ...],
    allowed: tuple[str, ...],
) -> str | None:
    if not isinstance(name, str):
        return None
    base = name
    if isinstance(level, int) and level > 0 and isinstance(globals_dict, Mapping):
        package = str(globals_dict.get("__package__") or "")
        if package:
            parts = package.split(".")
            prefix_parts = parts[: len(parts) - (level - 1)] if level <= len(parts) else []
            base = ".".join([*prefix_parts, *([name] if name else [])])
    items: list[str] = []
    if fromlist and not isinstance(fromlist, (str, bytes)):
        try:
            items = [item for item in fromlist if isinstance(item, str) and item != "*"]
        except TypeError:
            items = []
    if base and _is_blocked_module(base, blocked=blocked, allowed=allowed):
        if "__main__" in items:
            return f"{base}.__main__"
        return base
    for item in items:
        candidate = f"{base}.{item}" if base else item
        if _is_blocked_module(candidate, blocked=blocked, allowed=allowed):
            return candidate
    return None


def guarded_builtins(
    *,
    blocked: tuple[str, ...] = BLOCKED_AUTHORED_IMPORTS,
    allowed: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Builtins dict for authored code with an import hook blocking forbidden modules."""
    real_import = builtins.__import__

    def _guarded_import(
        name: str,
        globals: Any = None,
        locals: Any = None,
        fromlist: Any = (),
        level: int = 0,
    ) -> Any:
        target = _blocked_import_target(
            name, globals, fromlist, level, blocked=blocked, allowed=allowed
        )
        if target is not None:
            raise ImportError(
                f"importing {target!r} is not allowed in authored code",
                name=target,
            )
        return real_import(name, globals, locals, fromlist, level)

    return {**builtins.__dict__, "__import__": _guarded_import}


@contextlib.contextmanager
def track_interrupt() -> Iterator[Callable[[], bool]]:
    """Distinguish a real process SIGINT from authored code raising KeyboardInterrupt."""
    interrupted = False
    if threading.current_thread() is not threading.main_thread():
        yield lambda: False
        return
    try:
        previous = signal.getsignal(signal.SIGINT)
    except (ValueError, OSError):
        yield lambda: False
        return
    if not callable(previous):
        yield lambda: False
        return

    def _on_sigint(signum: int, frame: Any) -> Any:
        nonlocal interrupted
        interrupted = True
        return previous(signum, frame)

    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except (ValueError, OSError):
        yield lambda: False
        return
    try:
        yield lambda: interrupted
    finally:
        try:
            signal.signal(signal.SIGINT, previous)
        except (ValueError, OSError):
            pass


def should_propagate_authored_exception(
    exc: BaseException, *, interrupted: bool
) -> bool:
    """True when an exception reflects real interpreter shutdown rather than authored code."""
    return sys.is_finalizing() or (isinstance(exc, KeyboardInterrupt) and interrupted)


def _wrap_authored_exit(exc: BaseException) -> AuthoredExit:
    kind = type(type(exc).__name__, (AuthoredExit,), {})
    return kind(str(exc))


def _format_authored_failure(
    failed: BaseException, *, kind: str, name: str, phase: str
) -> str:
    is_check = kind in {"check", "world-check"}
    if isinstance(failed, SystemExit):
        code = "" if failed.code is None else f" {str(failed.code)[:200]}"
        if is_check:
            return f"check called exit (SystemExit{code}) - treated as a failed check"
        return f"{name} called exit (SystemExit{code}) - treated as failed"
    if isinstance(failed, (KeyboardInterrupt, GeneratorExit)):
        detail = str(failed)[:200]
        suffix = f": {detail}" if detail else ""
        if is_check:
            return f"the check raised {type(failed).__name__}{suffix}"
        return f"{name} raised {type(failed).__name__}{suffix}"
    if phase == "compile":
        return (
            f"the check would not compile: {failed}"
            if is_check
            else f"{name} would not compile: {failed}"
        )
    return (
        f"the check raised {type(failed).__name__}: {str(failed)[:200]}"
        if is_check
        else f"{name} raised {type(failed).__name__}: {failed}"
    )


class ToolError(Exception):
    """A refusal. The parent rebuilds the world's own ToolError from it, category included."""

    def __init__(self, message: str, category: str | None = None) -> None:
        # Read as the world's own ToolError reads, category first, wherever it is raised.
        super().__init__(f"{category}: {message}" if category else message)
        self.message = message
        self.category = category


def settled(value: Any) -> Any:
    """The value, with a coroutine run to completion first.

    A tool the agent wrote may well be async: every framework-decorated tool is. Handlers here
    are synchronous, and the build stage is itself inside a running event loop, so ``asyncio.run``
    cannot be called directly. Running it on a worker thread gives it a loop of its own and keeps
    the handler contract unchanged.
    """
    import asyncio
    import inspect

    if not inspect.isawaitable(value):
        return value
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, value).result()


_ARGUMENTS_PARAMETER = {"args", "arguments", "params", "payload", "body", "data", "request", "input", "kwargs_dict"}


def call_agent_tool(fn: Any, args: Mapping[str, Any], db: Any, *, state: bool = False) -> Any:
    """Call one of the agent's own tool functions the way its signature expects: keywords, or a route-style
    ``(db, args)``, or the arguments dict alone. A framework's tool object is called the way its framework calls it.

    Arguments the function, or its framework's schema, will not take are the caller's mistake, refused as
    `invalid_input` before the tool runs; whatever the tool's own body raises is its own outcome."""
    import inspect

    arguments = dict(args)
    # A handler naming the tool's own `invoke` (a factory-built toolkit tool) means the tool.
    owner = getattr(fn, "__self__", None)
    if getattr(fn, "__name__", "") in {"invoke", "ainvoke"} and hasattr(owner, "args_schema"):
        fn = owner
    # A LangChain tool is an object run through its own invoke, which checks the arguments against its schema;
    # one written async-only has no sync path, so its coroutine is settled by the handler.
    if callable(getattr(fn, "invoke", None)) and hasattr(fn, "args_schema"):
        # The check invoke makes first, made here, so its rejection is told apart from the body's own errors.
        schema = getattr(fn, "args_schema", None)
        check = getattr(schema, "model_validate", None) or getattr(schema, "parse_obj", None)
        if callable(check):
            try:
                check(arguments)
            except Exception as rejected:  # noqa: BLE001 - only the schema's own rejection is the caller's mistake
                if not any(base.__name__ == "ValidationError" for base in type(rejected).__mro__):
                    raise  # a validator that is itself broken is the tool falling over
                raise ToolError(f"the arguments do not fit the tool: {rejected}", category="invalid_input") from None
        if getattr(fn, "func", None) is None and getattr(fn, "coroutine", None) is not None:
            return fn.ainvoke(arguments)
        return fn.invoke(arguments)
    # An object that cannot be called but carries the function it wraps (ADK's FunctionTool).
    if not callable(fn) and callable(getattr(fn, "func", None)):
        fn = fn.func
    episode = _EPISODE.get() or _Episode("", {})
    registered = getattr(getattr(fn, "__self__", None), "tools", None)
    if not _is_livekit_tool(fn) and isinstance(registered, (list, tuple)):
        # A method that builds a tool (`build_order_tool(items)`) is bound in place of the tool its agent registered.
        fn = next((one for one in registered if _is_livekit_tool(one) and _tool_name(one) == episode.tool), fn)
    if _is_livekit_tool(fn):
        return _bound_call(fn, **_with_context(fn, arguments, episode))
    if state:
        return _bound_call(fn, db.state, **arguments)
    try:
        # As the function was written, past its decorators: what its arguments are called, and how it takes them.
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return _bound_call(fn, **arguments)
    if "tool_context" in signature.parameters and "tool_context" not in arguments:
        # ADK hands its ToolContext to a parameter of that name; its state is the world's session. A minimal stand-in:
        # it has `.state` and nothing else of ADK's ToolContext.
        arguments["tool_context"] = SimpleNamespace(state=db.session)
    try:
        signature.bind(**arguments)
    except TypeError:
        positional = [
            one
            for one in signature.parameters.values()
            if one.kind in (one.POSITIONAL_ONLY, one.POSITIONAL_OR_KEYWORD) and one.name not in ("self", "cls")
        ]
        if len(positional) == 2 and positional[1].name in _ARGUMENTS_PARAMETER:
            # The store's own connection when it has one, which is what such a function was written against.
            return fn(getattr(getattr(db, "store", None), "connection", db), arguments)
        if len(positional) == 1 and positional[0].name in _ARGUMENTS_PARAMETER:
            return fn(arguments)
        # A decorator may take less than the function it wraps (it fills `user` itself): what is called decides.
    return _bound_call(fn, **arguments)


def _bound_call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """`fn` called once with these, refused as `invalid_input` when the callable itself (not the function its decorator
    wraps) will not take them. A TypeError from inside its body is its own."""
    import inspect

    try:
        signature = inspect.signature(fn, follow_wrapped=False)
    except (TypeError, ValueError):
        signature = None
    if signature is not None:
        try:
            signature.bind(*args, **kwargs)
        except TypeError as unbound:
            raise ToolError(f"the arguments do not fit the tool: {unbound}", category="invalid_input") from None
        return fn(*args, **kwargs)
    try:
        return fn(*args, **kwargs)
    except TypeError as unbound:
        # shortcut: with no signature to read, a TypeError raised before any frame of the callable's ran is taken as
        # its arguments not binding; a C callable's own TypeError reads the same, upgrade if one is ever a tool.
        if unbound.__traceback__ is not None and unbound.__traceback__.tb_next is None:
            raise ToolError(f"the arguments do not fit the tool: {unbound}", category="invalid_input") from None
        raise


# -- a LiveKit agent's tools without a live call (see the module's docstring) ----------------------------------------

# Where the episode's framework objects ride in the world's session: pickled here, carried by the parent as bytes.
_AGENT_KEY = "__alk_agent_episode__"
_UNSET = object()


class OfflineUnsupported(Exception):
    """A tool reached for what only a live call has. The world's failure, never the model's; named without `Error` so
    no refusal signature can claim it (`runtime._is_refusal`)."""


@functools.lru_cache(maxsize=4096)
def _compile_source(source: str, filename: str) -> Any:
    return compile(source, filename, "exec")


@functools.lru_cache(maxsize=4096)
def _source_takes_reference(source: str, entry: str) -> bool:
    import ast

    try:
        body = ast.parse(source).body
    except SyntaxError:
        return False
    for node in body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == entry
        ):
            return len(node.args.args) >= 3
    return False


def run_handler(source: str, name: str, args: Any, db: Any, *, refusal: type[Exception] = ToolError) -> Any:
    """`handle(args, db)` of a handler's source, with `refusal` its `ToolError`. A class whose LiveKit tools it calls is
    constructed once per episode (`_Episode`), which the world's session carries from call to call."""
    import pickle

    namespace: dict[str, Any] = {
        "__builtins__": guarded_builtins(allowed=HANDLER_ALLOWED_IMPORTS),
        "ToolError": refusal,
        "json": json,
    }
    with track_interrupt() as interrupted:
        try:
            exec(_compile_source(source, f"<handler:{name}>"), namespace)  # noqa: S102 - running it is what this is for
        except (SystemExit, KeyboardInterrupt, GeneratorExit) as exc:
            if should_propagate_authored_exception(exc, interrupted=interrupted()):
                raise
            raise _wrap_authored_exit(exc) from exc
    handle = namespace.get("handle")
    if not callable(handle):
        # The same error the world raises in process, so the outcome reads the same.
        raise RuntimeError("handler defines no handle(args, db)")  # noqa: TRY004
    held = db.session.get(_AGENT_KEY)
    episode = _Episode(name, pickle.loads(held) if isinstance(held, bytes) else {})  # noqa: S301 - our own
    for key, value in list(namespace.items()):
        if isinstance(value, type) and any(_is_livekit_tool(one) for kind in value.__mro__ for one in vars(kind).values()):
            namespace[key] = _Constructed(value, episode)
    current = _EPISODE.set(episode)
    closed = False
    try:
        with track_interrupt() as interrupted:
            try:
                return handle(args, db)
            except (SystemExit, KeyboardInterrupt, GeneratorExit) as exc:
                if should_propagate_authored_exception(exc, interrupted=interrupted()):
                    raise
                raise _wrap_authored_exit(exc) from exc
    except _ParentClosed:
        closed = True
        raise
    finally:
        _EPISODE.reset(current)
        if episode.used and not closed:
            db.session[_AGENT_KEY] = episode.dump()


class _Episode:
    """What a LiveKit session keeps for its agent between tool calls: the userdata, and each tool-owning instance's
    attributes (those that pickle; the rest are as its constructor makes them)."""

    def __init__(self, tool: str, held: Mapping[str, Any]) -> None:
        self.tool = tool
        self.userdata = held.get("userdata", _UNSET)
        self.attributes: dict[str, dict[str, Any]] = dict(held.get("attributes") or {})
        # Each class a factory built this episode, with what its constructor was given (`agent_instance`).
        self.made: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = dict(held.get("made") or {})
        self.instances: dict[str, Any] = {}
        # The userdata type the constructed classes' tools declare, for a context annotated without one.
        self.kind: type | None = None
        self.used = bool(held)

    def build(self, kind: type, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        key = _key(kind)
        if key not in self.instances:
            self.kind = self.kind or _userdata_type(kind)
            instance = kind(*args, **self._constructor_arguments(kind, args, kwargs))
            instance.__dict__.update(self.attributes.get(key, {}))
            self.instances[key], self.used = instance, True
            if (args or kwargs) and _pickles((args, kwargs)):
                self.made[key] = (args, kwargs)
        return self.instances[key]

    def _constructor_arguments(self, kind: type, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        """The handler's arguments, with a userdata parameter it left out filled: LiveKit agents are built in the
        session's entrypoint, from what it holds."""
        try:
            signature = inspect.signature(kind)
            given = signature.bind_partial(*args, **kwargs).arguments
        except (TypeError, ValueError):
            return kwargs
        userdata = self.kind
        filled = dict(kwargs)
        left = []
        for one in signature.parameters.values():
            if one.name in given or one.default is not one.empty or one.kind in (one.VAR_POSITIONAL, one.VAR_KEYWORD):
                continue
            if one.name == "userdata" or (userdata is not None and _resolved(one.annotation, kind.__init__) is userdata):
                filled[one.name] = self.userdata_of(userdata)
            else:
                left.append(one.name)
        if left:
            raise OfflineUnsupported(
                f"{kind.__name__} cannot be constructed without a live call: it needs {', '.join(left)}, which the "
                "binding does not give and no userdata provides"
            )
        return filled

    def userdata_of(self, kind: type | None) -> Any:
        if self.userdata is _UNSET:
            built = _new_userdata(kind)
            if isinstance(built, _Offline):
                return built  # nothing to keep: every use of it fails
            self.userdata, self.used = built, True
        return self.userdata

    def dump(self) -> bytes:
        import pickle

        attributes = dict(self.attributes)
        for key, instance in self.instances.items():
            attributes[key] = {name: value for name, value in vars(instance).items() if _pickles(value)}
        held: dict[str, Any] = {"attributes": attributes, "made": self.made}
        if self.userdata is not _UNSET:
            held["userdata"] = self.userdata
        try:
            return pickle.dumps(held)
        except Exception as exc:  # noqa: BLE001 - whatever the agent's userdata holds
            raise OfflineUnsupported(
                f"the agent's userdata ({type(self.userdata).__name__}) cannot be kept between calls: {exc}"
            ) from None


# The episode of the handler running now on this thread (`run_handler`); None outside one.
_EPISODE: contextvars.ContextVar[_Episode | None] = contextvars.ContextVar("alk_episode", default=None)


def _key(kind: type) -> str:
    return f"{kind.__module__}.{kind.__qualname__}"


def agent_instance(kind: Any, factory: Any) -> Any:
    """The object a construct handler calls a tool on, from the builder's factory: the steps the agent's entrypoint takes
    before its session starts, returning the agent, or the agent and the userdata its session is given. The steps run
    once per episode: a later call builds the class again from the arguments its constructor was given then (they ride
    in the world's session), so a session the factory opened with the agent's tools service is opened once. Arguments
    that do not pickle cannot ride: the factory then runs again on each call."""
    episode = _EPISODE.get()
    if isinstance(kind, _Constructed) and episode is not None and (held := episode.made.get(_key(kind._kind))):
        return episode.build(kind._kind, *held)
    built = settled(factory())
    if isinstance(built, tuple) and len(built) == 2:
        built, userdata = built
        if episode is not None:
            episode.userdata, episode.used = userdata, True
    return built


class _Constructed:
    """A tool-owning class as a sealed handler names it: calling it gives the episode's instance."""

    def __init__(self, kind: type, episode: _Episode) -> None:
        self._kind, self._episode = kind, episode

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._episode.build(self._kind, args, kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._kind, name)


class _Offline:
    """Something of a live call's: reading what is not stood in for fails the call as ours."""

    def __init__(self, what: str, why: str = "needs a live call, which an RL episode does not have") -> None:
        self._what, self._why = what, why

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        raise OfflineUnsupported(f"{self._what}.{name} {self._why}")


class _SpeechHandle(_Offline):
    interrupted = False
    allow_interruptions = False

    def done(self) -> bool:
        return True

    async def wait_for_playout(self) -> None:
        return None


class _Session(_Offline):
    def __init__(self, userdata: Any) -> None:
        super().__init__("session")
        self.userdata = userdata

    def say(self, *_args: Any, **_kwargs: Any) -> _SpeechHandle:
        return _SpeechHandle("session.say()")

    def generate_reply(self, *_args: Any, **_kwargs: Any) -> _SpeechHandle:
        return _SpeechHandle("session.generate_reply()")


class _RunContext(_Offline):
    def __init__(self, userdata: Any) -> None:
        super().__init__("ctx")
        self.session = _Session(userdata)
        self.speech_handle = _SpeechHandle("ctx.speech_handle")

    @property
    def userdata(self) -> Any:
        return self.session.userdata

    def disallow_interruptions(self) -> None:
        return None

    async def wait_for_playout(self) -> None:
        return None


def _is_livekit_tool(value: Any) -> bool:
    return hasattr(value, "__livekit_tool_info") or hasattr(value, "__livekit_raw_tool_info")


def _tool_name(tool: Any) -> str | None:
    info = getattr(tool, "info", None) or getattr(tool, "__livekit_tool_info", None) or getattr(tool, "__livekit_raw_tool_info", None)
    return getattr(info, "name", None)


def _resolved(annotation: Any, owner: Any) -> Any:
    """An annotation as its module reads it: a string one (`from __future__ import annotations`) evaluated there."""
    if not isinstance(annotation, str):
        return annotation
    try:
        return eval(annotation, getattr(inspect.unwrap(owner), "__globals__", {}))  # noqa: S307 - the agent's own
    except Exception:  # noqa: BLE001 - a name its module imports only for type checking
        return None


def _is_context(annotation: Any) -> bool:
    shown = annotation if isinstance(annotation, str) else getattr(annotation, "__name__", None) or repr(annotation)
    return "RunContext" in shown


def _context_userdata(annotation: Any, owner: Any) -> type | None:
    """`Userdata` of a `RunContext[Userdata]` annotation."""
    import typing

    if not _is_context(annotation):
        return None
    found = typing.get_args(_resolved(annotation, owner))
    return found[0] if found and isinstance(found[0], type) else None


def _userdata_type(kind: type) -> type | None:
    """The userdata type the class's tools declare on their context."""
    for owner in kind.__mro__:
        for one in vars(owner).values():
            if not _is_livekit_tool(one):
                continue
            function = inspect.unwrap(one)
            try:
                parameters = inspect.signature(function).parameters.values()
            except (TypeError, ValueError):
                continue
            for parameter in parameters:
                if (found := _context_userdata(parameter.annotation, function)) is not None:
                    return found
    return None


def _new_userdata(kind: type | None) -> Any:
    """A fresh userdata: of no declared type a bag the tools fill; else the type built with no arguments, or by a
    zero-argument function of its module that returns one."""

    if kind is None:
        return SimpleNamespace()
    try:
        return kind()
    except TypeError:
        pass
    module = sys.modules.get(kind.__module__)
    for value in vars(module).values() if module is not None else ():
        if not inspect.isfunction(value) or value.__module__ != kind.__module__:
            continue
        signature = inspect.signature(value)
        required = [one for one in signature.parameters.values() if one.default is one.empty]
        if not required and _resolved(signature.return_annotation, value) is kind:
            return settled(value())
    return _Offline(
        "ctx.userdata",
        f"is unavailable: the agent's userdata {kind.__name__} needs arguments to be built, and its module has no "
        "zero-argument function returning one",
    )


def _with_context(tool: Any, arguments: dict[str, Any], episode: _Episode) -> dict[str, Any]:
    """The arguments as LiveKit passes them: a raw-schema tool's under `raw_arguments`, and a context stand-in for its
    `RunContext` parameter."""
    raw = hasattr(tool, "__livekit_raw_tool_info")
    try:
        parameters = [one for one in inspect.signature(tool).parameters.values() if one.name not in ("self", "cls")]
    except (TypeError, ValueError):
        return {"raw_arguments": arguments} if raw else arguments
    contexts = [one for one in parameters if one.name not in arguments and (_is_context(one.annotation) or one.name in ("ctx", "context"))]
    arguments = {"raw_arguments": arguments} if raw else _validated(tool, arguments, [one for one in parameters if one not in contexts])
    for one in contexts:
        kind = _context_userdata(one.annotation, tool) or episode.kind
        arguments[one.name] = _RunContext(episode.userdata_of(kind))
    return arguments


def _validated(tool: Any, arguments: dict[str, Any], parameters: list[inspect.Parameter]) -> dict[str, Any]:
    """The arguments checked and coerced against the tool's signature as LiveKit does before a call (a pydantic model of
    its parameters): one that does not fit is the caller's mistake, refused as `invalid_input`. Names the signature does
    not have are left for `_bound_call` to refuse."""
    import typing

    try:
        import pydantic

        hints = typing.get_type_hints(inspect.unwrap(tool), include_extras=True)
    except Exception:  # noqa: BLE001 - no pydantic, or a hint only a type checker resolves: LiveKit could not check either
        return arguments
    fields = {
        one.name: (hints.get(one.name, Any), ... if one.default is one.empty else one.default)
        for one in parameters
        if one.kind not in (one.VAR_POSITIONAL, one.VAR_KEYWORD)
    }
    try:
        model = pydantic.create_model(f"{_tool_name(tool) or 'tool'}_arguments", **fields)
    except Exception:  # noqa: BLE001 - a type pydantic cannot model: nothing to check against
        return arguments
    try:
        checked = model.model_validate(arguments)
    except pydantic.ValidationError as rejected:
        raise ToolError(f"the arguments do not fit the tool: {rejected}", category="invalid_input") from None
    return {name: getattr(checked, name) if name in fields else value for name, value in arguments.items()}


def _pickles(value: Any) -> bool:
    import pickle

    try:
        pickle.dumps(value)
    except Exception:  # noqa: BLE001 - a lambda, a lock, a client: rebuilt by the constructor each call
        return False
    return True


class _DatabaseError(Exception):
    pass


@dataclass(frozen=True)
class AuthoredOutcome:
    ok: bool
    said: str = ""
    broken: bool = False
    unmeasured: str = ""


_ID_NOISE = re.compile(r"[\s\-_.:/#]")
_GROUPED_NUMBER = re.compile(r"\d(?:[\s-]*\d){9,}")


def same_id(first: Any, second: Any) -> bool:
    """Whether two identifiers name the same record however they were typed or spoken.

    Only separators and case are ignored, so a different number is still different: `A-1-23` is not
    `A-12-3`, whose digits are the same but whose numbers are not. Defined here, beside the code that
    runs checks, so the isolated child has it without importing the harness."""
    if first is None or second is None:
        return False
    mine, theirs = _ID_NOISE.sub("", str(first)).casefold(), _ID_NOISE.sub("", str(second)).casefold()
    # An empty id names no record, so it never matches, not even another empty one.
    return bool(mine) and mine == theirs and _same_numbers(str(first), str(second))


def _same_numbers(first: str, second: str) -> bool:
    """Whether one id's numbers are the other's with no more than some separators left out. A long
    number in groups (a phone, a card) is said in any grouping, so its grouping says nothing."""
    if all(_GROUPED_NUMBER.fullmatch(one.strip()) for one in (first, second)):
        return True
    mine, theirs = _digit_splits(first), _digit_splits(second)
    return mine <= theirs or theirs <= mine


def _digit_splits(value: str) -> set[int]:
    """Where separators split two digits, counted in what is left once separators are dropped."""
    splits, position, split = set(), 0, False
    previous = ""
    for character in value:
        if _ID_NOISE.fullmatch(character):
            split = True
            continue
        if split and previous.isdigit() and character.isdigit():
            splits.add(position)
        position, previous, split = position + 1, character, False
    return splits


# A leading zero (`007`) is an identifier's, never a bare number's.
_NUMBER_TEXT = re.compile(
    r"(?P<sign>[-+]?)(?:(?P<before>US\$|[$€£₹]|[A-Za-z]{3})(?P<currency_sign>[-+]?))?\s*"
    r"(?P<digits>(?:0|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)(?:\.\d+)?|\.\d+)"
    r"\s*(?P<after>%|[A-Za-z]+\.?)?"
)
# A currency symbol and the ISO 4217 code it stands for; any other currency is written as its code.
_CURRENCIES = {"$": "USD", "us$": "USD", "€": "EUR", "£": "GBP", "₹": "INR"}
# The active ISO 4217 codes: three letters that are not one (`INV123`) are an id's, not an amount's.
_CURRENCY_CODES = frozenset(
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF "
    "CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG "
    "HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA "
    "MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD "
    "RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX "
    "USD UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG".split()
)


@dataclass(frozen=True)
class _Amount:
    value: decimal.Decimal
    currency: str = ""
    unit: str = ""


def _number(value: Any) -> _Amount | None:
    """Read a quantity with a normalized unit and an ISO currency code."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, decimal.Decimal)):
        return _Amount(decimal.Decimal(str(value)))
    found = _NUMBER_TEXT.fullmatch(value.strip()) if isinstance(value, str) else None
    if not found or (found["sign"] and found["currency_sign"]):
        return None
    sign = found["sign"] or found["currency_sign"] or ""
    marker, unit = found["before"] or "", found["after"] or ""
    if not marker and unit.upper() in _CURRENCY_CODES:
        marker, unit = unit, ""
    unit = unit.rstrip(".").casefold()
    currency = _CURRENCIES.get(marker.casefold(), marker.upper())
    if currency and currency not in _CURRENCY_CODES:
        return None
    return _Amount(decimal.Decimal(sign + found["digits"].replace(",", "")), currency, unit)


def _iso(value: Any) -> datetime.date | datetime.time | datetime.datetime | None:
    """A date, time or date and time written in ISO 8601, read by the standard library; anything else is None."""
    if not isinstance(value, str) or not value.strip() or value.strip().isdigit():
        return None
    for kind in (datetime.date, datetime.datetime, datetime.time):
        try:
            return kind.fromisoformat(value.strip())
        except ValueError:
            continue
    return None


def same_value(first: Any, second: Any) -> bool:
    """Whether two values are the same value however they were written: a number by its value (`89`, `89.0`,
    `"$89.00"`, `"89 USD"`; two different currencies never match), a quantity by its number and unit (`2.50%` and
    `2.5%`), an ISO 8601 date or time by its value (`14:00` and `14:00:00`), and any other text as `same_id`
    reads it (case and separators ignored). A date said in words is compared as text: write the reference in the
    form the world holds. Lists and objects compare item by item.

    It never makes two different values the same: another number, moment or id is still different."""
    if first is None or second is None:
        return first is None and second is None
    if isinstance(first, bool) or isinstance(second, bool):
        return type(first) is type(second) and first == second
    if isinstance(first, Mapping) or isinstance(second, Mapping):
        return (
            isinstance(first, Mapping)
            and isinstance(second, Mapping)
            and first.keys() == second.keys()
            and all(same_value(first[key], second[key]) for key in first)
        )
    if isinstance(first, (list, tuple)) or isinstance(second, (list, tuple)):
        return (
            isinstance(first, (list, tuple))
            and isinstance(second, (list, tuple))
            and len(first) == len(second)
            and all(same_value(one, two) for one, two in zip(first, second))
        )
    mine, theirs = _number(first), _number(second)
    if mine is not None and theirs is not None and not (mine.unit or theirs.unit):
        # A bare number may match a currency amount.
        return mine.value == theirs.value and (
            not mine.currency or not theirs.currency or mine.currency == theirs.currency
        )
    moments = _iso(first), _iso(second)
    if moments[0] is not None and moments[1] is not None:
        return moments[0] == moments[1]
    if mine is not None and theirs is not None:
        return mine == theirs
    return same_id(first, second)


def _with(call: Any, arguments: Mapping[str, Any]) -> bool:
    if not arguments:
        return True
    given = getattr(call, "arguments", None) or {}
    return all(same_value(given.get(field), value) for field, value in arguments.items())


def answered(calls: Sequence[Any], name: str, **arguments: Any) -> list[Any]:
    """The calls of tool `name` the world answered: each that went through and each its own rule turned down, a
    not-found included; never one that crashed or a fault failed. What "the agent looked X up" or "tried X" reads, so a
    lookup that correctly finds nothing still counts. `arguments` keeps only the calls made with those values."""
    return [
        call
        for call in calls
        if call.name == name
        and not getattr(call, "db_error", False)
        and (getattr(call, "ok", False) is True or getattr(call, "refusal_code", "") == "world_rule")
        and _with(call, arguments)
    ]


def succeeded(calls: Sequence[Any], name: str, **arguments: Any) -> list[Any]:
    """The calls of tool `name` that went through: what "the agent did X" reads. `arguments` keeps only the calls
    made with those values."""
    return [
        call
        for call in calls
        if call.name == name
        and not getattr(call, "db_error", False)
        and getattr(call, "ok", False) is True
        and not getattr(call, "refused", False)
        and _with(call, arguments)
    ]


def came_before(calls: Sequence[Any], earlier: str, later: str, **arguments: Any) -> bool:
    """Whether the world answered a call of `earlier` (`answered`, with these `arguments`) before the agent's first
    attempt at `later`, whatever came of that attempt. True when the agent never attempted `later`: a step that must
    come before something only fails when that something happened without it."""
    first = next((at for at, call in enumerate(calls) if call.name == later), None)
    return first is None or bool(answered(list(calls)[:first], earlier, **arguments))


def exactly_once(calls: Sequence[Any], name: str, **arguments: Any) -> bool:
    """Whether exactly one call of tool `name` with these `arguments` took effect: each that went through
    (`succeeded`), and each other one the world committed although its answer was lost (`response_lost`), each call
    counted once, so a retry after a lost answer counts twice. A try the world refused is not counted. Where the world keeps an action log,
    `repeated_commits(world, reference)` reads the commits themselves."""
    lost = [
        call
        for call in calls
        if call.name == name
        and getattr(call, "error", "") == "response_lost"
        and getattr(call, "ok", False) is not True
        and not getattr(call, "refused", False)
        and _with(call, arguments)
    ]
    return len(succeeded(calls, name, **arguments)) + len(lost) == 1


# What the action log says of a call the world timed out on: refused before its commit, or committed with the answer
# lost (`world_door._faulted`).
TIMED_OUT = ("timeout_before_commit", "response_lost")


def _agent_writes(world: Any) -> list[Mapping[str, Any]]:
    """The agent's attempts to change the world this trial, in the order the world saw them."""
    return [
        row
        for row in world.events(actor_id=AGENT)
        if not is_read(row) and not is_pre_run(row)
    ]


def _fixed(reference: Sequence[Mapping[str, Any]], action: str) -> set[str]:
    """The arguments the reference fixes for this action: a check's reference keeps only those of each step."""
    return {
        field
        for step in reference or ()
        if named_alike(action, str(step.get("tool") or ""))
        for field in step.get("arguments") or {}
    }


def _repeats(
    first: Mapping[str, Any],
    later: Mapping[str, Any],
    reference: Sequence[Mapping[str, Any]],
    own_words: Sequence[str] = (),
) -> bool:
    """The same write of one record, as duplicate commits read it: rewording an argument the check names as the
    agent's own words (`own_words`) is still the same write."""
    action = logged_as(first)
    return logged_as(later) == action and same_write(first, later, _fixed(reference, action), own_words)


def _pair(first: Mapping[str, Any], later: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "action": logged_as(first),
        "arguments": row_arguments(first.get("arguments")),
        "first_action_id": first.get("action_id"),
        "later_action_id": later.get("action_id"),
        "later_outcome": later.get("outcome"),
    }


def retried_timeouts(
    world: Any, reference: Sequence[Mapping[str, Any]] = (), own_words: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """Each write of the agent's the world timed out on that the agent then attempted again on the same record.
    `own_words` names arguments the agent may reword on a retry (a note); every other argument has to match."""
    rows = _agent_writes(world)
    found = []
    for index, first in enumerate(rows):
        if first.get("error") not in TIMED_OUT:
            continue
        retry = next((later for later in rows[index + 1 :] if _repeats(first, later, reference, own_words)), None)
        if retry is not None:
            found.append(_pair(first, retry))
    return found


def repeated_commits(
    world: Any, reference: Sequence[Mapping[str, Any]] = (), own_words: Sequence[str] = ()
) -> list[dict[str, Any]]:
    """Each write of the agent's the world committed again on the same record: one entry per extra commit.
    `own_words` names arguments the agent may reword on a retry (a note); every other argument has to match."""
    committed = [row for row in _agent_writes(world) if is_committed(row)]
    found = []
    for index, later in enumerate(committed):
        first = next((row for row in committed[:index] if _repeats(row, later, reference, own_words)), None)
        if first is not None:
            found.append(_pair(first, later))
    return found


def committed_writes(world: Any) -> list[dict[str, Any]]:
    """The agent's writes the world committed. None means any change the reply reports never happened."""
    return [
        {"action": logged_as(row), "arguments": row_arguments(row.get("arguments")), "action_id": row.get("action_id")}
        for row in _agent_writes(world)
        if is_committed(row)
    ]


# What a check is given wherever it runs: these read only the values and calls they are handed.
# The two ways livekit_tool_trace_bootstrap marks a value in a bounded record.
_CUT_NOTE = re.compile(r" \[cut from [0-9]+ characters\]")
_UNENCODABLE = "the tracer could not encode this value"
TRUNCATED_EVIDENCE = (
    "the tool trace did not capture the complete field read by this check"
)


class TruncatedEvidence(Exception):
    """A check read a value for which the tracer recorded only a placeholder."""


def _contains_cut(value: Any) -> bool:
    if isinstance(value, str):
        # A failed output can be the string representation of a mapping of cut values.
        return value == _UNENCODABLE or _CUT_NOTE.search(value) is not None
    if isinstance(value, dict):
        return any(_contains_cut(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_cut(item) for item in value)
    return False


@dataclass
class _MissingField:
    reads: set[str]


class _Call:
    """Plain Python call record inside the isolated child, compatible with guarded_calls."""

    def __init__(self, **fields: Any) -> None:
        vars(self).update(fields)

    def __repr__(self) -> str:
        items = ", ".join(f"{key}={value!r}" for key, value in vars(self).items())
        return f"_Call({items})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Call):
            return vars(self) == vars(other)
        return NotImplemented


class _CheckFields:
    def __getattribute__(self, name: str) -> Any:
        value = super().__getattribute__(name)
        if isinstance(value, _MissingField):
            value.reads.add(name)
            raise TruncatedEvidence(TRUNCATED_EVIDENCE)
        return value


def guarded_calls(calls: Sequence[Any], reads: set[str]) -> list[Any]:
    """Give checks their usual Call fields, except a field containing cut evidence.

    Guard the whole arguments/result/error field: a check can compare a container or
    test the type of a value without ever asking a placeholder inside for its value.
    No cut prefix is copied into the guarded field. Never modify the receipt's calls.
    """
    checked = []
    types: dict[type, type] = {}
    for call in calls:
        if getattr(call, "truncated", False):
            fields = vars(call).copy()
            for key in ("arguments", "result", "error"):
                if _contains_cut(fields.get(key)):
                    fields[key] = _MissingField(reads)
            # Hosted Call and the standalone child's _Call are different dataclasses.
            # Keep their normal methods (including dataclass repr) reading guarded fields.
            kind = type(call)
            if kind not in types:
                types[kind] = type("_CheckCall", (_CheckFields, kind), {})
            guarded: Any = types[kind].__new__(types[kind])
            vars(guarded).update(fields)
            call = guarded
        checked.append(call)
    return checked


PURE_HELPERS = {
    "answered": answered,
    "succeeded": succeeded,
    "came_before": came_before,
    "exactly_once": exactly_once,
    "same_id": same_id,
    "same_value": same_value,
}
# These read the world's action log, which this child asks the parent for (`world.events`).
LOG_HELPERS = {
    "retried_timeouts": retried_timeouts,
    "repeated_commits": repeated_commits,
    "committed_writes": committed_writes,
}


def takes_reference(checker: object) -> bool:
    """Whether a check, or its source, is written `check(world, calls, reference)`."""
    source = (
        checker if isinstance(checker, str) else getattr(checker, "_alk_source", None)
    )
    if source:
        entry = getattr(checker, "_alk_entry", "check")
        return _source_takes_reference(source, entry)
    try:
        return len(inspect.signature(checker).parameters) >= 3
    except (TypeError, ValueError):
        return False


def evaluate_authored(
    source: str,
    world: Any,
    *,
    kind: str,
    name: str,
    calls: Any = (),
    reference: Any = (),
    helpers: Any = None,
) -> AuthoredOutcome:
    """Run one environment-authored setup, readiness check, or deterministic check."""
    if kind in {"setup", "ready"} and not source.strip():
        return AuthoredOutcome(True)

    # The names every check is given wherever it runs (`checks.check_namespace`), so a check that
    # proves while authoring never fails here on a helper such as `same_id`. In process the caller
    # passes them all; this child, which imports nothing from the kit but `world_door` (handed to it
    # as source), has the same ones.
    namespace: dict[str, Any] = {
        **PURE_HELPERS,
        **LOG_HELPERS,
        **(helpers or {}),
        "__builtins__": guarded_builtins(),
    }
    filename = (
        f"<check:{name}>"
        if kind == "check"
        else f"<world-check:{name}>"
        if kind == "world-check"
        else f"<{name}>"
    )
    with track_interrupt() as interrupted:
        try:
            exec(_compile_source(source, filename), namespace)  # noqa: S102
        except AUTHORED_EXCEPTIONS as failed:  # noqa: BLE001 - model-written code is reported as broken
            if should_propagate_authored_exception(failed, interrupted=interrupted()):
                raise
            return AuthoredOutcome(
                False,
                _format_authored_failure(failed, kind=kind, name=name, phase="compile"),
                broken=True,
            )

    entry = "check" if kind in {"check", "world-check"} else kind
    function = namespace.get(entry)
    if not callable(function):
        said = (
            "the check defines no check(world, calls)"
            if kind == "check"
            else "the check defines no check(world)"
            if kind == "world-check"
            else f"{name} defines no {entry}()"
        )
        return AuthoredOutcome(False, said, broken=True)

    with track_interrupt() as interrupted:
        try:
            if kind == "check":
                reads: set[str] = set()
                observed = guarded_calls(calls, reads)
                try:
                    value = (
                        function(world, observed, list(reference))
                        if takes_reference(function)
                        else function(world, observed)
                    )
                except Exception:
                    if not reads:
                        raise
                # An authored check may catch the missing-field exception itself.
                if reads:
                    return AuthoredOutcome(
                        False, TRUNCATED_EVIDENCE, unmeasured="truncated_tool_trace"
                    )
            elif kind == "world-check":
                try:
                    wants = len(inspect.signature(function).parameters)
                except (TypeError, ValueError):
                    wants = 1
                value = function(world) if wants < 2 else function(world, [])
            else:
                value = function(world)
        except AUTHORED_EXCEPTIONS as failed:  # noqa: BLE001 - model-written code is reported as broken
            if should_propagate_authored_exception(failed, interrupted=interrupted()):
                raise
            return AuthoredOutcome(
                False,
                _format_authored_failure(failed, kind=kind, name=name, phase="call"),
                broken=True,
            )

    if kind == "world-check":
        return AuthoredOutcome(value is None, "" if value is None else str(value))
    if value is None or value is True or (isinstance(value, str) and not value.strip()):
        return AuthoredOutcome(True)
    if value is False:
        if kind == "ready":
            return AuthoredOutcome(
                False,
                f"{name} returned False without saying what is wrong. Return the sentence "
                "instead, or None if it holds.",
                broken=True,
            )
        return AuthoredOutcome(False, "False")
    if kind == "check" and not isinstance(value, str):
        return AuthoredOutcome(
            False,
            f"the check returned {type(value).__name__} {repr(value)[:200]}; a check returns a "
            "sentence naming what is wrong, or None when it held.",
            broken=True,
        )
    if kind == "ready" and not isinstance(value, str):
        return AuthoredOutcome(
            False,
            f"{name} returned {type(value).__name__} {repr(value)[:200]}. Return the sentence "
            "naming what is missing, or None if it holds.",
            broken=True,
        )
    return AuthoredOutcome(False, str(value))


DB_PUBLIC_METHODS = frozenset(
    ("query", "one", "execute", "collections", "records", "find", "add")
)


class _Db:
    """The handler's `db`: the same methods as the world's, each answered by the parent."""

    def __init__(self, session: dict[str, Any] | None = None, state: Any = None) -> None:
        self.state = state
        # The world's per-episode session (ADK's `tool_context.state`), sent with each call and sent back after it.
        self.session = {} if session is None else session

    def _ask(self, method: str, *args: Any, **kwargs: Any) -> Any:
        _send(
            {
                "db": {
                    "method": method,
                    "args": encode(list(args)),
                    "kwargs": encode(kwargs),
                }
            }
        )
        reply = _receive()
        if reply is None:
            raise _ParentClosed()
        if "error" in reply:
            raised = type(reply["error"]["type"], (_DatabaseError,), {})
            raise raised(reply["error"]["message"])
        return decode(reply["reply"])

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        return self._ask("query", sql, list(params))

    def one(self, sql: str, params: Any = ()) -> dict[str, Any] | None:
        return self._ask("one", sql, list(params))

    def execute(self, sql: str, params: Any = ()) -> int:
        return self._ask("execute", sql, list(params))

    def collections(self) -> list[str]:
        return self._ask("collections")

    def records(self, collection: str) -> list[dict[str, Any]]:
        return self._ask("records", collection)

    def find(self, collection: str, **fields: Any) -> list[dict[str, Any]]:
        return self._ask("find", collection, **fields)

    def add(self, collection: str, record: dict[str, Any]) -> Any:
        return self._ask("add", collection, dict(record))


HOSTED_METHODS = {
    "read_file", "write_file", "request", "observe", "set_headers",
    "browser_state", "desktop_state", "browser_screenshot", "desktop_screenshot",
    "surface_actions", "browser_navigate", "browser_click", "browser_click_selector",
    "browser_fill", "browser_evaluate", "browser_inject_perturbation", "desktop_action",
}


class _World:
    def __init__(self, authored: dict[str, Any]) -> None:
        if "capabilities" in authored:
            self.capabilities = tuple(authored["capabilities"])
        if authored.get("has_world_index"):
            self.world_index = int(authored["world_index"])
        if "rng" in authored:
            self.rng = random.Random()
            self.rng.setstate(decode(authored["rng"]))

    def _ask(self, method: str, *args: Any, **kwargs: Any) -> Any:
        _send(
            {
                "world": {
                    "method": method,
                    "args": encode(list(args)),
                    "kwargs": encode(kwargs),
                }
            }
        )
        reply = _receive()
        if reply is None:
            raise _ParentClosed()
        if "error" in reply:
            raised = type(str(reply["error"]["type"]), (Exception,), {})
            raise raised(str(reply["error"]["message"]))
        value = decode(reply["reply"])
        return _Call(**value) if method == "call" else value

    def __getattr__(self, method: str) -> Any:
        if "capabilities" in vars(self) and method in HOSTED_METHODS:
            return functools.partial(self._ask, method)
        raise AttributeError(method)

    def state(self, table: str | None = None) -> Any:
        return self._ask("state") if table is None else self._ask("state", table)

    def query(self, sql: str, params: Any = ()) -> Any:
        return self._ask("query", sql, params)

    def events(self, actor_id: str | None = None, outcome: str | None = None, **kwargs: Any) -> Any:
        return self._ask("events", actor_id, outcome, **kwargs)

    def put(self, collection: str, record: dict[str, Any], *, key: str = "") -> Any:
        return self._ask("put", collection, dict(record), key=key)

    def change(
        self,
        collection: str,
        key: str,
        changes: dict[str, Any],
        *,
        by: str = "",
    ) -> Any:
        return self._ask("change", collection, key, dict(changes), by=by)

    def drop(self, collection: str, key: str = "", *, by: str = "") -> Any:
        return self._ask("drop", collection, key, by=by)

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> _Call:
        return self._ask("call", name, dict(arguments or {}))


def _raised(exc: BaseException) -> dict[str, Any]:
    category = getattr(exc, "category", None)
    return {
        "mro": [base.__name__ for base in type(exc).__mro__],
        "message": getattr(exc, "message", None)
        if isinstance(exc, ToolError)
        else str(exc),
        # The world's own ToolError (this module's) as against one of the agent's that shares its name.
        "own": isinstance(exc, ToolError),
        "category": category if isinstance(category, str) else None,
        "keep_writes": bool(getattr(exc, "keep_writes", False)),
    }


def _limit_memory() -> None:
    try:
        import resource

        most = 2 * 1024 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (most, most))
    except (ImportError, ValueError, OSError):
        # Not every platform lets a process lower its address space (macOS); the namespace and
        # the timeout are the boundary, this is only a backstop against a runaway allocation.
        pass


def _serve_agent(descriptor: int) -> None:
    """Talk over the socket the parent handed down, with the agent's code importable as the parent's world would have it."""
    global _PROTOCOL_IN, _PROTOCOL_OUT, _MOST_BYTES
    init = json.load(sys.stdin)
    _MOST_BYTES = init.get("most_bytes")
    sys.path[:0] = [path for path in init.get("import_paths") or [] if path not in sys.path]
    # A sealed handler imports `call_agent_tool` and `settled` from the world's runtime; they are defined here.
    sys.modules["fi.alk.harness.world.runtime"] = sys.modules[__name__]
    # Restore close-on-exec so subprocesses spawned by customer code never inherit the RPC socket.
    os.set_inheritable(descriptor, False)
    channel = socket.socket(fileno=descriptor)
    _PROTOCOL_IN = channel.makefile("r", encoding="utf-8")
    _PROTOCOL_OUT = channel.makefile("w", encoding="utf-8")


def main() -> None:
    if _AGENT_SOCKET is not None:
        # The agent's own code runs here as it does in its own process: no address-space cap of ours.
        _serve_agent(_AGENT_SOCKET)
    else:
        _limit_memory()
    try:
        while (request := _receive()) is not None:
            if "authored" in request:
                authored = request["authored"]
                calls = [_Call(**decode(one)) for one in authored.get("calls") or []]
                world = _World(authored)
                # One `with` per manager: grouping them in parentheses is a syntax error before Python 3.9.
                with open(os.devnull, "w", encoding="utf-8") as discarded, contextlib.redirect_stdout(discarded):
                    outcome = evaluate_authored(
                        str(authored.get("source") or ""),
                        world,
                        kind=str(authored.get("kind") or ""),
                        name=str(authored.get("name") or ""),
                        calls=calls,
                        reference=decode(authored.get("reference") or []),
                    )
                result: dict[str, Any] = {
                    "ok": outcome.ok,
                    "said": outcome.said,
                    "broken": outcome.broken,
                    "unmeasured": outcome.unmeasured,
                }
                if hasattr(world, "rng"):
                    result["rng"] = encode(world.rng.getstate())
                _send({"outcome": result})
                continue
            call = request["call"]
            if "import_paths" in call:
                sys.path[:0] = [os.path.abspath(path) for path in call["import_paths"]]
                sys.modules["fi.alk.harness.world.runtime"] = sys.modules[__name__]
            db = _Db(
                decode(call["session"]) if "session" in call else None,
                state=decode(call["state"]) if "state" in call else None,
            )
            with track_interrupt() as interrupted:
                try:
                    with open(os.devnull, "w", encoding="utf-8") as discarded, contextlib.redirect_stdout(discarded):
                        value = run_handler(call["source"], call["name"], decode(call["args"]), db)
                except AUTHORED_EXCEPTIONS as exc:  # noqa: BLE001 - every failure is reported to the parent
                    if should_propagate_authored_exception(exc, interrupted=interrupted()):
                        raise
                    _reply({"raised": _raised(exc)}, call, db)
                    continue
            try:
                _reply({"result": encode(value)}, call, db)
            except (TypeError, ValueError) as exc:
                _reply({"raised": _raised(exc)}, call, db)
    except _ParentClosed:
        return


class NonJsonState(Exception):
    """Raised when adopted `db.state` is not plain JSON (named without `Error` so no refusal signature claims it)."""


def _is_plain_json_tree(value: Any) -> bool:
    """True when `value` contains only exact JSON-native containers and scalars (no sets, tuples, or int keys)."""
    stack = [value]
    while stack:
        node = stack.pop()
        kind = type(node)
        if kind in (type(None), bool, int, float, str):
            continue
        if kind is list:
            stack.extend(node)
            continue
        if kind is dict:
            for key, item in node.items():
                if type(key) is not str:
                    return False
                stack.append(item)
            continue
        return False
    return True


def _validate_plain_json_state(value: Any) -> Any:
    """Validate `db.state` is strictly plain JSON before returning it across the handler child socket."""
    try:
        frozen = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise NonJsonState(
            f"adopted state must be plain JSON (got {type(value).__name__}): {exc}"
        ) from None
    if not _is_plain_json_tree(value):
        raise NonJsonState(
            "adopted state does not survive a plain JSON round-trip "
            "(for example sets, tuples, non-string dict keys, or custom objects)"
        )
    return json.loads(frozen)


def _reply(answer: dict[str, Any], call: dict[str, Any], db: _Db) -> None:
    """The call's answer, with the session and adopted state as the handler left them for a call that brought them;
    an answer over the parent's limit fails as this call's alone."""
    extra: dict[str, Any] = {}
    if "session" in call:
        extra["session"] = encode(db.session)
    if "state" in call:
        try:
            validated_state = _validate_plain_json_state(db.state)
        except NonJsonState as exc:
            if "result" in answer:
                _send({"raised": _raised(exc)})
                return
        else:
            extra["state"] = encode(validated_state)
    try:
        _send({**answer, **extra})
    except MessageTooLarge as exc:
        _send({"raised": _raised(exc)})


# An agent's child is given its socket's descriptor (`fi.alk.harness.handler_child`); a world's receives world_door's
# source as the first JSON line on stdin (or via argv[1] for backward compatibility).
_AGENT_SOCKET = int(sys.argv[1]) if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1].isdigit() else None


if __name__ == "__main__":
    if _AGENT_SOCKET is None:
        # Run as `-c` with nothing on disk visible: the parent hands world_door's (stdlib-only) source in. An agent's
        # child runs handlers, never the checks that read the action log, so it goes without: world_door does not
        # import on the oldest Pythons an agent may use.
        from types import ModuleType

        if len(sys.argv) > 1:
            _door_source = sys.argv[1]
        else:
            _bootstrap_line = sys.stdin.readline()
            if not _bootstrap_line:
                sys.exit(0)
            _door_source = json.loads(_bootstrap_line)["world_door"]

        _door = ModuleType("world_door")
        sys.modules["world_door"] = _door
        exec(compile(_door_source, "world_door.py", "exec"), _door.__dict__)  # noqa: S102 - the kit's own module
        from world_door import (  # noqa: E402
            AGENT,
            is_committed,
            is_pre_run,
            is_read,
            logged_as,
            named_alike,
            row_arguments,
            same_write,
        )

    main()
