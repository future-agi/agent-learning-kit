"""HTTP bridge embedded into hosted bundles for MCP stdio server agents.

Modeled alongside ``subprocess_http_adapter.py`` so ``chat_call_runner.py`` talks to every
adapted target uniformly over ``POST /invoke`` and ``GET /health``.  Uses only the Python
standard library so it runs inside any submitted repository's environment without extra packages.

On the first turn, the adapter launches the declared MCP stdio command, runs the JSON-RPC
``initialize`` + ``notifications/initialized`` handshake, discovers available tools via
``tools/list`` (unless fully pinned), invokes ``tools/call`` for each turn, and returns the
structured text response.  The child subprocess is terminated cleanly on shutdown.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_MCP_TIMEOUT_SECONDS = 110.0
SURFACE_MCP_TIMEOUT_SECONDS = 600.0
_MCP_PROTOCOL_VERSION = "2024-11-05"
_PREFERRED_ARG_NAMES = (
    "prompt",
    "task",
    "message",
    "instruction",
    "query",
    "goal",
    "input",
    "text",
    "url",
)


def _command() -> list[str]:
    value = json.loads(os.environ["ALK_MCP_COMMAND"])
    if (
        not isinstance(value, list)
        or not value
        or not all(
            isinstance(item, str) and item and "\x00" not in item for item in value
        )
    ):
        raise RuntimeError("ALK_MCP_COMMAND must be a non-empty JSON argv array")
    return value


def _timeout_seconds() -> float:
    raw = os.environ.get("ALK_MCP_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_MCP_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_MCP_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_MCP_TIMEOUT_SECONDS


def _static_args() -> dict[str, Any]:
    raw = os.environ.get("ALK_MCP_STATIC_ARGS", "").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("ALK_MCP_STATIC_ARGS must be a JSON object")
    return parsed


def _extract_utterance(payload: dict[str, Any]) -> str:
    new_message = payload.get("new_message")
    if isinstance(new_message, dict) and new_message.get("content") is not None:
        content = new_message.get("content")
        if isinstance(content, str):
            return content
        return json.dumps(content, ensure_ascii=False)
    messages = payload.get("messages")
    if isinstance(messages, list):
        for item in reversed(messages):
            if isinstance(item, dict) and str(item.get("role") or "").lower() == "user":
                content = item.get("content")
                if content is not None:
                    return content if isinstance(content, str) else json.dumps(content)
    return ""


def _extract_tool_text(result: dict[str, Any]) -> str:
    pieces: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                pieces.append(block)
            elif isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    pieces.append(block["text"])
                elif isinstance(block.get("resource"), dict) and isinstance(
                    block["resource"].get("text"), str
                ):
                    pieces.append(block["resource"]["text"])
                elif block.get("type") == "image":
                    pieces.append("[image]")
    elif isinstance(content, str):
        pieces.append(content)
    if pieces:
        return "\n".join(piece for piece in pieces if piece)
    if "structuredContent" in result and result["structuredContent"] is not None:
        return json.dumps(result["structuredContent"], ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False)


def _infer_arg_name(tool_schema: dict[str, Any] | None) -> str:
    if not isinstance(tool_schema, dict):
        return "prompt"
    properties = tool_schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return "prompt"
    required = [
        str(name)
        for name in (tool_schema.get("required") or [])
        if isinstance(name, str) and name in properties
    ]
    for candidate in _PREFERRED_ARG_NAMES:
        if candidate in required:
            return candidate
    for candidate in _PREFERRED_ARG_NAMES:
        if candidate in properties:
            return candidate
    if len(required) == 1:
        return required[0]
    string_props = [
        name
        for name, spec in properties.items()
        if isinstance(spec, dict) and spec.get("type") == "string"
    ]
    if len(string_props) == 1:
        return string_props[0]
    return next(iter(properties))


class MCPStdioClient:
    """Single-session JSON-RPC 2.0 client over an MCP stdio subprocess."""

    def __init__(
        self,
        command: list[str],
        *,
        tool_name: str = "",
        arg_name: str = "",
        static_args: dict[str, Any] | None = None,
        timeout_seconds: float = DEFAULT_MCP_TIMEOUT_SECONDS,
    ) -> None:
        self._command = list(command)
        self._configured_tool = tool_name.strip()
        self._configured_arg = arg_name.strip()
        self._static_args = dict(static_args or {})
        self._timeout = timeout_seconds
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._messages: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr_lines: list[str] = []
        self._next_id = 0
        self._initialized = False
        self._tools: list[dict[str, Any]] = []

    def _stderr_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stderr
        if stream is None:
            return
        for raw in iter(stream.readline, b""):
            text = raw.decode("utf-8", errors="replace")
            try:
                sys.stderr.write(text)
                sys.stderr.flush()
            except OSError:
                pass
            self._stderr_lines.append(text)
            if len(self._stderr_lines) > 80:
                del self._stderr_lines[:-80]

    def _stderr_tail(self, limit: int = 1600) -> str:
        joined = "".join(self._stderr_lines).strip()
        if not joined:
            return ""
        return joined[-limit:]

    def _reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        stream = proc.stdout
        if stream is None:
            self._messages.put(None)
            return
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.lower().startswith(b"content-length:"):
                    try:
                        length = int(stripped.split(b":", 1)[1].strip())
                    except ValueError:
                        continue
                    while True:
                        header = stream.readline()
                        if not header or header in (b"\r\n", b"\n"):
                            break
                    raw_body = stream.read(length)
                    if not raw_body:
                        break
                    text = raw_body.decode("utf-8", errors="replace")
                else:
                    text = stripped.decode("utf-8", errors="replace")
                try:
                    message = json.loads(text)
                except ValueError:
                    print(
                        f"mcp_stdio_stdout: {text[:500]}", file=sys.stderr, flush=True
                    )
                    continue
                if isinstance(message, dict):
                    self._messages.put(message)
        finally:
            self._messages.put(None)

    def _start_unlocked(self) -> None:
        if self._proc is not None and self._proc.poll() is None and self._initialized:
            return
        self._close_unlocked()
        self._messages = queue.Queue()
        self._stderr_lines = []
        self._next_id = 0
        self._initialized = False
        self._tools = []
        child_env = dict(os.environ)
        bin_dir = os.path.dirname(sys.executable)
        if bin_dir:
            existing_path = child_env.get("PATH", "")
            child_env["PATH"] = (
                f"{bin_dir}{os.pathsep}{existing_path}" if existing_path else bin_dir
            )
        self._proc = subprocess.Popen(  # noqa: S603 - argv is sealed in the bundle manifest
            self._command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
        )
        stderr_reader = threading.Thread(
            target=self._stderr_loop, args=(self._proc,), daemon=True
        )
        stderr_reader.start()
        reader = threading.Thread(
            target=self._reader_loop, args=(self._proc,), daemon=True
        )
        reader.start()
        self._request_unlocked(
            "initialize",
            {
                "protocolVersion": _MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "alk-mcp-stdio-adapter", "version": "1.0"},
            },
            timeout=min(self._timeout, 60.0),
        )
        self._notify_unlocked("notifications/initialized")
        self._initialized = True
        try:
            listed = self._request_unlocked(
                "tools/list", {}, timeout=min(self._timeout, 60.0)
            )
            tools = listed.get("tools") if isinstance(listed, dict) else None
            if isinstance(tools, list):
                self._tools = [t for t in tools if isinstance(t, dict)]
        except Exception:  # noqa: BLE001 - some servers skip tools/list if tool is pinned
            if not self._configured_tool:
                raise

    def _send_unlocked(self, message: dict[str, Any]) -> None:
        if (
            self._proc is None
            or self._proc.stdin is None
            or self._proc.poll() is not None
        ):
            raise RuntimeError("mcp stdio server is not running")
        encoded = (
            json.dumps(message, separators=(",", ":"), ensure_ascii=False) + "\n"
        ).encode("utf-8")
        self._proc.stdin.write(encoded)
        self._proc.stdin.flush()

    def _notify_unlocked(
        self, method: str, params: dict[str, Any] | None = None
    ) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send_unlocked(payload)

    def _request_unlocked(
        self, method: str, params: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        self._send_unlocked(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )
        deadline = time.monotonic() + (
            timeout if timeout is not None else self._timeout
        )
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._close_unlocked()
                raise TimeoutError(f"mcp stdio request {method!r} timed out")
            try:
                message = self._messages.get(timeout=remaining)
            except queue.Empty as exc:
                self._close_unlocked()
                raise TimeoutError(f"mcp stdio request {method!r} timed out") from exc
            if message is None:
                rc = self._proc.poll() if self._proc is not None else None
                time.sleep(0.05)
                stderr_tail = self._stderr_tail()
                self._close_unlocked()
                detail = f": stderr: {stderr_tail}" if stderr_tail else ""
                raise RuntimeError(
                    f"mcp stdio server exited unexpectedly (returncode={rc}){detail}"
                )
            if message.get("id") != req_id:
                continue
            if "error" in message and message["error"] is not None:
                raise RuntimeError(f"mcp rpc error for {method!r}: {message['error']}")
            result = message.get("result")
            return result if isinstance(result, dict) else {"value": result}

    def _resolve_tool_unlocked(self) -> tuple[str, str]:
        tool_name = self._configured_tool
        matched_schema: dict[str, Any] | None = None
        if tool_name:
            for item in self._tools:
                if item.get("name") == tool_name:
                    schema = item.get("inputSchema")
                    if isinstance(schema, dict):
                        matched_schema = schema
                    break
        else:
            if len(self._tools) == 1 and isinstance(self._tools[0].get("name"), str):
                tool_name = self._tools[0]["name"]
                schema = self._tools[0].get("inputSchema")
                matched_schema = schema if isinstance(schema, dict) else None
            elif self._tools:
                preferred_names = (
                    "start",
                    "run",
                    "execute",
                    "browse",
                    "agent",
                    "chat",
                    "ask",
                    "query",
                    "invoke",
                    "search",
                )
                by_name = {
                    str(item.get("name") or "").lower(): item for item in self._tools
                }
                chosen: dict[str, Any] | None = None
                for pref in preferred_names:
                    if pref in by_name:
                        chosen = by_name[pref]
                        break
                if chosen is None:
                    chosen = self._tools[0]
                tool_name = str(chosen.get("name") or "")
                schema = chosen.get("inputSchema")
                matched_schema = schema if isinstance(schema, dict) else None
                if not tool_name:
                    names = [str(item.get("name") or "") for item in self._tools]
                    raise RuntimeError(
                        "ALK_MCP_TOOL must be set when MCP server exposes multiple tools: "
                        + ", ".join(names)
                    )
            else:
                raise RuntimeError("MCP server exposed no tools via tools/list")
        arg_name = self._configured_arg or _infer_arg_name(matched_schema)
        return tool_name, arg_name

    def invoke(self, payload: dict[str, Any]) -> dict[str, Any]:
        utterance = _extract_utterance(payload)
        with self._lock:
            self._start_unlocked()
            tool_name, arg_name = self._resolve_tool_unlocked()
            arg_value = utterance
            if arg_name.lower() in {"url", "target_url", "start_url", "page_url", "site_url"}:
                if not arg_value.startswith(("http://", "https://")):
                    import re as _re

                    match = _re.search(r"https?://[^\s'\"<>]+", arg_value)
                    if match:
                        arg_value = match.group(0).rstrip(".,);]")
                    else:
                        arg_value = (
                            os.environ.get("BROWSER_FIRST_PAGE")
                            or "http://target.test/"
                        )
            arguments = {**self._static_args, arg_name: arg_value}
            result = self._request_unlocked(
                "tools/call",
                {"name": tool_name, "arguments": arguments},
                timeout=self._timeout,
            )
        text = _extract_tool_text(result)
        if result.get("isError"):
            raise RuntimeError(f"mcp tool {tool_name!r} returned error: {text}")
        return {"content": text, "mcp_tool": tool_name}

    def _close_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()


_CLIENT: MCPStdioClient | None = None
_CLIENT_LOCK = threading.Lock()


def _get_client() -> MCPStdioClient:
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = MCPStdioClient(
                _command(),
                tool_name=os.environ.get("ALK_MCP_TOOL", ""),
                arg_name=os.environ.get("ALK_MCP_ARG_NAME", ""),
                static_args=_static_args(),
                timeout_seconds=_timeout_seconds(),
            )
            atexit.register(_CLIENT.close)
        return _CLIENT


def _invoke(payload: dict[str, Any]) -> dict[str, Any]:
    return _get_client().invoke(payload)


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
        if self.path.rstrip("/") not in {"/invoke", ""}:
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
                "mcp_stdio_http_request "
                f"status={status} elapsed_ms={elapsed_ms} error_type={error_type}",
                file=sys.stderr,
                flush=True,
            )

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)

    def _shutdown(_signum: int, _frame: Any) -> None:
        if _CLIENT is not None:
            _CLIENT.close()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        server.serve_forever()
    finally:
        if _CLIENT is not None:
            _CLIENT.close()


if __name__ == "__main__":
    main()
