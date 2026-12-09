"""HTTP bridge for submitted one-shot conversational commands.

This is the lowest-common-denominator runtime boundary for a repository that ships a runnable
command but no server or importable ``agent_callback``.  The submitted command remains the code
under test.  Each turn is supplied via ``ALK_SUBPROCESS_INPUT`` (JSON stdin by default, raw text
stdin, a literal argv slot, or a private per-turn temp file path) alongside explicit environment
variables, and its stdout is returned as the assistant response.

Repositories can opt into the richer callback or HTTP contracts without using this adapter.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class InputMode(str, Enum):
    STDIN_JSON = "stdin_json"
    STDIN_TEXT = "stdin_text"
    ARGV = "argv"
    TEMP_FILE = "temp_file"


_VALID_MODES = frozenset(member.value for member in InputMode)


def _command() -> list[str]:
    value = json.loads(os.environ["ALK_SUBPROCESS_COMMAND"])
    if not isinstance(value, list) or not value or not all(
        isinstance(item, str) and item and "\x00" not in item for item in value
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


def _response_text(stdout: str, stderr: str) -> str:
    cleaned = _ANSI.sub("", stdout).strip()
    if cleaned:
        return cleaned[-20_000:]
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


def _invoke(payload: dict[str, Any]) -> dict[str, Any]:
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
        "ALK_MESSAGES_JSON": json.dumps(messages, separators=(",", ":"), ensure_ascii=False),
    }
    timeout = float(os.environ.get("ALK_SUBPROCESS_TIMEOUT_SECONDS", "110"))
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
            command_args = [
                *COMMAND_ARGS[:insert_index],
                str(input_path),
                *COMMAND_ARGS[insert_index:],
            ]
            stdin_payload = ""
        elif mode is InputMode.ARGV:
            insert_index = INPUT_SPEC["arg_index"] - 1
            command_args = [
                *COMMAND_ARGS[:insert_index],
                utterance,
                *COMMAND_ARGS[insert_index:],
            ]
            stdin_payload = ""
        elif mode is InputMode.STDIN_TEXT:
            command_args = COMMAND_ARGS
            stdin_payload = utterance
        else:
            command_args = COMMAND_ARGS
            stdin_payload = encoded

        completed = subprocess.run(  # noqa: S603 - executable is sealed in ALK_SUBPROCESS_COMMAND
            [EXECUTABLE, *command_args],
            input=stdin_payload,
            text=True,
            capture_output=True,
            env=environment,
            timeout=timeout,
            check=False,
            shell=False,
        )
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()
    if completed.returncode:
        streams = [
            (name, output)
            for name, output in (("stdout", completed.stdout), ("stderr", completed.stderr))
            if output
        ]
        detail = "\n".join(
            f"{name}: {_failure_output(output, limit=2000 // len(streams))}"
            for name, output in streams
        ) or "no stdout or stderr"
        raise RuntimeError(
            f"submitted command exited {completed.returncode}: {detail}"
        )
    return {"content": _response_text(completed.stdout, completed.stderr)}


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
            self._respond(200, _invoke(payload))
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
