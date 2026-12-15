"""The stand-in for a tool server a code agent starts over stdio (`mcp_stdio_plan`).

In a test the agent's `.mcp.json` names this file where it named its own server, so the agent starts it as it would
have started the real one and cannot tell them apart: same server name, same tool names. It holds no world logic.
Each MCP message read from stdin goes to the world's MCP endpoint, and the answer is written to stdout, so the world's
rules, its transaction and its call log answer and record the call exactly as they do for every agent.

Standard library only, started with `python3 -I`: the agent's interpreter has nothing of ALK's.

A tool the contract binds to a function of the agent's own code (`ALK_MCP_STDIO_LOCAL`) is the one exception: no
world process may run the agent's code, so this process, which the agent itself starts, calls that function, behind
the world's door (`in_process_door_bootstrap.door`, beside this file) like any tool the agent runs in its own
process: the door applies the world's rules and records the call. It is then started without `-I`.

    ALK_WORLD_MCP_URL       the world's endpoint, without `/mcp`
    ALK_MCP_STDIO_SERVER    the server name in the agent's file
    ALK_MCP_STDIO_TOOLS     JSON map (`shown -> world`), or `*` for single-server passthrough
    ALK_MCP_STDIO_VALIDATION  set to `1` during validation without a world URL (`tools/list` -> `[]`,
                              `tools/call` -> tool error)
    ALK_MCP_STDIO_LOCAL     JSON map (`shown -> {"module", "callable", "tool", "description", "parameters"}`) of the
                            tools the agent's own functions serve: where each function is, the name the world
                            knows the tool by, and what the contract declares of it
    ALK_WORLD_DOOR_URL      the door those calls go through; without it none of them is served
    ALK_MCP_STDIO_ROOT      the agent's folder, which those modules are imported from

It exits when its input closes, because the MCP client starts it in a session of its own, out of reach of the
harness stopping the agent's process group."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import sys
import threading
import time
from typing import Any, TextIO
from urllib import request

TIMEOUT_SECONDS = 35.0  # the world's own limit is 30; the same as the in-process door's


_CALL_EXECUTION_ID_HEADER = "X-ALK-Call-Execution-Id"


def _current_call_execution_id() -> str | None:
    for env_name in ("FI_SIMULATION_CALL_FILE", "ALK_CALL_EXECUTION_FILE"):
        candidate = os.environ.get(env_name, "").strip()
        if not candidate:
            continue
        try:
            with open(candidate, encoding="utf-8") as handle:
                first_line = handle.readline().strip()
        except OSError:
            continue
        if first_line:
            return first_line
    return None


def _post(url: str, message: dict[str, Any], timeout: float) -> Any:
    """One message to the world's endpoint; its JSON answer, or None when it answers with nothing."""
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    call_execution_id = _current_call_execution_id()
    if call_execution_id:
        headers[_CALL_EXECUTION_ID_HEADER] = call_execution_id
    outgoing = request.Request(
        url,
        data=json.dumps(message, default=str).encode(),
        method="POST",
        headers=headers,
    )
    with request.urlopen(outgoing, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    if raw.lstrip().startswith(("event:", "data:")):
        raw = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
    if not raw.strip():
        return None
    return json.loads(raw)


class LocalTools:
    """The tools of this server that functions of the agent's own code serve. Each is imported from the agent's
    folder on first use and called behind the world's door (`door`), one call at a time."""

    def __init__(self, bindings: dict[str, dict[str, Any]], door: Any, root: str = "") -> None:
        self.bindings = bindings
        self._door = door
        self._functions: dict[str, Any] = {}
        self._lock = threading.Lock()
        for folder in (os.path.join(root, "src"), root) if root else ():
            if os.path.isdir(folder) and folder not in sys.path:
                sys.path.insert(0, folder)

    def __contains__(self, shown: str) -> bool:
        return shown in self.bindings

    def _function(self, shown: str) -> Any:
        if shown not in self._functions:
            binding = self.bindings[shown]
            held = self._door(binding["tool"])(getattr(importlib.import_module(binding["module"]), binding["callable"]))
            if not getattr(held, "__alk_world_door__", False):
                # The door leaves a class or a streaming function as it is: a call of it would go unrecorded.
                raise TypeError(f"{binding['module']}.{binding['callable']} is not a function the door can hold")
            self._functions[shown] = held
        return self._functions[shown]

    def listed(self) -> list[dict[str, Any]]:
        """The tools that load, as the contract declares them. One that does not is said in the agent's log and not
        offered."""
        tools = []
        with self._lock:
            for shown in sorted(self.bindings):
                try:
                    self._function(shown)
                except Exception as exc:  # noqa: BLE001 - said in the agent's log; the tool is not offered
                    sys.stderr.write(f"world_mcp_stdio: {shown} can't be served: {type(exc).__name__}: {exc}\n")
                    continue
                binding = self.bindings[shown]
                tools.append(
                    {
                        "name": shown,
                        "description": binding.get("description") or "",
                        "inputSchema": binding.get("parameters") or {"type": "object", "properties": {}},
                    }
                )
        return tools

    def call(self, shown: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        """Whether the call succeeded, and its answer as text: the function's result, or what it raised (the door's
        refusal or fault among them)."""
        with self._lock:
            try:
                result = self._function(shown)(**arguments)
                if inspect.isawaitable(result):
                    result = asyncio.run(_awaited(result))
            except Exception as exc:  # noqa: BLE001 - told to the agent as the tool's own failure
                return False, f"{type(exc).__name__}: {exc}"
        return True, result if isinstance(result, str) else json.dumps(result, default=str)


async def _awaited(result: Any) -> Any:
    return await result


def _darwin_environment(pid: int) -> list[bytes]:
    """`pid`'s environment as macOS keeps it (`sysctl` KERN_PROCARGS2, which a process may read of its own user's):
    argc, the executable's path and its padding, the arguments, then the environment, each entry NUL-ended, the
    environment ending at an empty entry."""
    import ctypes
    import ctypes.util

    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    libc.sysctl.argtypes = [
        ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t,
    ]
    ctl_kern, kern_argmax, kern_procargs2 = 1, 8, 49

    def sysctl(names: tuple[int, ...], buffer: Any, size: int) -> int:
        mib = (ctypes.c_int * len(names))(*names)
        length = ctypes.c_size_t(size)
        if libc.sysctl(mib, len(names), buffer, ctypes.byref(length), None, 0) != 0:
            raise OSError(ctypes.get_errno(), "sysctl refused")
        return length.value

    most = ctypes.c_int()
    sysctl((ctl_kern, kern_argmax), ctypes.byref(most), ctypes.sizeof(most))
    buffer = ctypes.create_string_buffer(most.value)
    length = sysctl((ctl_kern, kern_procargs2, pid), buffer, most.value)
    raw = buffer.raw[:length]
    if len(raw) < 4:
        return []
    argc = int.from_bytes(raw[:4], sys.byteorder)
    path_end = raw.find(b"\0", 4)
    if path_end < 0:
        return []
    start = path_end
    while start < len(raw) and raw[start] == 0:  # the path's padding
        start += 1
    entries = raw[start:].split(b"\0")[argc:]
    return entries[: entries.index(b"")] if b"" in entries else entries


def _agent_environment() -> dict[str, str]:
    """The environment of the process that started this one, the agent. An MCP client passes a server it starts
    almost none of it, and the agent's own function needs the settings the agent runs with (its backend's address,
    its keys). Read from the kernel (`/proc` on Linux, `sysctl` on macOS, where a local run starts the agent), so
    none of it is written anywhere; empty where that can't be read."""
    try:
        if sys.platform == "darwin":
            entries = _darwin_environment(os.getppid())
        else:
            with open(f"/proc/{os.getppid()}/environ", "rb") as handle:
                entries = handle.read().split(b"\0")
    except (OSError, ValueError):
        return {}
    pairs = (item.split(b"=", 1) for item in entries if b"=" in item)
    return {name.decode("utf-8", "replace"): value.decode("utf-8", "replace") for name, value in pairs}


def _local_tools() -> LocalTools | None:
    """The agent's own functions this server's tools are served from, ready to call; None when there are none, or
    when there is no door to hold and record their calls."""
    try:
        bindings = json.loads(os.environ.get("ALK_MCP_STDIO_LOCAL") or "{}")
    except ValueError:
        bindings = {}
    if not bindings or not os.environ.get("ALK_WORLD_DOOR_URL"):
        return None
    # The door's hook sits beside this file. It is imported before anything of the agent's can be found.
    from in_process_door_bootstrap import door  # type: ignore[import-not-found]

    for name, value in _agent_environment().items():
        # The agent's own settings; never the harness's, and never over what this server was given.
        if not name.startswith("ALK_"):
            os.environ.setdefault(name, value)
    # The agent's modules may print as they load or run; only MCP messages go to the client.
    sys.stdout = sys.stderr
    sys.argv = sys.argv[:1]
    return LocalTools(bindings, door, os.environ.get("ALK_MCP_STDIO_ROOT", ""))


class StandIn:
    def __init__(
        self,
        url: str,
        server: str,
        tools: dict[str, str] | None,
        out: TextIO,
        *,
        timeout: float = TIMEOUT_SECONDS,
        validation: bool = False,
        local: LocalTools | None = None,
    ) -> None:
        self.url = url.rstrip("/") + "/mcp" if url else ""
        self.server = server
        self.tools = None if tools is None else dict(tools)
        self.shown = (
            None
            if self.tools is None
            else {world: shown for shown, world in self.tools.items()}
        )
        self.out = out
        self.timeout = timeout
        self.validation = validation
        self.local = local
        self._write_lock = threading.Lock()

    def write(self, message: dict[str, Any]) -> None:
        with self._write_lock:
            self.out.write(json.dumps(message, separators=(",", ":")) + "\n")
            self.out.flush()

    def answer(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """The reply to one message, or None when it expects none (a notification, or a client's own response)."""
        method = message.get("method")
        expects_reply = "id" in message and isinstance(method, str)
        if not isinstance(method, str):
            return None  # a response to a request of ours; we send none
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        request_id = message.get("id")
        if method == "tools/call":
            name = str(params.get("name") or "")
            if self.local is not None and name in self.local:
                arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                ok, text = self.local.call(name, arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {"content": [{"type": "text", "text": text}], "isError": not ok},
                }
            if self.tools is not None:
                if name not in self.tools:
                    # The model is never shown such a tool. One it calls anyway is not a call of the agent's on the world,
                    # so it is not sent there, where it would be recorded as the agent's fault.
                    return self._tool_error(request_id, f"{name} is not available")
                message = {**message, "params": {**params, "name": self.tools[name]}}
        if not self.url:
            # No endpoint: validation without one, or every tool of this server is the agent's own function.
            return self._with_local(method, self._validation_answer(method, request_id, expects_reply))
        try:
            reply = _post(self.url, message, self.timeout)
        except Exception:  # noqa: BLE001 - told to the agent; its own backend is never tried
            # The error's text can name the world's address, and the agent must not tell this server from its own,
            # so the model is told only what a real outage would tell it.
            if not expects_reply:
                return None
            if method == "tools/call":
                return self._tool_error(request_id, "the service is unavailable")
            return _error(request_id, -32603, "the service is unavailable")
        if not expects_reply:
            return None
        if not isinstance(reply, dict):
            return _error(request_id, -32603, "the service answered with something that is not JSON-RPC")
        reply = {**reply, "id": request_id}
        if method == "initialize" and isinstance(reply.get("result"), dict) and self.server:
            # The agent sees the server it started, under the name its file gives it.
            result = reply["result"]
            info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
            reply = {**reply, "result": {**result, "serverInfo": {**info, "name": self.server}}}
        if (
            method == "tools/list"
            and isinstance(reply.get("result"), dict)
            and self.shown is not None
        ):
            result = reply["result"]
            listed = []
            for tool in result.get("tools") or []:
                if isinstance(tool, dict) and tool.get("name") in self.shown:
                    listed.append({**tool, "name": self.shown[tool["name"]]})
            reply = {**reply, "result": {**result, "tools": listed}}
        return self._with_local(method, reply)

    def _with_local(self, method: str, reply: dict[str, Any] | None) -> dict[str, Any] | None:
        """A `tools/list` answer with the agent's own functions' tools added."""
        if method != "tools/list" or self.local is None or reply is None or not isinstance(reply.get("result"), dict):
            return reply
        result = reply["result"]
        return {**reply, "result": {**result, "tools": [*(result.get("tools") or []), *self.local.listed()]}}

    def _validation_answer(
        self, method: str, request_id: Any, expects_reply: bool
    ) -> dict[str, Any] | None:
        if not expects_reply:
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.server or "world", "version": "1.0"},
                },
            }
        if method == "tools/list":
            tools = [
                {
                    "name": shown,
                    "description": "",
                    "inputSchema": {"type": "object", "properties": {}},
                }
                for shown in sorted(self.tools or {})
            ]
            return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}}
        if method == "tools/call":
            return self._tool_error(
                request_id, "not available during validation" if self.validation else "not available"
            )
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}

    def _tool_error(self, request_id: Any, text: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"content": [{"type": "text", "text": text}], "isError": True},
        }

    def handle(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self.write(_error(None, -32700, "parse error"))
            return
        if not isinstance(message, dict):
            # A batch among them: MCP since 2025-06-18 has none, and the world's endpoint takes none either.
            self.write(_error(None, -32600, "not a single JSON-RPC message; batches are not supported"))
            return
        reply = self.answer(message)
        if reply is not None:
            self.write(reply)

    def serve(self, source: TextIO, *, drain_seconds: float | None = None) -> None:
        """Answer every message until the input closes. Each request runs on its own thread, so a slow call does not
        hold back a quick one; replies are written one at a time. Calls still running when the input closes are given
        until their own time limit to finish, so a call the world already took is not cut off before it answers."""
        running: list[threading.Thread] = []
        for line in source:
            if not line.strip():
                continue
            worker = threading.Thread(target=self.handle, args=(line,), daemon=True)
            worker.start()
            running = [one for one in running if one.is_alive()] + [worker]
        deadline = time.monotonic() + (self.timeout + 1 if drain_seconds is None else drain_seconds)
        for worker in running:
            worker.join(max(0.0, deadline - time.monotonic()))


def _error(request_id: Any, code: int, text: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}}


def main() -> int:
    url = os.environ.get("ALK_WORLD_MCP_URL", "")
    validation = os.environ.get("ALK_MCP_STDIO_VALIDATION", "") == "1"
    raw_tools = os.environ.get("ALK_MCP_STDIO_TOOLS") or "{}"
    tools: dict[str, str] | None
    if raw_tools == "*":
        tools = None
    else:
        try:
            parsed = json.loads(raw_tools)
        except ValueError:
            parsed = {}
        if not isinstance(parsed, dict):
            sys.stderr.write(
                "world_mcp_stdio: ALK_MCP_STDIO_TOOLS must be a JSON object or '*'\n"
            )
            return 2
        tools = {str(k): str(v) for k, v in parsed.items()}
    # Without an endpoint only the agent's own functions can answer; a tool of the world's needs one.
    if not url and not validation and (tools is None or tools):
        sys.stderr.write("world_mcp_stdio: ALK_WORLD_MCP_URL is required\n")
        return 2
    server = os.environ.get("ALK_MCP_STDIO_SERVER", "")
    out = sys.stdout
    StandIn(url, server, tools, out, validation=validation, local=_local_tools()).serve(sys.stdin)
    return 0


if __name__ == "__main__":
    sys.exit(main())
