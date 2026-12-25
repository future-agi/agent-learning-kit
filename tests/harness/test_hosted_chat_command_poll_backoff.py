"""Unit tests for adaptive backoff in hosted chat sandbox command polling."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

from fi.alk.harness import hosted_chat_entrypoint as hce
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime


def test_command_poll_backoff_starts_at_half_second_caps_at_five_and_resets(
    monkeypatch,
) -> None:
    monkeypatch.delenv("ALK_COMMAND_POLL_INITIAL_SECONDS", raising=False)
    monkeypatch.delenv("ALK_COMMAND_POLL_MAX_SECONDS", raising=False)

    backoff = hce._CommandPollBackoff()
    assert backoff.initial_seconds == 0.5
    assert backoff.max_seconds == 5.0
    assert [backoff.next_delay() for _ in range(6)] == [0.5, 1.0, 2.0, 4.0, 5.0, 5.0]

    backoff.reset()
    assert backoff.next_delay() == 0.5
    assert backoff.next_delay(remaining=0.25) == 0.25
    assert backoff.next_delay(remaining=-1.0) == 0.0

    monkeypatch.setenv("ALK_COMMAND_POLL_INITIAL_SECONDS", "0.25")
    monkeypatch.setenv("ALK_COMMAND_POLL_MAX_SECONDS", "1.5")
    custom = hce._CommandPollBackoff()
    assert [custom.next_delay() for _ in range(5)] == [0.25, 0.5, 1.0, 1.5, 1.5]

    monkeypatch.setenv("ALK_COMMAND_POLL_INITIAL_SECONDS", "not-a-number")
    monkeypatch.setenv("ALK_COMMAND_POLL_MAX_SECONDS", "-2")
    fallback = hce._CommandPollBackoff()
    assert fallback.initial_seconds == 0.5
    assert fallback.max_seconds == 5.0


def test_run_loop_backs_off_on_empty_polls_and_resets_when_command_arrives(
    monkeypatch,
) -> None:
    monkeypatch.delenv("ALK_COMMAND_POLL_INITIAL_SECONDS", raising=False)
    monkeypatch.delenv("ALK_COMMAND_POLL_MAX_SECONDS", raising=False)

    runtime = object.__new__(HostedChatRuntime)
    runtime.stopping = asyncio.Event()
    timeouts: list[float] = []
    handled: list[int] = []
    poll_batches: list[list[dict[str, object]]] = [
        [],
        [],
        [],
        [],
        [],
        [{"sequence": 1, "kind": "user_message", "payload": {"content": "hi"}}],
        [],
        [],
    ]

    async def fake_commands():
        if poll_batches:
            return poll_batches.pop(0)
        runtime.stopping.set()
        return []

    async def fake_handle(command):
        handled.append(int(command["sequence"]))
        runtime.client.command_watermark = int(command["sequence"])

    async def fake_wait_for(awaitable, timeout):
        if runtime.stopping.is_set():
            return await awaitable
        timeouts.append(timeout)
        awaitable.close()
        raise TimeoutError

    async def nothing():
        return None

    async def not_building():
        return False

    async def activity():
        await runtime.stopping.wait()

    class _Conversation:
        async def close(self):
            return None

    runtime._restore_provider_sessions = nothing
    runtime._control_only = lambda: False
    runtime._pump_authoring_activity = activity
    runtime._carry_on = not_building
    runtime._handle = fake_handle
    runtime.client = SimpleNamespace(commands=fake_commands, command_watermark=0)
    runtime.conversation = _Conversation()
    runtime._view_proof = None
    runtime._design_cluster = ExitStack()

    monkeypatch.setattr(hce.asyncio, "wait_for", fake_wait_for)
    asyncio.run(runtime._run_loop())

    assert handled == [1]
    assert timeouts == [0.5, 1.0, 2.0, 4.0, 5.0, 0.5, 1.0]


def test_turn_until_interrupted_backs_off_and_resets_on_non_interrupt_command(
    monkeypatch,
) -> None:
    monkeypatch.delenv("ALK_COMMAND_POLL_INITIAL_SECONDS", raising=False)
    monkeypatch.delenv("ALK_COMMAND_POLL_MAX_SECONDS", raising=False)

    runtime = object.__new__(HostedChatRuntime)
    runtime._control_only = lambda: False
    runtime._typed_input_requests_enabled = lambda: False

    timeouts: list[float] = []
    poll_batches: list[list[dict[str, object]]] = [
        [],
        [],
        [],
        [],
        [],
        # Non-interrupt user message during non-build turn does not interrupt,
        # but resets the poll backoff so any follow-up interrupt is noticed promptly.
        [{"sequence": 2, "kind": "user_message", "payload": {"content": "queued"}}],
        [],
    ]

    async def fake_commands():
        return poll_batches.pop(0)

    runtime.client = SimpleNamespace(commands=fake_commands)

    real_wait = asyncio.wait
    turn_done = asyncio.Event()

    async def fake_wait(fs, *, timeout=None, **kwargs):
        timeouts.append(timeout)
        if not poll_batches:
            turn_done.set()
            return await real_wait(fs, timeout=1.0, **kwargs)
        return set(), set(fs)

    async def fake_turn():
        await turn_done.wait()

    monkeypatch.setattr(hce.asyncio, "wait", fake_wait)
    result = asyncio.run(
        runtime._turn_until_interrupted(fake_turn(), command_sequence=1)
    )

    assert result is None
    assert timeouts == [0.5, 1.0, 2.0, 4.0, 5.0, 5.0, 0.5, 1.0]


def test_await_reply_backs_off_and_clamps_to_park_deadline(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("ALK_COMMAND_POLL_INITIAL_SECONDS", raising=False)
    monkeypatch.delenv("ALK_COMMAND_POLL_MAX_SECONDS", raising=False)
    monkeypatch.setenv("ALK_DESIGN_QUESTION_WINDOW_SECONDS", "4.0")

    runtime = object.__new__(HostedChatRuntime)
    runtime.workspace = tmp_path
    runtime.stopping = asyncio.Event()
    runtime._from_platform = True
    runtime._designing = lambda: True

    now = [100.0]
    sleeps: list[float] = []
    parked: list[list[dict[str, object]]] = []

    async def fake_commands():
        return []

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        now[0] += seconds

    async def fake_park_design(asked):
        parked.append(asked)
        return {"parked": True}

    runtime.client = SimpleNamespace(commands=fake_commands)
    runtime._park_design = fake_park_design

    monkeypatch.setattr(hce.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hce.asyncio, "sleep", fake_sleep)

    result = asyncio.run(
        runtime._await_reply(
            "msg-1",
            [{"question": "Which region?"}],
            {"question": "Which region?"},
        )
    )

    assert result == {"parked": True}
    assert parked == [[{"question": "Which region?"}]]
    # 0.5 + 1.0 + 2.0 = 3.5s; the next step (4.0s) is clamped to remaining 0.5s
    # so the loop parks cleanly at the 4.0s deadline without overshooting.
    assert sleeps == [0.5, 1.0, 2.0, 0.5]
    assert now[0] == 104.0
