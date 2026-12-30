"""HTTP bridge for submitted one-shot conversational commands.

This is the lowest-common-denominator runtime boundary for a repository that ships a runnable
command but no server or importable ``agent_callback``.  The submitted command remains the code
under test.  Each turn is supplied via ``ALK_SUBPROCESS_INPUT`` (JSON stdin by default, raw text
stdin, a literal argv slot, or a private per-turn temp file path) alongside explicit environment
variables, and its stdout, without a tracing SDK's start-up banner, is returned as the assistant
response.

Repositories can opt into the richer callback or HTTP contracts without using this adapter.
"""

from __future__ import annotations

import json
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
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


COMMAND = _command()
EXECUTABLE = COMMAND[0]
COMMAND_ARGS = COMMAND[1:]
INPUT_SPEC = _input_spec(COMMAND)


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
            self._respond(200, _invoke(payload, timeout=turn_timeout))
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
