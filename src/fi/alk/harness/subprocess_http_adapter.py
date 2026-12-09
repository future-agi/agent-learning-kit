"""HTTP bridge for submitted one-shot conversational commands.

This is the lowest-common-denominator runtime boundary for a repository that ships a runnable
command but no server or importable ``agent_callback``.  The submitted command remains the code
under test.  Each turn is supplied both as JSON on stdin and through explicit environment
variables, and its stdout is returned as the assistant response.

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
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


COMMAND = _command()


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
    argv, _ = _expand_command(COMMAND, utterance, environment)
    stdin_mode = os.environ.get("ALK_SUBPROCESS_STDIN_MODE", "").strip().lower()
    stdin_data = (utterance + "\n") if stdin_mode == "plain" else (encoded + "\n")
    effective_timeout = (
        timeout
        if timeout is not None and math.isfinite(timeout) and timeout > 0
        else _subprocess_timeout_seconds()
    )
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
