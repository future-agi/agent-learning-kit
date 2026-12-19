"""Pure protocol translation and SSE stream accumulation for PolicyRelay v2 and PolicyCaptureProxy.

Zero I/O: converts Anthropic Messages, OpenAI Responses, and Google GenAI requests into OpenAI
``/v1/chat/completions`` payloads (and converts chat completions back into each protocol's JSON or
SSE event format) while preserving exact prompt-prefix determinism across turns.
"""

from __future__ import annotations

import codecs
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

ProtocolName = Literal["chat", "messages", "responses", "genai"]

_GENAI_PATH_RE = re.compile(
    r"^/v1beta/models/([^/:]+):(stream)?[Gg]enerateContent$"
)

_SERVER_TOOL_PREFIXES = (
    "web_search",
    "web_fetch",
    "code_execution",
    "local_shell",
    "computer_use",
    "file_search",
    "image_generation",
    "mcp",
)

_DROPPED_TOP_LEVEL_FIELDS = frozenset(
    {
        "thinking",
        "output_config",
        "metadata",
        "store",
        "include",
        "client_metadata",
        "cache_control",
        "context_management",
        "service_tier",
        "prompt_cache_key",
        "safety_identifier",
        "reasoning",
        "betas",
    }
)


class UnsupportedFeatureError(ValueError):
    """Raised when an inbound request uses a feature that cannot be faithfully translated."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "unsupported_feature",
        status: int = 400,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class ToolArgs:
    """Thread-safe bounded LRU cache of raw tool-call argument strings keyed by tool-call ID.

    Harnesses such as Claude Code parse tool-call JSON and resend structured dicts on subsequent
    turns. Remembering the original raw argument string lets us re-emit the exact string the model
    sampled whenever the parsed value matches, keeping the rendered prompt a strict token prefix.
    """

    DEFAULT_MAX_ENTRIES = 4096

    def __init__(self, *, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(1, int(max_entries))
        self._raw_by_id: OrderedDict[str, str] = OrderedDict()
        self._parsed_by_id: dict[str, Any] = {}

    def remember(self, call_id: str, raw_arguments: str) -> None:
        if not call_id:
            return
        try:
            parsed = json.loads(raw_arguments)
        except (ValueError, TypeError):
            parsed = None
        with self._lock:
            self._raw_by_id[call_id] = raw_arguments
            self._raw_by_id.move_to_end(call_id)
            self._parsed_by_id[call_id] = parsed
            while len(self._raw_by_id) > self._max_entries:
                evicted_id, _ = self._raw_by_id.popitem(last=False)
                self._parsed_by_id.pop(evicted_id, None)

    def resolve(self, call_id: str, value: Any) -> str:
        if isinstance(value, str):
            with self._lock:
                raw = self._raw_by_id.get(call_id)
                if raw is not None and raw == value:
                    self._raw_by_id.move_to_end(call_id)
                    return raw
            return value
        with self._lock:
            raw = self._raw_by_id.get(call_id)
            parsed = self._parsed_by_id.get(call_id)
            if raw is not None and parsed is not None and parsed == value:
                self._raw_by_id.move_to_end(call_id)
                return raw
        return json.dumps(value if value is not None else {}, ensure_ascii=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._raw_by_id)

    def remember_result(self, result: ChatResult) -> None:
        for tc in result.tool_calls:
            self.remember(tc.id, tc.arguments)


@dataclass(frozen=True)
class ChatToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ChatCall:
    payload: dict[str, Any]
    wants_stream: bool
    dropped_tools: tuple[str, ...] = ()
    custom_tool_names: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ChatResult:
    id: str
    model: str
    content: str = ""
    reasoning: str = ""
    tool_calls: tuple[ChatToolCall, ...] = ()
    finish_reason: str | None = None
    prompt_token_ids: tuple[int, ...] = ()
    completion_token_ids: tuple[int, ...] = ()
    logprobs: tuple[float, ...] = ()
    usage: dict[str, int] = field(default_factory=dict)
    custom_tool_names: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Codec:
    name: ProtocolName
    to_chat: Callable[[Mapping[str, Any], ToolArgs], ChatCall]
    to_json: Callable[[ChatResult, str], dict[str, Any]]
    to_events: Callable[[ChatResult, str], Iterable[bytes]]
    heartbeat: bytes
    error: Callable[[int, str, str], dict[str, Any]]


def _is_server_tool_type(tool_type: str) -> bool:
    lowered = tool_type.strip().lower()
    if not lowered:
        return False
    return any(
        lowered == prefix or lowered.startswith((prefix + "_", prefix + "-"))
        for prefix in _SERVER_TOOL_PREFIXES
    )


def _strip_cache_control(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {
            k: _strip_cache_control(v)
            for k, v in obj.items()
            if k != "cache_control"
        }
    if isinstance(obj, list):
        return [_strip_cache_control(item) for item in obj]
    return obj


def _extract_token_ids_list(raw: Any) -> list[int] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise TypeError("token IDs must be a list")
    return [int(tok) for tok in raw]


def _extract_choice_logprobs(lp_obj: Any) -> list[float] | None:
    if lp_obj is None:
        return None
    if isinstance(lp_obj, Mapping):
        content = lp_obj.get("content")
        if isinstance(content, list):
            out: list[float] = []
            for item in content:
                if isinstance(item, Mapping) and item.get("logprob") is not None:
                    out.append(float(item["logprob"]))
            return out
        token_logprobs = lp_obj.get("token_logprobs")
        if isinstance(token_logprobs, list):
            return [float(x) if x is not None else 0.0 for x in token_logprobs]
    if isinstance(lp_obj, list):
        return [float(x) for x in lp_obj]
    return None


class ChatStream:
    """Accumulates ``/v1/chat/completions`` SSE chunks into a :class:`ChatResult`.

    Handles:
    - Chunk splits across arbitrary byte boundaries (including mid-UTF-8 sequences).
    - ``prompt_token_ids`` appearing on ANY chunk (first, intermediate, or last).
    - Empty deltas (``delta: {}``) that still carry ``token_ids`` / ``logprobs``.
    - Tool call deltas streamed piecewise by ``index``.
    - Reasoning deltas (``reasoning_content`` or ``reasoning``).
    - Both ``finish_reason`` and ``[DONE]`` required for :attr:`complete`.
    """

    def __init__(self, *, custom_tool_names: frozenset[str] = frozenset()) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._buffer = ""
        self._id: str = ""
        self._model: str = ""
        self._content_parts: list[str] = []
        self._reasoning_parts: list[str] = []
        self._tool_calls: dict[int, dict[str, str]] = {}
        self._finish_reason: str | None = None
        self._saw_done: bool = False
        self._malformed: bool = False
        self._prompt_token_ids: list[int] | None = None
        self._completion_token_ids: list[int] = []
        self._logprobs: list[float] = []
        self._saw_completion_token_ids: bool = False
        self._saw_logprobs: bool = False
        self._usage: dict[str, int] = {}
        self._custom_tool_names = custom_tool_names

    def feed(self, piece: bytes) -> None:
        if not piece:
            return
        try:
            text = self._decoder.decode(piece, final=False)
        except UnicodeDecodeError:
            self._malformed = True
            return
        if not text:
            return
        self._buffer += text
        self._drain_lines(final=False)

    def finish(self) -> None:
        """Flush any trailing buffered bytes at EOF."""
        try:
            tail = self._decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            self._malformed = True
            return
        if tail:
            self._buffer += tail
        self._drain_lines(final=True)

    def _drain_lines(self, *, final: bool) -> None:
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._process_line(line.rstrip("\r"))
        if final and self._buffer:
            self._process_line(self._buffer.rstrip("\r"))
            self._buffer = ""

    def _process_line(self, line: str) -> None:
        if not line or line.startswith(":"):
            return
        if not line.startswith("data:"):
            return
        data = line[5:].strip()
        if not data:
            return
        if data == "[DONE]":
            self._saw_done = True
            return
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            self._malformed = True
            return
        if not isinstance(chunk, Mapping):
            self._malformed = True
            return
        try:
            self._process_chunk(chunk)
        except (TypeError, ValueError):
            self._malformed = True
            return

    def _process_chunk(self, chunk: Mapping[str, Any]) -> None:
        if chunk.get("id") and not self._id:
            self._id = str(chunk["id"])
        if chunk.get("model") and not self._model:
            self._model = str(chunk["model"])

        raw_usage = chunk.get("usage")
        if isinstance(raw_usage, Mapping):
            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                val = raw_usage.get(k)
                if isinstance(val, int) and not isinstance(val, bool):
                    self._usage[k] = val

        # Accept prompt_token_ids on ANY chunk (top-level or choice-level).
        top_prompt = chunk.get("prompt_token_ids")
        if top_prompt is None:
            top_prompt = chunk.get("prompt_ids")
        if top_prompt is not None:
            extracted = _extract_token_ids_list(top_prompt)
            if extracted is not None:
                self._prompt_token_ids = extracted

        # Top-level completion token_ids (if any server puts them at root).
        top_comp = chunk.get("completion_token_ids")
        if top_comp is None:
            top_comp = chunk.get("completion_ids")
        if top_comp is not None:
            extracted_c = _extract_token_ids_list(top_comp)
            if extracted_c is not None:
                self._saw_completion_token_ids = True
                self._completion_token_ids.extend(extracted_c)

        choices = chunk.get("choices")
        if choices is None:
            return
        if not isinstance(choices, list):
            self._malformed = True
            return
        if not choices:
            return
        choice0 = choices[0]
        if not isinstance(choice0, Mapping):
            self._malformed = True
            return

        choice_prompt = choice0.get("prompt_token_ids")
        if choice_prompt is None:
            choice_prompt = choice0.get("prompt_ids")
        if choice_prompt is not None:
            extracted = _extract_token_ids_list(choice_prompt)
            if extracted is not None:
                self._prompt_token_ids = extracted

        # IMPORTANT: keep chunks with empty delta when they carry token_ids or logprobs!
        choice_toks = choice0.get("token_ids")
        if choice_toks is None:
            choice_toks = choice0.get("completion_ids")
        if choice_toks is not None:
            extracted_toks = _extract_token_ids_list(choice_toks)
            if extracted_toks is not None:
                self._saw_completion_token_ids = True
                self._completion_token_ids.extend(extracted_toks)

        choice_lps = _extract_choice_logprobs(choice0.get("logprobs"))
        if choice_lps is not None:
            self._saw_logprobs = True
            self._logprobs.extend(choice_lps)

        finish_reason = choice0.get("finish_reason")
        if finish_reason is not None:
            self._finish_reason = str(finish_reason)

        delta = choice0.get("delta")
        if not isinstance(delta, Mapping):
            return

        content = delta.get("content")
        if isinstance(content, str) and content:
            self._content_parts.append(content)

        reasoning = delta.get("reasoning_content")
        if reasoning is None:
            reasoning = delta.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            self._reasoning_parts.append(reasoning)

        raw_tcs = delta.get("tool_calls")
        if isinstance(raw_tcs, list):
            for tc in raw_tcs:
                if not isinstance(tc, Mapping):
                    continue
                idx = int(tc.get("index", 0))
                slot = self._tool_calls.setdefault(
                    idx, {"id": "", "name": "", "arguments": ""}
                )
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                fn = tc.get("function")
                if isinstance(fn, Mapping):
                    if fn.get("name"):
                        slot["name"] += str(fn["name"])
                    if fn.get("arguments") is not None:
                        slot["arguments"] += str(fn["arguments"])

    @property
    def complete(self) -> bool:
        return (not self._malformed) and self._finish_reason is not None and self._saw_done

    @property
    def has_token_ids(self) -> bool:
        return self._saw_completion_token_ids

    @property
    def has_logprobs(self) -> bool:
        return self._saw_logprobs

    def result(self) -> ChatResult:
        tool_calls = tuple(
            ChatToolCall(
                id=slot["id"] or f"call_{idx}",
                name=slot["name"],
                arguments=slot["arguments"],
            )
            for idx, slot in sorted(self._tool_calls.items())
            if slot["name"] or slot["id"]
        )
        usage = dict(self._usage)
        if not usage:
            usage = {
                "prompt_tokens": len(self._prompt_token_ids or ()),
                "completion_tokens": len(self._completion_token_ids),
                "total_tokens": len(self._prompt_token_ids or ())
                + len(self._completion_token_ids),
            }
        return ChatResult(
            id=self._id or f"chatcmpl-{uuid.uuid4().hex[:12]}",
            model=self._model,
            content="".join(self._content_parts),
            reasoning="".join(self._reasoning_parts),
            tool_calls=tool_calls,
            finish_reason=self._finish_reason,
            prompt_token_ids=tuple(self._prompt_token_ids or ()),
            completion_token_ids=tuple(self._completion_token_ids),
            logprobs=tuple(self._logprobs),
            usage=usage,
            custom_tool_names=self._custom_tool_names,
        )


def chat_result_from_json(
    resp: Mapping[str, Any],
    *,
    custom_tool_names: frozenset[str] = frozenset(),
) -> ChatResult:
    """Convert a non-streaming ``/v1/chat/completions`` JSON object into a :class:`ChatResult`."""
    choices = resp.get("choices") or []
    if not isinstance(choices, list) or not choices:
        raise ValueError("chat response has no choices")
    choice0 = choices[0]
    if not isinstance(choice0, Mapping):
        raise TypeError("choices[0] must be a mapping")
    message = choice0.get("message") or {}
    if not isinstance(message, Mapping):
        message = {}
    content = message.get("content") or ""
    if not isinstance(content, str):
        content = str(content)
    reasoning = message.get("reasoning_content")
    if reasoning is None:
        reasoning = message.get("reasoning") or ""
    if not isinstance(reasoning, str):
        reasoning = str(reasoning)

    tool_calls_out: list[ChatToolCall] = []
    raw_tcs = message.get("tool_calls") or []
    if isinstance(raw_tcs, list):
        for idx, tc in enumerate(raw_tcs):
            if not isinstance(tc, Mapping):
                continue
            fn = tc.get("function") or {}
            if not isinstance(fn, Mapping):
                fn = {}
            tool_calls_out.append(
                ChatToolCall(
                    id=str(tc.get("id") or f"call_{idx}"),
                    name=str(fn.get("name") or ""),
                    arguments=str(fn.get("arguments") or ""),
                )
            )

    raw_prompt = (
        resp.get("prompt_token_ids")
        if resp.get("prompt_token_ids") is not None
        else resp.get("prompt_ids")
    )
    if raw_prompt is None:
        raw_prompt = (
            choice0.get("prompt_token_ids")
            if choice0.get("prompt_token_ids") is not None
            else choice0.get("prompt_ids")
        )
    prompt_ids = _extract_token_ids_list(raw_prompt) or []

    raw_comp = choice0.get("token_ids")
    if raw_comp is None:
        raw_comp = choice0.get("completion_ids")
    if raw_comp is None:
        raw_comp = resp.get("completion_ids")
    if raw_comp is None:
        raw_comp = resp.get("completion_token_ids")
    comp_ids = _extract_token_ids_list(raw_comp) or []

    lps = _extract_choice_logprobs(choice0.get("logprobs")) or []
    raw_usage = resp.get("usage")
    usage: dict[str, int] = {}
    if isinstance(raw_usage, Mapping):
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            val = raw_usage.get(k)
            if isinstance(val, int) and not isinstance(val, bool):
                usage[k] = val
    return ChatResult(
        id=str(resp.get("id") or f"chatcmpl-{uuid.uuid4().hex[:12]}"),
        model=str(resp.get("model") or ""),
        content=content,
        reasoning=reasoning,
        tool_calls=tuple(tool_calls_out),
        finish_reason=(
            str(choice0["finish_reason"])
            if choice0.get("finish_reason") is not None
            else None
        ),
        prompt_token_ids=tuple(prompt_ids),
        completion_token_ids=tuple(comp_ids),
        logprobs=tuple(lps),
        usage=usage,
        custom_tool_names=custom_tool_names,
    )


# ---------------------------------------------------------------------------
# Chat codec (pass-through / canonical)
# ---------------------------------------------------------------------------


def _chat_to_chat(body: Mapping[str, Any], _tool_args: ToolArgs) -> ChatCall:
    payload = _strip_cache_control(dict(body))
    wants_stream = bool(payload.get("stream"))
    return ChatCall(payload=payload, wants_stream=wants_stream)


def _chat_to_json(result: ChatResult, model: str) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": result.content if (result.content or not result.tool_calls) else None,
    }
    if result.reasoning:
        msg["reasoning_content"] = result.reasoning
    if result.tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": tc.arguments},
            }
            for tc in result.tool_calls
        ]
    choice: dict[str, Any] = {
        "index": 0,
        "message": msg,
        "finish_reason": result.finish_reason or "stop",
    }
    if result.completion_token_ids:
        choice["token_ids"] = list(result.completion_token_ids)
    if result.logprobs:
        choice["logprobs"] = {
            "content": [{"logprob": lp} for lp in result.logprobs]
        }
    out: dict[str, Any] = {
        "id": result.id,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or result.model,
        "choices": [choice],
        "usage": result.usage
        or {
            "prompt_tokens": len(result.prompt_token_ids),
            "completion_tokens": len(result.completion_token_ids),
            "total_tokens": len(result.prompt_token_ids)
            + len(result.completion_token_ids),
        },
    }
    if result.prompt_token_ids:
        out["prompt_token_ids"] = list(result.prompt_token_ids)
    return out


def _chat_to_events(result: ChatResult, model: str) -> Iterable[bytes]:
    delta: dict[str, Any] = {"role": "assistant"}
    if result.content:
        delta["content"] = result.content
    if result.reasoning:
        delta["reasoning_content"] = result.reasoning
    if result.tool_calls:
        delta["tool_calls"] = [
            {
                "index": idx,
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": tc.arguments},
            }
            for idx, tc in enumerate(result.tool_calls)
        ]
    chunk1: dict[str, Any] = {
        "id": result.id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model or result.model,
        "choices": [
            {
                "index": 0,
                "delta": delta,
                "finish_reason": result.finish_reason or "stop",
                **(
                    {"token_ids": list(result.completion_token_ids)}
                    if result.completion_token_ids
                    else {}
                ),
                **(
                    {
                        "logprobs": {
                            "content": [{"logprob": lp} for lp in result.logprobs]
                        }
                    }
                    if result.logprobs
                    else {}
                ),
            }
        ],
    }
    if result.prompt_token_ids:
        chunk1["prompt_token_ids"] = list(result.prompt_token_ids)
    yield f"data: {json.dumps(chunk1, ensure_ascii=False)}\n\n".encode()
    yield b"data: [DONE]\n\n"


def _openai_error(status: int, code: str, message: str) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": "policy_relay",
            "code": code,
        }
    }


CHAT_CODEC = Codec(
    name="chat",
    to_chat=_chat_to_chat,
    to_json=_chat_to_json,
    to_events=_chat_to_events,
    heartbeat=b": ping\n\n",
    error=_openai_error,
)


# ---------------------------------------------------------------------------
# Anthropic Messages codec (/v1/messages)
# ---------------------------------------------------------------------------


def _anthropic_blocks_to_text(blocks: Any) -> str:
    if isinstance(blocks, str):
        return blocks
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, str):
            parts.append(block)
            continue
        if not isinstance(block, Mapping):
            continue
        btype = str(block.get("type") or "")
        if btype == "text":
            parts.append(str(block.get("text") or ""))
        elif btype in {"image", "document"}:
            raise UnsupportedFeatureError(
                f"Anthropic content block type {btype!r} is not supported"
            )
    return "\n".join(parts)


def _messages_to_chat(body: Mapping[str, Any], tool_args: ToolArgs) -> ChatCall:
    wants_stream = bool(body.get("stream"))
    chat_messages: list[dict[str, Any]] = []

    raw_system = body.get("system")
    if raw_system is not None:
        sys_text = _anthropic_blocks_to_text(raw_system)
        if sys_text:
            chat_messages.append({"role": "system", "content": sys_text})

    raw_messages = body.get("messages") or []
    if not isinstance(raw_messages, list):
        raise UnsupportedFeatureError("messages must be a list", code="invalid_request")

    for msg in raw_messages:
        if not isinstance(msg, Mapping):
            continue
        role = str(msg.get("role") or "")
        # §3.3: mid-conversation system role inside messages[] stays in place as user.
        if role == "system":
            text = _anthropic_blocks_to_text(msg.get("content"))
            chat_messages.append({"role": "user", "content": text})
            continue

        content = msg.get("content")
        if isinstance(content, str):
            chat_messages.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            chat_messages.append({"role": role, "content": ""})
            continue

        if role == "user":
            text_parts: list[str] = []
            tool_results: list[dict[str, Any]] = []
            for block in content:
                if isinstance(block, str):
                    text_parts.append(block)
                    continue
                if not isinstance(block, Mapping):
                    continue
                btype = str(block.get("type") or "")
                if btype == "text":
                    text_parts.append(str(block.get("text") or ""))
                elif btype == "tool_result":
                    tc_id = str(block.get("tool_use_id") or "")
                    tr_content = block.get("content")
                    tr_text = (
                        tr_content
                        if isinstance(tr_content, str)
                        else _anthropic_blocks_to_text(tr_content)
                    )
                    tool_results.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "content": tr_text,
                        }
                    )
                elif btype in {"image", "document"}:
                    raise UnsupportedFeatureError(
                        f"Anthropic content block type {btype!r} is not supported"
                    )
            chat_messages.extend(tool_results)
            if text_parts or not tool_results:
                chat_messages.append({"role": "user", "content": "\n".join(text_parts)})
        elif role == "assistant":
            text_parts = []
            thinking_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in content:
                if isinstance(block, str):
                    text_parts.append(block)
                    continue
                if not isinstance(block, Mapping):
                    continue
                btype = str(block.get("type") or "")
                if btype == "text":
                    text_parts.append(str(block.get("text") or ""))
                elif btype == "thinking":
                    thinking_parts.append(str(block.get("thinking") or ""))
                elif btype == "redacted_thinking":
                    continue
                elif btype == "tool_use":
                    tc_id = str(block.get("id") or "")
                    tc_name = str(block.get("name") or "")
                    tc_args = tool_args.resolve(tc_id, block.get("input", {}))
                    tool_calls.append(
                        {
                            "id": tc_id,
                            "type": "function",
                            "function": {"name": tc_name, "arguments": tc_args},
                        }
                    )
                elif btype in {"image", "document"}:
                    raise UnsupportedFeatureError(
                        f"Anthropic content block type {btype!r} is not supported"
                    )
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(text_parts) if text_parts else (None if tool_calls else ""),
            }
            if thinking_parts:
                assistant_msg["reasoning_content"] = "\n".join(thinking_parts)
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            chat_messages.append(assistant_msg)
        else:
            chat_messages.append(
                {"role": role, "content": _anthropic_blocks_to_text(content)}
            )

    payload: dict[str, Any] = {
        "model": body.get("model") or "",
        "messages": chat_messages,
        "stream": wants_stream,
    }
    if body.get("max_tokens") is not None:
        payload["max_tokens"] = body["max_tokens"]
    if body.get("temperature") is not None:
        payload["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        payload["top_p"] = body["top_p"]
    if body.get("top_k") is not None:
        payload["top_k"] = body["top_k"]
    if body.get("stop_sequences") is not None:
        payload["stop"] = list(body["stop_sequences"])

    dropped_tools: list[str] = []
    raw_tools = body.get("tools")
    if isinstance(raw_tools, list):
        chat_tools: list[dict[str, Any]] = []
        for tool in raw_tools:
            if not isinstance(tool, Mapping):
                continue
            ttype = str(tool.get("type") or "")
            tname = str(tool.get("name") or ttype)
            if ttype and ttype != "custom":
                if _is_server_tool_type(ttype) or _is_server_tool_type(tname):
                    dropped_tools.append(ttype or tname)
                    continue
                # Unknown non-custom server-defined Anthropic tool type: drop and record.
                dropped_tools.append(ttype)
                continue
            if _is_server_tool_type(tname):
                dropped_tools.append(tname)
                continue
            fn_def: dict[str, Any] = {
                "name": tname,
                "parameters": _strip_cache_control(
                    tool.get("input_schema")
                    or {"type": "object", "properties": {}}
                ),
            }
            if tool.get("description") is not None:
                fn_def["description"] = str(tool["description"])
            # §3.3: drop strict
            fn_def.pop("strict", None)
            chat_tools.append({"type": "function", "function": fn_def})
        if chat_tools:
            payload["tools"] = chat_tools

    raw_tc = body.get("tool_choice")
    if isinstance(raw_tc, Mapping):
        tc_type = str(raw_tc.get("type") or "")
        if tc_type == "auto":
            payload["tool_choice"] = "auto"
        elif tc_type == "any":
            payload["tool_choice"] = "required"
        elif tc_type == "none":
            payload["tool_choice"] = "none"
        elif tc_type == "tool" and raw_tc.get("name"):
            payload["tool_choice"] = {
                "type": "function",
                "function": {"name": str(raw_tc["name"])},
            }

    for key in _DROPPED_TOP_LEVEL_FIELDS:
        payload.pop(key, None)

    return ChatCall(
        payload=payload,
        wants_stream=wants_stream,
        dropped_tools=tuple(dropped_tools),
    )


def _anthropic_stop_reason(finish_reason: str | None, has_tool_calls: bool) -> str:
    if finish_reason == "tool_calls" or (has_tool_calls and finish_reason in (None, "stop")):
        return "tool_use"
    if finish_reason == "length":
        return "max_tokens"
    return "end_turn"


def _anthropic_content_blocks(result: ChatResult) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if result.reasoning:
        blocks.append(
            {"type": "thinking", "thinking": result.reasoning, "signature": ""}
        )
    if result.content or not result.tool_calls:
        blocks.append({"type": "text", "text": result.content})
    for tc in result.tool_calls:
        try:
            parsed_input = json.loads(tc.arguments) if tc.arguments else {}
            if not isinstance(parsed_input, dict):
                parsed_input = {"value": parsed_input}
        except ValueError:
            parsed_input = {}
        blocks.append(
            {
                "type": "tool_use",
                "id": tc.id,
                "name": tc.name,
                "input": parsed_input,
            }
        )
    return blocks


def _messages_to_json(result: ChatResult, model: str) -> dict[str, Any]:
    msg_id = result.id if result.id.startswith("msg_") else f"msg_{result.id}"
    usage = result.usage
    return {
        "id": msg_id,
        "type": "message",
        "role": "assistant",
        "model": model or result.model,
        "content": _anthropic_content_blocks(result),
        "stop_reason": _anthropic_stop_reason(
            result.finish_reason, bool(result.tool_calls)
        ),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(
                usage.get("prompt_tokens", len(result.prompt_token_ids))
            ),
            "output_tokens": int(
                usage.get("completion_tokens", len(result.completion_token_ids))
            ),
        },
    }


def _sse_event(event: str, data: Mapping[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _messages_to_events(result: ChatResult, model: str) -> Iterable[bytes]:
    msg_id = result.id if result.id.startswith("msg_") else f"msg_{result.id}"
    usage = result.usage
    input_tokens = int(usage.get("prompt_tokens", len(result.prompt_token_ids)))
    output_tokens = int(
        usage.get("completion_tokens", len(result.completion_token_ids))
    )
    yield _sse_event(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": model or result.model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
            },
        },
    )

    idx = 0
    if result.reasoning:
        yield _sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": idx,
                "content_block": {"type": "thinking", "thinking": ""},
            },
        )
        yield _sse_event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": idx,
                "delta": {"type": "thinking_delta", "thinking": result.reasoning},
            },
        )
        yield _sse_event(
            "content_block_stop",
            {"type": "content_block_stop", "index": idx},
        )
        idx += 1

    if result.content or not result.tool_calls:
        yield _sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": idx,
                "content_block": {"type": "text", "text": ""},
            },
        )
        if result.content:
            yield _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {"type": "text_delta", "text": result.content},
                },
            )
        yield _sse_event(
            "content_block_stop",
            {"type": "content_block_stop", "index": idx},
        )
        idx += 1

    for tc in result.tool_calls:
        yield _sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": idx,
                "content_block": {
                    "type": "tool_use",
                    "id": tc.id,
                    "name": tc.name,
                    "input": {},
                },
            },
        )
        if tc.arguments:
            yield _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": tc.arguments,
                    },
                },
            )
        yield _sse_event(
            "content_block_stop",
            {"type": "content_block_stop", "index": idx},
        )
        idx += 1

    yield _sse_event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": _anthropic_stop_reason(
                    result.finish_reason, bool(result.tool_calls)
                ),
                "stop_sequence": None,
            },
            "usage": {"output_tokens": output_tokens},
        },
    )
    yield _sse_event("message_stop", {"type": "message_stop"})


def _anthropic_error(status: int, code: str, message: str) -> dict[str, Any]:
    err_type = (
        "authentication_error"
        if status == 401
        else ("invalid_request_error" if 400 <= status < 500 else "api_error")
    )
    return {
        "type": "error",
        "error": {
            "type": err_type,
            "code": code,
            "message": message,
        },
    }


MESSAGES_CODEC = Codec(
    name="messages",
    to_chat=_messages_to_chat,
    to_json=_messages_to_json,
    to_events=_messages_to_events,
    heartbeat=b"event: ping\ndata: {\"type\":\"ping\"}\n\n",
    error=_anthropic_error,
)


# ---------------------------------------------------------------------------
# OpenAI Responses codec (/v1/responses)
# ---------------------------------------------------------------------------


def _responses_parts_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
            continue
        if not isinstance(item, Mapping):
            continue
        itype = str(item.get("type") or "")
        if itype in {"input_text", "output_text", "text", "summary_text"}:
            parts.append(str(item.get("text") or ""))
        elif itype in {"input_image", "image", "image_url", "input_file", "file", "document"}:
            raise UnsupportedFeatureError(
                f"Responses content part type {itype!r} is not supported"
            )
    return "\n".join(parts)


def _responses_to_chat(body: Mapping[str, Any], tool_args: ToolArgs) -> ChatCall:
    if body.get("previous_response_id"):
        raise UnsupportedFeatureError(
            "previous_response_id is not supported on stateless policy relay"
        )

    wants_stream = bool(body.get("stream"))
    leading_system_parts: list[str] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions:
        leading_system_parts.append(instructions)

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        items: list[Any] = [{"role": "user", "content": raw_input}]
    elif isinstance(raw_input, list):
        items = list(raw_input)
    elif raw_input is None:
        items = []
    else:
        raise UnsupportedFeatureError("input must be a string or list", code="invalid_request")

    chat_messages: list[dict[str, Any]] = []
    seen_non_system = False
    pending_reasoning: list[str] = []
    pending_assistant_tool_calls: list[dict[str, Any]] = []

    def _flush_system_if_needed() -> None:
        nonlocal seen_non_system
        if not seen_non_system:
            if leading_system_parts:
                chat_messages.append(
                    {"role": "system", "content": "\n\n".join(leading_system_parts)}
                )
                leading_system_parts.clear()
            seen_non_system = True

    def _flush_pending_assistant() -> None:
        if pending_assistant_tool_calls:
            msg: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": list(pending_assistant_tool_calls),
            }
            if pending_reasoning:
                msg["reasoning_content"] = "\n".join(pending_reasoning)
                pending_reasoning.clear()
            chat_messages.append(msg)
            pending_assistant_tool_calls.clear()

    for item in items:
        if isinstance(item, str):
            _flush_system_if_needed()
            _flush_pending_assistant()
            chat_messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, Mapping):
            continue
        itype = str(item.get("type") or "")
        role = str(item.get("role") or "")

        if itype == "reasoning":
            _flush_system_if_needed()
            summary = item.get("summary")
            if isinstance(summary, list):
                txt = _responses_parts_to_text(summary)
                if txt:
                    pending_reasoning.append(txt)
            elif isinstance(item.get("content"), list):
                txt = _responses_parts_to_text(item["content"])
                if txt:
                    pending_reasoning.append(txt)
            continue

        if itype == "function_call":
            _flush_system_if_needed()
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = str(item.get("name") or "")
            args = tool_args.resolve(call_id, item.get("arguments", "{}"))
            tc_entry = {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": args},
            }
            if (
                chat_messages
                and chat_messages[-1].get("role") == "assistant"
                and not pending_assistant_tool_calls
            ):
                prev = chat_messages[-1]
                prev.setdefault("tool_calls", []).append(tc_entry)
                if pending_reasoning and "reasoning_content" not in prev:
                    prev["reasoning_content"] = "\n".join(pending_reasoning)
                    pending_reasoning.clear()
            else:
                pending_assistant_tool_calls.append(tc_entry)
            continue

        if itype == "custom_tool_call":
            _flush_system_if_needed()
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = str(item.get("name") or "")
            raw_inp = item.get("input", "")
            wrapped = {"input": raw_inp if isinstance(raw_inp, str) else str(raw_inp)}
            args = tool_args.resolve(call_id, wrapped)
            tc_entry = {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": args},
            }
            if (
                chat_messages
                and chat_messages[-1].get("role") == "assistant"
                and not pending_assistant_tool_calls
            ):
                prev = chat_messages[-1]
                prev.setdefault("tool_calls", []).append(tc_entry)
            else:
                pending_assistant_tool_calls.append(tc_entry)
            continue

        if itype in {"function_call_output", "custom_tool_call_output"}:
            _flush_system_if_needed()
            _flush_pending_assistant()
            call_id = str(item.get("call_id") or "")
            output_val = item.get("output")
            output_text = (
                output_val
                if isinstance(output_val, str)
                else _responses_parts_to_text(output_val)
                if isinstance(output_val, list)
                else json.dumps(output_val, ensure_ascii=False)
                if output_val is not None
                else ""
            )
            chat_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": output_text,
                }
            )
            continue

        if itype in {"image", "input_image", "input_file", "document"}:
            raise UnsupportedFeatureError(
                f"Responses input item type {itype!r} is not supported"
            )

        # Standard message item (type == "message" or omitted, with role).
        if role in {"developer", "system"}:
            text = _responses_parts_to_text(item.get("content"))
            if not seen_non_system:
                if text:
                    leading_system_parts.append(text)
            else:
                _flush_pending_assistant()
                chat_messages.append({"role": "user", "content": text})
            continue

        _flush_system_if_needed()
        _flush_pending_assistant()
        text = _responses_parts_to_text(item.get("content"))
        if role == "assistant":
            msg = {"role": "assistant", "content": text}
            if pending_reasoning:
                msg["reasoning_content"] = "\n".join(pending_reasoning)
                pending_reasoning.clear()
            chat_messages.append(msg)
        else:
            chat_messages.append({"role": role or "user", "content": text})

    _flush_system_if_needed()
    _flush_pending_assistant()

    payload: dict[str, Any] = {
        "model": body.get("model") or "",
        "messages": chat_messages,
        "stream": wants_stream,
    }
    if body.get("max_output_tokens") is not None:
        payload["max_tokens"] = body["max_output_tokens"]
    elif body.get("max_tokens") is not None:
        payload["max_tokens"] = body["max_tokens"]
    if body.get("temperature") is not None:
        payload["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        payload["top_p"] = body["top_p"]
    if body.get("parallel_tool_calls") is not None:
        payload["parallel_tool_calls"] = body["parallel_tool_calls"]

    dropped_tools: list[str] = []
    custom_tool_names: set[str] = set()
    raw_tools = body.get("tools")
    if isinstance(raw_tools, list):
        chat_tools: list[dict[str, Any]] = []
        for tool in raw_tools:
            if not isinstance(tool, Mapping):
                continue
            ttype = str(tool.get("type") or "")
            if ttype == "function":
                fn_obj = tool.get("function")
                if isinstance(fn_obj, Mapping):
                    name = str(fn_obj.get("name") or tool.get("name") or "")
                    desc = fn_obj.get("description", tool.get("description"))
                    params = fn_obj.get("parameters", tool.get("parameters"))
                else:
                    name = str(tool.get("name") or "")
                    desc = tool.get("description")
                    params = tool.get("parameters")
                if _is_server_tool_type(name):
                    dropped_tools.append(name)
                    continue
                fn_def: dict[str, Any] = {
                    "name": name,
                    "parameters": _strip_cache_control(
                        params if isinstance(params, Mapping) else {"type": "object", "properties": {}}
                    ),
                }
                if desc is not None:
                    fn_def["description"] = str(desc)
                fn_def.pop("strict", None)
                chat_tools.append({"type": "function", "function": fn_def})
            elif ttype == "custom":
                name = str(tool.get("name") or "")
                if not name:
                    continue
                if _is_server_tool_type(name):
                    dropped_tools.append(name)
                    continue
                custom_tool_names.add(name)
                fn_def = {
                    "name": name,
                    "parameters": {
                        "type": "object",
                        "properties": {"input": {"type": "string"}},
                        "required": ["input"],
                    },
                }
                if tool.get("description") is not None:
                    fn_def["description"] = str(tool["description"])
                chat_tools.append({"type": "function", "function": fn_def})
            elif ttype == "namespace":
                ns_name = str(tool.get("name") or "namespace")
                dropped_tools.append(ns_name)
            else:
                # Server-side tool (web_search*, web_fetch*, code_execution*, local_shell, etc.)
                label = str(tool.get("name") or ttype or "unknown_tool")
                dropped_tools.append(label)
        if chat_tools:
            payload["tools"] = chat_tools

    raw_tc = body.get("tool_choice")
    if isinstance(raw_tc, str):
        payload["tool_choice"] = raw_tc
    elif isinstance(raw_tc, Mapping):
        tc_type = str(raw_tc.get("type") or "")
        if tc_type in {"function", "custom"} and raw_tc.get("name"):
            payload["tool_choice"] = {
                "type": "function",
                "function": {"name": str(raw_tc["name"])},
            }

    for key in _DROPPED_TOP_LEVEL_FIELDS:
        payload.pop(key, None)

    return ChatCall(
        payload=payload,
        wants_stream=wants_stream,
        dropped_tools=tuple(dropped_tools),
        custom_tool_names=frozenset(custom_tool_names),
    )


def _extract_custom_tool_input(raw_args: str) -> str:
    try:
        parsed = json.loads(raw_args)
    except ValueError:
        return raw_args
    if isinstance(parsed, Mapping) and "input" in parsed:
        val = parsed["input"]
        return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    return raw_args


def _responses_output_items(result: ChatResult) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if result.reasoning:
        items.append(
            {
                "id": f"rs_{uuid.uuid4().hex[:12]}",
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": result.reasoning}],
            }
        )
    if result.content or not result.tool_calls:
        items.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:12]}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": result.content,
                        "annotations": [],
                    }
                ],
            }
        )
    for tc in result.tool_calls:
        if tc.name in result.custom_tool_names:
            items.append(
                {
                    "id": f"ctc_{tc.id}",
                    "type": "custom_tool_call",
                    "status": "completed",
                    "call_id": tc.id,
                    "name": tc.name,
                    "input": _extract_custom_tool_input(tc.arguments),
                }
            )
        else:
            items.append(
                {
                    "id": f"fc_{tc.id}",
                    "type": "function_call",
                    "status": "completed",
                    "call_id": tc.id,
                    "name": tc.name,
                    "arguments": tc.arguments,
                }
            )
    return items


def _responses_to_json(result: ChatResult, model: str) -> dict[str, Any]:
    resp_id = result.id if result.id.startswith("resp_") else f"resp_{result.id}"
    incomplete = result.finish_reason == "length"
    usage = result.usage
    input_tokens = int(usage.get("prompt_tokens", len(result.prompt_token_ids)))
    output_tokens = int(
        usage.get("completion_tokens", len(result.completion_token_ids))
    )
    out: dict[str, Any] = {
        "id": resp_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "incomplete" if incomplete else "completed",
        "incomplete_details": {"reason": "max_output_tokens"} if incomplete else None,
        "model": model or result.model,
        "output": _responses_output_items(result),
        "output_text": result.content,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }
    return out


def _responses_to_events(result: ChatResult, model: str) -> Iterable[bytes]:
    full = _responses_to_json(result, model)
    base_resp = {**full, "status": "in_progress", "output": []}
    yield _sse_event(
        "response.created", {"type": "response.created", "response": base_resp}
    )
    yield _sse_event(
        "response.in_progress", {"type": "response.in_progress", "response": base_resp}
    )

    for out_idx, item in enumerate(full["output"]):
        itype = item["type"]
        if itype == "message":
            added_item = {**item, "status": "in_progress", "content": []}
            yield _sse_event(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": out_idx,
                    "item": added_item,
                },
            )
            part = {"type": "output_text", "text": "", "annotations": []}
            yield _sse_event(
                "response.content_part.added",
                {
                    "type": "response.content_part.added",
                    "item_id": item["id"],
                    "output_index": out_idx,
                    "content_index": 0,
                    "part": part,
                },
            )
            text = item["content"][0]["text"]
            if text:
                yield _sse_event(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "item_id": item["id"],
                        "output_index": out_idx,
                        "content_index": 0,
                        "delta": text,
                    },
                )
            yield _sse_event(
                "response.output_text.done",
                {
                    "type": "response.output_text.done",
                    "item_id": item["id"],
                    "output_index": out_idx,
                    "content_index": 0,
                    "text": text,
                },
            )
            yield _sse_event(
                "response.content_part.done",
                {
                    "type": "response.content_part.done",
                    "item_id": item["id"],
                    "output_index": out_idx,
                    "content_index": 0,
                    "part": item["content"][0],
                },
            )
            yield _sse_event(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": out_idx,
                    "item": item,
                },
            )
        elif itype == "function_call":
            added_item = {**item, "status": "in_progress", "arguments": ""}
            yield _sse_event(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": out_idx,
                    "item": added_item,
                },
            )
            if item["arguments"]:
                yield _sse_event(
                    "response.function_call_arguments.delta",
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": item["id"],
                        "output_index": out_idx,
                        "delta": item["arguments"],
                    },
                )
            yield _sse_event(
                "response.function_call_arguments.done",
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": item["id"],
                    "output_index": out_idx,
                    "arguments": item["arguments"],
                },
            )
            yield _sse_event(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": out_idx,
                    "item": item,
                },
            )
        elif itype == "custom_tool_call":
            added_item = {**item, "status": "in_progress", "input": ""}
            yield _sse_event(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": out_idx,
                    "item": added_item,
                },
            )
            if item["input"]:
                yield _sse_event(
                    "response.custom_tool_call_input.delta",
                    {
                        "type": "response.custom_tool_call_input.delta",
                        "item_id": item["id"],
                        "output_index": out_idx,
                        "delta": item["input"],
                    },
                )
            yield _sse_event(
                "response.custom_tool_call_input.done",
                {
                    "type": "response.custom_tool_call_input.done",
                    "item_id": item["id"],
                    "output_index": out_idx,
                    "input": item["input"],
                },
            )
            yield _sse_event(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": out_idx,
                    "item": item,
                },
            )
        else:
            yield _sse_event(
                "response.output_item.added",
                {
                    "type": "response.output_item.added",
                    "output_index": out_idx,
                    "item": item,
                },
            )
            yield _sse_event(
                "response.output_item.done",
                {
                    "type": "response.output_item.done",
                    "output_index": out_idx,
                    "item": item,
                },
            )

    end_event = "response.incomplete" if full["status"] == "incomplete" else "response.completed"
    yield _sse_event(end_event, {"type": end_event, "response": full})


RESPONSES_CODEC = Codec(
    name="responses",
    to_chat=_responses_to_chat,
    to_json=_responses_to_json,
    to_events=_responses_to_events,
    heartbeat=b": ping\n\n",
    error=_openai_error,
)


# ---------------------------------------------------------------------------
# Google GenAI codec (/v1beta/models/{m}:generateContent, :streamGenerateContent)
# ---------------------------------------------------------------------------


def _genai_parts_to_text(parts: Any) -> str:
    if not isinstance(parts, list):
        return ""
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        if "inlineData" in part or "inline_data" in part or "fileData" in part or "file_data" in part:
            raise UnsupportedFeatureError(
                "Google GenAI inlineData/fileData parts are not supported"
            )
        if "text" in part and not part.get("thought"):
            texts.append(str(part["text"]))
    return "\n".join(texts)


def _genai_to_chat(body: Mapping[str, Any], tool_args: ToolArgs) -> ChatCall:
    wants_stream = bool(body.get("_stream"))
    chat_messages: list[dict[str, Any]] = []

    sys_inst = body.get("systemInstruction") or body.get("system_instruction")
    if isinstance(sys_inst, Mapping):
        sys_text = _genai_parts_to_text(sys_inst.get("parts"))
        if sys_text:
            chat_messages.append({"role": "system", "content": sys_text})

    contents = body.get("contents") or []
    if not isinstance(contents, list):
        raise UnsupportedFeatureError("contents must be a list", code="invalid_request")

    call_counter = 0
    last_call_ids_by_name: dict[str, list[str]] = {}
    for entry in contents:
        if not isinstance(entry, Mapping):
            continue
        role = str(entry.get("role") or "user")
        parts = entry.get("parts") or []
        if not isinstance(parts, list):
            parts = []

        if role == "model":
            text_parts: list[str] = []
            thought_parts: list[str] = []
            tcs: list[dict[str, Any]] = []
            for part in parts:
                if not isinstance(part, Mapping):
                    continue
                if "inlineData" in part or "inline_data" in part or "fileData" in part or "file_data" in part:
                    raise UnsupportedFeatureError(
                        "Google GenAI inlineData/fileData parts are not supported"
                    )
                if "text" in part:
                    if part.get("thought"):
                        thought_parts.append(str(part["text"]))
                    else:
                        text_parts.append(str(part["text"]))
                elif "functionCall" in part or "function_call" in part:
                    fc = part.get("functionCall") or part.get("function_call")
                    if isinstance(fc, Mapping):
                        call_counter += 1
                        tc_id = str(fc.get("id") or f"call_genai_{call_counter}")
                        tc_name = str(fc.get("name") or "")
                        tc_args = tool_args.resolve(tc_id, fc.get("args", {}))
                        last_call_ids_by_name.setdefault(tc_name, []).append(tc_id)
                        tcs.append(
                            {
                                "id": tc_id,
                                "type": "function",
                                "function": {"name": tc_name, "arguments": tc_args},
                            }
                        )
            msg: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(text_parts) if text_parts else (None if tcs else ""),
            }
            if thought_parts:
                msg["reasoning_content"] = "\n".join(thought_parts)
            if tcs:
                msg["tool_calls"] = tcs
            chat_messages.append(msg)
        else:
            text_parts = []
            tool_results: list[dict[str, Any]] = []
            for part in parts:
                if not isinstance(part, Mapping):
                    continue
                if "inlineData" in part or "inline_data" in part or "fileData" in part or "file_data" in part:
                    raise UnsupportedFeatureError(
                        "Google GenAI inlineData/fileData parts are not supported"
                    )
                if "text" in part:
                    text_parts.append(str(part["text"]))
                elif "functionResponse" in part or "function_response" in part:
                    fr = part.get("functionResponse") or part.get("function_response")
                    if isinstance(fr, Mapping):
                        fr_name = str(fr.get("name") or "")
                        ids = last_call_ids_by_name.get(fr_name) or []
                        tc_id = str(fr.get("id") or (ids.pop(0) if ids else f"call_{fr_name}"))
                        resp_obj = fr.get("response")
                        resp_text = (
                            resp_obj
                            if isinstance(resp_obj, str)
                            else json.dumps(resp_obj, ensure_ascii=False)
                            if resp_obj is not None
                            else ""
                        )
                        tool_results.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "content": resp_text,
                            }
                        )
            chat_messages.extend(tool_results)
            if text_parts or not tool_results:
                chat_messages.append({"role": "user", "content": "\n".join(text_parts)})

    payload: dict[str, Any] = {
        "model": body.get("model") or "",
        "messages": chat_messages,
        "stream": wants_stream,
    }
    gen_cfg = body.get("generationConfig") or body.get("generation_config")
    if isinstance(gen_cfg, Mapping):
        if gen_cfg.get("temperature") is not None:
            payload["temperature"] = gen_cfg["temperature"]
        if gen_cfg.get("topP") is not None:
            payload["top_p"] = gen_cfg["topP"]
        elif gen_cfg.get("top_p") is not None:
            payload["top_p"] = gen_cfg["top_p"]
        if gen_cfg.get("topK") is not None:
            payload["top_k"] = gen_cfg["topK"]
        elif gen_cfg.get("top_k") is not None:
            payload["top_k"] = gen_cfg["top_k"]
        if gen_cfg.get("maxOutputTokens") is not None:
            payload["max_tokens"] = gen_cfg["maxOutputTokens"]
        elif gen_cfg.get("max_output_tokens") is not None:
            payload["max_tokens"] = gen_cfg["max_output_tokens"]
        if gen_cfg.get("stopSequences") is not None:
            payload["stop"] = list(gen_cfg["stopSequences"])

    dropped_tools: list[str] = []
    raw_tools = body.get("tools")
    if isinstance(raw_tools, list):
        chat_tools: list[dict[str, Any]] = []
        for tool_group in raw_tools:
            if not isinstance(tool_group, Mapping):
                continue
            for server_key in ("googleSearch", "google_search", "codeExecution", "code_execution", "urlContext", "url_context"):
                if server_key in tool_group:
                    dropped_tools.append(server_key)
            decls = tool_group.get("functionDeclarations") or tool_group.get("function_declarations") or []
            if isinstance(decls, list):
                for decl in decls:
                    if not isinstance(decl, Mapping):
                        continue
                    name = str(decl.get("name") or "")
                    if not name:
                        continue
                    if _is_server_tool_type(name):
                        dropped_tools.append(name)
                        continue
                    fn_def: dict[str, Any] = {
                        "name": name,
                        "parameters": _strip_cache_control(
                            decl.get("parameters") or {"type": "object", "properties": {}}
                        ),
                    }
                    if decl.get("description") is not None:
                        fn_def["description"] = str(decl["description"])
                    chat_tools.append({"type": "function", "function": fn_def})
        if chat_tools:
            payload["tools"] = chat_tools

    return ChatCall(
        payload=payload,
        wants_stream=wants_stream,
        dropped_tools=tuple(dropped_tools),
    )


def _genai_to_json(result: ChatResult, model: str) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if result.reasoning:
        parts.append({"text": result.reasoning, "thought": True})
    if result.content or not result.tool_calls:
        parts.append({"text": result.content})
    for tc in result.tool_calls:
        try:
            parsed = json.loads(tc.arguments) if tc.arguments else {}
            if not isinstance(parsed, dict):
                parsed = {"value": parsed}
        except ValueError:
            parsed = {}
        parts.append({"functionCall": {"name": tc.name, "args": parsed}})

    finish = "MAX_TOKENS" if result.finish_reason == "length" else "STOP"
    usage = result.usage
    prompt_tokens = int(usage.get("prompt_tokens", len(result.prompt_token_ids)))
    comp_tokens = int(
        usage.get("completion_tokens", len(result.completion_token_ids))
    )
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": finish,
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": comp_tokens,
            "totalTokenCount": prompt_tokens + comp_tokens,
        },
        "modelVersion": model or result.model,
    }


def _genai_to_events(result: ChatResult, model: str) -> Iterable[bytes]:
    payload = _genai_to_json(result, model)
    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _genai_error(status: int, code: str, message: str) -> dict[str, Any]:
    return {
        "error": {
            "code": status,
            "message": message,
            "status": code.upper(),
        }
    }


GENAI_CODEC = Codec(
    name="genai",
    to_chat=_genai_to_chat,
    to_json=_genai_to_json,
    to_events=_genai_to_events,
    heartbeat=b": ping\n\n",
    error=_genai_error,
)


def parse_genai_path(path: str) -> tuple[str, bool] | None:
    """Return ``(model_name, is_streaming)`` for a Google GenAI generateContent path, else ``None``."""
    route = path.split("?", 1)[0]
    match = _GENAI_PATH_RE.fullmatch(route)
    if match is None:
        return None
    return match.group(1), bool(match.group(2))


def codec_for(path: str) -> Codec | None:
    """Return the protocol :class:`Codec` for ``path`` (ignoring query string), or ``None``."""
    route = path.split("?", 1)[0]
    if route == "/v1/chat/completions":
        return CHAT_CODEC
    if route == "/v1/messages":
        return MESSAGES_CODEC
    if route == "/v1/responses":
        return RESPONSES_CODEC
    if _GENAI_PATH_RE.fullmatch(route) is not None:
        return GENAI_CODEC
    return None


__all__ = [
    "CHAT_CODEC",
    "GENAI_CODEC",
    "MESSAGES_CODEC",
    "RESPONSES_CODEC",
    "ChatCall",
    "ChatResult",
    "ChatStream",
    "ChatToolCall",
    "Codec",
    "ProtocolName",
    "ToolArgs",
    "UnsupportedFeatureError",
    "chat_result_from_json",
    "codec_for",
    "parse_genai_path",
]
