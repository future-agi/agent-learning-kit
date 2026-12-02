"""Tool content masked before an artifact leaves the sandbox.

Tool arguments, results and errors are masked with the kit's own text cleaner before an artifact
that carries them is uploaded (`hosted_entrypoint.OutboundAdapter.upload_artifact`) and before the
local report writes its tool rows (`platform.segments_of`). Grading reads the calls inside the
sandbox before any of this, so it still sees the values the tools gave.

Two rules, both the cleaner's:

- The value rule, on every string of tool content: the job's declared secret values (8 characters
  or more) become `***`, a URL loses its userinfo, query and fragment, and a key, a key block or a
  named value written in the text is masked (`outbound.redact_outbound_text`).
- The named rule, on the strings inside a call's arguments, result and error only: a value is
  masked whole where the cleaner masks it written as `{"<name>": "<value>"}` and keeps it written
  alone (`named_secret`).

Documents are parsed by kind and cleaned string by string, so JSON stays JSON. A string that holds
a JSON object or list is walked and written back only if something in it changed. Numbers and
booleans are kept. Bytes with nothing to mask are returned as they came.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from ..providers import secret_shapes
from ..providers.agent import _log_redacted, _redact_text
from .outbound import ArtifactKind, redact_outbound_text

# The recorder cuts each value it writes at this many characters
# (`simulation_worker_events._PAYLOAD_MAX`), and the cut is not marked on the line it uploads.
_CUT = 4096
# A declared secret value shorter than this is not masked (`outbound._SHORTEST_REDACTABLE_SECRET`).
_SHORTEST = 8
# The fields of a call that hold what the tool was given and what it gave back.
_CALL_FIELDS = frozenset({"arguments", "result", "error"})
# Message roles whose content is a tool's answer.
_TOOL_ROLES = frozenset({"tool", "function", "tool_call_result"})
# Keys of a chat message that hold a tool call or its answer.
_MESSAGE_CALL_KEYS = frozenset(
    {"tool_calls", "function_call", "arguments", "result", "output", "error"}
)

MASKING: dict[ArtifactKind, str] = {
    ArtifactKind.TOOL_TRACE: "masked: one line per tool call, every string",
    ArtifactKind.WORLD_STATE: "masked: the action log; the tables are sent as they are",
    ArtifactKind.TRANSCRIPT: (
        "masked: tool calls, tool answers, world records and notices; "
        "the conversation's own text is sent as it is"
    ),
    ArtifactKind.TRACE: "masked: every string, by both rules",
    ArtifactKind.RECORDING_COMBINED: "sent as it is: audio",
    ArtifactKind.RECORDING_STEREO: "sent as it is: audio",
    ArtifactKind.RECORDING_CUSTOMER: "sent as it is: audio",
    ArtifactKind.RECORDING_ASSISTANT: "sent as it is: audio",
    ArtifactKind.RESULT: "sent as it is: the run's verdict, built from cleaned fields",
    ArtifactKind.BUILD: "sent as it is: the build's own output",
    ArtifactKind.LOG: "sent as it is: lines cleaned when they were logged",
    ArtifactKind.OTHER: "sent as it is",
}

_Hits = list[str]


def named_secret(key: str, value: str) -> bool:
    """Whether the cleaner masks `value` because of the name it is written under: it is gone
    from `{"<key>": "<value>"}` once cleaned, and kept when the value is cleaned alone."""
    written = json.dumps(value, ensure_ascii=False)[1:-1]
    if written not in _redact_text(
        json.dumps({key: value}, ensure_ascii=False), [], []
    ):
        return written in _redact_text(json.dumps(value, ensure_ascii=False), [], [])
    return False


def mask_call_content(value: Any, secret_values: tuple[str, ...] = ()) -> Any:
    """A call's arguments, result or error with both rules applied; `value` is not changed."""
    hits: _Hits = []
    masked = _walk(value, tuple(secret_values), True, "", hits)
    if hits:
        _log_redacted([], hits)
    return masked


def mask_artifact(
    data: bytes, kind: ArtifactKind, secret_values: tuple[str, ...] = ()
) -> bytes:
    """`data` with its tool content masked, for an artifact of `kind`.

    Returns `data` itself when there was nothing to mask, or when the kind holds no tool content.
    Raises when `data` can't be read as UTF-8: the caller refuses the upload.
    """
    handler = _HANDLERS.get(kind)
    if handler is None:
        return data
    text = data.decode("utf-8")
    hits: _Hits = []
    masked = handler(text, tuple(secret_values), hits)
    if masked == text:
        return data
    if hits:
        _log_redacted([], hits)
    return masked.encode("utf-8")


# -- One string -----------------------------------------------------------------------------------


def _value(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
    """The value rule on one string, after the end of a value the recorder cut is handled."""
    if len(text) == _CUT:
        text = _cut_end(text, secrets, hits)
    return redact_outbound_text(text, secrets, hits=hits)


def _cut_end(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
    """A value cut at `_CUT` characters, with what the cut left unrecognisable at its end masked:
    a declared value's first 8 characters or more, an address whose userinfo the cut ends inside
    (masked from its scheme, as the span exporter does), and a key cut short."""
    for secret in secrets:
        for size in range(len(secret) - 1, _SHORTEST - 1, -1):
            if text.endswith(secret[:size]):
                text = text[:-size] + "***"
                hits.append("declared value")
                break
    from .observability import _cut_address

    addressed = _cut_address(text)
    if addressed != text:
        hits.append("address")
        text = addressed
    # The cleaner knows a key cut short by the "..." its own cut leaves; this cut leaves none.
    end = len(text)
    spans = [
        (start, min(stop, end), kind)
        for start, stop, kind in secret_shapes.find(text + "...", True)
        if start < end
    ]
    return secret_shapes.mask(text, spans, hits)


def _json_inside(text: str) -> Any:
    """The object or list a string holds as JSON, or None."""
    start = text.lstrip()[:1]
    if start not in ("{", "["):
        return None
    try:
        inner = json.loads(text)
    except ValueError:
        return None
    return inner if isinstance(inner, (dict, list)) else None


def _dumped_like(inner: Any, text: str) -> str:
    compact = '":' in text and '": ' not in text
    return json.dumps(
        inner, ensure_ascii=False, separators=(",", ":") if compact else None
    )


# -- Walking a document ---------------------------------------------------------------------------


def _walk(
    node: Any, secrets: tuple[str, ...], named: bool, key: str, hits: _Hits
) -> Any:
    """`node` with every string cleaned; the named rule where `named`. Returns `node` itself when
    nothing in it changed."""
    if isinstance(node, str):
        if named and node and named_secret(key, node):
            hits.append("named value")
            return secret_shapes.REDACTED
        inner = _json_inside(node)
        if inner is not None:
            walked = _walk(inner, secrets, named, key, hits)
            return node if walked is inner else _dumped_like(walked, node)
        return _value(node, secrets, hits)
    if isinstance(node, dict):
        changed = False
        out: dict[Any, Any] = {}
        for item_key, item in node.items():
            new_key = (
                _value(item_key, secrets, hits)
                if isinstance(item_key, str)
                else item_key
            )
            name = item_key if isinstance(item_key, str) else str(item_key)
            new_item = _walk(item, secrets, named or name in _CALL_FIELDS, name, hits)
            changed = changed or new_key != item_key or new_item is not item
            out[new_key] = new_item
        return out if changed else node
    if isinstance(node, list):
        items = [_walk(item, secrets, named, key, hits) for item in node]
        return items if any(new is not old for new, old in zip(items, node)) else node
    return node


def _walk_under(
    node: Any, keys: frozenset[str], secrets: tuple[str, ...], hits: _Hits
) -> Any:
    """`node` with only what sits under one of `keys`, at any depth, walked."""
    if isinstance(node, dict):
        changed = False
        out: dict[Any, Any] = {}
        for item_key, item in node.items():
            if item_key in keys:
                new_item = _walk(
                    item, secrets, item_key in _CALL_FIELDS, item_key, hits
                )
            else:
                new_item = _walk_under(item, keys, secrets, hits)
            changed = changed or new_item is not item
            out[item_key] = new_item
        return out if changed else node
    if isinstance(node, list):
        items = [_walk_under(item, keys, secrets, hits) for item in node]
        return items if any(new is not old for new, old in zip(items, node)) else node
    return node


# -- Each kind ------------------------------------------------------------------------------------


def _tool_trace(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
    """One JSON line per call; a line that is not JSON is cleaned as text and kept."""
    lines = text.split("\n")
    for at, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            lines[at] = _value(line, secrets, hits)
            continue
        walked = _walk(parsed, secrets, False, "", hits)
        if walked is not parsed:
            lines[at] = json.dumps(walked, sort_keys=True, default=str)
    return "\n".join(lines)


def _document(
    clean: Callable[[dict[str, Any], tuple[str, ...], _Hits], dict[str, Any]],
) -> Callable[[str, tuple[str, ...], _Hits], str]:
    """A handler for a JSON document: `clean` on its object; text that is not one JSON object is
    cleaned as text."""

    def handle(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
        try:
            parsed = json.loads(text)
        except ValueError:
            return _value(text, secrets, hits)
        if not isinstance(parsed, dict):
            return _value(text, secrets, hits)
        cleaned = clean(parsed, secrets, hits)
        if cleaned is parsed:
            return text
        ending = text[len(text.rstrip()) :]
        return json.dumps(cleaned, sort_keys=True, default=str) + ending

    return handle


def _end_state(
    body: dict[str, Any], secrets: tuple[str, ...], hits: _Hits
) -> dict[str, Any]:
    log = body.get("action_log")
    walked = _walk(log, secrets, False, "action_log", hits)
    return body if walked is log else {**body, "action_log": walked}


def _message(message: Any, secrets: tuple[str, ...], hits: _Hits) -> Any:
    if not isinstance(message, dict):
        return message
    out = dict(message)
    for item_key, item in message.items():
        if (
            item_key == "content"
            and str(message.get("role", "")).lower() in _TOOL_ROLES
        ):
            out[item_key] = _walk(item, secrets, True, item_key, hits)
        elif item_key in _MESSAGE_CALL_KEYS:
            out[item_key] = _walk(
                item, secrets, item_key in _CALL_FIELDS, item_key, hits
            )
    changed = any(out[item_key] is not message[item_key] for item_key in message)
    return out if changed else message


def _transcript(
    document: dict[str, Any], secrets: tuple[str, ...], hits: _Hits
) -> dict[str, Any]:
    out = dict(document)
    messages = document.get("messages")
    if isinstance(messages, list):
        walked = [_message(message, secrets, hits) for message in messages]
        if any(new is not old for new, old in zip(walked, messages)):
            out["messages"] = walked
    for item_key in ("world_actors", "notices"):
        if item_key in document:
            out[item_key] = _walk(document[item_key], secrets, False, item_key, hits)
    if "call_actors" in document:
        out["call_actors"] = _walk_under(
            document["call_actors"], _CALL_FIELDS, secrets, hits
        )
    changed = any(out[item_key] is not document[item_key] for item_key in document)
    return out if changed else document


def _trace(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
    """A failure trace's content is the agent SDK's, not the kit's: both rules on every string."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return _value(text, secrets, hits)
    walked = _walk(parsed, secrets, True, "", hits)
    if walked is parsed:
        return text
    ending = text[len(text.rstrip()) :]
    return json.dumps(walked, ensure_ascii=False) + ending


_HANDLERS: dict[ArtifactKind, Callable[[str, tuple[str, ...], _Hits], str]] = {
    ArtifactKind.TOOL_TRACE: _tool_trace,
    ArtifactKind.WORLD_STATE: _document(_end_state),
    ArtifactKind.TRANSCRIPT: _document(_transcript),
    ArtifactKind.TRACE: _trace,
}
