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
import re
import sys
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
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
_METADATA_PARAMS = ("metadata",)
_MEDIA_PATH_PARAMS = ("media_path",)
_MEDIA_PATHS_PARAMS = ("media_paths",)
_MEDIA_PDF_PATH_PARAMS = ("media_pdf_path", "pdf_path")
_MEDIA_PARAMS = ("media",)
_PAYLOAD_PARAMS = ("payload", "request", "state", "data")
_MEDIA_INPUT_MODES = frozenset(("content_parts", "file_path", "both", "cli_arg"))


def _has_private_segment(parts: tuple[str, ...]) -> bool:
    """Return True if ``parts`` contains a ``private`` directory outside macOS ``/private/{var,tmp}``."""
    start = (
        3
        if sys.platform == "darwin"
        and len(parts) >= 3
        and parts[0] == "/"
        and parts[1].lower() == "private"
        and parts[2].lower() in ("var", "tmp")
        else 0
    )
    return any(part.lower() == "private" for part in parts[start:])


def _allowed_media_roots() -> tuple[Path, ...]:
    raw = os.environ.get("ALK_MEDIA_ALLOWED_ROOT") or os.environ.get("ALK_INPUTS_ROOT") or ""
    roots: list[Path] = []
    for chunk in raw.split(os.pathsep):
        cleaned = chunk.strip()
        if cleaned:
            roots.append(Path(cleaned).resolve())
    return tuple(roots)


def _validate_media_path(raw_path: str) -> str:
    """Enforce media_path containment (reject traversal, symlinks, private/, and out-of-root paths)."""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    if "\x00" in cleaned:
        raise ValueError(f"unsafe media_path containing NUL byte: {raw_path!r}")
    raw_segments = [seg for seg in re.split(r"[/\\]+", cleaned) if seg]
    if ".." in raw_segments:
        raise ValueError(f"unsafe media_path traversal rejected: {raw_path!r}")
    p = Path(cleaned)
    if ".." in p.parts or _has_private_segment(p.parts):
        raise ValueError(f"unsafe media_path rejected: {raw_path!r}")
    if p.is_symlink():
        raise ValueError(f"unsafe media_path symlink rejected: {raw_path!r}")
    resolved = p.resolve()
    if _has_private_segment(resolved.parts):
        raise ValueError(f"unsafe media_path under private/ rejected: {raw_path!r}")
    allowed_roots = _allowed_media_roots()
    if allowed_roots and not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ValueError(f"unsafe media_path outside allowed input root: {raw_path!r}")
    return cleaned


def _clean_answer_mapping(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
            cleaned[k.strip()] = v.strip()
    return cleaned


def _resolve_media_input_config(
    payload: dict[str, Any],
) -> tuple[str, str | None, dict[str, str]]:
    """Resolve ``(mode, path_param, answer_mapping)`` from contract/env/payload metadata."""
    mode = "both"
    path_param: str | None = None
    answer_mapping: dict[str, str] = {}

    def _apply_binding(binding: Any) -> None:
        nonlocal mode, path_param
        if not isinstance(binding, Mapping):
            return
        raw_mode = binding.get("mode")
        if isinstance(raw_mode, str) and raw_mode.strip() in _MEDIA_INPUT_MODES:
            mode = raw_mode.strip()
        if "path_param" in binding:
            raw_param = binding.get("path_param")
            if raw_param is None:
                path_param = None
            elif isinstance(raw_param, str) and raw_param.strip():
                path_param = raw_param.strip()
        if "answer_mapping" in binding:
            parsed_map = _clean_answer_mapping(binding.get("answer_mapping"))
            if parsed_map:
                answer_mapping.update(parsed_map)

    contract_path_env = (os.environ.get("ALK_CONTRACT_PATH") or "").strip()
    if not contract_path_env:
        bundle_dir_env = (os.environ.get("ALK_BUNDLE_DIR") or "").strip()
        if bundle_dir_env:
            candidate = Path(bundle_dir_env) / "contract.json"
            if candidate.is_file():
                contract_path_env = str(candidate)
    if contract_path_env:
        try:
            contract_doc = json.loads(Path(contract_path_env).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            contract_doc = None
        if isinstance(contract_doc, Mapping):
            _apply_binding(contract_doc.get("media_input"))

    env_json = (os.environ.get("ALK_MEDIA_INPUT_JSON") or "").strip()
    if env_json:
        try:
            _apply_binding(json.loads(env_json))
        except ValueError:
            pass

    env_mode = (os.environ.get("ALK_MEDIA_INPUT_MODE") or "").strip()
    if env_mode in _MEDIA_INPUT_MODES:
        mode = env_mode
    env_path_param = (os.environ.get("ALK_MEDIA_PATH_PARAM") or "").strip()
    if env_path_param:
        path_param = env_path_param
    env_answer_map = (os.environ.get("ALK_ANSWER_MAPPING_JSON") or "").strip()
    if env_answer_map:
        try:
            answer_mapping.update(_clean_answer_mapping(json.loads(env_answer_map)))
        except ValueError:
            pass

    raw_meta = payload.get("metadata")
    if isinstance(raw_meta, Mapping):
        _apply_binding(raw_meta.get("media_input"))
        meta_mode = raw_meta.get("media_input_mode")
        if isinstance(meta_mode, str) and meta_mode.strip() in _MEDIA_INPUT_MODES:
            mode = meta_mode.strip()
        meta_param = raw_meta.get("media_path_param")
        if isinstance(meta_param, str) and meta_param.strip():
            path_param = meta_param.strip()
        meta_answer_map = _clean_answer_mapping(raw_meta.get("answer_mapping"))
        if meta_answer_map:
            answer_mapping.update(meta_answer_map)

    return mode, path_param, answer_mapping


def _lookup_dot_path(data: Mapping[str, Any], key: str) -> tuple[bool, Any]:
    if key in data:
        return True, data[key]
    if "." not in key:
        return False, None
    cursor: Any = data
    for part in key.split("."):
        if isinstance(cursor, Mapping) and part in cursor:
            cursor = cursor[part]
        else:
            return False, None
    return True, cursor


def remap_answer_fields(
    parsed: Mapping[str, Any], answer_mapping: Mapping[str, str] | None
) -> dict[str, Any]:
    """Simultaneous single-pass key remap immune to chained or cyclic mapping collisions."""
    if not answer_mapping:
        return dict(parsed)
    mapped_sources: set[str] = set()
    mapped_entries: dict[str, Any] = {}
    for raw_src, raw_dst in answer_mapping.items():
        src = str(raw_src or "").strip()
        dst = str(raw_dst or "").strip()
        if not src or not dst:
            continue
        found, value = _lookup_dot_path(parsed, src)
        if found:
            mapped_sources.add(src)
            mapped_entries[dst] = value
    remapped = {k: v for k, v in parsed.items() if k not in mapped_sources}
    remapped.update(mapped_entries)
    return remapped


def _extract_json_object_for_mapping(answer: str) -> dict[str, Any] | None:
    text = answer.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        try:
            parsed = json.loads(fenced.group(1))
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return None


def apply_answer_mapping(
    answer: str, answer_mapping: Mapping[str, str] | None
) -> str:
    """Remap JSON object keys in ``answer`` in a single collision-safe pass."""
    if not answer_mapping or not isinstance(answer, str) or not answer.strip():
        return answer
    parsed = _extract_json_object_for_mapping(answer)
    if parsed is None:
        return answer
    return json.dumps(remap_answer_fields(parsed, answer_mapping), ensure_ascii=False)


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


def _format_attached_media_line(entry: dict[str, Any]) -> str:
    path = entry.get("path")
    if not isinstance(path, str) or not path.strip():
        return ""
    path = path.strip()
    mime = entry.get("mime")
    mime_str = mime.strip() if isinstance(mime, str) and mime.strip() else ""
    if not mime_str:
        input_audio = entry.get("input_audio")
        if isinstance(input_audio, dict) and isinstance(input_audio.get("format"), str):
            fmt = input_audio["format"].strip().lower()
            if fmt:
                mime_str = f"audio/{fmt}"
    return (
        f"Attached file: {path} ({mime_str})"
        if mime_str
        else f"Attached file: {path}"
    )


def _normalize_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    raw = payload.get("metadata")
    if not isinstance(raw, dict):
        return {}
    metadata = dict(raw)
    if "media" in metadata:
        raw_media = metadata.get("media")
        if isinstance(raw_media, dict):
            metadata["media"] = [dict(raw_media)]
        elif isinstance(raw_media, (list, tuple)):
            metadata["media"] = [
                dict(item) for item in raw_media if isinstance(item, dict)
            ]
        elif raw_media is None:
            metadata["media"] = []
    return metadata


def _extract_media_entries(
    payload: dict[str, Any],
    messages: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    metadata = _normalize_metadata(payload)
    raw_media = metadata.get("media")
    if isinstance(raw_media, list) and raw_media:
        validated: list[dict[str, Any]] = []
        for item in raw_media:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            raw_path = entry.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                entry["path"] = _validate_media_path(raw_path)
            validated.append(entry)
        return validated
    sources: list[Any] = []
    new_message = payload.get("new_message")
    if isinstance(new_message, dict) and isinstance(new_message.get("content"), list):
        sources.append(new_message["content"])
    if messages:
        for item in reversed(messages):
            if (
                str(item.get("role") or "").lower() == "user"
                and isinstance(item.get("content"), list)
            ):
                sources.append(item["content"])
                break
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for parts in sources:
        for part in parts:
            if not isinstance(part, dict):
                continue
            path = part.get("path")
            if not isinstance(path, str) or not path.strip():
                continue
            norm_path = _validate_media_path(path)
            if norm_path in seen:
                continue
            seen.add(norm_path)
            entry = dict(part)
            entry["path"] = norm_path
            entries.append(entry)
    return entries


def _media_input_accepts_pdf(payload: dict[str, Any]) -> bool:
    """Return True iff media_input config explicitly declares PDF acceptance."""
    sources: list[Any] = []
    env_json = (os.environ.get("ALK_MEDIA_INPUT_JSON") or "").strip()
    if env_json:
        try:
            sources.append(json.loads(env_json))
        except ValueError:
            pass
    raw_meta = payload.get("metadata")
    if isinstance(raw_meta, Mapping):
        sources.append(raw_meta.get("media_input"))
        sources.append(raw_meta)
    for src in sources:
        if not isinstance(src, Mapping):
            continue
        if src.get("accepts_pdf") is True:
            return True
        for list_key in ("accepted_mimes", "accepts", "formats"):
            vals = src.get(list_key)
            if isinstance(vals, (list, tuple, set)):
                lowered = {str(v).strip().lower() for v in vals}
                if "application/pdf" in lowered or "pdf" in lowered:
                    return True
    return False


def _extract_media_paths_and_pdf(
    payload: dict[str, Any],
    media: list[dict[str, Any]],
) -> tuple[list[str], str]:
    """Return validated ``(media_paths, media_pdf_path)`` for multi-page documents."""
    paths: list[str] = []
    seen: set[str] = set()
    for entry in media:
        p = entry.get("path")
        if isinstance(p, str) and p.strip():
            norm = _validate_media_path(p)
            if norm and norm not in seen:
                seen.add(norm)
                paths.append(norm)
    raw_meta = payload.get("metadata")
    pdf_path = ""
    if isinstance(raw_meta, Mapping):
        raw_paths = raw_meta.get("media_paths")
        if isinstance(raw_paths, (list, tuple)):
            for rp in raw_paths:
                if isinstance(rp, str) and rp.strip():
                    norm = _validate_media_path(rp)
                    if norm and norm not in seen:
                        seen.add(norm)
                        paths.append(norm)
        raw_pdf = raw_meta.get("media_pdf_path")
        if isinstance(raw_pdf, str) and raw_pdf.strip():
            pdf_path = _validate_media_path(raw_pdf)
    return paths, pdf_path


def _first_media_path(media: list[dict[str, Any]]) -> str:
    for entry in media:
        path = entry.get("path")
        if isinstance(path, str) and path.strip():
            return path.strip()
    return ""


def _extract_content_blocks(
    value: Any,
    *,
    media: list[dict[str, Any]] | None = None,
    include_media_lines: bool = True,
) -> str:
    """The caller's own words from a message's content. Only the input is read this way;
    a reply's text is read by ``_text_of``."""
    pieces: list[str] = []
    seen_paths: set[str] = set()
    if isinstance(value, str):
        if value:
            pieces.append(value)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                if item:
                    pieces.append(item)
            elif isinstance(item, dict):
                if isinstance(item.get("text"), str):
                    if item["text"]:
                        pieces.append(item["text"])
                elif isinstance(item.get("content"), str):
                    if item["content"]:
                        pieces.append(item["content"])
                part_path = item.get("path")
                if include_media_lines and isinstance(part_path, str) and part_path.strip():
                    norm_path = _validate_media_path(part_path)
                    if norm_path not in seen_paths:
                        seen_paths.add(norm_path)
                        line = _format_attached_media_line({**item, "path": norm_path})
                        if line:
                            pieces.append(line)
    elif value is not None:
        rendered = str(value)
        if rendered:
            pieces.append(rendered)
    if include_media_lines and media:
        for entry in media:
            if not isinstance(entry, dict):
                continue
            raw_path = entry.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            norm_path = _validate_media_path(raw_path)
            if norm_path in seen_paths:
                continue
            seen_paths.add(norm_path)
            line = _format_attached_media_line({**entry, "path": norm_path})
            if line:
                pieces.append(line)
    return "\n".join(piece for piece in pieces if piece)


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
_ANSWER_KEYS = ("output", "result", "response", "text", "answer", "final_result")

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


def _object_text(value: Any) -> str:
    """The reply in an object that is not a dict.

    A number is its digits and bytes are their text. A message, a block or a list of
    them is read by the shared rule; else a ``text``, ``output``, ``result`` or
    ``response`` field is (a LlamaIndex ``Response`` keeps its text in ``response``).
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
    for attr in ("text", "output", "result", "response"):
        candidate = getattr(value, attr, None)
        if isinstance(candidate, (str, list)):
            return _reply_text(candidate)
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
        body = {"content": _object_text(value)}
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


def _strip_media_content_parts(
    messages: list[dict[str, Any]],
    media: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Strip base64/multimodal blocks from messages for file_path / cli_arg delivery modes."""
    stripped: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        content = msg.get("content")
        if isinstance(content, list):
            attach = media if idx == len(messages) - 1 else None
            text = _extract_content_blocks(content, media=attach, include_media_lines=True)
            stripped.append({**msg, "content": text})
        else:
            stripped.append(dict(msg))
    return stripped


def _utterance_and_messages(
    payload: dict[str, Any],
    *,
    mode: str = "both",
) -> tuple[str, list[dict[str, Any]], str]:
    raw_messages = payload.get("messages")
    messages = (
        [item for item in raw_messages if isinstance(item, dict)]
        if isinstance(raw_messages, list)
        else []
    )
    media = _extract_media_entries(payload, messages)
    include_media_lines = mode in ("file_path", "both", "cli_arg")
    allow_content_parts = mode in ("content_parts", "both")
    new_message = payload.get("new_message")
    raw_content: Any = None
    if isinstance(new_message, dict) and new_message.get("content") is not None:
        if _extract_content_blocks(
            new_message.get("content"), include_media_lines=include_media_lines
        ):
            raw_content = new_message.get("content")
    if raw_content is None:
        for item in reversed(messages):
            if (
                str(item.get("role") or "").lower() == "user"
                and item.get("content") is not None
            ):
                if _extract_content_blocks(
                    item.get("content"), include_media_lines=include_media_lines
                ):
                    raw_content = item.get("content")
                    break
    utterance = _extract_content_blocks(
        raw_content,
        media=media if include_media_lines else None,
        include_media_lines=include_media_lines,
    )
    if (
        not messages
        and isinstance(new_message, dict)
        and isinstance(new_message.get("content"), list)
    ):
        messages = [
            {
                "role": str(new_message.get("role") or "user"),
                "content": new_message["content"],
            }
        ]
    elif not messages and utterance:
        messages = [{"role": "user", "content": utterance}]
    if not allow_content_parts and messages:
        messages = _strip_media_content_parts(messages, media)
    thread_id = str(payload.get("thread_id") or "")
    return utterance, messages, thread_id


def _build_agent_input(payload: dict[str, Any]) -> Any:
    if AgentInput is not None:
        if isinstance(payload.get("metadata"), dict) and "media" in payload["metadata"]:
            normalized_payload = {**payload, "metadata": _normalize_metadata(payload)}
            return AgentInput.model_validate(normalized_payload)
        return AgentInput.model_validate(payload)
    utterance, messages, thread_id = _utterance_and_messages(payload)
    return SimpleNamespace(
        thread_id=thread_id,
        messages=messages,
        new_message=payload.get("new_message")
        or {"role": "user", "content": utterance},
        metadata=_normalize_metadata(payload),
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
    mode, path_param, _answer_mapping = _resolve_media_input_config(payload)
    allow_file_path = mode in ("file_path", "both", "cli_arg")
    utterance, messages, thread_id = _utterance_and_messages(payload, mode=mode)
    metadata = _normalize_metadata(payload)
    raw_messages = payload.get("messages")
    raw_message_list = (
        [item for item in raw_messages if isinstance(item, dict)]
        if isinstance(raw_messages, list)
        else []
    )
    media = _extract_media_entries(payload, raw_message_list)
    media_paths, media_pdf_path = _extract_media_paths_and_pdf(payload, media)
    accepts_pdf = _media_input_accepts_pdf(payload)
    default_media_path = (
        media_pdf_path
        if (media_pdf_path and accepts_pdf)
        else _first_media_path(media)
    )
    media_path = default_media_path if allow_file_path else ""
    effective_media = media if allow_file_path else []
    effective_media_paths = media_paths if allow_file_path else []
    effective_pdf_path = media_pdf_path if allow_file_path else ""
    if allow_file_path and len(effective_media_paths) > 1:
        metadata["media_paths"] = list(effective_media_paths)
    if allow_file_path and effective_pdf_path:
        metadata["media_pdf_path"] = effective_pdf_path
    media_path_params: tuple[str, ...] = (
        tuple(dict.fromkeys((path_param, *_MEDIA_PATH_PARAMS)))
        if path_param
        else _MEDIA_PATH_PARAMS
    )
    has_metadata_in_payload = isinstance(payload.get("metadata"), dict)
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
    # Honor an explicit configured path_param before _PROMPT_PARAMS so e.g. path_param="input"
    # receives the file path rather than the text prompt.
    if allow_file_path and path_param and path_param in param_map:
        bound_kwargs[path_param] = media_path
    for name in _PROMPT_PARAMS:
        if name in param_map and name not in bound_kwargs:
            bound_kwargs[name] = utterance
            matched = True
            break
    for name in _MESSAGES_PARAMS:
        if name in param_map and name not in bound_kwargs:
            bound_kwargs[name] = messages
            matched = True
            break
    for name in _THREAD_PARAMS:
        if name in param_map and name not in bound_kwargs:
            bound_kwargs[name] = thread_id
            break
    for name in _METADATA_PARAMS:
        if name in param_map and name not in bound_kwargs:
            bound_kwargs[name] = metadata
            break
    for name in media_path_params:
        if name in param_map and name not in bound_kwargs:
            if allow_file_path:
                bound_kwargs[name] = media_path
                break
            if param_map[name].default is inspect.Parameter.empty:
                bound_kwargs[name] = ""
                break
    for name in _MEDIA_PARAMS:
        if name in param_map and name not in bound_kwargs:
            if allow_file_path:
                bound_kwargs[name] = effective_media
                break
            if param_map[name].default is inspect.Parameter.empty:
                bound_kwargs[name] = []
                break
    for name in _MEDIA_PATHS_PARAMS:
        if name in param_map and name not in bound_kwargs:
            if allow_file_path:
                bound_kwargs[name] = effective_media_paths
                break
            if param_map[name].default is inspect.Parameter.empty:
                bound_kwargs[name] = []
                break
    for name in _MEDIA_PDF_PATH_PARAMS:
        if name in param_map and name not in bound_kwargs:
            if allow_file_path:
                bound_kwargs[name] = effective_pdf_path
                break
            if param_map[name].default is inspect.Parameter.empty:
                bound_kwargs[name] = ""
                break
    if not matched:
        for name in _PAYLOAD_PARAMS:
            if name in param_map and name not in bound_kwargs:
                bound_kwargs[name] = payload
                matched = True
                break
    if not matched and any(
        name in bound_kwargs
        for name in (
            *media_path_params,
            *_MEDIA_PATHS_PARAMS,
            *_MEDIA_PDF_PATH_PARAMS,
            *_MEDIA_PARAMS,
            *_METADATA_PARAMS,
        )
    ):
        required_unmatched = [
            p
            for p in params
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
            and p.default is inspect.Parameter.empty
            and p.name not in bound_kwargs
        ]
        if not required_unmatched:
            matched = True

    if matched:
        pos_args: list[Any] = []
        kw_args: dict[str, Any] = {}
        for p in params:
            if p.name in bound_kwargs:
                if p.kind is inspect.Parameter.POSITIONAL_ONLY:
                    pos_args.append(bound_kwargs[p.name])
                else:
                    kw_args[p.name] = bound_kwargs[p.name]
        if has_var_kw and "metadata" not in kw_args and has_metadata_in_payload:
            kw_args["metadata"] = metadata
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
        all_kw: dict[str, Any] = {
            "prompt": utterance,
            "message": utterance,
            "query": utterance,
            "task": utterance,
            "input": utterance,
            "messages": messages,
            "thread_id": thread_id,
        }
        if has_metadata_in_payload:
            all_kw["metadata"] = metadata
        if allow_file_path and media:
            all_kw["media"] = effective_media
            all_kw["media_path"] = media_path
            if effective_media_paths:
                all_kw["media_paths"] = effective_media_paths
            if effective_pdf_path:
                all_kw["media_pdf_path"] = effective_pdf_path
            if path_param:
                all_kw[path_param] = media_path
        return callback(**all_kw)
    if positional or has_var_pos:
        extra_kw = {
            p.name: bound_kwargs[p.name]
            for p in params[1:]
            if p.name in bound_kwargs
            and p.kind
            in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            )
        }
        if has_var_kw and "metadata" not in extra_kw and has_metadata_in_payload:
            extra_kw["metadata"] = metadata
        first_arg = utterance
        if (
            mode in ("file_path", "cli_arg")
            and media_path
            and len(positional) == 1
            and positional[0].name not in _PROMPT_PARAMS
            and not extra_kw
        ):
            first_arg = media_path
        return callback(first_arg, **extra_kw)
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
    # P1-6: Answer mapping is applied exclusively on the controller side (hosted_scheduler)
    # so chained/cyclic answer_mapping definitions are never double-applied here.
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
