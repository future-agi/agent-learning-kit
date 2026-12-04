"""Execute one simulation with the environment supplied at process creation."""

from __future__ import annotations

import faulthandler
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

from .isolated_process import (
    CHANNEL_FD_ENV,
    WorkerChannelClient,
    run_worker,
    stop_requested,
)


def _call_announcer(
    fd: int | WorkerChannelClient,
) -> Callable[[str], Awaitable[None]]:
    """Sends the provider's id for each call placed to the harness, which tells the platform."""
    channel = fd if isinstance(fd, WorkerChannelClient) else WorkerChannelClient(fd)

    async def announce(provider_call_id: str) -> None:
        await channel.send(
            {"op": "call_connected", "provider_call_id": provider_call_id}
        )

    return announce


def _provider_throttle_announcer(
    channel: WorkerChannelClient,
) -> Callable[[str, int, int], Awaitable[None]]:
    async def announce(provider: str, status_code: int, retry_after_s: int) -> None:
        await channel.send(
            {
                "op": "provider_throttled",
                "provider": provider,
                "status_code": status_code,
                "retry_after_s": retry_after_s,
            }
        )

    return announce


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
    channel_client: WorkerChannelClient | None = None
    call_connected_token = None
    provider_throttled_token = None
    if channel_fd := os.environ.get(CHANNEL_FD_ENV):
        from fi.simulate.simulation.engines.livekit import (
            CALL_CONNECTED,
            PROVIDER_THROTTLED,
        )

        channel_client = WorkerChannelClient(int(channel_fd))
        call_connected_token = CALL_CONNECTED.set(_call_announcer(channel_client))
        provider_throttled_token = PROVIDER_THROTTLED.set(
            _provider_throttle_announcer(channel_client)
        )
    try:
        # On the person's stop the engine hangs up at the next turn boundary and still reports the call it kept.
        report = await _default_place_call(
            spec, stop_when=lambda _messages, _persona: stop_requested()
        )
    finally:
        if call_connected_token is not None:
            call_connected_token.var.reset(call_connected_token)
        if provider_throttled_token is not None:
            provider_throttled_token.var.reset(provider_throttled_token)
        if channel_client is not None:
            channel_client.close()
    output = Path(sys.argv[1])
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(report.model_dump_json())
    logging.getLogger(__name__).info("voice worker result written")


if __name__ == "__main__":
    run_worker(main)
