from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any


class ProviderConnector(ABC):
    @abstractmethod
    async def connect(self) -> None:
        """Create the provider call and establish its media connection."""

    @abstractmethod
    async def send_audio(self, data: bytes, sample_rate: int) -> None:
        """Send PCM s16le mono audio to the provider."""

    @abstractmethod
    async def recv_audio(self) -> AsyncIterator[tuple[bytes, int]]:
        """Yield provider PCM audio frames and their sample rate."""
        yield b"", 0  # pragma: no cover

    @abstractmethod
    async def disconnect(self) -> None:
        """Close the provider media connection."""

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Whether the provider media connection is alive."""

    @property
    def is_agent_ready(self) -> bool:
        return self.is_connected

    @property
    def call_id(self) -> str | None:
        return None

    @property
    def listen_url(self) -> str | None:
        return None

    def set_tool_call_listener(
        self, listener: Callable[[dict[str, Any]], None] | None
    ) -> None:
        del listener


@dataclass(frozen=True)
class ConnectorConfig:
    api_key: str = field(repr=False)
    assistant_id: str
    api_url: str
    livekit_url: str = ""
    first_message_mode: str | None = None
    call_metadata: dict[str, str] = field(default_factory=dict)
    call_variables: dict[str, str] = field(default_factory=dict)
