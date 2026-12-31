"""Small HTTP boundary for a graph explicitly declared in ``langgraph.json``.

The graph remains submitted source code. This adapter only translates the harness chat
request into LangGraph's standard messages state; it never edits or substitutes the graph.
For a compiled graph declaring a dataclass or Pydantic context, an empty context lets LangGraph
initialize the source's defaults on each invocation. A context explicitly bound by the source is kept.
If the schema cannot be constructed without inputs, keep the graph's missing-context behavior.

Every request runs on one event loop, on a daemon thread that lives as long as the process,
so a model client built when the graph's module is imported keeps a live loop across turns.
The kit runs one agent process per world and sends its turns one at a time, so sharing the
loop costs little, but:

- a node that blocks the loop (synchronous I/O inside an ``async`` node) stalls any other
  request in flight until it returns;
- synchronous nodes share the loop's default thread pool, and ``threading.local`` state in
  async node code is shared between requests (context variables stay per request);
- a graph still running at ``ALK_LANGGRAPH_TIMEOUT_SECONDS`` is cancelled and answers 500
  ``RequestTimeout``, as the subprocess adapter does: a slow graph is the agent's failure,
  not one to retry. A node that blocks the loop, or catches the cancel, can run past the
  deadline; if it is still running ``_WAIT_MARGIN_SECONDS`` later, the request answers 500
  ``RequestTimeout`` then. A request answered with a timeout before its graph started never
  starts it;
- tasks a turn starts and leaves running are not cancelled when the turn ends;
- if the graph's code stops the loop itself, every later turn is refused and ``/health``
  answers 503 instead of 200;
- ``close()`` is for tests: it ends the loop for good, because clients built at import may
  be bound to it.

Each request's ``thread_id`` reaches the graph as LangGraph's own thread,
``config={"configurable": {"thread_id": ...}}``, so a node or tool can tell conversations apart
with ``langgraph.config.get_config()``. The kit sends the whole history every turn, so what a
graph keeps of a thread would see it twice. So:

- a LangGraph graph compiled with a checkpointer of its own is refused once, when it is
  loaded, with a message that names the checkpointer: it would keep every turn and see the
  history again on each, and LangGraph refuses such a graph called without a thread. One bound
  to a fixed thread with ``with_config`` is refused too: every conversation would share that
  stored thread;
- any other object with a ``checkpointer`` attribute is called as it was before threads were
  passed: with no thread, and not refused;
- an object whose ``ainvoke`` takes no ``config`` (neither by name nor through ``**kwargs``) is
  called as before, with the state alone;
- not covered: a subgraph compiled with its own checkpointer under a parent with none, and a
  graph that keys a memory store of its own by the thread. Each keeps every turn of a
  conversation, and so sees the history again on each;
- a LangGraph graph whose ``context_schema`` is a dataclass or Pydantic ``BaseModel`` receives a
  fresh ``context={}`` on each turn so LangGraph constructs the schema's defaults (rather than
  leaving ``runtime.context`` as ``None``); other schemas (such as ``TypedDict`` or non-class
  annotations like ``Optional[dict]``) are called without ``context=`` as before; a dataclass or
  Pydantic schema with required fields that have no defaults fails the turn with LangGraph's own
  validation error;
- a compiled LangGraph graph whose ``store`` is ``None`` receives an in-memory ``BaseStore``
  (``langgraph.store.memory.InMemoryStore`` when installed), matching ``langgraph dev`` /
  LangGraph Platform. The default store lives for the whole process, so memories written in one
  conversation remain visible to later conversations in the same world; a store explicitly
  compiled onto the graph is preserved.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import importlib
import inspect
import json
import os
import sys
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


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


def _load_graph() -> Any:
    try:
        graph = _PRELOADED_GRAPH  # noqa: F821
    except NameError:
        graph = None
    if graph is None:
        declaration = os.environ["ALK_LANGGRAPH_ENTRYPOINT"]
        relative, attribute = declaration.rsplit(":", 1)
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or path.suffix != ".py":
            raise ValueError("invalid LangGraph entrypoint path")
        parts = path.with_suffix("").parts
        if "src" in parts:
            index = parts.index("src")
            sys.path.insert(0, str(Path.cwd().joinpath(*parts[: index + 1])))
            parts = parts[index + 1 :]
        else:
            sys.path.insert(0, str(Path.cwd()))
        graph = getattr(importlib.import_module(".".join(parts)), attribute)
    if not callable(getattr(graph, "ainvoke", None)):
        raise TypeError("declared LangGraph object has no ainvoke method")
    compiled = _compiled_graph(graph)
    checkpointer = getattr(compiled, "checkpointer", None)
    if compiled is not None and _is_set(checkpointer):
        named = checkpointer if isinstance(checkpointer, bool) else type(checkpointer).__name__
        raise ValueError(
            f"declared LangGraph graph is compiled with a checkpointer ({named}); compile it "
            "without one: the kit sends the whole conversation every turn, so a checkpointer "
            "would keep each turn and the graph would see the history twice"
        )
    _attach_default_store(compiled)
    return graph


def _attach_default_store(compiled: Any) -> None:
    """Attach an ``InMemoryStore`` when a compiled LangGraph graph has no store,
    matching ``langgraph dev`` / LangGraph Platform."""
    if compiled is None or not hasattr(compiled, "store") or compiled.store is not None:
        return
    try:
        from langgraph.store.memory import InMemoryStore
    except ImportError:
        return
    compiled.store = InMemoryStore()


def _compiled_graph(graph: Any) -> Any:
    """The LangGraph compiled graph ``graph`` is, or wraps in a binding (``bind``,
    ``with_retry``); None for any other object, or when LangGraph is not installed.
    ``with_config`` on a compiled graph returns a compiled graph."""
    try:
        from langchain_core.runnables.base import RunnableBindingBase
        from langgraph.pregel import Pregel
    except ImportError:
        return None
    while isinstance(graph, RunnableBindingBase):
        graph = graph.bound
    return graph if isinstance(graph, Pregel) else None


def _is_set(checkpointer: Any) -> bool:
    return checkpointer is not None and checkpointer is not False


def _default_context_available(graph: Any) -> bool:
    """Whether an empty context can stand in for the source's own: not when the source binds one,
    and not when the schema can't be built without inputs. Checked once at load."""
    from langchain_core.runnables.base import RunnableBindingBase

    while isinstance(graph, RunnableBindingBase):
        if "context" in (getattr(graph, "kwargs", None) or {}):
            return False
        graph = graph.bound
    try:
        _compiled_graph(graph).context_schema()
    except Exception:  # noqa: BLE001 - any failure means no stand-in context
        # Required inputs or source validation can prevent construction. These graphs
        # previously received no context; let their nodes decide how to handle that.
        return False
    return True


GRAPH = _load_graph()


def _response_text(state: Any) -> str:
    if isinstance(state, dict):
        report = state.get("final_report")
        if isinstance(report, str) and report.strip():
            return report
        messages = state.get("messages")
        if isinstance(messages, list) and messages:
            # The shared rule reads the whole history: the agent's turn after the caller's last
            # message, never a tool's output or the caller's words, and never a part it
            # cannot read.
            return _reply_text({"messages": messages})
    raise ValueError("declared LangGraph graph returned no assistant content")


_WAIT_MARGIN_SECONDS = 5.0
_CLOSE_WAIT_SECONDS = 5.0
_LOOP_LOCK = threading.Lock()
_LOOP: asyncio.AbstractEventLoop | None = None
_LOOP_THREAD: threading.Thread | None = None
_CLOSED = False


class RequestTimeout(Exception):
    """The graph did not answer within the configured time."""


def _start_loop() -> None:
    # Called with the lock held.
    global _LOOP, _LOOP_THREAD
    if _CLOSED:
        raise RuntimeError("the LangGraph adapter is closed")
    if _LOOP_THREAD is not None and not _LOOP_THREAD.is_alive():
        # A node stopped the loop; clients built at import may be bound to it, so a new loop
        # would not help them.
        raise RuntimeError("the LangGraph adapter's event loop stopped; restart the agent")
    if _LOOP is None:
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, name="alk-langgraph-loop", daemon=True)
        thread.start()
        _LOOP, _LOOP_THREAD = loop, thread


def _thread_config(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The conversation as the graph's thread, or None: no thread named, an ``ainvoke`` that
    takes no config, or an object other than a LangGraph graph that has a checkpointer."""
    thread = payload.get("thread_id")
    if not isinstance(thread, str) or not thread.strip() or not _THREADED:
        return None
    return {"configurable": {"thread_id": thread}}


def _takes_config(graph: Any) -> bool:
    """Whether the graph's ``ainvoke`` accepts ``config``: by name, or through ``**kwargs``."""
    try:
        parameters = inspect.signature(graph.ainvoke).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == "config" or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _is_coercible_context_schema(schema: Any) -> bool:
    """Whether LangGraph's ``_coerce_context`` constructs ``schema(**context)`` from ``{}``."""
    if not isinstance(schema, type):
        return False
    if dataclasses.is_dataclass(schema):
        return True
    try:
        from pydantic import BaseModel
    except ImportError:
        return False
    try:
        return issubclass(schema, BaseModel)
    except TypeError:  # PEP 585 generic aliases pass isinstance(..., type) on Python 3.10
        return False


def _takes_context(graph: Any) -> bool:
    """Whether the LangGraph graph declares a dataclass or Pydantic ``context_schema`` and its
    ``ainvoke`` takes ``context``."""
    compiled = _compiled_graph(graph)
    schema = getattr(compiled, "context_schema", None)
    if not _is_coercible_context_schema(schema):
        return False
    try:
        return "context" in inspect.signature(compiled.ainvoke).parameters
    except (TypeError, ValueError):
        return False


_THREADED = _takes_config(GRAPH) and not _is_set(getattr(GRAPH, "checkpointer", None))
# LangGraph leaves runtime.context None unless context= is given; from {} it builds the
# graph's dataclass or Pydantic context_schema with its defaults, on every run.
_CONTEXTUAL = _takes_context(GRAPH) and _default_context_available(GRAPH)


async def _run_graph(
    messages: list[dict[str, Any]],
    timeout: float,
    abandoned: threading.Event,
    config: dict[str, Any] | None = None,
) -> Any:
    if abandoned.is_set():
        # Answered already, while the loop was busy: never start the graph.
        raise RequestTimeout(f"graph did not answer within {timeout:g}s")
    task = asyncio.current_task()
    expired = False

    def expire() -> None:
        nonlocal expired
        expired = True
        task.cancel()

    # The graph runs in this task, not a child one, so the deadline is told apart from the
    # graph's own TimeoutError on every Python version, and SystemExit can't stop the loop.
    deadline = asyncio.get_running_loop().call_later(timeout, expire)
    try:
        options: dict[str, Any] = {}
        if config is not None:
            options["config"] = config
        if _CONTEXTUAL:
            options["context"] = {}
        return await GRAPH.ainvoke({"messages": messages}, **options)
    except asyncio.CancelledError:
        # Once the request is abandoned nobody reads this task's result, so it ends cancelled.
        if expired and not abandoned.is_set():
            raise RequestTimeout(f"graph did not answer within {timeout:g}s") from None
        raise
    except (SystemExit, KeyboardInterrupt) as exc:
        raise RuntimeError(f"the graph raised {type(exc).__name__}") from exc
    finally:
        deadline.cancel()


def _submit(
    messages: list[dict[str, Any]],
    timeout: float,
    abandoned: threading.Event,
    config: dict[str, Any] | None = None,
):
    with _LOOP_LOCK:
        _start_loop()
        return asyncio.run_coroutine_threadsafe(
            _run_graph(messages, timeout, abandoned, config), _LOOP
        )


async def _shutdown() -> None:
    current = asyncio.current_task()
    tasks = {task for task in asyncio.all_tasks() if task is not current}
    for task in tasks:
        task.cancel()
    pending: set[asyncio.Task[Any]] = set()
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=_CLOSE_WAIT_SECONDS)
    loop = asyncio.get_running_loop()
    await loop.shutdown_asyncgens()
    if not pending:
        # A node that ignores the cancel may hold an executor thread; don't wait for it.
        await loop.shutdown_default_executor()


def close() -> None:
    """End the loop for good, cancelling any request in flight. For tests."""
    global _LOOP, _LOOP_THREAD, _CLOSED
    with _LOOP_LOCK:
        loop, thread = _LOOP, _LOOP_THREAD
        if thread is not None and thread is threading.current_thread():
            raise RuntimeError("close() can't run on the adapter's own event loop")
        _CLOSED = True
        _LOOP = _LOOP_THREAD = None
        if loop is None:
            return
        if thread is not None and thread.is_alive():
            try:
                asyncio.run_coroutine_threadsafe(_shutdown(), loop).result(
                    _CLOSE_WAIT_SECONDS + _WAIT_MARGIN_SECONDS
                )
            except Exception:  # noqa: BLE001 - a node that won't stop must not hold up close()
                pass
            loop.call_soon_threadsafe(loop.stop)
            thread.join(_CLOSE_WAIT_SECONDS)
        if not loop.is_running():
            loop.close()


_DEFAULT_ROLE = "user"
_TOOL_ROLE = "tool"
_BLANK_DROPPABLE_ROLES = frozenset((_DEFAULT_ROLE, "assistant"))
_TOOL_MESSAGE_FIELDS = ("tool_call_id", "name")


def _decode_tool_calls(raw_tool_calls: Any) -> list[Any] | None:
    if isinstance(raw_tool_calls, str):
        try:
            raw_tool_calls = json.loads(raw_tool_calls)
        except ValueError:
            return None
    if isinstance(raw_tool_calls, list) and raw_tool_calls:
        return raw_tool_calls
    return None


def _history_message(message: Any) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return None
    role = str(message.get("role") or _DEFAULT_ROLE).strip() or _DEFAULT_ROLE
    role_lower = role.lower()
    content = str(message.get("content") or "")
    tool_calls = _decode_tool_calls(message.get("tool_calls"))
    if (
        role_lower in _BLANK_DROPPABLE_ROLES
        and not content.strip()
        and tool_calls is None
    ):
        return None
    entry: dict[str, Any] = {"role": role, "content": content}
    if tool_calls is not None:
        entry["tool_calls"] = tool_calls
    if role_lower == _TOOL_ROLE:
        for field in _TOOL_MESSAGE_FIELDS:
            if message.get(field) is not None:
                entry[field] = message[field]
    return entry


def _invoke(payload: dict[str, Any]) -> dict[str, str]:
    raw_messages = payload.get("messages")
    raw_messages = raw_messages if isinstance(raw_messages, list) else []
    messages = [
        entry
        for message in raw_messages
        if (entry := _history_message(message)) is not None
    ]
    current = _history_message(payload.get("new_message"))
    if current is not None and (not messages or messages[-1] != current):
        messages.append(current)
    if not messages:
        raise ValueError("chat request contains no messages")
    timeout = float(os.environ.get("ALK_LANGGRAPH_TIMEOUT_SECONDS", "110"))
    abandoned = threading.Event()
    future = _submit(messages, timeout, abandoned, _thread_config(payload))
    try:
        # The margin lets the deadline fire first; this wait covers a node that ignores cancellation.
        state = future.result(timeout + _WAIT_MARGIN_SECONDS)
    except concurrent.futures.CancelledError as exc:
        if _CLOSED:
            raise RuntimeError("the LangGraph adapter closed while the graph ran") from exc
        raise RuntimeError("the graph was cancelled") from exc
    except concurrent.futures.TimeoutError:
        if not future.done():
            abandoned.set()
            future.cancel()
            raise RequestTimeout(f"graph did not answer within {timeout:g}s") from None
        # The graph finished, or raised a TimeoutError of its own, just as the wait ended.
        state = future.result()
    return {"content": _response_text(state)}


class Handler(BaseHTTPRequestHandler):
    def _respond(self, status: int, body: dict[str, str]) -> None:
        encoded = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/health":
            self._respond(404, {"error": "not_found"})
        elif _LOOP_THREAD is not None and not _LOOP_THREAD.is_alive():
            self._respond(503, {"status": "event_loop_stopped"})
        else:
            self._respond(200, {"status": "ok"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/invoke":
            self._respond(404, {"error": "not_found"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(payload, dict):
                raise TypeError("chat request must be a JSON object")
            self._respond(200, _invoke(payload))
        except Exception as exc:  # noqa: BLE001 - source errors cross the transport boundary
            self._respond(500, {"error": f"{type(exc).__name__}: {exc}", "content": ""})

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()


if __name__ == "__main__":
    main()
