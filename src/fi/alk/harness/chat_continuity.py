"""Prove that turn 2 of a conversation lands in the same conversation as turn 1.

Turn 1 states a fact (a random reference code); turn 2 asks for it back. The check passes when the
reply to turn 2 holds the code, or, for an agent that keeps its own session, when it echoes the same
conversation or session id on both turns. The result also reports what the transport can do: start,
one turn, multi-turn, streaming and cancel.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Mapping
from typing import Any

from fi.simulate.agent.wrapper import AgentInput

FACT_PROMPT = (
    "Please remember this reference code for later in our conversation: {code}. "
    "Reply with a short confirmation."
)
RECALL_PROMPT = "What was the reference code I gave you earlier? Reply with the code only."
SESSION_KEYS = ("session_id", "conversation_id", "thread_id", "sessionId", "conversationId")

OK = "ok"
FAILED = "failed"
NOT_SUPPORTED = "not_supported"
NOT_CHECKED = "not_checked"


def _trace(response: Any) -> dict[str, Any]:
    return dict(((getattr(response, "metadata", None) or {}).get("external_agent")) or {})


def _session_id(response: Any) -> str | None:
    """The conversation or session id the agent echoed on a turn, if any."""
    trace = _trace(response)
    if trace.get("session_id"):
        return str(trace["session_id"])
    for source in (getattr(response, "metadata", None), getattr(response, "state", None)):
        if not isinstance(source, Mapping):
            continue
        for key in SESSION_KEYS:
            value = source.get(key)
            if isinstance(value, (str, int)) and str(value):
                return str(value)
    return None


def transport_of(wrapper: Any) -> str:
    named = getattr(wrapper, "transport", None)
    if isinstance(named, str) and named:
        return named
    return "sse" if getattr(wrapper, "sse", None) is not None else "http"


def _streams(wrapper: Any) -> bool:
    return getattr(wrapper, "sse", None) is not None or (
        getattr(wrapper, "frames", None) is not None
        or getattr(getattr(wrapper, "process", None), "frames", None) is not None
    )


def _turn(response: Any | None, error: str | None, started: float) -> dict[str, Any]:
    trace = _trace(response) if response is not None else {}
    success = error is None and response is not None and trace.get("success", True) is not False
    content = str(getattr(response, "content", "") or "")
    return {
        "success": bool(success and (content.strip() or getattr(response, "tool_calls", None))),
        "latency_ms": round((time.monotonic() - started) * 1000, 1),
        "error": error or (trace.get("error") if not success else None),
        "timeout": bool(trace.get("timeout_error")),
        # The agent was never reached, or never finished: a connection problem.
        "connection_error": response is None
        or bool(trace.get("network_error") or trace.get("timeout_error")),
        "agent_started": bool(trace.get("process_started") or trace.get("socket_opened")),
    }


async def _call(wrapper: Any, payload: AgentInput) -> tuple[Any | None, dict[str, Any]]:
    started = time.monotonic()
    try:
        response = await wrapper.call(payload)
    except Exception as exc:  # noqa: BLE001 - a failed turn is a result here, not a crash
        return None, _turn(None, str(exc) or type(exc).__name__, started)
    return response, _turn(response, None, started)


async def _check_cancel(wrapper: Any) -> str:
    cancel = getattr(wrapper, "cancel", None)
    if cancel is None:
        return NOT_SUPPORTED
    try:
        await cancel()
    except Exception:  # noqa: BLE001 - reported, never raised
        return FAILED
    process = getattr(wrapper, "process", None)
    if process is not None:
        return FAILED if getattr(process, "running", False) else OK
    if hasattr(wrapper, "_socket"):
        return FAILED if getattr(wrapper, "_socket", None) is not None else OK
    return OK if getattr(wrapper, "cancelled", False) else FAILED


async def check_session_continuity(
    wrapper: Any,
    *,
    thread_id: str | None = None,
    code: str | None = None,
    check_cancel: bool = True,
) -> dict[str, Any]:
    """Run the two-turn check on ``wrapper`` (a fresh conversation) and report the result.

    Never raises for an agent failure: a failed or timed-out turn is part of the report.
    """
    code = code or f"FAGI-{secrets.token_hex(3).upper()}"
    thread = thread_id or f"continuity-{secrets.token_hex(6)}"
    first = {"role": "user", "content": FACT_PROMPT.format(code=code)}
    response_1, turn_1 = await _call(
        wrapper,
        AgentInput(
            thread_id=thread,
            execution_id=thread,
            turn_index=0,
            modality="text",
            messages=[first],
            new_message=first,
        ),
    )
    turns = [turn_1]
    response_2 = None
    if turn_1["success"]:
        second = {"role": "user", "content": RECALL_PROMPT}
        reply = {"role": "assistant", "content": str(response_1.content or "")}
        response_2, turn_2 = await _call(
            wrapper,
            AgentInput(
                thread_id=thread,
                execution_id=thread,
                turn_index=1,
                modality="text",
                messages=[first, reply, second],
                new_message=second,
            ),
        )
        turns.append(turn_2)
    method = None
    if response_2 is not None and turns[-1]["success"]:
        if code.lower() in str(response_2.content or "").lower():
            method = "recalled_fact"
        else:
            first_id, second_id = _session_id(response_1), _session_id(response_2)
            if first_id and first_id == second_id:
                method = "session_id"
    passed = method is not None
    transport = transport_of(wrapper)
    streaming = (
        (OK if turn_1["success"] else FAILED) if _streams(wrapper) else NOT_SUPPORTED
    )
    started = (
        turn_1["success"] or turn_1["agent_started"] or not turn_1["connection_error"]
    )
    capabilities = {
        "start": OK if started else FAILED,
        "one_turn": OK if turn_1["success"] else FAILED,
        "multi_turn": OK if passed else FAILED if len(turns) > 1 else NOT_CHECKED,
        "streaming": streaming,
        "cancel": await _check_cancel(wrapper) if check_cancel else NOT_CHECKED,
    }
    return {
        "passed": passed,
        "method": method,
        "transport": transport,
        "turns": turns,
        "capabilities": capabilities,
    }


__all__ = [
    "FACT_PROMPT",
    "RECALL_PROMPT",
    "check_session_continuity",
    "transport_of",
]
