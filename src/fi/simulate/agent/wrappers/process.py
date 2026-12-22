"""Talk to an agent that runs as a long-lived local process.

The process is started once per conversation (one wrapper instance). Each turn is written to its
stdin as one line of JSON, and its stdout is read line by line until the reply is complete:

* ``end_marker``: a line equal to the marker ends the reply (the marker is not part of it);
* ``frames``: stdout lines are JSON frames read with the same completion and text rules as a
  server-sent event stream (``HTTPStreamSpec``; paths select from ``{"data": <line>}``);
* neither: the first non-empty line is the whole reply.

A reply that does not complete in time ends the turn with a timeout result and stops the process,
so a late reply never lands in the next turn. Cancelling a turn, or closing the wrapper, stops the
whole process tree.
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fi.simulate.agent.wrapper import (
    AgentInput,
    AgentResponse,
    AgentWrapper,
    SimulationArtifact,
    SimulationEvent,
)
from fi.simulate.agent.wrappers.http import (
    _render_template,
    _select_response_value,
    _template_context,
)
from fi.simulate.agent.wrappers.http_stream import (
    HTTPStreamSpec,
    SSEFrame,
    SSEProtocolError,
    SSEReducer,
)

MAX_LINE_BYTES = 1024 * 1024
MAX_REPLY_LINES = 32_768
_EOF = object()
_REPLY_KEYS = ("content", "message", "text", "reply", "output", "response")


class ProcessTransportError(RuntimeError):
    """A turn could not be exchanged with the process. ``code`` is a closed value."""

    def __init__(self, code: str, message: str, *, partial_text: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.partial_text = partial_text

    @property
    def timeout(self) -> bool:
        return self.code == "process_turn_timeout"


@dataclass
class ProcessReply:
    text: str
    lines: list[Any] = field(default_factory=list)
    frames: int = 0


def reply_text(value: Any, response_path: str = "") -> str:
    """The reply text of one decoded line: a path into JSON, a common reply key, or the line itself."""
    if response_path:
        selected = _select_response_value(value, response_path)
        return selected if isinstance(selected, str) else json.dumps(selected)
    if isinstance(value, Mapping):
        for key in _REPLY_KEYS:
            item = value.get(key)
            if isinstance(item, str):
                return item
        return json.dumps(value, ensure_ascii=False)
    return value if isinstance(value, str) else json.dumps(value)


def _decode_line(line: str) -> Any:
    stripped = line.strip()
    if stripped.startswith(("{", "[")):
        try:
            return json.loads(stripped)
        except ValueError:
            return stripped
    return stripped


def kill_process_tree(process: subprocess.Popen, *, grace: float = 2.0) -> None:
    """Stop ``process`` and every process in its session: TERM, then KILL after ``grace``."""
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    for stream in (process.stdin, process.stdout, process.stderr):
        try:
            if stream is not None:
                stream.close()
        except OSError:
            pass


class PersistentProcess:
    """One running agent process and its line-based exchange (thread-safe, blocking)."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        end_marker: str | None = None,
        frames: HTTPStreamSpec | None = None,
        response_path: str = "",
    ) -> None:
        argv = [str(item) for item in command]
        if not argv or not all(argv) or any("\x00" in item for item in argv):
            raise ValueError("process command must be a non-empty argv list")
        self.command = argv
        self.cwd = cwd
        self.env = dict(env) if env is not None else None
        self.end_marker = end_marker if end_marker else None
        self.frames = frames
        self.response_path = str(response_path or "").strip()
        self._process: subprocess.Popen | None = None
        self._lines: queue.Queue = queue.Queue()
        self._stderr: collections.deque[str] = collections.deque(maxlen=50)
        self._lock = threading.Lock()
        self.starts = 0

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self) -> None:
        if self.running:
            return
        self.close()
        environment = {**os.environ, **(self.env or {})}
        environment.setdefault("PYTHONUNBUFFERED", "1")
        try:
            process = subprocess.Popen(
                self.command,
                cwd=self.cwd,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise ProcessTransportError(
                "process_start_failed", f"agent process could not start: {exc}"
            ) from exc
        self._process = process
        self._lines = queue.Queue()
        self._stderr.clear()
        self.starts += 1
        threading.Thread(
            target=self._pump_stdout, args=(process, self._lines), daemon=True
        ).start()
        threading.Thread(target=self._pump_stderr, args=(process,), daemon=True).start()

    @staticmethod
    def _pump_stdout(process: subprocess.Popen, lines: queue.Queue) -> None:
        stream = process.stdout
        try:
            while stream is not None:
                raw = stream.readline(MAX_LINE_BYTES + 1)
                if not raw:
                    break
                lines.put(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        lines.put(_EOF)

    def _pump_stderr(self, process: subprocess.Popen) -> None:
        stream = process.stderr
        try:
            while stream is not None:
                raw = stream.readline(MAX_LINE_BYTES)
                if not raw:
                    break
                self._stderr.append(raw.decode("utf-8", errors="replace").rstrip())
        except (OSError, ValueError):
            pass

    def stderr_tail(self, limit: int = 2000) -> str:
        return "\n".join(self._stderr)[-limit:]

    def exchange(self, line: str, *, timeout: float) -> ProcessReply:
        """Write one request line and read until the reply completes, within ``timeout`` seconds."""
        if "\n" in line or "\r" in line:
            raise ValueError("a request must be a single line")
        with self._lock:
            self.start()
            process = self._process
            assert process is not None and process.stdin is not None
            try:
                process.stdin.write(line.encode("utf-8") + b"\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError) as exc:
                raise ProcessTransportError(
                    "process_exited",
                    self._exited_message(process, "before it read the turn"),
                ) from exc
            try:
                return self._read_reply(process, time.monotonic() + timeout, timeout)
            except ProcessTransportError as exc:
                if exc.timeout:
                    # A late reply must never be read as the next turn's.
                    kill_process_tree(process, grace=0.5)
                raise

    def _read_reply(
        self, process: subprocess.Popen, deadline: float, timeout: float
    ) -> ProcessReply:
        reducer = SSEReducer(self.frames) if self.frames is not None else None
        texts: list[str] = []
        decoded: list[Any] = []
        received = 0
        while True:
            remaining = deadline - time.monotonic()
            partial = reducer.text if reducer is not None else "\n".join(texts)
            if remaining <= 0:
                raise ProcessTransportError(
                    "process_turn_timeout",
                    f"agent process did not finish its reply within {timeout:g}s",
                    partial_text=partial,
                )
            try:
                item = self._lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if item is _EOF:
                raise ProcessTransportError(
                    "process_exited",
                    self._exited_message(process, "before its reply completed"),
                    partial_text=partial,
                )
            received += len(item)
            if len(decoded) >= MAX_REPLY_LINES:
                raise ProcessTransportError(
                    "process_reply_too_long", "agent process reply exceeds the line limit"
                )
            if self.end_marker is not None and item.strip() == self.end_marker:
                text = reducer.text if reducer is not None else "\n".join(texts)
                return ProcessReply(text=text, lines=decoded, frames=len(decoded))
            if not item.strip():
                continue
            value = _decode_line(item)
            decoded.append(value)
            if reducer is not None:
                try:
                    done = reducer.accept(
                        SSEFrame(event="message", data=value, event_id=None),
                        bytes_received=received,
                    )
                except SSEProtocolError as exc:
                    raise ProcessTransportError(
                        "process_reply_invalid", str(exc), partial_text=exc.partial_text
                    ) from exc
                if done is not None:
                    return ProcessReply(text=done.text, lines=decoded, frames=len(decoded))
                continue
            try:
                texts.append(reply_text(value, self.response_path))
            except ValueError as exc:
                raise ProcessTransportError("process_reply_invalid", str(exc)) from exc
            if self.end_marker is None:
                return ProcessReply(text=texts[0], lines=decoded, frames=1)

    def _exited_message(self, process: subprocess.Popen, when: str) -> str:
        try:
            code = process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            code = None
        detail = self.stderr_tail()
        status = f"exited {code}" if code is not None else "closed its output"
        return f"agent process {status} {when}" + (f": {detail}" if detail else "")

    def close(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            kill_process_tree(process)


class ProcessAgentWrapper(AgentWrapper):
    """Run a conversation against one long-lived agent process."""

    transport = "process"

    def __init__(
        self,
        *,
        command: Sequence[str],
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        request_template: Any = None,
        response_path: str = "",
        end_marker: str | None = None,
        frames: Mapping[str, Any] | HTTPStreamSpec | None = None,
        timeout: float = 30.0,
        include_tools: bool = True,
        system_prompt: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        spec = (
            frames
            if isinstance(frames, HTTPStreamSpec) or frames is None
            else HTTPStreamSpec.model_validate(frames)
        )
        self.process = PersistentProcess(
            command,
            cwd=cwd,
            env=env,
            end_marker=end_marker,
            frames=spec,
            response_path=response_path,
        )
        self.request_template = request_template
        self.timeout = float(timeout)
        self.include_tools = bool(include_tools)
        self.system_prompt = system_prompt
        self.metadata = dict(metadata or {})
        self.cancelled = False
        self.events: list[dict[str, Any]] = []

    def _request_line(self, input: AgentInput) -> str:
        if self.request_template is not None:
            payload = _render_template(self.request_template, _template_context(input))
        else:
            messages = list(input.messages)
            if self.system_prompt:
                messages = [{"role": "system", "content": self.system_prompt}, *messages]
            payload = {
                "thread_id": input.thread_id,
                "execution_id": input.execution_id,
                "turn_index": input.turn_index,
                "messages": messages,
                "new_message": input.new_message,
                "tools": list(input.tools) if self.include_tools else [],
                "metadata": input.metadata,
            }
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)

    async def call(self, input: AgentInput) -> AgentResponse:
        started = time.time()
        first_start = self.process.starts == 0
        error: str | None = None
        code: str | None = None
        reply = ProcessReply(text="")
        try:
            line = self._request_line(input)
            reply = await asyncio.to_thread(
                self.process.exchange, line, timeout=self.timeout
            )
        except asyncio.CancelledError:
            await self.cancel()
            raise
        except ProcessTransportError as exc:
            error, code = str(exc), exc.code
            reply = ProcessReply(text=exc.partial_text)
        except (ValueError, TypeError) as exc:
            error, code = str(exc), "process_request_invalid"
        trace = {
            **self.metadata,
            "kind": "external_agent_process_trace",
            "transport": "process",
            "mode": "persistent",
            "status_code": 0,
            "latency_ms": round((time.time() - started) * 1000, 4),
            "process_started": first_start and self.process.starts > 0,
            "process_starts": self.process.starts,
            "reply_frames": reply.frames,
            "request_message_count": len(input.messages),
            "success": error is None,
            "error": error,
            "failure_stage": code,
            "timeout_error": code == "process_turn_timeout",
            # A process that would not start, or stopped mid-turn, is a connection problem.
            "network_error": code in {"process_start_failed", "process_exited"},
            "response_excerpt": reply.text[-2000:] if error else "",
        }
        response = AgentResponse(content=reply.text if error is None else "")
        response.events.append(
            SimulationEvent(type="external_agent", name="external_agent_process_call", payload=trace)
        )
        response.artifacts.append(
            SimulationArtifact(
                type="trace",
                role="agent",
                data=trace,
                metadata={"kind": "external_agent_process_trace"},
            )
        )
        response.state = {"external_agent": trace, "external_agent_trace": trace}
        response.metadata = {"external_agent": trace, "external_agent_trace": trace}
        return response

    async def cancel(self) -> None:
        """Stop the process tree now and record that the conversation was cancelled."""
        self.cancelled = True
        self.events.append({"event": "cancelled", "at": time.time(), "pid": self.process.pid})
        await asyncio.to_thread(self.process.close)

    async def aclose(self) -> None:
        await asyncio.to_thread(self.process.close)


__all__ = [
    "PersistentProcess",
    "ProcessAgentWrapper",
    "ProcessReply",
    "ProcessTransportError",
    "kill_process_tree",
    "reply_text",
]
