"""HTTP bridge for submitted one-shot conversational commands.

This is the lowest-common-denominator runtime boundary for a repository that ships a runnable
command but no server or importable ``agent_callback``.  The submitted command remains the code
under test.  Each turn is supplied via ``ALK_SUBPROCESS_INPUT`` (JSON stdin by default, raw text
stdin, a literal argv slot, or a private per-turn temp file path) alongside explicit environment
variables, and its stdout, without a tracing SDK's start-up banner, is returned as the assistant
response.

With ``ALK_SUBPROCESS_MODE=persistent`` the command is started once per conversation (the
request's ``thread_id``) instead of once per turn. Each turn is written to its stdin as one JSON
line, and stdout is read line by line until ``ALK_SUBPROCESS_END_MARKER`` or until the completion
rule in ``ALK_SUBPROCESS_FRAMES``; one of the two is required, because timing cannot tell where an
unframed reply ends. Output left over from an earlier turn is dropped before each turn and counted
in the turn's trace.
A turn that does not complete in time stops that conversation's process tree so a late reply never
reaches the next turn; the conversation's next process records that it is a restart.

Repositories can opt into the richer callback or HTTP contracts without using this adapter.
"""

from __future__ import annotations

import collections
import json
import math
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ARGV_MESSAGE_PLACEHOLDER = re.compile(
    r"\{\{user_message\}\}|\{\{new_message_content\}\}|\{user_message\}|\$\{ALK_USER_MESSAGE\}|\$ALK_USER_MESSAGE(?![A-Za-z0-9_])"
)
_ARGV_ENV_PLACEHOLDER = re.compile(
    r"\$\{([A-Z][A-Z0-9_]*)\}|\$([A-Z][A-Z0-9_]*)(?![A-Za-z0-9_])"
)
DEFAULT_SUBPROCESS_TIMEOUT_SECONDS = 110.0
SURFACE_SUBPROCESS_TIMEOUT_SECONDS = 540.0
TURN_TIMEOUT_HEADER = "X-ALK-Turn-Timeout"
_FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class InputMode(str, Enum):
    STDIN_JSON = "stdin_json"
    STDIN_TEXT = "stdin_text"
    ARGV = "argv"
    TEMP_FILE = "temp_file"


_VALID_MODES = frozenset(member.value for member in InputMode)


def _subprocess_timeout_seconds() -> float:
    raw = os.environ.get("ALK_SUBPROCESS_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_SUBPROCESS_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_SUBPROCESS_TIMEOUT_SECONDS
    return value if math.isfinite(value) and value > 0 else DEFAULT_SUBPROCESS_TIMEOUT_SECONDS


def _resolve_turn_timeout(header_value: str | None) -> float:
    configured = _subprocess_timeout_seconds()
    if not header_value:
        return configured
    try:
        requested = float(header_value.strip())
    except ValueError:
        return configured
    if not math.isfinite(requested) or requested <= 0:
        return configured
    return min(configured, requested)


def _command() -> list[str]:
    value = json.loads(os.environ["ALK_SUBPROCESS_COMMAND"])
    if (
        not isinstance(value, list)
        or not value
        or not all(
            isinstance(item, str) and item and "\x00" not in item for item in value
        )
    ):
        raise RuntimeError("ALK_SUBPROCESS_COMMAND must be a non-empty JSON argv array")
    return value


def _input_spec(command: list[str]) -> dict[str, Any]:
    raw = os.environ.get("ALK_SUBPROCESS_INPUT", "").strip()
    if not raw:
        return {"mode": InputMode.STDIN_JSON}
    try:
        spec = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"ALK_SUBPROCESS_INPUT must be valid JSON: {exc}") from exc
    if not isinstance(spec, dict):
        raise RuntimeError("ALK_SUBPROCESS_INPUT must be a JSON object")
    raw_mode = spec.get("mode")
    if not isinstance(raw_mode, str) or raw_mode not in _VALID_MODES:
        raise RuntimeError(f"ALK_SUBPROCESS_INPUT has unsupported mode: {raw_mode!r}")
    mode = InputMode(raw_mode)
    normalized: dict[str, Any] = {"mode": mode}
    if mode in {InputMode.ARGV, InputMode.TEMP_FILE}:
        arg_index = spec.get("arg_index")
        if (
            isinstance(arg_index, bool)
            or not isinstance(arg_index, int)
            or arg_index < 1
            or arg_index > len(command)
        ):
            raise RuntimeError(
                f"ALK_SUBPROCESS_INPUT arg_index must be an int in [1, {len(command)}]"
            )
        normalized["arg_index"] = arg_index
    if mode is InputMode.TEMP_FILE:
        filename = spec.get("filename")
        if filename is None:
            filename = "input.txt"
        if not isinstance(filename, str) or not _FILENAME_PATTERN.fullmatch(filename):
            raise RuntimeError(f"ALK_SUBPROCESS_INPUT filename is invalid: {filename!r}")
        normalized["filename"] = filename
    elif spec.get("filename") is not None:
        raise RuntimeError("ALK_SUBPROCESS_INPUT filename is only valid for temp_file mode")
    return normalized


def _persistent_spec() -> dict[str, Any] | None:
    mode = os.environ.get("ALK_SUBPROCESS_MODE", "").strip().lower()
    if not mode:
        return None
    if mode != "persistent":
        raise RuntimeError(f"ALK_SUBPROCESS_MODE has unsupported value: {mode!r}")
    if INPUT_SPEC["mode"] is not InputMode.STDIN_JSON:
        raise RuntimeError("ALK_SUBPROCESS_MODE=persistent requires stdin_json input")
    end_marker = os.environ.get("ALK_SUBPROCESS_END_MARKER", "")
    if "\n" in end_marker or "\r" in end_marker:
        raise RuntimeError("ALK_SUBPROCESS_END_MARKER must be one line")
    raw_frames = os.environ.get("ALK_SUBPROCESS_FRAMES", "").strip()
    frames = json.loads(raw_frames) if raw_frames else None
    if frames is not None and (
        not isinstance(frames, dict)
        or not isinstance(frames.get("completion"), dict)
        or not isinstance(frames.get("text"), list)
    ):
        raise RuntimeError("ALK_SUBPROCESS_FRAMES must declare completion and text rules")
    if not end_marker.strip() and frames is None:
        raise RuntimeError(
            "ALK_SUBPROCESS_MODE=persistent requires ALK_SUBPROCESS_END_MARKER or "
            "ALK_SUBPROCESS_FRAMES"
        )
    try:
        max_sessions = int(os.environ.get("ALK_SUBPROCESS_MAX_SESSIONS", "16"))
    except ValueError:
        max_sessions = 16
    return {
        "end_marker": end_marker.strip() or None,
        "frames": frames,
        "max_sessions": max(1, max_sessions),
    }


COMMAND = _command()
EXECUTABLE = COMMAND[0]
COMMAND_ARGS = COMMAND[1:]
INPUT_SPEC = _input_spec(COMMAND)
PERSISTENT = _persistent_spec()


_TRACING_BANNER = re.compile(
    r"^(?:\U0001F52D )?OpenTelemetry Tracing Details(?: \U0001F52D)?[ \t]*"
    r"(?:\n\|(?:  .*|[ \t]*$))+"
    r"(?:\n+`register` has set this TracerProvider.*\nTo disable this behavior.*)?\n?",
    re.MULTILINE,
)
_NPM_SCRIPT_BANNER_LINE = re.compile(r"^>\s+\S+")
_JSONRPC_ERROR_KEYS = frozenset({"jsonrpc", "id", "error"})
_JSONRPC_ERROR_FIELD_KEYS = frozenset({"code", "message", "data"})
_JSONRPC_NOTIFICATION_KEYS = frozenset({"jsonrpc", "method", "params"})


class JsonRpcErrorEnvelopeError(RuntimeError):
    """Raised when a command outputs only JSON-RPC 2.0 error envelope(s)."""

    def __init__(self, code: int, detail: str) -> None:
        self.code = code
        super().__init__(
            "submitted command returned a JSON-RPC 2.0 error envelope instead of a chat "
            f"response ({detail}); stdio JSON-RPC/ACP/MCP servers cannot be driven "
            "as plain-text command chat interfaces"
        )


def _jsonrpc_error_object_detail(obj: Any) -> tuple[int, str] | None:
    """Return ``(code, detail)`` when ``obj`` is a strict JSON-RPC 2.0 Section 5 error object."""
    if not isinstance(obj, dict) or obj.keys() != _JSONRPC_ERROR_KEYS:
        return None
    if obj["jsonrpc"] != "2.0":
        return None
    req_id = obj["id"]
    if req_id is not None and (
        isinstance(req_id, bool) or not isinstance(req_id, (str, int))
    ):
        return None
    error = obj["error"]
    if not isinstance(error, dict) or not (error.keys() <= _JSONRPC_ERROR_FIELD_KEYS):
        return None
    code = error.get("code")
    message = error.get("message")
    if isinstance(code, bool) or not isinstance(code, int) or not isinstance(message, str):
        return None
    detail = f"code={code}, message={message[:200]}"
    data = error.get("data")
    if isinstance(data, str) and data.strip():
        detail += f": {data.strip()[:200]}"
    return code, detail


def _is_jsonrpc_notification(obj: Any) -> bool:
    """Return True when ``obj`` is a strict JSON-RPC 2.0 Section 4.1 notification."""
    return (
        isinstance(obj, dict)
        and obj.get("jsonrpc") == "2.0"
        and isinstance(obj.get("method"), str)
        and bool(obj["method"])
        and obj.keys() <= _JSONRPC_NOTIFICATION_KEYS
    )


def _jsonrpc_error_value_detail(
    parsed: Any,
) -> tuple[bool, tuple[int, str] | None]:
    """Return ``(valid_frame, first_error)`` for a parsed JSON-RPC frame or batch."""
    single = _jsonrpc_error_object_detail(parsed)
    if single is not None:
        return True, single
    if _is_jsonrpc_notification(parsed):
        return True, None
    if isinstance(parsed, list) and parsed:
        first_detail: tuple[int, str] | None = None
        for elem in parsed:
            elem_detail = _jsonrpc_error_object_detail(elem)
            if elem_detail is not None:
                if first_detail is None:
                    first_detail = elem_detail
                continue
            if not _is_jsonrpc_notification(elem):
                return False, None
        return True, first_detail
    return False, None


def _jsonrpc_error_info(text: str) -> tuple[int, str] | None:
    """Return ``(code, detail)`` when the entire reply consists strictly of JSON-RPC 2.0 error
    envelope object(s) (optionally preceded by npm/yarn/pnpm ``> pkg@ver start`` script banner
    lines or accompanied by JSON-RPC notifications, across a single object, batch array, or
    NDJSON lines)."""
    cleaned = _ANSI.sub("", text).strip()
    if not cleaned or len(cleaned) > 100_000:
        return None
    lines = cleaned.splitlines()
    start = 0
    while start < len(lines):
        stripped = lines[start].strip()
        if not stripped or _NPM_SCRIPT_BANNER_LINE.match(stripped):
            start += 1
            continue
        break
    payload = "\n".join(lines[start:]).strip()
    if not payload or not payload.startswith(("{", "[")):
        return None
    try:
        parsed = json.loads(payload)
    except ValueError:
        non_empty = [line.strip() for line in payload.splitlines() if line.strip()]
        if len(non_empty) < 2:
            return None
        first_detail: tuple[int, str] | None = None
        for line in non_empty:
            if not line.startswith(("{", "[")):
                return None
            try:
                item = json.loads(line)
            except ValueError:
                return None
            valid, line_detail = _jsonrpc_error_value_detail(item)
            if not valid:
                return None
            if first_detail is None and line_detail is not None:
                first_detail = line_detail
        return first_detail
    valid, detail = _jsonrpc_error_value_detail(parsed)
    return detail if valid else None


def _jsonrpc_error_detail(text: str) -> str | None:
    """Return a detail string when the entire reply consists strictly of JSON-RPC 2.0 error
    envelope object(s), matching ``chat_readiness._jsonrpc_error_detail``."""
    info = _jsonrpc_error_info(text)
    return info[1] if info is not None else None


def _response_text(stdout: str, stderr: str) -> str:
    cleaned = _ANSI.sub("", stdout).strip()
    if cleaned:
        reply = _TRACING_BANNER.sub("", cleaned).strip()
        if not reply:
            raise RuntimeError(
                "submitted command produced only an OpenTelemetry tracing startup banner and no chat response"
            )
        jsonrpc_error = _jsonrpc_error_info(reply)
        if jsonrpc_error is not None:
            code, detail = jsonrpc_error
            raise JsonRpcErrorEnvelopeError(code, detail)
        return reply[-20_000:]
    detail = _ANSI.sub("", stderr).strip()
    if detail:
        raise RuntimeError(f"submitted command produced no stdout: {detail[-2000:]}")
    raise RuntimeError("submitted command produced no response")


def _failure_output(output: str, *, limit: int) -> str:
    # Keep whole lines so the HTTP boundary can redact complete credential values.
    remaining = limit
    tail = []
    for line in reversed(_ANSI.sub("", output).splitlines(keepends=True)):
        if len(line) > limit:
            line = "[overlong output line omitted]\n"
        if len(line) > remaining:
            break
        tail.append(line)
        remaining -= len(line)
    return "".join(reversed(tail))


def _decode_stream(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _format_streams(stdout: bytes | str | None, stderr: bytes | str | None) -> str:
    streams = [
        (name, output)
        for name, output in (
            ("stdout", _decode_stream(stdout)),
            ("stderr", _decode_stream(stderr)),
        )
        if output
    ]
    if not streams:
        return "no stdout or stderr"
    return "\n".join(
        f"{name}: {_failure_output(output, limit=2000 // len(streams))}"
        for name, output in streams
    )


def _expand_command(
    command: list[str],
    utterance: str,
    environment: dict[str, str] | None = None,
) -> tuple[list[str], bool]:
    substituted = False
    expanded: list[str] = []
    env_map = environment if environment is not None else os.environ
    for token in command:
        value = token
        if _ARGV_MESSAGE_PLACEHOLDER.search(value):
            substituted = True
            value = _ARGV_MESSAGE_PLACEHOLDER.sub(lambda _match: utterance, value)
        if "$" in value:
            value = _ARGV_ENV_PLACEHOLDER.sub(
                lambda m: env_map.get(m.group(1) or m.group(2), m.group(0)),
                value,
            )
        expanded.append(value)
    return expanded, substituted


def _kill_process_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _invoke(
    payload: dict[str, Any], *, timeout: float | None = None
) -> dict[str, Any]:
    messages = payload.get("messages")
    messages = messages if isinstance(messages, list) else []
    new_message = payload.get("new_message")
    new_message = new_message if isinstance(new_message, dict) else {}
    utterance = str(new_message.get("content") or "")
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    environment = {
        **os.environ,
        "ALK_AGENT_INPUT_JSON": encoded,
        "ALK_USER_MESSAGE": utterance,
        "ALK_MESSAGES_JSON": json.dumps(
            messages, separators=(",", ":"), ensure_ascii=False
        ),
    }
    bin_dir = os.path.dirname(sys.executable)
    if bin_dir:
        existing_path = environment.get("PATH", "")
        environment["PATH"] = (
            f"{bin_dir}{os.pathsep}{existing_path}" if existing_path else bin_dir
        )
    effective_timeout = (
        timeout
        if timeout is not None and math.isfinite(timeout) and timeout > 0
        else _subprocess_timeout_seconds()
    )
    mode = INPUT_SPEC["mode"]
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if mode is InputMode.TEMP_FILE:
            temp_dir = tempfile.TemporaryDirectory(prefix="alk-input-")
            os.chmod(temp_dir.name, 0o700)
            input_path = Path(temp_dir.name) / INPUT_SPEC["filename"]
            input_path.write_text(utterance, encoding="utf-8")
            os.chmod(input_path, 0o600)
            insert_index = INPUT_SPEC["arg_index"] - 1
            static_args = [
                _ARGV_ENV_PLACEHOLDER.sub(
                    lambda m: environment.get(m.group(1) or m.group(2), m.group(0)),
                    token,
                )
                if "$" in token
                else token
                for token in COMMAND_ARGS
            ]
            command_args = [
                *static_args[:insert_index],
                str(input_path),
                *static_args[insert_index:],
            ]
            argv = [EXECUTABLE, *command_args]
            stdin_data = ""
        elif mode is InputMode.ARGV:
            insert_index = INPUT_SPEC["arg_index"] - 1
            static_args = [
                _ARGV_ENV_PLACEHOLDER.sub(
                    lambda m: environment.get(m.group(1) or m.group(2), m.group(0)),
                    token,
                )
                if "$" in token
                else token
                for token in COMMAND_ARGS
            ]
            command_args = [
                *static_args[:insert_index],
                utterance,
                *static_args[insert_index:],
            ]
            argv = [EXECUTABLE, *command_args]
            stdin_data = ""
        elif mode is InputMode.STDIN_TEXT:
            argv, _ = _expand_command(COMMAND, utterance, environment)
            stdin_data = (
                utterance
                if (not utterance or utterance.endswith("\n"))
                else utterance + "\n"
            )
        else:
            argv, _ = _expand_command(COMMAND, utterance, environment)
            stdin_mode = os.environ.get("ALK_SUBPROCESS_STDIN_MODE", "").strip().lower()
            stdin_data = (utterance + "\n") if stdin_mode == "plain" else (encoded + "\n")

        proc = subprocess.Popen(  # noqa: S603 - argv is sealed in the bundle manifest
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(input=stdin_data, timeout=effective_timeout)
        except subprocess.TimeoutExpired as exc:
            _kill_process_group(proc.pid, signal.SIGTERM)
            try:
                rem_out, rem_err = proc.communicate(timeout=1.0)
            except subprocess.TimeoutExpired:
                _kill_process_group(proc.pid, signal.SIGKILL)
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    rem_out, rem_err = proc.communicate(timeout=2.0)
                except subprocess.TimeoutExpired:
                    rem_out, rem_err = "", ""
            out_text = _decode_stream(exc.stdout) + _decode_stream(rem_out)
            err_text = _decode_stream(exc.stderr) + _decode_stream(rem_err)
            detail = _format_streams(out_text, err_text)
            raise RuntimeError(
                f"submitted command timed out after {effective_timeout:.0f}s: {detail}"
            ) from exc
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
    if proc.returncode:
        detail = _format_streams(stdout, stderr)
        raise RuntimeError(f"submitted command exited {proc.returncode}: {detail}")
    return {"content": _response_text(stdout, stderr)}


# --- persistent mode: one process per conversation -------------------------------------------
#
# The limits and frame rules below mirror ``fi.simulate.agent.wrappers.http_stream`` (this file runs
# on its own inside the sandbox, so it cannot import it); ``test_process_transport`` holds the two
# to the same results.

MAX_LINE_BYTES = 1024 * 1024  # one stdout line, like one SSE event
MAX_REPLY_BYTES = 16 * 1024 * 1024  # one turn's reply, like one SSE response
MAX_REPLY_FRAMES = 32_768  # frames in one turn's reply, like SSE events
MAX_QUEUED_BYTES = 16 * 1024 * 1024  # stdout held between reads; the process waits beyond it
MAX_QUEUED_LINES = 32_768

_MISSING = object()
_EOF = object()
_OVERLONG = object()
_REPLY_KEYS = ("content", "message", "text", "reply", "output", "response")
_ENDED_LIMIT = 256


class FrameError(RuntimeError):
    """A stdout frame broke the declared frame rules (same cases as ``SSEProtocolError``)."""


def _select(value: Any, path: str) -> Any:
    current = value
    for segment in [part for part in path.removeprefix("$").strip(".").split(".") if part]:
        if isinstance(current, dict) and segment in current:
            current = current[segment]
        elif isinstance(current, list):
            try:
                current = current[int(segment)]
            except (ValueError, IndexError):
                return _MISSING
        else:
            return _MISSING
    return current


def _matches(envelope: dict[str, Any], rule: Any) -> bool:
    if not isinstance(rule, dict):
        return False
    actual = _select(envelope, str(rule.get("path") or ""))
    return actual is not _MISSING and any(
        type(actual) is type(expected) and actual == expected
        for expected in rule.get("values") or []
    )


class _FrameReducer:
    """Assemble one turn's reply from JSON frames, with ``SSEReducer``'s rules.

    A failure frame raises; a frame that matches more than one text rule, or whose text is not a
    string, raises; ``message_id_path`` starts a new line when a delta's message changes.
    """

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.text = ""
        self.frames = 0
        self._message_ids: dict[int, Any] = {}

    def accept(self, value: Any) -> str | None:
        """Take one decoded frame; the reply text once the completion rule matches, else None."""
        self.frames += 1
        if self.frames > MAX_REPLY_FRAMES:
            raise FrameError(f"reply exceeds {MAX_REPLY_FRAMES} frames")
        envelope = {"event": "message", "data": value, "id": None}
        if _matches(envelope, self.spec.get("failure")):
            message = _select(envelope, "data.message")
            raise FrameError(
                message if isinstance(message, str) and message else "agent declared failure"
            )
        matched: list[tuple[int, dict[str, Any], str]] = []
        for index, rule in enumerate(self.spec.get("text") or []):
            if not isinstance(rule, dict):
                continue
            if rule.get("when") is not None and not _matches(envelope, rule["when"]):
                continue
            piece = _select(envelope, str(rule.get("path") or ""))
            if piece is _MISSING or piece is None:
                continue
            if not isinstance(piece, str):
                raise FrameError("frame text value must be a string")
            matched.append((index, rule, piece))
        if len(matched) > 1:
            raise FrameError("frame matched multiple text rules")
        if matched:
            index, rule, piece = matched[0]
            if rule.get("message_id_path"):
                message_id = _select(envelope, str(rule["message_id_path"]))
                prior = self._message_ids.get(index, _MISSING)
                if (
                    prior is not _MISSING
                    and message_id is not _MISSING
                    and message_id != prior
                    and self.text
                ):
                    self.text += "\n"
                if message_id is not _MISSING:
                    self._message_ids[index] = message_id
            self.text = self.text + piece if rule.get("mode") == "delta" else piece
        if _matches(envelope, self.spec.get("completion")):
            return self.text
        return None


def _line_value(line: str) -> Any:
    stripped = line.strip()
    if stripped.startswith(("{", "[")):
        try:
            return json.loads(stripped)
        except ValueError:
            return stripped
    return stripped


def _line_text(value: Any) -> str:
    if isinstance(value, dict):
        for key in _REPLY_KEYS:
            if isinstance(value.get(key), str):
                return value[key]
        return json.dumps(value, ensure_ascii=False)
    return value if isinstance(value, str) else json.dumps(value)


class _Lines:
    """The process's stdout lines, bounded in count and bytes; a full buffer makes the reader wait."""

    def __init__(self) -> None:
        self._items: collections.deque[tuple[Any, int]] = collections.deque()
        self._bytes = 0
        self._closed = False
        self._ready = threading.Condition()

    def put(self, item: Any, size: int = 0) -> None:
        with self._ready:
            while not self._closed and self._items and (
                self._bytes + size > MAX_QUEUED_BYTES or len(self._items) >= MAX_QUEUED_LINES
            ):
                self._ready.wait()
            if self._closed:
                return
            self._items.append((item, size))
            self._bytes += size
            self._ready.notify_all()

    def close(self) -> None:
        """Release a reader waiting for room; lines after this are dropped."""
        with self._ready:
            self._closed = True
            self._items.clear()
            self._bytes = 0
            self._ready.notify_all()

    def get(self, timeout: float) -> Any:
        with self._ready:
            if not self._ready.wait_for(
                lambda: bool(self._items) or self._closed, timeout=max(0.0, timeout)
            ):
                raise queue.Empty
            if not self._items:
                return _EOF
            item, size = self._items.popleft()
            self._bytes -= size
            self._ready.notify_all()
            return item

    def drain(self) -> int:
        """Drop every line waiting now, without blocking; how many were dropped.

        The end of output is kept, so a process that exited is still reported.
        """
        with self._ready:
            ended = any(item is _EOF for item, _ in self._items)
            dropped = sum(1 for item, _ in self._items if item is not _EOF)
            self._items.clear()
            self._bytes = 0
            if ended:
                self._items.append((_EOF, 0))
            self._ready.notify_all()
            return dropped


class _Session:
    def __init__(self, restarted_after: str | None = None) -> None:
        self.lock = threading.Lock()
        self.lines = _Lines()
        self.stderr: collections.deque[str] = collections.deque(maxlen=50)
        self.used = time.monotonic()
        self.busy = 0
        self.turns = 0
        self.restarted_after = restarted_after
        environment = {**os.environ, "PYTHONUNBUFFERED": "1"}
        bin_dir = os.path.dirname(sys.executable)
        if bin_dir:
            existing_path = environment.get("PATH", "")
            environment["PATH"] = (
                f"{bin_dir}{os.pathsep}{existing_path}" if existing_path else bin_dir
            )
        argv, _ = _expand_command(COMMAND, "", environment)
        self.process = subprocess.Popen(  # noqa: S603 - argv is sealed in the bundle manifest
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            start_new_session=True,
        )
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self) -> None:
        stream = self.process.stdout
        try:
            while True:
                raw = stream.readline(MAX_LINE_BYTES + 1)
                if not raw:
                    break
                if len(raw) > MAX_LINE_BYTES and not raw.endswith(b"\n"):
                    # Skip the rest of the line: one over-long line is one failed reply, never
                    # two replies.
                    while raw and not raw.endswith(b"\n"):
                        raw = stream.readline(MAX_LINE_BYTES)
                    self.lines.put(_OVERLONG)
                    continue
                text = _ANSI.sub("", raw.decode("utf-8", errors="replace")).rstrip("\r\n")
                self.lines.put(text, len(raw))
        except (OSError, ValueError):
            pass
        self.lines.put(_EOF)

    def _pump_stderr(self) -> None:
        try:
            for raw in iter(lambda: self.process.stderr.readline(MAX_LINE_BYTES), b""):
                self.stderr.append(raw.decode("utf-8", errors="replace").rstrip())
        except (OSError, ValueError):
            pass

    @property
    def alive(self) -> bool:
        return self.process.poll() is None

    def _exited(self, when: str) -> RuntimeError:
        try:
            code = self.process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            code = None
        detail = _failure_output("\n".join(self.stderr), limit=2000)
        status = f"exited {code}" if code is not None else "closed its output"
        return RuntimeError(
            f"persistent command {status} {when}" + (f": {detail}" if detail else "")
        )

    def exchange(self, encoded: str, timeout: float) -> tuple[str, dict[str, Any]]:
        """Write one turn and read its reply; the reply and this turn's trace."""
        self.used = time.monotonic()
        first = self.turns == 0
        self.turns += 1
        trace: dict[str, Any] = {
            "process_started": first,
            "process_pid": self.process.pid,
            "stale_lines_dropped": self.lines.drain(),
        }
        if first and self.restarted_after:
            trace["restarted_after"] = self.restarted_after
        try:
            self.process.stdin.write(encoded.encode("utf-8") + b"\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise self._exited("before it read the turn") from exc
        deadline = time.monotonic() + timeout
        frames = PERSISTENT["frames"]
        end_marker = PERSISTENT["end_marker"]
        reducer = _FrameReducer(frames) if frames is not None else None
        texts: list[str] = []
        received = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"persistent command did not finish its reply within {timeout:.0f}s"
                )
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if line is _EOF:
                self.lines.put(_EOF)
                raise self._exited("before its reply completed")
            if line is _OVERLONG:
                raise FrameError(f"stdout line exceeds {MAX_LINE_BYTES} bytes")
            received += len(line)
            if received > MAX_REPLY_BYTES:
                raise FrameError(f"reply exceeds {MAX_REPLY_BYTES} bytes")
            if end_marker is not None and line.strip() == end_marker:
                if reducer is not None:
                    trace["reply_frames"] = reducer.frames
                    return reducer.text, trace
                trace["reply_lines"] = len(texts)
                return "\n".join(texts), trace
            if not line.strip():
                continue
            value = _line_value(line)
            if reducer is None:
                texts.append(_line_text(value))
                continue
            done = reducer.accept(value)
            if done is not None:
                trace["reply_frames"] = reducer.frames
                return done, trace

    def close(self) -> None:
        self.lines.close()
        if self.process.poll() is None:
            _kill_process_group(self.process.pid, signal.SIGTERM)
            try:
                self.process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        _kill_process_group(self.process.pid, signal.SIGKILL)
        try:
            self.process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


_SESSIONS: dict[str, _Session] = {}
# Why a conversation's last process ended early, so its next process says it is a restart.
_ENDED: collections.OrderedDict[str, str] = collections.OrderedDict()
_SESSIONS_LOCK = threading.Lock()


def _ended(thread_id: str, reason: str) -> None:
    with _SESSIONS_LOCK:
        _ENDED[thread_id] = reason
        _ENDED.move_to_end(thread_id)
        while len(_ENDED) > _ENDED_LIMIT:
            _ENDED.popitem(last=False)


def _session(thread_id: str) -> _Session:
    """The conversation's live session, marked busy; the caller must ``_release`` it."""
    evicted: list[_Session] = []
    try:
        with _SESSIONS_LOCK:
            current = _SESSIONS.get(thread_id)
            if current is not None and current.alive:
                current.busy += 1
                return current
            restarted_after = _ENDED.pop(thread_id, None)
            if current is not None:
                _SESSIONS.pop(thread_id, None)
                evicted.append(current)
                restarted_after = restarted_after or "process_exited"
            # Evict the least recently used idle conversations; one mid-turn is never picked.
            idle = sorted(
                (key for key, value in _SESSIONS.items() if value.busy == 0),
                key=lambda key: _SESSIONS[key].used,
            )
            while len(_SESSIONS) >= PERSISTENT["max_sessions"] and idle:
                evicted.append(_SESSIONS.pop(idle.pop(0)))
            created = _Session(restarted_after)
            created.busy = 1
            _SESSIONS[thread_id] = created
            return created
    finally:
        # Stopping a process can take seconds: never while holding the sessions lock.
        for session in evicted:
            session.close()


def _release(session: _Session) -> None:
    with _SESSIONS_LOCK:
        session.busy -= 1


def close_session(thread_id: str, session: _Session | None = None) -> bool:
    """Stop the conversation's process (only ``session``'s, when given)."""
    with _SESSIONS_LOCK:
        current = _SESSIONS.get(thread_id)
        if current is None or (session is not None and current is not session):
            return False
        _SESSIONS.pop(thread_id)
    current.close()
    return True


def _invoke_persistent(payload: dict[str, Any], *, timeout: float | None) -> dict[str, Any]:
    thread_id = str(payload.get("thread_id") or payload.get("execution_id") or "default")
    effective_timeout = (
        timeout
        if timeout is not None and math.isfinite(timeout) and timeout > 0
        else _subprocess_timeout_seconds()
    )
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    session = _session(thread_id)
    try:
        with session.lock:
            try:
                content, trace = session.exchange(encoded, effective_timeout)
            except TimeoutError:
                # A late reply must never reach the next turn: stop this process, and the
                # conversation's next turn starts a fresh one that says so.
                _ended(thread_id, "timeout")
                close_session(thread_id, session)
                raise
            except Exception:
                if not session.alive:
                    _ended(thread_id, "process_exited")
                    close_session(thread_id, session)
                raise
    finally:
        _release(session)
    return {
        "content": content,
        "metadata": {"persistent_process": trace},
        "events": [
            {"type": "external_agent", "name": "persistent_process_turn", "payload": trace}
        ],
    }


class Handler(BaseHTTPRequestHandler):
    def _respond(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self._respond(200, {"status": "ok"})
        else:
            self._respond(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/close" and PERSISTENT is not None:
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                thread_id = str((body or {}).get("thread_id") or "")
            except (ValueError, AttributeError):
                thread_id = ""
            self._respond(200, {"closed": bool(thread_id) and close_session(thread_id)})
            return
        if self.path.rstrip("/") != "/invoke":
            self._respond(404, {"error": "not_found"})
            return
        started = time.monotonic()
        status = 500
        error_type = "none"
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise TypeError("request body must be a JSON object")
            turn_timeout = _resolve_turn_timeout(self.headers.get(TURN_TIMEOUT_HEADER))
            invoke = _invoke if PERSISTENT is None else _invoke_persistent
            self._respond(200, invoke(payload, timeout=turn_timeout))
            status = 200
        except Exception as exc:  # noqa: BLE001 - target failures cross the HTTP seam
            error_type = type(exc).__name__
            self._respond(500, {"error": f"{type(exc).__name__}: {exc}", "content": ""})
        finally:
            elapsed_ms = round((time.monotonic() - started) * 1000)
            print(
                "subprocess_http_request "
                f"status={status} elapsed_ms={elapsed_ms} error_type={error_type}",
                file=sys.stderr,
                flush=True,
            )

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
