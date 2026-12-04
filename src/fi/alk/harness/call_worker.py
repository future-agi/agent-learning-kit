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
from pathlib import Path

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
    """Sends live call telemetry messages from the voice worker to the parent harness."""

    def __init__(self, fd: int) -> None:
        self._channel = socket.socket(fileno=fd)
        self._lock = threading.Lock()

    def _ask(self, message: dict[str, object]) -> None:
        with self._lock:
            send_message(self._channel, encode_message(message))
            receive_message(self._channel, limit=MAX_CHANNEL_MESSAGE_BYTES)

    async def send(self, message: dict[str, object]) -> None:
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
                self._ask(message)
            except Exception as exc:
                error = exc
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, error)

        threading.Thread(target=run, name="call-announcer", daemon=True).start()
        await answered

    async def announce_call_connected(self, provider_call_id: str) -> None:
        await self.send(
            {"op": "call_connected", "provider_call_id": provider_call_id}
        )

    async def announce_call_monitor(
        self,
        provider: str,
        listen_url: str,
        expires_at: str | None = None,
    ) -> None:
        await self.send(
            {
                "op": "call_monitor",
                "provider": provider,
                "listen_url": listen_url,
                "expires_at": expires_at,
            }
        )


def _call_announcer(fd: int):
    """Sends the provider's id for each call placed to the harness, which tells the platform."""
    return _WorkerChannel(fd).announce_call_connected


def _call_monitor_announcer(fd: int):
    """Sends a call's live-listen URL to the harness, which tells the platform."""
    return _WorkerChannel(fd).announce_call_monitor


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
    if channel_fd := os.environ.get(CHANNEL_FD_ENV):
        from fi.simulate.simulation.engines.livekit import CALL_CONNECTED, CALL_MONITOR

        channel = _WorkerChannel(int(channel_fd))
        CALL_CONNECTED.set(channel.announce_call_connected)
        CALL_MONITOR.set(channel.announce_call_monitor)
    # On the person's stop the engine hangs up at the next turn boundary and still reports the call it kept.
    report = await _default_place_call(spec, stop_when=lambda _messages, _persona: stop_requested())
    output = Path(sys.argv[1])
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(report.model_dump_json())
    logging.getLogger(__name__).info("voice worker result written")


if __name__ == "__main__":
    run_worker(main)
