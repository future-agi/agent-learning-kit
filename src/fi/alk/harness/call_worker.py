"""Execute one simulation with the environment supplied at process creation."""

from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import logging
import os
import socket
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .isolated_process import (
    CHANNEL_FD_ENV,
    MAX_CHANNEL_MESSAGE_BYTES,
    encode_message,
    receive_message,
    run_worker,
    send_message,
    stop_requested,
)


class _WorkerChannel:
    """Shares one locked parent IPC socket across call_connected, call_monitor, and scenario_turn announcements."""

    def __init__(self, fd: int) -> None:
        self._channel = socket.socket(fileno=fd)
        self._lock = threading.Lock()

    def _ask(self, request: Mapping[str, Any]) -> None:
        with self._lock:
            send_message(self._channel, encode_message(request))
            receive_message(self._channel, limit=MAX_CHANNEL_MESSAGE_BYTES)

    async def _send(self, request: Mapping[str, Any], *, thread_name: str) -> None:
        loop = asyncio.get_running_loop()
        answered = loop.create_future()

        def settle(error: Exception | None) -> None:
            if answered.done():
                return
            if error is None:
                answered.set_result(None)
            else:
                answered.set_exception(error)

        def run() -> None:
            error: Exception | None = None
            try:
                self._ask(request)
            except Exception as exc:
                error = exc
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, error)

        threading.Thread(target=run, name=thread_name, daemon=True).start()
        await answered

    async def call_connected(self, provider_call_id: str) -> None:
        await self._send(
            {"op": "call_connected", "provider_call_id": provider_call_id},
            thread_name="call-announcer",
        )

    async def call_monitor(
        self,
        provider: str,
        listen_url: str,
        expires_at: str | None = None,
    ) -> None:
        await self._send(
            {
                "op": "call_monitor",
                "provider": provider,
                "listen_url": listen_url,
                "expires_at": expires_at,
            },
            thread_name="call-monitor-announcer",
        )

    announce_call_connected = call_connected
    announce_call_monitor = call_monitor

    async def scenario_turn(self, turn: Mapping[str, Any]) -> None:
        await self._send(
            {"op": "scenario_turn", "turn": dict(turn)},
            thread_name="turn-announcer",
        )

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._channel.close()


def _call_announcer(fd: int):
    """Sends the provider's id for each call placed to the harness, which tells the platform."""
    return _WorkerChannel(fd).call_connected


def _call_monitor_announcer(fd: int):
    """Sends a call's live-listen URL to the harness, which tells the platform."""
    return _WorkerChannel(fd).call_monitor


def _scenario_turn_announcer(fd: int):
    """Sends each completed voice turn to the harness, which spools it for the platform."""
    return _WorkerChannel(fd).scenario_turn


async def main() -> None:
    faulthandler.enable()
    os.environ.setdefault("RUST_BACKTRACE", "1")
    from fi.simulate.runtime import SimulationSpec

    from .call_runner import _default_place_call

    spec = SimulationSpec.model_validate_json(sys.stdin.buffer.read())
    logging.basicConfig(
        level=logging.INFO,
        format=f"%(asctime)s %(levelname)s voice_run={spec.run_id} pid=%(process)d %(name)s: %(message)s",
        force=True,
    )
    logging.getLogger(__name__).info("voice worker started")
    worker_channel: _WorkerChannel | None = None
    call_connected_token = None
    call_monitor_token = None
    scenario_turn_token = None
    livekit_module = None
    if channel_fd := os.environ.get(CHANNEL_FD_ENV):
        from fi.simulate.simulation.engines import livekit as livekit_module

        worker_channel = _WorkerChannel(int(channel_fd))
        call_connected_token = livekit_module.CALL_CONNECTED.set(
            worker_channel.call_connected
        )
        call_monitor_token = livekit_module.CALL_MONITOR.set(
            worker_channel.call_monitor
        )
        scenario_turn_token = livekit_module.SCENARIO_TURN.set(
            worker_channel.scenario_turn
        )
    # On the person's stop the engine hangs up at the next turn boundary and still reports the call it kept.
    try:
        report = await _default_place_call(
            spec, stop_when=lambda _messages, _persona: stop_requested()
        )
    finally:
        if livekit_module is not None:
            if call_connected_token is not None:
                livekit_module.CALL_CONNECTED.reset(call_connected_token)
            if call_monitor_token is not None:
                livekit_module.CALL_MONITOR.reset(call_monitor_token)
            if scenario_turn_token is not None:
                livekit_module.SCENARIO_TURN.reset(scenario_turn_token)
        if worker_channel is not None:
            worker_channel.close()
    output = Path(sys.argv[1])
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(report.model_dump_json())
    logging.getLogger(__name__).info("voice worker result written")


if __name__ == "__main__":
    run_worker(main)
