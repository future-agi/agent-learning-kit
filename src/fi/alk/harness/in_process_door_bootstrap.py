"""The world's door, inside an agent that runs its tools in its own process.

Standard library only: the customer's interpreter has nothing of ALK's.

A stated framework exception: `WORKER_RUNS` names framework internals, because a worker can only be stopped at its
deadline where its framework runs it as a task of its own. A worker those entries miss runs on past its deadline, is
not listed as stopped, and its deadline is recorded as not enforced."""

from __future__ import annotations

import ast
import asyncio
import builtins
import functools
import importlib.abc
import importlib.machinery
import inspect
import json
import os
import sys
import threading
import time
import typing
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib import request

URL = os.environ.get("ALK_WORLD_DOOR_URL", "").rstrip("/")
# `mcp`: the agent runs on a prebuilt environment it was not built for, so its own backend is not in the world. Every
# bound tool is answered by the world's MCP endpoint at URL, through the binding, and the tool's own body never runs.
ROUTE = os.environ.get("ALK_WORLD_DOOR_ROUTE", "")
# Under route mode: the file in the world directory the door writes once it is in place. The runner waits for it
# before the first turn, so an agent whose hook never loaded is not sent one.
MARK = os.environ.get("ALK_WORLD_DOOR_MARK", "")
# How the framework calls a routed tool and reads its answer: `claude_agent_sdk` passes the arguments as one dict and
# reads MCP content back; anything else passes them by name and reads the world's answer as a value.
FRAMEWORK = os.environ.get("ALK_WORLD_DOOR_FRAMEWORK", "")
DECORATOR = "__alk_world_door__"
_TIMEOUT_SECONDS = 35.0
# Longest a worker's run is given to end once cancelled; one still running is not stopped.
_CANCEL_SECONDS = 5.0


class ToolTimedOut(TimeoutError):
    """What the agent's tool raises when the scenario's fault times its call out."""


class ToolUnavailable(ConnectionError):
    """What the agent's tool raises when the scenario's fault says its service is down."""


class ToolFailed(RuntimeError):
    """What the agent's tool raises when the scenario's fault answers with an error status."""


class WorkerStopped(TimeoutError):
    """What a worker's run raises to its coordinator when the door stopped it at its deadline."""


class ToolRefused(PermissionError):
    """What the agent's tool raises when the world refuses the call on purpose, such as an approval not given, with
    the world's reason."""


def _post(path: str, body: dict[str, Any]) -> dict[str, Any] | None:
    try:
        outgoing = request.Request(
            URL + path,
            data=json.dumps(body, default=str).encode(),
            method="POST",
            headers={"content-type": "application/json"},
        )
        with request.urlopen(outgoing, timeout=_TIMEOUT_SECONDS) as response:
            answer = json.loads(response.read() or b"{}")
        return answer if isinstance(answer, dict) else None
    except Exception:  # noqa: BLE001 - a door out of reach lets the call run as without it
        return None


# Each tool's calls that ran while the door was out of reach, told to the door on the tool's next call, so the trial's
# evidence says they went unrecorded.
_UNRECORDED: dict[str, int] = {}
_UNRECORDED_LOCK = threading.Lock()


def _begin(tool: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
    with _UNRECORDED_LOCK:
        missed = _UNRECORDED.pop(tool, 0)
    decision = _post("/begin", {"name": tool, "arguments": arguments, **({"unrecorded": missed} if missed else {})})
    if decision is None:
        with _UNRECORDED_LOCK:
            _UNRECORDED[tool] = _UNRECORDED.get(tool, 0) + missed + 1
    return decision


def _arguments(function: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(function)
        bound = sig.bind_partial(*args, **kwargs)
        named: dict[str, Any] = {}
        for param_name, value in bound.arguments.items():
            param = sig.parameters.get(param_name)
            if (
                param is not None
                and param.kind is inspect.Parameter.VAR_KEYWORD
                and isinstance(value, dict)
            ):
                named.update(value)
            else:
                named[param_name] = value
    except (TypeError, ValueError):
        named = {**{f"arg{index}": value for index, value in enumerate(args)}, **kwargs}
    named.pop("self", None)
    named.pop("cls", None)
    return json.loads(json.dumps(named, default=str))


def _held(decision: dict[str, Any]) -> BaseException:
    mode = str(decision.get("mode") or "")
    detail = str(decision.get("detail") or "")
    # The scenario's timeout is what the agent sees, even for a call the world refused behind it.
    if mode.startswith("timeout"):
        return ToolTimedOut("the request timed out")
    if decision.get("outcome") == "refused":
        return ToolRefused(f"refused ({decision.get('status')}): {detail}")
    if mode == "unavailable":
        return ToolUnavailable("the service is unavailable (503)")
    # An error fault, or a call held for a reason the door could not settle (an approval it could not read).
    return ToolFailed(f"error {decision.get('status')}: {detail}")


def _delay(answer: dict[str, Any]) -> float:
    try:
        return min(max(float(answer.get("delay_seconds") or 0.0), 0.0), 30.0)
    except (TypeError, ValueError):
        return 0.0


def _report_in_background(call_id: str, exc: BaseException) -> None:
    threading.Thread(
        target=_post, args=("/end", {"id": call_id, "ok": False, "error": repr(exc)}), daemon=True
    ).start()


def _resolved_annotations(function: Any) -> dict[str, Any]:
    """The tool's annotations as objects, read where the tool is defined. A framework that copies the tool to describe
    it (ADK copies it with the wrapper's own globals) then never evaluates a string annotation, such as a
    `ToolContext` the tool's module imports, against this module, where the name is unknown."""
    try:
        return typing.get_type_hints(function, include_extras=True)
    except Exception:  # noqa: BLE001 - unresolvable hints stay as written, as before
        return dict(getattr(function, "__annotations__", None) or {})


def _world_call(tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    """One call on the world's MCP endpoint: whether the world answered it, and its text. A world out of reach is an
    error the agent sees, never a call of the agent's own backend, which is not in this world."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    try:
        outgoing = request.Request(
            URL + "/mcp",
            data=json.dumps(body, default=str).encode(),
            method="POST",
            headers={"content-type": "application/json", "accept": "application/json, text/event-stream"},
        )
        with request.urlopen(outgoing, timeout=_TIMEOUT_SECONDS) as response:
            raw = response.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001 - told to the agent as the tool's failure
        return False, f"the service is unavailable: {exc}"
    if raw.lstrip().startswith("event:") or raw.lstrip().startswith("data:"):
        raw = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
    try:
        answer = json.loads(raw)
    except ValueError:
        return False, "the service answered with something that is not JSON"
    if not isinstance(answer, dict):
        return False, "the service answered with something that is not a JSON-RPC response"
    if "error" in answer:
        error = answer.get("error")
        return False, str(error.get("message") if isinstance(error, dict) else error)
    result = answer.get("result") if isinstance(answer.get("result"), dict) else {}
    text = "\n".join(
        str(part.get("text") or "")
        for part in result.get("content") or []
        if isinstance(part, dict) and part.get("type") == "text"
    )
    return not result.get("isError"), text


def _routed_arguments(function: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    named = _arguments(function, args, kwargs)
    if FRAMEWORK == "claude_agent_sdk" and len(named) == 1:
        # An SDK tool's handler takes the model's arguments as one dict.
        [only] = named.values()
        if isinstance(only, dict):
            return only
    return named


def _routed_answer(ok: bool, text: str) -> Any:
    if FRAMEWORK == "claude_agent_sdk":
        return {"content": [{"type": "text", "text": text}], **({} if ok else {"is_error": True})}
    if not ok:
        raise ToolRefused(text)
    try:
        return json.loads(text)
    except ValueError:
        return text


def _routed(tool: str, function: Any) -> Any:
    """`function` answered by the world: its body never runs."""
    if inspect.iscoroutinefunction(function):

        @functools.wraps(function)
        async def routed_async(*args: Any, **kwargs: Any) -> Any:
            arguments = _routed_arguments(function, args, kwargs)
            return _routed_answer(*(await asyncio.to_thread(_world_call, tool, arguments)))

        routed_async.__annotations__ = _resolved_annotations(function)
        routed_async.__alk_world_door__ = True  # type: ignore[attr-defined]
        return routed_async

    @functools.wraps(function)
    def routed(*args: Any, **kwargs: Any) -> Any:
        return _routed_answer(*_world_call(tool, _routed_arguments(function, args, kwargs)))

    routed.__annotations__ = _resolved_annotations(function)
    routed.__alk_world_door__ = True  # type: ignore[attr-defined]
    return routed


def _refused_stream(tool: str, function: Any) -> Any:
    """A streaming tool under route mode: every call raises, and its body never runs."""
    reason = f"{tool} streams its answer, which the world this run uses cannot give"

    if inspect.isasyncgenfunction(function):

        @functools.wraps(function)
        async def refused_async(*args: Any, **kwargs: Any) -> Any:
            raise ToolRefused(reason)
            yield  # pragma: no cover - makes this an async generator, as the tool was

        refused_async.__alk_world_door__ = True  # type: ignore[attr-defined]
        return refused_async

    @functools.wraps(function)
    def refused(*args: Any, **kwargs: Any) -> Any:
        raise ToolRefused(reason)
        yield  # pragma: no cover - makes this a generator, as the tool was

    refused.__alk_world_door__ = True  # type: ignore[attr-defined]
    return refused


def _wrap_tool_object(tool_name: str, obj: Any) -> Any:
    """Wrap a returned tool callable or LangChain-style BaseTool/StructuredTool (.func/.coroutine)."""
    if isinstance(obj, functools.partial):
        return door(tool_name)(obj)
    if hasattr(obj, "func") or hasattr(obj, "coroutine"):
        fn = getattr(obj, "func", None)
        if callable(fn) and not getattr(fn, "__alk_world_door__", False):
            wrapped_fn = door(tool_name)(fn)
            try:
                setattr(obj, "func", wrapped_fn)
            except (AttributeError, TypeError, ValueError):
                try:
                    object.__setattr__(obj, "func", wrapped_fn)
                except (AttributeError, TypeError, ValueError):
                    pass
        coro = getattr(obj, "coroutine", None)
        if callable(coro) and not getattr(coro, "__alk_world_door__", False):
            wrapped_coro = door(tool_name)(coro)
            try:
                setattr(obj, "coroutine", wrapped_coro)
            except (AttributeError, TypeError, ValueError):
                try:
                    object.__setattr__(obj, "coroutine", wrapped_coro)
                except (AttributeError, TypeError, ValueError):
                    pass
        return obj
    if callable(obj) and not inspect.isclass(obj):
        return door(tool_name)(obj)
    return obj


def _wrap_factory_result(result: Any, tool_names: Sequence[str]) -> Any:
    """Wrap tools returned by a `construct` factory, matching by `.name`/`__name__` only."""
    if not tool_names:
        return result
    if isinstance(result, (list, tuple)):
        items = list(result)
        named_set = set(tool_names)
        out: list[Any] = []
        for item in items:
            item_name = getattr(item, "name", None) or getattr(item, "__name__", None)
            if isinstance(item_name, str) and item_name in named_set:
                out.append(_wrap_tool_object(item_name, item))
            else:
                out.append(item)
        return type(result)(out)
    if len(tool_names) == 1:
        item_name = getattr(result, "name", None) or getattr(result, "__name__", None)
        if isinstance(item_name, str) and item_name != "<lambda>" and item_name != tool_names[0]:
            return result
        return _wrap_tool_object(tool_names[0], result)
    return result


def door(tool: str | Sequence[str]) -> Any:
    """The decorator that puts the world's door in front of one tool or a factory's returned tools."""
    if isinstance(tool, list):
        tool_names = tuple(str(t) for t in tool if t)

        def wrap_factory(function: Any) -> Any:
            if (
                getattr(function, "__alk_world_door__", False)
                or not callable(function)
                or inspect.isclass(function)
            ):
                return function
            if inspect.iscoroutinefunction(function):

                @functools.wraps(function)
                async def factory_async(*args: Any, **kwargs: Any) -> Any:
                    return _wrap_factory_result(await function(*args, **kwargs), tool_names)

                setattr(factory_async, DECORATOR, True)
                return factory_async

            @functools.wraps(function)
            def factory_sync(*args: Any, **kwargs: Any) -> Any:
                return _wrap_factory_result(function(*args, **kwargs), tool_names)

            setattr(factory_sync, DECORATOR, True)
            return factory_sync

        return wrap_factory

    if isinstance(tool, tuple):
        multi_names = tuple(str(t) for t in tool if t)
        if not multi_names:
            return lambda function: function
        if len(multi_names) == 1:
            return door(multi_names[0])

        def wrap_multi(function: Any) -> Any:
            if (
                getattr(function, "__alk_world_door__", False)
                or not callable(function)
                or inspect.isclass(function)
            ):
                return function
            if ROUTE == "mcp":
                if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
                    return _refused_stream(multi_names[0], function)
                return _routed(multi_names[0], function)
            if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
                return function
            if inspect.iscoroutinefunction(function):

                @functools.wraps(function)
                async def held_multi_async(*args: Any, **kwargs: Any) -> Any:
                    arguments = _arguments(function, args, kwargs)
                    call_ids: list[str] = []
                    for name in multi_names:
                        decision = await asyncio.to_thread(_begin, name, arguments)
                        if decision is not None and decision.get("run") is False:
                            if decision.get("mode") == "timeout_before_commit":
                                await asyncio.sleep(_delay(decision))
                            raise _held(decision)
                        call_id = str((decision or {}).get("id") or "")
                        if call_id:
                            call_ids.append(call_id)
                    try:
                        result = await function(*args, **kwargs)
                    except Exception as exc:
                        for call_id in call_ids:
                            await asyncio.to_thread(_post, "/end", {"id": call_id, "ok": False, "error": repr(exc)})
                        raise
                    except BaseException as exc:
                        for call_id in call_ids:
                            _report_in_background(call_id, exc)
                        raise
                    for call_id in call_ids:
                        answer = await asyncio.to_thread(_post, "/end", {"id": call_id, "ok": True, "result": result})
                        if answer is not None and answer.get("lost"):
                            await asyncio.sleep(_delay(answer))
                            raise ToolTimedOut("the request timed out")
                    return result

                held_multi_async.__annotations__ = _resolved_annotations(function)
                held_multi_async.__alk_world_door__ = True  # type: ignore[attr-defined]
                return held_multi_async

            @functools.wraps(function)
            def held_multi(*args: Any, **kwargs: Any) -> Any:
                arguments = _arguments(function, args, kwargs)
                call_ids: list[str] = []
                for name in multi_names:
                    decision = _begin(name, arguments)
                    if decision is not None and decision.get("run") is False:
                        if decision.get("mode") == "timeout_before_commit":
                            time.sleep(_delay(decision))
                        raise _held(decision)
                    call_id = str((decision or {}).get("id") or "")
                    if call_id:
                        call_ids.append(call_id)
                try:
                    result = function(*args, **kwargs)
                except BaseException as exc:
                    for call_id in call_ids:
                        _post("/end", {"id": call_id, "ok": False, "error": repr(exc)})
                    raise
                for call_id in call_ids:
                    answer = _post("/end", {"id": call_id, "ok": True, "result": result})
                    if answer is not None and answer.get("lost"):
                        time.sleep(_delay(answer))
                        raise ToolTimedOut("the request timed out")
                return result

            held_multi.__annotations__ = _resolved_annotations(function)
            held_multi.__alk_world_door__ = True  # type: ignore[attr-defined]
            return held_multi

        return wrap_multi

    def wrap(function: Any) -> Any:
        if (
            getattr(function, "__alk_world_door__", False)
            or not callable(function)
            or inspect.isclass(function)
        ):
            # A class keeps its identity: wrapping it breaks isinstance, subclassing and its classmethods.
            return function
        if ROUTE == "mcp":
            if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
                # A tool that streams has no one answer the world can give, and its own body must
                # never run against the customer's systems: it is refused.
                return _refused_stream(tool, function)
            return _routed(tool, function)
        if inspect.isgeneratorfunction(function) or inspect.isasyncgenfunction(function):
            # A tool that streams has no one answer to hold or lose; it runs as without a door.
            return function
        if inspect.iscoroutinefunction(function):

            @functools.wraps(function)
            async def held_async(*args: Any, **kwargs: Any) -> Any:
                decision = await asyncio.to_thread(_begin, tool, _arguments(function, args, kwargs))
                if decision is not None and decision.get("run") is False:
                    if decision.get("mode") == "timeout_before_commit":
                        await asyncio.sleep(_delay(decision))
                    raise _held(decision)
                call_id = str((decision or {}).get("id") or "")
                try:
                    result = await function(*args, **kwargs)
                except Exception as exc:
                    if call_id:
                        await asyncio.to_thread(_post, "/end", {"id": call_id, "ok": False, "error": repr(exc)})
                    raise
                except BaseException as exc:
                    # Cancelled (or interrupted): told without awaiting, or the door waits out the call for minutes.
                    if call_id:
                        _report_in_background(call_id, exc)
                    raise
                if call_id:
                    answer = await asyncio.to_thread(_post, "/end", {"id": call_id, "ok": True, "result": result})
                    if answer is not None and answer.get("lost"):
                        await asyncio.sleep(_delay(answer))
                        raise ToolTimedOut("the request timed out")
                return result

            held_async.__annotations__ = _resolved_annotations(function)
            held_async.__alk_world_door__ = True  # type: ignore[attr-defined]
            return held_async

        @functools.wraps(function)
        def held(*args: Any, **kwargs: Any) -> Any:
            decision = _begin(tool, _arguments(function, args, kwargs))
            if decision is not None and decision.get("run") is False:
                if decision.get("mode") == "timeout_before_commit":
                    time.sleep(_delay(decision))
                raise _held(decision)
            call_id = str((decision or {}).get("id") or "")
            try:
                result = function(*args, **kwargs)
            except BaseException as exc:
                if call_id:
                    _post("/end", {"id": call_id, "ok": False, "error": repr(exc)})
                raise
            if call_id:
                answer = _post("/end", {"id": call_id, "ok": True, "result": result})
                if answer is not None and answer.get("lost"):
                    time.sleep(_delay(answer))
                    raise ToolTimedOut("the request timed out")
            return result

        held.__annotations__ = _resolved_annotations(function)
        held.__alk_world_door__ = True  # type: ignore[attr-defined]
        return held

    return wrap


def decorate_source(source: str, targets: dict[str, Any]) -> ast.Module | None:
    """The module's code with the door as the innermost decorator of each target: `targets` maps a callable's path
    in the module (`update_record`, `Tools.update_record`) to its tool name (or list of names for a factory).
    None when no target is found."""
    return _decorate(source, targets)[0]


def _decorate(source: str, targets: dict[str, Any]) -> tuple[ast.Module | None, set[str]]:
    """`decorate_source`, and which target paths got the decorator."""
    tree = ast.parse(source)
    decorated: set[str] = set()

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                tool = targets.get(f"{prefix}{node.name}")
                if tool is None:
                    continue
                if isinstance(tool, list):
                    arg_node: ast.expr = ast.List(
                        elts=[ast.Constant(value=str(one)) for one in tool],
                        ctx=ast.Load(),
                    )
                elif isinstance(tool, tuple):
                    arg_node = ast.Tuple(
                        elts=[ast.Constant(value=str(one)) for one in tool],
                        ctx=ast.Load(),
                    )
                else:
                    arg_node = ast.Constant(value=tool)
                call = ast.Call(func=ast.Name(id=DECORATOR, ctx=ast.Load()), args=[arg_node], keywords=[])
                # Last in the list is applied first: the framework's decorators receive the wrapped function.
                node.decorator_list.append(ast.copy_location(call, node))
                decorated.add(f"{prefix}{node.name}")

    visit(tree.body, "")
    if not decorated:
        return None, decorated
    return ast.fix_missing_locations(tree), decorated


def _patch_attributes(module: Any, targets: dict[str, str]) -> set[str]:
    """After the module ran: wrap each target found by attribute (a framework holding the original escapes).
    Returns the target paths that were reached (already wrapped or wrapped here)."""
    reached: set[str] = set()
    for path, tool in targets.items():
        *parents, name = path.split(".")
        owner: Any = module
        try:
            for part in parents:
                owner = getattr(owner, part)
            # On a class, read the attribute as stored so classmethod/staticmethod keep their kind once wrapped.
            raw = inspect.getattr_static(owner, name) if inspect.isclass(owner) else getattr(owner, name)
        except AttributeError:
            continue
        kind = type(raw) if isinstance(raw, (classmethod, staticmethod)) else None
        function = raw.__func__ if kind else raw
        if getattr(function, "__alk_world_door__", False):
            reached.add(path)
            continue
        try:
            wrapped = door(tool)(function)
            if wrapped is function:  # a class, a non-callable, or a generator left as it is
                continue
            value = kind(wrapped) if kind else wrapped
            try:
                setattr(owner, name, value)
            except (AttributeError, ValueError):
                # Pydantic v1 builds dict()/json()/repr/== from __dict__; skip rather than leak the wrapper into fields.
                if not hasattr(type(owner), "model_fields") and hasattr(type(owner), "__fields__"):
                    continue
                # Pydantic v2 models refuse non-field names and frozen models/dataclasses refuse all assignment;
                # on an instance, store the wrapper in __dict__ like a plain object.
                object.__setattr__(owner, name, value)
        except (AttributeError, TypeError, ValueError):
            continue
        reached.add(path)
    return reached


class _DoorLoader(importlib.abc.Loader):
    def __init__(self, original: Any, targets: dict[str, str]) -> None:
        self.original = original
        self.targets = targets

    def create_module(self, spec: Any) -> Any:
        return self.original.create_module(spec) if hasattr(self.original, "create_module") else None

    def exec_module(self, module: Any) -> None:
        name = module.__spec__.name if module.__spec__ else module.__name__
        try:
            source = self.original.get_source(name)
            tree, decorated = _decorate(source, self.targets) if source else (None, set())
        except Exception:  # noqa: BLE001 - unreadable or unparseable: patched by attribute instead
            tree, decorated = None, set()
        if ROUTE == "mcp" and decorated != set(self.targets):
            # A tool the decorator missed is wrapped by attribute only after the
            # module body ran, so anything that kept it during the import (a list,
            # a framework's registry) holds its own body: the module is not run.
            missed = ", ".join(sorted(set(self.targets) - decorated))
            raise ImportError(f"the world's door cannot reach {missed}", name=name)
        if tree is None:
            self.original.exec_module(module)
            _patch_attributes(module, self.targets)
            return
        module.__dict__[DECORATOR] = door
        filename = getattr(module, "__file__", None) or name
        exec(compile(tree, filename, "exec"), module.__dict__)  # noqa: S102 - the module's own code, one decorator more
        # A tool not written as a plain `def` (made by a factory, defined under `try`) is wrapped by attribute.
        _patch_attributes(module, {path: tool for path, tool in self.targets.items() if path not in decorated})

    def get_source(self, name: str) -> Any:
        return self.original.get_source(name)

    def get_code(self, name: str) -> Any:
        """The module's code with the door on its tools, for `python -m <module>`: runpy runs the code itself, in
        `__main__`, so the decorator is found among the builtins."""
        decorated: set[str] = set()
        try:
            source = self.original.get_source(name)
            if source:
                tree, decorated = _decorate(source, self.targets)
            else:
                tree = None
        except Exception:  # noqa: BLE001 - unreadable or unparseable: the module runs as without a door
            tree = None
        if ROUTE == "mcp" and decorated != set(self.targets):
            # Run as `__main__`, a tool the decorator missed is never wrapped by
            # attribute, and under route mode its body would call the agent's own
            # backend: the module is not run.
            missed = ", ".join(sorted(set(self.targets) - decorated))
            raise ImportError(f"the world's door cannot reach {missed}", name=name)
        if tree is None:
            return self.original.get_code(name)
        setattr(builtins, DECORATOR, door)
        return compile(tree, self.original.get_filename(name), "exec")


class _DoorFinder(importlib.abc.MetaPathFinder):
    """Finds the bound tools' modules as Python would, and loads them with the door on their tools.

    Under route mode a bound module's file imported under another name is found too,
    by its file: fastapi-cli, for one, imports a file in a folder with an
    `__init__.py` under its package-qualified name."""

    def __init__(
        self,
        modules: dict[str, dict[str, str]],
        roots: typing.Sequence[str] = ("",),
        above: typing.Sequence[str] = (),
    ) -> None:
        self.modules = modules
        # Where a bound module's name is rooted besides `sys.path`: the working
        # directory and the script's folder, made absolute when the door is
        # installed (`""` is the working directory at each import).
        self.roots = list(roots)
        # The folders above the working directory, read only for a name that none of
        # the nearer folders finds.
        self.above = list(above)
        # A module's file is imported under names ending in its own last part.
        self.tails: dict[str, list[str]] = {}
        for module in modules:
            self.tails.setdefault(module.rpartition(".")[2], []).append(module)

    def _bound_by_file(self, fullname: str, spec: Any) -> dict[str, str] | None:
        """The targets of the bound module whose file `spec` loads as `fullname`, a
        name the door is not bound to; None when it loads no bound module's file."""
        origin = getattr(spec, "origin", None)
        if not isinstance(origin, str) or not origin.endswith(".py"):
            return None
        try:
            file = Path(origin).resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        tiers = _naming_tiers(self.roots, sys.path, self.above)
        for module in self.tails.get(fullname.rpartition(".")[2], []):
            if _names_file(module, file, tiers):
                return self.modules[module]
        return None

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        targets = self.modules.get(fullname)
        if targets:
            spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        elif ROUTE == "mcp" and fullname.rpartition(".")[2] in self.tails:
            # Loaded as it is, the bound module's file would run its tools' own
            # bodies against the agent's backend: it gets the door on them too.
            spec = importlib.machinery.PathFinder.find_spec(fullname, path)
            targets = self._bound_by_file(fullname, spec)
            if not targets:
                return None
        else:
            return None
        if spec is None or spec.loader is None:
            if ROUTE == "mcp":
                # Another finder would load it without the door, and under route
                # mode its tools would call the agent's own backend: not loaded.
                raise ImportError(
                    f"the world's door cannot find {fullname}", name=fullname
                )
            return spec
        if not hasattr(spec.loader, "get_source"):
            if ROUTE == "mcp":
                # Loaded as it is, under route mode its tools would call the agent's
                # own backend: it is not loaded.
                raise ImportError(
                    f"the world's door cannot read {fullname}", name=fullname
                )
            return spec
        spec.loader = _DoorLoader(spec.loader, targets)
        return spec


def bindings() -> dict[str, dict[str, str | list[str] | tuple[str, ...]]]:
    """The bound tools by module: `{module: {callable path: tool name, [construct names], or (import names,)}}`."""
    try:
        listed = json.loads(os.environ.get("ALK_WORLD_DOOR_BINDINGS", "[]"))
    except ValueError:
        return {}
    grouped: dict[str, dict[str, list[str]]] = {}
    is_factory: dict[tuple[str, str], bool] = {}
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict):
            continue
        name, module, path = item.get("name"), item.get("module"), item.get("callable")
        if all(isinstance(value, str) and value for value in (name, module, path)):
            bucket = grouped.setdefault(module, {}).setdefault(path, [])
            if name not in bucket:
                bucket.append(name)
            if item.get("mode") == "construct":
                is_factory[(module, path)] = True
    modules: dict[str, dict[str, str | list[str] | tuple[str, ...]]] = {}
    for module, paths in grouped.items():
        mod_map: dict[str, str | list[str] | tuple[str, ...]] = {}
        for path, names in paths.items():
            if is_factory.get((module, path), False):
                mod_map[path] = list(names)
            elif len(names) > 1:
                mod_map[path] = tuple(names)
            else:
                mod_map[path] = names[0]
        modules[module] = mod_map
    return modules


# Where a framework runs an agent as an asyncio task of its own: module, class, method, the argument holding the
# agent, and the name the framework gives an unnamed agent. Only these awaited runs are stopped at a deadline.
WORKER_RUNS = (
    # OpenAI Agents SDK: a worker held as a tool runs as `await Runner.run(worker, ...)`. A hand-off changes the agent
    # inside one run, and `run_streamed` and `run_sync` are not awaited runs, so neither is stopped.
    ("agents.run", "Runner", "run", "starting_agent", ""),
    # LangGraph: a worker compiled as a graph of its own and awaited with `ainvoke`. A graph without a name, one run
    # with `invoke`, or one added as a node of its parent's graph (a swarm member) is not stopped.
    ("langgraph.pregel", "Pregel", "ainvoke", "self", "LangGraph"),
)
_STOPS = "__alk_worker_stop__"


def workers() -> dict[str, str]:
    """The app's workers that run in its own process, by the name its framework gives each: `{name: worker id}`."""
    try:
        named = json.loads(os.environ.get("ALK_WORLD_DOOR_WORKERS", "{}"))
    except ValueError:
        return {}
    if not isinstance(named, dict):
        return {}
    return {str(name): str(worker) for name, worker in named.items() if name and worker}


def stop_at_deadline(run: Any, agent_argument: str, named: dict[str, str], unnamed: str = "") -> Any:
    """`run` with a worker's run cancelled once the worker passes its deadline; any other agent's run, and one under
    the framework's default name `unnamed`, is unchanged."""
    signature = inspect.signature(run)

    @functools.wraps(run)
    async def stopping(*args: Any, **kwargs: Any) -> Any:
        try:
            agent = signature.bind_partial(*args, **kwargs).arguments.get(agent_argument)
        except TypeError:
            agent = None
        name = str(getattr(agent, "name", "") or "")
        worker = named.get(name) if name != unnamed else None
        answer = await asyncio.to_thread(_post, "/worker_deadline", {"worker": worker}) if worker else None
        remaining = (answer or {}).get("remaining")
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
            return await run(*args, **kwargs)
        if remaining <= 0:
            # Already past its deadline: the stop is claimed before the run is scheduled, so a run with no await in it
            # never finishes first. Nothing ran, so it is stopped.
            claim = await asyncio.to_thread(_post, "/worker_stop", {"worker": worker}) or {}
            if claim.get("stop") is not True:
                return await run(*args, **kwargs)
            await asyncio.to_thread(_post, "/worker_stop_end", {"id": claim.get("id"), "stopped": True})
            raise WorkerStopped(f"{worker} was stopped at its deadline")
        task = asyncio.ensure_future(run(*args, **kwargs))
        try:
            done, _ = await asyncio.wait({task}, timeout=remaining)
            if task in done:
                return task.result()
            # Claimed before the cancel: once the call has sealed its stops, the worker runs on.
            claim = await asyncio.to_thread(_post, "/worker_stop", {"worker": worker}) or {}
            if claim.get("stop") is not True:
                return await task
            task.cancel()
            await asyncio.wait({task}, timeout=_CANCEL_SECONDS)
            stopped = task.cancelled()
            await asyncio.to_thread(_post, "/worker_stop_end", {"id": claim.get("id"), "stopped": stopped})
        except asyncio.CancelledError:
            task.cancel()
            raise
        if not stopped:
            # The run did not end at its cancel: it is not stopped, and what it returns stands.
            return await task
        raise WorkerStopped(f"{worker} was stopped at its deadline")

    setattr(stopping, _STOPS, True)
    return stopping


def _stop_workers_in(module: Any, named: dict[str, str]) -> None:
    for module_name, owner_name, method, agent_argument, unnamed in WORKER_RUNS:
        if module.__name__ != module_name:
            continue
        owner = getattr(module, owner_name, None)
        raw = inspect.getattr_static(owner, method, None) if owner is not None else None
        bound = isinstance(raw, (classmethod, staticmethod))
        function = raw.__func__ if isinstance(raw, (classmethod, staticmethod)) else raw
        if not inspect.iscoroutinefunction(function) or getattr(function, _STOPS, False):
            continue
        stopping = stop_at_deadline(function, agent_argument, named, unnamed)
        setattr(owner, method, type(raw)(stopping) if bound else stopping)


class _AfterLoad(importlib.abc.Loader):
    """Loads a module as Python would, then puts the worker stop on the run it holds."""

    def __init__(self, original: Any, named: dict[str, str]) -> None:
        self.original = original
        self.named = named

    def create_module(self, spec: Any) -> Any:
        return self.original.create_module(spec) if hasattr(self.original, "create_module") else None

    def exec_module(self, module: Any) -> None:
        self.original.exec_module(module)
        _stop_workers_in(module, self.named)


class _WorkerRunFinder(importlib.abc.MetaPathFinder):
    """Finds the modules that run a framework's agents through `sys.path`, and loads them with the worker stop on that
    run; a module only another finder on `sys.meta_path` can load (an editable install's own) runs without it."""

    def __init__(self, named: dict[str, str]) -> None:
        self.named = named

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname not in {one[0] for one in WORKER_RUNS}:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or spec.loader is None:
            return spec
        spec.loader = _AfterLoad(spec.loader, self.named)
        return spec


def stop_workers(named: dict[str, str]) -> None:
    """Stop each named worker's run at its deadline, in modules already loaded and in those loaded later."""
    if not named:
        return
    for module_name, *_ in WORKER_RUNS:
        loaded = sys.modules.get(module_name)
        if loaded is not None:
            _stop_workers_in(loaded, named)
    sys.meta_path.insert(0, _WorkerRunFinder(named))


def module_started_from_file(
    modules: typing.Iterable[str], script: str, *tiers: typing.Iterable[str]
) -> str | None:
    """The bound module whose file `script` is, or None: run from its file as
    `__main__`, it never goes through the door's import hook.

    The tool-trace hook's rule for a `__main__` frame (`matches_module` in
    livekit_tool_trace_bootstrap.py): the module's dotted name as a path with
    `.py`, resolved, equal to the file resolved. That hook resolves under the
    working directory only; here the folders of each of `tiers` are tried, nearest
    first (`_names_file`), since Python finds the module under any folder on its
    path, and a package's `__init__.py` is its file too. The two files are installed
    apart, so neither can import the other's copy."""
    if not script or script.startswith("-"):
        return None
    try:
        started = Path(script).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    folders = [list(tier) for tier in tiers]
    for module in modules:
        if _names_file(module, started, folders):
            return module
    return None


def _names_file(
    module: str, file: Path, tiers: typing.Iterable[typing.Iterable[str]]
) -> bool:
    """Whether `file`, resolved, is the file `module` names: its own `.py` file or
    its package's `__init__.py`, under a folder of the first of `tiers` where the
    name is that file or names a file that exists. A name Python finds near the
    working directory is matched to that file alone, never to a file further out
    whose path happens to spell the same name."""
    parts = module.split(".")
    for bases in tiers:
        exists = False
        for base in bases:
            try:
                named = Path(base, *parts)
                for declared in (named.with_suffix(".py"), named / "__init__.py"):
                    if declared.resolve() == file:
                        return True
                    exists = exists or declared.is_file()
            except (OSError, RuntimeError, TypeError, ValueError):
                # An odd module name or path entry is no match, never an error.
                continue
        if exists:
            return False
    return False


def _naming_tiers(
    roots: typing.Sequence[str],
    path: typing.Sequence[str],
    above: typing.Sequence[str],
) -> list[list[str]]:
    """Where a bound module's name is looked up, nearest first: the roots, their
    `src` folders (the source check's order), `sys.path` (`path`), then each folder
    above the working directory and its `src`, nearest first."""
    tiers = [list(roots), [os.path.join(root, "src") for root in roots], list(path)]
    for folder in above:
        tiers.extend(([folder], [os.path.join(folder, "src")]))
    return tiers


def _absolute(folder: str) -> str:
    """`folder` made absolute against the working directory now, so a later change
    of directory does not move it; as given when that directory can't be read."""
    try:
        return os.path.abspath(folder)
    except OSError:
        return folder


def _working_parents() -> list[str]:
    """The folders above the working directory, where a module named from a folder
    above the one the agent starts in is rooted."""
    try:
        return [str(folder) for folder in Path.cwd().parents]
    except OSError:
        return []


def _main_script() -> str:
    """The file this process runs as `__main__`, as it was given; `-m` or `-c` for
    those starts. Read while `sitecustomize` runs, before `__main__` has a file."""
    argv = getattr(sys, "argv", None) or [""]
    if argv[0]:
        return str(argv[0])
    return str(getattr(sys.modules.get("__main__"), "__file__", "") or "")


def _announce() -> None:
    """Under route mode: write the mark the runner waits for, from outside this
    process, before it sends the first turn. A mark that cannot be written leaves
    the runner refusing the run."""
    if not MARK:
        return
    try:
        with open(MARK, "a", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
    except OSError:
        pass


def install() -> bool:
    """Put the door in front of the bound tools; False when there is no door or nothing to bind."""
    if not URL:
        return False
    modules = bindings()
    if not modules:
        return False
    script = _main_script()
    # Where a bound module's name is rooted besides `sys.path`: the working directory
    # and the script's folder, both made absolute now, so a server that changes
    # directory before it imports the app (gunicorn --chdir) does not move them.
    roots = list(dict.fromkeys((_absolute(""), _absolute(os.path.dirname(script)))))
    # The folders above the working directory, for a module named from one; each is
    # read only for a name no nearer folder finds (`_names_file`).
    above = _working_parents()
    if ROUTE == "mcp":
        started = module_started_from_file(
            modules, script, *_naming_tiers(roots, sys.path, above)
        )
        if started is not None:
            # Run from its file, the module's tools would run their own bodies
            # against the agent's backend: the process stops before any can.
            sys.stderr.write(
                f"world door hook: {started} is started from its file, "
                "so its tools cannot be routed\n"
            )
            sys.stderr.flush()
            os._exit(1)
    for name, targets in modules.items():
        loaded = sys.modules.get(name)
        if loaded is not None:
            missed = set(targets) - _patch_attributes(loaded, targets)
            if ROUTE == "mcp" and missed:
                raise ImportError(
                    f"the world's door cannot reach {', '.join(sorted(missed))}",
                    name=name,
                )
    sys.meta_path.insert(0, _DoorFinder(modules, roots, above))
    stop_workers(workers())
    if ROUTE == "mcp":
        _announce()
    return True
