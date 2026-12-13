"""Tool content masked before an artifact leaves the sandbox.

Tool arguments, results and errors are masked with the kit's own text cleaner before an artifact
that carries them is uploaded (`hosted_entrypoint.OutboundAdapter.upload_artifact`) and before the
local report writes its tool rows (`platform.segments_of`). Grading reads the calls inside the
sandbox before any of this, so it still sees the values the tools gave.

Two rules, both the cleaner's:

- The value rule, on every string of tool content: the job's declared secret values (8 characters
  or more) become `***`, each also as JSON writes it inside a string (a quote, a backslash, a tab
  or a character outside ASCII escaped), so a value is found in JSON cleaned as text; a URL loses
  its userinfo, query and fragment, and a key, a key block or a named value written in the text is
  masked (`outbound.redact_outbound_text`).
- The named rule, on the strings inside a call's arguments, result and error only: a value is
  masked whole where the cleaner masks it written as `{"<name>": "<value>"}` and keeps it written
  alone (`named_secret`).
- Inside a call's arguments, result and error, and anywhere in a failure trace, a number is
  masked where the cleaner masks its text: under its name, written as `{"<name>": <number>}`, or
  by the value rule on its digits. A float holding a whole number whose value is an all-digit
  declared value's is masked however it is written (`8.675309123e9`). A masked number is written
  as the masked text.

Documents are parsed by kind and cleaned string by string, so JSON stays JSON. A document is walked
with a stack of its own, not Python's, so a value nested any depth is cleaned with the names above
it, as it would be near the top (`_walk`). A string that holds a JSON object or list is walked and
written back only if something in it changed; a string holding JSON nested too deep to parse, or
whose cleaned JSON is too deep to write back, is masked whole, since cleaning it as text would lose
the names its values are under. A document nested too deep to parse or to write back is not
masked: `mask_artifact` raises and the caller refuses the upload. Other numbers, booleans and null
are kept. Bytes with nothing to mask are returned as they came.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Generator
from decimal import Decimal
from typing import Any

from ..providers import secret_shapes
from ..providers.agent import _log_redacted, _redact_text
from .outbound import ArtifactKind, redact_outbound_text

# The lengths the kit cuts tool content to, with nothing added at the cut: the error of a call a
# world records as refused by the value its tool returned (`world.runtime.GeneratedWorld._call`), the
# error of a record write the world's database refuses (`world_door.REFUSED_RECORD` and
# `REFUSED_RECORD_DETAIL_CHARS` of the database's message), a result or an error
# (`call_runner._RESULT_TRUNCATE_CHARS`, the local report's `run.simulation._calls_of`, and the
# in-process door's errors), and each value the recorder writes
# (`simulation_worker_events._PAYLOAD_MAX`). A call's `input_omitted`/`output_omitted` flag says a
# call was cut, not which value, so a value of one of these lengths is read as cut.
_CUTS = (331, 400, 2000, 4096)
# A declared secret value shorter than this is not masked (`outbound._SHORTEST_REDACTABLE_SECRET`).
_SHORTEST = 8
# The fields of a call that hold what the tool was given and what it gave back.
_CALL_FIELDS = frozenset({"arguments", "result", "error"})
# Copies of a refused call's error, which take the rules its `error` takes: the action log's
# `refusal`, which the world's door writes beside `error` when it refuses a call
# (`world_door.WorldDoor`), and `reason` inside `refused_actions`, the record of what each actor
# changed (`call_runner.trial_state_changes`). A `reason` anywhere else is not one.
_ERROR_COPIES = frozenset({"refusal"})
_ERROR_COPIES_IN = {"refused_actions": frozenset({"reason"})}
# Message roles whose content is a tool's answer.
_TOOL_ROLES = frozenset({"tool", "function", "tool_call_result"})
# Keys of a chat message that hold a tool call or its answer.
_MESSAGE_CALL_KEYS = frozenset(
    {"tool_calls", "function_call", "arguments", "result", "output", "error"}
)

MASKING: dict[ArtifactKind, str] = {
    ArtifactKind.TOOL_TRACE: "masked: one line per tool call, every string",
    ArtifactKind.WORLD_STATE: (
        "masked: the action log, and declared secret values in tables"
    ),
    ArtifactKind.TRANSCRIPT: (
        "masked: tool calls, tool answers, actor and world records and notices; "
        "the conversation's own text is sent as it is"
    ),
    ArtifactKind.TRACE: "masked: every string and number, by both rules",
    ArtifactKind.RECORDING_COMBINED: "sent as it is: audio",
    ArtifactKind.RECORDING_STEREO: "sent as it is: audio",
    ArtifactKind.RECORDING_CUSTOMER: "sent as it is: audio",
    ArtifactKind.RECORDING_ASSISTANT: "sent as it is: audio",
    ArtifactKind.RECORDING_VIDEO: "sent as it is: video",
    ArtifactKind.VISUAL_TIMELINE: "sent as it is: step timeline metadata",
    ArtifactKind.SCREENSHOT: "sent as it is: image",
    ArtifactKind.CUA_GUARDS: "sent as it is: guard evaluation verdicts",
    ArtifactKind.RLDS_TRAJECTORY: "sent as it is: content-addressed RLDS transitions (digests only)",
    ArtifactKind.RESULT: "sent as it is: the run's verdict, built from cleaned fields",
    ArtifactKind.BUILD: "sent as it is: the build's own output",
    ArtifactKind.LOG: "sent as it is: lines cleaned when they were logged",
    ArtifactKind.OTHER: "sent as it is",
}

_Hits = list[str]


def named_secret(key: str, value: str | float) -> bool:
    """Whether the cleaner masks `value` because of the name it is written under: written as
    `{"<key>": "<value>"}` (a number unquoted) and cleaned, the value's place holds more masking
    than the value cleaned alone (the URL step, keys by shape) would give it."""
    if isinstance(value, str):
        pair = json.dumps({key: value}, ensure_ascii=False)
        alone = json.dumps(_redact_text(value, [], []), ensure_ascii=False)[1:-1]
        opening, closing = json.dumps({key: ""}, ensure_ascii=False)[:-2], '"}'
    else:
        written = _number_text(value)
        alone = _redact_text(written, [], [])
        opening, closing = json.dumps({key: 0}, ensure_ascii=False)[:-2], "}"
        pair = opening + written + closing
    cleaned = _redact_text(pair, [], [])
    if cleaned == pair:
        return False
    if cleaned.startswith(opening) and cleaned.endswith(closing):
        return cleaned[len(opening) : -len(closing)] != alone
    # The name itself was masked: the value is masked where it is gone from the pair.
    return alone not in cleaned


def mask_call_content(value: Any, secret_values: tuple[str, ...] = ()) -> Any:
    """A call's arguments, result or error with both rules applied; `value` is not changed."""
    hits: _Hits = []
    masked = _walk(value, _declared(secret_values), True, "", hits, numbers=True)
    if hits:
        _log_redacted([], hits)
    return masked


def mask_artifact(
    data: bytes, kind: ArtifactKind, secret_values: tuple[str, ...] = ()
) -> bytes:
    """`data` with its tool content masked, for an artifact of `kind`.

    Returns `data` itself when there was nothing to mask, or when the kind holds no tool content.
    Raises when `data` can't be read as UTF-8, or holds JSON nested too deep to parse or to write
    back (`RecursionError`): the caller refuses the upload.
    """
    handler = _HANDLERS.get(kind)
    if handler is None:
        return data
    text = data.decode("utf-8")
    hits: _Hits = []
    masked = handler(text, _declared(secret_values), hits)
    if masked == text:
        return data
    if hits:
        _log_redacted([], hits)
    return masked.encode("utf-8")


# -- One string -----------------------------------------------------------------------------------


def _declared(secret_values: tuple[str, ...]) -> tuple[str, ...]:
    """The declared values, each followed by the forms JSON writes it in inside a string where
    those differ (a quote, a backslash, a tab or a character outside ASCII escaped, with
    `ensure_ascii` off and on): a value is matched in JSON that is cleaned as its text (text that
    repeats a name, a line that does not parse) in the form it is written there."""
    forms: list[str] = []
    for secret in secret_values:
        escaped = (
            (
                json.dumps(secret, ensure_ascii=False)[1:-1],
                json.dumps(secret)[1:-1],
            )
            # A value too short to mask stays unmasked however it is written.
            if len(secret) >= _SHORTEST
            else ()
        )
        for form in (secret, *escaped):
            if form not in forms:
                forms.append(form)
    return tuple(forms)


def _value(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
    """The value rule on one string, after the end of a value the recorder cut is handled."""
    masked = _cut_end(text, secrets, hits) if len(text) in _CUTS else text
    masked = redact_outbound_text(masked, secrets, hits=hits)
    return text if masked == text else masked


def _cut_end(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
    """A value cut at one of `_CUTS` characters, with what the cut left unrecognisable at its end masked:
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


class _RepeatedName(ValueError):
    """JSON text that writes one name twice in an object: parsing keeps only the last."""


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise _RepeatedName
    return dict(pairs)


class _Written(float):
    """A number read as a float, with the digits it was written in: a float keeps 17 of them."""

    __slots__ = ("text",)
    text: str


def _written(text: str) -> _Written:
    number = _Written(text)
    number.text = text
    return number


def _loads(text: str, secrets: tuple[str, ...] = ()) -> Any:
    """`json.loads`, raising `ValueError` where an object repeats a name: such text is cleaned as
    text, so the value parsing would drop is cleaned too. Where a declared value is all digits, a
    float keeps the digits it was written in, so the value is found in them."""
    exact = any(secret.isdigit() for secret in secrets)
    return json.loads(
        text, object_pairs_hook=_no_repeats, parse_float=_written if exact else None
    )


def _number_text(number: float) -> str:
    """A number as it was written, where that is known, or as JSON writes it."""
    return getattr(number, "text", None) or json.dumps(number)


# What `_json_inside` gives for a string holding JSON nested deeper than parsing goes.
_TOO_DEEP = object()


def _json_inside(text: str, secrets: tuple[str, ...]) -> Any:
    """The object or list a string holds as JSON, None where it holds none, or `_TOO_DEEP`."""
    start = text.lstrip()[:1]
    if start not in ("{", "["):
        return None
    try:
        inner = _loads(text, secrets)
    except RecursionError:
        # Cleaned as text, a value it holds would lose the names it is under: masked whole.
        return _TOO_DEEP
    except ValueError:
        # Not JSON, or JSON that repeats a name: cleaned as text.
        return None
    return inner if isinstance(inner, (dict, list)) else None


def _dumped_like(inner: Any, text: str) -> str:
    compact = '":' in text and '": ' not in text
    return json.dumps(
        inner, ensure_ascii=False, separators=(",", ":") if compact else None
    )


# -- Walking a document ---------------------------------------------------------------------------


# A value inside the one being walked, with what it is walked under: whether the named rule
# applies, the name it is under, and whether its numbers are masked.
_Inside = tuple[Any, bool, str, bool]
# One value being walked: yields each value inside it and is sent that value walked; returns the
# value walked.
_Steps = Generator[_Inside, Any, Any]


def _walk(
    node: Any,
    secrets: tuple[str, ...],
    named: bool,
    key: str,
    hits: _Hits,
    *,
    numbers: bool,
) -> Any:
    """`node` with every string cleaned; the named rule where `named`, and numbers masked where
    `numbers` (inside a call's arguments, result and error, and in a failure trace). Returns `node`
    itself when nothing in it changed.

    Walked with a stack of its own, not Python's: each value nested inside another is walked by
    `_steps` with the name, named rule and number rule the value above hands it, at any depth, and
    no depth raises `RecursionError`."""
    stack: list[_Steps] = [_steps(node, secrets, named, key, hits, numbers)]
    walked: Any = None
    while stack:
        try:
            inside, inside_named, inside_key, inside_numbers = stack[-1].send(walked)
        except StopIteration as done:
            stack.pop()
            walked = done.value
            continue
        stack.append(
            _steps(inside, secrets, inside_named, inside_key, hits, inside_numbers)
        )
        # A new walk is started by sending None.
        walked = None
    return walked


def _steps(
    node: Any,
    secrets: tuple[str, ...],
    named: bool,
    key: str,
    hits: _Hits,
    numbers: bool,
) -> _Steps:
    """`_walk` on one value. Each value inside it is yielded with what it is walked under, and
    `_walk` sends it back walked."""
    if isinstance(node, str):
        if named and node and named_secret(key, node):
            hits.append("named value")
            return secret_shapes.REDACTED
        inner = _json_inside(node, secrets)
        if inner is _TOO_DEEP:
            hits.append("nested value")
            return secret_shapes.REDACTED
        if inner is not None:
            mark = len(hits)
            walked = yield inner, named, key, numbers
            if walked is inner:
                return node
            try:
                return _dumped_like(walked, node)
            except RecursionError:
                # Too deep to write back, and cleaned as text a value would lose the names it
                # is under: masked whole.
                del hits[mark:]
                hits.append("nested value")
                return secret_shapes.REDACTED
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
            call_field = (
                name in _CALL_FIELDS
                or name in _ERROR_COPIES
                or name in _ERROR_COPIES_IN.get(key, ())
            )
            new_item = yield item, named or call_field, name, numbers or call_field
            # Two keys that mask to the same text are both kept.
            unique, count = new_key, 1
            while unique in out:
                count += 1
                unique = f"{new_key} ({count})"
            changed = changed or unique != item_key or new_item is not item
            out[unique] = new_item
        return out if changed else node
    if isinstance(node, (list, tuple)):
        items: list[Any] = []
        for item in node:
            items.append((yield item, named, key, numbers))
        if all(new is old for new, old in zip(items, node)):
            return node
        return tuple(items) if isinstance(node, tuple) else items
    if node is None or isinstance(node, bool):
        return node
    if isinstance(node, (int, float)):
        return _number(node, secrets, key, hits) if numbers else node
    # Anything else is written out as its text, so its text is what is masked.
    text = str(node)
    masked = yield text, named, key, numbers
    return node if masked == text else masked


def _number(
    number: float, secrets: tuple[str, ...], key: str, hits: _Hits
) -> float | str:
    """A number of a call's content, or the masked text where the cleaner masks its text or it is
    an all-digit declared value written as a float."""
    if key and named_secret(key, number):
        hits.append("named value")
        return secret_shapes.REDACTED
    text = _number_text(number)
    masked = redact_outbound_text(text, secrets, hits=hits)
    if masked != text:
        return masked
    if _declared_whole_number(number, secrets):
        hits.append("declared value")
        return "***"
    return number


def _declared_whole_number(number: float, secrets: tuple[str, ...]) -> bool:
    """Whether `number` is a float holding a whole number whose value is an all-digit declared
    value's, though the text it is written in does not hold the value's digits: `1.23456789e9`,
    `1234567890e0`, or a float too large to keep every digit (`1.2345678901234567e+19`). A whole
    number written with its digits (`1234567890`, `1234567890.0`) is masked by the value rule."""
    if not isinstance(number, float):
        return False
    declared = [
        secret
        for secret in secrets
        if len(secret) >= _SHORTEST and secret.isascii() and secret.isdigit()
    ]
    if not declared:
        return False
    written = getattr(number, "text", None)
    try:
        exact = Decimal(written) if written else Decimal(float(number))
        if not exact.is_finite() or exact != exact.to_integral_value():
            return False
    except (ArithmeticError, ValueError):
        # `decimal.InvalidOperation` is an `ArithmeticError`.
        return False
    # `copy_abs`, not `abs`: `abs` rounds to the context's 28 digits. Compared as decimals, which
    # is exact and never writes out the digits an exponent stands for.
    exact = exact.copy_abs()
    value = abs(float(number))
    for secret in declared:
        if exact == Decimal(secret):
            return True
        # A float keeps 17 digits: a value with more is matched by the float it rounds to.
        if math.isfinite(value) and value == float(secret):
            return True
    return False


# -- Each kind ------------------------------------------------------------------------------------


def _tool_trace(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
    """One JSON line per call; a line that is not JSON is cleaned as text and kept."""
    lines = text.split("\n")
    for at, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            parsed = _loads(line, secrets)
        except ValueError:
            lines[at] = _value(line, secrets, hits)
            continue
        walked = _walk(parsed, secrets, False, "", hits, numbers=False)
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
            parsed = _loads(text, secrets)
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


def _declared_only_text(
    text: str, secrets: tuple[str, ...], hits: _Hits
) -> str:
    """Mask only eligible declared secret values in `text`, longest-first."""
    eligible = tuple(
        sorted((s for s in secrets if len(s) >= _SHORTEST), key=len, reverse=True)
    )
    if not eligible:
        return text
    redacted = text
    if len(redacted) in _CUTS:
        for secret in eligible:
            for size in range(len(secret) - 1, _SHORTEST - 1, -1):
                if redacted.endswith(secret[:size]):
                    redacted = redacted[:-size] + "***"
                    hits.append("declared value")
                    break
    before_replace = redacted
    for secret in eligible:
        redacted = redacted.replace(secret, "***")
    if redacted != before_replace:
        hits.append("declared value")
    return text if redacted == text else redacted


def _declared_only_number(
    number: float, secrets: tuple[str, ...], hits: _Hits
) -> float | str:
    if _declared_whole_number(number, secrets):
        hits.append("declared value")
        return "***"
    text = _number_text(number)
    masked = _declared_only_text(text, secrets, hits)
    if masked != text:
        return masked
    return number


def _declared_steps(
    node: Any, secrets: tuple[str, ...], hits: _Hits
) -> Generator[Any, Any, Any]:
    if isinstance(node, str):
        start = node.lstrip()[:1]
        if start in ("{", "["):
            try:
                inner = _loads(node, secrets)
            except (ValueError, RecursionError):
                inner = None
            if isinstance(inner, (dict, list)):
                walked = yield inner
                if walked is inner:
                    return _declared_only_text(node, secrets, hits)
                try:
                    return _dumped_like(walked, node)
                except RecursionError:
                    return _declared_only_text(node, secrets, hits)
        return _declared_only_text(node, secrets, hits)
    if isinstance(node, dict):
        changed = False
        out: dict[Any, Any] = {}
        for item_key, item in node.items():
            new_key = (
                _declared_only_text(item_key, secrets, hits)
                if isinstance(item_key, str)
                else item_key
            )
            new_item = yield item
            unique, count = new_key, 1
            while unique in out:
                count += 1
                unique = f"{new_key} ({count})"
            changed = changed or unique != item_key or new_item is not item
            out[unique] = new_item
        return out if changed else node
    if isinstance(node, (list, tuple)):
        items: list[Any] = []
        for item in node:
            items.append((yield item))
        if all(new is old for new, old in zip(items, node)):
            return node
        return tuple(items) if isinstance(node, tuple) else items
    if node is None or isinstance(node, bool):
        return node
    if isinstance(node, (int, float)):
        return _declared_only_number(node, secrets, hits)
    text = str(node)
    masked = _declared_only_text(text, secrets, hits)
    return node if masked == text else masked


def _walk_declared(node: Any, secrets: tuple[str, ...], hits: _Hits) -> Any:
    """Iterative walk masking only declared secret values (`len >= _SHORTEST`) in `node`."""
    if not any(len(s) >= _SHORTEST for s in secrets):
        return node
    stack: list[Generator[Any, Any, Any]] = [_declared_steps(node, secrets, hits)]
    walked: Any = None
    while stack:
        try:
            inside = stack[-1].send(walked)
        except StopIteration as done:
            stack.pop()
            walked = done.value
            continue
        stack.append(_declared_steps(inside, secrets, hits))
        walked = None
    return walked


def _end_state(
    body: dict[str, Any], secrets: tuple[str, ...], hits: _Hits
) -> dict[str, Any]:
    log = body.get("action_log")
    walked_log = _walk(log, secrets, False, "action_log", hits, numbers=False)
    tables = body.get("tables")
    walked_tables = _walk_declared(tables, secrets, hits)
    if walked_log is log and walked_tables is tables:
        return body
    out = dict(body)
    if walked_log is not log:
        out["action_log"] = walked_log
    if walked_tables is not tables:
        out["tables"] = walked_tables
    return out


def _message(message: Any, secrets: tuple[str, ...], hits: _Hits) -> Any:
    """A chat message with its tool content masked: a tool's answer, the calls it holds and the
    tool blocks of its content. What was said is left as it is."""
    if not isinstance(message, dict):
        return message
    out = dict(message)
    for item_key, item in message.items():
        if item_key == "content":
            if str(message.get("role", "")).lower() in _TOOL_ROLES:
                out[item_key] = _walk(item, secrets, True, item_key, hits, numbers=True)
            elif isinstance(item, list):
                out[item_key] = _tool_blocks(item, secrets, hits)
        elif item_key in _MESSAGE_CALL_KEYS:
            call_field = item_key in _CALL_FIELDS
            out[item_key] = _walk(
                item, secrets, call_field, item_key, hits, numbers=call_field
            )
    changed = any(out[item_key] is not message[item_key] for item_key in message)
    return out if changed else message


def _tool_blocks(blocks: list[Any], secrets: tuple[str, ...], hits: _Hits) -> list[Any]:
    """A message's content blocks with each tool block (`tool_use`, `tool_result`,
    `function_call`, ...) masked by both rules; text blocks are left as they are."""
    walked = [
        _walk(block, secrets, True, "", hits, numbers=True)
        if isinstance(block, dict) and _is_tool_block(block)
        else block
        for block in blocks
    ]
    return walked if any(new is not old for new, old in zip(walked, blocks)) else blocks


def _is_tool_block(block: dict[Any, Any]) -> bool:
    kind = str(block.get("type", "")).lower()
    return "tool" in kind or "function" in kind


def _transcript(
    document: dict[str, Any], secrets: tuple[str, ...], hits: _Hits
) -> dict[str, Any]:
    out = dict(document)
    messages = document.get("messages")
    if isinstance(messages, list):
        walked = [_message(message, secrets, hits) for message in messages]
        if any(new is not old for new, old in zip(walked, messages)):
            out["messages"] = walked
    for item_key in ("call_actors", "world_actors", "notices"):
        if item_key in document:
            out[item_key] = _walk(
                document[item_key], secrets, False, item_key, hits, numbers=False
            )
    changed = any(out[item_key] is not document[item_key] for item_key in document)
    return out if changed else document


def _trace(text: str, secrets: tuple[str, ...], hits: _Hits) -> str:
    """A failure trace's content is the agent SDK's, not the kit's: its calls can sit under any
    name, so both rules run on every string and number."""
    try:
        parsed = _loads(text, secrets)
    except ValueError:
        return _value(text, secrets, hits)
    walked = _walk(parsed, secrets, True, "", hits, numbers=True)
    if walked is parsed:
        return text
    ending = text[len(text.rstrip()) :]
    return json.dumps(walked, sort_keys=True, default=str) + ending


_HANDLERS: dict[ArtifactKind, Callable[[str, tuple[str, ...], _Hits], str]] = {
    ArtifactKind.TOOL_TRACE: _tool_trace,
    ArtifactKind.WORLD_STATE: _document(_end_state),
    ArtifactKind.TRANSCRIPT: _document(_transcript),
    ArtifactKind.TRACE: _trace,
}
