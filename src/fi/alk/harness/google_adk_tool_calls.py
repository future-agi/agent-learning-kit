"""Google ADK's tool calls, taken where ADK hands each one to its own telemetry.

ADK calls ``google.adk.telemetry.tracing.trace_tool_call`` after every tool run, with the tool, its
arguments and the event holding its answer, whether or not anything traces. On the versions that
put no tool content on spans unless the customer turns it on, that call is where the kit can read
a tool's arguments and answer without turning anything on. This module holds the two parts that
decide whether the hook may: the function's shape, and the customer's no.

It runs inside the customer's interpreter, so it uses the standard library only.
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Mapping
from typing import Any

# The three values the hook takes, by name: ADK has passed them by keyword since 1.x.
_TAKEN = ("tool", "args", "function_response_event")

# ADK's own switch for content on its spans: only these values turn it off (2.13.0, telemetry/context.py).
ADK_SWITCH = "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"
_ADK_OFF = frozenset({"0", "false"})
# OpenTelemetry's content setting: ADK reads "1"/"true" as content in events, the three modes below as
# content somewhere, and every other set value as no content.
OTEL_SETTING = "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"
_OTEL_YES = frozenset({"1", "true"})
_OTEL_MODES_WITH_CONTENT = frozenset({"EVENT_ONLY", "SPAN_ONLY", "SPAN_AND_EVENT"})
# The run's own setting, which an administrator can lock out.
RUN_SETTING = "run_config.telemetry.capture_message_content"
_RUN_LOCK = "ADK_TELEMETRY_IGNORE_RUN_CONFIG"
_LOCKED = frozenset({"1", "true"})
# The tracing package's hiding settings, each for its own direction; it hides only on "true".
_HIDE = {"arguments": "FI_HIDE_INPUTS", "result": "FI_HIDE_OUTPUTS"}
# Every setting `customer_said_no` can name: what the kit's reader may repeat when content was hidden.
HIDING_SETTINGS = frozenset({ADK_SWITCH, OTEL_SETTING, RUN_SETTING, *_HIDE.values()})


def binds(function: Any) -> bool:
    """Whether the hook may wrap ``function``: it must take the three values by name."""
    if not callable(function):
        return False
    try:
        parameters = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    named = (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )
    return all(name in parameters and parameters[name].kind in named for name in _TAKEN)


def customer_said_no(
    environ: Mapping[str, str], invocation_context: Any = None
) -> dict[str, str | None]:
    """For each direction, the setting by which the customer said no to its content, or None.

    An explicit no is honoured, and nothing set is not a no. Any explicit no wins over a yes set
    elsewhere. A choice made only in the agent's code, which nothing here can read, is not seen.
    """
    both = (
        _adk_switch_off(environ)
        or _otel_no(environ)
        or _run_no(environ, invocation_context)
    )
    return {
        direction: both or (setting if _true(environ.get(setting)) else None)
        for direction, setting in _HIDE.items()
    }


def _adk_switch_off(environ: Mapping[str, str]) -> str | None:
    value = environ.get(ADK_SWITCH)
    return (
        ADK_SWITCH if value is not None and value.strip().lower() in _ADK_OFF else None
    )


def _otel_no(environ: Mapping[str, str]) -> str | None:
    value = (environ.get(OTEL_SETTING) or "").strip()
    if not value:
        return None
    if value.lower() in _OTEL_YES or value.upper() in _OTEL_MODES_WITH_CONTENT:
        return None
    return OTEL_SETTING


def _run_no(environ: Mapping[str, str], invocation_context: Any) -> str | None:
    if (environ.get(_RUN_LOCK) or "").strip().lower() in _LOCKED:
        return None
    telemetry = getattr(
        getattr(invocation_context, "run_config", None), "telemetry", None
    )
    mode = getattr(telemetry, "capture_message_content", None)
    if mode is None:
        return None
    value = getattr(mode, "value", mode)
    return RUN_SETTING if str(value).strip().upper() == "NO_CONTENT" else None


def _true(value: str | None) -> bool:
    return isinstance(value, str) and value.lower() == "true"


# What ADK writes when a value cannot be written as JSON (telemetry/_serialization.py).
_UNWRITABLE = "<not serializable>"


def handed(args: Any, function_response_event: Any) -> dict[str, str]:
    """The call's arguments and answer as ADK writes them on its own spans when content is on.

    The answer is the first answer part of the event ADK hands over, wrapped as ADK wraps one that is not a mapping.
    A call with no answer (the tool raised, or the event holds none) gives its arguments only.
    """
    taken = {"arguments": _written(args)}
    answer = _answer(function_response_event)
    if answer is not None:
        taken["output"] = _written(
            answer if isinstance(answer, dict) else {"result": answer}
        )
    return taken


def _answer(event: Any) -> Any:
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None) or []
    if not parts:
        return None
    response = getattr(parts[0], "function_response", None)
    return getattr(response, "response", None)


def _written(value: Any) -> str:
    """As ADK's ``safe_json_serialize``: a model object through its own dump, anything else unwritable said so."""

    def default(one: Any) -> Any:
        dump = getattr(one, "model_dump", None)
        if callable(dump):
            return dump(mode="json")
        return _UNWRITABLE

    try:
        return json.dumps(value, ensure_ascii=False, default=default)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return _UNWRITABLE
