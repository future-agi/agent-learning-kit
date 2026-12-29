"""HTTP bridge embedded into hosted bundles for Python callable entrypoints.

The bundle producer serializes this module into the process command.  It uses only the standard
library plus the submitted agent's own optional ``fi.simulate`` dependency, so repositories with
either a canonical ``agent_callback(agent_input)`` or a generalized ``module:function`` /
``pkg.mod:Class.method`` entrypoint can run without modification. That published
``fi.simulate`` may predate ``fi.simulate.agent.content``, so ``_text_of`` below is a
private copy of it, not an import.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import importlib
import inspect
import json
import math
import os
import sys
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, get_args

# Main thread only: with livekit installed this import registers plugins.
try:
    from fi.simulate import AgentInput
except Exception:  # noqa: BLE001 - generalized callable repos may not install fi.simulate
    AgentInput = None


_PROMPT_PARAMS = (
    "prompt",
    "user_prompt",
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


_MAX_THREAD_STATES = 256


def _remember_thread_state(store: dict[str, Any], key: str, value: Any) -> None:
    if key in store:
        del store[key]
    elif len(store) >= _MAX_THREAD_STATES:
        oldest = next(iter(store))
        del store[oldest]
    store[key] = value


def _is_fresh_conversation(messages: list[dict[str, Any]]) -> bool:
    return not any(
        str(item.get("role") or "").strip().lower() in _AGENT_ROLES
        for item in messages
    )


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


def _is_pydantic_ai_agent(obj: Any) -> bool:
    """Whether ``obj`` is an instance of a Pydantic AI ``Agent`` / ``AbstractAgent``."""
    if obj is None or inspect.isclass(obj) or "pydantic_ai" not in sys.modules:
        return False
    for module_name, class_name in (
        ("pydantic_ai.agent", "AbstractAgent"),
        ("pydantic_ai", "Agent"),
    ):
        try:
            mod = importlib.import_module(module_name)
            cls = getattr(mod, class_name, None)
        except Exception:  # noqa: BLE001 - optional customer framework
            continue
        if isinstance(cls, type) and isinstance(obj, cls):
            return True
    return False


def _wrap_pydantic_ai_agent(agent: Any, *, prefer_method: str | None = None) -> Any:
    """Wrap a Pydantic AI ``Agent`` so each turn passes ``user_prompt`` and native ``message_history``."""
    use_sync = prefer_method == "run_sync" and callable(
        getattr(agent, "run_sync", None)
    )
    if not use_sync and callable(getattr(agent, "run", None)):
        runner = agent.run
    elif callable(getattr(agent, "run_sync", None)):
        runner = agent.run_sync
        use_sync = True
    else:
        return agent

    try:
        params = inspect.signature(runner).parameters
        has_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        params = {}
        has_var_kw = True

    accepts_history = "message_history" in params or has_var_kw
    accepts_conversation_id = "conversation_id" in params
    accepts_deps = "deps" in params
    deps_type = getattr(agent, "deps_type", None)
    state_by_thread: dict[str, tuple[list[Any], Any]] = {}
    lock = threading.Lock()

    def _prepare_call(
        payload: dict[str, Any],
    ) -> tuple[str, str, Any, dict[str, Any]]:
        utterance, messages, thread_id = _utterance_and_messages(payload)
        key = thread_id.strip()
        history: list[Any] | None = None
        deps: Any = None
        if key:
            with lock:
                if _is_fresh_conversation(messages):
                    state_by_thread.pop(key, None)
                elif key in state_by_thread:
                    history, deps = state_by_thread[key]
        if deps is None and accepts_deps:
            deps = _default_schema_instance(deps_type)
        kwargs: dict[str, Any] = {}
        if history and accepts_history:
            kwargs["message_history"] = list(history)
        if key and accepts_conversation_id:
            kwargs["conversation_id"] = key
        if deps is not None and accepts_deps:
            kwargs["deps"] = deps
        return utterance, key, deps, kwargs

    def _record_result(key: str, deps: Any, result: Any) -> None:
        if not key:
            return
        all_messages_fn = getattr(result, "all_messages", None)
        if not callable(all_messages_fn):
            return
        try:
            next_history = list(all_messages_fn())
        except Exception:  # noqa: BLE001 - best-effort conversation history capture
            return
        with lock:
            _remember_thread_state(state_by_thread, key, (next_history, deps))

    if use_sync:

        def _run_pydantic_ai_sync(payload: dict[str, Any]) -> Any:
            utterance, key, deps, kwargs = _prepare_call(payload)
            result = runner(utterance, **kwargs)
            _record_result(key, deps, result)
            return result

        return _run_pydantic_ai_sync

    async def _run_pydantic_ai_async(payload: dict[str, Any]) -> Any:
        utterance, key, deps, kwargs = _prepare_call(payload)
        result = runner(utterance, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        _record_result(key, deps, result)
        return result

    return _run_pydantic_ai_async


def _openai_agents_runner(obj: Any) -> Any:
    """Return ``agents.Runner`` if ``obj`` is an OpenAI Agents SDK ``Agent``, else None."""
    if obj is None or inspect.isclass(obj) or "agents" not in sys.modules:
        return None
    try:
        agents_mod = importlib.import_module("agents")
    except Exception:  # noqa: BLE001 - optional customer framework
        return None
    runner = getattr(agents_mod, "Runner", None)
    if runner is None or not callable(getattr(runner, "run", None)):
        return None
    for class_name in ("AgentBase", "Agent"):
        cls = getattr(agents_mod, class_name, None)
        if isinstance(cls, type) and isinstance(obj, cls):
            return runner
    return None


def _openai_agent_context_schema(agent: Any) -> type | None:
    """Infer a zero-arg constructible context schema from ``Agent[TContext]`` or its handoffs."""
    candidates: list[Any] = [agent]
    for item in getattr(agent, "handoffs", ()) or ():
        candidates.append(item)
        nested = getattr(item, "agent", None)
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


def _normalize_openai_input_items(
    messages: list[dict[str, Any]], utterance: str
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            continue
        content = message.get("content")
        if content is None:
            continue
        text = _extract_content_blocks(content)
        if text:
            items.append({"role": role, "content": text})
    if utterance and (
        not items
        or items[-1].get("role") != "user"
        or items[-1].get("content") != utterance
    ):
        items.append({"role": "user", "content": utterance})
    if not items:
        items.append({"role": "user", "content": utterance})
    return items


def _wrap_openai_agent(root_agent: Any, runner: Any) -> Any:
    """Wrap an OpenAI Agents SDK ``Agent`` so turns invoke ``Runner.run`` with per-thread state."""
    context_schema = _openai_agent_context_schema(root_agent)
    try:
        params = inspect.signature(runner.run).parameters
        accepts_context = "context" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
    except (TypeError, ValueError):
        accepts_context = True

    state_by_thread: dict[str, tuple[Any, list[dict[str, Any]], Any]] = {}
    lock = threading.Lock()

    async def _run_openai_agent(payload: dict[str, Any]) -> Any:
        utterance, messages, thread_id = _utterance_and_messages(payload)
        key = thread_id.strip()
        fresh = not key or _is_fresh_conversation(messages)
        prior: tuple[Any, list[dict[str, Any]], Any] | None = None
        if key:
            with lock:
                if fresh:
                    state_by_thread.pop(key, None)
                else:
                    prior = state_by_thread.get(key)
        if prior is not None:
            current_agent, prior_items, context = prior
            input_items = [*prior_items, {"role": "user", "content": utterance}]
        else:
            current_agent = root_agent
            context = _default_schema_instance(context_schema)
            input_items = (
                [{"role": "user", "content": utterance}]
                if fresh
                else _normalize_openai_input_items(messages, utterance)
            )
        run_kwargs: dict[str, Any] = {}
        if context is not None and accepts_context:
            run_kwargs["context"] = context
        result = runner.run(current_agent, input_items, **run_kwargs)
        if inspect.isawaitable(result):
            result = await result
        if key:
            to_input_list = getattr(result, "to_input_list", None)
            if callable(to_input_list):
                try:
                    next_items = list(to_input_list())
                except Exception:  # noqa: BLE001 - fallback to message transcript
                    next_items = [
                        *input_items,
                        {"role": "assistant", "content": _json_body(result)["content"]},
                    ]
            else:
                next_items = [
                    *input_items,
                    {"role": "assistant", "content": _json_body(result)["content"]},
                ]
            next_agent = getattr(result, "last_agent", None) or current_agent
            with lock:
                _remember_thread_state(
                    state_by_thread, key, (next_agent, next_items, context)
                )
        return result

    return _run_openai_agent


def _adapt_entrypoint(obj: Any) -> Any:
    """Adapt framework agent instances and bound run methods that need SDK-aware invocation."""
    if callable(obj):
        if getattr(obj, "__name__", None) in ("run", "run_sync"):
            owner = getattr(obj, "__self__", None)
            if _is_pydantic_ai_agent(owner):
                return _wrap_pydantic_ai_agent(owner, prefer_method=obj.__name__)
        return obj
    if _is_pydantic_ai_agent(obj):
        return _wrap_pydantic_ai_agent(obj)
    runner = _openai_agents_runner(obj)
    if runner is not None:
        return _wrap_openai_agent(obj, runner)
    return obj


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
    obj = _adapt_entrypoint(obj)
    if not callable(obj):
        raise RuntimeError(f"callback entrypoint is not callable: {target!r}")
    return obj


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
    "final_output",
    "result",
    "response",
    "text",
    "answer",
    "final_result",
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


def _object_text(value: Any, depth: int = 0) -> str:
    """The reply in an object that is not a dict.

    A number is its digits and bytes are their text. A message, a block or a list of
    them is read by the shared rule; else a ``final_output``, ``text``, ``output``,
    ``result`` or ``response`` field is (a LlamaIndex ``Response`` keeps its text in
    ``response``, Pydantic AI in ``output``, and OpenAI Agents SDK in ``final_output``).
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
    for attr in ("text", "output", "result", "response", "final_output"):
        candidate = getattr(value, attr, None)
        if isinstance(candidate, (str, list)):
            return _reply_text(candidate)
        if (
            not depth
            and candidate is not None
            and candidate is not value
            and not isinstance(candidate, bool)
            and (
                isinstance(candidate, (dict, int, float, bytes, bytearray))
                or callable(getattr(candidate, "model_dump", None))
                or (
                    dataclasses.is_dataclass(candidate)
                    and not isinstance(candidate, type)
                )
            )
        ):
            if dataclasses.is_dataclass(candidate) and not isinstance(candidate, type):
                if _is_block_or_message(candidate):
                    return _reply_text(candidate)
                try:
                    candidate = dataclasses.asdict(candidate)
                except Exception:  # noqa: BLE001 - non-deepcopyable field inside dataclass
                    return ""
            return _json_body(candidate, depth + 1)["content"]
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


def _expects_non_sequence_object(annotation: Any) -> bool:
    """Whether ``annotation`` explicitly names a non-sequence object rather than a message list."""
    if annotation is inspect.Parameter.empty or annotation is None:
        return False
    if annotation is Any or annotation is object:
        return False
    text = (
        annotation
        if isinstance(annotation, str)
        else (
            annotation.__name__ if isinstance(annotation, type) else str(annotation)
        )
    ).lower()
    return not any(
        token in text
        for token in (
            "list",
            "sequence",
            "iterable",
            "collection",
            "tuple",
            "any",
            "object",
            "dict",
            "mapping",
            "message",
        )
    )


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
            param = param_map[name]
            if (
                name == "conversation"
                and matched
                and param.default is not inspect.Parameter.empty
                and _expects_non_sequence_object(param.annotation)
            ):
                continue
            bound_kwargs[name] = messages
            matched = True
            break
    for name in _THREAD_PARAMS:
        if name in param_map:
            if name == "conversation_id" and "conversation" in bound_kwargs:
                continue
            if (
                name == "conversation_id"
                and not thread_id
                and param_map[name].default is not inspect.Parameter.empty
            ):
                continue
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
