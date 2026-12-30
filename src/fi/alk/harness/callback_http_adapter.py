"""HTTP bridge embedded into hosted bundles for Python callable entrypoints.

The bundle producer serializes this module into the process command.  It uses only the standard
library plus the submitted agent's own optional ``fi.simulate`` dependency, so repositories with
either a canonical ``agent_callback(agent_input)`` or a generalized ``module:function`` /
``pkg.mod:Class.method`` entrypoint can run without modification. That published
``fi.simulate`` may predate ``fi.simulate.agent.content``, so ``_text_of`` below is a
private copy of it, not an import.
"""

from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import copy
import dataclasses
import importlib
import inspect
import json
import math
import os
import sys
import textwrap
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Literal, get_args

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
_FALLBACK_PROMPT_PARAMS = ("user_prompt",)
_MESSAGES_PARAMS = ("messages", "history", "conversation")
_THREAD_PARAMS = ("thread_id", "session_id", "conversation_id")
_PAYLOAD_PARAMS = ("payload", "request", "state", "data")


HAYHOOKS_RUN_METHODS = (
    "run_chat_completion",
    "run_chat_completion_async",
    "run_api",
    "run_api_async",
)
HAYHOOKS_API_METHODS = frozenset({"run_api", "run_api_async"})
HAYHOOKS_CHAT_METHODS = frozenset({"run_chat_completion", "run_chat_completion_async"})
_HAYHOOKS_MODEL = "default"


def _hayhooks_base(cls: type) -> type | None:
    """The Hayhooks ``BasePipelineWrapper`` that ``cls`` subclasses, by module and name, or None."""
    for base in cls.__mro__[1:]:
        if (
            base.__name__ == "BasePipelineWrapper"
            and base.__module__.partition(".")[0] == "hayhooks"
        ):
            return base
    return None


def _hayhooks_run_methods(cls: type) -> tuple[str, ...]:
    """The run methods a Hayhooks wrapper overrides; none for any other class."""
    base = _hayhooks_base(cls)
    if base is None:
        return ()
    return tuple(
        name
        for name in HAYHOOKS_RUN_METHODS
        if getattr(cls, name, None) is not getattr(base, name, None)
    )


def _is_zero_arg_callable(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    for param in params:
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if param.default is inspect.Parameter.empty:
            return False
    return True


def _run_hayhooks_setup(instance: Any) -> None:
    """Call a Hayhooks wrapper's zero-arg ``setup()``, as Hayhooks does before any run method."""
    base = _hayhooks_base(type(instance))
    if base is None:
        return
    if getattr(type(instance), "setup", None) is getattr(base, "setup", None):
        return
    setup = getattr(instance, "setup", None)
    if not callable(setup) or not _is_zero_arg_callable(setup):
        return
    result = setup()
    if inspect.isawaitable(result):
        if LOOP is not None and not LOOP.is_running():
            LOOP.run_until_complete(result)
        else:
            asyncio.run(result)


def _stream_piece(item: Any) -> str | None:
    """The answer text one Hayhooks stream item adds, or None when it is not a piece.

    Haystack's ``StreamingChunk`` has no ``type``. A dict or a message with a speaker is a whole
    record, never a piece.
    """
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping) or _role(item) is not None:
        return None
    if _field(item, "type") is not None:
        return _stream_answer_text(item) or None
    content = getattr(item, "content", None)
    return content if isinstance(content, str) else None


def _collect_stream_text(items: list[Any]) -> Any:
    """A stream's pieces joined, or its last item when it has none, as for any other stream."""
    pieces = [piece for item in items if (piece := _stream_piece(item)) is not None]
    if pieces:
        return "".join(pieces)
    return items[-1] if items else ""


def _read_hayhooks_result(result: Any) -> Any:
    """A run method's result, a stream read to its end; a coroutine when it must be awaited."""
    if inspect.isgenerator(result):
        return _collect_stream_text(list(result))
    if inspect.isasyncgen(result) or inspect.isawaitable(result):
        return _await_hayhooks_result(result)
    return result


class _UnfillableCallableError(TypeError):
    """Raised before the call, when the payload cannot fill a callable's required parameters."""

    def __init__(
        self, message: str, callable_name: str, missing: tuple[str, ...] = ()
    ) -> None:
        super().__init__(message)
        self.report = {"callable": callable_name, "missing": list(missing)}


async def _await_hayhooks_result(result: Any) -> Any:
    while inspect.isawaitable(result):
        result = await result
    if inspect.isasyncgen(result):
        return _collect_stream_text([item async for item in result])
    if inspect.isgenerator(result):
        return _collect_stream_text(list(result))
    return result


def _hayhooks_method_name(method: Any, method_name: str | None = None) -> str:
    """Resolve the Hayhooks run-method name, preferring an explicit lookup name."""
    if method_name in HAYHOOKS_RUN_METHODS:
        return method_name
    raw = getattr(method, "__name__", None)
    return raw if isinstance(raw, str) else ""


_HAYHOOKS_CHAT_META_PARAMS = ("model", "body")


def plan_hayhooks_call(
    method: Any,
    payload: dict[str, Any],
    method_name: str | None = None,
    *,
    probe: bool = False,
    strict: bool = False,
) -> tuple[list[Any], dict[str, Any], Literal["message", "guess", "none"]] | None:
    """Build ``(pos_args, kw_args, tier)`` for a Hayhooks method, or ``None``.

    ``tier`` is ``"message"`` when a recognised slot (``messages`` in the chat branch,
    ``AgentInput``, or a parameter matched by ``_match_introspection_params``) receives
    the user's message, ``"guess"`` when an unrecognised first positional parameter
    outside ``model``/``body``/``_THREAD_PARAMS`` receives it, and ``"none"`` otherwise.
    Non-chat methods always return ``"message"``.
    """
    name = _hayhooks_method_name(method, method_name)
    is_chat = name in HAYHOOKS_RUN_METHODS and "chat_completion" in name
    try:
        sig = inspect.signature(method)
    except (TypeError, ValueError):
        utterance, _, _ = _utterance_and_messages(payload)
        arg = (
            None
            if probe
            else (_build_agent_input(payload) if AgentInput is not None else utterance)
        )
        return [arg], {}, "none" if is_chat else "message"
    params = sig.parameters
    param_list = list(params.values())
    takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in param_list)
    if is_chat and "messages" in params:
        _, messages, _ = _utterance_and_messages(payload)
        arguments: dict[str, Any] = {"model": _HAYHOOKS_MODEL, "messages": messages}
        arguments["body"] = {**arguments, "stream": False}
        pos_args: list[Any] = []
        kw_args = {
            arg: arguments[arg] for arg in arguments if takes_any or arg in params
        }
        use_chat_branch = True
    else:
        pos_args, kw_args = _plan_introspection_call(sig, method, payload, probe=probe)
        use_chat_branch = False
    try:
        bound = sig.bind(*pos_args, **kw_args)
    except TypeError as exc:
        if not strict:
            return None
        label = repr(name) if name else repr(method)
        missing: list[str] = []
        try:
            partial = sig.bind_partial(*pos_args, **kw_args)
        except TypeError:
            detail = str(exc)
        else:
            missing = [
                p.name
                for p in param_list
                if _is_required_param(p) and p.name not in partial.arguments
            ]
            detail = ", ".join(repr(n) for n in missing) if missing else str(exc)
        raise _UnfillableCallableError(
            f"cannot satisfy required parameters of {label}: {detail}",
            name,
            tuple(missing),
        ) from None
    tier: Literal["message", "guess", "none"]
    if not is_chat or use_chat_branch:
        tier = "message"
    elif (
        _wants_agent_input(method, param_list)
        or _match_introspection_params(param_list)[1]
    ):
        tier = "message"
    elif pos_args and len(bound.arguments) == 1:
        first_name = next(iter(bound.arguments))
        if (
            params[first_name].kind is inspect.Parameter.VAR_POSITIONAL
            or first_name in _HAYHOOKS_CHAT_META_PARAMS
            or first_name in _THREAD_PARAMS
        ):
            tier = "none"
        else:
            tier = "guess"
    else:
        tier = "none"
    return pos_args, kw_args, tier


def _ast_leaf_name(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return expr.id if isinstance(expr, ast.Name) else None


def is_stub_hayhooks_method(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether a method's source only refuses or does nothing: abstract, empty, or NotImplementedError."""
    if any(_ast_leaf_name(dec) == "abstractmethod" for dec in fn.decorator_list):
        return True
    body = list(fn.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body:
        return True
    if all(
        isinstance(stmt, ast.Pass)
        or (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and stmt.value.value is Ellipsis
        )
        for stmt in body
    ):
        return True
    if len(body) == 1 and isinstance(body[0], ast.Raise) and body[0].exc is not None:
        exc = body[0].exc
        target = exc.func if isinstance(exc, ast.Call) else exc
        return _ast_leaf_name(target) == "NotImplementedError"
    return False


def _has_stub_source(method: Any) -> bool:
    try:
        body = ast.parse(textwrap.dedent(inspect.getsource(method))).body
    except (OSError, SyntaxError, TypeError):
        return False
    return (
        bool(body)
        and isinstance(body[0], (ast.FunctionDef, ast.AsyncFunctionDef))
        and is_stub_hayhooks_method(body[0])
    )


def _hayhooks_history_method(instance: Any) -> str | None:
    """The first overridden chat method, bound to ``instance``, that takes ``messages``, or None."""
    for name in _hayhooks_run_methods(type(instance)):
        method = getattr(instance, name, None)
        if (
            name not in HAYHOOKS_CHAT_METHODS
            or getattr(method, "__self__", None) is not instance
        ):
            continue
        try:
            takes_messages = "messages" in inspect.signature(method).parameters
        except (TypeError, ValueError):
            continue
        if (
            takes_messages
            and not _has_stub_source(method)
            and plan_hayhooks_call(method, PROBE_PAYLOAD, name, probe=True)
            is not None
        ):
            return name
    return None


def _call_hayhooks_method(
    method: Any, payload: dict[str, Any], method_name: str | None = None
) -> Any:
    """Call a run method; a chat one gets Hayhooks' ``model``, ``messages`` and ``body``."""
    plan = plan_hayhooks_call(method, payload, method_name, strict=True)
    if plan is None:
        label = _hayhooks_method_name(method, method_name)
        raise _UnfillableCallableError(
            f"cannot satisfy required parameters of {repr(label) if label else repr(method)}",
            label,
        )
    pos_args, kw_args, _ = plan
    return method(*pos_args, **kw_args)


def _adapt_hayhooks_method(method: Any, method_name: str | None = None) -> Any:
    """A bound Hayhooks run method as a one-payload callable; anything else unchanged."""
    name = _hayhooks_method_name(method, method_name)
    if (
        name not in HAYHOOKS_RUN_METHODS
        or _hayhooks_base(type(getattr(method, "__self__", None))) is None
    ):
        return method

    def _invoke_hayhooks_method(payload: dict[str, Any]) -> Any:
        return _read_hayhooks_result(
            _call_hayhooks_method(method, payload, method_name=name)
        )

    return _invoke_hayhooks_method


def _instantiate_class(cls: type, target: str) -> Any:
    try:
        instance = cls()
    except TypeError as exc:
        raise RuntimeError(
            f"callback entrypoint {target!r} requires constructor arguments for "
            f"{cls.__name__}.__init__ ({exc}); cannot auto-instantiate without arguments. "
            "If the repository provides a CLI entrypoint, use interface.kind='command' "
            "with runtime.command instead of kind='callable'"
        ) from exc
    _run_hayhooks_setup(instance)
    return instance


# --- begin text_of (kept identical in agent/content.py and the hosted adapters) ---
_TEXT_KINDS = ("text", "output_text")
_ENVELOPE_KINDS = (
    "ai",
    "AIMessageChunk",
    "human",
    "tool",
    "system",
    "user",
    "assistant",
    "message",
    "chat",
)
# A streamed chunk of a type the customer chose is answer text only when its type is one of these,
# compared without regard to case, "-" or "_". Any other type, dotted or not, gives nothing.
_STREAM_ANSWER_TYPES = frozenset(
    (
        "token",
        "text",
        "delta",
        "chunk",
        "content",
        "answer",
        "output",
        "outputtext",
        "textdelta",
        "messagedelta",
        "tokendelta",
        "textmessagecontent",
        "textmessagechunk",
    )
)
_STREAM_ANSWER_FIELDS = ("content", "text", "delta")
# Message types whose ``content`` is what a speaker said. AutoGen's name the speaker in
# ``source`` and carry no ``role``.
_SPOKEN_KINDS = ("TextMessage", "MultiModalMessage", "StopMessage", "final_answer")
_CHAT_ROLES = frozenset(("assistant", "user", "system", "tool", "developer", "model"))
# Roles the agent speaks in; any other role is another speaker.
_AGENT_ROLES = ("assistant", "model", "ai")
_REPLY_ITEM_KINDS = frozenset(
    _TEXT_KINDS
    + _ENVELOPE_KINDS
    + _SPOKEN_KINDS
    + (
        "refusal",
        "thinking",
        "redacted_thinking",
        "reasoning",
        "reasoning_content",
        "tool_use",
        "server_tool_use",
        "tool_result",
        "image",
    )
)
_MISSING = object()
_MOST_DEPTH = 32


def _field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _stream_answer_text(chunk: Any) -> str:
    """Text of a streamed chunk whose undotted type is on the answer list, else ``""``.

    The text is the first of ``content``, ``text`` and ``delta`` that is a string. A thought, a
    status, a tool result, a provider event (its type has a dot) or any unlisted type gives
    nothing, so only what a reader positively knows is answer text reaches the transcript.
    """
    kind = _field(chunk, "type")
    if not isinstance(kind, str) or "." in kind or _said_by_another(chunk):
        return ""
    if kind.replace("-", "").replace("_", "").lower() not in _STREAM_ANSWER_TYPES:
        return ""
    for name in _STREAM_ANSWER_FIELDS:
        value = _field(chunk, name)
        if isinstance(value, str):
            return value
    return ""


def _is_text_block(block: Any) -> bool:
    kind = _field(block, "type")
    return kind in _TEXT_KINDS or (
        kind is None
        and isinstance(_field(block, "text"), str)
        and _field(block, "thought") is not True
    )


def _block_text(block: Any, depth: int = 0) -> str:
    """Answer text of one content block; "" for any block that is not answer text."""
    kind = _field(block, "type")
    if _is_text_block(block):
        text = _field(block, "text")
        if isinstance(text, dict):
            text = text.get("value")
        return text if isinstance(text, str) else ""
    if kind == "refusal":
        refusal = _field(block, "refusal")
        return refusal if isinstance(refusal, str) else ""
    if _is_message(block):
        return _text_of(_field(block, "content"), depth + 1)
    return ""


def _role(item: Any) -> Any:
    """An item's ``role`` in lower case, or None when it has no string role."""
    role = _field(item, "role")
    return role.lower() if isinstance(role, str) else None


def _said_by_another(item: Any) -> bool:
    """Said by the caller, the system, a tool or any speaker but the agent, going by its
    ``role`` (any role other than an agent's) or its ``source``."""
    role = _role(item)
    if role is not None and role not in _AGENT_ROLES:
        return True
    return _field(item, "source") == "user"


def _is_caller_turn(item: Any) -> bool:
    """A message of the caller, by its role, its type, or an AutoGen ``source``."""
    return (
        _role(item) in ("user", "human")
        or _field(item, "type") in ("human", "user")
        or (_role(item) is None and _field(item, "source") == "user")
    )


def _after_the_caller(items: Any) -> Any:
    """The items after the caller's last message: this turn's, never an earlier exchange's."""
    start = 0
    for index, item in enumerate(items):
        if _is_caller_turn(item):
            start = index + 1
    return items[start:]


def _has_content(item: Any) -> bool:
    if isinstance(item, dict):
        return "content" in item
    return hasattr(item, "content")


def _turn_text(turn: Any, depth: int) -> str:
    """Text of one agent turn; a turn with no ``content`` says nothing, never its printed form."""
    return _text_of(turn, depth) if _has_content(turn) else ""


def _is_spoken_by_the_agent(item: Any) -> bool:
    return _field(item, "type") in _SPOKEN_KINDS and not _said_by_another(item)


def _is_message(item: Any) -> bool:
    """An assistant message: an ``ai`` or agent-spoken one, or a ``role: assistant`` untyped block."""
    kind = _field(item, "type")
    if kind in ("ai", "AIMessageChunk") or _is_spoken_by_the_agent(item):
        return True
    if kind not in (None, "message", "chat"):
        return False
    # A Gemini ``Content`` (role ``model``, its text in ``parts``) is read by its own reader.
    role = _role(item)
    return role == "assistant" or (role in _AGENT_ROLES and _has_content(item))


def _is_agent_turn(item: Any) -> bool:
    """A message the agent said, by its role, its type, or a spoken type and its speaker."""
    kind = _field(item, "type")
    return (
        _role(item) in _AGENT_ROLES
        or kind in ("ai", "AIMessageChunk", "assistant")
        or _is_spoken_by_the_agent(item)
    )


def _is_reply_item(value: Any) -> bool:
    """A message or a block by its own ``role``, ``type`` or ``thought`` flag."""
    role = _field(value, "role")
    kind = _field(value, "type")
    return (
        (isinstance(role, str) and role in _CHAT_ROLES)
        or (isinstance(kind, str) and kind in _REPLY_ITEM_KINDS)
        or _field(value, "thought") is True
    )


def _is_history_item(item: Any) -> bool:
    """A chat message by its ``type`` or ``role``, whoever said it."""
    role, kind = _field(item, "role"), _field(item, "type")
    return (isinstance(kind, str) and kind in _ENVELOPE_KINDS + _SPOKEN_KINDS) or (
        isinstance(role, str) and role in _CHAT_ROLES
    )


def _is_block_or_message(item: Any) -> bool:
    role, kind = _field(item, "role"), _field(item, "type")
    if (isinstance(kind, str) and kind in _REPLY_ITEM_KINDS) or (
        isinstance(role, str) and role in _CHAT_ROLES
    ):
        return True
    # Untyped provider blocks that carry thinking: a Gemini thought part, a Bedrock reasoning block.
    return kind is None and (
        _field(item, "thought") is True or _field(item, "reasoningContent") is not None
    )


def _is_untyped_text(item: Any) -> bool:
    return _field(item, "type") is None and isinstance(_field(item, "text"), str)


def _stream_event_text(chunk: Any) -> Any:
    """Answer text of a stream event; None when ``chunk`` is a message or has no ``type``.

    Anthropic raw events and OpenAI Responses events carry thinking, signatures, tool input
    and bookkeeping next to the answer. Only ``response.output_text.delta`` and a
    ``content_block_delta`` holding a listed delta give text. An agent message kind (and a chunk with
    no string ``type``) is left to the caller's key lookup; a tool, user, human or system chunk
    gives ``""``. Any other typed event gives the
    string of a listed answer type (``_stream_answer_text``), else ``""``, never its JSON.
    """
    kind = _field(chunk, "type")
    if not isinstance(kind, str):
        return None
    if kind == "content_block_delta":
        return _stream_event_text(_field(chunk, "delta")) or ""
    if kind == "response.output_text.delta":
        value = _field(chunk, "delta")
        return value if isinstance(value, str) else ""
    if kind in ("tool", "user", "human", "system"):
        return ""  # a message of the caller or of a tool, never the agent's answer
    if kind == "refusal" or kind in _ENVELOPE_KINDS or kind in _SPOKEN_KINDS:
        return "" if _said_by_another(chunk) else None
    return _stream_answer_text(chunk)


def _text_of(content: Any, depth: int = 0) -> str:
    """Keep only the answer text of a reply.

    Extended-thinking models return a list of blocks (``thinking``, ``text``, ...). Answer
    blocks are kept in order. Typed text blocks (``text``, ``output_text``) that sit next to
    each other are joined with ``""``, because one answer can be split across several of them.
    Every other pair of pieces, plain strings and blocks with no ``type`` (a Bedrock Converse
    ``{"text": ...}``, a Gemini part), is joined with ``" "``. A list holding assistant messages is a history: only its last assistant message
    after the caller's last message counts (``AIMessage``, ``{"role": "assistant",
    "content"}``), and its content is joined as above; with none there, it gives ``""``. Any other block (thinking, redacted_thinking, tool_use, tool_result, image,
    unknown) gives ``""``, never its repr, and a typed block is never unwrapped as a message.
    A message inside a message is read down to ``_MOST_DEPTH`` levels; anything nested deeper
    gives ``""``.
    """
    if depth > _MOST_DEPTH:
        return ""
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if isinstance(content, (list, tuple)):
        if any(_is_message(item) for item in content):
            # A list of messages: the agent's last one after the caller's last message.
            for item in reversed(_after_the_caller(content)):
                if _is_message(item):
                    return _block_text(item, depth)
            return ""
        text = ""
        after_typed = False
        for item in content:
            typed = not isinstance(item, str) and _field(item, "type") is not None
            piece = item if isinstance(item, str) else _block_text(item, depth)
            if not piece:
                if not isinstance(item, str) and not _is_text_block(item):
                    after_typed = False
                continue
            if text and not (typed and after_typed):
                text += " "
            text += piece
            after_typed = typed
        return text
    kind = _field(content, "type")
    if kind in _TEXT_KINDS or kind == "refusal":
        return _block_text(content, depth)
    if kind in ("human", "tool", "system", "user") or _said_by_another(content):
        return ""  # one message of the caller, the system or a tool is never the agent's reply
    if isinstance(kind, str) and kind not in _ENVELOPE_KINDS:
        if not _is_spoken_by_the_agent(content):
            return ""
    if (
        isinstance(content, dict)
        and "content" not in content
        and isinstance(content.get("messages"), list)
        and content["messages"]
    ):
        # Only the agent's own turn is its reply: never the caller's words or a tool's output.
        messages = content["messages"]
        turns = [item for item in _after_the_caller(messages) if _is_agent_turn(item)]
        if turns:
            return _turn_text(turns[-1], depth + 1)
        if any(_is_history_item(item) or _is_agent_turn(item) for item in messages):
            return ""
        return _text_of(messages[-1], depth + 1)
    if isinstance(content, dict):
        inner = content.get("content", _MISSING)
    else:
        inner = getattr(content, "content", _MISSING)
    if inner is not _MISSING:
        return _text_of(inner, depth + 1)
    if isinstance(kind, str):
        return ""
    return str(content)


# --- end text_of ---


DEFAULT_MAX_THREADS = 256


def _read_max_threads() -> int:
    raw = os.environ.get("ALK_CALLBACK_MAX_THREADS")
    if raw is None:
        return DEFAULT_MAX_THREADS
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        # A typo must not remove the limit: keep the default and say so.
        print(
            f"callback_max_threads_invalid value={raw!r} using={DEFAULT_MAX_THREADS}",
            file=sys.stderr,
            flush=True,
        )
        return DEFAULT_MAX_THREADS
    return value


# Read once: the most threads a wrapped framework agent keeps its own state for.
MAX_THREADS: int = _read_max_threads()


def _spoken(role: str, content: Any) -> list[dict[str, str]]:
    """One turn's words as a message, or nothing for a turn with no text."""
    text = _extract_content_blocks(content or "").strip()
    return [{"role": role, "content": text}] if text else []


def _split_turn(payload: dict[str, Any]) -> tuple[str, list[dict[str, str]], str]:
    """The caller's new words, what both sides said before them, and the thread."""
    utterance, messages, thread_id = _utterance_and_messages(payload)
    said: list[dict[str, str]] = []
    for message in messages:
        if _is_caller_turn(message):
            said += _spoken("user", message.get("content"))
        elif _is_agent_turn(message):
            said += _spoken("assistant", message.get("content"))
    if said and said[-1:] == _spoken("user", utterance):
        said.pop()
    return utterance, said, thread_id.strip()


class _ThreadStates:
    """A framework agent's own state after each thread's last two turns.

    The kit's messages hold what was said, not the agent's tool calls, its context or the agent
    a handoff left in charge. A state is given back only for exactly the conversation it was
    saved after; for any other, the history is rebuilt from the messages. Two turns are kept so
    that a turn sent again starts from the state before it, not from its first attempt.
    """

    def __init__(self) -> None:
        self._threads: dict[str, list[tuple[list[dict[str, str]], Any]]] = {}

    def after(self, thread_id: str, said: list[dict[str, str]]) -> Any:
        for saved_said, state in self._threads.get(thread_id, ()):
            if saved_said == said:
                return state
        return None

    def save(
        self,
        thread_id: str,
        said: list[dict[str, str]],
        utterance: str,
        reply: str,
        state: Any,
    ) -> None:
        if not thread_id:
            return
        before = [turn for turn in self._threads.pop(thread_id, ()) if turn[0] == said]
        while len(self._threads) >= MAX_THREADS:
            del self._threads[next(iter(self._threads))]
        now_said = [*said, *_spoken("user", utterance), *_spoken("assistant", reply)]
        self._threads[thread_id] = [*before, (now_said, state)]


def _default_schema_instance(schema: Any) -> Any:
    """Construct ``schema()`` when ``schema`` is a zero-arg dataclass or Pydantic BaseModel."""
    if not isinstance(schema, type):
        return None
    is_supported = dataclasses.is_dataclass(schema)
    if not is_supported:
        try:
            from pydantic import BaseModel

            is_supported = issubclass(schema, BaseModel)
        except Exception:  # noqa: BLE001 - pydantic optional or non-class schema
            is_supported = False
    if not is_supported:
        return None
    try:
        return schema()
    except Exception:  # noqa: BLE001 - required fields or validation prevent zero-arg defaults
        return None


def _is_loaded_instance(obj: Any, module_name: str, class_name: str) -> bool:
    """Whether ``obj`` is an instance of a class of a module the entrypoint has imported."""
    cls = getattr(sys.modules.get(module_name), class_name, None)
    return isinstance(cls, type) and isinstance(obj, cls)


def _is_pydantic_ai_agent(obj: Any) -> bool:
    return _is_loaded_instance(
        obj, "pydantic_ai.agent", "AbstractAgent"
    ) or _is_loaded_instance(obj, "pydantic_ai", "Agent")


def _is_pydantic_ai_framework_method(obj: Any, method_name: str) -> bool:
    """Whether ``method_name`` on ``obj`` comes from a ``pydantic_ai`` class."""
    if method_name in getattr(obj, "__dict__", ()):
        return False
    for cls in type(obj).__mro__:
        if method_name in cls.__dict__:
            return cls.__module__.partition(".")[0] == "pydantic_ai"
    return False


def _pydantic_ai_method_accepts_history(method: Any) -> bool:
    """Whether ``method`` accepts a positional prompt and keyword ``message_history``."""
    if not callable(method):
        return False
    try:
        inspect.signature(method).bind("x", message_history=[])
    except (TypeError, ValueError):
        return False
    return True


def _is_framework_pydantic_ai_run(agent: Any, method_name: str = "run") -> bool:
    """Whether ``agent.<method_name>`` is Pydantic AI's own method or binds ``("x", message_history=[])``."""
    if _is_pydantic_ai_framework_method(agent, method_name):
        return True
    return _pydantic_ai_method_accepts_history(getattr(agent, method_name, None))


def _pydantic_ai_history(
    agent: Any, said: list[dict[str, str]], target: Any = None
) -> dict[str, Any]:
    """The run arguments that continue what was said.

    Pydantic AI leaves the agent's ``system_prompt`` out of a run that is given a history, so it
    is put back: by the framework's own capability, or before 1.86 from the agent's fixed prompts.
    """
    if not said:
        return {}
    try:
        messages = importlib.import_module("pydantic_ai.messages")
    except ImportError:
        return {}
    history: list[Any] = [
        messages.ModelRequest(parts=[messages.UserPromptPart(content=turn["content"])])
        if turn["role"] == "user"
        else messages.ModelResponse(parts=[messages.TextPart(content=turn["content"])])
        for turn in said
    ]
    run_method = agent.run if target is None else target
    try:
        has_capabilities = "capabilities" in inspect.signature(run_method).parameters
    except (TypeError, ValueError):
        has_capabilities = False
    if has_capabilities:
        try:
            reinject = importlib.import_module(
                "pydantic_ai.capabilities"
            ).ReinjectSystemPrompt
        except (ImportError, AttributeError):
            reinject = None
        if reinject is not None:
            return {
                "message_history": history,
                "capabilities": [reinject()],
            }
    # Pydantic AI < 1.86 (before pydantic_ai.capabilities.ReinjectSystemPrompt) exposes
    # static system_prompt values only on the private _system_prompts attribute.
    prompts = [
        messages.SystemPromptPart(content=prompt)
        for prompt in getattr(agent, "_system_prompts", ())
    ]
    if prompts:
        history.insert(0, messages.ModelRequest(parts=prompts))
    return {"message_history": history}


def _wrap_pydantic_ai_agent(agent: Any, method_name: str = "run") -> Any:
    """Serve a Pydantic AI ``Agent``: each turn runs it on the conversation so far."""
    target = getattr(agent, method_name)
    try:
        run_params = inspect.signature(target).parameters
    except (TypeError, ValueError):
        run_params = {}
    accepts_conversation_id = "conversation_id" in run_params
    accepts_deps = "deps" in run_params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in run_params.values()
    )
    threads = _ThreadStates()

    def _prepare(
        payload: dict[str, Any],
    ) -> tuple[str, list[dict[str, str]], str, dict[str, Any], Any]:
        utterance, said, thread_id = _split_turn(payload)
        state = threads.after(thread_id, said)
        if state is None:
            kwargs = _pydantic_ai_history(agent, said, target=target)
            deps = _default_schema_instance(getattr(agent, "deps_type", None))
        else:
            kwargs = {"message_history": list(state[0])}
            deps = copy.copy(state[1])
        if deps is not None and accepts_deps:
            kwargs["deps"] = deps
        if thread_id and accepts_conversation_id:
            kwargs["conversation_id"] = thread_id
        return utterance, said, thread_id, kwargs, deps

    def _finish(
        result: Any,
        utterance: str,
        said: list[dict[str, str]],
        thread_id: str,
        deps: Any,
    ) -> dict[str, Any]:
        body = _json_body(result)
        all_messages = getattr(result, "all_messages", None)
        if callable(all_messages):
            state = (list(all_messages()), deps)
            threads.save(thread_id, said, utterance, body["content"], state)
        return body

    if method_name == "run_sync" and not inspect.iscoroutinefunction(target):

        def _run_pydantic_ai_sync(payload: dict[str, Any]) -> Any:
            utterance, said, thread_id, kwargs, deps = _prepare(payload)
            result = target(utterance, **kwargs)
            if inspect.isawaitable(result):

                async def _await_result() -> dict[str, Any]:
                    return _finish(await result, utterance, said, thread_id, deps)

                return _await_result()
            return _finish(result, utterance, said, thread_id, deps)

        return _run_pydantic_ai_sync

    async def _run_pydantic_ai_agent(payload: dict[str, Any]) -> dict[str, Any]:
        utterance, said, thread_id, kwargs, deps = _prepare(payload)
        result = target(utterance, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return _finish(result, utterance, said, thread_id, deps)

    return _run_pydantic_ai_agent


def _openai_agent_context_schema(agent: Any) -> type | None:
    """Infer a zero-arg constructible context schema from ``Agent[TContext]`` or its handoffs."""
    candidates: list[Any] = [agent]
    for item in getattr(agent, "handoffs", ()) or ():
        candidates.append(item)
        nested = getattr(item, "agent", None)
        if nested is None:
            ref = getattr(item, "_agent_ref", None)
            nested = ref() if callable(ref) else None
        if nested is not None:
            candidates.append(nested)
    for candidate in candidates:
        orig = getattr(candidate, "__orig_class__", None)
        if orig is None:
            continue
        for arg in get_args(orig):
            if _default_schema_instance(arg) is not None:
                return arg
    return None


def _wrap_openai_agent(root_agent: Any) -> Any:
    """Serve an OpenAI Agents SDK ``Agent``: each turn runs it on the conversation so far."""
    runner = importlib.import_module("agents").Runner
    context_schema = _openai_agent_context_schema(root_agent)
    threads = _ThreadStates()

    async def _run_openai_agent(payload: dict[str, Any]) -> dict[str, Any]:
        utterance, said, thread_id = _split_turn(payload)
        state = threads.after(thread_id, said)
        if state is None:
            agent, items = root_agent, said
            context = _default_schema_instance(context_schema)
        else:
            agent, items, context = state
            context = copy.copy(context)
        items = [*items, {"role": "user", "content": utterance}]
        result = await runner.run(agent, items, context=context)
        body = _json_body(result)
        state = (result.last_agent, result.to_input_list(), context)
        threads.save(thread_id, said, utterance, body["content"], state)
        return body

    return _run_openai_agent


def _adapt_entrypoint(obj: Any) -> Any:
    """Serve a framework's agent object, or its bound ``run`` or ``run_sync``; else ``obj``."""
    if callable(obj):
        owner = getattr(obj, "__self__", None)
        method_name = getattr(obj, "__name__", None)
        if method_name == "run" and _is_pydantic_ai_agent(owner):
            if _is_framework_pydantic_ai_run(owner, "run"):
                return _wrap_pydantic_ai_agent(owner, method_name="run")
            return obj
        if method_name == "run_sync" and _is_pydantic_ai_agent(owner):
            if _is_pydantic_ai_framework_method(
                owner, "run_sync"
            ) and _is_framework_pydantic_ai_run(owner, "run"):
                return _wrap_pydantic_ai_agent(owner, method_name="run")
            if _pydantic_ai_method_accepts_history(obj):
                return _wrap_pydantic_ai_agent(owner, method_name="run_sync")
            return obj
        return obj
    if _is_pydantic_ai_agent(obj):
        if _is_framework_pydantic_ai_run(obj, "run"):
            return _wrap_pydantic_ai_agent(obj, method_name="run")
        run_method = getattr(obj, "run", None)
        if callable(run_method):
            return run_method
        return obj
    if _is_loaded_instance(obj, "agents", "Agent"):
        return _wrap_openai_agent(obj)
    return obj


class _CallbackNotCallableError(RuntimeError):
    """Raised when the resolved callback entrypoint object is not callable."""


def _parse_callback_entrypoint(target: str) -> tuple[str, list[str]] | None:
    """Split ``module:attr.path`` into ``(module_name, parts)``, or None when malformed."""
    module_name, separator, attribute = target.partition(":")
    if not separator or not module_name or not attribute:
        return None
    parts = [part for part in attribute.split(".") if part]
    if not parts:
        return None
    return module_name, parts


def _load_callback() -> Any:
    target = os.environ["ALK_CALLBACK_ENTRYPOINT"]
    parsed = _parse_callback_entrypoint(target)
    if parsed is None:
        raise RuntimeError(f"invalid ALK_CALLBACK_ENTRYPOINT: {target!r}")
    module_name, parts = parsed
    bound_name: str | None = parts[-1]
    try:
        obj: Any = importlib.import_module(module_name)
        parent: Any = None
        for part in parts:
            parent = obj
            obj = getattr(obj, part)
        # Support pkg.mod:Class.method (unbound instance method) by instantiating Class().
        if inspect.isclass(parent) and inspect.isfunction(obj):
            params = list(inspect.signature(obj).parameters.values())
            if params and params[0].name == "self":
                instance = _instantiate_class(parent, target)
                if bound_name in HAYHOOKS_API_METHODS:
                    bound_name = _hayhooks_history_method(instance) or bound_name
                obj = getattr(instance, bound_name)
        elif inspect.isclass(obj):
            bound_name = None
            if any(
                "__call__" in cls.__dict__
                for cls in obj.__mro__
                if cls not in (type, object)
            ):
                obj = _instantiate_class(obj, target)
            else:
                instance = _instantiate_class(obj, target)
                hayhooks_methods = _hayhooks_run_methods(obj)
                method_names = (
                    *hayhooks_methods,
                    "run",
                    "arun",
                    "ainvoke",
                    "invoke",
                    "chat",
                    "respond",
                    "execute",
                    "process",
                    "handle",
                )
                bound: Any = None
                if hayhooks_methods:
                    first_callable: Any = None
                    first_name: str | None = None
                    deferred_guess: tuple[Any, str] | None = None
                    unfillable_api: tuple[Any, str] | None = None
                    deferred_none: tuple[Any, str] | None = None
                    for method_name in method_names:
                        if (
                            method_name not in HAYHOOKS_RUN_METHODS
                            and deferred_guess is not None
                        ):
                            bound, bound_name = deferred_guess
                            break
                        candidate = getattr(instance, method_name, None)
                        if not callable(candidate):
                            continue
                        if first_callable is None:
                            first_callable = candidate
                            first_name = method_name
                        plan = plan_hayhooks_call(
                            candidate, PROBE_PAYLOAD, method_name, probe=True
                        )
                        if plan is None:
                            if (
                                method_name in HAYHOOKS_API_METHODS
                                and unfillable_api is None
                            ):
                                unfillable_api = (candidate, method_name)
                            continue
                        tier = plan[2]
                        if tier == "guess":
                            if deferred_guess is None:
                                deferred_guess = (candidate, method_name)
                            continue
                        if tier == "none":
                            if deferred_none is None:
                                deferred_none = (candidate, method_name)
                            continue
                        bound = candidate
                        bound_name = method_name
                        break
                    if bound is None and deferred_guess is not None:
                        bound, bound_name = deferred_guess
                    if bound is None and unfillable_api is not None:
                        bound, bound_name = unfillable_api
                    if bound is None and deferred_none is not None:
                        bound, bound_name = deferred_none
                    if bound is None:
                        bound = first_callable
                        bound_name = first_name
                else:
                    for method_name in method_names:
                        candidate = getattr(instance, method_name, None)
                        if callable(candidate):
                            bound = candidate
                            bound_name = method_name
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
        obj = _adapt_entrypoint(obj)
    except SystemExit as exc:
        raise RuntimeError(
            f"callback entrypoint {target!r} invoked sys.exit({exc.code!r}) "
            "(likely an argparse CLI); use interface.kind='command' with the CLI "
            "command instead of kind='callable'"
        ) from None
    if not callable(obj):
        raise _CallbackNotCallableError(
            f"callback entrypoint is not callable: {target!r}"
        )
    return _adapt_hayhooks_method(obj, method_name=bound_name)


# Set by main(): the callback is loaded after the loop exists, and every coroutine runs
# on that one loop so loop-bound resources survive between turns.
CALLBACK: Any = None
LOOP: asyncio.AbstractEventLoop | None = None


def _json_fields(value: dict[str, Any]) -> dict[str, Any]:
    """The fields of ``value`` that survive ``json.dumps``, minus the raw ``messages``."""
    fields: dict[str, Any] = {}
    for key, item in value.items():
        if key == "messages" or not isinstance(key, str):
            continue
        try:
            json.dumps(item)
        except (TypeError, ValueError):
            continue
        fields[key] = item
    return fields


def _extract_content_blocks(value: Any) -> str:
    """The caller's own words from a message's content. Only the input is read this way;
    a reply's text is read by ``_text_of``."""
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


# --- begin readable (kept identical in the hosted adapters) ---
# The fields ``_text_of`` reads; ``_readable`` keeps only these.
_WALKED_TEXT_FIELDS = (
    "type",
    "role",
    "source",
    "content",
    "text",
    "thought",
    "refusal",
    "messages",
)


def _present(node: Any, name: str) -> tuple[bool, Any]:
    if isinstance(node, Mapping):
        return (name in node, node.get(name))
    return (hasattr(node, name), getattr(node, name, None))


def _object_fields(value: Any) -> dict[str, Any] | None:
    """A dataclass's or a model's fields, or None."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    for method_name in ("model_dump", "dict"):
        method = getattr(value, method_name, None)
        if not callable(method):
            continue
        try:
            dumped = method()
        except TypeError:
            continue
        if isinstance(dumped, Mapping):
            return dict(dumped)
    return None


def _readable(value: Any, depth: int = 0, is_node: bool = True) -> Any:
    """``value`` cut down to what ``_text_of`` reads, with nothing it would print whole.

    Mirrors ``_readable`` in ``fi.simulate.agent.content``, except that a model's or a
    dataclass's fields are read as they are, not first made plain. ``_text_of`` ends in
    ``str(content)`` for a node with no string ``type`` and no ``content``; such a node
    is replaced by None (no text) here, and fields ``_text_of`` never reads are left
    out.
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return _bytes_text(value) or None
    if depth > _MOST_DEPTH:
        return None
    if isinstance(value, (list, tuple)):
        return [_readable(item, depth + 1, False) for item in value]
    if not isinstance(value, Mapping):
        fields = _object_fields(value)
        if fields is not None:
            value = fields
    kept: dict[str, Any] = {}
    for name in _WALKED_TEXT_FIELDS:
        present, field = _present(value, name)
        if not present:
            continue
        if name in ("type", "role"):
            if isinstance(getattr(field, "value", None), str):
                field = field.value  # an enum member: its value
            if field is not None:
                kept[name] = field if isinstance(field, str) else "unknown"
        elif name == "content":
            kept[name] = _readable(field, depth + 1, True)
        elif name == "messages":
            if isinstance(field, (list, tuple)) and field:
                items = [_readable(item, depth + 1, False) for item in field[:-1]]
                kept[name] = [*items, _readable(field[-1], depth + 1, True)]
        elif name == "text":
            if isinstance(field, str):
                kept[name] = field
            elif isinstance(field, Mapping) and isinstance(field.get("value"), str):
                kept[name] = {"value": field["value"]}
        elif name == "thought":
            if field is True:
                kept[name] = True
        elif isinstance(field, str):
            kept[name] = field
    if "role" in kept and "content" not in kept and not kept.get("messages"):
        # A message with no content says nothing; it is never printed whole.
        kept["content"] = None
    if (
        is_node
        and not isinstance(kept.get("type"), str)
        and "content" not in kept
        and not kept.get("messages")
    ):
        return None
    return kept


def _bytes_text(value: Any) -> str:
    """Bytes as their UTF-8 text; ``""`` when they are not text, or are JSON (a record sent
    as bytes is never read whole)."""
    try:
        text = bytes(value).decode("utf-8")
    except UnicodeDecodeError:
        return ""
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            json.loads(stripped)
        except ValueError:
            return text
        return ""
    return text


def _reply_text(value: Any) -> str:
    """The one way a reply's text leaves this adapter: ``_text_of`` of ``_readable``."""
    return _text_of(_readable(value))


# --- end readable ---


# Keys a callback's dict commonly puts its answer under, read in this order when it
# has no ``content`` or ``message``.
_ANSWER_KEYS = (
    "output",
    "result",
    "response",
    "text",
    "answer",
    "final_result",
    "final_output",
)

# Keys a flat reply never sends: a model's reasoning and its signatures.
_REASONING_KEYS = frozenset(
    {
        "thinking",
        "redacted_thinking",
        "thought_signature",
        "signature",
        "encrypted_content",
        "reasoning",
        "reasoning_content",
        "reasoningContent",
        "thoughts",
    }
)
_REASONING_ITEM_KINDS = frozenset(
    ("thinking", "redacted_thinking", "reasoning", "reasoning_content")
)
_EMPTIED = object()
# Keys whose values are a message's parts, never plain data: a record holding one is not dumped.
_MESSAGE_KEYS = ("content", "messages", "parts", "choices", "candidates")
# Keys that carry a tool call: its arguments are never sent, at any level.
_TOOL_CALL_KEYS = (
    "tool_calls",
    "function_call",
    "tool_call_chunks",
    "invalid_tool_calls",
)


def _plain_data(node: Any, depth: int = 0) -> Any:
    """``node`` as plain JSON data less its reasoning, at every level; ``_MISSING`` when any part
    is not plain data or, below the top, looks like a message or a block. A record that held
    only reasoning is left out."""
    if node is None or isinstance(node, (str, bool, int, float)):
        return node
    if depth > _MOST_DEPTH:
        return _MISSING
    if isinstance(node, Mapping):
        if any(key in node for key in _TOOL_CALL_KEYS) or (
            depth
            and (
                _is_block_or_message(node) or any(key in node for key in _MESSAGE_KEYS)
            )
        ):
            return _MISSING
        kept: dict[str, Any] = {}
        for key, item in node.items():
            if not isinstance(key, str):
                return _MISSING
            if key in _REASONING_KEYS:
                continue
            value = _plain_data(item, depth + 1)
            if value is _MISSING:
                return _MISSING
            if value is not _EMPTIED:
                kept[key] = value
        return _EMPTIED if node and not kept else kept
    if isinstance(node, (list, tuple)):
        items: list[Any] = []
        for item in node:
            if isinstance(item, Mapping) and (
                item.get("type") in _REASONING_ITEM_KINDS or item.get("thought") is True
            ):
                continue
            value = _plain_data(item, depth + 1)
            if value is _MISSING:
                return _MISSING
            if value is not _EMPTIED:
                items.append(value)
        return items
    return _MISSING


def _speaks(value: Mapping) -> bool:
    """A record with ``content`` that names its kind or its speaker: read as a message."""
    return "content" in value and any(
        isinstance(value.get(key), str) for key in ("type", "role", "source")
    )


def _is_record(value: Any) -> bool:
    """A structured answer: a dict, a number, bytes, a model or a dataclass, not a flag."""
    if isinstance(value, (bool, type)):
        return False
    return (
        isinstance(value, (dict, int, float, bytes, bytearray))
        or callable(getattr(value, "model_dump", None))
        or dataclasses.is_dataclass(value)
    )


def _object_text(value: Any, depth: int = 0) -> str:
    """The reply in an object that is not a dict.

    A number is its digits and bytes are their text. A message, a block or a list of
    them is read by the shared rule; else a ``text``, ``output``, ``result``, ``response``
    or ``final_output`` field is (a LlamaIndex ``Response`` keeps its text in ``response``,
    Pydantic AI in ``output``, and OpenAI Agents SDK in ``final_output``): the first that
    holds text, else the first that holds a structured answer.
    Any other object's printed form is never the reply. An object whose printed form
    is the default ``<... object at 0x...>`` is a class the entrypoint did not run, and
    is said so.
    """
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return _bytes_text(value)
    if (
        _is_block_or_message(value)
        or isinstance(value, (list, tuple))
        or getattr(value, "content", None) is not None
    ):
        return _reply_text(value)
    record: Any = None
    for attr in ("text", "output", "result", "response", "final_output"):
        candidate = getattr(value, attr, None)
        if isinstance(candidate, (str, list)):
            return _reply_text(candidate)
        if record is None and candidate is not value and _is_record(candidate):
            record = candidate
    if record is not None and not depth:
        if dataclasses.is_dataclass(record):
            if _is_block_or_message(record):
                return _reply_text(record)
            try:
                record = dataclasses.asdict(record)
            except Exception:  # noqa: BLE001 - non-deepcopyable field inside dataclass
                return ""
        return _json_body(record, depth + 1)["content"]
    if hasattr(value, "content"):
        return ""  # a message with no content is an empty turn, not an unrun class
    rendered = repr(value)
    if (
        rendered.startswith("<")
        and " object at 0x" in rendered
        and rendered.endswith(">")
    ):
        raise RuntimeError(
            f"callback returned an unexecuted Python object instance ({rendered}); "
            "specify a runnable function or module:Class.method entrypoint"
        )
    return ""


def _json_body(value: Any, depth: int = 0) -> dict[str, Any]:
    if value is None:
        return {"content": ""}
    if isinstance(value, str):
        return {"content": value}
    if hasattr(value, "model_dump"):
        # A model's dump is read like the dict it gives: a graph state is a graph state.
        value = value.model_dump(mode="json", exclude_none=True)
        if not isinstance(value, dict):
            raise TypeError("callback response must serialize to a JSON object")
    if isinstance(value, dict):
        if "messages" in value and "content" not in value:
            # Graph state: the answer is its last message; the other fields travel with it.
            # The shared rule reads the whole history: the agent's last turn, never a tool's
            # output or the caller's words.
            messages = value["messages"]
            turns = list(messages) if isinstance(messages, (list, tuple)) else []
            body = {
                **_json_fields(value),
                "content": _reply_text({"messages": turns}) if turns else "",
            }
        elif _is_block_or_message(value) or _speaks(value):
            # A message or a block returned whole is read as one: a message of the
            # caller, the system, a tool or any other speaker, a record of a kind that is
            # not the agent's words (a tool-call summary, a handoff), or a thinking or tool
            # block, gives nothing. An agent's message, or a record whose text is read,
            # keeps its other fields.
            text = _reply_text(value)
            body = dict(value) if _is_agent_turn(value) or text else {}
            body["content"] = text
        else:
            body = dict(value)
    elif callable(getattr(value, "final_result", None)):
        # A run's handle (a workflow's, for one): its final result is read like a reply.
        final = value.final_result()
        if depth or final is value:
            return {"content": ""}
        return {"content": _json_body(final, depth + 1)["content"]}
    else:
        body = {"content": _object_text(value, depth)}
    if "content" in body and not isinstance(body["content"], str):
        body["content"] = _reply_text(body["content"])
    if "content" not in body and "message" in body:
        body["content"] = _reply_text(body.pop("message"))
    elif "message" in body and not isinstance(body["message"], str):
        # A record of blocks goes out as its text.
        body["message"] = _reply_text(body["message"])
    if "content" not in body:
        # A reply under one of the usual answer keys is read by the shared rule. A reply
        # under none of them goes out as JSON only when it is plain data with no part that
        # looks like a message or a block, less any reasoning or signature key or
        # reasoning item at every level.
        for key in _ANSWER_KEYS:
            if body.get(key) is not None:
                body["content"] = _reply_text(body[key])
                break
        else:
            plain = _plain_data(body)
            if isinstance(plain, dict) and plain:
                body["content"] = json.dumps(plain, default=str)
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


def _is_required_param(param: inspect.Parameter) -> bool:
    return (
        param.kind
        not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        and param.default is inspect.Parameter.empty
    )


def _match_introspection_params(
    params: list[inspect.Parameter],
) -> tuple[dict[str, str], bool]:
    """Map parameter names to input slots ('utterance', 'messages', 'thread_id', 'payload')."""
    param_map = {p.name: p for p in params}
    bound: dict[str, str] = {}
    has_prompt = False
    matched = False
    for name in _PROMPT_PARAMS:
        if name in param_map:
            bound[name] = "utterance"
            has_prompt = True
            matched = True
            break
    for name in _MESSAGES_PARAMS:
        if name in param_map:
            bound[name] = "messages"
            matched = True
            break
    for name in _THREAD_PARAMS:
        if name in param_map:
            bound[name] = "thread_id"
            break
    if not has_prompt:
        for name in _FALLBACK_PROMPT_PARAMS:
            if name not in param_map:
                continue
            has_other_required = any(
                _is_required_param(p) and p.name not in bound
                for p in params
                if p.name != name
            )
            if has_other_required:
                continue
            param = param_map[name]
            if (
                _is_required_param(param)
                or param.default is None
                or (isinstance(param.default, str) and not param.default.strip())
            ):
                bound[name] = "utterance"
                matched = True
            break
    if not matched:
        for name in _PAYLOAD_PARAMS:
            if name in param_map:
                bound[name] = "payload"
                matched = True
                break
    return bound, matched


PROBE_PAYLOAD: dict[str, Any] = {
    "thread_id": "",
    "messages": [{"role": "user", "content": ""}],
    "new_message": {"role": "user", "content": ""},
}


def _plan_introspection_call(
    sig: inspect.Signature,
    callback: Any,
    payload: dict[str, Any],
    *,
    probe: bool = False,
) -> tuple[list[Any], dict[str, Any]]:
    """Build ``(pos_args, kw_args)`` for calling ``callback`` with ``payload``."""
    utterance, messages, thread_id = _utterance_and_messages(payload)
    params = list(sig.parameters.values())
    if not params:
        return [], {}

    if _wants_agent_input(callback, params):
        return [None if probe else _build_agent_input(payload)], {}

    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)

    slots = {
        "utterance": utterance,
        "messages": messages,
        "thread_id": thread_id,
        "payload": payload,
    }
    bound_slots, matched = _match_introspection_params(params)
    bound_kwargs = {name: slots[slot] for name, slot in bound_slots.items()}

    if matched:
        pos_args: list[Any] = []
        kw_args: dict[str, Any] = {}
        for p in params:
            if p.name in bound_kwargs:
                if p.kind is inspect.Parameter.POSITIONAL_ONLY:
                    pos_args.append(bound_kwargs[p.name])
                else:
                    kw_args[p.name] = bound_kwargs[p.name]
        return pos_args, kw_args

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
        return [], {
            "prompt": utterance,
            "message": utterance,
            "query": utterance,
            "task": utterance,
            "input": utterance,
            "messages": messages,
            "thread_id": thread_id,
        }
    if positional or has_var_pos:
        return [utterance], {}
    return [], {}


def _can_fill_with_introspection(callback: Any) -> bool:
    """Whether ``_call_with_introspection`` can bind every required parameter of ``callback``."""
    try:
        sig = inspect.signature(callback)
    except (TypeError, ValueError):
        return True
    pos_args, kw_args = _plan_introspection_call(
        sig, callback, PROBE_PAYLOAD, probe=True
    )
    try:
        sig.bind(*pos_args, **kw_args)
    except TypeError:
        return False
    return True


def _call_with_introspection(callback: Any, payload: dict[str, Any]) -> Any:
    try:
        sig = inspect.signature(callback)
    except (TypeError, ValueError):
        utterance, _, _ = _utterance_and_messages(payload)
        return callback(
            _build_agent_input(payload) if AgentInput is not None else utterance
        )
    pos_args, kw_args = _plan_introspection_call(sig, callback, payload)
    return callback(*pos_args, **kw_args)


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
        except _UnfillableCallableError as exc:
            error_type = "TypeError"
            self._respond(
                500,
                {
                    "error": f"TypeError: {exc}",
                    "content": "",
                    "unfillable_callable": exc.report,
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


def _accepts_messages_state(compiled: Any) -> bool:
    """Whether a compiled ``StateGraph`` accepts a ``messages`` state input."""
    builder = getattr(compiled, "builder", None)
    if builder is not None:
        schemas = getattr(builder, "schemas", None)
        input_schema = getattr(builder, "input_schema", None)
        if input_schema is None:
            input_schema = getattr(builder, "input", None)
        if isinstance(schemas, Mapping):
            try:
                fields = schemas.get(input_schema)
            except TypeError:
                fields = None
            if fields is not None:
                return isinstance(fields, Mapping) and "messages" in fields
    input_channels = getattr(compiled, "input_channels", None)
    if isinstance(input_channels, (list, tuple, set, frozenset)):
        return "messages" in input_channels
    channels = getattr(compiled, "channels", None)
    return isinstance(channels, Mapping) and "messages" in channels


def _compiled_langgraph_target(obj: Any) -> Any:
    if "langgraph.graph.state" not in sys.modules:
        return None
    if callable(obj) and getattr(obj, "__name__", None) in ("ainvoke", "invoke"):
        obj = getattr(obj, "__self__", None)
    cursor = obj
    while _is_loaded_instance(
        cursor, "langchain_core.runnables.base", "RunnableBindingBase"
    ):
        cursor = cursor.bound
    if not _is_loaded_instance(cursor, "langgraph.graph.state", "CompiledStateGraph"):
        return None
    return obj if _accepts_messages_state(cursor) else None


def _cached_entrypoint_object() -> Any:
    parsed = _parse_callback_entrypoint(os.environ.get("ALK_CALLBACK_ENTRYPOINT", ""))
    if parsed is None:
        return None
    module_name, parts = parsed
    obj: Any = sys.modules.get(module_name)
    if obj is None:
        return None
    for part in parts:
        try:
            obj = getattr(obj, part)
        except AttributeError:
            return None
    return obj


def main() -> None:
    global CALLBACK, LOOP
    langgraph_source = sys.argv.pop(1) if len(sys.argv) > 1 else None
    port = int(os.environ.get("PORT", "8080"))
    loop = asyncio.new_event_loop()
    # Set before the callback import so it sees a current loop on the main thread.
    asyncio.set_event_loop(loop)
    try:
        LOOP = loop
        graph: Any = None
        callback: Any = None
        try:
            callback = _load_callback()
        except _CallbackNotCallableError:
            if langgraph_source is None:
                raise
            graph = _compiled_langgraph_target(_cached_entrypoint_object())
            if graph is None:
                raise
        else:
            if langgraph_source is not None:
                graph = _compiled_langgraph_target(callback)
        if graph is not None:
            ns: dict[str, Any] = {
                "__name__": "_alk_langgraph_handover",
                "_PRELOADED_GRAPH": graph,
            }
            exec(compile(langgraph_source, "langgraph_http_adapter.py", "exec"), ns)
            ns["_LOOP"] = loop
            ns["_LOOP_THREAD"] = threading.current_thread()
            handler: type[BaseHTTPRequestHandler] = ns["Handler"]
        else:
            CALLBACK = callback
            handler = Handler
        server = ThreadingHTTPServer(("0.0.0.0", port), handler)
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
