from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import socket
import ssl
import threading
import time
from http.client import parse_headers
from typing import Any, BinaryIO, Mapping, Optional
from urllib.parse import urlparse

from fi.simulate.agent.wrapper import (
    AgentInput,
    AgentResponse,
    SimulationArtifact,
    SimulationEvent,
)
from fi.simulate.agent.wrapper import AgentWrapper
from fi.simulate.agent.wrappers.http import (
    _artifact_list,
    _content_text,
    _event_list,
    _optional_mapping,
    _redacted_endpoint,
    _render_template,
    _template_context,
    _tool_call_list,
    _tool_response_list,
)
from fi.simulate.agent.wrappers.http_stream import (
    HTTPStreamSpec,
    SSEFrame,
    SSEProtocolError,
    SSEReducer,
    _MISSING,
    _select,
)


class WebSocketConnectFailed(ConnectionError):
    """The agent's socket never opened: the connection was refused or the host did not resolve."""


class WebSocketAgentWrapper(AgentWrapper):
    """WebSocket target adapter.

    ``protocol="fi.alk"`` sends the platform's own JSON request on a new socket per turn and reads
    one JSON reply. ``protocol="json_template"`` speaks the agent's own frames: each turn is
    ``request_template`` rendered like the HTTP template, and the reply is read from the agent's
    frames with ``frames`` (the completion and text rules of an SSE stream, with paths selecting
    from ``{"data": <frame>}``) or, without it, from the first frame at ``response_path``. One
    socket is kept for the whole conversation, so the agent's own session stays open.
    """

    transport = "websocket"

    def __init__(
        self,
        *,
        endpoint: str,
        protocol: str = "fi.alk",
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        api_key_env: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 30.0,
        include_tools: bool = True,
        system_prompt: Optional[str] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        request_template: Any = None,
        response_path: str = "",
        frames: Optional[Mapping[str, Any] | HTTPStreamSpec] = None,
        session_path: str = "",
        persistent: Optional[bool] = None,
    ) -> None:
        if not endpoint:
            raise ValueError("endpoint is required")
        self.endpoint = endpoint
        self.protocol = _normalize_protocol(protocol)
        self.model = model
        self.api_key = api_key
        self.api_key_env = api_key_env
        self.headers = {str(k): str(v) for k, v in dict(headers or {}).items()}
        self.timeout = float(timeout)
        self.include_tools = bool(include_tools)
        self.system_prompt = system_prompt
        self.metadata = dict(metadata or {})
        self.request_template = request_template
        self.response_path = str(response_path or "").strip()
        self.frames = (
            frames
            if frames is None or isinstance(frames, HTTPStreamSpec)
            else HTTPStreamSpec.model_validate(frames)
        )
        self.session_path = str(session_path or "").strip()
        if self.protocol == "json_template" and self.request_template is None:
            raise ValueError("a custom WebSocket format requires a request_template")
        if self.protocol == "fi.alk" and (
            self.request_template is not None
            or self.frames is not None
            or self.response_path
        ):
            raise ValueError("WebSocket frame mapping requires protocol json_template")
        self.persistent = (
            self.protocol == "json_template" if persistent is None else bool(persistent)
        )
        self.session_id: Optional[str] = None
        self.connects = 0
        self.cancelled = False
        self._socket: Optional[socket.socket] = None
        self._reader: Optional[BinaryIO] = None
        self._lock = threading.Lock()

    async def call(self, input: AgentInput) -> AgentResponse:
        if self.protocol == "json_template":
            return await self._call_custom(input)
        started = time.time()
        request_payload = self._request_payload(input)
        headers = self._request_headers()
        status_code = 0
        response_payload: dict[str, Any] = {}
        error: Optional[str] = None
        try:
            status_code, response_payload = await asyncio.to_thread(
                self._send_json,
                request_payload,
                headers,
            )
            response = self._agent_response_from_payload(response_payload)
        except Exception as exc:
            error = str(exc)
            response = AgentResponse(content=f"WebSocket target failed: {exc}")

        latency_ms = round((time.time() - started) * 1000, 4)
        parsed = urlparse(self.endpoint)
        trace = {
            "kind": "external_agent_websocket_trace",
            "protocol": self.protocol,
            "endpoint": _redacted_endpoint(self.endpoint),
            "endpoint_host": parsed.netloc,
            "model": self.model,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "request_message_count": len(input.messages),
            "request_tool_count": len(input.tools) if self.include_tools else 0,
            "response_tool_call_count": len(response.tool_calls or []),
            "success": error is None and status_code == 101,
            "request_header_names": sorted(headers),
            "auth": {
                "mode": "bearer" if self._resolved_api_key() else "none",
                "api_key_env": self.api_key_env,
                "redacted": bool(self._resolved_api_key()),
            },
            "error": error,
            **self.metadata,
        }
        response.events.append(
            SimulationEvent(
                type="external_agent",
                name="external_agent_websocket_call",
                payload=trace,
            )
        )
        response.artifacts.append(
            SimulationArtifact(
                type="trace",
                role="agent",
                data=trace,
                metadata={"kind": "external_agent_websocket_trace"},
            )
        )
        state = dict(response.state or {})
        state["external_agent"] = trace
        state["external_agent_trace"] = trace
        response.state = state
        metadata = dict(response.metadata or {})
        metadata["external_agent"] = trace
        metadata["external_agent_trace"] = trace
        response.metadata = metadata
        return response

    def _request_payload(self, input: AgentInput) -> dict[str, Any]:
        messages = list(input.messages)
        if self.system_prompt:
            messages = [{"role": "system", "content": self.system_prompt}, *messages]
        return {
            "thread_id": input.thread_id,
            "execution_id": input.execution_id,
            "turn_index": input.turn_index,
            "scenario_name": input.scenario_name,
            "persona": input.persona,
            "situation": input.situation,
            "expected_outcome": input.expected_outcome,
            "messages": messages,
            "new_message": input.new_message,
            "tools": list(input.tools) if self.include_tools else [],
            "metadata": input.metadata,
        }

    def _request_headers(self) -> dict[str, str]:
        headers = dict(self.headers)
        api_key = self._resolved_api_key()
        if api_key and not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _resolved_api_key(self) -> str:
        if self.api_key not in (None, ""):
            return str(self.api_key)
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        return ""

    def _send_json(
        self,
        payload: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> tuple[int, dict[str, Any]]:
        sock, reader, status = self._open(headers)
        with sock, reader:
            _send_frame(sock, 1, json.dumps(payload, default=str).encode("utf-8"))
            text = _read_message(sock, reader, self.timeout)
            try:
                _send_frame(sock, 8, b"")
            except OSError:
                pass
        try:
            response = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"WebSocket target returned non-JSON response: {exc}") from exc
        if not isinstance(response, dict):
            raise ValueError("WebSocket target response must be a JSON object")
        return status, response

    def _open(
        self, headers: Mapping[str, str]
    ) -> tuple[socket.socket, BinaryIO, int]:
        parsed = urlparse(self.endpoint)
        if parsed.scheme not in {"ws", "wss"}:
            raise ValueError("WebSocketAgentWrapper supports ws:// and wss:// endpoints")
        host = parsed.hostname or ""
        port = int(parsed.port or (443 if parsed.scheme == "wss" else 80))
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        try:
            sock = socket.create_connection((host, port), timeout=self.timeout)
        except (ConnectionRefusedError, socket.gaierror) as exc:
            raise WebSocketConnectFailed(f"WebSocket agent unreachable: {exc}") from exc
        try:
            if parsed.scheme == "wss":
                context = ssl.create_default_context()
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                sock = context.wrap_socket(sock, server_hostname=host)
            reader = sock.makefile("rb")
            status = self._handshake(
                sock,
                reader,
                host=host,
                port=port,
                path=path,
                key=key,
                headers=headers,
            )
        except BaseException:
            sock.close()
            raise
        return sock, reader, status

    # -- the agent's own frame format ---------------------------------------------------------

    def _custom_payload(self, input: AgentInput) -> str:
        extra = {"session_id": self.session_id or ""}
        if self.system_prompt:
            extra["system_prompt"] = self.system_prompt
        rendered = _render_template(
            self.request_template, _template_context(input, extra=extra)
        )
        return rendered if isinstance(rendered, str) else json.dumps(rendered, default=str)

    def _exchange_custom(self, text: str, headers: Mapping[str, str]) -> dict[str, Any]:
        with self._lock:
            opened = False
            if self._socket is None or not self.persistent:
                self._close_socket()
                self._socket, self._reader, _ = self._open(headers)
                self.connects += 1
                opened = True
            sock, reader = self._socket, self._reader
            assert sock is not None and reader is not None
            try:
                _send_frame(sock, 1, text.encode("utf-8"))
                result = self._read_reply(sock, reader)
            except BaseException:
                # A broken or half-read socket is never reused for the next turn.
                self._close_socket()
                raise
            if not self.persistent:
                self._close_socket()
            result["opened"] = opened
            return result

    def _read_reply(self, sock: socket.socket, reader: BinaryIO) -> dict[str, Any]:
        deadline = time.monotonic() + self.timeout
        reducer = SSEReducer(self.frames) if self.frames is not None else None
        received = 0
        frames = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"WebSocket agent did not finish its reply within {self.timeout:g}s"
                )
            message = _read_message(sock, reader, remaining)
            frames += 1
            received += len(message)
            try:
                value: Any = json.loads(message)
            except ValueError:
                value = message
            self._capture_session(value)
            if reducer is None:
                if self.response_path:
                    selected = _select({"data": value}, self.response_path)
                    if selected is _MISSING or selected is None:
                        continue
                    text = selected if isinstance(selected, str) else json.dumps(selected)
                elif isinstance(value, dict):
                    text = _content_text(value.get("content") or value.get("message"))
                else:
                    text = str(value)
                return {"text": text, "frames": frames, "payload": value}
            try:
                done = reducer.accept(
                    SSEFrame(event="message", data=value, event_id=None),
                    bytes_received=received,
                )
            except SSEProtocolError as exc:
                raise ValueError(f"WebSocket agent frame invalid: {exc}") from exc
            if done is not None:
                return {"text": done.text, "frames": frames, "payload": value}

    def _capture_session(self, value: Any) -> None:
        if not self.session_path:
            return
        selected = _select({"data": value}, self.session_path)
        if isinstance(selected, (str, int)) and str(selected):
            self.session_id = str(selected)

    def _close_socket(self) -> None:
        sock, reader = self._socket, self._reader
        self._socket = self._reader = None
        if sock is None:
            return
        try:
            _send_frame(sock, 8, b"")
        except OSError:
            pass
        for item in (reader, sock):
            try:
                if item is not None:
                    item.close()
            except OSError:
                pass

    async def _call_custom(self, input: AgentInput) -> AgentResponse:
        started = time.time()
        headers = self._request_headers()
        error: Optional[str] = None
        timeout_error = network_error = connect_failed = False
        result: dict[str, Any] = {"text": "", "frames": 0, "opened": False}
        try:
            text = self._custom_payload(input)
            result = await asyncio.to_thread(self._exchange_custom, text, headers)
        except asyncio.CancelledError:
            await self.cancel()
            raise
        except Exception as exc:  # noqa: BLE001 - every failure becomes this turn's trace
            error = str(exc) or type(exc).__name__
            timeout_error = isinstance(exc, (TimeoutError, socket.timeout))
            # Only a connection that never opened is a connect failure. A TLS or certificate
            # error, or a socket that broke mid-conversation, is the agent's endpoint answering.
            connect_failed = isinstance(exc, WebSocketConnectFailed)
            network_error = connect_failed or isinstance(exc, ConnectionError)
        parsed = urlparse(self.endpoint)
        trace = {
            **self.metadata,
            "kind": "external_agent_websocket_trace",
            "transport": "websocket",
            "protocol": self.protocol,
            "endpoint": _redacted_endpoint(self.endpoint),
            "endpoint_host": parsed.hostname,
            "model": self.model,
            "status_code": 101 if error is None else 0,
            "latency_ms": round((time.time() - started) * 1000, 4),
            "request_message_count": len(input.messages),
            "reply_frames": result.get("frames", 0),
            "socket_opened": bool(result.get("opened")),
            "socket_connects": self.connects,
            "session_id": self.session_id,
            "success": error is None,
            "error": error,
            "failure_stage": None if error is None else "websocket",
            "timeout_error": timeout_error,
            "network_error": network_error,
            "connect_failed": connect_failed,
            "request_header_names": sorted(headers),
            "auth": {
                "mode": "bearer" if self._resolved_api_key() else "none",
                "api_key_env": self.api_key_env,
                "redacted": bool(self._resolved_api_key()),
            },
        }
        response = AgentResponse(content=str(result.get("text") or "") if error is None else "")
        response.events.append(
            SimulationEvent(
                type="external_agent", name="external_agent_websocket_call", payload=trace
            )
        )
        response.artifacts.append(
            SimulationArtifact(
                type="trace",
                role="agent",
                data=trace,
                metadata={"kind": "external_agent_websocket_trace"},
            )
        )
        response.state = {"external_agent": trace, "external_agent_trace": trace}
        response.metadata = {"external_agent": trace, "external_agent_trace": trace}
        return response

    async def cancel(self) -> None:
        """Close the conversation's socket now and record that it was cancelled."""
        self.cancelled = True
        await asyncio.to_thread(self._close_now)

    def _close_now(self) -> None:
        # Shutting the socket down wakes a turn blocked reading it; the turn then closes it.
        sock = self._socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._lock.acquire(timeout=5):
            try:
                self._close_socket()
            finally:
                self._lock.release()

    async def aclose(self) -> None:
        await asyncio.to_thread(self._close_now)

    def _handshake(
        self,
        sock: socket.socket,
        reader: BinaryIO,
        *,
        host: str,
        port: int,
        path: str,
        key: str,
        headers: Mapping[str, str],
    ) -> int:
        request_headers = {
            "Host": f"{host}:{port}",
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": key,
            "Sec-WebSocket-Version": "13",
            **dict(headers),
        }
        request = "GET " + path + " HTTP/1.1\r\n" + "\r\n".join(
            f"{name}: {value}" for name, value in request_headers.items()
        ) + "\r\n\r\n"
        sock.sendall(request.encode("utf-8"))
        parts = reader.readline(65537).split()
        status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        response_headers = parse_headers(reader)
        expected_accept = base64.b64encode(
            hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
            ).digest()
        ).decode("ascii")
        if status != 101:
            raise ValueError(f"WebSocket target returned status {status}")
        if response_headers.get("sec-websocket-accept") != expected_accept:
            raise ValueError("WebSocket target returned invalid accept key")
        return status

    def _agent_response_from_payload(self, payload: Mapping[str, Any]) -> AgentResponse:
        return AgentResponse(
            content=_content_text(payload.get("content") or payload.get("message")),
            tool_calls=_tool_call_list(payload.get("tool_calls")),
            tool_responses=_tool_response_list(payload.get("tool_responses")),
            artifacts=_artifact_list(payload.get("artifacts")),
            events=_event_list(payload.get("events")),
            memory_updates=_optional_mapping(payload.get("memory_updates")),
            state=_optional_mapping(payload.get("state")),
            metadata=_optional_mapping(payload.get("metadata")),
        )


def _normalize_protocol(value: str) -> str:
    protocol = str(value or "fi.alk").lower().replace("-", "_")
    aliases = {
        "agent_learning_websocket": "fi.alk",
        "websocket": "fi.alk",
        "ws": "fi.alk",
    }
    protocol = aliases.get(protocol, protocol)
    if protocol not in {"fi.alk", "json_template"}:
        raise ValueError("protocol must be fi.alk or json_template")
    return protocol


def _send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length <= 0xFFFF:
        header.extend([0xFE, *length.to_bytes(2, "big")])
    else:
        header.extend([0xFF, *length.to_bytes(8, "big")])
    key = os.urandom(4)
    masked = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    sock.sendall(bytes(header) + key + masked)


def _read_message(sock: socket.socket, reader: BinaryIO, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    message = bytearray()
    fragmented = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("WebSocket target timed out before returning JSON")
        sock.settimeout(remaining)
        first, second = _read_exact(reader, 2)
        final, opcode = bool(first & 0x80), first & 0x0F
        if first & 0x70 or second & 0x80:
            raise ValueError("Invalid WebSocket server frame")
        length = second & 0x7F
        if opcode == 8:
            raise ValueError("WebSocket target closed before returning JSON")
        if opcode in (9, 10):
            if not final or length > 125:
                raise ValueError("Invalid WebSocket control frame")
            control = _read_exact(reader, length)
            if opcode == 9:
                _send_frame(sock, 10, control)
            continue
        if opcode not in (0, 1, 2) or (opcode == 0) != fragmented:
            raise ValueError("Unexpected WebSocket data frame")
        if length == 126:
            length = int.from_bytes(_read_exact(reader, 2), "big")
        elif length == 127:
            length = int.from_bytes(_read_exact(reader, 8), "big")
        if len(message) + length > 16 * 1024 * 1024:
            raise ValueError("WebSocket response exceeds 16 MiB")
        message.extend(_read_exact(reader, length))
        if final:
            return message.decode("utf-8")
        fragmented = True


def _read_exact(reader: BinaryIO, size: int) -> bytes:
    data = reader.read(size)
    if len(data) != size:
        raise ValueError("WebSocket connection closed unexpectedly")
    return data
