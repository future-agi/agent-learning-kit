"""The simulated customer for a trainer's episode: the hosted chat path's person, made synchronous.

``converse()`` runs the customer as an async ``Stage`` whose session lives across the whole
conversation. An ``Episode`` is synchronous and serialized by a lock, so this adapter owns one
private event loop on one dedicated thread and runs every call of that one Stage on it. The
session therefore persists between turns (never one ``asyncio.run`` per turn, which would build
a new loop each time and strand the Stage's session on a dead one), and ``close()`` stops the
Stage, the loop and the thread.

Everything that decides what the person says is imported from ``conversation`` rather than
copied, so a trainer's episode and a hosted run cannot drift into different people.
"""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import wait
from typing import Any

from .contract import AgentContract
from .run.conversation import (
    _spoke,
    after_unwritten_opening,
    customer_opens,
    customer_stage,
)
from .scenario import Scenario


# The longest one customer turn may take (the opening, a reply, the close) before the episode counts the person as failed:
# a turn runs under the session's lock, so a hung one would block `/delete` and the lane's release for good.
# `CUSTOMER_TIMEOUT_ENV` overrides it.
CUSTOMER_TIMEOUT_ENV = "ALK_RL_CUSTOMER_TIMEOUT_SECONDS"
CUSTOMER_TIMEOUT_SECONDS = 120.0


class CustomerTimeout(TimeoutError):
    """The simulated customer did not answer within the turn's limit. Ours alone: a `TimeoutError` out of the Stage itself
    is an ordinary failure of it."""


def customer_timeout() -> float:
    """The limit of one customer turn: `CUSTOMER_TIMEOUT_ENV` when set, which must be a positive number of seconds."""
    raw = os.environ.get(CUSTOMER_TIMEOUT_ENV)
    if raw is None:
        return CUSTOMER_TIMEOUT_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 0.0
    if not seconds > 0 or seconds == float("inf"):
        raise ValueError(f"{CUSTOMER_TIMEOUT_ENV} must be a positive number of seconds, got {raw!r}")
    return seconds


class StageCustomer:
    """A ``Customer`` backed by an async ``Stage``, driven from synchronous code.

    Not thread-safe by itself: the ``Episode`` calls it under its own lock.
    """

    def __init__(self, stage: Any, instruction: str, *, timeout: float | None = None) -> None:
        self._stage = stage
        self._instruction = instruction
        self._timeout = customer_timeout() if timeout is None else timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._entered = False
        self._closed = False
        # Set when the opening line was written for the person, so their next turn says so.
        self._unwritten_opening: str | None = None

    @classmethod
    def for_scenario(
        cls,
        scenario: Scenario,
        contract: AgentContract,
        *,
        world_root: Any = None,
        model: str | None = None,
    ) -> "StageCustomer":
        """The same person ``converse()`` would play for this scenario."""
        stage = customer_stage(scenario, contract, world_root=world_root, model=model)
        return cls(stage, scenario.instruction)

    @property
    def simulator_tokens(self) -> tuple[int, int]:
        """The person's model use so far, (input, output): billed as a chat call's is."""
        tokens = getattr(self._stage, "simulator_tokens", (0, 0)) or (0, 0)
        return int(tokens[0] or 0), int(tokens[1] or 0)

    def opening(self) -> str:
        if self._closed:
            raise RuntimeError("this customer is closed")
        self._start_loop()
        self._run(self._enter())
        said, unwritten = self._run(customer_opens(self._stage, self._instruction))
        self._unwritten_opening = said if unwritten else None
        return said

    def reply(self, agent_text: str) -> str:
        if not self._entered or self._closed:
            raise RuntimeError("the customer has not opened, or is closed")
        heard = agent_text
        if self._unwritten_opening is not None:
            heard = after_unwritten_opening(self._unwritten_opening, heard)
            self._unwritten_opening = None
        return _spoke(self._run(self._stage.say(heard))).strip()

    def close(self) -> None:
        """Stop the Stage, then the loop and its thread. Safe to call again, and after a failed open."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._entered:
                self._run(self._stage.__aexit__(None, None, None))
        finally:
            self._stop_loop()

    # --- the bridge --------------------------------------------------------------------

    async def _enter(self) -> None:
        await self._stage.__aenter__()
        self._entered = True

    def _start_loop(self) -> None:
        if self._loop is not None:
            return
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, name="episode-customer", daemon=True)
        thread.start()
        self._loop, self._thread = loop, thread

    def _run(self, coroutine: Any) -> Any:
        assert self._loop is not None
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        if not wait([future], timeout=self._timeout).done:
            future.cancel()
            raise CustomerTimeout(f"the customer did not answer within {self._timeout:g}s")
        return future.result()

    def _stop_loop(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        loop.call_soon_threadsafe(loop.stop)
        # A turn that never yields leaves the loop unable to stop: the daemon thread is abandoned, never waited on.
        thread.join(timeout=self._timeout)
        if not thread.is_alive():
            loop.close()
        self._loop = self._thread = None
