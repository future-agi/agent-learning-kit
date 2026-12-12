"""Reduce a model reply's ``content`` to the text a transcript should show.

The hosted adapters under ``fi.alk.harness`` carry a verbatim copy of the marked region below
(they run in the agent's own venv, which may hold a ``fi.simulate`` without this module);
``tests/simulate/test_content_text.py`` fails if the copies drift.
"""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from datetime import date
from datetime import time as time_of_day
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional
from uuid import UUID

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

# What ``fi.simulate.agent.generic`` reads from this module: one rule, three copies of it.
text_of = _text_of
field = _field
stream_event_text = _stream_event_text
is_agent_message = _is_message
is_agent_turn = _is_agent_turn
after_the_caller = _after_the_caller
is_reply_item = _is_reply_item
is_history_item = _is_history_item
is_block_or_message = _is_block_or_message
is_untyped_text = _is_untyped_text
CHAT_ROLES = _CHAT_ROLES
ENVELOPE_KINDS = _ENVELOPE_KINDS
REPLY_ITEM_KINDS = _REPLY_ITEM_KINDS
MOST_DEPTH = _MOST_DEPTH
SPOKEN_KINDS = _SPOKEN_KINDS

# Typed records that carry a content which is not what the agent said: a message of a tool, the
# caller or the system by its class name, a thought, and the AutoGen kinds that hold routing,
# raw tool output or a structured payload.
_NOT_SPOKEN_KINDS = frozenset(
    (
        "ToolMessage",
        "HumanMessage",
        "SystemMessage",
        "FunctionMessage",
        "ToolCallSummaryMessage",
        "HandoffMessage",
        "StructuredMessage",
        "thought",
    )
)


def is_agent_event(value: Any) -> bool:
    """A record whose content is not the agent's answer: a listed kind, or an AutoGen event."""
    kind = _field(value, "type")
    if not isinstance(kind, str) or not _has_field(value, "content"):
        return False
    if kind in _NOT_SPOKEN_KINDS:
        return True
    return kind.endswith("Event") and isinstance(_field(value, "source"), str)


# --- Reading a whole reply, for the generic wrapper. The hosted adapters do not copy this. ---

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


def _present(node: Any, name: str) -> tuple:
    if isinstance(node, Mapping):
        return (name in node, node.get(name))
    return (hasattr(node, name), getattr(node, name, None))


def _readable(value: Any, depth: int = 0, is_node: bool = True) -> Any:
    """``value`` cut down to what ``text_of`` reads, with nothing it would print whole.

    ``text_of`` ends in ``str(content)`` for a node that has no string ``type`` and no
    ``content``. That tail is shared with the hosted adapters, so it is closed here: such a node
    is replaced by None (no text), and fields ``text_of`` never reads are left out.
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if depth > MOST_DEPTH:
        return None
    if isinstance(value, (list, tuple)):
        return [_readable(item, depth + 1, False) for item in value]
    if not isinstance(value, Mapping) and _object_mapping(value) is not None:
        value = _object_mapping(value)
    kept: Dict[str, Any] = {}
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


def _answer_text(value: Any) -> str:
    """The one way text leaves a message, a content block, or a list of them."""
    return text_of(_readable(value))


def _content_blocks_text(value: Any) -> str:
    return _answer_text(value) if isinstance(value, (str, list, tuple)) else ""


def _is_bare_block_list(value: Any) -> bool:
    """True for a list that is one reply's content blocks, not a message history."""
    if not isinstance(value, (list, tuple)) or not value:
        return False
    if any(isinstance(item, (str, bytes)) or is_history_item(item) for item in value):
        return False
    return any(is_block_or_message(item) or is_untyped_text(item) for item in value)


def _list_text(items: Any) -> Optional[str]:
    """Reply text of a list: one reply's blocks, or the last message of a history.

    None when the list is neither (a list of records), so the caller keeps its own fallback.
    """
    if not items:
        return None
    if _is_bare_block_list(items):
        return _answer_text(items)
    if any(is_agent_message(item) for item in items):
        return _answer_text(items)  # its history rule and depth bound apply
    if any(is_history_item(item) for item in items):
        # Only the agent's own turn after the caller's last message is its reply: a history of
        # the caller's words, or of tool output, has none, and never gives those words, or an
        # earlier exchange's reply, back as the answer.
        agent_turns = [item for item in _after_the_caller(items) if is_agent_turn(item)]
        return _message_content(agent_turns[-1]) if agent_turns else ""
    if any(is_block_or_message(item) for item in items):
        return _answer_text(items)
    return None


def _looks_like_parts(value: Any, parts: Any) -> bool:
    """True for a Gemini ``Content`` (a role and its parts), not a record with a ``parts`` field."""
    if _field(value, "role") in CHAT_ROLES:
        return True
    return any(is_block_or_message(part) or is_untyped_text(part) for part in parts)


def _has_field(item: Any, name: str) -> bool:
    if isinstance(item, Mapping):
        return name in item
    return hasattr(item, name)


def _is_single_reply(value: Any) -> bool:
    """True when one value (not a list) is a message, a block or a thinking part.

    A record that merely has a ``type`` or ``role`` of its own (``{"type": "user", "id": 1}``,
    ``{"type": "message", "text": "..."}``) is not one; it stays JSON.
    """
    if isinstance(value, (list, tuple)):
        return False
    kind = _field(value, "type")
    if kind is None:
        return is_block_or_message(value) and (
            _has_field(value, "content")
            or _field(value, "thought") is True
            or _field(value, "reasoningContent") is not None
        )
    if kind in ENVELOPE_KINDS or kind in SPOKEN_KINDS:
        return _has_field(value, "content")
    if kind in ("text", "output_text"):
        return isinstance(_field(value, "text"), (str, dict))
    if kind == "refusal":
        return _field(value, "refusal") is not None
    return kind in REPLY_ITEM_KINDS


def _undump_message(value: Any) -> Any:
    """A LangChain ``message_to_dict`` item as the flat message it dumps, else the value itself.

    ``{"type": "ai", "data": {"content": [...]}}`` becomes ``{"type": "ai", "content": [...]}``;
    a list is unwrapped item by item, so a ``messages_to_dict`` history reads as a history.
    """
    if isinstance(value, (list, tuple)):
        return [_undump_message(item) for item in value]
    kind = _field(value, "type")
    data = _field(value, "data")
    if kind in ENVELOPE_KINDS and isinstance(data, Mapping) and "content" in data:
        return {**data, "type": kind}
    return value


def _read_reply(value: Any) -> Optional[str]:
    """Answer text of a message, a block, or a list of them; None when no reader knows the shape."""
    parts = _field(value, "parts")
    if isinstance(parts, (list, tuple)) and _looks_like_parts(value, parts):
        return _answer_text(parts)
    value = _undump_message(value)
    message = _field(value, "message")
    if (
        message is not None
        and _field(value, "role") is None
        and _field(value, "type") is None
        and (_has_field(message, "role") or _has_field(message, "content"))
        and is_block_or_message(message)
    ):
        return _agents_message_content(message)
    if isinstance(value, (list, tuple)):
        return _list_text(value)
    if _is_single_reply(value):
        return _answer_text(value)
    return None


def _reply_text(value: Any) -> str:
    """Answer text for a message, a block, or a list of them, else the stringified value."""
    text = _read_reply(value)
    return _stringify(value) if text is None else text


def _choices_content(choices: Any) -> str:
    if not choices:
        return ""
    first = choices[0]
    message = _field(first, "message") or _field(first, "delta")
    if message:
        return _message_content(message)
    text = _field(first, "text")
    return text if isinstance(text, str) else ""


def _stream_delta_text(delta: Any) -> str:
    """Text of a streamed delta: its string ``content``, ``text`` or ``refusal``, else nothing.

    A delta is read for those three fields only; it is never dumped, so a reasoning field, a tool
    call's arguments or a signature next to them cannot reach a transcript.
    """
    if isinstance(delta, str):
        return delta
    if isinstance(delta, (list, tuple)):
        return _content_blocks_text(delta)
    for name in ("content", "text", "refusal"):
        value = _field(delta, name)
        if isinstance(value, str):
            return value
        if isinstance(value, (list, tuple)):
            blocks = _content_blocks_text(value)
            if blocks:
                return blocks
    return ""


def _stream_message_text(message: Any) -> str:
    """Text of a streamed ``message`` or ``chunk``: a message or block as in a whole reply, else a delta."""
    if isinstance(message, str):
        return message
    if _is_single_reply(message):
        return _agents_message_content(message)
    return _stream_delta_text(message)


def _stream_choices_text(choices: Any) -> str:
    """Text of the first choice of a streamed chunk: its delta, else its message, else its text."""
    if not choices:
        return ""
    first = choices[0]
    delta = _field(first, "delta")
    if delta is not None:
        return _stream_message_text(delta)
    message = _field(first, "message")
    if message is not None:
        return _stream_message_text(message)
    return _stream_delta_text(first)


def _agents_message_content(message: Any) -> str:
    """The text of one message of a reply, and nothing when the caller, the system or a tool said it."""
    kind = _field(message, "type")
    if kind in ("human", "tool", "system", "user") or _said_by_another(message):
        return ""
    return _message_content(message)


# Block types that carry the caller's own text.
_CALLER_TEXT_KINDS = ("text", "input_text", "output_text")


def _caller_text(message: Any) -> str:
    """The caller's own words in a message: no speaker check, since the caller said them.

    A typed message (``{"type": "human", ...}``, ``{"type": "message", "role": "user", ...}``)
    gives its ``content``; a list of blocks gives the text of its ``text`` and ``input_text``
    blocks and of its strings, joined with a newline. Anything else is read as before.
    """
    if message is None:
        return ""
    if isinstance(message, str):
        return message
    content = _field(message, "content")
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        pieces = []
        for block in content:
            if isinstance(block, str):
                pieces.append(block)
                continue
            kind = _field(block, "type")
            text = _field(block, "text")
            if (kind is None or kind in _CALLER_TEXT_KINDS) and isinstance(text, str):
                pieces.append(text)
        return "\n".join(piece for piece in pieces if piece)
    return _message_content(message)


def _message_content(message: Any) -> str:
    if message is None:
        return ""
    if isinstance(message, str):
        return message
    kind = _field(message, "type")
    if isinstance(kind, str):
        return _answer_text(
            message
        )  # a typed block or message: only its own text rules
    if _field(message, "thought") is True:
        return ""
    if isinstance(message, dict):
        if "content" in message and message["content"] is not None:
            return _content_text(message["content"])
        if "text" in message and message["text"] is not None:
            return _answer_text([message])
        if "parts" in message:
            return _answer_text(message["parts"])
    else:
        for attr in ("content", "text"):
            if hasattr(message, attr):
                value = getattr(message, attr)
                if value is not None:
                    if attr == "text":
                        return _answer_text([message])
                    return _content_text(value)
        parts = getattr(message, "parts", None)
        if isinstance(parts, (list, tuple)):
            return _answer_text(parts)
    return _plain_json(message)


def _content_text(content: Any) -> str:
    """Text of a message's ``content``: a string, blocks, or a nested message; never a record."""
    block_text = _content_blocks_text(content)
    if block_text:
        return block_text
    text = _read_reply(content)
    if text is not None:
        return text
    if isinstance(content, (bool, int, float)):
        return str(content)
    return ""


def _is_empty_reply(raw: Any) -> bool:
    if raw is None:
        return True
    if isinstance(raw, (str, bytes, list, tuple, set, dict)):
        return not raw
    return False


def _names_and_rest(names: Any) -> tuple[List[str], int]:
    """The names that are plain identifiers (at most 64 characters), and how many were not.

    A key or a type name can be a value (an id, an email address); only an identifier is named.
    """
    named = sorted(
        {name for name in names if isinstance(name, str) and _is_plain_name(name)}
    )
    rest = len({str(name) for name in names}) - len(named)
    return named[:50], rest


def _is_plain_name(name: str) -> bool:
    return name.isidentifier() and name.isascii() and len(name) <= 64


def _unreadable_record(raw: Any) -> Dict[str, Any]:
    """What was not read: the value's type name and its top-level key names, never a value."""
    try:
        mapped = _object_mapping(raw)
    except RecursionError:
        return {"type": type(raw).__name__, "keys": [], "other_keys": 0}
    if mapped is None and not isinstance(raw, (list, tuple, set)):
        mapped = getattr(raw, "__dict__", None)
    keys, rest = _names_and_rest(list(mapped) if isinstance(mapped, Mapping) else [])
    return {"type": type(raw).__name__, "keys": keys, "other_keys": rest}


def _unreadable_stream_record(chunks: List[Any]) -> Dict[str, Any]:
    """What a stream held that gave no text: chunk type names and top-level key names only."""
    kinds = set()
    keys = set()
    for chunk in chunks:
        kind = _field(chunk, "type")
        if isinstance(kind, str):
            kinds.add(kind)
        try:
            mapped = _object_mapping(chunk)
        except RecursionError:
            continue
        if mapped is None:
            mapped = getattr(chunk, "__dict__", None)
        if isinstance(mapped, Mapping):
            keys.update(str(key) for key in mapped)
    named_keys, other_keys = _names_and_rest(keys)
    named_kinds, other_kinds = _names_and_rest(kinds)
    return {
        "type": "stream",
        "keys": named_keys,
        "other_keys": other_keys,
        "chunk_types": named_kinds,
        "other_chunk_types": other_kinds,
    }


def _stringify(value: Any) -> str:
    """Text for a value no reader recognised: the one last resort.

    A string, a number or a boolean as it is. Plain data (mappings, lists, strings, numbers,
    booleans, null) in which no part looks like a message goes out as JSON. A value in which
    some part does is walked and only the answer text it holds goes out. Anything else, an
    object of any other kind, gives nothing: an object's printed form is never a reply.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (bool, int, float, *_VALUE_TYPES)):
        return str(value)
    plain = _plain_value(value)
    return _plain_json(plain) or _found_text(plain)


# Values a record may hold that JSON writes as text.
_VALUE_TYPES = (date, time_of_day, Decimal, UUID, Enum)


_REASONING_KEYS = frozenset(
    {
        "thinking",
        "thoughts",
        "thought_signature",
        "signature",
        "encrypted_content",
        "reasoning",
        "reasoning_content",
        "reasoningContent",
    }
)


_REASONING_ITEM_KINDS = frozenset(
    {"thinking", "redacted_thinking", "reasoning", "reasoning_content"}
)


def _scrubbed(node: Any) -> Any:
    """Plain data without reasoning items or the keys that carry reasoning or its signature.

    A second line only: a value that looks like a message never reaches the dump, and a list of
    keys cannot name every provider's next field.
    """
    if isinstance(node, Mapping):
        return {
            key: _scrubbed(item)
            for key, item in node.items()
            if key not in _REASONING_KEYS
        }
    if isinstance(node, (list, tuple)):
        return [
            _scrubbed(item)
            for item in node
            if not (
                isinstance(item, Mapping)
                and (
                    (
                        isinstance(item.get("type"), str)
                        and item["type"] in _REASONING_ITEM_KINDS
                    )
                    or item.get("thought") is True
                )
            )
        ]
    return node


def _plain_json(value: Any) -> str:
    """JSON for plain data in which no part looks like a message, else nothing."""
    plain = _plain_value(value)
    if isinstance(plain, (dict, list, tuple)) and _is_plain_data(plain):
        scrubbed = _scrubbed(plain)
        return json.dumps(scrubbed, default=str) if scrubbed or not plain else ""
    return ""


def _message_like(node: Any) -> bool:
    """True when a part looks like a message or a content block (or cannot be told)."""
    if not isinstance(node, Mapping):
        return True
    role, kind = node.get("role"), node.get("type")
    if isinstance(role, str) and role in CHAT_ROLES:
        return True
    if isinstance(kind, str) and kind in REPLY_ITEM_KINDS:
        return True
    if node.get("thought") is True:
        return True
    if any(key in node for key in ("content", "candidates", "choices", "messages")):
        return True
    if "parts" in node:
        parts = node["parts"]
        # A list of bare strings or of records with no text is a record's own field.
        if not isinstance(parts, (list, tuple)) or _looks_like_parts(node, parts):
            return True
    data = node.get("data")
    return isinstance(data, Mapping) and "content" in data


def _is_plain_data(node: Any, depth: int = 0) -> bool:
    """Mappings, lists, strings, numbers, booleans, null and plain values (dates, decimals, ids,
    enums) with no part that looks like a message."""
    if node is None or isinstance(node, (str, bool, int, float, *_VALUE_TYPES)):
        return True
    if depth > MOST_DEPTH:
        return False
    if isinstance(node, Mapping):
        return not _message_like(node) and all(
            _is_plain_data(item, depth + 1) for item in node.values()
        )
    if isinstance(node, (list, tuple)):
        return all(_is_plain_data(item, depth + 1) for item in node)
    return False


def _found_text(node: Any, depth: int = 0) -> str:
    """Only the answer text a walk of ``node`` finds; a part is never printed whole."""
    if (
        depth > MOST_DEPTH
        or node is None
        or isinstance(node, (str, bytes, bool, int, float, *_VALUE_TYPES))
    ):
        return ""
    text = _read_reply(node)
    if text is not None:
        return text
    if isinstance(node, (list, tuple)):
        children = list(node)
    else:
        kind = _field(node, "type")
        if isinstance(kind, str):
            return _answer_text(node)
        if _field(node, "thought") is True:
            return ""
        if _field(node, "choices"):
            return _choices_content(_field(node, "choices"))
        candidates = _field(node, "candidates")
        if isinstance(candidates, (list, tuple)) and candidates:
            return _reply_content(_field(candidates[0], "content"))
        role = _field(node, "role")
        if (
            (isinstance(role, str) and role in CHAT_ROLES)
            or _has_field(node, "content")
            or _has_field(node, "messages")
        ):
            return _message_content(node)
        if isinstance(node, Mapping):
            children = list(node.values())
        else:
            children = list(getattr(node, "__dict__", {}).values())
    pieces = (_found_text(child, depth + 1) for child in children)
    return " ".join(piece for piece in pieces if piece)


def _reply_content(content: Any) -> str:
    text = _read_reply(content)
    return "" if text is None else text


def _object_mapping(value: Any) -> Optional[Dict[str, Any]]:
    if isinstance(value, Mapping):
        return {str(key): _plain_value(item) for key, item in value.items()}
    if is_dataclass(value) and not isinstance(value, type):
        return {str(key): _plain_value(item) for key, item in asdict(value).items()}
    for method_name in ("model_dump", "dict"):
        method = getattr(value, method_name, None)
        if not callable(method):
            continue
        try:
            dumped = method()
        except TypeError:
            try:
                dumped = method(mode="json")
            except TypeError:
                continue
        if isinstance(dumped, Mapping):
            return {str(key): _plain_value(item) for key, item in dumped.items()}
    return None


def _plain_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        return {str(key): _plain_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain_value(item) for item in value]
    mapping = _object_mapping(value)
    if mapping is not None:
        return mapping
    return value


# Public names for the readers other modules of the kit use.
answer_text = _answer_text
content_blocks_text = _content_blocks_text
is_single_reply = _is_single_reply
stream_choices_text = _stream_choices_text
stream_message_text = _stream_message_text
list_text = _list_text
looks_like_parts = _looks_like_parts
reply_text = _reply_text
choices_content = _choices_content
message_content = _message_content
caller_text = _caller_text
agents_message_content = _agents_message_content
is_empty_reply = _is_empty_reply
unreadable_record = _unreadable_record
unreadable_stream_record = _unreadable_stream_record
stringify = _stringify
object_mapping = _object_mapping
plain_value = _plain_value
