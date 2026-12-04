from __future__ import annotations

import json
import logging
import os
from collections.abc import AsyncIterator, Callable
from typing import Any
from urllib.parse import urlparse

import aiohttp

from fi.simulate.agent.definition import VapiTargetConfig
from fi.simulate.runtime.failures import (
    CALL_MONITOR,
    notify_provider_throttle,
    parse_retry_after_seconds,
    resolve_provider_retry_after_seconds,
)
from fi.simulate.simulation.bridge.audio import PCMResampler
from fi.simulate.simulation.bridge.connector import ConnectorConfig, ProviderConnector

logger = logging.getLogger(__name__)
VAPI_SAMPLE_RATE = 16000
_MAX_LISTEN_URL_LENGTH = 2048


def _valid_listen_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if (
        not candidate
        or len(candidate) > _MAX_LISTEN_URL_LENGTH
        or any(char.isspace() for char in candidate)
    ):
        return None
    try:
        parsed = urlparse(candidate)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("ws", "wss") or not parsed.netloc or not hostname:
        return None
    return candidate


class VapiWebSocketError(RuntimeError):
    provider = "vapi"

    def __init__(
        self,
        code: str,
        status: int | None = None,
        *,
        retry_after_s: int | None = None,
    ) -> None:
        super().__init__(code if status is None else f"{code}:{status}")
        self.code = code
        self.status = status
        self.retry_after_s = resolve_provider_retry_after_seconds(
            status=status,
            retry_after_s=retry_after_s,
        )

    @property
    def retryable(self) -> bool:
        if self.status is not None:
            return self.status == 429 or self.status >= 500
        return self.code.endswith("_timeout")


class VapiWebSocketConnector(ProviderConnector):
    def __init__(self, config: ConnectorConfig) -> None:
        self._config = config
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._call_id: str | None = None
        self._listen_url: str | None = None
        self._connected = False
        self._resamplers: dict[int, PCMResampler] = {}
        self._on_tool_call: Callable[[dict[str, Any]], None] | None = None

    @classmethod
    def from_target(
        cls,
        target: VapiTargetConfig,
        *,
        first_message_mode: str | None = None,
    ) -> "VapiWebSocketConnector":
        api_key = os.environ.get(target.api_key_env, "").strip()
        if not api_key:
            raise ValueError("vapi_websocket_config_missing: " + target.api_key_env)
        return cls(
            ConnectorConfig(
                api_key=api_key,
                assistant_id=target.assistant_id,
                api_url=f"{str(target.api_base_url).rstrip('/')}/call",
                first_message_mode=first_message_mode,
                call_metadata=dict(target.call_metadata),
                call_variables=dict(target.call_variables),
            )
        )

    @classmethod
    def from_env(cls) -> "VapiWebSocketConnector":
        api_key = os.environ.get("VAPI_API_KEY", "").strip()
        assistant_id = os.environ.get("VAPI_ASSISTANT_ID", "").strip()
        missing = [
            name
            for name, value in (
                ("VAPI_API_KEY", api_key),
                ("VAPI_ASSISTANT_ID", assistant_id),
            )
            if not value
        ]
        if missing:
            raise ValueError("vapi_websocket_config_missing: " + ", ".join(missing))
        return cls.from_target(
            VapiTargetConfig(
                assistant_id=assistant_id,
                api_base_url=os.environ.get("VAPI_API_BASE_URL", "https://api.vapi.ai"),
            )
        )

    async def connect(self) -> None:
        self._session = aiohttp.ClientSession()
        try:
            payload = {
                "assistantId": self._config.assistant_id,
                "transport": {
                    "provider": "vapi.websocket",
                    "audioFormat": {
                        "format": "pcm_s16le",
                        "container": "raw",
                        "sampleRate": VAPI_SAMPLE_RATE,
                    },
                },
            }
            overrides: dict[str, object] = {}
            if CALL_MONITOR.get() is not None:
                overrides["monitorPlan"] = {"listenEnabled": True}
            if self._config.first_message_mode:
                overrides["firstMessageMode"] = self._config.first_message_mode
            if self._config.call_metadata:
                overrides["metadata"] = dict(self._config.call_metadata)
            if self._config.call_variables:
                overrides["variableValues"] = dict(self._config.call_variables)
            if overrides:
                payload["assistantOverrides"] = overrides
            async with self._session.post(
                self._config.api_url,
                headers={"Authorization": f"Bearer {self._config.api_key}"},
                json=payload,
            ) as response:
                if response.status != 201:
                    err = VapiWebSocketError(
                        "vapi_websocket_call_create_failed",
                        response.status,
                        retry_after_s=parse_retry_after_seconds(
                            getattr(response, "headers", None)
                        ),
                    )
                    if err.retryable:
                        err._throttle_notified = await notify_provider_throttle(
                            provider=err.provider,
                            status=err.status,
                            retry_after_s=err.retry_after_s,
                        )
                    raise err
                payload = await response.json()
            call_id = payload.get("id") if isinstance(payload, dict) else None
            transport = payload.get("transport") if isinstance(payload, dict) else None
            monitor = payload.get("monitor") if isinstance(payload, dict) else None
            websocket_url = (
                transport.get("websocketCallUrl")
                if isinstance(transport, dict)
                else None
            )
            raw_listen_url = (
                monitor.get("listenUrl") if isinstance(monitor, dict) else None
            )
            if not isinstance(call_id, str) or not call_id.strip():
                raise ValueError("vapi_websocket_response_missing_call_id")
            if not isinstance(websocket_url, str) or not websocket_url.startswith(
                ("ws://", "wss://")
            ):
                raise ValueError("vapi_websocket_response_missing_url")
            self._call_id = call_id
            self._listen_url = _valid_listen_url(raw_listen_url)
            try:
                self._ws = await self._session.ws_connect(websocket_url)
            except aiohttp.WSServerHandshakeError as exc:
                err = VapiWebSocketError(
                    "vapi_websocket_handshake_failed",
                    exc.status,
                    retry_after_s=parse_retry_after_seconds(
                        getattr(exc, "headers", None)
                    ),
                )
                if err.retryable:
                    err._throttle_notified = await notify_provider_throttle(
                        provider=err.provider,
                        status=err.status,
                        retry_after_s=err.retry_after_s,
                    )
                raise err from exc
            self._connected = True
            logger.info("vapi_websocket_connected", extra={"call_id": call_id})
        except Exception:
            await self.disconnect()
            raise

    async def send_audio(self, data: bytes, sample_rate: int) -> None:
        if not self._ws or self._ws.closed:
            return
        if sample_rate != VAPI_SAMPLE_RATE:
            resampler = self._resamplers.setdefault(
                sample_rate,
                PCMResampler(from_rate=sample_rate, to_rate=VAPI_SAMPLE_RATE),
            )
            data = resampler.convert(data)
        await self._ws.send_bytes(data)

    async def recv_audio(self) -> AsyncIterator[tuple[bytes, int]]:
        if not self._ws or self._ws.closed:
            return
        async for message in self._ws:
            if message.type == aiohttp.WSMsgType.BINARY:
                yield message.data, VAPI_SAMPLE_RATE
            elif message.type == aiohttp.WSMsgType.TEXT:
                if self._on_tool_call is not None:
                    self._dispatch_tool_events(message.data)
                if self._is_call_end_event(message.data):
                    logger.info(
                        "vapi_websocket_call_ended",
                        extra={"call_id": self._call_id},
                    )
                    break
            elif message.type in {
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.ERROR,
            }:
                break
        self._connected = False

    @staticmethod
    def _is_call_end_event(payload: str) -> bool:
        try:
            data = json.loads(payload)
        except ValueError:
            return False
        if not isinstance(data, dict):
            return False
        event_type = str(data.get("type") or "").lower()
        if event_type in {"hangup", "call-ended", "end-of-call-report"}:
            return True
        return event_type == "status-update" and str(
            data.get("status") or ""
        ).lower() in {"ended", "ending"}

    async def disconnect(self) -> None:
        self._connected = False
        self._listen_url = None
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def call_id(self) -> str | None:
        return self._call_id

    @property
    def listen_url(self) -> str | None:
        return self._listen_url

    def set_tool_call_listener(
        self, listener: Callable[[dict[str, Any]], None] | None
    ) -> None:
        self._on_tool_call = listener

    def _dispatch_tool_events(self, payload: str) -> None:
        listener = self._on_tool_call
        if listener is None:
            return
        for event in self._extract_tool_events(payload):
            try:
                listener(event)
            except Exception as exc:  # noqa: BLE001 - best-effort telemetry
                logger.warning(
                    "vapi_tool_call_listener_failed: %s", type(exc).__name__
                )

    @staticmethod
    def _extract_tool_events(payload: str) -> list[dict[str, Any]]:
        try:
            data = json.loads(payload)
        except ValueError:
            return []
        if not isinstance(data, dict):
            return []
        body = data.get("message") if isinstance(data.get("message"), dict) else data
        event_type = str(body.get("type") or "").lower()
        events: list[dict[str, Any]] = []
        if event_type == "tool-calls":
            raw_list = body.get("toolCallList") or body.get("toolWithToolCallList") or []
            if isinstance(raw_list, list):
                for entry in raw_list:
                    if not isinstance(entry, dict):
                        continue
                    call = (
                        entry.get("toolCall")
                        if isinstance(entry.get("toolCall"), dict)
                        else entry
                    )
                    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                    name = call.get("name") or entry.get("name") or fn.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    args = (
                        call.get("arguments")
                        if "arguments" in call
                        else call.get("parameters", fn.get("arguments", fn.get("parameters")))
                    )
                    events.append(
                        {
                            "id": call.get("id") or call.get("toolCallId") or "",
                            "name": name.strip(),
                            "status": "pending",
                            "args": args,
                            "result": None,
                        }
                    )
        elif event_type == "function-call":
            fn = body.get("functionCall") if isinstance(body.get("functionCall"), dict) else {}
            name = fn.get("name") or body.get("name")
            if isinstance(name, str) and name.strip():
                events.append(
                    {
                        "id": body.get("toolCallId") or body.get("id") or fn.get("id") or "",
                        "name": name.strip(),
                        "status": "pending",
                        "args": fn.get("parameters", fn.get("arguments")),
                        "result": None,
                    }
                )
        elif event_type in {"tool-call-result", "tool-calls-result"}:
            raw_results = body.get("results") if isinstance(body.get("results"), list) else [body]
            for entry in raw_results:
                if not isinstance(entry, dict):
                    continue
                error_value = entry.get("error")
                is_error = bool(error_value) or bool(entry.get("isError"))
                events.append(
                    {
                        "id": entry.get("toolCallId") or entry.get("id") or "",
                        "name": str(entry.get("name") or "").strip(),
                        "status": "error" if is_error else "ok",
                        "args": None,
                        "result": error_value if is_error else entry.get("result"),
                    }
                )
        return events
