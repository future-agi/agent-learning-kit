"""Execute one simulation with the environment supplied at process creation."""

from __future__ import annotations

import faulthandler
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from .isolated_process import (
    CHANNEL_FD_ENV,
    WorkerChannelClient,
    run_worker,
    stop_requested,
)
from .outbound import CallMonitorProvider


class _WorkerChannel:
    """Shares one locked parent IPC socket across call_connected, call_monitor, scenario_turn, and provider_throttled announcements."""

    def __init__(self, fd: int | WorkerChannelClient) -> None:
        self._client = (
            fd if isinstance(fd, WorkerChannelClient) else WorkerChannelClient(fd)
        )

    async def call_connected(self, provider_call_id: str) -> None:
        await self._client.send(
            {"op": "call_connected", "provider_call_id": provider_call_id}
        )

    async def call_monitor(
        self,
        provider: str,
        listen_url: str,
        expires_at: str | None = None,
    ) -> None:
        await self._client.send(
            {
                "op": "call_monitor",
                "provider": provider,
                "listen_url": listen_url,
                "expires_at": expires_at,
            }
        )

    async def call_monitor_livekit(
        self,
        room_name: str,
        livekit_url: str,
        expires_at: str | None = None,
    ) -> None:
        await self._client.send(
            {
                "op": "call_monitor",
                "provider": CallMonitorProvider.LIVEKIT.value,
                "room_name": room_name,
                "livekit_url": livekit_url,
                "expires_at": expires_at,
            }
        )

    announce_call_connected = call_connected
    announce_call_monitor = call_monitor
    announce_call_monitor_livekit = call_monitor_livekit

    async def scenario_turn(self, turn: Mapping[str, Any]) -> None:
        await self._client.send({"op": "scenario_turn", "turn": dict(turn)})

    async def provider_throttled(
        self, provider: str, status_code: int, retry_after_s: int
    ) -> None:
        await self._client.send(
            {
                "op": "provider_throttled",
                "provider": provider,
                "status_code": status_code,
                "retry_after_s": retry_after_s,
            }
        )

    def close(self) -> None:
        self._client.close()


def _call_announcer(
    fd: int | WorkerChannelClient,
) -> Callable[[str], Awaitable[None]]:
    """Sends the provider's id for each call placed to the harness, which tells the platform."""
    return _WorkerChannel(fd).call_connected


def _call_monitor_announcer(
    fd: int | WorkerChannelClient,
) -> Callable[[str, str, str | None], Awaitable[None]]:
    """Sends a call's live-listen URL to the harness, which tells the platform."""
    return _WorkerChannel(fd).call_monitor


def _livekit_call_monitor_announcer(
    fd: int | WorkerChannelClient,
) -> Callable[[str, str, str | None], Awaitable[None]]:
    """Sends a call's LiveKit room monitor details to the harness, which tells the platform."""
    return _WorkerChannel(fd).call_monitor_livekit


def _scenario_turn_announcer(
    fd: int | WorkerChannelClient,
) -> Callable[[Mapping[str, Any]], Awaitable[None]]:
    """Sends each completed voice turn to the harness, which spools it for the platform."""
    return _WorkerChannel(fd).scenario_turn


def _provider_throttle_announcer(
    channel: int | WorkerChannelClient,
) -> Callable[[str, int, int], Awaitable[None]]:
    """Sends an early provider throttle signal to the harness so peer calls pause immediately."""
    return _WorkerChannel(channel).provider_throttled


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
    call_monitor_livekit_token = None
    scenario_turn_token = None
    provider_throttled_token = None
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
        call_monitor_livekit_token = livekit_module.CALL_MONITOR_LIVEKIT.set(
            worker_channel.call_monitor_livekit
        )
        scenario_turn_token = livekit_module.SCENARIO_TURN.set(
            worker_channel.scenario_turn
        )
        provider_throttled_token = livekit_module.PROVIDER_THROTTLED.set(
            worker_channel.provider_throttled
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
            if call_monitor_livekit_token is not None:
                livekit_module.CALL_MONITOR_LIVEKIT.reset(call_monitor_livekit_token)
            if scenario_turn_token is not None:
                livekit_module.SCENARIO_TURN.reset(scenario_turn_token)
            if provider_throttled_token is not None:
                livekit_module.PROVIDER_THROTTLED.reset(provider_throttled_token)
        if worker_channel is not None:
            worker_channel.close()
    output = Path(sys.argv[1])
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(report.model_dump_json())
    logging.getLogger(__name__).info("voice worker result written")


if __name__ == "__main__":
    run_worker(main)
