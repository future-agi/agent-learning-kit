"""Text rehearsal: a LiveKit agent driven with text instead of speech.

The simulated caller joins the room as on a spoken call, publishes no audio and hears none.
It sends each of its lines on the room's chat topic, which a LiveKit agent reads from the
participant it is linked to, and reads the agent's replies from the agent's own transcription
streams. The agent itself is not changed. It must still publish an audio track for the call to
start, so an agent with its audio output off cannot be rehearsed yet; it speaks each reply, so
its speech provider still runs and its reply text arrives at speaking pace.

Nothing here is a measure of speed. A text-rehearsal call sends no timings.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

TEXT_REHEARSAL = "text_rehearsal"
CHAT_TOPIC = "lk.chat"
AGENT_STATE_ATTRIBUTE = "lk.agent.state"
_BUSY_STATES = frozenset({"thinking", "speaking"})
# Keys of a report message that hold a time; a text-rehearsal message carries none of them.
_TIMING_KEYS = (
    "created_at",
    "started_speaking_at",
    "stopped_speaking_at",
    "e2e_latency",
)

UNSUPPORTED_TRANSPORT = "text_rehearsal_unsupported_transport"
CALL_ACTORS_REFUSED = "text_rehearsal_call_actors_unsupported"
NO_REPLY = "text_rehearsal_no_reply"
LINE_NOT_SENT = "text_rehearsal_line_not_sent"
# Ended by the mode itself, not by the agent or by us: these keep their code and are not run again.
REFUSED_BEFORE_DIAL = frozenset({UNSUPPORTED_TRANSPORT, CALL_ACTORS_REFUSED})
ENDINGS = REFUSED_BEFORE_DIAL | {NO_REPLY}


def asks_text_rehearsal(config: Any) -> bool:
    """A job's agent configuration asks for text rehearsal."""
    return isinstance(config, dict) and config.get("run_mode") == TEXT_REHEARSAL


def unsupported_transport_message(kind: str) -> str:
    return (
        f"Text rehearsal runs only an agent reached in its own LiveKit room; this agent is "
        f"reached by {kind}. Run it with audio, or connect it as a LiveKit agent."
    )


CALL_ACTORS_MESSAGE = (
    "Someone besides the caller speaks on this scenario's call, and text rehearsal cannot send "
    "their lines to the agent yet. Run this scenario as a spoken call."
)
NO_REPLY_MESSAGE = (
    "The agent sent no text reply after the caller's lines in text rehearsal. On the agent's "
    "side, check that its room input has text input on and that its LiveKit Agents version "
    "reads text from the room's chat. On ours, check that our caller is the participant the "
    "agent is linked to."
)
NO_AUDIO_TRACK = (
    " In text rehearsal the agent must still publish an audio track: an agent with its audio "
    "output off cannot be rehearsed yet."
)


def line_not_sent_message(errors: list[str]) -> str:
    return (
        f"A line of the simulated caller could not be sent to the agent's room as text "
        f"({', '.join(errors)}); the call can be tried again."
    )


def without_timings(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages with every time removed, so no latency can be derived from them."""
    return [
        {key: value for key, value in message.items() if key not in _TIMING_KEYS}
        for message in messages
    ]


class CallerLineSender:
    """Sends each finished line of the simulated caller to the room's chat topic.

    ``heard`` counts the agent's turns so far: only a turn after our first line that reached the
    room is a reply to us (a greeting is not).
    """

    def __init__(
        self,
        send: Callable[[str], Awaitable[Any]],
        heard: Callable[[], int] = lambda: 0,
    ) -> None:
        self._send = send
        self._heard = heard
        self._heard_before_first_line: int | None = None
        self.tasks: set[asyncio.Task[Any]] = set()
        self.errors: list[str] = []
        self.sent = 0

    def answered(self) -> bool:
        first = self._heard_before_first_line
        return first is not None and self._heard() > first

    async def settle(self, timeout: float) -> None:
        """Waits for lines still being sent; one not sent by then is cancelled and named."""
        if self.tasks:
            _, late = await asyncio.wait(tuple(self.tasks), timeout=timeout)
            for task in late:
                task.cancel()
                self.errors.append("caller_line:unfinished")

    def on_item_added(self, event: Any) -> None:
        item = getattr(event, "item", None)
        if getattr(item, "role", None) != "assistant":
            return
        text = (getattr(item, "text_content", None) or "").strip()
        if not text:
            return
        task = asyncio.ensure_future(self._deliver(text))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _deliver(self, text: str) -> None:
        heard = self._heard()
        try:
            await self._send(text)
            self.sent += 1
            if self._heard_before_first_line is None:
                self._heard_before_first_line = heard
        except Exception as exc:  # noqa: BLE001 - a lost line ends as no reply, with its cause here
            self.errors.append(f"caller_line:{type(exc).__name__}")


class TargetTurnGate:
    """Decides when the agent has finished a reply.

    A segment is numbered when it reaches the gate, after it has closed. A reply is finished when
    its last segment has reached the gate, the agent's own state is no longer thinking or
    speaking, and no newer segment reaches the gate within ``grace`` seconds. Segments that reach
    it meanwhile (before and after a tool call, say) are one reply. At the ``limit`` the reply so
    far is taken, even while a later segment is still being spoken: that one has not reached the
    gate yet, and it is answered on its own when it does.
    An agent that publishes no state is taken at each segment, as on a spoken call.
    """

    def __init__(
        self,
        state: Callable[[], str | None],
        *,
        grace: float = 0.5,
        limit: float = 30.0,
        poll: float = 0.05,
    ) -> None:
        self._state = state
        self._grace = grace
        self._limit = limit
        self._poll = poll
        self._pending: list[str] = []
        self._latest = 0
        self.replies = 0

    def segment_opened(self) -> int:
        self._latest += 1
        return self._latest

    async def finish(self, number: int, text: str) -> str | None:
        """The whole reply once ``number`` is its last segment; None when a later one carries it."""
        self._pending.append(text)
        if self._state() is None:
            return self._take(number)
        deadline = time.monotonic() + self._limit
        while time.monotonic() < deadline:
            while self._state() in _BUSY_STATES and time.monotonic() < deadline:
                await asyncio.sleep(self._poll)
            await asyncio.sleep(self._grace)
            if number != self._latest:
                return None
            if self._state() not in _BUSY_STATES:
                break
        return self._take(number)

    def _take(self, number: int) -> str | None:
        if number != self._latest or not self._pending:
            return None
        reply = " ".join(self._pending)
        self._pending.clear()
        self.replies += 1
        return reply
