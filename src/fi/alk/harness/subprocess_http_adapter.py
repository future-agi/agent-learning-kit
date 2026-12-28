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
    r"\{\{user_message\}\}|\{\{new_message_content\}\}|\{user_message\}|\{ALK_USER_MESSAGE\}|\$\{ALK_USER_MESSAGE\}|\$ALK_USER_MESSAGE(?![A-Za-z0-9_])"
)
_ARGV_MEDIA_PLACEHOLDER = re.compile(
    r"\{\{ALK_MEDIA_PATH\}\}|\{ALK_MEDIA_PATH\}|\{\{media_path\}\}|\{media_path\}|\$\{ALK_MEDIA_PATH\}|\$ALK_MEDIA_PATH(?![A-Za-z0-9_])"
)
_ARGV_ENV_PLACEHOLDER = re.compile(
    r"\$\{(?P<env_braced>[A-Z][A-Z0-9_]*)\}|\$(?P<env_bare>[A-Z][A-Z0-9_]*)(?![A-Za-z0-9_])"
)
_ARGV_TOKEN_PLACEHOLDER = re.compile(
    f"(?P<msg>{_ARGV_MESSAGE_PLACEHOLDER.pattern})"
    f"|(?P<media>{_ARGV_MEDIA_PLACEHOLDER.pattern})"
    f"|(?P<env>{_ARGV_ENV_PLACEHOLDER.pattern})"
)
_STATIC_TOKEN_PLACEHOLDER = re.compile(
    f"(?P<media>{_ARGV_MEDIA_PLACEHOLDER.pattern})"
    f"|(?P<env>{_ARGV_ENV_PLACEHOLDER.pattern})"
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


def _extract_utterance(new_message: dict[str, Any], messages: list[Any]) -> str:
    def _text_from_content(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts: list[str] = []
            for item in value:
                if isinstance(item, str):
                    if item:
                        parts.append(item)
                elif isinstance(item, dict):
                    if isinstance(item.get("text"), str) and item["text"]:
                        parts.append(item["text"])
                    elif isinstance(item.get("content"), str) and item["content"]:
                        parts.append(item["content"])
            return "\n".join(parts)
        return str(value)

    utterance = _text_from_content(new_message.get("content"))
    if utterance:
        return utterance
    for item in reversed(messages):
        if (
            isinstance(item, dict)
            and str(item.get("role") or "").lower() == "user"
            and item.get("content") is not None
        ):
            utterance = _text_from_content(item.get("content"))
            if utterance:
                return utterance
    return ""


def _has_private_segment(parts: tuple[str, ...]) -> bool:
    """Return True if ``parts`` contains a ``private`` directory outside macOS ``/private/{var,tmp}``."""
    start = (
        3
        if sys.platform == "darwin"
        and len(parts) >= 3
        and parts[0] == "/"
        and parts[1].lower() == "private"
        and parts[2].lower() in ("var", "tmp")
        else 0
    )
    return any(part.lower() == "private" for part in parts[start:])


def _allowed_media_roots() -> tuple[Path, ...]:
    raw = os.environ.get("ALK_MEDIA_ALLOWED_ROOT") or os.environ.get("ALK_INPUTS_ROOT") or ""
    roots: list[Path] = []
    for chunk in raw.split(os.pathsep):
        cleaned = chunk.strip()
        if cleaned:
            roots.append(Path(cleaned).resolve())
    return tuple(roots)


def _validate_media_path(raw_path: str) -> str:
    """Enforce media_path containment (reject traversal, symlinks, private/, and out-of-root paths)."""
    cleaned = raw_path.strip()
    if not cleaned:
        return ""
    if "\x00" in cleaned:
        raise ValueError(f"unsafe media_path containing NUL byte: {raw_path!r}")
    raw_segments = [seg for seg in re.split(r"[/\\]+", cleaned) if seg]
    if ".." in raw_segments:
        raise ValueError(f"unsafe media_path traversal rejected: {raw_path!r}")
    p = Path(cleaned)
    if ".." in p.parts or _has_private_segment(p.parts):
        raise ValueError(f"unsafe media_path rejected: {raw_path!r}")
    if p.is_symlink():
        raise ValueError(f"unsafe media_path symlink rejected: {raw_path!r}")
    resolved = p.resolve()
    if _has_private_segment(resolved.parts):
        raise ValueError(f"unsafe media_path under private/ rejected: {raw_path!r}")
    allowed_roots = _allowed_media_roots()
    if allowed_roots and not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ValueError(f"unsafe media_path outside allowed input root: {raw_path!r}")
    return cleaned


def _media_input_accepts_pdf(payload: dict[str, Any]) -> bool:
    """Return True iff explicit ``media_input`` config declares PDF acceptance (F10)."""
    sources: list[Any] = []
    env_json = (os.environ.get("ALK_MEDIA_INPUT_JSON") or "").strip()
    if env_json:
        try:
            sources.append(json.loads(env_json))
        except ValueError:
            pass
    metadata = payload.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("media_input"), dict):
        sources.append(metadata["media_input"])
    for src in sources:
        if not isinstance(src, dict):
            continue
        if src.get("accepts_pdf") is True:
            return True
        vals = src.get("accepted_mimes")
        if isinstance(vals, (list, tuple, set)):
            lowered = {str(v).strip().lower() for v in vals}
            if "application/pdf" in lowered or "pdf" in lowered:
                return True
    return False


def _extract_media(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]], list[str], str]:
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return "", [], [], ""
    raw_media = metadata.get("media")
    if isinstance(raw_media, dict):
        raw_entries = [dict(raw_media)]
    elif isinstance(raw_media, (list, tuple)):
        raw_entries = [dict(item) for item in raw_media if isinstance(item, dict)]
    else:
        raw_entries = []
    entries: list[dict[str, Any]] = []
    media_paths: list[str] = []
    seen: set[str] = set()
    for entry in raw_entries:
        path = entry.get("path")
        if isinstance(path, str) and path.strip():
            norm = _validate_media_path(path)
            entry = {**entry, "path": norm}
            if norm not in seen:
                seen.add(norm)
                media_paths.append(norm)
        entries.append(entry)
    raw_paths = metadata.get("media_paths")
    if isinstance(raw_paths, (list, tuple)):
        for rp in raw_paths:
            if isinstance(rp, str) and rp.strip():
                norm = _validate_media_path(rp)
                if norm not in seen:
                    seen.add(norm)
                    media_paths.append(norm)
    raw_pdf = metadata.get("media_pdf_path")
    pdf_path = (
        _validate_media_path(raw_pdf)
        if isinstance(raw_pdf, str) and raw_pdf.strip()
        else ""
    )
    first_path = media_paths[0] if media_paths else ""
    effective_path = (
        pdf_path if (pdf_path and _media_input_accepts_pdf(payload)) else first_path
    )
    return effective_path, entries, media_paths, pdf_path


def _expand_static_token(
    token: str,
    media_path: str,
    environment: dict[str, str],
) -> str:
    if "$" not in token and "{" not in token:
        return token

    def _replace(match: re.Match[str]) -> str:
        if match.group("media") is not None:
            return media_path
        env_name = match.group("env_braced") or match.group("env_bare")
        if env_name is not None:
            return environment.get(env_name, match.group(0))
        return match.group(0)

    return _STATIC_TOKEN_PLACEHOLDER.sub(_replace, token)


def _expand_command(
    command: list[str],
    utterance: str,
    environment: dict[str, str] | None = None,
    *,
    media_path: str | None = None,
) -> tuple[list[str], bool]:
    substituted = False
    expanded: list[str] = []
    env_map = environment if environment is not None else os.environ
    resolved_media = (
        media_path if media_path is not None else env_map.get("ALK_MEDIA_PATH", "")
    )
    for token in command:
        if "$" not in token and "{" not in token:
            expanded.append(token)
            continue

        def _replace(match: re.Match[str]) -> str:
            nonlocal substituted
            if match.group("msg") is not None:
                substituted = True
                return utterance
            if match.group("media") is not None:
                substituted = True
                return resolved_media
            env_name = match.group("env_braced") or match.group("env_bare")
            if env_name is not None:
                return env_map.get(env_name, match.group(0))
            return match.group(0)

        expanded.append(_ARGV_TOKEN_PLACEHOLDER.sub(_replace, token))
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
    utterance = _extract_utterance(new_message, messages)
    media_path, media_entries, media_paths, media_pdf_path = _extract_media(payload)
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    environment = {
        **os.environ,
        "ALK_AGENT_INPUT_JSON": encoded,
        "ALK_USER_MESSAGE": utterance,
        "ALK_MESSAGES_JSON": json.dumps(
            messages, separators=(",", ":"), ensure_ascii=False
        ),
        "ALK_MEDIA_PATH": media_path,
        "ALK_MEDIA_PATHS": json.dumps(
            media_paths, separators=(",", ":"), ensure_ascii=False
        ),
        "ALK_MEDIA_PDF_PATH": media_pdf_path,
        "ALK_MEDIA_JSON": json.dumps(
            media_entries, separators=(",", ":"), ensure_ascii=False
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
                _expand_static_token(token, media_path, environment)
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
                _expand_static_token(token, media_path, environment)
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
            argv, _ = _expand_command(
                COMMAND, utterance, environment, media_path=media_path
            )
            stdin_data = utterance
        else:
            argv, _ = _expand_command(
                COMMAND, utterance, environment, media_path=media_path
            )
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
